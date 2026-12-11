## 快速事实增补（2026-12-09 · 二 · v0.35.x 发布记录补齐：20 版独立页 + 索引）

- **v0.35.x 发布记录补齐（2026-12-09）**：此前 `releases/` 止于 v0.34.4，v0.35.0~0.35.23 共 20 个已发布版本只有 `home.md` 流水账和 [release-publish](features/release-publish.md) 十次实战散记、无独立发布页。本轮按 tag 提交 + 实战记录逐版补齐：每页统一「发布通道 / 版本内容 / 更新方式 / 版本演进 / 相关页面」五段，发布工程坑（② 半成功系列 / tag 缺口 / 0.35.10 李鬼占号 / 关键字误判门控 / `.agent` 整包忽略）如实记录；另建 [v0.35.x 索引](releases/v0.35.x-index.md)（版本清单 + 跳号说明：0.35.7/10/15/20）。wiki-viewer 目录排序同步改自然序（v0.35.2 在 v0.35.11 前）。全库 153 页 0 失效链接。

## 快速事实增补（2026-12-09 · wiki-viewer 阅读插件 + wiki 链接清账）

- **wiki-viewer 插件与 wiki 链接清账（2026-12-09，用户提案「业务记录不进开发文档 + 做一个能看 wiki 的插件」）**：①`.agent/wiki/` 内 30 处指向已迁出业务页（job-hunt / okx-a2a / scnet / pv-producer / android-termux）的失效链接 + 22 处历史路径深度错全部修掉，全库 131 页 0 失效相对链接；业务记录正本在 `docs/branch_files/`（gitignore 不入库）。②新增插件 `wiki-viewer`（随包种源 `src/assets/plugins/wiki-viewer/` → `.agent/plugins/wiki-viewer/`）：dock 📖 新页签打开 `/wiki`，左侧分组快捷目录（速览/架构/功能/指南/发布记录）+ 搜索 + 本页大纲，右侧 Markdown 渲染（标题锚点/表格/代码围栏/引用/列表），页内 `.md` 相对链接点击跳页+锚点、外链新页签、wiki 外相对路径落 `/api/asset`。后端两条只读路由（tree/page），路径 resolve 越界拒绝、仅 md、≤2MB；只读不碰 wiki 写入（仍归 wiki-tools）。③`src/server.py` 加 `@app.get("/wiki")` 静态页路由；`tests/test_wiki_viewer.py` 15 项全过。详见 [wiki-viewer](features/wiki-viewer.md)

## 快速事实增补（2026-10-03 · 二 · awesome-openrouter PR 被关复盘 + 反馈章节诚实化）

- **awesome-openrouter PR #132 被关（2026-10-03）**：维护者两理由——「no traction」（硬事实，awesome 列表=热度认证，无法速成）+「docs link invalid」（实锤：`docs/` 只有散文件无入口 README，PR 链接 404）。当日两修复：①新建 `docs/README.md` 索引页（六篇架构导航 + 规范 + 指引）根治死链；②README 反馈章节撤过时承诺「直达作者手机/飞书实时推送」（随包 webhook 已于 v0.31.2 撤销，详见 [feedback](features/feedback.md#随包-webhook-撤销v0312--readme-反馈章节诚实化2026-10-03)），GitHub Issues 置顶推荐。**策略：现在不重提**——PR 下礼貌回复留好印象，攒 traction（知乎 blog 系列 06 篇待发 + PyPI 版本节奏），star ≈50+ 再提新 PR；复盘与策略见 [promotion 推广页](guides/promotion.md)


## 快速事实增补（2026-10-04 · WebUI 界面国际化 i18n 第 1 步：中英双向字典引擎）

- **WebUI i18n 全链路落地（2026-10-04，用户提案「中英互为 key」，commit 9a982e7）**：字典单文件 `src/static/i18n/dict.json`（中文 key → 英文 value），引擎运行时建 zh2en/en2zh **双向索引**——en 模式中文→英文、zh 模式英文→中文（Agent 双语环境写代码，UI 文案写哪侧都能被归一），缺翻译 fallback 原文；语言链 `?lang=` > localStorage > 浏览器语言，切换即 reload。交付四件：index.html 引擎（TreeWalker 文本节点/属性扫描 + MutationObserver 动态区 150ms 节流 + `_t()` 渐进包裹）/ `GET /api/i18n` 端点 / 设置·其它页语言下拉 / 字典 349 条骨架 + PoC 26 条（Playwright `?lang=en` 实测全绿：Send 按钮 / placeholder / en2zh 互查 ✓）。待办：323 条待翻 + 97 条拼接串 `_t()` 包裹。详见 [i18n](features/i18n.md)

## 快速事实增补（2026-10-04 · 二 · i18n 第 2 步：全量翻译 8 页铺开 + 引擎共享单源 + bi 双语模式）

- **WebUI i18n 第 2 步收官（2026-10-04 · 二，用户「一次性翻译完」）**：①**引擎共享单源化**——index.html 内嵌块抽为 `src/static/i18n/engine.js`，8 页（index/agents/memory/rag/stats/wf_monitor/workflow_debug/workflow_editor）统一 `<script src="/i18n/engine.js">` 引入，server.py 增 `GET /i18n/engine.js` 引擎端点（与 /api/i18n 双通道 no-store）；②**文案抽取扩到 8 页**——去重 765 条 → 新增待翻 416，分批直译后字典 **759 条 · 已翻 436**（高频 UI 全覆盖，323 条骨架低频空值保留）；③**bi 双语模式**——中文主 + 英文副灰字（下拉「中文 + English（双语）」，`?lang=bi`）；④bi 实测全绿（9635 旁路：按钮/placeholder/下拉双语 + en2zh 反向命中），9000 实例刷新即见。遗留：97 条拼接串 `_t()` 包裹 + 6 条抽取噪音。详见 [i18n](features/i18n.md)

## 快速事实增补（2026-10-04 · 三 · i18n 修复轮三连：看板闪烁 / 按钮 / tooltips）

