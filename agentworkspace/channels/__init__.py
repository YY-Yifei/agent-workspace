"""频道：把人从**钉钉 / 个人微信**发来的话交给小助理，再把回答发回去。

**为什么是内核服务，不是插件**（四条判据，写在这里因为这是最容易被改坏的决定）：

    1. 生命周期 —— 频道要一直在线；插件后端只在被调用时有线程，长连接塞进去
       等于把它堵死；
    2. 凭据 —— 频道要 secret / 扫码得到的 token，而**造插件的正是小助理自己**。
       给它一条能写 secret 的路，等于给模型生成的代码一把能冒充你说话的钥匙；
    3. 主动发起 —— IM 消息进来要**开一轮 agent**（不等人来调），插件没有
       「被叫醒」这条路；
    4. 善后 —— ``rt.scan()`` 会重载插件，reload 留孤儿线程与半个连接，没人停它。

于是 ``SERVICES`` 里**没有** channel 这一项（``selftest [14d]`` 断言）。频道从这里
起停，凭据只由人填（``server.py`` 的路由，**没有**对应的工具）。

一条消息的一生：

    频道那条线程收到 → 解析成统一形状 → 去重 → 「@ 才回」→ 一对话一会话
    → 开票投递 →（事件流里）pid + turnId 双命中对账 → 把回答发回那个会话

**两条频道都是我们自己连出去的**（钉钉 Stream / 微信长轮询），所以这一层现在要管
「连」这件事：每条频道一个线程 + 退避重连 + 一个状态机。上一版的「等别人打进来」
（HTTP 回调 + 验签 + AES 解密）随用户那条纠正一起删掉了 —— 它要一个公网地址，
而桌面端没有。

**@ 才回**：钉钉有 ``isInAtList``，按拍板默认要 @；微信平台不给这个字段，
所以那边收到就回（设置页里如实写着）。
"""

from __future__ import annotations

import logging
import queue as queuemod
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Optional

from . import activity as activitymod
from . import base as basemod
from . import bus as busmod
from . import commands as commandsmod
from . import config, outbox as outboxmod, router as routermod, state as statemod
from .a2a import A2A
from .dingtalk import DingTalk
from .wechat import WeChat

SEEN_MAX = 4096          # 去重表：最近这么多条 msg_id（平台会重投）
BUSY_WAIT = 180.0        # 「上一轮还没结束」时最多等多久再送（秒）
BUSY_STEP = 5.0          # 每一小步等多久（等得到就立刻试）
RESTART_LIMIT = 3        # 一条频道反复起不来多少次之后停在退避（等人看）


def wechat_token_on_disk(state_dir: Path, name: str) -> bool:
    """``channels/<name>.json`` 里有没有 ``bot_token`` —— 扫过码的**唯一**证据。

    坏档 / 不存在都算「没扫过」（这与 ``WeChat._load_state`` 同一条判据：
    读不出来就当没登录，重新扫一次即可，不该因此崩）。
    """
    import json

    path = Path(state_dir) / f"{name}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(isinstance(data, dict) and str(data.get("bot_token") or "").strip())


def channel_class(name: str):
    """频道名 → 实现类。**唯一的这张表**（多一处就有一处会漂）。"""
    return {"dingtalk": DingTalk, "wechat": WeChat, "a2a": A2A}.get(name)


