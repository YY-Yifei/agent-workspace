"""IM 里的命令：``/new`` 换一个会话。**纯函数**，所以判据可以被门直接钉住。

**为什么命令在频道层拦下、不交给小助理**（三条，缺一条都不成立）：

    1. ``/new`` 是「换个话题」，而新话题的上下文必须**干净**。若先把它送进模型，
       这一句就成了新会话历史里的第一句话 —— 换话题的人打开页面看到「/new」，
       而小助理可能还在回答「/new」到底是什么意思。
    2. 命令要**确定性**。交给模型等于让它决定要不要换会话：同一句话两次结果不同，
       而人会以为是自己打错了。
    3. 一句句法标记不值得开一轮：费时间、费 token，还会把「上一轮还没结束」
       这条状态压到人身上。

**只拦认识的命令**：``/foo`` 一律当作普通消息交给小助理。理由与「不吞话」同源 ——
人可能在问一个以 ``/`` 开头的路径（``/usr/local/lib 里那个是什么``），也可能只是打错。
**静默吞掉一句话**是最糟的处理：人不知道是自己写错了，还是机器人死了。
不认识的命令有 ``/help`` 兜着，人会自己纠回来。

群聊里 ``/new`` 换的是**这个群**的会话（一对话一会话的必然结果）。这一版不做
「只允许某人换话题」—— 用户拍板「谁都能发」，白名单字段就不存在（少一个字段，
就少一处「名单为空到底全放还是全拦」的歧义）。
"""

from __future__ import annotations

from typing import Optional

# 认识的命令：**这张表是唯一的**（多一处就有一处会漂）。
NEW = "new"
HELP = "help"
KNOWN = (NEW, HELP)

_FULLWIDTH_SLASH = "／"        # 中文输入法下很容易打出来，认它


def parse(text: str) -> Optional[dict]:
    """一行字 → 一条命令；**不是认识的命令就返回 ``None``**（交回给小助理）。

    认的形状：``/new``、``/new 项目A``、``/NEW``、``／new``、``/new@某个机器人``。
    参数（``/new`` 后面那截）当作新会话的标题线索，不是正文。

    Returns:
        ``{"name": "new"|"help", "arg": str, "raw": str}`` 或 ``None``。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith(_FULLWIDTH_SLASH):
        raw = "/" + raw[len(_FULLWIDTH_SLASH):]
    if not raw.startswith("/"):
        return None
    body = raw[1:].strip()
    if not body:
        return None
    head, _, rest = body.partition(" ")
    # 群聊里钉钉可能把「@机器人」留在命令后面（我们自己也 strip 过一次，
    # 但两种平台都认 —— 少一次「/new@小助理 没反应」的困惑）。
    head = head.split("@")[0].strip().lower()
    if head not in KNOWN:
        return None
    # 全角空格也要当分隔符：人打完 /new 顺手敲了个全角空格
    arg = rest.replace("\u3000", " ").strip()
    return {"name": head, "arg": arg, "raw": raw}


def help_text() -> str:
    """``/help`` 回的那一段。**说人话**，并说清「别的话直接说」。"""
    return ("这里认两个命令：\n"
            "/new    换一个新会话（旧会话留在工作台上，随时能切回去）\n"
            "/help   就是这一句\n"
            "别的话直接说就行，不用加斜杠。")


def new_title(base: str, arg: str) -> str:
    """新会话的标题：``钉钉 · 张三``，带参数时 ``钉钉 · 张三 · 项目A``。

    **标题只用来让人在会话列表里认出来**，不参与任何判断（同 ``router.title_for``）。
    参数截到 24 字：标题是给人看的，不该被人塞进来的一整段话撑满列表。
    """
    name = str(base or "").strip() or "新会话"
    extra = str(arg or "").strip()
    if not extra:
        return name
    if len(extra) > 24:
        extra = extra[:24].rstrip() + "…"
    return f"{name} · {extra}"
