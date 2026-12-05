#!/usr/bin/env python
"""backfill_reasoning_db.py —— 存量会话 reasoning 迁移入 render_chars.db（用户裁定 2026-12-06）。

背景：新写侧（Session.add_step / finish_turn）已把 step/turn_end 的 reasoning 全文写进
sessions 根/render_chars.db 的 step_rsn / turn_rsn 两表，事件里只留标记（rsn/arsn）+ 键。
存量会话的 events.jsonl 仍是旧格式（reasoning 内联、无标记）——本脚本把它们扫出来补录进表，
**不重写 events.jsonl**（旧档继续双轨：内联原文照常回放，表行备用/供后续压缩）。

幂等：INSERT OR REPLACE（同键重跑覆盖，不重复膨胀）。已有标记（rsn/arsn）的事件跳过——
它们的 reasoning 本就不在事件里，写侧当时已入表。

键口径（与 session.py 写侧一致）：
  · step：首 call_id（全局唯一，分支继承跨目录可查）；无 call 步 = <prefix>-t<turn>-s<step>
  · turn：<prefix>-t<turn_idx>；prefix = _call_prefix_of(会话目录)
  · tail = condense_to_last_sentence(reasoning)（历史轮投影瘦身用，预计算）

用法：
    python tools/backfill_reasoning_db.py <sessions_root> [--dry-run] [--session <id>...]
        <sessions_root>   repo 的 sessions/ 目录（含 render_chars.db + 各会话子目录）
        --dry-run         只统计不落盘
        --session <id>... 只处理指定会话目录名（可多次传；默认全部）

    例：python tools/backfill_reasoning_db.py sessions --session aa
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from llm_client import condense_to_last_sentence          # noqa: E402
from session import _call_prefix_of, _read_events         # noqa: E402


def _connect(root: Path, dry_run: bool):
    """打开（或建）共享库；dry_run 用内存库（同 schema），绝不碰真实文件。"""
    if dry_run:
        conn = sqlite3.connect(":memory:")
    else:
        root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(root / "render_chars.db"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS step_rsn"
                 "(k TEXT PRIMARY KEY, reasoning TEXT, tail TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS turn_rsn"
                 "(k TEXT PRIMARY KEY, reasoning TEXT, tail TEXT)")
    return conn


def _scan_file(ev_path: Path, conn, dry_run: bool) -> dict:
    """扫一个 events.jsonl：把内联 reasoning 补录进表。返回统计。"""
    st = {"steps": 0, "turns": 0, "skip_marked": 0, "no_key": 0, "errors": 0}
    prefix = _call_prefix_of(ev_path.parent)
    events = _read_events(ev_path)
    turn_idx = -1          # 当前 turn 序号（turn_start 递增；restore 回退）
    step_idx = -1          # 当前 turn 内的步序号
    for e in events:
        et = e.get("event")
        if et == "turn_start":
            turn_idx += 1
            step_idx = -1
        elif et == "step":
            step_idx += 1
            r = e.get("reasoning") or ""
            if e.get("rsn") or not r:
                st["skip_marked"] += 1
                continue
            cids = e.get("call_ids") or []
            k = str(cids[0]) if cids else f"{prefix}-t{turn_idx}-s{step_idx}"
            if not cids and not prefix:
                st["no_key"] += 1
                continue
            try:
                conn.execute("INSERT OR REPLACE INTO step_rsn VALUES (?,?,?)",
                             (k, r, condense_to_last_sentence(r)))
                st["steps"] += 1
            except Exception:
                st["errors"] += 1
        elif et == "turn_end":
            r = e.get("answer_reasoning") or ""
            if e.get("arsn") or not r:
                st["skip_marked"] += 1
            elif prefix:
                k = f"{prefix}-t{max(turn_idx, 0)}"
                try:
                    conn.execute("INSERT OR REPLACE INTO turn_rsn VALUES (?,?,?)",
                                 (k, r, condense_to_last_sentence(r)))
                    st["turns"] += 1
                except Exception:
                    st["errors"] += 1
            else:
                st["no_key"] += 1
        elif et == "restore":
            keep = int(e.get("keep") or 0)
            turn_idx = keep - 1
            step_idx = -1
    if not dry_run and (st["steps"] or st["turns"]):
        conn.commit()
    return st


def main() -> int:
    ap = argparse.ArgumentParser(description="存量 events.jsonl 的 reasoning 补录进共享表（幂等，不改 events）")
    ap.add_argument("sessions_root", help="repo 的 sessions/ 目录")
    ap.add_argument("--dry-run", action="store_true", help="只统计不落盘")
    ap.add_argument("--session", action="append", default=[], help="只处理指定会话目录名（可多次）")
    args = ap.parse_args()

    root = Path(args.sessions_root).resolve()
    if not root.is_dir():
        print(f"❌ sessions 根目录不存在：{root}")
        return 1
    files = sorted(root.rglob("events.jsonl"))
    if args.session:
        wanted = set(args.session)
        files = [f for f in files if f.parent.name in wanted]
    print(f"══ reasoning 补录 ══  root={root}  会话文件={len(files)}  dry_run={args.dry_run}")

    conn = _connect(root, args.dry_run)
    tot = {"steps": 0, "turns": 0, "skip_marked": 0, "no_key": 0, "errors": 0}
    try:
        for f in files:
            st = _scan_file(f, conn, args.dry_run)
            for k in tot:
                tot[k] += st[k]
            print(f"  {f.parent.name:<20} step +{st['steps']:<6} turn +{st['turns']:<5}"
                  f"  跳过(已入表/空) {st['skip_marked']:<6}"
                  + (f"  ⚠ no_key={st['no_key']} err={st['errors']}"
                     if st["no_key"] or st["errors"] else ""))
    finally:
        conn.close()
    print(f"── 合计：step +{tot['steps']}  turn +{tot['turns']}  "
          f"跳过 {tot['skip_marked']}  无键 {tot['no_key']}  错误 {tot['errors']}"
          + ("（dry-run 未落盘）" if args.dry_run else ""))
    return 1 if tot["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
