"""Usage aggregation and local OpenCode session cost lookup for evals.

Separate from the scenario runner: run records carry raw usage, this module
sums it for reports and reads the local OpenCode session database for
measurement cost when it is available.

Stdlib only, Python 3.9+ (the repo runs scripts under system python3).
"""

from __future__ import annotations

import json
import math
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

_OPENCODE_DB_PARTS = (".local", "share", "opencode", "opencode.db")
OPENCODE_DB_COST_SOURCE = "opencode_session_db"
OPENCODE_DB_ROLE_SOURCE = "opencode_session_db"
STEP_FINISH_COST_SOURCE = "step_finish"
STEP_FINISH_COST_LIMITATION = (
    "OpenCode local session database is missing or incompatible; cost is the observable "
    "step_finish sum and may exclude service requests and child sessions"
)
LOW_LOCAL_DB_COST_LIMITATION = (
    "OpenCode local session database cost is lower than the observable step_finish sum; "
    "the higher step_finish cost is kept"
)
TOKEN_KEYS = ("input", "output", "reasoning", "cache_read", "cache_write")


def combine_usage(parts: Sequence[Mapping[str, object]]) -> dict[str, object] | None:
    if not parts:
        return None
    total_cost = 0.0
    cost_known = True
    tokens = {key: 0 for key in TOKEN_KEYS}
    for usage in parts:
        cost = usage.get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            total_cost += float(cost)
        else:
            cost_known = False
        raw_tokens = usage.get("tokens")
        if isinstance(raw_tokens, dict):
            for key in tokens:
                value = raw_tokens.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    tokens[key] += value
    return {"cost": total_cost if cost_known else None, "tokens": tokens}


def local_opencode_db_path(home_dir: Path) -> Path | None:
    current = Path(home_dir)
    try:
        info = current.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return None
    for index, part in enumerate(_OPENCODE_DB_PARTS):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return None
        is_last = index == len(_OPENCODE_DB_PARTS) - 1
        if is_last and not stat.S_ISREG(info.st_mode):
            return None
        if not is_last and not stat.S_ISDIR(info.st_mode):
            return None
    return current


def _connect_opencode_db(db_path: Path) -> sqlite3.Connection | None:
    immutable = True
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = db_path.with_name(db_path.name + suffix)
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return None
        if suffix != "-shm" and info.st_size > 0:
            immutable = False
    uri = "file:" + quote(str(db_path)) + "?mode=ro"
    if immutable:
        # The attempt DB is read after the container exits; without a non-empty
        # WAL or rollback journal the main file is a complete snapshot, and
        # immutable=1 avoids macOS SQLite rejecting mode=ro without a -shm file.
        uri += "&immutable=1"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return None
    try:
        connection.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        connection.close()
        return None
    return connection


def session_tree_cost(home_dir: Path, session_id: str) -> float | None:
    db_path = local_opencode_db_path(home_dir)
    if db_path is None:
        return None
    connection = _connect_opencode_db(db_path)
    if connection is None:
        return None
    try:
        rows = connection.execute("SELECT id, parent_id, cost FROM session_v2").fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    return _tree_cost_from_rows(rows, session_id)


