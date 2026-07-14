# ForgeCAD — RLM + host kernel: text/image → verified CAD

ForgeCAD turns a natural-language request (optionally + a reference image) into a **geometrically
sound, verified CAD model** — STL + STEP + multi-view render + saved plan. The reasoner is **not a
generic chatbot agent** — it is an **[RLM](https://github.com/google/fast-rlm) (Recursive Language
Model)** loop: Deno + Pyodide REPL, MCP tools, budgets in `run.yaml`. The RLM drafts a `GeometryPlan`
and **proves it in-loop** via host MCP; the host CAD kernel (CadQuery / OCP + MeshLib) is the only
place geometry is built and graded.

> **The one idea behind everything here:** you cannot make a stochastic LLM reliable by instructing
> it harder. Put exact geometry and rules in trusted **host code and gates**, give the RLM fast
> actionable feedback, and **always deliver the best sound result**. The RLM **proposes**; the host
> **builds, grades, and guarantees**. CadQuery is **not** importable in the RLM sandbox.

**Product language (team handoff):**

| Badge | Meaning |
|-------|---------|
| **Geometry OK** | Host verify PASS + HMAC `verification_token` |
| **Needs human review** | Geometry OK, form/policy requires a human (default for product) |
| **PASS (human approved)** | Human saw STL + multi-view + report and clicked Approve in `/review` |
| **Geometry FAIL** | Explicit host check failed — never silent |

This README is the team's map. Quick ops: **`docs/HANDOFF.md`**. Failure history: **`fix.md`**.
Talk track: **`docs/MVP_PRESENTATION.md`**. Temporal details: **`docs/temporal.md`**.

---

## Quick start (team — share this block)

```bash
# 0) Prerequisites: Python 3.11 or 3.12 (cadquery/vtk wheels), Deno, git
#    Deno: curl -fsSL https://deno.land/install.sh | sh
#    Temporal CLI (REQUIRED to see durable runs in the Temporal Web UI): brew install temporal
#      Linux: curl -sSf https://temporal.download/cli.sh | sh  (docs.temporal.io/cli)

cd /path/to/forgecad_v5
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -r temporal_harness/requirements.txt   # optional but recommended

# API key for the RLM + vision critic (Gemini / OpenAI-compatible)
cp .env.example .env 2>/dev/null || true
echo 'RLM_MODEL_API_KEY="your-key-here"' >> .env
# optional: RLM_MODEL_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai

# Optional multi-user auth (per-user dashboard + token costs)
# echo 'FORGECAD_AUTH=1' >> .env
# echo 'FORGECAD_ADMIN_USER=admin' >> .env
# echo 'FORGECAD_ADMIN_PASSWORD=change-me' >> .env

# 1) One command — UI + (if Temporal CLI present) dedicated Temporal :7234 + worker
chmod +x scripts/forgecad
./scripts/forgecad up
# UI only (no Temporal):  ./scripts/forgecad up --direct

# 2) Open the app
open http://127.0.0.1:8765/          # Design (start here)
open http://127.0.0.1:8765/board     # Live — all concurrent jobs
open http://127.0.0.1:8765/review    # Review & Approve product PASS
open http://127.0.0.1:8765/me        # My usage (tokens / cost)

# Durable Temporal is the DEFAULT for UI runs whenever the stack is healthy: each run becomes a
# Temporal workflow you can watch in the Temporal Web UI (http://127.0.0.1:8234) with full,
# persisted history (also listed under Durability + Runs in the console). This needs the Temporal
# CLI installed (brew install temporal) and `./scripts/forgecad up` (NOT `up --direct`).
# Uncheck "Durable Temporal run" on the clarify step (or set FORGECAD_UI_TEMPORAL=0) for a quick
# in-process direct run. If Temporal isn't up, runs auto-fall-back to direct (still saved to the
# console history, but not shown in the Temporal Web UI).
#
# Temporal history PERSISTS across restarts: `forgecad up` runs `temporal server start-dev` with a
# persistent DB (.forgecad/temporal_dev.db), so durable workflows stay in the Temporal Web UI after
# down/up. (Each machine has its OWN Temporal server — the Temporal Web UI shows the workflows YOU
# ran on THIS machine. Teammates see the shared run HISTORY in the console, below.)
#
# Teammates on a fresh clone see the same run history in the console (Runs / Dashboard / Durability):
# the trace store (temporal_harness/forgecad_traces.db) and registry (sessions/ui_runs.json) are
# committed as a seed. Regenerate/refresh with:  python -m temporal_harness.ingest
#
# Concurrent Temporal runs: ONE long-lived worker hosts MANY workflows.
# NEVER restart the worker while jobs are running (that fails sibling runs via heartbeat timeout).
# Upgrade worker only when idle: Temporal page Stop→Start, or:
#   ./scripts/forgecad down && ./scripts/forgecad up

# 3) Health
./scripts/forgecad status
curl -s http://127.0.0.1:8765/api/health | python3 -m json.tool

# 4) Stop
./scripts/forgecad down
```

### Multi-run vs multi-part (read this once)

| Term | Meaning | Example |
|------|---------|---------|
| **One run** | One full design job (prompt → RLM → verify → export) | “design a mug” |
| **Multi-run** | Several design jobs **at the same time** | Alice’s mug **and** Bob’s impeller both running |
| **Multi-part** | One design that has many solid parts | One bicycle with frame + wheels |

Open **`/board`**: left = concurrent jobs, right = which host tools the RLM called (`build_verify_render`, `compile_joints`, FAIL/PASS). Cap = `FORGECAD_MAX_CONCURRENT_RUNS` (default 4).

