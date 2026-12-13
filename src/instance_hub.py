"""instance_hub.py —— 机器级实例 Hub（子进程无端口形态，spec s_3b733ff5 / p_a5937f79）。

用户裁定 2026-12-11·第三版：机器级单例 hub（默认 0.0.0.0:9100，唯一监听端口）以
子进程形态管理各 repo 的 agt 实例：
  - 实例不再各自绑定端口——由 hub subprocess 拉起，实例以 "hub 连接模式"（chat.py --hub）
    启动，出站 WS 连 hub 注册身份；页面↔hub 走 HTTP/WS，hub↔实例走注册 WS 双向转发。
  - 消息激活：web 向某 repo 发消息时 hub 才拉起对应实例子进程并转发消息。
  - 不自动杀：实例启停全手动（hub 管理页 / CLI），无 idle 回收。
  - 离线历史：hub 直接从 events.jsonl + render_chars.db 渲染会话历史（实例没启动也能看）。

============================ 桥协议（hub↔实例注册 WS） ============================
端点：ws://<hub>:<port>/ws/instance/<fixed-dir>    （fixed-dir = session._repo_key(workspace)，
      如 D:\\AI_Usings\\Agt → D--AI_Usings-Agt；实例出站连接并注册身份）

实例 → hub（JSON 文本帧）：
  {"type": "hello",     "repo": "<fixed-dir>", "workspace": "<abs path>",
                        "pid": int, "version": "<agt 版本>",
                        "model": "<当前模型名>", "models": [{name,desc,base_url}...],
                        "first_run": bool, "page": int}
      —— 连接后首帧（重连重发）。hub 据此把实例标 online 并唤醒等待者。
  {"type": "event",     "ev": {...}}
      —— agent 事件流（thinking/tool_call/answer/notice/approval_request/session_state/
         session_history/...），**复用 server.py 现有事件 JSON 格式**，前端渲染零改动。
         实例侧 server.set_bridge_sink 注入：_broadcast 的事件除 WS 客户端外全部经此上行。
  {"type": "rpc_resp",  "rid": "<请求 id>", "ev": {...}}
      —— 对 hub {"type":"rpc"} 的响应（_handle_user_input 经 _send 适配器产出的事件对象，
         hub 只回发给发起该 rpc 的页面客户端）。
  {"type": "ping"} / {"type": "pong"}   —— 30s 心跳（应用层，aiohttp WS 级 ping 之外的存活口径）。
  {"type": "bye"}     —— 实例优雅退出预告（hub 随即清理，不再等进程退出回调）。

hub → 实例：
  {"type": "send_message", "text": str, "images": [dataURL...], "page_id": int}
      —— 用户消息注入（hub 已确保实例 online）。实例侧转成 raw 帧走 _handle_user_input
         （与页面 WS 文本同语义：忙闲路由/斜杠命令/@派活 全复用）。
  {"type": "rpc",       "rid": str, "raw": str, "page_id": int}
      —— 页面 WS 的 JSON action 帧原样分发（raw = 页面发来的原文）；响应经 rpc_resp 回。
  {"type": "shutdown"} —— 优雅停机（实例走 work_q.put(None) + agent.shutdown 后退出）。
  {"type": "ping"}      —— hub 心跳（实例回 pong）。

页面 ↔ hub（同端口）：
  WS /ws/page/<fixed-dir>      —— 页面 WS（index.html hub 形态 / hub.html）：
      页面→hub：文本帧 = 发消息（实例离线则先激活拉起，冷启提示"正在唤醒…"）；
                JSON action 帧 = 实例在线时经桥 rpc 转发；离线时 P0 离线子集
                （list_sessions / current_history / expand_history 走离线 reader），
                其余 action 回"暂不支持（实例未启动 / hub 形态）"系统提示。
      hub→页面：实例事件原样转发（event 帧）+ hub 自有系统消息（激活/断连/离线提示）。
  GET  /                       —— hub 管理页（static/hub.html）
  GET  /<fixed-dir>/[path]     —— hub 代服务 src/static 页面（index.html 注入
                                  window.__AGT_HUB__={repo,port} 形态标记，前端据此
                                  走 hub WS + 离线历史；其余静态资源原样）
  GET  /api/instances          —— 实例列表 + 状态（online/pid/alive/内存/最近活跃）
  POST /api/instances/<id>/start|stop|message
  POST /api/instances/<id>/register  —— 手工 HTTP 模式实例登记（只登记不重复拉起）
  GET  /api/history?repo=X[&session=Y]  —— 离线历史渲染（Session.load + to_history，
                                  与活实例同一份渲染代码；小 LRU ~3 session）
  GET  /api/sessions?repo=X    —— 会话列表（离线可读）
  其它 /api/*                  —— 501 {"error": "hub 形态不支持…"}（P1 管理端点桥接）

注册表真源：扫 repos_root()（~/.agt/repos/*，目录名即 workspace 路径编码）+ _origin.txt
（编码真值）+ state.json 持久化（~/.agt/hub/state.json：repo→pid/last_active/mode，无端口池）。
并发安全：per-repo asyncio.Lock（同 repo 并发激活只拉一次）；拉起前探活（bridge online /
proc 存活 / state.json pid）防重复。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, quote

from aiohttp import web, WSMsgType

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

DEFAULT_PORT = 9100
_HIST_INITIAL = 60          # 与 server.py _HIST_INITIAL 对齐（历史初始渲染硬上限）
_HIST_LRU_MAX = 3           # 离线历史小 LRU（~3 session）
_START_TIMEOUT = 600        # 等 hello 注册总超时（用户实锤 2026-12-11：comfy 重冷装配 ~2min——
                            # 7 MCP(npx/OAuth) + 13k 步会话 + 48 子 Agent + 收藏服务拉起——旧 120s
                            # 一刀切把「装配已完成、hello 在途」的实例 terminate 了。进程活着=装配慢
                            # 不是卡死，给足 600s；进程死亡由轮询 <1s 提前检出，不会白等）
_STOP_GRACE = 3             # shutdown 后等优雅退出的秒数
_WAKE_WAIT = 150            # 显式跨实例请求触发唤醒后的等待上限（轻仓库 ~25s、重仓库可达 2-5min；
                            # 超时不打断拉起——后台继续装配，之后请求即命中在线）
_PAGE_PING_IDLE = 25        # 页签空闲超过此秒数 → hub 发应用层 ping 探活（页端回 action ping 刷活性）
_PAGE_STALE_AFTER = 90      # 超过此秒数无任何入帧 → 判僵尸页签（半开/浏览器冻结）主动 close
_PAGE_SWEEP_EVERY = 15      # 页签探活清扫周期（秒）
STATIC_DIR = _SRC_DIR / "static"

# 实例页根路径别名（/<repo>/<别名> → src/static/<页面>）——与 server.py 根路由一一对应
#（用户实锤 2026-12-11：hub 代服务形态下 dock 按钮 window.open('/settings') 404）。
# agents/<id> 单独处理（→ index.html，server.py /agents/{agent_id} 同语义）。
_PAGE_ALIASES = {
    "index": "index.html",
    "editor": "workflow_editor.html",
    "wfdebug": "workflow_debug.html",
    "wf/monitor": "wf_monitor.html",
    "settings": "settings.html",
    "rag": "settings.html",
    "memory": "memory.html",
    "stats": "stats.html",
    "market": "market.html",
    "wiki": "wiki.html",
    "agents": "agents.html",
}


# ============================== 路径解析（轻量，不依赖 session 重模块） ==============================

def agt_home() -> Path:
    """~/.agt 数据根（paths.resolve_agt_home 同款逻辑、按调用时 env 现算——测试隔离友好）。"""
    env = os.environ.get("AGT_HOME", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".agt"


def repos_root() -> Path:
    """repos 数据根（paths.repos_root 同款：settings.json repos_dir 优先，按调用时现算）。"""
    try:
        s = agt_home() / "settings.json"
        if s.exists():
            v = str((json.loads(s.read_text(encoding="utf-8")) or {}).get("repos_dir") or "").strip()
            if v:
                p = Path(v)
                if p.is_absolute():
                    p.mkdir(parents=True, exist_ok=True)
                    return p
    except Exception:
        pass
    return agt_home() / "repos"


def encode_workspace(workspace) -> str:
    """workspace 路径 → fixed-dir 目录名（与 session._repo_key 同规则）。"""
    p = str(Path(workspace).resolve())
    return p.replace("\\", "-").replace("/", "-").replace(":", "-")


def discovery_dir() -> Path:
    """独立实例发现目录（用户提案 2026-12-12：单独启动的活实例也要在 hub 卡片列表
    显示在线）：agt-web 启动后写 <repo>.json {repo,workspace,pid,port,started_at}，
    退出时删；hub scan 读它收编 manual 句柄（pid 探活兜底清残留）。"""
    return agt_home() / "hub" / "discovery"


_PROBE_TTL = 5              # manual 实例 /api/status 探活缓存秒数（页面 3s 轮询，5s 足够）
_PROBE_FRESH = 30           # 缓存超过此秒数视为过期不可用（退回 pid 探活口径）


def decode_workspace(fixed_dir: str, base: Path | None = None) -> Path | None:
    """fixed-dir 目录名 → workspace 路径。真值优先 _origin.txt；否则盘符启发式
    （`X-...` → `X:\\` + 其余 '-'→'\\'；原路径含字面 '-' 时有歧义，仅作兜底）。"""
    root = base if base is not None else repos_root()
    d = root / fixed_dir
    origin = d / "_origin.txt"
    if origin.exists():
        try:
            cwd = origin.read_text(encoding="utf-8").strip()
            if cwd and Path(cwd).exists():
                return Path(cwd)
        except Exception:
            pass
    m = re.match(r"^([A-Za-z])-(.+)$", fixed_dir)
    if m:
        try:
            cand = Path(f"{m.group(1)}:\\") / m.group(2).replace("-", "\\")
            if cand.exists():
                return cand
        except Exception:
            pass
    # POSIX 形态兜底（Linux/macOS 部署）：无盘符时按 '-'→'/' 猜不了，返回 None（只登记不拉起）
    return None


# ============================== 数据结构 ==============================

@dataclass
class RepoInfo:
    repo: str                          # fixed-dir 目录名
    dir: Path                          # repos_root/<repo>
    workspace: Path | None = None      # 解码出的 workspace（None=不可解析）
    projects: list = field(default_factory=list)   # .agent/projects.json 合并的项目组名


@dataclass
class InstanceHandle:
    repo: str
    workspace: Path | None
    mode: str = "subprocess"           # subprocess（hub 拉起）| manual（手工登记）
    proc: asyncio.subprocess.Process | None = None
    ws: "web.WebSocketResponse | None" = None
    hello: dict = None
    pid: int | None = None
    port: int | None = None            # manual 模式登记的 HTTP 端口
    started_at: float = 0.0
    last_active: float = 0.0
    turns: int = 0                     # 最近 session 完成轮数（hello 初值 + turn_end 增量；
                                       # state.json 持久化——离线也有数，前端 +N 徽标数据源）
    ready: asyncio.Event | None = None  # hello 到达置位（start 等待者用）
    log_fh = None

    @property
    def online(self) -> bool:
        return self.ws is not None


@dataclass
class PageClient:
    pid: int
    ws: "web.WebSocketResponse"
    repo: str
    remote: bool = False     # True = 远端别名连接（/<repo>/ws，跨实例 remote_message/ask）
    last_seen: float = 0.0   # 最近一次收到页端入帧的时刻（keepalive 僵尸清扫基准）


# ============================== 离线历史 reader（复用 session 渲染代码） ==============================

_HIST_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()   # (repo, sid, ev_mtime, meta_mtime) → event


def _render_history_sync(workspace: Path, repo: str, session_ref: str = "") -> dict:
    """进程内 import session 渲染会话历史——与活实例同一份代码（Session.load 惰性化链路 +
    to_history）。同步函数（重 CPU/IO），调用方经 asyncio.to_thread 跑。
    session_ref 空 = 最近活跃 session；否则为名字或时间戳目录 id。"""
    from session import Session, _resolve_session_path, _repo_sessions_dir  # 惰性 import（env 隔离）
    sdir_root = _repo_sessions_dir(workspace)
    meta_path: Path | None = None
    if session_ref:
        try:
            meta_path = _resolve_session_path(session_ref, workspace)
        except Exception:
            meta_path = None
        if meta_path is None:
            return {"type": "session_history", "name": session_ref, "sid": "", "turns": [],
                    "expand_from": 0, "total_turns": 0, "favorites": [],
                    "error": f"会话「{session_ref}」不存在"}
    else:
        # 最近活跃：events.jsonl mtime 最新且非空（与 chat._pick_recent_session_name 同口径）
        best = None
        try:
            for d in sdir_root.iterdir():
                mp = d / "meta.json"
                ev = d / "events.jsonl"
                if not (d.is_dir() and mp.exists() and ev.exists() and ev.stat().st_size >= 200):
                    continue
                m = ev.stat().st_mtime
                if best is None or m > best[0]:
                    best = (m, mp)
        except Exception:
            best = None
        if best is None:
            return {"type": "session_history", "name": "(无会话)", "sid": "", "turns": [],
                    "expand_from": 0, "total_turns": 0, "favorites": [],
                    "error": "该 repo 暂无会话历史"}
        meta_path = best[1]
    try:
        ev_mtime = (meta_path.parent / "events.jsonl").stat().st_mtime_ns \
            if (meta_path.parent / "events.jsonl").exists() else 0
        meta_mtime = meta_path.stat().st_mtime_ns
    except OSError:
        ev_mtime = meta_mtime = 0
    cache_key = (repo, str(meta_path.parent.name), ev_mtime, meta_mtime)
    hit = _HIST_CACHE.get(cache_key)
    if hit is not None:
        _HIST_CACHE.move_to_end(cache_key)
        return hit
    s = Session.load(str(meta_path), llm=None, workspace=workspace)
    # 分档切片（与 server._history_event 对齐）：默认只渲染当前档（最后边界之后），
    # 无分档兜底最近 _HIST_INITIAL 轮。
    try:
        bounds = sorted(getattr(s, "_tier_boundaries", None) or [])
        start = bounds[-1] if bounds else 0
        total = len(s.turns)
        if total - start > _HIST_INITIAL:
            start = total - _HIST_INITIAL
        if start >= total:
            start = max(0, total - 1)
    except Exception:
        start, total = 0, 0
    try:
        turns = s.to_history(start_turn=start)
    except Exception:
        turns = []
    ev = {"type": "session_history",
          "name": s.name or meta_path.parent.name,
          "sid": meta_path.parent.name,
          "turns": turns,
          "expand_from": start, "total_turns": total,
          "favorites": sorted(((getattr(s, "extra_state", None) or {}).get("favorites")) or [])}
    _HIST_CACHE[cache_key] = ev
    while len(_HIST_CACHE) > _HIST_LRU_MAX:
        _HIST_CACHE.popitem(last=False)
    return ev


def _expand_history_sync(workspace: Path, session_ref: str, cur: int) -> dict:
    """离线 expand_history：往回展开一档（15 轮）。返回 history_expand 事件。"""
    from session import Session, _resolve_session_path
    meta_path = _resolve_session_path(session_ref, workspace)
    s = Session.load(str(meta_path), llm=None, workspace=workspace)
    cur = max(0, min(int(cur or 0), len(s.turns)))
    new_start = max(0, cur - 15)
    try:
        turns = s.to_history(start_turn=new_start, end_turn=cur)
    except Exception:
        turns = []
    return {"type": "history_expand", "turns": turns,
            "expand_from": new_start, "total_turns": len(s.turns)}


def _list_sessions_sync(workspace: Path) -> list:
    """会话清单 + last_active（events.jsonl mtime）——hub 专用增量字段（不动 session.list_sessions
    的排序与字段，主实例 /api/sessions 零影响）。用户实锤 2026-12-12「会话渲染串台」：前端按
    created_at 倒序取「最近会话」→ 选中的是最近【创建】的旧探针会话（f，11-18），而卡片显示的
    「最近活跃」/实例正在跑的是最近【修改】的会话（c）——标题与内容对不上。hub 页一律按
    last_active 倒序（与 _render_history_sync(session_ref="") 的「最近活跃」、实例 --resume 同口径）。
    含 "/" 的复合 id（旧嵌套分支 / 两级语义落档）不解析，退回 created_at。"""
    from session import list_sessions, _repo_sessions_dir
    out = list_sessions(workspace=workspace)
    try:
        sdir = _repo_sessions_dir(workspace)
        for it in out:
            sid = str(it.get("id") or "")
            if not sid or "/" in sid:
                continue
            try:
                it["last_active"] = (sdir / sid / "events.jsonl").stat().st_mtime
            except OSError:
                pass
    except Exception:
        pass
    return out


def _models_view_sync() -> list:
    """全局模型清单（hub 进程直读 ~/.agt/models.json——models 是 AGT_HOME 全局配置，
    不随 repo 变）：实例离线时页面模型下拉框也能填充（用户实锤 2026-12-11：
    hub 形态离线浏览时 #modelSel 恒空）。"""
    try:
        import config
        return [{"name": n, "desc": m.get("desc", ""), "base_url": m.get("base_url", "")}
                for n, m in (getattr(config, "MODELS", {}) or {}).items()]
    except Exception:
        return []


