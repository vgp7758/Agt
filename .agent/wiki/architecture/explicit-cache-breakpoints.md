# 显式缓存断点（prompt_cache_breakpoint）· 选点纪律与轮边界漂移治理（2026-12，方案待裁定）

> 2026-12 缓存低命中排查轮沉淀。断点本身是 provider 侧概念（网关按位置连续匹配前缀），本页记录「打在哪 / 什么时候打」两条纪律，以及本轮实证推翻的旧假设。投影装配语义见 [上下文引擎](context-engine.md)，诊断工具见 [cache_breakpoint](../features/cache-tools.md)。

## 机制与触发（2026-12-06 引入）

- `src/llm_client.py` L737-745：两种触发——① `llm.prompt_cache_mode == "explicit"`（OpenAI GPT-5.6+ 官方完整显式缓存）；② `llm.prompt_cache_breakpoints == True`（**只打标记**模式，basalt/Strata 等待支持 options 的 provider 铺路：标记当前被忽略，PR 落地后按语义边界识别，渐进增强零破坏）。**只发开关不打卡不生效**。
- `src/session.py` `_apply_explicit_cache_breakpoints`（L3328，装配出口 L2464 调用）：在选中消息的**内容块**上挂 `{"mode": "explicit"}` 的 `prompt_cache_breakpoint`（content 为 str 时先转成单 text 块数组；已是 list 则挂末块）；幂等跳过已标记消息；**最多 2 个断点**（官方上限 4）。

## 当前选点与 Bug①

设计选点纪律（用户裁定「按稳定段边界自动打」）：

| 断点 | 设计意图 | 现状 |
|---|---|---|
| ① | 第一条 system 末尾（人设 + rules + system ledger，byte-stable / append 前缀） | 符合 |
| ② | **当前轮 user 之前的最后一条**末尾（= 折叠历史段尾部，档位 append-only 时稳定） | **实际打在 user 消息本身**（Bug①） |

- 候选索引来源：`self._cache_user_end_idx`（`src/session.py` L3118，在 `user_message` 段装配后记为 `len(msgs)`）；L3360 `j = min(uend, len(msgs)) - 1` 取「user 之前最后一条」。但 `user_end_idx` 是 user 段**之后**的边界，减 1 正落在 user 上——与注释语义不符。
- 后果：选点纪律里「跳过当前轮 user / steps / tail / recent_file（每轮必变，打了也不会命中，白烧写入费）」被自己破坏，断点② 本轮就截短了可命中前缀。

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
| t2593→2594 | 1/332 | **SOS 摘要自身变了**（覆盖 1~2261 轮 → 1~2226 轮，倒退） |

**两条真凶**：

1. **ltm 段位置漂移（5/8 边界）**：默认装配 `system → rules → history → ltm → user_message → steps → recent_file → tail`（`src/session.py` `_DEFAULT_ASSEMBLY_PLAN` L1617-1626），ltm 被 history 隔开。轮边界时上一轮并入 history → ltm 右移一轮 → 前缀在 ltm 旧位置断裂。旧注释「ltm 靠后，变化时爆炸半径小」实测反了：**每轮都付一次全量历史重写**，代价远高于偶尔改一次记忆。
2. **上一轮 user 带 before_turn hint**：`_seg_msgs_user_message`（L1805-1832）把 `_before_turn_hint` merge 进当前轮 user content；归档轮渲染的是裸 user 文本 → 同一轮 user 前后形态不一致。hint 只影响本条（本就在未命中区），但跨轮比较时被放大成「上轮 user 之后必变」。

**附带发现（未查）**：t2593→t2594 的 SOS 摘要覆盖范围倒退（2261 → 2226 轮），该轮 s0=0%，疑似重启后档位重定型/回退，待单独排查。

## 用户洞察：断点移动必须提前一轮（Strata 语义）

用户原文要点：在「断点会移动」的那一次请求里再带上移动后的断点**已经晚了**——本次请求的断点移动，网关要到下一轮才能吃到缓存，本次请求网关并不知道断点已移动。

- **正确姿势**：对会发生断点移动的请求，先按**原形态**发一次请求（把断点固化进网关），再正式应用新的投影形态。
- **对应 ltm 场景**：断点恒打「上一轮 user」时，其绝对位置每轮前移一轮，而那个位置在上一轮请求里从未被标记过 → 必然 miss。所以断点必须**提前一轮预置**。

## 三层修复方案（已提交用户拍板，尚未施工）

| 层 | 改动 | 收益 | 风险 |
|---|---|---|---|
| **A. ltm 前移** | 装配清单改 `system → rules → ltm → history → user_message → …`（ltm 移到 history 之前） | 消除每轮 5/8 概率的位置漂移；失效只在「写记忆」时发生，频率远低于轮边界 | 装配顺序变更，需重跑投影回归 |
| **B. hint 稳定化** | 归档轮渲染时把 `_before_turn_hint` 一并还原（存 Turn 字段） | 上轮 user 内容前后一致，断点可安全落在「上轮 user」 | 每轮多存几十~几百字 |
| **C. 断点预置** | 每次请求打两处：`上轮 user 处`（给下一轮用）+ `当前轮 user 处`（给本轮 s1+ 用）；同时修 Bug①（注释写「user 之前」、实际打在 user 上） | 实现「提前一轮固化断点」 | 断点上限 4，现用 2，够 |

**预期**：A+B+C 全做后，轮边界 s0 共同前缀应从 ~40K token 延伸到上一轮 user（甚至历史段末尾），s0 命中率 21% → 80%+；s1 起维持 95%+。

## 相关页面

- [上下文引擎 · 投影总览与前缀缓存三层优化](context-engine.md)
- [cache_breakpoint · 结构性 miss 的错位对齐速判](../features/cache-tools.md)
- [DeepSeek 缓存三铁律（system/tools 变化全断）](context-engine.md)
