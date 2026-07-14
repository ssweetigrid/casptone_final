# Joints

How rigid parts meet. Prefer topology (mates + construction nodes) over guessed coordinates.

## When

Multi-part products: frames, furniture, wheels/axles, handles, peg-in-hole, stacked assemblies.

## Mate types

| Type | You specify | Intent |
|------|-------------|--------|
| **flush** | Two parts + face anchors | Face-to-face contact (seat on column) |
| **member** | Two nodes + radius | Straight tube/rod between points; orientation derived |
| **coaxial** | Point + axis + parts | Share a centerline (shaft + wheel) |
| **point** | Point + parts | Centers meet |
| **insertion** | Pair of parts | Controlled overlap allowed (peg in hole) |

## Rules

1. Layout first, then refine local shape.
2. Every free body needs a mate chain into the main product.
3. Insertion is not a flush failure — do not “pull flush” a wheel off its axle.
4. Prefer assembly-by-contact for multi-rigid-body designs; fuse only when truly monolithic.

## Do not

- Invent tube orientation by hand when a member between two nodes exists.
- Place multi-part layout with guessed absolute coordinates when a mate exists.