# ============================== Hub 主体 ==============================

class InstanceHub:
    """机器级单例 hub：注册表 + 实例子进程生命周期 + 桥 WS 转发 + 离线历史 + 页面服务。"""

    def __init__(self, repos_root: Path | None = None, state_path: Path | None = None,
                 spawn_cmd: list | None = None, hub_url: str = "",
                 port: int = DEFAULT_PORT):
        self._repos_root = Path(repos_root) if repos_root else None
        self._state_path = Path(state_path) if state_path else (agt_home() / "hub" / "state.json")
        self._spawn_cmd = spawn_cmd      # 测试注入：自定义拉起命令模板（含 {hub_ws}/{workspace} 占位）
        self._hub_url = hub_url          # ws://127.0.0.1:<port>（子进程注册 URL 前缀）
        self._port = port
        self.repos: dict[str, RepoInfo] = {}
        self.instances: dict[str, InstanceHandle] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.pages: dict[str, list[PageClient]] = {}    # repo → 页面客户端
        self._page_seq = 0
        self._rid_seq = 0
        self._http_seq = 0                              # HTTP 桥转发序号（P1：api_fallback → 实例）
        self._pending_http: "dict[str, asyncio.Future]" = {}   # rid → Future（http_resp 回填）
        self._exit_watchers: dict[str, asyncio.Task] = {}
        self._started = time.time()
        self._disk_la_cache: dict[str, tuple] = {}   # repo → (计算时刻, 磁盘活跃 mtime)
        self._probe_cache: dict[str, tuple] = {}     # repo → (探活时刻, /api/status 结果 dict)——manual 实例

    # ---------- 注册表 ----------

    @property
    def root(self) -> Path:
        return self._repos_root if self._repos_root is not None else repos_root()

    def scan(self):
        """扫 repos_root 目录 + 解码 workspace + 合并 projects.json + state.json 持久化态。"""
        self.repos.clear()
        root = self.root
        state = self._load_state()
        if root.is_dir():
            for d in sorted(root.iterdir()):
                if not d.is_dir():
                    continue
                info = RepoInfo(repo=d.name, dir=d)
                info.workspace = decode_workspace(d.name, base=root)
                # projects.json 合并（<workspace>/.agent/projects.json——项目组名附卡显示）
                if info.workspace is not None:
                    try:
                        pj = info.workspace / ".agent" / "projects.json"
                        if pj.exists():
                            pdata = json.loads(pj.read_text(encoding="utf-8")) or {}
                            info.projects = [str(p.get("name") or pid)
                                             for pid, p in (pdata.get("projects") or {}).items()] \
                                if isinstance(pdata.get("projects"), dict) else \
                                [str(x.get("name", "")) for x in (pdata.get("projects") or []) if isinstance(x, dict)]
                    except Exception:
                        pass
                # state.json 恢复历史句柄（用户实锤 2026-12-11：hub 重启后子进程实例
                # offline 卡「启动 — · 最近活跃 —」——scan 只恢复 manual，subprocess 的
                # pid/last_active/started_at 全丢）。两种 mode 都恢复；subprocess 恢复后
                # 探活：pid 已死 → 只留时间戳（managed=False 显示 offline 历史），
                # pid 活着但桥未连 → 保留句柄等注册（online 判定仍走 ws）。
                # ⚠️ 仅在句柄缺席时补（d.name not in self.instances）——运行期 scan
                # 每次 /api/instances 轮询都跑（页面 3s），无条件壳覆写会丢活句柄的
                # ws/hello/proc/ready：2026-12-11 comfy 两连 offline 实锤——hello 注册
                # 信号落进壳句柄，start 轮询苦等原句柄永远不置位，超时后把桥接完好的
                # 活实例 terminate（120s 版杀一次、600s 版又杀一次）。恢复语义只属于
                # 启动时刻（instances 为空）。
                st = state.get(d.name) or {}
                if st.get("mode") and d.name not in self.instances:
                    h = InstanceHandle(repo=d.name, workspace=info.workspace,
                                       mode=st.get("mode"),
                                       pid=st.get("pid"), port=st.get("port"),
                                       last_active=st.get("last_active") or 0.0,
                                       started_at=st.get("started_at") or 0.0,
                                       turns=int(st.get("turns") or 0))   # +N 徽标基线跨 hub 重启不丢
                    if st.get("mode") == "subprocess":
                        if h.pid and self._pid_alive(h.pid):
                            # 进程可能还活着（hub 重启但子进程是独立进程树）——挂旧 pid
                            pass
                        else:
                            h.pid = None   # 已死：清 pid 防 status 误判 alive，时间戳保留
                    self.instances[d.name] = h
                self.repos[d.name] = info
        self._adopt_discoveries()
        self._save_state()

    def _adopt_discoveries(self):
        """独立实例发现收编（用户提案 2026-12-12：单独启动的活实例也要在 hub 卡片
        显示在线）：读 discovery/<repo>.json → pid 探活 → 建/替换 manual 句柄。
        · pid 已死 → 删发现文件（进程被硬杀的残留），不动既有句柄；
        · 既有句柄是活的（桥在线 / 启动中 pid 活）→ 不动（同 workspace 不会并存
          独立实例与 hub 子进程——端口/会档冲突，用户只会跑一个）；
        · 既有句柄已死（pid None 或不活、桥未连）→ 用独立实例替换。"""
        dd = discovery_dir()
        try:
            files = sorted(dd.glob("*.json")) if dd.is_dir() else []
        except OSError:
            return
        for f in files:
            try:
                rec = json.loads(f.read_text(encoding="utf-8")) or {}
            except Exception:
                rec = {}
            repo = str(rec.get("repo") or f.stem)
            pid = int(rec.get("pid") or 0)
            if not pid or not self._pid_alive(pid):
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if repo not in self.repos:
                continue                      # workspace 无存档目录：scan 还不认识它——下次 scan 后再收
            h = self.instances.get(repo)
            if h is not None:
                h_alive = h.online or (h.pid and self._pid_alive(h.pid)) \
                    or (h.proc is not None and h.proc.returncode is None)
                if h_alive:
                    continue
                if h.mode == "manual" and h.pid == pid and h.port == (rec.get("port") or h.port):
                    continue                  # 已是同一条登记
            info = self.repos.get(repo)
            nh = InstanceHandle(repo=repo, workspace=info.workspace if info else None,
                                mode="manual", pid=pid, port=int(rec.get("port") or 0) or None,
                                last_active=h.last_active if h is not None else time.time(),
                                started_at=float(rec.get("started_at") or 0.0)
                                            or (h.started_at if h is not None else time.time()))
            if h is not None:
                self._detach_handle(h, notify=False)
            self.instances[repo] = nh
            print(f"[hub] 🔎 发现独立实例 {repo}（pid {pid}，端口 {nh.port}）")

    def _load_state(self) -> dict:
        try:
            return json.loads(self._state_path.read_text(encoding="utf-8")) or {}
        except Exception:
            return {}

    def _save_state(self):
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            out = {}
            for repo, h in self.instances.items():
                out[repo] = {"pid": h.pid, "mode": h.mode, "port": h.port,
                             "last_active": h.last_active, "started_at": h.started_at,
                             "turns": h.turns}
            self._state_path.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                                        encoding="utf-8")
        except Exception:
            pass

    def get_lock(self, repo: str) -> asyncio.Lock:
        if repo not in self._locks:
            self._locks[repo] = asyncio.Lock()
        return self._locks[repo]

    # ---------- 状态查询 ----------

    def _pid_alive(self, pid) -> bool:
        if not pid:
            return False
        try:
            import psutil
            return psutil.pid_exists(int(pid))
        except Exception:
            try:
                os.kill(int(pid), 0)
                return True
            except OSError:
                return False
            except Exception:
                return False

    def _mem_mb(self, pid) -> float:
        try:
            import psutil
            return round(psutil.Process(int(pid)).memory_info().rss / 1048576, 1)
        except Exception:
            return 0.0

    _DISK_LA_TTL = 30.0   # 秒——磁盘活跃兜底的缓存窗口

    def _disk_last_active(self, repo: str) -> float:
        """repo 的 sessions/ 目录最新写入时刻（磁盘活跃兜底，用户反馈 2026-12-11：
        从未被 hub 启动过的 repo state 恒空，卡片「最近活跃」永远"—"——活跃与否
        磁盘上有真信号：session 存档的 events.jsonl/meta.json/toollog.jsonl/旧扁平
        .json 的 mtime）。TTL 30s 缓存——管理页每 3s 轮询 /api/instances，不能每次
        都 stat 几百个文件。"""
        now = time.time()
        c = self._disk_la_cache.get(repo)
        if c is not None and now - c[0] < self._DISK_LA_TTL:
            return c[1]
        val = 0.0
        try:
            info = self.repos.get(repo)
            sdir = (info.dir if info is not None else self.root / repo) / "sessions"
            if sdir.is_dir():
                for p in sdir.iterdir():
                    try:
                        if p.is_dir():
                            for f in ("events.jsonl", "meta.json"):
                                fp = p / f
                                if fp.exists():
                                    val = max(val, fp.stat().st_mtime)
                        elif p.suffix in (".json", ".jsonl"):
                            val = max(val, p.stat().st_mtime)
                    except OSError:
                        continue
        except Exception:
            val = 0.0
        self._disk_la_cache[repo] = (now, val)
        return val

    def status(self, repo: str) -> dict:
        info = self.repos.get(repo)
        h = self.instances.get(repo)
        d = {"repo": repo,
             "workspace": str(info.workspace) if (info and info.workspace) else None,
             "projects": (info.projects if info else []),
             "managed": False, "online": False, "pid": None, "alive": False,
             "mem_mb": 0.0, "mode": None, "port": None,
             "last_active": 0.0, "started_at": 0.0,
             "model": "", "version": "", "turns": 0, "busy": False}
        if h is not None:
            d.update(managed=True, online=h.online, pid=h.pid, mode=h.mode, port=h.port,
                     last_active=h.last_active, started_at=h.started_at,
                     turns=h.turns)   # 完成轮数（+N 徽标数据源，用户提案 2026-12-12）
            if h.mode == "subprocess" and h.proc is not None:
                d["alive"] = h.proc.returncode is None
            elif h.pid:
                d["alive"] = self._pid_alive(h.pid)
            if d["alive"] and h.pid:
                d["mem_mb"] = self._mem_mb(h.pid)
            if h.hello:
                d["model"] = h.hello.get("model", "")
                d["version"] = h.hello.get("version", "")
            # manual（独立实例，用户提案 2026-12-12）：无桥 ws——在线/模型/轮数/忙闲取
            # /api/status 探活缓存；缓存未就绪时退回 pid 探活口径（进程在=服务在）
            if h.mode == "manual":
                pc = self._probe_cache.get(repo)
                res = pc[1] if (pc and time.time() - pc[0] < _PROBE_FRESH) else None
                if res is not None:
                    d["online"] = bool(res.get("ok"))
                    if res.get("ok"):
                        d["model"] = res.get("model") or d["model"]
                        d["busy"] = bool(res.get("busy"))
                        try:
                            h.turns = int(res.get("session_turns") or 0)
                        except (TypeError, ValueError):
                            pass
                        d["turns"] = h.turns
                        h.last_active = max(h.last_active or 0.0, time.time() if res.get("busy") else 0.0)
                        d["last_active"] = h.last_active
                else:
                    d["online"] = bool(h.pid and self._pid_alive(h.pid))
        # 磁盘活跃兜底：取 handle 时间戳与 sessions/ 最新写入的真值者——从未被 hub
        # 管理过的 repo（无 handle）也有真实「最近活跃」，倒序排序随之有意义
        d["last_active"] = max(d["last_active"] or 0.0, self._disk_last_active(repo))
        return d

    def list_status(self) -> list:
        # 最近活跃倒序（用户裁定 2026-12-11）——从未活跃的排最后，同级按 repo 名稳定
        return sorted((self.status(r) for r in self.repos),
                      key=lambda d: (-(d.get("last_active") or 0.0), d.get("repo", "")))

    # ---------- 子进程生命周期 ----------

    def _build_spawn_cmd(self, repo: str, workspace: Path) -> list:
        if self._spawn_cmd:
            return [str(c).format(hub_ws=f"{self._hub_url}/ws/instance/{repo}",
                                  workspace=str(workspace)) for c in self._spawn_cmd]
        chat_py = _SRC_DIR / "chat.py"
        # -u 无缓冲（取证教训 2026-12-11：实例 stdout 块缓冲，被 terminate 时全部 print
        # 丢失——死因无从查起；日志文件里只剩 npx stderr 与 logging 行）
        return [sys.executable, "-u", str(chat_py),
                "--hub", f"{self._hub_url}/ws/instance/{repo}",
                "--workspace", str(workspace)]

    async def start_instance(self, repo: str, timeout: int = _START_TIMEOUT) -> InstanceHandle:
        """拉起（或复用）repo 实例子进程，等 hello 注册。per-repo 锁防并发重复拉起。
        已 online / 已存活 / manual 登记 → 直接返回（幂等）。失败抛 RuntimeError。"""
        async with self.get_lock(repo):
            return await self._start_instance_locked(repo, timeout)

    async def _wake_instance(self, repo: str, wait: float = _WAKE_WAIT) -> InstanceHandle | None:
        """显式跨实例请求触发唤醒（用户实锤 2026-12-12：hub 桥里的实例连不上）——消息激活
        语义的延伸：远端消息/工具调用/ask 算"发消息"，状态探测不算（看板轮询不拉起实例）。
        与 start_instance 的区别：调用方不持锁；等待有上限（远端客户端有自己的超时），
        超时不打断拉起（后台继续装配）。失败返回 None；超时返回当前句柄（online 由调用方判）。"""
        def _swallow(t):
            try:
                if not t.cancelled() and t.exception() is not None:
                    pass   # 拉起失败已由 start_instance 写取证日志，这里只需不告警
            except Exception:
                pass
        try:
            task = asyncio.ensure_future(self.start_instance(repo))
            task.add_done_callback(_swallow)
            return await asyncio.wait_for(asyncio.shield(task), timeout=wait)
        except asyncio.TimeoutError:
            return self.instances.get(repo)
        except Exception:
            return None

    async def _start_instance_locked(self, repo: str, timeout: int = _START_TIMEOUT) -> InstanceHandle:
        """start_instance 的锁内实现（调用方须已持有该 repo 锁——asyncio.Lock 不可重入，
        send_message 激活链持锁直调本函数，不得再走公开入口二次抢锁）。"""
        h = self.instances.get(repo)
        if h is not None:
            if h.online:
                return h
            if h.mode == "subprocess" and h.proc is not None and h.proc.returncode is None:
                # 进程活着但桥未注册（装配中）→ 继续等 hello
                pass
            elif h.mode == "manual" and self._pid_alive(h.pid):
                raise RuntimeError(f"实例已以手工 HTTP 模式运行（pid {h.pid}）——hub 不重复拉起")
            elif h.pid and h.mode == "subprocess" and self._pid_alive(h.pid) and h.proc is None:
                raise RuntimeError(f"state.json 记录的 pid {h.pid} 仍存活但桥未连接——请先停止或等待其注册")
        info = self.repos.get(repo)
        workspace = info.workspace if info else None
        if workspace is None or not workspace.exists():
            raise RuntimeError(f"repo「{repo}」的 workspace 不可解析或不存在，无法拉起")
        # 旧句柄清理（进程已死）
        if h is not None:
            self._detach_handle(h, notify=False)
        h = InstanceHandle(repo=repo, workspace=workspace, mode="subprocess",
                           ready=asyncio.Event(), started_at=time.time())
        self.instances[repo] = h
        cmd = self._build_spawn_cmd(repo, workspace)
        log_dir = self._state_path.parent / "logs"
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_fh = open(log_dir / f"{repo}.log", "ab")
        except Exception:
            log_fh = subprocess.DEVNULL
        h.log_fh = log_fh
        kwargs = {"cwd": str(workspace), "stdout": log_fh, "stderr": log_fh}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000   # CREATE_NO_WINDOW：禁弹控制台黑窗
        try:
            h.proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        except Exception as e:
            h.proc = None
            self.instances.pop(repo, None)
            raise RuntimeError(f"拉起子进程失败：{type(e).__name__}: {e}")
        h.pid = h.proc.pid
        self._save_state()
        self._watch_exit(repo, h)
        print(f"[hub] ▶ 拉起 {repo}（pid {h.pid}）：{' '.join(cmd[:2])} …")
        # 轮询等待（取代单次 wait_for；用户实锤 2026-12-11 comfy 实例在 120s 超时被杀）：
        # ① 进程装配中死亡 → <1s 提前报错（_watch_exit 会 detach + 通知页面，这里不重复清理）；
        # ② 进程活着未注册 = 装配慢（MCP npx/OAuth、大会话、子 Agent 恢复）→ 等到总超时；
        # ③ 总超时 → 往实例日志写取证注记再 terminate（下次死因自明）。
        log_path = log_dir / f"{repo}.log"
        t0 = time.time()
        while not h.ready.is_set():
            if h.proc is not None and h.proc.returncode is not None:
                raise RuntimeError(f"实例进程装配中退出（rc={h.proc.returncode}）——详见日志 {log_path}")
            if time.time() - t0 >= timeout:
                break
            await asyncio.sleep(0.5)
        if not h.ready.is_set():
            note = (f"\n[hub] ⏹ 启动等待 {int(time.time() - t0)}s 超时仍未注册 hello——hub 终止进程。"
                    f"若上方装配日志显示仍在进行（MCP/会话/子 Agent），多为重仓库冷装配慢，可重试\n")
            try:
                if log_fh not in (None, subprocess.DEVNULL):
                    log_fh.write(note.encode("utf-8"))
                    log_fh.flush()
            except Exception:
                pass
            await self._kill_handle(h)
            self.instances.pop(repo, None)
            self._save_state()
            raise RuntimeError(f"实例 {timeout}s 内未完成注册（见 {log_path}）")
        return h

    def _watch_exit(self, repo: str, h: InstanceHandle):
        """hub 侧子进程退出感知：proc 终止回调 → 清理句柄 + 通知页面断连态。"""
        async def _wait():
            try:
                rc = await h.proc.wait()
            except Exception:
                rc = None
            cur = self.instances.get(repo)
            if cur is h:
                self._detach_handle(h, notify=True)
                self._save_state()
                print(f"[hub] ⏹ {repo} 子进程退出（rc={rc}）")
        self._exit_watchers[repo] = asyncio.ensure_future(_wait())

    def _detach_handle(self, h: InstanceHandle, notify: bool = True):
        t = self._exit_watchers.pop(h.repo, None)
        if t and not t.done():
            t.cancel()
        try:
            if h.log_fh not in (None, subprocess.DEVNULL):
                h.log_fh.close()
        except Exception:
            pass
        if self.instances.get(h.repo) is h:
            self.instances.pop(h.repo, None)
        if notify:
            self._notify_pages(h.repo, {"type": "system",
                                        "text": "⚠️ 实例已断开（子进程退出）——发消息可重新唤醒"})

    async def _kill_handle(self, h: InstanceHandle):
        if h.proc is not None:
            try:
                if h.proc.returncode is None:
                    h.proc.terminate()
                    try:
                        await asyncio.wait_for(h.proc.wait(), timeout=_STOP_GRACE)
                    except asyncio.TimeoutError:
                        h.proc.kill()
            except Exception:
                pass

    async def stop_instance(self, repo: str) -> dict:
        """停止：先桥内 shutdown 优雅退，3s 不退 terminate，再 3s 不退 kill。"""
        async with self.get_lock(repo):
            h = self.instances.get(repo)
            if h is None:
                return {"ok": False, "msg": "实例未在管理"}
            if h.mode == "manual":
                self.instances.pop(repo, None)
                self._save_state()
                return {"ok": True, "msg": "已取消手工登记（未杀进程）"}
            if h.online:
                try:
                    await h.ws.send_json({"type": "shutdown"})
                except Exception:
                    pass
            if h.proc is not None and h.proc.returncode is None:
                try:
                    await asyncio.wait_for(h.proc.wait(), timeout=_STOP_GRACE)
                except asyncio.TimeoutError:
                    await self._kill_handle(h)
            self._detach_handle(h, notify=True)
            self._save_state()
            return {"ok": True, "msg": f"已停止（pid {h.pid}）"}

    def register_manual(self, repo: str, pid: int, port: int = 0) -> dict:
        """手工 HTTP 模式实例登记：只登记不重复拉起。"""
        info = self.repos.get(repo)
        h = InstanceHandle(repo=repo, workspace=info.workspace if info else None,
                           mode="manual", pid=pid, port=port or None,
                           last_active=time.time())
        self.instances[repo] = h
        self._save_state()
        return {"ok": True, "msg": f"已登记手工实例（pid {pid}）"}

    # ---------- 桥转发 ----------

    async def bridge_send(self, h: InstanceHandle, obj: dict):
        if h.ws is None:
            raise RuntimeError("桥未连接")
        await h.ws.send_json(obj)

    async def send_message(self, repo: str, text: str, images: list | None = None) -> dict:
        """消息激活链：查注册表 → 未跑则拉子进程（等 hello）→ 消息经桥注入。
        返回 {"ok": bool, "msg": str, "woken": bool}。
        manual（独立实例，用户提案 2026-12-12）：探活可达 → 转发到它自己的
        /api/callback（X-Cb-Token）；不可达 → 报错（不拉子进程——pid 还在，
        拉起会与它抢会档）。"""
        h = self.instances.get(repo)
        if h is not None and h.mode == "manual":
            return await self._send_to_manual(h, text, images)
        woken = False
        async with self.get_lock(repo):
            h = self.instances.get(repo)
            if h is None or not h.online:
                woken = True
                h = await self._start_instance_locked(repo)   # 锁内直调（Lock 不可重入）
            h.last_active = time.time()
            self._page_seq += 1
            page_id = self._page_seq
            frame = json.dumps({"text": text, "images": images or []}, ensure_ascii=False) \
                if images else text
            try:
                await self.bridge_send(h, {"type": "rpc", "rid": f"s{page_id}",
                                           "raw": frame, "page_id": page_id})
            except Exception as e:
                return {"ok": False, "woken": woken,
                        "msg": f"消息注入失败：{type(e).__name__}: {e}"}
            return {"ok": True, "woken": woken,
                    "msg": ("🚀 实例已唤醒，消息已注入" if woken else "✅ 消息已注入")}

    # ---------- 独立实例（manual）：探活 + 消息转发（用户提案 2026-12-12） ----------

    def _probe_one(self, h: InstanceHandle) -> dict:
        """POST http://127.0.0.1:<port>/api/status（1.5s）→ {ok, busy, session_turns,
        model…}；不可达 → {ok: False, err}。结果写 _probe_cache[repo]。"""
        import urllib.request
        res = {"ok": False}
        if h.port:
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{h.port}/api/status", method="POST", data=b"{}",
                    headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=1.5) as r:
                    res = json.loads(r.read().decode("utf-8", "replace")) or {}
                res["ok"] = bool(res.get("ready", True))
            except Exception as e:
                res = {"ok": False, "err": f"{type(e).__name__}"}
        self._probe_cache[h.repo] = (time.time(), res)
        return res

    async def probe_manuals(self):
        """并发刷新全部 manual 句柄的探活缓存（过期的才探；to_thread 不卡 hub loop）。"""
        now = time.time()
        stale = [h for h in self.instances.values()
                 if h.mode == "manual" and h.pid
                 and now - self._probe_cache.get(h.repo, (0.0, None))[0] >= _PROBE_TTL]
        if stale:
            await asyncio.gather(*(asyncio.to_thread(self._probe_one, h) for h in stale),
                                 return_exceptions=True)

    async def _send_to_manual(self, h: InstanceHandle, text: str, images: list | None) -> dict:
        res = await asyncio.to_thread(self._probe_one, h)
        if not h.port or not res.get("ok"):
            return {"ok": False, "woken": False,
                    "msg": f"独立实例不可达（pid {h.pid}，端口 {h.port or '—'}）——"
                           "可能刚退出；hub 不会另拉子进程（避免与它抢会档）"}
        token = ""
        try:
            s = agt_home() / "settings.json"
            if s.exists():
                token = str((json.loads(s.read_text(encoding="utf-8")) or {}).get("callback_token") or "")
        except Exception:
            token = ""
        if not token:
            return {"ok": False, "woken": False,
                    "msg": "settings.json 无 callback_token——无法向独立实例注入消息"}
        import urllib.request
        payload = json.dumps({"text": text, "source": "instance-hub",
                              **({"images": images} if images else {})}, ensure_ascii=False).encode("utf-8")
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{h.port}/api/callback", method="POST",
                                         data=payload,
                                         headers={"Content-Type": "application/json",
                                                  "X-Cb-Token": token})
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read().decode("utf-8", "replace")[:200]
            h.last_active = time.time()
            return {"ok": True, "woken": False,
                    "msg": f"✅ 已转发到独立实例 :{h.port}（{body}）——打开它的实例页查看"}
        except Exception as e:
            return {"ok": False, "woken": False,
                    "msg": f"转发到独立实例 :{h.port} 失败：{type(e).__name__}: {e}"}

    def _notify_pages(self, repo: str, ev: dict):
        for c in list(self.pages.get(repo) or []):
            try:
                asyncio.ensure_future(_safe_send(c.ws, ev))
            except Exception:
                pass

    async def _page_send(self, c: PageClient, ev: dict):
        await _safe_send(c.ws, ev)

    # ---------- WS：实例注册端点 ----------

    async def ws_instance(self, request: web.Request):
        repo = request.match_info["repo"]
        # max_msg_size 放宽到 256MB（P1 HTTP 桥转发的 http_resp 大响应——/api/asset 视频等；
        # aiohttp 默认 4MB 会直接断帧）
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=256 * 1024 * 1024)
        await ws.prepare(request)
        info = self.repos.get(repo)
        h = self.instances.get(repo)
        # 复用 start_instance 已建的句柄（它正等 ready——替换会把 hello 的唤醒信号丢给新句柄）；
        # 仅句柄缺失或子进程已死时重建。
        if h is None or (h.proc is not None and h.proc.returncode is not None):
            if h is not None:
                self._detach_handle(h, notify=False)
            h = InstanceHandle(repo=repo, workspace=info.workspace if info else None,
                               mode="subprocess")
            self.instances[repo] = h
        h.ws = ws
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        d = json.loads(msg.data)
                    except Exception:
                        continue
                    t = d.get("type")
                    if t == "hello":
                        h.hello = d
                        h.pid = d.get("pid") or h.pid
                        h.started_at = h.started_at or time.time()
                        h.last_active = time.time()
                        # turns 初值（用户提案 2026-12-12：卡片 +N 徽标——距上次选中新增轮数）
                        try:
                            h.turns = int(d.get("turns") or h.turns or 0)
                        except (TypeError, ValueError):
                            pass
                        if h.ready is None:
                            h.ready = asyncio.Event()
                        if not h.ready.is_set():
                            h.ready.set()
                        self._save_state()
                        print(f"[hub] ✅ {repo} 已注册（pid {h.pid}，模型 {d.get('model', '?')}）")
                        self._notify_pages(repo, {"type": "system",
                                                  "text": "✅ 实例已连接（hub 桥模式）"})
                    elif t == "event":
                        h.last_active = time.time()
                        ev = d.get("ev") or {}
                        # turn_end 增量（events 事件字段名是 "event"；answer 之外的
                        # turn_end 每轮恰一次——完成轮数 +1，前端 +N 徽标数据源）
                        if ev.get("event") == "turn_end" or ev.get("type") == "turn_end":
                            h.turns += 1
                        self._notify_pages(repo, ev)
                    elif t == "rpc_resp":
                        # rpc 响应只回发起页面：rid 形如 "p<pid_seq>"——找到对应页签定向回发
                        rid = str(d.get("rid") or "")
                        ev = d.get("ev") or {}
                        pid = _rid_to_page(rid)
                        sent = False
                        for c in list(self.pages.get(repo) or []):
                            if pid is None or c.pid == pid:
                                await _safe_send(c.ws, ev)
                                sent = True
                        if not sent and pid is not None:
                            pass   # 页面已走开：丢弃
                    elif t == "http_resp":
                        # P1 HTTP 桥转发回包：rid → Future 唤醒 api_fallback 的等待者
                        fut = self._pending_http.pop(str(d.get("rid") or ""), None)
                        if fut is not None and not fut.done():
                            fut.set_result(d)
                    elif t == "ping":
                        await ws.send_json({"type": "pong"})
                    elif t == "bye":
                        break
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED,
                                  WSMsgType.ERROR):
                    break
        finally:
            if h.ws is ws:
                h.ws = None
            self._save_state()
            # 子进程模式：进程退出由 _watch_exit 清理；手工/桥断而进程在 → 标 offline 保留句柄
            print(f"[hub] 🔌 {repo} 桥断开（实例进程状态：{'存活' if (h.proc and h.proc.returncode is None) else '未知'}）")
            self._notify_pages(repo, {"type": "system",
                                      "text": "⚠️ 实例桥断开——页面暂不可交互（实例可能仍在运行）"})
        return ws

    # ---------- WS：页面端点 ----------

    async def ws_page(self, request: web.Request):
        repo = request.match_info["repo"]
        info = self.repos.get(repo)
        if info is None:
            return web.json_response({"error": f"未知 repo：{repo}"}, status=404)
        self._page_seq += 1
        # 远端别名 /<repo>/ws（用户实锤 2026-12-12：hub 桥里的实例无法被 remote_connect）：
        # 与浏览器页面同一端点语义（事件原样转发），但握手精简——不发模型清单/会话列表
        # （remote_message 每条消息新建一个短连接，冷读历史会拖慢投递）；远端连接的显式
        # 请求（ask 等非离线子集 action）可唤醒实例（见 _handle_page_input）。
        remote = not request.path.startswith("/ws/page/")
        c = PageClient(pid=self._page_seq, ws=web.WebSocketResponse(heartbeat=30), repo=repo,
                       remote=remote, last_seen=time.time())
        await c.ws.prepare(request)
        self.pages.setdefault(repo, []).append(c)
        h = self.instances.get(repo)
        online = h is not None and h.online
        if remote:
            await _safe_send(c.ws, {"type": "system", "hub": True, "remote": True,
                                    "text": ("已连接（hub 桥模式·远端）。" if online else
                                             "hub 形态：实例未运行——发消息将自动唤醒实例。")})
            return await self._page_loop(c, repo, info)
        # 连接握手：系统消息 + 会话列表 + 最近会话离线历史
        try:
            if online and h.hello:
                await _safe_send(c.ws, {"type": "system",
                                        "text": f"已连接（hub 桥模式）。模型={h.hello.get('model', '?')}。",
                                        "models": h.hello.get("models") or await asyncio.to_thread(_models_view_sync),
                                        "preset": [], "current_model": h.hello.get("model", ""),
                                        "first_run": bool(h.hello.get("first_run")),
                                        "hub": True})
            else:
                # 离线也带模型清单（用户实锤 2026-12-11：离线浏览时 #modelSel 恒空）——
                # models 是 AGT_HOME 全局配置，hub 进程可直读，不依赖实例在线
                await _safe_send(c.ws, {"type": "system", "hub": True,
                                        "models": await asyncio.to_thread(_models_view_sync),
                                        "preset": [], "current_model": "",
                                        "text": "hub 形态：实例未运行——可直接浏览离线历史，发消息将自动唤醒实例（冷启约 10-60s）。"})
            try:
                names = await asyncio.to_thread(_list_sessions_sync, info.workspace) \
                    if info.workspace else []
                await _safe_send(c.ws, {"type": "sessions", "names": names})
            except Exception:
                pass
        except Exception:
            pass
        return await self._page_loop(c, repo, info)

    async def _page_loop(self, c: PageClient, repo: str, info: RepoInfo):
        """页面/远端连接的收帧循环 + 断连清理（ws_page 两种握手共用）。"""
        try:
            async for msg in c.ws:
                if msg.type != WSMsgType.TEXT:
                    break
                c.last_seen = time.time()   # 任何入帧都算活（keepalive 僵尸清扫基准）
                raw = msg.data
                await self._handle_page_input(c, repo, info, raw)
        except Exception:
            pass
        finally:
            lst = self.pages.get(repo) or []
            if c in lst:
                lst.remove(c)
        return c.ws

    async def _page_keepalive(self):
        """页签僵尸清扫（2026-12-13 半开死区第三层）：_notify_pages 的 fire-and-forget
        对半开页签永远「成功」——TC 路径死后 close 帧走不到浏览器，页签永远留在 pages
        里吃事件（服务端扇出全进黑洞，且无任何报错）。hub 主动探活闭环：
        空闲 >25s → 发应用层 ping（页端回 action ping 刷 last_seen；后台页签的 onmessage
        不受浏览器节流，能回）；>90s 无任何入帧 → 判僵尸（半开/冻结）主动 close——
        浏览器收到 close → 页端 onclose → 自动重连恢复视图。远端别名连接同样被清扫。"""
        while True:
            await asyncio.sleep(_PAGE_SWEEP_EVERY)
            now = time.time()
            for repo, lst in list(self.pages.items()):
                for c in list(lst):
                    idle = now - (c.last_seen or now)
                    if idle > _PAGE_STALE_AFTER:
                        try:
                            lst.remove(c)
                        except ValueError:
                            pass
                        try:
                            await c.ws.close(code=1001, message=b"stale page conn")
                        except Exception:
                            pass
                    elif idle >= _PAGE_PING_IDLE:
                        try:
                            await c.ws.send_json({"type": "ping", "hub": True})
                        except Exception:
                            try:
                                lst.remove(c)
                            except ValueError:
                                pass

    async def _handle_page_input(self, c: PageClient, repo: str, info: RepoInfo, raw: str):
        """页面帧处理：JSON action → 桥转发（在线）/离线子集；文本 → 激活+注入。"""
        h = self.instances.get(repo)
        online = h is not None and h.online
        try:
            d = json.loads(raw) if raw.lstrip().startswith("{") else None
        except Exception:
            d = None
        if isinstance(d, dict) and d.get("action"):
            action = d.get("action")
            # WS 保活回声（2026-12-11 半开连接根治）：hub 直答不占桥带宽、离线态也不惊动实例；
            # 前端看门狗 45s 无任何帧（含此 pong）才判半开重连。bridge 字段（2026-12-13）：
            # 页端对账区分「hub↔页面活着但桥死」——bridge=False 时页端直接换连接，不再把
            # HTTP /api/status 对账的失败误判成"网络问题自理"
            if action == "ping":
                await _safe_send(c.ws, {"type": "pong", "bridge": online})
                return
            # 远端别名连接的显式请求（remote_ask 的 ask 等）：实例休眠 → 唤醒后转发
            # （消息激活语义的延伸：跨实例的显式请求算"发消息"；浏览器页面的轮询类 action
            # 不算——离线打开页面不得把实例拉起来）
            if not online and c.remote and action not in ("list_sessions", "current_history",
                                                          "expand_history"):
                try:
                    h = await self._wake_instance(repo)
                except Exception:
                    h = None
                online = h is not None and h.online
                if not online:
                    await _safe_send(c.ws, {"type": "system",
                                            "text": "⚠️ 实例唤醒中/失败（重仓库冷装配可达 2-5 分钟）——稍后重试"})
                    return
            if online:
                self._rid_seq += 1
                rid = f"p{c.pid}_{self._rid_seq}"
                try:
                    await self.bridge_send(h, {"type": "rpc", "rid": rid,
                                               "raw": raw, "page_id": c.pid})
                except Exception as e:
                    await _safe_send(c.ws, {"type": "system",
                                            "text": f"⚠️ 转发失败：{type(e).__name__}: {e}"})
                return
            # 离线：P0 离线子集
            if action == "list_sessions":
                try:
                    names = await asyncio.to_thread(_list_sessions_sync, info.workspace) \
                        if info.workspace else []
                    await _safe_send(c.ws, {"type": "sessions", "names": names})
                except Exception:
                    await _safe_send(c.ws, {"type": "sessions", "names": []})
                return
            if action == "current_history":
                if info.workspace is None:
                    await _safe_send(c.ws, {"type": "system",
                                            "text": "⚠️ 该 repo 的 workspace 不可解析，无法离线读取历史"})
                    return
                await _safe_send(c.ws, {"type": "system", "transient": True,
                                        "text": "📖 离线读取历史中…（冷读大会话可能需十几秒）"})
                try:
                    ev = await asyncio.to_thread(_render_history_sync, info.workspace, repo, "")
                    await _safe_send(c.ws, ev)
                except Exception as e:
                    await _safe_send(c.ws, {"type": "system",
                                            "text": f"⚠️ 离线历史读取失败：{type(e).__name__}: {e}"})
                return
            if action == "expand_history":
                await _safe_send(c.ws, {"type": "system", "transient": True,
                                        "text": "⚠️ 离线模式不支持展开更早（请先启动实例）"})
                return
            await _safe_send(c.ws, {"type": "system",
                                    "text": f"⚠️「{action}」暂不支持：实例未启动（发消息可唤醒），"
                                            f"或该端点属 hub 形态 P1 范围（直连模式可用）"})
            return
        # 文本帧（含 {text,...} JSON 形态）→ 激活 + 注入
        if isinstance(d, dict):
            text = str(d.get("text") or "").strip()
            images = d.get("images") or []
        else:
            text, images = raw.strip(), []
        if not text and not images:
            return
        if info.workspace is None:
            await _safe_send(c.ws, {"type": "system",
                                    "text": "⚠️ 该 repo 的 workspace 不可解析，无法唤醒实例"})
            return
        if not online:
            await _safe_send(c.ws, {"type": "system",
                                    "text": "🚀 实例未运行，正在唤醒…（冷启通常 10-60s）"})
        try:
            r = await self.send_message(repo, text, images)
        except Exception as e:
            await _safe_send(c.ws, {"type": "system",
                                    "text": f"❌ 唤醒/注入失败：{type(e).__name__}: {e}"})
            return
        if not r.get("ok"):
            await _safe_send(c.ws, {"type": "system", "text": f"❌ {r.get('msg')}"})
        elif r.get("woken"):
            await _safe_send(c.ws, {"type": "system", "text": f"✅ {r.get('msg')}"})
        # 非唤醒路径的"✅ 已接收"由实例侧 _handle_user_input 自己的 system 回执送达

    # ---------- HTTP：管理 API ----------

    async def api_instances(self, request: web.Request):
        self.scan()
        # manual（独立实例）探活先行（用户提案 2026-12-12）——并发 to_thread 不卡 loop，
        # 5s TTL；list_status 读缓存出在线/模型/轮数/忙闲
        try:
            await self.probe_manuals()
        except Exception:
            pass
        return web.json_response({"instances": self.list_status(),
                                 "hub": {"port": self._port, "started_at": self._started}})

    async def api_instance_start(self, request: web.Request):
        repo = request.match_info["repo"]
        try:
            h = await self.start_instance(repo)
        except Exception as e:
            return web.json_response({"ok": False, "msg": str(e)}, status=400)
        return web.json_response({"ok": True, "msg": f"已启动（pid {h.pid}）",
                                  "status": self.status(repo)})

    async def api_instance_stop(self, request: web.Request):
        repo = request.match_info["repo"]
        return web.json_response(await self.stop_instance(repo))

    # ---------- 新建工作区（任意目录即开实例页） ----------

    def _validate_ws(self, raw: str):
        """路径校验：返回 (ws_path, error)。绝对路径、非盘根、可解析。"""
        raw = str(raw or "").strip().strip('"')
        if not raw:
            return None, "缺 workspace"
        try:
            ws = Path(raw).expanduser().resolve()
        except OSError as e:
            return None, f"路径无效：{e}"
        if not ws.is_absolute():
            return None, "需绝对路径（如 D:\\path\\to\\dir）"
        if ws == Path(ws.anchor):
            return None, "不能是盘根目录"
        return ws, None

    def _register_workspace(self, ws: Path, created: bool):
        """建 repo 目录 + _origin.txt 路径真值 → scan 收编 → 返回 (结果 dict, HTTP 状态码)。
        已是已知 repo 幂等返回同 repo。"""
        if created:
            try:
                ws.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                return {"error": f"目录创建失败：{e}"}, 400
        elif not ws.is_dir():
            return {"error": "该路径是文件不是目录"}, 400
        repo = encode_workspace(ws)
        rd = self.root / repo
        try:
            rd.mkdir(parents=True, exist_ok=True)
            origin = rd / "_origin.txt"
            want = str(ws)
            if not (origin.exists() and origin.read_text(encoding="utf-8").strip() == want):
                origin.write_text(want + "\n", encoding="utf-8")
        except OSError as e:
            return {"error": f"注册目录写入失败：{e}"}, 500
        self.scan()
        info = self.repos.get(repo)
        if info is None or info.workspace is None:
            return {"error": "scan 后仍不可见（解码异常）"}, 500
        return {"ok": True, "repo": repo, "workspace": str(ws),
                "url": f"/{repo}/", "created": created}, 200

    async def api_repo_create(self, request: web.Request):
        """POST {workspace: "D:\\path\\to\\dir"} —— 指定工作目录即开新实例页（用户提案
        2026-12-11）。目录不存在自动创建；已是已知 repo 幂等返回。发送提示词的
        「拉起+首轮」链路复用实例页现成离线激活（send_message → start_instance
        (cwd=workspace) → 桥注入）。手动路径入口；原生对话框走 api_repo_pick。"""
        try:
            d = await request.json()
        except Exception:
            return web.json_response({"error": "body 需 JSON"}, status=400)
        ws, err = self._validate_ws(d.get("workspace"))
        if err:
            return web.json_response({"error": err}, status=400)
        payload, status = self._register_workspace(ws, created=not ws.exists())
        return web.json_response(payload, status=status)

    async def api_repo_pick(self, request: web.Request):
        """POST {} —— 弹原生文件夹选择对话框（用户裁定 2026-12-11：参考截图布局，
        点「新工作区」应弹系统文件夹选择器而非手填路径）。hub 子进程跑 tkinter
        askdirectory（CREATE_NO_WINDOW 隐控制台、对话框仍上桌面），选中路径 →
        复用 _register_workspace。取消 → {ok:false, cancelled:true}；对话框起不动
        → 报错由前端退回手填。"""
        import sys as _sys
        pick_py = (
            "import tkinter as tk,sys;"
            "from tkinter import filedialog;"
            "r=tk.Tk();r.withdraw();r.attributes('-topmost',True);"
            "p=filedialog.askdirectory(title='选择新工作区目录（文件夹）');"
            "r.destroy();sys.stdout.write(p or '')"
        )
        flags = 0x08000000 if _sys.platform == "win32" else 0  # CREATE_NO_WINDOW
        try:
            proc = await asyncio.create_subprocess_exec(
                _sys.executable, "-c", pick_py,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=flags)
        except Exception as e:
            return web.json_response({"ok": False, "error": f"对话框进程启动失败：{type(e).__name__}: {e}"})
        try:
            out, errb = await asyncio.wait_for(proc.communicate(), timeout=300)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return web.json_response({"ok": False, "error": "对话框超时（300s 未选择）"})
        path = (out or b"").decode("utf-8", "replace").strip()
        if not path:
            # 空 = 用户取消（exit 0）或对话框异常；区分一下
            if proc.returncode == 0:
                return web.json_response({"ok": False, "cancelled": True})
            return web.json_response({"ok": False, "error": f"对话框异常：{(errb or b'').decode('utf-8','replace').strip()[:200]}"})
        ws, err = self._validate_ws(path)
        if err:
            return web.json_response({"ok": False, "error": err})
        d, status = self._register_workspace(ws, created=False)
        return web.json_response(d, status=status)

    async def api_instance_message(self, request: web.Request):
        repo = request.match_info["repo"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        text = str(body.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "msg": "未提供 text"}, status=400)
        try:
            return web.json_response(await self.send_message(repo, text, body.get("images")))
        except Exception as e:
            return web.json_response({"ok": False, "msg": f"{type(e).__name__}: {e}"}, status=400)

    async def api_instance_register(self, request: web.Request):
        repo = request.match_info["repo"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        pid = int(body.get("pid") or 0)
        if not pid:
            return web.json_response({"ok": False, "msg": "未提供 pid"}, status=400)
        return web.json_response(self.register_manual(repo, pid, int(body.get("port") or 0)))

    async def api_history(self, request: web.Request):
        repo = request.query.get("repo", "").strip()
        sess = request.query.get("session", "").strip()
        info = self.repos.get(repo)
        if info is None:
            self.scan()
            info = self.repos.get(repo)
        if info is None:
            return web.json_response({"error": f"未知 repo：{repo}"}, status=404)
        if info.workspace is None:
            return web.json_response({"error": "workspace 不可解析"}, status=400)
        try:
            ev = await asyncio.to_thread(_render_history_sync, info.workspace, repo, sess)
            return web.json_response(ev)
        except Exception as e:
            return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=500)

    async def api_sessions(self, request: web.Request):
        repo = request.query.get("repo", "").strip()
        info = self.repos.get(repo)
        if info is None or info.workspace is None:
            return web.json_response({"names": []})
        try:
            return web.json_response({"names": await asyncio.to_thread(_list_sessions_sync, info.workspace)})
        except Exception:
            return web.json_response({"names": []})

    # （旧 501 一刀切 api_fallback 已被下方桥转发版取代——同名后定义覆盖；此处留空档注释防误认）
    # ---------- 插件清单/资产（用户实锤 2026-12-11：实例页 dock 插件 icon 全空——
    # /api/plugins 与 /plugins-assets 落 api_fallback 501。插件清单与资产是纯磁盘态
    # （plugins_view/plugin_asset 只读 manifest 文件），hub 复用 plugins 模块同一套函数
    # 服务（与离线历史复用 Session.load 同一哲学，零双实现）；repo 从 Referer 提取
    # （页面 URL /<repo>/...，同源 fetch 必带），缺省退全局层视角（workspace 只影响
    # repo 层扫描路径与启用状态文件，全局层发现与 workspace 无关） ----------

    def _referer_ws(self, request: web.Request) -> Path | None:
        """Referer http://host/<repo>/... → 该 repo 的 workspace（未知/缺 Referer → None）。"""
        ref = request.headers.get("Referer") or ""
        try:
            first = urlsplit(ref).path.strip("/").split("/", 1)[0]
            info = self.repos.get(first)
            if info is None and first:
                self.scan()
                info = self.repos.get(first)
            return info.workspace if info else None
        except Exception:
            return None

    def _referer_repo(self, request: web.Request) -> str | None:
        """Referer → repo key（HTTP 桥转发用：找在线实例要 repo 名，不只是 workspace）。"""
        ref = request.headers.get("Referer") or ""
        try:
            first = urlsplit(ref).path.strip("/").split("/", 1)[0]
            if not first or first in ("api", "plugins-assets", "static", "i18n", "icons"):
                return None
            if first not in self.repos:
                self.scan()
            return first if first in self.repos else None
        except Exception:
            return None

    async def _bridge_http(self, h: InstanceHandle, request: web.Request,
                           path: str = "", timeout: float = 90):
        """把一次 HTTP 请求经桥交给实例进程内的 FastAPI app 执行（P1 HTTP 桥转发核心）。
        path 空 = request.rel_url（含 query string）。超时/桥断/实例异常 → 带 hub 标记的 JSON。"""
        body = await request.read()
        self._http_seq += 1
        rid = f"h{self._http_seq}"
        frame = {"type": "http", "rid": rid, "method": request.method,
                 "path": path or str(request.rel_url),
                 "headers": {"content-type": request.headers.get("Content-Type", "")},
                 "body_b64": base64.b64encode(body).decode() if body else ""}
        fut = asyncio.get_running_loop().create_future()
        self._pending_http[rid] = fut
        try:
            await self.bridge_send(h, frame)
            resp = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending_http.pop(rid, None)
            return web.json_response({"error": f"实例 {int(timeout)}s 未响应该端点（桥转发超时）", "hub": True},
                                     status=504)
        except Exception as e:
            self._pending_http.pop(rid, None)
            return web.json_response({"error": f"桥转发失败：{type(e).__name__}: {e}", "hub": True},
                                     status=502)
        if resp.get("err"):
            return web.json_response({"error": f"实例执行异常：{resp['err']}", "hub": True},
                                     status=502)
        raw = base64.b64decode(resp.get("body_b64") or "")
        return web.Response(body=raw, status=int(resp.get("status") or 200),
                            content_type=str(resp.get("content_type") or "text/plain"))

    async def api_fallback(self, request: web.Request):
        """未注册的 /api/* → P1 HTTP 桥转发（用户实锤 2026-12-11：media5060 按钮 501）。
        Referer 定位 repo → 在线实例经桥把请求交给实例进程内的 FastAPI app 执行
        （插件后端路由/资产端点/管理端点全活）；离线或缺 Referer → 501 文案保留。
        hub 自身已精确注册的端点（/api/plugins、/api/history 等）不会落到这里。"""
        repo = self._referer_repo(request)
        h = self.instances.get(repo) if repo else None
        if h is None or not h.online:
            return web.json_response(
                {"error": "hub 形态不支持该端点（实例未运行/非实例页来源）——发消息唤醒实例后重试，"
                          "或直连实例模式使用",
                 "hub": True}, status=501)
        return await self._bridge_http(h, request)   # 插件路由/资产读取都属慢操作余量：90s

    # ---------- 实例的可寻址 API 面（/<repo>/api/*、/<repo>/ws） ----------

    def _offline_status(self, repo: str) -> dict:
        """休眠实例的 /api/status 应答（与直连实例 /api/status 同键名、ready=False）——
        remote_connect 据此把 hub 休眠实例注册为 sleeping；hub 合成，不惊动实例。"""
        try:
            st = self.status(repo)
        except Exception:
            st = {}
        return {"ready": False, "hub": True, "offline": True, "repo": repo,
                "workspace": st.get("workspace"), "session_name": "", "model": "",
                "tools_count": 0, "busy": False, "session_turns": st.get("turns") or 0,
                "last_active": st.get("last_active") or 0, "recap": "",
                "msg": "实例休眠（hub 子进程形态）——发消息/工具调用自动唤醒（冷启约 30s~5min）"}

    async def api_repo_bridge(self, request: web.Request):
        """ANY /<repo>/api/<rest> —— hub 子进程实例的「可寻址 API 面」（用户实锤 2026-12-12：
        独立实例 remote_connect("http://127.0.0.1:9100/<repo>") 连不上 hub 桥里的实例——
        实例 headless 无端口，/api/status 探测落静态路由 404）。路径里的 repo 定位实例
        （不依赖 Referer），请求经桥原样交给实例进程内 FastAPI app：
        · status：休眠 → 合成 ready=False 应答、**不唤醒**（看板轮询不算消息激活）；
        · 其它端点（tool/exec、callback 等——显式跨实例请求）：休眠 → 唤醒并等待就绪再转发；
        · 独立实例（manual，自带端口）→ 409 指引直连其端口。"""
        repo = request.match_info["repo"]
        if repo not in self.repos:
            self.scan()
        if repo not in self.repos:
            return web.json_response({"error": f"未知 repo：{repo}", "hub": True}, status=404)
        rest = (request.match_info.get("rest") or "").lstrip("/")
        h = self.instances.get(repo)
        if h is not None and h.mode == "manual":
            return web.json_response(
                {"error": f"「{repo}」是独立实例（非 hub 子进程）——请直连它自己的端口："
                          + (f"http://{request.host.split(':')[0]}:{h.port}" if h.port else "（端口未知）"),
                  "hub": True, "port": h.port}, status=409)
        if h is None or not h.online:
            if rest == "status":
                return web.json_response(self._offline_status(repo))
            h = await self._wake_instance(repo)
            if h is None or not h.online:
                return web.json_response(
                    {"error": "实例休眠，已触发唤醒但尚未就绪（冷启约 30s~5min）——稍后重试",
                     "hub": True, "waking": True}, status=503)
        qs = request.query_string
        path = f"/api/{rest}" + (f"?{qs}" if qs else "")
        # tool/exec 对齐远端 EXEC_TIMEOUT(180s)；其余沿用 90s
        return await self._bridge_http(h, request, path=path,
                                       timeout=190 if rest.startswith("tool/exec") else 90)

    async def api_hub_plugins(self, request: web.Request):
        import plugins as _plugins
        ws = self._referer_ws(request) or STATIC_DIR.parent
        try:
            view = await asyncio.to_thread(_plugins.plugins_view, ws)
        except Exception as e:
            return web.json_response({"plugins": [], "error": f"{type(e).__name__}: {e}"})
        return web.json_response({"plugins": view})

    async def hub_plugins_assets(self, request: web.Request):
        """/plugins-assets/{name}/{path} —— 与 server.plugins_assets 同口径
        （plugin_asset 安全解析防穿越；no-cache）。"""
        import plugins as _plugins
        name = request.match_info["name"]
        rel = request.match_info.get("path", "")
        ws = self._referer_ws(request) or STATIC_DIR.parent
        try:
            target = await asyncio.to_thread(_plugins.plugin_asset, ws, name, rel)
        except Exception:
            target = None
        if target is None:
            return web.json_response({"error": f"[不存在] 插件 {name} 无资产 {rel}"}, status=404)
        import mimetypes
        mime = "application/javascript" if target.suffix == ".js" else (
            "text/css" if target.suffix == ".css" else "application/octet-stream")
        return web.FileResponse(str(target), headers={"Cache-Control": "no-cache"})

    # ---------- 静态页面服务 ----------

    async def hub_page(self, request: web.Request):
        return _serve_static_file("hub.html", request)

    async def instance_asset(self, request: web.Request):
        """/<repo>/... —— hub 代服务 src/static（index.html 注入 hub 形态标记）。
        页面别名映射（用户实锤 2026-12-11：实例页 dock 按钮 window.open('/settings')
        在 hub 域名下 404）：/<repo>/settings|editor|stats|market|memory|wiki|agents|
        wfdebug|wf/monitor|rag → 与 server.py 根路由同款页面；agents/<id> → index.html
        （server.py /agents/{agent_id} 同语义：index.html 读 URL 落交互目标）。"""
        repo = request.match_info["repo"]
        sub = (request.match_info.get("path") or "").strip("/")
        if repo not in self.repos:
            self.scan()
        if repo not in self.repos:
            return web.json_response({"error": f"未知 repo：{repo}"}, status=404)
        # 独立实例（manual）在线 → /<repo>/ 直跳它自己的服务（用户提案 2026-12-12）：
        # 它没有桥，hub 代服务页面会显示离线；302 到同 host 换端口（远端访问 hub 时
        # 127.0.0.1 会错——用 request.url.origin 保 hostname）
        if not sub and not request.query.get("hub"):
            h = self.instances.get(repo)
            if h is not None and h.mode == "manual" and h.port:
                pc = self._probe_cache.get(repo)
                if pc and pc[1].get("ok"):
                    from yarl import URL as _URL
                    raise web.HTTPFound(str(_URL(str(request.url)).origin().with_port(h.port)) + "/")
        if not sub:
            sub = "index.html"
        elif sub.startswith("agents/"):
            sub = "index.html"
        elif sub in _PAGE_ALIASES:
            sub = _PAGE_ALIASES[sub]
        elif "." not in sub.rsplit("/", 1)[-1] and (STATIC_DIR / (sub + ".html")).is_file():
            sub = sub + ".html"   # 无后缀的其它路径：尝试同名 .html
        return _serve_static_file(sub, request, repo=repo)

    async def icon_route(self, request: web.Request):
        return _serve_static_file(f"icons/{request.match_info['name']}", request)

    async def i18n_route(self, request: web.Request):
        return _serve_static_file("i18n/engine.js", request)

    async def i18n_api(self, request: web.Request):
        p = STATIC_DIR / "i18n" / (request.query.get("lang", "zh") + ".json")
        if p.exists():
            return web.Response(text=p.read_text(encoding="utf-8"),
                                content_type="application/json")
        return web.json_response({}, status=404)

    async def manifest_route(self, request: web.Request):
        return _serve_static_file("manifest.json", request)


