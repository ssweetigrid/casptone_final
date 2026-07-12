"""
Dummy RLM smoke tests for intent -> recipe behavior.

The dummy extractor is deterministic and only validates the protocol shape. Live model quality is
tested separately when credentials are available; these tests prove the bridge can consume clear
geometry intent and return useful, primitive-first recipe bundles across varied prompts.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_dummy_rlm_prompt_set_produces_general_geometry_intents():
    from cadquery_kb_pack.recipe_bridge.dummy_rlm import dummy_extract_geometry_intents
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_plan

    prompts = [
        "simple rectangular electronics enclosure with vents and rounded edges",
        "flanged pipe coupling with four bolt holes",
        "ergonomic chair with dished seat pan and curved back frame",
        "rounded tapered hatchback body shell with arched wheel openings",
        "wine glass made from a turned profile",
        "curved door handle with swept grip",
        "impeller blade with twisted radial vanes",
        "gear-like wheel with repeated teeth around a hub",
    ]

    for prompt in prompts:
        intents = dummy_extract_geometry_intents(prompt)
        assert intents, prompt
        assert all(i["shape_description"] for i in intents), intents
        plan = recipe_plan(prompt, intents=intents)
        assert plan["features"], plan
        assert all(f["cadquery_ops"] or f["primitive_candidates"] for f in plan["features"]), plan


def test_dummy_rlm_keeps_simple_cases_primitive_first():
    from cadquery_kb_pack.recipe_bridge.dummy_rlm import dummy_extract_geometry_intents
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_plan

    plan = recipe_plan(
        "simple rectangular electronics enclosure with vents and rounded edges",
        intents=dummy_extract_geometry_intents("simple rectangular electronics enclosure with vents and rounded edges"),
    )

    strategies = {f["recommended_strategy"] for f in plan["features"]}
    assert strategies & {"primitive", "hybrid"}, plan
    assert any(not f["requires_custom"] for f in plan["features"]), plan


def test_dummy_rlm_promotes_operation_chains_for_complex_curves():
    from cadquery_kb_pack.recipe_bridge.dummy_rlm import dummy_extract_geometry_intents
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_plan

    plan = recipe_plan(
        "rounded tapered hatchback body shell with arched wheel openings",
        intents=dummy_extract_geometry_intents("rounded tapered hatchback body shell with arched wheel openings"),
    )

    op_ids = {op["op_id"] for feature in plan["features"] for op in feature["cadquery_ops"]}
    primitive_ids = {p["primitive_type"] for feature in plan["features"] for p in feature["primitive_candidates"]}
    assert "lofted_sections" in primitive_ids or "Workplane.loft" in op_ids
    assert op_ids & {"Workplane.threePointArc", "Workplane.spline", "Workplane.cutBlind", "Workplane.cutThruAll"}


if __name__ == "__main__":
    test_dummy_rlm_prompt_set_produces_general_geometry_intents()
    test_dummy_rlm_keeps_simple_cases_primitive_first()
    test_dummy_rlm_promotes_operation_chains_for_complex_curves()
    print("\nALL dummy RLM recipe bridge tests passed.")
