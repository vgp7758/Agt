"""test_instance_hub.py —— 实例 Hub 隔离冒烟（p_a5937f79 步骤 10）。

覆盖：
  ① 注册表扫描解码（_origin.txt 真值 / 启发式兜底 / projects.json 合并 / state.json 持久化）
  ② start/stop/status（含重复拉起防护、并发激活只拉一次、manual 登记不重拉）
  ③ 离线历史渲染（构造小 events+meta 断言 to_history 切片）
  ④ 消息激活转发闭环（页面文本 → hub 拉子进程 → 桥注入 → 回声到页面）
  ⑤ 桥 WS 断连清理（实例退出 → offline + 页面断连提示）
  ⑥ headless 模式桥循环（mock agent：rpc list_sessions 经 _handle_user_input 共用链路往返 +
     shutdown 优雅退出）

隔离：临时 repos 根 + 假 workspace + mock 实例子进程（echo 桥协议）；session.REPOS_DIR 与
迁移开关全部 monkeypatch——不碰生产 ~/.agt。
运行：pytest test/test_instance_hub.py（仓库根）
"""
import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from aiohttp import web, WSMsgType
import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import instance_hub as ih                                     # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_session(tmp_path_factory, monkeypatch):
    """session 模块全局隔离（autouse）：hub 的页面握手会经 to_thread 调 _list_sessions_sync
    → session._repo_sessions_dir——不隔离的话进程级迁移开关是 False，会把开发仓库根
    sessions/ 与 ~/.agt/sessions 的存量目录当真值搬进真实 repos 根（污染 + 巨慢）。
    REPOS_DIR/legacy 源全指临时目录 + 迁移开关全关。"""
    import session as sess_mod
    root = tmp_path_factory.mktemp("sess_repos")
    monkeypatch.setattr(sess_mod, "REPOS_DIR", root)
    monkeypatch.setattr(sess_mod, "SESSIONS_DIR", root / "_legacy")
    monkeypatch.setattr(sess_mod, "_LEGACY_SESSIONS_DIR", root / "_legacy2")
    monkeypatch.setattr(sess_mod, "_ALL_MIGRATED", True)
    monkeypatch.setattr(sess_mod, "_MIGRATED_FLAT_TO_FOLDER", True)
    monkeypatch.setattr(sess_mod, "_MIGRATED_HASH", True)
    yield


# ---------------- mock 实例子进程脚本（echo 桥协议） ----------------

MOCK_INSTANCE_SRC = '''\
import asyncio, json, os, sys
import aiohttp

def main():
    a = sys.argv[1:]
    url = a[a.index("--hub") + 1] if "--hub" in a else ""
    repo = url.rsplit("/", 1)[-1]

    async def run():
        async with aiohttp.ClientSession() as sess:
            async with sess.ws_connect(url, heartbeat=30) as w:
                await w.send_json({"type": "hello", "repo": repo, "workspace": os.getcwd(),
                                   "pid": os.getpid(), "version": "mock-0.0.1",
                                   "model": "mock-model", "models": [{"name": "mock"}],
                                   "first_run": False})
                async for m in w:
                    if m.type != aiohttp.WSMsgType.TEXT:
                        break
                    try:
                        d = json.loads(m.data)
                    except Exception:
                        continue
                    t = d.get("type")
                    if t == "rpc":
                        await w.send_json({"type": "rpc_resp", "rid": d.get("rid"),
                                           "ev": {"type": "system",
                                                  "text": "MOCK_ECHO:" + str(d.get("raw"))[:120]}})
                    elif t == "send_message":
                        await w.send_json({"type": "event",
                                           "ev": {"type": "answer",
                                                  "text": "MOCK_ANS:" + str(d.get("text"))}})
                    elif t == "ping":
                        await w.send_json({"type": "pong"})
                    elif t == "http":
                        # P1 HTTP 桥转发 e2e：echo method/path/body（测 hub 侧转发与回填）
                        import base64 as _b64
                        await w.send_json({"type": "http_resp", "rid": d.get("rid"),
                                           "status": 200,
                                           "content_type": "application/json",
                                           "body_b64": _b64.b64encode(json.dumps({
                                               "echo_method": d.get("method"),
                                               "echo_path": d.get("path"),
                                               "echo_body": _b64.b64decode(
                                                   d.get("body_b64") or "").decode("utf-8", "replace"),
                                           }).encode()).decode()})
                    elif t == "shutdown":
                        await w.send_json({"type": "bye"})
                        break
    asyncio.run(run())

if __name__ == "__main__":
    main()
'''


# ---------------- 进程内 hub 服务器（线程跑独立 loop，端口 0  ephemeral） ----------------

