import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cad_kernel"))


def _recipe(*features):
    return {"source": "recipe_bridge", "features": list(features)}


def _feature(feature_id, terms=None, required_ops=None, acceptable=None, requires_custom=False):
    return {
        "feature_id": feature_id,
        "part_name": feature_id.replace("_", " "),
        "normalized_terms": terms or [feature_id],
        "recommended_strategy": "custom" if requires_custom else "primitive",
        "coverage_requirements": {
            "feature_id": feature_id,
            "part_name": feature_id.replace("_", " "),
            "semantic_terms": terms or [feature_id],
            "operation": "",
            "repeat_count": None,
            "acceptable_primitives": acceptable or [],
            "required_ops": required_ops or [],
            "must_be_curved_or_contoured": False,
            "requires_custom": requires_custom,
        },
        "primitive_candidates": [],
        "cadquery_ops": [{"op_id": op, "signature": "", "summary": "", "examples": []}
                          for op in (required_ops or [])],
    }


def _custom_step(seq, feature_id, *, part="main_body", pattern=None, ops=None):
    return {
        "sequence_id": seq,
        "name": feature_id,
        "primitive_type": "custom",
        "parameters": {
            "shape_description": feature_id,
            "cadquery_operations": ops or ["Workplane.extrude"],
            "code_sketch": "result = cq.Workplane('XY').box(10, 10, 10)",
            "declared_dimensions": {"length": 10, "width": 10, "height": 10},
            "source_recipe_feature_id": feature_id,
            "kb_doc_ids": ops or ["Workplane.extrude"],
            "construction_pattern_id": pattern or f"{feature_id}.primitive",
        },
        "operation": "join",
        "part": part,
        "rationale": f"recipe feature {feature_id}",
    }


def _mini_reference_brief():
    return """
REFERENCE FORM BRIEF:
* Main Body: GEOMETRY: free-form compact two-box car body. PROPORTIONS: about 300mm
  long desktop display model with short overhangs. POSITION: central chassis.
  CONNECTS: foundation for wheels, grille, headlights, windshield, and cabin.
* Front Grille: GEOMETRY: extruded hexagonal frame. PROPORTIONS: spans about 70%
  of front fascia. POSITION: centered on front face. CONNECTS: inset into body.
* Headlights: GEOMETRY: round circular lamps with rings. PROPORTIONS: two large
  iconic circles. POSITION: symmetrically mounted on front fenders. CONNECTS: flush
  with main body.
* Wheels: GEOMETRY: four round tires with rims. PROPORTIONS: equal sized.
  POSITION: front-left, front-right, rear-left, rear-right. CONNECTS: inside wheel arches.
* Wheel Arches: GEOMETRY: curved cutouts around all four wheels. POSITION: side fenders.
* Windshield/A-Pillar: GEOMETRY: raked glass and frame. POSITION: above cowl.
* Interior: GEOMETRY: seats, dashboard, open cabin. POSITION: passenger compartment.
* Folded Roof: GEOMETRY: folded convertible fabric stack. POSITION: behind cabin.
"""


def _valid_box_plan(title="patch target"):
    return {
        "title": title,
        "assembly_kind": "single_solid",
        "overall_dimensions": {"width": 40, "length": 40, "height": 20},
        "engineering_requirements": {
            "functional": [], "environmental_thermal": [], "structural": [], "manufacturing_cost": [],
        },
        "assumptions": [],
        "clarifications": [],
        "primitives_sequence": [
            {"sequence_id": 1, "name": "body", "primitive_type": "box",
             "parameters": {"length": 40, "width": 40, "height": 20},
             "operation": "new", "rationale": "simple body for patch validation"},
        ],
    }


