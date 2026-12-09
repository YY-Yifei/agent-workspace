"""把事件流里的一帧，翻译成一句**人能读的进展** —— 纯函数，不碰 IO。

为什么单独一个文件：这句话有两个消费方（A2A 的 task 状态位；将来别的「有状态位」
的频道），而它本身是**可断言的** —— 给一个事件 dict，给一句人话或空串。写进
``channels/__init__.py`` 里，它就得连着票据、线程、锁一起读；那样谁都不敢改它，
而它恰恰是那种「改一个词就有人看不懂」的东西。

**只翻译「一眼看得出在干什么」的那几种事件。** 每一条都会盖掉状态位上的上一句，
所以写细了（每一次 LLM 请求、每一次工具返回）等于刷屏：状态位只有一格，它该回答
「现在它在做什么」，不是「它做过什么」。

判据是**事件本身**（谁发的、带什么字段），不是频道：这里不认识 A2A，也不认识钉钉。
"""
from __future__ import annotations

from typing import Any, Dict

#: 一句话的上限。状态位上的一行字，超过这个长度就开始挤掉别的信息
#: （对面客户端排版宽度也不归我们管，别指望它能折行折得好看）。
MAX_CHARS = 120


def _clip(text: str) -> str:
    one = " ".join(str(text or "").split())
    return one if len(one) <= MAX_CHARS else one[:MAX_CHARS - 1] + "…"


def _data(ev: Dict[str, Any]) -> Dict[str, Any]:
    got = ev.get("data")
    return got if isinstance(got, dict) else {}


def _fn(ev: Dict[str, Any]) -> str:
    return str(ev.get("fn") or "").strip()


def line(ev: Dict[str, Any]) -> str:
    """这一帧该说的一句话；不值得说的返回空串（**空串是正常返回值，不是错误**）。

    覆盖的六种（其余一律空串 —— 多认一种就多一处会漂的措辞）：

        turn.started   开始处理
        turn.handoff   接着做（第 N 段）
        llm.queued     在等模型
        call.ok        刚跑完 <工具>
        call.error     <工具> 出错：<原因>
        call.rejected  <工具> 没跑成：<原因>
    """
    if not isinstance(ev, dict):
        return ""
    kind = str(ev.get("type") or "")
    data = _data(ev)
    if kind == "turn.started":
        return "开始处理"
    if kind == "turn.handoff":
        rounds = data.get("round")
        try:
            n = int(rounds)
        except (TypeError, ValueError):
            n = 0
        return f"接着做（第 {n} 段）" if n > 0 else "接着做"
    if kind == "llm.queued":
        return "在等模型"
    if kind == "call.ok":
        name = _fn(ev)
        return _clip(f"刚跑完 {name}" if name else "刚跑完一个工具")
    if kind in ("call.error", "call.rejected"):
        name = _fn(ev) or "一个工具"
        why = str(data.get("reason") or "").strip()
        verb = "出错" if kind == "call.error" else "没跑成"
        return _clip(f"{name} {verb}：{why}" if why else f"{name} {verb}")
    return ""


def __main__(argv=None) -> int:
    """命令行入口：给一行 JSON 事件，回它该说的那句话（方便手验）。"""
    import json
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        print("用法：python activity.py '<事件 JSON>'")
        return 0
    try:
        got = json.loads(args[0])
    except ValueError as exc:
        print(f"[错误] 这不是 JSON：{exc}")
        return 2
    print(line(got))
    return 0


if __name__ == "__main__":
    raise SystemExit(__main__())
