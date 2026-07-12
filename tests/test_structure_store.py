"""
Offline tests for Proven Structure Memory — no LLM/Deno.
Covers extraction, anti-hallucination (no invented edges), seed provenance,
retrieval (chair→stool), bootstrap, and freeform handling.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import structure_store as ss  # noqa: E402


def _chair_plan():
    return {
        "title": "Dining Chair",
        "assembly_kind": "assembly",
        "assumptions": ["user size ~450mm seat"],
        "primitives_sequence": [
            {"sequence_id": 1, "name": "seat", "part": "seat", "primitive_type": "filleted_box",
             "parameters": {"length": 400, "width": 400, "height": 40}, "operation": "new"},
            {"sequence_id": 2, "name": "leg_fl", "part": "leg_fl", "primitive_type": "cylinder",
             "parameters": {"diameter": 30, "height": 450}, "operation": "new",
             "attach": {"to": "seat", "at": "bottom", "my_anchor": "top"}},
            {"sequence_id": 3, "name": "leg_fr", "part": "leg_fr", "primitive_type": "cylinder",
             "parameters": {"diameter": 30, "height": 450}, "operation": "new",
             "attach": {"to": "seat", "at": "bottom", "my_anchor": "top"}},
            {"sequence_id": 4, "name": "leg_rl", "part": "leg_rl", "primitive_type": "cylinder",
             "parameters": {"diameter": 30, "height": 450}, "operation": "new",
             "attach": {"to": "seat", "at": "bottom", "my_anchor": "top"}},
            {"sequence_id": 5, "name": "leg_rr", "part": "leg_rr", "primitive_type": "cylinder",
             "parameters": {"diameter": 30, "height": 450}, "operation": "new",
             "attach": {"to": "seat", "at": "bottom", "my_anchor": "top"}},
            {"sequence_id": 6, "name": "backrest", "part": "backrest", "primitive_type": "box",
             "parameters": {"length": 400, "width": 20, "height": 400}, "operation": "new",
             "attach": {"to": "seat", "at": "back", "my_anchor": "bottom"}},
            {"sequence_id": 7, "name": "edge_round", "part": "seat", "primitive_type": "fillet",
             "parameters": {"radius": 3}, "operation": "new"},
        ],
    }


def _freeform_mug_plan():
    return {
        "title": "Mug with Handle",
        "assembly_kind": "single_solid",
        "primitives_sequence": [
            {
                "sequence_id": 1, "name": "mug_body", "part": "body",
                "primitive_type": "custom",
                "parameters": {
                    "shape_description": "cylindrical mug shell",
                    "code_sketch": "result = cq.Workplane('XY').circle(40).extrude(90)  # SECRET",
                    "cadquery_operations": ["Workplane.circle", "Workplane.extrude"],
                    "declared_dimensions": {"height": 90},
                },
                "operation": "new",
            },
        ],
    }


def test_extract_only_observed_edges_no_invention():
    card = ss.extract_structure_card(_chair_plan(), outcome="accepted", prompt="dining chair")
    assert card["extraction"]["invented"] is False
    parts = {p["role"]: p for p in card["topology"]["parts"]}
    assert "seat" in parts
    assert "leg" in parts
    assert parts["leg"]["count"] == 4
    assert "backrest" in parts
    edges = card["topology"]["edges"]
    assert all(e.get("observed") is True for e in edges)
    assert any(e["from_role"] == "leg" and e["to_role"] == "seat" for e in edges)
    # modifiers are not parts
    assert "edge_round" not in parts
    assert "fillet" not in [p["role"] for p in card["topology"]["parts"]]
    print("PASS extract observed topology only")


def test_seed_never_contains_code_sketch_or_absolute_copy():
    card = ss.extract_structure_card(_freeform_mug_plan(), outcome="accepted")
    ranked = [{"card": card, "score": 0.9, "explain": {"roles_shared": ["body"], "reasons": []}}]
    seed = ss.format_seed("design a ceramic mug", ranked)
    assert "SECRET" not in seed
    assert "extrude(90)" not in seed  # raw freeform code must never leak into seed
    assert "USED_FROM" in seed
    assert "ANTI-HALLUCINATION" in seed
    assert "freeform" in seed.lower() or "re-author" in seed.lower() or "reauthor" in seed.lower()
    assert len(seed) <= ss.SEED_CHAR_CAP
    # freeform flagged on card
    assert "body" in (card.get("freeform_roles") or []) or any(
        p.get("freeform") for p in card["topology"]["parts"]
    )
    print("PASS freeform seed strips code and flags re-author")


def test_provenance_stamp_on_plan():
    metrics = {
        "structure_hit": "seed",
        "seed_card_ids": ["abc123"],
        "chars_injected": 500,
        "priors": [{"card_id": "abc123", "title": "Dining Chair", "score": 0.7}],
    }
    plan = _chair_plan()
    stamped = ss.stamp_plan_provenance(plan, metrics)
    assert any("structure_memory:" in str(a) for a in stamped["assumptions"])
    assert stamped.get("_structure_memory", {}).get("seed_card_ids") == ["abc123"]
    # original not required to be mutated if we copy — stamp uses dict() copy
    print("PASS provenance stamped on plan")


def test_retrieve_chair_helps_stool(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "CARDS_DIR", tmp_path)
    monkeypatch.setattr(ss, "FAIL_RULES_PATH", tmp_path / "fail_rules.json")
    monkeypatch.setenv("FORGECAD_STRUCTURE_MEMORY", "1")
    card = ss.extract_structure_card(_chair_plan(), outcome="accepted", prompt="chair")
    ss.save_card(card)
    r = ss.retrieve("design a simple 4-leg stool without backrest")
    assert r["hit"] == "seed", r
    assert r["metrics"]["structure_hit"] == "seed"
    assert r["seed"]
    assert "USED_FROM" in r["seed"]
    assert "stool" in r["seed"].lower() or "omit backrest" in r["seed"].lower() or "partial" in r["seed"].lower()
    print("PASS chair→stool retrieval with provenance seed")


def test_miss_when_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "CARDS_DIR", tmp_path)
    monkeypatch.setattr(ss, "FAIL_RULES_PATH", tmp_path / "fail_rules.json")
    r = ss.retrieve("design a quantum widget")
    assert r["hit"] == "none"
    assert r["seed"] == ""
    print("PASS empty bank miss")


def test_bootstrap_office_chair_session():
    path = ROOT / "sessions" / "Office_Chair__e44f4d456c97.json"
    if not path.exists():
        print("SKIP no Office_Chair session")
        return
    rec = json.loads(path.read_text())
    plan = rec.get("plan") or rec
    card = ss.extract_structure_card(plan, outcome="accepted", plan_ref=str(path))
    assert card["topology"]["parts"], card
    assert card["object_key"] in ("chair", "object") or card["object_key"]
    # real office chair has attach edges on gas_lift etc.
    roles = {p["role"] for p in card["topology"]["parts"]}
    assert roles  # non-empty
    print("PASS extract real Office_Chair session", "roles=", sorted(roles)[:12],
          "edges=", len(card["topology"]["edges"]))


def test_disabled_env(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "CARDS_DIR", tmp_path)
    monkeypatch.setenv("FORGECAD_STRUCTURE_MEMORY", "0")
    card = ss.extract_structure_card(_chair_plan())
    ss.save_card(card)
    r = ss.retrieve("chair")
    assert r["hit"] == "disabled"
    print("PASS kill switch")


def test_learning_ledger_and_baselines(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "CARDS_DIR", tmp_path / "cards")
    monkeypatch.setattr(ss, "FAIL_RULES_PATH", tmp_path / "cards" / "fail_rules.json")
    monkeypatch.setattr(ss, "METRICS_DIR", tmp_path / "metrics")
    monkeypatch.setattr(ss, "RUNS_LEDGER", tmp_path / "metrics" / "runs.jsonl")
    # cold run
    ss.record_finalize_learning(
        run_label="cold1", prompt="dining chair", plan_title="Dining Chair",
        structure_metrics={"structure_hit": "none"},
        usage={"prompt_tokens": 100000, "completion_tokens": 5000},
        num_build_iterations=8, outcome="accepted",
        n_cards_before=0, n_cards_after=1,
    )
    # seeded run (cheaper)
    sm = {"structure_hit": "seed", "seed_card_ids": ["x"], "chars_injected": 800, "priors": []}
    rec = ss.record_finalize_learning(
        run_label="warm1", prompt="stool", plan_title="Stool",
        structure_metrics=sm,
        usage={"prompt_tokens": 40000, "completion_tokens": 2000},
        num_build_iterations=3, outcome="accepted",
        n_cards_before=1, n_cards_after=2,
    )
    # note: stool vs chair different object_key — add chair warm for savings
    rec2 = ss.record_finalize_learning(
        run_label="warm2", prompt="office chair", plan_title="Office Chair",
        structure_metrics=sm,
        usage={"prompt_tokens": 50000, "completion_tokens": 2000},
        num_build_iterations=3, outcome="accepted",
        n_cards_before=2, n_cards_after=3,
    )
    assert rec2.get("tokens_saved_est") is not None or rec2.get("baseline_n") is not None
    report = ss.learning_report()
    assert report["n_runs_recorded"] >= 3
    assert report["n_seed_hits"] >= 1
    print("PASS learning ledger", "hit_rate=", report["hit_rate"],
          "saved=", rec2.get("tokens_saved_est"))


def test_promote_freeform_and_exclude(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "CARDS_DIR", tmp_path)
    monkeypatch.setattr(ss, "FAIL_RULES_PATH", tmp_path / "fail_rules.json")
    r = ss.extract_and_save(_freeform_mug_plan(), outcome="accepted", prompt="mug",
                            trust_tier="needs_review")
    assert r["ok"]
    card = r["card"]
    assert card.get("contains_freeform") or card.get("freeform_roles")
    assert float(card.get("confidence") or 0) < 1.0
    pr = ss.promote_card(card["card_id"])
    assert pr["ok"]
    c2 = ss.load_card(card["card_id"])
    assert c2.get("human_approved") is True
    assert float(c2.get("confidence")) == 1.0
    ex = ss.exclude_card(card["card_id"])
    assert ex["ok"]
    c3 = ss.load_card(card["card_id"])
    assert c3.get("excluded") is True
    sc, _ = ss.score_card("mug with handle", c3)
    assert sc == 0.0
    print("PASS promote freeform + exclude")


def test_graph_payload_has_nodes():
    # uses real cards if present, else skip-ish
    g = ss.graph_payload()
    assert g.get("ok")
    assert "nodes" in g and "edges" in g
    print("PASS graph_payload", g.get("n_nodes"), "nodes", g.get("n_edges"), "edges")


def test_extraction_is_structured_walk_not_nl():
    card = ss.extract_structure_card(_chair_plan())
    assert card["extraction"]["source"] == "host_plan_fields"
    assert card["extraction"].get("method") == "structured_plan_walk"
    assert card["extraction"]["invented"] is False
    print("PASS extraction method documented as structured walk")


if __name__ == "__main__":
    import tempfile
    from unittest import mock
    import os

    test_extract_only_observed_edges_no_invention()
    test_seed_never_contains_code_sketch_or_absolute_copy()
    test_provenance_stamp_on_plan()
    test_extraction_is_structured_walk_not_nl()
    test_graph_payload_has_nodes()

    with tempfile.TemporaryDirectory() as td:
        tp = Path(td)
        with mock.patch.object(ss, "CARDS_DIR", tp), mock.patch.object(
            ss, "FAIL_RULES_PATH", tp / "fail_rules.json"
        ):
            os.environ["FORGECAD_STRUCTURE_MEMORY"] = "1"
            card = ss.extract_structure_card(_chair_plan(), outcome="accepted", prompt="chair")
            ss.save_card(card)
            r = ss.retrieve("design a simple 4-leg stool without backrest")
            assert r["hit"] == "seed", r
            print("PASS chair→stool (manual)")
            os.environ["FORGECAD_STRUCTURE_MEMORY"] = "0"
            r2 = ss.retrieve("chair")
            assert r2["hit"] == "disabled"
            print("PASS kill switch (manual)")
            os.environ["FORGECAD_STRUCTURE_MEMORY"] = "1"

        md = tp / "metrics"
        with mock.patch.object(ss, "CARDS_DIR", tp / "cards"), mock.patch.object(
            ss, "FAIL_RULES_PATH", tp / "cards" / "fail_rules.json"
        ), mock.patch.object(ss, "METRICS_DIR", md), mock.patch.object(
            ss, "RUNS_LEDGER", md / "runs.jsonl"
        ):
            ss.record_finalize_learning(
                run_label="cold1", prompt="dining chair", plan_title="Dining Chair",
                structure_metrics={"structure_hit": "none"},
                usage={"prompt_tokens": 100000, "completion_tokens": 5000},
                num_build_iterations=8, outcome="accepted",
                n_cards_before=0, n_cards_after=1,
            )
            ss.record_finalize_learning(
                run_label="warm2", prompt="office chair", plan_title="Office Chair",
                structure_metrics={"structure_hit": "seed", "seed_card_ids": ["x"],
                                   "chars_injected": 800, "priors": []},
                usage={"prompt_tokens": 50000, "completion_tokens": 2000},
                num_build_iterations=3, outcome="accepted",
                n_cards_before=1, n_cards_after=2,
            )
            rep = ss.learning_report()
            assert rep["n_runs_recorded"] >= 2
            print("PASS learning report", rep["hit_rate"], "saved_est=",
                  ss.load_run_metrics()[-1].get("tokens_saved_est"))

        with mock.patch.object(ss, "CARDS_DIR", tp / "p2"), mock.patch.object(
            ss, "FAIL_RULES_PATH", tp / "p2" / "fail_rules.json"
        ):
            r = ss.extract_and_save(_freeform_mug_plan(), outcome="accepted",
                                    trust_tier="needs_review")
            assert r["ok"]
            pr = ss.promote_card(r["card"]["card_id"])
            assert pr["ok"]
            assert ss.load_card(r["card"]["card_id"]).get("human_approved")
            print("PASS promote freeform (manual)")

    test_bootstrap_office_chair_session()
    print("\nALL structure_store tests passed.")
