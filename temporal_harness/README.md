# temporal_harness — durable orchestration + a learning trace store for ForgeCAD

A **self-contained, non-invasive** layer that wraps ForgeCAD. It changes **no** existing file: the
plain `python orchestrator.py` path is untouched, and the offline test suite needs **no** Temporal
dependency. Turn it on only when you want it.

## The two layers (and why they're separate)

The problem statement (`docs/AI_Harness_ForgeCAD_Magazine.html`) is explicit that Temporal should
record **coarse workflow stages, not every primitive call** — otherwise the event history explodes
and orchestration gets confused with geometry execution. So we split responsibilities:

1. **Temporal (durable orchestration spine)** — coarse stages per run:
   `create_run → clarify? → rlm_design (heartbeats) → host_finalize → export_finalize → ingest`.
   Fine RLM tool steps are **not** Temporal activities (history explosion). Heartbeats + `tracer.emit`
   give live progress. `host_finalize` is retriable from saved plan state. Query `get_progress` for
   live phase. Needs `temporalio` + a Temporal server. Prefer `./scripts/forgecad up`
   (ports 7234/8234 by default).

2. **Trace / evidence store (the learning data)** — `trace_store.py` (SQLite) + `ingest.py` +
   `analytics.py` + **live `tracer.emit`** from `geometry_server` / `host_mcp`. Fine-grained:
   every BVR, compile_joints, validate_plan, load_skill, etc. Also mined post-hoc from JSONL.
   Pure stdlib `sqlite3`; works with **no temporalio installed**.

## Quick start — the offline trace/analytics layer (no Temporal needed)

```bash
PYTHONPATH=. .venv/bin/python -m temporal_harness.ingest      # mine logs/sessions/exports -> SQLite
PYTHONPATH=. .venv/bin/python -m temporal_harness.analytics   # print the harness dashboard
```

You'll see accepted vs best-effort, certified vs needs_review, the **top failing checks** (where the
system loses), avg build iterations, token spend, and the accepted-rate **trend by day and object
type**. (Runs whose `sessions/` artifact was cleaned over time are honestly bucketed `unknown`, not
counted as failures.)

## Quick start — the durable Temporal layer (opt-in)

```bash
# 1. install the extra dependency (kept out of the core requirements)
pip install -r temporal_harness/requirements.txt

# 2. Prefer: ./scripts/forgecad up  (Temporal gRPC :7234, Web UI :8234)
#    Avoid foreign stacks on :7233 — dual servers cause zombie workflows.
temporal server start-dev

# 3. run a worker (hosts the workflow + activities; needs your model creds + venv)
PYTHONPATH=. RLM_MODEL_API_KEY=... .venv/bin/python -m temporal_harness.worker

# 4. submit a durable run (watch it live in the Web UI)
PYTHONPATH=. .venv/bin/python -m temporal_harness.run "design a centrifugal compressor impeller"
# optional reference image:
FORGECAD_REFERENCE_IMAGE=/path/ref.png PYTHONPATH=. .venv/bin/python -m temporal_harness.run "design a chair"
```

Env knobs: `TEMPORAL_ADDRESS` (default `127.0.0.1:7234` via `ports.py`, shared by UI+worker+CLI), `TEMPORAL_NAMESPACE` (`default`),
`TEMPORAL_TASK_QUEUE` (`forgecad`), `FORGECAD_TRACE_DB` (trace SQLite path),
`FORGECAD_COST_IN_PER_MTOK` / `FORGECAD_COST_OUT_PER_MTOK` (optional cost rates).

## How to extend it (the modular seams)

- **Add a new durable stage:** write one `@activity.defn` in `activities.py` and add one
  `workflow.execute_activity(...)` line in `workflows.py`. Nothing else changes.
- **Track new data from anywhere:** either it's already in the logs (the ingester will pick it up),
  or call the fail-open emitter — `from temporal_harness import tracer; tracer.emit(run_id, "my_event", ...)`.
  No edits to the orchestrator/kernel required.

## Not included yet (deliberately)
- **Human-approval gate** — there's no human handoff yet, so no durable approval wait.
- **Live-replay regression** (re-running a curated prompt set on new models) — deferred until a
  prompt set + budget exist; the analytics layer here is its prerequisite.
