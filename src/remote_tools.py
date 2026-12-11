# -*- coding: utf-8 -*-
"""remote_tools.py —— 多 agt 实例组网（远端工具统一走 remote_call_tool）。

远端工具调用姿势（2026-10-12 用户裁定：唯一入口 remote_call_tool）：
  remote_call_tool(remote_instance_id="<id>", name="工具名", arguments={...})
  → route_remote_call POST 到远程实例的 /api/tool/exec → 远程工具箱同步执行
  → 结果（前缀 [remote:数字]）作为 tool result 回本地上下文。
旧姿势（普通工具 arguments 里带 remote_instance_id/server_id）已退役，_exec_tool 里保留
pop 兼容层（防历史投影里模型仍按旧姿势传参，2026-10-12 裁定）。

连接管理（remote_connect/disconnect/list）+ settings.json remote_servers 持久化
（启动自动重连，失败标 offline 不炸启动）。

设计要点：
  - 远端工具直执行（远程不跑 LLM、不进对方 session）——远程实例只当"手"用；
    与 WS 消息驱动（"脑"，带对方 session 上下文）互补。
  - file_version 跨实例语义：同一远程文件的连续 edit 必须持续带同一 server_id
    （远程乐观锁才对得上）——由 main.yml 的 {func:load_remote_instances()} 注入文案引导。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

from tools import Tool

import logging
_LOG = logging.getLogger("agt.remote_tools")

_LOCK = threading.RLock()
REMOTE_SERVERS: dict[str, dict] = {}   # server_id → {url, status, tools_count, session_name, model, checked_at}
EXEC_TIMEOUT = 180                      # 工具直执行 HTTP 超时（远程可能跑长任务）
PROBE_TIMEOUT = 5                       # 连接探测超时
MY_URL: str = ""                        # 本机回发地址（server.py 启动时设置 http://<lan_ip>:<port>；
                                        # 空=expect_reply 不可用——CLI 无服务时发不了回执）


def _self_tag() -> str:
    """本实例标识（供对端首行标注"谁发来的"，用户提案 2026-11-20）：MY_URL 剥 scheme →
    host:port（如 127.0.0.1:8000）。MY_URL 空（CLI 裸进程）→ ""——对端据此不加前缀。
    随 remote_message 帧的 _from 字段传给对端消费侧（server.py 文本入口据此拼首行前缀）。"""
    u = (MY_URL or "").strip()
    if not u:
        return ""
    try:
        from urllib.parse import urlsplit
        sp = urlsplit(u if "://" in u else "http://" + u)
        if sp.hostname:
            return f"{sp.hostname}:{sp.port}" if sp.port else sp.hostname
    except Exception:
        pass
    return u.replace("https://", "").replace("http://", "").rstrip("/")


# ===================== 持久化（session 存档 extra_state.remote_servers） =====================

_AGENT = None   # make_remote_tools 时注入（_persist_current 要触发 session 落盘）


def _is_self_url(url: str) -> bool:
    """url 是否指向本实例自己（防自连）：用 MY_URL（server 启动时设 http://<lan_ip>:<port>）
    的端口比对——host 为 localhost/127.0.0.1 时端口相同即自己；同 lan ip 同端口亦为自己。
    MY_URL 空（CLI 裸进程）不过滤（单实例无自连场景）。"""
    if not MY_URL:
        return False
    try:
        from urllib.parse import urlparse
        a, b = urlparse(MY_URL), urlparse(url)
        if not a.port or not b.port:
            return False
        return a.port == b.port and (b.hostname in ("127.0.0.1", "localhost", a.hostname))
    except Exception:
        return False


def _load_persisted() -> dict[str, str]:
    """迁移源（旧版本遗留：全局 settings.json 的 remote_servers——串台时代所有实例共享的份）。
    2026-09-18 二轮裁定改存【session 存档】（extra_state.remote_servers——连接表跟 session 走：
    切会话=切组网；新会话空表开始）：读侧仅在存档无该键时做一次性迁移，写侧不再碰任何文件。"""
    try:
        import config
        st = config.load_runtime_settings() or {}
        rs = st.get("remote_servers") or {}
        out = {str(k): str(v) for k, v in rs.items() if k and v}
        return {k: v for k, v in out.items() if not _is_self_url(v)}
    except Exception:
        return {}


def _persist_current():
    """触发 session 落盘（remote_servers 由 agent.capture_runtime_state 从 REMOTE_SERVERS
    收集进 extra_state——与 scheduler 同款单一真源模式；本函数不再直写任何文件）。"""
    ag = _AGENT
    if ag is None:
        return
    try:
        ag.session.save()
    except Exception:
        pass


def restore_servers(servers: dict):
    """从 session 存档恢复连接表（Agent.restore_runtime_state 在 set_session 后调）。
    先清表（切会话=切组网：旧 session 的连接不带到新 session）；后台线程探测入表
    （连不上标 offline 保留配置；自连过滤）。存档无键时读全局遗留份做一次性迁移。"""
    items = {str(k): str(v) for k, v in (servers or {}).items() if k and v}
    if not items:
        items = _load_persisted()

    def _do():
        with _LOCK:
            REMOTE_SERVERS.clear()
        for sid, url in items.items():
            if _is_self_url(url):
                continue
            info = probe_server(url)
            with _LOCK:
                if info is not None:
                    REMOTE_SERVERS[sid] = {**info, "checked_at": time.time()}
                else:
                    REMOTE_SERVERS[sid] = REMOTE_SERVERS.get(sid) or {
                        "url": url, "status": "offline", "tools_count": 0,
                        "session_name": "", "model": "", "checked_at": 0}

    threading.Thread(target=_do, daemon=True).start()


# ===================== 探测与路由 =====================

def _norm_loopback(url: str) -> str:
    """localhost → 127.0.0.1 归一（2026-10-11 用户实锤）：
    Windows 的 getaddrinfo('localhost') 优先返回 IPv6 ::1，而 websocket-client 只连接
    【第一个解析地址】——不是双栈回落（裸 socket.create_connection 会回落，它不会）；
    对端 agt server 绑 0.0.0.0（仅 IPv4）→ 连 [::1]:9014 → 立即 WinError 10013
    （WSAEACCES，非 10061），表现为 remote_message/ask 100% 持续失败（重试无用）。
    统一在传输层把 localhost 换成 127.0.0.1；其它 host 原样返回。"""
    try:
        from urllib.parse import urlsplit, urlunsplit
        sp = urlsplit(url if "://" in url else "ws://" + url)
        if (sp.hostname or "").lower() == "localhost":
            netloc = "127.0.0.1" + (f":{sp.port}" if sp.port else "")
            return urlunsplit((sp.scheme, netloc, sp.path, sp.query, sp.fragment))
    except Exception:
        pass
    return url


def _http_json(url: str, payload: dict | None, timeout: float) -> tuple[bool, dict | str]:
    """POST JSON → (ok, parsed)。GET 探测传 payload=None。异常转 (False, 错误文案)。"""
    url = _norm_loopback(url)
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b"{}"
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, json.loads(r.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            body = ""
        return False, f"HTTP {e.code}: {body or e.reason}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _hub_repo_of(url: str) -> str:
    """url 是否指向「实例 Hub 代服务的实例」——http://host:9100/<repo>（路径恰一段、非 api）。
    hub 子进程实例 headless 无端口，只能经 hub 的 /<repo>/api/*、/<repo>/ws 可寻址 API 面访问
    （2026-12-12 用户实锤：remote_connect 填 hub 实例页 URL 连不上）。返回 repo 名，非 hub 形态返回空串。"""
    try:
        from urllib.parse import urlsplit as _us
        sp = _us(url if "://" in url else "http://" + url)
        segs = [s for s in (sp.path or "").split("/") if s]
        return segs[0] if len(segs) == 1 and segs[0] != "api" else ""
    except Exception:
        return ""


def probe_server(url: str) -> dict | None:
    """探测远端（POST /api/status）→ 摘要 dict；失败返回 None。
    hub 休眠实例（hub=True, offline=True, ready=False）→ 注册为 sleeping（首条消息/工具调用
    由 hub 自动唤醒）——连接不必等冷启，看板轮询 status 也不会把它拉起来。"""
    url = (url or "").strip().rstrip("/")
    if not url:
        return None
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    ok, st = _http_json(f"{url}/api/status", None, PROBE_TIMEOUT)
    if not ok or not isinstance(st, dict):
        return None
    # url 以归一形态存表（2026-10-11）：localhost → 127.0.0.1——remote_list 显示直观，
    # 且任何后续直接用 it['url'] 拼请求的代码（team_tools 等）自动避开 IPv6 ::1 陷阱
    url = _norm_loopback(url)
    hub_repo = _hub_repo_of(url)
    if st.get("hub") and st.get("offline"):
        return {"url": url, "status": "sleeping", "hub": True, "repo": str(st.get("repo") or hub_repo),
                "tools_count": 0, "session_name": st.get("session_name") or "",
                "model": st.get("model") or "", "recap": "", "checked_at": time.time()}
    if not st.get("ready"):
        return None
    info = {"url": url, "status": "online",
            "tools_count": st.get("tools_count") or 0,
            "session_name": st.get("session_name") or "",
            "model": st.get("model") or "",
            "recap": (st.get("recap") or "")[:200],   # 实例级 recap（远端看板展示，2026-09-30）
            "checked_at": time.time()}
    if hub_repo:
        info["hub"] = True
    return info


def _auto_server_id(url: str, existing: set) -> str:
    """从 url 推导默认 server_id（remote_connect 未传时的自动生成）。
    127.0.0.1/localhost → agt-{port}（本地隧道场景端口是唯一区分维度——如 SSH 隧道 8300→远端 8000）；
    远程主机 → agt-{host}-{port}（清洗非法字符）；hub 代服务实例 → hub-{repo 去盘符前缀}
    （同一 hub 下多个实例同端口，必须按 repo 区分）。冲突时 -2/-3 递增。"""
    import re as _re
    from urllib.parse import urlparse as _up
    hub_repo = _hub_repo_of(url)
    if hub_repo:
        # D--Project-GameFramework → Project-GameFramework（去盘符前缀，保留可读性）
        tail = hub_repo[hub_repo.index("--") + 2:] if "--" in hub_repo[:4] else hub_repo
        base = "hub-" + (_re.sub(r"[^0-9a-zA-Z-]+", "-", tail).strip("-") or "inst")
    else:
        try:
            u = _up(url if "//" in url else "http://" + url)
            host, port = (u.hostname or "remote"), u.port
        except Exception:
            host, port = "remote", None
        if host in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
            base = f"agt-{port}" if port else "agt-local"
        else:
            h = _re.sub(r"[^0-9a-zA-Z-]+", "-", host).strip("-")
            base = f"agt-{h}-{port}" if port else f"agt-{h}"
    sid, n = base, 2
    while sid in existing:
        sid = f"{base}-{n}"
        n += 1
    return sid


def connect(server_id: str, url: str) -> str:
    """注册一个远程实例（探测成功才入表）。server_id 留空时自动生成（推荐）：
    本地 url → agt-{端口}（隧道场景）；远程 → agt-{host}-{端口}；同 url 重复连接幂等复用。"""
    server_id = (server_id or "").strip()
    if _is_self_url(url):
        return (f"[拒绝自连] {url} 指向本实例自己（端口与 MY_URL 相同）。"
                "远程路由的本意是操作【另一个】实例；本机执行直接用工具（remote_instance_id 不填）")
    info = probe_server(url)
    if info is None:
        return f"[连接失败] {url} 探测无响应或 Agent 未就绪（检查 URL/端口/服务是否在跑）"
    with _LOCK:
        if not server_id:
            # 幂等：同 url 已在表 → 复用其 id（offline 恢复/重复连接场景）
            for k, v in REMOTE_SERVERS.items():
                if v.get("url") == info["url"]:
                    server_id = k
                    break
            if not server_id:
                server_id = _auto_server_id(url, set(REMOTE_SERVERS))
        else:
            # url 与 id 一对一：显式改名时移除同 url 的旧 id 条目（防同 url 双 id 并存混乱）
            for k in [k for k, v in REMOTE_SERVERS.items()
                      if v.get("url") == info["url"] and k != server_id]:
                del REMOTE_SERVERS[k]
        REMOTE_SERVERS[server_id] = info
    _persist_current()
    if info.get("status") == "sleeping":
        return (f"✅ 已连接 '{server_id}' → {info['url']}（hub 实例·休眠——首条消息/工具调用自动唤醒，"
                f"冷启约 30s~5min；也可在 hub 页手动启动）。"
                f"远端工具用 remote_call_tool(remote_instance_id=\"{server_id}\", name=..., arguments=...) 执行。")
    return (f"✅ 已连接 '{server_id}' → {info['url']}"
            f"（{info['tools_count']} 工具 · session={info['session_name']} · model={info['model']}"
            f"{' · hub 代服务' if info.get('hub') else ''}）。"
            f"远端工具用 remote_call_tool(remote_instance_id=\"{server_id}\", name=..., arguments=...) 执行。")


def disconnect(server_id: str) -> str:
    with _LOCK:
        it = REMOTE_SERVERS.pop(server_id, None)
    if it is None:
        return f"[未找到] 没有名为 '{server_id}' 的远程连接（remote_list 查看现有连接）"
    _persist_current()
    return f"✅ 已断开 '{server_id}'（{it['url']}）并从持久化配置移除"


def list_servers() -> str:
    with _LOCK:
        items = list(REMOTE_SERVERS.items())
    if not items:
        return ("当前无远程实例连接。用 remote_connect(remote_instance_id, url) 注册——"
                "例如 remote_connect(\"comfy\", \"http://192.168.1.2:8000\")")
    lines = ["已连接的远程 agt 实例（远端工具用 remote_call_tool(remote_instance_id=<id>, name=..., arguments=...) 在其上执行）："]
    for sid, it in items:
        age = int(time.time() - (it.get("checked_at") or 0))
        lines.append(f"- {sid}: {it['url']} [{it['status']}] · {it.get('tools_count', '?')} 工具 · "
                     f"session={it.get('session_name', '?')} · model={it.get('model', '?')} · {age}s 前探测")
    return "\n".join(lines)


# —— 本实例回执地址（remote bg 回发用，2026-11-17）——
# remote_call_tool 在远端触发的超时转后台任务，完成通知须回**调用方实例**而非远端自己
# （用户实锤：结果进了远端 agent 的 inbox，调用者干等）。chat.web_main 启动时注入本实例
# 的 url+callback_token；远端 /api/tool/exec 转后台时把该地址写进 bg owner，完成回调按
# 外部注入协议 POST 回本实例 /api/callback → 进本实例 inbox 并唤醒。
_SELF_CB: dict = {"url": "", "token": ""}


def set_self_callback(url: str, token: str) -> None:
    """注册本实例的回调地址（chat.web_main 在 start_server 成功后注入；CLI 模式不注入=保持旧行为）。"""
    _SELF_CB["url"] = (url or "").rstrip("/")
    _SELF_CB["token"] = token or ""


def route_remote_call(server_id: str, name: str, args: dict) -> str:
    """server_id 路由执行：POST /api/tool/exec → 结果文本（前缀 [remote:id]）。
    请求体附带本实例 callback（若已注入）——远端超时转后台的 bg 任务完成时把回执
    POST 回调用方（进本实例 inbox），而不是误投远端自己的 agent。"""
    with _LOCK:
        it = REMOTE_SERVERS.get(server_id)
    if it is None:
        known = ", ".join(sorted(REMOTE_SERVERS)) or "无已连接实例"
        return f"[未知实例 id] '{server_id}'——remote_list 查看已连接实例（{known}）"
    body = {"name": name, "arguments": args}
    if _SELF_CB.get("url") and _SELF_CB.get("token"):
        body["callback"] = {"url": _SELF_CB["url"], "token": _SELF_CB["token"],
                            "caller": "agt-remote-tool"}
    ok, resp = _http_json(f"{it['url']}/api/tool/exec", body, EXEC_TIMEOUT)
    if not ok or not isinstance(resp, dict):
        # 连接失败：标 offline 保留配置（下次 connect 或 reconnect 恢复）
        with _LOCK:
            if server_id in REMOTE_SERVERS:
                REMOTE_SERVERS[server_id]["status"] = "offline"
        return f"[remote:{server_id}] 连接失败：{resp if isinstance(resp, str) else '响应异常'}（已标 offline）"
    if not resp.get("ok"):
        return f"[remote:{server_id}] {resp.get('error') or '执行失败'}"
    return f"[remote:{server_id}] {resp.get('result')}"




# ===================== 跨实例消息通信（WS 消息级——"脑"通道） =====================
# 与工具级路由（/api/tool/exec，"手"通道）互补：消息发给对方 agent，它带自己的 session
# 上下文跑一轮 LLM 处理（消耗它的 token）。remote_message 异步送达即返；remote_ask
# 挂流等 _done 聚合 answer。

def _ws_endpoint(url: str) -> str:
    """http(s) url → ws(s) 端点（/ws）。"""
    u = _norm_loopback(url).strip().rstrip("/")
    if u.startswith("https://"):
        u = "wss://" + u[8:]
    elif u.startswith("http://"):
        u = "ws://" + u[7:]
    elif not u.startswith(("ws://", "wss://")):
        u = "ws://" + u
    return u + "/ws"


def _ws_send_collect(url: str, text: str = "", wait_done: bool = False, timeout: float = 30,
                     ack_timeout: float = 10.0, payload: dict = None) -> tuple[str, list[str]]:
    """WS 客户端：发一条消息；wait_done=True 时挂流收 answer 直到 _done（或 timeout）。
    payload: 自定义发送体（None=普通文本 {"text","images"}）。ask 用它发 JSON action
    （{"action":"ask",...}）——远端据此走 ask 消费端（临时 agent/只读工具可用/不写它历史），
    而不是当普通用户消息跑一整轮 agent.run。
    返回 (状态说明, answer 文本段列表)。异常转错误文案不抛。"""
    try:
        import websocket   # websocket-client（run_python 沙箱已验证环境可用）
    except ImportError:
        return ("[缺依赖] websocket-client 未安装（pip install websocket-client）。\n"
                "提示：remote_ask/remote_message 可在【本机直接调用】（发起方本机连目标实例的 WS），"
                "无需经 remote_call_tool 转到对端执行——本机已装该包时直连姿势不受此影响。", [])
    import threading as _th

    answers, state = [], {"ack": False, "done": False, "err": ""}
    done_ev = _th.Event()

    def _on_msg(_ws, raw):
        try:
            m = json.loads(raw)
        except Exception:
            return
        t = m.get("type")
        if t == "user":                      # 对方 session 已记录消息 = 送达回执
            state["ack"] = True
        elif t == "answer":
            answers.append(m.get("text") or m.get("content") or "")
        elif t == "_done":
            state["done"] = True
            try:
                _ws.close()
            except Exception:
                pass
            done_ev.set()
        elif t == "message_queued":          # 对方正忙：消息进了它的插话队列（也算送达）
            state["ack"] = True
        elif t == "system":                  # 服务端 busy 分支的直发回执是 system 文案而非
            # message_queued 类型（8000→20055 实锤 2026-11-04：消息实际入队并被消费，但回执
            # 类型不匹配 → 客户端 10s 超时误报"未收到送达回执"）——按文案识别为送达：
            # 已排队（插话队列）/已入队/已接收（转入新一轮）/已注入。
            _tx = str(m.get("text") or "")
            if any(_k in _tx for _k in ("已排队", "已入队", "已接收", "已注入")):
                state["ack"] = True

    # 连接建立（带退避重试，2026-10-11 用户实锤：20048→tabletools:9014 偶发 WinError 10013——
    # 每条消息新建 WS 用完即断 → 主动关闭方堆积 TIME_WAIT（netstat 实测 25+ 条），
    # 新连接的四元组撞上 TIME_WAIT 时 Windows 报 WSAEACCES(10013)。瞬态错误，重试即愈：
    # 3 次退避（0.3/0.8/2s），对端真挂时总开销仅多 ~3s）
    ws_app = None
    _last_err = ""
    for _attempt in range(3):
        state["err"] = ""
        ws_app = websocket.WebSocketApp(
            _ws_endpoint(url), on_message=_on_msg,
            on_error=lambda w, e: (state.update(err=str(e)), done_ev.set()))
        _th.Thread(target=ws_app.run_forever, daemon=True,
                   kwargs={"ping_interval": 20}).start()
        deadline = time.time() + 5
        while time.time() < deadline and not state["err"]:
            try:
                if ws_app.sock and ws_app.sock.connected:
                    break
            except Exception:
                pass
            time.sleep(0.1)
        if not state["err"] and ws_app.sock and ws_app.sock.connected:
            break
        _last_err = state["err"] or "超时"
        try:
            ws_app.close()
        except Exception:
            pass
        done_ev.clear()
        if _attempt < 2:
            time.sleep((0.3, 0.8, 2.0)[_attempt])
    else:
        return (f"[连接失败] {url}/ws（{_last_err}；已重试 3 次——若为 WinError 10013 系"
                f"短连接撞 TIME_WAIT 的瞬态错误，稍后再试或减少并发消息）"), []
    _payload = payload if isinstance(payload, dict) else {"text": text, "images": []}
    try:
        ws_app.send(json.dumps(_payload, ensure_ascii=False))
    except Exception as e:
        return f"[发送失败] {type(e).__name__}: {e}", []
    if not wait_done:
        # 异步语义：等送达回执（user/message_queued），最多 ack_timeout
        ack_dl = time.time() + ack_timeout
        while time.time() < ack_dl and not state["ack"] and not state["err"]:
            time.sleep(0.1)
        try:
            ws_app.close()
        except Exception:
            pass
        return ("已送达（对方将异步处理）" if state["ack"]
                else "已发送（未收到送达回执——连接已建立，消息应已入队）"), []
    done_ev.wait(timeout=timeout)
    try:
        ws_app.close()
    except Exception:
        pass
    if state["done"] or answers:
        return ("完成" if state["done"] else f"超时（>{int(timeout)}s，收到部分回答）"), answers
    return (f"[无回答] 对方 {int(timeout)}s 内未完成本轮（可能在忙长任务——"
            f"稍后用工具级调用 remote_ask 或看对方 session）" if not state["err"]
            else f"[错误] {state['err']}"), answers


def send_message(server_id: str, message: str, expect_reply: bool = False, _agent=None) -> str:
    """异步消息：发给对方 agent 后立即返回（fire-and-forget + 未确认转可靠投递）。
    它将带着自己的 session 上下文异步跑一轮处理（消耗它的 LLM）。送达确认 = 收到
    user/message_queued 回执；首发确认即返回——否则转入后台可靠投递（用户提案
    2026-11-18：异步跟进+带 rmid 重发，对端新版本幂等去重，终态推送通知）。
    expect_reply（2026-09-17·用户提案）：True=期望对方完成时回发 answer——消息头注入
    ⟨expect_reply:url⟩ 协议行（对方剥头挂轮元数据，本轮 answer 生成后临时 connect 回发；
    需本机 WebUI 服务在线——MY_URL 已设，CLI 裸进程不支持）。"""
    with _LOCK:
        it = REMOTE_SERVERS.get(server_id)
    if it is None:
        known = ", ".join(sorted(REMOTE_SERVERS)) or "无已连接实例"
        return f"[未知实例 id] '{server_id}'（remote_list 查看：{known}）"
    _turn = len(getattr(getattr(_agent, "session", None), "turns", []) or [])   # 当前轮号（处理中轮未入 turns）
    fp = _msg_fingerprint(server_id, message, expect_reply, _turn, _self_tag())   # 工具调用指纹（协议头注入前算——只含原始参数）
    note = ""
    if expect_reply:
        if not MY_URL:
            return ("[expect_reply 失败] 本机回发地址未知（MY_URL 未设置——需 WebUI 服务启动；"
                    "CLI 裸进程收不到回执，请用 remote_ask 或去掉 expect_reply）")
        message = f"⟨expect_reply:{MY_URL}⟩\n{message}"
        note = "（对方完成时将回发回答唤醒你）"
    status, _ = _ws_send_collect(it["url"], wait_done=False, timeout=10, ack_timeout=10,
                                 payload={"text": message, "images": [], "_from": _self_tag(), "_fp": fp})
    _tail = f"：{message[:80]}" + ("…" if len(message) > 80 else "")
    if "已送达" in status:
        return f"[remote:{server_id}] {status}{note}{_tail}"
    # —— 未拿到送达证据 → 转可靠投递（用户提案 2026-11-18）——
    # 三次丢消息实锤（10-24 20055→20048、11-17 03:12 8200→8000 瞬态吞、11-18 换血窗口）
    # 都是"连接建立但无回执/无轮启动"——fire-and-forget 静默丢。后台重发至拿到 ack
    #（payload 带 _rmid，对端幂等去重），终态 push 通知发送方 agent。
    import random as _rd
    rmid = f"rm_{int(time.time()*1000):x}{_rd.randrange(1 << 20):05x}"
    threading.Thread(target=_deliver_reliable, daemon=True,
                     args=(server_id, message, rmid, _agent, note, fp)).start()
    return (f"[remote:{server_id}] {status}{note}{_tail}\n"
            f"⏳ 首发未确认——已转可靠投递（rmid={rmid}，至多 {len(_DELIVERY_RETRIES)} 次重试、"
            f"约 {sum(_DELIVERY_RETRIES) // 60} 分钟窗口；对方确认送达或最终失败会推送通知你）")


# 可靠投递重试间隔（秒）：首发未确认后的异步跟进节奏——总窗口 ~5 分钟
_DELIVERY_RETRIES = (30, 90, 180)


def _msg_fingerprint(remote_instance_id: str, message: str, expect_reply: bool,
                     turn_no: int = 0, sender: str = "") -> str:
    """工具调用指纹（用户方案 2026-11-25：工具调用参数 + 当前轮号）：sha1(规范化 JSON)[:16]。
    覆盖发送内容 / 发送对象 / 其它工具参数 / 当前轮号 / 发送方——同轮内的可靠投递重发与
    手滑连发同指纹（对端去重）；跨轮再发同内容 = 新意图（轮号不同）放行；不同发送方
    （多实例互发同内容）互不误吞。在 expect_reply 协议头注入【之前】计算（只含原始参数）。"""
    import hashlib as _hl
    basis = json.dumps({"tool": "remote_message", "to": remote_instance_id,
                        "message": message, "expect_reply": bool(expect_reply),
                        "turn": int(turn_no or 0), "from": sender or ""},
                       ensure_ascii=False, sort_keys=True)
    return "fp_" + _hl.sha1(basis.encode("utf-8")).hexdigest()[:16]


def _deliver_reliable(server_id: str, message: str, rmid: str, agent=None, note: str = "", fp: str = "") -> None:
    """可靠投递后台线程：按 _DELIVERY_RETRIES 间隔重发（payload 带 _rmid，对端新版本
    幂等去重；老版本无去重——重发仅在"无任何回执"时发生，消息实际已到但回执丢失的
    窗口很窄，重复处理风险可接受）。终态 push 发送方 agent：重试后送达 / 最终失败。"""
    import threading as _th
    for i, wait_s in enumerate(_DELIVERY_RETRIES, 1):
        time.sleep(wait_s)
        with _LOCK:
            it = REMOTE_SERVERS.get(server_id)
        if it is None:
            return   # 实例已断开——放弃
        try:
            status, _ = _ws_send_collect(it["url"], wait_done=False, timeout=10, ack_timeout=10,
                                         payload={"text": message, "_rmid": rmid, "_fp": fp, "_from": _self_tag()})
        except Exception as e:
            status = f"[异常] {e}"
        if "已送达" in status:
            _LOG.info("可靠投递 %s rmid=%s 第 %d 次送达", server_id, rmid, i + 1)
            if agent is not None:
                try:
                    agent.push_message(
                        f"✅〔remote_message 可靠投递〕→ {server_id} 第 {i + 1} 次尝试确认送达"
                        f"（rmid={rmid}）{note}：{message[:120]}"
                        + ("…" if len(message) > 120 else ""), source="remote_delivery")
                except Exception:
                    pass
            return
    _LOG.warning("可靠投递 %s rmid=%s 最终失败（%d 次）", server_id, rmid, len(_DELIVERY_RETRIES) + 1)
    if agent is not None:
        try:
            agent.push_message(
                f"❌〔remote_message 投递失败〕→ {server_id} 持续无送达确认（首发"
                f"+{len(_DELIVERY_RETRIES)} 次重试、~{sum(_DELIVERY_RETRIES) // 60} 分钟窗口，rmid={rmid}）：\n"
                f"{message[:200]}" + ("…" if len(message) > 200 else "")
                + "\n对方可能不在线/换血中/回执异常——建议稍后重发或改用 remote_ask。",
                source="remote_delivery")
        except Exception:
            pass


def ask(server_id: str, question: str, timeout: int = 120) -> str:
    """同步问答：发 WS JSON action=ask，挂流等对方【ask 消费端】回答（2026-10-22 统一语义：
    对方拷贝上下文 + 临时 agent——只读/召回类工具可用、写类拒绝、60s 无答则清空工具直答）。
    它是旁路询问：不写对方 session/events/历史，也不改动对方环境。
    适合"问它一个它才知道的问题"（它的环境/进度/配置）。"""
    with _LOCK:
        it = REMOTE_SERVERS.get(server_id)
    if it is None:
        known = ", ".join(sorted(REMOTE_SERVERS)) or "无已连接实例"
        return f"[未知实例 id] '{server_id}'（remote_list 查看：{known}）"
    _asker = f"远程实例 {MY_URL}" if MY_URL else "远程实例"
    # 新版对端：action=ask → ask 消费端（不跑 agent.run、不写历史）；
    # 旧版对端：不识别该 action → 落到 _parse_client_msg 取 text 当普通消息（行为降级但可用）。
    # cb（2026-11-10 用户实锤·迟到补偿）：本机地址随请求带给对端——若本端 timeout 先到断开、
    # 对端随后才算出回答，对端经此地址反向 WS 把迟到答案投回本端 inbox（不丢失）。
    status, answers = _ws_send_collect(
        it["url"], question, wait_done=True, timeout=timeout,
        payload={"action": "ask", "text": question, "asker": _asker, "cb": MY_URL or ""})
    body = "\n".join(a for a in answers if a).strip()
    if body:
        return f"[remote:{server_id}] {body}"
    late = ("；对端仍在计算，若随后产出回答会以「迟到回答」消息送达你的 inbox"
            if "timeout" in status.lower() or "超时" in status else "")
    return f"[remote:{server_id}] {status}{late}"


# ===================== 工具（make_remote_tools） =====================

def make_remote_tools(agent) -> list[Tool]:
    """远程实例工具组。agent 注入 _AGENT（_persist_current 触发 session 落盘用——
    2026-09-18 二轮：remote_servers 存 session 存档 extra_state，与 scheduler 同款模式）。"""
    global _AGENT
    _AGENT = agent

    def remote_connect(remote_instance_id: str = "", url: str = "") -> str:
        """连接一个远程 agt 实例（remote_call_tool 与 remote_message/remote_ask 的目标注册入口）。
        url 如 http://192.168.1.2:8000（探测 /api/status 成功才注册）。remote_instance_id 可省略
        ——自动生成（本地 url→agt-{端口}，远程→agt-{host}-{端口}，重复连接同 url 幂等复用），
        返回消息里带最终 id。连接后远端工具统一用 remote_call_tool(remote_instance_id="<id>",
        name=..., arguments=...) 执行（结果前缀 [remote:数字]；旧姿势普通工具 arguments 里带
        remote_instance_id 仍兼容）。连接表随 session 存档持久化（读档恢复；切会话=切组网）。"""
        return connect(remote_instance_id, url)

    def remote_disconnect(remote_instance_id: str) -> str:
        """断开并移除一个远程实例连接（从持久化配置删除）。"""
        return disconnect(remote_instance_id)

    def remote_list() -> str:
        """列出已连接的远程 agt 实例（id/url/状态/工具数/session）。"""
        return list_servers()

    def remote_message(remote_instance_id: str, message: str, expect_reply: bool = False) -> str:
        """向远程实例的 agent 异步发一条消息（fire-and-forget）：送达即返回，它带自己的
        session 上下文异步处理（消耗它的 LLM）。适合通报/派活——如告知框架修复、
        让它开始一个任务。要拿回答用 remote_ask。
        expect_reply=True（2026-09-17·用户提案）：派活后期望对方完成时回发回答——对方
        answer 生成后将临时 connect 本机回发（本机收到回执即被唤醒继续处理）；需本机
        WebUI 服务在线（CLI 裸进程收不到回执）。"""
        try:
            agent.recap_interact("r:" + remote_instance_id)
        except Exception:
            pass
        return send_message(remote_instance_id, message, expect_reply=expect_reply, _agent=agent)

    def remote_ask(remote_instance_id: str, question: str, timeout: int = 120) -> str:
        """向远程实例的 agent 提问并等待它的最终回答（挂流到回答完成，默认 120s）。
        对端按【ask 消费端】统一语义处理（2026-10-22）：拷贝它的上下文 + 临时 agent——
        只读/召回类工具可用（它能自查自己的文件/记忆），run_shell/run_python/写类工具拒绝，
        60s 内没收敛出回答则清空工具直接作答；**不写对方 session/events/历史**、不改动其环境。
        适合问"只有它才知道"的事（它的环境/它的进度/它的配置）。"""
        try:
            agent.recap_interact("r:" + remote_instance_id)
        except Exception:
            pass
        return ask(remote_instance_id, question, timeout)

    def remote_call_tool(remote_instance_id: str, name: str, arguments: dict = None) -> str:
        """在远端 agt 实例上调用它的工具——【远端调用统一通道】（2026-10-12·用户裁定：普通工具
        不再带 remote_instance_id 路由参数，调远端一律走本工具）。remote_instance_id: 目标实例
        （remote_list 查）；name: 远端工具名（任意——文件/命令/服务/诊断/远端独有 MCP/外置工具；
        可先 name="get_tool_schemas" 探远端全量工具清单）；arguments: 工具参数 dict——误传 JSON
        字符串会自动反序列化为 dict，解析失败则报错提示。"""
        if isinstance(arguments, str):
            try:
                import json as _json
                arguments = _json.loads(arguments)
            except Exception:
                return ("[错误] arguments 需为 JSON 对象（dict）；收到字符串且无法反序列化："
                        f"{arguments[:200]!r}")
        if not isinstance(arguments, dict):
            return f"[错误] arguments 需为 JSON 对象（dict），收到 {type(arguments).__name__}"
        try:
            agent.recap_interact("r:" + remote_instance_id)
        except Exception:
            pass
        return route_remote_call(remote_instance_id, name, arguments)

    return [Tool(remote_connect), Tool(remote_disconnect), Tool(remote_list),
            Tool(remote_message), Tool(remote_ask), Tool(remote_call_tool)]
