#!/usr/bin/env python3
"""
微信群聊消息长期归档（纯标准库 SQLite，零外部依赖，Windows / Linux 通用）
=====================================================================

- 只存群聊消息（网关保证私聊永不写入），供 ``wechat_search_group_history`` 工具按关键词 / 发言人 / 时间检索；
- CJK 安全检索：SQLite 支持 FTS5 ``trigram`` 时，>=3 字的关键词走 trigram 全文索引预筛，
  1~2 字关键词（如「猫」「火锅」「AI」）以及不支持 trigram 时的全部关键词走大小写不敏感的子串 LIKE 匹配；
- 每次操作使用短连接（WAL + busy_timeout），由 ``threading.RLock`` 串行化：
  事件循环线程与 Hermes 工具工作线程可以安全并发调用，进程内不长期持有文件句柄
  （Windows 下临时目录可直接清理，外部导入脚本也可与网关同时写库）。
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Union

__all__ = ["GroupMessageArchive", "MAX_TEXT_CHARS", "MAX_QUERY_TERMS", "split_query_terms"]

MAX_TEXT_CHARS = 8000        # 单条消息入库上限，防止超长刷屏撑爆归档库
MAX_QUERY_TERMS = 6          # 单次检索最多关键词数
_MAX_TERM_CHARS = 100
_TRIGRAM_MIN_LEN = 3         # FTS5 trigram 只能匹配 >=3 个字符的片段

_COLS = "id, group_id, group_name, sender_id, sender_name, is_admin, is_bot, text, has_image, ts"
_M_COLS = ", ".join(f"m.{c.strip()}" for c in _COLS.split(","))

# 与 SQLite 内置 LOWER() 保持一致：只折叠 ASCII 字母（非 ASCII 字符原样比较）
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS group_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    group_name TEXT NOT NULL DEFAULT '',
    sender_id INTEGER NOT NULL DEFAULT 0,
    sender_name TEXT NOT NULL DEFAULT '',
    is_admin INTEGER NOT NULL DEFAULT 0,
    is_bot INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    has_image INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_messages_group_ts ON group_messages (group_id, ts);
CREATE INDEX IF NOT EXISTS idx_group_messages_group_sender_ts ON group_messages (group_id, sender_name, ts);
"""

_FTS_TRIGGERS: dict[str, str] = {
    "group_messages_fts_ai": (
        "CREATE TRIGGER IF NOT EXISTS group_messages_fts_ai AFTER INSERT ON group_messages BEGIN "
        "INSERT INTO group_messages_fts(rowid, text) VALUES (new.id, new.text); END"
    ),
    "group_messages_fts_ad": (
        "CREATE TRIGGER IF NOT EXISTS group_messages_fts_ad AFTER DELETE ON group_messages BEGIN "
        "INSERT INTO group_messages_fts(group_messages_fts, rowid, text) VALUES ('delete', old.id, old.text); END"
    ),
    "group_messages_fts_au": (
        "CREATE TRIGGER IF NOT EXISTS group_messages_fts_au AFTER UPDATE OF text ON group_messages BEGIN "
        "INSERT INTO group_messages_fts(group_messages_fts, rowid, text) VALUES ('delete', old.id, old.text); "
        "INSERT INTO group_messages_fts(rowid, text) VALUES (new.id, new.text); END"
    ),
}


def _probe_trigram() -> bool:
    """当前 Python 链接的 SQLite 是否支持 FTS5 trigram 分词器（SQLite >= 3.34 且编译了 FTS5）。"""
    try:
        conn = sqlite3.connect(":memory:")
    except sqlite3.Error:
        return False
    try:
        conn.execute("CREATE VIRTUAL TABLE _probe USING fts5(x, tokenize='trigram')")
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _ascii_lower(s: str) -> str:
    return s.translate(_ASCII_LOWER)


def _like_pattern(term: str) -> str:
    """大小写不敏感子串匹配模式：转义 LIKE 通配符 ``\\`` / ``%`` / ``_``（配合 ``ESCAPE '\\'``）。"""
    esc = _ascii_lower(term).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


def _fts_phrase(term: str) -> str:
    """把任意用户输入包成 FTS5 字符串短语（``"`` 转义为 ``""``），``* - ( ) : ^`` 等运算符一律按字面匹配。"""
    return '"' + term.replace('"', '""') + '"'


