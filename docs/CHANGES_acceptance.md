# Acceptance integrity (close bag-of-parts PASS) — 2026-07

## Why
Run `forgecad-ui-1783682960` (Standard Adult Bicycle) exported with `outcome=accepted` /
`final_verdict=PASS` while the mesh had **18 disconnected components**. Fidelity had already
said the form was wrong (advisory). Joint tools were unused; all features shared `part="bicycle"`.

**Root cause:** assembly coherence only sees **part-groups**. One group → contact graph size 1 →
always “coherent,” even if that group is a bag of floating solids.

## Fix (host gates, not prompts)

1. **`verify_assembly_coherence`** — each part mesh must have `components == 1` (no islands inside a part).
2. **`verify_solid`** — if `assembly_kind=assembly` but ≤1 part group, **reclassify** to single-body
   checks (`component_count == 1`) and flag `assembly_structure` when islands remain.
3. **`geometry_server`** — `trust_tier=certified` never when fidelity rejects form (token may still
   mint on geom for delivery as `needs_review`).

## Tests
`python tests/test_acceptance_integrity.py` — includes replay of the bike FINAL from the run log.

## Related
- Joint layout: [`CHANGES_joints.md`](./CHANGES_joints.md)
- UI: [`CHANGES_ui.md`](./CHANGES_ui.md)
