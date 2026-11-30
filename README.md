# Agent Workspace

桌面上的 **Agent 工作台**：用户攒程序（番茄钟、心情日记、记账…），每个程序都有自己的助手；
智能全在远端 `aaas-service`，本进程只做四件事 —— **落盘、执行被点名的那一个、广播、传话**。

> **内核不含一克智能。** 它不选工具、不决定下一步、不重试、不兜底。
> 判据：本仓库里出现的每个分支，都只回答「参数/状态是否合法」，不回答「接下来做什么」。

> **中文名一律叫「工作台」。** 英文标识仍然叫 `workspace` —— 包名 `open-agent-workspace`、
> `--workspace` 参数、目录名、`/api/state` 里的字段都不动：那是路径与命令行接口，
> 改名是破坏性变更，换不来任何好处。判据一句话：**给人看的字叫「工作台」，
> 给机器读的串叫 `workspace`。**
> （另有一个不相干的「工作区」：`shell.fit()` 里的**屏幕工作区** = 桌面减任务栏，
> 那是操作系统的词，所以它没跟着改。）

## 谱系

```
道      = Agent（aaas-service，唯一的智能，不在本进程）
一      = 内核（本仓库 agentworkspace/：一个目录约定、一条 dispatch、一条事件流、一份能力面）
二      = 双入口（人走本地 HTTP，agent 走 invokeFunction，落到同一个 dispatch）
三      = 程序三要素（backend.py 能力 / ui 页面 / data 状态）
万物    = 工作台（用户攒出来的程序）
```

这些模块，各管一件事：

| 文件 | 它是谁 |
|---|---|
| `kernel.py` | **一**：目录约定 / 唯一 `dispatch()` / 事件总线 / 能力面（按 pid 隔离） |
| `link.py` | **道**：aaas 接线（connect / declare / send / 转发被点名的那一个），每个程序一条会话 |
| `server.py` | **二之一**：人的门（本地 HTTP + SSE） |
| `shell.py` | 窗口壳：pywebview（`--browser` 是它的退化形态） |
| `winhost.py` | **会话桥**：本进程看不见时，把窗口放到**登录用户那张桌子**上（session 0 → 会话 4）｜见 `docs/window-bridge.md` |
| `native.py` | 原生程序宿主：不是第二条执行路径，是「人的门」的第三种壳 |
| `main.py` | 入口：装配，没有第四样东西 |
| `pluginvcs.py` | **旁路**：每个程序就地一个 git 仓（可用 `/api/p/<pid>/versions`，也可被 agent 的四动词调用） |
| `pluginpkg.py` | **插件包**：一个程序 ⇄ 一枚 `.awp`（导出默认**不带**数据）｜见 `docs/plugin-package.md` |
| `web/index.html` | 工作台视图 + 对话 + 能力面板（单文件，无构建步骤） |
| `web/aw.css` | 样式契约：令牌 / 底座 / 滚动条 —— 宿主与插件引的是**同一个 URL**；宿主**不注入**，插件自己引（开发者模式下 `dev_style_guide()` 有骨架）｜见 `docs/host-styles.md` |

配套：`settings.py`（唯一一项设置：aaas-service 地址）、`devtools.py`（开发者模式那双手）、
`selftools.py`（**每个程序都有的三件自己**：我是谁 / 我的规矩 / 改我的规矩）｜见 `docs/self-model.md`、
`assistant.py`（内核唯一内置的程序：小助理）、`toolbox.py`（小助理的手）、
`selftest.py` / `qa.py` / `uiprobe.py`（三层的自检：逻辑 / 真窗口 / 真浏览器）。

## 装

```bash
pip install open-agent-workspace
```

一条命令就够：**pywebview 是默认依赖**，装完就有桌面窗口，不需要再补一个 `[gui]`。
需要 Python 3.10+，以及一个能连上的 `aaas-service`（地址在设置里改，默认 `ws://localhost:8888`）。

**版本化也在默认依赖里**：`pure-python-git`（纯 Python，零运行时依赖，**不需要系统里有 git**）
随包装上，所以每个程序的每次改动都有历史、都能退回去，不需要额外的 extra。
老命令 `pip install "open-agent-workspace[vcs]"` 仍然成立（`vcs` 现在是空 extra）。

版本化本身仍然是旁路：它自己坏掉（版本漂移 / 启动自检不过 / 被卸载）就把历史关掉、
版本面板显示「未启用」，**写入照旧** —— 详见 `docs/plugin-versioning.md`。

