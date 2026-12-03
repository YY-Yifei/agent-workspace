"""IM 的「一个对话」 ↔ 小助理的「一个会话」：**一对话一会话**，映射落盘。

为什么必须一个对话一个会话：小助理的会话历史就是它眼里的上下文。群聊、私聊、
张三和李四同时发消息 —— 如果都塞进同一份历史，它就只能靠文字猜「这句是谁说的」，
而它猜错的表现是**把 A 的话回给 B**。那比慢一点严重得多。

代价（如实说）：``Hub`` 是「一个 pid 一条 Link」，而一条 Link 同一时刻只在**一个**
会话里。所以：

  * 同一时刻只有一轮在跑（``Link._busy`` 是闸门）—— 排队，不并发；
  * IM 一来，小助理的「当前会话」会切到那个 IM 会话，**页面上也会跟着切**
    （``session.changed`` 事件推过去）。这是单 Link 单会话的必然结果，
    不是 bug；要根治得让 Hub 支持「一个 pid 多条 Link」，那是 P1。

映射存在 ``workspace/channels/sessions.json`` —— **不是** ``config.json``：
config 是人的配置（凭据），这是运行时数据（谁跟谁聊过）。放一起会让
「备份配置」等于「泄露聊天对象清单」。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

PEER_USER = "user"
PEER_ROOM = "room"          # 群 / 群聊


def peer_key(channel: str, kind: str, peer_id: str) -> str:
    """一个对话的稳定名字。**只用这三段**，别掺昵称（人会改名，id 不会）。"""
    c = str(channel or "").strip()
    k = str(kind or "").strip() or PEER_USER
    p = str(peer_id or "").strip()
    if not c or not p:
        return ""
    return f"{c}:{k}:{p}"


def title_for(label: str, display: str, kind: str) -> str:
    """会话标题：``钉钉 · 张三`` / ``微信 · 产品群``。**人一眼能认出是谁**。"""
    who = str(display or "").strip() or ("某个群" if kind == PEER_ROOM else "某人")
    return f"{label} · {who}"


class Router:
    """对话 → 会话的映射表（``channels/sessions.json``，原子写）。"""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / "channels" / "sessions.json"
        self._lock = threading.Lock()

    # -- 读写 ---------------------------------------------------------
    def _read(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".ch-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(d, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def lookup(self, key: str) -> dict | None:
        one = self._read().get(key)
        return dict(one) if isinstance(one, dict) else None

    def bind(self, key: str, sid: str, title: str = "") -> dict:
        """记下「这个对话用哪个会话」。同一 key 再绑一次就覆盖。"""
        with self._lock:
            d = self._read()
            row = {"sid": str(sid), "title": str(title or ""), "at": time.time()}
            d[key] = row
            self._write(d)
        return row

    def forget(self, key: str) -> bool:
        with self._lock:
            d = self._read()
            if key not in d:
                return False
            d.pop(key, None)
            self._write(d)
            return True

    def all(self) -> dict:
        return self._read()

    # -- 取会话 -------------------------------------------------------
    def sid_for(self, hub, pid: str, key: str, title: str) -> dict:
        """这个对话该用哪个会话 —— 有就用，没有就开一个。**

        返回 ``{"status": "ok"|"bad", "sid", "created", "message"}``。

        **会真的切过去**：``new_session`` / ``switch`` 都会改「当前会话」。
        先试 ``switch``（已有会话还在不在），它失败说明会话被人删了 —— 那时
        重新开一个，别把一句已经删掉的历史当成上下文交出去。
        """
        row = self.lookup(key)
        if row and row.get("sid"):
            r = hub.switch(pid, row["sid"])
            if r.get("status") == "ok":
                return {"status": "ok", "sid": row["sid"], "created": False}
        r = hub.new_session(pid, title)
        if r.get("status") != "ok":
            return {"status": "bad", "sid": "",
                    "message": r.get("message") or "开不了会话（上一轮还没结束？）"}
        sid = str(r.get("sid") or "")
        self.bind(key, sid, title)
        return {"status": "ok", "sid": sid, "created": True}
