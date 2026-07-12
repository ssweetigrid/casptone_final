"""
Geometry-server coverage gate tests.

The expensive CAD build is tested elsewhere. This test targets the decision point after a geometry
PASS: if a recipe is attached and coverage fails, the server must not mint a token.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cad_kernel"))


def test_recipe_coverage_failure_blocks_final_pass():
    import geometry_server as gs
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    plan = {
        "_recipe_plan": {
            "features": [
                recipe_lookup({
                    "feature_id": "smooth_shell",
                    "shape_description": "smooth tapered shell",
                    "geometry_terms": ["smooth", "tapered", "shell", "loft"],
                    "must_be_curved_or_contoured": True,
                })
            ]
        },
        "primitives_sequence": [
            {"sequence_id": 1, "name": "smooth_shell", "primitive_type": "filleted_box",
             "parameters": {"length": 200, "width": 100, "height": 60, "fillet_val": 5},
             "operation": "new", "rationale": "blocky placeholder shell"}
        ],
    }
    out = {"next_action": "verdict PASS — geometry sound."}

    final_pass = gs._apply_recipe_coverage_gate(plan, out, geom_pass=True)

    assert final_pass is False
    assert out["recipe_coverage"]["passed"] is False
    assert "RECIPE COVERAGE FAILED" in out["next_action"]


def test_recipe_coverage_pass_keeps_final_pass():
    import geometry_server as gs
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    plan = {
        "_recipe_plan": {
            "features": [
                recipe_lookup({
                    "feature_id": "smooth_shell",
                    "shape_description": "smooth tapered shell",
                    "geometry_terms": ["smooth", "tapered", "shell", "loft"],
                    "must_be_curved_or_contoured": True,
                })
            ]
        },
        "primitives_sequence": [
            {"sequence_id": 1, "name": "smooth_shell", "primitive_type": "lofted_sections",
             "parameters": {"sections": [[0, -10, -10, 10, -10, 10, 10, -10, 10],
                                          [10, -8, -8, 8, -8, 8, 8, -8, 8]]},
             "operation": "new", "rationale": "recipe feature smooth_shell uses lofted sections"}
        ],
    }
    out = {"next_action": "verdict PASS — geometry sound."}

    final_pass = gs._apply_recipe_coverage_gate(plan, out, geom_pass=True)

    assert final_pass is True
    assert out["recipe_coverage"]["passed"] is True


def test_recipe_coverage_env_blocks_even_without_plan_metadata(monkeypatch):
    import json

    import geometry_server as gs
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    recipe = {
        "features": [
            recipe_lookup({
                "feature_id": "smooth_shell",
                "shape_description": "smooth tapered shell",
                "geometry_terms": ["smooth", "tapered", "shell", "loft"],
                "must_be_curved_or_contoured": True,
            })
        ]
    }
    monkeypatch.setenv("FORGECAD_RECIPE_PLAN", json.dumps(recipe))
    plan = {
        "primitives_sequence": [
            {"sequence_id": 1, "name": "smooth_shell", "primitive_type": "filleted_box",
             "parameters": {"length": 200, "width": 100, "height": 60, "fillet_val": 5},
             "operation": "new", "rationale": "blocky placeholder shell"}
        ],
    }
    out = {"next_action": "verdict PASS - geometry sound."}

    final_pass = gs._apply_recipe_coverage_gate(plan, out, geom_pass=True)

    assert final_pass is False
    assert out["recipe_coverage"]["passed"] is False
    assert "NO token was issued" in out["next_action"]


if __name__ == "__main__":
    class _EnvPatch:
        def setenv(self, key, value):
            import os
            os.environ[key] = value

    test_recipe_coverage_failure_blocks_final_pass()
    test_recipe_coverage_pass_keeps_final_pass()
    test_recipe_coverage_env_blocks_even_without_plan_metadata(_EnvPatch())
    print("\nALL recipe coverage gate tests passed.")
