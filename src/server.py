"""server.py —— Agent Web 视图（FastAPI + WebSocket），由 chat.py 内嵌启动。

设计要点（与旧 web.py 的区别）：
  - 不再独立装配 Agent：agent / work_q / mcp_mgr 由 chat.main 经 start_server() 注入，
    与 CLI 共享同一个 Agent、同一个 work_q、同一个事件流 → 天然串行一致，无装配漂移。
  - 按需启停：/web [start] [port] 调 start_server 起后台 uvicorn 线程并监听 0.0.0.0:port；
    /web stop 调 stop_server 释放端口。默认纯 CLI 不占端口。
  - WS 普通文本消息 → 喂进 chat 主循环的 work_q（("user", text)），由主循环跑 agent.run；
    工作流调试 / RAG 建库这类占用 agent 的任务 → 进 work_q 的 ("task", fn)，与聊天同流串行。
    Agent 事件经 on_event=broadcast 推给所有 WS 客户端。
  - broadcast 加守卫：无 WS 客户端（服务未起 / 无连接）时直接 return，纯 CLI 零开销。
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
import socket
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, RedirectResponse

import config
from commands import CommandContext, apply_config, build_default_registry, read_config
from rag import get_rag
from real_tools import WORKSPACE

app = FastAPI(title="Agt Agent WebUI")

# ===== 注入态（start_server 时由 chat.main 填入；服务未起时为 None） =====
_agent = None          # chat.build_agent 装配好的全局 Agent 单例
_work_q = None         # chat 主循环的 work_q（WS 文本 / task 喂入它）
_mcp_mgr = None        # MCPManager（/api/tools 用其 get_tools）
_state = None          # chat 主循环的 state dict（含 busy 标志，供 WS 文本按忙/闲路由）
_workspace = WORKSPACE

# ===== 服务实例 =====
_server = None         # uvicorn.Server
_port = None
_server_thread = None
_server_error = None

# ===== 事件缓冲 + 多客户端广播 =====
_clients: list[dict] = []       # [{ws, queue, target}]  target=该客户端正在交互的 agent_id（默认 _main_）
_event_log: list[tuple[int, dict]] = []
_seq: int = 0
_main_loop = None               # uvicorn 线程的 asyncio loop（broadcast 跨线程推送用）

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_WF_DIR = WORKSPACE / ".agent" / "workflows"


def _inject_node_plugins(html: str) -> str:
    """把节点插件的 .js 注入页面（</body> 前，带 sourceURL 保 devtools 定位）。
    页面无 EdFW（如 debug 页）时先注入最小 shim——仅登记 TYPE_LABEL（画布渲染走各页内置逻辑）。
    注入失败/无插件 → 原样返回（编辑器离线可用性不受影响）。"""
    try:
        from node_plugins import node_js_payload
        payload = node_js_payload()
    except Exception:
        return html
    if not payload:
        return html
    blocks = ['<script>/* 节点插件注入 shim */if(!window.EdFW){window.EdFW={register:function(d){'
              'if(window.TYPE_LABEL&&d&&d.label)TYPE_LABEL[d.type]=d.label;}};}</script>']
    for item in payload:
        blocks.append(f'<script>\n{item["source"]}\n//# sourceURL=nodes/{item["name"]}.js\n</script>')
    return html.replace("</body>", "\n".join(blocks) + "\n</body>", 1)


# 静态 HTML 热更新（2026-09-01·用户报告：改 HTML 后 Ctrl+Shift+R 不生效须 /restart——
# 启动时读进模块级常量的内存快照是根因）：mtime 缓存——文件没变用缓存（stat 零开销），
# 变了重读（transform 一并重跑——节点插件注入也热生效）。此后改 HTML 硬刷新即生效。
_HTML_CACHE: dict = {}

def _serve_html(filename: str, transform=None) -> str:
    try:
        mtime = (_STATIC_DIR / filename).stat().st_mtime_ns
    except OSError:
        mtime = 0
    ent = _HTML_CACHE.get(filename)
    if ent is None or ent["mtime"] != mtime:
        text = (_STATIC_DIR / filename).read_text(encoding="utf-8")
        if transform:
            text = transform(text)
        _HTML_CACHE[filename] = {"mtime": mtime, "text": text}
        return text
    return ent["text"]


def _broadcast(ev: dict):
    """记录事件到日志缓冲 + 按 agent 交互目标分发。
    事件带 agent_id（Agent._emit 自动打标：主=_main_、子 Agent=各自 id）→ 只发给
    target 匹配的客户端（多页签各与不同 Agent 交互时互不串台）；无 agent_id
    （系统级：sessions/workflows/config/wf_debug/命令回显）→ 广播全部。
    无 WS 客户端（服务未起 / 无连接）时直接 return（此前只做一次 O(1) 活跃打点）——
    纯 CLI 模式近乎零开销，且 _main_loop 未就绪时也不会因 call_soon_threadsafe 报错。"""
    aid = str(ev.get("agent_id") or "")
    # 活跃打点（用户提案 2026-11-27：看板「本机 Agent」按近期活跃倒序）——放在「无 WS 客户端即返回」
    # 之前：没开浏览器/纯 CLI 时 Agent 照样在动，打开看板时顺序才正确。
    if aid:
        _reg = getattr(_agent, "registry", None)
        if _reg is not None:
            try:
                _reg.mark_active(aid)
            except Exception:
                pass
    # hub 桥模式出口（p_a5937f79）：实例无 _clients——事件经 sink 上行 hub 注册 WS。
    # 放在「无 WS 客户端即 return」之前：桥模式下这是唯一出口。sink 实现方自保线程安全。
    if _bridge_sink is not None:
        try:
            _bridge_sink(ev)
        except Exception:
            pass
    if not _clients:
        return
    global _seq
    _seq += 1
    _event_log.append((_seq, ev))
    if len(_event_log) > 500:
        _event_log.pop(0)
    loop = _main_loop
    if loop is None:
        return
    # answer 已发 = 对用户而言本轮完成（用户实测 2026-10-03：answer 气泡出来后秒发的
    # "做"被 busy 误判成插话滞留成〔用户中途补充〕）：answer 后的收尾期（wrap_up/turn_end
    # 钩子/落盘，秒级窗口）里跟进的消息应走 work_q 开新轮（worker 串行，收尾完自动消费，
    # 无并发风险）——busy 判定据此放宽（chat.py run 开始时清 answered）。
    if _state is not None and ev.get("type") in ("answer", "wrap_answer") and aid in ("", "_main_"):
        _state["answered"] = True
    for c in _clients:
        if aid and c.get("target", "_main_") != aid:
            # answer 特例：同步工具型子 Agent 的回应需要进主视图的
            # answer 分页——主 Agent 页签（target=_main_）额外放行其它 Agent 的 answer。
            # 审批特例（2026-11-13 用户实锤）：子 Agent 后台跑时弹的 approval_request 卡片
            # 此前只发到该子 Agent 页签——用户停在主视图就永远看不到，600s 超时自动拒。
            # 放行到主视图，卡片标注来源 agent_id，应答经 resolve_tool_approval 的全局
            # 路由表（_APPROVAL_ROUTES）解除，任何页签点都有效。
            if not (aid != "_main_" and ev.get("type") in
                    ("answer", "wrap_answer", "approval_request", "approval_resolved")
                    and c.get("target", "_main_") == "_main_"):
                continue   # Agent 专属事件：只发给与该 Agent 交互的客户端
        try:
            loop.call_soon_threadsafe(c["queue"].put_nowait, ev)
        except Exception:
            pass


# 公开接口别名：chat.build_agent 用它作 Agent.on_event（无 WS 客户端时 no-op，纯 CLI 零开销）
broadcast = _broadcast


# ===== transport 层抽离（实例 Hub 桥模式，p_a5937f79 步骤 4）=====
# _bridge_sink：hub 连接模式（chat.py --hub）注入的传输无关出口——实例不绑 HTTP server，
# _broadcast 的事件除 _clients 外全部经 sink 上行 hub（注册 WS）。HTTP 模式 sink=None 零开销。
# 路由 handler 共用：hub 模式直接复用 _handle_user_input（ws 参数换成捕获 _send 输出的适配器，
# 见 chat.py _BridgeWSAdapter）——同一套处理代码，杜绝双实现漂移。
_bridge_sink = None


def set_bridge_sink(fn):
    """注入/清除桥出口（fn(ev_dict)，可从任意线程调用——实现方需自行线程安全）。"""
    global _bridge_sink
    _bridge_sink = fn


async def _send(ws: WebSocket, obj: dict):
    await ws.send_text(json.dumps(obj, ensure_ascii=False))


def _wf_dir_for(scope: str = "") -> Path:
    """工作流目录（用户提案 2026-09-30·双层目录）：scope='global' → ~/.agt/workflows/（多 repo 共享）；
    否则 repo <cwd>/.agent/workflows/（_WF_DIR）。"""
    if (scope or "").strip().lower() == "global":
        from paths import AGT_DIR
        return Path(AGT_DIR) / "workflows"
    return _WF_DIR


def _safe_wf_path(name: str, scope: str = "") -> Path:
    """解析工作流文件名，防越界。自动补 .json 后缀。scope 决定目录（repo/global）。"""
    safe = Path(name).name
    if safe != name or not safe:
        raise ValueError(f"非法文件名: {name!r}")
    if not safe.endswith(".json"):
        safe = safe + ".json"
    return _wf_dir_for(scope) / safe


# ===================== 静态页 =====================

@app.get("/")
async def index():
    return HTMLResponse(_serve_html("index.html"))


@app.get("/editor")
async def workflow_editor():
    return HTMLResponse(_serve_html("workflow_editor.html", _inject_node_plugins))


@app.get("/wfdebug")
async def workflow_debug():
    """工作流调试页：只读渲染画布 + 流式执行 + 逐节点查看输出。"""
    return HTMLResponse(_serve_html("workflow_debug.html", _inject_node_plugins))


@app.get("/settings")
async def settings_page():
    """设置独立页（2026-11-11 用户提案：设置弹窗信息过载 → 浏览器新页签；
    RAG 文档库并入为其中一个 tab）。五 tab：模型管理/运行时/MCP/其它/RAG。"""
    return HTMLResponse(_serve_html("settings.html"))


@app.get("/rag")
async def rag_page():
    """RAG 文档库管理已并入设置页（/settings#rag）——老入口重定向，防书签断裂。"""
    return RedirectResponse("/settings#rag", status_code=302)


@app.get("/memory")
async def memory_page():
    """长期记忆管理页：查看/编辑/删除三类记忆。"""
    return HTMLResponse(_serve_html("memory.html"))


@app.get("/stats")
async def stats_page():
    """LLM 调用统计页：缓存命中率折线图 + 各模型调用概览表。"""
    return HTMLResponse(_serve_html("stats.html"))


@app.get("/market")
async def market_page():
    """插件市场页：官方精选索引分类列表 + 安装/卸载。"""
    return HTMLResponse(_serve_html("market.html"))


@app.get("/wiki")
async def wiki_viewer_page():
    """Wiki 文档阅读页（wiki-viewer 插件的 UI 宿主）：快捷目录 + Markdown 渲染 + 页内链接跳转。
    数据由插件后端的 POST /api/wiki/tree、/api/wiki/page 提供（只读、路径越界拒绝）。"""
    return HTMLResponse(_serve_html("wiki.html"))


@app.get("/icons/{name}")
async def serve_icon(name: str):
    """站点图标（favicon / logo）—— 仅允许 static/icons/ 下的文件。"""
    icons_dir = (_STATIC_DIR / "icons").resolve()
    try:
        p = (_STATIC_DIR / "icons" / name).resolve()
        p.relative_to(icons_dir)  # 越界抛 ValueError
    except ValueError:
        return HTMLResponse("not found", status_code=404)
    if not p.is_file():
        return HTMLResponse("not found", status_code=404)
    return FileResponse(p, media_type="image/png")


def _ver_gt(a: str, b: str) -> bool:
    """语义版本比较 a > b（packaging 优先，缺失时按数字段比较：1.2.10 > 1.2.9）。
    绝不用 `!=` 兜底——那会把“已是最新/更高”误报为“有新版本”
    （2026-09-19 实锤：CNB 容器无 packaging → latest(0.29.4) != current(0.29.5) → 误提示“v0.29.4 可用”）。"""
    try:
        from packaging.version import Version as _V
        return _V(str(a)) > _V(str(b))
    except Exception:
        pass
    try:
        def _k(s):
            k = []
            for seg in str(s).split("."):
                d = "".join(ch for ch in seg if ch.isdigit())
                k.append(int(d) if d else 0)
            return k
        ka, kb = _k(a), _k(b)
        n = max(len(ka), len(kb))
        return (ka + [0] * (n - len(ka))) > (kb + [0] * (n - len(kb)))
    except Exception:
        return False


_LATEST_CACHE = {"ts": 0.0, "data": None}


@app.get("/api/latest")
async def api_latest():
    """版本检查（spec s_d53311f8 Step 3；2026-09-19 修）：
    版本源按运行形态分流——pip 形态查 **PyPI JSON API**（与 `pip install -U` 同源、无需 GitHub token）；
    桌面版查 GitHub Releases latest（桌面版从那里下载 zip）。
    24h 缓存 + 3s 超时 + 失败静默（update_available=null——前端不渲染横幅）。
    比较用 _ver_gt（语义版本 >）——**绝不用 != 兜底**：曾把更高版本误报为“有新版本”（容器无 packaging 时）。"""
    import urllib.request
    import time as _t
    import os as _os
    from paths import VERSION as _VER
    if _t.time() - _LATEST_CACHE["ts"] < 86400 and _LATEST_CACHE["data"]:
        return _LATEST_CACHE["data"]
    out = {"current": _VER, "latest": None, "update_available": None,
           "url": "https://github.com/vgp7758/Agt/releases/latest",
           "desktop": bool(_os.environ.get("AGT_DESKTOP", "").strip() in ("1", "true", "yes"))}
    try:
        latest = ""
        if out["desktop"]:
            req = urllib.request.Request(
                "https://api.github.com/repos/vgp7758/Agt/releases/latest",
                headers={"User-Agent": "agt-agent", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=3) as r:
                tag = (json.loads(r.read().decode()) or {}).get("tag_name", "") or ""
            latest = tag.lstrip("vV").strip()
        else:
            req = urllib.request.Request("https://pypi.org/pypi/agt-agent/json",
                                         headers={"User-Agent": "agt-agent"})
            with urllib.request.urlopen(req, timeout=3) as r:
                latest = str(((json.loads(r.read().decode()) or {}).get("info") or {}).get("version", "") or "")
        if latest:
            out["latest"] = latest
            out["update_available"] = _ver_gt(latest, out["current"])
    except Exception:
        pass
    _LATEST_CACHE.update(ts=_t.time(), data=out)
    return out


@app.get("/api/asset")
async def api_asset(path: str = ""):
    """workspace 内资产文件（answer 气泡的图片框/音频控件用：`[!标题](相对路径)` 渲染时 src 指这里）。
    安全约束：相对 workspace 根解析 + resolve 后必须仍在 workspace 内（防路径穿越/任意文件泄露）；
    media_type 按扩展名（图/音/文）；后缀未识别时读文件头 magic bytes 嗅探兜底（用户提案
    2026-09-09——无扩展名/冷门扩展的图片视频也能在新页签被浏览器正确渲染，而非触发下载）。"""
    import mimetypes, re as _re
    # 绝对路径放行（用户实测 2026-10-04：Agent 引用 workspace 外完整路径渲染为"文件不存在"）：
    # 读侧与 read_file/diff_files 的越界读同语义（t1195：读放行、写拦截）——本地 WebUI 场景，
    # 仅限盘上真实存在文件的可读响应，不列目录不写。UNC（\\server\share）同样属绝对路径。
    _is_abs = bool(_re.match(r"^[A-Za-z]:[\\/]", path) or path.startswith("\\\\"))
    base = Path(_workspace).resolve()
    try:
        if _is_abs:
            p = Path(path).resolve()
        else:
            if path.startswith("/") or ".." in path.replace("\\", "/").split("/"):
                return HTMLResponse("not found", status_code=404)
            p = (base / path).resolve()
            p.relative_to(base)   # 越界抛 ValueError
    except (ValueError, OSError):
        return HTMLResponse("not found", status_code=404)
    if not p.is_file():
        return HTMLResponse("not found", status_code=404)
    mt, _ = mimetypes.guess_type(str(p))
    if not mt or mt == "application/octet-stream":   # 后缀未识别/只给出通用流 → 内容嗅探
        try:                                            # （.bin 等"认识但无意义"的后缀同样嗅探）
            with open(p, "rb") as f:
                head = f.read(4096)
            mt = _sniff_kind(head)[2] or "application/octet-stream"
        except OSError:
            mt = "application/octet-stream"
    return FileResponse(p, media_type=mt)


def _sniff_kind(head: bytes) -> tuple:
    """文件头嗅探（用户提案 2026-09-09：后缀未识别时按内容判定渲染方式）。
    返回 (kind, encoding, mime)：kind ∈ image/audio/text/binary；encoding 仅 text 有
    （utf-8/utf-8-sig/gbk）；mime 为浏览器可直接渲染的类型（text 与 binary 无益时给空）。"""
    if head.startswith(b"\x89PNG"):
        return "image", "", "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image", "", "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image", "", "image/gif"
    if head.startswith(b"BM") and len(head) > 6:
        return "image", "", "image/bmp"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image", "", "image/webp"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio", "", "audio/wav"
    if head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio", "", "audio/mpeg"
    if head.startswith(b"OggS"):
        return "audio", "", "audio/ogg"
    if head.startswith(b"fLaC"):
        return "audio", "", "audio/flac"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "binary", "", "video/x-msvideo"
    if head[4:8] == b"ftyp":
        return "binary", "", "video/mp4"
    if head.startswith(b"\x1aE\xdf\xa3"):
        return "binary", "", "video/x-matroska"
    # 文本：BOM → 编码
    if head.startswith(b"\xef\xbb\xbf"):
        return "text", "utf-8-sig", ""
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "text", "utf-16", ""
    sample = head[:4096]
    if not sample:
        return "text", "utf-8", ""   # 空文件当文本
    if b"\x00" in sample:
        return "binary", "", ""
    ctrl = sum(1 for b in sample if b < 9 or (13 < b < 32))
    if ctrl / len(sample) > 0.1:
        return "binary", "", ""
    try:
        sample.decode("utf-8")
        return "text", "utf-8", ""
    except UnicodeDecodeError:
        try:
            sample.decode("gbk")
            return "text", "gbk", ""
        except UnicodeDecodeError:
            return "binary", "", ""


@app.get("/api/file-kind")
async def api_file_kind(path: str = ""):
    """后缀未识别文件的类型嗅探（前端渲染方式判定，用户提案 2026-09-09）：
    {kind: image/audio/text/binary, encoding}。text 带编码（utf-8/gbk/utf-16…）——
    预览抽屉用 TextDecoder 按此解码，避免 gbk 文本乱码。安全约束同 /api/asset。"""
    import re as _re
    # 绝对路径放行（与 /api/asset 同步，2026-10-04）：盘符/UNC → 直接 resolve；
    # 相对路径仍限 workspace 内（防穿越）。
    _is_abs = bool(_re.match(r"^[A-Za-z]:[\\/]", path) or path.startswith("\\\\"))
    base = Path(_workspace).resolve()
    try:
        if _is_abs:
            p = Path(path).resolve()
        else:
            if not path or path.startswith("/") or ".." in path.replace("\\", "/").split("/"):
                return {"error": "bad path"}
            p = (base / path).resolve()
            p.relative_to(base)
    except (ValueError, OSError):
        return {"error": "bad path"}
    if not p.is_file():
        return {"error": "not found"}
    try:
        with open(p, "rb") as f:
            head = f.read(4096)
    except OSError:
        return {"error": "read fail"}
    kind, enc, _ = _sniff_kind(head)
    return {"kind": kind, "encoding": enc}


@app.get("/api/i18n")
async def api_i18n():
    """前端 i18n 双向字典（中文 key → 英文 value；引擎运行时建反向索引，2026-10-04）"""
    p = Path(__file__).parent / "static" / "i18n" / "dict.json"
    if not p.is_file():
        return JSONResponse({}, headers={"Cache-Control": "no-store"})
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")),
                        headers={"Cache-Control": "no-store"})


@app.get("/i18n/engine.js")
async def i18n_engine_js():
    """i18n 共享引擎（各页面 <script src="/i18n/engine.js"> 引入）"""
    p = Path(__file__).parent / "static" / "i18n" / "engine.js"
    if not p.is_file():
        return PlainTextResponse("// engine.js missing", media_type="application/javascript")
    return Response(p.read_text(encoding="utf-8"), media_type="application/javascript",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/hooks")
async def api_hooks():
    """钩子清单 + 开关状态（设置面板「其它」页签，2026-10-04 用户提案）：
    {hooks: [{hook, name, kind, async, enabled, position_off}]}。enabled 与 /hook 命令
    同状态源（repo 级 .agent/hooks_state.json，重启保留）。"""
    if _agent is None:
        return {"hooks": []}
    HOOKS = ("before_turn", "before_tool", "after_tool", "before_answer", "turn_end")
    if getattr(_agent, "_hook_disabled", None) is None:
        try:
            _agent._hook_tasks(HOOKS[0])   # 触发惰性加载（与运行时过滤同源）
        except Exception:
            pass
    d = getattr(_agent, "_hook_disabled", None) or set()
    out = []
    for h in HOOKS:
        try:
            tasks = _agent._hook_tasks(h, _apply_switch=False)
        except Exception:
            tasks = []
        whole_off = f"{h}::*" in d
        for t in tasks:
            out.append({"hook": h, "name": t.get("name"), "kind": t.get("kind"),
                        "async": bool(t.get("async")),
                        "enabled": (not whole_off) and f"{h}::{t.get('name')}" not in d,
                        "position_off": whole_off})
    return {"hooks": out}


@app.post("/api/hooks/toggle")
async def api_hooks_toggle(req: dict):
    """切换钩子开关（唯一写口 _set_hook_switch——内部落盘 .agent/hooks_state.json）"""
    hook = str(req.get("hook") or "")
    name = str(req.get("name") or "")
    on = bool(req.get("on"))
    if not _agent or not hook or not name:
        return {"error": "bad args"}
    _agent._set_hook_switch(hook, name, on)
    return {"ok": True, "hook": hook, "name": name, "on": on}


@app.get("/api/snapshots/setting")
async def api_snap_setting():
    """回溯快照开关读（设置「其它」页签，repo 级 .agent/snapshots_state.json，2026-10-05 用户裁定）"""
    from config import load_enable_snapshots
    try:
        return {"enabled": bool(load_enable_snapshots())}
    except Exception as e:
        return {"enabled": True, "error": str(e)[:200]}


@app.post("/api/snapshots/setting")
async def api_snap_setting_set(req: dict):
    """回溯快照开关写（唯一写口 config.save_enable_snapshots——repo 级落盘）"""
    from config import save_enable_snapshots
    on = bool(req.get("on"))
    try:
        save_enable_snapshots(on)
        return {"ok": True, "enabled": on}
    except Exception as e:
        return {"error": str(e)[:200]}


@app.get("/manifest.json")
async def manifest():
    """PWA manifest。"""
    return FileResponse(_STATIC_DIR / "manifest.json", media_type="application/manifest+json")


# ===================== 工作流编辑器 REST API =====================

@app.get("/api/wf/nodes")
async def api_wf_nodes():
    """节点类型目录（type → 描述）——编辑器画布 hover tooltip / props 面板描述段用。
    来自 real_tools._node_catalog()（核心节点 + node_plugins.catalog_entries 动态聚合的
    插件目录声明——改插件 desc 跟实现走，此处自动跟上）。"""
    try:
        from real_tools import _node_catalog
        return {"nodes": {n["type"]: n["desc"] for n in _node_catalog() if n.get("desc")}}
    except Exception as e:
        return {"nodes": {}, "error": str(e)[:200]}


@app.get("/api/wf/list")
async def api_wf_list():
    """列出所有工作流（名称+状态摘要）。"""
    from workflow import workflows_info
    items = []
    for it in workflows_info(_workspace):
        items.append({"name": it["name"], "tool": it["tool"], "status": it["status"],
                       "detail": it["detail"], "description": it["description"], "coze_url": it["coze_url"],
                       "scope": it.get("scope", "repo")})
    return {"items": items}


@app.get("/api/wf/runs")
async def api_wf_runs():
    """最近工作流运行列表（观测页首页用，倒序摘要）。
    ⚠ 必须注册在 /api/wf/{name} 之前——FastAPI 按注册顺序匹配路径参数，
    否则 GET /api/wf/runs 被 {name} 路由吞掉（"工作流 'runs' 不存在"）。"""
    from workflow import list_wf_runs
    return {"runs": list_wf_runs()}


@app.get("/api/wf/runs/{run_id}")
async def api_wf_run(run_id: str, canvas: str = ""):
    """单次工作流运行的完整轨迹（节点时间线 + 输出预览）。
    ?canvas=1 时附带 run 注册时快照的画布（观测页"在调试页查看"按钮单次拉取）。"""
    from workflow import get_wf_run, get_wf_run_canvas
    r = get_wf_run(run_id)
    if r is None:
        return {"error": f"运行 {run_id} 不存在（可能已被清理，仅保留最近 50 次）"}
    if canvas in ("1", "true"):
        c = get_wf_run_canvas(run_id)
        if c is not None:
            r["canvas"] = c
    return r


@app.get("/api/wf/runs/{run_id}/node/{node_id}")
async def api_wf_run_node(run_id: str, node_id: str):
    """某节点全量输出（text/plain 纯文本页——观测页点击节点打开，浏览器原生渲染无样式）。"""
    from fastapi.responses import PlainTextResponse
    from workflow import get_wf_node_full
    full = get_wf_node_full(run_id, node_id)
    if full is None:
        return PlainTextResponse(f"[不存在] 运行 {run_id} 或节点 {node_id} 未找到（运行仅保留最近 50 次）",
                                 status_code=404)
    if not full:
        return PlainTextResponse(f"[无全文] 节点 {node_id} 未记录全量输出（执行中 / 全量预算耗尽只存预览）")
    return PlainTextResponse(full, media_type="text/plain; charset=utf-8")


@app.get("/api/plugins")
async def api_plugins():
    """插件清单（前端注入器消费）：发现目录内全部插件 + 启用态 + frontend.js 入口 URL。
    前端 index.html 启动时 fetch 本端点，为每个启用的 frontend.js 注 <script>。"""
    import plugins as _plugins
    return {"plugins": _plugins.plugins_view(_workspace)}


@app.get("/api/marketplace")
async def api_marketplace(type: str = ""):
    """市场清单（市场页消费）：索引 30+ 条 + installed/available 运行时态。
    ?type=workflow 过滤某类（workflow/agent_decl/plugin/skill/tool）。"""
    from fastapi.concurrency import run_in_threadpool
    from market import load_index, marketplace_items
    items = await run_in_threadpool(marketplace_items, _workspace)
    if type:
        items = [x for x in items if x.get("type") == type]
    idx = load_index()
    return {"updated": idx.get("updated", ""),
            "total": len(items), "installed_count": sum(1 for x in items if x.get("installed")),
            "local_count": sum(1 for x in items if x.get("local")),
            "items": items}


@app.post("/api/marketplace/install")
async def api_marketplace_install(request: Request):
    """安装市场条目：{name, force?, scope?} → {ok, message}。scope="repo"（默认）落工作区
    （工作流走 /download 同通道）；scope="global" 落用户级全局层 ~/.agt/<dir>/（仅限
    workflow/skill/plugin）。安装后已装态下次 GET /api/marketplace 即见。"""
    from fastapi.concurrency import run_in_threadpool
    from market import install
    try:
        body = await request.json()
    except Exception as e:
        return {"ok": False, "error": f"请求体不是合法 JSON：{e}"}
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "缺少 name"}
    force = bool(body.get("force"))
    scope = str(body.get("scope") or "repo").strip().lower()   # repo（默认）| global
    msg = await run_in_threadpool(
        lambda: install(name, force=force, workspace=_workspace, scope=scope))
    # 失败文案（[未找到]/[缺失]/[不支持]/[参数]）→ ok=false，前端红 toast 展示 message
    ok = not msg.startswith(("[未找到]", "[缺失]", "[不支持]", "[参数]"))
    return {"ok": ok, "name": name, "message": msg} if ok else {"ok": False, "error": msg}


