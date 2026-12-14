# 定时/到点任务调度 · add_schedule（src/background.py + background_tools.py）

> v0.23.1（2026-09-04，commit `3c287c8`）给 at 补上**每日闹钟**短格式——本页是该子系统首次建页。

## 职责

- **src/background.py**：后台调度线程，`_loop` 周期扫描 `next_fire`，到点把消息推给 Agent 触发一轮（唤醒链见 [user-interaction · 后台通知 wake 语义](user-interaction.md)）
- **src/background_tools.py**：工具入口十一件——服务管理五件（`start_service` / `stop_service` / `list_services` / `service_logs` / `service_stdin`；旧名 `send_to_service` 保留为 hidden 别名，只透传 name+message）+ 服务监听两件（`service_watch` / `service_unwatch`，2026-10-16 注册，见[服务退出通知监听者](#服务退出通知监听者watchers-名单谁启的服务谁收任意实例可挂摘监听2026-10-16用户提案commit-e0e7150)）+ 后台任务查询（`check_bg_task`，2026-09-06 注册）+ 调度三件（`add_schedule` / `cancel_schedule` / `list_schedules`），LLM 可直接调用
- 触发三类：**interval**（每 N 秒）/ **at**（到点；v0.23.1 起支持每日闹钟）/ **组合**（every_seconds + at 同给：at 相位起步、之后每 N 秒循环，2026-09-18）

## Schedule 数据结构（dataclass）

| 字段 | 含义 |
|---|---|
| id / name | 任务标识与名字 |
| kind | `"interval"` \| `"at"` |
| spec | interval=秒数；at=触发时间戳 |
| message | 静态推送文本（2026-10-05 起与 action/code 可**同给**——message 为附言，主从语义见[下节](#三通道主从语义codeaction-主通道--message-附言2026-10-05用户两轮裁定commits-458475c--6c3f770)） |
| action | `{"tool":..., "args":...}` 到点执行该工具拿结果（动态消息，如 web_search）——主通道之一，产物参与拼接（顺序居中）；空返回不算产物 |
| code | 触发时跑的 Python 代码（2026-10-04 · [autonomous 融合](#autonomous-融合code--deadline--mode-三参数--旧纯自主模式整体退役2026-10-04用户提案commits-0716fc0--01edc18)）——stdout 尾部 + `result` 变量作为消息；空产物=code 段自身不产出（**主通道 code+action 全空 → 该次全静默**，message 附言不单独发） |
| deadline | 截止时间戳（2026-10-04）——`_loop` 扫描时过期任务自动删除（取代 autonomous 的 end_time） |
| mode | 注入策略（2026-10-04）：`immediate` \| `idle`（默认）\| `skip`，busy 时三分岔 |
| repeat | interval 是否循环；at+daily 每日闹钟 |
| daily | at 每日模式锚点 `"HH:MM[:SS]"`（每日闹钟触发后据此重算） |
| next_fire | 下次触发时间戳 |

## add_schedule 语义（v0.23.1 起）

- 触发方式二选一：`every_seconds>0`（repeat 控制是否循环，默认循环）；`at` 完整 ISO 或短格式
- 推送内容三通道（2026-10-05 起可**同给**：code/action 主通道 + message 附言，见[三通道主从语义](#三通道主从语义codeaction-主通道--message-附言2026-10-05用户两轮裁定commits-458475c--6c3f770)；10-04 融合版曾为互斥三选一）：`message` 静态文本；`action`(+`action.tool`/`action.args`) 到点执行拿结果；`code` 触发时跑 Python 代码拿 stdout 尾部 + `result` 变量（主通道产物全空=该次全静默，message 不单独发）
- `deadline`（2026-10-04）：ISO 截止时间，过期任务 `_loop` 扫描时自动删除
- `mode`（2026-10-04）：注入策略 `immediate` \| `idle`（默认）\| `skip`——agent busy 时三分岔（打断 / 排队 / 放弃），详见[下节](#autonomous-融合code--deadline--mode-三参数--旧纯自主模式整体退役2026-10-04用户提案commits-0716fc0--01edc18)
- `repeat` 参数默认 **None**：按 at 格式**语义分发**（显式传值优先）
- **组合**（2026-09-18）：every_seconds + at 同给 = at 相位起步、之后每 N 秒循环——见[组合模式](#组合模式every_seconds--at--at-相位起步之后每-n-秒循环2026-09-18commit-9a88107用户提案)

## autonomous 融合：code / deadline / mode 三参数 + 旧纯自主模式整体退役（2026-10-04，用户提案，commits 0716fc0 + 01edc18）

**动机**：早期「纯自主模式」（autonomous：`set_autonomous` 开启后打断 answer、续跑当前轮 react loop）实际应用中渐渐被 schedule 定时唤醒替代——用户裁定（2026-10-04）把自主能力**融合进 add_schedule**：自主循环退化为「一个带 code + immediate 的循环任务」，autonomous 全家（工具五件 + /autonomous 命令 + agent 状态机 + WebUI 开关）整体退役。两段提交 `0716fc0` + `01edc18` 已推送，净 **-318 行**。

**三个新参数**：

| 参数 | 语义 | 取代的旧物 |
|---|---|---|
| `code` | 触发时执行一段 Python（`agent` 变量可用），`result` 变量 + stdout 尾部作为消息推送；**空产物 = 该次触发静默**——自主循环「有话要说才说话」的等价物 | goal_check（PASS 才停 → code 返回空即不发声） |
| `deadline` | ISO 截止时间；`_loop` 扫描时 `now > deadline` 自动删除任务 | end_time / duration_minutes |
| `mode` | agent busy 时注入三分岔（见下表） | autonomous 的打断语义收敛为其中一态 |

**mode 三态**：

| 值 | busy 时 | 空闲时 |
|---|---|---|
| `immediate` | 塞 `pending_messages` 步边界插话（打断当前轮——原 autonomous 行为） | 正常唤醒一轮 |
| `idle`（默认） | 排队，等轮结束后再注入（原 schedule 行为） | 正常唤醒一轮 |
| `skip` | 直接放弃本次注入 | 正常唤醒一轮 |

**自主循环等价用法**：

```python
add_schedule(name="auto-loop", every_seconds=300, deadline="2026-10-04T22:00",
             mode="immediate", code="done = 检查目标(); result = '' if not done else '目标达成，汇报收尾'")
```

**删除清单（7 文件）**：

| 文件 | 删了什么 |
|---|---|
| real_tools | `make_autonomous_tools` 五工具（set / exit / status / set_goal_check / check_goal） |
| agent.py | autonomous 状态字段 + 方法 + run loop 两处续轮块 + CLI 三事件（-102 行；**`pending_messages` 保留**——忙时插话与 schedule immediate 共用通道） |
| commands | `/autonomous` 命令组 + 注册块 + `/clear` 调用点 |
| server.py | status 字段 + insert_message 门控（busy 插话改**无条件入队**）+ 炸点分支 |
| index.html | autonomousMode / setAutonomousMode / case 三事件（12 处清零） |
| tool_briefs | 五条简报 |
| background.py / background_tools.py | （增侧）Schedule 三新字段 + 三 add 方法签名扩展 + deadline 扫描删除 + restore/export 透传 + 工具参数校验 |

**验证**：①七项语义单测全过（code 产物 / 空静默 / 异常回显 / idle 排队 / immediate 插话 / skip 放弃 / deadline 到期删除）；②持久化往返——export/restore 三分支全带新字段（重启存活）；③L2 隔离实跑——旁路实例 3s 就绪 + callback 注入真实一轮健康运行 190s+ 无 NameError。

**生效与存量兼容**：引擎层改动，`/restart` 后新工具面可用（`add_schedule(code=..., deadline=..., mode=...)`）、旧五工具消失；历史 meta.json 里的 `autonomous_*` 键变**无害冗余**（restore 不再读）。

**关联**：[user-interaction · 后台通知 wake 语义](user-interaction.md)（idle 排队复用 inbox/唤醒链）· [气泡交互 · 插话机制](user-interaction.md)（immediate 的 pending_messages 步边界通道）。

### 后记：add_schedule 参数级描述补全——十参 param_descriptions + mode enum 下拉（2026-10-10 · 三，用户问诊，commit e758270）

**触发（用户问诊，与[编辑弹窗 tool/args 之问](#后记三编辑弹窗不丢-toolargs-实证--带工具任务只读提示行2026-10-10--三用户问诊commit-e758270)同轮）**：「mode 字段是干嘛的？看起来没有 description」。

**mode 语义**（busy 时注入三分岔，详见上表 mode 三态）——`idle`（默认）到点产出后 `push_message` **排队等空闲**、轮间隙消费；`immediate` Agent 忙时**打断当前轮**（塞插话队列步边界注入，与用户插话同款，即旧 autonomous 语义）；`skip` 忙时**放弃本次**注入。

**为什么「看起来没有 description」——两层描述只补了一层**：

| 层 | 此前状态 | 谁消费 | 缺了会怎样 |
|---|---|---|---|
| 函数 docstring | ✅ 一直有（mode 三态语义写在里面） | LLM 的工具 schema | 模型侧其实知道怎么用 |
| 参数级 `param_descriptions` | ❌ 空 | 🔧 [工具表单弹窗](tool-form.md)的 placeholder / description | 人眼在弹窗里只看到光秃秃的参数名，无从判断 mode 填什么 |

**修复（commit `e758270`，src/background_tools.py）**：

1. `add_schedule` **全部 10 个参数**补 `param_descriptions`（name / every_seconds / at / message / code / action / deadline / mode / repeat / daily）——工具表单弹窗 placeholder 与 LLM schema 双受益；
2. `mode` 额外加 **enum** `["idle", "immediate", "skip"]`——工具表单弹窗渲染成**下拉框**（合法值约束双保险，用户不用猜字面量）。

**生效**：引擎侧 schema 改动，`/restart` 后生效（重启后弹窗 placeholder 与 mode 下拉同步出现）。

## 三通道主从语义：code/action 主通道 + message 附言（2026-10-05，用户两轮裁定，commits 458475c + 6c3f770）

**动机**：用户问询「同时传了 message / code / tool，是都执行并注入吗？」——问出融合版实现两处暗坑：

1. **互斥三选一**：优先级 `code > action > message`，只有第一个非空通道被执行并注入，其余静默忽略——「心跳 code + 固定 message」这类组合无法表达；
2. **code 静默吞掉一切**：code 空产物（该次静默）时 message / action 一并被吞，code 异常同理——「有事才说 + 没事报平安」做不到。

**语义（`_produce` 重写，src/background.py；v1 初版=三通道独立执行、产物拼接，v2 按用户裁定收敛为主从）**：

| 通道 | 执行 | 产物 |
|---|---|---|
| `code` | exec（`agent` 变量可用） | stdout 尾部 + `result` 变量 |
| `action` | 到点调工具拿结果 | 工具返回 |
| `message` | 静态文本 | 原文 |

- **主从裁定（v2，用户）**：code/action 是【主通道】（干活/判定），message 是【附言】——传了主通道且其产物全空 → **该次全静默（message 不单独发）**；有产物 → 按 **code → action → message** 顺序拼接注入；只传 message → 正常注入（心跳场景）。
- code 失败算「有产物」（错误段入拼接，不静默）；tool 空返回不算产物（与 code 静默对齐；**工具层空输出占位符「(无输出)」同样归一化为空**——v2 漏的口子，见[下方后记](#后记无输出占位符击穿-tool-静默归一化补齐2026-10-05--三用户实锤commit-9d6cadd)）。

| 场景 | 行为 |
|---|---|
| 只传一个 | 与旧版完全一致（向后兼容） |
| code 静默 + message | **全静默**（v2：message 是附言不单独发） |
| code 失败 + message | 错误段照常入拼接，message 仍发出（不短路） |
| tool 空返回 + message | **全静默**（空返回/「(无输出)」占位符都不算产物，v2 + 后记） |
| 三全（都有产物） | code 结果 → action 结果 → message 依次拼接注入 |

**验证**（七场景全过）：仅 message → 发；仅 code 静默 → None；code 静默+message → 全静默；code 有产物+message → 产物+附言；tool 空返回+message → 全静默；tool 有产物+message → 产物+附言；code 失败 → 错误+附言。同日 · 三 v3 补验三场景（占位符/空串/有产物）全过，见后记。

**生效**：site-packages 已同步（commit `6c3f770`），重启实例后新语义生效；**已存在任务无需重建**（持久化的是参数本身，语义在代码侧）。

### 后记：「(无输出)」占位符击穿 tool 静默——归一化补齐（2026-10-05 · 三，用户实锤，commit 9d6cadd）

**触发**：用户实锤——run_python / run_shell 这类工具在输出为空时，工具层返回的不是空串而是占位符 **「(无输出)」**（real_tools 两处：`return out or "(无输出)"`）。对 v2 的判空来说它是**非空字符串** → 被当产物 → 「tool 空返回 + message → 全静默」被击穿：明明啥都没干却照常注入一段「(无输出)」+ 附言。

**修复（src/background.py `_produce` tool 分支，commit `9d6cadd`，site-packages 已同步）**：tool 产物归一化时把占位符视为空：

```python
result = str(self._agent.tools.call(tool, args) or "").strip()
if result in ("(无输出)", "(no output)"):
    result = ""   # 工具层空输出占位符（real_tools L364/L1896）不算产物（用户实锤 2026-10-05）
if result:   # 空返回不算产物（与 code 静默对齐，用户裁定 v2）
    primary.append(f"[{sch.name} · {tool} 结果]\n{result}")
```

**验证（三场景全过）**：tool 返回「(无输出)」+ message → 全静默（★修复点）✓；tool 空串 + message → 全静默（回归）✓；tool 有产物 + message → 产物+附言（不受影响）✓。

**至此三条静默通道闭环**：code 空产物 → 静默；tool 空串/占位符 → 静默；主通道全空 → message 附言一并静默。重启实例后生效。

### 后记：schedule code 通道 exec 双 dict 坑——顶层 import 进 locals、函数体只查 globals 必 NameError（2026-10-22，push-retry-ask-commit 实锤）

**触发**：后台任务 `push-retry-ask-commit`（SSH 推送重试，code 通道）到点失败：`NameError: name 'subprocess' is not defined`——code 里明明顶层 `import subprocess` 了。

**根因（`_produce` code 分支，src/background.py，约 L819）**：旧写法是三参数 exec：

```python
exec(sch.code, {"__builtins__": __builtins__}, g)   # globals ≠ locals
```

三参数形态（globals≠locals）下，code **顶层 `import` 绑定落进 locals(g)**，而用户 code 里 `def` 出的函数体执行时**只查 globals** → 函数内引用顶层 import 的名字必炸 NameError（2026-10-22 `push-retry-ask-commit` 实锤：code 内 `def _push_ssh` 引用顶层 import 的 `subprocess` 即炸；最小实验复现一致）。

**修复（单 dict，globals=locals 同一个）**：

```python
g = {"agent": self._agent, "result": None}
exec(sch.code, g)   # 顶层 import 与函数定义同住 g，函数体经 globals 正常可见
```

`with _cl.redirect_stdout(buf)` 的 stdout 捕获包裹保持不变——code 通道「stdout 尾部 + `result` 变量」产物语义不动。

**施工插曲**：首笔 edit 误把 `redirect_stdout` 包裹行删掉（new_string 只含 exec 行）——第二笔当场补回，最终形态如上。多行替换时新串务必带全被替换段的每一行。

**兼容与生效**：

- 引擎代码改动，`/restart` 后 schedule code 通道支持「顶层 import + 函数定义」的常规写法；
- **旧进程在岗期间**：任务侧用平铺写法（不 `def` 函数、顶层顺序执行）立即绕开，无需等重启——本次重试任务已重建为平铺版 `push-retry-ask2`（每 10 分钟），在旧代码上也立即可跑。

**验证**：修复后最小实验——顶层 `import subprocess` + `def` 内引用 + `result=` 变量 + stdout 双段捕获，全过 ✅。

### 后记：code 通道产物口径升级——result 优先、stdout 不再随发（2026-10-23，push-retry-asmwf 实锤）

**触发（2026-10-23，push-retry-asmwf 实锤）**：同一后台 code 任务第二次被污染——`push-retry-ask-commit` 之后，`push-retry-asmwf`（SSH 推送重试）到点注入的消息里，混进了**一行 hook 工作流日志**：

```
🔍 自动工作流[wiki_auto_maintenance] 完成: [wiki-updater_6] done：已更新 wiki：装配 workflow 名字键 bug + 长轮多图缓存归因
```

上一轮实测抓到的是 **CLI spinner**，这一轮换成**自动工作流日志行**——两者同根：`redirect_stdout` 是**进程级**重定向，捕获窗口内**任何线程/工作流**的 print 都会落进同一个 buf。

**结论：过滤追不上噪音形态，改语义**——`_clean_code_tail` 这类「按形态穷举清洗」永远有新变体（spinner → 工作流日志 → …）。code 通道的**权威产物本来就是 `result` 变量**，stdout 只是脚本随手 print 的调试信息，不应与产物同级外发。

**修复（src/background.py `_produce` code 分支）**：

| 情形 | 旧行为 | 新行为 |
|---|---|---|
| code 设了 `result`（非空） | `result` + 清洗后 stdout 尾巴**都发** | **只发 `result`**；stdout 一律不外发（仅作调试信息留在进程日志） |
| code 未设 `result` | 清洗后的 stdout 尾巴 | 清洗后的 stdout 尾巴（保留「靠 print 输出」类任务的既有写法） |
| 两者皆空 | 静默 | 静默（不变） |

`_clean_code_tail` 仍在无 `result` 路径上兜噪音，但它从「唯一防线」降级为「次要通道的兜底」。

**验证（三场景全过）**：**A** 混入 spinner + hook 日志行 → 只出 `✅ PUSH_OK`、垃圾零外发 ✓；**B** 真实输出 + spinner → 真实内容完整保留 ✓；**C** 全垃圾无 result → 清洗后为空、静默 `None` ✓。

**顺带确认**：本次改动插入位置的事故修复在位——`Scheduler` 类（L479–L900）完整、`_clean_code_tail` 模块级（L903–L921），无上一轮「edit 误删包裹行」式的结构性损失。

**口径变更**：上文 [三通道主从语义](#三通道主从语义codeaction-主通道--message-附言2026-10-05用户两轮裁定commits-458475c--6c3f770) 表格里 code 通道产物「stdout 尾部 + `result` 变量」自本改起应读作 **`result` 优先（设了 result 就不带 stdout）**；上一节「code 通道产物语义不动」的时间点为此前状态。静默判空链（code 空 / tool 空或「(无输出)」/ 主通道全空）不受影响。

**关联**：同根问题在用户侧回显的处置见 [用户交互 · WS 斜杠命令回显清洗](user-interaction.md#ws-斜杠命令回显清洗系统气泡混入-cli-spinneransi-噪音redirect_stdout-进程级全局2026-10-08用户实锤commit-9343107)（那处仍是「形态过滤」路线，治理手段不同）· [三通道主从语义](#三通道主从语义codeaction-主通道--message-附言2026-10-05用户两轮裁定commits-458475c--6c3f770)（产物拼接与静默语义）。

## 每日闹钟实现要点（src/background.py）

- `_DAILY_RE = ^\d{1,2}:\d{1,2}(:\d{1,2})?$` 判短格式；短格式校验时/分范围（`25:00` 报时间格式错误），ISO 已过时报「时间已过」，at 空串同样报格式错误（不静默吞任务）
- **`_next_daily_fire()` 同秒边界**：触发后从 daily 锚点重算下一未来时刻，候选 `<= now`（同一秒内触发也算过期）即再 +1 天——**当天绝不二次触发**，死循环根治；重算恒取下一未来时刻
- 触发后：每日任务**保留**（重算 next_fire）；单次任务触发后**删除**
- background.py imports 相应补 `re` / `timedelta` / `Optional`

## `_loop` 线程永不死 + per-schedule 异常隔离：倒计时归零不触发（8000 实锤 2026-11-09）

**症状（8000 实锤 2026-11-09）**：两 schedule 倒计时归零不触发——py-spy 全程**无 scheduler 线程**（静默死亡、零留痕），任务集体停摆无人知晓。

**根因**：fire 循环原有 try 只盖触发段，【锁定扫描段 / next_fire 重算 / `_persist`】在裸奔——任何一次硬异常直接透出 `while` 杀线程，此后全部任务永久停摆。

**修复两层（src/background.py `_loop`）**：

| 层 | 语义 |
|---|---|
| 单轮整体兜底 | `_loop` 单轮整体 try/except——异常记日志（含 traceback）后 sleep 继续下轮；结构性问题也只影响单轮而非永久停摆（**线程永不死**） |
| per-schedule 隔离 | 扫描段单条 try（单测实锤：毒任务在扫描段硬炸会饿死同轮其它任务）——毒任务本轮放弃（下轮再试），其余照常 |

**配套**：`self._lock` 由 Lock 改 **RLock**——`_loop` 触发删除在锁内调 `_persist`（自身再拿锁），Lock 不可重入会死锁。

同批自愈网姊妹篇：[agent_watchdog · Agent 卡住看门狗](agent-watchdog.md)（react 循环层）——同一哲学：**常驻线程任何异常都不许静默死亡**。

## 组合模式：every_seconds + at = at 相位起步，之后每 N 秒循环（2026-09-18，commit 9a88107，用户提案）

`add_schedule` 第三类触发（`add_interval_at`，src/background.py）：**every_seconds 与 at 同给**时，at 为【首触发相位起点】，之后每 seconds 循环一次。

| at 位置 | 首次触发 |
|---|---|
| 未来 | 等到 at 到点 |
| 已过去 | 自动对齐到下一个相位点立即起步：`at + ceil((now−at)/sec)·sec` |

**相位对齐（关键细节）**：`at=10:00` + 每 5min、现在 11:43 → 首次对齐 **11:45**（at 相位栅格的下一个点），不是「now+5min」那种会漂移的算法——固定在 at 的栅格上，多少次触发都不走偏。实现复用 `kind="interval"` 的现成循环重排，`_loop` 零改动。

**边界**：组合模式 at 只收**完整 ISO**（含日期）——短格式 `HH:MM` 无日期、与「相位起点」语义冲突，明确报错「组合模式要求 at 为完整 ISO」（不静默）；`repeat=False` 组合 = 只在 at 触发一次。

**验证（五场景全绿）**：① at 未来 → 首触发 = at 本身；② at 过去 + 每 5min → 对齐 11:45:00（相位不漂移）；③ 短格式 HH:MM 组合 → 报错提示 ✓；④ 单独 every_seconds / 单独 at → 回归不变；⑤ 完整 ISO 组合 →「首次 09-18 11:45:00（每 300s 循环，相位 10:00:00）」。

## 定时任务持久化：session.extra_state 落盘 + at_origin 相位锚（2026-09-18，commit 95649e3）

**动机**：此前调度任务只存内存 `_schedules`——`/restart` 即全丢，用户设的每日闹钟 / 循环巡检重启后消失、需逐条重设。本改（commit 95649e3，随 [v0.29.4](../releases/v0.29.4.md) 发布）把定时任务落 `session.extra_state["schedules"]`（随 meta.json 持久化），任务**跨重启存活**（组合模式 / 每日闹钟 / interval 循环全覆盖）。

**存什么**：任务定义 + **`at_origin` 相位锚**——**不存 `next_fire`**（存档期间时钟推进、重启耗时都会让快照过期，恢复时按锚点重算才是稳的）。

| 存档内容 | 语义 |
|---|---|
| 任务定义 | Schedule dataclass 各字段（name/kind/spec/message/action/repeat/daily…） |
| `at_origin` | 组合/interval 的相位起点；建任务时 at 未填 → 默认记 now（「假装第一次已在 now 触发过」） |

**恢复语义**：重启读档后按 `at_origin` 重算 next_fire——`at_origin + ceil((now−at_origin)/sec)·sec`，与组合模式的相位对齐同一套算法：**栅格不漂移**（重启前每 5min 一发，重启后仍落在同一栅格上）；每日闹钟按 daily 锚点重算。

**两个顺手修**：`Lock → RLock`（注册/摘旧/持久化嵌套加锁，可重入锁消死锁隐患）+ `_LOG` 补定义。

**验证**：与同名摘旧（8ed09c6）联测——同名再设后持久化 `extra_state["schedules"]` 无双份。生效方式 `/restart`（引擎层改动），重启后恢复链路读 `extra_state` 重建任务。

### 后记：三 bug 叠加——持久化从未生效，meta.json 从未出现 schedules（2026-09-18 · 二，commit e22062c，用户实锤）

**触发**：用户实锤——「meta.json 里没看到 schedules，重启电脑后 scheduler 任务也全没了」。排查确认 95649e3 的持久化**实际从未生效**，三个 bug 叠加：

| # | bug | 机制 |
|---|---|---|
| ① | **覆盖式重建抹掉直写值**（主凶） | `_persist()` 直写 `session.extra_state["schedules"]`，但 session 每次落盘前 `_capture_state()` 跑 `self.extra_state = self._state_provider() or {}`——用 Agent 收集清单（capture_runtime_state：plan/spec/autonomous/background_tasks）**整体覆盖** extra_state；清单里没有 schedules → **任意一次落盘都把直写值抹掉**，meta.json 从未出现该键（与 77 轮 `_agent_meta` 丢失同源的机制坑：extra_state 的写权归 provider） |
| ② | **恢复时机错误** | Scheduler 在 `Agent.__init__`（L296）创建——早于 session 装载；`__init__` 里的 `_restore()` 读 extra_state 时还是空的 = **恒空跑**（即使有值也恢复不了） |
| ③ | **旧任务沉没** | 用户旧任务创建于持久化生效前 + 直写值被抹 → 从未落过盘，重启后**无法恢复**（沉没成本，修复只保未来任务） |

**修复（commit e22062c）——单一真源架构**：

```
Scheduler._schedules（真源）
   ├─ export_state() ──→ capture_runtime_state 收集清单加入 schedules 键
   │                      （与 background_tasks 同款模式——覆盖式重建不再抹掉）
   ├─ _persist() ──→ 只调 sess.save()（save→capture→provider 收集→meta.json 单源落盘）
   └─ restore_state(items) ←─ restore_runtime_state（set_session/load 后的标准恢复点）
```

- **`Scheduler.export_state()`**：从 `_schedules` 序列化全部任务定义（name/kind/spec/at_origin/message/action/repeat/daily）——采集姿势从「调度器自己写 extra_state」改为「provider 收集时来取」
- **`capture_runtime_state`（src/agent.py）**：收集清单加入 `"schedules": self.scheduler.export_state()`——extra_state 覆盖式重建从此带着 schedules 走
- **`_persist()`**：删掉直写，只调 `sess.save()`——落盘路径单一化，meta.json 是唯一出口
- **恢复挂标准恢复点**：`restore_runtime_state`（set_session/load 后调用，此时 scheduler 已存在、extra_state 已从 meta.json 读入）调 `scheduler.restore_state(items)`；`__init__` 的 `_restore()` 调用删除（恢复时机 bug 消除）；恢复后按 `at_origin`/`daily` 锚点重算 next_fire（相位不漂移，与 95649e3 同一套算法）

**验证（mock 全链路，复刻 session 覆盖式重建）**：① add 2 任务 → `_persist` → 覆盖式重建后 `extra_state['schedules']` = 2 条 ✓（旧行为：被抹）；② 模拟重启 restore → watch/morning 都回来、相位重算正确（5min 循环 / 每日闹钟 894min=明早 09:00）✓。

**生效**：`/restart` 后——之后**新设的**定时任务才真正跨重启存活（`/restart` 一次落盘一次，meta.json 里即可见 `schedules` 键）。修复前经 v0.29.4 设置且已丢失的任务须重设。

**教训**：`session.extra_state` 是 provider 覆盖式重建的领地——**引擎/工具直写必被下一次落盘抹掉**（同族案例：`_agent_meta` 丢失）；凡需随 session 持久化的运行时状态，一律走 `capture_runtime_state` 收集清单申报 + `restore_runtime_state` 标准恢复点恢复。

### 补记：覆盖式重建的第二条豁免路——_EXTRA_STATE_KEEP 白名单（2026-12-14）

**补记（2026-12-14）**：上述「一律走收集清单申报」之外还有第二条豁免路——`session._EXTRA_STATE_KEEP` 键白名单（src/session.py）。首个进白名单的直写键：`"favorites"`（轮收藏，见 [bubble-interaction · 收藏刷新即丢后记](../features/bubble-interaction.md#后记收藏刷新即丢provider-覆盖重建抹掉-favorites_extrastatekeep-补白名单2026-12-14用户实锤commit-86e2abb)）——`/api/favorite` 无下划线直写被覆盖重建抹掉，刷新即丢。新直写键二选一：进 `capture_runtime_state` 收集清单申报（可带 restore 恢复点），或进 `_EXTRA_STATE_KEEP` 白名单（无需恢复逻辑的最简豁免）。

### 后记二：session 切换残留——restore_state 追加语义改全量替换（2026-10-09，commit f168e4c，用户实锤）

**触发（用户实锤）**：WebUI 下拉框切换 session 后，旧 session 的 schedule **还在跑**；新 session 里又建了同名任务——双份并存 + 到点消息串进新 session。

**根因：restore_state 是追加语义**。切 session 时 `restore_runtime_state`（标准恢复点，见[后记一](#后记三-bug-叠加持久化从未生效metajson-从未出现-schedules2026-09-18--二commit-e22062c用户实锤)）调 `scheduler.restore_state(items)`，但旧实现只往调度器里**添**新 session 的任务，旧 session 的任务一个不清。对比同一条恢复链路的其余项——plan / spec / background_tasks / remote_servers——**全是替换语义**（切会话即切换），唯独 scheduler 漏了这层。帮凶：`if not items: return` 早退——连「切到无任务会话」也不清旧任务。

**修复（src/background.py `restore_state`，commit f168e4c，/restart 后生效）**：

| 改动 | 语义 |
|---|---|
| 全量替换 | 先 `_schedules.clear()` + `_by_name.clear()` 再恢复读档任务——调度器内容整体跟 active session 走：**切走即停旧、切入即恢复新** |
| 空列表 = 纯清空 | 切到无任务的会话，旧任务同样不残留（早退分支删除） |
| 相位重算不变 | interval 按 `at_origin` 对齐下一未来相位点；at+repeat 重算 `_next_daily_fire`；at 单次已过去的丢弃（触发过了） |
| 幂等 | 同一 session 恢复两次结果一致（`/restart` 同会话不重复建） |

**验证（四场景）**：① session A 恢复 2 任务 → 切 session B（1 任务）→ 只剩 `['巡检B']`（A 的任务随切换清掉）✓；② 切到无任务 session C → 0 任务 ✓；③ 同 session 恢复两次 → 任务 ×1（幂等）✓。

**教训**：`restore_runtime_state` 恢复链上的每一家族（plan / spec / background_tasks / schedules / remote_servers…）语义必须统一为**替换**——追加式恢复只对「永不切会话」的进程成立，而切会话是常态入口。

## 同名覆盖摘旧：重复投递根因修复（2026-09-18，commit 8ed09c6，pre_post 实锤）

**bug**：同名任务再设（如改触发时间重设）时，`_by_name[name]` 被新 id 覆盖，但 `_schedules[旧id]` **残留**——`_loop` 扫的是 `_schedules`，两个同名任务各自到点**各投一次** → 重复投递（commit 8ed09c6）。

**实证链**：① events.jsonl 里同一条 `[后台通知·pre_post]` 消息出现两次 turn_start（一字不差）；② 当时 `list_schedules` 已空——该任务是单次且已触发完，双投只可能来自「旧条目残留」；③ 复现：`add_at("pre_post", ...)` 设第二次，`_schedules` 出现两条。故事还原：用户先后设过两次同名任务（改触发时间）——名字只指向新的，旧的还在跑，到点各推一遍同一条消息。

**修复**：三处注册段（`add_interval` / `add_interval_at` / `add_at`）统一——`_by_name` 已有同名 → 先 `pop` 旧 `_schedules` 条目再注册新条目。

**验证**：同名改时间再设 / 同名改间隔再设 → `_schedules` 各只剩 1 条；持久化 `extra_state["schedules"]` 无双份；py_compile ✅。

**与正常语义的边界**（哪些「重复」不是 bug）：

| 情况 | 性质 |
|---|---|
| 同名再设 → 双投（本次修的） | bug，已修 |
| 循环任务每周期推一次（message 静态文本每次相同） | 正常语义 |
| service_exit 退出通知迟到（如 852 轮） | 旧事件迟到投递，内容相同但只此一条 |

## 展示适配

- `list_schedules` / `/api/status` snapshot：每日任务展示「每天 09:00 (还有Ns)」，单次任务带「单次」标注
- 后台看板的定时任务分组同步可见每日任务
- （2026-10-07 起）抽屉定时任务组头部「＋ 添加」+ 每行 ✏ 编辑 / 🗑 删除——CRUD 见下一节

## 抽屉定时任务 CRUD：reschedule 部分更新 + 手动添加/编辑/删除弹窗（2026-10-07，用户提案，commits 5118753 + 25c23e3）

**动机（用户提案）**：schedule 创建后「下次触发时间 / every_seconds / deadline」就改不了了（只能 cancel 再重建，任务 id 也跟着换）——提案：抽屉里可以直接改；并支持手动添加日程（弹窗填表单）。

### 后端：Scheduler.reschedule 部分更新（src/background.py）

```python
def reschedule(self, name, every_seconds=None, at=None, deadline=None,
               repeat=None, message=None) -> str
```

| 参数 | 更新语义 |
|---|---|
| `every_seconds` | 改间隔：`kind=interval` + **新相位锚 `at_origin=now`** + `_phase_next` 重算 next_fire；≤0 拒绝 |
| `at` | 改首触发/下次触发时刻：interval 任务以 at 为新相位锚重算 next_fire；非 interval 转 `kind=at` 单次到点 |
| `deadline` / `repeat` / `message` | 直接覆盖 |

关键设计：**未提供的字段保持原值；任务 id 不变**（进行中的对 id 的引用不断）——与 add 的「同名覆盖摘旧」（换 id）形成对照。无此任务返回 `[无此任务] name`；成功返回新 next_fire 摘要。改完 `_persist()` 落盘（extra_state 真源 `export_state` 自动带上新值）。

### 三端点（src/server.py）

| 端点 | body | 行为 |
|---|---|---|
| `POST /api/sched_upd` | `{name, every_seconds?, at?, deadline?, repeat?, message?}` | → `scheduler.reschedule`（部分更新） |
| `POST /api/sched_add` | `{name, every_seconds?, at?, deadline?, repeat?, message?}` | at 有值 → `add_interval_at`；否则 → `add_interval`；两者都没填明确报错 |
| `POST /api/sched_del` | `{name}` | → `scheduler.cancel` |

### 前端：弹窗表单（src/static/index.html）

后台看板抽屉定时任务组：

- 组头部「⏰ 定时任务 **[＋ 添加]**」→ `schedModal()` 空表单
- 每行下方「**✏ 编辑**」「**🗑**」→ `schedModal(name)` 预填 / `schedDel(name)`（confirm 后取消）

`schedModal` 弹窗六字段：任务名（编辑态 readonly）/ 间隔秒（every_seconds）/ 首触发 at（ISO）/ 截止 deadline（ISO，留空=不限）/ 循环触发勾选 / 推送消息（到点注入给 Agent）。`schedSave` 按有无原名分流 `/api/sched_upd` vs `/api/sched_add`；成功 → toast + 关弹窗 + `renderSvcDash()` 即时刷新（该函数因此改 async）。回填数据源：渲染时 `window._dashSchedules` 暂存 schedules。

**边界**：表单只覆盖 message + 时间参数族（every_seconds/at/deadline/repeat）；action/code 类复杂任务（三通道主从语义见上）仍走 `add_schedule` 工具——弹窗新增走的是 `add_interval(_at)` 真实管线，与 Agent 创建完全同源。

**插曲**：弹窗代码插入时锚点误吞了 `renderSvcDash` 的 `async` 前缀——JS 语法自检（node --check）当场抓到并修复（commit `25c23e3`）。

**生效**：commits `5118753` + `25c23e3`；site-packages 已同步，`/restart` 后生效。

**关联**：同名覆盖摘旧（add 的换 id 语义对照，见上）· 服务看板交互四件套（同抽屉服务组的按钮排，见下）。

### 后记：编辑弹窗保存 500——deadline ISO 字符串撞 float() + at 回填展示格式（2026-10-10，用户实锤，commit a516ce7）

**触发（用户实锤）**：抽屉编辑弹窗点保存恒报 `POST /api/sched_upd 500`，前端跟着炸 `Unexpected token 'I', "Internal S"... is not valid JSON`——**两个报错是同一件事**：后端裸 500 的响应体是 HTML，前端 `r.json()` 解析必炸。

**根因——deadline 前后端类型不匹配**：编辑弹窗的 deadline 输入框预填的就是 ISO 字符串（`new Date(...).toISOString().slice(0,16)` → `"2026-12-31T23:59"`），保存时原样 POST；而 `reschedule` 后端直接 `float(deadline or 0)` → `float("2026-12-31T23:59")` → ValueError 未捕获 → 500。**10-07 落地时只测了「新填」，没测「预填值原样回存」的往返**。

**修复（四件，commit `a516ce7`，src/background.py + src/server.py + src/static/index.html）**：

| # | 改动 | 效果 |
|---|---|---|
| ① | 新增 `Scheduler._parse_deadline` 静态方法：数字时间戳 / ISO 字符串（`Z`→`+00:00` 后 fromisoformat）/ 空串三形态容错，解析失败抛 ValueError | `reschedule` + `/api/sched_add` 统一改用它——ISO deadline 正常保存；垃圾输入返回 `[deadline 无法解析: …]` 明确文案（不炸 500） |
| ② | `/api/sched_upd` 整体包 try/except → `{ok: false, error: …}` | 任何异常不再裸 500（连带治好前端 JSON 解析炸） |
| ③ | `snapshot()` 补 `fire_at_iso` 字段，弹窗 at 回填改用它（原来是 `%m-%d %H:%M:%S` 展示格式） | at 型任务原回填展示格式——编辑后直接保存必报 `[时间格式错误]`（第二颗同源雷，顺手拆掉）；现在回填→保存往返 ✓ |
| ④ | `reschedule` 周期**未变**时不再重置相位锚（`at_origin` / `next_fire` 保持） | 修「只改消息/deadline 也把 next_fire 拍到 now+sec」的静默漂移 |

**验证（全过）**：① interval 任务只改 message 保存 → 间隔 3599s→3599s、next_fire 相位保持 ✓；真改周期（7200s→7199s）才重算 ✓；② at 型任务编辑弹窗打开→直接保存 → 通过 ✓（修复前必报时间格式错误）；③ 垃圾 deadline（如「明天」）→ `{ok:false}` 带明确文案，不再 500 ✓。

**口径变更**：上方后端参数表「deadline / repeat / message 直接覆盖」自本改起应读作 **deadline 先过 `_parse_deadline` 容错解析**；「every_seconds → 新相位锚 at_origin=now」自 ④ 起应读作 **周期真变了才重置相位**。

**部署（双实例分叉）**：9000（editable 安装）`/restart` 即生效；20048（在线版 0.34.0）跑的是自己的 site-packages 实体，修复需补丁分发或 pip 升级后再 `/restart`——同款部署形态判别见 [运维排障](../guides/ops.md)。

**关联**：[同名覆盖摘旧](#同名覆盖摘旧重复投递根因修复2026-09-18commit-8ed09c6pre_post-实锤)（add 换 id vs reschedule 保 id 的对照语义不变）· [组合模式相位对齐](#组合模式every_seconds--at--at-相位起步之后每-n-秒循环2026-09-18commit-9a88107用户提案)（④ 保护的正是 at_origin 相位锚）· [Stop 恒报缺参后记](#后记stop-恒报缺少agentname--svcsched-六端点统一-or-agent-兜底2026-10-0820048-实锤commit-2ecc6f4)（sched_upd 同族端点的上一轮修复）。

### 后记二：500 真凶反转——端点第一行 NameError，0.34.2 的 deadline 修复从未被执行（2026-10-10 · 二，用户实锤，commit ad87fd3，v0.34.3）

**触发（用户实锤）**：新启动的 9013 实例仍报同款 500（`POST /api/sched_upd → 500 Internal Server Error` + 前端 `Unexpected token 'I', "Internal S"... is not valid JSON`）——上一节 a516ce7（v0.34.2）的修复**没有生效**。

**真凶（隔离新实例抓完整 traceback 才钉死）**：500 源头不在 deadline 解析（那是第二层），而在**端点函数第一行**就 NameError：

```python
ag = _state.get("agent") or agent   # ← NameError: name 'agent' is not defined
```

两个叠加错：

1. `_state` 是 chat 主循环的 `{"busy", "started", "desc", "kind"}`——**从来没有 `"agent"` 键**，`.get("agent")` 恒 None；
2. `or agent` 的裸名 `agent` **不是模块全局**（全局单例叫 `_agent`）——表达式求值到第二个操作数即炸 NameError → 裸 500。

即：这批端点**从出生就没跑通过第一行**，只要请求进来必 500。两段前史就此反转：

- 2ecc6f4（[Stop 恒报缺参后记](#后记stop-恒报缺少agentname--svcsched-六端点统一-or-agent-兜底2026-10-0820048-实锤commit-2ecc6f4)）加的 `or agent` fallback **本身就是 NameError 源头**——当时「对齐」的 plan 推送端点（d573e1e）同款写法是没跑通过的先例，同族复制把死代码复制成了 6+1 处；
- a516ce7 修的 deadline 解析排在第一行之后，**从未被执行到**——「修了 A，但执行流根本到不了 A」，v0.34.2 的包对这批端点等效于没修。

**修复（commit ad87fd3，src/server.py，随 v0.34.3 发布）**：

| # | 改动 | 覆盖 |
|---|---|---|
| ① | 7 处 `… = _state.get("agent") or agent` → **`ag = _agent`**（模块全局，start_server 注入的单例） | sched_upd / sched_add / sched_del ×3 + svc_log / svc_fav / svc_op ×3 + ws plan 推送 ×1 |
| ② | 3 处死赋值清理：svc_log / svc_fav / svc_op 函数体直接用 `_agent`，删冗余局部 `ag = _agent` | 同三 svc 端点 |

**验证（隔离新起实例全链实测，全 200 JSON 零 500）**：sched_add（ISO deadline）✓ / sched_upd（ISO）✓ / 垃圾 deadline → `[deadline 无法解析…]` 明确文案 ✓ / sched_upd 无此任务 → `[无此任务]` ✓ / sched_del ✓——a516ce7 的四件修复（`_parse_deadline` 容错 / try-except 兜底 / `fire_at_iso` 回填 / 相位保持）至此**真正生效**。

**部署（分叉口径不变、版本下限上调）**：9013 等 editable 实例 `/restart` 即生效；**20048 等在线版必须 `pip install -U agt-agent` ≥ 0.34.3**——0.34.2 包里 500 还在。发布记录见 [v0.34.3](../releases/v0.34.3.md)。

**教训**：① 排障先拿**完整 traceback** 再动手——「现象相同」≠「根因相同」，500 的第一嫌疑人是栈顶那一行，本轮前两轮都在修栈顶以下的层；② 端点第一行的取值模式是全部后续逻辑的**前置门**，门坏了后面修什么都白修；③ 「对齐既有写法」前先确认先例本身跑通过——同族复制会把死代码复制成 N 份。

**关联**：[Stop 恒报缺参后记](#后记stop-恒报缺少agentname--svcsched-六端点统一-or-agent-兜底2026-10-0820048-实锤commit-2ecc6f4)（本节勘误其 fallback 无效）· [编辑弹窗保存 500 后记](#后记编辑弹窗保存-500deadline-iso-字符串撞-float---at-回填展示格式2026-10-10用户实锤commit-a516ce7)（被挡住的 deadline 修复本体）· [ops · site-packages/src 遗留目录劫持](../guides/ops.md#pip-install--e--后-modulenotfounderror-config包内扁平导入的自愈2026-10-09)（同轮顺手隔离的 import src 劫持真凶）。

### 后记三：编辑弹窗不丢 tool/args 实证 + 带工具任务只读提示行（2026-10-10 · 三，用户问诊，commit e758270）

**触发（用户问诊）**：抽屉编辑弹窗表单只有六字段（名/间隔/at/deadline/循环/message）——带工具调用的任务（如 `action={"tool": "web_search", "args": {...}}`）在弹窗里完全看不见，用户问「保存后 tool 和 args 是不是就没了？」

**答案：没丢（实证）**。两层保证：

| 层 | 机制 |
|---|---|
| 更新侧 | `reschedule` 是**部分更新**——只碰表单提供的字段（every_seconds / at / deadline / repeat / message），`action`（含 tool+args）/ `code` / `mode` / `daily` 一概不动；端点入参 schema 也压根不含 tool/args，**没有任何路径能覆盖它们** |
| 持久化侧 | `export_state` 序列化**全字段**（action / at_origin / code / daily / deadline / kind / …），保存即随 `_persist()` 落 meta.json |

即「表单里看不到」只是**没显示**，不是丢了——与[后记一](#后记编辑弹窗保存-500deadline-iso-字符串撞-float---at-回填展示格式2026-10-10用户实锤commit-a516ce7)的 ④（周期未变不重置相位）同属「部分更新不动无名之域」的语义家族。

**消疑补丁（commit `e758270`，src/static/index.html）**：编辑弹窗对带工具调用的任务显示一行**只读提示**（不在表单里、不可编辑、不参与保存）：

> 🔧 该任务携带工具调用：**web_search**({"query": "…"})——编辑不会丢失，保存后保留

渲染条件 `s.tool` 非空（纯 message/code 型任务无此行）；tool_args `JSON.stringify` 原样回显。用户打开弹窗即见任务携带着什么，不再疑心丢字段。

**生效**：纯前端改动，刷新即见（后端零改动）。

### 后记四：手动弹窗退役——添加/编辑复用 add_schedule 工具表单 + 初始值回填（2026-10-23，用户提案）

**用户提案（2026-10-23）**：手动添加 scheduled task 的弹窗直接复用手动调用工具 add_schedule 的弹窗——「不用像现在这样渲染一份特殊的弹窗」。与同日「＋ 服务」按钮复用 start_service 工具表单同一套范式。

**对照**：

| 项 | 旧（schedModal 手写弹窗） | 新（复用工具表单） |
|---|---|---|
| ＋ 添加 | 7 个专用输入框 | 直开 **add_schedule 工具表单**（全参数控件 + enum 下拉 + 参数说明） |
| ✏ 编辑 | 六字段，**tool/code 任务只能「保留不动」**（只读提示行） | 工具表单 + **初始值回填**——name/every_seconds/at/repeat/mode/message/**tool/tool_args/code/deadline 全部可编辑** |
| 保存 | `/api/sched_add\|upd` 专用端点 → reschedule（**保 id** 部分更新） | **走 `/call` 通道调 add_schedule → 同名覆盖摘旧（换 id）**（name 本就是唯一键，见[同名覆盖摘旧](#同名覆盖摘旧重复投递根因修复2026-09-18commit-8ed09c6pre_post-实锤)） |

**实现四件**：

1. **`openToolCallForm(t, iv)` 新增初始值参数**——boolean 回填 checkbox、其余回填 value；编辑按钮从看板 snapshot 构造 `iv`（deadline unix 秒 → ISO、tool_args → JSON 文本）。
2. **`addSchedByForm()` / `editSchedByForm(name)` / `_schedToolForm(iv)`**：加载工具箱 → 找 `add_schedule` → `pickTool`；`editSchedByForm` 能力强于旧弹窗（tool/code 任务真正可编辑）。
3. **引擎侧顺带：`tool_args` 字符串宽容**（src/background_tools.py）——object 参数在工具表单里是 text 输入、提交的是 **JSON 文本**：`add_schedule` 自动 `json.loads`（坏 JSON 降级空 dict；LLM 偶发字符串形态同样受益）。
4. **退役清单**：`schedModal` / `schedSave` 与全部 onclick 引用移除；**🗑 删除按钮保留**（cancel_schedule 语义，单参数不值得开表单）；`/api/sched_add|upd` 后端端点**保留（API 兼容）**，reschedule 的保 id 部分更新语义仍在，只是前端不再消费。

**口径变更**：上一节[后记三](#后记三编辑弹窗不丢-toolargs-实证--带工具任务只读提示行2026-10-10--三用户问诊commit-e758270)的「🔧 该任务携带工具调用…编辑不会丢失」只读提示行——那是旧弹窗的消疑补丁，**随 schedModal 一并退役**（如今直接可编辑，无需提示）。

**验证**：JS 语法 ✓ + 9 项结构断言全过（特殊弹窗零残留、新函数就位、回填逻辑在位、onclick 全部切换）。

**生效**：弹窗部分纯前端 **Ctrl+F5 刷新即生效**；`tool_args` 宽容在 Python 侧，`/restart` 后生效。

## 后台进程一览与任务查询（list_services 合并视图 + check_bg_task 真工具，2026-09-06，commit e72c0e1）

**背景**：后台进程只有「服务」没有「任务」——run_python / run_shell 超时自动转后台的一次性任务（`_bg_tasks` 登记）此前只能靠返回文案里的 bg_id 单独查；且 **check_bg_task 自 v0.17.1 起只有提示文本承诺它、工具本体从未注册**（空头支票：模型按 docstring 调它 → 未知工具报错）。本次两件事一起补齐（src/background_tools.py，commit e72c0e1）。

## list_services 合并视图：后台服务 + 后台任务一处看全

输出分两段（`svc.list()` 服务段 + `real_tools._bg_tasks` 任务段拼接）：

```
后台服务:
  demo(运行中, pid=123, 已跑 60s)
后台任务 (run_python/run_shell 超时转后台, check_bg_task 查详情):
  bg_111 [run_python] 运行中, 已跑 45s
  bg_222 [run_shell] 已结束 rc=0, 已跑 300s
```

- 无任务时输出与原版完全一致（`(无后台服务)` 原样返回），**有任务才追加段落**——存量消费方零感知
- 任务段每行：bg_id / 工具名 / 状态（运行中 | 已结束 rc=N）/ 已跑时长
- 拼接换行修复：`head = "" if base.endswith("\n") else "\n"`（不再强制多补一个换行）

## check_bg_task 真工具落地（此前只有提示文本承诺）

| 用法 | 行为 |
|---|---|
| `check_bg_task()` 不传参 | 列出全部后台任务——**bg_id 枚举找回**（上下文折叠吃掉 bg_id 也能兜底） |
| `check_bg_task("bg_xxx")` | 状态 + 已跑时长 + 累计行数 + 尾部输出（≤2000 字） |

三块短板全补上：中途查进度 / 补看结果 / bg_id 丢失枚举。实现读 `real_tools._bg_tasks`（import 兜底空 dict）；注册列表补 `Tool(check_bg_task)`。

**它同时是 bg_task 完成通知的合成记录名**（2026-08-30 起）：任务跑完自动推一条 `check_bg_task` 合成工具记录唤醒（`{tool, args, result, reasoning}` 四键，键名契约见 [用户交互 · 键名漂移修复](user-interaction.md#键名漂移修复bg_task-合成记录-name--tool2026-09-11用户观察触发)）——**合成记录与真实查询共用同一心智模型**：模型看到通知后想深挖，直接真调 `check_bg_task(bg_id)` 拿全量输出。

**验证**：空任务 / 运行中+已结束混合 / 单任务详情 / 不存在的 id（报错并列出当前登记）/ 服务+任务拼接换行——五场景全过，py_compile ✅。**生效方式**：`/restart` 后新进程注册该工具；`real_tools.py` 的转后台提示文本无需改——它承诺的 check_bg_task 现在真的存在了（提示文本与工具本体终于对得上）。

## 后台任务完成回执按发起者路由：谁起的谁收（2026-10-15，用户裁定，commit 45369c8）

**用户裁定（2026-10-15，commit `45369c8`）**：超时转后台任务的完成回执按**发起者**路由——谁起的谁收。

**动机**：施工委托（[construction-delegation](construction-delegation.md)）落地后，worker 子 Agent 施工时会跑 `run_python`/`run_shell` 长任务（超时转后台）；而完成回执此前恒推主 Agent——子 Agent 永远等不到自己那笔任务的结果（决策链断在半空），主 Agent 却被不属于它的任务唤醒一轮（围观者被吵醒）。

**三层实现**（src/agent.py + real_tools.py + multiagent.py）：

| 触点 | 内容 |
|---|---|
| `real_tools` | 线程局部 owner 记进 `_bg_tasks`（`set_bg_owner`）——任务条目自带发起者 |
| `Agent._exec_tool` 统一入口 | 每次执行前 `set_bg_owner(self)` 设位。**设位放统一入口的原因**：并行工具走线程池（`_run_tools_parallel`），线程局部只在「真正执行工具的那个线程」里有效——统一入口逐个设位才能覆盖串行/并行/主/子 Agent 全路径 |
| `Agent._on_bg_task_done(owner=…)` | owner 非空且非 self → `multiagent.deliver_notice(owner, header, seed=rec)` 路由（2026-10-15 从 agent_notify 忙闲分流抽出的复用件：忙 → 有 seed 走 push_message 保合成记录，否则 queue_user_message；空闲 → 裸线程立即消费一轮）；owner 为 None / 不可用 / 已销毁 → **兜底回调持有者自收，不失联** |

回执内容不变：仍是 `[后台任务完成·自动通知]` 的 check_bg_task 合成工具记录（工具名/参数正确、尾部输出 4000 字），只换了投递对象。

## 后台任务 hover tooltip：bg_xxxx 行 hover 左侧弹原始 code/command（2026-11-12，用户提案，commit add67b0）

**动机（用户实锤 2026-11-12）**：超时转后台的任务在服务抽屉看板（后台任务区）里只有 `bg_17944xxxxxxxxx` 这种毫秒时间戳 ID——看不出它是什么任务。提案：hover 任务行时左侧弹一块 tooltip，展示该任务的原始代码。

**三层链路**（存档 → 透传 → 展示）：

| 层 | 文件 | 改动 |
|---|---|---|
| 存档 | `src/real_tools.py` | `_run_subprocess_streaming` 新增 `origin` 参数——超时转后台注册 `_bg_tasks[bg_id]` 时随行存**原始工具参数**（截断 4000 字符防膨胀）。取值：run_python 内联代码存 code 原文、file 形态存 `[file=路径]` 标记；run_shell 存 command 原文 |
| 透传 | `src/server.py` | `/api/dash` 的 `bg_tasks` 条目新增 `origin` 字段（同截 4000） |
| 展示 | `src/static/index.html` | 渲染时缓存 `_bgOrigin[bg_id] = {origin, tool}`；行 hover → `bgTipShow` 弹 tooltip，移开 `bgTipHide` |

**展示细节**（`bgTipShow` + `#bgTip`）：

- **body 级 fixed 单例**（懒创建 append 到 body）——不受抽屉容器 `overflow` 裁剪（同远程添加弹窗挂 body 的教训，见 [multi-instance · 团队看板手动管理远程实例](../architecture/multi-instance.md)）
- **默认弹在行左侧**（抽屉在右、左侧空间大），左缘不够 → 翻到右侧兜底；top 夹取屏内
- 深色代码底（`#0b1220` + 等宽字体 + pre-wrap），最多渲染前 800 字；头部标签 = 工具名 + 「原始参数/命令/代码」 + 任务 ID +（超长时「前 800 字（共 N 字）」）
- 内容经 `esc()` 转义——代码里塞 `<script>` 不执行（playwright 实测）

**退化行为**：无 origin 存档的任务（本次改动 `/restart` 前已在列表里的旧任务、其它来源）hover 显示「（无原始参数存档——旧任务/其它来源）」——如实退化，不瞎编。重启后**新转后台**的任务才带原始参数。

**生效**：引擎侧（origin 存档）需 `/restart`；前端 Ctrl+F5 即生效。

**验证**（两层全绿）：后端真链路——`set_tool_timeout(3)` + `run_python(sleep 30)` 真转后台，`_bg_tasks` 里 origin 实锤存到 code 原文；前端 playwright 七项（hover 显示 / 头部工具名 / 原始 code 可见 / XSS 转义 / 左侧定位 / 旧任务退化 / 移开隐藏）。

## 服务看板交互四件套：⭐收藏 / 📄 完整日志 / ⏹Stop / ▶Start（2026-10-06，用户提案，commits 9a039c5 + d22bd34）

服务卡片展开区（日志 pre 下方）按钮排（commit `9a039c5` 三件 + `d22bd34` 补 📄，src/static/index.html + src/server.py）：

| 按钮 | 条件 | 行为 |
|---|---|---|
| ☆ 收藏 / ★ 已收藏 | 恒显示（⭐态读 dashboard 快照 `fav_services` 名单） | `svcFav()` → POST `/api/svc_fav`：服务名 + 启动指令写**当前 repo 的 main.yml** services 段（无 main.yml 先从全局复制）；已收藏再点=取消（从声明移除） |
| 📄 完整日志 | 恒显示 | 新页签打开 `GET /api/svc_log?name=…` 全量日志页（见下方专节） |
| ⏹ Stop | 运行中 | `svcOp('stop')` → POST `/api/svc_op` |
| ▶ Start | 已退出 | `svcOp('start')`：用条目登记的 command+cwd 重启；进程重启过登记丢失 → 明确提示改走收藏路径（收藏后启动期自动拉起） |

- 工具侧（本页 list_services / start_service / stop_service）零改动——两轮均纯 WebUI 交互 + server.py 端点层
- 启动指令取法：优先进程内登记，DOM 兜底取卡片 `.cmd` span（带 title 悬浮全文）
- **收藏 = 开机自启闭环**（写 main.yml services → 主 Agent 启动期拉起）、后端端点职责表：见 [multi-agent · 看板收藏](../architecture/multi-agent.md)

### 📄 完整日志页：/api/svc_log 新页签全量日志（2026-10-06 · 二，commit d22bd34）

卡片内嵌日志 pre 只有尾部视图（环形缓冲已截断），想看全量得回终端翻文件——用户提案「点击时从浏览器打开一个新页签查看更完整的日志」。新端点 `GET /api/svc_log?name=…`（src/server.py）返回**独立 HTML 页**（非 JSON）：

| 项 | 语义 |
|---|---|
| 数据源 | `agent.services._services[name]` 进程内条目——**全量环形缓冲**（上限 3000 行防爆；卡片 pre 只是尾部视图） |
| 页面形态 | 暗色全屏 + sticky 头部（钉顶不随滚动）：运行态 / 行数 / 启动命令 |
| 自刷新 | `<meta http-equiv='refresh' content='5'>`——5s 自动重载，盯日志不用手动刷 |
| 安全 | title / header / 正文全部 HTML 转义（服务名与命令回显进 HTML 的注入面；服务名自取低危，同轮二补严谨化，commit `d22bd34`） |
| 容错 | 服务不在当前进程登记 → 读持久化日志尾部兜底（[后记 2026-10-08](#后记restart-后完整日志-404日志-tee-持久化到-agtservice_logs2026-10-0820048-实锤commit-b948a01)）；文件也没有才 404 提示页 |

与 `service_logs` 工具（LLM 侧，JSON 给模型消费）的分工：同源数据、两种消费端——本端点面向人眼（独立页签 + 自刷新），工具面向模型。

#### 后记：restart 后完整日志 404——日志 tee 持久化到 ~/.agt/service_logs/（2026-10-08，20048 实锤，commit b948a01）

用户实锤：20048 restart 后点 unity-repl 的完整日志，恒提示「服务不在当前进程登记」。根因：本端点读的是 `ServiceManager` **内存环形缓冲**（deque）——新进程的登记表是空的，旧服务的历史日志随旧进程蒸发。commit `b948a01`（src/background.py + src/server.py，site-packages 已同步）两层修复：

| 层 | 机制 |
|---|---|
| **tee 持久化**（src/background.py `start()`） | 每个服务启动即开 `~/.agt/service_logs/<name>.log` 挂进 entry（名字 sanitize `[^A-Za-z0-9_.-]→_`，`repl:` 的冒号同样归下划线）；reader 线程逐行 tee 落盘（行缓冲）；启动写分隔头 `===== start 时刻 · pid · 命令 =====`——多次重启的历史在一个文件里分段可辨；同名覆盖重建（[839f445 死服务重拉](../architecture/multi-agent.md) 路径）先关旧句柄再开新 |
| **读取兜底**（src/server.py `/api/svc_log`） | 进程未登记 → 读持久化文件尾部 3000 行渲染，头部标注「○ 进程未登记（实例重启过）· 显示持久化日志尾部 N 行」；文件也没有才 404 提示页 |

**边界**：投影侧 [watch_tail](#watch_tailbg_services-投影段附服务日志尾部-n-行2026-10-07用户提案commit-9e1d523) 仍读**内存** deque——重启后旧日志磁盘有但不投影（watch_tail 只看本进程运行期的实况）；持久化兜底只接在人眼端点 `/api/svc_log`。

**冒烟**：persist-demo 服务跑 5 行输出 → stop 后日志文件在、`line-4` 已落盘 ✓。

**插曲（except 静默降级教训）**：首版冒烟失败——try 块里笔误 `_re.sub`（import 的是 `re`），NameError 被 except 兜底吞掉、静默降级 `_lf=None`，读取侧永远走不到兜底。修为 `re.sub` 后全绿。教训：**兜底 except 块里的名字错误会无声降级，冒烟必须盯结果，不能只看「没报错」**。

### 后记：Stop 恒报「缺少agent/name」——svc/sched 六端点统一 or agent 兜底（2026-10-08，20048 实锤，commit 2ecc6f4；⚠️ 后记二已反转：fallback 本身是 NameError）

> ⚠️ **勘误（2026-10-10 · 二，commit ad87fd3，v0.34.3）**：本节补的 `or agent` fallback 本身就是 NameError 源头——裸名 `agent` 不是模块全局（真全局是 `_agent`），全部 7 处该写法**从未跑通过第一行**（请求进来必 500，「生效」记载不成立）；同日 a516ce7 修的 deadline 解析排在其后、从未被执行到。真修复与反转全过程见[后记二](#后记二500-真凶反转端点第一行-nameerror0342-的-deadline-修复从未被执行2026-10-10--二用户实锤commit-ad87fd3v0343)。

**现象（用户实锤）**：服务看板点 ⏹Stop 恒报 `缺少agent/name`——name 明明传了。直测复现定责：POST `{"name":"unity-repl","op":"stop"}` 直打 `/api/svc_op` 仍报同款 → **排除前端丢参，是端点自身的取值判定挂了**。

**根因——agent 的两条注入路径**：部分启动形态（20048）下，`agent` 经**模块级全局变量**注入，`_state` dict 里根本没有 `"agent"` 键；而 svc/sched 系端点只查 `_state`：

```python
_agent = _state.get("agent")            # 旧：None
if not _agent or not name: ...          # 「缺少 agent/name」判定必炸
```

报错文案把 agent / name 两个判定**合并成一句** → 强误导性（缺的其实是 agent，不是 name）。

**为什么 📄 完整日志此前一直正常**：`/api/svc_log` 先查服务登记、未登记才 404——**不走 agent 判定路径**。同一家族端点里症状分叉（Stop/Start 恒撞缺参 vs 日志页恒能弹）正是这个差别。

**修复（commit 2ecc6f4，src/server.py，6 处）**：统一补 `or agent` fallback（对齐 plan 推送端点 L2524 的既有写法）：

```python
_agent = _state.get("agent") or agent   # 部分端点用短名 ag = ...，同理
```

| 覆盖端点 | 家族 |
|---|---|
| `svc_op` / `svc_log` / `svc_fav` | 服务看板三件（Stop/Start · 完整日志 · ⭐收藏） |
| `sched_upd` / `sched_add` / `sched_del` | [抽屉定时任务 CRUD](#抽屉定时任务-crudreschedule-部分更新--手动添加编辑删除弹窗2026-10-07用户提案commits-5118753--25c23e3) 三端点 |

**顺带辨析（restart 遗留孤儿服务）**：对 restart 前启动的服务点 Stop 会报「无此服务」——**登记在 ServiceManager 内存里，新进程是空的**（这不是缺参 bug，是登记生命周期）。正解已备：▶ Start 走[死服务覆盖重建](#start_service-撞死服务被拒stop-保留-entry--start-只查登记stopstart-重启路径断裂2026-10-0820048-实锤commit-839f445)；历史日志看 [tee 持久化兜底](#后记restart-后完整日志-404日志-tee-持久化到-agtservice_logs2026-10-0820048-实锤commit-b948a01)；常要跨重启可用的服务走 ⭐ 收藏（main.yml services 启动期拉起）。

**关联**：[user-interaction · plan 面板连接即推](user-interaction.md)——`_state.get("agent") or agent` 模式的**首例**（d573e1e，注释即「兼容两条取 agent 的路径」——该先例本身即死代码）；本节曾将该模式推广到 svc/sched 家族（已被后记二反转收编）。

### 后记：收藏整体迁出 main.yml——session 存档 services.json 保全全参 + 「＋ 服务」按钮（2026-10-23，用户裁定）

**20048 实锤**：`start_service({"command":"npm run dev","cwd":"E:\\Project\\GameFramework\\Project\\web","name":"web-dev"})` 拉起的服务，收藏后 main.yml 里只有 `web-dev: npm run dev`——**cwd 丢了**，重启 agent 后启动期拉起时 `npm run dev` 跑在 workspace 根，服务起不来。根因：旧收藏写 main.yml 时只落 `name: command` 两字段，cwd / on_exit_wake / watch_tail 全弃。

**用户三连裁定（2026-10-23）**：

1. **收藏不进 main.yml**——那是 agent 定义/装配文件，不该被运行时服务条目污染；收藏跟 session 走
2. **完整启动参数保全**——重启拉起必须能在原 cwd 复现
3. main.yml `services:` 段回归**纯声明依赖**单一职责

**新存储**：`<session_dir>/services.json`——JSON 数组，每项 `{name, command, cwd, on_exit_wake, on_exit_style, watch_tail}`；换 session 换服务集。

**拉起挂标准恢复点**（src/multiagent.py `_ensure_session_services` + src/agent.py `restore_runtime_state`）：与 scheduler 恢复、remote 连接表恢复同位——**启动恢复 / /resume / 切 session 三条路都过**；幂等（ServiceManager 同名在跑温和拒绝）；新 session 无文件空跑；返回本次真拉起的服务名列表（诊断/测试用）。

**写/读侧三件改动**：

| 处 | 改动 |
|---|---|
| `POST /api/svc_fav`（src/server.py） | 写/删 `<session_dir>/services.json`（不再碰 main.yml）；完整参数优先进程内登记保全，进程重启过登记丢失 → 兜底用前端传值（cwd 缺失即退化无 cwd 形态） |
| dashboard 快照 `fav_services`（`/api/dashboard`） | 改读 services.json 的 name 名单 |
| 服务组头「＋ 服务」按钮 | 恒渲染（空态也有）——`addSvcByForm()` 直开**手动工具调用同款弹窗**（预选 `start_service`：填 name/command/cwd… 执行即入板），跑起来再点 ⭐ 收藏 |

收藏按钮 tooltip 同步改「☆ 收藏（跟 session 走）」。

**20048 存量迁移（就地完成）**：main.yml 移除坏条目 `web-dev`（`web-backend` / `review-dub` 两条声明依赖保留不动）；活跃 session services.json 写入（**cwd 已补上**——重启后 web-dev 会在正确目录自动拉起）。

**验证**：后端单测 13 项全绿（cwd/on_exit_wake/watch_tail 保全传递、坏条目跳过、无文件空跑、同名不重复、收藏写/删往返 TestClient 实测 `/api/svc_fav`）+ 前端 JS 语法与 5 项结构断言。commit 本地待推（GitHub 断网，push-retry-steps 在岗恢复即自动上岸）。

### ⭐ 已收藏服务管理区：fav_entries 完整条目 + ▶/✏/🗑 三按钮（2026-11-06，重启生效验证；顺带 api_dash 默认键修复 commit 6ba19c5）

**动机（收藏叙事的第三段）**：收藏迁 session `services.json` 后（见[上一后记](#后记收藏整体迁出-mainymlsession-存档-servicesjson-保全全参---服务-按钮2026-10-23用户裁定)），已收藏但**不在跑**的服务（手动停了 / 进程重启过登记丢失）在看板上没有落点——服务卡片随进程快照走，停了就消失，「＋ 服务」只能新建，收藏条目无处查看与管理。本功能补上这块：svcPanel 新增「⭐ 已收藏」管理区。

**数据源（src/server.py `api_dash`）**：`/api/dash` 的 `out` 新增 **`fav_entries`** 字段——session 存档 services.json 的**完整条目**（name/command/cwd），服务不在跑时的管理区数据源；既有 `fav_services`（⭐态 name 名单）保留不变。

**前端（src/static/index.html svcPanel）**：

| 件 | 语义 |
|---|---|
| 「⭐ 已收藏」区头 | 有条目才渲染；无条目**不显示空区** |
| 条目行 | name + 命令 / cwd 展示 |
| ▶ 启动 | `start_service` 同源拉起（条目里保全的 command+cwd） |
| ✏ 编辑 | 改收藏条目的启动参数 |
| 🗑 取消收藏 | **纯删 services.json 条目，不碰进程**——零退出通知（见验证） |

**过滤语义（与快照卡的分工）**：收藏区只放「快照里没有的收藏条目」——重启后进程登记丢失的那类；快照内仍存在的服务（含 exited 卡）不重复出现，走卡片上的 ⭐ 收藏/Start 按钮管理。

**顺带一行修复（commit `6ba19c5`，已推送）**：`api_dash` 的 `out` 初始化 dict 原本没有 `fav_entries` 键——无收藏时响应**缺字段**；初始化补默认键 `[]`，字段恒存在（无收藏时空数组）。

**验证闭环（2026-11-06 重启后实测，全绿）**：

1. `GET /api/dash` 返回 `fav_entries` 完整条目（name/command/cwd）✓
2. playwright 看板 svcPanel：「⭐ 已收藏」区渲染区头 + 条目 + 三按钮 ✓；删光后区隐藏（空态正确）✓
3. echo 全流程：`start_service` 起 echo → ⭐ 收藏 → ⏹ Stop → 造一条「重启后不在快照」的 fake 条目 → **fake 出现在收藏区**（快照 exited 卡不重复，过滤语义正确）→ 点 🗑 → 条目消失 ✓
4. **零退出通知**：echo 手动 stop 走 `manual_stop` 静默标记；🗑 取消收藏不碰进程——实测 **inbox_size = 0**，无新 inbox 轮 ✓（用户此前担心的「取消收藏触发退出通知唤醒」证伪）

**生效**：前端 Ctrl+F5 即见；`fav_entries` 初始化行随 `/restart` 自然补全（有收藏时当前进程已返回该字段）。

**排障备注（环境怪象，未定性）**：run_python 子进程的 python 读不到 `E:\.agt\repos\…` 生产存档（powershell 与生产进程均可读，嫌疑沙箱 IO 层）——本轮验证全程走生产进程通道（/api/tool/exec）绕开；已记长期记忆备查，下次遇到优先绕道不纠缠。

**关联**：[收藏迁 session 后记](#后记收藏整体迁出-mainymlsession-存档-servicesjson-保全全参---服务-按钮2026-10-23用户裁定)（services.json 存储与拉起链）· [服务看板四件套](#服务看板交互四件套-收藏--完整日志--stop--start2026-10-06用户提案commits-9a039c5--d22bd34)（快照卡上的 ⭐/📄/⏹/▶ 按钮——收藏区是「快照外」的那一半）· [multi-agent · 收藏迁出 main.yml](../architecture/multi-agent.md)（main.yml 纯声明回归）。

## watch_tail：bg_services 投影段附服务日志尾部 N 行（2026-10-07，用户提案，commit 9e1d523）

**动机**：image_feed 段已让 Agent 每步看到实时画面（[姊妹特性](image-feed.md)），而后台服务的实况还停在「按需查」——状态行只有 pid + 已跑时长，stdout 里的运行实况每步投影不可见，想知道就得多调一次 `list_services`/`service_logs`。用户提案：仿 image_feed 的每步注入思路，让 bg_services 装配段也带上服务状态信息。

**设计取舍：零协议，放弃 stdin `/status`**：初版设想「`start_service` 带行数参数，投影前向服务 stdin 传 `/status`、取返回前 N 行」——要求每个服务配合实现协议、且必须是 REPL 型常驻 stdin，负担大不通用。最终按用户中途补充方向裁定：**stdout 日志 deque 天然即状态**——服务只要正常打日志（谁不打呢），`watch_tail` 一参数即达；零协议、零改造，存量服务无需任何配合。

**机制**（src/background.py + src/background_tools.py，commit `9e1d523`，site-packages 已同步）：

| 触点 | 改动 |
|---|---|
| `ServiceManager.start()` | 新参 `watch_tail: int = 0`；服务条目登记该值（`max(0, int(...))` 负数防御） |
| 装配段 `func:bg_services()` | 每服务状态行下：`watch_tail>0` 时附 `list(logs)[-N:]` 日志尾部（`│` 前缀缩进行）；=0 只状态行——**存量消费方零感知** |
| `start_service` 工具 | schema 新参 `watch_tail`（int），docstring 即提示词：关键服务（帧服务/监控器）设 3~5，每步投影可见实况；透传 `svc.start()` |

投影形态示例：

```
【后台服务状态】当前服务：
  watch-demo(运行中, pid=xxx, 已跑 Ns)
    │ log line 4
    │ log line 5
    │ log line 6          ← watch_tail=3 的服务附日志尾部三行
  quiet-demo(运行中, pid=yyy, 已跑 1s)   ← 未 watch 的服务只状态行
```

**冒烟验证**：watch-demo（watch_tail=3）正确渲染日志尾部三行；quiet-demo（未 watch）无尾部——**按服务粒度 opt-in** ✓。

**生效方式**：引擎层改动，`/restart` 后生效；`watch_tail` 是启动期参数（`start_service` 时按服务声明），需要看实况的关键服务在启动时带上即可。

**补记（2026-10-08，commit 174131f）**：`repl:` 前缀服务**不适用本模式**——stdout 只归协议响应（`/status` 一行摘要），`status_lines` 改走每步自动协议轮询（`wt > 0 and not name.startswith("repl:")` 显式豁免尾部模式），见 [repl: 协议服务](#repl-协议服务命名潜规则--每步投影自动-status2026-10-08用户提案commit-174131f)。初版「放弃 stdin /status」的裁定由此部分回摆：**不强迫、但也不禁止**——普通服务继续零协议走日志尾部，愿意实现 `/status` 的 repl: 服务升级为协议摘要。

**豁免条件随判定扩展升级（2026-10-08 同日续 `c0e9768`）**：repl 判定已从「命名前缀」扩为 **`repl:` 前缀 或 交互自动 `repl_seen`**（任何服务被 `service_stdin` 发过一次参数即打标）——上文 `wt > 0 and not name.startswith("repl:")` 应读作「解析后的 repl 判定」：被 stdin 交互过的服务同样自动让位日志尾部模式，改投影 `/status` **前 N 行（≤5）**。详见 [repl: 协议服务](#repl-协议服务命名潜规则--每步投影自动-status2026-10-08用户提案commit-174131f) 章节后记。

**关联**：[image-feed](image-feed.md)（姊妹特性：每步实时画面——image_feed 走 tail_images 画面通道、watch_tail 走文本通道，帧服务可同用）· [agents-admin · FUNC_REGISTRY](agents-admin.md)（bg_services() 装配函数）· [本页 on_exit_wake](#start_service-的-on_exit_wake退出唤醒策略2026-08-30-策略化--2026-09-14-自定义指令--2026-09-23-默认翻转-notify)（start_service 的另一族逐服务参数）。

## service_stdin 往返语义：expect 正则 + timeout——写入后等 stdout 响应才返回（2026-10-07，用户提案，commit b1fbfe6）

**动机（用户提案）**：`service_stdin` 旧行为是「写入即返回」——发一行指令立刻拿到 📤 回执，服务的响应得再调一次 `service_logs` 才能看见。用户指出：一般用 stdin 驱动服务时，预期就是能拿到 stdout 的结果，应该有个参数声明「**stdout 出现怎样的输出后，这次工具调用才算完成**」。

**签名与语义**（src/background.py `ServiceManager.send` + src/background_tools.py `service_stdin`，commit `b1fbfe6`）：

```python
service_stdin(name, message, expect="", timeout=10.0)
```

| 参数 | 语义 |
|---|---|
| `expect` | 非空 = 【正则】：写入后**轮询 stdout 新增输出**（0.15s 间隔），命中才返回——**工具结果 = 写入后的新增输出**（尾部 ≤4000 字，REPL 往返语义：发代码等 `>>>` 或结果回显）；空 = 旧行为（立即返回 📤 回执） |
| `timeout` | 等待上限秒（默认 10，下限 0.5）；**超时不空手**：返回已收到的新增输出 + 「未匹配 /expect/（可加大 timeout 或确认服务真的回显）」标注——agent 可自行加大重试 |

**三个实现要点**（src/background.py `send`）：

- **增量基准**：`before = len(logs)`（写入前的 deque 行数）——正则只对**本次交互产生的新行**匹配，返回也只含新增行，不混旧日志
- **断管防御**：stdin 已关（BrokenPipeError/OSError）→ `[发送失败] name: BrokenPipeError（进程可能已关闭 stdin）`
- **兼容**：`expect` 空 = 完全旧行为，存量调用零感知；旧名 `send_to_service` 别名只透传 name+message（不带新参）

**REPL 往返语义的价值**：驱动另一个 agt 实例（发任务 prompt 等回答）、python REPL、交互式 CLI 时，一次调用直接拿到响应——省掉「send → 猜时长 → service_logs 二次查询」的两步往返。被驱动侧配套：src/chat.py `_stdin_thread`——stdin 非 tty（被 start_service 以管道启动）时逐行消费进 work_q，外部 Agent 才能用 service_stdin 驱动本实例。

**冒烟验证**（python -i REPL 真跑，两路径全过）：① 发 `print('pong-12345')` + `expect=r"pong"` → ✅ 匹配返回响应行；② 发无回显赋值语句 + 永不匹配的 expect → ⏱ 超时如实返回「期间新增 0 行」。

**生效**：commit `b1fbfe6` 已推送；**site-packages 待同步**（pip 实例跑 site-packages 实体，见 [运维排障](../guides/ops.md)），同步后 `/restart` 生效。

**关联**：[watch_tail](#watch_tailbg_services-投影段附服务日志尾部-n-行2026-10-07用户提案commit-9e1d523)（同日姊妹——watch_tail 管 stdout「看得见」（每步投影）、expect 管「等得到」（调用内往返），一个读通道一个写通道）· [user-interaction · 后台通知 wake 语义](user-interaction.md)（服务退出通知链）。

### 后记：expect='done' 惯性假阳性——done 尾标只代表受理，长任务完成标记是命令专属（2026-10-08，框架 commit 4a47dbc + backend 92878a7）

**触发（用户实锤）**：消费端 agent（20048 驱动 unity-repl 场景）对 `/launch` 惯性传 `expect="done"`——unity-repl 每条命令响应都以 `[repl] done /launch` 尾标收尾，agent 记住了尾标。但该尾标只代表**命令受理/返回**：`/launch`（启动 Unity 引擎）秒回 done 之后引擎还在导入/编译（分钟级）——expect="done" 会在受理瞬间就匹配返回，agent 误以为 Unity 已就绪。**假阳性比超时更隐蔽**：agent 拿着「成功」结果继续往下走。

**处置：不迁就、三层引导**。设计上不给 done 做特判兼容（expect 正则语义本身没错，错的是标记选错），而是让 agent 读到响应后下一轮自己换正确标记：

| 层 | 位置 | 内容 |
|---|---|---|
| ① 响应正文 | unity_repl `/launch` 输出 | 「⏳ 本命令已受理即返回（上面这行 done 只代表受理）。真正 ready 的完成标记是 **LAUNCH-READY**——expect 请用它」 |
| ② /help | 命令清单 | `/launch …（真正 ready 的完成标记=LAUNCH-READY，expect 用它而非 done）` |
| ③ 工具 docstring | `service_stdin`（src/background_tools.py） | 通用警告：REPL 服务的 done 尾标只代表命令受理/返回——长任务真正的完成标记是命令专属的，读命令响应正文找专属标记，别惯性 expect='done' |

**为什么引导有效**：agent 行为模式是「读响应再行动」——命中 done 后必然读到响应里的引导文案，下次调用自然换成 `expect="LAUNCH-READY", timeout=960` 一等到底；docstring 层的通用警告则覆盖**所有未来 REPL 服务**（不只 unity_repl）。

**生效**：框架层 docstring（commit `4a47dbc`，/restart 后进投影）；服务层响应文案 + /help（backend commit `92878a7`，unity-repl 服务重启后生效）。

### 后记：REPL 服务默认往返——未传 expect 固定 5s 收集窗口 + 静默提前返回（2026-10-09，20048 实锤，commits c5a7f33 + 739305e）

**触发（20048 实锤，用户委托诊断）**：20048 通过 stdin 向 unity-repl 发指令时**没传 expect** → 走旧行为「写入即返回」，工具结果只有一行 `📤 已发送到「unity-repl」stdin：/click...`。而 unity-repl 的协议是**命令处理完才打印响应**（`/click -wait 6` 要等 6s+）——agent 立即拿到的回执里**零响应内容**，看不到命令的实际结果一脸懵逼，只能再调 /status 或翻日志找结果，白费轮次。

**根因**：expect 的「空 = 立即返回」默认对 REPL 型服务是**语义缺口**——REPL 的协议本义就是**一次 stdin 对应一次 stdout**（与 [repl: 协议服务](#repl-协议服务命名潜规则--每步投影自动-status2026-10-08用户提案commit-174131f) 的约定同源），发指令必然期待响应；「立即返回」只该适用于 fire-and-forget 型服务（往 daemon 喂命令）。

**两步演进（同日 2026-10-09）**：

| 版本 | commit | 口径 | 为什么改 |
|---|---|---|---|
| 初版 | `c5a7f33` | 自动 expect=`\S` + timeout 抬到 **≥30s**（REPL 命令常带 -wait，怕默认 10s 不够） | 用户裁定：30s 对秒回命令是傻等，要「一个小的时间窗口」 |
| **终版（现行）** | `739305e` | **固定 5s 收集窗口**：窗口内 stdout 全量带回 + 静默提前返回 | 秒回不傻等、慢命令能收全、超慢有指引 |

**终版语义**（src/background.py `ServiceManager.send`，commit `739305e`，site-packages 已同步，`/restart` 后生效）：

| 项 | 行为 |
|---|---|
| 判定 | `repl_seen`（**含本次调用刚置的**——发一次就算交互过，首次发送也自动往返）且未传 expect → 默认往返 |
| 窗口 | **固定 5s**：窗口内 stdout 新增输出**全量带回**（unity-repl 的响应 + done 尾标几秒内打出，5s 足够） |
| 提前返回 | 窗口内**已出过输出且 0.6s 无新行** = 响应收完，立即返回——秒回命令不傻等（0.6s 静默判据与 [交互即判定 · /status 多行收集](#后记交互即判定repl_seen--多行-status静默窗口前-5-行封顶2026-10-08--二用户提案commit-c0e9768) 同源） |
| 窗口耗尽 | 到点返回已收输出；窗口内**零输出** → 提示「窗口内无输出——命令可能耗时较长，请传 expect=完成标记 + 更长 timeout」（超时文案自带下一步指引） |
| 更长等待 | 显式传 `expect` + `timeout`（如 /launch → expect=LAUNCH-READY，见 [done 尾标后记](#后记expectdone-惯性假阳性done-尾标只代表受理长任务完成标记是命令专属2026-10-08框架-commit-4a47dbc--backend-92878a7)） |
| 非 REPL 服务 | 从未被交互过且不传 expect → 仍旧行为立即返回（fire-and-forget 场景零感知） |

**冒烟实证（三场景全绿，模拟 20048 场景）**：

| 场景 | 耗时 | 结果 |
|---|---|---|
| 快命令（秒回 + done 尾标） | **0.7s** | 静默提前返回，响应 2 行全带 ✓ |
| 慢命令（2s 后响应） | 2.6s | 0.6s 静默窗口收尾，窗口内收全 ✓ |
| 超慢命令（8s 才响应） | 5.1s | 窗口截断 + 指引文案（教 agent 显式传 expect 重试）✓ |

**docstring 同步**（src/background_tools.py）：expect 参数描述改为「空=立即返回——**但 REPL 服务（曾被交互过的）自动走默认往返**：固定 5s 收集窗口，窗口内 stdout 全量带回（已出过输出且 0.6s 静默=响应收完则提前返回，秒回命令不傻等）；要更长等待请显式传 expect+timeout」；[done 尾标警告](#后记expectdone-惯性假阳性done-尾标只代表受理长任务完成标记是命令专属2026-10-08框架-commit-4a47dbc--backend-92878a7) 并入其中——模型从工具描述即知此行为。

**与上文口径的关系**：expect 参数表中「空 = 旧行为（立即返回）」自本改起应读作「空**且非 repl_seen 服务** = 立即返回」。

**关联**：[后记 · 交互即判定（repl_seen）](#后记交互即判定repl_seen--多行-status静默窗口前-5-行封顶2026-10-08--二用户提案commit-c0e9768)——`repl_seen` 的**第二个消费端**（① 投影自动 /status，② 本节 stdin 默认往返）· [expect 往返语义](#service_stdin-往返语义expect-正则--timeout写入后等-stdout-响应才返回2026-10-07用户提案commit-b1fbfe6)（本节默认化的基础）。

## repl: 协议服务：命名潜规则 + 每步投影自动 /status（2026-10-08，用户提案，commit 174131f）

**动机（用户提案）**：watch_tail 是「零协议」方案（stdout 日志即状态），但常驻业务服务的实况日志是过程性的——真正有状态价值的是**协议级摘要**（任务数 / fps / 队列深度）。提案：要一个 repl 类的服务通道，像 MCP 那样**一次 stdin 对应一次 stdout**；每轮 bg_services 投影时自动发 `/status` 拿输出、截取前 L 行投影；日志写文件不污染 stdout；服务是否支持 repl 用**命名潜规则**判定（名称匹配某格式），规则写进 `start_service` 提示词。

**命名潜规则**：服务名带 **`repl:` 前缀** = REPL 协议服务。约定（已写进 `start_service` docstring 即提示词）：

> ⚠️ 本节两条口径（判定=**仅** `repl:` 前缀；摘要=**首行**）已在同日被本章末的[后记](#repl-协议服务命名潜规则--每步投影自动-status2026-10-08用户提案commit-174131f)扩展为「**前缀 或 交互自动 `repl_seen`**」+「**前 N 行（≤5）**」——以该后记为准。

- stdout **仅用于协议响应**——`/status` 返回**一行摘要**（多行信息压成一行）；
- 过程日志写文件（`--log xxx` 或服务内自行落盘），**不污染 stdout**；
- 配 `watch_tail>0`：每步投影的 bg_services 段自动发 `/status` 并投影摘要（5s 节流）——首版取**首行**，后记扩为**前 N 行（≤5）**。

**机制**（src/background.py + src/background_tools.py，commit `174131f`，site-packages 已同步）：

| 触点 | 改动 |
|---|---|
| `ServiceManager._repl_status()`（新） | 协议轮询：复用 [service_stdin](#service_stdin-往返语义expect-正则--timeout写入后等-stdout-响应才返回2026-10-07用户提案commit-b1fbfe6) 的 expect 往返——`send(name, "/status", expect=r"\S", timeout=2.0)`；从返回中剥出新增输出、挑**首个非空且非 `>` 开头**的行（回显过滤）作摘要；超时/异常返回空串（不投影摘要行，不炸投影） |
| `status_lines()` | 判定 `repl:` 前缀 + 运行中 + `watch_tail>0` → 摘要行 `│ ` 前缀缀在状态行下。**repl: 服务不再走 watch_tail 日志尾部**（stdout 只归协议，尾部模式只会看到「暂无输出」假象） |
| 节流缓存 | `_repl_cache[name] = (时刻, 响应行)`——投影每步求值，5s 内连续步进不重复打 stdin 往返 |
| `start_service` 提示词 | docstring 增潜规则约定段 + yml 冒号键写法警示（见下） |

投影形态示例：

```
【后台服务状态】当前服务：
  repl:unity-frame(运行中, pid=12052, 已跑 3600s)
    │ STATUS ok uptime=99 tasks=3 fps=24    ← 框架自动发 /status 收的首行摘要
```

**锁外轮询（自查抓到的雷）**：协议轮询内部要调 `send()`——它自己要拿 `_lock`（写 stdin + 读 logs），而 `status_lines` 本身持锁遍历服务表；`threading.Lock` **不可重入**，锁内直接调 = 必死锁。修法：锁内只记占位符（`lines.append(None)` + `repl_marks` 位置清单），**锁外**逐服务轮询回填，空摘要占位行最后过滤掉。

**yml services 段写法警示**（落盘 main.yml 时适用；2026-10-09 起 docstring 不再携带此细节、以本页为准——[docstring 通用化原则](#后记交互即判定repl_seen--多行-status静默窗口前-5-行封顶2026-10-08--二用户提案commit-c0e9768)，commit `38b2ab7`）：`repl:` 名字含冒号，建议引号包裹（`- "repl:名字": 命令`）——不加引号 YAML 也能解析（键值分隔判定是「冒号+空格」），但编辑器高亮易歧义；⚠️ **禁止写成 `repl: 名字`**（冒号后带空格会把键截断成 `repl`，直接 ScannerError）。

**冒烟验证**：真 REPL 服务（stdin 收 `/status` 回一行摘要、其它输入写日志文件）→ `status_lines` 正确渲染出摘要行 ✓；非 repl 服务行为不变（watch_tail 日志尾部模式）✓。

**生效**：commit `174131f` 已推送 + site-packages 已同步，`/restart` 后生效。`repl:` 是启动期命名约定——常驻业务服务（如 unity-frame）起名加前缀 + 实现 `/status`，每步投影即得协议级实时状态。

**关联**：[watch_tail](#watch_tailbg_services-投影段附服务日志尾部-n-行2026-10-07用户提案commit-9e1d523)（同段两种状态投影：watch_tail=stdout 日志尾部零协议 / repl:=协议摘要，repl: 服务自动豁免尾部模式）· [service_stdin](#service_stdin-往返语义expect-正则--timeout写入后等-stdout-响应才返回2026-10-07用户提案commit-b1fbfe6)（复用其 expect 往返机制）· [multi-agent · services 依赖声明](../architecture/multi-agent.md)（yml services 段落盘处）· [image-feed](image-feed.md)（每步实况注入家族）。

### 后记：交互即判定（repl_seen）+ 多行 /status 静默窗口——前 5 行封顶（2026-10-08 · 二，用户提案，commit c0e9768）

**动机（用户提案）**：「调用了 `service_stdin` 向服务发送参数之后，也可以判定这个服务是 repl 的，所以下一轮投影时的 bg_services 里该服务可以拿一下 `/status`，比如前 5 行输出」。两点升级：① 判定不再只靠起名，**交互即判定**；② 输出不只是首行，**要前 N 行**。

**改动一：判定双路（或关系）**

```python
# src/background.py status_lines()
if (name.startswith("repl:") or e.get("repl_seen")) and rc is None:
    repl_marks.append((len(lines), name))   # 占位，锁外轮询填充
```

`ServiceManager.send()` **成功写入 stdin**（`stdin.write/flush` 未抛 BrokenPipeError/OSError）即给条目打 `repl_seen = True`——**能接 stdin 的即 REPL 语义**。任何普通服务只要被 `service_stdin` 发过一次参数，下轮投影自动升级为协议服务，**不用起名、不用改 yml**。

**改动二：多行 /status（静默窗口收集）**

`_repl_status` 从「expect 往返挑首个非空行」改为**多行收集**：

| 项 | 语义 |
|---|---|
| 发送 | **直操 stdin/logs，不经 `send`**——规避 `_lock` 不可重入（原章节锁外轮询）+ 嵌套等待 |
| 收集 | 发 `/status` 后等**静默窗口**：0.4s 无新行 = 响应收完；**2s 封顶** |
| 行数 | 取前 **N 行**（N = 该服务 `watch_tail`，**上限 5 行**） |
| 渲染 | 每行 `│ ` 缩进缀在状态行下；`> ` 回显行过滤（含首行摘要判定） |
| 失败 | 超时/异常 → 空摘要（不投影、不炸投影） |

**形态对照**：

```
  auto-repl(运行中, pid=20792, 已跑 1s)          ← 交互前：只有状态行
  auto-repl(运行中, pid=20792, 已跑 1s)          ← service_stdin 交互一次后（自动判定生效）：
    │ STATUS ok uptime=120
    │ tasks=3 running=1
    │ fps=24 queue=0
```

**配套两处**：

- `status_lines()` 的 `watch_tail` **日志尾部模式排除 repl 服务**（防同份输出渲染两遍）——判定扩展后该豁免条件随之升级为「解析后的 repl 判定」（`repl:` 前缀 **或** `repl_seen`）；原章节 watch_tail 正文补记里写的 `name.startswith("repl:")` 按此理解；
- `start_service` docstring（提示词）同步改写：两种判定并列为或关系 + `/status` 口径（**前 5 行封顶、多行请压紧**）+ REPL 约定（一次 stdin 对一次 stdout、过程日志写文件不污染 stdout）+ yml 冒号键写法警示（原样保留）。

> **docstring 通用化原则（2026-10-09 用户裁定，commit `38b2ab7`）**：工具 schema 的 description 是**每次投影、每个用户、每个模型**都要背的上下文——必须只写通用用法；本地工程专有细节（具体服务名/命令标记如 unity_repl 的 LAUNCH-READY、yml 冒号键写法警示、/status 行数口径）只进 wiki 不进 docstring。本轮两处精简明细：
>
> | 工具 | 删（工程专有） | 留（通用） |
> |---|---|---|
> | `start_service` | yml 冒号键写法警示整段（「禁止 `repl: 名字`…ScannerError」）、/status「前 5 行封顶 / 多行压紧 / 5s 节流缓存」实现口径 | repl 两种判定（`repl:` 前缀 或 交互自动 `repl_seen`，或关系）+ 协议本义（一次 stdin 对一次 stdout、stdout 仅协议响应且保持简短、过程日志写文件）+ on_exit_wake 四值语义 |
> | `service_stdin` | unity_repl `/launch → LAUNCH-READY` 具体命令示例 | 「⚠️ 通用提醒：REPL 命令的受理回执 ≠ 任务完成——长耗时命令真正的完成标记是命令专属的（读命令响应正文可找到），等长任务显式传 expect=该标记 + 更长 timeout」 |
>
> 专有细节以本 wiki 各章节为准——检索钩子会把 wiki 命中带进投影。知识分层：**docstring=通用用法，wiki=工程细节**。今后写工具的自检一句话：「这段话对一个用别的项目的用户有意义吗？」没有就进 wiki。

**冒烟（真跑）**：无前缀的普通服务 `auto-repl`，`service_stdin("auto-repl", "hello")` 交互一次 → 下轮 `status_lines` 自动带上 3 行 `/status` 输出 ✅。（同轮脚本里那个 ❌ 是断言写成「数列表元素」的误报——三行 `│` 全部渲染出来了。）

**生效**：commit `c0e9768` 已推送 + site-packages 已同步，`/restart` 后生效。

**关联**：原章节（命名前缀路，判定收敛为「前缀 **或** `repl_seen`」）· [service_stdin 往返语义](#service_stdin-往返语义expect-正则--timeout写入后等-stdout-响应才返回2026-10-07用户提案commit-b1fbfe6)（`repl_seen` 打标点 = 发射端；本节的收集语义同源）· [watch_tail](#watch_tailbg_services-投影段附服务日志尾部-n-行2026-10-07用户提案commit-9e1d523)（N 行上限来源 + 尾部模式互斥）。

### 后记：JSON /status 字段筛选——基本类型渲染、容器隐去（2026-10-10，用户提案，commit 2fb8039）

**动机（用户提案）**：REPL 服务的 `/status` 输出若是 JSON，投影里不该整坨照搬——空容器 `[]` / `{}` 是纯噪音，非空容器的结构化内容在 bg_services 段也不值当；提案：**字段简单筛选一下，基本类型字段渲染，`[]` / `{}` 不渲染**。

**实现（`_compact_json_status(text, max_lines=8)`，src/background.py，commit `2fb8039`）**：

| 输入形态 | 处理 |
|---|---|
| 基本类型字段（str / int / float / bool / null） | 渲染为 `k: v`——长值 **60 字截断**；字段超 **8 个**折叠为 `…(+N 字段)` |
| `[]` / `{}` | 不渲染（空容器=纯噪音） |
| 非空容器（`[1,2]` / `{"a":1}`） | **同样不渲染**——口径是「只渲染基本类型」，非与或 |
| 非 JSON（纯文本状态）/ 顶层数组 | 原样返回，**零影响**（含被行数上限截断的半截 pretty JSON——解析失败原样，不丢信息） |
| JSON 但全是容器 | 一行 `(JSON 无基本类型字段)` 兜底（知道 /status 回了但没内容可展） |

**接线位置（关键）**：`_repl_status()` **收集出口**——回显过滤 + `[:n_max]` 截行 + join 之后、写入 **5s 节流缓存之前**：

```python
joined = _compact_json_status(joined)   # JSON 状态字段筛选（用户提案 2026-10-10）
cache[name] = (now, joined)
```

缓存**存筛选后形态**——bg_services 投影段与 `status_lines` 两条消费路径同时受益，筛选每节流窗口只做一次。

**形态示例**（服务返回含 `queue:[]`、`errors:[]`、`backends:{...}` 噪音字段的 JSON）：

```
  repl:json-demo(运行中, pid=32572, 已跑 2s)
    │ uptime: 42
    │ state: healthy
    │ requests: 17        ← 噪音字段全部隐去
```

**验证**：单元 7 场景全过（混合字段 / 纯容器 / 非 JSON / 顶层数组 / pretty 多行 JSON / 长值截断 / 折叠计数）；集成实测真起一个回 JSON `/status` 的 REPL 服务 → `status_lines` 只剩 `uptime/state/requests` 三行 ✓。

**生效**：引擎代码，`/restart` 生效；现有 REPL 服务在重启后的下一次 `/status` 轮询（5s 缓存过期后）即呈现新形态。

**关联**：[repl: 协议服务](#repl-协议服务命名潜规则--每步投影自动-status2026-10-08用户提案commit-174131f)（本节所属主章——协议轮询与 5s 节流缓存机制）· [上一后记：多行 /status 前 5 行封顶](#后记交互即判定repl_seen--多行-status静默窗口前-5-行封顶2026-10-08--二用户提案commit-c0e9768)（行收集与回显过滤——本节筛选排在其后）· [watch_tail](#watch_tailbg_services-投影段附服务日志尾部-n-行2026-10-07用户提案commit-9e1d523)（普通服务日志尾部模式不受影响）。

## start_service 撞死服务被拒：stop 保留 entry × start 只查登记——stop→start 重启路径断裂（2026-10-08，20048 实锤，commit 839f445）

**现象（20048 实锤，用户粘贴日志）**：`stop_service("unity-repl")` → 「已停止」；紧接 `start_service(...)` → 「[已存在同名服务] unity-repl，先 stop_service 再启动」——第 16/17 步原样重试仍被拒。**刚 stop 过的服名 start 不回来，stop→start 重启路径断裂**，glm-official-flash 卡在循环里。

**根因（状态机不对称，两个各自正确的语义撞车）**：

- `stop_service` 是**有意保留 entry** 的——退出复盘、on_exit_wake 通知注入（合成 stop_service 工具记录要 command）、watch_tail 日志尾部都依赖 entry 留存；
- 但 `start()` 的同名检查**只看「登记在不在」**，不看 `proc` 死活。

于是 `stop（进程死、entry 留）→ start 撞名被拒 → 永远起不来`。

**修复**（src/background.py `Scheduler.start`，锁内）：

```python
old = self._services.get(name)
if old is not None and old["proc"].poll() is None:
    return f"[已存在同名服务] {name}，先 stop_service 再启动"   # 同名且仍在跑 → 维持拒绝（防双实例）
# 同名但已退出（stop 过 / 自行崩过）→ 覆盖重建；保险补杀 _kill_tree（try/except pass，防僵尸占位）
```

| 同名状态 | 旧行为 | 新行为 |
|---|---|---|
| 进程仍在跑 | 拒绝 | **拒绝（不变）**——幂等防双实例语义保留 |
| 已退出（stop 过 / 崩过） | 拒绝（**bug**） | **覆盖重建** + 保险 `_kill_tree` |

**连带修复**：声明了 `services:` 的依赖服务**自行崩掉**后，下次实例化 `_ensure_agent_services` 重新拉起同样撞这个拒绝——同一根因一并解决（见 [multi-agent · services 后记](../architecture/multi-agent.md#后记死服务重拉撞名被拒start-同名已退出改覆盖重建2026-10-0820048-实锤commit-839f445)）。WebUI 服务看板的 **▶ Start** 按钮（原 command+cwd 重启）同受此惠及。

**冒烟**：start → stop → start，新 pid 正常起来 ✓。

**生效**：commit `839f445` 已推送 + site-packages 已同步，20048 `/restart` 后 unity-repl 正常重启闭环。

**关联**：[服务看板交互四件套](#服务看板交互四件套收藏--📄-完整日志--stop--start2026-10-06用户提案commits-9a039c5--d22bd34)（▶ Start 消费端）· [on_exit_wake 退出唤醒](#start_service-的-on_exit_wake退出唤醒策略2026-08-30-策略化--2026-09-14-自定义指令--2026-09-23-默认翻转-notify)（stop 保留 entry 的动机侧）· [watch_tail](#watch_tailbg_services-投影段附服务日志尾部-n-行2026-10-07用户提案commit-9e1d523)（同因依赖 entry 留存）。

## start_service 的 on_exit_wake：退出唤醒策略（2026-08-30 策略化 → 2026-09-14 自定义指令 → 2026-09-23 默认翻转 notify）

服务退出时是否唤醒 Agent，由启动参数逐服务声明；策略判定与通知注入在 src/agent.py `_on_service_exit`。

> ⚠️ **2026-09-23 起默认从 `never` 翻转为 `notify`（通知进 inbox），并新增 `on_exit_style` 注入姿势参数**——见[下节](#退出通知默认进-inboxnevernotify-翻转--on_exit_style-注入姿势2026-09-23用户提案commit-275049c)；本节保留演进史。

| on_exit_wake | 语义 |
|---|---|
| `never`（2026-08-30~09-23 旧默认）/ 空串 | 仅内存登记，并入下次自然轮（v0.19.2 防套娃基线；**无自然轮则不可见**——翻转动机） |
| `crash` | rc≠0 唤醒一轮；同名 5 分钟内连续崩溃自动退避为登记 |
| `always` | 任何退出都唤醒（单次任务跑完即报；2026-09-23 起为 notify 同义别名） |
| 非枚举任意文本 | **自定义作业指令：退出即无条件唤醒（无退避），指令原文注入通知**——2026-09-14（commit 7283f52，用户裁定）：LLM 把本参数当「退出时的返回提示」填自然语言，旧实现静默丢弃按 never；误用收编为特性。通知三处注入形态见 [user-interaction · 误用收编](user-interaction.md) |

docstring 已写选择指引：常驻关键服务建议 `crash`；单次任务建议 `always`；**退出后要 Agent 照办的事，直接把作业写进本参数**（启动时留指令、醒来照办）。

## 退出通知默认进 inbox：never→notify 翻转 + on_exit_style 注入姿势（2026-09-23，用户提案，commit 275049c）

**动机**：旧默认 `never` 的「并入下次自然轮」有可见性盲区——通知只进内存 `_notices`（不持久化、不触发轮），**没有自然轮就永远看不到**（agent_watch 退出通知深夜躺一整夜、次日才发现即此症状）。用户裁定翻转：**默认 `notify`——通知进 inbox**。

**notify 三重保证**：

| 保证 | 机制 |
|---|---|
| 不丢 | `inbox.jsonl` 持久化，`/restart` 不丢 |
| 可见 | Agent 空闲时自动消费成轮（无自然轮也必有一轮） |
| 不打断 | 忙时排队到下一步边界注入，不抢进行中的轮 |

**on_exit_wake 翻转后全表**：

| 值 | 行为 |
|---|---|
| `notify`（**新默认**） | 进 inbox（上表三重保证） |
| `never` | 仅内存 `_notices` 登记（最安静；无自然轮则看不到）——旧默认，显式声明仍可用 |
| `crash` | rc≠0 才进 inbox + 5 分钟同名连续崩溃退避（防套娃；常驻关键服务） |
| `always` | notify 同义别名（历史枚举保留） |
| 非枚举任意文本 | 自定义作业指令：退出即通知 + 指令原文注入（2026-09-14 收编语义不变） |

**存量兼容**：entry 已存显式值的按启动时约定走，不受翻转影响——只有缺省值从 `never` 变 `notify`。

**新参数 `on_exit_style`（注入姿势，按服务实例）**：

| 值 | 形态 |
|---|---|
| `tool`（默认） | 合成 `stop_service` 工具记录（启动参数 + 退出码 + 尾部日志——信息最全） |
| `text` | 纯文本通知（轻量——仅 header + 简要命令，不落工具记录） |

签名：`start_service(name, command, cwd, on_exit_wake="notify", on_exit_style="tool")`；三处实现同步（background.py `start()` / background_tools.py `start_service` docstring / agent.py `_on_service_exit`），docstring 参数描述即提示词。

**验证**（mock Agent 策略矩阵六项全过）：①默认=notify（wake + seed 工具记录）✓ ②never 登记不唤醒 ✓ ③crash rc0 静默 / rc1 唤醒 / 二连崩退避 ✓ ④always / 自定义文本 ✓ ⑤style=text 纯文本无 seed vs tool 合成记录 ✓ ⑥ServiceManager 签名（notify 默认 + style）✓。**生效方式**：引擎层三文件（background.py / agent.py / background_tools.py），`/restart` 后新启动的服务按新默认/新参数走。

**关联**：[user-interaction · 唤醒策略化](user-interaction.md)（策略化起点）/ [user-interaction · 误用收编](user-interaction.md)（自定义文本语义）/ [user-interaction · 语义标签](user-interaction.md)（通知轮渲染）。

### 后记：回执双消费——忙分支 push_message 的 _emit 崩溃曾引发兜底双投（2026-11-06，commit 30a3e68）

本节「不打断（忙时排队到下一步边界注入）」的投递路径曾有一个**双投缝隙**：`push_message` 里 inbox 已入列后 `_emit`（WS 广播渲染层）偶发异常 → `deliver_notice` 兜底又走 `queue_user_message` → 同一条回执在插话队列 + inbox 各一份，**轮内注入消费一次、轮末 inbox 再消费一次**（用户观察的「轮期间已消费，轮结束又触发一轮再消费」，2026-11-06 实锤）。

修复三层（源头 `_emit` 永不抛 / `queue_user_message` 对称防护 / 兜底前查重幂等）见 [multi-agent · 回执双消费根治](../architecture/multi-agent.md#回执双消费根治_emit-崩溃引发兜底双投投递语义与渲染解耦2026-11-06用户实锤commit-30a3e68)。后台任务回执（[按发起者路由](#后台任务完成回执按发起者路由谁起的谁收2026-10-15用户裁定commit-45369c8)）与 sub-agent 回执同走 `deliver_notice`，一并修复。

## 启动蜜月 quiet_secs：窗口内退出静默——重启拉起的声明服务秒退不再吓醒 agent（2026-10-08，用户实锤，commit 86e36f9）

**动机（用户实锤）**：带 `services:` 声明的实例 /restart 后，agent 被「[服务异常崩溃]」提醒吓一跳、自动开始处理。根因链：restart → 声明服务重新拉起 → **旧孤儿进程还占着端口**（或环境未就绪）→ 新服务秒退（rc≠0）→ `on_exit_wake` 默认 `notify` → 通知进 inbox 唤醒 agent——**启动期抖动被当真崩溃**。

**机制**（src/background.py `ServiceManager.start()`，commit `86e36f9`，site-packages 已同步）：

```python
ServiceManager.start(name, command, cwd=..., on_exit_wake="notify",
                     on_exit_style="tool", watch_tail=0, quiet_secs=0.0)
```

| 项 | 语义 |
|---|---|
| `quiet_secs` | **启动蜜月窗口**（秒，默认 0=不蜜月）——服务启动后 `quiet_secs` 秒内退出（含 rc≠0）→ **on_exit 回调静默**：不通知、不唤醒（on_exit 链路整体跳过）；窗口外退出照常走 [on_exit_wake](#start_service-的-on_exit_wake退出唤醒策略2026-08-30-策略化--2026-09-14-自定义指令--2026-09-23-默认翻转-notify) 全套 |

**谁带蜜月（分工）**：

| 启动路径 | quiet_secs | 理由 |
|---|---|---|
| 声明服务——`_ensure_agent_services`（src/multiagent.py，子 Agent 实例化 + main.yml 主 Agent 启动期两路共用，单一真源） | **120** | restart 拉起后 2 分钟内退出=启动期抖动，静默；真崩溃（2 分钟后）才值得叫人 |
| `start_service` 工具（LLM 主动起的服务） | 0（不传） | LLM 起的服务崩了照常通知——它自己的运维责任，蜜月会掩盖真故障 |

**冒烟对照**：quiet-demo（蜜月 3s）启动即退 rc=1 → **零回调**；loud-demo（无蜜月）启动即退 → **正常回调** ✓——精确只静默蜜月窗口内的退出。

**生效**：commit `86e36f9` 已推送 + site-packages 已同步，`/restart` 后生效。声明侧落点见 [multi-agent · services 后记三](../architecture/multi-agent.md)。

**关联**：[on_exit_wake 策略](#start_service-的-on_exit_wake退出唤醒策略2026-08-30-策略化--2026-09-14-自定义指令--2026-09-23-默认翻转-notify)（蜜月只管「何时静默」，策略管「通知去哪/注入什么」——两者正交）· [退出通知默认进 inbox](#退出通知默认进-inboxnevernotify-翻转--on_exit_style-注入姿势2026-09-23用户提案commit-275049c)（notify 的注入姿势，上一节）· [start_service 撞死服务被拒](#start_service-撞死服务被拒stop-保留-entry--start-只查登记stopstart-重启路径断裂2026-10-0820048-实锤commit-839f445)（同 restart 语义族：死服务覆盖重建）

### 后记：杀进程重开收到服务退出推送——_inbox_restore 过滤跨进程陈旧 service_exit（2026-10-23，用户实锤）

**触发（用户实锤 2026-10-23）**：「现在我杀进程重开以后 agent 会收到服务退出的推送，我记得是不是做过一个启动蜜月窗口？」——蜜月确实在（120s），但这次撞的是**它管不到的另一条路径**。

**两条路径的分工**：

| 路径 | 管谁 | 机制 |
|---|---|---|
| 启动蜜月（quiet_secs=120，86e36f9，上一节） | **拉起后窗口内**秒退 | on_exit 回调在窗口内整体静默 |
| 本次修的：**跨进程陈旧通知**（src/agent.py，2026-10-23） | **上个进程生命周期**遗留的通知 | 蜜月是回调期过滤，管不到 inbox 恢复 |

**真凶链**：杀进程 → 服务与主进程同死 → **死前几十毫秒，退出回调把通知写进 inbox.jsonl（持久化）** → 重开 → 新进程 `_inbox_restore` 恢复 inbox → 消费到「上个生命周期」的服务退出推送 → 吓一跳。

**修复（src/agent.py）**：

| 触点 | 内容 |
|---|---|
| `Agent.__init__` | 记 `self._boot_ts = time.time()`——本进程启动时刻 |
| `_inbox_restore` | 恢复时 **`ts < _boot_ts` 的 `service_exit:*` 条目直接跳过**——陈旧判定单源=进程启动时刻 |

**为什么只滤 service_exit**：服务状态已随新进程重置（session 收藏服务会重新拉起），这些通知**行动价值为零**；其余类（bg_task / subagent / schedule 回执等）**不滤**——可能仍有跨重启价值。

**验证（单测四项全过）**：旧 service_exit 跳过 ✓ / 旧 bg_task 保留 ✓ / 新进程拉起后真实的 service_exit 保留 ✓ / 计数正确 ✓。

**生效**：引擎代码，`/restart` 后生效。

**关联**：[服务退出通知监听者](#服务退出通知监听者watchers-名单谁启的服务谁收任意实例可挂摘监听2026-10-16用户提案commit-e0e7150)（通知受众维度，正交）· [退出通知默认进 inbox](#退出通知默认进-inboxnevernotify-翻转--on_exit_style-注入姿势2026-09-23用户提案commit-275049c)（通知为何会进 inbox.jsonl 被持久化——正是本bug 的前提）。

## 服务退出通知监听者：watchers 名单——谁启的服务谁收，任意实例可挂/摘监听（2026-10-16，用户提案，commit e0e7150）

**动机（用户提案，动机当轮即有实锤）**：marketplace 施工线里 worker 起的 e2e 验证服务崩溃退出，通知恒推**主 Agent**——服务是 worker 起的，围观者被吵醒、干活者蒙在鼓里（与[后台任务完成回执按发起者路由](#后台任务完成回执按发起者路由谁起的谁收2026-10-15用户裁定commit-45369c8)同款痛点，从 bg task 扩展到服务退出通知）。用户提案：给后台服务加监听——**默认谁启的服务谁收通知**，其它实例也可添加/移除对某服务的监听。

**机制三层**：

| 层 | 实现 |
|---|---|
| `ServiceManager`（src/background.py） | 服务 entry 新增 `watchers` 名单（agent_id 字符串列表）；`add_watcher` / `remove_watcher`（幂等、锁内）；snapshot 暴露监听面 |
| 自动登记（src/background_tools.py `start_service`） | 启动成功即把**启动者**（复用 bg owner 线程局部 `get_bg_owner`，同 45369c8 引入的发起者记账）写进名单——子 Agent 起的服务从此它自己收；**本实例（_main_）启动不登记**（名单空 → 回退原行为通知持有者，存量零感知） |
| 退出多播（src/background.py 退出回调） | 服务退出时逐个 watcher 路由：registry 找实例 → `deliver_notice` 进其 inbox；**路由失败 / 名单为空 → 持有者兜底自收，通知不丢** |

**新工具两件**：`service_watch(name)` / `service_unwatch(name)`——任意 Agent 实例把自己加进/移出某服务的退出通知名单（工具绑定层接线：src/agent.py + src/multiagent.py）。

**验证（单测 4 组全过，commit e0e7150）**：① 增删幂等 ✓；② watchers 穿线程到达退出回调 ✓；③ 子 Agent 启动自动登记（`watchers=['worker-p_test']`）✓；④ 本实例启动不登记（回退自收）+ 任意实例增补/移除（`['_main_']` 增删往返）✓。

**生效**：引擎层改动，`/restart` 后生效。

**与既有退出通知参数的分工**：[on_exit_wake / on_exit_style](#start_service-的-on_exit_wake退出唤醒策略2026-08-30-策略化--2026-09-14-自定义指令--2026-09-23-默认翻转-notify) 管通知**怎么发**（策略与注入姿势）；`watchers` 管**发给谁**（受众）——两维正交，可组合。

## 与其他模块的关系

- [user-interaction](user-interaction.md)：schedule 唤醒的轮走 inbox；通知语义标签体系给 ⏰ `schedule:` source（通知气泡形态 + 混合批批首归属 `schedule:z` 判定）；service_exit / bg_task / schedule 三族唤醒全景表见该页
- [run-python](run-python.md)：run_python/run_shell 超时转后台的 bg_task 完成通知是另一族唤醒（恒唤醒），与本调度互补
- [api-status](api-status.md)：snapshot 携带任务列表（展示字段随 v0.23.1 更新）

## 注意事项

- 引擎层改动需 `/restart` 生效；随 v0.23.1 上 PyPI（`pip install -U agt-agent`）
- 用法例：`add_schedule('morning', at='09:00', message='早会时间')`
- 本页 2026-09-18 三连（组合模式 + 持久化 + 同名摘旧）随 **v0.29.4** 上 PyPI（PyPI 已上线，见 [v0.29.4 发布记录](../releases/v0.29.4.md)）
- ⚠️ 定时任务持久化的**首版（95649e3）实际从未生效**——extra_state 直写被覆盖式重建抹掉 + 恢复时机过早恒空跑，e22062c（单一真源架构）修复后才真正跨重启存活（见上方后记）；修复 `/restart` 前设置且已丢失的任务须重设
- ⚠️ 2026-10-04 起 **autonomous 已整体退役**：五工具 + `/autonomous` 命令 + agent 状态机 + WebUI 开关全删——等价能力用 `add_schedule(code=..., deadline=..., mode=...)` 表达（见[融合章节](#autonomous-融合code--deadline--mode-三参数--旧纯自主模式整体退役2026-10-04用户提案commits-0716fc0--01edc18)）；历史 meta.json 里的 `autonomous_*` 键为无害冗余，无需清理

## 相关页面

## 相关页面

- [@file: 文件引用](file-ref-params.md) — `message` 参数整值引用：定时推送长文案先 write_file 再 `@file:路径`（2026-10-11，commit 557805a）
- [user-interaction · 后台通知 wake 语义](user-interaction.md) — schedule 唤醒轮的路由与语义标签
- [v0.23.1 发布记录](../releases/v0.23.1.md) — 每日闹钟的发布收口
- [v0.29.4 发布记录](../releases/v0.29.4.md) — 2026-09-18 scheduler 三连（组合模式/持久化/同名摘旧）发布收口
- [api-status](api-status.md) — snapshot 中的任务展示

