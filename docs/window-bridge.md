# 窗口开在哪张桌子上（会话桥 v1）

这份文档只回答一个问题：**当这个宿主不是人双击起来的、而是一个服务拉起来的时候，
窗口怎么才能出现在人眼前。**

答案是 `agentworkspace/winhost.py`。它不碰内核、不碰执行路径，只做一件事：
**把「开一个窗口」这件事放到另一张桌子上执行。**

---

## 一、这不是配置问题，是物理问题

Windows 从 Vista 起把「服务」和「人」切开：

- 服务跑在 **Session 0**，那是一个**没有显示器**的会话；
- 它的窗口站（如 `Service-0x0-3e7$`）上 `WSF_VISIBLE` 永远是 0；
- 窗口可以在那里被创建、`EnumWindows` 也数得到，但**永远不可能出现在屏幕上**。

WebView2 更严格：Chromium 在非交互窗口站上建不出合成器，
`CreateCoreWebView2ControllerAsync` 直接返回 **`E_ABORT (0x80004004)`**。

旧行为在这件事上是**三重谎**：

1. 在本进程里开窗 → 必然失败，但失败要等满 `LOAD_TIMEOUT`（12 秒）才判出来；
2. 判出来之后回退 `webbrowser.open` —— 而**浏览器也开在 session 0**，人一个像素都看不见；
3. 程序在日志里写「回退浏览器」，看起来已经尽力了。

现在这件事有了第四个态：`nowhere` —— **桥也过不去**，那就只报事实（把 URL 打出来），
不假装回退。把「回退」这个词用在一件人看不见的事情上，就是第三种谎。

## 二、桥的形状

```
   本进程（SYSTEM / session 0）
        │  WTSQueryUserToken(4)                     ← 需要 SeTcbPrivilege
        │  CreateProcessAsUser(lpDesktop="winsta0\\default")
        ▼
   子进程（用户 95875 / session 4 / WinSta0\Default）   ← 人的桌面
        └── pywebview → WebView2 真窗口 → 页面
```

三件必须做的事，缺一件就是「起不来 / 起来了也看不见」：

1. `WTSQueryUserToken(session_id)` —— 拿那个人在那个会话里的 primary token；
2. 把 `SeAssignPrimaryTokenPrivilege` / `SeIncreaseQuotaPrivilege` **拧开**（默认是关的）；
3. `lpDesktop = "winsta0\default"` —— 不指定的话，进程会落在我们自己的
   （不可见）窗口站上，白起。

子进程就是同一个包：`python -m agentworkspace.winhost --child --url …`。

## 三、两个进程之间只有文件

不共享管道、不共享内存 —— 跨会话继承句柄是另一类麻烦，而文件最容易判断、
最容易留痕。窗口起不来的时候，那个 json 就是唯一的现场。

| 文件 | 谁写 | 作用 |
|---|---|---|
| `window.json` | 子进程 | 握手：`ok` / `ua` / 会话 / 窗口站 / `wsf_visible` / `why` |
| `window.log` | 两边 | 现场：子进程的 `stdout`/`stderr` 也接到这里 |
| `window.stop` | 父进程 | 「请关窗」 |
| `window.beat` | 父进程 | 心跳（见第五节） |

**握手不是自夸，是它查自己得来的**：`session` / `station` / `wsf_visible`
都是子进程在自己的进程里 `GetProcessWindowStation` 读出来的。

## 四、交给另一个用户进程的目录，必须对他可写

这一条是这一轮最贵的一个 bug（相位二抓到的）：

`tempfile.mkdtemp` 造出来的目录，DACL 只有 `SYSTEM / Administrators / OWNER RIGHTS`。
我们（SYSTEM）随手建的目录，**登录用户连 `stat` 都不许**。于是：

- 子进程写不出握手与日志；
- 子进程读不到心跳，`watch()` 里那句 `beat.exists()` 抛 `PermissionError`，
  看门狗线程当场死掉，窗口就永远开着；
- 父进程看到的是「40 秒没 loaded」，**真相跟渲染一点关系都没有**。

修法两条，缺一不可：