@app.post("/api/marketplace/uninstall")
async def api_marketplace_uninstall(request: Request):
    """卸载市场条目：{name, scope?} → {ok, message}。scope 省略=卸 installed_scope
    实际存在的层（both 两层都卸）；"repo"/"global" 只卸指定层。"""
    from fastapi.concurrency import run_in_threadpool
    from market import uninstall
    try:
        body = await request.json()
    except Exception as e:
        return {"ok": False, "error": f"请求体不是合法 JSON：{e}"}
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "缺少 name"}
    scope = str(body.get("scope") or "").strip().lower() or None
    msg = await run_in_threadpool(lambda: uninstall(name, workspace=_workspace, scope=scope))
    ok = not msg.startswith(("[未找到]", "[参数]"))
    return {"ok": ok, "name": name, "message": msg} if ok else {"ok": False, "error": msg}


@app.post("/api/marketplace/move")
async def api_marketplace_move(request: Request):
    """已装插件层间转移：{name, to, force?} → {ok, message}。to="global"（repo → 全局
    AGT_DIR/plugins，默认）/"repo"（全局 → .agent/plugins）。目标层同名且非 force →
    conflict=true（前端二次确认后带 force 重发）。成功后热重载插件（_agent 在场时），
    reload 摘要首行以 "🔁 " 附进 message；reload 异常不回滚转移（文件已就位，附警告仍算 ok）。"""
    from fastapi.concurrency import run_in_threadpool
    from market import move_plugin
    try:
        body = await request.json()
    except Exception as e:
        return {"ok": False, "error": f"请求体不是合法 JSON：{e}"}
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "缺少 name"}
    to = str(body.get("to") or "global").strip().lower()
    force = bool(body.get("force"))
    msg = await run_in_threadpool(
        lambda: move_plugin(name, workspace=_workspace, to=to, force=force))
    # 转移特有失败面比 install/uninstall 多 [已存在]（冲突）与 [失败]（中断，源保持原样）
    fail_prefixes = ("[未找到]", "[缺失]", "[不支持]", "[参数]", "[已存在]", "[失败]")
    if msg.startswith(fail_prefixes):
        return {"ok": False, "error": msg, "conflict": msg.startswith("[已存在]")}
    if _agent is not None:
        import plugins as _plugins
        try:
            summary = await run_in_threadpool(_plugins.reload_plugins, _agent, _workspace)
            note = "🔁 " + ((summary.splitlines() or [""])[0])
        except Exception as e:
            note = f"⚠️ 热重载失败（下次启动生效）：{type(e).__name__}: {e}"
    else:
        note = "  生效：重启或 /reload plugins"
    return {"ok": True, "name": name, "message": f"{msg}\n{note}"}


@app.get("/plugins-assets/{name}/{file_path:path}")
async def plugins_assets(name: str, file_path: str):
    """插件静态资产（frontend.js 及包内文件）。安全：resolve 后必须仍在该插件目录内
    （防 ../ 穿越）；no-cache（改 frontend.js 刷新页面即生效）。"""
    import plugins as _plugins
    from fastapi.responses import FileResponse
    target = _plugins.plugin_asset(_workspace, name, file_path)
    if target is None:
        return PlainTextResponse(f"[不存在] 插件 {name} 无资产 {file_path}", status_code=404)
    mime = "application/javascript" if target.suffix == ".js" else (
        "text/css" if target.suffix == ".css" else "application/octet-stream")
    return FileResponse(str(target), media_type=mime,
                        headers={"Cache-Control": "no-cache"})


def _infer_tool_group(name: str) -> str:
    """工具名 → 模块分组（前缀推断；build_agent 标注优先）。"""
    if name.startswith("wf_"):
        return "工作流"
    if name.startswith(("cs_", "py_")):
        return "LSP"
    return "其它"


@app.get("/api/tools")
async def api_tools():
    """返回 agent 已注册的全部工具（按模块分组），供工作流编辑器生成工具节点。
    每个含 name/display/group/description/params/outputs。group 来自 build_agent 标注或前缀推断。"""
    from real_tools import infer_tool_outputs
    if _agent is None:
        return {"tools": []}
    groups_map = getattr(_agent, "tool_groups", {})
    out, seen = [], set()
    for t in _agent.tools:
        if t.name in seen:
            continue
        seen.add(t.name)
        s = t.schema["function"]
        name = s["name"]   # 提前（params 的 enum 判断要用，否则首轮 NameError/串到上个工具名）
        props = s.get("parameters", {}).get("properties", {}) or {}
        # schema 无 type（如 pass_through 的 Any 参数）→ "any"：类型不确定的标记，
        # 编辑器据此不锁死该字段的类型编辑（用户可改成 object 逐字段连线组装）
        params = []
        for pn, ps in props.items():
            pm = {"name": pn, "type": (ps.get("type") if isinstance(ps, dict) else None) or "any"}
            # 参数级描述透传（param_descriptions 注入 schema 的那批）——
            # WebUI 工具表单把它渲染成输入框 placeholder（用户提案：参数说不清光靠名字）
            if isinstance(ps, dict) and ps.get("description"):
                pm["desc"] = ps["description"]
            # enum 透传（通用）：工具 schema 自带 enum 的参数（如 agent_prompt.name 的子 Agent 名单、
            # agent_prompt.caller、llm_call.model）——编辑器检测 enum 渲染下拉控件 + LLM 调用时的合法值约束
            if isinstance(ps, dict) and isinstance(ps.get("enum"), list) and ps["enum"]:
                pm["enum"] = ps["enum"]
            # llm_call 的 model 参数：API 侧附加（场景组 + models.json 的 provider 列表 + 空=跟随）
            # ——schema 不自带（llm_call 在 LIGHT_TOOLS 构造时 enum 无法静态声明），保持原有路径。
            # p_ea32ad4f：场景名在前（消费点可填策略组），同名冲突引擎侧场景优先
            if name == "llm_call" and pn == "model":
                _scen = sorted(config.load_scenarios().keys())
                pm["enum"] = [""] + [s for s in _scen if s != "default"] + sorted(config.MODELS.keys())
            params.append(pm)
        outputs = getattr(t, "user_outputs", None) or infer_tool_outputs(t)
        if name.startswith("__mcp__"):
            server = getattr(t, "server", "") or ""
            orig = getattr(t, "orig_name", "") or name
            group = f"MCP · {server}" if server else "MCP"
            display = f"{server}.{orig}" if server else orig
        else:
            group = groups_map.get(name) or _infer_tool_group(name)
            display = name
        out.append({"name": name, "display": display, "group": group,
                    "description": s.get("description", ""), "params": params, "outputs": outputs,
                    "required": s.get("parameters", {}).get("required", []) or []})
    return {"tools": out, "schema": True}   # schema=True 告诉前端带完整参数信息


@app.get("/api/wf/{name}")
async def api_wf_get(name: str, scope: str = ""):
    """获取单个工作流画布 JSON + meta。优先 .json，否则 .xml（转 JSON）。
    scope='global' 读全局 ~/.agt/workflows/（用户提案 2026-09-30：编辑器可编辑全局工作流）；
    scope 留空 → repo 优先、未命中降级全局（返回体带 scope 标注实际来源层）。"""
    import json as _j
    import xml.etree.ElementTree as ET
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", Path(name).name).strip("_") or "workflow"
    layers = ([(scope.strip().lower(), _wf_dir_for(scope))] if scope.strip()
              else [("repo", _WF_DIR), ("global", _wf_dir_for("global"))])
    for _sc, _d in layers:
        jf = _d / f"{safe}.json"
        xf = _d / f"{safe}.xml"
        if jf.exists():
            canvas = _j.loads(jf.read_text(encoding="utf-8"))
            meta = {}
            mp = jf.with_name(jf.name + ".meta")
            if mp.exists():
                try:
                    meta = _j.loads(mp.read_text(encoding="utf-8")) or {}
                except Exception:
                    meta = {}
            meta.setdefault("name", safe)
            return {"name": safe, "canvas": canvas, "meta": meta, "format": "json", "scope": _sc}
        if xf.exists():
            from workflow_xml import xml_to_canvas, WorkflowXmlError
            try:
                xml_text = xf.read_text(encoding="utf-8")
                root = ET.fromstring(xml_text)
                meta = {"name": root.get("name") or safe,
                        "description": root.get("description", ""),
                        "coze_url": root.get("coze_url", ""),
                        "enabled": root.get("enabled", "true") != "false"}
                if root.get("auto"):
                    meta["auto"] = root.get("auto") == "true"
                if root.get("auto_param"):
                    meta["auto_param"] = root.get("auto_param")
                if root.get("hook"):
                    meta["hook"] = root.get("hook")
                meta["hidden"] = root.get("hidden", "true") != "false"
                if root.get("async") is not None:
                    meta["async"] = root.get("async") == "true"
                if root.get("recap") is not None:
                    meta["recap"] = root.get("recap") == "true"
                xmp = xf.with_name(xf.name + ".meta")
                if xmp.exists():
                    try:
                        meta = {**meta, **(_j.loads(xmp.read_text(encoding="utf-8")) or {})}
                    except Exception:
                        pass
                canvas = xml_to_canvas(xml_text)
            except (WorkflowXmlError, ET.ParseError) as e:
                return {"error": f"XML 解析失败：{e}"}
            meta.setdefault("name", safe)
            return {"name": safe, "canvas": canvas, "meta": meta, "format": "xml", "scope": _sc}
    return {"error": f"工作流 {name!r} 不存在"}


