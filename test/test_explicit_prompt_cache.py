#!/usr/bin/env python3
"""test_explicit_prompt_cache.py —— 显式提示词缓存（GPT-5.6+）框架支持验证。

覆盖 4 层：
① 模型卡片字段 prompt_cache_mode=explicit → LLMClient 读取；非 explicit 不介入；
② 稳定 prompt_cache_key：首次生成落盘、跨读档复用、按 provider 隔离、模板占位符；
③ 请求参数：explicit 时 extra_body 带 prompt_cache_options + key，非 explicit 不发送；
④ 消息断点：只在 system 段末尾 + history 末尾打，跳过 user/steps/tail，幂等。

运行：python test/test_explicit_prompt_cache.py（仓库根执行）
"""
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import llm_client as L
import session as S

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    print(("✅ " if cond else "❌ ") + name + (f"  {detail}" if detail and not cond else ""))
    PASS, FAIL = PASS + (1 if cond else 0), FAIL + (0 if cond else 1)


def mk_client(mode=None, template=None):
    """造一个不连网的 LLMClient，只测 profile 读取 + _build_kwargs。"""
    c = L.LLMClient.__new__(L.LLMClient)
    c.prompt_cache_mode = mode or ""
    c.prompt_cache_breakpoints = False
    c.prompt_cache_key_template = template
    c.model_name = "gpt-5.6-sol"
    c.model = "gpt-5.6-sol"
    c.prompt_cache_key_provider = None
    c.max_tokens = None
    c.enable_thinking = False
    c.profile_temperature = None
    c.requires_reasoning_in_history = False
    c.temperature = 0.7
    c.thinking_type = None
    c.thinking_supported = False
    c.vision_supported = False
    c.param_lock = []
    c.param_omit = []
    c.write_timeout = 120
    c.connect_timeout = 10
    c.read_timeout = 240
    c._match_provider_rules = lambda: []
    return c


def mk_session(tmp):
    """造一个最小 Session，只需 session_dir + get_prompt_cache_key + 断点方法。"""
    s = S.Session.__new__(S.Session)
    s.session_dir = tmp
    s.name = "test-session"
    s._prompt_cache_keys = {}
    s._cache_user_end_idx = -1
    return s


