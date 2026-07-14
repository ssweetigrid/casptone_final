#!/usr/bin/env python3
"""
forgecad_cli.py — single-command local control plane.

  python scripts/forgecad_cli.py up
  python scripts/forgecad_cli.py down
  python scripts/forgecad_cli.py status
  python scripts/forgecad_cli.py run "design a mug"

Uses dedicated Temporal ports by default (FORGECAD_TEMPORAL_PORT=7234, UI 8234)
to avoid clashing with other projects on :7233 (e.g. GAH Docker).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PID_DIR = ROOT / ".forgecad"
PID_DIR.mkdir(exist_ok=True)


def _py() -> str:
    v = ROOT / ".venv" / "bin" / "python"
    return str(v) if v.exists() else sys.executable


def _port_free(port: int, host: str = "127.0.0.1") -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) != 0
    finally:
        s.close()


def _http_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.5) as r:
            return 200 <= r.status < 500
    except Exception:
        return False


def _env() -> dict:
    env = dict(os.environ)
    # Align with temporal_harness.ports (single identity for UI + worker + CLI)
    try:
        sys.path.insert(0, str(ROOT))
        from temporal_harness.ports import apply_env
        env = apply_env(env)
    except Exception:
        tport = int(env.get("FORGECAD_TEMPORAL_PORT", env.get("TEMPORAL_PORT", "7234")))
        uiport = int(env.get("FORGECAD_TEMPORAL_UI_PORT", "8234"))
        env.setdefault("TEMPORAL_ADDRESS", f"127.0.0.1:{tport}")
        env["FORGECAD_TEMPORAL_PORT"] = str(tport)
        env["FORGECAD_TEMPORAL_UI_PORT"] = str(uiport)
    env.setdefault("TEMPORAL_NAMESPACE", "default")
    env.setdefault("TEMPORAL_TASK_QUEUE", "forgecad")
    env.setdefault("FORGECAD_UI_PORT", "8765")
    env.setdefault("PYTHONPATH", str(ROOT))
    return env


def cmd_status(_: argparse.Namespace) -> int:
    env = _env()
    tport = int(env["FORGECAD_TEMPORAL_PORT"])
    uiport = int(env["FORGECAD_TEMPORAL_UI_PORT"])
    uip = int(env.get("FORGECAD_UI_PORT", "8765"))
    info = {
        "temporal_grpc": not _port_free(tport),
        "temporal_ui": _http_ok(f"http://127.0.0.1:{uiport}"),
        "forgecad_ui": _http_ok(f"http://127.0.0.1:{uip}/"),
        "ports": {"temporal": tport, "temporal_ui": uiport, "ui": uip},
        "pids": {},
    }
    for name in ("temporal", "worker", "ui"):
        pf = PID_DIR / f"{name}.pid"
        if pf.exists():
            try:
                pid = int(pf.read_text().strip())
                os.kill(pid, 0)
                info["pids"][name] = pid
            except Exception:
                info["pids"][name] = None
    # dual 7233 warning
    if not _port_free(7233):
        info["warning_7233"] = "Something listens on :7233 (possibly foreign). ForgeCAD uses dedicated ports above."
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{uip}/api/health", timeout=2) as r:
            info["api_health"] = json.loads(r.read().decode())
    except Exception as e:
        info["api_health"] = {"error": str(e)}
    # Registry capacity (source of "At concurrent capacity" — independent of Live done badges)
    try:
        sys.path.insert(0, str(ROOT))
        from run_registry import RunRegistry, _persist_path
        reg = RunRegistry(persist=True)
        reg.prune_stale_active(force_clear_abandoned=True)
        info["registry"] = {
            "file": str(_persist_path()),
            "max_concurrent": reg.max_concurrent(),
            "active": reg.active_count(),
            "blocking": reg.blocking_runs(),
            "note": (
                "Live can show done while ghosts still block capacity. "
                "Clear with: ./scripts/forgecad runs clear"
            ),
        }
    except Exception as e:
        info["registry"] = {"error": str(e)}
    print(json.dumps(info, indent=2))
    return 0


def cmd_runs_clear(_: argparse.Namespace) -> int:
    """Free all capacity slots (ghost running/queued tickets). Does not kill Temporal."""
    sys.path.insert(0, str(ROOT))
    from run_registry import clear_persisted_actives
    cleared = clear_persisted_actives(reason="forgecad runs clear")
    print(json.dumps({"ok": True, "cleared": cleared, "n": len(cleared)}, indent=2))
    print("[forgecad] capacity slots released — restart UI if it was already running:")
    print("           ./scripts/forgecad down && ./scripts/forgecad up")
    print("           (or only restart ui_server so it reloads sessions/ui_runs.json)")
    return 0


def _spawn(name: str, cmd: list, env: dict, log_name: str) -> int:
    (ROOT / "logs").mkdir(exist_ok=True)
    log = open(ROOT / "logs" / log_name, "ab")
    p = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=log, stderr=log,
                         start_new_session=True)
    (PID_DIR / f"{name}.pid").write_text(str(p.pid))
    print(f"[forgecad] started {name} pid={p.pid}  log=logs/{log_name}")
    return p.pid


def cmd_up(args: argparse.Namespace) -> int:
    env = _env()
    tport = int(env["FORGECAD_TEMPORAL_PORT"])
    uiport = int(env["FORGECAD_TEMPORAL_UI_PORT"])
    uip = int(env.get("FORGECAD_UI_PORT", "8765"))
    py = _py()

    want_temporal = not args.direct
    if want_temporal:
        if not _port_free(tport):
            print(f"[forgecad] port {tport} busy — Temporal may already be up, or pick FORGECAD_TEMPORAL_PORT")
        elif subprocess.call(["which", "temporal"], stdout=subprocess.DEVNULL) != 0:
            print("")
            print("  ==================================================================")
            print("  Temporal CLI not installed  →  durable runs are DISABLED.")
            print("  The UI will still start in DIRECT mode, but runs will NOT appear")
            print("  in the Temporal Web UI. To enable durable Temporal runs:")
            print("      macOS:  brew install temporal")
            print("      Linux:  curl -sSf https://temporal.download/cli.sh | sh")
            print("              (docs: https://docs.temporal.io/cli)")
            print("  Then re-run:  ./scripts/forgecad up")
            print("  ==================================================================")
            print("")
            want_temporal = False
        else:
            _spawn("temporal",
                   ["temporal", "server", "start-dev",
                    "--port", str(tport), "--ui-port", str(uiport),
                    "--db-filename", str(PID_DIR / "temporal_dev.db")],
                   env, "forgecad_temporal.log")
            for _ in range(40):
                if not _port_free(tport):
                    break
                time.sleep(0.25)
            # Always kill any old worker first (stale code lacks create_run_activity)
            try:
                import signal as _sig
                out = subprocess.check_output(
                    ["pgrep", "-f", "temporal_harness.worker"], text=True, timeout=2)
                for pid_s in out.split():
                    try:
                        os.kill(int(pid_s), _sig.SIGTERM)
                        print(f"[forgecad] stopped stale worker pid={pid_s}")
                    except Exception:
                        pass
                time.sleep(0.8)
            except Exception:
                pass
            env = {**env, "FORGECAD_WORKER_BUILD": "v2-create_run"}
            _spawn("worker", [py, "-m", "temporal_harness.worker"], env, "forgecad_worker.log")
            time.sleep(1.5)

    if not _port_free(uip):
        print(f"[forgecad] UI port {uip} already in use — leave it or set FORGECAD_UI_PORT")
    else:
        _spawn("ui", [py, "ui_server.py"], env, "ui_server.log")
        time.sleep(2)

    print()
    print(f"  ForgeCAD UI:     http://127.0.0.1:{uip}/")
    print(f"  Health:          http://127.0.0.1:{uip}/api/health")
    print(f"  Multi-run API:   http://127.0.0.1:{uip}/api/runs")
    if want_temporal:
        print(f"  Temporal gRPC:   127.0.0.1:{tport}")
        print(f"  Temporal Web UI: http://127.0.0.1:{uiport}")
    else:
        print("  Temporal:        off (direct RLM mode)")
    print()
    print("  Stop with:  ./scripts/forgecad down")
    return 0


def cmd_down(_: argparse.Namespace) -> int:
    """Stop PID-file processes + any orphaned ForgeCAD UI/worker/start-dev on our ports.

    Also clears ghost active registry slots so the next `up` is not stuck at capacity.
    """
    # Free capacity bookkeeping (Live "done" ≠ registry slots)
    try:
        sys.path.insert(0, str(ROOT))
        from run_registry import clear_persisted_actives
        cleared = clear_persisted_actives(reason="forgecad down")
        print(f"[forgecad] cleared {len(cleared)} active registry slot(s)")
    except Exception as e:
        print(f"[forgecad] registry clear skipped: {e}")

    for name in ("ui", "worker", "temporal"):
        pf = PID_DIR / f"{name}.pid"
        if not pf.exists():
            continue
        try:
            pid = int(pf.read_text().strip())
            os.kill(pid, signal.SIGTERM)
            print(f"[forgecad] stopped {name} pid={pid}")
        except Exception as e:
            print(f"[forgecad] {name}: {e}")
        try:
            pf.unlink()
        except Exception:
            pass

    # Orphans not tracked in .forgecad/*.pid (UI-spawned stacks, dual start-dev, etc.)
    needles = (
        "ui_server.py",
        "temporal_harness.worker",
        "temporal server start-dev",
    )
    me = os.getpid()
    try:
        out = subprocess.check_output(["ps", "-ax", "-o", "pid=,command="], text=True)
    except Exception:
        out = ""
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pid_s, cmd = line.split(None, 1)
            pid = int(pid_s)
        except Exception:
            continue
        if pid in (me, os.getppid()):
            continue
        if any(n in cmd for n in needles):
            try:
                os.kill(pid, signal.SIGTERM)
                print(f"[forgecad] stopped orphan pid={pid} ({cmd[:60]})")
            except Exception:
                pass

    time.sleep(0.8)
    # Free dedicated + legacy Temporal ports if still held by temporal start-dev
    env = _env()
    ports = {
        int(env["FORGECAD_TEMPORAL_PORT"]),
        int(env["FORGECAD_TEMPORAL_UI_PORT"]),
        int(env.get("FORGECAD_UI_PORT", "8765")),
        7233, 8233, 7234, 8234, 8765,
    }
    for port in sorted(ports):
        try:
            r = subprocess.check_output(
                ["lsof", f"-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                text=True, stderr=subprocess.DEVNULL)
        except Exception:
            continue
        for pid_s in r.split():
            try:
                pid = int(pid_s)
                os.kill(pid, signal.SIGTERM)
                print(f"[forgecad] freed :{port} pid={pid}")
            except Exception:
                pass
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Submit a durable Temporal run if healthy, else print direct CLI hint."""
    env = _env()
    prompt = args.prompt
    try:
        # Prefer Temporal run module when worker is up
        cmd = [_py(), "-m", "temporal_harness.run", prompt]
        print(f"[forgecad] submitting: {prompt!r}")
        return subprocess.call(cmd, cwd=str(ROOT), env=env)
    except Exception as e:
        print(f"[forgecad] run failed: {e}")
        print(f"  fallback: {_py()} orchestrator.py")
        return 1


def main():
    ap = argparse.ArgumentParser(prog="forgecad", description="ForgeCAD control plane")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_up = sub.add_parser("up", help="Start Temporal (dedicated ports) + worker + UI")
    p_up.add_argument("--direct", action="store_true", help="UI only, no Temporal")
    p_up.set_defaults(func=cmd_up)

    p_down = sub.add_parser("down", help="Stop processes started by forgecad up")
    p_down.set_defaults(func=cmd_down)

    p_st = sub.add_parser("status", help="JSON health snapshot")
    p_st.set_defaults(func=cmd_status)

    p_run = sub.add_parser("run", help="Submit one durable run")
    p_run.add_argument("prompt")
    p_run.set_defaults(func=cmd_run)

    p_runs = sub.add_parser("runs", help="Registry capacity helpers")
    p_runs_sub = p_runs.add_subparsers(dest="runs_cmd", required=True)
    p_clear = p_runs_sub.add_parser(
        "clear", help="Clear ghost running/queued slots (fixes 'At concurrent capacity')")
    p_clear.set_defaults(func=cmd_runs_clear)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
