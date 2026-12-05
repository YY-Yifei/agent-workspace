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

  * 收：文本 / 语音（有识别文案就用它，没有给 ``[语音]``）/ **图片进模型** /
    **文件落到 assets/ 并把路径写进正文**；
  * 发：文本（长回答按行切成多条，单条上限 1500 字符）/ **图片与文件**；
  * 媒体要过 iLink 的两条加密路：**收**是 ``media.encrypt_query_param`` 给出下载凭证
    （内容 AES-128-ECB 加密，密钥在 ``aeskey`` / ``media.aes_key`` 里）；**发**是
    ``getuploadurl`` 登记 → AES-128-ECB 加密 → POST 微信 CDN → 从响应头
    ``x-encrypted-param`` 取回落点 → 再发一条 ``image_item`` / ``file_item``。
    AES 是自己实现的（``channels/aes.py``，纯标准库）—— 为了发一张图要求用户
    再装 pycryptodome，那不是这个项目的取舍；
  * ``context_token`` **只能回最近说过话的那个会话**，且有 10 条上限 —— 所以
    「过一会儿主动找某人」这件事在这条路上不成立，别在设置页里许这个诺。

**token 落盘位置**：``<workspace>/channels/<name>.json``（不是 ``config.json``）。
凭据是人的配置，token 是运行时状态 —— 放一起会让「备份配置」等于「泄露登录态」。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlsplit

from .. import media as mediamod
from .base import Channel
from .net import HttpError, get_bytes, get_json, post_json, post_bytes
from . import aes as aesmod
from . import assets as assetsmod
from . import qr as qrmod

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.0.1"
GETUPDATES_TIMEOUT = 45.0      # 服务端长轮询上限 35s，留点余量
QRCODE_STATUS_TIMEOUT = 60.0   # 扫码状态查询本身也是长轮询
DEFAULT_TIMEOUT = 15.0
MAX_SEEN = 2000                # 去重集合上限（够覆盖一次重连的重复投递）
TEXT_DEDUP_TTL = 30.0          # 同人同文本 30 秒内只处理一次
MAX_TEXT_CHUNK = 1500          # 单条回复的字符上限，长回答分多条发

#: 媒体走两个**不同的主机**：收发消息在 ``ilinkai``，正文走 CDN。
CDN_BASE = "https://novac2c.cdn.weixin.qq.com/c2c"
MEDIA_IMAGE = 1                # `getuploadurl` 的 media_type：图片
MEDIA_FILE = 3                 # 同上：文件
MEDIA_TIMEOUT = 20.0           # 下载**一份**媒体的时间预算
MEDIA_DEADLINE = 45.0          # 一条消息里所有媒体的总预算（投递线程不该被图拖住）
UPLOAD_TIMEOUT = 60.0          # 传一份媒体（加密后的字节）的预算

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


