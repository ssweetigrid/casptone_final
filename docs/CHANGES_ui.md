# UI redesign + Temporal truthfulness (2026-07)

## Why
After multi-day restarts the UI still *looked* like Temporal was “on”, but the **Temporal Dashboard** opened a dead tab. Live runs also **collapsed every step** and **flickered renders** because the status page did a full meta-refresh every 3s. The gallery only showed **6** images. The home page did not communicate platform capabilities (agent/host split, joints, token, etc.).

Related prior capability work (layout joints) is documented in [`CHANGES_joints.md`](./CHANGES_joints.md).

## Root cause — Temporal false positive
- Badge only probed **gRPC** `localhost:7233`.
- On this machine `:7233` was owned by **another project’s Docker Temporal** (GAH `gah-temporal`), not ForgeCAD’s `temporal server start-dev`.
- ForgeCAD CLI Web UI is **`http://localhost:8233`** — it was **not listening**.
- GAH’s Temporal UI (if present) is often on **`:8088`**, which the ForgeCAD nav never used.
- Result: badge “on”, Dashboard broken, worker may attach to a **foreign** server.

## Fixes

### Temporal honesty
- Multi-signal status: `grpc_reachable`, `web_ui_reachable`, `worker_alive`, `owned_by_ui`, `foreign_grpc`, `health` ∈ {healthy, partial, off}.
- Amber **partial** when gRPC is up but Web UI is down / foreign.
- Dashboard link opens Web UI only when reachable; otherwise routes to `/temporal` diagnostics with conflict guidance.
- Start stack warns on port conflict and can pass `--port` / `--ui-port` to `temporal server start-dev`.

### Live run UX
- Removed full-page `<meta refresh>` while running.
- New `GET /api/status` JSON + `ui/static/forgecad.js` poll (~2.5s).
- `<details data-persist>` open state kept in `sessionStorage` (steps stay readable).
- Expand all / Collapse all for steps.

### Gallery
- New `/gallery?run=current|<folder>` — **all** PNGs for a run (no cap of 6).
- Live strip still shows latest ~12 with link to full gallery.
- Lightbox (← → Esc) for full-size viewing.

### Visual system
- `ui/static/forgecad.css` — dark “precision workshop” theme (graphite + teal).
- Landing hero + six capability cards (agent/host, joints, kernel, token, renders, Temporal).
- Sticky nav with brand mark and honest Temporal chip.

## Files
| Path | Role |
|------|------|
| `ui_server.py` | Routes, Temporal status, `/api/status`, `/gallery`, shell |
| `ui/static/forgecad.css` | Design system |
| `ui/static/forgecad.js` | Poll, lightbox, details persistence |
| `tests/test_ui_temporal_status.py` | Health truth table + page smoke |
| `scripts/start_harness.sh` | Startup hints for port conflicts |

## Full system startup

```bash
cd /Users/makumar/Documents/forgecad_v5
source .venv/bin/activate

# If Temporal badge is "partial" / Dashboard dead — free port 7233 from foreign Docker:
#   docker stop gah-temporal gah-temporal-ui gah-temporal-db

# One command (Temporal CLI + worker + UI when available):
bash scripts/start_harness.sh
# UI:        http://127.0.0.1:8765/
# Temporal:  http://localhost:8233   (must respond — not just :7233)

# Manual:
#   temporal server start-dev --port 7233 --ui-port 8233
#   PYTHONPATH=. python -m temporal_harness.worker
#   PYTHONPATH=. python ui_server.py

# Optional history backfill for /runs:
#   PYTHONPATH=. python -m temporal_harness.ingest
```

Env: `FORGECAD_UI_PORT` (default 8765), `TEMPORAL_ADDRESS` (default localhost:7233), `TEMPORAL_UI_URL` (default http://localhost:8233), `FORGECAD_UI_TEMPORAL=1`.
