"""End-to-end tests for session-heal-fix.py.

Covers:
  1. Legacy `part` table + V2 `session_message` + V2 2.4.3+ `session_part`
  2. Coexisting nested `state.openai` and flat `state.{itemId,reasoningEncryptedContent}`
  3. Plain text / tool output containing literal "reasoningEncryptedContent" (no false positive verify=no)
  4. Single-table databases (only `part`, only `session_message`, only `session_part`)
  5. `--undo-only` and full `--restore` byte-identical restoration + accurate rowcount
  6. Table whitelist enforcement on `--restore` and path-traversal rejection on `--session`
  7. Unique undo filenames on rapid back-to-back runs

Run: python tests/test_fix.py
Exit code 0 means every assertion passed.
"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "session-heal-fix.py")
CUT = 3000


def fail(message):
    print(f"FAIL {message}")
    sys.exit(1)


def assert_true(cond, msg):
    if not cond:
        fail(msg)


def run(*args):
    return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True)


def build_full_db(path):
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
        CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
        CREATE TABLE session_part (
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            type TEXT NOT NULL,
            call_id TEXT,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL,
            PRIMARY KEY (message_id, ordinal)
        );
        """
    )
    # 1) Legacy part (before cut)
    part_old = {
        "type": "reasoning",
        "text": "keep me legacy",
        "metadata": {"openai": {"itemId": "rs_1", "reasoningEncryptedContent": "enc1"}},
    }
    con.execute("INSERT INTO part VALUES (?,?,?,?)", ("p1", "s1", 1000, json.dumps(part_old)))
    # Legacy part after cut (must stay untouched)
    part_new = {"type": "reasoning", "text": "newer legacy", "metadata": {"openai": {"itemId": "rs_3"}}}
    con.execute("INSERT INTO part VALUES (?,?,?,?)", ("p2", "s1", 5000, json.dumps(part_new)))

    # 2) V2 session_message: coexisting nested state.openai AND flat state.reasoningEncryptedContent,
    #    plus an itemId-only reasoning part, plus plain text mentioning "reasoningEncryptedContent"
    msg_coexist = {
        "content": [
            {
                "type": "reasoning",
                "text": "coexist reasoning",
                "state": {
                    "openai": {"itemId": "rs_nested", "reasoningEncryptedContent": "enc_nested"},
                    "itemId": "rs_flat",
                    "reasoningEncryptedContent": "enc_flat",
                    "other": "keep",
                },
            },
            {
                "type": "reasoning",
                "text": "itemid only reasoning",
                "state": {"itemId": "rs_only"},
            },
            {
                "type": "text",
                "text": "This normal text mentions reasoningEncryptedContent and itemId literally.",
            },
        ]
    }
    con.execute("INSERT INTO session_message VALUES (?,?,?,?)", ("m1", "s1", 1000, json.dumps(msg_coexist)))

    # Non-reasoning message mentioning literal string (must NOT cause verify=no)
    msg_literal = {
        "content": [
            {"type": "text", "text": "docs about reasoningEncryptedContent field"},
        ]
    }
    con.execute("INSERT INTO session_message VALUES (?,?,?,?)", ("m_lit", "s1", 1200, json.dumps(msg_literal)))

    # 3) V2 2.4.3+ session_part rows
    sp_meta = {
        "type": "reasoning",
        "text": "split part meta reasoning",
        "metadata": {"openai": {"itemId": "rs_sp1", "reasoningEncryptedContent": "enc_sp1"}, "keep": 1},
    }
    sp_state = {
        "type": "reasoning",
        "text": "split part state reasoning",
        "state": {
            "openai": {"reasoningEncryptedContent": "enc_sp2"},
            "itemId": "rs_sp2_flat",
        },
        "reasoningEncryptedContent": "enc_sp2_top",
    }
    sp_after_cut = {
        "type": "reasoning",
        "text": "split part newer",
        "metadata": {"openai": {"itemId": "rs_sp_new"}},
    }
    sp_text_literal = {
        "type": "text",
        "text": "tool output mentioning reasoningEncryptedContent",
    }
    con.execute(
        "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
        ("m2", "s1", 0, "reasoning", None, 1500, 1500, json.dumps(sp_meta)),
    )
    con.execute(
        "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
        ("m2", "s1", 1, "reasoning", None, 1600, 1600, json.dumps(sp_state)),
    )
    con.execute(
        "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
        ("m3", "s1", 0, "reasoning", None, 5000, 5000, json.dumps(sp_after_cut)),
    )
    con.execute(
        "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
        ("m2", "s1", 2, "text", None, 1700, 1700, json.dumps(sp_text_literal)),
    )
    con.commit()
    con.close()


def read_by_id(path, table, row_id):
    con = sqlite3.connect(path)
    try:
        return con.execute(f"SELECT data FROM {table} WHERE id = ?", (row_id,)).fetchone()[0]
    finally:
        con.close()


def read_session_part(path, message_id, ordinal):
    con = sqlite3.connect(path)
    try:
        return con.execute(
            "SELECT data FROM session_part WHERE message_id = ? AND ordinal = ?", (message_id, ordinal)
        ).fetchone()[0]
    finally:
        con.close()


