"""
Offline test for analytics (Layer 3) — seed a temp store with synthetic runs and assert the
aggregations + report. No temporalio/LLM.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from temporal_harness import trace_store as ts, analytics  # noqa: E402


def _seed(conn):
    runs = [
        {"run_id": "a", "started_at": "2026-06-27T21:51:00Z", "title": "Centrifugal Compressor Impeller",
         "prompt": "an impeller", "outcome": "accepted", "trust_tier": "needs_review",
         "num_build_iterations": 5, "prompt_tokens": 40000, "completion_tokens": 1000, "est_cost": 0},
        {"run_id": "b", "started_at": "2026-06-27T12:34:00Z", "title": "Impeller One Blade",
         "prompt": "an impeller", "outcome": "besteffort", "trust_tier": "needs_review",
         "num_build_iterations": 7, "prompt_tokens": 60000, "completion_tokens": 1500, "est_cost": 0},
        {"run_id": "c", "started_at": "2026-06-27T10:31:00Z", "title": "Ergonomic Office Chair",
         "prompt": "a chair", "outcome": "accepted", "trust_tier": "certified",
         "num_build_iterations": 4, "prompt_tokens": 30000, "completion_tokens": 800, "est_cost": 0},
    ]
    for r in runs:
        ts.upsert_run(conn, r)
    ts.insert_event(conn, {"run_id": "b", "step": 30, "event_type": "build_verify", "verdict": "FAIL",
                           "failing_checks": ["no_self_intersections", "component_count"]})
    ts.insert_event(conn, {"run_id": "a", "step": 30, "event_type": "build_verify", "verdict": "FAIL",
                           "failing_checks": ["no_self_intersections"]})


def test_analytics():
    db = tempfile.mktemp(suffix=".db")
    try:
        conn = ts.connect(db)
        _seed(conn)
        s = analytics.summary(conn)
        assert s["total_runs"] == 3 and s["accepted"] == 2 and s["besteffort"] == 1, s
        assert s["accepted_rate"] == round(2 / 3, 3), s
        assert s["certified"] == 1 and s["needs_review"] == 2, s
        bo = analytics.by_object_type(conn)
        assert bo["impeller"]["runs"] == 2 and bo["chair"]["runs"] == 1, bo
        tf = dict(analytics.top_failing_checks(conn))
        assert tf.get("no_self_intersections") == 2 and tf.get("component_count") == 1, tf
        rep = analytics.render_report(conn)
        assert isinstance(rep, str) and "accepted_rate" in rep and "impeller" in rep, rep[:200]
        print("PASS analytics: summary / by_object_type / top_failing_checks / report")
    finally:
        try:
            os.path.exists(db) and os.remove(db)
        except Exception:
            pass


if __name__ == "__main__":
    test_analytics()
    print("\nALL analytics tests passed.")
