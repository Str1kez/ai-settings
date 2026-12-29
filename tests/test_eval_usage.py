import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from instruction_evals import usage

SESSION_ID = "ses_usage_db"


def _write_session_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE session_v2 (id text PRIMARY KEY, parent_id text, cost real NOT NULL DEFAULT 0)"
        )
        connection.execute(
            "CREATE TABLE session_message ("
            "id text PRIMARY KEY, session_id text NOT NULL, type text NOT NULL, seq integer NOT NULL, "
            "data text NOT NULL)"
        )
        connection.execute("INSERT INTO session_v2 VALUES (?, NULL, ?)", (SESSION_ID, 0.0022913))
        connection.executemany(
            "INSERT INTO session_message (id, session_id, type, seq, data) VALUES (?, ?, ?, ?, ?)",
            [
                ("msg_user", SESSION_ID, "user", 1, "{}"),
                ("msg_a", SESSION_ID, "assistant", 2, json.dumps({"agent": "build"})),
                (
                    "msg_subagent",
                    SESSION_ID,
                    "synthetic",
                    3,
                    json.dumps({"metadata": {"source": "subagent", "state": "completed"}}),
                ),
                ("msg_b", SESSION_ID, "assistant", 4, json.dumps({"agent": "build"})),
            ],
        )
        connection.commit()
    finally:
        connection.close()


def test_usage_reads_stable_wal_snapshot_without_touching_sidecars(tmp_path: Path) -> None:
    home = tmp_path / "home"
    db_dir = home / ".local/share/opencode"
    _write_session_db(db_dir / "opencode.db")
    assert sorted(path.name for path in db_dir.iterdir()) == ["opencode.db"]

    assert usage.session_tree_cost(home, SESSION_ID) == pytest.approx(0.0022913)
    assert usage.session_root_role(home, SESSION_ID) == "build"
    assert usage.session_subagent_resumes(home, SESSION_ID) == frozenset({("msg_a", "msg_b")})
    assert sorted(path.name for path in db_dir.iterdir()) == ["opencode.db"]


def test_usage_keeps_nonempty_wal_instead_of_immutable_snapshot(tmp_path: Path) -> None:
    source_dir = tmp_path / "writer" / ".local/share/opencode"
    source_dir.mkdir(parents=True)
    writer = sqlite3.connect(source_dir / "opencode.db")
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE session_v2 (id text PRIMARY KEY, parent_id text, cost real NOT NULL DEFAULT 0)")
        writer.execute("INSERT INTO session_v2 VALUES (?, NULL, ?)", (SESSION_ID, 0.5))
        writer.commit()
        home = tmp_path / "home"
        target_dir = home / ".local/share/opencode"
        target_dir.mkdir(parents=True)
        for name in ("opencode.db", "opencode.db-wal", "opencode.db-shm"):
            shutil.copy2(source_dir / name, target_dir / name)
        assert (target_dir / "opencode.db-wal").stat().st_size > 0
    finally:
        writer.close()

    assert usage.session_tree_cost(home, SESSION_ID) == pytest.approx(0.5)


def test_usage_falls_back_when_sidecar_is_a_symlink(tmp_path: Path) -> None:
    home = tmp_path / "home"
    db_dir = home / ".local/share/opencode"
    _write_session_db(db_dir / "opencode.db")
    target = tmp_path / "wal-target"
    target.write_bytes(b"")
    (db_dir / "opencode.db-wal").symlink_to(target)

    assert usage.session_tree_cost(home, SESSION_ID) is None
    assert usage.session_root_role(home, SESSION_ID) is None
    assert usage.session_subagent_resumes(home, SESSION_ID) == frozenset()
