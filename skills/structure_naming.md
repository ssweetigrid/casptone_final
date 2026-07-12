# SKILL: structure naming (for Proven Structure Memory)

Use stable **role names** on steps and `part=` groups so the host can extract a topology
graph after Geometry OK. This does not change geometry — only naming discipline.

## Preferred role names
`seat`, `backrest`, `leg`, `armrest`, `hub`, `base`, `column`, `gas_lift`, `caster`,
`wheel`, `axle`, `blade`, `handle`, `body`, `shell`, `frame`, `fork`, `impeller`, `bore`

## Rules
1. Repeated instances: `leg_fl`, `leg_fr`, … or one feature + `pattern` (prefer pattern for fused repeats).
2. `part=` group name should match the role family (`part: "seat"`, not `part: "p1"`).
3. Prefer relational `attach` / `compile_joints` so mates become graph edges (not only absolute XYZ).
4. Freeform `custom` steps: still give a role `name`/`part` (e.g. `body`, `shell`) — never leave blank.
5. If a STRUCTURE SEED listed `USED_FROM card_id=…`, copy that line into `assumptions` on FINAL.

## Do not
- Invent material/use-case labels as geometry (wood, supports human) — host ignores them.
- Copy freeform `code_sketch` from memory; re-author for this request via freeform skill / contours.