- **WebUI i18n 修复轮三连（2026-10-04 · 三，用户实锤，commit `6d95611`）**：①**看板闪烁根治**——团队看板 3s 自动重渲染撞 MutationObserver 150ms 节流，每次先闪一帧中文再变双语；防抖窗归零（0ms 立即翻译）后中文中间态消失；②**动态 tooltip 漏翻根治**——observer 加 attributes 监听（title/placeholder/aria-label/data-label），渲染函数事后 `el.title='中文'` 的动态设置即时翻；③**补批 55 条**——fabDock 图标标签 + 顶栏按钮 + 动态 tooltips，字典 **765 条 · 已翻 491**，site-packages 同步、刷新即见。留白：模型卡片 tooltip（`models.preset.json` 数据侧，preset 更新会失效）归下版渲染函数 `_t()` 化。详见 [i18n](features/i18n.md)

## 快速事实增补（2026-10 · v0.31.4 发布：WebUI i18n 双语体系打包上线）

- **v0.31.4 发布（2026-10，发布提交 `ba2f4e6` + tag `v0.31.4`）**：自 0.31.3 以来 6 个 feature 提交一次打包，主打 **WebUI i18n 双语体系**（双向字典引擎 zh/en/bi 三模式 · 8 页共享引擎零漂移 · 字典 765 条/翻 491 条 · bi 三处体验修复），同批：钩子开关进设置面板「其它」页签 + repo 级持久化（`.agent/hooks_state.json`）/ 团队看板远程实例添加弹窗化 + 列表顺序换位 / ⭐ 收藏按钮挪右上 / answer 引用 workspace 外绝对路径渲染（读侧对齐 t1195）。PyPI 已上线，桌面版 CI 巡检确认。详见 [v0.31.4 发布记录](releases/v0.31.4.md)、[i18n](features/i18n.md)

## 快速事实增补（2026-10-04 · 四 · autonomous 融合进 schedule：code/deadline/mode 三参数，纯自主模式退役）

- **autonomous → schedule 融合收官（2026-10-04，用户提案，commits `0716fc0` + `01edc18`，净 -318 行）**：早期「纯自主模式」（打断 answer 续跑当前轮）实际应用中渐渐被 schedule 替代，用户裁定整体融合——`add_schedule` 新增三参数：`code`（触发时跑 Python，`result`+stdout 尾部为消息，**空产物该次静默**=自主循环「有话才说」）、`deadline`（过期自动删除，取代 end_time）、`mode`（busy 时注入三分岔：`immediate` 步边界插话打断 / `idle` 排队等空闲（默认）/ `skip` 放弃）。自主循环退化为「一个带 code+immediate 的循环任务」。autonomous 全家退役：五工具 + `/autonomous` 命令组 + agent 状态机 + WebUI 开关（7 文件，pending_messages 保留与 immediate 共用）。七项语义单测 + 持久化往返 + L2 隔离实跑全绿；重启后生效，历史 meta.json 的 `autonomous_*` 键变无害冗余。详见 [background-scheduler · autonomous 融合](features/background-scheduler.md)

## 快速事实增补（2026-10-05 · schedule 推送主从语义：code/action 主通道 + message 附言，主通道全空=全静默）

- **schedule 推送语义：互斥三选一 → 三通道组合 → 主从收敛（2026-10-05，用户问询触发 + 两轮裁定，commits `458475c` + `6c3f770`）**：用户问「同时传 message / code / tool 是都执行并注入吗」问出旧实现两暗坑——互斥三选一（`code > action > message` 只执行第一个，其余忽略）+ code 静默连 message/action 一起吞（「心跳 + 有事才说话」做不到）。v1 初版改三通道独立拼接；用户随即裁定 v2 **主从语义**：code/action 是主通道、message 是附言——**主通道产物全空 → 全静默（message 不单独发）**，有产物 → 按 code → action → message 拼接注入；只传 message 正常发。七场景验证全过；site-packages 已同步，重启生效，**已存在任务无需重建**。同日 · 三：用户实锤 run_python/run_shell 空输出返回占位符**「(无输出)」**（非空串）击穿 tool 静默——tool 产物归一化补占位符识别（commit `9d6cadd`），三通道静默语义闭环（code 空 / tool 空串或占位符 / 主通道全空）。详见 [background-scheduler · 三通道主从语义](features/background-scheduler.md)

## 快速事实增补（2026-10 · 回溯快照开关 repo 级化：设置「其它」页签 + .agent/snapshots_state.json）

- **回溯快照开关 repo 级化（2026-10，用户提案「跟着 repo 设置」，commit `04c37d6`）**：enable_snapshots 主源从 settings.json 迁到 `<cwd>/.agent/snapshots_state.json`（`{"enabled": bool}`）——快照开销是 per-repo 属性，跟着工作区走；设置控件从「模型」页签挪到「其它」页签（即时保存，`GET/POST /api/snapshots/setting`）。刻意不进 repo 级 `.agent/settings.json`：那是文件级整体覆盖语义，单键写入会遮蔽全局 settings 其余全部键——照 `.agent/hooks_state.json` 范式用独立文件。读取三源优先级（snapshots_state > settings 旧键 > 默认 True），写侧 `save_enable_snapshots()` 唯一入口并顺手清理旧键，老配置零迁移。详见 [snapshot-rewind · 开关 repo 级化](features/snapshot-rewind.md)

## 快速事实增补（2026-10-05 · i18n 第四轮补批 71 条：设置页 / agents 长段 / 模型卡片 tooltips）

- **WebUI i18n 第四轮补批 71 条（2026-10-05，用户实锤切 en 后仍有大段中文，commit `3610714`）**：字典 **765 → 836 条 · 已翻 562**，覆盖六区域——设置页三区块（钩子开关组+回溯快照组 / 模型与回退+**模型卡片全部字段长 tooltips** / MCP 配置+热重载说明）、agents 管理页（🤖 子 Agent 管理标题+「段名/注入姿势」完整长段）、团队抽屉（👥 Agent 团队等）、零散按钮与错误前缀（▶ Agent执行 / 💭回答推理 / ✅⚠️✓ 系列完整串）。site-packages 已同步，刷新即见。留白 ~26 条 **JS 模板拼装串**（`✓ 已发送×`+变量、`」卡片`等）——全串匹配引擎够不着，归渲染处 `_t()` 渐进改造（与 `_needs_t.json` 97 条同批）。详见 [i18n](features/i18n.md)

## 快速事实增补（2026-10-05 · 二 · i18n 第五轮补批 7 条 + 浏览器缓存误报甄别：Ctrl+F5 即消）

