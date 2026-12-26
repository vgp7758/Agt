# -*- coding: utf-8 -*-
"""desktop-ops 命令口帧源：截全屏 → 输出主帧（宽1280）路径 + 区域裁剪（原生1:1）路径。

主帧契约（2026-12-26 修正）：主帧落盘前等比缩到宽 1280——server._scale 的
k=屏宽/1280 主帧像素路径依赖此约定；此前存原分辨率，1920 屏上主帧坐标点偏 50%。
区域裁剪（用户提案 2026-12-26）：读 ~/.agt/desktop_ops_regions.json 注册表
（stdin 服务 region_add 写入，矩形=屏幕物理像素），从原生截图直接裁剪落盘——
模型看到的就是原生像素，区域内操作零换算（Anthropic zoom 的持久注册表版）。
输出：第一行主帧路径，随后每行一个区域裁剪路径（按注册名排序）——
image_feed 帧提供者按行序全收（主帧在前），多帧一并注入投影尾部。
与 server.py 同一坐标空间：本进程也 _dpi_aware()（截图/矩形统一物理像素）。"""
import sys
from pathlib import Path

FRAME_W = 1280   # 与 server.FRAME_W 同值（主帧宽契约，两处勿单独改）


def _dpi_aware():
    """Windows DPI 感知（与 server.py 同款，详见其 _dpi_aware 文档）。"""
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)   # per-monitor（Win 8.1+）
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def main() -> int:
    _dpi_aware()
    import pyautogui
    out_dir = Path.home() / ".agt" / "snapshots"
    out_dir.mkdir(parents=True, exist_ok=True)
    native = pyautogui.screenshot()                    # 原生分辨率（DPI 感知 = 物理像素）——区域裁剪用，保持 1:1
    main_img = (native.resize((FRAME_W, int(native.height * FRAME_W / native.width)))
                if native.width != FRAME_W else native)
    main_path = out_dir / "desktop_ops_frame.png"
    main_img.save(str(main_path))                       # 主帧：宽1280 等比缩放（契约 + 控token + 避开视觉API边限）
    print(main_path)
    # 区域裁剪：注册表矩形（物理像素）从原生截图裁 1:1。读失败=无区域，主帧照常；
    # 脏数据/分辨率变更导致的越界矩形静默跳过（截不出不如不注入）。
    try:
        import json
        regs = json.loads((Path.home() / ".agt" / "desktop_ops_regions.json")
                          .read_text(encoding="utf-8"))
    except Exception:
        regs = {}
    if isinstance(regs, dict):
        for name in sorted(regs, key=lambda k: int(k[1:]) if k[1:].isdigit() else 999):
            r = regs[name]
            if not isinstance(r, dict):
                continue
            try:
                x1, y1 = max(0, int(r["x1"])), max(0, int(r["y1"]))
                x2, y2 = min(native.width, int(r["x2"])), min(native.height, int(r["y2"]))
            except Exception:
                continue
            if x2 - x1 < 2 or y2 - y1 < 2 or x1 >= native.width or y1 >= native.height:
                continue
            p = out_dir / f"desktop_ops_region_{name}.png"
            native.crop((x1, y1, x2, y2)).save(str(p))
            print(p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
