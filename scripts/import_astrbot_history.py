#!/usr/bin/env python3
"""
把 AstrBot ``data_v4.db`` 的群聊历史导入 Hermes 网关的群归档库（幂等，可重复运行）
================================================================================

    python scripts/import_astrbot_history.py --src AstrBot/data/data_v4.db \
        --dst ~/.hermes/wechat_group_archive.db --group-map 1234567890="测试群" [--dry-run]

- 只读打开源库 ``platform_message_history``（``created_at, user_id, sender_id, sender_name, content``）；
- 只导入群聊：``user_id`` 形如 ``<platform>:GroupMessage:<gid>``，或是纯数字且已被确认是群号
  （出现在 GroupMessage 会话里，或由 ``--group-ids`` / ``--group-map`` 指定）。私聊 / 未知数字会话一律跳过；
- ``content`` 支持 AstrBot 两种存储形态：``{"type": "user"|"bot", "message": [...]}`` 与旧版消息段数组，
  去掉 AstrBot 回显的 ``[2026-11-09 周一 11:35:42] 昵称(ID:123): `` 前缀与 ``[__route__:...]`` 路由标记；
- ``created_at`` 按 UTC 解析为时间戳；按 ``(group_id, sender_name, text, int(ts))`` 与归档库已有行去重。

导入的行一律标记为非管理员（AstrBot 历史里没有经过头像校验的管理员身份），检索时以 <untrusted_group_message> 呈现。
"""

from __future__ import annotations

import argparse
import collections
import datetime as _dt
import json
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from group_archive import GroupMessageArchive  # noqa: E402

_GROUP_ORIGIN_RE = re.compile(r"^[^:]*:GroupMessage:(\d+)$")
_TS_ECHO_RE = re.compile(
    r"^\[\d{4}-\d{2}-\d{2}[^\]\n]{0,40}\]\s*(?:[^\n]{0,64}?\(ID:[^)\n]{0,32}\)\s*[:：]\s*)?"
)
_ROUTE_RE = re.compile(r"\[__route__:[^\]\n]*\]")
_IMAGE_MARKERS = {"[image]", "[图片]"}
_IMAGE_SEG_TYPES = {"image", "img"}


def parse_group_id(user_id: Any, known_group_ids: set[int]) -> Optional[int]:
    """AstrBot 会话 id -> 群号；私聊 / 无法确认是群的会话返回 None。"""
    s = str(user_id or "").strip()
    m = _GROUP_ORIGIN_RE.match(s)
    if m:
        return int(m.group(1))
    if s.isdigit() and int(s) in known_group_ids:
        return int(s)
    return None


def _seg_text(seg: dict[str, Any]) -> str:
    if isinstance(seg.get("text"), str):
        return seg["text"]
    data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
    return str(data.get("text") or "")


def parse_content(raw: Any) -> tuple[str, bool, str]:
    """返回 ``(纯文本, 是否含图, role)``；role 为 AstrBot 记录的 'user' / 'bot'（旧格式为空串）。"""
    data: Any = raw
    if isinstance(raw, (str, bytes)):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return str(raw if isinstance(raw, str) else raw.decode("utf-8", "replace")).strip(), False, ""
    role = ""
    segs: Any = data
    if isinstance(data, dict):
        role = str(data.get("type") or "")
        segs = data.get("message") or []
    if isinstance(segs, str):
        segs = [{"type": "plain", "text": segs}]
    texts: list[str] = []
    has_image = False
    for seg in segs if isinstance(segs, list) else ():
        if not isinstance(seg, dict):
            continue
        stype = str(seg.get("type") or "").lower()
        if stype in ("plain", "text"):
            t = _ROUTE_RE.sub("", _seg_text(seg))
            if t.strip().lower() in _IMAGE_MARKERS:
                has_image = True
                continue
            texts.append(t)
        elif stype in _IMAGE_SEG_TYPES:
            has_image = True
        elif stype == "file":
            data_f = seg.get("data") if isinstance(seg.get("data"), dict) else seg
            name = str(data_f.get("name") or data_f.get("file") or "").strip()
            texts.append(f"[文件] {Path(name).name}" if name else "[文件]")
    text = _TS_ECHO_RE.sub("", "".join(texts).strip(), count=1).strip()
    return text, has_image, role


