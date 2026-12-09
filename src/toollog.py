"""toollog.py —— 工具调用详情库（append-only JSONL 落盘）。

设计：ToolCall 只存 call_id，完整 name/arguments/result 存本库。组装上下文（session.
_steps_to_messages）时按 call_id 召回 + 按步距衰减摘要。落盘用 JSONL 流式 append——
record 一行，O(1)，不再随 session 全量重写。

文件：<sessions_root>/toollog.jsonl（repo 共享一份）。record 在 session name 就绪前 buffer
在内存；set_path 后若文件不存在则 flush 内存全量建立，之后纯 append（buffer→flush→append
状态机，和 log.py 的 SessionLogHandler 同思路）。

进程级共享（内存治理 2026-11-24）：同进程同 sessions_root 的所有 ToolLog 实例共享一份
_data（_ToolLogStore 单例，按 sessions_root 键控）——旧实现每个 Session 各自整表 load
共享 jsonl（数十 MB、数万条）成 N 份全量副本，现在 N 份→1 份。call_id 自带会话前缀
（<sid>-N）全局唯一，counter 按前缀分区存 store.counters；record/append 持 store 锁
（多 session 线程并发 append 同一 jsonl 不再交错）。公开接口签名全部不变。

距离衰减：limit(d)=max(FLOOR, BASE-d*STEP)，d=步距（最近步 d=0）；入参/结果各自按 limit 摘。
"""
from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from tools import Tool

_LOGGER = logging.getLogger("agt.toollog")

# —— 距离衰减参数（模块级变量，运行时可 set_detail_params 改）——
DETAIL_BASE = 1500   # 当前步（d=0）的最大摘要字数
DETAIL_STEP = 15     # 每远一步减少的字数
DETAIL_FLOOR = 20    # 最远也至少保留的字数


def detail_limit(distance: int, base: int = None,
                 step: int = None, floor: int = DETAIL_FLOOR) -> int:
    """按步距算本次工具调用的摘要上限字数。base/step 留空时动态读模块变量（运行时可改）。"""
    if base is None:
        base = DETAIL_BASE
    if step is None:
        step = DETAIL_STEP
    if distance <= 0:
        return base
    return max(floor, base - distance * step)


def set_detail_params(base: int = None, step: int = None):
    """运行时设置步距衰减参数（base=当前步最大摘要字数, step=每远一步减少字数）。"""
    global DETAIL_BASE, DETAIL_STEP
    if base is not None:
        DETAIL_BASE = base
    if step is not None:
        DETAIL_STEP = step


# ========== 进程级共享 store（按 sessions_root 键控） ==========

class _ToolLogStore:
    """同进程同 sessions_root 的 ToolLog 共享一份数据：_data + 落盘路径 + 各前缀 counter。

    lock 保护 data/counters/path 读写与 jsonl append——多 session 线程并发 record 时
    行序不交错（修复旧实现多实例各自 open append 同一文件的潜在交错）。

    惰性口径（内存治理 2026-12-07）：lazy=True 时 _data 只驻留近期轮预载集 + 少量热条目，
    其余条目 get/view miss → 按主键查 db → lru（LRU 缓存，容量 _TL_LRU_CAP）。"""
    __slots__ = ("data", "path", "counters", "lock", "loaded",
                 "db_lock", "db_done", "db_bad", "lazy", "lru")

    def __init__(self):
        self.data: dict[str, dict] = {}       # call_id -> entry（全 repo 共享；lazy 态只含预载集）
        self.path: Optional[Path] = None      # 绑定的共享 jsonl 路径
        self.counters: dict[str, int] = {}    # prefix（可为 ""）-> 已用最大序号 N
        self.lock = threading.RLock()
        self.loaded = False                   # jsonl 是否已整表读入（同 store 只读一次）
        # —— toollog 入表（用户裁定 2026-12-06）——
        self.db_lock = threading.RLock()      # 串行化本 store 的 db 句柄重建（与 lock 分开，避免长写阻塞投影）
        self.db_done: Optional[bool] = None   # None=未查 / True=已迁移（读写走 db）/ False=未迁移（走 jsonl）
        self.db_bad = False                   # db 不可用（损坏/无权限）→ 本 store 生命周期内降级 jsonl
        # —— 惰性查表（2026-12-07 内存治理）——
        self.lazy = False                     # True=db 惰性模式：data 只驻留预载集，miss 走 _lazy_fetch
        self.lru: "OrderedDict[str, dict]" = OrderedDict()   # 查表命中的热条目缓存（FIFO 逐出）


_STORES: dict[str, "_ToolLogStore"] = {}
_STORES_GUARD = threading.Lock()


def _store_key(sessions_root) -> str:
    try:
        return str(Path(sessions_root).resolve())
    except Exception:
        return str(sessions_root)


def store_for(sessions_root) -> _ToolLogStore:
    """取（或建）sessions_root 对应的进程级共享 store。"""
    k = _store_key(sessions_root)
    with _STORES_GUARD:
        st = _STORES.get(k)
        if st is None:
            st = _ToolLogStore()
            _STORES[k] = st
        return st


