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
import re
import shlex
import sys
import time
from pathlib import Path

FRAME_W = 1280
NORM_MAX = 1000   # 归一化坐标上限：0-1000 锚定屏幕全幅（代看描述同款刻度）

# 安全治理三件套（用户提案 2026-12-27）：审计日志 / arm-disarm 安全门 / clip_w 备份
# 全部落盘 ~/.agt 跨进程共享，服务重启不静默复位；日志 2MB 轮转控 C 盘增长。
LOG_PATH = Path.home() / ".agt" / "logs" / "desktop_ops.log"
LOG_MAX_BYTES = 2 * 1024 * 1024
ARM_PATH = Path.home() / ".agt" / "desktop_ops_armed.json"
CLIP_BACKUP = Path.home() / ".agt" / "desktop_ops_clipboard_backup.txt"
# 会向真桌面注入输入/按键的命令——disarm 时全部拦截（只读与状态命令仍可用）
INPUT_CMDS = frozenset({"click", "move", "drag", "scroll", "mouse_down", "mouse_up",
                        "key", "hold_key", "type", "hotkey"})


def _armed() -> bool:
    """安全门状态：默认 armed=True（存量流程不破），disarm 后持久化，重启不自动复武装。"""
    try:
        data = json.loads(ARM_PATH.read_text(encoding="utf-8"))
        return bool(data.get("armed", True))
    except Exception:
        return True


def _set_armed(flag: bool) -> None:
    ARM_PATH.parent.mkdir(parents=True, exist_ok=True)
    ARM_PATH.write_text(json.dumps({"armed": flag,
                                    "ts": time.strftime("%Y-%m-%d %H:%M:%S")},
                                   ensure_ascii=False), encoding="utf-8")


def _audit(cmd: str, line: str, result: str) -> None:
    """每命令一行审计日志（run_command 唯一入口，seq 子命令逐条记账）。

    脱敏：clip_w/type 的命令原文（含文本）、seq 原文（含子命令）与 seq 回执
    （含子命令结果，可能夹带 clip_r 的剪贴板内容）不记——子命令逐条记账且各自脱敏；
    clip_r 的回执（剪贴板内容）不记——剪切板可能含密码。日志失败绝不炸命令执行。"""
    try:
        if cmd in ("clip_w", "type"):
            c = line.split(" ", 1)[0] + " [内容已脱敏]"
            r = str(result)
        elif cmd == "seq":
            c = "seq [子命令见下条·内容已脱敏]"
            r = ("[批量有失败·子项见下条]" if str(result).startswith("⚠️")
                 else "[批量完成·子项见下条]")
        else:
            c = line
            r = "[已读剪切板·内容脱敏]" if cmd == "clip_r" else str(result)
        flat = lambda s: re.sub(r"\s+", " ", s).strip()[:260]
        entry = f"{time.strftime('%Y-%m-%d %H:%M:%S')} | {flat(c)} | {flat(r)}\n"
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
            LOG_PATH.replace(LOG_PATH.parent / "desktop_ops.log.1")   # 单代轮转
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(entry)
    except Exception:
        pass


def _backup_clipboard(text: str) -> None:
    """覆盖用户剪切板前先备份（clip_restore 恢复；与 type 中文路径共用）。"""
    try:
        CLIP_BACKUP.parent.mkdir(parents=True, exist_ok=True)
        CLIP_BACKUP.write_text(text, encoding="utf-8")
    except Exception:
        pass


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


