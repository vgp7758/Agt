"""agent.py —— 自主 Agent（事件化输出，CLI 与 Web 各取所需）。

输出抽象成结构化事件流：`_emit(event)`。若设了 `on_event`（如 Web 后端）则回调它；
同时若 `verbose=True` 则 `_print_event` 复刻原控制台格式。故 `chat.py`（不设 on_event、
verbose=True）输出与之前完全一致；`web.py` 设 on_event 把事件推给浏览器。

能力：ReAct 主循环、长程自主、单步并行工具、软 token 预算、Ctrl+C 优雅打断、
多模型热切换、多 Agent（self.sub_agents）、定时纯自主模式。
"""
from __future__ import annotations

import base64
import collections
import difflib
import json
import logging
import os
import re
import threading
import time

import config
from concurrent.futures import ThreadPoolExecutor, as_completed, wait as _cf_wait, TimeoutError as _FutureTimeout
from datetime import datetime
from typing import Callable, Optional, List

from background import ServiceManager, Scheduler
from llm_client import LLMClient, ImageUnsupportedError, LLMCancelled
from log import configure_logging
from longterm_memory import ensure_ltm
from plan_tools import restore_active_plan, clear_active_plan, _format_plan_block, PLAN_STORE
from spec_tools import (restore_active_spec, clear_active_spec, _format_spec_block,
                        _clear_active_spec, _set_active_spec, _emit_spec)
from session import Session, Step, ToolCall, repo_images_dir
from tools import Toolbox
from mdrender import render_cli   # LLM 回答的 CLI 渲染（表格→框线表，代码块→带边框）

_LOG = logging.getLogger("agt.agent")

# 看门狗工具硬超时（p_aa314b2f 2026-11）：单次工具执行超过此时长（默认 1200s=20min）→
# 注入「判卡死」结果文本让宿主继续跑（底层线程不杀——无法安全 kill，孤儿线程泄漏可接受）。
# 可经 settings.json watchdog_stuck_secs 配置。巡检侧（agent_watchdog.py）用同值判心跳静默。
_TOOL_STUCK_SECS = config.load_watchdog_stuck_secs()

# 自带超时/长等语义的工具白名单：串行路不重复包超时（双层超时会干扰「转后台」「显式长等」既有语义）。
_TOOL_TIMEOUT_WHITELIST = frozenset({
    "run_python", "run_shell",                    # 超时自动转后台（自带管家语义）
    "sleep", "wait_subagents",                    # 显式长等
    "remote_ask", "explore", "explore_resume",    # 参数化长等（timeout/budget 参数）
    "agent_prompt",                               # 全异步派活（立即返回）
    "skill_equip", "skill_use",                   # 技能服务装配/命令（可能长拉起）
})


def _tool_stuck_text(name: str, secs: float) -> str:
    """工具判卡死的注入文案（并行路 wait+fill 与串行路 fut.result 超时共用）。
    时长自适应单位：<90s 显示秒（测试/小阈值场景可读），≥90s 显示分钟。"""
    dur = f"{max(1, int(round(secs / 60)))}min" if secs >= 90 else f"{max(1, int(round(secs)))}s"
    return (f"[看门狗] 工具 {name} 执行超 {dur} 判卡死"
            f"（结果强制返回；底层线程已放弃，若占用资源请检查后台进程）")

# 白名单长等工具执行期间的心跳续期（用户提案 2026-11-26）：白名单工具不被工具硬超时包
# （自带超时/转后台/显式长等语义），但执行期间心跳不动——巡检（agent_watchdog）按 stuck_secs
# 判静默，sleep(1800) 20 分钟必中、拉 doctor。续期线程按间隔刷心跳，工具返回即停；
# 累计超 _HB_KEEPALIVE_MAX 停止续期（真卡死留给出巡检按常规判定）。
# 与 hold 闸门同一思想：设计内的等待不算卡死。
_HB_KEEPALIVE_INTERVAL = 30.0
_HB_KEEPALIVE_MAX = 3600.0      # sleep 的合法上限；超过即视为异常长等


class _HeartbeatKeeper:
    """with _HeartbeatKeeper(agent, name): —— 包住一次长等工具调用，期间维持 agent._hb_ts。"""

    def __init__(self, agent, name: str = ""):
        self._agent, self._name = agent, name
        self._stop = threading.Event()

    def __enter__(self):
        self._agent._hb_ts = time.time()   # 进入即刷（与线程池分支对称）
        try:
            threading.Thread(target=self._loop, name="hb-keepalive", daemon=True).start()
        except Exception:
            pass
        return self

    def _loop(self):
        t0 = time.time()
        while not self._stop.wait(_HB_KEEPALIVE_INTERVAL):
            if time.time() - t0 > _HB_KEEPALIVE_MAX:
                _LOG.warning("[心跳续期] 白名单工具 %s 已执行超 %ds，停止续期——之后交由看门狗按常规判定",
                             self._name, int(_HB_KEEPALIVE_MAX))
                return
            self._agent._hb_ts = time.time()

    def __exit__(self, *exc):
        self._stop.set()


# 以 path 为入参、对文件做 read-modify-write 的工具：同文件的多个调用必须串行，
# 否则并行线程会读同一快照→各自改写→后写覆盖先写（静默丢更新）。
_FILE_TOOLS = frozenset({"read_file", "write_file", "edit", "insert", "delete", "move",
                         "grep", "find_function"})

# Recent-file 快照跟屁虫：这些工具的参数里有明确的文件 path/file/script，step 完成后收集其全文速照。
# 只含【写】工具 + 黑盒执行器（run_python/run_script 可能写文件）——读工具（read_file/grep/find_function）
# 不配 recent-file：read 的 result 已是全文（挂了=投影里同一内容出现两次），grep/find 只返回命中片段，
# 全文快照纯膨胀（实测 grep 一下 2000 行文件 → 80K 字符全文进投影）。写语义不受影响：
# read→edit 场景下 edit 自己进集合，rf_map 仍挂最新改它的 call。
_FILE_SNAP_TOOLS = frozenset({"edit", "insert", "delete", "move", "write_file", "replace_lines",
                              "run_python", "run_script"})
_FILE_SNAP_MAX = 3         # 每步最多快照几个不同文件（防膨胀；同文件后面覆盖前面）
_SERVICE_EXIT_LOG_LINES = 50   # 后台服务退出时，tool 结果里附带的尾部日志行数

# 审批等待路由表（越界审批默认化配套，2026-11）：aid -> (Agent实例, entry)。WS 的 approval_response
# 只打到主 Agent 实例上，子 Agent（如 agent_notify 空闲唤起时借到主 Agent on_event）弹的审批卡
# 原本永远等不到解除、只能 600s 超时——按 id 查此表路由到真正等待的 Agent。
_APPROVAL_ROUTES: dict = {}

# ⏸ 进程级挂起状态（用户提案 2026-10-19：/hold 对 _main_ 与所有 sub-agent 同生效——
# 同一 agt 应用实例共享一把锁：CLI /hold、WebUI ⏸、/api/hold 三通道写这里，
# 所有 Agent（main + 子 Agent）的 react 步间等待同一个 event。Event set=放行 / clear=挂起，
# off 时 set() 广播唤醒全部等待者。每 agt 进程独立——"同一应用实例"即进程边界。）
_PROC_HOLD = {"on": False, "event": threading.Event()}
_PROC_HOLD["event"].set()   # 初始：不挂起

# 工具结果里的 data-URL 图片段（MCP ImageContent 经 mcp_client._extract_text 转来 / 普通工具返回）：
# _materialize_tool_result 把它落盘到 repo images/ 并替换成 <img>name</img> 标签（base64 不进存档）。
_DATA_URL_RE = re.compile(r"data:image/(png|jpe?g|gif|webp);base64,([A-Za-z0-9+/=]+)", re.I)

# —— 工作流生命周期钩子 —— 工具调用前后 workspace mtime 快照（真实副作用检测）——
# 排除两层：① 框架硬排除（_SNAP_EXCLUDE_DIRS：.git/.agent 等运行时目录，gitignore 没写也要排）
#          ② workspace/.gitignore 里的全部模式（目录剪枝 + 通配匹配；跳过注释/空行/! 否定模式）
# node_modules 等包管理器目录（用户实锤 2026-11-12：npm install 后几万依赖文件 mtime 全变，
# 全量涌入「本轮变更文件」并把 .d.ts 渲染成视频控件）——框架级常识排除，不依赖用户配 .gitignore。
_SNAP_EXCLUDE_DIRS = frozenset({
    ".git", ".agent", ".agt",
    "node_modules", ".venv", "venv", "__pycache__",
})


def _load_gitignore_patterns(workspace) -> list:
    """读 workspace/.gitignore → fnmatch 模式列表（去注释/空行；! 否定模式跳过——重新包含语义简化不支持）。
    返回 (patterns, anchored)：anchored 为根锚定（以 / 开头）的子集，单独匹配。"""
    gi = workspace / ".gitignore"
    pats, anchored = [], []
    try:
        for ln in gi.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#") or ln.startswith("!"):
                continue
            if ln.startswith("/"):
                anchored.append(ln.lstrip("/").rstrip("/"))
            else:
                pats.append(ln.rstrip("/"))
    except Exception:
        pass
    return pats, anchored


def _make_gitignore_filter(workspace):
    """构造 (keep_dir, keep_file) 两个谓词：gitignore 模式未命中才保留。
    - 锚定模式（/dist）：只匹配根层路径
    - 目录模式（dist/ 或与某目录名全等的模式）：路径中任一段命中即剪枝/排除
    - 通配模式（*.pyc / *.egg-info）：fnmatch 匹配任意层级 basename 或全路径"""
    import fnmatch as _fm
    pats, anchored = _load_gitignore_patterns(workspace)
    # egg-info 这类 dist 产物即使没写 gitignore 也按惯例排除
    pats = pats + ["*.egg-info"]

    def _seg_or_fnmatch(name: str, pat: str) -> bool:
        return name == pat or _fm.fnmatch(name, pat)

    def keep_dir(rel: str) -> bool:
        """rel 为目录相对路径（无尾斜杠）。目录被剪枝 → 整棵子树不进快照。"""
        name = rel.rsplit("/", 1)[-1]
        if any(_seg_or_fnmatch(name, p) for p in pats):
            return False
        if any(rel == p or _fm.fnmatch(rel, p) for p in anchored):
            return False
        return True

    def keep_file(rel: str) -> bool:
        name = rel.rsplit("/", 1)[-1]
        # 任意目录段命中（目录模式作用到文件路径）或文件名/全路径通配
        segs = rel.split("/")
        if any(_seg_or_fnmatch(seg, p) for seg in segs for p in pats):
            return False
        if any(_fm.fnmatch(rel, p) or _fm.fnmatch(name, p) for p in pats):
            return False
        if any(rel == p or rel.startswith(p + "/") or _fm.fnmatch(rel, p) for p in anchored):
            return False
        return True

    return keep_dir, keep_file


def _workspace_snapshot() -> dict:
    """WORKSPACE 下所有文件的 mtime 快照 {相对路径(posix): mtime_ns}。
    排除 = 框架硬排除目录 + 嵌套 git 仓库整棵剪枝（git 同样不追踪其内部文件）
         + .gitignore 全部模式（目录级剪枝，不深入）。
    os.walk 全量扫描（排除后几百文件的仓库毫秒级）；OSError 单文件静默跳过。"""
    import os
    from real_tools import WORKSPACE
    keep_dir, keep_file = _make_gitignore_filter(WORKSPACE)
    snap = {}
    for root, dirs, files in os.walk(WORKSPACE):
        pruned = []
        for d in dirs:
            if d in _SNAP_EXCLUDE_DIRS:
                continue
            full = os.path.join(root, d)
            if os.path.exists(os.path.join(full, ".git")):
                continue   # 嵌套 git 仓库（clone 进来的完整仓库/.git 目录或子模块 .git 文件）→ 整棵剪枝
            rel = os.path.relpath(full, WORKSPACE).replace("\\", "/")
            if keep_dir(rel):
                pruned.append(d)
        dirs[:] = pruned
        for f in files:
            if f.endswith((".pyc", ".pyo", ".log", ".tmp")):
                continue
            p = os.path.join(root, f)
            try:
                rel = os.path.relpath(p, WORKSPACE).replace("\\", "/")
                if not keep_file(rel):
                    continue
                snap[rel] = os.stat(p).st_mtime_ns
            except OSError:
                continue
    return snap


def _diff_snapshots(before: dict, after: dict) -> list:
    """两份 mtime 快照对比 → 变化文件清单 [{"file","change"}]。
    change ∈ new（after 有 before 无）/ deleted（before 有 after 无）/ modified（mtime_ns 变化）。
    按文件名排序保证稳定。注：并行子 Agent 同刻写盘会一并计入（多报不漏报，方向安全）。"""
    changed = []
    for f, m in after.items():
        if f not in before:
            changed.append({"file": f, "change": "new"})
        elif before[f] != m:
            changed.append({"file": f, "change": "modified"})
    for f in before:
        if f not in after:
            changed.append({"file": f, "change": "deleted"})
    changed.sort(key=lambda x: x["file"])
    return changed

GRAY, RESET = "\033[90m", "\033[0m"
GREEN, RED = "\033[32m", "\033[31m"


def _render_edit_cli(path, old, new) -> str:
    """edit 的行级 diff 渲染（红删 / 绿增），只显示变化行，紧凑不刷屏。"""
    lines = [f"✏️ edit {path}"]
    for dl in difflib.ndiff((old or "").splitlines(), (new or "").splitlines()):
        if dl.startswith("- "):
            lines.append(f"  {RED}-{dl[2:]}{RESET}")
        elif dl.startswith("+ "):
            lines.append(f"  {GREEN}+{dl[2:]}{RESET}")
        # 跳过 "  "（不变行）与 "? "（ndiff 提示行）
    return "\n".join(lines)


def _render_write_cli(path, content, max_lines: int = 25) -> str:
    """write_file 的新建预览渲染（全绿 +，超长截断首 max_lines 行）。"""
    all_lines = (content or "").splitlines()
    show = all_lines[:max_lines]
    lines = [f"📝 write_file {path}（新建 · {len(all_lines)} 行）"]
    for l in show:
        lines.append(f"  {GREEN}+{l}{RESET}")
    if len(all_lines) > max_lines:
        lines.append(f"  {GRAY}…（省略 {len(all_lines) - max_lines} 行）{RESET}")
    return "\n".join(lines)


def _render_insert_cli(path: str, entries: list) -> str:
    """insert 的行级预览：→行号\n[文本块]，紧凑不刷屏。每块最多 20 行预览。"""
    lines = [f"✏️ insert {path}"]
    for ent in entries or []:
        ln = ent.get("line", "?")
        ct = (ent.get("content") or "").splitlines()
        preview = ct[:20]
        lines.append(f"  →{ln}")
        for c in preview:
            lines.append(f"     {c}")
        if len(ct) > 20:
            lines.append("     ...")
    return "\n".join(lines)


def _render_run_python_cli(code: str) -> str:
    """run_python 代码块预览（前 30 行），避免一行巨长。"""
    code = code or ""
    lines = code.splitlines()
    preview = lines[:30]
    more = f"\n   ... ({len(lines)} 行)" if len(lines) > 30 else ""
    return "🔧 run_python:\n   " + "\n   ".join(preview) + more



# —— @file: 文件引用展开（用户提案 2026-10-11）——
# 内容型字符串参数的值若【整值】匹配 @file:<path>：读该文件全文替换（代码块/message/prompt 等
# 长文本场景——先 write_file 存内容再引用，免长文进 JSON 的转义/体积痛）。相对路径基于 workspace
# （绝对路径亦可）；读失败原值透传并附警告。白名单参数——path/name 等路径/标识类参数不展开。
_FILE_REF_PARAMS = {"code", "message", "content", "prompt", "text",
                    "new_string", "old_string", "system"}


def _expand_file_refs(name: str, arguments) -> list:
    """@file:<path> 整值引用展开：返回附注清单（prepend 到工具结果；空清单=无展开）。
    整值匹配（strip 后完全形如 @file:xxx）——文本中 merely 出现 @file: 不触发，零歧义。"""
    if not isinstance(arguments, dict):
        return []
    import re as _re
    notes = []
    for k in list(arguments.keys()):
        if k not in _FILE_REF_PARAMS or not isinstance(arguments[k], str):
            continue
        m = _re.match(r"^@file:(.+)$", arguments[k].strip(), _re.S)
        if not m:
            continue
        raw = m.group(1).strip()
        from pathlib import Path as _P
        p = _P(raw)
        if not p.is_absolute():
            try:
                from real_tools import WORKSPACE as _WS
                p = _WS / raw
            except Exception:
                pass
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
            arguments[k] = content
            notes.append(f"📎 {k} = @file:{raw}（已展开 {len(content)} 字）")
        except Exception as e:
            notes.append(f"⚠️ {k} = @file:{raw} 读取失败（{type(e).__name__}）——参数按原值传")
    return notes


