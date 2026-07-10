"""
ui_server.py — the single-page LOCAL UI for ForgeCAD.

One screen, end to end: type a prompt (+ optional reference image) -> answer the clarifying
questions -> run -> watch it live and see EVERYTHING in one place: the build/verify timeline, the
exact code the agent ran (so you can read the PLANS and the CadQuery code), the build-verdict table,
the rendered multi-view images, and a final panel with the full plan JSON + extracted CadQuery code
+ STL/STEP downloads.

Run modes:
  * direct (default): runs orchestrator.run_pipeline in a background thread (proven path).
  * temporal (opt-in checkbox / FORGECAD_UI_TEMPORAL=1): submits a durable ForgeCADRunWorkflow to a
    local Temporal dev server + worker, and links the Temporal Web UI. Falls back to direct if
    temporalio isn't installed or the server isn't reachable.

SECURITY: this is a LOCAL tool — it binds 127.0.0.1 only and has NO authentication. The file-serving
endpoints reject path traversal and only serve from renders/ and exports/ inside the repo. Do not
expose it to a network without adding auth.

Pure standard library. Single run at a time (testing/demo tool).
"""

import atexit
import cgi
import html
import json
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
REFS = ROOT / "refs"; REFS.mkdir(exist_ok=True)
LOGS = ROOT / "logs"
RENDERS = ROOT / "renders"
EXPORTS = ROOT / "exports"
STATIC = ROOT / "ui" / "static"
STATIC.mkdir(parents=True, exist_ok=True)

print("Starting ForgeCAD UI server, loading 3D kernels (this may take a few seconds)...", flush=True)
import orchestrator  # noqa: E402
try:
    import plan_store  # noqa: E402
except Exception:
    plan_store = None

_RUN = {"status": "idle", "result": None, "error": None, "prompt": None,
        "log": [], "start_ts": 0.0, "mode": "direct", "workflow_id": None,
        "review_key": None}
_LOCK = threading.Lock()
# The Temporal watcher daemon thread (Task 1): tracked so the /run busy-check can detect a dead or
# finished watcher and never let a stale "running" permanently wedge the UI.
_WATCH_THREAD = None

try:
    import review_store  # noqa: E402
except Exception:
    review_store = None


def _safe_label(label: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in (label or "plan"))[:60]


# ----------------------------------------------------------------- live log capture
class _Tee:
    def __init__(self, real):
        self._real = real

    def write(self, s):
        try:
            self._real.write(s)
        except Exception:
            pass
        if s and s.strip():
            with _LOCK:
                for ln in s.rstrip("\n").split("\n"):
                    _RUN["log"].append(ln)
                if len(_RUN["log"]) > 600:
                    del _RUN["log"][:200]
        return len(s)

    def flush(self):
        try:
            self._real.flush()
        except Exception:
            pass


def _current_log_file(since_ts):
    try:
        cands = [p for p in LOGS.glob("geometry_planning_*.jsonl")
                 if p.stat().st_mtime >= (since_ts - 2)]
        return max(cands, key=lambda p: p.stat().st_mtime) if cands else None
    except Exception:
        return None


