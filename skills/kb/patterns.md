# Patterns

Repeated features without hand-placing every copy.

## When

Bolt circles, impeller blades, gear teeth, cooling fins, radial leg bases, linear rib arrays.

## Two cases

| Case | Use | How |
|------|-----|-----|
| **A — fused / cut into one body** | Hub + N blades, gear + teeth | One feature + **linear** or **radial** pattern; operation joins or cuts into the solid |
| **B — separate mated parts** | Caster per leg, per-instance mates | One explicit step per copy, each mated to its target |

## Rules

1. Case A: never use a pattern to spawn free-floating islands that must stay separate.
2. Case B: do not pattern a body you still need to mate per-instance.
3. Radial: place the base feature off-axis; pattern orbits it around a center.
4. Linear: constant step vector for rows and arrays.

## Do not

- Hand-compute `atan2` / angles for every blade or tooth.
- Label N disconnected solids as one part and call it a pattern.
