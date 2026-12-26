"""desktop-ops 安全治理三件套单测（用户提案 2026-12-27）：
审计日志（含脱敏/轮转/seq 逐条记账）、arm-disarm 安全门（含重启不复位）、
clip_w 备份与 clip_restore。全部走临时路径 + mock，零真桌面副作用。"""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parent.parent / ".agent" / "skills" / "desktop-ops" / "server.py"


def load_server(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("desktop_ops_server_under_test", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 隔离真实 ~/.agt 状态与剪贴板/键鼠
    monkeypatch.setattr(mod, "LOG_PATH", tmp_path / "logs" / "desktop_ops.log")
    monkeypatch.setattr(mod, "ARM_PATH", tmp_path / "desktop_ops_armed.json")
    monkeypatch.setattr(mod, "CLIP_BACKUP", tmp_path / "desktop_ops_clipboard_backup.txt")
    return mod


class FakeClip:
    def __init__(self, initial=""):
        self.buf = initial

    def paste(self):
        return self.buf

    def copy(self, s):
        self.buf = s


class FakeGui:
    FAILSAFE = True

    def hotkey(self, *a):
        pass

    def typewrite(self, *a, **k):
        pass


@pytest.fixture
def srv(tmp_path, monkeypatch):
    mod = load_server(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "pyperclip", FakeClip("用户的原剪贴板"))
    monkeypatch.setitem(sys.modules, "pyautogui", FakeGui())
    monkeypatch.setattr(mod.time, "sleep", lambda *a: None)
    return mod


def test_audit_records_all_and_redacts_sensitive(srv):
    srv.run_command("regions")
    srv.run_command('clip_w --text "SECRET-PASSWORD"')
    srv.run_command('type "SECRET-PASSWORD"')
    out = srv.run_command("clip_r")
    assert "SECRET-PASSWORD" in out                     # 模型可见；但日志脱敏
    srv.run_command("seq \"regions\" \"clip_r\"")
    log = srv.LOG_PATH.read_text(encoding="utf-8")
    lines = log.splitlines()
    assert "SECRET-PASSWORD" not in log                 # 文本/密码绝不落盘
    assert "用户的原剪贴板" not in log                   # clip_r 回执脱敏
    assert any("clip_w [内容已脱敏]" in l for l in lines)
    assert any("type [内容已脱敏]" in l for l in lines)
    assert any("[已读剪切板·内容脱敏]" in l for l in lines)
    assert any("seq [子命令见下条·内容已脱敏]" in l for l in lines)
    assert any("| regions |" in l for l in lines)       # seq 子命令逐条记账
    assert any("| clip_r |" in l for l in lines)


def test_audit_rotation(srv, tmp_path):
    srv.LOG_MAX_BYTES = 120
    for _ in range(15):
        srv.run_command("regions")
    assert srv.LOG_PATH.exists()
    assert (tmp_path / "logs" / "desktop_ops.log.1").exists()


def test_disarm_blocks_input_only_and_persists(srv, tmp_path, monkeypatch):
    assert srv.run_command("disarm").startswith("🛑")
    assert "[已解除武装]" in srv.run_command("click --nx 500 --ny 300")
    assert "[已解除武装]" in srv.run_command("hold_key win --duration 1")
    assert "[已解除武装]" in srv.run_command('seq "click --nx 1 --ny 1"')
    # 只读命令与状态/武装命令仍可用
    assert "无注册区域" in srv.run_command("regions")
    assert "disarmed" in srv.run_command("gate_status")
    assert "审计日志" in srv.run_command("audit --n 3")
    # 重启（新模块实例读同一 ARM_PATH）不自动复武装
    srv2 = load_server(tmp_path, monkeypatch)
    assert "disarmed" in srv2.run_command("gate_status")
    assert srv2.run_command("arm").startswith("✅")
    assert "armed" in srv2.run_command("gate_status")


def test_clip_w_backup_and_restore(srv):
    clip = sys.modules["pyperclip"]
    srv.run_command('clip_w --text "新内容"')
    assert clip.buf == "新内容"
    assert srv.CLIP_BACKUP.read_text(encoding="utf-8") == "用户的原剪贴板"
    assert srv.run_command("clip_restore").startswith("✅")
    assert clip.buf == "用户的原剪贴板"


def test_type_non_ascii_also_backups(srv):
    clip = sys.modules["pyperclip"]
    srv.run_command('type "中文"')
    assert clip.buf == "用户的原剪贴板"               # 粘贴后已恢复
    assert srv.CLIP_BACKUP.read_text(encoding="utf-8") == "用户的原剪贴板"
    assert "[无备份]" not in srv.run_command("clip_restore")


def test_cli_oneshot_status():
    r = subprocess.run([sys.executable, str(SERVER), "status"],
                       capture_output=True, text=True, encoding="utf-8")
    assert "安全门：" in r.stdout and (r.returncode == 0)