class HubServer:
    def __init__(self, hub: ih.InstanceHub):
        self.hub = hub
        self.loop = asyncio.new_event_loop()
        self.port = 0
        self.ready = threading.Event()
        self._runner = None
        self._th = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        asyncio.set_event_loop(self.loop)

        async def hold():
            self._runner = web.AppRunner(ih.create_app(self.hub))
            await self._runner.setup()
            site = web.TCPSite(self._runner, "127.0.0.1", 0)
            await site.start()
            self.port = site._server.sockets[0].getsockname()[1]
            self.hub._hub_url = f"ws://127.0.0.1:{self.port}"
            self.ready.set()
            try:
                while True:
                    await asyncio.sleep(0.2)
            finally:
                await self._runner.cleanup()

        try:
            self.loop.run_until_complete(hold())
        except Exception:
            pass

    def start(self) -> "HubServer":
        self._th.start()
        assert self.ready.wait(10), "hub 服务器启动超时"
        return self

    def submit(self, coro, timeout=60):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _page_client(self, repo: str):
        return await aiohttp.ClientSession().ws_connect(
            f"ws://127.0.0.1:{self.port}/ws/page/{repo}", heartbeat=30)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 repos 根 + 两个假 workspace + mock 实例脚本 + 注入 spawn_cmd 的 hub。"""
    ih._HIST_CACHE.clear()
    root = tmp_path / "repos"
    root.mkdir()
    ws1 = tmp_path / "ws1"
    ws1.mkdir()
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    key1 = ih.encode_workspace(ws1)
    key2 = ih.encode_workspace(ws2)
    for key, ws in ((key1, ws1), (key2, ws2)):
        d = root / key
        d.mkdir()
        (d / "_origin.txt").write_text(str(ws), encoding="utf-8")
    mock_py = tmp_path / "mock_instance.py"
    mock_py.write_text(MOCK_INSTANCE_SRC, encoding="utf-8")
    hub = ih.InstanceHub(repos_root=root, state_path=tmp_path / "hub" / "state.json",
                         spawn_cmd=[sys.executable, str(mock_py),
                                    "--hub", "{hub_ws}", "--workspace", "{workspace}"])
    hub.scan()
    srv = HubServer(hub).start()
    yield {"tmp": tmp_path, "root": root, "ws1": ws1, "ws2": ws2,
           "key1": key1, "key2": key2, "hub": hub, "srv": srv}
    # 清理：停掉可能残留的实例子进程 + hub 服务器（cleanup 竞态告警无害，吞掉）
    try:
        for repo in list(hub.instances):
            srv.submit(hub.stop_instance(repo), timeout=15)
    except Exception:
        pass
    try:
        if srv._runner is not None:
            asyncio.run_coroutine_threadsafe(srv._runner.cleanup(), srv.loop).result(5)
    except Exception:
        pass
    try:
        srv.loop.call_soon_threadsafe(srv.loop.stop)
    except Exception:
        pass


# ---------------- ① 注册表扫描解码 ----------------

def test_registry_scan_decode(env):
    hub = env["hub"]
    hub.scan()
    assert env["key1"] in hub.repos and env["key2"] in hub.repos
    assert hub.repos[env["key1"]].workspace == env["ws1"].resolve() or \
        str(hub.repos[env["key1"]].workspace) == str(env["ws1"])
    # projects.json 合并
    pj = env["ws1"] / ".agent" / "projects.json"
    pj.parent.mkdir(parents=True, exist_ok=True)
    pj.write_text(json.dumps({"projects": [{"name": "演示项目组"}]}), encoding="utf-8")
    hub.scan()
    assert hub.repos[env["key1"]].projects == ["演示项目组"]
    # 无 _origin.txt 且路径不可解析 → workspace None（只登记不拉起）
    bad = env["root"] / "Z--nonexistent-xyz"
    bad.mkdir()
    hub.scan()
    assert hub.repos["Z--nonexistent-xyz"].workspace is None
    # state.json 持久化（manual 登记落盘）
    hub.register_manual(env["key1"], os.getpid(), 8000)
    st = json.loads((env["tmp"] / "hub" / "state.json").read_text(encoding="utf-8"))
    assert st[env["key1"]]["mode"] == "manual" and st[env["key1"]]["pid"] == os.getpid()
    # scan 后 manual 句柄还原
    hub2 = ih.InstanceHub(repos_root=env["root"], state_path=env["tmp"] / "hub" / "state.json")
    hub2.scan()
    assert hub2.instances[env["key1"]].mode == "manual"
    assert hub2.instances[env["key1"]].pid == os.getpid()


def test_encode_decode_roundtrip(env):
    for ws in (env["ws1"], env["ws2"]):
        key = ih.encode_workspace(ws)
        d = env["root"] / key
        d.mkdir(exist_ok=True)
        (d / "_origin.txt").write_text(str(ws), encoding="utf-8")
        got = ih.decode_workspace(key, base=env["root"])
        assert got is not None and str(got) == str(ws.resolve()) or str(got) == str(ws)


# ---------------- ② start/stop/status + 重复拉起防护 ----------------

def test_start_stop_status(env):
    hub, srv = env["hub"], env["srv"]
    repo = env["key1"]

    async def scenario():
        h1 = await hub.start_instance(repo, timeout=30)
        assert h1.online and h1.pid
        # 重复 start → 同一进程（幂等）
        h2 = await hub.start_instance(repo, timeout=5)
        assert h2.pid == h1.pid
        # 并发 start → 只拉一次（per-repo 锁 + 幂等）
        hs = await asyncio.gather(*(hub.start_instance(repo, timeout=5) for _ in range(3)))
        assert len({x.pid for x in hs}) == 1
        st = hub.status(repo)
        assert st["online"] and st["alive"] and st["mode"] == "subprocess"
        assert st["model"] == "mock-model" and st["pid"] == h1.pid
        # 手工登记不重拉（活 pid）
        hub.register_manual(env["key2"], os.getpid())
        with pytest.raises(RuntimeError):
            await hub.start_instance(env["key2"], timeout=5)
        # stop → 进程退出、句柄清理
        r = await hub.stop_instance(repo)
        assert r["ok"]
        await asyncio.sleep(0.3)
        assert hub.status(repo)["managed"] is False
    srv.submit(scenario(), timeout=90)

def test_scan_never_clobbers_live_handles(env):
    """scan 覆写活句柄回归（comfy 两连 offline 实锤 2026-12-11）：
    /api/instances 每次轮询都 scan——若 scan 无条件用 state 壳句柄覆写 instances，
    活句柄的 ws/hello/proc/ready 全丢：hello 注册信号落进壳、start 轮询等原句柄
    永远不置位、超时后把桥接完好的活实例杀掉。恢复语义只属于启动时刻。"""
    hub, srv = env["hub"], env["srv"]
    repo = env["key1"]

    async def scenario():
        h1 = await hub.start_instance(repo, timeout=30)
        assert h1.online and h1.pid
        # state.json 已被 spawn/hello 的 _save_state 写入本条目
        st = json.loads((env["tmp"] / "hub" / "state.json").read_text(encoding="utf-8"))
        assert st[repo]["pid"] == h1.pid and st[repo]["mode"] == "subprocess"
        hub.scan()                      # 模拟页面 3s 轮询触发的 scan
        assert hub.instances.get(repo) is h1, "scan 覆写了活句柄！"
        assert hub.status(repo)["online"] is True
        assert hub.status(repo)["pid"] == h1.pid
        # 启动时刻恢复语义仍然工作：instances 清空后 scan 应从 state 补壳
        hub.instances.clear()
        hub.scan()
        h2 = hub.instances.get(repo)
        assert h2 is not None and h2.pid == h1.pid and h2.proc is None
        assert hub.status(repo)["managed"] is False or h2.ws is None  # 壳：未桥接
        await hub.stop_instance(repo)
    srv.submit(scenario(), timeout=60)


def test_start_early_death_detection(env, tmp_path):
    """进程装配中死亡 → 轮询 <1s 级提前报错（不等满超时）。
    教训 2026-12-11（comfy 实锤）：旧实现单次 wait_for(120s) 一刀切——重仓库冷装配
    ~2min（7 MCP npx/OAuth + 13k 步会话 + 48 子 Agent）差几秒没赶上 hello 就被
    terminate；且进程早死时也要白等满超时才报错。"""
    hub, srv = env["hub"], env["srv"]
    repo = env["key1"]
    death_py = tmp_path / "death_instance.py"
    death_py.write_text("import sys, time\ntime.sleep(1)\nsys.exit(3)\n", encoding="utf-8")
    hub2 = ih.InstanceHub(repos_root=env["root"], state_path=tmp_path / "hub2" / "state.json",
                          spawn_cmd=[sys.executable, str(death_py),
                                     "--hub", "{hub_ws}", "--workspace", "{workspace}"])
    hub2.scan()

    async def scenario():
        t0 = time.time()
        with pytest.raises(RuntimeError) as ei:
            await hub2.start_instance(repo, timeout=120)
        dt = time.time() - t0
        # 死亡脚本 1s 后退出——提前检出应在数秒内，绝不白等 120s
        assert dt < 30, f"早死未提前检出（等了 {dt:.1f}s）"
        assert "rc=3" in str(ei.value), f"报错应带退出码：{ei.value}"
    srv.submit(scenario(), timeout=60)



# ---------------- ③ 离线历史渲染 ----------------

def test_offline_history(env, tmp_path, monkeypatch):
    import session as sess_mod
    root, ws1, key1 = env["root"], env["ws1"], env["key1"]
    # 隔离：REPOS_DIR 指临时根 + 迁移开关全关（不碰生产 ~/.agt）
    monkeypatch.setattr(sess_mod, "REPOS_DIR", root)
    monkeypatch.setattr(sess_mod, "_ALL_MIGRATED", True)
    monkeypatch.setattr(sess_mod, "_MIGRATED_FLAT_TO_FOLDER", True)
    monkeypatch.setattr(sess_mod, "_MIGRATED_HASH", True)
    sdir = root / key1 / "sessions" / "20261211_120000"
    sdir.mkdir(parents=True, exist_ok=True)
    ev = [
        {"event": "turn_start", "user": "用户一", "images": []},
        {"event": "turn_end", "answer": "答案一", "summary": ""},
        {"event": "turn_start", "user": "用户二", "images": []},
        {"event": "turn_end", "answer": "答案二", "summary": ""},
    ]
    (sdir / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in ev) + "\n", encoding="utf-8")
    (sdir / "meta.json").write_text(
        json.dumps({"system": "t", "name": "demo", "created_at": 1,
                    "recent_window_turns": 4}, ensure_ascii=False), encoding="utf-8")
    ih._HIST_CACHE.clear()
    out = ih._render_history_sync(ws1, key1, "")
    assert out["type"] == "session_history"
    assert out["name"] == "demo"
    assert out["total_turns"] == 2 and len(out["turns"]) == 2
    assert out["turns"][0]["user"] == "用户一" and out["turns"][1]["answer"] == "答案二"
    # 指定 session 引用
    out2 = ih._render_history_sync(ws1, key1, "20261211_120000")
    assert out2["sid"] == "20261211_120000"
    # 不存在的会话 → error 字段不炸
    out3 = ih._render_history_sync(ws1, key1, "不存在的会话xyz")
    assert out3.get("error")
    # LRU 命中（同 key 二次调用走缓存，turns 一致）
    out4 = ih._render_history_sync(ws1, key1, "")
    assert out4["turns"] == out["turns"]
    assert len(ih._HIST_CACHE) >= 1
    # 会话清单带 last_active（用户实锤 2026-12-12「串台」：hub 页按最近活跃选会话，
    # 不再按 created_at 取到最近创建的旧探针会话）——取值 = events.jsonl mtime
    lst = ih._list_sessions_sync(ws1)
    ent = [x for x in lst if x["id"] == "20261211_120000"]
    assert ent and ent[0]["last_active"], lst
    assert abs(ent[0]["last_active"] - (sdir / "events.jsonl").stat().st_mtime) < 1


# ---------------- ④ 消息激活转发闭环 + ⑤ 桥 WS 断连清理 ----------------

async def _collect(ws, pred, timeout=20):
    """收页面消息直到 pred(ev) 命中（或超时抛）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        m = await ws.receive(timeout=max(0.5, timeout - (time.time() - t0)))
        if m.type != WSMsgType.TEXT:
            continue
        d = json.loads(m.data)
        if pred(d):
            return d
    raise AssertionError(f"超时未等到目标消息（{timeout}s）")