- **WebUI i18n 第五轮补批 7 条 + 浏览器缓存误报甄别（2026-10-05 · 二，用户实锤，commit `5333f98`）**：用户再报「还有一些」中文列 ~20 条——逐条对照字典发现**绝大多数第 4 轮已入库且 key 与页面原文逐字一致**，真根因是浏览器缓存旧 index.html/dict.json，**Ctrl+F5 即消**（排障口诀：报「还有中文」先 grep 字典，key 命中即缓存假阳性）。真补 7 条（字典 **836 → 843 · 已翻 569**）：agents 钩子 chip 三条长说明（模型 chip 增删回退链 / 工具 chip 增删 / 位置 before_turn/after_tool/before_answer/turn_end）+ 模型卡片「设默认」「补reasoning占位」+ MCP「未连接」两形态。新增留白实例：「已连接 · 25工具」（数字运行时拼接）。详见 [i18n](features/i18n.md)

## 快速事实增补（2026-10-05 · 三 · i18n 第六轮：空壳 value 根因修复，274 条空壳填平 248）

- **WebUI i18n 第六轮·空壳 value 根因修复（2026-10-05 · 三，用户实锤，commit `2ff2be8`）**：用户三批点名「还有中文」（MCP 动态注入区组头 / Runtime 页签保存按钮等）——排障**推翻第五轮「浏览器缓存」甄别结论**：真根因是第 2 步首批全量翻译为半成品，**274 条 key 已录入、value 为空字符串**，引擎 `|| null` 静默跳过 = 从未翻译。本轮：①假入库 key 排查出 325 条手打走样，改「**raw 文案从源码正则抓取**（零手打）」姿势补正 5 条（两个组头 + 💾 保存模型配置/运行时/MCP 三按钮，emoji/标点变体）；②全量扫空值 274 条 → **填平 248 条**（✅❌⚠️ 状态串 ~70 + 设置页全部组名与 tooltips + 团队/看板/审批/问卷等面板 ~100），仍空 23 条模板碎片并入 `_t()` 改造。字典 843 条仅剩 23 空值，site-packages 已同步，Ctrl+F5 后 en 基本全覆盖。排障口诀升级：grep 字典须**核对 value 非空**。详见 [i18n · 第六轮](features/i18n.md)

## 快速事实增补（2026-10-05 · 四 · ask_user 问卷宽容归一：[object Object] + 百词选项双症状根治）

- **ask_user 问卷宽容归一（2026-10-05 · 四，20048 实例实锤）**：跨实例问卷两处渲染翻车——agent 把 options 传成**对象数组**（前端 `String(对象)` → 全部 `[object Object]`）+ **整句逐词拆成上百个单词选项**，旧版 ask_user 对 options 零校验直接透传。修复三件：①后端 `_normalize_survey` 宽容归一（对象项提 text/label/value 等 7 键转字符串；整段字符串按分隔符拆；>10 项且均长<6 判疑似逐词拆分；缺题面补占位）；②前端 `renderSurveyBubble` 对象选项直接 JSON.stringify（永不再 [object Object]，双保险）；③归一警告附在 ask_user 返回值尾部——agent 答完卷即看到，下次调用自愈。四态测试全绿；site-packages 已同步（20048 重启生效后端，前端刷新即见）。详见 [ask_user](features/ask-user.md)

## 快速事实增补（2026-10-05 · 五 · ask_user 归一提升模块级：重启恢复路径也过归一，存档自愈闭环）

- **ask_user 归一提升模块级 + 恢复路径补刀（2026-10-05 · 五，用户追问「重启再加载能渲染吗」暴露）**：归一原只挂 `ask_user` 入口，pending 问卷是**存档态**——旧坏问卷重启后 `check_pending_survey` re-emit 时绕过归一原样渲染。两处闭合：①`_normalize_survey` 从 `make_survey_tools` 嵌套提升**模块级**（src/survey_tools.py L30）；②恢复路径 re-emit 前过归一并**写回** extra_state（坏形态只修一次，此后读档即净）。重启后两题命运对照：对象选项题**存档自愈**；百词选项题存档里已是合法字符串数组，归一不猜意图合并、需 agent 重发——分界线：归一救「形态错」不救「语义错」。site-packages 已同步。详见 [ask_user · 修复三](features/ask-user.md)

## 快速事实增补（2026-10-06 · desktop-operator 桌面操作 Agent 全链路：image_feed 实时画面段 + services 依赖声明）

- **desktop-operator 桌面操作 Agent 全链路（2026-10-06，深夜四连发）**：①**image_feed 装配段**——assembly 新动作项，每步从画面服务取最新帧（2026-10-11 起并入末条 tool result 的 content 数组，与 system-reminder 同条）（vision 门控/失联降级不炸轮/瞬态不落档，`@@IMGFEED@@` 哨兵抽取进图片桶、不进文本统计）；服务端 `tools/image_feed_poc.py`（PIL.ImageGrab 全屏 → 1280 宽 JPEG q70 内存缓存，0.5s 节流零落盘）；②**desktop-operator 三件套实测全过**（看帧/工具/剪切板，glm-official-flash）；③**声明目录化配套**——agents 页 persona 正文改从 file: 项 md 直读（剥 frontmatter、读写对称）+ ACT_TYPES 增 image_feed + kill_agent 删声明整目录移除；④**services 依赖声明**（commit 2b621b4）——yml `services: [{名: 命令}]`，实例化幂等拉起（同名在跑跳过、失败 warning 不阻断），kill_agent 同步停服（治了 desktop-frame rc=1 崩溃后忘手工拉起的「睁眼瞎」）。详见 [image_feed](features/image-feed.md) + [services 章节](architecture/multi-agent.md)

- **编辑页两洞补齐（2026-10-06 · 二，commit 2c63133，用户实锤）**：用户发现 `/agents#edit=` 保存有两个洞——①声明**仍落平铺**（目录化只改了读侧/扫描侧，写侧 `_dump_agent_yml` 漏网）；②页面无 services 字段，`services:` 声明**一保存就丢**。修复：保存写入路径改目录形态 `<name>/<name>.yml + md`；file 项改**扫描原位替换**（首项 seg:system 式声明不再长出双 file）；编辑页新增 services textarea（每行 `名: 命令`，GET 行式回显 / PUT 解析回列表）；POST 判重认目录形态。冒烟五场景全绿，site-packages 已同步，/restart 生效。详见 [agents-admin](features/agents-admin.md)

## 快速事实增补（2026-10-08 · v0.33.0 发布：10-07 全天 41 笔提交打包上线）

