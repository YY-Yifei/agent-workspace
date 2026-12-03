"""一个频道的**状态机** —— 也是「绑好没绑好」的唯一判据。

为什么单独一个纯函数模块：「连上了吗」这个问题有三种很不一样的答案
（还没配 / 配了没连上 / 连上了），而它们在全仓被四处在用（设置页、日志、健康检查）。
如果四处各写一遍判断，屏幕上就会出现「页面上写着已连接、日志里在退避」这种
两个真源的经典病。所以判断只写一遍，任何人问都走这里。

    未配置 unconfigured  字段没填齐 —— 不是错，是还没填
    已停用 disabled      填了，人关掉了（重启后自己起来）
    连接中 connecting    正在建立/正在等第一条证据
    已连接 online        **有证据**：最近一次往返成功，且在保鲜期内
    退避重连 backoff     上一次失败，等一会儿再试（带重试次数与下次时间）
    凭据失效 denied      平台明确拒绝（401/40001）—— 再试也没用，要人改
    已停止 stopped       进程退出 / 人显式停掉

**「已连接」必须有证据**：``online`` 只在「有过一次成功往返，且距现在 < ``STALE``」
时成立。这不是保守，是老版本才立的那条口径 —— 没有证据的状态就是错的。
"""

from __future__ import annotations

import time

# 一条频道多久没收到平台的东西就不再算「已连接」。
# 钉钉/企微的推送本来就可能安静很久（半天没人说话），所以这里不叫「心跳超时」，
# 而是「我上一次证明自己活着是什么时候」—— 由主动探测（``health``）去刷新它。
STALE = 300.0

# 档位。**顺序有意义**：界的左边是「没在工作」，右边是「在工作」。
UNCONFIGURED = "unconfigured"
DISABLED = "disabled"
STOPPED = "stopped"
CONNECTING = "connecting"
ONLINE = "online"
BACKOFF = "backoff"
DENIED = "denied"

LABELS = {
    UNCONFIGURED: "未配置",
    DISABLED: "已停用",
    STOPPED: "已停止",
    CONNECTING: "连接中",
    ONLINE: "已连接",
    BACKOFF: "重连中",
    DENIED: "凭据失效",
}

# 这些档位是「内核在等」而不是「出了事」—— 界面上不该标红。
QUIET = (UNCONFIGURED, DISABLED, STOPPED)

# 退避：1, 2, 4, 8, 16, 30, 30…（秒）。第一档不给 0：立刻重试会把对方打成限流。
BACKOFF_STEPS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)


def label(phase: str) -> str:
    """档位 → 给人看的词。"""
    return LABELS.get(phase, phase or "未知")


def backoff_for(retries: int) -> float:
    """第 n 次失败后等多久（秒）。超过序列长度就停在最后一档。"""
    if retries <= 0:
        return 0.0
    idx = min(int(retries) - 1, len(BACKOFF_STEPS) - 1)
    return BACKOFF_STEPS[idx]


class State:
    """一个频道的运行时状态。**只有这里能改它**，别处一律读。"""

    __slots__ = ("name", "phase", "since", "last_ok", "retries", "error", "detail")

    def __init__(self, name: str, phase: str = UNCONFIGURED) -> None:
        self.name = name
        self.phase = phase
        self.since = time.time()
        self.last_ok = 0.0
        self.retries = 0
        self.error = ""          # 人话（一句），原样上屏
        self.detail = None       # 平台给的结构（原样，不加工 —— 老口径）

    # -- 迁移 ---------------------------------------------------------
    def _to(self, phase: str, error: str = "", detail=None) -> bool:
        """换档。返回**是否真的变了** —— 没变就不该广播。"""
        changed = phase != self.phase
        self.phase = phase
        if changed:
            self.since = time.time()
        self.error = error or ""
        self.detail = detail if error else None
        return changed

    def configure(self, ready: bool, enabled: bool) -> bool:
        """配置变了（人或文件）：据此落到三档之一。

        **不碰 online**：正在连着的频道不该因为人改了「谁都能发」就被踢下线。
        """
        if not enabled:
            return self._to(DISABLED)
        if not ready:
            return self._to(UNCONFIGURED)
        if self.phase in (UNCONFIGURED, DISABLED, STOPPED, DENIED):
            return self._to(CONNECTING)
        return False

    def connecting(self) -> bool:
        return self._to(CONNECTING)

    def ok(self) -> bool:
        """一次成功往返 —— **唯一**能把状态推到 online 的事件。"""
        self.last_ok = time.time()
        self.retries = 0
        return self._to(ONLINE)

    def fail(self, error: str, detail=None, denied: bool = False) -> bool:
        """一次失败。``denied``=平台明确拒绝凭据（再试没用）。"""
        if denied:
            return self._to(DENIED, error or "凭据被拒绝", detail)
        self.retries += 1
        return self._to(BACKOFF, error or "连接失败", detail)

    def stop(self) -> bool:
        return self._to(STOPPED)

    def start(self, ready: bool, enabled: bool) -> bool:
        """进程重新起这个频道之前：把上一轮的痕迹清掉（重试次数归零）。"""
        self.retries = 0
        self.last_ok = 0.0
        self.error = ""
        self.detail = None
        self.phase = STOPPED
        return self.configure(ready, enabled)

    def tick(self, now: float | None = None) -> bool:
        """时间过去了：``online`` 没有新鲜证据就降级成 ``connecting``。

        这是「已连接必须有证据」的落地处 —— 不是定时器，是一个每次读状态时
        都会被问一次的纯函数。
        """
        if self.phase != ONLINE:
            return False
        if (now or time.time()) - self.last_ok < STALE:
            return False
        return self._to(CONNECTING, "太久没有收到平台的消息（超过 "
                        f"{int(STALE)} 秒），正在确认它还在不在")

    # -- 读数 ---------------------------------------------------------
    def online(self) -> bool:
        self.tick()
        return self.phase == ONLINE

    def next_retry_in(self) -> float:
        """还要等几秒才重试（只有 backoff 档有意义，别处是 0）。"""
        if self.phase != BACKOFF:
            return 0.0
        return max(0.0, self.since + backoff_for(self.retries) - time.time())

    def as_dict(self) -> dict:
        self.tick()
        return {
            "name": self.name,
            "phase": self.phase,
            "label": label(self.phase),
            "since": self.since,
            "last_ok": self.last_ok,
            "retries": self.retries,
            "next_retry_in": round(self.next_retry_in(), 1),
            "error": self.error,
            "detail": self.detail,
        }
