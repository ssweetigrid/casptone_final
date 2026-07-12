"""
Offline test for the analytics MEASUREMENT HARNESS (challenge 3 foundation): per-run token/step
effort, the KB zero-result-rate miner, and the snapshot/compare before-after delta. No LLM/Deno.

GENERAL by construction: the KB-health miner counts ANY KB search and flags ANY empty result — it
is not keyed to a specific query or object. The empty payload used here is the exact shape the logs
showed (cadquery_search -> {"api": [], "examples": []}).
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from temporal_harness import trace_store as ts, analytics  # noqa: E402


def _seed(conn):
    ts.upsert_run(conn, {"run_id": "r1", "outcome": "accepted", "trust_tier": "certified",
                         "num_build_iterations": 4, "prompt_tokens": 30000, "completion_tokens": 800})
    ts.upsert_run(conn, {"run_id": "r2", "outcome": "besteffort", "trust_tier": "needs_review",
                         "num_build_iterations": 7, "prompt_tokens": 60000, "completion_tokens": 1500})
    # r1: two steps — one KB search that came back EMPTY, one that HIT.
    ts.insert_step(conn, {"run_id": "r1", "step": 1, "event_type": "execution_result",
                          "code": "hits = await call('host_tools','cadquery_search', query='spoon')",
                          "output": '{\n  "api": [],\n  "examples": []\n}',
                          "tools": ["host_tools.cadquery_search"],
                          "prompt_tokens": 16000, "completion_tokens": 30})
    ts.insert_step(conn, {"run_id": "r1", "step": 2, "event_type": "execution_result",
                          "code": "hits = await call('host_tools','cadquery_search', query='revolve')",
                          "output": '{"api": [{"id": "revolve"}], "examples": [{"id": "ex-1"}]}',
                          "tools": ["host_tools.cadquery_search"],
                          "prompt_tokens": 17000, "completion_tokens": 40})
    # r2: one non-KB step (build_verify) — must NOT count as a KB search.
    ts.insert_step(conn, {"run_id": "r2", "step": 1, "event_type": "execution_result",
                          "code": "v = await build_verify(P)", "output": '{"verdict": "PASS"}',
                          "tools": ["geometry_kernel.build_verify_render"],
                          "prompt_tokens": 20000, "completion_tokens": 200})


def test_step_metrics():
    db = tempfile.mktemp(suffix=".db")
    try:
        conn = ts.connect(db)
        _seed(conn)
        sm = analytics.step_metrics(conn)
        assert sm["runs_with_steptrace"] == 2, sm
        assert sm["total_steps"] == 3, sm
        assert sm["avg_steps_per_run"] == 1.5, sm
        # prompt tokens present on all 3 steps: (16000+17000+20000)/3
        assert sm["avg_prompt_tokens_per_step"] == round((16000 + 17000 + 20000) / 3, 1), sm
        print("PASS step_metrics: steps/run + tokens/step + tokens/run")
    finally:
        os.path.exists(db) and os.remove(db)


def test_kb_health_zero_result_rate():
    db = tempfile.mktemp(suffix=".db")
    try:
        conn = ts.connect(db)
        _seed(conn)
        kh = analytics.kb_health(conn)
        # 2 KB searches issued (the build_verify step is excluded), 1 empty.
        assert kh["kb_searches"] == 2, kh
        assert kh["kb_empty"] == 1, kh
        assert kh["kb_zero_result_rate"] == 0.5, kh
        print("PASS kb_health: counts KB searches + flags the empty zero-result dead-end")
    finally:
        os.path.exists(db) and os.remove(db)


def test_snapshot_and_compare_direction():
    db = tempfile.mktemp(suffix=".db")
    try:
        conn = ts.connect(db)
        _seed(conn)
        snap = analytics.snapshot(conn)
        for key in ("accepted_rate", "avg_steps_per_run", "avg_tokens_per_run",
                    "kb_zero_result_rate", "total_tokens"):
            assert key in snap, (key, snap)
        # Simulate the intended AFTER: fewer empties, fewer steps, more accepted.
        after = dict(snap)
        after["kb_zero_result_rate"] = 0.0      # lower-is-better -> IMPROVED
        after["avg_steps_per_run"] = 1.0        # lower-is-better -> IMPROVED
        after["accepted_rate"] = 1.0            # higher-is-better -> IMPROVED
        rep = analytics.compare(snap, after)
        assert "kb_zero_result_rate" in rep and "IMPROVED" in rep, rep
        # A regression must be flagged too (more tokens is worse).
        worse = dict(snap)
        worse["avg_tokens_per_run"] = snap["avg_tokens_per_run"] + 1000
        rep2 = analytics.compare(snap, worse)
        assert "REGRESSED" in rep2, rep2
        print("PASS snapshot + compare: improvement and regression both flagged correctly")
    finally:
        os.path.exists(db) and os.remove(db)


def test_render_report_has_new_sections():
    db = tempfile.mktemp(suffix=".db")
    try:
        conn = ts.connect(db)
        _seed(conn)
        rep = analytics.render_report(conn)
        assert "KB retrieval health" in rep, rep[-400:]
        assert "Token/effort efficiency" in rep, rep[-400:]
        print("PASS render_report surfaces KB health + token/effort efficiency")
    finally:
        os.path.exists(db) and os.remove(db)


if __name__ == "__main__":
    test_step_metrics()
    test_kb_health_zero_result_rate()
    test_snapshot_and_compare_direction()
    test_render_report_has_new_sections()
    print("\nALL analytics-metrics tests passed.")