1. `grant(dir, sid)`：用 `icacls <dir> /grant *S-1-5-21-…:(OI)(CI)M`，
   **用 SID 不用用户名**（与本机语言、改名都无关）。`storage`（profile 目录）
   与 `workdir` 都要授 —— 只授 `workdir` 时，子进程死在
   `webview.start(storage_path=…)`。
2. 子进程侧：**profile 放哪是装潢，窗口能不能开是功能**。profile 建不出来就
   记一行、退回 pywebview 的临时 profile，别把窗口一起丢掉。

## 五、不许留孤儿窗口：心跳

父进程死了（服务被停、宿主被 kill），窗口必须自己关掉 —— 否则人的桌上会留下一个
关不掉的窗口。

「看住父进程 pid」这条路走不通：**用户身份的进程打不开 SYSTEM 进程的句柄**
（access denied）。那是「不知道」，不是「死了」；把它当成死了，桥来的窗口刚开就自己关。

所以用**心跳文件**：父进程每 2 秒摸一下，子进程 15 秒没见着就自己关。
两边都读得懂，又不需要任何权限。`alive(pid)` 只在「确定」时才下结论：

- `WAIT_OBJECT_0` → 死了；
- `OpenProcess` 失败且错误是 `87 / 1168`（没有这个进程）→ 死了；
- 其它失败（含 access denied）→ **不知道**，不动作。

## 六、判据（写死的地方）

| 名字 | 判据 |
|---|---|
| `interactive()` | `WSF_VISIBLE` **且** 窗口站是 `WinSta0` **且** 会话 ≠ 0 |
| `pick_session()` | 状态 `Active` + 有用户名 + **真拿得到 token**；多个时控制台优先 |
| 结局 | `ok` / `blank` / `unavailable` / `nowhere` |
| 非 Windows | 一律 `interactive() = True`（那边没有这件事，不拿桥去搅） |

`pick_session` 是**纯函数**，所以「Disconnected 会话的 token 也是 token 但窗口
人看不见」这类判断可以被断言，而不必靠看图。

`token_ok` 是**实测**的：真的调一次 `WTSQueryUserToken` 再关掉。查得到用户 ≠ 拿得到 token。

## 七、怎么验

三层，缺一不可：

| 层 | 命令 | 验什么 |
|---|---|---|
| 逻辑 | `python -m agentworkspace.selftest` | 选会话 / argv / 握手解析 / `shell.run` 的三条分支（stub 掉 winhost **真跑**） |
| 真窗口 | `python tests/e2e_winhost.py` | 真服务器 + 真 WebView2 + CDP 观察 + 截图；产品路径 `python -m agentworkspace.main` 与「父进程被 kill 后窗口自己关」 |
| 门里带一把 | `AW_WINDOW_E2E=1 python -m agentworkspace.selftest` | 把上面那份 e2e 挂进自检（默认跳过 —— 它要一台有交互桌面的机器） |

e2e 判的是**那个窗口**，不是那行代码：`UA` 里有 `Edg/`、窗口站在 `WinSta0`、
`wsf_visible` 为真、`--aw-bg` 解析出颜色、`::-webkit-scrollbar` 规则在那份文档里、
字真的能选中、主题翻转后插件页跟着翻、截图不是一片纯色、真窗口里没有 JS 报错。

`skip ≠ pass`：没有交互桌面时自检打的是 `--`，不是 `ok`。

## 八、没做的（如实写在这里）

1. **只挑一个会话**：有多个 Active 会话时选控制台那一个，不做「每个登录用户各开一窗」。
2. **不提升权限**：桥用的是那个人自己的 token，不做 UAC 提升；服务身份拿不到 token
   就报 `nowhere`，不尝试别的路子。
3. **不跨平台**：Linux / macOS 没有「服务会话与桌面会话隔离」这件事，`interactive()`
   恒为真，桥那一段不会被走到。
4. **不做剪贴板 / 拖拽跨会话**：那是另一个问题，且需要完全不同的机制。
5. **没验过的**：这台机器只有**一个**登录会话（session 4）。多会话、RDP 断开重连、
   多人同时登录这几种情形，代码里有判据（`Disconnected` 不算 `Active`），
   但**没有实测**过。
