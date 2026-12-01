"""宿主 LLM 服务 —— 程序借宿主的连接问一句话。凭据、协议与记账都在 aaas-service。

**为什么是服务，不是一件「能力」**（与 ``SERVICES`` 里其它名字同一条判据）：

* 能力属于**某个程序**，调它等于「另一个程序在动手」—— 环检测、调用栈、
  ``call.ok`` 审计都要为一个并不存在的程序开洞；
* LLM 没有那个程序。它是一条由宿主代理出去、归属由 pid 决定的**连接**：
  配额按 pid 记，事件带 pid。所以它在 ``SERVICES`` 里只占 ``backend`` 这一面 ——
  页面负责画，不负责花钱。

**为什么必须 job 化**（``ask`` 立刻返回、``wait`` 才等）：

``link._SerialExecutor`` 那条注释说透了 —— 一个程序的执行体串行在一条 daemon
线程上，一个跑 30 秒的 shell 冻住的不是一次调用，是**整条链路**（心跳发不出去、
取消帧收不到）。插件后端就是执行体，所以同步等一次模型回答与它完全同形。

    r = ctx.llm.ask(prompt, system=...)      # 立刻返回 {"status":"queued","job":...}
    ctx.llm.wait(r["job"], timeout=20)       # 想等的人自己等（给多少等多少）

**为什么不蹭程序自己那条 Link**（这是 ``purpose="llm"`` 这套设计的判据，四条）：

1. 它的 ``_turn`` 是单值、执行体串行 —— 后台汇总会堵住人正在打的那句话；
2. 它的 ``instructions`` 是**这个程序的自我**（plugin.md + agent.md）——
   塞「你是摘要器」等于改写它的人格；
3. 它声明了全部工具 —— 「汇总消息」那一轮完全可能去调 ``digest``，递归烧额度；
4. 它会落进 ``sessions/`` —— 面板里多出一段假对话，下一轮它读到自己「刚汇报过汇总」。

所以这里自己管一条**无工具面**的连接：``functions=()``（结构上不可能递归）、
不碰 ``sessions/``、每轮显式 ``history=[]``。

**三个只在读代码时才会发现的坑**（都写成了门）：

* ``aaas.Caller.send`` 在 ``historyMode="stateless"`` 下会把这一轮的问答
  **自动追加进** ``self.history``（``caller.py:503-508``）。省略 ``history`` 时
  下一轮会把上一轮一起发过去 —— token 涨、结果漂，而且**不报错**。
  所以每一轮都显式 ``history=[]``；只在 stateless 下传（session 模式下传了会抛）。
* ``instructions.turn`` 是要协商的特性。服务端没有它时**不能假装 system 生效**：
  折进正文，并在回执里如实说一句。
* 协议里**没有** ``max_tokens`` / ``temperature`` —— 生成长度由服务端决定。
  所以这里不提供这两个旋钮：给一个不起作用的旋钮，比不给更坏。

**记账口径**（照抄服务端 ``usage.py`` 立下的规矩）：token 以轮终态为准，
读不到就记 ``null``，**绝不估算、绝不填 0**；任何一轮未知，合计就报 ``null``。

**超时归谁定**：``llm.timeout_s`` 写了就照写的办（``null`` = 不限），
没写才落到内核兜底 ``DEFAULT_JOB_TIMEOUT``。兜底防的是「服务端永不回话、job 永远
``running``、而 job 只活 10 分钟 —— 过了连查都查不到」，**不是「我认为你该等多久」**。
``wait`` 同理：不传有默认，传了就照办，内核不夹。判据一句话 ——
**每一处 ``if …: 改小这个数`` 都要能指着一行协议说「不改就是错的」，指不出来就别改。**
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aaas
from aaas import FunctionDeclaration, FunctionResult, Part, Tool

from . import bridge
from . import conv as convs
from .settings import DEFAULT_URL

# 单次输入上限：超了截断，并在回执里说清（绝不静默）。
MAX_PROMPT = 12_000
# 协议上限：``instructions`` >= 4096 字符时服务端在 2ms 内判 PARAMS_INVALID。
# 与 ``link.MAX_INSTRUCTIONS`` 是同一条事实（selftest 断言两者相等，防漂）。
MAX_INSTRUCTIONS = 4_000

DEFAULT_WAIT = 20.0
# 一轮的**兜底**超时（秒）：只防一件事 —— 服务端永不回话时 job 永远 ``running``。
# 它不是上限：``llm.timeout_s`` 写了就照写的办，``null`` = 不限。
# （以前这里是 ``max(5.0, min(secs, MAX_JOB_TIMEOUT))``：写 300 得 120、
# 写 1 得 5，回执还只报夹完之后那个数 —— 那不是防护，是替人做决定。）
DEFAULT_JOB_TIMEOUT = 45.0

DAILY_ROUNDS = 50
DAILY_TOKENS = 200_000
QUEUE_PER_PID = 3
GLOBAL_CONCURRENCY = 4
CACHE_TTL = 600.0
JOB_KEEP = 600.0

# 造 Caller 的**唯一**出口，同时是测试注入点（selftest [59] 用替身跑真链路，
# 不打网）。与 ``link.CALLER_CLASS`` 同一个形状 —— 两处都得能换，否则
# 「门验的是我们发了什么」这句话在那条链路上就断了。
CALLER_CLASS: type | None = None

_SELF = "你是一个没有工具的推理端点：只回答问题，不调用任何东西。"
# 有工具面时**不**沿用上面那句（那是假话，会让模型明明有手却以为没有）。
# 这一句只陈述事实，不是人格：内核不替任何程序拟人设。
_WITH_TOOLS = "你可以调用声明给你的那些工具；不需要时就别调。"

_TERMINAL = ("ok", "error", "rejected", "cancelled", "timeout",
             # 下面两个不是「失败」也不是「成功」，是两件不同的真话：
             #   invalid —— 模型没交出结构化结果（换个措辞重来有救）
             #   limited —— 真撞到了 max_steps（没设过就永远不会有）
             "invalid", "limited")


def _make_caller(url: str, token) -> Any:
    """建一条 Caller。重连会反复经过这里，所以只此一处 new。"""
    cls = CALLER_CLASS or aaas.Caller
    return cls(url, token=token)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _fmt_secs(secs: float) -> str:
    """秒数的人话：``45`` / ``1.5`` / ``0.2`` —— 不把 0.2 说成「0 秒」。"""
    return f"{float(secs):g}"


#: ``resolve_timeout`` 的四种来源，各一句人话（``timeout`` 终态的 reason 用它）。
#: 报错时**必须说清是哪一种**：极简不等于沉默 —— 一旦内核不替你掐表，那句
#: reason 就是人定位问题的唯一线索。
_TIMEOUT_SRC = {
    "default": "没写 `llm.timeout_s`，用的是内核兜底",
    "config": "你写的 `llm.timeout_s`",
    "bad": "`llm.timeout_s` 写的那个值看不懂（要正数秒，或 null = 不限），用了内核兜底",
    "none": "`llm.timeout_s: null`（你说不限时）",
}


def resolve_timeout(cfg: dict | None) -> tuple[float | None, str]:
    """一轮的超时秒数与**它从哪来**：``(secs, source)``，``secs=None`` = 不限。

    这是内核在这件事上的**全部**判断 —— 只给兜底，不设上限：

    =========================  ======================  ====================
    ``llm.timeout_s``          返回                    意思
    =========================  ======================  ====================
    没写                        ``(45.0, "default")``   内核兜底（防永不回话）
    ``null``                    ``(None, "none")``      你说了不限，靠 ``cancel``
    ``300``                     ``(300.0, "config")``   照写的办（**不被夹到 120**）
    ``0.5``                     ``(0.5, "config")``     也照办（**不被抬到 5**）
    ``0`` / ``-3`` / ``"x"``    ``(45.0, "bad")``       看不懂 → 兜底，并在回执里说清
    =========================  ======================  ====================

    为什么要 ``source``：夹取时代所有的错都长一个样（「45 秒没有结果」），
    人分不清是「我写的」「兜底」「我写错了」。现在 ``out["timeout_source"]``
    与那句 reason 一起把这件事说穿。

    Args:
        cfg: ``plugin.json`` 里 ``llm`` 那一段（传整个 manifest 不算数）。

    Returns:
        ``(secs | None, source)``；``source`` ∈ ``default`` / ``config`` / ``none`` / ``bad``。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    if "timeout_s" not in cfg:
        return DEFAULT_JOB_TIMEOUT, "default"
    raw = cfg.get("timeout_s")
    if raw is None:
        return None, "none"
    # bool 是 int 的子类：``true`` 在这里不是「1 秒」，是「写错了」。
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return DEFAULT_JOB_TIMEOUT, "bad"
    try:
        secs = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_JOB_TIMEOUT, "bad"
    # NaN / inf / 非正数都不是时长。看不懂就兜底 —— 但**照实说**看不懂。
    if not (secs > 0) or secs != secs or secs == float("inf"):
        return DEFAULT_JOB_TIMEOUT, "bad"
    return secs, "config"


