# ForgeCAD Core — How the Engine Actually Works

This document explains **only the core CAD engine**: how a plan becomes geometry, how validation works at each layer, how parts connect, when/how the verification token is created, and **exactly what feedback the RLM receives at every stage**.

No frontend, Temporal UI, auth, billing, or gallery. If you understand this file, you understand the product’s real brain.

---

## Table of contents

1. [The one idea](#1-the-one-idea)
2. [The data object: GeometryPlan](#2-the-data-object-geometryplan)
3. [Core flow (who does what)](#3-core-flow-who-does-what)
4. [Validation layers (what is checked, where)](#4-validation-layers-what-is-checked-where)
5. [How parts get connected](#5-how-parts-get-connected)
6. [Inside `build_plan` (kernel)](#6-inside-build_plan-kernel)
7. [Verification battery](#7-verification-battery)
8. [The verification token (the key)](#8-the-verification-token-the-key)
9. [Inside one `build_verify_render` call](#9-inside-one-build_verify_render-call)
10. [Error & feedback messages to the RLM (by stage)](#10-error--feedback-messages-to-the-rlm-by-stage)
11. [What the RLM is told to do](#11-what-the-rlm-is-told-to-do)
12. [After FINAL: host gate + salvage](#12-after-final-host-gate--salvage)
13. [Worked mini-example](#13-worked-mini-example)
14. [Why the core is designed this way (short)](#14-why-the-core-is-designed-this-way-short)
15. [Appendix](#15-appendix)

---

## 1. The one idea

```
RLM (fast-rlm: Deno + Pyodide REPL)
   proposes a GeometryPlan (a Python dict)
        │
        │  MCP calls only — NEVER import cadquery
        ▼
Host (real CPython)
   builds the solid (CadQuery/OCP)
   grades it (MeshLib fixed battery)
   mints a signed verification_token on PASS
        │
        ▼
Orchestrator
   checks the token is real
   rebuilds + re-verifies authoritatively
   exports STL / STEP
```

**Rules of trust:**

| Actor | May do | Must not do |
|-------|--------|-------------|
| **RLM** | Author plan dicts, call MCP tools, reason in a stateful REPL | Run CAD, grade its own work, forge a token |
| **Host kernel** | Build, place, verify, render, mint token | Trust agent claims of “I passed” |
| **Orchestrator** | Mint secret, run RLM, authenticate token, rebuild, export | Accept FINAL without a valid token |

You cannot make a language model reliable by writing “you MUST verify” in a prompt. Reliability lives in **tools and gates**.

---

## 2. The data object: GeometryPlan

Everything the system cares about is one JSON/dict: a **GeometryPlan**.

Defined in `schemas/geometry_plan.py`, backed by primitive recipes in `schemas/primitives.json`.

### 2.1 Top-level fields

| Field | Role |
|-------|------|
| `title` | Human label |
| `assembly_kind` | `"single_solid"` = one fused body · `"assembly"` = multiple named `part`s that must touch |
| `overall_dimensions` | Declared w/l/h (informational; kernel **measures** true bbox) |
| `engineering_requirements` | Functional / thermal / structural / manufacturing lists |
| `assumptions` | Agent’s assumptions |
| `clarifications` | Q&A (orchestrator owns final values after gate) |
| `primitives_sequence` | Ordered build steps (the real geometry) |
| `contains_freeform` | Auto-set if any step is `custom` |
| `verification_token` | HMAC proof of a host PASS (added only after BVR) |

### 2.2 One step in `primitives_sequence`

| Field | Role |
|-------|------|
| `sequence_id` | Must be 1, 2, 3, … sequential |
| `name` | Stable name (used by `attach.to`) |
| `primitive_type` | Exact key from `primitives.json`, or `custom`, or modifier `fillet`/`chamfer`/`shell` |
| `parameters` | Dims for that primitive, or custom `{code_sketch, cadquery_operations, declared_dimensions, …}` |
| `operation` | `new` / `join` / `cut` / `intersect` |
| `position` / `rotation` | Absolute pose — **only** for free-floating pieces |
| `attach` | Relational mate (preferred for connected parts) |
| `pattern` | Host-computed linear/radial feature array |
| `part` | Assembly part group name (required for multi-body layout) |
| `rationale` | ≥15 chars explanation |

### 2.3 Geometry vs metadata (critical for the token)

**Geometry (builds the solid, pins the token):**

- `assembly_kind`
- Per step: `sequence_id`, `primitive_type`, `parameters`, `operation`, `position`, `rotation`, `attach`, `pattern`, `part`, `name`

**Metadata (agent may edit without invalidating a token):**

- `title`, `assumptions`, `clarifications`, `engineering_requirements`, per-step `rationale`
- `overall_dimensions` (host-owned measurement; excluded from hash)
- `verification_token` itself

If the agent changes a hole diameter after minting → token fails.  
If the agent rewords the title after minting → token still valid.

---

## 3. Core flow (who does what)

```
┌─────────────────────────────────────────────────────────────────┐
│ orchestrator.run_pipeline / run_rlm_design                      │
│  • mint run_secret = secrets.token_hex(32)                      │
│  • set FORGECAD_RUN_SECRET only on geometry_kernel env          │
│  • set FORGECAD_CHECKPOINT_FILE, INTENT, SIZE_CONSTRAINT, …     │
│  • inject skills/core.md + primitives summary into RLM          │
│  • start MCP: host_tools + geometry_kernel                      │
│  • fast_rlm.run(...) until FINAL or budget exhaust              │
└────────────────────────────┬────────────────────────────────────┘
                             │ plan dict + verification_token
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│ _host_finalize_impl                                             │
│  1. verify_token(secret, plan, token)                           │
│  2. GeometryPlan(**plan) post-check                             │
│  3. kernel.build_plan + verify_solid (authoritative)            │
│  4. export STL/STEP + handoff + cq.py                           │
│  On any fail → promote best checkpoint → besteffort_*           │
└─────────────────────────────────────────────────────────────────┘
```

**Inside the RLM loop** (repeated many times):

```
draft / patch plan
   → (optional) host_tools.validate_plan
   → (optional) host_tools.compile_joints / attach by hand
   → geometry_kernel.build_verify_render(plan)
   → read next_action + agent_card + report
   → fix geometry OR embed token + FINAL
```

There is **no host repair loop** counting retries. Termination = agent FINAL **or** budgets in `run.yaml` (`max_calls_per_subagent`, `max_global_calls`, token/money caps).

---

## 4. Validation layers (what is checked, where)

Think of validation as **onion layers**. Same full Pydantic model is used in several places so “valid in-loop / invalid after FINAL” cannot happen.

### Layer A — Structural engine schema (FINAL shape only)

| | |
|--|--|
| **When** | Agent calls `FINAL(plan)` |
| **Where** | fast-rlm engine, schema from `orchestrator._structural_schema()` |
| **What** | JSON Schema: required keys, types, enums (`assembly_kind`, `operation`, …). Requires `verification_token` to be **present** as a string |
| **What it cannot do** | HMAC authenticity (JSON Schema cannot check crypto) |
| **Feedback** | Engine rejects FINAL if structure wrong |

### Layer B — Full GeometryPlan via tool (agent-optional)

| | |
|--|--|
| **When** | Agent calls `host_tools.validate_plan(plan=P)` |
| **Where** | `tools/host_mcp.py` → `GeometryPlan(**plan)` |
| **What** | Full Pydantic: primitive types & params, attach anchors, patterns, sequential IDs, rationale length, hollow-wall sanity, custom step rules, extra fields forbidden |
| **Feedback** | ```json<br>{"valid": false, "errors": [{"location": "primitives_sequence.0.parameters.fillet_val", "message": "..."}], "valid_primitive_types": ["box", "cylinder", ..., "custom", "fillet", ...]}<br>``` |

### Layer C — Same full GeometryPlan **in every BVR** (host-enforced)

| | |
|--|--|
| **When** | First stage of `build_verify_render` |
| **Where** | `geometry_server._validate_plan_schema` |
| **What** | Identical `GeometryPlan` model as layer B |
| **Why again** | Agent can skip `validate_plan`; BVR must still refuse un-FINAL-able plans before spending a build |
| **Feedback** | See [§10 validate stage](#stage-1--schema-validate) |

### Layer D — Joint graph schema

| | |
|--|--|
| **When** | `validate_joints` / before `compile_joints` |
| **Where** | `schemas/joints.py` via `host_tools` |
| **What** | Joint types: `flush` \| `member` \| `coaxial` \| `point` \| `insertion`; part defs; nodes |
| **Feedback** | `{ok, errors, warnings, normalized_joints, …}` |

### Layer E — Custom CadQuery lint (pre-build)

| | |
|--|--|
| **When** | Building a `custom` step |
| **Where** | `cad_kernel/cq_lint.py` inside kernel |
| **What** | Invented methods (`Workplane.taper`), always-wrong verbs, KB hints |
| **Feedback** | Surfaces as that step’s build error (fast fail before full OCC work when possible) |

### Layer F — Build errors

| | |
|--|--|
| **When** | `kernel.build_plan` fails mid-step |
| **What** | Bad attach target, attach cycle, boolean failure, empty `code_sketch`, dim audit, etc. |
| **Feedback** | See [§10 build stage](#stage-2--build) |

### Layer G — Verify battery (the verdict)

| | |
|--|--|
| **When** | After successful build |
| **Where** | `cad_kernel/verify.py` → `verify_solid` |
| **What** | Fixed MeshLib checks — agent cannot choose or skip |
| **Feedback** | `verdict`, `report.checks[]`, `localized_fix` |

### Layer H — Form critic (perceptual, not geometry)

| | |
|--|--|
| **When** | After geometry PASS (render exists) |
| **Where** | `cad_kernel/fidelity.py` → `critique` |
| **What** | “Does it look like the intent / reference?” |
| **Effect on token** | Default: **does not block token** (`refine_first`). Sets `trust_tier`, `auto_final_ok`, form text in `next_action` |
| **Hard mode** | `FORGECAD_FORM_FINAL_POLICY=hard` withholds token if form rejects |

### Layer I — Post-FINAL host gate

| | |
|--|--|
| **When** | After RLM exits with a FINAL plan |
| **Where** | `orchestrator._host_finalize_impl` |
| **What** | 1) `attestation.verify_token` 2) full GeometryPlan again 3) authoritative `build_plan` + `verify_solid` |
| **Feedback** | Not to RLM (session over). On fail: salvage best checkpoint if any |

### GeometryPlan rules that often trip the model

From `schemas/geometry_plan.py` validators:

| Rule | Error idea |
|------|------------|
| Sequence IDs 1..N | Must start at 1, no gaps/duplicates |
| Rationale ≥ 15 chars | Too short → schema fail |
| Unknown primitive | Must be registry key or `custom` |
| `extra` fields on params | Forbidden |
| Pattern + `operation: new` | Forbidden — pattern must `join`/`cut`/`intersect` |
| Attach anchors | Faces only on distinct axes (`top|bottom` invalid) |
| Hollow cylinder | `inner_radius < outer_radius` |
| Fillet/chamfer size | Must be &lt; half min dimension |
| Custom empty code | Invalid custom step |

---

## 5. How parts get connected

The model is **blind in 3D**. Absolute coordinates for mates fail constantly. The host owns placement math.

### 5.1 Two assembly modes

| `assembly_kind` | Kernel behavior | Verify expects |
|-----------------|-----------------|----------------|
| **`single_solid`** | All steps fold with booleans into **one** body | Exactly 1 connected component, watertight, no self-intersection |
| **`assembly`** | Steps group by `part` name; fold **within** each part; parts stay separate solids | Each part sound + all parts form **one contact-connected cluster** + no illegal interpenetration |

**Bag of parts:** dumping many islands under one `part="bicycle"` is a **vacuous assembly**. Host reclassifies to single-body checks → `assembly_structure` / `component_count` fail.

### 5.2 `attach` — relational mate (primary)

```python
"attach": {
  "to": "column",           # target step name OR sequence_id OR part group name
  "at": "top",              # anchor on TARGET
  "my_anchor": "bottom",    # anchor on THIS piece (default = opposite of `at`)
  "gap": 0.0,               # along mate normal; 0 = touch (kernel may use -0.1 for join fuzzy)
  "offset": [10, 0, 0]      # in-plane slide AFTER mate (cannot lift off face)
}
```

**Anchor grammar** (`kernel._anchor_point` — from **bounding box**, not fragile face picks):

| Spec | Meaning |
|------|---------|
| `top` / `bottom` / `left` / `right` / `front` / `back` | Face center of bbox |
| `top|front` | Edge midpoint |
| `top|front|right` | Corner |
| `center` | Bbox centroid |

**Resolution algorithm** (`kernel.build_plan` → `resolve`):

1. Build raw solid (local rotation only if attaching).
2. Resolve target first (cycle → `ValueError: attach cycle involving step N`).
3. `target_point = anchor(target, at) + normal(at) * gap`
4. Translate so `my_anchor` of this piece lands on `target_point`.
5. Apply `position` + `attach.offset` as a **slide**:
   - First rotate slide by the step’s `rotation` (so radial “out” rotates with the part).
   - Then **project out** the mate-normal component (slide only **across** the face — never lifts off).

**Intentional spacing along the normal** uses `gap`, not `offset`.

### 5.3 Flush snap (intent enforcement)

After placement for assemblies, `verify.snap_assembly_to_contact`:

- Only parts that **declared** `attach.to` with contact intent
- If surfaces don’t touch, translate along true contact normal to flush
- **Never** moves absolute-position-only parts
- Fail-open (errors leave geometry unchanged)
- Surfaced to agent as:  
  `NOTE: N part(s) were auto-snapped to their declared attach target(s)…`

So `attach` is a **host guarantee**, not a polite convention.

### 5.4 Joint compile (layout for multi-body)

Agent authors **intent**; host emits poses.

| Joint type | Meaning | Host expansion |
|------------|---------|----------------|
| `flush` | Face mate A onto B | → `attach` steps |
| `member` | Tube/rod between two nodes | → cylinder with **host** position+rotation (no agent Euler) |
| `coaxial` | Share an axis through a point | → absolute poses |
| `point` | Centers meet | → absolute poses |
| `insertion` | Controlled overlap allowed | → placement + flag pair for mating-gate exemption |

Tools:

- `host_tools.validate_joints(parts, joints, nodes)`
- `host_tools.compile_member(from_pt, to_pt, radius, …)`
- `host_tools.compile_joints(…)` → full `GeometryPlan` with `_joints` meta for later joint reports

On verify FAIL with joints meta, BVR prepends:

```
JOINT REPORTS (fix these named joints, then recompile_joints / rebuild):
JOINT 'axle_wheel' (coaxial): ...
```

### 5.5 Patterns (features into one body)

```python
"pattern": {
  "kind": "radial",   # or "linear"
  "count": 8,
  "axis": "z",
  "center": [0, 0, 0],
  "sweep_deg": 360
  # linear uses "step": [dx,dy,dz]
}
```

- Kernel computes transforms (`kernel._pattern_copies`).
- Operation **must** be `join`/`cut`/`intersect` (fuse into a body).
- Separate free bodies (e.g. 5 casters) = explicit steps + attach, **not** pattern with `operation: new`.

### 5.6 Absolute position

```python
"position": [x, y, z], "rotation": [rx, ry, rz]
```

Only for intentionally free-floating bodies. Connected parts **must** use attach/joints.

### 5.7 Failure modes → check names

| Bad layout | Check that fails |
|------------|------------------|
| Part floats away | `assembly_coherent` (isolated_parts + gap_mm + attach hint) |
| Many islands under one `part` | `parts_sound` (multi-component) or vacuous → `assembly_structure` / `component_count` |
| Wheel dug into body | `no_interpenetration` |
| Intended peg-in-hole | Declare `insertion` joint so mid-range burial is allowed |
| Fuse of thin curved pieces fails | `build_failure` / GeometryCombineError → prefer assembly+attach |

---

## 6. Inside `build_plan` (kernel)

File: `cad_kernel/kernel.py` → `build_plan(plan)`.

### 6.1 Order of work

1. Sort steps by `sequence_id`.
2. **Build each solid:**
   - Primitive: fill defaults from `primitives.json`, `eval` trusted CadQuery **template** (no LLM code).
   - Contour helpers: loft/sweep/revolve/twisted_loft via injected host functions.
   - Custom: `cq_lint` → subprocess `_custom_runner.py` → BREP import (timeout, binds `result` or last CQ object).
   - Modifier steps (`fillet`/`chamfer`/`shell`): no solid yet; applied during fold.
3. **Place:** absolute or attach-resolve (see §5).
4. **Expand patterns** into multiple instances.
5. **Fold / combine:**
   - `single_solid`: one running solid with join/cut/intersect + robust boolean escalation.
   - `assembly`: fold per `part`, keep `part_solids` map; optional snap-to-contact.
6. **Fusion audit** for single_solid (volume floor for `no_dropped_body`).
7. Return `{ok, solid, steps, failed_step?, meta}` where `meta` has `part_solids`, `part_count`, `build_trace`, `snapped`, `fusion_audit`.

### 6.2 Robust boolean

OpenCascade booleans are fragile on sweeps/lofts. Kernel:

- Heals shapes
- Escalates fuzzy tolerance
- May raise `GeometryCombineError` with a **design-level** message (not raw `Null TopoDS_Shape`)

Agent feedback then steers to assembly+attach or thicker solids (see fuse thrash in §10).

---

## 7. Verification battery

File: `cad_kernel/verify.py` → `verify_solid(...)`.

Agent never chooses these checks. Result shape:

```python
{
  "verdict": "PASS" | "FAIL",
  "facts_pass": bool,
  "checks": [{"name": str, "passed": bool, "detail": str}, ...],
  "measurements": {...},
  "measured_bbox": [w, l, h],
  "localized_fix": "check1: detail; check2: detail" | None,
  "coherence": {...},   # assembly only
  "bbox_note": "..."    # informational only — never gates verdict
}
```

### 7.1 Single solid (and vacuous one-part “assembly”)

| Check | Pass condition |
|-------|----------------|
| `positive_volume` | volume &gt; 0 |
| `watertight` | closed mesh |
| `component_count` | components == expected (usually 1) |
| `no_self_intersections` | zero self-colliding triangles |
| `no_dropped_body` | fused volume ≥ largest additive body − cuts (when fusion_audit applicable) |
| `size_envelope` | max extent ≤ user-stated cap (only if `FORGECAD_SIZE_CONSTRAINT` set) |
| `assembly_structure` | only when vacuous assembly reclassified |

### 7.2 Real multi-part assembly

| Check | Pass condition |
|-------|----------------|
| `positive_volume` | combined compound has volume |
| `parts_sound` | every part: volume&gt;0, watertight, no self-int, **exactly 1 component** |
| `assembly_coherent` | contact graph is one cluster (surface touch within eps **or** volume overlap) |
| `no_interpenetration` | no mid-range burial unless declared insertion |
| `size_envelope` | same as above if constraint set |

**Mating classification** (pairwise overlap fraction of smaller part):

| Fraction | Treatment |
|----------|-----------|
| Tiny | Flush contact — OK |
| Mid-range (e.g. 5–90%) | **FAIL** unless insertion joint declared |
| High containment | Treated as intended insertion — OK |

Isolated-part feedback example (in check detail / coherence):

> attach `'caster_1'` to `'leg_1'` (the nearest part of the main body) … or close the 48.2mm gap

---

## 8. The verification token (the key)

Files: `cad_kernel/attestation.py` + mint site in `geometry_server.py` + gate in `orchestrator.py`.

### 8.1 When the secret is created

In `orchestrator` when starting a run:

```python
run_secret = secrets.token_hex(32)   # 64 hex chars
```

Injected **only** into geometry_kernel child env:

```python
geom_env = {
  "FORGECAD_RUN_SECRET": run_secret,
  "FORGECAD_CHECKPOINT_FILE": checkpoint_path,
  "FORGECAD_INTENT": json.dumps({"prompt": ..., "clarifications": ...}),
  # optional: REFERENCE_IMAGE, FORM_BRIEF, SIZE_CONSTRAINT, VISION_MODEL, …
}
```

**Never** put in the RLM REPL `env_variables`. Model cannot read the secret.

### 8.2 When the token is minted

Only inside successful geom path of `_build_verify_render_impl`:

```
geom_pass == True
  AND secret present
  AND not (policy=="hard" AND fidelity_reject)
→ out["verification_token"] = make_token(secret, plan)
→ also out["token"] = same (alias; agents sometimes read either key)
```

**Default policy `refine_first`:** form reject still mints token (salvage / budget-end path) but sets `auto_final_ok=false`.

### 8.3 How the token is computed

```python
plan_hash = canonical_plan_hash(plan)
# 1. GeometryPlan(**plan).model_dump  → normalize int/float, defaults
# 2. project to geometry-only identity
# 3. sha256(json.dumps(identity, sort_keys=True))

msg = f"{plan_hash}:PASS".encode()
token = hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()
```

Identity fields (only):

```python
{
  "assembly_kind": "...",
  "primitives_sequence": [
    {k: step[k] for k in (
      "sequence_id", "primitive_type", "parameters", "operation",
      "position", "rotation", "attach", "pattern", "part", "name"
    ) if k in step}
  ]
}
```

### 8.4 When the token is verified

After FINAL, orchestrator:

```python
token = plan_dict.pop("verification_token", None)
if not attestation.verify_token(run_secret, plan_dict, token):
    _fail("FINAL plan carries no valid verification_token: ...")
```

`verify_token` recomputes `make_token` and uses `hmac.compare_digest` (constant-time).

| Situation | Result |
|-----------|--------|
| No BVR PASS | No real token → gate fails |
| Token from different plan | Hash mismatch → fail |
| Geometry edited after mint | Hash mismatch → fail |
| Title/assumptions edited after mint | Hash same → OK |
| Agent invents a random hex string | Fail (no secret) |

### 8.5 Why this exists

Live logs showed agents calling FINAL with **zero** `build_verify_render` calls. Prompt “you MUST verify” did nothing. Token makes an unproven FINAL **structurally useless**.

---

## 9. Inside one `build_verify_render` call

File: `cad_kernel/geometry_server.py` → `_build_verify_render_impl`.

Exact order:

```
1. plan_hash = canonical_plan_hash(plan)
2. SCHEMA: GeometryPlan validate
     fail → return stage=validate + SCHEMA INVALID next_action
3. BUILD: kernel.build_plan
     fail → stage=build + BUILD FAILED next_action
4. VERIFY: verify_solid(...)
     geom_pass = (verdict == PASS)
5. If geom_pass:
     render multi-view PNG
     fidelity.critique → trust_tier (certified vs needs_review)
6. Compose next_action from:
     ledger (_record_and_advise)
     + form PASS/REJECT/UNAVAILABLE wording
     + mating-gate lead-in if interpenetrations
     + VISUAL INSPECTION if geom fail
     + snap NOTE if kernel snapped
     + JOINT REPORTS if _joints present
7. If geom_pass: bank checkpoint (_update_best)
   If only_interpenetration: bank rank 0.5 last-resort
8. If geom_pass (+ mint rules): make_token → verification_token
9. _attach_agent_card (always LAST — truncation-proof)
10. return ToolResult(**out)
```

**Stages in the response:**

| `stage` | Meaning |
|---------|---------|
| `validate` | Schema failed; no build |
| `build` | Schema OK; kernel failed |
| `verify` | Solid built; battery ran (PASS or FAIL) |

---

## 10. Error & feedback messages to the RLM (by stage)

This is what the model actually reads after each tool call.

### Stage 1 — Schema validate

**Response shape:**

```python
{
  "stage": "validate",
  "ok": False,
  "errors": [{"location": "...", "message": "..."}],
  "next_action": "SCHEMA INVALID — fix before building: {loc}: {msg}; .... {ledger}"
}
```

**Pattern-specific extra hint** if error mentions pattern:

> A pattern fuses/cuts into ONE body (operation join/cut/intersect); for SEPARATE repeated parts … use explicit per-instance steps each `attach`-ed …

Ledger tail (`_record_and_advise` with check `schema_invalid`) can add NO-PROGRESS / FORBIDDEN MOVE / LAYOUT / FUSE hints.

### Stage 2 — Build

```python
{
  "stage": "build",
  "ok": False,
  "failed_step": <sequence_id>,
  "error": "<message>",
  "steps": [...],
  "next_action": "BUILD FAILED: {error}\n{ledger}"
}
```

Examples of `error` content:

- `ValueError: step 3 attaches to unknown target 'seatt'`
- `ValueError: attach cycle involving step 4`
- `GeometryCombineError: could not join two parts (...)`
- Custom lint / runner stderr
- Empty or non-executing `code_sketch`

### Stage 3 — Verify FAIL

```python
{
  "stage": "verify",
  "verdict": "FAIL",
  "report": {
    "checks": [{"name": "...", "passed": false, "detail": "..."}, ...],
    "localized_fix": "check: detail; ...",
    "coherence": {...},
    "measured_bbox": [...]
  },
  "next_action": "...",   # composed string — see below
  "geometry_verdict": "FAIL",
  "form_status": "n/a",
  "auto_final_ok": false,
  "agent_card": {...}
}
```

**Base ledger next_action** (`_record_and_advise`):

| Condition | Message core |
|-----------|----------------|
| First failure of these checks | `first/new failure for these checks — read report['checks'], fix the cited GEOMETRIC cause, and re-verify.` |
| Same plan hash re-submitted ≥2 | `FORBIDDEN MOVE: you re-submitted an IDENTICAL plan that already failed (attempt #N…). … MUST change the geometry…` |
| Same check fails ≥2 times | `NO-PROGRESS on [check_names]: … Stop repeating the same kind of fix — pivot strategy (attach/compile_joints, primitive&lt;-&gt;custom, …)` |
| Layout-related fails | Append `LAYOUT: for multi-body designs prefer host layout tools — attach … compile_joints / compile_member…` |
| Build/fuse thrash | Append `FUSE/BUILD THRASH: stop re-trying the same join/fuse…` or softer `BUILD tip: GeometryCombineError…` |

**Mating gate lead-in** (when interpenetrations present):

```
MATING GATE FAILED — parts interpenetrate ('dug inside'), so NO token was issued.
Interpenetrating pair(s): wheel_fl<->body (1234.5mm^3, 37% buried). {hints}
{rest of next_action}
```

**Visual inspection** (geom FAIL):

```
{next_action}
VISUAL INSPECTION (look at your model): {spatial_critique text}
```

**Joint reports** (if plan has `_joints`):

```
JOINT REPORTS (fix these named joints, then recompile_joints / rebuild):
JOINT '...' (flush): ...
{rest}
```

**Snap note** (even on PASS path if snaps happened):

```
NOTE: N part(s) were auto-snapped to their declared attach target(s) to enforce contact: seat->column (2.4mm). ...
```

### Stage 4 — Geometry PASS + form outcomes

Token usually present. `trust_tier` and `next_action` depend on form:

| Case | next_action core | auto_final_ok (default refine_first) |
|------|------------------|--------------------------------------|
| Form **pass** | `verdict PASS + form PASS — TOKEN ISSUED, auto_final_ok=true. Embed verification_token on THIS exact plan and FINAL.` | true |
| Form **reject** | `FORM GATE (not optional): geometry PASS but form critic REJECTED — … You MUST refine … Do NOT FINAL yet unless budget nearly exhausted AND assumptions include form_needs_review.` | false |
| Form reject + policy **advisory** | `verdict PASS … TOKEN ISSUED; trust_tier='needs_review'. FIDELITY (advisory) form issues: … You MAY embed the token and FINAL now, OR refine…` | true |
| Form **unavailable** | `verdict PASS … TOKEN ISSUED … visual fidelity check was UNAVAILABLE…` | true (unless hard) |

PASS ledger line:

> verdict PASS — this plan is sound + coherent. Embed the returned 'verification_token' into THIS exact plan dict and FINAL it. Do not modify the plan after verifying, or the token will no longer match.

### Stage 5 — Always: `agent_card` (last, truncation-proof)

REPL truncates long outputs (~1500 chars). Card is attached last:

```python
"agent_card": {
  "geometry_verdict": "PASS" | "FAIL",
  "form_status": "pass" | "reject" | "unavailable" | "n/a",
  "auto_final_ok": bool,
  "delivery_tier": "certified" | "needs_review" | "geom_only" | "geom_fail",
  "token_present": bool,
  "must_do": "<one-line instruction>",
  "next_action_short": "<≤400 chars of next_action>",
  "policy": "refine_first" | "advisory" | "hard"
}
```

Also top-level duplicates: `geometry_verdict`, `form_status`, `auto_final_ok`.

**`must_do` strings:**

| Situation | must_do |
|-----------|---------|
| Geom fail | `FIX_GEOMETRY: read next_action + report.checks; re-verify. No token yet.` |
| Form pass | `FINAL_OK: form accepted. Embed verification_token on THIS exact plan and FINAL.` |
| Form reject (refine_first) | `FORM_GATE: geometry is sound but form critic REJECTED … Do NOT FINAL yet unless budget is nearly exhausted AND assumptions include form_needs_review. …` |
| Form reject (advisory) | `FORM_REJECT_ADVISORY: … you MAY FINAL with needs_review or refine toward certified.` |
| Form unavailable | `FORM_UNAVAILABLE: geometry PASS but visual form check unavailable. You may FINAL with needs_review…` |

### Stage 6 — Other host_tools messages

| Tool | Failure feedback |
|------|------------------|
| `validate_plan` | `{valid: false, errors: [{location, message}], valid_primitive_types: [...]}` |
| `validate_joints` | `{ok: false, errors: [...], warnings: [...]}` |
| `compile_joints` | `{ok: false, plan: null, errors: [...]}` |
| `compile_member` | `{ok: false, error: "...", step: null}` |
| `merge_subplans` | `{error: "merge_subplans failed: ..."}` or merged plan |

### Checkpoint banking (not an error — side effect)

On geom PASS (and last-resort interpenetration-only):

```
[geometry_server] checkpoint BANKED (rank=1|2|0.5, trust_tier=...) -> <path>
```

Ranks: fidelity-pass=2 &gt; sound+coherent=1 &gt; mating-only fail last-resort=0.5.

---

## 11. What the RLM is told to do

### 11.1 Role contract — `skills/core.md`

Always loaded as `role_instructions`. Core points:

- You author a **plan dict**, not CAD in the REPL (`import cadquery` will fail).
- Prove soundness via `build_verify_render` before FINAL.
- Prefer `attach` / `compile_joints` for multi-part.
- Parse MCP results carefully (`json.loads` if string; `ToolResult` path often returns real dicts now).
- On PASS: copy token **verbatim**, change nothing geometry-critical, FINAL.

### 11.2 Task instructions — `orchestrator.generate_task_instructions`

Slim per-run block: helpers to define once (`call`, `build_verify`, `validate`, joints helpers), START-HERE loop, token contract, pointers to `load_skill`, plus this run’s prompt / clarifications / form brief.

### 11.3 Budgets — `run.yaml` (hard ceiling)

| Key | Typical role |
|-----|----------------|
| `max_calls_per_subagent` | Per-agent step budget (~64) |
| `max_global_calls` | Whole tree ceiling (~150) |
| `max_depth` | 1 = root may spawn depth-1 children with MCP if granted |
| `max_money_spent` / token caps | Hard stop |
| `temperature` | Usually low (0.1) |

No host `max_repair_attempts` — agent owns the repair loop in-REPL.

### 11.4 Tools the agent can call (core)

**Native (REPL):** `get_primitives_library()`, `select_best_candidate(...)`

**host_tools:** `validate_plan`, `validate_joints`, `compile_joints`, `compile_member`, `merge_subplans`, `load_skill`, CadQuery KB tools, structure lookup (optional)

**geometry_kernel:** `build_verify_render` (main), aliases, `build_plan`, `verify_solid`, `render_solid`, `critique_render`, advisory MeshLib

---

## 12. After FINAL: host gate + salvage

### 12.1 Authoritative path (`_host_finalize_impl`)

1. Pop `verification_token`, `verify_token(secret, plan, token)`.
2. Re-apply orchestrator-owned `clarifications`.
3. Full `GeometryPlan` validation again.
4. `kernel.build_plan` — must `ok`.
5. `verify_solid` — must `verdict == PASS`.
6. Record **measured** bbox into `overall_dimensions`.
7. Render PNG; export STL + STEP; write handoff.json + cq.py.
8. (Optional extras outside pure core: plan_store, structure memory, post form critic for trust label.)

Any fail → `_fail` → promote checkpoint.

### 12.2 Salvage (never deliver nothing if a sound candidate existed)

| Piece | Role |
|-------|------|
| Checkpoint file | Best plan banked during BVR (`FORGECAD_CHECKPOINT_FILE`) |
| `_promote_best_candidate` | Rebuild + verify that plan; export as `besteffort_*` |
| Budget / no FINAL / exception | Still try promote |

Tokenless or rejected FINAL plans are **not** trusted as deliverables by default — only host-banked checkpoints.

---

## 13. Worked mini-example

**Request:** two boxes: a base and a post on top.

### Plan the agent authors

```python
P = {
  "title": "Post on base",
  "assembly_kind": "assembly",
  "overall_dimensions": {"width": 40, "length": 40, "height": 50},
  "engineering_requirements": {
    "functional": ["base with vertical post"],
    "environmental_thermal": ["room temperature"],
    "structural": ["handle light load"],
    "manufacturing_cost": ["3d printable"],
  },
  "assumptions": ["mm units"],
  "clarifications": [],
  "primitives_sequence": [
    {
      "sequence_id": 1, "name": "base", "part": "base",
      "primitive_type": "box",
      "parameters": {"length": 40, "width": 40, "height": 10},
      "operation": "new",
      "rationale": "Flat rectangular base plate for the post to sit on.",
    },
    {
      "sequence_id": 2, "name": "post", "part": "post",
      "primitive_type": "box",
      "parameters": {"length": 10, "width": 10, "height": 40},
      "operation": "new",
      "attach": {"to": "base", "at": "top", "my_anchor": "bottom", "gap": 0},
      "rationale": "Vertical post attached flush to the top of the base.",
    },
  ],
}
```

### What host does

1. **Validate:** sequential IDs, rationales, box params → OK.
2. **Build:**  
   - base at origin.  
   - post: rotate none; mate bottom of post to top of base; optional −0.1 gap for join if single_solid (here assembly keeps separate).  
3. **Snap** if needed.  
4. **Verify assembly:** both parts sound; contact within eps; no burial → PASS.  
5. **Mint token** for geometry identity of this plan.  
6. Return `verification_token`, `agent_card.auto_final_ok` (depends on form), `next_action` FINAL wording.

### Agent finishes

```python
P["verification_token"] = v["verification_token"]  # change nothing else geometric
FINAL(P)
```

### If agent had used absolute positions badly

Post at `[0,0,100]` with no attach → `assembly_coherent` FAIL:

> 2 disconnected cluster(s)… Fix: attach 'post' to 'base' … close the NNmm gap

`next_action` includes that detail + LAYOUT hint + maybe VISUAL INSPECTION.

### If agent buries the post

Overlap mid-range → `no_interpenetration` + mating-gate next_action with % buried.

---

## 14. Why the core is designed this way (short)

| Design | Because logs/code showed |
|--------|---------------------------|
| **HMAC token** | Agents FINAL without ever calling BVR |
| **Same schema in BVR + FINAL** | “Valid then rejected” when sandbox skipped checks |
| **Coherence + mating** | Sound blobs / floating / buried parts still “passed” volume checks |
| **attach + snap + joints** | Model invents bad world coordinates; local solids OK, global layout fails |
| **Offset in rotated frame + in-plane project** | Radial legs all slid +X globally; offset lifted mates off face |
| **Fidelity advisory for token** | Hard form gate discarded a sound mid-run chair → nothing delivered |
| **Checkpoint bank** | Budget exhaust / string-parse bugs lost good PASSes |
| **Robust boolean + fuse advice** | OCC null shapes on thin curves; more budget alone never helped |
| **Vacuous assembly reclassify** | One `part` with 18 islands still “connected” |

Principle: **move correctness into host code; give the RLM precise, stage-tagged errors; always keep the best sound candidate.**

---

## 15. Appendix

### 15.1 Glossary

| Term | Meaning |
|------|---------|
| **RLM** | Recursive Language Model runtime (fast-rlm REPL) |
| **MCP** | Tool protocol; agent calls host tools |
| **BVR** | `build_verify_render` |
| **Geometry OK** | Host geom PASS + valid token path |
| **Token** | HMAC proof of that plan’s geometry PASS |
| **Checkpoint** | Best banked plan file for salvage |
| **agent_card** | Truncation-proof summary of what to do next |
| **single_solid / assembly** | Fuse vs multi-body contact object |

### 15.2 Check name → meaning

| Name | Meaning |
|------|---------|
| `schema_invalid` | Ledger label for Pydantic fail in BVR |
| `build_failure` / `build_failure:step_N` | Kernel could not build |
| `positive_volume` | Empty solid |
| `watertight` | Open mesh |
| `component_count` | Wrong number of islands (single_solid) |
| `no_self_intersections` | Mesh self-collision |
| `no_dropped_body` | Boolean silently lost a body |
| `size_envelope` | Exceeds user size cap |
| `parts_sound` | A named part is bad or multi-island |
| `assembly_coherent` | Parts don’t form one touching cluster |
| `assembly_structure` | Vacuous assembly bag |
| `no_interpenetration` | Illegal burial between parts |

### 15.3 Core file → function map

| Path | Key symbols |
|------|-------------|
| `orchestrator.py` | `run_pipeline`, `run_rlm_design`, `host_finalize`, `_host_finalize_impl`, `_structural_schema`, `_fail`, `_promote_best_candidate` |
| `schemas/geometry_plan.py` | `GeometryPlan`, `AttachSpec`, `PatternSpec`, validators |
| `schemas/primitives.json` | Primitive templates + param schemas |
| `schemas/joints.py` | Joint IR + `validate_joint_graph` |
| `tools/host_mcp.py` | `validate_plan`, `compile_joints`, `compile_member`, `merge_subplans`, KB |
| `cad_kernel/geometry_server.py` | `_build_verify_render_impl`, `_record_and_advise`, `_attach_agent_card`, `_update_best` |
| `cad_kernel/kernel.py` | `build_plan`, attach resolve, patterns, robust boolean |
| `cad_kernel/verify.py` | `verify_solid`, `verify_assembly_coherence`, `snap_assembly_to_contact` |
| `cad_kernel/attestation.py` | `canonical_plan_hash`, `make_token`, `verify_token` |
| `cad_kernel/fidelity.py` | `critique`, `spatial_critique`, form briefs |
| `cad_kernel/cq_lint.py` | Pre-build custom lint |
| `cad_kernel/joint_compile.py` | `compile_joints`, `compile_member`, `diagnose_joints` |
| `skills/core.md` | Always-on agent contract |
| `run.yaml` | Model + budgets |

### 15.4 Env vars that affect the core

| Variable | Who sets | Effect |
|----------|----------|--------|
| `FORGECAD_RUN_SECRET` | orchestrator → kernel only | HMAC secret |
| `FORGECAD_CHECKPOINT_FILE` | orchestrator | Best-candidate path |
| `FORGECAD_INTENT` | orchestrator | Immutable prompt + clarifications for critic |
| `FORGECAD_REFERENCE_IMAGE` | if user provided | Grounded form review |
| `FORGECAD_FORM_BRIEF` | text-only brief | Form guidance without image |
| `FORGECAD_SIZE_CONSTRAINT` | extracted size | `size_envelope` check |
| `FORGECAD_FORM_FINAL_POLICY` | env optional | `refine_first` / `advisory` / `hard` |
| `FORGECAD_VISION_MODEL` | from run.yaml model | Vision critic model |
| `PRIMITIVES_JSON_DATA` | orchestrator → REPL | Native primitive library in sandbox |
| `RLM_MODEL_API_KEY` | user | LLM + vision |

### 15.5 Reading a real run log (core)

Files: `logs/geometry_planning_*.jsonl`

Each step roughly:

```json
{"event_type": "execution_result", "step": N, "code": "... agent python ...", "output": "... tool return ...", "usage": {...}}
```

To study core behavior, search the log for:

- `build_verify_render`
- `SCHEMA INVALID` / `BUILD FAILED` / `MATING GATE` / `NO-PROGRESS`
- `verification_token`
- `agent_card`
- `FINAL`

That is the entire closed loop: **propose → host grade → precise error string → repair → prove with token.**

---

*End of core explanation. For product/UI/Temporal ops see `README.md` and `docs/HANDOFF.md`; those layers wrap this engine without changing it.*
