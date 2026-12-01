"""内核 —— 把「道」落到本机的**那一个**东西。

内核只有四个动词，除此别无其他：

    落盘        插件状态写进 plugins/<pid>/data/store.json（代码目录与数据目录分离）
    执行被点名的  ``Runtime.dispatch()`` 是全系统唯一执行入口
    广播        事件总线：谁做了什么、谁点的，一路流给所有前端
    传话        由 link 与 server 完成；内核只提供形状，不产生内容

**内核不含一克智能。** 它不选工具、不决定下一步、不重试、不兜底。
任何「模型调了 A，本地接着做 B」都是把智能从道里偷回来 —— 那会让链条断在「一」。
判据：本文件里出现的每个分支，都只回答「参数/状态是否合法」，不回答「接下来做什么」。

谱系（docs/vision.md §四）：
    道 = Agent（aaas-service，唯一智能，不在本进程）
    一 = 内核（本文件：一个目录约定、一条 dispatch、一条事件流、一份能力面）
    二 = 双入口（人走 HTTP，agent 走 invokeFunction，落到同一个 dispatch）
    三 = 插件三要素（backend.py 能力 / ui 页面 / data 状态）
    万物 = 工作台（用户攒出来的程序）

契约五条（docs/plugin-mechanism.md）：
    1. 公开函数 = 能力；``_`` 前缀 = 私有；wire name = ``<pid>_<fn>``
    2. 约束只写一处：``Annotated[int, {"minimum": 1}]`` → schema / 表单 / 校验同源
    3. 双面返回：dict 含 "text" → text 给模型，其余进 data 给界面
    4. 状态走 ctx.get/set → data/store.json
    5. 事件总线：call.ok / call.error / call.rejected / state.changed
"""

from __future__ import annotations

import ast
import enum
import importlib.util
import inspect
import json
import os
import queue
import re
import shutil
import threading
import time
import traceback
import types as _types
import typing
from dataclasses import dataclass, field
from pathlib import Path

PRIM = {str: "string", int: "integer", float: "number", bool: "boolean"}
_UNSET = object()          # 「这个默认值进不了 JSON，别写进 schema」


def _json_safe(value):
    """默认值 → 能进 JSON 的形态；转不了就 ``_UNSET``（调用方**省略**这个键）。

    为什么必须在这一层做：``parameters`` 最终要过 ``aaas.wire.dumps`` ——
    那是一次**不带** ``default=str`` 的 ``json.dumps``。一个 ``Path`` / ``Enum``
    默认值会让**整帧**序列化失败，而声明是全量的：这个程序的所有能力一条都
    声明不上去。现场离写注解的人隔了两层 —— 插件作者只写了 ``p: Path = Path(".")``。

    能转的就转，不丢信息（``Path(".")`` → ``"."``；枚举 → 它的值）；真转不了的
    才省略：写一个错的值进 schema，比不写更坏 —— 模型会照着它传参。
    """
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, enum.Enum):
        return _json_safe(value.value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        out = [_json_safe(v) for v in value]
        return _UNSET if any(x is _UNSET for x in out) else out
    if isinstance(value, (set, frozenset)):
        return _json_safe(sorted(value, key=str))
    if isinstance(value, dict):
        out: dict = {}
        for k, v in value.items():
            sv = _json_safe(v)
            if sv is _UNSET:
                return _UNSET
            out[str(k)] = sv
        return out
    return _UNSET


WIRE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")   # aaas §3.2 function 名约束
MAX_EVENT_LOG = 500
# 审计文件的**上界**。一个只 append 不轮转的日志会一直长 —— 真实工作台里
# events.jsonl 已经到 48MB，打开它的人要读 48MB 才看得到今天发生了什么。
LOG_MAX_BYTES = 5 * 1024 * 1024      # 单个文件 5MB
LOG_KEEP = 2                         # 保留 .1 / .2 两份（合计上限 ≈ 15MB）
DEV_PID = "dev"      # 开发者工具集的 wire 前缀。它**不是程序**：不进左侧栏、没有界面

SELF_PID = "self"    # 自我工具集的 wire 前缀（self_whoami / self_rules / self_rules_write）
# 为什么不并进 DEV_PID：开发者模式是**人借出去的手**（改代码、读工作台文件）；
# 「我是谁」「我的规矩」「改我的规矩」不是借来的 —— 一个没开开关的程序也还是一只
# agent。把两件事混进同一枚开关，等于说「你没被打开开关之前不是 agent」，
# 而那正是这一轮要拆掉的那句话（见 selftools.py）。

# 不能当插件目录名的两个词。为什么必须在**装载处**拦，而不只在提示词里劝：
# 能力面按 wire name（``<pid>_<fn>``）索引，而 ``assistant`` 是内置程序的 pid、
# ``dev`` 是开发者工具集的 wire 前缀 —— 一个同名插件目录就能让「声明给模型的
# 那份」和「真正被执行的那份」指向两个不同的函数。让这个局面从源头不可能出现，
# 比在 dispatch 里猜「谁该赢」便宜得多。
RESERVED_PIDS = {"assistant", DEV_PID, SELF_PID}


def reserved_reason(pid: str) -> str:
    """保留名的一句话理由（装载处、静态校验处共用同一句）。"""
    what = {"assistant": "内置程序小助理的 pid",
            DEV_PID: "开发者工具集的 wire 前缀",
            SELF_PID: "自我工具集的 wire 前缀"}.get(pid, "保留名")
    return f"{pid!r} 是保留名（{what}）：换个目录名，否则声明与执行会指向两个不同的函数"


# --------------------------------------------------------------------- schema

def _schema_of(tp) -> dict:
    """类型注解 → JSON Schema 片段。``Annotated`` 里的 dict 直接并入。"""
    if tp is inspect.Parameter.empty or tp is None:
        return {}
    meta: dict = {}
    if typing.get_origin(tp) is typing.Annotated:
        args = typing.get_args(tp)
        tp, *rest = args
        for r in rest:
            if isinstance(r, dict):
                meta.update(r)
    if isinstance(tp, str):                                  # 字符串注解（未 resolve）
        tp = {"str": str, "int": int, "float": float, "bool": bool}.get(tp, tp)
        if isinstance(tp, str):
            return meta
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    # **两种**联合：``typing.Optional[X]`` 的 origin 是 ``typing.Union``，
    # 而 PEP 604 的 ``X | None`` 是 ``types.UnionType`` —— 两个不同的对象。
    # 只认前者，``x: int | None`` 就掉到末尾那条 ``return meta``：属性里**连 type
    # 都没有**，模型不知道传什么，``validate()`` 也因为 want 为 None 直接跳过。
    # 而 ``X | None`` 正是模型/人写新函数时最常见的写法 —— 这类缺陷专伤自造工具。
    if origin is typing.Union or origin is _types.UnionType:
        rest = [a for a in args if a is not type(None)]
        if not rest:                                   # Optional[None] 这种退化写法
            return dict(meta)
        if len(rest) == 1:
            return {**_schema_of(rest[0]), **meta}
        # 多分支：anyOf 是协议里那枚校验器支持的关键字（aaas/_jsonschema），
        # 不会让声明被拒；单分支已在上面化开，绝不产出 anyOf 套 anyOf。
        return {**{"anyOf": [_schema_of(a) for a in rest]}, **meta}
    if origin is typing.Literal:
        out: dict = {"enum": list(args)}
        kinds = {PRIM[type(a)] for a in args if type(a) in PRIM}
        if len(kinds) == 1:                            # 同质字面量：把 type 也说出来
            out = {"type": kinds.pop(), **out}
        return {**out, **meta}
    if origin in (list, set, tuple):
        return {**{"type": "array", "items": _schema_of(args[0]) if args else {}}, **meta}
    if origin is dict:
        return {**{"type": "object"}, **meta}
    # 裸容器（``files: dict``）：``get_origin(dict)`` 是 None，上一条分支接不住，
    # 于是也会掉到末尾 —— 真实例子就是 assistant_plugin_write 的 files 参数。
    if tp in (dict,):
        return {**{"type": "object"}, **meta}
    if tp in (list, set, frozenset, tuple):
        return {**{"type": "array"}, **meta}
    if tp in PRIM:
        return {**{"type": PRIM[tp]}, **meta}
    return meta


def _arg_docs(doc: str | None) -> dict[str, str]:
    """docstring 里的 ``name: 说明`` → {name: 说明}（就地重用，不引额外解析库）。

    **续行要接回来。** 说明写长了自然折行，而这里只认「name: 说明」那一行 ——
    折下去的后半截就静默丢了。实测（_tmp/audit_desc.py）：``files: {文件名: 内容}，
    只接受 plugin.json / backend.py / ui/**；`` 的下一行是「data/ 永远不许碰」，
    模型看到的却是一句以「；」结尾的断句，**那条硬约束它从来没看见过**。
    丢半句而不报错比丢整句更坏：模型会以为自己看完了。

    判据：缩进比上一条参数说明**更深**、且自己不是「name: …」的行 → 接到上一条。
    空行、或缩进回落（正文段落与参数说明同缩进）→ 这一条说到此为止。
    """
    out: dict[str, str] = {}
    last: str | None = None
    last_indent = -1
    for ln in (doc or "").splitlines():
        m = re.match(r"^(\s*)(\w+)\s*(?:\([^)]*\))?\s*[:：]\s*(.+)$", ln)
        if m:
            last, last_indent = m.group(2), len(m.group(1))
            out[last] = m.group(3).strip()
            continue
        if last is None or not ln.strip():
            last = None                       # 空行 = 这一条说完了
            continue
        if len(ln) - len(ln.lstrip()) > last_indent:
            out[last] = f"{out[last]} {ln.strip()}".strip()
        else:
            last = None                       # 缩进回落 = 正文，不是上一条的续行
    return out


def build_schema(fn) -> dict:
    """函数 → JSON Schema（模型看到的、界面表单用的、dispatch 校验用的，同一份）。"""
    sig = inspect.signature(fn)
    try:
        hints = typing.get_type_hints(fn, include_extras=True)
    except Exception:                                        # 未定义的前向引用等
        hints = {}
    docs = _arg_docs(inspect.getdoc(fn))
    props, required = {}, []
    for name, p in sig.parameters.items():
        if name in ("self", "cls", "ctx"):
            continue
        sch = _schema_of(hints.get(name, p.annotation))
        if name in docs:
            sch["description"] = docs[name]
        if p.default is not inspect.Parameter.empty and "default" not in sch:
            safe = _json_safe(p.default)
            if safe is not _UNSET:                     # 转不了就**不写**这一格
                sch["default"] = safe
        props[name] = sch
        if p.default is inspect.Parameter.empty:
            required.append(name)
    out: dict = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        out["required"] = required
    return out


def validate(schema: dict, args) -> str | None:
    """最小校验器：只覆盖我们自己生成的 schema 形状。返回错误说明，或 None 表示通过。"""
    if not isinstance(args, dict):
        return "参数必须是 JSON 对象"
    props = schema.get("properties", {})
    for r in schema.get("required", []):
        if r not in args or args[r] is None:
            return f"缺少必需参数 {r}"
    for k, v in args.items():
        if k not in props:
            return f"未知参数 {k}（不接受未声明的字段）"
        spec = props[k] or {}
        if spec.get("anyOf"):                          # 多分支联合：任一支通过即可
            branches = [b for b in spec["anyOf"] if isinstance(b, dict)]
            if branches and not any(_matches(b, v) for b in branches):
                kinds = " | ".join(str(b.get("type") or "any") for b in branches)
                return f"{k} 应为 {kinds} 之一，收到 {type(v).__name__}"
            continue                                   # 联合已判完，别再按 type 走
        want = spec.get("type")
        if want and v is None:
            continue
        if want == "integer" and (not isinstance(v, int) or isinstance(v, bool)):
            return f"{k} 应为整数，收到 {type(v).__name__}"
        if want == "number" and (not isinstance(v, (int, float)) or isinstance(v, bool)):
            return f"{k} 应为数字，收到 {type(v).__name__}"
        if want == "string" and not isinstance(v, str):
            return f"{k} 应为字符串，收到 {type(v).__name__}"
        if want == "boolean" and not isinstance(v, bool):
            return f"{k} 应为布尔值，收到 {type(v).__name__}"
        if want == "array" and not isinstance(v, list):
            return f"{k} 应为数组，收到 {type(v).__name__}"
        if want == "object" and not isinstance(v, dict):
            return f"{k} 应为对象，收到 {type(v).__name__}"
        if "enum" in spec and v not in spec["enum"]:
            return f"{k} 只能取 {spec['enum']}，收到 {v!r}"
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            lo, hi = spec.get("minimum"), spec.get("maximum")
            if lo is not None and v < lo:
                return f"{k} 不能小于 {lo}，收到 {v}"
            if hi is not None and v > hi:
                return f"{k} 不能大于 {hi}，收到 {v}"
    return None


def _matches(spec: dict, value) -> bool:
    """值是否满足一条 schema 片段（只给 anyOf 的分支判定用）。"""
    return validate({"type": "object", "properties": {"x": spec}}, {"x": value}) is None


# --------------------------------------------------------------------- 数据

@dataclass
class Result:
    """一次执行的结局。三态，别糊成一个 isError —— 糊了模型就会对着格式错误反复重试。"""

    status: str                       # ok | rejected | error
    text: str = ""
    data: dict = field(default_factory=dict)
    reason: str | None = None
    elapsed_ms: int = 0
    # 二进制产物（现在只有截图）。**不能进 data**：bytes 过不了 JSON，
    # 而 data 是要发给界面的。所以它单独一格，只有 link 那一条路读它。
    images: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"status": self.status, "text": self.text, "data": self.data,
                "reason": self.reason, "elapsed_ms": self.elapsed_ms,
                "images": len(self.images)}


