"""chat.py —— 交互式 Agent（Step 8 强化版，AgenTank 比赛）。

在上一版基础上叠加：
  - 斜杠命令（/save /resume /list /config /tank …）
  - 分层上下文引擎（摘要 + 窗口融合，长会话不丢关键决策）
  - 长程自主（默认 50 步 + 软 token 预算，撑住"改→测→观→改"闭环）
  - AgenTank 原生工具（替代 curl 现写）

跑法：python chat.py
退出：quit / Ctrl+D ；运行中 Ctrl+C 第一次停当前任务（保留会话回到输入），第二次才退出。
"""
import os
import queue
import sys
import threading
import time
from pathlib import Path

# --- 包内扁平绝对导入自愈（2026-10-09 用户实锤：pip install -e . 后启动报
#     ModuleNotFoundError: No module named 'config'）---
# src/ 下模块互相用「扁平绝对导入」（import config / agent / paths …），平时靠
# src/__init__.py 把 src 目录注入 sys.path 兜住；但 src 以 namespace package /
# meta-path finder（pip 的 editable finder）等形态被加载、__init__.py 未被执行
# 时，这层注入缺席 → 入口第一行 import config 就断链。
# 入口自带一层幂等注入，启动不再依赖 __init__.py 是否被执行（任何安装形态通吃）。
_SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

# Windows 全进程树禁弹控制台窗（2026-10-23 用户报障：detached 实例下 git/taskkill/netstat
# 等控制台子程序周期弹黑窗）——最早安装（早于一切可能 spawn 的 import），幂等。
try:
    import nowin as _nowin  # noqa: F401
except Exception:
    pass


def _early_workspace():
    """--workspace <path>：hub 子进程拉起形态（p_a5937f79）——在任何重量级 import 之前
    chdir 到目标 workspace。real_tools.WORKSPACE / session.REPOS_DIR / config 等都在
    import 期快照路径，晚 chdir 就全指错了。失败静默（保持 cwd，后续正常报错）。"""
    try:
        a = sys.argv[1:]
        if "--workspace" in a:
            i = a.index("--workspace")
            if i + 1 < len(a):
                os.chdir(a[i + 1])
    except OSError:
        pass


_early_workspace()

import config
from agent import Agent
from agent_config import SKILL_TOOLS, load_rules, agents_summary, seed_default_agents, seed_default_skills
from background_tools import make_background_tools
from survey_tools import make_survey_tools
from endpoint_tools import make_endpoint_tools
from toollog import make_tool_log_tools
# wiki CRUD 十件套 + update_wiki 均不再内置：
#   - CRUD/章节四件套 → tools/builtin/wiki_tools.py（外置，真限界上下文）
#   - update_wiki 已删 → wiki_auto_maintenance 工作流直接 agent_prompt 派 wiki-updater
#     （reuse 复用 + caller=user 不唤醒主 Agent + wait_subagents 取报告）
from rag import LocalRAG, set_rag, ensure_rag, preload_async
from commands import CommandContext, build_default_registry, apply_config
from mcp_client import MCPManager, make_mcp_tools
from lsp_manager import make_lsp_tools
from multiagent import make_subagent_tools
from registry import AgentRegistry
from real_tools import REAL_TOOLS, LIGHT_TOOLS, WORKSPACE
from updater import start_background_check
from workflow import refresh_workflow_tools, make_workflow_mgmt_tools
from snapshots import SnapshotManager

def _rules_and_skills_section(workspace=WORKSPACE) -> str:
    """读取 .agent/ 下的 rules(始终生效) 和 skills 摘要 (渐进式披露)。"""
    parts = []
    rules = load_rules(workspace)
    if rules:
        parts.append("=== 规则（.agent/rules/，始终生效）===\n" + rules)
    # 默认 SYSTEM 模板本身不带技能清单（token 底噪）：清单经 main.yml 装配段的 {func:load_skills()}
    # 常驻（随包 main.yml 即含该段），另有 before_turn 钩子 skill_suggest 按需建议：
    # jev/LLM 判别 user_message 与技能的匹配 → 注入 name/description + read_skill/skill_equip 引导。
    # 外部 ~/.agents/skills/ 免激活生效，但只进清单的名字索引行（description 不进 SYSTEM）。
    # 全量清单（含全局未激活项）用 /skills 命令。
    agents = agents_summary(workspace)
    if agents:
        parts.append("=== 可用子 Agent（.agent/agents/，一次性）===\n"
                     "用 agent_prompt(name, 任务) 派给独立子 Agent 执行（实例即弃；过程回流本对话）：\n"
                     + agents)
    return ("\n\n" + "\n\n".join(parts)) if parts else ""




# ===== 可复用装配层（web/CLI 共用，消除两边装配漂移） =====

def init_rag(workspace):
    """同步强制重建 RAG 实例（/rag 页面保存配置后的热重建路径——server.py 调用）。
    启动期装载已改为【后台预热】（build_agent → rag.preload_async，模型加载秒级~十秒级
    不再阻塞启动）；本函数仅配置变更时同步用（force=True 无视 attempted 标志）。"""
    return ensure_rag(workspace, force=True)


