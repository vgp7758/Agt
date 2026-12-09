#!/usr/bin/env python3
"""test_lazy_memory.py —— reasoning/toollog 惰性查表（内存治理 2026-12-07）专项回归。

覆盖：
 ① reasoning 分段回填：最近 recent_window_turns 轮全文（无标记、键清除），更早轮只填
    预计算 tail + _rsn_lazy 标记（键滞留供展开）；
 ② 投影一致性：惰性对象经 _hist_reasoning 原样返回 tail（不二次压缩误空）；tail ==
    condense_to_last_sentence(全文)（与旧口径逐字节一致）；
 ③ recall 展开一致：contains_reasoning=True 时按需查表展开全文（write_back 后标记/键清除，
    再投影仍 condense→tail 逐字节不变）；write_back=False 本地展开不动对象；miss 兜底；
 ④ toollog 惰性：preload_ids 只预载引用集；get/view miss → db 主键查 → LRU（容量逐出、
    再查仍命中）；counter 全表 call_id 扫描恢复（next_id 不撞号）；record 双写不变；
    真缺失 id → 占位；
 ⑤ 降级：旧档无表（rsn 标记但 db 无表）→ 留空不炸；tail 空行 → 现算末句兜底；
    jsonl 模式（未迁移）preload_ids 不影响整表读入。

隔离：全部 tempfile 临时 workspace，不碰生产 sessions/。
运行：python test/test_lazy_memory.py（仓库根执行）
"""
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import toollog as tl_mod                                          # noqa: E402
from llm_client import condense_to_last_sentence                  # noqa: E402
from session import (Session, Step, ToolCall, _recent_call_ids)   # noqa: E402
from toollog import ToolLog, close_db_handles, migrate_toollog_to_db  # noqa: E402

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    mark = "✅" if cond else "❌"
    print(f"{mark} {name}" + (f"  {detail}" if detail and not cond else ""))
    PASS, FAIL = PASS + (1 if cond else 0), FAIL + (0 if cond else 1)


def new_ws(tag="lazy"):
    ws = Path(tempfile.mkdtemp(prefix=f"test_{tag}_"))
    (ws / "sessions").mkdir()
    return ws


def write_meta(sdir, name, rw=4):
    (sdir / "meta.json").write_text(
        json.dumps({"system": "t", "name": name, "created_at": 1,
                    "recent_window_turns": rw}, ensure_ascii=False), encoding="utf-8")


def reset_stores():
    """清进程级共享状态（store 表 + db 连接缓存），模拟新进程。"""
    tl_mod._STORES.clear()
    close_db_handles()


