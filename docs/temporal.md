# ForgeCAD Harness — Temporal + Trace Store + UI

This document explains the **harness layer** that wraps ForgeCAD: how it is built, how everything
connects, the data we capture, and what is planned next. It is the "reusable harness for CAD agents"
the problem statement calls for — *durable execution, trace capture, and model improvement* around
the deterministic ForgeCAD engine.

---

## 1. The two layers (and why they are separate)

The problem statement is explicit (`docs/AI_Harness_ForgeCAD_Magazine.html`): **Temporal should record
coarse workflow stages, not every primitive call** — otherwise the event history explodes and
orchestration gets confused with geometry execution; the **runtime trace** is the detailed evidence
layer for evals and improvement. So responsibilities are split:

| Layer | Module(s) | Role | Granularity | Needs |
|-------|-----------|------|-------------|-------|
| **Durable orchestration** | `temporal_harness/workflows.py`, `activities.py`, `worker.py`, `run.py` | Survive crashes/retries; auditable run | **Coarse stages**/run: `create_run` → `clarify?` → `rlm_design` (heartbeats) → `host_finalize` (retriable) → `export_finalize` → `ingest` (+ optional approval signal) | `temporalio` + Temporal server (opt-in) |
| **Trace / evidence store** | `trace_store.py`, `ingest.py`, `analytics.py`, **`tracer.emit` (live)** | Learning + live tool timeline: BVR, compile_joints, validate_plan, … | per-run + per-tool/event | stdlib `sqlite3` |
| **UI** | `ui_server.py` + `run_registry.py` | Multi-run / soft multi-user; `/api/runs*` | concurrent runs | stdlib http.server |

### Why not one Temporal activity per RLM tool call?

Temporal history would explode (60+ steps × tools). Resuming mid-booleanQuery fuse is not meaningful.
**Heartbeats** on `run_pipeline` show live tool/verdict progress in Temporal Web UI; **tracer.emit**
records full timeline for the product UI and analytics.

The trace store is **always** populatable (it mines ForgeCAD's existing `logs/` + `sessions/` +
`exports/` with zero engine changes). Temporal is **optional** — turn it on for durability/audit.

---

## 2. Architecture & flow

```mermaid
flowchart TD
  U([User]) --> UI[ui_server.py  127.0.0.1]
  UI -->|/clarify| GQ[orchestrator.generate_clarification_questions]
  GQ --> UI
  UI -->|/run + answers + optional image| SW{use Temporal?}
  SW -->|yes & reachable| TW[Temporal: start ForgeCADRunWorkflow]
  SW -->|no / unavailable| DIR[direct: run_pipeline thread]
  TW --> WK[Temporal worker -> activities]
  WK --> RP
  DIR --> RP
  subgraph ACT[activities = thin wrappers over EXISTING code]
    RP[run_pipeline_activity -> orchestrator.run_pipeline]
  end
  RP --> ENG[ForgeCAD engine: clarify, build/verify loop, token gate, export, checkpoint]
  ENG -->|writes| ART[(logs/ + sessions/ + exports/ + renders/)]
  ART --> ING[ingest -> SQLite trace store]
  ING --> AN[analytics report]
  ART --> UI
  ING --> UI
  TW -.workflow id.-> TUI[Temporal Web UI :8233]
  UI -.link.-> TUI
```

**Step by step:**
1. **Prompt + (optional) reference image** in the UI → `/clarify`.
2. **Clarifying questions** are generated host-side (one LLM call) and shown; the user answers
   in-page (or "use standard defaults"). Answers are gathered *before* the run.
3. **Run** (`/run`): if "Durable run via Temporal" is selected AND a server is reachable, the UI
   starts `ForgeCADRunWorkflow` (passing the gathered clarifications, so the clarify stage is
   skipped — no signals needed). Otherwise it runs `orchestrator.run_pipeline` directly in a thread.
   A banner shows the active mode; in Temporal mode it links the workflow in the Temporal Web UI.
4. **The engine runs unchanged** — clarify (skipped if answers provided), the agent's
   build→verify→render loop, the token gate, authoritative build/verify, export, checkpoint.
5. It **writes the usual artifacts** (`logs/*.jsonl`, `sessions/`, `exports/`, `renders/`).
6. **Ingest** folds those artifacts into the **SQLite trace store**; **analytics** aggregates them.
7. The **UI `/status`** reads the live log + renders + trace store + the saved plan and shows
   everything in one place.

