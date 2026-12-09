"""界面**行为**验收：在真窗口里点一下、拖一下，读回 DOM 的事实。

为什么必须有它：`selftest` 只能断言「文件里有这行字」。而
「工具默认是收起的」「拖一下对话真的变宽了」「⚙ 在左下角、点开能改地址」
是**渲染之后**的事实 —— CSS 优先级、事件绑定、重绘时机任何一处错了，静态断言都是绿的。

做法：起一个只开门的宿主（``--serve``），自己开一个 pywebview 窗口指过去，
用 ``evaluate_js`` 读 DOM、点按钮、派发事件 —— 全部是**真浏览器**在算。

**它自带工作台**（``.tmp/qa/ws-probe``）：因为这段验收会真的保存一次设置，
而「保存」是写 ``config.json`` 的动作。在别人真实的工作台里跑，就等于拿测试改用户的数据。

用法：
    python -m agentworkspace.uiprobe            # 会自动重投到交互式会话（Session 0 里跑不了）
    python -m agentworkspace.uiprobe --no-relaunch
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from pathlib import Path

from . import qa

# 全部同步：pywebview 的 evaluate_js 不 await Promise，异步会让结果永远拿不到。
# 所以「保存」这种带 fetch 的动作拆成三步：派发 → 由 Python 侧轮询结果 → 再读事实。

JS_MAIN = r"""
(() => {
  const out = {steps: []};
  const g = () => document.querySelector('#gutter');
  const chat = () => document.querySelector('.chat');
  const grp = () => document.querySelector('.tgroup');

  // 1) 两栏：有页面的程序 = 左页面 + 右对话，中间有抓手
  out.pid = S.pid;
  out.hasPane = !!document.querySelector('.pane');
  out.winW = window.innerWidth;
  out.docW = document.documentElement.scrollWidth;
  out.hasGutter = !!g();

  // 2) 拖一下：往左 120px → 对话变宽 120
  if (g()) {
    const w0 = Math.round(chat().getBoundingClientRect().width);
    const x0 = g().getBoundingClientRect().left + 3;
    const pe = (t, x) => g().dispatchEvent(new PointerEvent(t, {
      clientX: x, clientY: 300, pointerId: 1, bubbles: true, cancelable: true }));
    pe('pointerdown', x0); pe('pointermove', x0 - 120); pe('pointerup', x0 - 120);
    const w1 = Math.round(chat().getBoundingClientRect().width);
    out.drag = {before: w0, after: w1, delta: w1 - w0,
                saved: localStorage.getItem('ws.chatw.' + S.pid)};

    pe('pointerdown', x0); pe('pointermove', x0 + 5000); pe('pointerup', x0);
    out.dragMin = Math.round(chat().getBoundingClientRect().width);

    g().dispatchEvent(new MouseEvent('dblclick', {bubbles: true}));
    out.afterReset = Math.round(chat().getBoundingClientRect().width);
    out.chatRight = Math.round(chat().getBoundingClientRect().right);
  }

  // 3) 工具调用：默认折叠（一行摘要，正文不占地方）
  push(S.pid, {role: 'it', text: '', tools: [
    {label: '🛠 开发者 · read', status: '完成', text: '{"title":"样例程序"}'},
    {label: '🛠 开发者 · write', status: '完成', text: 'ok'}]});
  paintThread();
  out.rows = grp().querySelectorAll('.tool').length;
  out.groupOpen = grp().classList.contains('open');
  out.listDisplay = getComputedStyle(grp().querySelector('.tlist')).display;
  out.rowDisplay = getComputedStyle(document.querySelector('.tool .r')).display;
  out.summary = grp().querySelector('.tgh').textContent.replace(/\s+/g, ' ').trim();

  grp().querySelector('.tgh').click();
  out.groupOpenAfterClick = grp().classList.contains('open');
  out.listDisplayAfter = getComputedStyle(grp().querySelector('.tlist')).display;
  out.rowDisplayAfter = getComputedStyle(document.querySelector('.tool .r')).display;

  document.querySelector('.tool .th').click();
  out.toolOpen = document.querySelector('.tool').classList.contains('open');
  out.rowDisplayTool = getComputedStyle(document.querySelector('.tool .r')).display;

  paintThread();
  out.toolStillOpen = document.querySelector('.tool').classList.contains('open');

  /* 3b) 一轮**正在跑**的时候也不替人摊开 —— 第56轮的账：缺陷只在「忙」时出现，
     而上面那几条全是「不忙」的静态消息，所以它们当时全绿。 */
  S.busy[S.pid] = true;
  push(S.pid, {role: 'it', text: '', tools: [
    {label: '🛠 开发者 · read', status: '运行中', text: ''}]});
  paintThread();
  const all = document.querySelectorAll('.tgroup');
  const lastG = all[all.length - 1];
  out.busyOpen = lastG.classList.contains('open');
  out.busyList = getComputedStyle(lastG.querySelector('.tlist')).display;
  out.busyHead = lastG.querySelector('.tgh').textContent.replace(/\s+/g, ' ').trim();
  S.busy[S.pid] = false;
  paintThread();

  // 4) 设置入口：在**左下角**，而且它不是程序
  const rail = document.querySelector('#rail');
  const setb = document.querySelector('#setbtn');
  out.gear = (() => {
    if (!setb) return null;
    const r = setb.getBoundingClientRect(), rr = rail.getBoundingClientRect();
    return {inRail: rail.contains(setb), isProgram: !!setb.dataset.pid,
            left: Math.round(r.left), bottom: Math.round(r.bottom),
            railBottom: Math.round(rr.bottom), railW: Math.round(rr.width),
            progCount: rail.querySelectorAll('.rbtn[data-pid]').length};
  })();

  // 5) 点它 → 面板打开，字段**预填当前地址**（不是空的）
  setb.click();
  const mask = () => document.querySelector('#mask');
  out.maskOpen = mask().classList.contains('on');
  out.maskDisplay = getComputedStyle(mask()).display;
  out.prefill = document.querySelector('#aaasurl').value;
  out.stateUrl = S.settings.url;
  out.focusOk = (document.activeElement || {}).id === 'aaasurl';

  // 6) 版本那一行：打开面板就该看见，而且是**标题行右端**（不是新的一格设置项）
  const ve = document.querySelector('#setver');
  const form = document.querySelector('#setform');
  out.ver = (() => {
    if (!ve || !form) return null;
    const r = ve.getBoundingClientRect(), d = form.getBoundingClientRect();
    return {text: ve.textContent, title: ve.title, inDialog: form.contains(ve),
            left: Math.round(r.left), right: Math.round(r.right),
            dlgLeft: Math.round(d.left), dlgRight: Math.round(d.right),
            visible: r.width > 0 && r.height > 0
                     && getComputedStyle(ve).display !== 'none'
                     && getComputedStyle(ve).visibility !== 'hidden',
            stateVer: (S.version && S.version.version) || '',
            stateSrc: (S.version && S.version.source) || ''};
  })();

  /* 6b) 读不到版本时**不许编**：把它按「unknown」画一次，看它说的是不是「未知」。
     这一条测的是兜底，不是主路径 —— 主路径错了上面那几条会红。 */
  if (ve) {
    const keep = S.version;
    S.version = {version: '', source: 'unknown'};
    paintVersion();
    out.verUnknown = ve.textContent;
    S.version = keep;
    paintVersion();
    out.verRestored = ve.textContent;
  }
  return out;
})()
"""

# 对话闸门：忙碌 / 停止 / 终态。全部**同步**驱动 —— evaluate_js 不 await，
# 所以不真发请求（那样结果永远拿不到），而是拦下 fetch 看它到底打了哪个地址。
JS_GATE = r"""
(() => {
  /* 注释要写在字符串里面：写到 Python 三引号外面就成了 Python 代码（上一版就这么错的）。 */
  const out = {};
  const pid = S.pid;
  const btn = document.querySelector('#sendb');
  const ta = document.querySelector('#ta');
  const form = document.querySelector('#composer');
  const snap = () => ({label: btn.textContent, cls: btn.className,
                       disabled: !!btn.disabled, ta: ta.value});

  // 0) 起点：空闲，输入框可编辑
  S.phase[pid] = 'idle'; paintComposer(pid); paintThread();
  out.idle = snap();
  out.taDisabled = !!ta.disabled;
  /* 起点有几枚按钮，就先记下来 —— 「原地变停止」的判据是**没多出来**，
     不是「只有一枚」：第62轮加了一枚「图」，写死 1 的门当场就红了。 */
  out.btnCountIdle = document.querySelectorAll('#composer button').length;

  // 1) 按下发送（直接把相位推过去，不真发请求）
  setPhase(pid, 'submit');
  out.sending = snap();

  // 2) 忙的时候按回车、按发送、再按一次发送：都不许提交、不许清空、不许插换行
  ta.value = '这句要留在框里';
  const n0 = msgs(pid).length;
  ta.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true, cancelable: true}));
  form.requestSubmit();
  btn.click();
  out.busy = snap();
  out.busyAdded = msgs(pid).length - n0;      // 0 = 一条都没发出去
  out.taEditable = !ta.readOnly && !ta.disabled;

  // 3) 受理：按钮原地变「停止」（同一个位置，不是多出一个按钮）
  setPhase(pid, 'started');
  out.running = snap();
  out.btnCountRunning = document.querySelectorAll('#composer button').length;
  out.btnIsSameNode = document.querySelector('#sendb') === btn;   // 同一枚，不是换了一枚

  // 4) 点停止 → 前端**真的**打了 /cancel（拦下 fetch 看地址）
  const real = window.fetch;
  const seen = [];
  window.fetch = (u) => { seen.push(String(u));
                          return Promise.resolve({json: () => Promise.resolve(
                            {status: 'cancelling', message: '已请求取消'})}); };
  btn.click();
  out.cancelUrls = seen.slice();
  out.stopping = snap();
  window.fetch = real;

  // 5) 终态 cancelled：已产出的内容保留，尾巴上注明「已停止」
  S.cur[pid] = null;
  const m = push(pid, {role: 'it', text: '已经跑了一半的回答',
                       tools: [{label: '🛠 工具 · x', status: '完成', text: 'ok'}]});
  S.cur[pid] = msgs(pid).indexOf(m);
  on({type: 'turn.completed', pid, data: {status: 'cancelled', text: ''}});
  paintThread();
  out.afterCancel = snap();
  out.keptText = document.querySelector('#thread').textContent.indexOf('已经跑了一半的回答') >= 0;
  /* 停止小字从「一个 .stopnote 元素」变成「一条消息」（role:'it', note:true）：
     它现在占的是这一轮后面的位置，和别的提示一样能被撤回、能留历史。 */
  const lastOf = () => msgs(pid)[msgs(pid).length - 1] || {};
  out.stopNote = lastOf().text || null;
  out.stopNoteIsNote = !!lastOf().note;
  const retractBefore = document.querySelectorAll('.retract').length;

  /* 5b) 服务端说「这一轮不计入上下文」（`turn.completed.retracted`）→ 塌成记号。
     判据**只认服务端**：界面没有「我请求过停止的那几轮」，自己判错的方向恰好是
     把真答案撤掉（第62轮的账）。所以这一条必须由服务端那一格驱动。 */
  S.cur[pid] = null;
  const mMeR = push(pid, {role: 'me', text: '这句被撤回了'});
  const mItR = push(pid, {role: 'it', text: '半句回答',
                          tools: [{label: '🛠 工具 · z', status: '运行中', text: ''}]});
  mMeR.turn = 'tX'; mItR.turn = 'tX';
  S.cur[pid] = msgs(pid).indexOf(mItR);
  on({type: 'turn.completed', pid,
      data: {status: 'cancelled', retracted: true, turnId: 'tX'}});
  paintThread();
  const mark = document.querySelector('.retract');
  out.retractText = mark ? mark.textContent.replace(/\s+/g, ' ').trim() : null;
  out.retractTool = ((msgs(pid).find((x) => x.retract) || {}).tools || [{}])[0].status || null;
  out.retractNew = document.querySelectorAll('.retract').length - retractBefore;

  // 6) 一字未产出的那一轮：不留空气泡，换成一行「已停止」小字
  S.cur[pid] = null;
  curIt(pid);                                  // turn.started 时就会建的那条空气泡
  on({type: 'turn.completed', pid, data: {status: 'cancelled'}});
  paintThread();
  out.emptyBubbles = msgs(pid).filter(
    (x) => x.role === 'it' && !x.text && !(x.tools || []).length).length;
  out.lastText = (msgs(pid)[msgs(pid).length - 1] || {}).text || '';

  /* 6b) 中途才在场的页面（刚打开窗口 / SSE 重连）：没见过 turn.started，
     也没收到过任何 delta —— 终态事件里的 d.text 是这一轮**唯一**的产出。
     不接住，屏幕上就是「跑完了一轮，什么都不显示」，看起来像答案被吞了。 */
  S.cur[pid] = null;
  const nMid = msgs(pid).length;
  on({type: 'turn.completed', pid,
      data: {status: 'completed', text: '中途进来也接得住的那段回答'}});
  paintThread();
  out.midJoinText = document.querySelector('#thread').textContent
    .indexOf('中途进来也接得住的那段回答') >= 0;
  out.midJoinAdded = msgs(pid).length - nMid;

  /* 6c) 删掉一条消息，后面的全前移一位：S.cur 不跟着挪，流式文本就会灌进
     别人的气泡。被拒时正是这个形状 —— 人的话在 i、空气泡在 i+1。 */
  S.cur[pid] = null;
  const mMe = push(pid, {role: 'me', text: '这句要撤回'});
  const mIt = push(pid, {role: 'it', text: '正在写的回答', tools: []});
  S.cur[pid] = msgs(pid).indexOf(mIt);
  dropMsg(pid, mMe);
  out.curAfterDrop = (msgs(pid)[S.cur[pid]] || {}).text || null;

  /* 6d) 一张卡都还挂在「运行中」就被停掉：没有任何操作撤回，
     「已经跑完的操作不会撤回」在那时是**假话**，不许写。 */
  S.cur[pid] = null;
  push(pid, {role: 'it', text: '半句',
             tools: [{label: '🛠 工具 · y', status: '运行中', text: ''}]});
  S.cur[pid] = msgs(pid).length - 1;
  /* 基线在这里取：上面 5b 自己就要造一枚记号，用它的那个基线量出来恒为 1
     —— 门会「红得好像页面错了」，其实量的是上一段。 */
  const retractAt6d = document.querySelectorAll('.retract').length;
  on({type: 'turn.completed', pid, data: {status: 'cancelled'}});
  paintThread();
  const afterStop = msgs(pid)[msgs(pid).length - 1] || {};
  out.stopNoteNoTool = afterStop.text || null;
  out.toolInterrupted = msgs(pid).some(
    (x) => (x.tools || []).some((t) => t.status === '已中断'));
  /* 没说撤回就**不许**出现撤回记号：判据是「记号数量没变」。 */
  out.retractDelta = document.querySelectorAll('.retract').length - retractAt6d;

  // 7) 连接断了：闸门必须开回去（否则界面永久「运行中」，只能重启）
  setPhase(pid, 'started');
  on({type: 'link.status', pid, data: {status: 'error', error: 'boom'}});
  out.afterLinkDown = snap();

  // 收尾：回到干净状态，不影响后面的设置那一段
  S.phase[pid] = 'idle'; paintComposer(pid); ta.value = ''; paintThread();
  return out;
})()
"""

JS_BAD = r"""
(() => {
  document.querySelector('#aaasurl').value = 'ftp://nope/';
  document.querySelector('#setform').requestSubmit();
  return true;
})()
"""

JS_GOOD = r"""
(() => {
  document.querySelector('#aaasurl').value = ' ws://127.0.0.1:19999/ ';
  document.querySelector('#setform').requestSubmit();
  return true;
})()
"""

# ---------- 自己的小工作台：一个网页程序 + 一份自己的 config.json ----------
PLUGIN_JSON = {"title": "样例程序", "icon": "🧪", "description": "界面验收用的样例"}
BACKEND = '''"""界面验收用的样例程序：一个函数就够。"""


def ping(times: int = 1) -> str:
    """回一声（界面验收用）。"""
    return "pong" * max(1, min(int(times), 3))
'''
PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>样例程序</title>
<body style="font:14px system-ui;padding:24px">
<div id="probe-ui">样例程序的页面</div></body></html>
"""
START_URL = "ws://127.0.0.1:9/"          # 故意连不上：真跑时它就是连不上
NEW_URL = "ws://127.0.0.1:19999/"


