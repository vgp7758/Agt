# 配置体系与模型调优

> ~/.agt/models.json + ~/.agt/settings.json。改配置的命令：/config（CLI/WebUI 设置页）。

## models.json（provider 档案）

```jsonc
{
  "glm-utility": {
    "base_url": "https://open.bigmodel.cn/api/coding/paas/v4",
    "api_token": "独立key",              // 或数组=["k1","k2"] 多号轮换
    "model": "glm-5.3",                  // 必须与 /v1/models 返回的 id 完全一致（含大小写/后缀！）
    "thinking": "low",                   // 三态（2026-08-31）：false=不发参数 / true=开关型思考模型发 enable_thinking（Qwen/ModelScope 类）/ "low"|"medium"|"high"|"max"=GLM 始终思考模型发 thinking={type:档位}——enable_thinking 对它 400 code 1210，详见下方「thinking 三态」节
    "vision": false,                     // 多模态能力（投影时 <img> 转 image_url）
    "max_effective_context_window": 60000, // 配了才启用分档投影；触发线=本值（顶窗才毕业折叠，commit 304bc16）
    "fold_target_ratio": 0.75,           // 保留水位占窗口比例（clamp 0.5~0.99；缺省 0.75，GLM 默认即可）——只决定触发后压到多低，不是触发阈值；DeepSeek（miss≈hit 60x）配低如 0.5：触发后压得狠、下次顶窗间隔长，小步升档（断尾部小）即可消化、少大折叠（断头部大）
    "panic_context_window": null,        // 保命阀阈值（2026-11-10 起 per-provider；未填=卡片窗口×2 默认）——轮内投影超此线才应急折叠；消费链 settings 显式 > 卡片 > 卡片窗口×2，见下方专节
    "detail_step": 0,                    // 组间步距衰减字数（clamp 0~200；未填默认 0=不衰减——全局 settings 的 detail_step 字段已删 2026-09-15，只认模型卡片）——0=不衰减：渲染字节永不回缩、前缀缓存打满
    "requires_reasoning_in_history": false, // DeepSeek 思考模型=true：自动补历史 reasoning_content 占位防 400
    "token_rotate": true                 // 多token成功后预旋转；GLM等cache按token隔离的直连条目配false
  }
}
```

优先级：models.json > 项目根 models.py（gitignored，向后兼容）。

