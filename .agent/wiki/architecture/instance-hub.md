# 实例 Hub（子进程无端口形态）· 机器级单例管理面（2026-12-11，用户裁定第三版，施工牌 p_a5937f79）

> 一句话：机器级单例 hub（默认 `0.0.0.0:9100`，唯一监听端口）以**子进程**形态管理各 repo 的
> agt 实例——实例不再各自绑端口，由 hub 拉起并以"hub 连接模式"出站 WS 注册；页面↔hub 走
> HTTP/WS，hub↔实例走桥 WS 双向转发；消息激活拉起、启停全手动、离线历史 hub 直读。
>
> 实现：`src/instance_hub.py`（单文件常驻）+ `src/chat.py --hub`（实例 headless 形态）+
> `src/server.py` transport 层（`set_bridge_sink`）+ `src/static/hub.html`（管理页）。
> 冒烟：`test/test_instance_hub.py`（13 用例隔离全绿）。

## 形态总览

```
浏览器（hub 形态页面 /<fixed-dir>/，注入 window.__AGT_HUB__）
   │  HTTP / WS /ws/page/<repo>
   ▼
InstanceHub（aiohttp，9100，机器级单例）
   │  桥 WS /ws/instance/<repo>（hello/event/rpc_resp ⇄ send_message/rpc/shutdown）
   ▼
agT 实例子进程（chat.py --hub …，headless：不绑 HTTP server，agent 主循环照常）
```

