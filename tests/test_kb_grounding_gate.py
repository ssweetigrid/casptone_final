import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cad_kernel"))


def _reqs():
    return {"functional": [], "environmental_thermal": [], "structural": [],
            "manufacturing_cost": []}


def _wheel_arch_recipe():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    return {
        "features": [
            recipe_lookup({
                "feature_id": "wheel_arches",
                "part_name": "wheel arches",
                "shape_description": "curved wheel arch openings cut into the body sides",
                "geometry_terms": ["wheel", "arch", "curved", "opening", "cut"],
                "must_be_curved_or_contoured": True,
                "operation": "cut",
            })
        ]
    }


def _base_plan(custom_params=None):
    params = {
        "shape_description": "curved wheel arch openings cut into the body sides",
        "cadquery_operations": [
            "Workplane.workplane",
            "Workplane.threePointArc",
            "Workplane.cutThruAll",
        ],
        "code_sketch": (
            "result = cq.Workplane('XY').moveTo(-10, 0)"
            ".threePointArc((0, 10), (10, 0)).close().extrude(10)"
        ),
        "declared_dimensions": {"width": 20, "length": 10, "height": 10},
    }
    params.update(custom_params or {})
    return {
        "title": "KB grounded hatchback feature",
        "assembly_kind": "single_solid",
        "overall_dimensions": {"width": 100, "length": 180, "height": 70},
        "engineering_requirements": _reqs(),
        "assumptions": ["default vehicle dimensions"],
        "clarifications": [],
        "_recipe_plan": _wheel_arch_recipe(),
        "primitives_sequence": [
            {
                "sequence_id": 1,
                "name": "wheel_arches",
                "primitive_type": "custom",
                "parameters": params,
                "operation": "cut",
                "part": "body",
                "rationale": "curved wheel arch cutouts require KB-backed arc/cut operations",
            }
        ],
    }


def test_prebuild_grounding_rejects_custom_without_recipe_evidence():
    from cadquery_kb_pack.recipe_bridge.grounding import review_plan_grounding

    result = review_plan_grounding(_base_plan(), _wheel_arch_recipe())

    assert result["passed"] is False
    assert result["ungrounded_custom_steps"][0]["sequence_id"] == 1
    assert "source_recipe_feature_id" in result["next_action"]


def test_prebuild_grounding_accepts_custom_with_recipe_and_kb_evidence():
    from cadquery_kb_pack.recipe_bridge.grounding import review_plan_grounding
    from schemas.geometry_plan import GeometryPlan

    plan = _base_plan({
        "source_recipe_feature_id": "wheel_arches",
        "kb_doc_ids": ["Workplane.threePointArc", "Workplane.cutThruAll"],
        "construction_pattern_id": "wheel_arches.arc_cut",
    })

    GeometryPlan(**plan)
    result = review_plan_grounding(plan, _wheel_arch_recipe())

    assert result["passed"] is True, result
    assert result["feature_evidence"][0]["feature_id"] == "wheel_arches"


def test_host_set_working_plan_blocks_ungrounded_recipe_plan(monkeypatch):
    from tools import host_mcp

    host_mcp._WORKING_PLAN = None
    monkeypatch.setenv("FORGECAD_KB_GROUNDING_REQUIRED", "1")
    monkeypatch.setenv("FORGECAD_RECIPE_PLAN", json.dumps(_wheel_arch_recipe()))

    out = host_mcp.set_working_plan(_base_plan())

    assert out["ok"] is False
    assert out["validation"]["valid"] is False
    assert out["validation"]["kb_grounding"]["passed"] is False
    assert "KB GROUNDING FAILED" in out["next_action"]


def test_geometry_kernel_blocks_ungrounded_plan_before_build(monkeypatch):
    import pytest

    pytest.importorskip("cadquery")
    import geometry_server as gs

    monkeypatch.delenv("FORGECAD_REQUIRE_CONTROLLER", raising=False)
    monkeypatch.setenv("FORGECAD_KB_GROUNDING_REQUIRED", "1")
    monkeypatch.setenv("FORGECAD_RECIPE_PLAN", json.dumps(_wheel_arch_recipe()))

    def fail_if_called(_plan):
        raise AssertionError("kernel.build_plan must not run before KB grounding passes")

    monkeypatch.setattr(gs.kernel, "build_plan", fail_if_called)

    out = gs._build_verify_render_impl(_base_plan(), render=False)

    assert out["stage"] == "kb_grounding"
    assert out["ok"] is False
    assert "KB GROUNDING FAILED" in out["next_action"]


def test_pending_repair_packet_must_be_addressed_by_next_patch():
    from tools import host_mcp

    host_mcp._WORKING_PLAN = None
    if hasattr(host_mcp, "_PENDING_REPAIR_PACKET"):
        host_mcp._PENDING_REPAIR_PACKET = []

    plan = _base_plan({
        "source_recipe_feature_id": "wheel_arches",
        "kb_doc_ids": ["Workplane.threePointArc", "Workplane.cutThruAll"],
    })
    host_mcp.set_working_plan(plan)
    decision = host_mcp.design_iteration(
        prompt="rounded hatchback with curved wheel arch openings",
        build_result={
            "verdict": "FAIL",
            "repair_packet": [
                {
                    "feature_id": "wheel_arches",
                    "repair_hint": "replace blocky arch cuts with KB-backed arc cut geometry",
                }
            ],
        },
    )
    assert decision["phase"] == "repair"

    ignored = host_mcp.patch_working_plan({"set": {"title": "renamed only"}})
    assert ignored["ok"] is False
    assert "REPAIR PACKET IGNORED" in ignored["next_action"]

    addressed = host_mcp.patch_working_plan({
        "replace_step": {
            "sequence_id": 1,
            "step": {
                **plan["primitives_sequence"][0],
                "rationale": "wheel_arches repair: stronger KB-backed curved arch cut geometry",
            },
        }
    })
    assert addressed["ok"] is True, addressed
