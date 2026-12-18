# /verbose · 前端过程渲染开关（off=工具调用过程不渲染，只显示第 N 步进度；2026-12-18，用户提案，commit 65634dd）

## 职责与用法

| 命令 | 效果 |
|---|---|
| `/verbose off` | 🔇 tool_call / tool_result / tool_progress / tool_stream / thinking / parallel 全不渲染，只显示「— 第 N 步 —」进度行 |
| `/verbose on` | 🔊 恢复完整渲染 |
| `/verbose`（无参 / 非法参数外的空串） | 切换 |

- off 时保留：step 进度行（简版，不带 token/模型）、answer 气泡、`collectSubagent` 的 sub-agent 快捷按钮（功能入口不受门控）。
- 切换时日志抽屉给一条 🔊/🔇 info 提示；历史轮/刷新补发的过程明细随**当前**开关状态渲染。

## 实现

- **命令**：`src/commands.py` `_cmd_verbose`（`reg.register("verbose", ...)`）。子命令归一：`on/1/true/""`→on，`off/0/false`→off，空串=切换，其它→用法提示。
- **状态**：复用 `agent.verbose` 既有构造参数（`src/agent.py` L371 既有赋值）。⚠️ 施工坑：最初新设 `self.verbose = True` 会**覆盖构造参数**（子 Agent 以 verbose=False 装配时被打回 True），已删掉改为复用——新增字段前先看构造参数是否已有同名赋值。
- **广播**：切换经 `_emit({"type":"verbose","on":bool})` 到全部页面（CLI 模式下 `_emit` 同受 verbose 门控 print，行为一致；hub 形态走桥 sink 同样可达）。
- **内存态**：重启复位 on（与 [/hook](../architecture/workflow-hooks.md) 同语义），不落盘。
- **前端**（src/static/index.html）：全局 `_verbose` 标志；`case 'verbose'` 分支更新 + 7 个事件分支（tool_call/parallel/tool_result/tool_progress/thinking/tool_stream/step）+ 历史渲染两处做门控。step 分支 off 时只渲染「— 第 N 步 —」（去掉 token/模型尾巴）。

## 注意事项

- 施工插曲：`tool_result` 分支第一次 edit 的 old_string 只匹配头两行导致整块**复制成死代码**——diff 复查发现，用 replace_lines 整段重写修正。JS 大块替换建议直接 replace_lines。
- 生效：`/restart` 后新指令可用；index.html 为静态文件，刷新页面即得前端部分。

## 相关页面

- [气泡交互 · 过程区渲染](bubble-interaction.md)——前端事件渲染管线
- [/hook · 运行时钩子开关](../architecture/workflow-hooks.md)——同款内存态开关语义
