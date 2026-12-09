# 显式缓存断点（prompt_cache_breakpoint）· 选点纪律与轮边界漂移治理（2026-12，A/B/C 施工 + 4 断点定稿）

> 2026-12 缓存低命中排查轮沉淀。断点本身是 provider 侧概念（网关按位置连续匹配前缀），本页记录「打在哪 / 什么时候打」两条纪律，以及本轮实证推翻的旧假设。投影装配语义见 [上下文引擎](context-engine.md)，诊断工具见 [cache_breakpoint](../features/cache-tools.md)。
> **2026-12-06 施工收官**：施工牌 p_880e6833 落地 A（ltm 前移）+ B（hint 固化）+ C（断点预置/预热语义）；同日二轮按用户裁定把断点方案从 3 个定稿为 **4 个（= 官方上限）**——新增「上轮 answer」+「倒数第二条 assistant」两锚，commit `50900ac`。下方「三层修复方案」已更新为落地对照。

## 机制与触发（2026-12-06 引入）

- `src/llm_client.py` L737-745：两种触发——① `llm.prompt_cache_mode == "explicit"`（OpenAI GPT-5.6+ 官方完整显式缓存）；② `llm.prompt_cache_breakpoints == True`（**只打标记**模式，basalt/Strata 等待支持 options 的 provider 铺路：标记当前被忽略，PR 落地后按语义边界识别，渐进增强零破坏）。**只发开关不打卡不生效**。
- `src/session.py` `_apply_explicit_cache_breakpoints`（装配出口调用）：在选中消息的**内容块**上挂 `{"mode": "explicit"}` 的 `prompt_cache_breakpoint`（content 为 str 时先转成单 text 块数组；已是 list 则挂末块）；幂等跳过已标记消息；**最多 4 个断点**（= 官方上限，二轮从 3 个上调）。
- **日志形态（合并，commit `c18a535`，随 v0.35.23 发布）**：原先每标记一条刷一行（一轮 4 条），改为**一条汇总**——`显式缓存断点：已标记 4 处 #0(system) #1(user) …`（idx+role 列表）；断点选点本身不变，纯可观测性收敛。

## 当前选点（2026-12-06 二轮定稿·4 断点 = 官方上限）

| 断点 | 落点 | 语义 |
|---|---|---|
| ① | 第一条 system 末尾 | 人设 + rules + ltm + system ledger，byte-stable / append 前缀 |
| ② | **上轮 user**（history 段最后一条 user，`_cache_history_user_end_idx`） | 跨轮稳定锚——上一轮它作为「当前轮 user」打过断点，本轮平移进 history 后**同一条消息同一字节**（hint 已固化），网关天然已缓存该前缀 → 本轮 s0 直接命中（预热语义） |
| ③ | **上轮 answer**（history 段最后一条 answer，`_cache_history_answer_end_idx`） | 与上轮 user 组成**相邻双锚**，覆盖上一轮 user→steps→answer 完整形态（用户裁定：user 和 answer 各一个断点）；role=assistant 且 content 为非空 str（steps 里 content=None 的 assistant 排除）；实测跨步逐字节一致 |
| ④ | **倒数第二条 assistant**（steps 区 `asst_idxs[-2]`） | 轮内滚动稳定锚：末条 assistant 被 tail bucket 注入动态状态（当前时间/团队看板）→ 不稳定；倒数第二条已冷却、实测 8/8 跨步一致 |

**Bug① 已修**：旧实现 `j = min(uend, len(msgs)) - 1` 的注释写「user 之前的最后一条」，但 `user_end_idx` 是 user 段**之后**的边界，减 1 正落在 user 上——注释与落点不符。施工后转正为断点②「上轮 user」的预热语义（不再是「跳过 user」的意外违反）。

**预热洞察落地（用户裁定）**：断点移动的那次请求才带新断点**已经晚了**——网关本次不知道新位置。方案不是额外发请求，而是**每轮都打全部 4 个断点**：上一轮的「当前轮 user / answer」= 这一轮的「上轮 user / answer」，同一条消息同一字节，网关天然已缓存该前缀 → 本轮 s0 直接命中，无需额外预热请求。