- **v0.33.0 发布（2026-10-08，版本提交 `371b18b` + tag）**：版本 0.32.1 → 0.33.0，10-07 全天 41 笔提交一次打包。五大块：①**服务系统协议化**（`repl:` 前缀 MCP 式请求-响应 + 每步投影自动 /status + watch_tail 日志尾投影 + service_stdin expect + start 覆盖已退出同名）；②**Agent 体系增强**（coder-py/coder-cs 语言变体、子 Agent 步数三级取值 max_steps、agent_ask 纯问答、pv-producer 制片 Agent、agent_watch 单例接管）；③**交互修复·target 路由三部曲**（模型下拉/斜杠命令/文本插话全按本页签交互对象路由 + 插话死信兜底 + plan 面板刷新恢复）；④**上下文工程**（生成图自动可视伪造 read_file 对、before_turn 钩子只服务人类直输轮）；⑤**WebUI**（服务看板四按钮、定时任务 CRUD 弹窗、_main_ 三态保存、human_step/survey 只读化）。发布轮收编 pv-producer 自改 yml（`85ecf45`——它自己把模型切 proxy 避 glm-official 配额窗口，子 Agent 声明自治首例）；twine 一次 rc=0（对照 v0.30.1 TLS 阻断轮）。详见 [v0.33.0 发布记录](releases/v0.33.0.md)

## 快速事实增补（2026-10-09 · v0.34.1 发布：分支 v3 平铺 + 共享 toollog + 启动性能根治打包上线）

- **v0.34.1 发布（2026-10-09，版本提交 `720f64a`，whl + sdist 双文件就位）**：0.34.0 → 0.34.1 patch，10-09 分支二轮重构主线一次打包。五大块：①**分支 v3 目录平铺化**（`sessions/b/` 与主线平级 + `branch_of` 单段父引用 + `/merge` 合回根主线 + 失链自愈 + 越界 tier 状态修剪）；②**toollog 改 repo 共享单文件**（`sessions/toollog.jsonl` + `call_id=<session_id>-N` 层级前缀，40MB×N 分支拷贝清零，旧 per-session 文件 load 时自动并入）；③**启动性能根治**（`Session.load` 188s → 2.8s：收敛期 0 渲染 + sos 预检跳过注定无效的 LLM 浓缩）；④**修复**（reset 回退策略空壳补实现 / 历史展开卡死三连修 / `/resume <目录名>` 直查）；⑤**健壮性**（rewind 不再重写共享 toollog、llm_calls 基底合载保留）。多实例部署（如 20048）务必同步升级——toollog 落盘路径已迁移，旧代码按 per-session 路径找不到新文件。详见 [v0.34.1 发布记录](releases/v0.34.1.md)、[session 分支机制](features/session-branching.md)、[toollog](features/toollog.md)

## 快速事实增补（2026-10-09 · 二 · scheduler 切会话残留：restore_state 追加→全量替换）

- **定时任务切会话残留修复（2026-10-09，用户实锤，commit `f168e4c`）**：UI 下拉框切 session 后旧 session 的 schedule 还在跑、新 session 再建同名任务 → 双投 + 消息串台。根因：`Scheduler.restore_state` 是**追加语义**——`restore_runtime_state` 恢复链上 plan/spec/background_tasks/remote_servers 全是替换语义，唯独 scheduler 只添不清。修复：先 clear `_schedules`/`_by_name` 再恢复（**空列表 = 纯清空**，`if not items: return` 早退删除）；相位重算与幂等语义不变。四场景验证全绿，`/restart` 后生效。详见 [background-scheduler · 后记二](features/background-scheduler.md)

## 快速事实增补（2026-10-09 · 三 · before_turn 钩子与投影装配并行：投影不计时，90s 从投影后起算）

- **before_turn 钩子与投影装配并行（2026-10-09，用户提案，commit `5591648`）**：此前串行 = 投影装配完 → 再跑检索钩子 → 再请求，钩子耗时全叠加在用户首 token 等待里。`_run_hooks` 拆两段：`_start_hooks` 启动钩子批次立即返回句柄（实测 0.003s），投影装配并行进行；渲染到 user 注入点才 `_collect_hooks` 惰性收割，**90s（hook_timeout_before_turn）从投影完成后起算**——首请求等待从 `投影+钩子` 变 `max(投影, 钩子+90s 封顶)`。其它钩子位置（before_answer/turn_end/before_tool/after_tool）走同步组合语义不变；顺带修复 `extra_timeout` 传参被忽略。e2e 四场景全绿（6s 钩子 + 2s 投影：总 6.00s 而非串行 8s）。详见 [workflow-hooks · before_turn 钩子与投影装配并行](architecture/workflow-hooks.md)

## 快速事实增补（2026-10-10 · 系统提示气泡同轮相同提示合并计数：×N 徽标）

