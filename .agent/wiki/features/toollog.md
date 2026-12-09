# toollog · 工具调用详情库（ToolLog）· repo 共享单文件 + call_id=「&lt;session_id&gt;-N」

> `src/toollog.py`。工具调用在 events/steps 里只存 `call_id`，完整的 `name / arguments / result` 存这里；组装上下文时按 call_id 召回 + 按步距衰减摘要。**2026-10-09 起落盘形态从「每 session 一份」改为「一个 repo 一份共享 JSONL」**（`sessions/toollog.jsonl`），`call_id = "<session_id>-N"` 自带归属——分支 / 子 Agent 的工具详情从 id 直读归属，跨 session 物理不撞。**2026-12 起主读路径迁进旁车库 `render_chars.db` 的 `toollog` 表**（jsonl 双写保留作备份，冷读提速 ≈82x，见下文「入表」章）。

## 职责与数据形态

- `ToolLog._data: dict[call_id, {name, arguments, result, step, turn}]`——内存全量 + JSONL append 落盘
- **距离衰减**：`detail_limit(d) = max(DETAIL_FLOOR, DETAIL_BASE - d*DETAIL_STEP)`（当前步 1500 字、每远一步 -15、最低 20；`set_detail_params` 运行时可改）——入参/结果各自按 limit 摘，投喂投影时老调用的详情自动瘦身
- 落盘 append-only：record 一行、O(1)，不随 session 全量重写（0.7.x 时代嵌入字段的教训）

## 落盘状态机

| 状态 | 行为 |
|---|---|
| `_path=None`（session 未绑定 / name 未就绪） | record 只进内存 buffer |
| `set_path` 时文件**不存在** | flush 内存全量建立文件 |
| `set_path` 时文件**已存在** | 假定已 load，**不重写** |
| 已绑定 | record → 内存 + `_append_line` 一行 + （db 模式）`INSERT OR REPLACE` 进表（见下文「入表」章） |
| 写 jsonl 失败 | **3 次重试（10ms 退避）+ 末次 warning**，内存里仍在，主循环不阻塞（2026-12 由 `except: pass` 升级——静默丢整行曾让迁移并发压测丢数据） |

`load_from_jsonl` 流式读全部 entry 并**恢复 counter**（`_own_counter_from` 只数本前缀的序号）；db 模式下改走 `render_chars.db` 的 `toollog` 表（未迁移则回退 jsonl，见下节）。

## repo 共享单文件（2026-10-09 二轮定稿，commits 1c320c8 + f0d1e92）

```
~/.agt/repos/<repo-key>/sessions/toollog.jsonl   ← 主线 + 各分支 + 子 Agent 全部 append 进来
```

| 件 | 说明 |
|---|---|
| `_shared_toollog_path(sdir)`（src/session.py） | `_sessions_root_of(sdir) / "toollog.jsonl"`；`_bind_persistence_paths` / `Session.load` / 旧扁平迁移三处统一走它 |
| `_sessions_root_of(sdir)` | 沿父链向上找名为 `sessions` 的目录（≤12 层，兼容多层嵌套 agents），兜底旧行为——主线 / 平铺分支 / 旧 branches 嵌套 / 子 Agent 四形态统一 |
| `_call_prefix_of(sdir)` | call_id 前缀 = **相对 sessions 根的路径去掉容器段**（`agents`/`branches`）后以 `-` 连接：主线/平铺分支 `a`/`b`；子 Agent `a-coder`、`a-wiki-updater_2`；旧嵌套 `a-b`。五轮定稿——初版直接用 agent_id，**不同主线的同名子 Agent 撞同一 `coder-1`**（共享文件下后者覆盖前者、counter 互顶），遂改路径拼接 |
| `next_id()` | `<prefix>-N`；无前缀退 `cN` 兼容 |
| `set_path` / `_append_line` | 文件不存在才 flush 建立，存在即假定已 load；一行一次 append |
| `list_tool_logs` | 只列**本前缀**的 id |

## 进程内共享：多 session 一份 _data（2026-11-24，内存治理施工牌 p_fd248b88）

repo 级共享单文件解决的是**落盘**（一个 repo 一份 JSONL，见上节）；这一步把**内存态**也共享化——同进程内所有 session（主线 / 分支 / 子 Agent）不再各持一份 `_data` 副本。

