"""LLM 会话历史 —— 落在 ``workspace/llm-conv/<pid>/<name>.json``。

**「历史在谁手里」是这次重构里最容易搞错的一件事。** 协议
``historyMode="stateless"`` 下服务端不存历史，而 SDK 会把每一轮自动追加进
``caller.history``（``aaas/caller.py:503-508``）—— 省略 ``history=`` 就等于让历史
一轮轮攒起来，token 涨、结果漂，**而且不报错**。所以这份真相只能在宿主手里，
且每一轮都显式给。

这里只做三件事：

    load     读回成 ``aaas.Message`` 列表（服务端要的就是 Message，不是 dict）
    append   **整对**追加（user + agent 一起；半句历史比没有历史更坏）
    lease    同一个 conv 不并发（历史不能两个写者）

**不做摘要。** 摘要是模型的事 —— 内核替它摘要，就是在替它决定「什么重要」。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from aaas import Message

#: 名字只用来当文件名，所以先收紧形状（与 ``sessions.store`` 同一条判据）。
_SAFE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _safe(name: str) -> str:
    name = str(name or "").strip()
    if not _SAFE.match(name):
        raise ValueError("conv 名字只能用字母/数字/_ . -（1~64 个字符）")
    return name


class Conv:
    """一条会话的历史。**它的每一轮都成对存**。"""

    def __init__(self, root: Path, pid: str, name: str) -> None:
        self.pid = str(pid)
        self.name = _safe(name)
        self.path = Path(root) / "llm-conv" / self.pid / f"{self.name}.json"
        self._lock = threading.Lock()

    @property
    def key(self) -> str:
        return f"{self.pid}/{self.name}"

    # ------------------------------------------------------------ 读
    def _raw(self) -> dict:
        try:
            got = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"turns": []}
        if not isinstance(got, dict) or not isinstance(got.get("turns"), list):
            return {"turns": []}
        return got

    def turns(self, keep: dict | None = None) -> list[dict]:
        """成对的那些轮，按 ``keep`` 裁过。**缺省不裁**（``keep=None``）。"""
        got = [t for t in self._raw()["turns"]
               if isinstance(t, dict) and isinstance(t.get("user"), str)]
        return _trim(got, keep)

    def load(self, keep: dict | None = None) -> list[Message]:
        """读回成 ``Message`` 列表 —— ``send(history=...)`` 要的就是这个。"""
        out: list[Message] = []
        for t in self.turns(keep):
            out.append(Message.user(t.get("user", "")))
            if isinstance(t.get("agent"), str) and t["agent"]:
                out.append(Message.agent(t["agent"]))
        return out

    # ------------------------------------------------------------ 写
    def append(self, user: str, agent: str) -> bool:
        """**整对**追加。返回是否真落了盘。

        写失败不抛 —— 历史丢一轮远好过这一轮整个失败。但**丢了要说**：
        下一轮接不上这条会话，调用方该知道为什么（``llm`` 会写进 ``note``）。
        """
        with self._lock:
            data = self._raw()
            data["turns"].append({"t": time.time(),
                                  "user": str(user or ""),
                                  "agent": str(agent or "")})
            data["pid"] = self.pid
            data["name"] = self.name
            data["updated"] = time.time()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}."
                                      f"{threading.get_ident()}.tmp")
            ok = True
            try:
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                               encoding="utf-8")
                tmp.replace(self.path)
            except OSError:
                ok = False
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            return ok

    def drop(self) -> None:
        with self._lock:
            try:
                self.path.unlink()
            except OSError:
                pass


def _trim(turns: list[dict], keep: dict | None) -> list[dict]:
    """按 ``keep`` 裁。**整对裁**：不留半句。

    ``keep`` 的三个键都可选，缺哪个就是那个维度不裁：

        {"msgs": 20, "chars": 8000, "ttl_h": 6}

    ``msgs`` 按「条」算（一对 = 2 条），所以内部换算成轮数再裁 —— 否则 20 条
    会切成 10 对，与写配置的人想的不一样。
    """
    if not isinstance(keep, dict) or not keep:
        return turns
    out = list(turns)
    ttl = keep.get("ttl_h")
    try:
        if ttl:
            cut = time.time() - float(ttl) * 3600.0
            out = [t for t in out if float(t.get("t") or 0) >= cut]
    except (TypeError, ValueError):
        pass
    try:
        msgs = int(keep.get("msgs") or 0)
    except (TypeError, ValueError):
        msgs = 0
    if msgs > 0:
        out = out[-(msgs // 2 or 1):]          # 一对算两条
    try:
        chars = int(keep.get("chars") or 0)
    except (TypeError, ValueError):
        chars = 0
    if chars > 0:
        while out and sum(len(t.get("user", "")) + len(t.get("agent", ""))
                          for t in out) > chars:
            out = out[1:]                     # 从最老的一对开始丢
    return out


# ---------------------------------------------------------------- 租约
#: conv key → 持有者。同一个 conv 不能两个写者：历史是「整对追加」，
#: 两个人同时追加会穿插成「A问、B问、B答、A答」——模型下一轮读到的是错的因果。
_LEASES: dict[str, str] = {}
_LEASE_LOCK = threading.Lock()


def lease(key: str, owner: str) -> bool:
    with _LEASE_LOCK:
        if key in _LEASES:
            return False
        _LEASES[key] = owner
        return True


def release(key: str, owner: str) -> None:
    with _LEASE_LOCK:
        if _LEASES.get(key) == owner:
            _LEASES.pop(key, None)


def leased(key: str) -> str | None:
    with _LEASE_LOCK:
        return _LEASES.get(key)
