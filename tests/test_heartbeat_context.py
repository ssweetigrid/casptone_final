"""
Heartbeats must keep Temporal activity contextvars.

Root cause of forgecad-ui-1783726543994 / many 10m WorkflowFailureErrors:
  threading.Thread(target=hb_loop) does NOT inherit contextvars →
  activity.heartbeat raises RuntimeError('Not in activity context') →
  server Heartbeat timeout while RLM is still healthy.

Fix: start HB thread with contextvars.copy_context().run(...).
"""
from __future__ import annotations

import contextvars
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Minimal stand-in for temporalio.activity._Context
_ctx_var: contextvars.ContextVar = contextvars.ContextVar("forgecad_test_activity_ctx")


def _in_context() -> bool:
    return _ctx_var.get(None) is not None


def _fake_heartbeat(store: list):
    if not _in_context():
        raise RuntimeError("Not in activity context")
    store.append("ok")


def test_plain_thread_loses_context():
    """Document the bug: plain Thread does not see contextvars set on parent."""
    hits = []
    _ctx_var.set({"activity": True})

    def loop():
        try:
            _fake_heartbeat(hits)
        except RuntimeError as e:
            hits.append(f"err:{e}")

    t = threading.Thread(target=loop)
    t.start()
    t.join(timeout=2)
    assert hits and hits[0].startswith("err:"), hits
    assert "Not in activity context" in hits[0]
    print("PASS plain thread loses context (bug reproduced)")


def test_copy_context_run_preserves_context():
    """Fix: copy_context().run on the thread target preserves activity context."""
    hits = []
    _ctx_var.set({"activity": True})

    def loop():
        _fake_heartbeat(hits)

    ctx = contextvars.copy_context()
    t = threading.Thread(target=ctx.run, args=(loop,))
    t.start()
    t.join(timeout=2)
    assert hits == ["ok"], hits
    print("PASS copy_context().run preserves context for heartbeats")


def test_start_heartbeat_helper_uses_copy_context():
    """activities._start_heartbeat_thread must use copy_context (source inspection)."""
    import inspect
    from temporal_harness import activities

    src = inspect.getsource(activities._start_heartbeat_thread)
    assert "copy_context" in src, "must use contextvars.copy_context"
    assert "ctx.run" in src or "copy_context().run" in src.replace(" ", "")
    # Long activities go through _run_long_activity which starts the HB helper
    src_long = inspect.getsource(activities._run_long_activity)
    assert "_start_heartbeat_thread" in src_long
    src2 = inspect.getsource(activities.rlm_design_activity)
    assert "_run_long_activity" in src2
    print("PASS activities use context-aware heartbeat helper")


def test_workflow_finalizes_after_pipeline_failure():
    """Workflow source must still call export_finalize after RLM/pipeline ActivityError."""
    import inspect
    from temporal_harness import workflows

    src = inspect.getsource(workflows.ForgeCADRunWorkflow.run)
    assert "ActivityError" in src
    assert "export_finalize_activity" in src
    # export should appear after the try/except around rlm_design (or legacy pipeline)
    rlm_pos = src.find("rlm_design_activity")
    pipe_pos = src.find("run_pipeline_activity")
    stage_pos = rlm_pos if rlm_pos >= 0 else pipe_pos
    assert stage_pos >= 0
    assert stage_pos < src.find("export_finalize_activity")
    assert "heartbeat_timeout" in src
    assert "host_finalize_activity" in src
    print("PASS workflow finalizes after pipeline failure; has heartbeat_timeout + stages")


def test_humanize_heartbeat_mentions_context_bug():
    import ui_server as ui
    msg = ui._humanize_temporal_error(
        "WorkflowFailureError: Activity task timed out (activity Heartbeat timeout)")
    assert "heartbeat" in msg.lower()
    assert "direct mode" in msg.lower() or "artifacts" in msg.lower() or "besteffort" in msg.lower()
    print("PASS UI humanize for heartbeat timeout")


if __name__ == "__main__":
    test_plain_thread_loses_context()
    test_copy_context_run_preserves_context()
    test_start_heartbeat_helper_uses_copy_context()
    test_workflow_finalizes_after_pipeline_failure()
    test_humanize_heartbeat_mentions_context_bug()
    print("\nALL heartbeat-context tests passed.")
