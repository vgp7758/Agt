"""background_tools.py —— 后台服务 + 定时调度工具（绑定 Agent）。

让 Agent 能：
  - 后台启动它写的长服务（后端服务等）做前后端联调，查日志/停止；
  - 定时/到点推送消息（静态文本，或到点执行某工具拿结果）自动触发自己跑一轮推理。

工厂 make_background_tools(agent) 仿 plan_tools.py / memory_tools.py 惯例，闭包绑定
agent.services / agent.scheduler。docstring 第一行是模型判断"该不该调"的依据。
"""
from __future__ import annotations

from tools import Tool


def make_background_tools(agent) -> list:
    """生成绑定到指定 Agent 的后台服务/调度工具。"""
    svc = agent.services
    sch = agent.scheduler

    def start_service(name: str, command: str, cwd: str = "", on_exit_wake: str = "notify",
                      on_exit_style: str = "tool", watch_tail: int = 0) -> str:
        """后台启动一个长运行的服务（不阻塞）。用于把你写的后端跑起来做联调，
        如 `python app.py` / `npm run dev` / `python -m http.server 8000`。
        启动后其状态会自动出现在每轮系统提示里；用 service_logs 看输出、stop_service 停止。
        name 自取一个易记的名字，command 是 shell 命令。
        watch_tail（用户提案 2026-10-07）：>0 时 bg_services 装配段对该服务额外附
        【最近 N 行 stdout 日志】——关键服务（帧服务/监控器）设 3~5，每步投影可见实况；
        0（默认）只显示状态行。零协议：不要求服务实现任何 /status，stdout 即状态。
        repl 服务判定（两种，或关系）：① 命名声明 repl: 前缀；② 交互自动判定——任何服务
        只要被 service_stdin 发过参数，即视为 REPL 语义。REPL 约定：MCP 式请求-响应
        （一次 stdin 对应一次 stdout），stdout 仅用于协议响应且保持简短，过程日志写文件
        不污染 stdout；每步投影会自动附带该服务的最新状态。
        on_exit_wake（自行退出时是否唤醒你处理，默认 notify=通知进 inbox——持久化、
        空闲时自动消费成轮、忙时排队到下一步边界；不打断进行中的轮）：
        notify=进 inbox 保证可见不丢；never=仅内存登记（最安静，无自然轮则看不到）；
        crash=异常退出(rc≠0)才唤醒+5分钟同名连续崩溃退避（防套娃，常驻关键服务建议）；
        always=任何退出都通知（notify 同义）。
        也可填一段自定义指令（非枚举的任意文本）：退出即通知，指令原文注入——
        你醒来直接看到自己启动时留的作业（如"查 result.txt 终局，报用户，先报结果等指示"）。
        on_exit_style（通知注入姿势，按实例可改，用户提案 2026-09-23）：
        tool(默认)=合成 stop_service 工具记录（启动参数+退出码+尾部日志，信息最全）；
        text=纯文本通知（轻量——仅 header+简要命令，不打工具记录）。"""
        ret = svc.start(name, command, cwd, on_exit_wake=on_exit_wake, on_exit_style=on_exit_style,
                        watch_tail=watch_tail)
        # 监听自动登记（用户提案 2026-10-16）：谁启的服务谁监听——子 Agent 起的服务退出时
        # 通知不再恒打主 Agent（marketplace 施工 worker 的 market-e2e-web 崩溃实锤）。
        # 主 Agent 启动（owner 空/即本实例）不登记——回退现行为自收。
        if ret.startswith("✅"):
            try:
                # get_bg_owner 返回 Agent【实例】（real_tools._tls.bg_owner）——取其 agent_id
                from real_tools import get_bg_owner
                _owner_agent = get_bg_owner()
                _owner_id = getattr(_owner_agent, "agent_id", "") if _owner_agent else ""
                # 本实例起的（owner 无/即自身）不登记——回退现行为自收
                if _owner_id and _owner_id != getattr(agent, "agent_id", "_main_"):
                    ret += "\n" + svc.add_watcher(name, _owner_id)
            except Exception:
                pass
        return ret

    def stop_service(name: str) -> str:
        """停止指定的后台服务（先 terminate，3 秒不退则 kill）。
        注意：服务【自行退出】时（非你主动 stop），系统也会以同名 stop_service 工具结果的形式，
        把退出码+尾部日志+启动参数回传唤醒你——那条记录是系统注入的、会标注"自行退出"。"""
        return svc.stop(name)

    def list_services() -> str:
        """列出所有后台进程：分两段——【后台服务】（start_service 创建：运行中 pid/已运行时长 或 已退出）
        +【后台任务】（run_python/run_shell 超时自动转后台的一次性任务：bg_id/工具名/状态/已跑时长）。"""
        base = svc.list()
        try:
            from real_tools import _bg_tasks
        except Exception:
            _bg_tasks = {}
        if not _bg_tasks:
            return base
        import time as _t
        rows = []
        for bid, t in _bg_tasks.items():
            state = ("运行中" if not t.get("finished") else
                     f"已停止 rc={t.get('returncode')}" if t.get("stopped") else
                     f"已结束 rc={t.get('returncode')}")
            rows.append(f"  {bid} [{t.get('name')}] {state}, 已跑 {int(_t.time()-t.get('started_at',0))}s")
        head = "" if base.endswith("\n") else "\n"
        return (f"{base}{head}后台任务 (run_python/run_shell 超时转后台, check_bg_task 查详情):\n"
                + "\n".join(rows))

    def check_bg_task(task_id: str = "") -> str:
        """查询 run_python/run_shell 超时自动转后台的一次性任务。不传 task_id = 列出全部
        （bg_id/工具名/运行状态/已跑时长）；传 task_id = 该任务状态 + 尾部输出（≤2000 字）。
        任务完成时系统会自动推送通知，本工具用于中途查进度、补看结果或 bg_id 丢失后枚举找回。"""
        import time as _t
        try:
            from real_tools import _bg_tasks
        except Exception:
            _bg_tasks = {}
        if not _bg_tasks:
            return "(无后台任务)"
        def _row(bid, t):
            state = ("运行中" if not t.get("finished") else
                     f"已停止 rc={t.get('returncode')}" if t.get("stopped") else
                     f"已结束 rc={t.get('returncode')}")
            return f"  {bid} [{t.get('name')}] {state}, 已跑 {int(_t.time()-t.get('started_at',0))}s"
        if not task_id:
            return f"后台任务 共 {len(_bg_tasks)} 个:\n" + "\n".join(_row(b, t) for b, t in _bg_tasks.items())
        t = _bg_tasks.get(task_id)
        if not t:
            return f"[错误] 后台任务 '{task_id}' 不存在。当前登记: {', '.join(_bg_tasks)}"
        state = ("运行中" if not t.get("finished") else
                 f"已停止 rc={t.get('returncode')}" if t.get("stopped") else
                 f"已结束 rc={t.get('returncode')}")
        out = "".join(t.get("output", []))
        return (f"[后台任务 {task_id}] [{t.get('name')}] {state}, "
                f"已跑 {int(_t.time()-t.get('started_at',0))}s, 累计 {len(t.get('output', []))} 行输出\n"
                f"尾部输出:\n{out[-2000:]}")

    def kill_bg_task(task_id: str = "") -> str:
        """终止 run_python/run_shell 超时转后台的一次性任务（先 terminate，3s 不退再 kill）。
        task_id 传具体 bg_id = 只杀该任务；留空 = 杀掉本 Agent 名下全部仍在运行的后台任务。
        已结束的任务跳过。用于"任务起错了/跑飞了要停掉"的场景——仅 check_bg_task 能查、
        此前没有任何工具能主动终止转后台进程（用户反馈"任务停不掉"）。"""
        import time as _t
        from real_tools import _bg_tasks, _graceful_kill
        targets = []
        if task_id:
            t = _bg_tasks.get(task_id)
            if not t:
                return (f"[错误] 后台任务 '{task_id}' 不存在。当前登记: "
                        f"{', '.join(_bg_tasks) or '(空)'}")
            if t.get("finished"):
                return f"「{task_id}」本就已结束（rc={t.get('returncode')}），无需终止。"
            targets.append((task_id, t))
        else:
            _aid = getattr(agent, "agent_id", "_main_")
            targets = [(bid, t) for bid, t in _bg_tasks.items()
                       if not t.get("finished") and t.get("owner", agent) is agent]
            if not targets:
                return "(本 Agent 名下无正在运行的后台任务)"
        killed = []
        for bid, t in targets:
            proc = t.get("proc")
            if proc is None or proc.poll() is not None:
                continue
            if _graceful_kill(proc):
                killed.append(bid)
                t["finished"] = True
                t["returncode"] = proc.returncode
                t["finished_at"] = _t.time()
                t["stopped"] = True
        return (f"🛑 已终止后台任务: {', '.join(killed)}" if killed
                else "(目标进程都已退出，无需终止)")

    def service_logs(name: str, lines: int = 50) -> str:
        """查看某个后台服务最近 N 行输出日志。name 是 start_service 时起的名字。"""
        return svc.logs(name, lines)

    def add_schedule(name: str, every_seconds: float = 0, at: str = "",
                     message: str = "", tool: str = "", tool_args: dict = None,
                     repeat: bool = None, code: str = "", deadline: str = "",
                     mode: str = "idle") -> str:
        """添加定时/到点任务，到时自动推送一条消息触发 Agent 跑一轮。
        触发方式：
        - every_seconds>0 = 每 N 秒（repeat 控制是否循环，默认循环）
        - at = 完整 ISO（如 '2026-07-20T17:30:00'，单次）或短格式 'HH:MM'（如 '17:30'，每日闹钟，
          repeat=False 则只响下一个该时刻一次；ISO + repeat=True 也可每日循环）
        - 【组合】（every_seconds + at 同给）＝ at 为首次触发时刻，之后每 every_seconds 循环一次
          （at 要求完整 ISO——含日期；at 已过去则自动对齐到下一个相位点立即起步）
        推送内容三选一：message = 静态文本；tool(+tool_args) = 到点执行该工具拿结果；
        code = 一段 Python 代码（2026-10-04·autonomous 融合）——【只认顶层 result 变量】：代码里
         `result = "..."`（字符串）即本次推送的消息；print/stdout 只进调试日志【不入消息】（进程级
         stdout 会被并发 CLI 输出污染，2026-10-23 三连实锤后停用）。result 为空该次静默（不注入）
         ——自主循环用 code 判断目标/进度，有话要说才赋值 result（赋值放 if 分支里，不满足即静默）。
        deadline（ISO，如 2026-10-05T18:00）＝截止：过期任务自动删除（取代旧 autonomous 的 end_time）。
        mode = 注入方式：idle（默认，busy 时排队等空闲）| immediate（busy 时打断当前轮，步边界插话注入——
        旧 autonomous 语义）| skip（busy 时放弃本次注入）。
        例：每 60 秒提醒 → add_schedule('tick', every_seconds=60, message='该检查进度了')；
        每日 9 点闹钟 → add_schedule('morning', at='09:00', message='早会时间')；
        10 点起每 5 分钟巡检 → add_schedule('watch', every_seconds=300, at='2026-09-18T10:00:00', message='巡检')；
        到点搜索 → add_schedule('news', at='2026-07-20T18:00:00', tool='web_search', tool_args={'query':'AI最新进展'})。"""
        tool_args = tool_args or {}
        if isinstance(tool_args, str):
            # 字符串宽容（2026-10-23 手动工具表单编辑路径：object 参数在表单里是 text 输入，
            # 提交的是 JSON 文本；LLM 偶尔也送字符串形态）——尝试解析，坏 JSON 降级空 dict
            import json as _json
            try:
                tool_args = _json.loads(tool_args) if tool_args.strip() else {}
            except Exception:
                tool_args = {}
        action = {"tool": tool, "args": tool_args} if tool else None
        if not message and not action and not code:
            return "[需提供 message / tool / code 之一作为推送内容]"
        dl = 0.0
        if deadline:
            from datetime import datetime as _dt
            try:
                dl = _dt.fromisoformat(str(deadline).replace("Z", "+00:00")).timestamp()
            except Exception as e:
                return f"[deadline 格式错误] 需 ISO 如 2026-10-05T18:00:00：{e}"
        if mode not in ("idle", "immediate", "skip"):
            return f"[mode 无效] {mode}（可选 idle | immediate | skip）"
        kw = dict(code=code, deadline=dl, mode=mode)
        if every_seconds > 0 and at:
            # 组合模式（2026-09-18·用户提案）：at 首触发 + 每 every_seconds 循环；at 须完整 ISO
            if "T" not in str(at):
                return ("[组合模式要求 at 为完整 ISO（含日期，如 2026-07-20T17:30:00）]"
                        "——每日闹钟短格式 HH:MM 请单独使用，不要配 every_seconds")
            return sch.add_interval_at(name, every_seconds, at, message=message, action=action,
                                       repeat=(True if repeat is None else bool(repeat)), **kw)
        if every_seconds > 0:
            return sch.add_interval(name, every_seconds, message=message, action=action,
                                    repeat=(True if repeat is None else bool(repeat)), **kw)
        if at:
            return sch.add_at(name, at, message=message, action=action, repeat=repeat, **kw)
        return "[需提供 every_seconds 或 at 之一作为触发方式]"

    def cancel_schedule(name: str) -> str:
        """取消指定名字(或 id)的定时任务。"""
        return sch.cancel(name)

    def list_schedules() -> str:
        """列出所有定时任务（触发方式/剩余时间/推送内容）。"""
        return sch.list()

    def service_stdin(name: str, message: str, expect: str = "", timeout: float = 10.0) -> str:
        """向后台服务的 stdin 发送一行文本（服务须为 REPL 型——如另一个 agt 实例/交互式 CLI/REPL）。
        用于驱动 start_service 启动的 agt：发任务 prompt、发 /restart 等命令。非 REPL 服务会忽略 stdin，无副作用。
        name 是 start_service 时起的名字；message 是要发送的一行文本。
        expect（用户提案 2026-10-07）：非空时等 stdout 出现该【正则】才返回——工具结果=写入后的
        新增输出（REPL 往返语义：写入后等响应，如发 Python 代码等 ">>>" 或结果文本回显）；
        timeout=等待上限秒（默认 10，超时也返回已收到的输出）。空=立即返回——**但 REPL 服务
        （曾被交互过的）自动走默认往返**：固定 5s 收集窗口，窗口内 stdout 全量带回（已出过
        输出且 0.6s 静默=响应收完则提前返回，秒回命令不傻等）。
        ⚠️ 通用提醒：REPL 命令的"受理回执"≠"任务完成"——长耗时命令真正的完成标记是
        命令专属的（读命令响应正文可找到），等长任务请显式传 expect=该标记 + 更长 timeout。"""
        return svc.send(name, message, expect=expect, timeout=timeout)

    def send_to_service(name: str, message: str) -> str:
        """[旧名别名] 见 service_stdin。"""
        return service_stdin(name, message)

    def wait_until(condition: str, timeout: float = 120.0, interval: float = 1.0) -> str:
        """阻塞轮询直到 condition 为真（返回"满足"+耗时+现场快照），或超时（返回"超时"+现场快照）。
        condition 是一段 Python 布尔表达式，跑在受限沙箱（无 builtins）里，只能用下面白名单：
          后台任务：task_done(id) / task_finished(id) 是否完成、task_running(id) 是否运行中、
                    task_rc(id) 返回码(未完成=None)、task_output(id) 全部输出串、
                    task_tail(id, n=20) 尾部输出、task_lines(id) 输出行数、task_count() 任务数；
          服务日志：service_log(name, lines=50) 日志串、service_has(name, pattern, lines=200) 正则命中；
          文件：    file_text(path, limit=20000) 内容、file_has(path, pattern) 正则命中、file_exists(path)；
          通用：    matches(pattern, text) 正则命中、has(pattern, text) 同义、len/int/float/str/bool/abs/min/max/round、
                    now() 时间戳、elapsed() 本次已等秒数。
        例：task_done("bg_123") and "完成" in task_output("bg_123")；
            service_has("web", "READY|listen")；file_has("result.txt", "SUCCESS")；
            task_rc("bg_1") == 0；len(task_output("bg_1")) > 100。
        ⚠️ 本工具会占住当前线程最多 timeout 秒——适合"同一轮里同步拿结果再往下做"；
        若只是想事后知道任务跑完，run_python/run_shell 完成时会【自动推通知】，不必轮询。
        表达式写错（语法/未知函数）立即报错返回，不会傻等到超时。"""
        import re as _re
        import time as _t
        from pathlib import Path as _Path

        def _tasks():
            try:
                from real_tools import _bg_tasks
                return _bg_tasks
            except Exception:
                return {}

        def _task(task_id):
            return _tasks().get(str(task_id))

        def _out(task_id):
            t = _task(task_id)
            return "".join(t.get("output", [])) if t else ""

        def _logs(name, lines=50):
            try:
                return svc.logs(str(name), int(lines))
            except Exception:
                return ""

        def _file_text(path, limit=20000):
            try:
                p = _Path(str(path)).expanduser()
                return p.read_text(encoding="utf-8", errors="replace")[:int(limit)] if p.is_file() else ""
            except Exception:
                return ""

        _t0 = _t.time()
        sandbox = {
            "task_done": lambda i: bool((_task(i) or {}).get("finished")),
            "task_finished": lambda i: bool((_task(i) or {}).get("finished")),
            "task_running": lambda i: not bool((_task(i) or {}).get("finished")),
            "task_rc": lambda i: (_task(i) or {}).get("returncode"),
            "task_output": _out,
            "task_tail": lambda i, n=20: _out(i)[-int(n):],
            "task_lines": lambda i: len((_task(i) or {}).get("output", [])),
            "task_count": lambda: len(_tasks()),
            "service_log": _logs,
            "service_has": lambda name, pat, lines=200: bool(_re.search(str(pat), _logs(name, lines))),
            "file_text": _file_text,
            "file_has": lambda path, pat: bool(_re.search(str(pat), _file_text(path))),
            "file_exists": lambda path: _Path(str(path)).expanduser().exists(),
            "matches": lambda pat, text: bool(_re.search(str(pat), str(text))),
            "has": lambda pat, text: bool(_re.search(str(pat), str(text))),
            "len": len, "int": int, "float": float, "str": str, "bool": bool,
            "abs": abs, "min": min, "max": max, "round": round,
            "now": _t.time, "elapsed": lambda: _t.time() - _t0,
        }
        cond = str(condition or "").strip()
        if not cond:
            return "[wait_until] condition 为空。示例：task_done(\"bg_123\") and \"完成\" in task_output(\"bg_123\")"
        try:
            timeout = max(0.0, float(timeout))
            interval = max(0.1, min(float(interval), 5.0))
        except Exception:
            return "[wait_until] timeout/interval 必须是数字（秒）"

        def _snapshot():
            rows = []
            for bid, t in _tasks().items():
                state = "完成" if t.get("finished") else "运行中"
                rows.append(f"{bid} [{t.get('name')}] {state} rc={t.get('returncode')} 输出{len(t.get('output', []))}行")
            return "; ".join(rows) or "无后台任务"

        # 立刻响应模式：插话到达时立即取消等待并返回（同 sleep 的 wake_on_message，
        # 但这里看的是 _interrupt_event——用户手动插话才置位，schedule immediate 不置位）。
        _immediate = (getattr(agent, "interrupt_mode", "boundary") == "immediate"
                      and getattr(agent, "_interrupt_event", None) is not None)

        _last = None
        while True:
            if _immediate and agent._interrupt_event.is_set():
                return (f"[wait_until] 🛑 用户插话打断等待（已等 {_t.time()-_t0:.1f}s，条件仍未满足）。"
                        f"插话已在上下文里，请先处理；仍要等可重新调用 wait_until。现场：{_snapshot()}")
            try:
                val = eval(cond, {"__builtins__": {}}, sandbox)
            except Exception as e:
                return (f"[wait_until] 表达式求值失败：{type(e).__name__}: {e}\n"
                        f"condition={cond!r}\n可用函数：task_done/task_running/task_rc/task_output/task_tail/task_lines/task_count、"
                        "service_log/service_has、file_text/file_has/file_exists、matches/has、len/int/str/bool、elapsed()")
            _last = val
            if val:
                return (f"[wait_until] ✅ 条件满足（等待 {_t.time()-_t0:.1f}s）：{cond}\n"
                        f"现场：{_snapshot()}")
            if _t.time() - _t0 >= timeout:
                return (f"[wait_until] ⏰ 超时 {timeout:.0f}s，条件仍为 False（最后求值={_last!r}）：{cond}\n"
                        f"现场：{_snapshot()}")
            _t.sleep(interval)

    def service_watch(name: str) -> str:
        """把当前实例加入某后台服务的监听名单（用户提案 2026-10-16）：服务退出时通知
        多播给所有监听者。默认谁启的服务谁监听（start_service 自动登记启动者）——
        本工具让其它 agent 实例也能关注别人起的关键服务（如子 Agent 监听主 Agent 的
        联调服务、主 Agent 监听子 Agent 起的临时服务）。"""
        return svc.add_watcher(name, getattr(agent, "agent_id", "_main_"))

    def service_unwatch(name: str) -> str:
        """移除当前实例对某服务的监听（见 service_watch）。全部监听移除后回退持有者自收。"""
        return svc.remove_watcher(name, getattr(agent, "agent_id", "_main_"))

    return [Tool(start_service), Tool(stop_service), Tool(list_services),
            Tool(service_logs), Tool(service_stdin), Tool(check_bg_task), Tool(kill_bg_task),
            Tool(wait_until, param_descriptions={
                "condition": ("Python 布尔表达式（受限沙箱）。可用：task_done(id)/task_running(id)/task_rc(id)/"
                              "task_output(id)/task_tail(id,n)/task_lines(id)/task_count()、"
                              "service_log(name,lines)/service_has(name,正则)、file_text(path)/file_has(path,正则)/file_exists(path)、"
                              "matches(正则,文本)/has(正则,文本)、len/int/float/str/bool、elapsed()。"
                              "例：task_done('bg_123') and '完成' in task_output('bg_123')"),
                "timeout": "最长等待秒数（默认 120；超时返回现场快照，不抛错）",
                "interval": "轮询间隔秒（默认 1，范围 0.1~5）",
            }),
            Tool(service_watch), Tool(service_unwatch),
            Tool(send_to_service, hidden=True),
            Tool(add_schedule,
                 param_descriptions={
                     "name": "任务名（唯一键，同名覆盖；cancel/list 用它索引）",
                     "every_seconds": "每 N 秒循环一次（与 at 同给=组合：at 为首触发相位起点）",
                     "at": "完整 ISO（2026-07-20T17:30:00，单次/组合首触发）或短格式 HH:MM（17:30，每日闹钟）",
                     "message": "推送内容①静态文本：到点注入给 Agent 的这条消息。支持 @file:相对路径 整值引用（读文件全文填入）",
                     "tool": "推送内容②到点执行工具：工具名（如 web_search）",
                     "tool_args": "推送内容②的参数对象（如 {\"query\": \"AI最新进展\"}）",
                     "code": "推送内容③Python 代码：触发时执行；【只认顶层 result 变量作为消息】（result='...' 即推送）；print/stdout 只进日志不入消息；result 为空该次静默",
                     "repeat": "是否循环（every_seconds 默认 True；at 短格式默认 True、ISO 默认单次）",
                     "deadline": "截止（ISO 如 2026-10-05T18:00）：过期任务自动删除",
                     "mode": "注入方式：idle（默认，Agent 忙时排队等空闲）/ immediate（忙时打断当前轮，步边界插话注入）/ skip（忙时放弃本次）",
                 },
                 param_schemas={
                     "mode": {"type": "string", "enum": ["idle", "immediate", "skip"]},
                 }),
            Tool(cancel_schedule), Tool(list_schedules)]
