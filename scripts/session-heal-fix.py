#!/usr/bin/env python3
"""One-shot heal for opencode sessions blocked by caller-bound reasoning items.

Background: opencode replays reasoning parts that carry encrypted OpenAI
continuation state as encrypted reasoning items. Those items are bound to the
caller that created them, so after an API key change the upstream rejects the
replay with:

    reasoning `encrypted_content` was not issued to this caller

This script removes only the encrypted continuation state from reasoning parts
created before the cut point. The reasoning text itself is kept, and the part
stops being turned into an encrypted item, so the session opens again.

Three storage layouts are handled (all three can exist side by side):

  A) legacy part table
     data.type='reasoning' and data.metadata.openai present
     -> json_remove(data,'$.metadata.openai')

  B) v2 native session_message table
     data.content[].state.{itemId,reasoningEncryptedContent}
     data.content[].state.openai.{itemId,reasoningEncryptedContent}
     data.content[].metadata.openai
     -> drop the encrypted continuation fields

  C) v2 2.4.3+ split session_part table (PK: message_id, ordinal)
     type='reasoning', data.{metadata.openai, state.openai, state.{itemId,reasoningEncryptedContent}, itemId, reasoningEncryptedContent}
     -> drop the encrypted continuation fields, preserve reasoning text

Only those fields are touched: no row is deleted, no text is changed, and the
operation is idempotent.

The database can be tens of gigabytes, so there is no full backup. Instead the
rows about to change are saved verbatim into a small undo file, which
--restore can replay atomically.

Usage:
  python session-heal-fix.py --session ses_x --cut-at 1789335901000
  python session-heal-fix.py --session ses_x --cut-at 1789335901000 --dry-run
  python session-heal-fix.py --restore <undo.json>

Exit code: 0 on success, 1 on failure.
"""

import argparse
import datetime
import json
import os
import re
import secrets
import sqlite3
import sys

DB_WHERE = (
    "session_id = ? AND json_extract(data,'$.type') = 'reasoning' "
    "AND json_extract(data,'$.metadata.openai') IS NOT NULL AND time_created < ?"
)

V2_TABLE = "session_message"
V2_WHERE = (
    "session_id = ? AND time_created < ? AND ("
    "data LIKE '%reasoningEncryptedContent%' "
    "OR data LIKE '%itemId%' "
    "OR data LIKE '%\"openai\"%'"
    ")"
)

PART_V2_TABLE = "session_part"
PART_V2_WHERE = "session_id = ? AND type = 'reasoning' AND time_created < ?"

RESTORE_TABLES = frozenset({"part", V2_TABLE, PART_V2_TABLE})
ENCRYPTED_KEYS = ("itemId", "reasoningEncryptedContent")
SAFE_SESSION_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def default_db() -> str:
    override = os.environ.get("OPENCODE_DB")
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".local", "share", "opencode", "opencode.db")


def is_safe_session(session: str) -> bool:
    if not session or "/" in session or "\\" in session or ".." in session or "\x00" in session:
        return False
    return bool(SAFE_SESSION_RE.match(session))


def list_tables(con: sqlite3.Connection) -> set:
    return {
        row[0]
        for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }


def _strip_reasoning_dict(entry: dict) -> bool:
    """Strip encrypted continuation fields from one reasoning dict in place.

    Covers all known shapes (even when nested and flat fields coexist):
      - entry.metadata.openai (and direct keys inside metadata)
      - entry.state.openai.{itemId, reasoningEncryptedContent}
      - entry.state.{itemId, reasoningEncryptedContent}
      - entry.{itemId, reasoningEncryptedContent}

    Preserves entry.text and all unrelated fields. Returns True if modified.
    """
    hit = False

    metadata = entry.get("metadata")
    if isinstance(metadata, dict):
        if "openai" in metadata:
            metadata.pop("openai", None)
            hit = True
        for key in ENCRYPTED_KEYS:
            if key in metadata:
                metadata.pop(key, None)
                hit = True
        if hit and not metadata:
            entry.pop("metadata", None)

    state = entry.get("state")
    if isinstance(state, dict):
        state_hit = False
        openai = state.get("openai")
        if isinstance(openai, dict):
            for key in ENCRYPTED_KEYS:
                if key in openai:
                    openai.pop(key, None)
                    state_hit = True
            if state_hit and not openai:
                state.pop("openai", None)
        for key in ENCRYPTED_KEYS:
            if key in state:
                state.pop(key, None)
                state_hit = True
        if state_hit:
            hit = True
            if not state:
                entry.pop("state", None)

    for key in ENCRYPTED_KEYS:
        if key in entry:
            entry.pop(key, None)
            hit = True

    return hit


