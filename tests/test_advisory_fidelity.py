"""
Visual fidelity gate tests (deterministic, offline via fidelity STUB):
  - Simple geometry without a visual hard gate keeps the old geometry-only token path.
  - Complex/reference-backed runs with a visual hard gate do NOT mint a token on VLM reject.
  - A fidelity PASS yields trust_tier='certified'.
  - The best-candidate checkpoint ranks fidelity-pass(2) above sound+coherent(1).
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cad_kernel import geometry_server as gs
from cad_kernel import fidelity as fid
from cad_kernel.attestation import SECRET_ENV_VAR, verify_token


def _reqs():
    return {"functional": [], "environmental_thermal": [], "structural": [], "manufacturing_cost": []}


def _box_plan():
    return {"title": "box", "assembly_kind": "single_solid",
            "overall_dimensions": {"width": 40, "length": 40, "height": 40},
            "engineering_requirements": _reqs(), "assumptions": [], "clarifications": [],
            "primitives_sequence": [
                {"sequence_id": 1, "name": "b", "primitive_type": "box",
                 "parameters": {"length": 40, "width": 40, "height": 40}, "operation": "new",
                 "rationale": "a single sound box for the advisory-fidelity test"}]}


def _reset_geometry_state(tmpdir=None):
    gs._LEDGER = {"total_attempts": 0, "plan_attempts": {}, "check_streak": {}}
    gs._BEST = {"rank": -1}
    if hasattr(gs, "_CANDIDATES"):
        gs._CANDIDATES.clear()
    if hasattr(gs, "_ITERATION_COUNTER"):
        gs._ITERATION_COUNTER = 0
    if tmpdir:
        gs.RENDER_DIR = Path(tmpdir) / "renders"
        gs.RENDER_DIR.mkdir(parents=True, exist_ok=True)


def test_fidelity_reject_still_passes_for_simple_ungated_geometry():
    os.environ[SECRET_ENV_VAR] = "testsecret"
    os.environ[fid.STUB_ENV] = json.dumps(
        {"recognizable": False, "missing_major_features": ["too blocky vs reference"],
         "present_features": []})
    try:
        out = gs._build_verify_render_impl(_box_plan())
    finally:
        os.environ.pop(fid.STUB_ENV, None)
    assert out["verdict"] == "PASS", out
    assert out.get("trust_tier") == "needs_review", out
    tok = out.get("verification_token")
    assert tok, "simple ungated geometry can still mint on geometry+coherence PASS"
    assert verify_token("testsecret", _box_plan(), tok), "minted token must authenticate the plan"
    print("PASS fidelity REJECT remains advisory for simple ungated geometry")


def test_visual_hard_gate_blocks_fidelity_reject_token():
    _reset_geometry_state()
    os.environ[SECRET_ENV_VAR] = "testsecret"
    os.environ[fid.STUB_ENV] = json.dumps(
        {"recognizable": False, "missing_major_features": ["crude blocky placeholder"],
         "present_features": []})
    os.environ["FORGECAD_VISUAL_HARD_GATE"] = "1"
    try:
        out = gs._build_verify_render_impl(_box_plan())
    finally:
        os.environ.pop(fid.STUB_ENV, None)
        os.environ.pop("FORGECAD_VISUAL_HARD_GATE", None)
    assert out["verdict"] == "FAIL", out
    assert out.get("trust_tier") == "needs_review", out
    assert not out.get("verification_token"), out
    assert out.get("repair_actions"), out
    assert out.get("blocking_reasons"), out
    assert out.get("visual_judge", {}).get("status") == "reject", out
    assert "VISUAL INTENT GATE FAILED" in out.get("next_action", ""), out
    print("PASS hard visual gate blocks token when VLM rejects")


def test_visual_hard_gate_reject_writes_iteration_stl_but_not_deliverable_checkpoint():
    with tempfile.TemporaryDirectory() as td:
        _reset_geometry_state(td)
        ckpt = str(Path(td) / "deliverable.json")
        export_dir = Path(td) / "exports"
        os.environ[SECRET_ENV_VAR] = "testsecret"
        os.environ[fid.STUB_ENV] = json.dumps(
            {"recognizable": False, "missing_major_features": ["blocky placeholder"],
             "present_features": []})
        os.environ["FORGECAD_VISUAL_HARD_GATE"] = "1"
        os.environ["FORGECAD_CHECKPOINT_FILE"] = ckpt
        os.environ["FORGECAD_EXPORT_DIR"] = str(export_dir)
        saved_file = gs._CHECKPOINT_FILE
        gs._CHECKPOINT_FILE = ckpt
        try:
            out = gs._build_verify_render_impl(_box_plan())
        finally:
            os.environ.pop(fid.STUB_ENV, None)
            os.environ.pop("FORGECAD_VISUAL_HARD_GATE", None)
            os.environ.pop("FORGECAD_CHECKPOINT_FILE", None)
            os.environ.pop("FORGECAD_EXPORT_DIR", None)
            gs._CHECKPOINT_FILE = saved_file

        assert out["verdict"] == "FAIL", out
        assert not out.get("verification_token"), out
        assert not Path(ckpt).exists(), "visual-hard-gate reject must not be a deliverable checkpoint"
        artifact = out.get("iteration_artifact") or {}
        assert Path(artifact.get("stl_path", "")).exists(), out
        assert Path(artifact.get("metadata_path", "")).exists(), out
        assert artifact["stl_path"].split("/")[-1].startswith("001_FAIL_verify_"), artifact
        meta = json.loads(Path(artifact["metadata_path"]).read_text(encoding="utf-8"))
        assert meta["candidate_kind"] == "debug", meta
        assert meta["visual_status"] == "reject", meta
        assert meta["plan_hash"], meta
        restored = gs._restore_candidate_impl(out["candidate_id"])
        assert restored["ok"] is True and restored["plan"]["title"] == "box", restored
    print("PASS visual reject writes per-iteration STL/debug metadata without deliverable checkpoint")


def test_build_iteration_returns_compact_payload_with_artifact_paths():
    with tempfile.TemporaryDirectory() as td:
        _reset_geometry_state(td)
        os.environ[SECRET_ENV_VAR] = "testsecret"
        os.environ[fid.STUB_ENV] = json.dumps(
            {"recognizable": True, "missing_major_features": [], "present_features": ["box"]})
        os.environ["FORGECAD_EXPORT_DIR"] = str(Path(td) / "exports")
        try:
            out = gs._build_iteration_impl(_box_plan())
        finally:
            os.environ.pop(fid.STUB_ENV, None)
            os.environ.pop("FORGECAD_EXPORT_DIR", None)
        assert out["verdict"] == "PASS", out
        assert out["candidate_id"], out
        assert out.get("iteration_artifact", {}).get("stl_path"), out
        assert "report" not in out and "build_trace" not in out and "build_steps" not in out, out
        assert out.get("verification_token"), out
    print("PASS compact build_iteration returns token-critical fields without large traces")


def test_visual_hard_gate_returns_recipe_repair_packet():
    from cadquery_kb_pack.recipe_bridge.compiler import recipe_lookup

    plan = _box_plan()
    plan["_recipe_plan"] = {
        "features": [
            recipe_lookup({
                "feature_id": "wheels",
                "part_name": "wheels",
                "shape_description": "four wheels",
                "geometry_terms": ["wheel", "wheels"],
                "repeat_count": 4,
            }),
            recipe_lookup({
                "feature_id": "wheel_arches",
                "part_name": "wheel arches",
                "shape_description": "curved wheel arch openings",
                "geometry_terms": ["wheel", "arch", "opening", "cut", "curved"],
                "must_be_curved_or_contoured": True,
                "operation": "cut",
            }),
        ]
    }
    os.environ[SECRET_ENV_VAR] = "testsecret"
    os.environ[fid.STUB_ENV] = json.dumps(
        {"recognizable": False,
         "repair_actions": ["wheels: add proper wheel wells and flared arches"],
         "missing_major_features": ["wheels lack wheel wells"]})
    os.environ["FORGECAD_VISUAL_HARD_GATE"] = "1"
    try:
        out = gs._build_verify_render_impl(plan)
    finally:
        os.environ.pop(fid.STUB_ENV, None)
        os.environ.pop("FORGECAD_VISUAL_HARD_GATE", None)
    assert out["verdict"] == "FAIL", out
    assert out.get("repair_packet"), out
    ids = {r["feature_id"] for r in out["repair_packet"]}
    assert {"wheels", "wheel_arches"} <= ids, out
    assert out.get("required_next_tool") == "patch_working_plan", out
    print("PASS hard visual gate returns recipe repair packet")


def test_visual_hard_gate_blocks_unavailable_critic():
    os.environ[SECRET_ENV_VAR] = "testsecret"
    os.environ[fid.STUB_ENV] = "not-json"
    os.environ["FORGECAD_VISUAL_HARD_GATE"] = "1"
    try:
        out = gs._build_verify_render_impl(_box_plan())
    finally:
        os.environ.pop(fid.STUB_ENV, None)
        os.environ.pop("FORGECAD_VISUAL_HARD_GATE", None)
    assert out["verdict"] == "FAIL", out
    assert not out.get("verification_token"), out
    assert out.get("blocking_reasons") == ["visual review unavailable"], out
    assert out.get("visual_judge", {}).get("status") == "unavailable", out
    assert "visual review was unavailable" in out.get("next_action", ""), out
    print("PASS hard visual gate fails closed when VLM review is unavailable")


def test_fidelity_pass_is_certified():
    os.environ[SECRET_ENV_VAR] = "testsecret"
    os.environ[fid.STUB_ENV] = json.dumps(
        {"recognizable": True, "missing_major_features": [], "present_features": ["box"]})
    try:
        out = gs._build_verify_render_impl(_box_plan())
    finally:
        os.environ.pop(fid.STUB_ENV, None)
    assert out["verdict"] == "PASS", out
    assert out.get("trust_tier") == "certified", out
    assert out.get("verification_token"), out
    print("PASS fidelity PASS → trust_tier=certified")


def test_checkpoint_ranking_prefers_fidelity():
    ckpt = tempfile.mktemp(suffix=".json")
    saved_file, saved_best = gs._CHECKPOINT_FILE, dict(gs._BEST)
    gs._CHECKPOINT_FILE = ckpt
    gs._BEST = {"rank": -1}
    try:
        gs._update_best({"title": "sound_only_1"}, [1, 1, 1], None, "needs_review", None, False)
        assert json.load(open(ckpt))["rank"] == 1
        gs._update_best({"title": "fidelity_pass"}, [1, 1, 1], None, "certified",
                        {"status": "pass"}, True)
        rec = json.load(open(ckpt))
        assert rec["rank"] == 2 and rec["plan"]["title"] == "fidelity_pass", rec
        # a later sound-only candidate must NOT displace a banked fidelity-pass candidate
        gs._update_best({"title": "sound_only_2"}, [1, 1, 1], None, "needs_review", None, False)
        rec = json.load(open(ckpt))
        assert rec["plan"]["title"] == "fidelity_pass", rec
        print("PASS checkpoint ranks fidelity-pass above sound+coherent")
    finally:
        gs._CHECKPOINT_FILE, gs._BEST = saved_file, saved_best
        os.path.exists(ckpt) and os.remove(ckpt)


def test_checkpoint_equal_rank_keeps_better_visual_score():
    ckpt = tempfile.mktemp(suffix=".json")
    saved_file, saved_best = gs._CHECKPOINT_FILE, dict(gs._BEST)
    gs._CHECKPOINT_FILE = ckpt
    gs._BEST = {"rank": -1}
    try:
        gs._update_best({"title": "recognizable_car"}, [1, 1, 1], None, "needs_review",
                        {"status": "reject", "visual_score": 0.72}, False)
        gs._update_best({"title": "later_block"}, [1, 1, 1], None, "needs_review",
                        {"status": "reject", "visual_score": 0.10}, False)
        rec = json.load(open(ckpt))
        assert rec["plan"]["title"] == "recognizable_car", rec
        assert rec["selection_score"] == 0.72, rec
        print("PASS checkpoint tie-break keeps the visually stronger candidate")
    finally:
        gs._CHECKPOINT_FILE, gs._BEST = saved_file, saved_best
        os.path.exists(ckpt) and os.remove(ckpt)


if __name__ == "__main__":
    test_fidelity_reject_still_passes_for_simple_ungated_geometry()
    test_visual_hard_gate_blocks_fidelity_reject_token()
    test_visual_hard_gate_returns_recipe_repair_packet()
    test_visual_hard_gate_blocks_unavailable_critic()
    test_fidelity_pass_is_certified()
    test_checkpoint_ranking_prefers_fidelity()
    test_checkpoint_equal_rank_keeps_better_visual_score()
    print("\nALL advisory-fidelity + checkpoint-ranking tests passed.")