class Agent:
    def __init__(
        self,
        system: str,
        tools: Toolbox,
        *,
        enable_thinking: bool = True,
        max_steps: Optional[int] = None,
        token_budget: int = 0,
        temperature: float = 0.7,
        verbose: bool = True,
        recent_window_turns: int = 4,
        max_steps_per_turn: int = 200,
        model_name: Optional[str] = None,
        on_event: Optional[Callable[[dict], None]] = None,
        snapshot_manager=None,
        session_dir=None,
        registry=None,
        agent_id: str = "_main_",
    ):
        self.base_system = system
        # 看门狗心跳（p_aa314b2f 2026-11）：步循环顶 / 工具执行前后 / LLM 完成点刷新；
        # float 赋值原子无锁（读写容忍毛刺）——巡检侧读它判「静默超阈值」，只作信号源。
        self._hb_ts = time.time()
        self.tools = tools
        self.tool_groups: dict = {}   # 工具名 -> 来源模块（build_agent 注册时标注，供 /api/tools 分组）
        self.max_steps = max_steps   # None=未显式指定 → 下方读 settings.json 出厂默认（2026-11-15）
        self.token_budget = token_budget
        # ⏸ 挂起：进程级共享（用户提案 2026-10-19）——_hold 是 property 读全局 _PROC_HOLD，
        #   _main_ 与所有 sub-agent 同一把锁；不再 per-instance 初始化（此处赋值会走 setter
        #   意外解除全局挂起，必须不碰）。
        self.verbose = verbose
        self.on_event = on_event
        self.snapshot_manager = snapshot_manager
        self.registry = registry
        self.background_tasks: dict = {}   # 后台异步任务登记表 {id:{id,kind,name,task,status,session_dir,result,...}}；子 agent 异步化后供投影/wait
        self._bg_threads: dict = {}        # 异步子 agent 的后台线程 {agent_id: Thread}（仅内存，不持久化；wait_subagents 用它 join）
        self._declared_fallback = None     # react 主调用的回退链（用户裁定 2026-09-15）：.yml 声明了才有，
                                           # 未声明 = None = 无回退（不继承全局 settings 链——那条只给非 react 调用）
        self.model_name = model_name or config.DEFAULT_MODEL
        # /verbose 开关（用户提案 2026-12-18）：复用构造参数 verbose（L371 已赋值）——
        # off 时前端不渲染工具调用过程（tool_call/result/progress/thinking/stream），
        # 只显示「第 N 步」进度；CLI 事件打印同受此开关控制（_emit L611 既有语义）。
        # 内存态（重启复位 on，与 /hook 同语义）；切换经 _emit({"type":"verbose"}) 广播全部页面。

        self.llm = LLMClient(model_name=self.model_name,
                             temperature=temperature, enable_thinking=enable_thinking)
        self.session = Session(system, llm=self.llm, recent_window_turns=recent_window_turns,
                               max_steps_per_turn=max_steps_per_turn, session_dir=session_dir)
        # 统一切换钩子（meta.json 瘦身拆分 2026-11）：用户切换/回退 _advance/冷却重试都经
        # llm.switch_model → 这里回调 _on_model_switch（窗口副本同步 + 旧形态 flush + 档位
        # 建档 adopt-or-recalc）。主/子 Agent 各自注入（各自 session 独立建档，天然隔离）。
        self.llm.on_switch = self._on_model_switch
        # 显式缓存稳定 key（2026-12-06 用户提案）：Session 持有持久化 key，LLMClient 只在发请求时取。
        # 主/子 Agent 各自 session 独立——key 按 provider+session 隔离，天然不串缓存。
        self.llm.prompt_cache_key_provider = lambda provider, template=None: \
            self.session.get_prompt_cache_key(provider, template)
        # —— 队友 recap 已读表（用户提案 2026-09-30）：观察到的队友 recap 变化 → 标脏
        # （看板/团队投影提示"从什么变成什么"），与该队友互动（agent_prompt/ask/notify/query、
        # remote_*）时清脏。挂在 session.extra_state 上随档持久化（重启延续已读状态）。
        try:
            self._recap_seen = self.session.extra_state.setdefault("recap_seen", {})
        except Exception:
            self._recap_seen = {}
        # assembly DSL v2：workflow 装配项求值用的工具引用（session._asm_evaluate 消费）
        self.session._asm_workflow_tools = self.tools
        self.session._state_provider = self.capture_runtime_state  # session 落盘时收集 plan/自主模式状态
        self.session._system_extra_provider = self._runtime_system_extra  # system prompt 实时注入后台服务状态
        self.session._time_provider = self._runtime_time_block  # tail 每步注入实时时间（感知时段）
        # tail.remote（2026-09-01 从 SYSTEM 头部迁移）：远程实例清单动态注入——连接变化零缓存代价
        from agent_config import _func_remote_instances as _fri
        self.session._remote_provider = _fri
        # 长期记忆（per-repo，跨 session）：ensure_ltm 模块级单例（主/子 Agent 共享同一实例——
        # 外置工具 tools/builtin/ltm_tools.py 也走它，内存缓存不分裂）+ 挂两个注入 provider
        self.ltm = ensure_ltm(self.session.workspace)
        self.session._ltm_static_provider = self._ltm_static_block
        self.session._ltm_episodic_provider = self._ltm_episodic_block
        # 计划注入：加入计划后每轮把【当前计划】块注入 SYSTEM（id/title/design/进度），退出后为空
        self.session._plan_provider = self._plan_system_block
        # 施工方案（spec）注入：draft/committed/rejected 态 spec 每轮注入 SYSTEM（让 Agent 清楚在等批阅）；
        # approved 态由生成的 plan 接管注入（避免双重注入）。无活动 spec 返回 ''。
        self.session._spec_provider = self._spec_system_block
        self.session.utility_llm = self.utility_client()   # session 层短调用（摘要/命名）统一辅助模型
        self._task_guidance_provider_fn: Optional[Callable[[], str]] = None  # 由 chat.build_agent 注入（读 AGENTS.md/rules/skills）；set_session 转挂到新 session
        self._install_recorder()   # LLM 调用流水 recorder（投影分布 wrapper——见方法定义）
        # 日志：配置根 agt logger（文件跟 session 走 + 控制台默认 WARNING+），handler 接到 session
        self._log_handler = configure_logging()
        self._log_handler.set_session(self.session.workspace, self.session.name)
        self.session._log_handler = self._log_handler
        # 后台服务 + 定时调度（producer）→ inbox → run()内循环 / chat/web 消费者 串行触发
        self.inbox: collections.deque = collections.deque()
        self._notices: collections.deque = collections.deque()   # 非唤醒通知登记（service_exit 等）：不独立触发轮，下次自然轮以 seed 并入
        self._crash_wake_ts: dict = {}   # 服务异常退出唤醒退避表 {name: last_wake_ts}——5 分钟内同名第二次异常降级登记
        self._inbox_lock = threading.Lock()
        # 已消费 sub-agent 回执登记表（消费点对账，治双消费 2026-11）：wait_subagents 把
        # 子 Agent 结果作为工具返回交付当前轮后登记 aid；两个消费点（chat._worker batch
        # 过滤 / run() 轮末 pop）对账查询，命中即丢弃——防 inbox 副本被 _inbox_thread 抢跑
        # 进 work_q（去重删除扑空）后轮后再消费一次。source 级指纹仅限 subagent:<aid> 前缀
        # （aid 一次性实例、完成即终结不二次 push，source 级查杀无误杀；其它 source 零变化）。
        self._consumed_subagent = collections.deque(maxlen=500)  # FIFO 容量上限（防无界增长）
        self._consumed_subagent_set: set = set()                 # 并存 set：O(1) 查询
        self.services = ServiceManager(on_exit=self._on_service_exit)
        # 服务退出多播路由（用户提案 2026-10-16）：watcher(agent_id) → 该实例 inbox。
        # 由 multiagent 装配时注入（registry 在那侧）；None = 单播现行为。
        self._watch_router = None
        self.scheduler = Scheduler(self)
        self.cumulative_tokens = 0
        self.active_plan_id: Optional[str] = None  # 当前活动计划 id（Agent 上唯一的计划状态；完整计划在进程级 PLAN_STORE，active_plan/plan 均为派生 property）
        # —— 施工方案（spec）状态 ——
        self.active_spec_id: Optional[str] = None    # 当前活动 spec id（= 文件名 stem）；None=无活动 spec
        self.active_spec: Optional[dict] = None      # 当前活动 spec 完整 dict（单一事实源）
        self.pending_messages: List[str] = []  # 用户插入的消息队列（忙时插话 + schedule immediate 的步边界打断通道）
        # —— 插话响应模式（设置页 interrupt_mode；默认 boundary=边界响应）——
        # boundary：现状（Claude Code 做法）——插话入队，等下一步边界注入；
        # immediate：WorkBuddy 做法——插话到达即置 _interrupt_event，各执行点（LLM 流式/
        # run_python|run_shell/sleep/wait_until）响应中断并让本步尽快带插话重来。
        # 从盘读，主/子 Agent 构造时各自取同一全局配置（设置页改完主 Agent 由 apply_config setattr）。
        try:
            import config as _cfg_im
            self.interrupt_mode: str = _cfg_im.load_interrupt_mode()
        except Exception:
            self.interrupt_mode = "boundary"
        self._interrupt_event = threading.Event()   # 立刻响应模式的插话中断信号（本轮结束/注入后 clear）
        self._interrupt_lock = threading.Lock()     # pending_messages 原子取用（避免 append 与 clear 竞态丢消息）
        self._pending_interrupt_text: str = ""      # 中断触发时快照的插话原文（重推注入用，避免与队列竞态）
        # —— 工具没收（p_c0eebb19 步 5，2026-11-27）——
        # main 可经 agent_revoke 立刻收回子 Agent 的工具并中断其工作：置位后工具 fail-closed、
        # 步边界断轮、sleep 分片提前返回、名下后台进程终止。agent_prompt 再派活时自动清位恢复。
        self._revoked: bool = False
        self._revoked_reason: str = ""

        # —— 工作流生命周期钩子（每轮 run 开头重置）——
        self._hook_notes: list[dict] = []       # 待注入的 system 旁注（before_tool/after_tool/before_answer），每项 {hook, name, result}
        # 钩子工作流错误挂起队列（2026-11-17 用户裁定：错误与 result 分离）：钩子执行中收集的
        # 节点级错误（含顶层异常），在下一次投影 _chat_msgs 时作为 system-reminder 尾部一段
        # 附加（一次性可见，投影后清空）——不再把错误文本混进 result 注入当轮。
        self._hook_errors_pending: list[dict] = []
        self._answer_redo_draft: Optional[str] = None   # before_answer 重跑时上一次草稿（临时 assistant 续接）
        self._last_answer_draft: Optional[str] = None   # 收敛判据：上次注入所针对的草稿
        self._answer_inject_count: int = 0      # 本轮 before_answer 注入次数（封顶 5 防死循环）
        self._turn_end_inject_count: int = 0    # 本轮 turn_end 注入次数（封顶 3 防死循环）
        # —— Agent 注册表（多 Agent 协作通信）——
        self.agent_id: str = agent_id or "_main_"   # 本 Agent 在 registry 中的 id（子 Agent 创建时显式传入，默认主 _main_）
        self._active_target: str = "_main_"  # 当前用户直接交互的目标 agent_id（/agent 切换）
        self._recap: str = ""           # 最近一轮的 recap（队友可见，不进入自己的上下文）
        self.dump_projections: bool = False  # 投影转储开关（设置页/斜杠改；2026-10-15 起子 Agent 同步跟随）
        self._boot_ts: float = time.time()   # 本进程启动时刻——inbox 恢复时判定"陈旧 service_exit"用（2026-10-23）
        # 子 Agent 跟随（用户实锤 2026-10-15：worker 施工几十步无一转储文件——/config 只设
        # 主 Agent 实例，SubAgent 新建实例恒 False。改为构造时读 settings.json 全局开关，
        # 主/子 Agent 同源；主 Agent 运行中 /config 覆盖仍即时生效（实例属性优先）。
        try:
            import json as _json
            _st = __import__("paths").AGT_DIR / "settings.json"
            if _st.exists():
                self.dump_projections = bool(
                    (_json.loads(_st.read_text(encoding="utf-8")) or {}).get("dump_projections"))
        except Exception:
            pass
        # 工具执行超时（实例级，用户裁定 2026-11-15）：构造时读 settings.json 的 tool_timeout
        # 作初始值（出厂默认，主/子 Agent 同源继承）；运行中各自 set_tool_timeout 独立调整
        # （只改本实例，不写全局、不影响其它 Agent——worker 长构建调大不再拖累同进程兄弟）。
        try:
            self.tool_timeout: int = config.load_tool_timeout()
        except Exception:
            self.tool_timeout = 10
        # max_steps 出厂默认解析（用户裁定 2026-11-15：默认 50→200）：未显式传时读 settings.json
        # ——一切构造路径（主/子 Agent、resume 重建）同源跟随；显式传参（子 Agent .yml 声明/
        # 派活覆盖）优先。治「设置页改了 → 实例值仍 50」的脱节（chat.py 此前硬编码 50 是病灶）。
        if self.max_steps is None:
            try:
                self.max_steps = config.load_max_steps_default()
            except Exception:
                self.max_steps = 200
        self._fs_snap: Optional[dict] = None  # 最近一次 workspace mtime 快照（after_tool 钩子的 changed_files 基准；链式复用省一半扫描）
        self._turn_changed_calls: list = []   # 本轮产生文件变更的工具调用原文 [{call_id,name,arguments,result_preview,changed_files}]——before_answer 钩子（wiki 维护等）直接消费，免子 Agent read_file
        # —— 重复工具调用检测（loop_breaker·2026-11-22 用户提案，详见 _check_tool_loop）——
        # 窗口跨轮保留（循环行为常跨轮尾巴），触发标记每轮复位（每轮最多切一次）。
        self._recent_tool_calls = collections.deque(maxlen=self._LOOP_WINDOW)
        self._loop_breaker_fired = False    # 本轮已触发（防重入；轮初复位）
        self._loop_breaker_restore = ""     # 被临时 ban 的模型名（轮结束 finally 恢复）
        self._loop_breaker_on = True        # 开关（轮初读 settings loop_breaker，默认开）
        # 统一辅助模型（settings.json utility_model；空=跟随主模型）：所有 LLM 短调用共用——
        # recap 总结 / RAG 检索 / reasoning 补全默认 / 工作流 LLM/意图节点默认。
        # 兼容旧字段 retrieval_model / recap_model（config.get_utility_model 内部处理）。
        # p_ea32ad4f：utility_model 退居 short-req 场景的旧键兼容（resolve_scenario 内部处理）；
        # 短调用统一走 scenario_client（utility_client()=其兼容包装），_utility_llm 保留给旧读点。
        try:
            import config as _cfg
            self.utility_model: str = _cfg.get_utility_model()
        except Exception:
            self.utility_model = ""
        self._utility_llm = None   # 旧辅助 client 缓存槽（utility_client 已迁 scenario_client；保留防旧读点 AttributeError）
        self._scenario_llms: dict = {}   # p_ea32ad4f：per-scenario LLMClient 缓存 {场景名: client}（commands._invalidate_scenario_caches 清）
        if self.registry is not None:
            if self.agent_id == "_main_":
                # 防覆盖（用户实锤 2026-09-02）：SubAgent 包装创建内嵌 Agent 时也传了 registry——
                # 用默认 "_main_" 注册会覆盖真实主 Agent 的条目（此后 _route_answer 查 _main_
                # 拿到的是子 Agent → answer 推进子 Agent 自己的 inbox，主 Agent 永远收不到）。
                # 防御：registry 已有活体 _main_ 且不是本实例 → 跳过（子 Agent 由 multiagent.py
                # 用正确 agent_id 另行注册）。
                _existing = self.registry.lookup("_main_")
                if _existing is not None and _existing.agent is not None and _existing.agent is not self:
                    _LOG.debug("Agent.__init__: registry 已有主 Agent（%s），跳过 _main_ 注册", type(self).__name__)
                else:
                    self.registry.register("_main_", "main", "main", self.model_name,
                                           agent=self, task="", status="running")
            else:
                # 子 Agent：用正确 id/role 注册（2026-09-07 根治——此前子 Agent 构造时 agent_id
                # 仍为默认 "_main_"，走上面分支抢注/覆盖主槽 → 完成通知路由进错误的 inbox，
                # 主 Agent 收不到、子 Agent 吃自己的完成通知再开新轮自循环）。key=子 id、role=subagent，
                # 不碰 _main_ 槽。
                self.registry.register(self.agent_id, self.agent_id, "subagent", self.model_name,
                                       agent=self, task="", status="running")
        # FUNC_REGISTRY 运行时挂点（用户提案 2026-09-02）：spec_content/spec_steps/plan_content/
        # plan_steps/bg_services/get_team_profiles 等实例状态函数（agent_config.FUNC_REGISTRY）
        # 经模块级引用取数。只挂主 Agent——子 Agent 构造（agent_id 非 _main_）不覆盖主挂点。
        if self.agent_id == "_main_":
            try:
                import agent_config as _ac
                _ac.set_runtime_agent(self)
            except Exception:
                pass
        self.session._teammates_provider = self._teammates_block

    def recap_observe(self, key: str, cur: str) -> None:
        """观察到某队友（key: 'a:<agent_id>' / 'r:<server_id>'）的最新 recap——变化则标脏。
        基线 seen 只在互动时推进（recap_interact）；首次观察只记基线不标脏（防历史差误报）。"""
        try:
            tbl = getattr(self, "_recap_seen", None)
            if not tbl or not cur:
                return
            cur = cur[:200]
            e = tbl.get(key)
            if e is None:
                tbl[key] = {"seen": cur, "cur": cur, "dirty": False}
                return
            if (e.get("cur") or "") != cur:
                e["cur"] = cur
                e["dirty"] = True
        except Exception:
            pass

    def recap_interact(self, key: str) -> None:
        """与该队友互动（通信/派活/询问等）——清脏并把基线推进到当前值（recap 从此重新计变化）。"""
        try:
            e = (getattr(self, "_recap_seen", None) or {}).get(key)
            if e is not None and e.get("dirty"):
                e["seen"] = e.get("cur") or ""
                e["dirty"] = False
        except Exception:
            pass

    # ========== 事件输出 ==========
    def _print_only_emit(self, event: dict):
        """CLI 模式的流式回调：tool_stream/tool_progress 直接打印。"""
        t = event.get("type")
        if t == "tool_stream":
            print(f"{GRAY}{event.get('text', '')}{RESET}", end="", flush=True)
        elif t == "tool_progress":
            print(f"{GRAY}⏳ {event['name']} 已运行 {event['elapsed']}s，{event.get('lines', 0)} 行输出{RESET}")

    def _emit(self, event: dict):
        """发一个事件：回调 on_event（Web）；verbose 时打印（CLI）。
        事件统一打 agent_id 标（主=_main_，子 Agent=各自 id）——前端据此分流渲染
        （子 Agent 的 answer 分页显示，thinking/step 加 [id] 前缀），不再与主输出串台。"""
        event.setdefault("agent_id", self.agent_id)
        if self.on_event:
            try:
                self.on_event(event)
            except Exception:
                pass
        if self.verbose:
            self._print_event(event)

    def _materialize_tool_result(self, result, tool_name, args, cid) -> str:
        """工具结果里的 data-URL 图片段落盘到 repo images/，替换成 <img> 标签引用。base64 不进
        toollog/事件流/存档。线程安全：文件名含 cid（并行调用唯一）+ 序号。
        按当前模型 vision 分流（用户提案 2026-10-27；同日二审改 repo 级 SQLite 缓存）：
        · 视觉模型 → <img>{fn}</img>（投影层 _IMG_TAG_RE 命中 → image_url 看像素）；
        · 非视觉模型 → 委托配置内视觉卡片代看（describe_image_structured：先按 JSON 结构化
          提示词要坐标定位，解析失败回退文本姿势；按序回退最多 3 张 vision 卡，单次 60s）
          ——描述文本随结果返回，当步即知画面内容（含归一化+像素两套坐标）。
          描述查/写 repo 级缓存（~/.agt/repos/<repo_key>/img_desc_cache.db，跨 session/
          重启共享，用户裁定 2026-10-27）：先查命中，miss 才调视觉模型并记录。
          <img> 标签照放（切视觉模型/vision 子 agent 仍可回看像素）。"""
        result = result or ""
        matches = list(_DATA_URL_RE.finditer(result))
        if not matches:
            return result
        import img_cache
        vision = bool(getattr(self.llm, "vision_supported", False))
        out_dir = repo_images_dir(self.session.workspace)
        out, last = [], 0
        for idx, m in enumerate(matches):
            out.append(result[last:m.start()])
            try:
                ext = m.group(1).replace("jpg", "jpeg")
                fn = f"{cid}_{idx}.{ext}"
                data_url = m.group(0)
                (out_dir / fn).write_bytes(base64.b64decode(m.group(2)))
                if vision:
                    out.append(f"<img>{fn}</img>")
                    last = m.end()
                    continue
                # 视觉代看（2026-11-06 JSON 结构化优先）：像素换算基准先备好——
                #   _fs = 落盘图实际像素尺寸（PIL 读；失败 None → 描述里只留归一化坐标）
                #   _os = 原图尺寸：read_file 超 2048 缩放时 real_tools 把「[注：原图 WxHpx，
                #         已等比缩至 …]」注在 data URL 之前（取本 URL 前最后一个；没缩放/
                #         没附注 → None，像素基准回落 _fs）
                _fs = _os = None
                try:
                    from PIL import Image as _Img
                    with _Img.open(out_dir / fn) as _im:
                        _fs = (_im.width, _im.height)
                except Exception:
                    pass
                try:
                    _notes = list(re.finditer(r"原图\s*(\d+)\s*[x×]\s*(\d+)\s*px",
                                              result[:m.start()]))
                    if _notes:
                        _os = (int(_notes[-1].group(1)), int(_notes[-1].group(2)))
                except Exception:
                    pass
                h = img_cache.hash_of(data_url)
                row = img_cache.get_desc(self.session.workspace, h)
                if not row:
                    # JSON 结构化优先、解析失败回退文本姿势（用户裁定 2026-11-06）
                    from llm_client import describe_image_structured
                    r = describe_image_structured(
                        data_url, frame_size=_fs, orig_size=_os, timeout=60)
                    if r:
                        row = r
                        img_cache.put_desc(self.session.workspace, h, r[0], r[1])
                if row:
                    used, desc = row
                    # 前缀留图尺寸；坐标两套（归一化+像素）已由渲染层带进描述正文
                    _dim = (f" · 图 {_fs[0]}x{_fs[1]}px，坐标含归一化与像素两套"
                            f"（像素基准已注）" if _fs else "")
                    out.append(f"<img>{fn}</img>\n[视觉模型 {used} 代看{_dim}] {desc}")
                else:
                    out.append(f"<img>{fn}</img>"
                               f"[图片 {fn}：当前模型无视觉且视觉代理不可用（配置里加 vision 卡片"
                               f"可自动代看）；可委托视觉子 agent"
                               f'（agent_prompt("vision", "请描述 图片 {fn}")）]')
            except Exception:
                out.append(m.group(0))   # 落盘失败保留原 data URL（不丢信息）
            last = m.end()
        out.append(result[last:])
        return "".join(out)

    def _print_event(self, e: dict):
        """复刻原控制台输出格式（保证 CLI 行为不变）。"""
        t = e.get("type")
        if t == "user":
            print(f"\n🧑 用户：{e['text']}")
        elif t == "step":
            print(f"\n{GRAY}━━━ 第 {e['n']} 步 (累计 {e['tokens']} token) ━━━{RESET}")
        elif t == "warn":
            print(f"{GRAY}{e['text']}{RESET}")
        elif t == "budget_hit":
            print(f"\n⚠️ token 预算 ({self.token_budget}) 已用尽，强制收尾。" if self.token_budget else "")
        elif t == "thinking":
            print(f"{GRAY}[思考] {e['text']}{RESET}")
        elif t == "parallel":
            print(f"{GRAY}⚡ 并行执行 {e['count']} 个工具调用{RESET}")
        elif t == "tool_call":
            _n, _a = e["name"], e["arguments"]
            if _n == "edit":
                print(_render_edit_cli(_a.get("path", ""), _a.get("old_string", ""), _a.get("new_string", "")))
            elif _n == "write_file":
                print(_render_write_cli(_a.get("path", ""), _a.get("content", "")))
            elif _n == "insert":
                print(_render_insert_cli(_a.get("path", ""), _a.get("entries", [])))
            elif _n == "run_python" and _a.get("code"):
                print(_render_run_python_cli(_a.get("code")))
            else:
                print(f"🔧 调用 {_n}({_a})")
        elif t == "tool_result":
            prefix = f"   → [{e['name']}]" if e.get("parallel") else "   →"
            print(f"{prefix} {e['result']}")
        elif t == "answer":
            print("\n🤖 最终回答：")
            print(render_cli(e['text'].strip()))
            print(f"{GRAY}[本次累计 token: {e.get('tokens', self.cumulative_tokens)}]{RESET}")
        elif t == "wrap_up":
            print(f"\n⚠️ 达到最大步数 {self.max_steps}，强制收尾。")
        elif t == "wrap_answer":
            print("\n🤖 收尾回答：")
            print(render_cli(e['text'].strip()))
        elif t == "interrupted":
            print("\n\n⏹ 已中断（已完成的轮次保留在会话中，可用 /save 保存）。")
            for h in (e.get("recharge") or []):   # 配额/鉴权类失败 → 一键充值入口
                print(f"   💰 {h.get('provider')} 充值入口: {h.get('url')}")
        elif t == "tool_stream":
            # CLI 模式：流式输出直接 print，不加换行（全靠子进程自己控制）
            pass  # _print_only_emit 已在流式回调中处理
        elif t == "tool_progress":
            print(f"{GRAY}⏳ {e['name']} 运行中 {e['elapsed']}s，{e.get('lines',0)} 行输出{RESET}")
        elif t == "auto_wf_start":
            print(f"{GRAY}🔍 自动工作流[{e['name']}] 执行中…（参数 {e.get('param','?')}={e.get('input','')[:60]}）{RESET}")
        elif t == "auto_wf":
            print(f"{GRAY}🔍 自动工作流[{e['name']}] 完成: {e['text'][:120]}{RESET}")
        elif t == "auto_wf_error":
            print(f"{GRAY}❌ 自动工作流[{e['name']}] 失败: {e['text'][:120]}{RESET}")
        elif t == "message_queued":
            print(f"{GRAY}📨 消息已入队（队列大小：{e['queue_size']}）{RESET}")

    @staticmethod
    def _truncate(s, n=500):
        s = str(s)
        return s if len(s) <= n else s[:n] + f"...(+{len(s) - n}字)"

    def _file_key(self, tc):
        """返回该调用锁定的文件 key：同 key 的调用必须串行（防 read-modify-write 竞态丢更新）。
        非文件工具 / 无 path → None（可任意并行）。"""
        if tc.get("name") not in _FILE_TOOLS:
            return None
        p = (tc.get("arguments") or {}).get("path")
        if not p:
            return None
        try:
            from real_tools import WORKSPACE
            return str((WORKSPACE / p).resolve())   # 归一化绝对路径作 key
        except Exception:
            return None

    def _exec_tool(self, name: str, arguments) -> str:
        """工具执行统一入口。远端工具统一走 remote_call_tool（唯一入口，2026-10-12 用户裁定）。
        本方法内保留 arguments 里 remote_instance_id/server_id 的 pop 兼容层——退役的是
        schema 注入与粘性路由，历史投影里的旧姿势传参仍能路由（防老存档模型行为回归）；
        路由标记是元数据：pop 后不进远程参数、不进 toollog 存档（记录纯工具参数）。
        参数名沿革（2026-09-06 用户提案）：旧名 server_id 与工具自身同名参数易撞名
        （remote_* 管理族的 server_id 是【管理语义】）；新名 remote_instance_id 不撞名；
        旧名仅对非 remote_* 工具兼容保留。"""
        # 工具没收 fail-closed（p_c0eebb19 步 5，2026-11-27）：main 经 agent_revoke 没收后，
        # 本 Agent 的任何工具调用直接返回固定文案——不再执行（含远程路由/插件管线全跳过）。
        if getattr(self, "_revoked", False):
            reason = getattr(self, "_revoked_reason", "") or "未说明"
            return (f"[工具已没收] 主 Agent 已收回你的工具并中止本任务（原因：{reason}）"
                    f"——不要再调用任何工具，也不要尝试其它工具绕行。")
        # 后台任务发起者标记（用户裁定 2026-10-15）：run_python/run_shell 超时转后台时，
        # real_tools 从线程局部取 owner 记进 _bg_tasks，完成回执按 owner 路由——谁起的谁收。
        # 设位放这里是因为并行工具走线程池（_run_tools_parallel）：线程局部只在"真正执行工具的
        # 那个线程"里有效，统一入口逐个设位才能覆盖串行/并行/主/子 Agent 全路径。
        try:
            import real_tools as _rt_owner
            _rt_owner.set_bg_owner(self)
        except Exception:
            pass
        _REMOTE_ADMIN = ("remote_connect", "remote_disconnect", "remote_list",
                         "remote_message", "remote_ask", "remote_call_tool")   # 管理族双名均豁免：其 remote_instance_id/
        # 是管理语义（连谁/发给谁/调谁的工具——remote_call_tool 内部自己 route_remote_call，
        # 走通用路由会把整次调用发到对端再弹回来——套娃），非路由标记
        rid = ""                                            # 路由标记（兼容层：普通工具带 remote_instance_id 仍路由——
        # 历史投影/模型旧习惯不炸；正常远端调用统一走 remote_call_tool，2026-10-12 用户裁定）
        if isinstance(arguments, dict):
            if name.startswith(_REMOTE_ADMIN):
                # 旧名规范化（历史投影兼容）：管理族的 server_id → remote_instance_id（工具新签名）
                if "server_id" in arguments and "remote_instance_id" not in arguments:
                    arguments["remote_instance_id"] = arguments.pop("server_id")
            else:
                if "remote_instance_id" in arguments:
                    rid = str(arguments.pop("remote_instance_id") or "").strip()
                elif "server_id" in arguments:
                    rid = str(arguments.pop("server_id") or "").strip()   # 旧名兼容（历史投影习惯）
                if rid.lower() in ("self", "local", "_main_", "main"):
                    rid = ""                       # 显式本机（"_main_" 为旧粘性时代的切回关键字，兼容保留同义）
        # @file: 文件引用展开（用户提案 2026-10-11）：在远程路由【之前】——引用的是本地
        # 上下文的文件（模型 read_file/write_file 操作过的），展开成完整文本再发/再执行。
        _fr = _expand_file_refs(name, arguments)
        _fr_prefix = ("\n".join(_fr) + "\n\n") if _fr else ""
        if rid:
            # 兼容路由（粘性已退役 2026-10-12）：显式带标记才路由，成功即返回——
            # 无粘性继承、无默认远端、无切换提示（远端调用的正规入口是 remote_call_tool）
            try:
                from remote_tools import route_remote_call
                r = route_remote_call(rid, name, arguments)
            except Exception as e:
                return f"[远程执行失败] {type(e).__name__}: {e}"
            return (_fr_prefix + r) if _fr_prefix else r
        # 插件工具执行管线钩子（插件 SDK，2026-10-14 用户提案）：pre 可拒（deny 即不执行）、
        # post 可改写结果。无插件时两函数首行即返回（零开销）；钩子异常不炸管线。
        try:
            from plugins import run_pre_hooks as _pl_pre
            _deny = _pl_pre(name, arguments)
        except Exception:
            _deny = None
        if _deny:
            return f"[插件 {_deny.get('plugin', '')} 拒绝] {name} 未执行：{_deny.get('deny', '')}"
        r = self.tools.call(name, arguments)
        try:
            from plugins import run_post_hooks as _pl_post
            _r2 = _pl_post(name, arguments, r)
            if _r2 is not None:
                r = _r2
        except Exception:
            pass
        if _fr_prefix and isinstance(r, str):
            r = _fr_prefix + r
        # 越界放行提示（用户补充 2026-09-29）：审批放行的 workspace 外操作，提示并入工具结果——
        # 模型当步可见，防“静默错位写入”（写进了本地而非远端）。
        try:
            from real_tools import _tls
            _out = getattr(_tls, "outside", None)
            _tls.outside = None
            if _out and isinstance(r, str):
                r += (f"\n\n⚠️ [越界放行] 刚才访问的 {_out} 在 workspace 外（审批已放行）。"
                      f"若本意是操作远端实例的文件，请改用 remote_call_tool——请确认目标实例。")
        except Exception:
            pass
        return r

    # —— 工具审批（2026-09-28 用户提案）：workspace 外路径 / run_shell / run_python
    # 阻塞等用户在 WebUI 点同意/拒绝/一直同意（照 survey_tools.ask_user 的 Event 阻塞模式）。
    # 审批发生在 Popen 之前——工具超时/进度计时天然不包含审批等待段（"计时暂停"自动满足）。
    def _tool_approval(self, tool_key: str, detail: str) -> bool:
        """工具执行审批（阻塞等待用户响应）。tool_key: 粒度键（file_outside / run_python /
        run_shell——"一直同意"按此粒度记忆 session 级免问）。detail: 操作描述（路径/命令/代码预览）。
        600s 无响应自动拒绝（防 Agent 永久卡死）。file_outside 默认需审批（回调注入点在工具执行
        装配处）；run_python / run_shell 仍 opt-in（_approval_enabled，50052 教训）。"""
        _always = getattr(self, "_approval_always", None)
        if _always and tool_key in _always:
            return True
        import uuid
        aid = uuid.uuid4().hex[:8]
        ev = threading.Event()
        if not hasattr(self, "_approval_events"):
            self._approval_events = {}
        entry = {"event": ev, "result": None, "tool": tool_key}
        self._approval_events[aid] = entry
        _APPROVAL_ROUTES[aid] = (self, entry)   # id 路由：WS 应答只达主 Agent，子 Agent 卡片靠此表解除
        try:
            # 持久化 pending（2026-09-29 用户实锤：刷新 WebUI 后审批卡片消失但 Agent 仍阻塞——
            # 实时事件刷新即丢，历史恢复不渲染审批。存 extra_state → current_history 恢复后 re-emit）
            self.session.extra_state["_pending_approval"] = {"id": aid, "tool": tool_key, "detail": detail}
            self._emit({"type": "approval_request", "id": aid, "tool": tool_key, "detail": detail})
            granted = ev.wait(timeout=600)
        finally:
            self._approval_events.pop(aid, None)
            _APPROVAL_ROUTES.pop(aid, None)
            try:
                self.session.extra_state.pop("_pending_approval", None)
            except Exception:
                pass
        _res = entry["result"] or ("timeout" if not granted else "deny")
        self._emit({"type": "approval_resolved", "id": aid, "result": _res})
        if _res == "always":
            if not hasattr(self, "_approval_always"):
                self._approval_always = set()
            self._approval_always.add(tool_key)
            return True
        return _res == "allow"

    def resolve_tool_approval(self, aid: str, response: str):
        """WS action approval_response 入口：解除阻塞中的审批等待。response: allow/deny/always。
        本实例等不到该 id 时查全局路由表（子 Agent 弹的卡片由主 Agent 的 WS 应答解除）。"""
        entry = (getattr(self, "_approval_events", None) or {}).get(aid)
        if not entry:
            pair = _APPROVAL_ROUTES.get(aid)
            entry = pair[1] if pair else None
        if entry:
            entry["result"] = response
            entry["event"].set()


    # （历史）第一档路由白名单 _REMOTE_ROUTABLE 已随 2026-10-12 统一化退役：
    # 普通工具不再注入 remote_instance_id，远端调用统一走 remote_call_tool。

    def _llm_tool_schemas(self) -> list:
        """发给 LLM 的工具 schema 视图（2026-10-12·用户裁定：统一走 remote_call_tool）：
        普通工具【不再注入】remote_instance_id 路由参数——schema 干净、模型不会再漏传/误传；
        调远端实例的任意工具（含普通工具/远端独有工具/MCP）统一走 remote_call_tool（显式动作，
        语义清晰）。remote_* 管理族自带的 remote_instance_id 是管理语义（连谁/发给谁），保留。
        执行侧兼容保留（_exec_tool 收到带路由参数的调用仍路由——历史投影/模型旧习惯不炸）。"""
        import copy
        return [copy.deepcopy(s) for s in self.tools.schemas()]

    def _run_tools_parallel(self, calls: list, timeout: float = None) -> list:
        """并行执行一组工具调用，按原顺序返回结果。
        以【目标文件】为锁：同文件的多个调用按原顺序【串行】（避免 read-modify-write 竞态丢更新），
        不同文件 / 无文件工具【并行】。等价于"跨文件并行、文件内串行"。
        硬超时（p_aa314b2f 2026-11）：as_completed 无限等改 wait(timeout=) 整组限时——到点未完成的
        task 对应下标注入「判卡死」结果文本，results 恒满、宿主拿到完整结果继续跑；不 cancel
        （线程无法安全杀，孤儿泄漏可接受）。timeout=None 用 _TOOL_STUCK_SECS；单测传小值走注入路径。"""
        results = [None] * len(calls)
        groups: dict = {}   # file_key -> [orig_idx,...]（保持原顺序）
        free: list = []     # 不锁定文件的调用（各自独立并行）
        for i, tc in enumerate(calls):
            k = self._file_key(tc)
            (free.append(i) if k is None else groups.setdefault(k, []).append(i))
        # 每个 task = 一组同文件下标(组内串行) 或 一个 free 下标；tasks 之间并行
        tasks = [idxs for idxs in groups.values()] + [[i] for i in free]

        def _run_seq(idxs):
            out = []
            for i in idxs:
                tc = calls[i]
                try:
                    out.append((i, self._exec_tool(tc["name"], tc["arguments"])))
                except Exception as e:
                    out.append((i, f"[执行出错] {type(e).__name__}: {e}"))
            return out

        _tmo = _TOOL_STUCK_SECS if timeout is None else max(1.0, float(timeout))
        ex = ThreadPoolExecutor(max_workers=max(1, len(tasks)))
        try:
            futs = {ex.submit(_run_seq, idxs): idxs for idxs in tasks}
            done, not_done = _cf_wait(set(futs), timeout=_tmo)
            for fut in done:   # 到点的照常收割（收割顺序不再定，results 按 i 回填、原序不变）
                self._hb_ts = time.time()   # 心跳：并行收割进展
                for i, r in fut.result():
                    results[i] = r
            for fut in not_done:   # 超时未完成的 task：组内全部下标注入卡死文本（组内串行跑到一半也统一判卡死）
                for i in futs[fut]:
                    results[i] = _tool_stuck_text(calls[i]["name"], _tmo)
        finally:
            # shutdown(wait=False)：不阻塞等卡死线程（with 的 __exit__ 是 wait=True，会抵消超时语义）；
            # 孤儿线程继续跑到自然完成/卡死（无法安全 kill）——文案已提示用户检查后台进程。
            ex.shutdown(wait=False)
        return results

    # —— 工具硬超时（p_aa314b2f 2026-11）：串行路的统一看门狗包装 ——
    # 共享线程池（类属性，所有 Agent 实例共用 2 个工作线程）：卡死工具占住线程时，
    # 后续工具调用排队等 result 超时——串行路本来就是一个接一个，2 并发够用。
    _TOOL_GUARD_EX = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tool-guard")

    def _exec_tool_guarded(self, name: str, args: dict, timeout: float = None) -> str:
        """单工具执行 + 硬超时：白名单工具（自带超时/转后台/显式长等语义）直调不重复包；
        其余提交共享线程池 + fut.result(timeout=) 限时——超时返回「判卡死」结果文本，
        宿主拿到结果继续跑（底层线程不杀——无法安全 kill，孤儿泄漏可接受）。
        timeout=None 用 _TOOL_STUCK_SECS；单测传小值走注入路径。非超时异常原样上抛（行为同直调）。"""
        if name in _TOOL_TIMEOUT_WHITELIST:
            # 白名单直调（不包硬超时）——但执行期间要维持心跳（用户实锤 2026-11-26：sleep(1800)
            # 到 20 分钟被巡检判静默、拉 doctor）。续期器包住调用：返回即停；超 _HB_KEEPALIVE_MAX 停止续期。
            with _HeartbeatKeeper(self, name):
                return self._exec_tool(name, args)
        _tmo = _TOOL_STUCK_SECS if timeout is None else max(1.0, float(timeout))
        fut = self._TOOL_GUARD_EX.submit(self._exec_tool, name, args)
        self._hb_ts = time.time()   # 心跳：工具进入执行
        try:
            r = fut.result(timeout=_tmo)
            self._hb_ts = time.time()   # 心跳：工具完成
            return r
        except _FutureTimeout:
            _LOG.warning("[看门狗] 串行工具 %s 执行超 %ds 判卡死（强制返回，宿主继续）", name, int(_tmo))
            return _tool_stuck_text(name, _tmo)

    def _react_chain(self):
        """react 主调用用的回退链（用户裁定 2026-11-27：所有调用场景 fallback 默认按 default 处理，选了就用选的）：
        .yml 声明了 fallback → 声明的链（最高优先）；未声明 → default 场景链；default 空链 → None（跟随
        主模型、无回退，语义不变）。每次现算——用户改设置页 default 链后下一轮即生效。"""
        df = getattr(self, "_declared_fallback", None)
        if df is not None:
            return list(df)
        try:
            import config as _cfg
            return list(_cfg.resolve_scenario("default") or []) or None
        except Exception:
            return None

    # —— 重复工具调用检测（loop_breaker·2026-11-22 用户提案）——
    # 场景：个别模型（如 moss）思考很长、干完活后陷入 rename_session/add_memory 之类的
    # 无意义重复调用一直不收尾。近 10 次调用中同工具同参 ≥5 次（或管理类工具同名 ≥5 次，
    # 防参数微调变体）→ 判定循环：当前模型 temp_ban ~2 分钟 + 回退链下一位接管收尾，
    # 本轮结束自动恢复（步循环 finally 统一出口——正常/收尾/中断/异常全覆盖）。
    _LOOP_WINDOW = 10          # 检测窗口（最近 N 次工具调用）
    _LOOP_THRESHOLD = 5        # 触发阈值（窗口内同指纹出现次数）
    _LOOP_BAN_SECS = 120.0     # ban 时长（轮结束恢复时提前解禁）
    # 管理类一次性工具名单：正常流程不会窗口内连调 5 次——参数微调变体也按名字计（B 判据）
    _LOOP_PRONE_TOOLS = {"rename_session", "add_memory", "update_memory", "save_skill"}

    def _check_tool_loop(self, calls) -> Optional[tuple]:
        """把本批 calls 记入滚动窗口并检测循环。返回 (name, count, why) 或 None。
        A 判据=同 (工具名, 参数指纹) ≥阈值（用户原案）；B 判据=管理类工具同名 ≥阈值
        （add_memory 每次微调 title/content 的变体循环抓得住）。触发方负责清窗防误伤。"""
        import hashlib as _hl
        for tc in (calls or []):
            try:
                fp = _hl.md5(json.dumps(tc.get("arguments") or {}, sort_keys=True,
                                        ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
            except Exception:
                fp = ""
            self._recent_tool_calls.append((str(tc.get("name") or ""), fp))
        if not self._recent_tool_calls:
            return None
        cnt = collections.Counter(self._recent_tool_calls)
        for (n, _fp), c in cnt.items():
            if n and c >= self._LOOP_THRESHOLD:
                return n, c, "同参重复"
        for n, c in collections.Counter(n for n, _ in self._recent_tool_calls).items():
            if n and c >= self._LOOP_THRESHOLD and n in self._LOOP_PRONE_TOOLS:
                return n, c, "管理工具高频"
        return None

    def _fire_loop_breaker(self, name: str, count: int, why: str):
        """触发循环熔断：temp_ban 当前模型 + 沿 react 链切下一位接管；轮结束恢复（finally）。
        链选取：react 链（yml 声明）优先，空则实例链（settings 全局）；环形取下一位。
        无链可切只 emit warn 提示手动 /model（不 ban——ban 了没接班人只会把轮卡死）。"""
        cur = self.llm.model_name
        chain = self._react_chain() or list(getattr(self.llm, "fallback_chain") or [])
        nxt = None
        if cur in chain:
            i = chain.index(cur)
            ordered = chain[i + 1:] + [m for m in chain[:i] if m != cur]
            nxt = next((m for m in ordered if m and m != cur), None)
        elif chain:
            nxt = chain[0] or None
        if not nxt:
            self._emit({"type": "warn",
                        "text": f"⚠️ 检测到疑似工具调用循环（{name} ×{count}，{why}），"
                                f"但无可用回退链——请手动 /model 切换模型收尾"})
            return
        try:
            self.llm.temp_ban(cur, self._LOOP_BAN_SECS)
        except Exception as e:
            _LOG.warning("loop_breaker temp_ban 失败（继续切换）：%s", e)
        self._loop_breaker_restore = cur
        self.switch_model(nxt, _user_initiated=False)
        self._emit({"type": "warn",
                    "text": f"⚠️ 检测到疑似工具调用循环（{name} ×{count} 次，{why}）——"
                            f"已临时 ban {cur} 约{int(self._LOOP_BAN_SECS)}s，由 {nxt} 接管收尾；"
                            f"本轮结束后自动恢复 {cur}"})

    def _loop_breaker_restore_model(self):
        """轮结束恢复（步循环 finally 统一调）：切回被 ban 的模型 + 清其冷却键
        （恢复=选择与可用性都还原；ban 只为轮内换人收尾）。"""
        m = getattr(self, "_loop_breaker_restore", "") or ""
        if not m:
            return
        self._loop_breaker_restore = ""
        try:
            cd = getattr(self.llm, "_provider_cooldown", None)
            if isinstance(cd, dict):
                for k in [k for k in cd if k.startswith(m + ":")]:
                    cd.pop(k, None)
                # 斐波那契退避：同步清 per-key 实际冷却时长（否则残留陈旧项）
                cds = getattr(self.llm, "_cooldown_sec_by_key", None)
                if isinstance(cds, dict):
                    for k in [k for k in cds if k.startswith(m + ":")]:
                        cds.pop(k, None)
            if self.llm.model_name != m:
                self.switch_model(m, _user_initiated=False)
                _LOG.info("loop_breaker：轮结束，恢复模型 %s", m)
        except Exception as e:
            _LOG.warning("loop_breaker 恢复失败（忽略）：%s", e)

    def switch_model(self, name: str, _user_initiated: bool = False):
        """热切换模型。Session 共用 self.llm，故摘要调用也跟着切。
        _user_initiated=True 时（用户 /model 或 WebUI 下拉框），llm 会重建有效回退链
        （把新模型提前到链首）；回退路径切换不传此参数，不动链。
        窗口副本同步 / 旧 provider 形态 flush / 档位建档 adopt-or-recalc 全部在
        llm.on_switch 钩子（_on_model_switch）里统一做——本方法只负责名字指针，
        防双触发（meta.json 瘦身拆分 2026-11：回退路径也走同一钩子，修复此前
        回退时窗口副本不同步的缺口）。"""
        self.llm.switch_model(name, _user_initiated=_user_initiated)
        self.model_name = name   # 钩子里也会同步；这里显式保留（钩子异常时不失联）

    def _on_model_switch(self, name: str, user_initiated: bool, prev: Optional[dict] = None):
        """llm.on_switch 统一切换钩子（用户切换 / 回退 _advance / 冷却重试三路径都经它）：
        ① session 窗口副本 / fold_target_ratio / profile_detail_step / invalidate_detail_base
           同步（原 Agent.switch_model 内联逻辑挪入——回退路径此前不同步的缺口修复）；
        ② 旧 provider 形态 flush 落盘（tier_<旧provider>.json——用 prev 带来的旧名/旧指纹，
           此刻 llm 已是新档，直接取当前值会把旧形态写错文件）；
        ③ _decide_switch_shape：adopt 命中 → adopt_tier_shape（纯内存赋值，轮中同步安全）；
           未命中（无建档/指纹变/超窗/recalc 策略）→ invalidate_projection(async_rebuild=True)
           异步定型（React 下次装配经 _proj_lock 等待，回退发生在轮中也安全）；
        ④ adopt 命中发一条系统提示（♻️ fc/边界数）。
        prev：llm_client.switch_model 在 _apply_profile 之前抓的旧档快照
        {model_name, vision_supported}——旧 provider 建档的指纹要用它合成。"""
        prev = prev or {}
        prev_name = str(prev.get("model_name") or self.model_name or "")
        prev_vision = bool(prev.get("vision_supported",
                                   getattr(self.llm, "vision_supported", False)))
        # 旧 provider 指纹（窗口此刻还是旧值——必须在 ① 同步之前算）。
        # 2026-12-06 指纹去名：只由投影参数（vision 位|窗口）构成，prev_name 不再参与。
        try:
            old_fp = "|".join(str(x) for x in (prev_vision,
                                               self.session.max_effective_context_window))
        except Exception:
            old_fp = ""
        try:
            self.model_name = name
            self.session.max_effective_context_window = getattr(
                self.llm, "max_effective_context_window", None)
            # per-provider 缓存经济学参数同步（fold_target_ratio / detail_step）——折叠目标线
            # 与步距衰减跟随新 profile（DeepSeek 类 60x 差价配置切过去的瞬间生效）
            self.session.fold_target_ratio = getattr(self.llm, "fold_target_ratio", None)
            self.session.profile_detail_step = getattr(self.llm, "profile_detail_step", None)
            self.session.invalidate_detail_base()   # 窗口变 → base 重推导（显式配置除外）
        except Exception as e:
            _LOG.warning("_on_model_switch 窗口副本同步失败（忽略）：%s", e)
        try:
            self.session.flush_tier_shape(provider=prev_name, profile_fp=old_fp)  # 切走前保真旧形态
        except Exception as e:
            _LOG.warning("_on_model_switch 旧形态 flush 失败（忽略）：%s", e)
        shape = None
        try:
            shape = self.session._decide_switch_shape(name)
        except Exception as e:
            _LOG.warning("_decide_switch_shape 失败（按重算处理）：%s", e)
        if shape is not None:
            # adopt 命中：纯内存赋值（内部含冻结渲染清 + 账本置 dirty，切 provider 断前缀
            # 缓存 → 断点清账零成本）。⚠️ 不可再调 invalidate_projection——其 async_rebuild
            # 会后台跑 apply_simple_tiering 把刚采用的建档整个覆盖掉。
            self.session.adopt_tier_shape(shape)
            # 采用事件进日志抽屉（用户裁定 2026-11-12）：这是上下文工程的可观测事件，与
            # 毕业/折叠/保命阀同类——走 _LOG.info → agt.session handler → llm_log 事件（日志
            # 抽屉蓝灰行），不再发 system 事件占对话区（system 气泡是给用户看的交互反馈）。
            _LOG.info("♻️ 已采用 %s 档位建档（fc=%s 边界=%s）", name,
                      shape.get("fold_count", 0), len(shape.get("tier_boundaries") or []))
        else:
            # 未命中 → 异步全量重定型（apply_simple_tiering 放后台线程，切模型命令立即返回；
            # React 下次 messages_for_llm 经 _proj_lock 等待重定型完成后才组装发送）
            self.session.invalidate_projection(f"模型切换→{name}", async_rebuild=True)

    def _reload_main_dsl(self):
        """main.yml 热重载（mtime 惰性检测——用户提案 2026-09-07：改主 Agent DSL 免 /restart）。
        每轮 run 开始 stat 一次（~0.1ms）；mtime 变了才重读：
        assembly 清单 / hooks / fallback 三项全部重新应用——与 build_agent 启动路径同源
        （model 字段已退役，用户裁定 2026-11-18：首模型以会话存档为准，这里不再消费）。
        子 Agent 声明（.agent/agents/*.yml）本就每次 agent_prompt 现场读（即时生效），不归这里管。"""
        import os
        p = getattr(self, "_main_yml_path", None)
        if not p or not os.path.isfile(p):
            return
        try:
            m = os.path.getmtime(p)
        except OSError:
            return
        if m == getattr(self, "_main_yml_mtime", None):
            return
        self._main_yml_mtime = m
        try:
            from agent_config import load_agent_yml
            from pathlib import Path as _P
            from multiagent import _parse_assembly, _parse_hooks, _parse_agent_fallback
            meta, _ = load_agent_yml(_P(p))   # ⚠️ 必须 Path：str 走 path.suffix 会 AttributeError（静默吞）
            fb = _parse_agent_fallback(meta)
            if fb is not None:
                self.llm.set_fallback(fb[0], fb[1])   # 非 react 调用（钩子/工作流/recap）的实例链
                try:
                    self._declared_fallback = list(fb[0])   # react 链（只认声明；未声明→None）
                except Exception:
                    pass
            asm = _parse_assembly(meta)   # 2026-09-16 修：此前漏赋值，热重载跑此行必 NameError
            if asm is not None:
                self.session.set_assembly_plan(asm)
            hs = _parse_hooks(meta)
            if hs is not None:
                self.session.hook_specs = hs
            self._emit({"type": "system",
                        "text": "♻️ main.yml 已热重载（assembly/hooks/fallback 按最新声明生效；model 字段已退役）"})
        except Exception as e:
            self._emit({"type": "warn", "text": f"main.yml 热重载失败：{type(e).__name__}: {e}"})

    # ========== 运行时状态的存取（随 session 落盘/恢复）==========
    # —— 计划状态：进程级仓库派生（p_c6cde42a，2026-11-28）——
    # Agent 只持有 active_plan_id；完整计划在 PLAN_STORE（按 id 查、文件戳兜底外部修改）。
    # 旧读者（面板/装配/emit）继续读 active_plan/plan 属性，零改动自动走 store。

    @property
    def active_plan(self):
        """活动计划完整 dict 或 None（只读派生：PLAN_STORE 按 active_plan_id 取）。
        无 session/workspace、无 id、任何异常 → None（装配路径不能炸）。"""
        try:
            ws = getattr(getattr(self, "session", None), "workspace", None)
            pid = self.active_plan_id
            if ws is None or not pid:
                return None
            return PLAN_STORE.get(ws, pid)
        except Exception:
            return None

    @active_plan.setter
    def active_plan(self, value):
        """兼容旧赋值点：dict → 只记其 id（不 watch——订阅统一在 plan_tools._set_active）；
        None → 清 id。计划本体永远在 store，Agent 不持有副本。"""
        if value is None:
            self.active_plan_id = None
        elif isinstance(value, dict):
            self.active_plan_id = value.get("id")

    @property
    def plan(self):
        """计划 steps 的拷贝列表（兼容旧读者：wiki/commands/web/面板）。无活动计划 → []。"""
        try:
            return [dict(s) for s in (self.active_plan or {}).get("steps", [])]
        except Exception:
            return []

    @plan.setter
    def plan(self, value):
        """历史赋值点/构造参数兼容：no-op（steps 真相在 store，读时派生）。"""
        pass

    def capture_runtime_state(self) -> dict:
        """收集要随 session 存档保留的运行时状态（resume 时恢复）。"""
        out = {
            "plan_id": self.active_plan_id,   # 只存活动计划文件名；计划本体在 plans/<plan_id>.json
            "spec_id": self.active_spec_id,   # 只存活动 spec 文件名；spec 本体在 specs/<spec_id>.json
            "background_tasks": self.background_tasks,
        }
        # 定时任务（2026-09-18 修：extra_state 是 provider 覆盖式重建——Scheduler._persist 直写
        # extra_state 的值会被任意落盘抹掉，meta.json 从未出现 schedules，用户实锤；真源=Scheduler）
        try:
            sch = getattr(self, "scheduler", None)
            if sch is not None:
                items = sch.export_state()
                if items:
                    out["schedules"] = items
        except Exception:
            pass
        # 远程实例连接表（2026-09-18 二轮裁定：随 session 存档——切会话=切组网、新会话空表；
        # 真源=remote_tools.REMOTE_SERVERS，_persist_current 触发 save 时从这里收集）
        try:
            import remote_tools as _rt
            with _rt._LOCK:
                rs = {sid: it.get("url") for sid, it in _rt.REMOTE_SERVERS.items() if it.get("url")}
            if rs:
                out["remote_servers"] = rs
        except Exception:
            pass
        return out

    def restore_runtime_state(self, state: dict):
        """从存档恢复运行时状态（resume / 切换 session 后调用）。"""
        restore_active_plan(self, state or {})   # 活动计划：按 plan_id 从文件读回；空存档→清空；旧格式自动迁移
        restore_active_spec(self, state or {})   # 活动 spec：按 spec_id 从文件读回；空存档→清空
        self.background_tasks = (state or {}).get("background_tasks") or {}  # 后台任务登记表
        # 定时任务恢复（2026-09-18：标准恢复点——set_session/load 后 scheduler 已存在、
        # extra_state 已从 meta.json 读入；此前 Scheduler.__init__ 里调时机太早=空跑）
        try:
            sch = getattr(self, "scheduler", None)
            if sch is not None:
                sch.restore_state((state or {}).get("schedules") or [])
        except Exception:
            pass
        # 远程连接表恢复（2026-09-18 二轮：随 session 存档——切会话=切组网；后台探测入表、
        # 自连过滤；存档无键时读全局遗留份做一次性迁移）
        try:
            import remote_tools as _rt
            _rt.restore_servers((state or {}).get("remote_servers") or {})
        except Exception:
            pass
        # session 服务收藏拉起（用户裁定 2026-10-23：收藏从 main.yml 迁到 session 存档
        # <session_dir>/services.json——跟会话走；恢复点与 scheduler/remote 同位，保全 cwd 等完整参数）
        try:
            from multiagent import _ensure_session_services
            _ensure_session_services(self)
        except Exception:
            pass
        self._emit_plan_if_any()
        self._emit_spec_if_any()

    def set_session(self, session, restore_model: bool = True):
        """切换到指定 session：换引用 + 重新挂状态收集回调 + 恢复附加状态 + 同步 UI。
        所有 resume / reset / new_session 都应走这里，保证 provider 与附加状态一致。
        restore_model=True（默认）：按存档 meta.provider 恢复上次用的模型（用户裁定 2026-11-18：
        main.yml 的 model 字段退役，首模型只能以会话存档为准）；子 Agent 复活传 False——
        其模型由声明场景决定，声明优先于存档。"""
        _prev = self.session
        self.session = session
        try:   # 会话→owner 弱引用登记（p_c0eebb19 步 3 复核补强）：后台线程装配按 owner 读数
            from agent_config import bind_session_owner
            bind_session_owner(session, self)
        except Exception:
            pass
        # assembly DSL v2 转挂：清单/钩子声明/hooks 默认开关跟到新 session
        # （persona 在 assembly text: 项的场景，不转挂则切档后 persona 丢失）
        if getattr(_prev, "assembly_plan", None) is not None:
            session.set_assembly_plan(_prev.assembly_plan)
        session.hook_specs = getattr(_prev, "hook_specs", None)
        session.hooks_default_on = getattr(_prev, "hooks_default_on", True)
        session._asm_workflow_tools = self.tools
        session._asm_agent_id = self.agent_id
        session._state_provider = self.capture_runtime_state
        session._system_extra_provider = self._runtime_system_extra
        session._time_provider = self._runtime_time_block
        session._ltm_static_provider = self._ltm_static_block      # 长期记忆·静态层
        self._ltm_snap = None                                        # 快照重置：换档后首投影重读（记忆库已换）
        session._ltm_episodic_provider = self._ltm_episodic_block  # 长期记忆·情境层
        session._plan_provider = self._plan_system_block            # 当前活动计划·每轮注入
        session._spec_provider = self._spec_system_block            # 当前活动 spec·每轮注入
        session.utility_llm = self.utility_client()                  # session 层短调用（摘要/命名）统一辅助模型
        session._teammates_provider = self._teammates_block         # 团队感知·每轮注入
        session._task_guidance_provider = getattr(self, "_task_guidance_provider_fn", None)  # 任务指引·每轮重读
        session.system = self.base_system   # 读档用当前框架 system，丢弃存档里烤死的旧 task-guidance（防与新 provider 双重注入）
        self._install_recorder(session)   # LLM 调用流水跟到新 session（含投影分布 wrapper）
        # 辅助 client 的流水记录也跟到新 session（若有独立实例）
        if getattr(self, "_utility_llm", None) is not None and self._utility_llm is not self.llm:
            self._utility_llm.call_recorder = session.llm_calls.record
        session._log_handler = self._log_handler                   # 日志 handler 跟到新 session
        self._log_handler.set_session(session.workspace, session.name)
        self.restore_runtime_state(session.extra_state)
        self._restore_subagents()   # 扫描 session_dir/agents/ 恢复子 Agent 列表到 registry
        # —— 存档模型恢复（用户裁定 2026-11-18：main.yml 的 model 字段退役，首模型以存档为准）——
        # 覆盖全部恢复入口（/resume、/branch、/restart 恢复、WebUI 刷新恢复均经 set_session）。
        # 切换放在 load 之后：档位会经 _on_model_switch 再决策一次（adopt 命中零成本，未命中一次重算），
        # 且不会让钩子作用到旧 session。
        if restore_model:
            _sp = str(getattr(session, "_saved_provider", "") or "")
            _cur_model = getattr(self.llm, "model_name", "") or ""
            if _sp and _sp in (config.MODELS or {}) and _sp != _cur_model:
                try:
                    self.switch_model(_sp, _user_initiated=True)
                    _LOG.info("按会话存档恢复模型：%s", _sp)
                except Exception as _e:
                    _LOG.warning("按存档恢复模型 %s 失败（保留当前 %s）：%s", _sp, _cur_model, _e)
                if getattr(self, "_declared_fallback", None) is not None:
                    try:   # switch_model 重建了回退链，声明链需再压一遍
                        self.llm.set_fallback(list(self._declared_fallback), None)
                    except Exception:
                        pass
        self._inbox_restore()       # 从 inbox.jsonl 恢复未消费的后台消息（/restart 或崩溃后不丢）

    def _install_recorder(self, session=None):
        """给 self.llm 挂 llm_calls recorder（用户提案 2026-09-16）：react 记录附投影分布
        proj=[{n:段名, tok, pct}]——/stats 拖拽 tooltip 直接渲染当时上下文构成。
        __init__ 与 set_session（读档/切 session）都须调用——此前 set_session 直接赋裸
        session.llm_calls.record，把 wrapper 覆盖掉（用户实测：重启恢复 session 后所有
        react 记录都没 proj，而全新空 session 进程有）。
        取最近一次真实投影的 _proj_stats（messages_for_llm 装配口径）；非 react 场景不附。
        同名段合并（用户提案 2026-09-16）：asm:text / asm:func（同名=同注入方式）等装配段
        动辄十几条连续出现，逐条展示没信息量还挤掉后面的段——合并成一条带 ×N 计数。
        v2（同日用户实测两处修正）：① 同名段【全合并】不限连续（asm:text 两组中间隔
        file/tool 也合——同名同语义，位置信息无关紧要且更紧凑）；② asm:func（尾部·X）
        归一为 tail(易变环境块·X)——它们是同一条消息的两部分（tail merge 语义：steps 后
        动态内容统一并入末条），分开计数让用户误以为重复渲染。
        session 参数仅作兜底：wrapper 内动态取 self.session（切档后无需重挂）。"""
        import re as _re
        def _norm(n):
            m = _re.match(r"asm:func（尾部·(.+?)）", str(n or ""))
            if m:
                return f"tail(易变环境块·{m.group(1)})"
            return str(n or "?")

        def _merge_proj(secs):
            agg = {}   # 名 → 聚合（按首次出现顺序）
            order = []
            for s in secs:
                k = _norm(s.get("name"))
                if k in agg:
                    agg[k]["tok"] += s.get("tokens") or 0
                    agg[k]["cnt"] += 1
                else:
                    agg[k] = {"n": k, "tok": s.get("tokens") or 0, "cnt": 1}
                    order.append(k)
            out = []
            for k in order:
                o = dict(agg[k])
                if o["cnt"] > 1:
                    o["n"] = f"{o['n']} ×{o['cnt']}"
                out.append(o)
            return out

        def _rec_with_proj(rec: dict):
            try:
                cur = self.session
                if str(rec.get("scene", "")).startswith("react") and getattr(cur, "_proj_stats", None):
                    bd = cur.projection_breakdown()
                    merged = _merge_proj([{"name": s.get("name"), "tokens": s.get("tokens", 0)}
                                          for s in bd.get("sections", []) if s.get("tokens")])
                    # tools schema 提到最前（用户裁定 2026-09-16）：它是请求级参数（API 里先于
                    # messages），体积又大（~35K/12%）——藏尾部不如放头部醒目
                    _ts = [x for x in merged if str(x["n"]).startswith("tools schema")]
                    if _ts:
                        merged = _ts + [x for x in merged if not str(x["n"]).startswith("tools schema")]
                    tot = max(sum(x["tok"] for x in merged), 1)
                    rec["proj"] = [{"n": x["n"], "tok": x["tok"],
                                    "pct": round(x["tok"] * 100 / tot, 1)} for x in merged]
            except Exception:
                pass
            return cur.llm_calls.record(rec)
        try:
            self.llm.call_recorder = _rec_with_proj
        except Exception:
            pass


    def _emit_plan_if_any(self):
        """把当前 plan 推给 UI（resume 后让前端 plan 面板同步）。
        读 self.plan/self.active_plan 属性即走 PLAN_STORE（p_c6cde42a）：面板不吃陈旧副本。"""
        if getattr(self, "on_event", None):
            try:
                self.on_event({"type": "plan", "plan": [dict(s) for s in self.plan],
                               "plan_id": self.active_plan_id,
                               "plan_title": (self.active_plan or {}).get("title", "")})
            except Exception:
                pass

    def _plan_system_block(self) -> str:
        """当前活动计划的 SYSTEM 注入块（加入计划后每轮注入；退出/无计划返回 ''，session 不注入）。
        格式化逻辑在 plan_tools._format_plan_block，这里只做转发 + 异常兜底。"""
        try:
            return _format_plan_block(self)
        except Exception:
            return ""

    def _spec_system_block(self) -> str:
        """当前活动 spec 的 SYSTEM 注入块（draft/committed/rejected 态每轮注入；approved/无 spec 返回 ''）。
        格式化逻辑在 spec_tools._format_spec_block，这里只做转发 + 异常兜底。"""
        try:
            return _format_spec_block(self)
        except Exception:
            return ""

    def _emit_spec_if_any(self):
        """把当前 spec 推给 UI（resume 后让前端 spec 面板同步）。"""
        _emit_spec(self)

    # ========== 后台消息 inbox（producer → inbox → 串行消费者 → run） ==========
    # inbox 持久化：session_dir/inbox.jsonl（append-only + 消费时重写剩余）
    # push_message 时 append 一行 JSON {ts, source, msg, seed}；pop_inbox 时 popleft + 重写文件头。
    # 启动恢复（set_session 后）：若 inbox.jsonl 存在 → 逐行 load 回 deque。
    # 这样 /restart 或崩溃后 inbox 里的消息不丢——新进程的 inbox_thread 会捡到并触发 run。
    def _inbox_path(self):
        """inbox 持久化文件路径（跟 session_dir 走）。"""
        sdir = getattr(self.session, "session_dir", None)
        if not sdir:
            return None
        from pathlib import Path
        return Path(sdir) / "inbox.jsonl"

    def _inbox_persist_append(self, source, msg, seed):
        """append 一条到 inbox.jsonl（失败静默——内存 deque 已有，持久化是 best-effort）。"""
        try:
            p = self._inbox_path()
            if not p:
                return
            p.parent.mkdir(parents=True, exist_ok=True)
            import json as _j
            rec = {"ts": time.time(), "source": source, "msg": msg, "seed": seed}
            with open(p, "a", encoding="utf-8") as f:
                f.write(_j.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass   # 持久化失败不影响内存操作

    def _inbox_persist_rewrite(self):
        """消费后重写 inbox.jsonl（剩余条目）。失败静默。
        inbox 通常很短（几条），直接全量重写即可——不用 append+truncate 的复杂方案。"""
        try:
            p = self._inbox_path()
            if not p:
                return
            import json as _j
            with self._inbox_lock:
                items = list(self.inbox)
            if not items:
                # 空了：删文件（干净）
                if p.exists():
                    p.unlink()
                return
            tmp = p.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                for (src, msg, seed) in items:
                    f.write(_j.dumps({"ts": time.time(), "source": src, "msg": msg, "seed": seed},
                                     ensure_ascii=False) + "\n")
            os.replace(tmp, p)   # 原子替换
        except Exception:
            pass

    def _inbox_restore(self):
        """启动/set_session 时从 inbox.jsonl 恢复未消费的消息到 deque。
        陈旧 service_exit 过滤（用户实锤 2026-10-23：杀进程重开收到上个生命周期的服务
        退出推送）——杀进程瞬间服务与主进程同死，退出回调在死前把通知写进 inbox.jsonl；
        新进程恢复时这些通知描述的事件已随进程重置（session 服务会重新拉起），行动价值
        为零且吓人一跳。启动蜜月（quiet_secs）管不到这条路径——它管的是拉起后窗口内
        退出静默，这里管的是跨进程的陈旧通知。判定：ts < 本进程启动时刻的
        service_exit:* 条目直接跳过（其余类不滤——bg_task/subagent 等可能仍有跨重启价值）。"""
        try:
            p = self._inbox_path()
            if not p or not p.exists():
                return
            import json as _j
            boot = getattr(self, "_boot_ts", 0) or 0
            count = skipped = 0
            with open(p, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    rec = _j.loads(line)
                    src = str(rec.get("source") or "")
                    ts = float(rec.get("ts") or 0)
                    if boot and ts and ts < boot and src.startswith("service_exit:"):
                        skipped += 1
                        continue
                    with self._inbox_lock:
                        self.inbox.append((rec.get("source", ""), rec.get("msg", ""), rec.get("seed")))
                    count += 1
            if skipped:
                _LOG.info("inbox 恢复：跳过 %d 条陈旧 service_exit（上个进程生命周期，已随重开失效）", skipped)
            if count:
                _LOG.info("inbox 恢复了 %d 条未消费消息（从 %s）", count, p)
        except Exception as e:
            _LOG.warning("inbox 恢复失败: %s", e)

    def push_message(self, msg: str, source: str = "background", seed: Optional[dict] = None,
                     wake: bool = True):
        """后台/调度器推一条消息进 inbox，等 Agent 空闲时触发一轮 run。线程安全。
        被 background.Scheduler / ServiceManager / _bg 路由等后台线程调用。
        持久化：append 到 inbox.jsonl——/restart 或崩溃后新进程可恢复。

        seed（可选）= 一条合成工具记录 {tool, args, result, reasoning}，消费侧开新 turn 时
        会预置成一个 Step（渲染为 assistant(tool_use)→tool(结果)）。用于后台服务退出等异步事件：
        把退出结果+启动参数以 stop_service 工具结果的形式回传，Agent 醒来即在上下文里看到。

        wake=False（通知登记）：不进 inbox、不独立触发轮——防"通知→处理→又起服务→又退出→又通知"
        的套娃循环。通知暂存 _notices（不持久化，瞬时语义），下次自然轮开始时以 seed 并入该轮
        （run() 顶部 _drain_notices）。适合 service_exit 这类"告知即可、无需立即行动"的系统事件；
        子 Agent 反馈 / schedule 提醒 / 插话等"任务输入"语义的消息必须 wake=True。"""
        # 源头规范化（修复 2026-08-31·唤醒轮崩溃根因）：seed 契约是 dict——曾有条目传 list
        # 导致消费侧 _seed_steps 的 sd.get() 抛 AttributeError、唤醒轮秒崩（用户观察到
        # "turn_start 后卡住不进 repl"）。非 dict 在入口即包装，inbox/_notices 里永远不进
        # 坏 seed（消费侧防御仍在——双保险，历史持久化的坏条目靠消费侧兜）。
        if seed is not None and not isinstance(seed, dict):
            _LOG.warning("push_message 收到非 dict seed（source=%s，类型=%s）——已包装为 notice",
                         source, type(seed).__name__)
            seed = {"tool": "notice", "args": {"raw": str(seed)[:500], "source": source},
                    "result": "（原始 seed 为非 dict 结构，入口已自动包装）",
                    "reasoning": f"(系统通知（{source}）——seed 结构异常，降级展示)"}
        if not wake:
            with self._inbox_lock:
                self._notices.append((source, msg, seed))
            self._emit({"type": "background_trigger", "source": source,
                        "text": (msg or "")[:80], "queue_size": len(self._notices),
                        "seed": bool(seed), "wake": False})
            return
        with self._inbox_lock:
            self.inbox.append((source, msg, seed))
        self._inbox_persist_append(source, msg, seed)
        # _emit 永不抛（用户实锤 2026-11-06·回执双消费）：append/persist 已成后若 _emit
        # （WS 广播等渲染层）抛异常，调用方（deliver_notice 忙分支等）会走"兜底再投"——
        # 同一回执既留 inbox 又进插话队列，轮内步边界消费一次、轮末 inbox 再消费一次
        # （用户观察到的"轮期间已消费，轮结束又触发一轮再消费"）。渲染失败不该回滚
        # 投递语义：此处吞掉 emit 异常（仅日志）。
        try:
            self._emit({"type": "background_trigger", "source": source,
                        "text": (msg or "")[:80], "queue_size": len(self.inbox),
                        "seed": bool(seed)})
        except Exception as _e:
            _LOG.warning("push_message _emit 失败（不影响投递）: %s", _e)

    def pop_inbox(self, skip=None, only=None):
        """取一条 inbox 消息 (source, msg, seed)，空则 None。线程安全。
        两处消费点（run() 内循环 / chat/web 主循环 drain）都调它，锁保证不重复消费。
        skip：来源集合——这些来源的条目跳过、留在队列里（/pending -each 的逐条条目不走后台泵，
        留给轮末 / 专用触发逐条成轮——2026-11-27 用户裁定）；only：只取这些来源的条目。
        消费后重写 inbox.jsonl（移除已消费的条目）。"""
        with self._inbox_lock:
            item = None
            for i, it in enumerate(self.inbox):
                s = it[0]
                if skip and s in skip:
                    continue
                if only and s not in only:
                    continue
                item = it
                del self.inbox[i]
                break
            if item is None:
                return None
        self._inbox_persist_rewrite()
        return item

    def mark_subagent_consumed(self, aid: str):
        """登记一个已交付（结果已随 wait_subagents 工具返回）的子 Agent id——消费点对账登记表。
        幂等：重复登记无副作用。_inbox_lock 保护（与消费点 pop 同一把锁，读写互斥）；
        deque 满（500）淘汰最旧时同步从 set 移除，保持两者一致。"""
        with self._inbox_lock:
            if aid in self._consumed_subagent_set:
                return
            if len(self._consumed_subagent) >= self._consumed_subagent.maxlen:
                self._consumed_subagent_set.discard(self._consumed_subagent[0])  # 先摘最旧
            self._consumed_subagent.append(aid)   # 满 maxlen 时 append 自动淘汰队首
            self._consumed_subagent_set.add(aid)

    def is_consumed_subagent(self, source) -> bool:
        """查询某 inbox source 是否为已交付的 sub-agent 回执（消费点对账判据）。
        仅命中 subagent:<aid> 前缀且 aid 已登记 → True；其它 source（schedule/
        service_exit/bg_task 等可重复触发源）恒 False，行为零变化。"""
        if not isinstance(source, str) or not source.startswith("subagent:"):
            return False
        aid = source[len("subagent:"):]
        with self._inbox_lock:
            return aid in self._consumed_subagent_set

    def _drain_notices(self) -> list:
        """取出全部积压的非唤醒通知（wake=False 登记），返回 seeds 列表。
        run() 每轮迭代开始时调用——通知以合成 Step 并入【自然轮】（用户消息/子 Agent 反馈/
        schedule 提醒触发的轮），而非独立成轮。无 seed 的通知包成通用 notice seed。
        通知类轮不再触发 before_turn 钩子的无意义检索（自然轮的检索针对真实 user_message，语义正确）。"""
        with self._inbox_lock:
            items = list(self._notices)
            self._notices.clear()
        seeds = []
        for (src, msg, seed) in items:
            # 类型防御（修复 2026-08-31·bg_task 唤醒轮崩溃）：seed 必须是 dict——曾有条目
            # 传 list 导致 _seed_steps 的 sd.get() 抛 AttributeError，唤醒轮秒崩（用户观察到
            # "turn_start 后卡住不进 repl"）。非 dict 一律降级包装成 notice seed，绝不崩轮。
            if not isinstance(seed, dict):
                seed = {"tool": "notice", "args": {"source": src, "raw": str(seed)[:500]},
                        "result": msg or "",
                        "reasoning": f"(系统通知（{src}）——原始 seed 为非 dict 结构，已降级包装)"}
            if not seed:
                seed = {"tool": "notice", "args": {"source": src}, "result": msg or "",
                        "reasoning": f"(系统通知（{src}），供你知悉；无需专门处理)"}
            seeds.append(seed)
        return seeds

    def _seed_steps(self, seeds: list):
        """把一批合成工具记录预置成本轮 Step：每条 {tool, args, result, reasoning} 落 toollog +
        建一个 Step（单 ToolCall）add_step。使本轮首轮 _chat_msgs 就把它们渲染成
        assistant(tool_use)→tool(结果)——用于后台服务退出等异步事件，让模型在上下文里直接看到
        事件结果（含启动参数）而非一段纯文本通知。
        类型防御：非 dict 的 seed 降级包装（_drain_notices 同款——历史坏条目直通到这里也不崩轮）。"""
        for sd in seeds:
            if not isinstance(sd, dict):
                sd = {"tool": "notice", "args": {"raw": str(sd)[:500]},
                      "result": "（原始 seed 为非 dict 结构，已降级包装）",
                      "reasoning": "(系统通知——seed 结构异常，降级展示)"}
            cid = self.session.toollog.next_id()
            self.session.toollog.record(cid, sd.get("tool", ""), sd.get("args", {}),
                                        sd.get("result", ""))
            step = Step(reasoning=sd.get("reasoning", ""))
            step.tool_calls.append(ToolCall(call_id=cid))
            self.session.add_step(step)

    def _on_service_exit(self, name: str, entry: dict, rc: int):
        """ServiceManager 进程自行退出回调（读线程在 stdout 关闭后调）：
        把退出事件包成一条 stop_service 的合成工具记录推 inbox——args 带启动参数，
        result 带退出码+尾部日志+复盘。Agent 醒来时上下文里即是一条完整的工具调用记录，
        模型可直接据其决定是否重启/善后。手动 stop_service 不走这里（stop 时已置 manual_stop）。"""
        try:
            logs = list(entry.get("logs", []))[-_SERVICE_EXIT_LOG_LINES:]
        except Exception:
            logs = []
        startup = {
            "name": name,
            "command": entry.get("command", ""),
            "cwd": entry.get("cwd", ""),
            "started_at": (datetime.fromtimestamp(entry["started_at"]).strftime("%Y-%m-%d %H:%M:%S")
                           if entry.get("started_at") else ""),
            "pid": entry.get("pid"),
        }
        brief = f"rc={rc}" + ("（正常退出）" if rc == 0 else "（异常退出/崩溃）")
        seed = {
            "tool": "stop_service",
            "args": startup,
            "result": self._format_service_exit(name, startup, rc, logs),
            "reasoning": (f"(后台服务「{name}」已自行退出（{brief}），系统将其退出结果作为 "
                          "stop_service 工具结果注入供你查阅；注意这是服务自行退出，并非你主动 stop)"),
        }
        header = f"📨〔后台服务退出〕「{name}」已自行退出（{brief}）"
        # 唤醒策略（start_service 启动参数 on_exit_wake——调用方最清楚服务的重要性）：
        #   notify(默认) 通知进 inbox（持久化 inbox.jsonl，Agent 空闲时自动消费成轮；忙时排队到
        #                下一步边界注入）——保证可见不丢，且不打断进行中的轮（用户裁定 2026-09-23：
        #                默认从 never 翻转为 notify——旧 never 只进内存 _notices，若无自然轮永远看不到）
        #   never        仅内存登记（_notices，不触发轮、不持久化）——下次自然轮以 seed 并入；最安静
        #   crash        rc≠0 才进 inbox（服务死了要人管）+ 退避：5 分钟内同名第二次异常降级登记
        #                ——既保住"真正需要救"的场景，又封死套娃循环（通知→重启→又崩→又通知→♾️）
        #   always       任何退出都进 inbox（notify 同义别名，历史枚举保留）
        #   其它非空串   自定义提示 + 无条件进 inbox（用户裁定 2026-09-14·8000 实例实测）：LLM 常把
        #                本参数当"退出时的返回提示"填自然语言指令——按调用方本意：退出即通知，
        #                提示原文注入（Agent 醒来看到自己启动时留的指令照做）。
        # 注入姿势（on_exit_style，用户提案 2026-09-23 按实例可改）：
        #   tool(默认) 合成 stop_service 工具记录（启动参数+退出码+尾部日志——信息最全，现状形态）
        #   text       纯文本通知消息（轻量——仅 header+简要，不打工具记录）
        # rc==0 正常退出清退避状态（服务活过一次，重新计崩窗）。
        pol_raw = str(entry.get("on_exit_wake") or "notify").strip()
        pol = pol_raw.lower()
        custom_note = ""
        wake = False
        if pol in ("notify", "always"):
            wake = True
        elif pol == "crash":
            if rc != 0:
                now = time.time()
                wake = (now - self._crash_wake_ts.get(name, 0.0)) >= 300
                self._crash_wake_ts[name] = now
        elif pol not in ("never", "") and pol_raw:
            custom_note = pol_raw          # 非枚举非空 → 自定义提示（notify 语义进 inbox）
            wake = True
        if rc == 0:
            self._crash_wake_ts.pop(name, None)
        if custom_note:
            seed["result"] += (f"\n\n—— 启动时你留下的指令（on_exit_wake）——\n{custom_note}")
            seed["reasoning"] += f"（你启动该服务时留的指令：{custom_note[:300]}）"
            header += " ·附启动指令"
        # 注入姿势分流：text=纯文本轻量通知（不打工具记录）；tool/其它=合成 stop_service 记录（现状）
        style = str(entry.get("on_exit_style") or "tool").strip().lower()
        if style == "text":
            msg_text = (header + f"\n简要：rc={rc} · 启动命令：{entry.get('command', '')[:200]}"
                        + (f"\n—— 启动指令：{custom_note}" if custom_note else ""))
            seed_out = None
        else:
            msg_text, seed_out = header, seed
        # 多播（用户提案 2026-10-16）：watchers 非空 → 逐个路由到对应 agent 实例 inbox
        # （_watch_router 由 multiagent 注入，registry lookup）；本实例在名单里则自收。
        # 名单空/路由全失败 → 回退现行为（持有者自收，通知不丢）。
        watchers = [w for w in (entry.get("watchers") or []) if w]
        my_id = getattr(self, "agent_id", "_main_")
        routed = []
        if watchers and self._watch_router:
            for wid in watchers:
                if wid == my_id:
                    self.push_message(msg_text, source=f"service_exit:{name}", seed=seed_out, wake=wake)
                    routed.append(wid)
                elif self._watch_router(wid, msg_text, seed_out, wake, f"service_exit:{name}"):
                    routed.append(wid)
        if not routed:
            self.push_message(msg_text, source=f"service_exit:{name}", seed=seed_out, wake=wake)

    def _on_bg_task_done(self, bg_id: str, name: str, rc: int, owner=None):
        """后台任务（run_python/run_shell 超时转后台）完成回调（real_tools._bg_reader 触发，
        chat.py 装配时经 set_bg_notify 注入）。包成一条 check_bg_task 合成工具记录推 inbox 唤醒——
        转后台任务本来是同步等待（超时被迫转后台），结果通常是决策链一环，需要收到通知
        （用户提案 2026-08-30）；一次性任务跑完即报、无套娃循环，故 wake=True。
        忙时 push_message 的 inbox 机制天然排队到下一步边界注入，闲时立即唤醒。
        路由（用户裁定 2026-10-15）：owner = 发起者 Agent 实例——回执投给发起者本人（子 Agent 起
        的信号不再打给主 Agent）；owner 为 None 或不可用 → 本回调持有者自收（兜底，不失联）。"""
        try:
            from real_tools import _bg_tasks
            task = _bg_tasks.get(bg_id, {})
            out = "".join(task.get("output", [])[-40:])
        except Exception:
            out = ""
        ok = "✅ 正常结束" if rc == 0 else f"⚠️ 异常结束（rc={rc}）"
        rec = {"tool": "check_bg_task", "args": {"task_id": bg_id},
               "result": (f"[后台任务完成·自动通知] {name}（{bg_id}）{ok}。\n尾部输出：\n{out[-4000:]}")}
        header = f"📨〔后台任务完成〕「{name}」{bg_id}（{ok}）"
        # remote 调用方回执（2026-11-17 用户报障修复）：owner 是 ("remote_cb", url, token, caller)
        # ——本端只是"手"（/api/tool/exec 直执行，任务由远端实例经 remote_call_tool 发起），
        # 完成回执按外部注入协议 POST 回调用方 /api/callback（进调用方 inbox 唤醒），
        # 不再误投本端 agent。回发失败回落本 Agent 自收（不失联）。
        if isinstance(owner, tuple) and len(owner) == 4 and owner[0] == "remote_cb":
            try:
                import json as _json, urllib.request as _urq
                _, _cb_url, _cb_token, _cb_label = owner
                _payload = _json.dumps({"text": header + "\n" + rec["result"],
                                        "source": f"bg_task:{bg_id}"}, ensure_ascii=False).encode("utf-8")
                _rq = _urq.Request(_cb_url + "/api/callback", data=_payload,
                                   headers={"Content-Type": "application/json",
                                            "X-Cb-Token": _cb_token}, method="POST")
                with _urq.urlopen(_rq, timeout=10) as _rp:
                    _rj = _json.loads(_rp.read().decode("utf-8", "replace") or "{}")
                if _rj.get("ok"):
                    _LOG.info("bg 回执已回发远端调用方 %s（%s）", _cb_label, bg_id)
                    return
                _LOG.warning("bg 回执回发远端失败（%s 应答非 ok），回落本 Agent：%s", _cb_label, _rj)
            except Exception as _e:
                _LOG.warning("bg 回执回发远端异常，回落本 Agent：%s", _e)
        # seed=dict 直传（修复 2026-08-31·终验发现）：曾 seed=[rec]（list 包装）违反 dict 契约——
        # 消费侧 _seed_steps 的 sd.get() 崩唤醒轮（AttributeError），是 11:23 bg_task 唤醒崩溃的产地。
        # 三层防御（push 入口/drain/seed_steps）兜住后仍降级显示为 notice——产地修正后恢复标准
        # check_bg_task 合成记录（通知轮工具名/参数正确，不再依赖降级包装）。
        # 路由（用户裁定 2026-10-15）：谁发起的任务回执给谁——子 Agent 施工时跑的长任务
        # 不再把完成通知误推给围观的主 Agent（此前只推主 Agent：子 Agent 永远等不到自己那笔，
        # 主 Agent 却被不属于它的任务唤醒一轮）。owner 实例不可用/已销毁 → 兜底自己收，不失联。
        if owner is not None and owner is not self:
            try:
                from multiagent import deliver_notice
                if deliver_notice(owner, header, seed=rec, on_event=self.on_event):
                    return
            except Exception as _e:
                _LOG.debug("bg 回执按 owner 路由失败，回落本 Agent：%s", _e)
        self.push_message(header, source=f"bg_task:{bg_id}", seed=rec, wake=True)

    @staticmethod
    def _format_service_exit(name: str, startup: dict, rc: int, logs: list) -> str:
        """组装后台服务退出时塞进 tool 结果 content 的文本：退出判读 + 启动参数复盘 + 尾部日志。"""
        ok = "✅ 正常退出" if rc == 0 else f"⚠️ 异常退出/崩溃（rc={rc}）"
        lines = [
            f"【后台服务「{name}」自行退出】{ok}",
            "⚠️ 本服务系【自行退出】，并非你主动 stop_service。如需继续可重新 start_service。",
            "—— 启动参数（复盘）——",
            f"  command: {startup.get('command', '')}",
            f"  cwd: {startup.get('cwd', '') or '(默认)'}",
            f"  pid: {startup.get('pid')}  启动于: {startup.get('started_at', '')}",
        ]
        if logs:
            lines.append(f"—— 退出前最近 {len(logs)} 行输出 ——")
            lines.extend(logs)
        else:
            lines.append("—— 退出前无输出 ——")
        return "\n".join(lines)

    def _runtime_system_extra(self) -> str:
        """动态注入 system prompt 的运行时段：后台服务清单 + 技能装备提醒 + 子 Agent 任务看板。
        三者皆空返回空串（不注入）；有则 Agent 每步都能看到哪些在跑/已完成，不必自己查。"""
        parts = []
        svc = self.services.status_lines()
        if svc:
            parts.append("【后台服务状态】当前服务：\n" + "\n".join(svc))
        eq = getattr(self.session, "_equipped_skills", None) or {}
        if eq:
            lines = []
            for n, r in eq.items():
                d = (r or {}).get("desc") or ""
                lines.append(f"  · {n}" + (f"——{d}" if d else ""))
            parts.append("【技能装备中】\n" + "\n".join(lines) +
                         "\n技能是本轮临时能力：轮结束自动卸载；不需要时可提前 skill_unequip('技能名') 卸；"
                         "跨轮使用由 skill_use 自动重装备（服务重启秒级）。")
        board = self._format_subagent_board()
        if board:
            parts.append(board)
        return "\n\n".join(parts)

    def _format_subagent_board(self) -> str:
        """后台子 Agent / 异步任务看板：每项「名称 [agent_id] 任务 — 状态」。
        以 registry 为准（子 Agent 完成/失败时 registry 与 _agent_meta 已同步），
        不再用 background_tasks（主 Agent 不维护它）。"""
        if not self.registry:
            return ""
        try:
            team = self.registry.format_team(exclude_id=self.agent_id)
            if not team:
                return ""
            return team
        except Exception:
            return ""

    def _runtime_time_block(self) -> str:
        """tail 每步注入实时时间（秒级）+ 当前会话名，让 Agent 感知真实时段（深夜/工作日）
        并知道自己所在的会话（从而判断自动命名是否合适、是否该 rename_session）。
        persona 不再含日期（保前缀缓存稳定），现实时间与会话名统一由这里每步刷新进 tail。"""
        try:
            from datetime import datetime
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S %A")
            name = getattr(self.session, "name", "") or "(未命名)"
            return f"当前时间：{now}\n当前会话：{name}"
        except Exception:
            return ""

    def _ltm_static_block(self) -> str:
        """长期记忆·静态层注入：semantic 事实 + procedural 标题。失败静默不炸主循环。
        快照缓存（2026-09-17·用户提案：add_memory 只落盘，投影沿用旧文本保 ltm 段前缀
        byte-stable——不因记忆更新即时断缓存；到 system 归档/归一化点（session 归一化时
        _ltm_refresh_epoch 自增，本就是断缓存的时机）才重读刷新。set_session 换档时重置）。
        顺带刷新单例上的 _origin_session（外置 add_memory 工具读它记来源会话——provider
        每轮必被调，add_memory 发生在轮内，一定已更新）。"""
        try:
            self.ltm._origin_session = self.session.name or ""
            _ep = getattr(self.session, "_ltm_refresh_epoch", 0)
            if getattr(self, "_ltm_snap", None) is None or getattr(self, "_ltm_snap_ep", -1) != _ep:
                self._ltm_snap = self.ltm.static_block()
                self._ltm_snap_ep = _ep
            return self._ltm_snap or ""
        except Exception:
            return ""

    def _ltm_episodic_block(self, query: str) -> str:
        """长期记忆·情境层注入：按当前 user_message 召回 episodic（每轮按需）。失败静默。
        检索工作流接管：当 before_turn_retrieval 工作流（hook=before_turn）存在时，
        episodic 已由工作流统一召回（search_memory → collect → LLM 精排，kind=epi 候选），
        provider 不再注入，避免双重。工作流被删/重命名则自动回退到本 provider。"""
        try:
            from real_tools import WORKSPACE as _ws
            from workflow import get_hook_workflows
            if any(hw.get("name") == "before_turn_retrieval"
                   for hw in get_hook_workflows(_ws, "before_turn")):
                return ""
        except Exception:
            pass
        try:
            return self.ltm.episodic_block(query)
        except Exception:
            return ""

    def _teammates_block(self) -> str:
        """团队感知注入：列出 registry 中其他活跃 Agent，让本 Agent 知道队友的存在。
        无 registry 或无其他 Agent 时返回 ''（不注入）。"""
        if not self.registry:
            return ""
        try:
            return self.registry.format_team(exclude_id=self.agent_id)
        except Exception:
            return ""

    @staticmethod
    def _infer_persona_name(aid: str) -> str:
        """存档缺 _agent_meta 时按 agent_id 推断人设名（2026-11-27）：子 Agent 命名约定
        「<name>-<用途>」/「<name>_<用途>」——取能对上声明的最长前缀（worker-p_7dffae8b → worker、
        wiki-updater_4 → wiki-updater）；都对不上退回 agent_id（旧行为）。"""
        try:
            from multiagent import _agent_def_path
        except Exception:
            return aid
        best = None
        for i, ch in enumerate(aid):
            if ch in "-_" and i > 0:
                cand = aid[:i]
                try:
                    p = _agent_def_path(cand)
                except Exception:
                    p = None
                if p is not None and p.exists() and (best is None or len(cand) > len(best)):
                    best = cand
        return best or aid

    @staticmethod
    def _heal_agent_meta(agent_dir, aid: str, name: str, status: str):
        """存档缺 _agent_meta 时补写一份最小元信息并返回它（best-effort，失败返回 None 只记日志）。
        2026-11-27 20048 实锤：旧版 extra_state 覆盖式落盘把 _agent_meta 冲掉 → 重启恢复人设退化成
        agent_id → 续派被人设锁拒绝。model 取 meta.json 的 provider（有则用）。"""
        import json
        try:
            es_path = agent_dir / "extra_state.json"
            es = {}
            if es_path.exists():
                try:
                    es = json.loads(es_path.read_text(encoding="utf-8"))
                except Exception:
                    es = {}
            if not isinstance(es, dict):
                es = {}
            if es.get("_agent_meta"):
                return es["_agent_meta"]
            model = "?"
            mp = agent_dir / "meta.json"
            if mp.exists():
                try:
                    model = str(json.loads(mp.read_text(encoding="utf-8")).get("provider") or "?")
                except Exception:
                    pass
            meta = {"agent_id": aid, "name": name, "model": model, "task": "(历史任务)",
                    "caller_id": "", "recap": "", "status": status}
            es["_agent_meta"] = meta
            es_path.write_text(json.dumps(es, ensure_ascii=False, indent=2), encoding="utf-8")
            _LOG.info("_restore_subagents: %s 存档缺 _agent_meta，按声明名 '%s' 补写（status=%s）",
                      aid, name, status)
            return meta
        except Exception as e:
            _LOG.warning("_restore_subagents: %s 补写 _agent_meta 失败（忽略）：%s", aid, e)
            return None

    def _restore_subagents(self):
        """读档后恢复子 Agent 列表：扫描 session_dir/agents/，注册到 registry（历史条目
        agent=None，/agent 切换按需 lazy load）。【先扫后清 + 运行中豁免】——正文注释详述。"""
        if not self.registry:
            return
        # 【先扫后清 + 运行中豁免】（2026-11-08 20048 worker-p_f6025a03 失踪实锤修复）：
        # 旧实现"先清后扫"非原子——扫描半路异常 = registry 被清空且不补（45→1）；
        # 且清除段不豁免正在跑的复活实例（线程活着 entry 被删 → 页面/团队清单失踪、
        # 完成 update_status 落空）。改：①扫描先行（失败不动现 registry）；②清除时
        # 豁免 agent 活着且 _react_running 的条目（复活实例由自己的 _bg 尾部收尾）。
        sdir = getattr(self.session, "session_dir", None)
        if not sdir:
            _LOG.warning("_restore_subagents: session_dir 为空，跳过（registry 不动）")
            return
        from pathlib import Path
        import json
        agents_dir = Path(sdir) / "agents"
        if not agents_dir.exists():
            _LOG.debug("_restore_subagents: agents/ 目录不存在: %s（registry 不动）", agents_dir)
            return
        # ① 先扫描收集（不动 registry——异常时零伤害）
        to_reg = []   # [(register 参数…)]
        for ad in sorted(agents_dir.iterdir()):
            if not ad.is_dir():
                continue
            aid = ad.name
            if self.registry.lookup(aid):
                continue  # 已注册（当前运行中的）
            # 读 _agent_meta：extra_state.json 优先（meta.json 瘦身拆分新格式，顶层即
            # extra_state），缺失/空回退 meta.json 旧字段 extra_state._agent_meta（老存档兼容）
            am = {}
            es_path = ad / "extra_state.json"
            if es_path.exists():
                try:
                    es = json.loads(es_path.read_text(encoding="utf-8"))
                    if isinstance(es, dict):
                        am = es.get("_agent_meta") or {}
                except Exception:
                    pass
            if not am:
                meta_path = ad / "meta.json"
                if meta_path.exists():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        am = (meta.get("extra_state") or {}).get("_agent_meta") or {}
                    except Exception:
                        pass
            # 恢复状态修正：meta 存 running = 进程被杀时任务在跑（_bg 没来得及写终态）——
            # 重启物理上杀掉了所有 daemon 线程，恢复出的条目不可能还在跑。
            # 不修正的话看板谎报"忙"，攒批队列等忙碌消费者的判定会永久死锁
            # （busy_parse 白名单只认 ✅❌ 为空闲，running 行判忙）。
            st = am.get("status", "done")
            if st == "running":
                st = "failed"
            if not am:
                # 自愈（2026-11-27）：人设名按声明推断 + 最小 _agent_meta 回写存档（下次重启/其它读者都对）
                am = self._heal_agent_meta(ad, aid, self._infer_persona_name(aid), st) or {}
            to_reg.append((am.get("agent_id", aid), am.get("name", aid),
                           am.get("model", "?"), am.get("task", "(历史任务)"), st,
                           am.get("caller_id", ""), am.get("recap", "")))
        # ② 后清除（豁免 _main_ 与运行中复活实例），再补注——此刻不可能再抛（register 内部容错）
        with self.registry._lock:
            keep_running = set()
            for k, e in list(self.registry._agents.items()):
                _ag = getattr(e, "agent", None)
                if _ag is not None and getattr(_ag, "_react_running", False):
                    keep_running.add(k)
            old_ids = [k for k in self.registry._agents
                       if k != self.agent_id and k not in keep_running
                       and k not in {_r[0] for _r in to_reg}]
            for k in old_ids:
                del self.registry._agents[k]
        count = 0
        for _aid, _name, _model, _task, _st, _caller, _recap in to_reg:
            self.registry.register(
                _aid, _name, "subagent", _model, agent=None,
                task=_task, status=_st, caller_id=_caller, recap=_recap,
            )
            count += 1
        if count:
            _LOG.info("_restore_subagents: 从 %s 恢复了 %d 个子 Agent（豁免 %d 个运行中条目）",
                      agents_dir, count, len(keep_running))

    def scenario_client(self, name: str, *, enable_thinking: bool = False):
        """场景 client 工厂（p_ea32ad4f：所有 LLM 调用点「选场景」的统一入口）。
        场景链有效（config.resolve_scenario 过滤无效卡片后非空）且链首≠主模型 → 独立实例：
        链首=初始模型、场景链=实例回退链（owned，多卡轮流兜底）、enable_thinking=False（短调用类）、
        挂 llm_calls 流水；链空 或 链首=主模型 → 主 llm（跟随主模型，与 utility_model 时代行为一致）。
        per-scenario 缓存（self._scenario_llms）；/config scenarios|utility_model 变更时
        commands._invalidate_scenario_caches 清缓存，下次调用按新链惰性重建。"""
        import config as _cfg
        key = (name or "").strip() or "default"
        if getattr(self, "_scenario_llms", None) is None:
            self._scenario_llms = {}
        cached = self._scenario_llms.get(key)
        if cached is not None:
            return cached
        chain = _cfg.resolve_scenario(key)
        if not chain or chain[0] == self.llm.model_name:
            return self.llm   # 空链/链首即主模型：跟随主模型（不缓存——主模型切换后自动跟随新值）
        try:
            cli = LLMClient(model_name=chain[0], fallback_chain=list(chain),
                            enable_thinking=enable_thinking, max_retries=2)
            cli.call_recorder = self.session.llm_calls.record
        except Exception:
            return self.llm   # 配置无效退回主模型（与旧 utility_client 行为一致）
        self._scenario_llms[key] = cli
        return cli

    def utility_client(self):
        """统一辅助 client（兼容包装）：= scenario_client("short-req")。所有 LLM 短调用共用
        （recap / RAG 检索 / 工作流 LLM/意图节点默认）。short-req 场景出厂空链时 resolve_scenario
        内部兼容旧键 utility_model（单元素链）；全空 → 主 llm（跟随主模型）——旧配置零破坏迁移。"""
        return self.scenario_client("short-req")

    def _repair_dsml_via_short_call(self, resp, tool_schemas, turn: int = None,
                                    step: int = None) -> bool:
        """DSML 泄漏兜底：正则解析（llm_client._parse_dsml_calls）没救回来时，
        用一次【短调用】把泄漏的 reasoning+content 改写成标准 JSON tool_calls（2026-11-21 用户方案）。

        输入：泄漏原文（resp.dsml_raw 或 content）+ 相关工具 schema（从原文的 invoke name 抽候选，
        抽不到给全量、封顶 25 个防爆上下文）；
        输出契约：模型只回 {"tool_calls":[{"name":..,"arguments":{..}}]}（不要解释/围栏）；
        校验：工具名必须在可用集合内、arguments 归一成 dict（字符串则尝试 JSON 解析）；
        成功 → 回填 resp.tool_calls（这条 message 变成正常工具调用继续执行）+ 剥除 content 里的
        DSML 文本，返回 True；任何失败（请求异常/JSON 坏/校验不过/空数组）→ 返回 False，
        由调用方回退老保险丝（提示主模型改用标准 function calling 重发一次）。"""
        raw = (getattr(resp, "dsml_raw", "") or resp.content or "").strip()
        if not raw:
            return False
        avail = {}
        for s in (tool_schemas or []):
            fn = (s or {}).get("function") or {}
            _n = fn.get("name")
            if _n:
                avail[_n] = s
        if not avail:
            return False
        try:
            from llm_client import _norm_dsml
            norm = _norm_dsml(raw)
        except Exception:
            norm = raw
        # 候选工具名：单/双引号都认（泄漏形态里引号也不统一）+ Qwen 带 nonce XML 的裸工具名
        names = set(re.findall(r"invoke\s+name=[\"']([^\"']+)[\"']", norm))
        try:   # Qwen XML: <tool_calls:N><tool_call:N>工具名<arg_key:N>...
            from llm_client import _QWEN_XML_NONCE as _NONCE
            names |= set(re.findall(r"<tool_call:" + _NONCE + r">\s*([A-Za-z_][\w.]*)", norm))
        except Exception:
            pass
        cand = [avail[n] for n in names if n in avail]
        if not cand:   # 抽不到工具名（原文被截断/形态未知）→ 全量给，封顶防爆上下文
            cand = list(avail.values())[:25]
        _sys = ("你是工具调用格式转换器。上一次模型把工具调用写成了文本标记泄漏进正文"
                '（DSML 形如 <｜｜DSML｜｜invoke name="工具名">…，或 Qwen XML 形如 '
                "<tool_calls:nonce><tool_call:nonce>工具名<arg_key:nonce>参数名</arg_key:nonce>"
                "<arg_value:nonce>值</arg_value:nonce></tool_call:nonce></tool_calls:nonce>），系统无法执行。"
                "请把它改写成标准 JSON。只输出一个 JSON 对象，不要任何解释、不要代码围栏：\n"
                '{"tool_calls":[{"name":"工具名","arguments":{参数对象}}]}\n'
                "规则：① 工具名必须取自「可用工具」；② 参数按 schema 的类型给原生类型"
                "（数字/布尔不要加引号，嵌套结构用 JSON）；③ 原文里没有可提取的工具调用就输出 "
                '{"tool_calls":[]}。')
        _user = ("# 可用工具（function schema）\n" + json.dumps(cand, ensure_ascii=False)
                 + "\n\n# 上一次模型的 reasoning\n" + ((resp.reasoning or "")[:4000] or "（无）")
                 + "\n\n# 上一次模型的正文（含泄漏的 DSML 工具调用文本）\n" + raw[:12000])
        try:
            cli = self.utility_client()
            r = cli.chat([{"role": "system", "content": _sys}, {"role": "user", "content": _user}],
                         scene="dsml_repair", turn=turn, step=step)
        except Exception as e:
            _LOG.warning("DSML 短调用修正：请求失败（%s）", e)
            return False
        txt = (r.content or "").strip()
        if txt.startswith("```"):   # 模型偶尔仍加代码围栏
            txt = re.sub(r"^```[a-zA-Z]*\s*", "", txt)
            txt = re.sub(r"\s*```$", "", txt)
        try:
            lo, hi = txt.find("{"), txt.rfind("}")
            data = json.loads(txt[lo:hi + 1]) if lo >= 0 and hi > lo else {}
        except Exception:
            _LOG.warning("DSML 短调用修正：返回不是合法 JSON（%d 字）", len(txt))
            return False
        calls = []
        for tc in (data.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            _n = str(tc.get("name") or "").strip()
            _a = tc.get("arguments")
            if _n not in avail:
                continue
            if isinstance(_a, str):
                try:
                    _a = json.loads(_a)
                except Exception:
                    _a = {}
            if not isinstance(_a, dict):
                _a = {}
            calls.append({"id": f"dsmlfix_{len(calls)}", "name": _n, "arguments": _a})
        if not calls:
            _LOG.info("DSML 短调用修正：未提取到有效工具调用（模型回空/名字不在表内）")
            return False
        resp.tool_calls = calls
        try:   # 正文剥除泄漏文本（保留头之前的真实思考）
            from llm_client import _parse_dsml_calls
            _p = _parse_dsml_calls(resp.content or "")
            if _p is not None:
                resp.content = _p[0]
        except Exception:
            pass
        _LOG.info("DSML 短调用修正成功：还原 %d 个工具调用（%s）", len(calls),
                  ", ".join(c["name"] for c in calls))
        return True

    def _generate_recap(self, user_msg: str, answer: str, tool_names: list = None,
                        turn_idx: int = -1):
        """异步用 LLM 生成一句话 recap（最近在干嘛），不阻塞主循环。
        recap 不进入自己的上下文，但队友在 teammates_block 中能看到；
        turn_idx >= 0 时同时回写 Turn.recap（fc 折叠摘要行用它——语义密度高于 answer 代码摘要）。
        用统一辅助模型（utility_model 未配=主模型）。失败静默（recap 保持上一轮的值或空）。"""
        def _bg():
            try:
                prompt = (
                    f"用一句话（不超过30字）总结你刚才这轮做了什么。\n"
                    f"用户请求：{(user_msg or '')[:100]}\n"
                    f"你的回答：{(answer or '')[:200]}\n"
                    f"工具调用：{', '.join(tool_names) if tool_names else '无'}\n"
                    f"只输出这一句话，不要任何额外内容。"
                )
                resp = self.utility_client().chat([{"role": "user", "content": prompt}], scene=f"recap·{self.agent_id}")
                recap = (resp.content or "").strip().split("\n")[0].strip()[:60]
                if recap:
                    self._recap = recap
                    if self.registry:
                        self.registry.update_recap(self.agent_id, recap)
                    if turn_idx >= 0:
                        self.session.set_turn_recap(turn_idx, recap)   # Turn.recap + recaps.jsonl
            except Exception:
                pass   # 静默失败，recap 保持上一轮的值
        threading.Thread(target=_bg, daemon=True).start()

    @property
    def _hold(self) -> bool:
        """进程级挂起态（用户提案 2026-10-19：/hold 对 _main_ 与所有 sub-agent 同生效——
        同一 agt 应用实例共享一把锁；读全局 _PROC_HOLD）。旧读点（getattr(agent,'_hold')）兼容。"""
        return bool(_PROC_HOLD["on"])

    @_hold.setter
    def _hold(self, on: bool):
        # 兼容旧写点（若有直接赋值者）：路由到全局，与 set_hold 同语义
        if bool(on):
            _PROC_HOLD["on"] = True
            _PROC_HOLD["event"].clear()
        else:
            _PROC_HOLD["on"] = False
            _PROC_HOLD["event"].set()      # set() 广播唤醒所有等待中的 agent

    def set_hold(self, on: bool) -> dict:
        """设置/解除挂起（/hold on|off、/api/hold、WebUI 按钮共用）。on=True 挂起
        （所有 agent 的 react 下一步开始前暂停），False 放行（全局 event.set() 即时唤醒全部）。
        进程级：_main_ 与所有 sub-agent 共享同一状态（用户提案 2026-10-19）。返回状态。"""
        self._hold = bool(on)
        return {"hold": self._hold}

    def shutdown(self):
        """退出时清理：停所有后台服务（防孤儿进程）+ 停调度器。供 chat/web 退出时调。"""
        try:
            self.services.stop_all()
        except Exception:
            pass
        try:
            self.scheduler.stop()
        except Exception:
            pass

    def queue_user_message(self, text: str):
        """将用户消息加入队列。boundary 模式（默认）：等下一步边界注入（Claude Code 做法）；
        immediate 模式（设置页 interrupt_mode=immediate）：置位 _interrupt_event 立刻打断当前步——
        LLM 流式推理取消重推、run_python/run_shell 转后台、sleep/wait_until 立即返回。
        两种模式都在下一步边界由 _drain_pending() 统一注入，保证插话不丢、不重复。"""
        with self._interrupt_lock:
            self.pending_messages.append(text)
            _qsize = len(self.pending_messages)
            _immediate = getattr(self, "interrupt_mode", "boundary") == "immediate"
            if _immediate and getattr(self, "session", None) is not None \
                    and getattr(self.session, "_current", None) is not None:
                # 只在本轮活跃时打断；闲时入队走正常新轮（不误触一个不存在的 LLM 调用）。
                self._interrupt_event.set()
        try:   # 与 push_message 对称（2026-11-06·回执双消费修复）：append 已成后 emit 抛异常
              # 不该把"已投递"炸成"未投递"——调用方（deliver_notice 兜底等）会误判重投。
            self._emit({"type": "message_queued", "text": text, "queue_size": _qsize,
                        "mode": "immediate" if _immediate else "boundary"})
        except Exception as _e:
            _LOG.warning("queue_user_message _emit 失败（不影响入队）: %s", _e)
        return True

    def _drain_pending(self) -> str:
        """原子取出当前所有插话并清空队列（步边界/中断重推共用的唯一消费口）。
        返回拼接后的注入文本（空串=无插话）。同时清中断事件，避免下一步误判。"""
        with self._interrupt_lock:
            if not self.pending_messages:
                self._interrupt_event.clear()
                return ""
            inject = "；".join(self.pending_messages)
            self.pending_messages.clear()
            self._interrupt_event.clear()
        self._emit({"type": "message_injected", "text": inject})
        try:
            self.session._emit_event({"event": "inject", "text": inject})
        except Exception:
            pass
        return inject

    _PENDING_SRC_MERGE = "pending_user"     # /pending 默认：合并成一轮（worker 批合并）
    _PENDING_SRC_EACH = "pending_each"      # /pending -each：逐条成轮（每条独立一轮、原文、普通 user 气泡）

    def queue_pending_user_message(self, text: str, mode: str = "merge"):
        """排队一条用户消息——不打断当前轮，轮结束后才生效（用户提案 2026-11-06；2026-11-27 加 mode
        参数——按需逐条或合并）。实现 = inbox 推送，按 mode 分两种来源：
        · "merge"（默认，source="pending_user"）：后台泵线程弹出进 work_q，worker 批合并——轮结束时
          队列里的合并型条目（连同同批的其它后台通知）拼成一条 user_message 开一轮。
        · "each"（source="pending_each"）：不走后台泵——留在 inbox，由 run 轮末逐条弹出开下一轮
          （原文、无通知壳）；agent 空闲时泵线程投 pending_each 触发项唤醒一轮。
        两种都经 inbox.jsonl 持久化，重启不丢。"""
        src = self._PENDING_SRC_EACH if mode == "each" else self._PENDING_SRC_MERGE
        self.push_message(text, source=src)
        return True

    def pending_user_queue(self) -> list:
        """/pending 队列视图（原文列表，按序；合并型与逐条型都在内）。"""
        with self._inbox_lock:
            return [m for (s, m, _) in self.inbox
                    if s in (self._PENDING_SRC_MERGE, self._PENDING_SRC_EACH)]

    def pending_user_items(self) -> list:
        """/pending 队列明细：[(mode, msg)]，mode ∈ {"merge", "each"}，按入队序。"""
        with self._inbox_lock:
            return [("each" if s == self._PENDING_SRC_EACH else "merge", m)
                    for (s, m, _) in self.inbox
                    if s in (self._PENDING_SRC_MERGE, self._PENDING_SRC_EACH)]

    def pending_user_clear(self) -> int:
        """清空 /pending 队列（inbox 里合并型 + 逐条型条目全部移除），返回清除条数。"""
        with self._inbox_lock:
            before = list(self.inbox)
            kept = [it for it in before
                    if it[0] not in (self._PENDING_SRC_MERGE, self._PENDING_SRC_EACH)]
            self.inbox.clear()
            self.inbox.extend(kept)
        self._inbox_persist_rewrite()
        return len(before) - len(kept)

    def count_pending_each(self) -> int:
        """inbox 里逐条型 pending 的条数（后台泵据此在 agent 空闲时投触发项）。"""
        with self._inbox_lock:
            return sum(1 for it in self.inbox if it[0] == self._PENDING_SRC_EACH)

    def pop_pending_each(self):
        """取第一条逐条型 pending 条目 (source, msg, seed)，没有返回 None。"""
        return self.pop_inbox(only=(self._PENDING_SRC_EACH,))

    # ========== 工作流生命周期钩子 ==========
    def _hook_tasks(self, hook: str, _apply_switch: bool = True) -> list[dict]:
        """解析本 agent 某 hook 位置的任务清单：yml hook_specs 优先（v2），
        未声明时回退旧 workflow meta.hook 扫描（兼容期）。返回 [{kind, name, canvas?, async, recap, meta}]。
        kind: workflow / cmd / emit。workflow 项经 _wf_canvas_index（每轮 run 开始时刷新）取画布。
        _apply_switch=False → 返回全量不过滤（设置面板 API 拿「清单+开关状态」用，2026-10-04）。"""
        from real_tools import WORKSPACE as _ws
        from workflow import get_hook_workflows
        specs = getattr(self.session, "hook_specs", None)
        if specs is None:
            hws = get_hook_workflows(_ws, hook)
            tasks = [{"kind": "workflow", "name": hw["name"], "canvas": hw["canvas"],
                      "async": bool((hw.get("meta") or {}).get("async")),
                      "recap": bool((hw.get("meta") or {}).get("recap")),
                      "meta": hw.get("meta") or {}} for hw in hws]
            return self._filter_hook_tasks(tasks, hook) if _apply_switch else tasks
        tasks = []
        for item in specs.get(hook, []):
            kind = item.get("kind")
            name = item.get("value") or ""
            if not name:
                continue
            entry = {"kind": kind, "name": name, "value": name, "async": bool(item.get("async")),
                     "recap": bool(item.get("recap")), "meta": {}}
            if kind == "workflow":
                if item.get("dir"):
                    # 技能包 workflows/（extra_assemblies hook: 挂载，plan p_76f6623b）：装备时冻结的
                    # 目录路径，直接扫该目录取画布（不进 workspace 级索引——技能包不污染全局命名空间）
                    from pathlib import Path as _P
                    try:
                        from workflow import _scan_wf_dir
                        _cands = [it for it in _scan_wf_dir(_P(item["dir"]), "skill")
                                  if it.get("name") == name and it.get("canvas") is not None and not it.get("error")]
                        entry["canvas"] = _cands[0]["canvas"] if _cands else None
                    except Exception as e:
                        _LOG.warning("钩子工作流 '%s'（技能目录 %s）扫描失败: %s", name, item["dir"], e)
                        entry["canvas"] = None
                else:
                    entry["canvas"] = (self._wf_canvas_index() or {}).get(name)
                if entry["canvas"] is None:
                    _LOG.warning("hooks 声明的工作流 '%s' 未找到（%s），跳过",
                                 name, item.get("dir") or ".agent/workflows/")
                    continue
            tasks.append(entry)
        return self._filter_hook_tasks(tasks, hook) if _apply_switch else tasks

    def _filter_hook_tasks(self, tasks: list, hook: str) -> list:
        """运行时钩子开关（/hook 命令，2026-09-01 用户提案）：_hook_disabled 存「位置::名」或
        「位置::*」。'*' 整位禁用；否则按名过滤。默认空 = 全开。
        持久化（2026-10-04 用户提案）：开关状态存 repo 级 .agent/hooks_state.json，重启保留——
        此处惰性加载（首用时读盘），/hook 命令与设置面板共用同一状态源。"""
        d = getattr(self, "_hook_disabled", None)
        if d is None:
            from json import loads as _loads
            try:
                from real_tools import WORKSPACE as _ws
                from pathlib import Path as _P
                raw = (_P(_ws) / ".agent" / "hooks_state.json").read_text(encoding="utf-8")
                d = set(_loads(raw).get("disabled") or [])
            except Exception:
                d = set()
            self._hook_disabled = d
        if not d or not tasks:
            return tasks
        if f"{hook}::*" in d:
            return []
        return [t for t in tasks if f"{hook}::{t.get('name')}" not in d]

    def _save_hooks_state(self):
        """钩子开关状态落盘 .agent/hooks_state.json（repo 级持久化，2026-10-04 用户提案）"""
        from json import dumps as _dumps
        try:
            from real_tools import WORKSPACE as _ws
            from pathlib import Path as _P
            p = _P(_ws) / ".agent" / "hooks_state.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(_dumps({"disabled": sorted(getattr(self, "_hook_disabled", None) or [])},
                                ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            _LOG.warning("hooks_state 落盘失败：%s", e)

    def _set_hook_switch(self, hook: str, name: str, on: bool):
        """钩子开关唯一写口（/hook 命令 + 设置面板共用）：on=移除禁用项，off=加入。
        name='*' 表示整位开关（on 时连带清掉该位所有单项禁用）。每次变更即落盘（repo 级持久化）。"""
        d = getattr(self, "_hook_disabled", None)
        if d is None:
            self._hook_disabled = d = set()
        key = f"{hook}::{name}"
        if on:
            if name == "*":
                for k in [k for k in d if k.startswith(f"{hook}::")]:
                    d.discard(k)
            else:
                d.discard(key)
        else:
            d.add(key)
        self._save_hooks_state()   # repo 级持久化（2026-10-04）

    def _wf_canvas_index(self) -> dict:
        """工作流名 → canvas 索引（钩子声明解析用）。带 mtime 缓存：目录没变不重扫。"""
        import os
        from real_tools import WORKSPACE as _ws
        d = _ws / ".agent" / "workflows"
        try:
            stamp = max((p.stat().st_mtime_ns for p in d.iterdir()
                         if not p.name.endswith(".meta")), default=0)
        except OSError:
            stamp = 0
        # 全局层 mtime 纳入 stamp（用户提案 2026-09-30：~/.agt/workflows/ 双层目录——任一层变化都重扫）
        try:
            from pathlib import Path
            from paths import AGT_DIR as _AD
            gd = Path(_AD) / "workflows"
            if gd.resolve() != d.resolve():
                g2 = max((p.stat().st_mtime_ns for p in gd.iterdir()
                          if not p.name.endswith(".meta")), default=0)
                stamp = max(stamp, g2)
        except OSError:
            pass
        cache = getattr(self, "_wf_idx_cache", None)
        if cache is not None and cache[0] == stamp:
            return cache[1]
        from workflow import scan_workflows
        idx = {}
        for it in scan_workflows(_ws):
            if it.get("canvas") is not None and not it.get("error"):
                idx[it["name"]] = it["canvas"]
        self._wf_idx_cache = (stamp, idx)
        return idx

    def _before_turn_ctx(self, msg: str) -> dict:
        """before_turn 钩子上下文（run 主循环与 /debug hook 同源构造）：
        user_message/session_id + 工作流 meta.auto_param 桥接（auto_param 声明的入参名也喂 msg）。"""
        bt_ctx = {
            "user_message": msg,
            "session_id": self.session.name or (self.session.session_dir.name if self.session.session_dir else ""),
        }
        try:
            from real_tools import WORKSPACE as _ws2
            from workflow import get_hook_workflows
            for aw in get_hook_workflows(_ws2, "before_turn"):
                if aw.get("auto_param"):
                    bt_ctx[aw["auto_param"]] = msg
        except Exception:
            pass
        return bt_ctx

    @staticmethod
    def render_before_turn_hint(notes: list[dict]) -> str:
        """钩子旁注 → 注入上下文的 <system-reminder> 文本（run 主循环与 /debug hook 同源渲染）。
        带_run 属性（溯源闭环 2026-08-31·补遗）：before_turn 有专用渲染路径（不经 _chat_msgs
        的 notes 排空）——首轮注入无 run 即此路径漏改；观测页 /wf/monitor?run=<rid> 回溯现场。"""
        parts = [f'<hook name="{n["name"]}" run="{n.get("rid", "")}">\n{n["result"]}\n</hook>' for n in notes]
        return '<system-reminder pos="before_turn">\n' + "\n".join(parts) + '\n</system-reminder>'

    def _run_hooks(self, hook: str, context: dict) -> list[dict]:
        """运行所有声明在 hook 位置触发的任务，返回需注入的旁注列表（start + collect 组合）。
        before_answer / turn_end / before_tool / after_tool 等照旧同步；
        before_turn 用 _start_hooks（不等）+ _collect_hooks（投影后收割）两段并行（用户提案 2026-10-09）。"""
        return self._collect_hooks(self._start_hooks(hook, context), 0)

    def _start_hooks(self, hook: str, context: dict) -> dict:
        """启动钩子批次：立即提交全部工作流到线程池，返回句柄（【不等待收割】）。
        before_turn 专用路径——与投影装配并行：投影期间钩子已在后台跑，注入点
        （渲染 hint 时）才 _collect_hooks，90s deadline 从投影完成后起算。
        handle: {hook, hws, futs, ex, results, notes, context}。"""
        if not getattr(self.session, "assembly", {}).get("hooks",
                                                          getattr(self.session, "hooks_default_on", True)):
            return {"hook": hook, "hws": [], "futs": {}, "ex": None, "results": {}, "notes": []}
        from real_tools import WORKSPACE as _ws
        from workflow import run_hook
        # 钩子上下文袋（用户提案）：start 声明 hook_ctx(object) 输入时整袋可取——
        # 含 turn_idx 等引擎元信息，工作流组装 payload 后调 hook_write 工具决定回写
        context = dict(context)
        if "turn_idx" not in context:
            context["turn_idx"] = len(self.session.turns) if hook == "turn_end" else -1
        # 当前档起始轮（1-based，用户提案 2026-09-20）：before_turn 检索钩子的命中条若落在当前档
        # （tier_start 起的轮完整投影在上下文里），再注入即重复——工作流据此过滤（ref hook_ctx.tier_start）。
        if hook == "before_turn" and "tier_start" not in context:
            try:
                _tb = getattr(self.session, "_tier_boundaries", None) or []
                context["tier_start"] = (_tb[-1] + 1) if _tb else 1   # 0-based 边界 → 1-based 轮号
            except Exception:
                context["tier_start"] = 1
        # git_commit 首行直供 recap（用户提案 2026-09-06）：本轮最后一次 git_commit 的
        # message 首行——commit 首行本来就是“一句话摘要”约定，比 LLM 再总结 / answer 首行
        # 截取都精准且零成本。经 hook_ctx 整袋下发，recap_gen 的 check_style 最优先采用。
        if hook == "turn_end" and "commit_first_line" not in context:
            try:
                first = ""
                cur_t = self.session._current
                if cur_t is not None:
                    for st in cur_t.steps:
                        for tc in st.tool_calls:
                            try:
                                _n, _a, _r = self.session.toollog.view(tc.call_id)
                            except Exception:
                                continue
                            if _n == "git_commit" and isinstance(_a, dict):
                                _msg = str(_a.get("message") or "").strip()
                                if _msg:
                                    first = _msg.split("\n")[0].strip()   # 多次提交取最后一次（最接近收尾态）
                if first:
                    context["commit_first_line"] = first[:60]
            except Exception:
                pass
        context["hook_ctx"] = dict(context)
        tasks = self._hook_tasks(hook)
        # 拆分：emit 即时执行（同步发事件）；cmd 走同步执行器；workflow 走原 sync/async 并发
        emit_tasks = [t for t in tasks if t["kind"] == "emit"]
        cmd_tasks = [t for t in tasks if t["kind"] == "cmd"]
        wf_tasks = [t for t in tasks if t["kind"] == "workflow"]
        notes = []
        # —— emit 项：同步发事件（如 confirm_tool_use，UI 消费）——
        for t in emit_tasks:
            try:
                self._emit({"type": t["name"], "hook": hook, "context": dict(context)})
            except Exception as e:
                _LOG.warning("钩子 emit %s 失败：%s", t["name"], e)
        # —— cmd 项：同步执行命令，stdout 非空注入（超时 10s，失败跳过不炸主循环）——
        for t in cmd_tasks:
            try:
                import subprocess as _sp
                r = _sp.run(t["value"], shell=True, capture_output=True, timeout=10,
                            cwd=str(self.session.workspace))
                out = (r.stdout or b"").decode("utf-8", errors="replace").strip()[:4000]
                self._emit({"type": "auto_wf", "name": f"cmd:{t['name'][:60]}", "hook": hook,
                            "run_id": "", "text": out[:300]})
                if out:
                    notes.append({"hook": hook, "name": f"cmd:{t['name']}", "result": out})
            except Exception as e:
                self._emit({"type": "auto_wf_error", "name": f"cmd:{t['name'][:60]}", "hook": hook,
                            "text": str(e)[:200]})
        try:
            # 同步/异步工作流划分
            sync_hws = [t for t in wf_tasks if not t.get("async")]
            async_hws = [t for t in wf_tasks if t.get("async")]
            # —— async 钩子：后台线程执行（wiki_auto_maintenance 等推理长但无需等）——
            for hw in async_hws:
                from workflow import new_wf_run
                _rid = new_wf_run(hw["name"], hook, canvas=hw.get("canvas"))   # 观测注册（run registry）
                self._emit({"type": "auto_wf_start", "name": hw["name"], "hook": hook,
                            "run_id": _rid, "text": str(context)[:80]})
                _agent_ref = self
                _hw = hw
                _hook = hook
                _rid_c = _rid
                _ctx = dict(context)
                # turn_end 钩子的轮号已进 hook_ctx（context 袋）——工作流 hook_write 据它回写 Turn.recap
                def _async_hook():
                    try:
                        _llm = _agent_ref.utility_client()
                        # scene 标注线程隔离（ContextVar）：并发钩子共用 utility client，
                        # 实例属性会互相覆盖 → llm_calls 张冠李戴（2026-08-31 排障教训）
                        from llm_client import _HOOK_SCENE
                        _sc_tok = _HOOK_SCENE.set(f"hook:{_hook}·{_hw['name']}·{_agent_ref.agent_id}")
                        try:
                            inject, result, message, hook_err = run_hook(_hw["canvas"], _ctx,
                                                                      tools=_agent_ref.tools, llm=_llm, workspace=_ws,
                                                                      run_id=_rid_c)
                        finally:
                            _HOOK_SCENE.reset(_sc_tok)
                        # 错误与 result 分离（2026-11-17）：error 通道走 auto_wf_error 事件 +
                        # 挂起队列（下一次投影 system-reminder 尾部），不再混进 result 注入
                        if hook_err.strip():
                            _agent_ref._emit({"type": "auto_wf_error", "name": _hw["name"], "hook": _hook,
                                        "run_id": _rid_c, "text": hook_err[:300]})
                            try:
                                _agent_ref._hook_errors_pending.append(
                                    {"hook": _hook, "name": _hw["name"], "rid": _rid_c, "error": hook_err[:1000]})
                            except Exception:
                                pass
                        _agent_ref._emit({"type": "auto_wf", "name": _hw["name"], "hook": _hook,
                                    "run_id": _rid_c, "text": result[:300] or message[:300]})
                        # 【recap 回写已移到工作流数据流】：钩子工作流经 hook_ctx 拿 turn_idx，
                        # 组装 {"action":"set_recap","value":...,"turn":N} 调 hook_write 工具回写。
                        # 三落点（multiagent.make_hook_side_effects）——多个 turn_end 钩子共存时
                        # "以谁为准"由工作流显式决定（谁调 hook_write 谁负责），引擎不再特判。
                        if message.strip():
                            _agent_ref._emit({"type": "workflow_message", "name": _hw["name"], "hook": _hook,
                                        "text": message[:2000], "auto": True})
                    except Exception as e2:
                        _agent_ref._emit({"type": "auto_wf_error", "name": _hw["name"], "hook": _hook,
                                    "run_id": _rid_c, "text": str(e2)[:200]})
                threading.Thread(target=_async_hook, daemon=True).start()
            # —— 同步钩子：并发提交（收割在 _collect_hooks）——
            if sync_hws:
                from concurrent.futures import ThreadPoolExecutor
                from workflow import new_wf_run
                def _run_one(hw):
                    rid = new_wf_run(hw["name"], hook, canvas=hw.get("canvas"))   # 观测注册
                    self._emit({"type": "auto_wf_start", "name": hw["name"], "hook": hook,
                                "run_id": rid, "text": str(context)[:80]})
                    hook_llm = self.utility_client()
                    # scene 标注线程隔离（ContextVar，同 async 分支）：钩子内 LLM 调用（含 get_llm
                    # 独立 client）统一继承「hook:<位置>·<工作流>·<agent>」，日志面板据此显示发起者
                    from llm_client import _HOOK_SCENE
                    _sc_tok = _HOOK_SCENE.set(f"hook:{hook}·{hw['name']}·{self.agent_id}")
                    try:
                        try:
                            inject, result, message, hook_err = run_hook(hw["canvas"], context,
                                                                      tools=self.tools, llm=hook_llm, workspace=_ws,
                                                                      run_id=rid)
                        finally:
                            _HOOK_SCENE.reset(_sc_tok)
                        # 错误与 result 分离（2026-11-17）：错误走 error 通道（第六元）——
                        # _collect_hooks 据此发 auto_wf_error + 进挂起队列（投影尾部附加）
                        return hw["name"], inject, result, message, rid, hook_err
                    except Exception as e2:
                        # 单个钩子失败不拖垮并行组：发错误事件 + 返回空结果（不注入）
                        _err2 = f"{type(e2).__name__}: {str(e2)[:200]}"
                        self._emit({"type": "auto_wf_error", "name": hw["name"], "hook": hook,
                                    "run_id": rid, "text": _err2})
                        try:
                            # 顶层异常同样进挂起队列（与节点错误同通道，投影尾部一次性可见）
                            self._hook_errors_pending.append(
                                {"hook": hook, "name": hw["name"], "rid": rid, "error": _err2})
                        except Exception:
                            pass
                        return hw["name"], False, "", "", rid, _err2
                ex = ThreadPoolExecutor(max_workers=max(1, len(sync_hws)))
                futs = {hw["name"]: ex.submit(_run_one, hw) for hw in sync_hws}
                return {"hook": hook, "hws": sync_hws, "futs": futs, "ex": ex,
                        "results": {}, "notes": notes, "context": dict(context)}
        except Exception as e:
            _LOG.error("钩子机制异常 (%s): %s", hook, e)
        return {"hook": hook, "hws": [], "futs": {}, "ex": None, "results": {}, "notes": notes}

    def _collect_hooks(self, handle: dict, extra_timeout: float = 0) -> list[dict]:
        """收割钩子批次（deadline = 本调用时刻 + extra_timeout）。投影装配与钩子并行时
        （before_turn），投影耗时已消耗掉钩子的前半程，deadline 从投影完成后起算
        （用户提案 2026-10-09：90s 不再含投影时间）。合并 notes → hook_note 落盘 → 返回。
        超时钩子：发 auto_wf_error + 结果丢弃（线程不可强杀，后台自然跑完不再等它）。"""
        hook = handle.get("hook")
        hws = handle.get("hws") or []
        futs = handle.get("futs") or {}
        ex = handle.get("ex")
        results = handle.get("results") or {}
        notes = handle.get("notes") or []
        if not hws:
            for n in notes:
                try:
                    self.session._emit_event({"type": "hook_note", "hook": n.get("hook"),
                                              "name": n.get("name"), "run_id": str(n.get("rid") or ""),
                                              "result": str(n.get("result", ""))[:2000]})
                except Exception:
                    pass
            return notes
        try:
            # 钩子专用超时（settings hook_timeout_before_turn / hook_timeout；0=不限）：
            # deadline 从【本调用时刻】起算——投影已完成，额外等待不再含投影时间；
            # 投影并行路径传 extra_timeout（run 主循环已读好 config），直接采用
            if extra_timeout and extra_timeout > 0:
                _timeout_s = int(extra_timeout)
            else:
                _timeout_s = 60 if hook == "before_turn" else 300
                try:
                    import config as _cfg
                    _timeout_s = max(0, int(_cfg.load_hook_timeout_before_turn() if hook == "before_turn"
                                            else _cfg.load_hook_timeout()))
                except Exception:
                    pass
            import concurrent.futures as _cf
            _deadline = time.time() + (_timeout_s if _timeout_s else 1e18)
            try:
                for hw in hws:   # 按声明序等结果（注入顺序稳定；单 fut 按剩余 deadline 等待）
                    nm = hw["name"]
                    try:
                        _r = futs[nm].result(timeout=max(0.05, _deadline - time.time()))
                        results[nm] = (_r[1], _r[2], _r[3], _r[4], _r[5] if len(_r) > 5 else "")
                    except _cf.TimeoutError:
                        futs[nm].cancel()
                        _LOG.warning("钩子工作流 %s 超时（%ss）结果丢弃", nm, _timeout_s)
                        _terr = f"⏱ 超时（投影并行+{_timeout_s}s）结果已丢弃，主循环继续"
                        self._emit({"type": "auto_wf_error", "name": nm, "hook": hook,
                                    "run_id": "", "text": _terr})
                        try:
                            # 超时也进挂起队列（错误与 result 分离，投影尾部一次性可见）
                            self._hook_errors_pending.append(
                                {"hook": hook, "name": nm, "rid": "", "error": _terr})
                        except Exception:
                            pass
                    except Exception as e3:
                        _LOG.warning("钩子 %s 收集异常: %s", nm, e3)
            finally:
                if ex is not None:
                    ex.shutdown(wait=False, cancel_futures=True)   # 不等超时线程（结果已丢弃）
                # 按声明序合并（注入顺序稳定）
                try:
                    for hw in hws:
                        nm = hw["name"]
                        inject, result, message, rid, h_err = results.get(nm, (False, "", "", "", ""))
                        # 错误通道（2026-11-17）：节点级错误已与 result 分离——发 auto_wf_error
                        # 事件 + 进挂起队列（下一次投影 system-reminder 尾部一次性可见）
                        if h_err.strip():
                            self._emit({"type": "auto_wf_error", "name": nm, "hook": hook,
                                        "run_id": rid, "text": h_err[:300]})
                            try:
                                self._hook_errors_pending.append(
                                    {"hook": hook, "name": nm, "rid": rid, "error": h_err[:1000]})
                            except Exception:
                                pass
                        self._emit({"type": "auto_wf", "name": nm, "hook": hook,
                                "run_id": rid, "text": result[:300] or message[:300], "auto": True})
                        if message.strip():
                            self._emit({"type": "workflow_message", "name": nm, "hook": hook,
                                    "text": message[:2000], "auto": True})
                        if inject and result.strip():
                            # rid（run registry id）随结果带进 notes——注入溯源（用户提案 2026-08-31）
                            # result 巨长封顶（2026-11-18 用户报障）：正常通道由工作流编排决定大小，
                            # 但隐式结束/错误分支兜底返回（如批处理 all_outputs 全文）可达数万字——
                            # 头 4000 + 尾 1500，全文走 debug_workflow 按节点查
                            _res_n = result.strip()
                            if len(_res_n) > 6000:
                                _res_n = (_res_n[:4000]
                                          + f"\n…(钩子 result 超长，已截断 {len(_res_n) - 5500} 字，可 debug_workflow 查全文)…"
                                          + _res_n[-1500:])
                            notes.append({"hook": hook, "name": nm, "result": _res_n, "rid": rid})
                except Exception as e2:
                    self._emit({"type": "auto_wf_error", "name": (hws[0]["name"] if hws else "?"), "hook": hook,
                                "text": str(e2)[:200]})
        except Exception as e:
            _LOG.error("钩子机制异常 (%s): %s", hook, e)
        # 钩子触发落盘（2026-09-01·Step 4）：inject 结果作为 hook_note 事件写入 events.jsonl——
        # 事后审查（当轮模型看到了什么注入）与读档回放可见；不进投影历史（时效性内容不重复喂）
        for n in notes:
            try:
                self.session._emit_event({"type": "hook_note", "hook": n.get("hook"),
                                          "name": n.get("name"), "run_id": str(n.get("rid") or ""),
                                          "result": str(n.get("result", ""))[:2000]})
            except Exception:
                pass
        return notes

    def _turn_context_str(self) -> str:
        """本轮（进行中）的工具调用摘要，供 before_answer 钩子（如 wiki 自动维护）判断
        '本轮做了什么值得记录'。格式：每步每调用一行 `name(args)→result[:150]`。"""
        cur = self.session._current
        if not cur or not cur.steps:
            return ""
        lines = []
        for step in cur.steps:
            for tc in step.tool_calls:
                name, args, result = self.session.toollog.view(tc.call_id)
                args_s = json.dumps(args, ensure_ascii=False)
                if len(args_s) > 120:
                    args_s = args_s[:117] + "..."
                res = result or ""
                if len(res) > 150:
                    res = res[:147] + "..."
                lines.append(f"- {name}({args_s}) → {res}")
        return "\n".join(lines)

    @staticmethod
    def _render_hook_error_block(pend: list) -> str:
        """钩子错误挂起队列 → 投影尾部 system-reminder 段（2026-11-18 收紧）：
        单条 1000 字、最多展开 6 条、余条只留计数——错误通道不再被多条/巨长节点错误
        撑爆上下文（workflow.execute 源头每条已 _clip_err≈660 字，此处是 agent 侧第二道防线）。"""
        parts = []
        for i, p in enumerate(pend):
            if i >= 6:
                parts.append(f'…(另有 {len(pend) - 6} 个钩子错误未展开)')
                break
            parts.append(f'<hook-error name="{p.get("name")}" hook="{p.get("hook")}" run="{p.get("rid", "")}">\n'
                         f'{str(p.get("error", ""))[:1000]}\n</hook-error>')
        return ('<system-reminder pos="hook_errors">\n'
                '⚠️ 钩子工作流在上一轮执行中出现错误（已与正常 result 分离，此处一次性通知）：\n'
                + "\n".join(parts) + '\n</system-reminder>')

    def _chat_msgs(self) -> list:
        """构造喂给 LLM 的消息：session 上下文 + 排空 hook 旁注 + before_answer 重做草稿（临时 assistant 续接）。
        排空（清空 _hook_notes）保证一次注入只喂一次，重试 chat 二次调用时已空，天然不重复注入。"""
        # ★ reset 切回前移到投影装配之前（2026-11-29 20048 basalt 实锤）：回退策略 reset 的
        # 切回链首此前发生在 llm.chat() 内部——那时投影已按上一个 provider 的窗口装配完成，
        # 链首窗口更小时（basalt 200k vs proxy 400k）原样发出去就是超窗 400/502；切回钩子
        # 触发的重定型只对下一步生效，而下一步开始前又会回退、窗口被切回大的——链首永远
        # 收不到按自己窗口压缩的投影，每 15 分钟冷却一到期就白撞一次。先在这里切回（钩子
        # 同步窗口 + adopt/recalc），messages_for_llm 再按新窗口装配（内部等待重定型完成）。
        try:
            _rst = getattr(self.llm, "maybe_reset_to_head", None)
            if _rst:
                _rst()
        except Exception as _e:
            _LOG.warning("投影装配前 reset 切回失败（忽略，按原模型装配）：%s", _e)
        msgs = list(self.session.messages_for_llm())
        notes = self._hook_notes
        self._hook_notes = []
        if self._answer_redo_draft is not None:
            # before_answer 重跑：让模型看到它上一版草稿，再据旁注修正
            msgs.append({"role": "assistant", "content": self._answer_redo_draft})
            self._answer_redo_draft = None
        # 钩子旁注【按位置分组】：同一位置（before_tool/after_tool/before_answer）多个触发合并成
        # 一组 <system-reminder pos="...">，用 <hook> 子标签区分各工作流；不同位置各自独立一条，
        # 保持各钩子结果在消息队列里的位置归属（而非混并成一坨）。
        # role=user（非 system）：DeepSeek v4 端点对 messages 里的 system 消息做规范化（重排/合并
        # 进缓存键），动态插入的 system 每步变会把整个序列的缓存从头部断掉（探针 R12b 2026-08-29）；
        # Claude Code 线上协议的动态注入同样是 user role + <system-reminder> 标签。
        if notes:
            from collections import OrderedDict
            groups = OrderedDict()
            for n in notes:
                groups.setdefault(n["hook"], []).append(n)
            # 钩子注入 merge 化（2026-09-01·三区重构）：不再独立成条——按位置分组渲染后
            # merge 到 msgs[-1]（触发位置的上一条：最后的 tool result / user）content 末尾。
            # 多个位置组顺序追加到同一条末尾（位置语义由 pos 属性保留）；msgs 空或末条是
            # assistant（重做草稿场景，不污染草稿语义）→ 回退独立 user 消息（兜底）。
            for hook_pos, items in groups.items():
                parts = [f'<hook name="{n["name"]}" run="{n.get("rid", "")}">\n{n["result"]}\n</hook>' for n in items]
                inner = "\n".join(parts)
                _blk = f'<system-reminder pos="{hook_pos}">\n{inner}\n</system-reminder>'
                if msgs and msgs[-1].get("role") != "assistant":
                    _last = msgs[-1]
                    _c = _last.get("content")
                    _m2 = {**_last}   # 浅拷贝——末条可能是 session 数据的共享引用，绝不就地改
                    if isinstance(_c, str):
                        _m2["content"] = _c + "\n" + _blk
                    elif isinstance(_c, list):
                        _m2["content"] = list(_c) + [{"type": "text", "text": "\n" + _blk}]
                    else:
                        _m2["content"] = _blk
                    msgs[-1] = _m2
                else:
                    msgs.append({"role": "user", "content": _blk})
        # 钩子错误挂起队列（2026-11-17 用户裁定）：错误与 result 分离后，节点级/顶层/超时
        # 错误在此一次性注入（system-reminder 尾部一段，merge 进末条），投影后清空——
        # agent 下一轮知道钩子挂了，但错误不再混进 result 打扰当轮。
        _pend = getattr(self, "_hook_errors_pending", None)
        if _pend:
            self._hook_errors_pending = []   # 先清空（一次性语义；渲染异常也不重复注入）
            _eblock = Agent._render_hook_error_block(_pend)
            if msgs and msgs[-1].get("role") != "assistant":
                _last = msgs[-1]
                _c = _last.get("content")
                _m3 = {**_last}   # 浅拷贝（同 notes merge），不就地改 session 数据
                if isinstance(_c, str):
                    _m3["content"] = _c + "\n" + _eblock
                elif isinstance(_c, list):
                    _m3["content"] = list(_c) + [{"type": "text", "text": "\n" + _eblock}]
                else:
                    _m3["content"] = _eblock
                msgs[-1] = _m3
            else:
                msgs.append({"role": "user", "content": _eblock})
        # 投影转储（调试用）：把完整 messages 以纯文本写到 projections/ 目录
        if getattr(self, "dump_projections", False):
            self._dump_projection(msgs)
        return msgs

    def _dump_projection(self, msgs: list):
        """投影转储：负载本体（纯 messages 数组）写 .json，元信息写旁车文件 .json.meta。
        转储即一手数据：json.load 负载文件直接得数组，元信息（turn/step/model/time）独立小文件。"""
        try:
            sdir = getattr(self.session, "session_dir", None)
            if not sdir:
                return
            from pathlib import Path
            from datetime import datetime
            proj_dir = Path(sdir) / "projections"
            proj_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%H%M%S")
            turn_num = len(self.session.turns)
            step_num = len(self.session._current.steps) if self.session._current else 0
            base = f"t{turn_num}_s{step_num}_{ts}"
            (proj_dir / f"{base}.json").write_text(
                json.dumps(msgs, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8")
            (proj_dir / f"{base}.json.meta").write_text(
                json.dumps({"turn": turn_num, "step": step_num,
                            "model": self.llm.model_name, "agent_id": self.agent_id,
                            "time": datetime.now().isoformat(),
                            "messages": len(msgs)},
                           ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception as e:
            _LOG.warning("投影转储失败: %s", e)

    # ========== Recent-file 快照采集 ==========
    def _collect_file_snapshots(self, step) -> dict:
        """扫本步所有 tool_calls，收集涉及的文件路径（最多 3 个；同路径后面覆盖前面）。
        对每个文件读当前快照（>4000 行首尾截断），返回 {call_id: {path,version,text}}。
        run_python/run_script 的处理：run_python 有 file= 时捕获该路径（但 code= 内打开文件是黑盒，漏过可接受）"""
        from real_tools import (_resolve_quiet, _approved_paths, _file_version,
                                WORKSPACE, _number_lines, _md_snapshot, _note_view)
        seen = {}      # resolved_key -> call_id
        order = []     # ordered resolved_key list (most recent first)
        for tc in reversed(step.tool_calls):
            name, args, _result = self.session.toollog.view(tc.call_id)
            if name not in _FILE_SNAP_TOOLS:
                continue
            path = args.get("path") or args.get("file") or args.get("script")
            if not path:
                continue
            try:
                target = _resolve_quiet(path)   # 纯解析：簿记不弹审批卡（_resolve 会因越界阻塞问询）
            except Exception:
                continue
            # 越界文件仅审批放行过的才拍（2026-11 越界默认需审批配套）：被拒/无人可问的路径
            # 若照拍快照，等于借簿记侧信道读到了用户拒绝的内容。
            try:
                target.relative_to(WORKSPACE.resolve())
            except ValueError:
                if str(target) not in _approved_paths:
                    continue
            if not target.is_file():
                continue   # 目录 / 不存在 → 不拍
            key = str(target.resolve())
            if key not in seen:
                if len(order) >= _FILE_SNAP_MAX:
                    break    # 最多 3 个文件
                order.append(key)
                seen[key] = tc.call_id   # 逆序第一个（原序最后）锁定，忽略同文件旧者
        # 倒回成正序（先发生的 tool 在前），逐文件拍快照。
        # 单文件失败（越界/编码/被删）→ 跳过不炸轮（50052 实锤 2026-09-29：审批放行的
        # workspace 外文件在 relative_to 抛 ValueError → 异常逃出 → 整轮中断）。
        snapshots = {}
        for key in reversed(order):
            cid = seen[key]
            try:
                real = __import__("pathlib").Path(key)
                ver = _file_version(real)
                raw = real.read_text(encoding="utf-8")
                # 快照存原文（2026-09-13·修复）：rf 段渲染时自行行号化——快照层行号化会双前缀
                # （t789 投影实证 '1| 1│'），且大文件 outline 对行号化文本 ast.parse 必失败
                # （session.py 恒"(结构提取失败: IndentationError)"的根因）。md 保留 _md_snapshot
                # （摘要态，非行号化源码）。
                text = _md_snapshot(raw) if real.suffix.lower() in {".md", ".markdown"} else raw
                try:
                    rel = real.relative_to(WORKSPACE).as_posix()
                except ValueError:
                    rel = real.as_posix()   # workspace 外（审批放行）——快照记绝对路径
                snapshots[cid] = {"path": rel, "version": ver, "text": text}
                # recent_file 完整投影 = 模型带行号看过全文 → 行级视图记账（replace_lines 前置校验用）。
                # 阈值随投影形态（用户裁定 2026-09-16）：施工内嵌 ≤RF_MAX_CHARS(100K) 全文行号化
                # （append-only 定型，投出去的就是模型收到的——"有视图却被拒"的误伤消除）；非施工
                # 段式 ≤RF_SEG_MAX_CHARS(15K) 全文、超限只投 outline（函数级行号不算行级视图
                # ——2026-09-15 事故：llm_client.py 47K 只见 outline，version 新鲜、行号过期）。
                # md 两形态都是 _md_snapshot 摘要态（非行号化源码），恒不算。防线不变：每轮清零、
                # 写后版本变即作废（后续写同文件 → 新快照新版本重记，旧视图自然失配）。
                try:
                    from session import RF_MAX_CHARS, RF_SEG_MAX_CHARS
                    _rf_cap = (RF_MAX_CHARS if self.session._construction_mode()
                               else RF_SEG_MAX_CHARS)
                    if real.suffix.lower() not in {".md", ".markdown"} and len(raw) <= _rf_cap:
                        _note_view(real, 1, len(raw.splitlines()))
                except Exception:
                    pass
            except Exception:
                continue   # 单文件快照失败（编码/权限/被删/越界残留）不炸轮
        return snapshots

    def resume_interrupted(self) -> str:
        """恢复中断轮。两种中断形态都支持：
        ① 归档形态（用户停止）：abort_current_turn 已归档 → _current=None，turns 尾部是中断轮 → pop 回 _current；
        ② 挂起形态（异常逃出，如 LLM 502 抛穿）：run() 异常返回但 _current 未归档——worker 已空闲，
           它就是待恢复的轮（answer 空/中断标注即中断态），直接作为恢复目标（不必 pop）。
        两条路径汇合后：清中断标注、发 turn_resume 事件、_autosave。返回 "" 成功，否则错误消息。
        已归档 steps 完整保留——若上一步 tool_call 曾发起但未完成，该 step 未归档；
        恢复后投影里看到的是已完成链，模型从断点自然续跑。"""
        from session import _is_interrupt_mark
        s = self.session
        if s._current is not None:
            # ② 挂起形态：直接以挂着的 _current 续跑（此前这里无条件拒绝——异常逃出后点继续
            #    恒报"当前已有进行中的轮次"，恰是最该恢复的形态没有恢复路径）
            t = s._current
            a = (t.answer or "").strip()
            if a and not _is_interrupt_mark(a):
                return "[错误] 当前轮已有回答（非中断态），无法恢复"
            t.answer = ""
            t.answer_reasoning = ""
            s._emit_event({"event": "turn_resume"})
            s._refresh_summary_cache()
            s._autosave()
            _LOG.info("resume_interrupted: 续跑挂起轮（异常逃出形态，%d 步已保留）", len(t.steps))
            return ""
        # ① 归档形态：从 turns 尾部 pop 回 _current
        if not s.turns:
            return "[错误] 没有可恢复的轮次"
        t = s.turns[-1]
        a = (t.answer or "").strip()
        if a and not _is_interrupt_mark(a):
            # 降级（用户实锤 2026-09-19）：中断轮被后台轮（service_exit/schedule/bg_task/子 Agent
            # 唤醒的新轮）顶下去——旧"继续"按钮一点就"最后一轮已正常完成"拒绝且按钮消失。
            # 从尾往回找最后一个中断轮：入队续跑指令走新轮（中断轮的完整 steps 在历史投影里，
            # 模型自然接续；不 pop——后续轮的 answer 保留）。
            # 【近窗限制】（2026-10-16·两次实锤 1161/1165 + 今日）：只回看最近 3 轮——
            # 第 954 轮那种陈年中断标注（已被 288+ 轮顶替）永远没有续跑价值（上下文早稀释），
            # 却让每次 worker 中断+continue 的连带触发都误命中，向 inbox 灌无效续跑指令。
            for i in range(len(s.turns) - 1, max(-1, len(s.turns) - 4), -1):
                ai = (s.turns[i].answer or "").strip()
                if ai and _is_interrupt_mark(ai):
                    self.push_message(
                        f"[继续中断工作·系统] 第 {i + 1} 轮的任务被中断后又有新轮发生，现在继续它。"
                        f"请从中断处接着完成原任务（该轮的完整过程已在上文，不要重做已完成的步骤）。",
                        source="resume:fallback")
                    _LOG.info("resume_interrupted: 中断轮(%d)被顶替——降级为续跑指令入队", i + 1)
                    return "__queued__"
            return "[错误] 最后一轮已正常完成，近 3 轮内也没有可继续的中断轮（更早的中断已过期，不再触发续跑）"
        s.turns.pop()
        t.answer = ""
        t.answer_reasoning = ""
        s._current = t
        # 分档缓存一致性：pop 掉末轮 → 清越界边界与冻结渲染（索引 >= 新长度的丢弃）
        if s._tier_boundaries and s._tier_boundaries[-1] >= len(s.turns):
            s._tier_boundaries = [b for b in s._tier_boundaries if b < len(s.turns)]
        if s._frozen_renders:
            s._frozen_renders = {k: v for k, v in s._frozen_renders.items() if k < len(s.turns)}
        s._emit_event({"event": "turn_resume"})
        s._refresh_summary_cache()
        s._autosave()
        _LOG.info("resume_interrupted: 恢复第 %d 轮（%d 步已保留，投影续接）",
                  len(s.turns) + 1, len(t.steps))
        return ""

    # ========== ReAct 主循环 ==========
    def run(self, user_message: str, images: Optional[list] = None,
            _autonomous_continue: bool = False, _seeds: Optional[list] = None,
            _resume_current: bool = False, _msg_source: str = "",
            _blocks: Optional[list] = None) -> str:
        """
        :param user_message: 用户消息（自主继续时为自动生成的提示）
        :param images: 图片列表
        :param _autonomous_continue: 内部标记，表示这是自主继续的一轮（用于事件区分）
        :param _seeds: 内部用——预置的合成工具记录列表（后台服务退出等异步事件）；开轮后各自落成
                        一个 Step（assistant(tool_use)→tool(结果)），让首轮上下文就带上这些事件。
        :param _resume_current: 中断轮续跑——不 start_turn 新 user_message，直接以已恢复的
                        session._current（resume_interrupted 弹回的轮）续 ReAct 循环：
                        user/steps 原样在投影里，跳过 before_turn 钩子与 user 事件（首轮已发过），
                        注入 resume 旁注引导模型从断点续做、不重复已完成步骤。
        :param _blocks: 内部用——本轮 user 消息的分块（2026-12-13 用户提案：后台送达的消息在轮
                        边界一次性消费，content 数组每条一个 <system-reminder pos="inbox"> 块）。
                        非空且 >1 块时投影走分块形态；user_message 恒为拼接全文（钩子/归档用）。

        运行态标志（2026-10-29 worker-p_b9cc8f72 双循环并发实锤修复）：run 进入即置
        _react_running=True、finally 复位——multiagent.deliver_notice 的忙判定读它
        （bg 回执 owner 路由等异步唤醒据此排队而不是起裸线程并发起第二条 react 循环：
        曾致同一 session 被两条循环交替写 steps——llm_calls 步号乱序/msgs 交叉共涨/
        顶窗双倍速提前触发折叠投影骤降/连环「中断，本轮未完成」归档）。
        """
        # 用循环替代递归：自主继续时走下一轮迭代而不是 self.run() 递归
        # 没收静默门（p_c0eebb19 步 5，2026-11-27）：被没收的实例被 inbox/notify 唤醒时不跑轮
        # ——显式重新派活走 agent_prompt（复用路径先清旗标），能带旗标进到这里的唤醒一律静默
        # 跳过并留日志（没收后不再自行消费任何消息）。
        if getattr(self, "_revoked", False) and not _resume_current:
            _LOG.info("Agent %s 已被没收工具，本次唤醒静默跳过（消息头 80 字）：%s",
                      self.agent_id, " ".join(str(user_message).split())[:80])
            return ("[工具已被没收] 主 Agent 已中止本任务，本次唤醒消息不执行——"
                    "主 Agent 重新派活会自动恢复你的工具。")
        # 本线程归属（p_c0eebb19 步 3 复核补强）：子 Agent 的 run 线程（_bg 派发、inbox/notify
        # 空闲唤醒都走这里）起点把装配读数对象设为自己并登记会话 owner——plan_steps()/
        # plan_content() 等不再恒读 main。主 Agent 不设（contextvar 留空 → 落回 _RUNTIME_AGENT）。
        if getattr(self, "agent_id", "") != "_main_":
            try:
                from agent_config import set_current_agent, bind_session_owner
                set_current_agent(self)
                if getattr(self, "session", None) is not None:
                    bind_session_owner(self.session, self)
            except Exception:
                pass
        msg, auto_flag, imgs = user_message, _autonomous_continue, images
        blocks = list(_blocks or [])   # 本轮 user 分块（后台批量消费形态）；用完即清
        seeds = _seeds or []   # 本轮迭代要预置的合成 Step（后台事件）；用完即清空
        self._react_running = True
        try:
            return self._run_loop(msg, auto_flag, imgs, seeds, _resume_current, _msg_source, blocks)
        finally:
            self._react_running = False

    def _run_loop(self, msg, auto_flag, imgs, seeds, _resume_current: bool, _msg_source: str,
                  blocks=None) -> str:
        while True:
            # expect_reply 协议（2026-09-17·用户提案）：消息头 ⟨expect_reply:url⟩=发起方
            # remote_message(expect_reply=True) 派活后期望回执——剥头挂轮元数据（模型看不到
            # 协议行），本轮 answer 生成后临时 connect 回发；每迭代重置（只对首条消息生效）。
            _reply_to = ""
            _m_er = re.match(r"^⟨expect_reply:(https?://[^\s⟩]+)⟩\s*\n", str(msg))
            if _m_er:
                _reply_to = _m_er.group(1)
                msg = str(msg)[_m_er.end():]
            self._stop_flag = False
            resumed = bool(_resume_current and self.session._current is not None)
            if resumed:
                # 中断轮续跑：_current 已由 resume_interrupted() 恢复就位，不新开 turn
                msg = self.session._current.user_message
                _resume_current = False
            else:
                self.session.start_turn(msg, imgs, blocks=blocks or None)
                blocks = None   # 分块只对本次开轮生效（自主继续/轮末接力重新取）
                # 主 Agent 轮次推进 → registry（团队投影"近 30 轮活跃窗口"的基准，用户提案 2026-09-20）
                if self.agent_id == "_main_" and getattr(self, "registry", None):
                    self.registry.set_turn(len(self.session.turns) + 1)
                # 行级视图白名单清零（用户裁定 2026-09-16）：replace_lines/insert/delete/move 的前置
                # 校验只认【本轮】内带行号看过的区间；跨轮残留会让上轮的读绿本轮的写。
                from real_tools import reset_line_views
                reset_line_views()
            # 吸收积压的非唤醒通知（wake=False 登记，如 service_exit）：以合成 Step 并入【本轮】
            # ——通知不独立成轮（防套娃），自然轮的 user_message 语义保持纯净（before_turn 检索不跑偏）
            _nts = self._drain_notices()
            if _nts:
                seeds = (seeds or []) + _nts
            if seeds:
                self._seed_steps(seeds)   # 预置合成 Step → 首轮 _chat_msgs 即渲染 tool_use→tool
                seeds = []
            # —— 重置本轮钩子状态 ——
            self._hook_notes = []
            self._turn_changed_calls = []   # 本轮变更调用收集（before_answer 钩子消费）
            self._answer_redo_draft = None
            self._last_answer_draft = None
            self._answer_inject_count = 0
            self._turn_end_inject_count = 0
            self._active_hooks = set()
            # loop_breaker（2026-11-22 用户提案）：触发标记每轮复位（每轮最多切一次；
            # 检测窗口跨轮保留——循环行为常跨轮尾巴）；开关每轮重读 settings（loop_breaker）。
            self._loop_breaker_fired = False
            try:
                self._loop_breaker_on = str(config.load_runtime_settings().get(
                    "loop_breaker", True)).strip().lower() not in ("0", "false", "off", "no")
            except Exception:
                self._loop_breaker_on = True
            if resumed:
                # resume 提示旁注：引导模型从断点续做（投影里 user+steps 完整，模型能看到断在哪；
                # 若断前某工具调用已发起未完成，该 step 未归档——模型据上下文自然重新发起）
                self._hook_notes.append({
                    "hook": "resume", "name": "interrupted_resume",
                    "result": ("本轮此前因进程退出/异常而中断，现在已从断点恢复继续。"
                               "已完成的工具调用及其结果都完整保留在上下文中；"
                               "请从中断处继续完成原任务，不要重复已完成的步骤。")})
            # 外置探索中断恢复提示（spec s_7edebd56）：读档时 Session._scan_pending_explores 扫出的
            # 未完成旁车 run，轮首注入一次——模型可 explore_resume(run_id) 从断点续跑，也可忽略
            # （旁车不投影进上下文，无副作用）。pop 消费保证不重复注入（resumed/自然轮都提示）。
            _pex = self.session.extra_state.pop("_pending_explores", None)
            if _pex:
                try:
                    _lines = [f"- run:{it.get('run')}（已完成 {it.get('steps', 0)} 步）"
                              f" goal={str(it.get('goal', ''))[:60]}" for it in _pex]
                    self._hook_notes.append({
                        "hook": "resume", "name": "interrupted_explore",
                        "result": ("检测到上次进程退出时未完成的外置探索（旁车文件存在、无完成终行）：\n"
                                   + "\n".join(_lines)
                                   + "\n如需继续，调 explore_resume(run_id) 从断点续跑（已完成步骤自动拼回，"
                                     "不会重复）；若原目标已不再需要，忽略本提示即可。")})
                except Exception:
                    pass
            # —— before_turn 钩子（旧 auto:true ≡ before_turn）：用当前消息作输入预执行 ——
            # 注入方式：挂到 _current._before_turn_hint（session 投影时在 user 后渲染）。
            # 传 session_id 供工作流当上下文/日志标识；真正检索靠工具节点直接访问 session。
            bt_handle = None   # resume 时跳过（该轮首轮已检索过，重跑浪费）——首跑才走钩子
            if not resumed:
                if _msg_source:
                    # 后台来源（bg_task/schedule/子Agent反馈等）短路 before_turn 检索钩子
                    # （用户提案 2026-10-07：钩子只服务人类直接输入——检索"服务退出"文本纯属浪费）
                    _LOG.info("后台来源（%s）短路 before_turn 检索钩子", _msg_source)
                else:
                    # 钩子与投影并行（用户提案 2026-10-09）：_start_hooks 立即提交后台跑，
                    # hint 挂【惰性句柄】——投影渲染到注入点才收割，90s 超时从投影完成后起算
                    bt_handle = self._start_hooks("before_turn", self._before_turn_ctx(msg))
            if bt_handle is not None and not auto_flag:
                # before_turn 对 user_message 做意图识别/预检索等预处理，结果作为【user 之后的补充】注入
                # （不拼进 user 文本）：多个钩子合并成一组挂到当前 turn，session 投影时在 user 消息后渲染
                try:
                    import config as _cfg
                    _bt_tmo = max(0.0, float(_cfg.load_hook_timeout_before_turn()))
                except Exception:
                    _bt_tmo = 90.0
                self.session._current._before_turn_hint = (
                    lambda h=bt_handle, tmo=_bt_tmo:
                        self.render_before_turn_hint(self._collect_hooks(h, tmo)))
            if not resumed:   # 中断轮续跑：首轮已发过 user/autonomous_continue 事件，不重发（否则前端误判为新轮）
                if not auto_flag:
                    # source 非空 = 后台通知唤醒（service_exit/bg_task/schedule/子Agent反馈）——
                    # 前端据此渲染成系统通知气泡（默认折叠）而非蓝色 user 气泡（用户提案 2026-08-30）
                    self._emit({"type": "user", "text": msg, "image_count": len(imgs or []),
                                **({"source": _msg_source} if _msg_source else {})})
                else:
                    self._emit({"type": "autonomous_continue", "text": msg})
            _LOG.info("run 开始 session=%s: %s", self.session.name or "(未命名)", (msg or "")[:60])
            self._reload_main_dsl()   # main.yml mtime 惰性热重载：改主 Agent DSL 当轮生效（子 Agent 声明本就即读即用）
            if self.snapshot_manager is not None:
                try:
                    from config import load_enable_snapshots
                    _snap_on = load_enable_snapshots()
                except Exception:
                    _snap_on = True
                if _snap_on:
                    try:
                        sha = self.snapshot_manager.snapshot()
                        # 顺带记录用户真仓库 HEAD（rewind 撞车检测：检查点后有 git 提交则回溯会被拦，
                        # 除非 --git reset 把 HEAD 一并退回——用户提案 2026-09-06）
                        _gh = ""
                        try:
                            from snapshots import user_repo_head
                            _gh = user_repo_head(self.snapshot_manager.workspace)
                        except Exception:
                            pass
                        self.session.record_snapshot(sha, git_head=_gh)   # 设 _current.snapshot_sha/git_head + 记事件
                        self._emit({"type": "checkpoint", "sha": sha})
                    except Exception as e:
                        self._emit({"type": "warn", "text": f"快照失败：{type(e).__name__}: {e}"})
            # 每轮扫描 .agent/workflows/，把工作流刷新成工具（新增/改动的工作流即时生效）
            try:
                from real_tools import WORKSPACE as _ws
                from workflow import refresh_workflow_tools
                refresh_workflow_tools(self.tools, _ws, self)
            except Exception:
                pass  # 工作流刷新绝不影响主循环
            # 缓存本轮启用的钩子位置集合（避免每步重复扫描工作流目录）。
            # yml hook_specs 声明了钩子的 agent 取其键；未声明回退扫 workflow meta.hook（兼容期）
            try:
                specs = getattr(self.session, "hook_specs", None)
                if specs is not None:
                    self._active_hooks = {h for h, lst in specs.items() if lst}
                else:
                    from real_tools import WORKSPACE as _ws
                    from workflow import get_hook_workflows
                    self._active_hooks = {hw["hook"] for hw in get_hook_workflows(_ws)}
            except Exception:
                self._active_hooks = set()
            tool_schemas = self._llm_tool_schemas()   # LLM 视图：注入 remote_instance_id 路由参数
            # tools schema 随请求计费进 prompt_tokens 但不在投影 msgs 里：每轮算一次其字符数，
            # observe_llm_usage 拿它修正 chars/token 校准分子（否则比率系统性估高 → 过早压缩）
            try:
                tool_schema_chars = len(json.dumps(tool_schemas, ensure_ascii=False))
            except Exception:
                tool_schema_chars = 0
            self.session._tools_schema_chars = tool_schema_chars   # 估算分子同源（start_turn 的 _plan_fold 用它）
            self._sync_tools_schema_hash(tool_schemas)   # schema hash 变化=请求级前缀断 → system 账本顺带归一化
            self.session._in_history_system = bool(getattr(self.llm, "in_history_system", False))  # append 能力位（切模型后下次 run 同步）
            continue_loop = False
            try:
                    for step_num in range(1, self.max_steps + 1):
                        self._hb_ts = time.time()   # 心跳：步循环顶（看门狗判卡死的步进展信号）
                        if self._stop_flag:
                            # 连带终止本 Agent 名下的 run_python/run_shell 子进程（前台 + 已转后台）。
                            # 用户停止本轮 ≠ 只停对话——进程继续在后台跑就是"停不掉"的体感来源。
                            try:
                                from real_tools import stop_agent_processes
                                _killed = stop_agent_processes(self)
                                if _killed:
                                    self._emit({"type": "system",
                                                "text": f"🛑 已连带终止 {len(_killed)} 个子进程"})
                            except Exception:
                                pass
                            self._emit({"type": "interrupted"})
                            self.session.abort_current_turn("（被用户停止）")
                            return ""
                        # ⏸ 挂起检查（用户提案 2026-09-21）：hold on → 下一步开始前暂停（0.5s 轮询，
                        #   便于 Ctrl+C 打断；off 经 /api/hold 或命令 set_event 即时放行）
                        while self._hold and not self._stop_flag:      # 进程级锁（所有 agent 同一状态）
                            _PROC_HOLD["event"].wait(0.5)
                            self._hb_ts = time.time()   # hold 期间维持心跳（用户提案 2026-11-11：
                            #   挂起是用户指令下的正常等待，非卡死——不 touch 会被看门狗误判拉 doctor。
                            #   真卡死不受影响：LLM 挂起/工具卡点发生在闸门外的步内，那里心跳不动）
                            if self._stop_flag:
                                break
                        # 中途插话注入（任何模式）：忙时排队的用户消息挂到"本步将生成"的 pending 位，
                        # 渲染为 user 消息(带标签)跟在上一组 tool 结果后；该步一生成就锚到其 preceding_hint、
                        # 后续步它滚入历史中部、不再每步尾部复读
                        if self.session._current is None:
                            # 竞态防御（coder 子 Agent 实锤 2026-10-16：'NoneType' has no
                            # '_pending_step_hint'）：轮锚在步边界丢失——session 在轮中被切换
                            # （/branch /resume /reset）或恢复的实例无未完成轮。本轮无法继续投影，
                            # 走 stop 同款收尾；用户消息不丢（已在 pending_messages/队列，新轮接管）。
                            self._emit({"type": "warn",
                                        "text": "⚠️ 会话锚点已变更（可能被切换/恢复）——本轮提前收尾"})
                            return ""
                        # 工具没收断轮（p_c0eebb19 步 5，2026-11-27）：步边界发现被没收 → 不再发
                        # LLM 请求，清空 pending 插话、以合成回答收尾本轮（照常写 turn_end/changed），
                        # registry 置 revoked。再派活由 agent_prompt 清旗标自动恢复。
                        if getattr(self, "_revoked", False):
                            _rv_reason = getattr(self, "_revoked_reason", "") or "未说明"
                            _rv_text = (f"⛔ 工具已被主 Agent 没收，任务中止（原因：{_rv_reason}）。"
                                        f"不要继续本任务；主 Agent 重新派活会自动恢复你的工具。")
                            self.pending_messages.clear()
                            if self.session._current is not None:
                                self.session.finish_turn(_rv_text)
                            _rv_chg = list(self.session.turns[-1].changed) if self.session.turns else []
                            self._emit({"type": "answer", "text": _rv_text,
                                        "tokens": self.cumulative_tokens, "changed": _rv_chg,
                                        "turn": len(self.session.turns)})
                            _rv_reg = getattr(self, "registry", None)
                            if _rv_reg:
                                try:
                                    _rv_reg.update_status(self.agent_id, "revoked")
                                except Exception:
                                    pass
                            _LOG.info("Agent %s 步边界被没收断轮（原因：%s）", self.agent_id, _rv_reason)
                            return _rv_text
                        inject = self._drain_pending()
                        self.session._current._pending_step_hint = inject or None
                        msgs = self._chat_msgs()
                        _t_num = len(self.session.turns)   # 与 _dump_projection 同源（对上 projections/t{N}_s{M} 文件名）
                        _s_num = len(self.session._current.steps) if self.session._current else 0
                        # react 主调用用 Agent 自己的回退策略（用户裁定 2026-09-15）：
                        # .yml 声明了 fallback → 用声明的链；未声明 → 空链（显式无回退，不继承全局 settings 链——
                        # 全局链只服务钩子/工作流/补全等非 react 调用）。不改实例状态，跨轮/切模型稳定。
                        _rc = self._react_chain() or []
                        # step UI 事件（恢复：74446e8 回退链重构时误删——前端 case 'step' 靠它
                        # 分步建组：_hookEpoch++（after_tool 钩子组每步新建）+ _curThinkFold=null
                        # （每步新思考组）。缺失症状（用户 2026-09-17 实测）：前两步 reasoning 不
                        # 渲染（thinking 全追加进首组）+ 2~N 步的 [工具调用后] 钩子折进第 1 步。
                        self._emit({"type": "step", "n": step_num, "tokens": self.cumulative_tokens,
                                    "model": self.llm.model_name})
                        # 立刻响应模式：传 cancel_event 让流式推理可被用户插话中途取消。
                        # boundary 模式传 None → llm.chat 走原非流式路径，行为零变化。
                        _immediate = getattr(self, "interrupt_mode", "boundary") == "immediate"
                        _cancel_ev = self._interrupt_event if _immediate else None
                        _llm_cancelled = 0
                        while True:
                            try:
                                resp = self.llm.chat(msgs, tools=tool_schemas,
                                                     scene=f"react·{self.agent_id}",
                                                     turn=_t_num, step=_s_num, _chain=_rc,
                                                     cancel_event=_cancel_ev)
                                break
                            except LLMCancelled:
                                # 用户插话打断了本步推理：把打断期间新到的插话取出来，
                                # 追加为一条 user 消息后重推本步（旧的 _pending_step_hint 已在 msgs 里）。
                                # 限次防插话风暴无限循环；不重调 _chat_msgs()——它有清 hook_notes 等副作用。
                                _llm_cancelled += 1
                                _extra = self._drain_pending()
                                if _extra:
                                    msgs = msgs + [{"role": "user",
                                                    "content": "📨〔用户中途补充，非新一轮〕\n" + _extra}]
                                if _llm_cancelled >= 5:
                                    self._emit({"type": "warn",
                                                "text": "⚠️ 连续 5 次推理被插话打断，本步强制继续处理（防死循环）"})
                                    _cancel_ev = None
                                    continue
                                continue
                        self._hb_ts = time.time()   # 心跳：LLM 调用完成（LLM 网络挂起时静默从这里起算）
                        _LOG.debug("step %d 累计token=%d model=%s", step_num, self.cumulative_tokens,
                                    self.llm.model_name)
                        # —— DSML 泄漏处理（2026-11-21 用户方案，两级半）——
                        # ① llm_client 出口已做正则兜底解析：解析成功则 tool_calls 已还原，走正常执行；
                        # ② 兜不住（结构残缺/未知变体）→ resp.dsml_raw 把原文带上来：一次【短调用】
                        #    把泄漏的 reasoning+content + 相关工具 schema 交辅助模型，要求输出标准
                        #    JSON tool_calls，校验后回填 resp——这条 message 变成正常工具调用继续执行；
                        # ③ 短调用也救不回 → 老保险丝：提示模型改用标准 function calling 重发一次
                        #    （重试结果不再二次检查，避免无限循环）。
                        _dsml_leak = bool(getattr(resp, "dsml_raw", ""))
                        if not _dsml_leak and not resp.tool_calls:
                            try:
                                from llm_client import looks_like_dsml_toolcall as _looks_dsml
                                _dsml_leak = _looks_dsml(resp.content or "")
                            except Exception:
                                _dsml_leak = False
                        if _dsml_leak and not resp.tool_calls:
                            if self._repair_dsml_via_short_call(resp, tool_schemas,
                                                                turn=_t_num, step=_s_num):
                                self._emit({"type": "warn",
                                            "text": "⚠️ 工具调用格式泄漏(DSML)，已用短调用修正为标准 tool_calls"})
                            else:
                                self._emit({"type": "warn",
                                            "text": "⚠️ 工具调用格式泄漏(DSML)，短调用未修正成功，已提示模型改用标准 function calling 重试"})
                                resp = self.llm.chat(msgs + [{
                                    "role": "system",
                                    "content": "你上一轮的工具调用以文本标记泄漏进了回复正文，系统没能解析执行。"
                                              "请重新发起这些工具调用，务必使用标准的 function calling（tool_calls 字段），"
                                              "不要在回复正文里输出任何 <｜｜DSML｜｜> 标记，"
                                              "也不要输出 <tool_calls:nonce> 这类带 nonce 的 XML 标签。"
                                }], tools=tool_schemas, scene=f"react·{self.agent_id}")
                                if not resp.tool_calls and getattr(resp, "dsml_raw", ""):
                                    try:   # 重试仍泄漏：至少别把泄漏文本当最终答案
                                        from llm_client import _parse_dsml_calls as _pdsml, _parse_qwen_xml_calls as _pxml
                                        _pp = _pdsml(resp.dsml_raw) or _pxml(resp.dsml_raw)
                                        resp.content = _pp[0] if _pp else ""
                                        resp.dsml_raw = ""
                                    except Exception:
                                        pass
                        # 空回答保险丝：无工具调用且 content 为空（ModelScope 等偶发空响应）→ 提示重试一次
                        if not resp.tool_calls and not (resp.content or "").strip():
                            self._emit({"type": "warn", "text": "⚠️ 模型返回空回答，已提示重试"})
                            try:
                                r2 = self.llm.chat(
                                    msgs + [{
                                        "role": "system",
                                        "content": "你上一轮返回了空内容。请给出明确的最终回答，或调用工具继续完成任务，不要返回空内容。"
                                    }], tools=tool_schemas, scene=f"react·{self.agent_id}", turn=_t_num, step=_s_num)
                                if r2.tool_calls or (r2.content or "").strip():
                                    resp = r2
                            except Exception:
                                pass
                        if resp.usage:
                            self.cumulative_tokens += resp.usage.get("total_tokens", 0)
                            # 实测 token 喂给 session：校准 chars/token 比率 + 超窗/panic 判阈
                            # （超 panic 立即紧急压缩；走到这里即本次调用成功——失败走 raise 不返回 resp）
                            self.session.observe_llm_usage(msgs, resp.usage,
                                                           extra_chars=tool_schema_chars)

                        if self.token_budget and self.cumulative_tokens >= self.token_budget * 0.8:
                            self._emit({"type": "warn", "text": "⚠️ 预算已用 80%+，即将触顶收尾"})

                        if resp.reasoning:
                            # 全文 emit（用户问诊 2026-10-23）：此前 [:200]+"..." 摘要——实时只有
                            # 203 字、刷新读档却是全文（events 存的是 Step.reasoning 原文），两路不一致。
                            # 前端 thinking 折叠 UI 本就默认收起、点击展开全文（t1635 裁定"打开不截断"），
                            # WS 传全文与读档渲染（session_history 同样带全文）体量一致，无新增负担。
                            self._emit({"type": "thinking", "text": resp.reasoning})

                        # 不再调用工具 → 最终答案
                        if not resp.tool_calls:
                            # —— before_answer 钩子：提交前给一次补充上下文的机会 ——
                            # 返回 inject=True 则把 result 作为 system 旁注 + 草稿续接，重跑一轮 LLM
                            # （回答可能被修正/补充）；草稿不变即收敛，另设上限 5 防死循环。
                            draft = resp.content or ""
                            cur_user_msg = self.session._current.user_message if self.session._current else ""
                            turn_context = self._turn_context_str()
                            ba_notes = self._run_hooks("before_answer",
                                                       {"user_message": cur_user_msg, "draft_answer": draft,
                                                        "turn_context": turn_context,
                                                        "changed_calls": self._turn_changed_calls,   # 变更调用原文数组（工作流 ref 原样透传）
                                                        # 分支会话标记（用户提案 2026-10-08）：wiki 维护等主线专属钩子据此短路
                                                        "is_branch": bool(getattr(self.session, "branch_meta", None))})
                            if ba_notes and draft != self._last_answer_draft \
                                    and self._answer_inject_count < 5:
                                self._last_answer_draft = draft
                                self._answer_inject_count += 1
                                self._hook_notes.extend(ba_notes)
                                self._answer_redo_draft = draft   # 下一步 _chat_msgs 带上草稿续接
                                continue   # 回 for step_num 顶部：带草稿+旁注再 chat()
                            if ba_notes and self._answer_inject_count >= 5 \
                                    and draft != self._last_answer_draft:
                                self._emit({"type": "warn",
                                            "text": "⚠️ before_answer 钩子注入达上限(5)，结束本轮"})
                            # turn_end 钩子：answer 确定后、finish 前——工作检查
                            # inject=true 则打回重做：注入检查结果让模型修正
                            te_notes = self._run_hooks("turn_end", {
                                "user_message": (self.session._current.user_message
                                                  if self.session._current else msg),
                                "draft_answer": resp.content,
                                "turn_context": self._turn_context_str(),
                                # 分支会话标记（用户提案 2026-10-08）：wiki 维护等主线专属钩子据此短路
                                "is_branch": bool(getattr(self.session, "branch_meta", None)),
                            })
                            if te_notes and self._turn_end_inject_count < 3:
                                self._turn_end_inject_count += 1
                                self._hook_notes.extend(te_notes)
                                self._emit({"type": "warn",
                                            "text": "⚠️ turn_end 钩子检查未通过，要求模型修正"})
                                continue   # 回 step 循环：模型带检查结果继续
                            if te_notes and self._turn_end_inject_count >= 3:
                                self._emit({"type": "warn",
                                            "text": "⚠️ turn_end 钩子注入达上限(3)，强制结束本轮"})
                            self.session.finish_turn(resp.content, resp.reasoning)
                            # changed：本轮快照 diff 聚合（webui answer 下补充渲染未交代文件——
                            # finish_turn 刚归档，turns[-1].changed 即本轮清单，2026-09-04 用户提案）
                            _chg = list(self.session.turns[-1].changed) if self.session.turns else []
                            # 镜像存在性检查（用户插话 2026-09-04）：快照 diff 是工具执行"当时"的
                            # 检测，后续步骤可能已把文件删了（创建/修改后又删的临时产物）——
                            # modified/new 但此刻磁盘不存在的降级 deleted，前端渲染的资产框
                            # 始终真实可点（预览不 404）。
                            try:
                                from pathlib import Path as _P
                                _ws = _P(self.workspace) if getattr(self, "workspace", None) else None
                                _fixed = []
                                for _it in _chg:
                                    _f = str(_it.get("file") or "")
                                    if _it.get("change") in ("modified", "new") and _f:
                                        _p = _P(_f)
                                        if not _p.is_absolute() and _ws is not None:
                                            _p = _ws / _f
                                        if not _p.is_file():
                                            _fixed.append({"file": _f, "change": "deleted"})
                                            continue
                                    _fixed.append(_it)
                                _chg = _fixed
                            except Exception:
                                pass
                            self._emit({"type": "answer", "text": resp.content,
                                        "tokens": self.cumulative_tokens,
                                        "changed": _chg,
                                        "turn": len(self.session.turns) + 1})   # 轮号（收藏按钮回填 data-turn 用；answer 时轮未归档，号=len+1）
                            _LOG.info("回答完成 累计token=%d %d步", self.cumulative_tokens, step_num)
                            # expect_reply 回执转发（2026-09-17·用户提案）：本轮由 remote_message
                            # (expect_reply=True) 派发（消息头协议行已剥挂 _reply_to）——answer 生成
                            # 后临时 connect 发起方（幂等）回发答案；本机收到的回执经 inbox 唤醒。
                            if _reply_to:
                                try:
                                    from remote_tools import connect as _rconn, send_message as _rsend
                                    _rr = _rconn("", _reply_to)
                                    _m_sid = re.search(r"agt-[\w-]+", _rr)
                                    if _m_sid:
                                        _rsend(_m_sid.group(0),
                                               f"[expect_reply 回执] 之前 expect_reply 派发的任务已完成。\n"
                                               f"回答（截前 3000 字）：\n{resp.content[:3000]}")
                                        _LOG.info("expect_reply 回执已发 %s", _reply_to)
                                    else:
                                        _LOG.warning("expect_reply 回发失败：connect 未取到 id（%s）", _rr[:120])
                                except Exception as e:
                                    _LOG.warning("expect_reply 回发失败: %s", e)
                            # 异步生成一句话 recap（队友可见，不进入自己上下文）：
                            # 有 recap 工作流装配在本 Agent 的 turn_end（yml hook_specs 或磁盘 meta 二者其一——
                            # 与 _hook_tasks 同源判定，此前只查磁盘 meta：yml 装配的主 Agent 判 True 却
                            # 跳过内置、而 yml 项无 recap 位又不回写，两边都不写 recap）时由钩子负责，
                            # 无则回退内置 _generate_recap（utility client）
                            _has_recap_wf = any(t.get("recap") or t.get("name") == "recap_gen"
                                                for t in self._hook_tasks("turn_end"))
                            if not _has_recap_wf:
                                self._generate_recap(
                                    (self.session._current.user_message if self.session._current else msg),
                                    resp.content,
                                    [tc["name"] for tc in resp.tool_calls] if resp.tool_calls else None,
                                    turn_idx=len(self.session.turns) - 1)   # finish 后 turns[-1]=本轮（Turn.recap 供 fc 折叠摘要）
                            # 轮结束自动卸载技能（用户裁定 2026-10-17）：技能=轮内临时能力，
                            # skill_use 自动装备兜底重装——跨轮使用场景每轮重装备（服务重启秒级）。
                            # 容错：单个卸载失败不炸轮（warning 记录），其余照卸。
                            try:
                                _eq = getattr(self.session, "_equipped_skills", None) or {}
                                if _eq:
                                    from agent_config import skill_unequip as _su
                                    _un = []
                                    for _n in list(_eq.keys()):
                                        try:
                                            _un.append(f"{_n}: {_su(_n).splitlines()[0]}")
                                        except Exception as _e1:
                                            _un.append(f"{_n}: 卸载异常 {type(_e1).__name__}")
                                    self._emit({"type": "auto_wf", "name": "skill_auto_unequip",
                                                "hook": "turn_end", "run_id": "",
                                                "text": "🧹 轮结束自动卸载技能——" + "；".join(_un)})
                            except Exception as _e:
                                _LOG.warning("轮结束自动卸载技能异常: %s", _e)
                            # 后台推送（调度器/服务）：消费 inbox 触发下一轮
                            # 消费点对账 B（2026-11 治双消费）：已由 wait_subagents 交付的
                            # sub-agent 回执副本（_inbox_thread 抢跑进 work_q 致多 agent 去重
                            # 删 inbox 扑空）在此拦截丢弃，继续取下一条未消费项。
                            def _pop_one():
                                # 取一条未消费条目；sub-agent 回执副本拦截丢弃继续取
                                while True:
                                    _it = self.pop_inbox()
                                    if _it is None:
                                        return None
                                    if self.is_consumed_subagent(_it[0]):
                                        _LOG.warning("消费点对账(run轮末)：丢弃已交付的 sub-agent 回执副本（%s），防双消费", _it[0])
                                        continue
                                    return _it
                            item = _pop_one()
                            if item:
                                src, next_msg, seed = item
                                if src == "pending_each":
                                    # /pending -each 逐条成轮（2026-11-27 用户裁定）：原文开下一轮、按普通
                                    # 用户消息渲染——不发 background_trigger，并清 _msg_source（它是 _run_loop
                                    # 的形参、下一轮迭代会沿用；上一轮若由后台通知触发，不清会把用户排队的
                                    # 需求显示成系统通知气泡）。source 清空后 before_turn 检索钩子照常跑。
                                    _msg_source = ""
                                    msg, auto_flag, imgs, continue_loop = next_msg, False, None, True
                                    seeds = [seed] if seed else []   # 下一轮迭代预置该合成 Step
                                    break
                                # 一次消费（用户提案 2026-12-13）：把 inbox 剩余的后台条目一并取出——
                                # 合成一条 user message，content 数组每条一个 <system-reminder pos="inbox"
                                # source=…> 块（此前逐条成轮：同刻积压 N 条通知 = N 轮空转；拼一条长文本
                                # 又丢分块结构）。pending_each 逐条条目放回队头不批量（逐条成轮语义不变）。
                                batch_items = [(src, next_msg, seed)]
                                while True:
                                    _it2 = _pop_one()
                                    if _it2 is None:
                                        break
                                    if _it2[0] == "pending_each":
                                        with self._inbox_lock:
                                            self.inbox.appendleft(_it2)
                                        self._inbox_persist_rewrite()
                                        break
                                    batch_items.append(_it2)
                                blocks_next = [f'<system-reminder pos="inbox" source="{s}">\n{m}\n</system-reminder>'
                                               for s, m, _sd in batch_items]
                                joined = ("\n\n" + "---\n\n").join(f"[后台通知·{s}] {m}" for s, m, _sd in batch_items) \
                                    if len(batch_items) > 1 else f"[后台通知·{src}] {next_msg}"
                                _msg_source = batch_items[0][0]   # 首条来源（user 事件 source 字段，前端通知气泡分流）
                                self._emit({"type": "background_trigger", "source": src,
                                            "text": (next_msg[:100] if len(batch_items) == 1
                                                     else f"{next_msg[:80]} 等 {len(batch_items)} 条后台消息"),
                                            "seed": bool(seed)})
                                msg, auto_flag, imgs, continue_loop = joined, False, None, True
                                seeds = [_sd for _s, _m, _sd in batch_items if _sd]   # 各条 seed 合成 Step
                                blocks = blocks_next
                                break
                            # 用户插话兜底：answer 前到达但没赶上步边界注入（如 answer_reasoning
                            # 期间插话）→ pending_messages 残留。此前无消费点：消息滞留到用户
                            # 手动发下一条消息才在新一轮第 1 步边界被注入（插话"迟到"的根因）。
                            if self.pending_messages:
                                next_msg = "\n".join(f"〔用户中途补充〕{x}" for x in self.pending_messages)
                                self.pending_messages.clear()
                                self._emit({"type": "background_trigger", "source": "user_insert",
                                            "text": next_msg[:100], "seed": False})
                                msg, auto_flag, imgs, continue_loop = next_msg, False, None, True
                                break
                            return resp.content

                        # 执行工具
                        calls = resp.tool_calls
                        # —— 重复工具调用检测（loop_breaker·2026-11-22 用户提案）——
                        # 干完活陷进 rename_session/add_memory 式无意义循环的模型（如 moss）
                        # 在此被打断：temp_ban 当前模型 + 回退链下一位接管收尾，轮结束恢复。
                        # 关闭或已触发时不记录（省每步指纹开销；触发后清窗，新模型不背旧计数）。
                        if self._loop_breaker_on and not self._loop_breaker_fired:
                            _hit = self._check_tool_loop(calls)
                            if _hit:
                                self._loop_breaker_fired = True
                                self._recent_tool_calls.clear()
                                self._fire_loop_breaker(*_hit)
                        # 首轮首次工具调用前：提前为 session 命名并异步落盘（不阻塞工具执行）
                        if not self.session.name:
                            tool_names = [tc["name"] for tc in calls]
                            self.session._ensure_name_early(
                                user_message=(self.session._current.user_message
                                             if self.session._current else msg),
                                reasoning=resp.reasoning or "",
                                tool_names=tool_names
                            )
                        step = Step(reasoning=resp.reasoning)
                        # 锚定本步 pending 的中途插话 → 渲染在 assistant 前(随本步滚入历史)；清 pending 防 wrap_up 重复
                        step.preceding_hint = getattr(self.session._current, "_pending_step_hint", "") or ""
                        if self.session._current is not None:
                            self.session._current._pending_step_hint = None
                        # 设置流式回调（run_python/run_shell 通过它推 tool_stream/tool_progress）
                        import real_tools as _rt
                        _rt._tool_emit = self.on_event if self.on_event else (self._print_only_emit if self.verbose else None)
                        # 工具审批回调（2026-09-28 用户提案）：run_python/run_shell 保持 opt-in——
                        # 子 Agent/无人值守场景每次 run_python 都问会卡死流程（50052 教训）。
                        # 设 agent._approval_enabled = True 显式开启。
                        _rt._approval_cb = (self._tool_approval if self.on_event
                                            and getattr(self, "_approval_enabled", False) else None)
                        # 越界审批回调（2026-11 用户提案「越界放行默认改需审批」）：有 UI（on_event）
                        # 即默认注入——workspace 外路径的文件操作默认弹卡，无人可问（CLI / on_event=None
                        # 的子 Agent / 工作流节点）由 real_tools 侧 fail-closed 直接拒绝。
                        _rt._outside_approval_cb = (self._tool_approval if self.on_event else None)
                        has_tool_hooks = bool(self._active_hooks & {"before_tool", "after_tool"})
                        cur_user_msg = self.session._current.user_message if self.session._current else ""
                        if has_tool_hooks:
                            # 有 before_tool/after_tool 钩子 → 逐 call 顺序执行，前后跑钩子（保证时序）
                            if len(calls) > 1:
                                self._emit({"type": "parallel", "count": len(calls)})
                            for tc in calls:
                                self._emit({"type": "tool_call", "name": tc["name"], "arguments": tc["arguments"]})
                                tc_args_json = json.dumps(tc["arguments"], ensure_ascii=False)
                                if "before_tool" in self._active_hooks:
                                    self._hook_notes += self._run_hooks("before_tool", {
                                        "user_message": cur_user_msg, "tool_name": tc["name"], "tool_args": tc_args_json})
                                # 工具执行前 workspace 快照（真实副作用检测；链式复用上次 after 快照省一半扫描）
                                # before_answer 钩子存在时也做快照（_turn_changed_calls 收集用——wiki 维护等钩子
                                # 直接消费变更调用原文，免子 Agent read_file 重读源文件）
                                _snap_before = None
                                _need_snap = True   # 恒开（2026-09-02 用户提案）：真实 diff 也驱动前端「有 diff 不可折叠」——mtime 扫描 + 链式复用，成本可接受
                                if _need_snap:
                                    _snap_before = self._fs_snap if self._fs_snap is not None else _workspace_snapshot()
                                _t0 = time.time()
                                result = self._exec_tool_guarded(tc["name"], tc["arguments"])   # 硬超时包装（p_aa314b2f）
                                _LOG.info("工具 %s 耗时%.1fs 结果%d字", tc["name"],
                                          time.time() - _t0, len(result or ""))
                                cid = self.session.toollog.next_id()
                                result = self._materialize_tool_result(result, tc["name"], tc["arguments"], cid)
                                if _need_snap:
                                    _snap_after = _workspace_snapshot()
                                    self._fs_snap = _snap_after   # 下一个 call 的 before 基准
                                    changed = _diff_snapshots(_snap_before, _snap_after)
                                    if changed:
                                        # 变更调用收集：原文（args+result 预览）随 changed_files 存内存，
                                        # before_answer 钩子（wiki 维护）直接消费——子 Agent 不必 read_file
                                        self._turn_changed_calls.append({
                                            "call_id": cid, "name": tc["name"],
                                            "arguments": tc["arguments"],
                                            "result_preview": (result or "")[:800],
                                            "changed_files": changed,
                                        })
                                        # 生成图自动可视（2026-10-07 用户提案）：本轮新增图片转
                                        # data URL 进投影瞬态队列——视觉模型下一步直接看到像素，
                                        # 省一次 read_file；瞬态不落 event.jsonl/step 存档。
                                        try:
                                            self.session.collect_generated_images(changed)
                                        except Exception:
                                            pass
                                    if "after_tool" in self._active_hooks:
                                        self._hook_notes += self._run_hooks("after_tool", {
                                            "user_message": cur_user_msg, "tool_name": tc["name"],
                                            "tool_args": tc_args_json, "tool_result": result,
                                            "changed_files": changed})   # 直接传数组（工作流 ref 原样透传，无需序列化往返）
                                self._emit({"type": "tool_result", "name": tc["name"],
                                            "result": self._truncate(result), "parallel": len(calls) > 1,
                                            "changed": changed or []})
                                self.session.toollog.record(cid, tc["name"], tc["arguments"], result)
                                step.tool_calls.append(ToolCall(call_id=cid, changed=changed or []))
                        elif len(calls) == 1:
                            tc = calls[0]
                            self._emit({"type": "tool_call", "name": tc["name"], "arguments": tc["arguments"]})
                            _snap_b1 = None
                            _need1 = True   # 恒开（同上——真实 diff 驱动前端展开）
                            if _need1:
                                _snap_b1 = self._fs_snap if self._fs_snap is not None else _workspace_snapshot()
                            _t0 = time.time()
                            result = self._exec_tool_guarded(tc["name"], tc["arguments"])   # 硬超时包装（p_aa314b2f）
                            _LOG.info("工具 %s 耗时%.1fs 结果%d字", tc["name"], time.time() - _t0, len(result or ""))
                            cid = self.session.toollog.next_id()
                            result = self._materialize_tool_result(result, tc["name"], tc["arguments"], cid)
                            if _need1:
                                _snap_a1 = _workspace_snapshot()
                                self._fs_snap = _snap_a1
                                _ch1 = _diff_snapshots(_snap_b1, _snap_a1)
                                if _ch1:
                                    self._turn_changed_calls.append({
                                        "call_id": cid, "name": tc["name"], "arguments": tc["arguments"],
                                        "result_preview": (result or "")[:800], "changed_files": _ch1})
                            self._emit({"type": "tool_result", "name": tc["name"],
                                        "result": self._truncate(result), "parallel": False,
                                        "changed": _ch1 or []})
                            self.session.toollog.record(cid, tc["name"], tc["arguments"], result)
                            step.tool_calls.append(ToolCall(call_id=cid, changed=_ch1 or []))
                        else:
                            self._emit({"type": "parallel", "count": len(calls)})
                            for tc in calls:
                                self._emit({"type": "tool_call", "name": tc["name"], "arguments": tc["arguments"]})
                            _snap_b2 = None
                            _need2 = "before_answer" in self._active_hooks
                            if _need2:
                                _snap_b2 = self._fs_snap if self._fs_snap is not None else _workspace_snapshot()
                            _t0 = time.time()
                            results = self._run_tools_parallel(calls)
                            _LOG.info("并行 %d 工具 耗时%.1fs", len(calls), time.time() - _t0)
                            _ch2 = _diff_snapshots(_snap_b2, _workspace_snapshot()) if _need2 and _snap_b2 is not None else []
                            if _need2:
                                self._fs_snap = _workspace_snapshot()
                            for tc, result in zip(calls, results):
                                _LOG.debug("  └ %s 结果%d字", tc["name"], len(result or ""))
                                cid = self.session.toollog.next_id()
                                result = self._materialize_tool_result(result, tc["name"], tc["arguments"], cid)
                                if _ch2:   # 整批 diff 归属到批内每个调用（多报不漏报，方向安全）
                                    self._turn_changed_calls.append({
                                        "call_id": cid, "name": tc["name"], "arguments": tc["arguments"],
                                        "result_preview": (result or "")[:800], "changed_files": _ch2})
                                self._emit({"type": "tool_result", "name": tc["name"],
                                            "result": self._truncate(result), "parallel": True})
                                self.session.toollog.record(cid, tc["name"], tc["arguments"], result)
                                step.tool_calls.append(ToolCall(call_id=cid))
                        _rt._tool_emit = None  # 清理
                        try:
                            step.file_snapshots = self._collect_file_snapshots(step)   # recent-file 快照
                        except Exception as e:
                            # 外层双保险（50052 实锤 2026-09-29）：内层已按文件跳过，此处兜住遍历/其它意外——
                            # recent-file 快照失败绝不炸轮
                            step.file_snapshots = {}
                            self._emit({"type": "warn", "text": f"recent-file 快照失败（已跳过）：{type(e).__name__}: {e}"})
                        self.session.add_step(step)
                        # 动态注册的工具（新写的工作流、ensure_lsp 装的 LSP 等）当轮即可见：
                        # 仍扫描新写的工作流/工具脚本（注册进 toolbox）+ 每步无条件重算 schemas
                        # （schemas 无缓存，只是 dict 遍历，成本低）
                        self._refresh_tools_if_written(step)
                        tool_schemas = self._llm_tool_schemas()   # LLM 视图：注入 remote_instance_id 路由参数
                        try:   # 工具重注册后 schema 变了：校准分子同步刷新（与轮初同式）
                            tool_schema_chars = len(json.dumps(tool_schemas, ensure_ascii=False))
                        except Exception:
                            tool_schema_chars = 0
                        self.session._tools_schema_chars = tool_schema_chars
                        self._sync_tools_schema_hash(tool_schemas)   # 同轮初：hash 变化置 system 账本 dirty

                    if continue_loop:
                        continue
                    self._emit({"type": "wrap_up"})
                    return self._wrap_up()

            except ImageUnsupportedError as e:
                # 端点拒图自愈（llm_client 已降 vision_supported）：投影重刷后按文字占位
                # 重试同模型——用户要的是该模型的文本能力，而非回退链换模型
                # （glm-5.3 端点 1210 实锤 2026-09-30）。计数上限 3 防异常循环。
                self._img_degrade_count = getattr(self, "_img_degrade_count", 0) + 1
                self.session.invalidate_projection(f"端点拒图自动降级（{self.llm.model_name}）")
                self._emit({"type": "warn",
                            "text": f"⚠️ {self.llm.model_name} 端点不支持图片输入，已降级为文字占位"
                                    f"并重试（第 {self._img_degrade_count} 次）；图片内容可委托视觉子 agent 查看"})
                if self._img_degrade_count >= 3:
                    return f"[模型 {self.llm.model_name} 端点不支持图片输入，降级重试仍未成功：{e}]"
                continue
            except KeyboardInterrupt:
                try:
                    from real_tools import stop_agent_processes
                    stop_agent_processes(self)
                except Exception:
                    pass
                self._emit({"type": "interrupted"})
                self.session.abort_current_turn("（被用户停止）")   # 与 stop_flag 路径统一文案（旧"（被用户中断）"不在 _INTERRUPT_MARKS，resume 会拒绝）
                return ""
            except Exception as e:
                # 轮异常中断（LLM 回退链耗尽/内部错误——run 主体抛出且非 KeyboardInterrupt）：
                # abort 轮（session 存档一致性——turn_start 有配对的 turn_end/abort 事件）+ 向上
                # 传播。子 Agent 场景由 _bg 的 except 捕获：通知 caller + registry 标 failed
                # （用户提案 2026-09-02——此前 LLM 回退链耗尽直接从 run() 冒出，
                #  轮悬空无 abort 事件、看板状态不停留在 running）
                # 充值入口（用户提案 2026-09-08）：链上 quota/auth 类失败带一键充值按钮——
                # 从 llm.last_failures 去重提取（错误消息内嵌链接 > preset recharge_url > register_url）
                hints = []
                try:
                    _seen = set()
                    for f in (getattr(self.llm, "last_failures", None) or []):
                        if f.get("cls") in ("quota", "auth") and f.get("url") and f["url"] not in _seen:
                            _seen.add(f["url"])
                            hints.append({"provider": f.get("provider") or f.get("model", ""),
                                          "model": f.get("model", ""), "url": f["url"],
                                          "reason": (f.get("msg") or "")[:120]})
                except Exception:
                    hints = []
                ev = {"type": "interrupted", "text": f"轮异常中断：{type(e).__name__}: {e}"}
                if hints:
                    ev["recharge"] = hints
                self._emit(ev)
                # 回退链耗尽 → 自动派 doctor（用户提案 2026-10-16·主 Agent 也触发）：
                # 子 Agent 场景由 multiagent._bg 的接线派（带 caller 上下文更全，且此处
                # 派会造成双 doctor）；这里只兜主 Agent（agent_id 空/_main_）——引擎直调
                # 工具面 agent_prompt（无 LLM 决策），doctor 失败熔断在 _bg 侧。
                if "回退链不可用" in str(e) and getattr(self, "agent_id", "_main_") in ("", "_main_"):
                    try:
                        from multiagent import dispatch_doctor, _all_channel_failures
                        # 通道类门控（2026-11-25，与 multiagent._bg 子 Agent 路径同规则）：真实失败全为
                        # 限流/网络/配额 → 无请求数据可修，不派 doctor（它也会撞同一通道再败一次）。
                        if _all_channel_failures(getattr(self.llm, "last_failures", None)):
                            _LOG.warning("回退链耗尽但真实失败全为通道类（限流/网络/配额）——非数据问题，跳过 doctor 派发")
                        else:
                            dispatch_doctor(self, f"主 Agent 回退链耗尽：{str(e)[:600]}")
                    except Exception as _de:
                        _LOG.warning("派 doctor 失败（不掩盖原异常）: %s", _de)
                try:
                    self.session.abort_current_turn(f"（异常中断：{type(e).__name__}）")
                except Exception:
                    pass   # abort 自身失败不掩盖原异常
                raise
            finally:
                # loop_breaker（2026-11-22 用户提案）：轮结束统一出口——正常 return / wrap_up
                # 收尾 / 用户中断 / 异常 re-raise / continue 开新轮全覆盖：切回被 ban 的模型
                # 并清其冷却键（恢复=选择与可用性都还原）。步循环的 try 原无 finally，
                # 逐出口插入易漏，故补在此（对 continue 离开 try 也生效）。
                self._loop_breaker_restore_model()

    def _wrap_up(self) -> str:
        """预算/步数到顶时，做一次无工具的总结性收尾。"""
        msgs = self.session.messages_for_llm() + [{
            "role": "system",
            "content": "token 预算或步数已达上限。请基于目前已有的工具结果，直接给出最终总结性回答，不要再调用工具。"
        }]
        try:
            resp = self.utility_client().chat(msgs, scene=f"wrap_up·{self.agent_id}")   # 收尾总结走辅助模型（预算耗尽时主模型可能正是问题源）
            answer = resp.content
            if resp.usage:
                self.cumulative_tokens += resp.usage.get("total_tokens", 0)
        except Exception as e:
            answer = f"（收尾调用失败：{e}）"
        self.session.finish_turn(answer)
        self._emit({"type": "wrap_answer", "text": answer})
        return answer

    def _sync_tools_schema_hash(self, tool_schemas) -> None:
        """tools schema hash 检测（2026-09-12·append-not-replace 配套）：schema 在请求级
        （provider 前缀的一部分），变化必断缓存——此时 system 账本顺带归一化（断点清账）。
        首次调用只记录基线不算断点（启动时的第一次 hash 建立无历史可断）。"""
        import hashlib as _hl
        try:
            h = _hl.md5(json.dumps(tool_schemas, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]
        except Exception:
            return
        prev = getattr(self, "_last_tools_schema_hash", "")
        if h != prev:
            if prev:   # 非首次 → 真断点
                try:
                    self.session.mark_system_dirty(f"tools schema 变化（{prev}→{h}）")
                except Exception:
                    pass
            self._last_tools_schema_hash = h

    def _refresh_tools_if_written(self, step) -> bool:
        """若本步用 write_file/edit 写了 .agent/workflows/ 下的文件（工具脚本 *.py 或工作流 *.json），
        立即重新扫描注册，让本轮后续步骤即可调用新工具/工作流——不必等到下一轮 run() 开头。
        返回是否执行了刷新（调用方据此重算 tool_schemas）。"""
        for tc in step.tool_calls:
            name, args, _r = self.session.toollog.view(tc.call_id)
            if name in ("write_file", "edit"):
                p = str(args.get("path", "")).replace("\\", "/")
                if "/workflows/" in p or "/workflows" in p:
                    try:
                        from real_tools import WORKSPACE
                        from workflow import refresh_workflow_tools
                        refresh_workflow_tools(self.tools, WORKSPACE, self)
                        return True
                    except Exception:
                        return False
        return False

    def _diag_if_cs_written(self, step):
        """[已迁移] 写 .cs 后自动诊断改由 .agent/workflows/cs_auto_diag.xml
        (after_tool 钩子工作流) 承担。空壳保留仅为兼容旧引用/子类覆写。"""
        return

