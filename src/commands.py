"""commands.py —— REPL 内的斜杠命令（Step 8 强化，对应需求#1）。

支持 /name --flag value 位置参数 形式。命令分两类：
  - 会话/控制：/save /resume /list /show /reset /config /budget /help
  - 便捷快捷：/tank（打印当前坦克段位）
AgenTank 的具体操作（模拟/发布/挑战）仍作为工具由 Agent 自主调用，不做成命令。
"""
from __future__ import annotations

import json
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from session import Session, SESSIONS_DIR, list_sessions

if TYPE_CHECKING:
    from agent import Agent


@dataclass
class CommandContext:
    agent: "Agent"  # 提供 session / llm / base_system / max_steps / token_budget / cumulative_tokens
    work_q: object = None  # chat 主循环的 work_q（/web 启动服务时注入，让 WS 文本消息回流主循环）
    state: object = None  # chat 主循环的 state dict（含 busy）；/web 注入给 server，供 WS 文本按忙/闲路由

    @property
    def session(self) -> Session:
        return self.agent.session


class CommandRegistry:
    def __init__(self):
        self._cmds: dict[str, tuple[Callable, str, str]] = {}

    def register(self, name: str, handler: Callable, help_text: str = "", detail: str = ""):
        self._cmds[name] = (handler, help_text, detail)

    def dispatch(self, line: str, ctx: CommandContext) -> bool:
        """处理一行输入。返回 True=是命令 (已处理)，False=不是命令 (交给 Agent)。"""
        if not line.startswith("/"):
            return False
        try:
            parts = shlex.split(line[1:])
        except ValueError:
            parts = line[1:].split()
        if not parts:
            return False
        name = parts[0]
        if name not in self._cmds:
            print(f"❌ 未知命令 /{name}，输入 /help 查看可用命令")
            return True
        # /call 参数含 JSON（双引号/括号），shlex 会破坏引号 → 传原始字符串；
        # "cmd"（插件 cmd 提供，register_command 示例）同理：shell 命令的引号/管道/
        # 重定向须原样保真（且 shlex 的 POSIX 单引号在 Windows cmd.exe 是字面字符——
        # 2026-10-15 实测 echo 'x' 原样带引号输出）。特例按命令名匹配——插件命令同名
        # 同样命中；插件禁用后 dispatch 找不到命令自然报"未知命令"，特例无害
        if name == "call" or name == "cmd":
            rest = line[1:].split(None, 1)
            args = rest[1] if len(rest) > 1 else ""
        else:
            args = parts[1:]
        self._cmds[name][0](ctx, args)
        return True

    def print_help(self):
        """打印详细帮助：每条命令一行摘要 + 多行详细用法（有 detail 的展开）。"""
        print("\n" + "=" * 64)
        print("📋 可用命令（详细用法）")
        print("=" * 64)
        for name, (_, help_text, detail) in self._cmds.items():
            print(f"\n  /{name}")
            if help_text:
                print(f"    {help_text}")
            if detail:
                for line in detail.strip().split("\n"):
                    print(f"    {line}")
        print("\n" + "=" * 64)
        print("💡 提示：直接输入自然语言即可与 Agent 对话；斜杠命令用于会话管理/调试/配置。")
        print()


# ========== 参数解析 ==========

def _parse_args(args: list[str]) -> tuple[list[str], dict]:
    """把 ['--k','v', 'pos'] 拆成 (位置参数，{flag: value/True})。"""
    positional, flags = [], {}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            key = a[2:]
            if i + 1 < len(args) and not args[i + 1].startswith("--"):
                flags[key] = args[i + 1]
                i += 2
            else:
                flags[key] = True
                i += 1
        else:
            positional.append(a)
            i += 1
    return positional, flags


# ========== 命令实现 ==========

def _cmd_save(ctx: CommandContext, args):
    name = " ".join(_parse_args(args)[0]).strip() or None
    ctx.session.save(name)
    note = "（日常已自动落盘，本次手动改名另存）" if name else "（日常已自动落盘，本次强制再存一次）"
    print(f"✅ 已保存：{ctx.session.name}  (共 {len(ctx.session.turns)} 轮) {note}")


def _cmd_rename(ctx: CommandContext, args):
    new = " ".join(_parse_args(args)[0]).strip()
    if not new:
        print("用法：/rename <新会话名>（可含空格，如 /rename 我的 项目 笔记）")
        return
    try:
        old = ctx.session.name or "(未命名)"
        ctx.session.rename(new)
        print(f"✅ 会话已重命名：{old} → {ctx.session.name}")
        # 通知 WebUI 同步标题（CLI 无 on_event 时跳过）
        if getattr(ctx.agent, "on_event", None):
            try:
                ctx.agent.on_event({"type": "session_renamed", "name": ctx.session.name})
            except Exception:
                pass
    except ValueError as e:
        print(f"❌ {e}")


def _cmd_resume(ctx: CommandContext, args):
    name = " ".join(_parse_args(args)[0]).strip()
    if not name:
        print("用法：/resume <name>  （先用 /list 查看可用会话；名称可含空格）")
        return
    try:
        new_session = Session.load(name, llm=ctx.agent.llm, workspace=ctx.session.workspace)
    except FileNotFoundError as e:
        print(f"❌ {e}")
        return
    ctx.agent.set_session(new_session)
    print(f"✅ 已恢复会话：{name}")
    print(new_session.summary_str())


def _cmd_list(ctx: CommandContext, args):
    sessions = list_sessions()
    if not sessions:
        print("📁 暂无保存的会话（每轮会自动落盘；/save <name> 可改名另存）")
        return
    print(f"📁 已保存的会话（{len(sessions)} 个，按创建时间倒序）：")
    print("-" * 72)
    for s in sessions:
        name_display = s.get("name") or s.get("id")
        turns = s.get("turns", 0)
        sid = s.get("id")
        first = s.get("first")
        created = s.get("created_at")
        ts_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(created)) if created else ""
        mark = "⇢ " if s.get("branch") else ""
        print(f"  {mark}{name_display[:26]:<26} | {ts_str:<12} | {turns:>3}轮 | /resume {sid}")
        if first:
            print(f"  {'':<26} | 首轮：「{first}」")
    print("-" * 72)


def _cmd_branch(ctx: CommandContext, args):
    """从当前主线会话的某一轮分出记忆支线（用户提案 2026-10-08）。
    /branch <分支名> [轮号]——带主线前 N 轮的记忆做支线任务（B站视频/简历/其它repo协助等），
    支线新轮只写分支目录，不污染主线。/resume 主线名 回主线。"""
    from session import Session as _S, _read_events, _events_fingerprint
    # 语义化落档 flags（用户提案 2026-10-17）：/branch <名> [轮号] -repo <短名> -branch <分支名>
    # → 分支落 REPOS_DIR/<repo>/<branch>/sessions/<字母id>/（分支 root 自成"准 repo 目录"，
    # toollog/memories 等天然隔离）。单横线 flags 在此【局部】解析——不动 _parse_args
    # （它只认 --；改它会波及所有命令的 positional 语义）。
    repo_flag, branch_flag = None, None
    _rest, _i = [], 0
    while _i < len(args):
        _a = args[_i]
        if _a in ("-repo", "--repo") and _i + 1 < len(args):
            repo_flag = args[_i + 1]; _i += 2; continue
        if _a in ("-branch", "--branch") and _i + 1 < len(args):
            branch_flag = args[_i + 1]; _i += 2; continue
        _rest.append(_a); _i += 1
    positional = _rest
    if not positional:
        print("用法：/branch <分支名> [轮号] [-repo <repo短名> -branch <分支名>]\n"
              "     （不带轮号=继承主线全部记忆）\n"
              "例：/branch 项目社交卡片制作        —— 带主线全部记忆做支线（落本 repo 的 sessions/）\n"
              "    /branch 协助写简历 15           —— 只带主线前 15 轮的记忆\n"
              "    /branch 爬虫协助 -repo ProjB -branch dev  —— 落 REPOS_DIR/ProjB/dev/sessions/"
              "（跨 repo 语义化归档）")
        return
    # 最后一个参数是纯数字 → 轮号；其余拼成分支名（分支名可含空格）
    keep_turns = None
    if len(positional) >= 2 and positional[-1].isdigit():
        keep_turns = int(positional[-1])
        positional = positional[:-1]
    branch_name_raw = " ".join(positional).strip()
    branch_name = _S._sanitize_session_name(branch_name_raw)
    if not branch_name:
        print("❌ 分支名不能为空")
        return
    sess = ctx.session
    sdir = getattr(sess, "session_dir", None)
    if not sdir or not (sdir / "meta.json").exists():
        print("❌ 当前会话尚未落盘（无存档），先完成一轮对话再分叉")
        return
    # v3（2026-10-09 用户裁定：分支平铺化）——分支目录直接建在 sessions/ 根下（与主线平级，
    # 字母 id 全局唯一），分支关系只由 meta.branch.branch_of（单段父目录名）表达：
    #   一级分支：branch_of=<主线目录名>；支线上再分叉：branch_of=<父分支目录名>（链式逐层）。
    #   记忆合成（load 链式）不变；旧复合形态 "<主线>/branches/<名>" 由解析层兼容（迁移前残留）。
    is_branch = bool(getattr(sess, "branch_meta", None))
    from session import _sessions_root_of
    # 目标 root（2026-10-17 语义化落档）：带 -repo/-branch → REPOS_DIR/<repo>/<branch>/sessions/
    # （分支 root=准 repo 目录，sessions/ 判据天然命中，toollog/memories 等按分支自成一 root）；
    # 无 flags → 原 root（行为零变化）。origin 防同名异源：_origin.txt 记当前 workspace 真路径，
    # 已存在且不同 → 拒绝（两个不同 cwd 想落同一个 <repo>/<branch> 会互踩）。
    semantic_root = None
    if repo_flag and branch_flag:
        from session import REPOS_DIR as _RD
        _rk = _S._sanitize_session_name(str(repo_flag))
        _bk = _S._sanitize_session_name(str(branch_flag))
        if not _rk or not _bk:
            print("❌ -repo / -branch 名清洗后为空（非法字符全部被替换？）")
            return
        semantic_root = _RD / _rk / _bk / "sessions"
        try:
            semantic_root.mkdir(parents=True, exist_ok=True)
            origin_p = semantic_root.parent / "_origin.txt"
            cur_ws = str(Path(str(getattr(sess, "workspace", "") or Path.cwd())).resolve())
            if origin_p.exists():
                _old = origin_p.read_text(encoding="utf-8").strip()
                if _old and _old != cur_ws:
                    print(f"❌ 分支目录已属于其它工作区（origin={_old} ≠ 当前 {cur_ws}）"
                          f"——同名异源，拒绝分叉")
                    return
            else:
                origin_p.write_text(cur_ws, encoding="utf-8")
        except Exception as e:
            print(f"❌ 创建分支 root 失败：{e}")
            return
    sessions_root = semantic_root if semantic_root is not None else _sessions_root_of(sdir)
    base_events_p = sdir / "events.jsonl"                      # 继承源 = 当前会话自己的事件流
    if not base_events_p.exists():
        print("❌ 当前会话无 events.jsonl，无法分叉")
        return
    events = _read_events(base_events_p)
    total_turns = sum(1 for e in events if e.get("event") == "turn_end")
    if total_turns == 0:
        print("❌ 当前会话还没有已完成的轮次（支线上分叉需支线至少完成一轮），无可继承记忆")
        return
    if keep_turns is None or keep_turns >= total_turns:
        keep_turns = total_turns   # 不带轮号=全部（≥ 则钳到全部）
    # 轮号→行号：第 keep_turns 个 turn_end 所在行（1-based，含）
    n_lines = 0
    seen = 0
    for i, e in enumerate(events, 1):
        if e.get("event") == "turn_end":
            seen += 1
            if seen >= keep_turns:
                n_lines = i
                break
    base_events = events[:n_lines]
    # —— 分支 id（用户提案 2026-10-09）——
    # 分支 id：字母序 a/b/c/…/z/aa/ab…（_next_letter_id 最小未占用）——三轮裁定：
    # **分支目录名即 id 且平铺在根下**（sessions/b/、sessions/c/…），name 退为 meta 显示字段。
    # call_id 形态 = "<session_id>-N"（2026-10-09 四轮定稿）——目录名即前缀，无需另算。
    from session import _next_letter_id as _nli
    _existing_ids = set()
    try:
        for _d in sessions_root.iterdir():
            if _d.is_dir():
                _existing_ids.add(_d.name)   # 目录名即 id（含主线自己的）
    except Exception:
        pass
    bid = _nli(_existing_ids)
    # 建分支目录（根平铺，目录名=字母 id，生成保证唯一）+ meta.json（name 只做显示字段）
    bdir = sessions_root / bid
    try:
        bdir.mkdir(parents=True)
        cur_meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
    except Exception as e:
        print(f"❌ 创建分支失败：{e}")
        return
    import time as _t
    # branch_of：默认单段父引用（平铺：父目录名即分支关系）；语义化落档（跨 root）→
    # 存父 sdir 绝对路径（_resolve_base_dir 对绝对路径直达——跨 root 链解析的关键）。
    branch_of = sdir.name
    if semantic_root is not None:
        branch_of = str(sdir.resolve())
    # 显示链（list_sessions 用）：父链 ⇢ 当前会话名——支线分叉时完整链可见
    parent_chain = (sess.branch_meta or {}).get("display_chain") or (cur_meta.get("name") or sdir.name)
    display_chain = f"{parent_chain} ⇢ {sess.name or sdir.name}" if is_branch else str(parent_chain)
    bmeta = {
        "name": branch_name,
        "created_at": _t.time(),
        "system": cur_meta.get("system", ""),
        "recent_window_turns": cur_meta.get("recent_window_turns", 4),
        "max_steps_per_turn": cur_meta.get("max_steps_per_turn", 200),
        "branch": {
            "branch_of": branch_of,
            "inherit_lines": n_lines,
            "base_hash": _events_fingerprint(base_events),
            "display_chain": display_chain,
            "branch_id": bid,           # 字母序分支 id = 目录名（call_id 前缀 <sid>-N 即用它）
        },
        "saved_at": int(_t.time()),
    }
    if semantic_root is not None:
        # 语义化落档标记（跨 root 形态的 meta 层证据；list_sessions/寻址层据此识别）
        bmeta["branch"]["branch_root"] = f"{repo_flag}/{branch_flag}"
    (bdir / "meta.json").write_text(json.dumps(bmeta, ensure_ascii=False, indent=2), encoding="utf-8")
    src_desc = f"分支「{sess.name or sdir.name}」（链：{display_chain}）" if is_branch else f"主线「{sess.name or sdir.name}」"
    _dir_desc = (f"repos/{repo_flag}/{branch_flag}/sessions/{bid}" if semantic_root is not None
                 else f"sessions/{bid}")
    print(f"✅ 分支已创建：{src_desc} 前 {keep_turns}/{total_turns} 轮（events 前 {n_lines} 行）"
          f"→ 分支「{branch_name}」（id={bid}，目录 {_dir_desc}，调用 id {bid}-N）")
    # 立即加载分支并切换（同 /resume 路径——链式合载恢复全链记忆，counter 全局续号）
    try:
        new_session = _S.load(str(bdir / "meta.json"), llm=ctx.agent.llm,
                              workspace=sess.workspace)
    except Exception as e:
        print(f"❌ 分支加载失败：{e}")
        return
    ctx.agent.set_session(new_session)
    print(f"🌿 已切到分支：{branch_name}（基底链 {len(new_session.turns)} 轮 + 分支 0 轮）")
    print("   支线新内容只写分支目录；/resume <主线名> 随时回主线")


