"""
trace_store.py — the SQLite "trace / evidence" store (Layer 2).

This is the detailed evidence layer the problem statement calls for (the Primitive/Trace artifact
store, used for "audits, evals, debugging, and future fine-tuning"). It is deliberately SEPARATE
from Temporal's coarse workflow history: Temporal records ~3 stages per run; this store records the
full per-run record + every build/verify event, so we can learn from it over time.

No third-party deps — stdlib sqlite3 only. Never raises on a missing optional field (fail-safe),
so any producer (the ingester, a Temporal activity, or a future `tracer.emit`) can write partial
records without risk.
"""

import json
import os
import sqlite3
from pathlib import Path

_DEFAULT_DB = Path(__file__).resolve().parent / "forgecad_traces.db"

# Columns that are stored as JSON text (lists/dicts in, lists/dicts out).
_RUN_JSON_FIELDS = ("primitives_used", "measured_bbox", "export_paths", "plan_json")
_EVENT_JSON_FIELDS = ("failing_checks", "primitive_types")
_STEP_JSON_FIELDS = ("tools",)

_RUN_COLUMNS = (
    "run_id", "started_at", "prompt", "title", "had_reference", "num_clarifications",
    "assembly_kind", "outcome", "final_verdict", "trust_tier", "num_build_iterations",
    "prompt_tokens", "completion_tokens", "est_cost", "duration_s", "primitives_used",
    "measured_bbox", "log_file", "export_paths", "source", "plan_json", "cadquery_code",
    "handoff_json", "verification_token",
    "user_id", "model_name", "cached_tokens", "reasoning_tokens",
)
_EVENT_COLUMNS = (
    "run_id", "step", "event_type", "verdict", "failing_checks", "fidelity_status",
    "token_minted", "primitive_types", "detail", "png",
)
_STEP_COLUMNS = (
    "run_id", "step", "ts", "event_type", "code", "output", "tools", "prompt_tokens",
    "completion_tokens", "llm_ms", "exec_ms", "has_error", "verdict",
)


def db_path(db_path=None) -> str:
    return str(db_path or os.environ.get("FORGECAD_TRACE_DB") or _DEFAULT_DB)


def _ensure_columns(conn, table, cols: dict) -> None:
    """Idempotent migration: ADD COLUMN for any new column not already present (safe on old DBs)."""
    for name, decl in cols.items():
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        except sqlite3.OperationalError:
            pass  # duplicate column name -> already migrated


