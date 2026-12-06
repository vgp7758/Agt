#!/usr/bin/env python3
"""test_profile_fp_share.py —— 模型指纹去名 + 跨 provider 同参建档复用（用户裁定 2026-12-06）。

背景：指纹原为 model_name|vision|window；去名后只由投影参数构成（vision|window），
同参不同名的模型（多卡片指向同一后端/同窗口）不必各算一份档位建档。

覆盖：
  ① 指纹形态：只含 vision|window，不含模型名；
  ② _fp_matches 兼容：旧格式 name|vision|window 与新格式末两段相同即匹配；
  ③ 跨 provider 复用：A 有建档，B 无建档但参数相同 → _decide_switch_shape(B) 采用 A 的；
  ④ 参数不同不复用：B 的窗口不同 → 指纹不匹配 → 返回 None（重算）；
  ⑤ 源 provider 曾超窗拒收 → 不复用它的建档；
  ⑥ est 超窗 → 即使指纹匹配也拒（返回 None）；
  ⑦ meta 存档旧格式指纹 load 时不白刷账本（dirty 不被置）。

运行：python test/test_profile_fp_share.py（仓库根执行）
"""
import json
import os
import sys
import tempfile
from pathlib import Path

# AGT_HOME 隔离（import config/session 之前）
os.environ["AGT_HOME"] = tempfile.mkdtemp(prefix="agt_fp_share_home_")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from session import Session, Turn  # noqa: E402

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    print(("✅ " if cond else "❌ ") + name + (f"  {detail}" if detail and not cond else ""))
    PASS, FAIL = PASS + (1 if cond else 0), FAIL + (0 if cond else 1)


class FakeLLM:
    def __init__(self, name="prov-a", win=100000, vision=False):
        self.model_name = name
        self.vision_supported = vision
        self.max_effective_context_window = win
        self.fold_target_ratio = None
        self.profile_detail_step = None
        self.on_switch = None
        self._window_exceeded = {}


def mk_session(tmp, llm, n_turns=3):
    s = Session(system="测试人设", llm=llm, workspace=str(tmp),
                recent_window_turns=4, max_steps_per_turn=200,
                session_dir=str(tmp / "sess"))
    Path(s.session_dir).mkdir(parents=True, exist_ok=True)
    for i in range(n_turns):
        s.turns.append(Turn(user_message=f"问题{i}", answer=f"回答{i}"))
    return s


