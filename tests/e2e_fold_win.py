"""「折叠」在**真 WebView2 窗口**里 —— 而且**重启之后还记得**。

为什么必须单独一份（浏览器那份 `tests/e2e_fold.py` 不够）：

  1. 「记住」在浏览器里只验到 `localStorage` 有值 + 刷新一次还在 ——
     刷新不换 profile。而人在桌面上用的时候，关掉窗口再打开是**换了一个进程**：
     localStorage 到底落在哪、下次还读不读得回来，只有真壳能回答。
  2. pywebview 的 WebView2 后端只有在 `private_mode=False` + `storage_path`
     都给了的情况下才用固定 profile（`shell.py` / `main.py` 给的是 `ws/.shell`）。
     这一条如果坏了，症状恰好是「折叠记不住」—— 而它在 Chrome 里永远重现不出来。
  3. 真壳里的窗口是 1180×800 的**真**窗口：竖窄条（30px）到底看不看得见、
     有没有被别的元素压住，只有真窗口 + 真引擎说了算。

做法：同一个工作台、**同一个端口**、**同一个 storage 目录**，起三轮：
第一轮折起来 → 关掉进程 → 第二轮开窗问「现在折着吗」→ 展开 → 第三轮问一次。

    python tests/e2e_fold_win.py          # 全跑（约 90s）
    python tests/e2e_fold_win.py --keep   # 失败也留着现场看
"""
from __future__ import annotations

import json
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ok = fail = 0


def check(name: str, cond, detail: str = "") -> bool:
    global ok, fail
    if cond:
        ok += 1
        print(f"  [ok]   {name}")
    else:
        fail += 1
        print(f"  [FAIL] {name}")
        if detail:
            print(f"         ↳ {detail}")
    return bool(cond)


BACKEND = '''"""示例程序。"""


def ping() -> str:
    """应一声。

    Returns:
        一句话
    """
    return "在"
'''

UI = """<!doctype html><html><head><meta charset="utf-8"></head>
<body style="margin:0;background:#123"><h1 style="color:#fff">%s</h1></body></html>"""


