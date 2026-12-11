# Agent 管理页 · /agents + v2.1 声明格式 + `_main_` 主 Agent 纳入管理

> src/server.py（页面路由 + REST 五件套）+ src/static/agents.html（管理页）+ src/static/index.html（入口按钮）。2026-08，commit be61b69（v2.1）；`_main_` 纳入 + 入口 + 编辑器往返增强：commit 3f0ef32；列表"装配零段"修复 + 5 子 Agent 声明规范化：commit f177674。

## 职责

Agent 声明的可视化管理：**子 Agent（`.agent/agents/`，v2.1 格式）名称/描述/模型/回退链/工具/assembly/hooks 全部表单化编辑**，不再手写 YAML；**主 Agent（main.yml）置顶纳入**——直接编辑原始 assembly 清单（2026-08-31 起 repo 级覆盖：`<cwd>/.agent/main.yml` 存在则读写本地；**2026-10-06 起保存钮三态化**——💾 保存到本地 / ⬆ 应用到全局 / 🗑 删除本地，见 [config_file 解析](../guides/config-and-models.md) 与 `_main_` 节下「三态保存」）。顺带定稿 **v2.1 声明格式**（用户插话设计）：persona 拆独立 md，yml 回归纯配置。

## 页面：/agents（agents.html）

- 列表卡片 + 编辑表单两态：点卡片加载声明 → 各字段编辑 → 保存；`_main_` 置顶（读 main.yml，显示 assembly 段数 + hooks 位置）
- **入口：控件栏 🤖 Agent 按钮**（🧠 记忆右侧，新标签打开）——commit 3f0ef32 前只建了页面忘加入口
- **存量迁移**：对旧格式声明（coder/explorer/vision 等旧 .md 声明）保存一次 → 自动转 v2.1（persona 拆到独立 md）
- **与 Agent 专属对话页的路径区分**（commit 5393ee4）：`/agents`（**无 id**）= 本声明管理页；`/agents/<agent_id>` = 该 Agent 的专属对话页（同一 index.html，前端读 URL 初始化交互目标）——同前缀两条路由按路径形态区分互不冲突，详见 [用户交互 · Agent 专属页 URL 路由](user-interaction.md)

## REST 五件套（server.py）

| 端点/函数 | 语义 |
|------|------|
| `GET /agents` | 管理页 HTML（`_AGENTS_HTML`，随 memory.html 同款静态加载） |
| `GET /api/agents`（api_agents_list） | list——**`_main_` 置顶**（seed_main_agent 定位 main.yml）+ 子 Agent `load_agents_index(_workspace)`，**.yml 优先** |
| `GET /api/agents/<name>`（api_agents_get） | get——`_main_` 特判见下节；子 Agent 走 `_persona_from_decl` 双形态提取 persona |
| save / create | 子 Agent：`_dump_agent_yml` 写 v2.1；`_main_`：原样写回 main.yml（见下节）；create 拒绝 `_main_`/`main` 保留名 |
| delete | 删子 Agent 声明（.yml 与 .md 一并清理）；拒绝 `_main_` |

关键函数：

- `_agent_safe_name(name)`：名字清洗（`[^A-Za-z0-9_-]` → `_` + 取 basename），防路径注入
- `_persona_from_decl(meta, system)`：**双形态**读取——新格式 file: 引用（读独立 md）or 旧格式 text: 内联/system 兜底
- `_read_persona_md(rel_path)`：读 persona md，剥 frontmatter（`multiagent._split_frontmatter`，兼容存量旧格式声明 md 带 frontmatter 的情况）；路径基准 `_workspace` + resolve 后 `relative_to` 沙箱越界拒绝——与写盘 `_dump_agent_yml` 读写对称
- `seed_main_agent(_workspace)` / `load_agent_yml`（agent_config）：定位并读取 main.yml——管理页读主 Agent 的通道（2026-08-31 起 repo 级覆盖，commit 10d717e：`config_file` 解析，`<cwd>/.agent/main.yml` 存在优先返回；**播种仍写全局** `~/.agt/main.yml`，不覆盖本地独立主声明）

## `_main_` 主 Agent 纳入管理（2026-08，commit 3f0ef32）

### 为什么不用 persona 单框模型——主 Agent 的 SYSTEM 是 assembly 完整配方

`~/.agt/main.yml` 的 assembly（当前 17 项）不是一块静态人设，而是**人设分块与动态动作交错的完整配方**：

```
[0-4]  text    人设分块（主体 826 字 / 长期记忆使用规则 / 随包资产说明 / 步距衰减披露规则 / 多 Agent 协作规则 671 字）
[5]    text    可用模型：{func:load_models()}          ← 动态插值
[6-7]  text    工作流编排说明（XML 写法/节点速查）
[8]    tool    read_file(AGENTS.md)                     ← 动作：每轮读文件注入
[9]    tool    concat_files(.agent/rules/*.md)          ← 动作：规则目录
[10-11] text   技能清单规则 / 子 Agent 清单 {func:load_agents()}
[12-16] seg   history=tiered / ltm / user_message / steps / tail
```

**"清单即装配顺序"**——子 Agent 的简单 persona（单 md）模型不适合它，所以 `_main_` 编辑走**原始 assembly 清单**（编辑器这次全补齐往返能力，见下节）。

### REST 特判（server.py）

