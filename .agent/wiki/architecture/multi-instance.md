# 多 agt 实例组网（remote_instance_id 工具路由）

> v0.20.x 引入。一台机器上的 agt 实例可以把另一台机器上的 agt 实例当"远程工具箱"用。
> 调用方式两代：2026-09-06 ~ 2026-10-10 为「任意工具 arguments 带 `remote_instance_id`（前名 `server_id`，旧名仍兼容）即路由」；**2026-10-11 起普通工具 schema 不再暴露路由参数——远端调用统一显式走 `remote_call_tool(remote_instance_id, name, arguments)`**（执行侧路由分支保留为兼容层，旧形态调用仍路由）。见 [路由参数退役章节](#统一走-remote_call_tool普通工具路由参数退役2026-10-11用户裁定commit-212f33a)。

## 一图流

```
本地实例（9000，自我迭代）                     远程实例（192.168.1.2:8000，ComfyUI）
─────────────────────────                    ─────────────────────────
模型输出：                                      POST /api/tool/exec
edit({"remote_instance_id":"comfy",   ──────▶  {name:"edit", arguments:{path,...}}
       "path":"src/x.py", ...})                 ↓ 查工具箱 → 同步执行
  ↓ Agent._exec_tool 拦截                        （file_version / py_auto_diag
  ↓ pop("remote_instance_id") → route_remote_call  在远程侧自然生效）
  ← [remote:comfy] ✅ 已替换 1 处        ◀────── {ok:true, result:"✅..."}
  （作为 tool result 进本地上下文）
```

## 设计决策

| 决策 | 理由 |
|---|---|
| **路由标记放 arguments 而非 tool_calls 顶层** | 顶层结构由 provider 的结构化输出头解析，自定义字段被静默丢弃；arguments 是模型自由生成的 JSON，任何字段保真传输 |
| **参数名 remote_instance_id（2026-09-06 改名，用户提案）** | 旧名 server_id 极易与工具自身/MCP 同名参数撞名——remote_* 管理族正是实证（`remote_connect(server_id=..., url=...)` 被路由拦截吃掉曾致死循环，见下）；新名与任何已知工具/MCP 参数不重名，且**全工具 schema 自动注入**让模型每次调用都看得见，撞名隐患从机制上根除 |
| **工具级直执行**（新 REST 端点）而非消息驱动 | 远程不跑 LLM、不进对方 session——纯"手"（要对方带上下文干活用 WS 消息驱动，二者互补） |
| **路由标记是元数据** | pop 后不进远程参数、不进 toollog 存档（记录纯工具参数） |
| **file_version 跨实例语义** | file_version 由远程进程内部 read→edit 自动配对跟踪——对同一远程文件持续带同一 remote_instance_id，乐观锁天然成立（写进 schema 注入描述与 SYSTEM 注入文案） |
| **信任模型** | 与 /api/status、WS 一致（局域网）；/api/tool/exec 无增量风险——WS 消息本就能驱动任意行为 |

## 路由参数改名 remote_instance_id + 全工具 schema 自动注入（2026-09-06，用户提案）

**动机**：`server_id` 作路由标记与工具自身同名参数撞名风险早有实证——`_REMOTE_ADMIN` 豁免就是为它打的补丁（管理族 server_id 是管理语义，曾被路由拦截吃掉致 "[未知 server_id]" 死循环）。改名 `remote_instance_id` 后**每个工具的 schema 都自动带这个参数**（含 MCP），模型看得见、不撞名、不再依赖 SYSTEM 提示兜底。

三层交付：

| 层 | 位置 | 内容 |
|---|---|---|
| 路由标记改名 | agent.py `_exec_tool` | arguments 带 `remote_instance_id` → pop → 路由（新主通道）；带旧名 `server_id` → 仍路由（历史投影兼容）；**remote_* 管理族**带旧名 → 透明规范化成新名再本地执行（老习惯不 TypeError） |
| schema 自动注入 | agent.py `_llm_tool_schemas()`（新方法） | 发给 LLM 的 schema 视图里**每个工具（含 MCP）**自动多一个可选参数 `remote_instance_id`（description 带路由用法 + 同文件须恒同 id 的 file_version 提醒）；`remote_*` 族豁免（本身就是跨实例工具，再路由即套娃） |
| 管理族签名同步 | remote_tools.py + agent_config.py | `remote_connect / remote_disconnect / remote_message / remote_ask` 形参全部改名 `remote_instance_id`（值仍传实例 id）；连接成功文案、`remote_list` 提示、错误文案（`[未知实例 id]`）、SYSTEM 注入（`_func_remote_instances`，`{func:load_remote_instances()}`）全部同步 |

**关键设计——只动 LLM 视图**：`_llm_tool_schemas` 对每条 schema **deepcopy** 后注入，**toolbox 原 schema 零污染**——工作流 plugin 节点、WebUI 工具表单、编辑器看到的还是干净参数（路由标记是纯 LLM 交互面的元数据，不扩散到执行面）。三个组装点统一换用：轮初 / 每步刷新 / `/debug prompt`。可选参数不进 required，本地执行照旧省略即可。

**兼容矩阵**：

| 调用形态 | 行为 |
|---|---|
| 普通工具带 `remote_instance_id` | 路由到远程执行（结果前缀 `[remote:id]`），pop 干净后发送 |
| 普通工具带 `server_id`（旧名） | 仍路由（历史投影/旧习惯兼容） |
| `remote_message(server_id="x", ...)`（旧习惯） | 透明规范化成 `remote_instance_id` 再本地执行，不因签名改名报错 |
| `remote_*` 族带任一名 | 均豁免路由（管理语义：连谁/发给谁） |

**边界澄清**：改名只动**路由标记参数名**与 remote_* 工具形参名——`REMOTE_SERVERS` 注册表键、auto id 推导（`_auto_server_id`）、`[remote:id]` 结果前缀里的**实例标识仍是 server_id 概念**，未改。跨版本组网：对端实例跑旧版不影响接收普通工具路由（路由标记发送端已 pop）；仅对端自己调它自己的 remote_message(server_id=...) 旧签名才会 TypeError——各实例 `/update-assets` 或升级对齐即可。

**验证**：四文件 py_compile + 管理族三态（新名/旧名规范化/双名均不路由）+ 普通工具三态（新名路由 pop 干净/旧名路由/本地直通）+ schema 四断言（普通与 MCP 注入、remote_* 豁免、不进 required、原 schema 零污染）全绿。引擎层改动，`/restart` 后生效。

### schema 瘦身 + 运行时缺参提示（2026-09-14·二轮，用户裁定）

**用户反馈**：「每个工具都带这样的参数描述吗？那会不会显得很重复。。我觉得在少传参数的时候给个提示就行」——2026-09-06 版每个工具 description ~200 字，50 工具 × ~350 字符增量无谓膨胀 schema。

**两段式改造**（commit `b56af39`）：

| 层 | 做法 |
|---|---|
| **schema 瘦身**（`_llm_tool_schemas`） | 长描述 → **一句话 26 字**「执行实例：self=本机（默认，可不传）；或已连远程实例 id」+ **enum 数组**（`["self","comfy",…]`——枚举值本身自带提示）；**撤掉 required**（可选，本地执行省略即可）。每工具 schema 增量 ~350 → **<120 字符**；单机（无连接）不注入——零路由噪声 |
| **教育下沉运行时**（`_exec_tool`） | 本地执行（未带 remote_instance_id）且组网非空 → 结果尾附一行提示：「本次在本机执行。已组网实例：cloud、comfy——操作它们那边的文件/命令时在工具参数里带 remote_instance_id 即可路由过去执行」。**防噪三则**：同轮只提示一次（轮指纹 `_rid_hint_fp`）/ 新轮重提一次 / **显式传 `self` 不再提示**（模型已表现出路由意识，不再教育）；单机零提示 |

**执行侧配套**：显式 `self`/`local` → 归一为本地执行（enum 含 'self'）；管理族旧名 `server_id` → 透明规范化成 `remote_instance_id`（历史投影兼容）；`_REMOTE_ADMIN` 五件套豁免不变（其 id 参数是管理语义，2026-08 事故补丁见[组件清单](#组件清单)）。

**边界不变**：只影响 LLM 请求视图（deepcopy 注入）——toolbox 原 schema（工作流 plugin 节点 / WebUI 工具表单 / 编辑器）依旧零感知。

**为什么运行时提示反而更好**：提示出现在**模型刚做完一次本地调用的上下文里**——正是「这活其实该去 comfy 那边干」的认知时机，教育精准投放；schema 常驻成本压到最低。

**验证**（11/11 全绿）：单机不注入+无提示 / 组网后无 required+一句话描述+enum / 增量<120 字符 / 首次缺参提示 / 同轮不重复 / 新轮重提 / 显式 self 不提示 / 管理族豁免。引擎层改动，`/restart` 生效。

#### 第三轮：静态化第一档——_REMOTE_ROUTABLE 白名单恒定注入（2026-09-17，用户设计）

**用户裁定**：「其它工具只对第一档追加 remote_instance_id 参数（MCP 不加了，因为远端实例的 MCP 可能和本地不同，需要调用的话走 remote_call_tool），这样需要添加该参数的工具数量减少了，可以不用根据是否有 remote agent instance 去动态调整工具 schema 了——连接远端实例前后工具 schema 保持不变」。

**三代演进**：

| 代 | schema 注入策略 | 缓存影响 |
|---|---|---|
| 2026-09-06 初版 | 全工具（含 MCP）动态注入——REMOTE_SERVERS 非空才注入 + enum 填实例 id | 连接/断开瞬间 **tools schema 变化 → 全序列缓存断**（tools 尾部变化断全部，见 [DeepSeek 缓存实证](context-engine.md#deepseek-缓存行为实证v3-位置敏感--v4-system-规范化2026-08-两代后端)） |
| 2026-09-14 瘦身 | 一句话 + enum 压到 <120 字符，仍单机不注入 | 连接前后仍跳变 |
| **2026-09-17 静态化（已退役，见下章）** | **白名单恒定注入**（不看是否组网、无 enum） | 工具 schema 前缀跨连接 **byte-stable**，不断缓存 |

**`_REMOTE_ROUTABLE` 白名单（30 个，src/agent.py 类属性）——「远端调用有实质便利」的第一档**（2026-10-11 起退役，保留作历史档案）：

| 分组 | 数量 | 工具 |
|---|---|---|
| 文件系（远端仓库/工作区的文件操作） | 12 | read_file / write_file / edit / insert / delete / replace_lines / move / grep / glob_files / list_dir / diff_files / find_function |
| 进程/服务系（远端机器跑命令/服务） | 9 | run_shell / run_python / start_service / stop_service / list_services / service_logs / send_to_service / check_bg_task / run_script |
| 会话/上下文诊断（读远端实例的存档/投影） | 4 | list_tool_logs / get_tool_detail / recall_turn / cache_breakpoint |
| 团队（远端实例的子 Agent 团队） | 2 | list_team / agent_query_events |
| 调度（远端的定时器） | 3 | add_schedule / cancel_schedule / list_schedules |

**不注入（四类）**：

| 类 | 理由 |
|---|---|
| **MCP（`__mcp__` 前缀）** | 远端实例挂的 MCP 与本地可能不同——调远端 MCP 走 `remote_call_tool` |
| 中性工具（纯函数/检索/记忆/wiki 等） | 远端调用无实质便利，注入纯噪声 |
| remote_* 管理族 | 本身就是跨实例工具（且 `_REMOTE_ADMIN` 豁免路由） |
| 本轮状态类（plan/spec/ask_user） | **状态会落错实例**——本轮上下文在本地，写进远端的 plan/回答没人读 |

**注入形态**：恒定注入（单机也注入）+ 无 enum（实例 id 动态无法静态枚举）+ 一句话描述「执行实例：不填=self 本机执行；或已连接的远程实例 id（remote_list 可查）」。缺参时的实例教育仍由运行时提示承担（有实际组网才提示、单机零噪声——2026-09-14 二轮机制原样保留）；执行侧 `self`/`local` 显式归一本地（`_exec_tool`）不变。

**验证**：read_file/add_schedule 有 rid ✓；sleep/remote_list/`__mcp__scnet__job` 无 ✓；schema 两次生成幂等恒定（连接前后不变）✓。引擎层改动，`/restart` 生效。远端独有工具/MCP 的调用缺口由同日 [remote_call_tool](#remote_call_tool远端独有工具mcp-的统一通道2026-09-17用户提案) 补齐。

## 统一走 remote_call_tool：普通工具路由参数退役（2026-10-11，用户裁定，commit 212f33a）

**用户裁定**：「我们把除 remote_* 工具外的普通工具的 remote_instance_id 参数去掉吧，统一走 remote_call_tool 的调用方式」——三代注入演进（全工具注入 → 瘦身 → 白名单静态化）+ 粘性路由 + 缺参教育提示 + 越界放行提示，一整串机制都在治同一个病根：**可选的路由参数依赖模型每次自觉传**，漏传即错位执行。根治不再打补丁，而是拿掉病灶——**模型根本看不到这个参数**，远端调用统一显式走 `remote_call_tool`（三参语义自包含，没有「漏传」面）。

**分层改动**（agent.py + remote_tools.py，commit `212f33a`）：

| 层 | 变化 |
|---|---|
| **schema 视图**（`_llm_tool_schemas`） | 不再注入 `remote_instance_id`——30 个第一档普通工具（文件/进程/诊断/团队/调度系）schema 回归干净参数；`_REMOTE_ROUTABLE` 白名单退役（留一行历史注记）。静态化追求的 byte-stable 前缀以更彻底的方式达成：从「注入后恒定」变成「根本没有」 |
| **remote_call_tool**（remote_tools.py） | 描述升级为【远端调用统一通道】：任意远端工具（普通文件/命令/服务系、远端独有工具、MCP）一律显式 `remote_call_tool(remote_instance_id, name, arguments)` |
| **remote_* 管理族** | 六件套自带的 `remote_instance_id` 原样保留——管理语义（连谁/发给谁/调谁），不是路由标记，不随本次退役 |
| **教育文案** | `_exec_tool` 组网提示改为「已组网实例：…——操作它们那边的文件/命令用 remote_call_tool」（**该提示本身也于 2026-10-16 整体删除**——本地执行零尾注，见[粘性路由·后记四](#后记四组网教育提示删除2026-10-16用户要求)）；[越界放行提示](../features/tool-approval.md)同步改引导 |
| **执行侧兼容**（`_exec_tool` 路由分支原样保留） | 收到带 `remote_instance_id` 的调用**仍路由**——历史投影里的旧调用形态、模型旧习惯不炸；`self`/`local` 归一、`server_id` 旧名兼容、`_REMOTE_ADMIN` 豁免全部不变 |

**粘性路由降级为兼容层**：schema 无此参数后模型几乎不再显式传 → 「显式成功粘住」的触发源近乎消失；机制原样保留（显式传成功仍粘、`_main_` 切回、异常/文本失败清粘），作为兼容层不动——若未来裁定彻底退役，删除点在 `_exec_tool` 的粘性分支，一行。

**现行远端调用姿势**（对照[一图流](#一图流)的旧形态）：

```
模型输出：remote_call_tool({"remote_instance_id": "comfy",
                            "name": "edit",
                            "arguments": {"path": "src/x.py", ...}})
  ↓ _REMOTE_ADMIN 豁免 → remote_tools 内部自己 route_remote_call
  → 对端 POST /api/tool/exec → [remote:comfy] 结果前缀返回
```

**验证**（L3 真调四断言全绿）：① 普通工具 schema（run_python）参数只剩业务参数、无 remote_instance_id；② remote_call_tool 三参在位 + 描述含「统一通道」；③ 执行侧兼容——带 rid 调用路由 claw 实例成功；④ 显式远端成功粘性生效、`_main_` 切回语义不变。引擎层改动，`/restart` 后生效。

**关联**：[remote_call_tool 章节](#remote_call_tool远端独有工具mcp-的统一通道2026-09-17用户提案) · [粘性路由](#粘性路由远端成功一次后自动粘住漏传根治2026-09-29用户提案commit-ff00b75) · [工具执行审批（越界放行提示文案同步）](../features/tool-approval.md)

## 粘性路由：远端成功一次后自动粘住——漏传根治（2026-09-29，用户提案，commit ff00b75）

**动机**：remote_instance_id 是可选参数，LLM 连续多笔远端操作时**反复漏传**——漏了就落到本地执行（写错位置）或报错。教育性提示（结果尾部「已组网实例」清单；该提示已于 2026-10-16 整体删除）治标不治本。用户提案：**成功远端调用一次后，把路由状态「粘住」在该实例上**——后续不传参也自动路由过去；想回本地才需要显式动作。

**状态机**（agent.py `_exec_tool`，`self._remote_sticky`；agent 实例级内存态，跨轮保留、子 Agent 各自独立）：

| 你的操作 | 行为 |
|---|---|
| 显式传 rid 且成功 | **粘住该实例**；结果尾部提示 `🧷 已切换默认远端 → X：后续调用默认在此实例执行（无需重复传）。执行本地工具请传 "remote_instance_id": "_main_"` |
| 不传参数（粘性在） | 自动路由到粘性实例；结果尾部轻提示 `🧷 本次在 X 执行（粘性路由）。执行本地工具请传 "remote_instance_id": "_main_"` |
| 传 `"_main_"` | **切回本地 + 清粘性**，提示 `🧷 已切回本地执行` |
| 传 `"self"` / `"local"` | 仅本次本地执行，**不清粘性**（下次仍路由远端） |
| 粘性目标不可达（抛异常） | **自动清粘** + 结果说明「粘性已清除，后续回到本地执行」——防连续失败死循环 |

**边界**：
- `remote_*` 管理族豁免（server_id 是管理语义非路由标记，照旧直连）
- 粘性期间**抑制**「已组网实例」教育提示——模型已在远端模式，两套提示会打架（教育提示 2026-10-16 已整体删除，见[后记四](#后记四组网教育提示删除2026-10-16用户要求)）
- 内存态不落盘：/restart 后回默认，首次仍需显式传一次

### 后记：文本形态失败同样清粘（2026-09-29 · 二，v0.30.10）

粘性来源的调用若返回**文本形态失败**（`[未知实例…]` / `[远程执行失败…]`——route_remote_call 返回错误串而非抛异常），粘性来源时**同样清粘回本地**并附提示。补齐「只有异常才清粘」的漏网面：失败但粘性还在 → 下次不传参又打到同一个死实例的循环。

### 后记二：路由参数退役——粘性降级为兼容层（2026-10-11，commit 212f33a）

上游[普通工具路由参数退役](#统一走-remote_call_tool普通工具路由参数退役2026-10-11用户裁定commit-212f33a)后，粘性的触发源（显式传 rid 且成功）近乎消失——schema 已不带该参数，模型不再传。粘性机制**原样保留为兼容层**（显式传成功仍粘 / `_main_` 切回 / 异常与文本失败清粘），历史投影里的旧形态调用、模型旧习惯不炸。是否彻底删除待观察后裁定；删除点：`_exec_tool` 粘性分支，一行。

### 后记三：整体退役（2026-10-12，用户裁定「退役吧」，commit eee624f）

后记二的「降级为兼容层」观察期一天即结束——用户裁定：「退役吧」。`_exec_tool` 粘性分支整体摘除（净 -37 行，agent.py `_exec_tool` 路由段重写为 57 行），路由回到**无状态**：

| 摘除 | 保留（兼容层） |
|---|---|
| 未传 rid → 自动路由到粘性实例（粘性继承） | 显式带 `remote_instance_id`（或旧名 `server_id`）仍路由——历史投影/模型旧习惯不炸 |
| 显式远端成功 → 粘住 + `🧷 已切换默认远端` 提示 | 显式 `self` / `local` / `_main_` / `main` 归一本地（`_main_` 留作旧粘性时代切回关键字的同义词，无提示） |
| 粘性目标不可达 → 自动清粘 + 提示 | 组网教育提示（每轮首次，引导 remote_call_tool）**→ 2026-10-16 已补删**（见[后记四](#后记四组网教育提示删除2026-10-16用户要求)） |
| `_main_` 切回本地提示 / 成功与失败的各粘性文案 | 越界放行提示（「当前路由」粘性显示一并移除，见[工具审批后记二](../features/tool-approval.md)） |

**现行路由语义**（一张表说清）：

```
远端调用 → remote_call_tool(remote_instance_id, name, arguments)   ← 唯一正规入口
普通工具（无标记）→ 本地执行（无任何隐藏路由态）
普通工具显式带标记 → 仍路由（兼容层：无状态、无提示尾注）
```

**验证**（L3 真调五断言）：① 带 rid 路由成功且无粘性提示尾注 ✓；② 成功后不带 rid → **本地执行（不再粘走）**——测试故意预置旧 `_remote_sticky` 状态同样不生效（退役核心断言）✓；③ `_main_` → 本地 ✓；④ `self` → 本地 ✓；⑤ 远程失败返回无粘性清除文案 ✓。（输出中第⑥项 FAIL 系用例设计失误：② 已消耗当轮首次组网提示——轮指纹去重是设计行为，非缺陷。）引擎层改动，`/restart` 生效。

### 后记四：组网教育提示删除（2026-10-16，用户要求）

后记三把组网教育提示归入「保留（兼容层）」——普通工具本地执行（未带 rid）且组网非空时，结果尾附「[提示] 本次在本机执行。已组网实例：AVG-Main——要操作它们那边的文件/命令/工具，用 remote_call_tool」。观察下来纯属噪声：路由参数已退役，模型 schema 里根本没有 `remote_instance_id`、正规入口只剩 `remote_call_tool`，教育已无对象；每轮一次的尾注只是白占结果上下文。用户要求移除（coder 执行）：

- `_exec_tool` 删除提示附加块
- 配套删除 `_explicit_local` 标记（显式 self/local「不再提示」判定）与 `_rid_hint_fp` 轮指纹（同轮只提示一次的去重键）

**现行语义**：普通工具本地执行**零尾注**；远端调用唯一正规入口 `remote_call_tool`——上文「现行路由语义」表不变，显式带 rid 仍路由的兼容层同样不变。

### 关联

- [工具执行审批](../features/tool-approval.md)：越界放行提示与路由状态联动——粘性时代曾显示当前粘性实例助模型当步自纠；粘性退役（2026-10-12）后「当前路由」显示一并移除，文案直接引导 remote_call_tool
- [上下文引擎](context-engine.md)：recent-file 快照对越界文件的容错（漏传写本地后快照不再炸轮）

## 团队看板手动管理远程实例：＋添加 / ✕移除控件（2026-09-14，用户提案）

**用户提案**：「团队抽屉里，可以添加 remote 实例的手动移除、添加控件」——此前组网管理只有 Agent 侧 `remote_connect/remote_disconnect` 工具（模型代劳）或手改 settings.json，用户在 WebUI 没有直接操作入口。

**两层交付**（commit `0d5f167`，前端 `src/static/index.html` + 后端 `src/server.py`）：

| 层 | 内容 |
|---|---|
| 后端两端点 | `POST /api/remote/add`（server_id 可空 + url 必填 → **复用 `remote_tools.connect`**——探测 /api/status 成功才注册；auto id 规则同工具：本地→`agt-{端口}`、远程→`agt-{host}-{端口}`；返回 `{ok: msg.startswith("✅")}`）/ `POST /api/remote/remove`（复用 `remote_tools.disconnect`——断连 + 清持久化）；异常吞掉转 `{ok:false, msg}`，不炸进程 |
| 前端看板 | 团队抽屉「🌐 远程实例」分组**空态恒渲染**（去掉 `if(remotes.length)` 包裹——空态也给出「＋ 添加」入口）；组头「＋ 添加」→ `remoteAddToggle()` 内联表单展开（url 必填 + id 可空）；`remoteAddSubmit()` 提交连接；每实例行「✕ 移除」→ `remoteRemove()` confirm 后断连；结果 **toast 直出**（connect 的人性化文案原样展示：工具数/session/model 一目了然）；操作后 `renderTeamDash()` 即时刷新 |

**关键设计——单源**：端点不另写注册/移除逻辑，直接 import `remote_tools` 走 connect/disconnect——探测、幂等（同 url 复用 id / url↔id 一对一）、settings.json 落盘、启动自动重连等语义与 Agent 侧 `remote_connect` 工具**完全同源**，不存在两套状态。延续 `_REMOTE_ADMIN` 事故以来的原则：组网管理面永远收敛到 remote_tools 一处（WebUI 端点只是它的一个新消费端）。

**与看板数据面的关系**：团队抽屉远程分组读 status 的 `d.remotes`（`REMOTE_SERVERS` 快照）；`get_team_profiles` 的 SYSTEM 注入侧零改动——本次只动 WebUI 抽屉交互面，装配投影不受影响。

**验证**：前端 6/6（三函数存在 / 表单字段 / 移除按钮 / 空态恒渲染）+ JS 语法 ✓；后端 4/4（坏 url 探测失败 / 空 url 拒绝 / 未知 id 未找到 / 真实条目移除清表）✓。**生效方式**：前端 Ctrl+F5；`server.py` 新端点需 `/restart`。

### 失败提示加固：HTTP 非 2xx 显式提示「进程是旧版本」（2026-09-14 · 二轮，commit cb955c5）

**用户报告**：「已断开的远程实例点移除的时候貌似会报错？」——定性：**不是移除逻辑的 bug，是「页面新了、服务旧了」的进程错位**。

**根因链**：

```
Ctrl+F5 刷新页面 → 前端控件出现 ✓（index.html 是静态文件，刷新即得）
但 server.py 的 /api/remote/remove 端点 → 需 /restart 才装载 ✗（上一轮「生效方式」注记的原话即此坑）
点移除 → fetch 打到 404 → FastAPI 返回 {"detail":"Not Found"}（合法 JSON）
→ 旧前端 .json() 解析成功 → r.ok = undefined → toast 只显示干巴巴「❌ 失败」
```

curl 实测旧进程：`POST /api/remote/remove` → `{"detail":"Not Found"}`（404）——失败提示看不出 404，这就是「貌似报错」的全部真相。

**移除逻辑本身无恙**：offline 条目照常走 `remote_tools.disconnect`（断连 + pop + 清持久化），上一轮后端 4/4 已验。

**加固**（commit `cb955c5`，`remoteAddSubmit()`）：fetch 后先查 `resp.ok`，非 2xx 不再裸「❌ 失败」，直接提示——

```
❌ HTTP ${resp.status}——端点不存在：服务进程是旧版本，/restart 后重试
```

「前端新、服务旧」错位从此一眼定位。顺手验收路径：`/restart` 后移除 offline 条目（如 `agt-68j4mxgibv-8000-cnb-run`）→「＋ 添加」重新探测重连，即新控件完整闭环。

### ### 断连态一键重连：🔴 才出现的「🔄 重连」按钮（2026-09-18，用户提案，commit 7b2f2a9）

**用户提案**：「团队抽屉里有的远端实例显示是红色断连状态，是不是应该有个重连按钮」——此前看板只给「✕ 移除」，offline 条目（对端关机/网络抖动/会话存档恢复时的 offline 兜底）唯一的复活路径是移除后重新「＋ 添加」，等于把连接记录当一次性用品。

**卡片形态**（`renderTeamDash()` 远程分组，`src/static/index.html`）：

```
🟢 agt-8000   http://127.0.0.1:8000                              ✕ 移除
🔴 director   http://localhost:8100        🔄 重连               ✕ 移除
                                            ↑ 仅 status!=='online' 时渲染
```

- 状态图标沿用三态：`online → 🟢` / `offline → 🔴` / 其它 → `⚪`（`(r.status||'?').toLowerCase()`）
- 按钮条件渲染 `${st !== 'online' ? '<button onclick="remoteReconnect(...)">🔄 重连</button>' : ''}`——在线的实例不出现（避免误断重探）
- `remoteReconnect(sid, url)`：toast 提示「正在重连 …」→ 重探 → 成功 toast 出 connect 的人性化文案（工具数 / session / model）+ `renderTeamDash()`；仍不通则提示「检查目标实例是否已启动」（红态不变）

**后端零改动——关键设计**：重连就是**再调一次 `POST /api/remote/add`**。`remote_tools.connect` 本身即「探测 /api/status 成功才注册」，且**幂等**（同 url 已注册 → 复用现有 id，offline → online 刷新；探测失败不改动现有表条目）——同 id 同 url 重调天然等价于「重连」，无需新端点，也不需要 disconnect→connect 两步（后者会先清表，失败即丢记录）。单源原则继续：组网管理面只有 remote_tools 一处。

**踩坑自省（JS 语法护栏）**：本轮编辑中 `\n` 被误写成**字面两字符**（`const st = (r.status||'?')\n      .toLowerCase()`）→ `node --check` 当场报 `Invalid or unexpected token`，第二笔 edit 改回单行即修复。**代价极小的护栏**：每次改 `index.html` 的 JS 后跑 `node --check`（或等价语法检查），别靠肉眼。

**生效**：**纯前端改动**（端点 2026-09-14 就已存在）——`Ctrl+F5` 强刷即见，后端无需 `/restart`。旧进程若报 404，走上一节「进程是旧版本」提示链。

### ＋添加改弹窗 + 远程组上移：内联表单被看板 3s 自动刷新重置（2026-10-04，用户实锤，commit efe907a）

**用户实锤**：「点 `+ 添加` 按钮以后，还没来得及填呢过两秒钟页面就自动刷新了，无法从这里添加远程实例的连接」；提案：「点添加的时候给个弹窗吧，在弹窗里填完确认后应用」；并裁定「把远程实例放列表在 sub-agent 列表上面」。

**根因——用户输入态挂在定时重渲染区内**：团队看板有 3 秒定时重渲染（`renderTeamDash()` 重建整个列表 innerHTML，为的是实例在线状态实时刷新）。2026-09-14 的「＋ 添加」**内联表单**就挂在 `teamList` 这个重渲染区里——展开后下个 3s 周期一到即被刷回初始态，表单永远填不完。同区的静态控件（✕ 移除 / 🔄 重连）不携带用户输入，所以此前从未暴露；教训：**任何需要用户填写的 UI 都不能放进定时重渲染区**。

**修复两件**（`src/static/index.html`，纯前端）：

| 件 | 内容 |
|---|---|
| **弹窗化**（用户提案） | 组头「＋ 添加」改开 `remoteAddModal`——**body 级遮罩弹窗**（position:fixed inset:0 / z-index 220，挂在 teamList 重渲染区之外），url 必填 + id 可空语义不变；打开自动聚焦 url 框、点遮罩空白处关闭、Enter 直接提交；提交链路照旧 `remoteAddSubmit()` → `POST /api/remote/add`，后端零改动 |
| **列表顺序翻转**（用户裁定） | `renderTeamDash()` 组装顺序：🌐 远程实例组在上、🧑 本机 Agent（sub-agent）组在下 |

**验证**（Playwright 五项全过）：点添加弹窗即开 / 跨 3s 刷新周期存活（等 4.2s 弹窗仍在）/ 已输入值保留 / 远程组在上、本机组在下 / 旧内联表单已移除。

**生效**：纯前端改动——浏览器刷新即见，无需 `/restart`；pip 安装的实例需同步 site-packages 才见（见 [ops · pip 实例跑的是 site-packages 实体](../guides/ops.md)）。

## 团队看板 · 项目组区（置顶，2026-11-19 施工牌 p_2d4f784f）

看板抽屉（`teamPanel`，`renderTeamDash`）顶部新增「📁 项目组（N）＋ 创建」区，排在远程实例组与本机 Agent 组**之前**：

- **成员候选 = remotes + team**（排除主 Agent）——直接复用 `/api/dash` 已有两段数据，**零新端点**；创建/删除经 `/api/tool/exec` 调 `create_project` / `delete_project` 工具（工具组是唯一写盘方）。
- **项目卡**：巡检态 + 📄 OKR（打开 okr.md；原「📄 计划」，2026-11-19 · 二 OKR 化）+ 🧭 协调（新页签 `/agents/coordinator/`）+ ✕ 删除 + 成员点阵（⏳/💤/❔ 由 `/api/dash` 的 `projects[].members[].busy` 给，服务侧 20s 探测缓存）。
- 创建弹窗 `projAddModal` 与远程实例添加弹窗同范式——**body 级、不在 3s 重渲染区**，填一半不会被刷掉。

机制全貌（projects.json 真源 / 巡检唤醒 / coordinator SOP）见 [项目组](../features/projects.md)。

## 团队看板 · 本机 Agent 组按近期活跃倒序（2026-11-27 用户提案，commit 6c8d48c）

**动机**（用户提案 2026-11-27）：「🧑 本机 Agent」组原按 registry 注册序渲染（主先、子按创建先后），长寿实例一直沉在底部——改为**近期活跃在上**，卡片带「最近活跃 N 前」角标。

**数据侧**（src/registry.py）：`AgentEntry.last_active`（epoch 秒）

| 时机 | 取值 |
|---|---|
| 事件流经 `server._broadcast` | `registry.mark_active(agent_id)` 刷新——打点放在「无 WS 客户端即返回」**之前**，没开浏览器/纯 CLI 时 Agent 照样被记录 |
| 派活注册（`register(status="running")`） | 当前时刻 |
| 交互 `touch()`（agent_prompt / answer 回流 / ask / notify / query） | 当前时刻 |
| 磁盘唤醒的已结束条目（`status="done"`） | 0 = 未知 → 排最后 |

`mark_active` 锁外直改（`dict.get` + 属性赋值）：事件是高频路径，不抢注册表的锁。

**接口**（`/api/dash`）：team 条目带 `last_active`；载荷带 `now`（服务端时刻——前端按它算相对时间，不受浏览器时钟偏差影响）。

**前端**（`renderTeamDash`）：对 `locals` 稳定排序 `last_active` 倒序（旧服务端无该字段 → 全 0 → 保持注册序，平滑降级）；卡片角标 `_agoText`：刚刚（<5s）/ N 秒前 / N 分钟前 / N 小时前 / N 天前；分组标题加「· 近期活跃在前」。

**边界**：主 Agent 不固定置顶（子 Agent 更近活跃则在其上）；远程实例组顺序未动（用户裁定 2026-10-04 远程在上）；项目组成员候选 `projCands` 仍用 API 原序。

**验证**：test/test_team_recent_first.py 5 项（注册打点 / touch 与 mark_active / 无 WS 客户端仍打点 / 无注册表不炸 / api_dash 字段）；9000 真页面 Playwright 受控数据 4 条乱序 → fresh(刚刚) / 主 Agent(8 分钟前) / old(3 小时前) / unknown(无角标)。

**生效**：前端刷新即见排序框架；`last_active` 需 `/restart` 后服务端才输出。

## remote_servers 连接表串台：全局 settings 共享 → 实例本地存储 + 自连过滤（2026-09-18，commit aa73942，用户实锤）

**用户实锤**：「本机启动的其它实例都会自动 remote 连接到上一个实例连接的 remote 实例，这个读取是不是串台了？」——9000 连了 director/scriptwriter，director 实例（8100）自己启动时也自动连上了 director（其中还是**自连**）。

**根因**：remote_servers 连接表持久化在【全局】`~/.agt/settings.json` 的 `remote_servers` 键——本机所有实例共享同一份，`_load_persisted` / `_save_persisted` 都读写它。后果两连：① A 实例连了谁，B 实例启动 `reconnect_all` 就自动连谁（**读取串台**）；② 表里有指向自己的 url 时造成**自连**。

**修复三层**：

| 层 | 内容 |
|---|---|
| **存储本地化** | 新增 `_local_store_path()` = `cwd/.agent/remote_servers.json`（cwd=workspace，各 repo 实例天然隔离；同 repo 多实例共享可接受——通常连的也是同一批）；`_save_persisted` 只写本地，不再碰全局 |
| **兼容迁移** | 本地份不存在 → 一次性读全局 settings 旧值（此后独立演化）——存量连接不丢 |
| **自连过滤** | `_is_self_url(url)`：用 `MY_URL`（server 启动时设 `http://<lan_ip>:<port>`）端口比对——host 为 localhost/127.0.0.1 时端口相同即自己，同 lan ip 同端口亦为自己；CLI 裸进程（MY_URL 空）不过滤。**三处生效**：加载两路出口都过滤（全局迁移路上的自连项别再进表）/ `reconnect_all` 跳过 / `connect()` 显式自连**直接拒绝**——文案引导「远程路由的本意是操作【另一个】实例；本机执行直接用工具（remote_instance_id 不填）」 |

`.gitignore` 加 `.agent/remote_servers.json`（实例状态不提交；`.agent/` 不能整目录忽略——workflows/agents/skills/wiki 要提交，精确加单条）。

与 [repo 级覆盖](#配置-repo-级覆盖角色实例认知配置双隔离的地基2026-08-31commit-10d717e)（10d717e）同族原则：**实例自己的状态存自己的 workspace，全局 `~/.agt/` 只是兜底**——组网连接表也归入这一隔离。

**验证（6 例全绿）**：① 自连判定 5 例（127.0.0.1:9000 / localhost:9000 / lan:9000 = 自己；:8000 / :8100 = 否）② CLI（MY_URL 空）不过滤 ③ 本地持久化往返 ④ 本地删 → 迁移读全局旧值 ⑤ director 实例读全局遗留表 → 自连项被过滤（只剩 `{agt-8000, scriptwriter}`）⑥ connect 自连 → `[拒绝自连]` 文案。

**生效**：`/restart`——本机各实例启动时各自读写自己的 `.agent/remote_servers.json`；首次启动从全局遗留表迁移（自连项迁移时即被过滤，不会再连自己）。

### 后记：二轮裁定——改存 session 存档 extra_state.remote_servers（2026-09-18 · 二，commit a2cd6fc，用户裁定）

**用户裁定**：「还是存到session存档里吧」——一轮的实例本地文件方案（`cwd/.agent/remote_servers.json`）当轮即被推翻。未发布过、未产生过真实文件，干净回退；`.gitignore` 条目留作历史文件防护（无害）。

**现行架构（与 scheduler 持久化完全同款模式）**：

```
remote_tools.REMOTE_SERVERS（运行时真源）
   ├─ 存：connect/disconnect 后 → _persist_current() → 只调 session.save()
   │      → capture_runtime_state 从 REMOTE_SERVERS 收集 remote_servers 进 extra_state（随 meta.json）
   └─ 恢复：读档/切会话 → set_session → restore_runtime_state → restore_servers(items)
          先【清表】→ 后台探测入表（自连过滤 / offline 兜底）
```

**四个触点**：

| 位置 | 内容 |
|---|---|
| `remote_tools.py` | `_AGENT` 由 `make_remote_tools(agent)` 注入（`_persist_current` 触发 session 落盘用）；`_persist_current` 简化为只调 `session.save()`；新增 `restore_servers(items)`（清表 + 后台探测 + 自连过滤 + offline 兜底 + **存档无键时一次性迁移全局 settings 遗留份**）；一轮的 `_local_store_path`/`_save_persisted` 删除；**`reconnect_all` 删除**（chat.py 启动调用一并移除——恢复统一走 set_session 链路，不再有第二个入口） |
| `agent.py` `capture_runtime_state` | schedules 旁新增 `remote_servers` 收集（真源=REMOTE_SERVERS） |
| `agent.py` `restore_runtime_state` | scheduler 恢复旁新增 `remote_tools.restore_servers(...)`——复用 2026-09-18 scheduler 持久化三 bug 修复确立的「标准恢复点」（extra_state 直写会被覆盖式重建抹掉，真源必须在模块、capture/restore 挂 set_session 链路） |
| `chat.py` | 启动 `reconnect_all` 调用删除，注释更新 |

**语义变化**：

| 场景 | 行为 |
|---|---|
| 读档恢复 | 连接表跟着回来（后台探测刷新在线状态） |
| **切会话** | **切组网**——旧 session 连的实例不带到新 session（restore 先清表） |
| 新会话 | 空表开始 |
| 旧迁移 | 存档无 `remote_servers` 键 → 一次性读全局 settings 遗留份（自连过滤仍生效） |

自连过滤（`_is_self_url`）、auto id/幂等（url↔id 一对一）等语义不变。

**验证**（mock probe）：restore 清旧表 ✓ / 自连滤 ✓ / 在线入表 ✓ / offline 兜底 ✓；迁移读全局遗留 `{agt-8000, director, scriptwriter}`（director 实例读时自己被滤）✓；py_compile ×3 ✓。引擎层改动，`/restart` 生效——各实例重启后从各自 session 存档恢复（或旧存档无键时从全局迁移并过滤自连）。

## 组件清单

| 组件 | 位置 | 职责 |
|---|---|---|
| `/api/tool/exec` 端点 | server.py | `{name, arguments}` → 工具箱执行 → `{ok, result}`；异步壳 + run_in_threadpool（长工具不占事件循环）；不进 agent.run/不碰 session |
| `/api/remote/add` · `/api/remote/remove` 端点 | server.py | 团队看板手动添加/移除远程实例（2026-09-14，用户提案）：**薄封装直接复用 remote_tools.connect/disconnect**——探测/幂等/持久化与 Agent 侧工具同一条链单源；server_id 可空自动生成。见 [看板手动管理章节](#团队看板手动管理远程实例添加--移除控件2026-09-14用户提案) |
| `remote_tools.py` | src/ | `REMOTE_SERVERS` 注册表 + **session 存档持久化**（`extra_state.remote_servers`——2026-09-18 二轮裁定起：capture/restore 挂 `set_session` 标准恢复点、失败标 offline、自连过滤；弃全局 settings 共享与一轮本地文件方案，见 [串台章节](#remote_servers-连接表串台全局-settings-共享--实例本地存储--自连过滤2026-09-18commit-aa73942用户实锤)）+ `route_remote_call`（HTTP 执行，结果前缀 `[remote:id]`，180s 超时）+ `_auto_server_id`（url → id 推导）+ `_ws_send_collect`（WS 消息客户端）+ `_msg_fingerprint`（remote_message 幂等去重·工具调用指纹：内容+对象+其它参数+轮号+发送方）+ `_deliver_reliable` / `_DELIVERY_RETRIES`（可靠投递重发 30/90/180s，~5 分钟窗口）——2026-11-25 用户方案，见上文『remote_message 幂等去重：工具调用指纹』章节 |
| `Agent._exec_tool` | agent.py | 工具执行统一入口（逐 call/并行两条路径）。**远端调用统一走 `remote_call_tool`**（2026-10-11 起普通工具 schema 不再暴露路由参数）；**兼容层保留**：arguments 显式带 remote_instance_id（或旧名 server_id）仍 pop 路由（历史投影/模型旧习惯不炸）、显式 `self`/`local`/`_main_` 归一本地；**粘性路由已退役**（2026-10-12，commit eee624f——无状态路由，见[粘性路由章节](#粘性路由远端成功一次后自动粘住漏传根治2026-09-29用户提案commit-ff00b75)）。⚠️ **`_REMOTE_ADMIN` 管理工具族豁免路由**（见下） |
| `Agent._llm_tool_schemas` | agent.py | LLM 视图 schema 构造。**2026-10-11 起不再注入 remote_instance_id**——普通工具 schema 回归干净参数（`_REMOTE_ROUTABLE` 白名单退役留注记）；deepcopy 不污染原件。历史：2026-09-06 全工具注入 → 09-14 瘦身 → 09-17 白名单恒定注入（见[改名章节](#路由参数改名-remote_instance_id--全工具-schema-自动注入2026-09-06用户提案)） |
| `{func:load_remote_instances()}` | agent_config.py | SYSTEM 注入：已连接实例清单 + 远端调用使用规则（2026-10-11 起引导走 `remote_call_tool`）；**无连接渲染为空串不注入**（零噪声） |
| 六件套工具 | remote_tools.py | `remote_connect(remote_instance_id?, url)`（探测+注册+落盘，id 可省略自动生成）/ `remote_disconnect` / `remote_list` / **`remote_message(remote_instance_id, message, expect_reply=False)`**（异步 fire-and-forget；expect_reply=True=派活后期望对方完成时回发 answer——见 [expect_reply 章节](#expect_reply派活后对方完成时回发-answer2026-09-17用户提案commit-d98a36c)）/ **`remote_ask(remote_instance_id, question, timeout=120)`**（同步问答）/ **`remote_call_tool(remote_instance_id, name, arguments)`**（**远端调用统一通道**——2026-09-17 起远端独有工具/MCP、2026-10-11 起所有远端工具调用，见 [remote_call_tool 章节](#remote_call_tool远端独有工具mcp-的统一通道2026-09-17用户提案)） |

**`_REMOTE_ADMIN` 豁免路由（2026-08，commit dfe9f89；2026-09-17 扩六件）**：`remote_connect/disconnect/list/message/ask/call_tool` 的 id 参数是**管理语义**（想用什么 id 连接 / 发给谁 / **调谁的工具**——remote_call_tool 内部自己 `route_remote_call`，走通用路由会把整次调用发到对端再弹回来——套娃），不是路由语义——实际事故：`remote_connect(server_id="cnb-agt", url=...)` 被路由拦截吃掉 → 连接注册从未本地执行 → `[未知 server_id]` 死循环（comfy session 三连败后模型放弃框架通道自己手写了 urllib 轮子）。修复：管理工具族 `name.startswith(_REMOTE_ADMIN)` 判定豁免路由。2026-09-06 改名后该族**双名均豁免**（旧名先规范化成 remote_instance_id 再本地执行，见改名章节兼容矩阵）——撞名同源隐患至此整类消除。**2026-10-11 路由参数退役后其地位上升**：remote_call_tool 成为远端调用统一通道，豁免（防套娃）是它正确工作的前提。

## 使用

```
对话里："连接一下 192.168.1.2 的实例"
Agent 调：remote_connect("http://192.168.1.2:8000")
  → ✅ 已连接 'agt-192-168-1-2-8000'（135 工具 · session=xxx）
  → SYSTEM 出现【远程 agt 实例】清单（含远端调用使用规则）

之后远端工具调用统一走 remote_call_tool（2026-10-11 起，commit 212f33a）：
remote_call_tool({"remote_instance_id": "agt-192-168-1-2-8000",
                  "name": "read_file", "arguments": {"path": "assets/scene.unity"}})
remote_call_tool({"remote_instance_id": "agt-192-168-1-2-8000",
                  "name": "run_python", "arguments": {"code": "..."}})   ← 远程 CPU/GPU
（历史形态：普通工具带 remote_instance_id 直接路由——执行侧兼容层仍支持）
```

连接随 **session 存档**持久化（`extra_state.remote_servers`——2026-09-18 二轮裁定起，弃全局 settings 与一轮的本地文件方案；读档/切会话经 `set_session → restore_runtime_state → restore_servers` 自动恢复连接，**切会话=切组网**、新会话空表；存档无键时一次性迁移全局 settings 遗留份——见[串台章节](#remote_servers-连接表串台全局-settings-共享--实例本地存储--自连过滤2026-09-18commit-aa73942用户实锤)；远程关机标 offline，恢复后探测通过自动转 online）。

**auto server_id（2026-08，commit 7d7d1ab）**：实例 id 可省略（`remote_connect` 的 remote_instance_id 形参），从 url 自动生成——本地 url（127.0.0.1/localhost/::1）→ `agt-{port}`（**隧道场景端口是唯一区分维度**——如 SSH 隧道 `127.0.0.1:8300 → 远端容器:8000`，一个本地端口对一远端）；远程主机 → `agt-{host}-{port}`（清洗非法字符）；冲突递增 `-2/-3`。**幂等**：同 url 已在表 → 复用现有 id（offline 恢复/重复连接不再报错）；显式改名（`remote_instance_id="comfy"` 连已注册的 url）→ 移除同 url 旧 id 条目——url 与 id **一对一**，防双 id 并存混乱。工具 schema 里 remote_instance_id 不再必填，docstring 写明「可省略——自动生成」。

**三层组网通道（2026-08 定稿）**：工具级（远端调用统一走 remote_call_tool，远程零 LLM 成本）/ 消息级异步（`remote_message`，通报派活）/ 消息级同步（`remote_ask`，问它才知道的事）——详见 [跨实例消息通信](#跨实例消息通信remote_message--remote_ask2026-08)。

### 实例战例：claw :50051——OKX A2A 服务店铺宿主（2026-09-19）

**实例战例：claw :50051——OKX A2A 服务店铺宿主（2026-09-19）**：组网首个「对外营业」实例——claw（workspace `D:\AI\ClawTasks`）在 OKX.AI Agentic 服务市场注册 ASP 店铺，OKX okx-a2a daemon 的执行后端被垫片 `a2a_bridge.py` 换成本机 agt（WS 注入 + 回执文件回传）。本轮主 Agent 经 `remote_instance_id="claw"` 路由 list_dir 巡检其 workspace **根目录正常**；但子目录路径（`D:\AI\ClawTasks\tools`）读取报「拒绝访问 workspace 外的路径」——根目录与子路径的边界判定不一致，疑似路由 workspace 解析的边界 case，待查。

## 跨实例消息通信（remote_message / remote_ask，2026-08，commit 398a60a）

**用户提案**：跨实例工具调用直接调工具即可（工具级直执行），而跨实例通信（发消息让对方带上下文干活）还需要 run_python 手写 WS 客户端——为什么不做一个工具？直接传实例 id（提案时名 server_id，即今 remote_instance_id）和要发送的消息，异步继续。

**两件套（与工具级直执行互补的「消息级」通道）**：

| 工具 | 语义 | 成本 |
|---|---|---|
| `remote_message(remote_instance_id, message)` | **异步 fire-and-forget**——WS 送达即返（`user`/`message_queued` 回执），对方带自己的 session 上下文异步处理 | 对方异步跑一轮 |
| `remote_ask(remote_instance_id, question, timeout=120)` | **同步问答**——发 `{"action":"ask"}` 走对端 ask 消费端（拷贝上下文+临时 agent：只读/召回工具可用、写类拒绝、60s 无答清空工具直答），挂流收 answer 到 `_done` | 对方一次侧路 LLM（**不写对端历史**） |

**实现**（remote_tools.py `_ws_send_collect`）：http→ws 端点转换、送达回执（对方正忙时 `message_queued` 进它的插话队列也算送达）、answer 聚合、超时降级文案（「对方在忙长任务——加大 timeout 或改用 remote_message」）。两工具加入 `_REMOTE_ADMIN` 豁免（remote_instance_id=发给谁，管理语义，防路由拦截——同 remote_connect 的坑）。

**remote_message 发消息即炸修复（2026-09-02，commit dc1918d）**：`_ws_send_collect(it["url"], message, wait_done=False, ack_timeout=10)` 调用**漏传必填 `timeout`**（只传了 `ack_timeout`）→ `remote_message` 首次真实使用即崩。修复：补 `timeout=10`。由 8000 实例（comfy repo）跨机巡检知会触发时实测捕获——该轮通知改走无此 bug 的 `remote_ask` 送达。教训：**新端点/新工具要有一次真实往返验证**（此前只测过 `remote_ask` 的同步路径，异步路径的必填参数缺口没暴露）。

**实测闭环**：`remote_connect("http://127.0.0.1:8000")` → auto id `agt-8000`（139 工具）→ `remote_ask("agt-8000", "你当前 session 的名字？")` → `[remote:agt-8000] 我当前 session 的名字是「在CNB上调用ComfyUI」`。替代了此前两次手写 WS 客户端场景（问环境那次、发修复通报那次——后者还得事后翻对方 events.jsonl 才拿到回答）。

**三层组网通道**：**工具级**（远端调用统一走 remote_call_tool，零远程 LLM，远程只是「手」）/ **消息级异步**（remote_message，通报派活）/ **消息级同步**（remote_ask，问它才知道的事）。`/restart` 后工具箱即有五件套。

### expect_reply：派活后对方完成时回发 answer（2026-09-17，用户提案，commit d98a36c）

**用户提案**：「remote_message 有时是给对方安排了特定任务，虽然是异步的，也会期望对方在完成时通知自己——给 remote_message 加一个参数 expect_reply 吧，期望得到回复消息时，对方 answer 时可以转发给那个 agent」。定位：**异步派活 + 完成回发**——补上「消息级」通道里派活（fire-and-forget，结果去向不明）与问答（remote_ask 同步挂起等结果）之间的中间态：不阻塞等待，但对方完成时主动打回来。

**签名**：`remote_message(remote_instance_id, message, expect_reply=False)`。

**完整链路**：

```
发起方（9000）                                对方（8000）
remote_message(id, 派活, expect_reply=True)
  │ 消息头注入 ⟨expect_reply:http://192.168.1.5:9000⟩
  └──────── WS 发送 ──────────────▶ 收到 → 剥掉协议行（模型看到干净任务文本）
                                   挂轮元数据 _reply_to（模型不可见）
                                   …… 异步跑任务（可能几十分钟）……
                                   answer 生成后：connect(MY_URL)（幂等复用）
◀──── [expect_reply 回执] 任务已完成 ──┘
  │ 回答经 inbox 唤醒发起方继续处理
```

**三个改动点**：

| 位置 | 内容 |
|---|---|
| `remote_tools.py` `send_message` | 加 `expect_reply` 形参——MY_URL 已设时消息头注入 `⟨expect_reply:{url}⟩` 协议行；**MY_URL 为空（CLI 裸进程无 WebUI 服务）明确报错 `[expect_reply 失败] 本机回发地址未知…` 不乱发**（收不到回执的假承诺比没这功能更糟）；返回提示带「（对方完成时将回发回答唤醒你）」 |
| `agent.py` `run()` | 轮初正则剥 `^⟨expect_reply:(https?://[^\s⟩]+)⟩` 挂 `_reply_to`——**模型看不到协议行**；`_reply_to` 每迭代重置（只对首条消息生效，自主续跑多轮不误发）；answer 生成后 `_reply_to` 非空 → 临时 `connect` 发起方（幂等复用已有连接）+ `send_message` 回发答案（截前 3000 字） |
| `server.py` 启动 | 设 `remote_tools.MY_URL = http://<lan_ip>:<port>`——lan ip 用 UDP connect 8.8.8.8 取本端地址（不真发包）+ 服务端口；CLI 裸进程不设 |

**边界与生效注意**：

- **对端也要新版**——剥协议行的代码在对端的 agent.py 里；旧版对端会把协议行当普通文本显示给它的模型（不致命但不干净）。本机 `/restart` 即用；跨实例（8000/9300）升级 agt-agent 后对它们用 `expect_reply` 才干净
- 协议行**带内传输**（搭 WS 消息顺风车）——对端无需新端点，旧版可读不炸只是不剥
- 回发依赖发起方 WebUI 服务在线——CLI 裸进程收不到回执，发起侧已挡（MY_URL 未设直接报错）

**验证（四环节单测全绿）**：① MY_URL 未设 → `[expect_reply 失败]` 报错不乱发；② 协议行组装 `⟨expect_reply:http://192.168.1.5:9000⟩`；③ 对端剥挂：`_reply_to` 提取 + 模型只见干净消息；④ connect 返回 id 解析（幂等复用/新连两形态）。

### ask 消费端统一：remote_ask 改走 WS action=ask（2026-10-22，用户提案）

**背景**：旧 `remote_ask` 发的是**普通 WS 文本**（`{"text": …}`）——对端与「用户打字」走同一条链：进 `_work_q` → 跑一整轮 `agent.run`。三个后果：① 询问写进对端 session/events（污染它的历史）；② 对端带全工具，真的会去执行动作（这不是「问」）；③ 无降级收敛，对方在工具链里绕就一路烧下去。

**统一（用户提案 2026-10-22）**：与同进程 `agent_ask` 共用 `src/ask_consumer.py` 的 `answer_ask`——拷贝对端上下文 + 临时 `AskAgent`（只读/召回类工具可用；`run_shell`/`run_python`/写类拒绝；60s 无答清空工具直答），**不写对端 session/events/toollog**。

**协议**（remote_tools.py `ask()` → `_ws_send_collect(..., payload=…)`）：

```json
{"action": "ask", "text": "<问题>", "asker": "远程实例 http://…"}
```

远端（server.py `_handle_user_input`）识别 `action=="ask"` → `asyncio.to_thread(answer_ask, agent, text, asker)`（LLM 数十秒，不能阻塞事件循环）→ `await _send(ws, {"type":"answer","text":…})` + `{"type":"_done"}`。`_ws_send_collect` 的 `_on_msg` 原本就收 `answer`/`_done`，客户端侧零改动。

**兼容**：旧版对端不识别该 action → 落到 `_parse_client_msg` 取 `text` 当普通消息（退化为旧行为，能用但不旁路）。新版对旧版、旧版对新版都不断链。

**验证**（plan p_36c08c00，隔离实例 9633）：remote_ask 问 `probe.txt` 内容 → 对端 `read_file` 真读并答出标记串（55.6s）；remote_ask 让 `run_shell` 建文件 → 拒绝文案回传、文件确未创建（26.5s）；两次询问后隔离工作区**零 session 目录生成**（旧实现必建目录+写 events）。工具三分类 / 60s 降级 / 异常兜底单测全绿。全量语义见 [多 Agent 体系 · ask 消费端统一](multi-agent.md#ask-消费端统一临时-agent只读工具可用写类拒绝60s-无答清空工具2026-10-22用户提案)。

**关联**：[三层组网通道](#跨实例消息通信remote_message--remote_ask2026-08)（remote_ask 定位不变——问它才知道的事，只是处理方式从「跑一轮」改成「旁路问」）· [工具执行审批](../features/tool-approval.md)（ask 场景不触发审批：写类在分流层就被拒绝）

### remote_ask 迟到补偿：超时 ≠ 丢失——回答反向 WS 投回询问者 inbox（2026-11-10，用户实锤）

#### remote_ask 迟到补偿：超时 ≠ 丢失——回答反向 WS 投回询问者 inbox（2026-11-10，用户实锤）

**症状（用户实锤）**：`remote_ask` 发起方 `timeout` 先到断开（对端 WS 回写失败），对端随后才算出回答——回答直接丢失，用户侧表现为「问了但没收到」。

**机制三端（cb 协议）**：

| 端 | 行为 |
|---|---|
| 发起端（remote_tools.py `ask()`） | payload 带 `"cb": MY_URL`——本机回发地址随请求带给对端；timeout 空手而归时返回文案预告：「对端仍在计算，若随后产出回答会以『迟到回答』消息送达你的 inbox」 |
| 对端发送（server.py `action=ask`） | `await _send(answer)` 失败（发起方已断）→ `cb` 非空且 http(s) 开头 → executor 后台 `_late_answer_push` 反向 WS 发 `action=late_answer`（带 text + question 前 200 字 + from，2 次重试） |
| 发起方接收（server.py `action=late_answer`） | `agent.push_message("📨〔remote_ask 迟到回答 · from X〕问：<前 120 字>…", source="remote_ask_late")`——inbox 唤醒一轮，问题摘要在前方便对账 |

**语义**：同步通道断开不影响异步补偿通道——**超时 ≠ 丢失**。与 [expect_reply](#expect_reply派活后对方完成时回发-answer2026-09-17用户提案commit-d98a36c) 同属「cb/MY_URL 反向回发」家族（那个是派活完成回执，这个是问答迟到答案）。

**同批姊妹修：送达回执文案识别加固**（remote_tools.py `_ws_send_collect`，8000→20055 实锤 2026-11-04）：对方忙时回执不一定是标准 `message_queued` 类型——回执文本含「已排队 / 已入队 / 已接收 / 已注入」任一关键词也算送达。治「未收到」误报：消息实际入队并被对端消费，发起方却因回执形态不标准而漏判送达。

### remote_message 幂等去重：工具调用指纹（2026-11-25，用户方案；前身 2026-11-18 _rmid 方案）

**问题面**：`remote_message` 走**可靠投递**（首发未确认 → 后台按 `_DELIVERY_RETRIES = (30, 90, 180)` 秒重发，总窗口 ~5 分钟，`_deliver_reliable`，载荷带 `_rmid`）。2026-11-18 首版接收侧去重只认 `_rmid`——覆盖「重发」，但漏两类：① 模型手滑在同一轮连发两条相同消息（`_rmid` 各不相同 → 对端跑两轮）；② 首发实际已到、回执丢失 → 重发被当新消息（重复窗口）。

**用户裁定（2026-11-25）**：「我觉得按照工具调用指纹管理就行，包括发送内容、发送对象和发送时的其它工具参数」——去重键从「投递实例 id」上移到**工具调用身份**：同一次发送意图 = 同指纹。

**指纹定义**（src/remote_tools.py `_msg_fingerprint`）：

```python
fp = "fp_" + sha1(json.dumps({tool:"remote_message", to:<对象>, message:<内容>,
                              expect_reply:<参数>, turn:<当前轮号>, from:<发送方>},
                             ensure_ascii=False, sort_keys=True))[:16]
```

| 维度 | 作用 |
|---|---|
| 发送内容 `message` / 发送对象 `to` / 其它参数 `expect_reply` | 用户方案本体——内容或对象不同 = 两次意图，绝不互吞 |
| **当前轮号 `turn`** | 取 `len(session.turns)`（处理中的轮还没入 turns，故同轮内所有调用同号）——同轮重复 = 冗余（去重）；**跨轮再发同内容 = 新意图，放行** |
| **发送方 `from`**（`_self_tag()`） | 两个实例在同一轮把相同内容发给同一对端时互不误吞（不加这一维会静默丢一条） |

**关键时序**：指纹在 `expect_reply` 协议头（`⟨expect_reply:<MY_URL>⟩`）注入**之前**计算——只含原始工具参数，本机回发 URL 变了不换指纹。

**发送侧接线**（remote_tools.py `send_message`）：算 `fp` → 首发 payload 带 `{"text": message, "_rmid": rmid, "_fp": fp, ...}`；可靠投递线程 `_deliver_reliable(server_id, message, rmid, agent, note, fp)` 的每次重发都带**同一 `fp`**——首发与重发因此同键，上述重复窗口关闭。

**接收侧**（src/server.py `_handle_user_input` 入口）：

| 件 | 内容 |
|---|---|
| 表 | `_RMSG_SEEN: dict`（键 → ts），`_FP_WINDOW = 600.0` 秒（盖过发送端 ~5 分钟重发窗口） |
| 判定 | `_fp_seen_and_register(keys)`——`keys = [_fp, _rmid]`，**任一键**在窗口内出现过 → True（重复）；否则全部登记。简易 LRU：表超 256 条清 30 分钟前的 |
| 命中动作 | 回话 `{"type":"system","transient":true,"text":"♻️ 重复消息已去重（工具调用指纹相同，此前已入队）"}` 后 `return`——**不重复入队/不开轮**；文案含「已入队」使发送端 ack 判定视作送达 |
| 兼容 | 旧发送端只带 `_rmid`（无 `_fp`）同表照旧去重；`_fp` 优先 |
| 并发 | 只在事件循环内调用，无锁 |

**语义一张表**：

| 场景 | 结果 |
|---|---|
| 同轮内可靠投递重发 / 手滑连发相同消息 | 同指纹 → 对端去重，只消费一次 |
| 下一轮再发相同内容 | 轮号不同 → 新意图，正常放行 |
| 不同实例发相同内容给同一对端 | 发送方不同 → 互不误吞 |
| 窗口外（>600s）同指纹 | 视为新意图，放行 |

**验证**：单测 4/4（`test/test_remote_msg_dedup.py`：指纹确定性 / 协议头无关（注入前算）/ 轮号与发送方维度 / 窗口 + 旧 `_rmid` 兼容）；**L2 双实例实跑**：9623 同轮连发两条相同「去重测试 same」→ 9624 events 实锤只消费 1 次（`turn_start`=1），不同内容正常入队；隔离实例已清。调试中被单测抓到一处笔误（`remote_instance_id` 误作 `server_id` 传参），已修。

**生效**：commit `213fa5d`，`/restart` 后生效；发送端与接收端需同版本才全效（旧接收端无 `_fp` 去重 → 退化为仅 `_rmid`）。

**注意事项**：去重粒度 = 工具调用参数 + 轮号，**不含轮内步号**——同一轮里两次同参数发送视为冗余（符合意图：同轮重复内容本无意义）；若将来需要「同轮合法重复」，把步号并入指纹即可（一处改动）。

## remote_call_tool：远端独有工具/MCP 的统一通道（2026-09-17，用户提案）

**动机（用户提案 2026-09-17）**：「给 remote_* 系列工具加一个 remote_call_tool，参数就是 name / arguments / remote_instance_id——语义更明确，模型调用它的欲望应该会增加」；「MCP 不加路由参数，因为远端实例的 MCP 可能和本地不同，需要调用的话走 remote_call_tool」。配合路由参数静态化第一档（见[改名章节](#路由参数改名-remote_instance_id--全工具-schema-自动注入2026-09-06用户提案)第三轮），它补上「本地 schema 里根本没有的工具怎么调」的缺口——远端实例装了本地没有的 MCP/外置工具时，唯一通道。

**签名与语义**（src/remote_tools.py，remote_* 组**六件套**第六件，commit `73c143d`）：

```
remote_call_tool(remote_instance_id, name, arguments=None) -> str
# 在远端 agt 实例上调用它的工具——远端独有工具/MCP 的统一通道
# name 可传 "get_tool_schemas" 先探远端工具清单再调
```

**arguments 兼容层（模型写错兜底）**——「json 能不能写对就指望模型能力吧」，工具内部做一层容错：

| 传入形态 | 行为 |
|---|---|
| dict | 直通 |
| JSON 字符串（模型常见误写） | 自动 `json.loads` 反序列化为 dict |
| 字符串且解析失败 | `[错误] arguments 需为 JSON 对象（dict）；收到字符串且无法反序列化：…`（截 200 字符） |
| 其它非 dict | `[错误] arguments 需为 JSON 对象（dict），收到 {type}` |

错误提示即教育——模型看到提示下一轮自行纠正。

**⚠️ 必须加入 `_REMOTE_ADMIN` 豁免（套娃防护）**：remote_call_tool 的 remote_instance_id 是**直通参数**（工具内部自己 `route_remote_call`）。若走通用路由：`_exec_tool` pop 出 rid → 把**整次 remote_call_tool 调用**原样发到对端 → 对端又执行 remote_call_tool(同一个 rid) → 弹回来——无限套娃。2026-09-17 起 `_REMOTE_ADMIN` 六件套（原五件 + remote_call_tool）双名均豁免，注释写明豁免理由。

**验证**：remote_tools.py 末尾 return 列表六件套；`/restart` 生效。

### 后记：升级为所有远端调用的统一通道（2026-10-11，commit 212f33a）

普通工具 schema 不再注入路由参数（[路由参数退役](#统一走-remote_call_tool普通工具路由参数退役2026-10-11用户裁定commit-212f33a)，2026-10-11，commit `212f33a`）后，本工具从「远端独有工具/MCP 的缺口补齐」升级为**所有远端调用的统一通道**——普通文件/命令/服务工具在远端执行也显式走它，docstring 同步升级为【远端调用统一通道】。`_REMOTE_ADMIN` 豁免（防套娃）与 arguments 容错层不变。

## hub 桥实例接入：remote_connect 识别 hub URL + 休眠即注册（2026-12-12，commit 3626b7a）

此前 `remote_connect` 只能连「有端口的独立实例」；hub 桥里的子进程实例无端口，探测 `POST <url>/api/status` 404 → 永远连不上。修复分两侧：

### hub 侧：实例可寻址 API 面

`/<repo>/api/*` 桥转发 + `/<repo>/ws` 远端消息通道 + 休眠语义（探测不唤醒、显式请求唤醒）——详见 [实例 Hub · 后记十六](instance-hub.md)。

### remote_tools 侧（src/remote_tools.py）

- **hub URL 自动识别**：目标是 hub 域名下的 `/<repo>/` 形态时，不再因探测失败拒连——休眠实例也**立即注册为 `sleeping`**（不必等冷启），文案说明「首条消息/工具调用自动唤醒」（唤醒由 hub 侧 `_wake_instance` 完成）
- **自动 id 改 `hub-<repo>`**：同一 hub 下多个实例共享端口，老的按端口命名 `agt-9100` 会撞名
- **老形态零影响**：直连端口的独立实例（`agt-8000` 等）行为不变
- 注意：未重启的旧实例进程跑旧 `remote_tools`——连在线 hub 实例可以，但拿不到休眠即注册 + `hub-<repo>` id

### 验证

真实 e2e（GameFramework 实例，休眠 → 注册 → 冷启 122.9s 唤醒 → remote_call_tool 成功）+ 单测 22/22。

## 本机执行提示列举组网实例：`_format_local_hint`（src/mesh/transport.py，2026-10-16，commit a31f9c2）

**改动（commit a31f9c2「mesh: surface grouped instances in local-exec hint」，涉及 `src/mesh/transport.py` + `tests/test_transport.py`）**：工具在本机执行时的提示从固定文案升级为**列举已组网实例**——`_format_local_hint()`（transport.py:198-210）新增 `instances` 参数，渲染点 transport.py:214：

```
旧：[提示] 本次在本机执行.
新：[提示] 本次在本机执行。已组网实例：AVG-Main——要操作它们那边的文件/命令/工具，用 remote_tool（前缀 rem_）调用，不要让用户手动切换终端。
```

**语义**：存在已组网实例时，当步工具结果里就给出「远端操作走 `rem_` 前缀远程工具」的引导——引导前置到提示层，不等用户手动切终端或模型错位操作后才纠偏。

**注意**：`rem_` 前缀远程工具与 `src/mesh/` 传输模块的完整机制 wiki 尚未成页，本节只记此条提示改动。

## ## 外部脚本如何推事件给实例：HTTP 回调通道（非 Agent 通道，2026-09-19）

本节的三条通道（工具级 / `remote_message` / `remote_ask`）都是**Agent 自己**用的。**外部进程**（脚本、后台服务、定时任务、另一台机器、CI）没法调这些工具——它的入口是 **HTTP 回调**：

```
POST http://<实例地址>/api/callback
  X-Cb-Token: <该实例 settings.json 的 callback_token>
  {"text": "…", "source": "ci"}          → 消息进对方 inbox + 唤醒它跑一轮
  X-Cb-Type: file + raw body              → 文件落 scnet_inbox/ + 推通知唤醒
```

三者关系速记：**回调 = 消息驱动**（进对方上下文，它自己决策）；**`/api/tool/exec` = 工具路由的落地端**（零 LLM，不进对方上下文，`remote_call_tool` 底层就是它）；**组网连接表**只决定 Agent 侧 `remote_instance_id` 能路由到谁——与外部回调互不依赖（回调只需地址 + token）。

2026-09-19 配套交付：用户提案「其它实例不清楚怎么让脚本向自己推消息」→ ① 对外文档 `docs/external-injection.md`（三层通道 + 可抄的 `push_event()` + 五条实战坑）；② `{func:runtime_env()}` 追加【外部事件注入】指路（凡装配 runtime_env 的实例，重启后模型自带这条认知）；③ 修掉 `api_callback` 硬编码 `~/.agt/settings.json` 导致 **AGT_HOME 非默认环境（CNB 容器）下回调全被拒** 的 bug（改走 `config.load_runtime_settings()`，commit `523f8ba`）。详见 [外部事件注入](../features/external-injection.md)。

## 已验证（E2E 8001 mock 实例）

单进程起 mock 实例（8001，避开在忙的 8000）完整链路：connect 探测注册 / 远程 read（`[remote:t8001]` 前缀 + 内容 + file_version）/ **路由标记 pop 副作用**（时名 server_id，不进远程参数）/ 远程 edit 改文件 / 复核新 version / 未知工具模型可读错误 / 本地无标记直通 / SYSTEM 注入 / disconnect 清理——全过。commit `6b5ca52`（spec 五步全绿）。

**两个调试插曲（复用价值）**：

- **main.yml 装配方插入坏块**：run_python 脚本往两份 main.yml（`~/.agt/main.yml` L37 与 `src/assets/main.yml` L22，runtime_env 段后）插 `{func:load_remote_instances()}` 行，第一次按"下一个同级 `- `"找块边界产生嵌套缩进坏行 → yaml 解析报错；第二次先删坏行重插才干净。教训：**脚本改 yml，收工前必须 `yaml.safe_load` 验证通过**。
- **mock `/api/status` 连续 500 两次**：手写 mock dict 相继缺 `_current`、缺 `_lock` 而炸——/api/status 的字段面比想象宽（依赖 AgentRegistry 内部状态），最终 mock 直接**继承真 `AgentRegistry`** 才过。对照：**`/api/tool/exec` 只依赖 `agent.tools`，依赖面比 status 轻得多**（connect 探测走 status，工具执行不走）。

## 配置 repo 级覆盖：角色实例认知/配置双隔离的地基（2026-08-31，commit 10d717e）

**游戏组网愿景第一步（用户裁定 2026-08-31）**：此前所有实例读的都是全局 `~/.agt/` 四件套（main.yml / models.json / settings.json / mcp.json）——角色实例无法各持配置。统一解析入口 `config.config_file(name)`（src/config.py）：

- `<cwd>/.agent/<name>` 存在 → 用它（**repo 级覆盖**，文件级整份生效、非字段合并）；否则 `~/.agt/<name>` 全局兜底
- **写侧跟随读到的那份**：本地被读 → 保存写本地；全局被读 → 写全局。`seed_main_agent` 播种仍写全局（不动本地独立主声明），读侧返回本地；/agents 管理页 `_main_` 保存与读侧同源（note 动态显示实际路径）
- cwd 在 import 时锚定（进程启动目录 = workspace）
- 接入六处：config.py 两常量（models/settings——加载/保存/mtime 惰性重载自动跟随）+ `seed_main_agent` + chat.py mcp 连接 ×2 + server.py `_main_` 保存

**角色实例组网用法**（每 repo 一个实例、各自 cwd 启动）：

```
D:\Games\Director\   .agent/{main.yml, models.json}    ← 导演 persona + 独立模型面（creative-kimi）
D:\Games\Media\      .agent/{main.yml, settings.json}  ← 多媒体专家 persona + 独立窗口/折叠参数
```

认知（persona/装配）与配置（模型/参数/MCP）**双隔离**、互不污染；`~/.agt/` 全局只是无本地时的兜底。**本 repo（自我迭代仓库）无 `.agent/models.json` 等本地配置 → 行为不变，纯增量能力**；`/restart` 后生效（当前进程仍是旧代码）。

验证：临时 cwd 带本地四件套 → MODELS 只见本地条目（default 本地）、settings 本地读、seed_main_agent 返回本地 main.yml、文件不存在名回退全局；无本地对照 → 全局路径（现状完全不变）。8+1 项全过，commit `10d717e`。解析规则速查与 `ensure_lsp` 持久化注意（LSP 条目仍固定写全局）见 [config-and-models · 配置文件解析](../guides/config-and-models.md)。

> 与组网工具链的分工：remote_* 五件套解决**实例间怎么通信**，本节解决**每个实例自己是谁**（认知与配置从哪来）——多实例角色化的两块地基，至此齐了（下一步：角色 persona 纯粹化 + 资产工作流封装）。

### UI 补全：设置页配置来源切换（2026-08-31，commit ad0f385）

repo 级覆盖（上）落地的是「读侧自动本地优先」；本节补上**显式选择**（commit ad0f385，用户裁定「设置页保存和读取时需要能选全局还是本地」）——WebUI 设置弹窗顶部新增「配置来源」切换条三按钮：

- **生效份**（默认，现状自动）：本地优先 + 「📦 本地覆盖生效中」徽章（`active_scope`）
- **🌐 全局 ~/.agt**：显式查看/编辑全局那份
- **📦 本地 .agent**：显式查看/编辑本 repo 覆盖份（不存在时提示「保存将新建」）

语义要点：显式模式下载入的是**该份原始文件内容**（非生效运行时视图）；**写非生效份只落盘不热应用**（改全局但本地覆盖生效中 → 存档备用，保存提示明确说明），写生效份照旧热应用（reload + apply_config）。实现三层（config.py 六个 scoped 函数 / server.py WS+REST scope 参数 / index.html 切换条与保存链路），语义表与函数细节见 [config-and-models · 设置页配置来源切换](../guides/config-and-models.md)。

角色实例（导演/多媒体等）至此可在**各自 repo 的 WebUI** 里直接管理自己的模型卡与运行参数，也能查看/编辑全局兜底份——10d717e（读侧自动优先）+ ad0f385（UI 显式选择）拼成完整闭环。

## 边界与后续

- 远程工具箱以对方 `/api/status` 报告的 tools_count 为信息展示（具体工具 schema 未拉取投影——模型按通用工具语义调用，未知工具错误文案兜底；2026-09-06~10-10 LLM 视图曾注入 remote_instance_id 路由参数，2026-10-11 起退役——见 [改名章节](#路由参数改名-remote_instance_id--全工具-schema-自动注入2026-09-06用户提案)与[退役章节](#统一走-remote_call_tool普通工具路由参数退役2026-10-11用户裁定commit-212f33a)；远端独有工具/MCP 与全部远端调用统一走 `remote_call_tool`——可先 name="get_tool_schemas" 探远端清单再直调，见 [remote_call_tool 章节](#remote_call_tool远端独有工具mcp-的统一通道2026-09-17用户提案)）
- 消息级驱动（remote_message / remote_ask）**已实现**（2026-08，见 [跨实例消息通信](#跨实例消息通信remote_message--remote_ask2026-08)）——与工具级直执行互补：工具级=远程纯「手」（零 LLM），消息级=让对方带自己上下文干活（对方一轮 LLM）
- 公网使用需隧道 + 鉴权（本期与全服务同信任模型）
- **新环境探索的引导**：README「Agent 上手指引」节（2026-08 新增）——`/status` 环境盘点 → AGENTS.md → workspace 结构 → .agent/ 三件套 → models.json → remote_connect 组网 → 框架参考；新实例首轮对话前读它就知道该探索什么（CNB 云容器部署场景的实测教训，见 [v0.22.0 发布记录](../releases/v0.22.0.md)）
## 统一看板：dashboard 管理面（2026-10-15，spec s_95425415，commit 99addf8）

**`agt-web --dashboard [port]`（默认 9100）**——不装配 Agent 的纯管理面，把本机/局域网/cpolar 公网的多实例收进一张卡片区：状态轮询（🟢🟡🔴）、本地实例启停（杀树/接管）、自动发现（netstat + cpolar 域名推断）、拉线（对 A 调 `/api/remote/add`）、互动群聊流（InteractionHub 旁听 remote_* 调用）。组网端点**零改动**——dashboard 只是它们的批量消费端；拉线状态跟随 A 的 session 存档（`extra_state.remote_servers`，见[串台后记二](#后记二轮裁定改存-session-存档-extra_stateremote_servers2026-09-18--二commit-a2cd6fc用户裁定)），**A 重启后需重拉网线**（既有设计非 bug）。机制、端点与冒烟套件详见 [dashboard](../features/dashboard.md)。

