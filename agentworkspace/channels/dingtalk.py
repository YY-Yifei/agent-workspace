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

**@ 才回**：群里 ``isInAtList`` 就是那条判据。**没有这个字段就不算 @** ——
宁可少回一句，也不在群里刷屏。
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from .base import Channel
from .net import HttpError, post_json, post_json_status
from .ws import WebSocket, WebSocketError

OPEN_API = "https://api.dingtalk.com"
OPEN_CONNECTION_API = f"{OPEN_API}/v1.0/gateway/connections/open"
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
        self.emit(msg)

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
        with self._ws_lock:
            ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:                    # noqa: BLE001
                pass
