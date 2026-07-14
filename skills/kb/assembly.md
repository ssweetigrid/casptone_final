# Assembly

A multi-part design is one product, not a pile of solids.

## Kinds

| Kind | Meaning |
|------|---------|
| **assembly** | Several named rigid parts that **touch** as one contact-connected cluster |
| **single_solid** | One fused, connected body (monolithic) |

Default multi-part products (chair, lamp, vehicle concept) to **assembly**.

## Rules

1. **One rigid body → one part name.** Do not hide islands under a single label.
2. **Contact cluster.** Every part reaches the others through mates / contact (or intentional insertion).
3. **Fuse is precious.** Prefer mates over melting many curved bodies with booleans.
4. **Deep burial ≠ contact.** Flush touch and deliberate insertions are fine; partial “dug inside” is not.

## Failure patterns

| Symptom | Meaning |
|---------|---------|
| Bag-of-parts | Many islands under one part name |
| Floating cluster | Sub-assembly never mated to the main body |
| Boolean thrash | Fusing what should stay an assembly |

## Do not

- Dump all features under `part: "all"`.
- Force one solid when the product is naturally multi-body.
