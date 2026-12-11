"""wiki-viewer —— 插件后端：为独立 wiki 阅读页提供「目录树 + 单页 Markdown」两条只读路由。

- POST /api/wiki/tree              → {groups:[{key,label,pages:[{path,title,dir}]}], total, roots}
- POST /api/wiki/page              → {path,title,text,ok}  body: {path:"architecture/overview.md"}

只读契约：路径一律相对 .agent/wiki 根，resolve 后必须仍在 wiki 目录内（防 ../ 穿越）；
仅 .md/.markdown；单页上限 2MB（wiki 最大 home.md ~45KB，留足余量防误读二进制）。
工作区取 plugins._RT.workspace（与 feedback 插件同款取法），CLI/测试回退 Path.cwd()。
"""
from fastapi import Request
from pathlib import Path

_MAX_BYTES = 2 * 1024 * 1024
_GROUPS = [
    ("home", "速览", [""]),
    ("architecture", "架构", ["architecture"]),
    ("features", "功能", ["features"]),
    ("guides", "指南", ["guides"]),
    ("releases", "发布记录", ["releases"]),
]


def _workspace() -> Path:
    import sys
    mod = sys.modules.get("plugins")
    rt = getattr(mod, "_RT", None)
    ws = getattr(rt, "workspace", None)
    return Path(ws).resolve() if ws else Path.cwd().resolve()


def _wiki_root() -> Path:
    return _workspace() / ".agent" / "wiki"


def _title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("# "):
            return line[2:].strip()[:120]
    return fallback


def _resolve(path: str) -> Path:
    """相对 wiki 根解析，越界/非 md/不存在 → ValueError。"""
    base = _wiki_root().resolve()
    raw = (path or "").strip().replace("\\", "/").lstrip("/")
    if not raw:
        raw = "home.md"
    target = (base / raw).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise ValueError("拒绝访问 wiki 外的路径")
    if target.suffix.lower() not in {".md", ".markdown"}:
        raise ValueError("仅支持 Markdown 页面")
    if not target.is_file():
        raise ValueError(f"页面不存在: {raw}")
    if target.stat().st_size > _MAX_BYTES:
        raise ValueError("页面超过 2MB 上限")
    return target


def _natkey(s: str):
    """自然排序键：v0.35.2 排在 v0.35.11 之前（发布记录按版本号而非字典序）。"""
    import re as _re
    return tuple(int(x) if x.isdigit() else x.lower() for x in _re.split(r"(\d+)", s))


async def _tree(request: 'Request'):
    base = _wiki_root()
    files = sorted(base.rglob("*.md"), key=lambda p: _natkey(p.relative_to(base).as_posix())) if base.is_dir() else []
    by_dir = {}
    for p in files:
        rel = p.relative_to(base).as_posix()
        d = str(Path(rel).parent).replace("\\", "/")
        d = "" if d == "." else d
        by_dir.setdefault(d, []).append(rel)
    groups = []
    for key, label, dirs in _GROUPS:
        pages = []
        for d in dirs:
            for rel in by_dir.get(d, []):
                try:
                    title = _title((base / rel).read_text(encoding="utf-8", errors="ignore"), Path(rel).name)
                except OSError:
                    title = Path(rel).name
                pages.append({"path": rel, "title": title, "dir": d or "wiki"})
        groups.append({"key": key, "label": label, "pages": pages})
    known = {d for d in by_dir if d not in {x for _, _, ds in _GROUPS for x in ds}}
    if known:
        pages = []
        for d in sorted(known):
            for rel in by_dir.get(d, []):
                pages.append({"path": rel, "title": Path(rel).name, "dir": d})
        groups.append({"key": "other", "label": "其它", "pages": pages})
    return 200, {"ok": True, "groups": groups, "total": len(files)}


async def _page(request: 'Request'):
    try:
        body = await request.json()
    except Exception:
        body = {}
    path = str((body or {}).get("path") or "home.md")
    try:
        p = _resolve(path)
        text = p.read_text(encoding="utf-8", errors="replace")
        rel = p.relative_to(_wiki_root().resolve()).as_posix()
        return 200, {"ok": True, "path": rel, "title": _title(text, Path(rel).name), "text": text}
    except (ValueError, OSError) as e:
        return 200, {"ok": False, "error": f"{type(e).__name__}: {e}"}


def setup(api):
    api.register_route("POST", "/api/wiki/tree", _tree)
    api.register_route("POST", "/api/wiki/page", _page)
    api.log("wiki-viewer 已装配（路由2：tree/page，只读）")