def _click_move_xy(a, cmd, allow_no_xy=False):
    """click/move/scroll 坐标解析（三套路径互斥：区域裁剪 > 归一化 > 帧像素）。

    返回 (sx, sy, 文案坐标, 标注)；失败返回 (None, None, 缺参文案, "")。
    allow_no_xy=True 且三套坐标全缺（scroll 专用）：返回 (None, None, "", "")——
    调用方在当前光标处操作（Anthropic scroll 同款语义，省一次定位往返）。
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
    if allow_no_xy and "region" not in a and "nx" not in a and "ny" not in a \
            and "x" not in a and "y" not in a:
        return (None, None, "", "")                              # 光标处操作（scroll）
    return (None, None,
            f"[缺必填参数] {cmd} 需要 --x --y（帧像素）或 --nx --ny（0-1000归一化）。{USAGE.get(cmd, '')}",
            "")


def _hold_mods(mod):
    """修饰键按住（click/drag/scroll --mod，2026-12-27）：返回 (按下序列, 弹起序列)。

    mod 形如 shift / ctrl / alt / win / ctrl+shift（+ 联合）。空/非法返回空序列
    （非法修饰键直接忽略不炸——pyautogui.keyDown 未知键会抛，宁可不按）。"""
    if not mod:
        return [], []
    keys = [k.strip().lower() for k in str(mod).split("+") if k.strip()]
    legal = {"shift", "ctrl", "alt", "win", "super", "cmd", "windows"}
    keys = [k for k in keys if k in legal]
    return keys, list(reversed(keys))


def _do_click(a):
    import pyautogui
    pyautogui.FAILSAFE = False
    sx, sy, shown, note = _click_move_xy(a, "click")
    if sx is None:
        return shown
    downs, ups = _hold_mods(a.get("mod"))
    for k in downs:
        pyautogui.keyDown(k)
    clicks = 3 if a.get("triple") else (2 if a.get("double") else 1)
    pyautogui.click(sx, sy, button=a.get("button", "left"), clicks=clicks, interval=0.1)
    for k in ups:
        pyautogui.keyUp(k)
    mark = {"double": " 双击", "triple": " 三击"}.get("triple" if a.get("triple")
            else ("double" if a.get("double") else ""), "")
    mod_s = f"（按住 {a['mod']}）" if downs else ""
    return f"✅ 已点击 {shown}{note} {a.get('button', 'left')}{mark}{mod_s}"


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
        downs, ups = _hold_mods(a.get("mod"))
        for k in downs:
            pyautogui.keyDown(k)
        pyautogui.drag(r - p, s - q, duration=float(a.get("duration", 0.4)), button="left")
        for k in ups:
            pyautogui.keyUp(k)
        mod_s = f"（按住 {a['mod']}）" if downs else ""
        return f"✅ 已拖拽 {name}裁剪({x1},{y1})→({x2},{y2})（区域路径·1:1）{mod_s}"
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
    downs, ups = _hold_mods(a.get("mod"))
    for k in downs:
        pyautogui.keyDown(k)
    pyautogui.drag(r - p, s - q, duration=float(a.get("duration", 0.4)), button="left")
    for k in ups:
        pyautogui.keyUp(k)
    mod_s = f"（按住 {a['mod']}）" if downs else ""
    return f"✅ 已拖拽 ({x1},{y1})→({x2},{y2}){note}{mod_s}"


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
        _backup_clipboard(old)             # 与 clip_w 统一：覆盖前留备份，clip_restore 可救场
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
    old = pyperclip.paste()
    _backup_clipboard(old)      # 覆盖用户剪贴板前备份（clip_restore 恢复）
    pyperclip.copy(a["text"])
    return f"✅ 已写 {len(a['text'])} 字符到剪切板（原内容已备份，clip_restore 恢复）"


def _do_clip_restore(a):
    """恢复 clip_w / type 中文路径覆盖前的用户原剪贴板内容。"""
    import pyperclip
    try:
        old = CLIP_BACKUP.read_text(encoding="utf-8")
    except Exception:
        return "[无备份] 没有可恢复的剪切板备份"
    pyperclip.copy(old)
    return f"✅ 已恢复原剪切板（{len(old)} 字符）"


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


# ---------- 复合动作空间（2026-12-27 用户提案：补齐 Anthropic toolset 缺口 P1/P3） ----------
# scroll/hold_key/mouse_down/mouse_up/wait/cursor_position/seq——动作空间至此与
# computer_toolset 17 成员对齐（另多 wins/focus/clip_r/clip_w/regions 五类本地增强）。
# 上限取值（真桌面失控保护，非沙箱可比 Anthropic 300s）：hold 30s / wait 60s / seq 10 条。

def _do_scroll(a):
    """滚动（Anthropic scroll 同款语义）：坐标可省=当前光标处滚，三套坐标路径同 click。

    direction up/down/left/right（默认 down），amount 滚轮格数（默认 3），
    --mod ctrl = 缩放（浏览器/编辑器），shift = 横滚切换等。"""
    import pyautogui
    pyautogui.FAILSAFE = False
    d = str(a.get("direction", "down")).lower()
    if d not in ("up", "down", "left", "right"):
        return f"[非法方向] {d}（up/down/left/right）"
    amount = int(a.get("amount", 3))
    if not 1 <= amount <= 50:
        return f"[非法格数] {amount}（1~50）"
    sx, sy, shown, note = _click_move_xy(a, "scroll", allow_no_xy=True)
    if shown.startswith("["):
        return shown
    pos_s = shown + note if shown else "当前光标处"
    downs, ups = _hold_mods(a.get("mod"))
    for k in downs:
        pyautogui.keyDown(k)
    try:
        pyautogui.hscroll(amount if d == "right" else -amount) if d in ("left", "right") \
            else pyautogui.scroll(amount if d == "up" else -amount)
    finally:
        for k in ups:
            pyautogui.keyUp(k)
    mod_s = f"（按住 {a['mod']}）" if downs else ""
    return f"✅ 已滚动 {d} {amount} 格 @ {pos_s}{mod_s}"


def _do_hold_key(a):
    """按住键 duration 秒后释放（try/finally 保证释放——卡死也不留按键悬空）。

    真桌面护栏：上限 30s（Anthropic 300s 是沙箱场景，真机失控代价不同）。"""
    import pyautogui
    pyautogui.FAILSAFE = False
    dur = float(a.get("duration", 1.0))
    if not 0.05 <= dur <= 30:
        return f"[非法时长] {dur}s（0.05~30）"
    key = str(a["key"]).lower()
    try:
        pyautogui.keyDown(key)
        time.sleep(dur)
    finally:
        pyautogui.keyUp(key)
    return f"✅ 已按住 {a['key']} {dur}s"


def _do_mouse_down(a):
    """光标处按下鼠标键（配合 move + mouse_up 表达 drag 表达不了的复合拖拽：
    带停顿选区、表格框选——Anthropic 同款拆解）。默认左键，--button 可换。"""
    import pyautogui
    pyautogui.FAILSAFE = False
    btn = a.get("button", "left")
    pyautogui.mouseDown(button=btn)
    return f"✅ 已按下 {btn} 键（光标处）——move 后 mouse_up 释放"


def _do_mouse_up(a):
    """释放鼠标键（mouse_down 的配对；键卡死时也可单独调用救场）。"""
    import pyautogui
    pyautogui.FAILSAFE = False
    btn = a.get("button", "left")
    pyautogui.mouseUp(button=btn)
    return f"✅ 已释放 {btn} 键"


def _do_wait(a):
    """原地等待（等加载原语，Anthropic wait）：返回后宿主下一步投影自带新帧=看效果。

    上限 60s；服务不超时（stdin 协议无超时），seq 内嵌 wait 是黄金组合。"""
    dur = float(a.get("duration", 1.0))
    if not 0.1 <= dur <= 60:
        return f"[非法时长] {dur}s（0.1~60）"
    time.sleep(dur)
    return f"✅ 已等待 {dur}s（下一步投影带新帧）"


def _do_cursor_position(a):
    """报告光标位置（Anthropic cursor_position）：三套刻度同报，宿主按需取用。"""
    import pyautogui
    pyautogui.FAILSAFE = False
    x, y = pyautogui.position()
    sw, sh = pyautogui.size()
    return (f"光标 屏幕({x},{y}) | 主帧({int(x * FRAME_W / sw)},{int(y * FRAME_W / sw)})"
            f" | 归一化({int(x * NORM_MAX / sw)},{int(y * NORM_MAX / sh)})")


def _do_seq(a):
    """批量动作入队连续执行（Anthropic batch 同款语义，2026-12-27 用户提案）。

    每个子命令引号包成一个参数（shlex 已解析好 --cmds 列表）；顺序执行、首败即停
    ——失败后全部跳过（后续动作假设前序成功），每子命令一行回执。
    杀手组合：点开菜单 → wait 等加载 → 点子项，单次往返省 2 趟 API + 2 份帧 token。
    上限 10 条（真桌面护栏）；拒绝嵌套 seq；失败判定=回执以 [ 开头（服务错误文案约定）。"""
    cmds = a.get("cmds") or []
    if not 1 <= len(cmds) <= 10:
        return f"[非法批量] 子命令 {len(cmds)} 条（1~10）"
    out = []
    failed = False
    for i, c in enumerate(cmds, 1):
        c = str(c).strip()
        if not c:
            return "[空子命令] seq 内含空串"
        if c.split()[0] == "seq":
            return "[拒绝嵌套] seq 子命令不能是 seq"
        if failed:
            out.append(f"  ⏭️ [{i}] {c} —— 已跳过（前序失败）")
            continue
        r = run_command(c)
        out.append(f"  {'✅' if not r.startswith('[') else '❌'} [{i}] {c}\n  {r}")
        if r.startswith("["):
            failed = True
    return ("⚠️ 批量有失败，已停（后续跳过）：\n" if failed else "✅ 批量完成：\n") + "\n".join(out)


# ---------- 安全治理命令（用户提案 2026-12-27） ----------

def _do_arm(a):
    _set_armed(True)
    return "✅ 安全门已武装（arm）——桌面键鼠输入动作恢复执行"


def _do_disarm(a):
    _set_armed(False)
    return "🛑 安全门已解除武装（disarm）——键鼠输入动作全部拦截；只读命令与 arm 仍可用"


def _do_gate_status(a):
    return (f"安全门：{'✅ armed（输入可用）' if _armed() else '🛑 disarmed（输入已拦截）'}"
            f" | 审计日志：{LOG_PATH}")


def _do_audit(a):
    """查看审计日志尾部（默认 20 行，上限 100；命令与结果均已脱敏）。"""
    n = int(a.get("n", 20))
    if not 1 <= n <= 100:
        return f"[非法条数] {n}（1~100）"
    try:
        lines = LOG_PATH.read_text(encoding="utf-8").splitlines()
    except Exception:
        return "（暂无审计日志）"
    if not lines:
        return "（暂无审计日志）"
    tail = lines[-n:]
    return f"审计日志（共 {len(lines)} 行，最近 {len(tail)} 行；{LOG_PATH}）：\n" + "\n".join(tail)


# ---------- 区域放大注册表命令（用户提案 2026-12-26） ----------

def _parse_viewport(a):
    """region_add 坐标解析 → ((屏幕物理矩形), (主帧矩形), 错误文案)。

    用户提案 2026-12-27：主帧（宽1280等比缩放）是视觉宿主唯一需要懂的坐标系——
    --viewport "x1,y1,x2,y2" 单参数主帧像素为首选（模型在主帧里量到多少传多少，
    完全不需要知道桌面完整分辨率）；--x1 --y1 --x2 --y2 等价保留；
    --nx1 --ny1 --nx2 --ny2（0-1000归一化）降级为非视觉宿主代看用。
    三者统一转屏幕物理矩形存注册表（内部用），模型侧文案一律只报主帧矩形+裁剪像素尺寸。"""
    import re
    import pyautogui
    sw, sh = pyautogui.size()
    mw, mh = FRAME_W, int(sh * FRAME_W / sw)   # screen_capture 主帧尺寸（宽1280等比）
    if a.get("viewport"):
        toks = [t for t in re.split(r"[,\s]+", str(a["viewport"]).strip()) if t]
        if len(toks) != 4:
            return None, None, '[参数格式] --viewport 需 4 个主帧像素数：--viewport "x1,y1,x2,y2"'
        try:
            fx1, fy1, fx2, fy2 = (int(t) for t in toks)
        except ValueError:
            return None, None, '[参数格式] --viewport 的 4 个数须为整数：--viewport "x1,y1,x2,y2"'
    elif any(a.get(k) is not None for k in ("nx1", "ny1", "nx2", "ny2")):
        if any(a.get(k) is None for k in ("nx1", "ny1", "nx2", "ny2")):
            return None, None, ("[缺必填参数] region_add 归一化需要 --nx1 --ny1 --nx2 --ny2 全部给出"
                                "（0-1000，非视觉宿主代看用；视觉宿主首选 --viewport）")
        nx1, ny1, nx2, ny2 = (int(a[k]) for k in ("nx1", "ny1", "nx2", "ny2"))
        sx1, sy1 = _scale_norm(nx1, ny1)
        sx2, sy2 = _scale_norm(nx2, ny2)
        k = sw / FRAME_W
        fx1, fy1, fx2, fy2 = int(sx1 / k), int(sy1 / k), int(sx2 / k), int(sy2 / k)
    elif all(a.get(k) is not None for k in ("x1", "y1", "x2", "y2")):
        fx1, fy1, fx2, fy2 = (int(a[k]) for k in ("x1", "y1", "x2", "y2"))
    else:
        return None, None, ('[缺必填参数] region_add 首选 --viewport "x1,y1,x2,y2"（主帧像素，'
                            '在主帧里量到多少传多少）；非视觉宿主可用 --nx1 --ny1 --nx2 --ny2（0-1000归一化）。')
    # 角点圈反自动扶正 + 按主帧边界钳制（模型全程只需认主帧刻度）
    if fx2 < fx1:
        fx1, fx2 = fx2, fx1
    if fy2 < fy1:
        fy1, fy2 = fy2, fy1
    fx1, fy1 = max(0, min(fx1, mw)), max(0, min(fy1, mh))
    fx2, fy2 = max(0, min(fx2, mw)), max(0, min(fy2, mh))
    k = sw / FRAME_W                                 # 主帧像素 → 屏幕物理像素（同 _scale）
    x1, y1 = int(fx1 * k), int(fy1 * k)
    x2, y2 = min(sw, int(fx2 * k)), min(sh, int(fy2 * k))
    return (x1, y1, x2, y2), (fx1, fy1, fx2, fy2), ""


def _do_region_add(a):
    """注册视觉区域（viewport = 主帧像素矩形）：粗定界→精操作两阶段。

    矩形圈住目标即可无需精确（粗定界）；精度来自区域内 1:1 原生像素操作。
    回执只报主帧矩形 + 裁剪像素尺寸——模型不需要关心桌面完整分辨率。
    用完即 region_del——每步注入 = 主帧 + N 裁剪，挂着不删每步白烧图片 token。"""
    rect, frec, err = _parse_viewport(a)
    if err:
        return err
    x1, y1, x2, y2 = rect
    fx1, fy1, fx2, fy2 = frec
    if x2 - x1 < 20 or y2 - y1 < 20:
        return f"[区域过小] 主帧({fx1},{fy1})-({fx2},{fy2}) 裁剪 {x2-x1}x{y2-y1}（需 ≥20px 才有放大价值）"
    if max(x2 - x1, y2 - y1) > REGION_EDGE_MAX:
        return (f"[区域过大] 裁剪长边 {max(x2-x1,y2-y1)}px 超上限 {REGION_EDGE_MAX}（1:1 保证线）——"
                "缩小 --viewport 或拆成多个；大目标直接用主帧操作。")
    regs = _load_regions()
    if len(regs) >= REGION_MAX:
        return f"[区域已满] 最多 {REGION_MAX} 个（现有：{sorted(regs)}）——先 region_del 腾位。"
    n = 1
    while f"r{n}" in regs:
        n += 1
    name = f"r{n}"
    regs[name] = {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
    _save_regions(regs)
    return (f"✅ 已注册区域 {name}：主帧({fx1},{fy1})-({fx2},{fy2}) → 裁剪 {x2-x1}x{y2-y1} @1:1"
            f"（下一步帧起随主帧注入）；区域内操作："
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
    import pyautogui
    regs = _load_regions()
    if not regs:
        return '（无注册区域）region_add --viewport "100,100,500,500" 在主帧上圈一个试试'
    sw, _ = pyautogui.size()
    k = sw / FRAME_W   # 屏幕物理 → 主帧刻度（模型侧不暴露完整分辨率坐标）
    out = []
    for n in sorted(regs, key=lambda kk: int(kk[1:]) if kk[1:].isdigit() else 999):
        r = regs[n]
        out.append(f"{n}: 主帧({round(r['x1']/k)},{round(r['y1']/k)})-({round(r['x2']/k)},{round(r['y2']/k)}) "
                   f"→ 裁剪 {r['x2']-r['x1']}x{r['y2']-r['y1']} @1:1")
    return "\n".join(out)


# ---------- 参数规格与分发 ----------
# 坐标参数（x/y 帧像素 或 nx/ny 归一化）全放 opt、fn 内校验二选一——
# run_command 的 req 必填检查没法表达"或"，缺参文案由各 fn 返回（风格与旧一致）。

SPEC = {
    "click":   (_do_click,   {"req": {},
                              "opt": {"x": int, "y": int, "nx": int, "ny": int,
                                      "region": str, "button": str, "double": bool,
                                      "triple": bool, "mod": str}}),
    "move":    (_do_move,    {"req": {},
                              "opt": {"x": int, "y": int, "nx": int, "ny": int,
                                      "region": str}}),
    "drag":    (_do_drag,    {"req": {},
                              "opt": {"x1": int, "y1": int, "x2": int, "y2": int,
                                      "nx1": int, "ny1": int, "nx2": int, "ny2": int,
                                      "region": str, "duration": float, "mod": str}}),
    "scroll":  (_do_scroll,  {"req": {},
                              "opt": {"x": int, "y": int, "nx": int, "ny": int,
                                      "region": str, "direction": str, "amount": int,
                                      "mod": str}}),
    "mouse_down": (_do_mouse_down, {"opt": {"button": str}}),
    "mouse_up":   (_do_mouse_up,   {"opt": {"button": str}}),
    "cursor_position": (_do_cursor_position, {}),
    "key":     (_do_key,     {"req": {"key": str}, "opt": {"presses": int}}),
    "hold_key": (_do_hold_key, {"req": {"key": str}, "opt": {"duration": float}}),
    "type":    (_do_type,    {"req": {"text": str}, "opt": {"interval": float}}),
    "hotkey":  (_do_hotkey,  {"req": {"keys": [str]}}),
    "wait":    (_do_wait,    {"req": {}, "opt": {"duration": float}}),
    "seq":     (_do_seq,     {"req": {"cmds": [str]}}),
    "clip_r":  (_do_clip_r,  {}),
    "clip_w":  (_do_clip_w,  {"req": {"text": str}}),
    "clip_restore": (_do_clip_restore, {}),
    "arm":     (_do_arm,     {}),
    "disarm":  (_do_disarm,  {}),
    "gate_status": (_do_gate_status, {}),
    "audit":   (_do_audit,   {"opt": {"n": int}}),
    "wins":    (_do_wins,    {}),
    "focus":   (_do_focus,   {"req": {"title": str}}),
    # 区域放大注册表（2026-12-26 用户提案）：坐标参数全放 opt、fn 内校验双路径（风格同 click/drag）
    "region_add": (_do_region_add, {"req": {},
                                    "opt": {"viewport": str,
                                            "nx1": int, "ny1": int, "nx2": int, "ny2": int,
                                            "x1": int, "y1": int, "x2": int, "y2": int}}),
    "region_del": (_do_region_del, {"req": {"name": str}}),
    "regions":    (_do_regions,    {}),
}

CAPS = """desktop-ops 键鼠服务可用命令（CLI 风格，--k v 传参）：
  click --nx 500 --ny 300 [--button left|right|middle] [--double True] [--triple True] [--mod ctrl+shift]  点击（0-1000归一化；--triple 三击选段落；--mod 动作期间按住修饰键）
  click --x N --y N [...]                                           点击（主帧像素路径：帧宽1280契约）
  move --nx 500 --ny 300  /  move --x N --y N                       移动（悬停；两套坐标同上）
  drag --nx1 N --ny1 N --nx2 N --ny2 N [--duration 0.4] [--mod ctrl]  拖拽（归一化路径；--mod ctrl=按住拖=复制类语义）
  drag --x1 N --y1 N --x2 N --y2 N [--duration 0.4]                 拖拽（主帧像素路径）
  scroll [--nx N --ny N] [--direction up|down|left|right] [--amount 3] [--mod ctrl]  滚动（坐标省略=当前光标处；--mod ctrl=缩放）
  mouse_down / mouse_up [--button left]                             光标处按下/释放鼠标（复合拖拽 = move + mouse_down + move + mouse_up）
  key <键名> [--presses N]                                          单键（enter/esc/tab/win/...）
  hold_key <键名> [--duration 1.0]                                  按住键N秒（0.05~30；try/finally 保证释放）
  type <文本> [--interval 0.03]                                     输入文本（中文自动走剪切板）
  hotkey k1 k2 [k3...]                                              组合键（如 hotkey ctrl c）
  wait --duration 2                                                 原地等待（0.1~60s，等加载原语；返回后下一步投影带新帧）
  seq "子命令1" "wait --duration 1.5" "子命令3"                     批量连续执行（顺序执行/首败即停/后续跳过/≤10条；杀手组合：点击→wait→点击单次往返）
  cursor_position                                                   光标位置（屏幕/主帧/归一化三刻度）
  clip_r / clip_w --text <文本>                                     剪切板读/写（clip_w 覆盖前自动备份原内容）
  clip_restore                                                      恢复 clip_w / type 覆盖前的原剪切板
  arm / disarm / gate_status                                        安全门：武装/解除武装（拦截10类输入命令）/查状态；CLI 直呼 python server.py disarm 可人工急停
  audit [--n 20]                                                    查看审计日志尾部（1~100行，内容脱敏；~/.agt/logs/desktop_ops.log）
  wins / focus --title <关键词>                                     窗口列表/切换
  region_add --viewport "100,100,500,500"                          注册视觉区域（单参数=主帧像素矩形；模型只需认宽1280主帧，回执报裁剪像素尺寸）
  click --region r1 --x N --y N                                    区域内点击（裁剪局部像素 @1:1 零换算；move/drag/scroll 同款）
  regions / region_del r1 / region_del all                         列出/移除/清空区域（每步注入主帧+裁剪，用完即删）
坐标规范（三套路径互斥，优先级：区域裁剪 > 主帧像素 > 归一化；多套同给取优先者，返回文案注明）：
  · 区域裁剪：--region rN + --x/--y 为裁剪帧局部像素（原生1:1，量到多少传多少），须先 region_add，越界报错
  · 主帧像素：主帧等比缩到宽 1280（2026-12-26 修正契约），帧里量到的 (x,y) 直接传（内部 k=屏宽/1280）
  · 归一化：nx/ny 取值 0-1000（代看描述同刻度，x/y 独立比例锚定屏幕全幅，含边界钳制）——非视觉宿主用
修饰键 --mod：shift/ctrl/alt/win，+ 联合（如 ctrl+shift）——click=扩选/多选，drag=按住拖，scroll=ctrl缩放
区域回执只报主帧矩形 + 裁剪像素尺寸，不暴露桌面完整分辨率坐标；
region_add 归一化 --nx1..--ny2 仍兼容（非视觉宿主代看），视觉宿主首选 --viewport。
===CAPS_END==="""

USAGE = {"hotkey": "hotkey 后跟键名序列，如：hotkey ctrl alt tab",
         "click": "坐标三选一：--region + --x --y（区域裁剪1:1）/ --nx --ny（0-1000归一化）/ --x --y（主帧像素）。",
         "move": "坐标三选一：--region + --x --y（区域裁剪1:1）/ --nx --ny（0-1000归一化）/ --x --y（主帧像素）。",
         "drag": "坐标三选一：--region + --x1 --y1 --x2 --y2（区域裁剪1:1）/ --nx1 --ny1 --nx2 --ny2（0-1000归一化）/"
                 " --x1 --y1 --x2 --y2（主帧像素）。",
         "scroll": "坐标三选一同 click（坐标可全省=当前光标处）：--region + --x --y / --nx --ny / --x --y。",
         "seq": "每个子命令用引号包成一个参数，如：seq 「click --nx 500 --ny 300」 「wait --duration 1.5」 "
                "「click --nx 600 --ny 400」（≤10条，顺序执行首败即停，内层含引号换外层引号种类）。",
         "region_add": '首选 --viewport "x1,y1,x2,y2"（主帧像素，宽1280主帧里量到多少传多少）；'
                       "非视觉宿主可用 --nx1 --ny1 --nx2 --ny2（0-1000归一化）。"}


def _coerce(v, ty):
    if ty is bool:
        return str(v).lower() in ("1", "true", "yes", "on")
    if ty is int:
        return int(float(v))
    if ty is float:
        return float(v)
    return v


def _dispatch(line: str) -> str:
    """命令分发（所有早退路径的错误文案也由外层 run_command 统一记账）。"""
    try:
        toks = shlex.split(line or "")
    except ValueError as e:
        return f"[命令解析失败] {e}"
    if not toks:
        return "[空命令]"
    cmd, raw = toks[0], toks[1:]
    if cmd in INPUT_CMDS and not _armed():
        return (f"[已解除武装] {cmd} 被安全门拦截（桌面键鼠动作已暂停）——"
                "人工确认后执行 arm 恢复；只读命令（wins/regions/clip_r/cursor_position/audit/gate_status）仍可用。")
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


def run_command(line: str) -> str:
    """命令唯一入口：安全门 + 审计包裹（seq 子命令递归亦逐条记账）。"""
    try:
        toks = shlex.split(line or "")
    except ValueError:
        cmd = "?"
    else:
        cmd = toks[0] if toks else "?"
    result = _dispatch(line)
    _audit(cmd, line, result)
    return result


def main():
    _dpi_aware()   # 物理像素坐标空间（与 screen_capture.py 同款；见 _dpi_aware 文档）
    # 人工急停 CLI 直呼口：python server.py disarm|arm|status（无需连 stdin 服务进程，
    # 状态落盘跨进程共享——人可直接从终端一键暂停真桌面输入，agent 不能绕过）
    if len(sys.argv) > 1:
        arg = sys.argv[1].lower()
        if arg in ("arm", "disarm", "status"):
            print(run_command("gate_status" if arg == "status" else arg))
            return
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