---

## 3. What we capture, in detail

The trace store (`temporal_harness/forgecad_traces.db`, override with `FORGECAD_TRACE_DB`):

**`runs` table** — one row per run:
`run_id, started_at, prompt, title, had_reference, num_clarifications, assembly_kind, outcome
(accepted/besteffort/unknown), final_verdict, trust_tier, num_build_iterations, prompt_tokens,
completion_tokens, est_cost, duration_s, primitives_used, measured_bbox, log_file, export_paths,
source,` **`plan_json`** (the full FINAL GeometryPlan), **`cadquery_code`** (the **whole-design**
CadQuery script — see §3.1).

**`events` table** — one row per build/verify iteration:
`run_id, step, event_type, verdict, failing_checks, fidelity_status, token_minted, primitive_types,
detail,` **`png`** (the render produced for that build).

**`steps` table** — one row per agent step (the deep RLM trace, see §3.2):
`run_id, step, ts, event_type,` **`code`** (the full code the agent generated — its action +
reasoning-as-comments), **`output`** (the response), **`tools`** (the MCP tool calls parsed from the
code, as `server.tool`), `prompt_tokens, completion_tokens,` **`llm_ms`/`exec_ms`** (per-step
latency), `has_error, verdict`.

So we retain: the **full plan** and a runnable **CadQuery script** for every object; every
**build/verify verdict + failing checks + fidelity + token**; **token spend**; the **outcome**; the
**renders**; and the **complete per-step RLM working** (code, output, tool calls, tokens, latency).

> Honesty note: older runs whose `sessions/` artifact was cleaned over time are bucketed `unknown`
> (not `failed`); the accepted-rate is computed over *assessable* runs only.

### 3.1 The whole-design CadQuery export (`cad_kernel/cq_export.py`)

`plan_to_script(plan)` reconstructs a **single, runnable CadQuery script for the entire design** from
the verified plan. It is **text-only** (reads the `primitives.json` templates; imports nothing heavy
at generation time, so ingest stays light and fail-open). Faithfulness:
- **Primitive / contour geometry is EXACT** — it emits each step's `primitives.json` template filled
  with the same params the kernel used (e.g. `cq.Workplane("XY").cylinder(30, 20)`,
  `twisted_loft([...], [...])`).
