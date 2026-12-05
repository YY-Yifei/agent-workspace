"""钉钉频道：**Stream 模式**（出站长连接），只要 Client ID + Client Secret。

为什么用户拍板只要这两项就够了 —— 因为 Stream 是**客户端主动连出去**的：

    1. ``POST /v1.0/gateway/connections/open``（带 clientId/clientSecret）
       → ``{endpoint, ticket}``
    2. 连 ``wss://<endpoint>?ticket=…``，服务端往下推 JSON 帧
    3. **3 秒内 ack**（否则钉钉重投），然后慢慢处理；回答用报文里的
       ``sessionWebhook`` 发回去

于是**不需要公网地址、不需要回调 Token、不需要 AES Key、不需要验签** ——
上一版（HTTP 回调）那五样全都不需要了，那套代码连同 ``crypto.py`` 一起删掉。

「慢」这件事由我们承担：一次任务可能跑十分钟，而钉钉只等 3 秒的 ack。
所以读循环（``run``）只做「解析 + ack + 入队」，慢活交给总管那条线程。
这与参考实现（``openthree/channels/dingtalk.py``）一致，也是钉钉官方 SDK 的做法。

**媒体**：收得到（``picture`` / 富文本里的图 / ``file``）—— 钉钉的图片消息里
**没有**能直接下载的地址，只有一个 ``downloadCode``；要先拿**应用级 accessToken**
去开放平台把它换成一次性的 ``downloadUrl``，再 GET 那个地址。这一跳比微信多一步，
也是「没有 robotCode 就一张图都收不到」的原因。

**发不了**（如实写在这里）：Stream 的回话只有 ``sessionWebhook`` 那一条 HTTP，
它只收 ``msgtype: text``。所以这条频道**只发文字** —— 小助理在正文里点名的附件
会在回答后面留一句「没有发送」，而不是让对面等一张永远不来的图。

**@ 才回**：群里 ``isInAtList`` 就是那条判据。**没有这个字段就不算 @** ——
宁可少回一句，也不在群里刷屏。
"""

from __future__ import annotations

import json
import queue
import re
import socket
import threading
import time
from typing import Any, Dict, List, Optional
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

from .base import Channel
from . import assets as assetsmod
from .net import HttpError, get_bytes, post_json, post_json_status
from .ws import WebSocket, WebSocketError

OPEN_API = "https://api.dingtalk.com"
OPEN_CONNECTION_API = f"{OPEN_API}/v1.0/gateway/connections/open"
OPEN_API = "https://api.dingtalk.com"
#: 应用级 accessToken：换下载地址要用它（与 Stream 的 ticket 是两套东西）。
OAUTH_TOKEN_API = f"{OPEN_API}/v1.0/oauth2/accessToken"
#: `downloadCode` → 一次性 `downloadUrl`。`robotCode` 得是真的机器人编码（`dingbot...`）。
MESSAGE_FILE_DOWNLOAD_API = f"{OPEN_API}/v1.0/robot/messageFiles/download"
MEDIA_TIMEOUT = 20.0           # 下载**一份**媒体的时间预算（换地址 + 下载共用）
MEDIA_DEADLINE = 45.0          # 一条消息里所有媒体的总预算
TOKEN_SLACK = 60.0             # accessToken 提前这么久作废（省得正好在边界上过期）

BOT_TOPIC = "/v1.0/im/bot/messages/get"

# 单条回复的字符上限：钉钉一条消息装不下太长的文本，超了要分条发。
TEXT_CHUNK = 4000
# 群聊文本里 `@机器人` 的前缀（可能连着好几个）。
_AT_PREFIX = re.compile(r"^\s*@[^\s@]+\s*")


def local_ip() -> str:
    """本机出口 IP（钉钉只拿它做统计；取不到就空着 —— 不许因此连不上）。"""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except Exception:                                  # noqa: BLE001
        return ""


def open_payload(client_id: str, client_secret: str, *, ua: str = "agentworkspace/1.0",
                 with_ip: bool = True) -> Dict[str, Any]:
    """换接入点的请求体。**只有这三样是必须的**（外加订阅的话题）。"""
    payload: Dict[str, Any] = {
        "clientId": str(client_id or ""),
        "clientSecret": str(client_secret or ""),
        "subscriptions": [{"type": "CALLBACK", "topic": BOT_TOPIC}],
        "ua": ua,
    }
    ip = local_ip() if with_ip else ""
    if ip:
        payload["localIp"] = ip
    return payload


