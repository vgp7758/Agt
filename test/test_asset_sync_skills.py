# -*- coding: utf-8 -*-
"""asset_sync 技能类纳管单测（用户实锤 /update-assets 漏管技能，2026-12-27 补）。

覆盖：_seed_dirs 含 skill 类；diff 四态（missing/same/seed_newer/local_modified/unknown）；
apply 安全更新（装缺+更新未改、保护已改）；--force 覆盖后基线刷新进入正常生命周期；
__pycache__/.pyc 排除。全程临时目录假 pkg，零生产污染。"""
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import asset_sync

TMP = Path(tempfile.mkdtemp(prefix="assetskills_"))
PKG = TMP / "pkg"
WS = TMP / "ws"
(PKG / "assets" / "skills" / "demo-skill").mkdir(parents=True)
(WS / ".agent" / "skills").mkdir(parents=True)

SEED_MD = "---\nname: demo-skill\ndescription: d\n---\n\nSOP v2\n"
SEED_SRV = "# server v2\n"

(PKG / "assets" / "skills" / "demo-skill" / "SKILL.md").write_text(SEED_MD, encoding="utf-8")
(PKG / "assets" / "skills" / "demo-skill" / "server.py").write_text(SEED_SRV, encoding="utf-8")
# __pycache__/.pyc 不入播种面
pc = PKG / "assets" / "skills" / "demo-skill" / "__pycache__"
pc.mkdir()
(pc / "server.cpython-313.pyc").write_bytes(b"junk")

fails = []


def ok(name, cond):
    print(("✓" if cond else "✗ FAIL"), name)
    if not cond:
        fails.append(name)


try:
    # ── 1) _seed_dirs 含 skill 类 ──
    dirs = asset_sync._seed_dirs(PKG, WS)
    kinds = {k for k, _, _ in dirs}
    ok("_seed_dirs 含 skill", "skill" in kinds)
    sk_src = next(d for k, d, _ in dirs if k == "skill")
    ok("skill 源目录指向 assets/skills", sk_src.name == "skills")

    # ── 2) missing：本地无技能 → diff 判缺；apply 安装 + 基线 ──
    items, _ = asset_sync.diff_seed_assets(WS, PKG)
    stat = {i["rel"]: i["status"] for i in items if i["kind"] == "skill"}
    ok("missing 判定（SKILL.md/server.py）",
       stat.get("demo-skill/SKILL.md") == "missing" and stat.get("demo-skill/server.py") == "missing")
    ok("__pycache__ 不入播种面", all("__pycache__" not in r for r in stat))
    out = asset_sync.update_seed_assets(apply=True, workspace=WS, pkg_root=PKG)
    ok("apply 安装技能", (WS / ".agent" / "skills" / "demo-skill" / "SKILL.md").exists())
    st = asset_sync._load_state(WS)
    ok("基线键 skill/<名>/<rel>", "skill/demo-skill/SKILL.md" in st)

    # ── 3) same：本地==随包 ──
    items, _ = asset_sync.diff_seed_assets(WS, PKG)
    stat = {i["rel"]: i["status"] for i in items if i["kind"] == "skill"}
    ok("安装后判 same", stat.get("demo-skill/SKILL.md") == "same")

    # ── 4) seed_newer：随包新版 + 本地未改 → apply 自动更新 ──
    v3 = "---\nname: demo-skill\ndescription: d\n---\n\nSOP v3\n"
    (PKG / "assets" / "skills" / "demo-skill" / "SKILL.md").write_text(v3, encoding="utf-8")
    items, _ = asset_sync.diff_seed_assets(WS, PKG)
    stat = {i["rel"]: i["status"] for i in items if i["kind"] == "skill"}
    ok("判 seed_newer", stat.get("demo-skill/SKILL.md") == "seed_newer")
    asset_sync.update_seed_assets(apply=True, workspace=WS, pkg_root=PKG)
    ok("apply 更新到 v3",
       (WS / ".agent" / "skills" / "demo-skill" / "SKILL.md").read_text(encoding="utf-8") == v3)

    # ── 5) local_modified：本地已改 → apply 保护跳过；--force 覆盖 + 基线刷新 ──
    local = (WS / ".agent" / "skills" / "demo-skill" / "SKILL.md")
    local.write_text("用户手改版\n", encoding="utf-8")
    items, _ = asset_sync.diff_seed_assets(WS, PKG)
    stat = {i["rel"]: i["status"] for i in items if i["kind"] == "skill"}
    ok("判 local_modified", stat.get("demo-skill/SKILL.md") == "local_modified")
    asset_sync.update_seed_assets(apply=True, workspace=WS, pkg_root=PKG)
    ok("apply 保护跳过（手改版保留）", local.read_text(encoding="utf-8") == "用户手改版\n")
    asset_sync.update_seed_assets(apply=True, force=True, workspace=WS, pkg_root=PKG)
    ok("force 覆盖回 v3", local.read_text(encoding="utf-8") == v3)
    st = asset_sync._load_state(WS)
    ok("force 后基线刷新（进入正常生命周期）",
       st.get("skill/demo-skill/SKILL.md") == asset_sync._sha(
           PKG / "assets" / "skills" / "demo-skill" / "SKILL.md"))
    items, _ = asset_sync.diff_seed_assets(WS, PKG)
    stat = {i["rel"]: i["status"] for i in items if i["kind"] == "skill"}
    ok("force 后判 same", stat.get("demo-skill/SKILL.md") == "same")

    print(("\n全部 11 项通过 ✅" if not fails else f"\n{len(fails)} 项失败 ✗")
          + "（隔离目录:", TMP, "）")
    sys.exit(1 if fails else 0)
finally:
    shutil.rmtree(TMP, ignore_errors=True)