| 项 | 行为 |
|---|---|
| list | `_main_` 置顶（读 main.yml，返回 assembly 段数 + hooks 位置；**2026-10-06 增 `has_local` 字段**——本地 main.yml 是否存在，三态保存删除钮的显隐依据，见下节） |
| get | `is_main=True`；**不含 persona/tools 字段**（不适用）；assembly 原样返回 |
| 保存 | `yaml.safe_load` 现有份为 base，仅覆盖提交字段（description/model/assembly/hooks…），**保留未识别字段**（如 fallback 声明）；**不写 .md**；落点 **2026-10-06 起三态**——PUT 带 `save_to`（local/global/auto）：local=写 `.agent/main.yml`（本地没有以全局为底稿）/ global=写全局 / 缺省 auto=原「写 `config_file` 解析的那份」（写跟随读，repo 级覆盖 2026-08-31 commit 10d717e 语义不变），详见下节；生效见 [multi-agent · main.yml 热重载](../architecture/multi-agent.md) |
| create | 拒绝 `_main_`/`main` 保留名作子 Agent 名 |
| delete | 通用 delete 拒绝——主 Agent 声明不可删除；**本地份删除走专用 `DELETE /api/agents/_main_/local`**（2026-10-06，见下节） |

前端 `loadEdit` 对应：is_main 时隐藏 persona 组（gPersona）+ 工具组（fTools/toolChips/toolsHint）+ 通用删除按钮，**保存钮换三态**（💾 保存到本地 / ⬆ 应用到全局 / 🗑 删除本地，见下节）；保存 toast 显示后端 note（主 Agent：落点动态标注「已保存到本地 .agent/main.yml（仅当前 repo 生效）/ 全局 ~/.agt/main.yml（所有 repo 默认）」+「主 Agent 装配启动时读取（mt 变化惰性重载亦跟）」；子 Agent：新派活生效，reuse 实例下一任务生效）。

### 三态保存：本地 / 全局 / 删除本地——main.yml 双份管理（2026-10-06 深夜，用户提案，commit 45400c3）

**用户提案（原话）**：「我在 /agents#edit=_main_ 页面保存时会保存在全局 main.yml 中，然而很多时候会希望基于全局的 main.yml 配置修改并保存本地版本」——此前 PUT 只认 `config_file` 解析的那份（本地存在写本地、否则写全局，写跟随读），**没有「以全局为底稿给当前 repo 建本地份」的入口**：全局跑着的实例想给某个 repo 定制主声明，只能手写 yml。改为三态：

| 动作 | 请求 | 语义 |
|---|---|---|
| 💾 保存到本地 | PUT + `save_to:"local"` | 写 `<cwd>/.agent/main.yml`（repo 级，之后本地覆盖优先）；**本地不存在时以全局份为底稿**——先拷全局全部字段、再叠加页面改动，正是「基于全局配置修改并存本地」 |
| ⬆ 应用到全局 | PUT + `save_to:"global"` | 改写 `~/.agt/main.yml`——所有 repo 的默认主声明 |
| 🗑 删除本地 | `DELETE /api/agents/_main_/local` | 删 `.agent/main.yml` 回退用全局；**全局份缺失时拒绝删除**（不会失去主声明）；删后 mtime 惰性重载自动跟随全局 |
| （缺省） | PUT 不带 `save_to` | auto = `seed_main_agent` 现状：repo 有本地写本地，否则写全局 |

关键实现（server.py PUT `_main_` 分支）——**底稿与落点解耦**是核心改动：

```python
save_to = str(body.get("save_to") or "auto").strip().lower()
global_p = Path.home() / ".agt" / "main.yml"
if save_to == "local":
    p = _workspace / ".agent" / "main.yml"
    base_p = p if p.exists() else global_p   # 本地已有→增量改；没有→以全局为底稿
elif save_to == "global":
    p = base_p = global_p
else:                                        # auto
    p = base_p = seed_main_agent(_workspace)
```

base 之上的字段覆盖逻辑不变（仅覆盖提交字段 + 保留未识别字段如 fallback）——变的只是 base 取哪份、写往哪份。

- GET `/api/agents` 的 `_main_` 条目新增 `has_local`：删除钮只在本地份存在时显示；保存/删除成功后前端 `loadEdit('_main_')` 重载，三钮态自动跟随
- 前端（agents.html）：`saveAgent(saveTo)` 带参重载（无参 = 子 Agent 原路径不变），`delMainLocal()` confirm 后 DELETE、toast 显后端 note；子 Agent 的「💾 保存」钮（btnSaveSub）不受影响，`isMain` 时换显三态钮（btnMainLocal / btnMainGlobal 恒显、btnMainDelLocal 按 has_local 显隐）
- 生效语义不变：主 Agent 装配启动时读取 + main.yml mtime 惰性重载（当轮生效），见 [multi-agent · main.yml 热重载](../architecture/multi-agent.md)；repo 级覆盖解析语义见 [config-and-models · config_file](../guides/config-and-models.md)

与设置页「配置来源切换」（models/settings 的 local/global 显式选择，commit ad0f385，见 [config-and-models](../guides/config-and-models.md)）同族——三态保存把 main.yml 的**写侧**也补进了这层显式选份 UI，读侧 auto 语义保持不动。

## 编辑器 assembly 往返增强（agents.html，同 commit）

子 Agent 与主 Agent 共用的 assembly 编辑器此前会**静默转丢**部分 DSL 形态，这次补齐：

- **带模式段名**（`history=tiered`）：`asmToRow` 拆成 name + mode 两字段；history 段渲染额外 mode 输入框
- **未知段名**：已知段名（SEG_TYPES：system/rules/history/ltm/user_message/steps/tail/hooks）→ 下拉；未知段名/带模式 → 文本框——**保往返不丢**
- ACT_TYPES（text/file/dir/cmd/workflow/tool/func）与 seg 两 kind 统一行模型

