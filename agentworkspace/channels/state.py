"""一个频道的**状态机** —— 也是「绑好没绑好」的唯一判据。

为什么单独一个纯函数模块：「连上了吗」这个问题有好几种很不一样的答案
（还没配 / 还没扫码 / 正在扫 / 配了没连上 / 连上了），而它们在全仓被四处在用
（设置页、日志、健康检查）。如果四处各写一遍判断，屏幕上就会出现「页面上写着已连接、
日志里在退避」这种两个真源的经典病。所以判断只写一遍，任何人问都走这里。

    未配置 unconfigured  字段没填齐 —— 不是错，是还没填
    待扫码 need_login    扫码类频道还没绑定（微信专用）
    连接中 connecting    正在建立 / 正在等第一条证据
    已连接 online        **有证据**：最近一次往返成功，且在保鲜期内
    重连中 backoff       上一次失败，等一会儿再试（带重试次数与下次时间）
    凭据失效 denied      平台明确拒绝（400/401/403）—— 再试也没用，要人改
    二维码过期 expired   扫的那个码失效了（再点一次「扫码」即可）
    已停用 disabled      填了，人关掉了
    已停止 stopped       进程退出 / 人显式停掉

**「已连接」必须有证据**：

  * 钉钉 —— Stream 握手成功（拿到了 endpoint + ticket 并连上 ws）；
  * 微信 —— 长轮询「最近 45 秒内有一次成功返回」。
    这一条比钉钉宽，因为它的轮询本来就是长连接（服务端挂 35 秒才回）。

没有证据就不许写「已连接」—— 那是老版本才立的那条口径，改这个文件时不要动。
"""

from __future__ import annotations

import time

# 一条频道多久没收到平台的东西就不再算「已连接」。
# 钉钉的推送本来就可能安静很久（半天没人说话），所以这一条只对**轮询类**
# 频道（微信）有意义；钉钉那边由 ws 连接本身的存在证明（断了自己会退避）。
STALE = 300.0

# 档位。**顺序有意义**：界的左边是「没在工作」，右边是「在工作」。
UNCONFIGURED = "unconfigured"
NEED_LOGIN = "need_login"
DISABLED = "disabled"
STOPPED = "stopped"
CONNECTING = "connecting"
ONLINE = "online"
BACKOFF = "backoff"
DENIED = "denied"
EXPIRED = "expired"

LABELS = {
    UNCONFIGURED: "未配置",
    NEED_LOGIN: "待扫码",
    DISABLED: "已停用",
    STOPPED: "已停止",
    CONNECTING: "连接中",
    ONLINE: "已连接",
    BACKOFF: "重连中",
    DENIED: "凭据失效",
    EXPIRED: "二维码过期",
}