def ack_payload(message_id: str, topic: str, *, code: int = 200,
                data: str = "{}") -> Dict[str, Any]:
    """Stream 的 ack 帧：**3 秒内回它**，否则钉钉重投同一条消息。"""
    headers = {"contentType": "application/json"}
    if message_id:
        headers["messageId"] = message_id
    if topic:
        headers["topic"] = topic
    return {"code": code, "headers": headers, "message": "OK", "data": data}


def strip_at(text: str) -> str:
    """去掉群聊里 `@机器人` 的前缀（可能连着好几个）。"""
    prev = None
    while prev != text:
        prev = text
        text = _AT_PREFIX.sub("", text)
    return text.strip()


def extract_text(data: Dict[str, Any]) -> str:
    """把钉钉消息压成一段文本（媒体项给占位符，语音优先用它的识别文案）。"""
    msgtype = str(data.get("msgtype") or "").lower()
    if msgtype == "text":
        return str((data.get("text") or {}).get("content") or "").strip()
    if msgtype == "richtext":
        parts = []
        for item in (data.get("content") or {}).get("richText") or []:
            if not isinstance(item, dict):
                continue
            if item.get("text"):
                parts.append(str(item["text"]))
            elif item.get("downloadCode") or item.get("pictureDownloadCode"):
                # 只发了一张图、没配文字的富文本：不留占位符就成空消息、整条被丢，
                # 而它其实有东西要看。
                declared = str(item.get("type") or "").lower()
                parts.append("[附件]" if declared and "pic" not in declared
                             and "img" not in declared else "[图片]")
        return "".join(parts).strip()
    if msgtype in ("audio", "voice"):
        return str((data.get("content") or {}).get("recognition") or "").strip() or "[语音]"
    if msgtype == "picture":
        return "[图片]"
    if msgtype == "video":
        return "[视频]"
    if msgtype == "file":
        name = str((data.get("content") or {}).get("fileName") or "").strip()
        return f"[文件] {name}".strip()
    return ""


