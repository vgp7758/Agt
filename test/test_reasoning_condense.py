#!/usr/bin/env python3
"""test_reasoning_condense.py —— 超长 reasoning 瘦身验证（2026-12-05 用户裁定）。

场景：
① 短思考（含正常多句）原样保留，不加标记；
② 循环思考（顶满 65k 那种，末句 "I have thought..."）→ 只保留纯末句，不带任何丢弃标记；
③ _postprocess_response 出口对所有构造点生效（含 answer_reasoning 路径：tool_calls 空 + content 空）；
④ 阈值可调（0=关闭）；
⑤ 无句末标点的长文本 → 退化为末尾窗口，不抛异常。

运行：python test/test_reasoning_condense.py（仓库根执行）
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import llm_client as L

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    mark = "✅" if cond else "❌"
    print(f"{mark} {name}" + (f"  {detail}" if detail and not cond else ""))
    PASS, FAIL = PASS + (1 if cond else 0), FAIL + (0 if cond else 1)


def main():
    orig = L._REASONING_TRUNCATE_CHARS
    try:
        print("== 1. 短思考不截断 ==")
        short = "用户报告画布连线报错。\n我需要检查 DirectorDesk.vue 的 watch 监听。\n先看调用栈。"
        out = L._condense_reasoning(short)
        check("短文本原样返回", out == short, repr(out[:80]))

        print("== 2. 循环超长思考只留末句 ==")
        loop = ("我需要检查 rebuildDescEdges 的实现。\n" * 3000) + \
               "I have thought about this long enough; time to give my answer."
        check("原文本确实超阈值", len(loop) > L._REASONING_TRUNCATE_CHARS, str(len(loop)))
        out = L._condense_reasoning(loop)
        check("投影里不带丢弃标记", not out.startswith("（前段思考") and "已丢弃" not in out, repr(out[:80]))
        check("末句被保留", "time to give my answer." in out, repr(out[-120:]))
        check("循环复述段被丢弃", out.count("rebuildDescEdges") == 0, str(out.count("rebuildDescEdges")))
        check("体积大幅缩减", len(out) < 1000, str(len(out)))

        print("== 3. 统一出口生效（step / answer 两条路径）==")
        r_step = L._postprocess_response(L.LLMResponse(content="", reasoning=loop, tool_calls=[{"id": "1", "name": "x", "arguments": {}}]))
        check("tool_calls 步的 reasoning 被瘦身", len(r_step.reasoning) < 1000, str(len(r_step.reasoning)))
        r_ans = L._postprocess_response(L.LLMResponse(content="", reasoning=loop, tool_calls=[]))
        check("answer_reasoning 路径被瘦身", len(r_ans.reasoning) < 1000, str(len(r_ans.reasoning)))
        r_short = L._postprocess_response(L.LLMResponse(content="", reasoning=short, tool_calls=[]))
        check("短 answer_reasoning 原样", r_short.reasoning == short)

        print("== 4. 阈值开关 ==")
        L._REASONING_TRUNCATE_CHARS = 0
        check("阈值 0 关闭截断", L._condense_reasoning(loop) == loop)
        L._REASONING_TRUNCATE_CHARS = orig

        print("== 5. 无句末标点长文本 ==")
        noend = "啊" * 25000
        out2 = L._condense_reasoning(noend)
        check("退化为末尾窗口且不抛异常", len(out2) == L._REASONING_KEEP_TAIL_CHARS and "前段思考" not in out2, str(len(out2)))

        print("== 6. 边界：恰好阈值 ==")
        L._REASONING_TRUNCATE_CHARS = 100
        check("等于阈值不截断", L._condense_reasoning("字" * 100) == "字" * 100)
        check("超 1 字触发截断", len(L._condense_reasoning("字" * 101)) == 100)
        L._REASONING_TRUNCATE_CHARS = orig
    finally:
        L._REASONING_TRUNCATE_CHARS = orig

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
