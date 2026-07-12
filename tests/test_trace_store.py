"""
Offline test for the trace store (Layer 2). No temporalio, no LLM, no Deno — just sqlite3.
Locks the schema + JSON round-tripping + fail-safe upsert/insert/read.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from temporal_harness import trace_store as ts   # noqa: E402


def test_run_and_event_roundtrip():
    db = tempfile.mktemp(suffix=".db")
    try:
        conn = ts.connect(db)
        ts.upsert_run(conn, {
            "run_id": "r1", "started_at": "2026-06-27T21:51:04Z", "prompt": "design an impeller",
            "title": "Centrifugal Compressor Impeller", "outcome": "accepted",
            "trust_tier": "needs_review", "num_build_iterations": 3,
            "primitives_used": ["revolved_profile", "twisted_loft", "cylinder"],
            "export_paths": ["exports/output_Centrifugal_Compressor_Impeller.stl"], "source": "ingest"})
        ts.insert_event(conn, {"run_id": "r1", "step": 30, "event_type": "build_verify",
                               "verdict": "FAIL", "failing_checks": ["no_self_intersections"],
                               "fidelity_status": None, "token_minted": 0})
        ts.insert_event(conn, {"run_id": "r1", "step": 39, "event_type": "build_verify",
                               "verdict": "PASS", "failing_checks": [], "token_minted": 1})
        run = ts.get_run(conn, "r1")
        assert run["outcome"] == "accepted", run
        assert run["primitives_used"] == ["revolved_profile", "twisted_loft", "cylinder"], run
        assert run["export_paths"][0].endswith(".stl"), run
        evs = ts.events_for(conn, "r1")
        assert len(evs) == 2 and evs[0]["verdict"] == "FAIL" and evs[1]["verdict"] == "PASS", evs
        assert evs[0]["failing_checks"] == ["no_self_intersections"], evs[0]
        assert ts.all_runs(conn)[0]["run_id"] == "r1"
        print("PASS trace store: run + events round-trip (JSON fields decoded), idempotent upsert")
        # upsert again with new outcome -> replaced, not duplicated
        ts.upsert_run(conn, {"run_id": "r1", "outcome": "besteffort"})
        assert ts.get_run(conn, "r1")["outcome"] == "besteffort"
        assert len(ts.all_runs(conn)) == 1
        print("PASS trace store: upsert replaces (no duplicate runs)")
    finally:
        try:
            os.path.exists(db) and os.remove(db)
        except Exception:
            pass


def test_failsafe_partial_record():
    db = tempfile.mktemp(suffix=".db")
    try:
        conn = ts.connect(db)
        ts.upsert_run(conn, {"run_id": "r2"})            # minimal
        ts.insert_event(conn, {"run_id": "r2"})          # minimal
        assert ts.get_run(conn, "r2")["run_id"] == "r2"
        print("PASS trace store: fail-safe on partial records")
    finally:
        try:
            os.path.exists(db) and os.remove(db)
        except Exception:
            pass


if __name__ == "__main__":
    test_run_and_event_roundtrip()
    test_failsafe_partial_record()
    print("\nALL trace-store tests passed.")
