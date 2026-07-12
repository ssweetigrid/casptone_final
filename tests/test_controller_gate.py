import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cad_kernel import fidelity as fid
from cad_kernel import geometry_server as gs
from cad_kernel.attestation import SECRET_ENV_VAR
from tools import host_mcp


def _reqs():
    return {"functional": [], "environmental_thermal": [], "structural": [],
            "manufacturing_cost": []}


def _box_plan():
    return {
        "title": "controller gated box",
        "assembly_kind": "single_solid",
        "overall_dimensions": {"width": 40, "length": 40, "height": 40},
        "engineering_requirements": _reqs(),
        "assumptions": [],
        "clarifications": [],
        "primitives_sequence": [
            {
                "sequence_id": 1,
                "name": "base",
                "primitive_type": "box",
                "parameters": {"length": 40, "width": 40, "height": 40},
                "operation": "new",
                "rationale": "single solid box for controller gate testing",
            }
        ],
    }


def _reset_geometry_state():
    gs._LEDGER = {"total_attempts": 0, "plan_attempts": {}, "check_streak": {}}
    gs._BEST = {"rank": -1}
    gs._CANDIDATES.clear()
    gs._ITERATION_COUNTER = 0


def test_complex_runs_reject_direct_build_without_controller_ticket():
    _reset_geometry_state()
    os.environ[SECRET_ENV_VAR] = "testsecret"
    os.environ["FORGECAD_REQUIRE_CONTROLLER"] = "1"
    os.environ[fid.STUB_ENV] = json.dumps(
        {"recognizable": True, "missing_major_features": [], "present_features": ["box"]}
    )
    try:
        out = gs._build_iteration_impl(_box_plan())
    finally:
        os.environ.pop("FORGECAD_REQUIRE_CONTROLLER", None)
        os.environ.pop(fid.STUB_ENV, None)

    assert out["stage"] == "controller_gate", out
    assert out["verdict"] == "FAIL", out
    assert "controller" in out["next_action"].lower(), out
    assert not out.get("verification_token"), out


def test_design_iteration_issues_ticket_that_geometry_server_accepts():
    _reset_geometry_state()
    os.environ[SECRET_ENV_VAR] = "testsecret"
    os.environ["FORGECAD_REQUIRE_CONTROLLER"] = "1"
    os.environ[fid.STUB_ENV] = json.dumps(
        {"recognizable": True, "missing_major_features": [], "present_features": ["box"]}
    )
    try:
        decision = host_mcp.design_iteration(prompt="simple box", plan=_box_plan())
        ticket = decision["build_args"]["controller_ticket"]
        out = gs._build_iteration_impl(_box_plan(), controller_ticket=ticket)
    finally:
        os.environ.pop("FORGECAD_REQUIRE_CONTROLLER", None)
        os.environ.pop(fid.STUB_ENV, None)

    assert decision["required_next_tool"] == "geometry_kernel.build_iteration", decision
    assert out["verdict"] == "PASS", out
    assert out.get("verification_token"), out


if __name__ == "__main__":
    test_complex_runs_reject_direct_build_without_controller_ticket()
    test_design_iteration_issues_ticket_that_geometry_server_accepts()
    print("\nALL controller gate tests passed.")