> `fold_target_ratio`/`detail_step` 是 per-provider 缓存经济学参数（用户提案 2026-08-30，commit 27fea56；触发语义修正 commit 304bc16）：GLM miss≈hit 4x 用默认 0.75 即可，DeepSeek ~60x 推荐三件套 `0.5 + 0 + token_rotate:false`（**低 ratio**=触发后压得狠、涨回窗口需 (1−ratio)×win、顶窗间隔长→折叠事件少——升档断尾部小、折叠断头部大，方向见 [方向澄清](../architecture/context-engine.md#方向澄清为什么-deepseek-配低-ratio-才对升档断尾部小折叠断头部大2026-08)）。机制见 [context-engine · per-provider 缓存经济学参数](../architecture/context-engine.md#per-provider-缓存经济学参数fold_target_ratio--detail_step2026-08-30commit-27fea56用户提案)、触发线/保留线区分见 [触发线修复](../architecture/context-engine.md#触发线修复win-才是触发线winratio-是保留水位2026-08-30commit-304bc16)。**第三件 per-provider 参数 `panic_context_window`（2026-11-10，commit 56ce04f）**见下方专节——通常**不用填**：默认即卡片窗口×2 的缓存最优形态。

### panic_context_window：保命阀阈值 per-provider 化——三层链（2026-11-10，用户裁定，commit 56ce04f）

**用户请求（2026-11-10）**：「我们现在的保命窗口panic是配置给全局的，不过我想跟着模型卡片走吧，默认可以是该模型卡片max_effective_context_window的两倍」。

**消费链（`Session.panic_window` property，src/session.py）**——三层取值：

| 优先级 | 来源 | 说明 |
|---|---|---|
| ① | settings.json `panic_context_window`（>0） | 全局显式覆盖（旧单源键保留，向后兼容）；设 0/删键=交给卡片链 |
| ② | 模型卡片 `panic_context_window`（>0） | per-provider 显式 |
| ③ | **卡片 `max_effective_context_window` × 2** | **默认**——分档窗口常设总窗 ~50%，×2 ≈ 总窗：`75%×win ~ panic` 之间纯追加零调整，轮内缓存最优区最大化 |

窗口未配（分档禁用）→ 0 = 保命阀不参与。

- **通常不用配**：卡片未填即最优默认（③）；只有个别模型想单独收紧/放宽才在它的卡片里填 ②
- **解析容错**（src/llm_client.py `profile_panic_window`）：卡片值 `0 / 负数 / '' / 非法串 / None` 一律视为未配（回落默认）；数字串安全转 int
- **UI**：模型卡片编辑区新增「保命线(空=窗口×2)」输入框；设置页 tooltip 同步（`0=三层链默认；设值=全局显式覆盖所有模型`）
- **观测**：`/config` 新增 `panic_context_window_effective`——实际生效值+来源（如 `800,000（卡片窗口×2）`）；`/context` 保命线与 proj_stats 旁车 `panic` 字段均改读实际生效值
- **生效**：动态读 llm 属性（非 session 快照）——切模型/卡片热改自动跟随，零同步点；改的是引擎层，`/restart` 生效（commit `56ce04f`）

机制与设计动机详见 [context-engine · 保命阀三层链](../architecture/context-engine.md)。

## 预设 provider 模板：models.preset.json 播种 + onboarding（2026-09-01，spec s_d4241d58，commit 7b8f156）

**用户提案（2026-09-01）**：新用户打开 WebUI 模型下拉框是空的——模型卡片有它的好处，但 provider 和用户都希望下拉框**开箱就有模型可选**。落地为**随包播种预设 provider**：`src/assets/models.preset.json`（4 provider × 9 模型），运行时只读合并进下拉视图，选中占位条目走 onboarding 弹窗引导申请 key 并落地用户配置。

**预设内容**（spec s_d4241d58）：modelscope（🎁 **free trial**——多数开源模型每日免费额度）/ zhipu 🔑 / deepseek-official 🔑 / siliconflow 🔑——各家带 `register_url`（申请页链接）+ `desc` + 模型参数（thinking/vision/desc 等，**模型级参数保持可配置**，落地时随条目写入）。

**api_tokens 占位语义**（预设条目专用，占位 token 永不真正使用）：

| 占位值 | 含义 | 前端行为 |
|---|---|---|
| `"free trial"` | 该 provider 有免费 token 额度 | 🎁 引导「领取免费额度」+ 输入 token |
| `"require an key"` | 须申请 key | 🔑 引导「打开申请页面」+ 输入 token |

**三条链路**（config.py + server.py + index.html，commit 7b8f156）：

| 层 | 内容 |
|---|---|
| config.py | `preset_models_view()` 合并视图（**用户已配置同名条目不在 preset 重复——用户优先**）+ `preset_entry()`（onboarding 拼 profile）——preset 只读，**不写用户 models.json** |
| server.py | `GET /api/models` 响应带 preset 字段；WS 连接/重连 system 消息带 preset（前端一次拿全）；**`POST /api/models/onboard`**：body `{name, api_keys}`（逗号分隔多 key，含中文逗号兼容）→ 预设参数 + 用户 token → 完整条目写 models.json（写生效份 + reload + 实例层热应用）→ 前端刷新下拉即可切换 |
| index.html | 模型下拉**分组渲染**：`✅ 已配置` optgroup + 预设 provider 分组（🎁/🔑 徽标）；选中 `preset::` 条目 → onboarding modal（provider 说明 + 「🌐 打开申请页面」新标签 + **多 key 输入**（数组保留多 key 配置能力））→ 落地后自动切换并刷新下拉 |

**中立性保留**：预设只是「开箱可选」——用户手动改 json 加自有 provider 的路径完全不变（`models.json` 条目永远优先于预设；想加预设外的 provider 就手动编辑 models.json）。

**生效方式**：后端新端点需 `/restart`；前端下拉 Ctrl+F5。

### onboarding 弹窗不可见真根因：modal-overlay 默认 display:none（2026-09-02，commit 5a30aa8）

**上节「看不到 UI 是浏览器缓存」的结论是误判——用户复查两次指出截图里没有弹窗，质疑完全正确，真根因在代码层**：

`.modal-overlay` 的 CSS 默认 `display:none`——settingsModal 用它时靠 JS 显式置 `flex` 才可见；`showPresetOnboard` 只做了 `document.body.appendChild(ov)`，没设 display → **DOM 在但视觉隐藏**（截图里没有弹窗正是此因）。

**误判链复盘**：night_tasks #2 的 playwright 验证只查了「DOM 存在」，没查 `getComputedStyle` 的实际 display 值——**DOM 存在 ≠ 视觉可见**。用户两次指出截图里没有弹窗，都被验证方法漏洞误读为「缓存」。

**修复一行**（src/static/index.html）：

```js
document.body.appendChild(ov);
ov.style.display = 'flex';   // .modal-overlay 的 CSS 默认 display:none——必须显式置 flex（settingsModal 同款），否则弹窗不可见
```

**复验（视觉级，playwright）**：display:flex / z-index:100 / 全屏遮罩（1440×769）/ token 输入框可见，截图 `onboard_modal_fixed_visible.png`。**Ctrl+F5 强刷即见**。

**教训**：弹窗类「看不到」排障顺序——① 先查 CSS 默认 display + JS 是否显式设置（`getComputedStyle`）→ ② 再怀疑浏览器缓存（Ctrl+F5）。「先强刷排除缓存」只解决浏览器层，代码层根因（display 未置）强刷无用；验证弹窗可见性必须查视觉状态（computed style），不能只查 DOM 存在性。

### provider 一句话简介（选择理由）：preset 增 icon+brief，onboarding/下拉/README 三处消费（2026-09-02，commit 620fd3d）

**用户请求**：「工具还需要一句话简介（面向用户的，给他一个选择使用这个工具的理由）」——主 Agent 收到澄清后**主落点在 Provider 目录**（选 key 时回答「为什么选这家」）；工具侧简介的真缺口（卡片行从无数据）作为顺手修复，见 [tool-form · Tool.brief 三级优先](../features/tool-form.md#工具卡片简介补齐toolbrief-三级优先--tool_briefspy-集中字典2026-09-02commit-620fd3d)。语义分工：`desc`=这是什么（详情小字）；`brief`=为什么选它（一句话选择理由，给挑 provider 的人类用户）。

**preset schema 扩展**（src/assets/models.preset.json）：每家 provider 新增两键——`icon`（emoji 徽标）+ `brief`（一句话选择理由）。当前五家：

| provider | icon | brief |
|---|---|---|
| modelscope | 🎁 | 开源模型每日免费额度，零成本起步首选 |
| z.ai | ⚡ | GLM 官方直连、国内低延迟，新户送额度 |
| deepseek-official | 🐋 | V4 官方 API：价格厚道，缓存命中折扣极深 |
| siliconflow | 🌊 | 一把 key 用遍各家开源模型，注册即送额度 |
| orcarouter | 🧭 | 一把 key 零加价路由 11 家前沿模型（含免费池） |

**数据链**：models.preset.json 只读合并 → config.py 视图输出 `provider_icon / provider_brief / provider_desc`（+ 既有模型级 `model_desc`）→ index.html 一次拿全渲染。

**三处消费**（选 key 的时刻正好看见选它的理由）：

| 消费点 | 呈现 |
|---|---|
| Onboarding 弹窗 | 头部改为 **provider 横幅**（index.html `showPresetOnboard`）：大 emoji icon + provider 名 + **brief 紫色醒目** + desc 小字详情 |
| 模型下拉框 | 预设 provider 分组 optgroup 名：`✨ 🎁 modelscope — 开源模型每日免费额度…`；option 悬停 title = brief + model_desc（option 无富文本，title 兜底） |
| README（PyPI） | 「配置模型」章节 provider 一览表——装完包一眼知道选哪家起步 |

**生效**：后端 /restart + 前端 Ctrl+F5；README 已进 git，下次发版随包上线。

### flatkey 聚合中转入库：77 模型全量实测与短超时误判补录（2026-09，run_python 后台长测）

**背景**：用户在 preset 新增第 6 家 provider **flatkey**（聚合中转——一把 key 全家桶：claude / deepseek / gemini / glm / gpt / kimi / qwen / minimax / gemma / macaron 十大家族，免各家分别充值），主 Agent 负责**全量实测入库**：首批快测连通入库 + run_python 后台长测补录 3 个，合计 **77 个对话模型**全部实测连通，条目 `fk-*` 带 `desc`（家族定位 + 响应速度提示）与 `thinking` 参数。

**核心教训：短超时快测会误杀「慢但可用」的中转模型**：

- 首批探测用 20~45s 超时 → glm-5.3 / gpt-5.6-terra / gpt-6-astra 被判「超时不可用」；
- 改用 **run_python 后台任务（150s 长超时）重测** → 三个全部连通：glm-5.3 实际 21.7s（中转首 token ~20s 属正常水位）、gpt-5.6-terra 8.2s（快测时偶发拥堵）、gpt-6-astra 35.6s（慢但通）；
- **方法论**：聚合中转端点的首 token 延迟天然高于官方直连（排队/路由），探测可用性必须留足长尾余量——判「不可用」前先用后台长测区分「是死是慢」。

**补录 3 条**（desc 带速度标注，供人类用户选型）：

| 条目 | model | 长测 | desc 要点 |
|---|---|---|---|
| fk-glm-5.3 | glm-5.3 | ✅ 21.7s | GLM-5.3 智谱旗舰，中转首 token 较慢 ~20s |
| fk-gpt-5.6-terra | gpt-5.6-terra | ✅ 8.2s | GPT-5.6 Terra，OpenAI 旗舰 |
| fk-gpt-6-astra | gpt-6-astra | ✅ 35.6s | GPT-6 Astra，OpenAI 最新旗舰，响应较慢 |

**确认排除清单**（避免死条目入库）：

| model | 排除原因 |
|---|---|
| glm-5 | 150s 长测仍超时——确认不可用 |
| claude-opus-5 | 仅流式可通（非流式空 choices）——agt 主调用非流式，不可用 |
| claude-sonnet-4-6 | Unknown——端点不存在该模型 |

**定位与生效**：官方直连（z.ai / deepseek-official 等）仍是主力更优解（响应快），flatkey 的价值在**一把 key 全家桶**；preset 只读合并视图，`/restart` 后 WebUI 模型下拉框即见 flatkey 全系列（用户选中走 onboarding 落地自身 key）。

### onboarding 级联落地：同 provider 一把 key 全家桶自动配置（2026-09-05，用户提案，commit fa69b83）

**用户报告（2026-09-05）**：preset 的 `configured` 判定是**逐条目**的（`base_url+model` 命中才算已配置）——给 flatkey 任一模型（如 fk-ds-v4-flash）填了 key 只落地那一个条目，其余 76 个模型在 models.json 无对应条目，选中仍弹 onboarding 要 key 窗口。对聚合网关这个体验完全错误：**一把 key 本来就全家桶通用**。

**级联落地**（commit fa69b83，用户提案「自动创建一个模型卡片把 key 拷贝好」）：

| 层 | 内容 |
|---|---|
| server.py `POST /api/models/onboard` | 落地目标条目后**遍历同 provider 全部未配置的预设条目**，用同一 key 一并创建完整卡片（thinking/desc/vision 等参数逐条保留）；已配置条目跳过（不覆盖手动调过的参数）、其它 provider 不动；响应带 `cascade` 清单（本次落地了哪些模型） |
| index.html 弹窗 | 新增提示：`💡 同一 provider 一把 key 通用——保存后将自动用此 key 一并配置该 provider 其余 N 个模型`（`sameProv` 按 provider 实时计数，N>1 才显示） |
| index.html toast | 保存成功按 cascade 数量分流：`✅ 已配置 4 个「flatkey」模型（含 …），切换中…` vs 单条目 `✅ 「…」已配置，切换中…` |

**效果**：给 flatkey 任选一个模型贴 key → **77 个卡片一次全部落地** → 下拉框 flatkey 全组 ✅ 已配置，任意切换（glm / gpt / claude / gemini…）直接可用，永不弹 key 窗口。

**边界（预留，未实施）**：级联假设「同 provider 共享 key」——对聚合网关（flatkey / modelscope / orcarouter）完全正确；将来若遇「同 provider 不同模型须独立 key」的特殊平台，可在 preset 加 `"key_scope": "model"` 标记关闭级联。

**验证**：py_compile + node --check ✓；场景——级联 4 条 / 跳过已配置 / 保留原条目 / 多 key 数组形态、已配置条目拦截、未知条目拦截，全过。生效 `/restart` + Ctrl+F5。

#### 补记（同日二轮）：级联范围收敛为「当前选中 + ⭐ 收藏精选」

**77 张全家桶全量落地用了没几轮，用户就提出「设置弹窗里模型卡片会不会显得特别多」——级联范围同日二轮迭代收敛为 ⭐ 收藏维度**：preset 给 flatkey 77 个模型标注 14 个精选（`starred: true`），onboard 级联筛选改为 `if mname != name and not mpe.get("starred"): continue`（当前选中的必落）。现在贴一次 key 落地 **15 张**（当前选中 + 14⭐）而非 77 张，其余模型随时在搜索摘选弹窗一键添加（见下下节）。弹窗提示与计数变量 `sameProv` → `starProv`（「将自动配置 N 个⭐精选模型，其余可在搜索弹窗一键添加」）。完整四件套见 [收藏精选与搜索摘选一键添加](#收藏精选与搜索摘选一键添加add-one-端点--双分组弹窗2026-09-05-同日二轮用户确认)。

### 模型搜索摘选弹窗：级联落地后的卡片定位（2026-09-05，用户提案）

**用户请求（2026-09-05）**：「这样设置弹窗里模型卡片会不会显得特别多。。要不加个搜索摘选的弹窗？」——上节级联落地把 flatkey 77 个模型一次性全部落成卡片后，设置面板模型 tab 翻找困难。落地为**搜索摘选弹窗**（仅前端 src/static/index.html，+48 行，零后端改动）：

| 层 | 内容 |
|---|---|
| CSS | `.model-item.flash`（紫色 outline + box-shadow 渐隐高亮 2s）+ `.ms-item`（弹窗结果行样式） |
| JS `showModelSearch()` | 🔍 弹窗：搜索框（按**模型名 / model id / base_url / 描述**模糊匹配，不区分大小写，边输边过滤）+ 实时计数（`共 N 个` / `匹配 N 个`）+ 结果列表 |
| 入口 | 模型 tab 底部「+ 添加模型」旁新增 `🔍 搜索模型` 按钮 |

**交互语义**：

- 点击结果条目 → 关闭弹窗 → **滚动到对应卡片（视口居中）** → flash 高亮 2s（setTimeout 移除）；
- Enter → 定位第一条匹配；过滤范围 = 设置面板已配置模型卡片（设置面板只管已配置条目）；
- 安全细节：卡片 `data-name` 引号转义防注入；modal 显式置 `display:flex`（`.modal-overlay` CSS 默认 display:none——onboarding 弹窗同款坑，见上上节教训）。

**playwright 实测（真页面全链路）**：打开设置 → 模型 tab → 🔍 搜索模型 → 弹窗列全量条目（当前 models.json 13 条）；输入 "glm" → 过滤 4 条 + 计数同步；点击 glm 条目 → 弹窗关闭 ✅ → 卡片滚至视口中央 ✅ → flash 高亮生效 ✅。

**生效**：纯 HTML 改动走 mtime 热更新，Ctrl+F5 即见（无需 /restart）。

### 收藏精选与搜索摘选一键添加：add-one 端点 + 双分组弹窗（2026-09-05 同日二轮，用户确认）

**用户确认「可以」落地收藏维度**：搜索摘选弹窗首版（上节）只能**定位已配置卡片**；级联全量 77 张又太爆炸。同日二轮四件套把闭环补齐——**级联只落收藏、其余搜索即配**（首版定位-only 语义保留，弹窗整体重构）：

| # | 层 | 内容 |
|---|---|---|
| 1 | src/assets/models.preset.json | flatkey 77 个模型标注 **14 个 ⭐ 精选**（`starred: true`，覆盖免费/旗舰/主力轻量）：fk-ds-v4-flash（限时免费）/ fk-ds-v4-pro / fk-glm-5.3（主力）/ fk-glm-5.3-flash / fk-gpt-5.6-sol / fk-gpt-5.4-mini / fk-cl-sonnet-5 / fk-cl-opus-4-5 / fk-g-2.5-pro / fk-g-3.1-pro-preview / fk-kimi-k3 / fk-q38-max / fk-q35-397b-a17b / fk-mm-m2.7 |
| 2 | src/config.py | `preset_models_view()` 透传 `starred`（同批补齐 provider_brief/icon/desc 等字段透传） |
| 3 | src/server.py | ①onboard 级联筛选改收藏维度（见上节补记）；②**新端点 `POST /api/models/add-one`**：body `{name}`——把某个未配置 preset 模型一键落地；**同 provider 已配置条目的 key 直接复用**（聚合网关一把 key 通用，不再弹 key 窗口）；该 provider 完全没配过 key → `need_key=true` + `register_url`，前端自动转 onboarding 补 key |
| 4 | src/static/index.html | 搜索弹窗重构（整段 84 行 + CSS）：**双分组**「✅ 已配置（点击定位）/ 🔌 可一键添加（同 provider key 可复用）」；未配置条目 ⭐ 徽标 + **➕ 按钮**（点击调 add-one → 刷新下拉）；搜索过滤覆盖两组（模型名 / model id / base_url / provider / 描述）；级联提示文案与计数 `sameProv` → `starProv` |

**效果**：贴一次 key → 当前选中 + 14⭐ 共 15 张落地（不再是 77 张）；其余 60+ 个 flatkey 模型以及**任何 provider 的未配置 preset 条目**，随时「设置 → 🔍 搜索模型」搜到即配、➕ 一键添加——搜索摘选从「已配置卡片定位器」升级为**全 preset 目录的配置入口**。

**验证**：py_compile（server/config）+ node --check ✓；onboard 四场景（当前+starred 级联 / key 复用 / need_key 转 onboarding / 已配置拦截）✓；playwright 冒烟——分组渲染（已配置 13 / 可添加 128）、flatkey 过滤 77（未配置 76，fk-ds-flash 已命中）、➕ 请求发出 ✓。**生效：starred 透传与 add-one 是后端能力，需 `/restart`**（前端 Ctrl+F5）。

**「可添加 128」的口径**：包含所有 provider 的未配置 preset 条目（flatkey 77 + orcarouter / modelscope 等 51）——未来想用的任何 preset 模型都能在搜索弹窗搜到即配，不受级联收敛影响。

### 预设合并 miss 排障：model id 写错 + 归一化匹配 + base_url 归组（2026-09-08，用户提问）

**用户报告（2026-09-08）**：modelscope 上配的 qwen / glm 模型卡片在下拉框里没有合并进 modelscope 这个 provider 分组——只有 `ms-deepseek` 合并了。主 Agent 拉 ModelScope `/v1/models` 实测（50 个模型）对照，**根因不是用户配置问题，是预设 catalog 的 model id 写错了**，导致 `preset_models_view()` 的 (base_url, model) 精确匹配永远 miss：

| 预设条目 | 预设里写的 model id | 平台真实 id（/v1/models 实测） | 结果 |
|---|---|---|---|
| `glm` | `zai-org/GLM-5.2` | `ZhipuAI/GLM-5.2` | ❌ 平台没有 `zai-org/` 这个前缀 |
| `glm-5.2` | `Zhipu/GLM-5.2` | 同上 | ❌ 也不存在（且与上条重复，已删） |
| `qwen` | `Qwen/Qwen3-235B-A22B-Instruct-2507` | `Qwen/Qwen3.5-397B-A17B`（用户正在用的） | ❌ 记的是上代旗舰 |
| `deepseek` | `deepseek-ai/DeepSeek-V4-Flash-0731` | 一致 | ✅ 唯一命中（所以 ms-deepseek 合并了） |

**三层修复**（commit 260903b）：

| # | 层 | 内容 |
|---|---|---|
| 1 | src/assets/models.preset.json | **preset 数据修正**（对照实测）：`qwen` → `Qwen/Qwen3.5-397B-A17B`、`glm` → `ZhipuAI/GLM-5.2`（删 `zai-org/` 前缀无效条目 + `Zhipu/` 重复条目），顺手补 3 个实测可用的：`qwen3-235b`（`Qwen/Qwen3-235B-A22B-Instruct-2507`，上代旗舰）/ `glm-4.7-flash` / `ms-ds-pro`。modelscope 组最终 6 条，全部实测连通 |
| 2 | src/config.py | **归一化宽松匹配兜底**：新增 `_norm_bu`（base_url 小写 + 去尾斜杠）与 `_norm_mid`（model id 小写 + 去 org 命名空间前缀 + 去非字母数字）——精确比对不中时再走一层宽松匹配，应对同平台多写法漂移（`zai-org/GLM-5.2` / `Zhipu/GLM-5.2` / `ZhipuAI/GLM-5.2` 本是一家）。`preset_models_view()` 合并判定改为「精确优先 + 归一化兜底」 |
| 3 | src/server.py + src/static/index.html | **base_url 归组（终极兜底）**：WS 连接/重连 system 消息的 models 视图补 `base_url` 字段；前端把**未被预设命中的用户自定义条目**（预设里没这个模型——如手填冷门模型/新模型）按 base_url 归入对应 provider 组末尾显示 ✅，「已配置」组不再重复 |

**验证**：用户三张卡片（qwen / glm / ms-deepseek）全部 ✅ 合并进 modelscope 组；归组单测（含尾斜杠差异）全过。

**生效方式**：preset 修正**即时生效**（`_load_preset` 每次现读文件）——刷新下拉即见 qwen/glm 进组；base_url 归组需 `/restart` 一次（system 事件补 base_url 字段 + 前端归组是新代码）。

**教训**：预设条目是「给人看也喂给合并判定」的双重身份——**id 写错时下拉框不报错、只表现为合并 miss**，排障要先对平台 `/v1/models` 逐字符核对预设 catalog（同 [踩坑记录 1](#踩坑记录) 的口径），而不是怀疑用户配置。

### 回退链中断一键充值：preset recharge_url + 401/403/404 纳入回退（2026-09-08，用户提案）

**用户提案（2026-09-08）**：回退链全部失败、轮中断后，answer 气泡里除了「▶ 继续」按钮外，把余额不足的几个 provider 充值入口链接也带上——点击一键打开充值页。落地为 preset 增 `recharge_url` 字段 + config.py `preset_recharge_map()` 映射 + llm_client 失败归类与 last_failures 收集（数据链与前端渲染见 [bubble-interaction · answer 中断轮充值入口按钮](../features/bubble-interaction.md#answer-中断轮充值入口按钮--回退链全失败一键打开2026-09-08用户提案)）。

**preset 增 `recharge_url` 键**（src/assets/models.preset.json，provider 级）：充值直达页——语义与 `register_url`（注册/控制台页）区分开。当前六家：

| provider | recharge_url | register_url 兜底 |
|---|---|---|
| flatkey | `https://console.flatkey.ai/wallet` | — |
| openrouter | `https://openrouter.ai/credits` | — |
| siliconflow | `https://cloud.siliconflow.cn/account/balance` | — |
| z.ai | `https://z.ai/manage/credits` | — |
| deepseek-official | `https://platform.deepseek.com/top_up` | — |
| orcarouter | `""`（无已知充值直达） | register_url 兜底 |

**`preset_recharge_map()`**（src/config.py）：`{norm(base_url): {provider, recharge_url, register_url}}`——按归一化 base_url 索引（`_norm_bu` 复用，小写 + 去尾斜杠），回退链全失败时 UI 一键打开用。

**充值 URL 三级来源**（优先级递减，src/agent.py run() 异常中断处从 `llm.last_failures` 提取）：

1. **错误消息内嵌链接**——flatkey 403 里的 `Add credits at https://console.flatkey.ai/wallet` 直接提取（provider 自己指路，最准确）
2. **preset `recharge_url`**（本节）
3. **`register_url` 兜底**——控制台/注册页总比没有强

**配套行为变更：401/403/404（鉴权/配额/模型不存在）也纳入回退链**（src/llm_client.py）——此前 flatkey 余额 403 直接炸轮（用户调试根因）；现在记录冷却（model+token 签名）后切链上下一 provider，**该 provider 不可用不代表链上其它也不可用**，会话不断。`last_failures` 每次调用重新收集（`self.last_failures = []` 开头重置），逐跳 append `{model, err, cls, msg, provider, url}`——链断时从它生成充值入口。

**失败归类 `_classify_err(e)`**（src/llm_client.py）：只把 **quota**（`_QUOTA_PAT` 命中 quota/credit/balance/余额/欠费/insufficient/arrear/top_up/充值）和 **auth**（鉴权失败，可跳注册/控制台页）类失败生成按钮——网络/限流/超时类与钱无关，断链时不冒无关充值按钮。按钮 `title` 悬停显示失败原因摘要（如 `Failed to pre-deduct quota...`）。

**去重**：按 URL 去重——flatkey 全家 77 个模型共享一把 key，链上挂 5 个 flatkey 条目也只出一个「💰 充值 flatkey」按钮。

**生效方式**：引擎层（config.py / llm_client.py / agent.py / index.html），需 `/restart`。

### preset 旧模型筛选：120 → 69（2026-09-10，用户提案）

**用户请求（2026-09-10）**：「models.preset 里有很多去年的旧模型，每 provider 的单系列模型一般只保留最有代表性最新的 2~4 款模型」→ 全量筛选 preset 删去年旧代。**结果：120 → 69**（commit a35eb7c）：

| provider | 之前 → 之后 | 删掉的旧代 |
|---|---|---|
| **flatkey** | 77 → **23** | 重灾区：ds v3 全系、gemini 2.5 全系 + 3.0~3.7 中间代 + lite + gemma、glm 4.7/5/5.1/5.2、gpt 4o/4.1 + 5.x 中间代 + fk-cx 变体、kimi k2.5/2.6、mm m2.5、qwen 3.6/3.7 + 27b/35b/plus 快照 |
| **orcarouter** | 25 → **17** | gpt-4o-mini、deepseek-chat/reasoner（v3 时代命名）、kimi-k2.6、minimax-m2.7、qwen3.6-flash、gemini-2.5-pro |
| **openrouter** | 18 → **17** | glm-5.2-free（5.3 已出，当时以为 m3-free 是当前代免费档——随后实测 m3-free 也下架换付费 or-minimax-m3，见 [下节](#补记openrouter-free-档现状实测m3-free-下架换付费-or-minimax-m32026-09-10--二轮)） |
| modelscope / z.ai / deepseek-official / siliconflow | 6/2/2/2 不动 | 之前修过 / 本来就精简 |

**保留原则**（用户裁定 2026-09-10）：**每系列最新代表 2~4**——claude 留 fable-5 / sonnet-5★ / haiku-4.5 / opus-4-8 / opus-4-5★；gemini 留 3.8-flash / flash-latest / 3.1-pro★ / pro-latest；gpt 留 6-astra / 5.6-sol★ / 5.5 / 5.4-mini★（旗舰/主力/便宜三档 + 最新旗舰）；**已配置必留**（下拉框合并显示不受影响）；**starred 全保留**——唯一豁免 `fk-g-2.5-pro`（gemini 2.5 整代过时且 3.1-pro★ 已在列）。

**验证**：已配置合并 6/6 ✓ / 24 个旧代条目抽查清零 ✓ / starred 13/13 ✓ / 总数 69。

**生效**：preset 现读（`_load_preset` 无缓存）——**刷新页面即生效**（flatkey 组 77 占位 → 23）；已安装实例 `/update-assets apply` 拉新 preset。

### 补记：openrouter `:free` 档现状实测——m3-free 下架换付费 or-minimax-m3（2026-09-10 · 二轮）

**用户提问（2026-09-10）**：openrouter 上 glm-5.2-free 有什么限制？minimax-m3 是视觉模型吗？主 Agent 拉 OpenRouter 官方 API 全量实测（**430 个模型**）应答，顺手修正 preset（commit 584ef3b）。

**`glm-5.2:free` 已下架——且是普遍现象**：全站 `:free` 变体只剩 **18 个**，全是小厂模型（nemotron / gemma-4 / lfm / inkling 之类）——**z-ai 系 glm 一个 free 都没有了**，minimax / deepseek 的免费档也全没了。所以上节筛选删 glm-5.2-free 不只是「旧」，是「下架了、配置也调不通」。

**:free 档的固有代价**（免费变体的通用限制，选型前须知）：

| 限制 | 说明 |
|---|---|
| 速率 | 未充值账号 ~50 请求/天；充值 ≥$10 的账号 ~1000 请求/天（需保持余额） |
| 上下文 | 免费变体常被截断到比原版短得多的 ctx |
| 隐私 | 提示可能被记录/用于训练（免费档无数据承诺） |
| 稳定性 | **随时上下架**（本轮两连就是活例子） |

当前 OpenRouter 仅存的知名旗舰级免费档：`google/gemma-4-31b-it:free`（列表里唯一）。

**minimax-m3 = 全模态（用户猜测实测确认）**：`input_modalities: ['text','image','video']`——不止图片，还吃视频输入；`context 1,048,576`（1M ctx）、`$0.3/M prompt tokens`。MiniMax M2.x 全系纯文本，**m3 是他们家的多模态旗舰**。

**preset 变更**（src/assets/models.preset.json，openrouter 组；模型数 17 → 17）：

- 删 `or-minimax-m3-free`（实测 430 模型无此 id，免费变体已下架）
- 新增 `or-minimax-m3`：`{"model": "minimax/minimax-m3", "thinking": true, "vision": true, "desc": "MiniMax M3 多模态旗舰（text/image/video 输入，1M ctx，$0.3/M 超值）"}`——**补 `vision: true` 标记**后，onboarding 落地它会进视觉模型组（`vision: true` 的 entry 在 read_file 读图时 `<img>` 转 image_url）

**顺带结论：z.ai 现状**——glm-5.3 / 5.3-flash 付费双档在架（1.3M ctx）、glm-5.2 降到 $0.28/M；z.ai 官方通道（glm-official 直连）与 openrouter 差价不大，继续用官方直连更稳。

**生效**：preset 现读（`_load_preset` 无缓存）——刷新即见，无需 /restart；已安装实例 `/update-assets apply`。

### first_run 自动 onboarding 入口（桌面版首启，2026-09-10）

**新增自动触发入口（桌面版首启，2026-09-10，commit 6c2efce/f634d0d）**：此前 onboarding 全部是「用户选中 preset:: 条目手动触发」；桌面版 Step 3 加了**无配置自动弹**——WS 连接/重连时 `_first_run = not config.MODELS`（无任何 provider 配置 → true），system 消息带 `first_run` 字段，前端 `m.first_run && !m.transient` → 自动 `showPresetOnboard('qwen')`（预选 modelscope qwen——免费额度、国内可达、对非技术用户最友好）。弹窗与配置链路完全复用既有 onboarding，只是多了触发入口。详见 [desktop-mode · Step 3](../features/desktop-mode.md)。

## Provider 参数硬约束规则表：base_url+model 预检查（2026-09-01，用户提案，commit 8c2fc6c）

**背景（用户提案 2026-09-01）**：各家 API 有已知硬约束（Kimi 温度必须 1、智谱 flash 不接受 enable_thinking、DeepSeek 思考模型必须补 reasoning 历史）——但这些约束在 models.preset.json 里没体现，且**手配模型（没走 onboarding）不受保护**。落地为**内置规则表 + 请求前自动修正**（用户无感知；profile 的 param_lock 是显式定制层，规则表是内置兜底层：手配模型未走 onboarding 也受保护，知识随版本分发）。

**规则表**（`src/llm_client.py` `_PROVIDER_PARAM_RULES`，`_match_provider_rules` 应用）：

```python
_PROVIDER_PARAM_RULES = [
    {"url_has": "moonshot",   "model_has": "imi",    "fix":  {"temperature": 1.0}},   # kimi 温度必须 1
    {"url_has": "modelscope", "model_has": "imi",    "fix":  {"temperature": 1.0}},   # 聚合端点同款
    {"url_has": "bigmodel",   "model_has": "flash",  "omit": ["enable_thinking"]},    # 智谱 flash 禁发
    {"url_has": "api.deepseek.com",                  "set":  {"requires_reasoning_in_history": True}},
]
```

**三种动作**：

| 动作 | 语义 |
|---|---|
| `fix` | 强制参数值——**覆盖一切来源**（请求 override 也改不回） |
| `omit` | 永不发送的参数（请求前剔除） |
| `set` | 自动置位 profile 级标志（如 requires_reasoning_in_history） |

匹配键 `url_has` / `model_has`：base_url / model id 的子串匹配（大小写敏感按原文）；`_build_kwargs` 组装时命中即应用。

**双层 + 优先级**：

```
内置规则 fix > profile param_lock > 请求 override > 全局默认
```

profile 显式定制层：`param_lock: ["temperature"]`（锁定参数无视 override）+ `param_omit: [...]`（永不发）——`_apply_profile` 读取、`_build_kwargs` 应用。预设 kimi 条目已带 `temperature: 1 + param_lock: ["temperature"]`（onboarding 落地双保险）。

**profile 显式优先于规则 set**：`requires_reasoning_in_history` 等键 profile 显式配置（true/false）优先；未显式配置（None）时保留规则表已 set 的置位——修掉了验证中发现的置位时序 bug（旧 `profile.get(key, False)` 默认值会覆盖规则 set）。

**验证（6 场景全过）**：kimi 强制 1（override 1.5 被修正）✓ / 智谱 flash omit ✓ / deepseek 自动置位 ✓ / profile 显式 False 不被规则覆盖 ✓ / param_lock 锁回 ✓ / 无命中原样 ✓。

以后发现新硬约束（如某端点不接受 top_p），往规则表加一行即可——用户无感知自动修正。`/restart` 后生效。

## OpenRouter 调用归因请求头：HTTP-Referer / X-Title（2026-09-03，commit c63a640）

**用户提问**：OpenRouter 发请求时是不是在请求头里带应用名称记入调用源？

**是——且早已实现**（commit c63a640，2026-09-03 接 OpenRouter 那轮顺手加的；攒批进 [v0.23.0](../releases/v0.23.0.md) 的 OpenRouter 接入件）。

**机制**：OpenRouter 两个**可选**请求头，用于把调用归因到一个「应用」：

| 请求头 | 作用 |
|---|---|
| `HTTP-Referer` | 应用主页/仓库地址（点击来源跳转用） |
| `X-Title` | 应用显示名 |

**用途（非计费——计费只认 `Authorization` 的 key）**：

- **归属展示**：OpenRouter Activity 页每条调用标注来源 app；不带的调用显示 **Unknown app**
- **公开排行榜**：openrouter.ai/rankings 按 app 聚合调用量，上榜应用有曝光位

**实现**（src/llm_client.py `_openai_client()` L387-395）：

```python
def _openai_client(self) -> OpenAI:
    """OpenRouter 端点带归因头（X-Title / HTTP-Referer）——
    其公开 rankings/应用目录按这两个头把调用方识别为独立应用（Agt 消费即上榜，免费曝光）；
    其它 provider 忽略未知头，无影响。"""
    headers = {}
    if "openrouter.ai" in (self.base_url or ""):
        headers = {"HTTP-Referer": "https://github.com/vgp7758/Agt", "X-Title": "Agt"}
    return OpenAI(base_url=..., api_key=..., default_headers=headers or None)
```

要点：

- **条件限定**——只有 base_url 指向 openrouter.ai 才带（openai SDK 的 `default_headers` 是加到每个请求的；对其它 provider 硬塞 OpenRouter 专属头虽多被忽略，但保持条件限定不污染）
- **openai SDK 默认不带这两个头**（默认头只有 Authorization/Content-Type/User-Agent）——裸用 SDK 调 OpenRouter 一定是 Unknown app，归因是显式加的
- 效果：OpenRouter Activity / rankings 里的调用归属显示为 **Agt**（链接 GitHub 仓库）——调用量大即免费曝光位

**注释补充**（docstring 已写明）："其它 provider 忽略未知头，无影响"——即条件限定同时是保险丝，未来加新 provider 端点不被误伤。

**相关**：OpenRouter 接入的 preset 侧（模型条目 / recharge_url / `:free` 实测）见 [补记：openrouter `:free` 档现状实测](#补记openrouter-free-档现状实测m3-free-下架换付费-or-minimax-m32026-09-10--二轮)；provider 接入的整体形态见 [v0.23.0 发布记录](../releases/v0.23.0.md)。

## settings.json（运行时）

| 键 | 说明 |
|----|------|
| fallback_chain | 回退链（逗号分隔 provider 名）；**运行时有效链 = _user_model 提前到链首** + base 链其余（/model 切换即重建）。**2026-09-15 起作用域收窄为「非 react 调用」**——工作流 LLM/llm_call 节点、补全（reasoning_completer）、utility_model 短调用用它；**react 主调用只认 agent .yml 的 `fallback:` 声明**（未声明=无回退 → **2026-11-27 起改判：未声明 = default 场景链**），见下方分层说明。**2026-11-27 起本键降为兼容层**：未选链的 LLMClient 默认读 **default 场景链**，本键只在 default 场景链为空（出厂空链）时兜底——改回退链请改设置页 default 场景行（见 [multi-agent · 回退链默认按 default 场景链处理](../architecture/multi-agent.md#回退链默认按-default-场景链处理选了就用选的2026-11-27用户裁定)）。**⚠️ 2026-11-11 起设置页 UI 已移除**（调用场景化后冗余，用户裁定）——配置走 `/config fallback_chain` 命令或手改 settings.json；键仍生效，UI 保存其它设置不会抹掉它（部分更新语义）。详见 [调用场景](../features/call-scenes.md#移除模型与回退栏2026-11-11用户裁定) |
| fallback_policy | reset=每轮重试 _user_model（默认）；sticky=回退后不回。**⚠️ 2026-11-11 起设置页 UI 已移除**（同 fallback_chain，键仍生效） |
| utility_model | 统一辅助模型：recap/RAG检索/工作流LLM/reasoning补全默认 全走它（**必须独立 api_token**，见缓存坑）。**⚠️ 2026-11-11 起设置页 UI 已移除**——职责由调用场景组的 **completer / short-req 场景**接替（场景化新入口）；旧键仍从 settings.json 生效、行为不变。详见 [调用场景](../features/call-scenes.md) |
| detail_base | 分档基准字数(1500)——设置页显示【实际生效值】：显式配置 > 按窗口推导（400K→1500、600K→2250、60K→600）> 1500 |
| ~~detail_step~~（已删） | **全局 settings 字段已删除**（2026-09-15，commit 4ad2812，用户裁定；t877_s51 轮内小毕业诊断收尾）：步距衰减只认 models.json 条目级 `detail_step`（clamp 0~200，**未填默认 0=不衰减**；想要衰减必须显式填，DeepSeek 类价差悬殊配 0）；`/config detail_step` 收到只提示去向不落盘。见 [全局字段删除](../architecture/context-engine.md#全局-detail_step-字段删除只认模型卡片未填默认-02026-09-15commit-4ad2812用户裁定) |
| hook_timeout | 同步钩子整组超时秒数（默认 300，0=不限）——超时钩子结果丢弃（`auto_wf_error` 标记），组内已完成/后续完成的其它钩子照常合并注入（**部分组装**）；async 钩子不受限 |
| hook_timeout_before_turn | **before_turn 检索钩子专用超时**（2026-09-21 用户裁定，v0.29.8）：默认 **60**、0=不限、损坏值兜底 60——入口钩子挂在主循环入口（用户发消息后最先跑），此前共用 300s 等待体验太差；超时同走部分组装。机制见 [workflow-hooks · before_turn 专用超时](../architecture/workflow-hooks.md#before_turn-钩子专用超时-60s2026-09-21-用户裁定v0298-发布) |
| max_steps | **Agent react 循环执行上限的出厂默认**（缺省 **200**，下限 1；旧 50，2026-11-15 起构造时读盘、不再依赖启动链一次性恢复）——派活参数 > agent yml 声明 > 此键。详见下方子章节与 [multi-agent · 三级取值](../architecture/multi-agent.md#子-agent-步数上限三级取值派活-max_steps--声明-max_steps--默认-502026-10-07用户提案) |
| tool_timeout | **工具执行超时的出厂默认**（缺省 10，1~7200 越界回退）——Agent 实例化时读作初始值；`set_tool_timeout(n)` 只改本实例、不回写盘。详见 [run-python · tool_timeout 实例级化](../features/run-python.md#tool_timeout-实例级化settings-存出厂默认agent-实例各持一份2026-11-15用户裁定commit-a8aeb44) |
| condense_history_reasoning | **历史轮 reasoning 瘦身**（2026-12-06 用户裁定，默认 **true**）：非当前轮 `reasoning_content` 投影只留最后一句（当前轮恒全量；关 = 回落档位 rcap 截断）；热更新，`/context` 可见。详见下方子章节 |
| 其余 | max_retries/temperature/enable_thinking/dump_projections（投影转储调试；**2026-10-15 起子 Agent 构造时同读此键跟随**，见下方双特殊段） |
| repos_dir | **repos 数据根重定向**（2026-10-15）：`~/.agt/repos/` 整棵数据树可指到其它盘（仅认绝对路径）；**启动时求值一次、重启生效**，只改指向不搬数据。详见 [repos 数据根重定向](../features/repos-dir-redirect.md) |

> **回退链分层（2026-09-15 用户裁定后，两链分离；2026-11-27 起两链的「未声明」默认值统一为 default 场景链）**：
>
> | 调用 | 链来源 | 谁配 |
> |---|---|---|
> | react 主调用（`scene=react·*`） | agent .yml 的 `fallback:` 声明（三形态：逗号串 / list / `{chain,policy}`）；**未声明 = 无回退**（**2026-11-27 起：default 场景链**） | [/agents 管理页](../features/agents-admin.md#回退链表单--钩子行布局修复2026-08commit-a667da4)（模型 chips 点选，留空=删键）/ main.yml |
> | 非 react（工作流 LLM、补全、utility 短调用、recap） | **settings 全局链**（实例构造时继承）——**2026-11-27 起：default 场景链**（旧键 `fallback_chain` 仅 default 空链时兜底） | `/config fallback_chain` / 手改 settings.json（设置页 UI 已移除，2026-11-11，见 [调用场景](../features/call-scenes.md#移除模型与回退栏2026-11-11用户裁定)） |
>
> 设置页/`/config` 的回执文案已明确为「✅ **非 react 调用**回退链 = …（适用：工作流 LLM/llm_call、补全、utility 短调用；react 主回退链由 agent .yml 的 fallback 单独声明）」。实现（`_CHAIN_OVERRIDE` contextvar / `Agent._react_chain` / `chat(_chain=…)`）与实测见 [multi-agent · 回退链职责分离](../architecture/multi-agent.md#回退链职责分离react-只认-yml-声明设置页链只管非-react2026-09-15用户裁定)。

### enable_snapshots：回溯快照开关（2026-09-30，用户提案）

`false` = 每轮不打影子 git 快照（`.agt/snapshots` 不再增长，/rewind 不可用）——大仓库/低配环境省每轮 `add -A` 全量扫描与磁盘增长。默认 True；**每轮读盘，改完下一轮生效**（免重启）。字符串 "false"/"0"/"off"/"no" 均视为关。

**2026-10 起开关 repo 级化（用户提案）**：主源改为 `<cwd>/.agent/snapshots_state.json` `{"enabled": bool}`——设置弹窗「其它」页签「回溯快照」控件即时保存（原「模型」页签复选框已移除）；settings.json 的 `enable_snapshots` 降为旧位置**兼容源**（优先级 ②，新写侧保存时顺手清理旧键）。为何不进 repo 级 settings.json：该文件是 `config_file()` **文件级整体覆盖**语义——单键写入会遮蔽全局 settings 其余全部键，故照 `.agent/hooks_state.json` 范式用独立文件。三源优先级与接线详见 [回溯快照与回溯](../features/snapshot-rewind.md)。

### tiering_mode：steps 确定性阶梯开关（2026-10-10，用户提案，commit ed6ab2d；2026-10-13 口径改字符）

`"tiering_mode": "steps"` 开启**确定性阶梯分档**（默认空 = 现行「轮数卫生毕业 + 体积压力收敛」算法完全不变）。**2026-10-13 起触发口径为渲染字符数**（用户裁定，commit 26bdfb2；初版按步数，caps 已退役），配套键（**长度/类型不对静默回默认**）：

| 键 | 默认 | 说明 |
|---|---|---|
| `tier_char_ratio` | `0.4` | 字符判阈系数（下限 0.05）：各档**渲染字符数** > `max_effective_context_window × 此值` → 触发升档（2026-10-13 起，`load_tier_char_ratio`） |
| `tier_steps` | `[500,600,1200,2400,4800]` | ⚠️ **2026-10-13 起不再参与触发**（配置保留兼容不读）——初版（ed6ab2d）步数 caps |
| `tier1_flush_steps` | `300` | ⚠️ 同上，随步数口径退役 |

开启后 max_level 钉 4（阶梯位置固定）；字符口径阶梯规则（级联下移 / 档1 留 1 轮 / 工具折叠档折进 fc）、渲染字符缓存（`sessions/render_chars.db` 异步预计算）、档2+ reasoning 截断等机制详见 [context-engine · steps 分档模式](../architecture/context-engine.md)。`/restart` 生效（session 构造时读取）；存量 session 切换首轮自动收敛（旧边界截取最高 4 条 + warning）。

**手改键不会被 UI 保存洗掉（2026-10-10 · 二确认）**：手改 `~/.agt/settings.json` 加 `"tiering_mode": "steps"` 后，WebUI 设置弹窗照常保存**不会覆盖掉它**——三条保存路径（设置弹窗生效份 / 指定本地·全局份 `save_settings_scoped` / `apply_config` 热应用）全部是「读 → update 表单键 → 写回」的**合并写**，只动表单里出现的键（[set_config 合并语义](#set_config-保存语义修复合并替代整体覆盖ui-保存不再抹掉非表单键随-v0300commit-54e7eda) 的延续确认）。

### dump_projections 子 Agent 跟随 + repos_dir 数据根重定向（2026-10-15，双特殊段）

两键都走 `apply_config` **特殊段**（不走 CONFIGURABLE 通用 setattr 表，src/commands.py，2026-10-15）：

**dump_projections（子 Agent 跟随）**：此前 `/config`/设置页只 setattr 主 Agent 实例，SubAgent 新建实例恒 False——worker 施工几十步零转储文件（实例属性孤岛）。修复后**双写**：实例值 + settings.json 持久化，`Agent.__init__` 构造时读 settings——主/子同源；主 Agent 运行中 `/config` 覆盖仍即时生效（实例属性优先）。机制与考古详见 [context-engine · 投影转储后记](../architecture/context-engine.md#投影转储文件名与-t/s-标记commit-4aced81)。

**repos_dir（repos 数据根重定向）**：`~/.agt/repos/` 整棵数据树（sessions/specs/plans/memories/rag…）可重定向到其它盘——C 盘系统区排除杀毒/索引干扰的根治手段。仅认绝对路径（相对路径拒绝保存）；`paths.repos_root()` **启动时求值一次**，重启生效、只改指向不搬数据。实现与迁移流程详见 [repos 数据根重定向](../features/repos-dir-redirect.md)。

### max_steps / tool_timeout 出厂默认键：构造时读盘（2026-11-15，用户裁定，commits a8aeb44 + 16bab58）

两键同范式（**出厂默认 / 实例各持一份**，2026-11-15 同日两笔，commits a8aeb44 + 16bab58）：settings.json 存**出厂默认**，Agent **实例化时**读它作初始值——主/子 Agent、resume 重建等一切构造路径同源继承；设置页 / `/config` 保存 = 写盘 + 当前实例热生效；运行中实例各自调整**不回写盘**、互不影响。

| 键 | 出厂默认（loader） | 实例级调整通道 | 优先级 |
|---|---|---|---|
| `max_steps` | **200**（`config.load_max_steps_default()`，下限 1；旧 50）——`Agent.__init__` 未显式传时读盘 | 主 Agent：`/config max_steps` 运行时；子 Agent：派活参数 / yml 声明 | 派活 > 声明 > 出厂默认 |
| `tool_timeout` | 10（`config.load_tool_timeout()`，1~7200 越界回退） | `set_tool_timeout(n)` 只改调用者实例（无 Agent 上下文退回旧全局语义） | 实例值 > 出厂默认（模块级兜底） |

**max_steps 病灶与根治（16bab58）**：此前盘上值只在**进程启动时**由恢复链盖一次，而 `chat.py build_agent` 两个构造点**硬编码 `max_steps=50`**——实例重建时 50 回归，设置页热应用的值被冲掉（用户实锤：盘存 250、实例 50，「改了以后重新打开又变回 50」）。修复后 `chat.py` 不再传参、构造时读盘（无键缺省 200），取值链实现同步改 `None` 语义（派活/声明有值才传）。全链路与验证见 [multi-agent · 三级取值后记](../architecture/multi-agent.md#后记兜底-50-改出厂默认读盘-200治设置页改了又变回-502026-11-15用户裁定commit-16bab58)；tool_timeout 实例级化详见 [run-python · tool_timeout 实例级化](../features/run-python.md#tool_timeout-实例级化settings-存出厂默认agent-实例各持一份2026-11-15用户裁定commit-a8aeb44)。

> 注意别与 `Session.max_steps_per_turn`（投影窗口保留步数，默认同为 200）混淆——同名不同物，见 [context-engine](../architecture/context-engine.md#后记二折叠语义重做首窗-200--每次折-100--触发线递进2026-10-23--三用户裁定已落地)。

### condense_history_reasoning：历史轮 reasoning 瘦身开关（2026-12-06，用户裁定）

`"condense_history_reasoning": true`（**默认开**，键缺失=true，`config.load_condense_history_reasoning()` 读盘异常也兜底 True）——历史轮（非当前轮）的 `reasoning_content` 投影时**只保留最后一句**，当前轮 reasoning 恒全量。用户判断：历史轮成果已沉淀为 answer 与工具调用，reasoning 膨胀快、对当前轮 CoT 价值有限（2026-12-06 裁定）。

| 通道 | 行为 |
|---|---|
| 设置页 | 「运行时」→「执行与上下文」复选框「历史轮 reasoning 瘦身（非当前轮只留最后一句）」，随运行时单按钮保存（`saveRuntime` → `apply_config`） |
| `/config` | `condense_history_reasoning true/false` 特殊段（src/commands.py）——写盘 + `session._frozen_renders.clear()`，**即时生效免 /restart** |
| `/context` | 折叠计划行显示 `condense_history_reasoning=开/关` |

- **关闭后**回旧行为：档1 原样 / 档2+ 按 `rcap` 截断（不是「全量」——全量只对当前轮）
- **存档不受影响**：`events.jsonl` reasoning 原文完整，仍可 `recall_turn` 找回（与捕获级 20K 截断不同）
- 引擎侧改动（session/llm_client/config）需 `/restart`；开关本身是热更新

机制（末句提取窗口、五个投影落点、估算口径一致、缓存 key 加瘦身位）详见 [context-engine · 历史轮 reasoning 瘦身](../architecture/context-engine.md#历史轮-reasoning-瘦身condense_history_reasoning默认开2026-12-06用户裁定)。

## 网络韧性配置：分级超时（read/connect/write）+ 断网等网（2026-09-26 / 09-28 扩）

网络韧性键（2026-09-26 三键；2026-09-28 用户问诊「34.7s 就 APITimeoutError」后扩至七键，commit 83c732d）：

| 键 | 位置 | 说明 |
|---|---|---|
| `read_timeout` | models.json 模型卡片 | 请求读超时秒数：流式 = 相邻 chunk 最大间隔、非流式 = 响应体读窗。优先级：**模型卡片 > settings `llm_read_timeout` > 默认 240**；快端点配小、本地 CPU 慢模型配大（如 600） |
| `llm_read_timeout` | settings.json | 全局默认读超时（默认 240） |
| `connect_timeout` | models.json 模型卡片 | 连接超时秒数（默认 10）——端点抖/网络慢配大（如 25） |
| `write_timeout` | models.json 模型卡片 | 发送请求体超时秒数（默认 30）——**大请求体（长上下文+tools schema）+ 家庭上行慢时的头号超时源**，配大（如 90） |
| `llm_connect_timeout` / `llm_write_timeout` | settings.json | 全局默认连接/写超时（同款三级取值） |
| `net_wait_max` | settings.json | 断网等待预算秒数（默认 300；`<=0` 关闭断网等待机制） |

超时四段各自计时（connect 10 / read 240 / write 30 / pool 10 恒定）且 SDK `max_retries=1` 两次尝试可累计——短耗时 APITimeoutError 多为 write/connect 段；`_timeout_stage()` 沿异常链标注阶段进日志与 last_failures，触发条件、等网重试语义与阶段诊断见 [LLM 网络韧性](../features/llm-network-resilience.md)。`/restart` 生效。

## NanoJev 意图服务配置（jev_base_url / jev_api_token，2026-09-22）

2026-09-22 通用化新增（用户提案）：intent_nano 节点从「本机 NanoJev 专属」升级为通用常用节点——设置页「运行时」面板新增两个键：

| 键 | 说明 |
|---|---|
| `jev_base_url` | Jev 兼容服务地址（如 `http://your-jev:8766`）；留空 = 先试本机 8766，再降级 LLM 生成式 |
| `jev_api_token` | 自建 Jev 服务鉴权 token（请求头 `Authorization: Bearer`）；服务无鉴权可留空 |

- 后端读取：`config.load_jev_config()`（src/config.py）——返回 `{base_url, api_token}`，字段缺失兜底空值
- 消费端：intent_nano 节点 `_jev_target()` 三级解析（settings → 本机 8766 → LLM 降级），详见 [intent_nano · 设置项](../features/intent-nano.md#设置项settingsjson)
- 生效：设置项走既有 `set_config` 通道，`/restart` 后设置面板可见

## set_config 保存语义修复：合并替代整体覆盖——UI 保存不再抹掉非表单键（随 v0.30.0，commit 54e7eda）

**触发**：v0.30.0 发布批修 jev 设置两 bug（保存报「未知配置」+ 面板重开为空，commit 54e7eda）时挖出的**同源更广的问题**：WS `set_config` 旧版对 settings 是**整体替换**——设置弹窗表单只管理一部分键，保存时以前端表单内容整体覆盖 `settings.json`，**表单不管的手改键（如 `hook_timeout_before_turn`、`hook_timeout`）会被静默抹掉**（丢回默认值），且无任何提示。

**修复**：保存语义改**合并**——表单键写入新值，非表单键原样保留。jev 两字段（`jev_base_url`/`jev_api_token`）纳入表单管理后，「未知配置」报错与面板重开为空一并消除。

**为什么值得单独立条**：这是 `set_config` 通道的通用语义修复，不只 jev——所有「手改 settings.json + 后来用 UI 保存过一次设置」的场景都被波及过（手改值无痕丢失）。同类「整体覆盖丢字段」家族见 [background-scheduler · 覆盖式重建抹掉直写值](../features/background-scheduler.md)（session extra_state 版）——两处同哲学：**部分视图写回整体存储必须 merge，不得 replace**。

**生效**：server.py 引擎层，`/restart`；随 v0.30.0 发布（[v0.30.0 发布记录](../releases/v0.30.0.md)）。

## 配置文件解析 config_file：repo 级覆盖（2026-08-31，commit 10d717e）

四份配置文件（models.json / settings.json / main.yml / mcp.json）的解析统一走 `config.config_file(name)`（src/config.py，用户裁定 2026-08-31 · 多实例组网前置，commit 10d717e）：

```python
_AGT_DIR = Path.home() / ".agt"

def config_file(name: str) -> Path:
    _local = Path.cwd() / ".agent" / name
    return _local if _local.exists() else _AGT_DIR / name
```

| 规则 | 语义 |
|---|---|
| 优先级 | `<cwd>/.agent/<name>`（repo 级）→ `~/.agt/<name>`（全局兜底）；无本地文件时行为与旧版完全一致 |
| 覆盖粒度 | **文件级覆盖（非字段合并）**——本地存在即整份生效，全局同名文件被完全遮蔽 |
| 写侧跟随 | 读到哪份就写哪份：本地被读 → 保存写本地；全局被读 → 写全局（配置自治，不会「读 A 写 B」） |
| cwd 锚定 | import 时锚定（进程启动目录 = workspace，与 mcp_client 的 WORKSPACE 语义一致） |

**接入点**：`_AGT_MODELS` / `_AGT_SETTINGS` 两常量改走 `config_file`（加载 / 保存 / mtime 惰性重载全部自动跟随）；`seed_main_agent` 返回值（读侧本地优先，**播种仍写全局**、不覆盖本地独立主声明）；chat.py 两处 mcp 连接（`.mcp.json` 项目级原有职责不变——repo 覆盖是新增一层）；/agents 管理页 `_main_` 保存（缺省 auto=写跟随读；**2026-10-06 三态化**——PUT `save_to` local/global 显式选落点 + `DELETE /api/agents/_main_/local` 删本地份回退全局，note 动态标注落点，见 [agents-admin · 三态保存](../features/agents-admin.md)）。

**用途：多实例角色化的配置隔离**——每个角色实例（游戏组网的导演 / 多媒体等 repo）各持自己的四件套，认知（persona/assembly）与配置（模型/参数/MCP）双隔离，`~/.agt/` 全局只是无本地时的兜底。详见 [multi-instance · 配置 repo 级覆盖](../architecture/multi-instance.md)。

**注意**：`ensure_lsp` 的持久化仍固定写 `~/.agt/mcp.json`（lsp_manager `_GLOBAL_MCP`，设计如此「不写 cwd」）——repo 级 `.agent/mcp.json` 存在的实例**读不到后装的 LSP 条目**（本地整份遮蔽全局）。

验证（2026-08-31）：临时 cwd 带 `.agent/` 本地文件 → MODELS 只见本地条目（default 取本地）、settings 本地读（utility_model/max_level 本地值）、seed_main_agent 返回本地 main.yml；无本地对照 → 全局路径（现状完全不变）。8+1 项全过。

## 设置页配置来源切换：生效份 / 全局 / 本地（2026-08-31，commit ad0f385）

repo 级覆盖（上节）落地的是「**读侧自动**本地优先」；本节补**UI 显式选择**（用户裁定 2026-08-31 ·「设置页保存和读取时需要能选用全局还是本地」，commit ad0f385）——WebUI 设置弹窗（⚙️）顶部新增「配置来源」切换条：

```
配置来源：[生效份] [🌐 全局 ~/.agt] [📦 本地 .agent]   📦 本地覆盖生效中（徽章）
```

**三模式语义**：

| 模式 | 读取 | 保存 |
|---|---|---|
| **生效份**（默认，现状） | 自动本地优先 + 显示覆盖徽章（active_scope=local 时） | 写生效份 + 热应用（reload / apply_config） |
| **🌐 全局** | 显式载入 `~/.agt/` 那份的**原始文件视图**（模型卡片 + settings） | 写全局——**若本地覆盖生效中则存档备用、不热应用**（保存提示明确说明） |
| **📦 本地** | 显式载入 `.agent/` 覆盖份（不存在时提示「保存将新建」） | 写本地 + 若即生效份则热应用 |

**实现三层**：

| 层 | 内容 |
|---|---|
| src/config.py | **六个 scoped 函数**：`config_file_scoped(name, scope="auto")`（auto=`config_file` 现状 / local=强制 `<cwd>/.agent/` / global=强制 `~/.agt/`）+ `active_scope(name)`（本地文件存在='local' 覆盖生效中，否则 'global'）+ read/save × models/settings 四个 scoped 读写——**非生效份只落盘、不进运行时** |
| src/server.py | WS `get_config`/`set_config` 接受 scope；local/global 时返回 **`config_scoped` 事件**（该份原始 models+settings + active 标注，与 auto 的运行时视图分开）。REST `/api/models` GET/PUT 接受 scope（auto 响应附 `active` 字段，向后兼容） |
| src/static/index.html | scope-bar 切换条（`setCfgScope`/`cfgScope` 状态）+ 读取/保存全链带 scope + `fillSettingsForm(v)` 抽取共用——auto 的运行时视图与 scoped 的文件原始视图同一填表函数 |

**保存语义关键**：显式写**非生效份**只落盘不热应用——「改了 `~/.agt/` 但 `.agent/` 覆盖生效中」的存档备用场景由保存提示明确说明，避免「写了却看似没生效」的困惑；写生效份照旧走现状通道（保存后 reload + apply_config 热应用）。

验证（2026-08-31）：node --check + 9 项结构断言全过；**`/restart` + Ctrl+F5** 后生效。

用途与角色实例组网见 [multi-instance · 配置 repo 级覆盖](../architecture/multi-instance.md)——10d717e（读侧自动优先）+ ad0f385（UI 显式选择）拼成完整闭环：角色实例（游戏组网的导演/编剧/多媒体）可在各自 repo 的 WebUI 里直接管理自己的配置，也能查看/编辑全局兜底份。

## 设置页页签化与保存链路收口：五 tab + 单保存按钮（2026-11，commits f6d48cc + 05ece4f + 0cfa586）

**页签化（f6d48cc）**：WebUI 设置从 ⚙ 弹窗升级为独立页 **`/settings`**，五个 tab：

| tab | 内容 |
|---|---|
| 模型管理 | models.json 卡片编辑（模型卡片 / token 轮换 / thinking 三态等，原功能平移） |
| 运行时 | settings.json 运行时参数 + **调用场景表**（见 [call-scenes](../features/call-scenes.md)） |
| MCP | mcp.json 连接管理（见 [mcp-config](../features/mcp-config.md)） |
| 其它 | 其余杂项设置 |
| RAG 文档库 | RAG 管理页整体并入（原 `/rag` 独立页签，见 [rag · 管理入口迁移](../features/rag.md)） |

**双保存按钮互相覆盖根治（05ece4f）**：运行时 tab 此前有**两个保存按钮**（上方调用场景表一个、下方运行时参数一个）——各自提交、**后保存的覆盖先保存的**。根治：合并为**单按钮「💾 保存运行时（含上方场景表）」**，一次提交两块内容；配套 **settings 读写链路收口**——src/config.py 改动态解析，消 import 时锚定的分裂（`config_file` 锚定语义见上节，动态化后读写不再分叉）；`scenarios` 键支持 scope（随「配置来源切换」读/写对应份，与 models/settings 同语义）。

**RAG 过渡按钮摘除（0cfa586）**：页签化时 fabDock 留的过渡按钮 📚 `btnRag`（指向 `/settings#rag`）被用户发现残留，摘除；rag.html 无引用随删；**`/rag` 老地址保留 302 重定向**防书签断裂——RAG 管理入口收敛为 ⚙ 设置 → RAG 文档库 tab。见 [fab-dock · 后记七](../features/fab-dock.md)。

## thinking 三态：bool 开关与档位字符串（GLM 始终思考模型，2026-08-31，commit 99f3bca）

**背景（用户提案 2026-08-31，commit 99f3bca）**：GLM 类「始终思考」模型（glm-5.x coding 系）对 `enable_thinking` 参数直接 **400 code 1210**「该模型始终思考，不支持关闭思考；请使用 low、high 或 max」——provider 的 thinking 不该是 true/false 复选框，而是关/开/档位多选。落地为**三态**（models.json 条目 `"thinking"` 键）：

| `"thinking"` 值 | 请求发射（`extra_body`） | 适用 |
|---|---|---|
| `false`（缺省） | 不发任何参数 | 能力关（utility 短调用；对 GLM 始终思考模型也安全——不发就不 400，但档位不可控） |
| `true`（旧语义） | `{"enable_thinking": true/false}`（false 也发——该类模型支持显式关） | Qwen/ModelScope 类开关型思考模型 |
| `"low"` / `"medium"` / `"high"` / `"max"`（档位字符串） | `{"thinking": {"type": 档位}}`，**enable_thinking 永不发** | GLM 类「始终思考」模型 |

**实现三层**：

| 层 | 内容 |
|---|---|
| src/llm_client.py | profile 解析出 `thinking_type`（档位字符串；非四档之一的 str 回退 None 走 bool 语义）。`_build_kwargs` 发射优先级：**per-node 档位（overrides `thinking_tier`）> profile 档位 > enable_thinking**——档位模式下 enable_thinking override（全局 `/config`、per-node bool）全部忽略；非档位模型也可被节点单独指定档位 |
| src/static/index.html | 模型卡片 thinking 复选框 → **六选下拉**（思考：关 / 开 / low / medium / high / max）+ badge 显示档位名（🧠 low；true 仍显 thinking）；旧数据 bool 完全兼容（true→开 / false→关） |
| src/assets/nodes_builtin/llm.py | llm(3) 节点 per-node `thinking` 支持档位字符串 → overrides `thinking_tier`（此前统一 bool 转换、档位会被吃掉），见 [workflow-hooks · llm 节点 thinking 档位](../architecture/workflow-hooks.md#llm3-节点-per-node-thinking-档位2026-08-31commit-99f3bca) |

**为什么要档位**：思考模型惯例配 `thinking: true` → 对 GLM 始终思考模型每次调用都发 `enable_thinking` → **必 400**（utility/回退链第一跳总是先炸一次再退避，8 月底 recap_gen 排障里反复出现的「utility 400『始终思考』」即此）。配档位后该条目改发 `thinking={"type":"low"}`——全局 `/config enable_thinking`、工作流 per-node thinking 打到它身上都不再触发 400，第一跳直接成功。

**操作**：`/restart` + Ctrl+F5，设置 → 模型管理把 GLM 条目（utility / glm-official）的 thinking 从「开」改成档位（如 `low`）。400 症状条目见 [ops · 常见错误对照](ops.md#常见错误对照)。

## 模型能力标志速查

| 场景 | 配置 |
|------|------|
| 长会话上下文压缩 | `max_effective_context_window`（不配=全量投影，长会话必爆） |
| DeepSeek 思考模型混用历史 | `requires_reasoning_in_history: true`（规则表已自动置位；profile 显式配置优先） |
| GLM 直连多 token | `token_rotate: false` + utility 分开条目 |
| GLM 始终思考模型（glm-5.x coding，2026-08-31） | `thinking` 配**档位字符串**（如 `"low"`）——发 `thinking={type:档位}`、永不发 enable_thinking（该参数 400 code 1210），见 [thinking 三态](#thinking-三态bool-开关与档位字符串glm-始终思考模型2026-08-31commit-99f3bca) |
| GLM glm-5.3（glm-official，2026-09-30 实锤） | 对话端点（chat completions）**不收图**——`content.type` 只允许 `['text']`（400 code 1210，与 thinking 的 1210 同码不同 message）；视觉是 glm-4v / glm-4.5v 系列的活。卡片保持 `vision: false`，历史图自动降文字占位（0.30.10+ 端点拒图自愈），见 [图片输入链路](../features/image-input.md) |
| Kimi K3（moonshot / modelscope 聚合，2026-09-01） | `temperature` 锁 **1**（API 硬约束）——规则表 fix 强制 + preset 条目 `param_lock` 双保险，见 [硬约束规则表](#provider-参数硬约束规则表base_urlmodel-预检查2026-09-01用户提案commit-8c2fc6c) |
| DeepSeek v4 缓存敏感（2026-08-29 实证；2026-09-05 断点细化） | **miss 单价 ≈ hit 的 30-50 倍**（GLM 仅 ~4 倍），长会话慎用大 prompt；**变化的 system 消息 → 全序列缓存断；tools 变化断点已细化（2026-09-05 探针）——tools 内部同样前缀匹配：尾部追加只付增量、修改第 N 个工具从它断到结尾（含全部 messages）**，动态注入必须 user role、改工具 schema 放新 session（见 [缓存行为实证](../architecture/context-engine.md#deepseek-缓存行为实证v3-位置敏感--v4-system-规范化2026-08-两代后端)、[工具 schema 断点实证](../architecture/context-engine.md#工具-schema-变化断点实证tools-内部前缀匹配--64-token-块对齐--冷节点全-miss2026-09-05双端点探针)）。多 token per-token 隔离嫌疑已否证（单 token 同样断），多 token 无需特殊配置。**经济学对策三件套（2026-08-30，commit 27fea56）：`fold_target_ratio: 0.5`（低——触发后压得狠、顶窗间隔长，升档即可消化、少大折叠）+ `detail_step: 0`（组间不衰减）+ `token_rotate: false`（sticky）**——方向见 [方向澄清](../architecture/context-engine.md#方向澄清为什么-deepseek-配低-ratio-才对升档断尾部小折叠断头部大2026-08)、机制见 [per-provider 参数](../architecture/context-engine.md#per-provider-缓存经济学参数fold_target_ratio--detail_step2026-08-30commit-27fea56用户提案)、触发线语义见 [触发线修复](../architecture/context-engine.md#触发线修复win-才是触发线winratio-是保留水位2026-08-30commit-304bc16) |
| DeepSeek in-history system 能力位（2026-09-12，spec s_eb14a8fd，commit `1dc8829`） | `in_history_system: true`——SYSTEM 段变化走**尾部 append**（前缀完整命中，实测 94.3%）而非头部 replace（全断 0%）；仅实测背书的 deepseek / deepseek-chat 已标，其余默认 false=归一化（现状行为），anthropic 顶层 system 形态天然不支持。归一化时机=毕业/折叠断点处清账（用户裁定），机制见 [system 段 append-not-replace](../architecture/context-engine.md#system-段-append-not-replace2026-09-12) |
| 聚合中转层（flatkey 等，2026-09-05 实测） | **缓存字段被中转剥掉（`cached_tokens` 恒 0）——无法观测也难以证明有缓存**，按「无缓存、全价」做预期管理；付费模型跑大上下文优先官方直连（DeepSeek 系 miss≈hit 数十倍，无缓存时代价一个量级），见 [断点实证 · flatkey](../architecture/context-engine.md#工具-schema-变化断点实证tools-内部前缀匹配--64-token-块对齐--冷节点全-miss2026-09-05双端点探针) |
| ModelScope 多号额度 | 默认预旋转（true），无需配置 |
| 视觉模型 | `vision: true`（read_file 读图片自动压缩到 2048 边长）。**端点拒图自愈兜底（2026-09-30，commit 5c852fc）**：卡片误标 true 但端点不收图 → llm_client 检测拒图错误自动降 vision 位 + 抛 `ImageUnsupportedError` → 投影重刷（图降文字占位）**同模型**重试，不再靠卡片配置正确、不再炸轮回退，见 [图片输入链路](../features/image-input.md) |

## 本地模型（llama-server，local-lfm 系列）

本地两个 llama-server 模型（CPU 部署）：`local-lfm`@8081（lfm2.5-2.6B，`--reasoning-format deepseek`）与 `local-lfm-vl`@8080（lfm2.5-vl-3B，`--mmproj` 已挂载）。2026-08 探针评估结论：**2.6B 有真 function calling + 可靠 JSON 提取**，适合攒批型 utility / 子 Agent 简单任务 / react demo；速度 18~38s/次是硬伤。**此前两个服务端坑均已修（2026-08 改启动脚本，重启生效）**：VL 视觉通道 500 → 启动命令加 `--mmproj`；thinking content 空 → 加 `--reasoning-format deepseek` 分离思考链（见 [启动脚本与坑的修复](local-models.md#启动脚本bat-三件套2026-08-起)）。残余注意：thinking 小模型短调用要留思考余量（`max_tokens` 抠太紧会被思考耗尽致 content 空）——**utility 场景已配 `thinking:false` 干脆不请求思考链（2026-08-30，commit e8ef64a，recap_gen 首个落地，~38s→~15s）**。完整能力矩阵与用途建议见 [本地模型评估](local-models.md)。

## 踩坑记录

1. **model id 必须逐字符核对**：`deepseek-ai/DeepSeek-V4-Pro-0813` 不存在（正确 id 无 -0813 后缀）→ BadRequestError 400 "has no provider supported"。用 /v1/models 接口核对
2. **429 insufficient balance**：ModelScope 按号限额，token 用尽报此错；限流轮换会自动切下一个（多 token 分摊）。**bigmodel 直连余额耗尽同样报此错**（2026-08-30 实测：utility 的 glm 通道欠费 → recap 等场景批量 429，319 条失败；充值或 `/config utility_model` 换通道）
3. **proxy 聚合端**：stats 里 model=proxy 的记录看不到真实路由——resp_model 字段（0.17.2+）按 `provider/回包模型` 分端点展示；旧数据用 tools/clean_llm_calls.py 清洗
4. **500/502/503**：InternalServerError 已纳入回退捕获（旧版漏掉会直接崩）——确认 agt ≥ 0.16.2
5. **改窗口配置后 live 进程不生效（0.22.2 修复，commit f57de5d）**：`max_effective_context_window` 是 llm 创建时固化进 session 的**副本**——`/reload models` 此前只刷 profile 不同步副本，毕业/折叠仍按旧窗口算（实测：改 700K 仍按 256K 档的 192K 目标线每轮毕业）。现四入口全同步（`/model` 切换 / `/reload models` / WebUI 保存模型配置 / `/config`），reload 输出 `· session 窗口已同步：…（折叠目标线 … tok）` 即生效；**直接改 models.json 文件后跑一次 `/reload models`（0.22.2+）或 `/restart`**。详见 [context-engine · 窗口值生命周期](../architecture/context-engine.md#窗口值生命周期llm-固化副本--改窗口四入口同步2026-08-29commit-f57de5d)
6. **工作流 LLM 节点的 model 是独立 `<model>` 标签，不是 `<param name="model">`（2026-08-30 误诊教训）**：type3 节点序列化形态见 workflow_xml.py 写侧——grep param 形态搜不到 ≠ model 未设置（曾据此错判 recap_gen「未设置→utility 兜底」，真实是 `<model>proxy</model>` → glm 429）。另编辑器改模型**不点保存不落盘**，「日志还是旧模型」先读磁盘 XML 再怀疑刷新。详见 [workflow-hooks · 双格式与热加载](../architecture/workflow-hooks.md#双格式与热加载)
7. **轮边界「每轮毕业」第二例：触发判据错用保留线（commit 304bc16 修复，用户诊断）**：`_plan_fold` 入口判据曾是 `est > win×fold_ratio`（把保留水位当触发线）——投影在 target~win 健康区间（如 400K 窗口下 280K~400K）**每轮升档毕业**。v0.22.3 语义定稿「ratio=保留水位非触发阈值」时文档写对了、代码未对齐，错位一个版本周期。修复后触发线=win 本身、触发后压到 win×ratio；未触发区间零动作纯追加（前缀缓存最优）。**排障口诀**：先看旁车 `proj_stats.json` 的 `win`/`fold_target`——窗口值错=踩坑 5（配置同步问题）；窗口值对还每轮毕业=本条（判据问题，升级 ≥ 修复版本）。详见 [context-engine · 触发线修复](../architecture/context-engine.md#触发线修复win-才是触发线winratio-是保留水位2026-08-30commit-304bc16)
8. **MODELS 启动时快照：新增 provider 条目运行时不知道 → LLM 节点静默回退（recap_gen 三轮排障收官；0d852a0 起 warning、85a41fd 根因修复）**：长寿进程启动于条目加入 models.json **之前** → 运行时 `get_profile(新键)` KeyError → 工作流 LLM 节点 `_get_llm` 静默回退 `ctx.llm`（utility）——表象「工作流选了 X、llm_calls 却全是 utility + 回退链」。**判别口诀：llm_calls.jsonl 没有一条 X 的记录 = 请求从未发出 = 换模型发生在请求前（get_llm 层）；有 X 记录（400/429）才是 provider 侧问题**。修复两步：0d852a0 回退打 warning（一眼定位）；**85a41fd 根因修复——`get_profile` 入口惰性 mtime 重载**（`_maybe_reload_models`：stat 一次开销可忽略，mtime 变了自动 `reload_models()`；`_MODELS_RELOADING` 重入保护防 reload 内部 get_profile 递归）——手改 models.json 加条目后**运行中进程下次取 profile 自动可见，无需 /reload models**。与坑 5 同源不同症状——坑 5 是已有条目的**窗口值**不同步，本条是**整条目缺失**（子进程测试全通、运行时不通的谜底）。详见 [workflow-hooks · `_get_llm` 静默 fallback 与 MODELS 惰性重载](../architecture/workflow-hooks.md#_get_llm-静默-fallback-加日志与-models-惰性重载根因修复2026-08)
9. **轮边界「每轮毕业」第三例：触发判定估算分子 fc=0 假想（commit 95f9a00 修复，用户报告「实测 381K<win 仍每轮毕业」）**：304bc16 已把判据改对（顶窗才触发），但入口估算仍硬编码 `_render_tiered_history(0)`（**假装零折叠渲染全部历史**）——对已折叠 session（fc=282）假想恒超线（856K vs 实际投影 320K），每轮 start_turn 进压力路径升档顺移，即使真实投影 336K 远低于 win=500K。修复：估算改用**实际生效折叠计划 `_planned_fold`** 渲染（fc=0 时两口径等价），验证 est 539,683 → 336,130 < 500K 零动作。**排障口诀补全（三案例）**：旁车 `win`/`fold_target` 值错=坑 5（窗口副本同步）；值对+判据错=坑 7（保留线当触发线）；**值对+判据对仍每轮毕业=本条（估算分子假想，升级 ≥ 修复版本）**。详见 [context-engine · 触发判定估算口径](../architecture/context-engine.md#触发判定估算口径fc0-假想--实际折叠计划2026-08-31commit-95f9a00用户报告)

## 模型 profile 活体刷新：进程字典唯一真相，reload 后存量客户端就地生效（2026-12-16，用户裁定，v0.35.24）

**问题（用户裁定 2026-12-16）**：`config.MODELS` 进程字典一直是唯一真相（`get_profile` 带 mtime 惰性重读），但 **LLMClient 构造时把 base_url/api_key 固化成副本**——设置页改模型信息后，已构造的客户端（主 `self.llm`、scenario_client 缓存、在跑的 sub-agent）看不到新值。`reload_models` 旧注释自证：「需重建实例」。

**机制（src/llm_client.py，commit 24fe55d）**：
- 进程级活体表 `_LIVE_CLIENTS`（弱引用集合 + `_LIVE_LOCK`）：auto-profile 客户端（`profile is None` 按卡名取档）构造后登记，GC 自动注销；显式 `profile=` 调用方（workflow/recap 自持生命周期）**不参与**；
- `LLMClient.refresh_profile()`：重取 profile → 与 `_applied_profile` 快照对比，变了才 `_apply_profile`（重建底层 client）；每客户端独立 `_profile_lock`；
- `config.reload_models()` 尾部调 `llm_client.refresh_live_clients()` 通知全体——**设置页保存 / `/reload models` / 磁盘 mtime 惰性检测**三条路径全覆盖。必须在 `_MODELS_MTIME` 更新之后调（否则刷新里的 `get_profile` 触发 `_maybe_reload_models` 递归，重入保护兜底）。

**on_switch 触发边界（重要）**：仅 **vision / window**（指纹两元素）变化才触发 `on_switch` 走手动切换同款路径（invalidate_projection / 档位重定）；纯换 base_url/api_key 不打扰档位建档。

**踩坑（施工轮自查抓到）**：`_auto_profile` 标记首版放在 `if profile is None:` 分支**之后**——那里 `None` 已被空 profile 兜底重赋成 dict，`profile is None` 恒 False 登记不上。必须**在 profile 解析前定格**。

**验证**：`test/test_profile_live_refresh.py` 5/5（存量刷新 / 显式不参与 / 模型删除保留旧 profile 不抛 / on_switch 触发边界 / GC 注销）；邻域回归 profile_fp_share 20/20、cache_boundaries 44/44。

**关联**：与「窗口值四入口同步」同族教训——固化副本型缓存的失效同步（[踩坑记录](#踩坑记录) 第 5 条，f57de5d）；models.json 惰性重载链见 [workflow-hooks · _get_llm 根因修复](../architecture/workflow-hooks.md)。

