#!/usr/bin/env python3
"""test_toollog_db.py —— toollog.jsonl 入表（render_chars.db 的 toollog 表）闭环验证。

用户裁定 2026-12-06：启动 session 后备份 toollog.jsonl → 后台线程迁移进 db → 下次启动若
tl_meta 有 done 标记则直接读 db（跳过 jsonl 全量解析）；jsonl 继续 append（双写）。

覆盖七场景：
  ① 迁移闭环：jsonl(含坏行) → 未迁移走 jsonl → 迁移 → done → 新进程读 db 逐条一致 + 备份 + pos 水位
  ② done 后 record 双写：db + jsonl 都有；新实例读 db 能取到
  ③ counter 恢复不撞号：读 db 后 next_id 延续（多前缀各数各的）
  ④ 未 done 回退 jsonl：无标记 → 现状路径，行为不变（不建标记、不建库文件）
  ⑤ 迁移中并发 record 不丢（含迁移后旧代码进程只写 jsonl 的尾补扫窗口）
  ⑥ 幂等重跑：migrate 两次行数不膨胀；同 call_id 覆盖不新增
  ⑦ db 损坏 / 无权限降级：读侧回退 jsonl、写侧不炸（jsonl 数据不丢）

隔离：全部在 tempfile 临时 workspace，不碰生产 sessions/。
运行：python test/test_toollog_db.py（仓库根执行）
"""
import json
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import logging

import toollog as T                                          # noqa: E402
import migrate_toollog_db as CLI                             # noqa: E402

logging.getLogger("agt.toollog").setLevel(logging.CRITICAL)   # 降级路径的告警预期内，压掉
PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    mark = "✅" if cond else "❌"
    print(f"{mark} {name}" + (f"  {detail}" if detail and not cond else ""))
    PASS, FAIL = PASS + (1 if cond else 0), FAIL + (0 if cond else 1)


def new_root(tag="tl"):
    ws = Path(tempfile.mkdtemp(prefix=f"test_{tag}_"))
    root = ws / "sessions"
    root.mkdir(parents=True)
    return root


def reset_state():
    """模拟进程重启：清 store 缓存 + 关 db 句柄 + 清迁移中集合。"""
    T._STORES.clear()
    T.close_db_handles()
    T._TL_MIGRATING.clear()


def write_jsonl(path: Path, n: int, prefix="a", bad_line=False, start=1):
    with open(path, "a", encoding="utf-8") as f:
        for i in range(start, start + n):
            f.write(json.dumps({"call_id": f"{prefix}-{i}", "name": "read_file",
                                "arguments": {"path": f"f{i}.py", "n": i},
                                "result": "r" * (i % 50), "step": i % 7, "turn": i % 3},
                               ensure_ascii=False) + "\n")
        if bad_line:
            f.write('{"call_id": "a-bad", "name": "x", "arguments": {"q": "\\q"}}\n')


def open_tl(root, prefix="a"):
    """取一个绑定 jsonl 的 ToolLog（= session.load 的调用口径：load 后 set_path）。"""
    jp = root / "toollog.jsonl"
    tl = T.ToolLog(prefix=prefix)
    tl.load_from_jsonl(jp)
    tl.set_path(jp)
    return tl


def db_rows(root):
    conn = sqlite3.connect(str(root / T.TL_DB_NAME))
    try:
        return {r[0]: r for r in conn.execute("SELECT call_id,name,arguments,result,step,turn FROM toollog")}
    finally:
        conn.close()


def db_meta(root):
    conn = sqlite3.connect(str(root / T.TL_DB_NAME))
    try:
        return dict(conn.execute("SELECT k,v FROM tl_meta"))
    finally:
        conn.close()