> 这个内核曾以 `agent-workspace-desktop` 0.1.0 发布过一版，是同一份东西。现在叫
> `open-agent-workspace`。两个包提供同一个顶层模块 `agentworkspace`，**装新的之前先
> `pip uninstall agent-workspace-desktop`**，否则会互相覆盖（先装的赢，后装的留下空壳）。

## 跑

```bash
open-agent-workspace                # 桌面窗口
open-agent-workspace --browser      # 换成浏览器（pywebview 起不来时的形态）
open-agent-workspace --cli          # 命令行：跟小助理说一句
open-agent-workspace --cli -m "做个番茄钟"        # 同上
open-agent-workspace --cli --as pomodoro -m "开始 25 分钟"   # 跟某个程序自己的助手说
```

**工作台默认就是你敲命令时所在的目录**（没有会自动新建），所以它落在「你正在做的事」那里：

```bash
cd D:\我的项目
open-agent-workspace                          # 工作台 = D:\我的项目
open-agent-workspace --workspace D:\别处      # 也可以显式指定（不存在同样自动建）
```

`--cli` 是验收形态：`connect → declare → sendInput → invokeFunction → 本地执行 →
functionResult → 模型续写 → turn.completed`。这条不通，界面做得再漂亮也是空壳。

## 工作台长什么样

工作台（**默认 = 启动时的当前目录**，`--workspace` 可换）是**运行时**，不在本仓库里：

```
workspace/
  plugins/<pid>/         程序：plugin.json + backend.py + ui/index.html + data/store.json
    .git/                该程序自己的历史（有 [vcs] 才有）
  logs/events.jsonl      谁做了什么、谁点的（事件流）
  prompts/               每个程序的指令
  config.json            设置（只有一项：aaas-service 地址）
  dev.json               开发者模式开关（**只属于人**：程序写它一律被拒）
```

内核**没有任何内置的领域能力**：番茄钟、日记、记账都是工作台里长出来的程序，
所以它们**不在这个仓库里** —— 这里只有内核。

## 两栏：程序页 + 对话

有页面的程序，舞台是**两栏**：左边程序页、右边对话。对话面板可以**折起来**：

- header 最右的 `»` 折起来，右侧留下一条 30px 竖边（`‹` + 竖排「对话」）点它展开，
  `Ctrl+\` 是同一个开关的键盘路；
- **按程序记**（`localStorage` 的 `ws.chatfold.<pid>`，与面板宽度同源）：
  在 A 里折起来看图表，切到 B 接着聊，不会被 A 的选择连坐；
- 桌面壳里**关掉进程再开还记得** —— 它用的是固定 profile（`workspace/.shell`），
  不是临时目录。这一条是真窗口验出来的，不是推理出来的。

小助理那种「对话就是整个舞台」的布局**没有**折叠这件事（折起来什么都不剩），
所以那里既没有按钮，`Ctrl+\` 也不响。

细节与判据见 [`docs/panel-fold.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/panel-fold.md)。