# ========== toollog 入表（SQLite，用户裁定 2026-12-06） ==========
# 背景：repo 共享 toollog.jsonl 的冷态整表读是 restart 后最大单项（生产 102MB/3 万行 ≈ 47s）。
# 流程：启动 session 后备份 jsonl 一份 → 后台线程分批迁入 sessions 根/render_chars.db 的
# toollog 表 → 写 tl_meta 'done' 标记 → 下次启动直接读表（1-2s），跳过 jsonl 解析。
# jsonl 继续 append（dashboard 回填读它 / 人类可读存档 / 迁移失败与损坏时回退兜底）。
# 未标记（未迁移 / 迁移中 / 迁移失败 / db 不可用）→ 行为与旧实现完全一致。

TL_DB_NAME = "render_chars.db"           # 与 session.py 的 step_rsn/turn_rsn 同库（WAL 多连接安全）
TL_MIGRATE_MIN_BYTES = 5 * 1024 * 1024   # jsonl 超过此体积才自动起后台迁移线程
TL_BATCH = 2000                          # 迁移/读表每批行数
_TL_LRU_CAP = 1000                       # 惰性查表 LRU 缓存容量（条；热条目驻留上限）
_TL_DDL = (
    "CREATE TABLE IF NOT EXISTS toollog("
    "call_id TEXT PRIMARY KEY, name TEXT, arguments TEXT, result TEXT,"
    " step INTEGER, turn INTEGER)",
    "CREATE TABLE IF NOT EXISTS tl_meta(k TEXT PRIMARY KEY, v TEXT)",
)
_TL_COLS = "call_id,name,arguments,result,step,turn"
_TL_INSERT = f"INSERT OR REPLACE INTO toollog({_TL_COLS}) VALUES (?,?,?,?,?,?)"

_TL_CONNS: dict = {}          # sessions 根键 -> sqlite3.Connection
_TL_CONNS_GUARD = threading.Lock()
_TL_MIGRATING: set = set()    # 正在后台迁移的 sessions 根键（多 session 实例只起一条线程）
_TL_MIGRATE_GUARD = threading.Lock()


def _tl_db(sessions_root, create: bool = True):
    """sessions 根下共享 SQLite 连接（render_chars.db，WAL）。失败 → None（调用方降级 jsonl）。
    toollog.py 不 import session（循环依赖），连接/建表自带；与 step_rsn 表同库共存。"""
    try:
        root = Path(sessions_root)
    except Exception:
        return None
    key = _store_key(root)
    with _TL_CONNS_GUARD:
        conn = _TL_CONNS.get(key)
        if conn is None:
            try:
                root.mkdir(parents=True, exist_ok=True)
                c = sqlite3.connect(str(root / TL_DB_NAME), timeout=30,
                                    check_same_thread=False)
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("PRAGMA synchronous=NORMAL")   # WAL+NORMAL：崩溃安全且不必每步 fsync
                conn = c
                _TL_CONNS[key] = conn
            except Exception:
                _LOGGER.warning("toollog db 不可用（降级 jsonl）：%s", root, exc_info=True)
                return None
        if create:
            try:
                for ddl in _TL_DDL:
                    conn.execute(ddl)
                conn.commit()
            except Exception:
                _LOGGER.warning("toollog 建表失败（降级 jsonl）：%s", root, exc_info=True)
                return None
        return conn


def close_db_handles(sessions_root=None):
    """关闭（并丢弃）toollog 的 db 连接缓存；sessions_root 留空=全部（测试/工具用）。"""
    with _TL_CONNS_GUARD:
        keys = list(_TL_CONNS) if sessions_root is None else [_store_key(sessions_root)]
        for k in keys:
            conn = _TL_CONNS.pop(k, None)
            try:
                conn and conn.close()
            except Exception:
                pass