def _wait_secs(timeout) -> float | None:
    """``wait`` 该等多少秒。``None`` = 一直等到终态（你不给上限，内核不加）。"""
    if timeout is None:
        return None
    try:
        secs = float(timeout)
    except (TypeError, ValueError):
        return DEFAULT_WAIT
    if secs != secs:                      # NaN
        return DEFAULT_WAIT
    return max(0.0, secs)                 # 负数 = 0（立刻看一眼），不是「不限」


#: pid → 此刻有几层工具在执行。
#:
#: 为什么不用 ``threading.local``（内核的环检测用的就是它）：工具跑在 LLM 的
#: 执行线程上，那条线程的 dispatch 栈是空的 —— 于是 ``if pid in chain`` 永远为假，
#: 内核看不见这条递归。而 pid 级计数器看得见，**也能看见从工具里踢出来的另一条
#: 线程**。这里只做读数，不做闸：额度本身是人配的，递归烧到日额度就停。
_DEPTH: dict[str, int] = {}
_DEPTH_LOCK = threading.Lock()


def depth_of(pid: str) -> int:
    with _DEPTH_LOCK:
        return _DEPTH.get(pid, 0)


def _raw_error(err: Any) -> str | None:
    """错误**原样透传**成文本：有 wire 形状就给 wire，没有就给它的 ``str``。

    只做序列化，不做取舍 —— 少一个字段，读的人就少一条能据以行动的事实。
    ``None`` 原样是 ``None``（「没有错误对象」与「错误对象是空的」不是一回事）。
    """
    if err is None:
        return None
    wire = getattr(err, "to_wire", None)
    if callable(wire):
        try:
            return json.dumps(wire(), ensure_ascii=False)
        except Exception:                      # 序列化不了就退回 str，别把错误吞掉
            pass
    return str(err)


def _int_cfg(rt, pid: str, key: str) -> int | None:
    """读一个整数型配置。**没写 = None = 不设限。**

    与 ``DAILY_ROUNDS`` 那种「出厂默认额度」不同：这一族的值**没有默认** ——
    「该不该限、限多少」是写 plugin.json 的那个人的判断，不是内核的。内核只在
    真撞到限的时候如实说撞到了（``limited``），没撞到就什么都不说。
    """
    prog = rt.program(pid)
    cfg = (getattr(prog, "manifest", None) or {}).get("llm")
    cfg = cfg if isinstance(cfg, dict) else {}
    raw = cfg.get(key)
    if raw is None:
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _depth_enter(pid: str) -> None:
    with _DEPTH_LOCK:
        _DEPTH[pid] = _DEPTH.get(pid, 0) + 1


def _depth_leave(pid: str) -> None:
    with _DEPTH_LOCK:
        left = _DEPTH.get(pid, 0) - 1
        if left <= 0:
            _DEPTH.pop(pid, None)
        else:
            _DEPTH[pid] = left


class _Rejected(Exception):
    """**改一下就能成功**的那一类失败（没声明 / 额度用尽 / 没连上）。

    与 ``error`` 分开不是措辞问题：``rejected`` 的 ``text`` 要写出路，
    调用方（一个 agent）会照着改；``error`` 要人介入，它照着重试只会更糟。
    """


def _jsonschema_of(spec: dict) -> dict:
    """最简 schema DSL → JSON Schema。

        {"summary": "string", "topics": ["string"], "urgent": "boolean"}

    为什么给一个 DSL 而不是要求调用方写完整 JSON Schema：写 ``["string"]`` 比写
    ``{"type":"array","items":{"type":"string"}}`` 少一半错，而错的那一半**不会**
    报错 —— 模型只是收不到正确的约束。认不出的写法原样透传（那是调用方自己的
    schema，内核不该假装懂它）。
    """
    kinds = {"string": "string", "str": "string", "text": "string",
             "int": "integer", "integer": "integer", "number": "number",
             "bool": "boolean", "boolean": "boolean"}

    def one(value):
        if isinstance(value, dict):
            props = {k: one(v) for k, v in value.items()}
            return {"type": "object", "properties": props,
                    "required": list(props)}
        if isinstance(value, (list, tuple)):
            return {"type": "array", "items": one(value[0]) if value else {}}
        if isinstance(value, str):
            kind = kinds.get(value.strip().lower())
            return {"type": kind} if kind else {"type": "string",
                                                "description": value}
        return {}

    return one(spec or {})


def _check(schema: dict, data: dict) -> str | None:
    """宿主侧的最小校验：**只查必填**。

    类型交给服务端（它按 parameters 校验）；这里只在模型交出来的东西缺字段时
    给一句能照着改的话 —— 那是 ``invalid`` 与 ``ok`` 的唯一分界。
    """
    for key in schema.get("required") or ():
        if key not in data:
            want = sorted((schema.get("properties") or {}))
            return f"缺字段 `{key}`（这次要的是 {want}）"
    return None


