# 检查点快照与回溯 · /snapshot restore / /rewind + git 撞车检测

## 职责

每轮开始时对工作区打**快照检查点**（`Turn.snapshot_sha`），用户可回溯：还原工作区文件树 + 截断对话到检查点时刻。三个入口：`/snapshot restore <序号|sha>`、`/rewind [N]`、WebUI 气泡回溯按钮——全部收敛到 `restore_snapshot` 统一入口（src/chat.py）。

## 快照机制（src/snapshots.py）

- `SnapshotManager`：工作区旁路 git 仓库（`~/.agt/repos/<repo>/.agt/snapshots/`，`core.worktree` 指向 workspace，info/exclude 掉 `.agt/` `.git/`）——`add -A` → `write-tree` → `commit-tree` 得 sha，挂 `refs/agt/snap/<sha>` 防 GC
- `snapshot()` 每轮开始打点；`restore(sha)` 还原文件树（`git restore`，只重写内容有差异的文件）+ `clean -fd -e .agt` 删快照之后新建的文件
- 回溯**不动用户真仓库 `.git`**——这是撞车问题的根源（见下）

## 快照开关：enable_snapshots=false——每轮不打影子快照（2026-09-30，用户提案）

每轮影子 git 快照对大仓库/低配环境（VM）是持续开销：`add -A` 全量扫描 + `.agt/snapshots` 只增不减。新增开关可关（用户提案 2026-09-30）：

