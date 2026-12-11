# wiki-viewer · Wiki 文档阅读插件——快捷目录 + Markdown 渲染 + 链接跳转（2026-12-09，用户提案）

## 职责

把 `.agent/wiki/` 的 131 篇文档做成可读的 Web 页面：dock 📖 按钮新页签打开 `/wiki`，左侧分组快捷目录（速览 / 架构 / 功能 / 指南 / 发布记录，带搜索过滤 + 本页大纲），右侧 Markdown 渲染（标题锚点 / 表格 / 代码围栏 / 引用 / 列表 / 行内样式），页内 `.md` 相对链接点击即跳到对应页 + 锚点，外链新页签打开。

**只读**：插件只提供 `POST /api/wiki/tree`（目录）与 `POST /api/wiki/page`（单页正文）两条路由，写 wiki 仍走 [wiki-tools](wiki-tools.md) 十件套。

## 结构

| 文件 | 职责 |
|---|---|
| `src/static/wiki.html` | 阅读页本体（纯前端，无 CDN 依赖）：目录树 + 搜索 + Markdown 渲染器 + 链接重写 + 历史推进 |
| `src/server.py` | `@app.get("/wiki")` 路由（`_serve_html("wiki.html")`），与 `/settings` / `/market` 同款静态页 |
| `.agent/plugins/wiki-viewer/backend.py` | 两条只读路由：`/api/wiki/tree`、`/api/wiki/page`；路径 resolve 后必须在 `.agent/wiki/` 内、仅 `.md`、单页 ≤2MB |
| `.agent/plugins/wiki-viewer/frontend.js` | dock 📖 按钮 → `window.open('/wiki','_blank')` |
| `src/assets/plugins/wiki-viewer/` | 随包种源（`seed_default_plugins` 播种到 `<repo>/.agent/plugins/`） |
| `tests/test_wiki_viewer.py` | 15 项断言：装配/路由/分组/越界拒绝/业务链接清零/页面骨架 |

## 链接语义（阅读页重写规则）

- `xxx.md` / `../dir/xxx.md` → 相对当前页目录归一 → 站内 `?p=<path>`，同页锚点补 `#<slug>`；
- `#anchor` → 同页标题滚动（标题 slug 用 GitHub 风格：小写 / 去标点 / 空格转 `-`，与 wiki 里既有锚点写法一致）；
- `http(s)://` / `mailto:` → 新页签；
- 落到 wiki 外的相对路径 → `/api/asset?path=<workspace 相对路径>` 新页签（如指向 `docs/*.md` 的跨仓链接）；
- `javascript:` 一律渲染为纯文本。

## 约束与验证

- 工作区取 `plugins._RT.workspace`（与 feedback 插件同款），CLI/测试回退 `Path.cwd()`；改 backend 后 `/reload plugins` 热生效（2026-11-24 路由 reload 接管已修）；改 `wiki.html` 刷新即生效。
- 越界测试：`../models.py`、`/etc/passwd`、`a/../../x.md`、非 md 文件均返回 `ok:false`。
- 2026-12-09 同步清理：wiki 内 30 处指向已迁出业务页（`job-hunt` / `okx-a2a` / `scnet` / `pv-producer` / `android-termux`）的失效链接 + 22 处历史路径错，现全库 0 失效相对链接；业务记录正本在 `docs/branch_files/`（gitignore，不入库）。

详见 [wiki 工具集](wiki-tools.md)、[插件 SDK](../architecture/plugin-sdk.md)。