def test_message_activation_and_disconnect(env):
    hub, srv = env["hub"], env["srv"]
    repo = env["key1"]

    async def scenario():
        # 页面连上（实例离线）→ 发文本 → hub 自动拉起 mock → 注入 → 回声到页面
        page = await srv._page_client(repo)
        try:
            await _collect(page, lambda d: d.get("type") == "system")   # 连接握手系统消息
            await page.send_json({"text": "你好hub"})
            echo = await _collect(page, lambda d: "MOCK_ECHO:你好hub" in json.dumps(d, ensure_ascii=False))
            assert echo  # 激活闭环命中
            st = hub.status(repo)
            assert st["online"] and st["alive"] and st["started_at"] > 0
            # ⑤ 断连清理：shutdown → mock bye 退出 → hub 标 offline + 页面收断连提示
            r = await hub.stop_instance(repo)
            assert r["ok"]
            disc = await _collect(page, lambda d: d.get("type") == "system" and
                                  ("断开" in (d.get("text") or "") or "退出" in (d.get("text") or "")),
                                  timeout=15)
            assert disc
            await asyncio.sleep(0.3)
            assert hub.status(repo)["managed"] is False
            # 断连后可重新激活（再次拉起）
            await page.send_json({"text": "再来"})
            echo2 = await _collect(page, lambda d: "MOCK_ECHO:再来" in json.dumps(d, ensure_ascii=False),
                                   timeout=30)
            assert echo2
        finally:
            await page.close()
    srv.submit(scenario(), timeout=120)