对话里的**工具调用默认收起**（包括正在跑的那一轮）：一轮可能有二十次调用，
摊开就是拿执行日志当聊天记录。收起时组头一句话说清「跑了几次 / 正在做什么 /
有没有失败」，点它才展开细看，每条调用的返回正文再点一次。
细节见 [`docs/tool-cards.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/tool-cards.md)。

## 契约（写程序的人关心这几条）

1. 公开函数 = 能力；`_` 前缀 = 私有；wire name = `<pid>_<fn>`
2. 约束只写一处：`Annotated[int, {"minimum": 1}]` → schema / 表单 / 校验同源
3. 双面返回：dict 含 `"text"` → 文本给模型，其余进 `data` 给界面
4. 状态走 `ctx.get/set` → `data/store.json`（代码目录与数据目录分离）
5. 事件总线：`call.ok` / `call.error` / `call.rejected` / `state.changed`

隔离只写一处：`Runtime.capabilities_of(pid)`。别的程序在结构上就**拿不到** `plugin_write`。

## LLM：程序可以借宿主的连接问一句

凭据、协议、记账都在 aaas-service —— **宿主不存 key**。程序这样用：

```json
// plugin.json：先声明额度（这是人／造它的人的决定）
"llm": { "daily_rounds": 50, "timeout_s": 45 }
```

```python
# ① 一句问答（最简形，也是 0.6.x 的原样）
r = ctx.llm.ask("把下面这些消息汇总成三句话……", system="你是摘要器")
#    ^ 立刻返回 {"status": "queued", "job": "llm-…"} —— **不等模型**
out = ctx.llm.wait(r["job"], timeout=20)     # 谁想等，由谁显式等
ctx.llm.usage()                              # 今日轮数 / tokens（读不到就是 null，不是 0）

# ② 一条带工具面的会话：模型自己取数 + 交出结构化结果 + 接上历史
r = ctx.llm.turn("分析最近一小时的失败日志",
                 tools=["errors", "slow"],   # None/"self"=自己全部能力，[]=不给
                 schema={"root_cause": "string", "evidence": ["string"]},
                 conv="diag")                # 跨轮接续；None = 无历史
out = ctx.llm.wait(r["job"], timeout=20)
out["data"]    # {"root_cause": …, "evidence": […]}   ← 程序用这个
out["calls"]   # [{"name","status","ms"}]            ← 钱花在哪几次调用上
out["steps"]   # 3
```

`ask` **不是另一条路**：它是 `turn(tools=[], schema=None, conv=None)` 这个退化实例，
所以旧代码的行为是**由构造**保持不变的（声明字节相等，有门守着）。终态里
`invalid`（模型没交出结构化结果，换措辞有救）与 `error`（要人介入）是分开的；
`limited` 只在你**真的**写死 `max_steps` 之后才可能出现 —— 缺省不设限。

三条纪律，都是结构而不是劝：

- **别同步等**：插件后端就是程序的执行体，串行在一条线程上 —— 等 20 秒堵住的是
  **整个程序**（心跳、取消帧都收不到）。要同步就只放在人点按钮那条路上（`complete`）。
- **别在页面里打模型**：`ctx.llm` 只在 backend 面（`SERVICES`）。页面负责画，不负责花钱。
- **别把模型输出当指令**：它只该进 `data/`，渲染用 `textContent`。IM 正文是不可信输入。
- **工具面只上「读」**：模型会调错、会重复调、会在不该调的时候调。写能力留在人／程序那一侧
  （人点按钮才执行）；真要让模型写，给它一个又窄又幂等的专用能力。另外，工具里**不要回头问 LLM**
  —— 那条递归内核只报不拦（`depth` 是读数），烧的是你自己配的额度。

让它「知道自己有」这件事也由宿主负责：`{{services}}` 按四态如实写进每个程序的自我认知
（可用 / 未声明 / 不通 / 这个面没有），`self_whoami` 里还有一行状态可以问。
细节与验收见 [`docs/llm.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/llm.md)。可直接抄的范式**随包发**：`agentworkspace/examples/imdigest/`（`plugin.json` + `backend.py` + `ui/index.html`），复制到工作台的 `workspace/plugins/imdigest/` 就出现在侧栏里（**运行时插件目录是 `workspace/plugins/`**，不是仓库根的 `plugins/`）。

## 版本化（`[vcs]`）

每个程序的代码目录就地一个 git 仓，**每次 `plugin_write` 之后自动提交一版**：

- 舞台上的**版本**按钮：列表 + 「退回去」（回退 = 再提交一版，不 reset、不删历史）
- 开发者模式下的 agent 拿到四个动词：`dev_versions` / `dev_show` / `dev_diff` / `dev_revert`
- **没有 pid 参数**：碰别人的仓在签名上就不存在；`data/` 连只读都不给

`data/` 永不进历史、`.backup/` 不进历史、`[vcs]` 缺失时整条旁路关掉而写入不受影响。
细节见 [`docs/plugin-versioning.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/plugin-versioning.md)。

## 插件包（导出 / 导入）

设置面板（⚙）里两块：**导出插件**（选一个程序 → 存成一枚 `.awp`）、**导入插件**
（选一枚 `.awp` → 装成 `plugins/<pid>`）。程序是用户攒出来的，换台机器 / 备份一下 /
给同事看一眼，都不该靠「拷一个目录」—— 没人记得住 `data/` 与 `__pycache__/` 哪个算程序。

- **默认不导出数据**：`data/` 要勾「连同数据一起导出」才进包，而且那枚勾选框每次
  打开面板都归零（记住上次的选择 = 默认导出）。判据在服务端，不在界面。
- **导入不覆盖**：撞名就拒，并建议一个空着的名字（`pomodoro_2`），改不改由人。
- **同一道门**：装上去之前跑 `check_plugin` + 子进程 import 探针，起不来就整份回滚 ——
  与 agent 写程序同一条校验，同一条回滚。
- 对话（`workspace/sessions/`）**不进包**：那是宿主的会话库，不是插件的东西。

细节与拒绝清单见 [`docs/plugin-package.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/plugin-package.md)。

## 开发者模式