@dataclass
class Capability:
    pid: str
    fn: str
    wire: str
    description: str
    parameters: dict
    timeout_ms: int = 15_000
    handler: typing.Callable = None

    def as_decl(self) -> dict:
        return {"name": self.wire, "description": self.description,
                "parameters": self.parameters, "timeoutMs": self.timeout_ms,
                "metadata": {"plugin": self.pid, "fn": self.fn}}


# --------------------------------------------------------------------- 宿主服务
# **唯一真源**：插件在三个面上各能拿到什么。名字 → 哪些面必须真的有它。
#
# 三面是同一份契约的三个绑定：后端是模块全局 ``ctx``，网页是 ``window.aw``，
# 原生是 ``sdk.Native``。名字**逐字相同**（包括下划线：``theme_pref``），
# 因为「换个面就得换一套记法」本身就是第二份知识。
#
# 判据（每个名字都得过）：能写成一条 HTTP 路由，或一次 ``dispatch``。
# 写不出来的东西不该在对象上 —— 那不是能力，那是内核。
#
# **明确不给**：任何写 ``config.json`` / ``dev.json`` 的东西。能写这两份就等于
# 能给自己或別人拨权限（settings.py 开头那条边界），这条路不从「更体面的入口」上绕。
SERVICES: dict[str, tuple[str, ...]] = {
    "get":        ("backend", "web", "native"),   # 读自己的 store
    "set":        ("backend", "web", "native"),   # 写自己的 store
    "emit":       ("backend", "web", "native"),   # 往事件流里喊一声
    "call":       ("backend", "web", "native"),   # 执行一个能力（走同一个 dispatch）
    "theme":      ("backend", "web", "native"),   # 现在该画深还是浅（**解析后**）
    "theme_pref": ("backend", "web", "native"),   # 人点的那一档（别拿它去画）
    "on_theme":   ("backend", "web", "native"),   # 外观变了叫一声
    "state":      ("backend", "web", "native"),   # 整份工作台状态
    "dir":        ("backend", "web", "native"),   # 我自己的目录
    "on_event":   ("backend", "web", "native"),   # 订阅事件流
    "log":        ("backend",),                   # 留一句话（网页/原生用自己的终端）
    # 问宿主一句话（job 化：ask 立刻返回，wait 才等）。**只有后端面** ——
    # 页面负责画，不负责花钱；而且 iframe 发起的调用算谁的额度，说不清。
    "llm":        ("backend",),
}
FACES = ("backend", "web", "native")

# **声明**：名字 → 它是什么、怎么用、什么时候不能用。
#
# 与 ``SERVICES`` 并列而不是合成一张表，因为它们回答两个问题：
# ``SERVICES`` 是**权限**（谁拿得到），这里是**说明书**（拿得到之后怎么用）。
# 键集合必须相等 —— selftest 双向比对。缺一边会长出两种东西：
# 有权限没声明 = 一个藏起来的能力（插件只能靠猜）；有声明没权限 = 一句骗人的
# 文档（模型会去试，然后用三次失败烧掉一整轮）。
#
# 这些文字会进 ``{{services}}``，也就是每个程序**每一轮**的自我认知。所以写的是
# 能照着做的话：一句是什么 + 一行最小示例 + 一句什么时候别用。写长了是别人的成本。
SERVICE_DOC: dict[str, str] = {
    "get": "读你自己 store 里的一个键：`ctx.get(\"k\", 默认值)`。"
           "数据在 `plugins/<pid>/data/store.json`，重启还在。",
    "set": "写你自己 store 的一个键：`ctx.set(\"k\", 值)`。只能写自己的。",
    "emit": "喊一声：`ctx.emit(\"myapp.changed\", {\"n\": 1})`，页面用 "
            "`aw.on_event` 收。别造每秒几十条的那种（总线只有 1000 格，满了丢最老的）。",
    "call": "调一个能力（自己或别人）：`ctx.call(\"pid\", \"fn\", {...})`。"
            "走同一个 dispatch：会校验、会审计、环形调用会被挡住。",
    "theme": "现在该画深还是浅：`ctx.theme()` → `\"dark\"`/`\"light\"`。"
             "直接用，别自己解析 auto（那是第二份判据，必然漂）。",
    "theme_pref": "人点的那一档（auto/dark/light）。**别拿它去画** —— 画要用 `theme()`。",
    "on_theme": "外观变了叫一声：`ctx.on_theme(cb)`，返回取消函数。",
    "state": "整份工作台状态（与 `/api/state` 同一份）。只读。",
    # 这里**不提** dev_plugin_write：没开开发者模式的程序，那条路不存在 ——
    # 提它就是在说一条不存在的路（[10] 那条门正是靠这个抓住的）。
    "dir": "你自己的目录（`data/` 在它下面）。**只读** —— 改代码不走这条路，"
           "那是开发者模式的事（人没打开就改不了）。",
    "on_event": "订阅事件流：`ctx.on_event(cb, kinds=(\"x.changed\",))`。"
                "回调在宿主起的线程里跑，**不走 dispatch** —— 在里面调 `ctx.llm.ask` 是安全的。",
    "log": "往事件流留一句人话：`ctx.log(\"做了什么\")`。",
    "llm": "问一次模型（宿主代理出去；凭据与记账都在 aaas-service）。"
           "`r = ctx.llm.ask(\"……\", system=\"你是摘要器\")` 立刻拿到 job，"
           "再 `ctx.llm.wait(r[\"job\"], timeout=20)` 取结果。"
           "**别同步等**（会堵住整个程序）；**别在页面里打模型**（页面不花钱）。"
           "要先在 plugin.json 声明 `\"llm\": {\"daily_rounds\": 50}`；"
           "一轮等多久由 `llm.timeout_s` 定（不写 = 45 秒兜底，`null` = 不限）。",
}