class Toolset:
    """一个会话带的**能力面快照**。默认空。

    空面是**结构上的保证**：``functions=()`` 意味着模型拿不到任何函数，所以
    「问一句话」这件事永远不可能递归调用自己 —— 这正是旧的 ``ask``。零漂移
    因此是构造出来的：``ask`` 就是 ``Toolset.empty()`` 这个退化实例，不是
    另一条代码路径（两套路径一定会漂，而漂的时候没有日志）。

    ``spec`` 的三种取值（都来自 manifest，**缺省不设限**）：

      * ``None`` / ``"self"`` → 这个程序自己的全部能力
      * ``[]``                → 明确不给（旧行为）
      * ``["a", "b"]``        → 点名（按 wire 名；缺哪个就报哪个，不静默少给）
    """

    __slots__ = ("caps", "spec", "finalize")

    def __init__(self, caps=(), spec=None, finalize=None) -> None:
        self.caps = tuple(sorted(caps, key=lambda kv: kv[0]))
        self.spec = spec
        #: 交付口（JSON Schema）。``None`` = 这一轮只要文本。
        self.finalize = finalize

    def with_finalize(self, schema) -> "Toolset":
        """要结构化结果：在声明里追加 ``emit_result``。**出口与工具分开。**"""
        if not schema:
            return self
        return Toolset(self.caps, spec=self.spec,
                       finalize=_jsonschema_of(dict(schema)))

    @classmethod
    def empty(cls) -> "Toolset":
        """什么都没有的那一份 —— 与旧 ``functions=()`` 逐字节相同。"""
        return cls()

    @classmethod
    def of(cls, rt, pid: str, spec=None) -> "Toolset":
        """按 manifest 里的说法取一份面。**缺省 = 全量。**"""
        caps = dict(rt.capabilities_of(pid))
        if spec is None or spec == "self":
            return cls(caps.items(), spec=spec)
        names = [str(x) for x in (spec or ())]
        missing = [n for n in names if n not in caps]
        if missing:
            raise _Rejected(
                f"工具面里有 {missing}，但 `{pid}` 现在没有这些能力。"
                f"可用的有 {sorted(caps)[:12]} —— 改 plugin.json 的 `llm.tools`。")
        return cls(((n, caps[n]) for n in names), spec=spec)

    @property
    def empty_face(self) -> bool:
        """真正的「什么都没有」：既没工具也没交付口 —— 旧的 ``ask``。"""
        return not self.caps and self.finalize is None

    def signature(self) -> tuple:
        """面的指纹（含 desc/params/timeout/交付口）—— 它就是会话键的一半。

        交付口也必须进来：两个 schema 不同的会话共用一条连接时，后声明的那条
        会改掉前一条的 ``emit_result`` 参数面，而错在模型那一侧、本地无日志。
        """
        base = bridge.signature(dict(self.caps))
        if self.finalize is None:
            return base
        return base + (("__finalize__",
                        json.dumps(self.finalize, sort_keys=True,
                                   ensure_ascii=False)),)

    def declarations(self) -> tuple:
        out = [bridge.declaration_of(cap) for _, cap in self.caps]
        if self.finalize is not None:
            out.append(FunctionDeclaration(
                name="emit_result",
                description=("交出最终结果。这是**唯一出口** —— 调用它之后就完成"
                             "交付，别再调别的工具。"),
                parameters=self.finalize,
                metadata={"plugin": "", "fn": "emit_result"},
            ))
        return tuple(out)

    def tools(self, handler) -> list:
        out = [Tool(declaration=bridge.declaration_of(cap),
                    fn=handler(cap.pid, cap.fn))
               for _, cap in self.caps]
        if self.finalize is not None:
            out.append(Tool(declaration=self.declarations()[-1],
                            fn=handler("", "emit_result")))
        return out

    def instructions(self, system: str | None = None) -> str:
        """声明时用的默认自我认知。**空面说真话，有面不塞人格。**

        空面就是旧的那句（模型确实一个函数都没有）；有面时给了 ``system`` 就用，
        没给就陈述事实 —— 内核不替任何程序决定它是谁。
        """
        if self.empty_face:
            return (system or _SELF)[:MAX_INSTRUCTIONS] or _SELF
        return (system or _WITH_TOOLS)[:MAX_INSTRUCTIONS]


class _Chan:
    """一个会话：一条连接 + 一份已声明的工具面（懒建、复用、可重连）。

    串行锁是**这条会话**的：同一份面的两次 ask 排队，不同面互不相干
    （它们本来就是两条连接 —— ``declare`` 是全量的，共用的代价是静默串面）。
    """

    __slots__ = ("pid", "toolset", "caller", "lock", "inflight", "last",
                 "error", "rev", "exec_", "declared", "job")

    def __init__(self, pid: str, toolset: Toolset | None = None) -> None:
        self.pid = pid
        self.toolset = toolset if toolset is not None else Toolset.empty()
        self.caller: Any = None
        # 工具执行器：**懒建**。空面会话永远不会有它（没有工具可执行）。
        self.exec_: bridge.SerialExecutor | None = None
        self.declared: tuple = ()
        #: 这条会话正在跑的那一轮。同会话串行，所以只有一个。
        self.job: Job | None = None
        self.lock = asyncio.Lock()   # 3.10+ 起不绑定事件循环，可以在问的那一侧建
        self.inflight = 0
        self.last = 0.0
        self.error: str | None = None
        self.rev = ""


@dataclass
class Job:
    """一次问与答。**跨线程**：worker 在事件循环里写，等的人在别的线程读。"""

    id: str
    pid: str
    tag: str
    prompt_chars: int
    prompt_sha: str
    created: float
    status: str = "queued"          # queued | running | ok | error | rejected | cancelled | timeout
    text: str = ""
    reason: str | None = None
    note: str = ""
    tokens_in: int | None = None
    tokens_out: int | None = None
    elapsed_ms: int | None = None
    turn_id: str = ""
    reuse: bool = False
    truncated: bool = False
    cancel_flag: bool = False
    # ---- 会话模型补上的正式字段（以前是 getattr 动态挂上去的）----
    prompt: str = ""                # 正文：不进日志、不进 as_dict（隐私默认关）
    system: str | None = None
    toolset: Any = None             # Toolset
    conv: Any = None                # conv.Conv（历史；None = 无历史）
    lease: tuple = ()               # (key, owner)：历史租约，终态时释放
    data: dict | None = None        # schema 给了才有：模型交出来的那个对象
    calls: list = field(default_factory=list)   # 钱花在哪几次调用上
    steps: int = 0                  # 这一轮走了几步
    depth: int = 0                  # 峰值：执行工具时这个 pid 有几层在跑
    limited: bool = False           # 真撞到了 max_steps（没设过就永远 false）
    timeout_s: float | None = None  # 这一轮的超时（None = 不限）
    timeout_source: str = ""        # default | config | none | bad —— 这个数从哪来
    ev: threading.Event = field(default_factory=threading.Event)

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "job": self.id,
            "text": self.text,
            "reason": self.reason,
            "note": self.note,
            "tokens": {"in": self.tokens_in, "out": self.tokens_out},
            "model": "aaas-service",
            "tag": self.tag,
            "elapsed_ms": self.elapsed_ms,
            "reuse": self.reuse,
            "truncated": self.truncated,
            # 只增不改：旧调用方读旧键，新调用方读这三个
            "data": self.data,
            "calls": list(self.calls),
            "steps": self.steps,
            "depth": self.depth,
            # 超时口径：**这个数从哪来**。夹取时代它是查不出来的。
            "timeout_s": self.timeout_s,
            "timeout_source": self.timeout_source,
        }