def write_shape(sdir, provider, fp, fc=2, bs=None, sos=0, est_tokens=0, est_chars=0):
    """手写 provider 建档（等价 _save_tier_shape）。"""
    Path(sdir, f"tier_{provider}.json").write_text(json.dumps({
        "provider": provider, "profile_fp": fp, "tiering_mode": "",
        "saved_at": 1, "turns": 3,
        "tier_boundaries": bs if bs is not None else [0, 1],
        "fold_count": fc, "sos_count": sos, "sos_summary": "",
        "global_summary": "", "est_chars": est_chars, "est_tokens": est_tokens,
    }, ensure_ascii=False), encoding="utf-8")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="agt_fp_share_"))

    print("== 1. 指纹形态（去名）==")
    s = mk_session(tmp, FakeLLM("basalt", win=400000, vision=True))
    fp = s._profile_fingerprint()
    check("指纹只两段（vision|window）", fp.count("|") == 1, repr(fp))
    check("指纹不含模型名", "basalt" not in fp, repr(fp))
    check("指纹值正确", fp == "True|400000", repr(fp))
    # 同参不同名 → 指纹相同
    s2 = mk_session(tmp / "b", FakeLLM("qwen4_src", win=400000, vision=True))
    check("同参不同名指纹相等", s._profile_fingerprint() == s2._profile_fingerprint(),
          f"{fp} vs {s2._profile_fingerprint()}")

    print("== 2. _fp_matches 兼容 ==")
    m = Session._fp_matches
    check("新格式自身匹配", m("True|400000", "True|400000") is True)
    check("旧格式（name|v|w）与新格式匹配", m("basalt|True|400000", "True|400000") is True)
    check("窗口不同不匹配", m("basalt|True|400000", "True|200000") is False)
    check("vision 不同不匹配", m("basalt|True|400000", "False|400000") is False)
    check("空值不匹配", m("", "True|400000") is False and m("True|1", "") is False)

    print("== 3. 跨 provider 同参复用 ==")
    sdir = str(tmp / "sess")
    llm_a = FakeLLM("prov-a", win=400000, vision=True)
    sa = mk_session(tmp, llm_a)
    write_shape(sdir, "prov-a", sa._profile_fingerprint(), fc=5)
    llm_b = FakeLLM("prov-b", win=400000, vision=True)   # 同参、不同名、无建档
    sb = mk_session(tmp, llm_b)
    got = sb._decide_switch_shape("prov-b")
    check("B 无建档但采用 A 的同参建档", got is not None and got.get("fold_count") == 5,
          str(got)[:120])

    print("== 4. 参数不同不复用 ==")
    llm_c = FakeLLM("prov-c", win=200000, vision=True)   # 窗口不同
    sc = mk_session(tmp, llm_c)
    write_shape(sdir, "prov-c", "")   # 占位（不写：让 prov-c 无建档）
    Path(sdir, "tier_prov-c.json").unlink(missing_ok=True)
    got_c = sc._decide_switch_shape("prov-c")
    check("窗口不同 → 不采用（返回 None）", got_c is None, str(got_c)[:80])

    print("== 5. 源 provider 超窗拒收 → 不复用 ==")
    llm_d = FakeLLM("prov-d", win=400000, vision=True)
    llm_d._window_exceeded = {"prov-a": True}   # prov-a 曾被报超窗拒收
    sd2 = mk_session(tmp, llm_d)
    got_d = sd2._decide_switch_shape("prov-d")
    check("源建档不可信 → 不采用", got_d is None, str(got_d)[:80])

    print("== 6. est 超窗 → 拒 ==")
    llm_e = FakeLLM("prov-e", win=100000, vision=True)
    # 锚点外推 = est_tokens + (当前字符 - est_chars)/比率：est_tokens 须显著大于窗口，
    # 才能保证在当前（很小）的测试体量下外推结果仍超窗。
    write_shape(sdir, "prov-e", "True|100000", est_tokens=500000, est_chars=100000)
    se = mk_session(tmp, llm_e)
    got_e = se._decide_switch_shape("prov-e")
    check("est 超窗 → 返回 None", got_e is None, str(got_e)[:80])

    print("== 7. meta 旧格式指纹 load 兼容 ==")
    # 旧存档：name|vision|window；当前 profile 同参数（新格式）→ 不应置 dirty
    from session import Session as S2
    oss = S2.__new__(S2)
    oss.llm = FakeLLM("basalt", win=400000, vision=True)
    oss.max_effective_context_window = 400000
    check("旧格式 meta 指纹与新当前指纹兼容",
          S2._fp_matches("basalt|True|400000", oss._profile_fingerprint()))

    print("== 8. 指纹×模型系数表（observe 写入 + est 修正 + 回退）==")
    # A 模型跑过 observe → 表里有 A 自己的 cpt
    s8 = mk_session(tmp / "r8", FakeLLM("model-a", win=1000000), n_turns=3)
    msgs8 = [{"role": "user", "content": "x" * 1000}]
    s8.observe_llm_usage(msgs8, {"prompt_tokens": 250, "completion_tokens": 5,
                                 "total_tokens": 255})
    cpt_a = s8._fp_ratio_get()
    check("observe 后系数表有当前模型记录", cpt_a is not None and 1.0 <= cpt_a <= 8.0, str(cpt_a))

    # est 修正：有 own_cpt → 增量换算用当前模型 cpt
    shape8 = {"tier_boundaries": [0, 1], "fold_count": 0,
              "est_tokens": 5000, "est_chars": 20000}
    chars8 = s8._shape_chars_now([0, 1], 0)
    est8, mode8 = s8._est_shape_tokens(shape8)
    expect8 = int(5000 + (chars8 - 20000) / cpt_a)
    check("est 用当前模型 cpt 修正（anchor）", est8 == expect8 and mode8 == "anchor",
          f"{est8} vs {expect8} (mode={mode8})")

    # 同指纹不同名模型 B 无记录 → 回退源锚点比率 lc/lt
    s8b = mk_session(tmp / "r8b", FakeLLM("model-b", win=1000000), n_turns=3)
    est_b, mode_b = s8b._est_shape_tokens(shape8)
    cpt_anchor = max(1.0, min(8.0, 20000 / 5000))
    chars_b = s8b._shape_chars_now([0, 1], 0)
    expect_b = int(5000 + (chars_b - 20000) / cpt_anchor)
    check("无本模型记录回退锚点比率", est_b == expect_b and mode_b == "anchor",
          f"{est_b} vs {expect_b}")

    # B 也跑过 observe → B 用自己的 cpt（不再回退 A 的锚点）
    s8b.observe_llm_usage(msgs8, {"prompt_tokens": 400, "completion_tokens": 5,
                                  "total_tokens": 405})
    cpt_b = s8b._fp_ratio_get()
    check("B 跑轮后用自己的 cpt", cpt_b is not None and abs(cpt_b - cpt_a) > 1e-9,
          f"A={cpt_a} B={cpt_b}")

    print("== 9. 跨 provider 复用 + 系数表联动 ==")
    # A 有建档，B 无建档但同指纹 → 复用；B 跑过 observe 后 est 用 B 的 cpt
    # （复用发生在【同一 session_dir】的 sibling 扫描——A/B 须共享目录，模拟同会话切模型）
    r9 = tmp / "r9"
    s9 = mk_session(r9, FakeLLM("prov-a9", win=1000000), n_turns=5)
    fp9 = s9._profile_fingerprint()
    write_shape(str(r9 / "sess"), "prov-a9", fp9, fc=2, bs=[0, 1], est_tokens=8000, est_chars=30000)
    s9b = mk_session(r9, FakeLLM("prov-b9", win=1000000), n_turns=5)   # 同 session_dir
    got9 = s9b._decide_switch_shape("prov-b9")
    check("B 无建档 → 复用 A 的同参建档", got9 is not None and got9.get("provider") == "prov-a9",
          str(got9)[:60] if got9 else "None")
    s9b.observe_llm_usage(msgs8, {"prompt_tokens": 300, "completion_tokens": 5,
                                  "total_tokens": 305})
    got9b = s9b._decide_switch_shape("prov-b9")
    check("B 跑轮后仍复用（系数表不阻断 adopt）", got9b is not None,
          str(got9b)[:60] if got9b else "None")

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())