"""Tests for hierarchical structure memory drill-down (L0–L3)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import structure_store as ss  # noqa: E402


def _sample_plan():
    return {
        "title": "Test Bracket Hierarchy",
        "assembly_kind": "single_solid",
        "primitives_sequence": [
            {
                "sequence_id": 1, "name": "plate", "part": "plate",
                "primitive_type": "box",
                "parameters": {"length": 60, "width": 40, "height": 4},
                "operation": "new",
            },
            {
                "sequence_id": 2, "name": "hole1", "part": "plate",
                "primitive_type": "hole",
                "parameters": {"diameter": 4},
                "operation": "cut",
            },
        ],
    }


def test_hierarchy_levels_from_card(tmp_path, monkeypatch):
    monkeypatch.setattr(ss, "CARDS_DIR", tmp_path)
    card = ss.extract_structure_card(
        _sample_plan(), outcome="accepted", prompt="test bracket", source_run="t1"
    )
    saved = ss.save_card(card)
    cid = saved.get("card_id") or card.get("card_id")
    assert cid

    l0 = ss.hierarchy_payload(0)
    assert l0["ok"] is True
    assert l0["level"] == 0
    assert l0["n_nodes"] >= 1
    assert any(n.get("kind") == "object" for n in l0["nodes"])

    # Find object key for our card
    ok = saved.get("object_key") or card.get("object_key")
    l1 = ss.hierarchy_payload(1, object_key=ok)
    assert l1["ok"] is True
    assert l1["level"] == 1
    assert any(n.get("card_id") == cid for n in l1["nodes"])

    l2 = ss.hierarchy_payload(2, object_key=ok, card_id=cid)
    assert l2["ok"] is True
    assert l2["level"] == 2
    assert l2["n_nodes"] >= 1
    roles = [n.get("role") for n in l2["nodes"]]
    assert any(roles)

    role = l2["nodes"][0]["role"]
    l3 = ss.hierarchy_payload(3, object_key=ok, card_id=cid, role=role)
    assert l3["ok"] is True
    assert l3["level"] == 3
    assert l3["n_nodes"] >= 1
    assert any(n.get("kind") == "primitive" for n in l3["nodes"])
    print("PASS hierarchy L0→L3")


def test_hierarchy_requires_params():
    bad = ss.hierarchy_payload(1)
    assert bad["ok"] is False
    bad2 = ss.hierarchy_payload(2)
    assert bad2["ok"] is False
    bad3 = ss.hierarchy_payload(3, card_id="nope")
    assert bad3["ok"] is False
    print("PASS hierarchy param validation")


if __name__ == "__main__":
    # minimal runner without pytest fixtures
    import tempfile
    from pathlib import Path as P

    class M:
        def setattr(self, obj, name, val):
            setattr(obj, name, val)

    with tempfile.TemporaryDirectory() as d:
        test_hierarchy_levels_from_card(P(d), M())
    test_hierarchy_requires_params()
