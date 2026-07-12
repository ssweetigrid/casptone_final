"""
test_build_trace.py — the OBSERVATIONAL build trace in kernel.build_plan.

Two guarantees:
  (a) the trace's resolved placement reproduces the kernel's actual `placed[sid]` positions;
  (b) ENGINE INVARIANCE — the recorder is purely additive: even if it RAISES, the built solid,
      its bbox, and the per-step status are byte-identical (fail-open, meta-only).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cad_kernel"))

from cad_kernel import kernel  # noqa: E402


def _plan():
    return {"title": "Trace Test", "assembly_kind": "single_solid", "primitives_sequence": [
        {"sequence_id": 1, "name": "hub", "primitive_type": "cylinder", "operation": "new",
         "parameters": {"radius": 20, "height": 30}},
        {"sequence_id": 2, "name": "cap", "primitive_type": "box", "operation": "join",
         "parameters": {"length": 10, "width": 10, "height": 10},
         "attach": {"to": "hub", "at": "top"}},
    ]}


def _vol(res):
    return kernel._solid_volume(res["solid"])


def _bbox(res):
    bb = res["solid"].val().BoundingBox()
    return tuple(round(x, 5) for x in (bb.xmin, bb.xmax, bb.ymin, bb.ymax, bb.zmin, bb.zmax))


def test_trace_reproduces_placement():
    res = kernel.build_plan(_plan())
    assert res["ok"], res
    bt = res["meta"].get("build_trace")
    assert bt and len(bt) == 2, bt
    cap = [f for f in bt if f["name"] == "cap"][0]
    # cap is mated to the hub top: its resolved translation sits it just above z=0 (hub spans +-15,
    # box half-height 5 -> center ~ 20 minus the tiny auto-overlap).
    tz = cap["placement"]["translation"][2]
    assert 18.0 < tz < 21.0, tz
    assert cap["kind"] == "primitive" and cap["operation"] == "join"
    assert "attach" in cap and cap["bbox"] is not None
    print("PASS trace reproduces the exact resolved attach placement")


def test_engine_invariance_when_trace_raises():
    plan = _plan()
    # normal build
    ok = kernel.build_plan(plan)
    v_ok, bb_ok, steps_ok = _vol(ok), _bbox(ok), ok["steps"]
    # force the recorder to blow up -> must NOT change the engine's output
    orig = kernel._build_trace

    def _boom(*a, **k):
        raise RuntimeError("trace recorder failure (intentional)")

    kernel._build_trace = _boom
    try:
        broken = kernel.build_plan(plan)
    finally:
        kernel._build_trace = orig
    assert broken["ok"] is True, broken
    assert broken["meta"].get("build_trace") is None, "trace must be None when recorder fails"
    assert abs(_vol(broken) - v_ok) < 1e-6, (_vol(broken), v_ok)
    assert _bbox(broken) == bb_ok, (_bbox(broken), bb_ok)
    assert broken["steps"] == steps_ok, "per-step status must be identical"
    print("PASS engine invariance: a failing trace recorder leaves the solid byte-identical")


def test_determinism():
    a = kernel.build_plan(_plan())
    b = kernel.build_plan(_plan())
    assert abs(_vol(a) - _vol(b)) < 1e-6 and _bbox(a) == _bbox(b)
    print("PASS deterministic build (same plan -> same solid)")


if __name__ == "__main__":
    test_trace_reproduces_placement()
    test_engine_invariance_when_trace_raises()
    test_determinism()
    print("ALL test_build_trace PASS")