def make_plugin(pdir: Path, title: str, *, ui: bool = True) -> Path:
    """造一个最小程序（与 tests/e2e_fold.py 同构）。"""
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "backend.py").write_text(BACKEND, encoding="utf-8")
    meta = {"title": title}
    if ui:
        (pdir / "ui").mkdir(parents=True, exist_ok=True)
        (pdir / "ui" / "index.html").write_text(UI % title, encoding="utf-8")
        meta["ui"] = "ui/index.html"
    (pdir / "plugin.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return pdir


class Hub:
    """最小替身：门需要的只是「有个池子」这个形状。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.url = ""

    def ensure(self, pid: str) -> dict:
        return {"ok": True}

    def status(self) -> dict:
        return {}

    def sessions(self, pid: str, limit: int = 50) -> dict:
        return {}

    def send(self, pid: str, text: str, images=None) -> str:
        return ""

    def cancel(self, pid: str) -> str:
        return ""

    def rebind(self, cfg: dict) -> list:
        return []


def free_port() -> int:
    """要一个当前空闲的端口。**三轮之间用同一个** —— 换端口等于换 origin。"""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def build_ws(tmp: Path) -> Path:
    ws = tmp / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    make_plugin(ws / "plugins" / "memo", "记事")
    return ws


def start_server(ws: Path, port: int):
    """真 runtime + 真门，端口**给定**（不是 0）：localStorage 按 origin 分家。"""
    from agentworkspace import kernel
    from agentworkspace.server import serve

    rt = kernel.Runtime(ws)
    rt.scan()
    httpd = serve(rt, Hub(ws), ROOT / "agentworkspace" / "web", port=port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


class Round:
    """一次「开窗 → 接上 CDP → 该问的都问完 → 让它自己关」。

    为什么要有这个类：Playwright 的 sync API 一个进程里**只能有一个活的实例**，
    而这条测试要开三次窗。第一版每轮都 `sync_playwright().start()` 却不 stop，
    第二轮就撞上 `It looks like you are using Playwright Sync API inside the
    asyncio loop` —— 那句话听起来像「你用错了 API」，真相是「上一轮没关」。
    """

    def __init__(self, url: str, workdir: Path, storage: Path, timeout: float = 45) -> None:
        self.url, self.workdir, self.storage, self.timeout = url, workdir, storage, timeout
        self.b = None
        self.pw = None
        self.br = None
        self.page = None
        self.errors: list[str] = []
        self.polite = False

    def open(self) -> "Round":
        from agentworkspace import winhost
        from playwright.sync_api import sync_playwright

        self.cdp = free_port()                    # 端口由**调用方**挑（Bridge 不回报它）
        self.b = winhost.open_window(self.url, cdp=self.cdp, workdir=self.workdir,
                                     storage=self.storage, timeout=self.timeout)
        if not self.b.ok:
            return self
        self.pw = sync_playwright().start()
        self.br = self.pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.cdp}")
        pages = [pg for c in self.br.contexts for pg in c.pages if "/#p/memo" in pg.url]
        self.page = (pages or [pg for c in self.br.contexts for pg in c.pages])[0]
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.wait_for_selector("#stage .split", timeout=25000)
        self.page.wait_for_timeout(900)
        return self

    def shut(self) -> None:
        for closer in (lambda: self.br.close(), lambda: self.pw.stop()):
            try:
                closer()
            except Exception:
                pass
        if self.b is not None:
            self.polite = self.b.close()

    def folded(self) -> bool:
        return bool(self.page.evaluate("!!document.querySelector('.split.folded')"))


def main() -> int:
    keep = "--keep" in sys.argv
    from agentworkspace import winhost

    tmp = Path(tempfile.mkdtemp(prefix="aw-e2e-foldwin-"))
    ws = build_ws(tmp)
    port = free_port()
    storage = ws / ".shell"                     # 产品用的就是它（main.py: storage=ws/".shell"）

    print("== 判据：这台机器上，窗口能落到哪张桌子上 ==")
    p = winhost.probe()
    print(f"  {p['verdict']} —— {p['advice']}")
    check("probe 有结论（interactive / bridge / none）",
          p["verdict"] in ("interactive", "bridge", "none"), json.dumps(p, ensure_ascii=False)[:200])
    if p["verdict"] == "none":                  # pragma: no cover
        print("[跳过] 这台机器上放不出真窗口（连会话桥都过不去）。")
        shutil.rmtree(tmp, ignore_errors=True)
        return 0

    # ------------------------------------------------------------ 第一轮
    print("\n== 第一轮：真窗口里折起来 ==")
    httpd, base = start_server(ws, port)
    url = f"{base}/#p/memo"
    print(f"  门：{base}  工作台：{ws}  端口：{port}")
    r1 = Round(url, tmp / "win1", storage).open()
    if not check("第一轮窗口起来了（握手 ok）", r1.b.ok, f"{r1.b.status} / {r1.b.why}\n{r1.b.tail()}"):
        r1.shut()
        httpd.shutdown()
        httpd.server_close()
        if keep:
            print(f"现场留着：{tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
        return 1
    try:
        ua = r1.page.evaluate("navigator.userAgent")
        check("引擎是真 WebView2（UA 里有 Edg/）", "Edg/" in ua, ua[:120])
        check("真壳里也是两栏（对话面板在眼前）",
              r1.page.is_visible("#chatpane") is True
              and r1.page.evaluate("!!document.querySelector('#foldbtn')"), "")
        check("真壳里一开始没折叠", r1.folded() is False, "")
        r1.page.click("#foldbtn")
        r1.page.wait_for_timeout(400)
        check("点一下真折起来了（对话面板不在眼前）",
              r1.page.is_visible("#chatpane") is False, "")
        check("竖窄条在真壳里**看得见**（30px 没被压住）",
              r1.page.is_visible("#chattab") is True, "")
        w = r1.page.eval_on_selector(
            "#chattab", "e => Math.round(e.getBoundingClientRect().width)")
        check("竖窄条宽 30px（不是 0，也不是被挤没）", w == 30, str(w))
        pw_ = r1.page.eval_on_selector(".pane", "e => Math.round(e.getBoundingClientRect().width)")
        check("折起来时程序页真的占满（面板让开了）", pw_ >= 900, str(pw_))
        store = r1.page.evaluate("localStorage.getItem('ws.chatfold.memo')")
        check("折叠状态写进了这个 profile 的 localStorage", store == "1", repr(store))
        shot = tmp / "win1" / "folded-real.png"
        r1.page.screenshot(path=str(shot))
        print(f"  截图：{shot}")
        check("真窗口里没有 JS 报错", not r1.errors, "; ".join(r1.errors)[:300])
    finally:
        r1.shut()
    check("第一轮是「它自己关的」（不是被杀的）", r1.polite, "被 TerminateProcess 了")
    time.sleep(0.6)
    check("第一轮进程真的退了（没留孤儿窗口）", winhost.alive(r1.b.pid) is False,
          f"pid={r1.b.pid} alive={winhost.alive(r1.b.pid)}")
    httpd.shutdown()
    httpd.server_close()          # shutdown() 只停循环，监听套接字得单独关
    time.sleep(0.4)

    prof = [q.name for q in storage.iterdir()] if storage.is_dir() else []
    print(f"  profile 目录 {storage}：{len(prof)} 项 {prof[:6]}")
    check("storage 目录里真有东西（说明用的是**固定** profile，不是临时目录）",
          bool(prof), str(storage))

    # ------------------------------------------------------------ 第二轮
    print("\n== 第二轮：整个进程关掉重开，问它「现在折着吗」 ==")
    httpd2, base2 = start_server(ws, port)
    check("第二次起门还是同一个端口（换了端口就是换了 origin，那不是「记住」）",
          base2 == base, f"{base} → {base2}")
    r2 = Round(url, tmp / "win2", storage).open()
    try:
        if not check("第二轮窗口起来了", r2.b.ok, f"{r2.b.status} / {r2.b.why}\n{r2.b.tail()}"):
            return 1
        check("**重启之后还是折着的**（这一条才是「记住」）", r2.folded() is True, "")
        check("重启之后对话面板仍不在眼前（不是只剩一个类名）",
              r2.page.is_visible("#chatpane") is False, "")
        check("重启之后竖窄条仍在（还回得去）",
              r2.page.is_visible("#chattab") is True, "")
        got = r2.page.evaluate("localStorage.getItem('ws.chatfold.memo')")
        check("重启之后读得回那个值（'1'）", got == "1", repr(got))
        check("重启之后 aria-expanded 也是 false（状态是重建的）",
              r2.page.get_attribute("#foldbtn", "aria-expanded") == "false",
              str(r2.page.get_attribute("#foldbtn", "aria-expanded")))
        r2.page.click("#chattab")
        r2.page.wait_for_timeout(400)
        check("点竖窄条还能展开", r2.page.is_visible("#chatpane") is True, "")
        check("展开也写回存储（'0'）",
              r2.page.evaluate("localStorage.getItem('ws.chatfold.memo')") == "0", "")
        # ---- 工具卡：默认收起、点开才展开（第56轮）
        # 走的是页面里那个 on(ev) —— 与 SSE 送到的是同一个入口，不是测试摆的姿势。
        r2.page.evaluate("""() => {
          const pid = S.pid;
          on({type:'turn.started', pid, data:{turnId:'w1'}});
          on({type:'call.ready', pid, data:{name:'write', callId:'wc1'}});
          on({type:'call.result', pid, data:{status:'ok', callId:'wc1', text:'{"ok":1}'}});
          on({type:'call.ready', pid, data:{name:'read', callId:'wc2'}});
          on({type:'call.result', pid, data:{status:'error', callId:'wc2', text:'EACCES 拒绝访问'}});
          on({type:'turn.completed', pid, data:{status:'completed', turnId:'w1', text:'好'}});
        }""")
        r2.page.wait_for_timeout(400)

        def tg2():
            return r2.page.evaluate("""() => {
              const g = document.querySelector('.tgroup');
              if (!g) return null;
              const list = g.querySelector('.tlist'), head = g.querySelector('.tgh');
              const rows = [...g.querySelectorAll('.tool')];
              const shown = (e) => !!e && getComputedStyle(e).display !== 'none'
                                && e.getBoundingClientRect().height > 0;
              return {
                open: g.classList.contains('open'), listShown: shown(list),
                listH: Math.round(list.getBoundingClientRect().height),
                headH: Math.round(head.getBoundingClientRect().height),
                rows: rows.length, aria: head.getAttribute('aria-expanded'),
                text: (head.textContent || '').replace(/\s+/g, ' ').trim(),
              };
            }""")

        t0 = tg2()
        check("真窗口里工具组**默认收起**（列表不可见，不是「看不见但占着位置」）",
              t0 and t0["open"] is False and t0["listShown"] is False
              and t0["listH"] == 0 and t0["headH"] <= 30, str(t0))
        check("真窗口里组头说人话：两行字（次数 + 状态）",
              t0 and "次工具调用" in t0["text"] and t0["rows"] == 2, str(t0))
        # 一条失败的调用：收起来时组头必须说「有失败」，不许说「完成」
        check("真窗口里一条失败 → 组头写「有失败」（收起时这行字就是全部信号）",
              t0 and "有失败" in t0["text"] and "完成" not in t0["text"],
              str(t0 and t0["text"]))
        check("真窗口里 aria-expanded=false", t0 and t0["aria"] == "false", str(t0))

        r2.page.click(".tgh")
        r2.page.wait_for_timeout(300)
        t1 = tg2()
        check("真窗口里点一下列表真出来（有高度、两行都在），aria 跟着翻",
              t1 and t1["listShown"] is True and t1["listH"] > 0
              and t1["aria"] == "true", str(t1))
        r2.page.click(".tool .th")
        r2.page.wait_for_timeout(300)
        t2 = r2.page.evaluate("""() => {
          const t = document.querySelector('.tool');
          const r = t.querySelector('.r');
          return {open: t.classList.contains('open'),
                  shown: !!r && getComputedStyle(r).display !== 'none'
                          && r.getBoundingClientRect().height > 0,
                  text: r ? (r.textContent || '').trim() : ''};
        }""")
        check("真窗口里再点单项：那一次的返回正文真的出来了",
              t2 and t2["open"] is True and t2["shown"] is True and t2["text"], str(t2))
        shot2 = tmp / "win2" / "tools-real.png"
        r2.page.screenshot(path=str(shot2))
        print(f"  截图：{shot2}")

        check("第二轮也没有 JS 报错", not r2.errors, "; ".join(r2.errors)[:300])
    finally:
        r2.shut()
    check("第二轮进程也退了", winhost.alive(r2.b.pid) is False, f"pid={r2.b.pid}")
    httpd2.shutdown()
    httpd2.server_close()
    time.sleep(0.4)

    # ------------------------------------------------------------ 第三轮
    print("\n== 第三轮：记住的是**当下那个状态**，不是「折过一次就永远折」 ==")
    httpd3, base3 = start_server(ws, port)
    r3 = Round(url, tmp / "win3", storage).open()
    try:
        if check("第三轮窗口起来了", r3.b.ok, f"{r3.b.status} / {r3.b.why}"):
            check("第二轮里展开过 → 第三次开窗是**展开**的", r3.folded() is False, "")
            check("对话面板在眼前", r3.page.is_visible("#chatpane") is True, "")
            check("第三轮也没有 JS 报错", not r3.errors, "; ".join(r3.errors)[:300])
    finally:
        r3.shut()
    httpd3.shutdown()
    httpd3.server_close()

    print(f"\n== 结果：{ok} 通过 / {fail} 失败 ==")
    if keep or fail:
        print(f"现场留着：{tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