def test_full_three_table_lifecycle():
    with tempfile.TemporaryDirectory(prefix="session-heal-full-") as tmp:
        db = os.path.join(tmp, "opencode.db")
        undo_dir = os.path.join(tmp, "undo")
        build_full_db(db)

        orig_p1 = read_by_id(db, "part", "p1")
        orig_m1 = read_by_id(db, "session_message", "m1")
        orig_m_lit = read_by_id(db, "session_message", "m_lit")
        orig_sp0 = read_session_part(db, "m2", 0)
        orig_sp1 = read_session_part(db, "m2", 1)

        # Dry run
        dry = run("--db", db, "--session", "s1", "--cut-at", str(CUT), "--dry-run")
        assert_true(dry.returncode == 0 and "DRYRUN" in dry.stdout, f"dry run failed: {dry.stdout} {dry.stderr}")
        assert_true("target=1" in dry.stdout, f"expected target=1: {dry.stdout}")
        assert_true("v2_target=2" in dry.stdout, f"expected v2_target=2: {dry.stdout}")
        assert_true("part_target=2" in dry.stdout, f"expected part_target=2: {dry.stdout}")
        assert_true("keep_text=5" in dry.stdout, f"expected keep_text=5: {dry.stdout}")

        # --undo-only writes snapshot without mutating DB
        undo_only = run("--db", db, "--session", "s1", "--cut-at", str(CUT), "--undo-dir", undo_dir, "--undo-only")
        assert_true(undo_only.returncode == 0 and undo_only.stdout.startswith("UNDO"), f"undo-only: {undo_only.stdout}")
        assert_true(read_by_id(db, "part", "p1") == orig_p1, "undo-only mutated part")
        assert_true(read_session_part(db, "m2", 0) == orig_sp0, "undo-only mutated session_part")

        # Full heal (also produces a second unique undo file in the same second)
        heal = run("--db", db, "--session", "s1", "--cut-at", str(CUT), "--undo-dir", undo_dir)
        assert_true(heal.returncode == 0 and heal.stdout.startswith("OK"), f"heal failed: {heal.stdout} {heal.stderr}")
        assert_true("removed=1" in heal.stdout, f"removed mismatch: {heal.stdout}")
        assert_true("v2_removed=2" in heal.stdout, f"v2_removed mismatch: {heal.stdout}")
        assert_true("part_removed=2" in heal.stdout, f"part_removed mismatch: {heal.stdout}")
        assert_true("left=0" in heal.stdout and "left_v2=0" in heal.stdout and "left_part=0" in heal.stdout, f"left != 0: {heal.stdout}")
        assert_true("verify=yes" in heal.stdout, f"expected verify=yes even with literal prose: {heal.stdout}")

        # Verify 2 distinct undo files created
        undo_files = sorted(f for f in os.listdir(undo_dir) if f.endswith(".json"))
        assert_true(len(undo_files) == 2, f"expected 2 distinct undo files, got {undo_files}")

        # Verify legacy part cleaned & text kept
        p1_after = json.loads(read_by_id(db, "part", "p1"))
        assert_true(p1_after.get("text") == "keep me legacy", "legacy text lost")
        assert_true("openai" not in (p1_after.get("metadata") or {}), "legacy metadata.openai remained")
        # Newer part untouched
        p2_after = json.loads(read_by_id(db, "part", "p2"))
        assert_true(p2_after["metadata"]["openai"]["itemId"] == "rs_3", "newer part touched")

        # Verify V2 session_message: BOTH nested openai and flat fields stripped, unrelated kept
        m1_after = json.loads(read_by_id(db, "session_message", "m1"))
        c0 = m1_after["content"][0]
        assert_true(c0["text"] == "coexist reasoning", "v2 text lost")
        assert_true(c0.get("state") == {"other": "keep"}, f"coexist state not cleanly stripped: {c0.get('state')}")
        c1 = m1_after["content"][1]
        assert_true("state" not in c1, f"itemId-only state not removed: {c1}")
        assert_true(m1_after["content"][2]["text"].startswith("This normal text"), "plain text altered")
        assert_true(read_by_id(db, "session_message", "m_lit") == orig_m_lit, "literal message altered")

        # Verify V2 2.4.3+ session_part cleaned & text kept
        sp0_after = json.loads(read_session_part(db, "m2", 0))
        assert_true(sp0_after["text"] == "split part meta reasoning", "sp0 text lost")
        assert_true(sp0_after.get("metadata") == {"keep": 1}, f"sp0 metadata wrong: {sp0_after}")

        sp1_after = json.loads(read_session_part(db, "m2", 1))
        assert_true(sp1_after["text"] == "split part state reasoning", "sp1 text lost")
        assert_true("state" not in sp1_after and "reasoningEncryptedContent" not in sp1_after, f"sp1 not clean: {sp1_after}")

        sp_new_after = json.loads(read_session_part(db, "m3", 0))
        assert_true(sp_new_after["metadata"]["openai"]["itemId"] == "rs_sp_new", "newer session_part touched")

        # Idempotent re-run
        again = run("--db", db, "--session", "s1", "--cut-at", str(CUT))
        assert_true(
            again.returncode == 0 and "note=already-clean" in again.stdout and "verify=yes" in again.stdout,
            f"idempotent run failed: {again.stdout}",
        )

        # Full byte-identical restore
        restore = run("--db", db, "--restore", os.path.join(undo_dir, undo_files[-1]))
        assert_true(
            restore.returncode == 0 and "RESTORE ok rows=4" in restore.stdout,
            f"restore failed or wrong rowcount: {restore.stdout} {restore.stderr}",
        )
        assert_true(read_by_id(db, "part", "p1") == orig_p1, "p1 not byte-identical after restore")
        assert_true(read_by_id(db, "session_message", "m1") == orig_m1, "m1 not byte-identical after restore")
        assert_true(read_session_part(db, "m2", 0) == orig_sp0, "sp0 not byte-identical after restore")
        assert_true(read_session_part(db, "m2", 1) == orig_sp1, "sp1 not byte-identical after restore")