def test_vehicle_seed_uses_reference_layout_scale_and_counts(monkeypatch):
    from tools import host_mcp

    monkeypatch.delenv("FORGECAD_RECIPE_PLAN", raising=False)
    monkeypatch.delenv("FORGECAD_KB_GROUNDING_REQUIRED", raising=False)
    host_mcp._WORKING_PLAN = None
    host_mcp._ACTIVE_RECIPE_PLAN = None
    host_mcp._PENDING_REPAIR_PACKET = []

    out = host_mcp.design_iteration(
        prompt="design a mini cooper cars, make sure the specific details make it different",
        form_brief=_mini_reference_brief(),
    )

    plan = out["working_plan"]["plan"]
    steps = plan["primitives_sequence"]
    names = [s.get("name", "") for s in steps]
    assert plan["assembly_kind"] == "assembly", plan
    assert 280 <= plan["overall_dimensions"]["length"] <= 320, plan["overall_dimensions"]
    assert out["compiled_initial_plan"]["feature_graph"].get("archetype") == "wheeled_vehicle"

    wheel_steps = [s for s in steps if s.get("name", "").startswith("wheels_")]
    headlight_steps = [s for s in steps if s.get("name", "").startswith("headlights_")]
    assert len(wheel_steps) == 4, names
    assert len(headlight_steps) == 2, names
    assert any("grille" in name for name in names), names
    assert any("windshield" in name for name in names), names
    assert any("interior" in name for name in names), names
    assert any("folded_roof" in name for name in names), names


def test_vehicle_seed_allows_host_archetype_helpers_outside_recipe(monkeypatch):
    from tools import host_mcp

    monkeypatch.delenv("FORGECAD_RECIPE_PLAN", raising=False)
    monkeypatch.delenv("FORGECAD_KB_GROUNDING_REQUIRED", raising=False)
    host_mcp._WORKING_PLAN = None
    host_mcp._ACTIVE_RECIPE_PLAN = None
    host_mcp._PENDING_REPAIR_PACKET = []

    out = host_mcp.design_iteration(
        prompt="design a mini cooper cars, make sure details make it different",
        form_brief=(
            "REFERENCE FORM BRIEF\n"
            "GEOMETRY: mini cooper compact car with rounded body, four wheels, "
            "headlights, grille, windshield, interior, folded roof\n"
            "POSITION: side-visible four wheel vehicle layout\n"
            "Scale: 30 cm"
        ),
    )

    validation = out["working_plan"]["validation"]
    assert out["phase"] == "build", out
    assert validation["kb_grounding"]["passed"] is True, validation
    assert any(
        step.get("primitive_type") == "custom"
        and str((step.get("parameters") or {}).get("construction_pattern_id") or "").startswith("operator.")
        for step in out["working_plan"]["plan"]["primitives_sequence"]
    )


def test_design_iteration_applies_vehicle_visual_repair_by_recompiling_graph(monkeypatch):
    from tools import host_mcp

    monkeypatch.delenv("FORGECAD_RECIPE_PLAN", raising=False)
    monkeypatch.delenv("FORGECAD_KB_GROUNDING_REQUIRED", raising=False)
    host_mcp._WORKING_PLAN = None
    host_mcp._ACTIVE_RECIPE_PLAN = None
    host_mcp._PENDING_REPAIR_PACKET = []

    host_mcp.design_iteration(
        prompt="design a mini cooper convertible car",
        form_brief=_mini_reference_brief(),
    )
    repaired = host_mcp.design_iteration(
        prompt="design a mini cooper convertible car",
        form_brief=_mini_reference_brief(),
        build_result={
            "verdict": "FAIL",
            "visual_judge": {
                "status": "reject",
                "missing_major_features": ["wheels missing", "front fascia missing", "windshield missing"],
                "repair_actions": ["add four wheels", "add grille and paired headlights", "add windshield"],
            },
        },
    )

    assert repaired["phase"] == "build", repaired
    assert repaired["required_next_tool"] == "geometry_kernel.build_iteration", repaired
    names = [s.get("name", "") for s in repaired["working_plan"]["plan"]["primitives_sequence"]]
    assert sum(1 for name in names if name.startswith("wheels_")) == 4, names
    assert sum(1 for name in names if name.startswith("headlights_")) == 2, names


