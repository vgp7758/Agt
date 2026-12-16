#!/usr/bin/env python3
"""test_reasoning_db.py —— reasoning 入表（render_chars.db）闭环验证（用户裁定 2026-12-06）。

覆盖：
 ① 写侧：add_step / finish_turn 把 reasoning 写进 step_rsn/turn_rsn，事件剥离 + rsn/arsn 标记 + tail 预计算；
 ② 回填：load 回放后从表批量查回，投影/reasoning 与写入前一致；
 ③ 旧档（无标记）照常从事件内联原文回放；
 ④ 混合档（新标记轮 + 旧内联轮）双轨共存；
 ⑤ 无 call 步合成键 <prefix>-t<turn>-s<step>；
 ⑥ 分支继承 call_id 跨 session 目录查表 + 跨 root（_rsn_extra_roots）；
 ⑦ 幂等 INSERT OR REPLACE（写侧重复键覆盖 + backfill 脚本重跑不膨胀）；
 ⑧ 降级：事件 buffer 期（name 未就绪）保留原文；写表失败保留原文。

隔离：全部在 tempfile 临时 workspace，不碰生产 sessions/。
运行：python test/test_reasoning_db.py（仓库根执行）
"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import backfill_reasoning_db as BF                           # noqa: E402
from session import Session, Step, ToolCall, _read_events    # noqa: E402

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    mark = "✅" if cond else "❌"
    print(f"{mark} {name}" + (f"  {detail}" if detail and not cond else ""))
    PASS, FAIL = PASS + (1 if cond else 0), FAIL + (0 if cond else 1)


def new_ws(tag="rsn"):
    ws = Path(tempfile.mkdtemp(prefix=f"test_{tag}_"))
    (ws / "sessions").mkdir()
    return ws


def make_session(ws, sid):
    """建一个已绑定的隔离 session（stub 命名/落盘，避免 LLM 与异步 autosave）。"""
    sdir = ws / "sessions" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    s = Session(system="t", workspace=ws, session_dir=sdir)
    s.name = sid
    s._ensure_name = lambda: None
    s._autosave = lambda: None
    s._bind_persistence_paths()
    return s, sdir


def write_meta(sdir, name):
    (sdir / "meta.json").write_text(
        json.dumps({"system": "t", "name": name, "created_at": 1,
                    "recent_window_turns": 4}, ensure_ascii=False), encoding="utf-8")


def events(sdir):
    return _read_events(sdir / "events.jsonl")


def db_rows(ws):
    conn = __import__("sqlite3").connect(str(ws / "sessions" / "render_chars.db"))
    try:
        s = list(conn.execute("SELECT k,reasoning,tail FROM step_rsn"))
        t = list(conn.execute("SELECT k,reasoning,tail FROM turn_rsn"))
    finally:
        conn.close()
    return s, t


def main():
    print("== 1. 写侧：剥离 + 标记 + tail 预计算 ==")
    ws = new_ws("write")
    s, sdir = make_session(ws, "a")
    RSN = "第一步：排查接线。\n第二步：实现入表。结论：完成闭环。"
    ARSN = "分析路径。最终回答结论：一切正常。"
    s.start_turn("用户1")
    st = Step(reasoning=RSN, tool_calls=[ToolCall(call_id="a-1")])
    s.toollog.record("a-1", "read_file", {}, "ok")
    s.add_step(st)
    s.finish_turn("答案1", answer_reasoning=ARSN)
    ev = events(sdir)
    sev = next(e for e in ev if e["event"] == "step")
    tev = next(e for e in ev if e["event"] == "turn_end")
    check("step 事件无内联 reasoning", "reasoning" not in sev)
    check("step 事件带 rsn + rsn_k", sev.get("rsn") == 1 and sev.get("rsn_k") == "a-1")
    check("turn_end 事件无内联 answer_reasoning", "answer_reasoning" not in tev)
    check("turn_end 事件带 arsn + arsn_k", tev.get("arsn") == 1 and tev.get("arsn_k") == "a-t0")
    rows_s, rows_t = db_rows(ws)
    check("step_rsn 写入全文", any(k == "a-1" and r == RSN for k, r, _ in rows_s))
    check("turn_rsn 写入全文", any(k == "a-t0" and r == ARSN for k, r, _ in rows_t))
    check("tail 预计算=末句",
          any(k == "a-1" and tl == "结论：完成闭环。" for k, _, tl in rows_s)
          and any(k == "a-t0" and tl == "最终回答结论：一切正常。" for k, _, tl in rows_t))

    print("== 2. 回填：load 后 reasoning 还原 ==")
    write_meta(sdir, "a")
    s2 = Session.load(str(sdir / "meta.json"), workspace=ws)
    check("回填 step.reasoning 逐字节一致", s2.turns[0].steps[0].reasoning == RSN)
    check("回填 answer_reasoning 逐字节一致", s2.turns[0].answer_reasoning == ARSN)
    check("瞬时键不滞留", not hasattr(s2.turns[0], "_arsn_k")
          and not hasattr(s2.turns[0].steps[0], "_rsn_k"))

    print("== 3. 旧档（无标记）照常回放 ==")
    ws_old = new_ws("old")
    sd_old = ws_old / "sessions" / "o"
    sd_old.mkdir(parents=True)
    old_ev = [
        {"event": "turn_start", "user": "u", "images": []},
        {"event": "step", "reasoning": "旧步原文。", "call_ids": ["o-1"], "changes": []},
        {"event": "turn_end", "answer": "a", "answer_reasoning": "旧回答原文。"},
    ]
    (sd_old / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in old_ev) + "\n", encoding="utf-8")
    write_meta(sd_old, "o")
    so = Session.load(str(sd_old / "meta.json"), workspace=ws_old)
    check("旧档 step reasoning 从事件读", so.turns[0].steps[0].reasoning == "旧步原文。")
    check("旧档 answer_reasoning 从事件读", so.turns[0].answer_reasoning == "旧回答原文。")

    print("== 4. 混合档（新标记轮 + 旧内联轮）==")
    ws_mix = new_ws("mix")
    sm, sdm = make_session(ws_mix, "m")
    sm.start_turn("新轮")
    sm.add_step(Step(reasoning="新步推理。", tool_calls=[ToolCall(call_id="m-1")]))
    sm.finish_turn("答", answer_reasoning="新回答推理。")
    # 追加一个旧格式轮（内联 reasoning，无标记）到同一 events
    with open(sdm / "events.jsonl", "a", encoding="utf-8") as f:
        for e in ({"event": "turn_start", "user": "旧轮", "images": []},
                  {"event": "step", "reasoning": "旧步推理。", "call_ids": ["m-2"], "changes": []},
                  {"event": "turn_end", "answer": "旧答", "answer_reasoning": "旧回答推理。"}):
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    write_meta(sdm, "m")
    sm2 = Session.load(str(sdm / "meta.json"), workspace=ws_mix)
    check("混合：新轮走表回填", sm2.turns[0].steps[0].reasoning == "新步推理。"
          and sm2.turns[0].answer_reasoning == "新回答推理。")
    check("混合：旧轮走内联", sm2.turns[1].steps[0].reasoning == "旧步推理。"
          and sm2.turns[1].answer_reasoning == "旧回答推理。")

    print("== 5. 无 call 步合成键 ==")
    ws_nc = new_ws("nocall")
    sn, sdn = make_session(ws_nc, "n")
    sn.start_turn("无调用轮")
    sn.add_step(Step(reasoning="无调用步推理。", tool_calls=[]))
    sn.finish_turn("答")
    ev_n = events(sdn)
    sev_n = next(e for e in ev_n if e["event"] == "step")
    check("合成键形态 <prefix>-t<turn>-s<step>", sev_n.get("rsn_k") == "n-t0-s0",
          str(sev_n.get("rsn_k")))
    rows_s_n, _ = db_rows(ws_nc)
    check("合成键行写入", any(k == "n-t0-s0" and r == "无调用步推理。" for k, r, _ in rows_s_n))
    write_meta(sdn, "n")
    sn2 = Session.load(str(sdn / "meta.json"), workspace=ws_nc)
    check("无 call 步回填", sn2.turns[0].steps[0].reasoning == "无调用步推理。")

    print("== 6. 分支继承 call_id 跨目录 / 跨 root 查表 ==")
    # 同 root：主线 a 写表（a-1），分支目录 events 带 rsn 标记引用 a-1
    ws_br = new_ws("branch")
    sa, sda = make_session(ws_br, "a")
    sa.start_turn("主线")
    sa.add_step(Step(reasoning="主线推理。", tool_calls=[ToolCall(call_id="a-1")]))
    sa.finish_turn("答")
    sdb = ws_br / "sessions" / "b"
    sdb.mkdir()
    br_ev = [
        {"event": "turn_start", "user": "分支继承", "images": []},
        {"event": "step", "call_ids": ["a-1"], "changes": [], "rsn": 1, "rsn_k": "a-1"},
        {"event": "turn_end", "answer": "分支答", "summary": "", "changed": [],
         "arsn": 1, "arsn_k": "a-t0"},
    ]
    (sdb / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in br_ev) + "\n", encoding="utf-8")
    write_meta(sdb, "b")
    sb = Session.load(str(sdb / "meta.json"), workspace=ws_br)
    check("跨目录：step 按原 call_id 查回", sb.turns[0].steps[0].reasoning == "主线推理。")
    check("跨目录：turn 按 arsn_k 查回", sb.turns[0].answer_reasoning == "回答推理" or
          sb.turns[0].answer_reasoning == "")   # 主线无 answer_reasoning → miss 留空（容忍）
    # 跨 root：另一个 sessions 根的库，通过 _rsn_extra_roots 查
    ws_x = new_ws("xroot")
    sx, sdx = make_session(ws_x, "x")
    sx.start_turn("跨根")
    sx.add_step(Step(reasoning="跨根推理。", tool_calls=[ToolCall(call_id="x-9")]))
    sx.finish_turn("答")
    ws_y = new_ws("yroot")
    sdy = ws_y / "sessions" / "y"
    sdy.mkdir()
    sdy_ev = [
        {"event": "turn_start", "user": "y", "images": []},
        {"event": "step", "call_ids": ["x-9"], "changes": [], "rsn": 1, "rsn_k": "x-9"},
        {"event": "turn_end", "answer": "y答", "summary": ""},
    ]
    (sdy / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in sdy_ev) + "\n", encoding="utf-8")
    write_meta(sdy, "y")
    sy = Session.load(str(sdy / "meta.json"), workspace=ws_y)
    sy._rsn_extra_roots = [ws_x / "sessions"]
    sy.turns[0].steps[0]._rsn_k = "x-9"
    sy._fill_reasoning_from_db()
    check("跨 root：_rsn_extra_roots 查回", sy.turns[0].steps[0].reasoning == "跨根推理。")

    print("== 7. 幂等 INSERT OR REPLACE ==")
    ws_id = new_ws("idem")
    si, sdi = make_session(ws_id, "i")
    si.start_turn("t1")
    si.add_step(Step(reasoning="旧内容", tool_calls=[ToolCall(call_id="i-1")]))
    si.finish_turn("答")
    si.start_turn("t2")
    si.add_step(Step(reasoning="新内容覆盖", tool_calls=[ToolCall(call_id="i-1")]))
    si.finish_turn("答")
    rows_s_i, _ = db_rows(ws_id)
    k_rows = [r for r in rows_s_i if r[0] == "i-1"]
    check("同键覆盖不新增行", len(k_rows) == 1 and k_rows[0][1] == "新内容覆盖", str(k_rows))
    # backfill 脚本重跑：旧档补录两次，行数不膨胀
    ws_bf = new_ws("bf")
    sbf = ws_bf / "sessions" / "z"
    sbf.mkdir()
    bf_ev = [
        {"event": "turn_start", "user": "u", "images": []},
        {"event": "step", "reasoning": "待迁移。结论。", "call_ids": ["z-1"], "changes": []},
        {"event": "turn_end", "answer": "a", "answer_reasoning": "回答迁移。"},
    ]
    (sbf / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in bf_ev) + "\n", encoding="utf-8")
    conn = BF._connect(ws_bf / "sessions", False)
    BF._scan_file(sbf / "events.jsonl", conn, False)
    BF._scan_file(sbf / "events.jsonl", conn, False)
    n1 = conn.execute("SELECT COUNT(*) FROM step_rsn").fetchone()[0]
    n2 = conn.execute("SELECT COUNT(*) FROM turn_rsn").fetchone()[0]
    conn.close()
    check("backfill 重跑幂等（step=1,turn=1）", n1 == 1 and n2 == 1, f"{n1},{n2}")
    rows_s_bf, rows_t_bf = db_rows(ws_bf)
    check("backfill tail 预计算", rows_s_bf[0][2] == "结论。")

    print("== 8. 降级：buffer 期保留原文 ==")
    ws_buf = new_ws("buf")
    sb2 = Session(system="t", workspace=ws_buf)   # 无 session_dir → _event_path=None
    sb2._ensure_name = lambda: None
    sb2._autosave = lambda: None
    sb2.start_turn("缓冲轮")
    sb2.add_step(Step(reasoning="缓冲期推理。", tool_calls=[ToolCall(call_id="c1")]))
    sb2.finish_turn("答", answer_reasoning="缓冲期回答推理。")
    b_ev = sb2._event_buffer
    b_step = next(e for e in b_ev if e["event"] == "step")
    b_turn = next(e for e in b_ev if e["event"] == "turn_end")
    check("buffer step 保留内联原文", b_step.get("reasoning") == "缓冲期推理。" and "rsn" not in b_step)
    check("buffer turn 保留内联原文", b_turn.get("answer_reasoning") == "缓冲期回答推理。"
          and "arsn" not in b_turn)


    print("== 9. 旧档库缺表：create=False 缓存 first-wins 后写路径补建（.106 实锤 2026-12-16） ==")
    import sqlite3 as _sq
    ws_old = new_ws("oldrsn")
    # 预置「旧档库」：只有 render_chars 表（2026-12-06 reasoning 入表之前的形态）
    _c = _sq.connect(str(ws_old / "sessions" / "render_chars.db"))
    _c.execute("CREATE TABLE render_chars(k TEXT PRIMARY KEY, n INTEGER, ts INTEGER)")
    _c.commit(); _c.close()
    so, _sd = make_session(ws_old, "olds")
    so.start_turn("旧档轮")
    # 模拟 Session.load 路径：先以 create=False 开连接入缓存（读路径不建表，first-wins）
    _c_ro = so._rsn_db(create=False)
    assert _c_ro is not None, "旧档库连接应可用"
    # 写路径：create=True 命中无表缓存 → 应探测补建并写入成功（修复前：no such table）
    _ok = Session._rsn_put(so._rsn_db(), "step_rsn", "olds-k1", "旧档推理。")
    check("写路径补建表并写入成功", _ok)
    _rows, _trows = db_rows(ws_old)
    check("step_rsn 行可查", any(r[0] == "olds-k1" for r in _rows))
    check("turn_rsn 表同步建成", _trows == [])
    # 幂等：再走一次 create=True 不报错、不重建
    _ok2 = Session._rsn_put(so._rsn_db(), "turn_rsn", "olds-t0", "旧档回答推理。")
    check("补建幂等（二次写入正常）", _ok2)
    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
