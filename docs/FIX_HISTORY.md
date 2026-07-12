# ForgeCAD Fix History

This is the canonical history of the major fix waves landed so far. The repo already contains
phase-specific notes and diagnosis documents; this file is the single place to read when you want
the sequence of changes, the reason behind each one, and the effect it had on the platform.

The pattern across every wave is the same:
- identify the failing behavior from logs and code,
- move the correctness rule into host-owned code when the agent could not be trusted to follow a prompt,
- keep the agent as the proposer, not the authority,
- verify the change against a real regression test or run artifact.

## 2026-06-24 to 2026-06-25 - Phase 0, make the deterministic spine unskippable

What broke:
- The agent FINAL'd plans without calling `validate_plan`, `build_verify_render`, or even reading the primitive library.
- The sandbox could not safely validate plans in-loop by itself, so invented primitives survived too long.

What changed:
- Added a host-side validation oracle so the same schema used after FINAL can be checked before FINAL.
- Made verification tokens mandatory and unforgeable, with the secret held only by the host.
- Tightened the tool boundary so the agent plans, but host code builds and verifies.

Why:
- Prompt threats were not changing behavior.
- Structural enforcement was the only way to make verification unavoidable.

Effect:
- Tokenless or forged FINALs are rejected by construction.
- Primitive/schema mistakes are caught earlier and with real error messages.
- The deterministic spine became the default path, not an optional one.

Representative docs:
- [docs/CHANGES_phase0.md](CHANGES_phase0.md)
- [docs/DIAGNOSIS_AND_FIX.md](DIAGNOSIS_AND_FIX.md)

## 2026-06-25 - Phase 1, coherent-object verification and visual grounding

What broke:
- The agent could satisfy geometry checks with a blob that no longer looked like the requested object.
- Assemblies and declared sizes were being judged without an explicit visual notion of intent.

What changed:
- Added a host-side vision critic that grades the render against the immutable intent.
- Promoted `trust_tier` to distinguish geometrically sound-but-review-needed output from certified output.
- Made the token represent a sound and coherent object that also clears the visual bar when the hard gate is enabled.

Why:
- A correct shape in the abstract is not enough if it is visually the wrong object.
- The platform needed a way to reject a blob without weakening the deterministic battery.

Effect:
- The model can no longer "win" by simplifying the shape into a generic fused lump when the visual gate is active.
- The host can surface actionable visual feedback instead of silent failure.

Representative docs:
- [docs/CHANGES_phase1.md](CHANGES_phase1.md)
- [docs/CHANGES_phase1b.md](CHANGES_phase1b.md)

## 2026-06-25 - Phase 2, contact-preserving mates and prescriptive connectivity diagnostics

What broke:
- Parts were floating because absolute coordinates were guessed instead of planned.
- Some attachments slid parts off the mating face, creating accidental gaps.
- Connectivity failures were reported in a way that did not help the next repair step.

What changed:
- Made `attach` the primary way to connect parts, with flush face mates derived by the kernel.
- Made `attach.offset` an in-plane slide, and `gap` the explicit way to separate mated parts.
- Added prescriptive diagnostics that name the disconnected part and the nearest useful target in the main cluster.
- Added visual inspection on connectivity failures so the agent gets a render-grounded description.

Why:
- Exact 3D connectivity is hard to infer blind from coordinates.
- The repair loop needed concrete, local guidance instead of vague failure text.

Effect:
- Assemblies can be reasoned about as connections instead of guessed coordinates.
- The agent gets a better repair target when a part floats or a mate is broken.

Representative docs:
- [docs/CHANGES_phase2.md](CHANGES_phase2.md)

## 2026-06-26 to 2026-06-30 - Phase 3/4, reliable delivery and freeform CadQuery fallback

What broke:
- A run could fail late and still leave nothing useful behind.
- Custom CadQuery code and KB-backed freeform planning were not cleanly separated from primitive-first planning.
- The KB was being treated as static prose instead of a usable lookup path.

