"""A2A：把**这个工作区的小助理**暴露成一个 A2A agent，并在启动时自己注册到 registry。

为什么在产品进程里，而不是叫起另一个进程（比如 ``openthree -A2A``）：用户启动的是
``python -m agentworkspace.main``，而「启动时自动注册」这句话的主语只能是它。
换个进程就要么多一份身份、要么多一个「我重启了产品，A2A 却还是旧的」的现状。

三段，各自可断言（这一段门正是按这三段切的）：

    card()          纯函数：给定地址算出要暴露的那张卡（registry §6.3 的必填项一条不少）
    pick_socket()   端口自探：9100–10000，**只有 EADDRINUSE 才跳过**
    register()      注册：交的是**卡片地址**，registry 自己来抓（spec I3）

四条判据（改这个文件时别动它们，每条都对应一次真实故障）：

1. **先能供卡，再注册。** spec §5.2 的注册是同步抓取：``POST`` 回来的同一瞬间
   registry 就在 ``GET`` 我们的卡片地址。绑好端口、HTTP 服务能应答之后再发那一个
   请求，否则只会拿到稳定的 ``422 CARD_UNREACHABLE``。
2. **端口只认「被占用」。** ``EADDRINUSE`` 跳过下一个；``EACCES`` 之类原样抛 ——
   把权限问题报成「9000–10000 全占满了」是假话，而假话会让人去杀一个不存在的进程。
   显式填了端口就**只用它**：悄悄换端口等于让 registry 里多一条地址未知的旧记录。
3. **注册失败不阻塞启动，也不刷屏。** 退避 2/5/15/60/300 秒封顶；状态落在状态机的
   ``backoff`` 档（界面上是「重连中 + 平台原话」），而 A2A 端点照常对外服务 ——
   注册是「让别人发现我」，不是「我能不能干活」。
4. **地址漂移只在旧地址已经死掉时才删。** registry 的条目按 URL 派生 id，端口一变
   就是一条新条目。旧条目该收拾，但**旧地址还活着时绝不删** —— 那大概率是同一台机器
   上另一个实例，删掉等于毁掉它的注册。

一次 ``message/send`` 的一生（与 IM 那条链**完全同一条**）：

    HTTP → 建 task → ``emit(msg)`` → 总管去重 / 一对话一会话 / 开票 / 投递小助理
    → 事件流对账 → ``send_text()`` 把正文写回**同一个 task** → HTTP 答复

所以这里不重写投递、不重写会话、不重写超时：那些判据只有一处。
"""

from __future__ import annotations

import base64
import errno
import json
import os
import socket
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from .base import Channel
from .net import HttpError, get_json, post_json_status

#: 端口自探区间（用户拍板：产品挪到 9100–10000，避开内核那套 9000–9999）。
MIN_PORT = 9100
MAX_PORT = 10000

CARD_PATH = "/.well-known/agent-card.json"
RPC_PATH = "/a2a"
SKILL_ID = "agentworkspace.task"
PROTOCOL_VERSION = "0.3.0"

#: 一次同步答复最多等多久。等不到就回 ``working`` —— 客户端可以 ``tasks/get`` 接着问。
#: 45 秒是**客户端耐心**，不是模型能力：小助理一轮可能跑几分钟，卡在这里不礼貌。
SYNC_WAIT = 45.0
#: 注册失败的退避（秒）。最后一档 300 秒：不刷屏，但也不会永远不再试。
BACKOFF = (2.0, 5.0, 15.0, 60.0, 300.0)
#: 注册成功之后，隔多久回头确认「条目还在」（registry 重启会丢库）。
#: 240 不是随手写的：``state.STALE`` 是 300 —— 复核周期必须**比它短**，
#: 否则「已连接」会每五分钟掉一次「连接中」，而那是假的（A2A 没有外连可断）。
CHECK_EVERY = 240.0
#: 一份请求体最多多大（跟 registry 的 maxCardBytes 同一量级，别为一份会被拒的内容先读进内存）。
MAX_BODY = 1 << 20
#: 内存里最多留多少个 task（``tasks/get`` 要能查回刚才那几个）。
KEEP_TASKS = 200