**动机（内存治理）**：大 repo 的 toollog `_data`（数万条工具详情）此前每个 session 实例各加载一份内存副本，同进程多 session（尤其子 Agent 群）线性放大内存占用。**实测收益**：6 实例 × 22.9MB jsonl（2 万条），进程 Private **262MB → 55MB（省 207MB）**——旧版每实例线性 +42MB，共享后恒定一份。

| 件 | 说明 |
|---|---|
| `_ToolLogStore`（src/toollog.py） | 按 `sessions_root` 键控的**进程级单例仓库**：`_data` / `_path` / 落盘全部收归 store；`record` / `append` 持 store 锁 |
| `ToolLog.shared(sessions_root, prefix)` | **进程级单例入口**——同进程同 repo 的所有 session 拿到同一 store 上的 ToolLog 视图 |
| counter 分区 | counter 按会话前缀分区（`store.counters`）——共享实例下各 session 的 `a-N` / `b-N` / `a-coder-N` 序号互不干扰、互不顶号 |
| 公开接口 | 签名全部不变；旧 `cN` / 分支锚点 id（`m1000-c1`）兼容可查 |
| session.py 三条路径 | ① 主线：buffer → `set_path` 绑定共享 store；② 分支：`bind` 替代旧「换实例搬 `_data`」；③ 子 Agent：`ToolLog.shared` 预设目录直绑 |

**验证（8/8，`test/test_toollog_shared.py`）**：共享一份数据 / counter 按前缀分区 / 8 线程并发 record 400 条不交错 / search 与 list_tool_logs 过滤不变 / 旧 `cN` 与 `m1000-c1` 锚点 id 兼容 / 同 store 只整表 load 一次 / Session 三条加载路径。另 L2 隔离实例（临时 AGT_HOME）真实 Agent 管线 **14/14**：recall_turn / get_tool_detail / call_again / list_tool_logs / 落盘重载续号 / 跨会话共享与前缀隔离。

**边界**：本方案是**进程内**共享——多 agt 进程间仍各有一份 toollog 内存（跨进程共享需改 IPC，暂无必要）；向量栈的跨进程共享已由 [vector_hub](vector-hub.md) 覆盖。

**与上节的关系**：落盘形态不变（仍是 repo 一份 `sessions/toollog.jsonl` append-only）；变的是进程内不再重复持有同一份数据的多个副本。

**状态**：✅ 已随 v0.35.17 打包上线（2026-11-27；同批内存治理：向量栈懒加载 + [vector_hub](vector-hub.md) 机器级共享）。

## toollog 入表 render_chars.db：jsonl 迁入 SQLite + 双写 + pos 水位尾补扫，冷读 82x（2026-12，commit 9954695）

**动机**：repo 共享单文件（上文）解决了落盘重复，但**冷启动解析**成了新瓶颈——生产 `sessions/toollog.jsonl` 98MB / 28946 条，`load_from_jsonl` 冷读 **47.05s**（热读 0.94s）。做法与 [reasoning 入表](../architecture/context-engine.md) 同款：**迁进 SQLite 旁车、load 改读表**，jsonl 保留双写。

**库与表**：`_tl_db` 复用 `sessions/render_chars.db`（**WAL 同库**，与 `step_rsn` / `turn_rsn` / 渲染字符缓存共存），新建：

| 表 | 内容 |
|---|---|
| `toollog` | 一行一次调用，`call_id` 主键 → `name / arguments / result / step / turn`（`_entry_to_row` / `_row_to_entry` 双向映射） |
| `tl_meta` | 迁移水位与状态：`done` 标记 + `pos`（已并入 jsonl 的字节偏移） |

`_tl_db` **刻意不 import session**（复用 sessions 根的路径算法自持），避免与 session → toollog 的依赖成环。

**写侧（双写）**：`record` / `set_path` 同时 `INSERT OR REPLACE` 进表（`ToolLog.db_mode` / `_db_put` / `_tl_store_conn`）**并保留 jsonl append**——jsonl 仍是唯一人可读备份与非 SQLite 副本，二者幂等、互不覆盖。

**读侧（`load_from_jsonl` db 分支）**：`tl_meta.done` 已置位 → `_store_fill_from_db` 直接读表；未迁移 → **回退读 jsonl** 并顺手触发迁移（零人工、无感）。表不存在静默降级回 jsonl。

