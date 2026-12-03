"""频道：把人从钉钉 / 企业微信发来的话**交给小助理**，再把它的回答发回去。

**为什么是内核服务，不是插件**（四条判据，写在这里因为这是最容易被改坏的决定）：

    1. 生命周期 —— 频道要一直在线；插件后端只在被调用时有线程，长连接塞进去
       等于把它堵死；
    2. 凭据 —— 频道要 secret/token，而**造插件的正是小助理自己**。给它一条能写
       secret 的路，等于给模型生成的代码一把能冒充你说话的钥匙；
    3. 主动发起 —— IM 消息进来要**开一轮 agent**（不等人来调），插件没有
       「被叫醒」这条路；
    4. 善后 —— ``rt.scan()`` 会重载插件，reload 留孤儿线程与半个连接，没人停它。

于是 ``SERVICES`` 里**没有** channel 这一项（``selftest [14d]`` 断言）。频道从
``server.py`` 的路由起停，凭据只由人填。

一条消息的一生（全部在 :meth:`Manager.inbound` 里）：

    验签/解密 → 解析成统一形状 → 去重 → 「@ 才回」 → 一对话一会话 → 开票投递
    → （事件流里）双命中对账 → 把回答发回那个会话

**「@ 才回」的默认是拍板来的**：群里没人点它就不说话。钉钉的报文字段
``isInAtList`` 就是这条判据；企业微信自建应用收不到群消息（群要群机器人，
而群机器人只能发不能收），所以那条策略在那边不生效 —— 设置页里如实写着。
"""

from __future__ import annotations

import socket
import threading
import time
from collections import OrderedDict
from pathlib import Path

from . import bus as busmod
from . import config, dingtalk, router as routermod, state as statemod, wecom

SEEN_MAX = 4096          # 去重表：最近这么多条 msg_id（钉钉会重投，企微也会）
TOKEN_SKEW = 300.0       # access_token 提前 5 分钟换新的