def main():
    print("== 1. 迁移闭环（jsonl → db，逐条一致 + 备份 + 水位）==")
    root = new_root("loop")
    jp = root / "toollog.jsonl"
    write_jsonl(jp, 120, bad_line=True)
    tl = open_tl(root)
    check("未迁移：走 jsonl 现状路径", len(tl) == 120 and not tl.db_mode(), f"len={len(tl)}")
    check("未迁移：不建 done 标记/不建库文件", not (root / T.TL_DB_NAME).exists())
    r = T.migrate_toollog_to_db(root)
    check("迁移 status=done", r["status"] == "done", str(r))
    check("迁移行数=120（坏行跳过计数=1）", r["rows"] == 120 and r["bad"] == 1, str(r))
    bak = root / "toollog.jsonl.bak"
    check("已备份 toollog.jsonl.bak（内容=原文件）",
          bak.exists() and bak.stat().st_size == jp.stat().st_size)
    check("tl_meta 有 done + pos 水位", "done" in db_meta(root) and "pos" in db_meta(root))
    reset_state()                                   # 模拟重启
    tl2 = open_tl(root)
    ok = True
    for i in range(1, 121):
        e = tl2.get(f"a-{i}")
        if not e or e["arguments"] != {"path": f"f{i}.py", "n": i} \
                or e["result"] != "r" * (i % 50) or e["step"] != i % 7 or e["turn"] != i % 3:
            ok = False
            check(f"逐条一致失败于 a-{i}", False, str(e))
            break
    check("db 读：120 条逐条一致（arguments/result/step/turn）", ok and len(tl2) == 120, f"len={len(tl2)}")
    check("db 读：坏行不在（jsonl 侧同样被跳过）", tl2.get("a-bad") is None)
    check("db 模式已生效", tl2.db_mode() is True)
    check("同名 name 还原", (tl2.get("a-1") or {}).get("name") == "read_file")

    print("== 2. done 后 record 双写（db + jsonl）==")
    tl2.record("a-500", "write_file", {"path": "new.py"}, "written", step=1, turn=2)
    rows = db_rows(root)
    check("db 有 a-500", "a-500" in rows)
    check("jsonl 有 a-500 行", '"a-500"' in jp.read_text(encoding="utf-8"))
    check("双写内容一致", rows["a-500"][2] == json.dumps({"path": "new.py"}, ensure_ascii=False))
    reset_state()
    tl3 = open_tl(root)
    e = tl3.get("a-500")
    check("重启后从 db 读回新记录", bool(e) and e["result"] == "written" and e["step"] == 1)
    check("db 路径 = 红线接口 _path 不变", tl3._path == jp)

    print("== 3. counter 恢复不撞号（next_id 延续）==")
    nid = tl3.next_id()
    check("a 前缀 next_id=a-501（不撞 a-500）", nid == "a-501", nid)
    tl3.record(nid, "x", {}, "ok")
    check("同前缀再取 =a-502", tl3.next_id() == "a-502")
    # 多前缀：b 前缀独立计数（共享 store 里 a 的记录不顶 b）
    tlb = T.ToolLog(prefix="b")
    tlb.load_from_jsonl(jp)
    tlb.set_path(jp)
    check("b 前缀 next_id=b-1（不顶 a 的号）", tlb.next_id() == "b-1", tlb.next_id())

    print("== 4. 未 done 回退 jsonl 现状路径 ==")
    root4 = new_root("fallback")
    jp4 = root4 / "toollog.jsonl"
    write_jsonl(jp4, 30, prefix="c")
    tl4 = open_tl(root4, prefix="c")
    check("无标记：len=30（jsonl 全量读）", len(tl4) == 30)
    check("无标记：db_mode False + 不建 done", tl4.db_mode() is False
          and not (root4 / T.TL_DB_NAME).exists())
    tl4.record("c-77", "y", {}, "z")
    check("无标记：record 不写表（无库文件）/ jsonl 照写",
          not (root4 / T.TL_DB_NAME).exists()
          and '"c-77"' in jp4.read_text(encoding="utf-8"))
    # 小文件不触发后台迁移（阈值 5MB）
    check("小文件不起后台迁移线程", T.start_background_migration(root4, jp4) is False)
    check("无标记时 next_id 延续（record 不顶 counter，沿用旧语义）",
          tl4.next_id() == "c-31", tl4.next_id())

    print("== 5. 迁移中并发 record 不丢（含旧代码进程尾补扫窗口）==")
    root5 = new_root("race")
    jp5 = root5 / "toollog.jsonl"
    write_jsonl(jp5, 3000, prefix="d")
    tl5 = open_tl(root5, prefix="d")                       # 触发前先按现状读入（模拟运行中）
    assert len(tl5) == 3000
    done_flag = {}

    def _migrate():
        done_flag["r"] = T.migrate_toollog_to_db(root5, jp5)

    th = threading.Thread(target=_migrate)
    th.start()
    # 迁移进行中并发 record（双写切换瞬间的窗口）
    for i in range(3001, 3201):
        tl5.record(f"d-{i}", "race_tool", {"i": i}, "ok")
        if i % 50 == 0:
            time.sleep(0.001)
    th.join()
    check("并发迁移完成", done_flag.get("r", {}).get("status") == "done", str(done_flag.get("r")))
    # 模拟「迁移后旧代码进程只写 jsonl」：直接 append 不进表
    write_jsonl(jp5, 100, prefix="d", start=3201)
    reset_state()
    tl5b = open_tl(root5, prefix="d")
    missing = [f"d-{i}" for i in range(1, 3301) if tl5b.get(f"d-{i}") is None]
    check("重启后 3300 条全在（迁移 + 双写 + 尾补扫无丢）", not missing,
          f"缺 {len(missing)} 条，如 {missing[:5]}")
    check("尾补扫后新 pos 前移到 EOF",
          int(db_meta(root5).get("pos", 0)) == jp5.stat().st_size,
          f"pos={db_meta(root5).get('pos')} size={jp5.stat().st_size}")
    check("尾补扫内容进表（d-3201 可查）", "d-3201" in db_rows(root5))
    check("并发前缀 counter 未撞号", tl5b.next_id() == "d-3301", tl5b.next_id())

    print("== 6. 幂等重跑（迁移/记录）==")
    r2 = T.migrate_toollog_to_db(root5, jp5)
    check("二次迁移 status=already", r2["status"] == "already", str(r2))
    n1 = len(db_rows(root5))
    T.migrate_toollog_to_db(root5, jp5)
    check("重跑行数不膨胀", len(db_rows(root5)) == n1, f"{n1} → {len(db_rows(root5))}")
    tl5b.record("d-1", "overwrite", {"v": 2}, "new", step=9, turn=9)
    rows = db_rows(root5)
    check("同 call_id 覆盖不新增行", len(rows) == n1 and rows["d-1"][1] == "overwrite",
          f"{len(rows)} vs {n1}")
    reset_state()
    tl5c = open_tl(root5, prefix="d")
    check("覆盖值重启后生效（INSERT OR REPLACE）",
          (tl5c.get("d-1") or {}).get("name") == "overwrite")

    print("== 7. db 损坏 / 不可用降级 jsonl ==")
    root7 = new_root("corrupt")
    jp7 = root7 / "toollog.jsonl"
    write_jsonl(jp7, 40, prefix="e")
    rt = T.migrate_toollog_to_db(root7, jp7)
    check("正常迁移完成（前置）", rt["status"] == "done")
    reset_state()
    (root7 / T.TL_DB_NAME).write_bytes(b"not a sqlite db" * 1000)   # 损坏库
    tl7 = open_tl(root7, prefix="e")
    check("db 损坏 → 回退 jsonl（40 条全在）", len(tl7) == 40, f"len={len(tl7)}")
    check("db 损坏 → db_mode False（本 store 生命周期降级）", tl7.db_mode() is False)
    tl7.record("e-99", "z", {}, "ok")
    check("db 损坏 → record 不炸、jsonl 照写",
          '"e-99"' in jp7.read_text(encoding="utf-8") and tl7.get("e-99") is not None)
    check("db 损坏 → next_id 仍延续", tl7.next_id() == "e-41", tl7.next_id())
    # 无权限（模拟：把库路径换成目录 → sqlite 打不开）
    root7b = new_root("noperm")
    (root7b / T.TL_DB_NAME).mkdir()
    jp7b = root7b / "toollog.jsonl"
    write_jsonl(jp7b, 10, prefix="f")
    reset_state()
    r7b = T.migrate_toollog_to_db(root7b, jp7b)
    check("库路径不可用 → 迁移 failed 且不写标记", r7b["status"] == "failed", str(r7b))
    tl7b = open_tl(root7b, prefix="f")
    check("库路径不可用 → 读侧仍走 jsonl（10 条）", len(tl7b) == 10)

    print("== 8. CLI（幂等 / dry-run）==")
    import subprocess
    root8 = new_root("cli")
    jp8 = root8 / "toollog.jsonl"
    write_jsonl(jp8, 25, prefix="g")
    p = subprocess.run([sys.executable, str(ROOT / "tools" / "migrate_toollog_db.py"),
                        str(root8), "--dry-run"], capture_output=True, text=True, encoding="utf-8")
    check("CLI --dry-run 统计不落盘", p.returncode == 0 and "dry-run" in p.stdout
          and not (root8 / T.TL_DB_NAME).exists(), p.stdout.strip()[:200])
    p = subprocess.run([sys.executable, str(ROOT / "tools" / "migrate_toollog_db.py"), str(root8)],
                       capture_output=True, text=True, encoding="utf-8")
    check("CLI 实跑完成", p.returncode == 0 and "迁移完成" in p.stdout, p.stdout.strip()[:300])
    p = subprocess.run([sys.executable, str(ROOT / "tools" / "migrate_toollog_db.py"), str(root8)],
                       capture_output=True, text=True, encoding="utf-8")
    check("CLI 重跑幂等（已迁移过）", p.returncode == 0 and "已迁移过" in p.stdout,
          p.stdout.strip()[:200])

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())