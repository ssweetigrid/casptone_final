import sys
import importlib
import importlib.util
import types
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cad_kernel"))


def _reqs():
    return {
        "functional": [],
        "environmental_thermal": [],
        "structural": [],
        "manufacturing_cost": [],
    }


def _import_geometry_server_for_unit(monkeypatch):
    sys.modules.pop("geometry_server", None)
    if importlib.util.find_spec("cadquery") is None:
        fake_kernel = types.ModuleType("kernel")
        fake_kernel.build_plan = lambda _plan: {"ok": False, "steps": [], "failed_step": None}
        fake_verify = types.ModuleType("verify")
        fake_verify.verify_solid = lambda *a, **k: {"verdict": "FAIL", "checks": []}
        fake_fidelity = types.ModuleType("fidelity")
        fake_fidelity.critique = lambda *a, **k: {"status": "unavailable"}
        fake_fidelity.spatial_critique = lambda *a, **k: ""
        monkeypatch.setitem(sys.modules, "kernel", fake_kernel)
        monkeypatch.setitem(sys.modules, "verify", fake_verify)
        monkeypatch.setitem(sys.modules, "fidelity", fake_fidelity)
    return importlib.import_module("geometry_server")


def test_work_order_exposes_generic_executable_operator_for_arch_cutouts():
    from cadquery_kb_pack.recipe_bridge.compiler import compile_recipe_work_order

    work = compile_recipe_work_order(
        "Design a rounded body with curved wheel arch openings cut into both side walls."
    )

    arch = next(f for f in work["features"] if f["feature_id"] == "wheel_arches")
    operator_ids = {op["operator_id"] for op in arch["executable_operators"]}

    assert "cut_profile_through_body" in operator_ids
    cut = next(op for op in arch["executable_operators"] if op["operator_id"] == "cut_profile_through_body")
    assert cut["emits_operation"] == "cut"
    assert cut["target_required"] is True
    assert "target_body" in cut["required_bindings"]
    assert "wheel" not in cut["operator_id"]


def test_feature_graph_compiler_emits_host_owned_cut_step_not_joined_freeform():
    from cadquery_kb_pack.recipe_bridge.capabilities import compile_feature_graph

    graph = {
        "title": "generic arched cutout",
        "overall_dimensions": {"width": 80, "length": 120, "height": 50},
        "features": [
            {
                "feature_id": "main_body",
                "operator_id": "extrude_box",
                "parameters": {"length": 120, "width": 80, "height": 50},
            },
            {
                "feature_id": "arched_opening",
                "operator_id": "cut_profile_through_body",
                "target": "main_body",
                "parameters": {
                    "width": 30,
                    "height": 24,
                    "depth": 90,
                    "count": 2,
                    "spacing": [70, 0, 0],
                    "center": [-35, -40, 0],
                },
            },
        ],
    }

    plan = compile_feature_graph(graph)

    assert plan["assembly_kind"] == "single_solid"
    cut_step = plan["primitives_sequence"][1]
    assert cut_step["primitive_type"] == "custom"
    assert cut_step["operation"] == "cut"
    assert cut_step["parameters"]["source_recipe_feature_id"] == "arched_opening"
    assert cut_step["parameters"]["construction_pattern_id"] == "operator.cut_profile_through_body"
    assert "Workplane.threePointArc" in cut_step["parameters"]["cadquery_operations"]
    assert "result =" in cut_step["parameters"]["code_sketch"]
    assert "target" in cut_step["rationale"].lower()


def test_feature_graph_compiled_arch_cut_builds_with_real_kernel():
    import pytest

    pytest.importorskip("cadquery")
    from cad_kernel import kernel
    from cadquery_kb_pack.recipe_bridge.capabilities import compile_feature_graph

    plan = compile_feature_graph({
        "title": "buildable generic arch cut",
        "overall_dimensions": {"width": 80, "length": 120, "height": 50},
        "features": [
            {
                "feature_id": "main_body",
                "operator_id": "extrude_box",
                "parameters": {"length": 120, "width": 80, "height": 50},
            },
            {
                "feature_id": "arched_opening",
                "operator_id": "cut_profile_through_body",
                "target": "main_body",
                "parameters": {
                    "width": 30,
                    "height": 24,
                    "depth": 90,
                    "center": [-35, -40, -20],
                    "count": 2,
                    "spacing": [70, 0, 0],
                },
            },
        ],
    })

    result = kernel.build_plan(plan)

    assert result["ok"] is True, result