@app.put("/api/wf/{name}")
async def api_wf_save(name: str, request: Request):
    """保存工作流画布 + meta。format='xml' 转 XML；否则 Coze JSON + .meta。
    body.scope：'global' → 写 ~/.agt/workflows/（多 repo 共享）；默认 'repo'（用户提案 2026-09-30）。"""
    import json as _j
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    canvas = body.get("canvas") or {}
    meta = body.get("meta") or {}
    fmt = (body.get("format") or "json").lower()
    scope = (body.get("scope") or "repo").strip().lower()
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", name).strip("_") or "workflow"
    meta.setdefault("name", safe)
    meta.pop("seed_scope", None)   # 编辑器保存产物不带播种标记（层位置即事实；标记只属于随包源文件）
    d = _wf_dir_for(scope)
    d.mkdir(parents=True, exist_ok=True)
    if fmt == "xml":
        from workflow_xml import canvas_to_xml
        xf = d / f"{safe}.xml"
        # 钩子根属性保底：编辑器 UI 已不管理 hook/async/recap/enabled（钩子挂载统一走 /agents 声明面），
        # 保存请求缺这些字段时从磁盘现有 XML 根属性合并——防编辑器每次保存逐步丢光
        # （实际发生过：22 个 XML 里只剩 2 个还带 hook 标志，播种面新装机钩子全死）
        try:
            _old_head = xf.read_text(encoding="utf-8")[:900]
            for _k in ("hook", "async", "recap", "enabled"):
                if _k not in meta:
                    _mm = re.search(rf'\b{_k}="([^"]*)"', _old_head)
                    if _mm and _mm.group(1):
                        meta[_k] = _mm.group(1)
        except OSError:
            pass
        try:
            xf.write_text(canvas_to_xml(canvas, meta), encoding="utf-8")
        except Exception as e:
            return {"error": f"转 XML 失败：{type(e).__name__}: {e}"}
        for old in (d / f"{safe}.json", d / f"{safe}.json.meta", d / f"{safe}.xml.meta"):
            if old.exists():
                try:
                    old.unlink()
                except OSError:
                    pass
        saved_name = safe
    else:
        jf = d / f"{safe}.json"
        mp = jf.with_name(jf.name + ".meta")
        jf.write_text(_j.dumps(canvas, ensure_ascii=False, indent=2), encoding="utf-8")
        mp.write_text(_j.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        xo = d / f"{safe}.xml"
        if xo.exists():
            try:
                xo.unlink()
            except OSError:
                pass
        saved_name = safe
    if _agent is not None:
        try:
            from workflow import refresh_workflow_tools
            refresh_workflow_tools(_agent.tools, _workspace, _agent)
        except Exception:
            pass
    # ── 跨层保存语义（用户裁定 2026-10-01）──
    stem = safe[:-5] if safe.endswith(".json") else (safe[:-4] if safe.endswith(".xml") else safe)
    note = ""
    if scope == "global":
        # repo→global：移动语义——写完全局后删 repo 层同名（.xml/.json/.meta），防旧副本遮蔽全局
        removed = []
        for suf in (".xml", ".json"):
            for f in (stem + suf, stem + suf + ".meta"):
                p = _WF_DIR / f
                if p.exists():
                    try:
                        p.unlink()
                        removed.append(f)
                    except OSError:
                        pass
        if removed:
            note = "已保存到 🌐全局 并移除本地副本（repo→global 移动）"
    else:
        # global→repo：变体语义——本地存一份（全局原件不动；repo 同名覆盖生效）
        if any((_wf_dir_for("global") / (stem + suf)).exists() for suf in (".xml", ".json")):
            note = "已在本地保存变体（🌐全局原件不动）"
    return {"ok": True, "name": saved_name, "format": fmt, "scope": scope, "note": note}


@app.post("/api/wf/create")
async def api_wf_create(request: Request):
    """创建新工作流。请求体: {name, scope?}（scope='global' → ~/.agt/workflows/）。"""
    import json as _j
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    wname = (body.get("name") or "").strip()
    if not wname:
        return {"error": "name 不能为空"}
    scope = (body.get("scope") or "repo").strip().lower()
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", wname).strip("_") or "new_workflow"
    d = _wf_dir_for(scope)
    jf = d / f"{safe}.json"
    mp = jf.with_name(jf.name + ".meta")
    d.mkdir(parents=True, exist_ok=True)
    default_canvas = {"nodes": [
        {"id": "100001", "type": "1", "data": {"outputs": [], "trigger_parameters": []}},
        {"id": "900001", "type": "2", "data": {"inputs": {"terminatePlan": "returnVariables", "inputParameters": []}}}
    ], "edges": [], "versions": {}}
    default_meta = {"name": safe, "description": "", "enabled": True, "coze_url": ""}
    jf.write_text(_j.dumps(default_canvas, ensure_ascii=False, indent=2), encoding="utf-8")
    mp.write_text(_j.dumps(default_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "name": safe, "scope": scope}


@app.delete("/api/wf/{name}")
async def api_wf_delete(name: str, scope: str = ""):
    """删除工作流（.json/.xml 及其 .meta 全清；scope='global' 删全局层）。
    ⚠ 此前用 _safe_wf_path（只认 .json）→ XML 工作流永远删不掉（用户实测 2026-09-30）。"""
    safe = Path(name).name
    if safe != name or not safe:
        return {"error": f"非法文件名: {name!r}"}
    stem = safe[:-5] if safe.endswith((".json", ".xml")) else safe
    d = _wf_dir_for(scope)
    killed = []
    for f in (f"{stem}.json", f"{stem}.json.meta", f"{stem}.xml", f"{stem}.xml.meta"):
        p = d / f
        if p.exists():
            try:
                p.unlink()
                killed.append(f)
            except OSError:
                pass
    if not killed:
        return {"error": f"工作流 {name!r} 不存在"}
    return {"ok": True, "deleted": killed}


# ===================== 模型配置 API ===================== 

@app.get("/api/config")
async def api_config_get(scope: str = "auto"):
    """运行时设置读取（设置独立页 settings.html 用，2026-11-11 与 ws get_config 等价的 HTTP 版）。
    scope=auto 返回运行时生效值；local/global 返回该份文件原始视图（配置来源切换）。"""
    _scope = (scope or "auto").strip()
    if _scope in ("local", "global"):
        return {"scope": _scope,
                "models": config.read_models_scoped(_scope),
                "settings": config.read_settings_scoped(_scope),
                "active": {"models": config.active_scope("models.json"),
                           "settings": config.active_scope("settings.json")}}
    if _agent is None:
        return {"error": "实例尚未就绪（_agent 为空）——刷新重试"}
    return {"values": read_config(_agent),
            "active": {"models": config.active_scope("models.json"),
                       "settings": config.active_scope("settings.json")}}


@app.post("/api/config")
async def api_config_set(request: Request):
    """运行时设置保存（ws set_config 等价的 HTTP 版）。body: {values, scope}。
    写生效份走现状通道（合并写+热应用）；写非生效份 scoped 落盘不热应用。"""
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    values = body.get("values") or {}
    _scope = (body.get("scope") or "auto").strip()
    if _scope in ("local", "global"):
        _act = config.active_scope("settings.json")
        note = ""
        if _scope == _act:
            _scen = values.pop("scenarios", None)
            if isinstance(_scen, dict):
                config.save_scenarios(_scen, _scope)
            _m = config.load_runtime_settings(); _m.update(values); config.save_runtime_settings(_m)
            lines = apply_config(_agent, values) if _agent is not None else ["（实例未就绪，仅落盘）"]
        else:
            _scen = values.pop("scenarios", None)
            if isinstance(_scen, dict):
                config.save_scenarios(_scen, _scope)
            _rs = config.save_settings_scoped(values, _scope)
            lines = []
            note = (f"💾 已写 {_rs.get('path')}\n"
                    f"ℹ️ 非生效份（当前生效：{'📦 本地' if _act == 'local' else '🌐 全局'}）——存档备用，不热应用")
        return {"ok": True, "text": ("\n".join(lines) + "\n" + note).strip()}
    # 场景表随运行时一次提交（2026-11-11 合并保存：此前场景/运行时两个按钮各走各的
    # 链路，scope 下写不同文件互相覆盖——用户实锤；现统一为单按钮单链路）
    _scen = values.pop("scenarios", None)
    if isinstance(_scen, dict):
        config.save_scenarios(_scen, "auto")
        if _agent is not None:
            try:
                from commands import _invalidate_scenario_caches
                _invalidate_scenario_caches(_agent)
            except Exception:
                pass
    _m = config.load_runtime_settings(); _m.update(values); config.save_runtime_settings(_m)
    lines = apply_config(_agent, values) if _agent is not None else ["（实例未就绪，仅落盘）"]
    if _scen is not None:
        lines = ["✅ 场景表已保存（即时生效）"] + lines
    return {"ok": True, "text": "\n".join(lines) or "（无更改）"}


@app.get("/api/models")
async def api_models(scope: str = "auto"):
    """返回模型列表+默认模型名。scope=local/global 显式读某一份（UI 全局/本地切换，用户裁定 2026-08-31）。
    preset（spec s_d4241d58）：随包预设条目（下拉框开箱可选 + onboarding 引导）。用户条目按
    base_url+model 命中预设时该条目标 configured（provider 组内直接可选，"已配置"组不重复显示）；
    未命中的选中走 /api/models/onboard 落地。"""
    if scope in ("local", "global"):
        d = config.read_models_scoped(scope)
        return {"models": d["models"], "default": d["default"], "exists": d["exists"],
                "path": d["path"], "scope": scope,
                "active": config.active_scope("models.json"),
                "preset": config.preset_models_view()}
    return {"models": config.MODELS, "default": config.DEFAULT_MODEL,
            "active": config.active_scope("models.json"),
            "preset": config.preset_models_view()}


@app.get("/api/model-list")
async def api_model_list():
    """返回模型名→显示名映射（不含敏感信息），供工作流编辑器/agents 编辑页选模型用。
    p_ea32ad4f 附带 scenarios：{场景名: {desc, chain}}——前端 model 下拉做双组
    （optgroup 场景组在前，向后兼容手配卡片）。"""
    return {"models": {name: p.get("display", name) for name, p in config.MODELS.items()},
            "default": config.DEFAULT_MODEL,
            "scenarios": {k: {"desc": v.get("desc", ""), "chain": v.get("chain", [])}
                          for k, v in config.load_scenarios().items()}}


@app.get("/api/scenarios")
async def api_scenarios_get(scope: str = "auto"):
    """调用场景策略表（p_ea32ad4f 设置页管理区）：场景表 + 各场景有效链（无效卡片过滤后）+ 卡片名清单。
    scope（2026-11-11）：auto=生效份 / local/global=指定份（设置页 scope 切换时场景区跟随同链路）。
    scenarios 只含用户显式配置过的场景（load_scenarios seed=False，2026-11-14 用户裁定）；
    factory 给出内置场景名+描述供「添加场景」弹框选择（魔法字符串→可点选项）。
    valid 覆盖显式表 ∪ 内置名全集（2026-11-14）：未配置的内置场景也给出其将拿到的链
    （default 唯一兜底语义的 API 侧可见形态——未配置名=default 链，设置页按名字取、多出的键无影响）。"""
    scen = config.load_scenarios((scope or "auto").strip() or "auto", seed=False)
    fac = config.factory_scenarios()
    valid = {k: config.resolve_scenario(k) for k in scen}
    valid.update({k: config.resolve_scenario(k) for k in fac if k not in scen})
    return {"scenarios": scen,
            "factory": fac,
            "valid": valid,
            "models": list(config.MODELS.keys()),
            "default": config.DEFAULT_MODEL}


@app.put("/api/scenarios")
async def api_scenarios_save(request: Request):
    """保存调用场景策略表（整表覆盖；default 自动保底）。保存即热生效：
    清各 Agent 的 per-scenario client 缓存 + 工作流三件套的场景缓存（commands._invalidate_scenario_caches）。"""
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    scen = body.get("scenarios")
    if not isinstance(scen, dict):
        return {"error": "scenarios 需为对象 {名: {desc, chain}}"}
    _scope = (body.get("scope") or "auto").strip() or "auto"
    # 非生效份：scoped 落盘不热应用（与 /api/models、/api/config 的 scope 语义一致）
    _act = config.active_scope("settings.json")
    config.save_scenarios(scen, _scope)
    cleared = []
    if _scope in ("auto", _act):
        if _agent is not None:
            try:
                from commands import _invalidate_scenario_caches
                cleared = _invalidate_scenario_caches(_agent)
            except Exception:
                pass
    return {"ok": True, "scenarios": config.load_scenarios(_scope, seed=False), "cleared": cleared}


def _hotapply_models():
    """模型配置保存后的实例层热应用（PUT /api/models、onboard、add-one 三端点共用）。
    - 当前模型仍在 → 同名 profile 重应用（token/model id 刷新，不动链）+ session 窗口副本同步；
    - 当前模型不存在（**从零到一首卡** 2026-11-17 用户实锤 / 卡片被删）→ 接入 DEFAULT_MODEL
      （走 Agent.switch_model 完整路径：链重建 + on_switch 钩子投影/窗口/档位建档统一处理）——
      此前三端点只在 `cur in MODELS` 时重应用，新机器加第一张卡后 cur 为空 → 跳过热应用 →
      主 llm 仍是空 profile，调用报"回退链不可用…尚未配置任何模型"，须重启才生效。
    - utility 通道重建。返回 adopted（首卡接入的模型名）或 None。"""
    if _agent is None:
        return None
    adopted = None
    try:
        cur = _agent.llm.model_name
        if cur in config.MODELS:
            _agent.llm._apply_profile(config.get_profile(cur))
            # session 窗口副本同步（switch_model/_cmd_reload 同款）：窗口随新 profile 生效，
            # 折叠计划/detail_base 不再按旧窗口算
            try:
                _agent.session.max_effective_context_window = getattr(
                    _agent.llm, "max_effective_context_window", None)
                _agent.session.fold_target_ratio = getattr(_agent.llm, "fold_target_ratio", None)
                _agent.session.profile_detail_step = getattr(_agent.llm, "profile_detail_step", None)
                _agent.session.invalidate_detail_base()
            except Exception:
                pass
        else:
            tgt = config.DEFAULT_MODEL
            if tgt and tgt in config.MODELS:
                _agent.switch_model(tgt, _user_initiated=True)
                adopted = tgt
        _agent._utility_llm = None
        _agent.retrieval_llm = _agent.utility_client()
    except Exception:
        pass
    return adopted


@app.put("/api/models")
async def api_models_save(request: Request):
    """保存模型配置。body.scope=local/global 写指定份；写非生效份只落盘不热应用（存档备用），
    写生效份（或未指定 scope）走现状通道（save_user_models + reload + 实例层热应用）。"""
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    models = body.get("models") or {}
    default = body.get("default") or ""
    _scope = (body.get("scope") or "auto").strip()
    if _scope in ("local", "global") and _scope != config.active_scope("models.json"):
        # 非生效份：scoped 落盘（不 reload、不热应用——当前进程仍跑生效份）
        r = config.save_models_scoped(models, default, _scope)
        return {"ok": True, "path": r["path"], "scope": _scope, "reloaded": False,
                "note": f"已写非生效份（当前生效：{config.active_scope('models.json')}）——存档备用，不热应用"}
    config.save_user_models(models, default)
    # 实例层热应用（含从零到一首卡接入）：详见 _hotapply_models
    adopted = _hotapply_models()
    return {"ok": True, "default": config.DEFAULT_MODEL, "adopted": adopted}


@app.post("/api/models/onboard")
async def api_models_onboard(request: Request):
    """预设条目 onboarding 落地（spec s_d4241d58 + 2026-09-05 级联扩展）：预设 provider 参数 + 用户 token
    → 完整条目写入 models.json（写生效份 + reload + 实例层热应用）→ 前端刷新下拉即可切换。
    级联（用户提案 2026-09-05）：同 provider 其它未配置预设条目用同一 key 一并落地——
    聚合网关（如 flatkey）一把 key 全家桶，配一个不再逐个弹 key 窗口。
    body: {name: 预设模型名, api_keys: "key1,key2"（逗号分隔多 key）}，返回 cascade=落地条目清单"""
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    name = (body.get("name") or "").strip()
    keys_raw = (body.get("api_keys") or "").strip()
    if not name or not keys_raw:
        return {"error": "缺少 name 或 api_keys"}
    pe = config.preset_entry(name)
    if not pe:
        return {"error": f"预设条目 '{name}' 不存在"}
    if pe.get("configured"):
        return {"error": f"'{name}' 已配置（条目「{pe.get('config_name')}」）——下拉框直接选择即可，参数在设置页编辑"}
    toks = [t.strip() for t in keys_raw.replace("，", ",").split(",") if t.strip()]
    if not toks:
        return {"error": "api_keys 无有效条目"}
    provider = pe.get("provider", "")
    models = dict(config.MODELS)
    added = []
    for mname, mpe in config.preset_models_view().items():
        if mpe.get("provider") != provider or mpe.get("configured"):
            continue
        if mname != name and not mpe.get("starred"):
            continue   # 级联只落 starred 精选；当前选中的必落（2026-09-05 收藏维度）
        entry = {"base_url": mpe.get("base_url", ""),
                 "api_token": toks[0] if len(toks) == 1 else toks,
                 "model": mpe.get("model", ""),
                 "thinking": bool(mpe.get("thinking", False))}
        if mpe.get("vision"):
            entry["vision"] = True
        if mpe.get("model_desc"):
            entry["desc"] = mpe.get("model_desc")
        models[mname] = entry
        added.append(mname)
    if not added:
        return {"error": "该 provider 无可落地的预设条目"}
    config.save_user_models(models, config.DEFAULT_MODEL)
    # 实例层热应用（含从零到一首卡接入——_hotapply_models）：与 PUT /api/models 同款
    _hotapply_models()
    return {"ok": True, "name": name, "reload": True, "cascade": added}
@app.post("/api/models/add-one")
async def api_models_add_one(request: Request):
    """搜索摘选一键落地（2026-09-05）：body {name}——把某个 preset 模型加入 models.json。
    优先复用同 provider 已配置条目的 key（聚合网关一把 key 通用）；无同 provider key 时
    返回 need_key=true + register_url 让前端走 onboarding 补 key。"""
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    name = (body.get("name") or "").strip()
    if not name:
        return {"error": "缺少 name"}
    view = config.preset_models_view()
    pe = view.get(name)
    if not pe:
        return {"error": f"预设条目 '{name}' 不存在"}
    if pe.get("configured"):
        return {"error": f"'{name}' 已配置（条目「{pe.get('config_name')}」）"}
    provider = pe.get("provider", "")
    # 复用同 provider 已配置条目的 key（首个命中；支持单 key / 多 key 数组 / 逗号分隔串）
    toks = None
    for mname, mpe in view.items():
        if mpe.get("provider") != provider or not mpe.get("configured"):
            continue
        src = config.MODELS.get(mpe.get("config_name", "")) or {}
        tok = src.get("api_token")
        if isinstance(tok, list) and tok:
            toks = list(tok)
        elif isinstance(tok, str) and tok.strip():
            toks = [t.strip() for t in tok.split(",") if t.strip()]
        if toks:
            break
    if not toks:
        return {"ok": False, "need_key": True, "name": name, "provider": provider,
                "register_url": pe.get("register_url", "")}
    key_from = mname   # 复用 key 的来源条目（toast 展示"从哪把 key 带过来"）
    entry = {"base_url": pe.get("base_url", ""),
             "api_token": toks[0] if len(toks) == 1 else toks,
             "model": pe.get("model", ""),
             "thinking": bool(pe.get("thinking", False))}
    if pe.get("vision"):
        entry["vision"] = True
    if pe.get("model_desc"):
        entry["desc"] = pe.get("model_desc")
    models = dict(config.MODELS)
    models[name] = entry
    config.save_user_models(models, config.DEFAULT_MODEL)
    # 实例层热应用（含从零到一首卡接入——_hotapply_models）：与 PUT /api/models 同款
    _hotapply_models()
    return {"ok": True, "name": name, "reload": True, "key_from": key_from}


# ===================== MCP 配置 API =====================

def _mcp_cfg_path(scope: str):
    """MCP 配置路径（scope=repo|global，2026-09-18·用户提案：设置页可编辑全局份）。
    repo → workspace/.mcp.json；global → ~/.agt/mcp.json（AGT_HOME 语义）。"""
    if (scope or "").strip().lower() == "global":
        import os as _os
        home = _os.environ.get("AGT_HOME", "").strip()
        from pathlib import Path as _P
        base = _P(home) if home else _P.home() / ".agt"
        return base / "mcp.json"
    return _workspace / ".mcp.json"


@app.get("/api/mcp")
async def api_mcp_get(scope: str = "repo"):
    """读取 MCP 配置。scope=repo（默认）→ workspace/.mcp.json；global → ~/.agt/mcp.json。"""
    p = _mcp_cfg_path(scope)
    if not p.exists():
        return {"mcpServers": {}}
    try:
        import json as _j
        return _j.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"mcpServers": {}}


@app.get("/api/mcp/status")
async def api_mcp_status():
    """MCP server 状态概览（night_tasks #3）：配置的 server × 连接态 × 工具清单。
    数据源：两级配置（repo .mcp.json ∪ 全局 mcp.json）∪ agent.mcp_mgr.sessions
    （已连接会话——含动态注入不在配置里的）。"""
    import json as _j
    configured = {}
    for p in (_workspace / ".mcp.json", _mcp_cfg_path("global")):
        if p.exists():
            try:
                configured.update(_j.loads(p.read_text(encoding="utf-8")).get("mcpServers", {}))
            except Exception:
                pass
    mgr = getattr(_agent, "mcp_mgr", None) if _agent is not None else None
    sessions = getattr(mgr, "sessions", {}) or {}
    def _tnames(sess):
        # 兼容两种形态（2026-09-02·tool_count=0 修复）：mcp SDK 的 Tool 对象（.name 属性——
        # sessions[name]["tools"] 存的就是它）与 dict（{"name": ...}）
        try:
            out = []
            for t in (sess.get("tools") or []):
                n = t.get("name") if isinstance(t, dict) else getattr(t, "name", "")
                if n:
                    out.append(str(n))
            return out
        except Exception:
            return []
    out = {}
    for name, c in configured.items():
        sess = sessions.get(name)
        tools = _tnames(sess) if sess else []
        out[name] = {"connected": bool(sess), "tool_count": len(tools), "tools": tools[:60],
                     "command": c.get("command", ""), "args": c.get("args", []),
                     "transport": "stdio"}
    for name, sess in sessions.items():   # 已连接但不在配置（动态注入）
        if name not in out:
            tools = _tnames(sess)
            out[name] = {"connected": True, "tool_count": len(tools), "tools": tools[:60],
                         "command": "", "args": [], "transport": "stdio(dynamic)"}
    return {"servers": out}


@app.put("/api/mcp")
async def api_mcp_save(request: Request, scope: str = "repo"):
    """保存 MCP 配置。scope=repo（默认）→ workspace/.mcp.json；global → ~/.agt/mcp.json。
    保存后热重载两级全量（2026-09-18·与 /reload_mcp 无参语义一致——原来只重连 repo 份，
    保存全局份后 zai/scnet 等不生效）。"""
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    p = _mcp_cfg_path(scope)
    import json as _j
    p.write_text(_j.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    # 热重载：断开全部 → 按两级配置重连（repo 先、global 后——同名后连覆盖，与启动一致）
    if _mcp_mgr:
        try:
            for name in list(_mcp_mgr.sessions.keys()):
                _mcp_mgr.sessions.pop(name, None)
            _mcp_mgr.connect_from_config(str(_workspace / ".mcp.json"))
            _mcp_mgr.connect_from_config(str(_mcp_cfg_path("global")))
            return {"ok": True, "reloaded": True, "scope": scope,
                    "servers": list(_mcp_mgr.sessions.keys())}
        except Exception as e:
            return {"ok": True, "reloaded": False, "error": f"热重载失败: {e}"}
    return {"ok": True}


@app.post("/api/tool/exec")
async def api_tool_exec(request: Request):
    """跨实例工具直执行（server_id 路由的远程侧）：{name, arguments} → 本地工具箱执行 → {ok, result}。
    异步壳 + run_in_threadpool（工具执行可能长：run_python 等，不占事件循环）。
    不进 agent.run/不碰 session（纯"手"，与 WS 消息驱动的"脑"互补）；
    file_version 乐观锁 / py_auto_diag 等钩子在工具执行路径上自然生效。
    信任模型与 /api/status 一致（局域网；WS 本就能驱动任意行为，无增量风险）。"""
    from fastapi.concurrency import run_in_threadpool
    if _agent is None:
        return {"ok": False, "error": "Agent 未就绪（服务未注入或未启动）"}
    try:
        body = await request.json()
    except Exception as e:
        return {"ok": False, "error": f"请求体不是合法 JSON：{e}"}
    name = str(body.get("name") or "").strip()
    args = body.get("arguments") or {}
    if not isinstance(args, dict):
        return {"ok": False, "error": f"arguments 须为对象（dict），收到 {type(args).__name__}"}
    if not name:
        return {"ok": False, "error": "缺少 name（要执行的工具名）"}
    if name not in _agent.tools:
        return {"ok": False, "error": f"未知工具 '{name}'（本实例工具箱共 {len(list(_agent.tools))} 个）"}
    # remote 调用方回执（2026-11-17 用户报障修复）：调用方在 body.callback 带来自己的
    # url+token——本端工具超时转后台时把该地址写进 bg owner（线程局部，随执行线程），
    # 完成回执按外部注入协议 POST 回调用方 /api/callback（进调用方 inbox），不再误投本端 agent。
    _cb = body.get("callback")
    _cb_owner = None
    if isinstance(_cb, dict) and _cb.get("url") and _cb.get("token"):
        _cb_owner = ("remote_cb", str(_cb["url"]).rstrip("/"), str(_cb["token"]),
                     str(_cb.get("caller") or "remote"))

    def _exec():
        if _cb_owner is not None:
            from real_tools import set_bg_owner
            set_bg_owner(_cb_owner)
        try:
            return _agent.tools.call(name, args)
        finally:
            if _cb_owner is not None:
                try:
                    from real_tools import set_bg_owner as _sbo
                    _sbo(None)
                except Exception:
                    pass

    try:
        result = await run_in_threadpool(_exec)
        return {"ok": True, "result": str(result)}
    except Exception as e:
        return {"ok": False, "error": f"工具 {name} 执行失败：{type(e).__name__}: {e}"}


@app.post("/api/branch")
async def api_branch(request: Request):
    """气泡分支按钮（用户提案 2026-10-08）：从指定轮创建记忆分支。
    body: {"name": 分支名, "turn": 轮号}——/branch 命令走 work_q 串行执行（与运行中轮互斥，
    set_session 不能与 run 并发），完成后 _sync 广播 session_history + sessions（前端自动刷新）。"""
    try:
        d = await request.json()
    except Exception:
        d = {}
    name = str(d.get("name") or "").strip()
    if not name or _agent is None or _work_q is None:
        return {"ok": False, "error": "缺少 name 或服务未就绪"}
    turn = d.get("turn")
    anchor = str(d.get("anchor") or "").strip()
    # 锚校准（用户实锤 2026-11-06·20048 分支错位）：气泡轮号（前端 t.turn 口径）与
    # /branch 的"events 里第 N 个 turn_end"口径可能漂移（events 坏行被 _read_events 跳过、
    # history 组装跳中断轮等都会造成系统性偏移）。前端把该轮 answer 前 60 字一并送来——
    # 此处以内容锚定：answer 前缀匹配到的 turn_end 序号才是真锚（±∞ 全局找唯一命中；
    # 多命中/无命中则保持原 turn 不强校准）。校准后以列表口径（与 _cmd_branch 同源）传参。
    if anchor and turn:
        try:
            from session import _read_events as _re
            _sd = getattr(_agent.session, "session_dir", None)
            if _sd and (_sd / "events.jsonl").exists():
                _ev = _re(_sd / "events.jsonl")
                _k = _ans = 0
                for _e in _ev:
                    if _e.get("event") == "turn_end":
                        _k += 1
                        _a = str(_e.get("answer") or "").lstrip()
                        if _a and _a.startswith(anchor[:40]):
                            _ans = _ans or _k   # 首命中
                            if _k != _ans:
                                _ans = 0; break   # 多命中（前缀撞车）→ 放弃校准
                if _ans:
                    if _ans != int(turn):
                        _LOG.warning("branch 锚校准：turn %s → %s（answer 锚 '%s…'）",
                                     turn, _ans, anchor[:24])
                    turn = _ans
        except Exception as _e:
            _LOG.warning("branch 锚校准失败（保持原 turn %s）: %s", turn, _e)
    cmd = f"/branch {name}" + (f" {int(turn)}" if turn else "")
    _work_q.put(("user", cmd))          # 串行执行：/branch 里 set_session 不能与运行中的轮并发
    def _sync():
        broadcast_session_state(_agent)
        from session import list_sessions
        _broadcast({"type": "sessions", "names": list_sessions(workspace=_workspace)})
    _work_q.put(("task", _sync))
    return {"ok": True}


@app.post("/api/favorite")
async def api_favorite(request: Request):
    """收藏/取消收藏某轮（用户提案 2026-09-21：常回看的轮可收藏 + 收藏视角专门回看）。
    body: {"turn": 轮号(int), "on": true/false}；持久化到 session 存档 meta.json 的
    extra_state.favorites（数组）——重启/读档随 session 走。"""
    try:
        d = await request.json()
        turn = int(d.get("turn") or 0)
        on = bool(d.get("on"))
        s = _agent.session if _agent else None
        if turn <= 0 or s is None:
            return {"ok": False, "error": "bad turn 或 agent 未就绪"}
        es = dict(getattr(s, "extra_state", None) or {})
        favs = set(es.get("favorites") or [])
        favs.add(turn) if on else favs.discard(turn)
        es["favorites"] = sorted(favs)
        s.extra_state = es
        try:
            s._autosave()   # 异步落盘（daemon 线程，不阻塞）
        except Exception:
            pass
        return {"ok": True, "favorites": es["favorites"]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/hold")
async def api_hold(request: Request):
    """挂起/恢复 react（/hold 的 WebUI 通道；用户提案 2026-09-21）。
    body: {"on": true/false, "target": "agent_id"}——on 挂起（react 下一步前暂停），off 放行。
    target（2026-10-07 用户问诊补齐）：缺省=主 Agent；指定子 Agent 的 agent_id 则作用于它。"""
    try:
        d = await request.json()
        on = bool(d.get("on"))
        if _agent is None:
            return {"ok": False, "error": "agent 未就绪"}
        _ta = _target_agent({"target": d.get("target")}, _agent)
        r = _ta.set_hold(on)
        return {"ok": True, "hold": r["hold"], "target": d.get("target") or "_main_"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/status")
async def api_status(request: Request):
    """实例运行时状态快照（POST，供跨实例/外部诊断用）。
    返回：agent 就绪/模型/工具数/session 名/turns 数/busy/work_q 深度/inbox 深度/
    registry 团队列表（agent_id/name/role/model/status/recap/caller_id）/
    后台任务列表/服务端口/MCP servers/钩子工作流状态。
    无 Agent 时返回 ready=False。"""
    if _agent is None:
        return {"ready": False, "error": "Agent 未就绪（服务未注入或未启动）"}

    agent = _agent
    # —— 基本态 ——
    st = {
        "ready": True,
        "model": agent.llm.model_name,
        "model_id": agent.llm.model,
        "tools_count": len(list(agent.tools)),
        "session_name": agent.session.name or "(未命名)",
        "session_turns": len(agent.session.turns),
        "current_turn_active": agent.session._current is not None,
        "busy": bool(_state and _state.get("busy")),
        "work_q_size": _work_q.qsize() if _work_q is not None else -1,
        "inbox_size": len(agent.inbox) if hasattr(agent, "inbox") else -1,
        "pending_messages": len(getattr(agent, "pending_messages", [])),
        "active_target": getattr(agent, "_active_target", "_main_"),
        "ws_clients": [{"target": c.get("target", "_main_")} for c in _clients],   # 各 WS 客户端的交互目标
        "hold": bool(getattr(agent, "_hold", False)),
        "utility_model": getattr(agent, "utility_model", ""),
        "server": server_status(),
    }

    # —— registry 团队 ——
    reg = getattr(agent, "registry", None)
    if reg:
        team = []
        with reg._lock:
            for e in reg._agents.values():
                team.append({
                    "agent_id": e.agent_id,
                    "name": e.name,
                    "role": e.role,
                    "model": e.model,
                    "status": e.status,
                    "caller_id": e.caller_id,
                    "recap": (e.recap or "")[:80],
                    "has_agent": e.agent is not None,
                    # 没收标记（p_c0eebb19 步 5，2026-11-27）：看板/诊断可见——工具已被收回
                    "revoked": bool(getattr(e.agent, "_revoked", False)),
                })
        st["registry"] = team
    else:
        st["registry"] = []

    # —— 实例级 recap（远端团队看板展示，用户提案 2026-09-30）：registry _main_ 的最新
    # recap（recap_gen turn_end 维护）；兜底最近归档轮的 recap ——
    _rec = ""
    if reg:
        with reg._lock:
            for e in reg._agents.values():
                if e.agent_id in ("_main_", "main"):
                    _rec = (e.recap or "")[:200]
                    break
    if not _rec and getattr(agent.session, "turns", None):
        _rec = (getattr(agent.session.turns[-1], "recap", "") or "")[:200]
    st["recap"] = _rec

    # —— 后台任务 ——
    bt = getattr(agent, "background_tasks", {})
    st["background_tasks"] = [
        {"id": aid, "name": t.get("name", ""), "status": t.get("status", "?"),
         "started_at": t.get("started_at"), "finished_at": t.get("finished_at"),
         "result_preview": str(t.get("result", ""))[:80]}
        for aid, t in bt.items()
    ]

    # —— MCP servers ——
    if _mcp_mgr:
        st["mcp_servers"] = [
            {"name": name, "tools_count": len(info.get("tools", []))}
            for name, info in _mcp_mgr.sessions.items()
        ]
    else:
        st["mcp_servers"] = []

    # —— 钩子工作流 ——
    try:
        from workflow import get_hook_workflows
        from real_tools import WORKSPACE as _ws
        hooks = []
        for hook_pos in ("before_turn", "after_tool", "before_answer", "turn_end"):
            for hw in get_hook_workflows(_ws, hook_pos):
                m = hw.get("meta") or {}
                hooks.append({
                    "name": hw.get("name", ""),
                    "hook": hook_pos,
                    "enabled": m.get("enabled", True),
                    "async": m.get("async", False),
                    "hidden": m.get("hidden", True),
                })
        st["hooks"] = hooks
    except Exception:
        st["hooks"] = []

    return st


@app.post("/api/remote/add")
def api_remote_add(body: dict):
    """团队看板手动添加远程实例（用户提案 2026-09-14）：复用 remote_tools.connect——
    探测 /api/status 成功才注册（与 remote_connect 工具同一条链，持久化同样落盘）。
    server_id 可空（自动生成：本地 url→agt-{端口}，远程→agt-{host}-{端口}）。"""
    import remote_tools as _rt
    try:
        msg = _rt.connect(str(body.get("server_id") or "").strip(),
                          str(body.get("url") or "").strip())
    except Exception as e:
        return {"ok": False, "msg": f"{type(e).__name__}: {e}"}
    return {"ok": msg.startswith("✅"), "msg": msg}


@app.post("/api/callback")
async def api_callback(request: Request):
    """外部回调注入（容器 monitor → 内网穿透 → 本机；2026-09-14·SCNet ComfyUI 批量生产场景）。

    两种形态：
    1) JSON 消息：{"token":…, "type":"message", "text":…, "source":…}
       → agent.push_message(text, source, wake=True)——唤醒 Agent 一轮（inbox 持久化）
    2) 文件推送：raw body = 文件字节，query ?token=…&type=file&filename=xxx.mp4
       → 落盘 WORKSPACE/scnet_inbox/{ts}_{filename}，并 push 一条通知消息

    鉴权：settings.json 的 callback_token（cpolar 等隧道暴露公网，无 token 一律拒绝）。
    token/type/filename 读取优先级：**header（X-Cb-Token/X-Cb-Type/X-Cb-Filename）> query > body**
    ——cpolar 等隧道会丢弃 query string（2026-09-14 实测），故 header 为主通道。
    """
    import json as _json
    import os as _os
    import time as _t
    try:
        # 配置路径走 config 解析（2026-09-19 修：原来硬编码 ~/.agt/settings.json——AGT_HOME 非默认
        # 的环境（如 CNB 容器 AGT_HOME=/workspace/.agent-data/agt）下读不到 → 所有回调被拒）
        from config import load_runtime_settings
        _want = str(load_runtime_settings().get("callback_token") or "")
    except Exception:
        try:
            _cfg = _json.load(open(_os.path.expanduser("~/.agt/settings.json"), encoding="utf-8"))
            _want = str(_cfg.get("callback_token") or "")
        except Exception:
            _want = ""
    q = request.query_params
    h = request.headers
    token = str(h.get("x-cb-token") or q.get("token") or "")
    if not _want:
        return {"ok": False, "error": "未配置 callback_token（settings.json）——为安全考虑拒绝所有回调"}
    if token != _want:
        return {"ok": False, "error": "token 校验失败"}
    if _agent is None:
        return {"ok": False, "error": "Agent 未就绪"}

    cb_type = str(h.get("x-cb-type") or q.get("type") or "message")
    if cb_type == "file":
        raw_name = h.get("x-cb-filename") or q.get("filename") or "file.bin"
        filename = _t.strftime("%H%M%S") + "_" + _os.path.basename(str(raw_name))
        from real_tools import WORKSPACE as _ws
        dst_dir = _ws / "scnet_inbox"
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / filename
        body = await request.body()
        dst.write_bytes(body)
        _agent.push_message(f"📥〔外部回调·文件〕scnet_inbox/{filename}（{len(body)/1e6:.2f} MB）",
                            source="callback:file")
        return {"ok": True, "saved": str(dst), "size": len(body)}

    # 默认：JSON 消息
    try:
        body = await request.json()
    except Exception as e:
        return {"ok": False, "error": f"请求体不是合法 JSON：{e}"}
    text = str(body.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "缺少 text"}
    src = str(body.get("source") or "callback")
    _agent.push_message(text, source=src)
    return {"ok": True, "queued": True, "inbox_size": len(_agent.inbox)}


@app.post("/api/remote/remove")
def api_remote_remove(body: dict):
    """团队看板手动移除远程实例（用户提案 2026-09-14）：remote_tools.disconnect——
    断开 + 从持久化配置删除。"""
    import remote_tools as _rt
    sid = str(body.get("server_id") or "").strip()
    try:
        msg = _rt.disconnect(sid)
    except Exception as e:
        return {"ok": False, "msg": f"{type(e).__name__}: {e}"}
    return {"ok": msg.startswith("✅"), "msg": msg}


@app.get("/api/interactions")
def api_interactions(limit: int = 500):
    """互动历史回填（dashboard 拉取，只读；spec s_95425415 Step10）：读共享 toollog.jsonl
    尾部 N 条，过滤 remote_*/notify/prompt 调用 → [{ts,from,to,to_kind,text}]。
    toollog 行无时间戳 → ts=0（dashboard 侧恒最先给齐、UI 标「更早」）。
    旧版实例无此端点 → dashboard 侧 404 静默降级，语义兼容。"""
    from pathlib import Path as _P
    import json as _j
    items: list = []
    self_name = ""
    try:
        if _agent is None:
            return {"ok": True, "items": [], "self": ""}
        sess = getattr(_agent, "session", None)
        self_name = str(getattr(sess, "name", "") or "")
        path = getattr(getattr(sess, "toollog", None), "_path", None)
        if path is None:
            return {"ok": True, "items": [], "self": self_name}
        path = _P(path)
        if not path.exists():
            return {"ok": True, "items": [], "self": self_name}
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        n = max(1, min(int(limit or 500), 2000))
        for ln in lines[-n:]:
            ln = ln.strip()
            if not ln:
                continue
            try:
                e = _j.loads(ln)
            except Exception:
                continue
            name = str(e.get("name") or "")
            if name not in ("remote_message", "remote_ask", "remote_call_tool",
                            "agent_notify", "agent_prompt"):
                continue
            args = e.get("arguments") or {}
            to = (args.get("remote_instance_id") or args.get("target_id")
                  or args.get("name") or "")
            text = (args.get("message") or args.get("question")
                    or args.get("prompt") or "")
            if not text and name == "remote_call_tool":
                text = (f"{args.get('name', '')} "
                        f"{_j.dumps(args.get('arguments') or {}, ensure_ascii=False)}")
            items.append({"ts": 0, "from": self_name, "to": str(to)[:120],
                          "to_kind": name, "text": str(text)[:2000]})
        return {"ok": True, "items": items, "self": self_name}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "items": items, "self": self_name}


@app.get("/api/dash")
async def api_dash():
    """WebUI 看板数据（团队 + 后台）：右侧抽屉的两个看板一次拿全——
    team: 主+子 Agent（registry，含 recap/状态/专属页 url）+ remote 实例（REMOTE_SERVERS）；
    services: 后台服务快照（ServiceManager.snapshot：pid/运行态/时长/command/logs tail）；
    schedules: 定时/到点任务快照（Scheduler.snapshot：interval/at、下次触发、message/tool）。
    schedule 与 service 是独立管理器（service=长进程有日志可展开；schedule=定时器无日志，
    只有触发时间线）——前端 svcPanel 里分两组展示。
    bg_tasks: run_python/run_shell 超时转后台的一次性任务（real_tools._bg_tasks，2026-09-06 用户
    提案并入看板）：bg_id/工具名/运行态/rc/时长/输出行数/尾部输出——运行中排前、组内新的在前。
    无 Agent 时返回空结构（服务未接入时前端显示空态）。"""
    out = {"team": [], "remotes": [], "services": [], "schedules": [], "bg_tasks": [],
           "fav_services": [],   # main.yml services 收藏名单（看板⭐态，2026-10-06）
           "fav_entries": [],    # 收藏完整条目（2026-11-06：服务不在跑时的管理区数据源）
           "projects": [],       # 项目组（.agent/projects.json 真源，p_2d4f784f 2026-11-19）
           "now": time.time()}   # 服务端当前时刻（前端算「最近活跃 N 前」——不受浏览器时钟偏差影响）
    if _agent is None:
        return out
    agent = _agent
    # —— 本地 Agent 团队（registry：主 + 子）——
    reg = getattr(agent, "registry", None)
    if reg:
        with reg._lock:
            for e in reg._agents.values():
                _k = "a:" + e.agent_id
                _rc = (e.recap or e.task or "")[:200]
                try:
                    agent.recap_observe(_k, _rc)   # 观察→变化标脏（用户提案 2026-09-30）
                    _re = (agent._recap_seen or {}).get(_k) or {}
                except Exception:
                    _re = {}
                out["team"].append({
                    "agent_id": e.agent_id,
                    "name": e.name,
                    "role": e.role,
                    "model": e.model,
                    "status": e.status,
                    "caller_id": e.caller_id,
                    "recap": _rc,
                    "recap_dirty": bool(_re.get("dirty")),
                    "recap_prev": (_re.get("seen") or "")[:120],
                    "url": "" if e.agent_id in ("_main_", "main") else f"/agents/{e.agent_id}",
                    "last_active": float(getattr(e, "last_active", 0.0) or 0.0),   # 最近活跃（看板倒序键，2026-11-27）
                })
    # —— 远程 agt 实例（remote_tools.REMOTE_SERVERS 内存态）——
    try:
        import remote_tools as _rt
        with _rt._LOCK:
            for sid, it in list(_rt.REMOTE_SERVERS.items()):
                out["remotes"].append({
                    "server_id": sid,
                    "url": it.get("url", ""),
                    "status": it.get("status", "?"),
                    "tools_count": it.get("tools_count", "?"),
                    "session_name": it.get("session_name", ""),
                    "model": it.get("model", ""),
                    "recap": it.get("recap", ""),   # 实例级 recap（远端看板展示，2026-09-30）
                    "recap_dirty": bool(((agent._recap_seen or {}).get("r:" + sid) or {}).get("dirty")),
                    "recap_prev": (((agent._recap_seen or {}).get("r:" + sid) or {}).get("seen") or "")[:120],
                    "checked_at": it.get("checked_at"),
                })
        # 远端观察→变化标脏（用户提案 2026-09-30）
        for _it in out["remotes"]:
            try:
                agent.recap_observe("r:" + _it["server_id"], _it.get("recap") or "")
            except Exception:
                pass
        # 惰性补探（用户提案 2026-09-30）：在线实例 >90s 未探测 → 后台补一次刷新 recap/状态
        # （/api/dash 3s 轮询，不能每次都同步探测；单飞标志防堆积——补完下一轮自然带上新值）
        try:
            import time as _tt, threading as _th
            _now = _tt.time()
            _stale = [s for s, it in _rt.REMOTE_SERVERS.items()
                      if it.get("status") == "online" and _now - (it.get("checked_at") or 0) > 90]
            if _stale and not getattr(api_dash, "_probing", False):
                api_dash._probing = True

                def _bg_probe():
                    try:
                        for s in _stale:
                            info = _rt.probe_server(_rt.REMOTE_SERVERS[s].get("url", ""))
                            if info:
                                with _rt._LOCK:
                                    if s in _rt.REMOTE_SERVERS:
                                        _rt.REMOTE_SERVERS[s].update(info)
                    finally:
                        api_dash._probing = False
                _th.Thread(target=_bg_probe, daemon=True).start()
        except Exception:
            pass
    except Exception:
        pass
    # —— 项目组（p_2d4f784f 2026-11-19：.agent/projects.json 真源 + 成员忙闲惰性探测）——
    # 数据由 create_project（项目工具组）落盘；这里只读+探测：
    #   remote 成员 → POST /api/status 拿 busy/session_turns；local 成员 → registry entry.status=="running"。
    # 探测带 20s 结果缓存（前端 3s 轮询，remote 探测有网络开销，不能每次 dash 都打）；
    # 探测失败/超时 busy=null（前端渲染 ❔，不假设）。
    try:
        import json as _pjson, time as _ptime, urllib.request as _pureq
        _ppf = Path(".agent/projects.json")
        if _ppf.exists():
            _pdata = _pjson.loads(_ppf.read_text(encoding="utf-8")) or {}
            _pnow = _ptime.time()
            _pcache = getattr(api_dash, "_proj_probe", None)
            if _pcache is None:
                _pcache = api_dash._proj_probe = {}

            def _proj_probe_member(m):
                key = (m.get("id"), m.get("kind"))
                hit = _pcache.get(key)
                if hit and _pnow - hit[0] < 20:
                    return hit[1]
                busy, turns = None, None
                try:
                    if m.get("kind") == "remote":
                        _req = _pureq.Request(str(m.get("url") or "").rstrip("/") + "/api/status",
                                              data=b"{}", method="POST",
                                              headers={"Content-Type": "application/json"})
                        _st = _pjson.loads(_pureq.urlopen(_req, timeout=2).read().decode("utf-8"))
                        if _st.get("ready"):
                            busy, turns = bool(_st.get("busy")), _st.get("session_turns")
                    else:
                        _reg = getattr(agent, "registry", None)
                        _e = _reg.lookup(m.get("id")) if _reg else None
                        if _e is not None:
                            busy = (getattr(_e, "status", "") == "running")
                except Exception:
                    pass
                _pcache[key] = (_pnow, {"busy": busy, "turns": turns})
                return _pcache[key][1]

            for _prj in (_pdata.get("projects") or []):
                _pf = Path(str(_prj.get("okr_file") or ""))
                try:
                    _pmtime = _pf.stat().st_mtime if _pf.exists() else 0
                except Exception:
                    _pmtime = 0
                out["projects"].append({
                    "id": _prj.get("id"), "name": _prj.get("name"), "desc": _prj.get("desc", ""),
                    "schedule": _prj.get("schedule", ""), "created_at": _prj.get("created_at"),
                    "okr_file": _prj.get("okr_file"), "okr_mtime": _pmtime,
                    "members": [{"id": m.get("id"), "kind": m.get("kind"), **_proj_probe_member(m)}
                                for m in (_prj.get("members") or [])],
                })
    except Exception:
        pass
    # —— 后台服务（ServiceManager 结构化快照）——
    svc = getattr(agent, "services", None)
    if svc is not None:
        try:
            out["services"] = svc.snapshot(tail=150) or []
        except Exception:
            out["services"] = []
    # —— 定时/到点任务（Scheduler 快照；与 service 同属 Agent 后台 producer）——
    sch = getattr(agent, "scheduler", None)
    if sch is not None:
        try:
            out["schedules"] = sch.snapshot() or []
        except Exception:
            out["schedules"] = []
    # —— 收藏服务（session 存档 services.json；用户裁定 2026-10-23 从 main.yml 迁出——
    #     收藏跟 session 走，main.yml services 段回归纯声明依赖）——
    # 2026-11-06 用户实锤补全：只回名字列表时，服务不在跑（重启未拉起/已退出）看板没有
    # 收藏条目的渲染入口 → 无法取消收藏/改参数。补 fav_entries 完整条目（command/cwd
    # 等），前端独立渲染「已收藏」区（🗑 取消收藏=纯删 json 不碰进程零通知；▶ 用完整
    # 参数走 start_service 工具启动；✏ 表单回填编辑）
    try:
        import json as _json
        _sd = getattr(_agent.session, "session_dir", None)
        _sf = Path(_sd) / "services.json" if _sd else None
        if _sf and _sf.exists():
            _items = [it for it in (_json.loads(_sf.read_text(encoding="utf-8")) or [])
                      if isinstance(it, dict) and it.get("name")]
            out["fav_services"] = [str(it.get("name")) for it in _items]
            out["fav_entries"] = [{"name": str(it.get("name")),
                                   "command": str(it.get("command") or ""),
                                   "cwd": str(it.get("cwd") or "")} for it in _items]
    except Exception:
        pass
    # —— 后台任务（run_python/run_shell 超时转后台，real_tools._bg_tasks；2026-09-06 并入看板）——
    try:
        import time as _t
        from real_tools import _bg_tasks as _bgt
        for bid, t in list(_bgt.items()):
            started = t.get("started_at") or 0
            done = bool(t.get("finished"))
            out["bg_tasks"].append({
                "bg_id": bid,
                "tool": t.get("name", "?"),
                "origin": str(t.get("origin") or "")[:4000],   # 原始 code/command（hover tooltip 用，用户提案 2026-11-12）
                "finished": done,
                "rc": t.get("returncode"),
                "started_at": started,
                # 运行中=至今时长；已结束=总时长（finished_at 缺失时退化为至今）
                "elapsed": int((t.get("finished_at") or _t.time()) - started),
                "lines": len(t.get("output") or []),
                "tail": "".join((t.get("output") or [])[-15:])[-1500:],
            })
        out["bg_tasks"].sort(key=lambda x: (x["finished"], -(x["started_at"] or 0)))
    except Exception:
        pass
    return out


# —— 打开文件夹已插件化（2026-10-15 用户提案）：POST /api/open-workspace 退役，
#    由随包播种插件 open-folder 提供（POST /api/open-folder/open，逻辑同款）——
# —— WebIDE 已插件化（2026-10-15 用户提案）：POST /api/ide/open 与 _webide_prefetch/_ide_payload 退役，
#    由随包播种插件 webide 提供（POST /api/webide/open，逻辑同款搬迁；图标走 /plugins-assets/webide/vscode.png）——


@app.get("/wf/monitor")
async def wf_monitor_page(run: str = ""):
    """工作流运行观测页：?run=<run_id> 实时轮询单次运行节点轨迹；无参=最近运行列表。"""
    return HTMLResponse(_serve_html("wf_monitor.html"))



@app.get("/api/stats")
async def api_stats(scope: str = "current"):
    """LLM 调用统计·原始流水（按 ts 升序），前端按选中的调用序号窗口本地聚合。scope=current/all。
    records 每条：{ts, model(provider名), resp_model(回包实际模型), outcome, elapsed,
                  cached(归一化缓存命中tokens), prompt, tokens, completer, err}。
    端点 = model/resp_model（resp_model 空或与 model 同则不拼），由前端计算。"""
    from llm_call_log import cached_tokens_of, load_all_calls
    from session import _repo_sessions_dir
    if _agent is None:
        return {"scope": scope, "calls": 0, "records": []}
    if scope == "all":
        records = load_all_calls(_repo_sessions_dir(_workspace))
    else:
        records = _agent.session.llm_calls.all_records()
    recs = []
    for r in records or []:
        u = r.get("usage") or {}
        err_raw = r.get("error") or ""
        recs.append({
            "ts": r.get("ts") or 0,
            "model": r.get("model") or "?",
            "resp_model": (r.get("resp_model") or "").strip(),
            "scene": r.get("scene") or "",   # 调用时机（react/hook:before_turn/recap/debug/completer；老记录空）
            "turn": r.get("turn"),           # react 调用的轮号（对上 projections/t{N} 文件名；老记录 None）
            "step": r.get("step"),           # react 调用的步号（对上 projections/_s{M}）
            "proj": r.get("proj") or None,   # 投影分布（[{n,tok,pct}]——agent 记录侧附入；/stats tooltip 渲染）
            "outcome": r.get("outcome") or "",
            "elapsed": r.get("elapsed") or 0,
            "cached": cached_tokens_of(r),
            "prompt": u.get("prompt_tokens") or 0,
            "completion": u.get("completion_tokens") or 0,
            # reasoning 子项（归一化后 GLM/DeepSeek 都在 completion_tokens_details.reasoning_tokens；
            # 思考模型的"思考占产出的比例"观测用——completion 的一部分，不与上面重复计数）
            "reasoning": (u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0,
            "tokens": u.get("total_tokens")
                     or ((u.get("prompt_tokens") or 0) + (u.get("completion_tokens") or 0)),
            "completer": bool(r.get("completer")),
            "err": (err_raw.split(":")[0][:32] if err_raw else ""),
        })
    recs.sort(key=lambda x: x["ts"])
    return {"scope": scope, "calls": len(recs), "records": recs}


# ===================== RAG 文档库 API =====================

@app.get("/api/rag/config")
async def api_rag_config():
    """返回当前 RAG 配置（repo 字段 merge 全局 embed）。额外返回 global_embed_keys 供 UI 标注；
    vector_hub_port 供「本地向量栈服务端口」表单回显（settings.json，缺省 8097）。"""
    result = dict(config.load_rag_config(_workspace))
    result["_global_embed_keys"] = list(config._GLOBAL_EMBED_KEYS)
    try:
        from paths import AGT_DIR
        _sp = AGT_DIR / "settings.json"
        _raw = None
        if _sp.exists():
            _raw = (json.loads(_sp.read_text(encoding="utf-8")) or {}).get("vector_hub_port")
        result["vector_hub_port"] = int(_raw) if _raw is not None else 8097
    except Exception:
        result["vector_hub_port"] = 8097
    return result


@app.put("/api/rag/config")
async def api_rag_config_save(request: Request):
    """保存 RAG 配置并热重建实例（复用 chat.init_rag，保持两端一致）。
    vector_hub_port 不属 rag.json——从 body 摘出走现有 settings 链路写 settings.json
    （用户设计 2026-11-24：本地向量栈服务端口，0=禁用 hub）。"""
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    if not isinstance(body, dict):
        return {"error": "配置需为对象"}
    _hub = body.pop("vector_hub_port", None)
    if _hub is not None:
        try:
            config.save_settings_scoped({"vector_hub_port": max(0, int(_hub))}, "auto")
        except Exception:
            pass   # 端口写失败不阻塞 RAG 配置保存
    config.save_rag_config(_workspace, body)
    import chat as chatmod
    chatmod.init_rag(_workspace)
    return {"ok": True}


@app.get("/api/rag/stats")
async def api_rag_stats():
    inst = get_rag()
    if inst is None:
        return {"ready": False, "total_docs": 0, "dim": 0}
    return inst.stats()


@app.get("/api/rag/query")
async def api_rag_query(q: str = "", top_k: int = 5):
    """页内查询测试。"""
    inst = get_rag()
    if inst is None or inst.index.ntotal == 0:
        return {"results": [], "error": "索引未建立，请先建库"}
    try:
        hits = inst.query(q, top_k=top_k)
    except Exception as e:
        return {"results": [], "error": f"{type(e).__name__}: {e}"}
    return {"results": hits}


# ===================== 长期记忆 API =====================

def _get_ltm():
    """获取当前 Agent 的 LongTermMemory 实例。"""
    if _agent is None:
        return None
    return getattr(_agent, "ltm", None)


@app.get("/api/memory/list")
async def api_memory_list(type: str = "", q: str = ""):
    """列出记忆（可按类型+关键词过滤）。"""
    ltm = _get_ltm()
    if ltm is None:
        return {"items": [], "error": "Agent 未就绪"}
    t = type.strip() or None
    items = ltm.list(type_=t, query=q.strip() or None)
    return {"items": items}


@app.get("/api/memory/{memory_id}")
async def api_memory_get(memory_id: str):
    """获取单条记忆详情。"""
    ltm = _get_ltm()
    if ltm is None:
        return {"error": "Agent 未就绪"}
    rec = ltm.get(memory_id)
    if rec is None:
        return {"error": f"未找到 id={memory_id}"}
    return rec


@app.post("/api/memory")
async def api_memory_add(request: Request):
    """新增记忆。"""
    ltm = _get_ltm()
    if ltm is None:
        return {"error": "Agent 未就绪"}
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    try:
        tags = [t.strip() for t in (body.get("tags") or "").split(",") if t.strip()]
        res = ltm.add(body.get("type", "semantic"), body.get("title", ""),
                      body.get("content", ""), tags)
        return {"ok": True, **res}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


@app.put("/api/memory/{memory_id}")
async def api_memory_update(memory_id: str, request: Request):
    """更新记忆（title/content/tags 至少传一个）。"""
    ltm = _get_ltm()
    if ltm is None:
        return {"error": "Agent 未就绪"}
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    fields = {}
    if body.get("title"):
        fields["title"] = body["title"]
    if body.get("content"):
        fields["content"] = body["content"]
    if "tags" in body:
        fields["tags"] = [t.strip() for t in (body["tags"] or "").split(",") if t.strip()]
    if not fields:
        return {"error": "至少传 title/content/tags 之一"}
    ok = ltm.update(memory_id, **fields)
    return {"ok": ok} if ok else {"error": f"未找到 id={memory_id}"}


@app.delete("/api/memory/{memory_id}")
async def api_memory_delete(memory_id: str):
    """删除记忆。"""
    ltm = _get_ltm()
    if ltm is None:
        return {"error": "Agent 未就绪"}
    ok = ltm.delete(memory_id)
    return {"ok": ok} if ok else {"error": f"未找到 id={memory_id}"}


# ===================== 子 Agent 声明管理 API =====================

@app.get("/agents")
async def agents_page():
    """子 Agent 声明管理页：列表 + 参数编辑（名称/描述/模型/工具/assembly/hooks）。"""
    return HTMLResponse(_serve_html("agents.html"))


@app.get("/agents/{agent_id}")
async def agent_chat_page(agent_id: str):
    """Agent 专属对话页：/agents/<agent_id> 与裸 / 同一页面（index.html 读 URL 初始化交互目标）。
    URL 直接编码目标 Agent——刷新/分享/收藏自动落在对应视图（如 /agents/wiki-updater_3）；
    裸 / 默认主 Agent。与 /agents（无 id，声明管理页）按路径形态区分，互不冲突。"""
    return HTMLResponse(_serve_html("index.html"))


def _agent_safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", Path(name).name).strip("_")


@app.post("/api/sched_upd")
async def api_sched_upd(body: dict):
    """定时任务部分更新（用户提案 2026-10-07）：{name, every_seconds?, at?, deadline?, repeat?, message?}。
    每次触发/下次触发时刻/截止/循环/消息——未提供的字段保持原值。"""
    ag = _agent
    if ag is None:
        return {"ok": False, "error": "Agent 未就绪"}
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "缺少 name"}
    kw = {}
    for k in ("every_seconds", "at", "deadline", "message"):
        if body.get(k) is not None:
            kw[k] = body[k]
    if body.get("repeat") is not None:
        kw["repeat"] = bool(body["repeat"])
    msg = ""
    try:
        msg = ag.scheduler.reschedule(name, **kw)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return {"ok": msg.startswith("✅"), "text": msg}


@app.post("/api/sched_add")
async def api_sched_add(body: dict):
    """手动添加定时任务（抽屉弹窗表单）：{name, every_seconds?, at?, deadline?, repeat?, message?}。"""
    ag = _agent
    if ag is None:
        return {"ok": False, "error": "Agent 未就绪"}
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "缺少 name"}
    at = str(body.get("at") or "").strip()
    msg_text = str(body.get("message") or "")
    try:
        deadline = ag.scheduler._parse_deadline(body.get("deadline")) or 0
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    repeat = bool(body.get("repeat", True))
    if at:
        msg = ag.scheduler.add_interval_at(name, float(body.get("every_seconds") or 60), at,
                                           message=msg_text, repeat=repeat, deadline=deadline)
    elif body.get("every_seconds"):
        msg = ag.scheduler.add_interval(name, float(body["every_seconds"]), message=msg_text,
                                        repeat=repeat, deadline=deadline)
    else:
        return {"ok": False, "error": "every_seconds 与 at 至少填一个"}
    return {"ok": msg.startswith("✅"), "text": msg}


@app.post("/api/sched_del")
async def api_sched_del(body: dict):
    """取消定时任务（抽屉弹窗删除钮）。"""
    ag = _agent
    if ag is None:
        return {"ok": False, "error": "Agent 未就绪"}
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "缺少 name"}
    msg = ag.scheduler.cancel(name)
    return {"ok": not msg.startswith("["), "text": msg}


@app.get("/api/svc_log")
async def api_svc_log(name: str):
    """服务完整日志页（2026-10-06 用户提案）：新页签查看，5s 自刷新，全量环形缓冲。"""
    from fastapi.responses import HTMLResponse
    ent = ((_agent.services._services or {}).get(name)) if _agent else None
    if not ent:
        # 兜底（用户实锤 2026-10-08：restart 后点完整日志 404）：进程未登记（实例重启过）
        # → 读持久化日志文件 ~/.agt/service_logs/<name>.log（reader 线程 tee 落盘的）。
        import re as _re2
        from pathlib import Path as _P2
        _lf = _P2.home() / ".agt" / "service_logs" / (_re2.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".log")
        if _lf.exists():
            try:
                _lines = _lf.read_text(encoding="utf-8", errors="replace").splitlines()[-3000:]
            except OSError:
                _lines = []
            if _lines:
                _e2 = "\n".join(_lines).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                _n2 = (lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))(name)
                return HTMLResponse(
                    "<meta charset='utf-8'>"
                    f"<title>{_n2} · 服务日志</title>"
                    "<body style='margin:0;background:#0b1220'>"
                    f"<div style='background:#1e293b;color:#fbbf24;padding:8px 14px;font:13px system-ui'>"
                    f"🛠 <b>{_n2}</b> · ○ 进程未登记（实例重启过）· 显示持久化日志尾部 {len(_lines)} 行</div>"
                    f"<pre style='margin:0;padding:14px;color:#c7d2fe;font:12px ui-monospace,Consolas,monospace;"
                    f"white-space:pre-wrap;word-break:break-all'>{_e2}</pre></body>")
        return HTMLResponse(f"<body style='font-family:system-ui;padding:24px;color:#b91c1c'>"
                            f"服务 '{name}' 不在当前进程登记且无持久化日志</body>", status_code=404)
    logs = list(ent.get("logs") or [])
    body = "\n".join(logs[-3000:])   # 上限 3000 行防爆
    esc = (body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    running = bool(ent.get("proc") and ent["proc"].poll() is None)
    _h = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return HTMLResponse(
        "<meta http-equiv='refresh' content='5'>"
        "<meta charset='utf-8'>"
        f"<title>{_h(name)} · 服务日志</title>"
        "<body style='margin:0;background:#0b1220'>"
        f"<div style='position:sticky;top:0;background:#1e293b;color:#c7d2fe;padding:8px 14px;"
        f"font:13px system-ui'>🛠 <b>{_h(name)}</b> · {'● 运行中' if running else '○ 已退出'}"
        f" · {len(logs)} 行（环形缓冲）· 5s 自刷新 · 命令：{_h(ent.get('command',''))}</div>"
        f"<pre style='margin:0;padding:14px;color:#c7d2fe;font:12px ui-monospace,Consolas,monospace;"
        f"white-space:pre-wrap;word-break:break-all'>{esc or '（暂无输出）'}</pre></body>")

@app.post("/api/svc_fav")
async def api_svc_fav(body: dict):
    """服务收藏 toggle（2026-10-06 用户提案；2026-10-23 用户裁定改存 session 存档）：
    写/删 <session_dir>/services.json——收藏跟 session 走，不再写 main.yml（那是 agent
    定义/装配文件，不被运行时服务条目污染；换 session 换服务集）。
    完整启动参数（command/cwd/on_exit_wake/on_exit_style/watch_tail）从进程内登记保全
    （治 20048 实锤：旧版只写 `name: cmd` 丢 cwd → 重启拉起时 npm run dev 在 workspace
    根跑不起来）；进程重启过登记丢失时兜底用前端传值（cwd 缺失即退化无 cwd 形态）。"""
    import json
    name = str(body.get("name") or "").strip()
    on = bool(body.get("on"))
    if not name:
        return {"ok": False, "error": "缺少 name"}
    s = _agent.session if _agent else None
    if s is None or not getattr(s, "session_dir", None):
        return {"ok": False, "error": "session 未就绪（无存档目录）"}
    cmd = str(body.get("command") or "").strip()
    entry = {"name": name, "command": cmd}
    try:
        _ent = (_agent.services._services or {}).get(name)
        if _ent:
            entry = {"name": name, "command": str(_ent.get("command") or cmd)}
            if str(_ent.get("cwd") or "").strip():
                entry["cwd"] = str(_ent["cwd"]).strip()
            for k in ("on_exit_wake", "on_exit_style"):
                if str(_ent.get(k) or "").strip():
                    entry[k] = str(_ent[k]).strip()
            if _ent.get("watch_tail"):
                try:
                    entry["watch_tail"] = int(_ent["watch_tail"])
                except Exception:
                    pass
    except Exception:
        pass
    if on and not entry.get("command"):
        return {"ok": False, "error": "拿不到启动指令（服务不在当前进程登记且未传 command）"}
    f = Path(s.session_dir) / "services.json"
    items = []
    if f.exists():
        try:
            items = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            items = []
    if not isinstance(items, list):
        items = []
    items = [it for it in items if isinstance(it, dict) and it.get("name") != name]
    if on:
        items.append(entry)
    f.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "note": (("已收藏 → " + str(f)) if on else "已取消收藏")
            + "（跟 session 走，重启/恢复时自动拉起）"}