- **系统气泡相同提示合并计数（2026-10-10，用户提案，commit `3b378ac`）**：用户提案「同一轮下相同的提示信息合并为一条加计数」——tail ambient / 钩子注入每步重复的同一段提示此前每步落一个紫色系统气泡，同轮内刷屏。修法：`addRow('sys', text)` 入口判 `msgArea` 末行是 `.sys` 且 `_sig===text` → 计数 +1 更新 `×N` 徽标，否则新开一条（**只合并相邻**，中间隔开则各一条；不相邻即不合并）；**徽标挂 row 级**（bubble 的兄弟）——系统气泡 innerHTML 会被折叠/展开/markdown 重写反复刷，挂 row 级才不被冲掉（同「控件挂不被重写的祖先」范式）。playwright 真页面实测：连调 5 次只落 3 行 ✓。**纯前端，Ctrl+F5 即生效**。详见 [气泡交互 · 同轮相同系统提示合并计数](features/bubble-interaction.md#同轮相同系统提示合并计数n-徽标2026-10-10用户提案commit-3b378ac)

## 快速事实增补（2026-10-10 · v0.34.4 发布：steps 分档模式 + RAG 首启冻结修复打包上线）

- **v0.34.4 发布（2026-10-10，发布提交 `77c5536`，whl + sdist 双文件就位）**：0.34.3 → 0.34.4 patch。主打 **steps 分档模式**（settings `"tiering_mode": "steps"` 显式开启，**默认空 = 现行算法不受影响**）——轮间分档改按步数的确定性阶梯（五档 500/600/1200/2400/4800 可配，档位边界由步数守恒唯一决定、与 token 估算无关，1500 轮对拍增量≡重算）；三笔演进：本体 `ed6ab2d` → 顶窗三级级联 `08b4758`（fc→sos → 工具折叠档→fc → 档2/3/4→工具折叠档，每级下压一格）→ fc→sos 三段并行 `5d3f3df`（0.46s vs 串行 1.2s，失败前缀落账 + 每段实例级回退链）。同批 **RAG 首启冻结修复** `ac753c0`（USE_TORCH=1 阻断 transformers TF 连带 import + 预热单飞/延迟 15s，fresh 实例页面加载冻死根治、对照实测秒开）。镜像同步滞后 10~30 分钟，急用加 `-i https://pypi.org/simple`。详见 [v0.34.4 发布记录](releases/v0.34.4.md)、[context-engine · steps 分档模式](architecture/context-engine.md)、[rag](features/rag.md)

## 快速事实增补（2026-10-10 · 三 · schedule 编辑弹窗两问双修：tool/args 不丢实证 + add_schedule 参数描述补全）

- **schedule 编辑弹窗两问双修（2026-10-10 · 三，用户问诊，commit `e758270`）**：①「编辑弹窗保存后 tool 和 args 是不是就没了？」——实证**没丢**：`reschedule` 部分更新只碰表单字段（every_seconds / at / deadline / repeat / message），action(tool+args) / code / mode / daily 一概不动，持久化 `export_state` 全字段落盘；编辑弹窗对带工具调用的任务补一行只读提示「🔧 该任务携带工具调用：tool(args)——编辑不会丢失，保存后保留」（纯前端，刷新即见）。②「mode 字段是干嘛的？看起来没有 description」——mode = busy 时注入三分岔（`idle` 排队默认 / `immediate` 插话打断 / `skip` 放弃），语义原本只在 docstring（LLM 看得到）而参数级 schema 为空（🔧 工具表单弹窗 placeholder 读的正是后者）；`add_schedule` 十参补全 `param_descriptions` + `mode` 加 enum 三值（弹窗渲染为下拉框），`/restart` 后生效。详见 [background-scheduler](features/background-scheduler.md)

## 快速事实增补（2026-10-15 · 施工委托：进入施工状态自动派 worker 子 Agent，主 Agent 退出施工视图）

- **施工委托：进入施工状态自动派 worker 子 Agent（2026-10-15，用户提案，commit `3dc3f7b`）**：`create_plan` / spec 通过建 plan 后，引擎（`Agent._maybe_dispatch_construction()`，每步 + 每轮开头调用、幂等）自动把**【施工牌】**（plan design + 步骤进度 + **源 spec 结构化全文**）派给 `worker-<plan_id>` 具名子 Agent——施工细节活在 worker 自己的 session 里，**主 Agent 退出施工视图**（`session._construction_mode()` 让位：history 恢复装配、施工牌/施工流/内嵌 recent-file 全不触发），投影只剩「我建了计划 → 委托出去了」，状态不再换来换去。新增随包声明 `worker`（`src/agents/worker/`，目录形态，`model: glm-official-flash` / `max_steps: 150` / 无 history 装配；人设 = 按牌施工 + 四段式汇报）；引擎侧新增通用程序化派发入口 `agent._prompt_subagent = agent_prompt`；计划注入块加「施工：已委托 …」行。worker 完成 → 汇报回 inbox 唤醒一轮 → 主 Agent `update_plan` 记账。**记账仍在主 Agent**（worker 无 `update_plan`，防并发写 plan），失败不自动重派（手动续派同一施工线）。六组断言 + 声明解析 + L2 隔离实跑全绿，`/restart` 生效。详见 [施工委托](features/construction-delegation.md)、[context-engine · 委托让位](architecture/context-engine.md)、[多 Agent 体系](architecture/multi-agent.md)

## 快速事实增补（2026-10-16 · v0.35.1 发布：webide 缓存根治 + wiki 章节降级/队列消费，附 tag 补打）

- **v0.35.1 发布（2026-10-16，发布提交 `2b6f7e6`，part=patch，whl + sdist 双件就位）**：0.35.0 → 0.35.1，四处修复一次打包：①**webide serve-web 缓存半残致无限 panic 三层根治**——`_dir_ok` 判据补 `out/server-main.js`（半残目录不再被当完整版本）/ `_drop_dir` 先 rename 探测占用（绝不硬删在用版本）/ `_prefetch` 单例锁 + 全路径直起（孤儿 `code-tunnel` 根除）+ `--port 0`，另附救场脚本 `tools/_fix_serveweb_cache.py`（CDN 补回 213MB 组件、逐文件覆盖）；②**`_probe` 4xx/5xx 读 body 判特征**——serve-web「启动中」的 503 不再误报「被 Unity Hub 占用」；③**wiki 章节工具内标题自动降级**（`_demote_headings`：content 写 `##`，落盘自动归一到父级 +1）；④**写 wiki 即消费攒批队列 + 消费冷却窗**（`last_consumed.json`，距上次消费 < 600s 走「入队不派活」），根治主 Agent 轮内手动归档后仍被钩子重复派活。⚠️ **tag 不在发布链路里**——release.py 只推 main 分支，`v0.35.1` 系事后手工补打（`v0.35.0` 同款缺口，第二次出现）；桌面版 Release 由 tag 触发 GitHub Actions，**不补 tag 不会出包且无报错**（口诀：PyPI 上线 ≠ 桌面版会出包）。详见 [release_publish](features/release-publish.md)、[webide](features/webide.md)、[wiki 工具集](features/wiki-tools.md)、[wiki_auto_maintenance](features/wiki-auto-maintenance.md)

## 快速事实增补（2026-10-16 · 二 · v0.35.2 发布：抽屉统一/自动分列 + @name 直派 + 插件三件，② 半成功第三次）

- **v0.35.2 发布（2026-10-16 · 二，part=patch，whl + sdist 双件就位）**：0.35.1 → 0.35.2 一次调用走完 ①，卡在 ② 末段——**build ✓ / upload ✓**（<https://pypi.org/project/agt-agent/0.35.2/>）/ **git push ✗**（`ssh.github.com:443` 连接超时，③④ 未执行）；Agent 侧逐项补尾：本地 commit `86b005b`（bump）+ `35623ae`（`version_file.txt` 字段级同步 0.35.2 四处）、tag `v0.35.2` 手工打到含 version_file 的 commit、push 不通挂**静默重试（每 30 分钟，成功才吱声）**（同 [v0.35.0 首次实战](features/release-publish.md) 同型，**② 半成功第三次出现 → PyPI 已上线绝不重发**）。本版收录（自 v0.35.1）：①**WebUI 抽屉统一容器 `.agtdrawer` + `DrawerCtl` 调度器**——互斥/让位/fab 恢复收归单一实现，插件面板「三不管」修掉；②**fabDock 自动分列**（列上限 10 `FAB_COL_MAX`，溢出往左加列）；③**`@name <任务>` 直接派活子 Agent**（默认带 history、无活实例自动实例化、忙则插话注入）；④**插件三件**——`cmd`（register_command 用法）/ `screenshot`（三桥范式）/ `record`（三桥进阶：状态机 + user activation + 大文件），删 `example-hello`，修插件 reload 后路由丢失（`attached_app` 继承）；⑤写 wiki 即消费攒批队列 + 消费冷却窗。⚠️ **tag 仍不在发布链路里（第三次）**——release.py 只推 main 分支，正式发布收尾必核远端 tag（口诀：**PyPI 上线 ≠ 桌面版会出包**）。详见 [release_publish](features/release-publish.md)、[fab-dock](features/fab-dock.md)、[user-interaction](features/user-interaction.md)、[plugin-sdk](architecture/plugin-sdk.md)

## 快速事实增补（2026-10-18 · v0.35.5 发布：技能轮级生命周期 + 施工牌全文派发，② 半成功重现）

- **v0.35.5 发布（2026-10-18，part=patch，whl + sdist 双件就位）**：0.35.4 → 0.35.5，自 v0.35.4 以来 4 笔提交一次打包：①**技能装备提醒段【技能装备中】**——装备期间每轮 system-reminder 注入技能名 + 描述 + unequip 提示（零装备零注入）；②**轮结束自动卸载全部装备技能**（用户裁定——装备生命周期收窄为轮级：recap 后、inbox 消费前走 full `skill_unequip` 撤销；`skill_use` 未装备自动装备兜底重装、单技能失败容错不炸轮）；③**施工牌回归全文派发**——create_plan / spec 通过派 worker 时设计与步骤原文完整进 prompt，worker 装配退役 `plan_content`（进度轻量视图仍走 `plan_steps`）。⚠️ **② 半成功重现**：build ✓ / upload ✓（<https://pypi.org/project/agt-agent/0.35.5/>）/ **git push ✗**（`ssh.github.com:443` 又超时）——tag `v0.35.5` 手工补打（③.5 排在 push 之后，② 半成功路径 tag 依旧漏打，「tag 零手工」仅在主链路全绿时成立），push 由后台重试任务 `push-retry-v0355`（每 10 分钟 `--follow-tags`，静默失败成功才汇报）补推，上岸自动触发桌面版 CI。详见 [release_publish · 第五次实战](features/release-publish.md)、[skills · 装卸生命周期](features/skills.md)、[施工委托 · 后记四](features/construction-delegation.md)

## 快速事实增补（2026-10-26 · v0.35.8 发布：步数窗口 200/100 递进 + 收藏迁 session + 定时弹窗退役 + ask 消费端统一；发版途中修掉「.agent 整包忽略」种子 bug）

- **v0.35.8 发布（part=patch，whl + sdist 双件就位，<https://pypi.org/project/agt-agent/0.35.8/>）**：0.35.7 → 0.35.8，主要四块 —— ①**步数窗口改「首窗 200 + 每次折 100 + 触发线递进」**（治超长轮每步滑动断缓存，8000 实锤命中 86%，见 [context-engine](architecture/context-engine.md)）；②**服务收藏迁 session 存档 `services.json`**（保全 cwd 等完整启动参数）+ 看板「＋ 服务」直开表单；③**定时任务弹窗退役**（复用 add_schedule 工具表单，编辑全参数回填）；④**`agent_ask` / `remote_ask` 消费端统一**（临时 agent + 只读工具 + 写类拒绝 + 60s 降级）。另有 schedule `code` 只认 `result`、图片 base64 投影门控、inbox 陈旧 `service_exit` 过滤等，详见 [release_publish · 第六次实战](features/release-publish.md)
- **发版插曲（本版最重要的修复，不是功能）**：首次调用 ② 直接断在 `git add .agent/workflows`——`The following paths are ignored by one of your .gitignore files: .agent`。根因是首启 `.gitignore` 种子（2026-10-24 提案）**整包追加 `.agent/`**，而这个目录装着 workflows / agents / skills / plugins / wiki 等种源（本 repo 229 个已跟踪文件）。已改种子为精确运行时条目 + 本 repo 删该行，重跑一次上线。**口诀：`.agent/` 永不可整包忽略**，明细见 [workspace 播种 · seed_gitignore](features/workspace-seeding.md)
- **待推**：5 笔 commit + tag `v0.35.8`（GitHub SSH/HTTPS 全断，`push-retry-release` 每 600s 三级重试，推上后自动补打并推 tag → 桌面版 CI 自动出包）；PyPI 已上线即发布事实成立

## 快速事实增补（2026-10-26 · 二 · 施工委托 worker_id 指派：跨阶段施工线续接）

- **施工委托 `worker_id` 指派（2026-10-26，用户提案）**：worker 完成上一阶段计划后可给**同一实例**安排下一阶段施工——`create_plan(…, worker_id="worker-p_xxx")` / `create_spec(worker_id=…)`（draft 期指派）/ `commit_spec(worker_id=…)`（提交时指派/**改派**，覆盖 draft 值；`_build_plan_from_spec` 转 plan 自动传递）——从团队看板 / `list_team` 查实例名。派发钩子 `construction_dispatch.xml` gate 读 `plan.worker_id` 非空 → 派给该实例（`reuse=yes` 复用，带上一阶段 session 记忆续接施工线）；留空默认新开 `worker-<plan_id>`。gate 四场景单测全绿；运行时副本已同步 `~/.agt/workflows/`，**工具签名需 `/restart`**。**顺带补记 wiki 欠账**：派发宿主 2026-10-22 已从引擎 `Agent._maybe_dispatch_construction()`（`session.extra_state` 标记）迁 `construction_dispatch.xml` after_tool 钩子（`.agent/construction_dispatch.json` repo 级幂等标记，删/禁用该文件即关闭委托）——上文 2026-10-15 条目为引擎版历史描述。详见 [施工委托 · 后记五](features/construction-delegation.md)

## 快速事实增补（2026-11-19 · 项目组上线：看板建项目 + 每 5 分钟巡检 + coordinator 只协调不代做）

- **项目组体系落地（2026-11-19，施工牌 `p_2d4f784f` 五步全绿）**：项目 = 一组成员实例 + 一份 `plan.md` + 一个每 5 分钟巡检任务。三件套：`.agent/projects.json`（repo 级真源，工具组 `project_tools.py` 六件写盘）/ `.agent/projects/<id>/plan.md`（coordinator 维护的账本，末行 `last_dispatch` 驱动 15 分钟冷却）/ Scheduler 任务 `project-<id>-patrol`（全员空闲且久未派活 → 🔔 注入主 Agent → 转派 **coordinator**）。coordinator 是第四类「引擎/巡检依据状态派活」的子 Agent，**工具面刻意收窄 21 件、无 run_python/grep**——「只协调不代做」写在工具层。看板「项目组」区置顶（创建弹窗 → 项目卡 → 成员点阵 ⏳/💤/❔ → 计划/协调/删除），成员候选复用 `/api/dash` 的 remotes+team，**零新端点**（写走 `/api/tool/exec`）。**顺手修真 bug**：`create_project(member_ids=[...])` 传数组被 `str()` 成 `"['coder']"` 脏串 → 前端创建 100% 失败，已改宽容归一（list/tuple 逐项取）。删除是归档不是销毁（计划目录 rename 进 `.agent/projects/.trash/<id>-<ts>/`，`.gitignore` 补该行）。详见 [项目组](features/projects.md)、[coordinator](architecture/multi-agent.md#coordinator-协调-agent只协调不代做的第四类子-agent2026-11-19施工牌-p_2d4f784f)

## 快速事实增补（2026-11-19 · 二 · 项目组 OKR 化：okr.md + 协调者与用户商议维护）

- **项目组 OKR 化（2026-11-19 · 二，用户提案「在 dashboard 建，一个项目有一个类似 OKR 的东西，由协调者与用户商议和维护」）**：项目文档 `plan.md` → `okr.md`——**Objective** 一句话不轻改（O 级改动须用户点头）+ **Key Results** 2~5 条可验收复选项（能判「成/没成」）；产出方式改为 coordinator 与用户**商议**：用户提模糊愿望 → 提炼 KR → 复述确认落盘，KR 随演进增删。巡检/推进 SOP 全程对照 KR：找未勾项（同时只推进 1~2 条）→ 带验收标准派活 → 达标勾 `[x]` → 全勾完报「Objective 达成」。数据字段 `plan_file`/`plan_mtime` → `okr_file`/`okr_mtime`（project_tools + server.py 4 处改名）；看板项目卡「📄 计划」→「📄 OKR」。**生效两段式**：工具组已热重载（`create_project` 即产 OKR 项目，隔离冒烟全绿）；server.py / index.html 侧随下次 `/restart`（当前无存量项目，无感切换）。详见 [项目组 · OKR 化](features/projects.md)

## 快速事实增补（2026-11-06 · 回执双消费根治：_emit 崩溃引发兜底双投——投递语义与渲染解耦）

- **回执双消费根治（2026-11-06，用户实锤，commit `30a3e68`）**：用户报告「后台服务退出回执/sub-agent 回执轮期间已消费、轮结束又触发 inbox 再消费一次」，猜想两队列该合并——**裁定两队列架构无恙**（插话队列管轮内注入 / inbox 管轮末开新轮，语义不同各司其职），真凶是投递侧双投：`deliver_notice` 忙分支 `push_message` 里 inbox 已入列后 `_emit`（WS 广播）偶发异常 → 兜底无条件 `queue_user_message` → 同一条回执插话 + inbox 各一份、各消费一次。修复三层：①源头 `_emit` 永不抛（渲染失败不回滚投递语义）；②`queue_user_message` 对称防护；③兜底改**查重式**（同文已存在=已投递跳过，「消息不丢」保留）。顺手对齐 `agent_notify` 忙判定补 `_react_running`（registry 状态未刷新/子 Agent 裸跑时误判空闲起第二条 react 循环）。独立实例单测 A~E 全过，`/restart` 生效。详见 [multi-agent · 回执双消费根治](architecture/multi-agent.md)

## 快速事实增补（2026-11-06 · 二 · 分支按钮轮号锚校准：answer 前 60 字内容锚定 + events 坏行口径漂移）

- **分支按钮轮号错位修复（2026-11-06 · 二，20048 实锤，commit `839d5bf`）**：20048 `20261005_180040` 第 518 轮点 🌿 分支，新分支只继承到第 515 轮（中间 3 轮消失）——根因三层：①主线 events.jsonl L4194 **坏行**（turn_end 的 `}` 没换行直拼下一个 turn_start，写盘竞态，`_read_events` 跳过 → 列表轮序少 1）；②分支按钮轮号（前端 history 口径）与 `/branch` 轮号（events 里第 N 个 turn_end）**两套计数**相差 3；③结果 `inherit_lines=11514`，3 轮落界外。修复两层：**数据侧**坏行拆开（11562→11563 行，520 轮全可读，20048 存档已修）+ **代码侧锚校准**——分支按钮随请求带该轮 answer 前 60 字，后端 `/api/branch` 以内容锚定（前 40 字前缀 events 全局**唯一命中**才校准；多命中/无命中/空锚保持原 turn 不强校，宁可不修不修错），单测 4 场景全过。**遗留**：events.jsonl 写盘竞态未根治（append 锁与换行原子性待查）——其它 session 再报「轮数不对/分支错位」先扫 `}{"event":` 拼接坏行；停在 515 轮的旧分支建议删除重建。详见 [session-branching · 锚校准](features/session-branching.md)

## 快速事实增补（2026-11-24 · 外部生态技能目录 ~/.agents/skills 免激活直接生效 + /skills 命令）

- **外部生态技能层落地（2026-11-24，用户裁定「免激活直接生效好了」，commit `d37bf56` 已推送）**：`~/.agents/skills/`（跨 agent 工具开放约定目录，本机实装 12 包）进技能寻址第三级——**repo 本地 > 已激活全局 > 外部**，按目录名 `read_skill` 即读，全技能工具与子 Agent `skills:` 声明同链路。**前提校正**：技能清单并非只靠钩子惰性感知——随包 `main.yml` 的【可用技能】段带 `{func:load_skills()}` 常驻 SYSTEM，`skill_suggest` 只是额外建议层；故 SYSTEM 上省着用——外部层**只追加一行名字索引**（286 字符；封顶 30 个名字，description 不进——12 包 description 合计 5,739 字符 vs 现有 6 技能 405 字符），钩子**不扫**这一层（按实现注释：jev 一级判别 512 token 上限、二级复核吃全文）。新增 `/skills` 命令（三层分组 + 全局未激活项；此前只在注释里被提及、命令并不存在）。测试：`test/conftest.py` autouse 隔离 `_EXT_SKILLS_ROOT`（外部目录跟 `Path.home()` 走、不受 AGT_HOME 隔离）+ 外部层 7 例，技能域 97 passed；隔离实例实跑 SYSTEM 账本实证。**代价**：缓存断一次（SYSTEM + 工具说明变化）；外部目录自此是可信区（脚本可被 `skill_run_code` 执行）。未验：模型复述清单（隔离环境 429）。详见 [技能体系 · 外部生态技能层](features/skills.md)

## 快速事实增补（2026-11-27 · v0.35.17 发布：内存治理三件 + doctor 门控 + 插件路由 reload 接管；发版途中修掉「关键字误判失败」门控 bug）

- **v0.35.17 发布（part=patch，whl + sdist 双件就位，<https://pypi.org/project/agt-agent/0.35.17/>，tag `v0.35.17` 已推 → 桌面版 CI 触发）**：0.35.16 → 0.35.17，26 笔提交一次打包——①**内存治理**：ToolLog 进程级共享（同进程 N 份全量副本→1 份）+ 向量栈懒加载 + **vector_hub 本地向量栈共享服务**（设置页配端口/懒拉起/空闲自关/失败回退本地，详见 [vector-hub](features/vector-hub.md)）；②**doctor 派发门控**：限流/网络/配额打穿回退链时跳过自动派发（子 Agent 与主 Agent 两条路径），不再连锁白耗（[doctor](features/doctor.md)）；③**插件**：HTTP 路由 /reload 后接管新代码 + emit 页面级事件约定 + 已装插件 repo⇄全局层间转移（[plugin-sdk](architecture/plugin-sdk.md) · [marketplace](features/marketplace.md)）；④另有 skills 外部目录免激活、react 重复调用熔断 loop_breaker、WebUI 历史初始渲染硬上限 60 轮、DSML 泄露两级修复、adopt 超窗锚定外推、code 节点超时 45s、yml fallback 改「选场景」。**发版途中揪出一个老毛病的真凶**：release_publish 成败判定旧逻辑扫输出关键字（「失败/❌」），而发布报告会全文打印 commit message——本次说明里「失败回退本地」正中关键字，**全绿发布被误判失败**跳过后续步骤（历史上个别「半成功」或系此误判）；已改**只认退出码**（commit `ecd1b17`）+ 3 个回归测试（`test/test_release_publish_gate.py`）。详见 [release-publish · 第十次实战](features/release-publish.md)

## 快速事实增补（2026-11-26 · 白名单长等工具执行期间心跳续期：sleep(1800) 不再 20 分钟拉 doctor）

- **白名单长等工具心跳续期（2026-11-26，用户实锤「sleep(1800) 到 20 分钟还是触发 doctor，sleep 期间是不是也要加心跳」，commit `e01bed2`）**：根因是两道防线口径不一致——`sleep` / `wait_subagents` / `remote_ask` / `run_python` 等白名单工具被工具硬超时豁免（直调不包超时），但直调期间**心跳一次不刷**，巡检按 `stuck_secs`（默认 1200s）判静默必中。修复：`_exec_tool_guarded` 白名单分支由裸直调改为 `with _HeartbeatKeeper(self, name)`——进入即刷 + daemon 线程每 30s 续期、累计超 `_HB_KEEPALIVE_MAX`=3600s（sleep 合法上限）停止续期交回巡检、工具返回即停；一处改动覆盖白名单全部 10 个工具。代价：白名单工具真卡死的捕获时刻从 20min 推迟到约 80min（3600 + 1200）；并行路不受影响（整组仍受 20min 兜底，原行为未动）。`sleep` docstring 同步补「等待期间引擎维持心跳」。验证：`test/test_heartbeat_keepalive.py` 四项（续期与退出即停 / 上限后停 / 巡检端到端语义 / 白名单分支接线 + 非白名单行为不变）+ 隔离实例 3 轮实跑；未做真实 20 分钟阈值的端到端验证。引擎代码需 `/restart`。与 hold 闸门维持心跳同一思想——**设计内的等待不算卡死**。详见 [agent-watchdog · 后记二](features/agent-watchdog.md#后记二白名单长等工具执行期间心跳续期sleep1800-不再-20-分钟拉-doctor2026-11-26用户实锤commit-e01bed2)、[misc_tools · sleep](features/misc-tools.md)

## 快速事实增补（2026-11-26 · WebUI 计划面板标题栏固定：仅步骤列表滚动）

- **计划面板标题栏固定（2026-11-26，用户请求「一滚动列表标题栏就滚上去了」，commit `36ad593`）**：顶部 📋 计划清单面板（`#planPanel`）此前整体滚动——`max-height:200px; overflow-y:auto` 挂在面板上，标题与步骤一起滚走。修法纯 CSS：`summary` 改 `position:sticky; top:0; z-index:1` + 不透明背景钉在滚动区顶部，容器上下 padding 挪到 summary / `#planList` 自身（避免粘性偏移受容器 padding 影响）；**JS 零改动**。**弯路**：先试的「`<details>` 内部 flex 列 + `#planList` 单独滚动」不成立——details 把 summary 以外的子节点包进匿名 slot，`#planList` 不是 flex item、压不进 `max-height`（实测溢出 630px），已废弃。验证：9000 页面灌 30 步假计划（封顶 200px / 标题固定 / 列表滚动 / 折叠展开 / 少步骤无滚动条 / 无计划隐藏 / 无 JS 报错）全过；未验手机窄屏。生效：**Ctrl+F5 刷新即可，无需 /restart**。详见 [user-interaction · plan 面板标题栏固定](features/user-interaction.md#plan-面板标题栏固定summary-粘性定位仅步骤列表滚动2026-11-26用户请求commit-36ad593)

