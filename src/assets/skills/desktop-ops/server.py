#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""desktop-ops 技能服务（stdin 行协议，2026-10-17 用户提案：键鼠操作全量走 stdin）。

协议：启动 stdout 打能力清单到 ===CAPS_END===；之后每读 stdin 一行命令，
输出结果若干行 + ===DONE=== 结束行。skill_use("desktop-ops", "click --x 500 --y 300")
即调本服务（agent_config.skill_use 写 stdin / 读 ===DONE===）。

坐标规范（两套路径，互斥，归一化优先）：
- 帧像素：(x,y) 与画面帧一致——帧按宽 1280 等比缩放，内部换算真实屏幕坐标
  （k=屏宽/1280，边界钳制）。视觉宿主在画面帧里量坐标用这条。
- 归一化：(nx,ny) 取值 0-1000，x/y 独立比例锚定屏幕全幅
  （kx=屏宽/1000, ky=屏高/1000，边界钳制）。非视觉宿主从代看描述
  （"坐标0-1000归一化"）零换算直点屏幕用它（2026-11-04 用户提案）。
"""
import json
import shlex
import sys
import time
from pathlib import Path

FRAME_W = 1280
NORM_MAX = 1000   # 归一化坐标上限：0-1000 锚定屏幕全幅（代看描述同款刻度）

# 区域放大注册表（用户提案 2026-12-26）：模型在压缩主帧上圈矩形注册 → screen_capture
# 每步从原生截图按矩形裁 1:1 帧随主帧注入 → 区域内操作用裁剪局部坐标（零换算）。
# 落盘共享：stdin 服务（region_add/del + --region 点击）与命令口 screen_capture.py
# 两进程读写同一 JSON；矩形存屏幕物理像素（x2/y2 为右下排他界，与 PIL.crop 一致），
# 两进程启动都须 _dpi_aware() 保证同一坐标空间。
REG_PATH = Path.home() / ".agt" / "desktop_ops_regions.json"
REGION_MAX = 3          # 区域数量上限（每步注入 = 主帧 + N 裁剪，图片 token 成本护栏）
REGION_EDGE_MAX = 1280  # 裁剪长边上限（物理像素）：1:1 保证线——超过视觉 API 2048 边限/
                        # 视觉 token 上限会被静默二次缩放破坏 1:1，超限直接报错让模型缩矩形


def _dpi_aware():
    """Windows DPI 感知（try 链，非 Windows 静默跳过）：统一坐标空间为物理像素。

    不感知时 pyautogui.size()/click 走逻辑像素、截图是物理像素，两套空间错位
    （125%/150% 缩放屏必踩）——区域路径（注册表矩形=物理、裁剪=物理）尤其致命。
    server.py 与 screen_capture.py 两进程启动都必须调用；升级技能后旧服务进程
    须重启对齐（重启后注册表矩形统一物理像素空间）。"""
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)   # per-monitor（Win 8.1+）
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _load_regions() -> dict:
    try:
        data = json.loads(REG_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_regions(regs: dict) -> None:
    REG_PATH.parent.mkdir(parents=True, exist_ok=True)
    REG_PATH.write_text(json.dumps(regs, ensure_ascii=False, indent=1), encoding="utf-8")


def _region_rect(regs: dict, name: str):
    """取区域矩形 (x1, y1, x2, y2)；名字不存在/字段脏数据返回 None。"""
    r = regs.get(name)
    if not isinstance(r, dict):
        return None
    try:
        return (int(r["x1"]), int(r["y1"]), int(r["x2"]), int(r["y2"]))
    except Exception:
        return None


# ---------- 底层操作（平移自 tools/desktop_tools.py，逻辑不变） ----------

def _scale(x, y):
    """帧像素 → 屏幕像素（帧宽 1280 等比缩放，k=屏宽/1280，无独立 y 比例）。"""
    import pyautogui
    sw, sh = pyautogui.size()
    k = sw / FRAME_W
    return (max(0, min(sw - 1, int(x * k))), max(0, min(sh - 1, int(y * k))))


def _scale_norm(nx, ny):
    """归一化坐标(0-1000) → 屏幕像素：x/y 独立比例锚定屏幕全幅，边界钳制。

    与 _scale 的区别：不依赖帧宽 1280 假定——非视觉宿主只拿到代看描述的
    0-1000 归一化坐标，直接按屏幕宽高各自比例换算，零中间换算。
    """
    import pyautogui
    sw, sh = pyautogui.size()
    kx, ky = sw / NORM_MAX, sh / NORM_MAX
    return (max(0, min(sw - 1, int(nx * kx))), max(0, min(sh - 1, int(ny * ky))))


def _click_move_xy(a, cmd):
    """click/move 坐标解析（三套路径互斥：区域裁剪 > 归一化 > 帧像素）。

    返回 (sx, sy, 文案坐标, 标注)；失败返回 (None, None, 缺参文案, "")。
    区域路径（2026-12-26 用户提案）：--region rN + --x --y 为区域裁剪帧的局部像素
    （1:1 原生像素——裁剪帧里量到多少就传多少），服务端只加矩形原点；
    落点越界报错（区域路径仅限区域内操作，区域外目标走主帧两套路径）。"""
    if a.get("region"):                                          # 区域裁剪路径（最优先）
        regs = _load_regions()
        name = str(a["region"])
        rect = _region_rect(regs, name)
        if rect is None:
            return (None, None, f"[未找到区域] {name}（region_add 先注册；regions 查看现有）", "")
        if a.get("x") is None or a.get("y") is None:
            return (None, None,
                    f"[缺必填参数] {cmd} 区域路径需要 --region 与裁剪局部 --x --y 成对给出。{USAGE.get(cmd, '')}",
                    "")
        x, y = int(a["x"]), int(a["y"])
        sx, sy = rect[0] + x, rect[1] + y
        if not (rect[0] <= sx < rect[2] and rect[1] <= sy < rect[3]):
            return (None, None,
                    f"[越界] 裁剪坐标 ({x},{y}) 超出区域 {name} 范围（{rect[2]-rect[0]}x{rect[3]-rect[1]}，"
                    f"有效 x 0~{rect[2]-rect[0]-1} / y 0~{rect[3]-rect[1]-1}）——区域内操作用裁剪坐标，"
                    f"区域外目标改走主帧路径（--nx --ny / --x --y，不带 --region）。{USAGE.get(cmd, '')}",
                    "")
        return sx, sy, f"{name}裁剪({x},{y})", "（区域路径·1:1）"
    if a.get("nx") is not None or a.get("ny") is not None:      # 归一化路径
        if a.get("nx") is None or a.get("ny") is None:
            return (None, None,
                    f"[缺必填参数] {cmd} 归一化坐标需要 --nx 和 --ny 成对给出。{USAGE.get(cmd, '')}",
                    "")
        nx, ny = int(a["nx"]), int(a["ny"])
        sx, sy = _scale_norm(nx, ny)
        return sx, sy, f"({nx},{ny})", "（归一化0-1000）"
    if a.get("x") is not None and a.get("y") is not None:       # 帧像素路径（旧，保留）
        x, y = int(a["x"]), int(a["y"])
        sx, sy = _scale(x, y)
        return sx, sy, f"({x},{y})", ""
    return (None, None,
            f"[缺必填参数] {cmd} 需要 --x --y（帧像素）或 --nx --ny（0-1000归一化）。{USAGE.get(cmd, '')}",
            "")


def _do_click(a):
    import pyautogui
    pyautogui.FAILSAFE = False
    sx, sy, shown, note = _click_move_xy(a, "click")
    if sx is None:
        return shown
    pyautogui.click(sx, sy, button=a.get("button", "left"),
                    clicks=2 if a.get("double") else 1, interval=0.1)
    return f"✅ 已点击 {shown}{note} {a.get('button', 'left')}{' 双击' if a.get('double') else ''}"


def _do_move(a):
    import pyautogui
    pyautogui.FAILSAFE = False
    sx, sy, shown, note = _click_move_xy(a, "move")
    if sx is None:
        return shown
    pyautogui.moveTo(sx, sy, duration=0.2)
    return f"✅ 已移动到 {shown}{note}"


def _do_drag(a):
    import pyautogui
    pyautogui.FAILSAFE = False
    if a.get("region"):                                          # 区域裁剪路径（最优先，2026-12-26）
        regs = _load_regions()
        name = str(a["region"])
        rect = _region_rect(regs, name)
        if rect is None:
            return f"[未找到区域] {name}（region_add 先注册；regions 查看现有）"
        if any(a.get(k) is None for k in ("x1", "y1", "x2", "y2")):
            return ("[缺必填参数] drag 区域路径需要 --region 与裁剪局部 --x1 --y1 --x2 --y2。"
                    + USAGE.get("drag", ""))
        x1, y1, x2, y2 = (int(a[k]) for k in ("x1", "y1", "x2", "y2"))
        p, q, r, s = rect[0] + x1, rect[1] + y1, rect[0] + x2, rect[1] + y2
        for cx, cy, lab in ((x1, y1, "起点"), (x2, y2, "终点")):
            if not (0 <= cx < rect[2] - rect[0] and 0 <= cy < rect[3] - rect[1]):
                return (f"[越界] {lab}裁剪坐标 ({cx},{cy}) 超出区域 {name} 范围——"
                        f"区域路径仅限区域内拖拽，跨区域目标走主帧路径。{USAGE.get('drag', '')}")
        pyautogui.moveTo(p, q, duration=0.15)
        pyautogui.drag(r - p, s - q, duration=float(a.get("duration", 0.4)), button="left")
        return f"✅ 已拖拽 {name}裁剪({x1},{y1})→({x2},{y2})（区域路径·1:1）"
    _nkeys = ("nx1", "ny1", "nx2", "ny2")
    if any(a.get(k) is not None for k in _nkeys):                # 归一化路径（优先，需四参齐全）
        if any(a.get(k) is None for k in _nkeys):
            return ("[缺必填参数] drag 归一化拖拽需要 --nx1 --ny1 --nx2 --ny2 全部给出。"
                    + USAGE.get("drag", ""))
        x1, y1, x2, y2 = (int(a[k]) for k in _nkeys)
        p, q = _scale_norm(x1, y1)
        r, s = _scale_norm(x2, y2)
        note = "（归一化0-1000）"
    elif all(a.get(k) is not None for k in ("x1", "y1", "x2", "y2")):   # 帧像素路径（旧，保留）
        x1, y1, x2, y2 = int(a["x1"]), int(a["y1"]), int(a["x2"]), int(a["y2"])
        p, q = _scale(x1, y1)
        r, s = _scale(x2, y2)
        note = ""
    else:
        return ("[缺必填参数] drag 需要 --x1 --y1 --x2 --y2（帧像素）或 "
                "--nx1 --ny1 --nx2 --ny2（0-1000归一化）。" + USAGE.get("drag", ""))
    pyautogui.moveTo(p, q, duration=0.15)
    pyautogui.drag(r - p, s - q, duration=float(a.get("duration", 0.4)), button="left")
    return f"✅ 已拖拽 ({x1},{y1})→({x2},{y2}){note}"


def _do_key(a):
    import pyautogui
    pyautogui.FAILSAFE = False
    key = a["key"]
    pyautogui.press(key, presses=int(a.get("presses", 1)), interval=0.1)
    return f"✅ 已按 {key}×{a.get('presses', 1)}"


def _do_type(a):
    text = a["text"]
    if all(ord(c) < 128 for c in text):
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.typewrite(text, interval=float(a.get("interval", 0.03)))
    else:   # 中文等走剪切板（输入法拦截规避）
        import pyperclip
        import pyautogui
        pyautogui.FAILSAFE = False
        old = pyperclip.paste()
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.15)
        pyperclip.copy(old)
    return f"✅ 已输入 {len(text)} 字符"


def _do_hotkey(a):
    import pyautogui
    pyautogui.FAILSAFE = False
    keys = a["keys"]
    pyautogui.hotkey(*[k.lower() for k in keys])
    return f"✅ 已按 {'+'.join(keys)}"


def _do_clip_r(a):
    import pyperclip
    return pyperclip.paste() or "（剪切板为空）"


def _do_clip_w(a):
    import pyperclip
    pyperclip.copy(a["text"])
    return f"✅ 已写 {len(a['text'])} 字符到剪切板"


def _do_wins(a):
    import pygetwindow as gw
    out = []
    for w in gw.getAllWindows():
        if w.title.strip() and w.visible:
            out.append(f"{'👉' if w.isActive else '　'} {w.title[:60]} | "
                       f"x{w.left},y{w.top} {w.width}x{w.height}")
    return "\n".join(out[:40]) or "（无可见窗口）"


def _do_focus(a):
    import pygetwindow as gw
    kw = a["title"]
    cands = [w for w in gw.getAllWindows()
             if kw.lower() in w.title.lower() and w.visible and w.title.strip()]
    if not cands:
        return f"[未找到窗口] 标题不含 {kw!r}"
    w = cands[0]
    try:
        if w.isMinimized:
            w.restore()   # 最小化窗口 activate() 静默无效——先还原再激活
            time.sleep(0.3)
        w.activate()
    except Exception:
        w.minimize(); w.restore()
    time.sleep(0.3)   # 等前台切换稳定
    return f"✅ 已切换窗口：{w.title[:60]}"


# ---------- 区域放大注册表命令（用户提案 2026-12-26） ----------

def _do_region_add(a):
    """注册视觉区域：矩形在压缩主帧上圈（归一化/主帧像素双路径同 drag），存屏幕物理像素。

    矩形圈住目标即可无需精确（粗定界）；精度来自区域内 1:1 操作。角点圈反了自动扶正。
    用完即 region_del——每步注入 = 主帧 + N 裁剪，挂着不删每步白烧图片 token。"""
    import pyautogui
    _nkeys = ("nx1", "ny1", "nx2", "ny2")
    if any(a.get(k) is not None for k in _nkeys):                # 归一化路径（推荐）
        if any(a.get(k) is None for k in _nkeys):
            return ("[缺必填参数] region_add 归一化需要 --nx1 --ny1 --nx2 --ny2 全部给出——"
                    "在主帧/代看描述上圈住目标即可，无需精确。")
        x1, y1 = _scale_norm(int(a["nx1"]), int(a["ny1"]))
        x2, y2 = _scale_norm(int(a["nx2"]), int(a["ny2"]))
        shown = f"归一化({a['nx1']},{a['ny1']})-({a['nx2']},{a['ny2']})"
    elif all(a.get(k) is not None for k in ("x1", "y1", "x2", "y2")):   # 主帧像素路径（帧宽1280契约）
        x1, y1 = _scale(int(a["x1"]), int(a["y1"]))
        x2, y2 = _scale(int(a["x2"]), int(a["y2"]))
        shown = f"主帧({a['x1']},{a['y1']})-({a['x2']},{a['y2']})"
    else:
        return ("[缺必填参数] region_add 需要 --nx1 --ny1 --nx2 --ny2（0-1000归一化，推荐）或 "
                "--x1 --y1 --x2 --y2（主帧像素，帧宽1280契约）。圈住目标即可，无需精确。")
    if x2 < x1:
        x1, x2 = x2, x1                                        # 角点圈反自动扶正
    if y2 < y1:
        y1, y2 = y2, y1
    sw, sh = pyautogui.size()
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(sw, x2), min(sh, y2)
    if x2 - x1 < 20 or y2 - y1 < 20:
        return f"[区域过小] 裁剪 {x2-x1}x{y2-y1}（需 ≥20px 才有放大价值）"
    if max(x2 - x1, y2 - y1) > REGION_EDGE_MAX:
        return (f"[区域过大] 裁剪长边 {max(x2-x1, y2-y1)}px 超上限 {REGION_EDGE_MAX}（1:1 保证线）——"
                "缩小矩形或拆成多个；大目标直接用主帧操作。")
    regs = _load_regions()
    if len(regs) >= REGION_MAX:
        return f"[区域已满] 最多 {REGION_MAX} 个（现有：{sorted(regs)}）——先 region_del 腾位。"
    n = 1
    while f"r{n}" in regs:
        n += 1
    name = f"r{n}"
    regs[name] = {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
    _save_regions(regs)
    return (f"✅ 已注册区域 {name}：屏幕像素({x1},{y1})-({x2},{y2})，裁剪 {x2-x1}x{y2-y1} @1:1"
            f"（来源 {shown}）。下一步帧起随主帧注入（主帧在前、区域在后）；区域内操作："
            f"click --region {name} --x <裁剪x> --y <裁剪y>（裁剪局部像素，零换算）；"
            f"用完即删：region_del {name}。")


def _do_region_del(a):
    regs = _load_regions()
    name = str(a["name"])
    if name.lower() == "all":
        if not regs:
            return "（本来就无注册区域）"
        _save_regions({})
        return f"✅ 已清空 {len(regs)} 个区域"
    if name not in regs:
        return f"[未找到区域] {name}（现有：{sorted(regs) or '无'}）"
    del regs[name]
    _save_regions(regs)
    return f"✅ 已移除区域 {name}（剩余：{sorted(regs) or '无'}）"


def _do_regions(a):
    regs = _load_regions()
    if not regs:
        return "（无注册区域）region_add --nx1 --ny1 --nx2 --ny2 在主帧上圈一个试试"
    out = []
    for n in sorted(regs, key=lambda k: int(k[1:]) if k[1:].isdigit() else 999):
        r = regs[n]
        out.append(f"{n}: 屏幕像素({r['x1']},{r['y1']})-({r['x2']},{r['y2']}) "
                   f"裁剪 {r['x2']-r['x1']}x{r['y2']-r['y1']} @1:1")
    return "\n".join(out)


# ---------- 参数规格与分发 ----------
# 坐标参数（x/y 帧像素 或 nx/ny 归一化）全放 opt、fn 内校验二选一——
# run_command 的 req 必填检查没法表达"或"，缺参文案由各 fn 返回（风格与旧一致）。

SPEC = {
    "click":   (_do_click,   {"req": {},
                              "opt": {"x": int, "y": int, "nx": int, "ny": int,
                                      "region": str, "button": str, "double": bool}}),
    "move":    (_do_move,    {"req": {},
                              "opt": {"x": int, "y": int, "nx": int, "ny": int,
                                      "region": str}}),
    "drag":    (_do_drag,    {"req": {},
                              "opt": {"x1": int, "y1": int, "x2": int, "y2": int,
                                      "nx1": int, "ny1": int, "nx2": int, "ny2": int,
                                      "region": str, "duration": float}}),
    "key":     (_do_key,     {"req": {"key": str}, "opt": {"presses": int}}),
    "type":    (_do_type,    {"req": {"text": str}, "opt": {"interval": float}}),
    "hotkey":  (_do_hotkey,  {"req": {"keys": [str]}}),
    "clip_r":  (_do_clip_r,  {}),
    "clip_w":  (_do_clip_w,  {"req": {"text": str}}),
    "wins":    (_do_wins,    {}),
    "focus":   (_do_focus,   {"req": {"title": str}}),
    # 区域放大注册表（2026-12-26 用户提案）：坐标参数全放 opt、fn 内校验双路径（风格同 click/drag）
    "region_add": (_do_region_add, {"req": {},
                                    "opt": {"nx1": int, "ny1": int, "nx2": int, "ny2": int,
                                            "x1": int, "y1": int, "x2": int, "y2": int}}),
    "region_del": (_do_region_del, {"req": {"name": str}}),
    "regions":    (_do_regions,    {}),
}

CAPS = """desktop-ops 键鼠服务可用命令（CLI 风格，--k v 传参）：
  click --nx 500 --ny 300 [--button left|right|middle] [--double True]  点击（0-1000归一化，直接锚定屏幕，推荐非视觉宿主用）
  click --x N --y N [...]                                           点击（帧像素路径保留：视觉宿主用，帧宽1280约定）
  move --nx 500 --ny 300  /  move --x N --y N                       移动（悬停；两套坐标同上，归一化优先）
  drag --nx1 N --ny1 N --nx2 N --ny2 N [--duration 0.4]             拖拽（归一化路径）
  drag --x1 N --y1 N --x2 N --y2 N [--duration 0.4]                 拖拽（帧像素路径）
  key <键名> [--presses N]                                          单键（enter/esc/tab/win/...）
  type <文本> [--interval 0.03]                                     输入文本（中文自动走剪切板）
  hotkey k1 k2 [k3...]                                              组合键（如 hotkey ctrl c）
  clip_r / clip_w --text <文本>                                     剪切板读/写
  wins / focus --title <关键词>                                     窗口列表/切换
  region_add --nx1 N --ny1 N --nx2 N --ny2 N                        注册视觉放大区域（归一化圈矩形，圈住目标即可；也可 --x1..--y2 主帧像素）
  click --region r1 --x N --y N                                    区域内点击（裁剪局部像素 @1:1 零换算；move/drag 同款）
  regions / region_del r1 / region_del all                         列出/移除/清空区域（每步注入主帧+裁剪，用完即删）
