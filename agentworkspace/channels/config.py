"""频道的配置：**人能填的那几项**，落进 ``config.json`` 的 ``channels.<name>``。

三段，各自可断言：

    normalize(name, raw)  一句话能不能当这一项用 —— 纯函数，不起服务就能验
    load(root)            读出来（原样，含密文，**只给运行时**）
    public(root)          给人看的视图（**永不回明文 secret**）
    save(root, name, raw) 校验 + 原子落盘，其它键原样保留

**边界（与 ``settings.py`` 开头那条同源）**：``config.json`` 在 ``toolbox.RESERVED``
里，而这里**没有**对应的工具 —— 写频道凭据这条路只属于人（``server.py`` 的路由）。
理由不是洁癖：造插件的正是小助理自己，给它一个能写 secret 的入口，等于给模型生成的
代码一把能冒充你说话的钥匙。

**「谁都能发」是拍板的默认，所以这里没有白名单字段。** 少一个字段就少一处
「名单为空时到底是全放还是全拦」的歧义。
"""

from __future__ import annotations

from pathlib import Path

from .. import settings

# 两个渠道的**字段表**。`secret=True` 的项：读出来给人看时永远只有一个「已填写」，
# 明文只在进程内存里（`load` 的返回值）出现。
#
# 两家的凭据**不通用**，所以字段名也不硬凑成一样：钉钉的 AppKey 与企微的 CorpID
# 不是一个东西，叫成同一个名字只会让人填错。
CHANNELS: dict[str, dict] = {
    "dingtalk": {
        "label": "钉钉",
        "doc": "https://open.dingtalk.com/document/orgapp/robot-overview",
        "fields": {
            "client_id": {"label": "Client ID（AppKey）", "secret": False},
            "client_secret": {"label": "Client Secret（AppSecret）", "secret": True},
            "robot_code": {"label": "机器人编码（robotCode）", "secret": False},
            "token": {"label": "回调 Token", "secret": True},
            "aes_key": {"label": "回调加密 AES Key（43 位）", "secret": True},
        },
        "required": ("client_id", "client_secret", "robot_code", "token", "aes_key"),
    },
    "wecom": {
        "label": "微信（企业微信）",
        "doc": "https://developer.work.weixin.qq.com/document/path/90930",
        "fields": {
            "corp_id": {"label": "企业 ID（CorpID）", "secret": False},
            "agent_id": {"label": "应用 AgentId", "secret": False},
            "secret": {"label": "应用 Secret", "secret": True},
            "token": {"label": "回调 Token", "secret": True},
            "aes_key": {"label": "回调 EncodingAESKey（43 位）", "secret": True},
        },
        "required": ("corp_id", "agent_id", "secret", "token", "aes_key"),
    },
}

NAMES = tuple(CHANNELS)
DEFAULT_PID = "assistant"          # 拍板：绑小助理
DEFAULT_AT_ONLY = True             # 拍板：群里 @ 才回


class BadChannel(ValueError):
    """这一项不能这样填。消息是**给人看的**，原样上界面。"""


def _spec(name: str) -> dict:
    spec = CHANNELS.get(name)
    if spec is None:
        raise BadChannel(f"没有这个频道：{name}（只有 {' / '.join(NAMES)}）")
    return spec


def normalize(name: str, raw) -> dict:
    """把界面交来的一份取值变成能落盘的形状；不合法就抛 :class:`BadChannel`。

    三条口径：
      * **未知字段直接丢** —— 别让一个手写的 body 往 config.json 里塞任意键；
      * **空串 = 没填**（删掉这一项），而不是存一个字面空串 —— 否则「已填写」会撒谎；
      * 布尔项只认 ``True/False``，字符串项去掉首尾空白。
    """
    spec = _spec(name)
    raw = raw if isinstance(raw, dict) else {}
    out: dict = {}
    for key in spec["fields"]:
        if key not in raw:
            continue
        val = raw.get(key)
        s = str(val if val is not None else "").strip()
        if s:
            out[key] = s
    # 这几项**只在报文里出现时才写**：保存只改了一个可见字段时，别把「有没有启用」
    # 顺手重置成 False —— 那会让人改完 secret 发现频道自己关了。
    for key in ("enabled", "at_only"):
        if key in raw:
            out[key] = bool(raw.get(key))
    if "pid" in raw:
        out["pid"] = str(raw.get("pid") or "").strip() or DEFAULT_PID
    return out