def strip_v2_data(text: str):
    """Drop the encrypted continuation state from a v2 session_message data JSON.

    Returns (new_data, removed_count); (None, 0) when nothing needs changing.
    """
    try:
        obj = json.loads(text)
    except Exception:
        return None, 0
    if not isinstance(obj, dict):
        return None, 0
    content = obj.get("content")
    if not isinstance(content, list):
        return None, 0
    removed = 0
    for entry in content:
        if not isinstance(entry, dict) or entry.get("type") != "reasoning":
            continue
        if _strip_reasoning_dict(entry):
            removed += 1
    if removed == 0:
        return None, 0
    return json.dumps(obj, ensure_ascii=False), removed


def strip_session_part_data(text: str):
    """Drop encrypted continuation state from a v2 2.4.3+ session_part reasoning JSON.

    Returns (new_data, removed_count); (None, 0) when nothing needs changing.
    """
    try:
        obj = json.loads(text)
    except Exception:
        return None, 0
    if not isinstance(obj, dict):
        return None, 0
    if obj.get("type") not in (None, "reasoning"):
        return None, 0
    if not _strip_reasoning_dict(obj):
        return None, 0
    return json.dumps(obj, ensure_ascii=False), 1


def emit(line: str) -> None:
    print(line, flush=True)