### 类型下拉修复：全行显示 + 选项 = seg + ACT_TYPES（2026-09-02，commit 504a518）

**现象（用户在 /agents#edit= 复现）**：点击 `+ 添加段` 创建段后，类型下拉框只显示一半段类型。

**根因（两个）**：① **seg 行此前没有类型下拉**（`isSeg ? '' : select`）——动作类型（text/file/dir/cmd/workflow/tool/func）对 seg 行**不可达**；② 类型选项是 `[...SEG_TYPES, ...ACT_TYPES]`——**把段名混进类型选项**，选中后 `asmKind` 会把 kind 写成 `'system'` 等（段名当类型用，语义混乱）。

**修复（src/static/agents.html）**：所有行统一显示类型下拉；类型选项 = `['seg', ...ACT_TYPES]`——`seg`=投影段（具体段名走右侧名称下拉，SEG_TYPES：system/rules/history/ltm/user_message/steps/tail/hooks），动作项 = text/file/dir/cmd/workflow/tool/func；title 提示「类型：seg=投影段（名称见右下拉）/ 动作项」。`asmKind` 切换时 seg 行保留原段名（默认 `user_message`）。JS 语法验证通过——与 [段形态简化定稿](../architecture/multi-agent.md) 同 commit 504a518。

### SEG_TYPES 补 recent_file 段枚举：段名不再走文本框兜底（2026-09-07，commit 67c7f57）

**用户观察（agents#edit 页面）**：「webui 上 agents#edit 页面里 recent-file 显示不太对劲，是不是因为不在枚举里？」——**正是**。

**根因（前端白名单缺段，src/static/agents.html）**：段名下拉的选项源 `SEG_TYPES` 硬编码缺 `recent_file`（段式化 2026-09-07 新增段，见 [context-engine · 修复八](../architecture/context-engine.md)）。`asmToRow` 解析 `recent_file` 段时 `SEG_TYPES.includes(base)` 为 false → 落到「未知段名/带模式 → 文本框」兜底分支（L204-207 注释「已知段名→下拉；未知段名/带模式→文本框（保往返不丢）」）——**显示成普通文本输入框而不是段名下拉**，功能无损（往返不丢）但观感/可编辑性差。

**修复（两处，commit 67c7f57）**：

```javascript
const SEG_TYPES=['system','rules','history','ltm','user_message','steps','recent_file','tail','hooks'];
```

- `recent_file` 插在 **steps 后、tail 前**——与引擎 `_DEFAULT_ASSEMBLY_PLAN` 的默认装配序一致（所见即所装）
- hint 文案同步补说明：「recent_file=改文件快照段(本轮)」

**生效**：Ctrl+F5 刷新 /agents 即生效（静态页 mtime 热更新，不依赖 /restart）。

### func 值下拉框：选项 = FUNC_REGISTRY 注册函数（2026-09-02，commit bab7dee）

**用户请求**：类型选 `func` 以后看不出有哪些注册的函数可选——值控件此前是自由文本框，得先知道函数名才能填。改成下拉框。

- **后端（src/server.py，api_agents_list）**：`GET /api/agents` 返回新增 `funcs` 字段 = `sorted(FUNC_REGISTRY.keys())`（`from agent_config import FUNC_REGISTRY`，兜底 `except → []`）——assembly 编辑器 func 下拉的选项源
- **前端（src/static/agents.html）**：列表加载时存 `window._asmFuncs = d.funcs || []`；`func` 行的值控件从文本框改 **select**——
  - 选项 = 函数名 + `()` 形态（`print_time()`、`load_models()`… 当前 8 个）
  - **当前值不在清单时插入首项保往返**（历史值/自定义值不丢）
- 效果：以后往 `FUNC_REGISTRY` 注册新函数，刷新 agents 列表下拉自动跟上（选项源每次 `GET /api/agents` 现取）

前端改动走 mtime 热更新，Ctrl+F5 强刷即用（不依赖 /restart）。

### func 下拉 tooltips：docstring 首行作 option title + runtime_env 澄清（2026-09-02，commit 63a886a）

**用户双问（同一轮）**：①「runtime_env() 是 spec/plan 这些东西吗？」②「func 选的时候能不能把各选择的函数 docstring 作为 tooltips 加上」。先答问题，再落地增强。

**runtime_env() 不是 spec/plan**：它是「运行时自我认知」函数（第 399 轮用户此前提案加的），产出 SYSTEM 注入文本——`agt-agent v0.22.x（pip 包；CLI agt / WebUI agt-web）。升级：pip install -U agt-agent 后 /restart 生效；随包播种资产刷新：/update-assets apply。GitHub: vgp7758/Agt`——让**其它 repo** 的 session 知道自己跑在 agt-agent 里、怎么升级（版本动态读 `src/__init__.py.__version__`，发版自动跟随）。**spec/plan 的注入走另一条路**（`_spec_provider` / `_plan_provider` 挂的 tail 块），与这个函数无关。

**tooltips 三层实现**：

- **后端（src/server.py，api_agents_list）**：`GET /api/agents` 新增 `func_docs` = `{name: docstring 首个非空行}`（截 160 字）——FUNC_REGISTRY 的 docstring 首句即用途摘要，全文多行不适 tooltip；无 docstring → 空串；`except → {}` 兜底
- **前端（src/static/agents.html）**：列表加载存 `window._asmFuncDocs = d.func_docs || {}`；func 下拉每个 `<option>` 加 `title` 属性（桌面端 hover 显示用途摘要）；「当前值不在清单插入首项保往返」逻辑不变
- 效果：8 个注册函数实测全显示 docstring 首行（load_models / runtime_env / load_agents / load_remote_instances…）；手机端无 hover 不显示但不影响选择