def _cmd_merge(ctx: CommandContext, args):
    """/merge [count] —— 把当前分支的最后 count 轮（默认全部自己轮）合并回顶层主线。
    记忆合流：轮 + 标准事件 + toollog 记录 append 到主线文件（call_id 带分支前缀
    m1000-c1…，全局唯一不撞主线）；工作区文件不动（分支改的就是当前盘面）；
    分支保留不删。主线 /resume 重载即见。"""
    from session import Session as _S, _read_events
    import json as _json, time as _t
    sess = ctx.session
    bm = getattr(sess, "branch_meta", None)
    if not bm:
        print("❌ 当前在主线（无分支）——/merge 只在分支上执行")
        return
    sdir = sess.session_dir
    own_ev_p = sdir / "events.jsonl"
    if not own_ev_p.exists():
        print("❌ 分支没有自己的轮（刚创建/未完成一轮），无可合并")
        return
    own = sum(1 for e in _read_events(own_ev_p) if e.get("event") == "turn_end")
    if own == 0:
        print("❌ 分支没有已完成轮，无可合并")
        return
    # 增量语义：branch.merged_turns = 已合回主线的自己轮数——本次从该处连续补齐
    # （不跳轮不留洞；重跑= 无新轮可合，天然幂等）。count = 本次最多合几轮（默认剩余全部）。
    merged_before = int((bm.get("merged_turns") or 0))
    remaining = own - merged_before
    if remaining <= 0:
        print(f"✅ 无新轮可合并（分支 {own} 轮已全部合回主线）")
        return
    count = int(args[0]) if args and args[0].isdigit() else remaining
    n = min(count, remaining)
    start = len(sess.turns) - own + merged_before     # 合成 turns 里本批起点
    sel = list(sess.turns[start:start + n])
    # 根主线目录（2026-10-09 平铺化）：branch_of 单段=父目录名（可能是分支）——沿链向上
    # 走到 meta 无 branch 字段的层即根主线；旧复合形态由 _resolve_base_dir 兼容。
    from session import _sessions_root_of, _resolve_base_dir
    sessions_root = _sessions_root_of(sdir)
    top_dir = _resolve_base_dir(sessions_root, bm.get("branch_of") or "")
    _hops = 0
    while top_dir is not None and _hops < 8:
        try:
            _m = json.loads((top_dir / "meta.json").read_text(encoding="utf-8"))
        except Exception:
            break
        if not (_m.get("branch") or {}):
            break   # 无 branch 字段 = 根主线
        _nxt = _resolve_base_dir(sessions_root, (_m.get("branch") or {}).get("branch_of") or "")
        if _nxt is None:
            break
        top_dir, _hops = _nxt, _hops + 1
    if top_dir is None or not (top_dir / "events.jsonl").exists():
        print("❌ 找不到根主线目录（branch_of 链解析失败）")
        return
    # ① 主线 events append 标准事件（与 _rewrite_persistence 同款生成逻辑）
    lines = []
    for t in sel:
        lines.append(_json.dumps({"event": "turn_start", "user": t.user_message,
                                  "images": t.images or []}, ensure_ascii=False))
        if t.snapshot_sha:
            lines.append(_json.dumps({"event": "snapshot", "sha": t.snapshot_sha,
                                      "git_head": getattr(t, "git_head", "") or ""},
                                     ensure_ascii=False))
        for st in t.steps:
            lines.append(_json.dumps({"event": "step", "reasoning": st.reasoning or "",
                                      "call_ids": [tc.call_id for tc in st.tool_calls],
                                      "changes": [[tc.call_id, tc.changed] for tc in st.tool_calls if tc.changed]},
                                     ensure_ascii=False))
        lines.append(_json.dumps({"event": "turn_end", "answer": t.answer or "",
                                  "answer_reasoning": t.answer_reasoning or "",
                                  "summary": t.summary or "", "changed": t.changed or [],
                                  "before_turn_hint": getattr(t, "before_turn_hint", "") or "",
                                  "merged_from": sess.name or sdir.name}, ensure_ascii=False))
    with open(top_dir / "events.jsonl", "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    # ② toollog：同 root 共享单文件免搬运（2026-10-09 四轮）。跨 root（2026-10-17 语义化落档：
    # 分支轮记录在 REPOS_DIR/<repo>/<branch>/sessions/toollog.jsonl，主线 root 看不到）→
    # 把分支记录 append 进主线 root 的 toollog——call_id 自带分支前缀（tb1-a-N）与主线
    # a-N 不撞；按 call_id 去重（增量 merge 重跑/多次合并不重复 append）。
    from session import _shared_toollog_path
    own_tl, top_tl = _shared_toollog_path(sdir), _shared_toollog_path(top_dir)
    moved = []
    if own_tl != top_tl and own_tl.exists():
        try:
            _have = set()
            if top_tl.exists():
                for _l in top_tl.read_text(encoding="utf-8").splitlines():
                    _l = _l.strip()
                    if _l:
                        try:
                            _have.add(_json.loads(_l).get("call_id"))
                        except Exception:
                            pass
            _new = []
            for _l in own_tl.read_text(encoding="utf-8").splitlines():
                _l = _l.strip()
                if not _l:
                    continue
                try:
                    if _json.loads(_l).get("call_id") in _have:
                        continue
                except Exception:
                    pass
                _new.append(_l)
            if _new:
                top_tl.parent.mkdir(parents=True, exist_ok=True)
                with open(top_tl, "a", encoding="utf-8") as f:
                    f.write("\n".join(_new) + "\n")
                moved = [len(_new)]
        except Exception as e:
            print(f"⚠️ 分支 toollog 合流失败（events 已合并，仅 call_id 详情可能查不到）：{e}")
    # ③ merged_turns 写回分支 meta（增量续合锚点——重跑无新轮，天然幂等）
    merged_now = merged_before + n
    bm["merged_turns"] = merged_now
    try:
        mp = sdir / "meta.json"
        _m = _json.loads(mp.read_text(encoding="utf-8"))
        _m.setdefault("branch", {})["merged_turns"] = merged_now
        _m["saved_at"] = int(_t.time())
        mp.write_text(_json.dumps(_m, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as _e:
        print(f"⚠️ merged_turns 写回分支 meta 失败（{_e}）——重跑可能重复合并，请手动检查")
    print(f"✅ 已合并 {n}/{own} 轮回主线「{top_dir.name}」（事件 {len(lines)} 行 · toollog 共享文件免搬运，"
          f"call_id 带前缀不撞主线）。\n   工作区文件未动（分支改的就是当前盘面）；分支保留。"
          f"→ /resume {top_dir.name} 重载主线即见")


def _cmd_recall(ctx: CommandContext, args):
    positional = _parse_args(args)[0]
    if not positional:
        print("用法：/recall <关键词>  在全部历史轮次里搜索，召回匹配轮的完整内容（不含思考过程）")
        return
    print(ctx.session.recall(" ".join(positional)))


def _cmd_show(ctx: CommandContext, args):
    name = " ".join(_parse_args(args)[0]).strip()
    if not name:
        print(ctx.session.summary_str())
        return
    try:
        s = Session.load(name, llm=ctx.agent.llm, workspace=ctx.session.workspace)
    except FileNotFoundError as e:
        print(f"❌ {e}")
        return
    print(s.summary_str())


def _cmd_reset(ctx: CommandContext, args):
    from session import Session  # 局部 import 避免循环
    from plan_tools import clear_active_plan
    ctx.agent.set_session(Session(
        system=ctx.agent.base_system, llm=ctx.agent.llm,
        recent_window_turns=ctx.agent.session.recent_window_turns))
    clear_active_plan(ctx.agent)       # 重置：连计划（id/active_plan 一并清）
    # 立即实体化新会话（用户实锤 2026-09-23：清空后发消息「并没有开一个新的 session」——新 Session
    # 此刻无目录无名，session 列表扫不到、events/toollog 未绑路径，要等首轮 _ensure_name 才落地；
    # 用户在下拉框看到的还是旧会话名）。此处不等首轮：建目录 + 绑持久化路径 + 落首份 meta.json
    # （name 字段由 save 兜底为 session_<ts>，不写回 self.name——首轮 LLM 自动命名仍会生效并覆盖）。
    try:
        ns = ctx.agent.session
        ns._bind_persistence_paths()
        ns.save()
    except Exception as e:
        print(f"⚠️ 新会话初始落盘失败（不影响使用，首轮后会自动重试）：{e}")
    print("🔄 已重置会话（历史、计划、自主模式均清空，system 保留）。")


def _to_bool(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _policy_cast(v):
    """fallback_policy 取值校验：只接受 sticky / reset。非法值抛异常由 apply_config 兜底报错。"""
    s = str(v).strip().lower()
    if s not in ("sticky", "reset"):
        raise ValueError(f"fallback_policy 只能是 sticky/reset，收到 {v}")
    return s


def _str_or_none(v):
    """非空字符串原样（去空白），空串→None。用于 reasoning_completer 等可空配置。"""
    s = str(v).strip()
    return s or None


# 可配置项：名字 -> (设在 agent 还是 agent.llm 上，类型转换)
# dump_projections 走特殊段（apply_config 内持久化 settings.json——子 Agent 构造时同读它跟随）
CONFIGURABLE = {
    "max_steps": ("agent", int),
    "token_budget": ("agent", int),
    "max_retries": ("llm", int),
    "temperature": ("llm", float),
    "enable_thinking": ("llm", _to_bool),
    "fallback_policy": ("llm", _policy_cast),
    "reasoning_completer": ("llm", _str_or_none),
    "dump_projections": ("agent", _to_bool),
}


def read_config(agent) -> dict:
    """读取所有可配置项的当前值。fallback_chain 以逗号分隔字符串展示。"""
    cfg = {k: getattr(agent if tgt == "agent" else agent.llm, k)
           for k, (tgt, _) in CONFIGURABLE.items()}
    base_chain = getattr(agent.llm, "_base_fallback_chain", [])
    eff_chain = getattr(agent.llm, "fallback_chain", [])
    cfg["fallback_chain"] = ",".join(base_chain) if base_chain else ""
    cfg["_effective_chain"] = " → ".join(eff_chain) if eff_chain else ""
    try:
        import real_tools
        cfg["tool_timeout"] = getattr(agent, "tool_timeout", None) or real_tools.TOOL_TIMEOUT
    except Exception:
        cfg["tool_timeout"] = 10
    cfg["max_level"] = agent.session.max_level
    cfg["max_effective_context_window"] = agent.llm.max_effective_context_window or 0
    # repos_dir（重定向只读展示——改法走 /config repos_dir <path> 或设置页；重启生效）
    try:
        import config as _cfg_rd
        cfg["repos_dir"] = str((_cfg_rd.load_runtime_settings() or {}).get("repos_dir") or "")
    except Exception:
        cfg["repos_dir"] = ""
    # 步距衰减参数（detail_base 存 settings.json；detail_step 全局字段已删——用户裁定 2026-09-15，
    # per-provider 只认模型卡片 detail_step，未填默认 0 不衰减）；detail_base 显示【实际生效值】——
    # 显式配置 > 窗口推导 > 1500，只显示 load_detail_base() 会把推导值误报成 1500
    try:
        import config as _cfg2
        cfg["detail_base"] = getattr(agent.session, "detail_base", _cfg2.load_detail_base())
        cfg["detail_base_source"] = ("显式" if _cfg2.load_detail_base_opt() else
                                     ("窗口推导" if getattr(agent.session, "max_effective_context_window", None) else "默认"))
        cfg["panic_context_window"] = _cfg2.load_panic_window()
        try:   # 实际生效值（三层链 2026-11-10：settings 显式 > 卡片 > 卡片窗口×2）
            _pw = agent.session.panic_window
            _src = ("settings显式" if _cfg2.load_panic_window_opt() else
                    ("卡片显式" if getattr(agent.llm, "profile_panic_window", None) else "卡片窗口×2"))
            cfg["panic_context_window_effective"] = f"{_pw:,}（{_src}）"
        except Exception:
            pass
        cfg["hook_timeout"] = _cfg2.load_hook_timeout()
        cfg["fold_deep_tools"] = _cfg2.load_fold_deep_tools()
        cfg["condense_history_reasoning"] = _cfg2.load_condense_history_reasoning()
        cfg["interrupt_mode"] = getattr(agent, "interrupt_mode", None) or _cfg2.load_interrupt_mode()
        cfg["tiering_mode"] = _cfg2.load_tiering_mode()
        cfg["enable_snapshots"] = _cfg2.load_enable_snapshots()
    except Exception:
        cfg["detail_base"] = 1500
        cfg["panic_context_window"] = 0
        cfg["hook_timeout"] = 300
        cfg["fold_deep_tools"] = False
        cfg["condense_history_reasoning"] = True
    # 统一辅助模型（存 settings.json；空=跟随主模型）：recap/RAG检索/工作流LLM默认共用
    cfg["utility_model"] = getattr(agent, "utility_model", "") or ""
    # NanoJev 意图服务（用户提案 2026-09-22；intent_nano 节点用；读盘直取——回填设置面板）
    try:
        import config as _cfg3
        _jev = _cfg3.load_jev_config()
        cfg["jev_base_url"] = _jev.get("base_url") or ""
        cfg["jev_api_token"] = _jev.get("api_token") or ""
    except Exception:
        cfg["jev_base_url"] = ""
        cfg["jev_api_token"] = ""
    return cfg


def apply_config(agent, values: dict) -> list:
    """应用一组配置（key->value），返回每项的结果文案列表。"""
    results = []
    # dump_projections 特殊段（2026-10-15）：实例值 + settings.json 双写——子 Agent 构造时读
    # settings 跟随（用户实锤：worker 施工几十步零转储文件——实例属性孤岛问题）。
    if "dump_projections" in values:
        v = values.pop("dump_projections")
        try:
            on = _to_bool(v)
            agent.dump_projections = on
            try:
                import config
                saved = config.load_runtime_settings(); saved["dump_projections"] = on
                config.save_runtime_settings(saved)
            except Exception as e:
                results.append(f"⚠️ dump_projections = {on}（实例已生效，settings 持久化失败：{e}）")
            else:
                results.append(f"✅ dump_projections = {on}（已存 settings.json；新建子 Agent 同步跟随）")
        except Exception:
            results.append(f"❌ dump_projections 值非法：{v}")
    # repos_dir 特殊段（用户提案 2026-10-15）：repos 数据根重定向（C 盘系统区 → 其它盘）。
    # 只改指向不搬家（迁移用户自理 robocopy）；运行中已开句柄不换根——重启后生效。
    if "repos_dir" in values:
        v = str(values.pop("repos_dir") or "").strip()
        try:
            if v:
                from pathlib import Path as _P
                p = _P(v)
                if not p.is_absolute():
                    results.append(f"❌ repos_dir 需绝对路径：{v}（未保存，原值不变）")
                else:
                    p.mkdir(parents=True, exist_ok=True)
                    import config
                    saved = config.load_runtime_settings()
                    saved["repos_dir"] = v
                    config.save_runtime_settings(saved)
                    from session import REPOS_DIR
                    results.append(f"✅ repos_dir = {v}（已存 settings.json；**重启后生效**——"
                                   f"当前进程根仍 {REPOS_DIR}；数据迁移：先停实例，robocopy 搬 "
                                   f"sessions/specs/plans/memories/rag 等子目录到新根，再启动）")
            else:
                import config
                saved = config.load_runtime_settings()
                saved["repos_dir"] = ""
                config.save_runtime_settings(saved)
                results.append("✅ repos_dir 已清空（回默认 ~/.agt/repos；重启后生效）")
        except Exception as e:
            results.append(f"❌ repos_dir 保存失败：{e}")
    # tool_timeout 特殊处理（用户裁定 2026-11-15：实例级化）——settings.json 存【出厂默认】：
    # 新 Agent 实例化时读它作初始值；保存同时更新当前交互 agent 的实例值（立即生效，只影响
    # 本 agent）。运行中 agent 各自可用 set_tool_timeout 独立调整（互不影响、不回写 settings）。
    if "tool_timeout" in values:
        v = values.pop("tool_timeout")
        try:
            if str(v).strip() in ("", "None"):
                results.append("⏭ tool_timeout 为空——未改动")
            else:
                t = int(str(v).strip())
                if not (1 <= t <= 7200):
                    results.append(f"❌ tool_timeout 需在 1~7200 之间：{v}")
                else:
                    agent.tool_timeout = t
                    try:
                        import real_tools as _rt_tmo
                        _rt_tmo.TOOL_TIMEOUT = t   # 模块级默认同步（无 Agent 上下文的调用方——钩子工作流/schedule
                        #  code/工作流直调 run_python——吃它；L2 实锤 2026-11-15：不同步则回退硬编码 10，
                        #  wiki_auto_query/skill_suggest 等长钩子全超时。与旧版全局行为对齐）
                    except Exception:
                        pass
                    import config
                    saved = config.load_runtime_settings(); saved["tool_timeout"] = t
                    config.save_runtime_settings(saved)
                    results.append(f"✅ tool_timeout = {t}s（本实例立即生效；已存 settings.json 作出厂默认——"
                                   f"仅新实例化 Agent 继承，运行中实例互不影响）")
        except Exception as e:
            results.append(f"❌ tool_timeout 值非法：{v}（{e}）")
    # enable_snapshots 特殊处理（用户提案 2026-09-30）：回溯快照开关，存 settings.json（每轮读盘，改完下轮生效）
    if "enable_snapshots" in values:
        v = values.pop("enable_snapshots")
        try:
            import config as _cfg_es
            _on = _cfg_es._to_bool_setting(v)
            _cfg_es.save_enable_snapshots(_on)   # 唯一写口：repo 级 .agent/snapshots_state.json
            results.append("✅ enable_snapshots = " + str(_on)
                           + ("" if _on else "（每轮不再打回溯快照，/rewind 不可用）")
                           + "（已存 .agent/snapshots_state.json，repo 级）")
        except Exception as e:
            results.append(f"❌ enable_snapshots 保存失败：{e}")
    # fallback_chain 特殊处理（用户裁定 2026-09-15「职责分开」）：
    #   • 这条链是【非 react 调用的实例链】：工作流 LLM/llm_call 节点、补全（reasoning_completer）、
    #     以及 utility_model 相关的短调用——它们的 client 就是从 settings 继承链的实例。
    #   • react 主调用有【自己的链】：只认 agent .yml 的 fallback 声明（Agent._react_chain），
    #     不受这里影响。主 Agent 未声明 = 无 react 回退（不继承这条）。
    if "fallback_chain" in values:
        v = values.pop("fallback_chain")
        chain = [m.strip() for m in str(v).split(",") if m.strip()]
        agent.llm._base_fallback_chain = chain
        # owned=True：本实例链已由用户显式指定，不再重读 settings 覆盖（否则切模型/PUT models 会被刷回）
        try:
            agent.llm._fallback_owned = True
        except Exception:
            pass
        agent.llm._rebuild_chain()
        try:
            import config
            saved = config.load_runtime_settings(); saved["fallback_chain"] = ",".join(chain); config.save_runtime_settings(saved)
        except Exception:
            pass
        eff = agent.llm.fallback_chain
        results.append(f"✅ 非 react 调用回退链 = {chain or '(空，无回退)'}"
                       + (f"\n  有效链（{agent.llm._user_model} 在首）：{' → '.join(eff)}" if eff else "")
                       + "\n  适用：工作流 LLM/llm_call、补全、utility 短调用；"
                         "react 主回退链由 agent .yml 的 fallback 单独声明（主 Agent 未声明=无回退）")
    # max_level：分档最高级别（设 session + 存 settings.json；改了清冻结缓存让其按新上限重算）
    if "max_level" in values:
        v = values.pop("max_level")
        try:
            ml = int(str(v).strip()) if str(v).strip() else 4
            if ml < 1:
                ml = 4
            agent.session.max_level = ml
            agent.session._frozen_renders.clear()
            try:
                import config
                saved = config.load_runtime_settings(); saved["max_level"] = ml; config.save_runtime_settings(saved)
            except Exception as e:
                results.append(f"⚠️ max_level 已设为 {ml}，但持久化失败：{e}")
            results.append(f"✅ max_level = {ml}（分档最高级别；已存 settings.json）")
        except Exception:
            results.append(f"❌ max_level 值非法：{v}")
    # tiering_mode：分档算法（用户提案 2026-10-10：默认空=保守压缩；steps=按步数固定阶梯）。
    # 切到 steps：max_level 钉 4（阶梯位置固定）+ 按阶梯规则从零重建当前 session 档位
    # （存量边界是旧算法形态，截断有警告不如重建干净）；切回保守：保留当前档位续跑
    # （边界是引擎通用状态）。两者都清冻结缓存。
    if "tiering_mode" in values:
        v = values.pop("tiering_mode")
        mode = str(v).strip().lower()
        if mode not in ("", "steps"):
            mode = ""
        try:
            import config
            saved = config.load_runtime_settings(); saved["tiering_mode"] = mode
            config.save_runtime_settings(saved)
            se = agent.session
            if mode == "steps":
                se.tiering_mode = "steps"
                se.max_level = 4
                se._tier_boundaries = se._recompute_steps_boundaries()   # 从零重建（fc 同步内置推进）
            else:
                se.tiering_mode = ""
                se.max_level = config.load_max_level()
            se._frozen_renders.clear()
            try:
                se.mark_system_dirty(f"tiering_mode → {mode or '默认'}")
            except Exception:
                pass
            results.append(f"✅ 分档算法 = {mode or '保守压缩（默认）'}（已存 settings.json + 即时生效；"
                           + ("当前 session 已按 steps 阶梯重建档位）" if mode == "steps" else "保留当前档位续跑）"))
        except Exception as e:
            results.append(f"⚠️ tiering_mode 设置失败：{e}")
    # max_effective_context_window：分档投影窗口（当前模型 llm+session + 存 models.json；0/空=关闭分档）
    if "max_effective_context_window" in values:
        v = values.pop("max_effective_context_window")
        try:
            win = int(str(v).strip()) if str(v).strip() else 0
            agent.llm.max_effective_context_window = win or None
            agent.session.max_effective_context_window = win or None
            agent.session._frozen_renders.clear()
            try:
                import config
                name = agent.llm.model_name
                if name in config.MODELS:
                    if win:
                        config.MODELS[name]["max_effective_context_window"] = win
                    else:
                        config.MODELS[name].pop("max_effective_context_window", None)
                    config.save_user_models(config.MODELS, config.DEFAULT_MODEL)
            except Exception as e:
                results.append(f"⚠️ max_effective_context_window 已设为 {win or '关闭'}，但持久化失败：{e}")
            results.append(f"✅ max_effective_context_window = {win or 'None（关闭分档→原窗口+摘要）'}（已存 models.json[{agent.llm.model_name}]）")
        except Exception:
            results.append(f"❌ max_effective_context_window 值非法：{v}")
    # 统一辅助模型（存 settings.json + 即时生效；空=跟随主模型）：
    # recap 总结 / RAG 检索 / reasoning 补全默认 / 工作流 LLM/意图节点默认 全走它
    if "utility_model" in values:
        v = values.pop("utility_model")
        try:
            import config
            um = str(v).strip()
            saved = config.load_runtime_settings()
            saved["utility_model"] = um
            # 旧字段并入后清掉（retrieval_model / recap_model 已废弃）
            saved.pop("retrieval_model", None)
            saved.pop("recap_model", None)
            config.save_runtime_settings(saved)
            agent.utility_model = um
            agent._utility_llm = None   # 清旧缓存槽（防旧读点用到 stale 实例）
            _invalidate_scenario_caches(agent)   # short-req/completer 等场景的旧键兼容链跟着 utility_model 变
            agent.retrieval_llm = agent.utility_client()
            results.append(f"✅ utility_model = {um or '（跟随主模型）'}"
                           "（recap/RAG检索/工作流LLM默认共用；已存 settings.json + 即时生效）")
        except Exception as e:
            results.append(f"⚠️ utility_model 设置失败：{e}")
    # hook_timeout：同步钩子工作流超时秒数（存 settings.json + 即时生效——_run_hooks 每次实时读）
    if "hook_timeout" in values:
        v = values.pop("hook_timeout")
        try:
            val = max(0, int(str(v).strip() or 300))
            import config
            saved = config.load_runtime_settings(); saved["hook_timeout"] = val
            config.save_runtime_settings(saved)
            results.append(f"✅ hook_timeout = {val or '0（不限时）'}s（已存 settings.json + 即时生效；async 钩子不受限）")
        except Exception as e:
            results.append(f"⚠️ hook_timeout 设置失败：{e}")
    # panic_context_window：轮内保命阀阈值（存 settings.json + 即时生效——_build 每次 build 实时读）
    # 0 = 跟随 max_effective_context_window；设高（如总窗口 80%）则 75%×win~panic 之间纯追加
    if "panic_context_window" in values:
        v = values.pop("panic_context_window")
        try:
            val = max(0, int(str(v).strip() or 0))
            import config
            saved = config.load_runtime_settings(); saved["panic_context_window"] = val
            config.save_runtime_settings(saved)
            results.append(f"✅ panic_context_window = {val or '0（跟随分档窗口）'}"
                           f"（已存 settings.json + 即时生效）")
        except Exception as e:
            results.append(f"⚠️ panic_context_window 设置失败：{e}")
    # fold_deep_tools：超深档工具调用整体折叠（存 settings.json + 即时生效——冻结缓存 key 含 fold 位，
    # 切换时清缓存让全部轮按新形态重渲染）
    if "fold_deep_tools" in values:
        v = values.pop("fold_deep_tools")
        try:
            val = _to_bool(v)
            import config
            saved = config.load_runtime_settings(); saved["fold_deep_tools"] = val
            config.save_runtime_settings(saved)
            agent.session._frozen_renders.clear()
            results.append(f"✅ fold_deep_tools = {val}"
                           + ("（超深档轮的工具调用折叠成一行标注，保留回复+reasoning 原文）" if val
                              else "（超深档轮按 max_level 逐调用残缺摘要）")
                           + "（已存 settings.json + 即时生效）")
        except Exception as e:
            results.append(f"⚠️ fold_deep_tools 设置失败：{e}")
    # condense_history_reasoning：历史轮 reasoning 瘦身（存 settings.json + 即时生效——冻结缓存
    # key 含瘦身位，切换时清缓存让全部轮按新形态重渲染；估算口径 _shape_weight_tables 也每次读开关）
    if "condense_history_reasoning" in values:
        v = values.pop("condense_history_reasoning")
        try:
            val = _to_bool(v)
            import config
            saved = config.load_runtime_settings(); saved["condense_history_reasoning"] = val
            config.save_runtime_settings(saved)
            agent.session._frozen_renders.clear()
            results.append(f"✅ condense_history_reasoning = {val}"
                           + ("（非当前轮的历史 reasoning 只保留最后一句；当前轮全量）" if val
                              else "（历史轮按档位 rcap 截断，档1 原样）")
                           + "（已存 settings.json + 即时生效）")
        except Exception as e:
            results.append(f"⚠️ condense_history_reasoning 设置失败：{e}")
    # interrupt_mode：插话响应模式（存 settings.json + 即时生效——主/子 Agent 都读同一个
    # config.load_interrupt_mode()，改完下一步即按新模式处理插话，无需重启）。
    if "interrupt_mode" in values:
        v = values.pop("interrupt_mode")
        try:
            val = str(v or "").strip().lower()
            if val not in ("boundary", "immediate"):
                raise ValueError(f"只能是 boundary / immediate，收到 {v!r}")
            import config
            saved = config.load_runtime_settings(); saved["interrupt_mode"] = val
            config.save_runtime_settings(saved)
            # 主 Agent 即时切换；子 Agent 构造时从盘读、无实例则下次读盘跟随
            setattr(agent, "interrupt_mode", val)
            results.append(f"✅ interrupt_mode = {val}"
                           + ("（边界响应：等当前步结束再带插话）" if val == "boundary"
                              else "（立刻响应：插话打断当前步/工具，LLM 取消后带插话重推）")
                           + "（已存 settings.json + 即时生效）")
        except Exception as e:
            results.append(f"⚠️ interrupt_mode 设置失败：{e}")
    # detail_base：每组基础字符数（存 settings.json + 改 toollog 模块变量即时生效）。
    # detail_step 全局字段已删（用户裁定 2026-09-15）：步距衰减只认模型卡片 detail_step（未填=0 不衰减）。
    # 收到 detail_step 时不再落盘，只提示去向。
    if "detail_step" in values:
        values.pop("detail_step")
        results.append("ℹ️ 全局 detail_step 已废弃：步距衰减改在【模型卡片】的 detail_step 配置"
                       "（未填默认 0=不衰减，字节稳定优先）")
    for _dk in ("detail_base",):
        if _dk in values:
            v = values.pop(_dk)
            try:
                val = int(str(v).strip()) if str(v).strip() else (1500 if _dk == "detail_base" else 15)
                import config, toollog
                saved = config.load_runtime_settings(); saved[_dk] = val; config.save_runtime_settings(saved)
                if _dk == "detail_base":
                    toollog.set_detail_params(base=val)
                    # Session 侧统一入口也失效（投影消费点全部走 session.detail_base；
                    # toollog 模块变量保留给 set_detail_params 旧路径，但不再是唯一真相）
                    try:
                        agent.session.invalidate_detail_base()
                    except Exception:
                        pass
                    results.append(f"✅ detail_base={val}（已存 settings.json + 即时生效；"
                                   f"当前投影生效值={getattr(agent.session, 'detail_base', val)}）")
                else:
                    toollog.set_detail_params(step=val)
                results.append(f"✅ {_dk} = {val}（已存 settings.json + 即时生效）")
            except Exception as e:
                results.append(f"⚠️ {_dk} 设置失败：{e}")
    # jev_base_url / jev_api_token：NanoJev 意图服务（用户提案 2026-09-22；intent_nano 节点用）。
    # 读盘惰性——intent_nano._jev_target 每次实时读 config.load_jev_config()，无需 setattr 即时生效
    # （此前两键落到下方 CONFIGURABLE 循环 → "❌ 未知配置"误报且面板重开为空，用户实锤 2026-09-22）。
    if "jev_base_url" in values or "jev_api_token" in values:
        try:
            import config
            saved = config.load_runtime_settings()
            if "jev_base_url" in values:
                saved["jev_base_url"] = str(values.pop("jev_base_url") or "").strip()
            if "jev_api_token" in values:
                saved["jev_api_token"] = str(values.pop("jev_api_token") or "").strip()
            config.save_runtime_settings(saved)
            _b = saved.get("jev_base_url") or "(未配 → 本机 8766 → LLM 降级)"
            results.append(f"✅ Jev 意图服务 = {_b}（已存 settings.json；intent_nano 节点下次调用即生效）")
        except Exception as e:
            results.append(f"⚠️ Jev 配置保存失败：{e}")
    for k, v in values.items():
        if k not in CONFIGURABLE:
            results.append(f"❌ 未知配置 {k}（可配置：{list(CONFIGURABLE)}）")
            continue
        tgt, cast = CONFIGURABLE[k]
        try:
            cv = cast(v)
        except Exception:
            results.append(f"❌ {k} 值非法：{v}")
            continue
        setattr(agent if tgt == "agent" else agent.llm, k, cv)
        results.append(f"✅ {k} = {cv}")
    return results


def _cmd_config(ctx: CommandContext, args):
    positional = _parse_args(args)[0]
    # scenarios 子命令（p_ea32ad4f 调用场景抽象层）：/config scenarios list|set|add|del
    if positional and positional[0].lower() == "scenarios":
        _config_scenarios(ctx, positional[1:])
        return
    if not positional:
        print("当前配置：")
        for k, v in read_config(ctx.agent).items():
            print(f"  {k} = {v}")
        print("用法：/config <key> <value> [<key> <value> ...]；可配置：" + " / ".join(CONFIGURABLE)
              + " / max_level / max_effective_context_window / scenarios（调用场景管理，/config scenarios 查看用法）")
        return
    if len(positional) % 2 != 0:
        print("❌ 参数须成对，如：/config max_steps 100 token_budget 100000")
        return
    values = {positional[i]: positional[i + 1] for i in range(0, len(positional), 2)}
    for line in apply_config(ctx.agent, values):
        print(line)


def _iter_live_agents(agent):
    """当前进程内所有活跃 Agent 实例（主 + 注册表中的子 Agent）——场景缓存失效用。"""
    seen, out = set(), []
    for a in [agent]:
        if a is not None and id(a) not in seen:
            seen.add(id(a)); out.append(a)
    reg = getattr(agent, "registry", None)
    for entry in (reg.list_all() if hasattr(reg, "list_all") else []):
        a = getattr(entry, "agent", None)
        if a is not None and id(a) not in seen:
            seen.add(id(a)); out.append(a)
    return out


def _invalidate_scenario_caches(agent) -> list:
    """场景表变更后清各 Agent 的场景 client 缓存（下次调用按新链惰性重建）。返回清过的 agent_id。"""
    cleared = []
    for a in _iter_live_agents(agent):
        cache = getattr(a, "_scenario_llms", None)
        if isinstance(cache, dict) and cache:
            cache.clear()
            cleared.append(getattr(a, "agent_id", "?"))
    # 工作流三件套的全局场景 client 缓存同步失效（llm_call 的 model=场景名）
    try:
        import real_tools as _rt, config as _cfg
        scen_names = set(_cfg.load_scenarios())
        for k in [k for k in getattr(_rt, "_WF_ALT_LLM_CACHE", {}) if k in scen_names]:
            _rt._WF_ALT_LLM_CACHE.pop(k, None)
    except Exception:
        pass
    return cleared


def _config_scenarios(ctx: CommandContext, args):
    """调用场景策略组管理（p_ea32ad4f）：settings.json 的 scenarios 键（单一真源 config）。
    /config scenarios                          列出全部场景（含有效链）
    /config scenarios set <名> [描述] <卡1,卡2,...>   设定/新建场景链（描述可省=保留原值）
    /config scenarios add <名> [描述] [卡1,卡2,...]   新增场景（已存在报错）
    /config scenarios del <名>                        删除场景（default 禁删）
    链写空串 = 跟随主模型；链中的卡片须是 models.json 已配置的模型名。"""
    import config
    sub = (args[0] if args else "list").lower()
    scen = config.load_scenarios()

    if sub == "list":
        print("调用场景（解析：场景名命中→其链；miss→default；无效卡片过滤；空链=跟随主模型；同名冲突场景优先）：")
        for k, v in scen.items():
            chain_disp = []
            for c in v["chain"]:
                chain_disp.append(c if c in config.MODELS else f"{c}✗")
            mark = ""
            if k in config.MODELS:
                mark = "  ⚠️ 与模型卡片同名（场景优先）"
            legacy = "  [兼容旧 utility_model]" if k in ("short-req", "completer") else ""
            valid = config.resolve_scenario(k)
            print(f"  {k}{mark}{legacy}")
            print(f"      描述: {v['desc'] or '（无）'}")
            print(f"      链: {' → '.join(chain_disp) if chain_disp else '（空=跟随主模型）'}"
                  + (f"   有效链: {' → '.join(valid) if valid else '（空=跟随主模型）'}" if v["chain"] else ""))
        return

    if sub == "set":
        rest = args[1:]
        if not rest:
            print("用法：/config scenarios set <名> [描述] <卡1,卡2,...>（链可空串=跟随主模型）")
            return
        name = rest[0]
        desc, chain_str = None, ""
        if len(rest) >= 3:
            desc, chain_str = rest[1], rest[2]
        elif len(rest) == 2:
            chain_str = rest[1]
        chain = [c.strip() for c in chain_str.split(",") if c.strip()]
        if name not in scen:
            print(f"❌ 场景 {name} 不存在（现有：{list(scen)}；用 add 新建）")
            return
        unknown = [c for c in chain if c not in config.MODELS]
        if desc is None:
            desc = scen[name]["desc"]
        scen[name] = {"desc": desc, "chain": chain}
        config.save_scenarios(scen)
        cleared = _invalidate_scenario_caches(ctx.agent)
        print(f"✅ 场景 {name} 链 = {' → '.join(chain) or '（空=跟随主模型）'}（已存 settings.json）"
              + (f"；已清 {len(cleared)} 个 Agent 的场景缓存即时生效" if cleared else ""))
        if unknown:
            print(f"  ⚠️ 卡片未配置：{unknown}（已照样保存，解析时自动跳过；设置页/模型配置加卡片后生效）")
        return

    if sub == "add":
        rest = args[1:]
        if not rest:
            print("用法：/config scenarios add <名> [描述] [卡1,卡2,...]")
            return
        name = rest[0]
        if name == "default":
            print("❌ default 出厂兜底不可新建（用 set 改它的链/描述）")
            return
        if name in scen:
            print(f"❌ 场景 {name} 已存在（用 set 改链）")
            return
        desc = rest[1] if len(rest) >= 2 else ""
        chain_str = rest[2] if len(rest) >= 3 else ""
        chain = [c.strip() for c in chain_str.split(",") if c.strip()]
        scen[name] = {"desc": desc, "chain": chain}
        config.save_scenarios(scen)
        cleared = _invalidate_scenario_caches(ctx.agent)
        print(f"✅ 新增场景 {name}（链 = {' → '.join(chain) or '（空=跟随主模型）'}；已存 settings.json"
              + (f"；已清 {len(cleared)} 个 Agent 的场景缓存" if cleared else "") + "）")
        unknown = [c for c in chain if c not in config.MODELS]
        if unknown:
            print(f"  ⚠️ 卡片未配置：{unknown}（解析时自动跳过）")
        return

    if sub == "del":
        name = args[1] if len(args) > 1 else ""
        if not name:
            print("用法：/config scenarios del <名>（default 禁删）")
            return
        if name == "default":
            print("❌ default 出厂兜底场景不可删除（可改链，不可删）")
            return
        if name not in scen:
            print(f"❌ 场景 {name} 不存在（现有：{list(scen)}）")
            return
        scen.pop(name)
        config.save_scenarios(scen)
        cleared = _invalidate_scenario_caches(ctx.agent)
        print(f"✅ 已删除场景 {name}（引用它的调用点自动回退 default；已清 {len(cleared)} 个 Agent 的场景缓存）")
        return

    print(f"❌ 未知子命令 {sub}；可用：list / set / add / del（/config scenarios 查看用法）")


def _cmd_budget(ctx: CommandContext, args):
    used = ctx.agent.cumulative_tokens
    budget = ctx.agent.token_budget
    pct = (used / budget * 100) if budget else 0
    print(f"💰 本次运行 token：已用 {used} / 预算 {budget} ({pct:.0f}%)")


def _cmd_stats(ctx: CommandContext, args):
    """LLM 调用可靠性统计（per-model：调用/成功/空/截断/错误/completer/tokens/均耗时）。
    默认看当前 session；`/stats all` 看本仓库全部 session 聚合。"""
    from llm_call_log import format_stats, load_all_calls
    from session import _repo_sessions_dir
    arg = (args or "").strip().lower()
    if arg == "all":
        records = load_all_calls(_repo_sessions_dir(ctx.agent.session.workspace))
        title = "LLM 调用统计（本仓库全部 session）"
    else:
        records = ctx.agent.session.llm_calls.all_records()
        title = f"LLM 调用统计（当前 session：{ctx.agent.session.name or '(未命名)'}）"
    print(format_stats(records, title))


def _cmd_reload_mcp(ctx: CommandContext, args):
    """断开并重连 MCP server，使代码修改后生效。无参数=全量重载两级配置。"""
    positional = _parse_args(args)[0]
    tool = next((t for t in ctx.agent.tools if t.name == "reload_mcp_server"), None)
    if tool is None:
        print("❌ reload_mcp_server 工具未注册（MCP 未启用）")
        return
    if not positional:
        # 全量重载（2026-09-18·用户提案）：断开全部 → 重读 repo .mcp.json + 全局 ~/.agt/mcp.json
        # → 重建全部 → 工具全量同步（新增/删除的 server 立即生效）
        print(tool.run(name=""))
        return
    print(tool.run(name=positional[0]))


def _cmd_model(ctx: CommandContext, args):
    import config
    MODELS = config.MODELS   # 用 config.MODELS（含 WebUI 热更新的用户模型），而非静态 models.py 兜底文件
    positional = _parse_args(args)[0]
    if not positional:
        print("可用模型（← 当前）:")
        for name, m in MODELS.items():
            cur = "  ← 当前" if name == ctx.agent.model_name else ""
            print(f"  {name}{cur}: {m.get('desc', '')}  [{m['model']}]")
        return
    name = positional[0]
    if name not in MODELS:
        print(f"❌ 未知模型 {name}，可用：{list(MODELS)}")
        return
    ctx.agent.switch_model(name, _user_initiated=True)
    m = MODELS[name]
    print(f"✅ 已切换到 {name}: {m['model']} @ {m['base_url']}")
    chain = getattr(ctx.agent.llm, "fallback_chain", [])
    if chain:
        print(f"  有效回退链：{' → '.join(chain)}")


def _cmd_workflows(ctx: CommandContext, args):
    """工作流管理：/workflows（列出） / /workflows reload（重载）"""
    from real_tools import WORKSPACE
    from workflow import workflows_info, refresh_workflow_tools

    sub = args[0].lower() if args else "list"
    if sub == "reload":
        ok, broken = refresh_workflow_tools(ctx.agent.tools, WORKSPACE, ctx.agent)
        print(f"🔄 已重载：{len(ok)} 个可用" + (f"，{len(broken)} 个失败" if broken else ""))
        for name, err in broken:
            print(f"  ⚠️ {name}: {err}")
        return

    items = workflows_info(WORKSPACE)
    if not items:
        print("📁 .agent/workflows/ 为空或不存在（放 Coze 画布 .json + .json.meta 即可）")
        return
    mark = {"ok": "✅", "warn": "⚠️", "error": "❌", "disabled": "⏸"}
    print(f"🧩 工作流（{len(items)} 个）：")
    for it in items:
        desc = f"（{it['description']}）" if it["description"] else ""
        print(f"  {mark.get(it['status'], '?')} {it['tool']}{desc}")
        if it["detail"]:
            print(f"      └ {it['detail']}")
    print("用法：/workflows reload  重新扫描注册")


def _cmd_memory(ctx: CommandContext, args):
    """/memory 长期记忆管理（跨 session，~/.agt/repos/<hash>/memories/）。
    子命令：overview(默认) / list / show / add / delete / search / semantic"""
    from longterm_memory import TYPES
    ltm = ctx.agent.ltm
    positional, flags = _parse_args(args)
    sub = positional[0].lower() if positional else "overview"

    if sub == "overview":
        print(ltm.overview())
        print("\n用法：/memory list [--type T] [--query Q] | show <id> | "
              "add --type T --title .. --content .. [--tags a,b] | delete <id> | search <词> | semantic")

    elif sub == "list":
        t = flags.get("type") or None
        q = flags.get("query") or None
        if isinstance(t, bool):
            t = None
        if isinstance(q, bool):
            q = None
        if t and t not in TYPES:
            print(f"❌ --type 只能是 {list(TYPES)}")
            return
        items = ltm.list(type_=t, query=q)
        if not items:
            print("(空；用 /memory add 记一笔，或让 Agent 自主 add_memory)")
            return
        for r in items:
            preview = r["content"][:60] + ("…" if len(r["content"]) > 60 else "")
            print(f"  [{r['id']}]({r['type']}) {r['title']}：{preview}")

    elif sub == "show":
        if len(positional) < 2:
            print("用法：/memory show <id>")
            return
        rec = ltm.get(positional[1])
        if not rec:
            print(f"❌ 找不到 {positional[1]}")
            return
        print(json.dumps(rec, ensure_ascii=False, indent=2))

    elif sub == "add":
        t, title, content = flags.get("type"), flags.get("title"), flags.get("content")
        # _parse_args 对裸 --flag 返回 True；缺值/未传都视为非法
        if not t or isinstance(t, bool) or not title or isinstance(title, bool) \
                or not content or isinstance(content, bool):
            print("用法：/memory add --type <semantic|episodic|procedural> --title <标题> --content <内容> [--tags a,b]")
            print('  多词参数请用引号包裹，如 --title "用户背景" --content "Unity 背景，转型 AI"')
            return
        if t not in TYPES:
            print(f"❌ --type 只能是 {list(TYPES)}")
            return
        tags_val = flags.get("tags", "")
        if isinstance(tags_val, bool):
            tags_val = ""
        tag_list = [x.strip() for x in str(tags_val).split(",") if x.strip()]
        res = ltm.add(t, title, content, tag_list, origin_session=ctx.session.name)
        verb = "更新" if res["action"] == "updated" else "记录"
        print(f"✅ 已{verb} [{res['id']}]「{title}」")

    elif sub == "delete":
        if len(positional) < 2:
            print("用法：/memory delete <id>")
            return
        ok = ltm.delete(positional[1])
        print(f"🗑️ 已删除 {positional[1]}" if ok else f"❌ 找不到 {positional[1]}")

    elif sub == "search":
        rest = positional[1:]
        if not rest:
            print("用法：/memory search <关键词>")
            return
        hits = ltm.search(" ".join(rest), limit=15)
        if not hits:
            print("(无匹配)")
            return
        print(f"找到 {len(hits)} 条：")
        for r in hits:
            preview = r["content"][:60] + ("…" if len(r["content"]) > 60 else "")
            print(f"  [{r['id']}]({r['type']}) {r['title']}：{preview}")

    elif sub == "semantic":
        block = ltm.static_block()
        print(block or "(semantic 与 procedural 均为空，暂无始终注入内容)")

    else:
        print(f"❌ 未知子命令 {sub}；可用：list / show / add / delete / search / semantic")


def _cmd_logs(ctx: CommandContext, args):
    """/logs [N]  打印当前 session 日志文件（<name>.log）的尾部 N 行，默认 30。"""
    from log import session_log_path
    n = 30
    if args and args[0].isdigit():
        n = int(args[0])
    name = ctx.session.name
    if not name:
        print("(当前 session 还没命名，首轮完成后才生成 <name>.log)")
        return
    p = session_log_path(ctx.session.workspace, name)
    if not p.exists():
        print(f"(日志文件不存在：{p.name}；本轮可能还在内存缓冲，首轮完成后落盘)")
        return
    lines = p.read_text(encoding="utf-8").splitlines()
    tail = lines[-n:] if len(lines) > n else lines
    print(f"📜 {p.name}（共 {len(lines)} 行，显示尾 {len(tail)} 行）：")
    for line in tail:
        print(line)


def _cmd_download(ctx: CommandContext, args):
    """/download [list|<name> [dir] [--force]]  下载随包资产（工作流/mcp/脚本）。"""
    from download import list_assets, download_asset
    positional, flags = _parse_args(args)
    force = bool(flags.get("force"))
    if not positional or positional[0] == "list":
        items = list_assets(workspace=ctx.session.workspace)
        if not items:
            print("(无随包资产)")
            return
        print(f"📦 随包资产（{len(items)} 项）：")
        for a in items:
            mark = "✅已在本机" if a.get("exists") else "⬇可下载"
            print(f"  [{mark}] {a['name']} ({a['type']}) — {a['desc']}")
        print("用法：/download <name> [dir] [--force]  （name 来自上面清单）")
        return
    name = positional[0]
    target = positional[1] if len(positional) > 1 else None
    print(download_asset(name, target_dir=target, force=force, workspace=ctx.session.workspace))


def _cmd_marketplace(ctx: CommandContext, args):
    """/marketplace [--type T]  官方精选市场清单（按类型分组 + 已装态）。"""
    from market import marketplace_items, _TYPE_LABELS, _GLOBAL_DIRS
    _, flags = _parse_args(args)
    t = flags.get("type")
    items = marketplace_items(workspace=ctx.session.workspace)
    if t:
        items = [x for x in items if x.get("type") == t]
    if not items:
        print("(市场清单为空或类型无匹配)")
        return
    total = len(items)
    done = sum(1 for x in items if x.get("installed"))
    print(f"🛒 官方精选市场（{total} 项，已装 {done}）")
    marks = {"repo": "✅已装·repo", "global": "✅已装·全局", "both": "✅已装·双层"}
    order = list(_TYPE_LABELS.items())
    for type_key, label in order:
        group = [x for x in items if x.get("type") == type_key]
        if not group:
            continue
        gtag = "（支持 --global）" if type_key in _GLOBAL_DIRS else ""
        print(f"\n【{label}】{len(group)} 项{gtag}")
        for x in group:
            mark = marks.get(x.get("installed_scope", ""), "⬇ ")
            miss = " ⚠随包缺失" if not x.get("available") else ""
            print(f"  [{mark}] {x['name']} v{x.get('version', '1.0')} — {x['desc']}{miss}")
    print("\n用法：/install <name> [--force] [--global]  安装（已存在不覆盖；--global 落全局层）")
    print("      /uninstall <name>           卸载（卸实际已装层；双层全卸）")
    print("      /plugins move <name> [--to repo] [--force]  已装插件层间转移（/market 页也可点按钮）")
    print("      /marketplace --type workflow  只看某类（workflow/agent_decl/plugin/skill/tool）")


def _cmd_install(ctx: CommandContext, args):
    """/install <name> [--force] [--global]  从市场安装（默认 repo；--global 落 ~/.agt）。"""
    from market import install
    positional, flags = _parse_args(args)
    if not positional:
        print("用法：/install <name> [--force] [--global]   （/marketplace 查看清单）")
        return
    scope = "global" if flags.get("global") else "repo"
    print(install(positional[0], force=bool(flags.get("force")),
                  workspace=ctx.session.workspace, scope=scope))


def _cmd_uninstall(ctx: CommandContext, args):
    """/uninstall <name>  卸载市场条目（只删索引声明的 installed 路径）。"""
    from market import uninstall
    positional, _ = _parse_args(args)
    if not positional:
        print("用法：/uninstall <name>   （/marketplace 查看清单）")
        return
    print(uninstall(positional[0], workspace=ctx.session.workspace))


def _cmd_skills(ctx: CommandContext, args):
    """/skills  三层技能清单（repo 本地 / 全局已激活 / 外部 ~/.agents/skills 免激活）+ 全局未激活项。"""
    from agent_config import skills_listing
    print(skills_listing(ctx.session.workspace))


def _cmd_skill_equip(ctx: CommandContext, args):
    """/skill_equip <技能名>  装备技能（server.py 常驻服务 + services 依赖拉起 + 装配清单冻结应用）。
    与 agent_config.skill_equip 同源（模型工具口 / 斜杠命令口双入口同一实现）。"""
    from agent_config import skill_equip
    positional, _ = _parse_args(args)
    if not positional:
        print("用法：/skill_equip <技能名>   （重复装备=replace；卸载 /skill_unequip <名>）")
        return
    print(skill_equip(positional[0]))


def _cmd_skill_unequip(ctx: CommandContext, args):
    """/skill_unequip <技能名>  卸载技能（撤插段/钩子 + 停自有服务 + 清登记；重启即全卸）。"""
    from agent_config import skill_unequip
    positional, _ = _parse_args(args)
    if not positional:
        print("用法：/skill_unequip <技能名>   （装备登记纯内存——重启即隐式全卸，无持久清单）")
        return
    print(skill_unequip(positional[0]))


def _cmd_feedback(ctx: CommandContext, args):
    """/feedback [类型] <内容>  提交反馈给作者（bug/建议/问题/赞美），类型可选默认「建议」。
    不带参数显示用法 + 作者联系方式。反馈本地保存，作者配了 webhook 则同时推送到飞书。"""
    from feedback import submit_feedback, VALID_KINDS, author_contact_str
    if not args:
        print("用法：/feedback [类型] <反馈内容>")
        print("  类型可选（默认「建议」）：" + " / ".join(VALID_KINDS))
        print('  示例：/feedback bug 工作流调试页白屏')
        print('        /feedback 希望支持 Mermaid 图渲染')
        contact = author_contact_str()
        if contact:
            print(f"  直接联系作者：{contact}")
        return
    # 首词若是合法类型，吃掉作类型；否则整体当内容、类型默认「建议」
    if args[0] in VALID_KINDS:
        kind, content = args[0], " ".join(args[1:])
    else:
        kind, content = "建议", " ".join(args)
    print(submit_feedback(kind, content, agent=ctx.agent))


def _coerce(v):
    """把命令行字符串粗略转成配置值：bool / int / 逗号 list / 其余字符串。"""
    s = str(v).strip()
    low = s.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if "," in s:
        return [x.strip() for x in s.split(",") if x.strip()]
    if s.lstrip("-").isdigit():
        return int(s)
    return s


# ========== 内嵌 Web 服务（/web） ==========

def _cmd_web(ctx: CommandContext, args):
    """/web [start] [port] | stop | status —— 按需启停内嵌 Web 服务。
    无参或 start：启动（默认 8000）+ 自动开浏览器 + 打印本机/局域网地址。
    /web 9000 或 /web start 9000：指定端口；/web stop：释放端口；/web status：查状态。"""
    from server import start_server, stop_server, server_status, open_browser, lan_urls
    ws = ctx.session.workspace
    sub = args[0].lower() if args else "start"

    if sub == "stop":
        ok, msg = stop_server()
        print(("🛑 " if ok else "⚠️ ") + msg)
        return
    if sub == "status":
        st = server_status()
        if not st["running"]:
            print("服务未运行")
        else:
            print(f"服务运行中 @ 0.0.0.0:{st['port']}")
            print(f"  本机:   {st['local_url']}")
            print(f"  局域网: {', '.join(st['lan_urls'])}")
            if st.get("error"):
                print(f"  错误: {st['error']}")
        return

    if ctx.work_q is None:
        print("⚠️ 此命令需在 CLI（chat 主循环）启动；Web 端无需再启动服务。")
        return
    # 启动（默认端口）
    port = 8000
    if sub.isdigit():
        port = int(sub)
    if len(args) >= 2 and args[1].isdigit():
        port = int(args[1])
    ok, msg = start_server(agent=ctx.agent, work_q=ctx.work_q,
                           mcp_mgr=getattr(ctx.agent, "mcp_mgr", None),
                           workspace=ws, port=port, state=getattr(ctx, "state", None))
    if not ok:
        print(f"❌ {msg}")
        return
    print(f"✅ {msg}")
    print(f"  本机:   http://127.0.0.1:{port}/")
    print(f"  局域网: {', '.join(lan_urls(port))}")
    print("  （局域网内任何设备可连并驱动 Agent，仅在可信网络使用；/web stop 释放端口）")
    open_browser(port)


# ========== 快照回溯（/snapshot） ==========

def _cmd_snapshot(ctx: CommandContext, args):
    """/snapshot list | restore <序号|sha> —— 工作区文件快照回溯（检查点）。
    每轮对话开始前自动打一个快照；restore 回到该快照之前（截断对话 + 还原文件树）。"""
    from chat import get_snapshot_list, restore_snapshot
    positional = _parse_args(args)[0]
    sub = positional[0].lower() if positional else "list"
    if ctx.agent.snapshot_manager is None:
        print("（快照未启用）")
        return
    items = get_snapshot_list(ctx.session)   # 按时间正序（旧→新）

    if sub in ("list", "ls"):
        if not items:
            print("（暂无快照点；每轮对话开始时会自动打一个快照）")
            return
        print(f"📸 快照点（{len(items)} 个，序号大的=最近）：")
        for n, it in enumerate(items, 1):
            msg = (it["user_message"] or "").replace("\n", " ")[:40]
            print(f"  #{n}  {it['sha'][:10]}  「{msg}」")
        print("用法：/snapshot restore <序号|sha>")
        return

    if sub == "restore":
        if len(positional) < 2:
            print("用法：/snapshot restore <序号|sha> [--git reset]")
            return
        # --git reset：检查点后有 git 提交时的处置（默认拦截；reset=真仓库 HEAD 一并退到检查点时刻）
        git_policy = "reset" if ("--git" in args and "reset" in args) or "--git-reset" in args else "block"
        key = positional[1]
        sha = None
        if key.isdigit():
            n = int(key)
            if 1 <= n <= len(items):
                sha = items[n - 1]["sha"]
        if sha is None:
            matches = [it["sha"] for it in items if it["sha"].startswith(key)]
            if len(matches) == 1:
                sha = matches[0]
            elif not matches:
                print(f"❌ 找不到快照 {key}")
                return
            else:
                print(f"❌ 前缀 {key} 匹配多个快照，请用更长的前缀或序号")
                return
        try:
            target = restore_snapshot(ctx.agent, sha, git_policy=git_policy)
        except Exception as e:
            print(f"❌ 回溯失败：{e}")
            return
        if target is None:
            print("❌ 回溯未生效（对话中找不到该快照点）")
        else:
            print(f"✅ 已回溯到该快照之前（截掉的轮：「{target[:60]}」）")
        return

    print(f"❌ 未知子命令 {sub}；可用：list / restore")


def _cmd_rewind(ctx: CommandContext, args):
    """/rewind [count] [--soft] [--git reset] —— 回溯到 count 个 turn 之前，count 默认 1。
    默认：撤销对话 + 工作区文件改动（依赖每轮自动打的工作区快照，回到指定轮【发送前】状态）。
    -soft：只回滚会话，不回滚仓库——该轮产生的代码/文件改动全部保留（对话截断，仓库/HEAD 不动）。"""
    from chat import restore_snapshot, rewind_session_only
    # 快照未启用不再直接拒绝（2026-12-17 用户提案）：降级为仅回溯会话（截断对话，
    # 不动文件/git）——下方 sha 缺失分支统一走该降级。
    _snap_off = getattr(ctx.agent, "snapshot_manager", None) is None
    turns = ctx.session.turns
    if not turns:
        print("（暂无对话轮，无可回溯）")
        return
    soft = "-soft" in args
    count = 1
    if args and args[0].isdigit():
        count = max(1, int(args[0]))
    if soft and (("--git" in args and "reset" in args) or "--git-reset" in args):
        print("⚠️ -soft 与 --git reset 互斥：soft 本来就不动仓库（文件与 HEAD 都保留），已按 soft 执行")
    git_policy = ("reset" if (("--git" in args and "reset" in args) or "--git-reset" in args)
                  else "block") if not soft else "none"
    n = len(turns)
    if count > n:
        print(f"⚠️ 共 {n} 轮，回溯全部（回到最初）")
        count = n
    target = turns[n - count]               # 倒数第 count 轮 = 撤销起点
    sha = getattr(target, "snapshot_sha", "") or ""
    # manager 未装配（快照关闭/未启用）→ 等同无快照点：即使该轮带历史 sha 也无法恢复
    # 工作区，统一走仅回溯会话降级（用户提案 2026-12-17）
    if not sha or getattr(ctx.agent, "snapshot_manager", None) is None:
        # 降级：仅回溯会话（用户提案 2026-12-17）。触发场景：enable_snapshots=false /
        # 快照未装配 / 该轮恰好没打快照（如 /clean 后的新轮之前）。
        if soft:
            print(f"⚠️ 倒数第 {count} 轮没有快照点——soft 本就只回滚会话，直接按轮截断")
        tmsg = rewind_session_only(ctx.agent, count)
        if tmsg is None:
            print(f"❌ 回溯未生效（倒数第 {count} 轮不在会话内）")
            return
        remain = len(ctx.session.turns)
        print(f"✅ 已仅回溯会话（截掉最近 {count} 轮对话，工作区文件/仓库不动），剩余 {remain} 轮")
        print(f"   被截轮：「{tmsg[:60]}」" + ("（快照未启用：enable_snapshots=false）" if _snap_off else ""))
        return
    try:
        restore_snapshot(ctx.agent, sha, git_policy=git_policy, soft=soft)
    except Exception as e:
        print(f"❌ 回溯失败：{e}")
        return
    remain = len(ctx.session.turns)
    _what = "对话；文件改动/仓库保留——soft" if soft else "对话 + 文件改动"
    print(f"✅ 已回溯（撤销最近 {count} 轮的{_what}），剩余 {remain} 轮")


def _cmd_clean(ctx: CommandContext, args):
    """/clean —— 清空工作区快照仓库（<workspace>/.agt/snapshots），从 0 开始（用户提案 2026-10-14）。

    快照仓库随轮数增长（大仓库可达数十 GB）；旧快照的回溯价值随会话推进递减——
    一刀清空释放磁盘，下一轮起自动重建快照仓库、重新累积。
    ⚠️ 后果：清理前各轮的 /rewind 失效（快照对象已删，回溯到那些轮会报"快照点不存在"）。"""
    from snapshots import SnapshotManager
    sm = getattr(ctx.agent, "snapshot_manager", None)
    ws = ctx.session.workspace
    if sm is None:
        sm = SnapshotManager(ws)   # 未装配（罕见）——按路径临时构造，clean 逻辑同款
    freed = sm.clean()
    mb = freed / 1024 / 1024
    if freed <= 0 and not (Path(ws) / ".agt" / "snapshots").exists():
        print(f"（快照仓库不存在：{Path(ws) / '.agt' / 'snapshots'}——无事可做）")
        return
    print(f"✅ 已清空快照仓库 {Path(ws) / '.agt' / 'snapshots'}（从 0 开始）")
    print(f"   释放 {mb:.1f} MB；⚠️ 清理前各轮的 /rewind 失效，下一轮起自动重建快照继续累积")


def _cmd_ask(ctx: CommandContext, args):
    """/ask <问题> —— 无状态旁路询问（用户提案 2026-10-14；2026-11-07 用户裁定改走
    agent_ask 同款链路；2026-11-17 用户提案去掉 -prompt 前缀：裸文本即问）：不产生对话轮、
    不写 events.jsonl/历史——拷贝当前会话的上下文投影，用临时 agent 回答（只读/召回类工具
    可自查，写类拒绝，60s 无收敛清空工具逼答）。回答显示即弃（不进历史）。
    /ask 这个正则什么意思？            —— 新姿势（2026-11-17）：裸文本即问题
    /ask -prompt 这个正则什么意思？    —— 旧姿势仍兼容（-prompt 后全部拼为问题）
    （旧 -turn N 参数已退役：ask 链路自带完整上下文投影，传入会被忽略并提示）"""
    n_turns = 0
    parts: list = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-turn", "--turn") and i + 1 < len(args) and str(args[i + 1]).isdigit():
            n_turns = int(args[i + 1]); i += 2; continue
        if a in ("-prompt", "--prompt"):
            # 旧姿势兼容：-prompt 其后所有参数拼为问题全文（历史习惯不炸）
            parts.append(" ".join(str(x) for x in args[i + 1:])); break
        parts.append(str(a)); i += 1
    prompt = " ".join(p for p in parts if p).strip()
    if not prompt:
        print("用法：/ask <问题>   （无状态旁路询问：拷贝当前会话上下文 + 临时 agent 回答，不进历史）")
        print("示例：/ask 刚才改的渲染缓存键是什么格式？")
        print("      旧姿势 /ask -prompt <问题> 仍兼容")
        return

    agent = ctx.agent
    header = "💬 /ask 回答（旁路，不进历史；agent_ask 链路：完整上下文投影 + 临时 agent）："

    def _do_ask():
        try:
            # 统一 ask 消费端（2026-11-07 用户裁定：与 agent_ask/remote_ask 同一实现）——
            # 拷贝 agent 当前上下文 + 临时 agent（只读工具可用/写类拒绝/60s 无答清空工具降级）
            from ask_consumer import answer_ask
            text = answer_ask(agent, prompt, asker="用户（/ask 旁路指令）").strip() or "(空回答)"
        except Exception as e:
            text = f"❌ 询问失败：{type(e).__name__}: {e}"
        # CLI：worker 线程里直接 print；Web：on_event=broadcast（内部 call_soon_threadsafe，
        # 线程安全）以 system 事件回显——不落 events.jsonl，刷新即消失（"只回应不进历史"）
        if getattr(agent, "on_event", None):
            agent._emit({"type": "system", "text": header + "\n" + text})
        else:
            print(header)
            print(text)

    if ctx.work_q is not None:
        # Web 模式：dispatch 在 async handler 里同步跑——LLM 调用（数十秒）会阻塞事件循环，
        # 起 daemon 线程旁路执行，完成即 emit 回显；立即回受理提示（redirect_stdout 捕获）
        import threading as _th
        _th.Thread(target=_do_ask, daemon=True, name="cmd-ask").start()
        note = "⏳ /ask 已受理（agent_ask 链路：完整上下文 + 临时 agent）"
        if n_turns:
            note += f"（-turn {n_turns} 已忽略：ask 链路自带完整投影）"
        print(note + "，回答稍后以系统消息送达")
    else:
        # CLI：worker 线程串行，同步执行直接显示
        _do_ask()


# ========== RAG 文档库（/rag） ==========

def _cmd_rag(ctx: CommandContext, args):
    """/rag build | config [key val...] | stats | query <词> —— RAG 文档库管理。"""
    from rag import get_rag
    from config import load_rag_config, save_rag_config
    import chat as chatmod
    ws = ctx.session.workspace
    positional, _flags = _parse_args(args)
    sub = positional[0].lower() if positional else "stats"

    if sub == "config":
        rest = positional[1:]
        if not rest:
            cfg = load_rag_config(ws)
            for k, v in cfg.items():
                print(f"  {k} = {v}")
            print("用法：/rag config <key> <value> [<key> <value> ...]")
            return
        if len(rest) % 2 != 0:
            print("❌ 参数须成对 key value")
            return
        cfg = load_rag_config(ws)
        for i in range(0, len(rest), 2):
            cfg[rest[i]] = _coerce(rest[i + 1])
        save_rag_config(ws, cfg)
        chatmod.init_rag(ws)
        print(f"✅ 已保存 {len(rest) // 2} 项并重建 RAG 实例")
        return

    if sub == "build":
        inst = get_rag()
        cfg = load_rag_config(ws)
        if inst is None:
            print("❌ RAG 未启用或 embed_model_path 无效，先 /rag config 配置")
            return
        docs_dir = cfg.get("docs_dir", "")
        if not docs_dir or not Path(docs_dir).exists():
            print(f"❌ docs_dir 不存在：{docs_dir}（/rag config docs_dir <路径>）")
            return
        print(f"📦 建库中：{docs_dir}（同步执行，按文件打印进度）…")

        def on_progress(done, total, f):
            print(f"  [{done}/{total}] {f}")
        res = inst.index_dir(
            docs_dir,
            exts=tuple(cfg.get("exts") or [".md", ".txt", ".json"]),
            exclude_globs=cfg.get("exclude_globs") or [],
            lines_per=cfg.get("lines_per", 60),
            overlap=cfg.get("overlap", 15),
            batch=cfg.get("batch", 32),
            on_progress=on_progress,
        )
        print(f"✅ 完成：{res.get('files')} 文件 / {res.get('chunks')} 片段 / {res.get('elapsed', 0):.1f}s")
        return

    if sub == "stats":
        inst = get_rag()
        if inst is None:
            print("（RAG 未启用，/rag config 配置后 /rag build 建库）")
            return
        st = inst.stats()
        print(f"ready={st['ready']}  docs={st['total_docs']}  dim={st['dim']}")
        return

    if sub == "query":
        rest = positional[1:]
        if not rest:
            print("用法：/rag query <关键词>")
            return
        inst = get_rag()
        if inst is None or inst.index.ntotal == 0:
            print("（索引未建立，先 /rag build）")
            return
        hits = inst.query(" ".join(rest))
        if not hits:
            print("(无匹配)")
            return
        print(f"找到 {len(hits)} 条：")
        for h in hits:
            fp = Path(h["file_path"]).name
            text = h["text"][:80].replace("\n", " ")
            print(f"  {fp}:{h['start_line']}-{h['end_line']}  {text}")
        return

    print(f"❌ 未知子命令 {sub}；可用：build / config / stats / query")


def _cmd_tools(ctx: CommandContext, args):
    """/tools [关键词] —— 列出当前注册的全部工具（按来源前缀分组）。
    无关键词（或 /tools list）列全部；给关键词则按名字/描述过滤。
    Toolbox 按名字去重，总数即唯一工具数（无重复）。"""
    args_clean = [a for a in args if a.lower() != "list"]
    kw = " ".join(args_clean).strip().lower()
    tools = sorted(ctx.agent.tools, key=lambda t: t.name)
    if kw:
        tools = [t for t in tools if kw in t.name.lower() or kw in (t.description or "").lower()]
    if not tools:
        print(f"(无匹配 '{kw}' 的工具)")
        return
    groups = {"MCP": [], "工作流(wf_)": [], "LSP(cs_/py_)": [], "内置/其它": []}
    for t in tools:
        n = t.name
        if n.startswith("__mcp__"):
            groups["MCP"].append(n)
        elif n.startswith("wf_"):
            groups["工作流(wf_)"].append(n)
        elif n.startswith(("cs_", "py_")):
            groups["LSP(cs_/py_)"].append(n)
        else:
            groups["内置/其它"].append(n)
    print(f"🔧 工具 {len(tools)} 个（按名字去重，无重复）：")
    for g, names in groups.items():
        if names:
            print(f"  [{g}] {len(names)} 个：{', '.join(names)}")


def _cmd_call(ctx: CommandContext, args):
    """/call [yes] tool_name({"arg":"val"})  手动调用工具。
    yes = 结果以 user 消息注入 Agent 上下文（进投影，模型下一步能看到）；
    不加 yes = 纯调用，结果仅显示，不进投影。"""
    import re as _re
    import json as _json
    raw = (args or "").strip()
    if not raw:
        print('用法：/call [yes] tool_name({"arg":"val"})')
        print('  yes = 工具调用结果注入 Agent 上下文（模型能看到）')
        print('  不加 yes = 纯调用，结果仅显示，不影响 Agent')
        print('示例：/call read_file({"path":"package.json"})')
        print('      /call yes grep({"pattern":"TODO","path":"."})')
        return
    # 解析 yes 标志
    inject = False
    if raw.startswith("yes ") or raw == "yes":
        inject = True
        raw = raw[3:].strip()
    if not raw:
        print("❌ /call yes 后面要跟工具调用")
        return
    # 解析 tool_name(args_json)
    m = _re.match(r'([\w_]+)\s*\((.*)\)\s*$', raw, _re.DOTALL)
    if not m:
        print(f'❌ 格式错误：应为 tool_name({{"arg":"val"}})，收到：{raw[:80]}')
        return
    tool_name, args_str = m.group(1), m.group(2).strip()
    try:
        tool_args = _json.loads(args_str) if args_str else {}
    except _json.JSONDecodeError as e:
        print(f'❌ 参数 JSON 解析失败: {e}')
        return
    # 检查工具存在
    if tool_name not in ctx.agent.tools:
        print(f'❌ 工具 {tool_name!r} 不存在，/tools 查看可用工具')
        return
    # 调用
    result = ctx.agent.tools.call(tool_name, tool_args)
    record = f"用户手动调用了工具：\n{tool_name}({args_str})\nresult:\n{result}"
    if inject:
        # 注入 Agent 上下文：作为 user 消息进 work_q（模型下一步能看到）
        if ctx.work_q:
            ctx.work_q.put(("user", record))
            print(f"✅ {tool_name} 已调用，结果已注入 Agent 上下文")
        else:
            print(record)
    else:
        # 纯调用：不进投影（CLI 直接打印；WS 端 redirect_stdout 自动捕获成 system 事件）
        print(record)


def _cmd_update(ctx: CommandContext, args):
    """/update —— 检查 PyPI 是否有新版 agt-agent，有则升级（绕过 24h 节流）。
    editable / 本地 / 源码安装会跳过；auto_update 关时只提示不升级。"""
    from updater import check_and_update
    check_and_update(force=True, announce=print)


def _cmd_hook(ctx: CommandContext, args):
    """/hook [位置] [工作流名] [on|off] —— 查看/切换钩子运行时开关（用户提案 2026-09-01）。
    运行时开关（内存，不落盘）——调试时临时关钩子用；重启后复位（持久化用编辑器勾选 meta.enabled）。
    语法：
      /hook                                     列出所有位置+工作流+开关状态
      /hook before_turn                         列出该位置工作流
      /hook before_turn off|on                  整位禁用/开启
      /hook before_turn wiki_auto_query off|on  单个工作流开关"""
    agent = ctx.agent
    _HOOKS = ("before_turn", "before_tool", "after_tool", "before_answer", "turn_end")
    d = getattr(agent, "_hook_disabled", None) or set()
    if isinstance(args, (list, tuple)):   # dispatch 传 parts[1:] 列表（/call 外的命令）
        args = " ".join(str(x) for x in args)
    parts = (args or "").split()

    def _show_one(h):
        tasks = agent._hook_tasks(h)
        if not tasks:
            print(f"  {h}：（无）"); return
        if f"{h}::*" in d:
            print(f"  {h}：⛔ 整位禁用"); return
        for t in tasks:
            nm = t.get("name")
            mark = "✅" if f"{h}::{nm}" not in d else "⛔"
            print(f"    {mark} {nm}" + ("  [async]" if t.get("async") else ""))

    if not parts:
        print("🪝 钩子运行时开关（重启后复位，持久化用编辑器 meta.enabled）：")
        for h in _HOOKS:
            print(f"  {h}：")
            _show_one(h)
        return
    hook = parts[0]
    if hook not in _HOOKS:
        print(f"⚠️ 未知钩子位置 '{hook}'。可用：{', '.join(_HOOKS)}")
        print("用法：/hook [位置] [工作流名] [on|off]")
        return
    if len(parts) == 1:
        print(f"🪝 {hook}：")
        _show_one(hook)
        return
    # /hook <位置> on|off
    if len(parts) == 2 and parts[1] in ("on", "off"):
        agent._set_hook_switch(hook, "*", parts[1] == "on")
        print(f"🪝 {hook}：{'✅ 已开启' if parts[1] == 'on' else '⛔ 已禁用（整位）'}")
        return
    # /hook <位置> <工作流名> on|off
    if len(parts) == 3 and parts[2] in ("on", "off"):
        nm = parts[1]
        agent._set_hook_switch(hook, nm, parts[2] == "on")
        print(f"🪝 {hook} · {nm}：{'✅ 已开启' if parts[2] == 'on' else '⛔ 已禁用'}")
        return
    print("用法：/hook [位置] [工作流名] [on|off]")
def _cmd_hold(ctx: CommandContext, args):
    """/hold [on [分钟]|off] —— 挂起/恢复 react（用户提案 2026-09-21；定时恢复 2026-09-30）。
    on：react 在下一步开始前暂停，直到 off 后继续（0.5s 轮询，Ctrl+C 仍可打断）；
    on <分钟>：到点【自动恢复】（进程内定时器——重启失效则保持挂起，需手动 /hold off）。"""
    import threading
    agent = ctx.agent
    if isinstance(args, (list, tuple)):
        args = " ".join(str(x) for x in args)
    parts = (args or "").strip().split()
    sub = parts[0].lower() if parts else ""
    if sub in ("", "on", "1", "true"):
        delay_min = 0.0
        if len(parts) > 1:
            try:
                delay_min = float(parts[1])
            except Exception:
                print("用法：/hold on [分钟] | /hold off")
                return
            if delay_min <= 0:
                print("分钟数需 > 0（/hold on 30 = 30 分钟后自动恢复）")
                return
        _old = getattr(agent, "_hold_timer", None)   # 重复设置：取消旧定时器（防多个定时器互相覆盖状态）
        if _old is not None:
            try:
                _old.cancel()
            except Exception:
                pass
            agent._hold_timer = None
        agent.set_hold(True)
        if delay_min > 0:
            def _auto():
                try:
                    agent.set_hold(False)
                    agent._hold_timer = None
                    print(f"▶ 挂起已到 {delay_min:g} 分钟，自动恢复 react。")
                except Exception:
                    pass
            t = threading.Timer(delay_min * 60, _auto)
            t.daemon = True
            t.start()
            agent._hold_timer = t
            print(f"⏸ 已挂起：react 将在【下一步开始前】暂停；{delay_min:g} 分钟后自动恢复（也可 /hold off 提前恢复）。")
        else:
            print("⏸ 已挂起：react 将在【下一步开始前】暂停，直到 /hold off 或 WebUI 按钮恢复。")
    elif sub in ("off", "0", "false"):
        _t = getattr(agent, "_hold_timer", None)   # 手动恢复：取消挂起的自动恢复定时器
        if _t is not None:
            try:
                _t.cancel()
            except Exception:
                pass
            agent._hold_timer = None
        agent.set_hold(False)
        print("▶ 已恢复：react 继续。")
    else:
        print("用法：/hold on [分钟] | /hold off（当前 " + ("⏸ 挂起中" if getattr(agent, '_hold', False) else "▶ 运行中") + "）")


def _cmd_verbose(ctx: CommandContext, args):
    """/verbose on|off —— 前端过程渲染开关（用户提案 2026-12-18）。
    off：工具调用过程不渲染（tool_call/result/progress/thinking/stream 全跳过），
    只显示「第 N 步」进度行；on：恢复完整渲染。内存态（重启复位 on，与 /hook 同语义）；
    切换经 _emit 广播全部页面（CLI 模式 print）。"""
    agent = ctx.agent
    sub = " ".join(str(x) for x in (args or [])).strip().lower()
    cur = bool(getattr(agent, "verbose", True))
    if sub in ("on", "1", "true", ""):
        on = sub in ("on", "1", "true") if sub else not cur   # 无参 = 切换
    elif sub in ("off", "0", "false"):
        on = False
    else:
        print(f"用法：/verbose on|off（当前 {'on' if cur else 'off'}；无参数=切换）")
        return
    agent.verbose = on
    try:
        agent._emit({"type": "verbose", "on": on})
    except Exception:
        pass
    print(f"🔍 verbose={'on（完整过程渲染）' if on else 'off（只显示第 N 步进度）'}")


def _cmd_pending(ctx: CommandContext, args):
    """排队一条用户消息：不打断当前轮（不插话），当前任务结束后才生效（用户提案 2026-11-06；
    2026-11-27 加 mode 参数——按需逐条或合并，用户裁定）。
    · 默认 / -merge：合并——轮结束时队列里的合并型条目拼成一条消息开一轮（与同批后台通知一起）。
    · -each：逐条——每条独立一轮、原文、普通用户消息气泡；适合互不相关的几个需求。
    /pending list 查看队列；/pending clear 清空；与插话的区别——插话立即注入当前轮（可改向），
    /pending 等当前轮完整结束后才生效。"""
    agent = ctx.agent
    sub = " ".join(args or []).strip()   # dispatch 传 list（消息含空格——原样拼接）
    mode, _switch = "merge", False
    _low = sub.lower()
    if _low == "-each" or _low.startswith("-each "):
        mode, sub, _switch = "each", sub[5:].strip(), True
        _low = sub.lower()
    elif _low == "-merge" or _low.startswith("-merge "):
        mode, sub, _switch = "merge", sub[6:].strip(), True
        _low = sub.lower()
    if _switch and not sub:     # 只给了开关没给内容 → 用法提示（多半是漏写了需求）
        print("用法：/pending [-each|-merge] <message>（-each 逐条成轮；默认合并成一轮）")
        return
    if _low in ("list", "ls", ""):
        items = agent.pending_user_items()
        if not items:
            print("📭 /pending 队列为空（agent 正忙时 /pending <message> 排队下一个需求，不打断当前任务）")
        else:
            print(f"📋 /pending 队列（{len(items)} 条，当前任务结束后按序注入；[合并] 拼成一轮 / [逐条] 每条一轮）：")
            for i, (md, m) in enumerate(items, 1):
                print(f"  {i}. {'[逐条]' if md == 'each' else '[合并]'} {m[:80]}")
        return
    if _low == "clear":
        n = agent.pending_user_clear()
        print(f"🗑 已清空 /pending 队列（{n} 条）")
        return
    agent.queue_pending_user_message(sub, mode=mode)
    q = agent.pending_user_queue()
    busy = bool(ctx.state and ctx.state.get("busy") and not ctx.state.get("answered"))
    how = "逐条成轮（每条独立一轮）" if mode == "each" else "与其它排队项合并成一轮"
    tip = (f"当前任务结束后生效：{how}" if busy
           else f"（agent 当前空闲——此消息将直接开新一轮，{how}）")
    print(f"📥 已排队（第 {len(q)} 条，{'-each 逐条' if mode == 'each' else '合并'}）：{sub[:60]}\n{tip}")


def _cmd_continue(ctx: CommandContext, args):
    """/continue [分钟] —— 继续被中断的那一轮（断点续跑，不新增 user_message；用户提案 2026-09-23）。
    无参数=立刻续跑（等同 WebUI「继续」按钮）；带分钟数=延时到点自动续跑。
    延迟用进程内定时器（重启后失效，届时再敲一次即可）。"""
    import threading
    positional = _parse_args(args)[0]
    delay_min = 0.0
    if positional:
        try:
            delay_min = float(positional[0])
        except Exception:
            print("用法：/continue [分钟数]（无参数=立刻；/continue 30 = 30 分钟后）")
            return
        if delay_min < 0:
            print("分钟数不能为负")
            return

    def _do():
        try:
            err = ctx.agent.resume_interrupted()
        except Exception as e:
            print(f"⚠️ 续跑失败：{type(e).__name__}: {e}")
            return
        print("▶️ 已触发续跑（从断点接着跑）" if not err else f"⚠️ {err}")

    if delay_min <= 0:
        _do()
        return

    def _fire():
        # 到点经 work_q 投递（worker 串行执行——与按钮/命令同一条路径，不并发抢 run）
        try:
            if ctx.work_q is not None:
                ctx.work_q.put(("task", _do))
            else:
                _do()
        except Exception as e:
            print(f"⚠️ 延时续跑触发失败：{e}")

    timer = threading.Timer(delay_min * 60, _fire)
    timer.daemon = True
    timer.start()
    print(f"⏰ 已安排 {delay_min:g} 分钟后续跑中断轮（进程内定时器；重启后失效，可再敲 /continue）")


def _cmd_debug(ctx: CommandContext, args):
    """/debug prompt <提示词> —— 提示词调试：按【当前上下文投影 + 提示词】直接调 LLM，
    不落盘（不 start_turn，session/events 零写入）、不执行（回包的 tool_calls 只展示不跑），
    打印完整回包（耗时/finish_reason/usage含缓存命中/content/reasoning/tool_calls）。
    用于调试 system/上下文工程/工具 schema 对模型行为的影响，零副作用。
    /debug hook <提示词> —— before_turn 钩子调试：以提示词为 user_message 真实触发钩子，
    不落盘（不 start_turn）、不进主循环（钩子跑完即 return），打印注入结果与上下文预览。"""
    import json as _json
    import time as _time
    sub = args[0] if args else ""
    if sub == "hook":
        if len(args) < 2:
            print("用法：/debug hook <提示词>   —— 以提示词为 user_message 触发 before_turn 钩子；不落盘、不进主循环")
            return
        _debug_hook(ctx, " ".join(args[1:]).strip())
        return
    if sub != "prompt" or len(args) < 2:
        print("用法：/debug prompt <提示词>   —— 按当前上下文投影直接调 LLM；不落盘、不执行工具，打印完整回包")
        print("      /debug hook <提示词>     —— 以提示词触发 before_turn 钩子；不落盘，钩子跑完即 return")
        return
    if ctx.state and ctx.state.get("busy"):
        print("⏳ Agent 正在处理任务（busy），/debug 需在空闲时使用——避免与主循环并发调 LLM")
        return
    text = " ".join(args[1:]).strip()
    agent = ctx.agent
    # 投影快照 + 提示词（不 start_turn → 无 turn_start 事件、无落盘；llm_calls.jsonl 仍会记录本次调用，供 /stats 观测）
    msgs = list(agent.session.messages_for_llm()) + [{"role": "user", "content": text}]
    proj_chars = sum(len(str(m.get("content") or "")) for m in msgs)
    n_tools = len(agent.tools.schemas())
    print(f"🧪 [debug prompt] 不落盘 · 不执行")
    print(f"   投影：{len(msgs)} 条消息 / {proj_chars} 字符（含本次提示词 {len(text)} 字）")
    print(f"   模型：{agent.llm.model_name} ({agent.llm.model}) · 工具 schema {n_tools} 个")
    print("─" * 56)
    t0 = _time.time()
    try:
        resp = agent.utility_client().chat(msgs, tools=agent._llm_tool_schemas(), scene="debug")
    except Exception as e:
        print(f"❌ 调用失败: {type(e).__name__}: {e}")
        return
    dt = _time.time() - t0
    u = resp.usage or {}
    ptd = (u.get("prompt_tokens_details") or {}) if isinstance(u, dict) else {}
    cached = ptd.get("cached_tokens") or 0
    prompt_t = u.get("prompt_tokens") or 0
    cache_pct = f"（缓存命中 {cached}/{prompt_t} = {cached * 100 // prompt_t}%）" if prompt_t else ""
    print(f"⏱  耗时 {dt:.1f}s · finish_reason = {resp.finish_reason}")
    print(f"📊 tokens: prompt={prompt_t} completion={u.get('completion_tokens')} total={u.get('total_tokens')} {cache_pct}")
    if resp.reasoning:
        print("─" * 56)
        print(f"💭 reasoning（{len(resp.reasoning)} 字）:")
        print(resp.reasoning)
    if resp.tool_calls:
        print("─" * 56)
        print(f"🔧 tool_calls（{len(resp.tool_calls)} 个，仅展示不执行）:")
        for i, tc in enumerate(resp.tool_calls):
            print(f"  [{i}] {tc['name']}({tc.get('id')})")
            print("      " + _json.dumps(tc.get("arguments"), ensure_ascii=False, indent=2).replace("\n", "\n      "))
    print("─" * 56)
    print(f"💬 content（{len(resp.content or '')} 字）:")
    print(resp.content or "(空)")
    print("─" * 56)
    print("（本次调用已记入 llm_calls.jsonl，/stats 可查；session 未受影响）")


def _debug_hook(ctx: CommandContext, text: str):
    """/debug hook 实现：以提示词为 user_message 真实触发 before_turn 钩子（走 _run_hooks 生产路径），
    不落盘（不 start_turn → session/events 零写入；检索类工具只读历史轮次，结果与生产一致）、
    不进主循环（钩子执行完即 return，不调主 LLM）。打印各钩子注入结果 + 将拼入上下文的
    system-reminder 预览。异步钩子后台完成（观测页看轨迹）。"""
    import time as _time
    agent = ctx.agent
    if ctx.state and ctx.state.get("busy"):
        print("⏳ Agent 正在处理任务（busy），/debug 需在空闲时使用——避免与主循环并发执行钩子")
        return
    if not text:
        print("用法：/debug hook <提示词>   —— 以提示词为 user_message 触发 before_turn 钩子；不落盘、不进主循环")
        return
    # 钩子开关（与 _run_hooks 同源判定）：off 时直接告知，不静默空跑
    if not getattr(agent.session, "assembly", {}).get("hooks",
                                                      getattr(agent.session, "hooks_default_on", True)):
        print("⚠️ 钩子未启用（assembly hooks=off 或子 Agent 默认不跑钩子）——/debug hook 无可触发项")
        return
    tasks = agent._hook_tasks("before_turn")
    if not tasks:
        print("⚠️ 未声明 before_turn 钩子（.agent/workflows/ 的 meta.hook=before_turn，或 agent.yml hooks 装配）")
        return
    sync = [t for t in tasks if not t.get("async")]
    async_ = [t for t in tasks if t.get("async")]
    print("🪝 [debug hook] before_turn · 不落盘 · 不进主循环")
    line = f"   同步触发：{', '.join(t['name'] for t in sync) or '(无)'}"
    if async_:
        line += f" · 异步(后台)：{', '.join(t['name'] for t in async_)}"
    print(line)
    bt_ctx = agent._before_turn_ctx(text)
    print(f"   user_message（{len(text)} 字）: {text[:80]}{'…' if len(text) > 80 else ''}")
    print("─" * 56)
    t0 = _time.time()
    notes = agent._run_hooks("before_turn", bt_ctx)
    dt = _time.time() - t0
    print(f"⏱  钩子执行完成 {dt:.1f}s · 待注入 {len(notes)} 条")
    for n in notes:
        print("─" * 56)
        res = n.get("result") or ""
        print(f'📄 <hook name="{n["name"]}">（{len(res)} 字）')
        print(res or "(空)")
    if notes:
        print("─" * 56)
        print("📦 将注入上下文的 system-reminder 预览（session 投影时渲染在 user 消息之后）：")
        print(agent.render_before_turn_hint(notes))
    else:
        print("（无注入：所有钩子 inject≠True 或 result 为空——workflow_message 类静默钩子不注入）")
    print("─" * 56)
    print("（运行轨迹已注册观测页 wf runs（节点级执行明细）；钩子内 LLM 调用记入 llm_calls.jsonl；session 未受影响）")


def _cmd_plugins(ctx: CommandContext, args):
    """插件管理：/plugins（清单）/ enable|disable <名> / reload / move <名>。"""
    from real_tools import WORKSPACE
    import plugins as _plugins
    sub = args[0].lower() if args else "list"
    rest = args[1:]
    if sub == "enable" and rest:
        print(_plugins.set_enabled(WORKSPACE, rest[0], True))
        return
    if sub == "disable" and rest:
        print(_plugins.set_enabled(WORKSPACE, rest[0], False))
        return
    if sub == "reload":
        print(_plugins.reload_plugins(ctx.agent, WORKSPACE))
        return
    if sub == "move" and rest:
        # 已装插件层间转移（repo ⇄ 全局）：/plugins move <名> [--to repo] [--force]
        name, to, force, i = rest[0], "global", False, 1
        while i < len(rest):
            a = rest[i]
            if a == "--to" and i + 1 < len(rest):
                to = rest[i + 1].strip().lower(); i += 2; continue
            if a == "--force":
                force = True; i += 1; continue
            i += 1
        from market import move_plugin
        out = move_plugin(name, workspace=WORKSPACE, to=to, force=force)
        print(out)
        if out.startswith("✅"):          # 转移成功才热重载（失败/无需转移不折腾）
            if ctx.agent is not None:
                print(_plugins.reload_plugins(ctx.agent, WORKSPACE))
            else:
                print("  生效：重启或 /reload plugins")
        return
    view = _plugins.plugins_view(WORKSPACE)
    if not view:
        print("(未发现插件。目录：<repo>/.agent/plugins/<name>/ 或全局层 plugins/，含 manifest.yml)")
    else:
        print(f"发现 {len(view)} 个插件：")
        for p in view:
            flags = []
            flags.append("启用" if p["enabled"] else "禁用")
            if p["loaded"]:
                flags.append("已加载")
            fe = " + 前端" if p["frontend_js"] else ""
            print(f"  · {p['name']} v{p['version']} [{p['scope']}|{'/'.join(flags)}]{fe}"
                  f"  {p['description'][:50]}")
    print("用法：/plugins enable <名>   启用（reload 后生效）")
    print("      /plugins disable <名>  禁用")
    print("      /plugins reload        全量重载（改 backend.py 后热生效）")
    print("      /plugins move <名>     层间转移（默认 → 全局；--to repo 反向；--force 覆盖同名）")


def _cmd_reload(ctx: CommandContext, args):
    """/reload models|tools|plugins —— 热重载。
    models：重读 ~/.agt/models.json 并热应用（主 llm 同名 profile / utility 通道重建）；
    tools：重扫 tools/ 与 .agent/tools/ 的脚本工具（改 agt_register 脚本后秒级生效，免重启）；
    plugins：重载引擎级插件（.agent/plugins/ 与 ~/.agt/plugins/，改 backend.py 后免重启）。"""
    sub = args[0].lower() if args else ""
    if sub == "tools":
        from script_tools import reload_script_tools, _LAST
        print(reload_script_tools(ctx.agent))
        for nm in _LAST["names"]:
            ctx.agent.tool_groups[nm] = "脚本"
        return
    if sub == "plugins":
        import plugins as _plugins
        from real_tools import WORKSPACE
        print(_plugins.reload_plugins(ctx.agent, WORKSPACE))
        return
    if sub != "models":
        print("用法：/reload models   —— 重读模型配置并热应用（改 models.json 后免重启生效）")
        print("      /reload tools    —— 重扫脚本工具目录并热应用（改 .agent/tools/*.py 后免重启生效）")
        print("      /reload plugins  —— 重载引擎插件（改 .agent/plugins/*/backend.py 后免重启生效）")
        return
    import config
    config.reload_models()
    print(f"✅ 模型配置已重载：{len(config.MODELS)} 个条目（默认 {config.DEFAULT_MODEL or '无'}）")
    agent = ctx.agent
    cur = agent.llm.model_name
    try:
        if cur in config.MODELS:
            agent.llm._apply_profile(config.get_profile(cur))
            print(f"  · 主模型 '{cur}' profile 已刷新（model={agent.llm.model}，tokens={len(agent.llm.api_tokens)} 个）")
            # session 窗口副本同步（switch_model 同款）：窗口是 llm 创建时固化的——reload 换 profile
            # 后若不同步，折叠计划/detail_base 仍按旧窗口算（comfy session "改 700K 仍每轮毕业"的根因）。
            try:
                agent.session.max_effective_context_window = getattr(
                    agent.llm, "max_effective_context_window", None)
                agent.session.fold_target_ratio = getattr(agent.llm, "fold_target_ratio", None)
                agent.session.profile_detail_step = getattr(agent.llm, "profile_detail_step", None)
                agent.session.invalidate_detail_base()
                w = agent.session.max_effective_context_window
                _r = agent.session.fold_target_ratio or 0.75
                print(f"  · session 窗口已同步：{w or '未配置（分档禁用）'}"
                      + (f"（折叠目标线 {int(w * _r):,} tok = {_r:.0%}）" if w else ""))
            except Exception as _e:
                print(f"  ⚠️ session 窗口同步失败：{_e}")
        else:
            print(f"  ⚠️ 当前模型 '{cur}' 不在新配置中——保持旧 profile，可用 /model 切换")
    except Exception as e:
        print(f"  ⚠️ 主模型 profile 刷新失败：{e}")
    # utility 通道：清缓存按新 MODELS 重建（utility_model 设置值不变；场景缓存同步失效——
    # 场景链中可能引用了刚被增删的卡片）
    agent._utility_llm = None
    _invalidate_scenario_caches(agent)
    try:
        agent.retrieval_llm = agent.utility_client()
        um = getattr(agent, "utility_model", "")
        print(f"  · utility 通道已重建（utility_model={um or '跟随主模型'}）")
    except Exception as e:
        print(f"  ⚠️ utility 通道重建失败：{e}")


def _cmd_exit(ctx: CommandContext, args):
    """/exit（= /quit）—— 优雅退出：等当前任务完成后退出程序。
    与 CLI 裸词 quit/exit/q/退出 等价；斜杠形态在 WebUI/stdin 驱动等所有入口都可用。
    ⚠️ agt-web 模式下会关掉整个服务（所有客户端断连）——远程关服入口。"""
    print("👋 再见！（/exit：等当前任务完成后退出）")
    q = getattr(ctx, "work_q", None)
    if q is None:
        q = getattr(ctx.agent, "_work_q", None)   # 兜底：WebUI dispatch 漏传 work_q 时
    if q is not None:
        q.put(None)   # 哨兵：worker 完成当前项后退出 → 主循环 finally 清理（停服务/防孤儿进程）
    else:
        print("⚠️ 无 work_q 通道，请在终端 Ctrl+C 退出")


def _cmd_restart(ctx: CommandContext, args):
    """/restart [消息] —— 看门狗式重启：本进程优雅退出 → 看门狗拉起新进程（新代码生效）
    → 自动恢复当前 session 与 Web 服务端口 → （可选）把剩余参数作为重启后第一条消息发送。
    适用：改了 agt 源码（src/）或依赖后让修改生效，无需手动 quit/agt/再 /resume。"""
    import os
    from restart_watchdog import spawn_watchdog
    from real_tools import WORKSPACE
    message = " ".join(args).strip() if isinstance(args, list) else str(args or "").strip()
    port = 0
    try:
        import server as _srv
        if getattr(_srv, "_server", None) is not None:
            port = _srv._port or 0
    except Exception:
        pass
    mode = "web" if port else "cli"
    ok, info = spawn_watchdog(parent_pid=os.getpid(), mode=mode,
                              session=ctx.session.name or "", port=port,
                              message=message, cwd=str(WORKSPACE))
    print(info)
    if not ok:
        return
    print("（日志：~/.agt/restart.log）")
    # 优雅退出哨兵：worker/渲染循环按正常 quit 路径清理（停服务/杀后台进程）。
    # WebUI 路径的 ctx 可能没带 work_q（构造点历史不一致）→ 兜底 agent._work_q（main/web_main 均挂载）
    wq = ctx.work_q or getattr(ctx.agent, "_work_q", None)
    if wq is not None:
        # 丢弃排队未处理的消息：哨兵排队尾等排空的话，一条后台通知+轮末自动工作流
        # 就能把退出拖过看门狗等父进程的窗口（重启失败服务下线）。正在跑的当前轮
        # 仍会完成（回答用户能看到）。drain 后到 put 之间新入队的项会在哨兵前被处理，
        # 毫秒级竞态窗口，/restart 场景可忽略。
        import queue as _q
        dropped = 0
        while True:
            try:
                _item = wq.get_nowait()
            except _q.Empty:
                break
            if _item is not None:
                dropped += 1
        if dropped:
            print(f"🗑️ 已丢弃 {dropped} 条排队消息（重启不等排空，只等当前轮完成）")
        wq.put(None)
    else:
        print("⚠️ 找不到 work_q，无法自动退出——请手动关闭本进程（看门狗已在等）")


# ========== 实例状态（/status） ==========

def _child_procs(pid: int) -> list:
    """枚举 pid 的直接子进程 [(pid, name, cmdline)]。Windows wmic / POSIX ps，失败返回空。"""
    import os as _os
    import subprocess as _sp
    try:
        if _os.name == "nt":
            r = _sp.run(
                ["wmic", "process", "where", f"ParentProcessId={pid}",
                 "get", "ProcessId,Name,CommandLine", "/format:csv"],
                capture_output=True, text=True, timeout=15,
                creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
            out = []
            for line in r.stdout.splitlines():
                line = line.strip()
                if not line or "," not in line:
                    continue
                parts = line.split(",")
                # CSV: Node,CommandLine,Name,ProcessId —— CommandLine 可含逗号，从右解析
                try:
                    cpid = int(parts[-1])
                    name = parts[-2]
                    cmd = ",".join(parts[1:-2])
                    out.append((cpid, name, cmd))
                except (ValueError, IndexError):
                    continue
            return out
        r = _sp.run(["ps", "-o", "pid=,comm=,args=", "--ppid", str(pid)],
                    capture_output=True, text=True, timeout=15)
        return [(int(p[0]), p[1], p[2]) for p in
                (l.strip().split(None, 2) for l in r.stdout.splitlines()) if len(p) == 3]
    except Exception:
        return []


def _proc_tree(max_depth: int = 3) -> list:
    """本进程的子进程树（递归 max_depth 层）。返回 [(depth, pid, name, cmdline)]。
    诊断 run_shell 卡死用：cmd→powershell→GUI 安装器这类孙进程链直接可见。"""
    import os as _os
    rows = []

    def walk(pid, depth):
        if depth > max_depth:
            return
        for cpid, name, cmd in _child_procs(pid):
            rows.append((depth, cpid, name, cmd))
            walk(cpid, depth + 1)

    walk(_os.getpid(), 1)
    return rows


def _cmd_status(ctx: CommandContext, args):
    """/status —— 实例状态总览：模型/队列/会话 + 子进程树(PID+命令行) + 后台服务/任务 + 团队 + 钩子。
    诊断卡死/挂起首选：busy 但长时间无进展时看进程树——run_shell 启动的卡住进程一目了然
    （上次 8000 实例卡 88 分钟就是 GUI 安装器挂在孙进程上，taskkill <pid> 即可解围）。"""
    import os as _os
    a = ctx.agent
    st = ctx.state or {}
    print("=" * 64)
    print(f"🩺 实例状态（PID {_os.getpid()}）")
    print("=" * 64)
    # —— 基本 ——
    try:
        wq = ctx.work_q.qsize() if ctx.work_q is not None else "?"
    except Exception:
        wq = "?"
    try:
        import real_tools as _rt
        timeout = getattr(a, "tool_timeout", None) or _rt.TOOL_TIMEOUT
    except Exception:
        timeout = "?"
    print(f"会话: {ctx.session.name or '(未命名)'}（{len(ctx.session.turns)} 轮）")
    print(f"模型: {a.model_name}  utility={getattr(a, 'utility_model', '') or '(跟随主)'}")
    print(f"运行: busy={st.get('busy')}  交互目标={getattr(a, '_active_target', '_main_')}")
    print(f"队列: work_q={wq}  inbox={len(getattr(a, 'inbox', []) or [])}"
          f"  pending={len(getattr(a, 'pending_messages', []) or [])}  tool_timeout={timeout}s")
    # —— 子进程树（卡死诊断核心）——
    print(f"\n🌳 子进程树（本实例之下，≤3 层；卡住的可 taskkill <pid> 解围）：")
    tree = _proc_tree()
    if not tree:
        print("  (无子进程)")
    for depth, pid, name, cmd in tree:
        print(f"  {'  ' * depth}[{pid}] {(cmd or name).replace(chr(10), ' ')[:110]}")
    # —— 后台服务 ——
    svcs = getattr(a, "services", None)
    if svcs is not None:
        print("\n⚙️ 后台服务：")
        try:
            print(svcs.list())
        except Exception as e:
            print(f"  (读取失败: {e})")
    # —— 定时任务 ——
    sched = getattr(a, "scheduler", None)
    if sched is not None:
        print("\n⏰ 定时任务：")
        try:
            print(sched.list())
        except Exception:
            print("  (读取失败)")
    # —— 后台子 Agent 任务 ——
    bts = getattr(a, "background_tasks", None) or {}
    if bts:
        print(f"\n📋 后台任务（{len(bts)}）：")
        for aid, t in list(bts.items())[:8]:
            print(f"  {aid:<14} {t.get('status', '?')}")
        if len(bts) > 8:
            print(f"  ...（其余 {len(bts) - 8} 个略）")
    # —— 团队（紧凑）——
    reg = getattr(a, "registry", None)
    if reg is not None:
        with reg._lock:
            entries = list(reg._agents.values())
        subs = [e for e in entries if e.role == "subagent"]
        running = sum(1 for e in subs if e.status == "running")
        print(f"\n👥 团队：{len(subs)} 个子 Agent（运行中 {running}）")
        for e in subs[:8]:
            rc = (e.recap or e.task or "")[:36]
            print(f"  {e.agent_id:<12} {e.status:<8} {rc}")
        if len(subs) > 8:
            print(f"  ...（其余 {len(subs) - 8} 个略，/agent 看全部）")
    # —— 钩子工作流 ——
    try:
        from real_tools import WORKSPACE as _ws
        from workflow import get_hook_workflows
        hws = get_hook_workflows(_ws)
        if hws:
            print(f"\n🪝 钩子工作流（{len(hws)}）：")
            for hw in hws:
                m = hw.get("meta") or {}
                flags = "/".join(f for f, k in (("async", "async"), ("recap", "recap")) if m.get(k))
                fl = f"（{flags}）" if flags else ""
                print(f"  {m.get('hook', '?'):<14} {hw['name']}{fl}")
    except Exception:
        pass
    print("=" * 64)


def _cmd_context(ctx: CommandContext, args):
    """/context —— 上下文堆积情况：最近 react 的实际 prompt tokens + 投影各段估算占比。
    段落：system / rules / 长期记忆·静态 / 折叠摘要 / 各档历史 / global_summary / 当前轮 / tail。"""
    import time as _time
    s = ctx.agent.session
    # 失效 base 缓存重读（直改 settings.json 后 /context 立即反映新配置——显式值变化场景）
    try:
        s.invalidate_detail_base()
    except Exception:
        pass

    # ① 最近一次 react 调用（实际 token，来自 llm_calls）
    # scene 用 startswith——scene 增强后 react 的 scene 是 "react·_main_"（带 agent 后缀），
    # 精确匹配会漏掉新记录、回退到旧记录（41.3小时前 bug 的根因）
    last_react = None
    try:
        for r in reversed(s.llm_calls.all_records()):
            # scene startswith：scene 增强后是 "react·_main_"（带 agent 后缀）；error 空=成功
            if str(r.get("scene") or "").startswith("react") and not (r.get("error") or ""):
                last_react = r
                break
    except Exception:
        pass

    print(f"📊 上下文堆积「{s.name or '(未命名)'}」（{len(s.turns)} 轮完成"
          + (f" + 进行中第{len(s.turns)+1}轮" if s._current is not None else "") + "）")
    if last_react:
        u = last_react.get("usage") or {}
        pt, ct = u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0
        cached = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        age_min = (_time.time() - (last_react.get("ts") or 0)) / 60
        age_s = f"{age_min:.0f}分钟前" if age_min < 90 else f"{age_min/60:.1f}小时前"
        endpoint = last_react.get("resp_model") or last_react.get("model") or "?"
        hit_pct = cached * 100 // max(pt, 1)
        print(f"最近 react 调用（{age_s}，{endpoint}）: "
              f"prompt {pt:,} tok | cached {cached:,} ({hit_pct}%) | completion {ct:,}")
    else:
        print("（本 session 尚无成功的 react 调用记录）")

    # ② 分段估算（三级：内存 live → 旁车 sidecar（跨重启的最近真实投影+档位边界快照）→ 现算兜底）
    bd = s.projection_breakdown()
    if bd.get("source") == "live":
        age2 = _time.time() - bd.get("ts", 0)
        age2s = f"{age2:.0f}秒前" if age2 < 90 else (f"{age2/60:.0f}分钟前" if age2 < 5400 else f"{age2/3600:.1f}小时前")
        print(f"段落统计（采自上次真实投影 t{bd.get('turn')}·s{bd.get('step')}，{age2s}）")
    elif bd.get("source") == "sidecar":
        age2 = _time.time() - bd.get("ts", 0)
        age2s = f"{age2:.0f}秒前" if age2 < 90 else (f"{age2/60:.0f}分钟前" if age2 < 5400 else f"{age2/3600:.1f}小时前")
        print(f"段落统计（采自旁车 t{bd.get('turn')}·s{bd.get('step')}，{age2s}——上次真实投影的存档，跨重启有效）")
    elif bd.get("source") == "llm_calls":
        age2 = _time.time() - bd.get("ts", 0)
        age2s = f"{age2:.0f}秒前" if age2 < 90 else (f"{age2/60:.0f}分钟前" if age2 < 5400 else f"{age2/3600:.1f}小时前")
        _m = f" · {bd.get('model')}" if bd.get("model") else ""
        print(f"段落统计（采自 llm_calls 调用记录 t{bd.get('turn')}·s{bd.get('step')}{_m}，{age2s}——上次真实调用的投影分布，跨重启有效）")
    else:
        print("段落统计（现算估算——本进程尚未跑过投影，且无旁车存档）")
    total = max(bd["total_tokens"], 1)
    win = s.max_effective_context_window
    panic = 0
    fold_on = False
    cond_r = True
    try:
        import config as _cfg
        panic = s.panic_window   # 三层链实际生效值（2026-11-10：settings 显式 > 卡片 > 卡片窗口×2）
        fold_on = _cfg.load_fold_deep_tools()
        cond_r = _cfg.load_condense_history_reasoning()
    except Exception:
        pass
    if win:
        pct = bd["total_tokens"] * 100 / win
        bar = "▓" * min(int(pct // 5), 30)
        print(f"\n投影估算: ~{bd['total_tokens']:,} tok / 分档窗口 {win:,} ({pct:.1f}%) {bar}")
        if panic:
            print(f"保命线: {panic:,}（轮内超此线才应急折叠；当前余量 {max(panic - bd['total_tokens'], 0):,}）")
        print(f"折叠计划: _planned_fold={s._planned_fold} 轮 | 已毕业边界 {len(s._tier_boundaries)} 个"
              f" | max_level={s.max_level} | fold_deep_tools={'开' if fold_on else '关'}"
              f" | condense_history_reasoning={'开' if cond_r else '关'}")
    else:
        print(f"\n投影估算: ~{bd['total_tokens']:,} tok（未配 max_effective_context_window，走 recent_window 路径）")
        if s.global_summary:
            print(f"global_summary: {len(s.global_summary)} 字（窗口外轮次摘要）")

    # 段落表（markdown 表格——WebUI 自动渲染成对齐表格；CLI 裸文本也可读。
    # 之前用 {name:<28} 空格对齐——中文段名宽度不稳定导致列参差不齐）
    print("\n段落构成（估算 tok / 占比）：\n")
    # system 段形态标注（append-not-replace 可观测，2026-09-12）：byte-stable=全命中复用；
    # appended vN=新版本追加前缀保持；normalized=归一化单条（断点清账）。live/sidecar 都带。
    _form = str(bd.get("system_form") or "").strip()
    if _form and _form != "-":
        print(f"system 段形态：**{_form}**（append-not-replace 账本；in_history_system={'on' if getattr(s, '_in_history_system', False) else 'off'}）")
    # 施工模式标注（spec s_e1804804）：施工期 history 未装配 + 头部施工牌
    if getattr(s, "_construction_mode", lambda: False)():
        _plaque = next((x for x in bd.get("sections", []) if "施工牌" in str(x.get("name"))), None)
        _pc = f"·施工牌 {_plaque['chars']:,} 字" if _plaque else ""
        print(f"⚙️ **施工模式**（plan 未完成：history 未装配{_pc}——背景以施工牌为准，recall 可查历史）")
    print("| 段落 | 估算 tok | 占比 | 图表 |")
    print("|---|---:|---:|---|")
    # tools schema 提到最前（用户裁定 2026-09-16）：请求级参数、体积大，头部比尾部醒目
    # （记录侧 _install_recorder 已排，此处覆盖 live/sidecar 口径的显示顺序）
    _secs = list(bd["sections"])
    _ts = [x for x in _secs if str(x.get("name", "")).startswith("tools schema")]
    if _ts:
        _secs = _ts + [x for x in _secs if not str(x.get("name", "")).startswith("tools schema")]
    for sec in _secs:
        p = sec["tokens"] * 100 / total
        bar = "█" * min(int(p * 2), 40)
        meta = f"　·　{sec['meta']}" if sec["meta"] else ""
        print(f"| {sec['name']} | {sec['tokens']:,} | {p:.1f}% | {bar}{meta} |")
    print(f"| **合计** | **{bd['total_tokens']:,}** | **100%** | "
          f"{bd['total_chars']:,} 字符 / {sum(x['msgs'] for x in bd['sections']):,} 条消息 |")
    # 标定系数：估算(chars/4)对中文偏低；有实际 react 值时给出换算比，各段占比不受影响
    if last_react:
        pt = (last_react.get("usage") or {}).get("prompt_tokens") or 0
        if pt and bd["total_tokens"]:
            k = pt / bd["total_tokens"]
            print(f"  （标定：chars/4 低估中文 token，实际/估算 ≈ {k:.2f}×；"
                  f"各段按 {k:.1f}× 折算即实际量级，占比不变）")


def _cmd_update_assets(ctx: CommandContext, args):
    """/update-assets [apply] [--force] —— 随包播种资产对比/热更新（pip 升级后用）。
    无参=预览差异表；apply=执行安全更新（装缺+更新未改项）；--force 连本地已改/未知项也覆盖。
    工具脚本/节点插件直接从随包 assets 目录扫描（升级即新版），不在本命令管辖内。"""
    from asset_sync import update_seed_assets
    sub = [a.lower() for a in (args or [])]
    apply = "apply" in sub
    force = "--force" in sub or "force" in sub
    print(update_seed_assets(apply=apply, force=force, workspace=ctx.session.workspace))


def _cmd_agent(ctx: CommandContext, args):
    """/agent [agent_id] —— 切换直接交互的 Agent 目标。
    无参数：列出所有团队成员（含 agent_id、名称、状态）。
    /agent <id>：切换到与该 Agent 直接交互（仅允许 done/idle 状态的 Agent）。
    /agent _main_：切回主 Agent。"""
    reg = getattr(ctx.agent, "registry", None)
    if not reg:
        print("(多 Agent 通信未启用：无 registry)")
        return
    positional = _parse_args(args)[0]
    if not positional:
        # 列出所有团队成员
        team = reg.format_team(exclude_id="", active_window=False)   # 显式查询=全量
        if not team:
            print("(暂无其他活跃 Agent)")
        else:
            print(team)
        cur = getattr(ctx.agent, "_active_target", "_main_")
        print(f"\n当前交互目标：{cur}")
        print("用法：/agent <agent_id>  切换到与该 Agent 直接交互")
        print("      /agent _main_      切回主 Agent")
        return
    target_id = positional[0]
    # 切回主 Agent
    if target_id in ("_main_", "main", "back"):
        ctx.agent._active_target = "_main_"
        print("✅ 已切回主 Agent")
        # 通知 WebUI 刷新
        if ctx.agent.on_event:
            try:
                ctx.agent.on_event({"type": "session_history",
                                    "name": ctx.agent.session.name or "(当前会话)",
                                    "turns": ctx.agent.session.to_history()})
            except Exception:
                pass
        return
    # 切换到子 Agent
    entry = reg.lookup(target_id)
    if entry is None:
        print(f"❌ agent_id='{target_id}' 不在注册表中。用 /agent 查看可用成员。")
        return
    if entry.status == "running":
        print(f"⏳ '{target_id}' 正在执行任务，完成后才能切换直接交互。")
        print("  （可用 wait_subagents 等它完成，或用 agent_ask / agent_notify 与它通信）")
        return
    ctx.agent._active_target = target_id
    print(f"✅ 已切换到与 '{entry.name}' [{target_id}] 直接交互")
    print(f"  模型：{entry.model}，任务：{(entry.task or '(无)')[:60]}")
    # 通知 WebUI 刷新到该 Agent 的 session 历史
    if ctx.agent.on_event and entry.agent:
        try:
            ctx.agent.on_event({"type": "session_history",
                                "name": f"{entry.name} [{target_id}]",
                                "turns": entry.agent.session.to_history()})
        except Exception:
            pass


def build_default_registry() -> CommandRegistry:
    reg = CommandRegistry()
    reg.register("save", _cmd_save,
        "[name]  保存当前会话（日常已自动落盘，此命令用于改名另存或强制再存一次）",
        "/save              强制再存一次（不改名）\n"
        "/save 我的项目     改名另存为新会话")
    reg.register("rename", _cmd_rename,
        "<新名>  重命名当前会话（改名+改存档文件）",
        "/rename 调试工作流\n"
        "/rename 我的 项目 笔记     （可含空格）")
    reg.register("resume", _cmd_resume,
        "<name>  恢复指定会话到内存（历史/计划/自主模式/子Agent 全部恢复；支持分支名或 主线名/分支名）",
        "/resume 我的项目\n"
        "/resume 20260811_013200   （用 /list 查看可用会话 ID）\n"
        "/resume 协助写简历        （恢复分支：分支名，或 主线名/分支名 精确指定）")
    reg.register("list", _cmd_list,
        "列出所有已保存会话（按创建时间倒序；⇢ 前缀=分支）")
    reg.register("branch", _cmd_branch,
        "<分支名> [轮号]  从当前主线某一轮分出记忆支线（带主线上下文做无关任务，不污染主线）",
        "/branch 项目社交卡片制作        带主线全部记忆开支线\n"
        "/branch 协助写简历 15           只带主线前 15 轮记忆开支线\n"
        "  分支目录 <主线>/branches/<分支名>/；支线新内容只写分支，不稀释主线\n"
        "  /resume <主线名> 随时回主线；/resume <分支名> 再回支线\n"
        "  分支调用 id 带锚点前缀（m1000-c1…），与主线物理不撞")
    reg.register("merge", _cmd_merge,
        "[count]  把当前分支最后 count 轮（默认全部）合并回顶层主线（记忆合流，文件不动）",
        "/merge               分支全部自己轮合回主线\n"
        "/merge 3             只合最后 3 轮\n"
        "  轮+事件+toollog 记录 append 到主线（call_id 带分支前缀不撞）；分支保留\n"
        "  工作区文件不动（分支改的就是当前盘面）；主线 /resume 重载即见")
    reg.register("show", _cmd_show,
        "[name]  查看会话详情摘要（不传=当前会话）",
        "/show               查看当前会话摘要\n"
        "/show 我的项目      查看指定会话摘要")
    reg.register("recall", _cmd_recall,
        "<关键词>  在全部历史轮次里搜索，召回匹配轮的完整内容（不含思考过程）",
        "/recall server.py\n"
        "/recall 回退链")
    reg.register("reset", _cmd_reset,
        "重置会话（清空历史、计划、自主模式，system 保留）",
        "⚠️ 不可逆！当前对话历史和计划会被全部清除。")
    reg.register("config", _cmd_config,
        "<key> <value> [key value...]  改运行时配置（可同时改多个）",
        "/config                        查看当前所有配置\n"
        "/config max_steps 100          最大步数\n"
        "/config token_budget 100000    token 预算\n"
        "/config temperature 0.5        温度\n"
        "/config enable_thinking true   思考模式开关\n"
        "/config max_level 4            分档最高级别\n"
        "/config detail_base 1500       步距衰减初始字数\n"
        "/config panic_context_window 160000  保命阀阈值（全局显式覆盖；0=三层链默认：模型卡片 panic_context_window > 卡片窗口×2；轮内超此线才应急折叠，一次压回75%计划水位）\n"
        "/config hook_timeout 300    同步钩子工作流超时秒数（超时结果丢弃不卡主循环；0=不限；async钩子不受限）\n"
        "/config fold_deep_tools true  超深档(超过max_level)轮的工具调用整体折叠成一行标注，保留回复+reasoning原文\n"
        "/config condense_history_reasoning false  历史轮 reasoning 瘦身（默认 true：非当前轮 reasoning 只留最后一句，当前轮全量；存档不受影响可 recall）\n"
        "/config fallback_chain glm,deepseek,qwen   回退链\n"
        "/config scenarios            调用场景策略组管理：list（默认）/ set <名> [描述] <卡1,卡2,...> / add <名> [描述] [卡] / del <名>（default 禁删；链空=跟随主模型）\n"
        "/config dump_projections true  投影转储（调试用；子 Agent 构造时读 settings 同步跟随）\n"
        "/config repos_dir D:\\data\\agt_repos   repos 数据根重定向（绝对路径；空串=回默认 ~/.agt/repos。"
        "只改指向不搬数据；重启生效——迁移：停实例→robocopy 搬 sessions/specs/plans/memories 等→切指向→启动）")
    reg.register("budget", _cmd_budget,
        "查看本次运行 token 消耗（已用 / 预算）")
    reg.register("stats", _cmd_stats,
        "[all]  LLM 调用可靠性统计（per-model 成功/空/截断/错误/completer/tokens/均耗时）",
        "/stats           当前 session 统计\n"
        "/stats all       本仓库全部 session 聚合统计")
    reg.register("model", _cmd_model,
        "[name]  列出/切换 LLM 模型",
        "/model           列出所有可用模型（← 标记当前）\n"
        "/model glm       切换到 glm\n"
        "/model deepseek  切换到 deepseek")
    reg.register("reload_mcp", _cmd_reload_mcp,
        "<name>  重连指定 MCP server（代码修改后生效）",
        "/reload_mcp python-lsp     （mcpServers 键名；repo .mcp.json 与全局 ~/.agt/mcp.json 都查）")
    reg.register("workflows", _cmd_workflows,
        "[reload]  列出/重载 .agent/workflows/ 工作流",
        "/workflows          列出所有工作流（含状态/描述/Coze链接）\n"
        "/workflows reload   重新扫描注册（新增/修改的工作流即时生效）")
    reg.register("memory", _cmd_memory,
        "长期记忆管理（跨 session，~/.agt/repos/<hash>/memories/）",
        "/memory                                    概览（三类记忆统计）\n"
        "/memory list [--type T] [--query Q]        列出记忆（可按类型/关键词过滤）\n"
        "/memory show <id>                          查看单条记忆详情\n"
        "/memory add --type T --title .. --content .. [--tags a,b]  新增记忆\n"
        "/memory delete <id>                        删除记忆\n"
        "/memory search <关键词>                     搜索记忆\n"
        "/memory semantic                           查看当前注入的静态层内容\n"
        "  类型 T：semantic(事实偏好) / episodic(情境经历) / procedural(程序经验)")
    reg.register("logs", _cmd_logs,
        "[N]  查看当前 session 日志尾部（默认30行）",
        "/logs           最近 30 行\n"
        "/logs 100       最近 100 行")
    reg.register("download", _cmd_download,
        "[name|list] [dir] [--force]  下载随包资产（工作流/mcp/脚本）",
        "/download list              查看可下载资产\n"
        "/download before_turn_retrieval     下载指定资产到默认目录\n"
        "/download my_workflow .agent/workflows/   下载到指定目录\n"
        "/download my_wf --force     覆盖已有同名文件")
    reg.register("marketplace", _cmd_marketplace,
        "[--type T]  官方精选市场清单（按类型分组 + 已装态）",
        "/marketplace                    全部条目（工作流/子Agent/插件/技能/工具）\n"
        "/marketplace --type plugin      只看某类（workflow/agent_decl/plugin/skill/tool）")
    reg.register("install", _cmd_install,
        "<name> [--force] [--global]  从市场安装（默认 repo；--global 落 ~/.agt）",
        "/install reload_hot             安装市场条目（落位到 .agent/ 默认目录）\n"
        "/install feedback --force       已安装时覆盖重装\n"
        "/install reload_hot --global    装到用户级全局层 ~/.agt/workflows/（workflow/skill/plugin 支持）")
    reg.register("uninstall", _cmd_uninstall,
        "<name>  卸载市场条目（卸实际已装层：repo/global/both 全卸）",
        "/uninstall reload_hot           卸载并清理落位文件（repo+全局两层）")
    reg.register("skills", _cmd_skills,
        "列出全部可用技能（repo 本地 / 全局已激活 / 外部 ~/.agents/skills 免激活；含全局未激活项）")
    reg.register("skill_equip", _cmd_skill_equip,
        "<技能名>  装备技能（server.py 服务 + services 依赖 + 装配清单冻结应用；重复=replace）",
        "/skill_equip test-svc       装备（能力清单 + 装配应用 + 登记内存）\n"
        "/skill_unequip test-svc     卸载（撤插段/停自有服务/清登记）")
    reg.register("skill_unequip", _cmd_skill_unequip,
        "<技能名>  卸载技能（撤销插段/钩子 + 停自有服务 + 清登记；重启即隐式全卸）")
    reg.register("feedback", _cmd_feedback,
        "[类型] <内容>  提交反馈给作者（bug/建议/问题/赞美）",
        "/feedback 工作流编辑器连线不太灵敏        （默认类型=建议）\n"
        "/feedback bug WebUI 切换会话后白屏        （指定类型=bug）")
    reg.register("web", _cmd_web,
        "[start] [port] | stop | status  按需启停内嵌 Web 服务",
        "/web              启动（默认 8000 端口）+ 自动开浏览器\n"
        "/web 9000         指定端口\n"
        "/web stop         停止服务、释放端口\n"
        "/web status       查看服务状态")
    reg.register("snapshot", _cmd_snapshot,
        "list | restore <序号|sha> [--git reset]  工作区快照回溯（检查点）",
        "/snapshot list          列出所有快照点\n"
        "/snapshot restore 3     回溯到第 3 个快照之前（撤销该轮及之后的文件改动+对话）\n"
        "/snapshot restore a1b2  用 sha 前缀回溯\n"
        "/snapshot restore 3 --git reset   检查点后有 git 提交时：真仓库 HEAD 一并退到\n"
        "                                  检查点时刻（默认拦截防撞车；被退提交 reflog 可找回）")
    reg.register("rewind", _cmd_rewind,
        "[count] [--soft] [--git reset]  回溯到 count 个 turn 之前（撤销最近 count 轮，默认1）",
        "/rewind            撤销最近 1 轮（对话+文件改动）\n"
        "/rewind 3          撤销最近 3 轮\n"
        "/rewind -soft      只回滚会话：对话截断，该轮产生的文件改动/代码全保留\n"
        "/rewind --git reset  检查点后有 git 提交时一并退 HEAD（否则默认拦截并提示）")
    reg.register("clean", _cmd_clean,
        "清空工作区快照仓库（.agt/snapshots）从 0 开始——释放磁盘；清理前各轮的 /rewind 失效",
        "/clean             删除整个快照仓库（下一轮起自动重建、重新累积）\n"
        "  ⚠️ 清理前各轮的 /rewind /snapshot restore 失效（快照对象已删）")
    reg.register("ask", _cmd_ask,
        "<问题>  无状态旁路询问（agent_ask 同款链路，对象=当前会话）：拷贝完整上下文投影 + 临时 agent 回答，只回应不进历史",
        "/ask 这个正则什么意思？                  旁路询问（完整上下文 + 临时 agent 可自查文件/记忆）\n"
        "  回答以系统消息送达，不落 events.jsonl（刷新即消失）；\n"
        "  临时 agent 只读工具可用/写类拒绝/60s 无收敛清空工具逼答（与 agent_ask 完全同链路）")
    reg.register("rag", _cmd_rag,
        "build | config [k v] | stats | query <词>  RAG 文档库管理",
        "/rag stats                         查看索引状态\n"
        "/rag config                        查看当前配置\n"
        "/rag config docs_dir ./docs        设置文档目录\n"
        "/rag config embed_model_path ./m3e 设置 embedding 模型路径\n"
        "/rag build                         建库（同步执行，打印进度）\n"
        "/rag query 认证模块                 查询测试")
    reg.register("tools", _cmd_tools,
        "[关键词]  列出所有工具（按来源分组：内置/MCP/工作流/LSP）",
        "/tools              列出全部\n"
        "/tools edit         过滤含 'edit' 的工具\n"
        "/tools mcp          过滤 MCP 工具")
    reg.register("call", _cmd_call,
        '[yes] tool_name({"arg":"val"})  手动调用工具',
        '/call read_file({"path":"README.md"})             纯调用（仅显示结果）\n'
        '/call yes grep({"pattern":"TODO","path":"."})      结果注入 Agent 上下文\n'
        '  yes = 工具结果以 user 消息注入（模型下一步能看到）\n'
        '  不加 yes = 结果仅显示，不影响 Agent')
    reg.register("update", _cmd_update,
        "检查并升级到 PyPI 最新版（editable/本地安装自动跳过）")
    reg.register("plugins", _cmd_plugins,
        "[enable|disable <名>|reload|move <名>]  插件管理（发现/启用/禁用/热重载/层间转移）",
        "/plugins                    列出全部插件（版本/来源/启停状态）\n"
        "/plugins enable <名>        启用（/plugins reload 后生效）\n"
        "/plugins disable <名>       禁用\n"
        "/plugins reload             全量重载（改 backend.py 后热生效）\n"
        "/plugins move <名> [--to repo] [--force]  已装插件层间转移（默认 → 全局；成功后自动热重载）\n"
        "  插件目录：<repo>/.agent/plugins/<名>/ 或全局层（AGT_DIR）/plugins/<名>/（repo 级覆盖全局同名）")
    reg.register("reload", _cmd_reload,
        "models|tools|plugins  热重载：模型配置/脚本工具/引擎插件 改后免重启生效",
        "/reload models\n"
        "  改 models.json / 修 model id / 换 token 后执行；主 llm 同名刷新 + utility 通道重建\n"
        "/reload tools\n"
        "  改 .agent/tools/（默认目录；旧 tools/builtin/ 兼容）的 agt_register 脚本后执行；重扫 + 摘旧挂新，秒级生效\n"
        "/reload plugins\n"
        "  改 .agent/plugins/*/backend.py 后执行；全卸重装（工具/命令/路由/钩子注册表重建）")
    reg.register("restart", _cmd_restart,
        "[消息]  看门狗式重启：退出→自动重启→恢复session/端口→推送消息（改完源码生效用）",
        "/restart                     重启并恢复当前会话\n"
        "/restart 继续刚才的任务       重启恢复后自动发送该消息\n"
        "  改了 agt 源码(src/)后用它让新代码生效；日志 ~/.agt/restart.log")
    reg.register("hook", _cmd_hook,
        "[位置] [工作流名] [on|off]  查看/切换钩子运行时开关（内存，重启复位）",
        "/hook                      列出所有钩子位置+工作流+开关状态\n"
        "/hook before_turn          列出 before_turn 位置的工作流\n"
        "/hook before_turn off      整位禁用 before_turn 所有钩子\n"
        "/hook before_turn wiki_auto_query off   禁用单个工作流\n"
        "  运行时开关（内存不落盘），调试临时关钩子用；持久化用编辑器勾选 meta.enabled")
    reg.register("hold", _cmd_hold,
        "[on [分钟]|off]  挂起/恢复 react（on=下一步开始前暂停；on <分钟>=到点自动恢复）",
        "/hold on       ⏸ 挂起：react 将在下一步开始前暂停，直到恢复\n"
        "/hold on 30    ⏸ 挂起并在 30 分钟后【自动恢复】（进程内定时器；重启失效则保持挂起，需手动 off）\n"
        "/hold off      ▶ 立即恢复（同时取消自动恢复定时器）\n"
        "  WebUI 控件栏也有 ⏸ 按钮快捷控制（/api/hold）\n"
        "  与 /continue 的区别：/hold 暂【进行中】的轮（阻塞在轮内，不中断）；\n"
        "  /continue 续跑【已中断】的轮（轮已结束无 answer）——两者不可互换")
    reg.register("verbose", _cmd_verbose,
        "[on|off]  前端过程渲染开关（off=工具调用过程不渲染，只显示第 N 步进度；内存态）",
        "/verbose off      🔇 关闭过程渲染：tool_call/result/progress/thinking/stream 全跳过，"
        "只显示「— 第 N 步 —」进度行\n"
        "/verbose on       🔊 恢复完整渲染\n"
        "/verbose          切换\n"
        "  内存态（重启复位 on，与 /hook 同语义）；切换广播全部页面；历史轮渲染随当前开关")
    reg.register("continue", _cmd_continue,
        "[分钟]  继续被中断的轮（断点续跑，不新增消息）；带分钟数=延时执行",
        "/continue          立刻继续（等同 WebUI 中断轮的「继续」按钮）\n"
        "/continue 30       30 分钟后自动继续（进程内定时器，重启后失效需重设）\n"
        "  续跑 = 从断点接着跑原轮（不新增 user_message）；已完成的步骤完整保留")
    reg.register("pending", _cmd_pending,
        "[-each|-merge] [message]  排队一条用户消息：不打断当前轮，任务结束后自动作为新消息注入",
        "/pending 修复登录页样式，完成后告诉我   📥 排队下一个需求（agent 正忙时写好，不打断当前任务）\n"
        "/pending -each 需求A    逐条成轮：每条排队项独立一轮（原文、普通消息气泡），适合互不相关的需求\n"
        "/pending -merge 需求B   显式合并（默认）：轮结束时队列里的排队项拼成一条消息开一轮\n"
        "/pending list    查看队列（[合并]/[逐条] 标注）\n"
        "/pending clear   清空队列\n"
        "  与插话的区别：直接发消息=插话（步边界注入当前轮，模型可改向）；\n"
        "  /pending=等当前轮【完整结束】后才作为新 user_message 开新一轮")
    reg.register("debug", _cmd_debug,
        "prompt <提示词>  调试用：按当前上下文投影直接调 LLM，不落盘不执行，打印完整回包\n"
        "hook <提示词>    调试用：以提示词触发 before_turn 钩子，不落盘，钩子跑完即 return",
        "/debug prompt 你好，介绍下你自己\n"
        "  投影=当前 session 状态+提示词；tool_calls 只展示不执行；\n"
        "  session/events 零写入（llm_calls.jsonl 仍记录，/stats 可观测）\n"
        "/debug hook 帮我查一下上周的部署记录\n"
        "  以提示词为 user_message 真实触发 before_turn 钩子（检索/意图识别）；\n"
        "  不 start_turn 不进主循环；打印注入结果 + system-reminder 预览；\n"
        "  轨迹进观测页 wf runs，session 未受影响")
    reg.register("status", _cmd_status,
        "实例状态总览：模型/队列/子进程树(PID+命令行)/后台服务/团队/钩子（诊断卡死首选）",
        "/status            全量状态；busy 长时间无进展时看进程树——\n"
        "                    run_shell 启动的卡住进程一目了然，taskkill <pid> 解围")
    reg.register("context", _cmd_context,
        "上下文堆积情况：最近react实际tokens + 投影各段(system/折叠/各档/当前/tail)估算占比",
        "/context\n"
        "  长会话想知道「上下文都被什么吃了」时用；段落占比直接对应\n"
        "  messages_for_llm 装配顺序，配合 /stats 折线看缓存命中。")
    reg.register("update-assets", _cmd_update_assets,
        "[apply] [--force]  随包播种资产对比/热更新（pip 升级后把旧工作流/声明刷成新版）",
        "/update-assets           预览：哪些资产落后/本地已改/缺失（不动文件）\n"
        "/update-assets apply     执行安全更新（装缺 + 更新本地未改过的；已改过的跳过保护）\n"
        "/update-assets apply --force   连本地已改/未知状态的也覆盖（基线刷新，慎用）\n"
        "  判定：三方 hash（随包/本地/播种基线 seed_state.json）——本地没改过的才自动更新；\n"
        "  更新即生效（工作流每轮重扫/声明每次读取），无需 /restart。通常配合 /update 升级后使用。")
    reg.register("agent", _cmd_agent,
        "[agent_id]  列出/切换直接交互的 Agent 目标",
        "/agent              列出所有团队成员（agent_id/名称/状态/recap）\n"
        "/agent coder        切换到与 coder 直接交互\n"
        "/agent _main_       切回主 Agent\n"
        "  仅允许 done/idle 状态的子 Agent；running 的需等完成后才能切换")
    reg.register("exit", _cmd_exit,
        "优雅退出（= /quit = 裸词 quit）：等当前任务完成后退出；agt-web 模式会关掉整个服务",
        "/exit              退出（所有入口可用：CLI/WebUI/stdin 驱动）\n"
        "/quit              同上（别名）")
    reg.register("quit", _cmd_exit, "同 /exit（别名）")
    # /help 需要访问 reg 自身，单独绑
    reg.register("help", lambda ctx, args: reg.print_help(), "显示本帮助")
    # 插件注册的命令追加（plugins.load_plugins 时记入运行时表；三处构建点自动生效）
    try:
        import plugins as _plugins_mod
        _plugins_mod.append_commands(reg)
    except Exception:
        pass
    return reg