**pos 水位尾补扫（设计外补强，闭合切换窗口）**：迁移完成时旧代码进程（如运行中的 9000）仍只写 jsonl，单靠「迁移那一刻尾补扫」会漏掉之后的新行。故 db 模式下每次 load 按 `tl_meta.pos` **补扫 jsonl 增量行**再读表（`_tl_sync_tail`，幂等、每次只扫增量）。生产计时里已现场生效（db 表 28948 行 → load 得 28957 条，差值是迁移后新写行被捞回，**不是数据不一致**）。

**后台迁移（`start_background_migration`）**：

- `_tl_backup` 先落 `toollog.jsonl.bak` → `_tl_scan_into` 分批 2000 行入表、**坏行跳过不中断** → 置 `done` + `pos`
- load 末尾起 daemon 线程，不阻塞首轮对话；`jsonl 文件 > 5MB` 才触发（小档直接读 jsonl 更划算），每 repo 一次、结果落 `tl_meta` 不重跑
- CLI 手动通道 `tools/migrate_toollog_db.py`（幂等、`--dry-run`，与 `tools/backfill_reasoning_db.py` 同风格）

**施工中抓到的两个真坑（均已修，改动限 toollog.py 内部、接口未动）**：

1. **备份必须 `shutil.copyfile`，禁用 `copy2`**——Windows 上 copy2 的 `copystat` 会**锁源文件**，令并发 append 抛 `PermissionError`；实测 200 次写丢 30+ 行（症状：迁移期间 jsonl 少几行）
2. **`_append_line` 旧实现 `except: pass` 会静默丢整行**（同一 PermissionError 触发）——改为 **3 次重试（10ms 退避）+ 末次记 warning**。这是既有隐患，迁移的并发压测把它放大才暴露；修复后并发压测 0 丢行

**验证（2026-12 施工轮，commit 9954695）**：

- `test/test_toollog_db.py` 七场景 **42 断言**（含并发场景，连跑 6 轮稳定），隔离 tempfile 不碰生产；CLI 场景另 8 项
- 回归：`test_reasoning_db` 25 / `test_history_reasoning_condense` 16 / `test_reasoning_condense` 13 全绿（合计 96 断言）
- 生产真实计时（28946 条）：jsonl 冷 47.05s / 热 0.94s → **db 0.57–0.79s（冷态 ≈82x 提速）**
- 生产迁移实跑：`28947 行入表 / 坏行 1 跳过 / 5.02s`，备份 `toollog.jsonl.bak`（98MB）；抽样 300 条与 jsonl **逐字段零差异**

**注意事项 / 遗留**：

- `render_chars.db` 因多表共库增长（62MB 起），与 `step_rsn`/`turn_rsn` 同命：**删它 = 连带丢 reasoning 与工具详情**（events 仍在，投影退出「（详情已失效）」降级）
- `.bak` 无自动清理策略（该 repo 98MB 留 E 盘），确认稳定后可人工删——它是 db 之外唯一副本，建议观察数日再清
- 引擎层改动，`/restart` 生效；重启前旧进程写 jsonl、新进程双写 db+jsonl，`INSERT OR REPLACE` 幂等 + 启动瞬间尾补扫兜住，**不会丢数据**
- 其它 repo 的 sessions 根在 jsonl **首次超 5MB 的 load** 时自动后台迁移一次（设计预期，零人工）
- 与上一节的边界：**内存态进程内共享不变**，本次只改**落盘主读路径**（jsonl → db），`call_id` 形态与 counter 分区照旧

## toollog 惰性查表：近期预载 + LRU 热条目，get/view miss 主键查 db（2026-12-09，commit cb88d49，施工牌 p_47ca9aa8）

入表（`9954695`）解决冷读 82x，但 `load_from_jsonl` 全量读表后 **29512 条/74.3M 字符整库驻留内存**（进程内共享一份，仍是 aa load 后 rss 的大头）。本步把 load 改成「**只预载近期轮引用的 call_id**」，深处条目按需查表。reasoning 侧同款改造见 [context-engine · 惰性后记](../architecture/context-engine.md)。

**实现（src/toollog.py，commit cb88d49）**：

