# -*- coding: utf-8 -*-
"""L3 单测：wait_until 工具（Python 表达式 condition + 受限沙箱 + 轮询/超时）。不连真实服务。"""
import sys, time, pathlib as _pl
sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1] / "src"))

import background_tools as bt
import real_tools

ok = fail = 0


def chk(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✅ {name}")
    else:
        fail += 1
        print(f"  ❌ {name}  {extra}")


class FakeSvc:
    def logs(self, name, lines=50):
        return "[ok] server READY on 8080\n" * 2


class FakeAgent:
    pass


a = FakeAgent()
a.services = FakeSvc()
a.scheduler = None
tools = {t.name: t for t in bt.make_background_tools(a)}
wait = tools["wait_until"].func

# 造两个后台任务：一个完成(rc=0)、一个运行中
real_tools._bg_tasks.clear()
real_tools._bg_tasks["bg_done"] = {
    "name": "run_python", "output": ["building...\n", "任务完成 结果=42\n"],
    "started_at": time.time(), "finished": True, "returncode": 0,
}
real_tools._bg_tasks["bg_run"] = {
    "name": "run_shell", "output": ["step 1\n"],
    "started_at": time.time(), "finished": False, "returncode": None,
}

print("== 1. 立即满足 ==")
r = wait('task_done("bg_done")', timeout=2, interval=0.1)
chk("task_done 命中", "满足" in r and "0.1" in r or "满足" in r, r[:80])
r = wait('task_done("bg_done") and "结果=42" in task_output("bg_done")', timeout=2, interval=0.1)
chk("布尔组合 + in 输出", "满足" in r, r[:80])
r = wait('task_rc("bg_done") == 0', timeout=2, interval=0.1)
chk("返回码比较", "满足" in r, r[:80])
r = wait('service_has("web", "READY")', timeout=2, interval=0.1)
chk("服务日志正则命中", "满足" in r, r[:80])
r = wait('matches("完成|done", task_tail("bg_done", 50))', timeout=2, interval=0.1)
chk("matches 正则 + tail", "满足" in r, r[:80])
r = wait('task_count() >= 2 and task_lines("bg_done") == 2', timeout=2, interval=0.1)
chk("数值函数组合", "满足" in r, r[:80])

print("== 2. 超时 ==")
r = wait('task_done("bg_run")', timeout=0.3, interval=0.1)
chk("未满足条件 → 超时（不抛异常）", "超时" in r and "bg_run" in r, r[:120])
chk("超时带现场快照（列出任务状态）", "运行中" in r and "完成" in r, r[:160])

print("== 3. 表达式错误立即返回 ==")
r = wait('task_done(', timeout=10, interval=0.1)
chk("语法错误立即报错（未等 10s）", "求值失败" in r, r[:100])
r = wait('evil_func("x")', timeout=10, interval=0.1)
chk("未知函数立即报错", "求值失败" in r, r[:100])
r = wait('__import__("os").system("echo pwn")', timeout=10, interval=0.1)
chk("沙箱无 builtins：__import__ 不可用", "求值失败" in r, r[:100])

print("== 4. 文件条件 ==")
tmp = _pl.Path(sys.argv[0]).parent / "_wait_fixture.txt"
tmp.write_text("hello\nRESULT: SUCCESS\n", encoding="utf-8")
r = wait(f'file_has("{tmp.as_posix()}", "SUCCESS")', timeout=2, interval=0.1)
chk("file_has 命中", "满足" in r, r[:80])
r = wait(f'file_exists("{tmp.as_posix()}")', timeout=2, interval=0.1)
chk("file_exists 命中", "满足" in r, r[:80])
tmp.unlink(missing_ok=True)

print("== 5. 轮询直到完成（模拟后台任务中途完成）==")
real_tools._bg_tasks["bg_late"] = {
    "name": "run_python", "output": ["start\n"],
    "started_at": time.time(), "finished": False, "returncode": None,
}
def finish_later():
    time.sleep(0.35)
    real_tools._bg_tasks["bg_late"]["finished"] = True
    real_tools._bg_tasks["bg_late"]["returncode"] = 0
    real_tools._bg_tasks["bg_late"]["output"].append("done\n")
import threading
threading.Thread(target=finish_later, daemon=True).start()
t0 = time.time()
r = wait('task_done("bg_late")', timeout=3, interval=0.1)
el = time.time() - t0
chk("轮询到任务完成后返回满足", "满足" in r, r[:100])
chk("耗时在合理区间（0.3~1.5s）", 0.3 <= el <= 1.5, str(el))

real_tools._bg_tasks.clear()
print(f"\n结果：{ok} 过 / {fail} 挂")
sys.exit(0 if fail == 0 else 1)
