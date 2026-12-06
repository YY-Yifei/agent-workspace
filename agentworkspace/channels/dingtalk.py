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

**回话有两种形态**（``card_mode`` 决定，默认文字）：

  * 文字 —— ``sessionWebhook`` + ``msgtype: text``，按 4000 字分条。钉钉这条通道
    把 markdown 当**源码**显示（``**强调**``、``###`` 原样露出来），长回答不好看；
  * 卡片 —— **card 模式**：走钉钉卡片开放平台（``card_1.0``），正文整段绑到
    模版变量 ``content``，卡片宽度默认**自适应**。它要多填一样东西：**卡片模版 ID**
    （模版在钉钉卡片平台建，货架上有现成的「AI 卡片」）。card 模式没填模版 ID
    ≠ 没配置好 —— 是**发不出去**，所以那条频道直接算「还没配齐」，不静默退回文字。

    **卡片是两步，不是一步**：``POST /v1.0/card/instances/createAndDeliver`` 只把卡
    建出来投出去；对**AI 互动卡片**而言那一投天生是**流式态**（钉钉客户端里那张卡
    显示「处理中」），必须再推一帧 ``PUT /v1.0/card/streaming``（``isFull`` +
    ``isFinalize``）才算生成完。第76轮漏了第二步 —— 卡片于是永远停在「处理中」
    （第78轮用户报的就是这个，而不是服务端卡住了）。

**附件仍然发不了**（如实写在这里）：两样回话形态都只收文字/卡片。小助理在正文里
点名的附件会在回答后面留一句「没有发送」，而不是让对面等一张永远不来的图。

