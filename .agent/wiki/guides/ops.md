# 运维、可观测性与排障

## 存档布局（paths.py 两级解析 · 单一数据根 ~/.agt/repos/）

数据目录解析唯一真源在 `src/paths.py`（2026-09-10，spec s_d53311f8）：**两级——`AGT_HOME` env（测试/多实例隔离）> `~/.agt`（默认，含桌面模式）**。桌面版与 CLI/pip 版、多桌面实例、Launcher 打开的不同 workspace **全部读写同一份数据**（与 VS Code 插件/CLI 共用 `~/.claude` 同构；用户裁定 2026-09-10，commit 8ed30f6）。此前 `Path.home()/".agt"` 散落在 config/session/lsp_manager/restart_watchdog/spec_tools/updater/feedback **七处独立定义**，已全部收编 `from paths import AGT_DIR`（外置工具各自轻量复制同款逻辑）。详见 [桌面版 · 数据目录唯一真源](../features/desktop-mode.md#数据目录唯一真源paths-py单一数据根用户裁定-2026-09-10)。

**repos 子树可重定向（2026-10-15，用户提案）**：settings.json 的 `repos_dir`（**绝对路径才认**）可把 `<根>/repos/` 整棵指到其它盘——C 盘系统区排除杀毒/索引干扰的根治手段。`paths.repos_root()` **启动时求值一次**（`session.REPOS_DIR` 唯一真源，config/log/rag/session_vec/spec_tools 等 import 跟随；外置件 cache_tools 轻量复制同款），**重启生效、只改指向不搬数据**（迁移用户自理：停实例 → robocopy 整棵 repos → 设新路径 → 启动）。详见 [repos 数据根重定向](../features/repos-dir-redirect.md)——下文目录树中的 `~/.agt/repos/` 在重定向后读作 `<repos_dir>/`。

**历史（已回退）**：曾按桌面惯例把根迁到 `%APPDATA%\Agt` + 首启全量拷贝 `~/.agt`——用户实测裁定为错（每台装到别处的机器、每次 CI 云构建都要复制 GB 级存档；且与 CLI 版数据分叉）。现 `resolve_agt_home()` 桌面分支只调 `_reclaim_legacy_appdata()`：把迁出去的产物**搬回** `~/.agt`（只搬缺失项、从不覆盖、失败静默），`%APPDATA%\Agt` 仅保留系统侧产物（Launcher 的 `recent_workspaces.json`、桌面 `logs/desktop.log`、实例锁 `instance.lock`）。

**通用教训（迁移判定，2026-09-10 · 七轮）**：初始化/迁移的判据必须是**业务数据存在性**，不能用目录 `exists()`——launcher / 日志 / 缓存会预先建目录，用 `exists()` 必被短路（该轮案例见 [桌面版 · 迁移判定 bug](../features/desktop-mode.md#迁移判定-bug目录存在--已初始化launcher-预建目录短路迁移2026-09-10--七轮)）。

```
<fixed-cwd>/            # cwd 斜线替换为'-'（D:\A\Agt → D--A-Agt；旧 hash 目录启动自动迁移）
  sessions/<ts>/        # events.jsonl / toollog.jsonl / llm_calls.jsonl / meta.json
    agents/<子id>/      # 子 Agent 嵌套 session（meta.json 含 _agent_meta）
    branches/<分支名>/  # session 分支（meta.branch: branch_of/inherit_lines/base_hash；2026-10-08）
    projections/        # 投影转储（/config dump_projections true 时；2026-10-15 起子 Agent 构造时同读 settings 跟随）
  memories/             # 长期记忆三类（semantic 常驻 / episodic 按召回 / procedural 标题+按需）
  plans/  specs/  images/  rag/
```

memories/ 三类记忆、episodic 召回流水线与 `/memory` 管理页见 [长期记忆](../features/longterm-memory.md)。branches/ 分支目录（`/branch` 从主线任意轮带记忆开支线，读侧引用式合成、写侧隔离）见 [session 分支机制](../features/session-branching.md)。

### reasoning 不再内联 events.jsonl（2026-12，commit 2113295）

上表 `events.jsonl` 里，**新写入轮**的 reasoning 已剥离进旁车 SQLite `sessions/render_chars.db`（`step_rsn`/`turn_rsn` 两表，与渲染字符缓存同库 WAL 共享），事件只留 `rsn`/`arsn` 标记 + 键；`Session.load` 查表回填，投影逐字节一致。收益：aa 54MB events → 9.7MB、load 13.27s → 6.27s（2.12x）。

**排障要点**：新会话 events 里看不到 reasoning 属正常（在旁车表里），别怀疑丢失；**旧档仍内联、本体不重写**，需人工跑 `python tools/backfill_reasoning_db.py <sessions_root>` 补录才获益（幂等、不重写 events）。详见 [context-engine · reasoning 入表](../architecture/context-engine.md#reasoning-入表-render_charsdbevents-剥离--查表回填session-load-提速-212x2026-12commit-2113295)。

### toollog.jsonl 主读迁进 render_chars.db（2026-12，commit 9954695）

与 reasoning 同款的第二笔：repo 共享的 `sessions/toollog.jsonl`（98MB / 28946 条）冷读 47s，已**迁进同一旁车库** `render_chars.db` 的 `toollog` 表（`tl_meta` 存 done + pos 水位）——**jsonl 保留双写**（人可读备份），`load_from_jsonl` 改读表、未迁移则回退 jsonl 并后台自动迁移。冷读 47.05s → **0.57–0.79s（≈82x）**。

**排障要点**：`toollog.jsonl` 变「备份」但**不能删**（db 之外唯一副本），`toollog.jsonl.bak` 是迁移时点的快照；`render_chars.db` 现承载**四类数据**（渲染字符缓存 / `step_rsn` / `turn_rsn` / `toollog`）——**单点损坏连带丢工具详情与 reasoning**，别随意删重建。机制与两个施工坑见 [toollog · 入表](../features/toollog.md#toollog-入表-render_charsdbjsonl-迁入-sqlite--双写--pos-水位尾补扫冷读-82x2026-12commit-9954695)。

## 存档写盘容错：session 落盘失败不再阻塞 react（2026-09-02，commit e5f2733）

**症状（用户报告，night_tasks #1）**：session 里写的几个 jsonl / json 文件（toollog.jsonl / events.jsonl / meta.json / _origin.txt）写入失败时直接异常、阻塞 react 运作。

**审计结论**：session 大部分写盘点已有 try 保护，**三处裸写是真凶**（commit e5f2733）：

| 写盘点 | 位置 | 修复后语义 |
|---|---|---|
| `_atomic_write_lines`（**toollog 每步写——最热点**） | src/session.py | 磁盘满 / 文件被杀软锁定 → 只告警，内存 toollog 继续可查 |
| `save()` 的 `_origin.txt` | src/session.py | 失败告警，不抛 |
| `save()` 的 `meta.json` 原子写（autosave 每轮触发） | src/session.py | 失败告警，内存 session 仍是真相 |

验证：写不存在的盘（Z:/）→ 仅告警不抛 ✓ + py_compile 通过。

**原则**：落盘是持久化增强，内存 session 才是运行时真相——写失败绝不阻塞主循环。

## meta.json 原子写撞锁重试：WinError 5 短退避（2026-10-11，随 v0.34.6 发布）

`save()` 的 meta.json 原子写（写 `.tmp` → `os.replace`）在 Windows 上偶发 `PermissionError`（WinError 5）——杀毒软件/搜索索引器瞬时锁住目标文件的窗口期恰与 autosave 撞上。此前直接落进外层告警分支：meta.json 那次写入整体丢失（name / schedules 等 extra_state 要等下次 save 才补上）。

**修复（src/session.py save()）**：`os.replace` 捕获 `PermissionError` → `time.sleep(0.2)` 短退避 → **重试一次**；再失败才落外层「meta.json 落盘失败（内存继续，不阻塞）」告警。瞬时锁 200ms 内几乎必释放，重试成功率近 100%；真被长期占用时开销仅 0.2s，语义不回退。随 v0.34.6 发布（2026-10-11 实测抓到）。

与 [存档写盘容错](#存档写盘容错session-落盘失败不再阻塞-react2026-09-02commit-e5f2733)（2026-09-02）分工：那次是「写失败不炸轮」（容错放行），这次是「瞬时锁抢救」（重试）——两级叠加：先重试，救不回再告警放行，内存 session 始终是真相。

## 可观测性

### /wf/monitor 工作流运行观测页（2026-08-20 新，commit 8aeb21a）

**实时**节点级观测（区别于 /stats 的事后统计）：对话中「⏳ 工作流『xxx』执行中…」行带 run_id 时**可点击**（虚线下划线）→ 新标签打开 `/wf/monitor?run=<id>`——节点时间线表格（标题/类型/状态/耗时/**甘特时间条**/输出预览 200 字），2s 轮询增量渲染，running 节点橙色脉冲，完成全绿停轮询。无参访问 = 最近 50 次运行列表。

**节点全文查看（commit bb56a82）**：预览 200 字不够排障时，`has_full` 节点的预览单元格**可点击**（📄 标记 + 虚线下划线）→ 新标签 `GET /api/wf/runs/<id>/node/<nid>` 打开 **text/plain 纯文本页**——页面文本直接就是节点完整输出（非 HTML、无样式，浏览器原生渲染）。单节点 200K 字符内原文，超限截断并标注总长；全量总预算 20M 字符耗尽后节点只存预览（不可点击）。看 LLM 节点完整回包、检索节点全量结果用它。

**嵌套子画布轨迹（2026-08，commit 31d5ef3）**：复合节点（loop/batch）/子工作流不再是黑盒——`track_stack` 容器栈收集子节点事件，复合节点逐轮更新 `children`（最后一轮轨迹 + rounds + childmeta），观测页顶层行可点击展开子轨迹表（`▸ 循环 200001 ♻ 12 轮 · 5 子节点` / `🔗 sub_test · 9 节点`）。调试 wait_extract 等待循环 / 子工作流时用它（详见 [wf-monitor · 嵌套子画布](../features/wf-monitor.md#嵌套子画布轨迹复合节点--子工作流的子节点事件2026-08commit-31d5ef3)）。

覆盖三类执行路径：同步钩子（线程池）、async 钩子（后台线程）、wf_* 工具调用。注意：`_WF_RUNS` 是进程内存，/restart 清空；旧进程的「执行中」行不携带 run_id（不可点击），需 /restart 后生效。实现细节见 [工作流运行观测](../features/wf-monitor.md)。

### 工作流调试页 · 节点输出白框（2026-08-21，commit 6c804a2）

调试页画布「播放」工作流后，每个执行过的节点**下方直接挂白框**（foreignObject，白底黑字等宽）显示节点输出：顶部灰色头条「▾ 输出 · N 字段」点击折叠/展开，内容每字段一行截 240 字、超 16 行滚动。实现上 nodeH 拆为 `_baseH`（基础高度，含 type8 分支/type32 分组等动态高度）+ 输出框高——布局与连线避让自动生效；端口锚点一律用 `_baseH`（不含输出框），连线不随输出出现/折叠跳动。纯前端单文件（`src/static/workflow_debug.html`），Ctrl+F5 即生效。与 /wf/monitor 互补：观测页看「别人跑的过程」，画布白框适合「自己调试时盯着改」。详见 [工作流调试页](../features/workflow-debug.md)。

### /stats 页（WebUI 📊 统计按钮）

前端逻辑：`src/static/stats.html`

- **缓存命中率折线**：横轴=调用序列等间距（真实时间看 tooltip）；双端滑块选窗口（如 #650~#850），窗口内统计+图形缩放
- **默认显示范围**：最近 **200 条**调用记录（不足 200 则全量）——滑块初始窗口不再是全量，长会话打开即聚焦近期，拖双端滑块可回看更早（commit bd0d1ef）
- **端点聚合**：`provider/resp_model`（回包实际模型）相同=同端点——proxy 内部路由可见
- **拖拽扫描交互（commit af66c0f）**：按住左键在图形区域内拖动 → 鼠标位置出现一条沿 y 轴的**虚线吸附竖线**，x 锁定到鼠标当前位置**左侧最近折线点**的 x 坐标，竖线旁同步显示该点 tooltip；松开 / 移出图区即消失。解决 hover 小圆点需精确移到点附近才出 tooltip 的定位不便——横扫即可逐点查看
  - 实现：SVG 内联后立即执行 `bindScan()` IIFE——收集窗口内全部折线点（visible 各模型的 pts 中 gi∈[lo,hi]）按 gi 升序排序，拖拽时鼠标位置换算到 SVG viewBox 坐标做最近点吸附
  - 细节：tooltip 靠右缘自动左翻；拖拽中 `user-select:none` 防选中文字；SVG 外松手后回到图内自动清理；每次刷新重建 SVG 时重绑（无泄漏）
  - 原 hover 小圆点 tooltip **保留并存**（两种查看方式）；纯前端改动，Ctrl+F5 刷新即生效，不需 /restart
  - **tooltip 锁定数据点（v0.18.7，commit aae43b0 打包发布）**：吸附后 tooltip 不驻留鼠标附近，而是**锁定到所吸附的数据点上**、y 跟随曲线起伏——横扫多条折线时 tooltip 始终贴着当前数据点，读数与曲线视觉位置一致；纯前端，Ctrl+F5 生效
- **投影分布 tooltip（2026-09-16，用户提案，commit 17af0a8；形态 v2 commit a25d389）**：拖拽扫描（与 hover）tooltip 新增「— 投影分布 —」块，数据 = 该次调用 llm_calls 记录的 `proj` 字段（当时真实装配统计，agent 记录侧附入，见 [llm_calls.jsonl](#llm_callsjsonl-每条记录)）。**v2 形态（用户 ASCII 草图设计）：每段行内断点条**——左列段名+pct、右列 100 格条形，条形横向位置=该段在总条中的偏移（前导占位）、断点落在段内渲染 █（白）、断点前 `─` 绿（命中）后红（重算）、条形区左端 SVG tspan 绝对定位严格对齐；v1 曾为纯文本每段一行 + 断点条独立成行。hover 小圆点原生 title 同步加一行压缩版（`投影分布: system 14.6% | tier1 38.7% | …`，前 6 段）。老记录/非 react 场景无 proj 自动省略该块——单看 tooltip 即可回溯「这次调用时上下文由什么构成」，不再需要翻投影转储或现跑 /context。v1 首日即被用户抓出 tooltip 不渲染——实为 **`set_session` 覆盖 wrapper（d425358）+ `/api/stats` 白名单漏 proj 字段（d4796e3）双断点**，闭环记录见 [proj 链路排障闭环](#llm_calls-proj-链路排障闭环三连--tooltip-内联条形-v22026-09-16)。前端 Ctrl+F5 生效，记录侧 /restart 生效
- tooltip：序号/时间（**精确到秒**，bd0d1ef 前为分钟级）/命中率/具体 cached/prompt tokens/**scene**（调用时机）/**turn/step 轮步标记**（commit 4aced81）
  - turn/step 标记格式：`· t{轮号} · s{步号}`（如 `· t206 · s6`）
  - 与 `projections/` 目录下投影转储文件名同源对齐：`t206_s6_*.json`
  - 老记录（/restart 前生成的）无 turn/step 字段，tooltip 自动省略该段
  - 使用场景：从 /stats 折线图发现异常点（如缓存单步深跌）→ 拖拽扫描（或 hover）tooltip 获取 t{N}·s{M} → 直接打开 `projections/t{N}_s{M}_*.json` 查看当时完整投影，快速定位升档/折叠等事件断点
  - ⚠️ 转储格式（2026-08，commit 2dc64f2）：`.json` pretty-print **负载本体**（`{"_meta": {...}, "messages": [...]}`，零构造零截断，`json.load` 即消费）；历史 `.txt` 自定义格式仅存旧存档。详见 [context-engine · 投影转储](../architecture/context-engine.md#投影转储文件名与-ts-标记commit-4aced81)

### llm_calls.jsonl 每条记录

`ts / model / resp_model / scene / attempt / finish_reason / usage(归一化) / elapsed / outcome / content_len / reasoning_len / tool_calls / error / completer / turn / step / proj(投影分布)`

- **turn**（commit 4aced81）：当前已完成轮数（值为 `len(turns)`），与投影文件名中的 `t{N}` 对应
- **step**（commit 4aced81）：当前轮已完成步数（值为 `len(_current.steps)`），与投影文件名中的 `s{M}` 对应
- 仅 scene=`react·{agent_id}`（主循环）的记录有 turn/step；其他场景（钩子/recap/debug 等）为 null
- **传递链**（三层贯通，与 scene 同款机制）：`src/agent.py` react 主循环 3 处调用点（主调用/DSML 重试/空回答重试）传 `turn=len(turns), step=len(_current.steps)`（与 `_dump_projection` 完全同源）→ `src/llm_client.py` `chat()` 设 `_turnstep_ctx`（chat() 进入设置、finally 清理，**不进 API 请求**）→ `_record_call` 落盘 → `src/server.py` `/api/stats` 透传 → `src/static/stats.html` tooltip 拼接
- 老记录无 turn/step 字段，新记录添加后向前兼容（读取侧可选）
- **proj**（2026-09-16，用户提案，commit 17af0a8）：react 主调用记录附投影分布 `proj=[{n:段名, tok, pct}]`——当时真实装配的段构成（`projection_breakdown()`，与 /context、旁车 proj_stats.json 同源）。仅 `scene` 以 `react` 开头且 `_proj_stats` 非空时附；agent.py record wrapper 动态取 `self.session`（顺带修 load_session 换档后 recorder 留旧 session 引用的隐患）。消费端 = /stats tooltip「投影分布」块（见 [/stats 页](#stats-页webui--统计按钮)）；老记录无此字段向前兼容。机制见 [context-engine · 三项调整](../architecture/context-engine.md#三项调整卫生毕业-15-轮--llm_calls-附投影分布--超深档不投影-reasoning2026-09-16用户提案commit-17af0a8)

scene 取值（2026-08-29 起携带发起者——与 [🐞 日志面板](#日志面板--场景标注2026-08) 行尾小括号同源）：

| 调用方 | scene |
|---|---|
| ReAct 主循环（主调用/DSML 重试/空回答重试 3 处） | `react·{agent_id}`，如 `react·_main_` |
| 钩子内工作流 LLM 调用（同步 + async） | `hook:{位置}·{工作流名}·{agent_id}`，如 `hook:before_turn·wiki_auto_query·_main_` |
| recap 生成 / wrap_up 收尾总结 | `recap·{agent_id}` / `wrap_up·{agent_id}` |
| 其余 | debug（/debug prompt）/ completer / llm.chat（默认，如 RAG 检索） |

- **独立构造的 LLMClient 也落流水（2026-08-31，commit 7c38a98）**：工作流 LLM 节点经 `_get_llm` 命中 MODELS 后**独立构造**的 client，此前不进 llm_calls——「真实走了 local-lfm」这类路由无从从流水验证的观测盲区；现补齐。这是 recap_gen 间歇性 local-qwen 排查三层观测网的流水层（另两层：扫描层 `validate_canvas_detailed` model 校验 0dc1dfc / 执行层 KeyError warning 0d852a0），见 [workflow-hooks · 复发与三层观测网](../architecture/workflow-hooks.md#复发与三层观测网扫描层-model-校验2026-08-31commit-0dc1dfc)

### llm_calls proj 链路排障闭环三连 + tooltip 内联条形 v2（2026-09-16）

proj 特性（17af0a8，见 [llm_calls.jsonl](#llm_callsjsonl-每条记录) 的 proj 条目与 [/stats 投影分布 tooltip](#stats-页webui--统计按钮)）落地当天，用户实测两连报——「llm_calls 里 proj 前面有后面没有」「/stats 拖拽 tooltip 不渲染投影分布」——三轮排障定位出**三个独立断点**，同日全部闭环（commits d425358 + d4796e3 + a25d389）：

**① 记录侧：`set_session` 裸赋值覆盖 wrapper（commit d425358）**

- **数据实况**：用户以为「前面有、后面没有」——实扫 `sessions/20260811_013200/llm_calls.jsonl` 全部 14514 行，含 proj 记录 **0 条**：不是前后差异，是整个文件全裸
- **根因**：proj 靠挂在 `self.llm.call_recorder` 上的 wrapper（`_rec_with_proj`）附加（src/agent.py），而 **`set_session`（读档/切 session 必经路径）有一行裸赋值** `self.llm.call_recorder = session.llm_calls.record`——把 `__init__` 挂好的 wrapper 覆盖成裸记录函数。触发条件：**启动时自动恢复 session**（9000 实例重启即中招）；全新进程 + 全新空 session（未走 set_session）才正常——与观察完全吻合
- **修复**：抽 `_install_recorder(session)` 方法作 wrapper 单一出口，`__init__` 与 `set_session` 都调用；wrapper 内动态取 `self.session`（切档后无需重挂）。验证：定义/两处调用点在场、无残留裸赋值、react 附 `[tier1 25%, tail 75%]`、hook 不附、py_compile 过

**② 端点侧：`/api/stats` 白名单漏 proj（commit d4796e3）**

- /restart 后 tooltip 仍不渲染：记录侧已好（18:01 起 react 记录全带 proj，22~25 段）、前端三处就位（`pts.push` / hover title / 拖拽 tooltip 块，src/static/stats.html）——逐级查到**后端 `/api/stats` 端点白名单构造 recs 时手工列字段漏了 `proj`**（src/server.py）：字段根本没出 server，前端 `c.proj||null` 永远 null
- **修复一行**：`"proj": r.get("proj") or None`（老记录 → null，前端已兜底自动省略）。至此 proj 四环链路（记录 → 端点 → 前端 → tooltip）全通

**③ 形态 v2：每段行内断点条（commit a25d389，用户 ASCII 草图设计）**

v1 形态是「分布块独立于条形区」（每段一行 tok+占比文本 + 断点条独立放底部）。用户提出 v2 并给出 ASCII 草图：**断点条不独立成行，而在每段的位置**——

- **每段一行**：左列段名+pct（截 18 字），右列 100 格条形；**条形横向位置 = 该段在总条中的偏移**（前导占位）——一眼看出该段在上下文的什么位置（小段不挤最左）
- **断点标记**：断点落在段内时该字符渲染 **█（白）**，断点前 `─` 绿（缓存命中）/ 后红（重算）——「缓存恰好断在哪一段中间」直接可见
- **条形区左端严格对齐**：SVG `tspan x` 绝对定位（LCOL=208px 固定起点），monospace 下每行条形同一起点
- 分配规则：`round(占比×100)`、<1 给 1 格、总和调平恰 100；纯前端（stats.html）Ctrl+F5 生效免重启

**跨实例澄清**：scnet-mcp 专职实例（9300）的 llm_calls 天然无 proj——它跑 **PyPI 安装版 agt_agent 0.29.0**（agt-web 启动），proj 是 src 侧当日提交、尚未发版；要带上需发新版后 `pip install -U`，或改跑 src 路径（与 9000 同款）。

**注意事项**：老记录无 proj 属正常（当时没采到），tooltip 自动省略；非 react 场景（钩子/recap）本就不附；排障口诀——**tooltip 空先查三环**：记录（jsonl 有无 proj 字段）→ 端点（/api/stats 白名单）→ 前端（Ctrl+F5 缓存）。

#### ④ 段行与标题行重叠：y 公式未接续 headL 行距体系（2026-09-16 · 二轮，commit a59f8c0）

用户随即报第四处：「投影分布（绿底……）标题行与下面的 tools schema 文本有重叠」。前三处是数据链断点，这处是纯渲染坐标 bug：

- **根因**：v2 段行 y 坐标用了**自创公式** `y0 = by + 8 + (headL.length + i) * rowH - 11`，与 headL 标题行的基线公式 `by + 19 + 行号×15` **不同体系**——代入推演：标题基线 `by+4+L·15` vs 首段背景块顶 `by+5+L·15`，只差 1px，标题文字直接被首段背景压住
- **修复**（src/static/stats.html，commit `a59f8c0`）：段行 y **接续 headL 行距体系**——

```javascript
const yRow = by + 19 + (headL.length + i) * 15;   // 与 headL 同公式，行号接续标题行数
const y0 = yRow - 11;                              // 背景块顶 = 基线 - 11
```

推演验证：标题基线 `by+4+L·15` → 首段背景顶 `by+8+L·15`（差 4px，不盖字）→ 首段基线 `by+19+L·15`（距标题基线整 15px，标准行距）✓。顺带清掉重复的 `const yRow` 声明（node --check 过）。

**教训**：同一 SVG 文本栈里的行坐标必须共用一套基线公式（或至少从同一行号游标递推）——两套公式各自「看着对」，代数差 1px 就是压字；改前先代入行号推演一遍相邻两行的基线/背景顶关系。纯前端，Ctrl+F5 生效。

#### ⑤ missTok 声明 const 却在循环扣减——Assignment to constant variable（2026-09-16 · 三轮，commit d0825ec）

用户贴 /stats 控制台 **22 连报错**：`Uncaught TypeError: Assignment to constant variable. at show (stats:346:35)`——每次拖拽 mousemove 触发一次 `show()`，一条不落（「拖拽扫描越久刷得越多」）。

- **根因**：断点反推的 `const missTok = Math.max(0, (prompt||0) - (cached||0))` 声明后，随后的**逐格分配循环里 `missTok -= st` 扣减**（断点前绿后红的分格逻辑）——对 const 赋值即抛 TypeError。笔误来自④轮写断点反推时
- **为什么又溜过**：`node --check` 只查**语法**，不查 const 运行时赋值（那是运行时 TypeError）——④（行距坐标错位）+ ⑤（const 赋值）**连续两次「语法检查通过、运行时炸」**都是这个模式
- **修复**：`const` → `let` + 行内注释（src/static/stats.html，commit `d0825ec`），纯前端 Ctrl+F5 生效
- **验证升级——首次上浏览器级实测**：playwright 打开真页面 `/stats`，折线区 `mouse.down` + **连续拖拽 ×2 轮（14 次 mousemove）**，console 收集 **0 个错误**（修复前每次 move 一条）。教训固化：前端改动的「语法检查」只兜最底层，**「真页面 + console 收集」才是完整验证**——以后 stats.html 一类纯前端交互改动照此办理

#### 补记：v3 背景色块形态 + 断点尾部反推·段对齐（2026-09-16 两轮补录，commits c102a71 + 7debb43）

这两轮发生在 v2→⑤ 之间但此前未入 wiki，随 ⑥ 排障一并补录（依据 src/static/stats.html 现行代码注释 + 主 Agent 会话记录）。

**v3 背景色块形态（commit `c102a71`，用户设计）**：v2 的 tspan 100 格条形存在对齐瑕疵（用户：「你这也没对齐啊，实在不行以那一段文本的背景色块表示吧」）→ 改为**每段一行文字 + 整行背景 rect 填充**：断点前绿（rgba(63,185,80,.22)）/ 后红（rgba(248,81,73,.22)），跨断点段行内绿│红分色 + 白色竖线——**像素级精确、不存在对齐问题**；标题行随之改「— 投影分布（绿底=缓存命中 红底=重算 │=断点）—」。

**断点尾部反推·段对齐（commit `7debb43`，用户实测精度修正）**：用户实测断点位置不对（命中率 99.5% 时断点漂进 recent_file/tail 段内部靠尾处）——旧算法 `bp = cached/prompt×100` 绝对比例受**尾部小段整数格虚高**（<1 给 1 格）+ 估算口径偏差双重影响，落点漂移。新算法：`missTok = prompt − cached`（真实 miss），**从最后一段往前扣估算 tok**——够扣整段则整段红、继续往前；不够扣时 **bp = 该段开头（整段标红）**，即**段对齐**。物理语义：断点 = 缓存前缀末端 = 「重算区前沿」，miss 发生在尾部、锚定尾部更符合直觉（「重算区 = 尾部若干段」）。

#### ⑥ 断点竖线消失：段对齐反推后 bp 恒落段边界——行内「跨断点」分支永不触发（2026-09-16 · 四轮，commit 26e05e2）

**用户报告**：「那个|的断点位置看不到了」——投影分布块里断点白色竖线不见了（段色分布、数据本身都正常）。

- **根因**：白色竖线此前画在「跨断点段」的行内分支里——仅 `segStart < bp < segEnd` 的段才触发绿│红分色 + 竖线；**段对齐反推**（7debb43）上线后，反推出的 bp **恒恰好吸附到段边界**（= 首个红段的左缘，`bp == segStart`）→ 该段命中「整段在断点后」分支（整段红）→ **跨断点分支永不触发 → 行内竖线消失**。数据无错（断点位置正确），是**渲染分支的触发条件被算法形态「绕空」**——算法一改，依赖旧形态巧合的渲染路径静默变成死代码
- **修复**（src/static/stats.html，commit `26e05e2`）：竖线从行内分支整体提出，改**贯穿式**——只要段行存在且 `0 < bp < 100`，在段行区画一条**贯穿全部段行的白竖线**（`x = bkX + bkW×bp/100`，段区顶到底）：无论 bp 落段边界（段对齐后恒是）还是落段内都可见，落在哪个段左缘一目了然
- **验证**（延续 ⑤ 的浏览器级标准）：playwright 真页面 /stats 拖拽实测——断点竖线渲染 ✓（贯穿式）、背景色块 23 个 ✓、投影分布块在场 ✓。纯前端 Ctrl+F5 生效

**教训**：渲染分支的可达性依赖数据形态「巧合」时（此处依赖 bp 会落段内），底层算法形态一变分支即死——**改断点/分布这类数据算法后，要重查下游渲染分支的可达性**，别只验「数据对不对」。与 ④⑤ 的「语法检查通过、运行时才炸」互补：这回是「数据正确、渲染路径死了」——形态演进必须连带审计消费端。

#### ⑦ 断点恢复段内比例：段对齐反推推翻——跨断点段行内劈开绿│红（2026-09-16 · 五轮，commit 2291122，用户裁定）

**用户裁定**：「还是不对，比如断点在 steps 里，它的背景应该是断点前绿色后面红色吧」——⑥ 用贯穿式修好了竖线**可见性**，但**段对齐反推本身（补记 7debb43「不够扣取段开头整段标红」）被这条裁定推翻**：断点明明落在 steps 段内部，该段却整段标红，「断点前绿后红」的行内劈开语义丢了。当时以「估算口径偏差影响段内精度」为由简化成整段红——自我归因为过度设计。

- **修复**（src/static/stats.html，commit `2291122`）：断点反推恢复**段内比例**——miss 不够扣整段时 `bp -= counts[i] * (missTok/st)`（该段内按 miss/段tok 比例定位），不再吸附段边界；断点所在段命中跨断点分支，**背景行内劈开前绿后红**，贯穿竖线按同一 bp 位置渲染
- **验证**（延续 ⑤⑥ 的浏览器级标准）：playwright 真页面 /stats 拖拽实测——绿块 23 / 红块 1、**行内劈开 1 行**（同一行背景绿│红共存）、贯穿竖线 3 条 ✓。纯前端 Ctrl+F5 生效
- **语义终态**：断点 = 缓存前缀末端，精确到段内比例位置——断点所在段前绿│后红，其后整段红，其前整段绿；竖线与劈色共用同一 bp，位置自洽

**断点反推五轮收敛链**：绝对比例 `cached/prompt×100`（尾部小段整数格虚高 → 落点漂移）→ 段对齐（7debb43，边界吸附 → 行内分支死代码）→ 贯穿竖线（26e05e2，可见性兜底）→ **段内比例 + 行内劈开（2291122，用户裁定；贯穿竖线随后被 ⑧ 撤销）**。

#### ⑧ 贯穿竖线撤销：断点标记只留行内劈开（2026-09-16 · 六轮，commit eef5f58，用户裁定）

**用户裁定**：「那个竖线上下贯穿看上去怪怪的，去掉吧」——⑥ 为救可见性引入的整列贯穿白竖线，在 ⑦ 恢复段内比例后已失去存在必要：bp 不再恒落段边界，跨断点段行内劈开（绿│红）正常触发，断点位置信息已被行内劈色 + 行内竖线承载；整列贯穿反而上下穿过所有段行，视觉突兀。

- **修复**（src/static/stats.html，commit `eef5f58`）：删除贯穿竖线整块绘制逻辑（连同「段对齐反推后断点总落在段边界」的过时注释一并清掉），断点标记只保留**跨断点段行内的绿│红劈开 + 一小截行内竖线**（高度=行高，不再越行）
- **验证**（延续 ⑤ 的浏览器级标准）：`node --check` ✓ + playwright 真页面 /stats 拖拽实测——tooltip 正常渲染（投影分布标题在场）✓；全页白线仅剩拖拽吸附线 1 条（高 276px 的扫描线，非断点线），贯穿线消失 ✓。纯前端 Ctrl+F5 生效
- **顺带发现：proj 记录全 0 = 记录侧修复未随 /restart 加载**：验证时注意到当前进程写出的 proj 记录 tok 全为 0——tok 键名修复（`732e2af`，本轮之前已提交）落在用户上次 /restart **之后**，进程仍跑 bug 版 → tok=0 无段可画、背景块不渲染（易误判成前端又坏了）。**记录侧修复必须 `/restart` 生效**——proj 链路横跨前端（Ctrl+F5）与记录侧（/restart）两个生效通道，改完前端别误判后端也生效了。`/restart` 一次三事同时到位：① proj 记录恢复真值（732e2af）；② 断点反推 + 行内劈开吃真数据渲染；③ 此前的回退链修复（glm 限流自动回退 deepseek/qwen）

**断点反推六轮收敛链（终态）**：绝对比例 `cached/prompt×100`（尾部小段整数格虚高 → 落点漂移）→ 段对齐（7debb43，边界吸附 → 行内分支死代码）→ 贯穿竖线（26e05e2，可见性兜底）→ 段内比例 + 行内劈开（2291122，用户裁定）→ **贯穿竖线撤销（eef5f58，终态：只留行内劈开，零贯穿线）**。

#### ⑨ 端点单发缓存丢失实证：t933_s0「断在 tools schema」误读 + bp 防护（2026-09-16 · 七轮，commit 待推）

**用户问诊**：「我看到 t933_s0 断在了 tools schema 里，是端点问题还是改了工具？」——/stats tooltip 里 t933_s0 的红区从第一段（tools schema）开始，看着像 tools 变更把缓存打穿了。

**三重证据 → 端点问题（非工具变更）**：

- **时间线**：t932 尾部 99% 命中（正常）→ **t933_s0（20:13:42）prompt 343,600 / cached 16,704 = 4%** → t935_s0 起恢复 98-99% 并持续到底
- ① **若是 tools schema 变更**：变化点之后的所有调用都应持续 miss——实际 t935/t936 全程 99%，排除
- ② **messages 前缀未变**：cache_breakpoint 显示 637/641 条消息字节级相同（断点落在尾部轮内消息 = 正常轮边界形态）——messages 不是原因
- ③ **单发突降 + 自动恢复**：glm-official 端点已知行为（此前 334 轮分析过的「存力不足随机清缓存 / 路由到冷节点」）——那一发被路由到了没有本前缀缓存的节点

**「断在 tools schema」恰恰是物理正确的显示**：那次命中只有 16,704 tok——恰好是**请求最开头的一段**（请求序列化顺序 tools 参数在前、messages 在后），命中区 = tools schema 前 16.7K，断点物理位置就在 tools schema 内部。tooltip 尾部反推：miss 326K 从尾段往前扣——尾部段 / 档1 / 档2……全不够扣——一路扣到第一段（tools schema），红区从 tools 开始 ✓ 显示与物理一致。同型佐证：t936_s3 出现一次 cached 0（0%），前后都 99%，同为端点抖动单发。

| 嫌疑 | 判定 |
|---|---|
| 改了工具 | ❌ 排除（后续调用全 99%） |
| **端点缓存丢失 / 冷路由** | ✅ 实锤（单发 4% + 自动恢复 + 前缀未变） |

**结论**：此类抖动客户端无法避免，只损失一次调用的缓存折扣、下一发即恢复；回退链 / 冷却机制对 429 生效，而「**成功但缓存冷**」的响应不触发回退——属正常行为，无需修。

**顺带 bp 防护（src/static/stats.html）**：断点初值改条件式 `bp = (tt > 0 && counts.length) ? 100 : NaN`——**tt=0（旧版 0% 记录）或 counts 空时 bp=NaN，`if(!Number.isNaN(bp))` 跳过反推循环**；否则 NaN 渗进渲染坐标（`gW = bkW × bp/100`）背景错乱——正是「断在 tools schema」一类误读的画面来源。missTok 声明随之移出循环并加 `Math.max(0, …)` 防负（⑤ 的 let 教训沿用）。

#### ⑩ 恒变段反推修正被 revert：断点落 tail(思考链) 物理合理（2026-09-16 · 八轮，commit 6069cf4 → 用户 revert）

**用户观察**：「断点最好的情况是落在 steps 的末尾吧，但是显示有的还是会落在 tails 段里」——轮内调用（99% 级命中、miss 仅千余 tok）的断点画进了 tail 段内部。

**第一反应修正（commit `6069cf4`，后被 revert）**：把 tail( / recent_file / hook 识别为**恒变段**（正则 `/^(tail\(|recent_file|hook)/`——每步重渲染、物理上永远在缓存区外=恒红），反推时跳过它们的扣减 + bp 起点 = `100 − 恒红段总格数`；三场景模拟（轮内 99% → 当前轮 steps / 轮边界 98% → 档1 历史 / 冷缓存 4% → tools schema）全过。

**用户 revert + 语义裁定**：「我把它 revert 掉了，我想了一下，断点落在 tail(思考链) 这个位置是可以理解的」——tail(思考链)/recent_file 本就是每步重渲染的恒变段，**物理上永远在缓存区外**：轮内断点落进 tail(思考链) 段内（miss 覆盖其段尾）= **物理正确**。反推算法回到原样（恒变段照常参与扣减），6069cf4 撤销。

**本轮净结论**：断点**落点**本身不是 bug——「断点落 tail 段」的观感问题引出的真 bug 在**显示比例**（⑪）；「恒变段物理恒红」这一语义共识由此轮对话钉死，成为 ⑪ 的判读前提。

#### ⑪ 跨断点段分位换算：全局 bp 坐标被当段内分位用——段内 9% 画成 97%（2026-09-16 · 九轮，commit e651ebb，t934_s3 实测）

**用户以分段数值钉死（t934_s3）**：cached 347.7k / prompt 350k → miss 2.3k；尾段 tail(思考链) 2.1k + tail(并入末条) 202 + recent_file 182——反推从尾往前扣（182 → 202 → tail(思考链) 段内吃掉 1.916k/2.1k），**断点应落 tail(思考链) 段内 ~9% 分位**（绿区占段头 9%、红区占段尾 91%）；页面实际却显示断点在**该段 ~95% 分位**（红区只剩一条缝）。

**根因（渲染层一行）**：跨断点段分支 `const gW = bkW * (bp/100)`——`bp` 是**全局格坐标**（如 97.09，落在 tail(思考链) 的格区间 [97, 98] 内），被直接当**段内分位**乘了整行宽：段内真实分位 `(97.09−97)/(98−97)=9%` 被画成 97%——绿区吞掉整行、红区只剩缝，与用户观察完全吻合。

**修复**（src/static/stats.html，commit `e651ebb`）：全局 → 段内分位显式换算

```javascript
const segFrac = Math.max(0, Math.min(1, (bp/100 - segStart) / ((segEnd - segStart) || 1)));
const gW = bkW * segFrac;    // 绿区 = 段内分位 × 行宽
```

修复后 t934_s3 的 tail(思考链) 行：**绿 9% │ 红 91%**，行内竖线立在 9% 分位——与反推一致。**反推算法未动**（⑩ 的 revert 正确）。

**教训**：坐标语义（全局 vs 段内）跨层传递必须显式换算——「背景色正确但比例不对」一类 bug，用户给一组分段数值（cached/prompt/各段 tok）即可直接锁死定位，比拖拽截图猜快得多。

**断点反推九轮收敛链（更新）**：绝对比例（漂移）→ 段对齐（7debb43）→ 贯穿竖线（26e05e2）→ 段内比例 + 行内劈开（2291122）→ 贯穿竖线撤销（eef5f58）→ 端点单发误读诊断 + bp NaN 防护（⑨）→ 恒变段反推修正（6069cf4，**被 revert**——落 tail 物理合理）→ **分位换算修复（e651ebb，终态：反推不动、渲染层 segFrac 换算）**。

### 其他

- `/debug prompt <提示词>`：按当前投影直调 LLM，**不落盘不执行**，打印完整回包（耗时/finish_reason/usage/含缓存命中/tool_calls）——与投影转储配套（进什么 vs 出什么）
- `/context`：投影分段统计 + 缓存概况——分段数据**三级读取**（2026-08-29，commit e703c67）：内存 **live 缓存 `_proj_stats`**（真实投影装配时顺手记录，commit 4212f65）→ **旁车 `session_dir/proj_stats.json`**（上次真实投影 + 档位边界快照的存档，跨重启有效）→ 现算兜底（新 session 无存档时）。零重算、口径=真实发给模型的那份，输出带三态来源标注（live「采自上次真实投影 t336·s2，4分钟前」/ sidecar「采自旁车——上次真实投影的存档，跨重启有效」/「现算估算——本进程尚未跑过投影，且无旁车存档」）；另结合 llm_calls 最近 react 回包实测 prompt_tokens 校准。见 [context-engine · 投影分段统计](../architecture/context-engine.md#投影分段统计-context-改读真实投影缓存commit-4212f65)、[段统计旁车持久化](../architecture/context-engine.md#段统计旁车持久化proj_statsjson--context-三级读取2026-08-29commit-e703c67)
- `/stats`（CLI）/ /logs：文本版统计与日志
- restart.log（~/.agt/）：/restart 看门狗全程时序（含新进程 stderr）
- **唤醒链路观测点日志（commit e0ae60b）**：`src/agent.py` 中 `_bg` 路由 `push_message`（answer 入 caller inbox）与 `inbox_thread` 搬运（inbox→work_q）两处已埋诊断日志——排"子 Agent 完成后主 Agent 未唤醒"时直接看实例日志定位断点（需 `/restart` 加载新代码）

### 🐞 日志面板 · 场景标注（2026-08）

WebUI 右下角 🐞 入口（v0.20.1 引入；最多留 200 条滚动、error 未读徽标）实时显示 LLM 运行告警——回退链切换 / 限流换 token / max_tokens 截断 / 空响应重试 / 回退链耗尽，此前这些只进 log 文件、前端无从感知。2026-08-29 起**每条行尾附场景小括号**，一眼看出这次限流/回退是谁发起的：

```
回退 glm→deepseek-chat 原因=RateLimitError 退避5s (hook:before_turn·wiki_auto_maintenance·_main_)
空响应(疑似限流) 重试 1/3 退避5s 耗时0.4s (react·_main_)
回退链耗尽 tried=['glm','deepseek-chat'] (hook:turn_end·recap_gen·_main_)
```

scene 格式与 [llm_calls.jsonl](#llm_callsjsonl-每条记录) 同源：react/recap/wrap_up 尾缀 `·{agent_id}`；钩子三段式 `hook:{位置}·{工作流名}·{agent_id}`；空场景省略括号。

**三级日志：消息/警告/错误 + 毕业折叠事件进面板（2026-08-30，commit a3dbd45，用户提案「发生折叠/毕业或轮内小毕业就打一行日志说明发生了什么」）**：

- **sink 门槛 WARNING+ → INFO+**，level 三值 `info/warn/error`；`set_log_sink` 的 `_SinkHandler` 同时挂 **`agt.llm` 与 `agt.session` 两个 logger**——回退/限流之外，**毕业/折叠等上下文工程事件**实时进面板：`轮边界计划：升档 X 档 + 折叠 N 轮（目标 ≤95%×700000）`、`卫生性强制毕业 +N 刀（当前档曾 >60 轮）`、保命阀触发等（事件机制见 [context-engine](../architecture/context-engine.md#升档graduate-与折叠轮边界统一计划2026-08commit-1e9af8f)）
- 前端三级分色：**消息(info)=蓝灰底 / 警告(warn)=黄底 / 错误(error)=红底**
- 降噪：`成功`/`流式成功` 两条高频 info 日志降为 debug（否则每次 LLM 调用刷屏；llm_calls.jsonl 有更全记录）

**抽屉 push 布局（同 commit，用户提案「抽屉应插在整个聊天区右侧、把聊天区往左挤」）**：🐞/📐 抽屉打开时 `body.drawer-push` → 聊天区全链（header/planPanel/queueStatus/msgArea/attBar/controls/toolForm/inputBar）`margin-right:40%`（0.25s 过渡）——抽屉插在右侧让出的空间里，**不再覆盖聊天区**；竖屏（抽屉全屏覆盖模式）不挤；两抽屉互斥（开一个自动关另一个）；spec 被清空时自动解除挤压（防御）。生效：`/restart` + Ctrl+F5。

**四层链路**（scene 贯通）：

1. `src/llm_client.py`：`chat()` 进入时把 scene 写入 **ContextVar `_SCENE_CTX`**（线程隔离）、finally reset；`_SinkHandler.emit` 捕获 INFO+（2026-08-30 前为 WARNING+）记录读取后，以三参 `(level, msg, scene)` 回调 sinks。**为什么用 ContextVar 而非 client 实例属性**：utility client 被主/子 Agent/工作流线程并发共用，实例属性会互相覆盖（A 场景的告警挂上 B 的场景）。
2. `src/agent.py` 六处调用点：react 主循环 3 处（主调用/DSML 重试/空回答重试）/ recap / wrap_up 带 `agent_id`；同步与 async 钩子执行前给 utility client 设 `_scene_override = f"hook:{位置}·{工作流名}·{agent_id}"`，finally 恢复原值。
3. `src/chat.py`：`set_log_sink` 回调把 scene 塞进 `llm_log` 事件（主 Agent `_emit` 广播）。
4. `src/static/index.html`：`pushLogEntry(level, text, scene)` 行尾拼 `(scene)`。

#### 显示开关修复：勾选仍空白（2026-08-31，commit ef19875）

**症状（用户报告）**：设置面板勾「显示日志面板」后日志仍一片空白。

**根因——变量从未声明/初始化（虚报）**：`showLogPanel` 在 t504 加复选框时只"定位"过、从未落地声明——`pushLogEntry` 里 `if(!showLogPanel) return` 读到 **undefined（恒 falsy）** → 日志永远不渲染；复选框勾了也空白，checkbox 与显示逻辑无任何绑定，是纯摆设。

**修复四处（src/static/index.html，纯前端）**：

1. 模块级声明 `let showLogPanel = localStorage.getItem('show_log_panel') !== '0'`（缺省 true=显示）+ `setShowLogPanel(v)` 写 localStorage
2. **开启时补渲染关闭期间累计的条目**（`_logEntries` 上限 200 条滚动截断，关闭期间只进内存）——勾上后不仅新日志实时追加，关闭期间积压的也一次性补上
3. input 绑 `onchange="setShowLogPanel(this.checked)"`（原来裸 checkbox 无事件）
4. 设置表单回填 `cfg_show_log_panel`.checked = showLogPanel（纯前端状态，回填当前开关）

**生效**：Ctrl+F5 刷新即可，无需 /restart。

**教训**：复选框勾了没反应（尤其「勾了仍空白/无效」类）先查**目标变量有没有声明与初始化**——undefined 参与逻辑恒 falsy 是静默假象，比逻辑错误更难定位。

### 跨进程状态查询（/api/status）

**已实现并验证**（commit a922121，`src/server.py` POST `/api/status`）：返回实例运行时状态快照（18 个顶层字段 + 3 个嵌套数组），用于跨实例诊断。详见 [/api/status 端点](../features/api-status.md)。

**背景**：`AgentRegistry`（`src/registry.py`）是进程内全局对象，记录所有活 Agent 实例及其运行时状态。此前无跨进程 API 从外部查询 registry 内容，调试子 Agent 异步唤醒问题（如 [multi-agent registry 修复](../architecture/multi-agent.md#agentregistry-与-answer-路由修复2026-08) 所述场景）只能靠日志事后排查。现已补全。

**使用**：POST `/api/status` → JSON 快照（只读，registry 读取时已加锁/快照）。多实例部署可逐个采集做横向对比。改完源码需 `/restart` 生效。

**验证结论（2026-08-18，三阶段）**：
- **阶段一（通过）**：跨实例 POST `/api/status` 调用成功。结合 [三层消费机制](../architecture/multi-agent.md#三层消费机制当前代码消息不会丢前提进程存活) 确认：registry 正确注册 → answer 正常入队 → 三层消费无丢消息 → 主 Agent 被正确唤醒。原"子 Agent 完成后主 Agent 未唤醒"根因已定位为旧版 registry 为 None 导致消息未入队（非消费端丢失），代码已修复。
- **阶段二（根因已修正）**：9100 端口新实例反复退出（rc=0）的真正根因是**端口被旧实例（pid 22636）占用**，非此前推断的 entry point/端口探测问题——已 `taskkill` 清理，进程死亡导致 daemon 线程与 inbox 消息丢失的表象见 [三层消费机制](../architecture/multi-agent.md#三层消费机制当前代码消息不会丢前提进程存活)。
- **阶段三（进行中）**：端口清理后新实例稳定，stdin 通道端到端验证成功（`send_to_service` → busy=True）；唤醒链路两处核心观测点日志已埋（commit e0ae60b，见 [端到端验证状态](../architecture/multi-agent.md#端到端验证状态2026-08-18三阶段)）；新实例首轮因 proxy 响应极慢（单次 590+ 秒）未完成，观测点未触发，已挂定时巡检等待闭环。

**跨实例不止查询（2026-08）**：实例还可作为对方实例的 **WS 客户端**——收初始事件、只读 action、发消息驱动对方 agent 干活、斜杠命令（⚠️ 含 `/exit` 可远程关服）；服务无鉴权，跨电脑/公网使用需隧道。demo 见 `tools/remote_client_demo.py`，详见 [跨实例客户端](../features/remote-client.md)。

### 轮边界缓存观测（2026-08）

- **折叠事件（t206）**：/stats 单步深跌（98%+ miss），下一步即恢复 ~99.9% → 预期一次性成本，无需处置（折叠摘要 byte-stable）。见 [context-engine 折叠实证](../architecture/context-engine.md#折叠事件与缓存命中t206-实证2026-08)
- **正常轮边界（t224）**：/stats 显示 98%+ 命中，仅 1~2% 结构性重算 → 验证轮边界平滑路径已生效（未超 75% 阈值）。见 [context-engine 正常轮边界路径](../architecture/context-engine.md#正常轮边界路径t224-实证2026-08)
- **折叠判阈口径修复（2026-08）**：`_estimate_tokens` 估算分子补齐 tools schema——修前估算「以为达标」（271,623 判 ≤300K → 折叠 0 轮）而实际 419,284 超 win=400K（估算 vs 实际系统性差 ~147K/请求）。**症状**：新一轮初始 prompt_tokens 远超 400K×0.75 目标却折叠 0 轮 / 未见升档折叠日志。需升级代码 + `/restart` 生效。见 [context-engine 估算与校准口径闭环](../architecture/context-engine.md#估算与校准口径闭环tools-schema-补齐2026-08)
- **DeepSeek 端低命中排查（2026-08-29 实证定案）**：v4 后端对 messages 里**变化的 system 消息**做规范化、**tools 列表变化**也会 → **全序列缓存断**（miss 单价 ≈ hit 的 30-50 倍，GLM 仅 ~4 倍，代价极大）。三条铁律：①任何 system 变化全断；②tools 任何变化全断；③user/assistant 变化只断其后。框架已修（动态注入 user role + 工作流工具 sorted 重注册保 byte-stable）；自定义开发注意**别在投影里用变化的 system role，别在高频路径增删工具**。旧嫌疑 multi-token 轮换/TTL/随机路由均已否证或降级。判别探针 `probes/deepseek_v4_cache_probe*.py`（R12b 三行变体矩阵 3 分钟定位）。见 [context-engine 缓存行为实证](../architecture/context-engine.md#deepseek-缓存行为实证v3-位置敏感--v4-system-规范化2026-08-两代后端)
- **「投影远未到窗口却每轮毕业」＝ live 窗口旧值（2026-08-29，commit f57de5d）**：改 models.json 窗口后 `/reload models` 旧版只刷 llm profile、session 窗口副本不动——毕业/折叠仍按旧窗口算（实证：配置 700K/400K，live 实为 256K 档 → 投影 200K 对 192K 目标线持续贴线每轮毕业）。0.22.2 起四入口同步（reload 输出「session 窗口已同步」行即生效）；排障第一手证据 = 旁车 `proj_stats.json` 的 `win`/`fold_target` 字段。见 [context-engine · 窗口值生命周期](../architecture/context-engine.md#窗口值生命周期llm-固化副本--改窗口四入口同步2026-08-29commit-f57de5d)
- **「实测 381K < win 却每轮毕业」＝ 触发判定估算口径假想（2026-08-31，commit 95f9a00，用户报告）**：304bc16 判据已改对（顶窗才触发），但 `_plan_fold` 入口估算分子仍硬编码 **fc=0 假想**渲染（`_render_tiered_history(0)`，假装零折叠）——对已折叠 session（fc=282）假想恒超线（856K vs 实际投影 320K），每轮进压力路径升档顺移。修复：估算改用**实际生效折叠计划 `_planned_fold`** 渲染（fc=0 时两口径等价），验证 est 539,683 → 336,130 < 500K 零动作。**「每轮毕业」三案例排障**：旁车 `win`/`fold_target` 值错 = 窗口副本（f57de5d）；值对 + 判据错 = 保留线当触发线（304bc16）；值对 + 判据对仍毕业 = **估算分子假想（本条）**。见 [context-engine · 触发判定估算口径](../architecture/context-engine.md#触发判定估算口径fc0-假想--实际折叠计划2026-08-31commit-95f9a00用户报告)

### /restart 看门狗与 agt 入口（2026-08）

### /restart 看门狗：超时强杀兜底 + 日志按实例分离（2026-08，commit affdb09）

**背景（8000 实例用户报告）**：/restart 后浏览器一直等待，看门狗始终没拉起新服务，直到手动在 repo 启动一个新实例才触发旧实例恢复成功（用户纠正过机制：手动实例还在装配没起服务时旧链路就拉起了，退掉手动实例旧实例也不关——实际卡点是**新进程装配期**的共享资源交互，现场已失）。

**看门狗超时放弃（已修）**：旧逻辑父进程 300s 未退出 → **放弃重启**（服务已下线需手动启动）。修复：300s 未退 → `taskkill /F /T`（POSIX SIGKILL）→ **继续拉起流程**——`/restart` 是用户显式重启请求，卡死进程不应阻塞它；优雅退出留给正常退出，强杀留给明确要求重启的时刻。

**日志按实例分离（已修）**：多实例 stdout 此前**都追加写同一个 `~/.agt/restart.log`**——9000 与 8000 交错 16 万行，排障时搜不到彼此的段（追加写不互锁，但可观测性灾难）。修复：`~/.agt/restart-{mode}-{port}.log`（如 restart-web-8000.log / restart-web-9000.log），新进程 `-u` unbuffered——装配日志实时落盘（块缓冲会把输出困住几十分钟，事后无法判断新进程卡在哪个阶段）。

**下次复现时一眼定位**：`restart-web-8000.log` 里看门狗拉起实例的**最后输出行**就是卡点——停在「[MCP] 已连接 'python-lsp'」之后=卡下一个 MCP；停在「[rag] 加载 embedding 模型」=模型/HF 路径。候选：MCP stdio 双实例竞争（LSP 单实例锁）、HF 联网探测挂起、模型文件锁——若确认，下一步给装配阶段加超时保护（MCP 连接限时、`HF_HUB_OFFLINE` 兜底）。

### /restart 拉起即退：就绪后新进程无声退出——三层死因留痕 + stdin DEVNULL（2026-09-04，commit 6e08dae，用户报告）

**现象（programmer 8103 用户报告）**：/restart 后实例「无法正常拉起」，需手动在终端起一个新实例才恢复。

**日志还原现场（restart-web-8103.log 13:39 段）**——真相是**拉起了、就绪了、然后无声退出**：

```
[13:39:25] watchdog 启动：parent=156752（昨晚 22:12 拉起的进程）
[13:39:26] 父进程已退出 / 端口 8103 已释放
[13:39:26] 新进程已拉起 pid=169100
[13:39:41] ✅ 新进程就绪（HTTP 200）
✅ 已恢复会话：程序（46 轮）
再见！          ← 就绪 15 秒后新进程静默退出，只剩这一行，死因无迹可查
```

定性：worker 线程无声死亡 → 主循环（render_loop）检测到 worker 已死且事件排空 → 进程退出；旧代码所有退出路径都**不打原因**。

**复现（18103 同构链）**：同款 watchdog 链 + 同款 46 轮会话恢复，两次均正常存活 → **偶发/时序敏感**（疑与恢复瞬间某事件时序相关），非确定性 bug，本次未能当场抓到死因。

**修复：三层死因留痕（src/chat.py）+ 一层玄学排除（src/restart_watchdog.py），commit 6e08dae**：

| 层 | 改动 | 复发时日志给出 |
|---|---|---|
| worker 哨兵 | 到达时打一行 + 队列残留数 | `[worker] 退出哨兵到达（正常退出路径：信号处理器/exit/restart 命令）` → 查谁 put 的 None |
| worker 异常 | 外层 `BaseException` 捕获 + traceback | `[worker] ⚠️ 线程异常退出：...` + 完整栈 |
| render_loop | 三个退出点各打原因 | 区分 `quit_check`（CLI 两段式 Ctrl+C）/ `worker 线程已死亡`（异常看上方 [worker] 行；无则为止损哨兵）/ `_quit` 事件（第二次 Ctrl+C） |
| watchdog stdin | 拉起时 `stdin=DEVNULL` | 排除隔代 DETACHED 链上无效 handle 传递的未定义行为；`_stdin_thread` 读 DEVNULL 得确定性 EOF → return，无副作用 |

**机制澄清（「手动起新实例就触发」的真相）**：watchdog 确认新进程就绪（HTTP 200）后即撤离，新进程随后死掉**没有任何机制再拉**——手动起的新实例只是顶替占位（抢占端口后服务表象恢复），不存在「触发旧进程复活」。

**下次复发**：看 `~/.agt/restart-web-{port}.log` 最后一段，诊断行直接锁定死因——哨兵行→查信号/exit 路径；⚠️ 行→完整栈；render_loop 退出行→区分三出口。与[超时强杀 + 日志按实例分离](#restart-看门狗超时强杀兜底--日志按实例分离2026-08commit-affdb09)同属 /restart 链路排障；浏览器侧时序坑另见 [user-interaction · /restart 重启双坑](../features/user-interaction.md#restart-重启双坑电脑无端多开-tab--早连页签空白2026-08commit-7ca6cfc)。

## /restart 端口预检 SO_REUSEADDR：TIME_WAIT 误判占用——实例掉线根因（2026-09-19，随 v0.29.5）

**现象（CNB 容器 brick 实测）**：`/restart` 后实例静默起不来、setsid 重启脚本失败——端口预检（bind 探测，**占用则立即失败、不进 uvicorn**）在**刚重启**时误报「端口已占用或无权限」：旧进程 kill 后 5s 内再起，端口处于 **TIME_WAIT** 状态，裸 `socket.bind` 报 `EADDRINUSE`。

**根因**：预检没开 `SO_REUSEADDR`，与 uvicorn 真实监听语义不一致——uvicorn 自身默认开该选项，所以「预检说占用」时实际监听是能成功的（自相矛盾：预检成了新故障点）。表现为 **setsid 重启脚本失败、实例掉线**。

**修复（src/server.py，commit 随 v0.29.5）**：预检 socket 加 `s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)` 再 bind——预检与真实监听语义自此一致。

**配套（容器侧）**：`okx/start_agt.sh` 加固——kill 旧进程后**循环探测端口 bind 可用**再启动（实测等待 ~5s TIME_WAIT 自然释放），见 [OKX A2A · 容器更新](../features/okx-a2a.md)。

**教训**：凡「预检/探测」类代码必须与目标程序的实际行为同语义（同选项、同协议栈）——预检不是独立真值源，是真实监听的提前模拟，语义漂移即新故障点。与 [callback AGT_HOME 修复](../features/external-injection.md#agt_home-读取-bug所有回调被拒2026-09-19commit-523f8ba) 同族：凡「读全局配置/探测资源」都要过**真相源的解析层**，`~/.agt` 与裸 bind 都只是默认值。

### `agt --help` / `--version`（2026-08，commit 0e186c9）

**背景（用户观察）**：Agent 新环境探索时常用 `agt --help` 获取帮助——此前不支持，直接进交互。修复：`_early_argv()` 支持 `--help/-h/help`、`--version/-V`，打印能力概貌后退出（不进交互），`agt`/`agt-web` 两入口都有；无参数直通不变。与 README「Agent 上手指引」闭环（[multi-instance 边界](../architecture/multi-instance.md#边界与后续)）。

#### 单横线变体补齐：`-help` / `-version` / `-v`（2026-09-14，commit 9148a15，用户提问触发）

**用户问**「是不是还不支持 `agt -version` `agt -help` 这样的指令」→ 实测定性：**双横线早已支持（上节 0e186c9），单横线变体是漏的**——`_early_argv()` 两个别名清单只列了 `--help/-h/help//help` 与 `--version/-V/version`，`-help`/`-version`/`-v` 不在清单 → fallthrough 进正常启动路径（打印欢迎横幅 + 连 MCP → 进交互 REPL，subprocess 里 stdin 关闭才 rc=0——终端用户视角就是「敲了没反应，进了个界面」）。

**修复（src/chat.py 两行，commit 9148a15）**：help 清单补 `-help`；version 清单补 `-version`/`-v`。`agt`/`agt-web` 两入口同享（`_early_argv` 共用）；无参数直通不变。当前支持矩阵：

| 变体 | 行为 |
|---|---|
| `--version` / `-version` / `-v` / `-V` / `version` | 打版本号退出（rc=0） |
| `--help` / `-help` / `-h` / `help` / `/help` | 打能力概貌退出（rc=0） |

**验证**：7 变体全过 rc=0（版本三连 → 0.27.2；帮助四连 → 帮助首行）。已装 0.27.2 的实例（CNB/远端）要等下个版本 `pip install -U agt-agent`（参数解析在启动时，升级后重启进程自然生效；镜像同步慢可加 `-i https://pypi.org/simple`）。

## 常见错误对照

| 症状 | 原因 → 处置 |
|------|------------|
| BadRequestError 400 "has no provider supported" | model id 写错（逐字符与 /v1/models 核对） |
| 400 "only 1 is allowed...temperature" | kimi 类模型限制 → 换模型或 provider 侧适配 |
| 400 code 1210「该模型始终思考，不支持关闭思考；请使用 low、high 或 max」 | GLM 类「始终思考」模型收到了 `enable_thinking` 参数（条目 `thinking:true` / 全局或 per-node 思考开关都会发）→ 条目改配**档位字符串** `"thinking": "low"` 等（发 `thinking={type:档位}`、永不发 enable_thinking，2026-08-31 commit 99f3bca；`/restart` + Ctrl+F5 后设置页六选下拉改档位），见 [thinking 三态](config-and-models.md#thinking-三态bool-开关与档位字符串glm-始终思考模型2026-08-31commit-99f3bca) |
| utility 通道连续 400（钩子/辅助 LLM 报错） | 进程内通道状态异常 → `/restart` 重启即恢复（调试 [wiki_auto_query](../features/wiki-auto-query.md) 时遇到） |
| 工作流 LLM 节点选了模型 X，llm_calls 里却全是 utility/回退链、**没有一条 X 的记录** | **`_get_llm` 静默 fallback**：MODELS 是**启动时快照**，X 是进程启动后新加进 models.json 的条目 → `get_profile(X)` KeyError → 悄悄回退 ctx.llm（0d852a0 起打 warning）。**85a41fd 根因修复：`get_profile` 入口惰性 mtime 重载**——models.json 磁盘变化自动重读，运行中进程下次取 profile 自动可见新条目，**无需 /reload models**。判别口诀：**llm_calls 无 X 记录 = 请求从未发出 = 换模型发生在请求前**；有 X 记录（400/429）才是 provider 侧问题（recap_gen 三轮排障案例，见 [workflow-hooks · `_get_llm`](../architecture/workflow-hooks.md#_get_llm-静默-fallback-加日志与-models-惰性重载根因修复2026-08)） |
| 空响应连续 3 次 | 限流/服务波动 → 自动退避重试+回退；ModelScope 空壳 200 是已知病 |
| 回答是 XML 状 `<｜｜DSML｜｜invoke...` | 模型把工具调用泄进 content → llm_client 自动兜底解析；仍残留会提示重试 |
| tool_calls 与 content 同现 | 思考误放 content → 自动转移 content→reasoning（投影保 CoT） |
| /stats 命中率**单步深跌**（如 98%+ miss），下一步即恢复 ~99.9% | **折叠（fold）事件，预期一次性成本，无需处置**：轮边界 `_plan_fold` 计划触发全档折叠，历史段整段全价重算（t206_s7 实证，见 [context-engine 折叠实证](../architecture/context-engine.md#折叠事件与缓存命中t206-实证2026-08)）。新模型下折叠只在**轮边界**统一计划（先升档到 75% 再折叠到 75%），不再轮内随机触发——单步深跌即轮边界重排的代价，之后轮内零调整、缓存整段命中。区别于：持续骤降且与 utility 交错=驱逐；恒 0=随机路由（见下行两条）。**排障速查**：/stats 折线图看到异常点 → 拖拽扫描（或 hover）tooltip 获取 t{N}·s{M} → 打开 `projections/t{N}_s_{M}*.json` 直接看当时完整投影（2026-08 起转储为 JSON pretty-print 负载本体，见 [turn/step 轮步标记](#stats-页webui-统计按钮)） |
| 新一轮初始 prompt_tokens 远超 win×0.75（如 win=400K 时 >300K）却**折叠 0 轮**、无升档/折叠日志 | **`_estimate_tokens` 漏算 tools schema（旧代码）**：估算≠实际（实际含 130+ 工具 schema 的 ~264K 字符），计划「以为达标」实超窗 → 升级 session.py/agent.py 修复 + `/restart`（见 [context-engine 估算与校准口径闭环](../architecture/context-engine.md#估算与校准口径闭环tools-schema-补齐2026-08)）。排障佐证：llm_calls.jsonl 实际 prompt_tokens 与 /stats 或估算口径相差一个量级（十万级） |
| 某端点缓存命中骤降 | per-token 驱逐：utility 与 react 共用 token → 分条目分 token |
| 某端点命中率恒 0 | 随机路由或 provider 不支持缓存 → 链路后置 |
| 中断轮"消失" | 已修复（start_turn 防御归档，answer=中断标注）；旧数据读档可見 |
| 中断轮点「继续」报“最后一轮已正常完成，历史中也没有可继续的中断轮” | 已修（2026-09-22，用户实锤）：`_INTERRUPT_MARKS` 集合漏“（异常中断：xxx）”形态（run() 异常逃出路径写入的标注此前未登记）+ 前缀带尾括号对带原因后缀文案 `startswith` 恒 False → 异常中断轮被判“已正常完成”拒绝恢复；两层修复（session.py 集合补齐/去尾括号 + index.html 前端判定精确等值改前缀匹配），`/restart` + 强刷生效（见 [resume-interrupted](../features/resume-interrupted.md)） |
| 工作流编辑后保存丢子画布 | 已修复（exitComposite 从栈顶帧父层写回）→ 强刷编辑器 |
| Windows 闪终端窗 | 已修复（子进程统一 CREATE_NO_WINDOW）→ agt ≥ 0.18.1 |
| 子 Agent 调用后主 Agent 不响应 | **先看下一行**：若伴随实例反复退出 rc=0 → 多为端口被旧实例占用（`netstat` 查 pid → `taskkill`） |
| answer 完成后插话不消费、滞留到用户发下条消息才注入 | 已修（commit fb115aa）：answer 后只查 inbox、漏 pending_messages（插话队列）→ 现 inbox 空时兜底消费插话队列，自动 `background_trigger·user_insert` 开新轮；旧进程需 `/restart`（见 [user-interaction](../features/user-interaction.md#插话全生命周期2026-08-19-修复闭环commit-fb115aa)） |
| 并行钩子（同 hook 挂多工作流）某行「执行中」永远闪烁不消失 | 已修（commit fb115aa）：前端单数 runningWf 被后启动的钩子覆盖引用 → 改 Map 按 hook::name 独立跟踪；`/restart` + 强刷生效（见 [user-interaction](../features/user-interaction.md#并行钩子执行中状态跟踪修复2026-08-19)） |
| 手机 `/restart` 后电脑无端多开一个浏览器 tab，新 tab 显示「(当前对话)」需手动刷新才见会话 | 已修（commit 7ca6cfc）：重启链路 `open_browser` 无条件开 tab + `/resume` 恢复慢于页面连接、完成后又无推送 → 重启场景跳过 open_browser（检测 `AGT_RESTART_*` env）+ 恢复即 `broadcast_session_state` 广播全端；旧进程需 `/restart`（见 [user-interaction](../features/user-interaction.md#restart-重启双坑电脑无端多开-tab--早连页签空白2026-08commit-7ca6cfc)） |
| 「⏳ 工作流执行中…」行不可点击、看不到节点进度 | 旧进程代码（事件不带 run_id）→ `/restart` 后新运行即可点击打开 [/wf/monitor 实时观测](#wfmonitor-工作流运行观测页2026-08-20新commit-8aeb21a) |
| 观测页节点预览无 📄、点不开全文 | 旧进程（无 full 存储）或**全量预算（20M 字符）耗尽**后只存预览；先 `/restart`，仍不行即预算耗尽属预期降级（见 [wf-monitor · 节点全文查看](../features/wf-monitor.md#节点全文查看2026-08-20commit-bb56a82)） |
| session 落盘失败直接异常、阻塞 react（toollog / _origin / meta 裸写） | 已修（2026-09-02，commit e5f2733）：三处裸写容错——`_atomic_write_lines`（toollog 每步写·最热点）+ `save()` 的 `_origin.txt` / `meta.json`——失败只告警不抛，内存 session 仍是真相（见 [存档写盘容错](#存档写盘容错session-落盘失败不再阻塞-react2026-09-02commit-e5f2733)） |
| WebIDE 文件树显示「不受支持的断点图标」+ 打开时弹「选择要管理的远程代理」/ 标签页名是翻译字面量 | **serve-web 1.134 把 `?folder=` URL 参数误路由成「远程代理」会话**；深层诱因是中文语言包 web 资源经 `vscode-unpkg.net` 代理 403 致 l10n 字面量泄漏 → 已修：服务端 `--default-folder` 直开工作区、URL 零参数，`/restart` 生效；残留图标/文案异常在 WebIDE 内 `Ctrl+Shift+P → Configure Display Language → English` 一次即治（见 [webide](../features/webide.md#注意事项)） |
| HTTPS 反代域名（CNB / Cloudflare Tunnel 等）打开 WebUI 控制台刷 Mixed Content + `SecurityError: Failed to construct 'WebSocket'`，点工具再报 `Cannot read properties of null (reading 'send')` | 已修（v0.27.1，commit 57a2d30）：index.html `connectWS()` 硬编码 `ws://`，HTTPS 页面禁止发起不加密 WS → 协议自适应（`https:` 页面用 `wss://`，边缘代理终结 TLS 后转容器内 ws，服务端零改动）；升级 + `/restart` + 强刷（见 [user-interaction · WS 协议自适应](../features/user-interaction.md#ws-协议自适应cnb-https-反代-mixed-content-修复2026-09-13v0271)） |
| 大投影轮 LLM 调用恒 413 `Maximum request body size 1048576 exceeded` | **本地 proxy 根 app 的 aiohttp 默认 1MB 请求体上限**（传输层问题，非投影/压缩）：`web.Application()` 默认 `client_max_size=1MB`，且 subapp 自设的同名参数**从不生效**（request 由根 app 工厂创建时固化根 app 值）→ 根 app 构造显式 `client_max_size=256MB`（2026-09-22 修复，投影/折叠零改动，win=40 万 tok ≈ 1.2MB 距上限 200 倍，见 [proxy-supervisor](../features/proxy-supervisor.md#413-字节墙aiohttp-默认-1mb-请求体上限2026-09-22-修复)） |
| 轮已答完（会话归档）但前端「处理中」灯不灭、`/api/status` 报 `busy=True` | **两点成因**：① 真卡死——每轮开头的快照 git 超时只 kill 本进程不杀树 → worker 永卡 `subprocess.join`，`finally: busy=False` 永不执行（2026-10-16 已修：`_run_cmd` 超时杀进程树 + 快照仓 exclude 自噬自愈，见 [snapshot-rewind](../features/snapshot-rewind.md#git-超时不杀树--worker-永卡-busy-恒亮_run_cmd-杀树--快照仓-exclude-自噬自愈2026-10-16用户实锤96349635)）；② 显示假象——斜杠命令（含 `/status` 自己）在 `_worker` 里被无条件标忙（已修：busy 只标真跑任务的项，见 [user-interaction](../features/user-interaction.md#busy-恒亮双层根因worker-永卡快照-git-超时不杀树--斜杠命令自标忙2026-10-16用户实锤963496359637)）。**先 py-spy 看 worker 栈再定性** |
| 重启后发消息无反应（events.jsonl `turn_start` 后零事件、llm_calls 空档、投影折叠摘要吃到 `len(turns)`） | **折叠螺旋**（2026-09-30 t1231 事故）：存档边界丢失 → L0 全量窗口暴涨（4→26 轮）→ `_plan_fold` 逐轮碎刀折叠、每刀全量重渲染 1200+ 轮，**首请求之前即卡死**——已回滚 tier_boundaries recalc-only（73809ea），改存档优先 + 缺失才重算兜底；受损存档用一次性脚本（如 `test/repair_meta_t1231.py`）写回 `fold_count` + 末端边界阶梯，turns 明细都在 events 无损。诊断口诀：**首请求前卡死看 fc 与末端边界阶梯**（见 [context-engine 回滚后记](../architecture/context-engine.md#边界不持久化73809ea当日回滚存档优先缺失才-recalc-兜底2026-09-30t1231-事故)） |

### 桌面版数据根：统一 ~/.agt（旧：迁移被短路 → session 空 + 模型读 workspace models.py）

- **桌面版数据根统一 `~/.agt`（2026-09-10 · 十四轮，用户裁定，commit 8ed30f6）**：桌面版**不再**迁 `%APPDATA%\Agt`——与 CLI/pip 版共用一份数据（session / 模型配置 / 长期记忆不再分叉）。`resolve_agt_home()` 桌面分支只调 `_reclaim_legacy_appdata()` 把此前迁出去的产物搬回（只搬缺失项、不覆盖、失败静默）；`%APPDATA%\Agt` 仅留系统侧产物（Launcher recent / 桌面日志 / 实例锁）。排障：新产物首启会打印一次「📦 数据根统一：回收 … → `~/.agt`」。见 [桌面版 · 数据根统一回退](../features/desktop-mode.md#数据根统一回退桌面版不再迁-appdata2026-09-10--十四轮用户裁定commit-8ed30f6)
- **旧症状（已随方案回退消失，留作教训）**：桌面版选 repo 后 session 下拉框空 + 模型读的是 repo 里的 `models.py`（不是被打进包）——当时因桌面数据目录 `%APPDATA%\Agt` 的首次迁移被 launcher 预建目录短路 → 空配置空存档 → config 向后兼容回退读 workspace 的 `models.py`。**通用教训仍成立**：初始化/迁移判据必须是**业务数据存在性**，不能用目录 `exists()`（launcher / 日志 / 缓存会预先建目录）。见 [桌面版 · 迁移判定 bug](../features/desktop-mode.md#迁移判定-bug目录存在--已初始化launcher-预建目录短路迁移2026-09-10--七轮)

### 桌面版发布：云构建为主（GitHub Actions）

- **桌面版发布走云构建（2026-09-10 · 十三轮）**：`.github/workflows/desktop-release.yml` — push tag `v*` 自动出 GitHub Release（附 `Agt-Desktop-<ver>-win64.zip`）；Actions 手动触发只出 artifact 供试装。**发布前门禁**：`Agt.exe --selftest` 必须打印 `SELFTEST_PASS`（拦缓存旧字节码 / 漏收集 workflow_node_api 类坏产物），步骤用 `Start-Process -RedirectStandardOutput/-RedirectStandardError` + `WaitForExit(180000)` 兜底——**挂起 3 分钟即明确失败**，不再拖到 job 级 45min 被 canceled；stdout / stderr / `selftest_result.txt` 三份输出全部 cat 出来再判定（GUI 子系统 exe 在管道下 stdout 曾只剩末行，明细全丢——文件通道是确定性通道，2026-09-10 · 十七轮）。版本戳由 `tools/ci_stamp_version.py` 把 `paths.VERSION` + `packaging/version_file.txt` 同步为 tag 号。本地 `python release.py --desktop` 降为兜底（离线/应急，不 bump 版本、不上 PyPI）。见 [桌面版 · 云构建 + Release](../features/desktop-mode.md#云构建--releasegithub-actions-流水线2026-09-10--十三轮spec-决策云构建为主)
- **CI 脚本输出编码坑（2026-09-10 · 十五轮，实测必修）**：GitHub `windows-latest` 的 Python（3.12+）stdout 默认 **cp1252**，脚本里 `print` 中文 → `UnicodeEncodeError: 'charmap' codec can't encode ...` 直接崩（本地终端 GBK/UTF-8 不复现）。双层兜底：workflow 顶层 `env: PYTHONIOENCODING: utf-8` + `PYTHONUTF8: "1"`（护住所有 python 步骤）+ 脚本内 `sys.stdout/stderr.reconfigure(encoding="utf-8", errors="replace")`；跑 python 的步骤统一 `shell: pwsh`。**通用教训**：CI 里别裸 print 非 ASCII，「本地能跑」≠「CI 能跑」
- **selftest 挂死 → job 被取消（2026-09-10 · 十六轮，实测）**：Actions 日志只有 `Error: The operation was canceled.`，看不出崩在哪——根因是 selftest import 了 `web_desktop`（pywebview），**无桌面会话的 runner 上 pythonnet/.NET 初始化挂住不返回**（本机有 WebView2 不复现）。修复双层：① selftest 去 GUI 化（清单移除 web_desktop，改补 workflow/multiagent/llm_client/tools，资源 6 项，插件逐个 try，外置工具 py_compile）② 门禁步骤加 180s 超时。**通用教训**：CI 门禁脚本必须**确定性退出**，GUI/.NET/网络/交互式输入都不能进门禁路径；门禁步骤本身要有超时兜底（「挂住」比「失败」更难诊断）。见 [桌面版 · selftest 去 GUI 化](../features/desktop-mode.md#selftest-去-gui-化ci-挂死根因与双层修复2026-09-10-十六轮)
- **门禁只报 `SELFTEST_FAIL`、看不到 ❌ 明细（2026-09-10 · 十七轮，用户贴 Actions 日志）**：门禁步骤正常结束（不再挂起），但日志只有 `SELFTEST_FAIL` + `Write-Error: selftest 未通过`——**根因 = GUI 子系统 exe（`console=False`）在 `Start-Job` 管道下 stdout 句柄继承不完整**，`Write-Host $out` 只出最后一行，全部 ✅/❌ 明细丢失（不是 selftest 没跑完，是明细被丢了）。修复双层：① `src/desktop_entry.py` 逐项结果同时写 `cwd/selftest_result.txt`（**文件是确定性通道**，print 通道再怎么丢都能 cat）② 门禁改 `Start-Process -RedirectStandardOutput/-RedirectStandardError` 显式重定向 + `WaitForExit(180000)`，三份输出全 cat 再判定。**拿到明细后的头号嫌疑 = 环境遮蔽**：本机构建装了全家桶（torch/playwright/modelscope…）→ Analysis 全收集；CI 只有 requirements.txt + pyinstaller + pywebview → 引擎某模块顶层 import 缺库 → 不收集 → 产物运行时 `ModuleNotFoundError`（解法：补 CI 安装清单或 spec `hiddenimports`）。**通用教训**：CI 里「拿到完整输出」和「拿到正确退出码」是两件事——门禁除退出码外必须有文件通道承载明细。见 [桌面版 · selftest 明细落文件](../features/desktop-mode.md#selftest-明细落文件--门禁改-start-process-重定向2026-09-10--十七轮commit-待推)
- **用户侧发版三步**：`git push` → Actions 手动 Run workflow 试装（约 10-15 分钟）→ `git tag v0.26.5 && git push origin v0.26.5` 自动出 Release。本机未装 `gh`，Release 由 Actions 创建，无需 gh

### 磁盘满（Errno 28）：工具失败 + 文件写坏的处置顺序


### 磁盘满：工具莫名失败 + 源文件被写坏（2026-09-29 事故）

**现象链（D 盘 0GB）**：实例调 `run_python` 后「进程挂了」→ `edit` 报 `OSError: [Errno 28] No space left on device` → 被编辑的源文件被写成 **0 字节** → 连 `git checkout` 也失败（`.git/index.lock` 写不进）。表象像代码 bug，真凶是环境。

**处置顺序**：

1. 查空间：`python -c "import shutil;t,s,f=shutil.disk_usage('D:/');print(f//2**30,'GB free')"`
2. **清最大即释项**：`dist/` `build/` `packaging/dist` `packaging/build`（本轮 2.4GB）+ 递归 `__pycache__`
3. 清残留锁 `.git/index.lock` → `git checkout -- <被写坏的文件>` 恢复
4. **校验恢复**：文件大小 / 行数 + 关键指纹 grep（本轮 `agent.py` 恢复为 165177 字节 / 2576 行）

### `python src/chat.py` 直跑 = CLI 无端口——「发消息无响应」第一疑点排除（2026-09-30）

两种入口分流（2026-09-30 实测澄清）：

| 入口 | 代码路径 | 行为 |
|---|---|---|
| `python src/chat.py` | `__main__` → `main()` | **CLI 交互 REPL**（等价 `agt` 命令）——消息在终端里敲；**不起 Web 服务、不监听任何端口** |
| `agt-web` | `web_main()` | WebUI：起服务 + 开浏览器 |

想直跑 workspace 代码开 WebUI：`pip install -e .` 后 `agt-web 9000`（或不装包直接 `python -c "import sys; sys.path.insert(0,'<src 路径>'); sys.argv=['agt-web','9600']; from chat import web_main; web_main()"`）。

当次「WebUI 发消息无响应」的真因是另一个 bug（直跑实例每轮钩子解析 NameError）：[workflow-hooks · 全局工作流目录后记](../architecture/workflow-hooks.md)。

### 「磁盘改了但页面不生效」：pip 实例跑的是 site-packages 实体，不是 repo（2026-10-04）

**现象链（2026-10-04 收藏按钮位置改动轮暴露）**：repo 里改了前端代码，9000 实例页面刷不出来；同期 `pip install -e .` 多次尝试**每次都在卸载旧包阶段失败**。

**根因（两层叠加）**：

1. **exe 文件锁打断 pip**：三个 `agt-web.exe` 实例同时在跑（9000 本尊 + 50052 + 9888），都锁着 `Scripts\agt-web.exe`——pip 换装（先卸载旧 distribution）阶段被文件占用直接中断，editable 永远装不上；
2. **实例 import 的根本不是 repo**：三个实例加载的都是 Roaming 用户 site-packages 的**实体 src 包**——不是 editable、也不是 workspace repo。repo 磁盘改动与运行进程零关联，「磁盘改了但页面不生效」由此而来。

> ⚠️ 口径修正：此前发布记录普遍写「本机 editable 安装，`/restart` 即生效」——对本机这三个 web 实例**不成立**（它们跑 site-packages 实体）。`/restart` 生效的前提是**进程 import 的那份代码已更新**，不是 repo 更新了。

**处置（当日）**：把 repo 最新代码（含绝对路径放行、收藏按钮等全部本地补丁）**完整复制回 site-packages 实体包**——三实例与 repo 语义等价，重启安全。静态资源（index.html 等）服务端按 mtime 判新 → 改完 **Ctrl+F5 即生效、无需 /restart**（这也是纯前端改动一贯免重启生效的机制基础）。

**遗留与计划**：真 editable 安装需要三实例都释放 exe 的窗口期（如集体重启时）；下版发版流程补一步「发版后同步 site-packages」（或挑窗口 `pip install -e .`）。

**排障口诀**：「改了没生效」先查**进程 import 的是哪份代码**——repo / site-packages / editable 三份并存时，改错一份=零效果。`pip show -f <包名>` 看 Location 是否 editable；Python 侧打印模块 `__file__` 一击定位实体路径。

### pip install -e . 后 ModuleNotFoundError: config——包内扁平导入的自愈（2026-10-09）

**现象（2026-10-09 用户实锤）**：`pip install -e .` 后启动 `agt-web` 直接崩在入口：

```
File "D:\AI_Usings\Agt\src\chat.py", line 17, in <module>
    import config
ModuleNotFoundError: No module named 'config'
```

注意迷惑点：**src 包找到了、chat.py 也加载了**（traceback 能指到具体行），只在「入口第一条包内 import」那一刻断链——看着像 config.py 丢了，其实文件好端端在 `src/config.py`。

**根因**：`src/` 下模块互相用**扁平绝对导入**（`import config` / `agent` / `paths` …），不写成包内相对导入；这层能成立**完全依赖 `src/__init__.py` 把 src 目录 insert 进 sys.path**。当 `src` 以「**不执行 __init__.py**」的形态被加载时，注入缺席 → 断链。能触发它的形态：

- `src` 被当作 **namespace package**（目录里 `__init__.py` 缺失 / 被半途卸载删掉）；
- `src` 由 **meta-path finder**（pip editable finder）等外部机制提供规格；
- 任何 `__init__.py` 未被执行、而 sys.path 又没有 src 目录的场景。

**一行复现**（cwd 别在 repo 下）：

```python
import sys, types
m = types.ModuleType("src"); m.__path__ = [r"D:\AI_Usings\Agt\src"]; sys.modules["src"] = m
import src.chat          # → 与用户 traceback 逐行一致
```

**修复（commit a3b3c0a）**：`src/chat.py` 入口在**任何包内 import 之前**自带一层幂等注入——启动不再依赖 `__init__.py` 是否被执行，pip editable / site-packages 实体 / 桌面平铺三种形态通吃：

```python
_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)
```

**验证**：同场景复跑 → `src.chat OK` / `config OK`；`py_diag` 无问题；隔离工作区起 WebUI（9623）→ `ready=true`、tools 163、无 traceback。

#### 后记：真凶闭环——site-packages/src 运行时遗留目录劫持 import src（2026-10-10，v0.34.3 轮隔离）

**2026-10-10 真凶闭环（v0.34.3 发布轮顺手隔离）**：昨天（10-09）editable 启动崩 `No module named 'config'`，今天挖到了底层根源——**site-packages 里存在一个运行时写进去的 `src` 遗留目录**（此前 pip 在线版实例运行时把孤儿模块 + 数据文件写进了 site-packages 的 src 包目录，不是 pip 安装产物）。加载链：PathFinder 先命中这个实体目录 → `src` 以**不执行 `__init__.py`** 的 namespace package 形态加载 → 上一节的包内扁平导入断链（正是 traceback 形态）→ 而 editable finder 在 meta_path **末位**，永远轮不到——editable 装了等于没装。

**处置**：遗留目录隔离改名 `src.__stale_bak_20261010`（非删除，留证可查）。验证：双 cwd（repo 内 / repo 外）`import src.chat` 均干净解析到 repo 源码——editable 自此真正接管。

**教训**：包目录不是只读领地——**运行时进程可能往 site-packages 里写东西**（日志 / 数据 / 误写入的模块），长出一个「看起来像包」的劫持目录；「装了 editable 却跑别的代码」这类悬案，`ls site-packages/src` 看内容里有没有**非包产物**即可定性。机制层补充见[下方 editable 落地关键机制](#顺带两条-editable-落地关键机制排查-e-装了却不生效装不上用)。

### 进程冻死不自愈：transformers TF 连带 import（2026-10-10，commit ac753c0）

**现象**：fresh 实例启动期整个进程冻死数分钟不自愈——页面导航 60s+ 超时、curl 全 000、`/restart` 看门狗等不到就绪。

**根因（py-spy 实锤，不是猜的）**：transformers 默认 `USE_TF=AUTO` → import 时探测并**连带加载 tensorflow**（oneDNN/tf_keras 原生初始化：GIL 长持 + 原生线程池）——无名原生线程 active+gil 永持，所有 Python 线程（含事件循环）饿死。触发条件：RAG 预热导入期 × 页面加载并发。

**修复**（commit `ac753c0`）：`_hf_local_offline()` 钉 `USE_TORCH=1` 跳过 TF 探测（导入 20.5s→12.2s，tensorflow 完全不加载）+ 预热延迟 15s 错峰 + 单飞。全貌见 [RAG · 环境隔离](../features/rag.md)。

## 同 repo 单实例约束（2026-10-09 明确）

## 同 repo 单实例约束（2026-10-09 明确）

**一个 repo（同一 workspace 路径）只支持单实例运行**；要多实例请用不同 workspace。背景：用户确认「一个 repo 不支持两个实例并发对吧」——结论成立且随共享 toollog 落地变得更硬：

| 场景 | 结论 |
|---|---|
| 同 repo 同 workspace 双实例 | ❌ **互踩**——events.jsonl / meta.json / 共享 toollog.jsonl 是同一批文件，**无跨进程锁**：autosave 原子写互相覆盖、toollog append 的大 result 行理论可交错劈开（小行 append 基本安全，无契约保证） |
| 不同 repo（不同 workspace） | ✅ 天然隔离——存档在 `~/.agt/repos/<key>/sessions/` 各一套（见上文存档布局） |
| 跨机实例（如 9000 与 20048） | ✅ 不同机器不同 repo，无影响 |

**要多实例 = 多开 workspace**（每个 workspace 自动一套独立存档目录）。真要支持同 repo 多实例需引入跨进程文件锁（meta/events 原子写互斥 + toollog 追加锁）——独立课题，按需再做。2026-10-09 toollog 改 **repo 共享单文件**（[toollog · 共享单文件](../features/toollog.md#repo-共享单文件2026-10-09-二轮定稿commits-1c320c8--f0d1e92)）后，不同 session 的写入耦合进同一文件，双实例风险面进一步集中。

关联：[session 分支机制 · 注意事项](../features/session-branching.md)、[toollog · 注意事项](../features/toollog.md)。

## 顺带两条 editable 落地关键机制（排查“-e 装了却不生效/装不上”用）

| 机制 | 含义 | 处置 |
|---|---|---|
| editable finder 装到 sys.meta_path **末尾** | 而 `PathFinder` 在它前面 → **只要 site-packages 里还存在实体 `src` 目录，PathFinder 先命中实体副本，editable 完全不生效** | 必须**删除/改名** `site-packages\src`，editable 才接管（这是“改了 repo 页面不刷新”的机制层原因） |
| `pip install -e .` 会**卸载旧版 + 重写 `Scripts\agt-web.exe`** | Windows 锁运行中的映像文件：只要有 `agt-web.exe` / `agt.exe` 实例在跑，卸载/写脚本阶段 PermissionError → pip 中止 | 需**实例停机窗口**才能装；或走“免 pip 手工放 pth+finder”的等价路径 |

**遗留目录的第三种来源（2026-10-10 实锤闭环）**：上表「实体 `src` 目录」甚至**不需要 pip 装出来**——pip 在线版实例的运行时写盘（孤儿模块、数据/日志误写进包目录）就能在 site-packages 里长出一个 `src` 遗留目录。当日实锤：正是这样一个运行时遗留目录以 namespace package 形态劫持 `import src`（[ModuleNotFoundError: config 真凶闭环](#pip-install--e--后-modulenotfounderror-config包内扁平导入的自愈2026-10-09)），editable 恒被 PathFinder 压住。鉴别法：`ls site-packages/src` 里出现**非包产物**（数据文件 / 日志 / 孤儿模块）= 运行时遗留，隔离改名即净。

**免 pip 的等价 editable 落地**（不碰被锁的 exe）：把 editable wheel 里的 `__editable___agt_agent_<ver>_finder.py` + `__editable__.agt_agent-<ver>.pth` 放进 site-packages（解释器启动时由 .pth 加载），再把实体 `src` 目录改名/删除。⚠️ **pth 只在进程启动时读取 → 必须重启实例才生效**。

**排障口诀**：`ModuleNotFoundError: 同级模块` 但入口文件能加载 → 先打印 `src.__file__` 和 `src.__path__`，再查 src 目录在不在 `sys.path`；**报错点与文件是否真的缺失无关，问题在“包内绝对导入靠谁兜底”**。

## 本地发布链：release.py 版本真源迁移（2026-09-10 · 十八轮）

- **本地发布链 `release.py` 版本真源迁移（2026-09-10 · 十八轮，v0.26.5）**：桌面平铺打包把版本号唯一真源收到 `src/paths.py`（`src/__init__.py` 反向导入、**无静态 `__version__` 字面量**）后，`release.py` 老正则扫 `__init__.py` 匹配 0 处 → 发布链失效。修复 = 读/写 `PATHS = src/paths.py` 的 `VERSION` + 同步 `packaging/version_file.txt`（exe 版本资源）——与 CI 的 `tools/ci_stamp_version.py` **同源同语义**。同轮修 `src/__init__.py` 导入顺序（`from paths import VERSION` 必须在 sys.path hack **之后**，否则 PyPI sdist 构建后端 import src 即崩）。见 [桌面版 · 发布链修复](../features/desktop-mode.md#发布链修复releasepy-版本真源迁移--src__init__py-导入顺序2026-09-10--十八轮v0265-发版)、[v0.26.5 发布记录](../releases/v0.26.5.md)
- **补丁版发布（v0.26.6，2026-09-11，commit `1d47b37`）**：同一条链跑通——`python release.py -y` → 版本 0.26.5 → 0.26.6（暂存 1 文件）→ 提交 → 构建 whl + tar.gz → PyPI ✅ → 推送 `origin main (a8dabf7..1d47b37)`。**补丁版不单独 tag 桌面版**（不涉桌面关键路径，攒到下个功能版本一起发）。见 [v0.26.6 发布记录](../releases/v0.26.6.md)
- **用户侧发版三步**：`git push` → Actions 手动 Run workflow 试装（约 10-15 分钟）→ `git tag v0.26.5 && git push origin v0.26.5` 自动出 Release。本机未装 `gh`，Release 由 Actions 创建，无需 gh

## git push SSH 路由：~/.ssh/config 的 443 重定向失效时 repo 级 core.sshCommand 兜底（2026-09-23，v0.30.0 发布轮）

**现象**：`release.py` 发布链一路全绿（build ✓ PyPI ✓）到 `git push` 突然失败：`ssh: connect to host ssh.github.com port 443: Network is unreachable`。

**根因**：`~/.ssh/config` 把 `github.com` 重定向到 `ssh.github.com:443`（历史上 22 端口被墙时代的绕行配置）。当晚网络实测**反转**——443 超时不可达、`github.com:22` 正常。

**解法（不动全局 config，只改本 repo）**：

```bash
git config core.sshCommand "ssh -o HostName=github.com -p 22 -o ConnectTimeout=20"
```

之后 main 与 tag 均推送成功，且该 repo 后续 `git push` / `release.py` 自动走 22。**还原**：哪天 22 又不通、443 恢复 → `git config --unset core.sshCommand` 即回全局 config 路由。

**排障口诀**：GitHub SSH 连不上先分清「走 22 还是 443」——`ssh -T git@github.com`（按全局 config）与 `ssh -T -p 22 git@github.com`（强制 22）各试一次，哪条通用哪条；repo 级 `core.sshCommand` 是零侵入的逐仓库覆盖（全局 `~/.ssh/config` 不动，其它仓库不受影响）。

**第三条路：绕开 SSH 协议、https 直连 443（2026-11-19 实战，终极兜底）**：后来遇到 SSH 通道**整体不通**（代理拦 SSH 流量 / DNS 解析失败——22、443 两条 SSH 路全灭）时，`core.sshCommand` 也救不了（它只换 SSH 端口，仍走 SSH 协议）。终极兜底 = **改走 https**：

```bash
git push https://vgp7758@github.com/vgp7758/Agt.git main
```

URL 带用户名 → 走凭据管理器（Windows credential manager 已存 token 时免密码直通）。2026-11-19 视觉代看补丁轮实测：SSH 被代理拦 → https 直连**一次推平积压 13 笔 commit**。教训升级：push 失败先探协议层（`ssh -T` 两路）再探域名层；**SSH 全灭时记得还有 https 这条完全独立的通道**——443 上的 TLS 流量通常不与 SSH 同路被拦。

**关联**：[本地发布链](#本地发布链releasepy-版本真源迁移2026-09-10--十八轮)（release.py 的 push 步骤）、[桌面版 · 云构建](../features/desktop-mode.md#云构建--releasegithub-actions-流水线)（另一条发布通道）。

## PyPI upload 域名 TLS 阻断：pypi.org 通、upload.pypi.org 断 + 后台自动重试（2026-09-26，v0.30.1 发布轮）

v0.30.1 发布时 `twine upload` 卡住，curl 实测定性：`pypi.org:200` 正常、`upload.pypi.org:000`（0.05s 握手即断）——**分域名的针对性 TLS 阻断**，非网络整体问题。处置三件：

- 构建侧：pip 源抖动 → `python -m build` 走 `--no-isolation` 绕过
- 上传侧：**后台自动重试服务**（pypi-upload-retry）——每 3 分钟探测 upload 域名、连续 2 次通即自动 `twine upload`、成功 / 4h 窗口耗尽都会唤醒 Agent 收尾（人工零介入）
- v0.30.2 发布时 upload 直连即通——阻断是**间歇性**的；「探测 → 自动传 → 唤醒留痕」的重试模式可复用

与 git push SSH 路由（上一节）同族：发布双通道（Git / PyPI）各自都可能被网络间歇卡住，兜底思路一致——自动化重试 + 留痕唤醒，不阻塞人。

## 相关页面

- [长期记忆](../features/longterm-memory.md) — memories/ 三类记忆、episodic 召回流水线、`/memory` 管理页
- [工作流运行观测](../features/wf-monitor.md) — /wf/monitor 实时节点轨迹（run registry）+ 节点全文纯文本路由
- [工作流调试页 · 节点输出白框](../features/workflow-debug.md) — 调试画布内联节点输出（与 /wf/monitor 互补：盯着改 vs 旁观跑的过程）
- [上下文引擎与缓存优化](../architecture/context-engine.md) — 投影转储、分档折叠、折叠实证、估算与校准口径闭环、/context live 分段统计
- [系统总览](../architecture/overview.md) — 模块地图、数据流
- [/api/status 端点](../features/api-status.md) — 跨进程状态查询
- [多 Agent 体系](../architecture/multi-agent.md) — 三层消费机制、唤醒链路验证
- [用户交互 · 插话机制与消息路由](../features/user-interaction.md) — 插话全生命周期、并行钩子 UI 状态
- [v0.18.7 发布记录](../releases/v0.18.7.md) — /stats tooltip 修复随该版发布