def test_compact_build_iteration_preserves_failed_step_error_and_operator_packet(monkeypatch):
    gs = _import_geometry_server_for_unit(monkeypatch)

    monkeypatch.delenv("FORGECAD_REQUIRE_CONTROLLER", raising=False)
    monkeypatch.setattr(gs, "_validate_plan_schema", lambda plan: [])
    monkeypatch.setattr(gs, "_apply_kb_grounding_gate", lambda plan, out: True)

    def fake_build_plan(_plan):
        return {
            "ok": False,
            "steps": [
                {"sequence_id": 7, "name": "arched_opening", "primitive_type": "custom", "ok": False,
                 "error": "RuntimeError: custom code_sketch failed: GC_MakeArcOfCircle::Value() - no result"}
            ],
            "failed_step": 7,
            "error": "RuntimeError: custom code_sketch failed: GC_MakeArcOfCircle::Value() - no result",
        }

    monkeypatch.setattr(gs.kernel, "build_plan", fake_build_plan)
    plan = {
        "title": "diagnostic plan",
        "overall_dimensions": {"width": 80, "length": 120, "height": 50},
        "assembly_kind": "single_solid",
        "engineering_requirements": _reqs(),
        "assumptions": [],
        "clarifications": [],
        "primitives_sequence": [
            {
                "sequence_id": 7,
                "name": "arched_opening",
                "primitive_type": "custom",
                "operation": "cut",
                "parameters": {
                    "shape_description": "arched profile cutter",
                    "cadquery_operations": ["Workplane.threePointArc"],
                    "code_sketch": "result = cq.Workplane('XY').threePointArc((0, 1), (1, 0))",
                    "source_recipe_feature_id": "arched_opening",
                    "construction_pattern_id": "operator.cut_profile_through_body",
                },
                "rationale": "host generated operator cutter targets the body",
            }
        ],
    }

    out = gs._build_iteration_impl(plan)

    assert out["stage"] == "build"
    assert out["failed_step"] == 7
    assert "GC_MakeArcOfCircle" in out["error"]
    assert out["failed_step_info"]["name"] == "arched_opening"
    assert out["failed_step_info"]["construction_pattern_id"] == "operator.cut_profile_through_body"
    assert out["operator_repair_packet"][0]["operator_id"] == "cut_profile_through_body"
    assert "alternate_operator_ids" in out["operator_repair_packet"][0]


def test_design_iteration_routes_build_failures_to_operator_repair_packet():
    from tools import host_mcp

    host_mcp._WORKING_PLAN = None
    if hasattr(host_mcp, "_PENDING_REPAIR_PACKET"):
        host_mcp._PENDING_REPAIR_PACKET = []

    out = host_mcp.design_iteration(
        prompt="rounded enclosure with arched ventilation cutouts",
        build_result={
            "stage": "build",
            "failed_step": 2,
            "error": "RuntimeError: custom code_sketch failed: GC_MakeArcOfCircle::Value() - no result",
            "failed_step_info": {
                "name": "arched_vents",
                "primitive_type": "custom",
                "operation": "cut",
                "source_recipe_feature_id": "arched_vents",
                "construction_pattern_id": "operator.cut_profile_through_body",
            },
        },
    )

    assert out["phase"] == "repair"
    assert out["required_next_tool"] == "patch_working_plan"
    assert out["strategy_change_required"] is True
    assert out["repair_packet"][0]["operator_id"] == "cut_profile_through_body"
    assert out["repair_packet"][0]["feature_id"] == "arched_vents"
