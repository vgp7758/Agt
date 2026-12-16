# 上下文引擎与缓存优化

> src/session.py 核心设计。详细分档机制见 [docs/architecture/02-session-memory.md](../../../docs/architecture/02-session-memory.md)，本页补充 docs 未收录的 2026-08 演进（分组衰减 / usage 归一化 / provider 缓存坑 / 折叠实证 / 轮边界统一重排 / 轮内应急折叠保命阀 / 投影转储文件名 / 投影分段统计 / 估算与校准口径闭环）。

## 投影总览（messages_for_llm 装配顺序）

**2026-08-29 起系统信息合并形态**（`_walk_plan` 走查，见下方专节）：连续的系统信息段合并成一条 system，动态注入一律 user role；**2026-08-31 起 tail 段不再独立成条——装配后并入最后一条 message 的 content 末尾**（用户方案 bafaf7e，见下方「tail 并入末条 content」节）；**2026-09-07 起 recent-file 快照段式化——不再内嵌 tool result 尾部，独立 `recent_file` 段走装配清单（steps 后、tail 前，与 tail 同桶并入末条 content 的 system-reminder）**（用户方案，见「recent-file 跟屁虫快照」节）：

```
[1条 system]       system + rules + asm 动作项（text/file/dir/cmd/workflow/tool）裸文本合并
[tiered history]   分档投影（需 provider 配 max_effective_context_window）；摘要消息仍独立 system（frozen）
[1条 system]       ltm 静态层（独立成条——默认清单里被 history 隔开）
[current turn]     user_message + before_turn hint(user role) + steps（工具调用按分组衰减）+ pending hints
[tail merge]       recent_file 快照段 + 一组 <system-reminder>（时间/后台任务/计划/episodic 召回）——**并入最后一条 message 的 content 末尾**（2026-08-31 起，用户方案 bafaf7e：不额外创建一条 message——正常情况下末条是 user/tool 非 assistant；末条是 assistant 或空时才回退独立 user 消息；2026-09-07 起 recent_file 段同桶并入）
```