def main():
    print("== 1. reasoning 分段回填：近期全文 / 历史 tail ==")
    ws = new_ws("rsn")
    N_TURNS = 6            # recent_window=4 → 轮 0,1 历史（tail），轮 4,5 近期（全文）
    sdir = ws / "sessions" / "a"
    sdir.mkdir(parents=True)
    fulls = [f"第{i}轮推理开始。中间过程省略。第{i}轮结论收尾。" for i in range(N_TURNS)]
    tails = [condense_to_last_sentence(x) for x in fulls]
    fulls_a = [f"答推{i}甲。答推{i}末句。" for i in range(N_TURNS)]
    tails_a = [condense_to_last_sentence(x) for x in fulls_a]
    # 直接造事件流（rsn 标记）+ 预写表（tail 预计算同 _rsn_put 口径）
    ev = []
    db = sqlite3.connect(str(ws / "sessions" / "render_chars.db"))
    db.execute("CREATE TABLE step_rsn(k TEXT PRIMARY KEY, reasoning TEXT, tail TEXT)")
    db.execute("CREATE TABLE turn_rsn(k TEXT PRIMARY KEY, reasoning TEXT, tail TEXT)")
    for i in range(N_TURNS):
        ev.append({"event": "turn_start", "user": f"用户{i}", "images": []})
        ev.append({"event": "step", "call_ids": [f"a-{i + 1}"], "changes": [],
                   "rsn": 1, "rsn_k": f"a-{i + 1}"})
        db.execute("INSERT INTO step_rsn VALUES (?,?,?)", (f"a-{i + 1}", fulls[i], tails[i]))
        ev.append({"event": "turn_end", "answer": f"答{i}", "summary": "",
                   "arsn": 1, "arsn_k": f"a-t{i}"})
        db.execute("INSERT INTO turn_rsn VALUES (?,?,?)", (f"a-t{i}", fulls_a[i], tails_a[i]))
    (sdir / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in ev) + "\n", encoding="utf-8")
    db.commit()
    db.close()
    write_meta(sdir, "a")
    s = Session.load(str(sdir / "meta.json"), workspace=ws)
    t_old, t_new = s.turns[0], s.turns[N_TURNS - 1]
    check("历史轮 step 只填 tail", t_old.steps[0].reasoning == tails[0],
          repr(t_old.steps[0].reasoning))
    check("历史轮 step 带 _rsn_lazy + 键滞留",
          getattr(t_old.steps[0], "_rsn_lazy", 0) == 1
          and getattr(t_old.steps[0], "_rsn_k", "") == "a-1")
    check("历史轮 answer_reasoning 只填 tail", t_old.answer_reasoning == tails_a[0])
    check("近期轮 step 全文 + 无标记 + 键清除",
          t_new.steps[0].reasoning == fulls[N_TURNS - 1]
          and not getattr(t_new.steps[0], "_rsn_lazy", 0)
          and not hasattr(t_new.steps[0], "_rsn_k"))
    check("tail == condense(全文)（与旧投影口径逐字节一致）",
          tails[0] == condense_to_last_sentence(fulls[0]))

    print("== 2. 投影点惰性感知 ==")
    st0 = t_old.steps[0]
    check("_hist_reasoning(惰性对象) 原样返回 tail（不二次压缩误空）",
          s._hist_reasoning(st0.reasoning, obj=st0) == tails[0],
          repr(s._hist_reasoning(st0.reasoning, obj=st0)))
    check("_hist_reasoning(无 obj) 旧口径不变（全文→末句）",
          s._hist_reasoning(fulls[0]) == tails[0])
    check("_hist_reasoning(近期轮全文对象) 照常压缩",
          s._hist_reasoning(t_new.steps[0].reasoning, obj=t_new.steps[0])
          == tails[N_TURNS - 1])
    check("惰性对象 rcap 不适用（原样 tail）",
          s._hist_reasoning(st0.reasoning, rcap=1, obj=st0) == tails[0])

    print("== 3. recall 按需展开（write_back）==")
    out = s.recall("", contains_reasoning=True, tools="brief", turn=1)
    check("recall 展开全文（step）", fulls[0] in out, out[-200:])
    check("recall 展开全文（answer）", fulls_a[0] in out)
    check("展开后回填对象 + 清标记/键",
          st0.reasoning == fulls[0] and not getattr(st0, "_rsn_lazy", 0)
          and not hasattr(st0, "_rsn_k"))
    check("展开后再投影仍 condense→tail（逐字节不变）",
          s._hist_reasoning(st0.reasoning, obj=st0) == tails[0])
    st1 = s.turns[1].steps[0]
    v = s._rsn_expand("step_rsn", st1, "reasoning", write_back=False)
    check("_rsn_expand(write_back=False) 返回全文且对象不动",
          v == fulls[1] and st1.reasoning == tails[1]
          and getattr(st1, "_rsn_lazy", 0) == 1)
    st1._rsn_k = "no-such-key"
    check("展开 miss → 返回 tail 兜底",
          s._rsn_expand("step_rsn", st1, "reasoning", write_back=False) == tails[1])

    print("== 4. toollog 惰性：预载集 + miss 查表 + LRU + counter ==")
    root = ws / "sessions"
    jp = root / "toollog.jsonl"
    tl = ToolLog(prefix="a")
    tl.bind(root)
    for i in range(1, 11):
        tl.record(f"a-{i}", "read_file", {"path": f"f{i}.txt"}, f"结果{i}" + "x" * 50)
    tl.set_path(jp)
    r = migrate_toollog_to_db(root)
    check("迁移 done", r.get("status") in ("done", "already"), str(r))
    reset_stores()
    tl2 = ToolLog(prefix="a")
    tl2.load_from_jsonl(jp, preload_ids=["a-9", "a-10"])
    st = tl2._store
    check("惰性模式置位 + 只预载引用集", st.lazy and len(st.data) == 2
          and set(st.data) == {"a-9", "a-10"}, str(set(st.data)))
    check("counter 全表扫描恢复（next_id 不撞号）", tl2.next_id() == "a-11",
          tl2.next_id())
    n, args, res = tl2.view("a-1")
    check("view miss → db 查回", n == "read_file" and args == {"path": "f1.txt"}
          and res.startswith("结果1"))
    check("get miss → db 查回并进 LRU", tl2.get("a-1") is not None
          and "a-1" in st.lru)
    check("真缺失 id → 占位", tl2.view("a-999") == ("(详情已失效)", {}, "")
          and tl2.get("a-999") is None)
    _cap0 = tl_mod._TL_LRU_CAP
    try:
        tl_mod._TL_LRU_CAP = 2
        for cid in ("a-2", "a-3", "a-4"):
            tl2.get(cid)
        check("LRU 容量逐出（cap=2 → 只留最新 2）", list(st.lru) == ["a-3", "a-4"],
              str(list(st.lru)))
        check("逐出后再查仍命中 db", tl2.get("a-2") is not None)
    finally:
        tl_mod._TL_LRU_CAP = _cap0
    tl2.record("a-11", "write_file", {}, "新记录")
    check("record 惰性期照常（data 直查）", tl2.get("a-11") is not None
          and "a-11" in st.data)
    check("to_list 合并 data+lru 去重", len({e["call_id"] for e in tl2.to_list()})
          == len(tl2.to_list()))
    reset_stores()

    print("== 5. 降级：旧档无表 / tail 空行 / jsonl 模式 ==")
    ws2 = new_ws("degrade")
    sd2 = ws2 / "sessions" / "q"
    sd2.mkdir(parents=True)
    ev2 = [{"event": "turn_start", "user": "u", "images": []},
           {"event": "step", "call_ids": ["q-1"], "changes": [], "rsn": 1, "rsn_k": "q-1"},
           {"event": "turn_end", "answer": "a", "summary": ""}]
    (sd2 / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in ev2) + "\n", encoding="utf-8")
    write_meta(sd2, "q")
    sq = Session.load(str(sd2 / "meta.json"), workspace=ws2)   # 无 render_chars.db
    check("无表降级：留空不炸", sq.turns[0].steps[0].reasoning == "")
    check("无表降级：_rsn_expand 返回当前值",
          sq._rsn_expand("step_rsn", sq.turns[0].steps[0], "reasoning") == "")
    # tail 空行 → 现算末句兜底 + 惰性标记
    ws3 = new_ws("notail")
    sd3 = ws3 / "sessions" / "w"
    sd3.mkdir(parents=True)
    db3 = sqlite3.connect(str(ws3 / "sessions" / "render_chars.db"))
    db3.execute("CREATE TABLE step_rsn(k TEXT PRIMARY KEY, reasoning TEXT, tail TEXT)")
    db3.execute("CREATE TABLE turn_rsn(k TEXT PRIMARY KEY, reasoning TEXT, tail TEXT)")
    db3.execute("INSERT INTO step_rsn VALUES ('w-1', ?, '')", ("前情。后情。收尾句。",))
    db3.commit()
    db3.close()
    ev3 = [{"event": "turn_start", "user": "u", "images": []},
           {"event": "step", "call_ids": ["w-1"], "changes": [], "rsn": 1, "rsn_k": "w-1"},
           {"event": "turn_end", "answer": "a", "summary": ""}]
    (sd3 / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in ev3) + "\n", encoding="utf-8")
    write_meta(sd3, "w", rw=0)   # rw=0 → 全部轮按历史（tail）口径回填，才能测 tail 空兜底
    sw = Session.load(str(sd3 / "meta.json"), workspace=ws3)
    check("tail 空 → 现算末句兜底 + 标记惰性",
          sw.turns[0].steps[0].reasoning == "收尾句。"
          and getattr(sw.turns[0].steps[0], "_rsn_lazy", 0) == 1)
    # jsonl 模式（未迁移）：preload_ids 不改变整表读入
    ws4 = new_ws("jsonl")
    root4 = ws4 / "sessions"
    jp4 = root4 / "toollog.jsonl"
    tl4 = ToolLog(prefix="j")
    tl4.bind(root4)
    for i in range(1, 6):
        tl4.record(f"j-{i}", "t", {}, f"r{i}")
    tl4.set_path(jp4)
    reset_stores()
    tl5 = ToolLog(prefix="j")
    tl5.load_from_jsonl(jp4, preload_ids=["j-5"])
    check("jsonl 模式：整表读入（惰性仅 db 模式）",
          len(tl5) == 5 and not tl5._store.lazy
          and tl5.view("j-1")[2] == "r1")
    reset_stores()

    print("== 6. _recent_call_ids 助手 ==")
    check("n<=0 → 空列表", _recent_call_ids(s.turns, 0) == [])
    ids = _recent_call_ids(s.turns, 2)
    check("取最近 2 轮引用集", set(ids) == {"a-5", "a-6"}, str(ids))

    print("== 7. 内联惰性化：旧档内联轮 db 命中换 tail / miss 保留 ==")
    ws7 = new_ws("inline")
    sd7 = ws7 / "sessions" / "e"
    sd7.mkdir(parents=True)
    N7 = 6
    inl = [f"轮{i}内联推理一。轮{i}内联推理二。轮{i}收尾句。" for i in range(N7)]
    ev7 = []
    for i in range(N7):
        ev7.append({"event": "turn_start", "user": f"u{i}", "images": []})
        ev7.append({"event": "step", "reasoning": inl[i], "call_ids": [f"e-{i + 1}"],
                    "changes": []})   # 内联原文、无 rsn 标记（剥离改造前的旧档形态）
        ev7.append({"event": "turn_end", "answer": f"a{i}", "summary": ""})
    (sd7 / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in ev7) + "\n", encoding="utf-8")
    db7 = sqlite3.connect(str(ws7 / "sessions" / "render_chars.db"))
    db7.execute("CREATE TABLE step_rsn(k TEXT PRIMARY KEY, reasoning TEXT, tail TEXT)")
    db7.execute("CREATE TABLE turn_rsn(k TEXT PRIMARY KEY, reasoning TEXT, tail TEXT)")
    # 只补录轮 0（backfill 口径：键=首 call_id，tail=condense）；轮 1 不补录 → miss 保留内联
    db7.execute("INSERT INTO step_rsn VALUES (?,?,?)",
                ("e-1", inl[0], condense_to_last_sentence(inl[0])))
    db7.commit()
    db7.close()
    write_meta(sd7, "e")
    s7 = Session.load(str(sd7 / "meta.json"), workspace=ws7)
    st_e0, st_e1 = s7.turns[0].steps[0], s7.turns[1].steps[0]
    check("内联历史轮 db 命中 → tail 替换 + 惰性标记 + 补键",
          st_e0.reasoning == condense_to_last_sentence(inl[0])
          and getattr(st_e0, "_rsn_lazy", 0) == 1
          and getattr(st_e0, "_rsn_k", "") == "e-1")
    check("内联历史轮 db miss → 保留内联原文（无标记无键）",
          st_e1.reasoning == inl[1] and not getattr(st_e1, "_rsn_lazy", 0)
          and not hasattr(st_e1, "_rsn_k"))
    check("内联替换轮可 recall 展开（db 全文）",
          inl[0] in s7.recall("", contains_reasoning=True, tools="brief", turn=1))
    check("展开后投影仍 condense→tail",
          s7._hist_reasoning(st_e0.reasoning, obj=st_e0) == condense_to_last_sentence(inl[0]))
    reset_stores()

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())