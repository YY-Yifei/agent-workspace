"""微信：走**官方**这一路 —— 企业微信「自建应用」的回调 + 主动推送。

为什么是企业微信自建应用（而不是公众号 / 个人号）：

    * **官方**：有文档、有加解密方案、有明确的 Token 与 EncodingAESKey，不是逆向；
    * **能收也能发**：公众号的被动回复**必须 5 秒内**答完，而我们一轮几十秒 ——
      只能退到『客服消息 48 小时窗口』，交互会变得别扭；自建应用可以主动推送，
      超不超时都无所谓（先回 200 给平台，再慢慢回话）；
    * **公众号要认证服务号**才有客服消息接口；自建应用在企业微信里建好就能用。

三个必须说清的**代价**（都写进设置页，不藏）：

    1. **要公网回调地址**：企业微信要 POST 进来，桌面端通常没有 → 内网穿透是前提；
    2. **只有单聊**：自建应用收不到群消息（群要「群机器人」，而群机器人只能发不能收）。
       所以「@ 才回」这条策略在企业微信这一侧**不生效**（这里没有群）；
    3. **被动回复 5 秒窗口**：所以我们**不等** —— 收到就回空串，答案走主动推送。
       代价是一条消息进、一条消息出，不会「引用回复」。

加解密与企业微信的协议形状按官方文档实现；**我没有真凭据**，所以门只覆盖我们自己
这一半（验签、解密、XML 解析、出站 body、5 秒策略），不假装验过对方的服务器。
"""

from __future__ import annotations

import base64
import time
import urllib.parse
import xml.etree.ElementTree as ET

from . import crypto

TOKEN_URL = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
SEND_URL = "https://qyapi.weixin.qq.com/cgi-bin/message/send"
TIMEOUT = 12.0
MAX_XML = 1 << 20            # 一条回调不该超过 1MB（防 XML 炸弹的第一道）

# 企业微信的「不是文本」消息类型 —— 先记下类型，别当成空话去问模型
_TEXT_TYPES = ("text",)


class BadCallback(ValueError):
    """这条回调不能用。消息是**给人看的**（也进日志）。"""


# ---------------------------------------------------------------- 入站
def verify_get(token: str, aes_key: str, query: dict) -> tuple[bool, str, str]:
    """URL 验证（企业微信第一次配回调时发 GET ``echostr``）。返回 ``(过没过, 明文, 原因)``。

    三步：验签（``sha1(sorted([token, ts, nonce, echostr]))``）→ 解密 ``echostr``
    → 把明文**原样**回给平台（它拿这个证明我们会解密）。
    """
    q = {str(k): str(v) for k, v in (query or {}).items()}
    sig = q.get("msg_signature") or ""
    ts = q.get("timestamp") or ""
    nonce = q.get("nonce") or ""
    echostr = q.get("echostr") or ""
    if not (sig and ts and nonce and echostr):
        return False, "", "缺少 msg_signature / timestamp / nonce / echostr"
    want = crypto.wecom_sign(token, ts, nonce, echostr)
    if not crypto.safe_eq(want, sig):
        return False, "", "验签不过：回调 Token 与企业微信后台那一份不一致"
    try:
        plain = decrypt_echo(aes_key, echostr)
    except (ValueError, UnicodeDecodeError) as exc:
        return False, "", f"echostr 解不开：{exc}"
    return True, plain, ""


def decrypt_echo(aes_key: str, echostr: str) -> str:
    """``echostr`` 就是一条普通密文：解密 + 去补位，明文是随机串 + 长度 + 内容。"""
    return _unpack(aes_key, echostr, expect_receiveid=None)


def _unpack(aes_key: str, encrypt: str, expect_receiveid: str | None = None) -> str:
    """企业微信的打包格式：``随机16B + 长度4B(网络序) + 明文 + receiveid``。

    最后那截 ``receiveid`` 是**校验用**的（企业微信是 CorpID）：对不上说明这条密文
    不是发给我们的 —— 只验签不验这个，等于接受「别人家的合法密文」。
    """
    key = crypto.aes_key_43(aes_key, "EncodingAESKey")
    try:
        raw = base64.b64decode(str(encrypt or "").strip(), validate=False)
    except Exception as exc:
        raise ValueError(f"密文不是合法 base64：{exc}") from None
    plain = crypto.pkcs7_unpad(crypto.cbc_decrypt(key, key[:16], raw))
    if len(plain) < 20:
        raise ValueError("解出来的明文太短（不像企业微信的格式）")
    n = int.from_bytes(plain[16:20], "big")
    if n < 0 or 20 + n > len(plain):
        raise ValueError(f"明文里的长度字段不对：{n}")
    body = plain[20:20 + n].decode("utf-8")
    receiveid = plain[20 + n:].decode("utf-8", "replace")
    if expect_receiveid is not None and receiveid != str(expect_receiveid):
        raise ValueError(f"这条密文不是发给我们的（receiveid={receiveid!r}）")
    return body