class PortBusy(RuntimeError):
    """没有端口可用。消息是**给人看的**，原样上界面。"""


class RegError(RuntimeError):
    """registry 明确拒绝 / 连不上。``code`` 是它给的那一个（``CARD_UNREACHABLE`` …）。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "") -> None:
        super().__init__(message)
        self.status = int(status or 0)
        self.code = str(code or "")


# --------------------------------------------------------------------------- 卡片


def _product_version() -> str:
    """产品版本（真源是 pyproject / dist 元数据，**这里不写死**）。

    **不写内核版本**：那是另一条线，换内核不该让卡片变。
    """
    try:
        from .. import version

        return str(version.version() or "0")
    except Exception:                       # noqa: BLE001 - 版本读不出来不该挡住供卡
        return "0"


def card(root: Path, *, name: str = "", base: str = "", version: str = "") -> dict:
    """要暴露的那张 AgentCard。**纯函数**：给地址就算得出来，所以门能直接断言它。

    ``base`` 是「别人眼里的我」（``http://127.0.0.1:9123`` / 反代后的 https），
    卡片里只出现 ``base + /a2a`` —— 两处各算一遍地址，迟早有一处忘（这是老毛病）。

    ``capabilities.streaming`` 说 **false**：这一版没有 ``message/stream``。
    写 true 就得真能推 —— 卡片上第一个不许撒谎的字段就是这个。
    """
    root = Path(root)
    who = str(name or "").strip() or f"{root.name} · 小助理"
    where = f"{str(base or '').rstrip('/')}{RPC_PATH}"
    return {
        "name": who,
        "description": (
            f"工作区「{root.name}」里的小助理：能读写文件、跑命令、造插件。"
            "按对话各开一个会话，谁问的就回给谁。"
        ),
        "version": str(version or "") or _product_version(),
        "url": where,
        "protocolVersion": PROTOCOL_VERSION,
        "preferredTransport": "JSONRPC",
        "supportedInterfaces": [
            {"url": where, "protocolBinding": "JSONRPC",
             "protocolVersion": PROTOCOL_VERSION},
        ],
        "capabilities": {"streaming": False, "pushNotifications": False,
                         "stateTransitionHistory": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": SKILL_ID,
                "name": who,
                "description": "把一句话交给小助理去做，回来是一段文字（加它点名的文件）。",
                "tags": ["workspace", "assistant", "a2a"],
            },
        ],
    }


# --------------------------------------------------------------------------- 端口


def _busy(exc: OSError) -> bool:
    """这个错是不是「端口被占了」。

    Windows 上 ``bind`` 撞车抛的是 ``WSAEADDRINUSE``（10048），它可能落在
    ``errno`` 也可能落在 ``winerror`` —— 两处都看，别只认一个。
    """
    if getattr(exc, "errno", None) == errno.EADDRINUSE:
        return True
    return getattr(exc, "winerror", None) == 10048


def _why(exc: OSError) -> str:
    text = str(getattr(exc, "strerror", "") or exc)
    code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    return f"{text}（{code}）" if code not in (None, 0) else text


def _bind(host: str, port: int) -> socket.socket:
    """绑一个能用的监听 socket。

    **不设 SO_REUSEADDR**：Windows 上它允许两个进程绑同一个端口，于是「探测说空闲、
    真正监听却打到别人身上」—— 那正是「registry 里出现两个地址」这种怪事的一种来源。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, int(port)))
        sock.listen(64)
    except OSError:
        sock.close()
        raise
    return sock


def pick_socket(host: str = "127.0.0.1", *, want: int = 0,
                lo: int = MIN_PORT, hi: int = MAX_PORT) -> tuple[socket.socket, int, list]:
    """按顺序找一个可用端口 → ``(已经绑好的 socket, 端口, 被跳过的端口)``。

    ``want`` 非 0 = 人填了固定端口：**只用它**，被占就报错（自动换掉会让注册地址
    悄悄漂走，而人以为钉住了）。
    """
    if want:
        try:
            return _bind(host, int(want)), int(want), []
        except OSError as exc:
            raise PortBusy(
                f"端口 {want} 用不了：{_why(exc)}（填了固定端口就不会自动换一个）") from exc
    skipped: list = []
    for port in range(int(lo), int(hi) + 1):
        try:
            return _bind(host, port), port, skipped
        except OSError as exc:
            if _busy(exc):
                skipped.append(port)
                continue
            raise PortBusy(
                f"试到 {port} 时出错：{_why(exc)}。这不是「被占用」，换端口解决不了") from exc
    raise PortBusy(
        f"{lo}–{hi} 全被占了（试了 {hi - lo + 1} 个）：停掉占着它们的进程，"
        f"或在设置里填一个固定端口")