### Docker vs `./scripts/forgecad` — why both?

They start the **same product**. Compose is not a different CAD engine.

| Command | Use when |
|---------|----------|
| `./scripts/forgecad up` | Laptop / daily team demo (uses local `.venv`, fast restart) |
| `./scripts/forgecad up --direct` | Simplest: UI only, no Temporal |
| `docker compose up --build` | Clean server / reproducible stack (first build is **large/slow**) |

Docker does **not** replace: API keys, `run.yaml` model names, pricing (`config/pricing.yaml`), or login (`FORGECAD_AUTH=1`). It only packages processes.

| URL | Purpose |
|-----|---------|
| `/` | New design (prompt → clarify → run) |
| `/board` | **Live multi-run board** — concurrent jobs + tool timeline + token hints |
| `/me` | **My dashboard** — your runs, tokens, estimated cost |
| `/login` | Login when `FORGECAD_AUTH=1` |
| `/status` | Focused live view (one run; `?run=…`) |
| `/review` | Human gate: Geometry OK → Approve → product PASS |
| `/benchmark` | Delivered capability + MVP gates |
| `/runs` | Historical trace-store browser |
| `/api/runs` | JSON concurrent/recent runs |
| `/api/me` | JSON for current user aggregates |
| `/api/health` | Stack health JSON |

**Docker (optional full stack):** copy `.env` with `RLM_MODEL_API_KEY`, then  
`docker compose up --build` → UI `:8765`, Temporal gRPC host `:7234`, Temporal UI `:8234`.

---