def test_patch_working_plan_rejects_unknown_or_noop_patches(monkeypatch):
    from tools import host_mcp

    monkeypatch.delenv("FORGECAD_RECIPE_PLAN", raising=False)
    monkeypatch.delenv("FORGECAD_KB_GROUNDING_REQUIRED", raising=False)
    host_mcp._WORKING_PLAN = None
    host_mcp._ACTIVE_RECIPE_PLAN = None
    host_mcp._PENDING_REPAIR_PACKET = []
    seeded = host_mcp.set_working_plan(_valid_box_plan(), reset=True)
    assert seeded["ok"] is True, seeded

    unknown = host_mcp.patch_working_plan({"primitives_sequence": []})
    assert unknown["ok"] is False
    assert "unsupported" in unknown["error"].lower()

    noop = host_mcp.patch_working_plan({"set": {"title": "patch target"}})
    assert noop["ok"] is False
    assert "no-op" in noop["error"].lower()


def test_grounding_does_not_match_declared_custom_step_to_other_part_feature():
    from cadquery_kb_pack.recipe_bridge.grounding import review_plan_grounding

    recipe = _recipe(
        _feature("main_body", terms=["main", "body"], acceptable=["lofted_sections"]),
        _feature("front_grille", terms=["front", "grille"], required_ops=["Plane.front"], requires_custom=True),
    )
    plan = {
        "primitives_sequence": [
            _custom_step(
                1,
                "front_grille",
                part="main_body",
                pattern="operator.extrude_profile",
                ops=["Workplane.polyline", "Workplane.extrude"],
            )
        ]
    }

    review = review_plan_grounding(plan, recipe)

    messages = " ".join(i["message"] for i in review["ungrounded_custom_steps"])
    assert "does not match recipe feature 'main_body'" not in messages
    assert {m["feature_id"] for m in review["missing_features"]} == {"main_body"}
    assert {e["feature_id"] for e in review["feature_evidence"]} == {"front_grille"}


def test_host_operator_pattern_counts_as_grounded_even_when_raw_kb_ops_are_noisy():
    from cadquery_kb_pack.recipe_bridge.grounding import review_plan_grounding

    recipe = _recipe(
        _feature("front_grille", terms=["front", "grille"], required_ops=["Plane.front"], requires_custom=True)
    )
    plan = {"primitives_sequence": [
        _custom_step(
            1,
            "front_grille",
            pattern="operator.extrude_profile",
            ops=["Workplane.polyline", "Workplane.extrude"],
        )
    ]}

    review = review_plan_grounding(plan, recipe)

    assert review["passed"] is True, review


def test_design_iteration_reuses_active_env_recipe_instead_of_recompiling_divergent_work_order(monkeypatch):
    from tools import host_mcp

    active = _recipe(_feature("active_body", terms=["active", "body"], acceptable=["box"]))
    monkeypatch.setenv("FORGECAD_RECIPE_PLAN", json.dumps(active))
    monkeypatch.setenv("FORGECAD_KB_GROUNDING_REQUIRED", "1")
    host_mcp._ACTIVE_RECIPE_PLAN = None

    out = host_mcp.design_iteration(
        prompt="a car with grille headlights wheels and arches",
        form_brief="Main Body: free-form car body. Wheels: cylinders.",
    )

    feature_ids = {f["feature_id"] for f in out["work_order"]["features"]}
    assert feature_ids == {"active_body"}
    assert out["work_order"]["recipe_plan"]["features"][0]["feature_id"] == "active_body"


def test_invalid_grounded_plan_does_not_receive_build_ticket(monkeypatch):
    from cad_kernel.attestation import SECRET_ENV_VAR
    from tools import host_mcp

    active = _recipe(_feature("main_body", terms=["main", "body"], acceptable=["box"]))
    monkeypatch.setenv("FORGECAD_RECIPE_PLAN", json.dumps(active))
    monkeypatch.setenv("FORGECAD_KB_GROUNDING_REQUIRED", "1")
    monkeypatch.setenv(SECRET_ENV_VAR, "test-secret")

    out = host_mcp.set_working_plan({"primitives_sequence": []})

    assert out["ok"] is False
    assert out.get("build_args") in ({}, None)
    assert "controller_ticket" not in (out.get("build_args") or {})