**二轮演进（用户裁定 2026-12-06）**：初版 3 断点（system / 上轮 user / 当前轮 user）→ 用户要求「最后一个断点落在倒数第二条 assistant」→ 中间态 3 断点（system / 上轮 user / 倒数第二条 assistant）→ 再追加「上轮 answer」成终版 **4 断点**（用满官方上限）。新增字段 `_cache_history_answer_end_idx`（`_walk_plan` 计算），`_apply_explicit_cache_breakpoints` 候选集改为 system / 上轮 user / 上轮 answer / 倒数第二条 assistant，去重排序 + 幂等。详见下方「二轮定稿」节。

## 为什么不打在末条 assistant —— 动态注入点实证（2026-12，用户质疑）

**用户质疑**：「最后一个断点在当前轮 user 吗？不应该是最后一个 assistant 吗？」——直觉是打在更靠后的 assistant 能命中更长前缀。

**结论：不能打末条 assistant，因为它每步都在变（动态注入点）。** 断点语义是「这条消息及之前是可复用前缀」，打得越靠后前缀越长，**前提是那条消息在下次请求中逐字节不变**——末条 assistant 恰恰相反。

**实证（t2593 s2→s3 相邻两步逐字节比对，投影 dump）**：

| 消息 | s2 形态 | s3 形态 | 一致？ |
|---|---|---|---|
| `[294] assistant` | reasoning 2668 字 | reasoning 2668 字 | ✅ |
| `[296] tool` | 2939 字 | 2939 字 | ✅ |
| **`[297] assistant`（s2 末条）** | reasoning 253 字，head=`当前状态：[当前时间] 12:26:36 Sunday…` | reasoning 72 字，head=`Wiki 补记完成…` | ❌ 逐字节匹配=0 |
| 新末条 `[300] assistant`（s3） | — | reasoning 14076 字，head=`当前状态：[当前时间] 12:27:09 Sunday…` | 动态转移 |
| `[299] tool` | 6491 字 | 4469 字 | ❌ tail reminder 并入末条 content |

**根因**：tail bucket 的动态状态（当前时间 / 团队看板 / 后台任务等）经 `_apply_reasoning_bucket`（src/session.py L3195，`tail_mode=reasoning`）注入到**最后一条 assistant** 的 `reasoning_content` 前缀（`"当前状态：{result}\n"+原文`）。每多一步注入点就后移一条：上一步末条 assistant 失去注入、内容变化，新末条获得注入、内容也变化。末条 tool 同理（tail reminder 并进末条 content 数组）。这正是选点纪律「跳过 tail / 只打倒数第二条 assistant」的原因。

**三类候选的跨轮稳定性对照**：

- **user / answer（history 段尾部）= 跨轮稳定锚**：本轮 user 下一轮平移成「上轮 user」（断点②），本轮 answer 平移成「上轮 answer」（断点③）。B 修复（hint 固化进 `Turn.before_turn_hint`）后逐字节一致 → 预热链：上一轮的 user/answer = 本轮的断点②/③，同一条消息同一字节，网关天然已缓存。
- **倒数第二条 assistant = 轮内滚动稳定锚**：末条被 tail 注入每步变，倒数第二条已冷却、8/8 跨步一致 → 断点④。
- **末条 assistant / tool = 每步漂移**：永远追不上，打了必断。
- **steps 区 tool results = 轮内 append-only 稳定，跨轮必断**：轮边界时整段进历史重渲染（reasoning 瘦身 + rcap 截断）。

**用户直觉辨析**：「打更靠后的 assistant 命中更长前缀」在**轮内**成立（steps append-only），但那个收益 provider 的自动前缀缓存已经吃到（s2 起 96–99%）；显式断点真正要解决的是**轮边界 s0 的崩塌**，而那只能靠跨轮稳定的 user/answer 锚——所以落点是对的。