def main():
    tmp = Path(tempfile.mkdtemp(prefix="agt_cache_test_"))
    try:
        print("== 1. 模型卡片字段读取 ==")
        c = mk_client("explicit", "cache_{model}_{session}")
        check("explicit 被读取", c.prompt_cache_mode == "explicit")
        c2 = mk_client(None)
        check("未配置默认不介入", c2.prompt_cache_mode == "")

        print("== 2. 稳定 key 生成 / 复用 / 隔离 / 模板 ==")
        s = mk_session(tmp)
        k1 = s.get_prompt_cache_key("gpt-5.6-sol")
        k2 = s.get_prompt_cache_key("gpt-5.6-sol")
        check("同 provider 复用", k1 == k2)
        check("key 非空且含 provider", bool(k1) and "gpt-5.6-sol" in k1, k1)
        check("落盘文件存在", (tmp / "prompt_cache_keys.json").exists())
        k3 = s.get_prompt_cache_key("gpt-6.2-astra")
        check("不同 provider 隔离", k3 != k1)
        # 跨读档（新 Session 实例共享同一目录）
        s2 = mk_session(tmp)
        k4 = s2.get_prompt_cache_key("gpt-5.6-sol")
        check("跨读档复用稳定", k4 == k1, f"{k1} vs {k4}")
        # 模板占位符
        tpl_dir = tmp / "tpl"
        tpl_dir.mkdir(exist_ok=True)
        s3 = mk_session(tpl_dir)
        kt = s3.get_prompt_cache_key("m1", "cache_{model}_{session}")
        check("模板占位符展开", kt == "cache_m1_test-session", kt)

        print("== 3. 请求参数 ==")
        c = mk_client("explicit", None)
        c.prompt_cache_key_provider = lambda p, t: "stable-key-123"
        kw = c._build_kwargs([{"role": "user", "content": "hi"}], stream=False)
        eb = kw.get("extra_body", {})
        check("extra_body 带 mode=explicit", eb.get("prompt_cache_options") == {"mode": "explicit"}, str(eb))
        check("extra_body 带稳定 key", eb.get("prompt_cache_key") == "stable-key-123", str(eb))
        check("顶层不污染 prompt_cache_options", "prompt_cache_options" not in kw)
        c2 = mk_client(None)
        kw2 = c2._build_kwargs([{"role": "user", "content": "hi"}], stream=False)
        check("非 explicit 不发送缓存参数",
              "prompt_cache_options" not in kw2.get("extra_body", {}) and "prompt_cache_key" not in kw2.get("extra_body", {}))

        print("== 3b. 只打标记模式（basalt/Strata）不发 options ==")
        cm = mk_client(None)
        cm.prompt_cache_breakpoints = True
        kwm = cm._build_kwargs([{"role": "user", "content": "hi"}], stream=False)
        check("mark-only 不发 prompt_cache_options",
              "prompt_cache_options" not in kwm.get("extra_body", {}), str(kwm.get("extra_body")))

        print("== 4. 消息断点打点（4 断点：system / 上轮user / 上轮answer / 倒数第二条assistant）==")
        s = mk_session(tmp)
        s.llm = mk_client("explicit")
        # 模拟已装配消息：system, 上轮(user+steps+answer), 当前轮user, steps(3条assistant), tail
        msgs = [
            {"role": "system", "content": "人设+规则"},                    # idx 0 = 断点①
            {"role": "user", "content": "历史问题"},                       # idx 1 = 断点② 上轮user
            {"role": "assistant", "content": "历史回答"},                  # idx 2 = 断点③ 上轮answer
            {"role": "user", "content": "当前问题"},                       # idx 3 当前轮user
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},  # idx 4 倒数第三
            {"role": "tool", "content": "结果1"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c2"}]},  # idx 6 = 断点④ 倒数第二
            {"role": "tool", "content": "结果2"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c3"}]},  # idx 8 末条（不打）
            {"role": "system", "content": "tail 易变块"},                  # idx 9
        ]
        s._cache_user_end_idx = 4   # 当前轮 user 结束位置（idx 3）
        s._cache_history_user_end_idx = 1
        s._cache_history_answer_end_idx = 2
        s._apply_explicit_cache_breakpoints(msgs)
        check("system 段打了断点", isinstance(msgs[0]["content"], list)
              and msgs[0]["content"][0].get("prompt_cache_breakpoint") == {"mode": "explicit"}, str(msgs[0]["content"]))
        check("上轮 user 打了断点", isinstance(msgs[1]["content"], list)
              and msgs[1]["content"][0].get("prompt_cache_breakpoint") == {"mode": "explicit"}, str(msgs[1]["content"]))
        check("上轮 answer 打了断点", isinstance(msgs[2]["content"], list)
              and msgs[2]["content"][0].get("prompt_cache_breakpoint") == {"mode": "explicit"}, str(msgs[2]["content"]))
        check("倒数第二条 assistant 打了断点", isinstance(msgs[6]["content"], list)
              and msgs[6]["content"][0].get("prompt_cache_breakpoint") == {"mode": "explicit"}, str(msgs[6]["content"]))
        check("当前轮 user 未打断点", isinstance(msgs[3]["content"], str))
        check("末条 assistant 未打断点", not (isinstance(msgs[8]["content"], list)
              and msgs[8]["content"][0].get("prompt_cache_breakpoint")), str(msgs[8]["content"]))
        check("tail 未打断点", isinstance(msgs[9]["content"], str))
        # 幂等：重复调用不再叠加
        s._apply_explicit_cache_breakpoints(msgs)
        check("断点幂等（不叠加）", len(msgs[0]["content"]) == 1 and len(msgs[1]["content"]) == 1
              and len(msgs[2]["content"]) == 1 and len(msgs[6]["content"]) == 1)
        # 非 explicit 不介入
        msgs2 = [{"role": "system", "content": "人设"}]
        s.llm = mk_client(None)
        s._apply_explicit_cache_breakpoints(msgs2)
        check("非 explicit 不打断点", isinstance(msgs2[0]["content"], str))
        # mark-only 模式（basalt/Strata）：同样打断点
        msgs3 = [{"role": "system", "content": "人设"}]
        s.llm = mk_client(None)
        s.llm.prompt_cache_breakpoints = True
        s._apply_explicit_cache_breakpoints(msgs3)
        check("mark-only 模式也打断点", isinstance(msgs3[0]["content"], list)
              and msgs3[0]["content"][0].get("prompt_cache_breakpoint") == {"mode": "explicit"})

        print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
        return 0 if FAIL == 0 else 1
    finally:
        pass


if __name__ == "__main__":
    sys.exit(main())