def workspace() -> Path:
    """造一个**属于 uiprobe 自己**的工作台（幂等）。

    为什么不用真实工作台：这段验收会保存一次设置 —— 那是在写 config.json。
    测试改用户的配置，是最不该发生的那种「悄悄发生」。
    """
    ws = qa.OUT / "ws-probe"
    pdir = ws / "plugins" / "probe"
    (pdir / "ui").mkdir(parents=True, exist_ok=True)
    (pdir / "plugin.json").write_text(json.dumps(PLUGIN_JSON, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    (pdir / "backend.py").write_text(BACKEND, encoding="utf-8")
    (pdir / "ui" / "index.html").write_text(PAGE, encoding="utf-8")
    (ws / "config.json").write_text(json.dumps({
        "aaas": {"url": START_URL, "token": None},
        "agent": {"revision": "probe-v1"},
        "server": {"port": 8777},
        # A2A 默认就是**开**的（用户拍板：启动即注册）。写出来是因为这一页的
        # 一条断言要读它的**真**监听地址 —— 不写会碰巧也对，但那是碰巧。
        "channels": {"a2a": {"enabled": True}},
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return ws


def _wait(win, expr: str, timeout: float = 8.0) -> bool:
    """轮询一个同步表达式为真 —— fetch 的结果只能这样等（evaluate_js 不 await）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if win.evaluate_js(expr):
                return True
        except Exception:
            pass
        time.sleep(0.15)
    return False


def _probe(port: int) -> dict:
    """开一个真窗口，把这几步跑一遍，返回它读到的事实。"""
    import webview

    url = f"http://127.0.0.1:{port}/#p/probe"
    win = webview.create_window("界面行为验收", url, width=1180, height=800)
    box: dict = {}

    def work() -> None:
        try:
            ready = _wait(win, "!!document.querySelector('#setbtn') && "
                               "!!document.querySelector('#stage .split')", 30)
            if not ready:
                box["error"] = "30 秒内页面没画出左边栏（含设置入口）与舞台"
                return
            # 装一个异常收集器：这一整轮里**任何回调抛的错**都记下来。
            # 为什么需要：openChannel() 曾因为一句 id 拼错（$('#qrnote')）抛
            # TypeError。异常出现在事件回调里时，页面既不弹窗也不打红字 ——
            # 人的感受就是「点了没反应」。下面每一条断言追的都是「结果对不对」，
            # 这一条追的是「过程有没有炸」：把**症状本身**变成判据。
            # 只挂 error / unhandledrejection，不挂资源错误（那要 capture 相位，
            # 而这里只想抓我们自己代码里的异常）。
            win.evaluate_js(
                "window.__probeErrs=[];"
                "window.addEventListener('error',function(e){"
                "window.__probeErrs.push(String((e&&e.message)||e));});"
                "window.addEventListener('unhandledrejection',function(e){"
                "window.__probeErrs.push('rejection: '+String((e&&e.reason)||e));});"
                "true")
            box["result"] = win.evaluate_js(JS_MAIN)

            # 坏地址：必须当场报错，且不改任何东西
            win.evaluate_js(JS_BAD)
            box["badShown"] = _wait(
                win, "document.querySelector('#setmsg').className.indexOf('bad') >= 0", 6)
            box["badText"] = win.evaluate_js("document.querySelector('#setmsg').textContent")
            box["urlAfterBad"] = win.evaluate_js("S.settings.url")

            # 好地址：保存 + 重连
            win.evaluate_js(JS_GOOD)
            box["savedShown"] = _wait(
                win, "document.querySelector('#setmsg').className.indexOf('ok') >= 0", 10)
            box["savedText"] = win.evaluate_js("document.querySelector('#setmsg').textContent")
            box["statusText"] = win.evaluate_js("document.querySelector('#setstat').textContent")
            box["stateUrlAfter"] = win.evaluate_js("S.settings.url")

            # 关掉：Escape；再打开一次，字段应是**新**地址
            win.evaluate_js("window.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}))")
            box["closedByEsc"] = win.evaluate_js(
                "!document.querySelector('#mask').classList.contains('on')")
            win.evaluate_js("document.querySelector('#setbtn').click()")
            box["prefillAgain"] = win.evaluate_js("document.querySelector('#aaasurl').value")

            # 频道（设置里那一节）。此刻设置面板是**开着**的。
            #
            # 为什么这几条必须是真页面：静态断言只能守住「代码里没写什么」
            # （比如 `value` 恒为空），守不住「画出来是不是那样」——
            # 抽屉被遮罩挡住、点「管理」没反应、密文项真的把值填进去了，
            # 这三种在源码里全都看不出来。
            _wait(win, "document.querySelectorAll('#chanlist .chrow').length > 0", 8)
            box["chanRows"] = win.evaluate_js(
                "document.querySelectorAll('#chanlist .chrow').length")
            box["chanState"] = win.evaluate_js(
                "(document.querySelector('#chanlist .chrow .st')||{}).textContent||''")
            box["chanOpened"] = win.evaluate_js(
                "!!document.querySelector('#chanlist button[data-open]')")
            # 第71轮：设置页要写清「在 IM 里发 /new 换话题」。这条只有真页面能验 ——
            # 源码里写着、但被一条 display:none 的父节点罩住，静态断言看不出来。
            box["chanHint"] = win.evaluate_js(
                "(document.querySelector('#chanhint')||{}).textContent||''")
            box["chanHintShown"] = win.evaluate_js(
                "(function(){var e=document.querySelector('#chanhint');"
                "return !!(e&&e.offsetParent!==null);})()")
            win.evaluate_js("document.querySelector('#chanlist button[data-open]').click()")
            box["chOpen"] = win.evaluate_js(
                "document.querySelector('#cmask').classList.contains('on')")
            box["chDisplay"] = win.evaluate_js(
                "getComputedStyle(document.querySelector('#cmask')).display")
            box["chFields"] = win.evaluate_js(
                "document.querySelectorAll('#chfields input[data-k]').length")
            box["chSecretVals"] = win.evaluate_js(
                "JSON.stringify(Array.from(document.querySelectorAll("
                "'#chfields input[data-k]')).filter(function(i){return "
                "['client_secret','secret','token','aes_key'].indexOf(i.dataset.k)>=0;})"
                ".map(function(i){return i.value;}))")
            box["chAtOnly"] = win.evaluate_js("document.querySelector('#chatonly').checked")
            # 第76轮：card 模式那个开关。**只对支持卡片的频道出现** ——
            # 「藏 input」和「藏整个 label」在源码里长得一样，只有真页面看得见差别。
            box["chCardShown"] = win.evaluate_js(
                "(function(){var w=document.querySelector('#chcardwrap');"
                "return !!(w && !w.hidden);})()")
            box["chCardChecked"] = win.evaluate_js(
                "document.querySelector('#chcard').checked")
            # 第80轮：那两格从设置里**拿掉了**（用户拍板：内建，不是选项）。
            # 这里问的是「真页面上还有没有这个元素」—— 源码删了、页面读到旧缓存
            # 的 HTML 时，这两条会红，正是要它红的地方。
            box["chNoCardFinal"] = win.evaluate_js(
                "!document.querySelector('#chcfinalwrap')"
                " && !document.querySelector('#chcfinal')")
            box["chNoCardProg"] = win.evaluate_js(
                "!document.querySelector('#chcprogwrap')"
                " && !document.querySelector('#chcprog')")
            # 上一版那块「回调地址」必须彻底没了 —— 它还在，就说明回调那套也还在
            box["chNoCallback"] = win.evaluate_js("!document.querySelector('#chcb')")
            box["chQrHidden"] = win.evaluate_js("document.querySelector('#chqr').hidden")
            win.evaluate_js("document.querySelector('#chcancel').click()")
            # 第二个频道（微信）：**一个输入框都没有**，只有按钮 + 二维码的位置。
            # 这一条只有真页面能验：源码里「没有字段」和「字段画了但被藏起来」
            # 长得一模一样。
            win.evaluate_js(
                "document.querySelectorAll('#chanlist button[data-open]')[1].click()")
            box["chWxFields"] = win.evaluate_js(
                "document.querySelectorAll('#chfields input[data-k]').length")
            box["chWxBtn"] = win.evaluate_js(
                "(document.querySelector('#chlogin')||{}).textContent||''")
            box["chWxQrShown"] = win.evaluate_js(
                "!document.querySelector('#chqr').hidden")
            box["chWxState"] = win.evaluate_js(
                "(document.querySelector('#chstate')||{}).textContent||''")
            # 这一条是第74轮补的，也是当时**唯一缺的那条**：
            # 前面四个值全在抛点之前就设好了，所以抽屉没打开它们照样是对的。
            # 「有没有打开」必须单独问一次。
            box["chWxOpen"] = win.evaluate_js(
                "document.querySelector('#cmask').classList.contains('on')")
            box["chWxNote"] = win.evaluate_js(
                "(document.querySelector('#chqrnote')||{}).textContent||''")
            box["chWxCardHidden"] = win.evaluate_js(
                "(function(){var w=document.querySelector('#chcardwrap');"
                "return !!(w && w.hidden);})()")
            box["chWxNoCardFinal"] = win.evaluate_js(
                "!document.querySelector('#chcfinalwrap')")
            box["chWxNoCardProg"] = win.evaluate_js(
                "!document.querySelector('#chcprogwrap')")
            # 第83轮：微信不再声明 at_only（平台不给「谁 @ 了」这个字段），所以那一格
            # **看不见**。判据用**几何**（offsetParent + 高度），不用 `hidden` 属性：
            # 第83轮的真事故就是「属性为 true、画面上照样露着」。
            box["chWxAtShown"] = win.evaluate_js(
                "(function(){var w=document.querySelector('#chatonlywrap');"
                "return !!(w && w.offsetParent!==null"
                " && w.getBoundingClientRect().height>0);})()")
            box["chWxRoomNote"] = win.evaluate_js(
                "(function(){var e=document.querySelector('#chroomnote');"
                "return !!(e && e.offsetParent!==null) ? e.textContent : '';})()")

            # ---- 扫码那条路**真跑一遍**（第75轮）--------------------------
            # 事故：进度「正在拿二维码…」被写进 error，前端把「error 非空」当失败，
            # 第一次轮询（400ms，图还没到）就 return —— 人永远看到那句进度。
            # 这里用假 fetch 复现那个时序（**故意把进度放在 error 里**，即旧后端的
            # 形状）：前两次轮询 qr=false，第三次才有图。界面必须等到第三次。
            win.evaluate_js(JS_QR_FLOW)
            _qr_deadline = time.time() + 30
            _qr_got: dict = {}
            while time.time() < _qr_deadline:
                _raw = win.evaluate_js("JSON.stringify(window.__qr||{})")
                try:
                    _qr_got = json.loads(_raw or "{}")
                except ValueError:
                    _qr_got = {}
                if _qr_got.get("done"):
                    break
                time.sleep(0.2)
            box["qrFlow"] = json.dumps(_qr_got, ensure_ascii=False)

            win.evaluate_js("document.querySelector('#chcancel').click()")
            box["chClosed"] = win.evaluate_js(
                "!document.querySelector('#cmask').classList.contains('on')")
            box["maskStillOpen"] = win.evaluate_js(
                "document.querySelector('#mask').classList.contains('on')")
            # 二维码那条路由**真打一次**：静态断言只能看「这行代码在不在」，
            # 看不出来它会不会在运行期崩（比如借了一个只在别的分支里绑定的局部量）。
            # 没有码时该是 404 + 一句人话，**不是 500**。
            # **同步** XHR：`evaluate_js` 不会等 Promise（异步 fetch 拿回来的是
            # 一个 Promise 对象，json 解不出东西 —— 这条门第一版就这么假绿过）。
            # ---- 第三个频道（A2A）：**别人连进来**那条路 ------------------
            # 它与 IM 那两条的差别全在「人该填什么」上，所以三条断言都盯着差别：
            # 四个字段、没有「@ 才回」那一格、「验一下」验的是注册。
            # ``#chinfo`` 是**服务端说的实况**：真页面里它必须带着真端口
            # （写死一句「已注册」在这里是不许的 —— 那条断言就是防这个）。
            win.evaluate_js(
                "document.querySelectorAll('#chanlist button[data-open]')[2].click()")
            box["chA2aFields"] = win.evaluate_js(
                "document.querySelectorAll('#chfields input[data-k]').length")
            box["chA2aInfo"] = win.evaluate_js(
                "(document.querySelector('#chinfo')||{}).textContent||''")
            box["chA2aInfoShown"] = win.evaluate_js(
                "(function(){var e=document.querySelector('#chinfo');"
                "return !!(e && !e.hidden && e.offsetParent!==null);})()")
            box["chA2aAtHidden"] = win.evaluate_js(
                "(function(){var w=document.querySelector('#chatonlywrap');"
                "return !!(w && w.hidden);})()")
            box["chA2aTestLabel"] = win.evaluate_js(
                "(document.querySelector('#chtest')||{}).textContent||''")
            box["chA2aTitle"] = win.evaluate_js(
                "(document.querySelector('#chtitle')||{}).textContent||''")
            # 第84轮：多了一格「同步等多久」（block_wait）。判据同样是**几何** ——
            # 「画了但被样式藏住」在源码里与「没画」长得一模一样。
            box["chA2aWaitVal"] = win.evaluate_js(
                "(function(){var i=document.querySelector("
                "'#chfields input[data-k=\"block_wait\"]');"
                "return i ? i.value : null;})()")
            box["chA2aWaitShown"] = win.evaluate_js(
                "(function(){var i=document.querySelector("
                "'#chfields input[data-k=\"block_wait\"]');"
                "return !!(i && i.offsetParent!==null"
                " && i.getBoundingClientRect().height>0);})()")
            # **真看得见吗**（第83轮用户截图就是这三样露在 A2A 抽屉里）。
            # `hidden` 属性一直是 true —— 露出来的是作者样式赢了 UA 的
            # `[hidden]{display:none}`。所以这里只认几何，不认属性。
            box["chA2aAtShown"] = win.evaluate_js(
                "(function(){var w=document.querySelector('#chatonlywrap');"
                "return !!(w && w.offsetParent!==null"
                " && w.getBoundingClientRect().height>0);})()")
            box["chA2aCardShown"] = win.evaluate_js(
                "(function(){var w=document.querySelector('#chcardwrap');"
                "return !!(w && w.offsetParent!==null"
                " && w.getBoundingClientRect().height>0);})()")
            box["chA2aQrShown"] = win.evaluate_js(
                "(function(){var w=document.querySelector('#chqr');"
                "return !!(w && w.offsetParent!==null"
                " && w.getBoundingClientRect().height>0);})()")
            box["chA2aChkShown"] = win.evaluate_js(
                "(function(){var n=0;"
                "document.querySelectorAll('#cmask label.chk').forEach(function(w){"
                " if (w.offsetParent!==null && w.getBoundingClientRect().height>0) n++;"
                "}); return n;})()")
            win.evaluate_js("document.querySelector('#chcancel').click()")
            box["qrRoute"] = win.evaluate_js(
                "(function(){ var x = new XMLHttpRequest();"
                " x.open('GET', '/api/channels/qr?name=wechat', false);"
                " x.send();"
                " return JSON.stringify({status: x.status,"
                " body: String(x.responseText || '').slice(0, 120)}); })()")


            # 对话闸门：面板关掉之后再跑（遮罩开着时不该假装点得到东西）
            win.evaluate_js("window.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}))")
            box["gate"] = win.evaluate_js(JS_GATE)
            # 收尾：这一轮点下来，有没有哪个回调抛过错？
            box["jsErrors"] = win.evaluate_js(
                "JSON.stringify(window.__probeErrs||[])")
        except Exception as exc:
            box["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                win.destroy()
            except Exception:
                pass

    def on_loaded() -> None:
        # loaded 事件是在 JS 线程上派发的：就地 evaluate_js 会等自己 → 死锁。
        threading.Thread(target=work, daemon=True).start()

    win.events.loaded += on_loaded
    webview.start()                            # 关掉窗口才返回
    return box


JS_QR_FLOW = r"""
(function(){
  window.__qr = {done:false};
  var realFetch = window.fetch;
  var fields = (CH && CH.fields) || {};      /* 沿用真字段表，别把抽屉画空 */
  var n = 0;
  window.fetch = function(url, opt){
    var u = String(url);
    if (u.indexOf('/api/channels/login') === 0) {
      return Promise.resolve({json: function(){ return Promise.resolve(
        {status:'ok', message:'正在拿二维码…'}); }});
    }
    if (u.indexOf('/api/channels') === 0) {
      n += 1;
      /* 进度写在 **error** 里 —— 这就是修前后端的形状，故意保留：
         新前端不看 error，只认 phase / note。 */
      var st = {phase:'need_login', label:'待扫码', error:'正在拿二维码…',
                note:'正在拿二维码…', qr:false, login:true, bound:false,
                configured:true, missing:[], enabled:false, at_only:true,
                pid:'assistant'};
      if (n >= 3) {
        st.error = '';
        st.note = '请用微信扫码（本地把这段内容编码的）';
        st.qr = true;
      }
      return Promise.resolve({json: function(){ return Promise.resolve(
        {channels:{wechat:st, dingtalk:{}}, fields:fields,
         bind:['dingtalk','wechat']}); }});
    }
    return realFetch.apply(window, arguments);
  };
  chCur = 'wechat';
  loginChannel().then(function(){
    var img = document.querySelector('#chqrimg');
    window.__qr = {done:true, polls:n,
      src: (img && img.getAttribute('src')) || '',
      hidden: !!(img && img.hidden),
      msg: (document.querySelector('#chmsg')||{}).textContent||'',
      open: document.querySelector('#cmask').classList.contains('on')};
    window.fetch = realFetch;          /* 收工：把真 fetch 装回去 */
    loadChannels();                    /* 状态回真 —— 后面几步还在用 CH */
  }).catch(function(e){
    window.__qr = {done:true, polls:n, err:String(e)};
    window.fetch = realFetch;
  });
  return 'started';
})()
"""

def _judge(r: dict, box: dict, disk: dict, api: dict) -> list[dict]:
    drag = r.get("drag") or {}
    gear = r.get("gear") or {}
    ver = r.get("ver") or {}
    # 密文项的值（真 DOM 里读回来的）。读不出来就是 None —— 那时不该算过。
    try:
        secvals = json.loads(box.get("chSecretVals") or "[]")
        qrr = json.loads(box.get("qrRoute") or "{}")
        qrf = json.loads(box.get("qrFlow") or "{}")
        # 读不出来 = 收集器没装上（或这一轮没跑到收尾）→ 不算过，不给假绿
        jserrs = json.loads(box.get("jsErrors") or "null")
    except ValueError:
        secvals = None
        qrr = {}
        qrf = {}
        jserrs = None
    return [
        {"name": "有页面的程序是两栏，中缝有抓手",
         "ok": bool(r.get("hasPane") and r.get("hasGutter"))},
        {"name": "往左拖 120px，对话真的变宽 120px", "ok": drag.get("delta") == 120,
         "detail": str(drag)},
        {"name": "宽度记住了（localStorage，按程序分开）", "ok": str(drag.get("saved")) == "500",
         "detail": str(drag.get("saved"))},
        {"name": "拖过头被夹住（不许窄到读不了）", "ok": r.get("dragMin") == 300,
         "detail": str(r.get("dragMin"))},
        {"name": "双击复位到 380", "ok": r.get("afterReset") == 380,
         "detail": str(r.get("afterReset"))},
        {"name": "页面没有横向溢出（没有东西被挤出窗口）",
         "ok": (r.get("docW") or 0) <= (r.get("winW") or 0)
               and (r.get("chatRight") or 0) <= (r.get("winW") or 0),
         "detail": f"docW={r.get('docW')} winW={r.get('winW')} chatRight={r.get('chatRight')}"},
        {"name": "工具调用默认收起：整组没展开、列表不占地方",
         "ok": r.get("groupOpen") is False and r.get("listDisplay") == "none",
         "detail": f"{r.get('groupOpen')} / {r.get('listDisplay')}"},
        {"name": "收起时只留一行摘要（N 次工具调用）",
         "ok": "2 次工具调用" in str(r.get("summary")), "detail": str(r.get("summary"))},
        {"name": "收起时正文不占地方（display:none）", "ok": r.get("rowDisplay") == "none",
         "detail": str(r.get("rowDisplay"))},
        {"name": "点一下整组 → 列出每一次调用",
         "ok": r.get("groupOpenAfterClick") is True and r.get("listDisplayAfter") == "block",
         "detail": f"{r.get('groupOpenAfterClick')} / {r.get('listDisplayAfter')}"},
        {"name": "展开组之后，每一项的正文仍然收着（两段式，别一次全摊）",
         "ok": r.get("rowDisplayAfter") == "none", "detail": str(r.get("rowDisplayAfter"))},
        {"name": "再点某一项 → 那一项的正文才露出来",
         "ok": r.get("toolOpen") is True and r.get("rowDisplayTool") == "block",
         "detail": f"{r.get('toolOpen')} / {r.get('rowDisplayTool')}"},
        {"name": "重绘不丢：整段重画之后，用户点开的那一项还开着",
         "ok": r.get("toolStillOpen") is True},
        {"name": "两项都在（没有把别的调用弄丢）", "ok": r.get("rows") == 2,
         "detail": str(r.get("rows"))},

        # -- 设置入口 --------------------------------------------------
        {"name": "左栏里有 ⚙，而且它在**左下角**（贴着栏底）",
         "ok": bool(gear) and gear.get("inRail") and gear.get("bottom", 0)
               >= gear.get("railBottom", 0) - 60 and gear.get("left", 99) < gear.get("railW", 0),
         "detail": str(gear)},
        {"name": "⚙ 不是程序（没有 pid，不混进程序那一列）",
         "ok": bool(gear) and gear.get("isProgram") is False,
         "detail": str(gear.get("isProgram"))},
        {"name": "点 ⚙ → 设置面板真的打开（display 不是 none）",
         "ok": r.get("maskOpen") is True and r.get("maskDisplay") == "grid",
         "detail": f"{r.get('maskOpen')} / {r.get('maskDisplay')}"},
        {"name": "面板里只有一个地址字段，且预填当前值",
         "ok": r.get("prefill") == r.get("stateUrl") == START_URL,
         "detail": f"{r.get('prefill')} / {r.get('stateUrl')}"},
        {"name": "打开时焦点就在那个字段上",
         "ok": r.get("focusOk") is True},
        {"name": "坏地址当场报错（不是静悄悄吞掉）",
         "ok": box.get("badShown") is True and "只支持" in str(box.get("badText")),
         "detail": str(box.get("badText"))},
        {"name": "坏地址没有改动任何东西（界面里的地址还是旧的）",
         "ok": box.get("urlAfterBad") == START_URL, "detail": str(box.get("urlAfterBad"))},
        {"name": "好地址保存成功，并说清了「在重连」",
         "ok": box.get("savedShown") is True and "重连" in str(box.get("savedText")),
         "detail": str(box.get("savedText"))},
        {"name": "地址真的落盘了（config.json）", "ok": disk.get("url") == NEW_URL,
         "detail": str(disk.get("url"))},
        {"name": "GET /api/settings 与落盘一致", "ok": api.get("url") == NEW_URL,
         "detail": str(api.get("url"))},
        {"name": "界面里的地址跟着变了（不用刷新）",
         "ok": box.get("stateUrlAfter") == NEW_URL, "detail": str(box.get("stateUrlAfter"))},
        {"name": "再打开面板，预填的是**新**地址",
         "ok": box.get("prefillAgain") == NEW_URL, "detail": str(box.get("prefillAgain"))},
        {"name": "连不上时状态行如实说（不是假装已连上）",
         "ok": "连不上" in str(box.get("statusText")) or "正在连接" in str(box.get("statusText")),
         "detail": str(box.get("statusText"))},
        {"name": "Escape 能关掉面板",
         "ok": box.get("closedByEsc") is True},

        # -- 标题行上那一行版本号（第63轮）----------------------------------
        {"name": "设置面板里画出了版本号，而且真的看得见（不是 display:none）",
         "ok": bool(ver.get("visible")) and ver.get("inDialog") is True,
         "detail": str(ver)},
        {"name": "它在标题行的右半边（一行小字，不是新的一格设置项）",
         "ok": (ver.get("left") or 0) > (ver.get("dlgLeft", 0) + ver.get("dlgRight", 0)) / 2
               and (ver.get("right") or 1e9) <= (ver.get("dlgRight", 0) or -1),
         "detail": f"ver {ver.get('left')}..{ver.get('right')} / "
                   f"dlg {ver.get('dlgLeft')}..{ver.get('dlgRight')}"},
        {"name": "写的号就是服务端说的那个（界面不自己知道版本）",
         "ok": bool(ver.get("stateVer"))
               and str(ver.get("text") or "").find(str(ver.get("stateVer"))) >= 0,
         "detail": f"text={ver.get('text')!r} state={ver.get('stateVer')!r}"},
        {"name": "形状是 vX.Y.Z（人能一眼认出「这是版本」）",
         "ok": re.match(r"^v\d+\.\d+\.\d+", str(ver.get("text") or "")) is not None,
         "detail": str(ver.get("text"))},
        {"name": "读不到版本时如实说「版本未知」（不拿一个常量顶上）",
         "ok": r.get("verUnknown") == "版本未知"
               and str(r.get("verRestored") or "").startswith("v"),
         "detail": f"unknown={r.get('verUnknown')!r} restored={r.get('verRestored')!r}"},

        # -- 频道（设置里那一节，第68轮）------------------------------------
        # 第82轮起是**三**行：A2A 也是这个设置页里的一条频道（别人连进来那条路）。
        # 这条门盯的是「每一行都真画得出来」，所以数字跟着频道表走才对。
        {"name": "设置页里有「频道」三行（钉钉 / 微信 / A2A）",
         "ok": box.get("chanRows") == 3, "detail": str(box.get("chanRows"))},
        {"name": "状态字说得出「未配置」（不空白，也不假装已连接）",
         "ok": "未配置" in str(box.get("chanState")),
         "detail": str(box.get("chanState"))},
        {"name": "有「管理」可按（不是一行死字）",
         "ok": box.get("chanOpened") is True},
        {"name": "设置页写着怎么换话题（/new + /help），且真在页面上看得见",
         "ok": "/new" in str(box.get("chanHint"))
               and "/help" in str(box.get("chanHint"))
               and box.get("chanHintShown") is True,
         "detail": str(box.get("chanHint"))[:120]},
        {"name": "设置页写着能收图、能发文件，且把「钉钉发不回附件」写在明处",
         "ok": "图片" in str(box.get("chanHint"))
               and "钉钉发不回附件" in str(box.get("chanHint"))
               and box.get("chanHintShown") is True,
         "detail": str(box.get("chanHint"))[:160]},
        {"name": "点「管理」→ 抽屉真的打开（display 不是 none）",
         "ok": box.get("chOpen") is True and box.get("chDisplay") == "grid",
         "detail": f"{box.get('chOpen')} / {box.get('chDisplay')}"},
        {"name": "钉钉那页三个字段（两个凭据 + 卡片模版 ID）",
         "ok": box.get("chFields") == 3, "detail": str(box.get("chFields"))},
        {"name": "钉钉抽屉里摆着「用卡片回话」的开关，且默认不勾（额外支持，不是默认）",
         "ok": box.get("chCardShown") is True and box.get("chCardChecked") is False,
         "detail": f"{box.get('chCardShown')} / {box.get('chCardChecked')}"},
        {"name": "「投放后收尾」那格**不在页面上**（第80轮起内建：AI 卡片必须收尾）",
         "ok": box.get("chNoCardFinal") is True,
         "detail": str(box.get("chNoCardFinal"))},
        {"name": "「先投一张处理中」那格也不在（内建：消息一到就该有反馈）",
         "ok": box.get("chNoCardProg") is True,
         "detail": str(box.get("chNoCardProg"))},
        {"name": "密文项在真页面里也是空的（只有一个，且是空的）",
         "ok": bool(secvals) and len(secvals) == 1
               and all(v == "" for v in secvals), "detail": str(secvals)},
        {"name": "「群里 @ 才回」默认就是勾上的（拍板的那一条）",
         "ok": box.get("chAtOnly") is True},
        {"name": "「回调地址」那块彻底没了（Stream 模式不需要公网地址）",
         "ok": box.get("chNoCallback") is True},
        {"name": "钉钉那一页没有二维码（只有微信要扫码）",
         "ok": box.get("chQrHidden") is True},
        {"name": "微信那一页一个输入框都没有（绑定靠扫码，不靠填表）",
         "ok": box.get("chWxFields") == 0, "detail": str(box.get("chWxFields"))},
        {"name": "微信那页整个「卡片模式」开关都藏了（它没有卡片这条路）",
         "ok": box.get("chWxCardHidden") is True, "detail": str(box.get("chWxCardHidden"))},
        {"name": "微信那页同样没有「投放后收尾」/「先投处理中」这两格",
         "ok": box.get("chWxNoCardFinal") is True
               and box.get("chWxNoCardProg") is True,
         "detail": f"{box.get('chWxNoCardFinal')} / {box.get('chWxNoCardProg')}"},
        {"name": "微信那一页有「扫码绑定」按钮和二维码的位置（真页面里看得见）",
         "ok": str(box.get("chWxBtn")).strip() in ("扫码绑定", "重新扫码")
               and box.get("chWxQrShown") is True,
         "detail": f"{box.get('chWxBtn')!r} / qr={box.get('chWxQrShown')}"},
        {"name": "点微信「管理」→ 抽屉真的打开（同一处曾因一句 id 拼错静默不弹）",
         "ok": box.get("chWxOpen") is True, "detail": str(box.get("chWxOpen"))},
        {"name": "微信那页的说明字真写进去了（扫码提示，不是空行）",
         "ok": "再点一次" in str(box.get("chWxNote")),
         "detail": str(box.get("chWxNote"))[:80]},
        {"name": "A2A 那页五个字段（registry / 卡片名 / 对外地址 / 固定端口 / 同步等多久）",
         "ok": box.get("chA2aFields") == 5, "detail": str(box.get("chA2aFields"))},
        # 第84轮：用户问「为什么说话像卡住，直到回复才恢复」。等多久本来写死在
        # 代码里（45 秒），现在它是**人能改的一格** —— 画不出来就等于还是写死的。
        {"name": "A2A 那页真有「同步等多久」一格（留空 = 45，0 = 只回 working）",
         "ok": box.get("chA2aWaitShown") is True,
         "detail": f"val={box.get('chA2aWaitVal')!r}"},
        {"name": "A2A 的状态行是服务端说的实况：真页面里带着 9100–10000 的端口",
         "ok": (box.get("chA2aInfoShown") is True
                and "监听" in str(box.get("chA2aInfo"))
                and any(f":{p}/" in str(box.get("chA2aInfo"))
                        for p in range(9100, 10001))),
         "detail": str(box.get("chA2aInfo"))[:160]},
        {"name": "A2A 那页没有「群里 @ 才回」（它没有群可 @）",
         "ok": box.get("chA2aAtHidden") is True, "detail": str(box.get("chA2aAtHidden"))},
        {"name": "A2A 那一页点得开，且标题写着 A2A（不是把上一页的抽屉照抄过来）",
         "ok": "A2A" in str(box.get("chA2aTitle")), "detail": str(box.get("chA2aTitle"))},
        {"name": "「验一下」在 A2A 上说清了它验的是注册（不是「测一下凭据」）",
         "ok": "注册" in str(box.get("chA2aTestLabel")),
         "detail": str(box.get("chA2aTestLabel"))},
        # 第83轮：用户截图里，A2A 抽屉里露着钉钉的三样东西。属性 `hidden=true` 一直
        # 是对的，画面上全是假的（`#cmask .chk{display:flex}` 赢了 UA 那条）。
        # 所以这三条**只认几何**：画得出来就是红。
        {"name": "A2A 那页「@ 才回」**真看不见**（属性为 true 不算数 —— 作者样式赢过 [hidden]）",
         "ok": box.get("chA2aAtShown") is False, "detail": str(box.get("chA2aAtShown"))},
        {"name": "A2A 那页「用卡片回话」真看不见（卡片模式是钉钉的东西）",
         "ok": box.get("chA2aCardShown") is False,
         "detail": str(box.get("chA2aCardShown"))},
        {"name": "A2A 那页「扫码绑定」真看不见（它不靠扫码建立信任）",
         "ok": box.get("chA2aQrShown") is False, "detail": str(box.get("chA2aQrShown"))},
        {"name": "A2A 抽屉里只剩「启用」一格（钉钉的三样一个都没漏进来）",
         "ok": box.get("chA2aChkShown") == 1, "detail": str(box.get("chA2aChkShown"))},
        {"name": "微信那页不再画「@ 才回」（平台不给这个字段：点了没反应的开关不该画）",
         "ok": box.get("chWxAtShown") is False, "detail": str(box.get("chWxAtShown"))},
        {"name": "微信那页把「群里怎么回」说清楚了（服务端的 room_note 搬上了屏）",
         "ok": "不给" in str(box.get("chWxRoomNote")),
         "detail": str(box.get("chWxRoomNote"))[:120]},
        {"name": "整轮点下来没有一次回调抛异常（有 = 人看到的就是「点了没反应」）",
         "ok": jserrs == [], "detail": str(box.get("jsErrors"))[:300]},
        {"name": "取消能关掉抽屉，设置面板还在（回到上一层，不是整页塌掉）",
         "ok": box.get("chClosed") is True and box.get("maskStillOpen") is True},
        {"name": "点「扫码绑定」：进度先到、图后到 → 界面**等到图**（修前 400ms 就退出）",
         "ok": (lambda q: isinstance(q, dict) and q.get("done") is True
                and not q.get("err") and q.get("hidden") is False
                and "/api/channels/qr?name=wechat" in str(q.get("src")))(qrf),
         "detail": str(box.get("qrFlow"))[:300]},
        {"name": "图出现之后那句话换成「用微信扫这张码」（不是一直挂着进度）",
         "ok": "用微信扫这张码" in str((qrf or {}).get("msg")),
         "detail": str((qrf or {}).get("msg"))[:120]},
        {"name": "二维码那条路由真打一次不崩（没码时 404 + 一句人话，不是 500）",
         "ok": (lambda q: isinstance(q, dict) and q.get("status") in (200, 404))(qrr),
         "detail": str(box.get("qrRoute"))[:200]},

        # -- 对话闸门（忙时禁发 / 按得动停止）------------------------------
        *[{"name": n, "ok": ok, "detail": d} for n, ok, d in _judge_gate(box.get("gate") or {})],
    ]


def _judge_gate(g: dict) -> list[tuple[str, bool, str]]:
    """对话闸门的事实判据。全是渲染之后才成立的东西：按钮文字、disabled、
    输入框里的字、真发出去的请求、气泡里留下什么。"""
    idle = g.get("idle") or {}
    sending = g.get("sending") or {}
    busy = g.get("busy") or {}
    running = g.get("running") or {}
    stopping = g.get("stopping") or {}
    cancel = g.get("afterCancel") or {}
    down = g.get("afterLinkDown") or {}
    return [
        ("空闲时按钮是「发送」且可点",
         idle.get("label") == "发送" and idle.get("disabled") is False, str(idle)),
        ("忙碌时输入框仍可编辑（字是人的东西，收走的只是「现在能送出去」）",
         g.get("taEditable") is True and g.get("taDisabled") is False,
         f"editable={g.get('taEditable')} disabled={g.get('taDisabled')}"),
        ("按下发送后按钮变「发送中…」且不可点",
         sending.get("label") == "发送中…" and sending.get("disabled") is True, str(sending)),
        ("忙时按回车/点发送：一个字都不提交（没多出一条消息）",
         g.get("busyAdded") == 0, f"新增 {g.get('busyAdded')} 条"),
        ("忙时也不清空输入框（被拒的那句不会凭空消失）",
         busy.get("ta") == "这句要留在框里", str(busy.get("ta"))),
        # 原来这里有一条「回车没在框里插进一个换行」——**它永远为真**：
        # dispatchEvent 造出来的 KeyboardEvent 是 untrusted 的，Chromium 不会为它
        # 执行默认的文本插入，`ta.value` 根本不可能多出一个换行，所以这条断言
        # 无论代码怎么写都绿。真正能证伪的是上一条「一个字都不提交」，那条在。
        ("服务端受理后按钮**原地**变「停止」（还是那一枚，也没多出一枚）",
         running.get("label") == "停止" and running.get("disabled") is False
         and g.get("btnIsSameNode") is True
         and g.get("btnCountRunning") == g.get("btnCountIdle"),
         f"{running} / 同一枚={g.get('btnIsSameNode')} "
         f"按钮数 {g.get('btnCountIdle')}→{g.get('btnCountRunning')}"),
        ("停止键是红的（.stop）", "stop" in str(running.get("cls")), str(running.get("cls"))),
        ("点停止 → 前端真的打了 /cancel（原来全文件调用过 0 次）",
         any("/cancel" in u for u in (g.get("cancelUrls") or [])), str(g.get("cancelUrls"))),
        ("正在停止时按钮不可点（防连点）",
         stopping.get("label") == "正在停止…" and stopping.get("disabled") is True, str(stopping)),
        ("被停止的那一轮：已产出的内容**保留**（删掉等于撒谎）",
         g.get("keptText") is True and cancel.get("label") == "发送", str(cancel)),
        ("停下来之后：答案留着，并记一行说清「这不是你请求的停止」",
         "不是你请求的停止" in str(g.get("stopNote"))
         and "答案留在上下文里" in str(g.get("stopNote"))
         and g.get("stopNoteIsNote") is True,
         str(g.get("stopNote"))),
        ("服务端说「这一轮不算数」（retracted）→ 塌成一枚记号，写「不计入上下文」",
         "不计入上下文" in str(g.get("retractText")) and g.get("retractNew") == 1,
         f"{g.get('retractText')!r} 新增={g.get('retractNew')}"),
        ("被撤的那一轮里在飞的卡标「已中断」（不会再有 call.result）",
         g.get("retractTool") == "已中断", str(g.get("retractTool"))),
        ("一字未产出的那一轮不留空气泡（否则像「答了但内容丢了」）",
         g.get("emptyBubbles") == 0, f"空气泡 {g.get('emptyBubbles')} 个"),
        ("一字未产出时换成一行「已停止…」小字", str(g.get("lastText") or "").startswith("已停止"),
         str(g.get("lastText"))),
        ("连接断了自动解锁（否则界面永久「运行中」，只能重启）",
         down.get("label") == "发送" and down.get("disabled") is False, str(down)),
        # ocr 第一轮评审补的三条（每条都是一个「屏幕上看不见但确实丢东西」的形状）
        ("中途进页面（没见过 turn.started）也接住终态里的那段回答",
         g.get("midJoinText") is True and g.get("midJoinAdded") == 1,
         f"接住={g.get('midJoinText')} 新增={g.get('midJoinAdded')} 条"),
        ("删掉一条消息后，流式写入仍指向原来那一条（索引要跟着挪）",
         g.get("curAfterDrop") == "正在写的回答", str(g.get("curAfterDrop"))),
        ("没跑完的卡被停：标「已中断」，且**不说**撤回（那时它是假话）",
         g.get("toolInterrupted") is True and g.get("retractDelta") == 0
         and "撤回" not in str(g.get("stopNoteNoTool") or ""),
         f"已中断={g.get('toolInterrupted')} 新记号={g.get('retractDelta')} "
         f"note={g.get('stopNoteNoTool')!r}"),
    ]


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--no-relaunch" not in args:
        code = qa.relaunch_in_active_session(
            [sys.executable, "-X", "utf8", "-m", "agentworkspace.uiprobe", *args, "--no-relaunch"])
        if code is not None:
            return code

    name, visible = qa.station()
    print(f"[界面行为] 窗口站 {name}（可见={visible}）", flush=True)

    ws = workspace()
    host = qa.Host(["--serve", "--open", "probe", "--workspace", str(ws)])
    try:
        box = _probe(host.port)
        disk = json.loads((ws / "config.json").read_text(encoding="utf-8"))
        api = qa._get(host.port, "/api/settings") or {}
    finally:
        host.close()

    if box.get("error"):
        print(f"[界面行为] 没跑成：{box['error']}", flush=True)
        return 1

    r = box.get("result") or {}
    checks = _judge(r, box, disk.get("aaas") or {}, api or {})
    bad = 0
    for c in checks:
        if c["ok"]:
            print(f"  ok  {c['name']}", flush=True)
        else:
            bad += 1
            print(f"  !!  {c['name']}   {c.get('detail', '')}", flush=True)

    qa.OUT.mkdir(parents=True, exist_ok=True)
    (qa.OUT / "ui-probe.json").write_text(
        json.dumps({"checks": checks, "raw": r, "box": box, "disk": disk, "api": api},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{'全绿' if bad == 0 else '有失败'}：{len(checks) - bad} 项过 / {bad} 项不过；"
          f"原始数据 {qa.OUT / 'ui-probe.json'}", flush=True)
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