def session_root_role(home_dir: Path, session_id: str) -> str | None:
    """Return the agent of the root session's assistant messages, or None if not provable."""
    db_path = local_opencode_db_path(home_dir)
    if db_path is None:
        return None
    connection = _connect_opencode_db(db_path)
    if connection is None:
        return None
    try:
        session_row = connection.execute("SELECT parent_id FROM session_v2 WHERE id = ?", (session_id,)).fetchone()
        if session_row is None or session_row[0] is not None:
            return None
        rows = connection.execute(
            "SELECT data FROM session_message WHERE session_id = ? AND type = 'assistant'",
            (session_id,),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    return _single_agent_from_messages(rows)


def session_subagent_resumes(home_dir: Path, session_id: str) -> frozenset[tuple[str, str]]:
    """Assistant pairs separated by a completed synthetic subagent row in a root session."""
    db_path = local_opencode_db_path(home_dir)
    if db_path is None:
        return frozenset()
    pairs: set[tuple[str, str]] = set()
    before: str | None = None
    resumed = False
    connection = _connect_opencode_db(db_path)
    if connection is None:
        return frozenset()
    try:
        root = connection.execute("SELECT parent_id FROM session_v2 WHERE id = ?", (session_id,)).fetchone()
        if root is None or root[0] is not None:
            return frozenset()
        rows = connection.execute(
            "SELECT id, type, CASE WHEN type = 'synthetic' THEN data END "
            "FROM session_message WHERE session_id = ? ORDER BY seq",
            (session_id,),
        )
        for row_id, row_type, raw in rows:
            if row_type == "user":
                before, resumed = None, False
            elif row_type == "synthetic" and isinstance(raw, str):
                try:
                    meta = json.loads(raw).get("metadata", {})
                except (AttributeError, ValueError):
                    continue
                if isinstance(meta, dict) and (meta.get("source"), meta.get("state")) == ("subagent", "completed"):
                    resumed = True
            elif row_type == "assistant" and isinstance(row_id, str) and row_id:
                if resumed and before is not None:
                    pairs.add((before, row_id))
                before, resumed = row_id, False
    except sqlite3.Error:
        return frozenset()
    finally:
        connection.close()
    return frozenset(pairs)


def _single_agent_from_messages(rows: Sequence[Sequence[object]]) -> str | None:
    agents: set[str] = set()
    for row in rows:
        if len(row) != 1 or not isinstance(row[0], str):
            return None
        try:
            data: object = json.loads(row[0])
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        agent = data.get("agent")
        if not isinstance(agent, str) or not agent:
            return None
        agents.add(agent)
    if len(agents) != 1:
        return None
    return next(iter(agents))


def _tree_cost_from_rows(rows: Sequence[Sequence[object]], session_id: str) -> float | None:
    costs: dict[str, float] = {}
    parents: dict[str, str | None] = {}
    children: dict[str, list[str]] = {}
    for row in rows:
        if len(row) != 3:
            return None
        row_id, parent_id, raw_cost = row
        if not isinstance(row_id, str) or not row_id:
            return None
        if parent_id is not None and not isinstance(parent_id, str):
            return None
        if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)):
            return None
        cost = float(raw_cost)
        if not math.isfinite(cost) or cost < 0:
            return None
        costs[row_id] = cost
        parents[row_id] = parent_id
        if parent_id is not None:
            children.setdefault(parent_id, []).append(row_id)
    if session_id not in costs or parents.get(session_id) is not None:
        return None
    total = 0.0
    visited: set[str] = set()
    stack = [session_id]
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        total += costs[current]
        stack.extend(children.get(current, []))
    return total


def measurement_usage(
    combined: Mapping[str, object] | None,
    *,
    home_dir: Path,
    session_id: str | None,
) -> dict[str, object] | None:
    if combined is None:
        return None
    observed_cost = combined.get("cost")
    step_cost = (
        float(observed_cost)
        if isinstance(observed_cost, (int, float)) and not isinstance(observed_cost, bool)
        else None
    )
    local_cost = session_tree_cost(home_dir, session_id) if session_id else None
    if local_cost is not None and (step_cost is None or local_cost >= step_cost):
        final_cost: float | None = local_cost
        source = OPENCODE_DB_COST_SOURCE
        limitation: str | None = None
    elif local_cost is not None:
        final_cost = step_cost
        source = STEP_FINISH_COST_SOURCE
        limitation = LOW_LOCAL_DB_COST_LIMITATION
    else:
        final_cost = step_cost
        source = STEP_FINISH_COST_SOURCE
        limitation = STEP_FINISH_COST_LIMITATION
    usage = dict(combined)
    usage["cost"] = final_cost
    usage["step_finish_cost"] = observed_cost
    usage["cost_source"] = source
    usage["cost_limitation"] = limitation
    return usage


def summarize_usage(attempts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    attempted = [attempt for attempt in attempts if attempt.get("outcome") in ("completed", "failed")]
    tokens = {key: 0 for key in TOKEN_KEYS}
    known_cost = 0.0
    with_usage = 0
    unknown_usage: list[dict[str, Any]] = []
    for attempt in attempted:
        usage = attempt.get("usage")
        cost = usage.get("cost") if isinstance(usage, Mapping) else None
        if isinstance(usage, Mapping):
            raw_tokens = usage.get("tokens")
            if isinstance(raw_tokens, Mapping):
                for key in tokens:
                    value = raw_tokens.get(key)
                    if isinstance(value, int) and not isinstance(value, bool):
                        tokens[key] += value
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            known_cost += float(cost)
            with_usage += 1
        else:
            unknown_usage.append(
                {
                    "case_id": attempt.get("case_id"),
                    "version": attempt.get("version"),
                    "repeat": attempt.get("repeat"),
                }
            )
    attempted_count = len(attempted)
    return {
        "attempted": attempted_count,
        "with_usage": with_usage,
        "without_usage": len(unknown_usage),
        "cost_complete": attempted_count > 0 and not unknown_usage,
        "known_cost": known_cost,
        "tokens": tokens,
        "unknown_usage_attempts": unknown_usage,
    }
