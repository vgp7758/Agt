# -*- coding: utf-8 -*-
"""Qwen3/4 经 basalt 泄漏的带 nonce XML 工具调用 → 兜底解析。不连真实 LLM。

实测来源：E--Programs-comfy/sessions/c events.jsonl:15119 / 15334
（t1997 reasoning 顶满 65536 → 降 max_tokens 重试 → 模型吐 XML 当最终回答）。"""
import sys, json, pathlib as _pl
sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "src"))

from llm_client import (
    _parse_qwen_xml_calls, looks_like_qwen_xml_toolcall, looks_like_dsml_toolcall,
    _postprocess_response, LLMResponse,
)

ok = fail = 0


def chk(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✅ {name}")
    else:
        fail += 1
        print(f"  ❌ {name}  {extra}")


def xml(tools, nonce="6124c78e", prefix=""):
    """构造 Qwen XML 工具调用文本：tools = [(name, {arg: val}), ...]"""
    body = ""
    for name, args in tools:
        body += f"<tool_call:{nonce}>{name}"
        for k, v in args.items():
            body += f"<arg_key:{nonce}>{k}</arg_key:{nonce}><arg_value:{nonce}>{v}</arg_value:{nonce}>"
        body += f"</tool_call:{nonce}>"
    return f"{prefix}<tool_calls:{nonce}>{body}</tool_calls:{nonce}>"


print("== 1. 真实泄露样本 ==")
_SESS = _pl.Path(r"E:\.agt\repos\E--Programs-comfy\sessions\c\events.jsonl")
if _SESS.exists():
    lines = _SESS.read_text(encoding="utf-8").splitlines()
    for ln, want_name in ((15119, "run_python"), (15334, "write_file")):
        ans = json.loads(lines[ln - 1])["answer"]
        r = _parse_qwen_xml_calls(ans)
        chk(f"line{ln} 解析出 1 call", r and len(r[1]) == 1 and r[1][0]["name"] == want_name, str(r and r[1]))
        chk(f"line{ln} 参数非空且正文剥净", r and bool(r[1][0]["arguments"]) and r[0] == "")
        chk(f"line{ln} 泄漏判据命中", looks_like_dsml_toolcall(ans))
else:
    print("  （跳过：本机无该存档）")

print("== 2. 通用形态 ==")
r = _parse_qwen_xml_calls(xml([("write_file", {"path": "a.py", "content": "hello"})], prefix="思考中…\n"))
chk("单调用 + 前置思考保留", r and r[0] == "思考中…" and r[1][0]["name"] == "write_file", repr(r))
chk("字符串参数原样", r and r[1][0]["arguments"] == {"path": "a.py", "content": "hello"}, str(r))

r = _parse_qwen_xml_calls(xml([("run_python", {"code": "print(1)", "n": "12", "flag": "true"})], nonce="a1b2c3"))
chk("nonce 变体可解析", r and len(r[1]) == 1, str(r))
chk("数字/bool 参数原生化", r and r[1][0]["arguments"].get("n") == 12 and r[1][0]["arguments"].get("flag") is True,
    str(r and r[1][0]["arguments"]))

r = _parse_qwen_xml_calls(xml([("a", {"x": "1"}), ("b", {"y": "2"})]))
chk("多工具调用", r and len(r[1]) == 2 and [c["name"] for c in r[1]] == ["a", "b"], str(r))

r = _parse_qwen_xml_calls(xml([("x", {"k": "v"})]) + "\n后面是正文")
chk("容器后正文保留", r and "后面是正文" in r[0], repr(r and r[0]))

chk("无 XML 标记返回 None", _parse_qwen_xml_calls("普通回答") is None)
chk("普通文本不误判", not looks_like_qwen_xml_toolcall("讨论 tool_calls:nonce 这类标签的写法"))

print("== 3. _postprocess_response 出口 ==")
res = _postprocess_response(LLMResponse(content=xml([("write_file", {"path": "a.py"})])))
chk("解析成功 → tool_calls 回填、正文清空", bool(res.tool_calls) and not res.content.strip(),
    f"calls={res.tool_calls} content={res.content!r}")

res2 = _postprocess_response(LLMResponse(content="<tool_calls:abc123><tool_call:abc123>残缺"))
chk("结构残缺 → 不误当最终答案（content 未回填 call）", not res2.tool_calls, str(res2.tool_calls))

res3 = _postprocess_response(LLMResponse(content="", reasoning=xml([("x", {"a": "1"})])))
chk("泄漏在 reasoning → dsml_raw 带原文", bool(res3.dsml_raw) and "<tool_calls:" in res3.dsml_raw,
    repr(res3.dsml_raw[:60]))

print(f"\n结果: {ok} 通过 / {fail} 失败")
sys.exit(1 if fail else 0)