@app.post("/api/svc_op")
async def api_svc_op(body: dict):
    """看板服务操作（2026-10-06）：op=stop 停运行中服务；op=start 用原启动参数重启已退出服务；
    op=remove 删掉已停止的服务条目（2026-11-12 用户实锤：已停止的服务一直挂着，没有删除入口）。"""
    name = str(body.get("name") or "").strip()
    op = str(body.get("op") or "").strip()
    if not _agent or not name:
        return {"ok": False, "error": "缺少 agent/name"}
    svc = _agent.services
    if op == "stop":
        r = svc.stop(name)
    elif op == "start":
        ent = (svc._services or {}).get(name)
        if not ent:
            return {"ok": False, "error": "服务不在登记（进程重启过）——用收藏→重启实例拉起"}
        r = svc.start(name, str(ent.get("command") or ""), str(ent.get("cwd") or ""))
    elif op == "remove":
        r = svc.remove(name)   # 仅已停止可删（运行中拒绝提示 stop）
    else:
        return {"ok": False, "error": "op 仅 stop|start|remove"}
    return {"ok": not str(r).startswith("[") and "先 stop" not in str(r), "note": str(r)[:200]}


@app.get("/api/agents")
async def api_agents_list():
    """列出全部 Agent 声明：_main_（~/.agt/main.yml）置顶 + 子 Agent（.agent/agents/）。"""
    from agent_config import load_agents_index
    out = []
    # —— 主 Agent（全局声明，非 .agent/agents/ 成员）——
    try:
        from agent_config import seed_main_agent, load_agent_yml
        mp = seed_main_agent(_workspace)
        mmeta, _ = load_agent_yml(mp)
        masm = mmeta.get("assembly")
        mhooks = mmeta.get("hooks")
        out.append({
            "name": "_main_",
            "description": mmeta.get("description") or "主 Agent 全局声明（assembly 装配清单 + hooks；首模型由会话存档决定）",
            "model": "",   # 已废弃：首模型由会话存档/WebUI 下拉框决定（用户裁定 2026-11-18）
            "tools": "",
            "assembly_count": len(masm) if isinstance(masm, list) else 0,
            "hooks_positions": sorted(mhooks.keys()) if isinstance(mhooks, dict) else [],
            "file": str(mp),
            "is_main": True,
            "has_local": (_workspace / ".agent" / "main.yml").exists(),
        })
    except Exception:
        out.append({"name": "_main_", "description": "主 Agent（main.yml 读取失败）", "model": "",
                    "tools": "", "assembly_count": 0, "hooks_positions": [], "file": "", "is_main": True})
    for it in load_agents_index(_workspace):
        meta = {}
        try:
            from agent_config import load_agent_yml
            meta, _ = load_agent_yml(Path(it["path"]))   # path 是 str——必须转 Path（load_agent_yml 调 read_text，str 抛 AttributeError 被吞 → 恒空 meta）
        except Exception:
            pass
        asm = meta.get("assembly")
        hooks = meta.get("hooks")
        out.append({
            "name": it.get("name", ""),
            "description": it.get("description", ""),
            "model": it.get("model") or "",
            "tools": it.get("tools") or "",
            "assembly_count": len(asm) if isinstance(asm, list) else 0,
            "hooks_positions": sorted(hooks.keys()) if isinstance(hooks, dict) else [],
            "file": str(it.get("path", "")),
        })
    try:
        from agent_config import FUNC_REGISTRY
        _funcs = sorted(FUNC_REGISTRY.keys())   # assembly 编辑器 func 下拉的选项源（agents.html）
        # func 下拉 tooltips（用户提案 2026-09-02）：各函数 docstring 首个非空行（FUNC_REGISTRY 的
        # docstring 首句即用途摘要；全文多行不适 tooltip），超 160 字截断
        _fd = {}
        for _n, _fn in FUNC_REGISTRY.items():
            _lines = [ln.strip() for ln in (_fn.__doc__ or "").splitlines() if ln.strip()]
            _fd[_n] = (_lines[0][:160] if _lines else "")
    except Exception:
        _funcs, _fd = [], {}
    return {"items": out, "funcs": _funcs, "func_docs": _fd}