Ctrl+F5 刷新 /agents 即生效（静态页 mtime 热更新，不用 /restart）。

### ### runtime_env 输出扩容：追加【外部事件注入】指路（2026-09-19）

`_func_runtime_env()`（src/agent_config.py，`FUNC_REGISTRY` 的 `runtime_env`）输出在原有「包名/版本/升级方式/GitHub」之后**追加一段【外部事件注入】**：需要让脚本/服务/其它机器（或自己的后台任务）通过 HTTP 向本实例或队友推消息/文件时，见 `docs/external-injection.md`，并附**核心一句话**（`POST <实例地址>/api/callback` + header `X-Cb-Token` + JSON `{"text":…,"source":…}` → 进对方 inbox 唤醒一轮；推文件加 `X-Cb-Type: file`）。

用户提案原话：「当前其它实例并不清楚如何让脚本通过 api 向自己发送消息吧……在 Agent 自我认知模块引导模型去读那个文档」。**凡装配了 `runtime_env` 的 Agent（含子 Agent）重启后即自带这条认知**——这是「让模型自己知道框架能力」的标准姿势：文档放仓库 + 在自我认知函数里指路。

同轮还修掉 `api_callback` 硬编码 `~/.agt/settings.json` 导致 AGT_HOME 非默认环境下回调全被拒的 bug。详见 [外部事件注入](external-injection.md)。

## 声明目录化配套：persona 正文读写 + ACT_TYPES 增 image_feed + kill 整目录移除（2026-10-06）

desktop-operator 目录化（见[多 Agent 体系](../architecture/multi-agent.md)）同轮的管理页配套三件：

- **persona 正文读写走 file: 项**：`_read_persona_md`（src/server.py）从 assembly `file:` 项指向的 md 直读正文、剥 frontmatter（yml 存在时 md 是纯 persona 载体，不再带声明头）；路径基于 `server._workspace`，与 `_dump_agent_yml` 写盘同源——**读写对称**
- **ACT_TYPES 增 image_feed**（src/static/agents.html）：装配动作类型下拉可直接选「实时画面」项，值 = 画面服务 URL（如 `http://127.0.0.1:8765/frame`，详见 [image_feed](image-feed.md)）
- **kill_agent 删声明整目录移除**：目录形态（`<name>/`）删 yml 时连 md 人设 + tools/ 一起移除；平铺存量兜底只删单文件

## 编辑页保存目录化 + services 编辑字段（2026-10-06 · 二，commit 2c63133，用户实锤）

用户实锤两个洞——编辑 desktop-operator 后点保存：① 声明**仍落平铺** `.agent/agents/<name>.yml`（目录化重构 2cec328 只改了读侧/扫描侧，写侧 `_dump_agent_yml` 漏网）；② 页面没有 services 字段，`services:` 声明**一保存就丢**（PUT 按表单字段重建 yml）。

| 文件 | 改动 |
|---|---|
| src/server.py（`_dump_agent_yml`） | 写入路径改**目录形态** `<name>/<name>.yml + <name>.md`；file 项从「强制插首项」改**扫描原位替换**（首项 `seg:system`、file 在第二项的 desktop-operator 式 assembly 不再长出双 file 项）；POST create 判重同步认目录形态 |
| src/static/agents.html | persona 区下新增「依赖服务（services）」textarea——每行 `服务名: 命令`（`#` 注释/无冒号行忽略）；GET 行式回显 → PUT 解析回 `[{名: 命令}]` 列表写 yml，**保存不再丢声明** |

隔离冒烟五场景全绿：目录落盘 / file 原位无双插（首项仍 seg:system）/ services 行式解析 / image_feed 项保留 / persona 写入。commit 2c63133（site-packages 已同步），生效需 `/restart`。声明引擎侧语义见 [多 Agent 体系](../architecture/multi-agent.md)（目录形态后记二 + services 依赖声明）。

## README.md 不再列为伪 agent +「📖 目录说明」只读渲染入口（2026-10-06 · 三，commit e0d0060）

**用户补充实锤**：「还有那个 README.md 会显示在 /agents 页面里」——`.agent/agents/README.md` 是 [seed_dir_docs 播种](workspace-seeding.md)的目录说明文档（`src/dir_docs/agents.md`，无 frontmatter、非 agent 声明），但 `load_agents_index` 的 `*.md` 平铺扫描把它当成 name=README 的旧格式伪 agent 列进了管理页。

| 文件 | 改动 |
|---|---|
| src/agent_config.py（`load_agents_index`） | 扫描循环显式跳过 `README.md`——列表不再出现伪 agent，agent_prompt / kill_agent 的动态 enum 也随之干净；定性注释：目录说明文档不是 agent，走只读渲染入口 |
| src/server.py | 新端点 `GET /api/agents/readme-doc`：读 `.agent/agents/README.md` → `python-markdown` 渲染（tables + fenced_code 扩展，表格/代码块都出）；**注册在 `/{name}` 路由之前**——防路径参数把固定路由吞掉 |
| src/static/agents.html | 按钮区加「📖 目录说明」（⟲ 刷新旁）→ `showReadme()`：覆盖式只读面板（fixed inset:0）+ 渲染 HTML 直插 + 暗色代码块样式 + `← 返回`；**不走编辑器**——编辑器只属于真 agent |

