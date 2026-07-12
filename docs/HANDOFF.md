# Team handoff — ForgeCAD (what works, how to demo, what not to claim)

## Single command (preferred)

```bash
cd /Users/makumar/Documents/forgecad_v5
source .venv/bin/activate
./scripts/forgecad up          # Temporal on :7234 + worker + UI :8765
./scripts/forgecad status      # JSON health
./scripts/forgecad down        # stop
# Docker (full stack, isolated ports): docker compose up --build
```

| Page | URL |
|------|-----|
| New run | http://127.0.0.1:8765/ |
| **Live multi-run board** | http://127.0.0.1:8765/board |
| **My dashboard (tokens/cost)** | http://127.0.0.1:8765/me |
| Login (if `FORGECAD_AUTH=1`) | http://127.0.0.1:8765/login |
| Focused live | http://127.0.0.1:8765/status |
| Review / Approve | http://127.0.0.1:8765/review |
| Benchmark | http://127.0.0.1:8765/benchmark |

**Multi-run** = several *design jobs* at once (not “many parts in one CAD”).  
**Docker** packages the stack; **`forgecad up`** is the same stack on a laptop without rebuild.

### If you see `Workflow execution failed` / `create_run_activity … not registered`

**Cause:** Temporal worker is still running **old code** after a pull. The RLM never started.  
**Fix (only when no jobs are running):** Temporal page Stop → Start, or  
`./scripts/forgecad down && ./scripts/forgecad up`. Or use direct mode.

### If starting a **new** run makes the **previous** Temporal run fail

**Cause (fixed in code):** restarting the worker mid-flight kills all activities (heartbeat timeout).  
**Rule:** one long-lived worker; many concurrent workflow IDs. Do **not** restart worker while board shows `running`.

Temporal defaults to **dedicated ports** (gRPC `7234`, Web UI `8234`) so host GAH on `:7233` does not collide.

**Multi-run / multi-user:** several designs can be accepted at once (cap `FORGECAD_MAX_CONCURRENT_RUNS`, default **2**).  
Heavy CAD/RLM execution is further limited by `FORGECAD_GEOMETRY_PARALLELISM` (default **1**) so parallel jobs **queue** instead of thrashing CPU/API.  
Board UI + `GET /api/runs`, `/api/runs/{id}/timeline`, soft user via `X-User`.

**Observability:** Temporal shows **coarse stages** (`create_run` → `clarify` → `rlm_design` → `host_finalize` → `export_finalize` → `ingest`) + heartbeats (tool/verdict). Fine RLM tool timeline is on **Board** and SQLite tracer (not one Temporal activity per MCP call). Query `get_progress` on the workflow for live phase.

**Worker lifecycle:** do **not** restart the worker while jobs are running. UI Start Temporal now soft-ensures the worker (no kill if alive). UI exit keeps the worker by default (`FORGECAD_KEEP_WORKER=1`). Explicit Temporal → Stop forces kill.

### “STALLED?” / Quiet — read this before panicking

**Quiet ≠ Temporal crashed.** Live used to show `STALLED? No new renders/log for NNs` whenever previews stopped updating for >180s. That fires during **normal long LLM steps** (e.g. custom impeller CadQuery for 4+ minutes). Measured on `forgecad-ui-1783766328677`: **242s** between renders while Temporal continued and finished **Geometry PASS**.

| What you see | What it means |
|--------------|---------------|
| **Quiet (no new preview)** | Still designing — check Board timeline / Temporal Web / phase |
| **Temporal RUNNING** | Backend alive — do not kill worker |
| **exports/…/output_*.stl** or phase `finalized` | Geometry OK on disk — UI reconciles to **done** even if watcher lagged |
| Real fail | Workflow FAILED/heartbeat timeout **and** no final export |

UI now: multi-signal liveness (renders + log + tracer + pipeline state), disk/Temporal **reconcile** on every `/api/status`, registry persisted under `sessions/ui_runs.json`, watchers reattached on UI boot.

### “At concurrent capacity (2)” while Live shows done

**Cause:** capacity counts **registry slots** in `sessions/ui_runs.json` (`running`/`queued`/`quiet`), not the Board’s done list. Ghost tickets (tests, abandoned creates) survive `forgecad up` until pruned.