def build_agent(mcp_mgr, *, on_event=None, snapshot_manager=None, verbose=True, workspace=WORKSPACE):
    """装配一个完整 Agent（web 与 CLI 共用）。
    mcp_mgr 须已连接（web 传模块级单例 / chat main 自建并连接后传入）；
    on_event/snapshot_manager 可注入；verbose 控制装配期打印。返回装配好的 agent。
    主 agent 元信息来自 ~/.agt/main.yml（assembly 清单 + hooks 声明 + model 覆盖），
    读不到时回退内置 SYSTEM 字符串 + 默认装配清单（保底不炸）。"""
    # RAG 后台预热（替代原同步 init_rag：模型加载秒级~十秒级不再阻塞启动）。
    # 外置件 tools/builtin/rag_tools.py 的 agt_register 也会触发 preload（幂等——
    # ensure 内部锁 + attempted 标志，双触发不重复加载）；这里显式调一次兜底外置件缺失的场景。
    preload_async(workspace)
    # 旧 .md 声明先迁移到 .yml（幂等；用户改过的 .md 优先成 .yml，不被随包模板覆盖）
    from agent_config import migrate_agents_md_to_yml
    migrate_agents_md_to_yml(workspace)
    # 播种默认子 Agent 模板（.agent/agents/，目标存在则跳过——迁移产物即存在）
    seed_default_agents(workspace)
    # 播种示例技能（.agent/skills/test-svc/——技能七件套最小范例，已存在则跳过）
    seed_default_skills(workspace)
    # 播种示例插件（.agent/plugins/——open-folder/feedback 等，2026-10-15 用户提案：
    # 实用功能作为插件 SDK 真实示例随包分发；已装同名插件不覆盖）
    try:
        from plugins import seed_default_plugins
        seed_default_plugins(workspace)
    except Exception:
        pass
    # 约定目录 README（tools/builtin、workflows、agents、skills、nodes…）：
    # 框架「这目录放什么/怎么扩展」一页文档播种到位——agent 一看目录就知道能放什么、怎么写
    from agent_config import seed_dir_docs
    seed_dir_docs(workspace)
    # 首启 .gitignore 追加（用户提案 2026-10-24）：播种产物 + 运行时目录 → git status 干净
    try:
        from agent_config import ensure_gitignore
        _gi_note = ensure_gitignore(workspace)
        if _gi_note and verbose:
            print(f"[seed] {_gi_note}")
    except Exception:
        pass
    # 主 agent 元信息：~/.agt/main.yml（首次播种随包 src/assets/main.yml；用户可编辑）
    from agent_config import seed_main_agent, load_agent_yml
    main_yml = seed_main_agent(workspace)
    asm_plan = None
    hook_specs = None
    main_fb = None
    try:
        meta, _ = load_agent_yml(main_yml)
        if meta:
            from multiagent import _parse_assembly, _parse_hooks, _parse_agent_fallback
            asm_plan = _parse_assembly(meta)
            hook_specs = _parse_hooks(meta)
            if (meta.get("model") or "").strip():
                # 首模型以会话存档 meta.provider 为准（WebUI 下拉框 / /model 选择随会话走，
                # 用户裁定 2026-11-18：yml 的 model 字段退役，写了也忽略）
                import logging as _lg
                _lg.getLogger("agt.chat").info(
                    "main.yml 的 model 字段已废弃（首模型以会话存档为准，用户裁定 2026-11-18），已忽略")
            main_fb = _parse_agent_fallback(meta)
    except Exception as e:
        if verbose:
            print(f"[main.yml] 读取失败（{e}），回退随包 assets/main.yml 装配")
    # 快照管理器（默认装；web 可传自己的）
    snap = snapshot_manager or SnapshotManager(workspace)
    # Agent 注册表（多 Agent 协作通信的寻址基础）
    agent_registry = AgentRegistry()

    if asm_plan is not None:
        # v2：persona 在 assembly text: 项里，system 参数传空（_seg_msgs_system 空则跳过）
        agent = Agent(system="", tools=REAL_TOOLS,
                      model_name=None,   # 首模型以会话存档为准（yml model 字段已退役，用户裁定 2026-11-18）
                      enable_thinking=True, token_budget=0,   # max_steps 不传 → 构造读 settings.json
                      # （出厂默认 200，用户裁定 2026-11-15；此前硬编码 50 是「改了又变回 50」的病灶）
                      verbose=verbose, on_event=on_event, snapshot_manager=snap,
                      registry=agent_registry)
        agent.session.set_assembly_plan(asm_plan)
        agent.session.hook_specs = hook_specs if hook_specs is not None else {}
    else:
        # 回退（~/.agt/main.yml 损坏/读不到）：直接读随包 src/assets/main.yml 的 assembly——
        # 单源（用户裁定 2026-09-16：删掉 chat.py 里手工维护的 SYSTEM 副本，它曾与播种源漂移；
        # 随包文件随版本发布恒可解析，保底不炸）。仍失败则空 system + 默认装配兜底。
        _fb_plan, _fb_hooks = None, {}
        try:
            _meta, _ = load_agent_yml(Path(__file__).resolve().parent / "assets" / "main.yml")
            if _meta:
                from multiagent import _parse_assembly, _parse_hooks
                _fb_plan = _parse_assembly(_meta)
                _fb_hooks = _parse_hooks(_meta) or {}
        except Exception as _e:
            if verbose:
                print(f"[main.yml] 随包 assets/main.yml 读取失败（{_e}），空 system 兜底")
        agent = Agent(system="", tools=REAL_TOOLS,
                      model_name=None,   # 同上：首模型以会话存档为准
                      enable_thinking=True, token_budget=0,   # max_steps 不传 → 构造读 settings.json
                      # （出厂默认 200，用户裁定 2026-11-15；此前硬编码 50 是「改了又变回 50」的病灶）
                      verbose=verbose, on_event=on_event, snapshot_manager=snap,
                      registry=agent_registry)
        if _fb_plan is not None:
            agent.session.set_assembly_plan(_fb_plan)
            agent.session.hook_specs = _fb_hooks
    # main.yml 声明了 fallback 时覆盖全局 settings（未声明=走 /model、WebUI 配的全局链）
    if main_fb is not None:
        agent.llm.set_fallback(main_fb[0], main_fb[1])
        # react 主调用的链也认这份声明（2026-09-16 修：此前只设了实例链（非 react 用），
        # agent._declared_fallback 恒 None → react 链退化为 [当前模型] 单元素，
        # glm 429 时直接"回退链耗尽"（用户实测 14:30:53 日志 tried=['glm-official']）——
        # 与 _reload_main_dsl 里的赋值对齐（那边只在 mtime 变化时跑，首轮前不设）。
        try:
            agent._declared_fallback = list(main_fb[0])
        except Exception:
            pass
    # 热重载锚点（用户提案 2026-09-07）：记录 main.yml 路径+mtime——
    # 每轮 run 开始 _reload_main_dsl 检测变更，改 DSL 免 /restart
    import os as _os
    agent._main_yml_path = main_yml
    agent._main_yml_mtime = _os.path.getmtime(main_yml) if _os.path.isfile(str(main_yml)) else None
    # 绑 mcp_mgr / workspace 到 agent，供 /web 等命令复用
    agent.mcp_mgr = mcp_mgr
    agent.workspace = workspace

    # session 语义召回层：配了 embed 模型就建 SessionVectorStore 并注入 session；
    # 没配（from_config 返回 None）→ session.vec_store 保持 None，recall 自动退回子串。
    # 【后台线程装载】：先 ensure_rag 等 RAG 预热完成（_build_embedder 共享其 embedder，
    # 省一份模型内存——此前 LocalRAG 与 session_vec 各建一份 bge 双倍内存）；启动不阻塞。
    # 预热完成前的最初几轮 recall 走子串匹配（vec_store=None 的既有降级路径），随后自动就绪。
    def _init_session_vec():
        try:
            from config import load_rag_config
            cfg = load_rag_config(workspace)
            if not (cfg.get("session_index_enabled") or cfg.get("enabled")):
                return   # session_index_enabled 显式开，或文档 RAG 已 enabled（隐含配了 embed）才建
            ensure_rag(workspace)   # 等预热（幂等；RAG 未启用时快速返回 None → 下方自建）
            from session_vec import SessionVectorStore
            sv = SessionVectorStore.from_config(workspace, cfg)
            if sv is not None:
                agent.session.vec_store = sv
                st = sv.stats()
                print(f"[session_vec] 已启用语义召回：{st['turns']} 轮 / {st['sessions']} 会话已索引"
                      f"（embedder {'共享自 RAG' if getattr(sv.embedder, '__class__', None).__name__ == '_CachedEmbedder' else '独立'}）")
        except Exception as e:
            print(f"[session_vec] 未启用（{e}）— recall 将用子串匹配")
    threading.Thread(target=_init_session_vec, daemon=True, name="session-vec-init").start()

    # 任务指引 provider：每轮从磁盘重读 AGENTS.md/rules/skills/子Agent（不再创建时烤进 SYSTEM）。
    # 用户改这些文件 → 任意 session、当轮即生效；SYSTEM 只留稳定框架，task-guidance 紧随其后由 provider 注入。
    def _task_guidance():
        sections = []
        rs = _rules_and_skills_section(workspace)
        if rs:
            sections.append(rs)
        for _name in ("AGENTS.md", "AGENT.md"):
            p = workspace / _name
            if p.exists():
                sections.append("=== 任务指引（当前目录 AGENTS.md，用户可自行编辑）===\n"
                                + p.read_text(encoding="utf-8").strip())
                break
        return "\n\n".join(sections) if sections else None
    agent._task_guidance_provider_fn = _task_guidance
    agent.session._task_guidance_provider = _task_guidance

    agent.tool_groups = {t.name: "内置" for t in REAL_TOOLS}  # 内置工具(real+light)标注来源

    def _reg(tools, group):
        """注册一组工具并标注来源模块（已注册的同名只更新 group，不重复注册）。"""
        for t in tools:
            if t.name not in agent.tools:
                agent.tools.register(t)
            agent.tool_groups[t.name] = group

    _reg(LIGHT_TOOLS, "内置")                       # 轻量工具补注册（REAL_TOOLS 已在构造时注册）
    # 外置脚本工具（tools/ 与 .agent/tools/ 的 agt_register() 声明）：register_or_replace——
    # 同名覆盖内置（用户定制覆写机制）；改脚本用 /reload tools 热加载，不需要 /restart
    from script_tools import attach_script_tools, make_hot_reload_tools
    _stb = attach_script_tools(agent.tools, agent=agent)
    for t in _stb:
        agent.tool_groups[t.name] = getattr(t, "group", "") or "脚本"   # 描述符 group 优先（如 wiki）
    _reg(make_hot_reload_tools(agent), "脚本")   # reload_hot：钩子工作流/Agent 改插件后热生效
    # 多 agt 实例组网：remote_* 工具组。连接表持久化在【session 存档】（extra_state.remote_servers
    # ——2026-09-18 二轮裁定：跟 session 走，切会话=切组网、新会话空表；恢复在 set_session →
    # restore_runtime_state → restore_servers；旧全局 settings 份仅作一次性迁移源）。server_id
    # 路由在 Agent._exec_tool（工具执行统一入口），SYSTEM 清单由 {func:load_remote_instances()} 注入。
    from remote_tools import make_remote_tools
    _reg(make_remote_tools(agent), "远程实例")
    _reg(mcp_mgr.get_tools(), "MCP")
    _reg(make_subagent_tools(agent), "子Agent")
    # 钩子副作用工具（hook_write）：recap_gen 等钩子工作流经 hook_ctx 组装 payload 调它回写——
    # 回写从引擎特判移到工作流数据流（用户提案：多钩子共存时"以谁为准"由工作流显式决定）
    from multiagent import make_hook_side_effects
    _reg(make_hook_side_effects(agent), "钩子")
    # doctor 诊断工具族（2026-10-16 用户裁定）：BadRequest 数据诊断修复 Agent 'doctor' 专用——
    # 挂主 Agent 工具箱，tools:"" 的子 Agent 自动继承（doctor 由此获得）；_bg 失败分支按
    # "回退链不可用"特征自动派 doctor。四件套 req_inspect/req_probe/req_patch/req_resume。
    # doctor 四件套已收敛为 doctor 专属（实例化注入，用户裁定 2026-10-16）
    _reg(SKILL_TOOLS, "技能")
    # 有状态工具族（计划/施工方案/记忆召回/会话/钩子）由 agent_bound_tools 工厂表驱动——
    # 单一事实源（p_c0eebb19 步 2）：子 Agent 侧 rebind 用同一张表按实例重建。
    from agent_bound_tools import register_agent_bound_groups
    register_agent_bound_groups(agent, _reg)
    _reg(make_survey_tools(agent), "用户交互")
    from survey_tools import get_human_step_tools
    _reg(get_human_step_tools(agent), "人在环")
    _reg(make_endpoint_tools(agent), "自定义端点")   # serve_endpoint 三件套（2026-11-16：agent 给运行中服务动态挂 /custom/* 路由）
    # ltm 五件套与 download 两件套由外置件提供（tools/builtin/ltm_tools.py / download_tools.py，
    # attach_script_tools 注册；ltm 工具经 ensure_ltm 单例与注入 provider 共享实例）
    _reg(make_tool_log_tools(agent), "工具日志")
    _reg(make_background_tools(agent), "后台/调度")
    # 后台任务（run_python/run_shell 超时转后台）完成通知链：
    # real_tools._bg_reader 进程退出 → agent._on_bg_task_done → inbox 唤醒（一次性任务无套娃）
    import real_tools as _rt_mod
    _rt_mod.set_bg_notify(agent._on_bg_task_done)
    # wiki CRUD/章节四件套由外置件提供（attach_script_tools 已注册，group=wiki）；
    # update_wiki 已删除——wiki_auto_maintenance 工作流用 agent_prompt 直接派 wiki-updater
    # rag_query 由外置件 tools/builtin/rag_tools.py 提供（attach_script_tools 已注册，
    # group=rag）；其 agt_register 触发模型后台预热
    _reg(make_workflow_mgmt_tools(workspace), "工作流管理")
    ok, broken = refresh_workflow_tools(agent.tools, workspace, agent)
    for t in agent.tools:                         # refresh 注册的 wf_* 标"工作流"
        if t.name.startswith("wf_"):
            agent.tool_groups[t.name] = "工作流"
    # 两个配置路径都交给 reload_mcp_server：server 可能只在 repo .mcp.json，也可能只在
    # 全局 ~/.agt/mcp.json（如 scnet）——逐个找同名 server 重连（2026-09-14·用户改 SCNet 用户名后发现）
    # 传 agent：重连后**同步工具进工具箱**（新增/删除的 MCP 工具立即生效，无需 /restart）
    _reg(make_mcp_tools(mcp_mgr, [str(workspace / ".mcp.json"),
                                  str(config.config_file("mcp.json"))], agent), "MCP管理")
    _reg(make_lsp_tools(agent, mcp_mgr), "LSP")
    from workflow_debug_tools import make_workflow_debug_tools
    _reg(make_workflow_debug_tools(agent), "工作流调试")
    from restart_tools import make_restart_tools
    _reg(make_restart_tools(agent), "生命周期")
    # 引擎级插件（插件 SDK，2026-10-14 用户提案）：.agent/plugins/ + ~/.agt/plugins/ 的
    # backend.py setup(api) 注册工具/命令/路由/钩子；失败隔离（单插件异常不炸启动）。
    try:
        import plugins as _plugins
        _pl_msg = _plugins.load_plugins(agent, workspace)
        if verbose and _pl_msg:
            print(_pl_msg)
    except Exception as _e:
        if verbose:
            print(f"[plugins] 加载失败（跳过）：{_e}")
    if verbose:
        if ok:
            print(f"已加载工作流 {len(ok)} 个：{', '.join(ok)}")
        if broken:
            print(f"⚠️ {len(broken)} 个工作流加载失败：{broken}")

    # 加载持久化运行时设置（回退链/策略/max_steps/temperature/enable_thinking 等；~/.agt/settings.json）
    saved = config.load_runtime_settings()
    if saved:
        for line in apply_config(agent, saved):
            if verbose:
                print(line)
    # 统一辅助模型（utility_model 未配=主模型）：retrieval_llm 指向 utility_client
    # （RAG 检索抽关键字/精排用；recap/工作流 LLM 默认也走同一个 utility_client）
    try:
        agent.retrieval_llm = agent.utility_client()
    except Exception:
        agent.retrieval_llm = agent.llm
    # 前端日志面板通道：llm_client 的 WARNING/ERROR（回退/限流/截断/空响应等）转发为 llm_log 事件，
    # 经 broadcast（带 agent_id）推到 WebUI 日志面板——此前这些只进 log 文件，用户看不到。
    try:
        from llm_client import set_log_sink
        set_log_sink(lambda lvl, txt, scene="", _a=agent:
                     _a._emit({"type": "llm_log", "level": lvl, "text": txt, "scene": scene or ""}))
    except Exception:
        pass
    # main.yml services：主 Agent 依赖服务（2026-10-06 用户问诊补齐——与子 Agent 实例化拉起对称）。
    # 幂等（ServiceManager 同名温和拒绝）；启动期拉起，进程生命周期内常驻。
    try:
        from multiagent import _ensure_agent_services
        from agent_config import seed_main_agent, load_agent_yml
        _mm, _ = load_agent_yml(seed_main_agent(workspace))
        _ensure_agent_services(_mm, agent)
    except Exception:
        pass
    return agent


