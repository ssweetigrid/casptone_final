"""Fail-open live tracer + emit_tool (no Temporal required)."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["FORGECAD_LIVE_TRACE"] = "1"
os.environ["FORGECAD_RUN_LABEL"] = "test-run-trace-1"

from temporal_harness import tracer  # noqa: E402

ok = 0
total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


tracer.emit("test-run-trace-1", "bvr_start", tool="build_verify_render")
tracer.emit("test-run-trace-1", "bvr_result", tool="build_verify_render",
            verdict="FAIL", failing_checks=["component_count"])
tracer.emit_tool("compile_joints", ok=True, detail={"n_joints": 2})

last = tracer.last_event("test-run-trace-1")
check("last event present", last is not None)
check("last has tool or type", bool(last.get("tool") or last.get("event_type")))
recent = tracer.recent_events("test-run-trace-1", limit=10)
check("recent >= 2", len(recent) >= 2)
check("current_run_id", tracer.current_run_id() == "test-run-trace-1")

# fail-open: emit with bad path must not raise
os.environ["FORGECAD_TRACE_DB"] = "/nonexistent/path/x.db"
try:
    tracer.emit("x", "noop")
    check("fail-open emit", True)
except Exception as e:
    check("fail-open emit", False, str(e))

print(f"\n{ok}/{total} live_trace checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
