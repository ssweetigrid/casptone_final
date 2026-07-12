"""
test_cq_export.py — the whole-design CadQuery exporter (offline, text-only, deterministic).

Asserts the script reconstructs primitive/contour/custom geometry faithfully and never raises on
malformed input.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cad_kernel import cq_export


def _impeller_plan():
    return {
        "title": "Test Impeller",
        "assembly_kind": "single_solid",
        "primitives_sequence": [
            {"sequence_id": 1, "name": "hub", "primitive_type": "cylinder",
             "operation": "new", "parameters": {"radius": 20, "height": 30}},
            {"sequence_id": 2, "name": "bore", "primitive_type": "cylinder",
             "operation": "cut", "parameters": {"radius": 5, "height": 40}},
            {"sequence_id": 3, "name": "blade", "primitive_type": "twisted_loft",
             "operation": "join",
             "parameters": {"profile": [[0, 0], [10, 0], [10, 2], [0, 2]],
                            "stations": [[0, 18, 0, 1], [40, 18, 30, 1]]},
             "pattern": {"kind": "radial", "count": 7, "axis": "z", "sweep_deg": 360}},
            {"sequence_id": 4, "name": "rounding", "primitive_type": "fillet",
             "operation": "modify", "parameters": {"edges": "all", "radius": 1.0}},
            {"sequence_id": 5, "name": "logo", "primitive_type": "custom",
             "operation": "join",
             "parameters": {"code_sketch": 'result = cq.Workplane("XY").text("X", 5, 1)'}},
        ],
    }


def test_script_contains_expected_geometry():
    s = cq_export.plan_to_script(_impeller_plan())
    assert "import cadquery as cq" in s, "header import missing"
    assert 'cq.Workplane("XY").cylinder(' in s, "primitive template expression missing"
    assert "twisted_loft(" in s, "contour helper call missing"
    assert 'result = cq.Workplane("XY").text("X", 5, 1)' in s, "custom code not emitted verbatim"
    # radial pattern of 7 blades is unrolled into a loop unioning copies
    assert "for _i in range(" in s and ".union(" in s, "pattern not unrolled"
    # modifier surfaced
    assert "fillet(" in s, "fillet modifier missing"
    print("ok: script reconstructs primitive + contour + custom + pattern + modifier")


def test_fail_open_on_garbage():
    for bad in ({}, {"primitives_sequence": [{"primitive_type": "???"}]},
                {"primitives_sequence": [{"primitive_type": "custom", "parameters": {}}]},
                {"primitives_sequence": None}):
        out = cq_export.plan_to_script(bad)
        assert isinstance(out, str) and "import cadquery as cq" in out, f"fail-open broke on {bad}"
    print("ok: never raises, always returns a header")


def test_exact_placement_with_trace():
    """With a build trace, placement is exact (.translate with real numbers) and the 'approximated'
    attach note is gone."""
    from cad_kernel import kernel
    plan = {"title": "Exact", "assembly_kind": "single_solid", "primitives_sequence": [
        {"sequence_id": 1, "name": "hub", "primitive_type": "cylinder", "operation": "new",
         "parameters": {"radius": 20, "height": 30}},
        {"sequence_id": 2, "name": "cap", "primitive_type": "box", "operation": "join",
         "parameters": {"length": 10, "width": 10, "height": 10},
         "attach": {"to": "hub", "at": "top"}},
    ]}
    res = kernel.build_plan(plan)
    bt = res["meta"]["build_trace"]
    s = cq_export.plan_to_script(plan, build_trace=bt)
    assert "EXACT placement from build trace" in s, "header should flag exact placement"
    assert ".translate((" in s, "exact translate call missing"
    assert "exact resolved placement (from build trace)" in s, "exact attach note missing"
    assert "snaps to contact" not in s, "approximation note should be gone with a trace"
    # without a trace, the approximation path is intact
    s2 = cq_export.plan_to_script(plan)
    assert "snaps to contact" in s2, "no-trace path should keep the approximate attach note"
    print("ok: exact placement emitted with a trace; approximate path intact without one")


if __name__ == "__main__":
    test_script_contains_expected_geometry()
    test_fail_open_on_garbage()
    test_exact_placement_with_trace()
    print("ALL test_cq_export PASS")
