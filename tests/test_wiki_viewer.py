# -*- coding: utf-8 -*-
"""L3 单测：wiki-viewer 插件（目录树 + 单页读取 + 路径越界拒绝）+ wiki 业务链接清零。

脚本式（sys.exit）——本项目 pytest 收集会 INTERNALERROR，直接 python tests/xxx.py 跑。
"""
import asyncio
import pathlib as _pl
import sys

sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "src"))

import plugins as P

ok = fail = 0


def chk(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✅ {name}")
    else:
        fail += 1
        print(f"  ❌ {name}  {extra}")


class FakeReq:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


ws = _pl.Path(__file__).resolve().parents[1]
P.load_plugins(agent=None, workspace=ws)
chk("wiki-viewer 插件已装配", "wiki-viewer" in P._RT.loaded)
routes = {r["path"]: r["fn"] for r in P._RT.routes if r["plugin"] == "wiki-viewer"}
chk("两条只读路由注册", set(routes) == {"/api/wiki/tree", "/api/wiki/page"}, str(set(routes)))

tree = asyncio.run(routes["/api/wiki/tree"](FakeReq({})))
groups = {g["key"]: g for g in tree[1]["groups"]}
chk("目录树五分组齐全", all(k in groups for k in ("home", "architecture", "features", "guides", "releases")))
chk("目录树统计与磁盘一致", tree[1]["total"] == len(list((ws / ".agent/wiki").rglob("*.md"))))
chk("home 页在速览分组", any(p["path"] == "home.md" for p in groups["home"]["pages"]))

page = asyncio.run(routes["/api/wiki/page"](FakeReq({"path": "features/i18n.md"})))
chk("单页读取成功", page[1].get("ok") and len(page[1].get("text", "")) > 100)
chk("路径已归一", page[1].get("path") == "features/i18n.md")

for bad in ("../models.py", "/etc/passwd", "a/../../x.md", "models.py"):
    r = asyncio.run(routes["/api/wiki/page"](FakeReq({"path": bad})))
    chk(f"越界拒绝 {bad}", r[1].get("ok") is False, str(r[1])[:80])

wiki = ws / ".agent/wiki"
biz = {"job-hunt.md", "okx-a2a.md", "scnet.md", "scnet-async-pipeline.md",
       "pv-producer.md", "android-termux.md"}
dangling = []
for f in wiki.rglob("*.md"):
    text = f.read_text(encoding="utf-8", errors="ignore")
    for b in biz:
        if f"](" in text and ("/" + b) in text:
            dangling.append(f"{f.relative_to(wiki)} -> {b}")
chk("wiki 无业务页链接残留", not dangling, "; ".join(dangling[:5]))

html = (ws / "src/static/wiki.html").read_text(encoding="utf-8")
chk("阅读页含目录容器", 'id="tree"' in html and 'id="outline"' in html)
chk("阅读页含 markdown 渲染", "function markdown(" in html and "renderTree" in html)
chk("阅读页含相对链接跳转", "data-page" in html and "function resolvePath" in html)

print(f"\n== 结果: {ok} passed, {fail} failed ==")
sys.exit(1 if fail else 0)
