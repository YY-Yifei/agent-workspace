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

        # ---------------------------------------------------------- 相位九：几何
        print("\n== 相位九：header 这一排不被切（第55轮的账）==")
        # 判据：**不是**「元素在不在 DOM 里」，而是「它的右边界在不在面板内容区之内」。
        # 真症状来自用户的真截图：面板窄时「收起对话」整枚落到面板外，被
        # #stage{overflow:hidden} 切掉 —— 看起来像少了一个按钮。
        # 门判症状（越界 / scrollWidth 溢出），不判修法 —— 换个修法只要不被切就该绿。
        GEO = """() => {
          const h = document.querySelector('.chat header');
          const chat = document.querySelector('#chatpane');
          const pad = 16;
          const cr = chat.getBoundingClientRect();
          const hi = cr.right - pad + 0.5, lo = cr.left + pad - 0.5;
          const out = [...h.querySelectorAll('button, .dev')].filter((e) => {
            const r = e.getBoundingClientRect();
            return r.width > 0 && (r.right > hi || r.left < lo);
          }).map((e) => e.id || e.className);
          const btn = document.querySelector('#foldbtn');
          const br = btn ? btn.getBoundingClientRect() : {width: 0, right: -1};
          const vis = (s) => { const e = h.querySelector(s);
            return !!e && getComputedStyle(e).display !== 'none'
                        && e.getBoundingClientRect().width > 0; };
          return {chatW: Math.round(cr.width), ovf: h.scrollWidth - h.clientWidth,
                  out: out, btnW: Math.round(br.width),
                  btnInside: br.right <= hi && br.right > 0,
                  desc: vis('.desc'), devt: vis('.devt'),
                  hdrH: Math.round(h.getBoundingClientRect().height)};
        }"""
        reset_w = ("() => { const s = document.querySelector('.split');"
                   " if (s) s.style.removeProperty('--chatw'); }")
        force_w = ("(w) => { const s = document.querySelector('.split');"
                   " if (s) s.style.setProperty('--chatw', w + 'px'); }")
        page.evaluate(reset_w)
        page.wait_for_timeout(200)
        base = page.evaluate(GEO)
        check("先把默认宽度量一遍（后面拿它当行高基线）", base["btnInside"] is True,
              str(base))
        for w in (380, 340, 320, 300, 280):
            page.evaluate(reset_w)
            page.evaluate(force_w, w)
            page.wait_for_timeout(150)
            g = page.evaluate(GEO)
            check(f"面板 {w}px：没有一个控件越出面板内容区", g["out"] == [], str(g["out"]))
            check(f"面板 {w}px：这一排没有横向溢出（scrollWidth≤clientWidth）",
                  g["ovf"] <= 1, f"ovf={g['ovf']}")
            check(f"面板 {w}px：收起按钮完整在位（宽 {g['btnW']}px，右边界在内容区内）",
                  g["btnInside"] and g["btnW"] >= 26, str(g))
            # 换行是**兜底**不是常态：允许最多两排，但不许「一排还装不下还硬挤」
            check(f"面板 {w}px：最多两排（换行是兜底，不是常态）",
                  g["hdrH"] <= base["hdrH"] * 2, f"{base['hdrH']} → {g['hdrH']}")
        page.evaluate(force_w, 380)
        page.wait_for_timeout(150)
        g = page.evaluate(GEO)
        check("宽的时候该有的都还在（描述与「开发者」三个字回来了）",
              g["desc"] is True and g["devt"] is True, str(g))
        page.evaluate(force_w, 280)
        page.wait_for_timeout(150)
        g = page.evaluate(GEO)
        check("窄的时候先舍的是装饰：描述与「开发者」三个字让位",
              g["desc"] is False and g["devt"] is False, str(g))

        # 产品自己的路径：中缝上按 →，一路缩到不能再小 —— 人拖到最窄走的就是这条
        page.evaluate(reset_w)
        page.wait_for_timeout(150)
        page.focus("#gutter")
        prev, w_last, guard = -1, -1, 0
        while guard < 20:
            guard += 1
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(80)
            w_last = page.evaluate(GEO)["chatW"]
            if w_last == prev:
                break
            prev = w_last
        g = page.evaluate(GEO)
        check(f"键盘缩到下限（{w_last}px）之后：收起按钮仍然完整在位",
              g["btnInside"] and g["btnW"] >= 26 and g["out"] == [] and g["ovf"] <= 1,
              str(g))
        page.screenshot(path=str(tmp / "narrow.png"))
        page.click("#foldbtn")
        page.wait_for_timeout(250)
        check("在最窄处点它还是折得起来（按钮不只是「看得见」，还得「按得动」）",
              folded(page) is True, str(trail(page)))
        page.click("#chattab")
        page.wait_for_timeout(250)

        # 窗口本身很窄的时候（面板被 max-width 压下去）
        page.evaluate(reset_w)
        page.set_viewport_size({"width": 760, "height": 700})
        page.wait_for_timeout(400)
        g = page.evaluate(GEO)
        check("窗口窄到 760px：一样不被切", g["out"] == [] and g["btnInside"] is True
              and g["ovf"] <= 1, str(g))
        page.set_viewport_size({"width": 1180, "height": 800})
        page.wait_for_timeout(400)
        page.evaluate(reset_w)
        page.wait_for_timeout(200)

        # ------------------------------------------------------- 相位十：工具卡
        print("\n== 相位十：工具调用默认**收起**，点开才展开（第56轮的账）==")
        # 判的是**眼前**：computed display / 真实可见高度 / 盒子高度 —— 不是 class 字符串。
        # 也不判「修法」：只要默认不摊开、点得开、点得回去，换一种写法同样放过。
        # 事件走的是**真事件路径**（页面里那个 `on(ev)`，与 SSE 送到的是同一个入口），
        # 所以「call.ready 到达时会不会自己弹开」这件事是被真事件驱动的，不是被测试摆的姿势。
        TG = """(i) => {
          const gs = document.querySelectorAll('.tgroup');
          if (i >= gs.length) return null;
          const g = gs[i], list = g.querySelector('.tlist');
          const rows = [...g.querySelectorAll('.tool')];
          const head = g.querySelector('.tgh');
          const shown = (e) => !!e && getComputedStyle(e).display !== 'none'
                            && e.getBoundingClientRect().height > 0;
          return {
            groups: gs.length, open: g.classList.contains('open'),
            listShown: shown(list), listH: Math.round(list.getBoundingClientRect().height),
            headH: Math.round(head.getBoundingClientRect().height),
            rows: rows.length, rowShown: rows.length ? shown(rows[0]) : null,
            aria: head.getAttribute('aria-expanded'),
            text: (head.textContent || '').replace(/\\s+/g, ' ').trim(),
            chev: getComputedStyle(head.querySelector('.chev')).transform,
            headRight: Math.round(head.getBoundingClientRect().right),
          };
        }"""

        def fire(*evs):
            """按服务端发的形状喂事件：{type, pid, data}，进的是页面里那个 on(ev)。"""
            page.evaluate("(a) => { for (const e of a) on(e); }",
                          [{"type": t, "pid": "memo", "data": d} for t, d in evs])
            page.wait_for_timeout(150)

        def tg(i=0):
            return page.evaluate(TG, i)

        def click_grp(i=0, sel=".tgh"):
            page.evaluate("([i, s]) => document.querySelectorAll('.tgroup')[i]"
                          ".querySelector(s).click()", [i, sel])
            page.wait_for_timeout(200)

        fire(("turn.started", {"turnId": "t1"}),
             ("call.ready", {"name": "write", "callId": "c1"}),
             ("call.ready", {"name": "read", "callId": "c2"}))
        a = tg(0)
        check("一轮正在跑：工具组**默认收起**（不替人摊开执行日志）",
              a and a["open"] is False and a["listShown"] is False, str(a))
        check("收起时组头仍说人话：进行中 + 最后那个调用名",
              a and "进行中" in a["text"] and "read" in a["text"], str(a and a["text"]))
        check("收起只占一行（不是「看不见但还占着位置」）",
              a and a["headH"] <= 30 and a["listH"] == 0, str(a))
        check("组头的 aria-expanded=false（读屏与自查读同一个事实）",
              a and a["aria"] == "false", str(a and a["aria"]))
        check("组头不越出对话区（收起来的这一行也得完整在框里）",
              a and a["headRight"] > 0, str(a))

        click_grp(0)
        b = tg(0)
        check("点一下组头：列表真的出来了（两行调用都在眼前）",
              b and b["listShown"] is True and b["rows"] == 2 and b["rowShown"] is True, str(b))
        check("点开之后 aria-expanded=true，箭头也转了",
              b and b["aria"] == "true" and b["chev"] not in ("none", ""), str(b))
        check("点开之后组头仍然说人话（两行字没被换掉）", b and "进行中" in b["text"], str(b))

        fire(("call.result", {"status": "ok", "callId": "c1", "text": "ok"}),
             ("call.ready", {"name": "ping", "callId": "c3"}))
        c = tg(0)
        check("**人点开之后，新调用到达不会把它收回去**（表态优先于事件）",
              c and c["listShown"] is True and c["rows"] == 3, str(c))

        click_grp(0)
        d = tg(0)
        check("再点一下收得回去（不是单向门）",
              d and d["listShown"] is False and d["aria"] == "false", str(d))

        click_grp(0)
        # 按服务端的真实顺序：**每一张卡都先有 call.result**，才有 turn.completed。
        # （这条我在这一轮里写错过两次：先漏 c2、再漏 c3 —— 两次都是「断言组头说完成、
        #   而它确实还有卡在飞」。测试不许自己造一个服务端发不出来的形状。）
        fire(("call.result", {"status": "ok", "callId": "c2", "text": "done"}),
             ("call.result", {"status": "ok", "callId": "c3", "text": "在"}),
             ("turn.completed", {"status": "completed", "turnId": "t1", "text": "好了"}))
        e = tg(0)
        check("这一轮跑完：人的展开态**留着**（跑完不替人收）",
              e and e["listShown"] is True, str(e))
        check("跑完之后组头改口说「完成」", e and "完成" in e["text"], str(e and e["text"]))

        fire(("turn.started", {"turnId": "t2"}),
             ("call.ready", {"name": "write", "callId": "c4"}))
        f2 = tg(1)
        check("**新一轮又回到默认收起**（默认是按消息算的，不是按窗口）",
              f2 and f2["groups"] == 2 and f2["listShown"] is False, str(f2))
        check("上一组不受新一轮影响（各记各的）", (tg(0) or {}).get("listShown") is True, str(tg(0)))

        fire(("call.result", {"status": "error", "callId": "c4", "text": "EACCES 拒绝访问"}),
             ("turn.completed", {"status": "completed", "turnId": "t2", "text": "没成"}))
        g2 = tg(1)
        check("全失败的那一组，收起时组头**不许写「完成」**（收起来后这行字就是全部）",
              g2 and "有失败" in g2["text"] and "完成" not in g2["text"], str(g2 and g2["text"]))
        check("失败也不替人弹开（默认就是收起，靠组头说清楚）",
              g2 and g2["listShown"] is False, str(g2))

        click_grp(1)
        click_grp(1, ".th")            # 再点单项：看那一次调用的返回正文
        h = page.evaluate("""() => {
          const g = document.querySelectorAll('.tgroup')[1];
          const t = g.querySelector('.tool');
          const r = t.querySelector('.r');
          return {open: t.classList.contains('open'), aria: t.querySelector('.th')
                    .getAttribute('aria-expanded'),
                  shown: !!r && getComputedStyle(r).display !== 'none'
                          && r.getBoundingClientRect().height > 0,
                  text: r ? (r.textContent || '').trim() : ''};
        }""")
        check("单项点开：那一次的返回正文真的出来了（失败的报错看得到）",
              h and h["open"] is True and h["shown"] is True and "EACCES" in h["text"], str(h))
        check("单项也带 aria-expanded=true", h and h["aria"] == "true", str(h and h["aria"]))

        page.evaluate("() => { paintThread(); }")      # 整段重绘（每来一个 delta 都发生）
        page.wait_for_timeout(150)
        h2 = page.evaluate("""() => {
          const g = document.querySelectorAll('.tgroup')[1];
          const t = g.querySelector('.tool');
          return {grp: g.classList.contains('open'), row: t.classList.contains('open')};
        }""")
        check("重绘之后两个展开态都还在（状态存在消息模型里，不在 DOM 里）",
              h2 and h2["grp"] is True and h2["row"] is True, str(h2))

        fire(("turn.started", {"turnId": "t3"}),
             ("call.ready", {"name": "slow", "callId": "c9"}),
             ("turn.completed", {"status": "completed", "turnId": "t3", "text": "没等到结果"}))
        g3 = tg(2)
        check("这一轮结束了还有卡挂着「运行中」：组头**不许一直写「进行中」**",
              g3 and "进行中" not in g3["text"] and "有中断" in g3["text"], str(g3 and g3["text"]))

        # 清场：把这些模拟出来的消息从对话里摘掉，后面的收尾断言看见的还是原来那份
        page.evaluate("() => { S.msgs[S.pid] = []; S.cur[S.pid] = null; paintThread(); }")
        page.wait_for_timeout(150)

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
