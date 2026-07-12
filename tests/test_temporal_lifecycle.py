"""Concurrent Temporal safety: starting run B must not kill the worker."""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ok = total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


src = (ROOT / "ui_server.py").read_text(encoding="utf-8")

# /run path must call ensure, not respawn
# Find the durable submit block roughly
run_block_start = src.find("Concurrent-safe: NEVER kill the worker")
check("run path documents never-kill", run_block_start > 0)
if run_block_start > 0:
    chunk = src[run_block_start:run_block_start + 1200]
    check("run path uses ensure_worker", "_ensure_temporal_worker" in chunk)
    check("run path does not respawn", "_respawn_temporal_worker" not in chunk)

check("ensure_temporal_worker exists", "def _ensure_temporal_worker" in src)
check("respawn only for explicit start", "def _respawn_temporal_worker" in src)

# Temporal start clarify logic
check("start_temporal clarify when no qa", "clarify\": not has_qa" in src or "not has_qa" in src)
check("unique workflow ids ms", "time.time() * 1000" in src)

# Workflow heartbeat
wsrc = (ROOT / "temporal_harness" / "workflows.py").read_text(encoding="utf-8")
check("heartbeat >= 5 min", "minutes=10" in wsrc or "minutes=5" in wsrc or "minutes=15" in wsrc)
check("stage split rlm_design", "rlm_design_activity" in wsrc)
check("stage split host_finalize", "host_finalize_activity" in wsrc)

# Orchestrator no global wipe
osrc = (ROOT / "orchestrator.py").read_text(encoding="utf-8")
check("no global solid-*.png wipe", 'glob("solid-*.png")' not in osrc)
check("per-run FORGECAD_RUN_LABEL in geom_env", '"FORGECAD_RUN_LABEL"' in osrc or "'FORGECAD_RUN_LABEL'" in osrc)

print(f"\n{ok}/{total} temporal lifecycle checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