def _read_persona_md(rel_path: str) -> str:
    """读 persona md（file: 首项指向的文件）。剥 frontmatter——存量旧格式声明 md 带
    frontmatter（yml 存在时 md 已不再是声明，作纯 persona 载体）；新写的本来就是纯正文。
    路径基于 server._workspace（与 _dump_agent_yml 写盘同源，读写对称）。"""
    from multiagent import _split_frontmatter
    try:
        p = (_workspace / rel_path).resolve()
        p.relative_to(_workspace.resolve())   # 沙箱：不许越界
        if not p.exists():
            return ""
        _, body = _split_frontmatter(p.read_text(encoding="utf-8", errors="ignore"))
        return (body or "").strip()
    except Exception:
        return ""


def _persona_from_decl(meta: dict, system: str) -> str:
    """声明 → persona 文本，双形态兼容：
    ① assembly 首项 file:（v2.1，persona 独立 md）→ 读文件；
    ② 首项 text:（v2 迁移产物，内嵌）→ text 内容；
    ③ 兜底 load_agent_yml 的 system。"""
    asm = meta.get("assembly")
    if isinstance(asm, list) and asm:
        # 2026-10-06 修：扫描制（原版只看 asm[0]——目录形态 assembly 首项常是 seg:system，
        # persona 的 file:/text: 在其后 → persona 显示空，用户 agents#edit 页实锤）
        for _it in asm:
            if isinstance(_it, dict):
                if _it.get("file"):
                    p = _read_persona_md(str(_it["file"]))
                    if p:
                        return p
                if _it.get("text"):
                    return str(_it["text"])
    return system or ""


def _fb_of(meta: dict):
    """fallback 声明 → (chain 逗号串, policy)。三形态（串/list/{chain,policy}）归一，与
    multiagent._parse_agent_fallback 的解析形态对齐；未声明 → ('', '')（前端留空=继承全局）"""
    raw = meta.get("fallback")
    if raw is None:
        return "", ""
    policy = ""
    chain = raw
    if isinstance(raw, dict):
        chain = raw.get("chain", [])
        policy = str(raw.get("policy") or "").strip()
    if isinstance(chain, str):
        chain = [m.strip() for m in chain.split(",") if m.strip()]
    else:
        chain = [str(m).strip() for m in (chain or []) if str(m).strip()]
    return ",".join(chain), policy


def _fb_yaml_value(body: dict):
    """提交的 fallback 串 + policy → yml 值（未声明返回 None=不写键=继承全局）。
    串非空 → list 或 {chain, policy}（policy 指定时）；与 _parse_agent_fallback 读形态对齐。"""
    chain = [m.strip() for m in str(body.get("fallback") or "").split(",") if m.strip()]
    if not chain:
        return None
    policy = str(body.get("fallback_policy") or "").strip()
    if policy in ("sticky", "reset"):
        return {"chain": chain, "policy": policy}
    return chain


@app.get("/api/agents/readme-doc")
async def api_agents_readme_doc():
    """目录说明 README.md 的只读渲染（python-markdown）——agents 页「📖 目录说明」入口。
    文档非 agent 声明（index 已跳过），点开走此渲染而非编辑器（用户提案 2026-10-06）。"""
    import markdown as _md
    p = _workspace / ".agent" / "agents" / "README.md"
    if not p.exists():
        return {"error": "README.md 不存在", "html": ""}
    try:
        return {"html": _md.markdown(p.read_text(encoding="utf-8", errors="replace"),
                                     extensions=["tables", "fenced_code"])}
    except Exception as e:
        return {"error": f"渲染失败：{type(e).__name__}", "html": ""}


@app.get("/api/agents/{name}")
async def api_agents_get(name: str):
    """单个 Agent 完整声明。_main_ 特判（~/.agt/main.yml，is_main=True）。"""
    from agent_config import load_agent_yml
    from multiagent import _agent_def_path
    if name == "_main_":
        # 主 Agent：persona 不是单块正文（人设分多个 text 项与动作交错——正是 assembly DSL 的完整配方），
        # 编辑走原始 assembly 清单；不提供 persona/tools 字段
        from agent_config import seed_main_agent
        p = seed_main_agent(_workspace)
        try:
            meta, _ = load_agent_yml(p)
        except Exception as e:
            return {"error": f"main.yml 解析失败：{type(e).__name__}: {e}"}
        asm_raw = meta.get("assembly")
        _fb, _fbp = _fb_of(meta)
        _msv = meta.get("services") or []
        if isinstance(_msv, dict):
            _msv = [_msv]
        _msv_txt = "\n".join(f"{k}: {v}" for it in _msv if isinstance(it, dict) for k, v in it.items())
        return {
            "name": "_main_", "is_main": True,
            "description": meta.get("description", ""),
            "model": "",   # 已废弃：首模型由会话存档/WebUI 下拉框决定（用户裁定 2026-11-18）
            "tools": "", "persona": "",
            "services": _msv_txt,
            "fallback": _fb, "fallback_policy": _fbp,
            "assembly": asm_raw if isinstance(asm_raw, list) else None,
            "hooks": meta.get("hooks") if isinstance(meta.get("hooks"), dict) else {},
            "file": str(p),
        }
    safe = _agent_safe_name(name)
    p = _agent_def_path(safe)
    if p is None or not p.exists():
        return {"error": f"子 Agent {name!r} 不存在"}
    try:
        meta, system = load_agent_yml(p)
    except Exception as e:
        return {"error": f"解析失败：{type(e).__name__}: {e}"}
    asm_raw = meta.get("assembly")
    persona = _persona_from_decl(meta, system)
    _fb, _fbp = _fb_of(meta)
    persona_file = ""
    if isinstance(asm_raw, list):
        for _it in asm_raw:   # 扫描制（同 persona：首项常是 seg:system）
            if isinstance(_it, dict) and _it.get("file"):
                persona_file = str(_it["file"])
                break
    _svcs = meta.get("services") or []
    if isinstance(_svcs, dict):
        _svcs = [_svcs]
    services_text = "\n".join(f"{k}: {v}" for it in _svcs if isinstance(it, dict)
                               for k, v in it.items())
    return {
        "name": meta.get("name") or safe,
        "description": meta.get("description", ""),
        "model": meta.get("model") or "",
        "tools": meta.get("tools") or "",
        "fallback": _fb, "fallback_policy": _fbp,   # 声明级回退链（引擎 _parse_agent_fallback 消费：新建/复用/复活三路径均应用）
        "persona": persona,
        "persona_file": persona_file,   # 非空=persona 走独立 md（file: 引用形态）
        "assembly": asm_raw if isinstance(asm_raw, list) else None,
        "hooks": meta.get("hooks") if isinstance(meta.get("hooks"), dict) else {},
        "services": services_text,   # 行式 "名字: 命令"（textarea 直读直写）
        "file": str(p),
    }


