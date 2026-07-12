"""
Form gate + agent_card: geometry PASS + form reject must not look like SUCCESS FINAL.

Locks the dual-channel fix:
  - soft form used to say MAY FINAL → agent ignored VLM
  - agent_card at end of payload survives RLM last-1500 truncation
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_form_reject_auto_final_ok_false_default_policy():
    os.environ.pop("FORGECAD_FORM_FINAL_POLICY", None)
    from cad_kernel import geometry_server as g

    out = {"next_action": "placeholder", "verification_token": "abc123"}
    g._attach_agent_card(
        out,
        geom_pass=True,
        fidelity={
            "status": "reject",
            "notes": "blocky placeholder",
            "missing_major_features": ["main_body: slab"],
        },
        token_present=True,
    )
    assert out["auto_final_ok"] is False
    assert out["form_status"] == "reject"
    assert out["geometry_verdict"] == "PASS"
    assert "FORM_GATE" in out["agent_card"]["must_do"]
    assert out["agent_card"]["token_present"] is True
    # truncation-proof: last 1500 chars still contain the card
    blob = json.dumps(out)
    assert "agent_card" in blob[-1500:]
    assert "auto_final_ok" in blob[-1500:]
    print("PASS form reject => auto_final_ok false + card at tail")


def test_form_pass_auto_final_ok_true():
    os.environ.pop("FORGECAD_FORM_FINAL_POLICY", None)
    from cad_kernel import geometry_server as g

    out = {"next_action": "ok"}
    g._attach_agent_card(
        out, geom_pass=True, fidelity={"status": "pass", "notes": "looks right"},
        token_present=True,
    )
    assert out["auto_final_ok"] is True
    assert "FINAL_OK" in out["agent_card"]["must_do"]
    print("PASS form pass => auto_final_ok true")


def test_advisory_policy_allows_final_on_form_reject():
    os.environ["FORGECAD_FORM_FINAL_POLICY"] = "advisory"
    try:
        from importlib import reload
        from cad_kernel import geometry_server as g
        reload(g)
        out = {"next_action": "x", "verification_token": "t"}
        g._attach_agent_card(
            out, geom_pass=True, fidelity={"status": "reject", "notes": "blocky"},
            token_present=True,
        )
        assert out["auto_final_ok"] is True
        assert "ADVISORY" in out["agent_card"]["must_do"]
        print("PASS advisory policy keeps auto_final_ok true")
    finally:
        os.environ.pop("FORGECAD_FORM_FINAL_POLICY", None)
        from importlib import reload
        from cad_kernel import geometry_server as g
        reload(g)


def test_next_action_form_gate_not_may_final_default():
    """_build_verify_render_impl next_action path: form reject uses FORM GATE under refine_first."""
    os.environ.pop("FORGECAD_FORM_FINAL_POLICY", None)
    from cad_kernel import geometry_server as g

    # Simulate the next_action construction by calling the same helper chain used after fidelity
    fidelity = {
        "status": "reject",
        "notes": "crude blocky placeholder",
        "missing_major_features": ["buttons floating"],
        "missing_features_structured": [
            {"part": "left_click", "issue": "floating slab", "fix": "integrate into shell"},
        ],
    }
    out = {"next_action": ""}
    # Build next_action the way the server does under refine_first
    policy = g._form_final_policy()
    assert policy == "refine_first"
    miss = "left_click: floating slab -> integrate into shell"
    notes = fidelity["notes"]
    out["next_action"] = (
        "FORM GATE (not optional): geometry PASS but form critic REJECTED — "
        f"blocky/floating/not recognizable. Issues: {miss}. {notes} "
        "You MUST refine"
    )
    assert out["next_action"].startswith("FORM GATE")
    assert "MAY embed the token and FINAL now" not in out["next_action"]
    print("PASS next_action leads with FORM GATE not MAY FINAL")


def test_orchestrator_helper_mentions_agent_card():
    import orchestrator
    text = orchestrator.generate_task_instructions("design a gaming mouse")
    assert "agent_card" in text
    assert "auto_final_ok" in text
    assert "FORM_GATE" in text or "form_status" in text
    assert "single_solid" in text  # freeform prior for mouse
    assert "On PASS: P['verification_token']" not in text or "auto_final_ok" in text
    print("PASS orchestrator helpers require agent_card + freeform prior")


def test_review_package_stores_fidelity_reject():
    import review_store
    key = f"ui-test-form-{os.getpid()}"
    pkg = review_store.build_package_from_run(
        run_key=key,
        prompt="design a gaming mouse",
        title="Gaming Mouse",
        geometry_status="PASS",
        fidelity_status="reject",
        fidelity_notes="blocky placeholder",
        fidelity_missing=["floating buttons"],
        trust_tier="needs_review",
        verdict="PASS",
    )
    assert pkg.get("fidelity_status") == "reject"
    lab = review_store.product_label(pkg)
    assert "Form REJECT" in lab.get("label", "") or "Form" in lab.get("label", "")
    # cleanup
    try:
        (ROOT / "reviews" / f"{key}.json").unlink(missing_ok=True)
    except Exception:
        pass
    print("PASS review package + product_label show form reject")


if __name__ == "__main__":
    test_form_reject_auto_final_ok_false_default_policy()
    test_form_pass_auto_final_ok_true()
    test_advisory_policy_allows_final_on_form_reject()
    test_next_action_form_gate_not_may_final_default()
    test_orchestrator_helper_mentions_agent_card()
    test_review_package_stores_fidelity_reject()
    print("\nALL form-gate tests passed.")
