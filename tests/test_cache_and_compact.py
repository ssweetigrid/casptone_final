"""
Offline test for Task 6: cache-friendly prompt assembly (static framing first / per-run variable
content last, so the static prefix is byte-identical across prompts and maximises prompt-cache
hits), the trimmed structural-schema (smaller step-0 dump), and compacted agent-facing returns.
No LLM/Deno.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cadquery_kb_pack" / "tools"))

import orchestrator as orch  # noqa: E402

_MARKER = "--- THIS RUN"


def test_task_static_prefix_is_byte_identical_across_prompts():
    a = orch.generate_task_instructions("design a 2-liter metal bottle with a cap")
    b = orch.generate_task_instructions("design a 22-part ergonomic office chair",
                                        established_block="size -> 1m", reference_block="BRIEF: ...",
                                        structure_seed_block="STRUCTURE SEED\nUSED_FROM card_id=x")
    pa, pb = a.split(_MARKER)[0], b.split(_MARKER)[0]
    assert pa == pb, "static task prefix must be byte-identical across prompts (prompt-cache friendly)"
    assert len(pa) > 100, "static prefix unexpectedly tiny"
    # the per-run content lives AFTER the marker (so it never perturbs the cached prefix)
    assert "2-liter metal bottle" in a.split(_MARKER)[1]
    assert "22-part ergonomic office chair" in b.split(_MARKER)[1]
    # seed must live only in the variable half
    assert "USED_FROM card_id=x" in b.split(_MARKER)[1]
    assert "USED_FROM card_id=x" not in pa
    print("PASS cache ordering: static task prefix byte-identical; per-run content is last")


def test_schema_descriptions_trimmed():
    schema = orch._structural_schema()
    s = json.dumps(schema)
    # the verbose originals are gone; the concise forms are present; structure is intact
    assert "Obtain it by calling build_verify_render and copy it in verbatim" not in s, \
        "verbose verification_token description not trimmed"
    assert "binds `result`" in s, "concise parameters description missing"
    assert schema["properties"]["primitives_sequence"]["items"]["properties"]["operation"]["enum"] == \
        ["join", "cut", "intersect", "new"], "schema structure/enums must be intact after trimming"
    assert len(s) < 4500, f"structural schema serialized is {len(s)} chars (step-0 dump too big)"
    print(f"PASS schema trimmed ({len(s)} chars) with structure/enums intact")


def test_doc_return_is_compact():
    from cadquery_kb_tools import KB
    kb = KB(str(ROOT / "cadquery_kb_pack" / "knowledge" / "cadquery_kb.json"))
    d = kb.doc(kb.api[0]["id"])
    assert "keywords" not in d, "doc() must omit the search-internal keywords field"
    assert "signature" in d and "summary" in d, "doc() must still carry the useful fields"
    print("PASS doc() return is compact (no internal keywords; signature/summary kept)")


if __name__ == "__main__":
    test_task_static_prefix_is_byte_identical_across_prompts()
    test_schema_descriptions_trimmed()
    test_doc_return_is_compact()
    print("\nALL cache/compact tests passed.")
