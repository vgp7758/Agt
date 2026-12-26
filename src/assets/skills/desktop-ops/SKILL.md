---
name: desktop-ops
description: 桌面键鼠操作能力——鼠标点击/移动/拖拽、键盘按键/输入/组合键、剪切板读写、窗口列表/切换、画面帧截取、视觉区域放大裁剪（注册矩形随帧注入，区域内 1:1 零换算操作）（pyautogui + pygetwindow）
when_to_use: 需要操作本机 GUI（点击/输入/切窗/自动化桌面流程）的 Agent 装备；配合画面帧注入（image_feed）实现"看着屏幕操作"
assemblies:
  - position: after:steps
    ass:
      - image_feed: {tool: 'skill_command(name="desktop-ops", command="screen_capture")'}
---

# 桌面键鼠操作 SOP

本技能能力全量走 **stdin 服务**（server.py 行协议，2026-10-17 用户裁定：避免装配为工具）——
统一用 `skill_use("desktop-ops", "<命令>")` 调用，首次使用自动装备拉起服务。

命令表（CLI 风格，`--k v` 传参；文本含空格用引号）：

```
skill_use("desktop-ops", "click --nx 500 --ny 300 --mod shift")    # 按住修饰键点击（shift扩选/ctrl多选；--triple 三击选段落）
skill_use("desktop-ops", "click --x 500 --y 300")                 # 点击（帧像素路径，视觉宿主用）
skill_use("desktop-ops", "move --nx 500 --ny 300")                # 移动（悬停；也可 --x --y 帧像素）
skill_use("desktop-ops", "drag --nx1 100 --ny1 100 --nx2 600 --ny2 400")  # 拖拽（归一化；或 --x1 --y1 --x2 --y2 帧像素）
skill_use("desktop-ops", "key enter")                             # 单键（--presses 3 连按）
skill_use("desktop-ops", 'type "hello world"')                    # 输入文本（中文自动走剪切板）
skill_use("desktop-ops", "hotkey ctrl c")                         # 组合键（键名序列）
skill_use("desktop-ops", "scroll --direction down --amount 3")     # 滚动（坐标省略=光标处；--mod ctrl=缩放）
skill_use("desktop-ops", "hold_key win --duration 1.5")            # 按住键N秒（≤30s，保证释放）
skill_use("desktop-ops", "mouse_down")                            # 光标处按下鼠标（move+down+move+up=复合拖拽）
skill_use("desktop-ops", "wait --duration 2")                       # 原地等待（≤60s，返回后下一步投影带新帧）
skill_use("desktop-ops", 'seq "click --nx 500 --ny 300" "wait --duration 1.5" "click --nx 600 --ny 400"')  # 批量连续执行
skill_use("desktop-ops", "cursor_position")                        # 光标位置（屏幕/主帧/归一化三刻度）
skill_use("desktop-ops", "clip_r")                                # 读剪切板
skill_use("desktop-ops", "clip_w --text \"一段文字\"")                # 写剪切板（自动备份原内容，clip_restore 可恢复）
skill_use("desktop-ops", "clip_restore")                            # 恢复覆盖前的用户原剪切板
skill_use("desktop-ops", "disarm")                                 # 安全门急停：拦截所有键鼠输入动作（只读命令仍可用）
skill_use("desktop-ops", "arm")                                    # 恢复武装；gate_status 查状态
skill_use("desktop-ops", "audit --n 20")                           # 查看审计日志尾部（内容脱敏）
skill_use("desktop-ops", "wins")                                  # 窗口清单（标题|位置|前台标记）
skill_use("desktop-ops", "focus --title 记事本")                   # 按标题模糊切窗
skill_use("desktop-ops", 'region_add --viewport "100,100,500,500"')  # 注册视觉放大区域（主帧像素矩形，主帧量到多少传多少）
skill_use("desktop-ops", "click --region r1 --x 320 --y 96")       # 区域内点击（裁剪局部像素 1:1；move/drag/scroll 同款）
skill_use("desktop-ops", "region_del r1")                         # 移除区域（用完即删）；regions 列出 / region_del all 清空
```

画面帧由命令口提供：`screen_capture`（截屏 → 主帧等比缩到宽 1280 落盘 + 已注册区域从原生截图
裁 1:1 落盘，多行返回路径）——本技能 `assemblies:` 已声明 image_feed 帧源走它，装备时自动往宿主
`after:steps` 插画面帧段：视觉宿主每步看到 **主帧在前、区域裁剪随后**（按注册名排序）的帧组，
无需宿主 yml 手写 image_feed 段。也可 `skill_command("desktop-ops", "screen_capture")` 手动取帧。

操作对象是本机真实 GUI——键鼠动作会影响真实桌面。

## 坐标规范（重要）

坐标有三条路径，**按场景选一条**（多套同给时 区域 > 主帧像素 > 归一化，返回文案会注明）：

- **区域裁剪 `--region rN --x --y`（区域内操作首选）**：坐标是**区域裁剪帧里的局部像素**——
  原生 1:1，裁剪帧里量到多少就传多少，零换算。须先 `region_add --viewport` 注册；
  落点越界报错（区域路径仅限区域内操作）。
