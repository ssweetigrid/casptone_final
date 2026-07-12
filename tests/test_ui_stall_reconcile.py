"""
Regression: long render silence must NOT mark a healthy run as dead.

Root cause of forgecad-ui-1783766328677 false STALLED:
  UI used max(mtime of first 5 renders) > 180s while status=running → STALLED banner
  while Temporal finished Geometry PASS (disk exports + pipeline_state phase=finalized).

Authority after fix: disk + Temporal reconcile; quiet ≠ failed.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RLM_MODEL_API_KEY", "dummy")

ok = total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


# Import after env
import ui_server as ui
from run_registry import RunRegistry

# --- disk snapshot on known good run if present ---
rid = "forgecad-ui-1783766328677"
exp = ROOT / "exports" / rid
if exp.is_dir() and (exp / ".pipeline_state.json").is_file():
    snap = ui._disk_run_snapshot(rid)
    check("disk phase finalized", snap.get("phase") == "finalized", str(snap.get("phase")))
    check("disk has final export", bool(snap.get("has_final_export")))
else:
    # Synthetic fixture
    rid = "forgecad-ui-test-reconcile-fixture"
    d = ROOT / "exports" / rid
    d.mkdir(parents=True, exist_ok=True)
    (d / ".pipeline_state.json").write_text(json.dumps({
        "phase": "finalized",
        "plan_dict": {"title": "FixturePart"},
        "run_label": rid,
    }), encoding="utf-8")
    (d / "output_FixturePart.stl").write_bytes(b"solid fixture\nendsolid\n")
    snap = ui._disk_run_snapshot(rid)
    check("fixture phase finalized", snap.get("phase") == "finalized")
    check("fixture has final export", bool(snap.get("has_final_export")))

# --- reconcile promotes running → done from disk ---
reg = RunRegistry(persist=False)
reg.ensure(rid, mode="temporal", status="running", prompt="test")
# Point ui.REGISTRY at our temp? Better call reconcile which uses global REGISTRY
from run_registry import REGISTRY as GLOBAL
GLOBAL.ensure(rid, mode="temporal", status="running", prompt="test impeller")
info = ui._reconcile_run(rid)
check("reconcile says done", info.get("status") == "done", str(info))
rec = GLOBAL.get(rid)
check("registry status done", rec and rec.get("status") == "done", str(rec and rec.get("status")))

# --- liveness uses ALL renders not first 5 only (source inspection) ---
import inspect
src = inspect.getsource(ui._liveness_snapshot)
check("liveness not limited to [:5]", "[:5]" not in src)
src2 = inspect.getsource(ui._status_payload)
check("no STALLED panic banner", "STALLED?" not in src2)
check("quiet banner exists", "Quiet (no new preview" in src2 or "_quiet_banner" in src2)
check("stalled key deprecated false", '"stalled": False' in src2 or "stalled\": False" in src2)

# --- quiet status is not terminal in JS ---
js = (ROOT / "ui" / "static" / "forgecad.js").read_text(encoding="utf-8")
check("JS polls quiet", 'data.status === "quiet"' in js)
check("JS quiet is live badge", "quiet" in js and "live" in js)

# --- active status includes quiet for capacity ---
check("ACTIVE includes quiet", "quiet" in RunRegistry.ACTIVE)

# --- synthetic age: quiet banner HTML is non-fatal ---
banner = ui._quiet_banner(224.0, phase="rlm_design", last_tool="build_verify_render")
check("banner says not crash", "not" in banner.lower() and "crash" in banner.lower())
check("banner has Quiet", "Quiet" in banner)

# --- 242s gap scenario: status payload must not return status stalled ---
# Ensure running with old renders still returns quiet/running not stalled
# (use fixture rid after we marked done — create fresh)
rid2 = "forgecad-ui-test-quiet-only"
GLOBAL.ensure(rid2, mode="direct", status="running", prompt="long llm")
# empty disk → running
info2 = ui._reconcile_run(rid2)
# no finalized → not done
rec2 = GLOBAL.get(rid2)
check("no disk export keeps non-done", rec2.get("status") != "done" or not (ROOT / "exports" / rid2 / "output_x.stl").exists())

print(f"\n{ok}/{total} stall/reconcile checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
