#!/usr/bin/env python3
"""test_history_reasoning_condense.py —— 历史轮 reasoning 瘦身开关验证（用户裁定 2026-12-06）。

场景：
① condense_to_last_sentence 单测：多句取末句 / 单界取界后 / 无标点退化末尾窗口 / 空文本；
② config.load_condense_history_reasoning 默认 True（键缺失=开）；
③ Session 级：历史轮 answer_reasoning + step reasoning → 投影只留末句（默认开）；存档原文不受影响；
④ 开关关 → 旧行为（档1 原样 / rcap 截断带"完整可 recall"标注）；
⑤ 当前轮 reasoning 恒全量（不受开关影响）；
⑥ _shape_weight_tables 估算口径：瘦身开时阶梯档估算字符数更小（reasoning 按末句计）。

运行：python test/test_history_reasoning_condense.py（仓库根执行）
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import config
import llm_client as L
from session import Session, Step, ToolCall

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    mark = "✅" if cond else "❌"
    print(f"{mark} {name}" + (f"  {detail}" if detail and not cond else ""))
    PASS, FAIL = PASS + (1 if cond else 0), FAIL + (0 if cond else 1)


LONG_STEP_R = ("第一步：检查画布连线的报错。\n" * 30) + "结论：问题出在 watch 监听。"
LONG_ANS_R = ("分析请求路径。\n" * 20) + "最终结论：加一个空数组守卫。"


def make_session():
    s = Session(system="t", llm=None)
    s.max_effective_context_window = 0   # 走 window/full 模式（tiered 需窗口）
    # 测试隔离：跳过命名（LLM=None 会走 fallback 并绑定持久化路径建目录）与自动落盘
    s._ensure_name = lambda: None
    s._autosave = lambda: None
    return s


def main():
    _orig = config.load_runtime_settings
    print("== 1. condense_to_last_sentence 单测 ==")
    t = "第一句。第二句！第三句？结论在这里。"
    out = L.condense_to_last_sentence(t)
    check("多句取最后一句", out == "结论在这里。", repr(out))
    out = L.condense_to_last_sentence("没有标点的文字" * 200)
    check("无标点退化末尾窗口", len(out) == L._REASONING_KEEP_TAIL_CHARS, str(len(out)))
    check("空文本原样", L.condense_to_last_sentence("") == "")
    out = L.condense_to_last_sentence("前句。末句无标点收尾")
    check("单界取界后全文", out == "末句无标点收尾", repr(out))

    print("== 2. config 默认 ==")
    try:
        config.load_runtime_settings = lambda: {}
        check("键缺失默认 True", config.load_condense_history_reasoning() is True)
        config.load_runtime_settings = lambda: {"condense_history_reasoning": False}
        check("显式 False", config.load_condense_history_reasoning() is False)
        config.load_runtime_settings = lambda: {"condense_history_reasoning": True}
        check("显式 True", config.load_condense_history_reasoning() is True)
    finally:
        config.load_runtime_settings = _orig

    print("== 3. Session 级：历史轮投影（默认开） ==")
    config.load_runtime_settings = lambda: {}
    try:
        s = make_session()
        s.start_turn("历史轮用户消息")
        s._current.steps.append(Step(reasoning=LONG_STEP_R,
                                     tool_calls=[ToolCall(call_id="c1")]))
        s.toollog.record("c1", "read_file", {"path": "x"}, "done")
        s.finish_turn("历史轮回答", answer_reasoning=LONG_ANS_R)
        check("轮已归档", len(s.turns) == 1 and s._current is None)

        msgs = s._history_full_msgs()
        a_msgs = [m for m in msgs if m.get("role") == "assistant"]
        step_rc = next((m.get("reasoning_content") for m in a_msgs if m.get("tool_calls")), None)
        ans_rc = next((m.get("reasoning_content") for m in a_msgs if not m.get("tool_calls")), None)
        check("历史轮 step reasoning 只留末句",
              step_rc == "结论：问题出在 watch 监听。", repr((step_rc or "")[-40:]))
        check("历史轮 answer_reasoning 只留末句",
              ans_rc == "最终结论：加一个空数组守卫。", repr((ans_rc or "")[-40:]))
        check("存档原文不受影响（完整 reasoning 仍可 recall）",
              s.turns[0].steps[0].reasoning == LONG_STEP_R
              and s.turns[0].answer_reasoning == LONG_ANS_R)

        print("== 4. 开关关 → 旧行为 ==")
        config.load_runtime_settings = lambda: {"condense_history_reasoning": False}
        msgs = s._history_full_msgs()
        a_msgs = [m for m in msgs if m.get("role") == "assistant"]
        step_rc = next((m.get("reasoning_content") for m in a_msgs if m.get("tool_calls")), None)
        ans_rc = next((m.get("reasoning_content") for m in a_msgs if not m.get("tool_calls")), None)
        check("step reasoning 原样（档1 rcap=None）", step_rc == LONG_STEP_R)
        check("answer_reasoning 原样", ans_rc == LONG_ANS_R)
        out = s._hist_reasoning("A" * 300, rcap=100)
        check("rcap 截断路径可用（档2+）",
              out.startswith("A" * 100) and "完整可 recall" in out, repr(out[-30:]))

        print("== 5. 当前轮 reasoning 恒全量（开关开也不压） ==")
        config.load_runtime_settings = lambda: {}
        s.start_turn("当前轮用户消息")
        s._current.steps.append(Step(reasoning=LONG_STEP_R,
                                     tool_calls=[ToolCall(call_id="c2")]))
        s.toollog.record("c2", "read_file", {"path": "y"}, "done")
        msgs = s._seg_msgs_steps()
        rc = next((m.get("reasoning_content") for m in msgs
                   if m.get("role") == "assistant"), None)
        check("当前轮 step reasoning 全量", rc == LONG_STEP_R, repr((rc or "")[-40:]))

        print("== 6. 估算口径一致性（_shape_weight_tables 计 reasoning） ==")
        config.load_runtime_settings = lambda: {}
        _ws_on, _wt_on, _ = s._shape_weight_tables([], [])
        config.load_runtime_settings = lambda: {"condense_history_reasoning": False}
        _ws_off, _wt_off, _ = s._shape_weight_tables([], [])
        check("瘦身开时阶梯档估算字符数更小", _wt_on[-1] < _wt_off[-1],
              f"{_wt_on[-1]} vs {_wt_off[-1]}")
        # 注：_render_turn_at_level/_count_chars 口径本就不计 reasoning_content（既有设计：
        # 与 _estimate_tokens 分子同口径）——对开关不敏感，render-chars 缓存无需迁移。
    finally:
        config.load_runtime_settings = _orig

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