```bash
./scripts/forgecad status          # see registry.blocking
./scripts/forgecad runs clear      # free all active slots
./scripts/forgecad down && ./scripts/forgecad up   # down also clears actives
# or in UI: capacity error page → “Clear abandoned slots”
```

Full setup: **`README.md` → Quick start**.

## Architecture in one sentence

**RLM (fast-rlm: Deno + Pyodide)** proposes a `GeometryPlan` via MCP; the **host** builds
(CadQuery/OCP), verifies (MeshLib battery), mints an HMAC **token**, exports STL/STEP, and banks
the best candidate. Humans Approve for product **PASS**. The RLM never runs CAD in its sandbox.

## Is this enough to hand off to the team?

**Yes for a team demo / internal evaluation** if you follow the rules below.  
**Not “production complete”** (auth, multi-user, SLA Temporal, multi-part form quality under unbounded detail).

| Layer | Status |
|-------|--------|
| Host grade path (schema → build → verify → token) | Solid |
| Joint layout (`compile_joints` / `compile_member`) | Solid (unit-tested) |
| Bag-of-parts / vacuous assembly integrity | Solid (unit-tested) |
| Human review (`/review`) | Solid — restart UI after pull so routes load |
| Multi-part *form* quality (cars, detailed fans) | Soft — Geometry OK often; looks concept |
| MVP first-pass / p50 latency gates | Often **red** on log scorecard — **do not claim green** |
| Delivered capability (tokened exports) | **Strong** — recent handoffs ~100% token+STL when a run finished |
| Temporal durable mode | Optional; unsafe if dual stack on :7233 |

## Capability vs MVP scorecard (read this)

```bash
python scripts/run_benchmark.py --from-exports   # what we actually ship
python scripts/run_benchmark.py --from-logs       # strict single_solid MVP gates
```

- **Exports/capability** answers: “Can the platform deliver host-proven geometry?”  
- **MVP logs** answers: “Are we fast/first-pass on single_solid only?”  

Show **both**. Capability is usually what the product can do; MVP red means optimize latency next, not that the kernel is fake.

## How to run (default safe path)

```bash
cd /Users/makumar/Documents/forgecad_v5
source .venv/bin/activate
python ui_server.py          # http://127.0.0.1:8765
```

1. **New run** — leave **Temporal unchecked** (direct RLM path).  
2. Single-part demo (impeller / mug) or multi-part concept (heli / simplified fan).  
3. **Live** tab — plans, verdicts, renders.  
4. **Review** — Geometry OK → Approve → only then say product PASS.  
5. **Benchmark** — capability table + MVP table.

### Temporal (optional)

Only if badge is **healthy** and **one** process owns `:7233`.  
If Docker `gah-temporal` and ForgeCAD `start-dev` both listen, durable mode is **disabled** (UI falls back to direct). Fix: stop one stack, e.g. `docker stop gah-temporal gah-temporal-ui gah-temporal-db` **only if** your team does not need GAH.

## Critical offline checks

```bash
export PRIMITIVES_JSON_DATA="$(cat schemas/primitives.json)" PYTHONPATH=. RLM_MODEL_API_KEY=dummy
.venv/bin/python tests/test_joint_compile.py
.venv/bin/python tests/test_acceptance_integrity.py
.venv/bin/python tests/test_layout_affordance.py
.venv/bin/python tests/test_ui_temporal_status.py
```

## Product language

| Say | Do not say |
|-----|------------|
| Geometry OK + token from host | “The AI passed the design” |
| Needs human review | “Certified Mini Cooper” for blocky concept |
| PASS (human approved) | PASS just because session saved |
| Multi-part is capability beyond MVP latency claim | Multi-part always under 5 minutes |

## Known limits (honest)

- Unbounded “industry standard detail” multi-part can thrash (fuse thin wires, long RLM loops). Host now escalates fuse thrash advice; still not freeform industrial CAD.  
- Form critic is advisory; human is the product gate.  
- Restart `ui_server.py` after git pull so `/review` and `/benchmark` load.

## Docs map

| File | Purpose |
|------|---------|
| `README.md` | System map (RLM + host) |
| `docs/MVP_PRESENTATION.md` | Talk track |
| `docs/HANDOFF.md` | This file |
| `fix.md` | Historical failure modes |
| `docs/CHANGES_*.md` | Feature changelogs |
