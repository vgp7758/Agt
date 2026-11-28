# -*- coding: utf-8 -*-
"""复现验证：切回链首（reset）发生在投影装配之后 → 链首收到按大窗口装配的投影 → 超窗拒收。

20048 basalt 实锤（2026-11-29）：basalt 窗口 200k（panic 235k），会话在 proxy（400k）时代
攒到 ~425k token。回退循环里 reset 切回 basalt 发生在 llm.chat() 内部——投影早已按 proxy
窗口装配，原样发给 basalt → 400 "request exceeds the context window: prompt (424702 tokens)
leaves no room to answer in the context (262144)" → 包成 502 → 进 900s 冷却 → 回退 proxy。
每 15 分钟冷却到期重演一次，basalt 永远用不上。

修复三点：
  ① Agent._chat_msgs 在【投影装配之前】先 reset 切回（钩子同步窗口 + adopt/recalc，
     messages_for_llm 按新窗口装配）；
  ② maybe_reset_to_head 链首仍在冷却 → 不切回（避免两趟无谓切换钩子把投影形态来回翻、
     链首的异步重定型被当场打断留下半截建档）；
  ③ provider 报超窗拒收 → _window_exceeded 记名 → 其档位建档作废，下次切入强制重算；
     该 provider 成功一次即解除。

不连真实 LLM（_chat_inner 打桩）。
"""
import sys, os, time, types, hashlib, json
sys.path.insert(0, r"D:\AI_Usings\Agt\src")

import httpx
from unittest.mock import patch
from openai import InternalServerError
import llm_client as lc
from llm_client import LLMClient, LLMResponse

ok = fail = 0