# ---------------- ⑥ headless 模式桥循环（mock agent，共用 _handle_user_input 链路） ----------------

def test_headless_mode_bridge(env, tmp_path, monkeypatch):
    import chat as chat_mod
    import server as srv_mod
    import session as sess_mod

    root, ws1, key1 = env["root"], env["ws1"], env["key1"]
    monkeypatch.setattr(sess_mod, "REPOS_DIR", root)
    monkeypatch.setattr(sess_mod, "_ALL_MIGRATED", True)
    monkeypatch.setattr(sess_mod, "_MIGRATED_FLAT_TO_FOLDER", True)
    monkeypatch.setattr(sess_mod, "_MIGRATED_HASH", True)
    # 造一个会话（list_sessions 断言用）
    sdir = root / key1 / "sessions" / "20261211_090000"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "meta.json").write_text(
        json.dumps({"system": "t", "name": "hl", "created_at": 1}, ensure_ascii=False),
        encoding="utf-8")
    (sdir / "events.jsonl").write_text("", encoding="utf-8")

    # mock 装配：假 agent / 假 MCP / workspace 指临时
    tick_n = {"n": 0}

    class FakeAgent:
        model_name = "fake-model"
        tools = []
        registry = None
        busy = False
        _stop_flag = False

        def __init__(self, on_event=None):
            self._on_event = on_event or (lambda e: None)

        def pop_inbox(self, skip=None):
            return None

        def count_pending_each(self):
            return 0

        def shutdown(self):
            pass

        def start_ticks(self):
            """tick 事件源（重放断言用）：0.15s 一条递增 tick 事件经 on_event→sink；
            桥断窗口的 tick 落实例侧 _replay，重连后重放——页面收到的 n 序列应无空洞。"""
            import threading as _th

            def _pump():
                while not self._stop_flag:
                    self._on_event({"type": "tick", "n": tick_n["n"]})
                    tick_n["n"] += 1
                    time.sleep(0.15)

            _th.Thread(target=_pump, daemon=True).start()

    class FakeMCP:
        def connect_from_config(self, path):
            pass

        def shutdown(self):
            pass

    _fa_holder = {}

    def _fake_build(*a, **k):
        fa = FakeAgent(on_event=k.get("on_event"))
        _fa_holder["agent"] = fa
        return fa

    monkeypatch.setattr(chat_mod, "build_agent", _fake_build)
    monkeypatch.setattr(chat_mod, "MCPManager", FakeMCP)
    monkeypatch.setattr(chat_mod, "WORKSPACE", ws1)

    hub, srv = env["hub"], env["srv"]
    repo = key1
    url = f"ws://127.0.0.1:{srv.port}/ws/instance/{repo}"
    th = threading.Thread(target=chat_mod.hub_main, args=(url,), daemon=True)
    th.start()
    try:
        # 等实例注册上线
        t0 = time.time()
        while time.time() - t0 < 40:
            h = hub.instances.get(repo)
            if h is not None and h.online:
                break
            time.sleep(0.2)
        else:
            pytest.fail("headless 实例 40s 内未完成桥注册")
        assert hub.instances[repo].online
        st = hub.status(repo)
        assert st["model"] == "fake-model"   # hello 带上来了
        # rpc 往返：页面发 list_sessions → 桥 → _handle_user_input（共用 handler）→ sessions 事件回页面
        page = srv.submit(srv._page_client(repo), timeout=10)

        async def scenario():
            await _collect(page, lambda d: d.get("type") == "system", timeout=10)
            await page.send_json({"action": "list_sessions"})
            got = await _collect(page, lambda d: d.get("type") == "sessions", timeout=20)
            names = [x.get("name") for x in (got.get("names") or [])]
            assert "hl" in names, names
            # 离线 action 之外的不支持提示路径：current_history 在线时走桥（实例应答 session_history）
            # —— headless 假 agent 无 session，_handle_user_input 的 current_history 会炸 →
            #    实例侧兜底 rpc_resp system 异常提示（链路本身通即可）
            await page.send_json({"action": "get_config"})
            resp = await _collect(page, lambda d: d.get("type") in ("config", "config_scoped", "system"),
                                  timeout=20)
            assert resp
            # —— 重放断言（2026-12-13 半开死区①）：tick 泵持续产事件 → hub 强关实例桥 →
            # 断口 tick 落实例 _replay（q 残余随断连排空并入）→ hub_main 5s 重连 → 握手后
            # 先重放再发新事件。页面收到的 n 序列应无跳号（断口事件一条不丢）。
            _fa_holder["agent"].start_ticks()
            seen = []

            def _tick_collector(d):
                if d.get("type") == "tick":
                    seen.append(int(d.get("n", -1)))
                return len(seen) >= 5

            await _collect(page, _tick_collector, timeout=15)
            pre_max = max(seen)
            seen.clear()
            await hub.instances[repo].ws.close()          # hub 侧强关桥（模拟 hub 重启/网络断）
            t0 = time.time()
            while time.time() - t0 < 30:
                h2 = hub.instances.get(repo)
                if h2 is not None and h2.online:
                    break
                await asyncio.sleep(0.2)
            else:
                pytest.fail("实例桥 30s 内未重连")
            await _collect(page, _tick_collector, timeout=20)
            assert seen, "重连后未收到 tick"
            assert seen[0] <= pre_max + 2, \
                f"断口 tick 丢失：重连后首条 n={seen[0]}，断开前 max={pre_max}（头部 {seen[:10]}）"
            gaps = [(a, b) for a, b in zip(seen, seen[1:]) if b - a > 1]
            assert not gaps, f"tick 序列跳号 {gaps[:5]}（头部 {seen[:12]}）"
        srv.submit(scenario(), timeout=120)
        await_page_close = page.close()
        srv.submit(await_page_close, timeout=10)
    finally:
        # shutdown 优雅退出：hub stop → 实例收 shutdown → hub_main 线程结束
        #（注意走 srv.submit——run_coroutine_threadsafe 到 hub loop；hub 对象自身无 submit）
        try:
            _fa_holder["agent"]._stop_flag = True   # 停 tick 泵
        except Exception:
            pass
        try:
            srv.submit(hub.stop_instance(repo), timeout=20)
        except Exception:
            pass
        th.join(timeout=20)
        # 兜底：线程仍在 → 强杀不了（同进程），标记失败即可（daemon 线程不阻 pytest 退出）
        assert not th.is_alive(), "hub_main 未在 shutdown 后 20s 内退出"
    # sink 已清除
    assert srv_mod._bridge_sink is None

