# Joint-centric layout compile (capability upgrade)

## Why
Across recent planning logs (not one product), the dominant multi-part failure classes were:

| Class | ~share of recent runs | Examples |
|-------|----------------------|----------|
| disconnect / floating parts | very common | chairs, cars, mugs, stands |
| mid-range burial (mating gate) | common on wheels/pegs/handles | bike, mini cooper, mug, laptop stand |
| hand-rolled tube Euler | complex frames | bicycle `get_tube`/`atan2`, car frames |
| boolean fuse fragility | multi-body fuse | car, mug, bike |
| schema/forbidden thrash | long runs | re-submit identical plans |

Individual **local** solids were often fine (primitives + freeform). The gap was **global layout**: how parts meet in space. CadQuery KB helps local freeform APIs; it does not own world placement.

## What we added
Host-owned **joint algebra** + tools (general, not product templates):

1. `schemas/joints.py` — joint IR: `flush | member | coaxial | point | insertion`
2. `cad_kernel/joint_compile.py` — `compile_joints`, `compile_member`, `diagnose_joints`, insertion pair extract
3. MCP (`host_tools`): `validate_joints`, `compile_joints`, `compile_member`
4. `verify.py` — declared insertion pairs skip mid-range burial FAIL (still contact-connected)
5. `geometry_server.py` — `joint_reports`, `part_frames`, `pair_gaps` on verify when plan has `_joints`
6. `skills/joints.md` + pointer in `skills/core.md`

## Contract
- RLM authors **intent** (which parts meet, joint type, nodes, axis enums, radii).
- Host computes **poses** (member orientation, coaxial placement).
- Feedback names **joints**, not only prose vision.
- Legacy `attach` / absolute plans still work (chairs, simple stacks).

## Tests
`python tests/test_joint_compile.py` (24/24) + mates regression still green.

## Related
UI/Temporal visualization and honesty fixes: [`CHANGES_ui.md`](./CHANGES_ui.md).