def services_of(face: str) -> set[str]:
    """这个面**必须**有的名字。从表派生，不另存一份。"""
    return {name for name, faces in SERVICES.items() if face in faces}


def doc_of(name: str) -> str:
    """一个服务的自我说明。没写就是空串 —— 但 selftest 会拦下这种遗漏。"""
    return SERVICE_DOC.get(name, "")


class Context:
    """注入进插件模块的宿主服务 —— **门面，不是内核**。

    刻意不给 ``Runtime``：拿到它就能绕过 ``dispatch`` 直接跑别人的 handler、
    读别的程序的 store、改 ``dev.json``。这里的每个方法都能写成一条 HTTP 路由
    或一次 ``dispatch`` —— 写不出来的不该在对象上。

    名字与另外两个面（网页的 ``window.aw``、原生的 ``sdk.Native``）**逐字相同**；
    清单只有一个真源（``SERVICES``），三面各自实现，集合由 selftest 双向比对。
    """

    def __init__(self, runtime: "Runtime", plugin: "Plugin") -> None:
        self._rt = runtime
        self._pid = plugin.pid

    # -- 状态：落盘，且**代码目录与数据目录分离**（agent 改代码不动用户数据）
    @property
    def _store(self) -> Path:
        return self._rt.plugins_dir / self._pid / "data" / "store.json"

    def _read(self) -> dict:
        try:
            return json.loads(self._store.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _store_lock(self) -> threading.Lock:
        """这个程序的数据文件锁（唯一一把，按 pid）。"""
        with self._rt._lock:
            lk = self._rt._store_locks.get(self._pid)
            if lk is None:
                lk = self._rt._store_locks[self._pid] = threading.Lock()
            return lk

    def get(self, key: str, default=None):
        # 读也要进锁，不只是为了「读到一致的整份」：Windows 上 os.replace 撞上
        # 目标文件正被别的线程打开时会直接 PermissionError —— 读侧不加锁，写侧就
        # 会随机失败。POSIX 上原子替换本来就保证读到的不会半截，但代价一样地小。
        with self._store_lock():
            return self._read().get(key, default)

    def set(self, key: str, value) -> None:
        # 插件同时活在三条路径上：_SerialExecutor 线程（agent 的工具调用）、
        # HTTP 线程（人在界面上点）、原生窗口进程（走 HTTP 回来）。所以
        # 读-改-写必须是**一次临界区**，否则后写的那份把先写的那份整体覆盖。
        #
        # 临时文件名也必须唯一：写死 store.tmp 时两个线程在同一条路径上互踩
        # os.replace —— Windows 抛 PermissionError，POSIX 静默丢更新。
        p = self._store
        with self._store_lock():
            data = self._read()
            data[key] = value
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.parent / f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                               encoding="utf-8")
                tmp.replace(p)                             # 原子替换：半截文件不该被读到
            finally:
                try:
                    tmp.unlink()                           # 替换成功后它已不存在；失败时别留垃圾
                except OSError:
                    pass

    # -- 广播：插件自己也能喊一声
    def emit(self, kind: str, payload: dict | None = None) -> None:
        self._rt.publish(kind, pid=self._pid, data=payload or {}, source="plugin")

    # -- 我自己的目录 ----------------------------------------------------
    @property
    def dir(self) -> Path:
        """这个程序的目录（``data/`` 就在它下面）。**只读** —— 改代码走 dev_plugin_write。"""
        return self._rt.plugins_dir / self._pid

    # -- 调别人（也调自己）：落到**同一个** dispatch -----------------------
    def call(self, pid: str, fn: str | None = None, args: dict | None = None) -> dict:
        """执行一个能力，返回 ``{"status","text","data"}``。

        ``ctx.call("list")`` 调自己；``ctx.call("dingtalk", "list")`` 调别人。
        **不是一个新入口**：它照样过 schema 校验、照样发 ``call.ok``、照样进调用栈，
        所以环形调用在 ``dispatch`` 里一处就挡住（A→B→A 不会把进程转死）。
        """
        if fn is None:
            pid, fn = self._pid, pid
        return self._rt.dispatch(pid, fn, args or {}, source="plugin",
                                 caller=self._pid).as_dict()

    # -- 外观：**宿主解析，插件只消费** -----------------------------------
    def theme(self) -> str:
        """现在到底该画深还是浅（``dark`` / ``light``）。解析后的值，直接能用。"""
        return self._rt.theme_now()

    def theme_pref(self) -> str:
        """人点的那一档（``auto`` / ``dark`` / ``light``）。

        **别拿它去画**：``auto`` 要问系统，而唯一免费、跨平台准确的问法是页面的
        ``matchMedia``。插件自己解析就成了第二份判据，必然与宿主漂移。
        """
        return self._rt.theme_pref()

    # -- 订阅 ------------------------------------------------------------
    def on_theme(self, cb) -> "typing.Callable[[], None]":
        """外观变了就叫一声。返回取消函数。"""
        return self._rt.plugin_subscribe(self._pid, cb, kinds=("ui.theme",))

    def on_event(self, cb, kinds: "tuple[str, ...] | None" = None):
        """订阅事件流（``kinds`` 限定类型）。返回取消函数。

        取消不劳你记：程序被卸载/重装时宿主按 pid 一并注销 —— 否则旧回调会
        攥着旧 runtime 继续收事件，变成收事件、不改界面的「幽灵程序」。
        """
        return self._rt.plugin_subscribe(self._pid, cb, kinds=kinds)

    # -- 看一眼全局 / 留一句话 -------------------------------------------
    def state(self) -> dict:
        """整份工作台状态（与 ``/api/state`` 同一份）。"""
        return self._rt.state()

    def log(self, msg) -> None:
        """往事件流里留一句话（人看得见，别的订阅者也能收到）。"""
        self._rt.publish("plugin.log", pid=self._pid, source="plugin",
                         data={"msg": str(msg)})

    # -- 宿主 LLM 服务：借宿主的连接问一句话 ------------------------------
    @property
    def llm(self):
        """问模型：``ctx.llm.ask(prompt, system=…)`` → job，再 ``ctx.llm.wait(job)``。

        它**不是**一次 ``dispatch``：没有那个「程序」，所以环检测、调用栈都无从谈起。
        所以它是**服务**，归属按 pid 记、额度也按 pid 记。凭据在 aaas-service，
        插件拿不到 url / token —— 那等于把配额、审计与归属一起交出去。

        为什么 ``ask`` 不直接给答案：插件后端就是程序的执行体，串行在一条线程上。
        在这里等 20 秒堵住的不是一次调用，是**整个程序**（心跳、取消帧都收不到）。
        """
        from .llm import Face

        return Face(self._rt, self._pid)


class Plugin:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.pid = path.name
        # 插件目录的绝对形态，只算一次：Plugin.ui 每次取值都要拿它做越界判断，
        # 而 as_dict() 每个程序每份 state 都会走一遍 ui。
        self._root = path.resolve()
        self.manifest: dict = {}
        self.caps: dict[str, Capability] = {}
        self.module = None
        self.error: str | None = None

    @property
    def ui(self) -> Path | None:
        """这个程序的界面入口文件（网页或原生窗口脚本）。

        ``ui`` 是**插件自己写的 json 字段**，不可信：写成 ``../../config.json``
        时它必须变成「没有界面」，而不是把宿主上任意一个文件交给页面。界一越，
        ``hasUi`` / ``uiKind`` / ``/plugin/<pid>/`` 读到的就是同一个「没有」——
        不会出现「清单说有页面，点开是 403」那种自相矛盾。
        """
        p = (self.path / (self.manifest.get("ui") or "ui/index.html")).resolve()
        if not p.is_relative_to(self._root):
            return None
        return p if p.is_file() else None

    @property
    def ui_kind(self) -> str:
        """``web`` | ``native`` | ``none`` —— 界面长在哪儿，全系统只有这一处判据。

        ``.py`` 是原生窗口：它跑在自己的进程里，宿主只能拉起它，不能把它塞进
        webview（两套事件循环不能共处一线程）。其余是网页，活在宿主窗口里。
        """
        ui = self.ui
        if ui is None:
            return "none"
        return "native" if ui.suffix.lower() == ".py" else "web"

    @property
    def data_dir(self) -> Path:
        return self.path / "data"

    @property
    def title(self) -> str:
        return self.manifest.get("title") or self.pid

    def as_dict(self) -> dict:
        return {"id": self.pid, "title": self.title,
                "description": self.manifest.get("description", ""),
                "icon": self.manifest.get("icon") or "",
                "hasUi": self.ui is not None, "uiKind": self.ui_kind,
                "uiName": (self.manifest.get("ui") or "ui/index.html") if self.ui else "",
                "builtin": False,          # 与 BuiltinProgram 那格的同一份契约
                "error": self.error,
                "functions": [{"name": c.wire, "fn": c.fn,
                               "description": c.description,
                               "parameters": c.parameters} for c in self.caps.values()]}