def _rid_to_page(rid: str):
    """rid 形如 p<pid>_<n> → pid（int）；s<pid>（hub 直发）→ None（广播语义）。"""
    m = re.match(r"^p(\d+)_", rid or "")
    return int(m.group(1)) if m else None


async def _safe_send(ws, ev: dict):
    try:
        await ws.send_json(ev)
    except Exception:
        pass


_HTML_CACHE: dict = {}


def _serve_html_transform(filename: str, repo: str | None) -> str | None:
    """静态 HTML 读取 + mtime 缓存；repo 非空（hub 代服务形态）→ 注入 __AGT_HUB__ 标记
    + 路径补丁（用户实锤 2026-12-11：实例页 dock 按钮打开 /settings 等 404——根绝对
    路径在 hub 域名下没有对应路由。monkey-patch window.open：根绝对路径且非 hub 自有
    前缀（api/plugins-assets/i18n/icons/static）→ 自动加 /<repo> 前缀；href="/" 回主页
    链接同改。子页面（settings 等）fetch('/api/...') 不经 open，靠 Referer 桥转发，零改动。"""
    try:
        mtime = (STATIC_DIR / filename).stat().st_mtime_ns
    except OSError:
        return None
    key = (filename, repo)
    ent = _HTML_CACHE.get(key)
    if ent is not None and ent["mtime"] == mtime:
        text = ent["text"]
    else:
        try:
            text = (STATIC_DIR / filename).read_text(encoding="utf-8")
        except OSError:
            return None
        _HTML_CACHE[key] = {"mtime": mtime, "text": text}
    if repo:
        _R = "/" + quote(repo, safe="")
        marker = (
            '<script>window.__AGT_HUB__='
            + json.dumps({"repo": repo, "via": "instance_hub"}, ensure_ascii=False)
            + ';window.__AGT_ROOT__=' + json.dumps(_R) + ';'
            '(function(){var R=window.__AGT_ROOT__,_o=window.open;'
            'window.open=function(u,n,f){'
            'if(typeof u==="string"&&u.charAt(0)==="/"&&u.charAt(1)!=="/"&&u.indexOf(R+"/")!==0){'
            'var s=u.slice(1).split(/[\\/?#]/)[0];'
            'if(!/^(api|plugins-assets|i18n|icons|static|manifest\\.json)$/.test(s))u=R+u;}'
            'return _o.call(window,u,n,f);};})();'
            '</script>')
        # 注入位置必须在 </head> 前（主脚本解析期就调 connectWS 读 __AGT_HUB__——
        # 注入到 </body> 前会晚于主脚本执行，探测永远拿不到标记）。
        # 判重不能用「文本里是否出现 __AGT_HUB__」——index.html 探测代码本身引用它；
        # 缓存键含 repo、源文本 mtime 不变不重读，不会累积。
        if "</head>" in text:
            text = text.replace("</head>", marker + "\n</head>", 1)
        elif "</body>" in text:
            text = text.replace("</body>", marker + "\n</body>", 1)
        # 回主页链接（settings/market 等子页 href="/"）→ 该 repo 的实例页
        text = text.replace('href="/"', f'href="{_R}/"')
    return text


