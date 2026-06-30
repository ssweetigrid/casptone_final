"""
tracer.py — the optional, fail-open plug-in seam (Layer 2 producer).

This is how ANY future module "connects to the harness" without changing the orchestrator: import
this and call `emit(...)` / `record_run(...)` at the point of interest. Every call is fully
fail-open — if the store is unavailable or anything goes wrong, it silently no-ops, so a producer
can be added anywhere with zero risk to the run.

We deliberately do NOT wire these calls into the existing pipeline now (the ingester reconstructs
the same data from logs with zero engine changes). This module exists so new code can opt in later:

    from temporal_harness import tracer
    tracer.emit(run_id, "build_verify", verdict="PASS", failing_checks=[], token_minted=1)
    tracer.record_run({"run_id": run_id, "outcome": "accepted", ...})
"""

from . import trace_store


def emit(run_id, event_type, *, step=None, verdict=None, failing_checks=None,
         fidelity_status=None, token_minted=None, primitive_types=None, detail=None,
         db_path=None) -> None:
    """Append one fine-grained event to the trace store. Fail-open (never raises)."""
    try:
        conn = trace_store.connect(db_path)
        trace_store.insert_event(conn, {
            "run_id": run_id, "step": step, "event_type": event_type, "verdict": verdict,
            "failing_checks": failing_checks, "fidelity_status": fidelity_status,
            "token_minted": (None if token_minted is None else int(bool(token_minted))),
            "primitive_types": primitive_types, "detail": detail,
        })
    except Exception:
        pass


def record_run(run_record: dict, db_path=None) -> None:
    """Upsert a run-level record. Fail-open (never raises)."""
    try:
        conn = trace_store.connect(db_path)
        trace_store.upsert_run(conn, run_record)
    except Exception:
        pass