What changed:
- Added best-candidate checkpointing so a sound run can still be delivered even if the agent never FINALs.
- Added the CadQuery KB bridge and freeform planning path for shapes that primitives do not cover.
- Reworked host MCP helpers and skills so the agent can look up recipes and docs on demand.

Why:
- A usable platform should surface the best sound artifact, not erase it because the finalization path failed.
- Freeform shapes need a documented escape hatch that is still grounded in the host KB.

Effect:
- The platform became much harder to end in a "nothing delivered" state.
- Primitive-first planning stayed intact, but the agent gained a general KB-backed fallback for non-primitive shapes.

Representative docs:
- [docs/CHANGES_phase3.md](CHANGES_phase3.md)
- [docs/CHANGES_phase4.md](CHANGES_phase4.md)
- [docs/PHASE2_BUILD_VERIFY.md](PHASE2_BUILD_VERIFY.md)

## 2026-07-05 - Recipe lookup, controller ticketing, and hard visual gating

What broke:
- Fast-RLM could still choose the wrong tool flow or ignore a returned recipe/build contract.
- The KB was being used as a manual lookup source instead of a recipe source that converts intent into action.
- Visual review was still advisory in places where reference-backed runs needed a hard gate.

What changed:
- Added a host-owned recipe plan and work-order path so the platform can ask for intent-to-operations translation explicitly.
- Added controller tickets so complex/reference-backed runs must go through the host-owned design path before build.
- Enabled the hard visual gate for complex/reference-backed runs so token issuance depends on visual intent, not geometry alone.

Why:
- The model could not be trusted to route itself into the right planning mode just because the prompt said so.
- The platform needed a stronger bridge from intent to exact operations, without hardcoding object-specific recipes.

Effect:
- Complex runs now have a more structured bridge from intent to operations.
- The controller ticket makes the host the authority for complex build paths.
- Visual rejection is no longer just advisory when the run is explicitly grounded in a reference or form brief.

Representative docs:
- [docs/CHANGES_v5.md](CHANGES_v5.md)
- [docs/CHANGES_phase6.md](CHANGES_phase6.md)

## 2026-07-05 to 2026-07-06 - Latest salvage and ranking corrections

What broke:
- A rejected FINAL plan could still be salvaged as if it were trustworthy.
- The checkpoint tie-breaker could prefer a later, worse-looking candidate merely because it was later.
- No-progress advice could still sound like it was authorizing an unverified FINAL.

What changed:
- Split checkpoint promotion from rejected-plan salvage; only host-banked checkpoints are promoted by default.
- Added same-rank visual selection scoring so a better visual candidate cannot be displaced by a worse one.
- Removed the "FINAL your best candidate" escape hatch from no-progress guidance.

Why:
- The host must not turn an untrusted fallback plan into a normal deliverable.
- Ranking should preserve the best observed candidate, not merely the newest one.

Effect:
- A tokenless fallback FINAL no longer gets turned into an apparently legitimate best-effort model.
- The best visual checkpoint is retained when candidates tie on trust rank.
- The retry guidance now preserves the token contract instead of undermining it.

Representative evidence:
- Latest Mini Cooper run: `logs/geometry_planning_2026-07-05T10-33-36-870Z.jsonl`
- Best-effort artifact review: `renders/forgecad-ui-1783247596/besteffort_Mini_Cooper_Convertible_Desktop_Model.png`

## How the history is organized

- `CHANGES_phase0.md` through `CHANGES_phase6.md` keep the original phase-by-phase notes.
- `DIAGNOSIS_AND_FIX.md` keeps the run-driven explanation of earlier root causes.
- `FIX_HISTORY.md` is the master log that links the waves together in one place.
- `FIXES.md` is now only the index that points here.

## What this history is for

Use it when you need to answer:
- what changed,
- why it changed,
- what user-visible behavior changed,
- what part of the host/agent boundary was moved into deterministic code.

If a future fix lands, append a new wave here and keep the existing phase notes as the detailed archive.
