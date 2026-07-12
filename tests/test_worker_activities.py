"""Worker activity names must match workflow requirements (stale-worker guard)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from temporal_harness import activities  # noqa: E402

ok = total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


required = set(activities.REQUIRED_ACTIVITY_NAMES)
check("has create_run", "create_run_activity" in required)
check("has export_finalize", "export_finalize_activity" in required)
check("has run_pipeline", "run_pipeline_activity" in required)
check("has rlm_design", "rlm_design_activity" in required)
check("has host_finalize", "host_finalize_activity" in required)
check("has clarify", "clarify_activity" in required)
check("has ingest", "ingest_activity" in required)

# Callables exist
for name in required:
    check(f"callable {name}", callable(getattr(activities, name, None)))

# Workflow imports the same names
src = (ROOT / "temporal_harness" / "workflows.py").read_text(encoding="utf-8")
for name in ("create_run_activity", "rlm_design_activity", "host_finalize_activity",
             "export_finalize_activity", "ingest_activity"):
    check(f"workflow refs {name}", name in src)

print(f"\n{ok}/{total} worker activity checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