commit `e0d0060`，site-packages 已同步，`/restart` 后生效。播种侧闭环见 [workspace 播种](workspace-seeding.md)；声明扫描语义见 [多 Agent 体系](../architecture/multi-agent.md)。

## `_func_runtime_env` → `_runtime_form`：运行形态自我认知（2026-09-19 · 二，v0.29.5）

**用户提案（同日二轮）**：「环境信息里是不是也应该让它自己知道，比如『当前启动了一个服务在 localhost:8000，外界是通过这个服务与自己交互的』」。

`_func_runtime_env()` 重写为 `_runtime_form()`（src/agent_config.py，87 行；`/restart` 生效），`{func:runtime_env()}` 输出从「包名/版本/升级/GitHub + 外部事件注入指路」升级为**运行形态五维自我认知**：

- **交互形态 + 服务地址**：CLI / WebUI（`import server` 读 `_server` + `remote_tools` 拼服务 URL——`http://localhost:{port}` 或容器公网入口）
- **消息桥接**：被 daemon（OKX A2A 等）转发 → 回复要走回执协议
- **数据目录**：workspace / 数据根
- **外部事件注入指路**（上节追加的段）保留其中

**直接影响行为**：网页气泡场景渲染友好（markdown/文件引用控件）、终端场景纯文本紧凑；知道被桥接才知道回执。**内容启动后恒定**（服务地址端口启动即定）——缓存前缀友好，不引入轮内字节变化。详见 [运行形态自我认知](runtime-form.md)。

### FUNC_REGISTRY 扩容 8→13：实例状态函数 + 运行时挂点（2026-09-02，commit c7a9339）

**用户报**：「func 后面的下拉框里没看到 _spec_content/spec_steps/plan_content/plan_steps/bg_services 等等这些函数可选」——**不是没显示，而是 FUNC_REGISTRY 里根本没有**。架构卡点：FUNC_REGISTRY 是**模块级无实例函数**，而 spec/plan/后台服务的数据在 **Agent 实例**上——此前只有 load_models 这类纯配置函数能做。

**解法：运行时挂点（`_RUNTIME_AGENT`）**——agent_config 模块级挂点 + `set_runtime_agent()`；主 Agent 构造时自挂（**`agent_id == "_main_"` 才挂，子 Agent 构造不覆盖主挂点**，src/agent.py）；FUNC_REGISTRY 函数经挂点取数。无引擎场景（外置脚本独立跑）无挂点 → 函数返回空 → 装配内插空判不炸。

**新增 5 函数**：

| func | 产出（下拉可选，hover 有 tooltip） |
|---|---|
| `spec_content()` | 【施工方案 spec】s_xxx · 标题（待批阅）· 设计概述 |
| `spec_steps()` | 施工步骤：[create] file @ anchor — rationale + 批阅态提示行 |
| `plan_content()` | 【当前计划】p_xxx · 标题 · 设计（**全部步骤完成后仅一行标题**，见下「后补二」） |
| `plan_steps()` | 进度：✅/▶/☐ 步骤清单 + 推进提示（完成态返回空串，段不注入） |
| `bg_services()` | 【后台服务状态】服务名 pid 运行时长（= tail 服务部分） |

细节：spec **approved 态返回空**（已生成 plan，交给 plan_* 接管，防双重注入，与 `_format_spec_block` 同语义）；docstring 首行 tooltip 自动跟上（上一轮机制，无需另配）。

**顺手修的真 bug：`get_team_profiles()` 此前恒空**——实现 `from multiagent import format_team` 永远 ImportError（`format_team` 是 `AgentRegistry` 的方法，multiagent **没有模块级函数**），异常被吞 → 改走挂点 `registry.format_team(exclude_id=主agent_id)`，现在能正常产出团队看板。

**用法**：编辑 main.yml（或任何子 Agent 声明）的 assembly，类型选 func → 下拉 13 个选项 + hover 看用途。示例把 tail 段拆开装配：

```yaml
assembly:
  - user_message
  - steps
  - func: print_time()
  - func: bg_services()
  - func: spec_content()     # 内容与步骤分开装配
  - func: spec_steps()
  - func: get_team_profiles()
```

`/restart` 生效（挂点启动时挂）。

#### 后补：get_team_profiles viewer_id 视角机制（2026-09-02）

c7a9339 的「顺手修真 bug」（get_team_profiles 改走挂点）在**同日晚间**再演进一层（与贬值六 Agent 巡检同批）：

- `resolve_assembly_func(name, viewer_id="")`（src/agent_config.py）：**签名探测式传参**——`viewer_id` 在函数签名里才传；func 求值所属的 agent 由 src/session.py 的 `_asm_agent_id` 转发
- `get_team_profiles(viewer_id)`：exclude **看者自己**（此前挂点版本恒 `exclude_id=主agent_id`）——子 Agent 装配看板时不再 exclude 主 Agent，能看到主 Agent 忙闲 + 队友 + 各自 recap；缺省（text 内插等无所属场景）= 挂点主 Agent
- viewer_id 无签名参数的函数（runtime_env / print_time 等）走原路径，不受影响

自检口径：子 Agent 声明的 assembly 尾部统一有 `- func: get_team_profiles()`（本 repo 六 Agent + 8000 实例七 Agent，补记见 [team-tools · 补记四/五](team-tools.md)）。**跨版本兼容（8000 跨实例巡检实证，2026-09-02）**：func 项在旧版本 agt（FUNC_REGISTRY 无该函数）上求值 → 白名单查不到 → 返回空 → func 段自动跳过——**安全失败方向是变空而非报错**，跨实例手工装配 func 项无风险；对方升级后自动生效。