**口诀（二轮定稿）**：
```
断点① system              ← 恒定
断点② 上轮 user            ← 跨轮稳定锚（本轮 s0 命中点）
断点③ 上轮 answer          ← 与上轮 user 相邻双锚，覆盖上一轮完整形态
断点④ 倒数第二条 assistant  ← 轮内滚动稳定锚（末条被 tail 注入，倒数第二条已冷却）
末条 assistant/tool       ← 动态注入点，每步变，绝不能打
```

## 轮边界实证：8 个边界逐字节比对（2026-12 排查轮）

**方法**：临时开投影转储，对相邻轮 dump 做**共同前缀消息数**比对；另从 `llm_calls.jsonl` 按 (turn, step) 统计 `cached_tokens / prompt_tokens`（scene=`react·_main_`、outcome=ok）。临时探针 `_bp_probe.txt` 用完已删除。

| 边界 | 共同前缀 | 分叉点 |
|---|---|---|
| t2587→2588 | 193/248 | **ltm 段**（a=长期记忆 system，b=上一轮 user） |
| t2588→2589 | 248/259 | **ltm 段** |
| t2590→2591 | 267/280 | **ltm 段** |
| t2591→2592 | 280/286 | **ltm 段** |
| t2592→2593 | 286/292 | **ltm 段** |
| t2586→2587 / t2589→2590 | 3/194 · 4/267 | 更早处（历史段重排） |
| t2593→2594 | 1/332 | **SOS 摘要自身变了**（覆盖 1~2261 轮 → 1~2226 轮，倒退）→ 见下方诊断 |

**两条真凶**：

1. **ltm 段位置漂移（5/8 边界）**：旧默认装配 `system → rules → history → ltm → user_message → steps → recent_file → tail`，ltm 被 history 隔开。轮边界时上一轮并入 history → ltm 右移一轮 → 前缀在 ltm 旧位置断裂。旧注释「ltm 靠后，变化时爆炸半径小」实测反了：**每轮都付一次全量历史重写**，代价远高于偶尔改一次记忆。→ A 已修（ltm 前移）。
2. **上一轮 user 带 before_turn hint**：`_seg_msgs_user_message` 把 `_before_turn_hint` merge 进当前轮 user content；归档轮渲染的是裸 user 文本 → 同一轮 user 前后形态不一致。hint 只影响本条（本就在未命中区），但跨轮比较时被放大成「上轮 user 之后必变」。→ B 已修（hint 固化到 `Turn.before_turn_hint`，`_user_content` 统一拼回）。

## SOS 摘要覆盖轮次倒退诊断（t2593→2594，设计行为非 bug）

**现象**：t2593→2594 共同前缀 1/332，该轮 s0=0%，SOS 摘要覆盖范围从 1~2261 轮**倒退**到 1~2226 轮。初查疑为「重启后档位重定型/回退」。

**结论（已查清）**：12:44 模型 basalt → proxy 切换触发。**每个 provider 有独立的 tier 建档文件（`tier_<provider>.json`）**，切模型时采用该模型自己的建档值——日志实锤「档位建档已采用：proxy（sos=2226）」vs basalt（sos=2261）。SOS 摘要覆盖轮次随建档值变化，故覆盖范围「倒退」是**切换模型采用该模型建档的旧 sos 值**，覆盖范围随之变化，**属设计行为，非 bug**。

**代价**：切换轮 s0 缓存全丢（SOS 段 + 其后全部前缀变化），与「模型切换重定型」同类——不是本次断点治理能消除的，也不该消除（切模型本就重定型）。诊断口诀补记：`cached` 在轮边界掉点且分叉在 SOS 摘要开头 → 先看该轮是否切了模型/采用了新的 tier 建档值，是则设计行为，不必按 bug 追。

### 后记：指纹去名后——同参不同名模型切换不再换建档（2026-12-06）