- **无端口实例**：实例由 hub `subprocess` 拉起（`python -u chat.py --hub ws://127.0.0.1:9100/ws/instance/<fixed-dir> --workspace <path>`，`-u` 无缓冲——取证教训见后记五；cwd=workspace，Windows CREATE_NO_WINDOW）。`--workspace` 在 chat.py 模块顶部**任何重量级 import 之前**早期 chdir——`real_tools.WORKSPACE`/`session.REPOS_DIR` 都是 import 期快照，晚 chdir 全指错。
- **消息激活**：页面向某 repo 发消息时 hub 才拉起对应实例（等 hello 注册总超时 600s + 0.5s 轮询——进程死亡 <1s 提前检出、装配慢不杀；轻仓库冷启典型 10-60s、重仓库可达 2-5 分钟，页面先显"🚀 正在唤醒…"）。同一激活链也被「新建工作区」复用（后记十）——新目录建页后发首条消息即走此链拉起首轮。
- **不自动杀**：启停全手动（hub 管理页按钮 / `POST /api/instances/<id>/start|stop`），无 idle 回收（用户裁定）。stop = 桥内 shutdown 优雅退 → 3s 不退 terminate → 再 3s 不退 kill。
- **注册表真源**：扫 `repos_root()`（~/.agt/repos/*，目录名 = workspace 路径编码，`session._repo_key` 同规则：`D:\AI_Usings\Agt` → `D--AI_Usings-Agt`）+ `_origin.txt`（编码真值，解码优先）+ `~/.agt/hub/state.json`（repo→pid/last_active/mode 持久化，**无端口池**——用户裁定取消）。手工 HTTP 模式实例只登记（`POST /api/instances/<id>/register`）不重复拉起。⚠️ scan 恢复语义只属于启动时刻——运行期轮询绝不覆写活句柄（后记五真凶 B）。新 repo 目录也可经 `POST /api/repo_create` 创建收编（后记十）。
- **并发安全**：per-repo `asyncio.Lock`（同 repo 并发激活只拉一次；Lock 不可重入——`send_message` 激活链持锁直调 `_start_instance_locked`，不得走公开入口二次抢锁）；拉起前探活（桥 online / proc 存活 / state.json pid）防重复。

## 桥协议（hub↔实例注册 WS 上的 JSON 帧）

完整 schema 见 `instance_hub.py` 模块 docstring（唯一真源）。要点：

| 方向 | type | 语义 |
|---|---|---|
| 实例→hub | `hello` | 首帧注册（repo/workspace/pid/version/model/models/first_run）；hub 标 online、唤醒 start 等待者 |
| 实例→hub | `event` | agent 事件流——**复用 server.py 现有事件 JSON 格式**，前端渲染代码零改动 |
| 实例→hub | `rpc_resp` | 对 `rpc` 的响应（`_handle_user_input` 经 `_send` 适配器产出的事件对象），hub 按 rid 定向回发发起页面 |
| 实例→hub | `ping`/`pong`、`bye` | 30s 应用层心跳；优雅退出预告 |
| hub→实例 | `send_message` | 用户消息注入（转 raw 帧走 `_handle_user_input`，忙闲路由/斜杠命令/@派活全复用） |
| hub→实例 | `rpc` | 页面 WS 的 JSON action 帧原样分发（rid/raw/page_id） |
| hub→实例 | `shutdown` | 优雅停机（work_q 哨兵 + agent.shutdown 后退出） |

稳定性：aiohttp WS 级 heartbeat=30 + 应用层 ping；实例断连 5s 重连（重发 hello）；hub 侧
`proc.wait()` 任务感知子进程退出 → 清理句柄 + 页面断连提示。

## transport 层抽离（杜绝双实现漂移）

设计红线是"HTTP 模式与 hub 桥模式共用同一套 handler"。落地为**最小抽离**而非大重构：

- `server._handle_user_input(ws, agent, raw, queue, loop, registry, client)` 本来就与
  aiohttp/FastAPI 解耦（只依赖传入的 `ws.send_text`）——hub 模式直接复用它，`ws` 参数换成
  `_BridgeWSAdapter`（捕获 `_send` 输出 → 经 `rpc_resp` 上行 hub）。页面全部 action
  （insert_message/load_session/current_history/expand_history/approval_response/spec_decision/
  switch_agent/…）在桥模式下**免费全量可用**，零复制。
- 事件广播：`server.set_bridge_sink(fn)` 注入传输无关出口——`_broadcast` 在「无 WS 客户端
  即 return」**之前**先过 sink（hub 模式下 sink 是唯一出口；HTTP 模式 sink=None 零开销）。
- 实例侧全局注入态与 `start_server` 同款（`_agent/_work_q/_state/_workspace`），worker 线程、
  inbox 泵、信号兜底与 web_main 一致；唯独不 start_server / 不开浏览器 / 不跑渲染环。
- P0 之外：hub 对未桥接的 `/api/*` 一律 501 `{"error": "hub 形态不支持…（P1 桥接待办）"}`。

## 离线历史 reader（实例没启动也能看）

`GET /api/history?repo=X[&session=Y]`：hub 进程内**惰性** import `session`，走
`Session.load`（惰性化链路）+ `to_history`——与活实例同一份渲染代码；分档切片口径对齐
`server._history_event`（当前档 + `_HIST_INITIAL=60` 兜底 + favorites）。小 LRU（3 session，
键含 events/meta mtime——盘上变了自动失效）。重活经 `asyncio.to_thread` 不堵事件循环；
冷态大会话最坏十几秒，前端走 loading 提示。页面离线时发 `current_history` 同样走这条链路
（hub 直接渲染回页面，实例全程不用醒）。

## 消息激活链（P0 闭环）

页面文本 → hub 查注册表 → 未跑则拉起子进程（等 hello ≤600s，0.5s 轮询：进程死亡 <1s 提前检出、进程活着=装配慢不杀——旧 120s 一刀切见后记五）→ 消息经桥 WS 注入（`_handle_user_input` 文本路径：忙→插话队列 / 闲→work_q 开新轮）→ 事件流经 sink→桥→hub→页面 WS 原样回传。审批请求（approval_request 事件 + approval_response action）同链路双向转发，无需特判。

## WebUI 双形态兼容（同一份 index.html）

- hub 代服务 `src/static`：`/` → `hub.html` 管理页；`/<fixed-dir>/[path]` → 实例页面
  （index.html **注入 `window.__AGT_HUB__={repo,via}` 到 `</head>` 前**——必须早于主脚本
  执行，connectWS 在解析期就读它；判重不能用"文本含 __AGT_HUB__"——探测代码自身引用它）。
- 前端探测：`window.__AGT_HUB__` 存在 → WS 连 `/ws/page/<repo>`（hub 全权转发）；不存在 →
  原样 `/ws` 直连。事件格式两形态一致，`onWSMessage` 零改动；发文本/审批/会话切换等全部
  走同一套 `ws.send`——hub 侧拦截分发。
- hub 形态下未桥接的 fetch（/api/status、/api/plugins、schedules/services/dash/设置页等）
  收 501 → 前端既有容错降级（提示"直连模式可用"语义）；P1 再做管理端点桥接。
- hub 另服务页面依赖的静态件：/icons/{name}、/api/i18n、/i18n/engine.js、/manifest.json。

## hub 管理页（src/static/hub.html）

repo 实例子进程列表卡（状态灯 online/进程在/离线 + pid + 内存(psutil) + 模型/版本 + 最近活跃）+ ▶启动/⏹停止按钮 + 🗂会话列表（`/api/sessions` 离线可读）+ 历史预览弹窗（`/api/history` 渲染轮次）+ **底部固定 dock**（`#dock` fixed，2026-12 布局重排见后记十一）——左大蓝按钮「新 工 作 区 ↗」（弹原生文件夹选择器 → 收编 → 新页签开实例页，见后记十/十一）+ 右侧发送栏（repo 下拉 + 消息输入 + 「发送并唤醒」离线自动唤醒 `POST /api/instances/<id>/message`）。3s 轮询刷新。

## CLI 入口

`agt hub [--port 9100] [--host 0.0.0.0]`（chat.main 分流，对齐 `agt mcp`/`agt plugin` 先例）。
常驻不自动退出——它管子进程生命周期，空闲自关会造成实例孤儿。子进程日志落
`~/.agt/hub/logs/<repo>.log`（拉起超时可查）。

## 与 vector_hub 的分工（两个"hub"互不相干）

| | instance_hub（本页） | vector_hub |
|---|---|---|
| 管什么 | agt **实例进程**生命周期 + 页面↔agent 转发 | 全机共用一份 **embedding 模型**（HTTP 无状态 /embed） |
| 形态 | 常驻（子进程管理者，不自关） | 空闲自关（idle-timeout，无连接可探活） |
| 协议 | 桥 WS 双向（事件流/消息注入/rpc） | HTTP 请求-响应 |
| 端口 | 9100（唯一监听端口） | 8097（默认） |

## P1 待办（本期红线外，引用 2026-12-11 讨论结论）

1. ~~**管理端点桥接**~~：✅ 已落地（2026-12-11，commit d39d834）——未注册 `/api/*` 经
   **HTTP 桥转发**（Referer 定位 repo → 在线实例进程内执行 → rid 回填发起页面）接管，
   P0 的 501 一刀切 `api_fallback` 已删；见后记六。
2. **自动回收/idle 杀**：用户裁定本期全手动；若做，需先解决"agent 空闲时仍有
   schedule/services/bg_task 状态"的误杀判据（今日讨论：空闲≠可杀，碎片残留问题）。
3. **turn 级休眠/轮边界释放**：前轮讨论结论——hub 路线成立（本页落地）后再议。
4. 桥模式限制：子 Agent 事件的 target 过滤退化为全页面广播（hub 模式 `_clients` 恒空）；
   ~~页面重连无事件重放（前端 current_history 重取兜底）~~ ✅ 已闭环（2026-12-13，
   commit 7fac73d——断连窗口 `_replay` 重放缓冲，见后记十八）；~~watchdog 未接入
   headless 形态~~ ✅ 部分闭环（2026-12-11/13——页面侧看门狗两形态共用 + hub 侧
   僵尸页签清扫 + 事件链根因修复，见后记八/十五/十八；headless 实例进程内的
   agent_watchdog 仍未接入，属后记十五口径外）。
5. **端口冲突**：dashboard（`agt-web --dashboard`）默认也是 9100——同机共存需错开
   `--port`（本期未做互斥探测）。

## 验证（2026-12-11 施工轮）

- 冒烟 6/6：注册表扫描解码 / start-stop-status（重复拉起防护+并发只拉一次+manual 不重拉）/
  离线历史渲染（events+meta → to_history 断言）/ 消息激活转发闭环（mock 实例子进程回声）/
  桥 WS 断连清理（offline + 页面提示 + 可再唤醒）/ headless 桥循环（mock agent：
  rpc list_sessions 经 `_handle_user_input` 共用链路往返 + shutdown 优雅退出）。
- 回归：cache_boundaries / reasoning_db / reasoning_condense / toollog_db / toollog_shared /
  lazy_memory / insert_message_images / remote_msg_dedup / tier_shape_split / team_recent_first
  全绿（34 passed）。
- playwright 双形态：hub 形态（管理页 401 repo 卡片渲染；`/<repo>/` 页面 WS 连上
  `/ws/page/<repo>`、**离线历史真实渲染** 2617 轮会话最新 13 轮）；直连形态（无注入、WS
  URL 原样 `/ws`、无新增 JS 错误）。
- 施工期修掉的三个实锤 bug：① `ws_instance` 替换 start 等待中的句柄致 ready 事件错位
  （30s 假超时）；② `send_message` 持锁再调 `start_instance` 二次抢同一把不可重入 Lock →
  激活链死锁；③ `__AGT_HUB__` 注入 `</body>` 前晚于主脚本执行 → 探测永远 null（改注入
  `</head>` 前）。

## 后记：验收复核独立闭环（2026-12-11，主 Agent 复核，commit 45571ef 已推送）

worker 交付后主 Agent 独立复核四项全过，本轮收官：

- **提交核验**：`45571ef`（7 文件 +2072 行），`origin/main = HEAD = 45571ef`——已推送；`git show --stat` 确认 server.py 只含本施工 2 个 hunk（+21，transport 抽离），工作区并行流改动（38 文件）零卷入、原样保留。
- **冒烟独立复跑**：`pytest test/test_instance_hub.py` → **6 passed**（注意：直跑脚本 `python test/test_instance_hub.py` 无输出是脚本式测试的缓冲怪癖，验收一律以 pytest 口径为准）。
- **⚠️ 真实 LLM 链路未验**：冒烟⑥用 mock agent 验证桥循环；`chat.py --hub` 真装配（真 LLM 激活一轮）尚未实测——用户验收时建议挑一个 repo 走一遍管理页激活链。
- **repos 目录膨胀（数据治理，非代码问题）**：真实 repos 根已积累 **401 个目录**（大量 pytest/explore 临时 workspace 残留），管理页卡片爆炸——建议清理 `~/.agt/repos`（清理前先列清单过目）。
- 端口 9100 冲突实锤：本机 9100 已被占用（dashboard 或其他进程），共存需 `agt hub --port` 错开——与 P1-5 同源，本期互斥探测未做。


## 后记二：管理页两实锤修复——实例卡按最后活跃倒序 + 离线态模型下拉框全局兜底（2026-12-11，用户实锤，commit 704d869）

纯 hub 后端改动（`src/instance_hub.py` +20/-2），前端零改动；需**重启 hub 进程**生效。

### ① 实例卡排序：repo 名字母序 → 最后活跃倒序

- **根因**：`list_status()` 原按 `sorted(self.repos)` 字母序——管理页卡片与底部激活条的 repo 下拉顺序与活跃度无关。
- **修法**：改按 `-(last_active or 0.0)` 倒序，同级按 repo 名稳定（从未活跃的垫底）：
  ```python
  sorted((self.status(r) for r in self.repos),
         key=lambda d: (-(d.get("last_active") or 0.0), d.get("repo", "")))
  ```
- 两处消费面自动跟随（同一 `list_status` 单源）。

### ② 模型下拉框恒空：离线握手不带 models

- **根因**：hub 代发的 system 消息只在**实例在线**（有 hello）时带 `models`；离线浏览（hub 形态主场景之一）只发一行 text——前端 `case 'system'` 无 `m.models` 可渲染，`#modelSel` 恒空。
- **修法**：新增 `_models_view_sync()`——models 是 `~/.agt/models.json` 的 **AGT_HOME 全局配置**（不随 repo 变），hub 进程可直读（实测 18 个模型）：
  - 离线握手：text + `models` 兜底填充（`current_model` 留空不预选——实例唤醒后 hello 会带真实当前模型）；
  - 在线握手：`hello.models` 为空时也回退同一来源（`h.hello.get("models") or _models_view_sync()`）。
- 离线选模型仅为预选，发消息唤醒实例后即真实生效。

### 验证

- `test_instance_hub` 冒烟 6/6（改后重跑）；排序逻辑单测：活跃 999s / 100s / 从未活跃三 repo → `['repo-c', 'repo-a', 'repo-b']` ✅。
- 提交只含 `src/instance_hub.py`——工作区并行流 38 文件零卷入。

## 后记三：实例启动即崩 offline——插件 sys.path 污染 × hub_main 晚 import server 命中影子副本（2026-12-11，用户实锤，commit fb2a8e5）

用户报告「启动 agent 后不一会儿又 offline 了」。崩溃日志实锤：`AttributeError: module 'server' has no attribute 'set_bridge_sink'`（chat.py hub_main，两次启动都崩在此）→ 实例启动即崩 → hub `_watch_exit` 感知进程死亡 → 标 offline。

### cwd 排除（先澄清）

cwd **确实传了**（instance_hub.py spawn `kwargs = {"cwd": str(workspace), …}`），但与本案无关——Python 脚本模式下 cwd 不进 sys.path（`sys.path[0]` = 脚本目录）。最小探针实验：完全复现 spawn 条件（cwd=D:\AI\SY_Keys、脚本在 dev src）跑裸 `import server`——解析正确。真凶不在启动环境，在**进程内执行顺序**。

### 污染链（四步）

1. hub_main 的 `build_agent` 加载插件 → SY_Keys 的 **steamkey 插件** backend.py 执行 `sys.path.insert(0, workspace根)`（为 import keyledger 等项目模块——**合法插件行为，不该禁**）；
2. workspace 根**恰好有个同名 `server.py`**（steamkey 自己的 FastAPI 服务，无 `set_bridge_sink`）；
3. hub_main 的 `import server as _srv` 在 **build_agent 之后** → PathFinder 按 sys.path 顺序扫，sys.path[0] 已被 insert 成 workspace → **命中影子副本** → AttributeError → 进程崩；
4. hub 感知子进程退出 → offline。

最小污染实验复现：模拟 `sys.path.insert(0, workspace)` 后再 import → `server.__file__` 指向 workspace 影子副本、`has set_bridge_sink: False` ✅ 机制坐实。

### 为什么 web 模式天然免疫

web_main 的 `from server import …` 在 build_agent **之前**——server 先钉进 `sys.modules`，插件之后怎么污染 sys.path 都不影响（`sys.modules` 命中即短路，PathFinder 不再出手）。hub_main 是新写的 worker 代码，import 放晚了，没对齐 web 模式的顺序。

### 修复（commit fb2a8e5，已推送）

`src/chat.py` hub_main 顶部（MCP/build_agent 之前）提前 `import server as _srv` 钉住 sys.modules，附注释说明原委；下方原 import 处改为复用 `_srv`。

### 验证与附带说明

- e2e：hub API start SY_Keys → **30s 注册 online=true**（pid 556、模型、内存），20s 后二次核查仍在线——越过原崩溃点。
- ⚠️ **修复在实例侧即时生效**（chat.py 每次 spawn 现读磁盘）；但**常驻 hub 进程需重启**才能加载 hub 侧新代码（当时 hub pid 6812 仍跑旧版——`/api/instances` 返回字母序而非后记二的 last_active 倒序即为佐证）。
- 诊断手法沉淀：疑似 import 解析问题 → 最小污染实验（复现 sys.path 条件直接验证 `module.__file__`），比读代码猜测快得多。

## 后记四：实例 online 后标题变「(当前会话)」——hub_main 缺 --resume 会话恢复链（2026-12-11，用户实锤，commit 201fd54）

用户报告：hub 页面里实例 `E--Programs-comfy` 一从 offline 变 online，会话标题就从真实名字退化成 `(当前会话)`。

### 根因链

`(当前会话)` 出自 `src/server.py` `_history_event` 的兜底 `s.name or "(当前会话)"`（L2965）。完整链条：

1. **离线时**：hub 的离线 reader 直接读磁盘最近 session 渲染历史 → 标题是真实会话名 ✓；
2. **实例 online 后**：页面改向实例拉 `current_history` → 实例回的是**自己内存里的 session**；
3. `hub_main`（src/chat.py）缺 web_main 的 `--resume` 双件套（`_apply_resume_arg` + `_recover_restart_env` 都没调）→ hub 拉起的实例开的是**无名新 session** → `s.name` 为空 → 标题劣化。

即：不是 hub 转发问题，是实例侧根本没恢复会话——离线时看到的有名会话，上线后被实例的无名新 session 顶掉。

### 修复（commit 201fd54，已推送，+9 行）

对齐 web_main 位序补双件套（src/chat.py hub_main）：

- `build_agent` 前：`_apply_resume_arg(["--resume"], WORKSPACE)`——挑本 repo 最近活跃 session（mtime 最新且 events 非空）转 `AGT_RESTART_SESSION` env；
- `worker.start()` 后：`_recover_restart_env(...)` 消费——dispatch `/resume` 真恢复会话（该函数注释本就是为治同款 "(当前对话)" 标题症状设计的）；
- 桥未连时恢复广播被 sink 丢弃（holder q=None）无碍：页面连上 hub 后经 `current_history` rpc 拉到的已是恢复后的有名 session；
- 无活跃 session 时静默新开（与 web `--resume` 行为一致）。

### 生效方式

- **实例侧即时**：chat.py 每次 spawn 现读磁盘——hub 管理页对该实例 stop → start 即生效，不用重启 hub；
- **hub 进程仍需重启**才加载 hub 侧新代码（instance_hub.py 的后记二/三修复同理压在常驻进程里）。

### 教训

hub_main 作为 web_main 的「无端口精简版」，凡是 web_main 有的启动期链路（import 顺序见后记三、会话恢复见本条）都要逐一对账——精简时漏掉的每一步都会在运行时以不同症状冒出来。

## 后记五：重仓库冷装配 offline 双真凶根治——启动超时 120s 一刀切 + scan 覆写活句柄（2026-12-11，用户实锤，commits 82d56a7 + 6c7f81b）

用户报告「发送消息 2 分钟后又 offline 了」（comfy 实例，`E--Programs-comfy`）。排查出**两次死亡、两个独立真凶**，均已修复并 e2e 验证。

### 真凶 A：启动超时 120s 一刀切（commit 82d56a7）

- **根因**：hub 拉起实例后单次 `asyncio.wait_for(h.ready.wait(), 120s)` 就杀。comfy 重冷装配 ~2 分钟（7 个 MCP 含 npx/OAuth + 21MB 会话/13k 步 + 48 子 Agent + 收藏服务拉起），实例刚完成"按会话存档恢复模型"、hello 在途，120s 超时恰好触发 → terminate。**进程活着 = 装配慢，不是卡死**。
- **修法**：`_START_TIMEOUT` 120→600s + 改 0.5s **轮询等待**取代单次 wait_for：
  1. 进程装配中死亡 → **<1s 提前报错**（`_watch_exit` 已 detach + 通知页面，不重复清理）；
  2. 进程活着未注册 = 装配慢 → 继续等，不杀；
  3. 真超时杀之前，往实例日志写取证注记（时间/超时值/最后状态），不再留白。
- **取证教训（当场踩到）**：实例 stdout 块缓冲，被 terminate 时全部 print 丢失——死因一度无从查起（日志里只剩 npx stderr 与 logging 行；对照优雅退出的 run 全部 print 都在）。修复：spawn 加 `sys.executable, "-u"` 无缓冲 + `run_cli` 里 `sys.stdout.reconfigure(line_buffering=True)`——hub 的 `▶拉起/⏹退出/🔌断连` print 实时落日志。
- 页面提示同步：hub.html 发消息条 placeholder 改「轻仓库约 30s、重仓库冷装配可达 2-5 分钟」。

### 真凶 B：scan 覆写活句柄（commit 6c7f81b，fc09353 引入的回归）

- **根因**：`/api/instances` 页面每 3s 轮询调 `scan()`；fc09353（state.json 恢复历史句柄）版 scan **无条件**用 state 壳句柄覆写 `self.instances[name]`——proc/ws/hello/ready 全丢。后果链：hello 到达时 `ws_instance` 捡到的已是壳句柄 → 注册信号置位**壳**的 ready → `start_instance` 轮询苦等**原句柄**永远不置位 → 600s 超时把桥接完好的活实例杀掉。
- **铁证（两信号矛盾锁定）**：hub 日志打出 `✅ …已注册（pid 12604，模型 basalt）`，同一时刻 API 却显示 `online=false, model=""`——带 ws/hello 的真句柄被壳换掉。
- **修法**：scan 的恢复语义**只属于启动时刻**——`d.name not in self.instances` 才从 state.json 补壳，运行期轮询绝不覆写活句柄。
- 附带处置：被杀实例泄漏的 comfy_te 服务进程树清理、8388 端口释放。

### 验证（全绿）

- **冒烟 8/8**（6 原有 + 2 新回归）：
  - `test_scan_never_clobbers_live_handles`——断言 scan 前后句柄**对象同一性**（正是原 clobber 点）；
  - `test_start_early_death_detection`——mock 实例 1s 后 `exit(3)`，断言 <30s 检出报错且带 rc（不再白等满超时）。
- **e2e**：hub 以新代码重启（后台服务）→ POST start → comfy 装配 → hello 注册成功 → **连续 3 轮轮询（每轮都触发 scan，即原 clobber 点）全部 `online=True pid=13284 model=basalt` 稳定不漂移**。
- 实例日志顺带验证后记四修复生效：会话 `comfy-aigc`（2060 轮）自动恢复、RAG 预热 ✓。

### 教训（已入长期记忆）

1. **状态恢复逻辑必须先查内存活句柄**——恢复是"没有才补"的兜底，不是"有也替换"的覆写；
2. 被 3s 轮询端点调用的全量 scan 必须**幂等合并**，不得有破坏性副作用；
3. 「慢」与「死」要分开判：活性检测只在**进程死亡**时快速失败，装配慢给足预算。

## 后记六：P1 HTTP 桥转发——hub 未注册 /api/* → Referer 定位 repo + 在线实例进程内执行 + 回填（2026-12-11，用户实锤 media5060 按钮 501，commit d39d834；同日 6b521f7 启动崩溃修复）

触发：用户在 hub 页点 media5060 插件按钮（🖥 弹资源管理器开 `\\192.168.0.106\media5060` 共享）→ `POST /api/media5060/open` 落 hub 旧 501 一刀切 `api_fallback`。本次把 P1 待办第 1 条落地为**通用 HTTP 桥转发**。

### 机制（`src/instance_hub.py` + `src/chat.py`）

```
页面未注册 /api/* fetch
  → hub 按 Referer 首段定位 repo（_referer_ws：未知 repo 先 scan() 兜底）
  → 在线：请求打包 {"type":"http","rid","method","path","body_b64"} 上行桥 WS
  → 实例侧 chat.py dispatch_http 对着进程内 FastAPI app 执行（_srv.app）
  → 响应打包 {"type":"http_resp","rid","status","content_type","body_b64"} 下行
  → hub 按 rid 从 _pending_http（Future 表，_http_seq 发号）回填发起页面
  → 离线 / 缺 Referer：501 带唤醒提示文案
```

- 旧 501 一刀切 `api_fallback` 方法已删（留空档注释防误认）——同名后定义覆盖的隐患一并清除；
- **大 payload 两处放宽**：`ws_instance` 的 `max_msg_size=256MB`（aiohttp 默认 4MB 会把 `/api/asset` 视频等大响应直接断帧）+ `run_app` 侧 `client_max_size=512MB`；
- hub 自身已注册端点（管理页/离线历史等）不落此路径，桥转发只接未注册面。

### 6b521f7 事故（自造，如实记录）

把 `client_max_size` 误传给 `web.run_app`（它是 `web.Application` 的参数）→ **生产 hub
启动即崩，9100 宕机约 2 分钟**。冒烟 11/11 全绿没抓到（测试夹具不走 `run_cli` 真实
入口路径）。修复：挪到 `web.Application(client_max_size=…)` + 用真实入口重启验证。
**教训：启动路径改动必须走真实入口冒烟再上生产——「测试绿 ≠ 能跑」。**

### 验证

- 新增 `test_hub_http_bridge`：在线 + Referer → 实例侧 echo（method/path/body 全对）/ 离线 → 501 / 缺 Referer → 501；
- 冒烟 11/11 全绿；e2e：comfy 实例 `POST /api/status`、`GET /api/latest` 经桥 200 真数据。

### 生效范围

实例侧改动在 `chat.py` 启动路径——其它 repo 实例下次被 hub 拉起自动带上；hub 侧刷新即生效。

## 后记七：hub 模式插件路由挂载补齐——attached_app 恒空致 register_route 静默不落（2026-12-11，commit d55d4c6）

桥转发落地后 media5060 按钮从 501 变 FastAPI 格式 **404**——桥通了，但路由悬空（真因）：

- **根因**：插件 `register_route` 只在 `attached_app` 非空时挂载，`attached_app` 只由 `start_server` 设置——hub_main 无端口不起服务，插件后端路由从没挂上过（feedback/record/screenshot/webide/media5060 全悬空，此前没人从 hub 页点按钮所以未暴露）；
- **修复（commit d55d4c6）**：`hub_main` 补 `attach_routes(_srv.app)`（与 start_server 同款一行）；
- **验证**：实例日志 `[plugins] 已挂载 14 条插件路由（hub 模式）`；经桥 `POST /api/media5060/open` → 插件真响应（`{"ok":false,"error":"未知子目录…（可选 comfyui/in/out）"}` 参数校验体，证明进了插件 handler）；
- 机制详见 [插件 SDK](plugin-sdk.md) 同名章节。

## 后记八：WS 保活回声——页面 ping 由 hub 直答 pong + 前端半开看门狗联动（2026-12-11，用户实锤「前端不刷新」，commit 103f025）

用户实锤「跑着跑着前端不刷新、也没显示断线、emit 的消息收不到」——诊断指纹 = **半开连接死区**：TCP 路径已死但 close 帧走不到浏览器 → `onclose` 永不触发 → 状态点恒绿、重连永不启动、服务端广播全进僵尸连接。

hub 侧配套（commit 103f025）：页面 WS 收到 `{"action":"ping"}` 由 **hub 直答** `{"type":"pong"}`——不占桥带宽、离线态也不惊动实例；前端看门狗（每 15s 心跳 / 45s 无帧判半开重连 / autoReconnect 改 opt-out 默认开）在共用的 index.html 里，两形态同源。

完整机制、修复后时序、生效方式见独立页 **[WebUI WS 保活看门狗](../features/webui-ws-keepalive.md)**。

验证：生产 hub 实测页面 ws 发 ping → 5s 内收 pong；冒烟新增 `test_hub_page_ping_pong`（离线态页面 ws），全绿 10/10。另确认桥循环（hub↔实例）本有 except + 5s 重连，健壮——盲区只在浏览器↔hub/服务端这一段。

## 后记九：实例页子路由 404——页面别名路由 + window.open 自动加前缀（2026-12-11，用户实锤 /settings 404，commit 6188de5）

用户点实例页 dock 的「⚙设置」等按钮 → 打开 `http://localhost:9100/settings` → **全部 404**。

### 根因

实例页 dock 按钮全部 `window.open('/settings')` 这类**根绝对路径**——直连形态打到实例自己的服务没问题；hub 形态域名是 hub 端口（如 9100），hub 没有 `/settings` 路由 → 落进 `/{repo}/` 通配 → 按 repo 名解析失败 → 404。所有子页面（settings/editor/agents/stats/market/memory/wiki/wfdebug）同病。

### 修复（三层，前端页面零改动）

| 层 | 内容 |
|---|---|
| ① 页面别名路由 | `instance_asset` 加 `_PAGE_ALIASES`（与 server.py 根路由一一对应）：`/<repo>/settings\|editor\|stats\|market\|memory\|wiki\|agents\|wfdebug\|wf/monitor\|rag` → 对应 src/static 页面；`agents/<id>` → index.html（与 server.py `/agents/{agent_id}` 同语义：刷新后落在对应子 Agent 视图） |
| ② window.open 补丁 | `_serve_html_transform`（hub 代服务注入时）monkey-patch `window.open`：根绝对路径且非 hub 自有前缀（api/plugins-assets/i18n/icons/static）→ 自动加 `/<repo>` 前缀（`window.__AGT_ROOT__`）；`href="/"` 回主页链接同改。index、全部子页面、插件脚本统一治愈。子页面 `fetch('/api/...')` 不经 open，靠后记六的 Referer 桥转发，本来就已通 |
| ③ 杂项 | index.html 的 `/agents/<id>` 交互目标正则 `^/agents/` 放宽为兼容 hub 前缀；wf_monitor 页内三处根路径（monitor/wfdebug 跳转）改相对路径 |

### 验证

- 8 个别名页（settings/agents/worker/wf/monitor/market/stats/memory/editor/wiki）全 200 + hub 标记 + open 补丁注入；
- playwright 真页面：`/E--Programs-comfy/` 点 ⚙ 设置 → 新页签 `/E--Programs-comfy/settings`，标题「设置 · Agt」，页内 API 正常；
- 冒烟 12/12（新增 `test_hub_static_pages`）。

### 顺带发现：hub 重启连带杀掉它拉起的实例

`stop_service` 是进程树杀——hub 重启时把 comfy 实例陪着带走，hub 重启后实例卡显示 offline。非 bug：重新点开/发消息即自动唤醒（实测 24s 上线）。「hub 重启后自动重新收编存活实例进程」列为待裁定项。

## 后记十：新建工作区一键开会话——指定任意目录即开实例页（2026-12-11，用户提案，commit fdf5c12）

用户：hub 页底部「选已有 repo 激活」之外，更需要「**指定一个工作目录 → 打开新页面 → 发送提示词在该 workspace 拉起会话开始首轮交互**」。

### 实现

**后端 `POST /api/repo_create {workspace}`**（instance_hub.py `api_repo_create`）：

- 目录不存在自动创建（`mkdir parents`）；是文件/盘根/非绝对路径 → 400；
- repo 目录（`repos_root/<encode_workspace>`）+ `_origin.txt` 写**路径真值**——decode 不靠盘符启发式（路径含字面 `-` 时启发式会还原错，origin 是唯一真源）；
- `scan()` 收编 → 返回 `{ok, repo, url:"/<repo>/", created}`；已存在 repo **幂等**（同 repo、`created:false`）。

**前端 hub.html**：底部改两行——「新建工作区」输入框置顶为主入口（回车/按钮 → POST repo_create → `window.open` 新页签 + 刷新列表），原「激活已有」下移为 `sendbar2`。

**「发送提示词 → 拉起 → 首轮」零新增**：复用实例页现成离线激活链——页面发消息 → hub `send_message` → `start_instance`（spawn `cwd=workspace`，`--workspace` 早期 chdir）→ 桥注入 → agent 首轮。

### 验证（playwright e2e 全链）

1. hub 页输入 `D:\AI_Usings\hub-e2e-demo`（不存在）→ 自动创建 ✓；
2. 新页签打开 `/D--AI_Usings-hub-e2e-demo/`（repo key 正确编码）✓；
3. 发送「回复一个字：pong」→ 🚀 实例未运行正在唤醒 → ✅ 实例已连接（hub 桥模式）→ ✅ 消息已注入 → **qwen 回答 pong** ✓；
4. 冒烟 13/13（新增 `test_hub_repo_create` 五场景：含字面 `-` 目录的 decode 真值 / 幂等 / 盘根 / 文件路径 / 非 JSON 400）。

测试产物（临时 workspace + repo 注册目录）已清理。

## 后记十一：页面改左右双栏布局（2026-12-11，用户裁定参考截图，commit c5c6e67）

用户给目标布局截图：**左侧 repo 卡片窄列 + 右侧历史预览主区 + 底部 dock（左大蓝「新工作区 ↗」+ 右发送栏，无 repo 下拉）**。

#### 布局形态（hub.html 重写，API 零改动）

```
┌ header ────────────────────────────────────────────────┐
┌ #side 390px ──────┐┌ #main ──────────────────────────┐
│ .item 卡片（纵向） ││ #mainHead：历史预览 · repo/会话  │
│  名+状态点         ││   🟢/⚪ · workspace             │
│  workspace        ││  [🗂 切换会话] [打开实例页面 ↗]   │
│  pid·内存·模型·v  │├─────────────────────────────────┤
│  启动·活跃时间     ││ #pvBody（轮次渲染，滚动）        │
│  [▶启动]          ││  共 N 轮，本次渲染 M 轮           │
│  [⏹停止]          ││  第 n 轮 👤user / 🔧N步 / 🤖ans  │
│ （选中=绿框）      ││                                 │
┌ #dock ─────────────────────────────────────────────────┐
│ [新 工 作 区 ↗]  → repo 🟢  [消息输入…]     [发 送]     │
└────────────────────────────────────────────────────────┘
```

#### 交互语义

- **卡片点击选中**（`localStorage.hub_sel` 记住；刷新回填；选中项消失自动回退最近活跃；首次进入自动选最近活跃）；启停按钮 `stopPropagation` 不触发选中。
- **右侧预览**：选中即加载最近会话（`/api/sessions` 按 `created_at` 排序取最新 → `/api/history` 渲染）；「切换会话」弹原 modal 列表 → 主区渲染；「打开实例页面 ↗」跟随选中。
- **dock 发送**：目标=选中 repo（`→ repo 🟢/⚪` 徽标实时同步）；未选中时输入禁用；**发送成功自动打开该 repo 实例页新页签**（替代 alert）。
- 3s 轮询只重绘左列 + 头部状态，**不打断正在渲染的历史**。

#### Playwright 实测

双栏 390px + 46 卡片；自动选中最近活跃（`D--AI_Usings-Agt`）→ 预览 2 轮；点 comfy → 选中/预览/发送目标（`→ E--Programs-comfy 🟢`）三处同步 + localStorage 持久化。

验收证据截图（hub-new-layout.png，`browser_take_screenshot` viewport）：左列纵向卡片 + 右历史预览 + 底部 dock 与用户目标截图逐项对齐。

## 后记十二：新建工作区改原生文件夹选择器 + dock 布局重排（2026-12，用户给参照截图，commit 4d32741）

用户给出参照布局截图（左大按钮 + 右发送栏），要求「参考这个布局」——后记十的「新建工作区」由**手填路径**升级为**系统原生文件夹选择对话框**。

### 后端（src/instance_hub.py）

- 新增 `POST /api/repo_pick`（`api_repo_pick`）：子进程拉起 tkinter `filedialog.askdirectory`（`sys.executable` + `CREATE_NO_WINDOW` 隐控制台、对话框正常上桌面）→ 选定目录复用 `_register_workspace` 收编并返回 `{ok, repo, url}`；**取消 → 静默不报错**；对话框起不动（如无桌面会话环境）→ 返回错误，前端降级手填路径兜底。
- `_register_workspace(ws, created)` 抽公共：建 repo 目录 + `_origin.txt` 路径真值 → `scan()` 收编 → 返回 `(结果 dict, HTTP 状态码)`；已是已知 repo 幂等返回同 repo。`api_repo_create`（手填路径，`_validate_ws` 校验：绝对路径/非盘根/可解析）与 `api_repo_pick` 共享同一入口。

### 前端（src/static/hub.html）

- 旧两行 sendbar/sendbar2 撤除，改**单一底部 dock**：`#dock`（fixed bottom）内左 `#newWsBtn` 大蓝按钮「新 工 作 区 ↗」+ 右发送栏（`#sendRepo` repo 下拉 + `#sendText` + `#sendBtn` 发送并唤醒）。
- 点「新工作区」→ 先打 `/api/repo_pick` 弹框选目录 → 成功则 `window.open` 新页签 `/<repo>/` + 刷新列表；失败（取消/起不动）→ 退回手填路径输入兜底。
- 「发送并唤醒」复用实例页现成离线激活链（后记十）：页面发消息 → hub `send_message` → `start_instance`（spawn `cwd=workspace`）→ 桥注入 → agent 首轮，零新增。

### 验证（全绿）

- **DOM 实测**（playwright）：dock 存在、`position:fixed`，子元素顺序 `[newWsBtn, sendRepo(46 项), sendText, sendBtn]`，按钮蓝底 `rgb(37,99,235)`、15px ✓；
- **tkinter 可用性**：`C:\Python313` tkinter 8.6 ✓；复刻 hub 的 `CREATE_NO_WINDOW` 子进程拉起方式实测 `TK_INIT_OK`（隐藏窗口不真弹，机制跑通）✓；
- 冒烟 13/13（`test_hub_repo_create` 覆盖新状态码语义：400 文件路径/盘根等）；
- commit `4d32741` 已推送（`6760fe9c..4d32741d main -> main`）；工作区并行流 37 个未提交文件零卷入（只提交 instance_hub.py / hub.html / 测试三件）。

### 注意

- hub 需重启加载新代码（instance_hub.py 改动压在常驻进程里）；hub.html 前端刷新即生效。

## 终态对账：dock 发送目标取自选中卡片，repo 下拉退役（2026-12-11，c5c6e67 终版）

后记十一（左右双栏）与后记十二（原生文件夹选择器）先后落地，dock 形态曾短暂并存两种描述——以 **后记十一（commit `c5c6e67`）为终版**：

- `#sendRepo` repo 下拉框**已移除**：发送目标 = 左侧选中的 repo 卡片（`→ repo 🟢/⚪` 徽标实时同步，未选中时输入禁用）；
- 后记十二的两项成果保留不受影响：①「新工作区」走 `/api/repo_pick` 原生文件夹选择器（取消静默、起不动降级手填）；② `_register_workspace` 公共收编入口。

即：dock = `[新工作区 ↗（弹框选目录）] + [→ 选中 repo 徽标] + [消息输入] + [发送]`，无下拉。

## 后记十三：卡片 answer +N 徽标——状态点与 offline 文字信息重复，改为增量轮数（2026-12-12，用户提案，commit 3585d38）

用户裁定：卡片状态点（灰/橙/绿）与旁边「offline/online」文字表达同一件事——重复。文字位改为**有信息量的数字**：距上次选中该卡片以来新增的 answer 轮数；切换选中即清零，右侧预览直接加载到新回答。

### turns 数据源三件套（src/instance_hub.py + src/chat.py）

| 环节 | 实现 |
|---|---|
| hello 初值 | 实例 ws hello 帧新增 `turns` 字段（`src/chat.py`：`len(getattr(agent.session, "turns", None) or [])`——**双重 getattr 容错**，mock/无 session 实例不炸） |
| 运行期增量 | 桥收 `event` 帧时，`ev.get("event")=="turn_end" or ev.get("type")=="turn_end"` → `h.turns += 1`（answer 之外的 turn_end 每轮恰一次） |
| 持久化 | `InstanceHandle.turns: int = 0` 落 `state.json`——**离线也有数**，离线卡片照样能显示积压 |

### API 与前端

- `/api/hub` 实例条目两条路（在线句柄 update / state.json 读取）都带 `turns`
- 前端（`src/static/hub.html`）：`SEEN`（localStorage `hub_seen`）= `{repo: 上次选中时的 turns}`；徽标 `N = max(0, 当前 turns - seen)`，橙色 `answer +N` 胶囊
- **首次见到的 repo 不标**（`seen == null`，无基线视为已看过）
- `selectRepo` 切换时记 `SEEN[repo] = it.turns` 并持久化——徽标清零

### 实测

把 comfy 的 seen 基线手工设为 `turns-3` → 卡片显示 `answer +3` → 点击后徽标消失、seen 更新 ✓。hub 需重启加载新代码；hub.html 刷新即生效。

## 相关页面

- architecture/multi-instance.md（remote_* 跨机组网——hub 只管本机子进程，跨机仍走 remote）
- architecture/overview.md（系统总览）
- 统一看板 dashboard（architecture/multi-instance.md「统一看板」节）——管理面另一形态，端口冲突见 P1-5

## 后记十四：独立启动实例自动发现——hub discovery 文件 + /api/status 探活收编（2026-12-12，用户插话）

用户插话需求：独立启动的 agt-web 实例（不走 hub 拉起）在 hub 看板不可见——收编进卡片。

### 发现文件机制

- `agt-web` 启动写 `<AGT_HOME>/hub/discovery/<repo>.json`（含 pid/port），退出时删除
- hub 每次 `scan` 读发现文件 → pid 探活 → 收编为「独立实例」句柄（`mode='manual'`，与手工 HTTP 登记同款形态）

### /api/status 探活（5s 缓存）

收编后调实例自身 `/api/status`（5s 缓存、并发请求不卡 event loop）拿在线态/模型/轮数/忙闲/内存。卡片显示：🟢 + `模型 · 忙` + `（独立实例 :9000）` + turns（+N 徽标同样生效）。

### 行为矩阵

| 动作 | 行为 |
|---|---|
| 打开实例页面 | 直连它自己的端口（`http://localhost:<port>/`）；`/<repo>/` 路由 302 直跳 |
| 底部发消息 | 转发到它的 `/api/callback`（带 token，见 [外部事件注入](../features/external-injection.md)）——**不另拉子进程**（避免抢会话存档） |
| 启停按钮 | 禁用（title 说明：独立实例不归 hub 管） |

### 验证（2026-12-12）

- 给 9000（跑旧代码不会自写发现文件）手工写一条 → hub 3s 内收编：`online=True mode=manual port=9000 turns=2633 busy=True mem=642MB` ✓
- 冒烟套件 12→14 全绿：新增 `test_discovery_manual_instance` 五场景
- 其余独立实例（20048/8000/9013…）**重启后自动出现**，无需手工干预

## 后记十五：WS 半开死区再加固——事件帧独立计时 + 90s HTTP 对账（2026-12-12，用户实锤「断线不显示 + emit 收不到」持续）

用户实锤：「没显示断线 + emit 收不到」的半开连接死区症状仍存在。**后记八看门狗的盲区**：pong 也算「帧」——页面↔hub 心跳活着但 hub↔实例桥/sink 黑洞时，收发看门狗永不触发。

### 三层再加固（src/static/hub.html，随 commit 3585d38）

1. **send 异常立即重连**：ws.send 抛异常（TCP 栈报死）此前被静默吞——现在立即换连接
2. **事件帧独立计时**：只有 pong/`_ping` 之外的帧才更新 `_wsLastEvent`——「心跳活着但事件链死」由本层负责
3. **90s 无事件帧 → HTTP `/api/status` 对账**（30s 节流）：
   - 后端说在忙而页面 90s 没事件 = 事件链死 → 换连接
   - 后端空闲而页面仍 busy = stuck busy → 换连接并复位 busy
   - HTTP 不通（实例离线）→ 不动（离线是正常态，不该触发重连风暴）

### 注意事项与教训

- **用户须 Ctrl+F5 硬刷新实例页**：旧 JS 缓存跑的是旧看门狗逻辑，不刷新加固不生效（上一版看门狗昨天验证是活的——`watch_id=1`、`lastMsg_age=5.8s`——但更早缓存页面不会有）
- `stTxt` 未定义引用靠人读代码抓到——`node --check` 只查语法不查引用（老坑复发，二次确认）
- hub 当日已重启加载新代码；前端刷新即生效

## 后记十六：实例可寻址 API 面——hub 桥里的实例可被 remote_connect（2026-12-12，用户实锤「连不上」，commit 3626b7a）

### 根因

hub 桥里的实例是**子进程 headless、没有端口**。独立实例 `remote_connect("http://127.0.0.1:9100/<repo>/")` 后去探 `POST <url>/api/status`，在 hub 域名下落到静态页面路由 → 404 → 判定「探测无响应」，永远连不上。

### 修复：hub 侧新增两条「实例可寻址 API 面」路由（src/instance_hub.py）

| 路由 | 行为 |
|---|---|
| `ANY /<repo>/api/<rest>` | 路径里的 repo 定位实例，请求经 `_bridge_http` 原样交给实例进程内的 FastAPI app（tool/exec、callback、status…全部可用）。须先于 `/{repo}/{path}` 通配注册 |
| `GET /<repo>/ws` | 远端别名消息通道（remote_message / remote_ask），与浏览器页面 `/ws/page/` 同一端点语义（事件原样转发）但握手精简——不发模型清单/会话列表（remote_message 每条消息新建短连接，冷读历史会拖慢投递） |

`PageClient` 新增 `remote: bool` 字段区分两类连接；`remote = not request.path.startswith("/ws/page/")`。

### 休眠语义（守住「消息激活」原则）

- **状态探测**（`/<repo>/api/status`，看板每几秒轮询）→ hub 直接合成 `ready=false, sleeping` 应答，**不唤醒**
- **显式请求**（发消息 / 调工具 / ask——即非离线子集 action：`list_sessions` / `current_history` / `expand_history` / `ping` 之外的）→ `_wake_instance(repo)` 唤醒后转发
- `_WAKE_WAIT = 150`：唤醒等待上限（轻仓库 ~25s、重仓库冷启可达 2-5min）；**超时不打断拉起**——后台继续装配，之后请求即命中在线
- manual（独立启动）实例经 hub API 面访问 → 409 提示直连它自己的端口

### 对端配套（remote_connect / remote_tools）

见 [多实例组网 · hub 桥实例接入](multi-instance.md)：hub URL 自动识别 → 休眠实例立即注册为 `sleeping`；自动 id 改 `hub-<repo>`。

### 真实 e2e（2026-12-12，GameFramework 实例）

| 步骤 | 结果 |
|---|---|
| `remote_connect("http://127.0.0.1:9100/E--Project-GameFramework-Project/")` | ✅ 0.0s 注册为 `hub-Project-GameFramework-Project`（休眠） |
| 休眠实例上调 `remote_call_tool(get_tool_timeout)` | ✅ hub 自动唤醒（冷启 122.9s）→ 转发 → 返回结果 |
| 再探测 / 在线再调 | ✅ online · hub · 244 工具 |

单测 22/22（hub 五场景 + remote_tools 三组）。老 hub 实例进程需重启才吃新路由。

### 顺带发现（未处置）

全局 `~/.agt/settings.json` 里 `tool_timeout: 320`——新拉起的实例工具超时一出生就是 320s；`set_tool_timeout` 代码注释声称「不写全局」，来源未查（疑似设置页保存把实例级值序列化回全局）。

## 后记十七：预览串台根治——默认按最近活跃选会话 + PV_SEQ 竞态守卫 + turns 基线恢复（2026-12-12，用户实锤「会话渲染串台」，commit d4b34f8）

### 根因：hub 预览按「最近创建」选会话，与全站「最近活跃」口径分裂（用户实锤「会话渲染串台」）

用户截图：卡片显示「最近活跃 2 分钟前」，右侧预览标题/内容却是 11-18 建的旧探针会话（comfy 的 `f`「新进程idle首条JSON链路验证」），而实例真正在跑的是 `c`（comfy-aigc，2074 轮）。**标题与内容并未串**——选中的会话本身就错了：前端按 `created_at` 倒序取「最近会话」，取到最近*创建*的会话；而卡片活跃时间、实例 `--resume`、`_render_history_sync(session_ref="")` 全部按 `events.jsonl` mtime（最近*修改*）。「最近创建」与「最近活跃」两套口径不一致 → 串台观感。

> 排查时曾疑渲染串内容：后端并发渲染 12 路（6 个未缓存会话，总 5.5s vs 顺序 50.8s）逐路签名比对全对——渲染链路不串，纯选错会话。

**修复三件（src/instance_hub.py + src/static/hub.html）**：
- `_list_sessions_sync` 增 `last_active` 字段（events.jsonl mtime；含 `/` 的复合 id 不解析退回 created_at）——不动 `session.list_sessions` 的排序与字段，主实例 `/api/sessions` 零影响
- hub 页右侧预览默认改走 `/api/history?repo=X`（后端按 mtime 选会话，与实例恢复同口径），标题带会话名：`repo / c · comfy-aigc`；「切换会话」弹层同按 last_active 倒序 + 显示活跃时间
- **请求序号守卫 `PV_SEQ`**：快速切换卡片时先发后到的响应一律丢弃——重仓库冷渲染实测 23~49s（Agt 23s / comfy c 49s / GF 44s），晚到的旧响应此前会覆盖新视图（真·串台隐患）

**配套两件**：
- 新回答自动刷新：选中实例完成新一轮且预览处于「跟随最近活跃」态时自动重载；用户在弹层指定了旧会话则不切走。轮数快照 `turnsAtReq` 在发请求时取（渲染期间新轮完成由 refresh 再刷一次），`PV_TURNS` 用快照而非渲染完成时的现值
- 补漏：后记十三的 `+N` 徽标 turns 基线**只写了 state.json 没读回**（hub 重启归零）——`InstanceHandle` 构造处补 `turns=int(st.get("turns") or 0)` 恢复（重启后 comfy 2074 / GF 1310 离线也有数）

**验证**：playwright 选 comfy → `c · comfy-aigc` 共 2074 轮、最新回答可见、无 diag-test-0351；竞态复现（先点慢的 comfy 紧接点 Agt）42s 后仍显示 Agt 视图；pytest 18/18；`node --check` 过。

**已知特性（非 bug）**：hub 预览走与实例相同的 `Session.load` 渲染链路，重仓库**冷读**十几秒到一分钟（首点「离线渲染中…」），之后按 events mtime 缓存（命中 0~3s）。提速（预览只读末尾 N 轮免全量 load）是另一件事。

**测试**：test/test_instance_hub.py 增断言——`_list_sessions_sync` 返回条目带 `last_active` ≈ events.jsonl mtime。

## 后记十八：半开死区第三层闭环 + 意外根因——hub 桥实时事件上行从上线起全丢（2026-12-13，commit 7fac73d 已推送）

用户实锤「断线不显示 + emit 收不到」在[后记十五](#后记十五ws-半开死区再加固事件帧独立计时--90s-http-对账2026-12-12用户实锤断线不显示--emit-收不到持续)两层加固后仍持续。本轮按三层方案根治，写 e2e 测试时**顺藤摸瓜挖出一个更大的既有根因 bug**。

### ★ 根因 bug：hub 桥实时事件上行从功能上线起就全丢（src/chat.py）

- **根因**：`hub_main` 里 `loop = None` 是**全函数唯一赋值**；`_sink` 在线分支调 `loop.call_soon_threadsafe(...)` → **恒抛 AttributeError → 被 `except: pass` 静默吞**。
- **后果**：hub 桥模式的实时事件上行（thinking/step/llm_log/answer）**一条都没到达过页面**——页面能看到的只有 rpc 往返（发消息 ack、拉历史、会话列表）和重连时 `current_history` 拉的历史。这正是用户反复遇到「hub 形态跑着跑着收不到」的**最深层根因**。
- **修复**：`_main_async` 里 `loop = asyncio.get_running_loop()`。
- **发现路径**：给重放逻辑写 e2e 测试（`test_headless_mode_bridge` 扩展）——第一次有测试**真正走 sink→q→writer 链路**就红了，顺链路定位。
- **教训**：旧冒烟用 mock 没走真实链路，「功能从未生效」这种 bug 只有走真链路的测试才暴露得出——「测试绿 ≠ 链路通」的又一实例。

### ① 断口丢失：断连窗口重放缓冲（src/chat.py）

- `_replay = deque(maxlen=500)`：桥断窗口 sink 直投这里（有界，溢出丢最老）；
- 断连 `finally` 把 q 残余（writer 卡死积压）排空进 `_replay`——此前随 q 被替换一起 GC 丢失；
- 重连握手后**先重放缓冲再发新事件**（顺序保真）——事件不再随断口静默丢失。
- 对账：P1-4「页面重连无事件重放（前端 current_history 重取兜底）」就此闭环。

### ② 僵尸页签清扫：hub 主动探活闭环（src/instance_hub.py `_page_keepalive`）

`_notify_pages` 的 fire-and-forget 对半开页签**永远「成功」**——TC 路径死后 close 帧走不到浏览器，页签永远留在 pages 里吃事件（服务端扇出全进黑洞且无任何报错）。hub 侧主动闭环：

- `PageClient` 新增 `last_seen` 字段——`_page_loop` 里**任何入帧都算活**；
- 周期清扫（`on_startup`/`on_cleanup` 挂任务）三常量：
  | 常量 | 值 | 语义 |
  |---|---|---|
  | `_PAGE_PING_IDLE` | 25s | 空闲超过 → hub 发**应用层 ping**（页端回 action ping 刷 last_seen；后台页签的 onmessage 不受浏览器节流，能回） |
  | `_PAGE_STALE_AFTER` | 90s | 无任何入帧 → 判僵尸（半开/冻结）**主动 close** → 浏览器收到 close → 页端 onclose → 自动重连恢复视图 |
  | `_PAGE_SWEEP_EVERY` | 15s | 清扫周期 |
- 远端别名连接（后记十六 `/<repo>/ws`）同样被清扫。

### ③ 桥死盲区：pong 带 bridge 位（src/instance_hub.py + src/static/index.html）

pong 升级为 `{"type": "pong", "bridge": online}`——页端对账可区分「hub↔页面活着但桥死」。前端看门狗（后记十五的事件帧独立计时 + 90s HTTP 对账）在 `bridge=false` 时**直接换连接**，不再把 HTTP `/api/status` 对账失败误判成「网络问题自理」。

### 验证

- **pytest 23/23**：`test_headless_mode_bridge` 扩展为重放 e2e（tick 泵 0.15s/条 → hub 强关桥 → 断口 tick 落缓冲 → 5s 重连重放 → 页面收到序列**无跳号**——正是这个测试暴露了 loop bug）；新增 `test_page_keepalive_sweep`（回 ping 的活页签不误杀、僵尸被清扫）。
- **生产级实测**：comfy（2062 轮大会话）page WS 挂着发一条消息 → 实时收到 `user → llm_log×N → step → … → answer: 'pong'`——**loop 修复后实时事件链第一次真正在生产工作**。

### 生效方式

- hub 已重启加载新代码；其它 repo 实例下次被 hub 拉起自动带 chat.py 修复；
- 用户打开的 hub 形态页面需 **Ctrl+F5** 一次拿新前端（ping 回发 + 桥死对账分支）。

### 相关页面

- 后记八（WS 保活回声起点）、后记十五（半开死区再加固）——本条是这两条线的**第三层闭环**；
- 前端看门狗全貌见 [WebUI WS 保活看门狗](../features/webui-ws-keepalive.md)。

