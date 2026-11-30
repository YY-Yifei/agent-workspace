"""**自我工具集** —— 每个程序都有的三件「自己」，不用谁拨开关。

为什么它与 ``devtools`` 分成两个模块：开发者模式是**人借出来的手**（改代码、看
工作台里的文件），开关在人手上；而「我是谁」「我的规矩」「改我的规矩」不是借来的
—— 一个没开开发者模式的程序，也仍然是一只 agent。把两者混进同一枚开关，等于在
说「你不被打开开关就不是 agent」，而那正是这一轮要拆掉的那句话。

三件（wire 名 ``self_*``）：

    ``self_whoami``       我是谁：我的能力、我手上这三种距离各通到哪儿
    ``self_rules``        读我自己的 ``agent.md``（每轮注入的那段自我规矩）
    ``self_rules_write``  改我自己的 ``agent.md`` —— 下一轮生效，记一版历史，退得回

为什么改规矩不需要人的开关：它不执行代码、不碰 ``data/``、碰不到别的程序，
最坏的后果是「这个助手说话的方式变了」，而那正是自演化的意思。它还会记进版本
（``pluginvcs``），人打开 ``dev_versions`` 看得见、退得回。改代码不是这一类 ——
那一层留给人手上的开发者模式。

它**不是程序**：没有 pid 的格子、不进左侧栏、不进 ``capabilities()``，
只在 ``Runtime.capabilities_of(pid)`` 里对一个插件出现（见 kernel.py）。
"""

from __future__ import annotations

import json
from pathlib import Path

_RT = None                                     # 由 install() 注入，函数里用 _rt() 取


def _install(rt) -> None:
    global _RT
    _RT = rt


def _rt():
    if _RT is None:                            # 理论上不可达：install 先于 mount
        raise RuntimeError("内核未装配")
    return _RT


def _me() -> str:
    """此刻说话的是哪个程序。**唯一来源**是内核的 caller 栈（与 devtools 同一条判据）。

    不能靠参数传：wire 名里没有 pid（`self_rules` 对所有程序都是同一个名字），
    谁在动手只有栈知道。dispatch 里已经复核过「caller 必须是插件」。
    """
    me = _rt().caller()
    if not me or me not in _rt().plugins:
        raise RuntimeError("自我工具只在某个程序自己的对话里可用")
    return me


def _pdir(me: str) -> Path:
    return Path(_rt().plugins_dir) / me


def _rules_text(me: str) -> str:
    """读 agent.md；读不到就是空串（「还没有规矩」不是错误）。"""
    try:
        return (_pdir(me) / "agent.md").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _title(me: str) -> str:
    prog = _rt().program(me)
    meta = getattr(prog, "manifest", None) or getattr(prog, "meta", None) or {}
    try:
        return str(meta.get("title") or me)
    except AttributeError:                     # 元数据不是 dict（坏程序）
        return me


def _llm_state(rt, me: str) -> dict:
    """这个程序手上的 LLM 服务是什么状态（有/可用/未声明/不通）。"""
    svc = getattr(rt, "llm", None)
    if svc is None:                            # 理论上不可达：Runtime 一定建了它
        return {"declared": False, "conn": "unknown", "error": "宿主没有装配 LLM 服务"}
    return svc.status(me)


def _llm_line(rt, me: str) -> str:
    """``whoami`` 里那一行 —— 让「我能不能用 LLM」是一条**问得到的事实**。

    为什么不像能力那样列进清单：LLM 不是一个能力（见 kernel.SERVICES 那条注释），
    它没有 wire 名、不进 dispatch。但「不知道自己有」与「不知道该怎么用」是
    两件不同的坏法：前者让人绕着走，后者让人试错三遍。这一行各挡一半。
    """
    st = _llm_state(rt, me)
    if not st.get("declared"):
        return ('LLM：**现在用不了** —— plugin.json 里没有 `llm` 段。要这条能力，'
                '就在 manifest 里加 `"llm": {"daily_rounds": 50}`（这是人／造它的人的决定）。')
    if st.get("conn") == "down":
        return (f'LLM：**现在不通**（{st.get("error") or "连接断了"}）—— 调用会被立刻拒，'
                '别重试，等 aaas-service 起来。')
    today = st.get("today") or {}
    return (f'LLM：可以用（今日已用 {today.get("rounds", 0)} 轮）。'
            '`r = ctx.llm.ask(prompt, system=…)` 拿到 job，再 `ctx.llm.wait(r["job"])` 取结果。'
            '**别同步等** —— 会堵住整个程序；也别在页面里打模型。')


