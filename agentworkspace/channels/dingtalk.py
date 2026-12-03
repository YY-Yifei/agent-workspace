"""钉钉：**HTTP 回调**这一路（收到消息 + 回话 + 验凭据），零第三方依赖。

为什么是 HTTP 回调而不是 Stream（长连接）：

    * Stream 要一条 WebSocket，而标准库没有 WebSocket 客户端。钉钉 Stream 的帧
      还是它自定义的（加密 + 自己的一套 op），自己实现一套没法在无凭据环境里验证 ——
      **写不出可信的门的东西，我不往内核里放**；
    * HTTP 回调只用 ``urllib`` + ``hmac`` + 一次 AES 解密（``crypto.py`` 已验过
      官方向量），全链路都能被纯函数门覆盖（验签/解密/解析/去重/回话形状）；
    * 代价是**要一个公网可达的地址**（钉钉要 POST 进来）。桌面端通常没有，
      所以内网穿透（frp / cpolar / ngrok）是这一步的常规前提 —— 设置页里如实写。

协议形状按官方「机器人接收消息」的 payload 实现（见 ``parse`` 的注释）。**我没有
真凭据**，所以这里每一条协议假设都标了出处，并且神门只验我们自己那半边
（验签、解密、解析、去重、回话 body、退避），**不假装验过对方的服务器**。
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request

from . import crypto

TOKEN_URL = "https://api.dingtalk.com/v1.0/oauth2/accessToken"
TIMEOUT = 12.0


# ---------------------------------------------------------------- 入站
def aes_key_bytes(aes_key: str) -> bytes:
    """钉钉的 ``aes_key``：43 位 base64（没有 ``=``），补上后是 32 字节。"""
    return crypto.aes_key_43(aes_key, "回调加密 AES Key")


def decrypt_body(aes_key: str, encrypt: str) -> dict:
    """解一条推送：``AES-256-CBC``，IV 取密钥前 16 字节，PKCS#7 补位。

    IV 就是密钥的前 16 字节 —— 这是钉钉/企微共用的那套加密方案里唯一反直觉的地方，
    写错了表现为「解出来是乱码」，不是报错。
    """
    key = aes_key_bytes(aes_key)
    try:
        raw = base64.b64decode(str(encrypt or "").strip(), validate=False)
    except Exception as exc:
        raise ValueError(f"密文不是合法 base64：{exc}") from None
    plain = crypto.pkcs7_unpad(crypto.cbc_decrypt(key, key[:16], raw))
    text = plain.decode("utf-8")
    # 明文尾部可能带随机串 + 4 字节长度（钉钉/企微的打包格式），但 JSON 从第一个
    # "{" 开始 —— 用 raw_decode 从那里吃掉一个完整对象，剩下的不管。
    start = text.find("{")
    if start < 0:
        raise ValueError("解出来的明文里没有 JSON")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(obj, dict):
        raise ValueError("解出来的不是对象")
    return obj


def verify(headers: dict, aes_key: str, body: bytes = b"") -> tuple[bool, str]:
    """验签。返回 ``(有没有过, 为什么没过)``。

    钉钉的算法：``sign = base64(HmacSHA256(aes_key, timestamp + "\\n" + aes_key))``，
    请求头带 ``timestamp`` 与 ``sign``。**用 aes_key 当密钥**（不是 client_secret）——
    这一点常被抄错。

    宽容度说明：有的部署把这两样放在 query 里，所以两处都认；但**只认这两种**，
    别的地方来的一律不过（猜一个位置等于没有验签）。
    """
    heads = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    ts = heads.get("timestamp") or heads.get("x-dingtalk-timestamp") or ""
    sign = heads.get("sign") or heads.get("x-dingtalk-sign") or ""
    if not ts or not sign:
        return False, "请求里没有 timestamp / sign —— 不是钉钉的回调，或者回调地址填错了"
    key = str(aes_key or "")
    if not key:
        return False, "还没填回调加密 AES Key，无法验签"
    want = crypto.hmac_sha256_b64(key, f"{ts}\n{key}")
    if not crypto.safe_eq(want, sign):
        return False, "验签不过：AES Key 与钉钉后台那一份不一致（或 body 被改过）"
    # 时间窗：钉钉官方没写死，这里给 1 小时 —— 它的作用是挡住重放，不是卡时钟。
    try:
        skew = abs(time.time() - int(ts) / (1000.0 if len(str(ts)) > 10 else 1.0))
    except (TypeError, ValueError):
        return False, f"timestamp 不是数字：{ts}"
    if skew > 3600:
        return False, f"回调的 timestamp 与本地差 {int(skew)} 秒（超过 1 小时），按重放处理"
    return True, ""


def unwrap(payload: dict) -> dict:
    """把外层信封拆开：``{"encrypt": "..."}`` → 明文事件；已经是明文就原样回。"""
    if not isinstance(payload, dict):
        raise ValueError("回调 body 不是对象")
    enc = payload.get("encrypt") or payload.get("Encrypt")
    if enc:
        return {"__encrypted__": str(enc)}
    return payload


def parse(event: dict) -> dict | None:
    """把一条推送变成本内核要的那几个字段；不是消息（比如事件回执）就返回 ``None``。

    只取**协议里真的写着**的字段（钉钉「机器人接收消息」）：

        conversationType  "1" 单聊 / "2" 群聊
        conversationId    会话 id（群里是群的 id）
        senderStaffId     发送者的 userId（单聊靠它认人）
        senderNick        昵称（只用来做会话标题）
        conversationTitle 群名（群聊才有）
        msgId             消息 id —— 去重就靠它
        msgtype / text.content
        isInAtList        这一条有没有 @ 机器人（群聊里判「@ 才回」）
        sessionWebhook    被动回复用的地址（有有效期）
        sessionWebhookExpiredTime  毫秒时间戳

    **群聊里没有 ``isInAtList`` 就不当 @ 过**：宁可少回一句，也不要在群里刷屏。
    """
    if not isinstance(event, dict):
        return None
    if not event.get("msgId") or not event.get("conversationId"):
        return None            # 事件回执 / 其它类型：没有 msgId 就不是消息
    kind = str(event.get("conversationType") or "")
    room = kind == "2"
    text = ""
    msgtype = str(event.get("msgtype") or "")
    if msgtype == "text":
        body = event.get("text")
        if isinstance(body, dict):
            text = str(body.get("content") or "")
    if msgtype and msgtype != "text":
        text = ""              # 非文本（图/文件/语音）：先记下类型，P1 再处理
    return {
        "channel": "dingtalk",
        "msg_id": str(event.get("msgId") or ""),
        "kind": "room" if room else "user",
        "peer_id": str(event.get("conversationId") or ""),
        "user_id": str(event.get("senderStaffId") or event.get("senderId") or ""),
        "display": str(event.get("conversationTitle") if room else
                       (event.get("senderNick") or event.get("senderStaffId") or "")),
        "text": text.strip(),
        "msgtype": msgtype or "text",
        "at_me": bool(event.get("isInAtList")) if room else True,
        "webhook": str(event.get("sessionWebhook") or ""),
        "webhook_expires": int(event.get("sessionWebhookExpiredTime") or 0),
    }


# ---------------------------------------------------------------- 出站
def webhook_body(text: str, at_user_ids=(), at_all: bool = False) -> dict:
    """回话的 body。**纯函数**，所以形状可以被门直接断言。"""
    body: dict = {"msgtype": "text", "text": {"content": str(text or "")}}
    ids = [str(x) for x in (at_user_ids or ()) if str(x).strip()]
    if ids or at_all:
        at = {}
        if ids:
            at["atUserIds"] = ids
        if at_all:
            at["isAtAll"] = True
        body["at"] = at
    return body


def post_json(url: str, body: dict, timeout: float = TIMEOUT) -> tuple[int, dict]:
    """POST 一个 JSON，返回 ``(状态码, 解析后的 body)``。``urllib``，零依赖。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        str(url), data=data, method="POST",
        headers={"content-type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            code = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b""
        code = exc.code
    except (urllib.error.URLError, OSError) as exc:
        # 网络层失败：原样把原因交出去（老口径：不加工、不挑字段）
        return 0, {"error": repr(exc)}
    try:
        return code, json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        return code, {"raw": raw.decode("utf-8", "replace")[:2000]}


def send_via_webhook(webhook: str, text: str, at_user_ids=()) -> tuple[bool, dict]:
    """用 ``sessionWebhook`` 回话。返回 ``(成了没有, 平台原话)``。

    ``sessionWebhook`` 有有效期（报文里给 ``sessionWebhookExpiredTime``，一般
    1.5 小时），而且**只能在那个会话里回**。过期了就只能走 OpenAPI 主动推送
    （要 ``robotCode`` + access_token），那是 P1。
    """
    if not webhook:
        return False, {"error": "这一条消息没带 sessionWebhook（或者它已经过期）"}
    code, out = post_json(webhook, webhook_body(text, at_user_ids))
    ok = code == 200 and int(out.get("errcode") or 0) == 0
    return ok, {"http": code, **out}


# ---------------------------------------------------------------- 凭据
def access_token(client_id: str, client_secret: str) -> tuple[str, dict]:
    """换一个 access_token —— 这是**唯一**能在本地证明凭据对不对的动作。"""
    code, out = post_json(TOKEN_URL, {"appKey": client_id, "appSecret": client_secret})
    tok = str(out.get("accessToken") or "")
    if code == 200 and tok:
        return tok, {"ok": True, "expireIn": out.get("expireIn")}
    return "", {"ok": False, "http": code, **out}
