"""
Offline test for the GENERAL KB enrichment (Task 2). Asserts the enrichment is:
  - a real bridge: designer vocabulary ('turn','tube','rounded','hollow') reaches the API ops
    ('revolve','cylinder','fillet','shell') — GENERAL, derived from concept clusters;
  - structurally correct: ops link to the worked examples that USE them (fixes empty examples);
  - lossless: every one of the 523 ops is enriched (nothing dropped);
  - NOT a bandage: NO specific-object word appears anywhere in the concept map (the guard).
No embeddings / network / LLM.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cadquery_kb_pack" / "tools"))

import kb_enrich  # noqa: E402

_KB = ROOT / "cadquery_kb_pack" / "knowledge" / "cadquery_kb.json"

# Specific OBJECTS that must NEVER be hardcoded into the geometry concept map. If any of these
# appear, we have slid from a general solution into a per-scenario bandage.
_FORBIDDEN_OBJECTS = {
    "spoon", "chair", "impeller", "bottle", "bracket", "gear", "table", "lamp", "fork", "knife",
    "cup", "mug", "bowl", "wheel", "propeller", "turbine", "fan", "nozzle", "valve", "flange",
    "battery", "casted", "headrest", "armrest", "caster", "seat", "backrest",
}


def _concept_vocabulary():
    vocab = set()
    for cl in kb_enrich._CONCEPT_CLUSTERS:
        vocab |= {t.lower() for t in cl}
    return vocab


def test_no_object_hardcoding_guard():
    vocab = _concept_vocabulary()
    leaked = vocab & _FORBIDDEN_OBJECTS
    assert not leaked, f"BANDAGE DETECTED: object words in the geometry concept map: {leaked}"
    print(f"PASS no-bandage guard: {len(vocab)} concept tokens, zero specific-object words")


def test_normalization_deterministic():
    assert kb_enrich.stem("holes") == "hole"
    assert kb_enrich.stem("edges") == "edge"
    assert kb_enrich.stem("boxes") == "box"
    assert kb_enrich.tokenize("Rounded HOLES in a Plate") == kb_enrich.tokenize("rounded holes in a plate")
    print("PASS normalization: deterministic de-pluralization + tokenize")


def test_concept_bridge_designer_to_api():
    # The core capability: designer language reaches the API operation, GENERALLY.
    cases = [("turn", "revolve"), ("lathe", "revolve"), ("tube", "cylinder"), ("pipe", "cylinder"),
             ("rounded", "fillet"), ("bevel", "chamfer"), ("hollow", "shell"), ("bore", "hole"),
             ("twisted", "twist"), ("helix", "twist"), ("array", "pattern")]
    for designer, api_term in cases:
        sibs = kb_enrich.expand_tokens([designer])
        assert api_term in sibs, f"'{designer}' should bridge to '{api_term}', got {sibs}"
    print(f"PASS concept bridge: {len(cases)} designer->API mappings resolve")


def test_crosslinks_and_no_loss():
    data = json.load(open(_KB, encoding="utf-8"))
    api, examples = data["api"], data["examples"]
    index = kb_enrich.build_index(api, examples)
    # no loss: every op enriched
    assert len(index["entries"]) == len(api) == 523, (len(index["entries"]), len(api))
    for e in api:
        assert e["id"] in index["entries"], f"op dropped from index: {e['id']}"
        assert index["entries"][e["id"]]["keywords"], f"no keywords for {e['id']}"
    # structural example cross-link: at least some ops now carry linked examples
    linked = [oid for oid, v in index["entries"].items() if v["examples"]]
    assert linked, "no op got an example cross-link — api_used linking is broken"
    # every example is indexed
    assert len(index["example_tokens"]) == len(examples), (len(index["example_tokens"]), len(examples))
    print(f"PASS crosslinks + no-loss: 523 ops enriched, {len(linked)} ops linked to examples")


def test_enrich_keywords_bridges_entry():
    # A revolve-like entry should pick up the 'turn/lathe' designer synonyms in its keywords.
    entry = {"id": "Solid.revolve", "name": "revolve", "summary": "Revolve a shape.",
             "category": "3D Operations", "keywords": ["revolve"]}
    kw = kb_enrich.enrich_keywords(entry)
    assert "turn" in kw and "lathe" in kw, kw
    print("PASS entry enrichment: a revolve op gains turn/lathe designer synonyms")


if __name__ == "__main__":
    test_no_object_hardcoding_guard()
    test_normalization_deterministic()
    test_concept_bridge_designer_to_api()
    test_crosslinks_and_no_loss()
    test_enrich_keywords_bridges_entry()
    print("\nALL kb_enrich tests passed.")