# --------------------------------------------------------------------------- task


def _iso(stamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp))


def _agent_message(text: str, context: str = "") -> dict:
    """小助理说的一句话（A2A 的 ``Message`` 形状）。"""
    return {
        "kind": "message",
        "role": "agent",
        "messageId": uuid.uuid4().hex,
        "contextId": context,
        "parts": [{"kind": "text", "text": str(text)}],
    }


class Task:
    """一次问话。**结算一次**：completed / failed / canceled 之后再来的回答不要了。

    「结算」与「答复」是同一件事：A2A 的 ``status`` 就是这个频道的**状态位**，
    所以票据超时时把它标 ``failed`` 就够了 —— 不另发一句「没等到结果」
    （第81轮的判据：有状态位就让状态位说话）。
    """

    __slots__ = ("id", "context", "state", "text", "error", "opened", "closed",
                 "files", "event", "canceled")

    def __init__(self, task_id: str, context: str) -> None:
        self.id = task_id
        self.context = context
        self.state = "submitted"
        self.text = ""
        self.error = ""
        self.opened = time.time()
        self.closed = 0.0
        self.files: list = []
        self.event = threading.Event()
        self.canceled = False

    # -- 迁移 ---------------------------------------------------------
    def working(self) -> None:
        if self.state == "submitted":
            self.state = "working"

    def settle(self, text: str) -> bool:
        """正文到了 → ``completed``。已取消 / 已结束的 task 拒绝再改。"""
        if self.canceled or self.closed:
            return False
        self.text = str(text or "")
        self.state = "completed"
        self.closed = time.time()
        self.event.set()
        return True

    def fail(self, why: str) -> bool:
        if self.canceled or self.closed:
            return False
        self.error = str(why or "这一句没有回来")
        self.state = "failed"
        self.closed = time.time()
        self.event.set()
        return True

    def cancel(self) -> bool:
        if self.closed:
            return False
        self.canceled = True
        self.state = "canceled"
        self.closed = time.time()
        self.event.set()
        return True

    def attach(self, name: str, data: bytes) -> None:
        """加一个文件部件（base64 内联，**不落盘**：A2A 的 file part 就是这样传的）。"""
        if self.canceled:
            return
        self.files.append({
            "name": str(name or "file"),
            "bytes": base64.b64encode(bytes(data or b"")).decode("ascii"),
        })

    def as_dict(self) -> dict:
        status: Dict[str, Any] = {"state": self.state, "timestamp": _iso(self.opened)}
        if self.closed:
            status["timestamp"] = _iso(self.closed)
        if self.state == "failed" and self.error:
            status["message"] = _agent_message(self.error, self.context)
        out: Dict[str, Any] = {"kind": "task", "id": self.id,
                               "contextId": self.context, "status": status}
        parts = []
        if self.text:
            parts.append({"kind": "text", "text": self.text})
        for one in self.files:
            parts.append({"kind": "file",
                          "file": {"name": one["name"], "bytes": one["bytes"]}})
        if parts:
            out["artifacts"] = [{"artifactId": f"{self.id}-1", "parts": parts}]
        return out


# --------------------------------------------------------------------------- 注册