def split_query_terms(query: str) -> list[str]:
    """按空白（含全角空格）切分关键词，去重保序，最多 ``MAX_QUERY_TERMS`` 个。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in str(query or "").split():
        term = raw[:_MAX_TERM_CHARS]
        key = _ascii_lower(term)
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
        if len(out) >= MAX_QUERY_TERMS:
            break
    return out


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "group_id": int(row["group_id"]),
        "group_name": str(row["group_name"] or ""),
        "sender_id": int(row["sender_id"] or 0),
        "sender_name": str(row["sender_name"] or ""),
        "is_admin": bool(row["is_admin"]),
        "is_bot": bool(row["is_bot"]),
        "text": str(row["text"] or ""),
        "has_image": bool(row["has_image"]),
        "ts": float(row["ts"]),
    }


class GroupMessageArchive:
    """群聊消息 SQLite 归档：记录、按群/关键词/发言人/时间检索、同群上下文展开、保留期裁剪。"""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        retention_days: int = 90,
        max_per_group: int = 50000,
        use_fts: Optional[bool] = None,
    ) -> None:
        """``use_fts``：None=自动探测 trigram；False=强制只用 LIKE（测试 / 排障用）。"""
        self.db_path = Path(db_path).expanduser()
        self.retention_days = _to_int(retention_days, 90)
        self.max_per_group = _to_int(max_per_group, 50000)
        self._lock = threading.RLock()
        self._closed = False
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        want_fts = _probe_trigram() if use_fts is None else (bool(use_fts) and _probe_trigram())
        self.fts5_mode = "like"
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            self.fts5_mode = self._init_fts(conn, want_fts)

    # ---- 连接与初始化 ----

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """短连接：每次操作打开、用完即关；整个过程持有 RLock，保证跨线程串行。"""
        with self._lock:
            if self._closed:
                raise RuntimeError("GroupMessageArchive is closed")
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA synchronous=NORMAL")
                yield conn
            finally:
                conn.close()

    @staticmethod
    def _init_fts(conn: sqlite3.Connection, want_fts: bool) -> str:
        existing = {
            str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'group_messages_fts%'"
            )
        }
        if not want_fts:
            # 库可能是在支持 trigram 的机器上建的：删掉同步触发器，否则没有 fts5 模块时每次 INSERT 都会失败。
            # 之后若再回到支持 trigram 的环境，会因触发器缺失而自动 rebuild 索引。
            with conn:
                for name in _FTS_TRIGGERS:
                    if name in existing:
                        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            return "like"
        try:
            with conn:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS group_messages_fts USING fts5("
                    "text, content='group_messages', content_rowid='id', tokenize='trigram')"
                )
                for sql in _FTS_TRIGGERS.values():
                    conn.execute(sql)
                needs_rebuild = "group_messages_fts" not in existing or any(n not in existing for n in _FTS_TRIGGERS)
                if needs_rebuild and conn.execute("SELECT 1 FROM group_messages LIMIT 1").fetchone():
                    conn.execute("INSERT INTO group_messages_fts(group_messages_fts) VALUES ('rebuild')")
            return "trigram"
        except sqlite3.Error:
            with conn:
                for name in _FTS_TRIGGERS:
                    conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            return "like"

    def close(self) -> None:
        """关闭归档（幂等）；之后的任何读写都会抛 RuntimeError。"""
        with self._lock:
            self._closed = True

    @property
    def closed(self) -> bool:
        return self._closed

    # ---- 写入 ----

    @staticmethod
    def _normalize(
        *,
        group_id: Any,
        group_name: Any = "",
        sender_id: Any = 0,
        sender_name: Any = "",
        is_admin: Any = False,
        is_bot: Any = False,
        text: Any = "",
        has_image: Any = False,
        ts: Any = None,
    ) -> Optional[tuple[Any, ...]]:
        gid = _to_int(group_id)
        if not gid:
            return None
        body = str(text or "").strip()
        if not body:
            if not has_image:
                return None
            body = "[图片]"
        if len(body) > MAX_TEXT_CHARS:
            body = body[:MAX_TEXT_CHARS] + "…"
        try:
            ts_val = float(ts) if ts is not None else time.time()
        except (TypeError, ValueError):
            ts_val = time.time()
        return (
            gid,
            str(group_name or "").strip(),
            _to_int(sender_id),
            str(sender_name or "").strip(),
            1 if is_admin else 0,
            1 if is_bot else 0,
            body,
            1 if has_image else 0,
            ts_val,
        )

    _INSERT_SQL = (
        "INSERT INTO group_messages "
        "(group_id, group_name, sender_id, sender_name, is_admin, is_bot, text, has_image, ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )

    def record(
        self,
        *,
        group_id: int,
        group_name: str = "",
        sender_id: int = 0,
        sender_name: str = "",
        is_admin: bool = False,
        is_bot: bool = False,
        text: str = "",
        has_image: bool = False,
        ts: Optional[float] = None,
    ) -> int:
        """写入一条群消息；无文本且无图片（或 group_id 无效）时跳过并返回 0，否则返回新行 id。"""
        row = self._normalize(
            group_id=group_id, group_name=group_name, sender_id=sender_id, sender_name=sender_name,
            is_admin=is_admin, is_bot=is_bot, text=text, has_image=has_image, ts=ts,
        )
        if row is None:
            return 0
        with self._connect() as conn:
            with conn:
                cur = conn.execute(self._INSERT_SQL, row)
            return int(cur.lastrowid or 0)

    def record_many(self, rows: Iterable[dict[str, Any]], *, dedupe: bool = True, dry_run: bool = False) -> dict[str, int]:
        """单事务批量写入（导入历史用）。

        ``dedupe=True`` 时按 ``(group_id, sender_name, text, int(ts))`` 与库内已有行及本批次去重，保证重复导入幂等；
        ``dry_run=True`` 时只统计不落库。返回 ``{"inserted", "duplicates", "skipped"}``。
        """
        normalized: list[tuple[Any, ...]] = []
        skipped = 0
        for r in rows:
            n = self._normalize(**{k: r.get(k) for k in (
                "group_id", "group_name", "sender_id", "sender_name", "is_admin", "is_bot", "text", "has_image", "ts",
            )})
            if n is None:
                skipped += 1
            else:
                normalized.append(n)
        inserted = duplicates = 0
        with self._connect() as conn:
            seen: set[tuple[int, str, str, int]] = set()
            if dedupe and normalized:
                gids = sorted({n[0] for n in normalized})
                for gid in gids:
                    for er in conn.execute(
                        "SELECT sender_name, text, ts FROM group_messages WHERE group_id = ?", (gid,)
                    ):
                        seen.add((gid, str(er[0]), str(er[1]), int(float(er[2]))))
            try:
                conn.execute("BEGIN")
                for n in normalized:
                    key = (n[0], n[3], n[6], int(n[8]))
                    if dedupe and key in seen:
                        duplicates += 1
                        continue
                    seen.add(key)
                    if not dry_run:
                        conn.execute(self._INSERT_SQL, n)
                    inserted += 1
                if dry_run:
                    conn.rollback()
                else:
                    conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return {"inserted": inserted, "duplicates": duplicates, "skipped": skipped}

    def update_group_name(self, group_id: int, group_name: str) -> int:
        """把该群 group_name 为空或占位符 ``group_<id>`` 的行更新为真实群名，返回更新行数。"""
        gid = _to_int(group_id)
        name = str(group_name or "").strip()
        if not gid or not name or name == f"group_{gid}":
            return 0
        with self._connect() as conn:
            with conn:
                cur = conn.execute(
                    "UPDATE group_messages SET group_name = ? WHERE group_id = ? AND (group_name = '' OR group_name = ?)",
                    (name, gid, f"group_{gid}"),
                )
            return int(cur.rowcount or 0)

    # ---- 读取 ----

    def list_groups(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT group_id, COUNT(*) AS n, MIN(ts) AS first_ts, MAX(ts) AS last_ts "
                "FROM group_messages GROUP BY group_id ORDER BY last_ts DESC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                gid = int(r["group_id"])
                name_row = conn.execute(
                    "SELECT group_name FROM group_messages WHERE group_id = ? AND group_name != '' "
                    "ORDER BY (group_name = ?) ASC, id DESC LIMIT 1",
                    (gid, f"group_{gid}"),
                ).fetchone()
                out.append({
                    "group_id": gid,
                    "group_name": str(name_row[0]) if name_row else "",
                    "message_count": int(r["n"]),
                    "first_ts": float(r["first_ts"]),
                    "last_ts": float(r["last_ts"]),
                })
            return out

    def get(self, message_id: int) -> Optional[dict[str, Any]]:
        mid = _to_int(message_id)
        if mid <= 0:
            return None
        with self._connect() as conn:
            row = conn.execute(f"SELECT {_COLS} FROM group_messages WHERE id = ?", (mid,)).fetchone()
            return _row_to_dict(row) if row else None

    def recent(self, group_id: int, *, limit: int = 20, before_id: Optional[int] = None) -> list[dict[str, Any]]:
        """该群最近 ``limit`` 条（按 ts, id 时间正序返回）；``before_id`` 仅取该消息之前的行。"""
        gid = _to_int(group_id)
        lim = max(1, min(_to_int(limit, 20), 1000))
        with self._connect() as conn:
            if before_id is not None:
                anchor = conn.execute(
                    "SELECT ts, id FROM group_messages WHERE id = ? AND group_id = ?", (_to_int(before_id), gid)
                ).fetchone()
                if anchor is None:
                    return []
                rows = conn.execute(
                    f"SELECT {_COLS} FROM group_messages WHERE group_id = ? AND (ts < ? OR (ts = ? AND id < ?)) "
                    "ORDER BY ts DESC, id DESC LIMIT ?",
                    (gid, anchor["ts"], anchor["ts"], anchor["id"], lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_COLS} FROM group_messages WHERE group_id = ? ORDER BY ts DESC, id DESC LIMIT ?",
                    (gid, lim),
                ).fetchall()
        return [_row_to_dict(r) for r in reversed(rows)]

    def search(
        self,
        *,
        group_id: Optional[int] = None,
        query: str = "",
        sender: str = "",
        since_ts: Optional[float] = None,
        until_ts: Optional[float] = None,
        limit: int = 15,
        offset: int = 0,
    ) -> dict[str, Any]:
        """关键词（空格分隔，全部命中）+ 发言人子串 + 时间区间 ``[since_ts, until_ts)`` 检索，最新命中在前。

        ``group_id=None`` 表示跨全部归档群（仅应在管理员轮次使用，由调用方负责权限）。
        返回 ``{"total", "items", "truncated"}``。
        """
        lim = max(1, min(_to_int(limit, 15), 500))
        off = max(0, _to_int(offset))
        base_where: list[str] = []
        base_params: list[Any] = []
        if group_id is not None:
            base_where.append("m.group_id = ?")
            base_params.append(_to_int(group_id))
        s = str(sender or "").strip()
        if s:
            base_where.append("LOWER(m.sender_name) LIKE ? ESCAPE '\\'")
            base_params.append(_like_pattern(s[:_MAX_TERM_CHARS]))
        if since_ts is not None:
            base_where.append("m.ts >= ?")
            base_params.append(float(since_ts))
        if until_ts is not None:
            base_where.append("m.ts < ?")
            base_params.append(float(until_ts))
        terms = split_query_terms(query)

        def _build(use_fts: bool) -> tuple[str, list[Any]]:
            where = list(base_where)
            params = list(base_params)
            fts_terms = [t for t in terms if len(t) >= _TRIGRAM_MIN_LEN] if use_fts else []
            if fts_terms:
                where.append("m.id IN (SELECT rowid FROM group_messages_fts WHERE group_messages_fts MATCH ?)")
                params.append(" AND ".join(_fts_phrase(t) for t in fts_terms))
            for t in terms:
                if t in fts_terms:
                    continue
                where.append("LOWER(m.text) LIKE ? ESCAPE '\\'")
                params.append(_like_pattern(t))
            return (" WHERE " + " AND ".join(where)) if where else "", params

        with self._connect() as conn:
            use_fts = self.fts5_mode == "trigram"
            while True:
                where_sql, params = _build(use_fts)
                try:
                    total = int(conn.execute(
                        f"SELECT COUNT(*) FROM group_messages m{where_sql}", params
                    ).fetchone()[0])
                    rows = conn.execute(
                        f"SELECT {_M_COLS} FROM group_messages m{where_sql} ORDER BY m.ts DESC, m.id DESC LIMIT ? OFFSET ?",
                        params + [lim, off],
                    ).fetchall()
                    break
                except sqlite3.OperationalError:
                    if not use_fts:
                        raise
                    use_fts = False   # FTS 索引异常时退回纯 LIKE，检索结果不变只是更慢
        items = [_row_to_dict(r) for r in rows]
        return {"total": total, "items": items, "truncated": off + len(items) < total}

    def context(self, group_id: int, message_id: int, *, before: int = 3, after: int = 3) -> list[dict[str, Any]]:
        """返回 ``message_id`` 前后各若干条（含自身，时间正序）。

        严格群隔离：``message_id`` 不属于 ``group_id`` 时返回 ``[]``，且上下文只取同群消息，杜绝跨群 ID 探测。
        """
        gid = _to_int(group_id)
        mid = _to_int(message_id)
        nb = max(0, min(_to_int(before, 3), 50))
        na = max(0, min(_to_int(after, 3), 50))
        with self._connect() as conn:
            anchor = conn.execute(
                f"SELECT {_COLS} FROM group_messages WHERE id = ? AND group_id = ?", (mid, gid)
            ).fetchone()
            if anchor is None:
                return []
            ts, aid = anchor["ts"], anchor["id"]
            prev = conn.execute(
                f"SELECT {_COLS} FROM group_messages WHERE group_id = ? AND (ts < ? OR (ts = ? AND id < ?)) "
                "ORDER BY ts DESC, id DESC LIMIT ?",
                (gid, ts, ts, aid, nb),
            ).fetchall() if nb else []
            nxt = conn.execute(
                f"SELECT {_COLS} FROM group_messages WHERE group_id = ? AND (ts > ? OR (ts = ? AND id > ?)) "
                "ORDER BY ts ASC, id ASC LIMIT ?",
                (gid, ts, ts, aid, na),
            ).fetchall() if na else []
        return [_row_to_dict(r) for r in reversed(prev)] + [_row_to_dict(anchor)] + [_row_to_dict(r) for r in nxt]

    # ---- 维护 ----

    def backup_to(self, dest_path: Union[str, Path]) -> Path:
        """在持有锁下通过 SQLite Online Backup API 生成 WAL 一致性快照并原子替换到 ``dest_path``。"""
        dest = Path(dest_path).expanduser()
        src_real = os.path.realpath(str(self.db_path))
        dest_real = os.path.realpath(str(dest))
        forbidden_targets = {
            os.path.normcase(src_real),
            os.path.normcase(src_real + "-wal"),
            os.path.normcase(src_real + "-shm"),
        }
        if os.path.normcase(dest_real) in forbidden_targets:
            raise ValueError("backup destination must not be the active archive database or its WAL/SHM file")
        for candidate in (self.db_path, Path(str(self.db_path) + "-wal"), Path(str(self.db_path) + "-shm")):
            if dest.exists() and candidate.exists():
                with contextlib.suppress(OSError):
                    if os.path.samefile(dest, candidate):
                        raise ValueError("backup destination must not alias the active archive database")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as src:
            fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                dst = sqlite3.connect(str(tmp_path), timeout=5.0)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                os.replace(str(tmp_path), str(dest))
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
                raise
        return dest

    def prune(
        self,
        retention_days: Optional[int] = None,
        max_per_group: Optional[int] = None,
        *,
        now: Optional[float] = None,
    ) -> int:
        """删除超过保留天数（>0 生效）的消息，并把超出 ``max_per_group``（>0 生效）的群裁到只剩最新的行。返回删除行数。"""
        days = self.retention_days if retention_days is None else _to_int(retention_days)
        cap = self.max_per_group if max_per_group is None else _to_int(max_per_group)
        now_ts = time.time() if now is None else float(now)
        deleted = 0
        with self._connect() as conn:
            with conn:
                if days > 0:
                    cur = conn.execute("DELETE FROM group_messages WHERE ts < ?", (now_ts - days * 86400.0,))
                    deleted += int(cur.rowcount or 0)
                if cap > 0:
                    over = conn.execute(
                        "SELECT group_id, COUNT(*) FROM group_messages GROUP BY group_id HAVING COUNT(*) > ?", (cap,)
                    ).fetchall()
                    for gid, n in over:
                        cur = conn.execute(
                            "DELETE FROM group_messages WHERE id IN ("
                            "SELECT id FROM group_messages WHERE group_id = ? ORDER BY ts ASC, id ASC LIMIT ?)",
                            (int(gid), int(n) - cap),
                        )
                        deleted += int(cur.rowcount or 0)
        return deleted

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total, groups = conn.execute(
                "SELECT COUNT(*), COUNT(DISTINCT group_id) FROM group_messages"
            ).fetchone()
        size = 0
        for suffix in ("", "-wal"):
            with contextlib.suppress(OSError):
                size += Path(str(self.db_path) + suffix).stat().st_size
        return {
            "total_messages": int(total),
            "group_count": int(groups),
            "db_size_bytes": size,
            "db_path": str(self.db_path),
            "fts5_mode": self.fts5_mode,
        }
