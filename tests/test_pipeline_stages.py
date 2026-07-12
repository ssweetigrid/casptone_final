"""Pipeline stage split: state save/load + workflow references durable stages."""
import inspect
import json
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


# --- orchestrator stage API surface (no live RLM) ---
# Importing orchestrator needs API key — set dummy first
os_env_key = "RLM_MODEL_API_KEY"
import os
os.environ.setdefault(os_env_key, "dummy")

import orchestrator as orch

check("run_rlm_design exists", callable(getattr(orch, "run_rlm_design", None)))
check("host_finalize exists", callable(getattr(orch, "host_finalize", None)))
check("save_pipeline_state exists", callable(getattr(orch, "save_pipeline_state", None)))
check("load_pipeline_state exists", callable(getattr(orch, "load_pipeline_state", None)))

rid = "test-stage-unit-xyz"
path = orch.save_pipeline_state(rid, {
    "phase": "rlm_done",
    "plan_dict": {"title": "UnitTest", "primitives_sequence": []},
    "run_secret": "abc",
    "run_label": rid,
})
check("state file written", Path(path).exists())
loaded = orch.load_pipeline_state(rid)
check("state round-trip title", (loaded.get("plan_dict") or {}).get("title") == "UnitTest")
check("state has secret", loaded.get("run_secret") == "abc")

# geometry slot wrap in run_pipeline source
src = inspect.getsource(orch.run_pipeline)
check("run_pipeline uses geometry slot", "acquire_geometry_slot" in src)
src2 = inspect.getsource(orch.run_rlm_design)
check("run_rlm_design uses geometry slot", "acquire_geometry_slot" in src2)

# --- workflow stages ---
from temporal_harness import workflows, activities

wsrc = inspect.getsource(workflows.ForgeCADRunWorkflow.run)
check("workflow has rlm_design", "rlm_design_activity" in wsrc)
check("workflow has host_finalize", "host_finalize_activity" in wsrc)
check("workflow has create_run", "create_run_activity" in wsrc)
check("workflow has export_finalize", "export_finalize_activity" in wsrc)
check("workflow has get_progress query", "get_progress" in inspect.getsource(workflows.ForgeCADRunWorkflow))
check("workflow has approval signal", "set_approval" in inspect.getsource(workflows.ForgeCADRunWorkflow))

req = set(activities.REQUIRED_ACTIVITY_NAMES)
check("required rlm_design", "rlm_design_activity" in req)
check("required host_finalize", "host_finalize_activity" in req)
check("callable rlm_design", callable(activities.rlm_design_activity))
check("callable host_finalize", callable(activities.host_finalize_activity))

# HB still uses copy_context
hbs = inspect.getsource(activities._start_heartbeat_thread)
check("HB copy_context", "copy_context" in hbs)

# UI no-kill policy
ui = (ROOT / "ui_server.py").read_text(encoding="utf-8")
check("respawn refuses active runs", "_active_durable_runs" in ui and "refuse worker respawn" in ui)
check("KEEP_WORKER", "FORGECAD_KEEP_WORKER" in ui)
check("start stack soft-ensure", "Prefer soft-ensure" in ui or "never kill an already-running" in ui)

print(f"\n{ok}/{total} pipeline stage checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