## Table of contents
0. [Quick start (team)](#quick-start-team--share-this-block)
1. [The 30-second mental model](#1-the-30-second-mental-model)
2. [A single session, end to end](#2-a-single-session-end-to-end)
3. [The in-loop build→verify→render cycle (the heart)](#3-the-in-loopbuildverifyrender-cycle-the-heart)
4. [Component & data-flow map](#4-component--data-flow-map)
5. [Capability tiers — how far the agent climbs](#5-capability-tiers--how-far-the-agent-climbs)
6. [The reliability architecture (every guarantee)](#6-the-reliability-architecture-every-guarantee)
7. [Project layout](#7-project-layout)
8. [Setup & run (detailed)](#8-setup--run)
9. [Tests](#9-tests)
10. [The honest boundary — what to expect](#10-the-honest-boundary--what-to-expect)

---

## 1. The 30-second mental model

- A **plan** is a `GeometryPlan` (Pydantic): a title, dimensions, requirements, and a
  `primitives_sequence` of build steps. Each step is a **certified primitive**, a **contour builder**,
  a **modifier verb** (`fillet`/`chamfer`/`shell`), or a **`custom`** CadQuery step.
- Parts are placed **relationally** (`attach`, or **joint-centric layout** via
  `host_tools.compile_joints` / `compile_member` — host owns pose math for frames/axles/flush stacks)
  or **absolutely** (`position` — only when free-floating is intentional). Prefer joints/`attach`
  over inventing Euler for multi-body designs (`load_skill("joints")`).
- An object is either a **`single_solid`** (one fused, connected body) or an **`assembly`** (several
  named `part`s that stay separate but TOUCH to form one coherent object). Dumping a bag of islands
  under one `part=` tag **FAILs** verify. A `single_solid` may carry a fused **radial/linear
  `pattern`** (impeller blades, gear teeth).
- The host **builds** the plan deterministically, runs a **fixed verification battery** (sound +
  coherent + cleanly mated), **renders** it, and an advisory **vision critic** grades the form.
- A plan only "counts" if it carries an **unforgeable token** from a genuine host PASS. Product
  **PASS** still requires **human Approve** in the UI. The orchestrator **always delivers the best
  banked sound model**, even if the RLM crashes or never FINALs.

---

## 2. A single session, end to end

What actually happens when you run `python orchestrator.py` and type a request. Function names refer
to `orchestrator.py`.

```mermaid
flowchart TD
  U([User request + optional reference image]) --> CL
  subgraph HOST[Orchestrator host process]
    CL["clarify pass (optional)\ngather_clarifications → ≤3 critical Qs\nanswers become IMMUTABLE facts"]
    PREP["run_pipeline: assemble the run\n• skill core.md + primitives summary + KB idioms cheat-sheet\n• structural schema (engine) + full Pydantic (post-FINAL)\n• mint per-run HMAC secret (kept OUT of the agent's REPL)\n• temp checkpoint file path"]
    MCP["spin up 2 MCP servers\nhost_tools  +  geometry_kernel(env: secret, checkpoint, vision model, reference img)"]
  end
  CL --> PREP --> MCP --> RUN
  RUN["fast_rlm.run(...)  ← the agent loop (Deno+Pyodide)\nbudgets from run.yaml: max_depth, max_calls_per_subagent,\nmax_global_calls, max_money_spent"]
  RUN <-->|MCP calls| LOOP[[build_verify_render loop — see §3]]
  RUN --> FIN{agent FINAL'd a\ntokened plan?}
  FIN -->|yes| GATE
  FIN -->|no / engine raised / budget out| SALV
  subgraph GATEZONE[Authoritative host gate]
    GATE["TOKEN GATE: verify_token(secret, plan, token)\nforged/altered/absent → discard"]
    GATE --> AB["authoritative build_plan + verify_solid\n(SAME battery the agent used — no repair loop)"]
    AB --> OK{verdict PASS?}
    OK -->|yes| EXP["record measured bbox →\nrender + export STL/STEP →\nsave plan to store (FORGECAD_EDIT reuse)"]
    OK -->|no| SALV
  end
  SALV["_fail → _promote_best_candidate(checkpoint)\ndeliver the best BANKED candidate as\nbesteffort_*.{stl,step,png} (clearly tagged)"]
  EXP --> OUT([exports/ + renders/ + sessions/])
  SALV --> OUT
```

**Step by step:**

1. **Clarify (optional, `clarify: true`).** A short pre-pass (`gather_clarifications`) asks ≤3
   critical questions (GUI or terminal). The answers are owned by the orchestrator and applied
   **after** the token gate, so they are immutable facts the agent cannot edit away to game a check.
2. **Assemble the run (`run_pipeline`).** Builds the agent's instructions (the `task_instructions`
   build contract + `role_instructions` = `skills/core.md` + a generated primitives summary + a
   KB-generated **verified-idioms cheat-sheet**), loads the schema (a light *structural* schema for
   the engine; the full `GeometryPlan` Pydantic is enforced after FINAL), and mints a **per-run HMAC
   secret**. The secret is injected **only** into the `geometry_kernel` server's env and this host
   process — never into the agent's REPL — so a token cannot be forged.
3. **Wire two MCP servers.** `host_tools` (planning helpers, KB search, `validate_plan`) and
   `geometry_kernel` (the deterministic CAD kernel: `build_verify_render`, checkpoint banking, the
   host-side fidelity critic). The kernel server's env also carries the checkpoint-file path, the
   vision model name, and the reference image (if any).
4. **Run the RLM (`fast_rlm.run`).** The RLM drives its OWN stateful build→verify loop (§3) and
   self-governs termination. There is no host repair-retry count; budgets in `run.yaml` are the hard
   ceiling (`max_calls_per_subagent`, `max_global_calls`, money/token caps, `max_depth`).
5. **Token gate.** When the agent FINALs a plan, the orchestrator pops the `verification_token` and
   calls `attestation.verify_token`. No valid token (never built, or altered after verifying) →
   the FINAL is discarded.
6. **Authoritative gate.** The orchestrator runs **one** `kernel.build_plan` + `verify_solid` with
   the same battery the agent used (no repair loop — the agent already converged). It records the
   **measured** bounding box into the plan (the size is an emergent OUTPUT the kernel owns).
7. **Export.** On PASS: render the multi-view PNG, export STL + STEP to `exports/`, and save the
   accepted plan to `sessions/` (reuse with `FORGECAD_EDIT=<id|latest>`).
8. **Guaranteed delivery.** On ANY non-clean exit — no token, authoritative FAIL, or the engine
   *raising* because the agent ran out of budget without a FINAL — `_fail` calls
   `_promote_best_candidate(checkpoint)` to promote the best **banked** candidate as a clearly-tagged
   `besteffort_*` artifact. A run can never yield nothing when a sound model existed at any point.

**Concrete example — the office-chair run `logs/geometry_planning_2026-06-27T00-39-34-929Z.jsonl`:**
the agent read the schema + tools, tested `swept_circle` and an attach offset in isolation, then
assembled a 22-part chair (`assembly_kind='assembly'`, every part placed by `attach`: hub → 5 legs →
5 casters → gas-lift → mechanism box → seat → backrest spine/cushion → 2 armrests → headrest). Its
first full assembly FAILED coherence (the backrest cluster floated). It revised, the kernel **snapped**
8 parts into contact, the verdict went **PASS** (`trust_tier: needs_review` — the vision critic flagged
it as blocky but that's advisory and never blocks), it embedded the returned token and **FINAL'd** —
36 steps, well inside budget. That run pre-dated the **mating gate** (§6); the render showed the
backrest *dug into* the seat. With the mating gate + flush snap + flush anchors now in place, that
burial would **FAIL** `no_interpenetration` with an actionable fix, and the flush snap would seat the
parts cleanly instead of shoving them 16–22 mm into each other.

---

## 3. The in-loop build→verify→render cycle (the heart)

Every iteration the agent calls `build_verify_render(plan)` on the `geometry_kernel` MCP server.
Inside the host (`cad_kernel/geometry_server.py::_build_verify_render_impl`):

```mermaid
flowchart TD
  P[plan dict] --> SV{schema-valid?\nGeometryPlan}
  SV -->|no| RV[return stage=validate\n+ concrete fix] --> NA
  SV -->|yes| BLD
  subgraph K[kernel.build_plan]
    BLD["build each step\nprimitive (fixed template) / contour builder /\ncustom (isolated subprocess + cq_lint)"]
    BLD --> PL["resolve placement\nabsolute (position) OR attach:\nbbox-derived anchors → FLUSH mate"]
    PL --> SNAP["assembly: snap attach-declared parts\nFLUSH to contact (along true normal,\nstop at contact, never bury) — intent-only, fail-open"]
    SNAP --> FOLD["fold within each part\n(robust boolean for join/cut/intersect);\nparts kept separate for an assembly"]
  end
  FOLD --> VS
  subgraph V[verify_solid — the FIXED battery / the VERDICT]
    VS["positive volume"]
    VS --> BR{kind?}
    BR -->|single_solid| SS["watertight • exactly N components •\nno self-intersections"]
    BR -->|assembly| AS["per-part SOUND • contact COHERENT\n(one connected cluster) •\nNO interpenetration (mating gate)"]
  end
  SS --> VD{verdict}
  AS --> VD
  VD -->|PASS| RND["render multi-view PNG →\nadvisory FIDELITY critic sets trust_tier →\nMINT HMAC token → bank best candidate"]
  VD -->|FAIL| EYES["render the failing model →\nspatial 'VISUAL INSPECTION' →\nbank last-resort if only mating-gate failed"]
  RND --> NA[next_action: escalating,\ngeometry-aware guidance]
  EYES --> NA
  NA --> P
```

- **Schema validate first.** The same `GeometryPlan` contract the FINAL gate uses runs in-loop, so a
  plan that would "pass geometry" but be un-FINAL-able is rejected early with the concrete cause.
- **Build (`kernel.build_plan`).** Primitives build from fixed templates in `schemas/primitives.json`
  (no code generation). `custom` steps run their `code_sketch` in an **isolated subprocess** with a
  timeout, gated by a fast `cq_lint` that catches invented methods in milliseconds.
- **Placement.** `attach` anchors (`at`/`my_anchor` = `top`/`bottom`/`left`/`right`/`front`/`back`,
  edges `top|front`, corners `top|front|right`, or `center`) are resolved from each part's **bounding
  box**, so a face mate is **flush for any primitive and any rotation**. `attach.offset` slides a part
  *across* the mating face (in-plane) and can never lift it off the mate; `gap` spaces along the
  normal.
- **Flush snap (assemblies).** A part that DECLARED `attach.to` a target but drifted is translated
  along the **true contact normal** by exactly the surface gap (MeshLib closest points) until the
  surfaces touch — it **stops at contact and never buries**. Intent-only (absolute-position parts are
  never moved) and fail-open.
- **Verify (`verify_solid`).** The human-authored, deterministic battery the agent does NOT get to
  choose or skip. `single_solid` → watertight + exact component count + no self-intersection + **no
  silently-dropped body** (a fused result can't be smaller than its largest additive body minus what
  cuts remove). `assembly` → every part sound on its own, the parts forming ONE contact-connected
  cluster, AND the **mating gate** (no part substantially buried in another). If the user stated an
  explicit dimension, a **`size_envelope`** gate also fails a grossly oversized model.
- **Render + fidelity.** On geometry PASS the solid is rendered (matplotlib multi-view with a labeled
  X/Y/Z triad) and an advisory vision critic grades the form against the **immutable** intent (the
  user's prompt + clarifier answers + the reference image if provided, OR a text **form brief** the
  host reasons from the prompt when no image is given). It sets `trust_tier` and gives actionable
  feedback — it **never** blocks the token.
- **Token + checkpoint.** A geometry PASS mints the HMAC token and banks the candidate to the run
  checkpoint. `next_action` is escalating and geometry-aware (it names the disconnected part, the
  missing feature, the interpenetrating pair, or what the snap moved).

---

## 4. Component & data-flow map

```mermaid
flowchart LR
  subgraph AGENT[fast-rlm agent — Deno + Pyodide sandbox]
    ROOT[root agent]
    CHILD[optional sub-agents]
  end
  subgraph HOSTP[Host process]
    ORCH[orchestrator.py\nrun_pipeline / token gate / export / checkpoint promotion]
    ATT[attestation.py\nHMAC token]
    PSTORE[plan_store\nsessions/]
  end
  subgraph MCP[MCP servers]
    HT[host_tools\nvalidate_plan • compile_joints • load_skill • KB]
    GK[geometry_kernel\nbuild_verify_render • checkpoint banking]
  end
  subgraph KERNEL[Deterministic CAD kernel]
    KB2[kernel.py\nbuild • attach/anchors • snap • robust boolean]
    VF[verify.py\nbattery • coherence • mating gate]
    FD[fidelity.py\nvision brief + critique — advisory]
    RN[render.py]
    LINT[cq_lint.py]
  end
  KBpack[(cadquery_kb_pack /\nmeshlib_kb_pack\ncurated KBs)]
  ORCH --> AGENT
  AGENT -->|mcp_call| HT
  AGENT -->|mcp_call| GK
  HT --> KBpack
  GK --> KB2 --> VF
  GK --> RN
  GK --> FD
  KB2 --> LINT
  GK -. writes .-> CKPT[(run checkpoint file)]
  ORCH -. reads .-> CKPT
  ORCH --> ATT
  ORCH --> PSTORE
  ORCH --> OUT[(exports/ • renders/)]
```

The agent only ever holds a **plan dict** and **`build_verify_render` results**. The signing secret,
the immutable intent, and the vision credentials live in the kernel server's env and the host — never
in the agent's REPL.

---

## 5. Capability tiers — how far the agent climbs

The agent should use exactly as much machinery as the object needs — no more.

| Tier | Mechanism | When it engages |
|------|-----------|-----------------|
| **1. Certified primitives** | `box`, `cylinder`, `sphere`, `lofted_box`, `swept_circle`, `filleted_box`, … fixed templates | Default. Covers most parts. No CadQuery code, no KB. |
| **1b. Host layout (joints)** | `compile_joints` / `compile_member` / `attach` — host pose math | Multi-rigid-body: frames, axles, flush stacks. Prefer over absolute Euler. |
| **2. Contour builders** | `lofted_sections`, `swept_profile`, `revolved_profile`, `twisted_loft` + fillet/chamfer/shell | Contour/taper/sweep still parameterizable. Host-built. |
| **3. `custom` step (+ KB + lint)** | CadQuery `code_sketch` + KB + `cq_lint` | Only when no primitive fits. Freeform local shape, not world layout. |
| **4. RLM sub-agents** | Children via `llm_query` / `batch_llm_query` | RLM's decision. `max_depth: 1`. Children need MCP grants to self-verify. |

**Why a given run may not touch Tiers 3–4 (and that's correct):** a 22-part chair built entirely from
Tier-1/2 primitives never needs `custom`, so it never consults the KB or triggers the lint; and a
moderate, linearly-decomposable object doesn't need to fan out sub-agents. Those tiers are held in
reserve for harder objects. **Spawning is deliberately the agent's call** — forcing it would be
prompt-tuning the stochastic agent's behavior, and the system's reliability must never depend on it.

---

## 6. The reliability architecture (every guarantee)

These are the host-side gates that make the system trustworthy regardless of how the agent behaves.

- **Fixed verification battery (the verdict).** Human-authored, deterministic, identical on every
  solid. The generator never grades itself. A PASS means **SOUND + RIGHT-SIZED + CLEANLY MATED**, not
  "the right object."
- **Unforgeable token.** A run yields a result only if the plan carries an HMAC token that could only
  come from a genuine `build_verify_render` PASS for **that exact plan**. The token hashes the
  **geometry-only projection** of the schema-normalized plan — `assembly_kind` + each step's build
  fields (`primitive_type`/`parameters`/`operation`/`position`/`rotation`/`attach`/`pattern`/`part`/
  `name`). Pinning only the geometry means a genuinely-verified plan survives ALL the benign edits the
  agent makes before FINAL — representational noise (`int`↔`float`, key order, a derived field like
  `contains_freeform`, a re-serialization) AND descriptive-metadata edits (a reworded `title`, an
  added `assumption`/`clarification`, an edited requirement or `rationale`) — while a real geometry
  change is still rejected. The secret never reaches the agent; no genuine pass → no token →
  discarded. (Fail-safe: if a plan can't be normalized, it falls back to the raw geometry projection.)
- **No silently-dropped body (monolithic fusion).** The boolean combine is **volume-monotonic** (a
  union can never shrink below its largest operand) and escalates to a shape-level fuse; a verify
  **`no_dropped_body`** invariant FAILs a fused `single_solid` that lost an additive body. So an
  impeller's hub + N blades fuse into ONE connected body or fail loudly — never a silent
  blade-only result.
- **`attach` is a host-enforced FLUSH contact guarantee.** Anchors are bounding-box-derived (flush for
  any shape/rotation); a drifted attach part is snapped along the true contact normal until the
  surfaces touch, stopping at contact (never buried). Absolute-`position` parts are never moved, so a
  genuinely misplaced part still surfaces as an error. `attach.to` accepts a step `name`/`id` **or a
  `part`-group name** (a multi-step part), so the agent can mate to "the backrest" without naming a
  sub-step.
- **Mating-quality gate (no "dug inside").** For every overlapping pair the host measures the
  intersection **volume** and classifies it by the containment ratio `c = V∩ / min(volA, volB)`:
  flush contact (≈0) and small **joint/convergence** overlaps (`c ≤ 0.2`, e.g. radial spokes meeting a
  hub) and **intended insertions** (`c ≥ 0.75`, e.g. peg-in-hole, telescoping, an embedded spine) are
  ALLOWED; a part **substantially buried** in another (mid-band) is a hard `no_interpenetration`
  FAIL. All volume math is fail-open. Tunable: `FORGECAD_CONTAINMENT_RATIO` /
  `FORGECAD_OVERLAP_MINOR_FRAC` / `FORGECAD_OVERLAP_FLOOR`.
- **Assembly-by-contact is the default for multi-part objects.** Parts that *touch* (`operation:'new'`
  + `attach`) need no boolean fuse — coherence is verified by contact. `join`/`cut` (fuse) is reserved
  for a single monolithic body.
- **Robust boolean combine.** The fuses that remain go through one healing + escalating-fuzzy-tolerance
  wrapper; a genuine failure raises a structured, design-level error (not a raw OCC `Null TopoDS_Shape`).
- **Robust swept construction + specific diagnostics.** Swept parts (`swept_circle`/`swept_profile`)
  build through a helper that prefers a mesh-sound candidate (rounded transition / light corner-round),
  faithful-first so a good sweep is never regressed and an alternative is used only if it is sound. A
  genuinely ill-posed sweep/loft/revolve (a cross-section fatter than its turn — which no corner
  treatment can fix) FAILs with a **specific** cause + fix ("reduce the radius / lengthen the path"),
  not a raw self-intersection count.
- **Advisory fidelity + trust tiers.** The vision critic grades form and may set `certified` vs
  `needs_review`. It never blocks the geometry token. **Product PASS** still requires human Approve
  (`review_store` + `/review`) — Geometry OK ≠ released product.
- **Bag-of-parts integrity.** Assembly with one `part=` wrapping many disconnected components is
  reclassified / FAILs; each rigid body needs its own part or a real fuse path.
- **Thrash guidance.** Repeated identical plans, repeated failing checks, and repeated fuse/build
  failures escalate `next_action` toward joints/attach, thicker features, or FINAL of a simpler
  banked candidate (not another identical join loop).
- **Front-of-pipeline robustness (works for any user, with or without an image).** With **no reference
  image** the host reasons a text **form brief** from the prompt (the multimodal model in text mode) and
  judges the render against it, so a no-image run is guided as well as a with-image one (the with-image
  path is unchanged). The **clarifier** asks only the non-negotiables (overall size, count of the main
  feature, critical orientation/mounting, geometry-changing material) in plain language with concrete
  examples + a "not sure / use standard defaults" escape — usable by technical and non-technical users —
  and vague answers normalize to a recorded default. An **explicit user-stated dimension** is enforced
  by a deterministic **`size_envelope`** gate (a gross-oversize FAILs), while emergent proportion stays
  advisory.
- **Best-candidate checkpoint ("never deliver nothing").** Every host-verified candidate is banked,
  ranked **fidelity-pass (2) > sound+coherent (1) > sound-but-interpenetrating last-resort (0.5)**. The
  last-resort rank means even a model that only fails the mating gate is still deliverable (never
  token-minted, always `needs_review`) while the agent works toward a flush version. At run end — on
  success, rejection, budget exhaustion, or the engine raising — the orchestrator promotes the best
  banked candidate as a clearly-tagged best-effort artifact.
- **API-grounded custom code.** A compact KB-generated cheat-sheet (verified op list + selector grammar
  + a live-verified "these methods do NOT exist" list) plus a fast pre-build `cq_lint` keep
  hand-written CadQuery from hallucinating; the full KB is a lazy lookup.
- **Bounded context.** The injected instructions are compacted and front-load a build-first START-HERE
  block, so the agent's budget goes to building, not re-reading itself (a regression cap test guards it).

---

## 7. Project layout

*   [orchestrator.py](file:///Users/makumar/Documents/forgecad_v5/orchestrator.py) — entry point: clarify → `run_pipeline` (assemble query + skill + MCP servers → run the agent → token gate → authoritative build/verify → export → checkpoint delivery).
*   [run.yaml](file:///Users/makumar/Documents/forgecad_v5/run.yaml) — model + budgets, generation params, `skill`/`schema`/`clarify` flags.
*   [plan_store.py](file:///Users/makumar/Documents/forgecad_v5/plan_store.py) — handles saving/loading plans from `sessions/`.
*   [trace_view.py](file:///Users/makumar/Documents/forgecad_v5/trace_view.py) — renders the agent trace from JSONL logs.
*   [ui_server.py](file:///Users/makumar/Documents/forgecad_v5/ui_server.py) — local UI: New run, **Board** (multi-run), Live, Review, Benchmark, History.
*   [run_registry.py](file:///Users/makumar/Documents/forgecad_v5/run_registry.py) — concurrent multi-run / soft multi-user state.
*   [scripts/forgecad](file:///Users/makumar/Documents/forgecad_v5/scripts/forgecad) — single command `up|down|status|run`.
*   📂 [temporal_harness/](file:///Users/makumar/Documents/forgecad_v5/temporal_harness/) — the harness layer (durable orchestration + the trace/evidence store + analytics); see [docs/temporal.md](file:///Users/makumar/Documents/forgecad_v5/docs/temporal.md).
*   [README.md](file:///Users/makumar/Documents/forgecad_v5/README.md) — canonical docs (this file).
*   [fix.md](file:///Users/makumar/Documents/forgecad_v5/fix.md) — the full, evidence-backed history of every failure mode and its fix.
*   📂 [cad_kernel/](file:///Users/makumar/Documents/forgecad_v5/cad_kernel/) — the deterministic host engine:
    *   [kernel.py](file:///Users/makumar/Documents/forgecad_v5/cad_kernel/kernel.py) — `build_plan`; primitives/contours/custom; `_anchor_point`; `attach` resolution; `_robust_boolean`; `_rotate_vec`.
    *   [verify.py](file:///Users/makumar/Documents/forgecad_v5/cad_kernel/verify.py) — `verify_solid` (the battery), `verify_assembly_coherence`, `snap_assembly_to_contact`, the MeshLib bridge.
    *   [fidelity.py](file:///Users/makumar/Documents/forgecad_v5/cad_kernel/fidelity.py) — vision brief/critique (advisory) and text **form brief** reasoning.
    *   [render.py](file:///Users/makumar/Documents/forgecad_v5/cad_kernel/render.py) / [attestation.py](file:///Users/makumar/Documents/forgecad_v5/cad_kernel/attestation.py) / [geometry_server.py](file:///Users/makumar/Documents/forgecad_v5/cad_kernel/geometry_server.py) / [cq_lint.py](file:///Users/makumar/Documents/forgecad_v5/cad_kernel/cq_lint.py).
*   [review_store.py](file:///Users/makumar/Documents/forgecad_v5/review_store.py) — human-in-the-loop product PASS (STL + render + report).
*   📂 [schemas/](file:///Users/makumar/Documents/forgecad_v5/schemas/)
    *   [geometry_plan.py](file:///Users/makumar/Documents/forgecad_v5/schemas/geometry_plan.py) — the `GeometryPlan` Pydantic contract.
    *   [joints.py](file:///Users/makumar/Documents/forgecad_v5/schemas/joints.py) — joint IR (flush, member, coaxial, point, insertion).
    *   [primitives.json](file:///Users/makumar/Documents/forgecad_v5/schemas/primitives.json) — primitive templates.
*   📂 [skills/](file:///Users/makumar/Documents/forgecad_v5/skills/)
    *   [core.md](file:///Users/makumar/Documents/forgecad_v5/skills/core.md) — RLM planning rules + joint helpers.
    *   [joints.md](file:///Users/makumar/Documents/forgecad_v5/skills/joints.md) — joint-centric layout skill.
*   📂 [cad_kernel/joint_compile.py](file:///Users/makumar/Documents/forgecad_v5/cad_kernel/joint_compile.py) — host layout compiler.
*   📂 [tools/](file:///Users/makumar/Documents/forgecad_v5/tools/) — host MCP tools + native helpers.
*   📂 [benchmarks/](file:///Users/makumar/Documents/forgecad_v5/benchmarks/) + [scripts/run_benchmark.py](file:///Users/makumar/Documents/forgecad_v5/scripts/run_benchmark.py) — MVP scorecard + capability from exports.
*   📂 [cadquery_kb_pack/](file:///Users/makumar/Documents/forgecad_v5/cadquery_kb_pack/) & 📂 [meshlib_kb_pack/](file:///Users/makumar/Documents/forgecad_v5/meshlib_kb_pack/) — curated KBs + retrieval tools.
*   📂 [docs/](file:///Users/makumar/Documents/forgecad_v5/docs/) — [temporal.md](file:///Users/makumar/Documents/forgecad_v5/docs/temporal.md) (the harness: Temporal + trace store + UI), historical dev notes, phase changelogs (`CHANGES_*.md`), and reference documents.
*   📂 [scripts/](file:///Users/makumar/Documents/forgecad_v5/scripts/) — standalone dev utilities (`parse_log.py`, `split_stl.py`, `test_fix.py`).
*   📂 [tests/](file:///Users/makumar/Documents/forgecad_v5/tests/) — the regression suite (each fix has a deterministic test).

---

## 8. Setup & run

### 8.1 Prerequisites

| Tool | Why | Install |
|------|-----|---------|
| **Python 3.11 or 3.12** | Orchestrator, kernel, UI (cadquery/vtk wheels; 3.13 may lack wheels) | `python3 --version` |
| **Deno** | fast-rlm RLM engine | `curl -fsSL https://deno.land/install.sh \| sh` |
| **RLM API key** | LLM + vision critic | Put in `.env` as `RLM_MODEL_API_KEY` |
| **Temporal CLI** | **Required for durable runs** (default) — see them in the Temporal Web UI | `brew install temporal` |
| **Docker** *(optional)* | Full isolated stack | Docker Desktop / Engine |

Model names live in `run.yaml` (`primary_agent` / `sub_agent`). CadQuery + MeshLib install via
`requirements.txt` (large native deps — first `pip install` can take several minutes).

### 8.2 First-time install

```bash
git clone <your-fork-or-path> forgecad_v5 && cd forgecad_v5
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -r temporal_harness/requirements.txt

# Credentials (never commit real keys)
cat > .env << 'EOF'
RLM_MODEL_API_KEY="your-key"
# RLM_MODEL_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
EOF
```

### 8.3 Day-to-day: single command

```bash
source .venv/bin/activate
./scripts/forgecad up              # Temporal :7234 + worker + UI :8765
./scripts/forgecad status          # JSON health
./scripts/forgecad down            # stop processes this CLI started
./scripts/forgecad up --direct     # UI only (direct RLM; no Temporal)
```

`scripts/start_harness.sh` is a thin wrapper around `./scripts/forgecad up`.

**Ports (defaults):**

| Service | Port | Notes |
|---------|------|--------|
| ForgeCAD UI | `8765` | `FORGECAD_UI_PORT` |
| Temporal gRPC | `7234` | `FORGECAD_TEMPORAL_PORT` — avoids clash with other apps on `7233` |
| Temporal Web UI | `8234` | `FORGECAD_TEMPORAL_UI_PORT` |

If something else already owns `:7233` (e.g. another project's Docker Temporal), **do not share it**.
ForgeCAD is configured for dedicated ports; `./scripts/forgecad status` warns if `:7233` is busy.

### 8.4 Classic commands (if you prefer not to use the CLI)

```bash
source .venv/bin/activate
python ui_server.py                # http://127.0.0.1:8765
python orchestrator.py             # interactive CLI pipeline
# Durable (manual):
#   temporal server start-dev --port 7234 --ui-port 8234
#   TEMPORAL_ADDRESS=127.0.0.1:7234 python -m temporal_harness.worker
```

### 8.5 Docker Compose

```bash
# .env must contain RLM_MODEL_API_KEY
docker compose up --build
# UI http://localhost:8765  · Temporal UI http://localhost:8234  · gRPC host:7234 → container:7233
```

### 8.6 Multi-run, multi-user auth, tokens & cost

| Concern | How |
|---------|-----|
| **Concurrent runs** | Up to `FORGECAD_MAX_CONCURRENT_RUNS` (default **4**) |
| **Live board** | **`/board`** — jobs + tool timeline + token/cost hints |
| **Focused live** | `/status?run=<run_id>` |
| **Auth off (default)** | Open local tool; soft label via `X-User` |
| **Auth on** | `FORGECAD_AUTH=1` → `/login`, `/register`, `/me`; runs attributed to username |
| **Token usage** | fast-rlm writes `usage` on every JSONL step; ingest + live sum; no Deno fork |
| **Cost** | `config/pricing.yaml` (USD / 1M tokens) or `FORGECAD_COST_IN_PER_MTOK` / `OUT` |
| **My dashboard** | **`/me`** — your runs, prompt/completion tokens, est. $ |
| **Temporal activities** | Coarse stages + heartbeats — **not** one activity per tool |
| **Product PASS** | Human **Approve** on `/review` only |

```bash
# Enable auth (team server)
export FORGECAD_AUTH=1
export FORGECAD_ADMIN_USER=admin
export FORGECAD_ADMIN_PASSWORD='change-me'
./scripts/forgecad up --direct

curl -s http://127.0.0.1:8765/api/runs | python3 -m json.tool
curl -s http://127.0.0.1:8765/api/me | python3 -m json.tool   # after login cookie
curl -s http://127.0.0.1:8765/api/health | python3 -m json.tool
```

**How tokens are measured (fast-rlm):** each LLM call records `prompt_tokens` / `completion_tokens` /
`cached_tokens` in the run JSONL; orchestrator prints `result["usage"]` and estimates `$` via
`billing.py`. Ingest stores totals per run for the dashboard.

### 8.7 Artifacts & scorecards

| Path | Contents |
|------|----------|
| `exports/<run_id>/` | STL, STEP, handoff JSON, CadQuery script |
| `renders/<run_id>/` | Multi-view PNGs |
| `logs/*.jsonl` | Full RLM REPL traces |
| `sessions/` | Saved plans |
| `reviews/` | Human approve/reject packages |
| `temporal_harness/forgecad_traces.db` | Trace / analytics store |

```bash
# What we actually shipped (token + STL) — show this to stakeholders
python scripts/run_benchmark.py --from-exports

# Strict single_solid MVP latency/first-pass gates (may be red; be honest)
python scripts/run_benchmark.py --from-logs
```

### 8.8 Useful environment variables

| Variable | Default | Meaning |
|----------|---------|---------|
| `RLM_MODEL_API_KEY` | *(required)* | LLM credentials |
| `RLM_MODEL_BASE_URL` | optional | OpenAI-compatible base URL |
| `FORGECAD_UI_PORT` | `8765` | UI bind port |
| `FORGECAD_TEMPORAL_PORT` | `7234` | Temporal gRPC for `forgecad up` |
| `FORGECAD_TEMPORAL_UI_PORT` | `8234` | Temporal Web UI |
| `TEMPORAL_ADDRESS` | `127.0.0.1:7234` | Worker/client address |
| `FORGECAD_MAX_CONCURRENT_RUNS` | `4` | Concurrent designs per UI process |
| `FORGECAD_WORKER_THREADS` | `4` | Activity threads per worker process |
| `FORGECAD_LIVE_TRACE` | `1` | Host MCP → SQLite timeline (`0` to disable writes) |
| `FORGECAD_CONTACT_EPS` | `0.5` | Contact tolerance (mm) |

### 8.9 Suggested demo path for the team

1. `./scripts/forgecad up` (or `up --direct`).
2. **New run** — single-part (impeller/mug) or multi-part concept (heli / simplified fan).
3. Open **Board** — watch status + tool timeline while it runs.
4. **Review** — Geometry OK → **Approve** only if form is acceptable → product PASS.
5. **Benchmark** — show capability (exports) and be honest about MVP latency gates.

More ops notes: [`docs/HANDOFF.md`](docs/HANDOFF.md). Temporal design: [`docs/temporal.md`](docs/temporal.md).

---

## 9. Tests

```bash
export PRIMITIVES_JSON_DATA="$(cat schemas/primitives.json)"; export PYTHONPATH="$(pwd)"; export RLM_MODEL_API_KEY=dummy
# Full offline suite (each file is runnable as a script):
for t in tests/test_*.py; do .venv/bin/python "$t" || break; done
# Critical handoff checks (fast):
.venv/bin/python tests/test_joint_compile.py
.venv/bin/python tests/test_acceptance_integrity.py
.venv/bin/python tests/test_layout_affordance.py
.venv/bin/python tests/test_ui_temporal_status.py
.venv/bin/python tests/test_run_registry.py
.venv/bin/python tests/test_live_trace.py
```

The suite is **offline and deterministic** (no Deno / no live vision needed) — it locks down the build,
the battery, soundness + coherence + flush contact + the mating gate, **single_solid monolithic fusion
(no silently-dropped body) + radial-patterned fusion + the `twisted_loft` technique**, the **token's
robustness to benign edits incl. descriptive-metadata** (yet rejection of real geometry changes),
**robust swept construction + the specific unsound-geometry diagnostic**, **`attach.to` a part-group
name**, the best-candidate checkpoint delivery (including the no-FINAL engine-raise and the last-resort
interpenetrating rank), robust boolean combine, the API lint, the bounded context, and the
**front-of-pipeline robustness** (text form brief, accessible clarifier, vague-answer normalization,
and the explicit-dimension `size_envelope` gate).

---

## 10. The honest boundary — what to expect

**Deterministic and host-enforced (proven by the offline suite):** the build, the verification
battery, soundness + coherence + `attach` **flush** contact, **no interpenetration** (intended
insertions allowed), **single_solid monolithic fusion with no silently-dropped body**, the
**geometry-only token**, the best-candidate checkpoint delivery (incl. when the engine raises
and the last-resort rank), robust boolean combine, the API lint, the bounded context, and — when the
user states an explicit dimension — the **`size_envelope`** gate. **A run can no longer build a sound
model and then deliver nothing, it can no longer ship parts buried into each other, and a fused part
can no longer silently lose a body.**

**Perceptual and NOT bit-repeatable (needs the live machine: Deno + a real vision endpoint + a valid
`FORGECAD_VISION_MODEL`):** whether a delivered model is *judged* `certified` vs `needs_review`, and
how closely it matches a reference's refinement. That judgment only **grades and guides** — it can
never turn a real, sound, buildable result into nothing, and never blocks the token.

**Explicitly NOT verified (know this when you rely on output):** *functional/physical truth* —
`engineering_requirements` (load capacity, gas-lift travel, thermal limits) are recorded as text, not
simulated; the platform proves geometric soundness, not that the object would *function*. And
*emergent proportion* is advisory — an **explicit user-stated dimension** is now enforced by the
`size_envelope` gate, but the overall proportion of a mated assembly is excluded from the token and
only loosely audited, so "right-sized" beyond a stated limit is loose.

In short: expect a **sound, coherent, cleanly-mated, recognizable, delivered** model every time — and
a primitive-built one whose **form realism** and **physical function** are bounded by primitives and
by an advisory critic, not guaranteed. The fast-rlm engine itself is unmodified; every fix is
host-side. The full story is in **`fix.md`**.