# 这些档位是「内核在等」而不是「出了事」—— 界面上不该标红。
QUIET = (UNCONFIGURED, NEED_LOGIN, DISABLED, STOPPED, EXPIRED)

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

    __slots__ = ("name", "phase", "since", "last_ok", "retries", "error",
                 "note", "detail")

    def __init__(self, name: str, phase: str = UNCONFIGURED) -> None:
        self.name = name
        self.phase = phase
        self.since = time.time()
        self.last_ok = 0.0
        self.retries = 0
        self.error = ""          # **出错了**：人话（一句），原样上屏，界面标红
        self.note = ""           # **进度**：人话（一句），原样上屏，不是错
        self.detail = None       # 平台给的结构（原样，不加工 —— 老口径）

    # -- 迁移 ---------------------------------------------------------
    def _to(self, phase: str, error: str = "", detail=None, note: str = "") -> bool:
        """换档。返回**是否真的变了** —— 没变就不该广播。

        「变了」包含 **人话也变了**（第75轮的真因）：二维码一到，phase 还是
        ``need_login``，变的只是那句「正在拿二维码…」→「请用微信扫码（…）」。
        只看 phase 的话这次变化被丢掉，界面就永远停在「正在拿二维码」——
        那不是某个分支忘了推，是这条判据本身漏了一整类变化。

        同一句话重复设置不算变化：``_wait_scan`` 每 1.5 秒报一次「等待扫码」，
        每次都广播等于把信号埋进噪音。
        """
        phase_changed = phase != self.phase
        changed = (phase_changed or (error or "") != self.error
                   or (note or "") != self.note)
        self.phase = phase
        if phase_changed:
            self.since = time.time()
        self.error = error or ""
        self.note = note or ""
        self.detail = detail if error else None
        return changed

    def configure(self, ready: bool, enabled: bool, *, need_login: bool = False) -> bool:
        """配置变了（人或文件）：据此落到该落的档。

        **不碰 online**：正在连着的频道不该因为人改了「谁都能发」就被踢下线。

        ``need_login``：这个频道靠扫码建立信任（微信），且**还没扫过** ——
        它不该显示「未配置」（人根本没有字段可填），而是「待扫码」。
        """
        # **顺序有意义**：`未配置` / `待扫码` 说的是「还差你一步」，`已停用`
        # 说的是「你把它关了」。两件事同时成立时先说前者 —— 因为前者是人能
        # 动手的那一件，而后者的前提（配好了）根本不成立。
        # 第69轮真页面探针抓到过：一个字段都没填的频道显示成「已停用 · 还差 2 项」。
        if not ready:
            return self._to(UNCONFIGURED)
        if need_login:
            return self._to(NEED_LOGIN)
        if not enabled:
            return self._to(DISABLED)
        if self.phase in (UNCONFIGURED, DISABLED, STOPPED, DENIED, NEED_LOGIN, EXPIRED):
            return self._to(CONNECTING)
        return False

    def connecting(self) -> bool:
        return self._to(CONNECTING)

    def ok(self) -> bool:
        """一次成功往返 —— **唯一**能把状态推到 online 的事件。"""
        self.last_ok = time.time()
        self.retries = 0
        return self._to(ONLINE)

    def alive(self) -> bool:
        """收到过东西 = 这条**长连接**现在还在（钉钉唯一的活证据）。

        为什么与 ``ok()`` 分开：``ok()`` 是「一次成功往返」，会推相位、会发事件；
        而心跳每 30 秒就有一次，每次都推一遍就成了「状态不断震动的一条线」
        （见 web/index.html 的 onChannelState）。所以这里只刷时间。

        但**相位也得跟着事实回来**：``tick()`` 把 online 降成 connecting 之后，
        若只刷时间不改相位，那条频道就永远显示「连接中」—— 降级有去路、没回路。
        而收到帧只可能发生在一条已经建好的连接上，所以 connecting → online 安全。
        """
        self.last_ok = time.time()
        if self.phase == CONNECTING:
            return self._to(ONLINE)
        return False

    def need_login(self, note: str = "") -> bool:
        """还没绑定（扫码类）。不是错，是「等人扫一下」。

        ``note`` 是**进度**（「正在拿二维码…」/「请用微信扫码（…）」），走 ``note``
        而不是 ``error``：``error`` 只有一个语义 —— 出错了。第75轮的真因就是进度
        塞进了 error，界面拿它当失败，第一次轮询就退出，永远停在「正在拿二维码」。
        """
        return self._to(NEED_LOGIN, note=note)

    def expired(self, note: str = "") -> bool:
        """二维码过期 / 等扫码超时：再点一次就好，所以它是安静的。"""
        return self._to(EXPIRED, note=note)

    def fail(self, error: str, detail=None, denied: bool = False) -> bool:
        """一次失败。``denied``=平台明确拒绝凭据（再试没用）。"""
        if denied:
            return self._to(DENIED, error or "凭据被拒绝", detail)
        self.retries += 1
        return self._to(BACKOFF, error or "连接失败", detail)

    def stop(self) -> bool:
        return self._to(STOPPED)

    def start(self, ready: bool, enabled: bool, *, need_login: bool = False) -> bool:
        """进程重新起这个频道之前：把上一轮的痕迹清掉（重试次数归零）。"""
        self.retries = 0
        self.last_ok = 0.0
        self.error = ""
        self.detail = None
        self.phase = STOPPED
        return self.configure(ready, enabled, need_login=need_login)

    def tick(self, now: float | None = None) -> bool:
        """时间过去了：``online`` 没有新鲜证据就降级成 ``connecting``。

        这是「已连接必须有证据」的落地处 —— 不是定时器，是一个每次读状态时
        都会被问一次的纯函数。**只对轮询类频道有意义**：钉钉的长连接断了自己
        会走退避，不需要这条兜底（它的 ``last_ok`` 只在握手成功那一刻刷新）。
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
            "note": self.note,
            "detail": self.detail,
        }