#### 后补二：plan funcs 完成态瘦身——design 全文 → 一行标题（2026-09-13，commit f8fb2b9，用户裁定）

**现场**：用户贴出的消息本身就是问题实锤——append-not-replace 的 plan（p_244505d9）已 5/5 全部完成，投影里 `plan_content()` 仍把整个 design（含实测表格）全文注入。完成态每步注入 design 全文是**纯浪费**：步骤做完细节早已消化，仅需「有 plan 挂着、可 exit_plan 收尾」的可见性。用户裁定：「完成后只留一行标题」。

**改动**（`_func_plan_content`，src/agent_config.py；docstring 同步写明语义）：

| plan 状态 | `plan_content()` | `plan_steps()` |
|---|---|---|
| 进行中（有未完成步骤） | 全文（design + 步骤清单）——施工期需要细节，不变 | 全文 |
| **全部完成** | **一行**：`【当前计划】p_xx · 标题（已完成 n/n 步——细节已消化；确认收尾可 exit_plan 退出）` | **空串**（段不注入） |
| 无活动计划 | 空 | 空 |

实测完成态从全文级压到 **74 字**；进行态回归不变。spec 侧无对应问题——`spec_content()` 在 approved 态本来就返回空（由 plan 接管）。

**顺手收尾**：p_244505d9 确已全部完成，当场 `exit_plan` 退出——此后投影里该注入块整个消失（连 74 字都不出）。plan 注入的完整生命周期：create_plan（施工期全文注入）→ 全部完成（一行标题可见性）→ exit_plan（归零）。

**生效**：改的是 `agent_config.py` 函数实现——main.yml 热重载覆盖不到代码层，需 `/restart` 生效。

### 动作项 pose 下拉：并入正文 / 注入思考链（2026-09-03，commit 24597f3 · 粒度演进）

**背景（用户 2026-09-03 复盘）**：「我又想了想，我们把 steps 后面的下拉框（附加在正文尾部/注入思考链）改成在后面的各段分别通过下拉框选择吧」——dd5b0b4 把注入姿势做成 steps 行一个下拉（单点全局管 steps 后所有段），本轮**粒度下放**：撤销 steps 段专用模式下拉，改为 steps 之后**每个动作项各自选注入姿势**。

- **动作项 pose 下拉**（非 seg 行——text/file/dir/cmd/workflow/tool/func 各自一个）：
  - `并入正文(reminder)`（默认）= `<system-reminder>` 包裹并入末条 content（区3 三区 merge 语义）
  - `注入思考链(reasoning)` = 并入末条 assistant 的 `reasoning_content` 前缀——steps 后的项想当环境状态给模型思考看就选它
  - `onchange="asmData[i].mode=this.value;renderAsm()"`——选择即写入；rowToItem 动作项把 mode 写回 `mode: xxx`（往返不丢）
- **steps 段自身不再有模式下拉**（`steps=reasoning` 段级声明引擎仍兼容——`tail_mode` 语义降为「未标 pose 项的整体默认」，可经 yml 手写/段名带模式文本往返）；history 段 mode 文本框保留（tiered 自由文本）
- hint 文案同步：「每个动作项可选注入姿势：并入正文(reminder)=&lt;system-reminder&gt;包裹并入末条 content（默认）/ 注入思考链(reasoning)=作为末条 assistant 的 reasoning_content 前缀」

引擎双桶语义（reasoning_merge_text / tail_merge_text 分桶合批、s0 回退）与 mock 验证形态见 [context-engine · 粒度演进](../architecture/context-engine.md)。`/restart` 后生效（agents.html 随启动载入内存）。

## v2.1 声明格式（用户设计）

```
.agent/agents/<name>.yml      # 纯配置：name/description/model/tools/assembly/hooks…
  assembly:
    - {file: .agent/agents/<name>.md}    # 首项固定引用 persona md
    - system
    - …
.agent/agents/<name>.md       # persona 正文（纯文本，读时剥 frontmatter）
```

三个设计点：

1. **改 md 即时生效**：file: 项每轮投影重读——任何编辑器改 persona md，下次派活即生效，不用碰 YAML 缩进/转义，也不用重建 Agent
2. **yml 不臃肿**：persona 长文本不挤进 yml，配置保持纯结构可读
3. **与旧格式同名不冲突**：加载 .yml 优先；yml 存在时同名 .md 被**声明扫描跳过**（就地转职 persona 载体，不会形成双声明）

写盘（`_dump_agent_yml`）：编辑器提交的 assembly 首项**统一转 file: 引用**（读侧仍兼容 text: 内联）；**不删同名 .md**——旧保存逻辑为防旧格式声明遮蔽而删，现在它是 persona 载体，删了丢内容。

## 顺带修掉：_asm_evaluate 两个既有 bug（session.py）

从未有声明用过 `file:` 项，所以 bug 从未暴露——v2.1 首次使用即触发：

1. **file/dir 项读错键**：旧代码只读 `item["path"]`，而解析产物把值存在同名键下（`{file: path}` → `item["file"]`）→ 恒空路径**静默跳过**。修为 `item.get("path") or item.get("file") or item.get("dir")`（path 键兼容手写清单）
2. **路径基准 + 沙箱**：从 `real_tools.WORKSPACE` 相对解析改为 `session.workspace`（子 Agent 复活/临时目录场景与全局 WORKSPACE 可能不同）+ resolve 后 `relative_to(workspace)` 越界拒绝

