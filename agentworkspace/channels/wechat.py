"""微信频道：**个人微信** —— iLink Bot（扫码登录 → 长轮询收 → HTTP 回）。

**先说清楚这条路是什么**：它不是企业微信，也不是公众号，而是微信里那个「机器人」
通道（``ilinkai.weixin.qq.com``）。用微信扫一下码，这个号就成为「小助理」的入口：

    GET  /ilink/bot/get_bot_qrcode?bot_type=3          → 拿二维码
    GET  /ilink/bot/get_qrcode_status?qrcode=…         → confirmed / expired
    POST /ilink/bot/getupdates                         → 长轮询收（服务端挂 35s）
    POST /ilink/bot/sendmessage                        → 回（要带回消息里的 context_token）

所以它**不需要公网地址**，只要能出网 —— 与钉钉 Stream 同一条取舍：桌面端拿不到
公网回调，出站长连接与长轮询是唯一不需要人做内网穿透的两条路。

**能做什么、不能做什么（如实写在这里，因为它决定设置页怎么写）**：

  * 收：文本 / 语音（有识别文案就用它，没有给 ``[语音]``）/ 图片与文件只留占位符；
  * 发：文本，长回答按行切成多条（单条上限 1500 字符）；
  * **图片与文件暂不发不收**（参考实现里那部分是 AES-128-ECB 加解密 + CDN 上传，
    这一版刻意不做：先把「说一句话、回一句话」跑通，媒体是 P1）；
  * ``context_token`` **只能回最近说过话的那个会话**，且有 10 条上限 —— 所以
    「过一会儿主动找某人」这件事在这条路上不成立，别在设置页里许这个诺。

**token 落盘位置**：``<workspace>/channels/<name>.json``（不是 ``config.json``）。
凭据是人的配置，token 是运行时状态 —— 放一起会让「备份配置」等于「泄露登录态」。
"""

from __future__ import annotations

import base64
import json
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from .base import Channel
from .net import HttpError, get_json, post_json
from . import qr as qrmod

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.0.1"
GETUPDATES_TIMEOUT = 45.0      # 服务端长轮询上限 35s，留点余量
QRCODE_STATUS_TIMEOUT = 60.0   # 扫码状态查询本身也是长轮询
DEFAULT_TIMEOUT = 15.0
MAX_SEEN = 2000                # 去重集合上限（够覆盖一次重连的重复投递）
TEXT_DEDUP_TTL = 30.0          # 同人同文本 30 秒内只处理一次
MAX_TEXT_CHUNK = 1500          # 单条回复的字符上限，长回答分多条发

_ITEM_PLACEHOLDER = {
    "image_item": "[图片]",
    "voice_item": "[语音]",
    "video_item": "[视频]",
    "file_item": "[文件]",
    "emoji_item": "[表情]",
}


def _as_dict(value: Any) -> Dict[str, Any]:
    """非 dict 一律当空 dict —— `item_list` 里的 `text_item` 未必是对象。"""
    return value if isinstance(value, dict) else {}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def make_headers(bot_token: str = "") -> Dict[str, str]:
    """iLink 请求头：``X-WECHAT-UIN`` 是随机数（防重放），有 token 就带 Bearer。"""
    uin = base64.b64encode(str(secrets.randbelow(0xFFFFFFFF)).encode()).decode()
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": uin,
    }
    if bot_token:
        headers["Authorization"] = f"Bearer {bot_token}"
    return headers


def extract_text(item_list: List[Dict[str, Any]]) -> str:
    """``item_list`` → 一段文本（媒体给占位符，语音优先用它自带的识别文案）。"""
    parts: List[str] = []
    for item in (item_list if isinstance(item_list, list) else []):
        if not isinstance(item, dict):
            continue
        text_item = _as_dict(item.get("text_item"))
        if text_item and _as_int(item.get("type"), 1) == 1:
            text = str(text_item.get("text") or "").strip()
            if text:
                parts.append(text)
            continue
        voice = _as_dict(item.get("voice_item"))
        if voice:
            asr = str(_as_dict(voice.get("text_item")).get("text") or "").strip()
            parts.append(asr or "[语音]")
            continue
        file_item = _as_dict(item.get("file_item"))
        if file_item:
            name = str(file_item.get("file_name") or "").strip()
            parts.append(f"[文件] {name}".strip())
            continue
        for key, placeholder in _ITEM_PLACEHOLDER.items():
            # **判键在不在，不判值真不真**：`{"image_item": {}}` 里的空 dict 是
            # falsy，拿它当条件会让「只发了一张图」的消息变成空消息、整条被丢。
            if key in item and item.get(key) is not None:
                parts.append(placeholder)
                break
    return "\n".join(p for p in parts if p).strip()