def merge(old: dict, new: dict) -> dict:
    """把一次「保存」叠在旧值上：**空着的地方保留旧值**。

    为什么要这条：界面把密文项渲染成 ``••••``，人只改一个可见字段就点保存。
    如果空值等于清除，那他每改一次外观都会把 secret 抹掉一次 —— 而屏幕上
    看起来什么都没少。所以「留空 = 不动」；要清空有单独的 ``clear``。
    """
    out = dict(old or {})
    for key, val in (new or {}).items():
        if key in ("enabled", "at_only") or val != "":
            out[key] = val
    return out


def clear(name: str, cfg: dict, keys) -> dict:
    """按名字清掉几项（``["client_secret"]`` 或 ``["*"]``）。"""
    spec = _spec(name)
    out = dict(cfg or {})
    for key in keys:
        if key == "*":
            for k in spec["fields"]:
                out.pop(k, None)
        else:
            out.pop(key, None)
    return out


def load(root: Path) -> dict:
    """全部频道的取值（含明文 secret）。**只给运行时**，不进任何 HTTP 响应。"""
    cfg = settings.load(root)
    chans = cfg.get("channels")
    return dict(chans) if isinstance(chans, dict) else {}


def get(root: Path, name: str) -> dict:
    _spec(name)
    one = load(root).get(name)
    return dict(one) if isinstance(one, dict) else {}


def save(root: Path, name: str, raw) -> dict:
    """校验 + 落盘（原子写，其它键原样保留）。返回**脱敏后**的那一份。"""
    new = normalize(name, raw)
    allc = load(root)
    merged = merge(allc.get(name) or {}, new)
    if raw is not None and isinstance(raw, dict) and raw.get("clear"):
        keys = raw.get("clear")
        merged = clear(name, merged, keys if isinstance(keys, list) else [keys])
    allc[name] = merged
    cfg = settings.load(root)
    cfg["channels"] = allc
    settings.write(root, cfg)
    return public_one(name, merged)


def missing(name: str, one: dict) -> list[str]:
    """还差哪几项（给人看的中文标签）。空列表 = 配齐了。"""
    spec = _spec(name)
    out = []
    for key in spec["required"]:
        if not str((one or {}).get(key) or "").strip():
            out.append(spec["fields"][key]["label"])
    return out


def configured(name: str, one: dict) -> bool:
    """配齐了没有 —— 「能不能开始连」只看这一条。"""
    return not missing(name, one)


def public_one(name: str, one: dict) -> dict:
    """脱敏视图：密文项只回 ``has_secret``，**永不回明文**。

    非密项（Client ID / CorpID / AgentId）照原样回 —— 人要能看见自己填的是什么，
    否则改错一个字符也无从发现。
    """
    spec = _spec(name)
    one = one or {}
    fields: dict = {}
    has: dict = {}
    for key, meta in spec["fields"].items():
        val = str(one.get(key) or "")
        if meta["secret"]:
            fields[key] = ""
            has[key] = bool(val)
        else:
            fields[key] = val
            has[key] = bool(val)
    return {
        "name": name,
        "label": spec["label"],
        "doc": spec["doc"],
        # 表单的每一项标题来自这里 —— 前端**不硬编码字段名**：字段表只在这一个
        # 文件里，界面上再抄一遍，多一个字段就会长出一处对不上的表单。
        "field_labels": {k: m["label"] for k, m in spec["fields"].items()},
        "fields": fields,
        "has": has,
        "secret_keys": [k for k, m in spec["fields"].items() if m["secret"]],
        "enabled": bool(one.get("enabled")),
        "at_only": bool(one.get("at_only", DEFAULT_AT_ONLY)),
        "pid": str(one.get("pid") or DEFAULT_PID),
        "configured": configured(name, one),
        "missing": missing(name, one),
    }


def public(root: Path) -> dict:
    """全部频道的脱敏视图 —— ``GET /api/channels`` 回的就是它。"""
    allc = load(root)
    return {name: public_one(name, allc.get(name) or {}) for name in NAMES}