def get_snapshot_list(session):
    """收集 session 里所有快照点（供 /snapshot list 与未来 web UI）。
    同 sha 去重（留首次出现），返回 [{idx, sha, user_message}]。"""
    seen = set()
    items = []
    for i, t in enumerate(session.turns):
        sha = getattr(t, "snapshot_sha", "") or ""
        if not sha or sha in seen:
            continue
        seen.add(sha)
        items.append({"idx": i, "sha": sha, "user_message": getattr(t, "user_message", "")})
    return items


def restore_snapshot(agent, sha, git_policy="block", soft=False):
    """检查点回溯：还原工作区文件树 + 截断对话。
    返回被截那轮的 user_message；snapshot_manager 未装或 sha 不存在返回 None。

    soft=True（用户提案 2026-10-11）：只回滚会话（对话截断），不动工作区文件、不动 git——
    该轮产生的代码/文件改动全部保留（改动是好的、只是对话想换个思路重来时用）。
    soft 模式跳过：git 撞车检测（不碰 git 无撞车可言）、snapshot_manager.restore（文件恢复）、
    fs 基线重扫（文件没变）。对话截断（restore_to_snapshot）与广播/落盘与常规路径完全一致。

    撞车检测（用户提案 2026-09-06，soft 时不适用）：目标轮记录的用户真仓库 HEAD ≠ 当前 HEAD
    = 检查点之后有 git 提交。回溯会造成「session 在过去、git 历史在未来」——
    之后任何 add -A 提交都会把回溯差异整笔提交。git_policy：
      block（默认）→ 抛 RuntimeError（带提交清单与处置指引），回溯不生效
      reset        → git reset --hard 到检查点时刻的 HEAD（被退提交在 reflog 可找回；
                     若已 push 过，之后需 push --force），随后正常回溯"""
    if agent.snapshot_manager is None:
        return None
    if not soft:
        target_head = agent.session.git_head_at_snapshot(sha)
        if target_head:
            from snapshots import user_repo_head, git_log_between, user_repo_reset_hard
            cur_head = user_repo_head(agent.snapshot_manager.workspace)
            if cur_head and cur_head != target_head:
                log = git_log_between(agent.snapshot_manager.workspace, target_head, cur_head)
                n = len([l for l in log.splitlines() if l.strip()])
                if git_policy != "reset":
                    raise RuntimeError(
                        f"检查点之后有 {n} 笔 git 提交，回溯会与 git 历史撞车（session 回到过去、"
                        f"HEAD 还在未来——之后 add -A 会把回溯差异整笔提交）：\n{log}\n"
                        f"处置：① 重新执行并带 --git reset（真仓库 HEAD 一并退到 {target_head[:10]}）；"
                        f"② 手动 git reset --hard {target_head[:10]} 后再回溯；③ 放弃回溯")
                user_repo_reset_hard(agent.snapshot_manager.workspace, target_head)
        agent.snapshot_manager.restore(sha)
        # 回溯后重扫基线（用户提案 2026-09-23）：restore（git restore/reset --hard）会重写内容
        # 有差异的文件 → mtime 全刷新；而 agent._fs_snap 还持有回溯前的旧快照 → 下一次工具调用
        # 的变更检测（_diff_snapshots 纯 mtime 对比）会把被恢复的文件全部误报 modified
        # （「本轮变更文件=全仓」）。回溯完成即把当前树重扫为最新基线——下一轮从零起步。
        try:
            from agent import _workspace_snapshot
            agent._fs_snap = _workspace_snapshot()
        except Exception:
            agent._fs_snap = None   # 兜底置空：下次工具调用现扫（语义等价）
    else:
        try:
            from agent import _workspace_snapshot
            agent._fs_snap = None   # soft 不动文件：置空让下次工具调用现扫（基线语义不变，防误报 modified）
        except Exception:
            pass
    return agent.session.restore_to_snapshot(sha)


def rewind_session_only(agent, count: int):
    """仅回溯会话（2026-12-17 用户提案：enable_snapshots=false 时 /rewind 的降级形态）——
    截断最近 count 轮对话（落盘重写与常规回溯同链路），不动工作区文件、不动 git。
    返回被截那轮的 user_message；无轮可截返回 None。"""
    turns = agent.session.turns
    n = len(turns)
    if n == 0:
        return None
    count = max(1, min(count, n))
    return agent.session.restore_to_turn_index(n - count)


def _install_signal_handlers(agent, work_q):
    """注册信号兜底：收到 SIGTERM/SIGHUP/SIGBREAK（kill / 关终端）时，让正在跑的
    agent.run 中断 + work_q 喂 None，把异常退出也导流到 finally，从而清理 start_service
    启的后台子进程，防孤儿。SIGINT(Ctrl+C) 保持默认 KeyboardInterrupt（本身就走 finally）。"""
    import signal

    def _on_sig(signum, frame):
        try:
            agent._stop_flag = True    # 让正在跑的 agent.run 尽快中断
        except Exception:
            pass
        try:
            from real_tools import stop_agent_processes
            stop_agent_processes(agent)   # 连带终止 run_python/run_shell 子进程
        except Exception:
            pass
        work_q.put(None)               # 让 _run_loop 退出 → finally 清理

    sigs = [signal.SIGTERM]
    for name in ("SIGHUP", "SIGBREAK"):
        s = getattr(signal, name, None)
        if s is not None:
            sigs.append(s)
    for s in sigs:
        try:
            signal.signal(s, _on_sig)
        except (ValueError, OSError):
            pass   # 必须主线程注册；非主线程/不支持则跳过


# 后台泵跳过的来源（2026-11-27 用户裁定：/pending -each 逐条成轮）：逐条型 pending 不走后台泵——
# 留在 inbox 由 run 轮末逐条弹出；agent 空闲时泵投 pending_each 触发项唤醒一轮。
_INBOX_PUMP_SKIP = frozenset({"pending_each"})


def _make_inbox_pump(agent, work_q, state):
    """inbox → work_q 的后台泵线程体（web_main / cli_main 共用，2026-11-27 抽出）。
    常规条目：弹出即投 work_q（("background", item)——worker 批合并）。
    逐条型 pending（source=pending_each）：跳过不弹；仅当 agent 空闲且 inbox 里有此类条目时投一个
    ("pending_each", None) 触发项——worker 取一条逐条 pending 原文开一轮（不合并），run 轮末会
    继续消费剩余的逐条条目。触发项取不到条目时空过（重复触发无害）。"""
    import logging as _lg
    _il = _lg.getLogger("agt.chat")

    def _pump():
        while True:
            item = agent.pop_inbox(skip=_INBOX_PUMP_SKIP)
            if item:
                _il.info("inbox_thread: (%s) %s → work_q", item[0], (item[1] or "")[:60])
                work_q.put(("background", item))
            elif not state.get("busy") and agent.count_pending_each():
                work_q.put(("pending_each", None))
                time.sleep(0.2)   # 给 worker 取走触发项并置 busy 的时间（防重复投）
            else:
                time.sleep(0.2)
    return _pump