def _dump_agent_yml(body: dict, safe: str) -> Path:
    """把编辑器提交的声明写成 .agent/agents/<safe>.yml（v2.1 格式）。
    persona 走独立 md（用户设计）：assembly 首项 {file: .agent/agents/<safe>.md}
    引用同名 .md（每次投影重读——编辑 md 即时生效；yml 保持纯配置不臃肿），
    persona 正文写该 md。同名 .md 与旧格式声明不冲突（yml 存在时 .md 被声明扫描跳过）。"""
    import yaml
    # 目录形态（2026-10-06 用户裁定）：保存写 <name>/<name>.yml + <name>.md
    d = _workspace / ".agent" / "agents" / safe
    d.mkdir(parents=True, exist_ok=True)
    asm = body.get("assembly")
    if not (isinstance(asm, list) and asm):
        asm = []
    persona = (body.get("persona") or "").strip()
    # persona file 引用统一目录内路径。更新制（2026-10-06）：扫描已有 file:/text: 项
    # 原位替换（desktop-operator 式 assembly 首项是 seg:system，旧"改首项"会插出双 file）
    rel = f".agent/agents/{safe}/{safe}.md"
    _done = False
    for _it in asm:
        if isinstance(_it, dict) and ("file" in _it or "text" in _it):
            _it.clear(); _it["file"] = rel; _done = True
            break
    if not _done:
        asm.insert(0, {"file": rel})
    # —— 以已有声明为底稿增量改（2026-10-15 用户实锤修）——
    # 此前是"从零重建 data"，面板不认识的字段会被静默丢掉：worker.yml 经编辑器保存后
    # max_steps: 150 消失即此因。改为主 Agent 保存路径（api_agents_save 的 _main_ 分支：
    # 读 base + 只覆盖面板给的键）同款增量语义——未识别字段原样保留。
    p = d / f"{safe}.yml"
    try:
        base = yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        base = {}
    if not isinstance(base, dict):
        base = {}
    base["name"] = safe
    base["description"] = body.get("description", "")
    base["tools"] = body.get("tools", "")
    base["model"] = body.get("model") or None
    base["assembly"] = asm
    hooks = body.get("hooks")
    if isinstance(hooks, dict):
        if hooks:
            base["hooks"] = hooks
        else:
            base.pop("hooks", None)     # 面板显式清空 → 删键（回退不声明）
    # 依赖服务声明（2026-10-06 用户提案）：行式文本 "名字: 命令"/行 或结构化列表
    svcs_in = body.get("services")
    svcs = []
    if isinstance(svcs_in, str):
        for ln in svcs_in.splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#"):
                continue
            n, _, c = ln.partition(":")
            if n.strip() and c.strip():
                svcs.append({n.strip(): c.strip()})
    elif isinstance(svcs_in, list):
        svcs = [it for it in svcs_in if isinstance(it, dict) and it]
    if svcs:
        base["services"] = svcs
    elif "services" in body:
        base.pop("services", None)
    # 声明级回退链：非空才写（list / {chain,policy}——与 _parse_agent_fallback 读形态对齐）；
    # 留空不写键 = 继承全局 settings 配置（管理页语义；「显式关回退」手写 yml 空串实现）
    _fbv = _fb_yaml_value(body)
    if _fbv is not None:
        base["fallback"] = _fbv
    elif "fallback" in body:
        base.pop("fallback", None)
    p.write_text(yaml.safe_dump(base, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (d / f"{safe}.md").write_text(persona + ("\n" if persona else ""), encoding="utf-8")
    return p


@app.put("/api/agents/{name}")
async def api_agents_save(name: str, request: Request):
    """保存子 Agent 声明（写 .yml + 删同名 .md 避免 yml 优先遮蔽）。"""
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    if name == "_main_":
        # 主 Agent 保存（2026-10-06 用户提案：三态保存）——save_to:
        #   local  = 强制写 <cwd>/.agent/main.yml（repo 级；不存在时以全局份为底稿——
        #            "基于全局配置修改并存本地"，之后本地覆盖优先）；
        #   global = 强制写全局 ~/.agt/main.yml（改动应用到所有 repo 默认）；
        #   auto（缺省）= seed_main_agent 现状（repo 有本地写本地，否则写全局）。
        # assembly 原样保留（多 text 段与动作交错是完整配方），保留未识别字段；不写 .md。
        import yaml
        from agent_config import seed_main_agent
        from pathlib import Path as _P
        save_to = str(body.get("save_to") or "auto").strip().lower()
        global_p = _P.home() / ".agt" / "main.yml"
        if save_to == "local":
            p = _workspace / ".agent" / "main.yml"
            base_p = p if p.exists() else global_p   # 本地已有→增量改；没有→以全局为底稿
        elif save_to == "global":
            p = global_p
            base_p = global_p
        else:
            p = seed_main_agent(_workspace)
            base_p = p
        try:
            base = yaml.safe_load(base_p.read_text(encoding="utf-8")) or {}
        except Exception:
            base = {}
        if "description" in body:
            base["description"] = body.get("description", "")
        if "model" in body:
            # model 字段已退役（用户裁定 2026-11-18）：首模型由会话存档/WebUI 下拉框决定；
            # 界面若仍传 model 一律忽略，并从声明里摘掉（防继续往 main.yml 写模型 id）
            base.pop("model", None)
        asm = body.get("assembly")
        if isinstance(asm, list) and asm:
            base["assembly"] = asm
        _fbv = _fb_yaml_value(body)   # 主 Agent 同样支持声明级回退链（留空=删键继承全局）
        if _fbv is not None:
            base["fallback"] = _fbv
        elif "fallback" in body:
            base.pop("fallback", None)
        hooks = body.get("hooks")
        if isinstance(hooks, dict):
            if hooks:
                base["hooks"] = hooks
            else:
                base.pop("hooks", None)
        _svtxt = str(body.get("services") or "")
        if _svtxt.strip():
            _sv = []
            for _ln in _svtxt.splitlines():
                _ln = _ln.strip()
                if not _ln or _ln.startswith("#"):
                    continue
                _n, _sep, _c = _ln.partition(":")
                if _sep and _c.strip():
                    _sv.append({_n.strip(): _c.strip()})
            if _sv:
                base["services"] = _sv
        elif "services" in body:   # 显式清空 → 删键（回退不声明）
            base.pop("services", None)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(yaml.safe_dump(base, allow_unicode=True, sort_keys=False), encoding="utf-8")
        _where = "本地 .agent/main.yml（仅当前 repo 生效）" if p == _workspace / ".agent" / "main.yml" \
                 else "全局 ~/.agt/main.yml（所有 repo 默认）"
        return {"ok": True, "name": "_main_", "file": str(p),
                "note": f"已保存到{_where}；主 Agent 装配启动时读取（mt 变化惰性重载亦跟）"}
    safe = _agent_safe_name(name)
    if not safe:
        return {"error": "name 非法"}
    # 这里不再做 text: 同步——双形态读取在 api_agents_get 的 _persona_from_decl。
    # 注意：不删同名 .md（旧逻辑防旧格式声明遮蔽；现在它是 persona 载体，删了就丢内容）
    asm = body.get("assembly")
    p = _dump_agent_yml(body, safe)
    return {"ok": True, "name": safe, "file": str(p),
            "persona_file": f".agent/agents/{safe}/{safe}.md"}


@app.delete("/api/agents/_main_/local")
async def api_main_local_delete():
    """删除本地 main.yml（2026-10-06 用户提案）：回退用全局配置。
    全局份必须存在（兜底）——删除后 config_file/main.yml 的 mtime 惰性重载自动跟随全局。"""
    p = _workspace / ".agent" / "main.yml"
    if not p.exists():
        return {"ok": False, "error": "本地 main.yml 不存在（当前已在用全局配置）"}
    if not (Path.home() / ".agt" / "main.yml").exists():
        return {"ok": False, "error": "全局 main.yml 缺失，拒绝删除本地份（会失去主声明）"}
    p.unlink()
    return {"ok": True, "note": "已删除本地 main.yml，回退使用全局配置（惰性重载自动跟随）"}


@app.post("/api/agents")
async def api_agents_create(request: Request):
    """新建子 Agent 声明（模板）。"""
    try:
        body = await request.json()
    except Exception:
        return {"error": "请求体需为 JSON"}
    safe = _agent_safe_name(body.get("name") or "")
    if not safe:
        return {"error": "name 不能为空"}
    if (body.get("name") or "").strip() in ("_main_", "main"):
        return {"error": "'_main_' 是主 Agent 保留名，不能用作子 Agent"}
    d = _workspace / ".agent" / "agents"
    if (d / f"{safe}.yml").exists() or (d / f"{safe}.md").exists() or (d / safe).is_dir():
        return {"error": f"已存在同名声明 '{safe}'"}
    p = _dump_agent_yml({
        "description": "（新子 Agent：一句话作用 + 何时调用）",
        "tools": "", "model": "", "persona": "你是 xxx，一个……的子 Agent。规则：\n- …",
        "assembly": [{"text": "你是 xxx，一个……的子 Agent。规则：\n- …"}],
        "hooks": {},
    }, safe)
    return {"ok": True, "name": safe}


@app.delete("/api/agents/{name}")
async def api_agents_delete(name: str):
    """删除子 Agent 声明（.yml 与 .md 一并清理）。"""
    if name == "_main_":
        return {"error": "主 Agent 声明（~/.agt/main.yml）不可删除"}
    safe = _agent_safe_name(name)
    d = _workspace / ".agent" / "agents"
    gone = False
    for suf in (".yml", ".md"):
        p = d / f"{safe}{suf}"
        if p.exists():
            try:
                p.unlink()
                gone = True
            except OSError:
                pass
    return {"ok": gone} if gone else {"error": f"没有名为 '{safe}' 的子 Agent"}


# ===================== WebSocket 端点 =====================

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")


def _clean_console_noise(text: str) -> str:
    """dispatch 输出清洗（用户实锤 2026-10-08）：redirect_stdout 是进程级全局，
    捕获窗口内其它线程（CLI spinner/进度刷新）的 print 也会混进 buf——剥 ANSI
    转义（\x1b[2K 清行/\x1b[A 光标上移等）+ 剔除 spinner/进度类行（⠦⠙⠹ 处理中…）。"""
    if not text:
        return text
    t2 = _ANSI_RE.sub("", text)
    lines = [l for l in t2.splitlines()
             if l.strip() and not re.match(r"^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]", l.strip())
             and "处理中「" not in l]
    return "\n".join(lines).strip()


def _target_agent(client: dict, agent):
    """客户端 target 感知的 agent 选择（2026-10-07 用户实锤）：/model 等 agent 绑定命令
    应作用于【本页签正在交互的对象】——此前恒绑主 Agent，子 Agent 页面切模型读写错位。"""
    ct = (client or {}).get("target", "_main_")
    if ct != "_main_":
        reg = getattr(agent, "registry", None)
        e = reg.lookup(ct) if reg else None
        if e is not None and e.agent is not None:
            return e.agent
    return agent


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    global _main_loop
    await websocket.accept()
    _main_loop = asyncio.get_running_loop()   # 保存 loop 供 broadcast 跨线程推送
    loop = _main_loop

    agent = _agent
    if agent is None:
        # 服务未正确注入 agent（理论上不会发生，start_server 已注入）
        await _send(websocket, {"type": "system", "text": "⚠️ Agent 未就绪，服务异常"})
        await websocket.close()
        return

    queue: asyncio.Queue = asyncio.Queue()
    registry = build_default_registry()
    client = {"ws": websocket, "queue": queue, "target": "_main_"}   # target=本客户端正在交互的 agent_id
    _clients.append(client)

    is_reconnect = len(_event_log) > 0
    def _models_view():
        # base_url 供前端把用户自定义条目归入对应 provider 分组（2026-09-08）
        # first_run：无任何 provider 配置（首启向导触发条件，spec s_d53311f8 Step 3）
        return [{"name": n, "desc": m.get("desc", ""), "base_url": m.get("base_url", "")}
                for n, m in config.MODELS.items()]
    _first_run = not config.MODELS
    if is_reconnect:
        await _send(websocket, {"type": "system",
                                "text": "✅ 已重连（前端会自动请求当前对话历史）",
                                "models": _models_view(),
                                "preset": config.preset_models_view(),
                                "current_model": agent.model_name,
                                "first_run": _first_run})
    else:
        await _send(websocket, {
            "type": "system",
            "text": f"已连接。模型={agent.model_name}，工具 {len(list(agent.tools))} 个。直接对话，或输入 /help 看命令。",
            "models": _models_view(),
            "preset": config.preset_models_view(),
            "current_model": agent.model_name,
            "first_run": _first_run,
        })
    from session import list_sessions
    await _send(websocket, {"type": "sessions",
                           "names": list_sessions(workspace=_workspace)})
    from workflow import workflows_info
    await _send(websocket, {"type": "workflows", "items": workflows_info(_workspace)})
    # 团队下拉框初始化（用户提案 2026-09-17）：连接即推一次完整列表——此前要等首次点击
    # 下拉框才拉取，刷新后下拉框只有"主 Agent"一项。前端收起态直接应用，无展开期竞态。
    _reg = getattr(agent, "registry", None)
    if _reg is not None:
        try:
            await _send(websocket, {"type": "team_list",
                                    "team": _reg.format_team(exclude_id="", active_window=False),
                                    "current_target": client["target"]})
        except Exception:
            pass
    # plan 面板初始化（用户实锤 2026-10-06）：plan 事件只在 create/update 工具变更时广播，
    # 页面刷新后前端收不到 → 顶部步骤列表面板空。连接建立即补推当前 active plan
    # （与上方 team_list 同款修法——刷新即恢复）。（p_c6cde42a：属性读法即走 PLAN_STORE，
    # 按 id 查+文件戳校验，无需读侧校验调用。）
    try:
        _ag = _agent
        if _ag is not None and getattr(_ag, "active_plan_id", None):
            if getattr(_ag, "active_plan", None):
                await _send(websocket, {"type": "plan",
                                        "plan": [dict(s) for s in (_ag.plan or [])],
                                        "plan_id": _ag.active_plan_id,
                                        "plan_title": (_ag.active_plan or {}).get("title", "")})
    except Exception:
        pass

    try:
        while True:
            ws_task = asyncio.create_task(websocket.receive_text())
            queue_task = asyncio.create_task(queue.get())
            ping_task = asyncio.create_task(asyncio.sleep(30))
            done, pending = await asyncio.wait([ws_task, queue_task, ping_task],
                                               return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if ping_task in done:
                try:
                    await websocket.send_json({"type": "_ping"})
                except Exception:
                    break
                continue
            if queue_task in done:
                ev = queue_task.result()
                try:
                    await _send(websocket, ev)
                except Exception:
                    pass
                continue
            if ws_task in done:
                raw = ws_task.result()
                await _handle_user_input(websocket, agent, raw, queue, loop, registry, client)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        # 消息处理异常不再静默吞（2026-11-18 用户报障：8200→8000 remote_message 送达无
        # 回执、不进 inbox 也不跑轮——瞬态异常被这里吃掉，排障无迹可查；两次复现一次
        # 吞一次正常，真凶待 traceback 现形）。留全栈 + 尽力回执客户端：用户至少看到
        # "该条未生效"，而非石沉大海。
        try:
            _LOG.exception("WS 消息处理异常（连接将关闭）：%s", type(e).__name__)
        except Exception:
            pass
        try:
            await _send(websocket, {"type": "system",
                                    "text": f"⚠️ 消息处理异常（{type(e).__name__}: {str(e)[:120]}）——该条未生效，请重发；详情见服务日志"})
        except Exception:
            pass
    finally:
        if client in _clients:
            _clients.remove(client)


_HIST_INITIAL = 60   # 历史初始渲染硬上限（轮）：防无分档长会话全量推爆前端 DOM（2026-11-20 实锤）

def _history_event(agent, name_override: str = "") -> dict:
    """构造 session_history 事件：默认只渲染【当前档位】的轮次（最后边界之后），
    并附 expand_from（当前渲染起点）/ total_turns——前端据此显示"展开更早"蓝字，
    点击请求 expand_history 再往前展开一档。无分档（无边界）时兜底只渲染最近
    _HIST_INITIAL 轮（用户实锤 2026-11-20：8000 comfy-aigc 1610 轮 boundaries=0 →
    全量推 → 前端 DOM 27.9 万节点 → 浏览器 tab 渲染进程 OOM 崩溃；「展开更早」
    机制照常可回看全部历史，不影响任何信息可达性）。"""
    s = agent.session
    try:
        bounds = sorted(getattr(s, "_tier_boundaries", None) or [])
        start = bounds[-1] if bounds else 0
        total = len(s.turns)
        if total - start > _HIST_INITIAL:
            start = total - _HIST_INITIAL
        # 钳制（2026-10-09 分支失链实锤）：存档边界可能 ≥ 实际轮数（基底链断导致 turns 缩水，
        # load 侧已修剪，此处再兜一层——start≥total 会渲染 0 轮且"展开更早"永远切空）
        if start >= total:
            start = max(0, total - 1)
    except Exception:
        start, total = 0, 0
    return {"type": "session_history",
            "name": name_override or s.name or "(当前会话)",
            "sid": (s.session_dir.name if getattr(s, "session_dir", None) else str(int(s.created_at))),
            "turns": s.to_history(start_turn=start),
            "expand_from": start, "total_turns": total,
            "favorites": sorted(((getattr(s, "extra_state", None) or {}).get("favorites")) or [])}


def _current_turn_event(agent):
    """构造 current_turn 事件：正在进行的轮（session._current）——新连接的客户端
    在历史渲染完后补发当前轮已完成的步骤（用户提案 2026-09-02）。格式对齐 to_history()
    的 steps 结构（name/arguments/result/call_id），无 answer（还在跑）。"""
    s = agent.session
    cur = getattr(s, "_current", None)
    if cur is None or not (cur.user_message or "").strip():
        return None
    steps = []
    for st in cur.steps:
        tcs = []
        for tc in st.tool_calls:
            try:
                n, a, r = s.toollog.view(tc.call_id)
            except Exception:
                n, a, r = tc.call_id, {}, ""
            tcs.append({"name": n, "arguments": a, "result": (r or "")[:500],
                        "call_id": tc.call_id,
                        "changed": list(getattr(tc, "changed", None) or [])})
        if tcs:
            steps.append({"tool_calls": tcs, "reasoning": st.reasoning or ""})
    return {"type": "current_turn",
            "turn": len(s.turns) + 1,
            "user": cur.user_message,
            "steps": steps,
            "agent_id": getattr(agent, "agent_id", "_main_")}


# 历史事件缓存（2026-10-30 用户新页签 30~120s 报障）：to_history 组装要 GIL——agent 轮的
# CPU 段（投影组装/工具执行）把 server loop 挤到 20s+（实测 busy 21~24s vs idle 0.06s，
# 与传输量无关——0.2MB）。轮结束后 turns 数不变 → 直接复用缓存秒回；当前轮实时性由
# _current_turn_event 补发（既有机制），不损信息。
_HIST_CACHE: dict = {}   # agent_id -> (turns_count, event_dict)


def _history_cached(agent, name_override: str = "") -> dict:
    key = getattr(agent, "agent_id", "") or "_"
    try:
        n = len(agent.session.turns)
    except Exception:
        n = -1
    if not name_override:
        c = _HIST_CACHE.get(key)
        if c and c[0] == n:
            return c[1]
    ev = _history_event(agent, name_override)
    if not name_override and n >= 0:
        _HIST_CACHE[key] = (n, ev)
    return ev


def _sub_history_event(sub_session, name: str, agent_id: str) -> dict:
    """子 Agent 的 session_history 事件：切片语义与 _history_event 对齐（初始只渲染
    最近 _HIST_INITIAL 轮 + expand_from，前端展开条通用）——此前 4 处调用点全量
    to_history()，长 sub session 同样会推爆前端 DOM（同 2026-11-20 崩溃实锤）。"""
    s = sub_session
    try:
        total = len(s.turns)
    except Exception:
        total = 0
    start = max(0, total - _HIST_INITIAL)
    return {"type": "session_history",
            "name": name, "agent_id": agent_id,
            "sid": (s.session_dir.name if getattr(s, "session_dir", None) else ""),
            "turns": s.to_history(start_turn=start),
            "expand_from": start, "total_turns": total,
            "favorites": sorted(((getattr(s, "extra_state", None) or {}).get("favorites")) or [])}


def _broadcast_history(agent, name_override: str = ""):
    """广播主 Agent 的 session 历史——带 agent_id="_main_"（只刷与主 Agent 交互的客户端；
    其它页签正与子 Agent 交互时不会被主 session 的历史冲掉视图）。"""
    ev = _history_cached(agent, name_override)
    ev["agent_id"] = "_main_"
    _broadcast(ev)


def broadcast_session_state(agent):
    """广播完整视图态（session_history + team_list + pending spec）——会话切换/重启恢复后调用。
    供 server 的 load_session 与 chat._recover_restart_env 共用：重启后早连的页签
    拿到的是恢复前的空 session（大 session 重放慢于页面连接的竞态），此后无任何推送
    告知"已恢复"→ 一直显示 (当前对话) 直到手动刷新；广播一发全治。"""
    _broadcast_history(agent)
    reg = getattr(agent, "registry", None)
    if reg:
        _broadcast({"type": "team_list",
                    "team": reg.format_team(exclude_id="", active_window=False),
                    "current_target": getattr(agent, "_active_target", "_main_")})
    try:
        from spec_tools import check_pending_spec, _spec_event_payload
        if not check_pending_spec(agent):
            if getattr(agent, "active_spec", None):
                _broadcast(_spec_event_payload(agent))
    except Exception:
        pass


def _refresh_ui_if_session_switched(agent, pre_sess_id: int):
    """dispatch 后会话实例身份变化（/branch /resume /reset 等切了 session）→ 自动刷新前端：
    session_history + team_list + spec（broadcast_session_state）+ sessions 列表（新分支进下拉）。
    用户提案 2026-10-08：/branch 创建即切换，UI 不刷新让人以为没生效。"""
    if id(agent.session) == pre_sess_id:
        return
    try:
        broadcast_session_state(agent)
        from session import list_sessions
        _broadcast({"type": "sessions", "names": list_sessions(workspace=_workspace)})
    except Exception:
        pass


def _late_answer_push(cb_url: str, payload: dict) -> None:
    """remote_ask 迟到补偿投递（2026-11-10 用户实锤·回答不丢）：发起方 timeout 先断后，
    对端把迟到答案经 cb_url 反向 WS 投回（action=late_answer → 发起方 push 进询问者 inbox）。
    同步函数（run_in_executor 里跑）：http(s)→ws(s)+/ws，2 次重试各 8s 超时；失败仅日志。"""
    import json as _json
    try:
        import websocket
    except ImportError:
        _LOG.warning("迟到补偿失败：websocket-client 未安装")
        return
    u = cb_url.rstrip("/")
    if u.startswith("https://"):
        u = "wss://" + u[8:]
    elif u.startswith("http://"):
        u = "ws://" + u[7:]
    u += "/ws"
    for attempt in (1, 2):
        try:
            w = websocket.create_connection(u, timeout=8)
            try:
                w.send(_json.dumps(payload, ensure_ascii=False))
            finally:
                w.close()
            _LOG.info("迟到补偿已投递 → %s（第 %d 次）", u, attempt)
            return
        except Exception as e:
            _LOG.warning("迟到补偿投递失败（%d/2）%s：%s", attempt, u, e)


# remote_message 可靠投递·接收侧去重表（用户提案 2026-11-18）：_rmid/_fp → ts。
# 发送方首发未确认会带同一 _rmid 重发——这里记住近期 id，重复消息回执丢弃不重复入队。
# 2026-11-25 扩展（用户方案）：工具调用指纹 _fp（remote_tools._msg_fingerprint，覆盖首发+重发）
# 同表去重，窗口 _FP_WINDOW 秒（盖过发送端 ~5 分钟重发窗口）；窗口外同指纹=新意图，放行。
_RMSG_SEEN: dict = {}
_FP_WINDOW = 600.0


def _fp_seen_and_register(keys, now: float = None) -> bool:
    """keys（非空字符串列表）里任一在 _FP_WINDOW 秒内出现过 → True（重复，应丢弃）；
    否则全部登记并返回 False。顺带简易 LRU：表超 256 条清 30 分钟前的。
    仅在事件循环内调用（_handle_user_input），无锁。"""
    now = time.time() if now is None else now
    ks = [str(k)[:64] for k in (keys or []) if k]
    if not ks:
        return False
    if len(_RMSG_SEEN) > 256:
        for _k in [k for k, v in _RMSG_SEEN.items() if now - v > 1800][:128]:
            _RMSG_SEEN.pop(_k, None)
    hit = False
    for k in ks:
        ts = _RMSG_SEEN.get(k)
        if ts is not None and now - ts <= _FP_WINDOW:
            hit = True
        else:
            _RMSG_SEEN[k] = now
    return hit


async def _handle_user_input(ws, agent, raw, queue, loop, registry, client=None):
    """处理一条用户输入（文本/命令/action）。client=来源客户端 dict（含 target——
    文本按其交互目标路由：主 Agent 走 work_q；子 Agent 按忙闲插话/task 直达）。"""
    # —— remote_message 可靠投递·接收侧幂等去重（用户提案 2026-11-18；2026-11-25 指纹扩展）——
    # 发送方未拿到回执会带同一 _rmid 重发；2026-11-25 起首发/重发都带工具调用指纹 _fp
    # （remote_tools._msg_fingerprint：发送内容+对象+其它参数）。任一键在窗口内出现过 →
    # 回执丢弃（文案含"已入队"——发送端 ack 判定按文案命中，视为送达），不重复入队/开轮。
    try:
        _rmid_d = json.loads(raw) if raw.lstrip().startswith("{") else None
    except Exception:
        _rmid_d = None
    if isinstance(_rmid_d, dict) and (_rmid_d.get("_fp") or _rmid_d.get("_rmid")):
        if _fp_seen_and_register([_rmid_d.get("_fp"), _rmid_d.get("_rmid")]):
            await _send(ws, {"type": "system", "transient": True,
                             "text": "♻️ 重复消息已去重（工具调用指纹相同，此前已入队）"})
            return
    # JSON action?
    try:
        _d = json.loads(raw) if raw.lstrip().startswith("{") else None
    except Exception:
        _d = None
    # WS 保活回声（2026-12-11 半开连接根治）：前端看门狗每 15s 发心跳，回 pong 证明
    # 发送+接收双通路存活；不回则前端 45s 无帧判半开主动重连
    if isinstance(_d, dict) and _d.get("action") == "ping":
        await _send(ws, {"type": "pong"})
        return
    if isinstance(_d, dict) and _d.get("action") == "restore":
        # 走 work_q → worker 线程执行：print 到 CLI + 广播 session_history 给所有 WS 客户端
        _sha = _d.get("sha", "")
        _gp = "reset" if _d.get("git_reset") else "block"   # 撞车处置：默认拦截，前端可显式要求 reset
        if _work_q is None:
            await _send(ws, {"type": "system", "text": "⚠️ 服务未接入主循环"})
            return
        def _do_restore():
            import chat as chatmod
            try:
                target = chatmod.restore_snapshot(agent, _sha, git_policy=_gp)
                print(f"⏮ 已回溯到检查点（截掉的轮：「{(target or '')[:60]}」）")
            except Exception as e:
                # 撞车/失败原因广播给 WebUI（此前只 print 到 CLI，前端只看到"回溯中…"后无声失败）
                _broadcast({"type": "system", "text": f"❌ 回溯失败：{e}"})
                print(f"❌ 回溯失败：{e}")
                return
            _broadcast({"type": "restored", "target": target or "", "agent_id": "_main_"})
            _broadcast_history(agent)
        _work_q.put(("task", _do_restore))
        await _send(ws, {"type": "system", "text": "⏮ 回溯中…"})
        return
    if isinstance(_d, dict) and _d.get("action") == "get_config":
        # scope：auto=生效份（现状）| local/global=显式查看某一份（UI 全局/本地切换，用户裁定 2026-08-31）
        _scope = (_d.get("scope") or "auto").strip()
        if _scope in ("local", "global"):
            await _send(ws, {"type": "config_scoped", "scope": _scope,
                             "models": config.read_models_scoped(_scope),
                             "settings": config.read_settings_scoped(_scope),
                             "active": {"models": config.active_scope("models.json"),
                                        "settings": config.active_scope("settings.json")}})
        else:
            # auto：现状（运行时视角）+ 附生效 scope（前端显示"本地覆盖生效中"徽章；旧前端忽略新字段）
            await _send(ws, {"type": "config", "values": read_config(agent),
                             "active": {"models": config.active_scope("models.json"),
                                        "settings": config.active_scope("settings.json")}})
        return
    if isinstance(_d, dict) and _d.get("action") == "set_config":
        values = _d.get("values") or {}
        _scope = (_d.get("scope") or "auto").strip()
        if _scope in ("local", "global"):
            _act = config.active_scope("settings.json")
            note = ""
            if _scope == _act:
                # 写的就是生效份 → 现状通道（save_runtime_settings 写生效份 + apply_config 热应用）
                # 合并写（2026-09-22）：前端表单不含非表单键（hook_timeout_before_turn 等手改项）——
                # 原整体覆盖会静默丢它们；读+update+写保留盘上其它键
                _m = config.load_runtime_settings(); _m.update(values); config.save_runtime_settings(_m)
                lines = apply_config(agent, values)
            else:
                _rs = config.save_settings_scoped(values, _scope)
                lines = []
                note = (f"💾 已写 {_rs.get('path')}\n"
                        f"ℹ️ 非生效份（当前生效：{'📦 本地' if _act == 'local' else '🌐 全局'}）——存档备用，不热应用")
            if isinstance(_d.get("modelsData"), dict):
                _rm = config.save_models_scoped(_d["modelsData"], _d.get("modelsDefault") or "", _scope)
                if _rm.get("reloaded"):
                    note += "\n🔄 模型配置已重载（生效份）"
            await _send(ws, {"type": "system", "text": ("\n".join(lines) + "\n" + note).strip()})
            return
        _m = config.load_runtime_settings(); _m.update(values); config.save_runtime_settings(_m)   # 合并写（同 scoped 分支：保留非表单键）
        lines = apply_config(agent, values)
        await _send(ws, {"type": "system", "text": "\n".join(lines) or "（无更改）"})
        return
    if isinstance(_d, dict) and _d.get("action") == "stop":
        agent._stop_flag = True
        # 连带终止 run_python/run_shell 子进程（前台 + 已转后台）——terminate/wait 是阻塞操作，
        # 丢线程池避免卡住 WS 事件循环；agent 步边界也会兜底清理，双保险幂等。
        try:
            import asyncio as _asio
            from real_tools import stop_agent_processes
            _killed = await _asio.to_thread(stop_agent_processes, agent)
            await _send(ws, {"type": "system",
                             "text": "⏹ 已请求停止…" + (f"（已连带终止 {len(_killed)} 个子进程）" if _killed else "")})
            return
        except Exception:
            pass
        await _send(ws, {"type": "system", "text": "⏹ 已请求停止…"})
        return
    if isinstance(_d, dict) and _d.get("action") == "ask":
        # ask 消费端（用户提案 2026-10-22）：remote_ask 的对端处理——与被问方 agent_ask 同一套语义
        # （ask_consumer.answer_ask：拷贝上下文 + 临时 agent——只读/召回类工具可用、写类拒绝、
        # 60s 无答清空工具直答）。纯旁路：不写 session/events、不进 toollog、不当用户消息跑
        # agent.run（旧实现即是后者——会污染对端历史且带全工具真去干活）。
        # LLM 调用可能数十秒 → to_thread 跑，不阻塞事件循环（WS 心跳/其它客户端不受影响）。
        _q = str(_d.get("text") or "").strip()
        _asker = str(_d.get("asker") or "远程实例").strip()
        if not _q:
            await _send(ws, {"type": "_done"})
            return
        from ask_consumer import answer_ask
        try:
            _ans = await asyncio.to_thread(answer_ask, agent, _q, _asker)
        except Exception as e:
            _ans = f"[询问失败] {type(e).__name__}: {e}"
        try:
            await _send(ws, {"type": "answer", "text": _ans})
            await _send(ws, {"type": "_done"})
        except Exception:
            # 迟到补偿（2026-11-10 用户实锤）：发起方 timeout 先到断开（WS 回写失败）——回答
            # 别丢。请求带 cb（发起方地址）时反向 WS 投递：action=late_answer → 发起方把它
            # push 进询问者的 inbox（唤醒一轮）——remote_ask 超时文案已预告此路径。
            _cb = str(_d.get("cb") or "").strip()
            if _cb and _cb.startswith(("http://", "https://")):
                _late = {"action": "late_answer", "text": _ans,
                         "question": _q[:200], "from": _asker}
                asyncio.get_event_loop().run_in_executor(
                    None, _late_answer_push, _cb, _late)
            return
        return
    if isinstance(_d, dict) and _d.get("action") == "late_answer":
        # remote_ask 迟到补偿接收端（2026-11-10 用户实锤·回答不丢）：发起方 timeout 先断后，
        # 对端算出回答经此 action 反向投回 → push 进询问者的 inbox（唤醒一轮）。与直接断开丢失
        # 相对：迟到答案以 [remote_ask 迟到回答] 消息形态送达，问题摘要在前方便对账。
        _t = str(_d.get("text") or "").strip()
        _q = str(_d.get("question") or "").strip()
        _fr = str(_d.get("from") or "远程实例").strip()
        if _t:
            agent.push_message(
                f"📨〔remote_ask 迟到回答 · from {_fr}〕问：{_q[:120]}\n\n{_t}",
                source="remote_ask_late")
            try:
                await _send(ws, {"type": "system", "text": "✅ 迟到回答已入 inbox"})
            except Exception:
                pass
        return
    if isinstance(_d, dict) and _d.get("action") == "open_terminal":
        import subprocess
        cmd = (_d.get("command") or "").strip()
        if not cmd:
            await _send(ws, {"type": "system", "text": "⚠ 未提供命令"})
            return
        try:
            subprocess.Popen(["cmd", "/c", f"start cmd /k {cmd}"], cwd=_workspace, shell=False)
            await _send(ws, {"type": "system", "text": f"✅ 已在终端中执行：{cmd[:80]}"})
        except Exception as e:
            await _send(ws, {"type": "system", "text": f"❌ 打开终端失败：{e}"})
        return
    if isinstance(_d, dict) and _d.get("action") == "list_sessions":
        from session import list_sessions
        await _send(ws, {"type": "sessions",
                         "names": list_sessions(workspace=_workspace)})
        return
    if isinstance(_d, dict) and _d.get("action") == "current_history":
        # 重连后前端请求：返回当前内存中 session 的历史（不从磁盘重载；默认当前档，可展开）。
        # target 参数：前端 sessionStorage 记住的交互目标——重连/刷新后恢复该客户端的
        # agent 视图（校验存在性；running 的目标退回 _main_ 防卡在忙实例上）。
        rt = (_d.get("target") or "").strip() if isinstance(_d, dict) else ""
        if rt and rt != "_main_" and client is not None:
            reg0 = getattr(agent, "registry", None)
            e0 = reg0.lookup(rt) if reg0 else None
            if e0 is not None:   # running 也允许——busy 实例页面正是观测价值最大的时刻
                client["target"] = rt      # （历史正常浏览；事件流按 agent_id 分发实时可见；
                agent._active_target = rt  #   向它发消息走插话队列。旧"防卡忙实例"防御已撤）
            else:
                rt = ""
        cur = (client or {}).get("target", "_main_")
        if cur != "_main_":
            reg0 = getattr(agent, "registry", None)
            e0 = reg0.lookup(cur) if reg0 else None
            if e0 is not None and e0.agent is not None:
                await _send(ws, _sub_history_event(e0.agent.session, f"{e0.name} [{cur}]", cur))
                # 补发子 Agent 进行中的轮（同主 Agent——观测正在跑的子 Agent 是切换页的核心场景）
                cur_ev0 = _current_turn_event(e0.agent)
                if cur_ev0:
                    cur_ev0["agent_id"] = cur
                    await _send(ws, cur_ev0)
                return
            # 历史子 Agent（agent=None，磁盘恢复条目）：从磁盘加载历史（与 switch_agent 同款）——
            # /agents/<id> URL 直达时不再被复位回主视图（此前 agent=None 走"失效"分支直接回主，
            # 专属页路由打开显示的却是主 Agent 历史）
            if e0 is not None:
                try:
                    sdir = getattr(agent.session, "session_dir", None)
                    sub_meta = Path(sdir) / "agents" / cur / "meta.json" if sdir else None
                    if sub_meta and sub_meta.exists():
                        from session import Session
                        sub_session = Session.load(str(sub_meta), llm=agent.llm,
                                                   workspace=agent.session.workspace)
                        await _send(ws, _sub_history_event(sub_session, f"{e0.name} [{cur}]", cur))
                        return
                except Exception:
                    pass
            # 真失效（registry 无此条目且无存档）：退回主 session（client target 一并复位）
            if client is not None:
                client["target"] = "_main_"
        await _send(ws, _history_cached(agent))
        # 补发进行中的轮（用户提案 2026-09-02）：新连接的客户端看到当前正在跑的步骤
        cur_ev = _current_turn_event(agent)
        if cur_ev:
            await _send(ws, cur_ev)
        # 补发活动 spec：spec 面板靠 spec 事件驱动，重连不会自动重放。
        # 如果有 pending spec（committed 态），用 spec_pending 让前端渲染交互气泡。
        from spec_tools import check_pending_spec, _spec_event_payload
        from survey_tools import check_pending_survey
        if not check_pending_spec(agent) and not check_pending_survey(agent):
            if getattr(agent, "active_spec", None):
                await _send(ws, _spec_event_payload(agent))
        # 补发 pending 审批（2026-09-29 用户实锤：刷新后审批卡片消失但 Agent 仍阻塞——
        # 实时事件刷新即丢，历史恢复不渲染审批。从 extra_state 读回 → re-emit）
        _pa = (getattr(agent, "session", None) and agent.session.extra_state or {}).get("_pending_approval")
        if isinstance(_pa, dict) and _pa.get("id"):
            await _send(ws, {"type": "approval_request", "id": _pa.get("id"),
                             "tool": _pa.get("tool", ""), "detail": _pa.get("detail", "")})
        # 补发 pending 人在环步骤（2026-10-11 用户实锤：human_step 卡片是实时事件渲染，
        # 刷新/重连即丢——Agent 却仍阻塞在 human_step 上，用户看不到卡片只能干等超时）
        from survey_tools import check_pending_human_step
        check_pending_human_step(agent)
        return
    if isinstance(_d, dict) and _d.get("action") == "new_session":
        # 走 work_q：/reset 命令走和 CLI 完全相同的路径（worker dispatch → print 到 CLI）
        if _work_q is None:
            await _send(ws, {"type": "system", "text": "⚠️ 服务未接入主循环"})
            return
        _work_q.put(("user", "/reset"))
        def _sync_new():
            _broadcast_history(agent, "(新会话)")
            # 新会话已由 /reset 立即落盘（实体目录就绪）——广播列表让下拉框立刻出现新会话
            try:
                from session import list_sessions
                _broadcast({"type": "sessions", "names": list_sessions(workspace=_workspace)})
            except Exception:
                pass
        _work_q.put(("task", _sync_new))
        await _send(ws, {"type": "system", "text": "🔄 新建中…"})
        return
    if isinstance(_d, dict) and _d.get("action") == "save_session":
        name = (_d.get("name") or "").strip() or None
        p = agent.session.save(name)
        await _send(ws, {"type": "saved", "name": agent.session.name or name})
        from session import list_sessions
        _broadcast({"type": "sessions",
                    "names": list_sessions(workspace=_workspace)})
        return
    if isinstance(_d, dict) and _d.get("action") == "load_session":
        # 走 work_q：/resume 命令走和 CLI 完全相同的路径（worker dispatch → _cmd_resume → print 到 CLI）
        _ls_name = (_d.get("name") or "").strip()
        if not _ls_name:
            await _send(ws, {"type": "system", "text": "⚠️ 未指定要恢复的会话"})
            return
        if _work_q is None:
            await _send(ws, {"type": "system", "text": "⚠️ 服务未接入主循环"})
            return
        _work_q.put(("user", f"/resume {_ls_name}"))
        # 紧随其后：广播 session_history 给所有 WS 客户端（/resume 完成后串行执行）
        def _sync_loaded():
            broadcast_session_state(agent)
        _work_q.put(("task", _sync_loaded))
        await _send(ws, {"type": "system", "text": f"🔄 恢复「{_ls_name}」中…"})
        return
    if isinstance(_d, dict) and _d.get("action") == "expand_history":
        # 前端点"展开更早"：往回展开一个固定批量（15 轮 ≈ 一档）。
        # 不按 boundary 退一步——长会话滚动毕业时边界间隔常为 1（每轮毕业一次），
        # 退一个边界 = 只展开 1 轮，不符合"点一次展开一档"的预期。
        try:
            cur = int(_d.get("from") or 0)
        except (TypeError, ValueError):
            cur = 0
        # 按客户端交互目标取对应 session（页签 A 在子 Agent 视图展开时不该拿到主 session 的轮次）
        tgt = (client or {}).get("target", "_main_")
        s = agent.session
        if tgt != "_main_":
            reg0 = getattr(agent, "registry", None)
            e0 = reg0.lookup(tgt) if reg0 else None
            if e0 is not None and e0.agent is not None:
                s = e0.agent.session
        # 钳制（2026-10-09）：陈旧 expand_from（>实际轮数，读档边界越界的孳生品）会把
        # [cur-15, cur) 切成空 → 前端收到 turns=[] 且进度不减，看起来像"永远加载中"。
        cur = max(0, min(cur, len(s.turns)))
        new_start = max(0, cur - 15)
        try:
            turns = s.to_history(start_turn=new_start, end_turn=cur)
        except Exception:
            turns = []   # 切片异常兜底：回空列表（前端空回复/超时均不再卡死）
        await _send(ws, {"type": "history_expand", "turns": turns,
                         "expand_from": new_start, "total_turns": len(s.turns)})
        return
    if isinstance(_d, dict) and _d.get("action") == "resume_interrupted":
        # 中断轮续跑：恢复 _current（不新增 user_message）→ 直接续 ReAct 循环。
        # 走 work_q 的 task 通道——worker 串行执行，天然与 agent.run 互斥（busy 时排队）。
        def _do_resume():
            err = agent.resume_interrupted()
            if err == "__queued__":
                # 降级路径（2026-09-19）：中断轮被后台轮顶替——续跑指令已入队
                # （push_message wake=True 会触发新轮），不走 _resume_current。
                _broadcast({"type": "system", "text":
                            "▶ 中断轮已被后续轮顶替——续跑指令已入队（新轮接续，完整过程在上文）",
                            "transient": True})
                return
            if err:
                agent.on_event({"type": "system", "text": f"⚠️ 无法恢复：{err}", "transient": True})
                return
            # 广播 turn_resume：前端据此清掉中断轮"继续"按钮、复用原容器继续（不新建轮）
            _broadcast({"type": "turn_resume", "agent_id": "_main_"})
            agent.run("", _resume_current=True)
        _work_q.put(("task", _do_resume))
        await _send(ws, {"type": "system", "text": "▶ 恢复中断轮，从断点继续…", "transient": True})
        return
    if isinstance(_d, dict) and _d.get("action") == "insert_message":
        text = (_d.get("text") or "").strip()
        _SWITCH_CMDS = ("/branch", "/resume", "/reset", "/save", "/merge")
        if getattr(agent.session, "_current", None) is not None and text.split() and text.split()[0] in _SWITCH_CMDS:
            # 轮进行中的会话切换类命令：set_session 会换写入目标（events/toollog 落盘路径）——
            # 与运行中的轮并发 = 写入分流（2026-10-09 实锤：/branch 轮中切换 → 后半轮 toollog 记进分支，
            # 主线 steps 引用的 call_id 失联 → 重启后"(详情已失效)"）。排队到轮结束串行执行。
            _work_q.put(("user", text))
            await _send(ws, {"type": "system", "transient": True,
                             "text": f"⏳ 当前轮进行中——{text.split()[0]} 已排队，本轮结束后自动执行"})
            return
        if text.startswith("/"):   # 斜杠命令兜底（2026-10-05 用户实锤：/hold on 190 曾被当插话注入 messages）
            buf = io.StringIO()
            _pre_sess = id(agent.session)
            try:
                with contextlib.redirect_stdout(buf):
                    registry.dispatch(text, CommandContext(agent=_target_agent(client, agent), work_q=_work_q, state=_state))
                out = _clean_console_noise(buf.getvalue().strip())
            except Exception as e:
                out = f"⚠️ 命令执行出错：{type(e).__name__}: {e}"
            if out:
                await _send(ws, {"type": "system", "text": out})
            _refresh_ui_if_session_switched(agent, _pre_sess)   # /branch /resume /reset 切了会话 → 自动刷 UI
            return
        # 附图（2026-11-26 修回归：autonomous 时代的 insert 帧只带 text、本分支也不读——忙时插话的
        # 附图被悄悄丢弃）：入队通道把 data URL 落盘并转 <img> 标签随文本入队（投影 _project_imgs
        # 按 vision 门控展开，视觉模型直接看像素）；空闲兜底走原生多模态（images 直传 agent.run）。
        _imgs = _d.get("images") or []
        _busy = _state is not None and _state.get("busy") and not _state.get("answered")
        _text_q = text + ("" if (_imgs and not _busy and _work_q is not None) else _materialize_user_images(_imgs))
        if _text_q.strip():
            # target 路由（2026-10-07 用户实锤：子 Agent 页面发的"继续"被插话给了主 Agent）：
            # 插话按本客户端交互对象路由——子 Agent 的 run 同样在步边界消费 pending。
            _tgt = (client or {}).get("target", "_main_")
            _tgt_ag = None
            if _tgt != "_main_":
                _reg2 = getattr(agent, "registry", None)
                _e2 = _reg2.lookup(_tgt) if _reg2 else None
                if _e2 is not None and _e2.agent is not None:
                    _tgt_ag = _e2.agent
            if _tgt_ag is not None:
                _tgt_ag.queue_user_message(_text_q)
                await _send(ws, {"type": "system", "transient": True,
                                 "text": f"📥 已排队并将在下一步注入 '{_tgt}' 的当前任务"})
                return
            # 真态兜底（2026-10-07·20048 实锤）：前端 busy 变量可能陈旧（WS 断线重连/事件丢失），
            # 导致空闲态的消息走了插话通道——入 pending 后无下一轮消费 = 死信（"插话已入队"
            # 却始终不开新轮）。后端权威判定：agent 实际空闲 → 直接转 work_q 开新轮（同正常发送）。
            if not _busy and _work_q is not None:
                _work_q.put(("user", text, _imgs) if _imgs else ("user", text))
                await _send(ws, {"type": "system", "transient": True,
                                 "text": "✅ 已接收（agent 空闲，转入新一轮处理）…"})
            else:
                agent.queue_user_message(_text_q)
                await _send(ws, {"type": "system", "text": f"✅ 消息已入队（队列：{len(agent.pending_messages)} 条）"})
        return
    if isinstance(_d, dict) and _d.get("action") == "list_workflows":
        from workflow import workflows_info
        await _send(ws, {"type": "workflows", "items": workflows_info(_workspace)})
        return
    if isinstance(_d, dict) and _d.get("action") == "reload_workflows":
        from workflow import workflows_info, refresh_workflow_tools
        ok, broken = refresh_workflow_tools(agent.tools, _workspace, agent)
        await _send(ws, {"type": "workflows", "items": workflows_info(_workspace)})
        await _send(ws, {"type": "system", "text":
                         f"🔄 已重载工作流：{len(ok)} 可用" + (f"，{len(broken)} 个失败" if broken else "")})
        return
    # spec 批阅：用户在 WebUI 点击通过/返工后，解除 commit_spec 的阻塞
    if isinstance(_d, dict) and _d.get("action") == "spec_decision":
        from spec_tools import resolve_spec_decision
        resolve_spec_decision(agent, _d.get("decision", ""), _d.get("feedback", ""))
        return
    # survey 回答：用户在 WebUI 提交问卷答案后，解除 ask_user 的阻塞
    if isinstance(_d, dict) and _d.get("action") == "survey_decision":
        from survey_tools import resolve_survey
        resolve_survey(agent, _d.get("answers", {}))
        return
    if isinstance(_d, dict) and _d.get("action") == "approval_response":
        agent.resolve_tool_approval(_d.get("id", ""), _d.get("response", "deny"))
        return
    # 工具审批响应：用户在 WebUI 点击 同意/拒绝/一直同意 后，解除工具执行的阻塞
    if isinstance(_d, dict) and _d.get("action") == "approval_response":
        agent.resolve_tool_approval(_d.get("id", ""), _d.get("response", "deny"))
        return
    # 人在环步骤反馈：用户提交操作结果 → 解除 human_step 的阻塞
    if isinstance(_d, dict) and _d.get("action") == "human_step_response":
        from survey_tools import resolve_human_step
        resolve_human_step(agent, _d.get("id", ""), _d.get("text", ""))
        return
    # /agent 命令的 WebUI 支持：列出团队 / 切换交互目标
    if isinstance(_d, dict) and _d.get("action") == "list_team":
        reg = getattr(agent, "registry", None)
        if not reg:
            await _send(ws, {"type": "system", "text": "(多 Agent 通信未启用：无 registry)"})
        else:
            team = reg.format_team(exclude_id="", active_window=False)
            cur = (client or {}).get("target", "_main_")   # 本客户端自己的交互目标
            await _send(ws, {"type": "team_list", "team": team, "current_target": cur})
        return
    if isinstance(_d, dict) and _d.get("action") == "switch_agent":
        target_id = (_d.get("target_id") or "").strip()
        reg = getattr(agent, "registry", None)
        if not reg:
            await _send(ws, {"type": "system", "text": "(多 Agent 通信未启用：无 registry)"})
            return
        if target_id in ("_main_", "main", "back", ""):
            target_id = "_main_"
        else:
            entry = reg.lookup(target_id)
            if entry is None:
                await _send(ws, {"type": "system", "text": f"❌ agent_id='{target_id}' 不在注册表中"})
                return
            _busy = entry.status == "running"   # 允许切换 busy 实例——观测正在跑的过程正是价值所在；
            #   向它发文本走插话队列（_handle_user_input 已有路径），不会并发 run
        # 回推目标 Agent 的当前模型（2026-10-07 用户实锤：模型下拉框此前恒读主 Agent——
        # 切换交互对象后前端据此回显下拉框；注意用【切换后】的 target_id 而非 client 现值）
        _ta = agent if target_id == "_main_" else None
        if _ta is None:
            _e2 = reg.lookup(target_id)
            _ta = _e2.agent if (_e2 is not None and _e2.agent is not None) else agent
        await _send(ws, {"type": "target_model",
                         "target": target_id, "current_model": getattr(_ta, "model_name", "")})
        # —— 客户端级切换：只改本客户端的 target（多页签各与不同 Agent 交互互不干扰）——
        # agent._active_target 保留为"最后被切换的目标"（CLI 输入路由 / /api/status 全局视角用）
        if client is not None:
            client["target"] = target_id
        agent._active_target = target_id
        # —— 响应只发给切换的这个客户端；session_history 单发（其它页签视图不动）——
        await _send(ws, {"type": "system",
                         "text": "✅ 已切回主 Agent" if target_id == "_main_"
                                 else f"✅ 已切换到与 '{target_id}' 直接交互"
                                      + ("（正在执行任务：消息将排队注入其当前轮）" if _busy else "")})
        if target_id == "_main_":
            await _send(ws, _history_cached(agent))
        else:
            entry = reg.lookup(target_id)
            if entry and entry.agent:
                await _send(ws, _sub_history_event(entry.agent.session,
                                                   f"{entry.name} [{target_id}]", target_id))
            else:
                # 历史子 Agent（从磁盘恢复，agent=None）：磁盘加载历史
                try:
                    sdir = getattr(agent.session, "session_dir", None)
                    sub_meta = Path(sdir) / "agents" / target_id / "meta.json" if sdir else None
                    if sub_meta and sub_meta.exists():
                        from session import Session
                        sub_session = Session.load(str(sub_meta), llm=agent.llm,
                                                   workspace=agent.session.workspace)
                        await _send(ws, _sub_history_event(sub_session,
                                                           f"{entry.name} [{target_id}]", target_id))
                    else:
                        await _send(ws, {"type": "system", "text": f"⚠️ 子 Agent '{target_id}' 的存档不存在"})
                except Exception as e:
                    await _send(ws, {"type": "system", "text": f"⚠️ 加载子 Agent 历史失败：{type(e).__name__}: {e}"})
        return
    if isinstance(_d, dict) and _d.get("action") == "open_coze":
        from workflow import workflows_info
        name = _d.get("name")
        url = next((it["coze_url"] for it in workflows_info(_workspace)
                    if it["name"] == name or it["tool"] == name), "") or "https://www.coze.com"
        await _send(ws, {"type": "coze_url", "url": url, "name": name})
        return
    if isinstance(_d, dict) and _d.get("action") == "debug_run":
        await _start_debug_run(ws, agent, _d.get("name", ""), _d.get("inputs") or {})
        return
    # —— 工作流热调试：替换节点配置 / 单节点重跑（保持上次 debug 的上下文）——
    if isinstance(_d, dict) and _d.get("action") == "hotswap_node":
        await _hotswap_node(ws, agent, _d)
        return
    if isinstance(_d, dict) and _d.get("action") == "rerun_node":
        await _rerun_node(ws, agent, _d)
        return
    if isinstance(_d, dict) and _d.get("action") == "list_node_outputs":
        await _list_node_outputs(ws, _d)
        return
    if isinstance(_d, dict) and _d.get("action") == "eval_node_output":
        await _eval_node_output(ws, _d)
        return
    if isinstance(_d, dict) and _d.get("action") == "rag_build":
        await _start_rag_build(ws)
        return
    # —— 反馈已插件化（2026-10-15 用户提案）：feedback_meta/feedback 两个 WS action 退役，
#    由随包播种插件 feedback 提供（POST /api/feedback/meta + /api/feedback/submit，
#    逻辑同源 import feedback.py）——

    # 文本消息
    text, images = _parse_client_msg(raw)
    text = text.strip()
    # 远程来源首行前缀（用户提案 2026-11-20）：remote_message 帧带 _from（发送方 host:port，
    # 见 remote_tools._self_tag）——消费方一眼看清"这条是哪个实例发来的"。本机 WebUI/CLI
    # 消息不带 _from，零影响；旧版对端亦不带（保持原样）。expect_reply 协议行必须留在行首
    # （agent.py 按 ^⟨expect_reply:…⟩ 正则剥头挂轮元数据），有协议行时前缀插在协议行之后。
    _from_tag = str((_d or {}).get("_from") or "").strip() if isinstance(_d, dict) else ""
    if _from_tag and text:
        _from_tag = _from_tag.replace("\n", " ").replace("\r", " ")[:64]
        _pfx = f"【{_from_tag} 实例发来的消息】"
        if text.startswith("⟨expect_reply:"):
            _nl = text.find("\n")
            text = (text[:_nl + 1] + _pfx + "\n" + text[_nl + 1:]) if _nl != -1 else f"{text}\n{_pfx}"
        else:
            text = f"{_pfx}\n{text}"
    if not text and not images:
        return

    # —— 按客户端交互目标路由：本客户端切到了某个子 Agent → 文本直达该 Agent ——
    # （与 CLI /agent 切换后的直连语义对齐；多页签互不影响：其它页签仍走主 Agent work_q）
    _tgt = (client or {}).get("target", "_main_")
    if _tgt != "_main_" and not text.startswith("/"):
        reg0 = getattr(agent, "registry", None)
        e0 = reg0.lookup(_tgt) if reg0 else None
        if e0 is None or e0.agent is None:
            # 目标已失效（进程重启后 registry 重建）：复位回主 Agent 并提示
            if client is not None:
                client["target"] = "_main_"
            await _send(ws, {"type": "system", "text": f"⚠️ '{_tgt}' 已不在线，本客户端已切回主 Agent；消息将发给主 Agent"})
            _tgt = "_main_"
        elif e0.status == "running" or getattr(e0.agent, "busy", False):
            # 子 Agent 正在跑（异步任务中）：走插话队列（下一步边界注入），不并发 run
            e0.agent.queue_user_message(text)
            await _send(ws, {"type": "system", "transient": True,
                             "text": f"📥 已排队并将在下一步注入 '{_tgt}' 的当前任务"})
            return
        else:
            # 空闲：task 进 work_q（与主 Agent run 同 worker 串行——agent.run 非线程安全）。
            # 交互期间临时接通事件流（on_event=broadcast 带 agent_id → 只推给与该 Agent
            # 交互的客户端），平时异步任务保持无事件流。
            _sub = e0.agent
            def _run_sub(_a=_sub, _t=text):
                _old = getattr(_a, "on_event", None)
                _a.on_event = agent.on_event
                try:
                    _a.run(_t)
                finally:
                    _a.on_event = _old
            if _work_q is not None:
                _work_q.put(("task", _run_sub))
                await _send(ws, {"type": "system", "transient": True, "text": f"✅ 已发送给 '{_tgt}'，处理中…"})
            else:
                await _send(ws, {"type": "system", "text": "⚠️ 服务未接入主循环（work_q 缺失）"})
            return
    # _tgt == "_main_"（或已复位）：走原有主 Agent 路径

    # @name <任务>：直接派活子 Agent（用户提案 2026-10-15，Slack 式 @ 提及）——
    # 复用 agent_prompt 工具全链路（声明解析/实例化/异步派发/回执路由）；caller=user →
    # fire-and-forget：完成通知直推用户（后台通知卡片），不打扰主 Agent。与主 Agent
    # busy 无关（子 Agent 独立异步跑），不进 work_q；行首 @ 才匹配（邮箱/正文不误触）。
    _at = re.match(r"^@([\w\-]+)\s+(.+)", text, re.S)
    if _at:
        _name, _prompt = _at.group(1), _at.group(2).strip()
        # 该声明已有【正在跑】的实例 → 直接插话注入（同子 Agent 页面语义）：用户在对话流里
        # 连发 @ 不会撞 agent_prompt 的"[忙] 先 wait_subagents"拒绝，而是接着当前任务追加。
        _reg = getattr(agent, "registry", None)
        _busy = None
        if _reg is not None:
            try:
                with _reg._lock:
                    for _e in list(_reg._agents.values()):
                        # 忙判据与 agent_prompt 内一致：entry.status == "running"（占位即标，
                        # 实例刚创建就命中）——只看 agent.busy 会漏（那标志进 run 循环才置，
                        # 2026-10-15 旁路实测：r2 落回 agent_prompt 的"[忙]"拒绝即此因）
                        if _e.name == _name and (_e.status == "running"
                                                 or getattr(_e.agent, "busy", False)):
                            _busy = _e
                            break
            except Exception:
                _busy = None
        if _busy is not None:
            try:
                _busy.agent.queue_user_message(f"@用户：{_prompt}")
                await _send(ws, {"type": "system", "transient": True,
                                 "text": f"📥 '{_busy.agent_id}' 正在跑——已注入当前任务（下一步边界生效）"})
            except Exception as e:
                await _send(ws, {"type": "system", "text": f"⚠️ @{_name} 注入失败：{type(e).__name__}: {e}"})
            return
        try:
            # assembly="history=on"（用户提案 2026-10-15）：用户直派默认接续该子 Agent 的历史
            # （复用同名活实例时装配完整 history——"@coder 接着上次那件事"的自然预期）；
            # 新建实例无历史，此参数无害。主 Agent 派活仍默认关（自己按需显式传）。
            _rv = agent.tools.call("agent_prompt", {"name": _name, "prompt": _prompt,
                                                    "agent_id": _name,   # 必传（2026-11-15）：@name 同名单实例线
                                                    "caller": "user", "assembly": "history=on"})
            await _send(ws, {"type": "system", "text": f"📨 {str(_rv)[:400]}"})
        except Exception as e:
            await _send(ws, {"type": "system", "text": f"⚠️ @{_name} 派活失败：{type(e).__name__}: {e}"})
        return

    _SWITCH_CMDS = ("/branch", "/resume", "/reset", "/save", "/merge")
    if getattr(agent.session, "_current", None) is not None and text.split() and text.split()[0] in _SWITCH_CMDS:
        # 轮进行中的会话切换类命令：set_session 会换写入目标（events/toollog 落盘路径）——
        # 与运行中的轮并发 = 写入分流（2026-10-09 实锤：/branch 轮中切换 → 后半轮 toollog 记进分支，
        # 主线 steps 引用的 call_id 失联 → 重启后"(详情已失效)"）。排队到轮结束串行执行。
        _work_q.put(("user", text))
        await _send(ws, {"type": "system", "transient": True,
                         "text": f"⏳ 当前轮进行中——{text.split()[0]} 已排队，本轮结束后自动执行"})
        return
    # 斜杠命令（即时处理，不进 work_q）
    if text.startswith("/"):
        buf = io.StringIO()
        _pre_sess = id(agent.session)
        try:
            with contextlib.redirect_stdout(buf):
                registry.dispatch(text, CommandContext(agent=_target_agent(client, agent), work_q=_work_q, state=_state))
            out = _clean_console_noise(buf.getvalue().strip())
        except Exception as e:
            out = f"⚠️ 命令执行出错：{type(e).__name__}: {e}"
        if out:
            await _send(ws, {"type": "system", "text": out})
        _refresh_ui_if_session_switched(agent, _pre_sess)   # /branch /resume /reset 切了会话 → 自动刷 UI
        return

    # 普通对话：忙时走"中途注入"（下一步边界模型即可见、可改向），闲时正常入队下一轮。
    # 事件经 broadcast 自动推回（agent.run 在 worker 线程跑时触发）。
    if _work_q is None:
        await _send(ws, {"type": "system", "text": "⚠️ 服务未接入主循环（work_q 缺失）"})
        return
    if _state is not None and _state.get("busy") and not _state.get("answered"):
        # Agent 正在跑：入 pending_messages，本步边界注入，不另起下一轮
        # （附图落盘 + <img> 标签进文本——插话走纯文本注入通道，2026-09-29）
        agent.queue_user_message(text + _materialize_user_images(images))
        await _send(ws, {"type": "system", "transient": True,
                         "text": f"📥 已排队并将在下一步注入当前任务（队列 {len(agent.pending_messages)} 条）"})
    else:
        _work_q.put(("user", text, images) if images else ("user", text))
        # transient=True：前端走右下角 toast（2s 消失）而非永久气泡——瞬时状态不该留在消息流里
        await _send(ws, {"type": "system", "transient": True, "text": "✅ 已接收，处理中…"})


def _materialize_user_images(images) -> str:
    """把 WebUI 上传的 data URL 图片落盘到 repo images/，返回 " <img>文件名</img>" 文本后缀。
    仅用于【插话/入队】等纯文本注入通道（投影时它们是 turn.user_message 的一部分）；
    空闲新轮走 agent.run(images=) 原生多模态通道（投影构造 image_url 块），不走这里。
    （2026-09-29 修：此前 server 解析出 images 后从未使用——WebUI 上传的截图被静默丢弃；
    2026-10-14 修：注释早已声明 <img> 形态（用户裁定 2026-10-03 插话原生看图），但代码
    一直在写死文本括号形态——括号不被 _IMG_TAG_RE 命中，视觉模型永远看不到插话附图。）"""
    if not images:
        return ""
    import base64 as _b64
    from session import repo_images_dir
    try:
        out_dir = repo_images_dir(_workspace)
    except Exception:
        return ""
    tags = []
    for i, durl in enumerate(images):
        m = re.match(r"data:image/([A-Za-z0-9+.-]+);base64,(.+)", str(durl or ""), re.S)
        if not m:
            continue
        ext = m.group(1).lower().replace("jpg", "jpeg")
        fn = f"user_{int(time.time())}_{i}.{ext}"
        try:
            (out_dir / fn).write_bytes(_b64.b64decode(m.group(2)))
            # <img> 标签形态（用户裁定 2026-10-03：插话原生看图）：投影层 _project_imgs
            # 按当前模型 vision 门控展开——视觉模型直接 image_url 块看像素、非视觉模型
            # 才降级文字占位（旧的固定"无视觉能力"文案对视觉模型是误导）。
            tags.append(f"<img>{fn}</img>")
        except Exception:
            pass
    return (" " + " ".join(tags)) if tags else ""


def _parse_client_msg(raw: str):
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data.get("text", ""), data.get("images") or []
    except Exception:
        pass
    return raw, []


async def _start_debug_run(ws, agent, name, inputs):
    """工作流调试执行：读画布 → 包成 task 进 work_q（与聊天串行）→ 逐节点事件经 broadcast 推流。"""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", Path(name).name).strip("_") or "workflow"
    jf = _WF_DIR / f"{safe}.json"
    xf = _WF_DIR / f"{safe}.xml"
    canvas = None
    if jf.exists():
        canvas = json.loads(jf.read_text(encoding="utf-8"))
    elif xf.exists():
        try:
            from workflow_xml import xml_to_canvas
            canvas = xml_to_canvas(xf.read_text(encoding="utf-8"))
        except Exception as e:
            await _send(ws, {"type": "wf_debug_error", "text": f"XML 解析失败：{type(e).__name__}: {e}"})
            return
    else:
        await _send(ws, {"type": "wf_debug_error", "text": f"工作流 {name!r} 不存在"})
        return
    if _work_q is None:
        await _send(ws, {"type": "wf_debug_error", "text": "服务未接入主循环（work_q 缺失）"})
        return
    await _send(ws, {"type": "wf_debug_start", "name": name})

    def run_it():
        try:
            from workflow import execute_debug

            def on_node(ev: dict):
                phase = ev.get("phase")
                if phase == "round":
                    # 逐轮事件：批处理/循环节点每轮迭代完成（调试页白框实时增长 + 轮次下拉）
                    _broadcast({"type": "wf_debug_round", "id": ev.get("id"),
                                "round": ev.get("round"), "outputs": ev.get("outputs")})
                    return
                _broadcast({
                    "type": "wf_debug_node_start" if phase == "start" else "wf_debug_node_end",
                    "id": ev.get("id"), "title": ev.get("title"),
                    "ntype": ev.get("ntype"), "outputs": ev.get("outputs"),
                })
            exit_dict, order, trace = execute_debug(
                canvas, inputs or {}, tools=agent.tools, llm=agent.llm, on_node=on_node)
            _broadcast({"type": "wf_debug_done", "exit": exit_dict, "order": order, "trace": trace})
        except Exception as e:
            _broadcast({"type": "wf_debug_error", "text": f"{type(e).__name__}: {e}"})

    _work_q.put(("task", run_it))


async def _hotswap_node(ws, agent, msg: dict):
    """WS action: hotswap_node — 接收一段 XML 节点定义（或完整的替换节点 JSON），替换画布中对应节点。
    不改 edges、不动 ctx.node_outputs，下次 rerun_node 用新配置执行。"""
    import xml.etree.ElementTree as ET
    from workflow_xml import parse_xml_fragment
    from workflow import _debug_ctx as _dc
    if not _dc.get("ctx"):
        await _send(ws, {"type": "wf_debug_error", "text": "没有缓存的调试上下文——请先跑一次 debug_run"})
        return
    nid = str(msg.get("id", ""))
    xml_frag = (msg.get("xml") or "").strip()
    if not nid or not xml_frag:
        await _send(ws, {"type": "wf_debug_error", "text": "需要 id + xml"})
        return
    try:
        # 解析 XML 片段为节点 dict
        root = ET.fromstring(f"<node id=\"{nid}\">{xml_frag}</node>")
    except ET.ParseError as e:
        await _send(ws, {"type": "wf_debug_error", "text": f"XML 解析失败: {e}"})
        return
    # 在 nodes 里找到并替换
    from workflow import _debug_ctx as _dc
    nodes = _dc.get("nodes", {})
    old = nodes.get(nid)
    if old is None:
        await _send(ws, {"type": "wf_debug_error", "text": f"节点 {nid!r} 不在画布中"})
        return
    # 保留 id/type，覆盖 data（新 XML 片段只提供 data 层的增量）
    ntype = old["type"]
    new_data = parse_xml_fragment(root, ntype)
    old["data"] = {**old["data"], **new_data}  # 增量 merge
    await _send(ws, {"type": "wf_debug_hotswap", "id": nid, "text": f"节点 {nid} 配置已热替换"})


async def _rerun_node(ws, agent, msg: dict):
    """WS action: rerun_node — 用缓存 ctx 单跑指定节点，返回新的 outputs。
    不跑扇出/后续节点，只跑这一个。"""
    from workflow import _debug_ctx as _dc, _run_node_with_batch, NODE_HANDLERS
    ctx = _dc.get("ctx")
    nodes = _dc.get("nodes", {})
    if not ctx or not nodes:
        await _send(ws, {"type": "wf_debug_error", "text": "没有缓存的调试上下文——请先跑一次 debug_run"})
        return
    nid = str(msg.get("id", ""))
    node = nodes.get(nid)
    if not node:
        await _send(ws, {"type": "wf_debug_error", "text": f"节点 {nid!r} 不在画布中"})
        return
    handler = NODE_HANDLERS.get(str(node.get("type")))
    if not handler:
        await _send(ws, {"type": "wf_debug_error", "text": f"节点 {nid} 类型不支持"})
        return
    try:
        result = _run_node_with_batch(node, handler, ctx)
        outs = result.get("outputs") or {}
        ctx.node_outputs[nid] = outs   # 更新缓存
        await _send(ws, {"type": "wf_debug_rerun", "id": nid, "outputs": outs, "port": result.get("port", "")})
    except Exception as e:
        import traceback
        await _send(ws, {"type": "wf_debug_error", "text": f"重跑 {nid} 失败: {type(e).__name__}: {e}\n{traceback.format_exc()}"})


async def _list_node_outputs(ws, msg: dict):
    from workflow import _debug_ctx as _dc
    ctx = _dc.get("ctx")
    if not ctx:
        await _send(ws, {"type": "wf_debug_error", "text": "没有缓存——请先跑一次 debug_run"})
        return
    nodes = _dc.get("nodes", {})
    raw_ids = str(msg.get("node_ids", "") or "")
    ids = [x.strip() for x in raw_ids.replace("，", ",").split(",") if x.strip()] if raw_ids else []
    items = []
    targets = ids if ids else list(ctx.node_outputs.keys())
    for nid in targets:
        outs = ctx.node_outputs.get(nid)
        if outs is None: continue
        n = nodes.get(nid, {})
        items.append({"id": nid, "type": n.get("type","?"),
                      "title": (n.get("data",{}).get("nodeMeta",{}).get("title","")),
                      "ntype": str(n.get("type","")), "outputs": outs})
    await _send(ws, {"type": "wf_debug_outputs", "items": items})


async def _eval_node_output(ws, msg: dict):
    from workflow import _debug_ctx as _dc
    ctx = _dc.get("ctx")
    if not ctx:
        await _send(ws, {"type": "wf_debug_error", "text": "请先 debug_run"})
        return
    nid = str(msg.get("id", ""))
    script = (msg.get("script") or "").strip()
    outs = ctx.node_outputs.get(nid)
    if outs is None:
        await _send(ws, {"type": "wf_debug_error", "text": f"节点 {nid} 无输出"})
        return
    if not script:
        await _send(ws, {"type": "wf_debug_error", "text": "请提供 script"})
        return
    try:
        code = compile(script, f"<eval:{nid}>", "eval")
        local_vars = {"output": outs}
        result = eval(code, {"__builtins__": __builtins__}, local_vars)
        await _send(ws, {"type": "wf_debug_eval", "id": nid, "result": str(result) if result is not None else "(空)"})
    except SyntaxError:
        try:
            code = compile(script, f"<eval:{nid}>", "exec")
            local_vars = {"output": outs}
            exec(code, {"__builtins__": __builtins__}, local_vars)
            val = local_vars.get("_", None)
            await _send(ws, {"type": "wf_debug_eval", "id": nid, "result": str(val) if val is not None else "(空)"})
        except Exception as e2:
            await _send(ws, {"type": "wf_debug_error", "text": f"[脚本错误] {type(e2).__name__}: {e2}"})
    except Exception as e:
        await _send(ws, {"type": "wf_debug_error", "text": f"[脚本错误] {type(e).__name__}: {e}"})
async def _start_rag_build(ws):
    """RAG 建库：校验 → 包成 task 进 work_q（与聊天串行）→ 进度/完成事件经 broadcast 推流。"""
    inst = get_rag()
    cfg = config.load_rag_config(_workspace)
    if inst is None:
        await _send(ws, {"type": "rag_index_error", "text": "RAG 未启用或模型路径无效，请先保存有效配置"})
        return
    docs_dir = cfg.get("docs_dir", "")
    if not docs_dir or not Path(docs_dir).exists():
        await _send(ws, {"type": "rag_index_error", "text": f"docs_dir 不存在：{docs_dir}"})
        return
    if _work_q is None:
        await _send(ws, {"type": "rag_index_error", "text": "服务未接入主循环（work_q 缺失）"})
        return
    await _send(ws, {"type": "rag_index_start"})

    def run_it():
        try:
            def on_progress(done, total, f):
                _broadcast({"type": "rag_index_progress", "done": done, "total": total, "file": f})
            res = inst.index_dir(
                docs_dir,
                exts=tuple(cfg.get("exts") or [".md", ".txt", ".json"]),
                exclude_globs=cfg.get("exclude_globs") or [],
                lines_per=cfg.get("lines_per", 60),
                overlap=cfg.get("overlap", 15),
                batch=cfg.get("batch", 32),
                on_progress=on_progress,
            )
            _broadcast({"type": "rag_index_done", **res})
        except Exception as e:
            _broadcast({"type": "rag_index_error", "text": f"{type(e).__name__}: {e}"})

    _work_q.put(("task", run_it))


# ===================== 服务启停（供 chat.py / commands.py 调用） =====================

def lan_urls(port) -> list:
    """枚举本机网卡 IPv4，返回 [http://<ip>:<port>/ ...]（供局域网设备连接提示）。"""
    urls = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None):
            ip = info[4][0]
            if ":" in ip or ip.startswith("127."):
                continue
            u = f"http://{ip}:{port}/"
            if u not in urls:
                urls.append(u)
    except Exception:
        pass
    return urls or [f"http://<本机IP>:{port}/"]


def open_browser(port):
    """在本机默认浏览器打开 WebUI。"""
    try:
        webbrowser.open(f"http://127.0.0.1:{port}/")
    except Exception:
        pass


def server_status() -> dict:
    running = _server is not None and getattr(_server, "started", False)
    return {
        "running": running,
        "port": _port,
        "local_url": f"http://127.0.0.1:{_port}/" if _port else "",
        "lan_urls": lan_urls(_port) if _port else [],
        "error": _server_error,
    }


def start_server(*, agent, work_q, mcp_mgr=None, workspace=WORKSPACE, port=8000, state=None):
    """启动内嵌 Web 服务（后台 daemon 线程跑 uvicorn），注入 agent/work_q/state。
    state 为 chat 主循环的 state dict（含 busy），供 WS 文本按忙/闲路由。
    返回 (ok, msg)。端口被占 / 已在运行 → (False, 原因)。"""
    global _agent, _work_q, _mcp_mgr, _workspace, _server, _port, _server_thread, _server_error, _state
    if _server is not None:
        return (False, f"服务已在运行（端口 {_port}），先用 /web stop 再启动")
    # 端口探测（占用则立即失败，不进 uvicorn）
    #   2026-09-19 修：加 SO_REUSEADDR——否则刚重启（旧进程 TIME_WAIT）预检会误判"已占用"，
    #   表现为 setsid 重启脚本失败、实例掉线（CNB 容器实测：旧进程 kill 后 5s 内再起必报占用）。
    #   uvicorn 自身默认也开该选项，故预检与真实监听语义自此一致。
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", port))
    except OSError:
        return (False, f"端口 {port} 已占用或无权限")
    _agent, _work_q, _mcp_mgr, _workspace, _state = agent, work_q, mcp_mgr, workspace, state
    # 插件 HTTP 路由挂载（插件 SDK）：插件 register_route 注册的路由在 server 启动时统一
    # 挂上（CLI 模式无 server 时挂起，起服务时挂——/web 后起的服务同样吃到）。
    try:
        import plugins as _plugins
        _n = _plugins.attach_routes(app)
        if _n and state is not None:
            print(f"[plugins] 已挂载 {_n} 条插件路由")
    except Exception:
        pass
    # 团队下拉框推送源（用户提案 2026-09-17）：sub-agent 注册/注销（成员集合变化）→
    # 广播 team_changed 通知前端重拉团队列表。add_on_change 同 id 覆盖（/web stop 再
    # start 不叠订阅）；无 WS 客户端时 _broadcast 直接 return，纯 CLI 零开销。
    _reg = getattr(agent, "registry", None)
    if _reg is not None:
        _reg.add_on_change("_webui_", lambda: _broadcast({"type": "team_changed"}))
    # 本机回发地址（2026-09-17·expect_reply 用户提案）：remote_message(expect_reply=True) 的
    # 回执要能打回来——lan ip 探测（UDP connect 8.8.8.8 取本端地址，不真发包）+ 服务端口。
    try:
        import remote_tools as _rt
        _ip = "127.0.0.1"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as _s:
            _s.connect(("8.8.8.8", 80))
            _ip = _s.getsockname()[0]
        _rt.MY_URL = f"http://{_ip}:{port}"
    except Exception:
        pass
    _port, _server_error = port, None
    config_obj = uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning")
    srv = uvicorn.Server(config_obj)
    _server = srv

    def _run():
        global _main_loop, _server_error
        loop = asyncio.new_event_loop()
        _main_loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(srv.serve())
        except Exception as e:
            _server_error = f"{type(e).__name__}: {e}"
        finally:
            _main_loop = None

    _server_thread = threading.Thread(target=_run, daemon=True)
    _server_thread.start()
    # 等 uvicorn 起来（serve() 内部置 started=True）
    for _ in range(40):
        if srv.started:
            break
        if _server_error:
            break
        time.sleep(0.1)
    if not srv.started:
        _server = None
        return (False, f"启动失败：{_server_error or '未知原因'}")
    # 自定义端点重放（2026-11-16：serve_endpoint 注册的 /custom/* 路由——盘上清单重挂，零丢失）
    try:
        from endpoint_tools import restore_all
        _n = restore_all(app)
        if _n:
            print(f"[endpoints] 已重挂 {_n} 条自定义端点（.agent/endpoints.json）")
    except Exception as _e:
        print(f"[endpoints] 自定义端点重放失败（忽略）：{_e}")
    return (True, f"服务已启动 @ 0.0.0.0:{port}")


def stop_server():
    """停止服务并释放端口。返回 (ok, msg)。"""
    global _server, _main_loop, _clients
    if _server is None:
        return (False, "服务未运行")
    port = _port
    try:
        _server.should_exit = True
    except Exception:
        pass
    _server = None
    _main_loop = None
    _clients = []          # 断开所有 WS 客户端
    return (True, f"服务已停止（端口 {port} 已释放）")


def stop_server_if_running():
    """chat 退出兜底：若 /web 起过服务，停掉释放端口（无服务时 no-op）。"""
    if _server is not None:
        stop_server()