class Manager:
    """两条频道的总管：起停、收、发、状态、对账。**一个进程一个**。"""

    def __init__(self, runtime, hub, root: Path) -> None:
        self.rt = runtime
        self.hub = hub
        self.root = Path(root)
        self.router = routermod.Router(self.root)
        self.bus = busmod.Bus()
        self.states = {n: statemod.State(n) for n in config.NAMES}
        self.chans: Dict[str, basemod.Channel] = {}
        self._threads: Dict[str, threading.Thread] = {}
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()
        self._queue = None
        self._thread: Optional[threading.Thread] = None
        # 投递队列：频道读线程只做「去重 + 入队」，慢活（开会话 / 等上一轮 /
        # send_turn 最长 25 秒）在这里跑。原因见 ``_on_message`` 的注释。
        self._inbox: "queuemod.Queue" = queuemod.Queue()
        self._worker: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._live = False
        self.log = logging.getLogger("aw.channels")

    # ---------------------------------------------------------------- 起停
    def start(self) -> None:
        """装事件订阅（对账要在没人点的时候也能跑）。**幂等**。"""
        with self._lock:
            if self._live:
                return
            self._live = True
        self._queue = self.rt.subscribe()
        self._thread = threading.Thread(target=self._loop, name="aw-channels", daemon=True)
        self._thread.start()
        # 投递线程：钉钉 Stream 只等 3 秒的 ack，读线程一停平台就重投、
        # 重投多了直接断连。所以「送话给小助理」这件事不能占着读线程。
        self._worker = threading.Thread(target=self._deliver_loop,
                                        name="aw-channels-send", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._stop.set()
        for name in list(self.chans):
            self._stop_channel(name)
        q, self._queue = self._queue, None
        if q is not None:
            try:
                self.rt.unsubscribe(q)
            except Exception:              # 停不掉一条订阅不该挡住退出
                pass
        for t in (self._thread, self._worker):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(2.0)
        self._live = False

    # ---------------------------------------------------------------- 配置生效
    def apply(self) -> dict:
        """配置变了：按新配置把每条频道摆正（该起的起、该停的停）。

        **这里是唯一决定「连不连」的地方**。它必须能被反复调用（保存一次调一次）：
        已经在跑且配置没变的频道原地不动 —— 每次保存都把连接重建一遍，
        会把「改一下开关」变成「掉一次线」。
        """
        self.start()
        cfg_all = config.load(self.root)
        for name, st in self.states.items():
            one = cfg_all.get(name) or {}
            enabled = bool(one.get("enabled"))
            ready = config.configured(name, one)
            if not (enabled and ready):
                self._stop_channel(name)
                if st.configure(ready, enabled, need_login=self._needs_login(name)):
                    self.publish(name)
                continue
            ch = self.chans.get(name)
            if ch is not None and self._alive(name):
                continue                       # 已经在跑，别动它
            self._start_channel(name, one)
        return self.status()

    def _needs_login(self, name: str) -> bool:
        """扫码类频道、且还没扫过 → 它该显示「待扫码」而不是「未配置」。

        判据只有一条：**盘上有没有 token**（``channels/<name>.json`` 里的
        ``bot_token``）。已经在跑的实例优先用自己的内存值 —— 那个比盘新。
        """
        if not config.has_login(name):
            return False
        ch = self.chans.get(name)
        if ch is not None:
            return not bool(getattr(ch, "ready", False))
        return not wechat_token_on_disk(self._state_dir(), name)

    def _state_dir(self) -> Path:
        return self.root / "channels"

    def _alive(self, name: str) -> bool:
        t = self._threads.get(name)
        return bool(t and t.is_alive())

    def _start_channel(self, name: str, one: dict) -> None:
        """起一条频道：造实例 → 起线程 → 线程里 ``run()``，退出后按退避重来。"""
        cls = channel_class(name)
        if cls is None:
            return
        opts = dict(one)
        opts["_state_dir"] = str(self._state_dir())
        opts["_data_dir"] = str(self.root)      # A2A 的卡片/状态文件要用工作区根
        ch = cls(name, opts,
                 on_message=lambda msg, n=name: self._on_message(n, msg),
                 on_state=lambda kind, error="", detail=None, n=name:
                     self._on_state(n, kind, error, detail))
        self.chans[name] = ch
        st = self.states[name]
        st.start(True, True, need_login=self._needs_login(name))
        self.publish(name)
        t = threading.Thread(target=self._supervise, args=(name, ch),
                             name=f"aw-ch-{name}", daemon=True)
        self._threads[name] = t
        t.start()

    def _supervise(self, name: str, ch: basemod.Channel) -> None:
        """看住一条频道：``run()`` 正常退出就不再重来，异常则退避后重连。"""
        st = self.states[name]
        tries = 0
        while not self._stop.is_set() and self.chans.get(name) is ch:
            try:
                ch.run()
                break                          # run() 自己决定什么时候返回
            except Exception as exc:           # noqa: BLE001 - 一条频道死了不该拖垮别的
                tries += 1
                ch.log.warning("频道 %s 退出（第 %d 次）：%s", name, tries, exc)
                if tries > RESTART_LIMIT:
                    st.fail(f"连续 {tries} 次起不来：{exc}")
                    self.publish(name)
                    break
                st.fail(f"连接断了：{exc}")
                self.publish(name)
                wait = statemod.backoff_for(tries)
                if self._stop.wait(wait):
                    break

    def _stop_channel(self, name: str) -> None:
        ch = self.chans.pop(name, None)
        self._threads.pop(name, None)
        if ch is None:
            return
        try:
            ch.stop()
        except Exception:                      # noqa: BLE001
            pass

    # ---------------------------------------------------------------- 状态
    def _on_state(self, name: str, kind: str, error: str = "", detail=None) -> None:
        """频道报来的一次状态（**事实**）→ 状态机（**判断**）。"""
        st = self.states.get(name)
        if st is None:
            return
        if kind == "online":
            changed = st.ok()
        elif kind == "denied":
            changed = st.fail(error or "凭据被拒绝", detail, denied=True)
        elif kind == "login":
            # 这一类报的是**进度**（正在拿码 / 请用微信扫码 / 等待扫码），不是错。
            changed = st.need_login(note=error)
        elif kind == "expired":
            changed = st.expired(note=error)
        elif kind == "alive":
            # 长连接的活证据（收到字节）：**只刷新鲜度**，不推相位 ——
            # 见 state.State.alive 的注释。
            changed = st.alive()
        else:
            changed = st.fail(error or "连接失败", detail)
        if changed:
            self.publish(name)

    def status(self) -> dict:
        cfg_all = config.load(self.root)
        out = {}
        for name, st in self.states.items():
            one = cfg_all.get(name) or {}
            d = st.as_dict()
            ch = self.chans.get(name)
            d.update({
                # 渠道名放 title，**别占 label** —— label 是状态字（未配置/已连接）。
                # 第68轮踩过：覆盖它会让界面上那一行显示成「钉钉 · 还差 5 项」。
                "title": config.CHANNELS[name]["label"],
                "enabled": bool(one.get("enabled")),
                "at_only": bool(one.get("at_only", config.DEFAULT_AT_ONLY)),
                # 卡片这条路：**支持的频道才有**（微信没有卡片这条路）。
                # 只报「开没开卡片」—— 「投放后收尾」「先投一张处理中」是 card 模式
                # 的一部分、不是设置（第80轮用户拍板），所以一个开关值都不下发。
                "supports_card": config.supports_card(name),
                "card_mode": bool(one.get("card_mode")) if config.supports_card(name)
                else False,
                "pid": str(one.get("pid") or config.DEFAULT_PID),
                "configured": config.configured(name, one),
                "missing": config.missing(name, one),
                "login": bool(config.has_login(name)),
                "bound": bool(getattr(ch, "ready", False)) if ch is not None
                else not self._needs_login(name),
                "running": self._alive(name),
                # 一句话的**运行时事实**（A2A 是「监听在哪 + 注册上没」）。
                # 只有真的有话要说的频道才给，其余是空串 —— 界面据此藏那一行。
                "info": (ch.describe() if hasattr(ch, "describe") else "")
                if ch is not None else "",
                "qr": bool(getattr(ch, "qr_png", lambda: b"")()) if ch is not None else False,
            })
            out[name] = d
        return out

    def publish(self, name: str) -> None:
        """状态变了喊一声。**一次变化一句话**，别把信号埋进轮询。"""
        try:
            # 发**完整的那一项**（label / configured / missing 都在里面）：只发状态机的
            # 四个字段，界面就得自己拼 label、自己判 configured —— 那是把「绑好没绑好」
            # 的判据抄到第二处，迟早点会漂。
            self.rt.publish("channel.state", source="system",
                            data=self.status().get(name) or {})
        except Exception:                  # 喊不出去不该影响收消息
            pass

    # ---------------------------------------------------------------- 扫码
    def login(self, name: str) -> dict:
        """开始一次扫码（**微信专用**）：拿码 → 落 PNG → 后台等确认。

        立刻返回：设置页要点一下按钮就看见图，不能在请求里等三分钟。
        """
        if not config.has_login(name):
            return {"ok": False, "message": f"{name} 不需要扫码，填凭据就行"}
        self.start()
        ch = self.chans.get(name)
        if ch is None or not isinstance(ch, WeChat):
            one = config.get(self.root, name)
            opts = dict(one)
            opts["_state_dir"] = str(self._state_dir())
            opts["_data_dir"] = str(self.root)
            ch = WeChat(name, opts,
                        on_message=lambda msg, n=name: self._on_message(n, msg),
                        on_state=lambda kind, error="", detail=None, n=name:
                            self._on_state(n, kind, error, detail))
            self.chans[name] = ch
        st = self.states[name]
        st.need_login(note="正在拿二维码…")
        self.publish(name)

        def _work() -> None:
            # **兜底必须有**：`WeChat.login()` 只捕 HttpError。任何别的异常都会让
            # 这条后台线程静默死掉，而上面那句 note 早就推进去了 —— 界面上就是
            # 一句永不消失的「正在拿二维码…」（第75轮症状的第二条入口）。
            # 线程里出的事，必须落回状态机：人要知道出了什么，而不是看一句僵住的进度。
            try:
                ok = ch.login()
            except Exception as exc:           # noqa: BLE001
                st.fail(f"扫码时出错：{type(exc).__name__}: {exc}")
                self.publish(name)
                return
            if ok:
                # 扫上了：立刻把它当成「启用 + 开跑」，人不用再点一次保存。
                try:
                    config.save(self.root, name, {"enabled": True})
                except Exception:              # noqa: BLE001
                    pass
                self.apply()

        threading.Thread(target=_work, name=f"aw-ch-{name}-login", daemon=True).start()
        return {"ok": True, "message": "正在拿二维码…"}

    def qr_png(self, name: str) -> bytes:
        """设置页那张二维码图（没有就是空字节）。"""
        ch = self.chans.get(name)
        if isinstance(ch, WeChat):
            return ch.qr_png()
        return b""

    # ---------------------------------------------------------------- 入站
    def _seen_before(self, msg_id: str) -> bool:
        """这条消息见过没有。**平台会重投**，必须去重。"""
        if not msg_id:
            return False
        with self._lock:
            if msg_id in self._seen:
                return True
            self._seen[msg_id] = time.time()
            while len(self._seen) > SEEN_MAX:
                self._seen.popitem(last=False)
        return False

    def _on_message(self, name: str, msg: dict) -> None:
        """频道叫我们：一条消息到了（**已经在频道那条线程上**，所以要快）。

        **这里只去重 + 入队。** 投递是慢活：要开会话、要等上一轮、``send_turn``
        自己有 20+5 秒的上限。原来它就跑在这条线程上 —— 而本模块的 docstring
        一直写着「读循环只做解析 + ack + 入队」。钉钉只等 3 秒的 ack，读线程被
        占住时平台会重投（去重挡得住）再断连（挡不住）。所以照文档说的做。
        """
        st = self.states.get(name)
        if st is not None and st.ok():
            self.publish(name)
        if self._seen_before(str(msg.get("msg_id") or "")):
            return
        if self._stop.is_set():
            return
        self._inbox.put((name, msg))

    def _deliver_loop(self) -> None:
        """投递线程：一条一条来（**顺序就是消息到达的顺序**）。"""
        while not self._stop.is_set():
            try:
                name, msg = self._inbox.get(timeout=0.5)
            except queuemod.Empty:
                continue
            try:
                self._work(name, msg)
            except Exception as exc:          # noqa: BLE001 - 一条坏消息不该停掉队列
                self.log.warning("投递失败：%s", exc)
            finally:
                self._inbox.task_done()

    def _work(self, name: str, msg: dict) -> None:
        if not basemod.msg_text(msg):
            self.send_back(name, msg,
                           f"现在只认文字消息（这条是 {msg.get('msgtype') or '它看不懂的类型'}）。")
            return
        # **命令在这里就掉头**：不进队列、不开票、不叫小助理。理由三条见
        # ``channels/commands.py`` 开头。不认识的 ``/foo`` 会 parse 出 ``None``，
        # 于是照常走 ``_deliver`` —— 宁可交给模型，也不静默吞掉一句话。
        cmd = commandsmod.parse(msg.get("text") or "")
        if cmd is not None:
            self._run_command(name, msg, cmd)
            return
        self._deliver(name, msg)

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """等投递队列清空（门用它把「异步」变成「确定的」）。"""
        deadline = time.time() + max(0.0, timeout)
        while True:
            if not getattr(self._inbox, "unfinished_tasks", 0):
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.02)

    def _identity(self, name: str, msg: dict) -> dict:
        """这条消息属于哪个程序 / 哪个对话 / 那个对话该叫什么。

        **``_deliver`` 与 ``_command`` 共用这一处**：两边各算一遍 pid / key / title，
        迟早会有一边改、另一边忘（第69轮 `state.configure` 的判序就是这么漂的）。
        """
        one = config.get(self.root, name)
        pid = str(one.get("pid") or config.DEFAULT_PID)
        key = routermod.peer_key(name, msg.get("kind") or "user", msg.get("peer_id") or "")
        title = routermod.title_for(config.CHANNELS[name]["label"],
                                    msg.get("display") or "", msg.get("kind") or "user")
        return {"pid": pid, "key": key, "title": title}

    def _run_command(self, name: str, msg: dict, cmd: dict) -> dict:
        """一条命令：**就地做掉，再把结果发回那个会话**。

        **不投递** —— 命令不走 ``_deliver``，一分钟也不进小助理。见 ``commands.py``。
        """
        who = self._identity(name, msg)
        if not who["key"]:
            self.send_back(name, msg, "这条消息里没有会话 id，做不了。")
            return {"status": "bad", "message": "没有会话 id"}
        if cmd.get("name") == commandsmod.HELP:
            self.send_back(name, msg, commandsmod.help_text())
            return {"status": "ok", "message": "已回命令清单"}
        return self._new_session(name, msg, who, str(cmd.get("arg") or ""))

    def _new_session(self, name: str, msg: dict, who: dict, arg: str) -> dict:
        """``/new``：这个对话换一个新会话。**只有真开了才改映射**。

        忙时**不排队**：换话题是一个开关，等它三分钟 ≠ 得到它。而且这一句必须
        当场说清「没换成功」—— 否则人会以为已经在聊新话题，接着把新事说给旧历史。
        （这与「连发两句提问要排队」不同：那两句都要答案，这是一个动作。）
        """
        title = commandsmod.new_title(who["title"], arg)
        r = self.hub.new_session(who["pid"], title)
        st = str(r.get("status") or "")
        if st != "ok":
            why = str(r.get("message") or "").strip()
            if st == "busy":
                self.send_back(name, msg,
                               f"小助理还在答上一条（{why or '这一轮还没跑完'}），"
                               f"等它答完再发 /new。")
            elif st == "missing":
                self.send_back(name, msg, f"开不了新会话：{why or '这个程序还没连上'}")
            else:
                self.send_back(name, msg, f"没能开新会话：{why or st or '不知道原因'}")
            self.log.warning("/new 没成：%s（%s）", who["key"], why or st)
            return {"status": "bad", "message": why or st}
        sid = str(r.get("sid") or "")
        if not sid:
            self.send_back(name, msg, "没能开新会话：平台没回会话号。")
            return {"status": "bad", "message": "没有 sid"}
        real = str(r.get("title") or "") or title
        # 只有真开了才绑：绑在一个不存在的 sid 上，下一句就会「切不过去 → 又开一个」，
        # 会话列表里会长出两倍的垃圾（第67轮 sid_for 那条判据同一件事）。
        self.router.bind(who["key"], sid, real)
        self.log.info("IM 换会话：%s → %s（%s）", who["key"], sid, real)
        self.send_back(name, msg,
                       f"好，换到新会话「{real}」了。"
                       f"刚才那个还在工作台上，随时能切回去。")
        return {"status": "ok", "sid": sid, "title": real}

    def _deliver(self, name: str, msg: dict) -> dict:
        """把这一句交给小助理：一对话一会话，开票，投递。"""
        who = self._identity(name, msg)
        if not who["key"]:
            return {"status": "bad", "message": "这条消息里没有会话 id"}
        pid, key, title = who["pid"], who["key"], who["title"]
        got = self.router.sid_for(self.hub, pid, key, title)
        if got.get("status") != "ok":
            why = got.get("message") or "拿不到会话"
            self.send_back(name, msg, f"这条没能送进去：{why}")
            return {"status": "bad", "message": why}
        ticket = self.bus.open(pid, key)
        ticket.extra = {"msg": msg, "channel": name}
        # **先给一声「收到了」**：AI 卡片投出去天生是流式态（钉钉里显示「处理中」），
        # 两三秒内人就有反馈；等回答生成完，``send_card`` 再把同一张卡盖成正文。
        # 不支持的频道什么也不做（微信 / 文字模式），照常等最终回答。
        self.progress(name, msg)
        res = self._send_with_retry(pid, msg["text"], msg.get("images"))
        if res.get("status") != "ok":
            why = res.get("message") or "送不进去"
            self.bus.cancel(ticket, why)
            self.send_back(name, msg, f"这条没能送进去：{why}")
            return {"status": "bad", "message": why}
        # **不覆盖事件流已经绑好的**：``turn.started`` 是从平台真真过来的事实，
        # 比这里「送进去时顺手带回的名字」更可信。原来无条件写，等于把一条
        # 正确的绑定冲掉（第70轮就是这样把票钉死在上一轮上的）。
        if res.get("turnId") and not ticket.turn_id:
            ticket.turn_id = str(res["turnId"])
        return {"status": "ok", "sid": got.get("sid", ""),
                "created": bool(got.get("created")),
                "message": "已交给小助理，回答会发回这个会话"}

    def _send_with_retry(self, pid: str, text: str,
                         images: Optional[list] = None) -> dict:
        """投递；「上一轮还没结束」就**等一等再送**，而不是立刻回一句拒绝。

        判据：人在 IM 里连发两句是常态，而小助理一轮可能跑几十秒。原来的行为是
        立刻回一句「上一轮还没结束」—— 那句系统提示会把第二条真正的问题淹掉。
        等有上限（``BUSY_WAIT``），等不到才如实说；而且这里已经不在频道读线程上，
        所以等得起。
        """
        res = self.hub.send_turn(pid, text, images=images or None)
        waited = 0.0
        while str(res.get("status") or "") == "busy" and waited < BUSY_WAIT:
            step = min(BUSY_STEP, BUSY_WAIT - waited)
            idle = getattr(self.hub, "wait_idle", None)
            if idle is None or not idle(pid, step):
                time.sleep(step)
            waited += step
            res = self.hub.send_turn(pid, text, images=images or None)
        return res

    # ---------------------------------------------------------------- 对账
    def _loop(self) -> None:
        """事件订阅线程：喂票据、发回答、清超时。**唯一**的出口。"""
        while not self._stop.is_set():
            q = self._queue
            if q is None:
                return
            try:
                ev = q.get(timeout=0.5)
            except Exception:                  # noqa: BLE001
                ev = None
            if ev:
                for ticket, data in self.bus.tell(ev):
                    self._reply(ticket, data)
                self._note_activity(ev)
            for dead in self.bus.expire():
                msg = dead.extra.get("msg") or {}
                if not msg:
                    continue
                name = dead.extra.get("channel") or ""
                # **状态位先说话**（第81轮用户拍板）：卡片正在转，就让那张卡自己
                # 结束（收尾 + isError），不再往对话里塞一句「没等到结果，要不要
                # 再问一次」。只有**没有状态位**的地方才退回一句话 —— 那里不发，
                # 人就永远不知道这一句怎么了。
                said = self.send_status(name, msg, error=True)
                if not said.get("ok"):
                    self.send_back(name, msg, f"这一句没有回来：{dead.error}。")

    def _note_activity(self, ev: dict) -> None:
        """把事件流里的一帧变成「那个 task 的一句进展」。

        **只对还有票在等的 pid 做**：票在 = 这条 IM 消息还没结算。页面自己发起的
        那一轮没有票，于是这里什么都不做 —— 面板本来就把过程画在对话里，不需要
        第二份。

        判据分两层，谁都不越界：事件怎么翻译成一句话是 ``activity.line``（纯函数，
        可断言）；这一句写给谁，只有这一层知道（票据 + 频道）。频道只收到
        ``note(msg, 一句话)`` —— 它不认识事件，也不该认识。
        """
        line = activitymod.line(ev)
        if not line:
            return
        pid = str(ev.get("pid") or "")
        if not pid:
            return
        for ticket in self.bus.pending():
            if ticket.pid != pid:
                continue
            extra = ticket.extra or {}
            ch = self.chans.get(extra.get("channel") or "")
            note = getattr(ch, "note", None)
            if note is None:
                continue
            try:
                note(extra.get("msg") or {}, line)
            except Exception as exc:           # noqa: BLE001 - 进展写不进去不该影响对账
                self.log.warning("进展没写进去（%s）：%s", pid, exc)

    def _reply(self, ticket, data: dict) -> None:
        """结算一张票：先发文字，再发它点名的文件。

        **顺序是刻意的**：正文在前、附件在后。一条只有图的答复没有上下文，
        而「这是什么」通常就写在正文里；反过来的话，人先看到一张图、再看到解释，
        得自己把两者接上。
        """
        msg = (ticket.extra or {}).get("msg") or {}
        channel = (ticket.extra or {}).get("channel") or ""
        if not msg:
            return
        text, refs = outboxmod.parse(compose(data))
        items, notes = outboxmod.plan(refs, [self._files_root()], self._files_root())
        body = "\n".join(x for x in [text.strip(), *notes] if x).strip()
        if body:
            self.send_back(channel, msg, body)
        elif msg.get("_card_track"):
            # 「处理中」那张卡已经投出去了，这一轮却没有正文：也得收尾，
            # 否则它在钉钉里永远转圈（比一句「没有输出」糟得多）。
            self.send_back(channel, msg, "（这一轮没有输出）")
        for item in items:
            self.send_media(channel, msg, item)

    def _files_root(self) -> Path:
        """小助理能往外发的文件根目录 = 它自己的工作区（``<root>/workspace``）。

        判据是**谁能写谁就能发**：它的 shell 与写文件的工具都在这个目录里跑，
        于是「正文里点名的那个文件」也只该在这个目录之内。放开到整台机器等于
        让一句话就能把 ``~/.ssh`` 发出去。
        """
        return Path(self.root) / "workspace"

    def send_media(self, name: str, msg: dict, item: dict) -> dict:
        """把一个附件发回那个会话。**失败不静默**：进日志 + 发一条状态事件。"""
        ch = self.chans.get(name)
        if ch is None:
            return {"ok": False, "message": f"这个频道没在跑：{name}"}
        try:
            ok, info = ch.send_media(msg, item)
        except Exception as exc:               # noqa: BLE001 - 不许冒到对账线程外
            ok, info = False, {"error": f"{type(exc).__name__}: {exc}"}
        if not ok:
            self.log.warning("附件没发出去（%s：%s）：%s", name, item.get("name"), info)
        try:
            self.rt.publish("channel.sent", source="system",
                            data={"channel": name, "ok": bool(ok),
                                  "media": str(item.get("name") or ""),
                                  "detail": info})
        except Exception:                      # noqa: BLE001
            pass
        return {"ok": bool(ok), "detail": info}

    def progress(self, name: str, msg: dict) -> dict:
        """先给对方一张「处理中」（**只有支持的频道才做**）。失败不算错。

        它是一次**尽力而为的提示**：投不出去，回答那条路照常走（那时 ``send_card``
        没有 track、自己新建一张卡）。所以这里只记日志，不改频道状态 ——
        把一句「处理中没投出去」写成频道故障，会让人去查一个不存在的连接问题。
        """
        ch = self.chans.get(name)
        if ch is None:
            return {"ok": False, "message": f"这个频道没在跑：{name}"}
        try:
            ok, info = ch.send_progress(msg)
        except Exception as exc:               # noqa: BLE001 - 提示失败不该冒到投递线程外
            self.log.warning("处理中没投出去（%s）：%s", name, exc)
            return {"ok": False, "detail": {"error": f"{type(exc).__name__}: {exc}"}}
        if not ok and not str(info.get("skipped") or ""):
            self.log.warning("处理中没投出去（%s）：%s", name, info)
        return {"ok": bool(ok), "detail": info}

    def send_status(self, name: str, msg: dict, *, error: bool = True) -> dict:
        """在频道自己的**状态位**上收尾（AI 卡片）—— **不另发一条消息**。

        第81轮用户拍板：超时那句话术不要了，「因为卡片已经有状态了」。判据是
        「有没有状态位」：有（卡片正在转）就让卡自己结束；没有（文字模式 / 微信 /
        占位卡没投出去）才退回一句话 —— 那种地方不发，人就永远等不到任何回应。

        失败**不改频道状态**：一次卡片收尾被拒不是连接故障，与 ``progress`` 同理。
        ``skipped`` 也不算失败（那只是「这条频道没有状态位」）。
        """
        ch = self.chans.get(name)
        if ch is None:
            return {"ok": False, "message": f"这个频道没在跑：{name}"}
        try:
            ok, info = ch.send_status(msg, error=error)
        except Exception as exc:           # noqa: BLE001 - 不许冒到对账线程外
            ok, info = False, {"error": f"{type(exc).__name__}: {exc}"}
        if not ok and not str(info.get("skipped") or ""):
            self.log.warning("状态没在卡片上收掉（%s）：%s", name, info)
        try:
            self.rt.publish("channel.sent", source="system",
                            data={"channel": name, "ok": bool(ok),
                                  "state": "error" if error else "settled",
                                  "detail": info})
        except Exception:                  # noqa: BLE001
            pass
        return {"ok": bool(ok), "detail": info}

    def send_back(self, name: str, msg: dict, text: str) -> dict:
        """把一句话发回那个会话。**失败就把平台原话写进日志**，不吞。"""
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "message": "没有内容可发"}
        ch = self.chans.get(name)
        if ch is None:
            return {"ok": False, "message": f"这个频道没在跑：{name}"}
        try:
            ok, info = ch.send_text(msg, text)
        except Exception as exc:               # 网络层炸了：原样记，不让它冒到线程外
            ok, info = False, {"error": f"{type(exc).__name__}: {exc}"}
        if ok:
            if self.states.get(name) and self.states[name].ok():
                self.publish(name)
        else:
            st = self.states.get(name)
            if st and st.fail(_say(info, "发不出去"), info):
                self.publish(name)
        try:
            self.rt.publish("channel.sent", source="system",
                            data={"channel": name, "ok": bool(ok), "detail": info})
        except Exception:                      # noqa: BLE001
            pass
        return {"ok": bool(ok), "detail": info}

    # ---------------------------------------------------------------- 自检
    def test(self, name: str) -> dict:
        """验一次（**本地回环**：只问平台「认不认我」，不真发消息给人的朋友）。

        钉钉 —— 换一个 Stream 接入点（``open connection``）：拿得到 endpoint+ticket
                 就是「它认这两个值」；
        微信 —— 打一次 ``getupdates``：返回 ``ret == 0`` 就是「token 还有效」。
        """
        one = config.get(self.root, name)
        if not config.configured(name, one):
            return {"ok": False,
                    "message": "还没配齐：" + "、".join(config.missing(name, one))}
        ch = self.chans.get(name)
        if ch is None:
            cls = channel_class(name)
            opts = dict(one)
            opts["_state_dir"] = str(self._state_dir())
            ch = cls(name, opts) if cls else None
        if ch is None:
            return {"ok": False, "message": f"没有这个频道：{name}"}
        try:
            if name == "dingtalk":
                conn = ch.open_connection()     # type: ignore[attr-defined]
                out = {"ok": True,
                       "message": "平台认了这个 Client ID / Secret（拿到了 Stream 接入点）",
                       "detail": {"endpoint": conn.get("endpoint")}}
            else:
                out = ch.test()                 # type: ignore[attr-defined]
        except Exception as exc:               # noqa: BLE001
            out = {"ok": False, "message": f"平台拒绝了：{exc}",
                   "detail": {"error": f"{type(exc).__name__}: {exc}"}}
        if name == "a2a":
            # 注册状态由注册器说话：一次「验一下」不该把一个正在退避重试的频道
            # 推成 green，也不该把「registry 临时连不上」记成频道挂了。
            return out
        st = self.states[name]
        if out.get("ok"):
            st.ok()
        else:
            st.fail(_say(out, "验不过"), out.get("detail"),
                    denied=bool(out.get("denied")))
        self.publish(name)
        return out