def test_single_table_dbs():
    with tempfile.TemporaryDirectory(prefix="session-heal-single-") as tmp:
        # 1) Only legacy part table
        db_part = os.path.join(tmp, "only_part.db")
        con = sqlite3.connect(db_part)
        con.execute("CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)")
        con.execute(
            "INSERT INTO part VALUES (?,?,?,?)",
            ("p1", "s1", 100, json.dumps({"type": "reasoning", "text": "t", "metadata": {"openai": {"itemId": "x"}}})),
        )
        con.commit()
        con.close()
        res = run("--db", db_part, "--session", "s1", "--cut-at", "500")
        assert_true(res.returncode == 0 and "removed=1" in res.stdout and "verify=yes" in res.stdout, f"only_part: {res.stdout}")

        # 2) Only session_message table
        db_msg = os.path.join(tmp, "only_msg.db")
        con = sqlite3.connect(db_msg)
        con.execute("CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)")
        con.execute(
            "INSERT INTO session_message VALUES (?,?,?,?)",
            ("m1", "s1", 100, json.dumps({"content": [{"type": "reasoning", "text": "t", "state": {"itemId": "x"}}]})),
        )
        con.commit()
        con.close()
        res = run("--db", db_msg, "--session", "s1", "--cut-at", "500")
        assert_true(res.returncode == 0 and "v2_removed=1" in res.stdout and "verify=yes" in res.stdout, f"only_msg: {res.stdout}")

        # 3) Only session_part table
        db_sp = os.path.join(tmp, "only_sp.db")
        con = sqlite3.connect(db_sp)
        con.execute(
            "CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, call_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT, PRIMARY KEY(message_id, ordinal))"
        )
        con.execute(
            "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
            ("m1", "s1", 0, "reasoning", None, 100, 100, json.dumps({"type": "reasoning", "text": "t", "state": {"openai": {"itemId": "x"}}})),
        )
        con.commit()
        con.close()
        res = run("--db", db_sp, "--session", "s1", "--cut-at", "500")
        assert_true(res.returncode == 0 and "part_removed=1" in res.stdout and "verify=yes" in res.stdout, f"only_sp: {res.stdout}")


def test_security_guards():
    with tempfile.TemporaryDirectory(prefix="session-heal-sec-") as tmp:
        db = os.path.join(tmp, "opencode.db")
        build_full_db(db)

        # Path traversal, dot, and trailing-newline session ids rejected
        for bad_sid in ("../evil", ".", "..", "ses_abc\n", "ses_a/b"):
            bad = run("--db", db, "--session", bad_sid, "--cut-at", "1000")
            assert_true(
                bad.returncode == 1 and "invalid-session" in bad.stdout,
                f"invalid session {bad_sid!r} not blocked: rc={bad.returncode} out={bad.stdout!r}",
            )

        # Disallowed table in undo file rejected
        bad_undo = os.path.join(tmp, "bad_undo.json")
        with open(bad_undo, "w", encoding="utf-8") as fh:
            json.dump({"sourceDb": db, "rows": [{"table": "sqlite_master", "id": "x", "data": "{}"}]}, fh)
        res = run("--db", db, "--restore", bad_undo)
        assert_true(res.returncode == 1 and "disallowed table" in res.stdout, f"whitelist failed: {res.stdout}")

        # Malformed JSON and non-object JSON in undo file return clean RESTORE FAIL (no Traceback)
        for name, raw in (("broken.json", "{not-json"), ("array.json", "[]")):
            p = os.path.join(tmp, name)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(raw)
            r = run("--db", db, "--restore", p)
            assert_true(
                r.returncode == 1 and r.stdout.startswith("RESTORE FAIL") and "Traceback" not in r.stderr,
                f"malformed undo {name} not handled cleanly: rc={r.returncode} out={r.stdout!r} err={r.stderr!r}",
            )


def main():
    test_full_three_table_lifecycle()
    test_single_table_dbs()
    test_security_guards()
    print("OK all assertions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
