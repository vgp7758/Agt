#!/usr/bin/env python3
"""test_cache_boundaries.py —— 缓存断点边界治理（施工牌 p_880e6833，2026-12-06）验证。

覆盖 6 类场景：
  ① ltm 前移：默认装配清单 + multiagent 段序基准，ltm 都在 history 之前；
  ② hint 固化：投影收割 lazy callable → before_turn_hint，轮内投影与归档渲染逐字节一致；
  ③ 3 断点落点：system / 上轮 user / 当前轮 user 三处，跳过 steps/tail；
  ④ 预热语义：上一轮当前 user 断点 = 本轮上轮 user 断点（同一条消息同一字节）；
  ⑤ 旧档兼容：无 before_turn_hint 字段的 Turn / turn_end 事件 → 空串，行为不变；
  ⑥ 幂等：重复装配不叠加断点标记。

运行：python test/test_cache_boundaries.py（仓库根执行）
"""
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

# AGT_HOME 隔离（import config/session 之前），不碰真实 ~/.agt/
os.environ.setdefault("AGT_HOME", tempfile.mkdtemp(prefix="agt_cache_bounds_home_"))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import session as S          # noqa: E402
import multiagent as MA      # noqa: E402

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    print(("✅ " if cond else "❌ ") + name + (f"  {detail}" if detail and not cond else ""))
    PASS, FAIL = PASS + (1 if cond else 0), FAIL + (0 if cond else 1)


class FakeLLM:
    def __init__(self, mode=None, mark_only=False, vision=False):
        self.prompt_cache_mode = mode or ""
        self.prompt_cache_breakpoints = mark_only
        self.vision_supported = vision
        self.model_name = "test-prov"
        self.max_effective_context_window = 100000
        self.fold_target_ratio = None
        self.profile_detail_step = None
        self.on_switch = None


def mk_full_session(tmp):
    """真实 Session（走 _walk_plan 全段装配），用于 ltm 位置 / hint 一致 / 预热语义。"""
    s = S.Session(system="测试人设", llm=FakeLLM(), workspace=str(tmp),
                  recent_window_turns=4, max_steps_per_turn=200)
    return s


def mk_min_session(mode="explicit", mark_only=False):
    """最小 Session（__new__），只测 _apply_explicit_cache_breakpoints。"""
    s = S.Session.__new__(S.Session)
    s.llm = FakeLLM(mode, mark_only)
    s._cache_history_user_end_idx = -1
    s._cache_user_end_idx = -1
    return s


def bp(msg, last=True):
    """取消息 content 上的 prompt_cache_breakpoint 标记（末块 / 首块）。"""
    c = msg.get("content")
    if not isinstance(c, list) or not c:
        return None
    blk = c[-1] if last else c[0]
    return blk.get("prompt_cache_breakpoint") if isinstance(blk, dict) else None


