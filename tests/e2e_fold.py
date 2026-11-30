"""真浏览器里的「折叠对话面板」—— 判的是人眼前有没有那一块，不是代码里有没有那一行。

为什么必须真跑：这一轮的三件事都只在渲染之后才存在。
  ① 折起来之后 `.chat` 到底还占不占位（`display:none` 而不是 `hidden` 属性）；
  ② 程序页面是不是真的变宽了（iframe 重排）；
  ③ 「记住」是不是真记住了（刷新一次、切个程序、再回来）。

真东西：真 Chrome（Playwright，channel=chrome）+ 真门（`agentworkspace.server.serve`）
+ 真 runtime。不 mock 任何路由：`/api/state`、`/api/p/<pid>/chat` 都是真的。

    python tests/e2e_fold.py            # 全跑
    python tests/e2e_fold.py --keep     # 失败也留着临时目录看现场
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.request import urlopen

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


# ----------------------------------------------------------------- 工作台
BACKEND = '''"""真浏览器用的示例程序。"""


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
    """造一个最小程序。

    ``ui=True`` → 有页面（`uiKind == web`，舞台是**两栏**，可折叠）；
    ``ui=False`` → 没有页面（`uiKind == none`，舞台只有对话 —— 与内置小助理
    进的是同一个 `solo` 分支）。折叠只在两栏里存在，所以这一种必须有。
    """
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "backend.py").write_text(BACKEND, encoding="utf-8")
    meta = {"title": title}
    if ui:
        (pdir / "ui").mkdir(parents=True, exist_ok=True)
        (pdir / "ui" / "index.html").write_text(UI % title, encoding="utf-8")
        meta["ui"] = "ui/index.html"
    (pdir / "plugin.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return pdir


class _Hub:
    """最小替身：门只要「有个池子」这个形状（与 e2e_pluginpkg / e2e_winhost 同构）。"""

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


def start_server(tmp: Path):
    """真 runtime + 真门。工作台在临时目录里，**不碰**仓库里那份。"""
    from agentworkspace import kernel
    from agentworkspace.server import serve

    ws = tmp / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    make_plugin(ws / "plugins" / "memo", "记事")
    make_plugin(ws / "plugins" / "chart", "图表")
    make_plugin(ws / "plugins" / "timer", "提醒", ui=False)     # solo：只有对话
    rt = kernel.Runtime(ws)
    rt.scan()
    httpd = serve(rt, _Hub(ws), ROOT / "agentworkspace" / "web", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}", ws


# ----------------------------------------------------------------- 判据小工具
def rect(page, sel: str) -> dict:
    r = page.eval_on_selector(
        sel, "e => { const b = e.getBoundingClientRect();"
                 " return {w: Math.round(b.width), h: Math.round(b.height)}; }")
    return r or {"w": 0, "h": 0}


def store(page, pid: str) -> str:
    return page.evaluate("pid => { try { return localStorage.getItem('ws.chatfold.' + pid); }"
                         " catch (e) { return '<无>'; } }", pid)


def folded(page) -> bool:
    return bool(page.evaluate("!!document.querySelector('.split.folded')"))


def trail(page) -> list:
    """把「折叠这件事在 DOM 上的样子」一次读全 —— 一条判据一条读数，省往返。"""
    return [folded(page), page.is_visible("#chatpane"), page.is_visible("#chattab"),
            page.is_visible("#gutter"),
            page.get_attribute("#foldbtn", "aria-expanded") if
            page.query_selector("#foldbtn") else None]


def main() -> int:
    keep = "--keep" in sys.argv
    tmp = Path(tempfile.mkdtemp(prefix="aw-e2e-fold-"))
    httpd, base, ws = start_server(tmp)
    print(f"真服务：{base}\n真工作台：{ws}\n")

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                          # pragma: no cover
        print(f"[跳过] 没装 playwright：{exc}")
        httpd.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
        return 0

    rc = 0
    with sync_playwright() as p:
        try:
            br = p.chromium.launch(headless=True, channel="chrome")
        except Exception as exc:                       # pragma: no cover
            print(f"[跳过] 这台机器起不了真 Chrome：{type(exc).__name__}: {exc}")
            httpd.shutdown()
            shutil.rmtree(tmp, ignore_errors=True)
            return 0
        print(f"真浏览器：{br.version}\n")
        ctx = br.new_context(viewport={"width": 1180, "height": 800}, color_scheme="dark")
        page = ctx.new_page()
        errs: list[str] = []
        page.on("pageerror", lambda e: errs.append(str(e)))

        # 深链接直接落在 memo 上（boot() 读 location.hash，与 --open 同一条路）
        page.goto(f"{base}/#p/memo", wait_until="domcontentloaded")
        page.wait_for_selector("#stage .split", timeout=20000)
        page.wait_for_timeout(800)

        # ---------------------------------------------------------- 相位一：初始
        print("== 相位一：默认是两栏，折叠按钮在位 ==")
        f, chat_v, tab_v, gut_v, aria = trail(page)
        check("默认没折叠（.split 上没有 folded）", f is False, str(f))
        check("对话面板看得见", chat_v is True)
        check("右侧那条竖窄条**不在**（没折就不该有它）", tab_v is False)
        check("中缝在（两栏可以拖）", gut_v is True)
        check("header 里那枚按钮在，且 aria-expanded=true", aria == "true", str(aria))
        w_pane0, w_chat0 = rect(page, ".pane")["w"], rect(page, "#chatpane")["w"]
        w_frame0 = rect(page, "#appframe")["w"]
        check("两栏都真有宽度（程序页 + 对话）", w_pane0 > 200 and w_chat0 >= 280,
              f"pane={w_pane0} chat={w_chat0}")
        check("这时还没有任何折叠记录（存储是空的）", store(page, "memo") in (None, "<无>"),
              str(store(page, "memo")))

        # ---------------------------------------------------------- 相位二：折
        print("\n== 相位二：点一下折起来 ==")
        page.click("#foldbtn")
        page.wait_for_timeout(250)
        f, chat_v, tab_v, gut_v, aria = trail(page)
        check("对话面板**不在眼前**了（display:none，不是被 hidden 骗过去）", chat_v is False)
        check(".split 上真的挂了 folded", f is True, str(f))
        check("右侧竖窄条出现了（折了还回得去）", tab_v is True)
        check("中缝一起收了（没有可拖的东西）", gut_v is False)
        check("按钮自己改口 aria-expanded=false", aria == "false", str(aria))
        w_pane1 = rect(page, ".pane")["w"]
        w_frame1 = rect(page, "#appframe")["w"]
        check("程序页真的变宽了（人眼前那一块大了）", w_pane1 >= w_pane0 + 200,
              f"{w_pane0} → {w_pane1}")
        check("插件 iframe 也跟着重排（不只是外壳的账）", w_frame1 >= w_frame0 + 200,
              f"{w_frame0} → {w_frame1}")
        check("折叠状态按程序落在 localStorage（ws.chatfold.memo）",
              store(page, "memo") == "1", str(store(page, "memo")))
        page.screenshot(path=str(tmp / "folded.png"))

        # ---------------------------------------------------------- 相位三：展开
        print("\n== 相位三：点竖窄条展开 ==")
        page.click("#chattab")
        page.wait_for_timeout(250)
        f, chat_v, tab_v, gut_v, aria = trail(page)
        check("对话回来了", chat_v is True)
        check("竖窄条自己让开", tab_v is False)
        check("中缝回来了（又能拖了）", gut_v is True)
        check("aria-expanded 回到 true", aria == "true", str(aria))
        w_chat1 = rect(page, "#chatpane")["w"]
        check("**折叠没有把宽度弄丢**（展开后还是原来那个宽度）",
              abs(w_chat1 - w_chat0) <= 2, f"{w_chat0} → {w_chat1}")
        check("展开也写回存储（'0'，不是删掉）", store(page, "memo") == "0",
              str(store(page, "memo")))

        # ---------------------------------------------------------- 相位四：草稿
        print("\n== 相位四：折一下，草稿不许丢 ==")
        page.fill("#ta", "这段话还没发出去")
        page.keyboard.press("Control+Backslash")          # 键盘路：Ctrl+\
        page.wait_for_timeout(250)
        check("Ctrl+\\ 也能折起来", folded(page) is True)
        check("折起来时焦点不在被藏起来的子树里（否则 Tab 会从看不见的地方走）",
              page.evaluate("document.activeElement && document.activeElement.id") == "chattab",
              str(page.evaluate("document.activeElement && document.activeElement.id")))
        page.keyboard.press("Control+Backslash")
        page.wait_for_timeout(250)
        check("再按一次就展开", folded(page) is False)
        check("**草稿还在**（折叠只是藏起来，没重建那棵子树）",
              page.eval_on_selector("#ta", "e => e.value") == "这段话还没发出去",
              repr(page.eval_on_selector("#ta", "e => e.value")))
        # 键盘展开之后焦点该落在 header 那枚按钮上（刚从 tab 上按的 Enter）
        page.click("#foldbtn")
        page.wait_for_timeout(200)
        page.focus("#chattab")
        page.keyboard.press("Enter")
        page.wait_for_timeout(250)
        check("从竖窄条上按 Enter 展开后，焦点落在按钮上（不是掉进 body）",
              page.evaluate("document.activeElement && document.activeElement.id") == "foldbtn",
              str(page.evaluate("document.activeElement && document.activeElement.id")))

        # ---------------------------------------------------------- 相位五：刷新
        print("\n== 相位五：记住 —— 刷新一次 ==")
        page.click("#foldbtn")
        page.wait_for_timeout(200)
        check("折起来（准备刷新）", folded(page) is True)
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#stage .split", timeout=20000)
        page.wait_for_timeout(900)
        f, chat_v, tab_v, gut_v, aria = trail(page)
        check("**刷新之后还是折着的**（这就是「记住」）", f is True, str(f))
        check("刷新之后对话面板仍不在眼前", chat_v is False)
        check("刷新之后 aria-expanded 也是 false（状态是重建的，不是碰巧）",
              aria == "false", str(aria))
        check("刷新之后竖窄条在（还能展开）", tab_v is True)

        # ---------------------------------------------------------- 相位六：按程序分开
        print("\n== 相位六：按程序分开记（不互相连坐） ==")
        page.click('button.rbtn[data-pid="chart"]')
        page.wait_for_timeout(900)
        check("切到另一个程序：它是**展开**的（没被上一个程序连坐）",
              folded(page) is False, str(trail(page)))
        check("chart 页有它自己的 iframe",
              page.evaluate("(document.querySelector('#appframe')||{}).src||''")
              .endswith("/plugin/chart/"),
              page.evaluate("(document.querySelector('#appframe')||{}).src||''"))
        page.click("#foldbtn")
        page.wait_for_timeout(250)
        check("在 chart 上也折得起来", folded(page) is True)
        check("两个程序各记各的（memo=1 / chart=1，但互不依赖）",
              store(page, "memo") == "1" and store(page, "chart") == "1",
              f"memo={store(page, 'memo')} chart={store(page, 'chart')}")
        page.click('button.rbtn[data-pid="memo"]')
        page.wait_for_timeout(800)
        check("切回 memo：它记着的还是「折着」", folded(page) is True, str(trail(page)))

        # ---------------------------------------------------------- 相位七：solo
        print("\n== 相位七：单栏布局（小助理那种）没有折叠这件事 ==")
        # 用没有页面的程序走这条：`solo` 的判据是「assistant 或 uiKind==none」，
        # 两条进的是同一个分支 —— 不必真去装一个内置小助理。
        page.click('button.rbtn[data-pid="timer"]')
        page.wait_for_timeout(800)
        check("solo 布局里没有折叠按钮",
              page.query_selector("#foldbtn") is None)
        check("也没有那条竖窄条（对话就是整个舞台，折起来就什么都不剩）",
              page.query_selector("#chattab") is None)
        check("对话面板在，而且几乎占满舞台",
              page.is_visible("#chatpane") and rect(page, "#chatpane")["w"] > 700,
              str(rect(page, "#chatpane")))
        page.keyboard.press("Control+Backslash")
        page.wait_for_timeout(200)
        check("在 solo 里按 Ctrl+\\ 不响（没有这件事，不是「折了一下又弹回来」）",
              page.query_selector(".split.solo") is not None
              and folded(page) is False)

        # ---------------------------------------------------------- 相位八：缩放
        print("\n== 相位八：折叠态经得起窗口缩放 ==")
        page.click('button.rbtn[data-pid="memo"]')
        page.wait_for_timeout(700)
        check("回到 memo：仍折着", folded(page) is True)
        page.set_viewport_size({"width": 900, "height": 700})
        page.wait_for_timeout(400)
        check("窗口缩小之后没有自己弹开（resize 复算跳过了折叠态）",
              folded(page) is True, str(trail(page)))
        page.set_viewport_size({"width": 1180, "height": 800})
        page.wait_for_timeout(300)
        page.click("#chattab")
        page.wait_for_timeout(300)
        w_chat2 = rect(page, "#chatpane")["w"]
        check("缩放一轮再展开，对话宽度仍是那个宽度（没有被夹坏）",
              abs(w_chat2 - w_chat0) <= 2, f"{w_chat0} → {w_chat2}")
        page.screenshot(path=str(tmp / "unfolded.png"))

        check("整场没有 JS 报错（页面上一个异常都没冒出来）", not errs, str(errs[:3]))
        ctx.close()
        br.close()

    httpd.shutdown()
    print(f"\n截图：{tmp / 'folded.png'} / {tmp / 'unfolded.png'}")
    print(f"\n== 结果：{ok} 通过 / {fail} 失败 ==")
    rc = 0 if fail == 0 else 1
    if keep or fail:
        print(f"现场留着：{tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
    return rc


if __name__ == "__main__":
    time.sleep(0)          # 让 lint 闭嘴（无意义，但这一行不许有副作用）
    sys.exit(main())