def parse_inbound(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """一条 iLink 消息 → 统一的消息 dict；不是「用户发给机器人」的返回 None。

    ``message_type``：1 = 用户 → 机器人（收），2 = 机器人 → 用户（我们自己发的回声）。
    **只认 1**：不然自己发出去的话会被当成用户说的再处理一遍，然后无限回下去。
    """
    if not isinstance(msg, dict):
        return None
    if _as_int(msg.get("message_type")) != 1:
        return None
    text = extract_text(msg.get("item_list") or [])
    if not text:
        return None
    from_user = str(msg.get("from_user_id") or "")
    group = str(msg.get("group_id") or "")
    return {
        "text": text,
        "kind": "room" if group else "user",
        "peer_id": group or from_user,
        "display": str(msg.get("from_user_nickname") or from_user),
        "user_id": from_user,
        "msg_id": str(msg.get("msg_id") or msg.get("context_token") or ""),
        "reply_token": str(msg.get("context_token") or ""),
        "raw": msg,
    }


def split_text(text: str, limit: int = MAX_TEXT_CHUNK) -> List[str]:
    """按行切分长文本（尽量不把一句话劈开），每段不超过 ``limit``。"""
    body = str(text or "")
    if len(body) <= limit:
        return [body] if body else []
    out: List[str] = []
    buf = ""
    for line in body.splitlines(keepends=True):
        while len(line) > limit:                 # 单行超长：硬切
            if buf:
                out.append(buf)
                buf = ""
            out.append(line[:limit])
            line = line[limit:]
        if len(buf) + len(line) > limit:
            out.append(buf)
            buf = ""
        buf += line
    if buf:
        out.append(buf)
    return [x for x in out if x]


def send_payload(user_id: str, context_token: str, text: str) -> Dict[str, Any]:
    """``sendmessage`` 的 body：微信认的就是这个形状。

    ``message_type`` 2 = BOT、``message_state`` 2 = FINISH（一条完整消息）。
    ``client_id`` 每条一个 uuid：重发同一条会被对方看到两条 —— 这不是幂等接口。
    """
    return {
        "msg": {
            "from_user_id": "",
            "to_user_id": str(user_id),
            "client_id": str(uuid.uuid4()),
            "message_type": 2,
            "message_state": 2,
            "context_token": str(context_token),
            "item_list": [{"type": 1, "text_item": {"text": str(text)}}],
        },
        "base_info": {"channel_version": CHANNEL_VERSION},
    }


class WeChat(Channel):
    """个人微信（iLink Bot）。**扫码是唯一入口** —— 没有第二个可填的字段。"""

    type = "wechat"

    def __init__(self, name: str, options: Dict[str, Any], **kwargs: Any) -> None:
        super().__init__(name, options, **kwargs)
        self._state: Dict[str, Any] = {}
        self._state_lock = threading.Lock()
        self._seen: Dict[str, float] = {}
        self._text_seen: Dict[str, float] = {}
        self._login_lock = threading.Lock()
        self._qr_png = b""
        self._qr_note = ""
        self._qr_at = 0.0
        self.login_timeout = float(self.option("login_timeout", "300") or 300)

    # -- 状态文件 -------------------------------------------------------
    @property
    def state_path(self) -> Path:
        """token 与游标落在哪 —— 由总管注入（``_state_dir``），不在配置项里。"""
        folder = Path(self.option("_state_dir", ".") or ".")
        return folder / f"{self.name}.json"

    def _load_state(self) -> None:
        self._state = {}
        path = self.state_path
        if not path.exists():
            return
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except Exception:                       # noqa: BLE001 - 坏档就当没登录过
            self.log.warning("token 文件读不出来，将重新扫码：%s", path)
            return
        self._state = loaded if isinstance(loaded, dict) else {}

    def _save_state(self) -> None:
        """原子写：同目录 .tmp 写好再 replace。

        这个文件**每条消息都更新**（游标），而且 ``_load_state`` 对坏档的处置是
        「当没登录过」—— 半截 JSON 的代价是一次重扫码。``replace`` 是同卷原子替换
        （Windows 上走 ``os.replace``，能覆盖已存在的目标），所以宁可多一次写。

        与 ``channels/config.py`` 的 ``_write`` 同一条判据：**落盘要么是旧值，
        要么是新值，不能是半截。**
        """
        with self._state_lock:
            path = self.state_path
            tmp = path.with_name(path.name + ".tmp")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
                tmp.replace(path)
            except Exception as exc:            # noqa: BLE001
                self.log.warning("token 文件写入失败：%s", exc)

    @property
    def bot_token(self) -> str:
        return str(self._state.get("bot_token") or "")

    @property
    def base_url(self) -> str:
        return str(self._state.get("base_url") or DEFAULT_BASE_URL).rstrip("/")

    @property
    def ready(self) -> bool:
        """已扫码（有 token）= 可以开始收消息。"""
        return bool(self.bot_token)

    # -- 登录（扫码）----------------------------------------------------
    def qr_png(self) -> bytes:
        """最近一次拿到的二维码图片（设置页的 ``<img>`` 用）。"""
        return self._qr_png

    def qr_info(self) -> Dict[str, Any]:
        return {"png_len": len(self._qr_png), "note": self._qr_note,
                "at": self._qr_at}

    def login(self) -> bool:
        """扫码登录：换二维码 → 落一张 PNG → 轮询状态 → 存 token。

        返回 ``True`` = 已登录。**失败不改状态、不抛到线程外**：调用方（设置页那条
        路由 / 总管的重连线程）只需要知道「成没成」，原因写在 ``self.error`` 里。
        """
        if not self._login_lock.acquire(blocking=False):
            return False                        # 已经有人在等了，别开第二张码
        try:
            self._load_state()
            if self.bot_token:
                return True
            self.state("login", "正在拿二维码…")
            try:
                data = get_json(f"{self.base_url}/ilink/bot/get_bot_qrcode",
                                params={"bot_type": 3}, headers=make_headers(""),
                                timeout=DEFAULT_TIMEOUT)
            except HttpError as exc:
                self.state("backoff", f"拿二维码失败：{exc}")
                return False
            qrcode = str((data or {}).get("qrcode") or "").strip()
            content = str((data or {}).get("qrcode_img_content") or "")
            if not qrcode:
                self.state("backoff", f"平台没给二维码：{data}")
                return False
            png, note = qrmod.content_to_png(content or qrcode)
            self._qr_png, self._qr_note, self._qr_at = png, note, time.time()
            if not png:
                self.state("backoff", "二维码拿不到也画不出来，请再点一次")
                return False
            self.state("login", f"请用微信扫码（{note}）")
            return self._wait_scan(qrcode)
        finally:
            self._login_lock.release()

    def _wait_scan(self, qrcode: str) -> bool:
        """轮询扫码状态直到 confirmed / expired / 超时。"""
        deadline = time.time() + self.login_timeout
        while time.time() < deadline and not self.stopping:
            try:
                status = get_json(f"{self.base_url}/ilink/bot/get_qrcode_status",
                                  params={"qrcode": qrcode},
                                  headers=make_headers(""),
                                  timeout=QRCODE_STATUS_TIMEOUT)
            except HttpError as exc:
                self.log.warning("扫码状态查询失败（重试）：%s", exc)
                self._stop.wait(2)
                continue
            state = str((status or {}).get("status") or "")
            if state == "confirmed":
                token = str((status or {}).get("bot_token") or "")
                if not token:
                    self.state("backoff", "扫码已确认，但平台没给 bot_token")
                    return False
                self._state["bot_token"] = token
                self._state["base_url"] = (str((status or {}).get("baseurl") or "")
                                           or self.base_url).rstrip("/")
                self._save_state()
                self.state("online", "", {"base_url": self.base_url})
                return True
            if state == "expired":
                self.state("expired", "二维码已过期，请重新生成")
                return False
            # 其余状态（等待扫码 / 已扫码待确认）平台没给固定枚举 —— **原样记着**，
            # 别替它编一个词（“原样透传”那条口径：不挑字段、不改写）。
            if state:
                self.state("login", f"等待扫码（平台状态：{state}）")
            self._stop.wait(1.5)
        self.state("expired", "等扫码超时，请重新生成")
        return False

    # -- 收 -------------------------------------------------------------
    def run(self) -> None:
        self._load_state()
        if not self.ready:
            if not self.login():
                return                          # 没登上：交给总管等下一次
        cursor = str(self._state.get("get_updates_buf") or "")
        backoff = 3.0
        while not self.stopping:
            try:
                data = post_json(f"{self.base_url}/ilink/bot/getupdates", {
                    "get_updates_buf": cursor,
                    "base_info": {"channel_version": CHANNEL_VERSION},
                }, headers=make_headers(self.bot_token), timeout=GETUPDATES_TIMEOUT)
            except HttpError as exc:
                self.state("backoff", f"收消息失败，{int(backoff)} 秒后重试：{exc}")
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            backoff = 3.0
            self.state("online", "", {"base_url": self.base_url})
            data = data if isinstance(data, dict) else {}
            msgs = data.get("msgs") or []
            if not isinstance(msgs, list):
                msgs = []
            for raw in msgs:
                # 逐条兜底：一条读不懂的消息只丢它自己。异常逸出 while 会杀掉这条
                # 轮询线程，而线程一死这个号就永久离线了。
                try:
                    msg = parse_inbound(raw)
                    if msg is None or self._duplicate(msg):
                        continue
                except Exception as exc:        # noqa: BLE001
                    self.log.warning("跳过一条读不懂的消息：%s", exc)
                    continue
                self.emit(msg)
            new_cursor = str(data.get("get_updates_buf") or "")
            if new_cursor and new_cursor != cursor:
                cursor = new_cursor
                self._state["get_updates_buf"] = cursor
                self._save_state()

    def _duplicate(self, msg: Dict[str, Any]) -> bool:
        """两级去重：消息 id（重连重复投递）+ 同人同文本（游标回退时重复）。"""
        now = time.time()
        key = str(msg.get("msg_id") or "")
        if key:
            if key in self._seen:
                return True
            self._seen[key] = now
            while len(self._seen) > MAX_SEEN:
                self._seen.pop(min(self._seen, key=lambda k: self._seen[k]))
        text_key = f"{msg.get('user_id')}:{hash(msg.get('text'))}"
        last = self._text_seen.get(text_key)
        self._text_seen[text_key] = now
        while len(self._text_seen) > MAX_SEEN:
            self._text_seen.pop(min(self._text_seen, key=lambda k: self._text_seen[k]))
        return bool(last and now - last < TEXT_DEDUP_TTL)

    # -- 发 -------------------------------------------------------------
    def send_text(self, msg: Dict[str, Any], text: str) -> tuple[bool, Dict[str, Any]]:
        """回那个会话。**一个字都没送到时回 False**（总管据此不标 ✅）。"""
        token = str((msg or {}).get("reply_token") or "")
        user_id = str((msg or {}).get("user_id") or "")
        if not token:
            return False, {"error": "这条消息没带 context_token，回不回去"}
        if not user_id:
            return False, {"error": "这条消息没有发送者 id"}
        body = str(text or "").strip()
        if not body:
            return True, {"skipped": "没有内容可发"}
        info: Dict[str, Any] = {}
        for chunk in split_text(body):
            try:
                resp = post_json(f"{self.base_url}/ilink/bot/sendmessage",
                                 send_payload(user_id, token, chunk),
                                 headers=make_headers(self.bot_token),
                                 timeout=DEFAULT_TIMEOUT)
            except HttpError as exc:
                return False, {"error": f"发送失败：{exc}"}
            resp = resp if isinstance(resp, dict) else {}
            info = {"ret": resp.get("ret"), "errmsg": resp.get("errmsg")
                    or resp.get("err_msg")}
            if _as_int(resp.get("ret")) != 0:
                return False, info
        return True, info

    # -- 自检 -----------------------------------------------------------
    def test(self) -> Dict[str, Any]:
        """验一次：打一次 ``getupdates``，返回 ``ret == 0`` 就是「token 还有效」。

        **不真发消息给人的朋友** —— 这是「测一下凭据」该有的边界。
        """
        self._load_state()
        if not self.ready:
            return {"ok": False, "message": "还没扫码绑定", "denied": False}
        try:
            data = post_json(f"{self.base_url}/ilink/bot/getupdates", {
                "get_updates_buf": str(self._state.get("get_updates_buf") or ""),
                "base_info": {"channel_version": CHANNEL_VERSION},
            }, headers=make_headers(self.bot_token), timeout=GETUPDATES_TIMEOUT)
        except HttpError as exc:
            return {"ok": False, "message": f"平台拒绝了：{exc}",
                    "detail": {"error": f"{type(exc).__name__}: {exc}"},
                    "denied": getattr(exc, "status", 0) in (400, 401, 403)}
        data = data if isinstance(data, dict) else {}
        ret = _as_int(data.get("ret"))
        if ret != 0:
            return {"ok": False, "message": f"平台回了个 ret={ret}",
                    "detail": data,
                    "denied": ret in (40001, 40014, 42001)}
        return {"ok": True, "message": "token 还有效（长轮询回了一次）",
                "detail": {"ret": ret}}

    def stop(self) -> None:
        self._stop.set()


def host_of(url: str) -> str:
    """地址的主机名（设置页只显示这个 —— 完整地址里可能带 ticket）。"""
    return urlsplit(str(url or "")).hostname or ""