def parse_xml(xml_text: str, corp_id: str = "", aes_key: str = "", token: str = "",
              query: dict | None = None) -> dict:
    """解析一条推送。``<Encrypt>`` 就验签+解密，否则当明文（测试时就这么喂）。

    返回**与钉钉同构**的那个形状（``channel``/``kind``/``peer_id``/``user_id``/
    ``display``/``text``/``msg_id``/``msgtype``/``at_me``/``reply_to``）——
    于是 Manager 只认一种输入，两条频道不会长出两套分支。
    """
    if len(xml_text or "") > MAX_XML:
        raise BadCallback(f"回调 body 太大（{len(xml_text)} 字节）")
    try:
        root = ET.fromstring(xml_text or "")
    except ET.ParseError as exc:
        raise BadCallback(f"不是合法 XML：{exc}") from None
    box = {c.tag: (c.text or "") for c in root}
    enc = box.get("Encrypt") or ""
    if enc:
        q = {str(k): str(v) for k, v in (query or {}).items()}
        sig = q.get("msg_signature") or ""
        ts = q.get("timestamp") or ""
        nonce = q.get("nonce") or ""
        if not (sig and ts and nonce):
            raise BadCallback("加密回调缺少 msg_signature / timestamp / nonce")
        want = crypto.wecom_sign(token, ts, nonce, enc)
        if not crypto.safe_eq(want, sig):
            raise BadCallback("验签不过：回调 Token 与企业微信后台那一份不一致")
        body = _unpack(aes_key, enc, expect_receiveid=corp_id or None)
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise BadCallback(f"解密后的内容不是合法 XML：{exc}") from None
        box = {c.tag: (c.text or "") for c in root}

    msgtype = (box.get("MsgType") or "").strip()
    user = (box.get("FromUserName") or "").strip()
    if not user:
        # 事件推送（关注/进入应用）：没有发送者就不该去叫模型 —— 返回事件形状
        return {"channel": "wecom", "kind": "event", "event": (box.get("Event") or "").strip(),
                "peer_id": "", "user_id": "", "display": "", "text": "",
                "msg_id": "", "msgtype": msgtype or "event", "at_me": False,
                "reply_to": ""}
    text = (box.get("Content") or "") if msgtype in _TEXT_TYPES else ""
    return {
        "channel": "wecom",
        "msg_id": (box.get("MsgId") or box.get("CreateTime") or f"{user}-{time.time():.0f}"),
        "kind": "user",                     # 自建应用只有单聊（群要群机器人，那个收不到）
        "peer_id": user,
        "user_id": user,
        "display": user,
        "text": text.strip(),
        "msgtype": msgtype or "text",
        "at_me": True,                      # 单聊不需要 @
        "reply_to": (box.get("ToUserName") or ""),
    }


def reply_xml(to_user: str, from_user: str, text: str = "") -> str:
    """被动回复的 XML。**只用于「我收到了」这一句空回执**（见模块开头第 3 条代价）。"""
    if not text:
        return "success"                     # 企业微信认这个：不回复
    ts = int(time.time())
    return (f"<xml><ToUserName><![CDATA[{to_user}]]></ToUserName>"
            f"<FromUserName><![CDATA[{from_user}]]></FromUserName>"
            f"<CreateTime>{ts}</CreateTime><MsgType><![CDATA[text]]></MsgType>"
            f"<Content><![CDATA[{text}]]></Content></xml>")


# ---------------------------------------------------------------- 出站
def access_token(corp_id: str, secret: str) -> tuple[str, dict]:
    """换 access_token —— 本地唯一能证明「CorpID + 应用 Secret 对不对」的动作。"""
    url = TOKEN_URL + "?" + urllib.parse.urlencode({"corpid": corp_id, "corpsecret": secret})
    import urllib.request
    import urllib.error

    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as resp:
            raw = resp.read()
            code = resp.status
    except urllib.error.HTTPError as exc:
        raw, code = exc.read() or b"", exc.code
    except (urllib.error.URLError, OSError) as exc:
        return "", {"ok": False, "http": 0, "error": repr(exc)}
    import json

    try:
        out = json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        return "", {"ok": False, "http": code, "raw": raw.decode("utf-8", "replace")[:2000]}
    tok = str(out.get("access_token") or "")
    if code == 200 and tok and int(out.get("errcode") or 0) == 0:
        return tok, {"ok": True, "expires_in": out.get("expires_in")}
    return "", {"ok": False, "http": code, **out}


def send_body(agent_id, to_user: str, text: str) -> dict:
    """主动推送的 body。**纯函数**：形状可以被门直接断言。"""
    return {"touser": str(to_user or "@all"), "msgtype": "text",
            "agentid": int(agent_id or 0),
            "text": {"content": str(text or "")}}


def send_text(token: str, agent_id, to_user: str, text: str) -> tuple[bool, dict]:
    """主动推一条。返回 ``(成了没有, 平台原话)``。"""
    from .dingtalk import post_json           # 同一个 POST 工具，不写第二份

    code, out = post_json(SEND_URL + "?" + urllib.parse.urlencode({"access_token": token}),
                          send_body(agent_id, to_user, text))
    ok = code == 200 and int(out.get("errcode") or 0) == 0
    return ok, {"http": code, **out}
