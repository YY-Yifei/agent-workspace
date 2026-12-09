"""频道的配置：**人能填的那几项**，落进 ``config.json`` 的 ``channels.<name>``。

三段，各自可断言：

    normalize(name, raw)  一句话能不能当这一项用 —— 纯函数，不起服务就能验
    load(root)            读出来（原样，含密文，**只给运行时**）
    public(root)          给人看的视图（**永不回明文 secret**）
    save(root, name, raw) 校验 + 原子落盘，其它键原样保留

**两条频道要的东西完全不一样，这一版就是这条差别的落地**：

    钉钉  client_id + client_secret  —— **就这两项**
          Stream 模式是客户端主动连出去，所以不需要回调 Token、不需要 AES Key、
          不需要公网地址。多一个字段，就多一处「填错了所以连不上」。
    微信  （一个字段都没有）           —— **扫码**
          `login: True` 说的就是这件事：它的「配齐」不由字段决定，而由「扫没扫码」
          决定（token 落在 ``channels/<name>.json``，那是运行时状态，不是配置）。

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
# `login=True`：这个频道靠**扫码**建立信任，没有可填的凭据；它的「配齐」由
# token 文件决定（见 ``channels/__init__.py`` 的 ``ready_for``）。
#: ADP registry 的默认地址。写 ``127.0.0.1`` 而不是 ``localhost``：
#: localhost 可能先解析到 ``::1``，而 OACP 实测在 ``127.0.0.1:8000`` 应答 ——
#: 那么填表时省下的四个字符，会变成一次「连不上」。
DEFAULT_REGISTRY = "http://127.0.0.1:8000"

CHANNELS: dict[str, dict] = {
    "dingtalk": {
        "label": "钉钉",
        "doc": "https://open.dingtalk.com/document/orgapp/stream",
        "fields": {
            "client_id": {"label": "Client ID（AppKey）", "secret": False},
            "client_secret": {"label": "Client Secret（AppSecret）", "secret": True},
            "card_template_id": {"label": "卡片模版 ID（card 模式必填）", "secret": False},
        },
        "required": ("client_id", "client_secret"),
        # **选了 card 模式就多一条必填**（``requires_when``）：模版 ID 空着不是
        # 「退回文字」，是「发不出去」—— 所以它算「还没配齐」，频道不起。
        "requires_when": {"card_mode": ("card_template_id",)},
        # 布尔开关（与字段表分开：它们没有「取值」，只有开/关）。
        "switches": ("enabled", "at_only", "card_mode"),
        "supports_card": True,
        "login": False,
        "room_note": "群里 @ 它才回（钉钉报文的 isInAtList 就是这条判据）。",
    },
    "wechat": {
        "label": "微信（个人号）",
        "doc": "https://ilinkai.weixin.qq.com/",
        "fields": {},
        "required": (),
        # **没有 at_only**：微信不给我们「谁 @ 了机器人」这个字段（见 room_note），
        # 那个开关在它身上是一件「点了没反应」的事。A2A 同理（它根本没有群）。
        # 一条判据：**页面只画这个频道真能兑现的开关** —— 于是保存时也不会有
        # 一个钉钉的键从界面混进 A2A 的 config.json（第83轮用户看到的就是这个）。
        "switches": ("enabled",),
        "login": True,
        "room_note": "微信这边平台不给我们「谁 @ 了机器人」这个字段，"
                     "所以群里的消息收到就回；不想它插话就把它移出那个群。",
    },
    # A2A：**不是「连出去」的频道，而是「别人连进来」的频道** —— 启动时在
    # 9100–10000 里挑一个端口对外供卡，再把自己注册到 ADP registry。
    # 所以它要的四项与 IM 那两条完全不一样：地址、卡片名、对外地址、固定端口。
    "a2a": {
        "label": "A2A（把工作区的小助理暴露出去）",
        "doc": "https://github.com/a2aproject/A2A",
        "fields": {
            "registry": {"label": "Registry 地址（ADP，本机 OACP 默认 8000）",
                         "secret": False},
            "card_name": {"label": "卡片名（registry 列表里显示的名字）",
                          "secret": False},
            "advertise": {"label": "对外地址（留空 = 本机回环，跨机 / 反代才填）",
                          "secret": False},
            "port": {"label": "固定端口（留空 = 9100–10000 自动挑）", "secret": False},
            # 第84轮：这一格决定「对面发一句、多久没答复就先回 working」。
            # 它是**客户端耐心**，不是模型能力 —— 必须小于对面客户端的 HTTP 超时，
            # 否则答案会写进一条对面早就断了的连接（openthree 的 block_wait 同一个理由）。
            "block_wait": {"label": "同步等多久（秒；留空 = 45，0 = 立刻返回 working）",
                           "secret": False},
        },
        "required": (),
        # 用户拍板「启动时自动、默认开」：默认值写在字段表里，而不是靠人先点一次保存。
        "defaults": {"enabled": True, "registry": DEFAULT_REGISTRY},
        "switches": ("enabled",),
        "supports_card": False,
        "login": False,
        "rooms": False,                  # 没有群聊：@ 才回那一格对它没有意义
        "test_label": "验一次注册",
    },
}

NAMES = tuple(CHANNELS)
DEFAULT_PID = "assistant"          # 拍板：绑小助理
DEFAULT_AT_ONLY = True             # 拍板：群里 @ 才回

#: 已退役的开关：**曾经**是设置项，第80轮起内建（用户拍板「不需放到设置」）。
#: 名字留在这里的唯一理由，是能一处剥掉旧 ``config.json`` 里残留的值 ——
#: 没人读的键不等于无害：它会让下一个人以为「关了它有用」。
RETIRED = ("card_finalize", "card_progress")


class BadChannel(ValueError):
    """这一项不能这样填。消息是**给人看的**，原样上界面。"""


def _spec(name: str) -> dict:
    spec = CHANNELS.get(name)
    if spec is None:
        raise BadChannel(f"没有这个频道：{name}（只有 {' / '.join(NAMES)}）")
    return spec


def _owned(name: str) -> set:
    """这一个频道**认领**的键：字段表 + 开关表 + 三个满世界都有的元键。"""
    spec = _spec(name)
    return set(spec["fields"]) | set(spec.get("switches") or ()) | {"enabled", "pid", "clear"}


def _foreign(name: str) -> set:
    """**别的**频道认领、而这个频道不认领的键（``at_only`` / ``card_mode`` / ``card_template_id`` …）。

    算出来的，不是写死的：加一个频道、删一个字段，这张表自己就对。写死一份
    「要剥哪些键」的名单，下次加频道时一定会漏掉那个新键 —— 而漏掉的那一次
    看起来完全正常，只是界面上多出一格没人读的东西。
    """
    out: set = set()
    for other in NAMES:
        out |= _owned(other)
    return out - _owned(name)


def normalize(name: str, raw) -> dict:
    """把界面交来的一份取值变成能落盘的形状；不合法就抛 :class:`BadChannel`。

    **只收字段表里有的键**（外加三个开关）：多传的键一律丢掉，而不是存进去 ——
    存下来也没人读，却会让人以为「我填了它应该生效」。
    """
    spec = _spec(name)
    if not isinstance(raw, dict):
        raise BadChannel("这一份不是一组合法取值")
    out: dict = {}
    for key, field in spec["fields"].items():
        if key not in raw:
            continue
        value = raw.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text == "":
            continue                       # 空着 = 不改（这一条与 `merge` 同义）
        if len(text) > 512:
            raise BadChannel(f"{field['label']}太长了（{len(text)} 字符）")
        if key == "block_wait":
            # 等多久是一个**秒数**，不是一段文字：`"45s"` / `"一半"` 到 `Event.wait`
            # 才炸就太晚了，而且那时它已经写进 config.json、看起来像「填对了」。
            try:
                seconds = float(text)
            except ValueError:
                raise BadChannel(
                    f"{field['label']}要填秒数（现在是「{text}」）") from None
            if seconds < 0 or seconds > 600:
                raise BadChannel(
                    f"{field['label']}要填 0–600 之间的秒数（现在是「{text}」）")
            out[key] = f"{seconds:g}"
            continue
        if key == "port":
            # 端口要的是一个**数**，不是一段文字。校验放在这里，是因为它到
            # ``socket.bind`` 之前都不该变形（``"91OO"`` 那种到绑的时候才发现就太晚了）。
            if not text.isdigit() or not 1024 <= int(text) <= 65535:
                raise BadChannel(
                    f"{field['label']}要填 1024–65535 之间的端口号（现在是「{text}」）")
            out[key] = str(int(text))
            continue
        out[key] = text
    for key in spec.get("switches", ("enabled", "at_only")):
        if key in raw:
            out[key] = bool(raw.get(key))
    if "pid" in raw:
        pid = str(raw.get("pid") or "").strip()
        if pid:
            if not pid.isidentifier() or not pid.islower():
                raise BadChannel(f"程序名不合法：{pid}（小写字母 / 数字 / 下划线）")
            out["pid"] = pid
    if "clear" in raw:
        out["clear"] = [str(x) for x in (raw.get("clear") or [])]
    return out


def merge(old: dict, new: dict) -> dict:
    """把一次「保存」叠在旧值上：**空着的地方保留旧值**。"""
    out = dict(old or {})
    for key, value in (new or {}).items():
        if key == "clear":
            continue
        out[key] = value
    return out


def clear(name: str, cfg: dict, keys) -> dict:
    """按名字清掉几项（``["client_secret"]`` 或 ``["*"]``）。"""
    spec = _spec(name)
    out = dict(cfg or {})
    wanted = list(keys or [])
    targets = list(spec["fields"]) if wanted == ["*"] else wanted
    for key in targets:
        out.pop(key, None)
    return out


def load(root: Path) -> dict:
    """全部频道的取值（含明文 secret）。**只给运行时**，不进任何 HTTP 响应。"""
    cfg = settings.load(Path(root))
    raw = cfg.get("channels")
    out: dict = {}
    # **没有 channels 这一段也要走到下面**（第82轮的一条门抓到的真问题）：
    # 一个刚装好的工作区根本没有 ``config.json``，那时提前 ``return {}`` 会让
    # 「A2A 默认开」永远不生效 —— 而 A2A 是唯一一个「不用填、启动就该跑」的频道。
    for name in NAMES:
        one = raw.get(name) if isinstance(raw, dict) else None
        row = dict(one) if isinstance(one, dict) else {}
        # 退役开关在这一层就剥掉：运行时读到的配置里**根本没有这两个键** ——
        # 旧 config.json 里还写着 ``card_finalize: false`` 也不可能再改变行为。
        for key in RETIRED:
            row.pop(key, None)
        # 别的频道的东西也剥（第83轮）：A2A 的抽屉里曾露着「@ 才回 / 用卡片回话」，
        # config.json 里也真被写过 ``at_only: true``。没人读的键不等于无害 ——
        # 它会让下一个人以为「关了它有用」，也会让下一个人以为这两个频道同构。
        for key in _foreign(name):
            row.pop(key, None)
        # 默认值：**没有这个键时才补**。写成「每次覆盖」的话，一个「人关掉了」
        # 的频道读回来还是开着的 —— 那正是「我明明关了它还在跑」这类投诉的形状。
        for key, value in (CHANNELS[name].get("defaults") or {}).items():
            row.setdefault(key, value)
        out[name] = row
    return out


def get(root: Path, name: str) -> dict:
    _spec(name)
    return load(Path(root)).get(name) or {}


def save(root: Path, name: str, raw) -> dict:
    """校验 + 落盘（原子写，其它键原样保留）。返回**脱敏后**的那一份。"""
    spec = _spec(name)
    incoming = normalize(name, raw)
    root = Path(root)
    cfg = settings.load(root)
    channels = cfg.get("channels")
    channels = dict(channels) if isinstance(channels, dict) else {}
    old = channels.get(name)
    old = dict(old) if isinstance(old, dict) else {}
    if incoming.get("clear"):
        old = clear(name, old, incoming.pop("clear"))
    merged = merge(old, incoming)
    if spec.get("login") and not old and "enabled" not in incoming:
        # 扫码类频道第一次保存（其实只是点了一下「启用」）时默认启用：
        # 人能点进来就已经表达了「我要用它」。
        merged.setdefault("enabled", True)
    defaults = spec.get("defaults") or {}
    if "enabled" not in merged:
        merged["enabled"] = bool(defaults.get("enabled", False))
    for key, value in defaults.items():
        merged.setdefault(key, value)
    # ``at_only`` 只属于有群聊的频道：给它写进一个没有群聊的频道，会让下一个人
    # 以为那一格对它有用（没人读的键不等于无害）。
    if "at_only" in spec.get("switches", ()):
        merged.setdefault("at_only", DEFAULT_AT_ONLY)
    # 其余开关（card_mode 之类）默认**关** —— 新能力不改变老用户看到的东西。
    for key in spec.get("switches", ()):
        if key not in ("enabled", "at_only"):
            merged.setdefault(key, False)
    # 退役的开关不上盘：留着一个没人读的值，只会让看 config.json 的人以为它还有效。
    for key in RETIRED:
        merged.pop(key, None)
    # 同上：别的频道的键也不上盘（旧 config.json 里可能已经有一条）。
    for key in _foreign(name):
        merged.pop(key, None)
    merged.setdefault("pid", DEFAULT_PID)
    channels[name] = merged
    cfg["channels"] = channels
    _write(root, cfg)
    return public_one(name, merged)


def _write(root: Path, cfg: dict) -> None:
    """原子写 config.json —— **借 settings 那一份**，不在这里再写一个。

    同一个文件有两处原子写，就等于有两处「半份文件」的可能。``settings.write``
    正是为这件事公开的（见它那句 docstring）。
    """
    settings.write(Path(root), cfg)


def missing(name: str, one: dict) -> list[str]:
    """还差哪几项（给人看的中文标签）。空列表 = 字段齐了。

    **扫码类频道永远返回空**：它差的那一样（token）不在配置里 —— 那是
    「还没扫码」，状态机单独有一档说它（``state.NEED_LOGIN``），不混进这里。
    """
    spec = _spec(name)
    one = one if isinstance(one, dict) else {}
    out = []
    for key in spec["required"]:
        if not str(one.get(key) or "").strip():
            out.append(spec["fields"][key]["label"])
    # 条件必填：某个开关打开时才要求的字段（钉钉的 card 模式 → 模版 ID）。
    for switch, keys in (spec.get("requires_when") or {}).items():
        if not one.get(switch):
            continue
        for key in keys:
            if not str(one.get(key) or "").strip():
                out.append(spec["fields"][key]["label"])
    return out


def configured(name: str, one: dict) -> bool:
    """字段配齐了没有 —— 「能不能开始连」只看这一条（扫码类恒为 True）。"""
    return not missing(name, one)


def has_login(name: str) -> bool:
    """这个频道是不是「靠扫码建立信任」的那一类。"""
    return bool(_spec(name).get("login"))


def supports_card(name: str) -> bool:
    """这个频道有没有「卡片回话」这条路（钉钉有，个人微信没有）。"""
    return bool(_spec(name).get("supports_card"))


def public_one(name: str, one: dict) -> dict:
    """脱敏视图：密文项只回 ``has_secret``，**永不回明文**。"""
    spec = _spec(name)
    one = one if isinstance(one, dict) else {}
    fields = {}
    has = {}
    for key, field in spec["fields"].items():
        value = one.get(key)
        if field.get("secret"):
            has[key] = bool(str(value or "").strip())
            fields[key] = ""
        else:
            fields[key] = str(value or "")
            has[key] = bool(str(value or "").strip())
    return {
        "label": spec["label"],
        "doc": spec.get("doc", ""),
        "login": bool(spec.get("login")),
        "room_note": spec.get("room_note", ""),
        "fields": fields,
        "field_labels": {k: v["label"] for k, v in spec["fields"].items()},
        "secret_keys": [k for k, v in spec["fields"].items() if v.get("secret")],
        # 这个频道**声明过**的开关。页面据此画勾选框（不画别的频道的），保存时也只
        # 提交这几个键 —— 两处都靠这一份，就不存在「界面删了、提交还在带」。
        "switches": list(spec.get("switches") or ("enabled", "at_only")),
        "has": has,
        "enabled": bool(one.get("enabled")),
        "at_only": bool(one.get("at_only", DEFAULT_AT_ONLY)),
        "supports_card": bool(spec.get("supports_card")),
        "card_mode": bool(one.get("card_mode")) if spec.get("supports_card") else False,
        # 「有没有群聊」与「验一下」那一格的措辞：两条都是**频道之间的差别**，
        # 所以由字段表说了算，页面不写 if (name === ...)。
        "rooms": bool(spec.get("rooms", True)),
        "test_label": str(spec.get("test_label") or "测一下凭据"),
        # 「投放后收尾」「先投一张处理中」**不在这里**：它们不是配置（第80轮）。
        "pid": str(one.get("pid") or DEFAULT_PID),
        "configured": configured(name, one),
        "missing": missing(name, one),
    }


def public(root: Path) -> dict:
    """全部频道的脱敏视图 —— ``GET /api/channels`` 回的就是它。"""
    cfg = load(Path(root))
    return {name: public_one(name, cfg.get(name) or {}) for name in NAMES}