class BuiltinProgram:
    """内核自带的一个程序 —— 不来自 plugins/ 目录。目前只有小助理。

    它和插件在**所有对外的地方长得一样**（state 里一项、能力面一份、走同一个
    dispatch），差别只有两处：没有目录（所以没有 ui、没有 data），代码在内核这一侧。
    """

    def __init__(self, pid: str, meta: dict) -> None:
        self.pid = pid
        self.meta = dict(meta or {})
        self.caps: dict[str, Capability] = {}
        self.error: str | None = None

    @property
    def title(self) -> str:
        return self.meta.get("title") or self.pid

    def as_dict(self) -> dict:
        return {"id": self.pid, "title": self.title,
                "description": self.meta.get("description", ""),
                "icon": self.meta.get("icon") or "",
                "hasUi": False, "uiKind": "none", "uiName": "",
                "builtin": True, "error": self.error,
                "functions": [{"name": c.wire, "fn": c.fn,
                               "description": c.description,
                               "parameters": c.parameters} for c in self.caps.values()]}


# --------------------------------------------------------------------- 运行时

class _Sub(queue.Queue):
    """一条订阅者的队列。``dropped`` 记着**它自己**丢过多少条。

    为什么要这个类：``publish`` 在队列满时丢最老的、保最新的（见 ``_offer``），
    而「丢了几条」如果只活在总线上，就永远说不清是哪个订阅者慢 —— 那又是静默。
    """

    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize)
        self.dropped = 0


