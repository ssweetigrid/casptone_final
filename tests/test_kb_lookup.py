"""
Offline test for the ONE-CALL lookup (Task 4): cadquery_lookup returns ops (exact signatures) +
worked example code + selector grammar in a single call, never empty; it is registered as an MCP
tool; and the load-on-demand freeform skill teaches the general operation-decomposition + the
one-call fast path. No MCP server process / LLM needed (a fake MCP captures registration).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "cadquery_kb_pack" / "tools"))

from cadquery_kb_tools import KB, register  # noqa: E402

_KB = str(ROOT / "cadquery_kb_pack" / "knowledge" / "cadquery_kb.json")


class _FakeMCP:
    """Captures @mcp.tool()-decorated functions without a real MCP server."""
    def __init__(self):
        self.tools = {}

    def tool(self):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def test_lookup_one_call_payload():
    kb = KB(_KB)
    r = kb.lookup("revolve a profile into a turned body")
    assert r["ops"], f"lookup must return ops: {r}"
    assert all("signature" in op for op in r["ops"]), r["ops"][0]
    assert "selectors" in r and ">Z" in r["selectors"], r.get("selectors")
    assert "note" in r
    # the synonym bridge should make a revolve-family op present
    ids = " ".join(op["id"].lower() for op in r["ops"])
    assert "revolve" in ids, ids
    print("PASS lookup: one call returns ops(+signatures) + selectors + note, synonym-bridged")


def test_lookup_never_empty():
    kb = KB(_KB)
    r = kb.lookup("spoon")  # object word -> still returns workhorse ops, never empty
    assert r["ops"], f"lookup must never be empty: {r}"
    assert "selectors" in r
    print("PASS lookup: never empty even for an object-word query")


def test_lookup_registered_as_mcp_tool():
    fake = _FakeMCP()
    register(fake, kb_path=_KB)
    assert "cadquery_lookup" in fake.tools, sorted(fake.tools)
    # and the other four remain
    for t in ("cadquery_search", "cadquery_doc", "cadquery_example", "cadquery_browse"):
        assert t in fake.tools, (t, sorted(fake.tools))
    # calling the registered tool works and returns the one-call payload
    out = fake.tools["cadquery_lookup"]("hollow shell")
    assert out["ops"] and "selectors" in out, out
    print("PASS registration: cadquery_lookup registered alongside the 4 existing KB tools")


def test_freeform_skill_teaches_lookup_and_decomposition():
    skill = (ROOT / "skills" / "freeform.md").read_text(encoding="utf-8")
    assert "cadquery_lookup" in skill, "freeform skill must point to the one-call lookup"
    assert "GEOMETRIC OPERATION" in skill, "freeform skill must teach operation-decomposition"
    print("PASS freeform skill: teaches operation-decomposition + the one-call lookup fast path")


if __name__ == "__main__":
    test_lookup_one_call_payload()
    test_lookup_never_empty()
    test_lookup_registered_as_mcp_tool()
    test_freeform_skill_teaches_lookup_and_decomposition()
    print("\nALL kb lookup tests passed.")