- **`custom` steps are emitted verbatim** (the agent's hand-written CadQuery).
- **Patterns** (radial/linear) are unrolled into loops; **modifiers** (fillet/chamfer/shell) are
  applied to the running result.
- **Relational `attach` placement** is **EXACT when a build trace is supplied** (the run-time export
  and the on-demand `/handoff` path pass the kernel's `meta["build_trace"]`, so attached parts get
  their real resolved `.translate(...)` — see §3.3). Without a trace (e.g. the bulk log-ingest path,
  where the kernel meta isn't in the log) it falls back to an **approximation**, clearly labelled in
  the script header. The authoritative build is always the kernel executing the plan.

The script is shown in `/run_detail` and downloadable as a `.py` via **`/cqscript?run_id=…`**. (This
is why every run — even one built purely from primitives — now yields full CadQuery, not just runs
that used `custom`.)

### 3.2 Deep RLM trace — "what it does, and how"

The fast-rlm engine already logs everything it exposes to `logs/geometry_planning_*.jsonl`: per step
the **full code it generated** (which contains the tool calls, the plan dicts, and any reasoning the
model writes as comments), the **output/response**, the **token usage**, and **timestamps**. The
ingester parses this (zero engine change) into the `steps` table and the UI surfaces it as:
- a **Tool-call timeline** — every MCP tool the RLM called, in order: *step · time · `server.tool` ·
  verdict (for build/verify) · llm_ms · exec_ms*; and
- **Inner steps** — per step, the **full code** + **full output** + tokens + latency.

Analytics adds **tool-usage frequency** and **average step latency / tool-calls-per-run** so you can
see *where the agent spends effort and where it loses* across runs.

> Honest boundary: the engine exposes **no separate hidden chain-of-thought** (`reasoning_tokens=0`).
> For this code-RLM, its "reasoning" *is* the code + comments it writes — which we now capture in
> full. Capturing *untruncated* tool inputs/outputs (the engine tail-truncates step output to ~1500
> chars) is a clean future step: fail-open `tracer.emit` hooks inside the **host** MCP wrappers
> (`host_mcp.py`/`geometry_server.py`, which are not the engine) with run-id propagation.

### 3.3 Exact ForgeCAD handoff — parametric, buildable, exact

A verified design ships with **two complementary handoff artifacts**, both exact:

1. **STEP (`exports/<title>.step`)** — the industry-standard **B-rep** handoff. Exact geometry, baked
   placement; any CAD tool (incl. ForgeCAD) imports it. Not parametric/editable.
2. **`forgecad.handoff.v1` JSON (`exports/<title>.handoff.json`) + exact CadQuery
   (`exports/<title>.cq.py`)** — the **parametric/feature** handoff. Per feature: `operation`,
   `parameters` (or verbatim `cadquery_code` for custom steps), `pattern`, and the **EXACT resolved
   placement** — plus the `measured_bbox` and the `verification_token` as proof. This is what lets
   ForgeCAD rebuild the design as editable features.

**How placement is made exact (`cad_kernel/handoff.py` + `cq_export.py`).** The hard part is `attach`:
the kernel resolves a mated part's position *at build time* (bbox anchors + a contact snap), so a
plan-only reconstruction can only approximate it. We close that gap with an **observational build
trace**: `kernel.build_plan` records, into a new `meta["build_trace"]` key, the exact resolved
transform per feature — canonically **rotate-about-origin (X→Y→Z) then translate(T)** — where for an
absolute step `T = rotate_vec(position, rotation)`, for an attached step `T = center(placed) −
center(raw)`, plus the per-group **snap delta** for assemblies. The handoff JSON and the exact
CadQuery are *both rendered from (plan semantics + this trace)* — siblings, neither derived from the
other. So an attached part comes out as a real `.translate((…))`, not an approximation.

> The trace is **purely observational**: it only serializes values `build_plan` already computed,
> wrapped in try/except and attached as a meta key. The **engine's geometry, verdict, and returned
> solid are byte-identical** with or without it — proven by `tests/test_build_trace.py`
> (`test_engine_invariance_when_trace_raises`: even when the recorder is forced to raise, the solid's
> volume, bbox, and per-step status are unchanged). Generation is fail-open everywhere.

The UI surfaces both under **ForgeCAD handoff** in `/run_detail` with **Download .handoff.json**
(`/handoff?run_id=` — served from the store, or generated on demand by re-building the plan to get
the exact trace) and **Download .py** (`/cqscript?run_id=`). The trace store keeps `handoff_json` +
the `verification_token` string per run.

---

## 4. What is implemented now

- **Trace store** (`trace_store.py`) — SQLite schema + idempotent migrations (`ALTER TABLE` add-column),
  fail-safe upsert/insert/query, JSON round-tripping (incl. `plan_json`).
- **Ingester** (`ingest.py`) — mines `logs/`+`sessions/`+`exports/` into the store with zero engine
  changes; captures plans, CadQuery code, build events, render paths, outcome (via session
  time-correlation), token spend.
- **Analytics** (`analytics.py`) — summary, by-object-type, top failing checks, accepted-rate trend;
  `render_report()` dashboard. `python -m temporal_harness.analytics`.
- **Tracer** (`tracer.py`) — fail-open `emit()` / `record_run()` plug-in seam for future producers.
- **Temporal** (`workflows.py`/`activities.py`/`worker.py`/`run.py`) — `ForgeCADRunWorkflow` over
  coarse stages (Clarify → Build/Verify/Export → Ingest), thin activities over the *existing*
  orchestrator functions, retries, honors UI-provided clarifications.
- **UI** (`ui_server.py`) — single page: prompt+image → clarify → run (Temporal or direct, with a
  mode banner + Temporal Web UI link) → live build-verdict table, per-step code (plans + CadQuery),
  inline renders, and a final panel with the full plan JSON + CadQuery code + STL/STEP downloads.
  Local-only, path-traversal-guarded file serving.

---

## 5. What is planned next

- **Live per-event `tracer.emit` hooks** inside the run (real-time trace instead of post-run ingest).
- **Richer per-iteration plan snapshots** (every build's plan, not only the final).
- **Eval / replay regression flywheel** — replay a curated prompt set against new models / primitive
  schemas / verifier rubrics, score against the trace store, and surface where the runtime/model
  regresses. (Analytics here is its prerequisite.)

## 6. What MUST be done in the future (before production)

- **Human-approval gate** — a durable "approve before export/handoff" wait, once ForgeCAD has a human
  handoff (intentionally omitted now).
- **Deployment & retention** — Temporal Cloud or a managed cluster; history/trace retention policy.
- **AuthN/Z on the UI** — it is currently 127.0.0.1-only with no auth; add auth before any network
  exposure.
- **Trusted-label graduation to fine-tuning / distillation** — only vetted traces feed model
  improvement, to avoid training on noisy geometry mistakes.

---

## 7. Connections (module → what it touches)

| Module | Connects to |
|--------|-------------|
| `ui_server.py` | `orchestrator.generate_clarification_questions` / `run_pipeline`; the Temporal client (`_start_temporal`); reads `logs/`, `renders/`, `sessions/`, `exports/`; serves files (path-guarded) |
| `temporal_harness/activities.py` | `orchestrator.load_run_config` / `gather_clarifications` / `run_pipeline`; `ingest.ingest_all` |
| `temporal_harness/workflows.py` | the three activities (coarse stages) |
| `temporal_harness/ingest.py` | reads `logs/`+`sessions/`+`exports/` → writes `trace_store` |
| `temporal_harness/analytics.py` | reads `trace_store` |
| `temporal_harness/tracer.py` | writes `trace_store` (optional, for future producers) |

ForgeCAD's engine (`orchestrator.py`, `cad_kernel/*`) is **unchanged** and unaware of the harness —
the harness wraps and observes it.

---

## 8. How to run

**Offline analytics (no Temporal needed):**
```bash
PYTHONPATH=. .venv/bin/python -m temporal_harness.ingest      # mine artifacts -> SQLite
PYTHONPATH=. .venv/bin/python -m temporal_harness.analytics   # print the dashboard
```

**The UI (direct mode, no Temporal):**
```bash
.venv/bin/python ui_server.py        # open http://127.0.0.1:8765/
```
The UI has a top nav: **New run · Runs · Analytics · Temporal Dashboard** + a live Temporal status
badge. `/runs` lists every past run; clicking one opens `/run_detail` — the FULL inner-loop view for
that run: the plan JSON, the CadQuery code, every build/verify verdict, the renders, and the
code-per-step timeline. `/analytics` renders the dashboard in the browser. Small **(i) info buttons**
explain each field on hover. A direct UI run auto-ingests, so it shows up in `/runs` immediately.

> The RLM's inner build/verify loop runs inside a single session and is **one** Temporal activity —
> Temporal does NOT track it (by design: coarse stages only). That inner detail is captured in the
> trace store + the JSONL log and is fully browsable at `/runs` → a run → plan, CadQuery code, every
> verdict, renders.

**Durable runs via Temporal (opt-in):**
> **One-click control:** open the UI's **Temporal** page (top nav) and press **Start Temporal** — it
> launches the dev server + worker for you and cleans them up when the UI exits (the `temporal` CLI
> must be installed once; it's a separate install from the pip SDK). Manual commands below remain an
> alternative. (Activities are import-clean so the workflow registers in Temporal's sandbox without a
> RestrictedWorkflowAccessError.)
> The **Temporal CLI** (which provides `temporal server start-dev` + the Web UI) is a **separate
> install** from the `temporalio` Python SDK. `pip install temporalio` gives the SDK only.
```bash
brew install temporal                     # the CLI (macOS); or: curl -sSf https://temporal.download/cli.sh | sh
pip install -r temporal_harness/requirements.txt    # the temporalio SDK
# easiest — one command brings up the dev server + worker + UI (Ctrl+C stops all):
bash scripts/start_harness.sh
# ...or run the pieces yourself:
temporal server start-dev                 # Web UI: http://localhost:8233
PYTHONPATH=. RLM_MODEL_API_KEY=... .venv/bin/python -m temporal_harness.worker
PYTHONPATH=. .venv/bin/python -m temporal_harness.run "design a centrifugal impeller"   # headless
```
Env: `TEMPORAL_ADDRESS` (`localhost:7233`), `TEMPORAL_NAMESPACE` (`default`), `TEMPORAL_TASK_QUEUE`
(`forgecad`), `FORGECAD_TRACE_DB`, `FORGECAD_UI_PORT` (`8765`), `FORGECAD_UI_TEMPORAL=1` (default the
UI to Temporal mode), `FORGECAD_COST_IN_PER_MTOK`/`FORGECAD_COST_OUT_PER_MTOK` (optional cost rates).
