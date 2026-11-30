"""工具桥 —— ``link`` 与 ``llm`` 共用的一份「能力面 → 协议工具」翻译。

**为什么单独一个文件。** 同一条翻译有两处需要：程序的 ``Link``（模型点名的能力
由它转给内核），和宿主的 LLM 会话（一轮之内模型自己取数）。复制一份就是两套会
各自漂的实现 —— 而且它们漂开时**不会有任何报错**：一边改了参数，另一边还发着
旧 schema，模型照着旧签名调用，本地看起来一切正常。

**这里只有五件事，一件不多，零政策：**

    SerialExecutor   把同步执行体挪出事件循环，且保持串行
    signature        能力面指纹（含 description / parameters / timeout，不只 wire 名）
    declaration_of   一个能力 → ``FunctionDeclaration``
    tool_list        能力面 → ``[aaas.Tool]``
    make_handler     一个能力的执行体：**只做一次转发**，落进内核唯一入口
    Vision           工具结果 → 协议 parts（图过和 ``send`` 一样的两道闸）

**谁决定「给哪些能力」不在这里。** 那是调用方的事（``Link`` 用
``Runtime.capabilities_of``，LLM 会话用 ``Toolset``）。这一层只负责把**给定的一份面**
翻译成协议要的形状 —— 于是「给不给」是可以由程序自己配的，而「怎么给」全仓
只有一份。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import queue
import threading
from typing import Any, Callable, Iterable

from aaas import FunctionDeclaration, FunctionResult, Part, Tool

from . import media


class SerialExecutor:
    """一条 daemon 线程 + 一条队列：把**同步**执行体挪出事件循环，且保持串行。

    为什么必须挪出去：aaas 的 ``Tool.invoke`` 就在事件循环线程里直接调执行体
    （``aaas/function.py:270``）。一个跑 30 秒的 shell 冻住的不是一次调用，是
    **整条链路** —— 心跳发不出去（websockets ``ping_interval=20``）、取消帧
    收不到、连 aaas 自己的 ``wait_for(deadline*0.9)`` 也永远等不到超时点
    （超时得靠循环转起来才触发）。症状是「模型调了工具之后，那个程序彻底不说话」。

    为什么不用 ``asyncio.to_thread``：它用循环的默认执行器，那些线程是**非 daemon**
    的，解释器退出时会 join 它们 —— 一个卡住的 30 秒 shell 会把「关窗口」也拖住
    30 秒。今天执行体跑在 daemon 线程上，退出是立刻的，这个性质不能丢。

    为什么不是多线程池：插件从来是串行执行的（一次 dispatch 做完才轮到下一次），
    并发会改变它们的语义（读-改-写）。一个程序一条队列，顺序与今天逐字节一致。
    """

    def __init__(self, name: str) -> None:
        self._q: queue.Queue = queue.Queue()
        self._closed = False
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is None:                  # 收工信号
                return
            fut, fn = item
            if not fut.set_running_or_notify_cancel():
                continue                      # 还没开跑就被取消：那就别跑
            try:
                value = fn()
            except BaseException as exc:      # noqa: BLE001 - 异常必须落到 Future 上
                try:
                    fut.set_exception(exc)
                except Exception:             # 等待者已经走开
                    pass
            else:
                try:
                    fut.set_result(value)
                except Exception:             # 同上：等待者已经走开，结果无人要
                    pass

    def submit(self, fn):
        if self._closed:
            raise RuntimeError("执行器已关闭")
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._q.put((fut, fn))
        return fut

    def shutdown(self) -> None:
        self._closed = True
        self._q.put(None)


def signature(caps: dict) -> tuple:
    """一份能力面的指纹。变了才需要重声明。

    必须包含**声明相关的一切**：只看 wire 名字的话，改了 description、
    参数 schema 或 timeout（改函数签名就会变）时指纹不动 —— 模型会一直看到
    旧声明，而界面显示「已是最新」。

    这同时是**会话的键**（LLM 那一侧）：``declare`` 是连接级的全量声明，
    两条不同的面共用一条连接时，谁后声明谁赢，而错在模型那一侧、本地无日志。
    """
    rows = []
    for wire, cap in sorted(dict(caps).items()):
        rows.append((wire, cap.description or "",
                     json.dumps(cap.parameters, sort_keys=True,
                                ensure_ascii=False, default=str),
                     getattr(cap, "timeout_ms", None)))
    return tuple(rows)


def declaration_of(cap) -> FunctionDeclaration:
    """一个能力 → 协议里的一条声明。"""
    return FunctionDeclaration(
        name=cap.wire,
        description=cap.description,
        parameters=cap.parameters,
        timeout_ms=cap.timeout_ms,
        metadata={"plugin": cap.pid, "fn": cap.fn},
    )


def tool_list(caps: dict, handler: Callable[[str, str], Any]) -> list[Tool]:
    """能力面 → ``[aaas.Tool]``。``handler(pid, fn)`` 给出一个能力的执行体。"""
    out: list[Tool] = []
    for cap in dict(caps).values():
        out.append(Tool(declaration=declaration_of(cap),
                        fn=handler(cap.pid, cap.fn)))
    return out


def make_handler(rt, owner: str, pid: str, executor: SerialExecutor,
                 vision_of: Callable[[], "Vision"], *,
                 source: str = "agent") -> Callable[[str], Any]:
    """一个能力的执行体工厂：**只做一次转发**，落进内核的唯一入口。

    ``run`` 是协程，dispatch 仍然是同步的 —— 这一层是**边界**：
    同步执行体在这个循环线程里跑，就会把心跳、取消、deadline 一起冻住
    （见 :class:`SerialExecutor` 的说明）。所以这里只做两件事：
    把 dispatch 交给那条串行队列，再把结果翻回协议要的形状。

    ``owner`` 与 ``pid`` 分开是因为**这道手可能属于别人**（开发者模式借来的），
    但动手的是 ``pid`` —— 内核要能分清这两件事。``caller=owner`` 就是那次区分。
    """
    def factory(fn: str):
        async def run(**kwargs):
            loop = asyncio.get_running_loop()
            fut = executor.submit(
                lambda: rt.dispatch(pid, fn, kwargs, source=source, caller=owner))
            res = await asyncio.wrap_future(fut, loop=loop)
            return FunctionResult(status=res.status,
                                  parts=vision_of().parts(res.text, res.images),
                                  reason=res.reason)
        return run
    return factory


class Vision:
    """这条连接能不能收图、单张多大。从 ``connect_result`` 读，读不到给兜底。

    为什么不让 SDK 判：``Caller.send`` 确实会预检并抛 -32009，但那是一条**异常**，
    落在协程里 —— 用户看到的会是「这一轮失败了」，而真相是「这张图从来没发出去
    过」。两句话的区别是：后者能让人换个做法。
    """

    __slots__ = ("ok", "why", "max_bytes")

    def __init__(self, ok: bool, why: str = "",
                 max_bytes: int = media.DEFAULT_MAX_FILE_BYTES) -> None:
        self.ok = ok
        self.why = why
        self.max_bytes = max_bytes

    @classmethod
    def of(cls, caller) -> "Vision":
        """从一条 Caller（可能是 ``None``）读出这份能力。"""
        cr = getattr(caller, "connect_result", None)
        if cr is None:
            return cls(False, "还没连上 aaas-service，图没发出去")
        if not cr.has("part.file"):
            return cls(False, "这条连接不收图（aaas-service 没有协商 part.file）—— "
                              "图没有发出去。把图里的内容用文字说一遍，"
                              "或者换一个能看图的模型再试")
        try:
            n = int((getattr(cr, "limits", None) or {}).get("maxFileBytes") or 0)
        except (TypeError, ValueError):
            n = 0
        # ``0`` 是「不收图」的那种读数（见 aaas ``build_server``：未宣告 part.file
        # 时它把 maxFileBytes 报成 0）—— 这里退回兜底值，能不能发由 ok 判。
        return cls(True, "", n if n > 0 else media.DEFAULT_MAX_FILE_BYTES)

    def parts(self, text: str, images: Iterable) -> tuple:
        """工具结果 → 协议 parts。**图要过和 send() 一样的两道闸。**

        为什么不能直接 ``Part.image``：服务端对坏图回 ``-32602`` 是**轮级**
        失败 —— 一张截图能把整轮连同这句话一起弄死。所以先问「这条连接收不收图」，
        再问「这张图合不合规」（``media.prepare``）。

        被闸下来时把原因写进**文字**：工具结果没有「这一轮」可死，
        但 agent 必须知道图没到它眼前 —— 否则它会对着一张自己没看见的图下判断。
        """
        parts: list = [Part.t(text or "")]
        images = list(images or ())
        if not images:
            return tuple(parts)
        why = "" if self.ok else self.why
        pics: list[media.Image] = []
        if not why:
            pics, why = media.prepare(images, max_bytes=self.max_bytes)
        if why:
            parts[0] = Part.t(f"{text or ''}\n\n（图没能发给你：{why}）")
        else:
            parts.extend(Part.image(im.raw, im.mime, im.name) for im in pics)
        return tuple(parts)
