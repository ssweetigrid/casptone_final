"""
test_handoff.py — the canonical forgecad.handoff.v1 artifact (offline, deterministic).

The handoff MAPPING is tested with a synthetic build trace (no geometry risk); a simple real build
covers the kernel -> handoff integration (placement_exact).
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cad_kernel import handoff, kernel  # noqa: E402


def _plan():
    return {"title": "Handoff Impeller", "assembly_kind": "single_solid", "primitives_sequence": [
        {"sequence_id": 1, "name": "hub", "primitive_type": "cylinder", "operation": "new",
         "parameters": {"radius": 20, "height": 30}},
        {"sequence_id": 2, "name": "blade", "primitive_type": "twisted_loft", "operation": "join",
         "parameters": {"profile": [[0, 0], [10, 0], [10, 2], [0, 2]],
                        "stations": [[0, 18, 0, 1], [40, 18, 30, 1]]},
         "pattern": {"kind": "radial", "count": 7, "axis": "z", "sweep_deg": 360}},
        {"sequence_id": 3, "name": "logo", "primitive_type": "custom", "operation": "join",
         "parameters": {"code_sketch": 'result = cq.Workplane("XY").text("X", 5, 1)'}},
        {"sequence_id": 4, "name": "round", "primitive_type": "fillet", "operation": "modify",
         "parameters": {"edges": "all", "radius": 1.0}},
    ]}


def _synthetic_meta(plan):
    """A hand-built build trace mirroring what the kernel emits (decouples the handoff test from
    geometry success)."""
    trace = []
    for st in plan["primitives_sequence"]:
        pt = st["primitive_type"]
        if pt in ("fillet", "chamfer", "shell"):
            trace.append({"sequence_id": st["sequence_id"], "name": st["name"], "part": None,
                          "kind": "modifier", "primitive_type": pt, "operation": "modify",
                          "parameters": st["parameters"]})
            continue
        kind = "custom" if pt == "custom" else ("contour" if pt == "twisted_loft" else "primitive")
        feat = {"sequence_id": st["sequence_id"], "name": st["name"], "part": None, "kind": kind,
                "primitive_type": pt, "operation": st["operation"], "parameters": st["parameters"],
                "placement": {"rotation_deg": [0, 0, 0], "translation": [0.0, 0.0, 5.0]},
                "bbox": {"xmin": -1, "xmax": 1, "ymin": -1, "ymax": 1, "zmin": 0, "zmax": 10}}
        if st.get("pattern"):
            feat["pattern"] = st["pattern"]
        trace.append(feat)
    return {"build_trace": trace}


def test_handoff_with_trace_is_exact():
    plan = _plan()
    meta = _synthetic_meta(plan)
    h = handoff.to_handoff(plan, meta=meta, token="abc123def456", measured_bbox={"z": 40})
    assert h["schema"] == "forgecad.handoff.v1"
    assert h["placement_exact"] is True
    assert h["verification_token"] == "abc123def456"
    assert h["feature_count"] == 4, h["feature_count"]        # one per step incl. the modifier
    blade = [f for f in h["features"] if f["name"] == "blade"][0]
    assert blade["pattern"]["count"] == 7 and "placement" in blade
    logo = [f for f in h["features"] if f["name"] == "logo"][0]
    assert logo["kind"] == "custom" and 'text("X"' in logo["cadquery_code"], logo
    parsed = json.loads(handoff.to_handoff_json(plan, meta=meta, token="t"))
    assert parsed["features"], parsed
    print("PASS handoff with trace: exact placement, pattern, custom code, valid JSON")


def test_handoff_without_trace_falls_back():
    plan = _plan()
    h = handoff.to_handoff(plan, meta=None)
    assert h["placement_exact"] is False
    assert h["feature_count"] == 4
    logo = [f for f in h["features"] if f["name"] == "logo"][0]
    assert 'text("X"' in logo["cadquery_code"]
    print("PASS handoff without trace: parametric fallback (placement_exact=False)")


def test_handoff_real_build_integration():
    """A simple, reliable real build (cylinder + attached box) -> exact placement in the handoff."""
    plan = {"title": "Pin", "assembly_kind": "single_solid", "primitives_sequence": [
        {"sequence_id": 1, "name": "base", "primitive_type": "cylinder", "operation": "new",
         "parameters": {"radius": 15, "height": 20}},
        {"sequence_id": 2, "name": "cap", "primitive_type": "box", "operation": "join",
         "parameters": {"length": 8, "width": 8, "height": 8}, "attach": {"to": "base", "at": "top"}},
    ]}
    res = kernel.build_plan(plan)
    assert res["ok"], res
    h = handoff.to_handoff(plan, meta=res["meta"], token="tok", measured_bbox={"z": 28})
    assert h["placement_exact"] is True and h["feature_count"] == 2
    cap = [f for f in h["features"] if f["name"] == "cap"][0]
    assert cap["placement"]["translation"][2] > 0, cap   # mated above the base
    print("PASS handoff integration: real build -> exact resolved placement")


def test_handoff_fail_open():
    for bad in (None, {}, {"primitives_sequence": None}, {"primitives_sequence": [{"x": 1}]}):
        out = handoff.to_handoff_json(bad)
        assert isinstance(out, str) and "forgecad.handoff.v1" in out
    print("PASS handoff never raises on garbage")


if __name__ == "__main__":
    test_handoff_with_trace_is_exact()
    test_handoff_without_trace_falls_back()
    test_handoff_real_build_integration()
    test_handoff_fail_open()
    print("ALL test_handoff PASS")
