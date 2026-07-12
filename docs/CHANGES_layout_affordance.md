# Layout-first agent contract (affordance) — 2026-07

## Why
Across helicopter / impeller / bicycle runs, host layout tools (`compile_joints`, `compile_member`)
were called **0 times**. The model optimized for geom PASS via attach thrash, box blades, or
reinventing tube placement inside `custom` code_sketch. Skills/docstrings did not make the correct
path discoverable (and one docstring claimed `swept_circle` when the host emits host-oriented
cylinders).

## What changed (no hardcoding, no weaker gates)
1. **MCP docstrings** — `load_skill` lists `joints`; `compile_member` / `compile_joints` / `build_verify_render` tell the truth and prefer host layout for multi-body.
2. **`skills/core.md`** — Path M (multi-body layout-first) vs Path S (radial single solid); helpers for joints next to `build_verify`.
3. **`skills/joints.md` / `assembly.md`** — joints as default multi-part layout; children = local solids only.
4. **`orchestrator.generate_task_instructions`** — same helpers + layout-first bullet (cache-friendly static prefix).
5. **`geometry_server._record_and_advise`** — on structure/connectivity FAILs, append general LAYOUT guidance (attach / compile_joints).

## Tests
`python tests/test_layout_affordance.py`

## Related
- Acceptance integrity: `CHANGES_acceptance.md`
- Joint compiler: `CHANGES_joints.md`