def _parse_steps(log_file):
    """Return [{step, event_type, code, output, hasError, depth}] from the run's JSONL log."""
    steps = []
    if not log_file:
        return steps
    try:
        for line in open(log_file, encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except Exception:
                continue
            steps.append({"step": e.get("step"), "event_type": e.get("event_type"),
                          "code": e.get("code") or "", "output": e.get("output") or "",
                          "hasError": e.get("hasError"), "depth": int(e.get("depth", 0) or 0)})
    except Exception:
        return steps
    return steps


def _build_table(steps):
    """Compact per-build-verify table: (step, verdict, failing_checks, token_minted)."""
    rows = []
    import re
    vre = re.compile(r'"verdict"\s*:\s*"(PASS|FAIL)"')
    fre = re.compile(r'"name"\s*:\s*"([a-z_]+)"\s*,\s*"passed"\s*:\s*false')
    tre = re.compile(r'"verification_token"\s*:\s*"[0-9a-f]{16,}"')
    for s in steps:
        out = s["output"]
        m = vre.search(out)
        if not m:
            continue
        failing = sorted(set(fre.findall(out)))
        tok = bool(tre.search(out)) or ("TOKEN ISSUED" in out)
        rows.append((s["step"], m.group(1), failing, tok))
    return rows


def _recent_renders(since_ts, limit=12):
    """Recent renders for the live strip. Gallery uses _all_run_renders (no hard cap)."""
    try:
        # rglob: renders now live in per-run subfolders (renders/<run_label>/...); this also still
        # matches any legacy top-level PNGs (backward-compat).
        cands = [p for p in list(RENDERS.rglob("solid-*.png")) + list(RENDERS.rglob("output_*.png"))
                 + list(RENDERS.rglob("besteffort_*.png"))
                 if p.stat().st_mtime >= (since_ts - 2)]
        cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        if limit is None or limit <= 0:
            return cands
        return cands[:limit]
    except Exception:
        return []


def _all_run_renders(run_label: str = None, since_ts: float = None):
    """All PNGs for a run folder (or since timestamp). No artificial cap."""
    try:
        if run_label:
            # accept forgecad-ui-… or bare name
            label = run_label.strip().strip("/")
            folder = RENDERS / label
            if folder.is_dir():
                cands = sorted(folder.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
                return cands
        if since_ts:
            return _recent_renders(since_ts, limit=None)
        # all run folders newest first (flat list, capped for safety on global gallery)
        cands = sorted(RENDERS.rglob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        return cands[:500]
    except Exception:
        return []


def _http_reachable(url: str, timeout: float = 0.35) -> bool:
    """Cheap HTTP GET probe (for Temporal Web UI). Fail-open → False."""
    try:
        import urllib.request
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 500
    except Exception:
        return False


def _tcp_reachable(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host or "localhost", int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _render_url(path) -> str:
    """The /render?path= argument for a render file, as a ROOT-relative path (renders/<label>/<name>)
    so per-run subfolders resolve. _safe_serve still confines serving to renders/."""
    p = Path(path)
    try:
        rel = p.relative_to(ROOT)
    except ValueError:
        try:
            rel = Path("renders") / p.relative_to(RENDERS)
        except ValueError:
            rel = Path("renders") / p.name
    return urllib.parse.quote(str(rel))


def _resolve_render(png):
    """Resolve a stored/derived render reference to an existing file under renders/ (subfolder-aware).
    Accepts an absolute path, a ROOT-relative 'renders/...' string, or a bare name. Returns Path|None."""
    if not png:
        return None
    try:
        p = Path(png)
        if p.is_absolute():
            try:
                p.relative_to(RENDERS)               # confine to renders/
            except ValueError:
                return None
            return p if p.is_file() else None
        cand = ROOT / png
        if cand.is_file():
            return cand
        name = os.path.basename(str(png))            # fall back to a recursive basename search
        hits = sorted(RENDERS.rglob(name), key=lambda q: q.stat().st_mtime, reverse=True)
        return hits[0] if hits else None
    except Exception:
        return None


# ----------------------------------------------------------------- Temporal glue (optional)
def _temporal_available():
    try:
        import temporalio  # noqa: F401
        return True
    except Exception:
        return False


def _start_temporal(prompt, qa, image_path):
    """Start ForgeCADRunWorkflow; return workflow_id, or None so the caller falls back to direct."""
    if not _temporal_available():
        return None
    import asyncio
    from temporalio.client import Client
    addr = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
    tq = os.environ.get("TEMPORAL_TASK_QUEUE", "forgecad")
    ns = os.environ.get("TEMPORAL_NAMESPACE", "default")
    wid = f"forgecad-ui-{int(time.time())}"

    async def _go():
        client = await Client.connect(addr, namespace=ns)
        await client.start_workflow(
            "ForgeCADRunWorkflow",
            {"prompt": prompt, "clarifications": qa,
             "reference_image_path": image_path or None, "clarify": False},
            id=wid, task_queue=tq)
        return wid

    try:
        return asyncio.run(_go())
    except Exception as e:
        print(f"[ui] temporal start failed ({e}); falling back to direct run.")
        return None


# ----------------------------------------------------------------- HTML
def _config():
    return orchestrator.load_run_config()


def _info(tip: str) -> str:
    """A small circular (i) tooltip: shows `tip` on hover/focus. Accessible (tabindex)."""
    return f'<span class="info" tabindex="0" data-tip="{html.escape(tip)}">i</span>'


def _temporal_grpc_addr():
    addr = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
    host, _, port = addr.partition(":")
    return host or "localhost", int(port or "7233"), addr


def _temporal_ui_url() -> str:
    """ForgeCAD CLI `start-dev` Web UI (default :8233). Override with TEMPORAL_UI_URL."""
    return os.environ.get("TEMPORAL_UI_URL", "http://localhost:8233").rstrip("/")


def _temporal_reachable() -> bool:
    """Fast, fail-open TCP probe of the Temporal gRPC server. Never hangs.
    NOTE: gRPC up alone does NOT mean ForgeCAD's Web UI is up (foreign Docker Temporal
    may own :7233 while :8233 is dead). Prefer _temporal_status() for UI badges."""
    host, port, _ = _temporal_grpc_addr()
    return _tcp_reachable(host, port)


# ---- Temporal lifecycle MANAGED BY THE UI (no manual commands) ---------------------------------
_TPROCS = {"server": None, "worker": None}   # subprocess.Popen handles
_TLOCK = threading.Lock()


def _temporal_cli_installed() -> bool:
    return shutil.which("temporal") is not None


def _worker_alive() -> bool:
    """True if managed worker child is up OR an external ForgeCAD worker is running.

    External detection matters when the UI was restarted while
    `python -m temporal_harness.worker` was left running (common on the demo box).
    """
    p = _TPROCS.get("worker")
    if p is not None and p.poll() is None:
        return True
    return _forgecad_worker_process_running()


def _forgecad_worker_process_running() -> bool:
    """Best-effort scan for a live ForgeCAD Temporal worker (fail-open → False)."""
    try:
        out = subprocess.check_output(
            ["pgrep", "-fl", "temporal_harness.worker"], text=True, timeout=2)
        return "temporal_harness.worker" in (out or "")
    except Exception:
        return False


def _server_proc_alive() -> bool:
    p = _TPROCS.get("server")
    return p is not None and p.poll() is None


def _dual_temporal_listeners() -> bool:
    """True when more than one process is LISTENing on Temporal gRPC port.

    Dual ownership (Docker GAH + start-dev) causes ghost workflows ('not found').
    """
    try:
        _host, port, _addr = _temporal_grpc_addr()
        out = subprocess.check_output(
            ["lsof", f"-iTCP:{port}", "-sTCP:LISTEN"], text=True, timeout=3)
        lines = [ln for ln in (out or "").splitlines()
                 if ln.strip() and not ln.startswith("COMMAND")]
        return len(lines) >= 2
    except Exception:
        return False


def _temporal_status() -> dict:
    """Multi-signal Temporal health. Prevents false 'Running' when only foreign gRPC is up."""
    host, port, addr = _temporal_grpc_addr()
    ui_url = _temporal_ui_url()
    grpc = _tcp_reachable(host, port)
    web = _http_reachable(ui_url)
    owned = _server_proc_alive()
    worker = _worker_alive()
    dual = _dual_temporal_listeners()
    # Foreign stack: foreign gRPC without our Web UI, OR dual listeners on the port.
    foreign = bool(grpc and not owned and not web) or dual
    if dual:
        # Never claim healthy while two servers own :7233.
        health = "partial"
    elif grpc and worker and web:
        health = "healthy"
    elif grpc or worker or web or owned:
        health = "partial"
    else:
        health = "off"
    return {
        "cli": _temporal_cli_installed(),
        "sdk": _temporal_available(),
        "server_reachable": grpc,           # back-compat key
        "grpc_reachable": grpc,
        "web_ui_reachable": web,
        "web_ui_url": ui_url,
        "grpc_addr": addr,
        "worker_alive": worker,
        "owned_by_ui": owned,
        "foreign_grpc": foreign,
        "dual_listeners": dual,
        "health": health,
    }


def _start_temporal_stack():
    """Bring up the dev server + worker as managed subprocesses. Returns (ok, message). Robust:
    never double-starts; surfaces clear guidance if the CLI/SDK are missing or port is stolen."""
    with _TLOCK:
        if not _temporal_cli_installed():
            return (False, "Temporal CLI not installed. Install it (separate from the pip SDK): "
                           "`brew install temporal` (or curl -sSf https://temporal.download/cli.sh | sh).")
        if not _temporal_available():
            return (False, "temporalio SDK missing — `pip install -r temporal_harness/requirements.txt`.")
        try:
            LOGS.mkdir(exist_ok=True)
            st = _temporal_status()
            host, port, addr = _temporal_grpc_addr()
            ui_port = 8233
            try:
                from urllib.parse import urlparse
                ui_port = urlparse(_temporal_ui_url()).port or 8233
            except Exception:
                pass

            # Port conflict: gRPC already up but not our process and Web UI missing → foreign Temporal
            if st["grpc_reachable"] and not st["owned_by_ui"] and not st["web_ui_reachable"]:
                return (False,
                        f"Port {port} already has a Temporal gRPC server that is NOT ForgeCAD's "
                        f"(often another project's Docker Temporal). ForgeCAD Web UI at "
                        f"{_temporal_ui_url()} is down. Stop the other stack "
                        f"(e.g. `docker stop gah-temporal gah-temporal-ui gah-temporal-db`) "
                        f"or set TEMPORAL_ADDRESS / use free ports, then click Start again. "
                        f"See logs/temporal_server.log.")

            # server
            if not st["web_ui_reachable"] and not _server_proc_alive():
                # If nothing on gRPC either, start clean start-dev
                if not st["grpc_reachable"]:
                    slog = open(LOGS / "temporal_server.log", "ab")
                    cmd = ["temporal", "server", "start-dev",
                           "--port", str(port), "--ui-port", str(ui_port)]
                    _TPROCS["server"] = subprocess.Popen(
                        cmd, cwd=str(ROOT), stdout=slog, stderr=slog)
                    for _ in range(30):           # up to ~15s
                        if _http_reachable(_temporal_ui_url()) or _tcp_reachable(host, port):
                            break
                        time.sleep(0.5)
                    if not _tcp_reachable(host, port):
                        return (False, "Temporal server did not come up — see logs/temporal_server.log.")
                # gRPC already ours from a previous session — just ensure worker

            # worker
            if not _worker_alive():
                wlog = open(LOGS / "temporal_worker.log", "ab")
                env = {**os.environ, "PYTHONPATH": str(ROOT)}
                _TPROCS["worker"] = subprocess.Popen(
                    [sys.executable, "-m", "temporal_harness.worker"], cwd=str(ROOT),
                    env=env, stdout=wlog, stderr=wlog)
                time.sleep(2.0)
                if _TPROCS["worker"].poll() is not None:
                    return (False, "Worker exited immediately — see logs/temporal_worker.log.")

            st2 = _temporal_status()
            if st2["health"] == "healthy":
                return (True, f"Temporal is healthy (gRPC {addr}, Web UI {st2['web_ui_url']}, worker up).")
            if st2["grpc_reachable"] and st2["worker_alive"] and not st2["web_ui_reachable"]:
                return (True, f"Worker attached to gRPC {addr}, but Web UI {st2['web_ui_url']} is "
                              f"still unreachable — dashboard link will stay amber. "
                              f"If this is a foreign Temporal, start ForgeCAD's start-dev on free ports.")
            return (True, "Temporal worker is up.")
        except Exception as e:
            return (False, f"could not start Temporal: {type(e).__name__}: {e}")


def _stop_temporal_stack():
    """Terminate the worker then the server (fail-open). Called on /temporal/stop and at UI exit."""
    with _TLOCK:
        for key in ("worker", "server"):
            p = _TPROCS.get(key)
            if p is not None and p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=5)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
            _TPROCS[key] = None


atexit.register(_stop_temporal_stack)


def _tail(path, n=40):
    try:
        if path.exists():
            return "".join(path.read_text(errors="replace").splitlines(keepends=True)[-n:])
    except Exception:
        pass
    return ""


def _nav() -> str:
    """Sticky top navigation + honest Temporal chip (healthy / partial / off)."""
    st = _temporal_status()
    ui_url = st.get("web_ui_url") or _temporal_ui_url()
    # Dashboard: only open UI if reachable; otherwise send user to /temporal diagnostics
    if st.get("web_ui_reachable"):
        dash_href, dash_ext = ui_url, ' target="_blank" rel="noopener"'
        dash_tip = f"Opens Temporal Web UI ({ui_url})."
    else:
        dash_href, dash_ext = "/temporal", ""
        dash_tip = ("Temporal Web UI is not reachable. Open Temporal control for diagnostics "
                    "(often port 7233 is a foreign Docker Temporal while :8233 is down).")

    items = [
        ("/", "New run", "Start a fresh design: prompt → clarify → run."),
        ("/status", "Live", "Live run status, geometry checks, AI trace."),
        ("/review", "Review", "Human gate: STL + render + report → Approve = product PASS."),
        ("/benchmark", "Benchmark", "Single-part MVP scorecard vs 80% / <2 iters / <5 min."),
        ("/runs", "Runs", "Browse every past run: plans, code, verdicts, renders."),
        ("/gallery", "Gallery", "All multi-view renders from recent runs."),
        ("/temporal", "Temporal", "Start/stop durable Temporal server + worker."),
        (dash_href, "Dashboard ↗", dash_tip),
    ]
    links = []
    for href, label, tip in items:
        ext = dash_ext if href == dash_href and href.startswith("http") else (
            ' target="_blank" rel="noopener"' if href.startswith("http") else "")
        links.append(f'<a class="btn" href="{html.escape(href)}"{ext}>{html.escape(label)}</a>'
                     f'{_info(tip)}')

    health = st.get("health") or "off"
    if health == "healthy":
        badge = (f'<span class="badge on">Temporal: healthy</span>'
                 f'{_info("gRPC + Web UI + worker are up.")}')
    elif health == "partial":
        reason = []
        if st.get("dual_listeners"):
            reason.append("DUAL Temporal on " + str(st.get("grpc_addr")) +
                          " (Docker + start-dev) — use direct mode or stop one stack")
        elif st.get("foreign_grpc"):
            reason.append("foreign gRPC on " + str(st.get("grpc_addr")))
        if st.get("grpc_reachable") and not st.get("web_ui_reachable"):
            reason.append("Web UI down")
        if not st.get("worker_alive"):
            reason.append("worker stopped")
        tip = "; ".join(reason) or "partial"
        badge = (f'<span class="badge warn">Temporal: partial</span>'
                 f'{_info(tip + ". Open Temporal control for details.")}')
    else:
        badge = ('<span class="badge off">Temporal: off</span>'
                 + _info("Start Temporal from the Temporal page, or run in direct mode."))

    brand = ('<a class="nav-brand" href="/">'
             '<span class="nav-logo">FC</span>'
             '<span class="nav-title">ForgeCAD<span>precision CAD agent</span></span></a>')
    return ('<div class="nav">' + brand
            + '<div class="nav-links">' + "".join(links) + '</div>'
            + '<span class="spacer"></span>' + badge + '</div>')


def _page(body: str, *, wide: bool = False, title: str = "ForgeCAD") -> bytes:
    shell = "shell wide" if wide else "shell"
    return (f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<link rel="stylesheet" href="/static/forgecad.css">
<script defer src="/static/forgecad.js"></script>
</head>
<body>
{_nav()}
<div class="{shell}">{body}</div>
</body></html>""").encode("utf-8")


def _home() -> bytes:
    caps = [
        ("01", "Agent proposes · Host grades",
         "The RLM authors a GeometryPlan; CadQuery/MeshLib on the host build and verify. "
         "The model never grades its own work."),
        ("02", "Joint-centric layout",
         "Named joints (flush, member, coaxial, insertion) — host owns pose math so tubes and "
         "axles stop thrashing on guessed Euler angles."),
        ("03", "Deterministic kernel",
         "Same plan → same solid. Primitives, attach mates, patterns, and freeform custom steps "
         "compile through one trusted builder."),
        ("04", "Unforgeable token",
         "A run only completes with a signed verification token minted on a real PASS — "
         "no hollow FINAL."),
        ("05", "Multi-view evidence",
         "Every iteration can render; fidelity is advisory, soundness is hard. Browse the full "
         "gallery per run."),
        ("06", "Durable Temporal runs",
         "Optional workflow durability + full step traces in Runs — survive restarts and inspect "
         "every tool call."),
    ]
    cards = "".join(
        f'<div class="cap"><div class="cap-icon">{n}</div><h3>{html.escape(t)}</h3>'
        f'<p>{html.escape(d)}</p></div>'
        for n, t, d in caps
    )
    body = f"""
<div class="hero">
  <div>
    <div class="hero-kicker">Local CAD agent platform</div>
    <h1>From plain language to verified geometry</h1>
    <p class="hero-lead">ForgeCAD is a precision workshop: the AI reasons in a sandbox; the host
    builds, mates, verifies, and attests. Design something — you'll see every plan, verdict,
    and render as it converges.</p>
    <div class="card" style="margin-top:18px">
      <form method="POST" action="/clarify" enctype="multipart/form-data">
        <label>Design prompt {_info("Describe the object in plain words. e.g. 'design a centrifugal compressor impeller' or 'a bicycle with 26-inch wheels'.")}</label>
        <textarea name="prompt" placeholder="e.g. design a centrifugal compressor impeller"></textarea>
        <label>Reference image (optional) {_info("Optional photo/sketch; design is reviewed against it.")}</label>
        <input type="file" name="image" accept="image/*">
        <button type="submit">Get clarifying questions →</button>
      </form>
      <p class="note" style="margin-top:12px;margin-bottom:0">Binds 127.0.0.1 only · no auth ·
      <a href="/status">live status</a> · <a href="/runs">past runs</a></p>
    </div>
  </div>
  <div class="hero-visual" aria-hidden="true">
    <div class="hero-grid"></div>
    <div class="hero-orb"></div>
  </div>
</div>
<h2 style="margin-top:28px">Platform capabilities</h2>
<p class="note">What makes ForgeCAD different from “AI writes CAD once and hopes”.</p>
<div class="caps">{cards}</div>
"""
    return _page(body, title="ForgeCAD — New run")


def _clarify_page(prompt: str, image_path: str, questions: list) -> bytes:
    if questions:
        qrows = ('<p class="note">Answer these ' + _info("Answer the non-negotiables (size, count of "
                 "the main feature, orientation/mounting). Unsure? type 'use standard defaults'.")
                 + "</p>")
        for i, q in enumerate(questions):
            qrows += (f'<div class="q"><label>{html.escape(q)}</label>'
                      f'<input type="hidden" name="q_{i}" value="{html.escape(q)}">'
                      f'<input type="text" name="a_{i}" placeholder="your answer (or: use standard defaults)"></div>')
    else:
        qrows = '<p class="note">No clarifying questions — the request is well specified.</p>'
    img_note = (f'<p class="note ok">reference image: <code>{html.escape(image_path)}</code></p>'
                if image_path else '<p class="note">no image — proceeding from the text description.</p>')
    tnote = ("" if _temporal_available() else
             " <span class='note'>(temporalio not installed — will run directly)</span>")
    tchecked = " checked" if _temporal_reachable() else ""
    return _page(f"""
<h1>Clarify, then run</h1>
<p><b>Prompt:</b> {html.escape(prompt)}</p>{img_note}
<form method="POST" action="/run">
  <input type="hidden" name="prompt" value="{html.escape(prompt)}">
  <input type="hidden" name="image_path" value="{html.escape(image_path or '')}">
  <input type="hidden" name="n" value="{len(questions)}">
  {qrows}
  <label><input type="checkbox" name="use_temporal" value="1"{tchecked}> Durable run via Temporal
    {_info("Runs the job as a durable Temporal workflow (survives crashes; visible in the Temporal "
           "dashboard). Needs the dev server + worker; otherwise it falls back to a direct run.")}
    {tnote}</label>
  <button type="submit">Run pipeline &#9654;</button>
</form>
<p class="note"><a href="/status">status</a></p>""")


def _final_panel(result):
    """Final plan JSON + extracted CadQuery code + downloads + final render."""
    parts = []
    plan = None
    if plan_store is not None:
        try:
            plan = plan_store.load_plan("latest")
        except Exception:
            plan = None
    if isinstance(plan, dict):
        parts.append("<h2>Final plan</h2><pre>" + html.escape(json.dumps(plan, indent=2)[:12000]) + "</pre>")
        code = "\n\n# ---- next custom step ----\n".join(
            s.get("parameters", {}).get("code_sketch", "")
            for s in (plan.get("primitives_sequence") or [])
            if s.get("primitive_type") == "custom" and s.get("parameters", {}).get("code_sketch"))
        if code.strip():
            parts.append("<h2>CadQuery code (custom steps)</h2><pre>" + html.escape(code) + "</pre>")
        else:
            parts.append("<p class='note'>No custom CadQuery code — built entirely from certified "
                         "primitives / contour builders.</p>")
        # downloads
        title = plan.get("title")
        if title:
            safe = _safe_label(title)
            links = []
            for stem in (f"output_{safe}", f"besteffort_{safe}"):
                for ext in (".stl", ".step"):
                    hits = sorted(EXPORTS.rglob(f"{stem}{ext}"), key=lambda q: q.stat().st_mtime, reverse=True)
                    if hits:
                        fp = hits[0]
                        try:
                            rel = fp.relative_to(ROOT)
                        except ValueError:
                            try:
                                rel = Path("exports") / fp.relative_to(EXPORTS)
                            except ValueError:
                                rel = Path("exports") / fp.name
                        rel_quote = urllib.parse.quote(str(rel))
                        links.append(f'<a href="/download?path={rel_quote}">{stem}{ext}</a>')
            if links:
                parts.append("<h2>Download</h2><p>" + " &nbsp; ".join(links) + "</p>")
    return "\n".join(parts)


def _imgs_html(paths, limit=None):
    if not paths:
        return "<p class='note'>No renders yet.</p>"
    use = paths if limit is None else paths[:limit]
    bits = ['<div class="imgs" data-gallery>']
    for p in use:
        rel = _render_url(p)
        bits.append(f'<img src="/render?path={rel}" alt="{html.escape(p.name)}" '
                    f'data-name="{html.escape(p.name)}">')
    bits.append("</div>")
    return "".join(bits)


def _steps_html(steps, max_steps=80):
    code_steps = [s for s in steps if s["event_type"] in ("execution_result", "code_generated")
                  and s["step"] not in (0, None) and (s.get("code") or "").strip()]
    if not code_steps:
        return "<p class='note'>Waiting for agent steps…</p>"
    # show latest max_steps but keep stable data-persist ids
    show = code_steps[-max_steps:]
    bits = []
    for s in show:
        head = next((c for c in s["code"].splitlines()
                     if c.strip() and not c.strip().startswith("#")), "step")
        err = s.get("hasError")
        chip = '<span class="chip err">error</span>' if err else ""
        depth = s.get("depth")
        dchip = f'<span class="chip depth">d{html.escape(str(depth))}</span>' if depth else ""
        sid = f"step-{s.get('step')}-{s.get('event_type')}"
        bits.append(
            f'<details data-persist="{html.escape(sid)}">'
            f'<summary><span>step {html.escape(str(s["step"]))}</span> {chip}{dchip}'
            f'<span style="opacity:.75;overflow:hidden;text-overflow:ellipsis">'
            f'{html.escape(head.strip()[:100])}</span></summary>'
            f'<pre>{html.escape(s["code"][:12000])}</pre>')
        out_txt = s.get("output")
        if out_txt:
            bits.append(f'<div class="note" style="padding:8px 14px 0">tool / kernel response</div>'
                        f'<pre class="box">{html.escape(str(out_txt)[:16000])}</pre>')
        bits.append("</details>")
    return "".join(bits)


def _verdicts_html(steps):
    rows = _build_table(steps)
    if not rows:
        return ""
    body = ['<div class="tablewrap"><table><tr><th>step</th><th>verdict</th>'
            '<th>failing checks</th><th>token</th></tr>']
    for step, verdict, failing, tok in rows:
        cls = "ok" if verdict == "PASS" else "err"
        body.append(
            f"<tr><td>{html.escape(str(step))}</td><td class='{cls}'>{verdict}</td>"
            f"<td>{html.escape(', '.join(failing) or '-')}</td>"
            f"<td>{'minted' if tok else '-'}</td></tr>")
    body.append("</table></div>")
    return "".join(body)


def _mode_html(st):
    if st.get("mode", "").startswith("temporal") and st.get("workflow_id"):
        wid = html.escape(st["workflow_id"])
        ui = _temporal_ui_url()
        # Prefer real Web UI when up
        ts = _temporal_status()
        if ts.get("web_ui_reachable"):
            link = f"{ui}/namespaces/default/workflows/{wid}"
            return (f"<div class='banner t'>Durable run via <b>Temporal</b> — workflow "
                    f"<code>{wid}</code> · <a href='{html.escape(link)}' target='_blank' "
                    f"rel='noopener'>Open in Temporal Web UI ↗</a></div>")
        return (f"<div class='banner w'>Durable Temporal workflow <code>{wid}</code> — "
                f"Web UI at {html.escape(ui)} is <b>not reachable</b>. "
                f"<a href='/temporal'>Temporal diagnostics</a></div>")
    return f"<div class='banner d'>Run mode: {html.escape(str(st.get('mode', 'direct')))}</div>"


def _status_payload() -> dict:
    """JSON for /api/status — drives live page without full reload."""
    with _LOCK:
        st = dict(_RUN)
        narrative = list(_RUN["log"])[-120:]
        start_ts = _RUN["start_ts"]
    steps = _parse_steps(_current_log_file(start_ts)) if start_ts else []
    imgs = _recent_renders(start_ts, limit=12) if start_ts else []
    all_imgs = _recent_renders(start_ts, limit=None) if start_ts else []

    # Guess current run folder from newest render path
    gallery_url = "/gallery?run=current"
    if imgs:
        try:
            rel = imgs[0].relative_to(RENDERS)
            if len(rel.parts) > 1:
                gallery_url = "/gallery?run=" + urllib.parse.quote(rel.parts[0])
        except Exception:
            pass

    final_html = ""
    if st["status"] == "done" and st.get("result"):
        r = st["result"]
        final_html = (
            f"<div class='section-card'><h2>Run complete</h2>"
            f"<p>Geometry verdict: <b class='{'ok' if r.get('verdict')=='PASS' else 'err'}'>"
            f"{html.escape(str(r.get('verdict')))}</b> · "
            f"Trust: {html.escape(str(r.get('trust_tier')))} · "
            f"Title: {html.escape(str(r.get('title')))}</p>"
            f"<p class='note'>Product <b>PASS</b> only after human Approve on the Review tab.</p>")
        try:
            final_html += _final_panel(r)
        except Exception as e:
            final_html += f"<p class='note'>(final panel unavailable: {html.escape(str(e))})</p>"
        final_html += "</div>"
    elif st["status"] == "failed":
        final_html = f"<div class='section-card'><p class='err'>FAILED: {html.escape(str(st.get('error')))}</p>"
        try:
            final_html += _final_panel(None)
        except Exception:
            pass
        final_html += "</div>"

    n_all = len(all_imgs)
    renders_html = _imgs_html(imgs, limit=12)
    if n_all > 12:
        renders_html += (f"<p class='note'>{n_all} renders total · "
                         f"<a href='{html.escape(gallery_url)}'>Open full gallery →</a></p>")
    elif n_all:
        renders_html += (f"<p class='note'><a href='{html.escape(gallery_url)}'>"
                         f"Open gallery ({n_all}) →</a></p>")

    # Review package HTML
    rk = st.get("review_key")
    review_html = "<p class='note'>No review package yet.</p>"
    product_badge = ""
    if review_store and rk:
        pkg = review_store.load(rk)
        if pkg:
            lab = review_store.product_label(pkg)
            product_badge = lab.get("label") or ""
            reasons = "".join(f"<li>{html.escape(str(x))}</li>" for x in (pkg.get("review_reasons") or [])[:8])
            arts = []
            for ep in (pkg.get("export_paths") or [])[:8]:
                p = Path(ep)
                try:
                    rel = urllib.parse.quote(str(p.relative_to(ROOT)))
                except Exception:
                    rel = urllib.parse.quote(str(Path("exports") / p.name))
                arts.append(f'<a href="/download?path={rel}">{html.escape(p.name)}</a>')
            rend = _imgs_html([Path(x) for x in (pkg.get("render_paths") or []) if Path(x).exists()], limit=6)
            hs = pkg.get("human_status") or "pending"
            forms = ""
            if hs == "pending":
                forms = f"""
<form method="POST" action="/review" style="display:flex;gap:10px;flex-wrap:wrap;align-items:end;margin-top:12px">
  <input type="hidden" name="run_key" value="{html.escape(rk)}">
  <label style="flex:1;min-width:180px">Notes<br><input type="text" name="notes" placeholder="optional review notes"></label>
  <button type="submit" name="decision" value="approve">Approve → PASS</button>
  <button type="submit" name="decision" value="reject" class="secondary">Reject</button>
</form>"""
            review_html = (
                f"<p><b>Status:</b> {html.escape(lab.get('label') or '')}</p>"
                f"<p class='note'>{html.escape(lab.get('detail') or '')}</p>"
                f"<p><b>Geometry:</b> {html.escape(str(pkg.get('geometry_status')))} · "
                f"<b>Human:</b> {html.escape(hs)}</p>"
                f"<ul>{reasons or '<li class=note>(no extra reasons)</li>'}</ul>"
                f"<p><b>Artifacts:</b> {' · '.join(arts) or '—'}</p>"
                f"{rend}{forms}"
            )

    return {
        "status": st.get("status") or "idle",
        "prompt": st.get("prompt"),
        "mode": st.get("mode"),
        "workflow_id": st.get("workflow_id"),
        "mode_html": _mode_html(st),
        "verdicts_html": _verdicts_html(steps),
        "renders_html": renders_html,
        "steps_html": (
            '<div class="toolbar">'
            '<button type="button" class="secondary" data-expand-all="#live-steps details[data-persist]">Expand all</button>'
            '<button type="button" class="secondary" data-collapse-all="#live-steps details[data-persist]">Collapse all</button>'
            '</div>' + _steps_html(steps)
        ),
        "log_text": "\n".join(narrative),
        "final_html": final_html,
        "review_html": review_html,
        "product_badge": product_badge,
        "review_key": rk,
        "gallery_url": gallery_url,
        "render_count": n_all,
        "step_count": len(steps),
    }


def _product_badge_html(pkg) -> str:
    if review_store is None or not pkg:
        return ""
    lab = review_store.product_label(pkg)
    level = lab.get("level") or "idle"
    cls = {"pass": "on", "fail": "off", "review": "warn"}.get(level, "off")
    return (f"<span class='badge {cls}'>{html.escape(lab.get('label') or '')}</span>"
            f"<span class='note' style='margin-left:8px'>{html.escape(lab.get('detail') or '')}</span>")


def _status_page() -> bytes:
    """Tabbed Live / Review / Trace — JS polls without full meta-refresh."""
    with _LOCK:
        st = dict(_RUN)
        rk = st.get("review_key")
    payload = _status_payload()
    pkg = review_store.load(rk) if (review_store and rk) else None
    badge = _product_badge_html(pkg)
    review_link = f"/review?run={urllib.parse.quote(rk)}" if rk else "/review"

    body = f"""
<div id="live-root" data-status="{html.escape(str(st.get('status') or 'idle'))}">
  <div class="status-head">
    <h1>Workspace</h1>
    <span id="live-status-label" class="badge {'live' if st.get('status')=='running' else 'off'}">{html.escape(str(st.get('status') or 'idle'))}</span>
    <span id="live-product-badge">{badge}</span>
  </div>
  <p class="note">prompt: {html.escape(str(st.get('prompt') or '—'))}</p>
  <div id="live-mode">{payload.get('mode_html') or ''}</div>

  <div class="tabs" role="tablist" style="display:flex;gap:8px;flex-wrap:wrap;margin:16px 0 12px">
    <button type="button" class="secondary tab-btn active" data-tab="panel-live">Live</button>
    <button type="button" class="secondary tab-btn" data-tab="panel-review">Review</button>
    <button type="button" class="secondary tab-btn" data-tab="panel-trace">AI trace</button>
    <button type="button" class="secondary tab-btn" data-tab="panel-log">Log</button>
    <a class="btn" href="{html.escape(review_link)}" style="text-decoration:none;background:var(--bg-soft);color:var(--text);padding:7px 12px;border-radius:999px;border:1px solid var(--border);font-size:13px">Open review page</a>
    <a class="btn" id="live-gallery-link" href="{html.escape(payload.get('gallery_url') or '/gallery')}" style="text-decoration:none;background:var(--bg-soft);color:var(--text);padding:7px 12px;border-radius:999px;border:1px solid var(--border);font-size:13px">Gallery</a>
  </div>

  <div id="panel-live" class="tab-panel">
    <div style="display:grid;gap:16px;grid-template-columns:1fr;align-items:start">
      <div class="section-card">
        <h2>Geometry checks</h2>
        <p class="note">Host verify is hard. Product <b>PASS</b> requires human Approve after STL + render.</p>
        <div id="live-verdicts">{payload.get('verdicts_html') or "<p class='note'>No verdicts yet.</p>"}</div>
      </div>
      <div class="section-card">
        <h2>Latest renders</h2>
        <div id="live-renders">{payload.get('renders_html') or "<p class='note'>No renders yet.</p>"}</div>
      </div>
      <div id="live-final">{payload.get('final_html') or ''}</div>
    </div>
  </div>

  <div id="panel-review" class="tab-panel" style="display:none">
    <div class="section-card" id="live-review-panel">
      <h2>Human review</h2>
      <p class="note">Geometry OK ≠ product PASS. Inspect STL + images, then approve or reject.</p>
      <div id="live-review-body">{payload.get('review_html') or '<p class="note">No package yet — finish a run first.</p>'}</div>
    </div>
  </div>

  <div id="panel-trace" class="tab-panel" style="display:none">
    <div class="section-card">
      <h2>What the AI is doing</h2>
      <p class="note">Expand a step to read code. Polling updates the list without collapsing open steps.</p>
      <div id="live-steps" class="trace-scroll" style="max-height:70vh;overflow:auto">{payload.get('steps_html') or ''}</div>
    </div>
  </div>

  <div id="panel-log" class="tab-panel" style="display:none">
    <div class="section-card">
      <h2>Pipeline log</h2>
      <pre class="box" id="live-log">{html.escape(payload.get('log_text') or '')}</pre>
    </div>
  </div>

  <p class="note" style="margin-top:16px"><a href="/">← new run</a> · <a href="/benchmark">MVP benchmark</a></p>
</div>
<script>
document.querySelectorAll('.tab-btn').forEach(function(btn){{
  btn.addEventListener('click', function(){{
    document.querySelectorAll('.tab-btn').forEach(function(b){{ b.classList.remove('active'); }});
    document.querySelectorAll('.tab-panel').forEach(function(p){{ p.style.display='none'; }});
    btn.classList.add('active');
    var id = btn.getAttribute('data-tab');
    var el = document.getElementById(id);
    if (el) el.style.display = '';
  }});
}});
</script>
"""
    return _page(body, wide=True, title="ForgeCAD — Workspace")


def _review_page(run_key: str = None, msg: str = "") -> bytes:
    """Human gate: STL + render + report → Approve = product PASS."""
    note = f"<div class='banner t'>{html.escape(msg)}</div>" if msg else ""
    items = []
    if review_store is None:
        return _page("<h1>Review</h1><p class='err'>review_store unavailable</p>")
    if run_key:
        pkg = review_store.load(run_key)
        packages = [pkg] if pkg else []
    else:
        packages = review_store.list_all(30)
    if not packages:
        body = (f"{note}<h1>Human review</h1>"
                "<p class='note'>No review packages yet. Finish a run — Geometry OK artifacts "
                "land here for Approve/Reject. Product PASS only after Approve.</p>"
                "<p><a href='/'>New run</a></p>")
        return _page(body, title="ForgeCAD — Review")

    cards = []
    for pkg in packages:
        if not pkg:
            continue
        lab = review_store.product_label(pkg)
        rk = pkg.get("run_key") or ""
        reasons = "".join(f"<li>{html.escape(str(x))}</li>" for x in (pkg.get("review_reasons") or [])[:10])
        arts = []
        for ep in (pkg.get("export_paths") or []):
            p = Path(ep)
            if not p.exists():
                continue
            try:
                rel = urllib.parse.quote(str(p.relative_to(ROOT)))
            except Exception:
                rel = urllib.parse.quote(str(Path("exports") / p.name))
            arts.append(f'<a href="/download?path={rel}">{html.escape(p.name)}</a>')
        rpaths = [Path(x) for x in (pkg.get("render_paths") or []) if Path(x).exists()]
        rend = _imgs_html(rpaths, limit=8)
        hs = pkg.get("human_status") or "pending"
        form = ""
        if hs == "pending":
            form = f"""
<form method="POST" action="/review" class="card" style="margin-top:12px">
  <input type="hidden" name="run_key" value="{html.escape(rk)}">
  <label>Notes<input type="text" name="notes" placeholder="optional"></label>
  <button type="submit" name="decision" value="approve">Approve → product PASS</button>
  <button type="submit" name="decision" value="reject" class="secondary">Reject</button>
</form>"""
        level = lab.get("level")
        bcls = {"pass": "on", "fail": "off", "review": "warn"}.get(level, "off")
        cards.append(
            f"<div class='section-card' style='margin-bottom:16px'>"
            f"<h2>{html.escape(str(pkg.get('title') or rk))}</h2>"
            f"<p class='note'>{html.escape(str(pkg.get('prompt') or ''))}</p>"
            f"<p><span class='badge {bcls}'>{html.escape(lab.get('label') or '')}</span> "
            f"<span class='note'>{html.escape(lab.get('detail') or '')}</span></p>"
            f"<p><b>Geometry:</b> {html.escape(str(pkg.get('geometry_status')))} · "
            f"<b>Human:</b> {html.escape(hs)} · <b>Trust:</b> {html.escape(str(pkg.get('trust_tier')))}</p>"
            f"<ul>{reasons}</ul>"
            f"<p><b>Downloads:</b> {' · '.join(arts) or '—'}</p>{rend}{form}</div>"
        )
    body = (f"{note}<h1>Human review queue</h1>"
            "<p class='note'>Platform PASS = Geometry OK + human Approve after inspecting "
            "STL and multi-view renders. Fidelity is non-blocking for geometry tokens but "
            "blocks auto-certified product PASS.</p>"
            + "".join(cards))
    return _page(body, wide=True, title="ForgeCAD — Review")


def _benchmark_page() -> bytes:
    """MVP scorecard vs hard boundaries (from benchmarks/results/latest.json)."""
    latest = ROOT / "benchmarks" / "results" / "latest.json"
    suite = ROOT / "benchmarks" / "single_part_mvp.yaml"
    sc = None
    if latest.exists():
        try:
            sc = json.loads(latest.read_text(encoding="utf-8"))
        except Exception:
            sc = None
    targets = (sc or {}).get("targets") or {
        "first_pass_rate": 0.8, "mean_repair_iters": 2, "p50_duration_s": 300,
        "silent_geometry_failures": 0,
    }
    rows = (sc or {}).get("rows") or []
    meets = (sc or {}).get("meets_targets") or {}

    def cell(ok, val):
        cls = "ok" if ok else "err"
        return f"<td class='{cls}'>{html.escape(str(val))}</td>"

    # Delivered capability (exports) — usually higher than first-pass MVP latency metrics
    cap = (sc or {}).get("capability")
    if not cap:
        cap_path = ROOT / "benchmarks" / "results" / "capability_latest.json"
        if cap_path.exists():
            try:
                cap = json.loads(cap_path.read_text(encoding="utf-8"))
            except Exception:
                cap = None
    cap_html = ""
    if cap:
        cap_html = (
            "<h2>Platform capability (delivered handoffs)</h2>"
            "<p class='note'>What we <b>actually ship</b> with host tokens + STL — multi-part "
            "included. This is usually stronger than the MVP first-pass/latency scorecard "
            "(which only measures named single_solid log rows).</p>"
            "<div class='tablewrap'><table>"
            "<tr><th>metric</th><th>value</th></tr>"
            f"<tr><td>handoffs sampled</td><td>{html.escape(str(cap.get('n_handoffs')))}</td></tr>"
            f"<tr><td>geometry OK rate (token+STL)</td>"
            f"<td class='ok'>{html.escape(str(cap.get('geometry_ok_rate')))}</td></tr>"
            f"<tr><td>single_solid OK rate</td><td>{html.escape(str(cap.get('single_solid_ok_rate')))} "
            f"(n={html.escape(str(cap.get('single_solid_n')))})</td></tr>"
            f"<tr><td>assembly OK rate</td><td>{html.escape(str(cap.get('assembly_ok_rate')))} "
            f"(n={html.escape(str(cap.get('assembly_n')))})</td></tr>"
            f"<tr><td>silent geometry failures</td><td class='ok'>0 (token requires host PASS)</td></tr>"
            "</table></div>"
        )

    if sc:
        table = (
            "<h2>MVP scorecard (single_solid logs)</h2>"
            "<p class='note'>Strict presentation gates. Red here does <b>not</b> mean the platform "
            "cannot build multi-part designs — see capability table above.</p>"
            "<div class='tablewrap'><table>"
            "<tr><th>metric</th><th>value</th><th>target</th><th>met?</th></tr>"
            f"<tr><td>first_pass_rate</td>{cell(meets.get('first_pass_rate'), sc.get('first_pass_rate'))}"
            f"<td>&gt; {targets.get('first_pass_rate')}</td><td>{'yes' if meets.get('first_pass_rate') else 'no'}</td></tr>"
            f"<tr><td>mean_repair_iters</td>{cell(meets.get('mean_repair_iters'), sc.get('mean_repair_iters'))}"
            f"<td>&lt; {targets.get('mean_repair_iters')}</td><td>{'yes' if meets.get('mean_repair_iters') else 'no'}</td></tr>"
            f"<tr><td>p50_duration_s</td>{cell(meets.get('p50_duration_s'), sc.get('p50_duration_s'))}"
            f"<td>&lt; {targets.get('p50_duration_s')}</td><td>{'yes' if meets.get('p50_duration_s') else 'no'}</td></tr>"
            f"<tr><td>silent_geometry_failures</td>{cell(meets.get('silent_geometry_failures'), sc.get('silent_geometry_failures'))}"
            f"<td>{targets.get('silent_geometry_failures')}</td>"
            f"<td>{'yes' if meets.get('silent_geometry_failures') else 'no'}</td></tr>"
            "</table></div>"
        )
        detail_rows = "".join(
            f"<tr><td>{html.escape(str(r.get('id')))}</td>"
            f"<td>{'yes' if r.get('geometry_pass') else 'no'}</td>"
            f"<td>{html.escape(str(r.get('duration_s')))}</td>"
            f"<td>{html.escape(str(r.get('repair_iters')))}</td>"
            f"<td>{html.escape(str(r.get('trust_tier') or r.get('error') or '—'))}</td></tr>"
            for r in rows[:40]
        )
        detail = (
            "<h2>Per-prompt rows</h2><div class='tablewrap'><table>"
            "<tr><th>id</th><th>geom pass</th><th>duration_s</th><th>repairs</th><th>notes</th></tr>"
            f"{detail_rows}</table></div>"
        )
    else:
        table = "<p class='note'>No scorecard yet. Run the suite (see commands below).</p>"
        detail = ""

    body = f"""
<h1>Benchmark &amp; capability</h1>
<p class="note"><b>RLM</b> (fast-rlm) proposes plans; host builds/verifies/tokens. Product PASS needs
human Approve. Capability (exports) and MVP latency gates are shown separately so we do not
under-sell multi-part delivery.</p>
<div class="section-card">
  {cap_html or "<p class='note'>No capability report yet — run <code>python scripts/run_benchmark.py --from-exports</code>.</p>"}
</div>
<div class="section-card">
  <h2>MVP scorecard {f"(n={sc.get('n')})" if sc else ""}</h2>
  {table}
</div>
{detail}
<div class="section-card">
  <h2>How to run</h2>
  <pre class="box"># From repo root, venv active
# Delivered capability (handoffs/STL/tokens) — show this to the team:
python scripts/run_benchmark.py --from-exports

# Strict single_solid MVP scorecard from logs:
python scripts/run_benchmark.py --from-logs

# Full live suite (slow; real API):
python scripts/run_benchmark.py --live --suite benchmarks/single_part_mvp.yaml

# Validate suite file only:
python scripts/run_benchmark.py --dry-run
</pre>
  <p class="note">Suite file: <code>{html.escape(str(suite))}</code></p>
</div>
<p class="note"><a href="/">← home</a> · <a href="/review">human review</a></p>
"""
    return _page(body, title="ForgeCAD — Benchmark")


def _gallery_page(run: str = None) -> bytes:
    """Dedicated full-render gallery (all images, lightbox)."""
    run = (run or "").strip()
    with _LOCK:
        start_ts = _RUN.get("start_ts") or 0
    paths = []
    title = "Render gallery"
    if run in ("", "current", "live"):
        paths = _recent_renders(start_ts, limit=None) if start_ts else _all_run_renders()
        title = "Gallery — current / recent run"
    else:
        paths = _all_run_renders(run_label=run)
        title = f"Gallery — {run}"

    # List available run folders
    folders = []
    try:
        folders = sorted(
            [p.name for p in RENDERS.iterdir() if p.is_dir()],
            key=lambda n: (RENDERS / n).stat().st_mtime,
            reverse=True,
        )[:40]
    except Exception:
        pass
    folder_links = " · ".join(
        f'<a href="/gallery?run={urllib.parse.quote(f)}">{html.escape(f)}</a>' for f in folders
    ) or "<span class='note'>no run folders yet</span>"

    if not paths:
        grid = "<p class='note'>No PNG renders found for this selection.</p>"
    else:
        cells = []
        for p in paths:
            rel = _render_url(p)
            cells.append(
                f'<figure><img src="/render?path={rel}" alt="{html.escape(p.name)}" '
                f'data-name="{html.escape(p.name)}">'
                f'<figcaption>{html.escape(p.name)}</figcaption></figure>')
        grid = f'<div class="gallery-grid" data-gallery>{"".join(cells)}</div>'

    body = f"""
<h1>{html.escape(title)}</h1>
<p class="note">{len(paths)} image(s) · click any to open lightbox (← → Esc)</p>
<div class="card" style="margin-bottom:16px">
  <p class="note" style="margin:0"><b>Runs:</b> <a href="/gallery?run=current">current</a> · {folder_links}</p>
</div>
{grid}
<p class="note" style="margin-top:16px"><a href="/status">← live run</a> · <a href="/runs">all runs</a></p>
"""
    return _page(body, wide=True, title="ForgeCAD — Gallery")


# ----------------------------------------------------------------- run drivers
def _runs_page() -> bytes:
    try:
        from temporal_harness import trace_store
        conn = trace_store.connect()
        rows = list(reversed(trace_store.all_runs(conn)))
    except Exception as e:
        return _page(f"<h1>Runs</h1><p class='note'>trace store unavailable: {html.escape(str(e))}</p>")
    if not rows:
        return _page("<h1>Runs</h1><p class='note'>No runs recorded yet — start one from "
                     "<a href='/'>New run</a>, or backfill history with "
                     "<code>python -m temporal_harness.ingest</code>.</p>")
    hdr = ("<h1>Runs " + _info("Every run ForgeCAD has done — click one to see its full inner loop: "
           "the plans, the CadQuery code, every build/verify verdict, and the renders.") + "</h1>")
    out = [hdr, "<div class='tablewrap'><table><tr><th>when</th><th>prompt</th><th>title</th>"
           "<th>outcome</th><th>trust</th><th>iters</th><th>tokens</th></tr>"]
    for r in rows:
        oc = r.get("outcome") or "?"
        cls = "ok" if oc == "accepted" else ("err" if oc == "besteffort" else "note")
        toks = (r.get("prompt_tokens") or 0) + (r.get("completion_tokens") or 0)
        rid = urllib.parse.quote(str(r.get("run_id") or ""))
        title = html.escape(str(r.get("title") or "(untitled)"))
        out.append(f"<tr><td>{html.escape(str(r.get('started_at') or '')[:19])}</td>"
                   f"<td>{html.escape(str(r.get('prompt') or '')[:60])}</td>"
                   f"<td><a href='/run_detail?run_id={rid}'>{title}</a></td>"
                   f"<td class='{cls}'>{html.escape(oc)}</td>"
                   f"<td>{html.escape(str(r.get('trust_tier') or '-'))}</td>"
                   f"<td>{html.escape(str(r.get('num_build_iterations') or 0))}</td>"
                   f"<td>{toks}</td></tr>")
    out.append("</table></div>")
    return _page("\n".join(out))


def _run_detail_page(run_id) -> bytes:
    try:
        from temporal_harness import trace_store
        conn = trace_store.connect()
        run = trace_store.get_run(conn, run_id)
        events = trace_store.events_for(conn, run_id)
        steps = trace_store.steps_for(conn, run_id)
    except Exception as e:
        return _page(f"<h1>Run</h1><p class='note'>trace store unavailable: {html.escape(str(e))}</p>")
    if not run:
        return _page(f"<h1>Run</h1><p class='err'>no run {html.escape(str(run_id))}</p>"
                     "<p><a href='/runs'>&larr; all runs</a></p>")
    rid = urllib.parse.quote(str(run_id))
    b = [f"<h1>{html.escape(str(run.get('title') or 'Run'))}</h1>"]

    # ---- 1. Summary ---------------------------------------------------------
    toks = (run.get("prompt_tokens") or 0) + (run.get("completion_tokens") or 0)
    b.append("<h2>Summary " + _info("The headline result of this run: what was asked, the final "
             "verdict, the trust tier, how many build/verify iterations it took, and token spend.")
             + "</h2>")
    b.append(f"<p class='note'>prompt: {html.escape(str(run.get('prompt') or ''))}</p>")
    b.append(f"<p>outcome: <b>{html.escape(str(run.get('outcome')))}</b> &middot; trust: "
             f"{html.escape(str(run.get('trust_tier')))} &middot; verdict: "
             f"{html.escape(str(run.get('final_verdict')))} &middot; iters: "
             f"{html.escape(str(run.get('num_build_iterations')))} &middot; tokens: {toks} &middot; "
             f"duration: {html.escape(str(run.get('duration_s') or '-'))}s &middot; "
             f"kind: {html.escape(str(run.get('assembly_kind')))}</p>")
    eps = run.get("export_paths") or []
    if eps:
        links = []
        for ep in eps:
            p = Path(ep)
            name = p.name
            try:
                rel = p.relative_to(ROOT)
            except ValueError:
                try:
                    rel = Path("exports") / p.relative_to(EXPORTS)
                except ValueError:
                    rel = Path("exports") / p.name
            rel_quote = urllib.parse.quote(str(rel))
            links.append(f"<a href='/download?path={rel_quote}'>{html.escape(name)}</a>")
        b.append("<p>Download model: " + " &nbsp; ".join(links) + "</p>")

    # ---- 2. Renders ---------------------------------------------------------
    title = run.get("title")
    if title:
        safe = _safe_label(title)
        imgs = []
        for stem in (f"output_{safe}", f"besteffort_{safe}"):
            hits = sorted(RENDERS.rglob(f"{stem}.png"), key=lambda q: q.stat().st_mtime, reverse=True)
            if hits:
                imgs.append(hits[0])
        if imgs:
            b.append("<h2>Render</h2><div class='imgs' data-gallery>")
            for fp in imgs:
                rel = _render_url(fp)
                b.append(f"<img src='/render?path={rel}' alt='{html.escape(fp.name)}'>")
            b.append("</div>")

    # ---- 3. ForgeCAD handoff (exact parametric JSON + exact CadQuery) -------
    code = run.get("cadquery_code")
    hjson = run.get("handoff_json")
    b.append("<h2>ForgeCAD handoff " + _info("The exact, parametric handoff for downstream CAD: a "
             "forgecad.handoff.v1 JSON (every operation, parameter or custom code, pattern, and the "
             "EXACT resolved placement from the kernel build trace, plus the verification token) and "
             "a runnable CadQuery .py. The STEP export is the exact B-rep handoff.") + "</h2>")
    b.append("<p>"
             f"<a href='/handoff?run_id={rid}'>&#11015; Download .handoff.json</a> &nbsp; "
             f"<a href='/cqscript?run_id={rid}'>&#11015; Download .py (CadQuery)</a>"
             "</p>")
    if hjson and str(hjson).strip():
        b.append("<details><summary>handoff JSON (forgecad.handoff.v1)</summary><pre class='box'>"
                 + html.escape(str(hjson)[:40000]) + "</pre></details>")
    if code and str(code).strip():
        b.append("<details open><summary>CadQuery script</summary><pre class='box'>"
                 + html.escape(str(code)[:40000]) + "</pre></details>")
    else:
        b.append("<p class='note'>No CadQuery script stored for this run "
                 "(the .handoff.json above can still be generated on demand).</p>")

    # ---- 4. Final plan ------------------------------------------------------
    plan = run.get("plan_json")
    if isinstance(plan, dict):
        b.append("<h2>Final plan " + _info("The authoritative GeometryPlan the kernel built — the "
                 "geometry source of truth (the CadQuery above is reconstructed from this).")
                 + "</h2>")
        b.append("<details><summary>show plan JSON</summary><pre>"
                 + html.escape(json.dumps(plan, indent=2)[:40000]) + "</pre></details>")

    # ---- 5. Build / verify iterations --------------------------------------
    if events:
        b.append("<h2>Build / verify iterations " + _info("Each time the agent called the kernel: "
                 "the verdict, which checks failed, the advisory fidelity status, and whether a "
                 "token was minted.") + "</h2><div class='tablewrap'><table>"
                 "<tr><th>step</th><th>verdict</th><th>failing checks</th><th>fidelity</th>"
                 "<th>token</th><th>render</th></tr>")
        for e in events:
            v = e.get("verdict") or "?"
            cls = "ok" if v == "PASS" else "err"
            fc = ", ".join(e.get("failing_checks") or []) or "-"
            thumb = "-"
            rp = _resolve_render(e.get("png"))
            if rp:
                rel = _render_url(rp)
                thumb = f"<a href='/render?path={rel}' target='_blank'>view</a>"
            b.append(f"<tr><td>{html.escape(str(e.get('step')))}</td><td class='{cls}'>{v}</td>"
                     f"<td>{html.escape(fc)}</td><td>{html.escape(str(e.get('fidelity_status') or '-'))}</td>"
                     f"<td>{'minted' if e.get('token_minted') else '-'}</td><td>{thumb}</td></tr>")
        b.append("</table></div>")

    # ---- 6. Tool-call timeline (RLM under the hood) -------------------------
    tool_rows = []
    for s in steps:
        for t in (s.get("tools") or []):
            verdict = s.get("verdict") if str(t).endswith("build_verify_render") else None
            tool_rows.append((s.get("step"), s.get("ts"), t, verdict,
                              s.get("llm_ms"), s.get("exec_ms")))
    if tool_rows:
        b.append("<h2>Tool-call timeline " + _info("Every MCP tool the RLM called, in order — which "
                 "tool, when, the verdict (for build/verify), and how long the LLM and the tool took. "
                 "This is the agent's behaviour under the hood.") + "</h2><div class='tablewrap'><table>"
                 "<tr><th>step</th><th>time</th><th>tool</th><th>verdict</th><th>llm ms</th>"
                 "<th>exec ms</th></tr>")
        for step, ts, tool, verdict, llm_ms, exec_ms in tool_rows:
            b.append(f"<tr><td>{html.escape(str(step))}</td>"
                     f"<td>{html.escape(str(ts or '')[11:19])}</td>"
                     f"<td>{html.escape(str(tool))}</td>"
                     f"<td>{html.escape(str(verdict or '-'))}</td>"
                     f"<td>{html.escape(str(llm_ms if llm_ms is not None else '-'))}</td>"
                     f"<td>{html.escape(str(exec_ms if exec_ms is not None else '-'))}</td></tr>")
        b.append("</table></div>")

    # ---- 7. Inner steps — full code + output + tokens + latency -------------
    if steps:
        b.append("<h2>Inner steps &mdash; full code, output, tokens, latency " + _info("The RLM's "
                 "complete per-step working: the exact code it generated (its decision/action, "
                 "including any CadQuery and its reasoning written as comments) and the response that "
                 "came back, with tokens and timing. Captured from the run log, not Temporal.")
                 + "</h2>")
        for s in steps:
            st_tok = (s.get("prompt_tokens") or 0) + (s.get("completion_tokens") or 0)
            tools = ", ".join(s.get("tools") or []) or "-"
            err = " !!ERROR" if s.get("has_error") else ""
            llm_ms = s.get("llm_ms")
            summ = (f"step {html.escape(str(s.get('step')))} &middot; {html.escape(tools)} &middot; "
                    f"{st_tok} tok &middot; {html.escape(str(llm_ms if llm_ms is not None else '-'))}ms"
                    f"{err}")
            body = "<pre>" + html.escape(str(s.get("code") or "")[:20000]) + "</pre>"
            outp = str(s.get("output") or "")
            if outp.strip():
                body += "<div class='note'>output / response:</div><pre>" + html.escape(outp[:20000]) + "</pre>"
            pid = f"run-{html.escape(str(run_id))}-step-{html.escape(str(s.get('step')))}"
            b.append(f"<details data-persist='{pid}'><summary>{summ}</summary>{body}</details>")
        b.append("<p class='note'>Note: the engine exposes no separate hidden chain-of-thought "
                 "(<code>reasoning_tokens=0</code>) — for this code-RLM, its \u201creasoning\u201d is "
                 "the code + comments it writes, which is shown above in full.</p>")
    else:
        # Fallback: parse the stored log directly if the steps table isn't populated.
        lf = run.get("log_file")
        if lf and os.path.exists(str(lf)):
            try:
                pstes = _parse_steps(lf)
                cs = [s for s in pstes if s["event_type"] in ("execution_result", "code_generated")
                      and s["step"] not in (0, None) and s["code"].strip()]
                if cs:
                    b.append("<h2>Inner steps &mdash; code per step</h2>")
                    b.append('<div class="toolbar">'
                             '<button type="button" class="secondary" data-expand-all="details[data-persist]">Expand all</button>'
                             '<button type="button" class="secondary" data-collapse-all="details[data-persist]">Collapse all</button>'
                             '</div>')
                    for s in cs[-60:]:
                        head = next((c for c in s["code"].splitlines()
                                     if c.strip() and not c.strip().startswith("#")), "step")
                        err = " !!" if s.get("hasError") else ""
                        pid = f"run-fb-{html.escape(str(s['step']))}"
                        b.append(f"<details data-persist='{pid}'><summary>step {html.escape(str(s['step']))}: "
                                 f"{html.escape(head.strip()[:90])}{err}</summary><pre>"
                                 + html.escape(s["code"][:20000]) + "</pre></details>")
            except Exception:
                pass

    # link to gallery for this run if we can infer a folder
    b.append("<p><a href='/runs'>&larr; all runs</a> · <a href='/gallery'>gallery</a></p>")
    return _page("\n".join(b), title="ForgeCAD — Run detail")


def _analytics_page() -> bytes:
    try:
        from temporal_harness import analytics, trace_store
        conn = trace_store.connect()
        rep = analytics.render_report(conn)
        s = analytics.summary(conn)
    except Exception as e:
        return _page(f"<h1>Analytics</h1><p class='note'>analytics unavailable: {html.escape(str(e))}</p>")
    badges = (f"<span class='badge on'>accepted {s.get('accepted')}</span> "
              f"<span class='badge off'>besteffort {s.get('besteffort')}</span> "
              f"<span class='badge off'>accepted_rate {s.get('accepted_rate')}</span>")
    return _page(f"<h1>Analytics</h1><p>{badges}</p><pre class='box'>" + html.escape(rep) + "</pre>")


def _temporal_page(msg: str = "") -> bytes:
    s = _temporal_status()

    def b(ok, on, off, warn=False):
        cls = "on" if ok else ("warn" if warn else "off")
        return f"<span class='badge {cls}'>{on if ok else off}</span>"

    healthy = s.get("health") == "healthy"
    toggle = (
        '<form method="POST" action="/temporal/stop" style="display:inline">'
        '<button type="submit" class="secondary">Stop Temporal</button></form>'
        if (s.get("worker_alive") or s.get("owned_by_ui")) else
        '<form method="POST" action="/temporal/start" style="display:inline">'
        '<button type="submit">Start Temporal</button></form>'
    )
    note = f"<div class='banner {'t' if not msg.startswith('Could') else 'w'}'>{html.escape(msg)}</div>" if msg else ""
    if not s["cli"]:
        note += ("<div class='banner w'>Temporal CLI is not installed (separate from the pip SDK). "
                 "Install: <code>brew install temporal</code> "
                 "(or <code>curl -sSf https://temporal.download/cli.sh | sh</code>), then click Start.</div>")
    if s.get("foreign_grpc"):
        note += (
            f"<div class='banner w'><b>Port conflict detected.</b> gRPC "
            f"<code>{html.escape(str(s.get('grpc_addr')))}</code> answers, but ForgeCAD Web UI "
            f"<code>{html.escape(str(s.get('web_ui_url')))}</code> is down — this usually means "
            f"<b>another project's Docker Temporal</b> owns :7233 (e.g. GAH). "
            f"Stop it (<code>docker stop gah-temporal gah-temporal-ui gah-temporal-db</code>) "
            f"then Start here, or the Dashboard link will stay broken.</div>")

    badges = (
        "<p style='display:flex;flex-wrap:wrap;gap:8px;align-items:center'>"
        + b(s["cli"], "CLI installed", "CLI missing") + " "
        + b(s["sdk"], "SDK installed", "SDK missing") + " "
        + b(s.get("grpc_reachable"), "gRPC up", "gRPC down",
            warn=s.get("foreign_grpc")) + " "
        + b(s.get("web_ui_reachable"), "Web UI up", "Web UI down",
            warn=s.get("grpc_reachable") and not s.get("web_ui_reachable")) + " "
        + b(s.get("worker_alive"), "worker running", "worker stopped") + " "
        + b(s.get("owned_by_ui"), "server owned by UI", "server not ours",
            warn=s.get("grpc_reachable") and not s.get("owned_by_ui"))
        + f" <span class='badge {'on' if healthy else ('warn' if s.get('health')=='partial' else 'off')}'>"
        f"health: {html.escape(str(s.get('health')))}</span></p>"
    )
    ui = html.escape(str(s.get("web_ui_url") or _temporal_ui_url()))
    if s.get("web_ui_reachable"):
        dash = (f"<p class='note'>Inspect workflows: "
                f"<a href='{ui}' target='_blank' rel='noopener'>Temporal Web UI ↗</a></p>")
    else:
        dash = (f"<p class='note'>Dashboard URL <code>{ui}</code> is <b>not reachable</b> — "
                f"fix the conflict above before using durable runs.</p>")

    hint = ("<p class='note'>Starting can take a few seconds. When <b>healthy</b>, durable runs "
            "appear under <a href='/runs'>Runs</a>. Direct mode still works with Temporal off.</p>")
    body = (f"<h1>Temporal control {_info('Multi-signal health: gRPC, Web UI, worker, ownership.')}</h1>"
            + note + badges + f"<div style='margin:12px 0'>{toggle}</div>" + dash + hint)
    wt = _tail(LOGS / "temporal_worker.log")
    stlog = _tail(LOGS / "temporal_server.log")
    if wt:
        body += "<div class='section-card'><h2>worker log (tail)</h2><pre class='box'>" + html.escape(wt) + "</pre></div>"
    if stlog:
        body += "<div class='section-card'><h2>server log (tail)</h2><pre class='box'>" + html.escape(stlog) + "</pre></div>"
    return _page(body, title="ForgeCAD — Temporal")


def _register_review_from_result(prompt, result, error=None, start_ts=None):
    """After a run finishes, write a review package (Geometry OK ≠ product PASS)."""
    if review_store is None:
        return None
    try:
        run_key = f"ui-{int(start_ts or time.time())}"
        title = None
        exports = []
        renders = []
        geom = "FAIL"
        checks = []
        trust = "needs_review"
        verdict = None
        if isinstance(result, dict):
            title = result.get("title")
            exports = list(result.get("exports") or [])
            rpath = result.get("render")
            if rpath:
                renders = [str(rpath)]
            verdict = result.get("verdict")
            geom = result.get("geometry_status") or (
                "PASS" if verdict == "PASS" else "FAIL")
            checks = result.get("geometry_checks") or []
            trust = result.get("trust_tier") or "needs_review"
        if start_ts:
            for p in _recent_renders(start_ts, limit=None)[:12]:
                renders.append(str(p))
        # de-dupe renders
        seen = set()
        rend_u = []
        for r in renders:
            if r and r not in seen:
                seen.add(r)
                rend_u.append(r)
        pkg = review_store.build_package_from_run(
            run_key=run_key,
            prompt=prompt,
            title=title,
            geometry_status=geom if not error else "FAIL",
            geometry_checks=checks,
            fidelity_status=None,
            trust_tier=trust,
            render_paths=rend_u,
            export_paths=exports,
            log_file=result.get("log_file") if isinstance(result, dict) else None,
            verdict=verdict,
            extra={"error": error} if error else {},
        )
        return pkg.get("run_key")
    except Exception as e:
        print(f"[ui] review package failed: {e}", file=sys.stderr)
        return None


def _do_run(prompt, established_qa, image_path):
    with _LOCK:
        _RUN.update(status="running", result=None, error=None, prompt=prompt,
                    log=[], start_ts=time.time(), mode="direct", workflow_id=None,
                    review_key=None)
        start_ts = _RUN["start_ts"]
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout = sys.stderr = _Tee(old_out)
    result = None
    err = None
    try:
        result = orchestrator.run_pipeline(prompt, established_qa,
                                           reference_image_path=image_path or None)
        with _LOCK:
            _RUN.update(status="done", result=result)
    except orchestrator.PipelineError as e:
        err = str(e)
        with _LOCK:
            _RUN.update(status="failed", error=err)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        with _LOCK:
            _RUN.update(status="failed", error=err)
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        rk = _register_review_from_result(prompt, result, error=err, start_ts=start_ts)
        if rk:
            with _LOCK:
                _RUN["review_key"] = rk
        _ingest_quietly()   # fold this run into the trace store so it appears in /runs immediately


def _ingest_quietly():
    """Fold artifacts into the SQLite trace store. Fail-open: never raises into the run thread."""
    try:
        from temporal_harness import ingest
        ingest.ingest_all()
    except Exception:
        pass


def _apply_temporal_result(res):
    """Map a finished ForgeCADRunWorkflow result onto _RUN (done/failed). PURE + offline-testable
    (no Temporal calls). The workflow returns {'build': {'ok': bool, 'result'|'error': ...}, ...}."""
    build = (res or {}).get("build") or {}
    with _LOCK:
        if build.get("ok"):
            _RUN.update(status="done", result=(build.get("result") or {"ok": True}), error=None)
        else:
            _RUN.update(status="failed",
                        error=str(build.get("error") or "the durable run did not complete cleanly"))


def _await_temporal_result(workflow_id):
    """Block (in the watcher daemon thread) until the Temporal workflow finishes; return its result
    dict. Raises on workflow failure/termination, missing workflow, or dual-stack confusion.

    Critical: describe first. A ghost `running` UI with `workflow not found` (wrong Temporal on
    :7233, or expired run) used to hang forever on handle.result()."""
    import asyncio
    from temporalio.client import Client
    addr = os.environ.get("TEMPORAL_ADDRESS", "localhost:7233")
    ns = os.environ.get("TEMPORAL_NAMESPACE", "default")

    async def _go():
        client = await Client.connect(addr, namespace=ns)
        handle = client.get_workflow_handle(workflow_id)
        try:
            desc = await handle.describe()
            status = getattr(getattr(desc, "status", None), "name", None) or str(
                getattr(desc, "status", ""))
            # Terminal-ish statuses still allow result(); NOT_FOUND is the ghost case.
            _ = status
        except Exception as e:
            msg = str(e).lower()
            if "not found" in msg or "notfound" in msg or "unknown workflow" in msg:
                raise RuntimeError(
                    f"workflow {workflow_id!r} not found on {addr} (namespace={ns}). "
                    f"Usually dual Temporal on :7233 (Docker GAH + start-dev) or a stale UI "
                    f"session after restart. Prefer direct mode, or stop the foreign stack "
                    f"(`docker stop gah-temporal gah-temporal-ui gah-temporal-db`) and re-run."
                ) from e
            # describe may fail on older SDKs — fall through to result()
        return await asyncio.wait_for(handle.result(), timeout=50 * 60)

    return asyncio.run(_go())


def _watch_temporal(prompt, workflow_id):
    """Watcher for a durable Temporal run. The heavy work runs in the worker process; this daemon
    thread (a) marks the run live, (b) AWAITS the workflow result so the UI learns when it finishes
    — the fix for the UI staying 'running' forever — and (c) reflects done/failed into _RUN exactly
    like the direct path, then ingests so it shows in /runs. Meanwhile /status keeps showing the
    live build trace (per-step JSONL) + renders; the worker's full stdout is in
    logs/temporal_worker.log."""
    with _LOCK:
        _RUN.update(status="running", result=None, error=None, prompt=prompt,
                    log=[f"[temporal] workflow {workflow_id} submitted; awaiting result. "
                         f"Live build trace + renders appear below; full worker stdout is in "
                         f"logs/temporal_worker.log."],
                    start_ts=time.time(), mode="temporal", workflow_id=workflow_id,
                    review_key=None)
        start_ts = _RUN["start_ts"]
    err = None
    result = None
    try:
        res = _await_temporal_result(workflow_id)
        _apply_temporal_result(res)
        with _LOCK:
            result = _RUN.get("result")
            err = _RUN.get("error")
    except Exception as e:
        err = (f"temporal watch failed ({type(e).__name__}: {e}); the workflow may "
               f"still have produced artifacts — check /runs and the Temporal Web UI.")
        with _LOCK:
            _RUN.update(status="failed", error=err)
    finally:
        rk = _register_review_from_result(prompt, result, error=err, start_ts=start_ts)
        if rk:
            with _LOCK:
                _RUN["review_key"] = rk
        _ingest_quietly()   # fold this run into the trace store so it appears in /runs immediately


def _start_watch_thread(prompt, workflow_id):
    """Spawn + track the Temporal watcher daemon thread (enables the un-wedgeable busy-check)."""
    global _WATCH_THREAD
    t = threading.Thread(target=_watch_temporal, args=(prompt, workflow_id), daemon=True)
    _WATCH_THREAD = t
    t.start()
    return t


def _run_is_busy() -> bool:
    """True only if a run is genuinely in progress. A Temporal run whose watcher thread has died is
    NOT busy (so a crashed/finished watcher can never permanently wedge the UI), and neither is any
    terminal status. This is the un-wedgeable guard the old `status=='running'` check lacked."""
    with _LOCK:
        status = _RUN.get("status")
        mode = _RUN.get("mode") or ""
    if status != "running":
        return False
    if mode.startswith("temporal"):
        t = _WATCH_THREAD
        return bool(t is not None and t.is_alive())
    return True


# ----------------------------------------------------------------- HTTP
def _safe_serve(handler, path_param, allowed_dir, attachment=False):
    """Serve a file ONLY if it resolves inside `allowed_dir` (reject path traversal)."""
    try:
        raw = urllib.parse.unquote(path_param or "")
        cand = (ROOT / raw) if not os.path.isabs(raw) else Path(raw)
        real = os.path.realpath(str(cand))
        base = os.path.realpath(str(allowed_dir))
        if not (real == base or real.startswith(base + os.sep)) or not os.path.isfile(real):
            handler._send(_page("<p class='err'>not found</p>"), code=404)
            return
        data = open(real, "rb").read()
        ctype = mimetypes.guess_type(real)[0] or "application/octet-stream"
        handler.send_response(200)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(data)))
        if attachment:
            handler.send_header("Content-Disposition",
                                f'attachment; filename="{os.path.basename(real)}"')
        handler.end_headers()
        handler.wfile.write(data)
    except Exception:
        try:
            handler._send(_page("<p class='err'>error</p>"), code=500)
        except Exception:
            pass


class Handler(BaseHTTPRequestHandler):
    def _send(self, body: bytes, code=200, content_type="text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if content_type.startswith("application/json"):
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass

    def _serve_cqscript(self, run_id):
        """Serve a run's whole-design CadQuery script as a .py download (guarded)."""
        try:
            from temporal_harness import trace_store
            conn = trace_store.connect()
            run = trace_store.get_run(conn, run_id)
            code = (run or {}).get("cadquery_code") or ""
            if not run or not str(code).strip():
                self._send(_page("<p class='err'>no CadQuery script for this run</p>"), code=404)
                return
            data = str(code).encode("utf-8")
            fname = (_safe_label(run.get("title") or "forgecad_design") or "design") + ".py"
            self.send_response(200)
            self.send_header("Content-Type", "text/x-python; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            try:
                self._send(_page("<p class='err'>error</p>"), code=500)
            except Exception:
                pass

    def _serve_handoff(self, run_id):
        """Serve a run's forgecad.handoff.v1 JSON as a download; generate on demand (build the plan
        to get the exact trace) if it wasn't persisted. Guarded + fail-open."""
        try:
            from temporal_harness import trace_store
            conn = trace_store.connect()
            run = trace_store.get_run(conn, run_id)
            if not run:
                self._send(_page("<p class='err'>no such run</p>"), code=404)
                return
            payload = run.get("handoff_json")
            if not (payload and str(payload).strip()):
                plan = run.get("plan_json")
                if not isinstance(plan, dict):
                    self._send(_page("<p class='err'>no plan to build a handoff from</p>"), code=404)
                    return
                try:
                    from cad_kernel import kernel, handoff
                    res = kernel.build_plan(plan)
                    meta = res.get("meta") if res.get("ok") else None
                    payload = handoff.to_handoff_json(plan, meta=meta,
                                                      token=run.get("verification_token"),
                                                      measured_bbox=run.get("measured_bbox"))
                except Exception:
                    payload = None
            if not (payload and str(payload).strip()):
                self._send(_page("<p class='err'>could not produce a handoff</p>"), code=404)
                return
            data = str(payload).encode("utf-8")
            fname = (_safe_label(run.get("title") or "forgecad_design") or "design") + ".handoff.json"
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            try:
                self._send(_page("<p class='err'>error</p>"), code=500)
            except Exception:
                pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path.startswith("/static/"):
            # Serve only under ui/static (path traversal rejected by _safe_serve)
            name = parsed.path[len("/static/"):].lstrip("/")
            _safe_serve(self, f"ui/static/{name}", STATIC)
        elif parsed.path == "/api/status":
            try:
                payload = json.dumps(_status_payload()).encode("utf-8")
                self._send(payload, content_type="application/json; charset=utf-8")
            except Exception as e:
                err = json.dumps({"status": "error", "error": str(e)}).encode("utf-8")
                self._send(err, code=500, content_type="application/json; charset=utf-8")
        elif parsed.path == "/render":
            _safe_serve(self, (qs.get("path") or [""])[0], RENDERS)
        elif parsed.path == "/download":
            _safe_serve(self, (qs.get("path") or [""])[0], EXPORTS, attachment=True)
        elif parsed.path == "/runs":
            self._send(_runs_page())
        elif parsed.path == "/run_detail":
            self._send(_run_detail_page((qs.get("run_id") or [""])[0]))
        elif parsed.path == "/gallery":
            self._send(_gallery_page((qs.get("run") or [""])[0]))
        elif parsed.path == "/review":
            self._send(_review_page((qs.get("run") or [""])[0] or None))
        elif parsed.path == "/benchmark":
            self._send(_benchmark_page())
        elif parsed.path == "/cqscript":
            self._serve_cqscript((qs.get("run_id") or [""])[0])
        elif parsed.path == "/handoff":
            self._serve_handoff((qs.get("run_id") or [""])[0])
        elif parsed.path == "/analytics":
            self._send(_analytics_page())
        elif parsed.path == "/temporal":
            self._send(_temporal_page())
        elif parsed.path.startswith("/status"):
            self._send(_status_page())
        else:
            self._send(_home())

    def do_POST(self):
        if self.path.startswith("/temporal/start"):
            ok, msg = _start_temporal_stack()
            self._send(_temporal_page(("OK — " if ok else "Could not start — ") + msg))
            return
        if self.path.startswith("/temporal/stop"):
            _stop_temporal_stack()
            self._send(_temporal_page("Temporal stopped."))
            return
        if self.path.startswith("/review"):
            length = int(self.headers.get("Content-Length", 0))
            data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
            run_key = (data.get("run_key", [""])[0]).strip()
            decision = (data.get("decision", [""])[0]).strip()
            notes = (data.get("notes", [""])[0]).strip()
            if not run_key or not decision or review_store is None:
                self._send(_review_page(msg="Missing run_key or decision."))
                return
            try:
                pkg = review_store.decide(run_key, decision, notes)
                lab = review_store.product_label(pkg)
                self._send(_review_page(run_key, msg=f"Recorded: {lab.get('label')}"))
            except Exception as e:
                self._send(_review_page(run_key, msg=f"Error: {e}"))
            return
        if self.path.startswith("/clarify"):
            fs = cgi.FieldStorage(fp=self.rfile, headers=self.headers,
                                  environ={"REQUEST_METHOD": "POST",
                                           "CONTENT_TYPE": self.headers.get("Content-Type", "")})
            prompt = (fs.getfirst("prompt") or "").strip()
            image_path = ""
            if "image" in fs and getattr(fs["image"], "filename", None):
                item = fs["image"]
                ext = os.path.splitext(item.filename)[1].lower() or ".png"
                if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                    ext = ".png"
                image_path = str(REFS / f"ref_{int(time.time())}{ext}")
                with open(image_path, "wb") as f:
                    f.write(item.file.read(8 * 1024 * 1024))  # cap upload at 8 MB
            if not prompt:
                self._send(_page("<p class='err'>Please enter a prompt.</p><a href='/'>back</a>"))
                return
            try:
                config, llm_kwargs, flags = _config()
                questions = orchestrator.generate_clarification_questions(prompt, config, llm_kwargs, flags)
            except Exception as e:
                print(f"[ui] question generation failed: {e}")
                questions = []
            self._send(_clarify_page(prompt, image_path, questions))

        elif self.path.startswith("/run"):
            length = int(self.headers.get("Content-Length", 0))
            data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
            prompt = (data.get("prompt", [""])[0]).strip()
            image_path = (data.get("image_path", [""])[0]).strip()
            n = int(data.get("n", ["0"])[0] or 0)
            use_temporal = bool(data.get("use_temporal")) or os.environ.get("FORGECAD_UI_TEMPORAL") == "1"
            established_qa = []
            for i in range(n):
                q = (data.get(f"q_{i}", [""])[0]).strip()
                a = (data.get(f"a_{i}", [""])[0]).strip()
                if q and a:
                    established_qa.append({"question": q, "answer": a})
            if _run_is_busy():
                self._send(_page("<p class='err'>A run is already in progress. "
                                 "<a href='/status'>status</a></p>"))
                return

            # Never submit durable runs into a dual/foreign Temporal stack — ghost "running"
            # forever and empty exports. Fall back to direct (the RLM path is identical).
            if use_temporal:
                tstat = _temporal_status()
                if tstat.get("dual_listeners") or tstat.get("health") != "healthy":
                    print(f"[ui] Temporal requested but health={tstat.get('health')} "
                          f"dual={tstat.get('dual_listeners')} — using direct mode",
                          flush=True)
                    use_temporal = False

            started_temporal = False
            if use_temporal:
                wid = _start_temporal(prompt, established_qa, image_path)
                if wid:
                    _start_watch_thread(prompt, wid)
                    started_temporal = True
            if not started_temporal:
                if data.get("use_temporal") or os.environ.get("FORGECAD_UI_TEMPORAL") == "1":
                    with _LOCK:
                        _RUN["mode"] = "direct (temporal unavailable/unhealthy)"
                threading.Thread(target=_do_run, args=(prompt, established_qa, image_path),
                                 daemon=True).start()
            self._send(_page("<meta http-equiv='refresh' content='1;url=/status'>"
                             "<h1>Started &#9654;</h1><p>Opening the live view&hellip; "
                             "(<a href='/status'>/status</a>).</p>"))
        else:
            self._send(_home())


def main():
    port = int(os.environ.get("FORGECAD_UI_PORT", "8765"))
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"ForgeCAD UI running at http://127.0.0.1:{port}/  (local only; Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down.")
        srv.shutdown()
    finally:
        _stop_temporal_stack()   # clean up any Temporal server/worker the UI started


if __name__ == "__main__":
    main()