def _worker(agent, work_q, registry, state):
    """后台 worker：串行消费 work_q，跑 agent.run / task / background。
    维护 state(busy/started/desc) 供主线程心跳。agent verbose=False（事件经 on_event
    入 event_q，由主线程 _render_loop 渲染）；本线程只发命令/提示类 print——与主线程
    事件渲染基本不并发（跑命令时 agent 未在跑、无事件；agent.run 期间本线程不 print）。
    外层 BaseException 捕获（2026-09-04·8103 拉起即退排查）：worker 无声死亡时此前
    只剩"再见！"一行，死因（哨兵/异常/信号）无迹可查——现在全部留痕。"""
    import traceback as _tb
    try:
        while True:
            item = work_q.get()
            if item is None:
                print(f"\n[worker] 退出哨兵到达（正常退出路径：信号处理器/exit/restart 命令）。"
                      f"排队残留: {work_q.qsize()}", flush=True)
                break
            kind, payload = item[0], item[1]
            _imgs = item[2] if len(item) > 2 else []   # 三元组 (kind, payload, images)；二元组兼容
            state["kind"] = kind
            state["started"] = time.time()
            # busy 只标"真跑任务"的项（2026-10-16 修复）：斜杠命令是瞬时的，若在 dispatch 前
            # 设 busy=True，命令自身读 state["busy"] 会读到 True（/status 恒显示 busy=True 的
            # 假象——9637 终验实锤：worker 已空闲等活、/status 仍报 busy=True）。
            _is_cmd = (kind == "user" and isinstance(payload, str) and payload.startswith("/"))
            if not _is_cmd:
                state["busy"] = True
            state["answered"] = False   # answer 后收尾期不再误判插话（server._broadcast 置 True）
            try:
                if kind == "task":
                    # task（工作流调试/RAG 建库）单独跑，不合并
                    state["desc"] = "工作流调试/RAG 建库"
                    payload()
                elif kind == "user" and payload.startswith("/"):
                    # 斜杠命令：即时分发，不合并、不进 agent.run
                    state["desc"] = payload[:40]
                    registry.dispatch(payload, CommandContext(agent=agent, work_q=work_q, state=state))
                elif kind == "pending_each":
                    # /pending -each 的空闲触发项（2026-11-27 用户裁定：逐条成轮）：取一条逐条 pending，
                    # 原文开一轮（不批合并、普通 user 气泡）；run 轮末会继续消费剩余的逐条条目。
                    # 取不到（已被轮末弹走）→ 空过。
                    _it = agent.pop_pending_each()
                    if _it is not None:
                        state["desc"] = (_it[1] or "")[:40] or "(pending)"
                        agent.run(_it[1], _msg_source="")
                else:
                    # user(普通文本) / background：drain 期间累积的同类项，合并成一批一次 agent.run
                    batch = [item]
                    while True:
                        try:
                            nxt = work_q.get_nowait()
                        except queue.Empty:
                            break
                        if nxt is None:
                            work_q.put(None)   # 退出哨兵放回，本轮处理后退出
                            break
                        nk, np_ = nxt[0], nxt[1]
                        # task / 斜杠命令 / 逐条 pending 触发项不能合并进 agent.run：放回队尾停止 drain
                        if nk == "task" or nk == "pending_each" or (nk == "user" and np_.startswith("/")):
                            work_q.put(nxt)
                            break
                        batch.append(nxt)
                    # 消费点对账 A（2026-11 治双消费）：wait_subagents 已交付的 sub-agent
                    # 回执副本可能被 _inbox_thread 抢跑进 work_q（多 agent 去重删 inbox 扑空）
                    # ——worker 消费前（_merge_batch 前）过滤拦截丢弃，这是去重扑空的补口；
                    # 正常后台消息 / 其它 source（schedule/service_exit/bg_task）不受影响。
                    # 过滤后批空 → continue（不空跑一轮 agent.run）。
                    import logging as _lgf
                    _kept = []
                    for _it in batch:
                        if (_it[0] == "background" and len(_it) > 1
                                and agent.is_consumed_subagent(_it[1][0])):
                            _lgf.getLogger("agt.chat").warning(
                                "消费点对账(worker)：丢弃已交付的 sub-agent 回执副本（%s），防双消费", _it[1][0])
                            continue
                        _kept.append(_it)
                    batch = _kept
                    if not batch:
                        continue
                    user_msg, seeds, first_src, _batch_imgs, _blocks = _merge_batch(batch)
                    if not user_msg and not seeds:
                        continue
                    state["desc"] = user_msg[:40] or "(后台事件)"
                    agent.run(user_msg, images=_batch_imgs or None, _seeds=seeds or None,
                              _msg_source=first_src, _blocks=_blocks or None)
            except Exception as e:
                import logging as _lg
                print(f"\n⚠️ 执行出错：{e}")
                # 中断原因留痕（三处）：log 文件 / session（start_turn 归档时带进 turn_end 事件）/
                # llm_log 事件（WebUI 日志面板）——此前异常逃出后原因只 print 一行即丢失，
                # 下一轮归档只剩"（中断，本轮未完成）"标注，排障无从下手（用户报告的痛点）。
                try:
                    agent.session._interrupt_reason = f"{type(e).__name__}: {e}"
                except Exception:
                    pass
                _lg.getLogger("agt.chat").error("run 异常中断：%s\n%s",
                                               type(e).__name__, _tb.format_exc(limit=6))
                try:
                    agent._emit({"type": "llm_log", "level": "error",
                                 "text": f"轮中断：{type(e).__name__}: {str(e)[:200]}"})
                except Exception:
                    pass
            finally:
                state["busy"] = False
                try:
                    agent.on_event({"type": "_done"})   # 通知前端 agent 空闲（解除 busy）；CLI _render_loop 收到打印输入提示
                except Exception:
                    pass
    except BaseException as _be:
        # worker 无声死亡诊断（2026-09-04·8103 拉起即退排查）：哨兵之外的任何退出（异常/
        # SystemExit/线程内崩）都在这留 traceback——此前只剩"再见！"一行无迹可查。
        print(f"\n[worker] ⚠️ 线程异常退出：{type(_be).__name__}: {_be}\n{_tb.format_exc(limit=8)}", flush=True)
        raise


def _merge_batch(batch):
    """把 drain 出的一批 (kind, payload) 合并成 (user_message, seeds, first_src)，一次 agent.run 处理。
    background 标注来源（[后台通知·<source>]），让 agent 识别是哪个调度任务/进程发的；
    user 原样。多条用 --- 分隔。background 携带的 seed（后台服务退出等合成工具记录）收集进
    seeds，由 agent.run 经 _seeds 预置成 Step。
    first_src = 首个后台项的 source（纯手输批为 ""）——传给 run(_msg_source=)，user 事件
    带 source 字段供前端渲染成系统通知气泡（默认折叠）而非蓝色 user 气泡（用户提案 2026-08-30）。
    第四个返回值 images：批内首个非空的用户附图（data URL 列表）——传 agent.run(images=) 走
    原生多模态（2026-09-29 修：此前 WebUI 上传的截图在 server 侧被丢弃，从未到达 agent）。
    第五个返回值 blocks（2026-12-13 用户提案：后台消息 content 数组一次性消费）：background 项
    → <system-reminder pos="inbox" source=…> 块、user 项 → 原文；>1 块时投影走分块形态
    （_user_content 的 blocks 分支）。user_message 恒为拼接全文（命名/检索钩子/归档/recall 用）。"""
    parts = []
    blocks = []
    seeds = []
    first_src = ""
    images: list = []
    for item in batch:
        k, p = item[0], item[1]
        imgs = item[2] if len(item) > 2 else []
        if imgs and not images:
            images = list(imgs)
        if k == "background":
            src, msg, seed = p
            if not first_src and not parts:  # 仅当 background 排批首（parts 尚空）才记 source——
                first_src = src              # 首项为手输的混合批视为用户轮（通知文本带前缀自识别），
                                              # 防止用户的话被折进通知气泡
            print(f"\n⏰ [后台触发·{src}] {msg[:120]}")
            parts.append(f"[后台通知·{src}] {msg}")
            blocks.append(f'<system-reminder pos="inbox" source="{src}">\n{msg}\n</system-reminder>')
            if seed:
                seeds.append(seed)
        else:  # user
            parts.append(p)
            blocks.append(p)   # 用户原文也是一个块（混合批里顺序保持）
    user_msg = parts[0] if len(parts) == 1 else "\n\n---\n".join(parts)
    return user_msg, seeds, first_src, images, blocks