| 件 | 说明 |
|---|---|
| `_store_fill_from_db(preload_ids)` | 只装载 preload_ids 命中的行；**counter 恢复走全表单列扫描**（序号连续性不受惰性影响） |
| `_recent_call_ids`（src/session.py） | load 集成点：扫 events/steps 收集**近期轮**引用的 call_id 传入预载 |
| `get / view` miss → `_lazy_fetch` | 主键查 db → 装入 **LRU（容量 1000，OrderedDict）**；hit/miss 都对调用方透明 |
| `result_len_map` | **批量长度查询**——投影衰减摘要要几万条 result 长度，逐条 `get` 会触发 3 万次点查 + LRU 抖动，改单 SQL 批量 |
| `to_list / search / __len__` | 合并 `_data` + LRU 两源计数/输出 |
| `_flush_all` | 惰性兜底（LRU 装入的条目同样可落盘路径） |
| `record` 双写 | **不变**（db + jsonl 照旧双写） |

**实测（隔离 load aa，HEAD 对照）**：toollog 驻留 **29512 条/74.34M 字符 → 43 条/0.10M（-99.9%）**；整个惰性改造（含 reasoning）load 后 rss **454 → 206MB**。

**可见范围降级（预期语义，非 bug）**：

- 惰性口径下 `search()` / `to_list()` / `list_tool_logs` = **预载集 + LRU 热条目**——历史深处条目搜不到属预期（`search` 现无外部调用方，`list_tool_logs` 工具受影响最小）
- webui `to_history` 的 reasoning 显示 tail 不展开（防前端轮询拉全文回内存）

**验证**：新增 `test/test_lazy_memory.py` 35 项；`test_toollog_db` 42 / `test_toollog_shared` 回归全绿。引擎层改动，`/restart` 生效；已在 v0.35.23 tag 之后推送、尚未随版发布。

## call_id 三代形态

| 代 | 形态 | 说明 |
|---|---|---|
| 一 | `c1` `c3309` | 2026-10-09 前的 per-session 计数——**主线与子 Agent 会撞号**（历史缺陷，迁移时暴露损失） |
| 二 | `m1000-c1` | 分支锚点前缀（共享单文件落地前一天的中间方案，已废弃） |
| 三（现行） | `a-1024` `b-35` `a-coder-3` | `<前缀>-N`：前缀 = 相对 sessions 根的路径（字母 id / 含主线段）；归属从 id 直读、跨 session 物理不撞 |

旧 id 一律兼容可查：events 里的历史引用照旧 `get()` 得到，`_own_counter_from` 兼容两种旧形态。

## 消费端

| 消费端 | 用途 |
|---|---|
| `Session._steps_to_messages` | 投影按 call_id 召回工具结果 + 距离衰减摘要 |
| `get_tool_detail` / `agent_query_tool_detail` | Agent 自查某次调用的完整入参/结果 |
| `call_again` | 按 id 取原次 `{name, arguments}` 同参重跑（见下节） |
| [recall_turn](recall-tools.md) | 历史轮召回 |
| 折叠摘要 / 超深档投影 | [上下文引擎](../architecture/context-engine.md) |
| `search()` | 关键字初筛（无 LLM 的 Agentic RAG 第一阶段） |

## call_again · 同参重跑历史工具调用（2026-10-11，用户提案，commit 8a9cc8f，随 v0.34.5 发布）

**用户提案（2026-10-11）**：「加一个工具 call_again，agent 想以同一组参数重复某一次工具调用，直接 call_again(call_id) 就可以了，不过 llm 知道每一次工具调用的 call_id 吗？」

## LLM 如何拿到 call_id（提案疑问的答案：三渠道天然就位）

| 渠道 | 说明 |
|---|---|
| tool_use 回传 id | OpenAI 协议原生：模型发起 tool_call 时引擎分配 id 并在 assistant 消息回传——模型上下文里**每次调用都带着自己的 id**（它「刚做过」的调用 id 可见） |
| 衰减摘要末尾标注 | 历史工具结果按步距衰减后被截断的，末尾标注 id（如 `a-1024`）——SYSTEM 里 get_tool_detail 说明就写着「需要完整内容时按 id 拉取」 |
| `list_tool_logs` 兜底 | 不确定 id 时列清单（id · 工具名 · 结果字数 · 步号） |

## 机制（src/toollog.py `call_again`）

