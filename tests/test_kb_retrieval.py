"""
Offline test for the GENERAL query-time retrieval upgrade (Task 3): BM25 + concept expansion +
structural op<->example links + the NEVER-empty contract. The exact failure proven in the logs
(cadquery_search('spoon') -> {"api":[],"examples":[]}) must no longer happen. No embeddings/LLM.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cadquery_kb_pack" / "tools"))

from cadquery_kb_tools import KB  # noqa: E402

_KB = str(ROOT / "cadquery_kb_pack" / "knowledge" / "cadquery_kb.json")


def test_never_empty_on_object_word():
    kb = KB(_KB)
    # The exact log failure: an OBJECT word with no API vocabulary. Must NOT be a dead-end.
    res = kb.search("spoon")
    assert res.get("api"), f"search('spoon') returned empty api — dead-end not fixed: {res}"
    assert "hint" in res, f"fallback must teach how to query: {res.keys()}"
    assert not (res.get("api") == [] and res.get("examples") == []), res
    print("PASS never-empty: an object-word query returns navigable guidance, not []")


def test_never_empty_on_nonsense():
    kb = KB(_KB)
    res = kb.search("qzxwvk")
    assert res.get("api"), f"nonsense query must still return workhorse ops: {res}"
    assert "hint" in res
    print("PASS never-empty: a nonsense query falls back to workhorse ops + hint")


def test_synonym_bridge_designer_to_api():
    kb = KB(_KB)
    cases = [("turn a profile into a vase", "revolve"),
             ("a hollow tube", "cylinder"),
             ("round the sharp edges", "fillet"),
             ("hollow out the body", "shell")]
    for query, expect in cases:
        res = kb.search(query, kind="api")
        ids = " ".join(h["id"].lower() for h in res.get("api", []))
        assert expect in ids, f"'{query}' should surface '{expect}', got: {ids[:200]}"
    print(f"PASS synonym bridge: {len(cases)} designer-language queries reach the right API op")


def test_structural_example_crosslink():
    kb = KB(_KB)
    # Dynamically: pick a real example, search by an op it uses, expect that example surfaced via
    # the structural link (NOT via text matching). This is what fixed the empty-examples failure.
    ex = next(x for x in kb.examples if x.get("api_used"))
    op_short = ex["api_used"][0].split(".")[-1]
    res = kb.search(op_short, kind="all")
    ex_ids = [e["id"] for e in res.get("examples", [])]
    assert ex["id"] in ex_ids, (f"example {ex['id']} using {op_short} was not surfaced by the "
                                f"structural link; got {ex_ids}")
    print(f"PASS structural example link: searching '{op_short}' surfaces example '{ex['id']}'")


def test_doc_includes_linked_examples():
    kb = KB(_KB)
    # find an op that has a linked example, assert doc() carries it
    linked_op = next((oid for oid, v in kb._index["entries"].items() if v["examples"]), None)
    assert linked_op, "no op has linked examples — crosslink broken"
    d = kb.doc(linked_op)
    assert d.get("examples"), f"doc({linked_op}) should include linked examples: {d.keys()}"
    print(f"PASS doc includes examples: doc('{linked_op}') carries {len(d['examples'])} example(s)")


def test_known_op_query_ranks_itself_first():
    kb = KB(_KB)
    # Sanity: searching an exact op name ranks that op at/near the top.
    res = kb.search("fillet", kind="api")
    top_ids = [h["id"].lower() for h in res.get("api", [])[:3]]
    assert any("fillet" in i for i in top_ids), top_ids
    print("PASS ranking sanity: an exact op-name query ranks that op in the top results")


if __name__ == "__main__":
    test_never_empty_on_object_word()
    test_never_empty_on_nonsense()
    test_synonym_bridge_designer_to_api()
    test_structural_example_crosslink()
    test_doc_includes_linked_examples()
    test_known_op_query_ranks_itself_first()
    print("\nALL kb retrieval tests passed.")
