"""
build_kb_index.py — dump the GENERAL enrichment index as an additive sidecar next to the KB.

The source cadquery_kb.json is read-only and preserved byte-for-byte; this only WRITES
cadquery_kb_index.json (normalized keywords + concept tags + op<->example cross-links). Retrieval
(cadquery_kb_tools.KB) computes the same index at load time, so this sidecar is for inspection /
optional caching — it can never make the KB and the index drift.

Usage:  python build_kb_index.py            # writes ../knowledge/cadquery_kb_index.json
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import kb_enrich  # noqa: E402

_KB = os.path.join(os.path.dirname(__file__), "..", "knowledge", "cadquery_kb.json")
_OUT = os.path.join(os.path.dirname(__file__), "..", "knowledge", "cadquery_kb_index.json")


def main():
    kb_path = sys.argv[1] if len(sys.argv) > 1 else _KB
    out_path = sys.argv[2] if len(sys.argv) > 2 else _OUT
    data = json.load(open(kb_path, encoding="utf-8"))
    api, examples = data["api"], data["examples"]
    index = kb_enrich.build_index(api, examples)
    json.dump(index, open(out_path, "w", encoding="utf-8"), indent=1, sort_keys=True)
    linked = sum(1 for v in index["entries"].values() if v["examples"])
    print(f"WROTE {out_path}")
    print(f"  api entries enriched: {len(index['entries'])}")
    print(f"  ops cross-linked to >=1 example: {linked}")
    print(f"  examples indexed: {len(index['example_tokens'])}")
    print(f"  concept clusters: {len(index['concept_clusters'])}")


if __name__ == "__main__":
    main()