def _download_code(item: Dict[str, Any]) -> str:
    """一项里的下载凭证（纯图片用 ``downloadCode``，富文本里的图片项还有别的拼法）。"""
    for key in ("downloadCode", "download_code", "pictureDownloadCode",
                "picture_download_code"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return ""


def extract_media(data: Dict[str, Any]) -> List[Dict[str, str]]:
    """一条钉钉消息里的媒体 → ``[{"kind", "name", "download_code"}]``。

    **纯函数**（不联网、不读配置）：``downloadCode`` 换地址那一步在频道里做
    （``DingTalk._fetch_media()``），所以「哪些消息带媒体」这条判据能被门直接钉住。

    三种形态：
      * 纯图片 —— ``msgtype == "picture"``，凭证在 ``content.downloadCode``；
      * 富文本 —— 图片项在 ``content.richText[]`` 里，凭证同样在项上；
      * 文件 —— ``msgtype == "file"``，凭证在 ``content.downloadCode``，名字在
        ``content.fileName``。
    """
    out: List[Dict[str, str]] = []
    if not isinstance(data, dict):
        return out
    msgtype = str(data.get("msgtype") or "").lower()
    content = data.get("content") if isinstance(data.get("content"), dict) else {}
    if msgtype == "picture":
        code = _download_code(content)
        if code:
            out.append({"kind": "image", "name": "", "download_code": code})
    elif msgtype == "file":
        code = _download_code(content)
        if code:
            out.append({"kind": "file",
                        "name": str(content.get("fileName") or ""),
                        "download_code": code})
    elif msgtype == "richtext":
        for item in content.get("richText") or []:
            if not isinstance(item, dict):
                continue
            code = _download_code(item)
            if code:
                declared = str(item.get("type") or "").lower()
                kind = "file" if declared and "pic" not in declared \
                    and "img" not in declared else "image"
                out.append({"kind": kind, "name": str(item.get("fileName") or ""),
                            "download_code": code})
    return out


def parse_callback(data: Dict[str, Any], *, require_mention: bool = True
                   ) -> Optional[Dict[str, Any]]:
    """一条机器人回调 → 统一的消息 dict；该忽略的返回 ``None``。

    **纯函数**：不联网、不读配置，所以「@ 才回」这条判据可以被门直接钉住。
    """
    if not isinstance(data, dict):
        return None
    kind = "room" if str(data.get("conversationType") or "") == "2" else "user"
    if kind == "room" and require_mention and not data.get("isInAtList"):
        return None
    text = extract_text(data)
    if not text:
        return None
    if kind == "room":
        text = strip_at(text)
        if not text:
            return None
    sender = str(data.get("senderStaffId") or data.get("senderId") or "")
    return {
        "text": text,
        "kind": kind,
        "peer_id": str(data.get("conversationId") or sender),
        "display": str(data.get("conversationTitle") or data.get("senderNick") or sender),
        "user_id": sender,
        "msg_id": str(data.get("msgId") or ""),
        "reply_token": str(data.get("sessionWebhook") or ""),
        "raw": data,
    }


def webhook_body(text: str) -> Dict[str, Any]:
    """回话的 body：钉钉认的就是这个形状（``msgtype: text``）。"""
    return {"msgtype": "text", "text": {"content": str(text or "")}}


def parse_frame(frame: Dict[str, Any]) -> Optional[str]:
    """一帧 → ``"ack"``（要 ack）/ ``"disconnect"`` / ``"ignore"``。

    **先 ack 再干活**：钉钉只等 3 秒，而智能体可能跑几分钟。这条判据写在这里
    （纯函数），读循环只是照它做。
    """
    headers = frame.get("headers") or {}
    topic = str(headers.get("topic") or "")
    kind = str(frame.get("type") or "")
    if kind == "SYSTEM":
        return "disconnect" if topic == "disconnect" else "ack"
    if kind != "CALLBACK":
        return "ignore"
    return "ack" if topic == BOT_TOPIC else "ignore"


class DingTalk(Channel):
    """钉钉机器人（Stream 模式）。"""

    type = "dingtalk"

    def __init__(self, name: str, options: Dict[str, Any], **kwargs: Any) -> None:
        super().__init__(name, options, **kwargs)
        self.client_id = self.option("client_id", "")
        self.client_secret = self.option("client_secret", "")
        self.require_mention = self.option_bool("at_only", True)
        self._ws: Optional[WebSocket] = None
        self._ws_lock = threading.Lock()
        self._ping_stop = threading.Event()
        # 收媒体是慢活：读线程只 ack 与入队，下载在另一条线程上做。
        self._inbox: "queue.Queue[tuple]" = queue.Queue(maxsize=64)
        self._inbox_stop = threading.Event()
        self._inbox_thread: Optional[threading.Thread] = None
        # accessToken 缓存（换下载地址用）
        self._token = ""
        self._token_at = 0.0
        self._token_lock = threading.Lock()

    @property
    def ready(self) -> bool:
        """能不能开始连 —— **只看这两项**（用户拍板的）。"""
        return bool(self.client_id and self.client_secret)

    # -- 连接 -----------------------------------------------------------
    def open_connection(self) -> Dict[str, Any]:
        """换一个 Stream 接入点。"""
        data = post_json(OPEN_CONNECTION_API,
                         open_payload(self.client_id, self.client_secret), timeout=15.0)
        if not isinstance(data, dict) or not data.get("endpoint") or not data.get("ticket"):
            raise RuntimeError(f"open connection 返回异常：{data}")
        return data

    def run(self) -> None:
        if not self.ready:
            raise RuntimeError("缺少 Client ID / Client Secret")
        self._start_inbox()
        backoff = 5.0
        while not self.stopping:
            try:
                conn = self.open_connection()
                uri = f"{conn['endpoint']}?ticket={quote_plus(str(conn['ticket']))}"
                ws = WebSocket(uri)
                ws.connect()
            except (HttpError, RuntimeError, WebSocketError, OSError) as exc:
                denied = self._denied(exc)
                self.state("denied" if denied else "backoff",
                           f"连接钉钉失败：{exc}",
                           {"error": f"{type(exc).__name__}: {exc}"})
                if denied:                     # 凭据不对：再试没用，等人改
                    return
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            backoff = 5.0
            with self._ws_lock:
                self._ws = ws
            self.state("online", "", {"endpoint": conn.get("endpoint")})
            self._start_keepalive(ws)
            try:
                self._read_loop(ws)
            except WebSocketError as exc:
                if not self.stopping:
                    self.state("backoff", f"连接断开：{exc}", None)
            finally:
                self._ping_stop.set()
                with self._ws_lock:
                    self._ws = None
                try:
                    ws.close()
                except Exception:                # noqa: BLE001
                    pass
            if not self.stopping:
                self._stop.wait(3)

    @staticmethod
    def _denied(exc: BaseException) -> bool:
        """平台是不是**明确拒绝**了凭据（再试没用）。"""
        status = getattr(exc, "status", 0) or 0
        text = str(exc or "")
        return status in (400, 401, 403) or "invalidClientId" in text \
            or "invalidClientSecret" in text

    # -- 媒体（收）------------------------------------------------------
    @property
    def robot_code(self) -> str:
        """换下载地址要的机器人编码。

        内建机器人（Stream 模式）这个值就是 Client ID（``dingxxxx``）；填了别的就
        用填的那个 —— 换不到时**如实说换不到**，不拿同一个错值再试一次。
        """
        return self.option("robot_code", "") or self.client_id

    @property
    def data_dir(self) -> Path:
        """收进来的媒体落哪 —— 由总管注入（``_data_dir`` = 工作区根）。"""
        return Path(self.option("_data_dir", ".") or ".")

    def assets_dir(self) -> Path:
        return assetsmod.assets_dir(self.data_dir)

    def access_token(self) -> str:
        """应用级 accessToken（缓存到过期前一分钟）；拿不到就抛。

        与 Stream 的 ``ticket`` 是两套东西：ticket 只对那条 WebSocket 有效，
        accessToken 才能调开放平台的 HTTP 接口。
        """
        with self._token_lock:
            now = time.time()
            if self._token and now < self._token_at:
                return self._token
            data = post_json(OAUTH_TOKEN_API, {"appKey": self.client_id,
                                               "appSecret": self.client_secret},
                             timeout=15.0)
            token = str((data or {}).get("accessToken") or "")
            if not token:
                raise RuntimeError(f"accessToken 返回异常：{data}")
            expire = (data or {}).get("expireIn")
            try:
                ttl = float(expire)
            except (TypeError, ValueError):
                ttl = 7200.0
            self._token = token
            self._token_at = now + max(ttl - TOKEN_SLACK, 60.0)
            return token

    @staticmethod
    def _download_target(url: str) -> str:
        """换回来的 ``downloadUrl`` 能不能 GET（空串 = 不能用）。

        **只放行 http(s)**：``get_bytes()`` 走 ``urlopen()``，而它对 ``file://``
        是照读的 —— 一个被污染的地址就能把本机任意文件读进 ``assets/`` 再送进模型。
        """
        try:
            parts = urlsplit(str(url or ""))
        except ValueError:
            return ""
        if parts.scheme in ("http", "https") and parts.netloc:
            return str(url)
        return ""

    def _resolve_download_url(self, code: str, timeout: float) -> str:
        """``downloadCode`` → 一次性的 ``downloadUrl``（空串 = 换不到）。"""
        headers = {"x-acs-dingtalk-access-token": self.access_token()}
        data = post_json(MESSAGE_FILE_DOWNLOAD_API,
                         {"downloadCode": code, "robotCode": self.robot_code},
                         headers=headers, timeout=timeout)
        return str((data or {}).get("downloadUrl") or "")

    def _fetch_media(self, spec: Dict[str, str],
                     timeout: float) -> Tuple[Optional[bytes], str]:
        """换地址 → 下载一份媒体 → ``(字节, 未收到的原因)``；成功时原因为空串。

        ``timeout`` 是**这一份**的总预算（换地址 + 下载共用一份）：各拿一份的话，
        最后一份能把上界拖成 ``deadline + timeout``，而那条上界的存在理由就是
        「别让排队的消息等」。

        失败原因里**不带地址、不带凭证** —— 这句话会进正文 → 模型上下文 → 可能
        原样回给对方，而 ``downloadCode`` 本身就是一次下载许可。详情只进日志。
        """
        code = str((spec or {}).get("download_code") or "")
        if not code:
            return None, "1 份媒体未接收（消息里没有下载凭证）"
        started = time.monotonic()
        try:
            url = self._resolve_download_url(code, timeout)
        except Exception as exc:            # noqa: BLE001 - 收图失败不该连文字一起丢
            self.log.warning("钉钉换下载地址失败：%s", exc)
            status = getattr(exc, "status", 0)
            return None, (f"1 份媒体未接收（换不到下载地址，HTTP {status}）" if status
                          else "1 份媒体未接收（换不到下载地址）")
        target = self._download_target(url)
        if not target:
            return None, "1 份媒体未接收（下载地址不可用）"
        left = timeout - (time.monotonic() - started)
        if left <= 0:
            return None, "1 份媒体未接收（换下载地址超时）"
        try:
            data = get_bytes(target, timeout=left, max_bytes=assetsmod.MAX_MEDIA_BYTES)
        except Exception as exc:            # noqa: BLE001
            self.log.warning("钉钉下载媒体失败：%s", exc)
            status = getattr(exc, "status", 0)
            return None, (f"1 份媒体未接收（下载失败，HTTP {status}）" if status
                          else "1 份媒体未接收（下载失败）")
        if not data:
            return None, "1 份媒体未接收（下载到的是空内容）"
        return data, ""

    def _absorb_media(self, msg: Dict[str, Any], data: Dict[str, Any]) -> None:
        """把这条消息里的媒体收下来挂到 ``msg`` 上，失败写进正文。

        **不抛异常**：收媒体是投递线程上的额外工作，一份失败不该把文字一起丢掉
        ——「为什么没收到」必须说出来，静默少一张图与丢消息是同一种感受。
        """
        specs = extract_media(data)
        if not specs:
            return
        got, notes = assetsmod.collect(specs, self._fetch_media, self.assets_dir(),
                                       deadline=MEDIA_DEADLINE, timeout=MEDIA_TIMEOUT,
                                       log=self.log)
        images, files, more = assetsmod.split_for_model(got)
        notes.extend(more)
        if images:
            msg["images"] = images
        if files:
            msg["files"] = files
            notes.append("（收到文件：" + "、".join(
                f"{one['name']}（{one['path']}）" for one in files) + "）")
        if notes:
            msg["text"] = assetsmod.append_notes(str(msg.get("text") or ""), notes)

    # -- 收：一条极短的读线程 + 一个慢活线程 -------------------------------
    def _enqueue(self, msg: Dict[str, Any], data: Dict[str, Any]) -> None:
        """把一条消息交给慢活线程。**不许在读线程上下载媒体**。

        钉钉只等 3 秒：ack 已经发出去了，但这条读线程还攥着下一条帧 —— 一张 10 MB
        的图能让后面几条消息的 ack 一起迟到，然后平台重投同一批。慢活搬出去，
        读线程就只做 ack。
        """
        try:
            self._inbox.put((msg, data), timeout=5.0)
        except Exception:                    # noqa: BLE001 - 队列满也不该拖垮连接
            self.log.warning("收件队列满了，这条消息只带文字交给总管")
            self.emit(msg)

    def _start_inbox(self) -> None:
        if self._inbox_thread is not None and self._inbox_thread.is_alive():
            return
        stop = self._inbox_stop = threading.Event()

        def _loop() -> None:
            while not stop.is_set() and not self.stopping:
                try:
                    msg, data = self._inbox.get(timeout=0.5)
                except Exception:            # noqa: BLE001 - 空队列是常态
                    continue
                try:
                    self._absorb_media(msg, data)
                except Exception as exc:     # noqa: BLE001
                    self.log.warning("收媒体时出错（文字照常交出去）：%s", exc)
                self.emit(msg)

        self._inbox_thread = threading.Thread(target=_loop,
                                              name=f"aw-ch-{self.name}-inbox",
                                              daemon=True)
        self._inbox_thread.start()

    def send_media(self, msg: Dict[str, Any], item: Dict[str, Any]) -> tuple[bool, Dict[str, Any]]:
        """钉钉这条路**发不了附件** —— 如实回 False，不假装成功。

        Stream 的回话只有 ``sessionWebhook`` 那一条 HTTP，它只收 ``msgtype: text``。
        真要把文件送出去，得走开放平台的机器人发消息接口（``robotCode`` + accessToken
        + 先上传媒体拿 mediaId），那是一条与现在这条完全不同的路，这一版不做。
        """
        return False, {"error": "钉钉这条频道只能发文字（sessionWebhook 只收 text）"}

    def _read_loop(self, ws: WebSocket) -> None:
        while not self.stopping:
            raw = ws.recv_text()
            if raw is None:
                return
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                self.log.warning("收到非 JSON 帧，已忽略")
                continue
            try:
                self.handle_frame(ws, frame)
            except (WebSocketError, RuntimeError):
                raise
            except Exception as exc:             # noqa: BLE001 - 单帧出错不该拖垮连接
                self.log.warning("处理帧失败：%s", exc)

    def _start_keepalive(self, ws: WebSocket) -> None:
        """定期发 ping：让 NAT / 服务端的空闲连接不被掐断。"""
        self._ping_stop = threading.Event()
        stop = self._ping_stop

        def _loop() -> None:
            while not stop.wait(30.0):
                try:
                    ws.ping()
                except Exception:                # noqa: BLE001
                    return

        threading.Thread(target=_loop, name=f"aw-ch-{self.name}-ping",
                         daemon=True).start()

    def handle_frame(self, ws: WebSocket, frame: Dict[str, Any]) -> None:
        """一帧一条：**先 ack，再解析，绝不在这条线程上做慢事**。"""
        action = parse_frame(frame)
        if action == "ack":
            headers = frame.get("headers") or {}
            ws.send_text(json.dumps(ack_payload(str(headers.get("messageId") or ""),
                                                str(headers.get("topic") or "")),
                                    ensure_ascii=False))
        if action == "disconnect":
            raise WebSocketError("服务端要求断开重连")
        if action != "ack":
            return
        data = frame.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except json.JSONDecodeError:
                self.log.warning("回调 data 不是 JSON，已忽略")
                return
        if not isinstance(data, dict):
            return
        msg = parse_callback(data, require_mention=self.require_mention)
        if msg is None:
            return
        self._enqueue(msg, data)

    # -- 发 -------------------------------------------------------------
    def send_text(self, msg: Dict[str, Any], text: str) -> tuple[bool, Dict[str, Any]]:
        """用 ``sessionWebhook`` 回那个会话。**明确没送到时回 False**。

        「没送到」包括：没有 sessionWebhook、webhook 过期（42001 / 400）、非 2xx。
        空文本不算失败（本来就没有要发的东西）。
        """
        webhook = str((msg or {}).get("reply_token") or "")
        if not webhook:
            return False, {"error": "这条消息没带 sessionWebhook，回不回去"}
        body = str(text or "").strip()
        if not body:
            return True, {"skipped": "没有内容可发"}
        info: Dict[str, Any] = {}
        for start in range(0, len(body), TEXT_CHUNK):
            chunk = body[start:start + TEXT_CHUNK]
            status, raw = post_json_status(webhook, webhook_body(chunk))
            info = {"http": status, "body": raw[:500]}
            if status in (200, 201, 204):
                continue
            # sessionWebhook 过期：钉钉回 HTTP 400 / 410，正文里通常带 errcode 310000。
            # （旧版这里还判了 42001 —— 那是**微信**的 errcode，钉钉不会回它；留着
            # 会让后来人以为「过期」是这么认的。判据要能被真凭据验，猜的不算。）
            if status in (400, 410) or "310000" in raw:
                return False, {**info, "error": "sessionWebhook 已过期"}
            return False, info
        return True, info

    def stop(self) -> None:
        self._stop.set()
        self._ping_stop.set()
        self._inbox_stop.set()
        with self._ws_lock:
            ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:                    # noqa: BLE001
                pass