```
call_again(call_id)   # 如 call_again("a-1024")
```

- 查共享 toollog 取原次 `{name, arguments}` → `agent._exec_tool(name, args)` **标准管线重跑**（审批 / 结果截断照常）→ 返回 `[重跑 a-1024 → <工具名>（参数与原次一致）]` + 结果
- **本次结果作为 call_again 自己的返回与记录**（`get_tool_detail` 可查）——重跑不额外落一条被重跑工具的记录
- **适用场景**（写进工具描述，模型自行判断）：再跑一次检索/查询拿最新结果、重试时好时坏的外部调用、以相同输入验证修复效果

**四类兜底**（全部返回文案、不炸轮）：无此 id（提示先 `list_tool_logs` 查清单）/ 记录缺损（无工具名）/ **套娃拒绝**（重跑 call_again 自身——请用原工具的 call_id）/ 执行入口未就绪；重跑异常包成 `[重跑失败] <类型>: <信息>`。

**已知边界**：远程执行的旧调用重跑为**本地**——`remote_instance_id` 是路由元数据、不进存档参数；需要远程请直接调原工具（描述里已注明）。

**验证**（单测四场景全绿，commit 8a9cc8f）：① 正常重跑——参数原样透传 `_exec_tool`（`{"path":"src/x.py","line_numbers":true}` 一字不差）；② 无此 id → 明确文案；③ 套娃拒绝；④ 记录缺损兜底。注册处带 `param_descriptions`（call_id 的指引与工具描述同款）。

**关联**：call_id 形态与衰减机制见本页上文；与 [工具外置](tool-externalization.md) 无关——toollog 是「引擎写、工具读」的可观测性出口，call_again 属引擎内置工具。

## 与 rewind / merge 的关系

- **rewind 不重写 toollog**（`_rewrite_persistence` 只截 events + recaps）——共享文件按 session 重写会误删别的 session 记录；被回退轮的多余记录留着无害（call_id 不撞、`get` 直查仍可用）
- **`/merge` 不搬运 toollog**（同一个文件，轮/事件 append 即可）
- 旧扁平结构 `<name>.toollog.jsonl` 迁移：`Session.load` 一次性并入共享文件（按 call_id 去重后 append）

## 迁移实盘与教训（2026-10-09）

- 41 repo / 62 份 per-session toollog → 各 repo 一份共享文件、残留 0 份；含子 Agent 共 18 repo / **221 份（105.6MB）** → 各 repo 一份
- 分支重复物化实证：a/b/c 三份 41MB → 一份 40.6MB（43779 行 → 去重 14724 条，省 29055 行）
- ⚠️ **一处不可逆损失**：子 Agent 旧记录 id 是裸 `cN`（与主线撞号），迁移按 call_id 去重时被主线同 id 记录挤掉 → 部分子 Agent 历史工具详情张冠李戴（不崩但内容错位），原件已删。教训：**迁移去重前先备份 / 同 id 两份都保留**。新前缀从机制上杜绝撞号

## 注意事项

- 共享文件删/坏 = **全 repo 失去工具详情**（events 仍在，投影里工具结果变「（详情已失效）」）；现已入 `render_chars.db`，**`toollog.jsonl` 降为备份但绝不能删**（db 之外唯一副本），同理 `render_chars.db` 也是单点（同库还有 `step_rsn`/`turn_rsn`）
- 只 append，禁止按 session 重写/裁剪；一个 repo 只支持单实例运行（无跨进程锁，大 result 行理论可交错——[ops · 单实例约束](../guides/ops.md)）
- 会话目录改名不影响旧 call_id（历史字面量），但新轮用新前缀（目录名即前缀来源）
- 判别标准下 toollog 是「引擎写、工具读」的可观测性出口——**不外置**（[工具外置 · 四象限](../architecture/tool-externalization-criteria.md)）

## 相关页面

- [session 分支机制](session-branching.md)：共享单文件的来龙去脉（40MB 全量拷贝症状 → 终版）与平铺化
- [运维与排障 · 存档布局](../guides/ops.md)：sessions 目录树现状
- [recall_turn](recall-tools.md)：call_id 依赖方
- [trace-fold](trace-fold.md) / [上下文引擎](../architecture/context-engine.md)：衰减摘要与折叠消费