# ---------------- ⑦ 插件清单/资产 hub 直服务（dock icon 修复，2026-12-11） ----------------

def test_hub_plugins_assets(env, tmp_path, monkeypatch):
    """实例页右侧插件 icon 全空的修复验证：/api/plugins 与 /plugins-assets 原落
    api_fallback 501。插件清单/资产是纯磁盘态（plugins_view/plugin_asset 只读
    manifest），hub 复用 plugins 模块同一套函数；repo 从 Referer 提取（同源
    fetch 必带），缺 Referer 退全局层视角（workspace 只影响 repo 层扫描）。"""
    import urllib.request
    import urllib.error
    import plugins as _pl
    hub, srv, ws1 = env["hub"], env["srv"], env["ws1"]
    # 隔离生产全局层（discover 扫 global_plugins_dir()=~/.agt/plugins）→ tmp
    gdir = tmp_path / "gplugins"
    gdir.mkdir()
    monkeypatch.setattr(_pl, "global_plugins_dir", lambda: gdir)
    # repo 层假插件
    pdir = ws1 / ".agent" / "plugins" / "demo-icon"
    (pdir / "assets").mkdir(parents=True)
    (pdir / "manifest.yml").write_text(
        "name: demo-icon\nversion: 0.1.0\ndescription: 测试插件\nfrontend: frontend.js\n",
        encoding="utf-8")
    body = b"AgtPlugin.addButton({icon:'\xf0\x9f\xa7\xaa'});"
    (pdir / "frontend.js").write_bytes(body)

    base = f"http://127.0.0.1:{srv.port}"
    ref = f"{base}/{env['key1']}/"

    def get(path, referer=None):
        req = urllib.request.Request(base + path)
        if referer:
            req.add_header("Referer", referer)
        return urllib.request.urlopen(req, timeout=8)

    # ① 清单（带 Referer → repo 层可见 + frontend_js 入口 + scope/enabled）
    with get("/api/plugins", referer=ref) as r:
        data = json.loads(r.read())
    assert "plugins" in data
    fe = next((p for p in data["plugins"] if p["name"] == "demo-icon"), None)
    assert fe is not None, f"repo 层插件不可见：{[p['name'] for p in data['plugins']]}"
    assert fe["frontend_js"] == "/plugins-assets/demo-icon/frontend.js"
    assert fe["scope"] == "repo" and fe["enabled"] is True and fe["version"] == "0.1.0"

    # ② 资产 200 + 字节一致 + no-cache
    with get("/plugins-assets/demo-icon/frontend.js", referer=ref) as r:
        assert r.read() == body
        assert r.headers.get("Cache-Control") == "no-cache"

    # ③ 路径穿越 404（plugin_asset resolve 防护）
    try:
        get("/plugins-assets/demo-icon/../manifest.yml", referer=ref)
        raise AssertionError("路径穿越未拦截")
    except urllib.error.HTTPError as e:
        assert e.code == 404

    # ④ 无 Referer → 全局层视角（demo-icon 在 repo 层，不可见；且不碰生产 ~/.agt）
    with get("/api/plugins") as r:
        data = json.loads(r.read())
    assert all(p["name"] != "demo-icon" for p in data["plugins"])