def register(base: str, card_url: str, *, timeout: float = 10.0) -> dict:
    """把**卡片地址**交给 registry（spec §5.2：注册即抓取）。非 2xx 抛 :class:`RegError`。

    只交 URL，不交卡片内容 —— 这是 §I3 的全部意思：``card`` 一定是此刻从那个地址
    **真取到**的，而不是注册者说了算。
    """
    url = str(base or "").rstrip("/") + "/v1/agents"
    try:
        status, body = post_json_status(url, {"url": str(card_url)}, timeout=timeout)
    except Exception as exc:                # noqa: BLE001 - 网络层的错也要变成一句人话
        raise RegError(f"registry 连不上（{url}）：{exc}") from exc
    data: dict = {}
    try:
        parsed = json.loads(body or "{}")
        data = parsed if isinstance(parsed, dict) else {}
    except ValueError:
        data = {}
    if status in (200, 201):
        return {"id": str(data.get("id") or ""),
                "token": str(data.get("manageToken") or ""),
                "created": status == 201,
                "card_endpoint": str(card_url)}
    code = str(data.get("code") or "")
    detail = str(data.get("message") or body or "").strip()
    if code == "BAD_URL" and str(card_url).lower().startswith("http://"):
        # 这条最容易看错：规范的 §7.1 只收 https、§7.2 封回环地址。
        # 我们能注册上，只因为对面开了 allow_private（OACP 就是）。
        raise RegError(
            "这个 registry 只收 https、且不收回环地址（spec §7.1/§7.2）："
            "换一个开了 allow_private 的实例（比如 OACP），"
            "或者在 TLS 反代后面把「对外地址」填成 https", status=status, code=code)
    raise RegError(f"registry 拒了（HTTP {status}{' ' + code if code else ''}）："
                   f"{detail or '没说原因'}", status=status, code=code)


def forget(base: str, agent_id: str, token: str, *, timeout: float = 8.0) -> dict:
    """退订一条（``DELETE /v1/agents/{id}``，要 ``X-ADP-Token``）。失败只说一句。"""
    if not agent_id or not token:
        return {"ok": False, "message": "没有 id 或 manageToken，删不了"}
    url = f"{str(base or '').rstrip('/')}/v1/agents/{agent_id}"
    try:
        status, body = post_json_status(
            url, None, timeout=timeout, method="DELETE",
            headers={"X-ADP-Token": str(token)})
    except Exception as exc:                # noqa: BLE001
        return {"ok": False, "message": f"删不掉旧条目：{exc}"}
    if status in (200, 204):
        return {"ok": True, "message": "旧条目已删"}
    return {"ok": False, "message": f"删不掉旧条目（HTTP {status}）：{body[:200]}"}


# --------------------------------------------------------------------------- 频道


class _Server(ThreadingHTTPServer):
    """接收**已经绑好**的 socket。探测与实际监听必须是同一个 socket，否则中间有缝。"""

    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, sock: socket.socket, handler) -> None:
        host, port = sock.getsockname()[:2]
        # ``HTTPServer.__init__`` **没有** bind_and_activate 这个参数：它一定会调
        # ``server_bind()``。而那个端口我们已经在 ``pick_socket`` 里绑好并 listen 了，
        # 再绑一次在 Windows 上就是 EADDRINUSE —— 所以下面两处把它跳过去。
        super().__init__((host, port), handler)
        try:
            self.socket.close()             # 父类刚建的那个没绑的空壳，丢掉
        except OSError:
            pass
        self.socket = sock                  # 换上真正在监听的那个
        self.server_address = (host, port)
        self.server_name = str(host)
        self.server_port = int(port)

    def server_bind(self) -> None:          # noqa: D401 - 覆盖基类，刻意什么都不做
        """**不绑**：真正那个 socket 已经在监听（见 ``__init__``）。"""
        return

    def server_activate(self) -> None:
        """**不 listen**：同上。"""
        return