def _tl_meta_get(conn, k: str):
    """读 tl_meta 的 v（表缺失/异常 → None）。"""
    try:
        row = conn.execute("SELECT v FROM tl_meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else None
    except Exception:
        return None


def _tl_meta_put(conn, k: str, v: str) -> bool:
    """写 tl_meta（失败 False）。"""
    try:
        conn.execute("INSERT OR REPLACE INTO tl_meta(k, v) VALUES (?,?)", (k, v))
        conn.commit()
        return True
    except Exception:
        return False


def _entry_to_row(e: dict) -> tuple:
    """entry dict → toollog 表一行（arguments 用 json.dumps 保真）。"""
    return (str(e.get("call_id") or ""), str(e.get("name") or ""),
            json.dumps(e.get("arguments") if e.get("arguments") is not None else {},
                       ensure_ascii=False),
            str(e.get("result") if e.get("result") is not None else ""),
            e.get("step"), e.get("turn"))


def _row_to_entry(row) -> Optional[dict]:
    """toollog 表一行 → entry dict（arguments json.loads 还原；坏行返回 None）。"""
    cid, name, args, result, step, turn = row
    cid = str(cid or "")
    if not cid:
        return None
    arguments: object = {}
    if args:
        try:
            arguments = json.loads(args)
        except Exception:
            arguments = {}
    if not isinstance(arguments, dict):     # 旧记录可能是非 dict（原样保留，与 jsonl 口径一致）
        pass
    return {"call_id": cid, "name": name or "", "arguments": arguments,
            "result": result or "", "step": step, "turn": turn}


def _tl_sync_tail(conn, jsonl_path, stats=None) -> int:
    """db 模式下的 jsonl 尾增量同步：把 jsonl 比 tl_meta 'pos' 多出的行补进表（幂等）。

    覆盖两类漏写：① 迁移完成时旧代码进程（只写 jsonl）继续 append 的行；② 迁移收尾与
    record 双写切换瞬间的并发 append。pos 每次同步后前移到 EOF（下次只扫新增），
    已双写进表的行重复插入幂等无害。异常 → 原 pos（读侧照常不阻塞）。"""
    try:
        size = jsonl_path.stat().st_size
        pos = int(_tl_meta_get(conn, "pos") or 0)
    except Exception:
        return 0
    if size == pos:
        return pos
    start = pos if 0 <= pos <= size else 0     # 文件被重写/截断 → 全量补扫一次
    st_ = stats if stats is not None else {"bad": 0}
    try:
        newpos = _tl_scan_into(conn, jsonl_path, start, st_)
    except Exception:
        return pos
    _tl_meta_put(conn, "pos", str(newpos))
    return newpos


def _store_fill_counters(conn, st) -> int:
    """只扫 call_id 单列恢复各前缀 counter（惰性口径下 arguments/result 不再整表读入，
    counter 必须仍按全表推导——否则 next_id 与表内既有 id 撞号）。返回扫描行数。"""
    n = 0
    cur = conn.execute("SELECT call_id FROM toollog")
    while True:
        rows = cur.fetchmany(TL_BATCH)
        if not rows:
            break
        for (cid,) in rows:
            pfx, k = _split_call_id(str(cid or ""))
            if k > 0:
                st.counters[pfx] = max(st.counters.get(pfx, 0), k)
            n += 1
    return n


def _store_fill_from_db(conn, st, preload_ids=None) -> int:
    """把 toollog 表读入共享 store（arguments 还原 + counter 按 call_id 推导）。返回读入行数。

    惰性口径（内存治理 2026-12-07）：preload_ids 非 None → 只预载这些 call_id（近期轮引用集），
    置 st.lazy=True——其余条目 get/view miss 时按主键查 db 进 LRU，不再全表驻留内存；
    counter 仍按全表 call_id 单列扫描恢复。
    preload_ids=None → 整表读入（旧行为；测试/工具/非 session 调用方兼容）。"""
    total = _store_fill_counters(conn, st)
    if preload_ids is None:
        n = 0
        cur = conn.execute(f"SELECT {_TL_COLS} FROM toollog")
        while True:
            rows = cur.fetchmany(TL_BATCH)
            if not rows:
                break
            for row in rows:
                e = _row_to_entry(row)
                if e is None:
                    continue
                st.data[e["call_id"]] = e
                n += 1
        return n
    st.lazy = True
    ids = [str(c) for c in (preload_ids or []) if c]
    n = 0
    for i in range(0, len(ids), TL_BATCH):
        chunk = ids[i:i + TL_BATCH]
        ph = ",".join("?" for _ in chunk)
        for row in conn.execute(
                f"SELECT {_TL_COLS} FROM toollog WHERE call_id IN ({ph})", chunk):
            e = _row_to_entry(row)
            if e is not None and e["call_id"] not in st.data:
                st.data[e["call_id"]] = e
                n += 1
    return n


def _tl_backup(jsonl_path: Path) -> Optional[str]:
    """迁移前备份 jsonl → <同名>.bak（已存在则覆盖：done 后不再迁移，只备一次）。
    返回备份路径字符串；失败 None（调用方据此放弃迁移）。

    ⚠ 不用 shutil.copy2：Windows 上它的 copystat 会让并发的 jsonl append 拿到
    PermissionError（2026-12-06 实测 200 次写丢 30+ 行）——copyfile 只读源文件、
    不动元数据，与 append 完全兼容。"""
    bak = jsonl_path.with_name(jsonl_path.name + ".bak")
    try:
        shutil.copyfile(str(jsonl_path), str(bak))
        return str(bak)
    except Exception:
        _LOGGER.warning("toollog 备份失败（放弃迁移）：%s", jsonl_path, exc_info=True)
        return None


def _tl_scan_into(conn, path: Path, start: int, stats: dict) -> int:
    """从字节位置 start 起分批读 jsonl 插入 toollog 表；返回读到的字节位置。
    坏行（JSON 解析失败）跳过计数；末尾半行（无换行、解析失败）不回退位置——留给下一轮补扫。"""
    pos = start
    pending: list = []

    def _flush():
        if pending:
            conn.executemany(_TL_INSERT, pending)
            conn.commit()
            pending.clear()

    with open(path, "rb") as f:
        if start:
            f.seek(start)
        for raw in f:
            complete = raw.endswith(b"\n")
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                pos += len(raw)
                continue
            try:
                e = json.loads(line)
            except Exception:
                if not complete:
                    break                    # 半行：位置不前进，下一轮补扫
                stats["bad"] += 1
                pos += len(raw)
                continue
            cid = e.get("call_id") if isinstance(e, dict) else None
            if not cid:
                stats["bad"] += 1
                pos += len(raw)
                continue
            pending.append(_entry_to_row(e))
            pos += len(raw)
            if len(pending) >= TL_BATCH:
                _flush()
    _flush()
    return pos


def migrate_toollog_to_db(sessions_root, jsonl_path=None, dry_run: bool = False) -> dict:
    """把共享 toollog.jsonl 整表迁入 <sessions_root>/render_chars.db 的 toollog 表（幂等）。

    步骤：查 tl_meta 'done'（已迁移 → 直接返回）→ 备份 jsonl → toollog.jsonl.bak →
    分批 INSERT OR REPLACE（坏行跳过计数）→ 写 tl_meta done。
    并发安全：迁移期间新 append 的行先由尾补扫兜住（写 done 前 + 写 done 后各补一轮）；
    写 done 后 session 的 record 双写接管（重复插入幂等）。
    任何异常 → 不写标记（下次启动仍走 jsonl，可重试；表里半成品行无害——读侧只认标记）。

    dry_run=True 只统计（建内存库、不备份、不落盘）。
    返回 {status: done|already|dry-run|failed|no-file, rows, bad, backup, seconds, error}。"""
    t0 = time.time()
    root = Path(sessions_root)
    jp = Path(jsonl_path) if jsonl_path else (root / "toollog.jsonl")
    out = {"status": "failed", "rows": 0, "bad": 0, "backup": None,
           "seconds": 0.0, "error": ""}
    if not jp.exists():
        out["status"] = "no-file"
        return out
    stats = {"bad": 0}
    try:
        conn = sqlite3.connect(":memory:") if dry_run else _tl_db(root, create=True)
        if conn is None:
            out["error"] = "db 不可用"
            return out
        for ddl in _TL_DDL:
            conn.execute(ddl)
        if not dry_run and _tl_meta_get(conn, "done") is not None:
            out["status"] = "already"
            return out
        if not dry_run:
            out["backup"] = _tl_backup(jp)
            if out["backup"] is None:
                out["error"] = "备份失败"
                return out
        size0 = jp.stat().st_size
        pos = _tl_scan_into(conn, jp, 0, stats)
        out["rows"] = conn.execute("SELECT COUNT(*) FROM toollog").fetchone()[0] if not dry_run else None
        if dry_run:
            out["status"] = "dry-run"
            out["rows"] = conn.execute("SELECT COUNT(*) FROM toollog").fetchone()[0]
            out["bad"] = stats["bad"]
            out["seconds"] = round(time.time() - t0, 2)
            return out
        # 尾增量补扫：迁移期间（读过 size0 之后）append 的行
        for _ in range(2):
            new_pos = _tl_scan_into(conn, jp, pos, stats)
            if new_pos <= pos:
                break
            pos = new_pos
        if not _tl_meta_put(conn, "done", str(int(time.time()))):
            out["error"] = "写标记失败"
            return out
        # 标记已写：本进程的 store 立即转 db 模式（record 双写接管），再补一轮尾增量闭合窗口
        try:
            st = store_for(root)
            st.db_done = True
            pos = _tl_scan_into(conn, jp, pos, stats)
        except Exception:
            pass
        _tl_meta_put(conn, "pos", str(pos))   # 尾增量水位：下次启动读表前只补扫其后的新增行
        out["status"] = "done"
        out["rows"] = conn.execute("SELECT COUNT(*) FROM toollog").fetchone()[0]
        out["bad"] = stats["bad"]
        out["seconds"] = round(time.time() - t0, 2)
        return out
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
        _LOGGER.warning("toollog 入表失败（下次启动仍读 jsonl）：%s", jp, exc_info=True)
        return out
    finally:
        if dry_run:
            try:
                conn.close()      # noqa: F821  (dry-run 内存库交还)
            except Exception:
                pass


def start_background_migration(sessions_root, jsonl_path=None) -> bool:
    """jsonl 体积超阈值且未迁移 → 起后台 daemon 线程迁移（同根只起一条）。返回是否起了线程。"""
    try:
        jp = Path(jsonl_path) if jsonl_path else (Path(sessions_root) / "toollog.jsonl")
        if not jp.exists() or jp.stat().st_size < TL_MIGRATE_MIN_BYTES:
            return False
    except Exception:
        return False
    key = _store_key(sessions_root)
    with _TL_MIGRATE_GUARD:
        if key in _TL_MIGRATING:
            return False
        _TL_MIGRATING.add(key)

    def _run():
        try:
            r = migrate_toollog_to_db(sessions_root, jp)
            if r.get("status") in ("done", "already"):
                _LOGGER.info("toollog 已入表 %s：%s 行 / 坏行 %s / %.1fs（%s）",
                             jp, r.get("rows"), r.get("bad"), r.get("seconds"),
                             r.get("backup") or "无备份")
            else:
                _LOGGER.warning("toollog 入表未完成（%s / %s）——下次启动仍读 jsonl",
                                r.get("status"), r.get("error"))
        except Exception:
            _LOGGER.warning("toollog 后台入表异常（下次启动仍读 jsonl）", exc_info=True)
        finally:
            with _TL_MIGRATE_GUARD:
                _TL_MIGRATING.discard(key)

    threading.Thread(target=_run, name="toollog-migrate", daemon=True).start()
    return True


def _split_call_id(call_id: str) -> tuple:
    """把 call_id 拆成 (prefix, N)；不匹配返回 ("", -1)。
    识别形态：<sid>-N（a-1024 / a-coder-3，尾段纯数字）与旧无前缀 cN；分支锚点时代
    m1000-c1 尾段非数字 → ("", -1)（不顶 counter，记录本身仍可 get 召回）。"""
    cid = call_id or ""
    if "-" in cid:
        head, tail = cid.rsplit("-", 1)
        if head and tail.isdigit():
            return head, int(tail)
        return "", -1
    if cid.startswith("c") and cid[1:].isdigit():
        return "", int(cid[1:])
    return "", -1


class ToolLog:
    """工具调用详情库：call_id -> {name, arguments, result, step, turn}。

    进程级共享 store + JSONL append 落盘。实例状态机：
      未绑定（buffer）：record 只进本实例 _buffer（session name/sessions_root 未就绪）
      已绑定 store：record 进共享 _data + append 一行；set_path 时文件不存在则 flush 全量建立
    """

    def __init__(self, prefix: str = ""):
        # session 前缀（用户提案 2026-10-09 二轮定稿）：call_id = "<session_id>-N"（如 a-1024 /
        # b-35）——session_id 就是会话目录名（字母 id），归属从 id 直读、跨 session 物理不撞。
        # 一个 repo 共用一份 toollog.jsonl（sessions 根下），各 session 只 append + 只数自己的 N。
        self._prefix = (prefix or "").strip()
        self._store: Optional[_ToolLogStore] = None   # 绑定后指向进程级共享 store
        self._buffer: dict[str, dict] = {}            # 未绑定时的内存缓冲（bind/set_path 时并入）
        self._local_counter = 0                        # 未绑定态的私有 counter（绑定后弃用）

    # ---- 进程级共享绑定 ----

    @classmethod
    def shared(cls, sessions_root, prefix: str = "") -> "ToolLog":
        """取绑定进程级共享 store 的 ToolLog：同 sessions_root 的所有实例共享一份数据/
        落盘/counter 分区（N 份全量副本 → 1 份）。"""
        tl = cls(prefix=prefix)
        tl.bind(sessions_root)
        return tl

    def bind(self, sessions_root, prefix: str = "") -> list:
        """绑定 sessions_root 的共享 store（幂等）；buffer 态积累的记录并入 store
        （counter 一并按记录自身前缀恢复）。prefix 非空时校准本实例前缀。
        返回并入的 buffer entries（供 set_path 对已存在文件补 append）。"""
        st = store_for(sessions_root)
        with st.lock:
            merged = list(self._buffer.values())
            for cid, e in self._buffer.items():
                st.data[cid] = e
                pfx, n = _split_call_id(cid)
                if n > 0:
                    st.counters[pfx] = max(st.counters.get(pfx, 0), n)
            self._buffer = {}
            self._store = st
            if prefix:
                self._prefix = (prefix or "").strip()
            return merged

    @property
    def _data(self) -> dict:
        """兼容旧直接访问：绑定后 = 共享 store 数据；未绑定 = 本实例 buffer。"""
        return self._store.data if self._store is not None else self._buffer

    @property
    def _path(self) -> Optional[Path]:
        """兼容旧直接访问（server.py dashboard 回填读它）：当前绑定 store 的落盘路径。"""
        return self._store.path if self._store is not None else None

    def next_id(self) -> str:
        """生成调用 id：<session_id>-N（如 a-1024）；无前缀（旧路径/未绑定）退 cN 兼容。
        counter 按前缀分区存共享 store——同前缀多实例连续编号，跨前缀互不顶号。"""
        if self._store is not None:
            with self._store.lock:
                n = self._store.counters.get(self._prefix, 0) + 1
                self._store.counters[self._prefix] = n
        else:
            self._local_counter += 1
            n = self._local_counter
        return f"{self._prefix}-{n}" if self._prefix else f"c{n}"

    def _own_counter_from(self, call_id: str) -> int:
        """提取本前缀的序号（不匹配返回 -1）：共享 toollog 里别的 session 的记录不顶本 counter。
        兼容旧存档 id 形态：c1/c2…（2026-10-09 前的主线）、m1000-c1…（分支锚点前缀时代）。"""
        cid = call_id or ""
        if self._prefix:
            head = self._prefix + "-"
            tail = cid[len(head):]
            if cid.startswith(head) and tail.isdigit():
                return int(tail)
            return -1
        return int(cid[1:]) if cid.startswith("c") and cid[1:].isdigit() else -1

    def record(self, call_id: str, name: str, arguments: dict,
               result: str, step: Optional[int] = None,
               turn: Optional[int] = None) -> dict:
        """记录一次工具调用的完整详情；已绑定且路径就绪时同步 append 一行到 jsonl。"""
        entry = {"call_id": call_id, "name": name,
                 "arguments": arguments or {}, "result": result or "",
                 "step": step, "turn": turn}
        st = self._store
        if st is not None:
            with st.lock:
                st.data[call_id] = entry
                if st.path is not None:
                    self._append_line(entry)
                    self._db_put(entry)   # db 模式双写（jsonl 仍 append：dashboard 回填/存档/回退兜底靠它）
        else:
            self._buffer[call_id] = entry
        return entry

    def result_len_map(self, call_ids) -> dict:
        """批量取 result 长度映射 {call_id: len}（_shape_weight_tables 体量预扫描用——
        惰性口径下逐条 get() 会变成 ~3 万次点查 + LRU 抖动，改一条 SQL IN 批量取）。
        非惰性模式直接 dict 查驻留集；db 不可用/表 miss 的 id 回退驻留集；仍无 → 不在映射
        （调用方按 0 处理，与 get() 返回 None 的旧口径一致）。"""
        ids = [str(c) for c in (call_ids or []) if c]
        if not ids:
            return {}
        st = self._store
        out: dict = {}
        if st is None:
            return out
        if not st.lazy:
            for cid in ids:
                e = st.data.get(cid)
                if e is not None:
                    out[cid] = len(str(e.get("result") or ""))
            return out
        conn = _tl_db(st.path.parent, create=False) if (st.path is not None and not st.db_bad) else None
        if conn is not None:
            with st.db_lock:
                for i in range(0, len(ids), TL_BATCH):
                    chunk = ids[i:i + TL_BATCH]
                    ph = ",".join("?" for _ in chunk)
                    try:
                        for cid, ln in conn.execute(
                                f"SELECT call_id, length(result) FROM toollog "
                                f"WHERE call_id IN ({ph})", chunk):
                            out[str(cid)] = int(ln or 0)
                    except Exception:
                        break
        for cid in ids:            # 表 miss（未入表/坏行）回退驻留集
            if cid not in out:
                e = st.data.get(cid)
                if e is not None:
                    out[cid] = len(str(e.get("result") or ""))
        return out

    def _lazy_fetch(self, call_id: str) -> Optional[dict]:
        """惰性口径 get/view miss 时的查表：LRU 先查 → db 主键查 → 命中入 LRU（容量 _TL_LRU_CAP）。
        非惰性口径 / 无 db（未迁移/db_bad）/ 查询失败 → None（调用方按原 miss 语义走占位）。"""
        st = self._store
        if st is None or not st.lazy or not call_id:
            return None
        with st.lock:
            e = st.lru.get(call_id)
            if e is not None:
                st.lru.move_to_end(call_id)   # 热条目续命
                return e
        if st.path is None or st.db_bad:
            return None
        conn = _tl_db(st.path.parent, create=False)
        if conn is None:
            return None
        try:
            with st.db_lock:
                row = conn.execute(
                    f"SELECT {_TL_COLS} FROM toollog WHERE call_id=?", (call_id,)).fetchone()
        except Exception:
            return None
        e = _row_to_entry(row) if row else None
        if e is None:
            return None
        with st.lock:
            st.lru[call_id] = e
            while len(st.lru) > _TL_LRU_CAP:
                st.lru.popitem(last=False)    # 逐出最旧（最先插入且未再命中）
        return e

    def _merged_entries(self) -> list:
        """全量视图（to_list/search/__len__ 用）：惰性口径下 data（预载集）+ lru（查表热条目）去重合并。
        注意：惰性口径不保证覆盖表内全部历史条目——search/to_list 的可见范围=预载集+热条目。"""
        st = self._store
        if st is None or not st.lazy:
            return list(self._data.values())
        with st.lock:
            seen = set(self._data)
            return list(self._data.values()) + [e for cid, e in st.lru.items() if cid not in seen]

    def get(self, call_id: str) -> Optional[dict]:
        e = self._data.get(call_id)
        if e is not None:
            return e
        return self._lazy_fetch(call_id)

    def view(self, call_id: str) -> tuple:
        """召回 (name, arguments, result)；缺失返回占位（兜底防崩）。惰性口径 miss 先查表。"""
        e = self._data.get(call_id)
        if e is None:
            e = self._lazy_fetch(call_id)
        if not e:
            return ("(详情已失效)", {}, "")
        return (e["name"], e.get("arguments", {}), e.get("result", ""))

    def search(self, keywords, max_hits=20) -> list:
        """按关键字在 name/arguments/result 里子串匹配初筛（Agentic RAG 第一阶段，无 LLM）。
        返回 [(entry, [命中的关键字])]，最多 max_hits 条。（共享 store 含其它 session 记录，
        与旧「整表 load 进各实例」的可见范围一致；按会话过滤由调用方按 call_id 前缀做。
        惰性口径下扫描范围=预载集+LRU 热条目，非全表——历史深处条目搜不到属预期降级。）"""
        kws = [k for k in (keywords or []) if k]
        if not kws:
            return []
        hits = []
        for e in self._merged_entries():
            text = (e["name"] + " " + json.dumps(e.get("arguments", {}), ensure_ascii=False)
                    + " " + (e.get("result", "") or ""))
            matched = [k for k in kws if k in text]
            if matched:
                hits.append((e, matched))
        return hits[:max_hits]

    def __len__(self):
        st = self._store
        if st is None or not st.lazy:
            return len(self._data)
        with st.lock:
            return len(self._data) + sum(1 for c in st.lru if c not in self._data)

    def to_list(self) -> list:
        return self._merged_entries()

    # ========== JSONL 落盘 ==========
    def set_path(self, path: Path):
        """绑定 jsonl 路径（= <sessions_root>/toollog.jsonl，parent 即 sessions 根 → 定共享 store）。
        文件不存在 → flush 建立；存在 → 假定已 load，不重写（buffer 态积累的记录补 append）。
        （2026-10-09 二轮定稿：一个 repo 共用一份 toollog.jsonl（sessions 根下），
        各 session 的 record 都 append 进去——不再有分支物化/合载/过滤那套。）"""
        p = Path(path)
        merged = self.bind(p.parent)
        st = self._store
        with st.lock:
            st.path = p
            if not p.exists():
                try:
                    p.parent.mkdir(parents=True, exist_ok=True)
                except Exception:
                    pass
                self._flush_all()
            elif merged:
                for e in merged:      # 文件已由同 store 其它实例建立：buffer 记录补 append
                    self._append_line(e)
                    self._db_put(e)   # 已迁移（db 模式）时同步补表

    def _append_line(self, entry: dict):
        """append 一行（须持 store.lock，调用方保证）。落盘失败不影响主循环（内存里仍有）。

        Windows 实测（2026-12-06）：文件被其它句柄短暂占用时 open 抛 PermissionError——
        旧实现静默 `except: pass` 会**丢掉整行**（迁移备份期间实测 200 次写丢 30+ 行）。
        改为：先序列化，再最多 3 次重试（10ms 退避），仍失败才放弃。"""
        st = self._store
        path = st.path if st is not None else None
        if path is None:
            return
        try:
            line = json.dumps(entry, ensure_ascii=False) + "\n"
        except Exception:
            return
        for attempt in range(3):
            try:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line)
                return
            except Exception:
                if attempt == 2:
                    _LOGGER.warning("toollog append 失败（内存仍保留该条）：%s", path,
                                    exc_info=True)
                else:
                    time.sleep(0.01)

    def _flush_all(self):
        """把共享 store 的 entry 全量写入文件（建立或重建）。须持 store.lock。
        文件不存在（新 repo 首次）时 store 里只有本 session 已并入的记录，直接写即可。

        惰性口径兜底：st.data 只驻留近期预载集——需要全量重建文件时先临时从 db 整表补齐
        （否则重建出的 jsonl 缺历史条目）。罕见路径（文件被删/首次建立），内存尖峰可接受。"""
        st = self._store
        path = st.path if st is not None else None
        if path is None:
            return
        try:
            if st.lazy and self.db_mode():
                conn = self._tl_store_conn(create=False)
                if conn is not None:
                    with st.db_lock:
                        _store_fill_from_db(conn, st)
            with open(path, "w", encoding="utf-8") as f:
                for e in st.data.values():
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ========== 入表读/写（用户裁定 2026-12-06） ==========

    def _tl_store_conn(self, create: bool = True):
        """共享 store 对应 sessions 根的 db 连接（无路径 / db 不可用 → None）。
        db 不可用一次即置 store.db_bad：本 store 生命周期内一律降级 jsonl（不反复重试拖慢主循环）。"""
        st = self._store
        if st is None or st.path is None or st.db_bad:
            return None
        conn = _tl_db(st.path.parent, create=create)
        if conn is None:
            st.db_bad = True
        return conn

    def db_mode(self) -> bool:
        """是否 db 读模式（tl_meta 有 done 标记）。首查后缓存于共享 store；db 不可用 → False（走 jsonl）。"""
        st = self._store
        if st is None:
            return False
        if st.db_done is not None:
            return st.db_done and not st.db_bad
        with st.db_lock:
            if st.db_done is not None:
                return st.db_done and not st.db_bad
            try:
                if not (st.path.parent / TL_DB_NAME).exists():
                    st.db_done = False        # 从未迁移过：不建空库文件（保持现状零痕迹）
                    return False
            except Exception:
                st.db_done = False
                return False
            conn = self._tl_store_conn(create=False)
            st.db_done = bool(conn is not None and _tl_meta_get(conn, "done") is not None)
            return st.db_done and not st.db_bad

    def _db_put(self, entry: dict) -> bool:
        """db 模式下把一条记录写进 toollog 表（幂等 INSERT OR REPLACE）。非 db 模式/失败 → False。"""
        st = self._store
        if st is None or not self.db_mode():
            return False
        conn = self._tl_store_conn(create=True)
        if conn is None:
            return False
        with st.db_lock:
            try:
                conn.execute(_TL_INSERT, _entry_to_row(entry))
                conn.commit()
                return True
            except Exception:
                st.db_bad = True     # 写表失败：降级 jsonl（已 append，数据不丢）
                _LOGGER.warning("toollog 写表失败（本 store 降级 jsonl）", exc_info=True)
                return False

    def load_from_jsonl(self, path: Path, preload_ids=None):
        """整表恢复共享 store（恢复各前缀 counter）。同 store 只整表读一次——第二个及以后的
        session 实例直接复用（内存治理：不再每实例整表读一遍）。假定调用方随后会 set_path 同一路径。

        toollog 入表（2026-12-06）：tl_meta 有 done 标记 → 改从 toollog 表整批读入（秒级），
        跳过 jsonl 解析；无标记 / db 不可用 → 与旧实现完全一致的 jsonl 路径，并在末尾对
        超阈值 jsonl 起后台迁移线程（下次启动即走表）。

        惰性口径（2026-12-07 内存治理）：preload_ids 非 None（且 db 模式）→ 只预载这些
        call_id（近期轮引用集），其余 get/view miss 时按主键查 db 进 LRU——整表 arguments/
        result 不再驻留内存。None → 整表读入（旧行为）。"""
        p = Path(path)
        self.bind(p.parent)           # buffer 先并入（旧实现 load 不清 _data，旧记录保留）
        st = self._store
        with st.lock:
            st.path = p
            if st.loaded:
                return
            if self.db_mode():        # ① 已迁移：读表（先补扫 jsonl 尾增量，闭合旧代码进程的写入窗口）
                try:
                    conn = self._tl_store_conn(create=True)
                    _tl_sync_tail(conn, p)
                    n = _store_fill_from_db(conn, st, preload_ids=preload_ids)
                    st.loaded = True
                    _LOGGER.info("toollog 从 db 恢复 %d 条（%s%s）", n, p.parent,
                                 "，惰性模式：只预载近期引用集" if preload_ids is not None else "")
                    return
                except Exception:
                    st.db_bad = True
                    st.loaded = False
                    _LOGGER.warning("toollog 读表失败，回退 jsonl：%s", p, exc_info=True)
            if not p.exists():        # ② 未迁移：现状 jsonl 路径
                st.loaded = True
                return
            try:
                with open(p, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            e = json.loads(line)
                        except Exception:
                            continue
                        cid = e.get("call_id")
                        if not cid:
                            continue
                        st.data[cid] = e
                        pfx, n = _split_call_id(cid)
                        if n > 0:
                            st.counters[pfx] = max(st.counters.get(pfx, 0), n)
                st.loaded = True
            except Exception:
                pass
        # ③ 大文件且未迁移 → 后台线程迁入表（下次启动读 db；失败则下次仍走本路径）
        if not st.db_bad:
            try:
                start_background_migration(p.parent, p)
            except Exception:
                pass

    def load_list(self, items: list):
        """从 0.7.4 的嵌入字段恢复（兼容旧存档一次性迁移用）。
        未绑定 store 时进 buffer（set_path 时并入）；counter 按本实例前缀恢复（与旧实现一致）。"""
        for e in (items or []):
            cid = e.get("call_id")
            if not cid:
                continue
            self._buffer[cid] = e
            n = self._own_counter_from(cid)
            if n > 0:
                self._local_counter = max(self._local_counter, n)


def make_tool_log_tools(agent) -> list:
    """工具详情拉取工具（闭包绑定 agent，经 agent.session.toollog 召回）。"""

    def _toollog():
        return getattr(getattr(agent, "session", None), "toollog", None)

    def get_tool_detail(call_id: str) -> str:
        """拉取工具调用的【完整】详情（工具名 / 完整入参 / 完整结果）。
        call_id 可传单个（如 a-1024）或多个（逗号/空格分隔，如 a-1024,a-1031），一次返回多条；
        id 形态 = <session_id>-N（见历史工具结果摘要末尾标注）；不确定有哪些时先 list_tool_logs。"""
        tl = _toollog()
        if tl is None:
            return "[无详情库] 当前会话未启用工具详情记录。"
        ids = [x.strip() for x in str(call_id).replace("，", ",").replace(" ", ",").split(",") if x.strip()]
        if not ids:
            return "[请提供 call_id] 见历史工具结果摘要末尾标注，或先 list_tool_logs 看清单。"
        blocks = []
        for cid in ids:
            e = tl.get(cid)
            if not e:
                blocks.append(f"[无此 id] {cid}（可能笔误，或属更早不在窗口的会话）")
                continue
            args_s = json.dumps(e.get("arguments", {}), ensure_ascii=False)
            blocks.append(f"[完整详情·{cid}] 工具: {e['name']}\n"
                          f"入参: {args_s}\n"
                          f"结果({len(e.get('result', ''))}字):\n{e.get('result', '')}")
        return "\n\n---\n".join(blocks)

    def list_tool_logs() -> str:
        """列出当前会话所有工具调用详情的 id 清单（id/工具名/结果字数/步号），
        便于从中选 id 再用 get_tool_detail(id) 取完整内容。"""
        tl = _toollog()
        if tl is None:
            return "[无详情库]"
        # 共享 toollog（一个 repo 一份）里含其它 session 的记录——只列本 session 前缀的
        _pfx = getattr(tl, "_prefix", "") or ""
        items = [e for e in tl.to_list()
                 if not _pfx or str(e.get("call_id") or "").startswith(_pfx + "-")]
        if not items:
            return "(尚无工具调用记录)"
        lines = [f"共 {len(items)} 条工具调用详情："]
        for e in items:
            lines.append(f"  {e['call_id']} · {e['name']} · 结果{len(e.get('result', ''))}字 · step={e.get('step')}")
        return "\n".join(lines)

    def call_again(call_id: str) -> str:
        """重复执行某次历史工具调用：同一工具、同一组参数原样重跑（用户提案 2026-10-11）。
        适用：再跑一次刚才的检索/查询拿最新结果、重试时好时坏的外部调用、以相同输入验证修复效果。
        call_id 见历史工具结果旁的 id 标注（如 a-1024）或你自己刚发起的调用；不确定时先 list_tool_logs。
        本次结果作为 call_again 自己的返回与记录（get_tool_detail 可查）；走标准执行管线（审批/截断照常）。
        注：远程执行的旧调用重跑为本地（remote_instance_id 不在存档参数里，需要远程请直接调原工具）。"""
        tl = _toollog()
        e = tl.get(call_id) if tl else None
        if not e:
            return f"[无此 id] {call_id}（笔误或不在详情库；list_tool_logs 查清单）"
        name = str(e.get("name") or "")
        args = dict(e.get("arguments") or {})
        if not name:
            return f"[记录缺损] {call_id} 无工具名"
        if name == "call_again":
            return "[不支持] 重复 call_again 自身——请用原工具的 call_id"
        if not hasattr(agent, "_exec_tool"):
            return "[不可用] 执行入口未就绪"
        try:
            result = agent._exec_tool(name, args)
            return f"[重跑 {call_id} → {name}（参数与原次一致）]\n{result}"
        except Exception as ex:
            return f"[重跑失败] {call_id} → {name}：{type(ex).__name__}: {ex}"

    return [Tool(get_tool_detail), Tool(list_tool_logs),
            Tool(call_again, param_descriptions={
                "call_id": "要重跑的历史调用 id（如 a-1024）——见历史工具结果旁的 id 标注或你自己刚发起的调用；不确定时先 list_tool_logs",
            })]