def test_hub_http_bridge(env):
    """P1 HTTP 桥转发（用户实锤 2026-12-11：media5060 按钮 501）：未注册的 /api/* →
    Referer 定位 repo → 在线实例桥转发 → 实例进程内执行 → 响应原样回页面；
    离线/缺 Referer → 501 文案。hub 自身已注册端点不落此路径。"""
    import urllib.request
    import urllib.error
    hub, srv = env["hub"], env["srv"]
    base = f"http://127.0.0.1:{srv.port}"

    async def scenario():
        await hub.start_instance(env["key1"], timeout=30)
    srv.submit(scenario(), timeout=60)

    # ① 在线 + 带 Referer → 桥转发 echo（method/path/body 全对）
    req = urllib.request.Request(base + "/api/media5060/open?x=1", data=b"sub=out",
                                 method="POST",
                                 headers={"Referer": f"{base}/{env['key1']}/",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200
        d = json.loads(r.read())
    assert d["echo_method"] == "POST" and d["echo_path"] == "/api/media5060/open?x=1"
    assert d["echo_body"] == "sub=out"

    # ② 离线 repo → 501 文案（保留可唤醒语义）
    try:
        urllib.request.urlopen(urllib.request.Request(
            base + "/api/whatever", headers={"Referer": f"{base}/{env['key2']}/"}), timeout=8)
        raise AssertionError("离线 repo 未 501")
    except urllib.error.HTTPError as e:
        assert e.code == 501

    # ③ 无 Referer（非实例页来源）→ 501
    try:
        urllib.request.urlopen(base + "/api/whatever", timeout=8)
        raise AssertionError("无 Referer 未 501")
    except urllib.error.HTTPError as e:
        assert e.code == 501

    srv.submit(hub.stop_instance(env["key1"]), timeout=15)

def test_hub_page_ping_pong(env):
    """WS 保活回声（2026-12-11 半开连接根治）：页面 ws 发 {"action":"ping"} →
    hub 直答 {"type":"pong"}（不占桥带宽、离线态也不惊动实例）。前端看门狗
    45s 无任何帧才判半开重连，此 pong 是空闲期的摸头帧。"""
    import urllib.request
    hub, srv = env["hub"], env["srv"]

    async def scenario():
        ws = await srv._page_client(env["key1"])   # 离线态页面 ws
        try:
            await ws.send_json({"action": "ping"})
            got = None
            for _ in range(10):
                m = await ws.receive(timeout=5)
                if m.type != WSMsgType.TEXT:
                    continue
                d = json.loads(m.data)
                if d.get("type") == "pong":
                    got = d
                    break
            assert got is not None, "ping 未在 5s 内收到 pong"
        finally:
            await ws.close()
    srv.submit(scenario(), timeout=30)


def test_page_keepalive_sweep(env, monkeypatch):
    """页签僵尸清扫（2026-12-13 半开死区②）：hub 主动探活闭环——空闲 >阈值 发应用层
    ping（{"type":"ping","hub":true}），回 action ping 的活页签不被误杀；不回帧的
    僵尸 >STALE 后被主动 close（服务端不再向黑洞扇出）。"""
    hub, srv = env["hub"], env["srv"]
    repo = env["key1"]
    monkeypatch.setattr(ih, "_PAGE_SWEEP_EVERY", 0.2)
    monkeypatch.setattr(ih, "_PAGE_PING_IDLE", 0.3)
    monkeypatch.setattr(ih, "_PAGE_STALE_AFTER", 1.2)

    async def scenario():
        dead = await srv._page_client(repo)    # 僵尸页签：连上后永不回帧
        live = await srv._page_client(repo)    # 活页签：收到 hub ping 即回 action ping

        async def _keepalive():
            # 注意：fixture 启动时 sweeper 第一轮 sleep 用的是默认 15s（monkeypatch 只影响
            # 后续循环）——本页签在首个大周期内收不到 ping，receive 超时要 continue 不能死
            while True:
                try:
                    m = await live.receive(timeout=3)
                except (asyncio.TimeoutError, TimeoutError):
                    continue
                if m.type != WSMsgType.TEXT:
                    return
                if json.loads(m.data).get("type") == "ping":
                    await live.send_json({"action": "ping"})

        task = asyncio.ensure_future(_keepalive())
        try:
            # 僵尸：hub 会先发 ping（不回）→ STALE 后被 close → receive 得关闭帧。
            # 首个大周期（fixture 挂的默认 15s sleep）内不会有 sweep 动作 → 超时 continue
            t0 = time.time()
            closed = False
            while time.time() - t0 < 22:
                try:
                    m = await dead.receive(timeout=max(0.5, 22 - (time.time() - t0)))
                except (asyncio.TimeoutError, TimeoutError):
                    continue
                if m.type in (WSMsgType.CLOSED, WSMsgType.CLOSE, WSMsgType.ERROR):
                    closed = True
                    break
            assert closed, "僵尸页签 22s 内未被清扫关闭"
            # 活页签：回 ping 刷 last_seen → 不被杀（连接仍开）
            assert not live.closed, "回 ping 的活页签被误杀"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.gather(dead.close(), live.close(), return_exceptions=True)

    srv.submit(scenario(), timeout=60)
    assert not (hub.pages.get(repo) or []), "清扫后 pages 应无残留（页签已各自关闭）"

def test_hub_static_pages(env, monkeypatch):
    """实例页根路径别名 + 路径补丁（用户实锤 2026-12-11：hub 代服务形态下 dock 按钮
    window.open('/settings') → localhost:9100/settings → 404）。修复三层：
    ① instance_asset 别名映射（/settings|editor|stats|market|memory|wiki|agents|
      wfdebug|wf/monitor → 同 server.py 根路由；agents/<id> → index.html）
    ② _serve_html_transform 注入 window.open 补丁（根绝对路径自动加 /<repo> 前缀）
      + href="/" 改写为 /<repo>/
    ③ index.html 的 ^/agents/ 正则兼容 hub 前缀"""
    import urllib.request
    import urllib.error
    hub, srv = env["hub"], env["srv"]
    base = f"http://127.0.0.1:{srv.port}"
    repo = env["key1"]

    def get(path):
        req = urllib.request.Request(base + path, headers={"Referer": f"{base}/{repo}/"})
        return urllib.request.urlopen(req, timeout=10)

    # ① 别名页 200 + 注入 __AGT_HUB__/__AGT_ROOT__ + window.open 补丁 + href 改写
    with get(f"/{repo}/settings") as r:
        assert r.status == 200 and "text/html" in r.headers.get("Content-Type", "")
        body = r.read().decode("utf-8")
    assert "__AGT_HUB__" in body, "__AGT_HUB__ 未注入"
    assert "__AGT_ROOT__" in body, "__AGT_ROOT__ 未注入"
    assert "window.open=function" in body, "window.open 补丁未注入"
    assert "u=R+u" in body, "补丁缺前缀改写逻辑"

    # ② agents/<id> → index.html（connectWS 特征）；wf/monitor → wf_monitor.html
    with get(f"/{repo}/agents/worker") as r:
        assert "connectWS" in r.read().decode("utf-8")
    with get(f"/{repo}/wf/monitor") as r:
        assert "工作流运行观测" in r.read().decode("utf-8")

    # ③ 未知别名且无同名 .html → 404
    try:
        get(f"/{repo}/definitely-not-a-page")
        raise AssertionError("未知别名未 404")
    except urllib.error.HTTPError as e:
        assert e.code == 404

    # ④ index.html 的 agents 正则兼容 hub 前缀（/(?:^|/)agents/([^/]+)/?$）
    t = (Path(__file__).resolve().parent.parent / "src" / "static" / "index.html").read_text(encoding="utf-8")
    assert "(?:^|\\/)agents" in t, "index.html 正则未兼容 hub 前缀"

def test_hub_repo_create(env, tmp_path):
    """指定工作目录即开新实例页（用户提案 2026-12-11）：POST /api/repo_create——
    目录不存在自动创建 → repo 目录 + _origin.txt 真值 → scan 收编 → 返回 /<repo>/；
    幂等；盘根/空 body/文件路径 → 400。发送提示词的拉起+首轮复用实例页现成
    离线激活链（send_message → start_instance(cwd=workspace) → 桥注入）。"""
    import urllib.request
    import urllib.error
    hub, srv = env["hub"], env["srv"]
    base = f"http://127.0.0.1:{srv.port}"

    def create(ws):
        req = urllib.request.Request(base + "/api/repo_create", method="POST",
                                     data=json.dumps({"workspace": ws}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            return urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as e:
            return e

    # ① 含字面 '-' 的新目录（自动创建）——decode 启发式会把 'a-b' 还原成 'a\\b'，
    #   _origin.txt 真值修正它（这正是 origin 机制的价值）
    ws = tmp_path / "hyphen-dir"
    with create(str(ws)) as r:
        assert r.status == 200
        d = json.loads(r.read())
    assert d["ok"] and d["created"] is True and d["repo"] == ih.encode_workspace(ws)
    assert d["url"] == f"/{d['repo']}/"
    assert ws.is_dir(), "目录未自动创建"
    origin = (hub.root / d["repo"] / "_origin.txt").read_text(encoding="utf-8").strip()
    assert origin.lower() == str(ws.resolve()).lower()
    hub.scan()
    info = hub.repos.get(d["repo"])
    assert info is not None and info.workspace is not None
    assert Path(info.workspace).resolve() == ws.resolve(), "decode 未用 _origin.txt 真值"

    # ② 幂等：同一 workspace 再调 → 同 repo、created=False
    with create(str(ws)) as r:
        d2 = json.loads(r.read())
    assert d2["repo"] == d["repo"] and d2["created"] is False

    # ③ 盘根 → 400；文件路径 → 400；非 JSON body → 400
    with create(str(Path(tmp_path.anchor))) as r:
        assert r.status == 400
    afile = tmp_path / "f.txt"
    afile.write_text("x", encoding="utf-8")
    with create(str(afile)) as r:
        assert r.status == 400
    try:
        urllib.request.urlopen(urllib.request.Request(
            base + "/api/repo_create", method="POST", data=b"not-json",
            headers={"Content-Type": "application/json"}), timeout=8)
        raise AssertionError("非 JSON body 未 400")
    except urllib.error.HTTPError as e:
        assert e.code == 400

def test_discovery_manual_instance(env, tmp_path, monkeypatch):
    """独立实例自动发现（用户提案 2026-12-12：单独启动的活实例也要在 hub 卡片
    显示在线）：agt-web 启动写 discovery/<repo>.json → hub scan 收编 manual 句柄
    → /api/status 探活出在线/模型/轮数 → 发消息转发 /api/callback →
    /<repo>/ 302 直跳它自己的端口。死 pid 残留文件被清理。"""
    import http.server
    import http.server as _hs
    import urllib.request
    import urllib.error
    hub, srv = env["hub"], env["srv"]
    repo, dead = env["key1"], env["key2"]

    # 隔离 AGT_HOME（discovery_dir + settings.json callback_token 都在它下面）
    home = tmp_path / "agthome"
    (home / "hub" / "discovery").mkdir(parents=True)
    (home / "settings.json").write_text(json.dumps({"callback_token": "tok-test"}),
                                          encoding="utf-8")
    monkeypatch.setenv("AGT_HOME", str(home))

    # mini「独立实例」HTTP 服务：/api/status + /api/callback（校 token）
    got = {"token": None, "text": None}

    class H(_hs.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if self.path == "/api/status":
                out = {"ready": True, "busy": False, "session_turns": 7,
                       "model": "solo-model", "session_name": "solo"}
                code = 200
            elif self.path == "/api/callback":
                got["token"] = self.headers.get("X-Cb-Token")
                got["text"] = body.get("text")
                if got["token"] != "tok-test":
                    out, code = {"error": "unauthorized"}, 401
                else:
                    out, code = {"status": "queued"}, 200
            else:
                out, code = {"detail": "Not Found"}, 404
            raw = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        dd = ih.discovery_dir()
        assert dd == home / "hub" / "discovery", "discovery_dir 未跟随 AGT_HOME"
        (dd / f"{repo}.json").write_text(json.dumps(
            {"repo": repo, "workspace": str(env["ws1"]), "pid": os.getpid(),
             "port": port, "started_at": time.time()}), encoding="utf-8")
        dead_file = dd / f"{dead}.json"
        dead_file.write_text(json.dumps(
            {"repo": dead, "pid": 99999999, "port": 1}), encoding="utf-8")   # 不存在的 pid

        # ① scan 收编：活的建 manual 句柄；死 pid 文件被清
        hub.scan()
        h = hub.instances.get(repo)
        assert h is not None and h.mode == "manual" and h.port == port, "独立实例未被收编"
        assert h.pid == os.getpid()
        assert dead not in hub.instances, "死 pid 条目不应登记"
        assert not dead_file.exists(), "死 pid 的发现文件未清理"
        # 再 scan 幂等（同一条登记不重建、不清时间戳）
        h.last_active = 123.0
        hub.scan()
        assert hub.instances.get(repo) is h, "重复 scan 不应重建句柄"

        # ② 探活 → 在线/模型/轮数
        srv.submit(hub.probe_manuals(), timeout=30)
        st = hub.status(repo)
        assert st["online"] is True, f"独立实例探活后应在线：{st}"
        assert st["mode"] == "manual" and st["port"] == port
        assert st["model"] == "solo-model" and st["turns"] == 7 and st["busy"] is False

        # ③ 发消息 → 转发 /api/callback（带 token），不拉子进程
        r = srv.submit(hub.send_message(repo, "来自 hub 的消息"), timeout=30)
        assert r["ok"] is True and "独立实例" in r["msg"] and r["woken"] is False, r
        assert got["token"] == "tok-test" and got["text"] == "来自 hub 的消息"
        assert hub.instances.get(repo).mode == "manual", "不应被替换成子进程句柄"

        # ④ /<repo>/ → 302 直跳独立实例端口（同 host 换端口）
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        try:
            opener.open(f"http://127.0.0.1:{srv.port}/{repo}/", timeout=10)
            raise AssertionError("未重定向")
        except urllib.error.HTTPError as e:
            assert e.code in (301, 302, 307, 308)
            assert e.headers["Location"] == f"http://127.0.0.1:{port}/", e.headers["Location"]
        # ?hub=1 显式留在 hub 代服务（不重定向）
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/{repo}/?hub=1", timeout=10) as rr:
            assert rr.status == 200 and b"__AGT_HUB__" in rr.read()

        # ⑤ 实例退出（服务停 + pid 变更不可达）→ 探活转离线；发消息报不可达而非拉子进程
        httpd.shutdown()
        httpd.server_close()
        hub._probe_cache.pop(repo, None)
        r2 = srv.submit(hub.send_message(repo, "没人了"), timeout=30)
        assert r2["ok"] is False and "不可达" in r2["msg"], r2
        assert hub.instances.get(repo).mode == "manual"
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass

def test_hub_remote_surface(env):
    """实例的可寻址 API 面（用户实锤 2026-12-12：hub 桥里的实例连不上——独立实例
    remote_connect 填 http://127.0.0.1:9100/<repo> → /api/status 落静态路由 404）：
    ① 休眠：/<repo>/api/status → ready=False/hub/offline 且**不拉起**（看板轮询不算消息激活）
    ② 未知 repo → 404
    ③ 显式端点（tool/exec）→ 唤醒并转发（mock echo 回路径/方法）
    ④ 在线后 status 走桥
    ⑤ /<repo>/ws 远端别名：ping→pong，握手精简（无会话列表帧）"""
    import urllib.request
    import urllib.error
    hub, srv = env["hub"], env["srv"]
    base = f"http://127.0.0.1:{srv.port}"
    repo = env["key1"]

    def call(path, body=b"{}", timeout=200):
        req = urllib.request.Request(base + path, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            r = urllib.request.urlopen(req, timeout=timeout)
            st, raw = r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            st, raw = e.code, e.read().decode("utf-8", "replace")
        try:
            return st, json.loads(raw)
        except Exception:
            return st, {"raw": raw[:120]}

    # ① 休眠 status：hub 合成，不唤醒
    st, d = call(f"/{repo}/api/status")
    assert st == 200 and d["ready"] is False and d["hub"] and d["offline"], d
    h = hub.instances.get(repo)
    assert h is None or (h.proc is None and not h.online), "状态探测把实例拉起来了"

    # ② 未知 repo
    st, d = call("/no-such-repo/api/status")
    assert st == 404

    # ③ 显式端点 → 唤醒 + 转发
    st, d = call(f"/{repo}/api/tool/exec?x=1",
                 body=json.dumps({"name": "echo", "arguments": {}}).encode())
    assert st == 200, d
    assert d["echo_path"] == "/api/tool/exec?x=1" and d["echo_method"] == "POST", d
    assert hub.instances[repo].online

    # ④ 在线后 status 走桥（mock echo）
    st, d = call(f"/{repo}/api/status")
    assert st == 200 and d["echo_path"] == "/api/status", d

    # ⑤ 远端 WS 别名
    async def scenario():
        ws = await aiohttp.ClientSession().ws_connect(
            f"ws://127.0.0.1:{srv.port}/{repo}/ws", heartbeat=15)
        try:
            m = await ws.receive(timeout=5)
            first = json.loads(m.data)
            assert first.get("type") == "system" and first.get("remote") is True, first
            await ws.send_json({"action": "ping"})
            for _ in range(6):
                m = await ws.receive(timeout=5)
                if m.type != WSMsgType.TEXT:
                    continue
                dd = json.loads(m.data)
                assert dd.get("type") != "sessions", "远端握手不应发会话列表（精简握手）"
                if dd.get("type") == "pong":
                    break
            else:
                raise AssertionError("远端别名 ping 未回 pong")
        finally:
            await ws.close()
    srv.submit(scenario(), timeout=30)

    srv.submit(hub.stop_instance(repo), timeout=15)