class A2A(Channel):
    """A2A 频道：对外一张卡 + 一个 JSON-RPC 端点，对内**就是那条 IM 投递链**。"""

    type = "a2a"

    def __init__(self, name: str, options: Dict[str, Any], **kw: Any) -> None:
        super().__init__(name, options, **kw)
        # 工作区根目录：``_data_dir`` 有就用，没有就从 ``_state_dir``（root/channels）反推 ——
        # 两条都给，是因为 ``Manager.test`` 造实例时只给后者。
        root = self.option("_data_dir") or ""
        self.root = Path(root) if root else Path(self.option("_state_dir") or ".").parent
        self._sock: Optional[socket.socket] = None
        self._srv: Optional[_Server] = None
        self._serving = threading.Event()
        self._port = 0
        self._base = ""                     # 别人眼里的我（不含路径）
        self._tasks: "OrderedDict[str, Task]" = OrderedDict()
        self._by_msg: "OrderedDict[str, Task]" = OrderedDict()
        self._lock = threading.Lock()
        self._reg_thread: Optional[threading.Thread] = None
        self._check_every = CHECK_EVERY
        #: 注册这件事的现状（面板那一行只读状态就读它）。
        self.info: Dict[str, Any] = {"id": "", "error": "", "registry": "",
                                     "card_endpoint": "", "at": 0.0}

    # ------------------------------------------------------------ 生命周期
    def run(self) -> None:
        host = self.option("_bind") or "127.0.0.1"
        try:
            want = int(self.option("port") or 0)
        except ValueError:
            want = 0
        sock, port, skipped = pick_socket(host, want=want)
        self._sock, self._port = sock, port
        self._base = self._advertise(host, port)
        self.log.info("A2A 监听 %s（跳过 %d 个被占端口）", self._base, len(skipped))
        srv = _Server(sock, self._handler())
        self._srv = srv
        self.info["card_endpoint"] = self._card_endpoint()
        self._reg_thread = threading.Thread(
            target=self._register_loop, name=f"aw-ch-{self.name}-reg", daemon=True)
        self._reg_thread.start()
        try:
            self._serving.set()
            srv.serve_forever(poll_interval=0.2)
        finally:
            self._serving.clear()
            self._srv = None
            try:
                srv.server_close()
            except Exception:               # noqa: BLE001
                pass

    def stop(self) -> None:
        super().stop()
        if self._serving.is_set() and self._srv is not None:
            try:
                self._srv.shutdown()        # 等 serve_forever 收尾（它在另一条线程上）
            except Exception:               # noqa: BLE001
                pass
        elif self._srv is not None:
            try:
                self._srv.server_close()
            except Exception:               # noqa: BLE001
                pass

    def _advertise(self, host: str, port: int) -> str:
        """别人眼里的我。填了「对外地址」就用它（跨机 / 反代场景）。"""
        told = self.option("advertise").strip().rstrip("/")
        if told:
            return told
        shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
        return f"http://{shown}:{int(port)}"

    def _card_endpoint(self) -> str:
        return f"{self._base}{CARD_PATH}"

    # ------------------------------------------------------------ 回话
    def _task_of(self, msg: dict) -> Optional[Task]:
        task = (msg or {}).get("_a2a_task")
        return task if isinstance(task, Task) else None

    def send_text(self, msg: dict, text: str) -> tuple[bool, Dict[str, Any]]:
        task = self._task_of(msg)
        if task is None:
            return False, {"skipped": "这条消息不是 A2A 进来的"}
        ok = task.settle(text)
        return ok, {"task": task.id, "state": task.state}

    def send_status(self, msg: dict, *, error: bool = True) -> tuple[bool, Dict[str, Any]]:
        """票据超时那条路：**在 task 状态上收尾**，不往对话里塞一句话。"""
        task = self._task_of(msg)
        if task is None:
            return False, {"skipped": "这条消息不是 A2A 进来的"}
        ok = task.fail("这一句没有回来（小助理那一轮超时了）")
        return ok, {"task": task.id, "state": task.state}

    def send_media(self, msg: dict, item: dict) -> tuple[bool, Dict[str, Any]]:
        task = self._task_of(msg)
        if task is None:
            return False, {"skipped": "这条消息不是 A2A 进来的"}
        task.attach(str(item.get("name") or "file"), item.get("data") or b"")
        return True, {"task": task.id, "file": str(item.get("name") or "")}

    # ------------------------------------------------------------ 状态读数
    def describe(self) -> str:
        """面板上那一行**只读状态**（人话，一句话）。"""
        if not self._port:
            return ""
        info = self.info
        if info.get("id"):
            return (f"监听 {self._base}{RPC_PATH} · 已注册 {info['id']}"
                    f"（{info.get('registry') or '—'}）")
        if info.get("error"):
            return f"监听 {self._base}{RPC_PATH} · 未注册：{info['error']}"
        return f"监听 {self._base}{RPC_PATH} · 正在注册…"

    def test(self) -> dict:
        """「验一次」：registry 在不在 + 我们那张条在不在（**只问，不改**）。"""
        base = self.option("registry").strip().rstrip("/")
        if not base:
            return {"ok": False, "message": "还没填 registry 地址"}
        try:
            desc = get_json(f"{base}/.well-known/a2a-registry.json", timeout=8.0)
        except Exception as exc:            # noqa: BLE001
            return {"ok": False, "message": f"registry 连不上（{base}）：{exc}"}
        name = str((desc or {}).get("name") or "") if isinstance(desc, dict) else ""
        if not name:
            return {"ok": False, "message": f"{base} 有应答，但不是 ADP registry"
                                             "（缺少 name / apiBase）",
                    "detail": {"reply": desc}}
        agent_id = str(self.info.get("id") or "")
        if not agent_id:
            return {"ok": True,
                    "message": f"registry 在（{name}），但我们还没注册上 —— 保存一次会再试",
                    "detail": {"registry": name}}
        try:
            one = get_json(f"{base}/v1/agents/{agent_id}", timeout=8.0)
        except HttpError as exc:
            if getattr(exc, "status", 0) == 404:
                return {"ok": False, "message": f"registry 在（{name}），但没有 {agent_id} 这条"
                                                "（它可能重启丢了库）—— 保存一次会重新注册",
                        "detail": {"registry": name}}
            return {"ok": False, "message": f"查条目失败：{exc}"}
        if not isinstance(one, dict):
            return {"ok": False, "message": "registry 回了看不懂的东西"}
        return {"ok": True,
                "message": f"registry 在（{name}），{agent_id} 也在（状态 "
                           f"{one.get('status') or '—'}）",
                "detail": {"registry": name, "agentID": agent_id,
                           "lastOkAt": one.get("lastOkAt")}}

    # ------------------------------------------------------------ 注册
    def _state_path(self) -> Path:
        return Path(self.root) / "channels" / f"{self.name}.json"

    def _read_state(self) -> dict:
        try:
            data = json.loads(self._state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_state(self, one: dict) -> None:
        path = self._state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".a2a-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(one, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp, path)
        except OSError as exc:              # 落不了盘只影响「删旧条目」，不影响服务
            self.log.warning("A2A 状态写不下去：%s", exc)

    def _register_loop(self) -> None:
        """注册一次；成功之后只做**低频复核**（registry 重启会丢库）。"""
        tries = 0
        while not self.stopping:
            try:
                done = self._register_once()
            except RegError as exc:
                tries += 1
                self.info["error"] = str(exc)
                self.state("backoff", f"注册没成：{exc}")
                wait = BACKOFF[min(tries - 1, len(BACKOFF) - 1)]
                self.log.warning("A2A 注册没成（第 %d 次，%.0f 秒后再试）：%s",
                                 tries, wait, exc)
                if self._stop.wait(wait):
                    return
                continue
            except Exception as exc:        # noqa: BLE001 - 注册线程死了没人知道，所以全收
                tries += 1
                self.info["error"] = f"{type(exc).__name__}: {exc}"
                self.state("backoff", f"注册出错：{exc}")
                if self._stop.wait(BACKOFF[min(tries - 1, len(BACKOFF) - 1)]):
                    return
                continue
            tries = 0
            self.info["error"] = ""
            self.log.debug("A2A 注册/复核完成：%s", done)
            # **成功也不退休**：registry 会重启、会重建库，那时条目就没了。
            # 每 ``_check_every`` 秒复核一次，顺手把「活着」的证据（last_ok）刷新 ——
            # 这正是 ``state.tick()`` 要的那份新鲜度。
            if self._stop.wait(self._check_every):
                return

    def _register_once(self) -> bool:
        """跑一次注册判定 → 返回「条目**现在是真的在**」没有。"""
        base = self.option("registry").strip().rstrip("/")
        if not base:
            raise RegError("还没填 registry 地址（设置里的第一格）")
        endpoint = self._card_endpoint()
        old = self._read_state()
        agent_id = str(old.get("id") or "")
        token = str(old.get("token") or "")
        same = bool(agent_id) and str(old.get("card_endpoint") or "") == endpoint
        if same and self._entry_alive(base, agent_id):
            self.info.update({"id": agent_id, "registry": base,
                              "card_endpoint": endpoint, "at": old.get("at") or 0.0})
            self.state("online")
            return True
        got = register(base, endpoint)
        agent_id = str(got.get("id") or "")
        if not agent_id:
            raise RegError("registry 说注册成功，却没给 id")
        self.info.update({"id": agent_id, "registry": base,
                          "card_endpoint": endpoint, "at": time.time()})
        self._write_state({"id": agent_id, "token": str(got.get("token") or token),
                           "card_endpoint": endpoint, "registry": base,
                           "at": time.time()})
        # 地址漂移的收尸：**旧条目已死才删**，活着的不碰（同一台机器上可能还有别的实例）。
        old_id = str(old.get("id") or "")
        old_endpoint = str(old.get("card_endpoint") or "")
        if old_id and old_id != agent_id and old_endpoint \
                and not self._endpoint_alive(old_endpoint):
            out = forget(base, old_id, token)
            self.log.info("A2A 旧条目 %s：%s", old_id, out.get("message"))
        self.log.info("A2A 注册好了：%s → %s", endpoint, agent_id)
        self.state("online")
        return True

    def _entry_alive(self, base: str, agent_id: str) -> bool:
        """我们上次那条还在不在（**只是省一次抓取**；404 就重注册）。"""
        try:
            one = get_json(f"{base}/v1/agents/{agent_id}", timeout=6.0)
        except Exception:                   # noqa: BLE001 - 网络抖一下不该当成「没了」
            return False
        return isinstance(one, dict) and str(one.get("id") or "") == agent_id

    def _endpoint_alive(self, url: str, timeout: float = 2.0) -> bool:
        """一个卡片地址还活着吗。**判据只有「能取到」**，内容对不对不关这里的事。"""
        try:
            got = get_json(url, timeout=timeout)
        except Exception:                   # noqa: BLE001
            return False
        return isinstance(got, dict)

    # ------------------------------------------------------------ HTTP
    def _handler(self):
        chan = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "agentworkspace-a2a"

            def log_message(self, fmt: str, *args: Any) -> None:
                # 平台每 300 秒来探一次，别把每条请求都写成一行警告。
                chan.log.debug("a2a %s", fmt % args)

            def _send(self, code: int, obj: Any) -> None:
                data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("content-type", "application/json; charset=utf-8")
                self.send_header("content-length", str(len(data)))
                self.send_header("cache-control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:                      # noqa: N802 - 标准库约定
                path = urlsplit(self.path).path
                if path.rstrip("/") == CARD_PATH.rstrip("/"):
                    self._send(200, chan._card())
                    return
                self._send(404, {"error": "not found", "path": path})

            def do_POST(self) -> None:                     # noqa: N802
                path = urlsplit(self.path).path
                if path.rstrip("/") != RPC_PATH.rstrip("/"):
                    self._send(404, {"error": "not found", "path": path})
                    return
                body = chan._read_body(self)
                if body is None:
                    return
                self._send(200, chan._dispatch(body))

        return _H

    def _card(self) -> dict:
        """供卡。**纯读**：不改状态 —— 相位由注册复核说话（见 ``_register_loop``）。"""
        return card(self.root, name=self.option("card_name"), base=self._base)

    def _read_body(self, handler) -> Optional[dict]:
        try:
            length = int(handler.headers.get("content-length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            handler._send(400, {"error": "空请求体"})
            return None
        if length > MAX_BODY:
            handler._send(413, {"error": f"请求体太大（{length} 字节）"})
            return None
        try:
            raw = handler.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:            # noqa: BLE001
            handler._send(400, {"error": f"请求体不是 JSON：{exc}"})
            return None
        if not isinstance(parsed, dict):
            handler._send(400, {"error": "请求体必须是 JSON 对象"})
            return None
        return parsed

    # ------------------------------------------------------------ JSON-RPC
    def _dispatch(self, body: dict) -> dict:
        rid = body.get("id")
        method = str(body.get("method") or "")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        try:
            if method == "message/send":
                out = self._message_send(params)
            elif method == "tasks/get":
                out = self._tasks_get(params)
            elif method == "tasks/cancel":
                out = self._tasks_cancel(params)
            elif method in ("message/stream", "tasks/resubscribe"):
                raise _Rpc(-32601, f"这个方法没开（卡片的 capabilities.streaming 是 false）：{method}")
            else:
                raise _Rpc(-32601, f"没有这个方法：{method}")
        except _Rpc as exc:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": exc.code, "message": str(exc)}}
        except Exception as exc:            # noqa: BLE001 - 一个坏请求不该带走整个端点
            self.log.warning("A2A 处理 %s 出错：%s", method, exc)
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}}
        return {"jsonrpc": "2.0", "id": rid, "result": out}

    def _message_send(self, params: dict) -> dict:
        msg = params.get("message") if isinstance(params.get("message"), dict) else {}
        text = _text_of(msg)
        if not text:
            raise _Rpc(-32602, "message.parts 里没有文字（这一版只收 text/plain）")
        mid = str(msg.get("messageId") or "").strip() or uuid.uuid4().hex
        # 客户端重投同一条：**还它原来那张 task**，而不是再问小助理一遍。
        with self._lock:
            seen = self._by_msg.get(mid)
        if seen is not None and not seen.closed:
            return seen.as_dict()
        context = str(msg.get("contextId") or "").strip() or f"a2a-{mid[:12]}"
        task = self._new_task(mid, context)
        inner = {
            "text": text,
            "kind": "user",
            "peer_id": context,
            "display": _client_name(params),
            "msg_id": f"a2a:{mid}",
            "reply_token": task.id,
            "conversation_id": context,
            "user_id": "",
            "raw": msg,
            "_a2a_task": task,
        }
        task.working()
        self.emit(inner)
        # 等回答；等不到就回 working（客户端可以 tasks/get 接着问）。
        task.event.wait(SYNC_WAIT)
        return task.as_dict()

    def _tasks_get(self, params: dict) -> dict:
        task = self._find(str(params.get("id") or ""))
        if task is None:
            raise _Rpc(-32001, f"没有这个任务：{params.get('id')}")
        return task.as_dict()

    def _tasks_cancel(self, params: dict) -> dict:
        task = self._find(str(params.get("id") or ""))
        if task is None:
            raise _Rpc(-32001, f"没有这个任务：{params.get('id')}")
        if not task.cancel():
            raise _Rpc(-32002, "这个任务已经结束了，取消不了")
        return task.as_dict()

    # ------------------------------------------------------------ task 表
    def _new_task(self, msg_id: str, context: str) -> Task:
        task = Task(uuid.uuid4().hex, context)
        with self._lock:
            self._tasks[task.id] = task
            self._by_msg[msg_id] = task
            while len(self._tasks) > KEEP_TASKS:
                _, dead = self._tasks.popitem(last=False)
                for key in [k for k, v in self._by_msg.items() if v is dead]:
                    self._by_msg.pop(key, None)
        return task

    def _find(self, task_id: str) -> Optional[Task]:
        with self._lock:
            return self._tasks.get(task_id)


class _Rpc(Exception):
    """JSON-RPC 的一层错误：``code`` 是协议里那几个数，``message`` 直接给人看。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = int(code)


def _text_of(msg: dict) -> str:
    """把 A2A 的 ``parts`` 拼成一段文字。**只收 text 部件**（别的这一版不收）。"""
    parts = msg.get("parts")
    if not isinstance(parts, list):
        return ""
    out = []
    for one in parts:
        if not isinstance(one, dict):
            continue
        if str(one.get("kind") or "") not in ("text", ""):
            continue
        text = str(one.get("text") or "").strip()
        if text:
            out.append(text)
    return "\n".join(out).strip()


def _client_name(params: dict) -> str:
    """对面叫什么（只用于会话标题，**不参与任何判断**）。"""
    meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
    for key in ("client", "name", "agent"):
        text = str(meta.get(key) or "").strip()
        if text:
            return text[:60]
    return "A2A 客户端"
