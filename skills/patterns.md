# SKILL: repeated features — patterns & radial arrays (loaded on demand)

Load this when a design repeats a feature (bolt-hole circle, cooling fins, ribs, gear teeth,
impeller blades, a star-shaped leg base). It tells you WHICH mechanism to use so you never
hand-compute the trig for repeated geometry.

## Two cases — pick by whether the copies FUSE/CUT or stay SEPARATE

### A. Repeated feature FUSED INTO / CUT FROM one body -> use a `pattern`
Add a `pattern` to the ONE step that defines the feature; the kernel computes every transform:
- `pattern: {kind:"linear", count:N, step:[dx,dy,dz]}` — N copies, each offset by `step`.
- `pattern: {kind:"radial", count:N, axis:"z", center:[x,y,z], sweep_deg:360}` — N copies spread
  around the axis; place the base feature off-axis (via `position`) and the kernel orbits it.
A patterned feature MUST fuse/cut into a body — its `operation` is `join`/`cut`/`intersect` (never
`new`). The schema REJECTS `pattern` + `operation:"new"`.

This is the path for a MONOLITHIC `single_solid` with repeated features fused in (impeller hub +
N blades, gear + teeth, fan + vanes): build the core (e.g. a `revolved_profile` hub), cut the bore
(`cylinder` + `cut`), then ONE feature step (e.g. a `twisted_loft` blade) carrying a RADIAL
`pattern` with `operation:"join"` — the kernel rotates + FUSES all N copies into ONE connected body.

### B. Repeated SEPARATE parts that each CONNECT to other parts -> one explicit step per copy
For genuinely separate bodies that must mate per-instance to other parts (five casters on five
legs, spokes meeting a hub), do NOT use a `pattern` (a patterned body cannot be reliably mated
per-instance). Instead emit ONE explicit step per copy, each `attach`-ed to its specific target
(caster_1 -> leg_1, caster_2 -> leg_2, ...).

To radiate N separate connected arms (a 5-star chair base, spokes, fan blades made of separate
parts): emit one step per arm, each with `rotation:[0,0,k*360/N]` and the SAME
`attach.offset:[R,0,0]`. The offset is expressed in the part's OWN rotated frame, so the kernel
rotates it and each arm radiates out by R and touches the hub. Any sub-part riding on an arm (a
caster on a leg) gets the SAME rotation as its arm so it follows.

## Rule of thumb
- One fused/cut body with a repeated feature -> `pattern` (A).
- Several separate parts that mate to others -> explicit per-copy steps with `attach` (B).
