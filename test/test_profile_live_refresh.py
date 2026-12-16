"""LLMClient 活体 profile 刷新（用户裁定 2026-12-16）：进程级字典（config.MODELS）为唯一
真相，客户端只持卡名 key；config.reload_models() 后已构造的客户端就地刷新——设置页改
base_url/api_key 不再需要重建实例。

覆盖：① auto 客户端随保存刷新 ② 显式 profile= 不刷新 ③ 模型被删保留旧 profile 不抛
④ 结构字段（vision/window）变化触发 on_switch、凭证变化不触发 ⑤ 弱引用 GC 自动注销。
运行：pytest test/test_profile_live_refresh.py
"""
import gc
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import config                                    # noqa: E402
import llm_client as lc                          # noqa: E402

_M1 = {"base_url": "http://a1", "api_token": "k1", "model": "m1-api"}
_M2 = {"base_url": "http://a2", "api_token": "k2", "model": "m2-api"}


@pytest.fixture
def models_env(tmp_path, monkeypatch):
    """_AGT_MODELS 指临时文件（m1/m2 两卡）；teardown 恢复真实配置内存态。"""
    mp = tmp_path / "models.json"
    mp.write_text(json.dumps({"models": {"m1": dict(_M1), "m2": dict(_M2)},
                              "default": "m1"}), encoding="utf-8")
    monkeypatch.setattr(config, "_AGT_MODELS", mp)
    config.reload_models()
    yield mp
    monkeypatch.undo()          # 先恢复 _AGT_MODELS 指回真实文件
    config.reload_models()      # 再把内存态刷回真实配置（防污染同会话其它测试）


def test_live_client_refreshes(models_env):
    """① 设置页保存（save_user_models → reload_models）后，已构造客户端就地刷新。"""
    cli = lc.LLMClient(model_name="m1")
    assert cli.base_url == "http://a1" and cli.api_key == "k1"
    config.save_user_models({"m1": {"base_url": "http://b1", "api_token": "k1b",
                                    "model": "m1-api"},
                             "m2": dict(_M2)}, "m1")
    assert cli.base_url == "http://b1", "设置页保存后存量客户端未刷新 base_url"
    assert cli.api_key == "k1b", "存量客户端未刷新 api_key"
    assert cli.model == "m1-api" and cli.model_name == "m1"


def test_explicit_profile_not_refreshed(models_env):
    """② 显式 profile= 的调用方（workflow/recap 等）自持生命周期，不参与刷新。"""
    cli = lc.LLMClient(profile={"base_url": "http://explicit", "api_token": "ke",
                                 "model": "mx"}, model_name="m1")
    assert cli.base_url == "http://explicit"
    config.save_user_models({"m1": {"base_url": "http://b1", "api_token": "k1b",
                                    "model": "m1-api"},
                             "m2": dict(_M2)}, "m1")
    assert cli.base_url == "http://explicit", "显式 profile 客户端不应被刷新"
    assert cli.refresh_profile() is False


def test_deleted_model_keeps_old(models_env):
    """③ 模型被删/改名 → 保留旧 profile（冻结副本仍可用），不抛、不报变化。"""
    cli = lc.LLMClient(model_name="m1")
    config.save_user_models({"m2": dict(_M2)}, "m2")
    assert cli.base_url == "http://a1", "模型删除后应保留旧 profile"
    assert cli.refresh_profile() is False


def test_structural_change_fires_on_switch(models_env):
    """④ 结构字段（vision/window——指纹两元素）变化触发 on_switch(name, False, prev)；
    仅凭证/base_url 变化不触发（不打扰档位建档）。"""
    cli = lc.LLMClient(model_name="m1")
    calls = []
    cli.on_switch = lambda name, ui, prev: calls.append((name, ui, prev))
    # 仅凭证变化 → 不触发
    config.save_user_models({"m1": {"base_url": "http://a1", "api_token": "k1c",
                                    "model": "m1-api"},
                             "m2": dict(_M2)}, "m1")
    assert cli.api_key == "k1c" and not calls, "凭证变化不应触发 on_switch"
    # vision/window 变化 → 触发，prev 带旧 vision 位
    config.save_user_models({"m1": {"base_url": "http://a1", "api_token": "k1c",
                                    "model": "m1-api", "vision": True,
                                    "max_effective_context_window": 100000},
                             "m2": dict(_M2)}, "m1")
    assert len(calls) == 1, f"结构变化应触发一次 on_switch，实得 {calls}"
    name, ui, prev = calls[0]
    assert name == "m1" and ui is False
    assert prev["vision_supported"] is False
    assert cli.vision_supported is True
    assert cli.max_effective_context_window == 100000


def test_gc_deregisters(models_env):
    """⑤ 活体表是弱引用——客户端 GC 后自动注销，不泄漏。"""
    with lc._LIVE_LOCK:
        n0 = len(lc._LIVE_CLIENTS)
    cli = lc.LLMClient(model_name="m1")
    with lc._LIVE_LOCK:
        assert len(lc._LIVE_CLIENTS) == n0 + 1, "auto 客户端应登记活体表"
    del cli
    gc.collect()
    with lc._LIVE_LOCK:
        assert len(lc._LIVE_CLIENTS) == n0, "GC 后应自动注销"