"""test_remote_hub_sleeping.py —— remote_tools 认识「hub 代服务实例」（2026-12-12 用户实锤）。

背景：hub 桥里的实例（子进程、无端口）此前无法被独立实例 remote_connect——用户填
http://127.0.0.1:9100/<repo>/ 连接失败。hub 侧新增 /<repo>/api/* 可寻址 API 面；本文件
验证 remote_tools 侧：hub URL 识别 / 休眠实例注册为 sleeping / 自动 id 按 repo 区分 /
老形态（直连端口）零影响。

运行：pytest test/test_remote_hub_sleeping.py
"""
import remote_tools as rt


def test_hub_url_recognition():
    f = rt._hub_repo_of
    assert f("http://127.0.0.1:9100/E--Project-GameFramework-Project") == "E--Project-GameFramework-Project"
    assert f("http://127.0.0.1:9100/E--Project-GameFramework-Project/") == "E--Project-GameFramework-Project"
    assert f("127.0.0.1:9100/D--AI_Usings-Agt") == "D--AI_Usings-Agt"
    assert f("http://127.0.0.1:8000") == ""            # 直连实例
    assert f("http://127.0.0.1:9100/") == ""           # hub 管理页
    assert f("http://127.0.0.1:9100/E--X/api/status") == ""   # 带子路径的不是 base


def test_sleeping_registration(monkeypatch):
    monkeypatch.setattr(rt, "MY_URL", "http://192.168.0.105:9000")
    monkeypatch.setattr(rt, "_AGENT", None)            # 不触发 session 落盘
    monkeypatch.setattr(rt, "REMOTE_SERVERS", {})
    calls = []

    def fake_http(url, body, timeout):
        calls.append(url)
        return True, {"ready": False, "hub": True, "offline": True,
                      "repo": "E--Project-GameFramework-Project"}

    monkeypatch.setattr(rt, "_http_json", fake_http)
    url = "http://127.0.0.1:9100/E--Project-GameFramework-Project/"
    info = rt.probe_server(url)
    assert info is not None and info["status"] == "sleeping" and info["hub"] is True
    assert info["url"] == "http://127.0.0.1:9100/E--Project-GameFramework-Project"   # 归一去尾斜杠
    assert info["tools_count"] == 0
    assert calls == ["http://127.0.0.1:9100/E--Project-GameFramework-Project/api/status"]

    sid = rt._auto_server_id(info["url"], set())
    assert sid == "hub-Project-GameFramework-Project", sid
    # 同 hub 多实例：id 按 repo 区分，不撞端口口径
    assert rt._auto_server_id("http://127.0.0.1:9100/E--Programs-comfy", set()) == "hub-Programs-comfy"

    msg = rt.connect("", url)
    assert msg.startswith("✅") and "休眠" in msg and "'hub-Project-GameFramework-Project'" in msg, msg
    assert "hub-Project-GameFramework-Project" in rt.REMOTE_SERVERS
    assert rt.REMOTE_SERVERS["hub-Project-GameFramework-Project"]["status"] == "sleeping"


def test_online_and_legacy_unchanged(monkeypatch):
    monkeypatch.setattr(rt, "MY_URL", "http://192.168.0.105:9000")
    monkeypatch.setattr(rt, "_AGENT", None)
    monkeypatch.setattr(rt, "REMOTE_SERVERS", {})

    def fake_http(url, body, timeout):
        return True, {"ready": True, "tools_count": 226, "session_name": "comfy-aigc",
                      "model": "proxy", "recap": "r" * 300}

    monkeypatch.setattr(rt, "_http_json", fake_http)
    # hub 在线实例：正常注册 + hub 标记
    info = rt.probe_server("http://127.0.0.1:9100/E--Programs-comfy")
    assert info["status"] == "online" and info["hub"] is True and info["tools_count"] == 226
    assert len(info["recap"]) == 200
    # 直连实例：无 hub 标记、id 仍是 agt-{port}
    info = rt.probe_server("http://localhost:8000")
    assert info["status"] == "online" and "hub" not in info
    assert info["url"] == "http://127.0.0.1:8000"
    assert rt._auto_server_id(info["url"], set()) == "agt-8000"
    assert rt._auto_server_id("http://192.168.1.2:8000", set()) == "agt-192-168-1-2-8000"
    # ready=False 且非 hub → 仍是失败
    monkeypatch.setattr(rt, "_http_json", lambda u, b, t: (True, {"ready": False}))
    assert rt.probe_server("http://127.0.0.1:8000") is None