class _Usage:
    """按程序、按天记的用量（``workspace/llm-usage.json``）。

    为什么要落盘：重启清零等于「重启一下就多一天的额度」，一个死循环只要
    重启宿主就能一直烧下去。日期一换就整份重来 —— 这是**日**额度。
    """

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / "llm-usage.json"
        self._lock = threading.Lock()
        self._data = self._load()

    @staticmethod
    def _today() -> str:
        return time.strftime("%Y-%m-%d")

    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict) or raw.get("date") != self._today():
            return {"date": self._today(), "pids": {}}
        if not isinstance(raw.get("pids"), dict):
            raw["pids"] = {}
        return raw

    def _row(self, pid: str) -> dict:
        row = self._data["pids"].get(pid)
        if not isinstance(row, dict):
            row = {"rounds": 0, "tokens_in": 0, "tokens_out": 0,
                   "known": 0, "unknown": 0}
            self._data["pids"][pid] = row
        for k, v in (("rounds", 0), ("tokens_in", 0), ("tokens_out", 0),
                     ("known", 0), ("unknown", 0)):
            row.setdefault(k, v)
        return row

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}."
                                 f"{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def add_round(self, pid: str) -> None:
        """``sendInput`` **被受理**就记一轮：请求已经发出去了，那就是一次消耗。"""
        with self._lock:
            self._row(pid)["rounds"] += 1
            self._save()

    def add_tokens(self, pid: str, tin: int | None, tout: int | None) -> None:
        with self._lock:
            row = self._row(pid)
            if tin is None and tout is None:
                row["unknown"] += 1          # 读不到就记「未知」，不记 0
            else:
                row["known"] += 1
                row["tokens_in"] += int(tin or 0)
                row["tokens_out"] += int(tout or 0)
            self._save()

    def snapshot(self, pid: str | None = None) -> dict:
        with self._lock:
            data = json.loads(json.dumps(self._data))     # 一份快照，别把锁里的东西递出去
        if pid is not None:
            rows = {pid: self._row_copy(data, pid)}
        else:
            rows = {k: self._row_copy(data, k) for k in data["pids"]}
        return {"date": data["date"], "pids": rows,
                "quota": {"rounds": DAILY_ROUNDS, "tokens": DAILY_TOKENS}}

    @staticmethod
    def _row_copy(data: dict, pid: str) -> dict:
        row = data["pids"].get(pid) or {}
        known = int(row.get("known", 0))
        unknown = int(row.get("unknown", 0))
        total = None if unknown or not known else (
            int(row.get("tokens_in", 0)) + int(row.get("tokens_out", 0)))
        return {"rounds": int(row.get("rounds", 0)),
                "tokens": total,
                "tokens_in": int(row.get("tokens_in", 0)),
                "tokens_out": int(row.get("tokens_out", 0)),
                "known": known, "unknown": unknown}