def main():
    tmp = Path(tempfile.mkdtemp(prefix="agt_cache_bounds_"))

    print("== 1. ltm 前移（装配清单 + multiagent 段序）==")
    plan = [x["name"] for x in S.Session._DEFAULT_ASSEMBLY_PLAN]
    check("session 默认清单 ltm 在 history 前", plan.index("ltm") < plan.index("history"), str(plan))
    order = MA._ASSEMBLY_SEG_ORDER
    check("multiagent 段序基准 ltm 在 history 前", order.index("ltm") < order.index("history"), str(order))
    check("ltm 紧跟 rules 之后", plan[2] == "ltm", str(plan))

    print("== 2. hint 固化 + 轮内/归档逐字节一致 ==")
    s = mk_full_session(tmp)
    HINT = "<system-reminder>hint</system-reminder>"
    # 轮内：lazy callable 挂载 → 投影收割 → 固化到 before_turn_hint
    cur = S.Turn(user_message="问题A")
    cur._before_turn_hint = lambda: HINT
    s._current = cur
    inline_msgs = s._seg_msgs_user_message()
    inline_content = inline_msgs[0]["content"]
    check("收割后固化到 before_turn_hint", cur.before_turn_hint == HINT, repr(cur.before_turn_hint))
    check("lazy 句柄已清空（幂等）", cur._before_turn_hint == "", repr(cur._before_turn_hint))
    check("轮内 user 含 hint", inline_content == "问题A\n" + HINT, repr(inline_content))
    # 二次渲染不重复拼接
    inline2 = s._seg_msgs_user_message()[0]["content"]
    check("二次渲染 hint 不重复", inline2 == inline_content, repr(inline2))
    # 归档：同一条 Turn 进 history，_user_content 同款拼回
    archived_content = s._user_content(cur)
    check("轮内投影 == 归档渲染（逐字节一致）", archived_content == inline_content,
          f"inline={inline_content!r} archived={archived_content!r}")

    print("== 3. 3 断点落点（system / 上轮 user / 当前轮 user）==")
    sm = mk_min_session()
    msgs = [
        {"role": "system", "content": "人设+rules+ltm"},
        {"role": "user", "content": "上轮user"},       # idx 1 = 上轮 user
        {"role": "assistant", "content": "上轮回答"},
        {"role": "user", "content": "当前轮user"},     # idx 3 = 当前轮 user
        {"role": "assistant", "content": None, "tool_calls": []},
        {"role": "system", "content": "tail 易变块"},
    ]
    sm._cache_history_user_end_idx = 1
    sm._cache_user_end_idx = 4   # uend=4 → uend-1=3（当前轮 user）
    sm._apply_explicit_cache_breakpoints(msgs)
    check("断点① system 已标记", bp(msgs[0]) == {"mode": "explicit"}, str(msgs[0]["content"]))
    check("断点② 上轮 user 已标记", bp(msgs[1]) == {"mode": "explicit"}, str(msgs[1]["content"]))
    check("断点③ 当前轮 user 已标记（Bug①转正）", bp(msgs[3]) == {"mode": "explicit"}, str(msgs[3]["content"]))
    check("assistant 未打断点", bp(msgs[2]) is None and bp(msgs[4]) is None)
    check("tail 未打断点", bp(msgs[5]) is None)
    check("断点总数为 3（≤ 官方 4）",
          sum(1 for m in msgs if bp(m)) == 3)

    print("== 4. 预热语义（上一轮当前 user == 本轮上轮 user）==")
    # 上一轮：一条带 hint 的 Turn 作为【当前轮 user】打断点③
    turn = S.Turn(user_message="跨轮问题", before_turn_hint=HINT)
    prev_user_content = s._user_content(turn)   # 上一轮当前 user 的字节
    prev_msgs = [
        {"role": "system", "content": "人设"},
        {"role": "user", "content": prev_user_content},
    ]
    sp = mk_min_session()
    sp._cache_history_user_end_idx = -1
    sp._cache_user_end_idx = 2   # 当前轮 user 在 idx 1
    sp._apply_explicit_cache_breakpoints(prev_msgs)
    bp_prev = bp(prev_msgs[1])
    # 本轮：同一条 Turn 平移进 history 成为【上轮 user】打断点②
    next_user_content = s._user_content(turn)   # 本轮归档渲染的字节
    check("跨轮同一条 user 字节一致（预热前提）", next_user_content == prev_user_content,
          f"prev={prev_user_content!r} next={next_user_content!r}")
    next_msgs = [
        {"role": "system", "content": "人设"},
        {"role": "user", "content": next_user_content},   # idx 1 = 上轮 user
        {"role": "user", "content": "本轮新问题"},        # idx 2 = 当前轮 user
    ]
    sn = mk_min_session()
    sn._cache_history_user_end_idx = 1
    sn._cache_user_end_idx = 3
    sn._apply_explicit_cache_breakpoints(next_msgs)
    bp_next = bp(next_msgs[1])
    check("上一轮断点③ == 本轮断点②（同一位置语义）", bp_prev == bp_next == {"mode": "explicit"},
          f"prev={bp_prev} next={bp_next}")

    print("== 5. 旧档兼容（无 before_turn_hint 字段）==")
    old = S.Turn(user_message="旧档问题")
    check("Turn 默认 before_turn_hint 为空串", old.before_turn_hint == "", repr(old.before_turn_hint))
    old_content = s._user_content(old)
    check("旧档 user 渲染不拼 hint（行为不变）", old_content == "旧档问题", repr(old_content))
    # _replay_events：turn_end 事件无 before_turn_hint 字段
    events = [
        {"event": "turn_start", "user": "旧档问题", "images": []},
        {"event": "turn_end", "answer": "回答"},
    ]
    turns = S._replay_events(events)
    check("旧事件重放 before_turn_hint 回退空串",
          len(turns) == 1 and turns[0].before_turn_hint == "", str(turns))
    # 新事件带 hint → 回填
    events2 = [
        {"event": "turn_start", "user": "新档问题", "images": []},
        {"event": "turn_end", "answer": "回答", "before_turn_hint": HINT},
    ]
    turns2 = S._replay_events(events2)
    check("新事件重放回填 hint", turns2[0].before_turn_hint == HINT, repr(turns2[0].before_turn_hint))

    print("== 6. 幂等（重复装配不叠加）==")
    sm2 = mk_min_session()
    msgs2 = [
        {"role": "system", "content": "人设"},
        {"role": "user", "content": "上轮"},
        {"role": "user", "content": "当前"},
    ]
    sm2._cache_history_user_end_idx = 1
    sm2._cache_user_end_idx = 3
    sm2._apply_explicit_cache_breakpoints(msgs2)
    lens1 = [len(m["content"]) for m in msgs2 if isinstance(m.get("content"), list)]
    sm2._apply_explicit_cache_breakpoints(msgs2)
    lens2 = [len(m["content"]) for m in msgs2 if isinstance(m.get("content"), list)]
    check("重复调用断点块数不变", lens1 == lens2, f"{lens1} vs {lens2}")
    check("每处仅 1 个断点标记", all(n == 1 for n in lens2), str(lens2))
    # 非 explicit / 非 mark-only 不介入
    sm3 = mk_min_session(mode="")
    msgs3 = [{"role": "system", "content": "人设"}]
    sm3._apply_explicit_cache_breakpoints(msgs3)
    check("非 explicit 不打断点", isinstance(msgs3[0]["content"], str))
    # mark-only 模式也打
    sm4 = mk_min_session(mode="", mark_only=True)
    msgs4 = [{"role": "system", "content": "人设"}]
    sm4._apply_explicit_cache_breakpoints(msgs4)
    check("mark-only 模式也打断点", bp(msgs4[0]) == {"mode": "explicit"})

    print("== 7. _walk_plan 端到端记录 history 段最后 user 索引 ==")
    sw = mk_full_session(tmp)
    for i in range(3):
        sw.turns.append(S.Turn(user_message=f"历史问题{i}", answer=f"回答{i}"))
    sw._current = S.Turn(user_message="当前问题")
    wmsgs, _ = [], []
    sw._walk_plan(wmsgs, _)
    hend, uend = sw._cache_history_user_end_idx, sw._cache_user_end_idx
    check("history 段最后 user 索引已记录", 0 <= hend < len(wmsgs)
          and wmsgs[hend]["role"] == "user", f"hend={hend}")
    check("该 user 是历史段最后一条（历史问题2）",
          "历史问题2" in str(wmsgs[hend]["content"]), str(wmsgs[hend]["content"])[:60])
    check("history-end 索引 < 当前轮 user 索引", 0 <= hend < uend - 1,
          f"hend={hend} uend={uend}")
    check("当前轮 user 索引指向当前问题", "当前问题" in str(wmsgs[uend - 1]["content"]),
          str(wmsgs[uend - 1]["content"])[:60])

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