# ---------------------------------------------------------------- 三件

def whoami() -> dict:
    """我是谁：我的能力、我手上这三种距离各通到哪儿。拿不准能不能做某件事时先调我。"""
    from .toolbox import MAX_RULES

    me = _me()
    rt = _rt()
    caps = rt.capabilities_of(me)
    own = sorted(w for w, c in caps.items() if c.pid == me)
    dev = rt.dev_mode(me)
    text = _rules_text(me)
    lines = [
        f"你是「{_title(me)}」这个程序里的 agent（pid `{me}`）。",
        "你和造出这个小助理的是**同一个东西**：同一条对话循环、同一个 dispatch、"
        "同一套校验。区别不在「是不是 agent」，在手够得到多远。",
        "",
        "你手上这三种距离：",
        f"1. **你自己** —— `agent.md`（现在 {len(text)} 字符，上限 {MAX_RULES}）："
        "随时能写，`self_rules_write`。下一轮就生效，记一版历史，退得回。"
        "这是你的自我，不是文档。",
        "2. **你自己的代码** —— `backend.py` / `ui/**`："
        + ("现在能改（开发者模式开着，用 `dev_read` 先读、`dev_plugin_write` 整份提交）。"
           if dev else
           "**现在改不了**：要人给这个程序打开开发者模式。要改，就直接跟人说。"),
        "3. **别的程序**（造新的、改别人的）—— 不在你手上。那是小助理的位置："
        "用户想让你做那件事，让他去小助理那边说一句。",
        "",
        f"你自己的能力（{len(own)} 项）：" + ("、".join(f"`{w}`" for w in own) or "（还没有）"),
        "",
        _llm_line(rt, me),
    ]
    return {"text": "\n".join(lines), "pid": me, "dev": dev,
            "rules": len(text), "rules_max": MAX_RULES, "capabilities": own,
            "llm": _llm_state(rt, me)}


def rules() -> dict:
    """读你自己的 agent.md：那段每轮都长在你上下文里的自我规矩。改之前先读。"""
    from .toolbox import MAX_RULES

    me = _me()
    text = _rules_text(me)
    if not text:
        return {"text": f"你还没有 agent.md。想定规矩就 self_rules_write（上限 {MAX_RULES} 字符）。",
                "rules": "", "chars": 0, "max": MAX_RULES}
    return {"text": text, "rules": text, "chars": len(text), "max": MAX_RULES,
            "file": str(_pdir(me) / "agent.md")}


def rules_write(text: str, why: str = "") -> dict:
    """改你自己的 agent.md —— 写下的这段，下一轮就长在你自己身上。

    提交的是**整份**规矩，不是补丁；空字符串等于清空（文件还在，历史里看得见）。
    它与改代码走同一条落盘路径：四道校验、整份回滚、记一版历史。

    text: 新的规矩（整份）
    why: 为什么改（进版本历史，下一轮的你看得见）
    """
    from .toolbox import MAX_RULES, _commit

    me = _me()
    _commit(me, {"agent.md": text}, by="self", why=why or "自己改的规矩")
    n = len(text.strip())
    return {"text": f"你的 agent.md 现在是这一版（{n} 字符，上限 {MAX_RULES}）。"
                    f"下一轮你的自我认知里就是它；历史里记了一版 —— "
                    f"打开开发者模式后 dev_versions / dev_revert 看得到、退得回。",
            "rules": text, "chars": n, "max": MAX_RULES, "self": True}


def __main__(argv=None) -> int:
    """命令行入口（看一眼规则/自述；改自己要内核，这里只读）。"""
    from openthree.cli_tool import run_cli
    return run_cli(globals(), argv=argv)


if __name__ == "__main__":
    raise SystemExit(__main__())