def parse_created_at(raw: Any) -> Optional[float]:
    """AstrBot 的 created_at 是不带时区的 UTC 时间（``datetime.now(timezone.utc)`` 去掉 tzinfo 后存储）。"""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        dt = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.timestamp()


def _parse_group_map(items: Iterable[str]) -> dict[int, str]:
    out: dict[int, str] = {}
    for item in items or ():
        key, sep, name = str(item).partition("=")
        key = key.strip()
        if not sep or not key.isdigit():
            raise ValueError(f"--group-map 需要 <group_id>=<群名> 格式，收到 {item!r}")
        out[int(key)] = name.strip().strip('"').strip("'")
    return out


def _parse_group_ids(items: Iterable[str]) -> set[int]:
    out: set[int] = set()
    for item in items or ():
        for part in str(item).replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if not part.isdigit():
                raise ValueError(f"--group-ids 只接受数字群号，收到 {part!r}")
            out.add(int(part))
    return out


def load_astrbot_rows(
    src: Path,
    *,
    group_map: dict[int, str],
    only_group_ids: set[int],
    bot_self_id: str,
    bot_name: str,
) -> tuple[list[dict[str, Any]], collections.Counter]:
    """读取并清洗 AstrBot 群聊行，返回 ``(rows, counters)``。"""
    counters: collections.Counter = collections.Counter()
    conn = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='platform_message_history'"
        ).fetchone()
        if not has_table:
            raise ValueError(f"{src} 中没有 platform_message_history 表（不是 AstrBot v4 数据库？）")
        known: set[int] = set(group_map) | set(only_group_ids)
        for (uid,) in conn.execute("SELECT DISTINCT user_id FROM platform_message_history"):
            m = _GROUP_ORIGIN_RE.match(str(uid or ""))
            if m:
                known.add(int(m.group(1)))
        rows: list[dict[str, Any]] = []
        cur = conn.execute(
            "SELECT created_at, user_id, sender_id, sender_name, content FROM platform_message_history "
            "ORDER BY created_at, id"
        )
        for created_at, user_id, sender_id, sender_name, content in cur:
            counters["scanned"] += 1
            gid = parse_group_id(user_id, known)
            if gid is None:
                counters["skipped_non_group"] += 1
                continue
            if only_group_ids and gid not in only_group_ids:
                counters["skipped_filtered"] += 1
                continue
            ts = parse_created_at(created_at)
            if ts is None:
                counters["skipped_bad_time"] += 1
                continue
            text, has_image, role = parse_content(content)
            if not text and not has_image:
                counters["skipped_empty"] += 1
                continue
            sid = str(sender_id or "").strip()
            is_bot = role == "bot" or sid in ("bot", bot_self_id)
            rows.append({
                "group_id": gid,
                "group_name": group_map.get(gid, ""),
                "sender_id": int(sid) if sid.isdigit() else 0,
                "sender_name": bot_name if is_bot else str(sender_name or "").strip(),
                "is_admin": False,
                "is_bot": is_bot,
                "text": text,
                "has_image": has_image,
                "ts": ts,
            })
        return rows, counters
    finally:
        conn.close()


