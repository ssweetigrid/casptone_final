"""
tracer.py — fail-open fine-grained evidence seam (Layer 2 producer).

Host code (geometry_server, host_mcp, activities) can call emit() safely:
if the store is down or LIVE_TRACE is off, it no-ops and never crashes the RLM path.

    from temporal_harness import tracer
    tracer.emit(run_id, "build_verify", verdict="PASS", failing_checks=[], token_minted=1)

Also keeps an in-process ring of last events for Temporal activity.heartbeat() details.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Optional

from . import trace_store

_LOCK = threading.Lock()
# run_id -> last event dict (for heartbeats)
_LAST: dict[str, dict] = {}
# run_id -> recent events (for timeline API without DB roundtrip)
_RECENT: dict[str, list] = {}
_RECENT_LIMIT = 100


def live_trace_enabled() -> bool:
    # Default ON for production observability; set FORGECAD_LIVE_TRACE=0 to disable DB writes.
    return os.environ.get("FORGECAD_LIVE_TRACE", "1") not in ("0", "false", "False", "no")


def current_run_id() -> str:
    """Prefer Temporal/UI label, then generic run label."""
    return (
        os.environ.get("FORGECAD_RUN_LABEL")
        or os.environ.get("FORGECAD_RUN_ID")
        or "unknown"
    )


def last_event(run_id: str = None) -> Optional[dict]:
    rid = run_id or current_run_id()
    with _LOCK:
        ev = _LAST.get(rid)
        return dict(ev) if ev else None


def recent_events(run_id: str = None, limit: int = 50) -> list:
    rid = run_id or current_run_id()
    with _LOCK:
        items = list(_RECENT.get(rid) or [])
    return items[-limit:]


def emit(run_id, event_type, *, step=None, verdict=None, failing_checks=None,
         fidelity_status=None, token_minted=None, primitive_types=None, detail=None,
         tool=None, db_path=None) -> None:
    """Append one fine-grained event. Fail-open (never raises)."""
    try:
        rid = run_id or current_run_id()
        det = detail
        if tool and not isinstance(det, dict):
            det = {"tool": tool, "note": detail}
        elif tool and isinstance(det, dict):
            det = {**det, "tool": tool}
        rec = {
            "run_id": rid,
            "step": step,
            "event_type": event_type,
            "verdict": verdict,
            "failing_checks": failing_checks,
            "fidelity_status": fidelity_status,
            "token_minted": (None if token_minted is None else int(bool(token_minted))),
            "primitive_types": primitive_types,
            "detail": det,
            "ts": time.time(),
            "tool": tool,
        }
        with _LOCK:
            _LAST[rid] = rec
            bucket = _RECENT.setdefault(rid, [])
            bucket.append(rec)
            if len(bucket) > _RECENT_LIMIT:
                del bucket[: _RECENT_LIMIT // 3]

        if not live_trace_enabled():
            return
        # SQLite write — never block the geometry path long; fail-open
        conn = trace_store.connect(db_path)
        # detail must be JSON-serializable string for store if dict
        store_detail = det
        if isinstance(store_detail, (dict, list)):
            import json as _json
            store_detail = _json.dumps(store_detail, default=str)[:4000]
        trace_store.insert_event(conn, {
            "run_id": rid, "step": step, "event_type": event_type, "verdict": verdict,
            "failing_checks": failing_checks, "fidelity_status": fidelity_status,
            "token_minted": (None if token_minted is None else int(bool(token_minted))),
            "primitive_types": primitive_types, "detail": store_detail,
        })
    except Exception:
        pass


def emit_tool(tool: str, *, ok: bool = None, verdict: str = None,
              failing_checks=None, detail: Any = None, step=None) -> None:
    """Convenience for MCP tool boundaries (host_tools / geometry_kernel)."""
    emit(
        current_run_id(),
        "tool_call" if ok is None else ("tool_ok" if ok else "tool_fail"),
        step=step,
        verdict=verdict,
        failing_checks=failing_checks,
        detail=detail,
        tool=tool,
        token_minted=None,
    )


def record_run(run_record: dict, db_path=None) -> None:
    """Upsert a run-level record. Fail-open (never raises)."""
    try:
        conn = trace_store.connect(db_path)
        trace_store.upsert_run(conn, run_record)
    except Exception:
        pass