def chk(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✅ {name}")
    else:
        fail += 1
        print(f"  ❌ {name}  {extra}")


def make_502_window():
    """20048 basalt 的真实报错形态：网关 502 包 backend 400 超窗文本。"""
    req = httpx.Request("POST", "http://127.0.0.1:8090/v1/chat/completions")
    body = {"error": {"message": 'RuntimeError: backend HTTP 400: {"error": {"type": '
                      '"invalid_request_error", "message": "request exceeds the context window: '
                      'prompt (424702 tokens) leaves no room to answer in the context (262144); '
                      'requests are never truncated"}}', "type": "proxy_error", "code": 502}}
    resp = httpx.Response(502, request=req, json=body)
    return InternalServerError(message=json.dumps(body), response=resp, body=body)


print("== 1. 超窗文案识别（_is_window_exceeded）==")
chk("20048 basalt 网关 502 包裹文本命中",
    lc._is_window_exceeded(make_502_window()))
chk("openai 经典 maximum context length 命中",
    lc._is_window_exceeded(Exception("This model's maximum context length is 8192 tokens, however you requested 9000")))
chk("llama-server 直连 exceeds the context window 命中",
    lc._is_window_exceeded(Exception("request exceeds the context window: prompt (100 tokens)")))
chk("context_length_exceeded 命中",
    lc._is_window_exceeded(Exception("400 - context_length_exceeded")))
chk("中文「上下文过长/超过上下文」命中",
    lc._is_window_exceeded(Exception("输入的上下文过长，请精简后重试")))
for neg in ("Internal Server Error", "Connection timeout", "rate limit exceeded, retry later",
            "Insufficient quota"):
    chk(f"非超窗不误报：{neg[:32]}", not lc._is_window_exceeded(Exception(neg)))

print("== 2. 回退循环：链首超窗 → 记名 + 冷却 + 回退；reset 切回受冷却门控 ==")
c = LLMClient(model_name="basalt-fake", fallback_chain=["proxy"], fallback_policy="reset")
calls = {"n": 0}


def fake_inner(self, messages, **kw):
    calls["n"] += 1
    if self.model_name == "basalt-fake":
        raise make_502_window()
    return LLMResponse(content=f"OK from {self.model_name}", reasoning="",
                       tool_calls=None, finish_reason="stop", usage={})


resp = None
with patch.object(LLMClient, "_chat_inner", fake_inner):
    resp = c.chat([{"role": "user", "content": "hi"}], tools=None)
chk("超窗后正常回退到 proxy 出活", resp is not None and resp.content == "OK from proxy",
    f"resp={resp and resp.content}")
chk("basalt-fake 进了超窗标记", "basalt-fake" in c._window_exceeded, str(c._window_exceeded))
chk("basalt-fake 照记冷却（防每步白撞）", any(k.startswith("basalt-fake:") for k in c._provider_cooldown),
    str(list(c._provider_cooldown)))
chk("当前模型已回退为 proxy", c.model_name == "proxy", c.model_name)

# reset 门控：链首在冷却 → 不切回（换 token 签名路径用 config 桩固定）
K = "basalt-fake:" + hashlib.md5(b"testtok").hexdigest()[:8]
with patch.object(lc.config, "get_profile", lambda n: {"api_key": "testtok"}):
    c._provider_cooldown[K] = time.time()
    c._cooldown_sec_by_key[K] = 900.0
    c.maybe_reset_to_head()
    chk("链首冷却中 → 不切回（保持 proxy）", c.model_name == "proxy", c.model_name)
    chk("冷却剩余读数正确（≈900s）", 880 <= c._head_cooldown_remain("basalt-fake") <= 900,
        str(c._head_cooldown_remain("basalt-fake")))
    c._provider_cooldown[K] = time.time() - 901.0   # 冷却过期
    c.maybe_reset_to_head()
    chk("冷却过期 → 切回链首 basalt-fake", c.model_name == "basalt-fake", c.model_name)
    chk("sticky 策略不切回", (setattr(c, "fallback_policy", "sticky"),
                             c.switch_model("proxy", _user_initiated=False),
                             c.maybe_reset_to_head(), c.model_name == "proxy")[-1])

print("== 3. 超窗标记 → 档位建档作废（_decide_switch_shape 强制重算）==")
import session as session_mod
from session import Session

s = Session.__new__(Session)
shape = {"provider": "basalt", "profile_fp": "basalt|True|200000", "tiering_mode": "steps",
         "tier_boundaries": [1137, 1137, 1137, 1137], "fold_count": 1109,
         "sos_count": 0, "sos_summary": "", "global_summary": "", "est_chars": 0, "est_tokens": 0}
s.llm = types.SimpleNamespace(_window_exceeded={"basalt"}, max_effective_context_window=200000)
s._read_tier_shape = lambda n: dict(shape)
s._profile_fingerprint = lambda: "basalt|True|200000"
got = s._decide_switch_shape("basalt")
chk("报过超窗 → 建档作废返回 None（强制重算）", got is None, f"got={type(got)}")
s.llm._window_exceeded = set()
s._est_shape_tokens = lambda sh: (100, "anchor")
got2 = s._decide_switch_shape("basalt")
chk("无超窗标记 → 建档正常采用（adopt）", isinstance(got2, dict) and got2.get("provider") == "basalt",
    f"got={type(got2)}")
def _est_big(sh):
    return 999999, "anchor"


s._est_shape_tokens = _est_big
chk("est 超窗仍会重算（原有判定不受影响）", s._decide_switch_shape("basalt") is None)

print("== 4. _chat_msgs：reset 切回发生在投影装配【之前】 ==")
import agent as agent_mod
from agent import Agent

order = []


class FakeLLM:
    def maybe_reset_to_head(self):
        order.append("reset")


class FakeSession:
    def messages_for_llm(self):
        order.append("assemble")
        return [{"role": "user", "content": "hi"}]


a = Agent.__new__(Agent)
a.llm = FakeLLM()
a.session = FakeSession()
a._hook_notes = []
a._answer_redo_draft = None
msgs = Agent._chat_msgs(a)
chk("顺序 = reset → 装配", order == ["reset", "assemble"], str(order))
chk("消息内容不变", msgs == [{"role": "user", "content": "hi"}], str(msgs)[:80])

order.clear()


class BoomLLM:
    def maybe_reset_to_head(self):
        order.append("reset-boom")
        raise RuntimeError("切换钩子炸了")


a.llm = BoomLLM()
msgs2 = Agent._chat_msgs(a)
chk("reset 抛异常不影响装配（降级按原模型）", order == ["reset-boom", "assemble"] and len(msgs2) == 1, str(order))

print(f"\n结果：{ok} 过 / {fail} 挂")
sys.exit(1 if fail else 0)