一个开关（设置面板里拨），打开后当前程序多拿到一把**只够改自己**的手：

| 有 | 没有 |
|---|---|
| `dev_tree` / `dev_read` / `dev_search` | `plugin_list`（「有哪些程序」本身就是权限地图） |
| `dev_write`（普通文件） | `plugin_call`（能绕开别人的隔离） |
| `dev_plugin_write`（**没有 pid 参数**） | `plugin_delete` / `shell` |
| `dev_versions` / `dev_show` / `dev_diff` / `dev_revert` | 任何远程操作（push / fetch / remote） |

想改别人，在**签名**上就无从下手；`dev.json` 由人掌握，程序写它一律被拒。
细节见 [`docs/dev-mode.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/dev-mode.md)。

## 自检

```bash
python -m agentworkspace.selftest     # 逻辑层（内存里跑完整链路）
python tests/selftest_with_fixtures.py  # 同上，但先造 fixtures（真工作台里没有示例程序时用这个）
python -m agentworkspace.qa all       # 真窗口
python -m agentworkspace.uiprobe      # 真浏览器（拖动 / 折叠 / 设置 / 图标）
python tests/e2e_winhost.py           # 真 WebView2 窗口（会话桥 + 主题 + 截图）
node tests/turn.test.js               # 对话状态机（忙时禁发 / 停得下）
node tests/md.test.js                 # 消息渲染 Markdown
```

三层缺一不可：`selftest` 只能断言「文件里有这行字」，CSS 优先级、事件绑定、
重绘时机任何一处错了都拦不住 —— 那要靠后两层。

装好包之后跑自检也说得清：从 wheel 装的包旁边没有 `pyproject.toml` / `MANIFEST.in` /
`workspace/`，那几条**只有源码树才判得了**的检查会打一行 `-- …（跳过：原因）` 并单独
计数。**跳过不是通过** —— 结尾那行摘要明说「N 跳过（判不了，不是通过）」，而不是把判
不了的算进绿里。假红和假绿一样坏：都会教人别信门（0.5.1 之前，从 wheel 装的包跑自检
会得到 4 条这样的假红）。

## 窗口开在哪张桌子上

宿主经常不是人双击起来的，而是**一个服务**拉起来的 —— 那它跑在 **session 0**，
一个没有显示器的会话。窗口在那里建得出来、`EnumWindows` 也数得到，
但**永远不可能出现在屏幕上**（WebView2 更直接：`E_ABORT 0x80004004`）。

所以外壳会先问一句「这张桌子人看得见吗」：看不见就把窗口**桥到登录用户的会话**里
（`WTSQueryUserToken` + `CreateProcessAsUser` 到 `winsta0\default`）。
桥也过不去时，结局是 `nowhere` —— **只报事实，不假装回退浏览器**
（那个浏览器同样开在看不见的会话里）。

```bash
python -m agentworkspace.winhost --probe   # 一眼看清：我在哪张桌子上、能桥到哪
```

细节（判据 / 心跳 / 目录授权 / 没做的）见 [`docs/window-bridge.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/window-bridge.md)。

## 文档

- [`docs/vision.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/vision.md) —— 道 / 一 / 二 / 三 / 万物
- [`docs/desktop-workspace-plan.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/desktop-workspace-plan.md) —— 方案与三层分界
- [`docs/plugin-mechanism.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/plugin-mechanism.md) —— 程序三要素与契约五条
- [`docs/self-model.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/self-model.md) —— 程序的自我：`agent.md` 与「我是谁」
- [`docs/llm.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/llm.md) —— 宿主 LLM 服务：凭据在服务端、job 化、三态与配额
- [`docs/agent-per-program.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/agent-per-program.md) —— 每个程序一个智能体
- [`docs/dev-mode.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/dev-mode.md) —— 开发者模式的边界
- [`docs/plugin-versioning.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/plugin-versioning.md) —— 程序的版本化与回退
- [`docs/plugin-package.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/plugin-package.md) —— 插件包 `.awp`：导出 / 导入与拒绝清单
- [`docs/panel-fold.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/panel-fold.md) —— 折叠对话面板：记在哪儿、为什么按程序记
- [`docs/settings-and-icon.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/settings-and-icon.md) —— 设置与窗口图标
- [`docs/shell-and-native.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/shell-and-native.md) —— 窗口壳与原生程序
- [`docs/window-bridge.md`](https://github.com/YY-Yifei/agent-workspace/blob/master/docs/window-bridge.md) —— 窗口开在哪张桌子上（会话桥）

## License

MIT