def _serve_static_file(rel: str, request: web.Request, repo: str | None = None):
    rel = (rel or "").lstrip("/")
    # 防目录穿越
    target = (STATIC_DIR / rel).resolve()
    if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
        return web.json_response({"error": f"not found: {rel}"}, status=404)
    if target.suffix == ".html":
        text = _serve_html_transform(rel, repo)
        if text is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.Response(text=text, content_type="text/html")
    import mimetypes
    mt = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return web.Response(body=target.read_bytes(), content_type=mt)


# ============================== 装配 & CLI ==============================

def create_app(hub: InstanceHub) -> web.Application:
    # client_max_size 是 Application 参数（aiohttp 默认 1MB——桥转发/大文件回传会 413；
    # pro_1790055784044 同族坑。首次误传给 run_app 导致 hub 启动即崩，2026-12-11 实锤）
    app = web.Application(client_max_size=512 * 1024 * 1024)

    async def _start_keepalive(app):
        app["keepalive_task"] = asyncio.ensure_future(hub._page_keepalive())

    async def _stop_keepalive(app):
        t = app.get("keepalive_task")
        if t is not None:
            t.cancel()

    app.on_startup.append(_start_keepalive)
    app.on_cleanup.append(_stop_keepalive)
    app.router.add_get("/", hub.hub_page)
    app.router.add_get("/hub.html", hub.hub_page)
    app.router.add_get("/ws/instance/{repo}", hub.ws_instance)
    app.router.add_get("/ws/page/{repo}", hub.ws_page)
    app.router.add_get("/api/instances", hub.api_instances)
    app.router.add_post("/api/instances/{repo}/start", hub.api_instance_start)
    app.router.add_post("/api/instances/{repo}/stop", hub.api_instance_stop)
    app.router.add_post("/api/instances/{repo}/message", hub.api_instance_message)
    app.router.add_post("/api/repo_create", hub.api_repo_create)
    app.router.add_post("/api/repo_pick", hub.api_repo_pick)
    app.router.add_post("/api/instances/{repo}/register", hub.api_instance_register)
    app.router.add_get("/api/history", hub.api_history)
    app.router.add_get("/api/sessions", hub.api_sessions)
    app.router.add_get("/icons/{name}", hub.icon_route)
    app.router.add_get("/api/i18n", hub.i18n_api)
    app.router.add_get("/i18n/engine.js", hub.i18n_route)
    # 插件清单/资产（实例页 dock icon 依赖；须在 /api/{rest} 兜底与 /{repo} 通配之前）
    app.router.add_get("/api/plugins", hub.api_hub_plugins)
    app.router.add_get("/plugins-assets/{name}/{path:.*}", hub.hub_plugins_assets)
    app.router.add_get("/manifest.json", hub.manifest_route)
    # hub 代服务实例页面：/<repo>/ 与 /<repo>/<path>（放在 /api/* 之后，避免吞路由）
    app.router.add_get("/{repo}/", hub.instance_asset)
    # 实例的可寻址 API 面（须先于 /{repo}/{path} 通配注册）：/<repo>/api/* 桥转发（远端
    # remote_connect 以 http://host:9100/<repo> 为 base 即可连 hub 桥里的实例）、/<repo>/ws 远端消息通道
    app.router.add_route("*", "/{repo}/api/{rest:.*}", hub.api_repo_bridge)
    app.router.add_get("/{repo}/ws", hub.ws_page)
    app.router.add_get("/{repo}/{path:.*}", hub.instance_asset)
    # 其它 /api/*：501 提示（P1 桥接待办）
    app.router.add_get("/api/{rest:.*}", hub.api_fallback)
    app.router.add_post("/api/{rest:.*}", hub.api_fallback)
    return app


def build_hub(port: int = DEFAULT_PORT, host: str = "0.0.0.0", **kw) -> InstanceHub:
    hub = InstanceHub(hub_url=f"ws://127.0.0.1:{port}", port=port, **kw)
    hub.scan()
    return hub


def run_cli(argv: list) -> int:
    """agt hub [--port 9100] [--host 0.0.0.0]——常驻不自动退出（它管子进程生命周期）。"""
    import argparse
    # stdout 行缓冲：[hub] ▶拉起/⏹退出/🔌断连 在 service/管道形态下实时落日志
    # （取证教训 2026-12-11：块缓冲吞掉 hub 全部 print，comfy 实例死因一度无从查起）
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="agt hub", description="实例 Hub（子进程无端口形态管理）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--host", default="0.0.0.0")
    args = ap.parse_args(argv)
    hub = build_hub(port=args.port)
    print(f"🏠 实例 Hub 启动：http://{args.host}:{args.port}/（管理页）  repos 根：{hub.root}")
    print(f"   state：{hub._state_path}   （Ctrl+C 退出；已拉起的实例进程不会自动杀）")
    app = create_app(hub)
    web.run_app(app, host=args.host, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(run_cli(sys.argv[1:]))
