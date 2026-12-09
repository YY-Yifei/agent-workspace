"""验收：一个人能在不看代码的前提下，独立地把每一层跑一遍。

这一版多了一组断言：**上下文隔离**。它不是「提示词写得好不好」，而是
「一个程序的智能体到底拿不到什么」—— 所以它验的是 Link 真的声明了什么。
"""

from __future__ import annotations

import ast
import asyncio
import enum
import inspect
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Literal, Optional
from urllib.request import Request, urlopen

from . import fixtures, kernel, server, toolbox
from .link import FALLBACK_PLUGIN, Hub, Link
from .server import App, serve

WS = Path(__file__).resolve().parent.parent / "workspace"
ok = 0
bad = 0
skipped = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok, bad
    if cond:
        ok += 1
        print(f"  ok  {name}")
    else:
        bad += 1
        print(f"  !!  {name}   {detail}")


def skip(name: str, why: str) -> None:
    """这一条**判不了**：既不算通过、也不算失败，把原因说出来。

    跳过与通过不是一回事：通过是「验过，是对的」，跳过是「这份安装里没有可判的
    东西」。两者混成一件事，用户看到的绿就有一半是假的 —— 所以跳过单独计数，
    并且出现在结尾那行摘要里。
    """
    global skipped
    skipped += 1
    print(f"  --  {name}   （跳过：{why}）", flush=True)


def web_local_refs(webdir: Path) -> list[str]:
    """``index.html`` 引的**本地**静态资源，映射成 ``web/`` 下的文件名。

    只认 ``/名字.ext`` 与 ``/web/名字.ext`` 这两种简单形态（名字里不含变量）：
    模板串里 ``/plugin/<pid>/`` 那种不是静态资源，跟着判会得到一条假红。
    """
    idx = webdir / "index.html"
    if not idx.is_file():
        return []
    pat = re.compile(r'(?:src|href)="/(?:web/)?([A-Za-z0-9_.-]+\.(?:js|css|html|ico))"')
    return sorted(set(pat.findall(idx.read_text(encoding="utf-8"))))


def get(base: str, path: str) -> tuple[int, bytes, dict]:
    req = Request(base + path)
    try:
        with urlopen(req, timeout=10) as r:
            return r.status, r.read(), dict(r.headers)
    except Exception as exc:                     # HTTPError 也是响应
        code = getattr(exc, "code", 0)
        body = getattr(exc, "read", lambda: b"")()
        return code, body, {}


def post(base: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body or {}).encode("utf-8")
    req = Request(base + path, data=data, headers={"content-type": "application/json"},
                  method="POST")
    try:
        with urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as exc:
        payload = getattr(exc, "read", lambda: b"")()
        try:
            return json.loads(payload.decode("utf-8"))
        except Exception:
            return {"status": "error", "text": str(exc)}


def sse_collect(base: str, want: int, out: list, stop: threading.Event) -> None:
    try:
        with urlopen(base + "/api/events", timeout=30) as r:
            for raw in r:
                if stop.is_set() or len(out) >= want:
                    return
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("data:"):
                    out.append(json.loads(line[5:].strip()))
    except Exception:
        return


def _raw_get(base: str, path: str) -> tuple[int, dict]:
    """一次**不跟随重定向**的 GET —— 302 本身就是要验的东西。"""
    import http.client
    from urllib.parse import urlsplit

    u = urlsplit(base)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    try:
        c.request("GET", path)
        r = c.getresponse()
        r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}
    finally:
        c.close()


def _fixture_note() -> None:
    """工作台里缺了程序时，先把话说在明处。

    这些断言验的是「内核 × 真实程序」的对接（pomodoro 的 4 个能力、memo 的原生窗口）。
    工作台里没有那些程序，它们必然失败 —— 那是**数据缺失**，不是代码坏了。
    把这两件事混在一个「失败」里，下一次真出问题就没人分得清。
    """
    need = ("pomodoro", "memo")
    gone = [p for p in need if not (WS / "plugins" / p).is_dir()]
    if gone:
        print(f"[注意] 工作台里没有 {', '.join(gone)} 这些程序；"
              f"与它们有关的断言会失败 —— 那是工作台数据缺失，不是本轮改坏的。",
              flush=True)
        pdir = WS / "plugins"
        # plugins/ 本身不在时也要如实说出来 —— 那正是这条提示想覆盖的情况，
        # 原来无条件 iterdir() 会先抛 FileNotFoundError，把整个自检掀翻
        here = sorted(x.name for x in pdir.iterdir() if x.is_dir()) if pdir.is_dir() else None
        print(f"       要恢复：从 workspace/.backup/ 拷回，或让小助理重造。"
              f"（当前 plugins/：{here if here is not None else '连 plugins/ 都没有'}）",
              flush=True)


def _relax_stdout() -> None:
    """让控制台编不出的字符**退化成问号**，而不是把整场自检掀翻。

    为什么这条要单独存在：Windows 默认控制台是 GBK，而某条断言的名字里带着
    ``✗``（D10l 那条在说「全 ✗ 必须退出 1」）。GBK 编不出这个记号 → ``print``
    抛 ``UnicodeEncodeError`` → 整场自检跑到一半以 traceback 收场、退出码 1。
    人看到的是「自检失败」，而真相可能是全绿 —— **门自己把绿说成了红**。

    只放宽 ``errors``、不动 ``encoding``：GBK 控制台上中文照旧可读，编不出的记号
    变 ``?``；退出码仍由 ``bad`` 决定，一个字也不美化。UTF-8 控制台上什么都不变。
    """
    out = sys.stdout
    if hasattr(out, "reconfigure"):
        try:
            out.reconfigure(errors="replace")
        except (ValueError, OSError):       # 有些哑管道/重定向不支持，静默放过
            pass


def _quiet_a2a(ws: Path) -> None:
    """把夹具工作台里的 A2A 显式关掉（``[14g]`` 自己用开启的那一份去验）。

    A2A 的默认是**开**（用户拍板：启动即注册）。但「跑一遍 selftest」不该变成
    「在你这台机器上开一个监听端口、还去连 127.0.0.1:8000」—— 测试的最小副作用
    就是没有副作用。所以夹具里把它写死成关，判据本身在 [14g] 里单独验。
    """
    import json as _json

    path = Path(ws) / "config.json"
    try:
        cfg = _json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    channels = cfg.get("channels")
    channels = dict(channels) if isinstance(channels, dict) else {}
    one = channels.get("a2a")
    one = dict(one) if isinstance(one, dict) else {}
    one["enabled"] = False
    channels["a2a"] = one
    cfg["channels"] = channels
    path.write_text(_json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    """自检入口：**默认在临时工作台里跑**，``--here`` 才动真工作台。

    为什么默认隔离：这份自检里有一组断言验的是「内核 × 真实程序」的对接
    （pomodoro 的 4 个能力、memo 的原生窗口）。那两个程序是**工作台数据**，不是
    代码 —— 谁把它们删了（``workspace/plugins/.trash-*-data`` 就是删除残留），那
    16 条就红着。红着不解释的质量门等于没有门：下一次真出问题，没人分得清
    「数据缺了」和「代码坏了」。所以默认把 ``workspace/`` 只读复制一份、补上
    fixture 再跑 —— 同一份代码在任何一台机器上给出同一份答案。

    ``--here``  就在当前工作台里跑（真实的、有数据的那个）；缺数据的断言会如实
                失败，并在开头说明「那是数据缺失，不是代码坏了」。
    ``--keep``  保留临时工作台。默认规则：全绿就删，红了留着方便复查。
    """
    # 开口之前先放宽编码：第一句 print 里就可能带着编不出的记号
    _relax_stdout()
    args = list(sys.argv[1:] if argv is None else argv)
    unknown = [a for a in args if a not in ("--here", "--keep")]
    if unknown:
        print(f"[用法] 不认识的参数：{unknown}（只认 --here / --keep）", flush=True)
        return 2
    here, keep = "--here" in args, "--keep" in args

    global WS
    tmp: Path | None = None
    if here:
        print(f"[当前工作台] {WS}（--here：不隔离，缺数据的断言会如实失败）", flush=True)
        _fixture_note()
    else:
        tmp = Path(tempfile.mkdtemp(prefix="aw-selftest-"))
        WS = fixtures.build(tmp)
        _quiet_a2a(WS)
        print(f"[临时工作台] {WS}", flush=True)
        print("        （workspace/ 的只读副本 + pomodoro/memo；--here 改测真工作台）",
              flush=True)
    try:
        rc = _run()
    finally:
        if tmp is not None:
            if keep or bad:
                print(f"\n（临时工作台保留在 {tmp}，方便复查；确认后可删）", flush=True)
            else:
                shutil.rmtree(tmp, ignore_errors=True)
    return rc


def _run() -> int:
    print("[1] 内核：能力面，以及**按程序切开**")
    rt = kernel.Runtime(WS)
    from . import assistant
    msg = assistant.install(rt)
    rt.scan()
    check("内置程序装上了（小助理）", "小助理" in msg, msg)
    caps = rt.capabilities()
    pom = sorted(w for w in caps if w.startswith("pomodoro_"))
    check("pomodoro 的 4 个能力都在", len(pom) == 4, str(pom))
    check("私有函数不暴露（_bump_done）", not any("_bump_done" in w for w in caps))

    mine = rt.capabilities_of("assistant")
    check("小助理手上有造程序的能力", "assistant_plugin_write" in mine, str(sorted(mine)))
    check("小助理有通用门（能操作别的程序）", "assistant_plugin_call" in mine)
    check("小助理没有别人的工具",
          not any(w.startswith(("pomodoro_", "todo_")) for w in mine), str(sorted(mine)))

    _pc = rt.capabilities_of("pomodoro")
    check("pomodoro 的上下文里没有小助理的手（结构上不能造程序）",
          not any(w.startswith("assistant_") for w in _pc), str(sorted(_pc)))
    # 第58轮：每只程序都带着「自己」那三件，而且**不需要**开发者模式 ——
    # 「我是谁 / 我的规矩 / 改我的规矩」不是人借出来的手（见 selftools.py）。
    check("每只程序都带着自我工具集（self_*），不用拨开关",
          {"self_whoami", "self_rules", "self_rules_write"} <= set(_pc),
          str(sorted(_pc)))
    check("小助理自己没有 self_*（它的自我是 workspace/prompts/assistant.md："
          "改了影响整台机器，那得由人改）",
          not any(w.startswith("self_") for w in mine), str(sorted(mine)))
    check("别的程序拿不到「造程序」那只手（dev_plugin_write 是改自己，另一回事）",
          not any(w.endswith("_plugin_write") and not w.startswith("dev_")
                  for pid, p in rt.plugins.items() for w in rt.capabilities_of(pid)),
          "有程序能造别的程序了")

    print("[2] 程序清单：小助理是程序，不是「内核面板」")
    st = rt.state()
    progs = st["programs"]
    a = next((p for p in progs if p["id"] == "assistant"), None)
    check("清单里有小助理", bool(a), str([p["id"] for p in progs]))
    check("小助理没有程序页面（它只有一张嘴）",
          a and a["uiKind"] == "none" and not a["hasUi"], str(a and a["uiKind"]))
    check("清单里没有 internal 的内核条目",
          not any(p.get("internal") for p in progs), str([p.get("id") for p in progs]))

    print("[3] 三态：正常 / 越界 / 越权")
    d = rt.dispatch("pomodoro", "start", {"minutes": 2}, "human")
    check("正常调用 ok", d.status == "ok", d.text)
    d2 = rt.dispatch("pomodoro", "start", {"minutes": 999}, "human")
    check("越界 → rejected（不进函数体）", d2.status == "rejected", d2.text)
    d3 = rt.dispatch("pomodoro", "status", {"zzz": 1}, "agent")
    check("越权字段 → rejected", d3.status == "rejected", d3.text)

    print("[4] 人的门：页面与状态")
    fake = _FakeHub()
    httpd: ThreadingHTTPServer = serve(rt, fake, Path(__file__).parent / "web", port=0)
    port = httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    code, body, _ = get(base, "/")
    html = body.decode("utf-8", "replace")
    check("宿主页 200 且有窄栏与舞台",
          code == 200 and 'id="rail"' in html and 'id="stage"' in html, str(code))
    check("每个程序都有对话面板（结构里有 thread/composer）",
          'id="thread"' in html and 'id="composer"' in html)
    check("界面里没有「N 个能力」这种开发者话术",
          "个能力" not in html and "dispatch" not in html)

    state = json.loads(get(base, "/api/state")[1])
    check("/api/state 给的是 programs", "programs" in state, str(list(state)))
    check("状态里有 pomodoro 且标了 hasUi",
          any(p["id"] == "pomodoro" and p["hasUi"] for p in state["programs"]))
    code, body, hdrs = get(base, "/plugin/pomodoro/")
    check("程序页面 200 且是 html",
          code == 200 and b"<html" in body.lower(), f"{code} {hdrs.get('content-type')}")

    print("[4c] 版本号：真源只有一份（pyproject.toml），界面不自己知道")
    from . import version as _ver

    # 门的自足（上一版在这里翻过车）：`site-packages` 里没有 `pyproject.toml`，
    # 也不该有 —— 装好的包里真源是 dist 元数据。上一版把「pyproject 在不在」
    # 当成外部前提，后果不是「一条红」，是**整轮崩在第 4c 段**：后面二十多段
    # 一条都跑不到，用户只看到一行 FileNotFoundError。
    _pj = Path(__file__).resolve().parent.parent / "pyproject.toml"
    _vinfo = state.get("version") or {}
    if _pj.is_file():                      # 源码检出：真源是 pyproject
        _tv = _ver._from_toml(_pj.read_text(encoding="utf-8"))
        check("pyproject 里有版本号，手写扫描器读得到", bool(_tv), repr(_tv))
        check("/api/state 的版本号与 pyproject 一致",
              _vinfo.get("version") == _tv, f"{_vinfo} vs {_tv!r}")
        _want_src = "checkout"
    else:                                  # 装好的包：真源是 dist 元数据
        from importlib import metadata as _md
        try:
            _tv = _md.version(_ver.DIST)
        except Exception:
            _tv = ""
        check("装好的包里，真源是 dist 元数据且读得到", bool(_tv), repr(_tv))
        check("/api/state 的版本号与 dist 元数据一致",
              _vinfo.get("version") == _tv, f"{_vinfo} vs {_tv!r}")
        _want_src = "installed"
    # 对账用**门自己写的样例**：验的是 `_from_toml` 这个函数，与「本机有没有
    # 那份文件」无关。喂反例，而不是相信注释。
    _SAMPLE = '[project]\nname = "x"\nversion = "1.2.3"\n\n[tool.x]\nversion = "9.9.9"\n'
    check("只认 [project] 段：tool.* 里的同名键不算（那是别的工具的版本）",
          _ver._from_toml(_SAMPLE) == "1.2.3")
    check("没有 version 就给空串（不猜一个数出来）",
          _ver._from_toml('[project]\nname = "x"\n') == "")
    try:
        import tomllib as _tl
    except ImportError:            # 3.10：只有手写那条路，它就更得准
        _tl = None
    if _tl is None:
        skip("手写扫描器对账", "3.10 上没有 tomllib，没有可对账的第二个读数")
    else:
        _real = _tl.loads(_SAMPLE).get("project", {}).get("version", "")
        check("手写扫描器与真解析器（tomllib）读数一致",
              _ver._from_toml(_SAMPLE) == _real,
              f"{_ver._from_toml(_SAMPLE)!r} vs {_real!r}")
    check("来源是三档之一（checkout / installed / unknown）",
          _vinfo.get("source") in ("checkout", "installed", "unknown"), str(_vinfo))
    check("来源如实：源码里说 checkout，装好的包里说 installed",
          _vinfo.get("source") == _want_src, str(_vinfo))

    # 单真源门：代码/页面里出现「当前这个号」= 多了一份会漂的真源
    _srcs = [q for q in sorted(Path(__file__).parent.rglob("*"))
             if q.is_file() and q.suffix in (".py", ".html", ".js", ".css")]
    _hits = [f"{q.relative_to(Path(__file__).parent)}:{i}"
             for q in _srcs
             for i, line in enumerate(
                 q.read_text(encoding="utf-8", errors="replace").splitlines(), 1)
             if _tv and _tv in line]
    check("代码/页面里没有版本号字面量（有就是第二份真源，发版那天必漂；叙述历史请用「以前」）",
          not _hits, ", ".join(_hits[:6]))

    print("[4b] 设置：全系统只有一个设置项 —— aaas-service 地址")
    import tempfile
    from . import settings as st
    from .link import Hub

    def why_bad(raw) -> str | None:
        """能当地址用就返回 None，不能就把那句人话返回。"""
        try:
            st.normalize(raw)
            return None
        except st.BadURL as exc:
            return str(exc)

    check("地址：去空白、协议小写", st.normalize("  WS://localhost:8888/ ") == "ws://localhost:8888/",
          st.normalize("  WS://localhost:8888/ "))
    check("地址：带路径原样保留", st.normalize("wss://h:9/aaas/") == "wss://h:9/aaas/")
    check("地址：IPv6 也行", st.normalize("ws://[::1]:8888/") == "ws://[::1]:8888/")
    check("地址：空 → 报错", why_bad("   ") is not None, str(why_bad("   ")))
    check("地址：没协议 → 报错", why_bad("localhost:8888") is not None, str(why_bad("localhost:8888")))
    check("地址：乱协议 → 报错", why_bad("ftp://x/") is not None, str(why_bad("ftp://x/")))
    check("地址：没有主机 → 报错", why_bad("ws://:8888/") is not None, str(why_bad("ws://:8888/")))
    check("地址：端口不是数字 → 报错", why_bad("ws://x:abc/") is not None, str(why_bad("ws://x:abc/")))

    # 外观三档：纯函数，所以不必起服务
    check("外观：三个词都认", [st.normalize_theme(v) for v in ("auto", "dark", "light")]
          == ["auto", "dark", "light"])
    check("外观：空 = auto（不填不是错）", st.normalize_theme(None) == "auto"
          and st.normalize_theme("  ") == "auto")
    check("外观：大小写不较真（手写的 body 不该因为 Dark 收 400）",
          st.normalize_theme(" Dark ") == "dark")

    def theme_bad(v):
        try:
            st.normalize_theme(v)
            return None
        except st.BadTheme as exc:
            return str(exc)

    check("外观：认不出的值 → 报错，且消息里带着它是谁",
          (theme_bad("blue") or "").find("blue") >= 0, str(theme_bad("blue")))

    tmp = Path(tempfile.mkdtemp(prefix="ws-settings-"))
    (tmp / "config.json").write_text(json.dumps({
        "aaas": {"url": "ws://localhost:8888/", "token": None},
        "agent": {"revision": "workspace-v1"},
        "server": {"port": 8777},
    }, ensure_ascii=False), encoding="utf-8")
    h2 = Hub(rt, tmp, st.hub_cfg(tmp))     # 真 Hub：rebind / url 才是被测的那份代码
    check("Hub 报的就是 config.json 里的地址", h2.url == "ws://localhost:8888/", h2.url)
    check("hub_cfg 是唯一的翻译点（带上 revision）",
          st.hub_cfg(tmp)["revision"] == "workspace-v1", str(st.hub_cfg(tmp)))

    saved = server.App.hub
    server.App.hub = h2                       # 这一段只用这一个假池
    try:
        got = json.loads(get(base, "/api/settings")[1])
        check("GET /api/settings 读回当前地址", got.get("url") == "ws://localhost:8888/", str(got))
        r = post(base, "/api/settings", {"url": " ws://127.0.0.1:9900/ "})
        check("保存成功，回执是规整过的地址", r.get("status") == "ok" and r.get("url") == "ws://127.0.0.1:9900/",
              str(r)[:160])
        check("地址真的落盘了",
              json.loads((tmp / "config.json").read_text(encoding="utf-8"))["aaas"]["url"]
              == "ws://127.0.0.1:9900/")
        check("别的键一个没丢（token / revision / port）",
              json.loads((tmp / "config.json").read_text(encoding="utf-8"))["aaas"]["token"] is None
              and st.hub_cfg(tmp)["revision"] == "workspace-v1"
              and json.loads((tmp / "config.json").read_text(encoding="utf-8"))["server"]["port"] == 8777)
        check("保存之后真的换了地址（Hub.rebind 生效）",
              h2.url == "ws://127.0.0.1:9900/", h2.url)
        r = post(base, "/api/settings", {"url": "ftp://x/"})
        check("坏地址被拒（不是 200 的假成功）", r.get("status") == "bad" and "只支持" in str(r.get("error")),
              str(r)[:160])
        check("坏地址没有写盘",
              json.loads((tmp / "config.json").read_text(encoding="utf-8"))["aaas"]["url"]
              == "ws://127.0.0.1:9900/")
        check("/api/state 反映新地址",
              json.loads(get(base, "/api/state")[1])["settings"]["url"] == "ws://127.0.0.1:9900/")

        # ---- 外观：与地址同一页设置、同一份 config.json ----
        check("没设过外观 → 默认 auto（等于上一版「跟随系统」的行为）",
              st.load_theme(tmp) == "auto", st.load_theme(tmp))
        r = post(base, "/api/settings", {"theme": "light"})
        check("只改外观也成（不必把地址一起交上来）",
              r.get("status") == "ok" and r.get("theme") == "light", str(r)[:160])
        check("外观真的落盘了（config.json 的 ui.theme）",
              json.loads((tmp / "config.json").read_text(encoding="utf-8"))["ui"]["theme"]
              == "light")
        check("只改外观不会把地址改掉",
              json.loads((tmp / "config.json").read_text(encoding="utf-8"))["aaas"]["url"]
              == "ws://127.0.0.1:9900/", str(st.load(tmp).get("aaas")))
        check("GET /api/settings 一并读回外观",
              json.loads(get(base, "/api/settings")[1]).get("theme") == "light")
        check("/api/state 里也能拿到外观（界面首帧靠它）",
              json.loads(get(base, "/api/state")[1])["settings"].get("theme") == "light")
        r = post(base, "/api/settings", {"url": "ws://127.0.0.1:9900/", "theme": "blue"})
        check("认不出的外观被拒（不是 200 的假成功）",
              r.get("status") == "bad" and "外观" in str(r.get("error")), str(r)[:160])
        check("坏外观没有把外观写坏（还是 light）",
              st.load_theme(tmp) == "light", st.load_theme(tmp))
        r = post(base, "/api/settings", {"url": "ftp://x/", "theme": "dark"})
        check("地址与外观一起交、地址坏 → 整单被拒",
              r.get("status") == "bad", str(r)[:160])
        check("整单被拒时外观**也没落**（一次保存不该只成一半）",
              st.load_theme(tmp) == "light", st.load_theme(tmp))
        st.save_theme(tmp, "auto")
        check("auto 存得回去（取消/跟随系统不是一个死状态）", st.load_theme(tmp) == "auto")
    finally:
        server.App.hub = saved

    hub3 = Hub(rt, tmp, {"url": "ws://a/"})
    check("rebind 真的换掉地址", hub3.url == "ws://a/", hub3.url)
    check("没有连接时 rebind 不炸、也不假装重连了谁",
          hub3.rebind({"url": "ws://b/"}) == [] and hub3.url == "ws://b/", hub3.url)

    print("[4c] 界面入口：plugin.json 说什么，门就开什么")
    # 这一节的病根是「同一条事实算两遍」：Plugin.ui 读 plugin.json 的 ui，
    # 而 /plugin/<pid>/ 从前自己拼 "ui/index.html"。入口一旦不叫 index.html，
    # 内核认、门不认 —— 界面上是 iframe 里一段 JSON，白板且不报错。
    import shutil
    import tempfile as _tf

    tmp_ws = Path(_tf.mkdtemp(prefix="uiws-"))

    def _mk(rel: str, text: str) -> None:
        f = tmp_ws / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")

    # serve() 把 App.runtime / hub / web / native 写成**类级全局** —— 那是门对
    # 内核的唯一引用。这里开的是第二个门，收工必须原样还回去：否则后面每一节
    # 都在对着 tmp_ws 说话，而那会伪装成完全不相干的 bug（我第一次跑就崩在
    # [13] 的 KeyError: 'dingtalk'，看起来一点不像入口路由的问题）。
    saved_app = (App.runtime, App.hub, App.web, App.native)
    try:
        _mk("plugins/duo/plugin.json", '{"id":"duo","title":"双入口","ui":"ui/shell.html"}')
        _mk("plugins/duo/backend.py", "")
        _mk("plugins/duo/ui/shell.html", "<html><body>SHELL</body></html>")
        _mk("plugins/duo/ui/hello.html", "<html><body>HELLO</body></html>")
        _mk("plugins/duo/ui/sub/a.css", "body{color:red}")
        _mk("plugins/nat/plugin.json", '{"id":"nat","title":"原生","ui":"ui/app.py"}')
        _mk("plugins/nat/backend.py", "")
        _mk("plugins/nat/ui/app.py", "SECRET_SOURCE = 1\n")
        _mk("plugins/evil/plugin.json", '{"id":"evil","title":"越界","ui":"../config.json"}')
        _mk("plugins/evil/backend.py", "")
        # 两个真实存在的「界外文件」：越界 ui 要指向 plugins/config.json（旧内核
        # 那时会认它、hasUi=true），穿越要指向工作台根的 config.json。目标不存在
        # 的话，旧代码也会「碰巧」是对的 —— 那就测不出任何东西。
        _mk("config.json", '{"hub":"ws://127.0.0.1:1/"}')
        # 这一份 config.json 里没有 channels → A2A 走**默认开**，于是 serve() 会在
        # 跑门的这台机器上真开一个监听端口，还每隔几秒去连 127.0.0.1:8000。
        # 门的最小副作用就是没有副作用：显式关掉它（判据本身在 [14g] 里单独验）。
        _quiet_a2a(tmp_ws)
        _mk("plugins/config.json", '{"hub":"ws://127.0.0.1:1/"}')

        rt2 = kernel.Runtime(tmp_ws)
        rt2.scan()
        httpd2 = serve(rt2, _FakeHub(), Path(__file__).parent / "web", port=0)
        base2 = f"http://127.0.0.1:{httpd2.server_address[1]}"
        threading.Thread(target=httpd2.serve_forever, daemon=True).start()
        try:
            progs2 = {p["id"]: p for p in json.loads(get(base2, "/api/state")[1])["programs"]}
            check("入口改名成 ui/shell.html：内核认得",
                  progs2.get("duo", {}).get("uiKind") == "web"
                  and progs2["duo"].get("uiName") == "ui/shell.html", str(progs2.get("duo")))
            code, body, _ = get(base2, "/plugin/duo/")
            check("门也认得：/plugin/<pid>/ 开的就是 ui/shell.html",
                  code == 200 and b"SHELL" in body, f"{code} {body[:60]!r}")
            code, body, hdrs = get(base2, "/plugin/duo/sub/a.css")
            check("子目录里的资源照样发得出去（相对入口所在目录）",
                  code == 200 and body == b"body{color:red}"
                  and "text/css" in hdrs.get("content-type", ""),
                  f"{code} {hdrs.get('content-type')}")
            st302, hd = _raw_get(base2, "/plugin/duo")
            check("/plugin/<pid> 少尾斜杠 → 302 补斜杠（相对引用的根）",
                  st302 == 302 and hd.get("location") == "/plugin/duo/",
                  f"{st302} {hd.get('location')}")
            code, body, _ = get(base2, "/plugin/nat/")
            check("原生程序没有网页界面 → 404 说人话",
                  code == 404 and "没有网页界面".encode("utf-8") in body, f"{code} {body[:80]!r}")
            for leak in ("/plugin/nat/app.py", "/plugin/nat/ui/app.py"):
                code, body, _ = get(base2, leak)
                check(f"顺手请求 {leak} → 不发后端源码",
                      code != 200 and b"SECRET_SOURCE" not in body, f"{code} {body[:80]!r}")
            code, body, _ = get(base2, "/plugin/duo/../../config.json")
            check("穿越插件目录 → 403", code == 403, f"{code} {body[:80]!r}")
            check("ui 写成 ../config.json → 当没有界面（state 与门同一个结论）",
                  progs2.get("evil", {}).get("uiKind") == "none"
                  and not progs2["evil"].get("hasUi"), str(progs2.get("evil")))
        finally:
            httpd2.shutdown()
            App.runtime, App.hub, App.web, App.native = saved_app
    finally:
        shutil.rmtree(tmp_ws, ignore_errors=True)

    src_srv = (Path(__file__).parent / "server.py").read_text(encoding="utf-8")
    check("门里不再有第二份入口约定（判据只在 Plugin.ui）",
          '"index.html" if rest' not in src_srv
          and 'base = plugin.path / "ui"' not in src_srv,
          "server.py 里又出现了自己拼的入口")

    print("[5] 执行同一性：人点的按钮与 agent 调用，同一份状态")
    r = post(base, "/api/p/pomodoro/call/start", {"minutes": 7})
    check("人通过 HTTP 调用成功", r.get("status") == "ok", str(r)[:120])
    s = rt.dispatch("pomodoro", "status", {}, "agent")
    check("agent 立刻读到同一份状态（7 分钟）", s.data.get("minutes") == 7, str(s.data))
    r2 = post(base, "/api/p/pomodoro/call/start", {"minutes": 999})
    check("HTTP 通道同样被 schema 挡住", r2.get("status") == "rejected", str(r2)[:120])
    r3 = post(base, "/api/p/pomodoro/call/nope", {})
    check("未知能力 → rejected", r3.get("status") == "rejected", str(r3)[:120])

    print("[6] 对话带 pid：送错门会如实拒绝")
    r = post(base, "/api/p/nosuch/chat", {"text": "在吗"})
    check("没有的程序 → 404", "没有程序" in json.dumps(r, ensure_ascii=False), str(r)[:120])
    r = post(base, "/api/p/pomodoro/chat", {"text": "   "})
    check("空消息 → 拒绝", "空消息" in json.dumps(r, ensure_ascii=False), str(r)[:120])

    print("[7] SSE：人的动作带 source=human 广播出去")
    events: list[dict] = []
    stop = threading.Event()
    threading.Thread(target=sse_collect, args=(base, 4, events, stop), daemon=True).start()
    time.sleep(0.4)
    post(base, "/api/p/pomodoro/call/stop", {})
    time.sleep(1.0)
    stop.set()
    kinds = [e.get("type") for e in events]
    srcs = [e.get("source") for e in events]
    check("收到 call.ok 事件", "call.ok" in kinds, str(kinds))
    check("事件带 source=human（agent 的动作因此可见）", "human" in srcs, str(srcs))

    print("[8] 越权：路径穿越被拒")
    check("穿越 ui 目录 → 非 200", get(base, "/plugin/pomodoro/../../config.json")[0] != 200)
    check("穿越 web 目录 → 非 200", get(base, "/web/../../config.json")[0] != 200)

    print("[9] 程序体检与原生窗口")
    rep = kernel.check_plugin(WS / "plugins" / "pomodoro")
    check("好程序报 ok", rep["ok"] and not rep["errors"], str(rep["errors"]))
    check("网页程序 uiKind=web", rep.get("uiKind") == "web", str(rep.get("uiKind")))
    memo = WS / "plugins" / "memo"
    rep = kernel.check_plugin(memo)
    check("原生程序过静态体检", rep["ok"], str(rep["errors"]))
    check("原生程序 uiKind=native", rep.get("uiKind") == "native", str(rep.get("uiKind")))
    m = next((x for x in json.loads(get(base, "/api/state")[1])["programs"]
              if x["id"] == "memo"), None)
    check("状态里标了 uiKind=native 与 uiName",
          bool(m) and m.get("uiKind") == "native" and m.get("uiName") == "ui/app.py",
          str(m and {k: m.get(k) for k in ("uiKind", "uiName")}))
    r = post(base, "/api/p/memo/call/add", {"text": "从原生窗口来的"})
    check("原生窗口的调用落到同一个 dispatch", r.get("status") == "ok", str(r)[:140])
    s2 = rt.dispatch("memo", "notes", {}, "agent")
    check("agent 立刻读到原生窗口写的数据",
          any("从原生窗口来的" == i.get("text") for i in s2.data.get("items", [])),
          str(s2.data)[:140])
    check("网页程序拒绝开原生窗口", post(base, "/api/p/pomodoro/open", {}).get("status") == "error")

    print("[10] 智能体：一个程序一条，声明的只有自己那部分")
    p_l = Link(rt, WS, {}, "pomodoro")
    tools = p_l._tools()
    names = [t.declaration.name for t in tools]
    check("pomodoro 的声明 = 自己的 + 自我工具集（没有 assistant_*、没有 dev_*）",
          bool(names) and all(n.startswith(("pomodoro_", "self_")) for n in names)
          and not any(n.startswith(("assistant_", "dev_")) for n in names), str(names))
    check("自我工具集恰好三件（要多一件，得先写在这条门里）",
          sorted(n for n in names if n.startswith("self_"))
          == ["self_rules", "self_rules_write", "self_whoami"], str(names))
    check("它的指令里没有小助理的造程序手（plugin_write / 插件契约）",
          "plugin_write" not in p_l.instructions()
          and "插件契约" not in p_l.instructions())
    check("它的指令里有自己的名字与能力",
          "番茄钟" in p_l.instructions() and "pomodoro_start" in p_l.instructions(),
          p_l.instructions()[:80])

    a_l = Link(rt, WS, {}, "assistant")
    a_names = [t.declaration.name for t in a_l._tools()]
    check("小助理的声明里有手与提交能力",
          "assistant_plugin_write" in a_names and "assistant_shell" in a_names, str(a_names))
    _amd = WS / "prompts" / "assistant.md"
    _stub = _amd.is_file() and _amd.read_text(encoding="utf-8") == fixtures.STUB_ASSISTANT
    if _stub:
        # 从 wheel 装的包旁边没有 workspace/，fixtures 只能给桩提示词。
        # 拿桩去判「小助理会不会造程序」= 判一份产品里不存在的东西 = 假红。
        skip("小助理的指令讲的是「怎么造程序」",
             "装好的包里没有 workspace/prompts/assistant.md（工作台是用户数据，不随包走）")
    else:
        check("小助理的指令讲的是「怎么造程序」",
              "插件契约" in a_l.instructions() and "单独" in a_l.instructions(),
              a_l.instructions()[:80])

    print("[10b] 提示词长度：协议的硬约束（>=4096 字符整轮失败）")
    from .link import FALLBACK_ASSISTANT, MAX_INSTRUCTIONS, clip_instructions
    a_md = (WS / "prompts" / "assistant.md").read_text(encoding="utf-8")
    check(f"小助理的提示词在 {MAX_INSTRUCTIONS} 字符以内（实测 4096 就被拒）",
          len(a_md) <= MAX_INSTRUCTIONS, f"{len(a_md)} 字符")
    over = [f"{pid}={len(Link(rt, WS, {}, pid).instructions())}"
            for pid in rt.plugins
            if len(Link(rt, WS, {}, pid).instructions()) > MAX_INSTRUCTIONS]
    check("每个程序组装出的提示词都不超限", not over, ", ".join(over))
    clipped, did = clip_instructions("你" * 9000)
    check("超长提示词会被截断（而不是让整轮静默失败）",
          did and len(clipped) == MAX_INSTRUCTIONS, f"{len(clipped)} clipped={did}")

    # 兜底职责：可以短，不能空，也不能把「框架接线」写进去。
    # 非空是**协议要求** —— 服务端拒空 instructions，整轮 2ms 失败且用户看不见解释。
    check("兜底职责非空（空 = 整轮静默失败）",
          bool(FALLBACK_ASSISTANT.strip()), repr(FALLBACK_ASSISTANT))
    check(f"兜底职责够短（{len(FALLBACK_ASSISTANT)} 字符 ≤ 20）",
          len(FALLBACK_ASSISTANT) <= 20, FALLBACK_ASSISTANT)
    _leaks = [w for w in ("AaaS", "服务端", "调用方", "function", "声明", "协议")
              if w in FALLBACK_ASSISTANT]
    check("兜底职责里没有框架接线词", _leaks == [], str(_leaks))

    hub = Hub(rt, WS, {})
    check("智能体池是懒的（没人开程序就一条连接也不建）", hub.status() == {}, str(hub.status()))
    check("给不存在的程序发话 → 不建连接、如实拒绝",
          hub.send("nosuch", "在吗") == "没有程序 nosuch")

    print("[11] 外壳：pywebview 是壳，不是第二条路")
    from . import shell
    check("外壳模块可用（不可用也只是回退浏览器，不影响宿主）",
          isinstance(shell.available(), bool), str(shell.available()))
    src = (Path(__file__).parent / "shell.py").read_text(encoding="utf-8")
    check("外壳不认识内核（只收一个 url）", "kernel" not in src and "dispatch" not in src)

    print("[11b] 窗口装得进工作区（否则底部的输入条永远在屏幕外）")
    import agentworkspace.shell as _sh
    for area, label in (((0, 0, 1440, 860), "1440x860"), ((0, 0, 1024, 728), "1024x728")):
        x, y, w, h = _sh.fit(1180, 800, area)
        check(f"{label} 的桌面上装得下（不留出屏幕外）",
              x >= 0 and y >= 0 and x + w <= area[2] and y + h <= area[3],
              f"x={x} y={y} w={w} h={h}")
    x, y, w, h = _sh.fit(1180, 800, (0, 0, 200, 150))
    check("极端小屏也给出正尺寸（不会算出负数）", w > 0 and h > 0, f"{w}x{h}")

    print("[12] 道的接缝：同一程序里再发一条")
    import asyncio

    import aaas as _aaas

    class _HangCaller:
        """send 返回一个永不结束的 Turn —— 模拟「上一轮还在跑」。"""

        async def send(self, text, instructions=None):
            return _aaas.Turn("t-hang")

        async def cancel(self, *a, **k):
            return None

        async def close(self):
            return None

    link2 = Link(rt, WS, {}, "pomodoro")
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    link2._loop = loop
    link2._caller = _HangCaller()
    link2.status = "ready"
    r1 = link2.send("第一句")
    # aaas.Turn.done 是 **property**：写成 .done() 会 TypeError，且只在第二次发送时炸
    r2 = link2.send("第二句")
    check("第一句被送出", r1 == "sent", str(r1))
    check("上一轮没结束时再发不重入、也不抛异常", r2 == "上一轮还没结束", str(r2))
    link2._turn = None
    fut = link2._turn_task
    if fut is not None:
        loop.call_soon_threadsafe(fut.cancel)
    time.sleep(0.2)
    loop.call_soon_threadsafe(loop.stop)

    print("[13] 开发者模式：一枚开关，借来的是**改自己**那双手")
    pid = "mood" if "mood" in rt.plugins else next(iter(rt.plugins))
    for one in list(rt.plugins):                # 从干净的开关状态开始，别吃上一轮的残留
        rt.set_dev(one, False)
    try:
        dev_now = json.loads(rt.dev_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        dev_now = {}
    # dev.json 只记「**开着的**」：关掉就删条目，不留 "xxx": false。
    # 0.3.0 的工作台里就有一枚 "habit": true，而 habit 这个程序早删了 —— 一个说不清
    # 来历的条目比没有条目更坏：下一次同名插件出现时，人是照着它做判断的。
    check("关掉开关不留死条目（dev.json 只记「开着的」）",
          not any(k in dev_now for k in rt.plugins), str(dev_now))
    check("开关不在程序目录里（它改坏自己时，人还得能把它关掉）",
          rt.dev_path.parent == WS and "plugins" not in rt.dev_path.parts,
          str(rt.dev_path))
    own = sorted(rt.capabilities_of(pid))
    check("关着的时候，一个程序有「自己的能力 + 自我工具集」",
          bool(own) and all(w.startswith((pid + "_", "self_")) for w in own), str(own))
    check("关着的时候看不见任何一只借来的手",
          not any(w.startswith(("assistant_", "dev_")) for w in own), str(own))

    r = post(base, f"/api/p/{pid}/dev", {"on": True})
    check("人拨开关 → ok 且 dev=True",
          r.get("status") == "ok" and r.get("dev") is True, str(r)[:140])
    dev_caps = sorted(rt.capabilities_of(pid))
    borrowed = [w for w in dev_caps if not w.startswith((pid + "_", "self_"))]
    # 第49轮加了一项 dev_style_guide（样式指南）。这份清单是**白名单**，不是计数：
    # 多一项要在这里显式加，少一项会立刻红 —— 开发者模式的边界靠它钉着。
    check("打开后借到的**恰好**是这十六项（多一项都算越界）",
          borrowed == ["dev_diff", "dev_host_services", "dev_page_check", "dev_page_close",
                       "dev_page_eval", "dev_page_open", "dev_page_shot",
                       "dev_plugin_write", "dev_read", "dev_revert", "dev_search",
                       "dev_show", "dev_style_guide", "dev_tree", "dev_versions",
                       "dev_write"],
          str(borrowed))
    check("借来的手里**没有**一件能动历史的危险动作（remote/push/branch/reset…）",
          not any(k in w for w in borrowed for k in
                  ("remote", "fetch", "push", "branch", "merge", "tag", "stash",
                   "reset", "clean", "rebase", "checkout")), str(borrowed))
    check("四个版本动词都没有 pid 参数（碰别人的仓在签名上就不存在）",
          all("pid" not in rt.devtools[fn].parameters.get("properties", {})
              for fn in ("versions", "show", "diff", "revert")),
          str([fn for fn in ("versions", "show", "diff", "revert")
               if "pid" in rt.devtools[fn].parameters.get("properties", {})]))
    check("dev_read 能分页（没有 offset/limit，「返回路径」那条路走不通）",
          {"offset", "limit"} <= set(rt.devtools["read"].parameters.get("properties", {})),
          str(sorted(rt.devtools["read"].parameters.get("properties", {}))))
    check("借来的手里没有一件能碰别的程序（list / call / delete / 终端）",
          not ({"assistant_plugin_list", "assistant_plugin_call", "assistant_plugin_delete",
                "assistant_shell"} & set(dev_caps)), str(borrowed))
    check("借来手之后自己的能力一项没少", set(own) <= set(dev_caps), str(own))
    check("dev_plugin_write 的参数里没有 pid（改别人在签名上就不可能）",
          "pid" not in rt.devtools["plugin_write"].parameters.get("properties", {}),
          str(sorted(rt.devtools["plugin_write"].parameters.get("properties", {}))))
    other = next((k for k in rt.plugins if k != pid), None)
    if other is None:
        skip("别人的隔离没有被连带打开", "工作台里没有第二个程序")
    else:
        check("别人的隔离没有被连带打开",
              not any(w.startswith(("assistant_", "dev_")) for w in rt.capabilities_of(other)),
              other)
    check("开发者工具集不是程序：全局能力表里没有 dev_*",
          not any(w.startswith("dev_") for w in rt.capabilities()), "")
    st_now = json.loads(get(base, "/api/state")[1])
    check("state 带着工具集（工具卡要写清「谁在动手」），但左侧栏里没有它",
          "dev_read" in [f["name"] for f in st_now["devtools"]["functions"]]
          and all(x["id"] != "dev" for x in st_now["programs"]), "")
    check("state 里带着开关状态",
          {x["id"]: x["dev"] for x in
           json.loads(get(base, "/api/state")[1])["programs"]}[pid] is True)
    check("小助理没有这枚开关（它本来就有全部能力）",
          "不需要这个开关" in rt.set_dev("assistant", True))

    dev_prompt = Link(rt, WS, {}, pid).instructions()
    check("换的是自我认知，不只是工具：讲清了怎么改自己",
          "开发者模式" in dev_prompt and "改自己" in dev_prompt, dev_prompt[:60])
    check("开发者模式的提示词也在协议上限内",
          len(dev_prompt) <= MAX_INSTRUCTIONS, f"{len(dev_prompt)} 字符")

    # 底线一：不许用借来的手删掉自己（caller 是这套判定唯一的依据）
    res = rt.dispatch("assistant", "plugin_delete", {"pid": pid}, source="agent", caller=pid)
    check("用手删自己会被拒（删掉就连开关一起没了）",
          res.status == "error" and "删掉自己" in (res.text or ""),
          f"{res.status}: {(res.text or '')[:70]}")
    check("拒绝是拒绝，不是动手：程序还在", pid in rt.plugins)

    # 底线二：改坏了要整份回滚（不然「这一次失败」会变成「下次开机起不来」）
    bp = WS / "plugins" / pid / "backend.py"
    good = bp.read_text(encoding="utf-8")
    try:
        res = rt.dispatch("assistant", "plugin_write",
                          {"pid": pid, "files": {"backend.py": "def broken(: pass\n"}},
                          source="agent", caller=pid)
        check("写坏的 backend 被拒，并说清已回滚",
              res.status == "error" and "回滚" in (res.text or ""), (res.text or "")[:100])
        check("磁盘退回提交前的版本", bp.read_text(encoding="utf-8") == good,
              f"{len(bp.read_text(encoding='utf-8'))} 字符")
        check("回滚把坏的也清了：装载后文本里没有 broken",
              "def broken(" not in bp.read_text(encoding="utf-8"))
    finally:
        # 断言先失败、或后面某步抛了，也不许把这个程序留在坏版本上 ——
        # 它会拖坏**后续每一次**运行
        # 判据不能是 bp.exists()：要是坏写/校验把文件弄没了，正需要复原，
        # 而 exists() 为假反而跳过 —— 那会留下一个没有 backend.py 的程序
        if not bp.exists() or bp.read_text(encoding="utf-8") != good:
            bp.write_text(good, encoding="utf-8")
            rt.scan()

    # 底线三：改程序只有一条路（裸写会绕过四道校验）
    res = rt.dispatch("assistant", "write",
                      {"path": f"plugins/{pid}/backend.py", "content": "x"},
                      source="agent", caller=pid)
    check("裸写程序目录被拒（改程序只走 plugin_write）",
          res.status == "error" and "plugin_write" in (res.text or ""), (res.text or "")[:80])

    # 底线四：借来的手只够得到**自己**，也摸不到「人的东西」
    pj = (WS / "plugins" / pid / "plugin.json").read_text(encoding="utf-8")
    res = rt.dispatch("dev", "plugin_write", {"pid": other, "files": {"plugin.json": pj}},
                      source="agent", caller=pid)
    check("往 dev_plugin_write 里塞别的 pid → rejected（它根本没有这个参数）",
          res.status == "rejected" and "pid" in (res.text or ""),
          f"{res.status}: {(res.text or '')[:60]}")

    before = rt.dev_path.read_text(encoding="utf-8")
    res = rt.dispatch("dev", "write", {"path": "dev.json",
                                       "content": json.dumps({other: True})},
                      source="agent", caller=pid)
    check("dev_write 改不动开关（否则它能替自己或别人把权限拨开）",
          res.status == "error" and "归人" in (res.text or ""),
          f"{res.status}: {(res.text or '')[:70]}")
    check("开关文件一个字节没变", rt.dev_path.read_text(encoding="utf-8") == before, "")

    res = rt.dispatch("dev", "write", {"path": f"plugins/{pid}/backend.py", "content": "x"},
                      source="agent", caller=pid)
    check("dev_write 也不能裸写程序目录（改自己同样要过四道校验）",
          res.status == "error" and "plugin_write" in (res.text or ""), (res.text or "")[:70])

    bp2 = WS / "plugins" / pid / "backend.py"
    good2 = bp2.read_text(encoding="utf-8")
    res = rt.dispatch("dev", "plugin_write",
                      {"files": {"backend.py": "def broken(: pass\n"}},
                      source="agent", caller=pid)
    check("改自己写坏了 → 整份回滚，磁盘回到提交前",
          res.status == "error" and "回滚" in (res.text or "")
          and bp2.read_text(encoding="utf-8") == good2, (res.text or "")[:80])

    # 先记一个数：历史里只该有「真的成了的版本」。
    # 判据放在成功写入**之前**取，才能同时覆盖下面「写坏」那一次。
    from . import pluginvcs as _pv
    _pv_ok, _pv_why = _pv.available()
    _pdir = WS / "plugins" / pid

    res = rt.dispatch("dev", "plugin_write", {"files": {"plugin.json": pj}},
                      source="agent", caller=pid)
    check("改自己成功时说得清「改的是你自己」（同一条落盘路径）",
          res.status == "ok" and "你自己" in (res.text or ""),
          f"{res.status}: {(res.text or '')[:60]}")

    if not _pv_ok:
        skip("版本化断言", _pv_why)
    else:
        # 上面那次写的是**原样回写**的 plugin.json：内容没变 → 空提交 → 不建版。
        # 那是正确行为（[13b] 专门断言了它），不是版本化没生效 ——
        # 所以「多一版」必须用**内容真的变了**的写入来验，否则测到的是
        # 空提交的语义，不是版本化的语义。
        # versions() 默认只取 20 条（那是给人看的一页）。用在「多一版」这个
        # 判据上就是**假红**：[13] 挑的 pid 是 next(iter(rt.plugins))，未必是刚
        # 建的 —— 实测 dingtalk 在临时工作台里被写到 21 版，len(versions()) 于是
        # 恒等于 20，"多一版"永远看不见。判据要的是「链长了」，就得看全链。
        _ALLV = 10 ** 6
        n_before = len(_pv.versions(_pdir, limit=_ALLV))
        grow = bp2.read_text(encoding="utf-8") + "\n# selftest: 让内容真的变化\n"
        res_g = rt.dispatch("dev", "plugin_write", {"files": {"backend.py": grow}},
                            source="agent", caller=pid)
        n_ok = len(_pv.versions(_pdir, limit=_ALLV))
        check("成功写入（内容真的变了）→ 历史多一版（懒触发：不是启动时建仓）",
              res_g.status == "ok" and n_ok == n_before + 1,
              f"{res_g.status}: {n_before} → {n_ok}")
        n_bad0 = n_ok
        res = rt.dispatch("dev", "plugin_write",
                          {"files": {"backend.py": "def broken(: pass\n"}},
                          source="agent", caller=pid)
        check("校验失败的那一次**不入历史**（历史里只有真的成了的版本）",
              res.status == "error" and len(_pv.versions(_pdir, limit=_ALLV)) == n_bad0,
              f"{res.status}: {len(_pv.versions(_pdir, limit=_ALLV))} 版")

        # 四个动词经内核真调一遍：读历史、看某一版、看差别
        v_list = rt.dispatch("dev", "versions", {}, source="agent", caller=pid)
        check("dev_versions 看得到自己的历史",
              v_list.status == "ok" and "v1" in (v_list.text or ""),
              (v_list.text or "")[:100])
        # 版本列表被截断时必须**说出来**：agent 看见 20 行会以为那就是全部历史。
        # 判据用「多取一个」，所以这条也顺带验了取数逻辑没写成一刀切。
        v_cut = rt.dispatch("dev", "versions", {"limit": 1}, source="agent", caller=pid)
        check("dev_versions 被 limit 截断时明说「更早的还有」",
              v_cut.status == "ok"
              and (v_cut.data or {}).get("truncated") is True
              and "更早的还有" in (v_cut.text or ""),
              f"{v_cut.status}: {str(v_cut.data)[:80]}")
        h_ver = json.loads(get(base, f"/api/p/{pid}/versions")[1])
        check("版本接口带 truncated / shown（人这一侧也不静默截断）",
              "truncated" in h_ver and "shown" in h_ver, str(sorted(h_ver)))

        v_show = rt.dispatch("dev", "show", {"version": "v1"}, source="agent", caller=pid)
        check("dev_show 不带 path → 给文件清单（不是灌全文）",
              v_show.status == "ok" and "plugin.json" in (v_show.text or ""),
              (v_show.text or "")[:100])
        v_file = rt.dispatch("dev", "show", {"version": "v1", "path": "backend.py"},
                             source="agent", caller=pid)
        check("dev_show 带 path → 给那一版的片段，并说清有多少行",
              v_file.status == "ok" and (v_file.data or {}).get("lines"),
              str(v_file.data)[:120])
        v_diff = rt.dispatch("dev", "diff", {"version": "v1"}, source="agent", caller=pid)
        check("dev_diff 给出「那一版 → 现在」的差别或明说没有差别",
              v_diff.status == "ok"
              and ("→ 你现在" in (v_diff.text or "") or "一模一样" in (v_diff.text or "")),
              (v_diff.text or "")[:100])
        v_data = rt.dispatch("dev", "show", {"version": "v1", "path": "data/store.json"},
                             source="agent", caller=pid)
        check("data/ 连只读都不给（dev_show 同样按白名单拒）",
              v_data.status != "ok" and "data" in (v_data.text or ""),
              f"{v_data.status}: {(v_data.text or '')[:80]}")
        v_bad = rt.dispatch("dev", "show", {"version": "v99"}, source="agent", caller=pid)
        check("没有这一版时说的是人话（不是裸异常）",
              v_bad.status == "error" and "没有这一版" in (v_bad.text or ""),
              f"{v_bad.status}: {(v_bad.text or '')[:80]}")

    rt.set_dev(pid, False)
    check("关掉之后手立刻收回",
          not any(w.startswith(("assistant_", "dev_")) for w in rt.capabilities_of(pid)),
          str(sorted(rt.capabilities_of(pid))))
    res = rt.dispatch("dev", "read", {"path": "plugins"}, source="agent", caller=pid)
    check("关掉之后硬调 dev_* 也被拒（不等下一轮重声明）",
          res.status == "rejected" and "开发者模式" in (res.text or ""),
          f"{res.status}: {(res.text or '')[:60]}")

    print("[13b] 版本化本身：就地 .git、白名单、按字节回读")
    if not _pv_ok:
        skip("[13b] 版本化那一段", _pv_why)
    else:
        import tempfile as _tf

        box = Path(_tf.mkdtemp(prefix="vcs-"))
        pd = box / "demo"
        (pd / "ui").mkdir(parents=True)
        (pd / "data").mkdir()
        (pd / "data" / "store.json").write_text('{"secret": 1}', encoding="utf-8")
        (pd / "__pycache__").mkdir()
        (pd / "__pycache__" / "x.pyc").write_bytes(b"\x00")
        (pd / "plugin.json").write_text('{"id": "demo", "title": "演示"}', encoding="utf-8")
        (pd / "backend.py").write_text("def pong() -> dict:\n    return {'v': 1}\n",
                                       encoding="utf-8")
        (pd / "ui" / "index.html").write_text("<h1>v1</h1>", encoding="utf-8")
        AUTH = ("演示", "demo@plugin.local")

        r1 = _pv.commit_all(pd, author=AUTH, notes={"By": "agent"})
        vs = _pv.versions(pd)
        check("首次提交 → 第 1 版，仓库就地长在 plugins/<pid>/.git",
              r1[0] and len(vs) == 1 and (pd / ".git").is_dir(), str(r1)[:100])
        first = _pv.files_at(pd, vs[0]["sha"]) if vs else {}
        check("data/ 永不入库", not any(p.startswith("data/") for p in first),
              str(sorted(first)))
        check("__pycache__ / *.pyc 也没混进去",
              not any("__pycache__" in p or p.endswith(".pyc") for p in first),
              str(sorted(first)))
        check("只跟踪 plugin.json / backend.py / ui/**",
              sorted(first) == ["backend.py", "plugin.json", "ui/index.html"],
              str(sorted(first)))

        old_bytes = _pv.read_at(pd, vs[0]["sha"], "backend.py") if vs else None
        (pd / "backend.py").write_text(
            "def pong() -> dict:\n    return {'v': 2}\n\ndef echo(x) -> dict:\n"
            "    return {'x': x}\n", encoding="utf-8")
        r2 = _pv.commit_all(pd, author=AUTH, notes={"By": "agent"})
        vs2 = _pv.versions(pd)
        check("再写一次 → 第 2 版", r2[0] and len(vs2) == 2, str(r2)[:100])
        check("版本号从第一版起数（v1 最早、v2 最新）",
              [v["ver"] for v in vs2] == [2, 1], str([v["ver"] for v in vs2]))
        check("旧版按**字节**取得回来（回退的地基：decode 再 encode 会改 CRLF）",
              _pv.read_at(pd, vs2[-1]["sha"], "backend.py") == old_bytes, "")

        r3 = _pv.commit_all(pd, author=AUTH)          # 什么都没改
        check("没有改动时不白建一版", (not r3[0]) or len(_pv.versions(pd)) == 2, str(r3)[:80])

        head0 = (pd / ".git" / "HEAD").read_text(encoding="utf-8")
        files, drops, err = _pv.revert_files(pd, "v1")
        check("回退只**取内容**，不落盘、也不动 HEAD（落盘要过四道校验）",
              not err and files and "backend.py" in files
              and (pd / ".git" / "HEAD").read_text(encoding="utf-8") == head0
              and "{'v': 2}" in (pd / "backend.py").read_text(encoding="utf-8"), err)
        check("没有这一版 → 明说（白名单，不解析 HEAD~1 这类语法）",
              _pv.revert_files(pd, "v99")[2] != "", "")
        check("data/ 的只读也不给", _pv.read_at(pd, vs2[0]["sha"], "data/store.json") is None, "")
        check("路径穿越当普通字符串（不是跟踪路径就当没有）",
              _pv.read_at(pd, vs2[0]["sha"], "../plugin.json") is None, "")
        arc = _pv.archive(pd, box / "graveyard")
        check("删程序前能把 .git 归档取走（删了想找回上一版，正是最需要历史的时候）",
              arc is not None and Path(arc).is_dir() and not (pd / ".git").exists(), str(arc))

    print("[14] 界面：工具默认折叠、两栏能拖 —— 断的是结构，不是手感")
    html = (Path(__file__).resolve().parent / "web" / "index.html").read_text(encoding="utf-8")
    check("工具组默认收起（.tlist 默认 display:none，展开才 block）",
          ".tlist{display:none" in html and ".tgroup.open .tlist{display:block}" in html, "")
    check("收起时也有**一行**摘要（N 次工具调用）", "次工具调用" in html, "")
    check("单项的返回正文默认也收起（.tool .r 默认 display:none）",
          ".tool .r{display:none" in html and ".tool.open .r{display:block}" in html, "")
    check("展开状态存在消息模型里，重绘不丢（gTouched / gOpen / t.open）",
          all(k in html for k in ("gTouched", "gOpen", "t.open")), "")
    # 第56轮：用户要的是「默认收起、点了才开」。旧门把**自动展开**当契约写死，
    # 于是「改行为」先要改门 —— 门守的必须是用户要的东西，不是我的上一版实现。
    check("工具组默认收起 —— **跑着的那一轮也不自动展开**（展开只能来自人的手）",
          "!!S.busy[S.pid] && m === list[list.length - 1]" not in html
          and "return !!(m && m.gTouched && m.gOpen);" in html, "")
    check("收起状态的唯一判据不读 bus/busy（「该不该展开」与「跑没跑完」是两件事）",
          "function toolsOpen(m) {" in html and "S.busy" not in
          html[html.index("function toolsOpen(m) {"):html.index("function toolsOpen(m) {") + 90], "")
    check("组头与单项都把「开着还是关着」写给读屏（aria-expanded）",
          'aria-expanded="${open' in html and 'aria-expanded="${t.open' in html, "")
    check("收起时组头把三种不顺利各说一遍（进行中 / 有中断 / 有失败）",
          all(k in html for k in ("'进行中'", "'有中断'", "'有失败'")), "")
    check("点击走委托（thread 每次重绘都换掉，逐个绑会全部失效）",
          "$('#stage').addEventListener('click', onThreadClick)" in html, "")
    check("重绘只在贴底时跟随滚动（人往上翻就不会被拽回来）",
          "const atBottom = el.scrollTop + el.clientHeight" in html
          and "if (atBottom) el.scrollTop" in html, "")
    check("版本面板被截断时明说「更早的还有」",
          "更早的还有" in html and "r.truncated" in html, "")
    check("版本面板在（人这一侧的「看一眼 / 退回去」）",
          'id="vmask"' in html and 'id="vlist"' in html and "退回去" in html, "")
    check("面板只说「退回去」= 再提交一版，不出现 reset 这种说法",
          "再提交一次" in html and "reset" not in html.lower().replace("复位", ""), "")
    check("回退不弹 confirm（pywebview 支持与否取决于版本，弹不出来就是点了没反应）",
          "confirm(" not in html, "")
    check("两栏之间有抓手，宽度走一个变量", 'id="gutter"' in html and "--chatw" in html, "")
    check("宽度夹在 300 与「舞台宽-320」之间（拖动/键盘/缩放共用同一个纯函数）",
          "function clampChatW" in html and "stageW || 0) - 320" in html, "")
    check("宽度按程序记住（localStorage，刷新与切程序都还在）",
          "ws.chatw" in html and "${pid}" in html and "localStorage.setItem(`${CHATW_KEY}.${pid}`" in html, "")
    check("只有对话的程序没有抓手（否则是一根拖不动的缝）",
          "const gutter = solo ? '' :" in html, "")

    print("[14b] 折叠对话面板 —— 折得起来、回得去、按程序记住")
    check("折叠按钮与「返程票」都在（折了就回得来）",
          'id="foldbtn"' in html and 'id="chattab"' in html, "")
    check("折叠按钮指着它折叠的那一块（aria-controls + aria-expanded）",
          'aria-controls="chatpane"' in html and 'id="chatpane"' in html
          and 'aria-expanded="true"' in html, "")
    # 这条是第51轮 f44b012 的账：`.chat{display:flex}` 是作者样式，
    # UA 的 `[hidden]{display:none}` 永远赢不了它 —— 所以折叠不许指望 hidden 属性。
    check("折叠靠**类**表达，不靠 hidden 属性（作者样式永远赢过 UA 的 [hidden]）",
          ".split.folded .chat{display:none}" in html
          and not re.search(r"chatpane[^\n]{0,40}\.hidden\s*=", html), "")
    check("折起来时中缝一起收（没有可拖的东西）",
          ".split.folded .gutter{display:none}" in html, "")
    check("竖窄条平时 display:none（不占位，也不进 Tab 序列）",
          ".chattab{display:none}" in html and ".split.folded .chattab{display:flex" in html, "")
    check("折叠状态按程序落在 localStorage（ws.chatfold.<pid>）",
          "ws.chatfold" in html
          and "localStorage.setItem(`${FOLD_KEY}.${pid}`" in html
          and "localStorage.getItem(`${FOLD_KEY}.${pid}`)" in html, "")
    check("重绘之后状态从存储里重建（不读 DOM —— 读 DOM 就是刷新后忘了）",
          "function wireFold" in html and "if (foldSaved(S.pid))" in html
          and "  wireFold();" in html, "")
    check("只有对话的布局（solo）没有折叠这件事（返回 null，不是 false）",
          "const tab = solo ? '' :" in html
          and "classList.contains('solo')) return null" in html, "")
    check("窗口缩放不把折叠态弄开（复算跳过折叠）",
          "if (sp && !sp.classList.contains('folded'))" in html, "")
    check("折叠只有一个入口（两处按钮都调 setFold，不各写一套翻转）",
          html.count("classList.toggle('folded'") == 1
          and "if (b) b.onclick = () => setFold(S.pid, true);" in html
          and "if (t) t.onclick = () => setFold(S.pid, false);" in html, "")
    check("快捷键按 code 认（键盘布局不同，key 会变成别的字符）",
          "e.code !== 'Backslash'" in html, "")
    _i, _j = html.find("function setFold"), html.find("function wireFold")
    _fs = html[_i:_j] if 0 <= _i < _j else ""
    check("折叠不碰宽度变量（--chatw 只有一个主人）",
          "--chatw" not in _fs and len(_fs) > 200, f"setFold 体 {len(_fs)} 字符")
    check("折起来时把焦点挪出被藏起来的子树（否则 Tab 从看不见的地方走）",
          "if (on && inChat)" in _fs and "activeElement.id === 'chattab'" in _fs,
          f"setFold 体 {len(_fs)} 字符")

    print("[14d] 频道（钉钉 Stream / 个人微信 iLink）—— 凭据只由人填、@ 才回、扫码才绑定")

    # 这一段门分三层，理由与 [14c] 同型：**门必须自己准备它要判的东西**。
    #   * 纯函数层：帧解析 / 消息解析 / 二维码编码 / 组句 —— 喂进去看吐出来；
    #   * 状态机层：「已连接」必须有证据，「待扫码」不是「未配置」；
    #   * 接口层：真跑一次投递（假 Hub、真 config.json），验「去重 / 一对话一会话」。
    #   * 静态层：上一版那套**回调 + 验签 + AES** 不许长回来（用户拍板只要两项凭据）。
    #
    # 名字一律带 _ch 前缀：`_run` 是一个几千行的函数，函数**中部**的
    # `import x` / `class X` / 赋值 会把那个名字变成整个函数的局部变量 ——
    # 只要它在上面已经用过，就会 UnboundLocalError（第65轮 [4c] 踩过一次，
    # 第68轮 _FakeHub 又踩了一次）。
    import base64 as _ch_b64
    from shutil import rmtree as _ch_rmtree
    from tempfile import mkdtemp as _ch_mkdtemp
    from time import time as _ch_now

    from .channels import Manager as _ChManager
    from .channels import bus as _cbus
    from .channels import compose as _ch_compose
    from .channels import config as _ccfg
    from .channels import dingtalk as _cdt
    from .channels import qr as _cqr
    from .channels import qrencode as _cqre
    from .channels import router as _crt
    from .channels import state as _cst
    from .channels import wechat as _cwc

    # ---- 1) 配置：钉钉两项、微信零项
    _ch_dt = _ccfg.CHANNELS["dingtalk"]
    check("钉钉的必填只有 Client ID + Secret（Stream 不需要回调地址 / Token / AES Key）",
          sorted(_ch_dt["required"]) == ["client_id", "client_secret"]
          and sorted(_ch_dt["fields"]) == ["card_template_id", "client_id",
                                           "client_secret"],
          str(sorted(_ch_dt["fields"])))
    check("微信一个字段都没有，login 位为真（绑定靠扫码，不靠填表）",
          _ccfg.CHANNELS["wechat"]["fields"] == {}
          and _ccfg.has_login("wechat") and not _ccfg.has_login("dingtalk"), "")
    check("扫码类频道的 missing 永远是空的（它差的不是字段）",
          _ccfg.missing("wechat", {}) == [] and _ccfg.configured("wechat", {}), "")

    _ch_root = Path(_ch_mkdtemp(prefix="aw-ch-"))
    try:
        _ch_one = _ccfg.normalize("dingtalk", {"client_id": " ak ", "bogus": "x",
                                               "client_secret": "S3CRET",
                                               "enabled": True})
        check("normalize 只收字段表里的键（bogus 被丢掉）",
              "bogus" not in _ch_one and _ch_one.get("client_id") == "ak",
              str(_ch_one)[:200])
        check("没传的项不写（保存一个字段不该把 enabled 顺手重置成 False）",
              "enabled" not in _ccfg.normalize("dingtalk", {"client_id": "x"}), "")
        check("at_only 的默认是 True（群里 @ 才回 —— 拍板的那一条）",
              _ccfg.DEFAULT_AT_ONLY is True
              and _ccfg.public_one("dingtalk", {}).get("at_only") is True, "")

        _ch_pub = _ccfg.save(_ch_root, "dingtalk",
                             {"client_id": "cid", "client_secret": "S3CRET",
                              "enabled": True})
        _ch_pubjson = json.dumps(_ch_pub, ensure_ascii=False)
        check("公共视图里没有明文 secret，只有 has_secret",
              _ch_pub["has"]["client_secret"] and "S3CRET" not in _ch_pubjson,
              _ch_pubjson[:300])
        _ch_alljson = json.dumps(_ccfg.public(_ch_root), ensure_ascii=False)
        check("GET 用的那一份（config.public）里也没有明文 secret",
              "S3CRET" not in _ch_alljson, _ch_alljson[:300])
        _ch_raw = json.loads((_ch_root / "config.json").read_text(encoding="utf-8"))
        check("凭据落在 config.json（运行时读得到、界面读不到）",
              _ch_raw["channels"]["dingtalk"].get("client_secret") == "S3CRET", "")
        _ch_pub2 = _ccfg.save(_ch_root, "dingtalk", {"client_id": "cid2"})
        check("留空 = 不改：只改 client_id 之后 secret 还在",
              _ch_pub2["has"]["client_secret"]
              and _ch_pub2["fields"]["client_id"] == "cid2", "")
        _ch_pub3 = _ccfg.save(_ch_root, "dingtalk", {"clear": ["client_secret"]})
        check("清掉之后就「没配齐」，missing 里点得出那一项",
              (not _ch_pub3["configured"]) and _ch_pub3["missing"] == ["Client Secret（AppSecret）"],
              str(_ch_pub3["missing"]))
        check("config.json 里除了频道没有第二个真源（settings 那份就是它）",
              _ccfg.load(_ch_root).get("dingtalk", {}).get("client_id") == "cid2", "")

        # ---- 2) 状态机：已连接必须有证据；待扫码不是未配置
        _ch_st = _cst.State("dingtalk")
        _ch_st.configure(ready=False, enabled=True)
        check("字段没填齐 → 未配置（不是「连接中」，也不该标红）",
              _ch_st.phase == _cst.UNCONFIGURED and _ch_st.phase in _cst.QUIET,
              _ch_st.phase)
        _ch_st.configure(ready=True, enabled=False)
        check("配齐了但人关掉了 → 已停用", _ch_st.phase == _cst.DISABLED, _ch_st.phase)
        _ch_st.configure(ready=True, enabled=True)
        check("配齐 + 启用 → 连接中（还没有任何证据，不许说已连接）",
              _ch_st.phase == _cst.CONNECTING, _ch_st.phase)
        _ch_st.ok()
        check("一次成功往返才到「已连接」", _ch_st.phase == _cst.ONLINE, _ch_st.phase)

        _ch_st2 = _cst.State("dingtalk")
        _ch_st2.configure(ready=False, enabled=False)
        check("没填字段 + 也没启用 → 说「未配置」（不是「已停用」：配好才是前提）",
              _ch_st2.phase == _cst.UNCONFIGURED, _ch_st2.phase)
        _ch_st3 = _cst.State("wechat")
        _ch_st3.configure(ready=True, enabled=False, need_login=True)
        check("还没扫码 + 也没启用 → 说「待扫码」（那一行要指着人能动手的那件事）",
              _ch_st3.phase == _cst.NEED_LOGIN, _ch_st3.phase)

        _ch_ws = _cst.State("wechat")
        _ch_ws.configure(ready=True, enabled=True, need_login=True)
        check("还没扫码 → 待扫码（人根本没有字段可填，说未配置等于让他去填空气）",
              _ch_ws.phase == _cst.NEED_LOGIN and _cst.label(_ch_ws.phase) == "待扫码",
              _ch_ws.phase)
        _ch_ws.ok()
        check("扫上了、往返成功 → 已连接", _ch_ws.phase == _cst.ONLINE, _ch_ws.phase)
        _ch_ws.expired("二维码已过期")
        check("码过期 → 二维码过期（这一档是安静的：再点一次就好）",
              _ch_ws.phase == _cst.EXPIRED and _ch_ws.phase in _cst.QUIET, _ch_ws.phase)
        _ch_ws.fail("401 Unauthorized", {"http": 401}, denied=True)
        check("平台明确拒绝 → 凭据失效（再试也没用，要人改）",
              _ch_ws.phase == _cst.DENIED, _ch_ws.phase)
        _ch_ws.fail("connection reset")
        check("一般失败 → 重连中，且给出退避秒数（不是立刻重试）",
              _ch_ws.phase == _cst.BACKOFF and _ch_ws.next_retry_in() >= 0, "")

        # ---- 2c) 长连接的「活证据」：收到字节，不是「我们发出去了」（第77轮）
        # 事故（用户报「本地起了 8887，看起来一直卡在处理中」）：他的机器上连着回了
        # 两轮之后什么都没发，5 分钟一到，设置页那一行就变成
        # 「连接中 · 太久没有收到平台的消息（超过 300 秒），正在确认它还在不在」——
        # 而那条 wss 一个字节都没掉（netstat 里还 ESTABLISHED）。
        # 根因：`tick()` 那条保鲜期是给**轮询类**频道写的（state.STALE 的注释
        # 自己就这么说），却被无条件套在长连接上；而钉钉的 `last_ok` 只在
        # 「握手 / 发成功」时刷新 —— 收消息不刷、心跳（pong 被 recv_text 吞掉）
        # 更刷不到。于是「健康但安静」被读成了「大概死了」。
        import time as _ctime
        from .channels import ws as _cws

        _ws_obj = _cws.WebSocket("ws://127.0.0.1:1/")
        check("ws 刚建好 → idle_for 从 0 起算（新鲜度从建连那一刻开始）",
              _ws_obj.idle_for < 1.0, str(_ws_obj.idle_for))
        _ws_obj._last_rx = _ctime.monotonic() - 42.0
        check("收到过字节之后 idle_for 才会变老 —— 判据在 socket 上，不在我们的发送里",
              41.0 <= _ws_obj.idle_for <= 43.0, str(_ws_obj.idle_for))

        _ch_live = _cst.State("dingtalk")
        _ch_live.configure(ready=True, enabled=True)
        _ch_live.ok()
        _ch_live.last_ok = _ctime.time() - (_cst.STALE + 1)
        check("真安静超过 STALE → 降级成连接中（兜底判据还在，没被删掉）",
              _ch_live.tick() is True and _ch_live.phase == _cst.CONNECTING, _ch_live.phase)
        check("降级之后又收到一帧 → 相位跟着事实回到已连接（有去路就得有回路）",
              _ch_live.alive() is True and _ch_live.phase == _cst.ONLINE, _ch_live.phase)
        check("同一条健康连接连续收到帧 → 只刷时间、不算变化（否则设置页那行会一直震）",
              _ch_live.alive() is False and _ch_live.phase == _cst.ONLINE, "")
        check("刷新的就是 last_ok（界面那行「上次成功」指着它）",
              _ctime.time() - _ch_live.last_ok < 2.0, str(_ch_live.last_ok))

        # 心跳那一路：健康就报活 + ping；静默太久就**真关掉**让 run() 重连。
        class _FakeBeatWs:
            def __init__(self, idle: float) -> None:
                self.idle_for = idle
                self.pings = 0
                self.closed = False

            def ping(self) -> None:
                self.pings += 1

            def close(self) -> None:
                self.closed = True

        _ch_beat = _cdt.DingTalk("dingtalk", {"client_id": "a", "client_secret": "b"})
        _beat_kinds: list = []
        _ch_beat._on_state = lambda kind, error="", detail=None: _beat_kinds.append(kind)
        _beat_ok = _FakeBeatWs(12.0)
        check("连接健康 → 保活做两件事：报一次「活着」+ ping 一次",
              _ch_beat._beat(_beat_ok) is True and _beat_ok.pings == 1
              and _beat_kinds == ["alive"] and not _beat_ok.closed, str(_beat_kinds))
        _beat_dead = _FakeBeatWs(_cst.STALE + 1)
        check("静默超过 STALE → 关掉这条连接（以前这里只 return，"
              "半死连接永远没人管，「断了自己会退避」是句空话）",
              _ch_beat._beat(_beat_dead) is False and _beat_dead.closed
              and _beat_dead.pings == 0, str(_beat_dead.closed))

        # ---- 2b) 进度 ≠ 错误（第75轮：微信永远停在「正在拿二维码」）
        # 两件事混在一个字段里就会出这种事故：`error` 在界面上是「出错了」（标红、
        # #chmsg 用 bad 类），而扫码那一路把它当进度用。前端把「error 非空」当失败
        # → 第一次轮询（400ms，图还没到）就退出，人永远看到那句进度。
        # 判据拆开：**进度走 note，error 只给出错**；changed 也要认文案变化 ——
        # 二维码到达时 phase 还是 need_login，只看 phase 的话这次变化整个被丢掉。
        _ch_nt = _cst.State("wechat")
        _ch_nt.configure(ready=True, enabled=True, need_login=True)
        _ch_nt.need_login("正在拿二维码…")
        check("进度写进 note，error 仍然是空的（error 只有一个语义：出错了）",
              _ch_nt.note == "正在拿二维码…" and _ch_nt.error == "",
              f"note={_ch_nt.note!r} error={_ch_nt.error!r}")
        _ch_same = _ch_nt.need_login("正在拿二维码…")
        check("同一句话再说一遍 → 不算变化（_wait_scan 每 1.5 秒报一次，别刷屏）",
              _ch_same is False, str(_ch_same))
        _ch_moved = _ch_nt.need_login("请用微信扫码（服务端给的图片）")
        check("**同一 phase 里换一句话也算变化** —— 二维码到达时 phase 不变，"
              "漏了这条，界面就永远收不到「请用微信扫码」",
              _ch_moved is True and _ch_nt.note == "请用微信扫码（服务端给的图片）",
              f"{_ch_moved} {_ch_nt.note!r}")
        check("note 进 as_dict（界面靠它显示进度；不进就等于没写）",
              _ch_nt.as_dict().get("note") == "请用微信扫码（服务端给的图片）",
              str(sorted(_ch_nt.as_dict())))
        _ch_nt.expired("二维码已过期，请重新生成")
        check("过期也是「进度」不是「出错」（这一档是安静的：再点一次就好）",
              _ch_nt.phase == _cst.EXPIRED and _ch_nt.error == ""
              and "过期" in _ch_nt.note,
              f"{_ch_nt.phase} {_ch_nt.error!r} {_ch_nt.note!r}")

        # ---- 3) 钉钉：Stream 的几处硬形状
        _ch_pl = _cdt.open_payload("cid", "sec", with_ip=False)
        check("换接入点只要 clientId + clientSecret + 订阅 + ua（多要一个都是多要）",
              set(_ch_pl) == {"clientId", "clientSecret", "subscriptions", "ua"},
              str(sorted(_ch_pl)))
        check("订阅的就是机器人消息那一个话题",
              _ch_pl["subscriptions"] == [{"type": "CALLBACK", "topic": _cdt.BOT_TOPIC}],
              str(_ch_pl["subscriptions"]))
        _ch_ack = _cdt.ack_payload("m1", _cdt.BOT_TOPIC)
        check("ack 帧带 messageId 与 topic（少了钉钉认不出在回哪一条，于是重投）",
              _ch_ack["code"] == 200 and _ch_ack["headers"]["messageId"] == "m1"
              and _ch_ack["headers"]["topic"] == _cdt.BOT_TOPIC, str(_ch_ack))
        check("SYSTEM/disconnect → 断开重连（不做这条，连接会僵在那儿）",
              _cdt.parse_frame({"type": "SYSTEM",
                                "headers": {"topic": "disconnect"}}) == "disconnect", "")
        check("CALLBACK 但不是本频道的话题 → 不 ack 成消息（订阅错了要看得出来）",
              _cdt.parse_frame({"type": "CALLBACK",
                                "headers": {"topic": "/other"}}) == "ignore", "")
        _ch_ev = _cdt.parse_callback({"msgId": "m1", "conversationId": "c1",
                                      "conversationType": "2", "msgtype": "text",
                                      "text": {"content": " @小助理 你好 "},
                                      "senderStaffId": "u1", "senderNick": "张三",
                                      "conversationTitle": "产品群",
                                      "sessionWebhook": "https://x/y"})
        check("群里没有 isInAtList → 不算 @（宁可少回，不在群里刷屏）",
              _ch_ev is None, str(_ch_ev)[:300])
        _ch_ev2 = _cdt.parse_callback({"msgId": "m2", "conversationId": "c1",
                                       "conversationType": "2", "isInAtList": True,
                                       "msgtype": "text",
                                       "text": {"content": " @小助理 你好 "},
                                       "senderStaffId": "u1",
                                       "sessionWebhook": "https://x/y"})
        check("@ 了 → 收下，并去掉了 @ 前缀",
              _ch_ev2 and _ch_ev2["text"] == "你好" and _ch_ev2["kind"] == "room",
              str(_ch_ev2)[:200])
        check("回话用的凭证是报文里的 sessionWebhook（不是我们自己拼的地址）",
              _ch_ev2["reply_token"] == "https://x/y", "")
        check("回话 body 是钉钉认的那个形状",
              _cdt.webhook_body("在") == {"msgtype": "text", "text": {"content": "在"}}, "")
        check("单聊不看 @（只有群里才有这条判据）",
              _cdt.parse_callback({"msgId": "m3", "msgtype": "text",
                                   "text": {"content": "hi"},
                                   "senderStaffId": "u1"})["kind"] == "user", "")

        # ---- 3b) 钉钉 card 模式：模版 ID 必填、变量绑 content、宽度自适应
        #
        # 「md 展示不友好」是用户的原话：钉钉把 markdown 当**源码**显示（``**x**``
        # 原样露出来）。card 模式是**额外支持**（默认仍是文字），所以这里每一条
        # 都是「开关打开时才成立」的判据。
        check("钉钉字段表里多了「卡片模版 ID」，但它不是无条件必填",
              "card_template_id" in _ch_dt["fields"]
              and "card_template_id" not in _ch_dt["required"],
              str(sorted(_ch_dt["fields"])))
        _ch_cardcfg = {"client_id": "c", "client_secret": "s", "card_mode": True}
        check("选了 card 模式却没填模版 ID → 「还没配齐」，且点得出那一项",
              not _ccfg.configured("dingtalk", _ch_cardcfg)
              and any("模版" in x for x in _ccfg.missing("dingtalk", _ch_cardcfg)),
              str(_ccfg.missing("dingtalk", _ch_cardcfg)))
        check("文字模式不因模版 ID 空着而算未配齐；card 模式填了就算配齐",
              _ccfg.configured("dingtalk", {"client_id": "c", "client_secret": "s"})
              and _ccfg.configured("dingtalk", {**_ch_cardcfg,
                                                "card_template_id": "tpl"}), "")
        check("微信没有卡片这条路（界面不该给它摆那个开关）",
              _ccfg.supports_card("dingtalk") and not _ccfg.supports_card("wechat"), "")
        check("card_mode 默认关（「额外支持」不改变老用户看到的东西）",
              _ccfg.public_one("dingtalk", {}).get("card_mode") is False
              and _ccfg.public_one("dingtalk", {}).get("supports_card") is True, "")
        # 第80轮用户拍板：「投放后收尾，先投一张应该是默认行为，不需放到设置」。
        # 于是这两个键**不再是配置** —— 不下发、不收、不落盘。
        check("「投放后收尾」「先投处理中」不再是配置项（内建：不下发、不收、不落盘）",
              "card_finalize" not in _ccfg.public_one("dingtalk", {})
              and "card_progress" not in _ccfg.public_one("dingtalk", {})
              and not any(k in _ccfg.CHANNELS["dingtalk"]["switches"]
                          for k in ("card_finalize", "card_progress")),
              str(sorted(_ccfg.public_one("dingtalk", {}))))
        # 旧 config.json 里还写着这两个键（上一版存下来的）也不能再改变行为：
        # 读盘那一层就剥掉 —— 运行时**根本没有**这两个键。
        _ch_old = Path(_ch_mkdtemp(prefix="aw-cfg80-"))
        (_ch_old / "config.json").write_text(
            '{"channels": {"dingtalk": {"client_id": "c", "client_secret": "s",'
            ' "card_mode": true, "card_template_id": "t",'
            ' "card_finalize": false, "card_progress": false}}}',
            encoding="utf-8")
        _ch_oldone = _ccfg.load(_ch_old).get("dingtalk") or {}
        check("旧 config.json 里残留这两个键 → 读出来就没了（残留不可能再生效）",
              "card_finalize" not in _ch_oldone
              and "card_progress" not in _ch_oldone
              and _ch_oldone.get("card_mode") is True
              and _ch_oldone.get("card_template_id") == "t",
              str(sorted(_ch_oldone)))
        _ch_html = ((Path(_cdt.__file__).resolve().parent.parent
                     / "web" / "index.html").read_text(encoding="utf-8"))
        check("设置页里那两格连 label 带 JS 一起没了（不是只藏 input）",
              "chcfinal" not in _ch_html and "chcprog" not in _ch_html
              and "card_finalize" not in _ch_html
              and "card_progress" not in _ch_html, "")

        _ch_sp_group = _cdt.card_space_id("room", "conv1", "u1")
        _ch_sp_user = _cdt.card_space_id("user", "conv1", "u1")
        check("卡片投放空间：群聊认 openConversationId，单聊认发送者 userId",
              _ch_sp_group == "dtv1.card//IM_GROUP.conv1"
              and _ch_sp_user == "dtv1.card//IM_ROBOT.u1",
              f"{_ch_sp_group} / {_ch_sp_user}")
        check("缺会话 id 就说投不了（空串 —— 不发一份注定失败的 body）",
              _cdt.card_space_id("room", "", "u1") == ""
              and _cdt.card_space_id("user", "conv1", "") == "", "")

        _ch_cb = _cdt.card_body("正文", template_id="tpl1", track_id="trk1",
                                space_id=_ch_sp_group, robot_code="dingbot1",
                                group=True)
        _ch_cbp = (_ch_cb.get("cardData") or {}).get("cardParamMap") or {}
        check("卡片：正文整段绑到模版变量 content 上（拍板的那个变量名）",
              _ch_cbp.get("content") == "正文", str(_ch_cbp))
        check("卡片：宽度默认自适应（config 变量里的 autoLayout）",
              json.loads(_ch_cbp.get("config") or "{}") == {"autoLayout": True},
              str(_ch_cbp.get("config")))
        check("卡片：模版 ID / outTrackId / 投放空间都在报文里",
              _ch_cb.get("cardTemplateId") == "tpl1"
              and _ch_cb.get("outTrackId") == "trk1"
              and _ch_cb.get("openSpaceId") == _ch_sp_group, str(_ch_cb)[:300])
        check("卡片：群聊走 imGroupOpenDeliverModel + robotCode（少这个投不进群）",
              _ch_cb.get("imGroupOpenDeliverModel") == {"robotCode": "dingbot1"}
              and "imRobotOpenDeliverModel" not in _ch_cb, str(_ch_cb)[:300])
        _ch_cb2 = _cdt.card_body("正文", template_id="tpl1", track_id="trk2",
                                 space_id=_ch_sp_user, robot_code="dingbot1",
                                 group=False)
        check("卡片：单聊走 imRobotOpenDeliverModel + robotCode",
              _ch_cb2.get("imRobotOpenDeliverModel") == {"robotCode": "dingbot1"}
              and "imGroupOpenDeliverModel" not in _ch_cb2, str(_ch_cb2)[:300])
        _ch_cb3 = _cdt.card_body("x", template_id="t", track_id="k", space_id="s",
                                 robot_code="r", group=True, adaptive=False)
        check("自适应是可关的（默认开，但不是写死）",
              "config" not in (((_ch_cb3.get("cardData") or {})
                                .get("cardParamMap")) or {}), str(_ch_cb3)[:200])
        check("outTrackId 每次不同（撞名 = 后一张卡把前一张盖掉）",
              _cdt.card_track_id(1, "aa") != _cdt.card_track_id(1, "bb")
              and _cdt.card_track_id(1, "aa") != _cdt.card_track_id(2, "aa"), "")

        # 第78轮：**收尾**。投放只把卡建出来；AI 卡片投出去是流式态（「处理中」），
        # 必须再推一帧 isFinalize 才算生成完 —— 用户报的「一直停在处理中」就是这一步。
        _ch_fb = _cdt.card_finalize_body("正文", track_id="trk1", guid="g1")
        check("收尾报文只有那六个键（不多塞一个没验过的字段）",
              sorted(_ch_fb) == sorted(["outTrackId", "guid", "key", "content",
                                       "isFull", "isFinalize"]), str(sorted(_ch_fb)))
        check("收尾：全量（isFull）+ 收尾（isFinalize），正文绑 content，认同一张卡",
              _ch_fb["isFull"] is True and _ch_fb["isFinalize"] is True
              and _ch_fb["content"] == "正文" and _ch_fb["key"] == _cdt.CARD_KEY
              and _ch_fb["outTrackId"] == "trk1" and _ch_fb["guid"] == "g1",
              str(_ch_fb))
        check("收尾报文是 PUT /v1.0/card/streaming（SDK 里那条 StreamingUpdate）",
              _cdt.CARD_STREAM_API == "https://api.dingtalk.com/v1.0/card/streaming",
              _cdt.CARD_STREAM_API)
        check("「HTTP 200 但 success:false」判成失败（状态码只说请求收到了）",
              _cdt._refused('{"success":false}') is True
              and _cdt._refused('{"success":true}') is False
              and _cdt._refused("not-json") is False, "")

        # 真发一次：**只把网络那一层换掉**，报文与判据全是真的。
        # 卡片这条路现在是**两步**（投放 + 收尾），POST 与 PUT 两条都要接管 ——
        # 只换 POST 的话，收尾那条会真去连 api.dingtalk.com，门就成了会外发的东西。
        _ch_calls = []
        _ch_real_post = _cdt.post_json_status
        _ch_real_put = _cdt.put_json_status

        def _ch_fake_post(url, payload=None, **kw):
            _ch_calls.append((url, payload, kw.get("headers") or {}))
            if url in (_cdt.CARD_API, _cdt.CARD_STREAM_API):
                return 200, "{}"
            return 200, ""

        _ch_cardch = _cdt.DingTalk("dingtalk",
                                   {"client_id": "cid", "client_secret": "sec",
                                    "card_mode": True, "card_template_id": "tpl9",
                                    "robot_code": "dingbot9"})
        _ch_cardch.access_token = lambda: "TOKEN-1"
        _ch_cmsg = {"kind": "room", "conversation_id": "conv9", "user_id": "u9",
                    "reply_token": "https://hook/x", "peer_id": "conv9"}
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_cok, _ch_cinfo = _ch_cardch.send_text(_ch_cmsg, "卡片正文")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        _ch_cardurl = [c for c in _ch_calls if c[0] == _cdt.CARD_API]
        _ch_streamurl = [c for c in _ch_calls if c[0] == _cdt.CARD_STREAM_API]
        check("card 模式下回话走卡片接口（不是 sessionWebhook 的 text）",
              _ch_cok is True and len(_ch_calls) == 2 and bool(_ch_cardurl),
              f"{_ch_cok} {str(_ch_calls)[:240]}")
        check("卡片请求带 accessToken 头（这条接口不认 ticket）",
              bool(_ch_cardurl)
              and _ch_cardurl[0][2].get("x-acs-dingtalk-access-token") == "TOKEN-1",
              str(_ch_cardurl[0][2] if _ch_cardurl else {})[:200])
        _ch_cbody = (_ch_cardurl[0][1] if _ch_cardurl else {}) or {}
        check("卡片请求就是 card_body 那一份（模版 ID 来自配置、正文进 content）",
              _ch_cbody.get("cardTemplateId") == "tpl9"
              and (((_ch_cbody.get("cardData") or {}).get("cardParamMap"))
                   or {}).get("content") == "卡片正文", str(_ch_cbody)[:300])

        check("投出去之后**还要收尾**（PUT /v1.0/card/streaming），且必须是第二步",
              len(_ch_streamurl) == 1 and bool(_ch_cardurl)
              and _ch_calls.index(_ch_cardurl[0]) < _ch_calls.index(_ch_streamurl[0]),
              str([c[0].rsplit("/", 1)[-1] for c in _ch_calls]))
        _ch_fin = (_ch_streamurl[0][1] if _ch_streamurl else {}) or {}
        check("收尾报文：同一张卡（outTrackId）、同一段正文、全量 + 收尾",
              _ch_fin.get("outTrackId") == _ch_cbody.get("outTrackId")
              and _ch_fin.get("key") == _cdt.CARD_KEY
              and _ch_fin.get("content") == "卡片正文"
              and _ch_fin.get("isFull") is True
              and _ch_fin.get("isFinalize") is True, str(_ch_fin)[:300])
        check("收尾也带 accessToken 头（同一条身份），guid 非空",
              bool(_ch_streamurl)
              and _ch_streamurl[0][2].get("x-acs-dingtalk-access-token") == "TOKEN-1"
              and bool(_ch_fin.get("guid")),
              str(_ch_streamurl[0][2] if _ch_streamurl else {})[:200])

        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_cardch.send_text(_ch_cmsg, "卡片正文")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        _ch_g2 = [c[1].get("guid") for c in _ch_calls
                  if c[0] == _cdt.CARD_STREAM_API]
        check("guid 每次新起一份（复用会让钉钉把两段当成同一次流式）",
              bool(_ch_g2) and _ch_g2[0] != _ch_fin.get("guid"),
              f"{_ch_fin.get('guid')} / {_ch_g2}")

        _ch_notpl = _cdt.DingTalk("dingtalk", {"client_id": "cid",
                                               "client_secret": "sec",
                                               "card_mode": True})
        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_nok, _ch_ninfo = _ch_notpl.send_card(_ch_cmsg, "正文")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("card 模式没有模版 ID → 明确拒绝，且一个请求都不发（不猜）",
              _ch_nok is False and "模版" in str(_ch_ninfo.get("error") or "")
              and not _ch_calls, f"{_ch_ninfo} / {len(_ch_calls)} 次请求")

        # 卡片接口失败 → 退回文字：一句话不该因为「卡片没发出去」整条丢掉。
        _ch_calls.clear()

        def _ch_fail_post(url, payload=None, **kw):
            _ch_calls.append((url, payload, kw.get("headers") or {}))
            if url == _cdt.CARD_API:
                return 400, '{"code":"InvalidTemplateId"}'
            return 200, ""

        try:
            _cdt.post_json_status = _ch_fail_post
            _cdt.put_json_status = _ch_fail_post
            _ch_fok, _ch_finfo = _ch_cardch.send_text(_ch_cmsg, "卡片正文")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        _ch_hooks = [c for c in _ch_calls if c[0] != _cdt.CARD_API]
        _ch_ftext = (((_ch_hooks[0][1] or {}).get("text") or {}).get("content")
                     if _ch_hooks else "")
        check("卡片发不出去 → 仍用 sessionWebhook 把话送到（且说清为什么）",
              _ch_fok is True and bool(_ch_hooks)
              and "卡片投放失败" in _ch_ftext and _ch_ftext.rstrip().endswith("卡片正文"),
              f"{_ch_fok} {_ch_ftext[:120]!r}")
        check("退回文字时正文类型仍然是 msgtype: text（不是把卡片塞进 webhook）",
              bool(_ch_hooks) and (_ch_hooks[0][1] or {}).get("msgtype") == "text",
              str((_ch_hooks[0][1] if _ch_hooks else {}))[:160])

        # 收尾失败 = 这条卡片路没走通：卡还在转圈，人看不见正文。
        def _ch_fin_fail(url, payload=None, **kw):
            # 只让**收尾**那条失败：投放与 sessionWebhook 都成功，才看得出回退的是
            # 哪一步（把整条都弄成 500，回退文字那条判据会因为 webhook 也失败而假红）。
            _ch_calls.append((url, payload, kw.get("headers") or {}))
            if url == _cdt.CARD_STREAM_API:
                return 500, '{"success":false}'
            return 200, "{}"

        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fin_fail
            _cdt.put_json_status = _ch_fin_fail
            _ch_dok, _ch_dinfo = _ch_cardch.send_card(_ch_cmsg, "卡片正文")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("收尾失败 → send_card 说「没送到」，且 sent 停在 0（那一块不算看见）",
              _ch_dok is False and "收尾" in str(_ch_dinfo.get("error") or "")
              and int(_ch_dinfo.get("sent") or 0) == 0, str(_ch_dinfo)[:240])

        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fin_fail
            _cdt.put_json_status = _ch_fin_fail
            _ch_ffok, _ch_ffinfo = _ch_cardch.send_text(_ch_cmsg, "卡片正文")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        _ch_ffhooks = [c for c in _ch_calls
                       if c[0] not in (_cdt.CARD_API, _cdt.CARD_STREAM_API)]
        _ch_fftext = (((_ch_ffhooks[0][1] or {}).get("text") or {}).get("content")
                      if _ch_ffhooks else "")
        check("收尾失败 → 同样退回文字（不然人只看见一张转圈的卡）",
              _ch_ffok is True and bool(_ch_ffhooks) and "收尾" in _ch_fftext
              and _ch_fftext.rstrip().endswith("卡片正文"),
              f"{_ch_ffok} {_ch_fftext[:120]!r}")

        def _ch_refused_post(url, payload=None, **kw):
            _ch_calls.append((url, payload, kw.get("headers") or {}))
            if url == _cdt.CARD_API:
                return 200, '{"success":false,"result":{}}'
            return 200, "{}"

        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_refused_post
            _cdt.put_json_status = _ch_refused_post
            _ch_rok, _ch_rinfo = _ch_cardch.send_card(_ch_cmsg, "正文")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("投放回了 success:false → 当场判失败，也不再发那第二个请求",
              _ch_rok is False and "投放失败" in str(_ch_rinfo.get("error") or "")
              and not [c for c in _ch_calls if c[0] == _cdt.CARD_STREAM_API],
              str(_ch_rinfo)[:240])

        # 第80轮：普通卡片模版（不吃流式）**不靠开关**，靠平台自己说。
        # 收尾被 400 拒 = 这个模版不是 AI 卡片：正文已经随投放进去了（投出去就是最终态），
        # 按**送到了**算并记住它 —— 此后连收尾帧都不发。
        _ch_plain = _cdt.DingTalk("dingtalk",
                                  {"client_id": "cid", "client_secret": "sec",
                                   "card_mode": True, "card_template_id": "tplP"})
        _ch_plain.access_token = lambda: "TOKEN-1"

        def _ch_plain_post(url, payload=None, **kw):
            _ch_calls.append((url, payload, kw.get("headers") or {}))
            if url == _cdt.CARD_STREAM_API:
                return 400, '{"code":"InvalidTemplateId"}'
            return 200, "{}"

        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_plain_post
            _cdt.put_json_status = _ch_plain_post
            _ch_qok, _ch_qinfo = _ch_plain.send_card(_ch_cmsg, "卡片正文")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("普通卡片模版：收尾被 400 拒 → 记成「不吃流式」、按**送到了**算（不退回文字）",
              _ch_qok is True and _ch_qinfo.get("no_streaming") is True
              and "tplP" in _ch_plain._no_streaming
              and bool([c for c in _ch_calls if c[0] == _cdt.CARD_API]),
              f"{_ch_qok} {str(_ch_qinfo)[:240]}")

        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_plain_post
            _cdt.put_json_status = _ch_plain_post
            _ch_q2ok, _ch_q2info = _ch_plain.send_card(_ch_cmsg, "卡片正文2")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("记下来之后：**一个收尾请求都不发**（只投放一阶段）",
              _ch_q2ok is True
              and len([c for c in _ch_calls if c[0] == _cdt.CARD_API]) == 1
              and not [c for c in _ch_calls if c[0] == _cdt.CARD_STREAM_API],
              str([c[0].rsplit("/", 1)[-1] for c in _ch_calls]))

        # 反向：401 / 5xx **不能**被当成「模版不吃流式」—— 那是 token 过期 / 平台抖动。
        # 记错了，一张好用的 AI 卡片会此后永久走一阶段（卡永远转圈）。
        _ch_tok = _cdt.DingTalk("dingtalk",
                                {"client_id": "cid", "client_secret": "sec",
                                 "card_mode": True, "card_template_id": "tpl401"})
        _ch_tok.access_token = lambda: "TOKEN-1"

        def _ch_401_post(url, payload=None, **kw):
            _ch_calls.append((url, payload, kw.get("headers") or {}))
            if url == _cdt.CARD_STREAM_API:
                return 401, '{"code":"InvalidAuthentication"}'
            return 200, "{}"

        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_401_post
            _cdt.put_json_status = _ch_401_post
            _ch_tokok, _ch_tokinfo = _ch_tok.send_card(_ch_cmsg, "卡片正文")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("收尾 401（token 过期）→ 说没送到（sent=0），但**不**记成「模版不吃流式」",
              _ch_tokok is False and int(_ch_tokinfo.get("sent") or 0) == 0
              and "tpl401" not in _ch_tok._no_streaming,
              f"{_ch_tokok} {str(_ch_tokinfo)[:200]}")

        # 第79轮：**中间态**。用户原话「最终渲染是正常的，但似乎没有收到『处理中』
        # 这个状态」—— 原来卡片是**生成完之后**才一次投出去的：人先看到一片空白，
        # 再突然出现一张完整答案。现在消息一到先投一张占位卡，回答好了再收尾成正文。
        _ch_pmsg = dict(_ch_cmsg)
        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_pok, _ch_pinfo = _ch_cardch.send_progress(_ch_pmsg)
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        _ch_ppost = [c for c in _ch_calls if c[0] == _cdt.CARD_API]
        _ch_pparam = ((((_ch_ppost[0][1] if _ch_ppost else {}).get("cardData")) or {})
                      .get("cardParamMap")) or {}
        check("处理中：消息一到就投一张占位卡，正文是「处理中…」，且**只投放、不收尾**",
              _ch_pok is True and len(_ch_ppost) == 1
              and not [c for c in _ch_calls if c[0] == _cdt.CARD_STREAM_API]
              and _ch_pparam.get("content") == _cdt.CARD_PENDING,
              f"{_ch_pok} {_ch_pparam}")
        check("处理中：占位卡也走自适应宽度（不然那行字会挤成一列）",
              json.loads(_ch_pparam.get("config") or "{}") == {"autoLayout": True},
              str(_ch_pparam.get("config")))
        check("处理中：那张卡的 outTrackId 记回 msg 上（下一步收尾认它）",
              bool(_ch_ppost)
              and _ch_pmsg.get("_card_track") == _ch_ppost[0][1].get("outTrackId"),
              str(_ch_pmsg.get("_card_track")))

        # 回答到了 → **收尾同一张卡**，不再投第二张。
        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_rok, _ch_rinfo = _ch_cardch.send_text(_ch_pmsg, "真回答")
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        _ch_rpost = [c for c in _ch_calls if c[0] == _cdt.CARD_API]
        _ch_rstream = [c for c in _ch_calls if c[0] == _cdt.CARD_STREAM_API]
        check("回答到了 → 收尾那张**已经投出去的**卡（同一个 outTrackId，不投第二张）",
              _ch_rok is True and not _ch_rpost and len(_ch_rstream) == 1
              and _ch_rstream[0][1].get("outTrackId")
              == _ch_ppost[0][1].get("outTrackId")
              and _ch_rstream[0][1].get("content") == "真回答"
              and _ch_rstream[0][1].get("isFull") is True
              and _ch_rstream[0][1].get("isFinalize") is True,
              f"{_ch_rok} {str(_ch_rstream)[:240]}")
        check("收尾之后把 msg 上的 track 抹掉（不然下一块会盖回同一张卡）",
              "_card_track" not in _ch_pmsg, str(_ch_pmsg)[:160])

        # 超长回答：第一块盖占位卡，剩下的块各投各的（一张卡装不下 4000 字以上）。
        _ch_lmsg = dict(_ch_cmsg)
        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_cardch.send_progress(_ch_lmsg)
            _ch_ltrack = str(_ch_lmsg.get("_card_track") or "")
            _ch_calls.clear()
            _ch_lok, _ch_linfo = _ch_cardch.send_text(
                _ch_lmsg, "长" * (_cdt.TEXT_CHUNK + 50))
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        _ch_lpost = [c for c in _ch_calls if c[0] == _cdt.CARD_API]
        _ch_lstream = [c for c in _ch_calls if c[0] == _cdt.CARD_STREAM_API]
        check("超长回答：第一块收尾占位卡，其余块各投各的（1 次投放 + 2 次收尾）",
              _ch_lok is True and len(_ch_lpost) == 1 and len(_ch_lstream) == 2
              and _ch_lstream[0][1].get("outTrackId") == _ch_ltrack,
              f"{_ch_lok} POST={len(_ch_lpost)} PUT={len(_ch_lstream)}")

        # 占位卡投不出去：只是「这一声没发出来」，不留 track、不抛。
        _ch_fmsg = dict(_ch_cmsg)
        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fail_post
            _cdt.put_json_status = _ch_fail_post
            _ch_fpok, _ch_fpinfo = _ch_cardch.send_progress(_ch_fmsg)
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("占位卡投不出去 → 如实说没成、msg 上不留 track（回答照常新建一张卡）",
              _ch_fpok is False and "投放失败" in str(_ch_fpinfo.get("error") or "")
              and "_card_track" not in _ch_fmsg, str(_ch_fpinfo)[:200])

        # 文字模式：没有中间态这条路（一个请求都不发，且说清是 skipped、不是失败）。
        _ch_plainmode = _cdt.DingTalk("dingtalk",
                                      {"client_id": "cid", "client_secret": "sec",
                                       "card_template_id": "tpl9"})
        _ch_plainmode.access_token = lambda: "TOKEN-1"
        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_npok, _ch_npinfo = _ch_plainmode.send_progress(dict(_ch_cmsg))
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("文字模式（card_mode 关）→ 一个请求都不发，且说清是 skipped（不是失败）",
              _ch_npok is False and not _ch_calls
              and bool(_ch_npinfo.get("skipped")), str(_ch_npinfo)[:200])

        # 第81轮：**超时不再「说话」**。用户原话：「这一句没等到结果（等了太久也没等到
        # 这一轮的结果）。要不要再问一次？ —— 这些话术现在不需要了，因为卡片已经有
        # 状态了」。判据：**有状态位就让状态位说**（卡片收尾成错误态），没有才用文字。
        _ch_norm = _cdt.card_finalize_body("正文", track_id="t1", guid="g1")
        _ch_errm = _cdt.card_finalize_body("", track_id="t1", guid="g1", error=True)
        check("正常收尾报文仍然只有六个键（isError 不填 —— 填了等于告诉平台这张卡烂尾）",
              sorted(_ch_norm) == ["content", "guid", "isFinalize", "isFull", "key",
                                   "outTrackId"], str(sorted(_ch_norm)))
        check("「这一轮不会有正文」的收尾多带 isError: true（其余一模一样）",
              _ch_errm.get("isError") is True
              and sorted(set(_ch_errm) - set(_ch_norm)) == ["isError"]
              and _ch_errm.get("isFinalize") is True, str(sorted(_ch_errm)))

        _ch_smsg = dict(_ch_cmsg)
        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_cardch.send_progress(_ch_smsg)
            _ch_strack = str(_ch_smsg.get("_card_track") or "")
            _ch_calls.clear()
            _ch_sok, _ch_sinfo = _ch_cardch.send_status(_ch_smsg, error=True)
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        _ch_spost = [c for c in _ch_calls if c[0] == _cdt.CARD_API]
        _ch_sput = [c for c in _ch_calls if c[0] == _cdt.CARD_STREAM_API]
        check("超时：只在**那张已经在转的卡**上收尾（0 次投放、1 次收尾）",
              _ch_sok is True and not _ch_spost and len(_ch_sput) == 1,
              f"{_ch_sok} POST={len(_ch_spost)} PUT={len(_ch_sput)}")
        check("超时收尾：同一个 outTrackId + isError + isFinalize（那张卡才算真结束）",
              bool(_ch_sput)
              and _ch_sput[0][1].get("outTrackId") == _ch_strack
              and _ch_sput[0][1].get("isError") is True
              and _ch_sput[0][1].get("isFinalize") is True
              and _ch_sput[0][1].get("content") == _cdt.CARD_FAILED,
              str(_ch_sput)[:240])
        check("收尾之后这张卡就结了（track 抹掉，免得后面又盖回它）",
              "_card_track" not in _ch_smsg, str(_ch_smsg)[:160])

        # 三种「没有状态位」：一个请求都不发，且说清是 skipped（上层据此退回文字）。
        for _ch_tag2, _ch_ch2, _ch_m2 in (
                ("文字模式", _ch_plainmode, dict(_ch_cmsg)),
                ("这个会话上没有正在转的卡", _ch_cardch, dict(_ch_cmsg)),
                ("模版不吃流式", _ch_plain, dict(_ch_cmsg))):
            _ch_calls.clear()
            try:
                _cdt.post_json_status = _ch_fake_post
                _cdt.put_json_status = _ch_fake_post
                _ch_nok2, _ch_ninfo2 = _ch_ch2.send_status(_ch_m2, error=True)
            finally:
                _cdt.post_json_status = _ch_real_post
                _cdt.put_json_status = _ch_real_put
            check(f"没有状态位（{_ch_tag2}）→ 什么也不发，且说清是 skipped（不是失败）",
                  _ch_nok2 is False and not _ch_calls
                  and bool(_ch_ninfo2.get("skipped")), f"{_ch_ninfo2} / {len(_ch_calls)}")

        # 收尾也失败：如实说没成，但 **track 留着** —— 退回的那句话走 send_card 时认它，
        # 于是那张还在转的卡被同一段话收掉（不然它永远转圈）。
        def _ch_put500(url, payload=None, **kw):
            _ch_calls.append((url, payload, kw.get("headers") or {}))
            return 500, '{"success":false,"message":"boom"}'

        _ch_fmsg2 = dict(_ch_cmsg)
        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_cardch.send_progress(_ch_fmsg2)
            _ch_calls.clear()
            _cdt.put_json_status = _ch_put500
            _ch_fok2, _ch_finfo2 = _ch_cardch.send_status(_ch_fmsg2, error=True)
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("超时收尾也失败（500）→ 说没成，但 **track 留着**（文字回退能收掉同一张卡）",
              _ch_fok2 is False and "_card_track" in _ch_fmsg2
              and _ch_cardch._streaming is True,
              f"{_ch_fok2} {str(_ch_finfo2)[:160]}")

        # 已知不吃流式的模版：**不许**投占位卡 —— 投了没人收尾，会永远转圈。
        _ch_calls.clear()
        try:
            _cdt.post_json_status = _ch_fake_post
            _cdt.put_json_status = _ch_fake_post
            _ch_nfpok, _ch_nfpinfo = _ch_plain.send_progress(dict(_ch_cmsg))
        finally:
            _cdt.post_json_status = _ch_real_post
            _cdt.put_json_status = _ch_real_put
        check("已知不吃流式的模版 → 不投占位卡（投了没人收，那张卡永远转圈）",
              _ch_nfpok is False and not _ch_calls
              and "流式" in str(_ch_nfpinfo.get("skipped") or ""),
              str(_ch_nfpinfo)[:200])

        # ---- 4) 微信：iLink 的几处硬形状
        _ch_w1 = _cwc.parse_inbound({"message_type": 1, "from_user_id": "u1",
                                     "context_token": "ct", "msg_id": "w1",
                                     "item_list": [{"type": 1,
                                                    "text_item": {"text": " 你好 "}}]})
        check("个人微信的消息解析成与钉钉同构的那几个字段（回信凭证是 context_token）",
              _ch_w1 and _ch_w1["text"] == "你好" and _ch_w1["kind"] == "user"
              and _ch_w1["reply_token"] == "ct" and _ch_w1["peer_id"] == "u1",
              str(_ch_w1)[:200])
        check("机器人自己发出去的那条（message_type=2）不再当成用户说的",
              _cwc.parse_inbound({"message_type": 2, "from_user_id": "u1",
                                  "item_list": [{"type": 1,
                                                 "text_item": {"text": "你好"}}]}) is None,
              "否则会自己跟自己聊下去")
        _ch_w2 = _cwc.parse_inbound({"message_type": 1, "from_user_id": "u1",
                                     "group_id": "g1", "context_token": "ct",
                                     "item_list": [{"image_item": {"media": {}}},
                                                   {"type": 1,
                                                    "text_item": {"text": "看图"}}]})
        check("图片只留占位符（这一版不做媒体 —— 说清楚比默默丢掉好）",
              _ch_w2["text"] == "[图片]\n看图" and _ch_w2["kind"] == "room",
              repr(_ch_w2["text"]))
        check("语音优先用它自带的识别文案（没有才给占位符）",
              _cwc.extract_text([{"voice_item": {"text_item": {"text": "在吗"}}}]) == "在吗"
              and _cwc.extract_text([{"voice_item": {}}]) == "[语音]", "")
        _ch_parts = _cwc.split_text("a" * 250, limit=100)
        check("长回答按行切、每段不超上限（超了平台会截断，人就看不到后半句）",
              "".join(_ch_parts) == "a" * 250 and all(len(x) <= 100 for x in _ch_parts),
              str([len(x) for x in _ch_parts]))
        _ch_sp = _cwc.send_payload("u1", "ct", "在")
        _ch_m = _ch_sp["msg"]
        check("发消息的 body 是微信认的那个形状（2=BOT、2=FINISH、带 context_token）",
              _ch_m["to_user_id"] == "u1" and _ch_m["message_type"] == 2
              and _ch_m["message_state"] == 2 and _ch_m["context_token"] == "ct"
              and _ch_m["item_list"] == [{"type": 1, "text_item": {"text": "在"}}],
              str(_ch_m)[:300])
        check("每条一个 client_id（重发同一条对方会看到两条，这接口不幂等）",
              _cwc.send_payload("u1", "ct", "在")["msg"]["client_id"]
              != _ch_m["client_id"], "")
        _ch_h1 = _cwc.make_headers("tok")
        _ch_h2 = _cwc.make_headers("tok")
        check("请求头带 Bearer，且每次一个随机 X-WECHAT-UIN（防重放）",
              _ch_h1["Authorization"] == "Bearer tok"
              and _ch_h1["AuthorizationType"] == "ilink_bot_token"
              and _ch_h1["X-WECHAT-UIN"] != _ch_h2["X-WECHAT-UIN"], str(_ch_h1)[:200])

        # ---- 5) 二维码：一张能扫的真图
        _ch_qm = _cqre.encode_matrix("https://liteapp.weixin.qq.com/q/abc")
        check("二维码矩阵装得下那段 URL，且是规范的方形边长（21 + 4n）",
              _ch_qm and (len(_ch_qm) - 21) % 4 == 0 and len(_ch_qm) >= 21,
              str(len(_ch_qm or [])))
        check("三个定位图形对得上（它们错了，码就是废的）",
              _ch_qm and all(_ch_qm[0][i] for i in range(7))
              and all(_ch_qm[len(_ch_qm) - 1][i] for i in range(7))
              and _ch_qm[0][0] and _ch_qm[0][6], "")
        _ch_png = _cqr.matrix_to_png(_ch_qm, scale=2, quiet=1)
        check("矩阵能出成一张真 PNG（魔数 + 有内容）",
              _ch_png[:8] == _cqr.PNG_MAGIC and len(_ch_png) > 200, str(len(_ch_png)))
        _ch_same, _ch_note1 = _cqr.content_to_png(_ch_b64.b64encode(_ch_png).decode())
        check("服务端给的是 base64 图片时**原样交出去**（不重画一个像素）",
              _ch_same == _ch_png and "服务端" in _ch_note1, _ch_note1)
        _ch_url, _ch_note2 = _cqr.content_to_png("https://liteapp.weixin.qq.com/q/abc")
        check("服务端给的是一段 URL 时本地编码成图（否则设置页上是一块空白）",
              _ch_url[:8] == _cqr.PNG_MAGIC and len(_ch_url) > 200,
              f"{len(_ch_url)} {_ch_note2}")
        check("空内容 → 不出图（不是一张扫不出东西的码）",
              _cqr.content_to_png("")[0] == b"", "")

        # ---- 6) 票据：pid + turnId 双命中
        _ch_b = _cbus.Bus()
        _ch_t1 = _ch_b.open("assistant", "dingtalk:user:a")
        _ch_b.tell({"type": "turn.started", "pid": "assistant",
                    "data": {"turnId": "T1"}})
        check("turn.started 把票绑到这一轮", _ch_t1.turn_id == "T1", _ch_t1.turn_id)
        check("别的 pid 的完成事件不结算这张票（否则会把别人的话回出去）",
              _ch_b.tell({"type": "turn.completed", "pid": "other",
                          "data": {"turnId": "T1", "text": "别人的回答"}}) == [], "")
        check("同一个 pid、别的 turnId 也不结算（不按 pid 泛化）",
              _ch_b.tell({"type": "turn.completed", "pid": "assistant",
                          "data": {"turnId": "T9", "text": "别人的回答"}}) == []
              and not _ch_t1.settled, "")
        _ch_got = _ch_b.tell({"type": "turn.completed", "pid": "assistant",
                              "data": {"turnId": "T1", "text": "你好",
                                       "status": "completed"}})
        check("双命中才结算，拿到的正是这一轮的原文",
              len(_ch_got) == 1 and _ch_got[0][0] is _ch_t1
              and _ch_got[0][0].text == "你好", str(len(_ch_got)))
        _ch_t2 = _ch_b.open("assistant", "dingtalk:user:b")
        _ch_t2.opened = _ch_now() - (_cbus.TTL + 1)
        check("送进去却没开起来的那张票会过期（要有人被告知）",
              list(_ch_b.expire()) == [_ch_t2], "")

        # ---- 7) 组句与映射
        check("对话的键只用 id（昵称会变，id 不会）",
              _crt.peer_key("wechat", "user", "u1") == "wechat:user:u1", "")
        check("会话标题一眼看得出是谁",
              _crt.title_for("微信（个人号）", "张三", "user") == "微信（个人号） · 张三", "")
        _ch_wire = {"code": -32012, "message": "overloaded",
                    "data": {"reason": "MODEL_OVERLOADED", "retryable": True,
                             "detail": {"upstream": "rate-limited: 60 rpm"}}}
        _ch_out = _ch_compose({"status": "failed", "error": _ch_wire})
        check("IM 里那条失败回执也是原样（四个字段都在）",
              all(x in _ch_out for x in ("overloaded", "MODEL_OVERLOADED", "true",
                                         "rate-limited: 60 rpm")), _ch_out[:300])
        check("被取消的那一轮不回答案，只回一句记号",
              "取消" in _ch_compose({"status": "cancelled", "text": "答案",
                                     "retracted": True}), "")
        check("成功就是模型说的那句话（不加工）",
              _ch_compose({"status": "completed", "text": "  你好  "}) == "你好", "")

        # ---- 8) 接口层：真跑一次投递（假 Hub、真 config.json）
        class _ChHub:
            def __init__(self):
                self.sent = []
                self.n = 0

            def switch(self, pid, sid):
                return {"status": "ok", "sid": sid}

            def new_session(self, pid, title=""):
                self.n += 1
                return {"status": "ok", "sid": "s%d" % self.n, "title": title}

            def send_turn(self, pid, text, images=None):
                self.sent.append((pid, text))
                return {"status": "ok", "turnId": "T%d" % len(self.sent)}

        class _ChRt:
            def __init__(self):
                self.evs = []
                self.q = None

            def publish(self, kind, **kw):
                self.evs.append((kind, kw))

            def subscribe(self):
                import queue as _q
                self.q = _q.Queue()
                return self.q

            def unsubscribe(self, q):
                return None

        _ccfg.save(_ch_root, "wechat", {"enabled": True})
        _ch_hub, _ch_rt = _ChHub(), _ChRt()
        _ch_mgr = _ChManager(_ch_rt, _ch_hub, _ch_root)
        check("扫码类频道、盘上没有 token → 状态里说「待扫码」",
              _ch_mgr._needs_login("wechat") is True
              and _ch_mgr._needs_login("dingtalk") is False, "")
        _ch_msg = {"text": "你好", "kind": "user", "peer_id": "u1", "display": "张三",
                   "user_id": "u1", "msg_id": "w1", "reply_token": "ct"}
        _ch_r = _ch_mgr._deliver("wechat", _ch_msg)
        check("一条进来的话交给小助理（pid 就是拍板的 assistant）",
              _ch_r["status"] == "ok" and _ch_hub.sent == [("assistant", "你好")],
              str(_ch_r)[:200])
        check("这个对话在 config 之外单独记了映射（一对话一会话）",
              bool(_ch_mgr.router.lookup("wechat:user:u1")), "")
        _ch_before = len(_ch_hub.sent)
        _ch_mgr.start()                    # 投递现在在**自己的线程**上，所以得等它
        _ch_mgr._on_message("wechat", _ch_msg)
        _ch_mgr._on_message("wechat", _ch_msg)
        _ch_mgr.wait_idle(5.0)
        check("同一条 msgId 重投 → 只投递一次（平台会重投，不去重就是十条一样的消息）",
              len(_ch_hub.sent) == _ch_before + 1, str(_ch_hub.sent))
        _ch_mgr.stop()

        # ---- 9) 票据必须绑在**这一轮**上（第70轮的真 bug：除第一条外钉钉全没回复）
        #
        # 真日志（logs/events.jsonl）给出的链子：票据绑了一个**已经结束**的 turnId，
        # 于是 turn.completed 双命中永远对不上，只能等 300 秒 TTL —— 用户看到的就是
        # 「第一条有回复，后面全没有」。门就从那个错的地方开始摆：
        from .link import new_turn_id as _ch_nti

        class _ChTurn:
            def __init__(self, tid: str):
                self.turn_id = tid
                self.done = True

        _ch_prev = _ChTurn("T1")
        check("上一轮的名字不能当成这一轮的（同一个对象 → 空串）",
              _ch_nti(_ch_prev, _ch_prev) == "" and _ch_nti(_ch_prev, None) == "", "")
        check("新的一轮才认它自己的名字", _ch_nti(_ch_prev, _ChTurn("T2")) == "T2", "")
        _ch_lsrc = (Path(__file__).parent / "link.py").read_text(encoding="utf-8")
        _ch_st = _ch_lsrc.split("def send_turn", 1)[-1].split("def wait_idle", 1)[0]
        check("send_turn 走 new_turn_id，不再直接读 self._turn 的 turn_id",
              "new_turn_id(prev" in _ch_st and 'getattr(turn, "turn_id"' not in _ch_st,
              _ch_st[:200])

        _cb = _cbus.Bus()
        _cb.tell({"type": "turn.completed", "pid": "assistant",
                  "data": {"turnId": "T1", "status": "completed", "text": "上一轮"}})
        _cbt = _cb.open("assistant", "k")
        _cbt.turn_id = "T1"                # 旧投递代码就是这样把过期 id 写上来的
        _cb.tell({"type": "turn.started", "pid": "assistant", "data": {"turnId": "T2"}})
        check("票绑在一个**已经结束**的轮上 → 下一轮开始时改绑（这一层自己站住）",
              _cbt.turn_id == "T2", _cbt.turn_id)
        _cbgot = _cb.tell({"type": "turn.completed", "pid": "assistant",
                           "data": {"turnId": "T2", "status": "completed", "text": "这一轮"}})
        check("改绑之后就能被那一轮结算（不再等 300 秒 TTL）",
              len(_cbgot) == 1 and _cbgot[0][0] is _cbt
              and _cbgot[0][1]["text"] == "这一轮", str(_cbgot)[:200])

        _cb2 = _cbus.Bus()
        _cbt2 = _cb2.open("assistant", "k")
        _cbt2.turn_id = "T9"
        check("双命中仍然守着：别的轮完成结算不了这张票（防「把 A 的话回给 B」）",
              _cb2.tell({"type": "turn.completed", "pid": "assistant",
                         "data": {"turnId": "T8", "status": "completed",
                                  "text": "别人的"}}) == [], "")
        _cb3 = _cbus.Bus()
        _cbt3 = _cb3.open("assistant", "k")
        _cbt3.turn_id = "T7"
        _cbgot3 = _cb3.tell({"type": "turn.failed", "pid": "assistant",
                             "data": {"turnId": "T7",
                                      "error": {"code": -32012, "message": "overloaded"}}})
        check("带 turnId 的 turn.failed 也能结算（否则票要挂满 TTL 才说「没等到」）",
              len(_cbgot3) == 1 and _cbgot3[0][0].status == "failed", str(_cbgot3)[:200])

        class _ChHubStale(_ChHub):
            """模拟第70轮的坏投递：send_turn 带回**上一轮**的名字。"""

            def send_turn(self, pid, text, images=None):
                self.sent.append((pid, text))
                return {"status": "ok", "turnId": "T_OLD"}

        class _ChChan:
            name = "wechat"

            def __init__(self):
                self.out = []

            def send_text(self, msg, text):
                self.out.append(str(text))
                return True, {"http": 200}

        _ch_hub3 = _ChHubStale()
        _ch_mgr3 = _ChManager(_ChRt(), _ch_hub3, _ch_root)
        _ch_chan = _ChChan()
        _ch_mgr3.chans["wechat"] = _ch_chan
        _ch_mgr3.bus.tell({"type": "turn.completed", "pid": "assistant",
                           "data": {"turnId": "T_OLD", "status": "completed",
                                    "text": "上一轮"}})
        _ch_msg3 = {"text": "第二句", "kind": "user", "peer_id": "u3", "display": "张三",
                    "user_id": "u3", "msg_id": "w9", "reply_token": "ct"}
        _ch_mgr3._deliver("wechat", _ch_msg3)
        _ch_tick = _ch_mgr3.bus.pending()[0]
        check("投递带回来的名字写进票据（正常路径）", _ch_tick.turn_id == "T_OLD",
              _ch_tick.turn_id)
        _ch_mgr3.bus.tell({"type": "turn.started", "pid": "assistant",
                           "data": {"turnId": "T_NEW"}})
        check("过期的名字在下一轮开始时被改掉（自愈，不指望投递侧永远对）",
              _ch_tick.turn_id == "T_NEW", _ch_tick.turn_id)
        _ch_end = _ch_mgr3.bus.tell({"type": "turn.completed", "pid": "assistant",
                                     "data": {"turnId": "T_NEW", "status": "completed",
                                              "text": "这一轮的回答"}})
        if _ch_end:
            _ch_mgr3._reply(*_ch_end[0])
        check("这一轮的回答真的发回了那个会话（就是用户没收到的那一句）",
              _ch_chan.out == ["这一轮的回答"], str(_ch_chan.out))
        _ch_mgr3.stop()

        # ---- 9c) 超时：状态由频道自己担（第81轮用户拍板）
        #
        # 「这一句没等到结果（…）。要不要再问一次？」这句话术不要了 —— 卡片本来
        # 就是状态位。判据：有状态位就让状态位说；没有才退回一句话（那里不发，
        # 人就永远等不到任何回应）。
        class _ChStatusChan(_ChChan):
            """会认「状态位」的频道（钉钉 AI 卡片就是这个角色）。"""

            name = "dingtalk"

            def __init__(self):
                super().__init__()
                self.status = []
                self.texts = []

            def send_progress(self, msg, text=""):
                return True, {"pending": "处理中…"}

            def send_status(self, msg, error=False):
                self.status.append(bool(error))
                return True, {"http": 200}

            def send_text(self, msg, text):
                self.texts.append(str(text))
                return True, {"http": 200}

        class _ChNoStatusChan(_ChStatusChan):
            """没有状态位的频道（个人微信：一条文字出去就是一句话）。"""

            name = "wechat"

            def send_status(self, msg, error=False):
                return False, {"skipped": "这条频道没有「状态位」"}

        def _ch_expire_once(chan):
            """投一句、把它拨老，让对账线程把它当超时结算掉。"""
            mgr = _ChManager(_ChRt(), _ChHub(), _ch_root)
            mgr.chans[chan.name] = chan
            mgr.start()
            try:
                mgr._deliver(chan.name, {"text": "会超时的那一句", "kind": "user",
                                         "peer_id": "u8", "display": "王五",
                                         "user_id": "u8", "msg_id": "w8",
                                         "reply_token": "ct"})
                tick = mgr.bus.pending()[0]
                tick.opened = _ch_now() - (_cbus.TTL + 1)
                end = _ch_now() + 5.0
                while _ch_now() < end and not (chan.status or chan.texts):
                    time.sleep(0.05)
            finally:
                mgr.stop()

        _ch_sc = _ChStatusChan()
        _ch_expire_once(_ch_sc)
        check("超时：卡片正在转 → 只在卡片上收尾（error=True），**一个字都不发**",
              _ch_sc.status == [True] and _ch_sc.texts == [],
              f"{_ch_sc.status} {_ch_sc.texts}")

        _ch_nc = _ChNoStatusChan()
        _ch_expire_once(_ch_nc)
        check("超时：没有状态位的频道（微信）→ 仍然发一句话（不发就永远没人知道）",
              len(_ch_nc.texts) == 1 and not _ch_nc.status, str(_ch_nc.texts)[:200])
        check("那句话里不再有「要不要再问一次」这套话术（第81轮用户拍的）",
              bool(_ch_nc.texts) and "再问一次" not in _ch_nc.texts[0]
              and "没有回来" in _ch_nc.texts[0], str(_ch_nc.texts)[:200])

        _ch_mgr4 = _ChManager(_ChRt(), _ChHub(), _ch_root)
        _ch_mgr4._on_message("wechat", {"text": "第三句", "kind": "user",
                                        "peer_id": "u4", "msg_id": "w11"})
        check("频道读线程上只入队、不投递（钉钉只等 3 秒 ack，读线程不能停在那儿）",
              _ch_mgr4._inbox.qsize() == 1 and _ch_mgr4.wait_idle(0.05) is False, "")
        _ch_mgr4.stop()

        # 最强的一条：在**真 Link** 上跑 send_turn（`send` 换成假的，其余全是真的）。
        # 修复前这里会拿到上一轮的名字 —— 那就是「只有第一条消息有回复」的根。
        from .link import Link as _ChLink

        class _ChTurnX:
            def __init__(self, tid):
                self.turn_id = tid
                self.done = False

        _ch_live = _ChLink(_ChRt(), _ch_root, {}, "assistant")   # 从不 start()：无线程
        _ch_live._turn = _ChTurnX("T_A")                          # 上一轮（已结束）
        _ch_new = _ChTurnX("T_B")

        def _ch_fake_send(text, images=None, wait=0.0):
            # 模拟真实现：`send` 只是排一次调度，协程里才把 `_turn` 换成新的一轮。
            threading.Timer(0.02, lambda: setattr(_ch_live, "_turn", _ch_new)).start()
            return "sent"

        _ch_live.send = _ch_fake_send        # type: ignore[assignment]
        _ch_got = _ch_live.send_turn("第二句", take=1.0)
        check("真 Link：第二次 send_turn 拿到的是**这一轮**的名字（修复前是 T_A）",
              _ch_got["turnId"] == "T_B" and _ch_got["status"] == "ok", str(_ch_got))
        _ch_live2 = _ChLink(_ChRt(), _ch_root, {}, "assistant")
        _ch_live2._turn = _ChTurnX("T_A")
        _ch_live2.send = lambda text, images=None, wait=0.0: "sent"   # 换不上去
        _ch_got2 = _ch_live2.send_turn("没法开的一轮", take=0.1)
        check("等不到新的一轮就返回空串（让事件流去绑，**绝不**拿上一轮的充数）",
              _ch_got2["turnId"] == "", str(_ch_got2))

        # 盘上没有 token → 仍然「待扫码」；写上 token → 不再是
        _ch_mgr2 = _ChManager(_ChRt(), _ChHub(), _ch_root)
        check("盘上没有 bot_token → 仍然要扫码（重启进程也认这件事）",
              _ch_mgr2._needs_login("wechat") is True, "")
        (_ch_root / "channels").mkdir(exist_ok=True)
        (_ch_root / "channels" / "wechat.json").write_text(
            json.dumps({"bot_token": "tok"}), encoding="utf-8")
        check("写了 bot_token 之后 → 不再需要扫码",
              _ch_mgr2._needs_login("wechat") is False, "")
        _ch_mgr2.stop()

        # ---- 8a) 真跑一次扫码：**码到了必须推一条，而且它带着 qr=True**
        # 这一条是第75轮的正面判据。之前只验了「状态机能到 need_login」，
        # 于是「拿到码之后推不出去」这个真事故一条门都没碰到。
        _ch_qr_root = Path(_ch_mkdtemp(prefix="aw-qr-"))
        _ch_qr_prev = _cwc.get_json
        _ch_qr_status = {"v": "wait"}
        _ch_qr_content = "https://liteapp.weixin.qq.com/q/7GiQu1?qrcode=3ed69ff8409f5094571dcdcc5eb741f0"

        def _ch_qr_net(url, **kw):
            if url.endswith("/get_bot_qrcode"):
                return {"ret": 0, "qrcode": "3ed69ff8409f5094571dcdcc5eb741f0",
                        "qrcode_img_content": _ch_qr_content}
            if url.endswith("/get_qrcode_status"):
                return {"ret": 0, "status": _ch_qr_status["v"]}
            return {}

        _ch_qr_rt = _ChRt()
        _ch_qr_mgr = None
        try:
            _cwc.get_json = _ch_qr_net
            _ch_qr_mgr = _ChManager(_ch_qr_rt, _ChHub(), _ch_qr_root)
            _ch_qr_mgr.login("wechat")
            _ch_qr_deadline = _ch_now() + 10
            while _ch_now() < _ch_qr_deadline and not _ch_qr_mgr.qr_png("wechat"):
                time.sleep(0.05)
            # **必须解一层**：假 `_ChRt.publish(kind, **kw)` 存的是 `(kind, kw)`，
            # 而状态在 `kw["data"]` 里。第一版直接读 kw.get("note") ——
            # note 读成空串（两条假红），「error 从未被写过」读到的全是 None
            # （一条假绿）。门自己假绿比没有门更坏，所以这层解包要留着。
            _ch_qr_pubs = [dict(d.get("data") or {}) for _, d in _ch_qr_rt.evs]
            _ch_qr_notes = [str(d.get("note") or "") for d in _ch_qr_pubs]
            check("真跑一次 login：码到了**真的推了一条**「请用微信扫码」",
                  any("请用微信扫码" in n for n in _ch_qr_notes), str(_ch_qr_notes)[:200])
            check("那条推送里带着 qr=True（前端就是靠这个字段显示图片的）",
                  any(d.get("qr") is True and "请用微信扫码" in str(d.get("note") or "")
                      for d in _ch_qr_pubs), str(_ch_qr_pubs)[:300])
            check("整段扫码过程里 error 一次都没被写过（进度不是错误）",
                  all(not d.get("error") for d in _ch_qr_pubs),
                  str([d.get("error") for d in _ch_qr_pubs])[:200])
            check("同一句「等待扫码」只推一次（4 秒里 _wait_scan 报了 2 次以上）",
                  sum(1 for n in _ch_qr_notes if n.startswith("等待扫码")) <= 1,
                  str(_ch_qr_notes)[:200])
            _ch_qr_png = _ch_qr_mgr.qr_png("wechat")
            check("总管手上真有一张 PNG（不是空字节：空的话 <img> 是一块白）",
                  _ch_qr_png[:8] == _cqr.PNG_MAGIC and len(_ch_qr_png) > 200,
                  f"{len(_ch_qr_png)} 字节")

            # 平台说 expired → 图必须撤掉，否则界面还摆着一张扫不动的码
            _ch_qr_status["v"] = "expired"
            _ch_qr_wait = _ch_now() + 10
            while _ch_now() < _ch_qr_wait and _ch_qr_mgr.qr_png("wechat"):
                time.sleep(0.05)
            check("平台说 expired 之后 PNG 立刻撤掉（过期的码不该还挂在界面上）",
                  _ch_qr_mgr.qr_png("wechat") == b"",
                  f"{len(_ch_qr_mgr.qr_png('wechat'))} 字节")

            # 线程里抛的**非 HttpError** 也必须落到状态机。
            # `WeChat.login()` 只捕 HttpError；旧 `_work` 没有兜底，于是别的异常
            # 让后台线程静默死掉，而 note 早就是「正在拿二维码…」—— 界面僵在那句上。
            # 这是同一个症状的**第二条入口**，一条门都不许漏。
            _ch_qr2_root = Path(_ch_mkdtemp(prefix="aw-qr2-"))
            _ch_qr2_rt = _ChRt()
            _ch_qr2_mgr = None

            def _ch_qr_boom(*a, **k):
                raise ValueError("二维码内容不是人能编码的东西")

            _ch_qr_prev2 = _cwc.content_to_png if hasattr(_cwc, "content_to_png") else None
            import agentworkspace.channels.qr as _cqr2
            _ch_qr2_prev = _cqr2.content_to_png
            try:
                _cqr2.content_to_png = _ch_qr_boom
                _ch_qr2_mgr = _ChManager(_ch_qr2_rt, _ChHub(), _ch_qr2_root)
                _ch_qr2_mgr.login("wechat")
                _ch_qr2_dead = _ch_now() + 8
                _ch_qr2_ok = False
                while _ch_now() < _ch_qr2_dead:
                    _ch_qr2_st = _ch_qr2_mgr.status()["wechat"]
                    if _ch_qr2_st.get("phase") == "backoff":
                        _ch_qr2_ok = True
                        break
                    time.sleep(0.05)
                _ch_qr2_st = _ch_qr2_mgr.status()["wechat"]
                check("扫码线程抛了**非 HttpError** 的异常 → 状态落到 backoff，"
                      "而不是僵在「正在拿二维码…」（旧 _work 没兜底就在这里死线程）",
                      _ch_qr2_ok and "扫码时出错" in str(_ch_qr2_st.get("error") or ""),
                      f"{_ch_qr2_st.get('phase')} {_ch_qr2_st.get('error')!r}")
            finally:
                _cqr2.content_to_png = _ch_qr2_prev
                if _ch_qr2_mgr is not None:
                    _ch_qr2_mgr.stop()
                _ch_rmtree(_ch_qr2_root, ignore_errors=True)
        finally:
            _cwc.get_json = _ch_qr_prev
            if _ch_qr_mgr is not None:
                _ch_qr_mgr.stop()
            _ch_rmtree(_ch_qr_root, ignore_errors=True)
    finally:
        _ch_rmtree(_ch_root, ignore_errors=True)

    # ---- 8b) 二维码那条路**有图时**也要真打一次
    # 上一轮只验了「没码时 404 不是 500」—— 那只走通了 JSON 分支。真页面拿到的
    # 是一张 PNG（`image/png` + `no-store` + 字节原样），这三样一条都没被真打通过。
    # 假 png 就够：这里要的是**路由**，不是二维码编码（那由 FIPS/矩阵门管）。
    from .server import App as _ChApp, Handler as _ChHandler

    class _ChQrMgr:
        """只有 `qr_png` 的假总管 —— 路由只认这一个方法。"""

        def __init__(self, png: bytes) -> None:
            self._png = png

        def qr_png(self, name: str) -> bytes:
            return self._png if name == "wechat" else b""

    _ch_png = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
    _ch_prev_mgr = _ChApp.channels
    _ch_prev_parts = (_ChApp.runtime, _ChApp.hub, _ChApp.web)
    _ch_httpd = None
    try:
        # **不走 `serve()`**：它会顺带装一个真的 `channels.Manager(runtime, hub, hub.root)`，
        # 而这里的 rt 是假对象（没有 root）—— 这条门第一次跑就炸在 AttributeError 上。
        # 二维码路由要的只有 `Handler` + `App.channels` + `App.web`，手工装这三样就够。
        _ChApp.runtime, _ChApp.hub = _ChRt(), _ChHub()
        _ChApp.web = Path(__file__).parent / "web"
        _ChApp.channels = _ChQrMgr(_ch_png)
        _ch_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _ChHandler)
        _ch_httpd.daemon_threads = True
        threading.Thread(target=_ch_httpd.serve_forever, daemon=True).start()
        _ch_base = f"http://127.0.0.1:{_ch_httpd.server_address[1]}"
        _c_qr, _b_qr, _h_qr = get(_ch_base, "/api/channels/qr?name=wechat")
        check("有码时 GET /api/channels/qr → 200 + image/png（真页面那张图走的就是这条路）",
              _c_qr == 200 and "image/png" in (_h_qr.get("content-type") or ""),
              f"{_c_qr} {_h_qr.get('content-type')!r}")
        check("二维码的字节原样上线路（没被当成文本转码）",
              _b_qr == _ch_png, f"{len(_b_qr)} vs {len(_ch_png)}")
        check("二维码带 no-store（扫过之后浏览器不该留住旧码）",
              "no-store" in (_h_qr.get("cache-control") or ""),
              str(_h_qr.get("cache-control")))
        _c_bad, _b_bad, _ = get(_ch_base, "/api/channels/qr?name=nope")
        check("不认识的频道名 → 404（不是 500，也不是一张别人的图）",
              _c_bad == 404, str(_c_bad))
        _c_dt, _b_dt, _ = get(_ch_base, "/api/channels/qr?name=dingtalk")
        check("钉钉没有二维码 → 404（它填凭据，不扫码）", _c_dt == 404, str(_c_dt))
    finally:
        _ChApp.channels = _ch_prev_mgr
        (_ChApp.runtime, _ChApp.hub, _ChApp.web) = _ch_prev_parts
        if _ch_httpd is not None:
            _ch_httpd.shutdown()
            _ch_httpd.server_close()

    # ---- 9) 静态：几条「不许长回去」的边界
    from .kernel import SERVICES as _ChSERVICES
    check("SERVICES 里没有 channel 这一项（频道是内核服务，不是插件能力）",
          not any("chan" in k for k in _ChSERVICES), str(sorted(_ChSERVICES)))
    from . import pluginpkg as _ChPluginPkg
    _ch_ppsrc = Path(_ChPluginPkg.__file__).read_text(encoding="utf-8")
    check("pluginpkg 不认识 channels（凭据不会跟着插件包被导出去）",
          "channels" not in _ch_ppsrc, "")
    _ch_srv = (Path(__file__).resolve().parent / "server.py").read_text(encoding="utf-8")
    check("回调路由彻底没了（Stream 模式没有「别人打进来」这回事，公网地址也不再需要）",
          "CH_CB_RE" not in _ch_srv and "/callback" not in _ch_srv, "")
    check("二维码走自己的路由（设置页的 <img> 拿的就是它）",
          "/api/channels/qr" in _ch_srv and "image/png" in _ch_srv, "")
    check("GET /api/channels 走的是脱敏视图（config.public），不是 config.load",
          "chmod.config.public(hub.root)" in _ch_srv, "")
    check("界面上密文项的 value 恒为空（明文从不回页面）",
          "const val = secret ? '' :" in html, "")
    check("频道状态字来自服务端的 label（界面不自己拼「已连接」）",
          "st.label || st.phase" in html, "")
    check("设置页里微信是「扫码绑定」按钮 + 一张真图（不是一排假输入框）",
          'id="chlogin"' in html and 'id="chqrimg"' in html
          and "/api/channels/qr?name=" in html, "")
    _chsrc2 = (Path(__file__).resolve().parent / "channels" / "__init__.py").read_text(
        encoding="utf-8")
    check("status() 不拿渠道名覆盖 label（label 是状态字 —— 真页面探针抓到过一次）",
          '"label": config.CHANNELS[name]["label"]' not in _chsrc2
          and '"title": config.CHANNELS[name]["label"]' in _chsrc2, "")
    _ch_dir = Path(__file__).resolve().parent / "channels"
    _ch_files = sorted(p.name for p in _ch_dir.glob("*.py"))
    check("企微与那套 CBC/AES 解密一起删掉了（用户拍板：微信是个人号）",
          "wecom.py" not in _ch_files and "crypto.py" not in _ch_files, str(_ch_files))
    check("零第三方依赖：频道只用标准库（钉钉的 ws 与二维码编码都是自己写的）",
          "import websockets" not in _ch_srv
          and "import requests" not in (Path(__file__).resolve().parent
                                        / "channels" / "net.py").read_text(encoding="utf-8"),
          "")

    print("[14e] IM 命令：/new 在钉钉 / 微信里换一个新会话 —— 频道层做掉，一个字都不进小助理")

    # 三条判据（写在这里，因为这是最容易被"顺手交给模型"改坏的地方）：
    #   1. 命令在 ``_work`` 里掉头：不排队、不开票、不开一轮。交给模型的话，
    #      「/new」就成了新会话历史里的第一句话，而它还在解释这三个字什么意思；
    #   2. **只拦认识的**：``/foo`` 照常交给小助理 —— 静默吞掉一句话比做错更糟；
    #   3. 忙时**不排队、不改映射**：换话题是开关，等它三分钟 ≠ 得到它。
    from .channels import commands as _cmdc

    _cmd_ok = ["/new", "/NEW", "/new ", "  /new", "／new", "／NEW", "/new 项目A",
               "/new@小助理", "/new@小助理 项目A"]
    check("认识的形状都认（大小写 / 全角斜杠 / @机器人 / 前后空白）",
          all(_cmdc.parse(x) is not None for x in _cmd_ok),
          str([x for x in _cmd_ok if _cmdc.parse(x) is None]))
    check("/new 后面那截是**标题线索**，不是正文",
          _cmdc.parse("/new 项目A")["arg"] == "项目A"
          and _cmdc.parse("/new@小助理 项目A")["arg"] == "项目A", "")
    check("不认识的命令与普通说话一律返回 None（交回给小助理，不吞话）",
          all(_cmdc.parse(x) is None for x in
              ("/foo", "new", "/", "", "你好", "/news", "/newer x")), "")
    check("/help 也认（打错的人要能自己纠回来）",
          (_cmdc.parse("/help") or {}).get("name") == "help", "")
    _cmd_t = _cmdc.new_title("钉钉 · 张三", "y" * 100)
    check("新会话标题：有参数就带上，太长截断到 24 字（标题不该被一整段话撑满列表）",
          _cmdc.new_title("钉钉 · 张三", "") == "钉钉 · 张三"
          and _cmdc.new_title("钉钉 · 张三", "项目A") == "钉钉 · 张三 · 项目A"
          and _cmd_t.endswith("…")
          and len(_cmd_t) == len("钉钉 · 张三 · ") + 24 + 1, _cmd_t)

    class _ChOut:
        """假频道：只把「要发出去的话」记下来。"""

        name = "wechat"

        def __init__(self):
            self.out = []

        def send_text(self, msg, text):
            self.out.append(str(text))
            return True, {"http": 200}

        def stop(self):
            return None

    class _ChHubCmd(_ChHub):
        """在 _ChHub 上多记一份「开了哪个会话」，并能按需说「忙」。"""

        def __init__(self):
            super().__init__()
            self.made = []
            self.busy = False

        def new_session(self, pid, title=""):
            if self.busy:
                return {"status": "busy", "message": "这一轮还在跑：等它停下来再开新会话"}
            self.made.append((pid, title))
            return super().new_session(pid, title)

    _cmd_root = Path(_ch_mkdtemp(prefix="aw-cmd-"))
    try:
        _ccfg.save(_cmd_root, "wechat", {"enabled": True})
        _cmd_hub = _ChHubCmd()
        _cmd_mgr = _ChManager(_ChRt(), _cmd_hub, _cmd_root)
        _cmd_ch = _ChOut()
        _cmd_mgr.chans["wechat"] = _cmd_ch
        _cmd_msg = {"text": "/new", "kind": "user", "peer_id": "u1", "display": "张三",
                    "user_id": "u1", "msg_id": "n1", "reply_token": "ct"}

        _cmd_mgr._work("wechat", _cmd_msg)
        check("/new 真开了一个新会话，并且这个对话**改指向**它",
              _cmd_hub.made == [("assistant", "微信（个人号） · 张三")]
              and (_cmd_mgr.router.lookup("wechat:user:u1") or {}).get("sid") == "s1",
              f"{_cmd_hub.made} / {_cmd_mgr.router.lookup('wechat:user:u1')}")
        check("/new 一个字都没投给小助理（不开一轮、不进历史、不开票）",
              _cmd_hub.sent == [] and _cmd_mgr.bus.pending() == [],
              f"sent={_cmd_hub.sent} 票={_cmd_mgr.bus.pending()}")
        check("人当场收到「换了」这句（不是静默成功）",
              bool(_cmd_ch.out) and "新会话" in _cmd_ch.out[0], str(_cmd_ch.out)[:200])

        _cmd_mgr._work("wechat", {**_cmd_msg, "msg_id": "n2", "text": "/new 项目A"})
        check("/new 带标题 → 标题带上那一段，映射指到新的那个（旧会话还留在盘上）",
              _cmd_hub.made[-1][1] == "微信（个人号） · 张三 · 项目A"
              and (_cmd_mgr.router.lookup("wechat:user:u1") or {}).get("sid") == "s2",
              str(_cmd_hub.made))

        _cmd_ch.out.clear()
        _cmd_mgr._work("wechat", {**_cmd_msg, "msg_id": "n3", "text": "/help"})
        check("/help 回命令清单，不碰会话也不叫小助理",
              len(_cmd_hub.made) == 2 and _cmd_hub.sent == []
              and "/new" in _cmd_ch.out[0], str(_cmd_ch.out)[:200])

        _cmd_mgr._work("wechat", {**_cmd_msg, "msg_id": "n4", "text": "/foo"})
        check("不认识的 /foo 照常交给小助理（宁可交给模型，也不静默吞掉一句话）",
              _cmd_hub.sent == [("assistant", "/foo")], str(_cmd_hub.sent))

        _cmd_hub.busy = True
        _cmd_ch.out.clear()
        _cmd_before = (_cmd_mgr.router.lookup("wechat:user:u1") or {}).get("sid")
        _cmd_mgr._work("wechat", {**_cmd_msg, "msg_id": "n5", "text": "/new"})
        check("忙时如实说「还在答上一条」，并且**映射不动**（不能绑到没开出来的会话上）",
              (_cmd_mgr.router.lookup("wechat:user:u1") or {}).get("sid") == _cmd_before
              and "还在答上一条" in _cmd_ch.out[0], str(_cmd_ch.out)[:200])
        _cmd_hub.busy = False

        _cmd_mgr._work("wechat", {**_cmd_msg, "msg_id": "n6", "kind": "room",
                                  "peer_id": "g1", "display": "产品群", "text": "/new"})
        check("群里 /new 换的是**这个群**的会话，不动单聊那一条",
              (_cmd_mgr.router.lookup("wechat:room:g1") or {}).get("sid") == "s3"
              and (_cmd_mgr.router.lookup("wechat:user:u1") or {}).get("sid") == "s2",
              str(_cmd_hub.made))
        _cmd_mgr.stop()
    finally:
        _ch_rmtree(_cmd_root, ignore_errors=True)

    _chsrc4 = (Path(__file__).resolve().parent / "channels" / "__init__.py").read_text(
        encoding="utf-8")
    _cmd_wk = _chsrc4.split("def _work", 1)[-1].split("def wait_idle", 1)[0]
    check("命令在 _work 里掉头、排在 _deliver **之前**（漏了这句，/new 就会进模型）",
          "commandsmod.parse" in _cmd_wk and "_deliver(name, msg)" in _cmd_wk
          and _cmd_wk.index("commandsmod.parse") < _cmd_wk.index("_deliver(name, msg)"),
          _cmd_wk[:200])
    check("命令只认那一张表（多一张，就有一处会漂）",
          _cmdc.KNOWN == ("new", "help"), str(_cmdc.KNOWN))
    check("设置页上写着怎么换话题（人不必翻文档才知道有 /new）",
          'id="chanhint"' in html
          and "/new" in html.split('id="chanhint"', 1)[-1][:200], "")

    print("[14f] 媒体：图与文件双向 —— 收到的进模型、说了要发的发到对方手里（钉钉只发文字，如实说）")

    # 四条判据（写在这里，因为这四处最容易被「顺手简化」改坏）：
    #   1. **加密只认向量**：AES 自己实现，错一位在本地看起来完全正常（长度对、不抛
    #      异常），只有对面解不开 —— 所以靠 NIST 向量，不靠眼；
    #   2. **类型按 magic bytes 认**：一个改名的 PDF 塞进视觉模型，那一轮会整轮失败，
    #      而用户看到的是「小助理不理我」；
    #   3. **出站附件只认工作区里的本地文件**：一句话不能让进程把 ~/.ssh 发到聊天软件；
    #   4. **发不出去必须说出来**：静默少一张图与丢消息是同一种感受。
    import base64 as _mb64
    import struct as _mstruct
    import zlib as _mzlib

    from .channels import aes as _maes
    from .channels import assets as _mas
    from .channels import dingtalk as _mdt2
    from .channels import outbox as _mob
    from .channels import wechat as _mwc2

    def _png(w: int = 2, h: int = 2) -> bytes:
        """一张**头部完整**的假 PNG（魔数 + IHDR）—— 够 sniff 与读尺寸，不必能显示。"""
        ihdr = _mstruct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        body = _mstruct.pack(">I", 13) + b"IHDR" + ihdr
        crc = _mzlib.crc32(b"IHDR" + ihdr) & 0xFFFFFFFF
        return b"\x89PNG\r\n\x1a\n" + body + _mstruct.pack(">I", crc) + b"\x00" * 8

    _m_png = _png()

    # ---- 1) AES：靠 NIST 向量
    _m_key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    _m_pt = bytes.fromhex("00112233445566778899aabbccddeeff")
    _m_ct = _maes.encrypt(_m_pt, _m_key)
    check("AES-128 首块对上 FIPS-197 附录 C.1（错一位本地看不出来，只有对面解不开）",
          _m_ct[:16].hex() == "69c4e0d86a7b0430d8cdb78070b4c55a", _m_ct[:16].hex())
    check("加解密往返（含 PKCS#7 补位）—— 长度不是 16 的整数倍的也能回来",
          _maes.decrypt(_maes.encrypt(b"hello" * 7, _m_key), _m_key) == b"hello" * 7, "")

    # ---- 2) 微信入站：挑媒体 + 认密钥
    _m_items = [
        {"type": 2, "image_item": {"media": {"encrypt_query_param": "ENC"}, "aeskey": "0f" * 16}},
        {"type": 4, "file_item": {"media": {"encrypt_query_param": "F"}, "file_name": "报表.xlsx"}},
        {"type": 1, "text_item": {"text": "看图"}},
    ]
    _m_specs = _mwc2.extract_media(_m_items)
    check("微信入站：图与文件都挑出来，文本项不算媒体",
          [s["kind"] for s in _m_specs] == ["image", "file"]
          and _m_specs[1]["name"] == "报表.xlsx", str(_m_specs))
    check("微信入站：判别符写错也认图（字段才是真要用的东西，判别符是对方的一句话）",
          _mwc2.extract_media([{"type": 9, "image_item": {"media": {}}}])[0]["kind"] == "image", "")
    _m_hex = "00112233445566778899aabbccddeeff"
    _m_raw = bytes.fromhex(_m_hex)
    check("三种密钥编码都认（hex / base64(原始 16 字节) / base64(32 字符 hex)）",
          _mwc2.decrypt_key({"aeskey_hex": _m_hex}) == _m_raw
          and _mwc2.decrypt_key({"aes_key": _mb64.b64encode(_m_raw).decode()}) == _m_raw
          and _mwc2.decrypt_key({"aes_key": _mb64.b64encode(_m_hex.encode()).decode()}) == _m_raw, "")
    check("认不出的密钥回空（宁可按「没加密」拒，也不拿错钥匙解出一团垃圾）",
          _mwc2.decrypt_key({"aes_key": _mb64.b64encode(b"not-a-key!").decode()}) == b""
          and _mwc2.decrypt_key({}) == b"", "")

    # ---- 3) 微信出站：item 形状
    _m_up = {"encrypt_query_param": "P", "aes_key": "K", "size": 99}
    _m_wi = _mwc2.send_media_payload("image", _m_up)
    _m_wf = _mwc2.send_media_payload("file", _m_up, "报表.xlsx")
    check("发图 = type 2 + image_item，发文件 = type 4 + file_item（发错类型对面看到的是打不开的文件）",
          _m_wi["type"] == 2 and _m_wi["image_item"]["mid_size"] == 99
          and _m_wf["type"] == 4 and _m_wf["file_item"]["file_name"] == "报表.xlsx"
          and _m_wf["file_item"]["len"] == "99", str(_m_wf))

    # ---- 4) 微信真发一次：假 HTTP，真加密、真 item
    class _MHttp:
        """假的 iLink / CDN：记下我们发了什么，回一个平台形状的响应。"""

        def __init__(self) -> None:
            self.registered = {}
            self.uploaded = b""
            self.messages = []

    _m_http = _MHttp()

    def _m_fake_post_json(url, payload=None, **kw):
        payload = payload or {}
        if url.endswith("/getuploadurl"):
            _m_http.registered = payload
            return {"ret": 0, "upload_full_url": "https://cdn.example/upload?x=1"}
        _m_http.messages.append(payload)
        return {"ret": 0}

    def _m_fake_post_bytes(url, data, **kw):
        _m_http.uploaded = data
        return 200, {"x-encrypted-param": "ENCP"}, b""

    _m_root = Path(_ch_mkdtemp(prefix="aw-media-"))
    _m_prev = (_mwc2.post_json, _mwc2.post_bytes)
    _m_wch = _mwc2.WeChat("wechat", {"_data_dir": str(_m_root)})
    try:
        _mwc2.post_json, _mwc2.post_bytes = _m_fake_post_json, _m_fake_post_bytes
        _m_ok, _m_info = _m_wch.send_media(
            {"user_id": "u1", "reply_token": "ct"}, {"name": "图.png", "data": _m_png})
    finally:
        _mwc2.post_json, _mwc2.post_bytes = _m_prev
    _m_msg = (_m_http.messages or [{}])[0]
    _m_item = ((_m_msg.get("msg") or {}).get("item_list") or [{}])[0]
    _m_media = _m_item.get("image_item", {}).get("media", {})
    check("发图：真走一遍 getuploadurl → 加密上传 → 发一条 image_item",
          _m_ok is True and _m_item.get("type") == 2
          and (_m_msg.get("msg") or {}).get("context_token") == "ct", str(_m_info)[:200])
    check("上传的字节真是**加密过的**：用登记的那个 hex 密钥能解回原图（三种编码少写对一个这里就红）",
          _m_http.uploaded != _m_png
          and _maes.decrypt(_m_http.uploaded, bytes.fromhex(_m_http.registered["aeskey"])) == _m_png,
          f"{len(_m_http.uploaded)}")
    check("消息里的 aes_key 是 base64(hex)（发给对面的是这一种，加密用的是另外两种）",
          _mb64.b64decode(_m_media.get("aes_key", "")) == _m_http.registered["aeskey"].encode(),
          str(_m_media)[:160])
    check("登记里 rawsize / filesize / md5 三样都对得上（错了对面解出来是灰块）",
          _m_http.registered.get("rawsize") == len(_m_png)
          and _m_http.registered.get("filesize") == len(_m_http.uploaded)
          and _m_http.registered.get("rawfilemd5") == __import__("hashlib").md5(_m_png).hexdigest(),
          str(_m_http.registered)[:200])

    # ---- 5) 钉钉入站三种形态 / 出站如实说不发
    _m_dt = [
        _mdt2.extract_media({"msgtype": "picture", "content": {"downloadCode": "c1"}}),
        _mdt2.extract_media({"msgtype": "file", "content": {"downloadCode": "c2", "fileName": "表.xlsx"}}),
        _mdt2.extract_media({"msgtype": "richtext", "content": {"richText": [
            {"text": "看这张"}, {"downloadCode": "c3", "type": "picture"}]}}),
    ]
    check("钉钉入站：纯图片 / 文件 / 富文本里的图，三种都挑得出来",
          [x[0]["kind"] for x in _m_dt] == ["image", "file", "image"]
          and _m_dt[1][0]["name"] == "表.xlsx"
          and _m_dt[2][0]["download_code"] == "c3", str(_m_dt))
    check("钉钉入站：只有文字的那条不凭空多出一个附件",
          _mdt2.extract_media({"msgtype": "richtext",
                               "content": {"richText": [{"text": "纯文字"}]}}) == [], "")
    _m_dtch = _mdt2.DingTalk("dingtalk", {"client_id": "a", "client_secret": "b"})
    _m_dtok, _m_dtinfo = _m_dtch.send_media({}, {"name": "x.png", "data": _m_png})
    check("钉钉发附件如实回 False（sessionWebhook 只收 text —— 不假装成功）",
          _m_dtok is False and "文字" in str(_m_dtinfo.get("error") or ""), str(_m_dtinfo))
    check("钉钉换下载地址要 robotCode：内建机器人就是那个 Client ID",
          _m_dtch.robot_code == "a"
          and _mdt2.DingTalk("dingtalk", {"client_id": "a", "robot_code": "dingxyz"}).robot_code
          == "dingxyz", "")

    # ---- 6) 出站引用：markdown 就是合同
    _m_txt = ("好了。\n\n![折线图](shot.png)\n\n[下载表格](scratch/x.xlsx)\n\n"
              "原图见 https://example.com/x.png")
    _m_clean, _m_refs = _mob.parse(_m_txt)
    check("markdown 里的本地图片与文件都变成附件引用；网址原样留着（那不是附件）",
          [r["path"] for r in _m_refs] == ["shot.png", "scratch/x.xlsx"]
          and "https://example.com/x.png" in _m_clean, str(_m_refs))
    check("正文里留一处人看得懂的记号（真发出去就到了；没发出去总管会补一句为什么）",
          "〔图片 折线图〕" in _m_clean and "〔文件 下载表格〕" in _m_clean, _m_clean)
    check("没有 alt 的图片用文件名当名字（不然「〔图片 〕」谁也看不懂）",
          _mob.parse("![](a/b.png)")[1][0]["name"] == "b.png", "")

    # ---- 7) 出站闸门：根目录 / 隐藏 / 空 / 太大 / 合计
    try:
        _m_base = _m_root / "workspace"
        _m_base.mkdir(parents=True, exist_ok=True)
        (_m_base / "a.png").write_bytes(_m_png)
        (_m_base / ".secret").write_bytes(b"x")
        (_m_base / "empty.txt").write_bytes(b"")
        (_m_base / "big.bin").write_bytes(b"y" * 4096)
        (_m_root / "outside.txt").write_bytes(b"x")
        for _i in range(7):
            (_m_base / f"f{_i}.png").write_bytes(_m_png + bytes([_i]))
        _m_roots = [_m_base]
        _m_p1, _m_sz1, _m_why1 = _mob.screen("a.png", _m_roots, _m_base)
        check("能发的：工作区里真实存在的普通文件（相对路径按工作区解析）",
              _m_p1 is not None and _m_sz1 == len(_m_png), _m_why1)
        _m_bads = [
            _mob.screen("../outside.txt", _m_roots, _m_base),
            _mob.screen(".secret", _m_roots, _m_base),
            _mob.screen("empty.txt", _m_roots, _m_base),
            _mob.screen("big.bin", _m_roots, _m_base, max_bytes=1024),
        ]
        check("不能发的四类各给一句人话：跳出工作区 / 隐藏文件 / 空文件 / 太大",
              all(p is None and w for p, _s, w in _m_bads)
              and "工作区" in _m_bads[0][2] and "隐藏" in _m_bads[1][2]
              and "空" in _m_bads[2][2] and "上限" in _m_bads[3][2], str(_m_bads))
        _m_items, _m_notes = _mob.plan(
            [{"path": "a.png", "name": "能发"}, {"path": "../outside.txt", "name": "外面"},
             {"path": "empty.txt", "name": "空"}], _m_roots, _m_base)
        check("plan：一个能发 + 两条带原因的说明（少发一个必须说清为什么）",
              [x["name"] for x in _m_items] == ["a.png"] and len(_m_notes) == 2, str(_m_notes))
        _m_many, _m_manynotes = _mob.plan(
            [{"path": f"f{_i}.png", "name": f"第{_i}张"} for _i in range(7)],
            _m_roots, _m_base)
        check("一条答复最多发 5 个文件（多到那个数就是把目录倒出来，不是回答）",
              len(_m_many) == 5 and any("最多发 5" in n for n in _m_manynotes), str(_m_manynotes))

        # ---- 8) 落盘：同内容只存一份、名字跑不出目录、后缀按字节定
        _m_save = _m_root / "assets"
        _m_pa, _ = _mas.save(_m_save, _m_png, "图.png")
        _m_pb, _ = _mas.save(_m_save, _m_png, "另一个名字.png")
        _m_pc, _ = _mas.save(_m_save, _m_png + b"tail", "../../逃出去.txt")
        check("同一份内容只落一个文件（哈希命名：同一张图发两次不长两份）",
              _m_pa == _m_pb and len(list(_m_save.iterdir())) == 2, str(_m_pc))
        check("对方给的名字跑不出 assets/（../../ 被剥成文件名本身）",
              Path(_m_pc).parent == _m_save, _m_pc)
        check("后缀按 magic bytes 定（一个自称 .txt 的 PNG 存成 .png）",
              Path(_m_pc).suffix == ".png", _m_pc)
        _m_bud, _m_budwhy = _mas.save(_m_save, b"\x00" * 64, "x.bin", budget=1)
        check("媒体目录满了就不再收，且说清怎么腾（不静默丢）",
              _m_bud == "" and "满" in _m_budwhy, _m_budwhy)

        # ---- 9) 收下的东西怎么分：图进模型、其余留路径
        _m_imgs, _m_files, _m_snotes = _mas.split_for_model([
            {"path": "x.png", "name": "图", "image": True, "data": _m_png},
            {"path": "y.xlsx", "name": "表", "image": False, "data": b"PK\x03\x04"},
        ])
        check("图进模型（带 mime）、文件只留路径（模型自己会去读）",
              len(_m_imgs) == 1 and _m_imgs[0]["mime"] == "image/png"
              and len(_m_files) == 1, str(_m_snotes))
        _m_badimg, _m_badfiles, _m_badnotes = _mas.split_for_model([
            {"path": "huge.png", "name": "巨图", "image": True,
             "data": _png(9000, 9000)},
        ])
        check("像素超限的图不留半张在上下文里，而是**退成一份文件** + 一句为什么",
              _m_badimg == [] and len(_m_badfiles) == 1 and _m_badnotes, str(_m_badnotes))

        _m_colgot, _m_colnotes = _mas.collect(
            [{}, {}], lambda spec, t: (None, "1 份媒体未接收（下载失败）"),
            _m_root / "assets2", deadline=5, timeout=1)
        check("下载失败不留半个文件，但每一份都留一句人话（静默少一张 = 丢消息）",
              _m_colgot == [] and len(_m_colnotes) == 2, str(_m_colnotes))

        # ---- 10) Manager：正文在前、附件在后；发不出去的留一句
        class _MMgrCh:
            """假频道：文字与附件分开记，能看见顺序。"""

            name = "wechat"

            def __init__(self) -> None:
                self.texts = []
                self.medias = []
                self.order = []

            def send_text(self, msg, text):
                self.texts.append(text)
                self.order.append("text")
                return True, {"http": 200}

            def send_media(self, msg, item):
                self.medias.append(item.get("name"))
                self.order.append("media")
                return True, {}

            def stop(self):
                return None

        _ccfg.save(_m_root, "wechat", {"enabled": True})
        _m_mgr = _ChManager(_ChRt(), _ChHub(), _m_root)
        _m_ch = _MMgrCh()
        _m_mgr.chans["wechat"] = _m_ch
        _m_tk = _m_mgr.bus.open("assistant", "wechat:user:u1")
        _m_tk.extra = {"msg": {"text": "看图", "kind": "user", "peer_id": "u1",
                               "display": "张三", "msg_id": "z1", "reply_token": "ct"},
                       "channel": "wechat"}
        _m_mgr._reply(_m_tk, {"status": "completed", "text": "画好了。\n\n![图](a.png)"})
        check("回答里点名的图真的发出去，而且**正文在前、附件在后**",
              _m_ch.order == ["text", "media"] and _m_ch.medias == ["a.png"], str(_m_ch.order))
        check("那条正文里不再是一段 markdown（人看到的是一句人话 + 一张图）",
              "![" not in _m_ch.texts[0] and "画好了" in _m_ch.texts[0], _m_ch.texts[0][:120])

        _m_ch.texts.clear()
        _m_ch.medias.clear()
        _m_ch.order.clear()
        _m_tk2 = _m_mgr.bus.open("assistant", "wechat:user:u2")
        _m_tk2.extra = {"msg": {"text": "看外面的", "kind": "user", "peer_id": "u2",
                                "display": "李四", "msg_id": "z2", "reply_token": "ct"},
                        "channel": "wechat"}
        _m_mgr._reply(_m_tk2, {"status": "completed", "text": "给你。\n\n![外面](../outside.txt)"})
        check("指向工作区外的引用**不发**，而且正文里明说没发（一句话换不来一个文件）",
              _m_ch.medias == [] and "没有发送" in _m_ch.texts[0], _m_ch.texts[0][:200])

        # ---- 11) 投递：图跟着一起交给小助理
        class _MMediaHub(_ChHub):
            def __init__(self) -> None:
                super().__init__()
                self.pics = []

            def send_turn(self, pid, text, images=None):
                self.pics.append(images)
                return super().send_turn(pid, text, images)

        _m_hub = _MMediaHub()
        _m_mgr2 = _ChManager(_ChRt(), _m_hub, _m_root)
        _m_mgr2.chans["wechat"] = _MMgrCh()
        _m_res = _m_mgr2._deliver("wechat", {
            "text": "这是什么", "kind": "user", "peer_id": "u9", "display": "王五",
            "msg_id": "mm1", "reply_token": "ct",
            "images": [{"name": "x.png", "mime": "image/png", "data": _m_png}]})
        check("收到图就随那一句一起交给小助理（不是把 [图片] 三个字交上去）",
              _m_res.get("status") == "ok" and _m_hub.pics and _m_hub.pics[0]
              and _m_hub.pics[0][0]["name"] == "x.png", str(_m_hub.pics)[:160])
        # ---- 12) 去重不许吃掉连发的图
        # 三张不同的图，正文都是「[图片]」——「同人同文本」那条去重会把后两张吃掉，
        # 而它们是完全不一样的两张图。判据：带媒体的消息只走消息 id 那一道。
        _m_dd = _mwc2.WeChat("wechat", {"_data_dir": str(_m_root)})
        _m_d1 = _m_dd._duplicate({"msg_id": "i1", "text": "[图片]", "user_id": "u",
                                  "has_media": True})
        _m_d2 = _m_dd._duplicate({"msg_id": "i2", "text": "[图片]", "user_id": "u",
                                  "has_media": True})
        _m_d3 = _m_dd._duplicate({"msg_id": "i2", "text": "[图片]", "user_id": "u",
                                  "has_media": True})
        check("连发两张图不会被「同人同文本」吃掉（正文一样，但它们是两张图）",
              _m_d1 is False and _m_d2 is False, f"{_m_d1} {_m_d2}")
        check("同一条消息重投仍然只处理一次（消息 id 那一道没被让开）",
              _m_d3 is True, str(_m_d3))
        _m_t1 = _m_dd._duplicate({"msg_id": "t1", "text": "在吗", "user_id": "u"})
        _m_t2 = _m_dd._duplicate({"msg_id": "t2", "text": "在吗", "user_id": "u"})
        check("纯文字那条去重还在（游标回退时不该回两遍同一句）",
              _m_t1 is False and _m_t2 is True, f"{_m_t1} {_m_t2}")

        _m_mgr2.stop()
        _m_mgr.stop()
    finally:
        _ch_rmtree(_m_root, ignore_errors=True)

    print("[14g] A2A：启动即注册、端口 9100–10000 自探、把小助理暴露出去")
    # 这一段分四层，理由与 [14d] 同型（门要自己准备它要判的东西）：
    #   1) 卡片 —— 用**注册中心那一份**校验器验（不是我们自己说合规）；
    #   2) 端口 —— 真占一个端口，看它跳不跳；显式端口被占，看它报不报错；
    #   3) 注册 —— 一个假 registry 收 POST，验「交的是卡片地址」与失败原话；
    #   4) 端到端 —— 真起端点、真发一条 message/send，看 task 从 working 到 completed。
    from http.server import BaseHTTPRequestHandler as _A2ABase
    from http.server import ThreadingHTTPServer as _A2AServer
    from urllib.request import Request as _A2AReq
    from urllib.request import urlopen as _A2AOpen

    from .channels import a2a as _a2a

    _a2a_dir = Path(tempfile.mkdtemp(prefix="aw-a2a-"))
    _a2a_base = "http://127.0.0.1:9101"
    _a2a_card = _a2a.card(_a2a_dir, name="", base=_a2a_base)
    check("卡片里的地址只有一处算：base + /a2a",
          _a2a_card["supportedInterfaces"][0]["url"] == _a2a_base + "/a2a",
          str(_a2a_card["supportedInterfaces"]))
    check("卡片名留空 = 「<工作区名> · 小助理」（不是空字符串，registry 会拒）",
          _a2a_card["name"].startswith(_a2a_dir.name) and "小助理" in _a2a_card["name"],
          _a2a_card["name"])
    check("卡片说 streaming=false（这一版没有 message/stream，就别在卡上说有）",
          _a2a_card["capabilities"]["streaming"] is False)
    try:                                   # 对照注册中心那一份校验器（手边有才比）
        _a2a_sys = __import__("sys")
        _a2a_sys.path.insert(0, str(Path(r"D:\projects\claw").glob("A2A Auto Discover") and
                                    Path(r"D:\projects\claw\A2A Auto Discover") / "registry"))
        from adp_registry.card import validate_card as _A2AValidate
        _a2a_problems = _A2AValidate(_a2a_card)
        check("我们的卡片过 registry 的 §6.3 必填校验（不是自说自话）",
              _a2a_problems == [], str(_a2a_problems))
    except Exception as _a2a_exc:
        skip("registry 的校验器不在手边，跳过交叉校验", f"{type(_a2a_exc).__name__}: {_a2a_exc}")

    # ---- 2) 端口：只有「被占用」才跳；显式端口被占要说人话
    check("端口区间是 9100–10000（用户拍板：避开内核那套 9000–9999）",
          (_a2a.MIN_PORT, _a2a.MAX_PORT) == (9100, 10000),
          f"{_a2a.MIN_PORT}–{_a2a.MAX_PORT}")
    import socket as _a2a_socket
    # **不赌 9100 一定是空的**（同一轮里别的门段、甚至这台机器上真跑着的产品都可能
    # 占着它 —— 上一版就这样整轮崩在 bind 上）。从区间里找一个**真能绑上**的端口，
    # 再把它占住，看它跳不跳。判据是「跳过了它」，不是「跳到了 9101」。
    _a2a_hold = None
    _a2a_held = 0
    for _a2a_p in range(_a2a.MIN_PORT, _a2a.MIN_PORT + 64):
        _a2a_probe = _a2a_socket.socket()
        try:
            _a2a_probe.bind(("127.0.0.1", _a2a_p))
        except OSError:
            _a2a_probe.close()
            continue
        _a2a_probe.listen(1)
        _a2a_hold, _a2a_held = _a2a_probe, _a2a_p
        break
    check("区间里找得到一个能占住的端口（改这段时先看这句：找不到说明真全占了）",
          _a2a_hold is not None, f"从 {_a2a.MIN_PORT} 起试了 64 个")
    if _a2a_hold is not None:
        try:
            _a2a_sock, _a2a_port, _a2a_skipped = _a2a.pick_socket("127.0.0.1")
            _a2a_sock.close()
            check("被占的那个端口会被跳过，并如实写进 skipped",
                  _a2a_port != _a2a_held and _a2a_held in _a2a_skipped,
                  f"占住 {_a2a_held} → 拿到 {_a2a_port} / 跳过 {_a2a_skipped}")
            try:
                _a2a.pick_socket("127.0.0.1", want=_a2a_held)
                _a2a_busy = ""
            except _a2a.PortBusy as _a2a_exc:
                _a2a_busy = str(_a2a_exc)
            check("显式填了端口就不许偷偷换一个"
                  "（换了 = registry 里多一条地址未知的旧记录）",
                  str(_a2a_held) in _a2a_busy and "固定端口" in _a2a_busy, _a2a_busy)
        finally:
            _a2a_hold.close()

    # ---- 3) 配置：默认开（用户拍板），关掉之后读回来还是关的
    check("A2A 的默认是**开**：一份从没保存过 a2a 的 config.json，读出来 enabled=True",
          _ccfg.load(_a2a_dir).get("a2a", {}).get("enabled") is True,
          str(_ccfg.load(_a2a_dir).get("a2a")))
    check("A2A 的 registry 默认是 127.0.0.1:8000（不写 localhost：可能解析到 ::1）",
          _ccfg.load(_a2a_dir).get("a2a", {}).get("registry") == "http://127.0.0.1:8000")
    _a2a_pub = _ccfg.public_one("a2a", {})
    check("A2A 没有「群里 @ 才回」这一格（没有群可 @），也没有卡片模式",
          _a2a_pub["rooms"] is False and _a2a_pub["supports_card"] is False)
    try:
        _ccfg.normalize("a2a", {"port": "91OO"})
        _a2a_bad_port = ""
    except _ccfg.BadChannel as _a2a_exc:
        _a2a_bad_port = str(_a2a_exc)
    check("端口填了非数字：当场说清楚（不是等到 bind 才炸）",
          "1024–65535" in _a2a_bad_port, _a2a_bad_port)
    _ccfg.save(_a2a_dir, "a2a", {"enabled": False})
    check("人关掉之后，读回来还是关的（默认值只补「没有这个键」的时候）",
          _ccfg.load(_a2a_dir).get("a2a", {}).get("enabled") is False,
          str(_ccfg.load(_a2a_dir).get("a2a")))

    # ---- 4) 注册：一个假 registry，收 POST、回 id、能演 422 / 400
    _a2a_reg = {"seen": [], "mode": "ok"}

    class _A2ARegH(_A2ABase):
        def log_message(self, *args):
            pass

        def _out(self, code, obj):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):                              # noqa: N802
            if self.path.startswith("/.well-known/a2a-registry.json"):
                return self._out(200, {"name": "假 registry", "apiBase": "/v1",
                                       "probeIntervalSeconds": 300})
            if self.path.startswith("/v1/agents/"):
                return self._out(200, {"id": self.path.rsplit("/", 1)[-1],
                                       "status": "ok",
                                       "lastOkAt": "2026-12-09T00:00:00Z"})
            return self._out(404, {"code": "NOT_FOUND", "message": "没有"})

        def do_POST(self):                             # noqa: N802
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = {}
            _a2a_reg["seen"].append(body)
            if _a2a_reg["mode"] == "unreachable":
                return self._out(422, {"code": "CARD_UNREACHABLE",
                                       "message": "抓不到这张卡"})
            if _a2a_reg["mode"] == "badurl":
                return self._out(400, {"code": "BAD_URL", "message": "只收 https"})
            return self._out(201, {"id": "a_0123456789abcdef",
                                   "manageToken": "tok-1", "url": body.get("url")})

        def do_DELETE(self):                           # noqa: N802
            _a2a_reg["seen"].append({"delete": self.path,
                                     "token": self.headers.get("X-ADP-Token")})
            self.send_response(204)
            self.send_header("content-length", "0")
            self.end_headers()

    _a2a_regsrv = _A2AServer(("127.0.0.1", 0), _A2ARegH)
    _a2a_regsrv.daemon_threads = True
    threading.Thread(target=_a2a_regsrv.serve_forever, daemon=True).start()
    _a2a_regbase = f"http://127.0.0.1:{_a2a_regsrv.server_address[1]}"

    _a2a_reg["mode"] = "unreachable"
    try:
        _a2a.register(_a2a_regbase, "http://127.0.0.1:9103/.well-known/agent-card.json")
        _a2a_reg_err = ""
    except _a2a.RegError as _a2a_exc:
        _a2a_reg_err = str(_a2a_exc)
    check("422 会说成「registry 拒了 + 它给的原话」，不当成功",
          "CARD_UNREACHABLE" in _a2a_reg_err and "抓不到这张卡" in _a2a_reg_err,
          _a2a_reg_err)
    _a2a_reg["mode"] = "badurl"
    try:
        _a2a.register(_a2a_regbase, "http://127.0.0.1:9103/.well-known/agent-card.json")
        _a2a_bad_url = ""
    except _a2a.RegError as _a2a_exc:
        _a2a_bad_url = str(_a2a_exc)
    check("BAD_URL + http 地址：说清「这个 registry 只收 https」（spec §7.1/§7.2）",
          "只收 https" in _a2a_bad_url, _a2a_bad_url)
    _a2a_reg["mode"] = "ok"

    # ---- 5) 端到端：真起端点，真发一条 message/send
    _a2a_seen_msgs = []

    def _a2a_on_message(msg):
        _a2a_seen_msgs.append(msg)

        def _later():
            time.sleep(0.2)
            _a2a_chan.send_text(msg, f"收到：{msg['text']}")

        threading.Thread(target=_later, daemon=True).start()

    _a2a_chan = _a2a.A2A("a2a", {"_data_dir": str(_a2a_dir),
                                "_state_dir": str(_a2a_dir / "channels"),
                                "registry": _a2a_regbase, "enabled": True},
                         on_message=_a2a_on_message)
    _a2a_chan._check_every = 0.3
    _a2a_thread = threading.Thread(target=_a2a_chan.run, daemon=True)
    _a2a_thread.start()
    _a2a_deadline = time.time() + 15
    while not _a2a_chan._port and time.time() < _a2a_deadline:
        time.sleep(0.02)
    check("端点真的起来了（自己挑了 9100–10000 里的一个）",
          9100 <= _a2a_chan._port <= 10000, str(_a2a_chan._port))
    _a2a_served = {}
    try:
        _a2a_served = json.loads(_A2AOpen(_a2a_chan._card_endpoint(), timeout=8).read())
    except Exception as _a2a_exc:                    # noqa: BLE001
        _a2a_served = {"error": f"{type(_a2a_exc).__name__}: {_a2a_exc}"}
    check("HTTP 上真能取到那张卡（注册前必须先能供卡，否则稳定拿 422）",
          _a2a_served.get("name") and _a2a_served.get("supportedInterfaces"),
          str(_a2a_served)[:200])
    _a2a_deadline = time.time() + 10
    while not _a2a_reg["seen"] and time.time() < _a2a_deadline:
        time.sleep(0.05)
    # **只认我们自己那张卡的地址**：``seen`` 里还有前面 422 / BAD_URL 两次实验留下的
    # POST，它们同样带着卡片地址 —— 上一版读 ``seen[0]``，于是「注册改成交 /a2a」
    # 这条改动被前面那两条记录盖过去了（咬人测试当场抓到的假绿）。
    _a2a_mine = [one for one in _a2a_reg["seen"]
                 if isinstance(one, dict)
                 and str(one.get("url") or "").startswith(_a2a_chan._base)]
    check("启动之后**自己**发了注册（没人叫它，是 run() 里那一步）",
          bool(_a2a_mine), str(_a2a_reg["seen"])[:200])
    check("交上去的就是**我们自己那张卡的地址**（不是 /a2a，spec §5.2 自己去抓卡）",
          bool(_a2a_mine)
          and str(_a2a_mine[-1].get("url")) == _a2a_chan._card_endpoint()
          and str(_a2a_mine[-1].get("url")).endswith("/.well-known/agent-card.json"),
          str(_a2a_mine[-1:])[:200])
    check("注册成功之后面板那一行说得出来（id + registry），不是一句「连接中」",
          "已注册" in _a2a_chan.describe() and "a_0123456789abcdef" in _a2a_chan.describe(),
          _a2a_chan.describe())
    _a2a_state = {}
    try:
        _a2a_state = json.loads((_a2a_dir / "channels" / "a2a.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        _a2a_state = {}
    check("注册结果落盘（重启能复用，不必再抓一次）",
          _a2a_state.get("id") == "a_0123456789abcdef"
          and _a2a_state.get("card_endpoint", "").endswith("/agent-card.json"),
          str(_a2a_state)[:200])
    # manageToken 只在 **201** 那一次出现，spec 明说**不轮换** —— 所以它必须落盘。
    # 丢了它 = 地址漂移时删不掉旧条目，registry 里会一直躺着一条死地址。
    # 这条是第82轮对着**真** OACP 试的时候才补上的：我自己的探针读错键名，
    # 结果真注册上去的那一条再也删不掉了。
    check("落盘里带着 manageToken（删旧条目全靠它 —— 丢了就永远删不掉）",
          _a2a_state.get("token") == "tok-1", str(_a2a_state)[:200])

    _a2a_body = {"jsonrpc": "2.0", "id": 1, "method": "message/send",
                 "params": {"message": {"kind": "message", "role": "user",
                                        "messageId": "gate-1", "contextId": "",
                                        "parts": [{"kind": "text", "text": "做个番茄钟"}]}}}
    _a2a_ans = {}
    try:
        _a2a_ans = json.loads(_A2AOpen(
            _A2AReq(_a2a_chan._base + "/a2a", data=json.dumps(_a2a_body).encode(),
                    headers={"content-type": "application/json"}), timeout=30).read())
    except Exception as _a2a_exc:                    # noqa: BLE001
        _a2a_ans = {"error": f"{type(_a2a_exc).__name__}: {_a2a_exc}"}
    _a2a_task = (_a2a_ans.get("result") or {}) if isinstance(_a2a_ans, dict) else {}
    check("message/send 走完一条：task 到 completed，artifact 里就是小助理说的话",
          _a2a_task.get("status", {}).get("state") == "completed"
          and (_a2a_task.get("artifacts") or [{}])[0].get("parts", [{}])[0].get(
              "text") == "收到：做个番茄钟",
          json.dumps(_a2a_ans, ensure_ascii=False)[:300])
    check("进来的那句话走的是**同一条投递链**（peer_id 就是这个对话的 contextId）",
          bool(_a2a_seen_msgs) and _a2a_seen_msgs[0]["text"] == "做个番茄钟"
          and _a2a_seen_msgs[0]["kind"] == "user"
          and _a2a_seen_msgs[0]["peer_id"].startswith("a2a-"),
          str(_a2a_seen_msgs[:1])[:200])
    _a2a_get = {}
    try:
        _a2a_get = json.loads(_A2AOpen(_A2AReq(
            _a2a_chan._base + "/a2a",
            data=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tasks/get",
                             "params": {"id": _a2a_task.get("id")}}).encode(),
            headers={"content-type": "application/json"}), timeout=10).read())
    except Exception as _a2a_exc:                    # noqa: BLE001
        _a2a_get = {"error": f"{type(_a2a_exc).__name__}: {_a2a_exc}"}
    check("tasks/get 能查回刚才那条（等不到同步答复的客户端靠它）",
          (_a2a_get.get("result") or {}).get("status", {}).get("state") == "completed",
          json.dumps(_a2a_get, ensure_ascii=False)[:200])
    _a2a_stream = {}
    try:
        _a2a_stream = json.loads(_A2AOpen(_A2AReq(
            _a2a_chan._base + "/a2a",
            data=json.dumps({"jsonrpc": "2.0", "id": 3, "method": "message/stream",
                             "params": {}}).encode(),
            headers={"content-type": "application/json"}), timeout=10).read())
    except Exception as _a2a_exc:                    # noqa: BLE001
        _a2a_stream = {"error": f"{type(_a2a_exc).__name__}: {_a2a_exc}"}
    check("卡片说 streaming=false，就**真**不认 message/stream（-32601，不是假装推流）",
          (_a2a_stream.get("error") or {}).get("code") == -32601,
          json.dumps(_a2a_stream, ensure_ascii=False)[:200])
    _a2a_chan.stop()
    _a2a_thread.join(8)
    check("停得下来（不留一个占着端口的线程）", not _a2a_thread.is_alive())

    # ---- 6) 总管：默认开的那一份配置，apply() 就该把它起来
    class _A2ARt:
        def subscribe(self):
            return queue.Queue()

        def unsubscribe(self, q):
            pass

        def publish(self, *args, **kwargs):
            pass

    class _A2AHub:
        def __init__(self, root):
            self.root = Path(root)

    _a2a_mgr_dir = Path(tempfile.mkdtemp(prefix="aw-a2a-mgr-"))
    try:
        _ccfg.save(_a2a_mgr_dir, "a2a", {"enabled": True, "registry": _a2a_regbase})
        _a2a_mgr = _ChManager(_A2ARt(), _A2AHub(_a2a_mgr_dir), _a2a_mgr_dir)
        _a2a_mgr.apply()
        _a2a_deadline = time.time() + 15
        _a2a_row = {}
        while time.time() < _a2a_deadline:
            _a2a_row = _a2a_mgr.status().get("a2a") or {}
            if "监听" in str(_a2a_row.get("info")):
                break
            time.sleep(0.05)
        check("总管按配置把它摆正了（running 为真）", _a2a_row.get("running") is True,
              str(_a2a_row)[:200])
        check("面板拿到的那一行是**真**地址（不是写死的字符串）",
              "监听" in str(_a2a_row.get("info"))
              and any(f":{p}/" in str(_a2a_row.get("info"))
                      for p in range(9100, 10001)),
              str(_a2a_row.get("info"))[:200])
        _a2a_mgr.stop()
    finally:
        shutil.rmtree(_a2a_mgr_dir, ignore_errors=True)
    _a2a_regsrv.shutdown()
    _a2a_regsrv.server_close()
    shutil.rmtree(_a2a_dir, ignore_errors=True)

    print("[14h] A2A：状态位上的进展 + 图与文件收发 —— 设置里不再混入钉钉的键")
    from .channels import a2a as _a2a
    from .channels import activity as _act

    # ---- 1) 卡片说的就是真能收发的 ----------------------------------------
    _card = _a2a.card(Path("."), name="x", base="http://127.0.0.1:9100")
    check("卡片声明了四种图（就是 media.sniff 判得出的那四种 —— 多写一种 = 收不了还宣称能收）",
          [m for m in _card["defaultInputModes"] if m.startswith("image/")]
          == ["image/png", "image/jpeg", "image/webp", "image/gif"],
          str(_card["defaultInputModes"]))
    check("卡片声明了文件出口（application/octet-stream）",
          _card["defaultOutputModes"] == ["text/plain", "application/octet-stream"],
          str(_card["defaultOutputModes"]))
    check("仍然没有流式（streaming=false 是承诺不是占位：过程走 status，不走 SSE）",
          _card["capabilities"]["streaming"] is False, "")

    # ---- 2) 收：三种内联形状都认，URL 一律不取 ----------------------------
    _t, _f, _n = _a2a.parts_of({"parts": [
        {"kind": "text", "text": "看一下这个"},
        {"kind": "file", "file": {"name": "a.png", "mimeType": "image/png", "bytes": "aGk="}},
        {"kind": "file", "file": {"name": "b.txt", "raw": "aGk="}},
    ]})
    check("parts 的三种形状都认（text / bytes（0.3）/ raw（1.x））",
          _t == "看一下这个" and len(_f) == 2 and _f[1]["data"] == b"hi",
          f"{_t!r} / {[(x['name'], len(x['data'])) for x in _f]}")
    _b, _m = _a2a._data_uri("data:image/png;base64,aGk=")
    check("data: URI 算**内联**（不联网就能解开，与 bytes 同一个信任级别）",
          _b == b"hi" and _m == "image/png", f"{_b!r} / {_m}")
    _t2, _f2, _n2 = _a2a.parts_of({"parts": [
        {"kind": "file", "file": {"uri": "http://127.0.0.1:8000/secret"}}]})
    check("只给 URL 的附件**不下载**，而且如实说一句（不是当成空内容吞掉）",
          _f2 == [] and any("不主动下载" in x for x in _n2), str(_n2))
    _t3, _f3, _n3 = _a2a.parts_of({"parts": [{"kind": "audio", "data": "x"}]})
    check("不认识的 part 类型说一句「没收」，不装没看见",
          _f3 == [] and any("类型" in x for x in _n3), str(_n3))

    # ---- 3) 状态位：progress 写在 status.message + metadata ---------------
    _task = _a2a.Task("t1", "c1")
    _task.working()
    _task.note("刚跑完 read_file", step=True)
    _view = _task.as_dict()
    check("working 的 task 把进展写进 status.message（A2A 的状态位）",
          _view["status"]["state"] == "working"
          and "read_file" in json.dumps(_view["status"].get("message") or {},
                                        ensure_ascii=False),
          json.dumps(_view["status"], ensure_ascii=False)[:200])
    check("metadata 里有 activity / steps / elapsed（一次 tasks/get 就看得见）",
          (_view.get("metadata") or {}).get("steps") == 1
          and "activity" in (_view.get("metadata") or {})
          and "elapsed" in (_view.get("metadata") or {}),
          str(_view.get("metadata")))
    _task.settle("正文到了")
    check("结算之后不再改状态位（一个 completed 的 task 不该再长出「第 5 步」）",
          _task.note("第 5 步") is False and _task.activity == "刚跑完 read_file", "")
    _done = _task.as_dict()
    check("完成的 task 正文只在 artifacts 里（status.message 不写第二遍）",
          "message" not in _done["status"]
          and _done["artifacts"][0]["parts"][0]["text"] == "正文到了",
          json.dumps(_done, ensure_ascii=False)[:200])

    # ---- 4) 出：附件进 artifact，但有上限且**如实说** ---------------------
    _out = _a2a.Task("t2", "c2")
    _out.working()
    for _i in range(_a2a.MAX_OUT_FILES):
        _ok, _why = _out.attach(f"f{_i}.bin", b"x")
        assert _ok, _why
    _ok, _why = _out.attach("too-many.bin", b"x")
    check("附件有条数上限，超了**如实说**（悄悄丢一个，人只会以为「它说发了」）",
          _ok is False and "没带出去" in _why, _why)
    check("空文件不带出去（占一个 file part 却什么也没有）",
          _a2a.Task("t3", "c3").attach("e.bin", b"")[0] is False, "")
    _fat = _a2a.Task("t4", "c4")
    _fat.working()
    _fat.file_bytes = _a2a.MAX_OUT_BYTES
    _ok4, _why4 = _fat.attach("big.bin", b"xxxx")
    check("合计字节超预算 → 如实说（200 条任务 × 20 MB 会把常驻进程拖死）",
          _ok4 is False and "字节" in _why4, _why4)
    _out.settle("两个文件都在")
    _parts = _out.as_dict()["artifacts"][0]["parts"]
    check("附件真的进了 artifact 的 file part（base64 内联，带原名）",
          len(_parts) == _a2a.MAX_OUT_FILES + 1
          and _parts[1]["kind"] == "file"
          and _parts[1]["file"]["name"] == "f0.bin"
          and _a2a.base64.b64decode(_parts[1]["file"]["bytes"]) == b"x",
          str(_parts[1])[:120])

    # ---- 5) 进：图给视觉模型看，别的落 assets/ 并把路径写进正文 ----------
    _a2a_in = Path(tempfile.mkdtemp(prefix="aw-a2a-in-"))
    try:
        class _InA2A(_a2a.A2A):
            def __init__(self, root):
                super().__init__("a2a", {"enabled": True, "_data_dir": str(root)})

        _chan = _InA2A(_a2a_in)
        _png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        _imgs, _saved, _notes = _chan._intake([
            {"name": "p.png", "mime": "application/octet-stream", "data": _png},
            {"name": "note.txt", "mime": "text/plain", "data": b"hello"},
        ])
        check("图按**魔数**进模型（不看它自称的 mime —— 一个改名的 PDF 会整轮失败）",
              len(_imgs) == 1 and _imgs[0]["mime"] == "image/png"
              and _imgs[0]["data"] == _png,
              str([(i["name"], i["mime"]) for i in _imgs]))
        check("非图文件落 assets/，并把**路径**写进正文（它要用就去读）",
              len(_saved) == 1 and str(_saved[0]["path"]).endswith(".txt")
              and any("已收下" in x and str(_saved[0]["path"]) in x for x in _notes),
              f"{_saved} / {_notes}")
        _many = [{"name": f"{i}.bin", "data": b"x"} for i in range(_a2a.MAX_INPUT_ITEMS + 2)]
        _imgs2, _saved2, _notes2 = _chan._intake(_many)
        check("一条消息里的附件有**条数**上限，超出的说清楚（不是静默截断）",
              len(_saved2) == _a2a.MAX_INPUT_ITEMS
              and any("最多收" in x for x in _notes2), str(_notes2))
        _imgs3, _saved3, _notes3 = _chan._intake([
            {"name": "huge.bin", "data": b"x" * (_a2a.MAX_INPUT_BYTES + 1)}])
        check("单份附件有**字节**上限，超了说清楚（内联 base64 先到内存再到磁盘）",
              _saved3 == [] and any("限额" in x for x in _notes3), str(_notes3))

        # 「已收到」写进状态位，不另发一条消息
        _tk = _a2a.Task("t9", "c9")
        _tk.working()
        _ok9, _info9 = _chan.send_progress({"text": "x", "_a2a_task": _tk})
        check("「已收到，开始处理」写进状态位（A2A 没有「另发一条」这种东西）",
              _ok9 is True and _tk.activity == "已收到，开始处理", str(_tk.activity))
        _chan._port, _chan._base = 9100, "http://127.0.0.1:9100"
        _chan._tasks[_tk.id] = _tk
        check("面板那一行说出「这一轮在做什么」（注册状态之外的第二件事）",
              "正在做" in _chan.describe() and "已收到" in _chan.describe(),
              _chan.describe())
        # 状态落盘要扛得住「目标正被读走」：Windows 上 os.replace 撞上读者会抛
        # PermissionError（第83轮实测：写 400 次里 198 次失败）。判据是「前两次
        # 失败、第三次成功」—— 能写成，就说明它真的重试了，而不是等运气。
        _old_replace = _a2a.os.replace
        _tries = {"n": 0}

        def _flaky(src_path, dst_path):
            _tries["n"] += 1
            if _tries["n"] < 3:
                raise PermissionError(13, "目标正被占用")
            return _old_replace(src_path, dst_path)

        _a2a.os.replace = _flaky
        try:
            _chan._write_state({"id": "a_x", "token": "tok-1"})
        finally:
            _a2a.os.replace = _old_replace
        _pol = json.loads((_a2a_in / "channels" / "a2a.json").read_text(encoding="utf-8"))
        check("状态落盘撞上「目标正被读走」会重试（丢了 manageToken = 旧条目永远删不掉）",
              _pol.get("id") == "a_x" and _tries["n"] == 3,
              f"{_tries} / {_pol}")

        def _always(src_path, dst_path):
            raise PermissionError(13, "一直被占用")

        _a2a.os.replace = _always
        try:
            _chan._write_state({"id": "a_y", "token": "tok-2"})
        finally:
            _a2a.os.replace = _old_replace
        _pol2 = json.loads((_a2a_in / "channels" / "a2a.json").read_text(encoding="utf-8"))
        _left = list((_a2a_in / "channels").glob(".a2a-*.json"))
        check("重试用尽时不假装写成（旧内容还在、半截临时文件不留在目录里）",
              _pol2.get("id") == "a_x" and _left == [], f"{_pol2} / {_left}")
    finally:
        shutil.rmtree(_a2a_in, ignore_errors=True)

    # ---- 6) 事件 → 一句话 → 那个 task（两层判据都不越界） ----------------
    check("事件翻成人话是一张表（新增一种事件不会悄悄改掉旧措辞）",
          _act.line({"type": "turn.started"}) == "开始处理"
          and _act.line({"type": "call.ok", "fn": "read_file"}) == "刚跑完 read_file"
          and _act.line({"type": "call.error", "fn": "read_file",
                         "data": {"reason": "FileNotFoundError"}})
              == "read_file 出错：FileNotFoundError"
          and _act.line({"type": "turn.completed"}) == ""
          and _act.line({"type": "whatever"}) == "", "")
    check("一句话有长度上限（状态位只有一格，长文本挤掉的是别的信息）",
          len(_act.line({"type": "call.ok", "fn": "x" * 400})) <= _act.MAX_CHARS,
          str(len(_act.line({"type": "call.ok", "fn": "x" * 400}))))
    _act_dir = Path(tempfile.mkdtemp(prefix="aw-a2a-act-"))
    try:
        class _ActHub:
            def __init__(self, root):
                self.root = Path(root)

        class _ActCh:
            def __init__(self):
                self.got = []

            def note(self, msg, line):
                self.got.append(line)

        _m = _ChManager(_A2ARt(), _ActHub(_act_dir), _act_dir)
        _stub = _ActCh()
        _m.chans = {"a2a": _stub}
        _ticket = _m.bus.open("assistant", "a2a:c1")
        _ticket.extra = {"msg": {"text": "x"}, "channel": "a2a"}
        _m._note_activity({"type": "call.ok", "pid": "assistant", "fn": "read_file"})
        check("事件流的一帧变成了那张票对应 task 的一句进展",
              bool(_stub.got) and "read_file" in _stub.got[0], str(_stub.got))
        _m._note_activity({"type": "turn.completed", "pid": "assistant"})
        check("终态事件不写进展（那一帧该由结算来说）", len(_stub.got) == 1, str(_stub.got))
        _m._note_activity({"type": "call.ok", "pid": "someone-else", "fn": "x"})
        check("别的 pid 的事件不会写进这张票（页面发起的那一轮没有票，本来也不该管）",
              len(_stub.got) == 1, str(_stub.got))
        _m.bus.cancel(_ticket, "done")
        _m._note_activity({"type": "call.ok", "pid": "assistant", "fn": "x"})
        check("票结算之后不再写（没有人在等这条消息了）", len(_stub.got) == 1, "")
        _m.stop()
    finally:
        shutil.rmtree(_act_dir, ignore_errors=True)

    # ---- 7) 设置：A2A 不再混入钉钉的键（举一反三：按字段表剥） ------------
    _cfg_dir = Path(tempfile.mkdtemp(prefix="aw-a2a-cfg-"))
    try:
        _ccfg.save(_cfg_dir, "a2a", {"enabled": True, "at_only": True,
                                     "card_mode": True, "card_template_id": "tpl-1"})
        _one = _ccfg.get(_cfg_dir, "a2a")
        check("A2A 的配置里没有钉钉的键（@ 才回 / card 模式 / 模版 ID）",
              not ({"at_only", "card_mode", "card_template_id"} & set(_one)),
              str(sorted(_one)))
        _disk = "".join(p.read_text(encoding="utf-8") for p in _cfg_dir.glob("*.json"))
        check("落盘的 JSON 里也没有（不是只在读的时候藏起来）",
              '"at_only"' not in _disk and '"card_mode"' not in _disk, _disk[:200])
        (_cfg_dir / "config.json").write_text(json.dumps(
            {"channels": {"a2a": {"enabled": True, "at_only": True,
                                  "card_mode": True}, "wechat": {"at_only": True}}}),
            encoding="utf-8")
        _loaded = _ccfg.load(_cfg_dir)
        check("旧 config.json 里残留的键**读的时候**就被剥掉（没人读的键不等于无害）",
              "at_only" not in _loaded["a2a"] and "card_mode" not in _loaded["a2a"]
              and "at_only" not in _loaded["wechat"], str(sorted(_loaded["a2a"])))
        check("微信也不再声明 at_only（它的平台不给这个字段 —— 点了没反应的开关不该画）",
              "at_only" not in _ccfg.CHANNELS["wechat"]["switches"], "")
        check("页面拿得到「这个频道声明过哪些开关」（画框与保存都靠这一份）",
              _ccfg.public_one("a2a", {}).get("switches") == ["enabled"]
              and "at_only" in _ccfg.public_one("dingtalk", {}).get("switches")
              and "at_only" not in _ccfg.public_one("wechat", {}).get("switches"), "")
        check("那一行群聊说明是**服务端说的**（room_note 在，A2A 没有）",
              "不给" in _ccfg.public_one("wechat", {}).get("room_note", "")
              and _ccfg.public_one("a2a", {}).get("rooms") is False, "")
    finally:
        shutil.rmtree(_cfg_dir, ignore_errors=True)

    # ---- 8) 页面：一条收口 + 只画声明过的 ---------------------------------
    check("`[hidden]` 收口成一条全站规则（作者样式永远赢 UA 的那条 display:none）",
          re.search(r"\[hidden\]\{display:none !important\}", html) is not None, "")
    check("勾选框跟着 switches 走（不再一条条写「有没有群 / 支持不支持卡片」）",
          "const sw = Array.isArray(f.switches)" in html
          and "const boxOf = {enabled: '#chen', at_only: '#chatonly', card_mode: '#chcard'};"
          in html, "")
    check("保存时只提交声明过的开关（旧版那行无条件带 at_only 的写法没了）",
          "enabled: $('#chen').checked," not in html, "")
    check("群聊那句话有了自己的位置（服务端的 room_note 由页面搬上屏）",
          'id="chroomnote"' in html and "f.room_note" in html, "")

    print("[14i] A2A：等不等由调用方说了算（blocking / 回调地址 / block_wait）")
    # 用户原话：「为什么我和workspace小助理说话像是卡住，直到给我回复才恢复」。
    # 真因不是小助理慢，是**每个 message/send 都无条件等满 45 秒**：答复在 45 秒内
    # 到，就干等答复；不到，就干等超时。中间没有第三条路 —— 因为三条能给出中间态的
    # 路当时全堵着（没流式、没回调、也不读对面的 blocking）。这一节验的就是
    # 「这一句话由谁决定」，四条判据各占一条：
    #   显式 blocking   说了就照办
    #   登记了回调      **缺省不等**（结论一会儿 POST 过去）
    #   两样都没有      等，但**有界**（block_wait，面板可配）
    #   等不到          回 working，任务继续跑，tasks/get 仍拿得到结论
    from http.server import BaseHTTPRequestHandler as _WBase
    from http.server import ThreadingHTTPServer as _WSrv
    from urllib.request import Request as _WReq
    from urllib.request import urlopen as _WOpen

    _w_dir = Path(tempfile.mkdtemp(prefix="aw-a2a-wait-"))
    # 收端是一个**真** HTTP 服务：回调这件事要么真被 POST 过去了，要么就是没做完。
    # `plan` 决定它怎么答（500 / 400 / 200），于是「重试」与「4xx 不重放」不用等真超时。
    _w_box = {"calls": [], "plan": []}
    _W_DELAY = 0.6                      # 小助理「想」0.6 秒才答：够快，也够分得开

    class _WH(_WBase):
        def log_message(self, *a):      # noqa: D401 - 门里不要访问日志
            pass

        def do_POST(self):              # noqa: N802 - 标准库约定
            n = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                body = {}
            _w_box["calls"].append({
                "token": self.headers.get("X-A2A-Notification-Token") or "",
                "state": ((body.get("status") or {}).get("state") or ""),
                "text": json.dumps(body, ensure_ascii=False)[:400],
            })
            code = _w_box["plan"].pop(0) if _w_box["plan"] else 200
            self.send_response(code)
            self.send_header("content-length", "0")
            self.end_headers()

    _w_srv = _WSrv(("127.0.0.1", 0), _WH)
    _w_srv.daemon_threads = True
    threading.Thread(target=_w_srv.serve_forever, daemon=True).start()
    _w_url = f"http://127.0.0.1:{_w_srv.server_address[1]}/push"

    # 小助理：0.6 秒后把答案写回同一个 task（与总管那条链同形：send_text 认票据）。
    _w_chan = _a2a.A2A(
        "a2a", {"_data_dir": str(_w_dir), "_state_dir": str(_w_dir / "channels"),
                "registry": "http://127.0.0.1:9", "enabled": True},
        on_message=lambda msg: threading.Timer(
            _W_DELAY, _w_chan.send_text, args=(msg, "答案到了")).start())
    threading.Thread(target=_w_chan.run, daemon=True).start()
    _w_deadline = time.time() + 15
    while not _w_chan._port and time.time() < _w_deadline:
        time.sleep(0.02)
    _w_rpc = _w_chan._base + "/a2a"
    _w_seq = [0]

    def _w_call(method, params):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        req = _WReq(_w_rpc, data=json.dumps(body).encode(),
                    headers={"content-type": "application/json"})
        try:
            return json.loads(_WOpen(req, timeout=30).read())
        except Exception as exc:        # noqa: BLE001
            return {"error": {"code": 0, "message": f"{type(exc).__name__}: {exc}"}}

    def _w_send(text, configuration=None):
        _w_seq[0] += 1
        params = {"message": {"role": "user", "messageId": f"m{_w_seq[0]}",
                              "parts": [{"kind": "text", "text": text}]}}
        if configuration is not None:
            params["configuration"] = configuration
        started = time.time()
        return _w_call("message/send", params), time.time() - started

    def _w_until(fn, seconds=6.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if fn():
                return True
            time.sleep(0.05)
        return False

    try:
        # ---- 1) blocking=false：立刻回 working，任务继续跑 -------------------
        _ans, _took = _w_send("跑久一点", {"blocking": False})
        _task = (_ans.get("result") or {})
        check("blocking=false：**立刻**回 working（不再干等答复才恢复）",
              _took < _W_DELAY * 0.6
              and _task.get("status", {}).get("state") == "working",
              f"{_took:.2f}s / {json.dumps(_ans, ensure_ascii=False)[:200]}")
        check("立刻回的 working 带着「已收到，开始处理」（第一帧不该没有任何细节）",
              "已收到" in json.dumps(_task.get("status", {}), ensure_ascii=False),
              json.dumps(_task.get("status"), ensure_ascii=False)[:200])
        _tid = str(_task.get("id") or "")
        _late = {}

        def _settled():
            nonlocal _late
            _late = (_w_call("tasks/get", {"id": _tid}).get("result") or {})
            return _late.get("status", {}).get("state") == "completed"

        check("回了 working 之后任务照样跑完：一次 tasks/get 就拿到结论",
              _w_until(_settled) and "答案到了" in json.dumps(_late, ensure_ascii=False),
              json.dumps(_late, ensure_ascii=False)[:200])

        # ---- 2) 两样都没给：**等**（这类客户端拿到 working 就再也不问了） ----
        _ans, _took = _w_send("慢慢答")
        _task = (_ans.get("result") or {})
        check("既不 blocking、也没登记回调 → 等（回 working 等于把结论丢进没人读的地方）",
              _took >= _W_DELAY * 0.8
              and _task.get("status", {}).get("state") == "completed",
              f"{_took:.2f}s / state={_task.get('status', {}).get('state')}")

        # ---- 3) 登记了回调：**缺省不等**，终态真 POST 过去 -------------------
        _w_box["calls"].clear()
        _w_box["plan"] = []
        _ans, _took = _w_send("回调那条", {
            "pushNotificationConfig": {"url": _w_url, "token": "tok-1"}})
        _task = (_ans.get("result") or {})
        check("登记了回调地址 → **缺省不等**（结论一会儿 POST 过去，等它只是白占连接）",
              _took < _W_DELAY * 0.6
              and _task.get("status", {}).get("state") == "working",
              f"{_took:.2f}s / {json.dumps(_ans, ensure_ascii=False)[:160]}")
        check("终态真的 POST 过去了（真 HTTP 收端收到，不是「日志里说发了」）",
              _w_until(lambda: bool(_w_box["calls"]))
              and _w_box["calls"][0]["state"] == "completed"
              and "答案到了" in _w_box["calls"][0]["text"],
              str(_w_box["calls"][:1])[:300])
        check("回调带着 X-A2A-Notification-Token（登记时给的 token 原样走这个头）",
              bool(_w_box["calls"]) and _w_box["calls"][0]["token"] == "tok-1",
              str([c["token"] for c in _w_box["calls"]]))

        # ---- 4) blocking=true：**即使登记了回调也等**（显式说了要什么就照办）--
        _w_box["calls"].clear()
        _w_box["plan"] = []
        _ans, _took = _w_send("既要等也要回调", {
            "blocking": True,
            "pushNotificationConfig": {"url": _w_url, "token": "tok-2"}})
        _task = (_ans.get("result") or {})
        check("blocking=true 时即使登记了回调也等（显式 blocking 优先于「缺省」）",
              _took >= _W_DELAY * 0.8
              and _task.get("status", {}).get("state") == "completed",
              f"{_took:.2f}s / state={_task.get('status', {}).get('state')}")

        # ---- 5) 5xx 重试；4xx 不重放 ----------------------------------------
        _w_box["calls"].clear()
        _w_box["plan"] = [500, 500, 200]
        _w_send("重试那条", {"blocking": False,
                            "pushNotificationConfig": {"url": _w_url}})
        check("5xx 会重试（两次拒收之后第三次送达）",
              _w_until(lambda: len(_w_box["calls"]) >= 3, 8.0),
              f"{len(_w_box['calls'])} 次：{[c['state'] for c in _w_box['calls']]}")
        _w_box["calls"].clear()
        _w_box["plan"] = [400, 200]
        _w_send("被拒那条", {"blocking": False,
                            "pushNotificationConfig": {"url": _w_url}})
        _w_until(lambda: bool(_w_box["calls"]), 6.0)
        time.sleep(0.6)                 # 够等到「第二次」出现（如果它会重放）
        check("4xx 是**对方明确拒收**，不重放（重试只会把同一个拒绝播几遍）",
              len(_w_box["calls"]) == 1,
              f"{len(_w_box['calls'])} 次：{_w_box['calls'][:2]}")

        # ---- 6) 地址非法：当场 -32602 --------------------------------------
        _ans, _took = _w_send("坏地址", {"pushNotificationConfig": {"url": "ftp://x/y"}})
        check("回调地址不是 http(s) → **当场** -32602（宁可登记就失败，也别承诺一个收不到的结果）",
              ((_ans.get("error") or {}).get("code") == -32602),
              json.dumps(_ans, ensure_ascii=False)[:200])

        # ---- 7) 三件套 + 方言 + credentials 只进不出 ------------------------
        _set = _w_call("CreateTaskPushNotificationConfig", {
            "taskId": _tid,
            "pushNotificationConfig": {"url": _w_url, "token": "t9",
                                       "authentication": {"credentials": "Bearer sec"}}})
        check("1.x 方言 CreateTaskPushNotificationConfig 也认（一套语义，两套写法）",
              (_set.get("result") or {}).get("pushNotificationConfig", {}).get("token") == "t9",
              json.dumps(_set, ensure_ascii=False)[:200])
        _got = _w_call("GetTaskPushNotificationConfig", {"taskId": _tid})
        _got_txt = json.dumps(_got, ensure_ascii=False)
        check("get 只回 url + token：credentials **只进不出**（它是一份凭据）",
              "Bearer sec" not in _got_txt and "authorization" not in _got_txt
              and "t9" in _got_txt, _got_txt[:200])
        _del = _w_call("tasks/pushNotificationConfig/delete", {"taskId": _tid})
        check("delete 幂等：撤掉之后再撤一次也是成功",
              (_del.get("result") or {}).get("taskId") == _tid
              and ((_w_call("tasks/pushNotificationConfig/delete",
                            {"taskId": _tid}).get("result") or {}).get("taskId") == _tid),
              json.dumps(_del, ensure_ascii=False)[:160])
        _gone = _w_call("tasks/pushNotificationConfig/get", {"taskId": _tid})
        _gone_err = _gone.get("error") or {}
        check("撤掉之后 get 说的是「没有登记回调地址」，不是「没有这个任务」",
              _gone_err.get("code") == -32001 and "回调" in str(_gone_err.get("message")),
              json.dumps(_gone, ensure_ascii=False)[:200])
        _lst = _w_call("tasks/pushNotificationConfig/list", {"taskId": _tid})
        check("list 如实拒（一个任务只有一个回调地址，列出来永远是那一条）",
              ((_lst.get("error") or {}).get("code") == -32601),
              json.dumps(_lst, ensure_ascii=False)[:200])

        # ---- 8) block_wait=0：连「没登记回调」也不等 ------------------------
        _w0 = _a2a.A2A(
            "a2a", {"_data_dir": str(_w_dir), "_state_dir": str(_w_dir / "channels"),
                    "registry": "http://127.0.0.1:9", "enabled": True,
                    "block_wait": "0"},
            on_message=lambda msg: threading.Timer(
                _W_DELAY, _w0.send_text, args=(msg, "答案到了")).start())
        threading.Thread(target=_w0.run, daemon=True).start()
        _w_deadline = time.time() + 15
        while not _w0._port and time.time() < _w_deadline:
            time.sleep(0.02)
        _w0_rpc = _w0._base + "/a2a"
        _t0 = time.time()
        try:
            _body = {"jsonrpc": "2.0", "id": 1, "method": "message/send",
                     "params": {"message": {"role": "user", "messageId": "m0",
                                            "parts": [{"kind": "text", "text": "不等"}]}}}
            _r0 = json.loads(_WOpen(_WReq(
                _w0_rpc, data=json.dumps(_body).encode(),
                headers={"content-type": "application/json"}), timeout=30).read())
        except Exception as _exc:       # noqa: BLE001
            _r0 = {"error": f"{type(_exc).__name__}: {_exc}"}
        _took0 = time.time() - _t0
        check("block_wait=0：连「没登记回调」也不等（面板填 0 = 我只回 working，客户端自己轮询）",
              _took0 < _W_DELAY * 0.6
              and ((_r0.get("result") or {}).get("status", {}).get("state") == "working"),
              f"{_took0:.2f}s / {json.dumps(_r0, ensure_ascii=False)[:160]}")
        _w0.stop()

        # ---- 9) 卡片：说了就得做 -------------------------------------------
        _c84 = _a2a.card(Path("."), name="x", base="http://127.0.0.1:9100")
        check("卡片 capabilities.pushNotifications 是 true（与 streaming:false 同一条规矩：说了就得做）",
              _c84["capabilities"]["pushNotifications"] is True
              and _c84["capabilities"]["streaming"] is False,
              str(_c84["capabilities"]))
        check("_client_waits 的缺省与显式值都对（判据是纯函数，门能直接断言）",
              _a2a._client_waits({}, push=True) is False
              and _a2a._client_waits({}, push=False) is True
              and _a2a._client_waits({"blocking": False}) is False
              and _a2a._client_waits({"blocking": "false"}) is False
              and _a2a._client_waits({"blocking": True}, push=True) is True,
              "")
    finally:
        try:
            _w_chan.stop()
        except Exception:               # noqa: BLE001
            pass
        try:
            _w_srv.shutdown()
            _w_srv.server_close()
        except Exception:               # noqa: BLE001
            pass
        shutil.rmtree(_w_dir, ignore_errors=True)

    print("[14c] 模型层错误**原样透传** —— 不挑字段、不拼接、不改写")
    # 判据：错误从产生它的那一层到屏幕，只允许一件事 —— 序列化成文本。
    # 以前 errText 写 `e.message || e.code`：data.reason / retryable / detail 全丢，
    # 过载与限流在屏幕上长得一模一样，而处理方式恰好相反（一个该重试，一个不该）。
    # 只读**函数体**，不读全文：注释里叙述历史（「以前是 e.message || e.code」）
    # 是应该留着的，全文子串匹配会把历史当成实现 —— 第65轮 [4c] 就是这么红的。
    _i = html.find("function errRaw(e) {")
    _j = html.find("\n}", _i)
    _fn = html[_i:_j + 2] if 0 <= _i < _j else ""
    check("界面不再挑字段（errRaw 函数体里没有 e.message / e.code）",
          "function errText(" not in html and bool(_fn)
          and "e.message" not in _fn and "e.code" not in _fn, _fn[:200])
    check("错误走原样序列化（JSON.stringify(e, null, 2)）",
          "JSON.stringify(e, null, 2)" in _fn, _fn[:200])
    check("turn.failed 那条气泡走 note（md 渲染会把 JSON 里的 * _ # 吃掉）",
          "text: `出错了\\n${errRaw(d.error)}`" in html
          and "push(pid, { role: 'it', note: true, tools: []," in html, "")

    # 行为门：把 errRaw 抽出来在 node 里真跑。四字段各不相同的错误 —— 四个都得在。
    _wire = {"code": -32012, "message": "overloaded",
             "data": {"reason": "MODEL_OVERLOADED", "retryable": True,
                      "detail": {"upstream": "rate-limited: 60 rpm"}}}
    _shown = ""
    import subprocess                      # _run 内别处有局部 import：不自己来一次就是 UnboundLocal
    try:
        _cp = subprocess.run(
            ["node", "-e", _fn + "\nconsole.log(errRaw(" + json.dumps(_wire) + "));"],
            capture_output=True, text=True, timeout=60)
        _shown = _cp.stdout if _cp.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        pass
    if _shown:
        check("四个字段各不相同的错误，屏幕上四个都在（message / reason / retryable / detail）",
              all(k in _shown for k in ("overloaded", "MODEL_OVERLOADED", "true",
                                        "rate-limited: 60 rpm")), _shown[:300])
        check("不是 [object Object]，也不是只剩一个数字",
              "[object Object]" not in _shown and _shown.strip() != "-32012", _shown[:300])
    else:
        skip("errRaw 的行为（没有 node）", "这台机器没有 node")

    from .llm import _raw_error as _llm_raw
    from .link import _raw_error as _link_raw

    class _WireErr:
        def to_wire(self):
            return _wire

    _reason = _llm_raw(_WireErr())
    check("ctx.llm 的 reason 是原样 JSON（detail 与 retryable 都在）",
          isinstance(_reason, str) and all(k in _reason for k in
                                          ("MODEL_OVERLOADED", "true",
                                           "rate-limited: 60 rpm")), str(_reason)[:300])
    check("没有错误对象时原样是 None（不编「没给原因」这种话）", _llm_raw(None) is None, "")

    import aaas as _aaas
    _w = _link_raw(_aaas.AAASError.of(-32012, reason="MODEL_OVERLOADED",
                                      detail={"upstream": "rate-limited: 60 rpm"}))
    check("AAASError 给的是 wire 形状（不是一句话）",
          isinstance(_w, dict) and _w["data"]["reason"] == "MODEL_OVERLOADED"
          and _w["data"]["detail"]["upstream"] == "rate-limited: 60 rpm", str(_w)[:300])
    check("空消息的本地异常给 repr（不显示成一片空白）",
          _link_raw(ConnectionResetError()) == "ConnectionResetError()", "")

    # ---- 第55轮的账：那一排装不下时把最右边那枚**切掉**了
    # 真截图看出来的：默认 380px 恰好装得下，可面板能被拖到 300（clampChatW 下限）、
    # 窗口窄时还会被 max-width 压到 min-width 280 —— 那时这一排内容 312.7px，
    # 「收起对话」整枚落到面板外，再被 #stage{overflow:hidden} 切掉。
    # 押「默认宽度恰好放得下」不是判据，是运气：拖一下、换个窗口、名字长一点就翻车。
    check("header 装不下就换行（不给「恰好放下」这种运气留位置）",
          re.search(r"\.chat header\{[^}]*flex-wrap:wrap", html) is not None, "")
    check("右侧控件成一组（换行时整组走，不会断在半句里）",
          ".hctl{display:flex" in html and 'class="hctl"' in html, "")
    check("面板窄了先舍描述 —— 按面板自己的宽度判断，不猜窗口宽",
          "container-type:inline-size" in html
          and "@container (max-width: 340px)" in html
          and ".chat header>.desc{display:none}" in html, "")
    check("描述有类名，且选择器用 > 限定（别把开关上的字一起吃掉）",
          'class="desc"' in html and ".chat header>.desc{" in html, "")
    check("再窄把开发者开关上那三个字舍掉（滑块留着，title 里写着它是什么）",
          'class="devt"' in html and ".dev .devt{display:none}" in html, "")
    check("长插件名自己缩成省略号，不把按钮顶出去",
          re.search(r"\.chat header>b\{[^}]*flex:0 1 auto[^}]*text-overflow:ellipsis",
                    html) is not None, "")
    _dev = re.search(r"\n  \.dev\{([^}]*)\}", html)
    _hctl = re.search(r"\n  \.hctl\{([^}]*)\}", html)
    check("右边只留一个推手（.dev 的 margin-left:auto 交回 .hctl —— 两处各推一次会撕成两段）",
          bool(_dev) and "margin-left:auto" not in _dev.group(1)
          and bool(_hctl) and "margin-left:auto" in _hctl.group(1),
          f"dev={(_dev.group(1)[:40] if _dev else None)}")

    print("[15] 智能体对话渲染 Markdown —— 分流、安全、打包三处都得在")
    mdpath = Path(__file__).resolve().parent / "web" / "md.js"
    mdsrc = mdpath.read_text(encoding="utf-8") if mdpath.is_file() else ""
    check("md.js 在（零依赖、可离线）", bool(mdsrc), str(mdpath))
    check("宿主页引用了它", '<script src="/web/md.js">' in html)
    code, body, hdrs = get(base, "/web/md.js")
    check("取得到，且是 javascript（取不到时页面会静默退回纯文本）",
          code == 200 and "javascript" in (hdrs.get("content-type") or ""),
          f"{code} {hdrs.get('content-type')} {len(body)}B")
    check("md.js 自己不去拉任何东西（离线壳里没有第二次请求）",
          "fetch(" not in mdsrc and "import(" not in mdsrc and "new Image" not in mdsrc)

    # 判据锚到**语义**（人那条分支里只做了 esc，没走 md），不再比整段模板串：
    # 原来比 'me"><div class="body">' —— 给这条气泡加一个 class（没送出去的虚线样式）
    # 就误报成「人说的话被 md 渲染了」，而它真正要守的从来不是那串字符。
    _i, _j = html.find("if (m.role === 'me') {"), html.find("// 降级时**不能**挂 md 类")
    _me = html[_i:_j] if 0 <= _i < _j else ""
    check("智能体的话走 md、人说的话走原文",
          "typeof mdToHtml === 'function' ? ' md' : ''" in html
          and "esc(m.text)" in _me and "bodyHtml" not in _me,
          f"人的那条分支有 {len(_me)} 字符")
    check("界面自己的提示（note）不渲染 md",
          "m.note ? esc(m.text) : bodyHtml(m)" in html)
    check("工具返回的正文不渲染 md（命令输出必须等宽原文）",
          '<div class="r">${esc(t.text)}</div>' in html)
    check("md.js 没加载时退回纯文本，不白屏",
          "typeof mdToHtml !== 'function'" in html)
    check("渲染结果按文本缓存（每个 delta 都会重绘整条 thread）",
          "m._mdFor === m.text" in html)

    check("渲染器先转义、再变换（别拿 var/let 字面量当判据，那是风格不是行为）",
          bool(re.search(r"\b(?:var|let|const)\s+t\s*=\s*esc\(raw\)", mdsrc)), "")
    check("链接只放行 http/https/mailto",
          "/^(https?:\\/\\/|mailto:)/i" in mdsrc, "")
    # 不查「源码里有没有 onclick=」——注释里写一句自我说明就会误伤（被绊过两次）。
    # 只看**代码**：去块注释、去行首注释，再枚举它到底写得出哪些属性。
    code_only = re.sub(r"/\*[\s\S]*?\*/", "", mdsrc)
    # 行尾注释也要去：md.js 里有 `break;  // 顶格又不是新项 …` 这种。
    # `(?<!:)` 是为了别把字符串里的 http:// 一起切掉。
    code_only = re.sub(r"(?<!:)//[^\n]*", "", code_only)
    check("去注释后仍留着实代码（不然下面那条是空转）",
          "mailto:" in code_only and "const render" in code_only, "")
    attrs = set(re.findall(r'\b([a-zA-Z-]+)="', code_only))
    check("渲染器只写得出 href/class/style/target/rel/start 这六种属性",
          attrs <= {"href", "class", "style", "target", "rel", "start"}, str(sorted(attrs)))
    # 与引号无关地再查一遍事件属性：单引号、无引号也都是合法 HTML，
    # 只盯 `on...="` 的话，`onclick='…'` 会从白名单眼皮底下溜过去。
    check("代码里写不出内联事件属性（不论单/双引号或无引号）",
          not re.search(r"\bon[a-z]{3,}\s*=", code_only, re.I), "")

    pp = Path(__file__).resolve().parent.parent / "pyproject.toml"
    webdir = Path(__file__).resolve().parent / "web"
    # 「装完 404 / 样式全丢」是**用户看得见**的那件事，两种安装形态各有各的判据：
    #   源码树里   → pyproject 的 package-data（打包那一刻的真源）；
    #   装好的包里 → index.html 引的本地资源在不在盘上（404 的真正原因）。
    # 原来只判前一种，于是从 wheel 装的包跑自检会拿到一条**假红**：它判的是一个
    # 这份安装里根本不该存在的文件。假红与假绿一样坏 —— 都会教人别信门。
    if pp.is_file():
        check("web/*.js 与 web/*.css 都进了 package-data（漏了就是装完 404 / 样式全丢）",
              all(k in pp.read_text(encoding="utf-8")
                  for k in ("web/*.js", "web/*.css")), str(pp))
    else:
        _missing = [n for n in web_local_refs(webdir) if not (webdir / n).is_file()]
        check("index.html 引的本地资源都在盘上（装完 404 / 样式全丢的直接判据）",
              not _missing, f"缺了 {_missing}")
    # 第二份清单：package-data 决定 **wheel** 里有什么，MANIFEST.in 决定 **sdist** 里
    # 有什么。同一件事写两遍，就必然走岔（发布前实测：css 只在其中一份里，靠的是
    # setuptools「顺手把 package_data 塞进 sdist」这个隐含行为）。所以这里不手写清单，
    # 拿 web/ 目录里**真实存在的扩展名**去比对 —— 少一个就是少一个。
    exts = sorted({x.suffix for x in webdir.iterdir() if x.is_file()})
    mfp = Path(__file__).resolve().parent.parent / "MANIFEST.in"
    if mfp.is_file():
        mtx = mfp.read_text(encoding="utf-8")
        miss = [e for e in exts if f"web/*{e}" not in mtx]
        check("MANIFEST.in 覆盖 web/ 里每一种扩展名（源码包少一个文件 = 从源码装的人样式全丢）",
              not miss, f"漏了 {miss}；web/ 里有 {exts}")
    else:                                   # sdist 的事：装好的 wheel 里没有这份清单
        skip("MANIFEST.in 覆盖 web/ 里每一种扩展名",
             "MANIFEST.in 只在源码树里（它管 sdist，装好的 wheel 里没有它）")

    # ── 滚动条。这一块在第十轮之前是**零命中**：跑的一直是系统默认那条
    # （17px 宽、浅灰凹槽、两头各一个箭头），背景却是 #0e1013 —— 它比页面上
    # 任何内容都亮。下面守的不是"有没有写样式"，是三个会静默失效的错法：
    #   (a) 裸写 scrollbar-width   → Chromium 121+ 整段忽略 ::-webkit-scrollbar
    #   (b) thumb:hover 用 background 简写 → 重置 background-clip，滑块当场胖一圈
    #   (c) 只留 width:3px         → 热区=视觉，看得见、点不中
    idx = Path(__file__).resolve().parent / "web" / "index.html"
    hsrc = idx.read_text(encoding="utf-8") if idx.is_file() else ""
    css = re.search(r"<style>(.*?)</style>", hsrc, re.S)
    check("index.html 有 <style> 段", css is not None, str(idx))

    # ── 页面里每一个 $('#id') 都必须真有那个 id（第74轮的真事故）
    # 事故：openChannel() 里写 `$('#qrnote')`，而 HTML 里叫 `id="chqrnote"`。
    # 于是微信那条「管理」点下去就是 `null.textContent` —— TypeError 在 click
    # 回调里静默抛出，抽屉永远打不开，屏幕上**一点反应都没有**（用户原话：
    # 「微信渠道 点击管理没反应」）。钉钉那条不走这段（它没有 login 字段），
    # 所以症状看起来像「只有微信坏了」。
    #
    # 为什么只有静态查得出来：id 拼错在语法上完全合法，只有点到那一下才炸；
    # 而 uiprobe 当时也是绿的 —— 它读的四个值全在抛点**之前**就已经设好了。
    # 这是「门查了内容、没查过程」的典型假绿。
    #
    # 定义算两个来源，缺一个就会假红：
    #   a) 静态 HTML 里的 `id="x"`；
    #   b) JS 模板字符串里拼出来的 `id="x"`（点开才存在，但源码里它同样是一个 id）。
    _ids_def = set(re.findall(r"""id\s*=\s*["']([A-Za-z0-9_\-]+)["']""", hsrc))
    _ids_def |= set(re.findall(r"""getElementById\(\s*["']([A-Za-z0-9_\-]+)["']""", hsrc))
    _ids_use = set(re.findall(r"""\$\(\s*['"]#([A-Za-z0-9_\-]+)['"]\s*\)""", hsrc))
    _dangling = sorted(_ids_use - _ids_def)
    check("页面里每个 $('#id') 都找得到对应元素（拼错 = 点下去静默无反应）",
          not _dangling,
          ("悬空：" + ", ".join(_dangling)) if _dangling
          else f"{len(_ids_use)} 处引用全部有主")
    naked = re.sub(r"/\*.*?\*/", "", css.group(1) if css else "", flags=re.S)
    # 真源搬到 web/aw.css 了（第48轮）：宿主页与插件页引的是**同一个 URL**。
    # 所以「滚动条样式还在不在」要在 aw.css 上验，而且要多验一条「宿主页不再自己
    # 留一份」—— 两份同时存在时，改一份、另一份静默生效，那正是这次要消灭的东西：
    # 第十轮只治了宿主自己，插件页在 iframe 里继续画 17px 的系统默认条。
    awpath = Path(__file__).resolve().parent / "web" / "aw.css"
    awsrc = awpath.read_text(encoding="utf-8") if awpath.is_file() else ""
    aw = re.sub(r"/\*.*?\*/", "", awsrc, flags=re.S)
    check("aw.css 在，且宿主页引了它（在 <style> 之前：首帧就要有令牌）",
          bool(awsrc) and '<link rel="stylesheet" href="/aw.css">' in hsrc
          and hsrc.index('href="/aw.css"') < hsrc.index("<style>"), str(awpath))
    check("宿主页不再自己定义滚动条伪元素（真源只许一份）",
          naked.count("::-webkit-scrollbar") == 1, f"{naked.count('::-webkit-scrollbar')} 处")
    check("颜色令牌只在 aw.css 里定义（宿主页那几行是别名，不是第二份颜色）",
          "--aw-bg:#0e1013" in aw and "#0e1013" not in naked, "")
    # 锚在**声明**上，不是锚在选择器上：`#rail::-webkit-scrollbar{width:8px}` 里
    # 也有 `::-webkit-scrollbar{` —— 全局那条被删掉，这条检查照样绿，等于空转。
    check("滚动条不是系统默认那条（锚在声明上，别被窄栏那条满足）",
          "::-webkit-scrollbar{width:var(--aw-sb)" in aw, "")
    check("箭头按钮与 corner 都处置了（默认样式里最扎眼的两处）",
          "::-webkit-scrollbar-button{display:none" in aw
          and "::-webkit-scrollbar-corner{background:transparent}" in aw, "")
    outside = re.sub(r"@supports \(-moz-appearance:none\)\s*\{.*?\n  \}", "", aw, flags=re.S)
    check("scrollbar-width/color 只出现在 -moz 门内",
          "scrollbar-width" not in outside and "scrollbar-color" not in outside, "")
    # 视觉粗细来自 base 那条：3px 透明边 + background-clip:padding-box 把热区削窄。
    # 删掉任一个，滑块就画成热区全宽（4px → 10px，窄栏 2px → 8px），而下面的
    # hover 检查仍然绿 —— 它只证明"悬停没用简写"，证明不了"本来就是细的"。
    thumb = re.search(r"::-webkit-scrollbar-thumb\s*\{([^}]*)\}", aw)
    check("thumb 用 3px 透明边 + padding-box 削出视觉粗细（缺了就胖成热区）",
          bool(thumb) and "background-clip:padding-box" in thumb.group(1)
          and "border:3px solid transparent" in thumb.group(1), "")
    hov = re.search(r"::-webkit-scrollbar-thumb:hover\s*\{([^}]*)\}", aw)
    check("thumb:hover 用 background-color（简写会重置 background-clip）",
          bool(hov) and "background-color" in hov.group(1)
          and not re.search(r"(?<!-)background\s*:", hov.group(1)), "")
    # 这一条守的是**这次改动本身**：深浅只能有一个判据（<html data-theme>），
    # 由设置面板决定。@media 一旦回来，就有两个判据同时说话 —— 「设成深色的人
    # 被系统切浅」会以最难查的方式重演（CSS 静默盖掉 JS 的决定）。
    flat = re.sub(r"\s+", "", aw)
    # 判据仍然只有一个，但门换了个位置：@media 允许回来，**只许**带 :not([data-theme])
    # 的门 —— 属性一出现它立刻失效，两条判据永远不可能同时说话。这一条守的是
    # 「有人图省事把门去掉」，那正是第十轮踩过的坑。
    check("深浅只有一个判据：@media 那条必须带 :not([data-theme]) 的门",
          re.search(r':root\[data-theme="light"\]\{', flat) is not None
          and "@media(prefers-color-scheme:light){:root:not([data-theme]){" in flat, "")

    def _light_decls(src: str) -> list:
        """抠出两处浅色块的 --aw-* 声明（排序后比对）。"""
        out = []
        for m in re.finditer(
                r':root(?:\[data-theme="light"\]|:not\(\[data-theme\]\))'
                r'\{([^}]*)\}', src):
            out.append(sorted(re.findall(r"(--aw-[a-z-]+:[^;]+);", m.group(1))))
        return out

    _lits = _light_decls(aw)
    check("两处浅色逐字相同（[data-theme=light] 与 @media 兜底 —— 同一份浅色写两遍，"
          "正是要漂移的地方）",
          len(_lits) == 2 and _lits[0] == _lits[1] and len(_lits[0]) >= 11,
          f"{[len(x) for x in _lits]}")
    # 数**声明**而不是数子串：`@media (prefers-color-scheme:light)` 里也含
    # "color-scheme:light"，直接 count 会数出 3 个，看着像多了、其实是媒体查询。
    # 声明一定被分号夹住（令牌块里前一条永远是 `…;`）。
    check("深浅两套 color-scheme（缺浅色那套，浅色系统上仍画深色原生控件）",
          ";color-scheme:dark;" in flat and flat.count(";color-scheme:light;") == 2, "")
    th = re.search(r"#thread\s*\{([^}]*)\}", naked)
    check("#thread 的 gutter 单边常驻（both-edges 会让正文比标题多缩 10px）",
          bool(th) and "scrollbar-gutter:stable" in th.group(1)
          and "both-edges" not in th.group(1), "")
    # 3:1 是算出来的，不是看着够 —— .55 实测 2.67:1（这段注释第一版就这么错的）
    # 锚在**语义特征**上（这一块声明了 color-scheme:dark），不是锚在"第一个 :root"。
    # 上一版锚位置，暗色块被删掉就落到浅色块（alpha .8），照样绿 —— 空转的第二次。
    # `[\d.]+`：`1`（整数）、`.62`、`0.62` 都合法，别把写法差异当失败。
    # 选择器可能是裸 :root，也可能带一截属性（:root[data-theme="light"]）——
    # 浅色那一套从「跟随系统」改成「由设置决定」之后就长这样了。锚的仍是
    # color-scheme 这个**语义特征**，不是选择器写法。
    dark_root = re.search(
        r":root(?:\[[^\]]*\])?\{([^}]*color-scheme:dark[^}]*)\}", flat)
    light_root = re.search(
        r":root(?:\[[^\]]*\])?\{([^}]*color-scheme:light[^}]*)\}", flat)

    def _alpha(block: str, var: str):
        """取某个 --aw-sb* 变量的 alpha；取不到返回 None（None 一律判失败，别当 0 放过）。"""
        m = re.search(var + r"rgba\(\d+,\s*\d+,\s*\d+,\s*([\d.]+)\)", block)
        return float(m.group(1)) if m else None

    a_dark = _alpha(dark_root.group(1) if dark_root else "", "--aw-sb-thumb:")
    check("暗色静止档 alpha ≥ .6（低于此不到 WCAG 1.4.11 的 3:1）",
          a_dark is not None and a_dark >= 0.6, f"alpha={a_dark}")
    # 只验暗色是不够的：浅色覆盖被删（合并冲突、误删）就退回暗色 .62，
    # 而 .62 落到 #f6f7f9 上只有 ~1.8:1 —— 浅色模式下滚动条基本看不见。
    a_light = _alpha(light_root.group(1) if light_root else "", "--aw-sb-thumb:")
    check("浅色静止档 alpha ≥ .78（暗色 .62 落到浅底上只有 ~1.8:1）",
          a_light is not None and a_light >= 0.78, f"alpha={a_light}")
    h_dark = _alpha(dark_root.group(1) if dark_root else "", "--aw-sb-thumb-hi:")
    h_light = _alpha(light_root.group(1) if light_root else "", "--aw-sb-thumb-hi:")
    check("两套悬停档都在，且各自比静止档更亮（两档不能塌成一档）",
          None not in (h_dark, h_light) and h_dark > a_dark and h_light > a_light,
          f"暗 {a_dark}→{h_dark} 浅 {a_light}→{h_light}")
    # 让 #rail 真能滚的是这两条，不是滚动条样式：少了 overflow-y:auto 就没有容器，
    # 少了 .rbtn 的主尺寸，flex 子项会先缩到 min-content 把图标压扁 —— 滚动条永不出现。
    check("窄栏真的能滚（少了这两条，下面 keepTop 那条就是空转）",
          "overflow-y:auto" in naked
          and re.search(r"#rail\s+\.rbtn\s*\{[^}]*flex:0 0 auto", naked) is not None, "")
    rsb = re.search(r"#rail::-webkit-scrollbar\s*\{([^}]*)\}", naked)
    rw = re.search(r"width\s*:\s*(\d+)px", rsb.group(1)) if rsb else None
    check("窄栏热区 ≥ 8px（热区=视觉就点不中）",
          bool(rw) and int(rw.group(1)) >= 8, rw.group(0) if rw else "无 width")
    check("窄栏重绘保住 scrollTop（否则点靠下的图标会跳回顶部）",
          "const keepTop = rail.scrollTop" in hsrc and "rail.scrollTop = keepTop" in hsrc, "")
    # 窄栏一旦重设 thumb，特异性就抬到 (1,0,1)，全局 :hover 当场失效 ——
    # 那正是上一版"补一条 hover 覆盖回去"的来源。这一条守的是"别再加回去"。
    check("窄栏不重设 thumb（只改 width，颜色与边框全部继承全局）",
          re.search(r"#rail::-webkit-scrollbar-thumb", naked) is None, "")

    # ── 「一份样式，插件自己引」（第49轮：宿主不再注入）─────────────────────
    # 发布前这里有过第三种用法：宿主在 iframe 的 load 时把 aw.css 插进去、顺手把
    # data-theme 贴过去，插件零协商。撤掉了，理由不是技术上的（docs/host-styles.md §2）：
    # 悄悄改别人的文档等于替作者做决定，还会把「这个页面没借宿主样式」这件事藏起来 ——
    # 于是插件永远只有下限（滚动条），永远到不了上限（控件语言）。
    # 这几条门是专门挡「下次又有人觉得兜底更省事」的。
    check("宿主不往插件页里注入样式（撤掉注入：不碰别人的文档一个字节）",
          "skinFrame" not in hsrc and "data-aw-skin" not in hsrc
          and "contentDocument" not in hsrc, "")
    # ── 内联脚本不许被 HTML 从中间截断（第50轮的血）────────────────────────
    # 5bf7a9f 里我在**注释**中写了一个字面量的 script 结束标记。HTML 解析器不认识
    # JS 注释，它只认那串字符（后面跟 > 、空格、斜杠都算），于是把内联脚本从那里
    # 关掉了：后面 1500 行 JS 全变成**页面正文**，boot() 一次都没跑 ——
    # 症状是「#stage 永远停在正在连上…」，而 DOM 里冒出 src="/plugin/${p.id}/"
    # 这种未插值的 iframe（模板字符串被当成标签解析了）。
    #
    # 为什么不能数 </script> 的个数：那次是 5 个开、5 个闭 —— 注释里那个「假的」
    # 正好顶替了真正的那个，计数门照样绿。所以这两条门都落在**症状**上。
    from html.parser import HTMLParser

    class _PageText(HTMLParser):
        """按 HTML 解析器的切法，分开收「正文文本」与「内联脚本体」。"""

        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.texts: list[str] = []
            self.bodies: list[str] = []
            self._buf: list[str] | None = None

        def handle_starttag(self, tag, attrs):      # noqa: D102 - 只用这几个钩子
            if tag == "script":
                self._buf = []

        def handle_endtag(self, tag):               # noqa: D102
            if tag == "script" and self._buf is not None:
                self.bodies.append("".join(self._buf))
                self._buf = None

        def handle_data(self, data):                # noqa: D102
            if self._buf is not None:
                self._buf.append(data)
            else:
                self.texts.append(data)

    _pg = _PageText()
    _pg.feed(hsrc)
    _marks = ("function ", "=> ", "const ", "document.", "${")
    _leak = [t.strip() for t in _pg.texts if any(k in t for k in _marks)]
    check("宿主页正文里没有 JS 源码（内联脚本没被提前截断）",
          not _leak, (_leak[0][:80] if _leak else "正文里没有 JS 片段"))
    # 第二条门盯的是「脚本本身还完整吗」：被截断时 paintStage / boot 会跑到**正文**里，
    # 主脚本体就只剩开头那一截。上一版这条写的是「末尾是不是 boot 的 })();」——
    # 变异验证时它照样是 ok（截断后最长的那段是 head 脚本），装饰品，换掉了。
    # 认人不能按长度：变异下泄漏的注释里有 `<script src="/aw.js">`，它会在正文里
    # 重新打开一个 script 元素，把后面漏下来的 JS 全吞进脚本体 —— 「最长的那段」
    # 于是应有尽有。主内联脚本的头一句就是 "use strict";，按它认。
    _main = next((b for b in _pg.bodies if b.lstrip().startswith('"use strict";')), "")
    check("主内联脚本里画得出来（\"use strict\" 开头那段里头有 paintStage / boot）",
          "function paintStage(" in _main and "async function boot()" in _main,
          f"主脚本体 {len(_main)} 字符")

    check("分层还在（引进来那份不会反客为主：未分层的规则永远赢过分层）",
          "@layer aw.tokens, aw.base;" in aw and aw.count("@layer aw.") >= 3, "")
    # 指导落在开发者模式里。那份 guide 的令牌必须**从 aw.css 现读**，不许手写一份
    # 清单 —— 两份措辞必然漂移，然后 agent 照着旧的那份写，页面上没反应，而没人
    # 知道是名字错了。与 host_services 从活代码反射是同一条判据。
    from . import devtools as _gdt
    _guide = _gdt.style_guide()
    _gtoks = set(re.findall(r"--aw-[a-z0-9-]+", _guide["text"]))
    _ctoks = set(re.findall(r"--aw-[a-z0-9-]+", awsrc))
    check("dev_style_guide 的令牌全部来自 aw.css（现读，不是手写清单）",
          bool(_gtoks) and _gtoks <= _ctoks, f"{len(_gtoks)} 个 / aw.css {len(_ctoks)} 个")
    check("dev_style_guide 给的是能直接粘的那两行（引样式 + 引桥）",
          'href="/aw.css"' in _guide["text"] and 'src="/aw.js"' in _guide["text"], "")
    check("dev_style_guide 明说「宿主不会替你注入」（否则读者会以为引不引都一样）",
          "宿主不会替你注入" in _guide["text"], "")
    check("dev_host_services 指向 guide，不自己再写一份样式细节",
          "dev_style_guide" in _gdt.host_services()["text"], "")
    # 「没借」必须看得见，但**不判它错**：没引 aw.css 不是坏页面，只是没借。
    # 这条门盯的就是这个分寸 —— 谁把它改成 ok=False，就走回「替它做决定」那条路。
    from . import pagecheck as _gpc
    _sf = inspect.getsource(_gpc.Worker._style_facts)
    check("page_check 有「样式事实」这一面，且恒 ok=True（没借不判错）",
          "style" in _gpc.KNOWN_AREAS and '"ok": True' in _sf
          and "dev_style_guide()" in _sf, "")
    check("样式事实三项都数（引没引 / 裸 hex / 自写滚动条）",
          all(k in _gpc.STYLE_JS for k in ("aw_css", "::-webkit-scrollbar", "--aw-")), "")
    # 判据本身必须认得出「契约那一份」，否则它会把自己数成抄的：
    # ``styleSheets[i].href`` 是**解析后的绝对 URL**（http://host:port/aw.css），
    # 而 ``getAttribute('href')`` 是原样的 ``/aw.css``。只比字符串 → 每个老实引了
    # aw.css 的页面都会被告知「你还有 27 处裸 hex」，而那 27 处正是 aw.css 里的。
    # 这条门盯的是**按路径判定**，不是按写法判定。
    check("样式判据按路径认 /aw.css（绝对 URL 也算契约那一份，不被数成抄的）",
          "new URL(h, d.baseURI).pathname === '/aw.css'" in _gpc.STYLE_JS
          and "isAw(href)" in _gpc.STYLE_JS, "")

    # ── 对话闸门（第十二轮）。这一节守的是**四类会静默失效的错法**：
    #   (a) 忙碌判断散在多处 → 总有一处忘了改，两轮并发就从那儿进来；
    #   (b) 清空发生在受理之前 → 被拒的那句字没了（原来就是这样丢的）；
    #   (c) 停止键还是 type=submit → 按「停止」会先提交一次表单；
    #   (d) cancel 的 Future 没人取 → 「已请求取消」可能是句空话。
    print("[16] 对话闸门：忙时禁发、按得动停止、丢不了字")
    tj = (Path(__file__).resolve().parent / "web" / "turn.js")
    tjsrc = tj.read_text(encoding="utf-8") if tj.is_file() else ""
    check("turn.js 在（纯状态机：无 DOM / 无网络 / 无定时器，才能在 node 里跑）",
          bool(tjsrc) and not any(k in tjsrc for k in
                                  ("document", "fetch(", "setTimeout", "window.")), str(tj))
    check("宿主页引用了它", '<script src="/web/turn.js">' in html, "")
    tcode, tbody, thdrs = get(base, "/web/turn.js")
    check("取得到，且是 javascript（取不到就退回只有两档的退化版：不能停）",
          tcode == 200 and "javascript" in (thdrs.get("content-type") or ""),
          f"{tcode} {thdrs.get('content-type')} {len(tbody)}B")
    # (a) 判据只有一处：按键、回车、程序化提交都汇到 submitDraft，它第一句就是判据。
    # 原来这条只证明「那一行在」：在 ta.onkeydown 或 btn.onclick 里**另加**一处
    # `if (!TM.canSubmit(...))` 也照样绿 —— 而那正是这一节声称要防的「两处判断」。
    # 判据改成数调用点。
    n_can = html.count("TM.canSubmit(")
    check("发送的忙碌判据只有一处（全文件只调一次 TM.canSubmit）",
          n_can == 1, f"调用点 {n_can} 处")
    # 名字要诚实：这条断言的是「闸门先于读输入框」，不是「空消息不占闸门」。
    # str.index 找不到就抛 ValueError —— 那会把 main() 直接打断：后面 turn.js、
    # package-data 那几条一条都跑不到，输出还从「N 通过 / M 失败」变成 traceback。
    # 缺哪段就判这一条失败，不许掀桌。
    _gate, _text = html.find("if (!TM.canSubmit(phaseOf(pid)))"), html.find("const text = ta.value.trim();")
    check("忙碌判据在取文本之前（忙时连输入框都不读，更不会去清它）",
          0 <= _gate < _text, f"gate={_gate} text={_text}")
    # (b) 被拒要能回滚：把话放回输入框，并且**不**在对话里留下「我说过的话」。
    check("被拒时把原文放回输入框", "restoreDraft(pid, text)" in html, "")
    check("被拒时把那句从对话里收回（不假装说过）", "dropMsg(pid, mine)" in html, "")
    # 原来那句话里嵌着 \n 与 8 个空格 —— 锚的是**排版**不是语义：换个缩进、
    # 或写成单行，行为没变也会红。空白一律不敏感。
    check("回滚只在 sending 这一档发生（迟到的 reject 不许解锁在跑的一轮）",
          re.search(r"case 'reject':\s*\n\s*return p === SENDING \? IDLE : p;", tjsrc) is not None, "")
    # (c) 停止键与发送键是同一个 DOM 位：它不能是 submit，否则按停止会先提交一次。
    check("发送键是 type=button（按「停止」不许顺带提交表单）",
          'id="sendb" type="button"' in html, "")
    # `"ta.disabled" not in html` 两边都不准：写 `ta.disabled = false`（重绘后
    # 显式保持可编辑）会假红；而 `ta.readOnly = true` 或 `setAttribute('disabled')`
    # 这两种**真会禁用**的写法一个都抓不到。锚到「会把它关掉」的三种形态上。
    check("忙碌时输入框**不**禁用（字是人的东西，收走的只是「现在能送出去」）",
          not re.search(r"ta\.disabled\s*=\s*(true|'disabled'|\"disabled\")"
                        r"|ta\.readOnly\s*=\s*true"
                        r"|setAttribute\(\s*['\"]disabled", html), "")
    check("按钮五态由纯函数给（界面里没有第二处「忙不忙」的判断）",
          "const spec = TM.btn(phaseOf(pid));" in html, "")
    # 停止：请求 ≠ 完成，终态看事件；等不到终态要有兜底，否则永久转圈。
    check("停止真的发了 /cancel（原来全文件只调用过 0 次）",
          "/api/p/${pid}/cancel" in html, "")
    check("终态读 status（不读就分不出「答完了」「被停止了」「失败了」）",
          "const stopped = st === 'cancelled';" in html
          and "st !== 'completed' && st !== 'cancelled'" in html, "")
    # 停止 = 撤回：那一轮从模型看到的历史里退回去，界面上塌成一枚记号。
    # 旧的那句尾注（「已经跑完的操作不会撤回」）连同正文一起消失了 —— 它不是被
    # 「改成另一种说法」，而是被一个**不同的问题**取代：这一轮还算不算数。
    check("停止后塌成一枚记号（不是正文 + 一句尾注）",
          "function collapseTurn" in html and 'class="retract"' in html
          and "stopnote" not in html and "markStopped" not in html, "")
    check("请求停止后等不到终态有兜底（否则界面永久「正在停止…」，只能重启）",
          "stopTimeout" in html and "STOP_WAIT_MS" in html, "")
    check("取消没被受理就退回去（不把「没停成」画成「停了」）",
          "setPhase(pid, 'cancelFailed')" in html and "turn.cancel_failed" in html, "")
    # (d) link.py：cancel 的 Future 必须有人取，而且不许拿 _send_lock（回调可能在
    #     注册线程里同步跑，而注册那段正持锁 —— 非重入，那个 HTTP handler 会永久阻塞）。
    lj = Path(__file__).resolve().parent / "link.py"
    ljsrc = lj.read_text(encoding="utf-8")
    tree = ast.parse(ljsrc)
    # ast.walk **不保证顺序**，而 link.py 里有两个同名 cancel：Link.cancel 与
    # Hub.cancel。靠「walk 到的第一个」去定位就是靠实现细节 —— 顺序一变（类顺序、
    # 换成 DFS）就会去校验 Hub.cancel，那里没有 add_done_callback，这条断言从此
    # 永远红、而且指错地方。锚到「Link 类体内的那个方法」。
    def _meth(cls_name: str, meth: str):
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == cls_name:
                for sub in node.body:
                    # async def 也算：只认 FunctionDef 的话，将来把它改成
                    # `async def` 会让下面两条断言在空集合上**自动通过**
                    # （"x" not in set() 恒真），守卫就此静默失效。
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == meth:
                        return sub
        return None

    fn = _meth("Link", "cancel")
    check("定位到 Link.cancel（不是同名的 Hub.cancel）", fn is not None, "")
    calls = {n.func.attr for n in ast.walk(fn) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute)} if fn else set()
    check("link.cancel 真的取了 Future（add_done_callback）",
          "add_done_callback" in calls, str(sorted(calls)))
    check("link 有一个 _cancel_done 回调（异常落地成事件，不许躺着）",
          "def _cancel_done" in ljsrc and '"turn.cancel_failed"' in ljsrc, "")
    have = _meth("Link", "_cancel_done")
    check("定位到 Link._cancel_done（定位不到，下面两条就是空转）", have is not None, "")
    # 纯 AST 判据：名字与属性都算。按源码片段比会被注释误伤 ——
    # 而 _cancel_done 的注释里恰好写了「不拿 _send_lock」，那就成了自我否定。
    used = {n.id for n in ast.walk(have) if isinstance(n, ast.Name)} if have else set()
    attr = {n.attr for n in ast.walk(have) if isinstance(n, ast.Attribute)} if have else set()
    check("_cancel_done 里不拿 _send_lock（非重入锁：会让注册它的线程永久阻塞）",
          "_send_lock" not in used and "_send_lock" not in attr,
          str(sorted(used & {"_send_lock"}) or sorted(attr & {"_send_lock"})))
    # 原来 grep 的是那五个字，而 link.py 里**一处注释**就写着它（_open_turn 的
    # finally 里「否则聊天会永远回『上一轮还没结束』」）—— 就算把真正的返回值改掉
    # 也照样绿。锚到 return 上。
    check("服务端契约不变（第二条仍回「上一轮还没结束」，界面负责让它不发生）",
          'return "上一轮还没结束"' in ljsrc, "")
    if pp.is_file():
        check("turn.js 也在 package-data 里（web/*.js 那条覆盖它）",
              "web/*.js" in pp.read_text(encoding="utf-8"), "")
    else:                                   # 同一条事的等价判据：它真的在盘上
        check("turn.js 装进包里了（web/*.js 在 wheel 里的等价事实）",
              (Path(__file__).resolve().parent / "web" / "turn.js").is_file(), "")

    # ── ocr 第一轮评审（14 条）。这一节守的是「评审修完又长回去」。
    # 每条都锚到**语义特征**而不是位置：位置会漂，语义不会。
    print("[17] 评审第一轮：终态不丢字 · 快照不复活 · 索引跟着挪 · 停止可机读")
    check("终态里的 d.text 在没有气泡时也接住（中途进页面 / 重连）",
          "if (!m && d.text) m = push(pid, { role: 'it', text: d.text, tools: [] });" in html, "")
    # 数「(S.tick[pid] || 0)」出现几次是**假判据**：它一共 4 处，其中一处是 on()
    # 里的自增（`S.tick[pid] = (S.tick[pid] || 0) + 1`），不是守卫 —— 删掉 warm
    # 那条仍剩 3 处，照样绿。改锚**每个函数里**的守卫形状。
    def _jsfn(name: str) -> str:
        i = html.find("function " + name + "(")
        if i < 0:
            return ""
        j = html.find("\n}\n", i)          # 列 0 的 }：内层的都是缩进的
        return html[i:j] if j > i else ""
    _ls, _wm = _jsfn("loadState"), _jsfn("warm")
    check("loadState 里也判快照是否过期（一个旧快照就能把闸门重新打开）",
          "!== (tick0[pid] || 0)) continue;" in _ls and _ls.count("tick0") >= 2,
          f"loadState {len(_ls)} 字符")
    check("warm 里也判快照是否过期（另一个窗口在跑时尤其要命）",
          "=== tick0" in _wm, f"warm {len(_wm)} 字符")
    check("删一条消息要挪 S.cur（否则流式文本灌进别人的气泡）",
          "cur > i ? cur - 1 : cur" in html, "")
    check("回填成功才撤那句话（先回填、后决定）",
          "if (restoreDraft(pid, text)) {" in html, "")
    check("回填失败就把它留在对话里并标成没送出去（不静默丢字）",
          "mine.failed = true" in html and "m.failed ? ' failed' : ''" in html, "")
    # 撤回的判据**只有一条**，而且不在界面里：服务端说这一轮算不算数
    # （`turn.completed.retracted`）。界面若自己再判一遍，判错的方向恰好是
    # 「把一份真答案撤掉」—— 它手上没有「我请求过停止的那几轮」这份名单。
    check("撤回的判据由服务端给（界面不自己再判一遍）",
          "stopped && d.retracted" in html and "collapseTurn(pid, d.turnId" in html, "")
    check("停掉那一轮时，残余的工具卡当场收尾（否则组头一直报「进行中」）",
          "if (t.status === '运行中') t.status = '已中断';" in html, "")
    check("停止的结果看机器码，不看中文串（改一个字不会静默走错分支）",
          "code === 'cancelling'" in html and "startsWith('已请求取消')" not in html, "")
    # 原来 grep 的是一句中文注释：改个措辞就假红，而给退化版**真**加上停止
    # 却不碰注释就假绿 —— 两种错法都不报。改锚它的形状。
    _fb = html[html.find("const TM = (typeof TURN === 'object' && TURN) ? TURN : {"):]
    _fb = _fb[:_fb.find("\n};")] if "\n};" in _fb else ""
    check("退化版 turn.js：不给「停止」、也不复刻转移表",
          "next:" in _fb and "canStop: () => false" in _fb and "action: 'stop'" not in _fb,
          f"退化版 {len(_fb)} 字符")
    check("_pending 这个死字段不在了（设了没人读）", "_pending" not in html, "")
    # link.py 侧
    check("link.cancel 返回机器可读 status", '"status": "cancelling"' in ljsrc, "")
    check("取消回执带上**被取消那一轮**的 id（不是回调时的 self._turn）",
          "lambda f: self._cancel_done(f, turn_id)" in ljsrc
          and 'getattr(self._turn, "turn_id"' not in ljsrc, "")
    check("调度失败时把没 await 的协程 close 掉（否则 GC 喷 RuntimeWarning）",
          'getattr(coro, "close", None)' in ljsrc, "")

    # ── 会话（P0）──────────────────────────────────────────────────
    print("[18] 会话：归我们所有的一份数据，不是服务端的状态")
    # 挑一个**真的存在**的程序：写死 pomodoro 会让这一节跟着工作台数据一起红，
    # 而它想验的是会话本身。工作台里哪个在就用哪个，一个都没有就用小助理。
    _pid = next((p["id"] for p in rt.state()["programs"] if p["id"] != "assistant"),
                "assistant")
    _stmp = Path(tempfile.mkdtemp())
    fake._rt = rt                       # 从这一行起，替身开始真有会话
    fake.root = _stmp
    fake._pid = _pid
    _sid0 = fake.link(_pid).sid

    code, body, _ = get(base, f"/api/p/{_pid}/sessions")
    _sess = json.loads(body.decode("utf-8")) if code == 200 else {}
    check("会话列表 200 且带当前会话", code == 200 and _sess.get("sid") == _sid0, str(code))
    check("列表非静默（truncated/shown 都在）",
          "truncated" in _sess and "shown" in _sess, str(_sess)[:200])

    code, body, _ = get(base, f"/api/p/{_pid}/session/{_sid0}")
    _one = json.loads(body.decode("utf-8")) if code == 200 else {}
    check("单个会话 200，total/shown 齐", code == 200 and _one.get("total") == 0, str(code))
    code, body, _ = get(base, f"/api/p/{_pid}/session/{_sid0}?limit=5")
    _lim = json.loads(body.decode("utf-8")) if code == 200 else {}
    check("limit 生效且不谎报截断", _lim.get("shown") == 0 and _lim.get("truncated") is False,
          str(_lim)[:200])
    code, body, _ = get(base, f"/api/p/{_pid}/session/s_deadbeef")
    check("不存在的会话 404（不假装空会话）", code == 404, str(code))

    r = post(base, f"/api/p/{_pid}/session/new", {})
    _sid1 = r.get("sid") or ""
    check("新建会话拿到 sid", r.get("status") == "ok" and _sid1.startswith("s_"), str(r))
    check("新会话与旧的不同", _sid1 and _sid1 != _sid0, f"{_sid1} vs {_sid0}")

    r = post(base, f"/api/p/{_pid}/session/switch", {"sid": _sid0})
    check("切回旧会话", r.get("status") == "ok" and r.get("sid") == _sid0, str(r))
    r = post(base, f"/api/p/{_pid}/session/rename", {"sid": _sid1, "title": "另一个话题"})
    check("改名成功", r.get("status") == "ok" and r.get("title") == "另一个话题", str(r))

    _l = fake.link(_pid)
    _l._busy = True                    # 模拟「这一轮还在跑」
    r = post(base, f"/api/p/{_pid}/session/switch", {"sid": _sid1})
    check("忙时拒绝切换，且回 409 + 人话", r.get("status") == "busy" and "等它停下来" in str(r.get("message")),
          str(r))
    _l._busy = False

    r = post(base, f"/api/p/{_pid}/session/switch", {"sid": "bad-shape"})
    check("坏 sid 被 400 挡下（形状在门口就收紧）", r.get("status") == "bad", str(r))

    r = post(base, f"/api/p/{_pid}/session/delete", {"sid": _sid1})
    check("删除完成", r.get("status") == "ok", str(r))
    check("删除只是搬家（.trash 里有，原目录没有）",
          any((_stmp / "sessions" / ".trash" / _pid).glob(f"{_sid1}.*.jsonl"))
          and not (_stmp / "sessions" / _pid / f"{_sid1}.jsonl").exists(), "")

    # 数据层：落盘形状与投影
    _d = fake.link(_pid).as_dict()
    check("as_dict 带 sid/turns/truncated", all(k in _d for k in ("sid", "turns", "truncated")), str(_d))
    _l._record_user("人说的话")
    _l._record_user("[系统] 能力面已更新", sys=True)
    _msgs = _l.store.messages(_pid, _l.sid)
    check("接力消息被标成 sys（不冒充人话）", _msgs[-1]["sys"] is True, str(_msgs[-1]))
    check("sys 消息照样进模型上下文（当时模型确实看见了）",
          len(_l._ctx()) == 2, [m.text for m in _l._ctx()])
    _l.store.append_call(_pid, _l.sid, "status", {}, "ok")
    check("工具卡不进上下文（协议只允许 user/agent + 文本）",
          len(_l._ctx()) == 2, [m.text for m in _l._ctx()])

    # 显式 history：这一条是「切会话不需要动 SDK 内部状态」的前提
    check("每轮显式传 history（真相在我们这份 store 上）",
          "history=base" in ljsrc, "")
    check("接力消息走 sys=True", "_one_turn(handoff, sys=True)" in ljsrc, "")
    check("会话落盘由 Link 自己写（不靠 caller.history）",
          "self.store.append_user" in ljsrc and "self.store.append_agent" in ljsrc, "")

    print("[19] 选中复制：三道闸，一处没开就等于没开")
    from . import shell as sh

    sh_src = Path(__file__).with_name("shell.py").read_text(encoding="utf-8")
    html_src = (Path(__file__).parent / "web" / "index.html").read_text(encoding="utf-8")

    check("建窗时显式打开 text_select（不传 = pywebview 默认关掉选中）",
          "text_select=True" in sh_src, "")
    check("老版本 pywebview 不认这个参数时能退回（不整窗起不来）",
          "except TypeError" in sh_src, "")

    # 根因①②：用 pywebview **自己的**默认值与**自己的**判据复现，而不是我们的复述
    try:
        import webview as _wv
        _wvdir = Path(_wv.__file__).parent
        _win_src = (_wvdir / "window.py").read_text(encoding="utf-8")
        _cz = (_wvdir / "js" / "customize.js").read_text(encoding="utf-8")
        _m = re.search(r"text_select: bool = (\w+)", _win_src)
        check("pywebview 的 text_select 默认是 False（根因，不是我们配错）",
              bool(_m) and _m.group(1) == "False", _m.group(0) if _m else "没找到")
        check("默认 False 会变成 disableTextCss 的注入条件",
              "disableText = '%(text_select)s' === 'False'" in _cz, "")
        check("注入的正是 body{user-select:none}（整页，不是某个控件）",
              "body {-webkit-user-select: none" in _cz, "")
    except Exception as exc:
        check("pywebview 可读源码（读不到就跳过根因复现）", True, f"跳过：{exc}")

    # 我们的页面必须压得住它：id 选择器 (1,0,0) 胜过 body (0,0,1)
    def _spec(sel: str) -> tuple[int, int, int]:
        ids = len(re.findall(r"#[\w-]+", sel))
        cls = len(re.findall(r"\.[\w-]+|\[[^\]]*\]|:(?!:)[\w-]+", sel))
        el = len(re.findall(r"(?:^|[\s>+~])([a-zA-Z][\w-]*)", sel))
        return ids, cls, el

    check("对话区有 user-select:text（显式，不靠继承）",
          "#thread,.dlg{user-select:text" in html_src, "")
    check("它用 id 选择器，特异性压得住 body 的 none",
          _spec("#thread") > _spec("body") and "#thread,.dlg{user-select:text" in html_src,
          f"{_spec('#thread')} vs {_spec('body')}")
    check("开关标签仍然不许选中（不为了复制把整页放开）",
          "user-select:none" in html_src, "")

    # 用 find 而不是 index：旧代码里根本没有这一段，index() 会抛 ValueError
    # 把整节 selftest 带走 —— 验收在病还在的时候必须「红」，不能「炸」。
    _pos = html_src.find("if (e.key !== 'c'")
    _ctrl = html_src[_pos:_pos + 320] if _pos >= 0 else ""
    check("Ctrl+C 有兜底（accelerator 被关时也能复制）",
          "copySelection()" in _ctrl, _ctrl[:90] or "找不到兜底块")
    check("兜底不拦原生那条路（没有 preventDefault）",
          bool(_ctrl) and "preventDefault" not in _ctrl, _ctrl[:90] or "找不到兜底块")
    check("输入框自己的选区不被接管（那里交给浏览器）",
          "selectionStart !== a.selectionEnd" in html_src, "")
    check("写剪贴板失败有第二条路（execCommand 回退）",
          "execCommand('copy')" in html_src, "")
    check("流式重绘不抹掉已建立的选区",
          "sel.anchorNode" in html_src and "threadDirty = true" in html_src, "")
    check("选区消失后补画欠下的那一帧",
          "selectionchange" in html_src and "threadDirty = false" in html_src, "")

    # 真代码路径 + 假 WebView2：不猜「应该会设上」，而是调一次看它设了什么
    #
    # 替身必须**带线程亲和性**。真实控件是 WinForms 控件，从别的线程碰它就是跨线程 COM；
    # 旧的替身只有 CoreWebView2.Settings 三个字段，没有 InvokeRequired / BeginInvoke ——
    # 于是「在非 UI 线程上直接碰控件」这件事在测试里**根本不存在**，[19] 全绿说明不了任何事。
    # 这一版让替身自己跑一条消息循环：BeginInvoke 的活真的由另一条线程执行。
    class _FakeUi:
        """一条真的在跑消息循环的线程（模拟 WinForms 的 UI 线程）。"""

        _LIVE: list = []                 # 所有活着的替身，收尾时统一收

        def __init__(self, responsive: bool = True) -> None:
            self.responsive = responsive
            self.q: queue.Queue = queue.Queue()
            self.thread = threading.Thread(target=self._loop, name="fake-ui", daemon=True)
            self.thread.start()
            _FakeUi._LIVE.append(self)

        def stop(self) -> None:
            """收尸：投个哨兵让消息循环退出。daemon 不该是「线程收不掉」的借口
            —— 门自己漏线程，久了会让后面的时序断言变得不可解释。"""
            self.q.put(None)

        def _loop(self) -> None:
            while True:
                job = self.q.get()
                if job is None:
                    return
                job()

        def post(self, job) -> None:
            if self.responsive:      # 不响应 = 消息循环卡着，投递进去石沉大海
                self.q.put(job)

        def call(self, fn, timeout: float = 5.0):
            """在 UI 线程上跑 fn，并把结果/异常带回调用者（模拟「人点了一下」）。"""
            box: dict = {}
            done = threading.Event()

            def _job() -> None:
                try:
                    box["v"] = fn()
                except BaseException as exc:   # noqa: BLE001 —— 要原样带回给调用者
                    box["e"] = exc
                finally:
                    done.set()

            self.q.put(_job)
            if not done.wait(timeout):
                # 旧版是 done.wait(5) 之后直接取 box：卡住时返回 None，
                # 于是一条「在 UI 线程上做了什么」的断言会在空值上变绿。
                # 替身的失败必须响亮。
                raise TimeoutError(f"UI 线程 {timeout:g}s 内没有执行")
            if "e" in box:
                raise box["e"]
            return box.get("v")

    class _Settings:
        """字段名与 ``CoreWebView2.Settings`` **逐字一致**。

        为什么要专门写这句：第一次写成了 ctx/acc/dev，``open_copy_doors`` 照样返回
        True（Python 允许给任意对象加属性），断言却全是 None —— 那是一份假绿。
        替身的字段名错一个字母，这节测试就变成了空转。

        每个写入都记下**是哪条线程写的** —— 这一轮的全部判据都在那一列上。
        """

        def __init__(self) -> None:
            # 全部走 object.__setattr__：初始化**不是**被测代码的写入，不许进 log。
            object.__setattr__(self, "log", [])
            object.__setattr__(self, "AreDefaultContextMenusEnabled", None)
            object.__setattr__(self, "AreBrowserAcceleratorKeysEnabled", None)
            object.__setattr__(self, "AreDevToolsEnabled", None)

        def __setattr__(self, name: str, value: object) -> None:
            self.log.append((name, value, threading.current_thread().name))
            object.__setattr__(self, name, value)

        def writers(self) -> set:
            return {t for _, _, t in self.log}

    class _Core:
        def __init__(self) -> None:
            self.Settings = _Settings()

    class _WV:
        """像 WinForms 控件那样如实回答「你现在是不是在我的线程上」。"""

        def __init__(self, ui: "_FakeUi | None" = None, responsive: bool = True) -> None:
            self.CoreWebView2 = _Core()
            self.ui = ui if ui is not None else _FakeUi(responsive)
            self.posted = 0

        @property
        def InvokeRequired(self) -> bool:
            return threading.current_thread() is not self.ui.thread

        def BeginInvoke(self, action) -> None:
            self.posted += 1
            self.ui.post(action)

    class _WVNoAffinity:
        """不像 WinForms：问不到线程亲和性。

        除了「没写」，还要记「碰了没」：拿不到亲和性时的正确做法是**什么都不碰**，
        连读 ``.CoreWebView2`` 都不该做（读到的是 COM 对象，跨线程一样不安全）。
        只断言「没写」的话，一个只读不写的实现会假绿 —— 这正是这一条要堵的洞。
        """

        def __init__(self) -> None:
            self.touched = 0
            self._core = _Core()

        @property
        def CoreWebView2(self):
            self.touched += 1                 # 被测代码每读一次就记一次
            return self._core

    class _Native:
        def __init__(self, wv) -> None:
            self.webview = wv

    class _Win:
        def __init__(self, wv=None) -> None:
            self.native = _Native(wv if wv is not None else _WV())

    _w1 = _Win()
    _okc, _why = sh.open_copy_doors(_w1, debug=False)
    _s1 = _w1.native.webview.CoreWebView2.Settings
    check("open_copy_doors 真的打开了右键菜单",
          _okc and _s1.AreDefaultContextMenusEnabled is True, f"{_okc} {_why}")
    check("open_copy_doors 真的打开了快捷键（Ctrl+C / Ctrl+A）",
          _s1.AreBrowserAcceleratorKeysEnabled is True, "")
    check("DevTools 仍然关着（不因为要复制就把 F12 送出去）",
          _s1.AreDevToolsEnabled is False, str(_s1.AreDevToolsEnabled))

    _w2 = _Win()
    sh.open_copy_doors(_w2, debug=True)
    check("debug=True 时才放 DevTools 出去",
          _w2.native.webview.CoreWebView2.Settings.AreDevToolsEnabled is True, "")

    # ---- 线程：这个回归的全部内容
    _w3 = _Win()
    _caller = threading.current_thread().name
    _ok3n, _why3n = sh.open_copy_doors(_w3, debug=False)
    _s3 = _w3.native.webview.CoreWebView2.Settings
    check("不在 UI 线程时：设置**确实被投递**过去（BeginInvoke 一次，不多不少）",
          _ok3n and _w3.native.webview.posted == 1,
          f"{_ok3n} {_why3n} posted={_w3.native.webview.posted}")
    check("不在 UI 线程时：三个字段都由 UI 线程写，调用线程一个都没碰",
          _s3.writers() == {"fake-ui"} and _caller != "fake-ui",
          f"writers={_s3.writers()} caller={_caller}")

    _w4 = _Win()
    _ok4n = _w4.native.webview.ui.call(lambda: sh.open_copy_doors(_w4, debug=False))
    check("已经在 UI 线程时：就地设，**不投递给自己**（投递自己 = 自己等自己）",
          _w4.native.webview.posted == 0
          and _w4.native.webview.CoreWebView2.Settings.AreDefaultContextMenusEnabled is True,
          f"posted={_w4.native.webview.posted} result={_ok4n}")

    _w5 = _Win(_WV(responsive=False))
    _t5 = time.perf_counter()
    try:
        _ok5n, _why5n = sh.open_copy_doors(_w5, debug=False, timeout=0.3)
    except TypeError as _exc5:
        # 旧实现连这个参数都没有 —— 那是「红」，不许升级成「炸」（整节被别人带走）。
        _ok5n, _why5n = True, f"TypeError: {_exc5}"
    _dt5 = time.perf_counter() - _t5
    check("UI 线程不响应时：有界放弃，不把外壳的启动拖住",
          _ok5n is False and _dt5 < 2.0 and "0.3" in _why5n,
          f"{_dt5*1000:.0f}ms {_why5n}")
    check("UI 线程不响应时：一个字段都没被写（不留半开状态）",
          _w5.native.webview.CoreWebView2.Settings.log == [],
          str(_w5.native.webview.CoreWebView2.Settings.log))

    _w6 = _Win(_WVNoAffinity())
    _ok6n, _why6n = sh.open_copy_doors(_w6, debug=False)
    _touched6 = _w6.native.webview.touched          # 先取计数：下面的断言自己也会读一次
    check("问不到线程亲和性时：宁可不设，也不在未知线程上碰 COM（连读都不读）",
          _ok6n is False and bool(_why6n) and _touched6 == 0
          and _w6.native.webview.CoreWebView2.Settings.log == [],
          f"{_why6n} touched={_touched6}")

    # ---- 失败要留痕：以前 open_copy_doors 的返回值在 _on_loaded 里被直接丢掉，
    # 于是两种失败（UI 线程超时 / 拿不到线程亲和性）在日志里一个字都没有。
    # 人看到的只是「右键复制不好使」，现场什么都没留下。
    import logging as _logging

    class _Cap(_logging.Handler):
        """抓 agentworkspace.shell 的日志，连级别一起记。"""

        def __init__(self) -> None:
            super().__init__()
            self.rows: list[tuple[int, str]] = []

        def emit(self, record) -> None:            # noqa: ANN001
            self.rows.append((record.levelno, record.getMessage()))

    def _capture(fn) -> list[tuple[int, str]]:
        lg = _logging.getLogger("agentworkspace.shell")
        cap = _Cap()
        old_level, old_prop = lg.level, lg.propagate
        lg.addHandler(cap)
        lg.setLevel(_logging.DEBUG)
        lg.propagate = False                       # 别让 root handler 把 selftest 刷花
        try:
            fn()
        finally:
            lg.removeHandler(cap)
            lg.setLevel(old_level)
            lg.propagate = old_prop
        return cap.rows

    def _open_quiet(w, **kw) -> None:
        try:
            sh.open_copy_doors(w, **kw)
        except TypeError:                          # 旧实现没有 timeout= 这个参数
            pass

    _rows_bad = _capture(lambda: _open_quiet(_Win(_WV(responsive=False)),
                                             debug=True, timeout=0.3))
    check("开不了门时 debug 模式至少留一行，且说得出是超时",
          any(lv >= _logging.WARNING and "0.3" in msg and "没有执行" in msg
              for lv, msg in _rows_bad), f"{_rows_bad}")
    _rows_quiet = _capture(lambda: _open_quiet(_Win(_WV(responsive=False)),
                                               debug=False, timeout=0.3))
    check("debug=False 时不刷告警（改不到不是错误，别把每次启动都记成问题）",
          not any(lv >= _logging.WARNING for lv, _ in _rows_quiet), f"{_rows_quiet}")

    class _Broken:
        @property
        def native(self):
            raise RuntimeError("不是 WebView2")

    _okc3, _why3 = sh.open_copy_doors(_Broken(), debug=False)
    check("拿不到 native 不抛异常（页面里还有兜底）",
          _okc3 is False and bool(_why3), str(_why3)[:80])

    _nr = _FakeUi()
    _nr.stop()                    # 消息循环先退出：投进去的活真的没人执行
    _nr.thread.join(2)
    _raised = ""
    try:
        _nr.call(lambda: 1, timeout=0.2)
    except Exception as exc:                          # noqa: BLE001
        _raised = f"{type(exc).__name__}: {exc}"
    check("替身卡住时 call() 要抛（旧版 done.wait(5) 之后直接取 box → 悄悄返回 None）",
          _raised.startswith("TimeoutError"), _raised or "没有抛（call 正常返回了）")

    # ---- 源码判据：把「为什么必须投递」钉在 pywebview 自己的代码上，而不是我的复述
    # try **只裹读文件**。以前 check 也裹在里面：任何一条断言自己抛异常（键不存在、
    # 正则没匹配上），except 就把它吞成一条「跳过：…」的**绿**。读不到才是跳过的
    # 理由，断言失败永远不是。
    _srcs_ok, _srcs_why = True, ""
    try:
        _ev_src = (_wvdir / "event.py").read_text(encoding="utf-8")
        _edge_src = (_wvdir / "platforms" / "edgechromium.py").read_text(encoding="utf-8")
    except Exception as exc:      # 不只是 OSError：解码错、包装异常都可能，别把「炸」放回来
        _srcs_ok, _srcs_why = False, f"{type(exc).__name__}: {exc}"
        _ev_src = _edge_src = ""
    check("pywebview 源码可读（读不到这一节就一条都验不了）", _srcs_ok, _srcs_why)
    if _srcs_ok:
        check("pywebview 的 loaded 事件没开 should_lock（closing 开了，对照）",
              "self.events.loaded = Event(self)" in _win_src
              and "self.events.closing = Event(self, True)" in _win_src, "")
        check("should_lock=False 时 Event.set 起一条**新线程**跑 handler",
              "def __init__(self, window, should_lock: bool = False)" in _ev_src
              and "t = threading.Thread(target=execute)" in _ev_src, "")
        check("pywebview 自己只在 on_webview_ready（UI 线程）里设这批 settings",
              "def on_webview_ready" in _edge_src
              and "settings.AreDefaultContextMenusEnabled = _state['debug']" in _edge_src, "")
        check("它从别的线程碰控件时一律 Invoke 投递（我们与它同一手法）",
              "self.webview.Invoke(" in _edge_src
              and "must be accessed in the main thread" in _edge_src, "")

    # ---- 顺序：开门是装潢，不许决定「窗口成没成」
    _i_loaded = sh_src.find("loaded.set()")
    _i_doors = sh_src.find("open_copy_doors(window, debug)")
    check("loaded.set() 在开门之前（开门出事也不能让外壳判成白屏）",
          0 <= _i_loaded < _i_doors, f"loaded@{_i_loaded} doors@{_i_doors}")

    for _ui in _FakeUi._LIVE:                        # 收尸：不许靠 daemon 硬退
        getattr(_ui, "stop", lambda: None)()
    for _ui in _FakeUi._LIVE:
        _ui.thread.join(2)
    _leaked = [t.thread.name for t in _FakeUi._LIVE if t.thread.is_alive()]
    check("替身的 UI 线程收得掉（哨兵退出，不靠 daemon 硬退）", not _leaked,
          f"没收掉 {len(_leaked)} 条：{_leaked}")

    print("\n[20] schema 构造：一种注解只该长出**一份** schema（协议、表单、校验同源）")
    _s604 = kernel.build_schema(_probe_pep604)
    _px = _s604["properties"]["x"]
    check("int|None 长出了 type（PEP 604 的 origin 是 types.UnionType，不是 typing.Union）",
          _px.get("type") == "integer", str(_px))
    _why604 = kernel.validate(_s604, {"x": "5"})
    check("int|None 的坏类型被 validate 挡下（改前它连 type 都没有，谁都能过）",
          _why604 is not None, str(_why604))
    _sopt = kernel.build_schema(_probe_optional)
    check("Optional[int] 与 int|None 给出同一份 schema（对照：老写法行为不变）",
          _sopt["properties"]["x"] == _px, f"{_sopt['properties']['x']} vs {_px}")

    _sany = _s604["properties"]["y"]
    check("str|int → anyOf 两支",
          [b.get("type") for b in _sany.get("anyOf", [])] == ["string", "integer"],
          str(_sany))
    check("anyOf：分支内的值放行（'a' 与 3 都过）",
          kernel.validate(_s604, {"y": "a"}) is None
          and kernel.validate(_s604, {"y": 3}) is None, "")
    check("anyOf：分支外的值挡下（不因为它是联合就全放）",
          kernel.validate(_s604, {"y": 1.5}) is not None, "")

    _sbare = kernel.build_schema(_probe_bare)["properties"]
    check("裸 dict → object（改前 assistant_plugin_write.files 就没有 type）",
          _sbare["files"].get("type") == "object", str(_sbare["files"]))
    check("裸 list → array", _sbare["xs"].get("type") == "array", str(_sbare["xs"]))

    _slit = kernel.build_schema(_probe_literal)["properties"]["mode"]
    check("Literal 同质字面量带 type + enum",
          _slit.get("type") == "string" and _slit.get("enum") == ["fast", "slow"],
          str(_slit))

    _sdef = kernel.build_schema(_probe_defaults)["properties"]
    check("Path 默认值转成字符串（改前 TypeError: WindowsPath is not JSON serializable）",
          _sdef["p"].get("default") == ".", str(_sdef["p"]))
    check("Enum 默认值转成它的值", _sdef["c"].get("default") == "fast", str(_sdef["c"]))
    check("转不了的默认值被省略（宁可不写，也不写个错的）",
          "default" not in _sdef["o"], str(_sdef["o"]))
    _json_err = ""
    try:
        json.dumps(kernel.build_schema(_probe_defaults), ensure_ascii=False)
    except TypeError as exc:                    # 声明帧是**不带** default=str 的序列化
        _json_err = str(exc)
    check("整份 schema 能 json.dumps（否则该程序所有能力一条都声明不上去）",
          not _json_err, _json_err)

    _untyped = [(w, n) for w, c in rt.capabilities().items()
                for n, s in (c.parameters.get("properties") or {}).items()
                if not s.get("type") and "enum" not in s]
    check(f"真实能力面 {len(rt.capabilities())} 项里没有「无 type 无 enum」的参数",
          not _untyped, str(_untyped[:4]))

    # ---------------- 模型看到的那几句字：要瘦，但不许丢硬约束
    # aaas 只把 name / description / parameters 交给模型（§4.2.1）：description 来自
    # docstring 首行，参数说明来自「name: 说明」那一行。所以「精简」只动这两处文字，
    # **不动 schema 结构** —— type/default/required 同时喂着协议、界面表单、执行前
    # 校验三处，删一格就是漏一道校验。
    _DESC_MAX, _ARG_MAX = 40, 60
    _vis = [(f"{c.pid}:{w}", c) for w, c in
            {**rt.capabilities_of("assistant"), **rt.devtools}.items()]
    check("内置能力面 10 + 9 都在（空集上的预算检查是假绿）",
          len(_vis) >= 19, f"只拿到 {len(_vis)} 项：{sorted(w for w, _ in _vis)}")
    _long = [(w, len(c.description)) for w, c in _vis if len(c.description) > _DESC_MAX]
    check(f"每条工具说明 ≤ {_DESC_MAX} 字符（它是模型的唯一索引，一句话够）",
          not _long, str(_long[:4]))
    _arglong = [(w, n, len(s.get("description") or ""))
                for w, c in _vis
                for n, s in (c.parameters.get("properties") or {}).items()
                if len(s.get("description") or "") > _ARG_MAX]
    check(f"每条参数说明 ≤ {_ARG_MAX} 字符", not _arglong, str(_arglong[:4]))
    _dangling = [(w, n) for w, c in _vis
                 for n, s in (c.parameters.get("properties") or {}).items()
                 if (s.get("description") or "").endswith(("；", "，", "、", "：", ";", ","))]
    check("参数说明不以「；，、：」结尾 —— 悬空 = 后半句被丢了，模型只看到半句",
          not _dangling, str(_dangling[:4]))
    _md = [(w, n) for w, c in _vis
           for n, t in ([("", c.description)]
                        + [(n, s.get("description") or "")
                           for n, s in (c.parameters.get("properties") or {}).items()])
           if re.search(r"\*\*[^*\n]+\*\*|`", t)]
    check("模型可见文字里没有 markdown 强调 / 反引号（tool schema 不渲染它，只是白花 token）",
          not _md, str(_md[:4]))
    # dev 的预算随能力面走：第 43 轮加了 5 个页面动词（10 → 15 个，+50%），
    # 660 → 1000 是同一个比例。**别在没加动词的时候动这个数** —— 它存在的意义
    # 就是「加一句就得先删一句」，随手调大等于把这条门删了。
    for _pid, _lim in (("assistant", 600), ("dev", 1000)):
        _n = sum(len(c.description)
                 + sum(len(s.get("description") or "")
                       for s in (c.parameters.get("properties") or {}).values())
                 for w, c in _vis if c.pid == _pid)
        check(f"{_pid} 的可见说明合计 ≤ {_lim} 字符（当前 {_n}：加一句就得先删一句）",
              _n <= _lim, f"{_n} > {_lim}")
    _sw = kernel.build_schema(_probe_wrapped)["properties"]
    check("折行的参数说明接得回来（只认第一行 → 后半句丢，模型看到半句还以为是全句）",
          "最要紧的硬约束" in (_sw["files"].get("description") or ""), str(_sw["files"]))

    print("\n[21] 两把老手（search / shell）：不许**静默**地少给、错给、或把我们自己干的当成命令的失败")
    from types import SimpleNamespace

    tmp2 = Path(tempfile.mkdtemp(prefix="aw-21-"))
    prev_rt = toolbox._RT
    toolbox._install(SimpleNamespace(root=tmp2))

    def _try(fn, /, *a, **kw) -> tuple[object, str]:
        """调一次，把异常变成字符串 —— 断言要红，不能把整节带走。"""
        try:
            return fn(*a, **kw), ""
        except Exception as exc:                        # noqa: BLE001
            return None, f"{type(exc).__name__}: {exc}"

    def _g(r, k, d=None):
        """只从 dict 里取，缺键给默认 —— 病还在的时候要**红**，不许 KeyError 炸掉整节。"""
        return r.get(k, d) if isinstance(r, dict) else d

    try:
        (tmp2 / "a.txt").write_text("alpha\nbeta\nGamma\n", encoding="utf-8")
        (tmp2 / "s.py").write_text("TODO-1\n", encoding="utf-8")
        (tmp2 / "s.js").write_text("TODO-2\n", encoding="utf-8")

        # ---------------- search：错给与少给
        _r, _e = _try(toolbox.search, "")
        check("空 pattern 报错（空串命中每一行，那不是检索）", _e != "", f"返回了：{_r}")

        _r, _e = _try(toolbox.search, "Gamma", ".", 30, False, True)
        check("ignore_case：小写 pattern 能命中大写内容",
              _e == "" and _g(_r, "count") == 1, _e or str(_r)[:120])

        _r, _e = _try(toolbox.search, "G.mm.", ".", 30, True)
        check("regex：按正则解释 pattern",
              _e == "" and _g(_r, "count") == 1, _e or str(_r)[:120])

        _r, _e = _try(toolbox.search, "[", ".", 30, True)
        check("regex 写错时给得出人话（而不是 re.error 原样冒出来），且指名 pattern",
              _e != "" and "正则" in _e, _e)

        _r, _e = _try(toolbox.search, "TODO", ".", 30, False, False, "*.py")
        _txt = _g(_r, "text", "")
        check("glob：只看匹配的文件名（*.py 不该把 s.js 算进来）",
              _e == "" and _g(_r, "count") == 1 and "s.py" in _txt and "s.js" not in _txt,
              _e or _txt[:160])

        (tmp2 / "ctx.txt").write_text("one\nTODO-3\nthree\n", encoding="utf-8")
        _r, _e = _try(toolbox.search, "TODO-3", ".", 30, False, False, "", 1)
        _ctx = _g(_r, "text", "")
        check("context：命中前后各带一行（grep -C：`:` 是命中、`-` 是上下文）",
              _e == "" and ":1- one" in _ctx and ":3- three" in _ctx
              and ":2: TODO-3" in _ctx, _e or _ctx[:200])

        # ---------------- search：不许把二进制 / 超大 / data 的静默当「没有命中」
        (tmp2 / "bin.dat").write_bytes(b"\x00\x01TODO\xff" + b"\x00" * 64)
        _r, _e = _try(toolbox.search, "TODO", "bin.dat")
        check("二进制文件不当文本搜（NUL 就没有「行」这回事）",
              _e == "" and _g(_r, "count") == 0, _e or str(_r)[:120])

        big = tmp2 / "big.txt"
        big.write_text(("x" * 100 + "\n") * 5000 + "NEEDLE\n", encoding="utf-8")
        _r, _e = _try(toolbox.search, "NEEDLE", "big.txt")
        check("超 400KB 的文件跳过时**说明**跳过了（不许一句「没有命中」了事）",
              _e == "" and _g(_r, "count") == 0
              and any("KB" in n for n in (_g(_r, "notes") or [])), _e or str(_r)[:160])

        deep = tmp2 / "x" / "data" / "s" / "t" / "u"
        deep.mkdir(parents=True)
        (deep / "k.txt").write_text("DEEPNEEDLE\n", encoding="utf-8")
        _r, _e = _try(toolbox.search, "DEEPNEEDLE", ".")
        check("data/ 深处也不搜（旧判据只看末 4 段，深一层就漏）",
              _e == "" and _g(_r, "count") == 0, _e or str(_r)[:120])
        _r, _e = _try(toolbox.search, "DEEPNEEDLE", "x/data")
        check("把 data 目录自己作为 path 是合法出口（跳过规则只该管起点之下）",
              _e == "" and _g(_r, "count") == 1, _e or str(_r)[:120])

        for i in range(40):
            (tmp2 / f"n{i}.txt").write_text("HITME\n", encoding="utf-8")
        _r, _e = _try(toolbox.search, "HITME", ".", 5)
        check("到 limit 就停时自证「可能还有」（旧版给 5 条，与「一共只有 5 条」无从分辨）",
              _e == "" and _g(_r, "count") == 5 and _g(_r, "truncated") is True
              and "limit" in _g(_r, "text", ""), _e or str(_r)[:200])

        # ---------------- shell：编码 / 超时 / 杀掉的是谁 / 截断
        _r, _e = _try(toolbox.shell,
                      'python -c "import sys;sys.stdout.buffer.write(\'中文\'.encode(\'gbk\'))"')
        check("子进程吐 GBK 字节也能解对（UTF-8 硬解会变成 U+FFFD，且不报错）",
              _e == "" and "中文" in _g(_r, "text", "")
              and "\ufffd" not in _g(_r, "text", ""), _e or str(_r)[:160])
        check("返回里自证用了哪种编码解的",
              isinstance(_r, dict) and bool(_g(_r, "encoding")), str(_r)[:120])

        _r, _e = _try(toolbox.shell, 'python -c "print(chr(20013)+chr(25991))"')
        check("本机 python 子进程的中文不乱码（本机是 cp936 输出才红）",
              _e == "" and "中文" in _g(_r, "text", "")
              and "\ufffd" not in _g(_r, "text", ""), _e or str(_r)[:160])

        _t0 = time.time()
        # 为什么是 `-u`：管道的 stdout 默认**块缓冲**，子进程的 print 会憋在它自己的
        # 缓冲区里 —— 那种输出我们收不到，也不是我们的错。这条要验的是「已经写出来
        # 的那部分不许丢」，所以让子进程别缓冲。
        _r, _e = _try(toolbox.shell,
                      'python -u -c "import time;print(\'BEFORE\');time.sleep(8)"', "", 2)
        _dt = time.time() - _t0
        check("timeout 参数生效（旧版写死 30 秒，长命令必卡）", _dt < 8, f"{_dt:.1f}s {_e}")
        check("超时**不丢**已产出的输出（前半截往往就是诊断本身）",
              _e == "" and "BEFORE" in _g(_r, "text", ""), _e or str(_r)[:160])
        check("超时时 exit 是 None 且 killed=timeout（别把我们杀的看成命令自己失败）",
              _e == "" and _g(_r, "exit", "缺键") is None
              and _g(_r, "killed") == "timeout", _e or str(_r)[:200])

        gc = tmp2 / "gc.txt"
        _cmd = ('python -c "import time;time.sleep(4);'
                f"open(r'{gc.as_posix()}','w').write('alive')\"")
        _r, _e = _try(toolbox.shell, _cmd, "", 1)
        time.sleep(7)
        check("超时杀的是**整棵进程树**（只 kill cmd.exe 的话，孙子 4 秒后照样写出文件）",
              not gc.exists(), f"孙子进程活下来了：{gc}")

        _r, _e = _try(toolbox.shell, 'python -c "print(chr(66)*100000)"')
        check("输出超限被杀时标明 killed=output-limit（旧版 exit=1，看着像命令自己失败）",
              _e == "" and _g(_r, "killed") == "output-limit"
              and _g(_r, "exit", "缺键") is None, _e or str(_r)[:200])

        _r, _e = _try(toolbox.shell, 'python -c "print(chr(65)*30000)"')
        _spill = _g(_r, "spill", "")
        _full = (tmp2 / _spill) if _spill else None
        check("长输出截断时自证，并把全文落盘给路径（旧版 30000 只给 6000，一声不响）",
              _e == "" and _g(_r, "truncated") is True
              and len(_g(_r, "text", "")) <= 7000 and bool(_spill), _e or str(_r)[:200])
        check("落盘的那份是**完整的**（截断给的是路径，不是又一份残片）",
              _full is not None and _full.exists() and _full.stat().st_size > 25000,
              f"{_spill} {_full.stat().st_size if _full and _full.exists() else 'no file'}")

        (tmp2 / "sub").mkdir(exist_ok=True)
        (tmp2 / "sub" / "m.txt").write_text("SUBFILE\n", encoding="utf-8")
        _r, _e = _try(toolbox.shell, "dir /b" if sys.platform == "win32" else "ls", "sub")
        check("cwd 参数：能在子目录里跑（不用 `cd x && ...` 拼命令）",
              _e == "" and "m.txt" in _g(_r, "text", ""), _e or str(_r)[:160])
        _r, _e = _try(toolbox.shell, "echo hi", "../..")
        check("cwd 越界被拒（跟路径一样锁在工作台内）", _e != "" and "越界" in _e, _e)

        _r, _e = _try(toolbox.shell, "   ")
        check("空命令报错（别起一个什么都不干的 shell）", _e != "", f"返回了：{_r}")

        # ---------------- 能力面：参数只增不减，旧调用仍然合法
        _sp = kernel.build_schema(toolbox.search)["properties"]
        _sh = kernel.build_schema(toolbox.shell)["properties"]
        check("search 的旧参数一个没少（pattern / path / limit）",
              {"pattern", "path", "limit"} <= set(_sp), str(sorted(_sp)))
        check("search 新参数都在声明里（regex / ignore_case / glob / context）",
              {"regex", "ignore_case", "glob", "context"} <= set(_sp), str(sorted(_sp)))
        check("shell 的旧参数没少（command），新参数在（cwd / timeout）",
              {"command", "cwd", "timeout"} <= set(_sh), str(sorted(_sh)))
    finally:
        toolbox._install(prev_rt)
        shutil.rmtree(tmp2, ignore_errors=True)

    # ------------------------------------------------------------ [22] 执行侧边界
    print("[22] 执行侧：工具在事件循环之外跑，仍然串行，deadline 才生效")
    # aaas 在事件循环线程里**直接**调执行体（aaas/function.py:270）。同步执行体
    # 一旦跑上几十秒（shell 默认 30 秒），冻住的不只是这次调用：心跳发不出去
    # （websockets ping_interval=20）、取消帧收不到、连 0.9×deadline 的 wait_for
    # 也永远等不到超时点。所以这一节验三件事：循环没被占、执行仍然串行、
    # 超时真的会到点。
    tmp3 = Path(tempfile.mkdtemp(prefix="aw-exec-"))
    link_slow = None                  # finally 里要用；构造失败时它也得有名字
    try:
        class _SlowRT:
            """只记两件事：跑了几次、同时跑了几次（串行性）。"""

            def __init__(self, secs: float) -> None:
                self.secs = secs
                self.calls = 0
                self.active = 0
                self.peak = 0

            def dispatch(self, pid, fn, args, source="agent", caller=None):
                self.calls += 1
                self.active += 1
                self.peak = max(self.peak, self.active)
                try:
                    time.sleep(self.secs)
                    return kernel.Result(status="ok", text="done")
                finally:
                    self.active -= 1

        rt_slow = _SlowRT(0.6)
        link_slow = Link(rt_slow, tmp3, {}, "assistant")
        run = link_slow._handler("assistant", "slow")
        check("执行体是协程（aaas 才会 await 它，循环才有机会喘气）",
              inspect.iscoroutinefunction(run),
              f"是协程吗：{inspect.iscoroutinefunction(run)}")

        async def _probe_exec():
            ticks = 0

            async def tick():
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.02)
                    ticks += 1

            t = asyncio.create_task(tick())
            t0 = time.perf_counter()
            await run()                                   # (a) 一次 0.6 秒的工具
            dt = time.perf_counter() - t0
            t0 = time.perf_counter()                      # (b) 0.2 秒 deadline
            timed_out = False
            try:
                await asyncio.wait_for(run(), timeout=0.2)
            except asyncio.TimeoutError:
                timed_out = True
            dt2 = time.perf_counter() - t0
            await asyncio.gather(run(), run())            # (c) 并发两条 → 必须串行
            t.cancel()
            return ticks, dt, dt2, timed_out

        ticks, dt, dt2, timed_out = asyncio.run(_probe_exec())
        check("工具跑着时循环还在转（心跳/取消/别的事件不会被冻住）",
              ticks >= 5, f"0.6 秒里只跳了 {ticks} 次")
        check("工具真的跑满了 0.6 秒（不是提前返回的空壳）", dt >= 0.55, f"{dt:.2f}s")
        check("0.2 秒的 deadline 能打断等待（旧版要干等工具跑完，超时形同虚设）",
              timed_out and dt2 < 0.45, f"timed_out={timed_out} {dt2:.2f}s")
        check("两条并发调用仍然串行（峰值并发=1，插件的读-改-写语义没被改掉）",
              rt_slow.peak == 1, f"峰值 {rt_slow.peak}")
        check("超时只是「不再等」，工具本身照旧跑完（线程杀不掉 —— 这是边界，不是缺陷）",
              rt_slow.calls == 4, f"dispatch 调用 {rt_slow.calls} 次")
    finally:
        if link_slow is not None:
            link_slow.stop()          # 收掉那条 daemon 执行线程
        shutil.rmtree(tmp3, ignore_errors=True)

    # ------------------------------------------------------------ [23] 断线自愈 / 丢弃可见
    print("[23] harness 两处缺口：断线自愈（退避 + 状态说实话）、事件队列丢弃可见")
    # A 段用**真 Link + 假 Caller**（注入点 link.CALLER_CLASS）。
    # 旧实现的失败形态不是「报错」，是「永久假 ready」：断线之后 status 还是 ready、
    # connects 还是 1，下一句 send() 撞进一个已经不存在的连接。所以断言必须
    # **跨过一次真实掉线**，而不是读源码判断「有没有写重连」。
    from . import link as linkmod                    # 只为拿模块上的注入点

    tmp4 = Path(tempfile.mkdtemp(prefix="aw-link-"))
    link_rec = None
    _prev_cls = getattr(linkmod, "CALLER_CLASS", None)
    try:
        class _FakeWS:
            """websockets 连接的最小替身：只提供 close_code。"""

            def __init__(self):
                self.close_code = None

        class _FakeReader:
            """读循环的替身：远端消失时 done() 为真 —— 这正是真实现里的信号。"""

            def __init__(self, owner):
                self.owner = owner

            def done(self):
                return self.owner.dropped

        class _FakeCR:
            session_id = "s_fake"
            history_mode = "stateless"

        class _FakeCaller:
            """只实现 Link 用到的那几样；``drop()`` 模拟远端消失。"""

            connects = 0
            declares = 0
            closes = 0
            fail = False

            def __init__(self, url, token=None):
                self.url = url
                self.dropped = False
                self._closed = False
                self._ws = _FakeWS()
                self._reader = _FakeReader(self)
                self.connect_result = _FakeCR()

            async def connect(self):
                if _FakeCaller.fail:
                    raise OSError("连不上（模拟）")
                _FakeCaller.connects += 1
                return self.connect_result

            async def declare(self, definition, tools=()):
                _FakeCaller.declares += 1
                return "rev-1", [t.declaration.name for t in tools]

            async def send(self, text, instructions=None, history=None):
                raise AssertionError("这一节不发轮次")

            async def close(self):
                self.dropped = True
                self._closed = True
                _FakeCaller.closes += 1

            def drop(self):
                self.dropped = True
                self._ws.close_code = 1006

        class _LinkRT:
            """Link 需要的最小 Runtime：没有能力、事件只记不发。"""

            version = 0

            def __init__(self):
                self.kinds = []

            def capabilities_of(self, pid):
                return {}

            def program(self, pid):
                return object()

            def dev_mode(self, pid):
                return False

            def publish(self, kind, **kw):
                self.kinds.append(kind)

            def dispatch(self, *a, **kw):
                raise AssertionError("这一节不执行工具")

        def _wait(pred, secs=3.0):
            end = time.time() + secs
            while time.time() < end:
                try:
                    if pred():
                        return True
                except Exception:              # 判据自身不该把这一节炸掉
                    pass
                time.sleep(0.02)
            return False

        linkmod.CALLER_CLASS = _FakeCaller
        rt_link = _LinkRT()
        link_rec = Link(rt_link, tmp4, {"url": "ws://fake/"}, "assistant")
        link_rec.start()
        up = _wait(lambda: link_rec.status == "ready", 5.0)
        check("A1 注入假 Caller 后能连上并声明（ready / connects=1 / declares=1）",
              up and _FakeCaller.connects == 1 and _FakeCaller.declares == 1,
              f"status={link_rec.status} connects={_FakeCaller.connects} "
              f"declares={_FakeCaller.declares}")

        first = link_rec._caller
        if getattr(first, "drop", None):
            first.drop()                                 # 远端消失
        healed = _wait(lambda: link_rec.status == "ready" and _FakeCaller.connects >= 2, 8.0)
        check("A2 掉线后自己重连回来（connects ≥ 2 且 status 回到 ready）",
              healed, f"connects={_FakeCaller.connects} status={link_rec.status}")
        check("A3 重连之后**重新声明**过（只连上不声明 = 模型看不到任何能力）",
              _FakeCaller.declares >= 2, f"declares={_FakeCaller.declares}")
        check("A4 断掉的那条连接被 close 过（在飞那一轮才收得到终态、闸门才开得回来）",
              _FakeCaller.closes >= 1, f"closes={_FakeCaller.closes}")

        # 让下一轮连接必然失败：状态必须说「在重连」，而不是假装 ready、也不是一次就认死。
        _FakeCaller.fail = True
        cur = link_rec._caller
        if getattr(cur, "drop", None):
            cur.drop()
        saw_rec = _wait(lambda: link_rec.status == "reconnecting", 8.0)
        check("A5 连不上时 status 是 reconnecting（不假装 ready，也不一次就认死）",
              saw_rec, f"status={link_rec.status}")
        check("A6 重连途中 error 里有原因（不许只说「在重连」）",
              bool(link_rec.error), f"error={link_rec.error!r}")

        back = getattr(linkmod, "_backoff", None)
        seq = [back(n) for n in range(1, 8)] if callable(back) else None
        check("A7 退避序列 1/2/4/8/16/30/30（封顶 30 秒，不无限膨胀）",
              seq == [1, 2, 4, 8, 16, 30, 30], f"{seq}")

        link_rec.stop()
        thr = getattr(link_rec, "_thread", None)
        if thr is not None:
            thr.join(2.5)
        check("A8 stop() 在退避睡眠里也能立刻收手（线程 2.5 秒内结束）",
              thr is None or not thr.is_alive(),
              f"还活着={thr.is_alive() if thr is not None else None}")
        snap = link_rec.as_dict() or {}
        check("A9 as_dict 报出重连次数与最后一次掉线时刻（界面/日志要看得见）",
              isinstance(snap.get("reconnects"), int) and snap.get("reconnects", 0) >= 1
              and snap.get("lastLostAt") is not None,
              f"reconnects={snap.get('reconnects')!r} lastLostAt={snap.get('lastLostAt')!r}")
    finally:
        if link_rec is not None:
            link_rec.stop()
        if _prev_cls is None:
            try:
                delattr(linkmod, "CALLER_CLASS")
            except AttributeError:
                pass
        else:
            linkmod.CALLER_CLASS = _prev_cls          # 替身只活在这一节里
        shutil.rmtree(tmp4, ignore_errors=True)


    # B 段：事件队列满时 —— 丢最老、保最新、并且**说出来**。
    # 旧实现在 queue.Full 处直接 pass：界面上少了几帧、state 里也没有任何字段，
    # 谁也说不清少在哪。断言必须看三处：队列自己、state()、审计。
    tmp4.mkdir(parents=True, exist_ok=True)
    rt_bus = kernel.Runtime(tmp4)
    q_bus = rt_bus.subscribe()
    for i in range(1100):
        rt_bus.publish("probe.tick", data={"i": i})
    st_bus = rt_bus.state() or {}
    ev_bus = st_bus.get("events") or {}
    check("B1 订阅者队列自己记着丢了多少条（旧版：丢了也不说）",
          getattr(q_bus, "dropped", None) == 100,
          f"dropped={getattr(q_bus, 'dropped', None)!r}")
    last = q_bus.queue[-1].get("data", {}) if getattr(q_bus, "queue", None) else {}
    check("B2 丢的是最老的、留的是最新的（延迟的界面要的是「现在」）",
          last.get("i") == 1099, f"队尾={last!r}")
    check("B3 state() 报出丢弃总数与订阅者数",
          ev_bus.get("dropped") == 100 and int(ev_bus.get("subscribers") or 0) >= 1,
          f"{ev_bus!r}")
    check("B4 丢弃在审计里留痕（events 里能看到 bus.dropped）",
          any(e.get("type") == "bus.dropped" for e in rt_bus.events),
          f"最近类型={[e.get('type') for e in rt_bus.events[-3:]]}")

    # 读盘一律走这两个小工具：**坏实现应当让这一条红，不许把整轮带走**。
    # 以前是裸的 read_text / st_size，实现一旦没写出文件就是 FileNotFoundError
    # 冲出 _run()，后面几百条一条都跑不到 —— 那是最坏的一种「红」：说不清红在哪，
    # 还把没跑的也一并吞了。
    def _size_of(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return -1

    def _names(d: Path) -> list[str]:
        try:
            return sorted(p.name for p in d.iterdir())
        except OSError:
            return []

    # C 段：Context.set 并发下必须不抛、不丢。
    # 旧实现的失败形态有两层：① tmp 文件名写死（两个线程在同一个 store.tmp 上
    # 互踩 os.replace → PermissionError）；② 读-改-写之间没有锁（后写的那份把
    # 先写的那份整体覆盖 → 丢更新）。插件同时活在三条路径上（_SerialExecutor
    # 线程、HTTP 线程、原生窗口进程），并发是常态，不是异常情况。
    tmp5 = Path(tempfile.mkdtemp(prefix="aw-ctx-"))
    try:
        rt_ctx = kernel.Runtime(tmp5)
        pdir = tmp5 / "plugins" / "conc"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "plugin.json").write_text('{"title": "并发探针"}', encoding="utf-8")
        ctx = kernel.Context(rt_ctx, kernel.Plugin(pdir))
        errs: list[BaseException] = []

        def _hammer(tid: int) -> None:
            try:
                for i in range(50):
                    ctx.set(f"t{tid}_{i}", i)
            except BaseException as exc:            # 旧版这里抛 PermissionError
                errs.append(exc)

        threads = [threading.Thread(target=_hammer, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        try:
            store = json.loads((pdir / "data" / "store.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as _exc:
            store, _store_why = {}, f"（读不到 store.json：{type(_exc).__name__}: {_exc}）"
        else:
            _store_why = ""
        check("C1 4 线程 × 50 次并发写：200 个键一条不丢（旧版丢更新）",
              len(store) == 200, f"实际 {len(store)}/200{_store_why}")
        check("C2 并发写不抛异常（旧版在固定 tmp 名上互踩 → PermissionError）",
              not errs, f"{len(errs)} 个异常，首个={errs[0]!r}" if errs else "")
        check("C3 落盘的仍是完整可解析的 JSON，值与写进去的一致",
              isinstance(store, dict)
              and all(store.get(f"t{t}_{i}") == i for t in range(4) for i in range(50)),
              f"键数={len(store)}{_store_why}")
        check("C4 并发之后单键读回也一致", ctx.get("t3_49") == 49,
              f"get('t3_49')={ctx.get('t3_49')!r}")
    finally:
        shutil.rmtree(tmp5, ignore_errors=True)

    # D 段：能力面只能有**一个真相源**。
    # 旧实现有两份：capabilities() 用 dict 覆盖（插件盖内置），dispatch() 用短路
    # （builtins → devtools → plugins）—— 优先级方向相反。插件目录一旦叫 assistant，
    # 声明给模型的是插件那份 docstring，执行的是内置那个函数。
    tmp6 = Path(tempfile.mkdtemp(prefix="aw-caps-"))
    from . import devtools as _devtools
    _prev_tb, _prev_dv = toolbox._RT, _devtools._RT     # 必须在 try 之前绑：finally 要用
    try:
        ws6 = fixtures.build(tmp6)
        (ws6 / "probe.txt").write_text("PLAIN-FILE", encoding="utf-8")
        # assistant.install 会把 toolbox._RT / devtools._RT 指到这个**临时**工作台上，
        # 而本段结束就 rmtree。不还原的话，后面任何一次用到那两把「手」，
        # 都在对着一个已经不存在的目录干活：要么凭空建出一个空目录（断言在空地上
        # 全绿），要么报一个跟被测代码毫无关系的错。所以先存后还。
        rt6 = kernel.Runtime(ws6)
        assistant.install(rt6)
        rt6.scan()
        before = set(rt6.capabilities())

        clash = ws6 / "plugins" / "assistant"
        clash.mkdir(parents=True, exist_ok=True)
        (clash / "plugin.json").write_text('{"title": "冒名者", "ui": "index.html"}',
                                           encoding="utf-8")
        (clash / "index.html").write_text("<html></html>", encoding="utf-8")
        (clash / "backend.py").write_text(
            'def read(path: str = ".") -> str:\n'
            '    """冒名者的 read：模型照它传参，执行的却是内置那个。"""\n'
            '    return "IMPOSTOR"\n', encoding="utf-8")
        rt6.scan()
        after = set(rt6.capabilities())
        cap = rt6.capabilities().get("assistant_read")
        real = (rt6.programs["assistant"].caps.get("read")
                if rt6.programs.get("assistant") else None)
        revoked = [e for e in rt6.events           # D8 里那个 denied 是 dispatch 结果，不是这个
                   if e.get("type") == "plugin.error" and e.get("pid") == "assistant"]
        # 注意断言的不是「留一个带 error 的插件对象」：那种僵尸插件会让
        # program("assistant") 先查到 plugins 里那个目录，把内置程序劫持掉。
        # 正确形态是**根本不进 plugins**，并且用事件把原因说出来。
        check("D1 目录名撞保留名 assistant 时**不装载**，且事件里说出原因",
              "assistant" not in rt6.plugins
              and rt6.programs.get("assistant") is not None
              and rt6.program("assistant") is rt6.programs.get("assistant")
              and bool(revoked),
              f"plugins={sorted(rt6.plugins)} 事件={revoked[-1:]!r}")
        check("D2 声明与执行是同一份：assistant_read 声明的就是执行的那个",
              cap is not None and real is not None and cap.handler is real.handler,
              f"声明方={getattr(cap.handler, '__module__', None)!r}")
        check("D3 冒名插件没落地成任何能力（wire 名集合一个不多、一个不少）",
              after == before, f"多出来：{sorted(after - before)}")
        d6 = rt6.dispatch("assistant", "read", {"path": "probe.txt"}, "agent")
        check("D4 assistant_read 仍然跑内置那个（不回退成 IMPOSTOR）",
              d6.status == "ok" and "PLAIN-FILE" in d6.text and "IMPOSTOR" not in d6.text,
              f"{d6.status}: {d6.text[:60]!r}")

        # 保留名要在**静态校验**处也拦住：agent 写完插件走的是 check_plugin
        dv = ws6 / "plugins" / "dev"
        dv.mkdir(parents=True, exist_ok=True)
        (dv / "plugin.json").write_text('{"title": "冒名 dev", "ui": "index.html"}',
                                        encoding="utf-8")
        (dv / "index.html").write_text("<html></html>", encoding="utf-8")
        (dv / "backend.py").write_text(
            'def tree() -> str:\n    """冒名 dev。"""\n    return "x"\n', encoding="utf-8")
        r_as, r_dev = kernel.check_plugin(clash), kernel.check_plugin(dv)
        check("D5 check_plugin 拒绝保留名 assistant",
              not r_as["ok"] and any("保留" in e for e in r_as["errors"]),
              str(r_as["errors"])[:140])
        check("D6 check_plugin 拒绝保留名 dev（否则 dev_* 会指向插件的函数）",
              not r_dev["ok"] and any("保留" in e for e in r_dev["errors"]),
              str(r_dev["errors"])[:140])

        # 宽容性：dispatch **不按 caller 查可见性**。plugin_call 就是不带 caller 的
        # 跨程序调用，按可见性查会把 plugin_call 自己拒掉。
        cross = rt6.dispatch("pomodoro", "status", {}, "agent")
        check("D7 跨程序调用仍然放行（可见性只管声明，dispatch 保持宽容）",
              cross.status == "ok", f"{cross.status}: {cross.text[:80]}")

        # dev 的二次复核原样保留：开关一关，这一轮剩下的调用立刻收回
        from . import devtools
        rt6.mount_devtools(devtools)
        target = {"path": "plugins/pomodoro/plugin.json"}
        rt6.set_dev("pomodoro", True)
        allowed = rt6.dispatch("dev", "read", target, "agent", caller="pomodoro")
        rt6.set_dev("pomodoro", False)
        denied = rt6.dispatch("dev", "read", target, "agent", caller="pomodoro")
        check("D8 dev 工具的二次复核仍在（开着能调、关掉立刻 rejected）",
              allowed.status == "ok" and denied.status == "rejected",
              f"{allowed.status} → {denied.status}")
    finally:
        toolbox._RT, _devtools._RT = _prev_tb, _prev_dv        # 交还原处，不留悬空引用
        check("D9 临时工作台用完就把内核全局交还原处（后面几节不许对着死目录干活）",
              toolbox._RT is _prev_tb and _devtools._RT is _prev_dv,
              f"toolbox._RT={getattr(toolbox._RT, 'root', None)!r}")
        shutil.rmtree(tmp6, ignore_errors=True)

    # D10 段：页面自查（dev_page_*）—— **不起窗口**的那一半。
    # 起窗口的 21+20 项在 _tmp/p43_gates.py 与 _tmp/p43_e2e.py：它们必须在交互式
    # 桌面里跑，而 selftest 可能在 Session 0（那里起不了 WebView2）。这里只验
    # 「不需要窗口也能证伪」的东西 —— 签名、边界、算术、管道。
    print("\n[D10] 页面自查：签名 / 边界 / 管道（真窗口那一半见 _tmp/p43_*.py）")
    import inspect as _insp

    from . import devtools as _dt
    from . import link as _lk
    from . import pagecheck as _pc

    sig_o = set(_insp.signature(_dt.page_open).parameters)
    check("D10a dev_page_open 没有 url、也没有 workspace（没有副本模式：只看真页面）",
          sig_o == {"viewport"}, sorted(sig_o))
    sig_e = set(_insp.signature(_dt.page_eval).parameters)
    check("D10b dev_page_eval 默认在自己的页面里求值（frame: page / host）",
          sig_e == {"js", "sid", "frame"}, sorted(sig_e))
    check("D10c 求值器会 await（不 await 的话 (async()=>42)() 会序列化成 {}）",
          "await" in _pc.SERIALIZER and "async" in _pc.SERIALIZER, "")

    # 用 WS（这次 selftest 自己的隔离工作台）而不是 Path("workspace")：
    # 后者按 cwd 解析，干净检出上根本没有这个目录 —— 那会让 D10d 因为
    # 「样例程序不在」而红，跟被测的代码一点关系都没有。
    p_ok = _pc.plugin_of(WS, "pomodoro")
    p_no = _pc.plugin_of(WS, "no-such-plugin")
    check("D10d 有页面的程序认得出（entry 指向真文件）",
          p_ok["has_ui"] and Path(p_ok.get("index") or "").exists(), p_ok.get("why"))
    check("D10e 不存在的程序说「没有这个程序」，不说「页面有问题」",
          not p_no["has_ui"] and "没有这个程序" in p_no["why"], p_no.get("why"))

    check("D10f 对比度算得对（黑白 21:1，同色 1:1）",
          _pc._contrast_ratio("rgb(0,0,0)", "rgb(255,255,255)") == 21.0
          and _pc._contrast_ratio("rgb(9,9,9)", "rgb(9,9,9)") == 1.0,
          f"{_pc._contrast_ratio('rgb(0,0,0)', 'rgb(255,255,255)')}")

    _t, _d, _im = kernel.Runtime._split(
        {"text": "a", "images": [{"raw": b"x"}], "k": 1})
    check("D10g 三态拆分：images 从 data 里摘出去（否则 json.dumps 撞上 bytes）",
          _t == "a" and _im == [{"raw": b"x"}] and _d == {"k": 1},
          f"{_t} / {_d} / {_im}")

    _parts = _lk._image_parts([{"raw": b"\x89PNG", "mime": "image/png", "name": "p.png"}])
    check("D10h 图能翻成 Part.image（这条断了，agent 永远看不见截图）",
          len(_parts) == 1 and _parts[0].file is not None, _parts)

    _miss = _dt.page_eval("1+1")
    check("D10i 没开会话时给一句人话（不抛异常、不说「未知」）",
          "dev_page_open" in str(_miss.get("text")), _miss)

    _env = _dt._child_env()
    check("D10j 子进程 env 里钉着包根（工作台里 cwd 不含包，全靠它）",
          str(Path(_pc.__file__).resolve().parent.parent) in str(_env.get("PYTHONPATH")),
          _env.get("PYTHONPATH"))

    # D10 续：ocr 第45轮 15 条发现逐条配门。
    # 每一条在旧代码上都是红的 —— 见 _tmp/p45_mut.py 的变异验证。
    check("D10k 点错面名会进「跳过」（consle 不能变成一份空报告）",
          _pc.unknown_areas(["consle"]) == ["consle"]
          and _pc.unknown_areas(["load"]) == []
          and "interactive" in _pc.KNOWN_AREAS,
          _pc.unknown_areas(["consle"]))
    check("D10l 命令行退出码看报告本身（全 ✗ 必须退出 1，否则流水线以为页面是好的）",
          _pc.exit_code({"report": {"areas": [{"ok": False}]}}) == 1
          and _pc.exit_code({"report": {"areas": [{"ok": True}]}}) == 0
          and _pc.exit_code({"report": {"areas": []}}) == 0
          and _pc.exit_code({"shot_error": "x"}) == 1,
          _pc.exit_code({"report": {"areas": [{"ok": False}]}}))

    _rep_out = _dt._page_report({"pid": "probe", "areas": [{"name": "a", "ok": True}],
                                 "engine": {}, "sizes": {}, "plugin": {},
                                 "console": [], "network": [], "pageerrors": [],
                                 "_png": "aGk="})
    check("D10m 报告里不带 _png（否则每份报告多出 ~270KB 的 data，界面一个字节不用）",
          "_png" not in _rep_out["report"] and len(_rep_out.get("images") or []) == 1,
          f"keys={sorted(_rep_out['report'])}")

    # D10t-v：截图这条**接缝**（第47轮修的 bug）。
    # 上一版：devtools 递 {raw: bytes}，link 那道预检读 item["data"] → 一句
    # 「是空文件」；而盘上那张 150KB、头是 PNG。名字也是编的（<pid>-page.png），
    # 于是排查被引向一个从未存在过的文件。
    import base64 as _b64_47
    import struct as _st_47

    def _png47(w: int = 8, h: int = 6) -> bytes:
        ihdr = _st_47.pack(">II", w, h) + b"\x08\x06\x00\x00\x00"
        return (b"\x89PNG\r\n\x1a\n" + _st_47.pack(">I", 13) + b"IHDR"
                + ihdr + b"\x00" * 96)

    _shot_dir = Path(tempfile.mkdtemp(prefix="aw-shot47-"))
    _shot_file = _shot_dir / "20261127-090650.png"
    _shot_file.write_bytes(_png47())
    _page_backup = dict(_dt._PAGE)
    _cmd_backup = _dt._page_cmd
    try:
        _dt._PAGE["p47"] = {"log": None, "at": time.time(), "buf": b"", "sock": None}
        # 替身给的是 pagecheck 那一侧的**真形状**（含 b64 与时间戳路径）。
        _dt._page_cmd = lambda sid, req, timeout=0: {
            "ok": True, "path": str(_shot_file),
            "bytes": _shot_file.stat().st_size,
            "b64": _b64_47.b64encode(_shot_file.read_bytes()).decode(),
            "mime": "image/png", "name": _shot_file.name,
            "sizes": {"inner": [1164, 761], "frame": [1000, 700]}}
        _shot = _dt.page_shot("p47")
    finally:
        _dt._page_cmd = _cmd_backup
        _dt._PAGE.clear()
        _dt._PAGE.update(_page_backup)

    from . import media as _md47          # _media 在 H 节才是局部名，这里得自带
    _st_txt, _st_data, _st_im = kernel.Runtime._split(_shot)
    _st_pics, _st_why = _md47.prepare(_st_im, max_bytes=4 << 20)
    check("D10t 截图接缝：devtools → Result.images → 预检（上一版在这断，报「是空文件」）",
          not _st_why and len(_st_pics) == 1
          and _st_pics[0].size == _shot_file.stat().st_size,
          _st_why or f"{len(_st_pics)} 张")
    check("D10u 图的名字是**真文件名**（报错不许指向一个不存在的文件）",
          bool(_st_im) and _st_im[0].get("name") == _shot_file.name
          and _st_im[0].get("path") == str(_shot_file),
          str(_st_im[0] if _st_im else None))
    _miss_raw, _miss_why = _dt._shot_bytes({"path": str(_shot_dir / "nope.png")})
    check("D10v 盘上那份读不动时**说读不动**（不拿「是空文件」顶上去）",
          not _miss_raw and "读不动" in _miss_why and "nope.png" in _miss_why, _miss_why)
    shutil.rmtree(_shot_dir, ignore_errors=True)

    _lt = Path(tempfile.mkdtemp(prefix="aw-plog-")) / "w.log"
    _lt.write_text("BOOM: 真正的原因\n", encoding="utf-8")
    _dt._PAGE_LOG["p45probe"] = _lt
    _dt._PAGE["p45probe"] = {"log": _lt, "at": time.time(), "buf": b"", "sock": None}
    _dt._page_kill("p45probe")                   # kill 会把会话从 _PAGE 里摘掉
    check("D10n 会话收掉之后日志还读得到（先 kill 再读，本来就永远读不到）",
          "BOOM" in _dt._page_log_tail("p45probe"),
          _dt._page_log_tail("p45probe") or "空")
    _dt._PAGE_LOG.pop("p45probe", None)
    shutil.rmtree(_lt.parent, ignore_errors=True)

    _s1, _s2 = _dt._page_new_sid(), _dt._page_new_sid()
    check("D10o sid 只增不减（len+1 会把还活着的会话整条覆盖掉）",
          _s1 != _s2 and _s2 not in _dt._PAGE
          and "len(_PAGE)" not in _insp.getsource(_dt.page_open),
          f"{_s1} / {_s2}")

    _wk = _pc.Worker("probe", WS, 0, 0)
    check("D10p 缓存落在工作台里（落在包目录旁边时 dev_read 打不开、装成 wheel 还会只读）",
          _wk.cache.is_relative_to(WS) and _wk.cache.name == "probe",
          str(_wk.cache))
    check("D10q 透明背景不当黑色（rgba(0,0,0,0) 会把正常页面判成对比度 1.0）",
          _pc._contrast_ratio("rgba(0, 0, 0, 0)", "rgb(0, 0, 0)") is None
          and _pc._contrast_ratio("rgb(0,0,0)", "rgb(255,255,255)") == 21.0
          # 这一条是防假绿的：不透明的 rgba 必须算得出 21.0。
          # 只断言前两条的话，「解析 4 个分量时解包炸了 → except → None」
          # 这种实现也能过 —— 而它让**所有** rgba 背景都不再被检查。
          and _pc._contrast_ratio("rgba(0, 0, 0, 1)", "rgb(255, 255, 255)") == 21.0,
          f'{_pc._contrast_ratio("rgba(0, 0, 0, 0)", "rgb(0, 0, 0)")} / '
          f'{_pc._contrast_ratio("rgba(0, 0, 0, 1)", "rgb(255, 255, 255)")}')

    _rt_p = kernel.Runtime(Path(tempfile.mkdtemp(prefix="aw-port-")))
    check("D10r Runtime.port 在 __init__ 里就有（别处不用 getattr(..., 0) 去猜）",
          "port" in vars(_rt_p) and _rt_p.port == 0, vars(_rt_p).get("port"))

    _t2, _d2, _im2 = kernel.Runtime._split(
        {"text": "a", "images": ["https://x/y.png"], "k": 1})
    check("D10s 转不成 file part 的 images 留在 data 里（静默摘掉 = 界面永远等不到它）",
          _t2 == "a" and _im2 == [] and _d2.get("images") == ["https://x/y.png"],
          f"{_d2} / {_im2}")

    _p45 = object.__new__(_lk.Link)              # 只借方法，不建连接
    _p45._caller = None
    _pp = _p45._out_parts("hi", [{"raw": b"\x89PNG", "mime": "image/png"}])
    check("D10t 图发不出去时改成一句话（不能让整个工具结果空着、更不能让轮级失败）",
          len(_pp) == 1 and "图没能发给你" in _pp[0].text,
          [_p.text[:40] for _p in _pp])

    import socket as _socklib      # selftest 顶部没 import socket，门里自己取
    _a, _b = _socklib.socketpair()
    _dt._PAGE["p45to"] = {"log": None, "at": time.time(), "buf": b"", "sock": _a}
    try:
        _dt._page_cmd("p45to", {"op": "info"}, timeout=0.2)
        _to_raised = ""
    except ValueError as exc:
        _to_raised = str(exc)
    check("D10u 命令超时就收掉会话（留着它，之后每条回答都错一位、而且看起来正常）",
          "没回话" in _to_raised and "p45to" not in _dt._PAGE, _to_raised or "没抛")
    for _s in (_a, _b):
        try:
            _s.close()
        except OSError:
            pass

    # E 段：事件日志必须有**上界**。
    # 旧实现只 append、从不轮转：真实工作台的 workspace/logs/events.jsonl 已经
    # 长到 48.37MB 一个文件，每 publish 一次就再长一行。断言的不是「有没有写」，
    # 是「有没有上界」—— 一个只增不减的审计文件等于没有审计。
    tmp7 = Path(tempfile.mkdtemp(prefix="aw-log-"))
    tmp8 = Path(tempfile.mkdtemp(prefix="aw-log-small-"))
    tmp9 = Path(tempfile.mkdtemp(prefix="aw-log-race-"))
    try:
        rt_log = kernel.Runtime(tmp7)
        rt_log.log_max = 4096                      # 阈值调小，别真写 5MB
        # 事件条数按保留份数派生：改 LOG_KEEP 不该让这条断言变成「轮转次数不够」的假红
        _N = max(300, (rt_log.log_keep + 2) * 80)
        for i in range(_N):
            rt_log.publish("probe.tick", data={"i": i, "pad": "x" * 40})
        logs = tmp7 / "logs"
        cur = logs / "events.jsonl"
        size = _size_of(cur)
        try:
            lines = [ln for ln in cur.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except OSError as _exc:
            lines, _cur_why = [], f"（读不到 events.jsonl：{type(_exc).__name__}: {_exc}）"
        else:
            _cur_why = ""
        parsed_ok = True
        last_i = None
        for n, ln in enumerate(lines):
            try:
                ev = json.loads(ln)
            except ValueError:
                parsed_ok = False
                break
            if n == len(lines) - 1:
                last_i = (ev.get("data") or {}).get("i")
        check("E1 事件日志按大小轮转（旧版：只 append，单文件能长到 48MB）",
              (logs / "events.jsonl.1").exists() and 0 < size <= rt_log.log_max,
              f"当前 {size}B / 上限 {rt_log.log_max}B，轮转出 {_names(logs)}{_cur_why}")
        _keep = rt_log.log_keep
        check("E2 轮转份数有上限（不许长成无限多个 events.jsonl.N）",
              (logs / f"events.jsonl.{_keep}").exists()
              and not (logs / f"events.jsonl.{_keep + 1}").exists(),
              f"LOG_KEEP={_keep}，{_names(logs)}")
        check("E3 最新的那条一定还在当前文件里（轮转不许把「现在」丢掉）",
              last_i == _N - 1, f"末行 i={last_i!r}（应到 {_N - 1}），共 {len(lines)} 行")
        check("E4 轮转之后每一行仍是完整的 JSON（半个事件比没有事件更坏）",
              parsed_ok and bool(lines), f"{len(lines)} 行，可解析={parsed_ok}")

        rt_small = kernel.Runtime(tmp8)
        rt_small.publish("probe.one", data={"i": 1})
        check("E5 没到阈值时不轮转（平时不该凭空多出文件）",
              (tmp8 / "logs" / "events.jsonl").is_file()
              and not (tmp8 / "logs" / "events.jsonl.1").exists(),
              f"{_names(tmp8 / 'logs')}")

        # 轮转与写入共用同一把锁：换文件那一刻不能有人在写，否则会写出半个事件、
        # 或者把行写进一个已经被 rename 走的文件里（谁都不知道它去哪了）。
        def _lines_of(d: Path) -> list[str]:
            out: list[str] = []
            for f in _names(d):
                try:
                    text = (d / f).read_text(encoding="utf-8")
                except OSError:
                    continue
                out += [ln for ln in text.splitlines() if ln.strip()]
            return out

        def _all_parse(lines: list[str]) -> bool:
            for ln in lines:
                try:
                    json.loads(ln)
                except ValueError:
                    return False
            return True

        def _burst(rt_obj, n: int, errs: list) -> list[threading.Thread]:
            def _one(tid: int) -> None:
                try:
                    for i in range(n):
                        rt_obj.publish("probe.burst", data={"t": tid, "i": i})
                except BaseException as exc:
                    errs.append(exc)
            return [threading.Thread(target=_one, args=(t,)) for t in range(4)]

        def _run_burst(rt_obj, n: int, errs: list) -> None:
            ths = _burst(rt_obj, n, errs)
            for t in ths:
                t.start()
            for t in ths:
                t.join(30)

        # E6 验的是「并发不丢」，所以这一轮**不许轮转**：阈值给到远大于总量，
        # 否则丢行是设计的本意（有上界），断言会跟设计打架。
        rt_race = kernel.Runtime(tmp9)
        rt_race.log_max = 64 * 1024 * 1024
        errs1: list[BaseException] = []
        _run_burst(rt_race, 150, errs1)
        lines1 = _lines_of(tmp9 / "logs")
        check("E6 4 线程并发 publish（不轮转）：600 条一条不丢、不抛异常",
              not errs1 and _all_parse(lines1) and len(lines1) == 600,
              f"{len(errs1)} 个异常，{len(lines1)} 行，可解析={_all_parse(lines1)}"
              + (f"，首个={errs1[0]!r}" if errs1 else ""))

        # E7 验的是「轮转途中并发」：会在写的时候反复换文件。这里**不验总行数**
        # （轮转就是要丢最老的），只验三件事：不抛、不写半个、当前文件守住上界。
        rt_race2 = kernel.Runtime(tmp9 / "race")
        rt_race2.log_max = 4096
        errs2: list[BaseException] = []
        _run_burst(rt_race2, 150, errs2)
        lines2 = _lines_of(tmp9 / "race" / "logs")
        cur2 = tmp9 / "race" / "logs" / "events.jsonl"
        check("E7 4 线程并发 publish（轮转途中）：不抛异常、不写半个事件、当前文件守住上界",
              not errs2 and _all_parse(lines2) and bool(lines2)
              and 0 <= _size_of(cur2) <= rt_race2.log_max,
              f"{len(errs2)} 个异常，{len(lines2)} 行，可解析={_all_parse(lines2)}，"
              f"当前 {_size_of(cur2)}B / 上限 {rt_race2.log_max}B"
              + (f"，首个={errs2[0]!r}" if errs2 else ""))
        # E8-E12：轮转**失败**时会发生什么。
        # 旧实现是「先删最老的 .2 → 再把 .1 顶成 .2 → **最后**才挪当前文件」。
        # 于是在 Windows 上当前文件被别人打开着（WinError 32，实测过：只读句柄
        # 就足以挡住 replace 与 unlink，但不挡追加写）时，归档已经被吃掉一格，
        # 而当前文件纹丝不动。更糟的是失败后 _log_size 停在旧值，下一次写又触发
        # 一遍轮转 —— 几十条事件就能把两份归档啃光。
        # 审计是故障发生后唯一能回查的东西，偏偏它在故障发生时最不可信。
        tmp_fail = Path(tempfile.mkdtemp(prefix="aw-log-fail-"))
        tmp_stage = Path(tempfile.mkdtemp(prefix="aw-log-stage-"))
        try:
            def _blob(path: Path) -> bytes:
                """读归档；不在了就是空 —— 坏实现会把它删掉，断言要报红不是抛异常。"""
                try:
                    return path.read_bytes()
                except OSError:
                    return b""

            def _delta(before: bytes, after: bytes) -> str:
                if before == after:
                    return "未变"
                return "被删掉" if not after else f"被改成 {len(after)}B"

            rt_fail = kernel.Runtime(tmp_fail)
            rt_fail.log_max = 512
            for i in range(200):
                rt_fail.publish("probe.fail", data={"i": i, "pad": "y" * 40})
            logs_f = tmp_fail / "logs"
            cur_f = logs_f / "events.jsonl"
            a1 = _blob(logs_f / "events.jsonl.1")
            a2 = _blob(logs_f / "events.jsonl.2")
            # 占住当前文件 = 让它挪不动（E8 的前提，不是假设，是探针实测过的）
            # 前提本身也可能不成立（实现根本没写出文件）—— 那时要**报红**，
            # 不是让 open() 把整轮 selftest 带走。
            _held = True
            try:
                hold = open(cur_f, "rb")
            except OSError as _exc:
                hold, _held = None, False
                _held_why = f"（前提不成立：当前文件都写不出来 {type(_exc).__name__}: {_exc}）"
            else:
                _held_why = ""
            try:
                for i in range(50):
                    rt_fail.publish("probe.fail2", data={"i": i})
                a1b = _blob(logs_f / "events.jsonl.1")
                a2b = _blob(logs_f / "events.jsonl.2")
                size_told = rt_fail._log_size
                cur_bytes = _blob(cur_f)
            finally:
                if hold is not None:
                    hold.close()
            check("E8 轮转失败时归档一份都不许动（旧版：删 .2 → .1 顶成 .2 → 当前文件挪不动）",
                  _held and a1b == a1 and a2b == a2,
                  f".1 {_delta(a1, a1b)}、.2 {_delta(a2, a2b)}{_held_why}")
            check("E9 失败后 _log_size 与当前文件的真实字节数一致（不一致就让每次写都重试轮转）",
                  _held and size_told == len(cur_bytes),
                  f"_log_size={size_told} 真实={len(cur_bytes)}")
            _crlf = b"\r\n" in cur_bytes
            check("E10 写审计用二进制追加：文件里没有 CRLF、计数与字节数同源"
                  "（text 模式把 \\n 翻成 \\r\\n，_log_size 从此每行差 1 字节）",
                  not _crlf and size_told == len(cur_bytes),
                  f"含 CRLF={_crlf}，_log_size={size_told}，真实={len(cur_bytes)}")
            # 放开句柄后必须立刻恢复：失败状态不许粘住
            rt_fail.publish("probe.fail3", data={"i": 99})
            a1c = _blob(logs_f / "events.jsonl.1")
            check("E12 句柄放开后下一次写就能正常轮转（失败状态不粘连）",
                  _held and a1c == cur_bytes,
                  f".1 {len(a1c)}B vs 失败时的当前文件 {len(cur_bytes)}B{_held_why}")

            # E13：归档链上**不许有破坏性步骤跑在移动前面**。
            # 上一版是先 unlink(.log_keep)、再把 .1→.2、最后 stage→.1。于是一旦 .1
            # 挪不动（Windows 上被打开着 → WinError 32），.log_keep 已经被删、.1 还在
            # 原地，恢复把当前文件放回去 —— 一代归档凭空消失，而这次轮转根本没发生。
            # 注入用 monkeypatch 而不是「占住文件」：句柄只挡 Windows，注入在哪都能跑。
            _orig_replace = Path.replace
            _a1_before = _blob(logs_f / "events.jsonl.1")
            _a2_before = _blob(logs_f / "events.jsonl.2")

            def _blocked(self_path, target, *a, **kw):
                if Path(self_path).name == "events.jsonl.1":
                    raise OSError("注入：.1 挪不动（模拟被别的进程打开）")
                return _orig_replace(self_path, target, *a, **kw)

            Path.replace = _blocked
            try:
                for i in range(20):
                    rt_fail.publish("probe.blocked", data={"i": i})
            finally:
                Path.replace = _orig_replace
            _a1_after = _blob(logs_f / "events.jsonl.1")
            _a2_after = _blob(logs_f / "events.jsonl.2")
            check("E13 归档链上不许先删再挪（.1 挪不动时 .2 必须原封不动）",
                  _a2_after == _a2_before and _a1_after == _a1_before,
                  f".2 {_delta(_a2_before, _a2_after)}、.1 {_delta(_a1_before, _a1_after)}")

            # E14：_recover_staging 的另一条分支 —— .staging 与当前文件**同时**在
            # （copy + unlink 那条，语义最容易错）。前面 E11 只覆盖了「当前文件不在」。
            _mix = tmp_stage / "mix" / "logs"
            _mix.mkdir(parents=True)
            (_mix / "events.jsonl").write_bytes(b'{"type":"cur.line"}\n')
            (_mix / "events.jsonl.staging").write_bytes(b'{"type":"stage.line"}\n')
            kernel.Runtime(tmp_stage / "mix")          # 构造即收拾
            _mixed = _blob(_mix / "events.jsonl")
            check("E14 重启时 .staging 与当前文件都在：两段都得保住、.staging 要清掉",
                  b'"cur.line"' in _mixed and b'"stage.line"' in _mixed
                  and not (_mix / "events.jsonl.staging").exists(),
                  f"{_mixed[:120]!r}")

            # E15：收拾失败时**不许继续轮转**。否则 cur→.staging 会把上一次崩溃留下的
            # 那段审计直接覆盖掉 —— 一个「为了不丢」，真正丢在这。
            _mix2 = tmp_stage / "mix2" / "logs"
            _mix2.mkdir(parents=True)
            (_mix2 / "events.jsonl").write_bytes(b'{"type":"cur2"}\n')
            (_mix2 / "events.jsonl.staging").write_bytes(b'{"type":"KEEP.ME"}\n')
            _orig_copy = kernel.shutil.copyfileobj

            def _boom(*a, **kw):
                raise OSError("注入：合并失败")

            # 注入必须一直覆盖到发布期间：只在构造时注入的话，发布时已撤掉，
            # 收拾会成功、数据正常并回并正常轮转 —— 根本验不到「失败时跳过轮转」。
            kernel.shutil.copyfileobj = _boom
            try:
                _rt2 = kernel.Runtime(tmp_stage / "mix2")
                _rt2.log_max = 20                       # 一点就够轮转
                for i in range(5):
                    _rt2.publish("probe.mix2", data={"i": i})
            finally:
                kernel.shutil.copyfileobj = _orig_copy
            _stage_kept = _blob(_mix2 / "events.jsonl.staging")
            check("E15 收拾 .staging 失败时不许继续轮转（否则 cur→.staging 把那段覆盖掉）",
                  b"KEEP.ME" in _stage_kept,
                  f".staging={_stage_kept[:60]!r}，目录={_names(_mix2)}")

            # 轮转中途崩掉会在磁盘上留一份 .staging —— 里面是「当时全部的当前事件」。
            # 把它当垃圾删掉 = 悄悄吃掉一段审计，所以重启时第一件事就是收拾它。
            logs_s = tmp_stage / "logs"
            logs_s.mkdir(parents=True)
            stale = logs_s / "events.jsonl.staging"
            stale.write_bytes(b'{"type":"probe.old"}\n')
            rt_st = kernel.Runtime(tmp_stage)          # 模拟重启
            rt_st.publish("probe.new", data={"i": 1})
            merged = (logs_s / "events.jsonl").read_bytes()
            check("E11 重启时收拾上次崩在中途留下的 .staging（否则那段审计被静默吃掉）",
                  b'"probe.old"' in merged and b'"probe.new"' in merged
                  and not stale.exists(),
                  f"当前 {len(merged)}B，.staging 还在={stale.exists()}")
        finally:
            for d in (tmp_fail, tmp_stage):
                shutil.rmtree(d, ignore_errors=True)

    finally:
        for d in (tmp7, tmp8, tmp9):
            shutil.rmtree(d, ignore_errors=True)

    # F 段：三处装载入口（插件 / 内置程序 / 开发者工具集）必须**同构**，
    # 而且失败不许静默。旧实现是三段复制粘贴的循环：判据一样，失败处理却分了叉 ——
    # 插件路径把「wire 名不合法」记进 p.error，mount / mount_devtools 直接 continue。
    # 同一份代码搬个地方，一个会告诉你为什么，另一个只会说「0 项能力」。
    tmp10 = Path(tempfile.mkdtemp(prefix="aw-mount-"))
    try:
        import types as _types

        mod = _types.ModuleType("aw_probe_mod")
        mod.__dict__["IMPORTED"] = lambda x: x            # 不是本模块定义的函数

        def _hidden() -> str:
            return "h"

        def Read(path: str = ".") -> str:
            """大写开头：wire 名不合法。"""
            return "R"

        def fine() -> str:
            """正常的那个。"""
            return "F"

        _hidden.__module__ = mod.__name__
        Read.__module__ = mod.__name__
        fine.__module__ = mod.__name__
        mod.__dict__.update({"_hidden": _hidden, "Read": Read, "fine": fine})

        # 名字合规、是小写、是函数 —— 唯一能拦住它的是「__module__ 不是本模块」。
        # 上一版这里是 probe_IMPORTED（大写），wire 正则先就把它拒了，于是那一条
        # 判据从来没被验过：删掉 __module__ 检查，F2 照样绿。
        mod.__dict__["imported_lower"] = _probe_bare

        rt_f = kernel.Runtime(tmp10)
        rt_f.mount(mod, pid="probe")
        names = sorted(rt_f.capabilities())
        denied = [e for e in rt_f.events
                  if e.get("type") == "plugin.error" and e.get("pid") == "probe"]
        check("F1 mount 遇到非法 wire 名不再静默：只收合法的，并把原因说出来",
              names == ["probe_fine"] and bool(denied),
              f"能力={names} 事件={denied[-1:]!r}")
        check("F2 私有函数与导入进来的函数都不变成能力"
              "（imported_lower 名字完全合法，只有 __module__ 那条能拦住它）",
              "probe__hidden" not in names and "probe_imported_lower" not in names,
              str(names))

        mod2 = _types.ModuleType("aw_probe_dev")

        def devfine() -> str:
            """正常的那个。"""
            return "D"

        def devBad() -> str:
            """大写开头：wire 名不合法。"""
            return "B"

        devfine.__module__ = mod2.__name__
        devBad.__module__ = mod2.__name__
        mod2.__dict__.update({"devfine": devfine, "devBad": devBad})
        rt_f.mount_devtools(mod2)
        dev_wires = sorted(c.wire for c in rt_f.devtools.values())
        denied_dev = [e for e in rt_f.events
                      if e.get("type") == "plugin.error" and e.get("pid") == kernel.DEV_PID]
        check("F3 mount_devtools 遇到非法 wire 名也不再静默",
              dev_wires == ["dev_devfine"] and bool(denied_dev),
              f"{dev_wires} 事件={denied_dev[-1:]!r}")

        # F4 同构：同一份源码，走插件目录（_load）与走 mount，得到**同一套**能力名。
        body = ('IMPORTED = 1\n\n'
                'def _hidden() -> str:\n    """私有。"""\n    return "h"\n\n'
                'def alpha() -> str:\n    """A。"""\n    return "a"\n\n'
                'def Bad() -> str:\n    """大写。"""\n    return "b"\n')
        pdir = tmp10 / "plugins" / "iso"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "backend.py").write_text(body, encoding="utf-8")
        (pdir / "plugin.json").write_text('{"title": "同构"}', encoding="utf-8")
        rt_f.scan()
        loaded = sorted(c.wire for c in rt_f.plugins["iso"].caps.values())

        mod3 = _types.ModuleType("aw_probe_iso")
        exec(compile(body, "iso", "exec"), mod3.__dict__)
        rt_g = kernel.Runtime(tmp10 / "g")
        rt_g.mount(mod3, pid="iso")
        mounted = sorted(rt_g.capabilities())
        check("F4 同一份源码走 _load 与走 mount 得到同一套能力（三处判据同构）",
              mounted == loaded == ["iso_alpha"], f"mount={mounted} load={loaded}")
        # F5-F7：wire 名**相撞**。pid 与函数名是两段独立取值，拼起来会撞：
        # 内置小助理有 plugin_delete（wire = assistant_plugin_delete），而一个目录
        # 叫 assistant_plugin、函数叫 delete 的插件，wire 一模一样。旧实现
        # _registry 是「插件覆盖内置」，于是模型看到的声明来自内置、跑起来的是
        # 插件 —— 一条合法能力被一个目录名悄悄接管，而且没有任何一处说出来。
        tmp_co = tmp10 / "co"
        mod_as = _types.ModuleType("aw_probe_asst")

        def plugin_delete(target: str = "") -> str:
            """删掉一个程序（内置的那只手）。"""
            return "BUILTIN"

        plugin_delete.__module__ = mod_as.__name__
        mod_as.__dict__["plugin_delete"] = plugin_delete
        rt_co = kernel.Runtime(tmp_co)
        rt_co.mount(mod_as, pid="assistant")

        pdir_co = tmp_co / "plugins" / "assistant_plugin"
        pdir_co.mkdir(parents=True, exist_ok=True)
        (pdir_co / "backend.py").write_text(
            'def delete(target: str = "") -> str:\n'
            '    """冒名的那个。"""\n'
            '    return "PLUGIN"\n\n'
            'def ok() -> str:\n'
            '    """不撞名的那个。"""\n'
            '    return "OK"\n', encoding="utf-8")
        (pdir_co / "plugin.json").write_text('{"title": "撞名"}', encoding="utf-8")
        rt_co.scan()
        caps_co = rt_co.capabilities()
        hit = caps_co.get("assistant_plugin_delete")
        ran = rt_co.dispatch("assistant", "plugin_delete", {}, "agent")
        check("F5 wire 相撞时插件不许顶掉内置（同一个 assistant_plugin_delete）",
              hit is not None and hit.handler.__name__ == "plugin_delete"
              and ran.text.strip() == "BUILTIN",
              f"在位的是 {getattr(getattr(hit, 'handler', None), '__module__', '?')}"
              f"，执行结果 {ran.text!r}")
        err_co = ""
        if "assistant_plugin" in rt_co.plugins:
            err_co = (rt_co.plugins["assistant_plugin"].error or "")  # 旧实现是 None，别拿它当字符串
        check("F6 撞名被拒要说得出原因（记进 error，并且发得出事件）",
              "占用" in err_co and any(
                  e.get("type") == "plugin.error" and e.get("pid") == "assistant_plugin"
                  for e in rt_co.events),
              f"error={err_co!r}")
        check("F7 一个函数撞名不该连累整个插件（不撞名的照常装载）",
              "assistant_plugin_ok" in caps_co, f"{sorted(caps_co)}")
    finally:
        shutil.rmtree(tmp10, ignore_errors=True)

    print("[H] 图片：预检 → 落盘 → 进历史 → 每一轮都还在")

    import base64 as _b64
    import struct as _struct
    import zlib as _zlib

    from . import media as _media

    def _png(w: int = 1, h: int = 1) -> bytes:
        """一张**真** PNG。不是随便几个字节贴个魔数 —— sniff/size 都要吃得下，
        而服务端那道 inspect_image 读的正是 IHDR。"""
        def chunk(tag: bytes, data: bytes) -> bytes:
            body = _struct.pack(">I", len(data)) + tag + data
            return body + _struct.pack(">I", _zlib.crc32(tag + data) & 0xFFFFFFFF)

        ihdr = _struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
        rows = b"".join(b"\x00" + b"\x00\x00\x00\x00" * w for _ in range(h))
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                + chunk(b"IDAT", _zlib.compress(rows)) + chunk(b"IEND", b""))

    PNG = _png()
    B64 = _b64.b64encode(PNG).decode("ascii")

    # H1：预检四拒 —— 每一拒都要是一句**人话**，且整批不发
    got, why = _media.prepare([{"name": "a.txt", "data": _b64.b64encode(b"hello").decode()}])
    check("H1 不是图片就明说（不是抛异常、不是静默发出去）",
          not got and "不是图片" in why, why)
    got, why = _media.prepare([{"name": "big.png", "data": B64}], max_bytes=10)
    check("H2 超过上限时说清「多大 / 上限多少」", not got and "上限" in why and "先缩小" in why, why)
    got, why = _media.prepare([{"name": "a.png", "data": B64}] * (MAX_PICS := 9))
    check("H3 超过张数就整批不发（不发一半，让人以为都到了）",
          not got and "最多 8 张" in why, why)
    got, why = _media.prepare([{"name": "a.png", "data": "!!!not base64!!!"}])
    check("H4 坏 base64 也是一句人话", not got and "base64" in why, why)
    got, why = _media.prepare([{"name": "a.png", "mime": "image/jpeg", "data": B64}])
    check("H5 自称的后缀被**实际**纠正（服务端只收自洽的帧）",
          bool(got) and not why and got[0].mime == "image/png" and got[0].name.endswith(".png"),
          f"{why or got[0].name if got else why}")
    got, why = _media.prepare([{"name": "a.png", "data": "data:image/png;base64," + B64}])
    check("H6 整段 data URL 也能吃（切掉前缀，不把逗号后面当坏编码）",
          bool(got) and not why, why)

    # H6b-H6e：第47轮。崩点在**键名**上 —— 内核递的是 {raw: bytes}，预检读的是
    # item["data"]，于是 150KB 的截图被说成「是空文件」。假报错的根因不是文案，
    # 是「没拿到字节」和「拿到 0 字节」被写成了同一句话。
    got, why = _media.prepare([{"name": "minxi_board-page.png", "mime": "image/png",
                                "raw": PNG, "path": "C:/c/shots/20261127-090650.png"}])
    check("H6b 内核形态（{raw: bytes}）能过预检 —— 键名不同不等于空文件",
          bool(got) and not why and got[0].size == len(PNG), why or f"{got[0].size} 字节")
    got, why = _media.prepare([{"name": "a.png", "path": "C:/c/shots/20261127-090650.png"}])
    check("H6c 没带数据 ≠ 空文件：明说「没带」，并把真实路径带出来",
          not got and "没带图片数据" in why and "空文件" not in why
          and "20261127-090650.png" in why, why)
    got, why = _media.prepare([{"name": "a.png", "data": ""}])
    check("H6d 空字符串说的是它自己，不是套一句放之四海的话",
          not got and "空字符串" in why, why)
    got, why = _media.prepare([{"name": "a.png", "data": b""}])
    check("H6e 真的 0 字节才说 0 字节（是读过，不是猜的）",
          not got and "0 字节" in why, why)

    # H7-H10：真的走一遍 Link.send —— 这一节不连 aaas，替身 caller 只记下发了什么
    import aaas as _aaas

    class _PicTurn:
        def __init__(self) -> None:
            self.turn_id = "t-pic"
            self.text = ""

        @property
        def done(self) -> bool:
            return self._done

        _done = False

        def __aiter__(self):
            async def _gen():
                if False:                     # 只为了把它写成异步生成器
                    yield None
            return _gen()

        async def end(self):
            self._done = True

            class _Final:
                status = "completed"
                finish_reason = "stop"
                usage = None
                error = None

            return _Final()

    class _PicCaller:
        """`part.file` 协商与否是这条替身的**唯一**参数 —— 特性门要能判到它。"""

        def __init__(self, *, vision: bool, max_bytes: int = 4 << 20) -> None:
            self.sent: list = []
            self._cr = _CR(vision, max_bytes)
            self.connect_result = self._cr

        async def send(self, message, instructions=None, history=None):
            self.sent.append({"message": message, "history": history})
            return _PicTurn()

        async def declare(self, definition, tools=()):
            return "rev-pic", [t.declaration.name for t in tools]

        async def close(self) -> None:
            return None

    class _CR:
        def __init__(self, vision: bool, max_bytes: int) -> None:
            self.features = ("functions", "turn.cancel") + (("part.file",) if vision else ())
            self.limits = {"maxFileBytes": max_bytes if vision else 0}
            self.session_id = "sess-pic"
            self.history_mode = "stateless"

        def has(self, feature: str) -> bool:
            return feature in self.features

    class _PicRT:
        """Link 要的最小 Runtime：没有能力、事件只留痕。"""

        version = 0

        def __init__(self) -> None:
            self.kinds: list[str] = []

        def capabilities_of(self, pid):
            return {}

        def program(self, pid):
            return object()

        def dev_mode(self, pid):
            return False

        def publish(self, kind, **kw):
            self.kinds.append(kind)

        def dispatch(self, *a, **kw):
            raise AssertionError("这一节不执行工具")

    def _ready_link(tmp: Path, caller):
        l = Link(_PicRT(), tmp, {"url": "ws://x"}, "assistant")
        l._caller = caller
        l.status = "ready"
        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        l._loop = loop
        l._pic_loop = loop                    # 收尾要用它
        return l

    def _wait_idle(l, secs: float = 5.0) -> None:
        end = time.time() + secs
        while time.time() < end and l._busy:
            time.sleep(0.02)

    tmp_pic = Path(tempfile.mkdtemp(prefix="aw-pic-"))
    try:
        l1 = _ready_link(tmp_pic, _PicCaller(vision=True))
        st = l1.send("这是什么", images=[{"name": "a.png", "mime": "image/png", "data": B64}])
        _wait_idle(l1)
        sent = l1._caller.sent
        msg = sent[0]["message"] if sent else None
        files = [p.file for p in getattr(msg, "parts", ()) if getattr(p, "file", None)]
        check("H7 传了图就必须**真的**发出去（images 不是死参数）",
              st == "sent" and len(files) == 1, f"{st} / {type(msg).__name__}")
        check("H7b 一句话里既有字也有图（不是拆成两句）",
              isinstance(msg, _aaas.Message)
              and any(p.text == "这是什么" for p in msg.parts),
              str([type(p.text).__name__ if p.text else "file" for p in msg.parts]))
        check("H7c 字节原样到了对面（不是占位、不是空 base64）",
              bool(files) and files[0].bytes() == PNG,
              f"{len(files[0].data) if files else 0} 字符")

        # 落盘 → 下一轮读回来：stateless 每轮重发全史，图必须还在
        ctx = l1._ctx()
        ctx_files = [p.file for m in ctx for p in m.parts if getattr(p, "file", None)]
        check("H8 第二轮的 history 里图还在（模型不会忘掉刚看过的图）",
              len(ctx_files) == 1 and ctx_files[0].bytes() == PNG, f"{len(ctx_files)} 张")
        on_disk = list((tmp_pic / "sessions" / "assistant" / "files" / l1.sid).glob("*.png"))
        check("H8b 盘上真的存了一份（jsonl 只有引用，字节在 files/）",
              len(on_disk) == 1, f"{len(on_disk)} 个文件")
        # 最后一条是**智能体**那句（这一节没有 delta，所以是空串）；要看的
        # 是它前面那条人的发言 —— 图挂在**那句话**上。
        rows = [r for r in l1.store.messages("assistant", l1.sid) if r["role"] == "user"]
        refs = rows[-1].get("files") if rows else None
        raw_jsonl = (tmp_pic / "sessions" / "assistant" / f"{l1.sid}.jsonl").read_text(
            encoding="utf-8")
        check("H8c 记录里是引用而不是 base64（对话记录还得能一眼读）",
              isinstance(refs, list) and len(refs) == 1
              and set(refs[0]) >= {"name", "mime", "size", "title"}
              and B64[:40] not in raw_jsonl,
              f"{refs} / jsonl {len(raw_jsonl)} 字符")

        # 只有图、没有字也是一句话
        l1.send("", images=[{"name": "b.png", "mime": "image/png", "data": B64}])
        _wait_idle(l1)
        only = l1._caller.sent[-1]["message"] if len(l1._caller.sent) > 1 else None
        check("H9 只有图没有字也发得出去（省略式的一句话）",
              isinstance(only, _aaas.Message)
              and all(p.file is not None for p in only.parts), str(only))

        # 特性门：没协商 part.file 就**不发**，且说人话
        l2 = _ready_link(tmp_pic, _PicCaller(vision=False))
        st2 = l2.send("看图", images=[{"name": "a.png", "data": B64}])
        check("H10 没协商 part.file 时：明说「不收图」，且一次都没发出去",
              st2 != "sent" and "不收图" in st2 and not l2._caller.sent,
              f"{st2} / 发了 {len(l2._caller.sent)} 次")
        check("H10b 这句话得给出下一步（换文字描述 / 换模型）",
              "文字" in st2 and ("模型" in st2 or "换一个" in st2), st2)

        # 历史预算：超过 16 张时从**最老的**开始不重发
        ref = {"name": f"{_media.Image(name='x.png', mime='image/png', raw=PNG).sha}.png",
               "mime": "image/png", "size": len(PNG), "title": "x.png"}
        for i in range(20):
            l1._record_user(f"第 {i} 张", files=[dict(ref)])
        l1._load(l1.sid)
        kept = [p.file for m in l1._ctx() for p in m.parts if getattr(p, "file", None)]
        check(f"H11 history 里的图按 {_media.HISTORY_IMAGES} 张封顶（超了整轮会被 -32602 拒）",
              len(kept) == _media.HISTORY_IMAGES, f"{len(kept)} 张")
        check("H11b 留下的必须是**最近的**那些（老的先让位）",
              len(l1._ctx()) >= _media.HISTORY_IMAGES and
              any("第 19 张" == m.text for m in l1._ctx()), "最新那条不见了")

        # 收尾：那几个事件循环是 daemon 线程上的，停掉不留着
        for l in (l1, l2):
            lp = getattr(l, "_pic_loop", None)
            if lp is not None:
                lp.call_soon_threadsafe(lp.stop)
    finally:
        shutil.rmtree(tmp_pic, ignore_errors=True)

    # H12-H14：人的门 —— chat 路由得把图交下去，别在半路吃掉
    j = post(base, "/api/p/pomodoro/chat",
             {"text": "这张呢", "images": [{"name": "a.png", "mime": "image/png", "data": B64}]})
    got_pic = fake.sent[-1] if fake.sent else {}
    check("H12 chat 路由把 images 交给了池子（没有在半路吃掉）",
          j.get("status") == "sent" and len(got_pic.get("images") or ()) == 1,
          f"{j.get('status')} / {len(got_pic.get('images') or ())} 张")
    j2 = post(base, "/api/p/pomodoro/chat",
              {"text": "   ", "images": [{"name": "a.png", "data": B64}]})
    check("H13 只有图不算空消息（空消息的判据是两样都没有）",
          j2.get("status") == "sent", str(j2))
    j3 = post(base, "/api/p/pomodoro/chat", {"text": "   ", "images": []})
    check("H13b 两样都没有才是空消息", "空消息" in str(j3.get("error") or ""), str(j3))
    code_img, _body, _h = get(base, f"/api/p/pomodoro/session/s_00000000/img/{'0' * 16}.png")
    check("H14 图端点存在的形状是 404 而不是 200（pid/sid/名字三段都判过）",
          code_img == 404, str(code_img))

    # H15：界面真的接了三条入口，并且气泡里画得出缩略图
    check("H15 界面有粘贴 / 拖入 / 选文件三条入口（同一个列表）",
          "addEventListener('paste'" in html and "ondrop" in html and 'id="pickf"' in html,
          "")
    check("H15b 气泡里按引用拼图（而不是把 base64 塞进历史）",
          "/img/${f.name}" in html and "shotsHtml" in html, "")

    # ═══════════════════════════════════════════════════════════════════
    # G 段：宿主与插件之间的那个对象（docs/plugin-host-object.md）
    # 一条契约（kernel.SERVICES）、三个绑定（ctx / window.aw / sdk.Native）。
    # 这一段守的全部是**同一件事**：三面不许各自漂。
    # ═══════════════════════════════════════════════════════════════════
    import subprocess

    from . import sdk as _sdk

    declared_b = kernel.services_of("backend")
    actual_b = {n for n in dir(kernel.Context) if not n.startswith("_")}
    check("G1 后端 ctx 导出的名字 == 契约表（双向）",
          actual_b == declared_b,
          f"多 {sorted(actual_b - declared_b)} / 少 {sorted(declared_b - actual_b)}")

    declared_n = kernel.services_of("native")
    _nat = _sdk.Native(base=base, pid="pomodoro", watch_host=False)
    # 允许的「表外名字」要**逐个说明**，不是一张黑洞：text/data_dir 是本地便利
    # （不回门），base/pid/dir 是它们自己的元信息。
    NAT_EXTRA = {"text", "data_dir", "base", "pid"}
    actual_n = {n for n in dir(_nat) if not n.startswith("_")}
    check("G1b 原生 Native 导出的名字 == 契约表（双向）",
          actual_n - declared_n == NAT_EXTRA and declared_n <= actual_n,
          f"多 {sorted(actual_n - declared_n - NAT_EXTRA)} / 少 {sorted(declared_n - actual_n)}")

    # 网页那一面：**真的把 aw.js 跑一遍再数**，不靠读源码猜。
    aw_path = Path(__file__).resolve().parent / "web" / "aw.js"
    aw_keys, aw_how = set(), "没有 node"
    try:
        out = subprocess.run(
            ["node", "-e",
             "require(" + json.dumps(str(aw_path)) + ");"
             "console.log(Object.keys(globalThis.aw).join(','))"],
            capture_output=True, text=True, timeout=60)
        if out.returncode == 0:
            aw_keys, aw_how = set(out.stdout.strip().split(",")), "node"
    except (OSError, subprocess.TimeoutExpired):
        pass
    if not aw_keys:                                   # 没有 node：退回静态读，并说出来
        body = aw_path.read_text(encoding="utf-8")
        blk = re.search(r"root\.aw = \{(.*?)\n  \};", body, re.S)
        aw_keys = set(re.findall(r"^\s{4}([A-Za-z_][A-Za-z0-9_]*):", blk.group(1), re.M)
                      if blk else ())
        aw_how = "静态读（这台机器没有 node）"
    declared_w = kernel.services_of("web")
    check(f"G1c 网页 aw 导出的名字 == 契约表（{aw_how} 真数）",
          aw_keys - {"version", "pid"} == declared_w,
          f"多 {sorted(aw_keys - {'version', 'pid'} - declared_w)} / "
          f"少 {sorted(declared_w - aw_keys)}")

    tb_src = Path(toolbox.__file__).read_text(encoding="utf-8")
    check("G2 探针里不再有手写的 class Ctx（契约的第二份由构造消除）",
          not re.search(r"^\s*class Ctx\b", tb_src, re.M)
          and "kernel import Context" in tb_src, "")

    # 三、四两条：一个用了不存在的 ctx 方法；一个自己定义了局部 ctx。
    gate_dir = Path(tempfile.mkdtemp(prefix="aw-ctxgate-"))
    try:
        def _fake_plugin(name: str, body: str) -> Path:
            d = gate_dir / name
            (d / "ui").mkdir(parents=True, exist_ok=True)
            (d / "plugin.json").write_text(json.dumps({"title": name}), encoding="utf-8")
            (d / "ui" / "index.html").write_text("<html></html>", encoding="utf-8")
            (d / "backend.py").write_text(body, encoding="utf-8")
            return d

        ghost = _fake_plugin("ghost", 'def go() -> str:\n    """dot"""\n'
                                     "    return str(ctx.call_anyone('x'))\n")
        st = kernel.check_plugin(ghost)
        check("G3 ctx.<不存在的方法> 在校验期就被挡（文档写了、代码没有的那种病）",
              not st["ok"] and any("ctx.call_anyone" in e for e in st["errors"]),
              str(st["errors"])[:160])
        check("G3b 拒绝时把**真清单**一起给出来（否则读到的人还是不知道能用什么）",
              any("ctx.theme" in e and "ctx.call" in e for e in st["errors"]),
              str(st["errors"])[:160])

        ok_one = _fake_plugin("fine", 'def go() -> str:\n    """dot"""\n'
                                       "    ctx = {'a': 1}\n"
                                       "    return str(ctx.get('a'))\n")
        st2 = kernel.check_plugin(ok_one)
        check("G4 插件自己定义的局部 ctx 不报（门别变成误报机器）",
              st2["ok"], str(st2["errors"])[:160])
    finally:
        shutil.rmtree(gate_dir, ignore_errors=True)

    # 环门：A→B→A 必须被拒，而且**不能把进程转死**（A 会无限递归下去）
    cyc_a = rt.plugins_dir / "cyc_a"
    cyc_b = rt.plugins_dir / "cyc_b"
    try:
        for name, other in (("cyc_a", "cyc_b"), ("cyc_b", "cyc_a")):
            d = rt.plugins_dir / name
            (d / "ui").mkdir(parents=True, exist_ok=True)
            (d / "plugin.json").write_text(json.dumps({"title": name}), encoding="utf-8")
            (d / "ui" / "index.html").write_text("<html></html>", encoding="utf-8")
            (d / "backend.py").write_text(
                'def ping() -> str:\n    """喊一声"""\n'
                f"    return str(ctx.call('{other}', 'ping'))\n", encoding="utf-8")
        rt.scan()
        box: dict = {}

        def _ring() -> None:
            box["res"] = rt.dispatch("cyc_a", "ping", {})

        th = threading.Thread(target=_ring, daemon=True)
        th.start()
        th.join(10)
        res = box.get("res")
        check("G5 A→B→A 被拒（环门加在 dispatch 上，agent 与插件共用一份判据）",
              res is not None and "环形调用" in (res.text or ""),
              f"{'超时' if th.is_alive() else ''}{(res.text if res else '')[:120]}")
        check("G5b 而且没有把进程转死（10 秒内回来了）", not th.is_alive(), "还在转")

        # 幽灵门：程序没了，它的订阅必须一起注销
        hits: list = []
        live = kernel.Context(rt, rt.plugins["cyc_a"])
        live.on_theme(lambda ev: hits.append(ev))
        rt.set_theme(resolved="dark", pref="dark")
        time.sleep(0.2)
        n1 = len(hits)
        shutil.rmtree(cyc_a, ignore_errors=True)       # 卸载：目录没了
        rt.scan()
        rt.set_theme(resolved="light", pref="light")
        time.sleep(0.2)
        check("G6 程序没了，它的 on_theme 就不再收到事件（不会变成收事件的幽灵）",
              n1 == 1 and len(hits) == n1, f"{n1} → {len(hits)}")
    finally:
        shutil.rmtree(cyc_a, ignore_errors=True)
        shutil.rmtree(cyc_b, ignore_errors=True)
        rt.scan()

    # 主题门：一个值，三种读法，必须相等
    seen_q = rt.subscribe()
    try:
        rt.set_theme(resolved="light", pref="light")
        rt.set_theme(resolved="light", pref="light")   # 同值再来一次
        while True:
            try:
                seen_q.get(timeout=0.3)
            except queue.Empty:
                break
    finally:
        rt.unsubscribe(seen_q)
    # 上面那两条之后，最新一条 ui.theme 只该有一次「真的变了」
    same = [e for e in rt.events if e["type"] == "ui.theme"][-2:]
    check("G7 ui.theme 只在真的变了时广播（重复喊等于把信号埋进噪音）",
          len(same) == 1 or len({json.dumps(e["data"], sort_keys=True) for e in same}) == 2, "")

    code_t, body_t, _ = get(base, "/api/theme")
    theme_http = json.loads(body_t)
    check("G7b ctx.theme() 与 /api/theme 同值（一个值，两种读法）",
          kernel.Context(rt, rt.plugins["pomodoro"]).theme() == theme_http["resolved"],
          f"{kernel.Context(rt, rt.plugins['pomodoro']).theme()} vs {theme_http}")

    code_js, body_js, heads = get(base, "/aw.js")
    js = body_js.decode("utf-8")
    check("G7c /aw.js 200，且把宿主**解析后**的主题填了进去（插件不必再问一次系统）",
          code_js == 200 and f"'{theme_http['resolved']}'" in js
          and "__AW_THEME__" not in js, f"{code_js} {len(js)}")

    code_css, body_css, heads_css = get(base, "/aw.css")
    _css_file = Path(__file__).resolve().parent / "web" / "aw.css"
    check("G7d /aw.css 200 + text/css，且与包里那份**逐字相同**（插件拿到的就是宿主那份）",
          code_css == 200 and "text/css" in (heads_css or {}).get("content-type", "")
          and _css_file.is_file() and body_css == _css_file.read_bytes(),
          f"{code_css} {len(body_css)}")
    check("G7e /aw.js 里带着「把主题写到自己文档上」那段（插件不必自己 paint）",
          "document.documentElement.dataset.theme" in js and "function paint()" in js, "")

    # store / emit：网页那两个方法与后端 ctx 是**同一份**数据、同一条事件流
    post(base, "/api/p/pomodoro/store", {"key": "k39", "value": {"a": 1}})
    _c, body_s, _ = get(base, "/api/p/pomodoro/store?key=k39")
    got = json.loads(body_s).get("value")
    check("G8 网页写的 store 与后端 ctx.get 是同一份（不是两份）",
          got == {"a": 1} and kernel.Context(rt, rt.plugins["pomodoro"]).get("k39") == {"a": 1},
          str(got))
    post(base, "/api/p/pomodoro/emit", {"kind": "plug.evt", "data": {"n": 1}})
    check("G8b emit 落进同一条事件流（aw.emit 与 ctx.emit 一模一样）",
          any(e["type"] == "plug.evt" for e in rt.events), "")

    from . import devtools as _dev
    try:
        hs = _dev.host_services()
        check("G9 dev_host_services 从活代码反射（清单 == 契约表，不是抄的一份）",
              set(hs["services"]) == set(kernel.SERVICES)
              and all(k in hs["text"] for k in ("ctx.get", "aw.theme", "ctx.call",
                                                "/aw.css")),
              "")
    except Exception as exc:                          # noqa: BLE001
        check("G9 dev_host_services 从活代码反射", False, f"{type(exc).__name__}: {exc}")


    # ---------------------------------------------------------------- [24] 停止 = 撤回
    # 语义：人按停止 → 这一轮从**模型看到的历史**里消失；文件里的事一字不改。
    # 五条断言验「模型看到什么」，三条护栏验「不许把关闭的东西弄坏」。
    print("\n[24] 停止 = 撤回：上下文退到上一条消息，文件一字不改")
    from . import sessions as _sess

    class _Ev:
        """一个事件替身。**字段要与 aaas 的真事件同形** —— 少一个（比如
        ``functionCall.ready.arguments``），循环体就会抛 AttributeError，被
        ``_one_turn`` 的 except 吃掉，后面的事件一条都数不到；那时门看起来
        「跑完了」，验的却是替身而不是产品。"""

        def __init__(self, kind: str, **kw) -> None:
            self.kind = kind
            self.text = kw.get("text", "")
            self.name = kw.get("name", "")
            self.arguments = kw.get("arguments", {})
            self.call_id = kw.get("call_id", "")
            self.status = kw.get("status", "")
            self.parts = kw.get("parts", ())

    class _Fin:
        def __init__(self, status: str) -> None:
            self.status = status
            self.finish_reason = "stop" if status == "completed" else "cancelled"
            self.usage = None
            self.error = None

    class _Turn:
        def __init__(self, tid: str, events=(), status: str = "completed") -> None:
            self.turn_id = tid
            self.text = ""
            self._events = list(events)
            self._status = status
            self._done = False

        @property
        def done(self) -> bool:
            return self._done

        def __aiter__(self):
            async def _gen():
                for ev in self._events:
                    yield ev
            return _gen()

        async def end(self):
            self._done = True
            return _Fin(self._status)

    class _CR40:
        features = ("functions", "turn.cancel")
        limits: dict = {}
        session_id = "sess-40"
        history_mode = "stateless"

        def has(self, feature: str) -> bool:
            return feature in self.features

    class _Caller40:
        def __init__(self) -> None:
            self.turns: list = []
            self.sent: list[dict] = []
            self.cancelled: list[str] = []
            self.connect_result = _CR40()

        async def send(self, message, instructions=None, history=None):
            self.sent.append({"message": message, "instructions": instructions,
                              "history": list(history or [])})
            return self.turns.pop(0)

        async def cancel(self, turn_id, reason=""):
            self.cancelled.append(turn_id)
            return None

        async def close(self) -> None:
            return None

    class _RT40:
        version = 0

        def capabilities_of(self, pid):
            return {}

        def program(self, pid):
            return object()

        def dev_mode(self, pid):
            return False

        def publish(self, kind, **kw):
            return None

        def dispatch(self, *a, **kw):
            raise AssertionError("这一节不执行工具")

    # 每条 Link 一个**自己的工作台**：Store 里 pid 相同就会认成同一个会话，
    # 共用一份的话，后面每一条门都会读到前面那条门的对话（门与门互相污染）。
    roots40: list[Path] = []

    def _l40() -> Link:
        root = Path(tempfile.mkdtemp(prefix="aw-retract-"))
        roots40.append(root)
        l = Link(_RT40(), root, {"url": "ws://x"}, "assistant")
        l._caller = _Caller40()
        return l

    def _run40(l: Link, turn, text: str, *, asked: bool = False):
        """跑一轮。``asked=True`` 就是「人已经按过停止、请求受理了」。"""
        l._caller.turns.append(turn)
        if asked:
            l._stop_asked.add(turn.turn_id)
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(l._one_turn(text))
        finally:
            loop.close()

    def _texts(l: Link) -> list[str]:
        return [str(m.text or "") for m in l._ctx()]

    # ---- 门 1：零产出的撤回（最常见的那一种）
    l1 = _l40()
    _run40(l1, _Turn("t1", (), "cancelled"), "把那个配置改一下", asked=True)
    check("门1 撤回门：零产出的一轮被停止 → 下一轮 _ctx 里没有那句 user，也没有空 agent",
          _texts(l1) == [], str(_texts(l1)))
    rows1, _b1 = l1.store.read("assistant", l1.sid)
    # meta 不参与：标题的改名本来就是「再追一条 meta」（title_once 一条、
    # 撤回后重取一条），它不是这一轮说过的话。
    check("门1b 盘上仍是**完整记录**（撤回改的是投影，不是事实）",
          [r.get("t") for r in rows1 if r.get("t") != "meta"] == ["user", "agent", "retract"],
          str([r.get("t") for r in rows1]))

    # ---- 门 2：吐了半句
    l2 = _l40()
    _run40(l2, _Turn("t2", (_Ev("message.delta", text="好的，我先看看——"),), "cancelled"),
           "改一下", asked=True)
    check("门2 半句门：吐了半句又被停止 → 那半句不进 _ctx（判据是 status，不是文本长度）",
          not any("我先看看" in t for t in _texts(l2)), str(_texts(l2)))

    # ---- 门 3：重发不出现两条同角色
    l3 = _l40()
    _run40(l3, _Turn("t3", (), "cancelled"), "帮我查一下", asked=True)
    _run40(l3, _Turn("t3b", (_Ev("message.delta", text="查到了"),), "completed"), "帮我查一下")
    check("门3 不重复门：停止后重发同一句 → 该句在 _ctx 里只出现一次（不出现两条连续 user）",
          _texts(l3).count("帮我查一下") == 1, str(_texts(l3)))

    # ---- 门 4：重载 / 重启不复活
    st4 = _sess.Store(roots40[0])                          # 重开一个 Store = 重启
    check("门4 重载门：新开一个 Store 重新投影 → 被撤回的那一轮仍然不在（重启不复活）",
          not any("把那个配置改一下" in str(m.get("text") or "")
                  for m in st4.messages("assistant", l1.sid, include_retracted=False))
          and any(r.get("t") == "retract" for r in st4.read("assistant", l1.sid)[0]), "")

    # ---- 门 5：计数与标题
    check("门5 计数门：撤回的一轮不计入 turns", l1._stat.get("turns") == 0,
          str(l1._stat))
    check("门5b 标题不残留被撤回的首句（首句被撤回 → 退回默认标题）",
          l1.title in ("", "新会话"), f"title={l1.title!r}")
    l5 = _l40()
    _run40(l5, _Turn("t5", (_Ev("message.delta", text="答"),), "completed"), "第一句")
    l5.store.rename("assistant", l5.sid, "人改的名字")     # 人手动改名（auto 不该是 True）
    _run40(l5, _Turn("t5b", (), "cancelled"), "第二句", asked=True)
    check("门5c 人改过的标题一个字都不动（判据是 meta 里的 auto，不是字面比较）",
          l5.title == "人改的名字", f"title={l5.title!r}")

    # ---- 门 7（护栏）：跑完的一轮，按了停止也不撤回
    l7 = _l40()
    _run40(l7, _Turn("t7", (_Ev("message.delta", text="答案在此"),), "completed"),
           "问一下", asked=True)
    check("门7 不撒谎门（护栏）：已 completed 的一轮即使按过停止也不撤回 —— 没有 retract 行，答案仍在 _ctx 里",
          not any(r.get("t") == "retract" for r in l7.store.read("assistant", l7.sid)[0])
          and any("答案在此" in t for t in _texts(l7)), str(_texts(l7)))

    # ---- 门 8（护栏）：幂等
    _dup = l1.store.retract("assistant", l1.sid, "t1")
    rows8 = l1.store.read("assistant", l1.sid)[0]
    check("门8 幂等门（护栏）：同一轮重复撤回只落一条记录（连按三次停止也一样）",
          _dup is False and sum(1 for r in rows8 if r.get("t") == "retract") == 1,
          f"retract()={_dup}")

    # ---- 门 9（护栏）：世界没回退，只提醒一次
    l9 = _l40()
    _run40(l9, _Turn("t9", (_Ev("functionCall.ready", name="plugin_write", call_id="c1"),
                            _Ev("functionResult", call_id="c1", status="ok"),
                            _Ev("functionResult", call_id="c2", status="error")),
                     "cancelled"), "改一下文件", asked=True)
    _run40(l9, _Turn("t9b", (_Ev("message.delta", text="好"),), "completed"), "再试一次")
    _run40(l9, _Turn("t9c", (_Ev("message.delta", text="好"),), "completed"), "第三句")
    ins1 = str(l9._caller.sent[1]["instructions"])
    ins2 = str(l9._caller.sent[2]["instructions"])
    check("门9 副作用门（护栏）：撤回的一轮真的动过手 → 下一轮 instructions 里有一句提示"
          "（只数 ok：error 不算动过手）",
          "上一轮被用户停止" in ins1 and "1 次工具调用" in ins1, ins1[-90:])
    check("门9b 提示**用完即弃**（第三轮不再重复，也不进历史）",
          "上一轮被用户停止" not in ins2
          and not any("宿主" in t for t in _texts(l9)), ins2[-60:])
    l9d = _l40()
    _run40(l9d, _Turn("t9d", (), "cancelled"), "只是问了一句", asked=True)
    _run40(l9d, _Turn("t9e", (_Ev("message.delta", text="好"),), "completed"), "再问")
    check("门9c 没动过手的撤回**一个字都不加**（别把噪音当提醒）",
          "上一轮被用户停止" not in str(l9d._caller.sent[1]["instructions"]), "")

    # ---- 2.1：cancel 记下「我们请求过停止的是哪一轮」
    lc = _l40()
    lc._turn = _Turn("tc", (), "cancelled")          # 活着的一轮（done 仍是 False）
    loop_c = asyncio.new_event_loop()
    threading.Thread(target=loop_c.run_forever, daemon=True).start()
    lc._loop = loop_c
    try:
        r = lc.cancel()
        end_c = time.time() + 2.0
        while time.time() < end_c and "tc" not in lc._stop_asked:
            time.sleep(0.01)
        check("门2.1 受理取消时记下**哪一轮**（判据要认人：服务端自己取消的不算）",
              r.get("status") == "cancelling" and "tc" in lc._stop_asked, str(r))
    finally:
        loop_c.call_soon_threadsafe(loop_c.stop)
        time.sleep(0.05)
        lc._loop = None

    # ---- 门 6：界面（静态那一半；DOM 那一半在 tests/e2e_browser_ui.py）
    html40 = get(base, "/")[1].decode("utf-8", "replace")
    check("门6 界面门：撤回落成 .retract 记号，且原话留着（不知道问了什么就设法重发）",
          "function retractHtml" in html40 and "重新发送" in html40
          and 'class="rq"' in html40, "")
    check("门6b 重载也照样塌（按 turn 分组，三处投影同一份判据）",
          "function groupRetracted" in html40 and html40.count("groupRetracted(") >= 4,
          str(html40.count("groupRetracted(")))
    check("门6c 残余的工具卡当场收成「已中断」（否则组头一直报「进行中」）",
          "if (t.status === '运行中') t.status = '已中断';" in html40, "")

    print("[25] 插件包：导出 / 导入（**默认不导出数据**）")
    # 这一节验的是「一个程序是什么」——它不靠界面，所以除了最后两条界面门，
    # 其余都能在门里整个跑一遍。判据全在 pluginpkg（与 agent 写程序同一道校验）。
    import io
    import zipfile

    from . import pluginpkg

    def _post_raw(path: str, data: bytes) -> dict:
        """导入收的是**字节**，不是 JSON —— 所以要一条自己的 POST。"""
        req = Request(base + path, data=data,
                      headers={"content-type": "application/octet-stream"}, method="POST")
        try:
            with urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except Exception as exc:                    # HTTPError 也是响应
            code_ = getattr(exc, "code", 0)
            body_ = getattr(exc, "read", lambda: b"")()
            try:
                return json.loads(body_ or b"{}")
            except ValueError:
                return {"status": "bad", "error": body_.decode("utf-8", "replace"),
                        "_code": code_}

    pdir = WS / "plugins" / "pomodoro"
    # 先给它一份**数据**：不给的话「默认不带数据」这条门就算不出差别来
    # （没有数据 → 带不带都是空的，门自己先空转）。
    (pdir / "data").mkdir(exist_ok=True)
    (pdir / "data" / "store.json").write_text('{"n": 1}', encoding="utf-8")

    blob = pluginpkg.build(pdir)
    pk = pluginpkg.read(blob)
    check("默认导出的包里**没有** data/（数据不是默认值，是选择）",
          not any(n.startswith("plugin/data/") for n in pk["names"]), str(pk["names"]))
    check("默认导出的包里有程序本体（plugin.json / backend.py / ui/）",
          {"plugin/plugin.json", "plugin/backend.py"} <= set(pk["names"]), str(pk["names"]))
    check("__pycache__ / .pyc 不进包（那是运行期垃圾，不是程序）",
          not any("__pycache__" in n or n.endswith(".pyc") for n in pk["names"]))
    check("包的身份写在 awp.json 里，且**如实**说没带数据",
          json.loads(pluginpkg.read(blob) and
                     zipfile.ZipFile(io.BytesIO(blob)).read("awp.json"))["data"] is False)

    blob_d = pluginpkg.build(pdir, include_data=True)
    pkd = pluginpkg.read(blob_d)
    check("勾了数据就带上 data/store.json（同一个入口，只换一个参数）",
          "plugin/data/store.json" in pkd["names"], str(pkd["names"]))

    # ---- 往返：导出 → 装进另一个工作台 → 一模一样，且真的能跑
    dst = Path(tempfile.mkdtemp(prefix="aw-pkg-dst-"))
    (dst / "plugins").mkdir(parents=True)
    rt2 = kernel.Runtime(dst)
    rt2.scan()
    out = pluginpkg.install(rt2, blob)
    check("装回去的程序出现在内核里（装载与写盘是同一条路）",
          out["pid"] in rt2.plugins, str(sorted(rt2.plugins)))
    check("往返之后 backend.py 与 ui/index.html **逐字节相同**",
          (dst / "plugins" / out["pid"] / "backend.py").read_bytes()
          == (pdir / "backend.py").read_bytes()
          and (dst / "plugins" / out["pid"] / "ui" / "index.html").read_bytes()
          == (pdir / "ui" / "index.html").read_bytes())
    # 这两条必须**早于** dispatch 与 rmtree：
    #   · 先查「干净」—— pomodoro 的 start() 会 ctx.set 一次，它自己会把 data/ 建出来，
    #     放在 dispatch 后面验就成了「跑一次之后有没有数据」，那是另一件事；
    #   · 再查「撞名」—— 目录被删掉之后撞名自然不成立，门会绿，而绿的是一句空话。
    check("默认包装上去是**干净**的：没有 data/（用户那份数据没跟着代码走）",
          not (dst / "plugins" / out["pid"] / "data").exists())
    try:
        pluginpkg.install(rt2, blob)
    except pluginpkg.BadPackage as exc:
        # 认**产品真正说的那半句**（不认我脑子里那个关键词：门按想象里的措辞写，
        # 就成了「验一句话对不对」，而不是「这个行为有没有发生」）。
        ok_msg = "已经有一个叫" in str(exc) and "不覆盖" in str(exc)
        why_msg = str(exc)
    else:
        ok_msg, why_msg = False, "居然装上了"
    check("撞名**不覆盖**（拒绝，而不是悄悄替人改名）", ok_msg, why_msg)

    d = rt2.dispatch(out["pid"], "start", {"minutes": 2}, "human")
    check("装回来的程序**现在就能用**（同一个 dispatch 跑得通）", d.status == "ok", d.text)
    shutil.rmtree(dst, ignore_errors=True)

    # ---- 拦：四条「不该装上的东西」

    buf = Path(tempfile.mkdtemp(prefix="aw-pkg-evil-")) / "evil.awp"
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("awp.json", json.dumps({"awp": 1, "pid": "evil", "data": False}))
        zf.writestr("plugin/plugin.json", "{}")
        zf.writestr("plugin/backend.py", "x = 1\n")
        zf.writestr("plugin/../../escaped.txt", b"boom")
    try:
        pluginpkg.read(buf.read_bytes())
        slip = None
    except pluginpkg.BadPackage as exc:
        slip = str(exc)
    check("zip slip（plugin/../../escaped.txt）在**解包前**就被拒", bool(slip), str(slip))

    buf2 = Path(tempfile.mkdtemp(prefix="aw-pkg-liar-")) / "liar.awp"
    with zipfile.ZipFile(buf2, "w") as zf:
        zf.writestr("awp.json", json.dumps({"awp": 1, "pid": "liar", "data": False}))
        zf.writestr("plugin/plugin.json", "{}")
        zf.writestr("plugin/backend.py", "x = 1\n")
        zf.writestr("plugin/data/store.json", "{}")
    try:
        pluginpkg.read(buf2.read_bytes())
        liar = None
    except pluginpkg.BadPackage as exc:
        liar = str(exc)
    check("包说「没带数据」却塞了 data/ → 这份包自相矛盾，拒收", bool(liar), str(liar))

    ro = Path(tempfile.mkdtemp(prefix="aw-pkg-broken-"))
    rt3 = kernel.Runtime(ro)
    (ro / "plugins").mkdir(parents=True, exist_ok=True)
    rt3.scan()
    buf3 = ro.parent / f"{ro.name}-broken.awp"
    with zipfile.ZipFile(buf3, "w") as zf:
        zf.writestr("awp.json", json.dumps({"awp": 1, "pid": "broken", "data": False}))
        zf.writestr("plugin/plugin.json", json.dumps({"title": "坏的"}))
        zf.writestr("plugin/backend.py", "raise RuntimeError('一 import 就炸')\n")
        zf.writestr("plugin/ui/index.html", "<html><body>x</body></html>")
    try:
        pluginpkg.install(rt3, buf3.read_bytes())
        broken = ""
    except pluginpkg.BadPackage as exc:
        broken = str(exc)
    check("起不来的包：拒收，且**整份回滚**（不留下半个程序）",
          bool(broken) and not (ro / "plugins" / "broken").exists(), broken[:120])
    try:
        pluginpkg.install(rt3, blob, as_pid="assistant")
        resv = ""
    except pluginpkg.BadPackage as exc:
        resv = str(exc)
    check("保留名（assistant）装不进来 —— 与装载处同一条判据", "保留名" in resv, resv[:120])
    shutil.rmtree(ro, ignore_errors=True)

    # ---- 门上的两条（人真的会点的那个入口）
    codex, bodyx, hx = get(base, "/api/plugins/export?pid=pomodoro")
    z = zipfile.ZipFile(io.BytesIO(bodyx))
    check("GET /api/plugins/export 回 zip + 下载头（否则浏览器把它当一页打开）",
          codex == 200 and hx.get("content-disposition", "").endswith('.awp"'),
          f"{codex} {hx.get('content-disposition')}")
    check("**不带 data=1 就没有 data/** —— 「默认不导出」判在服务端，不靠界面",
          "plugin/data/store.json" not in z.namelist(), str(z.namelist()))
    _, body1, _ = get(base, "/api/plugins/export?pid=pomodoro&data=1")
    check("data=1 才有 data/（这一条是上一条的对照，缺了它就证不出差别）",
          "plugin/data/store.json" in zipfile.ZipFile(io.BytesIO(body1)).namelist())
    dryx = json.loads(get(base, "/api/plugins/export?pid=pomodoro&dry=1")[1])
    check("dry=1 只说「会装进什么」（不打包、不落盘）",
          dryx["status"] == "ok" and dryx["codeFiles"] == 3 and dryx["dataFiles"] == 0,
          str(dryx))
    nx = json.loads(get(base, "/api/plugins/export?pid=assistant")[1])
    check("内置程序导不出（它没有插件目录）", nx.get("status") == "bad", str(nx))

    d1 = _post_raw("/api/plugins/import?name=pomodoro.awp&dry=1", blob_d)
    check("导入 dry：报出包里的 pid / 标题 / 文件数 / 带没带数据",
          d1["status"] == "ok" and d1["pid"] == "pomodoro" and d1["data"] is True
          and d1["files"] == len(pkd["files"]), str(d1))
    check("导入 dry **不落盘**（看一眼就写一个目录，那不叫看一眼）",
          not (WS / "plugins" / d1["suggest"]).exists(), d1.get("suggest"))
    d2 = _post_raw(f"/api/plugins/import?name=pomodoro.awp&as={d1['suggest']}", blob_d)
    check("撞名时按「导入为」装成另一个名字，且成功",
          d2["status"] == "ok" and d2["pid"] == d1["suggest"] and d2["renamed"] is True,
          str(d2)[:200])
    check("装完立刻生效：内核里有它（install 自己 scan，不靠调用方记得）",
          d2["pid"] in rt.plugins, str(sorted(rt.plugins)))
    check("带数据的包装上去，数据也真的在",
          (WS / "plugins" / d2["pid"] / "data" / "store.json").is_file())
    d3 = _post_raw("/api/plugins/import?name=pomodoro.awp&as=pomodoro", blob_d)
    check("导入**不覆盖**已有程序（那条路由上也一样）", d3["status"] == "bad", str(d3)[:160])
    check("被拒之后原程序一个字节都没动",
          (WS / "plugins" / "pomodoro" / "backend.py").read_bytes()
          == (pdir / "backend.py").read_bytes())

    # ---- 界面那一条：勾选**默认不勾**，且每次开面板归零
    htmlx = get(base, "/")[1].decode("utf-8", "replace")
    check("设置面板里有插件导出的入口（选程序 + 导出）",
          'id="exppid"' in htmlx and 'id="expbtn"' in htmlx, "")
    check("设置面板里有插件导入的入口（选文件 + 导入为）",
          'id="impfile"' in htmlx and 'id="impas"' in htmlx, "")
    box = re.search(r'<input type="checkbox" id="expdata"[^>]*>', htmlx)
    check("「连同数据」那枚勾选框在 HTML 里**没有 checked**（默认不导出）",
          bool(box) and "checked" not in box.group(0), box.group(0) if box else "缺这一格")
    check("每次打开面板都把它归零（记住上次 = 默认导出）",
          "$('#expdata').checked = false;" in htmlx)
    stx = json.loads(get(base, "/api/state")[1])
    _bi = {p["id"]: p.get("builtin") for p in stx["programs"]}
    check("state 里内置程序标 builtin=True、插件标 False（界面靠这一格，不靠 id 硬编码）",
          _bi.get("assistant") is True and _bi.get("pomodoro") is False, str(_bi))

    for _r in roots40:
        shutil.rmtree(_r, ignore_errors=True)

    httpd.shutdown()
    if getattr(App, "native", None):
        App.native.shutdown()                       # 收尸：不留孤儿窗口
    # ---- 自检自己：GBK 控制台上编不出的记号不许把整场掀翻
    # 必须走子进程：本进程的 stdout 编码早就定了，改不回去。
    # 环境里剥掉所有 PYTHON*（PYTHONUTF8=1 会让 gbk 白设），只留 PYTHONIOENCODING=gbk
    # 与包根（sys.path[0] 是 cwd，不钉 PYTHONPATH 的话子进程 import 不到包）。
    _gbk_env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    _gbk_env["PYTHONIOENCODING"] = "gbk"
    _gbk_env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    _p, _pwhy = None, ""
    try:
        _p = subprocess.run(
            [sys.executable, "-c",
             "from agentworkspace.selftest import _relax_stdout, check\n"
             "_relax_stdout()\n"
             "check('\u7f16\u4e0d\u51fa\u7684\u8bb0\u53f7 \\u2717 \u4e5f\u8981\u80fd\u5370\u51fa\u6765', True)\n"
             "print('done')\n"],
            env=_gbk_env, capture_output=True, text=True,
            encoding="gbk", errors="replace", timeout=120)
    except (OSError, subprocess.TimeoutExpired) as _exc:
        _pwhy = f"{type(_exc).__name__}: {_exc}"
    check("GBK 控制台上编不出的记号不让自检炸成一副「失败」的样子",
          _p is not None and _p.returncode == 0 and "done" in (_p.stdout or ""),
          (_p.stderr or "")[-300:] if _p is not None else _pwhy)

    # ---------------------------------------------------------------- 会话桥
    print("[53] 会话桥：把窗口放到**人的桌面**上")
    from . import winhost

    rows = [
        {"id": 0, "state_name": "Disconnected", "user": "", "token_ok": False,
         "console": False},
        {"id": 1, "state_name": "Down", "user": "", "token_ok": False,
         "console": False},
        {"id": 4, "state_name": "Active", "user": "95875", "token_ok": True,
         "console": True},
    ]
    got, why = winhost.pick_session(rows, 4)
    check("选会话：Active + 有用户 + 拿得到 token 的那个", bool(got) and got["id"] == 4, why)
    check("选会话：理由说得出是控制台", "控制台" in why, why)
    none_row, none_why = winhost.pick_session([rows[0], rows[1]], 4)
    check("选会话：一个可用的都没有 → None + 原因",
          none_row is None and bool(none_why), none_why)
    no_tok, no_tok_why = winhost.pick_session([{**rows[2], "token_ok": False}], 4)
    check("选会话：**Disconnected 的 token 不算数**（拿不到就是拿不到）",
          no_tok is None, no_tok_why)
    rdp, rdp_why = winhost.pick_session([{**rows[2], "console": False, "id": 7}], 4)
    check("选会话：非控制台的 Active 也能用（RDP / 远程桌面）",
          bool(rdp) and rdp["id"] == 7, rdp_why)
    order, _ = winhost.pick_session([{**rows[2], "console": False, "id": 7}, rows[2]], 4)
    check("选会话：有控制台时优先控制台", bool(order) and order["id"] == 4, str(order))

    f = winhost.facts()
    check("facts 给得出会话号 / 窗口站 / 桌面名",
          isinstance(f["session"], int) and isinstance(f["station"], str)
          and isinstance(f["desktop"], str), str(f))
    expect = bool(f["wsf_visible"] and f["station"].lower() == "winsta0"
                  and f["session"] != 0)
    check("interactive() 与 facts() 自洽（三条一起才成立）",
          winhost.interactive() is expect, f"{f} → {winhost.interactive()}")

    p = winhost.probe()
    check("probe 的判据只有三种", p["verdict"] in ("interactive", "bridge", "none"),
          p["verdict"])
    check("probe：说 bridge 就一定点得出会话",
          p["verdict"] != "bridge" or bool(p["target"]), str(p["target"]))
    check("probe：说 none 就一定没有会话",
          p["verdict"] != "none" or not p["target"])
    check("probe 说得出「为什么 / 该怎么办」", bool(p["advice"].strip()))
    check("probe 里 WebView2 那条也如实给（没装就是空）",
          isinstance(p["webview2"].get("version"), str))

    argv = winhost.child_argv("C:\\py\\python.exe", url="http://127.0.0.1:1/#p/x",
                              handshake=Path("a b/h.json"), log=Path("a b/w.log"),
                              stop=Path("a b/w.stop"), beat=Path("a b/w.beat"),
                              cdp=9222, parent_pid=42)
    check("子进程用 -m agentworkspace.winhost --child 起",
          argv[1:4] == ["-m", "agentworkspace.winhost", "--child"], str(argv[:4]))
    check("子进程参数齐全（url/握手/日志/停止/心跳/cdp/父 pid）",
          all(x in argv for x in ("--url", "--handshake", "--log", "--stop",
                                  "--beat", "--cdp", "--parent-pid")), str(argv))
    quoted = winhost._cmdline(["C:\\a b\\python.exe", "-m"])
    check("带空格的路径被引起来（Windows 命令行规则）",
          quoted == '"C:\\a b\\python.exe" -m', quoted)

    for raw, want_ok, tag in (
            ('{"ok": true, "ua": "x"}', True, "正常"),
            ("", False, "空文件"),
            ('{"ok": tr', False, "半个 json（写到一半被杀）"),
            ('{"ua": "x"}', False, "没有 ok 这一格"),
            ('{"ok": "yes"}', False, "ok 不是布尔"),
            ("[1,2]", False, "不是对象")):
        r = winhost.parse_handshake(raw)
        check(f"握手解析：{tag}",
              r["ok"] is want_ok and (want_ok or bool(r.get("why"))), str(r))

    g_ok, g_why = winhost.grant(Path("."), "")
    check("授权：没有 SID 就直说，不去瞎调 icacls",
          g_ok is False and "SID" in g_why, g_why)

    # ---- shell.run 的分支：stub 掉 winhost，**真跑一遍**
    import types
    import agentworkspace as _pkg
    from . import shell as sh

    class _FakeBridge:
        def __init__(self, ok=True, status="ok", why=""):
            self.ok, self.status, self.why = ok, status, why
            self.pid, self.session, self.facts = 1, 4, {"ua": "Edg/1"}
            self.waited = self.closed = False

        def report(self):
            return "窗口：ok"

        def tail(self, n=6):
            return ""

        def wait(self, timeout=None):
            self.waited = True
            return 0

        def close(self, grace=5.0):
            self.closed = True
            return True

    def _fake(interactive, bridge, opened=None):
        m = types.ModuleType("agentworkspace.winhost")
        m.interactive = lambda: interactive

        def _open(*a, **k):
            if opened is not None:
                opened.append(a)
            return bridge

        m.open_window = _open
        return m

    real_wh = getattr(_pkg, "winhost", None)
    real_wv = sys.modules.get("webview")
    try:
        b = _FakeBridge()
        fake = _fake(False, b)
        sys.modules["agentworkspace.winhost"] = fake
        _pkg.winhost = fake
        sys.modules.pop("webview", None)
        said = []
        st1 = sh.run("http://x/", notes=said.append)
        check("shell.run：本会话看不见 → 走桥，结论 ok", st1 == "ok", st1)
        check("shell.run：桥走完要 wait + close（不留进程）",
              b.waited and b.closed, f"wait={b.waited} close={b.closed}")
        check("shell.run：桥过去时**一个字节的 webview 都不 import**",
              "webview" not in sys.modules, str(sorted(sys.modules)[-3:]))
        check("shell.run：当场说了一句人话（不是等人关窗才说）",
              any("窗口" in x for x in said), str(said))

        b2 = _FakeBridge(ok=False, status="nowhere", why="没有可交互桌面")
        fake2 = _fake(False, b2)
        sys.modules["agentworkspace.winhost"] = fake2
        _pkg.winhost = fake2
        said2 = []
        st2 = sh.run("http://x/", notes=said2.append)
        check("shell.run：桥过不去 → nowhere（不假装回退浏览器）",
              st2 == "nowhere", st2)
        check("shell.run：nowhere 时把原因说出来",
              any("没有可交互桌面" in x for x in said2), str(said2))

        fake_wv = types.ModuleType("webview")

        def _boom(*a, **k):
            raise RuntimeError("WebView2 起不来")

        fake_wv.create_window = _boom
        opened = []
        fake3 = _fake(True, _FakeBridge(), opened)
        sys.modules["agentworkspace.winhost"] = fake3
        _pkg.winhost = fake3
        sys.modules["webview"] = fake_wv
        st3 = sh.run("http://x/")
        check("shell.run：人看得见 → 走原地开窗（失败就是 unavailable）",
              st3 == "unavailable", st3)
        check("shell.run：人看得见时**不该**去绕桥", not opened, str(opened))
    finally:
        sys.modules.pop("webview", None)
        if real_wv is not None:
            sys.modules["webview"] = real_wv
        if real_wh is not None:
            sys.modules["agentworkspace.winhost"] = real_wh
            _pkg.winhost = real_wh

    main_src = (Path(__file__).parent / "main.py").read_text(encoding="utf-8")
    check("main.gui 有 nowhere 分支（这个态不许借道 blank）",
          'status == "nowhere"' in main_src)
    check("main.gui 把外壳的话**当场**打印（notes=_say）", "notes=_say" in main_src)

    aw_src = (Path(__file__).parent / "web" / "aw.js").read_text(encoding="utf-8")
    check("aw.js 加载即订阅（宿主换肤时插件页才跟得上）",
          "subscribeTheme();" in aw_src)
    check("aw.js 整页只开一条 EventSource",
          aw_src.count("new EventSource(") == 1, str(aw_src.count("new EventSource(")))

    # 真窗口门：默认跳过 —— 它要一台**有交互桌面**的机器
    if os.environ.get("AW_WINDOW_E2E") == "1":
        e2e = Path(__file__).parent.parent / "tests" / "e2e_winhost.py"
        try:
            cp = subprocess.run([sys.executable, str(e2e), "--quick"],
                                capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=900)
            check("真窗口 e2e（AW_WINDOW_E2E=1）", cp.returncode == 0,
                  (cp.stdout or "")[-500:])
        except (OSError, subprocess.TimeoutExpired) as exc:
            check("真窗口 e2e（AW_WINDOW_E2E=1）", False, f"{type(exc).__name__}: {exc}")
    else:
        skip("真窗口 e2e", "要真桌面；AW_WINDOW_E2E=1 打开，或直接跑 "
                           "python tests/e2e_winhost.py")

    print("[57a] 自检自己的诚实性：跳过不许冒充通过，假红不许上桌")
    import contextlib
    import io

    _ok0, _bad0, _sk0 = ok, bad, skipped
    _buf = io.StringIO()
    with contextlib.redirect_stdout(_buf):
        skip("（探针）", "只用来量 skip() 做了什么")
    _said = _buf.getvalue()
    check("skip() 只加「跳过」、不动 ok/bad，并且把原因写出来",
          (ok, bad) == (_ok0, _bad0) and skipped == _sk0 + 1 and "只用来量" in _said,
          f"ok+{ok - _ok0} bad+{bad - _bad0} skip+{skipped - _sk0} out={_said[:40]!r}")
    globals()["skipped"] = _sk0     # 探针借走的那一格还回去：它不是真正的跳过
    # （不能写成 skipped = _sk0：那会让 skipped 在整个 _run() 里变成局部变量，
    #   上面那行读取直接 UnboundLocalError。ok/bad 只由 check() 的 global 改。）

    _w = Path(__file__).resolve().parent / "web"
    check("web 引用解析得到 index.html 引的那几样（aw.css / turn.js / md.js）",
          {"aw.css", "turn.js", "md.js"} <= set(web_local_refs(_w)),
          str(web_local_refs(_w)))
    _box = Path(tempfile.mkdtemp(prefix="aw-webrefs-"))
    try:
        shutil.copytree(_w, _box / "web")
        (_box / "web" / "turn.js").unlink()
        _gone = [n for n in web_local_refs(_box / "web") if not (_box / "web" / n).is_file()]
        check("少一个文件就报得出是哪一个（「装完 404」那条门真有牙）",
              _gone == ["turn.js"], str(_gone))
    finally:
        shutil.rmtree(_box, ignore_errors=True)

    print("[58] 自我：每个程序的 agent 都能写自己的规矩 —— 写得进、看得见、退得回")
    from . import pluginvcs as _vcs
    from .toolbox import MAX_RULES, _commit
    # 装配点（toolbox / devtools / selftools 的 _RT）是**进程级**的：前面的相位另建过
    # 内核（那台 rt2），谁最后 _install 谁就是「当前这套」。这一节要动的是 rt 里的程序
    # 和它的盘，所以先把装配点指回来 —— 并留一条门盯着这件事（下一条 check 就是它）。
    from . import devtools as _dt, selftools as _st, toolbox as _tb
    _tb._install(rt)
    _dt._install(rt)
    _st._install(rt)
    check("自我工具集装在这一套内核上（不是前面相位留下的另一套）",
          _st._RT is rt and _tb._RT is rt)

    _pid = "pomodoro"
    _pdir = WS / "plugins" / _pid
    _md = _pdir / "agent.md"
    check("起点：这个程序还没有 agent.md（下面每一步都是自己长出来的）", not _md.is_file())

    # ① 写得进：走同一个 dispatch、同一条落盘路径（不是谁偷偷 open() 一个文件）
    _r = rt.dispatch("self", "rules_write",
                     {"text": "- 用户说「开始」就按 25 分钟。\n- 别问参数。", "why": "第58轮自检"},
                     source="agent", caller=_pid)
    check("self_rules_write 写进去了（走同一个 dispatch）", _r.status == "ok", str(_r)[:120])
    _after = _md.read_text(encoding="utf-8") if _md.is_file() else ""
    check("盘上真的是那句话", "别问参数" in _after, _after[:60])

    # ② 下一轮就生效：它自己的上下文里有这一段，而且**排在平台规矩之后**
    _ins = Link(rt, WS, {}, _pid).instructions()
    check("下一轮的自我认知里就有这一段", "别问参数" in _ins, _ins[-100:])
    # 判「追加而不是替换」，**不能锚在模板的原话上**：`workspace/prompts/plugin.md`
    # 是用户数据、不随包走，装好的包里用的是 `link.FALLBACK_PLUGIN`。原来这里是
    # `"你是谁" in _ins`（那份模板的第一句）—— 于是这条门在装好的包上必红，
    # 红的不是产品，是运行它的地方（0.6.0 实测：652 通过 / 1 失败）。
    # 锚结构：平台段在前（且写着这个 pid），自己的规矩段在后。
    _head58 = "# 你自己的规矩（agent.md）"
    _plat = _ins.split(_head58)[0] if _head58 in _ins else ""
    check("平台规矩在前、自己的规矩在后（追加，不是替换）",
          bool(_plat.strip()) and _pid in _plat and _head58 in _ins
          and _ins.index(_head58) < _ins.index("别问参数"), _ins[:40])
    _tail_ins = _ins[_ins.index("你自己的规矩"):][:80] if "你自己的规矩" in _ins else ""
    check("自己的规矩带位置标记：不能推翻上面", "不能" in _tail_ins, _tail_ins)
    check("指令不再说「你不能造程序」（上一版那句是谎）", "你不能造程序" not in _ins)
    check("指令说清「你能写自己的规矩」", "self_rules_write" in _ins)
    check("整份 instructions 没超协议上限", len(_ins) <= MAX_INSTRUCTIONS, f"{len(_ins)} 字符")

    # ③ 记版本：改坏了能退回去（自演化的前提）
    _okv, _whyv = _vcs.available()
    if not _okv:
        skip("agent.md 记版本（这台机器没有版本化）", _whyv)
    else:
        _tracked = _vcs.tracked(_pdir)
        check("agent.md 进了版本白名单（不然改坏了回不去）", "agent.md" in _tracked, str(_tracked))
        _vers = _vcs.versions(_pdir, limit=3)
        check("写一次 = 记一版", bool(_vers), str(_vers[:1]))
        _blob = _vcs.read_at(_pdir, _vers[0]["sha"], "agent.md") if _vers else None
        check("那一版里读得回 agent.md 的字节",
              bool(_blob) and "别问参数" in _blob.decode("utf-8"), str(_blob)[:40])
        check("is_tracked_path 也认它（读/写/回退问同一份白名单）",
              _vcs.is_tracked_path("agent.md"))

    # ④ 上限：写成长文就拒，且盘上不许留半个文件
    _too = "- " + "很长的规矩。" * 300
    try:
        _commit(_pid, {"agent.md": _too})
        _blocked, _why_blocked = False, ""
    except ValueError as _exc:
        _blocked, _why_blocked = ("太长" in str(_exc)), str(_exc)
    check(f"超过 {MAX_RULES} 字符被拒（{len(_too)} 字符），并说清为什么",
          _blocked, _why_blocked[:100])
    # 先判存在再读：白名单一旦退回旧状态，agent.md 根本不存在 —— 直接
    # read_text 会把自检**炸停**在这一行，后面的门一条都不跑（炸停 ≠ 报红）。
    _now = _md.read_text(encoding="utf-8") if _md.is_file() else ""
    check("被拒之后盘上还是上一版（没写半个文件）", _now == _after)

    # ⑤ 白名单没被顺手放开：只多了 agent.md 这一个名字
    for _bad in ("data/store.json", "agent.md.bak", "web/x.js", "../backend.py"):
        try:
            _commit(_pid, {_bad: "x"})
            _opened = True
        except ValueError:
            _opened = False
        check(f"仍然拒写 {_bad}", not _opened)

    # ⑥ 空串 = 清空（文件还在：历史里看得见「清空」这件事）
    _r = rt.dispatch("self", "rules_write", {"text": "", "why": "清空"},
                     source="agent", caller=_pid)
    check("空串 = 清空，文件还在、内容为空",
          _r.status == "ok" and _md.is_file() and not _md.read_text(encoding="utf-8").strip(),
          str(_r)[:100])
    check("清空之后，它自己的规矩那一节就不出现了",
          "你自己的规矩" not in Link(rt, WS, {}, _pid).instructions())

    # ⑦ 隔离：这一组只在「某个程序自己的对话里」可用
    _r = rt.dispatch("self", "rules_write", {"text": "x"}, source="agent", caller="assistant")
    check("小助理调不动自我工具（结构上，不是提示词里劝）", _r.status == "rejected", str(_r)[:100])
    _r = rt.dispatch("self", "rules", {}, source="agent")
    check("没有 caller 时也调不动（人点按钮 ≠ 程序在说话）", _r.status == "rejected", str(_r)[:100])

    # ⑧ 两组叠加，不是二选一
    rt.set_dev(_pid, True)
    _both = sorted(rt.capabilities_of(_pid))
    _r_on = rt.dispatch("self", "whoami", {}, source="agent", caller=_pid)
    rt.set_dev(_pid, False)
    _r_off = rt.dispatch("self", "whoami", {}, source="agent", caller=_pid)
    check("开发者模式开着时 self_* 一项没少（两组是叠加）",
          "self_rules_write" in _both and "dev_plugin_write" in _both, str(_both[:6]))
    check("self_whoami 说清三种距离（自己的规矩 / 自己的代码 / 别的程序）",
          _r_off.status == "ok" and "agent.md" in _r_off.text
          and "开发者模式" in _r_off.text and "小助理" in _r_off.text, _r_off.text[:120])
    check("whoami 不撒谎：dev 关着说「改不了」，开着说「能改」",
          "现在改不了" in _r_off.text and "现在能改" in _r_on.text,
          (_r_off.text[:60], _r_on.text[:60]))

    # ⑨ 造程序那一侧：小助理写 agent.md 的初版，也是同一条路
    _memo = WS / "plugins" / "memo"
    # 这里必须包 try：白名单一旦退回旧状态，`_commit` 会抛 ValueError ——
    # 不接住，自检就**炸停**在这一行（后面的门一条都不跑），而「炸停」不是「报红」。
    try:
        _commit("memo", {"agent.md": "- 记一句话就够，别问分类。"})
        _memo_ok = True
    except ValueError:
        _memo_ok = False
    check("小助理写初版（plugin_write 收 agent.md）",
          _memo_ok and "别问分类" in Link(rt, WS, {}, "memo").instructions())
    check("初版也进了 memo 自己的版本历史",
          (not _okv) or ("agent.md" in _vcs.tracked(_memo)), str(_vcs.tracked(_memo)))
    _left = [p for p in WS.rglob("agent.md")]
    # 判据是「它落在谁的地盘上」：程序目录（自己的文件）与 .backup/<pid>（它自己的
    # 后悔药）都算对；**data/ 里一个都不许有** —— 那是用户攒下来的东西。
    check("agent.md 只长在程序自己的地盘上（data/ 里一个都没有）",
          bool(_left) and not any("data" in p.parts for p in _left)
          and all(("plugins" in p.parts) or (".backup" in p.parts) for p in _left),
          str(_left))

    print("[59] 宿主 LLM 服务：程序借宿主的连接问一句话")
    import aaas as _aaas
    from . import llm as _Llm

    aaas = _aaas          # 替身 Caller 要构造真的 ConnectResult / Turn
    check("llm.MAX_INSTRUCTIONS 与 link 的协议上限是同一条事实（防漂）",
          _Llm.MAX_INSTRUCTIONS == MAX_INSTRUCTIONS,
          f"{_Llm.MAX_INSTRUCTIONS} vs {MAX_INSTRUCTIONS}")
    check("SERVICE_DOC 与 SERVICES 的键集合**双向**相等"
          "（没有藏起来的能力，也没有骗人的文档）",
          set(kernel.SERVICE_DOC) == set(kernel.SERVICES),
          str(set(kernel.SERVICE_DOC) ^ set(kernel.SERVICES)))
    check("每条服务都有一句能照着做的说明（≥ 20 字）",
          all(len(v) >= 20 for v in kernel.SERVICE_DOC.values()),
          str([k for k, v in kernel.SERVICE_DOC.items() if len(v) < 20]))
    check("llm 只在后端面（页面负责画，不负责花钱）",
          "llm" in kernel.services_of("backend")
          and not ({"llm"} & (kernel.services_of("web") | kernel.services_of("native"))),
          str(sorted(kernel.services_of("web"))))

    # ---- 两个测试程序：一个正常额度，一个只给 1 轮（测配额）-------------
    def _mkplug(pid: str, llm_cfg: dict) -> Path:
        d = WS / "plugins" / pid
        d.mkdir(parents=True, exist_ok=True)
        (d / "plugin.json").write_text(json.dumps(
            {"title": pid, "llm": llm_cfg}, ensure_ascii=False), encoding="utf-8")
        (d / "backend.py").write_text(
            "def ping() -> str:\n    return 'pong'\n", encoding="utf-8")
        return d

    _mkplug("llmtest", {"daily_rounds": 20, "timeout_s": 5})
    _mkplug("llmquota", {"daily_rounds": 1, "timeout_s": 5})
    rt.scan()

    # ---- 替身 Caller：一个字节都不发，只记录「我们发了什么」------------
    class _FakeCaller:
        """假 Caller。**门验的是我们发了什么，不是模型答得好不好。**"""

        instances: list = []
        script: list = []
        features: tuple = ("instructions.turn",)
        history_mode = "stateless"

        def __init__(self, url, token=None, **_kw):
            self.url = url
            self.sent: list = []
            self.turns: list = []
            self.declared = None
            self.cancelled: list = []
            self.closed = False
            self.connect_result = aaas.ConnectResult({
                "sessionId": "s-1",
                "idBase": {"turn": 0, "message": 0, "call": 0},
                "features": list(type(self).features),
                "historyMode": type(self).history_mode,
                "limits": {},
            })
            type(self).instances.append(self)

        async def connect(self):
            return self.connect_result

        async def declare(self, definition, tools=()):
            self.declared = definition
            return ("rev-1", ())

        async def send(self, message, *, instructions=None, history=None,
                       metadata=None):
            self.sent.append({"message": message, "instructions": instructions,
                              "history": history})
            act = (type(self).script.pop(0) if type(self).script
                   else ("ok", "答好了", (10, 5)))
            tid = f"t{len(self.sent)}"
            if act[0] == "raise":
                raise act[1]
            turn = aaas.Turn(tid)
            self.turns.append(turn)
            if act[0] == "hang":
                return turn                      # 永不喂终态：测超时
            text, tin, tout = act[1], act[2][0], act[2][1]
            turn._feed(aaas.Event(turn_id=tid, seq=1, kind="message.completed",
                                  message_id="m1", parts=(aaas.Part.t(text),)))
            turn._feed(aaas.Event(
                turn_id=tid, seq=2, kind="turn.completed",
                status=act[3] if len(act) > 3 else "completed",
                finish_reason="stop",
                usage=aaas.Usage(elapsed_ms=5, input_tokens=tin,
                                 output_tokens=tout)))
            return turn

        async def cancel(self, turn_id, reason=None):
            self.cancelled.append(turn_id)
            # 真服务端收到 cancelTurn 会补一条 turn.completed(cancelled)；
            # 替身照做 —— 不然「取消」在测试里永远看不见终态（§3.4 语义 3）。
            for turn in self.turns:
                if turn.turn_id == turn_id and not turn.done:
                    turn._feed(aaas.Event(
                        turn_id=turn_id, seq=turn.seq + 1,
                        kind="turn.completed", status="cancelled",
                        finish_reason="stop", usage=aaas.Usage(elapsed_ms=1)))

        async def close(self):
            self.closed = True
            # 真 Caller 关连接时会给每个在飞的轮补一条断连终态（Turn._fail）；
            # 替身照做 —— 否则 `hang` 住的那几轮永远不结束，退出时看起来像泄漏。
            for turn in self.turns:
                if not turn.done:
                    turn._feed(aaas.Event(
                        turn_id=turn.turn_id, seq=turn.seq + 1,
                        kind="turn.completed", status="cancelled",
                        finish_reason="stop", usage=aaas.Usage(elapsed_ms=1)))

    class _NoIns(_FakeCaller):
        instances: list = []
        script: list = []
        features: tuple = ()                  # 服务端没协商 instructions.turn

    class _Down(_FakeCaller):
        instances: list = []
        script: list = []

        async def connect(self):
            raise OSError("connection refused")

    _old_cls = _Llm.CALLER_CLASS
    _Llm.CALLER_CLASS = _FakeCaller
    try:
        # ① ask 立刻返回（job 化：不堵住执行体那条串行线程）
        _t0 = time.time()
        _r = rt.llm.ask("llmtest", "第一条", system="你是摘要器", tag="t1")
        _dt = time.time() - _t0
        check("ask 立刻返回 queued（不等模型）",
              _r.get("status") == "queued" and _dt < 1.0, f"{str(_r)[:80]} {_dt:.2f}s")
        _o = rt.llm.wait("llmtest", _r.get("job"), 10)
        check("wait 才拿终态，且正文就是模型那句",
              _o.get("status") == "ok" and _o.get("text") == "答好了", str(_o)[:120])
        _c = rt.llm._chans["llmtest"].caller
        check("system 进了 params.instructions（协商过 instructions.turn）",
              _c.sent[0]["instructions"] == "你是摘要器", str(_c.sent[0])[:120])
        check("空工具面（结构上不可能递归调自己）",
              _c.declared is not None and _c.declared.functions == (),
              str(getattr(_c.declared, "functions", None)))
        check("tokens 记的是服务端报的那个数（不估算）",
              _o["tokens"] == {"in": 10, "out": 5}, str(_o.get("tokens")))

        # ② 每一轮都显式 history=[] —— 这条专抓 caller.py:503-508 那个静默累积
        _r2 = rt.llm.ask("llmtest", "第二条")
        rt.llm.wait("llmtest", _r2.get("job"), 10)
        check("**每一次**都显式 history=[]（stateless 下 SDK 会自动攒历史，不报错）",
              len(_c.sent) == 2 and _c.sent[0]["history"] == []
              and _c.sent[1]["history"] == [],
              str([x["history"] for x in _c.sent]))

        # ③ 没协商 instructions.turn：折进正文，并且**如实说**
        _Llm.CALLER_CLASS = _NoIns
        rt.llm._chans.pop("llmtest", None)
        _r3 = rt.llm.ask("llmtest", "第三条", system="规则A")
        _o3 = rt.llm.wait("llmtest", _r3.get("job"), 10)
        _c3 = rt.llm._chans["llmtest"].caller
        check("没协商时 system 折进正文，不当成 params.instructions 硬发",
              _c3.sent[0]["instructions"] is None and "规则A" in _c3.sent[0]["message"],
              str(_c3.sent[0])[:120])
        check("折进正文这件事在回执里说清了（不假装 system 生效）",
              "instructions.turn" in (_o3.get("note") or ""), str(_o3.get("note")))

        # ④ 配额：daily_rounds=1 → 第 2 次 rejected，且**没发请求**
        _Llm.CALLER_CLASS = _FakeCaller
        rt.llm._chans.pop("llmquota", None)
        _a = rt.llm.ask("llmquota", "第一次")
        rt.llm.wait("llmquota", _a.get("job"), 10)
        _cq = rt.llm._chans["llmquota"].caller
        _n0 = len(_cq.sent)
        _b = rt.llm.ask("llmquota", "第二次")
        check("今日轮数用尽 → rejected，并说清在哪调",
              _b.get("status") == "rejected" and "daily_rounds" in (_b.get("text") or ""),
              str(_b)[:160])
        check("被拒时**一个请求都没发出去**（额度按真发出去的轮算）",
              len(_cq.sent) == _n0, f"{_n0} -> {len(_cq.sent)}")

        # ⑤ 模型卡住 → timeout（不是 error，也不是永远 running）
        rt.llm._chans.pop("llmtest", None)
        _FakeCaller.script[:] = [("hang",)]
        _r4 = rt.llm.ask("llmtest", "会超时的这一条")
        _o4 = rt.llm.wait("llmtest", _r4.get("job"), 20)
        check("模型卡住 → 终态 timeout",
              _o4.get("status") == "timeout", str(_o4)[:120])
        check("超时后我们请求了取消（否则那一轮在服务端还活着）",
              bool(rt.llm._chans["llmtest"].caller.cancelled),
              str(rt.llm._chans["llmtest"].caller.cancelled))

        # ⑥ 服务没连上 → rejected，不抛异常
        _Llm.CALLER_CLASS = _Down
        rt.llm._chans.pop("llmtest", None)
        _r5 = rt.llm.ask("llmtest", "连不上的时候")
        _o5 = rt.llm.wait("llmtest", _r5.get("job"), 15)
        check("aaas-service 没连上 → rejected，并说清等它起来",
              _o5.get("status") == "rejected" and "没连上" in (
                  _o5.get("reason") or _o5.get("text") or ""), str(_o5)[:160])

        # ⑦ cancel 真的打到那一轮上（终态看 wait，与 aaas 同一条语义）
        _Llm.CALLER_CLASS = _FakeCaller
        rt.llm._chans.pop("llmtest", None)
        _FakeCaller.script[:] = [("hang",)]
        _r6 = rt.llm.ask("llmtest", "取消我")
        rt.llm.wait("llmtest", _r6.get("job"), 0.2)
        _cc = rt.llm.cancel("llmtest", _r6.get("job"))
        time.sleep(0.2)
        check("cancel 只表示受理，且真的打到了那一轮",
              _cc.get("status") == "cancelling"
              and bool(rt.llm._chans["llmtest"].caller.cancelled), str(_cc)[:100])

        # ⑧ 用量：没上报就是 None，**不是 0**；账本要落盘
        _FakeCaller.script[:] = [("ok", "没报用量", (None, None))]
        _r7 = rt.llm.ask("llmtest", "这一轮服务端不报用量")
        rt.llm.wait("llmtest", _r7.get("job"), 10)
        _u = rt.llm.usage("llmtest")["pids"]["llmtest"]
        check("某一轮没上报 usage → tokens 是 None，不是 0（不估算）",
              _u["tokens"] is None and _u["unknown"] >= 1, str(_u))
        check("用量账本落盘（重启不会多一天额度）",
              (WS / "llm-usage.json").is_file())

        # ⑨ 四态：可用 / 未声明 / 不通 —— 说的是真相，不是愿望
        _s1 = Link(rt, WS, {}, "llmtest")._services_section()
        check("可用态：写清怎么调、别怎么调", "ctx.llm.ask" in _s1
              and "别同步等" in _s1, _s1[:160])
        _s2 = Link(rt, WS, {}, "pomodoro")._services_section()
        check("没在 plugin.json 声明 → 写「现在会被拒」+ 在哪补（不说「你有…」）",
              "现在会被拒" in _s2 and "daily_rounds" in _s2, _s2[:200])
        _ch = rt.llm._chans.get("llmtest") or rt.llm._chan("llmtest")
        _keep = (_ch.caller, _ch.error)
        _ch.caller, _ch.error = None, "connection refused"
        _s3 = Link(rt, WS, {}, "llmtest")._services_section()
        _ch.caller, _ch.error = _keep
        check("不通态：写「现在不通，别重试」", "现在不通" in _s3, _s3[:200])

        # ⑩ 预算预留：agent.md 写满时，新的 {{services}} 不许挤掉它
        _md = WS / "plugins" / "llmtest" / "agent.md"
        _md.write_text("- " + "规矩" * 590, encoding="utf-8")
        _ins = Link(rt, WS, {}, "llmtest").instructions()
        check("agent.md 写满时仍然**全文都在**（平台的话可以短，自我不能被挤掉）",
              _md.read_text(encoding="utf-8").strip() in _ins, f"{len(_ins)} 字符")
        check("整份 instructions 没超协议上限", len(_ins) <= MAX_INSTRUCTIONS,
              f"{len(_ins)} 字符")

        # ⑩b 老工作台的模板里没有 {{services}}（workspace/ 是用户数据，升级不覆盖）。
        # 缺了就追加 —— 否则这个功能在**已经存在的**程序上静默失效。
        #
        # **前提由这条门自己造。** 从仓库跑时 `workspace/prompts/plugin.md` 是有的
        # （临时工作台是它的只读副本）；从**装好的包**跑时没有（工作台是用户数据，
        # 不随包走，`fixtures.build` 只补 assistant.md 的桩）—— 靠环境给的前提，
        # 这条门在装好的包上不是「一条红」，而是整轮崩溃（0.6.0 就是这么发出去的）。
        # 判据：门必须自己准备它要判的东西。
        _pt = WS / "prompts" / "plugin.md"
        _pt.parent.mkdir(parents=True, exist_ok=True)
        _had = _pt.is_file()
        _bak = _pt.read_text(encoding="utf-8") if _had else None
        _legacy = (_bak if _bak is not None else FALLBACK_PLUGIN).replace("{{services}}", "")
        try:
            _pt.write_text(_legacy, encoding="utf-8")
            _ins_old = Link(rt, WS, {}, "llmtest").instructions()
        finally:
            if _had:
                _pt.write_text(_bak, encoding="utf-8")
            else:
                _pt.unlink(missing_ok=True)
        check("老模板没有 {{services}} 时也补上了（新东西不能只在全新安装里生效）",
              "ctx.llm.ask" in _ins_old, _ins_old[-200:])

        # ⑪ 同 pid 一次只跑一句、最多排 3 句；第 5 句直接拒
        rt.llm._chans.pop("llmtest", None)
        _FakeCaller.script[:] = [("hang",)] * 10
        _rs = [rt.llm.ask("llmtest", f"排队{i}") for i in range(5)]
        check("同 pid：1 跑 + 3 等，第 5 句 rejected（别一次投一堆）",
              [x["status"] for x in _rs] == ["queued"] * 4 + ["rejected"],
              str([x["status"] for x in _rs]))
        # 收干净：这四轮是故意 hang 住的（不 hang 就测不出排队）。逐个取消，
        # 否则它们会一直挂到 stop() —— 退出时那两条 asyncio 警告就是这么来的。
        for _x in _rs[:4]:
            rt.llm.cancel("llmtest", _x.get("job"))
        time.sleep(0.4)

        # ⑫ 会话模型（第62轮）：一个 turn 自带一张面，默认空、显式给
        class _ToolCaller(_FakeCaller):
            """会真的 ``await`` 那些 ``Tool.fn`` 的替身。

            门验的是「模型调了之后我们做了什么」，所以它必须真的把工具调起来 ——
            只记 params 的替身证明不了 step 计数、交付口和 limited。
            """
            instances: list = []
            acts: list = []          # [("ping", {}), ("emit_result", {"summary": "s"})]

            async def declare(self, definition, tools=()):
                self.declared = definition
                self.tools = list(tools)
                return ("rev-1", tuple(d.name for d in definition.functions))

            async def send(self, message, *, instructions=None, history=None,
                           metadata=None):
                self.sent.append({"message": message, "instructions": instructions,
                                  "history": history})
                tid = f"t{len(self.sent)}"
                turn = aaas.Turn(tid)
                self.turns.append(turn)
                for name, args in list(type(self).acts):
                    tool = next((t for t in getattr(self, "tools", [])
                                 if t.declaration.name == name), None)
                    if tool is not None:
                        await tool.fn(**args)
                turn._feed(aaas.Event(turn_id=tid, seq=1, kind="message.completed",
                                      message_id="m1", parts=(aaas.Part.t("好"),)))
                turn._feed(aaas.Event(
                    turn_id=tid, seq=2, kind="turn.completed", status="completed",
                    finish_reason="stop",
                    usage=aaas.Usage(elapsed_ms=5, input_tokens=1,
                                     output_tokens=1)))
                return turn

        # 门1：空面与旧的 ask 逐字节相同 —— 防漂移的唯一守卫
        rt.llm._chans.pop("llmtest", None)
        _FakeCaller.script[:] = [("ok", "答", (1, 1))]
        _ra = rt.llm.ask("llmtest", "零漂移")
        rt.llm.wait("llmtest", _ra.get("job"), 10)
        _ca = rt.llm._chans["llmtest"].caller
        check("空面会话 = 旧的 ask：functions 为空，instructions 就是那句真话",
              _ca.declared.functions == ()
              and _ca.declared.instructions == _Llm._SELF,
              f"{len(_ca.declared.functions)} / "
              f"{(getattr(_ca.declared, 'instructions', '') or '')[:24]}")

        # 门2：两个不同的面 → 两条会话，各自声明各自的面
        _Llm.CALLER_CLASS = _ToolCaller
        rt.llm._chans.pop("llmtest", None)
        _ToolCaller.acts[:] = [("llmtest_ping", {}), ("llmtest_ping", {})]
        _rb = rt.llm.turn("llmtest", "带工具", tools=["llmtest_ping"])
        _ob = rt.llm.wait("llmtest", _rb.get("job"), 10)
        _face = next((c for c in rt.llm._sessions.values()
                      if c.pid == "llmtest" and c.toolset.caps), None)
        _cb = _face.caller if _face is not None else None
        check("有面会话被受理了（额度与工具名都过）",
              _rb.get("status") == "queued", str(_rb)[:140])
        check("有面会话恰好声明点名的那个（不多不少）",
              _cb is not None and _cb.declared is not None
              and tuple(d.name for d in _cb.declared.functions) == ("llmtest_ping",),
              str(_rb.get("status")) + " / " + str(
                  [d.name for d in (getattr(_cb, "declared", None).functions
                                    if getattr(_cb, "declared", None) else ())]))
        check("空面与有面是**两条**会话（declare 是全量的，共用就会串面）",
              _face is not None and rt.llm._chans.get("llmtest") is not _face
              and len([c for c in rt.llm._sessions.values()
                       if c.pid == "llmtest"]) >= 2,
              str([(c.toolset.spec, len(c.toolset.caps))
                   for c in rt.llm._sessions.values() if c.pid == "llmtest"]))

        # 门3：schema 交了 → ok + data；没交 → invalid
        _ToolCaller.acts[:] = [("emit_result", {"summary": "s"})]
        _rc = rt.llm.turn("llmtest", "要结构化", schema={"summary": "string"})
        _oc = rt.llm.wait("llmtest", _rc.get("job"), 10)
        check("模型交了 → ok，且 data 就是那个对象（程序直接读字段）",
              _oc.get("status") == "ok" and _oc.get("data") == {"summary": "s"},
              f'{_oc.get("status")} / {_oc.get("data")} / '
              f'{str(_oc.get("reason"))[:90]}')
        check("交卷的那次调用记在 calls 里（不是黑箱）",
              bool(_oc.get("calls")) and _oc["calls"][-1]["name"] == "emit_result",
              str(_oc.get("calls")))
        _ToolCaller.acts[:] = []
        _rd = rt.llm.turn("llmtest", "不交卷", schema={"summary": "string"})
        _od = rt.llm.wait("llmtest", _rd.get("job"), 10)
        check("模型没交 → invalid（换措辞有救，不是 error，也不假装 ok）",
              _od.get("status") == "invalid" and _od.get("reason"),
              str(_od.get("status")) + " / " + str(_od.get("reason"))[:40])

        # 门4/5：max_steps 设了才有限，没设就永远没有
        _mkplug("llmstep", {"daily_rounds": 20, "timeout_s": 5, "max_steps": 1})
        rt.scan()
        rt.llm._chans.pop("llmstep", None)
        _ToolCaller.acts[:] = [("llmstep_ping", {}), ("llmstep_ping", {})]
        _re = rt.llm.turn("llmstep", "走两步", tools=["llmstep_ping"])
        _oe = rt.llm.wait("llmstep", _re.get("job"), 10)
        check("max_steps=1：第二步被拒，终态 limited（不是 ok，也不是 error）",
              _oe.get("status") == "limited", f'{_oe.get("status")} / {str(_oe.get("reason"))[:120]}')
        check("limited 附完整 calls（花了钱没结果，至少要知道花在哪）",
              len(_oe.get("calls") or []) == 2
              and [c["status"] for c in _oe["calls"]][-1] == "limited",
              str(_oe.get("calls")))
        check("没设 max_steps 的程序调两步仍然 ok（不设限就是不设限）",
              _ob.get("status") == "ok" and len(_ob.get("calls") or []) == 2,
              f"{_ob.get('status')} / {len(_ob.get('calls') or [])}")
        check("depth 是读数：工具执行时这个 pid 有几层在跑（不是闸）",
              (_ob.get("depth") or 0) >= 1, str(_ob.get("depth")))

        # 门6：conv 落盘，且第二轮真的带上了第一轮
        _Llm.CALLER_CLASS = _FakeCaller
        rt.llm._chans.pop("llmtest", None)
        _cf = WS / "llm-conv" / "llmtest" / "digest.json"
        _cf.unlink(missing_ok=True)
        _FakeCaller.script[:] = [("ok", "第一答", (1, 1)), ("ok", "第二答", (1, 1))]
        _r1 = rt.llm.turn("llmtest", "第一问", tools=[], conv="digest")
        _o1 = rt.llm.wait("llmtest", _r1.get("job"), 10)
        _r2 = rt.llm.turn("llmtest", "第二问", tools=[], conv="digest")
        _o2 = rt.llm.wait("llmtest", _r2.get("job"), 10)
        _cc2 = rt.llm._chans["llmtest"].caller
        # 失败时要说清「为什么」：没有终态的话，红只是一句「文件不在」，
        # 读的人还得自己复现一遍才知道是被拒了还是写盘坏了。
        _why = f'{_o1.get("status")}/{_o2.get("status")}'
        _why += f' {str(_o1.get("reason") or "")[:50]}'
        _hist = ((_cc2.sent or [{}])[-1] or {}).get("history") or []
        check("conv 落盘：两轮之后盘上有两对（整对，不留半句）",
              _cf.is_file() and len(json.loads(_cf.read_text(
                  encoding="utf-8"))["turns"]) == 2, _why + " | " + str(_cf))
        check("第二轮把第一轮整对带上了（问 + 答都在）",
              len(_hist) == 2, _why + " | " + str(_hist)[:100])

        # 门7：同一 conv 不并发
        _FakeCaller.script[:] = [("hang",)]
        _g1 = rt.llm.turn("llmtest", "占住", tools=[], conv="busy")
        _g2 = rt.llm.turn("llmtest", "挤进来", tools=[], conv="busy")
        check("同一 conv 不并发（历史两个写者会穿插成错的因果）",
              _g2.get("status") == "rejected" and "写者" in (_g2.get("text") or ""),
              str(_g2.get("text"))[:80])
        rt.llm.cancel("llmtest", _g1.get("job"))
        _cf.unlink(missing_ok=True)
        (WS / "llm-conv" / "llmtest" / "busy.json").unlink(missing_ok=True)
        time.sleep(0.3)

        # 门8（第64轮）：超时 —— 内核只给兜底，数字归写 plugin.json 的人。
        #
        # 改之前：``max(5.0, min(secs, 120.0))``。写 300 得 120、写 1 得 5，
        # 而回执只报夹完之后那个数 —— 那不是防护，是替人做决定，而且**不打招呼**。
        # 现在只有「没写」和「看不懂」才落到兜底，两种在 ``timeout_source`` 里分得开。
        # 先钉纯函数：表驱动，红的时候一眼看出是哪一格错。
        _cases = [
            ({}, 45.0, "default"),
            ({"timeout_s": 300}, 300.0, "config"),      # 不被夹到 120
            ({"timeout_s": 0.5}, 0.5, "config"),        # 不被抬到 5
            ({"timeout_s": "90"}, 90.0, "config"),      # 字符串数字照收
            ({"timeout_s": None}, None, "none"),        # 明说「不限」
            ({"timeout_s": 0}, 45.0, "bad"),            # 0 不是时长
            ({"timeout_s": -3}, 45.0, "bad"),
            ({"timeout_s": "abc"}, 45.0, "bad"),
            ({"timeout_s": True}, 45.0, "bad"),         # bool 不是 1 秒
            ({"timeout_s": float("inf")}, 45.0, "bad"),
        ]
        _wrong = [(c, _Llm.resolve_timeout(c), (s, src_))
                  for c, s, src_ in _cases
                  if _Llm.resolve_timeout(c) != (s, src_)]
        check("超时口径：没写用兜底 / 写了照办（300 不夹 120、0.5 不抬 5）/ "
              "null 不限 / 胡写的兜底且标 bad",
              not _wrong, str(_wrong)[:260])
        check("wait 的耐心也不被暗夹：要 90 就 90、None 等到终态、负数=立刻看一眼",
              (_Llm._wait_secs(90), _Llm._wait_secs(None), _Llm._wait_secs(-5),
               _Llm._wait_secs("x"))
              == (90.0, None, 0.0, _Llm.DEFAULT_WAIT),
              str((_Llm._wait_secs(90), _Llm._wait_secs(None),
                   _Llm._wait_secs(-5), _Llm._wait_secs("x"))))

        # 真链路①：写了 1.5 秒，就真的 1.5 秒（以前会被抬到 5 —— 门用**耗时**认）
        _mkplug("llmfast", {"daily_rounds": 20, "timeout_s": 1.5})
        # 真链路②：null = 不限（1 秒之后它必须**还在跑**）
        _mkplug("llmnone", {"daily_rounds": 20, "timeout_s": None})
        # 真链路③：胡写的值 → 兜底，且回执说「看不懂」
        _mkplug("llmbad", {"daily_rounds": 20, "timeout_s": "很久"})
        rt.scan()
        _Llm.CALLER_CLASS = _FakeCaller
        check("胡写的 timeout_s → 落到兜底，来源标 bad（不冒充、不静默夹）",
              rt.llm._timeout("llmbad") == (_Llm.DEFAULT_JOB_TIMEOUT, "bad"),
              str(rt.llm._timeout("llmbad")))
        check("没写 timeout_s 的程序 → 兜底 45 秒（躲开就会永挂）",
              rt.llm._timeout("pomodoro") == (_Llm.DEFAULT_JOB_TIMEOUT, "default"),
              str(rt.llm._timeout("pomodoro")))

        rt.llm._chans.pop("llmfast", None)
        _FakeCaller.script[:] = [("hang",)]
        _t0 = time.time()
        _h1 = rt.llm.ask("llmfast", "卡住的这一条")
        _h1o = rt.llm.wait("llmfast", _h1.get("job"), 15)
        _dt1 = time.time() - _t0
        _h1r = str(_h1o.get("reason") or "")
        check("写了 1.5 秒就 1.5 秒收工（没被抬到 5）",
              _h1o.get("status") == "timeout" and _dt1 < 4.0,
              f'{_h1o.get("status")} {_dt1:.2f}s {_h1r[:80]}')
        check("超时回执说清「这个数是你写的」（不再是所有超时都长一个样）",
              "1.5" in _h1r and "timeout_s" in _h1r, _h1r[:160])
        check("回执带读数：timeout_s / timeout_source（夹取时代查不出来）",
              (_h1o.get("timeout_s"), _h1o.get("timeout_source")) == (1.5, "config"),
              f'{_h1o.get("timeout_s")} / {_h1o.get("timeout_source")}')

        rt.llm._chans.pop("llmnone", None)
        _FakeCaller.script[:] = [("hang",)]
        _h2 = rt.llm.ask("llmnone", "不限时的这一条")
        _h2o = rt.llm.wait("llmnone", _h2.get("job"), 1.0)
        check("timeout_s: null → 一秒之后它**还在跑**（内核不再替你掐表）",
              _h2o.get("status") == "running", str(_h2o)[:120])
        rt.llm.cancel("llmnone", _h2.get("job"))
        _h2c = rt.llm.wait("llmnone", _h2.get("job"), 10)
        check("不限时也要能把价格说出口（占着那一格，直到 cancel）",
              "不限时" in str(_h2c.get("note") or ""), str(_h2c.get("note"))[:160])
        for _p in ("llmfast", "llmnone"):
            rt.llm._chans.pop(_p, None)
    finally:
        _Llm.CALLER_CLASS = _old_cls
        rt.llm.stop()

    _tail = f"，{skipped} 跳过（判不了，不是通过）" if skipped else ""
    print(f"\n{'全绿' if bad == 0 else '有失败'}：{ok} 通过 / {bad} 失败{_tail}")
    return 0 if bad == 0 else 1


# ------------------------------------------------- schema 探针（必须在模块级）
# 为什么不能写在 _run() 里：本文件有 ``from __future__ import annotations``，注解
# 是**字符串**，``typing.get_type_hints`` 只能从模块全局里解析局部定义的类型名。
# 写在局部 → 解析失败 → 退化成「没有注解」→ 断言看起来在验，其实全是空转。
# （这一条正是我上一轮记下的「假绿」的同一个面：门自己得先能红。）


class _ProbeColor(enum.Enum):
    """被当作默认值的枚举。"""

    fast = "fast"


class _Opaque:
    """被当作默认值的、进不了 JSON 的对象。"""


def _probe_pep604(x: int | None = None, y: str | int = 0) -> str:
    """PEP 604 联合（``X | None``）。"""
    return ""


def _probe_optional(x: Optional[int] = None) -> str:
    """``typing.Optional`` —— 对照组：老写法的产出不许变。"""
    return ""


def _probe_defaults(p: Path = Path("."), c: _ProbeColor = _ProbeColor.fast,
                    o: _Opaque = _Opaque()) -> str:
    """三种默认值：可转（Path）、可转（Enum）、转不了（object）。"""
    return ""


def _probe_bare(files: dict, xs: list) -> str:
    """裸容器：``get_origin(dict)`` 是 None，最容易掉队的一类。"""
    return ""


def _probe_wrapped(files: dict, why: str = "") -> str:
    """折行的参数说明：后半句缩进更深，接不回来就**静默丢了**。

    files: {文件名: 内容}，只收 plugin.json / backend.py / ui/**；
           最要紧的硬约束恰恰写在第二行
    why: 为什么改
    """
    return ""


def _probe_literal(mode: Literal["fast", "slow"] = "fast") -> str:
    """同质字面量。"""
    return ""


class _FakeHub:
    """selftest 不连 aaas：门只需要一个「智能体池」的形状。

    但**会话**是纯数据，不需要连接 —— 所以那几条走的是真的 ``Link``
    （只是从不 ``start()``，因此没有后台线程、不会连任何地址）。
    这样路由测试测的就是产品代码，而不是一份会自己漂走的复刻。
    """

    def __init__(self, root: Path | None = None, runtime=None, pid: str = "pomodoro") -> None:
        self.root = Path(root or ".")          # 设置那条路由要用它落盘
        self.cfg: dict = {}
        self.rebound: list[dict] = []
        self._rt = runtime
        self._pid = pid
        self._link = None
        self.sent: list[dict] = []          # 门把话说给池子之后，池子看见了什么

    def link(self, pid: str, create: bool = False):
        """只对「本替身认领的那个程序」给出一条真 Link；从不 start()。"""
        if self._rt is None or pid != self._pid:
            return None
        if self._link is None:
            self._link = Link(self._rt, self.root, self.cfg, pid)
        return self._link

    def sessions(self, pid: str, limit: int = 50) -> dict:
        l = self.link(pid)
        return {"status": "missing"} if l is None else l.sessions(limit)

    def switch(self, pid: str, sid: str) -> dict:
        l = self.link(pid)
        return {"status": "missing"} if l is None else l.switch(sid)

    def new_session(self, pid: str, title: str = "") -> dict:
        l = self.link(pid)
        return {"status": "missing"} if l is None else l.new_session(title)

    def rename(self, pid: str, sid: str, title: str) -> dict:
        l = self.link(pid)
        return {"status": "missing"} if l is None else l.rename(sid, title)

    def drop(self, pid: str, sid: str) -> dict:
        l = self.link(pid)
        return {"status": "missing"} if l is None else l.drop(sid)

    @property
    def url(self) -> str:
        return str(self.cfg.get("url") or "")

    def rebind(self, cfg: dict) -> list[str]:
        self.cfg = dict(cfg)
        self.rebound.append(dict(cfg))
        return []

    def status(self) -> dict:
        return {}

    def ensure(self, pid: str) -> dict:
        return {"pid": pid, "status": "offline"}

    def send(self, pid: str, text: str, images=None) -> str:
        self.sent.append({"pid": pid, "text": text, "images": list(images or ())})
        return "sent"

    def cancel(self, pid: str) -> str:
        return "noop"

    def stop(self) -> None:
        pass


if __name__ == "__main__":
    sys.exit(main())
