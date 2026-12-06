#!/usr/bin/env python
"""migrate_toollog_db.py —— 共享 toollog.jsonl 迁移入 render_chars.db（用户裁定 2026-12-06）。

背景：repo 共享 toollog.jsonl（生产 102MB / 3 万行）冷态整表读 ≈ 47s，是 restart 后首个
session load 的最大单项。toollog 入 SQLite 后读侧走表（秒级），jsonl 继续 append（dashboard
回填 / 人类可读存档 / 迁移失败回退兜底都靠它）。

流程（幂等）：
  ① 查 tl_meta 'done'（已迁移 → 直接退出）
  ② 备份 toollog.jsonl → toollog.jsonl.bak（覆盖式；done 之后不再迁移，只备一次）
  ③ 分批（2000 行/批）INSERT OR REPLACE 进 toollog 表，坏行跳过计数
  ④ 写 tl_meta done → 下次启动 session 即直接从表恢复
  任何异常都不写标记——下次启动仍走 jsonl 现状路径（零风险回退）。

运行时自动触发：session.load 时对 >5MB 且未迁移的 jsonl 起后台 daemon 线程跑同一函数
（见 src/toollog.py: start_background_migration）。本脚本用于手动/运维场景（含 --dry-run 预检）。

用法：
    python tools/migrate_toollog_db.py <sessions_root> [--dry-run]
        <sessions_root>  repo 的 sessions/ 目录（含 toollog.jsonl + render_chars.db）
        --dry-run        只统计不落盘（不备份、不写表、不写标记）

    例：python tools/migrate_toollog_db.py E:/.agt/repos/D--AI_Usings-Agt/sessions
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import toollog as TL                                   # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="toollog.jsonl → render_chars.db 的 toollog 表（幂等）")
    ap.add_argument("sessions_root", help="repo 的 sessions/ 目录")
    ap.add_argument("--dry-run", action="store_true", help="只统计不落盘（不备份/不写表）")
    args = ap.parse_args()

    root = Path(args.sessions_root).resolve()
    if not root.is_dir():
        print(f"❌ sessions 根目录不存在：{root}")
        return 1
    jp = root / "toollog.jsonl"
    if not jp.exists():
        print(f"⚠️ 无 toollog.jsonl（{jp}）—— 无事可做")
        return 0
    size_mb = jp.stat().st_size / 1048576
    print(f"══ toollog 入表 ══  root={root}  jsonl={size_mb:.1f}MB  dry_run={args.dry_run}")

    r = TL.migrate_toollog_to_db(root, jp, dry_run=args.dry_run)
    st = r.get("status")
    if st == "already":
        print("✅ 已迁移过（tl_meta done）—— 无需重复迁移；本进程读侧直接走表")
        return 0
    if st == "no-file":
        print("⚠️ 无 toollog.jsonl —— 无事可做")
        return 0
    if st == "dry-run":
        print(f"── dry-run：可迁移 {r.get('rows')} 行，坏行 {r.get('bad')}，"
              f"耗时 {r.get('seconds')}s（未落盘）")
        return 0
    if st == "done":
        print(f"✅ 迁移完成：{r.get('rows')} 行，坏行 {r.get('bad')}，耗时 {r.get('seconds')}s"
              f"\n   备份：{r.get('backup')}\n   标记：tl_meta done（下次启动 session 直接读表）")
        return 0
    print(f"❌ 迁移未完成：{r.get('error')}（未写标记——下次启动仍走 jsonl，可重试）")
    return 1


if __name__ == "__main__":
    sys.exit(main())