另：assembly `timing: once` 缓存 key 拼全键（kind/path/file/dir/cmd/name/text）——file/dir 项纳入 once 去重。

## 列表"装配零段"修复 + 5 个子 Agent 声明规范化（2026-08，commit f177674）

### 装配零段：被静默吞掉的 str/Path bug

用户报告：/agents 列表里**所有子 Agent 装配 0 段、hooks 空**——根因不在声明，在 list 端点读侧：

```
load_agents_index 返回的 path 是 str（".agent/agents/coder.yml"）
  → api_agents_list 调 load_agent_yml(it["path"])
  → load_agent_yml 内 path.read_text()——str 没有该方法 → AttributeError
  → except Exception: pass 静默吞掉 → meta 恒空 → assembly_count=0 / hooks=[]
```

一行修复：`load_agent_yml(Path(it["path"]))`。**测试盲区**：此前验证用的临时 workspace 里没有子 Agent——列表的子 Agent 分支从未真正跑过，`_main_` 置顶分支掩盖了它。

### 声明规范化：5 个子 Agent 全部转正（所见即所装）

修完 bug 暴露出第二个问题：各子 Agent 装配项数不一（coder 管理页只显示 1 个 text）、recap_gen 钩子看不见。逐项规范化：

| Agent | 规范化后 assembly（f177674 时点） | hooks |
|------|------|------|
| coder / explorer / reviewer / vision | `file(persona.md) + user_message + steps` | `turn_end: recap_gen\|async` |
| wiki-updater | `file + tool:wiki_tree() + user_message + steps` | 同上 |

- **recap_gen 显式声明**：此前 recap 挂 turn_end 是 `agent_prompt` 派活时的**运行时注入默认**（yml 未声明 hooks → 注入），yml 里没有 → 管理页看不见。现在显式写进声明；注入逻辑幂等（已有即跳过），不会双跑
- **assembly 显式化**：coder 系列此前裸 `[text]`，靠引擎**必装段自动补插**兜底——编辑器只见 1 项，实际投影跑 3 段。现在必装段显式入清单，**所见即所装**
- **vision 死 system 段删除**：yml 无正文，渲染恒空
- persona 全部拆独立 .md（v2.1 格式）；原文件备份 `tools/_agents_backup/`（未提交）
- 生效语义：`/restart` 后新进程的派活直接消费新声明；persona md 每轮投影重读，之后单独改 md 即时生效