class Manager:
    """两条频道的总管：收、发、状态、对账。**一个进程一个**。"""

    def __init__(self, runtime, hub, root: Path) -> None:
        self.rt = runtime
        self.hub = hub
        self.root = Path(root)
        self.router = routermod.Router(self.root)
        self.bus = busmod.Bus()
        self.states = {n: statemod.State(n) for n in config.NAMES}
        self.port = 0                      # 由 server 告诉它（为了显示回调地址）
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._tokens: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()
        self._queue = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._live = False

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

    def stop(self) -> None:
        self._stop.set()
        q, self._queue = self._queue, None
        if q is not None:
            try:
                self.rt.unsubscribe(q)
            except Exception:              # 停不掉一条订阅不该挡住退出
                pass
        self._live = False
        for st in self.states.values():
            if st.phase not in statemod.QUIET:
                st.stop()

    def apply(self) -> dict:
        """配置变了：按新配置把状态摆正，并顺手证明一次「凭据还对不对」。

        **不做「连接」这个动作**：两条频道都是别人打进来（回调），内核这一侧
        没有长连接可建。所以这里能做的只有两件事 —— 摆对档位、验一次凭据。
        验凭据是**真实的往返**（换 access_token），这是「已连接」唯一诚实的证据
        来源；没凭据就没证据，状态停在「连接中」。
        """
        self.start()
        cfg_all = config.load(self.root)
        for name, st in self.states.items():
            one = cfg_all.get(name) or {}
            ready = config.configured(name, one)
            enabled = bool(one.get("enabled"))
            if st.configure(ready, enabled):
                self.publish(name)
            if ready and enabled:
                threading.Thread(target=self._probe, args=(name,),
                                 name=f"aw-ch-probe-{name}", daemon=True).start()
        return self.status()

    def status(self) -> dict:
        cfg_all = config.load(self.root)
        out = {}
        for name, st in self.states.items():
            one = cfg_all.get(name) or {}
            d = st.as_dict()
            d.update({
                # 渠道名放 title，**别占 label** —— label 是状态字（未配置/已连接），
                # 覆盖它会让界面上那一行显示成「钉钉 · 还差 5 项」。
                "title": config.CHANNELS[name]["label"],
                "enabled": bool(one.get("enabled")),
                "at_only": bool(one.get("at_only", config.DEFAULT_AT_ONLY)),
                "pid": str(one.get("pid") or config.DEFAULT_PID),
                "configured": config.configured(name, one),
                "missing": config.missing(name, one),
                "callback": self.callback_url(name),
            })
            out[name] = d
        return out

    def publish(self, name: str) -> None:
        """状态变了喊一声。**一次变化一句话**，别把信号埋进轮询。"""
        try:
            # 发**完整的那一项**（label / configured / missing / callback 都在里面）：
            # 只发状态机的四个字段，界面就得自己拼 label、自己判 configured ——
            # 那是把「绑好没绑好」的判据抄到第二处，迟早点会漂。
            self.rt.publish("channel.state", source="system",
                            data=self.status().get(name) or {})
        except Exception:                  # 喊不出去不该影响收消息
            pass

    # ---------------------------------------------------------------- 凭据
    def callback_url(self, name: str) -> dict:
        """回调地址该填什么。**本机地址只是候选**，公网那个我们不知道。"""
        path = f"/api/channels/{name}/callback"
        port = self.port or 8777
        cands = []
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.2)
            try:
                s.connect(("8.8.8.8", 80))       # 不出包，只为拿到「默认路由那张网卡」
                ip = s.getsockname()[0]
            finally:
                s.close()
            if ip and not ip.startswith("127."):
                cands.append(f"http://{ip}:{port}{path}")
        except OSError:
            pass
        cands.append(f"http://127.0.0.1:{port}{path}")
        return {"path": path, "local": cands,
                "note": "钉钉/企业微信要能从公网 POST 进来；桌面端通常要先把本机"
                        "这个端口映射出去（内网穿透），再把穿透后的地址填到平台后台。"}

    def token(self, name: str) -> tuple[str, dict]:
        """取（或复用）access_token。**只在真需要发消息时才换**。"""
        with self._lock:
            hit = self._tokens.get(name)
            if hit and hit[1] > time.time():
                return hit[0], {"ok": True, "cached": True}
        one = config.get(self.root, name)
        if name == "dingtalk":
            tok, info = dingtalk.access_token(one.get("client_id", ""),
                                              one.get("client_secret", ""))
            ttl = float(info.get("expireIn") or 7000)
        else:
            tok, info = wecom.access_token(one.get("corp_id", ""), one.get("secret", ""))
            ttl = float(info.get("expires_in") or 7000)
        if tok:
            with self._lock:
                self._tokens[name] = (tok, time.time() + ttl - TOKEN_SKEW)
        return tok, info

    def _probe(self, name: str) -> None:
        """验一次凭据：换得到 token 就是「平台认你」，换不到就把原话摆出来。"""
        st = self.states[name]
        st.connecting()
        self.publish(name)
        tok, info = self.token(name)
        if tok:
            if st.ok():
                self.publish(name)
            return
        # 401 / 40001 这类是「凭据不对」，再试没用 —— 要人去改，所以单列一档
        errcode = int(info.get("errcode") or info.get("code") or 0)
        denied = int(info.get("http") or 0) in (400, 401, 403) or errcode in (40001, 40013,
                                                                             40014, 40056,
                                                                             60020)
        if st.fail(_say(info, "凭据验证失败"), info, denied=denied):
            self.publish(name)

    # ---------------------------------------------------------------- 入站
    def _seen_before(self, msg_id: str) -> bool:
        """这条消息见过没有。**平台会重投**（没及时回 200 就会），必须去重。"""
        if not msg_id:
            return False
        with self._lock:
            if msg_id in self._seen:
                return True
            self._seen[msg_id] = time.time()
            while len(self._seen) > SEEN_MAX:
                self._seen.popitem(last=False)
        return False

    def inbound(self, name: str, *, body: bytes = b"", query: dict | None = None,
                headers: dict | None = None) -> dict:
        """收一条回调。返回 ``{"status", "message", "http", "reply"}``。

        ``http`` 是**该回给平台的状态码**：200 = 收到（哪怕我们决定不回话）。
        平台只看这个 —— 回 500 它就会重投，重投就会变成十条一样的消息。
        """
        q = {str(k): str(v) for k, v in (query or {}).items()}
        one = config.get(self.root, name)
        if not config.configured(name, one):
            return {"status": "bad", "http": 400,
                    "message": f"{config.CHANNELS[name]['label']}还没配齐："
                               + "、".join(config.missing(name, one))}
        st = self.states[name]
        # **验签任何一步失败都不再往下走**：一个能让我们替它说话的人，代价太大。
        if name == "dingtalk":
            ok, why = dingtalk.verify(headers or q, one.get("aes_key", ""), body)
            if not ok:
                if st.fail(why, None, denied=True):
                    self.publish(name)
                return {"status": "bad", "http": 403, "message": why}
            try:
                payload = dingtalk.unwrap(_json(body))
                event = (dingtalk.decrypt_body(one["aes_key"], payload["__encrypted__"])
                         if "__encrypted__" in payload else payload)
            except (ValueError, UnicodeDecodeError) as exc:
                if st.fail(f"解不开这一条：{exc}", None, denied=True):
                    self.publish(name)
                return {"status": "bad", "http": 400, "message": f"解不开这一条：{exc}"}
            msg = dingtalk.parse(event)
        else:
            try:
                msg = wecom.parse_xml(body.decode("utf-8", "replace"),
                                     corp_id=one.get("corp_id", ""),
                                     aes_key=one.get("aes_key", ""),
                                     token=one.get("token", ""), query=q)
            except (wecom.BadCallback, ValueError, UnicodeDecodeError) as exc:
                if st.fail(str(exc), None, denied=True):
                    self.publish(name)
                return {"status": "bad", "http": 403, "message": str(exc)}
        if st.ok():
            self.publish(name)
        if not msg or not msg.get("msg_id"):
            return {"status": "ignored", "http": 200, "message": "不是消息（事件回执）"}
        if self._seen_before(msg["msg_id"]):
            return {"status": "ignored", "http": 200, "message": "重复投递，已忽略"}
        if msg.get("kind") == "room" and bool(one.get("at_only", config.DEFAULT_AT_ONLY)) \
                and not msg.get("at_me"):
            # 「@ 才回」：群里没点它就不说话。回 200 而不是回话 —— 沉默是一种回答。
            return {"status": "ignored", "http": 200, "message": "群里没 @ 它，按设置不回"}
        if not msg.get("text"):
            back = f"现在只认文字消息（这条是 {msg.get('msgtype') or '未知类型'}）。"
            self.send_back(name, msg, back)
            return {"status": "ok", "http": 200, "message": "非文本，已回一句说明",
                    "reply": back}
        return self._deliver(name, msg)

    def _deliver(self, name: str, msg: dict) -> dict:
        """把这一句交给小助理：一对话一会话，开票，投递。"""
        one = config.get(self.root, name)
        pid = str(one.get("pid") or config.DEFAULT_PID)
        key = routermod.peer_key(name, msg.get("kind") or "user", msg.get("peer_id") or "")
        if not key:
            return {"status": "bad", "http": 200, "message": "这条消息里没有会话 id"}
        title = routermod.title_for(config.CHANNELS[name]["label"],
                                    msg.get("display") or "", msg.get("kind") or "user")
        got = self.router.sid_for(self.hub, pid, key, title)
        if got.get("status") != "ok":
            why = got.get("message") or "拿不到会话"
            self.send_back(name, msg, f"这条没能送进去：{why}")
            return {"status": "bad", "http": 200, "message": why}
        ticket = self.bus.open(pid, key)
        ticket.extra = {"msg": msg, "channel": name}
        res = self.hub.send_turn(pid, msg["text"])
        if res.get("status") != "ok":
            why = res.get("message") or "送不进去"
            self.bus.cancel(ticket, why)
            self.send_back(name, msg, f"这条没能送进去：{why}")
            return {"status": "bad", "http": 200, "message": why}
        if res.get("turnId"):
            ticket.turn_id = str(res["turnId"])
        return {"status": "ok", "http": 200, "sid": got.get("sid", ""),
                "created": bool(got.get("created")),
                "message": "已交给小助理，回答会发回这个会话"}

    # ---------------------------------------------------------------- 对账
    def _loop(self) -> None:
        """事件订阅线程：喂票据、发回答、清超时。**唯一**的出口。"""
        while not self._stop.is_set():
            q = self._queue
            if q is None:
                return
            try:
                ev = q.get(timeout=0.5)
            except Exception:
                ev = None
            if ev:
                for ticket, data in self.bus.tell(ev):
                    self._reply(ticket, data)
            for dead in self.bus.expire():
                msg = dead.extra.get("msg") or {}
                if msg:
                    self.send_back(dead.extra.get("channel") or "", msg,
                                   f"这一句没等到结果（{dead.error}）。要不要再问一次？")

    def _reply(self, ticket, data: dict) -> None:
        msg = (ticket.extra or {}).get("msg") or {}
        channel = (ticket.extra or {}).get("channel") or ""
        if not msg:
            return
        self.send_back(channel, msg, compose(data))

    def send_back(self, name: str, msg: dict, text: str) -> dict:
        """把一句话发回那个会话。**失败就把平台原话写进日志**，不吞。

        钉钉：``sessionWebhook``（有有效期，只能回那个会话）；
        企业微信：主动推送（要先换 token）。
        """
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "message": "没有内容可发"}
        try:
            if name == "dingtalk":
                ok, info = dingtalk.send_via_webhook(msg.get("webhook") or "", text)
            elif name == "wecom":
                one = config.get(self.root, name)
                tok, inf = self.token(name)
                if not tok:
                    return {"ok": False, "message": _say(inf, "换不到 access_token"), "detail": inf}
                ok, info = wecom.send_text(tok, one.get("agent_id"),
                                           msg.get("peer_id") or "", text)
            else:
                return {"ok": False, "message": f"不认识这个频道：{name}"}
        except Exception as exc:            # 网络层炸了：原样记，不让它冒到线程外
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
        except Exception:
            pass
        return {"ok": bool(ok), "detail": info}

    # ---------------------------------------------------------------- 自检
    def test(self, name: str) -> dict:
        """验一次凭据（**本地回环**：只问平台「认不认我」，不真发消息给人的朋友）。"""
        one = config.get(self.root, name)
        if not config.configured(name, one):
            return {"ok": False, "message": "还没配齐：" + "、".join(config.missing(name, one))}
        with self._lock:
            self._tokens.pop(name, None)          # 强制真换一次，不吃缓存
        tok, info = self.token(name)
        st = self.states[name]
        if tok:
            st.ok()
            self.publish(name)
            return {"ok": True, "message": "平台认了这个凭据（换到了 access_token）",
                    "detail": info}
        denied = int(info.get("http") or 0) in (400, 401, 403)
        st.fail(_say(info, "凭据验证失败"), info, denied=denied)
        self.publish(name)
        return {"ok": False, "message": _say(info, "凭据验证失败"), "detail": info}


def _json(body: bytes) -> dict:
    """把 body 当 JSON 读（钉钉的推送是 JSON）。读不动就是一个错，不是崩。"""
    import json

    try:
        out = json.loads(body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"body 不是合法 JSON：{exc}") from None
    if not isinstance(out, dict):
        raise ValueError("body 不是一个 JSON 对象")
    return out


def _say(info: dict, prefix: str) -> str:
    """把平台原话拼成一句人话 —— **原样带上**，不挑字段（老口径）。"""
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