**@ 才回**：群里 ``isInAtList`` 就是那条判据。**没有这个字段就不算 @** ——
宁可少回一句，也不在群里刷屏。
"""

from __future__ import annotations

import json
import queue
import re
import secrets
import socket
import threading
import time
from typing import Any, Dict, List, Optional
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

from .base import Channel
from . import assets as assetsmod
from .net import HttpError, get_bytes, post_json, post_json_status, put_json_status
from .state import STALE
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

#: card 模式：卡片开放平台的「创建 + 投放一步到位」接口（``card_1.0``）。
#: 形状照 SDK 的 ``CreateAndDeliverRequest``：``cardTemplateId`` / ``outTrackId`` /
#: ``cardData.cardParamMap`` / ``openSpaceId`` / 两个 *DeliverModel。
CARD_API = f"{OPEN_API}/v1.0/card/instances/createAndDeliver"
#: card 模式的**第二步**：流式收尾（``card_1.0`` 的 ``StreamingUpdate``）。
#: 形状照 SDK 的 ``StreamingUpdateRequest``：``outTrackId`` / ``guid`` / ``key`` /
#: ``content`` / ``isFull`` / ``isFinalize``。**动词是 PUT，不是 POST。**
CARD_STREAM_API = f"{OPEN_API}/v1.0/card/streaming"
#: 卡片模版里的变量名 —— **拍板：content**（正文整段绑到它上面）。
CARD_KEY = "content"
#: 卡片宽度**默认自适应**：模版里的 ``config`` 变量（``{"autoLayout": true}``）。
CARD_ADAPTIVE = True
#: 占位卡的正文：**「处理中」这一帧也要真投出去**。卡片先转圈，回答好了再被同一张
#: 卡的收尾（``isFinalize``）盖成正文 —— 人看到的是一张卡从「处理中」变成答案，
#: 而不是先空白、再凭空冒出一张新卡（第79轮用户报的就是这个）。
CARD_PENDING = "处理中…"
#: 这一轮**不会有正文**时，卡片收尾带的正文：一句状态，不是一句问话。
#: 与它一起推的还有 ``isError`` —— 「结束了、但没成」是卡片自己的状态位
#: （第81轮用户拍板：「这些话术现在不需要了，因为卡片已经有状态了」）。
CARD_FAILED = "（这一轮没有回来）"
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
        # 卡片要的那两样：群聊投到 openConversationId，单聊投到发送者 userId。
        # 它们是**平台给的事实**，与 peer_id 各有各的用处（peer_id 认会话，它们认卡片空间）。
        "conversation_id": str(data.get("conversationId") or ""),
        "display": str(data.get("conversationTitle") or data.get("senderNick") or sender),
        "user_id": sender,
        "msg_id": str(data.get("msgId") or ""),
        "reply_token": str(data.get("sessionWebhook") or ""),
        "raw": data,
    }


def webhook_body(text: str) -> Dict[str, Any]:
    """回话的 body：钉钉认的就是这个形状（``msgtype: text``）。"""
    return {"msgtype": "text", "text": {"content": str(text or "")}}


def card_space_id(kind: str, conversation_id: str, user_id: str) -> str:
    """卡片投到哪个「开放空间」—— 群聊 ``IM_GROUP.<openConversationId>``，
    单聊 ``IM_ROBOT.<userId>``。

    两样都没有就返回空串（调用方据此说「投不了」而不是发一份空 body）。**纯函数**：
    「哪种会话用什么前缀」这条判据能被门直接钉住，不用起连接。
    """
    if str(kind or "") == "room":
        conv = str(conversation_id or "").strip()
        return f"dtv1.card//IM_GROUP.{conv}" if conv else ""
    user = str(user_id or "").strip()
    return f"dtv1.card//IM_ROBOT.{user}" if user else ""


def card_track_id(stamp_ms: int, nonce: str) -> str:
    """卡片的 ``outTrackId``：**我们自己起的名字**，每次投放都必须不同。

    同一个 outTrackId 投两次 = 改那张卡（钉钉按它认卡片实例），所以两段正文要是
    撞了名字，后一段会把前一段盖掉。它同时也是将来做「流式更新」时的唯一把手。
    """
    return f"aw{int(stamp_ms)}{str(nonce or '')}"


def card_body(text: str, *, template_id: str, track_id: str, space_id: str,
              robot_code: str, group: bool, adaptive: bool = CARD_ADAPTIVE,
              key: str = CARD_KEY) -> Dict[str, Any]:
    """一次 ``createAndDeliver`` 的请求体 —— **纯函数**，形状直接被门钉住。

    三件拍板的事：
      * 正文整段绑到模版变量 ``content``（``cardData.cardParamMap[key]``）；
      * 宽度默认**自适应**（``config`` 变量里的 ``autoLayout``）；
      * 模版 ID 由人填 —— 空值这里不兜，调用方先拒（静默退回文字会让人以为 card 生效了）。

    两种「空间模型」都带上（支持转发）：创建实例时还不知道它会落到哪种会话里。
    单聊的 ``imRobotOpenDeliverModel`` **不带 spaceType** —— 与跑通过的那份参考实现
    一致；多填一个没验证过的枚举值，是拿「能不能发出去」赌一个猜测。
    """
    params: Dict[str, str] = {str(key): str(text or "")}
    if adaptive:
        params["config"] = json.dumps({"autoLayout": True}, separators=(",", ":"))
    body: Dict[str, Any] = {
        "cardTemplateId": str(template_id or ""),
        "outTrackId": str(track_id or ""),
        "cardData": {"cardParamMap": params},
        "openSpaceId": str(space_id or ""),
        "imGroupOpenSpaceModel": {"supportForward": True},
        "imRobotOpenSpaceModel": {"supportForward": True},
        "userIdType": 1,
    }
    if group:
        body["imGroupOpenDeliverModel"] = {"robotCode": str(robot_code or "")}
    else:
        body["imRobotOpenDeliverModel"] = {"robotCode": str(robot_code or "")}
    return body


def card_finalize_body(text: str, *, track_id: str, guid: str,
                       key: str = CARD_KEY, final: bool = True,
                       error: bool = False) -> Dict[str, Any]:
    """一次流式收尾的请求体 —— **纯函数**，形状直接被门钉住。

    三个拍板：
      * ``isFull: true`` —— **全量**覆盖，不是追加。我们不逐字推送，一次就把整段正文
        盖上去；增量语义要求「每次只加新的一段」，那是另一条路（真流式），这里不需要。
      * ``isFinalize: true`` —— 这才是「收尾」。缺了它，AI 卡片在钉钉客户端里永远
        停在「处理中」。
      * ``guid`` 一次一换 —— 钉钉拿它认「同一次流式会话」，复用会让两段被当成一段。

    正常收尾**只有这六个键**：``isError`` 不填 —— 它是「这次生成失败了」的语义，
    与正常收尾是两条相反的信号，多填一个就是告诉平台这张卡烂尾了。

    **只有一种情况填它**（``error=True``）：这一轮**不会有正文了**（超时没等到结果）。
    那时卡片必须带错误态收尾，否则它永远停在「处理中」—— 而「处理中」是一句谎话。
    第81轮用户拍板：状态由卡片自己担，不再另发一句「没等到结果，要不要再问一次」。
    """
    body: Dict[str, Any] = {
        "outTrackId": str(track_id or ""),
        "guid": str(guid or ""),
        "key": str(key),
        "content": str(text or ""),
        "isFull": True,
        "isFinalize": bool(final),
    }
    if error:
        body["isError"] = True
    return body


def _refused(raw: str) -> bool:
    """「HTTP 200 但业务说不」：回包里 ``success`` 为 false 就是没成。

    钉钉卡片那两条接口的回包都是 ``{"success": bool, ...}``。状态码只说「请求收到了」，
    200 + ``{"success": false}`` 照样一个像素都没投出去 —— 判成功要两样都齐。
    不是 JSON 就交给状态码说了算（**不因此**把一次成功的发送判成失败）。
    """
    try:
        thing = json.loads(str(raw or "") or "{}")
    except ValueError:
        return False
    return isinstance(thing, dict) and thing.get("success") is False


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
        # 已知「不吃流式」的卡片模版（键 = 模版 ID）。**没人配它** —— 第一次被平台
        # 拒就记住，此后对这个模版只做一阶段投放（见 ``_forget_streaming``）。
        self._no_streaming: set = set()

    @property
    def ready(self) -> bool:
        """能不能开始连 —— **只看这两项**（用户拍板的）。"""
        return bool(self.client_id and self.client_secret)

    @property
    def card_mode(self) -> bool:
        """回话用卡片还是文字。默认文字 —— **额外支持**，不改老用户看到的东西。"""
        return self.option_bool("card_mode", False)

    @property
    def _streaming(self) -> bool:
        """这个模版吃不吃「流式收尾」—— **没人配，第一次被拒就自己记住**。

        钉钉有两种模版：AI 互动卡片（投出去是流式态，必须再推一帧收尾，正文才显出来）
        和普通卡片（投出去就是最终态）。这件事**不进设置**：人对「我的模版是哪一种」
        没有可靠判断，而平台**被拒**这件事本身就是判据。第80轮用户拍板：
        「投放后收尾、先投一张应该是默认行为，不需放到设置」。
        """
        return self.card_template_id not in self._no_streaming

    def _forget_streaming(self, status: Any) -> bool:
        """收尾被拒 → 记下「这个模版不吃流式」；返回**是不是因为模版**被拒的。

        只认 400 / 403 / 404：模版 ID 不对、这个 ID 不是 AI 卡片、没开通卡片能力。
        401 是 accessToken 过期、5xx 是平台抖动 —— 把它们记成「模版不支持」，会让
        一张好用的 AI 卡片此后永久走一阶段（永远转圈）。判据要能自证，猜的不算。
        """
        try:
            code = int(status or 0)
        except (TypeError, ValueError):
            code = 0
        if code in (400, 403, 404):
            self._no_streaming.add(self.card_template_id)
            self.log.warning("卡片收尾被拒（HTTP %s）：把模版 %s 记成「不吃流式」，"
                             "此后只投一阶段", code, self.card_template_id)
            return True
        return False

    @property
    def card_template_id(self) -> str:
        """卡片模版 ID（人在设置页填）。

        card 模式下空着就**发不出去**：调用方 ``send_card`` 会明确拒绝并说明原因，
        而不是悄悄退回文字 —— 那样人只会以为卡片不好用。
        """
        return self.option("card_template_id", "").strip()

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
            # 收到一条真消息也是活证据（心跳那条在 _beat 里报 ——
            # pong 被 recv_text 吞掉，读循环根本看不见它）。
            self.state("alive")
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

    def _beat(self, ws: WebSocket) -> bool:
        """一次保活：还活着就 ping 一次、报一次活证据；安静太久就关掉它。

        判据是**收到过字节**（``ws.idle_for``），不是「我们发出去了」：
        钉钉的健康连接每 30 秒就有一次 ping/pong，而 pong 在 ``recv_text`` 里
        被吞掉、读循环看不见 —— 所以活证据只能问 socket。

        Returns:
            True = 这条连接还能用；False = 已经关掉，等 ``run()`` 重连。

        为什么静默久了要**关连接**：以前这里只 ``return``，于是半死的连接
        （对端不关、我们也不重连）会一直挂着，状态行还得靠 ``tick()`` 那条
        300 秒兜底去猜 —— 而那条兜底本该只给轮询类频道用（见 state.STALE）。
        现在把「断了自己会退避」这句话变成真的：关掉它，run() 那一圈就重连。
        """
        if float(getattr(ws, "idle_for", 0.0) or 0.0) >= STALE:
            self.log.warning("超过 %d 秒没从钉钉收到任何字节，"
                             "关掉这条连接让它重连", int(STALE))
            try:
                ws.close()
            except Exception:                # noqa: BLE001 - 关不掉也要重连
                pass
            return False
        self.state("alive")                  # 收到过东西 = 现在还在
        ws.ping()
        return True

    def _start_keepalive(self, ws: WebSocket) -> None:
        """定期发 ping：让 NAT / 服务端的空闲连接不被掐断。"""
        self._ping_stop = threading.Event()
        stop = self._ping_stop

        def _loop() -> None:
            while not stop.wait(30.0):
                try:
                    if not self._beat(ws):
                        return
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
    def _deliver_card(self, msg: Dict[str, Any], text: str,
                      token: str = "") -> tuple[bool, Dict[str, Any]]:
        """把一张卡**建出来投出去**（**不收尾**）→ ``(成没成, 细节)``。

        成功时 ``info["track"]`` 就是这张卡的 ``outTrackId`` —— 收尾认的只有它。
        模版 ID / 会话 id / accessToken 缺哪一样都当场说清，而不是发一份注定
        失败的 body。
        """
        template = self.card_template_id
        if not template:
            return False, {"error": "card 模式要求填模版 ID"}
        group = str((msg or {}).get("kind") or "") == "room"
        space = card_space_id(str((msg or {}).get("kind") or ""),
                              str((msg or {}).get("conversation_id") or ""),
                              str((msg or {}).get("user_id") or ""))
        if not space:
            return False, {"error": "card 模式缺会话 id，报文里没有 "
                                    "conversationId / 发送者 id"}
        if not token:
            try:
                token = self.access_token()
            except Exception as exc:            # noqa: BLE001 - 换不到就是发不出去
                self.log.warning("换 accessToken 失败：%s", exc)
                return False, {"error": "卡片换不到 accessToken"}
        track = card_track_id(int(time.time() * 1000), secrets.token_hex(4))
        payload = card_body(str(text or ""), template_id=template, track_id=track,
                            space_id=space, robot_code=self.robot_code, group=group)
        status, raw = post_json_status(
            CARD_API, payload, headers={"x-acs-dingtalk-access-token": token})
        info: Dict[str, Any] = {"http": status, "body": raw[:500], "track": track}
        # 200 + {"success": false} 也是失败：状态码只说「请求收到了」。
        if status not in (200, 201, 204) or _refused(raw):
            return False, {**info, "error": f"卡片投放失败 HTTP {status}"}
        return True, info

    def send_progress(self, msg: Dict[str, Any],
                      text: str = "") -> tuple[bool, Dict[str, Any]]:
        """先投一张「处理中」的卡 —— **「收到了，正在做」这件事必须有中间态**。

        第79轮用户的原话：「最终渲染是正常的，但似乎没有收到『处理中』这个状态」。
        原来卡片是**生成完之后**才一次投出去的：人先看到一片空白，然后突然出现
        一张完整答案。现在换成两阶段 —— 这里只投放（content 是占位文案），
        收尾交给 ``send_card``：它认 ``msg["_card_track"]``，把同一张卡盖成正文。

        **没有开关**（第80轮用户拍板）：card 模式开着就先投一张 —— 中间态是这件事
        的一部分，不是一个人要答的选项。唯一不做的情况是「这个模版已经证明不吃流式」
        （普通卡片模版投出去就是最终态，先投一张「处理中」会留在那里没人收尾）。
        投不出去也只是「这一声没发出来」，不影响后面的回答。
        """
        if not self.card_mode:
            return False, {"skipped": "文字模式没有「处理中」这条路"}
        if not self._streaming:
            return False, {"skipped": "这个模版不吃流式，投「处理中」会永远转圈"}
        if not isinstance(msg, dict):
            return False, {"error": "消息不是 dict，记不住那张卡"}
        ok, info = self._deliver_card(msg, text or CARD_PENDING)
        if not ok:
            return False, info
        track = str(info.get("track") or "")
        if not track:
            return False, {**info, "error": "投放回包里没有 outTrackId"}
        msg["_card_track"] = track
        return True, {**info, "pending": str(text or CARD_PENDING)}

    def send_status(self, msg: Dict[str, Any],
                    error: bool = False) -> tuple[bool, Dict[str, Any]]:
        """在**已经在转的那张卡**上收尾，把状态说出来 —— **不另发一条消息**。

        第81轮用户的原话：「这一句没等到结果（等了太久也没等到这一轮的结果）。
        要不要再问一次？ —— 这些话术现在不需要了，因为卡片已经有状态了」。
        卡片本来就是那个状态位：它从「处理中…」开始，该以正文或错误态结束。
        再补一条文字等于一句话说两遍，还把那句「要不要再问一次」塞进对话里。

        所以这里只做一件事：对 ``msg["_card_track"]`` 那张卡推一帧收尾，成功后把
        track 抹掉（这张卡已经结了）。

        **失败时 track 留着**：上层会退回一条文字，而那条文字走 ``send_card`` 时认
        这个 track —— 于是那张还在转的卡也能被同一段话收掉，不会留下没人管的卡。

        Returns:
            ``(做了没做, 细节)``。``False`` + ``skipped`` **不是错误**，是「这条频道
            没有状态位」—— 上层据此退回文字（那里人没有别的途径知道发生了什么）。
        """
        if not self.card_mode:
            return False, {"skipped": "文字模式没有状态位"}
        if not self._streaming:
            return False, {"skipped": "这个模版不吃流式，那张卡投出去就是最终态"}
        track = str((msg or {}).get("_card_track") or "")
        if not track:
            return False, {"skipped": "这个会话上没有正在转的卡"}
        try:
            token = self.access_token()
        except Exception as exc:               # noqa: BLE001 - 换不到就是做不了
            self.log.warning("状态收尾换不到 accessToken：%s", exc)
            return False, {"error": "换不到 accessToken"}
        ok, info = self._finalize_card(track, CARD_FAILED, token, error=error)
        if not ok:
            self.log.warning("状态收尾失败 HTTP %s（%s）", info.get("http"),
                             str(info.get("body") or "")[:200])
            # 被拒的理由要是「模版不吃流式」也照记：判据和正常收尾是同一条。
            info["no_streaming"] = self._forget_streaming(info.get("http"))
            return False, info
        msg.pop("_card_track", None)
        return True, info

    def send_text(self, msg: Dict[str, Any], text: str) -> tuple[bool, Dict[str, Any]]:
        """回那个会话：**card 模式走卡片，其余走文字**（额外支持，不是替换）。

        卡片这条路失败时**退回文字**，并在正文前面说一句为什么：一句话因为
        「卡片没发出去」而整条丢掉，比一句朴素的白底黑字糟得多。原因同时进日志
        （``self.log.warning``）与 ``info["card_error"]``。
        """
        body = str(text or "").strip()
        if not body:
            # 「处理中」那张卡已经投出去了：这一轮没有正文也得收尾，
            # 否则它在钉钉里永远转圈（比没回答更糟）。
            track = str((msg or {}).pop("_card_track", "") or "")
            if track and self.card_mode:
                try:
                    self._finalize_card(track, "（这一轮没有输出）",
                                        self.access_token())
                except Exception as exc:     # noqa: BLE001 - 收尾失败也不该炸
                    self.log.warning("空回答时收尾失败：%s", exc)
            return True, {"skipped": "没有内容可发"}
        if not self.card_mode:
            return self._send_plain(msg, body)
        ok, info = self.send_card(msg, body)
        if ok:
            return True, info
        # 已经用卡片送出去的那一段不能再发一次（会重复），只退剩下的那部分。
        done = int(info.get("sent") or 0)
        rest = body[done:]
        why = str(info.get("error") or "卡片没发出去")
        self.log.warning("卡片没发出去（%s），已送 %d 字，退回文字", why, done)
        if not rest:
            return False, {**info, "error": why}
        ok, info2 = self._send_plain(msg, f"（{why}，已改用文字）\n\n{rest}")
        # 卡片为什么没发出去，跟着这一条一起落进 channel.sent 的 detail ——
        # 界面上那句话只说「已改用文字」，查原因得能查到。
        return ok, {**info2, "card_error": why}

    def _finalize_card(self, track_id: str, text: str, token: str,
                       error: bool = False) -> tuple[bool, Dict[str, Any]]:
        """给一张刚投出去的卡**收尾** → ``(成了没成, 细节)``。

        成功判据两样都要：HTTP 2xx **且** 回包里 ``success`` 不是 false。
        ``guid`` 每次新起一份 —— 见 ``card_finalize_body`` 的注释。
        ``error=True`` 只在「这一轮不会有正文」时用（见 ``send_status``）。
        """
        payload = card_finalize_body(text, track_id=track_id,
                                     guid=secrets.token_hex(8), error=error)
        status, raw = put_json_status(
            CARD_STREAM_API, payload,
            headers={"x-acs-dingtalk-access-token": token})
        info: Dict[str, Any] = {"http": status, "body": raw[:500]}
        return (status in (200, 201, 204) and not _refused(raw)), info

    def send_card(self, msg: Dict[str, Any], text: str) -> tuple[bool, Dict[str, Any]]:
        """用 AI 卡片回那个会话 → ``(送到没送到, 细节)``。

        card 模式的几条规矩：模版 ID 必须有；正文绑 ``content``；宽度默认自适应；
        会话 id 从报文里取（群聊 ``openConversationId`` / 单聊发送者 ``userId``）。

        **两步，不是一步**：先 ``createAndDeliver`` 把卡建出来投出去，再
        ``PUT /v1.0/card/streaming`` 收尾（``isFull`` + ``isFinalize``）。少了第二步，
        AI 卡片在钉钉客户端里**永远停在「处理中」** —— 正文等于没送到人手里。

        **两步都不是开关**（第80轮用户拍板）。普通卡片模版用不上流式这件事由平台
        自己说：收尾被拒就记进 ``_no_streaming``，此后对它只做一阶段投放。

        **如果这张卡已经被 ``send_progress`` 投出去了**（``msg["_card_track"]``），
        这里不再投第二张：直接对那张卡收尾，把「处理中…」盖成正文。人看到的是
        同一张卡在长大，而不是先空白、再凭空冒出第二张。超长正文照旧分块 ——
        第一块收尾到占位卡，其余块各投各的。

        失败时 ``info["sent"]`` 是**已经真的能被看见的字数** —— 上层据此只把剩下的
        退回文字，不重复。收尾失败的那一块**不算送出去**：卡还在转圈，人看不见正文。
        """
        template = self.card_template_id
        if not template:
            return False, {"error": "card 模式要求填模版 ID", "sent": 0}
        group = str((msg or {}).get("kind") or "") == "room"
        space = card_space_id(str((msg or {}).get("kind") or ""),
                              str((msg or {}).get("conversation_id") or ""),
                              str((msg or {}).get("user_id") or ""))
        if not space:
            return False, {"sent": 0,
                           "error": "card 模式缺会话 id，报文里没有 conversationId / 发送者 id"}
        try:
            token = self.access_token()
        except Exception as exc:                   # noqa: BLE001 - 换不到就是发不出去
            self.log.warning("换 accessToken 失败：%s", exc)
            return False, {"sent": 0, "error": "卡片换不到 accessToken"}
        body = str(text or "")
        # 「处理中」那张卡只认一次：pop 掉，下一块正文才不会又盖回它身上。
        pending = str((msg or {}).pop("_card_track", "") or "")
        info: Dict[str, Any] = {}
        for start in range(0, len(body), TEXT_CHUNK):
            chunk = body[start:start + TEXT_CHUNK]
            if pending:
                track, pending = pending, ""
                info = {"track": track, "reused": True}
                # 占位卡里只有「处理中」：收不了尾就等于正文没送到人手里，
                # 所以这一步**不能省**，也不能当成功。
                ok, fin = self._finalize_card(track, chunk, token)
                info["finalize"] = fin
                if not ok:
                    why = f"卡片收尾失败 HTTP {fin.get('http')}"
                    self.log.warning("%s（%s）", why,
                                     str(fin.get("body") or "")[:200])
                    # 被拒的理由要是「模版不吃流式」，记下来 —— 下一轮不再投占位卡。
                    info["no_streaming"] = self._forget_streaming(fin.get("http"))
                    # `sent` 停在 start：这一块不算送出去，正文整块退回文字。
                    return False, {**info, "sent": start, "error": why}
                info["sent"] = start + len(chunk)
                continue
            # outTrackId 是两步之间**唯一的把手**：收尾认的就是它。
            track = card_track_id(int(time.time() * 1000), secrets.token_hex(4))
            payload = card_body(
                chunk, template_id=template, track_id=track,
                space_id=space, robot_code=self.robot_code, group=group)
            status, raw = post_json_status(
                CARD_API, payload,
                headers={"x-acs-dingtalk-access-token": token})
            info = {"http": status, "body": raw[:500], "sent": start, "track": track}
            # 200 + {"success": false} 也是失败：状态码只说「请求收到了」。
            if status not in (200, 201, 204) or _refused(raw):
                return False, {**info, "error": f"卡片投放失败 HTTP {status}"}
            # 这一步**不是可选项**：AI 卡片的正文要等收尾帧才显出来。
            # 但平台若明确说这个模版不吃流式（400/403/404），那是普通卡片模版 ——
            # 正文这次**已经**随投放进去了（投出去就是最终态），记下来、按送到了算，
            # **不**退回文字（那会让人看见两遍同一段话）。此后对它只投一阶段。
            if self._streaming:
                ok, fin = self._finalize_card(track, chunk, token)
                info["finalize"] = fin
                if not ok:
                    why = f"卡片收尾失败 HTTP {fin.get('http')}"
                    self.log.warning("%s（%s）", why,
                                     str(fin.get("body") or "")[:200])
                    if not self._forget_streaming(fin.get("http")):
                        # 不是「模版不吃流式」能解释的失败 → 这张卡还可能在转圈，
                        # 不能对上层说成功（`sent` 停在 start，正文整块退回文字）。
                        return False, {**info, "error": why}
                    info["no_streaming"] = True
            info["sent"] = start + len(chunk)
        return True, info

    def _send_plain(self, msg: Dict[str, Any], text: str) -> tuple[bool, Dict[str, Any]]:
        """老路：``sessionWebhook`` + ``msgtype: text``，按 4000 字分条。

        「没送到」包括：没有 sessionWebhook、webhook 过期（HTTP 400 / 410，正文里
        通常带 errcode 310000）、非 2xx。空文本不算失败（本来就没有要发的东西）。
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