上节「每个 provider 有独立 tier 建档文件、切模型即采用该模型自己的建档值」在 **2026-12-06 后收窄为「按投影参数区分」**：`_profile_fingerprint` 去模型名（只剩 `vision|window`），`_decide_switch_shape` 在当前 provider 无建档/指纹不符时扫 sibling `tier_*.json` 找同指纹建档复用（含 est 校验、源超窗拒收/同名排除）。详见 [上下文引擎 · 指纹去名 + 跨 provider 同参建档复用](context-engine.md)。

**对断点诊断的三条更新**：

| 情形 | 结果 |
|---|---|
| 切到**同参**（同窗口 + 同视觉位）的另一张卡片 | 指纹相同 → **复用建档 → SOS 覆盖轮次不变**；t2593→2594 式「SOS 摘要倒退 35 轮」不会再由「换个模型名」触发 |
| 切到参数**真的不同**（窗口/vision 位变） | 指纹不符 → 目标自算 → 覆盖轮次可能变（设计行为，照旧口径） |
| 目标无建档、源 provider **曾超窗拒收** | 该源被排除在复用之外 → 不采用其建档 → 重算 |

**诊断口诀补一句**：`cached` 在轮边界掉点且分叉在 SOS 摘要开头时——① 先看**参数**是否真的变了（窗口/vision 位），② 再看是否因**超窗拒收排除**导致没复用上建档；两者都不是才按 bug 追。

## 用户洞察：断点移动必须提前一轮（Strata 语义）

用户原文要点：在「断点会移动」的那一次请求里再带上移动后的断点**已经晚了**——本次请求的断点移动，网关要到下一轮才能吃到缓存，本次请求网关并不知道断点已移动。

- **正确姿势**：对会发生断点移动的请求，先按**原形态**发一次请求（把断点固化进网关），再正式应用新的投影形态。
- **落地方案（比额外发请求更优）**：每轮打 4 个断点，用「上一轮 user/answer = 本轮上轮 user/answer」的天然同一条消息完成预热（见「当前选点」节）。

## 三层修复方案 → 落地对照（施工牌 p_880e6833，2026-12-06 收官）

| 层 | 改动 | 落地位置 |
|---|---|---|
| **A. ltm 前移** | 装配清单改 `system → rules → ltm → history → user_message → …`（ltm 移到 history 之前） | `session._DEFAULT_ASSEMBLY_PLAN` + `multiagent._ASSEMBLY_SEG_ORDER` 同步；失效只在「写记忆」时发生 |
| **B. hint 稳定化** | `Turn` 新增 `before_turn_hint` 字段，投影收割后固化并落 `turn_end` 事件；`_user_content` 对历史轮同款拼回 | `_seg_msgs_user_message` 收割固化、`_user_content` 统一拼接、`_turn_end_event`/`_replay_events` 落盘回填；旧档无字段→空串 |
| **C. 断点预置** | 每次请求打 **4 处**（二轮定稿）：system / 上轮 user / 上轮 answer / 倒数第二条 assistant；修 Bug①（注释「user 之前」、实际打在 user 上→转正为预热断点） | `_walk_plan` 记 `_cache_history_user_end_idx` + `_cache_history_answer_end_idx`，`_apply_explicit_cache_breakpoints` 四断点 + 幂等 + 去重 |

**验证**：见 `test/test_cache_boundaries.py`（44/44：ltm 位置 / hint 一致 / 4 断点落点 / 预热语义 / 旧档兼容 / 幂等 / 轮末回退）；`test_explicit_prompt_cache.py` 23/23；其余 4 套回归 16+25+42+13 全绿；py_diag 无诊断。真实 dump（t2593_s3，清洗旧标记后）落点 `[0, 286, 291, 297]` = 期望 `[system, 上轮user, 上轮answer, 倒数第二条assistant]`。详见下方「二轮定稿」节。

## 二轮定稿：倒数第二条 assistant + 上轮 answer + 真 bug 修复（2026-12-06，commit `50900ac`）

**用户裁定链**：初版 3 断点 → 用户「把最后一个断点落在倒数第二条 assistant」→ 再追加「上轮 answer」→ 终版 **4 断点 = 官方上限**。断点②③④ 覆盖上一轮 user→steps→answer 完整形态 + 当前轮 steps 的滚动稳定锚。