def run_import(
    src: Path,
    dst: Path,
    *,
    group_map: Optional[dict[int, str]] = None,
    only_group_ids: Optional[set[int]] = None,
    bot_self_id: str = "100001",
    bot_name: str = "哈基米",
    dry_run: bool = False,
    retention_days: int = 90,
    now: Optional[float] = None,
) -> dict[str, Any]:
    gmap = dict(group_map or {})
    rows, counters = load_astrbot_rows(
        src, group_map=gmap, only_group_ids=set(only_group_ids or ()), bot_self_id=str(bot_self_id), bot_name=bot_name,
    )
    per_group = collections.Counter(r["group_id"] for r in rows)
    tmp_dir: Optional[tempfile.TemporaryDirectory] = None
    target = dst
    if dry_run and not dst.exists():
        # 预演且目标库不存在：在临时库上演算，绝不创建 dst
        tmp_dir = tempfile.TemporaryDirectory(prefix="astrbot_import_dry_")
        target = Path(tmp_dir.name) / "dry.db"
    try:
        archive = GroupMessageArchive(target, retention_days=0, max_per_group=0)
        try:
            res = archive.record_many(rows, dedupe=True, dry_run=dry_run)
            if not dry_run:
                for gid, name in gmap.items():
                    if name:
                        archive.update_group_name(gid, name)
        finally:
            archive.close()
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()
    cutoff = (time.time() if now is None else now) - retention_days * 86400.0
    stale = sum(1 for r in rows if r["ts"] < cutoff) if retention_days > 0 else 0
    return {
        "scanned": counters["scanned"],
        "group_rows": len(rows),
        "imported": res["inserted"],
        "duplicates": res["duplicates"],
        "skipped_non_group": counters["skipped_non_group"],
        "skipped_filtered": counters["skipped_filtered"],
        "skipped_empty": counters["skipped_empty"] + res["skipped"],
        "skipped_bad_time": counters["skipped_bad_time"],
        "per_group": dict(per_group),
        "older_than_retention": stale,
        "dry_run": dry_run,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Import AstrBot group chat history into wechat_group_archive.db")
    ap.add_argument("--src", required=True, help="AstrBot data_v4.db 路径（只读打开）")
    ap.add_argument("--dst", default=str(Path.home() / ".hermes" / "wechat_group_archive.db"),
                    help="网关群归档库路径（默认 ~/.hermes/wechat_group_archive.db）")
    ap.add_argument("--group-map", action="append", default=[], metavar="GID=NAME", help="为群号指定群名，可重复")
    ap.add_argument("--group-ids", action="append", default=[], metavar="GID[,GID]", help="只导入这些群号，可重复")
    ap.add_argument("--bot-self-id", default="100001", help="机器人在 AstrBot 中的 sender_id（默认 100001）")
    ap.add_argument("--bot-name", default="哈基米", help="机器人发言入库时使用的昵称（默认 哈基米）")
    ap.add_argument("--retention-days", type=int, default=90,
                    help="仅用于提示：网关启动时会裁剪早于该天数的消息（默认 90，与 group_archive_retention_days 一致）")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写入")
    args = ap.parse_args(list(sys.argv[1:] if argv is None else argv))

    src = Path(args.src).expanduser()
    dst = Path(args.dst).expanduser()
    if not src.is_file():
        print(f"error: source database not found: {src}", file=sys.stderr)
        return 2
    if dst.exists() and src.resolve() == dst.resolve():
        print("error: --src and --dst must be different files", file=sys.stderr)
        return 2
    try:
        group_map = _parse_group_map(args.group_map)
        only_ids = _parse_group_ids(args.group_ids)
        summary = run_import(
            src, dst, group_map=group_map, only_group_ids=only_ids, bot_self_id=args.bot_self_id,
            bot_name=args.bot_name, dry_run=args.dry_run, retention_days=args.retention_days,
        )
    except (ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    mode = "DRY-RUN (nothing written)" if summary["dry_run"] else f"-> {dst}"
    print(f"AstrBot import {mode}")
    print(
        f"scanned={summary['scanned']} group_rows={summary['group_rows']} imported={summary['imported']} "
        f"duplicates={summary['duplicates']} skipped_non_group={summary['skipped_non_group']} "
        f"skipped_filtered={summary['skipped_filtered']} skipped_empty={summary['skipped_empty']} "
        f"skipped_bad_time={summary['skipped_bad_time']}"
    )
    for gid, n in sorted(summary["per_group"].items()):
        name = group_map.get(gid, "")
        print(f"  group {gid}{' (' + name + ')' if name else ''}: {n} rows")
    if summary["older_than_retention"]:
        print(
            f"note: {summary['older_than_retention']} rows are older than {args.retention_days} days and will be "
            "pruned at the next gateway start unless group_archive_retention_days is raised (0 = keep forever)."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