- **配置**：主源 = repo 级 `.agent/snapshots_state.json`（2026-10 起，见下节后记）；settings.json `"enable_snapshots": false` 降为**旧位置兼容源**（老配置不丢，新写侧会顺手清掉）；或 `/config enable_snapshots false`；WebUI 设置弹窗「其它」页签「回溯快照」复选框（原「模型」页签控件已移除）
- **读盘时机**：config.py `load_enable_snapshots()` **每轮读盘**——改完下一轮生效，免重启
- **关闭后**：跳过 `snapshot()` 调用（checkpoint 事件不再发出，前端计数不受干扰）；`/rewind` **降级为仅回溯会话**（截断对话、不动文件/git，见下文专节「快照关闭降级」，2026-12-17 起；此前是拒绝并提示 `❌ 倒数第 N 轮没有快照点，无法回溯（回溯快照已在设置中关闭：enable_snapshots=false）`）；**已有历史快照保留**不删（想彻底清理用 [`/clean`](#clean-清空快照仓库从-0-开始2026-10-14用户提案)——清空快照仓库从 0 开始，见下文专节）
- **默认**：True（未配置 / 非法值 / 读盘异常都回落开启）

**验证**：隔离 AGT_HOME 四态——默认 True / false / 字符串 "false" / 删键恢复 True。

配置键详见 [配置体系](../guides/config-and-models.md)。

### 后记：开关 repo 级化 + 设置「其它」页签——.agent/snapshots_state.json 主源（2026-10，用户提案，commit 04c37d6）

**用户提案（2026-10）**：「回溯快照的开关设置也放在 Other 里保存在 repo 吧，这个一般是跟着 repo 设置的」——两个诉求：① 控件从设置弹窗「模型」页签挪到「其它」页签；② 配置持久化到 **repo 级**（快照开销本质是 per-repo 属性：大仓库关、小仓库开，跟着工作区走而非跟着实例走）。

**关键设计选择：为什么不用 `.agent/settings.json`**——repo 级 settings.json 走 `config_file()` 是**文件级整体覆盖**语义（本地存在即整份生效）：把单键写进去会**连带遮蔽全局 settings 的所有其它键**（回退链 / utility_model / hook_timeout… 全部丢回默认）。所以照钩子开关范式（`.agent/hooks_state.json`，见 [workflow-hooks](../architecture/workflow-hooks.md)）用**独立小文件**：

```jsonc
// <cwd>/.agent/snapshots_state.json
{ "enabled": false }
```

**三源读取优先级（向后兼容）**（src/config.py `load_enable_snapshots()`）：

| 级 | 来源 | 说明 |
|---|---|---|
| ① | `.agent/snapshots_state.json` 的 `enabled` | repo 级主源（新） |
| ② | settings.json `enable_snapshots` | 旧位置，老配置不丢 |
| ③ | 默认 True | 未配置 / 非法值 / 读盘异常 |

**写侧唯一入口** `config.save_enable_snapshots()`：WebUI 端点与 `/config` 共用——写新文件时**顺手清掉 settings.json 旧键**，避免双源歧义。

**接线四件**：

| 文件 | 变更 |
|---|---|
| src/config.py | `load_enable_snapshots()` 三源优先级 + `save_enable_snapshots()` 唯一写口（含旧键清理） |
| src/server.py | `GET/POST /api/snapshots/setting`（POST 即时保存，免整表提交） |
| src/commands.py | `/config enable_snapshots` 改走 repo 级写口 |
| src/static/index.html | 「模型」页签旧复选框删除（控件/回填/收集三处）；「其它」页签新增组「回溯快照（repo 级 · 持久化到 .agent/snapshots_state.json）」+ **即时保存** |

`.gitignore` 同步加 `.agent/snapshots_state.json`（repo 级运行状态不入库，同 hooks_state）。

**验证**：后端七项单测全过（默认 True / repo 落盘 / 主源优先 / **repo 源压过 settings 旧键** / 旧键清理 / 回读 / 删源回落）+ JS 语法 0 错。**生效**：前端刷新即见新控件（静态页 mtime 热更新）；写侧端点需 `/restart`——旧进程无此端点时控件保持默认勾选、不报错。

**关联**：config_file 文件级覆盖语义见 [配置体系](../guides/config-and-models.md#配置文件解析-config_filerepo-级覆盖2026-08-31commit-10d717e)；钩子开关同款独立文件范式见 [workflow-hooks · 设置面板入口 + repo 级持久化](../architecture/workflow-hooks.md)。

## mtime 全量刷新修复：checkout-index -f → git restore（2026-09，commit a08e967）

用户观察到 `/rewind` 会刷新所有文件的最后修改时间（mtime）。根因在 `restore()` 老实现用的 git plumbing 组合：

```python
git read-tree <tree>          # 快照树读进 index
git checkout-index -a -f      # ← 元凶
```

`checkout-index -a -f` 语义是**无条件强制写出 index 全部文件**：`-f` 不比对工作区文件是否已经一致，内容没变的文件也被整块重写 → mtime 全部刷新。这是 plumbing 命令的已知特性——porcelain 层的 `git checkout` / `git restore` 才有「内容相同则不碰文件」的优化。

修复：改用 porcelain `git restore`：

```python
git restore --source=<tree> --staged --worktree -- .
```

它走 `unpack-trees` 快速路径：先 stat + hash 比对，只重写内容真有差异的文件。git < 2.23（无 restore）时 try/except 退回老路径，语义等价（会刷 mtime）。

验证（修复前后对照）：20 个文件改 2 个 → rewind，老实现 20 个 mtime 全刷；新实现 19 个未变文件 mtime 保持，改动 2 个正确还原，快照之后新建的文件仍被 `clean -fd` 删除（行为不变）。

附带收益：rewind 之后 tools 热重载、静态页 mtime 缓存、编辑器断点等一切依赖 mtime 的机制不再被整批误判失效。

## 回溯后重扫变更检测基线：_fs_snap 立即刷新——「变更文件=全仓」误报根除（2026-09-23，用户提案，commit 02e6530）

**用户提案（2026-09-23）**：「rewind 之后所有文件最后修改日期都更新了，下一轮对话时的变更文件会看到全部文件都变了——应该 rewind 后重新把当前 repo 状态的文件快照扫一遍作为最新状态。」

前一章修复只解决了「restore 自己少碰文件」（内容没变的不再重写），但**内容有差异的文件仍会被重写 → mtime 刷新**——这是文件还原的物理必然。而下一轮「📎 本轮变更文件」的变更检测基线 `agent._fs_snap` 还持有**回溯前的旧快照**：下一次工具调用做纯 mtime 对比（`_diff_snapshots`）时，被恢复的文件全部误报 `modified` → 「本轮变更文件=全仓」。回溯多轮时尤其壮观。

**修复**（src/chat.py `restore_snapshot` 统一入口，commit `02e6530`）：

```python
agent.snapshot_manager.restore(sha)
# 回溯后重扫基线：restore 会重写内容有差异的文件 → mtime 全刷新；而 _fs_snap
# 还持有回溯前旧快照 → 下次工具调用把被恢复文件全部误报 modified。回溯完成
# 即把当前树重扫为最新基线——下一轮从零起步。
agent._fs_snap = _workspace_snapshot()   # 异常兜底置 None：下次工具调用现扫（语义等价）
return agent.session.restore_to_snapshot(sha)
```

`/rewind` 与 `/snapshot restore` 共用此入口——**一处修复全覆盖**。几百文件重扫毫秒级。

**验证**（临时 workspace 复现）：改/增/删三文件后 restore → 旧基线对比误报 3 个假变更（含「f0.txt modified」——rewind 恢复它时重写了内容，正是用户看到的现象）；修复后 `restore_snapshot` 完成 → `_fs_snap` 立即刷新 → 下轮对比只报真实改动。`/restart` 生效。

## 回溯与投影边界：tier_boundaries 增量过滤（2026-09-30 回滚 recalc-only）

`restore_to_snapshot()`（src/session.py）截断 turns 后，投影毕业边界做**增量过滤** `[b for b in _tier_boundaries if b < i]`（截断点之后的边界裁掉、之前的保留）。曾随 [边界不持久化](../architecture/context-engine.md#边界不持久化73809ea当日回滚存档优先缺失才-recalc-兜底2026-09-30t1231-事故) 一并改为 `_recompute_tier_boundaries()` 全量重算（commit 73809ea），**同日因 t1231 重启折叠螺旋事故回滚**：规则重算无法复现运行期演化出的末端密集边界（压力毕业/deepen 多重集），丢失后 L0 窗口暴涨、`_plan_fold` 碎刀折叠每刀全量重渲染——首请求前即卡死。现行为 = **存档边界优先 + 截断后裁剪**（保结构），规则重算只作缺失/旧存档的兜底。与本页 `_fs_snap` 基线重扫同属「回溯后引擎态归位」，但边界走**存档保真**而非规则重建——回溯可比它年轻的只有文件树基线。

## 撞车：检查点之后有 git 提交（用户提案 2026-09-06）

回溯只还原工作区 + 截对话，HEAD 不受影响。若检查点之后用户真仓库有提交 →「session 在过去、git 历史在未来」分裂：之后任何 `add -A` 都会把回溯差异整笔提交。

### 记录：每轮打点顺带记真仓库 HEAD

- `Turn.git_head`（src/session.py）：该轮发送前真仓库 HEAD；`record_snapshot(sha, git_head)` 写入 + snapshot 事件带 `git_head` 字段，turns 序列化/重放两处同步（旧档无此字段 → 空串 = 不拦）
- `git_head_at_snapshot(sha)`：按 sha 查对应轮记录的 HEAD
- agent.py 打快照时顺带 `user_repo_head(workspace)`（snapshots.py；非 git 仓库/失败返回空串 = 不启用检测）

### 检测：restore_snapshot 统一入口（src/chat.py）

`restore_snapshot(agent, sha, git_policy="block")`：目标轮 `git_head` ≠ 当前 HEAD → 撞车。

- **`block`（默认）**：抛 `RuntimeError`——带提交清单（`git log old..new` oneline）+ 三条处置指引，回溯不生效
- **`reset`**：`user_repo_reset_hard` → `git reset --hard` 到检查点时刻的 HEAD，随后正常回溯（被退提交 reflog 可找回；已 push 过需 `push --force` 覆盖远端）
- 旧档轮无 git_head 记录 / 非 git 仓库 → 不拦（行为不变）

### 入口三处与 --git reset 语法

| 入口 | 撞车处置 |
|---|---|
| `/snapshot restore <序号\|sha> [--git reset]` | 默认 block；`--git reset` / `--git-reset` → reset（src/commands.py） |
| `/rewind [N] [--git reset]` | 同上（src/commands.py） |
| WebUI 回溯按钮 | action `restore` 传 `git_reset: true` → reset（src/server.py，前端默认不传 = block 拦截） |

### .agt 防护（测试实测踩中的真炸弹）

真仓库若没 ignore `.agt/`，`add -A` 会把**快照仓库本身**（`.agt/snapshots/`）提交进去 → 之后 `reset --hard` 会把整个快照仓库当「新增跟踪文件」**连带删除**，回溯能力当场报废。修复：`user_repo_reset_hard` reset 前先 `git rm -r --cached .agt`（变 untracked，`--hard` 不动 untracked，工作区保留）。

## /rewind -soft：只回滚会话不回滚仓库（2026-10-11，用户提案，commit 7c898ba）

**用户提案（2026-10-11）**：「/rewind 可以支持带一个 -soft 参数，只回滚会话不回滚仓库」——场景：该轮 agent 把代码/文件改得不错，但对话方向想推倒重来——**改动留下，讨论重开**。

## 实现（src/chat.py `restore_snapshot(agent, sha, git_policy="block", soft=False)`）

soft 模式跳过三件事：

1. **git 撞车检测 / reset**——不碰 git，无撞车可言
2. `snapshot_manager.restore(sha)`——不做文件树恢复
3. `_fs_snap` 基线重扫——文件没变，置空待下次现扫

**对话截断（`restore_to_snapshot`）、events 落盘、前端广播与常规路径完全一致**——WebUI 回溯后的视图同步照旧工作。

入口解析（src/commands.py `_cmd_rewind`）：`soft = "-soft" in args`；注册帮助文本同步补 `[--soft]` 与 `/rewind -soft` 示例行。

## 验证（隔离环境真 Session 三场景，2026-10-11）

① soft 回溯 → 对话截到目标轮 + 工作区产物文件保留 + `snapshot_manager.restore` 零调用 + `_fs_snap` 置空；② 常规对照 → restore 照常调用、文件恢复执行（撤产物）；③ 互斥提示 → `/rewind -soft --git reset` 提示「已按 soft 执行」。

## 快照关闭降级：/rewind 仅回溯会话——enable_snapshots=false 不再拒绝（2026-12-17，用户提案，commit a30ac34）

**用户提案（2026-12-17）**：`enable_snapshots=false` 时 `/rewind` 直接拒绝「没有快照点」——调整为**降级为仅回溯会话**：截断最近 N 轮对话，不动工作区文件、不动 git。

**实现（三处）**：

| 文件 | 改动 |
|---|---|
| src/session.py | `restore_to_snapshot` 主体抽成 `_truncate_to(i, msg)`；新增 `restore_to_turn_index(i)` 按轮号截断——与 sha 路径**共用同一实现**（events/toollog 落盘重写 + restore 标记 + 折叠重算），持久化语义零分叉 |
| src/chat.py | 新增 `rewind_session_only(agent, count)`——count 钳制 [1, n]，无轮可截返回 None |
| src/commands.py | `_cmd_rewind`：**sha 缺失 或 manager 未装配**（`getattr(agent, "snapshot_manager", None) is None`）→ 走降级；sha 非空且 manager 在 → 原快照路径不变。顺带修边界：**有历史 sha 但 manager 未装**时原路径会 AttributeError/静默不生效，现在也统一走降级 |

输出示例：`✅ 已仅回溯会话（截掉最近 1 轮对话，工作区文件/仓库不动），剩余 2 轮`。

**触发场景**统一：enable_snapshots=false / 快照未装配 / 该轮恰好没打快照（如 /clean 后的新轮之前）/ sha 非空但 manager 缺失。

**验证**（L3 八项全过）：sha 回溯回归 / 按轮截断 / 越界 None / `rewind_session_only` / **事件重放不复活被截轮**（落盘重写正确性）/ CLI 降级输出 / 有 sha 但 manager 未装走降级 / count 越界钳制。`test_rewind_git_conflict` ALL PASS。快照开启时原有行为（文件回滚 + 撞车检测 + `-soft`/`--git reset`）完全不变。**生效**：`/restart` 后生效。

## git init 挂死修复：快照链路唯一无 timeout 的 git 调用补上兜底（2026-09-16，commit d39c033）

用户报告 9300 实例（agt_scnet，start_service 拉起）「任务卡住：无落盘、也不像在推理」。py-spy 线程栈实锤：`_worker` 线程挂死 13 分钟于 `subprocess.run ← ensure_repo (src/snapshots.py:40)` 的 **`git init --bare`**——它是快照系统里**唯一没设 timeout 的 git 调用**（`_run()` 内其余 git 调用都有 120s），`agent.run` 卡在每轮开头的快照步骤 → 无 LLM 调用、无任何落盘（正是用户看到的现象）。进程链 `cmd → git.exe` 自启动起不退，属「无 console 服务进程上下文」的偶发行为；本地三变体复现失败，不深挖，以超时兜底。

### 修复（commit d39c033，对齐 `_run` 口径）

git init 加三件套：`timeout=120`（超时抛 RuntimeError 明确文案）+ `stdin=subprocess.DEVNULL`（防继承父进程管道）+ Windows `CREATE_NO_WINDOW`。配合既有的引擎侧容错形成两道保险：

- **agent.py 快照 try/except**（L1882-1896）只 emit warn 不阻塞轮——实际解卡就是靠杀掉挂死的 git 进程，`snapshot()` 抛错被捕获后 9300 立即恢复轮转
- 本次修复后 `git init` 自身最坏 120s 转失败继续

### 影响面与残留

- 只影响 **start_service 拉起的新实例首跑快照**（`.agt/snapshots` 尚不存在才走 ensure_repo 的 git init）；已初始化实例不受影响
- 挂死 init 留下的空壳 `.agt/snapshots` 目录（无 HEAD）：重试快照时 `git init --bare` 幂等，会补齐初始化（这次带超时）——无需手动清理
- 验证：9300 解卡后 events / llm_calls 持续落盘，busy 干活中

## git 超时不杀树 → worker 永卡 busy 恒亮：_run_cmd 杀树 + 快照仓 exclude 自噬自愈（2026-10-16，用户实锤·9634/9635）


> src/snapshots.py（新增 `_GIT_TIMEOUT` / `_CmdTimeout` / `_kill_tree` / `_run_cmd`；改造 `_run` / `ensure_repo` / `_user_git`）。**现象**：实例 `answer` 已发出、会话已归档，前端「处理中」灯不灭——`/api/status` 恒报 `busy=True`、events 停在 `turn_end` 之后无后续。py-spy 栈（`_diag/pyspy_9634_010239.txt`）钉死卡点：

```
Thread-6 (_worker)
  join (threading.py:1094)
  _communicate (subprocess.py:1644) → communicate → run
  _run (src/snapshots.py:30)          ← 每轮开头打快照的 git 调用
  snapshot (src/snapshots.py:66) → run (src/agent.py:2334)
```

### 两条叠加的根因

| # | 根因 | 机制 |
|---|---|---|
| ① | `subprocess.run(timeout=120)` 的超时路径**只 kill git 本进程**，随后又调**无超时**的 `communicate()` 收尸 | git 偶发拉起的孙进程（credential helper / auto maintenance）继承了 stdout 句柄 → 父进程死后管道也不 EOF → reader 线程永等 → `_worker` 卡死在 `threading.join` → `chat._worker` 的 `finally: busy=False` **永不执行**（busy 恒亮的那块拼图） |
| ② | **快照仓自噬**（让 ① 必然撞上超时） | `_regr_ws` 是「HEAD 已存在即早退」的半成品仓：`info/exclude` 里**没有 `.agt/`** → `add -A` 把快照对象库自身也跟踪进去（index 实测 **11,084 条 `.agt/snapshots/*`**）→ 每轮全量扫对象库（实测 6.8~7.6s，随对象数持续膨胀）；`restore` 还把对象库文件当工作区文件还原（自覆盖报错） |

### 修复四件（均在 src/snapshots.py）

| 位置 | 改动 |
|---|---|
| `_run_cmd(cmd, timeout, cwd)`（新） | Popen + `communicate(timeout)`；超时 `_kill_tree(proc)` **杀整棵进程树**（Windows `taskkill /T /F`，其余平台杀进程组）释放孙进程句柄 → 抛 `_CmdTimeout` 快速失败。`stdin=DEVNULL`（沿用 [git init 挂死](#git-init-挂死修复快照链路唯一无-timeout-的-git-调用补上兜底2026-09-16commit-d39c033) 的已验证药方）；`text=True, encoding="utf-8", errors="replace"`；**显式 `cwd=worktree 根`**——git 的 `.agt` / `.` 等 pathspec 按**调用进程 cwd** 解析，诊断脚本换 cwd 调进来会静默打偏（本轮验证实锤） |
| `_run` | 弃 `subprocess.run`，改走 `_run_cmd`，超时抛 `_CmdTimeout` |
| `ensure_repo` | **不再拿 HEAD 存在当「已初始化」**——每次调用都校验/补写 exclude；补写时（= 半成品仓修复路径）连带 `git rm -r --cached -f -q .agt` 自愈被误跟踪的 index（`-f` 必须带：个别条目 staged 内容与工作区/HEAD 都不同时 git 会拒绝摘除、残留自噬条目；`--cached` 下 `-f` 只动 index，工作区文件不动） |
| `_user_git` | 同款 Popen + 超时 + 杀树（timeout=60），覆盖 `user_repo_head` / `user_repo_reset_hard` 一系 |

`chat._worker` 的 try/finally 一直都在（chat.py:450-504），**无需加层**——worker 不再永卡 → `agent.run` 必然返回 → busy 必然复位。最坏情况 = 单轮快照失败 + 一条 warn 事件（`agent.py:2334` 的 `except Exception → warn`），轮照常走完。

### 验证（隔离脚本四组全绿）

| 场景 | 结果 |
|---|---|
| 污染仓 `_regr_ws` | index 摘除 **11078 条** `.agt`；`snapshot()` **6.8~7.6s → 0.52s**；`restore` 不再自覆盖报错 |
| 干净仓 | `snapshot`×2 + `restore`（内容回退 / 新文件删除）+ `user_repo_head` + `clean()` 全过 |
| 挂死模拟（假 git 睡 600s） | `_GIT_TIMEOUT=3` → **3.6s 抛 `_CmdTimeout`**，残留子进程 **0**（杀树干净） |

### 诊断脚本的坑（那次"复现无效"的教训）

`busy_repro_9636.py` 全程 `busy=None` 看似「复现不出」，实为**实例根本没起来**：`sys.path` 插的是仓库根而非 `src/`（boot 即挂）、stdout 进了无人读的 PIPE、`python -m py_spy` 用的解释器没装 py-spy（产物只有 49B 的 "No module named py_spy"）；尾部每秒刷屏是 fixture 去重比较 bug（`"None " != "False"`）的纯噪音。真要旁路复现：`sys.path.insert(REPO/src)` + `from chat import web_main`、status 用 `POST + X-Cb-Token`、`py-spy.exe` 走 PATH、stdout 落盘到日志文件。**「复现失败」先怀疑装置，别先怀疑结论**。

### 遗留提示

- **已卡死的旧实例救不活**：worker 死在 `subprocess.join`，只能杀掉重启才吃到修复（9635 即属此类）。
- 引擎层改动，需 `/restart` 生效。

### 关联

- [git init 挂死修复](#git-init-挂死修复快照链路唯一无-timeout-的-git-调用补上兜底2026-09-16commit-d39c033)——同一族（快照链路 git 子进程无兜底 → 卡死整轮），本节把兜底从「单点 timeout」升级为「统一 `_run_cmd` + 杀树」
- [快照机制](#快照机制srcsnapshotspy)——`.agt` 自排除的原始约定；本节把它从「init 时写一次」升级为「每次校验 + 误跟踪自愈」
- [user-interaction · busy 恒亮双层根因](user-interaction.md#busy-恒亮双层根因worker-永卡快照-git-超时不杀树--斜杠命令自标忙2026-10-16用户实锤963496359637)——本节解的是第一层「真忙不灭」，第二层显示假象在那边
- [api-status](api-status.md)——`busy` 字段正是暴露本症状的观测口

## 顺带修复：WebUI 回溯失败广播

此前 WebUI 回溯失败只 print 到 CLI（前端只看到「回溯中…」后无声失败）→ 现在失败原因 `_broadcast` 成 system 消息（src/server.py）。

## 验证（12/12）

无提交正常回溯 / 有提交默认拦截（RuntimeError + 提交清单 + 指引 + HEAD 未动）/ `--git reset` HEAD 退回检查点时刻 + 文件内容随 `--hard` 回退 + reflog 找回被退提交 / 旧档无记录与非 git 仓库不拦。

## 注意事项

- git_head 自 2026-09-06 起才开始记录——**存量检查点无 git_head，检测逐步覆盖**：/restart 后每轮开始记录，积累起来才全覆盖
- `git reset --hard` 是破坏性操作：被退提交只在本地 reflog，已 push 过需 `push --force`
- 撞车拦截的提交清单（`git log old..new`）可直接判断「被退提交里有没有要保留的东西」，再决定走 reset 还是放弃回溯

## 相关页面

- [系统总览 · 一轮对话数据流](../architecture/overview.md)——② 快照 workspace（回溯检查点）
- [diff_files](diff-files.md)——典型用途含「快照回溯点 vs 当前」对比
- [dir_snapshot / diff_snapshots](../architecture/snapshot-diff.md)——目录级 mtime 快照（工作流子能力，与本页检查点机制是两回事）
## /clean 清空快照仓库从 0 开始（2026-10-14，用户提案）

**用户提案（2026-10-14）**：「需要一个 /clean 指令能够对 `<cwd>/.agt/snapshots/` 里的快照记录进行清理从 0 开始」——快照仓库随轮数增长（大仓库可达数十 GB），旧快照的回溯价值随会话推进递减；一刀清空释放磁盘，下一轮起自动重建重新累积。

**实现**（两件）：

| 件 | 说明 |
|---|---|
| `SnapshotManager.clean()`（src/snapshots.py） | 拿与 snapshot/restore 同一把锁（防与进行中 git 操作并发）→ rglob 统计字节 → rmtree 整个 `.agt/snapshots`。返回释放字节数；目录不存在返回 0（幂等）。**下一轮 `snapshot()` 经 `ensure_repo` 自动重建**（HEAD 不存在即重新 init） |
| `/clean` 命令（commands.py `_cmd_clean` + 注册） | CLI/Web 斜杠两入口自动可用（dispatch 表）；`snapshot_manager` 未装配时按 workspace 临时构造。打印释放 MB + 后果提示 |

**⚠️ Windows read-only 踩坑（单测实锤）**：git 对象文件是只读属性，裸 `shutil.rmtree(ignore_errors=True)` 报 PermissionError 被**静默吞掉**——目录残留（对象文件全在），clean 假成功。修复：`onerror` 回调先 `os.chmod(p, stat.S_IWRITE)` 再重删（Linux 无只读障碍不触发）。

**后果（命令输出显式提示）**：session 各 turn 记录的 `snapshot_sha` 随 git 对象一并消失——**清理前各轮的 `/rewind` / `/snapshot restore` 失效**（`cat-file -t sha` 校验抛错）；清理后的轮照常可回溯。这是"从 0 开始"的固有代价，用户显式接受。

**验证**（隔离 workspace 单测 5 步全过）：①建仓打两个快照 ✓ → ②clean 释放 24.5KB、目录消失 ✓ → ③幂等 clean 返回 0 ✓ → ④再 snapshot() 自动重建、新对象可查 ✓ → ⑤旧 sha cat-file 报错（对象已删，符合预期）✓。

**生效方式**：引擎层（snapshots.py / commands.py），需 `/restart`；本 repo 已 commit，push 由定时任务兜底重试。