def test_stale_tool_aliases_route_to_current_host_tools():
    from tools import host_mcp

    host_mcp._WORKING_PLAN = None
    host_mcp._ACTIVE_RECIPE_PLAN = None
    host_mcp._PENDING_REPAIR_PACKET = []

    loop = host_mcp.orchestrator_loop(intent="simple block", brief="")
    assert loop["phase"] == "build"
    assert loop["required_next_tool"] == "geometry_kernel.build_iteration"

    graph_plan = host_mcp.compile_operator_graph({
        "features": [
            {"feature_id": "base", "operator_id": "extrude_box",
             "parameters": {"length": 10, "width": 10, "height": 10}}
        ]
    })
    assert graph_plan["primitives_sequence"][0]["primitive_type"] == "box"

    kb = host_mcp.search_cad_kb("extrude a profile")
    assert kb


def test_recipe_extractor_does_not_treat_percentages_as_feature_counts():
    from cadquery_kb_pack.recipe_bridge.dummy_rlm import dummy_extract_geometry_intents

    intents = dummy_extract_geometry_intents(
        "Headlights: round lamps at the front. Grille spans ~70% width between headlights."
    )

    headlights = [i for i in intents if i["feature_id"] == "headlights"]
    assert headlights, intents
    assert all(i.get("repeat_count") != 70 for i in headlights), intents


def test_design_iteration_sets_compiled_seed_as_working_plan(monkeypatch):
    from cad_kernel.attestation import SECRET_ENV_VAR
    from tools import host_mcp

    active = _recipe(_feature("main_body", terms=["main", "body"], acceptable=["box"]))
    monkeypatch.setenv("FORGECAD_RECIPE_PLAN", json.dumps(active))
    monkeypatch.setenv("FORGECAD_KB_GROUNDING_REQUIRED", "1")
    monkeypatch.setenv(SECRET_ENV_VAR, "test-secret")
    host_mcp._WORKING_PLAN = None
    host_mcp._ACTIVE_RECIPE_PLAN = None
    host_mcp._PENDING_REPAIR_PACKET = []

    out = host_mcp.design_iteration(prompt="simple block main body", form_brief="")

    assert out["phase"] == "build", out
    assert out["required_next_tool"] == "geometry_kernel.build_iteration", out
    assert out["compiled_initial_plan"]["plan"] == out["working_plan"]["plan"], out
    assert out["working_plan"]["ok"] is True, out
    assert out["build_args"].get("controller_ticket"), out


def test_set_working_plan_rejects_full_rewrite_after_host_seed(monkeypatch):
    from tools import host_mcp

    active = _recipe(_feature("main_body", terms=["main", "body"], acceptable=["box"]))
    monkeypatch.setenv("FORGECAD_RECIPE_PLAN", json.dumps(active))
    monkeypatch.setenv("FORGECAD_KB_GROUNDING_REQUIRED", "1")
    host_mcp._WORKING_PLAN = None
    host_mcp._ACTIVE_RECIPE_PLAN = None
    host_mcp._PENDING_REPAIR_PACKET = []

    seeded = host_mcp.design_iteration(prompt="simple block main body")
    assert seeded["working_plan"]["ok"] is True, seeded

    rewritten = host_mcp.set_working_plan({
        "title": "agent rewrite",
        "assembly_kind": "single_solid",
        "overall_dimensions": {"width": 10, "length": 10, "height": 10},
        "engineering_requirements": {
            "functional": [], "environmental_thermal": [], "structural": [], "manufacturing_cost": [],
        },
        "assumptions": [],
        "clarifications": [],
        "primitives_sequence": [
            {"sequence_id": 1, "name": "loose", "primitive_type": "box",
             "parameters": {"length": 10, "width": 10, "height": 10},
             "operation": "new", "rationale": "agent attempted a full rewrite"},
        ],
    })

    assert rewritten["ok"] is False
    assert "patch_working_plan" in rewritten["next_action"]