assembly DSL（子 Agent 声明）段可带 `|optional` 尾标——**2026-08（commit 1e3b206）起真语义：标记即默认不装配**（`messages_for_llm` 的 seg 分支对 `opt=True` 的项跳过），`agent_prompt assembly="seg=on"` 清标记打开、`=off` 移除；未标记段列出即装，必装 system/user_message/steps 未列出自动补插；`reuse`（current_turn_only）与 opt **正交叠加**（reuse 时 history 强制关）。详见 [multi-agent · assembly DSL](multi-agent.md#assembly-dsl上下文装配配方)。

装配时顺手记录分段统计到 `_proj_stats`，并覆盖写旁车 `session_dir/proj_stats.json`（含档位边界快照，2026-08-29 起——`/context` 三级读取：内存 live → 旁车 sidecar（跨重启）→ 现算兜底，见 [投影分段统计](#投影分段统计-context-改读真实投影缓存commit-4212f65)）。

episodic 召回行（`[epi·长期记忆]`）由 before_turn 检索工作流产出、注入 tail ambient——演进史与中文命中率坑见 [长期记忆](../features/longterm-memory.md)。

## 投影三区重构：tail 拆段 + 区3 统一包裹 + 钩子 merge 化（2026-09-01，用户提案）

**一句话**：tail merge（2026-08-31，bafaf7e）再进一步——tail 从写死的一块拆成六个可配子段（time/system/plan/spec/episodic/remote），steps 之后的全部动态内容（tail.* + asm 动作项 + 钩子旁注）统一 `<system-reminder>` 包裹后 merge 到末条 content 末尾。消息序列形状完全由对话本体（history/user/steps）决定 → byte-stable 最大化。同批补上钩子注入的落盘可追溯性（hook_note 事件，见 [workflow-hooks · 钩子注入 merge 化 + hook_note 落盘](workflow-hooks.md#钩子注入-merge-化--hook_note-落盘2026-09-01)）。

**三区划分（src/session.py `_walk_plan`，`passed_steps` 三区状态位——steps 段处理过后进入区3）**：

| 区 | 内容 | 形态 |
|----|------|------|
| **区1 头部** | system/rules/ltm + 头部 asm 动作项 | 合并成一条 system（2026-08-29 `_walk_plan` 形态延续）——**头部不因 tail 变化而变**（byte-stable 关键） |
| **区2 对话本体** | history（分档/窗口）+ user_message + steps | 唯一随轮演化的部分——**消息形状由它决定** |
| **区3 尾部动态** | steps 之后的 asm 动作项 + tail.* 六子段 | 统一 `<system-reminder>` 包裹 → merge 到末条 content 末尾（2026-08-31 tail merge 的推广；`tail_merge_text` 收集桶成分改为「区3 收集桶」） |

**tail 拆段（写死内容组装化，用户提案落地）**：

- `_DEFAULT_ASSEMBLY_PLAN` 尾部从单一 `tail` 段拆成六个 `tail.*` 子段：time / system / plan / spec / episodic / remote——各自可配顺序/开关/增删
- **旧 yml 兼容**：`set_assembly_plan` 对旧 `tail` 段自动 `_expand_tail()` 展开成六子段——yml 不改不断；`_assembly_once_cache` 一并失效重算
- `_tail_block_msgs(name)`：按子段名取各自 provider 的块 → `_ambient_group` 分组渲染；返回 `[]` 则该段不出现（零噪声）
- **remote 迁移（动态内容放尾部）**：远程实例清单从 SYSTEM 头部（main.yml 的 `{func:load_remote_instances()}` 占位）迁移到 `tail.remote` 段——agent.py 挂 `_remote_provider = _func_remote_instances`；实例连接/断开变化只落在区3 末条，零缓存代价（此前在头部，变化全序列断）

**钩子注入 merge 化（同批，src/agent.py）**：

- **before_turn hint**（`_current._before_turn_hint`）：不再独立成条——merge 到当前轮 user 消息 content 末尾（触发位置的上一条 = 当前轮 user）；跨轮变化只影响本条（本来就在未命中区），消息形状由对话本体决定
- **before_tool / after_tool / before_answer 的 notes**：按 hook 位置分组（`OrderedDict`，hook 名归组）渲染后 merge 到 `msgs[-1]`（触发位置的上一条：最后的 tool result / user）content 末尾——多个位置组按 `pos` 属性顺序追加到同一条末尾
- **兜底**：msgs 空或末条是 assistant（重做草稿场景，不污染草稿语义）→ 回退独立 user 消息（旧行为）

**缓存收益（为什么这是形态终局）**：

```
之前：tail 独立 user 消息 + before_turn hint 独立 user 消息 + notes 独立 user 消息
       → 每步动态内容增加 1-3 条消息 → 消息序列形状每步都变 → 缓存边界漂移
现在：所有动态内容（tail/钩子/hint）merge 到现有消息的 content 末尾
       → 消息序列形状完全由对话本体（history/user/steps）决定 → byte-stable 最大化
```

**最终消息形状**：

```
[system]   区1 头部合并（system+rules+ltm+text...）
[user]     history 末条 / 当前轮 user（含 before_turn hint merge）
[tool]     工具结果（含 after_tool hook merge）
[assistant] 模型回应
...
[user]     最新 user（末条含 <system-reminder> 统一包裹的 tail.* + asm + hooks）
```

（末条 assistant / msgs 空 → 兜底独立 user 消息。）

**验证**：三区形态 / byte-stable（头部不因 tail 变化而变）/ 旧 yml 兼容（tail → 六子段展开）/ hook merge / hook_note 落盘——全过。需 `/restart` 生效（commit fc3db93）。

### 后记（2026-09-02，commit 504a518，用户裁定）：tail.* 拆段撤销——恢复单一 tail 段，动态内容 func 项化

**用户裁定（2026-09-02，commit 504a518）**：「没必要定义 {seg:x} 和 tail.* 这些东西——在 steps 后面直接添加 func 项就可以了」。已定义很多段名，动态内容不需要专门段名：**三区「steps 后全进区3 merge」语义下，func 项放清单尾部就是 tail 位置**。

**撤拆段（src/session.py）**：

- `_DEFAULT_ASSEMBLY_PLAN` 尾部恢复**单一 `tail` 段**（六 `tail.*` 移除）；`_expand_tail` 恒等直通（保留方法兼容调用点，注释记根因）
- `_walk_plan` tail 分支走整段：`_seg_msgs_tail()` 一次性收集全部 provider（time / system_extra / plan / spec / episodic）→ 区3 merge 语义不变（并入末条 content 末尾，`<system-reminder>` 统一包裹）
- `_tail_block_msgs` / `_TAIL_EXPAND` 保留但不再被走查调用（legacy——兼容旧 yml 手写的 `tail.*` 段名；`set_assembly_plan` 的 `tail.*` 开关判定仍在）

**动态内容 func 项化（src/agent_config.py）**：FUNC_REGISTRY 注册 `print_time()`（实时时段块——替代 tail.time）/ `get_team_profiles()`（团队成员看板——替代 tail.system 团队部分）；`load_remote_instances()` 已有——远程实例清单从 `tail.remote` 段回到 func 动作项形态（声明需要就自己放清单尾部，如样板 func 三件套）。

**区3 三区划分与 merge 语义全部保留**——撤的只是「写死内容拆成六段名」这层过度设计；区1/区2/区3 边界、byte-stable 收益、钩子 merge 化不受影响。声明文件同步改（team-manager.md / wf-calibrator.yml / wf-designer.yml——裸字符串段 + func 项）。形态细节与撤除清单见 [multi-agent · 段形态简化定稿](multi-agent.md)。

### tail 段剥自带 system-reminder：双层嵌套修复（2026-09-02）

**现象（2026-09-02，本 session 每步注入实锤）**：投影里出现**双层 `<system-reminder>` 嵌套**。

**根因（两层包裹叠加，src/session.py `_walk_plan` tail 段分支）**：tail 子段经 `_ambient_group` 分组渲染**自带一层 `<system-reminder>` 包裹**；而区3 merge（并入末条 content）又**统一再包一层**——两层叠加（`<system-reminder>\n<system-reminder>…</system-reminder>\n</system-reminder>`）。

**修复**：tail 分支收集子段文本（`_b = "\n".join(...)`）时**剥掉自带包裹**——`startswith("<system-reminde"` 形态判断后剥除首尾标签，只留 merge 段统一包的那一层。空段自动跳过（零噪声）语义不变。其它动态块（钩子旁注 / before_turn hint）原本就只 merge 包一层，不受影响。

### steps 段注入模式：steps=reasoning（2026-09-02，用户提案）

**提案（用户，2026-09-02）**：steps 段可带参数声明其后尾段的注入姿势，两种模式：

| 模式 | 行为 |
|------|------|
| `reminder`（默认） | 区3 收集桶（steps 后的段/动作项求值合并）→ `<system-reminder>` 包裹 → 并入最后一条 message 的 content 末尾（三区重构语义，不变） |
| `reasoning` | **作为思考链一部分注入**：user_message 之后**最后一条 assistant** 的 `reasoning_content` 前缀——`"当前状态：{result}\n" + 原reasoning_content`（消息形态 `{"role":"assistant","tool_calls":[...],"content":null,"reasoning_content":"当前状态：…"}`）；原 reasoning 为空则只注前缀。语义：环境状态是**思考的输入**而非对话内容，不占 content 位。 |

**回退**：s0 首步（user 后还没有 assistant）→ 回退 reminder 模式（不能注入到 history 里上一轮的 assistant 上）。

**空槽承载（用户提案·同日补充）**：默认 reminder 模式下，若模型 `requires_reasoning_in_history=true`（DeepSeek 思考模式——历史带 tool_calls 的 assistant 必须有 reasoning_content 字段，`_build_kwargs` L432-439 发请求前给缺字段的补**空串占位**）且末条 assistant 的 reasoning 为空 → **也注入**（`"当前状态：{result}"`，末条 content 不再叠加 system-reminder）：空槽反正要占位，放动态状态严格优于空占位——信息量↑、缓存代价相同（都在未命中区）、占位逻辑跳过已带字段（注入值直接生效）。reasoning 非空（模型产生了真实思考）→ 不打断，保持 reminder。meta：`requires_reasoning·空槽承载动态状态`（/context 可观测）。

**DSL 三形态 + 覆盖**（src/multiagent.py）：`steps=reasoning`（yml 裸字符串）/ `{steps: reasoning}`（dict）/ `{seg: steps=reasoning}`（seg 做值——本批顺带修复该形态此前被静默丢弃的既有 bug，现委托 `_asm_item_from_str` 全语义解析）；`agent_prompt(assembly="steps=reasoning")` 参数覆盖（在必装检查前拦截；base 清单无 steps 项时也插入——否则投影走默认清单丢 mode）。非法值 warning + 按默认 reminder。

**实现（src/session.py `_walk_plan`）**：steps 分支记 `tail_mode`（item.mode）；user_message 分支记 `user_end_idx`（reasoning 注入的搜索起点——只认 user 之后的 assistant）；区3 merge 双模式分派——reasoning 找到目标后**浅拷贝替换**（`{**msg}` 不就地改，防污染 session 数据），`content`/`tool_calls` 不动；`_sec` 记 `reasoning前缀注入末条assistant(#idx)`（msgs=0，/context 可见）。

**兼容性**：DeepSeek 占位（`requires_reasoning_in_history`）只补 `"reasoning_content" not in m` 的消息——注入后的值不被覆盖；末条 assistant 本在未命中区，缓存代价与 reminder 模式相同。

**验证**（mock Session 全链路）：reasoning 注入末条（多 text 项空行连接合并）✓ / 无污染（`_current.steps` 原文不动）✓ / 显式 reminder = 默认行为 ✓ / s0 回退 ✓ / `messages_for_llm` 全链路 ✓ / DSL 解析 6 形态 ✓ / overrides 三场景（已有 steps 改 mode / 空 base 插入 / steps=off 拒绝）✓。

管理页（/agents）steps 段增模式下拉（默认/reminder/reasoning）；hint 文案同步。需 `/restart` 生效。

#### 粒度演进：steps 全局 → 逐动作项 pose 双桶（2026-09-03，commit 24597f3，用户提案）

**用户请求（2026-09-03）**：「我又想了想，我们把 steps 后面的下拉框（附加在正文尾部/注入思考链）改成在后面的各段分别通过下拉框选择吧」——注入姿势从**单点全局**（steps 一处声明管其后所有段，dd5b0b4）演进为**每个动作项各自选择**（粒度变化；两种姿势的注入语义本身不变）。

**DSL（src/multiagent.py）**：动作项 dict 支持 `mode:` 键——`{func: load_models(), mode: reasoning}`；`mode: reminder|reasoning`（默认 reminder）。`_ASSEMBLY_STEPS_MODES` 枚举保留做校验（非法值 warning + 按默认 reminder）。`steps=reasoning` 段级声明**保留**（改写 `tail_mode`，语义降为「**未标 pose 的动作项**的整体默认」——**2026-09 起该段级写法废弃，见下方后记**）。

**引擎双桶（src/session.py `_walk_plan` 区3）**：steps 之后的 asm 动作项不进 run 缓冲（不独立成条），按每项 pose（`item.mode`）**归双桶**：

| 桶 | 收纳 | 装配后去向 |
|---|---|---|
| `tail_merge_text` | 默认/reminder 项 + tail.* 块 | `<system-reminder>` 包裹并入末条 content（三区 merge 语义不变） |
| `reasoning_merge_text` | reasoning pose 项 | 作为思考链注入末条 assistant `reasoning_content` 前缀（`"当前状态：{result}\n"`+原文；s0 无 assistant 回退并入 reminder 桶——文字不丢） |

同姿势**合批**：每轮至多两批注入，不逐段 create 消息——缓存友好（不新增断点）；DeepSeek 空槽承载语义对 reasoning 桶同样适用（末条 reasoning 空则注入值直接生效）。

**管理页（src/static/agents.html）**：steps 段的全局模式下拉**删除**（history 段 mode 文本框保留）；**非 seg（动作项）行**（text/file/dir/cmd/workflow/tool/func）各自新增 pose 下拉：`并入正文(reminder)`（默认）/ `注入思考链(reasoning)`——`onchange` 写 `asmData[i].mode` + 重渲染；rowToItem 动作项把 mode 写回 `mode: xxx` 保往返；hint 文案同步（「每个动作项可选注入姿势…steps 后的项想当环境状态给模型思考看就选它」）。`/restart` 生效（agents.html 随启动载入内存）。

**mock 装配验证**（关键形态）：

```
[2] assistant (tool_calls)                                        ← 末条 assistant 候选
[4] assistant reasoning_content='当前状态：val:A⏎⏎val:B⏎我先想'      ← 两个 reasoning 项合成一次注入
[5] user content='当前问题⏎<system-reminder>val:C⏎</system-reminder>' ← reminder 项独立并入
```

语义清楚：A/B 放进 assistant 思考槽（环境状态当「想」的输入），C 走对话正文备注。UI 细节见 [agents-admin · 动作项 pose 下拉](../features/agents-admin.md)。

#### 后记：段级旧写法 steps=reasoning 废弃——姿势收敛到逐动作项 pose（2026-09，commit b60cce8，t781_s2 投影实证）

**实证（t781_s2 投影）**：段级 `steps=reasoning`（2026-09-02 引入；24597f3 后语义=「未标 pose 动作项的整体默认」）的实际影响面比设计大——它改写的 `tail_mode` 会把 **tail / recent_file / 钩子旁注等无姿势选择器的内建段**一并拖进思考链（作为 reasoning_content 前缀注入），而这些段本应走 reminder 桶（`<system-reminder>` 并入正文）。

**废弃（commit `b60cce8`，随 [v0.27.0](../releases/v0.27.0.md) 发布）**：段级 `steps=reasoning` 写法废弃——声明不再生效，无姿势内建段回归 reminder 桶；注入姿势的声明入口**收敛为逐动作项 `mode:` 键**（pose 双桶）——想进思考链的段/动作项逐项标注，其余一律 reminder。

（上方「段级声明保留 / 语义降为整体默认」为 2026-09-03 时点状态，已被本后记取代。）

## 投影转储文件名与 t/s 标记（commit 4aced81）

当 `/config dump_projections true` 时，每次调用 LLM 前会转储完整投影到 `sessions/<ts>/projections/` 目录，文件名格式：

```
t{轮号}_s{步号}_{微秒戳}.json
```

- `t{轮号}`：已完成轮数（`len(turns)`，进行中的是第 turn+1 轮），与 llm_calls.jsonl 中的 `turn` 字段对应
- `s{步号}`：当前轮已完成步数（`len(_current.steps)`），与 llm_calls.jsonl 中的 `step` 字段对应
- `{微秒戳}`：调用时间戳（去重用）

**格式：负载本体 pretty-print，零构造零截断（2026-08，commit 2dc64f2）**：`_dump_projection`（src/agent.py）直接 `json.dumps(payload, indent=2, ensure_ascii=False, default=str)` 转储**发给模型的完整负载**——messages 全量（含 tool_calls 结构、reasoning_content 等），发什么存什么，不重新构造中间格式、不截断：`json.load` 即可消费，考古/对拍零损耗。元信息（turn/step/model/agent_id/time）收进 `_meta` 顶层字段：`{"_meta": {...}, "messages": [...]}`。⚠️ 历史 dump 是 `.txt` 自定义格式（`=== 投影转储 turn=... ===` + `--- [N] role=... (chars) ---` 逐条 + 8000 字截断），仅存于旧存档——本页下方 t206/t224/t228 实证引用 `*.txt` 均为当时的历史文件；新进程一律 `.json`。

**同源保证**：react 主循环 3 处 `llm.chat` 调用点（主调用 / DSML 重试 / 空回答重试，`src/agent.py`）均传 `turn=len(turns), step=len(_current.steps)`——与 `_dump_projection` 完全同一取值；`src/llm_client.py` `chat()` 经 `_turnstep_ctx`（与 `_scene_ctx` 同构 contextvar，finally 清理，不进 API 请求）落盘 jsonl，`src/server.py` `/api/stats` 透传。**在 react 循环新增 LLM 调用点时记得带上这两个参数**，否则该点 tooltip 无轮步标记、无法映射到投影文件。

**与 /stats tooltip 对齐**：从 `/stats` 折线图 hover 获取 `· t206 · s6` 标记 → 直接打开 `projections/t206_s6_*.json` 查看当时完整投影，快速定位升档/折叠等事件断点（详见 [运维与排障](../guides/ops.md#stats-页webui-统计按钮)）。

### 后记：子 Agent dump_projections 跟随——构造时读 settings 全局开关（2026-10-15，用户实锤）

**现象**（用户实锤 2026-10-15）：worker 施工几十步，`agents/<子id>/projections/` 一无所有——「sub-agent 的投影转储文件没有生成了」。

**考古实证（非回归）**：全仓库扫描子 Agent 存档目录，**从未有过 projections**——不是分支机制的回归，是开关从引入起就带「实例属性孤岛」问题：`dump_projections` 挂在 Agent 实例上，`/config`/设置页只 setattr 主 Agent，**SubAgent 新建实例恒 False**。用户「分支以后才注意到」的时间感，源于那时期开始密集用 worker 施工才让缺转储变得扎眼。

**修复（两处，主/子同源）**：

| 层 | 改动 |
|---|---|
| `Agent.__init__`（src/agent.py） | 构造时读 settings.json 的 `dump_projections`——主/子 Agent 同源；主 Agent 运行中 `/config` 覆盖仍即时生效（实例属性优先） |
| `apply_config`（src/commands.py） | `dump_projections` 从 CONFIGURABLE 通用 setattr 表挪出为**特殊段双写**：实例值 + settings.json 持久化——子 Agent 构造时读的就是这份 |

验证：5 场景自测全过。设置键登记见 [配置体系 · settings.json](../guides/config-and-models.md#settingsjson运行时)。

## 投影分段统计：/context 改读真实投影缓存（commit 4212f65）

`/context` 的分段统计从「发指令时现算」改为「真实投影装配时顺手记录」——看到的是**事实**（真实发给模型的口径），不是事后模拟；两者在特殊路径（reuse、保命阀触发的轮）本来就可能不一致。

**记录侧（`messages_for_llm`，src/session.py）**：

- 装配循环每段 `extend` 前记一个 `(段名, 全局起始 idx)` 标记；装完统一切片，计算各段 msgs/chars/tokens，存入 `session._proj_stats`（带 `ts`/`turn`/`step` 元信息）
- 历史段的子段（折叠摘要 → 超深档 → 档4…档1）由 `_render_tiered_history` 渲染时经 `_hist_marks` **临时通道**填充（装配进行中才非 None）；窗口模式由 `_history_window_msgs` 同理记录（历史摘要(窗口外) / 近窗口段起点）。分组渲染与逐轮渲染的消息序列完全一致——**byte-stable 不变**，专门验证过
- 保命阀循环内会多次调 `_render_tiered_history`（各自塞标记），`to_history` 里 `_hist_marks.clear()` 清空，只保留**最终渲染**的标记为唯一真相

**读取侧**：

- `projection_breakdown()` 优先返回 `_proj_stats`（浅拷贝，调用方改动不污染缓存），只有本进程还没跑过投影时才回退现算兜底（重算一遍段函数）
- `/context`（src/commands.py）输出新增来源标注，并结合 llm_calls 最近 react 回包的实测 prompt_tokens 校准（取代纯估算）：

```
最近 react 调用（3分钟前，proxy）：prompt 233,169 tok，缓存命中 98.8%
段落统计（采自上次真实投影 t336·s2，4分钟前）   ← live；无缓存则标注「现算估算——本进程尚未跑过投影」
```

**调试中抓到的真 bug（切口错位）**：第一版子段标记记的是**结束位置**而非开始位置——切口整体错位一格：首段标记把前一个顶层段的消息吞走（rules 凭空显示 10 条），末段（档1历史）起点与下一段重合被静默丢弃。修复=统一为 **extend 前快照**，并用 8 场景验证 **Σ段 chars == total chars、Σ段 msgs == total msgs**（切口无缝无重叠）：分档模式（fold 关/开）、带折叠摘要、窗口模式（摘要+近窗口）、reuse 模式、byte-stable（分组标记渲染 vs 逐轮渲染逐条相等）、breakdown live 优先/兜底。

**收益**：`/context` 零重算（读缓存 + 实测 token 校准），数据口径=真实发给模型的那份。

### 段统计 schema 重复计入修复（2026-08，commit 23bd994）

**表象（t370 实测投影 /context 输出）**：段落构成里 14 个 asm 段每个都 ~19,426~19,841 tok——人设 826 字的段不可能 19.5K，均匀得反常；且**各段之和（≈893K）≠ 合计（449,285）**，口径裂缝。

**根因**：schema 校准修复（见 [估算与校准口径闭环](#估算与校准口径闭环tools-schema-补齐2026-08)）让 `_estimate_tokens` 分子**无条件**加 `_tools_schema_chars`。对整包判阈这是对的（schema 请求级只计一次）；但 `projection_breakdown` **逐段**调用它 → 22 个段各带一份 schema 底噪 ≈19.5K，真实的小段尺寸被完全淹没。

**修复（session.py，commit 23bd994）**：`_estimate_tokens(msgs, include_schema=True)` 增参——默认 `True`（旧行为，整包判阈口径不动）；段统计改传 `include_schema=False`（纯内容口径），schema **单列一段** `tools schema(请求级·计一次)` 展示。

**验证四项全过**：内容段纯口径 / schema 段单列 / **Σ段 = 合计**（口径闭环）/ 整包判阈估算不受影响（默认 `include_schema=True`）。修复后 asm 段显示真实小尺寸（几百 tok 级），schema 占比（~4%，≈19.5K）单独可见（此前藏在每段底噪里查不到）。需 `/restart` 生效。

### 段统计异常诊断：sample 字段（2026-08，commit feeb123）

**背景（454 轮 session 实测）**：live 段统计出现「当前轮steps(1步)=83,161 tok」异常——上一步只有一次 grep，1 步不可能 83K tok；且该轮下一轮归档进档2 仅 2,070 tok（压缩量级正常）——「归档后瞬间从 83K 压成 2K」在数值链条上自相矛盾。同时近 2 轮 answer 顶部标注 `---- 已折叠共0次工具调用 ----` 与「实际只调了 4 次」也疑似对不上。

**排查：干净重算完全正常（无法静态复现）**：子进程 `Session.load` 重载当前 session（455 轮）跑 `messages_for_llm` 干净重算——Σ段=合计、无巨型消息（最大单条 ~8K chars）、`_steps_to_messages` 对单步的输出上限 FULL_STEP_CAP_CHARS≈32K chars（≈8K tok）——83K tok 需 ~133K chars，静态推导不出。**live 异常无法跨进程复现**，指向进程内瞬时态。

**澄清「已折叠共0次」**：dump 数据证实那些是**真实的纯讨论轮**（remote_tools 评估、server_id 评估等架构讨论，一字工具没调）——数据没错、标注次数与 events 完全一致；但「0 次也加标注行」是纯噪声 → 另见 [超深档折叠标注：0 次工具调用省略标注行](#超深档折叠标注0-次工具调用省略标注行2026-08commit-feeb123)。

**根因假设（未证实）**：live 异常快照时段（t452/t453）恰好是连续编辑 session.py **本身**的轮次——live 进程还跑着编辑前的旧代码，新旧 `_render_tiered_history`/`_hist_marks` 的 marks 语义可能有瞬时不一致（旧代码 marks 与新版 `_seg_msgs_history` 分派不匹配）。

**修复（session.py，commit feeb123）**：`_proj_stats.sections[]` 每段增 `sample` 字段（该段首条消息 content 前 120 字、换行压空格）——段统计异常时（如 msgs=1 却巨大）直接看切片里装的是什么，live 异常无需跨进程静态复现即可定位。`projection_breakdown()` 浅拷贝透传（含 sample）；`/context` 展示侧未接（要显示需在段落表加一行）。需 `/restart` 生效。

#### 段统计错位实证闭环：总量守恒、段间错位（2026-08，t456/t457）

/restart 后异常复现（这次只有 2 次 grep）：`当前轮steps(1步)=100,401 tok`（24.3%）。t456 干净重算 + t457 live 对照两轮调查，把「段统计错位」的性质钉死：

| 项 | 数据 | 判定 |
|---|---|---|
| /context 合计 | 327,868 est + schema 30,257 ≈ 358K ≈ 实测 prompt 356,528（92% cached） | ✅ **总量其实准的**（Σ段=合计守恒） |
| 段间分布 | steps 段 100,401 est tok ≈ 163K chars，但那 1 步（2 个 grep）实际仅 ~25K chars | ❌ **steps 虚高 ~85%，别段被低估** |
| 理论上限 | 单步 cap FULL_STEP_CAP_CHARS=32K chars；2 个 grep 最多 ~45K chars ≈ 28K tok | 100K 超上限 3.5×，**必是统计错位而非内容真实** |

**关键结论：错位在统计层、不在投影层**——干净子进程重算 Σ段=合计、无巨型消息（最大单条 ~8K chars）；live 进程的段切分把 steps 段算大、别段算小，但总和守恒（各段占比失真、合计可信——`/context` 的总量与实测 prompt_tokens 对得上）。最可疑机制：hist 子标记偏移换算（`st + off`）在某种边界下错位——静态读码三轮未抓获现行。

**收尾**：/restart 后的进程已带 sample 诊断（本页上节）——下次异常段出现，`/context` 输出直接显示「msgs=1 的段里装的是什么消息」，错位边界当场现形。归因与修复等待下一次复现的证据（live 瞬时态无法静态推导）。

### 段统计旁车持久化：proj_stats.json + /context 三级读取（2026-08-29，commit e703c67）

**提案（用户，2026-08-29）**：投影时把各档位边界记录下来写入旁车文件；`/context` 优先读最新旁车、结合消息体复原各档在总上下文中所占的比例。

**动机**：`_proj_stats` 是进程内存——/restart 后消失，`/context` 退化为「现算估算」（事后模拟；在 reuse / 保命阀触发的轮，模拟与真实投影口径本来就不一致）。旁车把「上次真实投影」的 live 口径（含档位边界快照）持久化到 session 目录，跨重启存活。

**演进对照**：本节 4212f65 版读取侧是两级（内存 live → 现算兜底）；本次扩为三级，中间插旁车层。上方读取侧描述中的「只有本进程还没跑过投影时才回退现算兜底」即旧两级口径。

**写入侧（src/session.py）**：`_save_proj_stats_sidecar(stats)`——`messages_for_llm` 装配记录 `_proj_stats` 后**覆盖写** `session_dir/proj_stats.json`（永远只留最新一份）：

```json
{
  "tier_boundaries": [9, 19, 29],          // 档位边界快照（提案点名的核心）
  "fold_count": 227, "max_level": 6, "chars_per_token": 1.62,
  "sections": [ {"name": "...", "msgs": ..., "chars": ..., "tokens": ..., "sample": "..."} ],
  "total_msgs": ..., "total_chars": ..., "total_tokens": ...,
  "ts": 1756..., "turn": 468, "step": 3, "source": "live"
}
```

- **原子写**；session_dir 未就绪 / 写失败**静默**——旁车只是诊断增强，绝不影响投影主路径

**读取侧三级（`projection_breakdown()` + src/commands.py `/context`）**：

1. **内存 live**：本进程最近一次真实投影（首选，最新）
2. **旁车 sidecar**：内存为空（重启后首次 /context）时读 `proj_stats.json`——`source` 标 `sidecar`
3. **现算兜底**：旁车也没有（新 session / 文件缺失）才重算段函数

`/context` 输出三态来源标注：

```
段落统计（采自上次真实投影 t468·s3，5秒前）                    ← live
段落统计（采自旁车 t468·s3——上次真实投影的存档，跨重启有效）  ← sidecar
段落统计（现算估算——本进程尚未跑过投影，且无旁车存档）        ← 兜底
```

**验证四场景全过**：旁车写入含档位边界快照（`[9,19,29]` + fold_count + max_level）✓；模拟重启（清空内存 `_proj_stats`）后 breakdown 读旁车 `source=sidecar` ✓；删旁车文件现算兜底 ✓；/context 三态渲染分支在位 ✓。

需 `/restart` 生效；攒批待发 0.22.2。

#### 旁车窗口快照：win / fold_target / panic（2026-08-29，commit f57de5d）

**动机（诊断盲点补齐）**：「触发毕业/折叠时 live 窗口到底是多少」此前只能从行为反推——「投影 200K 为何每轮毕业」排查辛苦的根源正是没有这个证据（真相是 live 窗口为旧值 256K 档而非配置里的 400K/700K，见 [窗口值生命周期](#窗口值生命周期llm-固化副本--改窗口四入口同步2026-08-29commit-f57de5d)）。旁车直接留证据。

**新增字段**（src/session.py `_save_proj_stats_sidecar`，与 tier_boundaries 同级写出）：

| 字段 | 计算 | 实例（win=700K） |
|------|------|------|
| `win` | `session.max_effective_context_window` 快照——本次投影判阈**实际用的值** | 700000 |
| `fold_target` | `int(win × FOLD_TARGET_RATIO)`——折叠目标线（75%） | 525000 |
| `panic` | `session.panic_window`——保命阀阈值（**三层链实际生效值**：settings 显式 > 模型卡片 > 卡片窗口×2，2026-11-10 起；此前为 `config.load_panic_window()` 全局单源，0=跟随窗口） | 900000 |

win 为 None（未配窗口、分档禁用）时 fold_target/panic 不写。

**诊断口径**：旁车 est 长期贴线（`est ≈ fold_target`）→ 先看 `win` 是否等于当前配置预期值；不等 → `/reload models`（0.22.2+ 会同步 session 副本并打印目标线）或 `/restart`。`panic` 值若与预期不符，用 `/config` 的 `panic_context_window_effective` 对照**实际生效值+来源**（settings显式 / 卡片显式 / 卡片窗口×2）。

### /context 展示侧两修复：scene 精确匹配失配 + markdown 段落表（2026-08-31，commit 3ae7a76）

**① 「最近 react 调用 41.3 小时前」——scene 精确匹配失配**：用户报告 /context 顶部时间戳停在 41.3h 前。根因（src/commands.py 取最近 react 记录处）：

```python
if r.get("scene") == "react" and r.get("outcome") == "success":   # 旧：精确匹配
```

scene 增强后（2026-08-29 起，格式见 [ops · scene 取值](../guides/ops.md#llm_callsjsonl-每条记录)）react 主循环记录的 scene 是 `react·_main_`（带 agent 后缀）——精确匹配 `== "react"` **一条都命中不了**，reversed 扫描一路落到增强部署前最后一条纯 `"react"` 记录（41.3 小时前）。修复：

```python
if str(r.get("scene") or "").startswith("react") and not (r.get("error") or ""):   # 新：前缀匹配
```

实测命中 0 分钟前（glm-official）✓。**教训（又一例「功能增强打破下游假设」）**：scene 加 agent 后缀时，[ops.md](../guides/ops.md#llm_callsjsonl-每条记录) 早已写明新格式，但 /context 这个消费端仍用旧精确匹配——**改字段语义必须全局搜消费点**（与 [事件流 agent_id 打标](multi-agent.md#事件流-agent_id-打标与-webui-串台修复2026-08-21commit-ba0940b) 时的「收口一处全覆盖」同属一条纪律的两面）。

**② 段落表 markdown 表格化（用户「能不能用 div 约束一下让几列对齐」）**：段落构成此前用 `{name:<28}` 空格填充对齐——**中文段名 CJK 显示宽度 2、格式化按字符数 1 计**，列永远参差。改 markdown 表格：

```
| 段落 | 估算 tok | 占比 | 图表 |
|---|---:|---:|---|
| 折叠摘要(227轮) | 25,164 | 7.7% | ███████████████ |
| **合计** | **435,409** | **100%** | 756,568 字符 / 527 条消息 |
```

WebUI 的 markdown 渲染自动变对齐表格（表格单元格即天然 div 约束）；CLI 裸文本 `|` 分隔仍可读。段名 meta（「工具结果上限 xxx 字/步」等说明）并入图表列尾部。/restart 生效。

## 分档投影（轮间）

- 每档字数上限：1500 → 750 → 375 → 187（`_tier_limit`，detail_base 减半递进）
- 同档位**冻结渲染**（byte-stable）：档内内容字节级不变 → 前缀缓存可命中
- 全档满 → 折叠成结构摘要（fold），原文仍在 turns 可 recall（[recall_turn 工具](../features/recall-tools.md) 命中即整段 user+answer 原文召回）
- **压力动作阶梯（2026-09-14 起）**：顶窗后 `_plan_fold` 按「**① 升档（无损，只降文字档上限）→ ② 推老档进工具折叠档（`_deepen_oldest_tier`，阶梯中间一级）→ ③ 折叠（按轮吃到水位）**」顺序压到保留线；三处规则改动与 862 轮真实回放对照见 [压缩阶梯三改 + 投影模拟器](#压缩阶梯三改--投影模拟器先升档推老档按轮吃2026-09-14用户提案)

#### 历史补记 · fc 大刀首折：至少吞超深档一半（2026-08，commit 4d37e90）

**背景（用户裁定 2026-08-28）**：边界密集（滚动毕业 ~1.9 轮/边界）时碎刀偏勤——每轮边界触发折叠、每刀只折 1-2 轮，超深态（answer/reasoning 原文保留）留存太短，从[超深档工具调用折叠]到[fc 折叠为摘要]过于频繁。裁定：**每次首折至少折叠超深档的一半以上**。

**实现（src/session.py `_fold_leap_target(fc)`）**：

- 超深段 = `[fc, bs[-max_level]]`（最后一个超深轮 = 倒数第 max_level 个边界）
- 目标 = `fc + (段长 // 2)`，对齐到合法折叠点（boundary+1）
- 三态退化碎刀：fold_deep_tools 关 / 档梯未满 / 超深段已折完

两处消费点：`_plan_fold` 折叠循环（首刀 fc==0 大刀，之后仍超线再碎刀微调）+ 保命阀应急循环（同款，首刀从 `_planned_fold` 起点大刀）。

**对照验证（203 密集边界 / 406 轮，本 session 真实形态）**：旧碎刀一次 `_plan_fold` 吞 52 轮；新大刀一次吞 200 轮（超深段 398 轮过半）——触发间隔约翻 4 倍，超深态平均留存同幅延长。

**缓存经济无损**：`_folded_summary` 是尾部追加式（吞新段只往摘要末尾加行，不动已有前缀）——大刀与碎刀不互相破坏缓存，区别只在触发频率，而频率降低本身即缓存友好。

> **后记（2026-09-14）**：本节的「碎刀微调」已被 [压缩阶梯三改](#压缩阶梯三改--投影模拟器先升档推老档按轮吃2026-09-14用户提案) 的**按轮吃到水位**取代——首刀大刀语义不变（`_fold_leap_target(fc, est_fn, target)` 增参），但起点之后的微调不再按 boundary 整档吞，而是从当前 fc **按轮**精确吃到达标（不多吃一轮、不产生碎刀）；同时压力循环在升档与折叠之间插入「推老档进工具折叠档」一级。

### 压缩阶梯三改 + 投影模拟器：先升档→推老档→按轮吃（2026-09-14，用户提案）

**用户提案（2026-09-14）**：「改了以后可以通过模拟器按照 events.jsonl 从头模拟着跑一遍，看看这个规则跑下来整个上下文会是什么形状」——先补三处阶梯规则，再用真实 session 回放对照新旧。

**三处改动（src/session.py）**：

| # | 改动 | 效果 |
|---|------|------|
| ① | **新增 `_deepen_oldest_tier(fold_count=None)`** | 升档刀切完（年轻端无物可切）后，在**未折区最小边界处再插一刀** → 最老那一档整档 +1 级；跨过 `max_level` 即整档进**工具折叠档**。插小位置 → 更年轻的轮 `count` 不变、保真零损失 |
| ② | **`_next_fold_target(fold_count, est_fn=None, target=0)` 改「按轮吃到水位」** | 被折叠的轮不再参与档位渲染 → 对齐 boundary 已无意义；从 `fold_count` 起**按轮**吃，返回恰好达标（估算 ≤ target）的轮数——一次到位，既不多吃一轮，也不产生「每刀只折 1-2 轮」的碎刀（碎刀每轮都断前缀缓存）。不带 `est_fn` 时保持旧语义（超过 fold_count 的最小 boundary+1，按整档吃） |
| ③ | **`_plan_fold` 末尾 prune `< fc` 死边界** | 已折叠轮不参与渲染 → `raw_level(i>=fc)` 只数 `b >= i` 的边界，`< fc` 的边界是死重，清掉。对未折轮零影响（已论证 + 实测） |
| ④ | **`_fold_leap_target(fc, est_fn, target)` / `_deepen_oldest_tier(fold_count)` 增参** | 压力循环与保命阀应急循环统一传当前 fc（保命阀从 `_planned_fold` 起点而非内存值）；`_last_boundary()` 取代 `_tier_boundaries[-1]` 裸取（bisect 引入） |

**`_plan_fold` 压力循环新顺序**（先升档 → 再推老档 → 最后折叠）：

```python
if self._graduate_once():                       # ① 先升档（无损：只降文字档上限）止血
    continue
if self._deepen_oldest_tier(fold_count):        # ② 再推老档进工具折叠档（阶梯中间一级）
    continue
# ③ 应急首刀同款大刀（超深一半）；起点之后的微调碎刀
```

**模拟器（tools/proj_simulator.py，用户提案）**：按 `events.jsonl` 从头重放 session，逐轮跑 `_plan_fold`，输出形状演化（fc / 边界数 / 各档轮数 / 工具折叠档 / 投影 tok / 动作）；`--rule old|new` 同一条 events 流对照；`--every N` 采样、`--csv` 落盘逐轮快照。自测矩阵 `tools/proj_simulator_selftest.py`（17/17 通过：阶梯顺序 / 推老档精确行为 / 达标即停不多吃一轮 / `fold_deep_tools` 关不回归 / prune 零影响 / restore 截断）。

**862 轮真实回放（形状演化，新规则）**：

```
轮号    fc   边界  档1 档2 档3 档4 档5 档6  折叠档   投影tok    动作
  61     0    1    31  30   0   0   0   0      0   140,259  升档1刀
 211     0    6    31  30  30  30  30  30     30   444,758  升档1刀   ← 工具折叠档 30 轮
 271     0    8    31  30  30  30  30  30     90   525,994  升档1刀   ← 90 轮
 299   174    5     0  29  30  30  30   6      0   349,240  升档2刀+折叠+174轮
 837   713    5     0  22  30  30  30  12      0   349,345  升档2刀+折叠+145轮
```

每次顶窗的动作序列都是**先升档（1~2 刀）→ 不够才折叠**（阶梯顺序正确）；中间段（轮 181~271）升档把 90 轮整档推进工具折叠档——即「先整档进工具折叠档」。

**新旧对照（同一条 events 流）**：

| | 旧规则 | **新规则** |
|---|---|---|
| 终态 fc | 784（91.0% 折叠） | **713（82.7%）** → 多保留 **71 轮原文** |
| 终态投影 | 514,426 tok（73.5% win） | **477,879 tok（68.3%）** |
| 档位分层 | 档1=32 档2=16 档3=30（3 档） | **档1..档6 全有轮**（25/22/30/30/30/12） |
| 工具折叠档峰值 | 30 轮 | **99 轮**（真正承压） |
| 残留边界 | 32 个 | **5 个**（prune 后，meta.json 更小） |

**三个诚实的发现**：

1. `_deepen_oldest_tier` 在真实回放里触发很少——`_graduate_once` 在多数场景已足以形成超深档，deepen 是「升档推到极限仍不够」时的兜底（自测用手工边界状态精确验证其行为：est 39,846 → 5,095（−87.2%）、重复边界=多切一刀、已在超深档则不再空转）。
2. 主要收益来自改动 ②（按轮精确吃）：不再「整档吞」→ 折叠量下降、档位分层变细——713 vs 784 的主因。
3. 开发中抓到一个性能坑：初版推老档「每刀全量重渲染」，300 轮超深档时单刀 ~1s，大 session 直接卡死 → 已改为**先估再动 + 收益 <2% 不动**（862 轮回放 37s 跑完）。

**验证**：场景矩阵 17/17 通过；`verify_assembly.py` 的 4 项失败与 `verify_events.py` 失败用 `git stash` 跑原始代码同样失败（既有问题，与本次改动无关）。对照数据留 `sim_new3.csv` / `sim_old.csv`。需 `/restart` 生效（改的是 session.py）。

**用法**：`python tools/proj_simulator.py <session_dir> --rule new --every 50 --csv out.csv`（换 `--rule old` 复现对照）。

#### 随 v0.28.0 发布（2026-09-14）

**发布（2026-09-14，随 [v0.28.0](../releases/v0.28.0.md)）**：本节三改 + 模拟器随 v0.28.0 上线 PyPI + Git（发布提交 `1f66a4e`，VERSION 0.27.2 → 0.28.0）。同版随包分发的相关项：`/api/callback` 回调 header 鉴权（此前修复仅本地生效）。改的是 session.py（引擎层），`/restart` 即生效；已有长 session 下次顶窗时新阶梯自然接管。

#### 后记七：跳级修复——收益判定不阻断阶梯 + 按轮吃上限=超深段末端（2026-09-24，用户实锤，commit 0d1e7d3）

**用户实锤（2026-09-24）**：「基本所有的 session 触发顶线毕业时还都是好几档跳过[工具摘要档]直接进了[结构摘要档]，应该先进工具折叠档，不够再从工具折叠档前面划若干轮到结构摘要。」——862 轮的三级贯通代码其实还在，但被**两处缺口架空**：

| # | 缺口 | 后果 |
|---|---|---|
| ① | `_deepen_oldest_tier` 的「**收益 <2% → return False**」一刀切跳过 | 老档早压到 detail_base 下限（工具调用占比小）时单刀收益 <2% → **整个中间级被弃** → 压力循环 break → 直接折叠大刀（跳级）。这个早退条件正是压缩阶梯三改开发轮为防「每刀全量重渲染卡死」加的保守闸（见上节"三个诚实的发现"第 3 条）——防卡死的闸在真实分布下变成了跳级通道 |
| ② | `_next_fold_target` 按轮吃**无档位上限** | 碎刀从 fc+1 逐轮吃到达标——**越过超深段**把还在文字档的轮直接折进结构摘要（用户观察的"好几档跳过"） |

**修复**（src/session.py，commit `0d1e7d3`）：

- **① 删收益跳过**：est 仍超 target 时**永不因小收益放弃推进**——每刀推最老档跨入超深（结构正确），小收益也推；循环回来自然轮到次老档，**阶梯逐级渐进**。达标由调用方循环条件保证（est ≤ target 即 break，不会多推）
- **② 按轮吃的上限 = 超深段末端**（`bs[-max_level]+1`）：fold_deep_tools 开时只吃**工具折叠档**的轮；吃满超深段仍不达标 → 返回 cap（"超深已折尽"信号）——下轮压力循环先推进②扩大工具折叠档再折 → **跨触发渐进**，不再单轮强吃到位

正是用户预期的完整阶梯：**升档 → 先整档进工具折叠档 → 还不够才从工具折叠档前面划若干轮到结构摘要**。

**验证**（selftest 场景矩阵 17/17 全绿）：新增**跳级黄金断言**——hook 两个折叠目标函数抓「每次折叠决策瞬间」的边界状态（外部抓不到：prune 会清 `< fc` 的边界）：`被折轮全部来自工具折叠档（越界决策=[]）` ✓ + `fc 处达标 或 fc=超深段末端（跨触发渐进）` ✓。**修复前的实证**就在失败记录里：fc=30 但被折轮含文字档轮 `[0,1,2,3,4]`（正是用户观察的现象）。其余 15 项（阶梯顺序/推老档精确行为/达标即停/fold_deep 关不回归/prune/restore）保持通过。`/restart` 生效。

### 三项调整：卫生毕业 15 轮 / llm_calls 附投影分布 / 超深档不投影 reasoning（2026-09-16，用户提案，commit 17af0a8）

一轮三项投影侧调整（用户一条提案打包，commit `17af0a8`）：

**① 卫生性强档阈值 60 → 15（src/session.py `GRADUATE_FORCE_TURNS`）**：当前档超过 15 轮时，无窗口压力也分批升前 30 轮——防档1 无限膨胀的卫生线收紧。该机制 v0.21.1 引入时阈值 60（诱因：8000 实例档1 膨胀到 64 轮/58.6%）；[压缩阶梯三改](#压缩阶梯三改--投影模拟器先升档推老档按轮吃2026-09-14用户提案)后升档路径更精细，卫生线同步收紧到 15。`/restart` 生效。

**② llm_calls.jsonl 附投影分布 proj 字段（src/agent.py）**：react 主调用记录时附 `proj=[{n:段名, tok, pct}]`——口径取 `projection_breakdown()`（真实装配统计，与 [/context](#投影分段统计context-改读真实投影缓存commit-4212f65)、旁车 proj_stats.json 同源）。此前要看「这次调用时上下文由什么构成」只能事后翻投影转储或现跑 /context。
- 条件：`scene` 以 `react` 开头且 `_proj_stats` 非空（钩子/recap/debug 等场景不附）
- **顺带修隐患**：record wrapper 原捕获的 session 引用在 load_session 换档后会失效（recorder 留旧 session）——改为持 `_agent`、动态取 `self.session`
- 消费端见 [ops · /stats 投影分布 tooltip](../guides/ops.md#stats-页webui--统计按钮)；老记录无 proj 字段向前兼容

**③ 超深档（工具折叠档）不投影 answer_reasoning（src/session.py）**：fold 渲染分支删除 `reasoning_content` 附加——用户裁定「answer content 原文中的信息量已经很充足了」；标注行 + answer 原文构成不变（0 工具轮省标注行逻辑照旧，见 [超深档折叠标注](#超深档折叠标注0-次工具调用省略标注行2026-08commit-feeb123)）。**正常档位（档1..档N）照旧保留 reasoning**——只砍折叠档，省的是折叠档逐轮 reasoning 的 token（折叠档越深越常驻）。

**验证**：模拟 react 记录带 proj、hook 场景不带；fold 轮投影无 reasoning / 正常档有。Python 侧 `/restart` 生效，前端 Ctrl+F5。

#### 后记：卫生毕业参数用户裁定修正——触发线 30 / 每刀 15（2026-09-16 二轮，commit 82f6265）

**用户裁定（2026-09-16 二轮，commit `82f6265`）**：「卫生性强制毕业应该是当前档超 30 轮时触发，毕业当前档的前 15 轮」——上节 ① 的参数语义两处修正（触发线与每刀批量各归各位）：

| 参数 | 17af0a8 版（误） | 终版 |
|---|---|---|
| 触发线 `GRADUATE_FORCE_TURNS` | 15 | **30**（当前档 >30 才触发） |
| 每刀批量 | 复用 30（一刀升前 30 轮） | **新常量 `GRADUATE_FORCE_BATCH = 15`**（每刀只升当前档前 15 轮） |

**实现**：`_graduate_once()` 增 `batch` 参数（默认 `GRADUATE_BATCH_TURNS=30`）——**压力驱动路径行为完全不变**，只有卫生性循环传 `batch=15`；循环到当前档 ≤30 停（**触发线与停刀线同一阈值**，语义自洽：档1 常态在 15~30 轮间滚动，每次动的都是最老的 15 轮，近期窗口保真区更整齐）。

**模拟验证（6 场景全绿）**：29 轮不触发 / 31 轮 1 刀剩 16 / 45 轮 1 刀剩 30 / 46 轮 2 刀剩 16 / 70 轮 3 刀剩 25 / 档内 40 轮 1 刀剩 25。`/restart` 生效。

#### 后记：proj 链路当日排障闭环 + tooltip 内联条形 v2（2026-09-16，commits d425358 + d4796e3 + a25d389）

llm_calls 附投影分布（本节三项之一）首日即被用户实测抓出**两个断点 + 一次形态重构 + 两次渲染层修复**：①**记录侧**——`set_session` 裸赋值把 `__init__` 挂的 recorder wrapper 覆盖（读档路径全裸；用户以为「前面有后面没有」，实扫 14514 行 0 条 proj）——修复抽 `_install_recorder(session)` 单一出口，`__init__` 与 `set_session` 都调用、wrapper 内动态取 self.session（d425358）；②**端点侧**——`/api/stats` 端点白名单构造 recs 手工列字段漏 `proj`（记录/前端都好、字段没出 server，tooltip 永远空；d4796e3）；③**形态 v2**——tooltip 投影分布改每段行内断点条：条形横向位置=该段在总条中的偏移、断点字符 █（白）、断点前 ─ 绿（命中）后红（重算）、条形区左端 tspan 绝对定位对齐（a25d389，用户 ASCII 草图设计，纯前端 Ctrl+F5 生效）；④**渲染坐标（同日二轮，a59f8c0）**——v2 段行 y 用了自创公式、未接续 headL 标题行距体系，差 11px 导致「投影分布」标题行与首段背景块重叠压字——修复=段行 y 接续标题公式 `by + 19 + (headL.length + i) * 15`，背景顶=基线−11；⑤**运行时 TypeError（同日三轮，d0825ec）**——断点反推 `missTok`（prompt−cached）声明 `const` 却在逐格分配循环里扣减，每次拖拽 mousemove 触发一次 `show()` 抛一条 `Assignment to constant variable`（用户贴控制台 **22 连**）——修复 const→let；`node --check` 只查语法不查 const 赋值，④⑤**连续两次「验证通过但运行时炸」**同模式，前端交互改动的验证自此升级为 **playwright 真页面 + console 收集**（本例拖拽 14 次移动 0 错误）。闭环全记录见 [ops · proj 链路排障闭环](../guides/ops.md#llm_calls-proj-链路排障闭环三连--tooltip-内联条形-v22026-09-16)。

#### 后记二：v3 形态 + 断点段对齐 + 断点竖线贯穿修复（同日续三连，commits c102a71 + 7debb43 + 26e05e2）

上记五连之后同日又续三轮（前两轮曾漏记，随 ⑥ 修复一并补录）：

- **v3 背景色块形态（c102a71，用户设计）**：v2 的 tspan 100 格条形有对齐瑕疵 → 每段整行背景 rect 红绿填充（断点前绿后红、跨断点段行内分色 + 白竖线），**像素级精确**；标题行改「绿底=缓存命中 红底=重算 │=断点」。
- **断点尾部反推·段对齐（7debb43，用户实测精度修正）**：绝对比例 `cached/prompt×100` 受尾部小段整数格虚高（<1 给 1）+ 估算口径偏差影响，落点漂进尾段内部 → 改 `missTok = prompt − cached` **从尾段往前扣估算 tok**，不够扣取段开头（整段标红）——**段对齐**；物理断点 = 缓存前缀末端 = 重算区前沿，锚定尾部更符合直觉。
- **⑥ 断点竖线消失修复（26e05e2）**：段对齐后 bp **恒恰好落在段边界**（首个红段左缘）→ 画在「跨断点段」行内分支里的白竖线**永不触发**而消失（用户报「那个|的断点位置看不到了」）→ 竖线提为**整列贯穿**（0<bp<100 即画，段区顶到底），落边界/落段内都可见。

**教训（⑥ 提炼）**：数据算法形态变化（段对齐）会绕空依赖旧形态巧合的下游渲染分支——改断点/分布这类底层算法后要**重查下游渲染分支的可达性**，别只验「数据对不对」。全记录见 [ops · proj 链路排障闭环](../guides/ops.md#llm_calls-proj-链路排障闭环三连--tooltip-内联条形-v22026-09-16)。

#### 后记三：断点恢复段内比例——段对齐反推推翻，跨断点段行内劈开（同日五轮，commit 2291122，用户裁定）

**用户裁定**：「还是不对，比如断点在 steps 里，它的背景应该是断点前绿色后面红色吧」——后记二的**段对齐**（7debb43「不够扣取段开头整段标红」）被推翻：断点落段内时该段整段红，丢了「断点前绿后红」的行内劈开语义（当时以估算口径偏差为由简化成整段红，过度设计）。

- **修复**（src/static/stats.html，commit `2291122`）：断点反推恢复**段内比例**——miss 不够扣整段时 `bp -= counts[i] * (missTok/st)`（段内按 miss/段tok 比例定位），不再吸附段边界；断点所在段背景**行内劈开前绿后红**，贯穿竖线画同一 bp 位置（6e05e2 的贯穿式机制不变，只是 bp 不再恒落边界）
- **验证**：playwright 真页面 /stats 拖拽实测——绿块 23 / 红块 1、行内劈开 1 行、贯穿竖线 3 条 ✓。纯前端 Ctrl+F5 生效

**断点反推五轮收敛链**：绝对比例（漂移）→ 段对齐（7debb43，边界吸附 → 竖线死分支）→ 贯穿竖线（26e05e2）→ **段内比例 + 行内劈开（2291122；贯穿竖线随后被后记四撤销）**。全链路见 [ops · proj 链路排障闭环](../guides/ops.md#llm_calls-proj-链路排障闭环三连--tooltip-内联条形-v22026-09-16)。

#### 后记四：贯穿竖线撤销——断点标记只留行内劈开（同日六轮，commit eef5f58，用户裁定）

**用户裁定**：「那个竖线上下贯穿看上去怪怪的，去掉吧」——⑥ 的贯穿竖线在 ⑦（后记三）恢复段内比例后已无必要：bp 不再恒落段边界，行内劈开正常触发、断点信息由劈色承载，整列贯穿反成视觉噪声（上下穿过所有段行）。

- **修复**（src/static/stats.html，commit `eef5f58`）：贯穿竖线绘制块整体删除（含「段对齐反推后断点恒落段边界」的过时注释），断点标记**只留跨断点段行内绿│红劈开 + 一小截行内竖线**（高度=行高）；playwright 拖拽实测贯穿线消失（全页仅剩拖拽吸附扫描线 1 条）✓。纯前端 Ctrl+F5 生效
- **投影分布 tooltip 形态至此定稿**：左列段名+pct / 整行背景色块（断点前绿后红、跨断点段行内劈开）+ 行内竖线；标题行「绿底=缓存命中 红底=重算 │=断点」语义不变
- **排障补充（proj 记录全 0）**：验证时发现进程写出的 proj 记录 tok 全 0——tok 键名修复（`732e2af`）未随上次 /restart 加载（进程仍跑 bug 版）→ tok=0 无段可画。教训：proj 链路前端（Ctrl+F5）与记录侧（/restart）**两个生效通道并存**，改完前端别误判记录侧也已生效。全记录见 [ops · proj 链路排障闭环](../guides/ops.md#llm_calls-proj-链路排障闭环三连--tooltip-内联条形-v22026-09-16)

#### 后记五：t933_s0 断点误读诊断——端点单发缓存丢失（非工具变更）+ bp NaN 防护（同日七轮，commit 待推）

**用户问诊**：「t933_s0 断在了 tools schema 里，是端点问题还是改了工具？」——诊断闭环：**端点单发缓存丢失/冷路由，非工具变更**。三重证据：① t932 尾部 99% → t933_s0（20:13:42）prompt 343,600 / cached 16,704 = **4%** → t935 起 98-99% 持续（工具若变更应持续 miss，排除）；② cache_breakpoint 显示 messages 前缀 637/641 条字节级相同；③ 单发突降 + 自动恢复 = glm-official 已知行为（存力不足随机清缓存 / 冷节点路由）。**tooltip 显示物理正确**：命中 16,704 tok 恰为请求头部 tools schema 段（请求序列化顺序 tools 在前、messages 在后），断点物理位置就在 tools 内部——尾部反推红区从第一段起 ✓（同型佐证：t936_s3 单发 cached 0）。结论：客户端无法避免、下一发即恢复；回退链只对 429 生效，「成功但缓存冷」不触发回退（正常行为）。

**顺带 bp 防护（src/static/stats.html）**：断点初值条件化 `bp = (tt > 0 && counts.length) ? 100 : NaN`——tt=0（旧版 0% 记录）或 counts 空时 NaN、`if(!Number.isNaN(bp))` 跳过反推循环，防 NaN 渗入渲染坐标造成背景错乱（正是「断在 tools schema」一类误读的画面来源）。全记录见 [ops · proj 链路排障闭环 ⑨](../guides/ops.md#llm_calls-proj-链路排障闭环三连--tooltip-内联条形-v22026-09-16)。

#### 后记六：断点精度再两轮——恒变段反推修正被 revert（落 tail 物理合理）+ 跨断点段分位换算修复（t934_s3 实测，同日八/九轮，commits 6069cf4（revert）+ e651ebb）

**八轮（commit `6069cf4`，被 revert）**：用户观察轮内断点「最好落 steps 末尾，有的落 tails 段里」→ 主 Agent 把 tail( / recent_file / hook 识别为恒变段（每步重渲染、物理恒在缓存区外），反推跳过其扣减 + bp 起点=100−恒红段总格数。**用户 revert 并裁定**：「断点落在 tail(思考链) 这个位置是可以理解的」——恒变段物理恒红，轮内断点落其段内=物理正确，反推算法保持原样。

**九轮（commit `e651ebb`，真修复）**：用户以 t934_s3 分段数值钉死渲染层 bug：cached 347.7k / prompt 350k → miss 2.3k，反推应落 tail(思考链) 段内 ~9% 分位（绿区占段头），页面却画在 ~95%（红区只剩一条缝）——跨断点段 `gW = bkW × (bp/100)` 把**全局 bp 坐标**（97.09）当**段内分位**乘了整行宽；修复 `segFrac=(bp/100−segStart)/(segEnd−segStart)` 显式换算，该行绿 9%│红 91% 与反推一致。**反推算法未动**（revert 正确）。教训：坐标语义（全局↔段内）跨层传递必须显式换算。全记录见 [ops · proj 排障闭环 ⑩⑪](../guides/ops.md#llm_calls-proj-链路排障闭环三连--tooltip-内联条形-v22026-09-16)。

### 档位边界下推检索钩子：hook_ctx.tier_start + 当前档命中过滤（2026-09-20，用户提案）

**档位边界下推检索钩子（2026-09-20，用户提案）**：`session._tier_boundaries`（0-based 轮号数组，分档/毕业时写入）多了一个外部消费端——before_turn 钩子上下文袋 `hook_ctx.tier_start` = 当前档起始轮号（1-based = 最后边界+1，无边界=1）。首个消费方 before_turn_retrieval 检索工作流：命中条落在当前档（≥ tier_start，完整原文已在投影里）→ **跳过不注入**；压缩档 / fc 结构摘要命中照常注入——消除「召回注入与完整投影重复」的 token 浪费。两层实现与裁决语义详见 [长期记忆 · 当前档命中不重复注入](../features/longterm-memory.md#当前档命中不重复注入hook_ctxtier_start-档位边界下推2026-09-20用户提案)，hook_ctx 袋契约见 [workflow-hooks · hook_ctx](workflow-hooks.md#hook_ctx-上下文袋--hook_write-工具回写从引擎特判移到工作流2026-08commit-91b8437)。

### 边界不持久化（73809ea）当日回滚：存档优先、缺失才 recalc 兜底（2026-09-30，t1231 事故）

**用户提案**：「meta 里面就不保留 tier_boundaries 字段了，代码在启动的时候第一次请求不读这个数组而是全量重新算一版」——毕业边界数组从 meta.json 退役：**投影规则的唯一真源 = 当前代码 + events 回放的 turns**，存档里的边界只是运行期演化态（且是多代旧规则的沉积——本 session 曾积 183 个边界，大量是 fc 之前的死重）。

**三处改动（src/session.py，commit `73809ea`，随 v0.30.11 发布）**：

| 位置 | 改动 |
|---|---|
| `load()` | 不再读存档数组（旧 meta 残留字段**被忽略**）；events 回放就绪后 `_recompute_tier_boundaries()` 按卫生性规则从零模拟定型，再进 `_plan_fold` |
| `restore_to_snapshot()` | rewind 截断 turns 后由「增量过滤 `b < i`」改为全量重算（回溯时点的边界也由规则推导，而非旧态裁剪） |
| `save()` | 不再写 `tier_boundaries` 字段——存档字段自然废弃 |

**`_recompute_tier_boundaries()`**：纯结构、确定性——当前档 >`GRADUATE_FORCE_TURNS`(30) 触发、每刀升前 `GRADUATE_FORCE_BATCH`(15) 轮（30/15 参数见[后记：卫生毕业参数修正](#后记卫生毕业参数用户裁定修正--触发线-30--每刀-152026-09-16二轮commit-82f6265)），逐刀语义与 `_graduate_once(batch=15)` 对齐（边界 = `seg_start+14`）。顺带 `_last_boundary()` 由 `[-1]` 裸取改 `max()`：`_tier_boundaries` 是**多重集**（`_deepen_oldest_tier` 在老位置插重复边界承载「多切一刀」的档位深度），取法必须按值不按位置。

**语义边界（如实说明）**：

- **压力毕业不重放**：它依赖历史时点的 profile 体积估算（顶窗判断），无法从 events 重放。重算版 = 纯结构理想边界；重启后的体积压力由首次投影 `_plan_fold` 按当前体积现算兜底（fc 折叠吃轮）。规则/参数演化后**重启即按新规则定型**——旧边界沉积的 session（如本 session 历经多代规则）首次投影形态会变一次、断一次缓存点，之后按新形态稳定
- **同规则确定性一致**：模拟与运行期卫生性演化逐刀对齐——参数没动过的正常重启，重算结果与重启前相同，缓存形态不变
- **`fold_count`（fc 折叠计划）照旧持久化**：508 轮缓存优化的载体，与边界独立（fc 引用的是轮次序号，重算后依然有效）
- 附带：meta.json 不再被边界数组无界膨胀

**验证**（五场景全绿）：① save 后无 `tier_boundaries` 字段；② load 忽略旧残留 + 100 轮重算 = `[14,29,44,59,74]`；③ 两次 load 确定性同结果；④ rewind 截 60 轮重算 = `[14,29]`；⑤ 20 轮短会话无毕业边界。`/restart` 生效。

与同日 [重启 profile 指纹分流重刷](#重启后首次请求--profile-指纹分流重刷2026-09-30二用户提案commit-b245364)互补——重启定型从「按当前 profile」扩展到「按当前规则 + 当前 profile」。边界的外部消费端 [hook_ctx.tier_start](#档位边界下推检索钩子hook_ctxtier_start--当前档命中过滤2026-09-20用户提案) 语义不变（1-based = 最后边界+1，重算版同样成立）；rewind 侧联动见 [snapshot-rewind](../features/snapshot-rewind.md)。

**后记（同日，t1231 重启无响应事故，用户实锤）——recalc-only 已回滚，存档优先、缺失才兜底**：本 session（1230 轮长会话）重启后「发消息没反应」。证据链：events.jsonl `turn_start` 之后**零事件**（连 snapshot 都没打）、llm_calls 13:29→18:05 **零调用**、当前投影只剩 3 条消息且折叠摘要吃到 1230 轮——卡点在 `start_turn` 内 `_plan_fold`（首个请求**之前**），fc 从稳态 1185 被吃到 1230（**近期 45 轮上下文全进摘要**，细节丢失）。**螺旋机制**：卫生性规则重算出的边界无法复现运行期演化出的**末端密集边界**（压力毕业/deepen 留下的多重集 `[1187,1187,1203,1203,1204,1204…]`）→ 末端边界丢失 → **L0 全量窗口从 4 轮暴涨到 26 轮**（近期重轮全量渲染）→ 估算超目标线 → `_plan_fold` 逐轮碎刀折叠、**每刀全量重渲染 1200+ 轮**（分钟级）→ 首请求前即卡死；用户杀进程再启又叠一层。**三层修复**（代码侧回滚 commit 待推，push 网络抖动挂自动重试）：

1. **代码回滚**：`save()` 恢复写 `tier_boundaries`；`load()` 改**存档优先**（缺失/空——旧存档或首次——才按卫生性规则重算兜底）；`restore_to_snapshot()` 恢复**增量过滤** `[b for b in _tier_boundaries if b < i]`（保结构，recalc 会丢末端密集边界）
2. **存档修复**：`test/repair_meta_t1231.py` 一次性脚本（后台任务）等本轮 autosave 落盘稳定后写回 `fold_count=1185 + 末端阶梯 [1189,1199,1209,1219]`——turns 明细全在 events 里，重启即恢复档位细节
3. **防复发**：存档保真末端结构后，重启不再有 L0 窗口暴涨 → 无螺旋触发条件

**教训**：提案动机（规则演化后不被旧档钉死）依然成立，但「同规则下重算能确定性复现运行期演化」的前提对**压力毕业/deepen 多重集不成立**——末端密集结构只有存档能保真，recalc-only 的验证场景（短会话/规则内毕业）没覆盖长会话的演化态。规则演化的清理交给毕业/折叠机制自然收敛，不再用重启硬切；上方「语义边界」一节的「同规则确定性一致」表述按此修正。rewind 侧同步回滚见 [snapshot-rewind · 回溯与投影边界](../features/snapshot-rewind.md#回溯与投影边界tier_boundaries-增量过滤2026-09-30-回滚-recalc-only)。

### steps 分档模式：确定性阶梯（2026-10-10 用户提案 commit ed6ab2d；2026-10-13 触发口径改字符数）

**一句话**：settings `"tiering_mode": "steps"` 开启后，轮间分档从现行「轮数卫生毕业 + 体积压力收敛」（本节及以上全部机制，见 [压缩阶梯三改](#压缩阶梯三改--投影模拟器先升档推老档按轮吃2026-09-14用户提案)）整体切换为**确定性阶梯**——档位边界由守恒口径唯一决定，与 token 估算无关；**默认空 = 现行算法完全不受影响**。

**触发口径（2026-10-13 起为渲染字符数，用户裁定）**：2026-10-10 初版按**步数**（五档 500/600/1200/2400/4800，`tier_steps` 可配）；2026-10-13 用户裁定改为**渲染字符数**（不必换算 token）——各档独立判断：渲染字符 > `max_effective_context_window × tier_char_ratio`（默认 0.4）即触发升档，步数 caps 不再参与触发（配置保留兼容不读）。本节正文按字符口径描述，初版步数规则原文存档见下方后记三。

**阶梯规则（字符口径，src/session.py `_plan_fold_steps`）**：

| 环节 | 规则 |
|---|---|
| 触发 | 各档**独立判断**：档 k 渲染字符数 > `max_effective_context_window × tier_char_ratio`（settings，默认 0.4、下限 0.05，`load_tier_char_ratio`）→ 触发升档 |
| 级联 | 从**最高超阈档**起，该档及以下每一档整体下移一格（边界代数 = 该档上边界处插入**重复边界**）；原档4 自动落**工具折叠档**；原工具折叠档内容显式折进 **fc 结构摘要** |
| 档1 特例 | 至少留 1 轮在档1 不移动（单轮即超阈也不动——防死循环；panic 兜底） |
| panic_window 实测触发 | 顶窗三级级联 flush 不变：① fc 结构摘要→sos 增量浓缩 → ② 工具折叠档→fc → ③ 档2/3/4→工具折叠档（见下方后记一） |

**渲染字符缓存（字符口径的地基，新基建）**：SQLite 旁车 `sessions/render_chars.db`——键 `<session层级id>-<turn_idx>` → **五级渲染字符数** + base 指纹。巡检查表定型；miss 现算补写（自愈）；**每轮完成异步预计算**（finish_turn 后台线程——下轮巡检零 miss）；base 变化（切模型）指纹不匹配自动重算。**键形态后升级为四段参数键 `<prefix>-<base>-<detail_step>-<turn_idx>`**（2026-10，见下方后记四——参数进键后切模型回切零重算，值内 base 指纹降级为防御残留行的自愈检查）。

**档2+ reasoning 压缩（2026-10-13 同轮，用户插话）**：档1 reasoning 原样（核心思考保全）；档2+ `rcap = 该档基础值 × 3/4`（下限 120）截断 + `…(+N字，完整可 recall)` 尾注——step reasoning 与 answer_reasoning 双落点；frozen 渲染缓存 key 含 base，档位变化天然失效重渲染。**⚠️ 2026-12-06 起**：历史轮 reasoning 瘦身开关（`condense_history_reasoning`，默认开）打开时 `_hist_reasoning` **先走末句口径、rcap 不生效**，rcap 仅在关闭时生效——见 [历史轮 reasoning 瘦身](#历史轮-reasoning-瘦身condense_history_reasoning默认开2026-12-06用户裁定)。

**配置键**（src/config.py）：`tiering_mode`（默认空）、`tier_char_ratio`（默认 0.4）。旧 `tier_steps` / `tier1_flush_steps` 保留兼容、**不再参与触发**。steps 模式 **max_level 钉 4** 不变（阶梯位置固定：档k = level k，工具折叠档 = 第 5 级起）。详见 [config-and-models · tiering_mode](../guides/config-and-models.md#tiering_modesteps-确定性阶梯开关2026-10-10用户提案commit-ed6ab2d)。

**三个触发时机**（骨架不变，阶梯巡检的判阈换成字符）：

| 时机 | 行为 |
|---|---|
| 轮边界（start_turn） | `_plan_fold` 头部分派 `_plan_fold_steps`：先顶窗大动作（`_over_window_mark` 置位时，resp 事实优先）再阶梯巡检（字符判阈、级联到稳定）；`_planned_graduates` 恒 0（无卫生毕业概念） |
| resp 实测（observe_llm_usage） | hit_panic → 置 `_over_window_mark` 复用同一条链**立即**三级级联 flush；超 win 未 panic → 只置标记，下轮边界执行 |
| 轮内保命阀（_build panic_mode） | 只做级联 ②③（零 LLM 毫秒级）；① fc→sos 留给下一轮边界/resp 触发——**投影路径里不发 LLM 调用** |

**边界代数（零新概念，渲染器原生兼容）**：档k = level k = count(边界 ≥ i)+1——4 个边界槽位**多重集**。「档k 及以下整体下移一格」= 该档上边界处插入重复边界；「原工具折叠档→fc」= fc 推进 + `< fc` 边界剔除。渲染/冻结缓存/fc/sos 全部复用现有机器；档位变即清 `_frozen_renders` + `mark_system_dirty`。`_steps_state` 查渲染字符缓存给出 4 槽降序 + 各档字符数。⚠️ 级联插入必须用 **list 不能用 set**——重复边界是级联的合法形态（level 计数依赖多重集），set 去重会吃掉重复边界（开发轮修掉的真 bug，见后记三 ⑥）。

**确定性（模拟器兜底）**：`_recompute_steps_boundaries()` 重写为字符口径——复用运行期巡检内核（`_plan_fold_steps` 内核）从零重演到当前轮数，用于模式切换存量 session / 存档缺失兜底。与逐轮演化**终态存在路径依赖**（模拟器一次性收敛 vs 运行期渐进推进），但两者都满足阈值不变量——模拟器只做兜底重建，语义可接受；窗口事件不可重放——由首次 panic flush 兜底。

**16 轮实测演化**（阈值 1600 字符 = 4000 窗 × 0.4，每轮 ~700 字）：

```
t2   bs=[1]              ← 档1 超 → 级联留 1 轮，前 2 轮下移档2
t8   bs=[1,3,5,7] 折叠=72 ← 四档成型，溢出进工具折叠档
t10  bs=[3,5,7,9] fc=2   ← 档1 再触发：级联 + 原工具折叠(轮0-1)折进 fc ✓
t16  bs=[7,9,11,13] fc=6   终态五级 1382/782/482/324/56 全部 ≤1600 ✅
```

**验证**（全绿）：五级渲染字符单调递减（687→387→237→162→28）✓；1800 字 reasoning 档2 截断+尾注后 225 字、档1 全长 1800 保留 ✓；级联插入重复边界保真 ✓。

**注意**：建议 `fold_deep_tools` 保持开启（工具折叠档的折叠渲染靠它）；需 `/restart` 生效。

#### 后记：顶窗大动作三级级联——每级下压一格（2026-10-10 · 二，用户裁定，commit 08b4758）

用户裁定顶窗 flush（`_steps_window_flush`，src/session.py）从原「2/3/4→工具折叠 + fc→sos 转置」两级形态改**三级级联、每级下压一格，梯度保持**：

| 级 | 流向 | 要点 |
|---|---|---|
| ① fc→sos | fc 结构摘要**旧内容** → sos | 增量浓缩（`_sos_count`→fc），**在 fc 吸收新轮之前**做——每次顶窗的 LLM 浓缩量适中；新入 fc 的轮保持结构清单形态，下次顶窗再续接浓缩 |
| ② 工具折叠档→fc | 工具折叠档全部轮 → fc 结构摘要 | fc 推进到 b4+1；空档时无变化（旧版要等阶梯巡检才折入） |
| ③ 档2/3/4→工具折叠档 | 4 边界钉 b1 | 其下全部 raw_level=5 工具折叠渲染 |

`with_sos=False`（轮内保命阀路径）只做 ②③ 零 LLM 坍缩，① sos 留给下轮边界/resp 触发——「投影路径里不发 LLM 调用」红线不变。sos 顺序的价值实证：增量两刀 1278→1438 无缝续接，单次浓缩量恒定适中。

**验证**（隔离环境 ALL PASS，commit `08b4758`）：增量 sos 两刀续接 ✓ / 工具折叠档非空时全量折入 fc（51 轮实拍）✓ / 档2/3/4 坍缩 ✓ / panic 零 LLM ✓ / flush 后阶梯恢复累积照常 ✓。

#### 后记二：fc→sos 三段并行——区间预计算一次并发 + 失败前缀落账 + 实例回退链确认（2026-10-10 · 三，用户裁定，commit 5d3f3df）

**用户一句话提案**：「并行吧」——① fc→sos 转置的三段浓缩（`_steps_fc_to_sos` → `_generate_sos`）从串行改并行；顺带确认「这个的带回退链的对吧」→ **对，每段都带**。

**三段并行（src/session.py `_steps_fc_to_sos`，commit `5d3f3df`）**：

```
旧：[L1 ████] → [L2 ████] → [L3 ████]   总耗时 ≈ 3× 单段
新：[L1 ████]
    [L2 ████]                            总耗时 ≈ 1× 单段（最慢那段）
    [L3 ████]
```

- **区间预计算**：三段区间（剩余折半 N/2、N/4、N/8）不依赖 LLM 结果，天然可预划 → `ThreadPoolExecutor` 一次并发发出
- **落账仍是前缀语义**：按序检查，**首个失败段之前的成功段**才写入 `_sos_text`——sos 覆盖 `[0, _sos_count)` 必须**连续无洞**；中间段失败时其后成功段**弃用**（那些轮仍在清单里，信息不丢），下次顶窗从 `_sos_count` 续接
- 预检注定不达标（est > 3×预算）→ 跳过（原有语义保留）

**回退链确认（每段自带实例级回退链）**：`_generate_sos` 的调用是 `(self.utility_llm or self.llm).chat(msgs, scene="sos")`——不带 `_chain` 参数，按 `chat()` 语义走**实例链** = settings 默认回退链（`/config fallback_chain`；**2026-11-27 起未选链实例 = default 场景链**，见 [回退链默认按 default 场景链处理](multi-agent.md#回退链默认按-default-场景链处理选了就用选的2026-11-27用户裁定)），完整享受链上全部机制：provider 冷却（300s）、断网等待重试（不空转换链）、空响应退避。**一段"浓缩失败"意味着整条链打穿**，不是单次失败就放弃——失败进弃用分支的门槛天然很高。

**并发安全**：`utility_llm` 本就是多线程并发安全设计（钩子/工作流共用，ContextVar 隔离 scene/turnstep），三段并发无新风险。

**验证**（实测全绿）：三段真并发——3 个独立线程、总耗时 **0.46s**（串行对照 1.2s）、调用窗口完全重叠 ✓ / 全部落账——三段按序拼接 `_sos_count=1278` ✓ / 失败前缀语义——第 2 段失败 → 只落账第 1 段（`[ok 0-730]`），第 3 段成果弃用 ✓ / 下次续接——第二刀顶窗首段从 730 起 ✓。

**缓存语义不变**：sos 段本就游离在逐轮增量之外（`_sos_count` 续接机制），并行化只改「三段发出的时序」，落账顺序与内容拼接完全同串行版。

#### 随 v0.34.4 发布（2026-10-10）

三笔（`ed6ab2d` + `08b4758` + `5d3f3df`）随 **v0.34.4** 打包上线（发布提交 `77c5536`，PyPI whl + sdist；用户「发补丁吧」一轮 `release.py patch -y` 一次打包）——**默认空 = 现行算法不受影响**，需 settings 显式 `"tiering_mode": "steps"` 开启，`/restart` 生效。发布记录见 [v0.34.4](../releases/v0.34.4.md)。

#### 后记三：触发口径步数改渲染字符数（2026-10-13，用户裁定，commit 26bdfb2）

**用户裁定（2026-10-13 原文）**：「steps 这种阶梯升档策略调整一下，改为按字符数（不用换算为 token）为准触发升档：所有档位都按照字符数达到 max_effective_context_window×0.4 时触发升档，升档发生时从发生升档的最高档位起，低于这一档的每一档均整体移动一档（档1 在移动时至少留 1 轮在档1 不移动），直到触发 panic_window 时执行 sos 压缩，将 fc 结构摘要移动到 sos，将工具折叠档移动到结构摘要，其它档统一进工具折叠档。」

**动机**：步数与投影体积脱节——同样 500 步，纯讨论轮与重工具轮的渲染体积差几十倍；渲染字符数直接对应投影体积，触发即语义（且免去 token 换算这一层估算误差）。

**改动清单**（src/config.py + src/session.py，commit `26bdfb2` 已推送）：

| # | 位置 | 改动 |
|---|---|---|
| ① | config.py `load_tier_char_ratio()` | 新配置键 `tier_char_ratio`（默认 0.4、下限 0.05）——字符判阈系数 |
| ② | session.py `_steps_state` | 槽位状态从步数前缀和改**渲染字符数**——查 render_chars 缓存，miss 现算补写 |
| ③ | session.py `_plan_fold_steps` | 阶梯巡检重写：字符阈值判档 + 级联插入（顶窗大动作仍先于巡检——resp 事实优先） |
| ④ | session.py `_steps_to_messages` | rcap 全链：签名增参 + 档2+ 的 step reasoning / frozen 调用 / answer_reasoning 截断（`rcap = base×3/4`，下限 120）+ `…(+N字，完整可 recall)` 尾注 |
| ⑤ | session.py `_recompute_steps_boundaries` | 模拟器重写：复用运行期巡检内核从零重演到稳定（模式切换存量 session / 存档缺失兜底） |
| ⑥ | bug 修复 | 级联插入 `set`→`list`——重复边界是级联合法形态（level 计数需要多重集），set 去重会把重复边界吃掉 |

**渲染字符缓存**（新基建）：SQLite 旁车 `sessions/render_chars.db`，键 `<session层级id>-<turn_idx>` → 五级渲染字符数 + base 指纹；查表定型 / miss 现算补写自愈 / finish_turn 异步预计算（下轮巡检零 miss）/ 切模型 base 指纹不匹配自动重算。（键形态后升级为四段参数键——见下方后记四。）

**模拟器路径依赖说明**：模拟器（从零一次性收敛）与逐轮演化（渐进推进）终态存在路径依赖，两者都满足阈值不变量——模拟器只做兜底重建，语义可接受。

**初版步数口径存档**（2026-10-10，已被本后记取代）：

> 阶梯规则（= 提案原文；caps 可配 `tier_steps: [500,600,1200,2400,4800]`，**长度必须 5** 才认；`tier1_flush_steps: 300`）：档1 溢出把最早、累计 ≤300 步的若干轮划给档2（单轮即超也至少划 1 轮——防死循环）；档2/3/4 溢出**全档**并入下一档；档4 溢出进**工具折叠档**（raw_level=5）；工具折叠档（4800*）溢出全部折进 **fc 结构摘要**。`_steps_state` 一次 O(n) 步数前缀和给出 4 槽降序 + 各档步数和。验证：1500 轮随机步数增量 vs 从零重算完全一致。
>
> *提案未给数——取倍增规律下一级 4800，`tier_steps` 可配。

**验证**（16 轮实测演化，阈值 1600 字符，全绿）：档1 首触发级联留 1 轮（t2）✓ / 四档成型后溢出进工具折叠档（t8）✓ / 档1 再触发时原工具折叠档（轮 0-1）显式折进 fc（t10）✓ / 终态五级 1382/782/482/324/56 全部 ≤1600（t16）✓ / 五级渲染字符单调递减 687→387→237→162→28 ✓ / 1800 字 reasoning 档2 截断 225 字带尾注、档1 全长保留 ✓。

#### 后记四：渲染字符缓存键升级——四段参数键 `<prefix>-<base>-<detail_step>-<turn_idx>`（2026-10，commit 1dd1d68，用户提案）

**用户提案（原文）**：「这么看键应该是<session_id>-<detail_base>-<detail_step>-<turn_idx>」——prefix 即 session 层级 id；base（detail_base）与 detail_step 都影响一轮的渲染字符数（与 frozen 渲染缓存 key 同款参数集），都该进键。

**动机**：旧键 `<prefix>-<turn_idx>` 只有轮号、base 指纹存在**值**里——切模型 → 指纹不匹配 → 该轮全量重算并**覆盖旧行**；再切回旧模型 → 又一次全量重算。字符口径的阶梯巡检依赖这张表「查表定型」，参数反复横跳的 session 每次切模型都白付一轮全量重渲染。

**改动**（src/session.py，commit `1dd1d68` 已推送）：

| # | 位置 | 改动 |
|---|---|---|
| ① | `_render_chars_map` | 内存键含渲染参数——参数变化自动重建，不再单份长存 |
| ② | INSERT 落盘 | 键升级 `<prefix>-<base>-<ds>-<idx>`（ds 取 `session.detail_step`，异常/缺省 0） |

**新旧行为对照**：

| 场景 | 旧行为（值存指纹自愈） | 新行为（键含参数） |
|---|---|---|
| 切模型 / 改 base | 当前行被重算**覆盖** | 新参数一套新行，**旧行保留** |
| 回切旧模型 | 再次全量重算 | **直接命中旧行，零重算** |
| 内存 map | 单份长存 | 带参数指纹，参数变化自动重建 |

**自愈保留**：读到 `base` 与当前不符仍现算补写（`d.get("base") != cur_base` → `_compute_turn_chars`）——历史残留行/异常行防御网不变，只是正常路径下不再触发。

**验证**（commit `1dd1d68`，四项 ALL PASS）：

1. 键形态 `a-600-0-0`（prefix-base-ds-idx 四段）✓
2. 阶梯巡检不受影响（各档渲染字符 ≤1600 阈值不变）✓
3. 参数切换 → 两套参数行并存（16 → 17 行、2 个参数集）✓
4. 回切旧参数 → 16 轮旧行**全部命中，零重算** ✓

### 保命阀 panic 跟随模型卡片：三层链——settings 显式 > 卡片 > 卡片窗口×2（2026-11-10，用户裁定，commit 56ce04f）

**用户请求（2026-11-10）**：「我们现在的保命窗口panic是配置给全局的，不过我想跟着模型卡片走吧，默认可以是该模型卡片max_effective_context_window的两倍」——保命阀阈值从「settings.json 单一全局键」升级为 per-provider 三层链。

**三层链（`Session.panic_window` property，src/session.py）**：

| 优先级 | 来源 | 说明 |
|---|---|---|
| ① | settings.json `panic_context_window`（>0） | 全局显式覆盖——**向后兼容**，已配值的部署行为不变；设 0/删键=交给卡片链 |
| ② | 模型卡片 `panic_context_window`（>0） | per-provider 显式（models.json 新字段；WebUI 模型卡片编辑区新增「保命线(空=窗口×2)」输入框） |
| ③ | **卡片 `max_effective_context_window` × 2** | 默认（用户裁定）——分档窗口常设总窗 ~50%，×2 ≈ 总窗：`75%×win ~ panic` 之间纯追加零调整的**轮内缓存最优区最大化** |

win 未配置（分档禁用）→ 0，保命阀不参与（与旧行为一致）。

**实现三层**：

| 层 | 改动 |
|---|---|
| `load_panic_window_opt()`（src/config.py，新函数） | **显式配置检测**：settings 配了（>0）返回 int，否则 None——区分「显式配置」与「没配走卡片链」的关键；旧 `load_panic_window()` 保留（docstring 更新为三层链口径） |
| `llm.profile_panic_window`（src/llm_client.py） | 卡片值解析：`0 / 负数 / 'abc' / '' / None → None`（回落默认），数字串安全转 int |
| `Session.panic_window` property（src/session.py） | 三层链落点：① → ② → `win×2`；`win` 未配置 → 0 |

**设计要点（与 win 的固化副本相反）**：`panic_window` **动态读 llm 属性**（`profile_panic_window`）而非 session 构造时快照——切模型/卡片热改自动跟随，**零同步点**。对比：`max_effective_context_window` 是 llm 创建时固化进 session 的副本，需四入口同步（见 [窗口值生命周期](#窗口值生命周期llm-固化副本--改窗口四入口同步2026-08-29commit-f57de5d)）；`fold_target_ratio` 当年也要在 switch_model / /reload / server 保存多处搬副本——本参数直接绕开这一整类同步问题。

**消费点三处原位替换**（`config.load_panic_window() or win` → `self.panic_window or win`）：轮内投影判阈（`_history_tiered_msgs`）、实测 token 判阈（`observe_llm_usage` 的 hit_panic）、proj_stats 旁车快照 `panic` 字段（见 [旁车窗口快照](#旁车窗口快照win--fold_target--panic2026-08-29commit-f57de5d)）。

**观测三面同步**：

- `/config`：新增 `panic_context_window_effective`——**实际生效值+来源**，如 `800,000（卡片窗口×2）`（来源：settings显式 / 卡片显式 / 卡片窗口×2）
- `/context`：保命线改读 `session.panic_window`（三层链实际生效值）
- 设置页 tooltip：`0=三层链默认（模型卡片 panic_context_window > 卡片窗口×2）；设值=全局显式覆盖所有模型`

**验证**：三层链单测 5 项全过（默认×2 / 卡片显式 / settings 最高 / win 未配=0 / 非法回落默认）+ 解析层 6 探针全对。改的是引擎层，`/restart` 生效；commit `56ce04f` 已推送。配置键登记见 [配置体系 · panic_context_window](../guides/config-and-models.md)。

### reset 切回前移到投影装配之前 + 超窗拒收强制重算（2026-11-29，20048 basalt 实锤）

**症状**：20048 切到 basalt（窗口 200k / panic 235k）时每 15 分钟撞一次 502：
`request exceeds the context window: prompt (424702 tokens) … context (262144)`（网关包 502）→
进 900s 斐波那契冷却 → 回退 proxy（400k 窗口，照常吃下 ~390k token 投影）——**永远不会按
basalt 的窗口自动压缩**，panic 阀也永远不触发（它依赖真实 usage，basalt 从未成功过）。

**根因（一条时序错位 + 一个放大器）**：
1. **时序**：reset 策略的「切回链首」发生在 `llm.chat()` 内部（`_maybe_reset_to_head`）——
   那时 `Agent._chat_msgs` 已经按上一个 provider（proxy, 400k）的窗口装配完投影。切回钩子
   `_on_model_switch` 虽然同步窗口 + 触发重定型，但只对**下一步**生效；而下一步开始前又会
   回退、窗口被切回大的——链首永远收不到按自己窗口压缩的投影。铁证：01:59:58 发给
   basalt 的请求 msgs_chars=400,089，与 13 秒后发给 proxy 的逐字节同量（同一次装配）。
2. **放大器**：`_maybe_reset_to_head` 不查冷却——链首冷却期间每次调用仍切过去再被循环
   「冷却跳过」切回来，每步两趟切换钩子：投影形态来回翻 + 链首的异步重定型被当场打断，
   flush 出半截建档（tier_basalt.json：est_tokens=0、边界 [1137]×4——锚点丢失的垃圾形态）。

**修复（三个文件）**：
| ① 切回前移 | `Agent._chat_msgs` 在 `messages_for_llm()` 之前调 `llm.maybe_reset_to_head()`——
钩子先同步窗口 + adopt/recalc，装配再按新窗口进行（messages_for_llm 内部等待重定型完成）。
换小窗口模型由此真正触发压缩（fold_target ≈ win×ratio，basalt ≈100k）。 |
| ② 冷却门控 | `maybe_reset_to_head` 先算链首冷却剩余（`_head_cooldown_remain`，键与循环
`_ck()` 同构）：仍冷却 → 本次不切回，消灭两趟无谓切换。 |
| ③ 超窗记名 | `_is_window_exceeded(e)` 按错误文案识别超窗拒收（llama.cpp 网关 502 包 400 /
openai context_length_exceeded / 中文文案）→ `llm._window_exceeded` 记名 →
`Session._decide_switch_shape` 对该 provider **建档作废强制重算**（不信任任何估算/锚点）；
该 provider 成功一次即解除。冷却照记（防每步白撞）。 |

**L2 隔离实测**（`_regr_ws` + 假 basalt stub9699：45k 窗口、超阈值按真实 llama.cpp 文案 400）：
proxy 时代投影涨到 **104,855 chars**（3 个 30k 工具结果）→ 冷却到期后下一步：
`[reset] proxy → 切回用户首选 stub-small`（装配前）→ 按 45k 窗口重定型 → **投影 17,929 chars**
→ 发给 stub-small 成功（in=5,976 tok）。未修复时的同路径 = 104k chars 原样发出 → 400 超窗。
单测 `test/test_window_exceeded_reset.py` 23 项全过（文案识别 / 回退循环记名 / 冷却门控 /
decide 强制重算 / _chat_msgs 顺序）。

**运维注意**：20048 存档里的 `tier_basalt.json`（est=0 半截建档）**不用手修**——新逻辑下
切入 basalt 时 est 超窗必重算，自愈。生效需实例 `/restart`（改动在 agent/session/llm_client
三个每轮路径模块）。

## 分组衰减（轮内，2026-08 新）

老方案按步距衰减（distance×15 字符）——每走一步前面所有步 limit 全变，**轮内缓存每步全 miss**。

新方案：每 `GROUP_STEPS` 步一组，组号差决定 limit（**2026-11-04 起 GROUP_STEPS=50**，用户裁定 10→50，见下方后记；2026-08 初版为 10）：

| 组号差 | limit |
|--------|-------|
| ≤1（当前组+上一组） | 全量（当前轮 FULL_STEP_CAP_CHARS=32000 上限；老轮用档位 base） |
| ≥2 | `base - GROUP_STEPS × detail_step × 组号差`（≥DETAIL_FLOOR=20；=50 时即 `base - 50 × detail_step × 组号差`） |

组内字节稳定 → **从"每步全变"变"每 50 步变一次"**（10→50 后断点频率降为 1/5），轮内跨步缓存命中大幅提升。

**`detail_step` per-provider 化（2026-08-30，commit 27fea56）**：步距衰减字数不再只有全局 settings 一档——models.json profile 可按 provider 覆盖（`session.detail_step` property：profile > settings > 15；clamp 0~200）。**0=不衰减**：所有组 limit 恒定、老步骤渲染字节永不回缩——DeepSeek 类 miss/hit 价差悬殊（~60x）的 provider 推荐配 0（宁可投影大也不让组边界衰减重截断缓存）；GLM（4x）用默认 15 平衡点即可（⚠️ 2026-09-15 起 settings 全局 15 已删——想要衰减须在模型卡片显式填，见下方「全局 detail_step 字段删除」）。详见 [per-provider 缓存经济学参数](#per-provider-缓存经济学参数fold_target_ratio--detail_step2026-08-30commit-27fea56用户提案)。

### 全局 detail_step 字段删除：只认模型卡片，未填默认 0（2026-09-15，commit 4ad2812，用户裁定）

**诊断收尾（t877_s51 链闭环，2026-09-15）**：[cache_breakpoint 元组解包修复](../features/cache-tools.md) + 原参数重放确认 s51 断点本身是「正常断点」后，用户点破真正根因：「proxy 的步距衰减是全局的 15，s51 发生了**轮内小毕业**」——proxy 未在模型卡片配 `detail_step`，回落全局 settings 15 → 所有 ≥2 组号差的组 limit 持续回缩（当时口径 `base − 10×15×组号差`，GROUP_STEPS 尚为 10）→ 同轮内更早步骤的渲染字节每过一组就变 → **组边界成了轮内缓存断点**。

**用户裁定（2026-09-15，commit `4ad2812`）**：「把全局步距衰减那个字段去掉，模型卡片的步距衰减不填就默认是 0，填了就按照填了的为准」。

**新语义（`session.detail_step` property，src/session.py）**：

| 优先级 | 旧（2026-08-30 ~ 09-15） | 新（2026-09-15 起） |
|---|---|---|
| 1 | profile.detail_step（模型卡片） | profile.detail_step（**填了按填的**） |
| 2 | settings.detail_step（全局） | **已删除** |
| 兜底 | 15 | **0（不衰减）** |

- **0=不衰减**：所有组 limit 恒定、老步骤渲染字节永不回缩 → 前缀缓存打满——现在成为**默认**（此前只有显式配 0 才享受）；**想要衰减的 provider 必须在模型卡片显式填**——上节 27fea56 段「profile > settings > 15」的链路被本裁定取代，「GLM 用默认 15 平衡点」不再存在
- settings.json 里残留的旧 `detail_step: 15` 键无任何消费方，留着无害（想清爽可手动删）

**落地五文件（commit 4ad2812）**：

| 文件 | 改动 |
|---|---|
| src/session.py | `detail_step` property：profile > 0，不再回落 config |
| src/config.py | `load_detail_step()` 删除（settings 通道不复存在） |
| src/commands.py | `/config detail_step` 收到**不再落盘**、提示去向「改在模型卡片配置」；read_config 不再显示全局字段；`detail_base` 保留不动（显示实际生效值：显式 > 窗口推导 > 1500） |
| src/llm_client.py | per-provider 注释同步（None=不衰减=0） |
| src/static/index.html | 设置页步距衰减输入框/回显/保存三处删除；模型卡片 placeholder 改「空=0」 |

**验证**：残留引用扫描 0 + py_compile×4 + JS 语法 + 行为单测（未填→0、填 15→15）全过。改的是引擎层，`/restart` 生效。

**对 t877_s51 类断点的效果**：proxy 卡片未填 → 衰减恒 0 → 轮内组边界**永不回缩** → 轮内小毕业的触发源消失（此前 s50→s51「断点在当前轮第 0 步、前缀 559K 全保」的场景变为完全命中）。

### GROUP_STEPS 10→50：轮内小毕业断点频率降为 1/5（2026-11-04，用户裁定）

**用户裁定（2026-11-04）**：「当前投影时轮内逻辑的每10步一次轮内小毕业，看起来收益偏低，调整为每50步一次吧」——10 步一组太细：每 10 步组边界推进一次 → 更早组（组号差≥2）`full→摘要` 形态跳变 + limit 回缩 `GROUP_STEPS × detail_step` 字 → **每 10 步断一次前缀缓存**；衰减换来的 token 节省不值这个断点代价。

**改动**（src/session.py `GROUP_STEPS = 10 → 50`，一行 + 注释留痕；同步 test/test_constr_buf_stable.py 注释与覆盖点）：

| 语义 | 改动前 | 改动后 |
|---|---|---|
| 轮内小毕业（断点）频率 | 每 10 步 | **每 50 步**（1/5） |
| 衰减斜率（字/步） | detail_step | **不变**——`GROUP_STEPS×detail_step / GROUP_STEPS = detail_step` 自相抵，只是台阶间距从 10 步拉到 50 步 |
| 全量窗口（组号差≤1） | 最近 ~11-20 步 | 最近 ~51-100 步（同源副作用：保真区随之变宽） |

**测试覆盖力恢复**（test/test_constr_buf_stable.py「缓冲定型不变式：早期 step 的投影字节在 step 数增长后不变」）：该测试的覆盖点依赖组边界位置——GROUP_STEPS=50 下 step0 的 group_diff 要到 101 步才 =2（`101//50=2`，进入 limit 衰减重截区；GROUP_STEPS=10 时等价场景为 step21）→ **N 从 24 提到 102**，否则测试不再踩中它锁定的行为。

**验证**：test_constr_buf_stable ALL PASS；`test_tier_shape_split.py` 11 passed、`test_recent_file_segment.py` PASS（`test_context_panic.py` 3 FAIL 为 HEAD 既有失败，stash 对照确认与本次无关）。

**生效与收尾**：改的是引擎层，待 `/restart` 生效；commit 已落本地，push 挂 `push-retry-group-steps` 定时任务（10 分钟周期）网络恢复自动补推。

**对 t877_s51 类诊断的影响**：触发条件不变（开启衰减才有组边界回缩，默认 detail_step=0 仍恒不回缩，见上节），只是断点密度降为 1/5、组号差算式换用 50——诊断口诀「断点位置乱跳 → 查衰减参数」照旧适用，诊断链见 [cache-tools · 诊断链闭环](../features/cache-tools.md#诊断链闭环断点本身正常根因--全局-detail_step15-的轮内小毕业2026-09-15-同日二轮commit-4ad2812)。

## 历史轮 reasoning 瘦身：condense_history_reasoning（默认开，2026-12-06，用户裁定）

**用户判断（提案原话精神）**：「上下文中最需要完整保留思考的主要是**当前轮**，历史轮的成果基本已沉淀为 answer 和工具调用；reasoning 膨胀快、对当前轮 CoT 价值有限——非当前轮的 reasoning_content 只保留最后一句，上下文应该涨得很慢。」

这是思考侧的第二道闸，与[捕获级瘦身](#与捕获级瘦身的分工-condense-reasoning)互补：**捕获级治「单条爆表」，本机制治「历史累积」**。

**开关**：settings.json `condense_history_reasoning`（`config.load_condense_history_reasoning()`，**默认 True**，键缺失=true；读盘异常也兜底 True）。设置页「运行时 · 执行与上下文」复选框「历史轮 reasoning 瘦身（非当前轮只留最后一句）」；`/config condense_history_reasoning false` 可关。

| 状态 | 历史轮 reasoning 投影 | 当前轮 |
|---|---|---|
| **开（默认）** | 只留**最后一句**（无阈值，无条件） | 恒全量 |
| 关 | 旧行为：档1 原样 / 档2+ `rcap = base×3/4` 截断 + `…(+N字，完整可 recall)` 尾注 | 恒全量 |

### 末句提取：`llm_client.condense_to_last_sentence`

无阈值、纯函数（src/llm_client.py L238），与捕获级 `_condense_reasoning` 共用句界思路但**窗口更大（`_HIST_SENT_WIN = 4000`）**：

| 尾部 4000 字窗口内句末标点数 | 结果 |
|---|---|
| ≥2 | 取最后一句（倒数第二个界之后 → 末尾） |
| 1 | 界后全文（即最后一句，开头可能被窗口截掉） |
| 0（无标点 / 单句超长） | 退化为保留末尾 `keep_tail = 600` 字 |
| 空文本 | 原样返回 |

句末标点集 `[。！？.!?]`；**不加任何「已丢弃 N 字」标注**（用户裁定：这类标记对模型是噪声），原始长度只进 warning 日志。

### 五个投影落点（统一走 `session._hist_reasoning`，src/session.py L1539）

| 落点 | 位置 | 说明 |
|---|---|---|
| 窗口路径 answer_reasoning | `_history_window_msgs`（L1574 / L1589 两分支） | 无 `max_effective_context_window` 时的窗口投影 |
| 冻结渲染 answer_reasoning | `_render_turn_frozen`（L3300，带 rcap） | 分档投影主路径 |
| 渲染字符计算 | L3556（`_count_chars` 路径） | 与渲染同口径，统计不虚高 |
| step reasoning | `_steps_to_messages`（L4528，仅历史轮分支；当前轮分支原样） | 同轮内的思考链也一并瘦身 |
| 估算口径 | `_shape_weight_tables` 内 `_rz()`（L2595-2599） | 升档/折叠决策按末句口径计 reasoning |

**为什么必须改估算口径**：渲染已瘦而估算仍按原长，「reasoning 高估 → 升档/折叠偏早」，瘦身省下的空间会被过早激进折叠吃掉。开关位在 `_shape_weight_tables` 与 `_frozen_renders` key 里各出现一次，保证「决策口径 = 渲染口径」。

### 缓存与生效

- **冻结渲染缓存 key 加瘦身位**：`key = (level, fold, detail_base, detail_step, _cond_r)`（L3273-3274）——开关一变，所有轮按新形态重渲染（不会出现新旧形态混排的半瘦状态）
- **切换即清缓存**：`/config` 特殊段（src/commands.py L840-853）写盘 + `agent.session._frozen_renders.clear()`——**即时生效，无需 /restart**；设置页 `apply_config` 同路径
- `/context` 尾部折叠计划行追加 `condense_history_reasoning=开|关`（src/commands.py L2533）

### 存档不受影响

`events.jsonl` 里的 reasoning **原文完整保留**（瘦身只在投影时做，不落盘）——`recall_turn(contains_reasoning=True)` 仍可找回全文。这与捕获级 `_condense_reasoning`（响应出口截断、存档里就是末句）**关键差异**，排障时注意区分「投影里没有」≠「存档里没有」。

### 与捕获级瘦身的分工：`_condense_reasoning`

| 维度 | 捕获级 `_condense_reasoning` | 历史轮瘦身 `condense_to_last_sentence` |
|---|---|---|
| 触发 | 阈值（`_REASONING_TRUNCATE_CHARS = 20000`，0=关） | 无阈值，历史轮投影点无条件调用 |
| 落点 | 响应出口 `_postprocess_response`（早于存 Step/answer_reasoning） | 投影装配（晚于存档） |
| 治什么 | 循环思考把单条 reasoning 顶到几十万字、压垮上游（basalt 400 invalid json） | 历史轮 reasoning 随轮数线性膨胀 |
| 存档 | 已截断（原长只进日志） | 完整 |

两者叠加后 reasoning 对上下文增长的贡献基本归平（当前轮全量 + 历史轮≈一句话/步）。

### 验证（全绿）

- `test/test_history_reasoning_condense.py` **16/16**：末句提取四态 / 默认值 / 历史轮投影只留末句 / 存档原文不动 / 开关关回旧行为 / 当前轮全量 / 估算口径一致
- 既有 `test/test_reasoning_condense.py` 13/13 无回归
- Playwright 真页面（9000）：设置页复选框存在、文案正确、**默认勾选**、控制台 0 报错
- `dict.json` 858 条校验通过（新开关中英双语条目）

### 注意事项

- 改的是引擎层（session.py/llm_client.py/config.py 已 `/restart` 生效）；设置页复选框静态热更新——**旧进程还不认识该键时拨动+保存不生效**，重启后正常
- 重启后首轮投影会略慢（全部历史轮按新形态重渲染 + 缓存重建），之后进入常态慢增长曲线
- 子 Agent 走同一投影路径，**无需单独配置**
- 与[分档投影](#steps-分档模式确定性阶梯2026-10-10-用户提案-commit-ed6ab2d2026-10-13-触发口径改字符数)的 `rcap` 关系：开关开时 `_hist_reasoning` **先走末句、rcap 不生效**；关时回落到 rcap 阶梯。两者不是叠加关系

## reasoning 入表 render_chars.db：events 剥离 + 查表回填，session load 提速 2.12x（2026-12，commit 2113295）

**职责与动机**：长会话（aa 54MB / 2588 轮）的 reasoning 内联在 `events.jsonl`，`Session.load` 回放慢（13.27s）且 reasoning 体积膨胀快。把 reasoning 从 events **剥离进 SQLite 旁车表**、load 时**查表回填**——投影逐字节不变，但 load 提速 **2.12x**、events 大幅瘦身。与 [历史轮 reasoning 瘦身](#历史轮-reasoning-瘦身condense_history_reasoning默认开2026-12-06用户裁定) 是两道不同的闸：**那道治投影膨胀（存档原文完整），这道治存档/load 膨胀（存档改形态、load 回填保证投影一致）**。

**库与表**：`_rsn_db` 复用 [渲染字符缓存](#steps-分档模式确定性阶梯2026-10-10-用户提案-commit-ed6ab2d2026-10-13-触发口径改字符数) 的 `sessions/render_chars.db`（**WAL 同库共享**），新建 `step_rsn` / `turn_rsn` 两表。同库后来还收了 `toollog` 表（工具详情迁出 JSONL，见 [toollog · 入表](../features/toollog.md)）——**该库现承载四类数据，删/坏连带丢工具详情与 reasoning**。

**写侧（src/session.py）**：
- `add_step` / `finish_turn` 写表 + 剥离事件内联 reasoning：事件里只留 `rsn`/`arsn` 标记 + `rsn_k`/`arsn_k` 键 + tail 预计算
- 写表失败自动降级回内联形态——**不丢数据**

**读侧（src/session.py）**：
- `_replay_events` 回放时记录瞬时键；`Session.load` 汇合后 `_fill_reasoning_from_db` **分块 500 批量回填**
- 旧档双轨兼容（内联 + 查表）；支持跨目录分支基底查表（`_rsn_extra_roots`）；no-such-table 静默降级
- 回填 miss：留空 + warning，不阻塞 load（与存档坏行同级容忍）
- `_rsn_k`/`_arsn_k` 回填后从 `__dict__` 弹出，避免外部序列化带出

**迁移脚本（tools/backfill_reasoning_db.py）**：存量 events 补录进表；幂等 `INSERT OR REPLACE`；**不重写 events.jsonl**；支持 `--dry-run` / `--session`。

**验证（2026-12-06 施工轮）**：
- 静态：3 文件 py_diag 无诊断、py_compile RC=0
- 测试：`test_reasoning_db` **25/25**、`test_history_reasoning_condense` 16/16、`test_reasoning_condense` 13/13 全绿
- 真实 aa 隔离 load（54MB events，临时 workspace，未碰生产）：**13.27s → 6.27s（2.12x，省 7.0s）**；events 54.0 → 9.7 MB；入表 step=20679 / turn=1755
- 抽首/中/尾 3 轮：reasoning / answer_reasoning / `_hist_reasoning` 投影输出**逐字节一致**

**注意事项 / 遗留**：
- **存量会话不自动获益**：旧档 events 仍内联 reasoning，需人工补录 `python tools/backfill_reasoning_db.py <sessions_root>`；旧档本体不重写、体积仍大（施工牌红线：不重写 events）——**只有新写入轮才走剥离路径**。是否对生产 aa 跑迁移 + 重写 events 待主 Agent/用户决策
- 回填 miss 容忍是设计预期，不是故障
- 引擎层改动，`/restart` 生效；相关文件 `src/session.py`、`tools/backfill_reasoning_db.py`、`test/test_reasoning_db.py`

## 后记：旧档缺表补建——first-wins 缓存吞掉 create=True 建表分支（2026-12-16，.106 实锤，commit be0d1f3）

**现象**：.106 机器旧存档会话日志持续报 `reasoning 入表失败（step_rsn/b-723）：no such table: step_rsn`，直到重启不愈。

**根因（比「缺建表逻辑」更深一层）**：`_rsn_db` 本有 `CREATE TABLE IF NOT EXISTS step_rsn/turn_rsn` 建表分支，但只在**首次开连接且 `create=True`** 时执行；而连接缓存是 **first-wins**：

1. `Session.load` 回填路径 `_fill_reasoning_from_db` **先**以 `create=False` 开连接入缓存（读路径不建表，语义本身没错）；
2. 旧档 `render_chars.db` 只有 `render_chars` 表（2026-12-06 入表之前的形态），无 `step_rsn`/`turn_rsn`；
3. 之后写路径 `_rsn_put` 调 `_rsn_db()`（`create=True`）**命中无表缓存直接返回**——建表分支永远走不到，缓存也永不修正；
4. 每次写入报 no such table，报到重启为止。

**修复**：把 `create=True` 语义从**开关**改为**需求**——已缓存连接若缺表（`sqlite_master` 探测 `step_rsn`/`turn_rsn`，一次），补建之：幂等 `IF NOT EXISTS`，表齐全时只多一次轻量探测；补建后记 `key+":tables"` 旗标防重复探测。

**验证**：
- `test_reasoning_db.py` 新增第 9 节精确复现 .106 场景（旧档库 → `create=False` 缓存 → 写路径补建 + 幂等），**29/29 过**；
- 邻域回归：`test_toollog_db` 42/42、`test_history_reasoning_condense` 16/16；
- 施工插曲：首版探测写了 `conn.fetchall()`——`sqlite3.Connection` 无 `fetchall`（须先取 cursor），AttributeError 被 `except: pass` 吞掉致补建静默失效，测试当场抓出修正。又是「静默吞」老熟人。

**生效与补救**：修复只影响**新写入**；已丢的入表失败条目 reasoning 仍在 events 原文（数据未丢），可跑 `tools/backfill_reasoning_db.py` 补录或不管（读路径有内联兜底）。升级：`pip install -U agt-agent` 或 git pull 后重启实例。

**关联**：[reasoning 入表章节](#reasoning-入表-render_charsdb) · [toollog 同款库](../features/toollog.md) · 相关文件 `src/session.py`（`_rsn_db`/`_rsn_put`）、`test/test_reasoning_db.py`

## 后记：reasoning/toollog 惰性查表——内存驻留瘦身，aa 实测 rss 454→206MB（2026-12-09，commit cb88d49，施工牌 p_47ca9aa8）

入表两连（reasoning `2113295` / toollog `9954695`）解决了**冷读耗时**，但 load 后全量回填/预载又把整库读进**内存驻留**——aa 2608 轮会话 load 后 rss 454MB（reasoning 驻留 30.6M 字符 + toollog 29512 条/74.3M 字符）。本步把「load 即全量」改成「**近期轮全文、历史轮只存 tail 标记、按需查表展开**」。

**reasoning 惰性化（src/session.py）**：

- `_fill_reasoning_from_db` **分段回填**：最近 recent_window 轮填全文；更早轮只填 db 预计算的 `tail` + `_rsn_lazy` 标记
- **旧档内联 reasoning 同口径收编**：按 backfill 同口径重算键查表，命中换 tail、miss 保留内联
- `_hist_reasoning` 加 `obj` 参数——惰性对象**原样返回 tail**（五个投影落点全接线；与[历史轮瘦身](#历史轮-reasoning-瘦身condense_history_reasoning默认开2026-12-06用户裁定)的「非当前轮只留末句」裁定同口径）
- `_rsn_expand`：recall 按需查表展开全文 + write_back——`recall_turn(contains_reasoning=True)` 模型侧展开后投影逐字节不变
- `_shape_weight_tables` 的 `_rz` 估算惰性感知；result 长度改**批量查询**
- 未动 llm_client.py（直接复用 `condense_to_last_sentence`）

**toollog 惰性化（src/toollog.py）**：只预载近期轮引用的 call_id（`_recent_call_ids` 助手，load 集成）+ counter 全表单列扫描；`get/view` miss → 主键查 db → LRU 1000。细节见 [toollog · 惰性章](../features/toollog.md)。

**实测（隔离 load aa 2608 轮，HEAD 副本=改前对照，同脚本同数据）**：

| 指标 | 改前 | 改后 | 变化 |
|---|---|---|---|
| rss | 454MB | **206MB** | **-248MB** |
| load 耗时 | 2.02s | 1.64s | -19% |
| reasoning 驻留 | 30.62M 字符 | 1.13M（惰性 step=20625/turn=1749） | -96% |
| toollog 驻留 | 29512 条/74.34M 字符 | 43 条/0.10M | -99.9% |
| 投影一致性 | — | 首/中/尾轮（近期全文/历史 tail） | 逐字节一致 ✅ |

**验证**：新增 `test/test_lazy_memory.py` 35 项（分段回填/投影一致性/recall 展开/toollog 预载+miss 查表+LRU 逐出/无表降级/tail 空兜底/jsonl 模式不受影响/内联惰性化命中与 miss）；reasoning_db 25 + toollog_db 42 + condense 16 + 十余套回归全绿。（test_context_panic / test_agent_meta_persistence 两失败经 HEAD 副本对照实锤为既有失败，非本次引入。）

**三个口径变化（预期降级，非 bug）**：

1. **webui 历史气泡显示 tail**：`to_history/to_history_full` 不展开（防前端轮询拉全文回内存）；模型侧 recall 展开不受影响
2. **施工投影缓冲（_constr_rebuild）**：重建覆盖历史轮时 reasoning 渲染 tail 而非全文——byte-stable 语义不变，重建内容与改造前不同
3. **`list_tool_logs` / search 可见范围** = 预载集 + LRU 热条目（深处条目搜不到属预期）

**遗留**：db miss 容忍是设计预期——aa 实测 step miss 212/20875、turn miss 19/1772（未被 backfill 覆盖的旧档），保留内联/留空，可重跑 `tools/backfill_reasoning_db.py` 补齐。引擎层改动，`/restart` 生效。

**状态**：已推送 origin/main（cb88d49，2026-12-09），**在 v0.35.23 tag 之后**——尚未随版发布。相关文件：`src/session.py`、`src/toollog.py`、`test/test_lazy_memory.py`。

## 手动切模型 → 投影全量重刷：invalidate_projection（2026-09-30，用户提案，commit ce8ed57）

**提案原话**：手动换模型时，「按照 event.jsonl 和该 provider 的 profile 条件把投影按照新规则整个重新刷一遍」。

**实现**（session.py `invalidate_projection(reason)`）：投影真相源本就是内存 turns/steps（events.jsonl 的回放态），历史轮「可变部分」全在几层惰性/冻结缓存里——**清空缓存，下次 messages_for_llm 自然按新 profile 全量重定型**。等效于按 events 重放，但零 IO。四类惰性态一次失效：

| 惰性态 | 为什么必须清 |
|---|---|
| `_system_ledger` 置 dirty | 旧模型的 append 形态（system 段 append-not-replace，见下文专章）不再延续到新端点——下次投影归一化收敛。切模型必然断 provider 前缀缓存 → 断点处归一化**零额外成本**（与毕业/折叠同哲学） |
| `_frozen_renders` 冻结轮渲染 | key=turn_idx **不含模型**——冻结块按旧模型 vision 定型（image_url/文字占位），不清则切到非视觉模型后冻结档照发图片（vision 400 在冻结档复发） |
| `_constr_buf` / `_constr_stream` 施工定型 msgs | 同按旧 vision 定型——清空后 `_constr_sync`/`_constr_rebuild` 按 turns/steps 重新定型回填 |
| `_proj_stats` 段统计 | /context 分段口径按新投影重记 |

**接线**（agent.py `switch_model`）：仅 `_user_initiated=True`（WebUI 下拉框 / `/model` 命令）联动调用；**回退路径的自动切换不触发**（轮中频繁切不重刷）。此前的窗口/衰减/detail_base 同步逻辑保留——一次切换五项全同步。

**验证**：五态全失效（dirty/frozen/buf/stream/stats）、重复调用容错、switch_model(user=True) 联动 + vision 位随新 profile 变化。

### 后记：非阻塞拿锁——SOS 切模型撞后台重定型的跨线程死锁（2026-11-08，20048 worker 卡 38min 实锤）

#### 后记：非阻塞拿锁——SOS 切模型撞后台重定型的跨线程死锁（2026-11-08，20048 worker 卡 38min 实锤）

**症状**：20048 worker 卡 38min——SOS 并行段 LLM 失败回退 `_advance` 切模型 → `switch_model` → `_on_model_switch` → `invalidate_projection` 阻塞等 `_proj_lock`；而锁正被 `_proj_rebuild_thread` 持有跑 `apply_simple_tiering`（后台重定型，async_rebuild 2026-10-12 引入的持锁路径）。**跨线程环**：持锁者等 executor、executor 任务等锁——曾冻结 worker / SOS×3 / 重定型五个线程。

**修复**（session.py）：`_proj_lock.acquire(blocking=False)`——锁被占时**不阻塞等待，降级为置待办标记**：`mark_system_dirty`（无锁安全）+ `_proj_rebuild_needed=True`，由下次装配兜底消化；warning 日志「降级（_proj_lock 被占——重定型/装配进行中）」。

**代价口径**：锁被占时唯一持有者就是重定型/装配链自己——此路径 = SOS 回退切模型 × 恰逢后台重定型的双重罕见场景，重刷延迟到下次装配可接受。

**关联**：[保命阀 panic 跟随模型卡片](#保命阀-panic-跟随模型卡片三层链settings-显式--卡片--卡片窗口2、2026-11-10用户裁定commit-56ce04f)（同批 panic 链）· [agent_watchdog](../features/agent-watchdog.md)（本案属「锁死锁」类非工具卡点——正是巡检兜底的场景类型）。

## 重启后首次请求 → profile 指纹分流重刷（2026-09-30·二，用户提案，commit b245364）

**提案原话**：「重启以后的第一次请求也按照当前 profile 整个重刷一遍吧」——补上投影重定型的第三个时机，与手动切模型重刷对称。

**为什么不能无脑重刷**：同模型重启必须延续端点缓存——账本（last_text 快照）随存档持久化，重启后新渲染 == last_text → 前缀逐字节一致 → 缓存 TTL 内命中（508 轮专门做的持久化优化的前提；无脑全刷会退回 t506 式 12.7% 命中的事故）。所以用**指纹分流**：

- **指纹**（session.py `_profile_fingerprint()`）：~~`模型名|vision位|有效上下文窗口` 三元拼接~~ → **2026-12-06 起只由投影参数构成 `vision位|有效上下文窗口`（模型名已去，见下方后记）**——指纹只回答「投影行为是否相同」，与卡片叫啥无关；构成项即投影形态的全部决定项（vision 门控图片投影 / per-provider 窗口与衰减）。
- **save**：`profile_fp` 落 meta.json 顶层（与 system_ledger 同层，绕开 extra_state 全量替换——账本的落盘姿势）。
- **load**（session.py 存档恢复处）：对比存档指纹 vs 当前指纹——比对统一走 `_fp_matches`（右对齐比末段：旧三段指纹与新两元指纹**末两段相同即同 profile**，升级不白刷账本）：
  - **不一致**（重启期间换过模型/能力位/窗口变）→ 账本置 dirty，下次投影归一化收敛；冻结渲染/施工缓冲/段统计本就是内存态、重启后为空 → 首次投影自动按新 profile 全量重算。**首次请求即当前 profile 全量定型**。
  - **一致**（同 profile 重启）→ 账本延续，byte-stable → 缓存命中 ✓。
  - 旧存档无 `profile_fp` 键 → 保守延续，不误伤存量会话。

**重启后各惰性态归宿**（全链核查）：`_frozen_renders` / `_constr_buf|_stream` / `_proj_stats` 均为内存态，重启自动空 → 首次投影免决策重算；**账本是唯一随存档恢复的惰性态** → 唯一需要指纹决策的。`invalidate_projection` docstring 同步补了重启路径的交叉引用。

**验证**：五场景全绿——save 落盘指纹 / 同 profile 重启账本延续 / 模型·vision 位变 dirty / 窗口变 dirty / 旧存档无指纹不误伤。`/restart` 一次生效。

**语义总结**：「投影形态 = 当前 profile 的完整重定型」三时机齐备——手动切模型（无条件重刷，commit ce8ed57）/ 重启异 profile（指纹分流重刷，本节）/ 重启同 profile（延续缓存命中，不浪费）。

### 后记：指纹去名 + 跨 provider 同参建档复用（2026-12-06，用户裁定，commit 428fc38）

**用户裁定原话**：「我觉得可以把模型名称可以去掉，只要各参数相同就可以认为指纹相同，这样参数相同只有名称不同的模型就不用算好几份了」——多个卡片指向同一后端/同窗口时投影行为本来就一致，不该各算一份**档位建档**（`tier_<provider>.json` 里含 sos 边界、est 锚点——各算一份意味着换一次卡片白跑一遍归档探测，且两份的 SOS 覆盖轮次还会不一样）。

**改动（四处消费点全同步）**：

| # | 位置 | 改动 |
|---|---|---|
| ① | `Session._profile_fingerprint()` | 三元 `name\|vision\|window` → **两元 `vision\|window`**（纯投影参数）；docstring 写明「指纹只回答『投影行为是否相同』，与卡片叫啥无关」 |
| ② | `Session._fp_matches(fp, now)` | **新增**兼容比对——右对齐比末段：旧存档 `name\|vision\|window` 与新档 `vision\|window` 末两段相同即匹配（升级/重启不白刷账本、不白丢建档） |
| ③ | `Session._decide_switch_shape(name)` | 当前 provider 无建档或指纹不符时**扫 sibling `tier_*.json`** 找指纹匹配的兄弟建档直接采用（日志「跨 provider 同参建档采用」）——不必重算；过滤三条：跳过**同名**、跳过**源 provider 曾超窗拒收**的（形态不可信）、est 仍按当前窗口重算校验（超窗照拒） |
| ④ | `agent._on_model_switch` | `old_fp` 内联合成同步去掉 `prev_name`——旧 provider flush 落盘的建档写的就是两元指纹，与 Session 侧口径一致 |

**est 锚点随建档走（有意为之）**：复用兄弟建档会连带源模型的实测 token/字符比率——只影响 adopt 前的窗口预判精度（真超窗由请求层 `_window_exceeded` 兜底并记名强制重算），目标模型跑过一轮后锚点按自己的实测刷新覆盖。~~增量换算同样吃源模型比率~~ → **同日后记二补上了精度修正**：`fp_ratio` 表按 (指纹, 模型) 存各模型实测 cpt，预判时增量用当前模型比率折算（存量仍用源锚）——见下方子节。

**与前端两块无关**：WebUI 切卡片仍走「手动切模型 → 无条件全量重刷」（`invalidate_projection`，本节上文）——去名省的是**档位建档**的重复计算，不改变切模型必然重定型这条语义。

**验证**：新增 `test/test_profile_fp_share.py` **14/14**（指纹形态不含模型名 / `_fp_matches` 旧格式兼容 / 跨 provider 复用 / 参数不同不复用 / 源超窗拒收不复用 / est 超窗仍拒 / meta 旧格式指纹 load 不置 dirty）；回归 `test/test_tier_shape_split.py` **11 passed**——顺带修掉一处**陈旧断言**（原断言捕获 `_emit("已采用")`，但 2026-11-12 起该路径改走 `_LOG.info`，改 caplog 断言）；recalc 分支用例改用**不同窗口**的 provider 才能验证「重算」路径（同参的现在会被复用——这正是新语义）。py_diag 无诊断。

**关联**：建档文件仍是 per-provider，只是**查找范围扩到同指纹兄弟**——对断点诊断的影响（切同参卡片不再换 SOS 覆盖轮次）见 [显式缓存断点 · SOS 摘要覆盖轮次倒退诊断](explicit-cache-breakpoints.md)。

### 后记二：指纹×模型 token/char 系数表——跨卡复用时 est 预判精度修正（2026-12-06 同日收官，commit 0b3a184，用户提案）

**用户提案原话**：「我感觉确实可以存一份该指纹下各模型的 token/char 系数用于预判时的精度修正」——直指上一节「est 锚点随建档走」留下的已知缺口：跨 provider 同参复用兄弟建档时，**存量 token 锚点 `est_tokens` 是源模型的**，而增量换算 `(chars_now - est_chars) / cpt` 若沿用源模型建档里的 `lc/lt`，**tokenizer 不同的模型比率本就不同**（同一串字符，字符量近似、token 量不等），预判必然偏。

**表结构**（`Session._fp_ratio_conn`，复用 `render_chars.db`，与 reasoning / toollog 同库；建表失败静默降级为 None）：

```sql
CREATE TABLE IF NOT EXISTS fp_ratio
  (fp TEXT, model TEXT, cpt REAL, ts INTEGER, PRIMARY KEY(fp, model))
```

键 =（**投影指纹**，**模型名**）——与上一节的去名指纹互补：指纹管「投影形态/建档共享」，模型名管「tokenizer 换算比率各算各的」。

**三处改动（src/session.py）**：

| # | 位置 | 语义 |
|---|---|---|
| ① | `_fp_ratio_put(cpt)`，`observe_llm_usage` 校准 EMA 之后调用 | 每步实测后 UPSERT 当前 (指纹, 模型) 的 `cpt`；异常 try/except 吞掉（表坏不影响主链路） |
| ② | `_fp_ratio_get()` | 查当前 (指纹, 模型)；无记录/越界（限 1.0~8.0 合理域）/异常 → `None`，调用方回退 |
| ③ | `_est_shape_tokens(shape)` | `cpt = own_cpt or 源建档 lc/lt` —— **锚点路径与 chars 兜底路径都优先 own_cpt** |

**关键取舍：只修正增量，不动存量**

```
est = 源模型实测存量 est_tokens + (chars_now − est_chars) / cpt
                              └── 分母用当前模型实测 cpt（无记录才回退源模型 lc/lt）
```

存量继续用源模型的**实测 token 锚点**（同一批字符的 token 数确实测自源模型，换成按 cpt 反推会引入系统偏差），只让**新增那部分字符**按当前模型自己的比率折算——这正是「精度修正」而非「全量重估」。无记录时行为与改动前**逐字节一致**（零破坏）。

顺带修掉一处隐性污染：chars 兜底路径原用全局 `self._chars_per_token`（**跨模型共享、会被其它模型的 observe 覆盖**），现改为 `own_cpt or 全局`。

**测试抓到的语义边界**：跨 provider 复用发生在**当前会话目录的 sibling 扫描**（`_find_sibling_shape` 扫 `session_dir` 下的 `tier_*.json`），不是全局注册表。`test_profile_fp_share.py` 第 9 组最初给 A/B 各建独立 tmp 目录 → sibling 扫不到、复用不成立而失败；改成共享同一 `session_dir`（模拟同会话切卡片）后通过。**会话隔离下换卡片 = 新 session_dir = 不共享建档**，这是设计边界不是 bug。

**验证（全绿，随 commit 0b3a184 推送）**：`test_profile_fp_share.py` 扩到 **20/20**（新增第 8 组：observe 写入表 → est 走 own_cpt 修正 → 无记录回退锚点比率 → B 模型跑轮后切自己 cpt；第 9 组：跨 provider 复用 + 系数表联动不阻断 adopt）；回归 `test_tier_shape_split` **11 passed**、`test_cache_boundaries` **44/44**、`test_explicit_prompt_cache` **23/23**、`test_history_reasoning_condense` **16/16**；py_diag 无诊断。

**生效**：需 `/restart`（表首用自动建）。之后同参不同名模型共享建档，且 est 预判按各模型自己的实测比率折算增量。

**关联**：本表随 `render_chars.db` 五表体系（见 [render_chars.db 的架构边界](#render_charsdb-的架构边界db加载格式内存查询存储2026-12-06)）；跨卡切换对断点/SOS 覆盖轮次的影响见 [显式缓存断点 · SOS 摘要覆盖轮次倒退诊断](explicit-cache-breakpoints.md)。

## recent-file 跟屁虫快照：注入三版演进 + rf 免疫收拢单源 + 源头收缩（2026-08-29，dd7fd81 + 39e7115 + 348adfc + 983c417 + 22eaa04）

**机制是什么**：react 每步工具调用读写 repo 文件时，把文件快照记进 `step.file_snapshots`（call_id → {path, version, structure, content…}），投影装配时以 `<recent-file file='…' version='…'>` 块注入——让模型看到自己「刚操作的是什么版本的文件」，同文件连续操作不必反复 read（跟屁虫语义）。

**注入位置三版演进（2026-08-29 当天走完一个螺旋）**：v1 每步逐 call 注入（重复放大）→ v2 轮尾去重独立消息（唯一性有了、因果位置丢了）→ **v3 终版：按 call_id 命中，快照附加在【该文件最新一次改它的那次 tool_call 的 result content】尾部——位置与唯一性兼得**（见下方修复三；修复一/二为中间态，机制语义仍有效）。

### 旧注入的重复放大（用户实测抓到）

用户检查当前 session 最近一次请求负载：`src/llm_client.py` ×4、`src/agent.py` ×2、`src/static/index.html` ×2——同一文件多份不同版本快照并存。

根因两层：

1. **步内逐 call 注入（源头）**：旧 `_steps_to_messages` 每步逐 tool_call 注入 recent-file——连续编辑同一文件的轮里，每步各带一份当时版本快照，一轮累积 N 份
2. **档1 冻结复用（放大器）**：档1 归档轮渲染（base=None 全量路径）也注入 → `_render_turn_frozen` 把含 recent-file 的渲染缓存进 `_frozen_renders`（key = level/fold/base），档1 存续期内每次投影复用，直到毕业顺移才失效重算——上一轮的文件快照跟着档1 轮继续出现在后续投影里

### 修复一：轮尾去重注入（2026-08-29，commit dd7fd81，用户裁定「只有当前轮管，前面的轮都不管」）

- `_steps_to_messages` 步内注入**完全移除**——连带消除冻结放大器：`_frozen_renders` 缓存的是渲染结果，源头不产生、缓存里自然没有；且它本就是内存缓存不落盘，无跨重启残留
- `_seg_msgs_steps` 统一注入：**只在当前轮 steps 尾部**、全轮按文件去重——同文件后写覆盖，每文件只保留【最新一份】快照
- 归档轮/历史段（含档1 的 base=None 全量路径）**一律不注入**
- 顺带修掉 `_seg_msgs_steps` 里 `out.append({...}` 缺右括号的既有语法 bug

六场景验证全过（含档1 归档轮 0 份）。机制自证：编辑 session.py 的轮次，轮尾注入的就是最新版全文一份（旧代码下是两份不同版本并存）。

### 修复二：毕业判阈 rf 免疫（2026-08-29，commit 39e7115，用户裁定）

**问题**：rf 是轮内易变项（同文件后写覆盖、**归档即消失**——下一轮投影里就没了），但它的体积计入实测 prompt_tokens → 大 rf 轮把 over 判真 → 下一轮边界频繁触发毕业（不可逆历史压缩）。裁定：**rf 的体积不该推动毕业**。

**实现（src/session.py）**：

- 新增 `_rf_chars()`：当前轮 rf 按文件去重后的集合（与 `_seg_msgs_steps` 注入集合同款）的总字符数
- 回包触发判定（observe_llm_usage）：`over = (prompt − rf_tok) > win`，其中 `rf_tok = _rf_chars() / max(0.1, _chars_per_token)`——实测 prompt_tokens 刨除 rf 估算后仍超窗才算 over
- **panic 判阈不刨**（`hit_panic = total > panic` 按真实请求体积保命：请求确实超了就必须救——rf 也在真实请求里）

**口径哲学**：与 [估算与校准口径闭环](#估算与校准口径闭环tools-schema-补齐2026-08) 同族——判阈分子应反映「归档后真实留存的历史体积」。schema 是请求级固定项要加进来，rf 是轮内易变项要刨出去：方向相反、原则同一。

### 修复三（终版设计）：快照挂进「改它的那次工具调用」result content（2026-08-29，commit 348adfc，用户设计）

**动机**：修复一的轮尾注入保住了唯一性，但快照变成轮尾一条独立消息——模型看不出「哪次调用改的它」，因果位置丢了。用户裁定改回【挂在工具调用结果上】+ 投影时命中式去重：**内存维护 filename → 最新改它的 tool_call 映射，渲染 role:tool 时按 call_id 命中，把 `<recent-file/>` 块附加在该次工具调用 result content 尾部**。

**实现（src/session.py 四处）**：

- 新增 `_rf_latest_map()`：从当前轮 `_current.steps` 各步的 `file_snapshots` 构建 `filename → {cid, path, version, text}`——同文件多次 edit **后写覆盖**，只有【最新一次改它的 call】进映射（会在投影时命中挂快照）；映射只从 `_current` 构建 → 归档轮/历史段的 call_id 天然不在映射里，「前面的轮不管」零判断开销
- `_seg_msgs_steps` 构建映射传入 `_steps_to_messages`（签名增 `rf_map: dict = None`）；归档轮/历史段不传——call_id 不在映射里自然不命中
- `_steps_to_messages` 内建 `_rf_hit = {m["cid"]: m for m in (rf_map or {}).values()}`（call_id → 快照，O(1) 索引）
- 渲染循环：content 走完 cap_full/summarize + 图片投影后，`tc.call_id` 命中 → content 尾部追加 `<recent-file file version>全文</recent-file>`

**四场景验证全过**：同文件两次 edit 仅最新 call（c3）带 rf、旧 c1 不带 ✓；另一文件正常挂 ✓；独立 system rf 消息 0 条 ✓；归档轮零注入 ✓。机制自证：编辑 session.py 的轮次，session.py 全文快照就挂在本轮最后一次 edit 的工具结果后面。

**口径连带**：修复二的 `_rf_chars()` 判阈刨除集合终版起与 `_rf_latest_map` 同源（同文件留最新一份口径不变，毕业判阈 rf 免疫语义不变）。

### 修复四：估算剥离 `_rf_stripped`——rf 免疫扩展到毕业/保命阀，四层口径收拢单源（2026-08-29，commit 983c417，用户设计）

**背景**：修复三把快照挂进 tool result content 后，rf 体积成了真实投影的一部分，但两处估算分子没跟上——①毕业升档/折叠判阈（`_plan_fold` 的 cur_est）含 rf 块：大 rf 轮会推动升档/折叠这类**不可逆历史压缩**，panic 轮内路径调 `_plan_fold` 时（cur_est 含 rf）尤其过激；②保命阀应急估算（`_history_tiered_msgs` 的 rest）同理。用户裁定：rf 是轮内易变项（归档即消失），**它的体积不该推动升档/折叠**——修复二的判阈刨除逻辑要跟着注入机制一起改：从当前轮所有 role:tool 区按 rf_map 找命中，把多出来的估算量去掉。

**实现（src/session.py）**：

- `_RE_RF_BLOCK` 模块级正则 `\n<recent-file[\s\S]*?</recent-file>`：剥离与量体积共用
- `_rf_stripped(msgs)`：返回剥除 rf 块的消息副本（**不动原消息**——投影产物不可变）。两处消费：`_plan_fold` 的 cur_est（毕业升档/折叠估算）、`_history_tiered_msgs` 的 rest（保命阀应急估算，循环外算一次）
- `_rf_in_msgs(msgs)`：诊断口径——msgs 中实际附加的 rf 块总字符数

**判定口径（用户设计；content 子串版中间态被推翻）**：第一版按 content 子串检测（`"<recent-file" in c`）——「按实际附加了多少算」的思路没错（full/字符串等附加条件都已体现在渲染产物里，直接量最准），但用户裁定改为**按 `tool_call_id ∈ rf_map 命中集合` 判定**：与附加时的命中条件同源——**附加按 cid 命中，剥离也按 cid，因果一致不漂移，不做 content 子串检测**。防御两处：sub 对无块 content 是 no-op；多模态 list content 由 isinstance 天然跳过。

**rf 四层口径收拢 `_rf_latest_map` 单一真相源（同源映射，永不漂移）**：

| 层 | 消费点 | 口径 |
|---|---|---|
| 附加（投影） | `_steps_to_messages` 的 `_rf_hit`（rf_map 仅当前轮传入） | cid 命中 → `<recent-file/>` 挂该次 tool result content 尾部 |
| 判阈刨除（over 判定） | `observe_llm_usage`：`over = (prompt − rf_tok) > win`（`_rf_chars()` = 映射 text 总量） | **panic 判阈不刨**（按真实请求体积保命） |
| 估算剥离 | `_rf_stripped`（毕业 cur_est + 保命阀 rest） | 先剥块再进 `_estimate_tokens`——估算分子反映「归档后真实留存体积」 |
| 诊断 | `_rf_in_msgs` | 量实际附加的块总字符（验证用） |

**验证**：c1 挂 / c2 不挂回归 ✓；剥离差值闭环 12,514 tok ✓；无 rf 轮零影响 ✓。与 [估算与校准口径闭环](#估算与校准口径闭环tools-schema-补齐2026-08) 同族口径哲学：schema 是请求级固定项要**加进**估算分子，rf 是轮内易变项要**刨出去**——方向相反、原则同一。需 `/restart` 生效；攒批待发 0.22.2。

### 修复五：读工具移出 `_FILE_SNAP_TOOLS`——rf 只跟写操作，源头收缩（2026-08-29，commit 22eaa04，用户裁定）

**背景**：用户问「grep 是不是也会挂 recent-file？grep 要不就算了吧」——排查确认**在列**：收集侧白名单 `_FILE_SNAP_TOOLS`（src/agent.py，step 完成后收全文速照进 `file_snapshots` 的**源头**）此前 10 工具，三个读工具全在。用户直觉（grep 不配）成立且可推广——三个读工具各自不配的理由不同：

| 读工具 | 为什么不该配 rf |
|---|---|
| `read_file` | result **本身已是全文**——再挂 rf = 投影里同一内容出现两份 |
| `grep` | result 只含命中片段——grep 一个 2000 行文件，80K 字符全文速照纯膨胀（用户点名的那个） |
| `find_function` | 同 grep（返回函数体片段） |

**修复（src/agent.py 一处，源头层）**：`_FILE_SNAP_TOOLS` 10 → **7**，只留【写】工具 + 黑盒执行器——`edit`/`insert`/`delete`/`move`/`write_file` + `run_python`/`run_script`（黑盒可能写文件，快照仍必要）；排除理由写进集合上方注释（防后人再加回去）。

**写语义零损失**：`read_file(a.py) → edit(a.py)` 场景里 edit 自己在集合内，rf_map 仍挂【最新一次改它的 call】（edit）——「编辑连续性」设计意图完整保留。rf 语义至此收敛为一句话：**只有写过的文件才配拥有全文跟屁虫**——这也是投影膨胀治理系列（修复一~四）的收尾漏洞：此前修过「同文件重复注入」，这次补上「读工具也挂全文」。

**口径注**：本节开头「每步工具调用**读写** repo 文件时」即修复五前的旧口径（收集侧此后只看写工具 + 黑盒执行器）；注入侧四层口径（修复三/四：rf_map 命中附加 / 判阈刨除 / 估算剥离 / 诊断）**零改动**——`file_snapshots` 只是少收三类读工具的条目，映射/命中/剥离机制原样。需 `/restart` 生效；攒批待发 0.22.2。

**补遗（2026-09-13，kv_cache_claim 竞态修复轮顺带抓到）**：`replace_lines` 补进白名单（7→8）——它是按行替换的**写操作**却不在集合内，rf 快照对它改的文件显示**旧版**（调试轮 edge 区可见滞后快照）。写工具全家至此在列；机制零改动（映射/命中/剥离原样）。

### 修复六：超大文件跳过——RF_MAX_CHARS=100K 上限（2026-08-31，commit 2c71e9a，用户裁定）

**背景（用户裁定 2026-08-31：「recent-file 确实有可能会很大，容易让近期缓存上蹿下跳的……文件尺寸超过 100K 的跳过」）**：rf 的设计初衷是省 read（跟屁虫全文），但**超大文件全文注入 = 单步前缀稀释**——巨型文件一次进投影就是当步全 miss：index.html 130K 实测把命中率从 99% 打到 81%（当步 +46K tok 全 miss）。

**实现（src/session.py 三处，commit 2c71e9a）**：

1. 常量 `RF_MAX_CHARS = 100_000`——单文件上限，一处可调
2. `_rf_latest_map`：构建映射时 text 超限的条目 **text 置空 + skip 标记（记字符数）**——cid 仍进映射、仍会命中（模型看得到提示），只是不携带全文
3. 挂载点渲染：skip 条目挂**一行自闭合提示**而非全文——形如 `<recent-file file='index.html' skipped='too-large …——已修改，需要时 read_file 查看当前内容'/>`

**自闭合形式的口径红利（四层口径零改动自动一致）**：

| 层 | 为什么不受影响 |
|---|---|
| 诊断 `_rf_in_msgs` | 提示行不匹配 `_RE_RF_BLOCK`（配对标签正则）——天然不计 |
| 估算剥离 `_rf_stripped` | 同上——天然不剥 |
| 判阈刨除 `_rf_chars` | 按映射 text 计（已置空）→ 计 0 |
| 附加挂载 | skip 分支单独渲染提示行，小文件全文路径不变 |

**验证四项全过**：120K 大文件 → skip 标记 + 提示行（全文不出现）；5K 小文件 → 照常全文挂载；`_rf_chars` 只计小文件（修复二判阈刨除口径一致）；提示行不误伤剥离与统计。

**语义**：rf 的「省 read」承诺对超大文件降级为「知道改过 + 需要时自己读」——与修复五（读工具不配 rf）同族，都是「全文跟屁虫不划算时收缩」。效果对照：同样 edit index.html（130K），之前是全文注入稀释缓存（99%→81%），之后只有 ~150 字符提示行，命中率不受影响；模型仍知道文件改过，edit 的 old/new diff 本就在结果里。/restart 生效；攒批待发（拟 0.22.5）。

**首次实战（2026-08-31，合入约一小时后）**：同 session 末尾 edit `src/static/index.html`（136K 字符）——正是本修复针对的头号嫌疑文件，rf 全文注入被替换为一行 `skipped='too-large'` 提示，缓存不再被打断。新机制在自己的开发流程里当场生效、改它的那一轮就吃到收益——「省 read 降级为知道改过」的实证闭环。

### 修复七：超大文件结构大纲投影——从「跳过」到「投影结构」（2026-08-31，commit c888876，用户提案迭代）

**用户提案（对修复六的迭代）**：「对 100k 以上的文件不是跳过，而是投影出文件的一个大致结构……主要是各函数的行号结构、markdown 文件的大纲」——用户记得代码里有相关处理逻辑：正是 `real_tools._md_outline`（与 dir_outline / _md_snapshot 同源的 md 标题大纲提取）。

**实现三处（src/session.py，commit c888876）**：

1. **`_rf_outline(path, text)`（新 staticmethod）**：超大文件的结构摘要——`md` → 复用 `real_tools._md_outline`（标题大纲，截 4000 字符）；`py` → `ast.parse` 提取类/函数行号结构（`class X [L1-L2]` / `def y [L3-L4]`，纯标准库、无 LSP 依赖）；其它 → 行数 + 头部 5 行缩略。统一限 60 行（防超大类清单本身膨胀）。
2. **`_rf_latest_map`**：超大条目（>RF_MAX_CHARS）在 text 置空 + skip 标记（修复六）之外新增 `outline` 字段——构建映射时顺手生成，不额外读盘。
3. **挂载点**：skip 条目有 outline → 挂**配对标签** `<recent-file file version note='文件过大（N 字符）——投影结构大纲，全文可 read_file'>` + 大纲内容 + `</recent-file>`；无 outline（提取失败等）回退修复六的一行自闭合提示。

**口径变化（与修复六「自闭合红利」对照）**：修复六的自闭合提示行不匹配 `_RE_RF_BLOCK`（天然不计不剥）；修复七的配对标签**有内容、匹配配对正则——rf 统计（`_rf_in_msgs`）与剥除（`_rf_stripped`）口径正常计入**；判阈刨除 `_rf_chars` 仍按映射 text（已置空 → 计 0）。大纲体积上限（60 行 / 4000 字符）保证其对估算与缓存的影响可控。

**验证（三种真实形态）**：py（120K 假文件）→ 类/函数行号结构 ✓；md（100K）→ 标题大纲（frontmatter / 多级标题 / 行号范围）✓；其它（100K）→ 行数 + 头部 5 行缩略 ✓。

**语义升级**：rf 对超大文件从「知道文件改了但看不到内容」（修复六）升级为「**改了 + 结构全貌**」——函数在哪、行号范围直接可见，需要细节时 read_file 精准段读取。效果实证：本 repo `src/session.py`（147K）——修复六形态是一行 `skipped='too-large'`，本修复后投影完整类/函数行号结构（几十行）。/restart 生效。

### 修复八（第四版·段式化）：快照独立装配段 _seg_msgs_recent_file（2026-09-07，用户提案）

**用户提案（2026-09-07）**：「把 recent-file 改一下吧，不附加在那次工具调用的结果位置了，而是作为一个段走装配逻辑」——结构：

```xml
<recent-file>
<file path="xxx.py" version="a1b2">          ← 小文件：行号化全文（与 read_file 同款宽度自适应）
 1| import os
 2| import abc from xxy.py
</file>
<file path="dd.md" version="c3d4" size="130537">   ← 大文件（>RF_MAX_CHARS=100K）
<overview>
（py=类/函数行号结构 / md=标题大纲——修复七的 outline 语义延续）
</overview>
<content note="文件过大（130,537 字符 > 100,000）——此处省略，需要时 read_file 分段读取"/>
</file>
</recent-file>
```

**实现（src/session.py）**：

- `_DEFAULT_ASSEMBLY_PLAN` 新增 `{"kind": "seg", "name": "recent_file"}`——插在 `steps` 后、`tail` 前（可配位置/开关：声明清单不列它就不投影，标准声明式语义）
- 新段 `_seg_msgs_recent_file()`：构建 `<recent-file>` 包裹的 XML 块——小文件走行号化全文（read_file 同款）；大文件（>RF_MAX_CHARS）`<overview>` 结构大纲（py=ast 类/函数行号、md=标题大纲，修复七的 `_rf_outline` 延续）+ `<content note=…/>` 省略提示；同文件多次 edit 只带最新一份
- `_steps_to_messages` **移除内嵌**：`rf_map` 参数、`_rf_hit` 命中索引、content 尾部追加逻辑整体删除——tool result 不再携带快照（`_seg_msgs_steps` docstring 同步更新）
- `_walk_plan` walk 清单 `recent_file` 段 → 与 `tail` 同桶 merge（区3 收集桶）→ `<system-reminder>` 统一包裹并入末条 content 末尾（末条 assistant / 空 → 回退独立 user 消息兜底不变）
- **估算口径不变**：rest 的 `ltm + user_message + steps + tail` 不含 recent_file——rf 仍是轮内易变项（归档即消失），不该推动升档/折叠等不可逆历史压缩（用户裁定 2026-08-29 延续）；`_rf_stripped` / `_RE_RF_BLOCK` / `_rf_in_msgs` 保留作旧内嵌形态兜底（剥离/诊断口径）
- **清单同步**：播种 `src/assets/main.yml` + 全局 `~/.agt/main.yml`（`steps=reasoning` 后）都加段；**显式声明了 assembly 的子 Agent 不列它就没有**（如 VideoGameTeam 成员要的话需自己加）
- **测试**：新增 `test/test_recent_file_segment.py`（13 断言全过：结构包裹 / `path`+`version` 属性 / 行号宽度自适应 / 大文件 size+overview+content note / 体积可控（<全文一半）/ tool result 不再含 `<recent-file>` / walk_plan 集成并入末条 reminder 桶 / projection_breakdown 单列 / 空映射零噪声 / 同文件多改仅最新）

**缓存收益（为什么比第三版更稳）**：第三版快照挂在中段 tool result content 尾部——快照每步变化会让该 tool result 位置之后的全部消息重算；段式化后快照并入**末条**（本来就在缓存未命中区）——每步快照变化零前缀扰动。`/context` 段落统计出现 `recent_file(改文件快照段)` 单列、投影转储（旁车）里 XML 块直接可见。需 `/restart` 生效。

#### 注入姿势确认：固定 reminder 桶，不受 steps=reasoning 影响（2026-09-07 交互确认）

用户问：「recent-file 放在 steps 后面是和配置的其它尾部段一起被 system-reminder 包裹附加在最后一条 message 的 content 上的对吧？」——**对，且固定**：

- **同桶 merge 到末条**：`_walk_plan` 里 `recent_file` 段与 `tail` 同走 `tail_merge_text` 桶（源码注释「与 tail 同桶——`<recent-file>` 块并入 tail_merge_text（装配后统一 `<system-reminder>` 包裹并入末条 content）」）——**不额外创建 message**，正是三区 merge 语义（末条本来就在缓存未命中区，快照每步变化零前缀扰动）
- **不因 `steps=reasoning` 改变姿势**：`steps=reasoning` 只影响 steps 后【动作项】（text/file/func 等按各自 pose 分桶，见 [粒度演进](#粒度演进steps-全局--逐动作项-pose-双桶2026-09-03commit-24597f3用户提案)）；`recent_file` 固定走 reminder 桶——文件快照是大体积内容，塞进 `reasoning_content` 思考链不合适
- 清单顺序：`steps` 后、`tail` 前（`_DEFAULT_ASSEMBLY_PLAN` 插位）——reminder 内部靠前

#### 后记：_ASSEMBLY_SEGS 漏加 recent_file——DSL 声明段被静默丢弃（2026-09-10，commit 1c4aaa7）

段式化新增 `recent_file` 段时，只补了**顶层判据**（`_DEFAULT_ASSEMBLY_PLAN` 默认装配序 / `_seg_msgs_recent_file` 构建函数 / 前端 SEG_TYPES 枚举 [agents-admin](../features/agents-admin.md#seg_types-补-recent_file-段枚举段名不再走文本框兜底2026-09-07commit-67c7f57)），**`src/multiagent.py` 的合法段名校验集合 `_ASSEMBLY_SEGS` 漏加**——DSL 解析 `_asm_item_from_str` 把 `recent_file` 当未知段，打 `assembly 含未知段名 'recent_file'` 告警并返回 None **静默丢弃**（显式声明 assembly 的子 Agent 即使清单里写了该段也不投影，只见告警不见段）。与 v0.26.1 修的前端 SEG_TYPES 漏加**同构**（同一新段的两半白名单），v0.26.1 只补了前端那一半。

**发现路径（桌面版端到端验证偶得）**：`logs/desktop.log` 里一行被掩盖的警告——assembly 解析发生在启动装配时，主 Agent 启动日志把这行残坑暴露出来。修复（commit 1c4aaa7）：`_ASSEMBLY_SEGS` 补 `"recent_file"` 一项；单测验证 dict/str 两路径解析全过、无告警。

**教训**：新增装配段时应**三处同查**——前端枚举（agents.html `SEG_TYPES`）+ 后端校验集（`_ASSEMBLY_SEGS`）+ 默认装配序（`_DEFAULT_ASSEMBLY_PLAN`）；前端补白名单时须排查后端同名白名单（各管一端的合法段集合，漏一处 = 静默丢弃，连报错都没有）。

#### 后记二：快照层行号化污染——rf 双前缀 + outline 恒失败（2026-09-13，随施工模式实测抓到）

段式化后 rf 渲染全走 `_seg_msgs_recent_file`（小文件行号化全文），但快照收集层（src/agent.py `_collect_file_snapshots`）存进 `file_snapshots` 的非 md 文件**已是行号化文本**——渲染层再行号化 → `1| 1│` 双前缀；大文件 outline 拿行号化文本 `ast.parse` → 恒 IndentationError（`session.py` 结构提取一直失败的根因，t789 投影实证）。修复（随施工模式收官 `f375483`）：**快照存原文、行号化归展示层**——数据层存事实（原文+版本），渲染姿势归投影层。详见 [施工模式 · 顺带修复](#顺带修复同轮实测抓到)。

#### 后记三：越界文件快照不炸轮——relative_to ValueError 双层容错（2026-09-29，v0.30.10，50052 实锤）

50052 实锤：write_file 写 workspace 外文件（漏传 remote_instance_id，审批放行）→ 步骤收尾 `_collect_file_snapshots` 对越界文件 `relative_to(WORKSPACE)` 抛 ValueError → 异常逃出 → **整轮中断**。工具本体与审批层都接住了，炸的是快照采集层——它对「审批放行的越界文件」零防御。

双层修复（agent.py）：
- **内层**：`relative_to` 失败（越界）→ 改记**绝对路径**（workspace 外文件照常拍快照，语义合理）；单文件读取失败（编码/权限/被删）→ try/except 跳过
- **外层**：两处调用点整体 try → 失败则 `file_snapshots={}` + warn 事件（「recent-file 快照失败（已跳过）」）——快照失败**绝不炸轮**

同轮配套：越界放行提示并入工具结果（见[工具执行审批](../features/tool-approval.md)），模型当步可见漏传；路由侧见[粘性路由](multi-instance.md)。

> **后记（2026-10-16，越界改需审批后回看）**：本例「审批放行」是旧口径（opt-in / 静默放行）下的行为；越界访问 2026-10-16 起**默认 fail-closed 需审批**（file_outside 独立通道，见 [工具执行审批 · 越界放行默认改需审批](../features/tool-approval.md)），且 `_collect_file_snapshots` 改 `_resolve_quiet` + **只拍 `_approved_paths` 内的越界文件**——「拒绝的文件经快照侧信道进投影」已不可能，relative_to 双层容错退居纯兜底。

## 折叠摘要 tail 优先级（recap → answer 代码摘要 → 中断标注，2026-08）

`_folded_summary(fold_count)` 生成被折叠早期轮次的结构概览（纯结构信息、无需 LLM；逐字原文靠 recall 召回）。每轮一行：`user[:80]` + `(已折叠N次工具调用) ` + tail。tail 的优先级链：

1. **recap**（`turn_end` 异步生成的一句话总结）——语义密度最高，是「这轮做了什么」而非「回答首行是什么」
2. answer 代码摘要（首行 + 标题）——常退化为「完成并推送 ✅」类横幅文案，信息量低
3. 中断标注（未回答）

recap 作为 tail 的落地：`set_turn_recap(idx, recap)` 写 `Turn.recap` + `recaps.jsonl` sidecar 持久化（recap 是事后异步产物，**不进事件流**，events 重放不含它，load 侧 `_load_recaps` 按 idx 恢复）；两条生成路径的 turn_idx 捕获时机与 rewind 裁剪见 [multi-agent · recap](multi-agent.md#recap每轮一句话总结)。注意它与 `Turn.summary`（finish 时生成、贴在该轮最后的一句话摘要）是**两个不同字段**——用户提案「recap 填到触发那轮的 summary」实现为写 `Turn.recap`、供折叠摘要行消费。`/restart` 后生效——每轮 recap 落 recaps.jsonl，下次折叠触发即见 recap 版轮次概览。

## 超深档折叠标注：0 次工具调用省略标注行（2026-08，commit feeb123）

**背景**：fc 折叠后，超深档历史的每轮折叠行格式为 `---- 已折叠共N次工具调用 ----\n\n{answer}`。**纯讨论轮**（架构评估类，一字工具没调）N=0 也照加标注行——用户实测指出两处观感问题：①「已折叠共0次」不传递任何信息，纯噪声；② 近 2 轮 answer 顶部标注次数与「实际工具调用次数」印象对不上，疑似统计错乱。dump 数据澄清②：那些轮**确实是 0 工具调用的真实讨论轮**（remote_tools 评估、server_id 评估），标注次数与 events 完全一致——数据没错，问题只在①的展示冗余。

**修复（session.py，commit feeb123）**：折叠渲染处 `n_calls = sum(len(s.tool_calls) for s in turn.steps)` 判空——`n_calls > 0` 才加标注行；`n_calls == 0` 时 content 直接是 answer 原文（当时 `answer_reasoning` 照常附）。效果：折叠历史里 0 工具轮显示为纯净 answer，与「纯讨论轮」语义一致；非 0 轮标注照旧。（⚠️ 2026-09-16 起 **fold 档 reasoning 一律不再附**——用户裁定 answer 原文信息量已足，正常档位不受影响；见 [三项调整](#三项调整卫生毕业-15-轮--llm_calls-附投影分布--超深档不投影-reasoning2026-09-16用户提案commit-17af0a8)）

**注意**：该标注是**折叠历史渲染**的产物（见 [历史补记 · fc 大刀首折](#历史补记--fc-大刀首折至少吞超深档一半2026-08commit-4d37e90)），与 `_folded_summary` 的轮次概览行（recap tail，见上节）是两套格式——前者保 answer 原文、后者保结构摘要。

## 前缀缓存三层优化（详见 blog/03）

1. **布局层**：易变块（时间/计划/召回/后台）统一收尾成 tail ambient，前缀区纯稳定
2. **轮间层**：分档冻结渲染（见上）+ **轮边界统一重排**（升档+折叠统一计划，见 [轮边界统一计划](#升档graduate-与折叠轮边界统一计划2026-08commit-1e9af8f)）；折叠为预期一次性 miss，见 [t206 实证](#折叠事件与缓存命中t206-实证2026-08)；正常轮边界平滑路径见 [t224 实证](#正常轮边界路径t224-实证2026-08)；超长轮保命阀例外见 [t228 实证](#轮内应急折叠保命阀t228-实证2026-08)。⚠️ 判阈依赖 `_estimate_tokens` 估算，口径已闭环（含 tools schema，见 [估算与校准口径闭环](#估算与校准口径闭环tools-schema-补齐2026-08)）
3. **轮内层**：分组衰减 + `_build` 以 `_planned_fold`/`_planned_graduates` 为起点**零调整**（顶满窗口时保命阀应急折叠例外，见 [轮边界统一计划](#升档graduate-与折叠轮边界统一计划2026-08commit-1e9af8f) / [t228 实证](#轮内应急折叠保命阀t228-实证2026-08)）

## 长轮多图投影的缓存代价：命中 86% 归因与投影 dump diff 排查法（2026-10-23，8000 实锤）

**现象（用户问诊 2026-10-23，8000/comfy t1022 步 81→90）**：命中率稳定掉到 **86~87%**（`cached 217.1K / prompt 250.8K`），持续多步不回升——用户怀疑「缓存被清空了」。

**第一步就排除「清空」**：`cached` 恒定在 **217,088 / 217,984**（两步间交替）、prompt 缓慢增长（250.8K→252.3K）——**缓存前缀稳在高位**，没有归零。真正要解释的是「每步恒定 ~33~35K tokens 的 miss」（250K × 14%）。

**归因方法（三步，可复用）**：

| 步 | 手段 | 产出 |
|---|---|---|
| ① | 临时打开投影转储（`dump_projections`，settings 开关；子 Agent 跟随） | 每步一份完整 messages JSON（本案例 t1022_s107/s108 两份） |
| ② | 概览脚本：**流式**解析（`json.JSONDecoder.raw_decode`，47MB 不整载）→ 消息数 / 长度分布 / 最长若干条的形态 | 589 条消息、46.8M 字符；**最长的一批全是 `image_url` 块** |
| ③ | **相邻步 dump diff**：逐条比对找**首个差异下标** | s107→s108 首个差异 = 下标 **469**（s107 末步 `run_python` → s108 新步 `autodl_run`）＝**新一步的插入点** |

**实测数据（43 条 base64 图是全部答案）**：

| 观测 | 值 |
|---|---|
| 投影体积 | **47 MB / 589 条消息** |
| 图片消息 | **43 条**（content 为 `[{"type":"image_url","image_url":{"url":"data:image/png;base64,…"}}]`） |
| 图片字符占比 | 46.5M / 46.8M = **99.2%**；单张 1.8~2.5 MB base64 |
| 断点之后仍有的图片 | **12 张** |
| 反推 miss | 12 × ~3.2K tok ≈ **38K tokens/步** ≈ 实测 miss 量 ✓ |

**机制**：缓存断点由「本步新增内容的位置」决定，**断点之后的全部消息（含位置后移的已存在图片）都要重算**。t1022 是超长轮（100+ 步）且本轮在批量产出图片/视频资产——每步新增的工具结果里嵌图，插入点之后始终压着十几张老图，于是命中率被钉在 86%。

**结论**：**长轮 + 多图产出的固有成本，不是缓存被清、也不是配置回退**（`cached` 高位稳定即为反证）。诚实的优化方向（**未落地，待用户裁定**）：① 投影内图片总数上限（只留最近 N 张，更早的折叠为 `[图: 文件名]` 占位）；② 老图降采样（存缩略图再入投影，base64 体积降一个量级）。两者都能把每步 miss 从 ~38K 压到 ~10K 量级——本质是「用一点视觉保真换缓存连续性」。

**诊断注意（重要）**：投影转储是**重型**开关——本次诊断几分钟内写出 **7.8 GB / 3074 个 dump 文件**（主 + 子 Agent）。用完**立刻关开关并清理**，别留在生产实例上。

**关联**：图片的 token 成本与视觉门控见 [图片输入链路 · 图片的投影成本](../features/image-input.md#图片的投影成本长轮多图--缓存-miss-主因2026-10-23-8000-归因)；长轮多图产出的源头是 [生成图自动可视](../features/image-autoview.md)；断点与会话审查工具另见 [cache_breakpoint](../features/cache-tools.md)。

### 后记：真凶是「本轮最近 60 步」滑动窗口——滞回折叠缺游标退化回每步滚动（2026-10-23 · 二，8000 相邻投影逐条比对）

**触发**：用户追问上节结论——「重算以后还是那些图呀，为啥会变呢？」。上节只说「断点后的老图每步重算」，没说清**为什么内容一字未改的图也算 miss**。

**铁证（相邻两步投影逐条比对，位移检测）**：抓同一轮相邻两步完整投影（s125/s126，各 589 条 / 48MB）做「首个差异 + 错位对齐」比对：

| 检测 | 结果 |
|---|---|
| 首个差异下标 | **469** |
| 尾部差异条数 | **120 条「全部不同」** |
| 把 B 的窗口头**错开 2 条**再对齐 A | **118/118 条逐字节完全相同（100%）** |

即 **B = A 删掉最前 2 条 + 尾部追加 2 条**，中间 118 条一字不差（图 / 工具结果 / reasoning 全原样）。窗口边界就在下标 468——那条 system 消息自己写着：

```
（本轮早期部分步骤已省略，仅保留最近 60 步）
```

**为什么「位置变」= 缓存全废**：provider 前缀缓存**按位置连续匹配**（每个块的哈希依赖其前面全部 token）。窗口每步滑 1 步 → 窗口内每条消息位置都前移 → 从窗口头起，**内容相同也全部无法复用**（同 git diff 在文件开头删 2 行、末尾加 2 行，中间所有行都被标成变化），无需内容真改。窗口 120 条里含 **13 张图** ≈ 13 × 2.9K ≈ **38K tok**，与实测严丝合缝（254,989 − 217,088 = 37,901，命中 86%）。

**根因（src/session.py，滞回折叠退化成每步滚动）**：

```python
if max_steps and len(steps) > max_steps:        # 126 > 80 → 恒真！
    keep = max(max_steps - STEP_HOLD, 1)        # 80 - 20 = 60
    steps = steps[-keep:]                       # 每次都切"最近 60 步" → 每步滑 1 步
```

2026-10-20 那次「滚动截断 → 滞回批量折叠」修复的**本意**是：折一次后让窗口在余量（STEP_HOLD）里 append-only 生长，再超窗才折第二次（断点频率降到每 21 步一次）。但**传入的 `steps` 是每步重新传入的全量列表**，`len(steps) > max_steps` **恒成立** → 每步都切到「最近 60 步」→ **退化成原来的每步滚动**。缺的是一枚**「已折叠游标」**：记住上次折到第几步，只在 `len(steps) > 游标 + STEP_HOLD` 时才再折一次。

**修法（2026-10-23 提出时待拍板；当日三轮由用户裁定并落地，见下节后记二——「游标」路线被确定性推导取代）**：

1. **补游标（治本，小改动）**：断点频率「每步 → 每 21 步」，命中率 **86% → ~98%**，每步少重算 38K tok 的图，单步耗时同步下降——预期远优于「只做图片限量」；
2. **窗口内图片限量 / 降采样（治标但便宜）**：窗口仍滑时也能把 miss 从 38K 压到 <10K。

**口径更正**：上节结论「长轮 + 多图产出的固有成本、不是 bug」应读作——**图量是成本来源，但「每步滑窗」这个本可滞回批量折叠的机制，才是把它放大成每步固定 miss 的真凶**（图多只是放大系数）。

**顺带**：为取证短时开启 8000 的投影转储（2 份 × 48MB），**已全部清理 + 开关归位**（dump 剩余 0、`dump_projections=false`、tmp 脚本无残留）——遵守上节「重型开关用完即关」的纪律。

**关联**：图片投影成本与视觉门控见 [图片输入链路 · 图片的投影成本](../features/image-input.md#图片的投影成本长轮多图--缓存-miss-主因2026-10-23-8000-归因)；「断点正常但 miss 恒定」的分流口诀见 [cache_breakpoint · 第二类分流](../features/cache-tools.md)。

### 后记二：折叠语义重做——首窗 200 / 每次折 100 / 触发线递进（2026-10-23 · 三，用户裁定，已落地）

**用户裁定原文（2026-10-23）**：「80步太少，增加到200步吧，每次顶窗折叠100步然后把下一次顶窗位置移动到100步以后，比如 steps到200顶窗第一次折叠，2~100步进折叠，101~200步保留，同时将下一次顶窗的预算设置为300(200+100) 步，steps到300的时候再次顶窗时，2~200步进折叠，201~300步保留……以此类推」。

**新语义（src/session.py `_steps_to_messages`）**：首个顶窗线 = `max_steps_per_turn`（默认 **200**）；每次顶窗**折叠掉此前全部、保留最近 `STEP_HOLD`(100) 步**；触发线随折叠次数 **+STEP_HOLD 递进（200 → 300 → 400…）**。

| steps | 折叠 | 保留 | 折叠文案 |
|---|---|---|---|
| 199 | 不折 | 全部 | — |
| **200** | 前 100 | 101~200 | 前 100 步（首窗） |
| 250 / 299 | 前 100 | 101~250 / 101~299 | 前 100 步（**append-only 稳定**） |
| **300** | 前 200 | 201~300 | 前 200 步（第二次顶窗） |
| **400** | 前 300 | 301~400 | 前 300 步（第三次） |

**实现（约 10 行）**：

```python
folded = 0
if max_steps and len(steps) >= max_steps:                    # >= 与旧 > 不同：200 步即首折
    folded = STEP_HOLD * ((len(steps) - max_steps) // STEP_HOLD + 1)
    steps = steps[folded:]
    msgs.append({"role": "system",
                 "content": f"（本轮早期步骤已折叠：前 {folded} 步）"})
```

**四个关键设计**：

1. **`folded` 由 `len(steps)` 确定性推导**——不引入「已折叠游标」持久化状态，重启/读档/跨调用逆推一致（上一节「补游标」思路的等价实现，且无需落盘）；
2. **折叠文案只含 `folded`、不含实时步数**——文案本身是前缀的一部分，带动态数字会每步断缓存（旧文案「仅保留最近 60 步」的数字每步都变）；
3. **折叠点之间严格 append-only**：200~299 步区间内折叠标记恒定、已保留步内容不动 → 这些区间里消息序列逐字节稳定；
4. **`STEP_HOLD` 语义替换（不是调参）**：旧值 20 是 2026-10-20 版「滞回余量」，新值 100 是「折叠粒度」——同名常量含义已换。

**默认值迁移**：`max_steps_per_turn` 出厂默认 **80 → 200**（`session.Session.__init__` / `agent.Agent.__init__` / `commands.py` 分支继承三处），并加**读档迁移**——`meta.json` 存着 `80` 或缺省一律按 `200`（80 是旧出厂默认且从未暴露配置入口，无覆盖风险），否则存量 session 会继续每步滑动断缓存。

**收益与代价（如实）**：

| 项 | 旧（80 / 余量 20） | 新（200 / 步长 100） |
|---|---|---|
| 断点频率 | **每步一次**（滞回退化，见上节） | **每 100 步一次** |
| 命中率预期 | 86%（8000 实锤） | ~99% |
| 保留步数 | 恒定 60 | **100~199（平均 ~150）** |
| 每轮 prompt | 小 | **明显增大** |

口径是「宁可投影膨胀，换缓存连续 + 思维链连续」——当前每步重算 38K tok（窗口内十几张图）的代价远超这点增量。**对 8000 现场的含义**：t1022 已 126 步 → **126 < 200，完全不折叠**，全程 append-only。

**落地文件（commit 本地，未推）**：`src/session.py`（常量语义 + 折叠逻辑 + 默认值 + 读档迁移 + docstring）、`src/agent.py`、`src/commands.py`（默认值）。`/restart` 生效（引擎层改动）。上一节「待拍板的补游标 / 图片限量」两条——**游标路线已被本条取代**（确定性推导即游标），**图片限量仍未落地**。

**别与 `Agent.max_steps` 混淆**：本条改的是 `Session.max_steps_per_turn`（**投影窗口**：当前轮保留多少步给模型看，超窗折叠成占位行；存档/events 里的步一条不少）。`Agent.max_steps`（agent.py，**执行上限**：到步即打「⚠️ 达到最大步数，强制收尾」；出厂默认 200=settings.json 构造时读盘（2026-11-15 起，旧 50），子 Agent 可声明/派活覆盖，见 [多 Agent · 子 Agent 步数上限三级取值](multi-agent.md#子-agent-步数上限三级取值派活-max_steps--声明-max_steps--默认-502026-10-07用户提案)）——两者同名不同物，调参时别互相套用。

## 轮边界 miss 的新一类：ltm 段位置漂移 + 上轮 user 的 hint 形态不一致（2026-12，已施工 + 4 断点定稿）

**8 个轮边界逐字节共同前缀比对**推翻了「轮边界前缀稳定」的旧假设：5/8 边界在 **ltm 段**断裂（默认装配 `history → ltm → user_message`，上一轮并入 history 时 ltm 右移一轮），2/8 在更早的历史段重排处断裂，1/8 是 SOS 摘要自身变化且覆盖轮次倒退。另一路不一致来自当前轮 user 的 `_before_turn_hint` merge：归档轮渲染裸 user，跨轮比对时「上轮 user 之后必变」。

用户据此提出 Strata 语义下的关键纪律：**断点移动必须提前一轮**——本次请求才带新断点，网关下一轮才吃得到缓存，等于白标一轮；应先按原形态发一次请求固化断点，再应用新投影形态。三层修复方案（A ltm 前移 / B hint 稳定化 / C 断点预置 + 修 Bug①「注释写 user 之前、实际打在 user 上」）已随施工牌 p_880e6833 施工收官（commit `165ad93`）；同日二轮按用户裁定把断点从 3 个定稿为 **4 个（= 官方上限：system / 上轮 user / 上轮 answer / 倒数第二条 assistant，commit `50900ac`）**。当前 basalt/Strata 为 mark-only 模式，标记被静默忽略，改动属 Strata 显式缓存 PR 的应用层准备，暂不改变命中率。

完整证据表、代码位置与方案细节见 [显式缓存断点 · 选点纪律与轮边界漂移治理](explicit-cache-breakpoints.md)。诊断口诀补充：`cached` 在轮边界掉点 → 先做相邻轮共同前缀比对，看断在 ltm / 历史重排 / SOS 摘要哪一类，再决定改装配顺序还是改渲染形态。

## system 段 append-not-replace（2026-09-12）

缓存连续时把 system 新版本 append 进当前轮（历史前缀完整命中）、毕业/折叠/tools 变化等断点处归一化清账（append-not-replace，spec s_eb14a8fd）——专题块见下方。

## 施工模式投影（2026-09-13）

存在未完成活动 plan 时投影切换施工视图：history 停装 + 头部施工牌（design 全文，byte-stable）——专题块见下方；2026-09-13 收官（commit `f375483`，16+3 场景测试全绿 + 首个实战样本）。

# —— 施工模式投影（2026-09-13，spec s_e1804804，用户提案） ——

## 语义

存在**未全部完成的活动 plan** 时，主 Agent 投影切换施工视图：
- history 段整个不装配（段统计标"跳过(施工模式)"）——施工背景以施工牌为准，recall 兜底
- 头部第二条 system = 施工牌（plan design 全文 + 提示语）
- 全部步骤 completed / exit_plan → 判定自然为否 → 恢复正常投影（动态判定，无状态同步）
- 判定绑定 session 同一性（`_RUNTIME_AGENT.session is self`）——主 Agent 施工不波及子 Agent

## 缓存经济

- design（施工期恒定）进头部 → system 快照之后前缀 byte-stable，每步只增量计 steps/tail
- plan_steps（每步变）留在区3 reminder 桶（未命中区零扰动）
- 进入/退出各 miss 一次（形态切换），换取施工期省掉整个历史段——大 session 显著划算
- 施工牌是第二条 system，不进 append-not-replace 账本口径（只认 msgs[0]）

## 防双份

施工模式下 `plan_content()` 返回空（design 已前移施工牌）；`plan_steps()` 原位输出。
`_seg_msgs_recent_file()` 同样返回空（快照回内嵌进 tool result，见 [施工期 recent-file：回内嵌形态](#施工期-recent-file回内嵌形态2026-09-13用户裁定)）。
非施工模式两者行为不变（全完成 → plan_content 一行 / plan_steps 空 / rf 独立段照旧）。

## 可观测

/context 顶部：`⚙️ **施工模式**（plan 未完成：history 未装配·施工牌 N 字…）`；
段清单 history 行 = 跳过(施工模式)。

## 顺带修复（同轮实测抓到）

**发现（2026-09-13，施工模式验证轮 t789 投影实测抓到）**：rf 段小文件显示 `1| 1│` **双行号前缀**、`session.py` 恒显示 `(结构提取失败: IndentationError)`——同源根因：快照收集（src/agent.py `_collect_file_snapshots`）给非 md 文件存的是**行号化文本**（`_number_lines`），rf 段渲染层（修复八）渲染时再行号化一次 → 双前缀；大文件 outline 拿行号化文本 `ast.parse` 必炸（行号前缀破坏缩进）→ 恒失败——`session.py` 的结构提取一直空转的根因。

**修复（src/agent.py `_collect_file_snapshots`）**：快照存**原文**（`text = _md_snapshot(raw) if md else raw`），行号化归展示层——rf 段渲染时自行做；md 保留 `_md_snapshot`（摘要态，非行号化源码）。分工原则：快照层只管「原文 + 版本号」这份事实，渲染姿势是投影层的事。

**验证**：修复后子进程实测 outline 正常输出 `def _repo_key() [L72-L77]` 式类/函数结构；双前缀消失。

## 施工收官：16+3 场景测试全绿 + 首个实战样本（2026-09-13，commit f375483）

spec s_e1804804 四步全部完成（16+3 场景测试全绿），commit `f375483` 推送。

**变更落点（4 文件）**：

| 文件 | 变更 |
|---|---|
| src/session.py | `_construction_mode()` 判定（`_RUNTIME_AGENT` 与 `plan_content()` 同源，绑定 session 同一性）；history 段装配跳过（段统计 meta=`跳过(施工模式——plan 未完成，历史不装配；recall 可查)`）；施工牌装配（`_append_answer_style` 之后插第二条 system = design 全文，不进 `_apply_system_ledger` 快照口径） |
| src/agent_config.py | `_func_plan_content()` 施工模式返回空（防双份，见 [防双份](#防双份)） |
| src/commands.py | `/context` 顶部施工模式标注（施工牌字数从段统计的 `施工牌` 行提取） |
| src/agent.py | 顺带修复：rf 快照存原文（见 [顺带修复](#顺带修复同轮实测抓到)） |

**首个实战样本（2026-09-13，交付验证轮自身投影）**：主 Agent 下一轮投影注入即见【施工牌·进行中计划】`p_c1848eb7` 出现在头部、`plan_content` 区3 块同步消失（防双份实证闭环）——新机制在自己的开发流程里当场生效。需 `/restart` 生效。

## 施工期 recent-file：回内嵌形态（2026-09-13，用户裁定）

**用户裁定（2026-09-13·施工中两次插话）**：「施工期的 recent-file 还是和之前一样跟在具体的工具调用后面吧，施工期不用去重，不用限制文件数量」+「工具调用后面贴的应该是**当时的文件快照**」——施工语义要的是**因果上下文**：每次操作时文件长什么样（施工在文件上连续推进，看当时的版本才知道每步改了什么），而不是第四版段式的"最新版集中投影"。

> **范围收窄（2026-10-15 用户裁定）**：内嵌只对**【当前轮】**生效——归档轮的 recent-file 不投影（旧轮快照跨轮复活既挤占投影又无增量信息）；正因为只有当前轮投影，**轮内「不去重、不限数量」的原语义保持不变**。见 [裁定与落地节](#裁定与落地内嵌快照只对当前轮起点回搜补当前轮--归档轮不内嵌2026-10-15用户裁定)。

### 后记：内嵌块改数组感知追加——工具结果数组化后的 TypeError（2026-10-11）

内嵌两处构造点（`_constr_step_msgs` + `_steps_to_messages` 的 constr 分支）此前写 `content += self._rf_inline_block(snap)`——而工具结果经 `_project_imgs` 转成**块数组**后（视觉模型 × 结果文本带 `<img>`）该拼接抛 `TypeError: can only concatenate list (not "str") to list`，**施工模式 + 带图工具结果组合必炸**。修复：`isinstance(content, list)` 时 `content.append({"type":"text","text":_rf_blk})`（独立 text 块保序追加），否则原字符串拼接——口径等价、快照内容与 `_RE_RF_BLOCK` 剥离不变，非施工路径不受影响。同批 image_feed 挂载点迁入末条 tool result（见 [image_feed](../features/image-feed.md)），同属「在 tool result content 上追加内容须先判类型」的教训；类型契约详见 [image-input · 投影返回类型契约](../features/image-input.md)。

### 诊断：施工内嵌快照不去重 × 超大文件——t1150 投影 194K→340K 跃变（2026-10-15，待裁定 A/B/C）

**现象（2026-10-15，用户问诊 p_6a4a63ce 施工轮 t1150）**：施工轮一开始投影就 182.2K，第 5 步（s4）起跳到 339.8K——「是不是不太对？」。拆投影 dump 后结论：**s0 正常、s4 是设计副作用 + 一个口径 bug**。

### s0 的 182.2K：不是施工造成的

t1150_s0 共 543 条消息：assistant 250 / tool 277 / user 12（最早回溯到 t1141）/ system 4；**recent-file 内嵌块 = 0 个**。

→ 182.2K = **最近约 10 轮的完整原文**（含 t1149 那轮 **84 步**的插件 SDK 施工轮）+ system（人设 14.5K + SOS 摘要 ~27.2K 字符）+ tools schema。机制上没错（档1 按「步数容量」判，<500 步不折叠），但暴露一个口径盲区：**步数容量不看单步体积**——一轮 84 步时，"近 10 轮原文" 就是 543 条消息。

### s4 的跃变：施工内嵌快照「不去重」× 超大文件

> **归因修正（2026-10-15 用户裁定后）**：s4 的 21 个 rf 块 **21/21 全属上一轮 t1149**（cid 交集 = 0）——真凶是**起点回搜漏当前轮 → 流从 t1149 起算 + 归档轮快照跨轮复活**，不是本轮不去重本身。处置见下方 [裁定与落地节](#裁定与落地内嵌快照只对当前轮起点回搜补当前轮--归档轮不内嵌2026-10-15用户裁定)。

s4 正是 `create_plan(p_6a4a63ce)` 那一步 → **施工态激活**，recent-file 从「段式 + 同文件仅最新一份」切成「内嵌 + 不去重 + 不限数量」（2026-09-13 裁定，见上节）：

| 时点 | rf 块数 | 字符量 | 投影 |
|---|---|---|---|
| s3（施工前，段式） | 0 | 0 | 194.2K |
| **s4（plan 创建后）** | 21 | 556.2K | **339.8K** |
| s24（本轮峰值） | **31** | **807.7K** | ≈350K |

峰值明细（t1150_s24）：`src/commands.py` **×4 份 438.1K 字符**（≈125K token）／`src/chat.py` ×2 110.7K／`src/plugins.py` ×5 103.8K／`src/script_tools.py` ×4 61.7K／`src/agent_config.py` ×1 53.0K——同一文件每 edit 一次就再贴一份**全文**。

**附带口径 bug**：超大文件阈值按**原文长度**判、注入的却是**行号渲染后**文本——`commands.py` 原文 98,001 字符 < `RF_MAX_CHARS`(100K) → 判为"小文件"走全文，渲染后实际 **111.2K（+13.5%）**，再乘 4 份。"100K 上限"名义存在、实际可注入到 ~115K。与[修复六/七](#修复六超大文件跳过rf_max_chars100k-上限2026-08-31commit-2c71e9a用户裁定)同源，属阈值口径未覆盖渲染膨胀。

### 收工回落正常

t1150_s27 → t1151_s0：rf 块清零、投影回到 70 条 ≈40K token——施工结束自动回段式的机制工作正常，膨胀只发生在施工期内。

### 待裁定的三条收窄路径（A 最有效）

| 方案 | 内容 | 预期 |
|---|---|---|
| **A** | 施工内嵌快照**同文件去重**：同文件只留最新版全文，旧版本降级为 outline / 一行提示（"该文件在本轮第 X 步也改过"） | t1150 实测 808K → ~240K（**-70%**），峰值 350K → ~190K token |
| B | 超大文件阈值改按**渲染后长度**判定（或 100K → 85K） | commands.py 这类自动走结构摘要 |
| C | 施工期 recent-file **总量上限**（如 300K 字符），超出后最旧/最大块转 outline | 兜底，防单轮无界膨胀 |

⚠️ A/B/C 与 2026-09-13「不去重、不限数量」的施工语义有直接张力（该裁定为保**因果上下文**：每步看到当时的文件版本）——收窄必须保留"当时版本"信息量，只降体积（outline 带行号范围 + 变更摘要），故需用户裁定后落地。

> **状态更新（2026-10-15 用户裁定）**：跃变的真凶查清是**上一轮（t1149）快照跨轮复活**（21/21 块全属 t1149），已按「只有当前轮投影 recent-file ⇒ 轮内不去重」落地——**A 作废**（无跨轮堆积后去重反而破坏因果语义）、**C 暂不需要**、**B 仍待定**。见下节。

### 裁定与落地：内嵌快照只对【当前轮】——起点回搜补当前轮 + 归档轮不内嵌（2026-10-15，用户裁定）


**用户裁定（2026-10-15，接上节 t1150 诊断）**：「施工模式下也应该是只有当前轮的 recent-file 会投影，1149 轮的 recent-file 不应该投影；**只有当前轮投影 recent-file，就不去重了**」——A 类「同文件去重」失去前提（去重本是为压跨轮堆积），**轮内不去重、同文件各挂当时版本**的因果语义原样保留。

**归因修正（上节「s4 的跃变」的真凶）**：那 21 个 rf 块 **21/21 全部属于上一轮 t1149**（cid 交集 `aa-743…aa-793` × 本轮 `aa-803…aa-838` = **0**），内容是上一轮插件 SDK 施工的写调用（plugins.py 17,503 字符、example-hello 创建、docs/plugins.md…）——即 **556.2K 字符 ≈155K token 全是上一轮快照跨轮复活**，而非本轮那 4 个文件；s24 峰值的 31 块 = 21 块归档轮 + 本轮部分。

两个 bug 叠加：

| # | bug | 位置 |
|---|---|---|
| ① | 起点回搜**只扫 `self.turns`**（已归档轮）——本轮新建的 plan 尚未归档 → 找不到源头 → fallback 落到**最后一个归档轮 = t1149** → 施工流从上一轮起算 | `_construction_origin_idx()` |
| ② | 归档轮快照**跨轮复活**——`_constr_rebuild()` 重定型 `turns[_start:]` 时照常内嵌 `file_snapshots`；「不持久化」≠「已清」，内存里还在 → t1149 的 21 份全文被贴回投影（与该处注释的意图正好相反：注释是意图、实现没兑现） | `_constr_step_msgs` / `_constr_rebuild` |

**落地（src/session.py 五处）**：

| 改动 | 内容 |
|---|---|
| 新增 `_is_current_steps(steps)` | 对象同一性判定（`id()` 集合，支持当前轮 steps 的子集/截断切片） |
| `_steps_to_messages` | `constr` 收窄为「施工态 **且** 这批 steps 属当前轮」 |
| `_constr_step_msgs(step, inline_snapshots=True)` | 新增开关；**当前轮 `_constr_buf` 照旧带块** |
| `_constr_rebuild` / `_constr_migrate_turn` | 归档轮一律 `inline_snapshots=False` 重新定型进流（不复用含块的 `_constr_buf`） |
| `_construction_origin_idx()` | 回搜范围**含当前进行中的轮** → 命中返回 `len(turns)`（流为空 = 施工起点即本轮） |

**双保险**：即便回搜失败、起点兜底到上一轮，流里的定型块也已不带快照——t1150 场景下流为空（只投影当前轮）。

**验证**（断言全绿）：`_is_current_steps` 三分支 / `_constr_step_msgs` 开关 / `_steps_to_messages` 归档轮无块·当前轮有块 / 起点判定三分支（当前轮建→`len(turns)`、归档轮建→0、找不到→兜底末轮）/ **换计划重建 → 流为空** / **兜底起点（流含上一轮）流里也无块**（本次 bug 直接回归）/ 归档迁移不带块 / 非施工态回归。

**A/B/C 处置**：**A 作废**（只有当前轮投影 ⇒ 无跨轮堆积，去重反破坏因果语义）、**C 暂不需要**、**B 仍待定**（超大文件阈值按渲染后长度判定，消掉 commands.py 那类「98K 原文 → 111K 注入」）。`/restart` 生效。

## 行为（施工模式特例）

- `_steps_to_messages`：施工模式按 call_id 命中 `step.file_snapshots`，把该次调用【当时】的快照以 `\n<recent-file file version>` 块附加在该次 tool result content 尾部——**不去重**（同文件多次编辑各挂各的当时版本）、**不限数量**（每个写调用都挂）；块构造 `_rf_inline_block`（小文件行号化全文 / 超大文件 >RF_MAX_CHARS 走 outline + 省略提示，与段式同口径）
- **只对【当前轮】生效（2026-10-15 用户裁定）**：判定收窄为 `constr = self._construction_mode() and self._is_current_steps(steps)`——归档轮（分档历史渲染 / 施工流重建 `_constr_rebuild` / 归档迁移 `_constr_migrate_turn`）即便 `file_snapshots` 运行时仍在内存也不内嵌（`_constr_step_msgs(step, inline_snapshots=False)`）；详见 [裁定与落地节](#裁定与落地内嵌快照只对当前轮起点回搜补当前轮--归档轮不内嵌2026-10-15用户裁定)
- `_seg_msgs_recent_file`：施工模式返回空——**防双份**（内嵌与段式互斥；与 `plan_content()` 的防双份同构）
- 非施工模式行为不变（第四版段式照旧：同文件仅最新一份、独立段走装配）

## 口径一致性

- 命中集合 `_rf_hit_cids()`（剥离 `_rf_stripped` / 诊断 `_rf_in_msgs` 判定源，与附加口径同源）：非施工 = `_rf_latest_map` 的 cid（最新版集中）；施工 = **当前轮**全部写调用 cid——附加全挂 → 剥离全剥，估算免疫不漏
- 内嵌块以 `\n<recent-file` 开头 → `_RE_RF_BLOCK` 配对正则天然命中
- 归档轮 `file_snapshots` 不持久化（空 dict）+ 非施工不内嵌——双保险；**2026-10-15 起再加一道显式闸**：归档轮即使 `file_snapshots` 仍在内存（不持久化 ≠ 已清）也一律不内嵌（`_is_current_steps` + `inline_snapshots=False`），第三版"归档轮注入"老问题不会复发

## 缓存代价权衡

内嵌位置在 steps 区 tool result 尾部——每步新快照使该位置之后的消息重算（正是第四版段式化要消除的扰动）。施工期接受该代价换因果保真：施工期 history 本就不装配（前缀只有 system + 施工牌，byte-stable），扰动面 = 当前轮 steps（本来就在未命中区）——实际缓存损失趋零；施工结束自动回段式（第四版恢复）。

## 验证

`test/test_construction_rf_inline.py` 14 断言全绿（判定 / 防双份 / 内嵌命中 / 不去重各挂当时版本 / 不限数量 / 剥离全量 / 非施工回归）+ `test_recent_file_segment.py` 13 断言回归全绿。需 `/restart` 生效。

## 上一轮施工摘要：recap 数据跨轮接力（2026-09-16，commit bb3a4d4，用户裁定）

**需求**：跨轮施工时，Agent 开局不知道「上一轮干了什么」——施工牌只给 plan 状态（进行中计划/design/步骤），上一轮的产出只能盲目重读文件（安全可从事件流反推，但费轮）。用户裁定：施工牌后追加「上一轮施工摘要」独立小段，实现跨轮接力。

**装配形态（src/session.py 施工投影分支，紧随既有施工牌注入之后）**：

```
[system] 人设+环境（恒定）
[system] 【施工牌·进行中计划】p_xxx · 标题 + design 全文   ← 恒定不动（byte-stable 缓存吃满）
[system] 【上一轮施工摘要】完成了脚本工具外置与验证          ← 新增：每轮只换这一条（≤60 字）
         （详细过程已归档，需要用 recall 召回。）
[user]   继续施工第 2 步
[steps]  当前轮 append-only（_constr_buf）...
```

- **数据源 = `Turn.recap`**：turn_end 异步生成的一句话总结（≤60 字，`recaps.jsonl` 持久化——重启恢复也在），**零额外推理成本**（复用已有 recap 产物）；取 `self.turns[-1].recap`，无上文 / 空串则整条跳过（不占位）
- **注入位置 `msgs.insert(2, ...)`**：紧随施工牌（msgs[1]）之后、user 之前——独立的第三条 system 消息
- **缓存经济**：牌保持恒定不动（byte-stable 缓存吃满）；**缓存断点 = 摘要消息开头**——其后 user/steps 本就是新内容，每轮实际牺牲的只有这条 ≤60 字小段，其余前缀全命中
- **口径**：sections 段名「施工摘要(prev recap)」——/context 分段统计与 /stats 投影分布可见；履带式只留最新一条（每轮覆盖写）

**验证（mock Session 两版校准）**：首版验证脚本未正确注入 `_RUNTIME_AGENT`/未走 start_turn，摘要未落在 msgs[2]（测试脚本问题，非代码缺陷）；二版 mock 全链路：`施工牌: ✓ | 摘要: ✓ | sections: ['system(人设+环境)', '施工牌(plan design)', '施工摘要(prev recap)', 'history段', '当前轮user(第2轮)']`。commit `bb3a4d4` 已推送，`/restart` 后生效。

## 跨轮施工流：从施工开始的轮全部保留（2026-09-17，用户裁定）

**用户裁定（2026-09-17）**：「我觉得还是从施工开始后的轮都保留吧，虽然上下文膨胀的比较快，不过起始总上下文低且持续维持缓存连续和思维链连续，能够更快的完成任务」——施工期投影从「仅当前轮」升级为**跨轮连续聊天记录**：施工中每轮归档时把本轮 `[user + steps 定型]` 追加进 `_constr_stream`（append-only），从施工激活轮起**全部保留**直到 plan 收工。

**形态（装配后）**：

```
[tools schema]
[system 人设]                ← 恒定（缓存吃满）
[system 施工牌 design]        ← 恒定
── 施工历史流（append-only，跨轮累积）──
[user] 开始施工第一步          ← 轮1（施工激活轮）
[assistant/tool] ...          ← 轮1 的 steps 定型
[user] 继续第二步              ← 轮2
[assistant/tool] ...          ← 轮2 的 steps 定型
── 当前轮 ──
[user] 继续第三步              ← 本轮 user（施工历史流在 user_message 段位置整体输出，其后接当前轮 user）
[assistant/tool] ...          ← 本轮 append-only（_constr_buf）
```

**实现（src/session.py）**：

- `self._constr_stream: list[dict]`——跨轮施工流（turn 级 append-only）
- `_constr_migrate_turn(turn)`：每轮归档统一入流钩子——`finish_turn` 与 `abort_current_turn`（中断同口径）都调用。plan 仍在施工中 → 把 `[本轮 user + 各 step 定型 msgs]`（与 `_constr_buf` 同定型器，字节形态一致）追加进流；plan 全 completed（收工）/ 无 plan → 清空流（恢复常规历史装配，**形态跳变一次**）
- 投影：user_message 段分支施工中先 `_constr_rebuild()`（惰性重建，兼顾重启）再 extend 历史流，steps 段照常输出当前轮 buf——序列 = 完整施工聊天记录
- **重启持久化**：`extra_state["constr_start_idx"]`（起始轮号）——load 后 `_constr_stream` 为空（运行时内存不持久化），施工中再投影时按 `turns[start_idx:]` 惰性重建（重定型）
- `_constr_buf` 类型注解简化：从「每 step 一组定型 msgs（与 _current.steps 对齐）」改为纯缓冲「施工投影缓冲：新轮清空（turn 级 append-only）」

**验证（模拟多轮施工）**：轮2 投影 user = 恰当前轮 1 次 ✓；轮3 = 三轮齐、无重复 ✓；重启 load 后投影含全部历史施工轮 ✓；plan 全完成 → 流清空、恢复常规装配 ✓。

**权衡与可见性**：施工越久上下文越大——但如用户判断：施工起点低（history 不装配）+ append-only 缓存连续 + 思维链连续，换的是施工效率。`/context` 与 /stats 投影分布显示「施工历史流(N轮起·append-only)」段。`/restart` 后生效。

> **后记（2026-10-15 用户裁定）**：流里的归档轮**不带内嵌 `<recent-file>` 快照**——recent-file 只对当前轮投影，`_constr_rebuild` / `_constr_migrate_turn` 一律按 `inline_snapshots=False` 重新定型进流（上方「与 `_constr_buf` 同定型器，字节形态一致」仅对 tool result 正文成立，快照块是一个**有意的不一致**）；回搜范围同时补上当前进行中的轮，本轮新建 plan 时流为空。见 [裁定与落地节](#裁定与落地内嵌快照只对当前轮起点回搜补当前轮--归档轮不内嵌2026-10-15用户裁定)。

## 后记：施工委托让位——委托后主 Agent 退出施工视图（2026-10-15，用户提案，commit 3dc3f7b）

**背景**：施工模式自 2026-09-13 起一直是「主 Agent 自己进施工视图干」——施工期投影形态随 plan 状态在「施工视图 ↔ 常规视图」间来回切换。用户 2026-10-15 提案把施工**委托给 worker 子 Agent**（「这样主 agent 的状态也别换来换去了」，全貌见 [施工委托](../features/construction-delegation.md)）。

**判定增补（src/session.py `_construction_mode()`）**：既有两条（活动 plan 有未完成步 + session 同一性）之上再加一条出口——本 session 活动 plan 已被委托（`extra_state["_plan_dispatch"]` 的 `plan_id` 等于活动 plan id 且 `agent_id` 非空）→ `return False`。

**让位面（全部由同一判定派生，零额外分支）**：

| 位置 | 委托后行为 |
|---|---|
| history 段 | **恢复装配**（不再标 `跳过(施工模式——plan 未完成…)`） |
| 头部第二条 system | 施工牌不注入；尾部「上一轮施工摘要」也不注入 |
| `_seg_msgs_recent_file` | 恢复**段式**（施工期的内嵌形态 + 不去重/不限数量口径不触发） |
| `_steps_to_messages` / `_constr_buf` | 不走进施工定型分支（内嵌快照挂载只属施工路径） |
| `_rf_hit_cids` / `_rf_stripped` / `_rf_in_msgs` | 诊断口径回非施工集合（与附加口径同源，自动一致） |
| `/context` 顶部 `⚙️ 施工模式` 标注 | 消失（判定同源，标注条件即 `_construction_mode()`） |

**施工细节搬到 worker 侧**：plan 归属主 Agent，worker 的 session 里没有活动 plan → **worker 自己不触发施工模式**，按常规子 Agent 投影（人设 + user_message + steps 当前轮），施工期那些大体积快照/施工流都吃在 worker 的上下文里。

**缓存账（权衡）**：主 Agent 失去施工期的 byte-stable 前缀福利（history 恢复装配 = 前缀随历史增长），换来**投影形态稳定**——不再每轮随 plan 进度在两种形态间跳变（形态跳变本身就是一次缓存全断）。**机制全保留**：未委托 / 关闭委托（`_construction_delegate=False`）/ 场景无 `_prompt_subagent`（纯引擎）时，主 Agent 照旧进施工视图自己施工。

**验证（2026-10-15 开发轮）**：让位三分支断言（已委托 → False / 未委托 → True / 别的 plan 的标记不影响本 plan）+ L2 隔离实跑轮启动无异常；`plan_dispatch` 标记随 `capture_runtime_state` / `restore_state` 往返（重启后仍让位、不重复派发）——`/restart` 生效。

# —— system 段 append-not-replace：缓存连续时追加、毕业断点处归一化（2026-09-12，spec s_eb14a8fd，用户提案+裁定） ——

## 动机

SYSTEM 段每次投影全量渲染（replace 语义）：人设/钩子清单/团队看板变化 → 从序列头断缓存 →
长会话全量重算。DSH（deepseek-harness）的 SystemPromptProjection 给出教科书解法，本页
策略是其在 Agt 架构的精确映射（用户裁定：**归一化挂在毕业时**——毕业/折叠历史全量重排、
缓存必断，此时收敛堆积版本零成本 = DSH「断点清账」）。

## 实测背书（2026-09-12，api.deepseek.com · deepseek-flash，固定前缀 ≈4055 tok）

| 请求 | hit | 命中率 | 结论 |
|---|---|---|---|
| A2 基线重发 | 3840 | 94.7% | 通道健康 |
| C1 尾部 append user(同文本) | 3840 | 94.3% | append 本身不断 |
| **B1 尾部 append system(v2)** | **3840** | **94.3%** | **前缀完整命中，仅 miss 新增 233 tok** |
| B2 B1 同 payload 重发 | 3840 | 94.3% | 含中部 system 的 payload 稳定可缓存 |
| D1 头部 replace system(v2) | 0 | 0% | 全断（对照组：实验对 system 变化灵敏） |

与既有记录的关系：574 轮「v4 对**变化的** system 规范化」是同位置改内容触发；472 轮
「中插 system hit=0」是前缀断在插入点（越靠前 miss 越大）——两者都不是"尾部追加"，
本实验把**位置**与**角色**两个变量拆开做了对照。

## 账本（session._system_ledger，meta.json 顶层键持久化——绕开 extra_state 全量替换）

- `last_text`：头部快照字节（归一化时刷新；存**含回答风格提示的最终文本**——比较点在
  `_append_answer_style` 拼接之后，hint 不随 append 重复叠加）
- `appends`：**按轮锚定的追加版本列表** `[{turn, text}]`（2026-09-12 · 二形态 A 修正起，取代旧
  单值 `pending_text`——append 时记录。**没有它会死循环**：下次同文本渲染再次视为"变化"
  重复 append，首版实现实测踩到）。多版本共存于历史各自原位（≤4 条，DSH system/message
  surface 节点同款）；同轮内版本再变原地替换末条，不堆积
- `count`：堆积数（>4 防御性归一化）；`dirty`：断点标记

## 决策表（`_apply_system_ledger`，装配后处理）

| 条件 | 动作 | 缓存效果 |
|---|---|---|
| cur == 上次投影输出形态的版本 | 重放/原样（byte-stable） | 全命中 |
| 变化 && llm.in_history_system && !dirty && 堆积<4 | 头部=last_text 快照 + append 新版本**按轮锚定**（形态 A）：账本记 `{"turn": N, "text"}`——轮 N 进行中插当前轮 user 前；轮 N 归档后由 `_render_tiered_history` 固定插在**轮 N 渲染块之前** | 历史前缀全命中 |
| dirty（毕业/折叠执行 / tools hash 变 / 堆积超限）或 !in_history_system | 归一化单条=cur，last_text 刷新、清账；**顺带摘除历史渲染已插入的本批废弃 append** | 断点处免费清账 |
| cur 回归 last_text 且有堆积 append | 撤回 append（尾部少一条，前缀到历史段稳定） | 小断 |

插入锚点（形态 A·按轮锚定，2026-09-12 · 二修正，commit be55762）：append 在轮 N 发生 →
锚定轮 N，轮归档后位置永不漂移、多版本历史原位共存——首版「浮动插入（最后一条 user 之前）」
每开新轮漂一格、公共前缀每轮断一次，用户两图对照抓出后废弃（见[下节](#形态修正浮动插入--按轮锚定形态-a2026-09-12--二commit-be55762用户两图对照裁定)）。

## 形态修正：浮动插入 → 按轮锚定（形态 A，2026-09-12 · 二，commit be55762，用户两图对照裁定）

用户拿两张投影图对照发问「和 DSH 是一样的逻辑吗？」——图 A = DSH 形态（v2 固化在 turn3
之后、v3 出现时新添一条在 turn5 之后，多版本共存），图 B = 全量收拢形态。对照暴露首版实现
的真实缺陷：

**首版 = 形态 B 变体（浮动插入），有跨轮漂移**：append 的 system 恒插在「当前轮 user 之前」
——轮内步进稳定，但**每开一个新轮它跟着新 user 后移一格**（sys_v2 从 t2 后漂到 t3 后……），
公共前缀每轮断一次。append 的前缀收益只吃一轮，第二轮就把断点转移到历史中部，比 replace
还不如（replace 至少断在头部、历史重算一次后稳定）。

**修正 = 形态 A（按轮锚定，与 DSH 同构：append 即固化）**：

- 账本 `appends` 记 `{"turn": N, "text": ...}`——**append 发生轮即锚点**
- 轮 N 进行中：插当前轮 user 前（不变）
- 轮 N 归档后：`_render_tiered_history` 建 `turn → text` 插入表，固定插在**轮 N 渲染块之前**
  （`_turn_block` 前置，轮号 1-based）——位置永不漂移，前缀跨轮稳定
- 多版本历史原位共存（v2@t2、v3@t5，正是图 A）；同轮内版本再变（s0=v3、s3=v3b）**原地替换
  末条**，不堆积
- 归一化清账时**同步摘除历史渲染已插入的废弃条目**——时序坑：渲染先于清账（`_render_tiered_history`
  先读账本插入了），不清则废弃版本残留一条到下次投影才消失

验证 7 项全绿（v2 锚定 t2 块前 / v2·v3 历史共存 / t3→t4 前缀含 v2 / 重启后 v3 仍在原锚位 /
同轮原地替换 / 撤回回归 / 归一化清账+残留摘除）。`/restart` 生效。

## 三断点置 dirty（mark_system_dirty）

1. `_plan_fold` 计划真实变化处（升档/折叠执行——轮边界/回溯/轮内应急三路径共用此点）
2. tools schema hash 变化（`Agent._sync_tools_schema_hash`：schema 在请求级、是 provider
   前缀的一部分，变化必断——首次调用只建基线不算断点）
3. 堆积 >4 条防御

## 归一化点顺带刷新长期记忆投影快照（_ltm_refresh_epoch，2026-09-17，commit 12c7594，用户提案）

**背景**：长期记忆静态层（semantic 常驻 + procedural 标题，`_ltm_static_block`）此前每轮全量重渲染——轮中途 add_memory → ltm 段文本变化 → 从序列头断缓存全序列重算。用户提案（2026-09-17，commit `12c7594`）：「add_memory 只落盘，投影先渲染旧的，到 system 归档时再重读」。

**落地**（src/session.py 归一化分支 + src/agent.py `_ltm_static_block`）：

- `_apply_system_ledger` 归一化分支（= system 归档点，本就断缓存）顺带 `session._ltm_refresh_epoch += 1`——长期记忆快照失效信号
- `_ltm_static_block` 投影走 `self._ltm_snap` 快照：epoch 未变直接返回上次文本（byte-stable）；epoch 变化才重读记忆库刷新；`set_session` 换档时快照重置（`self._ltm_snap = None`）

**设计哲学**：与 DSH「断点清账」同源——把必须做的失效/刷新挪到本来就断的时刻，零额外断点；单例 `_origin_session` 握手不受影响（快照的是文本，provider 仍每轮被调）。机制详情与四场景验证见 [长期记忆 · 静态层投影快照](../features/longterm-memory.md)。`/restart` 生效。

## provider 能力位

models.json profile 增 `in_history_system`（deepseek/deepseek-chat 已标 true，实测背书；
默认 false=现状归一化行为；anthropic 形态 system 为顶层参数天然不支持）。Agent.run 轮初
同步 `session._in_history_system = llm.in_history_system`。

## 施工收官（2026-09-12，commit 1dc8829）：五步落地 + 13 项场景测试全绿

spec s_eb14a8fd 五步施工落地（commit `1dc8829`），13 项场景测试全绿（重放 / append / 归一化 / 撤回 / 跨重启持久化 / 断点置脏等）：

| # | 文件 | 落地 |
|---|------|------|
| 1 | src/session.py | `_system_ledger` 四键账本 + `_apply_system_ledger`（装配后处理，**挂 `_append_answer_style` 之后**——比较口径含回答风格提示文本，hint 不随 append 叠加）+ `mark_system_dirty`（幂等置脏） |
| 2 | src/session.py | save/load：meta.json 顶层键 `system_ledger` 持久化与恢复（绕开 extra_state 的 `_state_provider` 全量替换语义）；load 缺省恢复值 `{"last_text":"","count":0,"dirty":True}`（存量 session 首轮建基线） |
| 3 | src/session.py | `_plan_fold` 计划真实变化处（`fc != _planned_fold or g != _planned_graduates`）顺带 `mark_system_dirty`——历史段形态真实变化（毕业顺移/折叠重排）= 前缀必断，断点清账零成本；**计划未变的纯追加轮不置** |
| 4 | src/llm_client.py | profile 能力位 `in_history_system` 读取（默认 False = 现状归一化行为） |
| 5 | src/agent.py | 轮初同步两点：`_sync_tools_schema_hash`（schema hash 变化=请求级前缀断 → 顺带置 dirty；首次调用只建基线不算断点）+ `session._in_history_system` 透传（切模型后下次 run 生效） |

**版本号跨重启延续**：append 生效文本带版本号（vN），`count` 随账本持久化——重启前 append 到 v2、重启后下一次 append 是 **v3 不重置**（重置会让重启首轮 append 的版本号回跳，引入一次多余的前缀变化）→ 跨重启前缀依然逐字节稳定，与 fold_count 持久化同属「restart 缓存稳定」家族（见 [折叠计划持久化](#折叠计划持久化fold_count--折叠粘性2026-08-31commit-7893bd5用户裁定)）。

**生效方式与首轮预期**：`/restart` 一次；重启后**首次投影**账本为空 → 走 `normalized 首建快照`（建基线），这一次断点是预期内的建账成本，之后进入正常三态循环。

## 可观测

`/context` 段落表上方显示 `system 段形态：**appended v2**（append-not-replace 账本；in_history_system=on）`；形态记入 _proj_stats.system_form（live+旁车都带）。byte-stable=全命中复用 / appended vN=追加且前缀保持 / normalized=归一化单条（断点清账）。

**跳变观察口径（施工收官后）**：改人设/钩子清单 → 形态 byte-stable → appended v1 跳变，`/stats` 折线对应位置**不再出现头部大断点**；毕业/折叠执行轮 → normalized（断点清账，预期内单断）；重启首轮 → normalized 首建快照（账本建基线，预期内）。

## usage 归一化（llm_call_log.normalize_usage）

各家缓存字段差异：GLM=`prompt_tokens_details.cached_tokens`，DeepSeek=`prompt_cache_hit_tokens`/`prompt_cache_miss_tokens`。写入 jsonl 前归一化为标准格式；读取侧 `cached_tokens_of()` 三级兜底（标准→DS hit→miss 推算），历史记录免迁移。

## provider 侧缓存坑（重要教训）

- **DeepSeek v4 system 规范化（2026-08-29 实锤，价差最大的坑）**：v4 后端对 messages 里**变化的 `role:system` 消息**做规范化处理（疑似前置/合并进缓存键），任一 system 内容变化（无论头部/中部/尾部）→ **全序列缓存断**（实测 6%，只残存头部 ~14k）。对策：动态注入（tail/钩子/before_turn）一律 **user role + `<system-reminder>` 标签**（已修，见上文「动态注入 user 化」）；**缓存价差：miss 单价 ≈ hit 的 30-50 倍**（官方账单 v4-flash 实测 hit ¥0.05/M vs miss ¥1.5/M = 30 倍），低命中时代价极大
- **tools 列表变化也全断（2026-08-29 实锤）**：messages 完全相同、tools 尾部 +1 工具 → 全断（实测 7%）。tools 在缓存序列最前。Agt 的 `refresh_workflow_tools` 是 `drop(wf_*)` + sorted(glob) 重注册——集合不变时每轮 byte-stable ✓；一次性动态注册（ensure_lsp 首调等）断一步后稳定，可接受。**勿在高频路径动态增删工具**
- **随机路由（2026-08-29 修正）**：旧判定「deepseek-v4-flash 随机分实例 → 命中恒 0」大概率是 system 规范化/tools 变化断裂的误判（当时未找到根因）——见下方实证。真随机路由无法客户端修，但先按三条铁律排查
- **per-token 隔离**：GLM 缓存按 api_token 隔离且容量有限 → 同 token 交错 react 长调用与 utility 短调用互相驱逐缓存 → **utility 必须独立条目+独立 token**；该类条目配 `"token_rotate": false`（sticky）。ModelScope 不吃缓存但按号限额度 → 多 token 预旋转分摊是刚需，保持默认 true。DeepSeek 曾疑同款 per-token 隔离——**2026-08-29 否证**（单 token 账号同样断，根因是 system 规范化）
- 判别：**单步深跌后立即恢复**=折叠事件（预期一次性成本，见 [t206 实证](#折叠事件与缓存命中t206-实证2026-08)）；**同轮连续两次深跌**=保命阀折叠目标太保守（见 [t228 实证](#轮内应急折叠保命阀t228-实证2026-08)）；骤降且与 utility 调用交错相关=驱逐；**DeepSeek 端持续低命中**=先查动态 system/tools 变化（见下方实证三铁律）。另注意：**折叠计划判阈的估算口径**——估算"以为达标"但实际超窗时，症状是新一轮初始 prompt 远超 75% 目标却折叠 0 轮（见 [估算与校准口径闭环](#估算与校准口径闭环tools-schema-补齐2026-08)）

### DeepSeek 缓存行为实证：v3 位置敏感 → v4 system 规范化（2026-08 两代后端）

#### 第一代实证（v3 后端，deepseek-chat 旧模型，2026-08-14 前有效）

**背景（用户怀疑）**：分层投影把 system 块分散在历史中间——怀疑 deepseek 端点默认把 messages 中所有 role:system 合并放到最前 → 规范化重排 → 缓存前缀断裂 → 命中率低。

**探针（probes/deepseek_cache_probe.py，当时后端）**：用模拟 agt 分层投影形态的 payload（system 分散中段 + 历史 reasoning_content + tool_calls 结构），5 组判别：

| 组 | 操作 | 结果 | 判定 |
|---|---|---|---|
| A 基线 | 同 payload 连发 2 次 | A1=0% → A2=91.5% | 缓存通道本身健康 |
| B 尾部追加 | hist + 一条 user | 90.8% | 前缀不变 → 跨请求命中 ✓ |
| C 中插 system | 历史中插新 system 块后重发 | C1=0% → C2=93.6% | 同 payload 正常 |
| D 位置重排（判别组） | S3 从中间挪到最前（其余字节完全不变） | D1(原位)=91.5% 命中 A；D2(挪前)=**0.0%** | **不做 system 合并** |
| E 去 reasoning | 历史 assistant 去掉 reasoning_content | E1(带)=91.5%、E2(去)=91.5% | reasoning 不参与缓存键 |

**v3 结论**：缓存按**原始消息序列位置敏感**、不合并 system；`reasoning_content` 不参与缓存键（历史 reasoning 放心回传）。**⚠️ 2026-08-29 起后端换代 v4，"不合并 system"结论已失效**（v4 对变化的 system 做规范化，见下）；"位置敏感/前缀匹配/reasoning 不参与"三条仍成立（v4 复测一致）。

#### 第二代实证（v4 后端，v4-flash/v4-pro，2026-08-29，13 轮探针链）

**触发场景**：comfy session t253——s0 冷启动后 s1-s3 命中仅 3-6%（8320/14080 恒定残段），而 glm-official 同投影 99.6%；用户自述 claude-code 里 deepseek 命中正常、别的时间段 Agt 也持续低命中。官方账单按小时对照：同 key 同日，cc（claude-code，00-07 点，单请求 2.5-6.7 万 tok）56-79% ✅、探针（21 点）87% ✅、**Agt（13-16 点，单请求 20-32 万 tok，81 请求 miss 1480 万）2-4% ❌**——账号/端点正常，问题特定于请求形态。

**排查链（probes/deepseek_v4_cache_probe2~13.py，逐步对齐变量全 99% 直到锁定）**：R2 真实投影重发/45s 间隔 ✓、R3 假 tools+真实投影 ✓、R4 增量（前缀 byte 同+尾部变）✓、R5/R7-R11 真实重建工具箱（99 个）/agent 消息形态（assistant+tool_calls+reasoning 回传+tool）/时序/参数/温度/OpenAI SDK 同栈 ✓——全部 99%。R12 复刻 agent 节奏（步进生长+**每步变化的 tail system**）→ **全 6% 复现**。R12b 变体矩阵锁定元凶：

| 尾部消息 | 内容 | 增量命中 |
|---|---|---|
| system | 固定 | 99% ✅ |
| system | 变化 | **6% ❌（恒定 14,080 残段）** |
| user | 变化 | 99% ✅ |

R13 机制判别：E3 头部 system 变化同样全断（5%，**位置无关**，"per-system 独立分层"假说被否定）；E5 **tools 尾部 +1 工具也全断**（7%，messages 全同）。

**行为模型（工程可依赖的三条铁律）**：

```
缓存序列 ≈ [tools] + [规范化的 system 块（疑前置合并）] + [其余消息原序]，前缀匹配
① 任何 system 消息变化（无论位置）→ 全断
② tools 列表任何变化（哪怕尾部 +1）→ 全断
③ user/assistant 变化 → 只断其位置之后，前缀照常命中
```

（"重排合并" vs "级联分层"两种机制解释在全部实验上等价，外部不可再分；行为模型已足够指导工程。）

**修复（当天落地）**：动态注入（tail 合并消息/钩子旁注/before_turn hint）role system → **user**，`<system-reminder>` 内容包裹保留——对齐 Claude Code 线上协议（其动态注入本就是 user role，故 cc 在 v4 上 79% 正常）。端到端验证：修复形态三步步进 99/99/99（修复前同形态 6%）。

**候选根因旧案销案**：multi-token 轮换 per-token 隔离——**否证**（单 token 账号同样断）；TTL——**否证**（45s 重发 99%，且断裂与间隔无关）；"随机路由"——大概率误判（见缓存坑条目）。

**成本量级**：comfy session 16 点段 81 请求 miss 1480 万 tok ≈ ¥22/小时输入费；修复后按 90%+ 命中（miss 价 30 倍于 hit）输入费降约一个量级。GLM 的 miss/hit 价差约 4 倍——DeepSeek 对缓存的敏感度比 GLM 高一个数量级，长会话优先保证 DeepSeek 前缀稳定。

> 探针族留存 `probes/deepseek_cache_probe*.py`（v1=五组判别、2~13=R 系列变量对齐链），读取 models.json 的 deepseek profile 直连官方端点，`prompt_tokens_details.cached_tokens`/`prompt_cache_hit_tokens` 读命中；DeepSeek 再换行为可复跑对照。⚠️ 探针必须放 `probes/`（**勿放 `tools/`——那是 script_tools 的插件扫描目录，import 即执行顶层代码**，曾致 agt 启动自动烧探针 token；全部探针已加 `__main__` 保护双保险）。

### 工具 schema 变化断点实证：tools 内部前缀匹配 + 64-token 块对齐 + 冷节点全 miss（2026-09-05，双端点探针）

**触发（用户请求）**：「测一下使用 fk-ds-v4-flash 和 deepseek 时候的缓存命中情况，比如在工具 schema 变化时，缓存会从哪里断开」——上方 v4 实证（R13 E5）只测过「tools 尾部 +1」且判「全断」，未测 tools **内部**的断点粒度，也没测中转层（flatkey）能否吃到缓存。

**探针**（`tmp/cache_probe_tools.py`）：固定 messages（system + 3 轮对话，~300 tok），只变换 tools 数组（2 个真实感工具 A/B 及变体），7 场景对照（DeepSeek 官方直连 api.deepseek.com，读 `prompt_cache_hit_tokens`）：

| 场景 | tools | prompt | hit | 断点解读 |
|---|---|---:|---:|---|
| S1 基线 | [A,B] | 662 | 0 | 首次全 miss |
| S2 完全重复 | [A,B] | 662 | 640 | 缓存生效（22=尾块不满 64 对齐） |
| S3 尾部追加 | [A,B,C] | 753 | **640** | **只 miss 新增（C 的 91 tok + 尾块）——前缀完整保留** ✅ |
| S4 恢复 | [A,B] | 662 | 640 | 缓存恢复 |
| S5 改第 1 个工具 description | [A′,B] | 652 | **0** | **从该工具起全断（含全部 messages）** |
| S6 改第 2 个工具 description | [A,B′] | 666 | **256** | **只保留工具 A 部分（256=4×64 块）** |
| S7 messages 尾部追加 | [A,B] | 678 | 640 | 增量命中 ✅ |

**三条规律**：

1. **缓存序列 = tools → system → messages**：tools 排在最前参与前缀缓存（与 v4 实证一致）；
2. **tools 内部同样是前缀匹配**：改第 N 个工具 → 从它断到结尾（其后工具与全部 messages 全部重算）；**尾部追加工具 → 只付增量 miss**（与追加消息同理）。⚠️ **细化 R13 E5 的「tools 尾部 +1 → 全断」字面口径**——受控探针（同脚本构造、字节级同前缀、复验稳定）下尾部 +1 只付增量；当时的全断观察疑受冷节点/序列化伪象干扰（冷节点现象当时未知，见下）。对 agt 的重定价：**会话中途追加新工具只付增量成本**（此前按全断预期管理）；但**修改已有工具 schema（加参数/改描述）仍是从该工具起全断**——300K 大会话一次重算按 miss≈hit 数十倍计价，**工具版本变更放新 session**；
3. **64-token 块对齐**：hit 恒为 64 的倍数（640/256），末尾不满一块的部分恒 miss（S2/S4 的 22 tok）。

**插曲：S3 首测 hit=0 是「冷节点」，不是断缓存**：S3 第一次跑出全 miss，差点误判「追加工具断全部」——复验 **[A,B,C] 连发 5 次全部稳定 hit=640**。结论：**DeepSeek 官方也是多实例部署、节点级缓存偶不共享**，撞上冷节点就一次性全 miss（之后 8 连发全是热节点）。与 ModelScope「随机路由吃不到缓存」同机制，官方概率低得多。**排障口径补充：单次全 miss ≠ 缓存规则破坏，连发复验再定性**。

**fk-ds-v4-flash（flatkey 中转）：缓存不可观测 ⚠️**：7 场景 + 重复调用 `cached_tokens` **恒 0**——中转只回 OpenAI 风格 usage，DeepSeek 的 `prompt_cache_hit/miss_tokens` 字段被剥掉。**无法证明它有没有缓存**，按「无缓存、全价计费」做预期管理（该渠道限时免费，损失可忽略）；若将来在 flatkey 跑**付费模型**做大上下文任务，缓存经济账按无缓存重算——大上下文优先官方直连或 glm-official。

> 探针留存 `tmp/cache_probe_tools.py`（DeepSeek 再换代可复跑对照；勿移入 `tools/`——插件扫描目录 import 即执行，见上方探针警告）。

## 相关页面

- [长期记忆](../features/longterm-memory.md) — episodic 召回（tail ambient `[epi·长期记忆]` 行来源）的检索流水线与演进
- [multi-agent](multi-agent.md) — 子 Agent assembly DSL（`|optional` 段默认不装配、`=on` 按需打开）与 reuse 隔离
- [运维与排障](../guides/ops.md) — /stats 页、投影转储、/context live 分段统计、常见错误对照
- [系统总览](../architecture/overview.md) — 模块地图、数据流
essages（system + 3 轮对话，~300 tok），只变换 tools 数组（2 个真实感工具 A/B 及变体），7 场景对照（DeepSeek 官方直连 api.deepseek.com，读 `prompt_cache_hit_tokens`）：

| 场景 | tools | prompt | hit | 断点解读 |
|---|---|---:|---:|---|
| S1 基线 | [A,B] | 662 | 0 | 首次全 miss |
| S2 完全重复 | [A,B] | 662 | 640 | 缓存生效（22=尾块不满 64 对齐） |
| S3 尾部追加 | [A,B,C] | 753 | **640** | **只 miss 新增（C 的 91 tok + 尾块）——前缀完整保留** ✅ |
| S4 恢复 | [A,B] | 662 | 640 | 缓存恢复 |
| S5 改第 1 个工具 description | [A′,B] | 652 | **0** | **从该工具起全断（含全部 messages）** |
| S6 改第 2 个工具 description | [A,B′] | 666 | **256** | **只保留工具 A 部分（256=4×64 块）** |
| S7 messages 尾部追加 | [A,B] | 678 | 640 | 增量命中 ✅ |

**三条规律**：

1. **缓存序列 = tools → system → messages**：tools 排在最前参与前缀缓存（与 v4 实证一致）；
2. **tools 内部同样是前缀匹配**：改第 N 个工具 → 从它断到结尾（其后工具与全部 messages 全部重算）；**尾部追加工具 → 只付增量 miss**（与追加消息同理）。⚠️ **细化 R13 E5 的「tools 尾部 +1 → 全断」字面口径**——受控探针（同脚本构造、字节级同前缀、复验稳定）下尾部 +1 只付增量；当时的全断观察疑受冷节点/序列化伪象干扰（冷节点现象当时未知，见下）。对 agt 的重定价：**会话中途追加新工具只付增量成本**（此前按全断预期管理）；但**修改已有工具 schema（加参数/改描述）仍是从该工具起全断**——300K 大会话一次重算按 miss≈hit 数十倍计价，**工具版本变更放新 session**；
3. **64-token 块对齐**：hit 恒为 64 的倍数（640/256），末尾不满一块的部分恒 miss（S2/S4 的 22 tok）。

**插曲：S3 首测 hit=0 是「冷节点」，不是断缓存**：S3 第一次跑出全 miss，差点误判「追加工具断全部」——复验 **[A,B,C] 连发 5 次全部稳定 hit=640**。结论：**DeepSeek 官方也是多实例部署、节点级缓存偶不共享**，撞上冷节点就一次性全 miss（之后 8 连发全是热节点）。与 ModelScope「随机路由吃不到缓存」同机制，官方概率低得多。**排障口径补充：单次全 miss ≠ 缓存规则破坏，连发复验再定性**。

**fk-ds-v4-flash（flatkey 中转）：缓存不可观测 ⚠️**：7 场景 + 重复调用 `cached_tokens` **恒 0**——中转只回 OpenAI 风格 usage，DeepSeek 的 `prompt_cache_hit/miss_tokens` 字段被剥掉。**无法证明它有没有缓存**，按「无缓存、全价计费」做预期管理（该渠道限时免费，损失可忽略）；若将来在 flatkey 跑**付费模型**做大上下文任务，缓存经济账按无缓存重算——大上下文优先官方直连或 glm-official。

> 探针留存 `tmp/cache_probe_tools.py`（DeepSeek 再换代可复跑对照；勿移入 `tools/`——插件扫描目录 import 即执行，见上方探针警告）。

## 相关页面

- [长期记忆](../features/longterm-memory.md) — episodic 召回（tail ambient `[epi·长期记忆]` 行来源）的检索流水线与演进
- [multi-agent](multi-agent.md) — 子 Agent assembly DSL（`|optional` 段默认不装配、`=on` 按需打开）与 reuse 隔离
- [运维与排障](../guides/ops.md) — /stats 页、投影转储、/context live 分段统计、常见错误对照
- [系统总览](../architecture/overview.md) — 模块地图、数据流
## render_chars.db 的架构边界：db=加载格式，内存=查询存储（2026-12-06）

sessions 根下的 `render_chars.db`（WAL）现承载五类表：`render_chars`（渲染字符缓存）、`step_rsn`/`turn_rsn`（reasoning 入表，commit 2113295）、`toollog`+`tl_meta`（toollog 入表，commit 9954695）、`fp_ratio`（指纹×模型 token/char 系数表，commit 0b3a184——见 [指纹×模型系数表](context-engine.md#后记二指纹模型-tokenchar-系数表跨卡复用时-est-预判精度修正2026-12-06-同日收官commit-0b3a184用户提案)）。

**必须守住的边界语义**（勿误读为"投影查表"）：

- **db 是持久化/加载格式，不是查询期存储**。启动时 `_store_fill_from_db` / `_fill_reasoning_from_db` 一次性 SELECT 全表灌进**内存映射**（store.data / turns 的 step.reasoning）；投影热路径（`toollog.get/view`、`_steps_to_messages`）查的始终是**内存 O(1) 字典**，全程不碰 db。
- 实测依据（生产 28982 条，20 万次查询微基准）：内存 dict 查 **387 ns/次** vs SQLite 逐条查 **22.17 µs/次**——查 db 慢 **57×**。若把投影改成查表：启动省 0.6s，但每轮投影多花 ~0.44ms、2591 轮全投影 1.15s，越用越亏。
- 入表的收益点在**启动建映射**：toollog 冷读 47.05s → db 0.57-0.79s（~60-82×）；reasoning 剥离后 events.jsonl 54MB → ~10MB、load 13.27s → 6.27s（2.12×）。
- 写侧双写：`record` = db INSERT OR REPLACE + 内存 + jsonl append（jsonl 保留：dashboard 回填/可读存档/回退兜底）；step/turn_end 事件带 `rsn`/`arsn` 标记 + `rsn_k`/`arsn_k` 键、不内联 reasoning（旧档无标记照常从 events 回放，双轨兼容）。
- `tl_meta`：`done`（迁移完成标记，下次启动查表跳过 jsonl 解析）+ `pos`（字节水位——迁移后旧进程仍只写 jsonl，db 模式每次 load 按 pos 增量补扫）。备份 `toollog.jsonl.bak` 用 copyfile（copy2 的 copystat 在 Windows 锁源文件丢行）。
- **`fp_ratio` 是例外：它不走"灌内存"模式**——低频（每模型每指纹一行）且查询点在 est 预判（非投影热路径，一次预判一次查），故 `_fp_ratio_get/_put` 直接走 db 连接；单行 SELECT/INSERT，量级可忽略。与上一条边界不冲突（热路径仍是内存）。

