"""
Recipe bridge regression tests.

These tests deliberately exercise the bridge at the behavior level:
- the whole CadQuery KB is transformed into operation cards;
- recipe lookup is primitive-first;
- contour/custom requirements are general feature intents, not object hardcoding;
- coverage rejects blocky placeholders when a recipe required contour geometry.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cadquery_kb_pack" / "tools"))


def test_operation_cards_cover_whole_kb():
    from cadquery_kb_pack.recipe_bridge.operation_cards import build_operation_cards

    cards = build_operation_cards(ROOT / "cadquery_kb_pack" / "knowledge" / "cadquery_kb.json")

    assert len(cards) == 523
    assert "Workplane.loft" in cards
    assert "Workplane.fillet" in cards
    assert "loft" in cards["Workplane.loft"].capabilities
    assert "fillet" in cards["Workplane.fillet"].capabilities
    assert cards["Workplane.loft"].examples


def test_recipe_lookup_prefers_primitives_for_simple_features():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    out = recipe_lookup({
        "feature_id": "base_plate",
        "part_name": "base plate",
        "shape_description": "simple rectangular mounting plate with rounded edges and holes",
        "geometry_terms": ["rectangular", "plate", "rounded", "hole"],
    })

    assert out["recommended_strategy"] in {"primitive", "hybrid"}
    assert out["primitive_candidates"], out
    assert out["primitive_candidates"][0]["primitive_type"] in {"box", "filleted_box", "counterbore_hole_block"}
    assert out["requires_custom"] is False


def test_recipe_lookup_promotes_contour_primitives_before_custom():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    out = recipe_lookup({
        "feature_id": "contoured_panel",
        "part_name": "support panel",
        "shape_description": "dished tapered contoured panel, not a flat block",
        "geometry_terms": ["dished", "tapered", "contoured", "smooth"],
        "must_be_curved_or_contoured": True,
    })

    assert out["recommended_strategy"] == "contour_primitive"
    assert out["primitive_candidates"][0]["primitive_type"] in {"lofted_sections", "lofted_box"}
    assert out["requires_custom"] is False
    assert any(op["op_id"] == "Workplane.loft" for op in out["cadquery_ops"])


def test_recipe_lookup_uses_kb_for_general_custom_when_needed():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    out = recipe_lookup({
        "feature_id": "arched_cutout",
        "part_name": "side wall",
        "shape_description": "arched wheel opening cut through a curved side wall",
        "geometry_terms": ["arched", "cut", "opening", "curve", "profile"],
        "must_be_curved_or_contoured": True,
        "operation": "cut",
    })

    assert out["recommended_strategy"] in {"custom", "hybrid"}
    assert out["requires_custom"] is True
    ids = {op["op_id"] for op in out["cadquery_ops"]}
    assert ids & {"Workplane.threePointArc", "Workplane.spline", "Workplane.cutBlind", "Workplane.cutThruAll"}


def test_recipe_plan_builds_feature_contract_from_geometric_language():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_plan

    prompt = (
        "Create a compact rounded hatchback vehicle with a tapered smooth body shell, "
        "distinct roof cabin, rectangular side windows, round headlights, recessed front grille, "
        "four circular wheels, and curved wheel arch openings cut into the sides."
    )

    out = recipe_plan(prompt)
    feature_ids = {f["feature_id"] for f in out["features"]}

    assert len(feature_ids) >= 6, out
    for required in ("body_shell", "roof_cabin", "window_openings", "headlights",
                     "front_grille", "wheels", "wheel_arches"):
        assert required in feature_ids
    arch = next(f for f in out["features"] if f["feature_id"] == "wheel_arches")
    assert arch["coverage_requirements"]["requires_custom"] is True
    assert arch["coverage_requirements"]["must_be_curved_or_contoured"] is True


def test_recipe_plan_filters_reference_instruction_noise():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_plan

    prompt = (
        "A detailed 1960s Mini Cooper with body chassis, four wheels, headlights, "
        "front grille, and windows."
    )
    form_brief = (
        "Main Body: a single continuous shell. All other parts attach to or are cut from this "
        "base solid. Roof Panel: sits atop the body creating the floating roof look. Wheels x4: "
        "position each wheel centrally within its respective wheel arch. Headlights x2: position "
        "them symmetrically on the front fenders, recessed into dedicated cutouts. Front Grille: "
        "below hood line. Windows: create by projecting outlines onto body."
    )

    out = recipe_plan(prompt, form_brief=form_brief)
    feature_ids = {f["feature_id"] for f in out["features"]}

    assert {"wheels", "headlights", "front_grille", "window_openings", "wheel_arches"} <= feature_ids
    polluted = {
        "attach_base_solid_cut",
        "recessed_dedicated_cutout_cut",
        "below_hood_line_cut",
        "them_symmetrically_fender",
        "outline_onto_body",
        "single_continuou_shell",
        "floating_roof_look",
    }
    assert not (feature_ids & polluted), feature_ids


def test_recipe_plan_normalizes_reference_geometry_descriptors_to_requested_parts():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_plan

    prompt = (
        "A highly detailed classic 1960s Mini Cooper with body chassis, four wheels, "
        "headlights, front grille, and windows."
    )
    form_brief = (
        "Main Body Shell: GEOMETRY: Free-form surface, created by lofting or sweeping multiple "
        "profile curves. Wheels (x4): Cylinder for the tire. Front Grille: GEOMETRY: Extruded "
        "hexagonal frame with an inset mesh pattern. Headlights (x2): Extruded ovals with an "
        "inset circular light element. Windscreen: GEOMETRY: A single, curved surface, likely a "
        "sweep or loft. SPATIAL: Mounted at the front of the passenger cabin."
    )

    out = recipe_plan(prompt, form_brief=form_brief)
    feature_ids = {f["feature_id"] for f in out["features"]}

    assert {"body_chassis", "wheels", "headlights", "front_grille", "window_openings"} <= feature_ids
    assert "extruded_hexagonal_frame" not in feature_ids, feature_ids
    assert "mounted_passenger_cabin" not in feature_ids, feature_ids


def test_compile_recipe_work_order_surfaces_required_build_actions():
    from cadquery_kb_pack.recipe_bridge.compiler import compile_recipe_work_order

    prompt = (
        "Create a rounded hatchback vehicle with four circular wheels, curved wheel arch openings, "
        "large round headlights, front grille, and side windows."
    )

    out = compile_recipe_work_order(prompt)

    assert out["source"] == "recipe_bridge"
    assert out["required_next_tool"] == "set_working_plan"
    feature_ids = {f["feature_id"] for f in out["features"]}
    assert {"wheels", "wheel_arches", "headlights", "front_grille", "window_openings"} <= feature_ids
    wheel_arch = next(f for f in out["features"] if f["feature_id"] == "wheel_arches")
    assert wheel_arch["fallback_ops"], wheel_arch
    assert wheel_arch["operation_cards"], wheel_arch
    wheels = next(f for f in out["features"] if f["feature_id"] == "wheels")
    assert wheels["required_count"] == 4


def test_compile_recipe_work_order_is_compact_for_reference_brief():
    from cadquery_kb_pack.recipe_bridge.compiler import compile_recipe_work_order

    prompt = (
        "A highly detailed classic 1960s Mini Cooper with body chassis, four wheels, "
        "headlights, front grille, and windows."
    )
    form_brief = (
        "Main Body Shell: GEOMETRY: Free-form surface, created by lofting or sweeping multiple "
        "profile curves. Wheels (x4): Cylinder for the tire; rim is a complex revolved solid "
        "with a patterned cut for the spokes. Front Grille: GEOMETRY: Extruded hexagonal frame "
        "with an inset mesh pattern. Headlights (x2): Extruded ovals with an inset circular "
        "light element. Windscreen: GEOMETRY: A single, curved surface, likely a sweep or loft. "
        "SPATIAL: Mounted at the front of the passenger cabin."
    )

    out = compile_recipe_work_order(prompt, form_brief=form_brief)
    feature_ids = {f["feature_id"] for f in out["features"]}

    assert len(out["features"]) <= 6, out
    assert "extruded_hexagonal_frame" not in feature_ids
    assert "mounted_passenger_cabin" not in feature_ids
    assert len(str(out)) < 15000


def test_visual_repair_feedback_routes_to_recipe_features_and_requires_strategy_change():
    from cadquery_kb_pack.recipe_bridge.compiler import compile_recipe_work_order, repair_from_visual_feedback

    work = compile_recipe_work_order(
        "Create a rounded hatchback vehicle with four circular wheels, curved wheel arch openings, "
        "large round headlights, front grille, and side windows."
    )
    visual = {
        "status": "reject",
        "repair_actions": [
            "wheels: Basic thin cylinders without proper wheel wells -> add rim details and integrate into flared arches",
            "body_chassis: Shape is blocky -> use lofted sections for a curved hood and rounded roofline",
        ],
    }

    out = repair_from_visual_feedback(work["recipe_plan"], visual)

    repair_ids = {r["feature_id"] for r in out["repair_packet"]}
    assert {"wheels", "wheel_arches"} <= repair_ids
    assert "body" in " ".join(repair_ids)
    arches = next(r for r in out["repair_packet"] if r["feature_id"] == "wheel_arches")
    assert arches["operation_cards"], arches
    assert out["required_next_tool"] == "patch_working_plan"
    assert out["strategy_change_required"] is False

    repeated = repair_from_visual_feedback(work["recipe_plan"], visual, previous_defects=visual["repair_actions"])
    assert repeated["strategy_change_required"] is True
    assert repeated["required_next_tool"] in {"compile_recipe_work_order", "cadquery_freeform_helper"}


def test_recipe_plan_remains_general_for_non_vehicle_prompt():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_plan

    prompt = (
        "Design a tabletop lamp with a circular base, thin vertical stem, curved swept handle, "
        "hollow tapered shade, and small repeated ventilation slots cut around the shade."
    )

    out = recipe_plan(prompt)
    feature_ids = {f["feature_id"] for f in out["features"]}

    assert len(feature_ids) >= 4, out
    assert {"circular_base", "stem", "curved_handle", "hollow_shade"} <= feature_ids


def test_coverage_enforces_repeat_count_for_visible_features():
    from cadquery_kb_pack.recipe_bridge.coverage import review_plan_coverage
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    recipe = {
        "features": [
            recipe_lookup({
                "feature_id": "wheels",
                "part_name": "wheels",
                "shape_description": "four circular wheels",
                "geometry_terms": ["four", "circular", "wheels"],
                "repeat_count": 4,
            })
        ]
    }
    plan = {
        "primitives_sequence": [
            {"sequence_id": 1, "name": "wheels", "primitive_type": "cylinder",
             "parameters": {"radius": 20, "height": 8}, "operation": "new",
             "part": "wheel_fr", "rationale": "one wheel"}
        ]
    }

    result = review_plan_coverage(plan, recipe)

    assert result["passed"] is False
    assert result["missing_features"][0]["required_count"] == 4


def test_coverage_rejects_custom_declared_ops_without_feature_evidence():
    from cadquery_kb_pack.recipe_bridge.coverage import review_plan_coverage
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    recipe = {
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
    plan = {
        "primitives_sequence": [
            {"sequence_id": 13, "name": "wheel_arches", "primitive_type": "custom",
             "parameters": {
                 "shape_description": "Wheel arches",
                 "cadquery_operations": ["Workplane.workplane", "Workplane.threePointArc",
                                         "Workplane.cutThruAll"],
                 "code_sketch": "result = cq.Workplane('XY').moveTo(-10, 0).threePointArc((0, 10), (10, 0)).close().extrude(10)",
                 "declared_dimensions": {"width": 20, "length": 10, "height": 10},
             },
             "operation": "cut", "part": "body", "rationale": "Wheel hub for wheel arches"}
        ]
    }

    result = review_plan_coverage(plan, recipe)

    assert result["passed"] is False
    assert "evidence" in result["next_action"].lower()


def test_coverage_accepts_custom_feature_with_build_trace_evidence():
    from cadquery_kb_pack.recipe_bridge.coverage import review_plan_coverage
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    recipe = {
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
    plan = {
        "primitives_sequence": [
            {"sequence_id": 13, "name": "wheel_arches", "primitive_type": "custom",
             "parameters": {
                 "shape_description": "Wheel arches",
                 "cadquery_operations": ["Workplane.workplane", "Workplane.threePointArc",
                                         "Workplane.cutThruAll"],
             },
             "operation": "cut", "part": "body", "rationale": "Curved wheel arches cut into body"}
        ]
    }
    build_trace = [
        {"sequence_id": 13, "bbox": {"dims": [80, 18, 35]}, "operation": "cut"}
    ]

    result = review_plan_coverage(plan, recipe, build_trace=build_trace)

    assert result["passed"] is True
    assert result["feature_evidence"][0]["matched_steps"] == [13]


def test_coverage_rejects_blocky_placeholder_for_contour_recipe():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup
    from cadquery_kb_pack.recipe_bridge.coverage import review_plan_coverage

    recipe = {
        "features": [
            recipe_lookup({
                "feature_id": "smooth_body_shell",
                "part_name": "body shell",
                "shape_description": "rounded tapered shell with smooth cross-section transitions",
                "geometry_terms": ["rounded", "tapered", "shell", "loft", "smooth"],
                "must_be_curved_or_contoured": True,
            })
        ]
    }
    blocky_plan = {
        "title": "placeholder",
        "assembly_kind": "assembly",
        "overall_dimensions": {"width": 100, "length": 200, "height": 80},
        "engineering_requirements": {"functional": [], "environmental_thermal": [], "structural": [], "manufacturing_cost": []},
        "assumptions": [],
        "clarifications": [],
        "primitives_sequence": [
            {"sequence_id": 1, "name": "body_shell", "primitive_type": "filleted_box",
             "parameters": {"length": 200, "width": 100, "height": 60, "fillet_val": 8},
             "operation": "new", "part": "body", "rationale": "body shell placeholder"}
        ],
    }

    result = review_plan_coverage(blocky_plan, recipe)

    assert result["passed"] is False
    assert result["missing_features"]
    assert "lofted_sections" in result["next_action"] or "loft" in result["next_action"]


def test_coverage_accepts_matching_contour_primitive():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup
    from cadquery_kb_pack.recipe_bridge.coverage import review_plan_coverage

    recipe = {
        "features": [
            recipe_lookup({
                "feature_id": "dished_panel",
                "part_name": "panel",
                "shape_description": "dished tapered contoured panel",
                "geometry_terms": ["dished", "tapered", "contoured", "loft"],
                "must_be_curved_or_contoured": True,
            })
        ]
    }
    plan = {
        "primitives_sequence": [
            {"sequence_id": 1, "name": "dished_panel", "primitive_type": "lofted_sections",
             "parameters": {"sections": [[0, -50, -30, 50, -30, 50, 30, -50, 30],
                                          [20, -40, -25, 40, -25, 40, 25, -40, 25]]},
             "operation": "new", "part": "panel", "rationale": "recipe feature dished_panel uses lofted sections"}
        ]
    }

    result = review_plan_coverage(plan, recipe)

    assert result["passed"] is True
    assert result["missing_features"] == []


class _FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def test_recipe_tools_and_aliases_register_on_mcp():
    from cadquery_kb_pack.tools.cadquery_kb_tools import register

    fake = _FakeMCP()
    register(fake, kb_path=str(ROOT / "cadquery_kb_pack" / "knowledge" / "cadquery_kb.json"))

    for name in ("recipe_lookup", "recipe_plan", "search_cadquery_kb", "cadquery_freeform_helper"):
        assert name in fake.tools, sorted(fake.tools)
    recipe = fake.tools["cadquery_freeform_helper"]({
        "feature_id": "turned_profile",
        "shape_description": "turned profile",
        "geometry_terms": ["turned", "profile"],
    })
    assert recipe["cadquery_ops"], recipe
    search = fake.tools["search_cadquery_kb"]("loft")
    assert search.get("api") or search.get("examples"), search


def test_freeform_helper_normalizes_fast_rlm_malformed_intents():
    from cadquery_kb_pack.tools.cadquery_kb_tools import register

    fake = _FakeMCP()
    register(fake, kb_path=str(ROOT / "cadquery_kb_pack" / "knowledge" / "cadquery_kb.json"))

    from_string = fake.tools["cadquery_freeform_helper"](
        "main_body of a mini cooper, compact two-box design, length 1.5 times height"
    )
    assert from_string["feature_id"] == "main_body", from_string
    assert from_string["shape_description"], from_string
    assert from_string["primitive_candidates"] or from_string["cadquery_ops"], from_string

    from_partial_dict = fake.tools["cadquery_freeform_helper"]({
        "description": "main_body of a mini cooper, compact two-box design, length 1.5 times height"
    })
    assert from_partial_dict["feature_id"] == "main_body", from_partial_dict
    assert from_partial_dict["shape_description"], from_partial_dict


if __name__ == "__main__":
    test_operation_cards_cover_whole_kb()
    test_recipe_lookup_prefers_primitives_for_simple_features()
    test_recipe_lookup_promotes_contour_primitives_before_custom()
    test_recipe_lookup_uses_kb_for_general_custom_when_needed()
    test_coverage_rejects_blocky_placeholder_for_contour_recipe()
    test_coverage_accepts_matching_contour_primitive()
    test_recipe_tools_and_aliases_register_on_mcp()
    print("\nALL recipe bridge tests passed.")