def write_undo(undo_dir, db_path, session, cut, rows, v2_rows=(), part_rows=()):
    os.makedirs(undo_dir, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    suffix = secrets.token_hex(4)
    path = os.path.join(undo_dir, f"{session}_{stamp}_{suffix}.json")
    entries = [{"table": "part", "id": r[0], "data": r[1]} for r in rows]
    entries += [{"table": V2_TABLE, "id": r[0], "data": r[1]} for r in v2_rows]
    entries += [
        {"table": PART_V2_TABLE, "message_id": r[0], "ordinal": r[1], "data": r[2]}
        for r in part_rows
    ]
    payload = {
        "session": session,
        "cutAt": cut,
        "createdAt": datetime.datetime.now().isoformat(timespec="seconds"),
        "sourceDb": db_path,
        "rows": entries,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    return path, os.path.getsize(path)


def do_restore(path, db_override):
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        if not isinstance(payload, dict):
            raise ValueError("undo payload must be a JSON object")
        rows = payload.get("rows")
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            raise ValueError("undo payload 'rows' must be a list")
        db = db_override or payload.get("sourceDb") or default_db()
    except Exception as exc:
        emit(f"RESTORE FAIL err={exc}")
        return 1

    try:
        con = sqlite3.connect(db, timeout=15, isolation_level=None)
        con.execute("PRAGMA busy_timeout = 15000")
    except Exception as exc:
        emit(f"RESTORE FAIL err={exc}")
        return 1
    try:
        tables = list_tables(con)
        con.execute("BEGIN IMMEDIATE")
        restored = 0
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("undo row entry must be a JSON object")
            table = row.get("table") or "part"
            if table not in RESTORE_TABLES:
                raise ValueError(f"disallowed table name in undo file: {table!r}")
            if table not in tables:
                raise ValueError(f"target table missing in database: {table!r}")
            if table == PART_V2_TABLE:
                if "message_id" not in row or "ordinal" not in row:
                    raise ValueError("session_part undo row missing message_id or ordinal")
                cur = con.execute(
                    f"UPDATE {PART_V2_TABLE} SET data = ? WHERE message_id = ? AND ordinal = ?",
                    (row["data"], row["message_id"], row["ordinal"]),
                )
            else:
                cur = con.execute(f"UPDATE {table} SET data = ? WHERE id = ?", (row["data"], row["id"]))
            if cur.rowcount > 0:
                restored += cur.rowcount
        con.execute("COMMIT")
        emit(f"RESTORE ok rows={restored} db={db} from={path}")
        return 0
    except Exception as exc:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        emit(f"RESTORE FAIL err={exc}")
        return 1
    finally:
        con.close()


def count_remaining_v2(con: sqlite3.Connection, session: str, cut: int) -> int:
    remaining = 0
    for (rdata,) in con.execute(
        f"SELECT data FROM {V2_TABLE} WHERE {V2_WHERE}", (session, cut)
    ).fetchall():
        _new_data, count = strip_v2_data(rdata)
        remaining += count
    return remaining


def count_remaining_part_v2(con: sqlite3.Connection, session: str, cut: int) -> int:
    remaining = 0
    for (rdata,) in con.execute(
        f"SELECT data FROM {PART_V2_TABLE} WHERE {PART_V2_WHERE}", (session, cut)
    ).fetchall():
        _new_data, count = strip_session_part_data(rdata)
        remaining += count
    return remaining


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", help="session id")
    ap.add_argument("--cut-at", type=int, help="cut point, epoch milliseconds")
    ap.add_argument("--db", help="path to opencode.db (default: ~/.local/share/opencode/opencode.db)")
    ap.add_argument("--undo-dir", help="directory for undo files (default: <db dir>/session-heal-undo)")
    ap.add_argument("--dry-run", action="store_true", help="count only, change nothing")
    ap.add_argument("--undo-only", action="store_true", help="write the undo file, change nothing")
    ap.add_argument("--restore", help="replay an undo file")
    args = ap.parse_args()

    if args.restore:
        if not os.path.exists(args.restore):
            emit(f"RESTORE FAIL reason=file-missing path={args.restore}")
            return 1
        return do_restore(args.restore, args.db)

    if not args.session or args.cut_at is None:
        emit("FAIL reason=missing-args need=--session --cut-at")
        return 1

    session, cut = args.session, args.cut_at
    if not is_safe_session(session):
        emit(f"FAIL session={session} reason=invalid-session")
        return 1

    db = args.db or default_db()
    undo_dir = args.undo_dir or os.path.join(os.path.dirname(os.path.abspath(db)), "session-heal-undo")
    if not os.path.exists(db):
        emit(f"FAIL session={session} reason=db-missing path={db}")
        return 1

    try:
        con = sqlite3.connect(db, timeout=15, isolation_level=None)
        con.execute("PRAGMA busy_timeout = 15000")
    except Exception as exc:
        emit(f"FAIL session={session} reason=open-failed err={exc}")
        return 1

    try:
        tables = list_tables(con)
        has_part = "part" in tables
        has_v2 = V2_TABLE in tables
        has_part_v2 = PART_V2_TABLE in tables

        # A) legacy part table
        target = 0
        keep_text = 0
        if has_part:
            target = con.execute(f"SELECT COUNT(*) FROM part WHERE {DB_WHERE}", (session, cut)).fetchone()[0]
            keep_text += con.execute(
                "SELECT COUNT(*) FROM part WHERE session_id = ? "
                "AND json_extract(data,'$.type') = 'reasoning' "
                "AND length(json_extract(data,'$.text')) > 0",
                (session,),
            ).fetchone()[0]

        # B) v2 native session_message table
        v2_plan = []
        v2_target = 0
        if has_v2:
            for rid, rdata in con.execute(
                f"SELECT id, data FROM {V2_TABLE} WHERE {V2_WHERE}", (session, cut)
            ).fetchall():
                new_data, count = strip_v2_data(rdata)
                if count:
                    v2_plan.append((rid, rdata, new_data, count))
                    v2_target += count

        # C) v2 2.4.3+ split session_part table
        part_plan = []
        part_target = 0
        if has_part_v2:
            keep_text += con.execute(
                f"SELECT COUNT(*) FROM {PART_V2_TABLE} WHERE session_id = ? "
                "AND type = 'reasoning' AND length(json_extract(data,'$.text')) > 0",
                (session,),
            ).fetchone()[0]
            for mid, ordinal, rdata in con.execute(
                f"SELECT message_id, ordinal, data FROM {PART_V2_TABLE} WHERE {PART_V2_WHERE}",
                (session, cut),
            ).fetchall():
                new_data, count = strip_session_part_data(rdata)
                if count:
                    part_plan.append((mid, ordinal, rdata, new_data, count))
                    part_target += count

        if target == 0 and v2_target == 0 and part_target == 0:
            emit(
                f"OK session={session} target=0 v2_target=0 part_target=0 "
                f"removed=0 v2_removed=0 part_removed=0 "
                f"keep_text={keep_text} verify=yes note=already-clean"
            )
            return 0

        if args.dry_run:
            emit(
                f"DRYRUN session={session} target={target} v2_target={v2_target} "
                f"v2_rows={len(v2_plan)} part_target={part_target} part_rows={len(part_plan)} "
                f"removed=0 v2_removed=0 part_removed=0 keep_text={keep_text}"
            )
            return 0

        rows = (
            con.execute(f"SELECT id, data FROM part WHERE {DB_WHERE}", (session, cut)).fetchall()
            if has_part and target > 0
            else []
        )
        undo_path, undo_size = write_undo(
            undo_dir,
            db,
            session,
            cut,
            rows,
            [(r[0], r[1]) for r in v2_plan],
            [(r[0], r[1], r[2]) for r in part_plan],
        )

        if args.undo_only:
            emit(
                f"UNDO session={session} target={target} v2_target={v2_target} part_target={part_target} "
                f"rows={len(rows)} v2_rows={len(v2_plan)} part_rows={len(part_plan)} "
                f"undo={undo_path} size={undo_size}"
            )
            return 0

        con.execute("BEGIN IMMEDIATE")
        removed = 0
        if has_part and target > 0:
            cursor = con.execute(
                f"UPDATE part SET data = json_remove(data,'$.metadata.openai') WHERE {DB_WHERE}",
                (session, cut),
            )
            removed = cursor.rowcount

        v2_removed = 0
        for rid, _old, new_data, count in v2_plan:
            con.execute(f"UPDATE {V2_TABLE} SET data = ? WHERE id = ?", (new_data, rid))
            v2_removed += count

        part_removed = 0
        for mid, ordinal, _old, new_data, count in part_plan:
            con.execute(
                f"UPDATE {PART_V2_TABLE} SET data = ? WHERE message_id = ? AND ordinal = ?",
                (new_data, mid, ordinal),
            )
            part_removed += count

        con.execute("COMMIT")

        left = (
            con.execute(f"SELECT COUNT(*) FROM part WHERE {DB_WHERE}", (session, cut)).fetchone()[0]
            if has_part
            else 0
        )
        left_v2 = count_remaining_v2(con, session, cut) if has_v2 else 0
        left_part = count_remaining_part_v2(con, session, cut) if has_part_v2 else 0
        verify = "yes" if left == 0 and left_v2 == 0 and left_part == 0 else "no"
        emit(
            f"OK session={session} target={target} removed={removed} left={left} "
            f"v2_target={v2_target} v2_removed={v2_removed} left_v2={left_v2} "
            f"part_target={part_target} part_removed={part_removed} left_part={left_part} "
            f"keep_text={keep_text} verify={verify} undo={undo_path} size={undo_size}"
        )
        return 0
    except Exception as exc:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        emit(f"FAIL session={session} reason=update-failed err={exc}")
        return 1
    finally:
        try:
            con.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