def test_patch_feature_recompiles_operator_for_named_recipe_feature(monkeypatch):
    from tools import host_mcp

    recipe = _recipe(_feature("headlights", terms=["headlights"], acceptable=["cylinder"]))
    monkeypatch.setenv("FORGECAD_RECIPE_PLAN", json.dumps(recipe))
    monkeypatch.setenv("FORGECAD_KB_GROUNDING_REQUIRED", "1")
    host_mcp._WORKING_PLAN = None
    host_mcp._ACTIVE_RECIPE_PLAN = None
    host_mcp._PENDING_REPAIR_PACKET = []

    seeded = host_mcp.design_iteration(prompt="two round headlights")
    assert seeded["working_plan"]["ok"] is True, seeded

    patched = host_mcp.patch_feature(
        feature_id="headlights",
        operator_id="place_repeated_cylinders",
        parameters={"radius": 4, "depth": 2, "count": 2,
                    "positions": [[-8, 0, 0], [8, 0, 0]]},
    )

    assert patched["ok"] is True, patched
    steps = patched["plan"]["primitives_sequence"]
    headlight_steps = [s for s in steps if s.get("name", "").startswith("headlights")]
    assert len(headlight_steps) == 2, steps
    assert all(s["primitive_type"] == "cylinder" for s in headlight_steps), headlight_steps
    assert patched["validation"]["kb_grounding"]["passed"] is True, patched


def test_visual_hard_gate_banks_sound_rejected_candidate_without_token(monkeypatch):
    import sys
    import types

    fake_cadquery = types.ModuleType("cadquery")
    fake_cadquery.exporters = types.SimpleNamespace(export=lambda *a, **k: None)
    fake_cadquery.Compound = types.SimpleNamespace(makeCompound=lambda shapes: shapes)
    fake_meshlib = types.ModuleType("meshlib")
    fake_mrmeshpy = types.ModuleType("meshlib.mrmeshpy")
    fake_mrmeshpy.MeshPart = object
    monkeypatch.setitem(sys.modules, "cadquery", fake_cadquery)
    monkeypatch.setitem(sys.modules, "meshlib", fake_meshlib)
    monkeypatch.setitem(sys.modules, "meshlib.mrmeshpy", fake_mrmeshpy)

    from cad_kernel import geometry_server
    from cad_kernel.attestation import TOKEN_FIELD

    plan = {
        "title": "reviewable candidate",
        "assembly_kind": "single_solid",
        "overall_dimensions": {"width": 40, "length": 40, "height": 20},
        "engineering_requirements": {
            "functional": [], "environmental_thermal": [], "structural": [], "manufacturing_cost": [],
        },
        "assumptions": [],
        "clarifications": [],
        "primitives_sequence": [
            {"sequence_id": 1, "name": "body", "primitive_type": "box",
             "parameters": {"length": 40, "width": 40, "height": 20},
             "operation": "new", "rationale": "simple body"},
        ],
    }
    calls = []

    monkeypatch.setenv("FORGECAD_VISUAL_HARD_GATE", "1")
    monkeypatch.setattr(geometry_server, "_validate_plan_schema", lambda p: [])
    monkeypatch.setattr(geometry_server.kernel, "build_plan", lambda p: {
        "ok": True, "solid": object(), "steps": [], "meta": {"parts": ["body"]},
    })
    monkeypatch.setattr(geometry_server.verify_mod, "verify_solid", lambda *a, **k: {
        "verdict": "PASS", "checks": [{"name": "watertight", "passed": True}],
        "measured_bbox": [40, 40, 20],
    })
    monkeypatch.setitem(sys.modules, "render", types.SimpleNamespace(
        render_solid=lambda solid, path: path
    ))
    monkeypatch.setattr(geometry_server.fidelity_mod, "critique", lambda *a, **k: {
        "status": "reject",
        "missing_major_features": ["front grille"],
        "notes": "blocky placeholder",
    })
    monkeypatch.setattr(geometry_server, "_store_iteration_artifact", lambda *a, **k: None)
    monkeypatch.setattr(geometry_server, "_update_best", lambda *args, **kwargs: calls.append((args, kwargs)))
    geometry_server._LEDGER["total_attempts"] = 0
    geometry_server._LEDGER["plan_attempts"] = {}
    geometry_server._LEDGER["check_streak"] = {}

    out = geometry_server._build_verify_render_impl(plan)

    assert out["verdict"] == "FAIL", out
    assert TOKEN_FIELD not in out, out
    assert calls, "sound visual-rejected candidate should be banked for reviewable promotion"
    args, kwargs = calls[-1]
    assert args[3] == "needs_review"
    assert args[5] is False
