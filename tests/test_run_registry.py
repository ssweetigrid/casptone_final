"""Multi-run registry + capacity tests (no CAD, no Temporal)."""
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["FORGECAD_MAX_CONCURRENT_RUNS"] = "2"

from run_registry import RunRegistry  # noqa: E402

ok = 0
total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


reg = RunRegistry(persist=False)  # isolated; do not load sessions/ui_runs.json
a = reg.create("prompt a", user_id="u1")
b = reg.create("prompt b", user_id="u2")
check("two concurrent creates", a["run_id"] != b["run_id"])
check("active=2", reg.active_count() == 2)
check("at capacity", reg.can_start() is False)
try:
    reg.create("prompt c")
    check("third blocked", False)
except RuntimeError as e:
    check("third blocked", True)
    check("error names blockers", "Blocking:" in str(e) or "runs clear" in str(e))

reg.update(a["run_id"], status="running")
reg.append_log(a["run_id"], "line1")
reg.append_timeline(a["run_id"], {"tool": "build_verify_render", "verdict": "FAIL"})
g = reg.get(a["run_id"])
check("log captured", "line1" in (g.get("log") or []))
check("timeline captured", len(g.get("timeline") or []) == 1)
reg.update(a["run_id"], status="done")
check("after done can start", reg.can_start() is True)
check("list multi-user", len(reg.list_runs(limit=10)) >= 2)
check("filter user", len(reg.list_runs(user_id="u1")) >= 1)

# Ghost prune: fake test id + abandoned queue must free capacity
reg2 = RunRegistry(persist=False)
reg2.ensure("forgecad-ui-test-quiet-only", status="running", prompt="long llm", mode="direct")
reg2.ensure("forgecad-ui-ghost-queue", status="queued", prompt="prompt a", mode="direct")
# force old start_ts on ghost queue
with reg2._lock:
    reg2._runs["forgecad-ui-ghost-queue"]["start_ts"] = time.time() - 99999
    reg2._runs["forgecad-ui-ghost-queue"]["status"] = "queued"
ch = reg2.prune_stale_active(force_clear_abandoned=True)
check("prune made changes", len(ch) >= 1, str(ch))
check("test id not active", reg2.get("forgecad-ui-test-quiet-only")["status"] in ("cancelled", "done"))
check("after prune can start", reg2.can_start() is True)

reg3 = RunRegistry(persist=False)
reg3.ensure("x", status="running", prompt="real")
reg3.ensure("y", status="running", prompt="real2")
cleared = reg3.clear_all_active()
check("clear_all frees", reg3.active_count() == 0 and len(cleared) == 2)

print(f"\n{ok}/{total} run_registry checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
