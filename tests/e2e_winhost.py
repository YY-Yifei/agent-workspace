"""真 **WebView2 窗口**的端到端验收 —— 判的是那个窗口，不是那行代码。

为什么必须单独一份：`selftest` 能验「选会话 / 拼 argv / 解析握手」这些纯逻辑，
但它验不了下面这几件事，而它们恰好是这一轮要解决的问题：

  1. 窗口到底开在**哪张桌子**上（会话号、窗口站、WSF_VISIBLE）—— 只有真起来才知道；
  2. 真引擎渲染出来的样子（UA 是不是 `Edg/`、CSS 生没生效、字能不能选中）；
  3. 页面里那套东西（宿主 + 插件 iframe + aw.css + 主题）在真窗口里是不是也对；
  4. **产品路径**（`python -m agentworkspace.main`）是不是真的走了桥，
     以及父进程被 kill 之后，人的桌上会不会留下一个关不掉的窗口。

两台真东西：真 WebView2（pywebview 6.2 + WebView2 Runtime 158）+ 真服务器 + 真 runtime。
不 mock 任何路由、不用 Chrome 假装 —— 换引擎等于验另一台机器。

    python tests/e2e_winhost.py            # 全跑（相位一 ~20s，相位二 ~40s）
    python tests/e2e_winhost.py --quick    # 只跑相位一
    python tests/e2e_winhost.py --keep     # 失败也把临时目录留着看现场
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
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
        print(f"  [FAIL] {name}" + (f" —— {detail}" if detail else ""))
    return bool(cond)


# 引了 aw.css + aw.js 的插件页：这一轮验的正是这份契约在真窗口里成不成立
PLUGIN_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<link rel="stylesheet" href="/aw.css">
<script src="/aw.js"></script>
<style>
  /* 作者自己的控件：颜色**全部**来自 --aw-*，所以宿主换色它也跟着换 */
  .card{margin:16px;padding:14px;border:1px solid var(--aw-line);
        border-radius:12px;background:var(--aw-panel);color:var(--aw-ink)}
  .tall{height:1400px}
</style></head>
<body><h2>真窗口里的插件页</h2>
<div class="card" id="card">这块卡片的颜色应当来自宿主的令牌。</div>
<div class="tall" id="tall"></div>
</body></html>"""

# 走 @layer 里的规则：@layer **不会**把规则摊到顶层 cssRules，
# 只扫一层会得出「没有这条规则」—— 那是探针的错，不是产品的（第 53 轮第一次跑就这么红的）。
SCROLLBAR_JS = """(() => {
  const hit = [];
  const walk = (rules) => {
    for (const r of rules || []) {
      if (r.selectorText && r.selectorText.includes('::-webkit-scrollbar')
          && r.cssText.includes('--aw-sb')) hit.push(r.cssText.slice(0, 64));
      if (r.cssRules) walk(r.cssRules);
    }
  };
  for (const s of document.styleSheets) {
    let rules; try { rules = s.cssRules } catch (e) { continue }
    walk(rules);
  }
  return hit.join(' | ');
})()"""


