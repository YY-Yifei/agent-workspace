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
    ctx.llm.wait(r["job"], timeout=20)       # 想等的人自己等，且有硬上限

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

from .settings import DEFAULT_URL

# 单次输入上限：超了截断，并在回执里说清（绝不静默）。
MAX_PROMPT = 12_000
# 协议上限：``instructions`` >= 4096 字符时服务端在 2ms 内判 PARAMS_INVALID。
# 与 ``link.MAX_INSTRUCTIONS`` 是同一条事实（selftest 断言两者相等，防漂）。
MAX_INSTRUCTIONS = 4_000

DEFAULT_WAIT = 20.0
MAX_WAIT = 60.0
DEFAULT_JOB_TIMEOUT = 45.0
MAX_JOB_TIMEOUT = 120.0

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

_TERMINAL = ("ok", "error", "rejected", "cancelled", "timeout")


def _make_caller(url: str, token) -> Any:
    """建一条 Caller。重连会反复经过这里，所以只此一处 new。"""
    cls = CALLER_CLASS or aaas.Caller
    return cls(url, token=token)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class _Rejected(Exception):
    """**改一下就能成功**的那一类失败（没声明 / 额度用尽 / 没连上）。

    与 ``error`` 分开不是措辞问题：``rejected`` 的 ``text`` 要写出路，
    调用方（一个 agent）会照着改；``error`` 要人介入，它照着重试只会更糟。
    """