class Service:
    """宿主那一份 LLM 服务。**进程里一个**，由 ``Runtime`` 持有（``rt.llm``）。

    线程模型：一条 daemon 线程跑一个 asyncio 循环，所有连接与轮都活在那条循环上；
    ``ask`` 从任意线程进来，只做「校验 + 记账 + 投递」，立刻返回。
    """

    def __init__(self, runtime, root: Path, cfg: dict | None = None) -> None:
        self.rt = runtime
        self.root = Path(root)
        self.cfg = dict(cfg or {})
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}
        # 会话键 = (pid, 工具面指纹)。``_chans`` 是「空面会话」的兼容视图：
        # 旧路径（ask）与门都按 pid 取它，语义正好是那条无工具面的连接。
        self._sessions: dict[tuple, _Chan] = {}
        self._chans: dict[str, _Chan] = {}
        self._cache: dict[str, tuple[float, dict]] = {}
        self._usage = _Usage(self.root)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sem: asyncio.Semaphore | None = None
        self._ready = threading.Event()
        self._closed = False

    # ------------------------------------------------------------ 对外
    def ask(self, pid: str, prompt: str, *, system: str | None = None,
            tag: str = "") -> dict:
        """问一句，**立刻**返回。这是 ``turn(tools=[])`` 的退化壳。

        零漂移是**构造**出来的，不是靠测试兜底：空工具面 + 无 schema + 无历史
        ＝旧的 ``ask``，声明与请求逐字节相同（门 1 守的就是这一条）。
        """
        return self._ask(pid, prompt, Toolset.empty(), system=system, tag=tag)

    def turn(self, pid: str, prompt: str, *, tools=None, schema=None,
             system: str | None = None, tag: str = "", conv=None) -> dict:
        """一个 turn：可以带工具面、可以要结构化结果。**立刻**返回。

        ``tools`` 缺省 ``None`` = 这个程序自己的**全部**能力（不设限是缺省，
        内核不替你猜）；``[]`` = 明确不给；``["a"]`` = 点名。
        ``schema`` 给了就在声明里追加 ``emit_result``，模型交出 ``data`` 才算
        ``ok``；没交就是 ``invalid``（如实说，不假装成功）。

        被拒时返回 ``{"status":"rejected","text":<出路>}`` —— 每一句都指明
        哪条配置该改，让人自己能定位。
        """
        try:
            ts = Toolset.of(self.rt, pid, tools).with_finalize(schema)
        except _Rejected as exc:
            return self._no(str(exc))
        return self._ask(pid, prompt, ts, system=system, tag=tag, conv=conv)

    def _ask(self, pid: str, prompt: str, toolset: Toolset, *,
             system: str | None = None, tag: str = "", conv=None) -> dict:
        """``ask`` 与 ``turn`` 的**同一份**实现 —— 一条路径，不是两条。"""
        prompt = str(prompt or "")
        if not prompt.strip():
            return self._no("问一句空话没有意义：prompt 不能为空")
        why = self._why_reject(pid)
        if why:
            return self._no(why)
        prog = self.rt.program(pid)
        cfg = (getattr(prog, "manifest", None) or {}).get("llm")
        cfg = cfg if isinstance(cfg, dict) else {}

        today = self._usage.snapshot(pid)["pids"].get(pid) or {}
        limit = int(cfg.get("daily_rounds", DAILY_ROUNDS))
        if int(today.get("rounds", 0)) >= limit:
            return self._no(f"今日轮数用尽（{limit} 轮）。"
                            f"要么明天再来，要么让人在 plugin.json 里调大 "
                            f'`llm.daily_rounds`（现在是 {limit}）。')

        chan = self._session(pid, toolset)
        co = None
        if conv:
            try:
                co = convs.Conv(self.root, pid, str(conv))
            except ValueError as exc:
                return self._no(str(exc))
        with self._lock:
            if chan.inflight >= 1 + QUEUE_PER_PID:
                return self._no(f"这个程序已经有 1 轮在跑、{QUEUE_PER_PID} 轮在等 —— "
                                f"先在等的那几轮里挑一个，别一次投一堆。")
            truncated = len(prompt) > MAX_PROMPT
            if truncated:
                prompt = prompt[:MAX_PROMPT]
            system = (system or "")[:MAX_INSTRUCTIONS] or None
            key = _sha(f"{pid}|{toolset.signature()}|{conv or ''}|"
                       f"{system or ''}|{prompt}")
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                self.rt.publish("llm.done", pid=pid, source="system",
                                data={"reuse": True, "job": "", "tag": tag})
                out = dict(hit[1])
                out.update({"reuse": True, "note": "命中缓存（同样的问法 10 分钟内问过）"})
                return out
            job = Job(id="llm-" + uuid.uuid4().hex[:12], pid=pid, tag=str(tag or ""),
                      prompt_chars=len(prompt), prompt_sha=_sha(prompt),
                      created=time.time(), prompt=prompt, system=system,
                      toolset=toolset, conv=co)
            if co is not None:
                held = uuid.uuid4().hex[:12]
                if not convs.lease(co.key, held):
                    return self._no(
                        f"会话 `{conv}` 已经有另一轮在跑 —— 历史不能两个写者："
                        f"同时追加会穿插成「A问、B问、B答、A答」，模型下一轮读到的"
                        f"是错的因果。等它结束，或者换一个 conv 名字。")
                job.lease = (co.key, held)
            job.truncated = truncated
            self._jobs[job.id] = job
            chan.inflight += 1
            self._gc()
        # 正文**不进日志**（隐私默认关），只在 job 里 —— 现在是正式字段了。
        self.rt.publish("llm.queued", pid=pid, source="system",
                        data={"job": job.id, "tag": job.tag,
                              "prompt_chars": job.prompt_chars,
                              "prompt_sha": job.prompt_sha})
        try:
            self._submit(self._run(job))
        except Exception as exc:                       # 循环都起不来：如实说
            with self._lock:
                chan.inflight -= 1
            self._finish(job, "rejected",
                         reason=f"LLM 服务起不来：{type(exc).__name__}: {exc}")
            return self._no(job.reason or "LLM 服务起不来")
        return {"status": "queued", "job": job.id, "tag": job.tag,
                "truncated": truncated,
                "text": ("问的内容超过 %d 字符，已截断" % MAX_PROMPT) if truncated else ""}

    def wait(self, pid: str, jid, timeout: float | None = DEFAULT_WAIT) -> dict:
        """等一个 job 的终态。**等不及不算失败**：返回 ``status="running"``。

        与 ``status="timeout"`` 分开：那一个是**模型**超时（这一轮已经没了），
        这一个只是**你**没耐心（它还在跑，再 wait 一次就能拿到）。

        ``timeout=None`` = 一直等到终态；给了数就**照办** —— 不再暗夹到
        60 秒：你要 90 就等 90。你等的那条线程是你自己的，耐心不该由内核规定。
        """
        job = self._job(pid, jid)
        if job is None:
            return {"status": "rejected", "job": "", "text":
                    "没有这个 job（宿主重启过？job 只在内存里活 10 分钟）"}
        secs = _wait_secs(timeout)
        if secs is None:
            job.ev.wait()
            return job.as_dict()
        if not job.ev.wait(secs):
            return {"status": "running", "job": job.id, "tag": job.tag,
                    "text": f"{_fmt_secs(secs)} 秒还没出结果 —— 还在跑，"
                            f"稍后再 wait 一次"}
        return job.as_dict()

    def cancel(self, pid: str, jid) -> dict:
        """请求取消。**只表示受理**，终态看 ``wait``（与 aaas 同一条语义）。"""
        job = self._job(pid, jid)
        if job is None:
            return {"status": "rejected", "text": "没有这个 job"}
        if job.ev.is_set():
            return job.as_dict()
        job.cancel_flag = True
        tid, loop = job.turn_id, self._loop
        if tid and loop is not None:
            asyncio.run_coroutine_threadsafe(self._do_cancel(pid, tid), loop)
        return {"status": "cancelling", "job": job.id,
                "text": "已请求取消（终态看 wait）"}

    def usage(self, pid: str | None = None) -> dict:
        return self._usage.snapshot(pid)

    def status(self, pid: str) -> dict:
        """这个程序现在能不能用 LLM —— 四态里的前三种（第四种是「没有这一面」）。"""
        prog = self.rt.program(pid)
        manifest = getattr(prog, "manifest", None) or {}
        declared = isinstance(manifest.get("llm"), dict)
        with self._lock:
            chan = self._chans.get(pid)
        if chan is None or chan.caller is None:
            conn = "unknown" if not (chan and chan.error) else "down"
        else:
            conn = "up"
        return {"declared": declared, "conn": conn,
                "error": chan.error if chan else None,
                "today": self._usage.snapshot(pid)["pids"].get(pid) or {}}

    def stop(self) -> None:
        """收掉所有连接与那条循环。**必须能重复调**（退出路径会被走两遍）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop
            chans = list(self._sessions.values())
            pending = [j for j in self._jobs.values() if not j.ev.is_set()]
        # 先把还挂着的等待者叫醒。否则 ``stop`` 之后它们会一直等在 ``ev`` 上 ——
        # 不是崩溃，是「永远不知道已经结束了」。
        for job in pending:
            self._finish(job, "cancelled", reason="宿主关了 LLM 服务")
        if loop is None:
            return

        async def _bye():
            me = asyncio.current_task()
            # **顺序是硬的：先关连接，再收拾还在飞的轮。**
            # 关连接时 aaas 的 Caller 会给每个在飞的轮补一条「连接断了」的终态
            # （``Turn._fail``），于是它们能**正常收尾** —— 这也正是线上真实发生
            # 的顺序。反过来（先 cancel）会让那些协程死在 await 的半路上，退出时
            # 留下一串 "coroutine was never awaited"（自检里真的见过）。
            for ch in chans:
                caller, ch.caller = ch.caller, None
                if caller is not None:
                    try:
                        await caller.close()
                    except Exception:
                        pass
                ex, ch.exec_ = ch.exec_, None
                if ex is not None:           # 工具执行线程跟着这条会话一起收
                    try:
                        ex.shutdown()
                    except Exception:
                        pass
            others = [t for t in asyncio.all_tasks() if t is not me]
            if not others:
                return
            _done, pending = await asyncio.wait(others, timeout=1.0)
            for t in pending:                 # 关连接都不肯收尾的，才硬砍
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(_bye(), loop).result(10)
        except Exception:
            pass
        # 循环**最后**才停：上面那一下要靠它转起来。原来先 stop 再 gather，
        # gather 在已停的循环上立刻返回 —— 清理等于没做。
        try:
            loop.call_soon_threadsafe(loop.stop)
        except Exception:
            pass

    # ------------------------------------------------------------ 内部
    def _no(self, why: str) -> dict:
        self.rt.publish("llm.rejected", pid="", source="system", data={"why": why})
        return {"status": "rejected", "job": "", "text": why, "reason": why}

    def _why_reject(self, pid: str) -> str | None:
        if pid not in getattr(self.rt, "plugins", {}):
            return (f"LLM 只给程序用（`{pid}` 不是一个程序）—— "
                    f"小助理那边有自己的手，不需要这条路。")
        prog = self.rt.program(pid)
        manifest = getattr(prog, "manifest", None) or {}
        if not isinstance(manifest.get("llm"), dict):
            return ('这个程序还没有申请 LLM 额度：在 plugin.json 里加一段 '
                    '"llm": {"daily_rounds": 50} 就有了（宿主不替你决定花谁的钱）。')
        return None

    def _session(self, pid: str, toolset: Toolset | None = None) -> _Chan:
        """按 ``(pid, 工具面)`` 取会话。

        键必须带工具面：``declare`` 是**连接级全量声明**（aaas §3.2）—— 一个 pid
        上同时跑「空面摘要」与「开面取数」时，谁后声明谁赢，而错在模型那一侧，
        本地日志一切正常。这不是我们不想让它发生，是两条面共用一条连接就是错的。
        """
        ts = toolset if toolset is not None else Toolset.empty()
        key = (pid, ts.signature())
        with self._lock:
            ch = self._sessions.get(key)
            if ts.empty_face and ch is not None:
                live = self._chans.get(pid)
                if live is not ch:
                    # 有人 pop 掉了这条 pid 的兼容视图 —— 它的语义是「这条连接
                    # 作废、下次重连」（门靠它换替身 Caller）。别让它变成空操作，
                    # 否则下一个场景会拿到上一个场景的连接，特性完全不同。
                    ch.caller = None
                    ch.error = None
                    ch.rev = ""
            if ch is None:
                ch = self._sessions[key] = _Chan(pid, ts)
            if ts.empty_face:
                self._chans[pid] = ch      # 兼容视图：旧路径按 pid 取空面会话
            return ch

    def _chan(self, pid: str) -> _Chan:
        """旧的取法 = 空面会话（``ask`` 走的就是它）。"""
        return self._session(pid, Toolset.empty())

    def _job(self, pid: str, jid) -> Job | None:
        key = jid.get("job") if isinstance(jid, dict) else jid
        if not key:
            return None
        with self._lock:
            job = self._jobs.get(str(key))
        return job if job is not None and job.pid == pid else None

    def _gc(self) -> None:
        if len(self._jobs) <= 200:
            return
        cut = time.time() - JOB_KEEP
        for k in [k for k, j in self._jobs.items()
                  if j.ev.is_set() and j.created < cut]:
            self._jobs.pop(k, None)

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._closed:
                raise RuntimeError("LLM 服务已关闭")
            if self._loop is not None:
                return self._loop
            self._ready.clear()
            threading.Thread(target=self._bootstrap, name="aw-llm", daemon=True).start()
            ready = self._ready
        ready.wait(10)
        if self._loop is None:
            raise RuntimeError("LLM 服务起不来（事件循环线程没就绪）")
        return self._loop

    def _bootstrap(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._sem = asyncio.Semaphore(GLOBAL_CONCURRENCY)
        with self._lock:
            self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending,
                                                           return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            finally:
                loop.close()

    def _submit(self, coro) -> None:
        asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())

    def _timeout(self, pid: str) -> tuple[float | None, str]:
        """这一轮等多久（``None`` = 不限）与那个数从哪来。见 ``resolve_timeout``。"""
        prog = self.rt.program(pid)
        return resolve_timeout((getattr(prog, "manifest", None) or {}).get("llm"))

    def _int_cfg(self, pid: str, key: str) -> int | None:
        """读一个整数型配置。**没写 = None = 不设限**（不是「用默认值」）。"""
        return _int_cfg(self.rt, pid, key)

    def _finish(self, job: Job, status: str, *, text: str = "",
                reason: str | None = None, note: str = "") -> None:
        """落终态 + 唤醒等待者 + 喊一声。**只在这里 set event**（唯一出口）。"""
        # 租约先还，再喊人 —— 顺序反了就是一个**只在调度不利时出现**的 bug：
        # ``ev.set()`` 会立刻唤醒等的人，它转头就投下一轮；而租约若等到
        # ``_run`` 的 finally 才放，窗口期里下一轮会被自己的上一轮挡在门外
        # （rejected，盘上只有一对）。门抓到过它：症状是「第一轮 ok、第二轮
        # rejected」，而且时红时绿 —— 时序 bug 就是这副样子。
        if job.lease:
            _key, _owner = job.lease
            job.lease = ()
            convs.release(_key, _owner)
        job.status = status
        job.text = text or ""
        if reason:
            job.reason = reason
        if note:
            job.note = note
        job.elapsed_ms = int((time.time() - job.created) * 1000)
        job.ev.set()
        kind = {"ok": "llm.done", "rejected": "llm.rejected",
                "cancelled": "llm.cancelled", "invalid": "llm.invalid",
                "limited": "llm.limited"}.get(status, "llm.error")
        self.rt.publish(kind, pid=job.pid, source="system",
                        data={"job": job.id, "tag": job.tag, "status": status,
                              "reason": job.reason, "elapsed_ms": job.elapsed_ms,
                              "tokens_in": job.tokens_in,
                              "tokens_out": job.tokens_out})

    async def _run(self, job: Job) -> None:
        chan = self._session(job.pid, job.toolset)
        async with chan.lock:                       # 同一条会话串行：一次只跑一轮
            chan.job = job
            job.status = "running"
            try:
                async with self._sem:               # 全局并发：别把人家的 key 打爆
                    await self._one(job, chan)
            except _Rejected as exc:
                self._finish(job, "rejected", reason=str(exc))
            except Exception as exc:                # noqa: BLE001 - 任何意外都要落地
                self._finish(job, "error",
                             reason=f"{type(exc).__name__}: {exc}")
            finally:
                chan.job = None
                if job.lease:
                    convs.release(*job.lease)   # 租约一定要放，异常路径也一样
                chan.last = time.time()
                with self._lock:
                    chan.inflight = max(0, chan.inflight - 1)

    async def _caller(self, chan: _Chan, fresh: bool = False) -> Any:
        """拿到一条**已声明**的连接；没有就建，坏了就重连。"""
        if fresh and chan.caller is not None:
            old, chan.caller = chan.caller, None
            try:
                await old.close()
            except Exception:
                pass
        if chan.caller is not None:
            return chan.caller
        url = self.cfg.get("url") or DEFAULT_URL
        caller = _make_caller(url, self.cfg.get("token"))
        try:
            await caller.connect()
        except Exception as exc:
            chan.error = (f"aaas-service 没连上（{url}）："
                          f"{type(exc).__name__}: {exc}")
            raise _Rejected(chan.error + " —— 等它起来，或让人在设置里改地址") from exc
        ts = chan.toolset
        try:
            rev, names = await caller.declare(
                aaas.AgentDefinition(
                    revision=(f"{self.cfg.get('revision', 'workspace-v1')}-"
                              f"{chan.pid}-llm"),
                    instructions=ts.instructions(),
                    functions=ts.declarations(),
                ),
                tools=(() if ts.empty_face
                       else ts.tools(self._tool_handler(chan))),
            )
        except Exception as exc:
            try:
                await caller.close()
            except Exception:
                pass
            chan.error = f"声明失败：{type(exc).__name__}: {exc}"
            raise _Rejected(chan.error) from exc
        chan.caller = caller
        chan.error = None
        chan.rev = str(rev)
        chan.declared = tuple(names)
        return caller

    def _tool_handler(self, chan: _Chan):
        """这条会话的工具执行体：转给内核唯一入口。

        为什么要有自己的一条执行器：会话的工具回调跑在 **LLM 的事件循环**上，
        同步执行体在上面跑就会把心跳、取消、deadline 一起冻住 —— 与 Link 同一条
        理由（``bridge.SerialExecutor``），不是新的一套。
        """
        if chan.exec_ is None:
            chan.exec_ = bridge.SerialExecutor(f"llm-tool-{chan.pid}")
        base = bridge.make_handler(
            self.rt, chan.pid, chan.pid, chan.exec_,
            lambda: bridge.Vision.of(chan.caller), source="agent")

        def factory(pid: str, fn: str):
            if fn == "emit_result":       # 出口不是能力：不 dispatch、不进审计
                return self._finalize_handler(chan)
            run = base(fn)

            async def wrapped(**kw):
                return await self._step(chan, fn, kw, run)

            return wrapped

        return factory

    def _finalize_handler(self, chan: _Chan):
        """``emit_result`` 的执行体：只把结果记在 job 上。

        它是**协议位置**，不是某个程序的能力 —— 所以不进内核 dispatch，也不该
        被审计成「模型调了某个插件」。宿主侧只查必填（``_check``），类型交给
        服务端按 parameters 校验。
        """
        async def run(**kwargs):
            job = chan.job
            if job is None:
                return FunctionResult(status="error",
                                      parts=[Part.t("现在没有在跑的一轮")],
                                      reason="no_turn")
            started = time.time()
            err = _check(chan.toolset.finalize or {}, kwargs)
            job.calls.append({"name": "emit_result",
                              "status": "rejected" if err else "ok",
                              "ms": int((time.time() - started) * 1000)})
            if err:
                return FunctionResult(status="rejected",
                                      parts=[Part.t(err)], reason=err)
            job.data = dict(kwargs)
            return FunctionResult(status="ok",
                                  parts=[Part.t("已收到你交的结果。")])
        return run

    async def _step(self, chan: _Chan, fn: str, kwargs: dict, run):
        """一次工具调用：记步、记账、记深度。**不设限就不拦。**

        ``max_steps`` 用尽时回一个 ``rejected`` 的 FunctionResult —— 模型看到
        的是一句「直接给结论」，而不是这一轮突然死掉；宿主这一侧则把终态记成
        ``limited``，并且**附上完整 calls**：花了钱没结果，至少要让人看见钱花在哪。
        """
        job = chan.job
        if job is None:                     # 不在某一轮里（理论上不会发生）
            return await run(**kwargs)
        limit = self._max_steps(chan.pid)
        if limit is not None and job.steps >= limit:
            job.limited = True
            job.calls.append({"name": fn, "status": "limited", "ms": 0})
            return FunctionResult(
                status="rejected",
                parts=[Part.t(f"这一轮的取数步数用尽（{limit} 步，"
                              f"plugin.json 的 `llm.max_steps`）。"
                              f"直接给结论，别再调工具。")],
                reason="step_exhausted")
        job.steps += 1
        started = time.time()
        _depth_enter(chan.pid)
        try:
            res = await run(**kwargs)
        finally:
            job.depth = max(job.depth, depth_of(chan.pid))
            _depth_leave(chan.pid)
        job.calls.append({"name": fn,
                          "status": str(getattr(res, "status", "") or ""),
                          "ms": int((time.time() - started) * 1000)})
        return res

    def _max_steps(self, pid: str) -> int | None:
        """这一轮最多走几步工具。**缺省 None = 不限**（内核不替你定数）。"""
        return _int_cfg(self.rt, pid, "max_steps")

    def _conv_keep(self, pid: str) -> dict | None:
        """历史裁剪口径。**缺省 None = 不裁。**

        不裁是有意的缺省（内核不替人定数），代价是请求会一轮轮变长 ——
        写 `conv_keep` 的程序自己负责。三个键都可选：
        `{"msgs": 20, "chars": 8000, "ttl_h": 6}`。
        """
        prog = self.rt.program(pid)
        cfg = (getattr(prog, "manifest", None) or {}).get("llm")
        cfg = cfg if isinstance(cfg, dict) else {}
        keep = cfg.get("conv_keep")
        return keep if isinstance(keep, dict) else None

    async def _one(self, job: Job, chan: _Chan) -> None:
        prompt = job.prompt or ""
        system = job.system
        caller = await self._caller(chan)
        cr = caller.connect_result
        note = ""
        text = prompt
        if system:
            if cr.has("instructions.turn"):
                kw_ins = system
            else:
                # 服务端不支持每轮指令：**别假装 system 生效**。折进正文，并且说清。
                kw_ins = None
                text = f"{system}\n\n---\n\n{prompt}"
                note = ("这个 aaas-service 没有协商 instructions.turn："
                        "system 已折进消息正文（它仍然生效，但不再是一段独立的指令）。")
        else:
            kw_ins = None

        # **历史每轮显式给**：有 conv 就给那份，没有就给空表。绝不能省略 ——
        # SDK 在 stateless 下会自动把上一轮追加进 self.history（caller.py:503-508），
        # 省略就等于把历史一轮轮攒起来：token 涨、结果漂，而且不报错。
        history = (job.conv.load(self._conv_keep(job.pid))
                   if job.conv is not None else [])
        kw: dict[str, Any] = {}
        if kw_ins is not None:
            kw["instructions"] = kw_ins
        if cr.stateless:
            kw["history"] = history

        started = time.time()
        try:
            turn = await caller.send(text, **kw)
        except Exception as exc:                    # 掉线自愈：重连一次，再试一次
            chan.error = f"发送失败：{type(exc).__name__}: {exc}"
            caller = await self._caller(chan, fresh=True)
            cr = caller.connect_result
            kw = {}
            if kw_ins is not None:
                kw["instructions"] = kw_ins
            if cr.stateless:
                kw["history"] = history     # 重连之后历史不变：它就是这一轮该带的那份
            turn = await caller.send(text, **kw)
        job.turn_id = turn.turn_id
        self._usage.add_round(job.pid)              # 受理即记一轮（请求已经出去了）

        if job.cancel_flag:
            try:
                await caller.cancel(turn.turn_id)
            except Exception:
                pass

        timeout, tsrc = self._timeout(job.pid)
        job.timeout_s, job.timeout_source = timeout, tsrc
        if timeout is None:
            # 你说不限 —— 内核就不再替你掐表。代价也如实说：这一格会被一直占着。
            # 「不设限」是权利，「占着格」是它的价格，两件事都要摆在同一句话里。
            note = ((note + " ") if note else "") + (
                "这一轮不限时（`llm.timeout_s: null`）：服务端若永不回话，它会一直"
                "占着这个程序的那一格，直到 `cancel`（或宿主退出）。")
        try:
            if timeout is None:
                final = await turn.end()
            else:
                final = await asyncio.wait_for(turn.end(), timeout)
        except asyncio.TimeoutError:
            try:
                await caller.cancel(turn.turn_id)
            except Exception:
                pass
            # 说清**这个数是谁定的**：夹取时代所有超时都长成「45 秒没有结果」，
            # 分不出是兜底还是自己写的 —— 于是人只会去猜。
            self._finish(job, "timeout",
                         reason=(f"{_fmt_secs(timeout)} 秒没有结果"
                                 f"（{_TIMEOUT_SRC.get(tsrc, '超时来源不明')}），"
                                 f"已请求取消（模型或服务端卡住了 —— 别立刻重试）"),
                         note=note)
            return

        usage = getattr(final, "usage", None)
        if usage is not None:
            job.tokens_in = usage.input_tokens
            job.tokens_out = usage.output_tokens
        job.elapsed_ms = int((time.time() - started) * 1000)

        state = getattr(final, "status", "") or ""
        if state == "completed":
            self._usage.add_tokens(job.pid, job.tokens_in, job.tokens_out)
            if job.conv is not None:
                # **整对写**：模型确实答了这一轮，历史才长一对。半句历史比没有更坏。
                if not job.conv.append(prompt, turn.text or ""):
                    note = ((note + " ") if note else "") + (
                        "（历史没写进盘：这一轮接没上会话，下一轮也接不上 —— "
                        "看 workspace/llm-conv/ 的权限与磁盘）")
            limit = self._max_steps(job.pid)
            if job.limited:
                self._finish(job, "limited", text=turn.text or "", note=note,
                             reason=(f"工具步数用尽（`llm.max_steps` = {limit}）："
                                     f"模型没能给出结论。这一轮花了 {len(job.calls)} "
                                     f"次调用 —— 看 `calls` 就知道花在哪一步。"))
            elif chan.toolset.finalize is not None and job.data is None:
                self._finish(job, "invalid", text=turn.text or "", note=note,
                             reason=("模型没有交出结构化结果（它只回了一段话）。"
                                     "schema 要的字段一个都没到 —— 换个措辞重来，"
                                     "或者把 schema 收窄到两三个字段。"))
            else:
                self._remember(job, turn.text or "")
                self._finish(job, "ok", text=turn.text or "", note=note)
        elif state == "cancelled":
            self._finish(job, "cancelled", text=turn.text or "",
                         reason="这一轮被取消了", note=note)
        else:
            # 原样透传：协议给什么就写什么 —— 不挑字段、不拼句子、不加前缀。
            # 以前这里拼成「模型返回失败：{reason}；{message}」，`detail` 与
            # `retryable` 当场丢掉；而「该不该重试」恰好只写在 `retryable` 里。
            self._finish(job, "error",
                         reason=_raw_error(getattr(final, "error", None)), note=note)

    def _remember(self, job: Job, text: str) -> None:
        """命中缓存的判据：同样的 pid + 工具面 + system + prompt。10 分钟算同一次。

        工具面必须进键：同一个问题在「空面」与「有工具」下答案可以完全不同。
        """
        sig = job.toolset.signature() if job.toolset is not None else ()
        key = _sha(f"{job.pid}|{sig}|{job.system or ''}|{job.prompt}")
        if len(self._cache) > 200:
            cut = time.time()
            for k in [k for k, v in self._cache.items() if v[0] <= cut]:
                self._cache.pop(k, None)
        self._cache[key] = (time.time() + CACHE_TTL, {
            "status": "ok", "job": "", "text": text, "reason": None, "note": "",
            "tokens": {"in": job.tokens_in, "out": job.tokens_out},
            "model": "aaas-service", "tag": job.tag,
            "elapsed_ms": 0, "reuse": True, "truncated": False,
            "data": job.data, "calls": list(job.calls),
            "steps": job.steps, "depth": job.depth})

    async def _do_cancel(self, pid: str, turn_id: str) -> None:
        # 一条 pid 现在可能有好几条会话（不同工具面）。cancel 只有那一条受理过
        # 这个 turn 的连接有 —— 挨个问一遍，它们本来就是同一个程序的连接。
        for chan in [c for c in self._sessions.values() if c.pid == pid]:
            if chan.caller is None:
                continue
            try:
                await chan.caller.cancel(turn_id)
            except Exception:
                pass


class Face:
    """``ctx.llm`` —— 一个程序的 LLM 服务门面。**只看得到自己这个 pid。**

    插件拿不到 url / token：那等于把配额、审计与归属一起交出去，而且一个死循环
    烧的是同一份 key。这条路只有宿主代理。
    """

    def __init__(self, runtime, pid: str) -> None:
        self._rt = runtime
        self._pid = pid

    def ask(self, prompt: str, system: str | None = None,
            tag: str = "") -> dict:
        """问一句，**立刻**返回。这是 ``turn(tools=[])`` 的退化壳。

        零漂移是构造的：空工具面 + 无 schema + 无历史 = 旧的 ``ask``，
        声明与请求逐字节相同（selftest 门 1 守这一条）。

        为什么不等：插件后端就是程序的执行体，它串行在一条线程上。在这里等
        20 秒，堵住的不是这一次调用，是**整个程序**（心跳、取消帧都收不到）。
        """
        return self._svc().ask(self._pid, prompt, system=system, tag=tag)

    def turn(self, prompt: str, *, tools=None, schema=None,
             system: str | None = None, tag: str = "", conv=None) -> dict:
        """开一个 turn：可以带工具面、结构化出口、会话历史。**立刻**返回。

        ``tools`` 缺省 ``None`` = 这个程序自己的**全部**能力（不设限是缺省）；
        ``[]`` = 明确不给；``["a"]`` = 点名。``schema`` 给了就在声明里追加
        ``emit_result``，模型交出 ``data`` 才算 ``ok``。
        ``conv`` 给了就带历史 —— 同一个名字跨轮接得上，落盘在
        ``workspace/llm-conv/<pid>/<name>.json``。

        结果用 ``wait`` 取：``data``（程序用）、``text``（人看）、
        ``calls``（钱花在哪几步）、``steps`` / ``depth``（读数）。
        """
        return self._svc().turn(self._pid, prompt, tools=tools, schema=schema,
                                system=system, tag=tag, conv=conv)

    def wait(self, job, timeout: float | None = DEFAULT_WAIT) -> dict:
        """等结果。终态：``ok`` / ``error`` / ``cancelled`` / ``timeout`` /
        ``rejected``；**等不及**返回 ``running``（它还在跑，再等一次就行）。

        不传 = 等 ``DEFAULT_WAIT``（20 秒）；给了数照办（**不再暗夹到 60 秒**）；
        ``None`` = 一直等到终态。
        """
        return self._svc().wait(self._pid, job, timeout)

    def cancel(self, job) -> dict:
        """请求取消（只表示受理 —— 终态看 ``wait``）。"""
        return self._svc().cancel(self._pid, job)

    def complete(self, prompt: str, system: str | None = None,
                 tag: str = "", timeout: float | None = DEFAULT_WAIT) -> dict:
        """``ask`` + ``wait`` 的便利壳，直接给终态（``timeout=None`` = 等到终态）。

        **只适合人点按钮触发的那条路**（一个 HTTP 线程等一会儿没关系）。
        在 agent 的工具调用或事件回调里请用 ``ask`` —— 那里等一秒都会堵住别人。
        """
        r = self.ask(prompt, system=system, tag=tag)
        if r.get("status") != "queued":
            return r
        return self.wait(r["job"], timeout)

    def usage(self) -> dict:
        """今日用量（按**自己这个程序**记）。tokens 读不到时是 ``None``，不是 0。"""
        return self._svc().usage(self._pid)

    def status(self) -> dict:
        """我能不能用 LLM：``{"declared":…, "conn": up|down|unknown, "error":…}``。"""
        return self._svc().status(self._pid)

    def _svc(self) -> Service:
        svc = getattr(self._rt, "llm", None)
        if svc is None:                              # 理论上不可达：Runtime 一定建了它
            raise RuntimeError("宿主没有装配 LLM 服务")
        return svc