class Hub:
    """最小替身：门需要的只是「有个池子」这个形状（与 tests/e2e_pluginpkg.py 同构）。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        # **不能是空串**：`POST /api/settings` 会校验地址，空串被 400 挡住，
        # 于是「保存」没落地，而界面上看起来只是「插件页不跟主题」——
        # 这正是第 50 轮记过的那个坑，第 53 轮又踩了一遍。
        self.url = "ws://localhost:8888/"

    def ensure(self, pid: str) -> dict:
        return {"pid": pid, "status": "offline"}

    def status(self) -> dict:
        return {}

    def sessions(self, pid: str, limit: int = 50) -> dict:
        return {"status": "missing"}

    def send(self, pid: str, text: str, images=None) -> str:
        return "sent"

    def cancel(self, pid: str) -> str:
        return "noop"

    def rebind(self, cfg: dict) -> list[str]:
        return []


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server(ws: Path):
    """真 runtime + 真门（临时工作台，不碰仓库里那份）。"""
    from agentworkspace import kernel
    from agentworkspace.server import serve

    rt = kernel.Runtime(ws)
    rt.scan()
    httpd = serve(rt, Hub(ws), ROOT / "agentworkspace" / "web", port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def png_stats(path: Path) -> dict:
    """截图到底画了什么：尺寸、色彩数、平均亮度。全黑/全白都算「没画出来」。

    用 ``tobytes()`` 而不是 ``getdata()``：后者在 Pillow 12 里已被标弃用，
    而验收工具不该因为一个「以后会移除」而在别人的机器上先喊起来。
    """
    try:
        from PIL import Image
    except Exception:                              # pragma: no cover
        return {"w": 0, "h": 0, "colors": 0, "mean": -1}
    with Image.open(path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        small = rgb.resize((min(w, 240), min(h, 160)))
        raw = small.tobytes()
        colors = len({(raw[i], raw[i + 1], raw[i + 2])
                      for i in range(0, len(raw) - 2, 3)})
        mean = sum(raw) / max(len(raw), 1)
        return {"w": w, "h": h, "colors": colors, "mean": round(mean, 1)}


# ------------------------------------------------------------------ 相位一
def phase_one(tmp: Path) -> int:
    from agentworkspace import fixtures, winhost

    print("\n== 相位一：真窗口（winhost 桥）+ CDP 观察 ==")
    ws = fixtures.build(tmp / "proj")
    (ws / "plugins" / "pomodoro" / "ui" / "index.html").write_text(
        PLUGIN_HTML, encoding="utf-8")
    httpd, base = start_server(ws)
    url = f"{base}/#p/pomodoro"
    print(f"  门：{base}  工作台：{ws}")

    p = winhost.probe()
    print(f"  判据：{p['verdict']} —— {p['advice']}")
    check("probe 有结论（interactive / bridge / none）",
          p["verdict"] in ("interactive", "bridge", "none"),
          json.dumps(p, ensure_ascii=False)[:200])

    cdp = free_port()
    b = winhost.open_window(url, cdp=cdp, workdir=tmp / "win1", timeout=40)
    polite = None
    try:
        check("窗口起来了（握手 ok）", b.ok, f"{b.status} / {b.why}\n{b.tail()}")
        if not b.ok:
            return 1
        f = b.facts
        print(f"  子进程自述：{json.dumps(f, ensure_ascii=False)[:260]}")
        check("窗口在 WinSta0（人的桌面）上", f.get("station", "").lower() == "winsta0",
              str(f.get("station")))
        check("那个窗口站的 WSF_VISIBLE 是开的", f.get("wsf_visible") is True,
              str(f.get("wsf_visible")))
        tgt = p.get("target") or {}
        check("窗口落进了 probe 点名的那张桌子",
              bool(tgt) and f.get("session") == tgt.get("id"),
              f"实际 {f.get('session')} vs 目标 {tgt.get('id')}")
        check("窗口不是本进程这条会话里的", f.get("session") != p["self"]["session"],
              f"都={f.get('session')}")
        check("引擎是真 WebView2（UA 有 Edg/）", "Edg/" in (f.get("ua") or ""),
              (f.get("ua") or "")[:120])
        check("引擎不是 HeadlessChrome", "Headless" not in (f.get("ua") or ""),
              (f.get("ua") or "")[:120])

        from playwright.sync_api import sync_playwright
        errors: list[str] = []
        with sync_playwright() as pw:
            br = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp}")
            pages = [pg for c in br.contexts for pg in c.pages
                     if "/#p/pomodoro" in pg.url]
            page = (pages or [pg for c in br.contexts for pg in c.pages])[0]
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.reload(wait_until="load")
            page.wait_for_selector("#stage .split", timeout=20000)
            page.wait_for_timeout(1200)

            check("宿主页画出来了（#stage 里有 program）",
                  page.evaluate("!!document.querySelector('#stage .split')"))
            rail = page.evaluate("document.querySelectorAll('#rail > *').length")
            check("左侧程序栏不是空的", rail >= 2, str(rail))
            src = page.evaluate("(document.querySelector('#appframe')||{}).src||''")
            check("插件 iframe 在（指向 /plugin/pomodoro/）",
                  str(src).endswith("/plugin/pomodoro/"), src)
            theme = page.evaluate("document.documentElement.dataset.theme || ''")
            check("宿主自己带 data-theme（不是空）", theme in ("dark", "light"), theme)

            frames = [fr for fr in page.frames if "/plugin/pomodoro/" in fr.url]
            check("插件页是**另一份文档**（独立 frame）", bool(frames),
                  str([f2.url for f2 in page.frames]))
            if frames:
                fr = frames[0]
                tok = fr.evaluate("getComputedStyle(document.documentElement)"
                                  ".getPropertyValue('--aw-bg').trim()")
                check("插件页里 --aw-bg 有值（aw.css 真的到了那份文档）", bool(tok), repr(tok))
                check("插件页的 data-theme 跟着宿主（aw.js 在干活）",
                      fr.evaluate("document.documentElement.dataset.theme || ''")
                      in ("dark", "light"),
                      fr.evaluate("document.documentElement.dataset.theme || ''"))
                card = fr.evaluate("getComputedStyle(document.getElementById('card'))"
                                   ".backgroundColor")
                check("卡片底色来自令牌（var(--aw-panel) 解析出了真颜色）",
                      str(card).startswith("rgb"), card)
                rule = fr.evaluate(SCROLLBAR_JS)
                check("滚动条规则在那份文档里（来自 aw.css）", bool(rule), rule)
                sb = fr.evaluate("getComputedStyle(document.documentElement)"
                                 ".getPropertyValue('--aw-sb').trim()")
                check("--aw-sb 真的解析成 10px", sb == "10px", repr(sb))

            # 真选一段字：这是 text_select 真的开着的证据（第23轮那道三重封锁）
            sel = page.evaluate("""(() => {
                const el = document.querySelector('#rail > *') || document.body;
                const r = document.createRange(); r.selectNodeContents(el);
                const s = getSelection(); s.removeAllRanges(); s.addRange(r);
                return s.toString(); })()""")
            check("字能选中（text_select 真的开着）", bool(sel.strip()), repr(sel[:40]))

            # 主题翻转：点档次 = **预览**，保存才广播（见 index.html reportTheme：
            # 预览不报，否则所有插件会跟着一次没落盘的点击翻面）。
            # 所以这里按人真实的两步走：点一下 → 点「保存并重连」。
            before = page.evaluate("document.documentElement.dataset.theme || ''")
            want = "light" if before == "dark" else "dark"
            page.click("#setbtn")            # 左栏底部那颗 ⚙
            page.wait_for_timeout(250)
            page.click('button[data-theme-pref="%s"]' % want)
            page.wait_for_timeout(250)
            preview = page.evaluate("document.documentElement.dataset.theme || ''")
            check("点一下就把宿主翻过去了（预览）", preview == want,
                  f"{before} → {preview}")
            page.click("#setsave")
            page.wait_for_timeout(800)
            msg = page.inner_text("#setmsg")
            # 先确认「保存」这件事真的成了。没成的话下面那条检查会红得莫名其妙 ——
            # 一条红讯息应该指着真原因，而不是指着它的后果。
            check("保存这一步自己也说成了（#setmsg）", "已保存" in msg, msg)
            page.wait_for_timeout(1200)      # ui.theme 走 SSE 到 iframe
            after = page.evaluate("document.documentElement.dataset.theme || ''")
            check("保存后宿主仍是那一档", after == want, after)
            again = [f2 for f2 in page.frames if "/plugin/pomodoro/" in f2.url]
            got = (again[0].evaluate("document.documentElement.dataset.theme || ''")
                   if again else "")
            check("插件页跟着一起翻（aw.js 的 ui.theme 事件，不是注入）",
                  got == want, f"宿主={after} 插件={got}")

            shot = tmp / "win1" / "window.png"
            shot.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot))
            st = png_stats(shot)
            print(f"  截图：{st}  {shot}")
            check("截图有内容（不是一片纯色）", st["colors"] >= 30, str(st))
            check("截图尺寸像样", st["w"] >= 800 and st["h"] >= 500, str(st))
            check("真窗口里没有 JS 报错", not errors, "; ".join(errors)[:300])
            br.close()
    finally:
        polite = b.close()
        httpd.shutdown()
    check("关窗是「它自己关的」（不是被杀的）", polite, "被 TerminateProcess 了")
    time.sleep(0.5)
    check("窗口进程真的退了（没留孤儿）", winhost.alive(b.pid) is False,
          f"pid={b.pid} alive={winhost.alive(b.pid)}")
    return 0


# ------------------------------------------------------------------ 相位二
def phase_two(tmp: Path) -> int:
    """产品路径：真人跑的那条命令。父进程被 kill 后，窗口不许留在人桌上。"""
    from agentworkspace import fixtures, winhost

    print("\n== 相位二：产品路径 `python -m agentworkspace.main` ==")
    ws = fixtures.build(tmp / "proj2")
    proc = subprocess.Popen(
        [sys.executable, "-m", "agentworkspace.main", "--workspace", str(ws),
         "--port", "0"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1)
    lines: list[str] = []

    def pump() -> None:
        for line in proc.stdout or []:
            lines.append(line.rstrip())

    threading.Thread(target=pump, daemon=True).start()
    t0 = time.time()
    try:
        while time.time() - t0 < 90:
            if any("[壳] 窗口：ok" in x for x in lines):
                break
            if proc.poll() is not None:
                break
            time.sleep(0.3)
        print("  产品输出：")
        for x in lines[-8:]:
            print("   ", x)
        check("产品自己说「窗口：ok」（走的是桥）",
              any("[壳] 窗口：ok" in x for x in lines),
              " | ".join(lines[-6:]))
        check("产品没说「窗口开了但页面没渲染」",
              not any("页面没渲染" in x for x in lines))
        check("产品没有回退浏览器（那在这个会话里是假的）",
              not any("回退浏览器" in x for x in lines))

        hs = ws / ".shell" / "window" / "window.json"
        data = json.loads(hs.read_text(encoding="utf-8")) if hs.exists() else {}
        print(f"  握手：{json.dumps(data, ensure_ascii=False)[:240]}")
        check("现场留下来了（工作台里那份 window.json）", bool(data.get("ok")))
        child = int(data.get("pid") or 0)
        tgt = winhost.probe().get("target") or {}
        check("窗口在人的会话里", bool(tgt) and data.get("session") == tgt.get("id"),
              str(data.get("session")))
        check("窗口进程此刻是活的", bool(child) and winhost.alive(child) is not False,
              f"pid={child}")

        proc.kill()                       # 模拟「服务被 kill」—— 最坏的那种收场
        proc.wait(timeout=20)
        t1 = time.time()
        gone = False
        while time.time() - t1 < 40:      # 心跳 15s 过期 + 关窗
            if winhost.alive(child) is False:
                gone = True
                break
            time.sleep(0.5)
        check("父进程被 kill 后，窗口自己关了（心跳 15s 兜底）", gone,
              f"pid={child} 在 {time.time() - t1:.0f}s 后还活着")
    finally:
        if proc.poll() is None:
            proc.kill()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    # 验收自己也会印出「编不出的字符」（子进程那段 pywebview traceback 里有 \ufffd）。
    # 那是**被验对象**的字节，不是验收的错 —— 别让它把验收弄崩（第 52 轮同一条判据）。
    try:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    except Exception:                                  # pragma: no cover
        pass
    quick = "--quick" in args
    keep = "--keep" in args
    # 临时目录必须**两边都写得进**：本进程是 SYSTEM（tempfile 会落到
    # C:\Windows\TEMP，那是 SYSTEM-only 的 DACL），而窗口子进程是登录用户。
    base = ROOT / "_tmp"
    base.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="e2e-win-", dir=str(base)))
    print(f"临时目录：{tmp}")
    rc = 0
    try:
        rc |= phase_one(tmp)
        if not quick:
            rc |= phase_two(tmp)
    except Exception as exc:               # noqa: BLE001  把现场打出来，别只丢个 traceback
        import traceback
        traceback.print_exc()
        print(f"[异常] {type(exc).__name__}: {exc}")
        rc |= 1
    finally:
        if keep:
            print(f"现场留着：{tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n真窗口验收：{ok} 通过 / {fail} 失败")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