**后续追加：`history|optional`（2026-08，commit 1e3b206）**——`|optional` 尾标从纯文档性注释变为**真语义**（默认不装配，`agent_prompt assembly="history=on"` 按需打开；主 Agent SYSTEM 有 `[可选装配: …]` 提示行）。coder / explorer / reviewer / vision 四个的 assembly 在 file 与 user_message 之间插入 `history|optional`（列表 asm=3 → 4）；wiki-updater 不加（一次性摘要任务无记忆需求）。四处改动（解析/投影/覆盖/agents_summary 提示）见 [multi-agent · assembly DSL](../architecture/multi-agent.md#assembly-dsl上下文装配配方)。

## 回退链表单 + 钩子行布局修复（2026-08，commit a667da4）

### 回退链表单：声明级 fallback 此前只能手写 yml

引擎侧 `_parse_agent_fallback`（src/multiagent.py）早已支持**三形态声明**——`"a,b"` 逗号串 / list / `{chain, policy}`——并在 agent_prompt 的**新建/复活/reuse 三条路径**消费；但管理页一直没有入口（"回退链怎么设置的？"此前答案：手写 yml）。本次补齐，与工具选择同款 chips 交互（用户提案）：

```
基本信息组新增：
  回退链 [glm, deepseek-chat, qwen    ] [策略:跟随全局 ▾]
  ○glm ○glm-official-1 ○deepseek ○qwen …   ← 模型 chips（点击顺序=链序）
```

- **chips 交互**（`renderFbChips` / `toggleFb`，agents.html）：点模型 chip 增删，点击顺序即链序；手填逗号串同样有效
- **留空 = 继承全局 settings**（fallback_chain / fallback_policy）——保存不写 `fallback` 键；「显式关回退」（区别于继承全局）仍走手写 yml 空串，管理页不做这个语义（表单留空表达"跟随"更自然）
- **`_main_` 主 Agent 同样支持**（编辑视图同款回退链区；留空保存 = 删 fallback 键继承全局）
- 生效语义与其它声明字段一致：**改链后 reuse 实例下一任务即生效**；页面本身 `/restart` 后可见（HTML 启动时载入内存）

读写两侧（server.py）：

| 函数 | 职责 |
|---|---|
| `_fb_of(meta)` | 读侧归一：三形态 → `(chain 逗号串, policy)`；未声明 → `('', '')` |
| `_fb_yaml_value(body)` | 写侧：非空才产出 yml 值（list / `{chain,policy}`，与 `_parse_agent_fallback` 读形态对齐）；空 → None 不写键 |

引擎侧解析与消费详见 [multi-agent · 声明级回退链](../architecture/multi-agent.md)；全局链配置见 [配置体系](../guides/config-and-models.md)。

### 作用域变更：表单链 = react 专用 + 复活路径双补（2026-09-15）

**作用域变更（2026-09-15 用户裁定）**：管理页的「回退链」表单编辑的是 **react 主调用专用链**——保存后只影响该 Agent 的 react 调用（`Agent._react_chain` → `chat(_chain=…)`）；**留空保存 = 删 fallback 键 = react 无回退**（此前语义是「继承全局 settings 链」，现已不适用）。非 react 调用（工作流 LLM/llm_call、补全、utility 短调用）走设置页的实例链，与此表单互不影响。详见 [multi-agent · 回退链职责分离](../architecture/multi-agent.md#回退链职责分离react-只认-yml-声明设置页链只管非-react2026-09-15用户裁定)。

**复活路径补注（2026-09-15）**：`_revive_subagent` 此前只设 `current_turn_only`，漏了 `set_fallback` / `_declared_fallback`——复活实例带着构造时从 settings 继承的链跑（「重启后子 Agent 回退链不对」的根因）。现读声明后**双补**（实例链 + react 链），见 src/multiagent.py L715-720。

### 默认值再改判：留空 = default 场景链（2026-11-27，用户裁定）

**用户裁定（2026-11-27）**：「所有调用场景 fallback 默认都按照 default 处理，如果选了就用选的」。管理页回退链表单的三态语义随之更新：

| 表单状态 | 落盘 | react 链 | 非 react 实例链 |
|---|---|---|---|
| 选了模型 chips | 写 `fallback:` | 声明的链（最高优先，**不变**） | 声明的链 |
| 留空保存 | 删键 | **default 场景链**（2026-09-15 ~ 11-26 为「无回退」，2026-08 为「继承全局 settings」） | default 场景链 |
| 「显式关回退」（手写 yml `fallback: ""`，表单不做这个语义） | 空串 | **无回退**（`_chain=[]`，隔离语义不变） | 空链 |

- 留空的 react 链**每轮现算**（`Agent._react_chain`）——设置页改 default 场景行后下一轮生效，**不必回本页重存**
- 上节「留空保存 = 删 fallback 键 = react 无回退」自此过时
- 实现、验证与排障口径见 [multi-agent · 回退链默认按 default 场景链处理](../architecture/multi-agent.md#回退链默认按-default-场景链处理选了就用选的2026-11-27用户裁定)

### 钩子行布局：async/× 不再被挤下一行

用户观察："async 复选框和 ✕ 可以和位置选择/类型选择两个下拉框放在一排"——本该如此，根因是全局 `input[type=text]{width:100%}` 把值输入框撑满整行。一行 CSS 修复（agents.html）：

```css
.hkrow .val{flex:1 1 120px;width:auto;min-width:110px}
```

现在 `位置下拉 | 类型下拉 | 值输入(flex 自适应) | async | ×` 同一排。

## 验证

- v2.1 round-trip 6/6（list/get/save/create/delete 全通）；端到端：persona md 真实读进投影（`[assembly:file ...]` 标签 / `/context` 出现 `asm:file` 段）；越界路径拒绝（沙箱生效）
- `_main_` 纳入后 6/6：含 PUT 保留 custom_field（未识别字段不丢）、不误写 .md、子 Agent round-trip 不受影响
- f177674：列表 `_main_ asm=17 | coder/explorer/reviewer/vision asm=3 | wiki-updater asm=4`，hooks 全部 `[turn_end]`；GET 逐项核对（file 首项 / persona 读回 / hooks / wiki-updater 的 tool 项）全部正确（1e3b206 后 coder 系 asm=4）
- 1e3b206：optional 语义端到端 5/5（opt 解析 / 默认投影跳过历史 / `history=on` 历史进投影 / `=off` 移除 / summary 提示注入）
- a667da4：回退链写读往返三态（声明链 → 表单回显+chips 选中 / 留空保存不写键=继承全局 / `_main_` 留空=删键）；hidden 三态往返见 [workflow-hooks](../architecture/workflow-hooks.md)

## 注意事项

- **生效语义不同**：子 Agent 保存 → 新派活即生效（reuse 实例下一任务）；`_main_` 保存 → **2026-09-07 起 main.yml mtime 热重载、当轮生效**（此前需 `/restart`，主 Agent 启动时装配；见 [multi-agent · main.yml 热重载](../architecture/multi-agent.md)）
- 迁移存量声明的最短路径：管理页打开 → 保存一次 → 自动 v2.1；之后 persona 直接改 md 即时生效
- **`except Exception: pass` 的代价**（f177674 教训）：api_agents_list 的兜底 except 把 str/Path 的 AttributeError 吞成"恒空 meta"，表象指向声明而根因在读侧——宽 except 只配 debug 日志；且验证必须覆盖"列表里真有子 Agent"的分支（临时 workspace 无子 Agent 时该分支从未执行，`_main_` 分支掩盖了它）
- 主 Agent assembly 的具体项数/内容随 main.yml 演进变化，上表是 2026-08 快照；结构性事实（text/动作交错 + 尾部 seg 段）是稳定的
- assembly DSL 完整语义（段级 + 项级 + 必装段自动补插 + **`|optional` 真语义**）见 [multi-agent · assembly DSL](../architecture/multi-agent.md#assembly-dsl上下文装配配方)
- 模型/回退链字段语义（models.json 档案）见 [配置体系](../guides/config-and-models.md)

## 相关页面

- [multi-agent](../architecture/multi-agent.md)——声明与生命周期（两种格式）、assembly DSL（含 optional 真语义）、主 Agent 配方、recap_gen 挂钩两代来源
- [config-and-models](../guides/config-and-models.md)——模型/回退链配置
- [bubble-interaction](bubble-interaction.md)——answer 多 Agent 分页（子 Agent 输出的前端展示侧）