**真 bug（真实 dump 验证才暴露，单测覆盖不到）**：轮末 `_current=None` 时 steps 区为空，断点④ 回退逻辑会误打在末条 **tool** 上（不是 assistant）。构造场景都有 `_current`，单测抓不到。修法：回退时确认 `uend-1` 确实是 user 消息才打，否则不打。

**验证**：`test_cache_boundaries` 44/44、`test_explicit_prompt_cache` 23/23，其余 4 套回归 16+25+42+13 全绿；py_diag 无诊断；真实 dump（t2593_s3）落点 `[0, 286, 291, 297]` 与期望一致。

**生效方式（重要边界）**：`/restart` 后生效。当前 basalt/Strata 是 **mark-only 模式**（标记发过去被静默忽略），所以本次改动**暂时不改变命中率**——它是为 Strata 显式缓存 PR 落地后按语义边界识别做的**应用层准备**。当前命中断点仍由 provider 自动前缀缓存决定（A+B 的 ltm 前移 + hint 固化已在上一轮生效）。

**遗留**：施工牌要求的线上实测「280→286+ / s0 命中 21%→90%+」未做——工作区无历史投影 dump / `llm_calls.jsonl`（旧探针已删），已用离线投影对比 + 真实单轮 dump 落点验证替代；真实命中率跃升需 `/restart` 后新轮 + 开投影转储确认。

## 相关页面

- [上下文引擎 · 投影总览与前缀缓存三层优化](context-engine.md)
- [cache_breakpoint · 结构性 miss 的错位对齐速判](../features/cache-tools.md)
- [DeepSeek 缓存三铁律（system/tools 变化全断）](context-engine.md)
## Strata 上游 PR 草案要点（原 docs 草案已删，2026-12-06 留档）

原 `docs/strata-explicit-cache-breakpoint-pr.md`（未跟踪、唯一副本）按用户裁定删除，要点留档于此，供日后向 `Niko1221/Strata`（MIT）投稿时取用：

**问题（实测 basalt-5060）**：Strata `--serve` 会话缓存以整条渲染 token 序列为会话状态（`conversations.best()` / SSD `ssd_best()` 的 `ssd_lcp` 逐 token LCP），checkpoint 按固定间隔 `--prompt-cache-every 16384` 打点、不知语义边界。agent 投影尾部含易变块（时间戳/动态状态/当前轮 steps）时命中被卡死：实测 prompt 258946→294494 而 cached_tokens 恒 48993，3 万+ 增量全部重新 prefill（640-740 tok/s ≈ 45s/次）。

**协议（复用 OpenAI 官方字段）**：请求级 `prompt_cache_options:{"mode":"explicit"}` + 内容块级 `{"type":"text","text":"...","prompt_cache_breakpoint":{"mode":"explicit"}}`；语义=该块及之前为可复用前缀。Strata 只需实现内容块级标记。兼容性实测：Strata 0.1.66 对带标记请求均 HTTP 200 静默忽略——客户端先上线标记、服务端 PR 落地后自动生效（渐进增强零破坏）。

**服务端改造点（src/program/generate.cpp）**：① 解析阶段收集带标记块、记录渲染 token 偏移（标记块不参与 chat template；多断点取最后一个）；② 带断点请求在断点偏移处强制打 pinned checkpoint，参与 `conversations.best()` 匹配且不随尾部失效；③ LCP 匹配前把候选与 prompt 各截断到自身断点再比（易变尾部不再影响命中）；④ 可选：usage 回报 cached_tokens。边界：断点偏移超 max_context 或前缀 < `--ssd-park-min-tokens` 则忽略按现状。

**验证**：单元层确认渲染 token 不含标记文本；集成层同会话连发 6 步、每步尾部注入不同 reminder——改前 cached 恒定、改后应 ≈ prompt_tokens - 易变尾部；回归 `--prompt-cache-every`/SSD park LRU/图片路径不变。


