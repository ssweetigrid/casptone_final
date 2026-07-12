import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import host_mcp


def _reqs():
    return {"functional": [], "environmental_thermal": [], "structural": [],
            "manufacturing_cost": []}


def _simple_plan():
    return {
        "title": "controller box",
        "assembly_kind": "single_solid",
        "overall_dimensions": {"width": 40, "length": 20, "height": 10},
        "engineering_requirements": _reqs(),
        "assumptions": ["default material"],
        "clarifications": [],
        "primitives_sequence": [
            {
                "sequence_id": 1,
                "name": "base",
                "primitive_type": "box",
                "parameters": {"length": 40, "width": 20, "height": 10},
                "operation": "new",
                "rationale": "simple base body for the controller test",
            }
        ],
    }


def test_design_iteration_starts_with_recipe_guided_primitive_plan():
    host_mcp._WORKING_PLAN = None
    host_mcp._ACTIVE_RECIPE_PLAN = None
    host_mcp._PENDING_REPAIR_PACKET = []

    out = host_mcp.design_iteration(
        prompt=(
            "Create a rounded hatchback vehicle with four wheels, headlights, "
            "front grille, windows, and curved wheel arch openings."
        )
    )

    assert out["phase"] == "build", out
    assert out["primitive_first"] is True, out
    assert out["required_next_tool"] == "geometry_kernel.build_iteration", out
    assert out["after_plan_tool"] == "geometry_kernel.build_iteration", out
    feature_ids = {f["feature_id"] for f in out["work_order"]["features"]}
    assert {"wheels", "headlights", "front_grille", "wheel_arches"} <= feature_ids
    assert out["working_plan"]["ok"] is True, out
    assert out["working_plan"]["plan"]["primitives_sequence"], out
    assert out["build_args"] == out["working_plan"].get("build_args", {}), out
    assert "build_verify_render" in out["deep_debug_tool"], out


def test_design_iteration_sets_valid_plan_and_requires_compact_build():
    host_mcp._WORKING_PLAN = None

    out = host_mcp.design_iteration(
        prompt="simple rectangular electronics enclosure",
        plan=_simple_plan(),
    )

    assert out["phase"] == "build", out
    assert out["required_next_tool"] == "geometry_kernel.build_iteration", out
    assert out["working_plan"]["validation"]["valid"] is True, out
    assert out["working_plan"]["plan"]["title"] == "controller box", out


def test_design_iteration_routes_visual_reject_to_recipe_repair_and_strategy_change():
    out = host_mcp.design_iteration(
        prompt=(
            "Create a rounded hatchback vehicle with four wheels, curved wheel arches, "
            "large headlights, front grille, and side windows."
        ),
        build_result={
            "verdict": "FAIL",
            "candidate_id": "cand-002-bad",
            "visual_judge": {
                "status": "reject",
                "repair_actions": [
                    "wheels: thin floating cylinders without proper wheel wells",
                    "body_chassis: blocky placeholder, needs curved hood and roofline",
                ],
            },
        },
        previous_defects=[
            "wheels: thin floating cylinders without proper wheel wells",
            "body_chassis: blocky placeholder, needs curved hood and roofline",
        ],
    )

    assert out["phase"] == "repair", out
    assert out["strategy_change_required"] is True, out
    assert out["required_next_tool"] == "cadquery_freeform_helper", out
    repair_ids = {r["feature_id"] for r in out["repair_packet"]}
    assert {"wheels", "wheel_arches"} <= repair_ids
    assert out["after_patch_tool"] == "geometry_kernel.build_iteration", out


def test_design_iteration_restores_prior_candidate_when_visual_score_regresses():
    out = host_mcp.design_iteration(
        prompt="classic compact car",
        previous_build_result={
            "candidate_id": "cand-088-closer",
            "visual_score": 0.78,
            "verdict": "FAIL",
        },
        build_result={
            "candidate_id": "cand-093-worse",
            "visual_score": 0.22,
            "verdict": "FAIL",
            "visual_judge": {"status": "reject", "repair_actions": ["headlights floating"]},
        },
    )

    assert out["phase"] == "restore_candidate", out
    assert out["required_next_tool"] == "geometry_kernel.restore_candidate", out
    assert out["candidate_id"] == "cand-088-closer", out
    assert out["after_restore_tool"] == "patch_working_plan", out
