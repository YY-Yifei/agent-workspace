"""一条进来的消息长什么样、一个频道要实现哪几个方法。

**为什么是 dict 而不是 dataclass**：这条路的两端（频道 ↔ 总管 ↔ 会话 ↔ 票据）里，
只有这里是「外部世界给我们的一段事实」，它会被原样存进票据、写进日志、拼进会话标题。
dict 少一层转换，也少一处「字段名对不上」的机会 —— 这一层最不该有魔法。

一条消息的字段（**全部来源于平台，我们只做搬运**）：

    text        要交给小助理的那段文字（媒体位留占位符）
    kind        "user"（单聊） / "room"（群聊）
    peer_id     这个对话的稳定 id（单聊是用户 id，群聊是群 id）
    display     人看的名字（昵称 / 群名）—— **只用于标题，不参与任何判断**
    msg_id      平台的消息 id（去重靠它）
    reply_token 回这个对话要带的东西（钉钉 sessionWebhook / 微信 context_token）
    conversation_id 平台给的会话 id（钉钉卡片要拿它算投放空间；没有就是空串）
    user_id     发消息那个人在平台上的 id（钉钉卡片单聊投到他名下）
    raw         平台原始报文（排查用，原样不动）

``reply_token`` 的名字是刻意的：它**不是**「会话 id」，而是一张**一次性回信凭证** ——
钉钉的 sessionWebhook 会过期，微信的 context_token 只能回最近说过话的那个会话。
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Dict, Optional


def msg_text(msg: Dict[str, Any]) -> str:
    return str((msg or {}).get("text") or "").strip()


def is_room(msg: Dict[str, Any]) -> bool:
    return str((msg or {}).get("kind") or "") == "room"


class Channel:
    """一个频道：``run()`` 阻塞地把消息抽进来，``send_text()`` 把回答送出去。

    实现者只需要三件事：``run()`` / ``stop()`` / ``send_text()``；其余（回调、
    状态上报、日志）都在这里。

    Args:
        name: 频道名（``dingtalk`` / ``wechat``），也是配置键。
        options: 这个频道的配置（``config.get()`` 的原样结果，含明文 secret）。
        on_message: 收到一条消息时回调 —— **由总管注入**，频道不认识会话。
        on_state: 状态变化时回调 ``(phase_kind, error, detail)``：``online`` /
            ``backoff`` / ``denied`` / ``login``。频道只报事实，怎么记是总管的事。
        logger: 日志器。
    """

    type = ""

    def __init__(self, name: str, options: Dict[str, Any], *,
                 on_message: Optional[Callable[[Dict[str, Any]], None]] = None,
                 on_state: Optional[Callable[..., None]] = None,
                 logger: Optional[logging.Logger] = None) -> None:
        self.name = str(name)
        self.options = dict(options or {})
        self._on_message = on_message
        self._on_state = on_state
        self.log = logger or logging.getLogger(f"aw.channels.{self.name}")
        self._stop = threading.Event()

    # -- 生命周期 -------------------------------------------------------
    def run(self) -> None:
        """阻塞运行：收消息 → ``self.emit(msg)``，直到 ``stop()``。"""
        raise NotImplementedError

    def stop(self) -> None:
        """请求退出（尽量几秒内生效；重复调用必须安全）。"""
        self._stop.set()

    def send_text(self, msg: Dict[str, Any], text: str) -> tuple[bool, Dict[str, Any]]:
        """把一段纯文本回复发回 ``msg`` 的来源会话 → ``(送到没送到, 细节)``。

        **必须能说「没送到」**：``False`` 会让总管把终态记成「答复没发出去」，
        而不是汇报一个对方根本没收到的 ✅。
        """
        raise NotImplementedError

    def send_progress(self, msg: Dict[str, Any],
                      text: str = "") -> tuple[bool, Dict[str, Any]]:
        """回话之前先给一声「处理中」 → ``(做了没做, 细节)``。

        **默认什么也不做**：这条频道没有「中间态」这条路（微信的 iLink 一次只能回
        一段文字，钉钉的文字模式同理）。``False`` 不是错误 —— 上层据此当成
        「不支持」，照常等最终回答。只有真能投占位的地方（钉钉 card 模式）才做。
        """
        return False, {"skipped": "这条频道没有「处理中」这条路"}

    def send_status(self, msg: Dict[str, Any],
                    error: bool = False) -> tuple[bool, Dict[str, Any]]:
        """在「状态位」（AI 卡片）上收尾，**不另发一条消息**。

        **默认什么也不做**：文字模式的频道没有状态位 —— 一条文字出去就是一句话，
        没有「这是在更新一个状态」这条路。``False`` 不是错误，上层据此退回文字：
        在那里，人除了那条消息**没有任何别的途径**知道发生了什么。
        """
        return False, {"skipped": "这条频道没有「状态位」"}

    def send_media(self, msg: Dict[str, Any], item: Dict[str, Any]) -> tuple[bool, Dict[str, Any]]:
        """把一个附件发回 ``msg`` 的来源会话 → ``(送到没送到, 细节)``。

        ``item`` 是 ``{"name": 给人看的名, "data": 字节}`` —— 这里**只给字节**，
        不交给它路径：频道不认识工作区的目录结构，也不该为了发一个文件去读盘。

        默认实现是「这条频道不发附件」而不是抛异常：钉钉的 Stream 回话只有
        ``sessionWebhook`` 那一条 HTTP，它只收文字 —— 那是一个**事实**，
        该被如实说出来，而不是让调用方去猜为什么要 try/except。
        """
        return False, {"error": "这条频道只能发文字，附件没发出去"}

    # -- 工具 -----------------------------------------------------------
    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def option(self, key: str, default: str = "") -> str:
        value = self.options.get(key)
        return default if value is None else str(value)

    def option_bool(self, key: str, default: bool = False) -> bool:
        value = self.options.get(key)
        return default if value is None else bool(value)

    def emit(self, msg: Dict[str, Any]) -> None:
        """把一条消息交给总管。**这里是唯一的出口**。"""
        if self._on_message is None or not msg:
            return
        try:
            self._on_message(msg)
        except Exception as exc:                  # noqa: BLE001 - 一条坏消息不该停掉频道
            self.log.warning("交给总管时出错：%s", exc)

    def state(self, kind: str, error: str = "", detail: Any = None) -> None:
        """报一次状态（事实，不是判断）。"""
        if self._on_state is None:
            return
        try:
            self._on_state(kind, error, detail)
        except Exception:                          # noqa: BLE001
            pass

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name!r}>"
