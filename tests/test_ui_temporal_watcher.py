"""
Task 1 (offline, no Temporal server): the fix for the UI staying 'running' forever after a durable
run finishes, and refusing new runs ("a run is already in progress").

Locks down two host-side pieces of ui_server.py:
  * _apply_temporal_result(res): maps a finished ForgeCADRunWorkflow result onto _RUN (done/failed) —
    the completion-feedback path the old fire-and-forget _watch_temporal lacked.
  * _run_is_busy(): the un-wedgeable guard — a Temporal run whose watcher thread has DIED (or any
    terminal status) is NOT busy, so a crashed/finished watcher can never permanently block new runs.

No temporalio, no LLM, no Deno.
"""
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PRIMITIVES_JSON_DATA", (ROOT / "schemas" / "primitives.json").read_text())
os.environ.setdefault("RLM_MODEL_API_KEY", "dummy")

import ui_server as ui  # noqa: E402


def _reset_run(**kw):
    base = {"status": "idle", "result": None, "error": None, "prompt": None,
            "log": [], "start_ts": 0.0, "mode": "direct", "workflow_id": None}
    base.update(kw)
    with ui._LOCK:
        ui._RUN.clear()
        ui._RUN.update(base)


def test_apply_result_ok_marks_done():
    _reset_run(status="running", mode="temporal")
    ui._apply_temporal_result({"build": {"ok": True, "result": {"title": "Ring Gear",
                                                                "verdict": "PASS",
                                                                "trust_tier": "certified"}}})
    assert ui._RUN["status"] == "done", ui._RUN
    assert ui._RUN["result"]["title"] == "Ring Gear", ui._RUN
    assert ui._RUN["error"] is None
    print("PASS _apply_temporal_result(ok) -> status=done with the orchestrator result")


def test_apply_result_not_ok_marks_failed():
    _reset_run(status="running", mode="temporal")
    ui._apply_temporal_result({"build": {"ok": False, "error": "PipelineError: token gate rejected"}})
    assert ui._RUN["status"] == "failed", ui._RUN
    assert "token gate" in (ui._RUN["error"] or ""), ui._RUN
    print("PASS _apply_temporal_result(not ok) -> status=failed with the error")


def test_apply_result_missing_build_is_failed_not_crash():
    _reset_run(status="running", mode="temporal")
    ui._apply_temporal_result({})           # no 'build' key
    assert ui._RUN["status"] == "failed", ui._RUN
    ui._apply_temporal_result(None)         # None result
    assert ui._RUN["status"] == "failed", ui._RUN
    print("PASS _apply_temporal_result(missing/None) -> failed (no crash)")


def test_apply_result_ok_without_result_dict():
    _reset_run(status="running", mode="temporal")
    ui._apply_temporal_result({"build": {"ok": True}})   # ok but no 'result'
    assert ui._RUN["status"] == "done", ui._RUN
    assert ui._RUN["result"] == {"ok": True}, ui._RUN
    print("PASS _apply_temporal_result(ok w/o result) -> done with {'ok': True}")


def test_busy_false_when_terminal():
    for st in ("idle", "done", "failed"):
        _reset_run(status=st, mode="temporal")
        ui._WATCH_THREAD = None
        assert ui._run_is_busy() is False, st
    print("PASS _run_is_busy() is False for idle/done/failed (a new run is always allowed)")


def test_busy_true_for_live_direct_run():
    _reset_run(status="running", mode="direct")
    assert ui._run_is_busy() is True
    print("PASS _run_is_busy() is True for a live direct run")


def test_busy_temporal_tracks_watcher_thread_liveness():
    # Alive watcher -> busy. Dead/finished watcher -> NOT busy (un-wedgeable: a crashed watcher can
    # never permanently block the UI).
    stop = threading.Event()
    alive = threading.Thread(target=stop.wait, daemon=True)
    alive.start()
    _reset_run(status="running", mode="temporal")
    ui._WATCH_THREAD = alive
    assert ui._run_is_busy() is True, "a live temporal watcher must read as busy"

    stop.set()
    alive.join(timeout=2)
    assert not alive.is_alive()
    assert ui._run_is_busy() is False, "a dead temporal watcher must NOT keep the UI wedged"

    ui._WATCH_THREAD = None
    assert ui._run_is_busy() is False, "no watcher thread at all -> not busy"
    print("PASS _run_is_busy() tracks the temporal watcher thread: alive=busy, dead/none=free")


if __name__ == "__main__":
    test_apply_result_ok_marks_done()
    test_apply_result_not_ok_marks_failed()
    test_apply_result_missing_build_is_failed_not_crash()
    test_apply_result_ok_without_result_dict()
    test_busy_false_when_terminal()
    test_busy_true_for_live_direct_run()
    test_busy_temporal_tracks_watcher_thread_liveness()
    print("\nALL temporal-watcher tests passed.")