def _render_loop(agent, event_q, worker, state, work_q, threshold=10.0, interval=3.0,
                 interactive=True, quit_check=None, echo_pending=None):
    """主线程：消费 event_q 调 agent._print_event 渲染 agent 事件 + 长任务心跳 + 检测 worker 退出。
    所有 print 都在本线程 → 与 worker 的命令/提示 print 基本不并发（worker 串行 + 心跳仅长任务）。
    长任务（agent.run 超过 threshold 秒）才开始报心跳——心跳用 ANSI escape 原地刷新（不刷屏），
    有实际事件输出时自动隐去、下个 tick 再现。quit_check：CLI 两段式 Ctrl+C 退出用。
    echo_pending：CLI 本地输入对账表（user 事件到达时逐条匹配移除——input() 已回显的不重复打印；
    web 模式传 None：stdin 无回显，全部 user 事件渲染为日志行）。"""
    import sys, shutil, itertools
    _status_active = False
    spinner = itertools.cycle("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
    last_report = 0.0

    def _clear_status():
        nonlocal _status_active
        if _status_active:
            sys.stdout.write("\033[A\033[2K\r")   # 光标上移一行 + 清行 + 回行首
            sys.stdout.flush()
            _status_active = False

    def _show_status(text):
        nonlocal _status_active
        cols = shutil.get_terminal_size().columns or 80
        if len(text) >= cols:
            text = text[:cols - 4] + "…"          # 截断防换行（CJK 宽度近似，够用）
        if _status_active:
            sys.stdout.write("\033[A\033[2K\r")   # 已有状态行：上移覆盖
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
        _status_active = True

    while True:
        try:
            e = event_q.get(timeout=min(interval, 5))
        except queue.Empty:
            # 无事件：检查 worker 是否退出 / 是否请求退出 / 是否该报心跳
            if quit_check and quit_check():
                _clear_status()
                print("\n[render_loop] 退出：quit_check（CLI 两段式 Ctrl+C）", flush=True)
                break
            if not worker.is_alive() and event_q.empty():
                _clear_status()
                print(f"\n[render_loop] 退出：worker 线程已死亡（异常信息应见上方 [worker] 行；"
                      f"若无则为止损哨兵）", flush=True)   # 8103 排查：区分死因
                break   # worker 已退出且事件排空 → 主线程退出
            if state.get("busy") and state.get("started"):
                elapsed = time.time() - state["started"]
                if elapsed > threshold and time.time() - last_report > interval:
                    qsize = work_q.qsize()
                    spin = next(spinner)
                    _show_status(f"{spin} 处理中「{state.get('desc', '')}」· {int(elapsed)}s"
                                 f" · 队列 {qsize}（Ctrl+C 停止）")
                    last_report = time.time()
            continue
        try:
            etype = e.get("type")
            if etype == "_quit":
                _clear_status()
                print("\n[render_loop] 退出：_quit 事件（CLI 两段式 Ctrl+C 的第二次）", flush=True)
                break   # CLI 第二次 Ctrl+C：SIGINT 处理器塞入的退出事件 → 立即退出
            _clear_status()   # 有实际输出：先隐去状态行，避免穿插
            if etype == "user":
                # user 事件回显（多端同步）：与 CLI 交互的同一 Agent 收到来自其它客户端（WebUI/
                # 手机/stdin 驱动）的消息时打印出来——否则 CLI 只见回答不见问题，日志缺半边。
                _aid = str(e.get("agent_id") or "_main_")
                _cur = str(getattr(agent, "_active_target", "_main_") or "_main_")
                if _aid != _cur:
                    continue   # 其它 Agent 的 user 事件（同步子 Agent 的任务输入/wiki-updater 的批量任务）不渲染
                _txt = e.get("text") or ""
                if echo_pending is not None:
                    # 本 CLI 刚输入的（input() 已回显）——对账移除，防双打印。
                    # 批量合并形态（worker drain 合并 "a\n\n---\nb"）也逐段对账。
                    _parts = _txt.split("\n\n---\n")
                    if _txt in echo_pending:
                        echo_pending.remove(_txt)
                        continue
                    if len(_parts) > 1 and all(p in echo_pending for p in _parts):
                        for p in _parts:
                            echo_pending.remove(p)
                        continue
                if _txt.startswith("[后台通知·") or _txt.startswith("[后台触发·"):
                    continue   # 后台触发轮：_merge_batch 已打 ⏰ 行，不重复渲染为用户消息
                _ic = e.get("image_count") or 0
                print(f"\n🧑 你（来自其它客户端）：{_txt[:500]}"
                      + (f"（+{_ic}图）" if _ic else ""))
                continue
            if etype == "spec_pending":
                # commit_spec 阻塞等待用户裁定：CLI 打印 spec 详情 + 提示
                spec = e.get("spec", [])
                title = e.get("spec_title", "")
                design = e.get("spec_design", "")
                sid = e.get("spec_id", "")
                print(f"\n📐 施工方案待批阅：{title}（{sid}）")
                if design:
                    print(f"   设计：{design[:300]}")
                for i, s in enumerate(spec):
                    act = s.get("action", "review")
                    f = s.get("file", "") or ""
                    print(f"   {i+1}. [{act}] {f}")
                print(f"\n   输入 /approve 通过，或 /reject <反馈> 返工")
                continue
            if etype == "survey_pending":
                # ask_user 阻塞等待用户回答：CLI 打印题目 + 选项
                questions = e.get("questions", [])
                print(f"\n📋 用户问卷（共 {len(questions)} 题）：")
                for qi, q in enumerate(questions):
                    qid = q.get("id", f"q{qi+1}")
                    title = q.get("title", "")
                    opts = q.get("options", [])
                    multi = q.get("multi_select", False)
                    custom = q.get("allow_custom", False)
                    tag = "多选" if multi else "单选"
                    print(f"\n  {qi+1}. [{tag}] {title}")
                    for oi, opt in enumerate(opts):
                        print(f"     {oi+1}) {opt}")
                    if custom:
                        print(f"     自定义：直接输入文字")
                    print(f"     → 回答格式：{'逗号分隔序号' if multi else '序号'}"
                          f"{'+自定义文字' if custom else ''}，如：{('1,3') if multi else '2'}"
                          f"{(' 链路追踪') if custom else ''}")
                print(f"\n   输入 /survey <第1题答案> | <第2题答案> | ... 提交（| 分隔各题）")
                continue
            if etype == "system":
                print(e.get("text", ""))   # 子 Agent 边界 / agent system 提示（_print_event 不处理 system）
            else:
                agent._print_event(e)      # 复用 agent 的事件格式化渲染（主线程单线程 print）
            # _done = 一个 work_q 项处理完（agent 回答 / task / background）→ 打印输入提示（仅 CLI）
            if interactive and etype == "_done":
                print("\n🧑 你：", end="", flush=True)
        except Exception:
            pass
    _clear_status()
    print("\n再见！")


def _ensure_utf8_stdout():
    """把 stdout/stderr 切到 UTF-8 + errors=replace：防 LLM 回答含当前 codepage 编不出的
    码点时 print 抛 UnicodeEncodeError（会把一整次回答崩在最后一行）。box-drawing 在
    cp936 本就有映射不会炸，真正风险是 LLM 文本里任意 Unicode 码点。"""
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _pick_recent_session_name(workspace) -> str:
    """本 repo 最近活跃的 session 名（--resume 无值时的目标，用户提案 2026-09-08）。
    活跃口径 = sessions 目录里 mtime 最新（最后写入）且 turns 非空；无则空串。"""
    import json as _j
    from session import _repo_sessions_dir
    base = _repo_sessions_dir(workspace)
    best = None   # (mtime, name)
    try:
        for d in base.iterdir():
            mp = d / "meta.json"
            if not (d.is_dir() and mp.exists()):
                continue
            try:
                meta = _j.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                continue
            # 活跃判定（用户提案 2026-09-08）：新格式 meta.json 不含 turns（turns 从 events.jsonl
            # 重放恢复）——用事件流存在且非空代替；名字缺失回退目录名
            ev = d / "events.jsonl"
            if not ev.exists() or ev.stat().st_size < 200:
                continue   # 无事件流/近乎空 → 不算活跃
            m = d.stat().st_mtime
            if best is None or m > best[0]:
                best = (m, meta.get("name") or d.name)
    except Exception:
        return ""
    return best[1] if best else ""


def _apply_resume_arg(argv, workspace):
    """--resume [name]（用户提案 2026-09-08）：启动时自动加载 session 的启动参数。
    无值 = 本 repo 最近活跃的 session；带值 = 指定名。转成 AGT_RESTART_SESSION env →
    复用 /restart 恢复链路（_recover_restart_env 统一消费：/resume + web 广播视图态，
    CLI/Web 两端行为一致）；已有 restart env（看门狗重启带明确目标）时不覆盖——
    restart 指令优先。无活跃 session 时静默新开。"""
    import os
    if "--resume" not in argv:
        return
    i = argv.index("--resume")
    nxt = argv[i + 1] if i + 1 < len(argv) else ""
    # 下一个参数是选项或纯数字（端口；session 目录名含下划线，isdigit 必 False）→ 视为无值形态
    name = "" if (not nxt or nxt.startswith("-") or nxt.isdigit()) else nxt
    if os.environ.get("AGT_RESTART_SESSION"):
        return
    if not name:
        name = _pick_recent_session_name(workspace)
        if not name:
            print("（--resume：本 repo 暂无活跃 session，新开对话）")
            return
        print(f"▶ --resume：最近活跃 session =「{name}」")
    os.environ["AGT_RESTART_SESSION"] = name


def _recover_restart_env(agent, work_q, registry, state):
    """/restart 或 restart_agent 看门狗重启后的自动恢复：消费 AGT_RESTART_* 环境变量。
    AGT_RESTART_SESSION → /resume 恢复会话；AGT_RESTART_MESSAGE → 作为第一条消息进 work_q。
    pop 掉避免污染后续 spawn 的子进程环境。"""
    import os
    sess = os.environ.pop("AGT_RESTART_SESSION", "")
    msg = os.environ.pop("AGT_RESTART_MESSAGE", "")
    if not sess and not msg:
        return
    print("🔁 检测到重启恢复指令…")
    if sess:
        try:
            registry.dispatch(f"/resume {sess}", CommandContext(agent=agent, work_q=work_q, state=state))
            # 恢复后广播视图态（session_history + team_list + pending spec）：早连的页签
            # （重连的手机端 / 旧进程的 tab 在服务起来瞬间连上）拿到的 current_history
            # 是恢复前的空 session（大 session 重放慢于页面连接——竞态），此后没有任何
            # 推送告诉它"已恢复"→ 一直显示 (当前对话) 直到手动刷新。广播一发全治。
            try:
                from server import broadcast_session_state
                broadcast_session_state(agent)
            except Exception:
                pass
        except Exception as e:
            print(f"⚠️ 恢复会话「{sess}」失败：{e}（可用 /resume 手动恢复）")
    if msg:
        print(f"📨 重启后首条消息：{msg[:80]}")
        work_q.put(("user", msg))


def web_main(port=None):
    """agt-web 入口：装配 Agent + 自动起 Web 服务 + 开浏览器，跑主循环服务 WS/后台（非交互 REPL）。
    端口可由命令行参数指定：`agt-web` → 8000，`agt-web 9000` → 9000。"""
    import sys
    _early_argv()   # --help / --version（打印后退出，不起服务）
    # --dashboard [端口]：多实例统一看板（纯管理面：不装配 Agent / 不起 start_server）——
    # 尽早分流（spec s_95425415 Step6）：dashboard 崩了不影响任何被管实例。
    if any(a in ("--dashboard", "-dashboard") for a in sys.argv[1:]):
        dash_port = port
        for a in sys.argv[1:]:
            if a in ("--dashboard", "-dashboard"):
                continue
            if a.isdigit():
                dash_port = int(a)
                break
        from dashboard import serve as dash_serve, DEFAULT_PORT as _DP
        dash_serve(dash_port or _DP)
        return
    _apply_resume_arg(sys.argv[1:], WORKSPACE)   # --resume [名字]：启动自动恢复 session（转 env，_recover_restart_env 消费）
    _ensure_utf8_stdout()
    if port is None:
        for a in sys.argv[1:]:
            if a.isdigit():
                port = int(a)
                break
    port = port or 8000
    # 首次安装引导：无模型配置时，提示用户在 WebUI 设置页添加第一个模型
    if not config.MODELS:
        print("=" * 64)
        print("⚠️  尚未配置任何模型，Agent 可以启动但无法执行 LLM 任务。")
        print("    浏览器打开后 → 右上角「设置」→ 添加第一个模型（base_url / api_token / model）")
        print("    或编辑 ~/.agt/models.json 手动添加，然后刷新页面即可使用。")
        print("=" * 64)
    start_background_check()   # 后台查 PyPI 新版（24h 节流；editable 跳过；失败静默）
    from server import broadcast, start_server, open_browser, lan_urls, stop_server_if_running
    mcp_mgr = MCPManager()
    mcp_mgr.connect_from_config(str(WORKSPACE / ".mcp.json"))
    mcp_mgr.connect_from_config(str(config.config_file("mcp.json")))   # repo 级覆盖：<cwd>/.agent/mcp.json 优先（多实例组网）
    event_q: "queue.Queue" = queue.Queue()
    def _on_event(e):
        broadcast(e); event_q.put(e)
    agent = build_agent(mcp_mgr, on_event=_on_event, verbose=False, workspace=WORKSPACE)
    print(f"当前模型：{agent.model_name}  (工具 {len(list(agent.tools))} 个)")
    work_q: "queue.Queue" = queue.Queue()
    registry = build_default_registry()
    state: dict = {"busy": False, "started": 0.0, "desc": "", "kind": None}
    _install_signal_handlers(agent, work_q)   # 关终端/kill 兜底清理，防后台服务孤儿

    # 桌面模式端口退让：必须在 start_server 之前选好（服务与窗口同端口）——若放在服务
    # 之后，pick_port 的 connect 探测会把【已监听的自己】判为"被占用"→ 退让到 +1 端口
    # → 服务在 8000 而窗口指向 8001（无监听）→ ERR_CONNECTION_REFUSED（双击必现）。
    from web_desktop import is_desktop as _is_desktop
    _desk = _is_desktop()
    if _desk:
        port = __import__("web_desktop").pick_port(port) or port
    ok, msg = start_server(agent=agent, work_q=work_q, mcp_mgr=mcp_mgr, workspace=WORKSPACE,
                           port=port, state=state)
    if not ok:
        print(f"❌ {msg}")
        return
    # 独立实例发现（用户提案 2026-12-12：单独启动的活实例也要在 hub 卡片列表显示在线）：
    # 写 <AGT_HOME>/hub/discovery/<repo>.json，hub scan 收编 manual 句柄（/api/status 探活
    # 出在线/模型/轮数）；退出时删（/restart = 旧进程退→新进程写，天然自洽；被硬杀的
    # 残留由 hub 的 pid 探活清理）。hub 不在跑也无害——只是一个几十字节的文件。
    try:
        import atexit
        import json as _djson
        from instance_hub import agt_home as _dhome, encode_workspace as _denc
        _drepo = _denc(WORKSPACE)
        _ddir = _dhome() / "hub" / "discovery"
        _ddir.mkdir(parents=True, exist_ok=True)
        _dfile = _ddir / (_drepo + ".json")
        _dfile.write_text(_djson.dumps({"repo": _drepo, "workspace": str(WORKSPACE),
                                        "pid": os.getpid(), "port": port,
                                        "started_at": time.time()}, ensure_ascii=False),
                          encoding="utf-8")
        atexit.register(lambda: _dfile.unlink(missing_ok=True))
    except Exception as _de:
        print(f"[discovery] ⚠️ 独立实例发现文件写入失败（不影响运行）：{type(_de).__name__}: {_de}")
    print(f"✅ {msg}")
    print(f"  本机:   http://127.0.0.1:{port}/")
    print(f"  局域网: {', '.join(lan_urls(port))}")
    print("  （局域网内任何设备可连并驱动 Agent，仅在可信网络使用；Ctrl+C 退出）")
    # remote bg 回执地址注入（2026-11-17）：remote_call_tool 在远端超时转后台的任务，
    # 完成回执 POST 回本实例 /api/callback（进本 inbox 唤醒），不再误投远端 agent。
    try:
        _cb_tok = str(config.load_runtime_settings().get("callback_token") or "")
        if _cb_tok:
            import remote_tools as _rt
            _rt.set_self_callback(f"http://127.0.0.1:{port}", _cb_tok)
    except Exception as _e:
        print(f"  （remote 回执地址注入跳过：{_e}）")
    # /restart 看门狗重启：浏览器模式不开新页签——用户已有页签会自动重连（手机触发重启
    # 时电脑端无端多开一个 tab 正是用户报告的困扰）；桌面模式窗口已随旧进程关闭，必须重开。
    # env 在 _recover_restart_env 才 pop，此处仍在
    import os as _os
    if _desk or not (_os.environ.get("AGT_RESTART_SESSION") or _os.environ.get("AGT_RESTART_MESSAGE")):
        if _desk:
            __import__("web_desktop").open_window(port)   # 桌面窗口（spec s_d53311f8）
        else:
            open_browser(port)

    # inbox → work_q 后台泵（含 /pending -each 逐条触发，2026-11-27）：实现见 _make_inbox_pump
    threading.Thread(target=_make_inbox_pump(agent, work_q, state), daemon=True).start()

    # worker 线程：串行消费 work_q 跑 agent.run（长任务后台化）
    worker = threading.Thread(target=_worker, args=(agent, work_q, registry, state), daemon=True)
    worker.start()
    agent._work_q = work_q   # restart_agent 工具需要（触发优雅退出）
    from agent_watchdog import start_watchdog as _start_wd
    _start_wd(agent, agent.registry)   # 看门狗巡检（p_aa314b2f）：心跳静默判卡死 → py-spy dump + doctor 诊断
    _recover_restart_env(agent, work_q, registry, state)   # 看门狗重启恢复：/resume + 首条消息

    def _stdin_thread():
        """stdin 消费线程：仅当 stdin 非 tty（被 start_service 以管道启动 / 输入重定向）时启动。
        每读一行作为 user 消息进 work_q（与 WS 文本同流串行）——外部 Agent 可用
        service_stdin 驱动本实例（发任务 / 发 /restart 等命令）。tty（用户手动跑）不启动，
        终端保持只读日志，原行为不变。"""
        import sys as _sys
        try:
            if _sys.stdin is None or _sys.stdin.isatty():
                return
        except Exception:
            return
        while True:
            try:
                line = _sys.stdin.readline()
            except Exception:
                return   # stdin 关闭（父进程退出）
            if not line:
                return   # EOF
            line = line.strip()
            if line:
                work_q.put(("user", line))
    threading.Thread(target=_stdin_thread, daemon=True).start()

    print("（Web 模式：浏览器交互；Ctrl+C 退出）" if not _desk else "（桌面窗口模式：关闭窗口退出）")
    try:
        if _desk:
            __import__("web_desktop").run_loop()   # webview.start() 阻塞至窗口关闭 → 走 finally 优雅退出
        else:
            _render_loop(agent, event_q, worker, state, work_q, interactive=False)
    except KeyboardInterrupt:
        print("\n⏹ 已请求停止，等当前步完成…")
        agent._stop_flag = True
        try:
            from real_tools import stop_agent_processes
            stop_agent_processes(agent)
        except Exception:
            pass
        work_q.put(None)
        worker.join(timeout=120)
    finally:
        work_q.put(None)
        if worker.is_alive():
            worker.join(timeout=5)
        stop_server_if_running()
        agent.shutdown()
        mcp_mgr.shutdown()


def hub_main(hub_url: str):
    """agt --hub ws://127.0.0.1:9100/ws/instance/<fixed-dir> —— 实例 Hub headless 形态
    （p_a5937f79 步骤 3）：不绑定 HTTP server，agent 主循环照常跑；事件经注册 WS 发 hub；
    hub→实例 send_message/rpc 转 _handle_user_input（与 HTTP 模式同一套 handler——
    server.py transport 层抽离共用，杜绝双实现漂移）；shutdown 优雅退出；断连 5s 重连。
    由 hub subprocess 拉起（cwd=workspace，--workspace 已在模块顶部早期 chdir）。"""
    import asyncio as _asio
    _ensure_utf8_stdout()
    # server 必须在 build_agent 之前 import 钉住 sys.modules：插件后端加载时可能
    # sys.path.insert(0, workspace 根)（如 SY_Keys 的 steamkey——为 import 项目模块），
    # workspace 恰有与引擎同名模块（server.py 等）时，晚 import 会命中影子副本——
    # 2026-12-11 实锤：hub 实例 AttributeError: module 'server' has no attribute
    # 'set_bridge_sink' 启动即崩。web 模式天然免疫（server 在 build_agent 前 import），hub 对齐。
    import server as _srv
    # 自动恢复最近活跃 session（对齐 web --resume 行为；用户实锤 2026-12-11：hub 拉起
    # 实例不 resume → session 无名 → _history_event 回退 "(当前会话)" 当标题）。
    # hub 离线 reader 也按「最近 session」渲染历史——上线后实例侧名字必须对齐，
    # 否则页面离线看是有名会话、实例一 online 标题就变 "(当前会话)"。
    _apply_resume_arg(["--resume"], WORKSPACE)
    # ---- 同步装配段（与 web_main 同款，唯独不 start_server / 不开浏览器 / 不跑渲染环）----
    mcp_mgr = MCPManager()
    mcp_mgr.connect_from_config(str(WORKSPACE / ".mcp.json"))
    mcp_mgr.connect_from_config(str(config.config_file("mcp.json")))

    def _on_event(e):
        # hub 模式：_broadcast 无 _clients → 经 set_bridge_sink 注入的 sink 上行 hub 注册 WS
        from server import broadcast
        broadcast(e)

    agent = build_agent(mcp_mgr, on_event=_on_event, verbose=False, workspace=WORKSPACE)
    print(f"[hub-mode] 当前模型：{agent.model_name}  (工具 {len(list(agent.tools))} 个)")
    work_q: "queue.Queue" = queue.Queue()
    registry = build_default_registry()
    state: dict = {"busy": False, "started": 0.0, "desc": "", "kind": None}
    # server 注入态（与 start_server 相同的全局）：_handle_user_input 复用它们
    # （_srv 已在函数顶部 import——为何必须先于 build_agent 见顶部注释）
    _srv._agent = agent
    _srv._work_q = work_q
    _srv._mcp_mgr = mcp_mgr
    _srv._state = state
    _srv._workspace = WORKSPACE
    agent._work_q = work_q
    # 插件后端路由挂载（用户实锤 2026-12-11：hub 模式 media5060 按钮 404）——与
    # start_server 同款（server.py L4093）：hub_main 无端口不起服务，register_route
    # 时 _RT.attached_app 恒 None → 插件路由只进登记表、从没挂上 FastAPI app（不止
    # media5060——feedback/record/screenshot/webide 的后端路由全悬空，只因 hub 页面
    # 此前点不到才没暴露）。attach 后：① 存量路由全挂 ② 后续 register_route 即时挂
    # （/reload plugins 的新路由也生效）。P1 HTTP 桥转发的 TestClient 打的就是这个 app。
    try:
        import plugins as _plugins
        _n = _plugins.attach_routes(_srv.app)
        if _n:
            print(f"[plugins] 已挂载 {_n} 条插件路由（hub 模式）")
    except Exception as _e:
        print(f"[plugins] ⚠️ 插件路由挂载失败：{type(_e).__name__}: {_e}")
    _install_signal_handlers(agent, work_q)
    # inbox → work_q 后台泵（与 web 模式同款）
    threading.Thread(target=_make_inbox_pump(agent, work_q, state), daemon=True).start()
    # worker 线程：串行消费 work_q 跑 agent.run
    worker = threading.Thread(target=_worker, args=(agent, work_q, registry, state), daemon=True)
    worker.start()
    # /resume 恢复（web_main 同款位序）：消费 _apply_resume_arg 设的 AGT_RESTART_SESSION。
    # 此刻桥未连、广播会被 sink 丢弃（holder q=None）——无碍：页面连上 hub 后经
    # current_history rpc 拉历史，届时 session 已恢复、名字正确。
    _recover_restart_env(agent, work_q, registry, state)

    # ---- 桥接段（asyncio：注册 WS + 事件上行 + rpc 下行）----
    import collections as _collections
    holder = {"q": None}          # 当前连接的出站事件队列（重连换新的）
    # 断连缓冲（2026-12-13 半开死区①）：桥断窗口 sink 直投这里（有界，溢出丢最老），
    # 重连握手后先重放——事件不再随断口静默丢失。writer 卡死时 q 里的积压在断连
    # finally 排空进本缓冲（此前随 q 被替换一起 GC 丢失）。
    _replay = _collections.deque(maxlen=500)
    loop = None

    def _sink(ev):
        q = holder["q"]
        if q is not None:
            try:
                loop.call_soon_threadsafe(q.put_nowait, ev)
            except Exception:
                try:
                    _replay.append(ev)   # 入队失败（loop 死/关）：落缓冲随重连重放
                except Exception:
                    pass
        else:
            try:
                _replay.append(ev)       # 桥断窗口：缓冲待重放
            except Exception:
                pass

    _srv.set_bridge_sink(_sink)

    async def _run_bridge(stop_evt):
        import aiohttp
        import json as _json
        from session import _repo_key
        repo = _repo_key(WORKSPACE)
        try:
            from paths import VERSION as _ver
        except Exception:
            _ver = ""
        models_view = [{"name": n, "desc": m.get("desc", ""), "base_url": m.get("base_url", "")}
                       for n, m in (config.MODELS or {}).items()]
        first_run = not config.MODELS
        page_clients: dict = {}   # page_id → client dict（{"target": "_main_"}，跨帧持久——switch_agent 改它）

        async with aiohttp.ClientSession() as sess:
            while not stop_evt.is_set():
                ws = None
                try:
                    async with sess.ws_connect(hub_url, heartbeat=30) as ws:
                        holder["q"] = _asio.Queue()
                        q = holder["q"]
                        send_lock = _asio.Lock()

                        async def ws_send(obj):
                            async with send_lock:
                                await ws.send_json(obj)

                        async def ws_send_safe(obj):
                            try:
                                await ws_send(obj)
                            except Exception:
                                pass

                        await ws_send({"type": "hello", "repo": repo,
                                       "workspace": str(Path(WORKSPACE).resolve()),
                                       "pid": os.getpid(), "version": _ver,
                                       "model": agent.model_name or "",
                                       # turns 双重 getattr：mock/极简 agent 可能没有 session 属性
                                       "turns": len(getattr(getattr(agent, "session", None), "turns", None) or []),
                                       "models": models_view, "first_run": first_run})
                        # 断口积压重放（2026-12-13 半开死区①）：先于 writer/reader 启动——
                        # 重放（旧事件）完成后 writer 再发 q（新事件），顺序保真。
                        while _replay:
                            try:
                                await ws_send({"type": "event", "ev": _replay[0]})
                            except Exception:
                                break   # 发送失败：留在缓冲，留给下次重连重试
                            _replay.popleft()
                        if _replay:
                            print(f"[hub-mode] 重连重放未完成（余 {_replay.__len__()} 条留缓冲）")
                        print(f"[hub-mode] ✅ 已连接 hub 并注册：{hub_url}（repo {repo}）")

                        class _BridgeWSAdapter:
                            """_send(ws, obj) 兼容适配器：_handle_user_input 产出的事件对象
                            经 rpc_resp 上行 hub（hub 定向回发发起页面）。"""
                            def __init__(self, rid):
                                self._rid = rid

                            async def send_text(self, s):
                                try:
                                    obj = _json.loads(s)
                                except Exception:
                                    obj = {"type": "system", "text": str(s)}
                                await ws_send_safe({"type": "rpc_resp", "rid": self._rid, "ev": obj})

                        async def dispatch_rpc(rid, raw, page_id):
                            client = page_clients.setdefault(int(page_id or 0), {"target": "_main_"})
                            adapter = _BridgeWSAdapter(rid)
                            try:
                                await _srv._handle_user_input(adapter, agent, raw, None,
                                                              _asio.get_running_loop(), registry, client)
                            except Exception as e:
                                await ws_send_safe({"type": "rpc_resp", "rid": rid, "ev": {
                                    "type": "system",
                                    "text": f"⚠️ 消息处理异常（{type(e).__name__}: {str(e)[:120]}）"}})

                        async def dispatch_http(d):
                            # P1 HTTP 桥转发（用户实锤 2026-12-11：media5060 按钮 501）：
                            # hub 把未注册的 /api/* 原样转来，本进程 in-process 执行 FastAPI app
                            # （插件后端路由全注册在 server.app 上）→ 响应回传 hub → 页面。
                            # TestClient 同步接口 → to_thread，不卡桥 loop；不进 lifespan
                            # （server.app 无 startup 钩子，路由直接读模块全局注入态）。
                            import base64
                            try:
                                body = base64.b64decode(d.get("body_b64") or "")
                            except Exception:
                                body = b""
                            headers = {}
                            ct = (d.get("headers") or {}).get("content-type")
                            if ct:
                                headers["content-type"] = ct

                            def _do():
                                from starlette.testclient import TestClient
                                tc = TestClient(_srv.app)
                                return tc.request(str(d.get("method") or "GET"),
                                                  str(d.get("path") or "/"),
                                                  content=body, headers=headers)

                            try:
                                r = await _asio.to_thread(_do)
                                await ws_send_safe({
                                    "type": "http_resp", "rid": d.get("rid"),
                                    "status": int(r.status_code),
                                    "content_type": r.headers.get("content-type", "text/plain"),
                                    "body_b64": base64.b64encode(r.content).decode()})
                            except Exception as e:
                                await ws_send_safe({"type": "http_resp", "rid": d.get("rid"),
                                                    "err": f"{type(e).__name__}: {e}"})

                        async def writer():
                            # 出站事件泵：sink 队列 → hub（断连/停机即退）
                            while not stop_evt.is_set():
                                try:
                                    ev = await _asio.wait_for(q.get(), timeout=1.0)
                                except _asio.TimeoutError:
                                    continue
                                try:
                                    await ws_send({"type": "event", "ev": ev})
                                except Exception:
                                    return

                        async def reader():
                            async for m in ws:
                                if m.type != aiohttp.WSMsgType.TEXT:
                                    break
                                try:
                                    d = _json.loads(m.data)
                                except Exception:
                                    continue
                                t = d.get("type")
                                if t == "send_message":
                                    text = str(d.get("text") or "")
                                    imgs = d.get("images") or []
                                    frame = _json.dumps({"text": text, "images": imgs},
                                                        ensure_ascii=False) if imgs else text
                                    await dispatch_rpc(f"s{d.get('page_id', 0)}", frame,
                                                       d.get("page_id") or 0)
                                elif t == "rpc":
                                    await dispatch_rpc(d.get("rid", ""), d.get("raw", ""),
                                                       d.get("page_id") or 0)
                                elif t == "http":
                                    await dispatch_http(d)
                                elif t == "shutdown":
                                    print("[hub-mode] ⏹ 收到 hub shutdown——优雅退出")
                                    stop_evt.set()
                                    break
                                elif t == "ping":
                                    await ws_send_safe({"type": "pong"})

                        await _asio.gather(reader(), writer())
                except Exception as e:
                    if stop_evt.is_set():
                        break
                    print(f"[hub-mode] ⚠️ 桥断开（{type(e).__name__}: {e}）——5s 后重连")
                finally:
                    holder["q"] = None
                    # 断连：q 残余（writer 卡死积压）转重放缓冲——随重连重放，不再随 GC 丢失
                    try:
                        while True:
                            _replay.append(q.get_nowait())
                    except Exception:
                        pass
                if stop_evt.is_set():
                    break
                await _asio.sleep(5)

    async def _main_async():
        nonlocal loop
        # sink 跨线程投递用（2026-12-13 实锤既有 bug：loop 恒 None → _sink 的
        # loop.call_soon_threadsafe 恒 AttributeError → except:pass 静默丢——hub 桥模式
        # 实时事件上行自出生起全部丢失，页面只能靠 rpc 往返/重连拉历史。agent 在 worker
        # 线程发事件，必须投到桥 loop 的队列）
        loop = _asio.get_running_loop()
        stop_evt = _asio.Event()

        async def _watch_stop():
            # Ctrl+C / shutdown 消息 → stop_evt（KeyboardInterrupt 由 _main_async 兜）
            while not stop_evt.is_set():
                await _asio.sleep(0.5)

        try:
            await _run_bridge(stop_evt)
        except KeyboardInterrupt:
            pass
        finally:
            stop_evt.set()

    print(f"[hub-mode] 启动桥连接：{hub_url}（Ctrl+C 退出）")
    try:
        _asio.run(_main_async())
    except KeyboardInterrupt:
        print("\n[hub-mode] ⏹ KeyboardInterrupt——优雅退出")
    finally:
        _srv.set_bridge_sink(None)
        work_q.put(None)
        if worker.is_alive():
            worker.join(timeout=5)
        try:
            agent.shutdown()
        except Exception:
            pass
        try:
            mcp_mgr.shutdown()
        except Exception:
            pass


def _early_argv():
    """agt / agt-web 的 --help / --version 支持。新环境探索的 agent 常试 `agt --help`
    获取能力概貌（README 上手指引也指向这里）——打印后退出，不进交互。"""
    import sys
    a = (sys.argv[1] if len(sys.argv) > 1 else "").strip()
    if not a:
        return
    if a in ("--help", "-help", "-h", "help", "/help"):
        try:
            from __init__ import __version__ as _v
        except Exception:
            _v = "?"
        print(f"agt-agent v{_v} —— AI Agent 框架（CLI / WebUI / stdin 驱动）")
        print()
        print("用法：")
        print("  agt          交互式 CLI 模式（终端对话；进入后 /help 查看全部命令）")
        print("  agt-web      WebUI 服务（浏览器/手机访问；--port 指定端口，默认 8000）")
        print("  agt-web --dashboard [端口]  多实例统一看板（状态/启停/拉线/互动流；默认 9100）")
        print("  agt hub [--port 9100]   实例 Hub（子进程无端口形态：页面↔agent 全权转发 + 启停管理 + 离线历史）")
        print()
        print("  两端通用：--resume [名字]  启动即自动恢复 session（无值=本 repo 最近活跃；")
        print("            默认不自动恢复，新开对话）")
        print()
        print("常用（进入会话后的斜杠命令）：")
        print("  /help        全部命令清单        /status    实例状态（进程/队列/钩子）")
        print("  /context     上下文堆积概况      /stats     LLM 调用与缓存命中统计页")
        print("  /model X     切换模型            /reload    工具/节点插件热重载")
        print("  /restart     重启实例（看门狗自动接管）      /exit      退出")
        print("  /update-assets apply  随包播种资产对比更新（pip 升级后）")
        print()
        print("新环境探索指引：README「Agent 上手指引」节（GitHub: vgp7758/Agt）")
        sys.exit(0)
    if a in ("--version", "-version", "-v", "-V", "version"):
        try:
            from __init__ import __version__ as _v
        except Exception:
            _v = "?"
        print(_v)
        sys.exit(0)


def main():
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "hub":
        from instance_hub import run_cli
        sys.exit(run_cli(sys.argv[2:]))   # agt hub [--port 9100]：实例 Hub 常驻管理（p_a5937f79）
    if len(sys.argv) > 1 and sys.argv[1] == "mcp":
        from mcp_client import run_mcp_cli
        sys.exit(run_mcp_cli(sys.argv[2:]))   # agt mcp add|list|remove|get（用户提案 2026-10-11）
    if len(sys.argv) > 1 and sys.argv[1] == "plugin":
        from plugins import run_plugin_cli
        sys.exit(run_plugin_cli(sys.argv[2:]))   # agt plugin list|enable|disable|install|remove
    if "--hub" in sys.argv[1:]:
        # 实例 Hub headless 形态（hub subprocess 拉起）：--hub ws://127.0.0.1:9100/ws/instance/<fixed-dir>
        a = sys.argv[1:]
        i = a.index("--hub")
        url = a[i + 1] if i + 1 < len(a) and not a[i + 1].startswith("--") else ""
        if not url:
            print("❌ --hub 需要注册 WS URL，如：agt --hub ws://127.0.0.1:9100/ws/instance/<fixed-dir>")
            sys.exit(2)
        hub_main(url)
        sys.exit(0)
    _early_argv()
    _apply_resume_arg(sys.argv[1:], WORKSPACE)   # --resume [名字]：CLI 同款（与 agt-web 行为一致）
    _ensure_utf8_stdout()
    print("=" * 64)
    print("🤖 交互式 Agent")
    print("=" * 64)
    print("命令：/save /rename /resume /list /show /reset /config /budget /stats /status /context /model /autonomous /memory /logs /download /web /snapshot /rewind /clean /ask /rag /tools /update /reload /pending /hold /continue /agents /plan /spec /skills /workflow /debug /hook /branch /merge /mcp /call /plugins /feedback /marketplace /restart /agent /help")
    print("退出：quit / /exit / Ctrl+D  (运行中 Ctrl+C 第一次=停当前任务回到输入，第二次=退出)")
    print("=" * 64)

    start_background_check()   # 后台查 PyPI 新版（24h 节流；editable 跳过；失败静默）

    # 连接 MCP server（workspace/.mcp.json + 全局 ~/.agt/mcp.json）
    mcp_mgr = MCPManager()
    mcp_mgr.connect_from_config(str(WORKSPACE / ".mcp.json"))
    mcp_mgr.connect_from_config(str(config.config_file("mcp.json")))   # repo 级覆盖：<cwd>/.agent/mcp.json 优先（多实例组网）   # 全局已装 LSP（ensure_lsp 装配的）

    # 装配 Agent（web 与 CLI 共用 build_agent，消除装配漂移）。
    # on_event=broadcast：无 Web 客户端时 no-op，纯 CLI 零开销；/web 起服务、有客户端连上后才推送。
    from server import broadcast, stop_server_if_running
    event_q: "queue.Queue" = queue.Queue()
    def _on_event(e):
        broadcast(e)          # 推 WS（无客户端 no-op）
        event_q.put(e)        # 喂主线程渲染（CLI）
    agent = build_agent(mcp_mgr, on_event=_on_event, verbose=False, workspace=WORKSPACE)
    if agent.model_name:
        print(f"当前模型：{agent.model_name}  (输入 /model 切换)")
    else:
        print("⚠️  当前无模型配置。输入 /web 启动 WebUI，在设置页添加第一个模型后即可使用。")
    print(f"已注册工具 {len(list(agent.tools))} 个（含 MCP 发现的）")

    # REPL 单消费者队列驱动：input 线程 + inbox 轮询线程 都往 work_q 喂，
    # 主线程串行消费——保证任何时候只有一个 agent.run 在跑（run 非线程安全）。
    # Web 客户端（/web 起的服务）的文本消息也喂进这个 work_q，与 CLI 输入同流串行。
    work_q: "queue.Queue" = queue.Queue()
    registry = build_default_registry()   # work_q 通过 dispatch 时的 CommandContext 注入
    state: dict = {"busy": False, "started": 0.0, "desc": "", "kind": None}
    _install_signal_handlers(agent, work_q)   # 关终端/kill 兜底清理，防后台服务孤儿

    # CLI 两段式 Ctrl+C：第 1 次 = 停当前任务、保留 REPL；第 2 次 = 退出。
    # 默认 SIGINT→KeyboardInterrupt 会直接走 finally 退出整个程序，与"打断但保留会话"的承诺不符。
    import signal
    _quit_state = {"count": 0, "quit": False}
    def _on_sigint(signum, frame):
        _quit_state["count"] += 1
        if _quit_state["count"] == 1:
            agent._stop_flag = True
            try:
                from real_tools import stop_agent_processes
                _killed = stop_agent_processes(agent)
                if _killed:
                    print(f"🛑 已连带终止 {len(_killed)} 个子进程", flush=True)
            except Exception:
                pass
            print("\n⏹ 已请求停止当前任务（等当前步返回后回到输入）。再按一次 Ctrl+C 退出。", flush=True)
        else:
            _quit_state["quit"] = True
            event_q.put({"type": "_quit"})   # 立即唤醒 _render_loop 退出
    try:
        signal.signal(signal.SIGINT, _on_sigint)
    except (ValueError, OSError):
        pass   # 非主线程注册失败 → 退回默认 KeyboardInterrupt 行为（兜底退出）

    _cli_echo = []   # CLI 本地输入对账表（_input_thread 记录 → _render_loop 的 user 事件逐条匹配移除）

    def _input_thread():
        _echo = _cli_echo   # 本地输入对账表（user 事件到达时匹配移除——input() 已回显的不重复打印）

        def _record(t):
            _echo.append(t)
            if len(_echo) > 10:
                _echo.pop(0)

        while True:
            try:
                user = input("").strip()   # 提示由主线程 _render_loop 在 agent 完成后打印
            except (EOFError, KeyboardInterrupt):
                work_q.put(None)   # 哨兵：通知主线程退出
                return
            # quit 仅在 CLI 输入触发退出；Web 客户端发的 "quit" 只当普通消息（不会关掉服务）
            if user.lower() in {"quit", "exit", "q", "退出"}:
                work_q.put(None)
                return
            # spec 批阅：commit_spec 阻塞等待时，直接解除（不进 work_q，因为 worker 被阻塞）
            if getattr(agent, "_spec_decision_event", None):
                if user == "/approve" or user.startswith("/approve"):
                    from spec_tools import resolve_spec_decision
                    resolve_spec_decision(agent, "approve")
                    print("✅ 已批准 spec，继续...", flush=True)
                    continue
                if user == "/reject" or user.startswith("/reject"):
                    from spec_tools import resolve_spec_decision
                    fb = user[7:].strip()  # remove "/reject"
                    resolve_spec_decision(agent, "reject", fb)
                    print(f"❌ 已返工" + (f"：{fb}" if fb else ""), flush=True)
                    continue
            # survey 回答：ask_user 阻塞等待时，直接解除
            if getattr(agent, "_survey_decision_event", None):
                if user.startswith("/survey"):
                    from survey_tools import resolve_survey
                    raw_answers = user[7:].strip()  # remove "/survey"
                    # 解析答案：| 分隔各题，每题是序号或文字
                    questions = agent.session.extra_state.get("_pending_survey", [])
                    parts = [p.strip() for p in raw_answers.split("|")]
                    answers = {}
                    for qi, q in enumerate(questions):
                        qid = q.get("id", f"q{qi+1}")
                        ans_text = parts[qi] if qi < len(parts) else ""
                        opts = q.get("options", [])
                        multi = q.get("multi_select", False)
                        # 尝试解析序号
                        if "," in ans_text or ans_text.isdigit():
                            indices = [int(x.strip()) - 1 for x in ans_text.split(",") if x.strip().isdigit()]
                            selected = [opts[i] for i in indices if 0 <= i < len(opts)]
                            # 检查是否有附加文字（如 "1,3 链路追踪"）
                            text_parts = [x.strip() for x in ans_text.split() if not x.strip().isdigit() and x.strip() != ","]
                            if text_parts:
                                selected.append(" ".join(text_parts))
                            answers[qid] = selected if (multi or len(selected) > 1) else (selected[0] if selected else "")
                        elif ans_text:
                            answers[qid] = ans_text
                        else:
                            answers[qid] = "(未答)"
                    resolve_survey(agent, answers)
                    print("✅ 已提交问卷答案，继续...", flush=True)
                    continue
            # /agent 命令切换了交互目标 → 用户输入直接路由到目标 agent
            target = getattr(agent, "_active_target", "_main_")
            if target != "_main_":
                # 用户在与子 Agent 直接交互：直接调目标 agent.run，结果经 on_event 渲染
                entry = agent.registry.lookup(target) if agent.registry else None
                if entry and entry.agent:
                    try:
                        _record(user)   # CLI 已回显：user 事件回来时对账跳过（防双打印）
                        entry.agent.run(user)
                        print("\n🧑 你：", end="", flush=True)
                        continue
                    except Exception as e:
                        print(f"\n❌ 与 '{target}' 交互失败：{type(e).__name__}: {e}")
                        agent._active_target = "_main_"
                        print("（已切回主 Agent）")
                        print("\n🧑 你：", end="", flush=True)
                        continue
                else:
                    print(f"\n⚠️ 找不到目标 '{target}'，已切回主 Agent")
                    agent._active_target = "_main_"
            _record(user)   # CLI 已回显：user 事件回来时对账跳过（防双打印）
            work_q.put(("user", user))
            if state.get("busy"):
                print(f"\n📥 已排队（当前任务结束后处理）：{user[:40]!r}", flush=True)

    threading.Thread(target=_input_thread, daemon=True).start()
    threading.Thread(target=_make_inbox_pump(agent, work_q, state), daemon=True).start()

    # worker 线程：串行消费 work_q 跑 agent.run（长任务后台化，不卡主线程）
    worker = threading.Thread(target=_worker, args=(agent, work_q, registry, state), daemon=True)
    worker.start()
    agent._work_q = work_q   # restart_agent 工具需要（触发优雅退出）
    from agent_watchdog import start_watchdog as _start_wd
    _start_wd(agent, agent.registry)   # 看门狗巡检（p_aa314b2f）：心跳静默判卡死 → py-spy dump + doctor 诊断
    _recover_restart_env(agent, work_q, registry, state)   # 看门狗重启恢复：/resume + 首条消息

    print("\n🧑 你：", end="", flush=True)   # 首次输入提示（之后 _render_loop 在 agent 完成后打印）

    try:
        _render_loop(agent, event_q, worker, state, work_q, interactive=True,
                     quit_check=lambda: _quit_state["quit"], echo_pending=_cli_echo)
    except KeyboardInterrupt:
        # 兜底：SIGINT 处理器注册失败时才走到这（默认 KeyboardInterrupt 行为）→ 退出
        print("\n⏹ 已请求停止，等当前步完成…")
        agent._stop_flag = True
        try:
            from real_tools import stop_agent_processes
            stop_agent_processes(agent)
        except Exception:
            pass
        work_q.put(None)
        worker.join(timeout=120)
    finally:
        work_q.put(None)   # 确保 worker 退出
        if worker.is_alive():
            worker.join(timeout=5)
        stop_server_if_running()   # 若 /web 起过服务，退出时一并停掉释放端口
        agent.shutdown()    # 停后台服务（防孤儿进程）+ 停调度器
        mcp_mgr.shutdown()


if __name__ == "__main__":
    main()