坐标规范（三套路径互斥，优先级：区域裁剪 > 归一化 > 主帧像素；多套同给取优先者，返回文案注明）：
  · 区域裁剪：--region rN + --x/--y 为裁剪帧局部像素（原生1:1，量到多少传多少），须先 region_add，越界报错
  · 归一化：nx/ny 取值 0-1000（代看描述同刻度，x/y 独立比例锚定屏幕全幅，含边界钳制）
  · 主帧像素：主帧等比缩到宽 1280（2026-12-26 修正契约），帧里量到的 (x,y) 直接传（内部 k=屏宽/1280）
===CAPS_END==="""

USAGE = {"hotkey": "hotkey 后跟键名序列，如：hotkey ctrl alt tab",
         "click": "坐标三选一：--region + --x --y（区域裁剪1:1）/ --nx --ny（0-1000归一化）/ --x --y（主帧像素）。",
         "move": "坐标三选一：--region + --x --y（区域裁剪1:1）/ --nx --ny（0-1000归一化）/ --x --y（主帧像素）。",
         "drag": "坐标三选一：--region + --x1 --y1 --x2 --y2（区域裁剪1:1）/ --nx1 --ny1 --nx2 --ny2（0-1000归一化）/"
                 " --x1 --y1 --x2 --y2（主帧像素）。"}


def _coerce(v, ty):
    if ty is bool:
        return str(v).lower() in ("1", "true", "yes", "on")
    if ty is int:
        return int(float(v))
    if ty is float:
        return float(v)
    return v


def run_command(line: str) -> str:
    try:
        toks = shlex.split(line or "")
    except ValueError as e:
        return f"[命令解析失败] {e}"
    if not toks:
        return "[空命令]"
    cmd, raw = toks[0], toks[1:]
    if cmd not in SPEC:
        return f"[未知命令] {cmd}。可用：{'/'.join(SPEC)}"
    fn, spec = SPEC[cmd]
    req, opt = spec.get("req", {}), spec.get("opt", {})
    a, i = {}, 0
    while i < len(raw):
        t = raw[i]
        if t.startswith("--"):
            name = t[2:]
            if name not in req and name not in opt:
                return f"[未知参数] --{name}（{cmd} 的参数：{list(req) + list(opt)}）"
            if i + 1 >= len(raw):
                return f"[缺参数值] --{name}"
            ty = req.get(name) or opt.get(name)
            if isinstance(ty, list):          # hotkey：吞掉全部剩余 token
                a["keys"] = raw[i + 1:]
                break
            a[name] = _coerce(raw[i + 1], ty)
            i += 2
        else:                                  # 位置参数：按 req 声明顺序填
            left = [k for k in req if k not in a]
            if not left:
                if cmd == "hotkey":
                    a.setdefault("keys", []).append(t)
                    i += 1
                    continue
                return f"[多余参数] {t}"
            k = left[0]
            ty = req[k]
            if isinstance(ty, list):
                a[k] = raw[i:]
                break
            a[k] = _coerce(t, ty)
            i += 1
    missing = [k for k in req if k not in a]
    if missing:
        return f"[缺必填参数] {cmd} 需要 {' '.join('--' + k for k in missing)}。{USAGE.get(cmd, '')}"
    return fn(a)


def main():
    _dpi_aware()   # 物理像素坐标空间（与 screen_capture.py 同款；见 _dpi_aware 文档）
    sys.stdout.write(CAPS + "\n")
    sys.stdout.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        if line in ("/quit", "quit"):
            print("bye")
            break
        try:
            print(run_command(line))
        except Exception as e:
            print(f"[执行失败] {type(e).__name__}: {e}")
        print("===DONE===")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