def extract_media(item_list: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """挑出 ``item_list`` 里的图片与文件，给出「下载 + 解密」要用的那几个值。

    按**字段存在性**判（有 ``image_item`` 就是图），不看 ``type`` 判别符：判别符
    是对方的一句话，字段才是我们真要用的东西；两者不一致时以字段为准，判别符
    写错了那张图也还能收下来。

    只返回**引用**不下载：``parse_inbound()`` 保持纯函数（可单独测、不联网），
    下载那一步在频道里做（``WeChat._absorb_media()``）。

    两个密钥字段都带着，怎么选在 :func:`decrypt_key`：
      * ``image_item.aeskey``：16 字节密钥的 **hex**
      * ``media.aes_key``：**base64**，里面可能是 16 字节原始密钥，也可能是一串 hex
    """
    out: List[Dict[str, str]] = []
    for item in (item_list if isinstance(item_list, list) else []):
        if not isinstance(item, dict):
            continue
        image = _as_dict(item.get("image_item"))
        if image:
            media = _as_dict(image.get("media"))
            out.append({
                "kind": "image",
                "name": "",
                "enc": str(media.get("encrypt_query_param") or ""),
                "aeskey_hex": str(image.get("aeskey") or ""),
                "aes_key": str(media.get("aes_key") or ""),
            })
            continue
        file_item = _as_dict(item.get("file_item"))
        if file_item:
            media = _as_dict(file_item.get("media"))
            out.append({
                "kind": "file",
                "name": str(file_item.get("file_name") or ""),
                "enc": str(media.get("encrypt_query_param") or ""),
                "aeskey_hex": "",
                "aes_key": str(media.get("aes_key") or ""),
            })
    return out


def decrypt_key(spec: Dict[str, str]) -> bytes:
    """这份媒体的 AES-128 密钥（空 = 内容没加密，别去解）。

    认不出就返回空：**宁可按「认不出」拒掉，也不拿错密钥去解** —— 解错的 AES
    不会报错，只会得到一团垃圾，然后它以「不是图片」的名义被拒，真正的原因
    （密钥不对）从此查不出来。
    """
    hex_key = str((spec or {}).get("aeskey_hex") or "").strip()
    if hex_key:
        try:
            key = bytes.fromhex(hex_key)
        except ValueError:
            key = b""
        if len(key) == 16:
            return key
    raw_b64 = str((spec or {}).get("aes_key") or "").strip()
    if not raw_b64:
        return b""
    try:
        raw = base64.b64decode(raw_b64, validate=True)
    except (ValueError, TypeError):
        return b""
    if len(raw) == 16:
        return raw
    if len(raw) == 32:                 # 一串 hex（官方 SDK 两种都发过）
        try:
            return bytes.fromhex(raw.decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            return b""
    return b""


def send_media_payload(kind: str, up: Dict[str, Any], name: str = "") -> Dict[str, Any]:
    """一条媒体消息里的 ``item_list`` 那一项 —— **纯函数**，形状可以被门断言。

    ``kind``：``image`` → type 2 + ``image_item``；其余 → type 4 + ``file_item``。
    发错类型对方看到的是「一个打不开的文件」，而这判不出来（本地一切正常）。
    """
    media = {"encrypt_query_param": up["encrypt_query_param"],
             "aes_key": up["aes_key"],
             "encrypt_type": 1}
    if kind == "image":
        return {"type": 2, "image_item": {"media": media, "mid_size": up["size"]}}
    return {"type": 4, "file_item": {"media": media,
                                     "file_name": str(name or "文件"),
                                     "len": str(up["size"])}}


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

    # -- 媒体（收）------------------------------------------------------
    @property
    def data_dir(self) -> Path:
        """收进来的媒体落哪 —— 由总管注入（``_data_dir`` = 工作区根）。"""
        return Path(self.option("_data_dir", ".") or ".")

    def assets_dir(self) -> Path:
        return assetsmod.assets_dir(self.data_dir)

    def _download_url(self, spec: Dict[str, str]) -> str:
        """一条媒体引用 → 能 GET 的地址（空串 = 这条没带下载凭证）。

        **只认 ``media.encrypt_query_param``**，绝不回退到消息里别的 URL：那是
        不可信输入，而 ``urlopen()`` 会跟随重定向 —— 一条消息就能让进程去 GET
        内网 / 云 metadata 地址。凭证是协议给的唯一正路。

        参数名里那个 ``encrypted_`` 不能少：它是 CDN 的固定拼法，少一个字母就是
        404，而 404 在日志里看起来和「这张图过期了」一模一样。
        """
        enc = str((spec or {}).get("enc") or "").strip()
        if not enc:
            return ""
        return f"{CDN_BASE}/download?encrypted_query_param={quote(enc, safe='')}"

    def _fetch_media(self, spec: Dict[str, str],
                     timeout: float) -> tuple[Optional[bytes], str]:
        """下载并按需解密一份媒体 → ``(字节, 未收到的原因)``；成功时原因为空串。

        大小闸在下载时而不是下载后（``get_bytes(max_bytes=…)`` 读到超限就停），
        不为一份会被拒的内容先读进几 MB 内存。

        失败原因里**不带地址** —— 它含一份下载凭证，而这句话会进正文 → 模型
        上下文 → 可能原样回给对方。详情只进日志。
        """
        url = self._download_url(spec)
        if not url:
            return None, "1 份媒体未接收（消息里没有下载凭证）"
        try:
            data = get_bytes(url, timeout=timeout, max_bytes=assetsmod.MAX_MEDIA_BYTES)
        except Exception as exc:            # noqa: BLE001 - 收图失败不该连文字一起丢
            self.log.warning("微信收媒体失败：%s", exc)
            status = getattr(exc, "status", 0)
            code = f"，HTTP {status}" if status else ""
            return None, f"1 份媒体未接收（下载失败{code}）"
        key = decrypt_key(spec)
        if len(key) == 16:
            try:
                data = aesmod.decrypt(data, key)
            except ValueError as exc:       # 密文不是整块 / 补位不合法
                return None, f"1 份媒体未接收（解密失败：{exc}）"
        if not data:
            return None, "1 份媒体未接收（内容是空的）"
        return data, ""

    def _absorb_media(self, msg: Dict[str, Any], raw: Dict[str, Any]) -> None:
        """把这条消息里的图与文件收下来，挂到 ``msg`` 上；失败写进正文。

        **不抛异常**：收媒体是轮询线程上的额外工作，一份失败不该把文字一起丢掉
        —— 而「为什么没收到」必须说出来：静默少一张图与丢消息是同一种感受。
        """
        specs = extract_media(_as_dict(raw).get("item_list") or [])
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
            # 上一张码（可能早就过期）别再摆着：新的一次登录先把它清掉。
            # 否则「再点一次」时，人看到的是上一次那张已经扫不动的图 ——
            # 而状态字却写着「正在拿二维码」，两句话互相矛盾。
            self._qr_png, self._qr_note, self._qr_at = b"", "", 0.0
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
                self._qr_png = b""          # 过期的码不该还挂在界面上让人扫
                self.state("expired", "二维码已过期，请重新生成")
                return False
            # 其余状态（等待扫码 / 已扫码待确认）平台没给固定枚举 —— **原样记着**，
            # 别替它编一个词（“原样透传”那条口径：不挑字段、不改写）。
            if state:
                self.state("login", f"等待扫码（平台状态：{state}）")
            self._stop.wait(1.5)
        self._qr_png = b""              # 同上：等超时了，那张码也已经没用了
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
                    if msg is None:
                        continue
                    # 「有没有媒体」必须在**去重之前**知道：连发三张图，三句正文
                    # 都是「[图片]」—— 按「同人同文本」去重会把后两张吃掉，而它们
                    # 是完全不同的两张图。所以先去判有没有媒体，再进去重。
                    msg["has_media"] = bool(
                        extract_media(_as_dict(raw).get("item_list") or []))
                    if self._duplicate(msg):
                        continue
                    # 媒体在**投递前**收好：交给总管的必须是一份完整的事实
                    # （文字 + 已经落在盘上的图），否则小助理只会看到 [图片]。
                    self._absorb_media(msg, raw)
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
        # 带媒体的消息不走「同人同文本」这条：三张不同的图，正文都是「[图片]」。
        # 消息 id 那一道照样管着「平台重投同一条」。
        if msg.get("has_media"):
            return False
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

    # -- 媒体（发）------------------------------------------------------
    def _upload_media(self, data: bytes, media_type: int, user_id: str) -> Dict[str, Any]:
        """把一份文件加密后传到微信 CDN，返回拼 ``image_item`` / ``file_item`` 要用的值。

        协议（与参考实现一致）：先 ``getuploadurl`` 登记 filekey / md5 / 原始大小 /
        加密后大小 / AES 密钥，再把 **AES-128-ECB 加密后**的字节 POST 到 CDN。
        「文件落在哪」由 CDN 用响应头 ``x-encrypted-param`` 告知，正文可能是空的
        —— 所以这条路要用 ``post_bytes()`` 而不是 ``post_json()``。

        **aes_key 有三种编码，三种都得写对**：调 API 用 hex（32 字符）；拼进消息用
        ``base64(hex)``；真正拿去加密的是那 16 个原始字节。少写对一个，对面解不开，
        而本地一切看起来都正常（长度对、不抛异常、图片是一块灰色）。
        """
        if not data:
            raise RuntimeError("空文件不上传")
        key_raw = secrets.token_bytes(16)
        key_hex = key_raw.hex()
        filekey = secrets.token_hex(16)
        encrypted = aesmod.encrypt(data, key_raw)
        resp = post_json(f"{self.base_url}/ilink/bot/getuploadurl", {
            "filekey": filekey,
            "media_type": media_type,
            "to_user_id": user_id,
            "rawsize": len(data),
            "rawfilemd5": hashlib.md5(data).hexdigest(),
            "filesize": len(encrypted),
            "aeskey": key_hex,
            "no_need_thumb": True,
            "base_info": {"channel_version": CHANNEL_VERSION},
        }, headers=make_headers(self.bot_token), timeout=DEFAULT_TIMEOUT)
        resp = resp if isinstance(resp, dict) else {}
        url = str(resp.get("upload_full_url") or "").strip()
        if not url:
            param = str(resp.get("upload_param") or "").strip()
            if not param:
                raise RuntimeError(f"getuploadurl 没给上传地址（ret={_as_int(resp.get('ret'))}）")
            url = (f"{CDN_BASE}/upload?encrypted_query_param={quote(param, safe='')}"
                   f"&filekey={filekey}")
        # 上传**不带** bot_token：授权信息已经在那串加密参数里，多带一个头会被 CDN 拒。
        _status, headers, _body = post_bytes(
            url, encrypted, headers={"Content-Type": "application/octet-stream"},
            timeout=UPLOAD_TIMEOUT)
        enc_param = str(headers.get("x-encrypted-param") or "").strip()
        if not enc_param:
            raise RuntimeError("CDN 没回 x-encrypted-param（那样发出去对方看到的是空白）")
        return {"encrypt_query_param": enc_param,
                "aes_key": base64.b64encode(key_hex.encode()).decode(),
                "size": len(encrypted)}

    def send_media(self, msg: Dict[str, Any], item: Dict[str, Any]) -> tuple[bool, Dict[str, Any]]:
        """上传并发出一份附件 → ``(送到没送到, 细节)``。

        失败只回 ``False`` 与原因（正文早就送到了）：**不静默**是这一层的承诺 ——
        对面看到「说了一句要发图，然后没有图」，比一句「图没传上去」难查得多。
        """
        token = str((msg or {}).get("reply_token") or "")
        user_id = str((msg or {}).get("user_id") or "")
        if not token or not user_id:
            return False, {"error": "这条消息没有回信凭证，附件发不出去"}
        data = bytes(item.get("data") or b"")
        if not data:
            return False, {"error": "附件是空的"}
        kind = "image" if mediamod.sniff(data) else "file"
        media_type = MEDIA_IMAGE if kind == "image" else MEDIA_FILE
        try:
            up = self._upload_media(data, media_type, user_id)
        except (HttpError, RuntimeError, OSError) as exc:
            return False, {"error": f"附件上传失败：{exc}"}
        payload = send_media_payload(kind, up, str(item.get("name") or ""))
        try:
            resp = post_json(f"{self.base_url}/ilink/bot/sendmessage", {
                "msg": {
                    "from_user_id": "",
                    "to_user_id": user_id,
                    "client_id": str(uuid.uuid4()),
                    "message_type": 2,          # 2 = BOT
                    "message_state": 2,         # 2 = FINISH
                    "context_token": token,
                    "item_list": [payload],
                },
                "base_info": {"channel_version": CHANNEL_VERSION},
            }, headers=make_headers(self.bot_token), timeout=DEFAULT_TIMEOUT)
        except HttpError as exc:
            return False, {"error": f"附件发送失败：{exc}"}
        resp = resp if isinstance(resp, dict) else {}
        info = {"ret": resp.get("ret"), "errmsg": resp.get("errmsg") or resp.get("err_msg"),
                "kind": kind, "size": len(data)}
        return (_as_int(resp.get("ret")) == 0), info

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