class _Chan:
    """一个程序的那条 LLM 连接（懒建、复用、可重连）。

    串行锁是**这个程序**的：同 pid 的两次 ask 排队，不同 pid 互不相干。
    """

    __slots__ = ("pid", "caller", "lock", "inflight", "last", "error", "rev")

    def __init__(self, pid: str) -> None:
        self.pid = pid
        self.caller: Any = None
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
        """投一个 job，**立刻**返回。返回 ``{"status":"queued","job":<id>}``。

        被拒时返回 ``{"status":"rejected","text":<出路>}`` —— 原因要能照着改，
        所以每一句都指名缺什么、在哪补。
        """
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

        chan = self._chan(pid)
        with self._lock:
            if chan.inflight >= 1 + QUEUE_PER_PID:
                return self._no(f"这个程序已经有 1 轮在跑、{QUEUE_PER_PID} 轮在等 —— "
                                f"先在等的那几轮里挑一个，别一次投一堆。")
            truncated = len(prompt) > MAX_PROMPT
            if truncated:
                prompt = prompt[:MAX_PROMPT]
            system = (system or "")[:MAX_INSTRUCTIONS] or None
            key = _sha(f"{pid}|{system or ''}|{prompt}")
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                self.rt.publish("llm.done", pid=pid, source="system",
                                data={"reuse": True, "job": "", "tag": tag})
                out = dict(hit[1])
                out.update({"reuse": True, "note": "命中缓存（同样的问法 10 分钟内问过）"})
                return out
            job = Job(id="llm-" + uuid.uuid4().hex[:12], pid=pid, tag=str(tag or ""),
                      prompt_chars=len(prompt), prompt_sha=_sha(prompt),
                      created=time.time())
            job.truncated = truncated
            self._jobs[job.id] = job
            chan.inflight += 1
            self._gc()
        # 系统提示词与正文分开存：正文**不进日志**（隐私默认关），只在 job 里
        setattr(job, "_prompt", prompt)
        setattr(job, "_system", system)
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

    def wait(self, pid: str, jid, timeout: float = DEFAULT_WAIT) -> dict:
        """等一个 job 的终态。**等不及不算失败**：返回 ``status="running"``。

        与 ``status="timeout"`` 分开：那一个是**模型**超时（这一轮已经没了），
        这一个只是**你**没耐心（它还在跑，再 wait 一次就能拿到）。
        """
        job = self._job(pid, jid)
        if job is None:
            return {"status": "rejected", "job": "", "text":
                    "没有这个 job（宿主重启过？job 只在内存里活 10 分钟）"}
        try:
            secs = float(timeout)
        except (TypeError, ValueError):
            secs = DEFAULT_WAIT
        secs = max(0.0, min(secs, MAX_WAIT))
        if not job.ev.wait(secs):
            return {"status": "running", "job": job.id, "tag": job.tag,
                    "text": f"{secs:.0f} 秒还没出结果 —— 还在跑，稍后再 wait 一次"}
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
            chans = list(self._chans.values())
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

    def _chan(self, pid: str) -> _Chan:
        with self._lock:
            ch = self._chans.get(pid)
            if ch is None:
                ch = self._chans[pid] = _Chan(pid)
            return ch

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

    def _timeout(self, pid: str) -> float:
        prog = self.rt.program(pid)
        cfg = (getattr(prog, "manifest", None) or {}).get("llm")
        cfg = cfg if isinstance(cfg, dict) else {}
        try:
            secs = float(cfg.get("timeout_s", DEFAULT_JOB_TIMEOUT))
        except (TypeError, ValueError):
            secs = DEFAULT_JOB_TIMEOUT
        return max(5.0, min(secs, MAX_JOB_TIMEOUT))

    def _finish(self, job: Job, status: str, *, text: str = "",
                reason: str | None = None, note: str = "") -> None:
        """落终态 + 唤醒等待者 + 喊一声。**只在这里 set event**（唯一出口）。"""
        job.status = status
        job.text = text or ""
        if reason:
            job.reason = reason
        if note:
            job.note = note
        job.elapsed_ms = int((time.time() - job.created) * 1000)
        job.ev.set()
        kind = {"ok": "llm.done", "rejected": "llm.rejected",
                "cancelled": "llm.cancelled"}.get(status, "llm.error")
        self.rt.publish(kind, pid=job.pid, source="system",
                        data={"job": job.id, "tag": job.tag, "status": status,
                              "reason": job.reason, "elapsed_ms": job.elapsed_ms,
                              "tokens_in": job.tokens_in,
                              "tokens_out": job.tokens_out})

    async def _run(self, job: Job) -> None:
        chan = self._chan(job.pid)
        async with chan.lock:                       # 同 pid 串行：一个程序一次只问一句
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
        try:
            rev, _ = await caller.declare(aaas.AgentDefinition(
                revision=f"{self.cfg.get('revision', 'workspace-v1')}-{chan.pid}-llm",
                instructions=_SELF,
                functions=(),                      # 空工具面：结构上不可能递归
            ))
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
        return caller

    async def _one(self, job: Job, chan: _Chan) -> None:
        prompt = getattr(job, "_prompt", "") or ""
        system = getattr(job, "_system", None)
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

        kw: dict[str, Any] = {}
        if kw_ins is not None:
            kw["instructions"] = kw_ins
        if cr.stateless:
            # **显式空历史，每轮都要**：SDK 在 stateless 下会自动把上一轮追加进
            # self.history（caller.py:503-508），省略就等于把历史一轮轮攒起来。
            kw["history"] = []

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
                kw["history"] = []
            turn = await caller.send(text, **kw)
        job.turn_id = turn.turn_id
        self._usage.add_round(job.pid)              # 受理即记一轮（请求已经出去了）

        if job.cancel_flag:
            try:
                await caller.cancel(turn.turn_id)
            except Exception:
                pass

        timeout = self._timeout(job.pid)
        try:
            final = await asyncio.wait_for(turn.end(), timeout)
        except asyncio.TimeoutError:
            try:
                await caller.cancel(turn.turn_id)
            except Exception:
                pass
            self._finish(job, "timeout",
                         reason=f"{timeout:.0f} 秒没有结果，已请求取消"
                                f"（模型或服务端卡住了 —— 别立刻重试）")
            return

        usage = getattr(final, "usage", None)
        if usage is not None:
            job.tokens_in = usage.input_tokens
            job.tokens_out = usage.output_tokens
        job.elapsed_ms = int((time.time() - started) * 1000)

        state = getattr(final, "status", "") or ""
        if state == "completed":
            self._usage.add_tokens(job.pid, job.tokens_in, job.tokens_out)
            self._remember(job, turn.text or "")
            self._finish(job, "ok", text=turn.text or "", note=note)
        elif state == "cancelled":
            self._finish(job, "cancelled", text=turn.text or "",
                         reason="这一轮被取消了", note=note)
        else:
            err = getattr(final, "error", None)
            why = "；".join(x for x in (
                getattr(err, "reason", None), getattr(err, "message", None)) if x)
            self._finish(job, "error",
                         reason=(f"模型返回失败：{why}" if why else "模型返回失败（没给原因）"),
                         note=note)

    def _remember(self, job: Job, text: str) -> None:
        """命中缓存的判据：同样的 pid+system+prompt。10 分钟内算同一次。"""
        key = _sha(f"{job.pid}|{getattr(job, '_system', None) or ''}|"
                   f"{getattr(job, '_prompt', '')}")
        if len(self._cache) > 200:
            cut = time.time()
            for k in [k for k, v in self._cache.items() if v[0] <= cut]:
                self._cache.pop(k, None)
        self._cache[key] = (time.time() + CACHE_TTL, {
            "status": "ok", "job": "", "text": text, "reason": None, "note": "",
            "tokens": {"in": job.tokens_in, "out": job.tokens_out},
            "model": "aaas-service", "tag": job.tag,
            "elapsed_ms": 0, "reuse": True, "truncated": False})

    async def _do_cancel(self, pid: str, turn_id: str) -> None:
        chan = self._chans.get(pid)
        if chan is None or chan.caller is None:
            return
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
        """问一句，**立刻**返回 ``{"status":"queued","job":<id>}``（不等模型）。

        为什么不等：插件后端就是程序的执行体，它串行在一条线程上。在这里等
        20 秒，堵住的不是这一次调用，是**整个程序**（心跳、取消帧都收不到）。

        下一步：``ctx.llm.wait(那个 job)``。也可以用 ``ctx.llm.complete``。
        """
        return self._svc().ask(self._pid, prompt, system=system, tag=tag)

    def wait(self, job, timeout: float = DEFAULT_WAIT) -> dict:
        """等结果。终态：``ok`` / ``error`` / ``cancelled`` / ``timeout`` /
        ``rejected``；**等不及**返回 ``running``（它还在跑，再等一次就行）。
        """
        return self._svc().wait(self._pid, job, timeout)

    def cancel(self, job) -> dict:
        """请求取消（只表示受理 —— 终态看 ``wait``）。"""
        return self._svc().cancel(self._pid, job)

    def complete(self, prompt: str, system: str | None = None,
                 tag: str = "", timeout: float = DEFAULT_WAIT) -> dict:
        """``ask`` + ``wait`` 的便利壳，直接给终态。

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
