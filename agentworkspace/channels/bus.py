"""票据：**哪一句问话，配哪一句回答**。

IM 这条路和页面那条路有一个根本差别：页面知道自己在看哪个会话、哪一轮
（它自己画的），而 IM 只有一个「把话送进来」和一条「事件流」。事件流里
没有「这是回给谁」这个字段 —— 它只有 pid 与 turnId。

所以这里发一张**票据**：送进去的时候记一行（pid + 对话 + 开启时间），
回答回来的时候按 **pid + turnId 双命中** 结算。为什么必须双命中：

  * 只按 pid：小助理正被页面用着，页面那一轮的回答会被当成 IM 的回答发出去。
    表现是「群里收到一句你刚在电脑上问的事」——把别人的话回给了别人；
  * 只按 turnId：turnId 是平台给的，理论上够，但票据还要能在**没绑上 turnId 时**
    过期（送进去但那一轮根本没开起来），这条只有票据自己有。

绑定规则：同一 pid 只可能有一轮在跑（``Link._busy``），所以 ``turn.started``
到来时绑给**最早一张还没绑的票**（FIFO）就够了 —— 不需要猜。

---

**第70轮的教训（写在这里，因为它是这一层唯一的真实故障）**：绑定只要错一次，
这张票就**永远**结算不了 —— ``turn.completed`` 对不上、``turn.started`` 又因为
「已经有 turn_id」不再改绑，最后只能等 ``TTL`` 说一句「没等到结果」。用户看到
的是「除了第一条消息，后面钉钉都收不到回复」。

错的源头在投递侧（``Link.send_turn`` 把上一轮的名字当成本轮，已修），但这一层
也该自己站住：所以记下**已经结束过的轮**（``_done``），一条票若绑着那样一个
轮，就说明它绑错了 —— 下一轮开始时改绑。判据不是「猜哪个对」，而是「它绑的那
一轮已经结束了，不可能是它的答案」。
"""

from __future__ import annotations

import time

TTL = 300.0        # 一张票最多等多久（5 分钟：比任何一轮都长，但不至于永远挂着）
DONE_KEEP = 64     # 记住最近这么多个「已经结束的轮」（够判「绑错了」，不会无限长）


class Ticket:
    """一张票：一次投递。**结算一次就作废**。"""

    __slots__ = ("pid", "key", "turn_id", "opened", "settled", "text",
                 "status", "error", "retracted", "extra")

    def __init__(self, pid: str, key: str) -> None:
        self.pid = pid
        self.key = key
        self.turn_id = ""
        self.opened = time.time()
        self.settled = False
        self.text = ""
        self.status = ""
        self.error = None
        self.retracted = False
        # 回话要用到的东西（会话地址 / 发给谁）：票据自己带着，
        # 因为结算发生在**另一个线程**（事件订阅），那时投递现场早没了。
        self.extra: dict = {}

    def as_dict(self) -> dict:
        return {"pid": self.pid, "key": self.key, "turnId": self.turn_id,
                "opened": self.opened, "settled": self.settled}


class Bus:
    """票据池 + 事件对账。**没有线程**：谁收到事件谁调 :meth:`tell`。"""

    def __init__(self) -> None:
        self._tickets: list[Ticket] = []
        self._done: list[str] = []          # 最近结束过的轮（判「这张票绑错了」）

    # -- 开票/作废 -----------------------------------------------------
    def open(self, pid: str, key: str) -> Ticket:
        """开一张票（投递之前）。"""
        t = Ticket(pid, key)
        self._tickets.append(t)
        return t

    def pending(self) -> list[Ticket]:
        return [t for t in self._tickets if not t.settled]

    def cancel(self, ticket: Ticket, reason: str = "") -> Ticket:
        """这张票不会再有回答了（送进去就失败了）。"""
        ticket.settled = True
        ticket.status = "unsent"
        ticket.error = reason or None
        self._drop(ticket)
        return ticket

    def _drop(self, ticket: Ticket) -> None:
        try:
            self._tickets.remove(ticket)
        except ValueError:
            pass

    # -- 「这一轮已经结束了」 -------------------------------------------
    def _mark_done(self, turn_id: str) -> None:
        if not turn_id:
            return
        self._done.append(turn_id)
        while len(self._done) > DONE_KEEP:
            self._done.pop(0)

    def _over(self, turn_id: str) -> bool:
        """这一轮是不是**早就结束过**（那它不可能是这张票的答案）。"""
        return bool(turn_id) and turn_id in self._done

    # -- 对账 ---------------------------------------------------------
    def tell(self, ev: dict) -> list[tuple[Ticket, dict]]:
        """喂一条事件。返回**这一条事件结算掉的票据**（多数事件返回空表）。"""
        kind = str(ev.get("type") or "")
        pid = str(ev.get("pid") or "")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if not pid:
            return []

        if kind == "turn.started":
            tid = str(data.get("turnId") or "")
            if not tid:
                return []
            for t in self._tickets:
                if t.settled or t.pid != pid:
                    continue
                # 没绑过 → 绑（FIFO）；绑着一个**已经结束**的轮 → 那是绑错了，改绑。
                if not t.turn_id or self._over(t.turn_id):
                    t.turn_id = tid
                    break
            return []

        if kind == "turn.completed":
            tid = str(data.get("turnId") or "")
            out: list[tuple[Ticket, dict]] = []
            for t in list(self._tickets):
                if t.settled or t.pid != pid:
                    continue
                # 双命中：票据绑过 turnId 就必须一致；没绑过（事件丢了）才按 pid 认。
                if t.turn_id and tid and t.turn_id != tid:
                    continue
                if not t.turn_id and tid:
                    t.turn_id = tid
                t.settled = True
                t.status = str(data.get("status") or "")
                t.text = str(data.get("text") or "")
                t.retracted = bool(data.get("retracted"))
                t.error = data.get("error")
                out.append((t, data))
                self._drop(t)
            self._mark_done(tid)
            return out

        if kind == "turn.failed":
            # 一轮**炸了**、不会有 completed 的那种失败：带 turnId 就当场结算，
            # 不然这张票要挂满 TTL 才说一句「没等到结果」（而真相是它失败了）。
            tid = str(data.get("turnId") or "")
            self._mark_done(tid)
            if not tid:
                return []
            out = []
            for t in list(self._tickets):
                if t.settled or t.pid != pid or t.turn_id != tid:
                    continue
                t.settled = True
                t.status = "failed"
                t.text = str(data.get("text") or "")
                t.error = data.get("error")
                out.append((t, {**data, "status": "failed"}))
                self._drop(t)
            return out
        return []

    def expire(self, now: float | None = None) -> list[Ticket]:
        """超时的票。**送进去了、但那一轮从来没开起来** —— 要回一句人话。"""
        now = now or time.time()
        out = []
        for t in list(self._tickets):
            if t.settled:
                self._drop(t)
                continue
            if now - t.opened >= TTL:
                t.settled = True
                t.status = "timeout"
                t.error = "等了太久也没等到这一轮的结果"
                out.append(t)
                self._drop(t)
        return out