def _say(info: dict, prefix: str) -> str:
    """把平台原话拼成一句人话 —— **原样带上**，不挑字段（“原样透传”那条口径）。"""
    if not isinstance(info, dict):
        return f"{prefix}：{info}"
    bits = [str(info.get(k)) for k in ("errmsg", "message", "error") if info.get(k)]
    code = info.get("errcode") if info.get("errcode") is not None else info.get("code")
    tail = f"（{code}）" if code not in (None, "", 0) else ""
    return f"{prefix}：{'；'.join(bits)}{tail}" if bits else f"{prefix}{tail}"


def compose(data: dict) -> str:
    """一轮的结果 → 要发到 IM 里的一句话。**纯函数**，所以形状可以被门断言。

    口径照那条老判据：不挑字段、不拼接、不改写 —— 失败就把协议给的那个对象
    原样（JSON）发出去；成功就是模型说的话。
    """
    import json

    status = str((data or {}).get("status") or "")
    text = str((data or {}).get("text") or "").strip()
    if (data or {}).get("retracted"):
        return "（这一轮被取消了，回答没有发出来。）"
    if status in ("completed", "") and text:
        return text
    err = (data or {}).get("error")
    if err is not None:
        return "这一轮没能完成。服务端给的原文：\n" + json.dumps(
            err, ensure_ascii=False, indent=2, default=str)
    if not text:
        return f"这一轮完成了，但没有文字回复（status={status or '未知'}）。"
    return text