def connect(db_path_=None) -> sqlite3.Connection:
    """Open (creating if needed) the trace store and ensure the schema exists."""
    p = db_path(db_path_)
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY, started_at TEXT, prompt TEXT, title TEXT,
            had_reference INTEGER, num_clarifications INTEGER, assembly_kind TEXT,
            outcome TEXT, final_verdict TEXT, trust_tier TEXT, num_build_iterations INTEGER,
            prompt_tokens INTEGER, completion_tokens INTEGER, est_cost REAL, duration_s REAL,
            primitives_used TEXT, measured_bbox TEXT, log_file TEXT, export_paths TEXT, source TEXT,
            plan_json TEXT, cadquery_code TEXT, handoff_json TEXT, verification_token TEXT
        )""")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, step INTEGER, event_type TEXT,
            verdict TEXT, failing_checks TEXT, fidelity_status TEXT, token_minted INTEGER,
            primitive_types TEXT, detail TEXT, png TEXT
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, step INTEGER, ts TEXT,
            event_type TEXT, code TEXT, output TEXT, tools TEXT, prompt_tokens INTEGER,
            completion_tokens INTEGER, llm_ms REAL, exec_ms REAL, has_error INTEGER, verdict TEXT
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_steps_run ON steps(run_id)")
    # Migrate older DBs that predate these columns (fail-open per column).
    _ensure_columns(conn, "runs", {"plan_json": "TEXT", "cadquery_code": "TEXT",
                                   "handoff_json": "TEXT", "verification_token": "TEXT",
                                   "user_id": "TEXT", "model_name": "TEXT",
                                   "cached_tokens": "INTEGER", "reasoning_tokens": "INTEGER"})
    _ensure_columns(conn, "events", {"png": "TEXT"})
    conn.commit()
    return conn


def _encode(record: dict, json_fields) -> dict:
    out = {}
    for k, v in (record or {}).items():
        if k in json_fields and not isinstance(v, (str, type(None))):
            try:
                v = json.dumps(v, default=str)
            except Exception:
                v = json.dumps(str(v))
        out[k] = v
    return out


def _decode(row: sqlite3.Row, json_fields) -> dict:
    d = dict(row) if row is not None else {}
    for k in json_fields:
        if isinstance(d.get(k), str):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                pass
    return d


def upsert_run(conn: sqlite3.Connection, run_record: dict) -> None:
    """Insert or replace a run row. Unknown keys are ignored; missing ones default to NULL."""
    rec = _encode(run_record, _RUN_JSON_FIELDS)
    cols = [c for c in _RUN_COLUMNS if c in rec]
    if "run_id" not in cols:
        return
    placeholders = ",".join("?" for _ in cols)
    sql = f"INSERT OR REPLACE INTO runs ({','.join(cols)}) VALUES ({placeholders})"
    try:
        conn.execute(sql, [rec.get(c) for c in cols])
        conn.commit()
    except Exception:
        pass


def insert_event(conn: sqlite3.Connection, event: dict) -> None:
    rec = _encode(event, _EVENT_JSON_FIELDS)
    cols = [c for c in _EVENT_COLUMNS if c in rec]
    if not cols:
        return
    placeholders = ",".join("?" for _ in cols)
    sql = f"INSERT INTO events ({','.join(cols)}) VALUES ({placeholders})"
    try:
        conn.execute(sql, [rec.get(c) for c in cols])
        conn.commit()
    except Exception:
        pass


def get_run(conn: sqlite3.Connection, run_id: str) -> dict:
    row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    return _decode(row, _RUN_JSON_FIELDS)


def all_runs(conn: sqlite3.Connection) -> list:
    rows = conn.execute("SELECT * FROM runs ORDER BY started_at").fetchall()
    return [_decode(r, _RUN_JSON_FIELDS) for r in rows]


def events_for(conn: sqlite3.Connection, run_id: str) -> list:
    rows = conn.execute("SELECT * FROM events WHERE run_id=? ORDER BY step", (run_id,)).fetchall()
    return [_decode(r, _EVENT_JSON_FIELDS) for r in rows]


def insert_step(conn: sqlite3.Connection, step_record: dict) -> None:
    """Insert one per-step RLM trace row (full code/output/tools/tokens/latency). Fail-safe."""
    rec = _encode(step_record, _STEP_JSON_FIELDS)
    cols = [c for c in _STEP_COLUMNS if c in rec]
    if "run_id" not in cols:
        return
    placeholders = ",".join("?" for _ in cols)
    sql = f"INSERT INTO steps ({','.join(cols)}) VALUES ({placeholders})"
    try:
        conn.execute(sql, [rec.get(c) for c in cols])
        conn.commit()
    except Exception:
        pass


def delete_steps(conn: sqlite3.Connection, run_id: str) -> None:
    try:
        conn.execute("DELETE FROM steps WHERE run_id=?", (run_id,))
        conn.commit()
    except Exception:
        pass


def steps_for(conn: sqlite3.Connection, run_id: str) -> list:
    try:
        rows = conn.execute(
            "SELECT * FROM steps WHERE run_id=? ORDER BY step, id", (run_id,)).fetchall()
    except Exception:
        return []
    return [_decode(r, _STEP_JSON_FIELDS) for r in rows]


def all_steps(conn: sqlite3.Connection) -> list:
    try:
        rows = conn.execute("SELECT * FROM steps").fetchall()
    except Exception:
        return []
    return [_decode(r, _STEP_JSON_FIELDS) for r in rows]


def delete_run(conn: sqlite3.Connection, run_id: str) -> None:
    try:
        conn.execute("DELETE FROM events WHERE run_id=?", (run_id,))
        conn.execute("DELETE FROM steps WHERE run_id=?", (run_id,))
        conn.execute("DELETE FROM runs WHERE run_id=?", (run_id,))
        conn.commit()
    except Exception:
        pass