class Runtime:
    """内核本体：扫描插件、生成能力面、唯一 dispatch、广播事件。

    线程模型：扫描与 dispatch 都可能来自 HTTP 线程或 aaas 事件循环线程；
    状态只在磁盘上，因此这里唯一的共享物是事件订阅者列表 —— 一把锁保护它。
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.plugins_dir = self.root / "plugins"
        self.port = 0                     # 门起来之后由 main 写；声明在这里，
                                          # 别处就不用 getattr(..., 0) 去猜
        self.plugins: dict[str, Plugin] = {}
        self.builtins: dict[tuple[str, str], Capability] = {}   # (pid, fn) → 内核自带的能力
        self.programs: dict[str, BuiltinProgram] = {}      # 内置程序（小助理）
        # 开发者工具集（fn → 能力）。**不属于任何程序**：只在某个程序的开发者模式
        # 打开时，临时并进那个程序的 capabilities_of（见 devtools.py）。
        self.devtools: dict[str, Capability] = {}
        # 自我工具集（fn → 能力）：**每个程序都有**，与开发者模式无关。同样不是程序，
        # 不进 capabilities()，只在 capabilities_of(pid) 里对插件出现（见 selftools.py）。
        self.selftools: dict[str, Capability] = {}
        self.version = 0                                   # 能力面版本：变了就该重新 declare
        self._subs: list[queue.Queue] = []
        self._dropped = 0                                  # 总线一共丢过多少条事件
        self._lock = threading.Lock()
        self.events: list[dict] = []                       # 最近事件（新前端进场先补一份）
        self.log_path = self.root / "logs" / "events.jsonl"
        # 轮转与写入必须共用**同一把锁**：换文件那一刻不能有人在写，否则行会写进
        # 一个已经被 rename 走的文件（谁也不知道它去哪了），或者写出半个事件。
        # log_max / log_keep 做成实例属性而不是直接用常量：门要能用小阈值验证
        # 「真的会轮转」，而不是靠读源码相信它。
        self.log_max = LOG_MAX_BYTES
        self.log_keep = LOG_KEEP
        self._log_lock = threading.Lock()
        self._recover_staging()   # 上次崩在轮转中途 → 先把那段审计并回来，别当垃圾
        try:
            self._log_size = self.log_path.stat().st_size     # 接着上次的大小算
        except OSError:
            self._log_size = 0
        # 开发者模式开关。**故意不放在插件目录里**：一个开了开发者模式的程序
        # 能改自己的文件，如果开关跟着它一起被改坏，人就再也没法把它关掉。
        self.dev_path = self.root / "dev.json"
        self._callers = threading.local()                  # 一次 dispatch 的调用者栈
        # 每个程序一把数据文件锁（pid → Lock）。**按程序**而不是全局：两个程序
        # 各写各的 store.json 本来互不相干，一把全局锁会让「甲在写」变成「乙也得等」。
        self._store_locks: dict[str, threading.Lock] = {}
        self._rejected: dict[str, str] = {}                # 目录名 → 被拒的理由
        # 外观：**解析后的那一档**活在宿主进程里，因为后端要能随时回答 ctx.theme()
        # —— 不能每次都去问页面。真源仍是 config.json 的 ui.theme（人点的那一档），
        # 页面解析 auto 之后把结果报回来（POST /api/theme/resolved）。
        self._theme_pref = "auto"
        self._theme_now = "dark"
        # 插件侧的订阅（pid → 取消函数）。**必须按 pid 记**：scan() 会把 Plugin
        # 整套换掉，而旧回调闭包攥着旧 runtime —— 不注销就是收事件、占内存、
        # 却再也影响不到界面的幽灵程序。
        self._plugin_subs: dict[str, list] = {}
        # 宿主 LLM 服务：**一个进程一份**（每个 pid 一条连接）。它不进 dispatch、
        # 不进 capabilities —— 那是「另一件东西」的位置（理由见 llm.py 开头）。
        # 配置与 Hub 同源：settings.hub_cfg 是 config.json 的唯一翻译点。
        from . import settings as _settings
        from .llm import Service as _LlmService

        self.llm = _LlmService(self, self.root, _settings.hub_cfg(self.root))

    # -- 事件 ---------------------------------------------------------
    def subscribe(self) -> queue.Queue:
        q: queue.Queue = _Sub(1000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def plugin_subscribe(self, pid: str, cb, kinds=None):
        """给插件用的订阅：返回**取消函数**，并按 pid 记在账上。

        为什么不让插件自己 subscribe()：那就没人知道这条订阅属于谁，
        ``scan()`` 换掉 Plugin 时也就无处注销。订阅的寿命必须与程序绑在一起。
        """
        q = self.subscribe()
        stop = threading.Event()

        def loop() -> None:
            while not stop.is_set():
                try:
                    ev = q.get(timeout=0.25)
                except queue.Empty:
                    continue
                if kinds and ev.get("type") not in kinds:
                    continue
                try:
                    cb(ev)
                except Exception:            # 插件的回调炸了，别把订阅线程带走
                    pass

        threading.Thread(target=loop, name=f"aw-sub-{pid}", daemon=True).start()

        def off() -> None:
            if stop.is_set():
                return
            stop.set()
            self.unsubscribe(q)

        with self._lock:
            self._plugin_subs.setdefault(pid, []).append(off)
        return off

    def drop_subs(self, pid: str) -> int:
        """这个程序的订阅全部注销，返回注销了几条。

        调它的地方只有两处：``scan()`` 重装同一个 pid、``scan()`` 发现目录没了。
        「删插件」与「重装插件」在订阅这一侧是同一件事。
        """
        with self._lock:
            offs = self._plugin_subs.pop(pid, [])
        for off in offs:
            try:
                off()
            except Exception:
                pass
        return len(offs)

    # -- 外观 ---------------------------------------------------------
    def theme_now(self) -> str:
        """现在到底该画哪一档（``dark`` / ``light``）—— **解析后的**。"""
        return self._theme_now

    def theme_pref(self) -> str:
        """人点的那一档（``auto`` / ``dark`` / ``light``）。"""
        return self._theme_pref

    def set_theme(self, resolved: str | None = None, pref: str | None = None) -> bool:
        """改「现在画哪一档」。返回**是否真的变了** —— 没变就不广播。

        变一次喊一次：这条事件是 ``on_theme`` 唯一的口粮，也是「一个身体两种颜色」
        的解药（宿主改了，iframe 与原生窗口都跟着改）。重复喊等于把信号埋进噪音。
        """
        p = pref if pref in ("auto", "dark", "light") else self._theme_pref
        r = resolved if resolved in ("dark", "light") else self._theme_now
        if p == self._theme_pref and r == self._theme_now:
            return False
        self._theme_pref, self._theme_now = p, r
        self.publish("ui.theme", source="system", data={"pref": p, "resolved": r})
        return True

    def publish(self, kind: str, *, pid: str = "", fn: str = "", source: str = "system",
                data: dict | None = None) -> None:
        ev = {"type": kind, "pid": pid, "fn": fn, "source": source,
              "ts": time.time(), "data": data or {}}
        self._audit(ev)
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            self._offer(q, ev)

    def _audit(self, ev: dict) -> None:
        """落审计：内存里最近 MAX_EVENT_LOG 条 + events.jsonl。**不扇出**。

        单独拆出来是给「总线自己」用的：``_offer`` 丢事件时要留痕，而那条痕不能再走
        publish —— 那会递归回一个已经满了的队列。审计是给人事后查的，不是给界面画的。
        """
        self.events.append(ev)
        if len(self.events) > MAX_EVENT_LOG:
            del self.events[: len(self.events) - MAX_EVENT_LOG]
        try:                                               # 审计：谁点的、做了什么
            # default=str：事件里可能带 Path 之类的非 JSON 值。审计写不进去
            # 只该丢日志 —— 而 TypeError 不是 OSError，它会在 handler 成功之后
            # 冲出 publish，让调用方拿不到 Result。
            line = json.dumps(ev, ensure_ascii=False, default=str) + "\n"
            data = line.encode("utf-8")
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_lock:
                if self._log_size > 0 and self._log_size + len(data) > self.log_max:
                    self._rotate_log()
                # **二进制追加**，不用 text 模式：Windows 上 text 会把 "\n" 翻成
                # "\r\n"，写进去的字节比 len(data) 多一行一个 —— 而 _log_size 是按
                # len(data) 累加的，于是它从此一直偏小（实测每行差 1 字节），
                # 阈值判断跟着失真：行数越多偏得越多，上界变成「差不多」。
                with self.log_path.open("ab") as fh:
                    fh.write(data)
                self._log_size += len(data)
        except (OSError, TypeError, ValueError):
            pass

    def _staging_path(self) -> Path:
        """轮转的中转站：当前文件先去这里，归档链走完了才改名成 ``.1``。"""
        return self.log_path.parent / (self.log_path.name + ".staging")

    def _log_bytes(self) -> int:
        """当前文件的真实字节数（在不在都给一个数）。"""
        try:
            return self.log_path.stat().st_size
        except OSError:
            return 0

    def _recover_staging(self) -> bool:
        """收拾上一次轮转崩在中途留下的现场。返回**是否收拾干净**。

        崩在「当前文件已经挪开、归档链还没走完」之间时，事件全在那份 .staging
        里。把它当垃圾删掉就是**悄悄吃掉一段审计** —— 宁可这一次超阈值，也不丢。

        返回值不是装饰：收拾不干净时上层**不许继续轮转** —— 否则 cur→.staging
        这一步会把那段还没并回来的审计直接覆盖掉（「为了不丢」丢在这）。

        两条已知的粗糙处（都是低危，记在这里而不是假装没有）：
          * 并回去是**追加到当前文件末尾**，所以顺序不是严格按时间 —— 崩溃之后
            同一份审计里会有两段各自有序的内容。读的人应当按每条事件自己的 ``ts``
            排序，而不是按文件行序。
          * copy 与 unlink 不是原子的：若在两者之间崩掉，下次恢复会把同一段
            再并一遍，那几行会重复。宁可重复，不可丢失。
        """
        stage = self._staging_path()
        try:
            if not stage.exists():
                return True
            if not self.log_path.exists():
                stage.replace(self.log_path)
                return True
            with stage.open("rb") as src, self.log_path.open("ab") as dst:
                shutil.copyfileobj(src, dst)
            stage.unlink()
            return True
        except OSError:
            return False

    def _rotate_log(self) -> None:
        """把 events.jsonl 顶掉一格：``.N`` → ``.N+1``（最老的删掉），当前 → ``.1``。

        调用者必须持有 ``_log_lock``。只保留 ``log_keep`` 份：审计是给人查
        「最近发生了什么」的，不是归档 —— 要么这里给上界，要么这个文件没有上界。

        **顺序是有意的**：先把当前文件挪到 .staging，成了之后才动归档。
        旧实现反着来（先删 .2 → 再把 .1 顶成 .2 → 最后才挪当前文件），于是当前
        文件挪不动的时候（Windows 上被别的进程打开着 → WinError 32），归档已经
        被吃掉：第一次失败丢 .2，第二次失败连 .1 也没了 —— 实测**两次就把两份
        归档清空**，而当前文件一个字节没动。审计是故障之后唯一能回查的东西，
        偏偏它最容易死在故障上。
        """
        logs = self.log_path.parent
        stage = self._staging_path()
        if not self._recover_staging():
            # 上一次崩在中途的那段还没并回来：此刻轮转 = cur→.staging 把它覆盖掉。
            self._log_size = self._log_bytes()
            return
        try:
            self.log_path.replace(stage)        # ① 先把自己挪开
        except OSError:
            self._log_size = self._log_bytes()  # 挪不动 = 本次不轮转，归档一根手指都不碰
            return
        try:                                    # ② 自己安全了，才有资格动归档
            # **这里不先删 .log_keep**：下面第一次 replace（n = log_keep-1 → log_keep）
            # 就会把它覆盖掉。多一次 unlink 只是多开一个「删了还没挪」的窗口 ——
            # .1 挪不动时（被别的进程打开着 → WinError 32）那一步已经白删了一代归档，
            # 恢复又把当前文件放回来，等于这次轮转没发生、却少了一份归档。
            for n in range(self.log_keep - 1, 0, -1):
                src = logs / f"{self.log_path.name}.{n}"
                if src.exists():
                    src.replace(logs / f"{self.log_path.name}.{n + 1}")
            stage.replace(logs / f"{self.log_path.name}.1")
        except OSError:
            try:                                # 归档链走不下去：把当前文件扶回去
                stage.replace(self.log_path)
            except OSError:
                pass                            # 双重失败：内容还在 .staging，下次进来先收拾
            self._log_size = self._log_bytes()
            return
        self._log_size = 0

    def _offer(self, q: queue.Queue, ev: dict) -> None:
        """投一条事件。队列满时**丢最老的、留最新的**，并且把丢了几条记下来。

        为什么保最新：界面要的是「现在什么样」，不是「三分钟前什么样」。中间丢掉的
        帧由 ``turn.completed``（带全文）兜底，所以丢老的最不伤。旧实现在 Full 处直接
        ``pass`` —— 少画几帧、少几条状态，而没有任何一处说得出来。
        """
        try:
            q.put_nowait(ev)
            return
        except queue.Full:
            pass
        try:
            q.get_nowait()                                   # 丢最老的那一条
        except queue.Empty:
            pass                                             # 消费者刚好腾了一格
        try:
            q.put_nowait(ev)
        except queue.Full:
            pass                                             # 塞不进也算丢（下面记账）
        first = getattr(q, "dropped", 0) == 0
        try:
            q.dropped += 1
        except AttributeError:                               # 不是 _Sub：只记总线总数
            pass
        with self._lock:
            self._dropped += 1
            total = self._dropped
            subs = len(self._subs)
        # 留痕：第一条 + 每 100 条。每条都记会把 events.jsonl 自己撑爆；
        # 一条不记就等于没发生。
        if first or total % 100 == 0:
            self._audit({"type": "bus.dropped", "pid": "", "fn": "", "source": "system",
                         "ts": time.time(),
                         "data": {"dropped": 1, "total": total, "subscribers": subs,
                                  "note": "队列满：已丢最老的一条，保住最新的"}})

    # -- 扫描与装载 ---------------------------------------------------
    def scan(self) -> str:
        """重扫插件目录。返回一行人话。**不思考，只落盘。**"""
        changed = False
        seen: set[str] = set()
        # **不原地改** self.plugins：扫描可能在 HTTP 线程里跑，而能力面 / state()
        # 在别的线程上遍历它。原地增删会让读侧抛
        # RuntimeError: dictionary changed size during iteration，
        # 或者拿到半新半旧的能力面（version 与实际能力不一致）。
        # 先在副本上做完，最后整体换掉 —— 读侧要么看到旧的整份，要么看到新的整份。
        plugins = dict(self.plugins)
        # wire 重名必须在装载时判（理由见 _collect_caps）。注意 self.plugins
        # 在整轮扫描里是不动的（要整体换掉），所以「本次扫描里先装好的那个」
        # 只能从这张局部表里看见 —— 少了它，两个新插件互相撞名谁都判不出来。
        taken: dict[str, Capability] = {c.wire: c for c in self.builtins.values()}
        for q in plugins.values():
            for c in q.caps.values():
                taken[c.wire] = c
        rejected: dict[str, str] = {}
        if self.plugins_dir.is_dir():
            for d in sorted(self.plugins_dir.iterdir()):
                if not d.is_dir() or d.name.startswith(("_", ".")):
                    continue
                if d.name in RESERVED_PIDS:
                    # 不装载，也不放进 self.plugins：program() 先查 plugins，
                    # 放进去就等于把内置程序劫持成了这个目录。
                    rejected[d.name] = reserved_reason(d.name)
                    if self._rejected.get(d.name) != rejected[d.name]:
                        self.publish("plugin.error", pid=d.name,
                                     data={"error": rejected[d.name]})
                    continue
                seen.add(d.name)
                old = plugins.get(d.name)
                stamp = self._stamp(d)
                if old is not None and getattr(old, "_stamp", None) == stamp:
                    continue
                if old is not None:
                    # 这个 pid 的代码变了（或整份被换掉）：旧模块里的订阅闭包
                    # 攥着旧 runtime，不注销就成了「收事件、不改界面」的幽灵。
                    self.drop_subs(d.name)
                p = Plugin(d)
                self._load(p, taken)
                p._stamp = stamp                            # type: ignore[attr-defined]
                plugins[d.name] = p
                taken.update({c.wire: c for c in p.caps.values()})
                changed = True
                self.publish("plugin.loaded", pid=d.name,
                             data={"title": p.title, "functions": [c.wire for c in p.caps.values()],
                                   "error": p.error})
        for gone in [k for k in plugins if k not in seen]:
            del plugins[gone]
            self.drop_subs(gone)                    # 程序没了，它的订阅也不该活着
            changed = True
            self.publish("plugin.removed", pid=gone)
        self.plugins = plugins                      # 整体换掉：读侧永远看不到中间态
        self._rejected = rejected
        if changed:
            self.version += 1
        return f"插件 {len(self.plugins)} 个，能力 {len(self.capabilities())} 项，版本 v{self.version}"

    @staticmethod
    def _stamp(d: Path) -> tuple:
        files = sorted(d.glob("backend.py")) + sorted(d.glob("plugin.json"))
        return tuple((f.name, f.stat().st_mtime_ns) for f in files if f.exists())

    def _load(self, p: Plugin, taken: dict[str, Capability] | None = None) -> None:
        if p.pid in RESERVED_PIDS:
            p.error = reserved_reason(p.pid)
            self.publish("plugin.error", pid=p.pid, data={"error": p.error})
            return
        backend = p.path / "backend.py"
        try:
            p.manifest = json.loads((p.path / "plugin.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            p.error = f"plugin.json 读取失败：{exc}"
            return
        if not backend.is_file():
            p.error = "没有 backend.py"
            return
        name = f"aw_plugin_{p.pid}"
        try:
            spec = importlib.util.spec_from_file_location(name, backend)
            mod = importlib.util.module_from_spec(spec)      # type: ignore[arg-type]
            mod.__dict__["ctx"] = Context(self, p)
            spec.loader.exec_module(mod)                     # type: ignore[union-attr]
        except Exception as exc:                             # 插件炸了不许带崩宿主
            p.error = f"{type(exc).__name__}: {exc}"
            self.publish("plugin.error", pid=p.pid, data={"error": p.error})
            return
        p.module = mod
        p.caps, problems = self._collect_caps(
            mod, p.pid, int(p.manifest.get("timeoutMs", 15_000)), taken)
        if problems:
            p.error = ((p.error + "；") if p.error else "") + "；".join(problems)
            # 与保留名那条同形：拒收要发事件，而不是只在 p.error 里留一句
            # 等着谁翻 plugin.loaded 的 data。人看不见的错误等于没发生。
            self.publish("plugin.error", pid=p.pid, data={"error": p.error})

    # -- 能力面 -------------------------------------------------------
    def _registry(self) -> dict[str, Capability]:
        """**全系统唯一的能力表**：wire name → 能力（内置 + 插件 + 开发者工具集）。

        为什么必须有它：以前有两份，而且优先级方向相反 —— ``capabilities()`` 用
        dict 覆盖（插件盖内置），``dispatch()`` 用短路（内置 → devtools → 插件）。
        于是「声明给模型的能力」与「真正被执行的那份」会分叉：插件目录一旦叫
        assistant，模型看到的 docstring 来自插件、跑起来的函数来自内置。

        现在次序只在这里定**一次**：内置 → 插件覆盖 → 开发者工具集 → 自我工具集。
        声明（``capabilities`` / ``capabilities_of``）与执行（``dispatch``）都从它派生。
        保留名在装载处就被拒，所以「谁该赢」这个问题不再需要回答。
        """
        out: dict[str, Capability] = {c.wire: c for c in self.builtins.values()}
        for p in self.plugins.values():
            for c in p.caps.values():
                out[c.wire] = c
        for c in self.devtools.values():
            out[c.wire] = c
        for c in self.selftools.values():
            out[c.wire] = c
        return out

    def capabilities(self) -> dict[str, Capability]:
        """全部能力 = 内置程序 + 所有插件。**这是模型和人都看到的同一张表。**

        两组工具集**都不在其中**：开发者工具集只在某个程序开着开发者模式时
        临时借出去；自我工具集只在某个程序**自己的对话里**出现。它们都不是程序。
        """
        return {w: c for w, c in self._registry().items()
                if c.pid not in (DEV_PID, SELF_PID)}

    def capabilities_of(self, pid: str) -> dict[str, Capability]:
        """**一个程序的智能体只能看见自己那部分能力。**

        这是全系统「上下文隔离」的唯一实现处，而不是一条写在提示词里的规矩：
        小助理的上下文里是「手」，pomodoro 的上下文里只有 pomodoro_*。
        别处不许再按 pid 过滤 —— 想改隔离程度，只改这里。

        两处例外也在这里给，而且**次序就是距离**：

        * **自我工具集**（``self_*``）—— 每个插件都有，不需要人拨开关。
          它是「我是谁 / 我的规矩 / 改我的规矩」：一个程序的自我不是借来的。
        * **开发者工具集**（``dev_*``）—— 人给这个程序打开了 ``dev.json`` 才有。
          看/写文件 + 改自己的代码，仅此。不是小助理那双手：那里有 plugin_list、
          plugin_call、plugin_delete、shell，一个都不给（见 devtools.py）。

        开关本身是人给的，所以这不是「隔离失效」，是「人临时把手借出去」；
        关掉立刻收回（``dispatch`` 里还有一次复核，不等下一轮重声明）。
        """
        own = {w: c for w, c in self._registry().items()
               if c.pid == pid and c.pid not in (DEV_PID, SELF_PID)}
        if pid in self.plugins:
            own.update({c.wire: c for c in self.selftools.values()})
            if self.dev_mode(pid):
                own.update({c.wire: c for c in self.devtools.values()})
        return own

    # -- 开发者模式 ---------------------------------------------------
    def dev_mode(self, pid: str) -> bool:
        """这个程序的助手现在是否开着开发者模式。

        磁盘即状态：每次问都重新读 ``workspace/dev.json`` —— 人手改了它、
        另一个进程改了它，下一步就生效，不需要谁去通知谁。
        """
        try:
            data = json.loads(self.dev_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return bool(isinstance(data, dict) and data.get(pid))

    def set_dev(self, pid: str, on: bool) -> str:
        """打开/关闭一个程序的开发者模式。返回一句人话。"""
        if pid in self.programs:
            return f"「{self.programs[pid].title}」本来就有全部能力，不需要这个开关"
        if pid not in self.plugins:
            return f"没有程序 {pid}"
        try:
            data = json.loads(self.dev_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        if on:
            data[pid] = True
        else:
            # dev.json 只记「**开着的**」：关掉就把条目删了。
            # 为什么不是写成 false：删掉一个程序之后，那个条目没有任何东西会再清理它
            # —— 它会以 "habit": false 的形状永远留在文件里（0.3.0 的工作台里就有一枚
            # "habit": true，而 habit 这个程序早删了）。一个说不清来历的条目，比没有
            # 条目更坏：下一次同名插件出现时，人是照着它做判断的。
            data.pop(pid, None)
        tmp = self.dev_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.dev_path)                     # 原子换名：别留半份 JSON
        self.version += 1
        caps = sorted(self.capabilities_of(pid))
        self.publish("dev.changed", pid=pid, source="human",
                     data={"dev": bool(on), "functions": caps})
        return ("开发者模式已打开：能读写工作台里的文件，也能改自己的代码"
                "（只有这些 —— 碰不到别的程序，也没有终端）" if on
                else "开发者模式已关闭：手收回，回到只能动自己程序的状态")

    # -- 谁在调 -------------------------------------------------------
    def caller(self) -> str | None:
        """此刻是谁在动手（程序的 pid）；人手点的、或没有上下文时是 None。

        为什么要有这一层：开发者模式让一个程序**借来**了小助理的手，于是
        dispatch 里的 pid 是「手的主人」，不是「正在动手的那个程序」。
        没有它，「不许用手删掉自己」这种事根本没法判 —— 只能靠提示词劝。
        """
        stack = getattr(self._callers, "stack", None)
        return stack[-1] if stack else None

    def _push_caller(self, pid: str | None) -> None:
        stack = getattr(self._callers, "stack", None)
        if stack is None:
            stack = self._callers.stack = []
        stack.append(pid)

    def _pop_caller(self) -> None:
        stack = getattr(self._callers, "stack", [])
        if stack:
            stack.pop()

    def program(self, pid: str):
        """按 pid 找程序：插件或内置程序，都没有就 None。"""
        return self.plugins.get(pid) or self.programs.get(pid)

    @staticmethod
    def _collect_caps(mod, pid: str, timeout_ms: int,
                      taken: dict[str, Capability] | None = None
                      ) -> tuple[dict[str, Capability], list[str]]:
        """一个模块 → 一套能力，以及**没能变成能力的原因**。

        **三处装载入口共用这一份**：插件目录（``_load``）、内置程序（``mount``）、
        开发者工具集（``mount_devtools``）。以前是三段复制粘贴的循环：判据一样，
        失败处理却分了叉 —— 插件路径把「wire 名不合法」记进 ``p.error``，另两条
        静默 ``continue``。于是同一份代码搬个地方，一个会告诉你为什么，
        另一个只会回报「0 项能力」/「0 项：」。

        判据（四条，缺一条就会把不是能力的东西当能力）：
          * 不以下划线开头（``_`` = 私有）
          * 是函数（模块里的常量、类、导入的对象都不是）
          * ``__module__`` 就是这个模块（``import time`` 进来的不是能力）
          * ``<pid>_<fn>`` 匹配 aaas 的 function 名约束（大写开头会掉队）
          * 这个名字**还没有主**（见 ``taken``）

        最后一条是后补的：pid 与函数名是**两段独立取值**，拼起来的 wire 会撞 ——
        插件目录叫 ``assistant_plugin``、函数叫 ``delete``，就与内置小助理的
        ``plugin_delete`` 撞成同一个 ``assistant_plugin_delete``。而 ``_registry()``
        里插件是覆盖内置的，于是模型看到的声明来自内置、跑起来的函数来自插件，
        调用还会因为 pid 不匹配被拒（"「assistant」没有能力 plugin_delete"）——
        一条能力凭空消失，三处都说不出来是谁干的。所以判在装载处：
        ``taken`` 里有主就拒收这一个函数，别的函数照常装。
        """
        caps: dict[str, Capability] = {}
        problems: list[str] = []
        mod_name = getattr(mod, "__name__", None)
        for fn_name, obj in vars(mod).items():
            if fn_name.startswith("_") or not callable(obj):
                continue
            if not inspect.isfunction(obj) or getattr(obj, "__module__", None) != mod_name:
                continue
            wire = f"{pid}_{fn_name}"
            if not WIRE_NAME_RE.match(wire):
                problems.append(f"{wire} 不是合法能力名")
                continue
            owner = (taken or {}).get(wire)
            if owner is not None and owner.pid != pid:      # 自己重装自己不算撞
                problems.append(f"{wire} 已被「{owner.pid}」的 {owner.fn} 占用，本次不装载")
                continue
            doc = inspect.getdoc(obj) or ""
            caps[fn_name] = Capability(
                pid=pid, fn=fn_name, wire=wire,
                description=(doc.splitlines()[0].strip() if doc else wire),
                parameters=build_schema(obj), handler=obj, timeout_ms=timeout_ms,
            )
        return caps, problems

    def mount(self, mod, pid: str = "assistant", program: dict | None = None,
              timeout_ms: int = 120_000) -> str:
        """把一组函数挂成**一个内置程序**的能力（不走插件目录）。

        ``mod`` 里的公开函数 = 能力，规则与插件**完全一样**：一份注解同时长出
        schema、表单、校验。内核因此没有第二套规则。
        """
        prog = self.programs.get(pid) or BuiltinProgram(pid, program or {})
        if program:
            prog.meta.update(program)
        caps, problems = self._collect_caps(mod, pid, timeout_ms, self._registry())
        for fn_name, cap in caps.items():
            prog.caps[fn_name] = cap
            self.builtins[(pid, fn_name)] = cap
        added = [c.wire for c in caps.values()]
        if problems:
            # 以前这里静默 continue：一个函数叫 Read（大写）时 mount 只回报
            # 「0 项能力」，而同一份代码放进 plugins/ 会被告知原因。
            self.publish("plugin.error", pid=pid,
                         data={"error": "；".join(problems), "builtin": True})
        self.programs[pid] = prog
        self.version += 1
        self.publish("plugin.loaded", pid=pid,
                     data={"title": prog.title, "functions": added, "builtin": True})
        return f"内置程序「{prog.title}」：{len(added)} 项能力"

    def mount_devtools(self, mod, timeout_ms: int = 120_000) -> str:
        """把一组函数挂成**开发者工具集** —— 它不属于任何程序。

        与 ``mount`` 的差别只有一处，但很关键：不建程序、不进 ``programs``、
        不进 ``capabilities()``。它只在某个程序的开发者模式打开时，临时并进
        那个程序的 ``capabilities_of``。

        为什么不做成「程序」：程序有 pid、有界面、在左边栏占一格。开发者模式是
        多出来的一双手，不是用户多出来的一个应用 —— 摆进左侧栏就是在说
        「你还有个叫开发者的程序」，那是谎话。
        """
        caps, problems = self._collect_caps(mod, DEV_PID, timeout_ms, self._registry())
        self.devtools.update(caps)
        added = [c.wire for c in caps.values()]
        if problems:
            self.publish("plugin.error", pid=DEV_PID,
                         data={"error": "；".join(problems)})
        self.version += 1
        return f"开发者工具集 {len(added)} 项：{'、'.join(sorted(added))}"

    def mount_selftools(self, mod, timeout_ms: int = 30_000) -> str:
        """把一组函数挂成**自我工具集** —— 每个程序都有，不进开发者模式那枚开关。

        与 ``mount_devtools`` 的差别只有一处：它不需要 ``dev.json``。一个程序的
        「我是谁」「我的规矩」不是人借出来的手 —— 没开开关也仍然是一只 agent。
        与开发者工具一样的部分：不是程序、不进 ``capabilities()``、只在
        ``capabilities_of(pid)`` 里出现。
        """
        caps, problems = self._collect_caps(mod, SELF_PID, timeout_ms, self._registry())
        self.selftools.update(caps)
        added = [c.wire for c in caps.values()]
        if problems:
            self.publish("plugin.error", pid=SELF_PID,
                         data={"error": "；".join(problems)})
        self.version += 1
        return f"自我工具集 {len(added)} 项：{'、'.join(sorted(added))}"

    def declarations(self, pid: str | None = None) -> list[dict]:
        caps = self.capabilities() if pid is None else self.capabilities_of(pid)
        return [c.as_decl() for c in caps.values()]

    def state(self) -> dict:
        """给界面的一份：**程序清单**。

        没有「内核」这一项 —— 人不需要看见手；小助理就是手的主人。
        """
        progs = []
        for p in list(self.programs.values()) + list(self.plugins.values()):
            d = p.as_dict()
            d["dev"] = self.dev_mode(d["id"])      # 界面上那枚开关的当前状态
            progs.append(d)
        # 开发者工具集也报给界面 —— 但**只为了工具卡写清「谁在动手」**
        #（labelOf 靠它把 dev_read 显示成「🛠 开发者 · read」）。
        # 它不是程序：不进 programs，所以左边栏没有它。
        dev = {"id": DEV_PID, "title": "开发者", "icon": "🛠", "internal": True,
               "description": "打开开发者模式时借到的那双手：读写文件 + 改自己",
               "hasUi": False, "uiKind": "none", "uiName": "", "error": None,
               "functions": [{"name": c.wire, "fn": c.fn,
                              "description": c.description, "parameters": c.parameters}
                             for c in self.devtools.values()]}
        # 自我工具集同理：只为了工具卡把 self_rules 显示成「🪞 自我 · rules」。
        mine = {"id": SELF_PID, "title": "自我", "icon": "🪞", "internal": True,
                "description": "每个程序都有的三件自己：我是谁 / 我的规矩 / 改我的规矩",
                "hasUi": False, "uiKind": "none", "uiName": "", "error": None,
                "functions": [{"name": c.wire, "fn": c.fn,
                               "description": c.description, "parameters": c.parameters}
                              for c in self.selftools.values()]}
        with self._lock:
            bus = {"dropped": self._dropped, "subscribers": len(self._subs)}
        return {"version": self.version, "programs": progs, "devtools": dev,
                "selftools": mine, "events": bus}

    # -- 唯一执行入口 -------------------------------------------------
    def dispatch(self, pid: str, fn: str, args: dict | None, source: str = "human",
                 caller: str | None = None) -> Result:
        """**全系统唯一执行入口。** 人、agent、插件彼此调用，都到这里。

        绕开它直接 import backend 的代码都是 bug：那样两条路径会开始漂移，
        而「人能用、agent 也能用，完全同一件事」是这个产品的地基。
        """
        started = time.perf_counter()
        cap = self._registry().get(f"{pid}_{fn}")    # 与声明同一张表
        if cap is not None and (cap.pid != pid or cap.fn != fn):
            # pid 自己带下划线时（dingtalk 那种），拼出来的 wire 可能恰好撞上
            # 另一个 (pid, fn) 的组合。单表的键是 wire（声明要用），所以这里
            # 必须核对回去，否则 dispatch("a", "b_c") 会点到 (a_b, c)。
            cap = None
        if cap is None:
            return self._reject(pid, fn, source, self._why_missing(pid, fn), started)
        if cap.pid == DEV_PID:                       # 开发者工具集（不属于任何程序）
            who = caller if caller is not None else self.caller()
            if not (who and self.dev_mode(who)):
                # 开关关掉的那一刻就收回。光靠能力面不够：声明在**这一轮开始时**
                # 已经发出去了，人可以在半路把它关掉，而这一轮还会继续调。
                return self._reject(pid, fn, source, "开发者模式没有对这个程序打开", started)
        if cap.pid == SELF_PID:                      # 自我工具集（每个程序都有）
            who = caller if caller is not None else self.caller()
            if not (who and who in self.plugins):
                # 只在「某个程序自己的对话里」可用。小助理没有这一组：它的自我是
                # workspace/prompts/assistant.md，改了影响整台机器 —— 那得由人改。
                return self._reject(pid, fn, source, "自我工具只在程序自己的对话里可用",
                                    started)
        err = validate(cap.parameters, args if args is not None else {})
        if err:
            # rejected 而不是 error：模型自己能改好参数再调一次
            return self._reject(pid, fn, source, err, started)

        # 环检测。A→B→A 是**无限递归**，而 caller() 只看栈顶，判不出「A 已在栈里」。
        # 判据放在这里而不是 ctx.call：agent 的 plugin_call 走的是同一条路，
        # 同一件事只该有一份判据（放在门口，谁进来都过这道）。
        chain = list(getattr(self._callers, "stack", None) or [])
        if pid in chain:
            return self._reject(pid, fn, source,
                                "环形调用：" + " → ".join([*chain, pid])
                                + "（程序不能调用自己，也不能绕回来）",
                                started, caller=caller)

        # 没点名谁在动手，就**继承**上一层 —— plugin_call 引起的那层嵌套 dispatch
        # 正是这样。否则「谁在调」会在嵌套处退化成 source 字符串（'plugin'）。
        self._push_caller(caller if caller is not None else (self.caller() or source))
        try:
            value = cap.handler(**(args or {}))
        except Exception as exc:                            # 函数体抛错：要人介入
            self.publish("call.error", pid=pid, fn=fn, source=source,
                         data={"reason": type(exc).__name__, "caller": caller})
            return Result(status="error", reason=type(exc).__name__,
                          text=f"{type(exc).__name__}: {exc}",
                          elapsed_ms=int((time.perf_counter() - started) * 1000))
        finally:
            self._pop_caller()

        text, data, images = self._split(value)
        res = Result(status="ok", text=text, data=data, images=images,
                     elapsed_ms=int((time.perf_counter() - started) * 1000))
        self.publish("call.ok", pid=pid, fn=fn, source=source,
                     data={"text": text, "result": data, "caller": caller})
        return res

    def _why_missing(self, pid: str, fn: str) -> str:
        """找不到能力时的那句话。模型靠它决定下一步，所以别混成一句「未知」。"""
        if pid == DEV_PID:
            return f"开发者工具集里没有 {fn}"
        if pid == SELF_PID:
            return f"自我工具集里没有 {fn}"
        if pid in self.plugins:
            return f"插件 {pid} 没有能力 {fn}"
        prog = self.programs.get(pid)
        if prog is not None:
            return f"「{prog.title}」没有能力 {fn}"
        return f"未知程序 {pid}"

    @staticmethod
    def _split(value) -> tuple[str, dict, list]:
        """三面返回：``text`` 给模型，``data`` 给界面，``images`` 走 file part。

        ``images`` 必须**从 data 里摘出去**：它是 bytes，``json.dumps`` 撞上去
        要么炸要么靠 ``default=str`` 变成一坨 ``b'\x89PNG...'``。摘出来之后
        它只走 ``link`` 那条 ``Part.image`` 的路 —— 一条数据一个去处。
        """
        if value is None:
            return "", {}, []
        if isinstance(value, str):
            return value, {}, []
        if isinstance(value, dict):
            text = value.get("text")
            rest = {k: v for k, v in value.items() if k != "text"}
            raw = value.get("images")
            images: list = []
            keep: list = []
            if raw:
                for im in (raw if isinstance(raw, list) else [raw]):
                    # 只有真的带字节的才叫「图」：bytes 一进 json.dumps 就炸，
                    # 所以它必须从 data 里摘出去走 file part。其余形态（URL
                    # 列表、路径字符串、没有 raw 的 dict）留在 data 里 ——
                    # 摘掉它们，界面就永远等不到那个字段，而 text 还在说成功。
                    if isinstance(im, (bytes, bytearray)):
                        images.append(bytes(im))
                    elif isinstance(im, dict) and im.get("raw"):
                        images.append(im)
                    else:
                        keep.append(im)
            if keep:
                rest["images"] = keep
            elif "images" in rest:
                rest.pop("images", None)
            if text is None:
                return json.dumps(rest, ensure_ascii=False, default=str), rest, images
            return str(text), rest, images
        return json.dumps(value, ensure_ascii=False, default=str), {"value": value}, []

    def _reject(self, pid: str, fn: str, source: str, why: str, started: float,
                caller: str | None = None) -> Result:
        self.publish("call.rejected", pid=pid, fn=fn, source=source,
                     data={"reason": why, "caller": caller})
        return Result(status="rejected", reason=why, text=why,
                      elapsed_ms=int((time.perf_counter() - started) * 1000))

    # -- 给 agent 侧的一条便利：wire name 直接落到 dispatch
    def call_wire(self, wire: str, args: dict, source: str = "agent",
                  caller: str | None = None) -> Result:
        cap = self.capabilities().get(wire)
        if cap is None:
            return self._reject("", wire, source, f"未知能力 {wire}", time.perf_counter())
        return self.dispatch(cap.pid, cap.fn, args, source, caller=caller)


# --------------------------------------------------------------------- 插件体检
# 写插件这件事可以被静态体检：只在需要时才调它，不必每步都看。

def _binds_name(node, name: str) -> bool:
    """这段作用域里是否自己定义了 ``name``（参数 / 赋值 / for / with / 解包）。

    假阳性门的全部理由：插件完全可以自己写一个叫 ``ctx`` 的局部变量
    （``ctx = parse(...)``）。那不是宿主注入的那个，替它报错就是误报机器。
    """
    args = getattr(node, "args", None)
    if args is not None:
        for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if a.arg == name:
                return True
        for extra in (args.vararg, args.kwarg):
            if extra is not None and extra.arg == name:
                return True

    def targets(n) -> list[str]:
        if isinstance(n, ast.Name):
            return [n.id]
        if isinstance(n, (ast.Tuple, ast.List)):
            return [x for e in n.elts for x in targets(e)]
        if isinstance(n, ast.Starred):
            return targets(n.value)
        return []

    for n in ast.walk(node):
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            tg = n.targets if isinstance(n, ast.Assign) else [n.target]
            for t in tg:
                if name in targets(t):
                    return True
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
            if name in targets(n.target):
                return True
        elif isinstance(n, ast.withitem) and n.optional_vars is not None:
            if name in targets(n.optional_vars):
                return True
    return False


def ctx_misuse(tree) -> list[str]:
    """``backend.py`` 里用了契约上没有的 ``ctx.<attr>``（静态判断，不执行）。

    挡的是**「文档写了、代码没有」**那种病：``docs/plugin-mechanism.md`` 曾承诺
    ``ctx.call(...)`` 而 ``Context`` 上根本没有这个方法 —— 照着写的插件会通过
    全部四道旧校验（探针只 exec_module，不调函数），然后在用户点按钮那一刻炸。
    """
    known = services_of("backend")
    bad: list[str] = []

    def watch(node, shadowed: bool) -> None:
        for child in ast.walk(node):
            if (isinstance(child, ast.Attribute) and isinstance(child.value, ast.Name)
                    and child.value.id == "ctx" and not shadowed
                    and child.attr not in known):
                bad.append(f"ctx.{child.attr} 不在宿主契约里")

    scopes = [n for n in tree.body
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for fn in scopes:
        if not _binds_name(fn, "ctx"):
            watch(fn, False)
    # 模块级（函数之外）的语句：它们共享一个作用域
    loose = ast.Module(body=[n for n in tree.body if n not in scopes], type_ignores=[])
    if not _binds_name(loose, "ctx"):
        watch(loose, False)
    return sorted(set(bad))


def check_plugin(path: Path) -> dict:
    """对一个插件目录做四道静态校验（不执行、不 import）。

    返回 {"ok": bool, "errors": [...], "functions": [...]}。
    """
    path = Path(path)
    errors: list[str] = []
    manifest: dict = {}
    if path.name in RESERVED_PIDS:
        errors.append(f"目录名{reserved_reason(path.name)}")
    mf = path / "plugin.json"
    if not mf.is_file():
        errors.append("缺 plugin.json")
    else:
        try:
            manifest = json.loads(mf.read_text(encoding="utf-8"))
            if not re.match(r"^[a-z][a-z0-9_]{0,31}$", path.name):
                errors.append(f"目录名 {path.name!r} 应匹配 ^[a-z][a-z0-9_]{{0,31}}$")
        except ValueError as exc:
            errors.append(f"plugin.json 不是合法 JSON：{exc}")
    # 界面入口：网页（.html）或原生窗口（.py）。写错的入口 = 用户点开是白板，
    # 所以它和 backend.py 一样要过静态检查 —— 不执行，只解析。
    ui_name = (manifest.get("ui") or "ui/index.html")
    ui_path = path / ui_name
    if ui_path.suffix.lower() == ".py":
        if not ui_path.is_file():
            errors.append(f"缺原生窗口入口 {ui_name}")
        else:
            import ast
            try:
                ast.parse(ui_path.read_text(encoding="utf-8"))
            except SyntaxError as exc:
                errors.append(f"{ui_name} 语法错误：第 {exc.lineno} 行 {exc.msg}")
    elif not ui_path.is_file():
        errors.append(f"缺界面 {ui_name}（没有页面的插件算没做完）")

    backend = path / "backend.py"
    fns: list[str] = []
    if not backend.is_file():
        errors.append("缺 backend.py")
    else:
        import ast
        try:
            tree = ast.parse(backend.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            errors.append(f"backend.py 语法错误：第 {exc.lineno} 行 {exc.msg}")
            tree = None
        if tree is not None:
            import builtins
            for node in tree.body:
                if not isinstance(node, ast.FunctionDef) or node.name.startswith("_"):
                    continue
                fns.append(node.name)
                # 能力名撞内置名：一旦定义 list()，本模块里所有 list(...) 都变成
                # 调它自己 —— 报错信息是「list() takes 0 positional arguments」，
                # 谁看都不知道发生了什么。所以在这里就拦住。
                if hasattr(builtins, node.name):
                    errors.append(f"{node.name}() 撞了 Python 内置名 —— "
                                  f"改个名字（如 {node.name}s / all_{node.name}），"
                                  f"否则模块内所有 {node.name}(...) 都会调到它自己")
                if ast.get_docstring(node) is None:
                    errors.append(f"{node.name}() 没有 docstring（模型只靠首行认识它）")
                for a in list(node.args.args):
                    if a.annotation is None and a.arg not in ("ctx",):
                        errors.append(f"{node.name}() 的参数 {a.arg} 没有类型注解")
            if not fns:
                errors.append("没有公开函数 —— 这个插件不提供任何能力")
            misuse = ctx_misuse(tree)
            if misuse:
                errors.append("；".join(misuse) + "。宿主只给这些："
                              + " / ".join("ctx." + n
                                           for n in sorted(services_of("backend"))))
    ui_kind = "native" if ui_name.endswith(".py") else "web"
    return {"ok": not errors, "errors": errors, "functions": fns, "uiKind": ui_kind,
            "uiName": ui_name, "title": manifest.get("title", path.name)}
