"""
Acceptance integrity — close loopholes that let bag-of-floating-parts PASS.

Repro: forgecad-ui-1783682960 FINAL plan was assembly + part="bicycle" for all steps,
mesh had 18 disconnected components, yet verify_assembly_coherence (1 part) PASSed.

Run: python tests/test_acceptance_integrity.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cad_kernel"))

from cad_kernel import kernel, verify  # noqa: E402
from cad_kernel.joint_compile import compile_joints  # noqa: E402

ok = 0
total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


def _base_plan(seq, kind="assembly"):
    return {
        "title": "t",
        "assembly_kind": kind,
        "overall_dimensions": {"width": 200, "length": 200, "height": 200},
        "engineering_requirements": {
            "functional": ["t"], "environmental_thermal": ["t"],
            "structural": ["t"], "manufacturing_cost": ["t"],
        },
        "assumptions": ["test"],
        "clarifications": [],
        "primitives_sequence": seq,
    }


# --- 1. Two floating boxes under ONE part name + assembly → FAIL component_count ---
bag = _base_plan([
    {"sequence_id": 1, "name": "a", "part": "bag", "primitive_type": "box",
     "parameters": {"length": 20, "width": 20, "height": 20},
     "operation": "new", "position": [0, 0, 0], "rotation": [0, 0, 0],
     "rationale": "first floating box in the bag of parts"},
    {"sequence_id": 2, "name": "b", "part": "bag", "primitive_type": "box",
     "parameters": {"length": 20, "width": 20, "height": 20},
     "operation": "new", "position": [200, 0, 0], "rotation": [0, 0, 0],
     "rationale": "second floating box far away from the first"},
], kind="assembly")
r = kernel.build_plan(bag)
check("bag builds", r["ok"])
v = verify.verify_solid(r["solid"], plan=bag, part_solids=r["meta"]["part_solids"])
check("bag-of-parts under one part= FAILS verify", v["verdict"] == "FAIL",
      str([c for c in v["checks"] if not c["passed"]]))
failed_names = {c["name"] for c in v["checks"] if not c["passed"]}
check("fails component_count or assembly_structure",
      "component_count" in failed_names or "assembly_structure" in failed_names
      or "parts_sound" in failed_names, str(failed_names))

# --- 2. Same geometry as two real parts with no attach → FAIL assembly_coherent ---
two = _base_plan([
    {"sequence_id": 1, "name": "a", "part": "a", "primitive_type": "box",
     "parameters": {"length": 20, "width": 20, "height": 20},
     "operation": "new", "position": [0, 0, 0], "rotation": [0, 0, 0],
     "rationale": "part A of a two-part disconnected assembly"},
    {"sequence_id": 2, "name": "b", "part": "b", "primitive_type": "box",
     "parameters": {"length": 20, "width": 20, "height": 20},
     "operation": "new", "position": [200, 0, 0], "rotation": [0, 0, 0],
     "rationale": "part B floating far from A without an attach"},
], kind="assembly")
r2 = kernel.build_plan(two)
v2 = verify.verify_solid(r2["solid"], plan=two, part_solids=r2["meta"]["part_solids"])
check("two disconnected named parts FAIL coherence", v2["verdict"] == "FAIL")

# --- 3. Flush-stacked boxes (mates) still PASS as single_solid ---
stack = _base_plan([
    {"sequence_id": 1, "name": "base", "primitive_type": "box",
     "parameters": {"length": 40, "width": 40, "height": 20},
     "operation": "new", "rationale": "base of flush stack for integrity test"},
    {"sequence_id": 2, "name": "top", "primitive_type": "box",
     "parameters": {"length": 30, "width": 30, "height": 20},
     "operation": "join", "attach": {"to": "base", "at": "top"},
     "rationale": "top box mated flush to base top face"},
], kind="single_solid")
r3 = kernel.build_plan(stack)
v3 = verify.verify_solid(r3["solid"], plan=stack, expected_components=1)
check("flush stack still PASSes", v3["verdict"] == "PASS", str(v3.get("checks")))

# --- 4. Real multi-part assembly (two parts touching) still PASSes ---
touch = _base_plan([
    {"sequence_id": 1, "name": "base", "part": "base", "primitive_type": "box",
     "parameters": {"length": 40, "width": 40, "height": 20},
     "operation": "new", "rationale": "base part of a true multi-part assembly"},
    {"sequence_id": 2, "name": "cap", "part": "cap", "primitive_type": "box",
     "parameters": {"length": 30, "width": 30, "height": 10},
     "operation": "new", "attach": {"to": "base", "at": "top"},
     "rationale": "cap part attached to base top so they touch"},
], kind="assembly")
r4 = kernel.build_plan(touch)
v4 = verify.verify_solid(r4["solid"], plan=touch, part_solids=r4["meta"]["part_solids"])
check("two touching named parts PASS assembly", v4["verdict"] == "PASS", str(v4.get("checks")))

# --- 5. Replay bicycle FINAL from log if present ---
log = ROOT / "logs" / "geometry_planning_2026-07-10T11-29-41-916Z.jsonl"
if log.exists():
    plan = None
    with open(log) as f:
        for line in f:
            o = json.loads(line)
            if o.get("event_type") == "final_result":
                plan = o.get("result")
                break
    if isinstance(plan, dict) and plan.get("primitives_sequence"):
        rb = kernel.build_plan(plan)
        check("bike FINAL still builds", rb["ok"])
        vb = verify.verify_solid(
            rb["solid"], plan=plan, part_solids=(rb.get("meta") or {}).get("part_solids"))
        check("bike FINAL (18-island bag) now FAILS", vb["verdict"] == "FAIL",
              str([c["name"] for c in vb["checks"] if not c["passed"]]))
    else:
        check("bike log FINAL present", False, "no final_result plan")
else:
    print("  [skip] bike log not on disk — fixture optional")

# --- 6. Joint-compiled coaxial+insertion still PASSes ---
cj = compile_joints(
    parts={
        "axle": {"primitive_type": "cylinder", "parameters": {"radius": 5, "height": 80},
                 "rationale": "axle for acceptance integrity joint test"},
        "wheel": {"primitive_type": "cylinder", "parameters": {"radius": 40, "height": 12},
                  "rationale": "wheel disk for acceptance integrity joint test"},
    },
    nodes={"hub": [0.0, 0.0, 50.0]},
    joints=[{
        "name": "hub", "type": "coaxial", "at": "hub", "axis": "Y",
        "parts": ["axle", "wheel"], "insertion": True,
    }],
    assembly_kind="assembly",
    title="Joint hub",
)
check("joint compile ok", cj["ok"])
if cj["ok"]:
    rj = kernel.build_plan(cj["plan"])
    vj = verify.verify_solid(
        rj["solid"], plan=cj["plan"], part_solids=rj["meta"]["part_solids"])
    check("joint coaxial+insertion still PASSes", vj["verdict"] == "PASS",
          str([c for c in vj["checks"] if not c["passed"]]))

print(f"\n{ok}/{total} acceptance integrity checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
