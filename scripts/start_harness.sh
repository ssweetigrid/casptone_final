#!/usr/bin/env bash
# start_harness.sh — bring up the whole ForgeCAD harness with ONE command:
#   bash scripts/start_harness.sh
#
# If the Temporal CLI + the temporalio SDK are both available, it starts the dev server and a
# worker in the background (cleaned up on exit), then launches the UI in the foreground. Otherwise
# it explains how to enable Temporal and starts the UI in DIRECT mode (still fully usable).
set -euo pipefail
cd "$(dirname "$0")/.."          # repo root

PY="${PYTHON:-python}"
[ -x ".venv/bin/python" ] && PY=".venv/bin/python"

PIDS=()
cleanup() {
  for pid in "${PIDS[@]:-}"; do
    [ -n "${pid:-}" ] && kill "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

have_temporal_cli() { command -v temporal >/dev/null 2>&1; }
have_temporalio()   { "$PY" -c "import temporalio" >/dev/null 2>&1; }

if have_temporal_cli && have_temporalio; then
  echo "[harness] starting Temporal dev server (Web UI: http://localhost:8233) ..."
  temporal server start-dev >/tmp/forgecad_temporal.log 2>&1 &
  PIDS+=("$!")
  sleep 3
  echo "[harness] starting the worker ..."
  PYTHONPATH="$(pwd)" "$PY" -m temporal_harness.worker >/tmp/forgecad_worker.log 2>&1 &
  PIDS+=("$!")
  echo "[harness] Temporal up. Logs: /tmp/forgecad_temporal.log, /tmp/forgecad_worker.log"
else
  echo "[harness] Temporal not available — UI will run in DIRECT mode."
  echo "          To enable durable runs:  brew install temporal   (the CLI, separate from pip)"
  echo "          and:  pip install -r temporal_harness/requirements.txt"
fi

echo "[harness] starting the UI at http://127.0.0.1:${FORGECAD_UI_PORT:-8765}/  (Ctrl+C to stop everything)"
PYTHONPATH="$(pwd)" "$PY" ui_server.py
