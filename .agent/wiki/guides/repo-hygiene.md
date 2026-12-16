# 仓库维护与工作区清理惯例（.gitignore 纪律 / git_commit 探测状态 / 清理安全）

> 2026-12-06 工作区清理轮沉淀的几条操作纪律。这些是仓库维护惯例（非产品功能），目的是让后续清理不重复踩坑、不误删唯一副本。
> Strata PR 草案要点已留档于 [显式缓存断点](../architecture/explicit-cache-breakpoints.md)。

## `.agent/git.json`：git_commit 工具的自动探测状态，必须 ignore（2026-12-06，commit `09b1350`）

- **现象**：`.agent/git.json` 反复出现在 `git status` 未跟踪列表；删掉后下一次 `git_commit` 又生成。
- **根因**：它是 `git_commit` 工具的**自动探测状态文件**——每次提交后由工具重写。因此**单删治标不治本**，必然再生。
- **处置**：删除 + 加入 `.gitignore`（不是只删）。注释原文：「提交工具的自动探测状态（git_commit 每次提交后重写，ignore 掉）」。

## `.gitignore` 纪律：精确列文件，不整目录 ignore（2026-12-06 用户裁定）

- 用户裁定：临时测试产物「ignore 不删」。
- 但 `test/` 与 `tests/` **各有已跟踪的正式测试**，因此**不整目录 ignore**——否则未来新增的正式测试会被 `git status` 隐藏，再也看不到。
- 做法：只把具体的临时文件列入 `.gitignore`：`test/test_git_repo_dir.py`、`tests/test_interrupt_mode.py`、`tests/test_stop_bg_tasks.py`。

## 清理惯例：唯一副本删前先留档、worktree 用正规命令移除

- **唯一副本删前先留档**：未跟踪、唯一副本、未提交过的文档（如 `docs/strata-explicit-cache-breakpoint-pr.md`），删除前先把它承载的知识写进 wiki 再删——直接删会永久丢失。本案要点已留档于 [显式缓存断点 · Strata 上游 PR 草案要点](../architecture/explicit-cache-breakpoints.md)。
- **worktree 用正规命令移除**：worker 验证基线 worktree（如 `_wt_base/`，detached HEAD）用 `git worktree remove` 正规移除，确认干净后再删，避免留下 stale 注册。

## 相关页面

- [wiki_auto_maintenance · commit_wiki（git_commit 节点）](../features/wiki-auto-maintenance.md) —— git_commit 的底层实现（`src/git_utils.py`）
- [显式缓存断点 · Strata 上游 PR 草案要点](../architecture/explicit-cache-breakpoints.md)
## 补记：.agent/main.yml 纳入版本管理（跟踪遗漏修复）+ 临时截图用完即删（2026-12-16，commit 35fd71f）

**补记（2026-12-16，commit 35fd71f）**：`.agent/main.yml`（主 Agent 装配文件，与 `.agent/agents/*.yml` 同类）此前一直未被 git 跟踪，属 `.gitignore` 精确列文件纪律的遗漏项——已纳入版本管理。同轮清理 3 张 hub 布局验证临时截图（hub-dock-layout.png 等）——**验证用临时截图不入仓**，用完即删。