- **主帧像素 `--x --y`（视觉宿主用）**：主帧被等比缩放到宽 1280——你在主帧里
  看到的 (x, y) 就是命令要的坐标（画面像素），内部换算 k=屏宽/1280（y 同系数）。
- **归一化 `--nx --ny`（0-1000，非视觉宿主首选）**：取值为代看描述里的
  "坐标0-1000归一化"同款刻度——`x=值×屏幕宽/1000`、`y=值×屏幕高/1000`
  （x/y 独立比例锚定屏幕全幅，边界钳制）。**描述里给多少就传多少，零换算**。

三套都含 DPI 缩放（125%/150%）自动适配；不要自己乘缩放比，也不要混用多套刻度。
视觉宿主全程只需认主帧（宽 1280）与裁剪（回执报像素尺寸）两套刻度，不接触桌面完整分辨率。

## 工作循环

```
看（画面帧）→ 定位（坐标）→ 操作（skill_use 键鼠命令）→ 验证（下一步的帧）
```

每一步操作后，下一步的投影会带最新画面——**必须看新帧确认操作效果**，不要盲打。

## 区域放大（region）——看不清就圈出来

主帧为控 token 压到宽 1280，小字（侧栏文件名/标签页标题/状态栏）会糊。两步走：
**先在主帧上粗圈（矩形框住目标即可），再在裁剪里精确操作**——矩形歪十几像素不影响精度，
因为精度来自区域内 1:1 像素，不是矩形本身：

```
region_add --viewport "100,100,500,500"                   # 主帧像素矩形：模型在主帧里量到多少传多少
→ ✅ 已注册 r1：主帧(100,100)-(500,500) → 裁剪 648x432 @1:1
click --region r1 --x 320 --y 96                          # 精操作：r1 裁剪帧里量到多少点多少（局部像素，零换算）
region_del r1                                             # 用完即删！裁剪每步随主帧注入，挂着就是每步烧图片 token
```

- **主帧是唯一需要懂的坐标系**：主帧恒为宽 1280 等比缩放，模型不知道也不需要知道桌面完整分辨率；`--viewport` 单参数给主帧矩形，回执直接报裁剪像素尺寸（如 `648x432`）——裁剪比主帧矩形大，正是原生 1:1 放大的直观提示。
- 矩形**圈住目标即可无需精确**（粗定界）；精度来自区域内 1:1 像素，不是矩形本身。角点圈反自动扶正，越界自动按主帧钳制。
- 上限 **3 个区域**、裁剪长边 ≤**1280**（超限报错——缩小矩形或拆多个；大目标直接用主帧）。
- 帧序固定：**主帧在前、区域按注册名排序**——对号入座靠确定性顺序。
- 非视觉宿主（代看给 0-1000 归一化坐标）用 `region_add --nx1 --ny1 --nx2 --ny2`；区域裁剪纯为视觉宿主服务，不代看。

## 安全治理（真桌面操作护栏）

- **审计日志**：每条命令在 `~/.agt/logs/desktop_ops.log` 留一行（时间｜命令｜回执；seq 子命令逐条记账，2MB 自动轮转）。`clip_w/type` 文本与 `clip_r` 回执**脱敏不记**（可能含密码）。`audit --n 20` 查尾部。
- **arm/disarm 安全门**：`disarm` 后所有注入键鼠输入的命令（click/move/drag/scroll/mouse_down/up/key/hold_key/type/hotkey）一律拦截，只读命令（wins/regions/clip_r/cursor_position/audit/gate_status）与 `arm` 仍可用；状态落盘 `~/.agt/desktop_ops_armed.json`，**服务重启不会自动复武装**。人工急停也可终端直呼 `python .agent/skills/desktop-ops/server.py disarm`（不连 stdin 服务）。
- **剪切板备份**：`clip_w`（及中文 `type` 的粘贴路径）覆盖用户剪贴板前自动备份到 `~/.agt/desktop_ops_clipboard_backup.txt`，`clip_restore` 一键还原。

## 操作纪律

1. **看后操作**：任何键鼠动作前，确认目标在当前画面里可见；不可见先 `focus`（切窗）/ `hotkey win d`（回桌面）/ `hotkey alt tab`。
2. **操作后验证**：点击后看下一帧——生效了才继续；没生效换策略（坐标偏了/加载慢）。
3. **等待加载**：用 `wait --duration 2`（返回后下一步投影自带新帧——"等待"是真实动作而非口头承诺）；菜单→子项等强依赖序列优先 `seq "click ..." "wait --duration 1.5" "click ..."` 单次往返（首败即停，后续跳过）。
4. **文本输入**：中文/复杂文本优先 `clip_w --text ...` + `hotkey ctrl v`（绕开输入法拦截）；纯 ASCII 可直接 `type`。
5. **窗口定位优先 `focus --title`**（按标题模糊匹配），比点任务栏稳。
6. **失败降级**：坐标点击无效 2 次换 keyboard 路线（tab 导航 + enter）；窗口找不到用 `wins` 核对标题；滚动无效（某些应用吃键不吃滚轮）换 `key pagedown` / `key end`。
7. **区域三步法**：主帧里看不清小字 → `region_add` 圈住目标 → 裁剪帧里 1:1 操作并看下一帧验证 → 完事 `region_del`。每步注入 = 主帧 + N 裁剪，闲置区域及时删，不囤积。
