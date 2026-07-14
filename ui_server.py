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

Pure standard library. Multi-run safe: Live status, renders, and JSONL steps are scoped by
run_id (never wall-clock rglob across sibling jobs).
"""

import atexit
import cgi
import html
import json
import mimetypes
import os
import re
import secrets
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
REFS = ROOT / "refs"; REFS.mkdir(parents=True, exist_ok=True)
LOGS = ROOT / "logs"; LOGS.mkdir(parents=True, exist_ok=True)
RENDERS = ROOT / "renders"; RENDERS.mkdir(parents=True, exist_ok=True)
EXPORTS = ROOT / "exports"; EXPORTS.mkdir(parents=True, exist_ok=True)
UI_DIR = ROOT / "ui"
STATIC = UI_DIR / "static"
STATIC.mkdir(parents=True, exist_ok=True)
SHOWCASE_PATH = UI_DIR / "showcase.json"

print("Starting TrueSolids UI server, loading 3D kernels (this may take a few seconds)...", flush=True)
import orchestrator  # noqa: E402
try:
    import plan_store  # noqa: E402
except Exception:
    plan_store = None

_RUN = {"status": "idle", "result": None, "error": None, "prompt": None,
        "log": [], "start_ts": 0.0, "mode": "direct", "workflow_id": None,
        "review_key": None, "run_id": None}
_LOCK = threading.Lock()
# The Temporal watcher daemon thread (Task 1): tracked so the /run busy-check can detect a dead or
# finished watcher and never let a stale "running" permanently wedge the UI.
_WATCH_THREAD = None

try:
    import review_store  # noqa: E402
except Exception:
    review_store = None

try:
    from run_registry import REGISTRY  # noqa: E402
except Exception:
    REGISTRY = None

try:
    import auth_store  # noqa: E402
except Exception:
    auth_store = None

try:
    import user_dashboard  # noqa: E402
except Exception:
    user_dashboard = None

try:
    import usage_live  # noqa: E402
except Exception:
    usage_live = None

try:
    import billing  # noqa: E402
except Exception:
    billing = None

try:
    import auth_pages  # noqa: E402
except Exception:
    auth_pages = None

# thread-local current run for log tee / multi-run
_TLS = threading.local()
COOKIE_SESSION = "forgecad_session"


def _auth_on() -> bool:
    return bool(auth_store and auth_store.auth_enabled())


def _parse_cookies(handler) -> dict:
    raw = handler.headers.get("Cookie") or ""
    out = {}
    for part in raw.split(";"):
        if "=" in part:
            k, _, v = part.strip().partition("=")
            out[k] = v
    return out


def _current_user(handler) -> dict:
    """Logged-in user dict or soft default when auth off.

    A valid session cookie (e.g. from OAuth) is honored even when FORGECAD_AUTH is off, so
    the Login → dashboard flow works as a standalone feature.
    """
    tok = _parse_cookies(handler).get(COOKIE_SESSION)
    if tok and auth_store:
        user = auth_store.session_user(tok)
        if user:
            user["auth"] = True
            return user
    if not _auth_on():
        # soft multi-user label
        u = handler.headers.get("X-User") or "default"
        return {"id": 0, "username": u, "is_admin": False, "auth": False}
    return None


def _require_user(handler):
    """Return user or send login redirect page. Returns None if response already sent."""
    u = _current_user(handler)
    if u is not None:
        return u
    body = auth_pages.login_body("Please log in to continue.", handler.path) if auth_pages else "<p>login</p>"
    handler._send(_page(body, title="TrueSolids — Login"))
    return None


def _set_session_cookie(handler, token: str, max_age: int = 72 * 3600):
    handler.send_header(
        "Set-Cookie",
        f"{COOKIE_SESSION}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}",
    )


def _clear_session_cookie(handler):
    handler.send_header(
        "Set-Cookie",
        f"{COOKIE_SESSION}=; Path=/; HttpOnly; Max-Age=0",
    )


# ----------------------------------------------------------------- OAuth (Google)
COOKIE_OAUTH_STATE = "forgecad_oauth_state"


def _oauth_conf() -> dict:
    return {
        "client_id": os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip(),
        "client_secret": os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip(),
        "redirect": os.environ.get("GOOGLE_OAUTH_REDIRECT_URI", "").strip(),
    }


def _oauth_enabled() -> bool:
    c = _oauth_conf()
    return bool(c["client_id"] and c["client_secret"])


def _oauth_redirect_uri(handler) -> str:
    c = _oauth_conf()
    if c["redirect"]:
        return c["redirect"]
    host = handler.headers.get("Host") or "127.0.0.1:8765"
    return f"http://{host}/auth/google/callback"


def _oauth_user(username: str) -> dict:
    """Get-or-create an auth_store user for an external identity (OAuth email / demo)."""
    username = (username or "guest").strip().lower() or "guest"
    if not auth_store:
        return {"id": 0, "username": username}
    conn = auth_store.connect()
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if row:
        return {"id": row["id"], "username": row["username"], "is_admin": bool(row["is_admin"])}
    return auth_store.create_user(username, secrets.token_urlsafe(24))


def _oauth_exchange_google(code: str, redirect_uri: str):
    """Exchange an auth code for the user's email via Google. Returns email or None."""
    import urllib.request
    c = _oauth_conf()
    try:
        data = urllib.parse.urlencode({
            "code": code,
            "client_id": c["client_id"],
            "client_secret": c["client_secret"],
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }).encode("utf-8")
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data)
        tok = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
        at = tok.get("access_token")
        if not at:
            return None
        req2 = urllib.request.Request(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {at}"},
        )
        info = json.loads(urllib.request.urlopen(req2, timeout=10).read().decode("utf-8"))
        return info.get("email") or info.get("sub")
    except Exception as e:
        print(f"[oauth] google exchange failed: {e}", flush=True)
        return None


def _login_page_body(msg: str = "") -> str:
    note = f'<p class="err">{html.escape(msg)}</p>' if msg else ""
    if _oauth_enabled():
        dev = ""
    else:
        dev = ('<p class="note">Dev mode — set <code>GOOGLE_OAUTH_CLIENT_ID</code> / '
               '<code>GOOGLE_OAUTH_CLIENT_SECRET</code> for real Google sign-in. '
               '“Continue” signs you into a demo account so you can reach the dashboard.</p>')
    pw = ""
    if _auth_on() and auth_pages:
        pw = ('<details class="advanced-box"><summary>Use a username &amp; password</summary>'
              + auth_pages.login_body("", "/me") + '</details>')
    return f"""
<div class="login-wrap">
  <p class="login-brand">TrueSolids</p>
  <h1 class="login-title">Make it solid.</h1>
  <p class="login-lead">Log in to design, verify and manage your CAD.</p>
  {note}
  <div class="login-card">
    <a class="login-google" href="/auth/google/login">
      <span class="login-g">G</span> Continue with Google
    </a>
    {dev}
  </div>
  {pw}
  <p class="note login-back"><a href="/">← Back to the story</a></p>
</div>
"""



def _safe_label(label: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in (label or "plan"))[:60]


# ----------------------------------------------------------------- live log capture
class _Tee:
    def __init__(self, real, run_id=None):
        self._real = real
        self._run_id = run_id

    def write(self, s):
        try:
            self._real.write(s)
        except Exception:
            pass
        if s and s.strip():
            rid = self._run_id or getattr(_TLS, "run_id", None)
            lines = [ln for ln in s.rstrip("\n").split("\n") if ln.strip()]
            if rid and REGISTRY is not None:
                for ln in lines:
                    REGISTRY.append_log(rid, ln)
            with _LOCK:
                for ln in lines:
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
    """Legacy: newest geometry_planning_*.jsonl with mtime >= since_ts.

    Prefer `_log_file_for_run(run_id)` for multi-run isolation — time-based selection
    mixes concurrent runs (phone-stand log appears on a mouse Live view).
    """
    try:
        cands = [p for p in LOGS.glob("geometry_planning_*.jsonl")
                 if p.stat().st_mtime >= (since_ts - 2)]
        return max(cands, key=lambda p: p.stat().st_mtime) if cands else None
    except Exception:
        return None


def _log_file_for_run(run_id: str = None, since_ts: float = None, explicit: str = None):
    """Resolve the JSONL execution log that belongs to one run_id.

    Order of preference (fail-open):
      1. explicit path (registry result.log_file / review package)
      2. JSONL whose content mentions renders/<run_id>/ or the run_id itself
      3. only if run_id is unknown: legacy newest-by-mtime since since_ts

    Never falls back to "newest log on disk" when a run_id was requested — that was the
    root cause of Live showing another job's AI steps/renders.
    """
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
    rid = (run_id or "").strip()
    if rid:
        needles = [
            f"renders/{rid}/",
            f"renders\\\\{rid}\\\\",
            rid,
        ]
        # Also match bare numeric suffix used by older temporal/workflow ids
        if rid.startswith("forgecad-ui-"):
            needles.append(rid[len("forgecad-ui-"):])
        try:
            cands = sorted(
                LOGS.glob("geometry_planning_*.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:40]
        except Exception:
            cands = []
        for c in cands:
            try:
                # Tool outputs embed full render paths early; 256KB is enough and cheap.
                head = c.read_text(errors="ignore")[:262144]
            except Exception:
                continue
            if any(n and n in head for n in needles):
                return c
        # No content match: do NOT return a random sibling log.
        return None
    if since_ts:
        return _current_log_file(since_ts)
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
    """UNSCOPED time-window rglob across ALL run folders.

    Dangerous for multi-run Live/Review: concurrent jobs all write after each other's
    start_ts, so phone-stand PNGs appear under a mouse run. Prefer
    `_all_run_renders(run_label=run_id)` / `_renders_for_run`. Kept only for legacy
    single-run / analytics helpers that intentionally want a wall-clock window.
    """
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
    """All PNGs for a run folder (or, only if no label, since timestamp). No artificial cap."""
    try:
        if run_label:
            # accept forgecad-ui-… or bare name
            label = run_label.strip().strip("/")
            folder = RENDERS / label
            if folder.is_dir():
                cands = sorted(folder.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
                return cands
            # folder missing yet (run just started) — empty, not a global rglob fallback
            return []
        if since_ts:
            return _recent_renders(since_ts, limit=None)
        # all run folders newest first (flat list, capped for safety on global gallery)
        cands = sorted(RENDERS.rglob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        return cands[:500]
    except Exception:
        return []


def _renders_for_run(run_id: str = None, since_ts: float = None, limit=None):
    """Renders that belong to one run. Always folder-scoped when run_id is known."""
    rid = (run_id or "").strip()
    if rid:
        paths = _all_run_renders(run_label=rid)
        if limit is None or limit <= 0:
            return paths
        return paths[:limit]
    # No run_id: refuse to mix all concurrent folders — return empty rather than rglob pollution
    # unless a pure single-run legacy path passes since_ts without multi-run registry.
    if since_ts and (REGISTRY is None or REGISTRY.active_count() <= 1):
        return _recent_renders(since_ts, limit=limit if limit is not None else 12)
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
    """Start ForgeCADRunWorkflow; return workflow_id, or None so the caller falls back to direct.

    Concurrent-safe: does NOT kill the worker. Each request gets a unique workflow id.
    Clarify: if UI already collected Q&A, pass them and skip host clarify; else enable host clarify.
    """
    if not _temporal_available():
        return None
    import asyncio
    from temporalio.client import Client
    _, _, addr = _temporal_grpc_addr()
    tq = os.environ.get("TEMPORAL_TASK_QUEUE", "forgecad")
    ns = os.environ.get("TEMPORAL_NAMESPACE", "default")
    # Readable, unique workflow id: forgecad-<prompt-slug>-<ms> (ms keeps it unique per submit)
    _slug = re.sub(r"[^a-z0-9]+", "-", (prompt or "design").lower()).strip("-")[:40] or "design"
    wid = f"forgecad-{_slug}-{int(time.time() * 1000)}"

    has_qa = bool(qa)
    # Host clarify only when UI has no answers (never pass empty list with clarify=False)
    payload = {
        "prompt": prompt,
        "reference_image_path": image_path or None,
        "clarifications": qa if has_qa else None,
        "clarify": not has_qa,
    }

    async def _go():
        client = await Client.connect(addr, namespace=ns)
        await client.start_workflow(
            "ForgeCADRunWorkflow",
            payload,
            id=wid, task_queue=tq)
        return wid

    try:
        return asyncio.run(_go())
    except Exception as e:
        print(f"[ui] temporal start failed ({e}); falling back to direct run.")
        return None


def _list_temporal_workflows(limit: int = 40):
    """Workflows that ACTUALLY exist in the live Temporal server (so every link opens).
    Returns [{"wid","status","start"}], newest first; [] on any failure."""
    if not _temporal_available():
        return []
    import asyncio
    from temporalio.client import Client
    _, _, addr = _temporal_grpc_addr()
    ns = os.environ.get("TEMPORAL_NAMESPACE", "default")

    async def _go():
        client = await Client.connect(addr, namespace=ns)
        out = []
        async for wf in client.list_workflows('WorkflowType = "ForgeCADRunWorkflow"'):
            st = getattr(wf, "status", None)
            status = getattr(st, "name", None) or str(st or "")
            out.append({"wid": wf.id, "status": status.title() if status else "?",
                        "start": getattr(wf, "start_time", None)})
            if len(out) >= limit:
                break
        return out

    try:
        wfs = asyncio.run(_go())
        wfs.sort(key=lambda w: str(w.get("start") or ""), reverse=True)
        return wfs
    except Exception as e:
        print(f"[ui] list_workflows failed: {e}", flush=True)
        return []


def _ensure_temporal_worker() -> bool:
    """Start a worker if none is alive. NEVER kills an existing worker (that aborts concurrent runs).

    Worker env is forced through temporal_harness.ports so it always shares TEMPORAL_ADDRESS
    with the UI client (fixes dual-stack zombie workflows).
    """
    if _worker_alive():
        return True
    # Soft start without kill-all
    try:
        LOGS.mkdir(exist_ok=True)
        wlog = open(LOGS / "temporal_worker.log", "ab")
        try:
            from temporal_harness.ports import apply_env
            env = apply_env({
                **os.environ,
                "PYTHONPATH": str(ROOT),
                "FORGECAD_WORKER_BUILD": "v2-create_run",
                "FORGECAD_WORKER_THREADS": os.environ.get("FORGECAD_WORKER_THREADS", "4"),
                "PYTHONUNBUFFERED": "1",
            })
        except Exception:
            env = {
                **os.environ,
                "PYTHONPATH": str(ROOT),
                "FORGECAD_WORKER_BUILD": "v2-create_run",
                "FORGECAD_WORKER_THREADS": os.environ.get("FORGECAD_WORKER_THREADS", "4"),
                "PYTHONUNBUFFERED": "1",
            }
        # Mirror into process so subsequent client calls match
        os.environ["TEMPORAL_ADDRESS"] = env.get("TEMPORAL_ADDRESS") or os.environ.get(
            "TEMPORAL_ADDRESS", "")
        with _TLOCK:
            # Double-check under lock
            if _worker_alive():
                return True
            _TPROCS["worker"] = subprocess.Popen(
                [sys.executable, "-u", "-m", "temporal_harness.worker"],
                cwd=str(ROOT), env=env, stdout=wlog, stderr=wlog)
        time.sleep(2.0)
        return _worker_alive()
    except Exception as e:
        print(f"[ui] ensure worker failed: {e}", file=sys.stderr)
        return False


# ----------------------------------------------------------------- HTML
def _config():
    return orchestrator.load_run_config()


def _info(tip: str) -> str:
    """A small circular (i) tooltip: shows `tip` on hover/focus. Accessible (tabindex)."""
    return f'<span class="info" tabindex="0" data-tip="{html.escape(tip)}">i</span>'


def _temporal_grpc_addr():
    """Client + worker must share this address (default 127.0.0.1:7234 via ports.py)."""
    try:
        from temporal_harness.ports import grpc_host_port_addr, apply_env
        # Keep process env aligned so subprocess workers inherit the same address
        apply_env(os.environ)
        return grpc_host_port_addr()
    except Exception:
        addr = os.environ.get("TEMPORAL_ADDRESS", "127.0.0.1:7234")
        host, _, port = addr.partition(":")
        return host or "127.0.0.1", int(port or "7234"), addr


def _temporal_ui_url() -> str:
    """ForgeCAD Temporal Web UI (default :8234). Override with TEMPORAL_UI_URL."""
    try:
        from temporal_harness.ports import ui_url
        return ui_url()
    except Exception:
        return os.environ.get("TEMPORAL_UI_URL", "http://127.0.0.1:8234").rstrip("/")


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


def _kill_forgecad_workers() -> int:
    """Terminate managed + orphaned temporal_harness.worker processes. Fail-open."""
    import signal as _signal
    killed = 0
    with _TLOCK:
        p = _TPROCS.get("worker")
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=4)
                killed += 1
            except Exception:
                try:
                    p.kill()
                    killed += 1
                except Exception:
                    pass
            _TPROCS["worker"] = None
    try:
        out = subprocess.check_output(
            ["pgrep", "-f", "temporal_harness.worker"], text=True, timeout=2)
        for pid_s in out.split():
            try:
                pid = int(pid_s)
                if pid == os.getpid():
                    continue
                os.kill(pid, _signal.SIGTERM)
                killed += 1
            except Exception:
                pass
        time.sleep(0.8)
        try:
            out2 = subprocess.check_output(
                ["pgrep", "-f", "temporal_harness.worker"], text=True, timeout=2)
            for pid_s in out2.split():
                try:
                    os.kill(int(pid_s), _signal.SIGKILL)
                except Exception:
                    pass
        except Exception:
            pass
    except Exception:
        pass
    return killed


def _active_durable_runs() -> int:
    """How many Temporal jobs are still running in this UI process (registry)."""
    try:
        if REGISTRY is not None:
            return sum(
                1 for r in REGISTRY.list_runs(active_only=True, limit=50)
                if str(r.get("mode") or "").startswith("temporal")
            )
    except Exception:
        pass
    with _LOCK:
        if (_RUN.get("status") in ("running", "queued")
                and str(_RUN.get("mode") or "").startswith("temporal")):
            return 1
    return 0


def _respawn_temporal_worker(force: bool = False) -> bool:
    """Kill any old worker and start a fresh one with current code. Fail-open → False.

    Refuses to kill when durable runs are active unless force=True — mid-flight
    worker kill is the #1 cause of CancelledError / empty Temporal history failures.
    """
    if not force and _active_durable_runs() > 0:
        print("[ui] refuse worker respawn: durable runs still active "
              f"(count={_active_durable_runs()}). Use force=1 or wait.",
              file=sys.stderr)
        return _worker_alive()
    try:
        _kill_forgecad_workers()
        LOGS.mkdir(exist_ok=True)
        wlog = open(LOGS / "temporal_worker.log", "ab")
        try:
            from temporal_harness.ports import apply_env
            env = apply_env({
                **os.environ,
                "PYTHONPATH": str(ROOT),
                "FORGECAD_WORKER_BUILD": "v3-stages",
                "FORGECAD_WORKER_THREADS": os.environ.get("FORGECAD_WORKER_THREADS", "2"),
                "FORGECAD_GEOMETRY_PARALLELISM": os.environ.get(
                    "FORGECAD_GEOMETRY_PARALLELISM", "1"),
                "PYTHONUNBUFFERED": "1",
            })
        except Exception:
            env = {
                **os.environ,
                "PYTHONPATH": str(ROOT),
                "FORGECAD_WORKER_BUILD": "v3-stages",
                "FORGECAD_WORKER_THREADS": os.environ.get("FORGECAD_WORKER_THREADS", "2"),
                "PYTHONUNBUFFERED": "1",
            }
        with _TLOCK:
            _TPROCS["worker"] = subprocess.Popen(
                [sys.executable, "-u", "-m", "temporal_harness.worker"],
                cwd=str(ROOT), env=env, stdout=wlog, stderr=wlog)
        time.sleep(2.2)
        with _TLOCK:
            p = _TPROCS.get("worker")
            if p is None or p.poll() is not None:
                return False
        return True
    except Exception as e:
        print(f"[ui] worker respawn failed: {e}", file=sys.stderr)
        return False


def _humanize_temporal_error(err: str) -> str:
    """Map Temporal/SDK errors to actionable English (never raises)."""
    e = (err or "").lower()
    if "not registered" in e or "create_run_activity" in e or "export_finalize" in e:
        return (
            "Stale Temporal worker (old code). The workflow needs create_run_activity but the "
            "running worker only knows older activities. Fix: Temporal page → Stop → Start "
            "(or `./scripts/forgecad down && ./scripts/forgecad up`), OR leave Temporal "
            "unchecked and use direct mode. This is NOT a CAD failure — the RLM never started."
        )
    if "workflow not found" in e or "notfound" in e:
        return (
            "Workflow missing on this Temporal server (wrong port/stack or expired run). "
            "Use direct mode, or restart ForgeCAD Temporal on the address shown in the badge."
        )
    if "heartbeat" in e and "timeout" in e:
        return (
            "Temporal heartbeat timeout: the durable activity stopped reporting progress for too "
            "long. Often this was a worker bug (heartbeats from a thread without activity context) "
            "— fixed in current code: restart the worker once (`./scripts/forgecad down && up`). "
            "It is NOT necessarily a bad design: check renders/<run_id>/ and "
            "exports/<run_id>/besteffort_* for partial artifacts. Prefer direct mode for long demos "
            "if Temporal is not restarted. Details: " + (err or "")
        )
    if "activity task timed out" in e or "activityerror" in e:
        return (
            "Temporal activity timed out (start-to-close or heartbeat). The agent may still have "
            "written renders/exports under this run_id. Restart worker with current code, or use "
            "direct mode. Details: " + (err or "")
        )
    if "workflow execution failed" in e or "workflowfailure" in e:
        # Nested heartbeat often appears only in the cause string
        if "heartbeat" in e:
            return _humanize_temporal_error("activity heartbeat timeout: " + (err or ""))
        return (
            "Durable workflow failed. Common causes: (1) heartbeat timeout on long runs — restart "
            "worker with current heartbeat fix; (2) stale worker missing activities; (3) dual "
            "Temporal stacks. Check renders/exports for this run_id. Details: " + (err or "")
        )
    return err or "unknown Temporal error"


def _start_temporal_stack():
    """Bring up the dev server + worker. Always respawns worker so activity list matches code."""
    if not _temporal_cli_installed():
        return (False, "Temporal CLI not installed. Install: `brew install temporal`.")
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

        if st["grpc_reachable"] and not st["owned_by_ui"] and not st["web_ui_reachable"]:
            return (False,
                    f"Port {port} has a foreign Temporal gRPC (often Docker GAH). "
                    f"Stop it or use direct mode (uncheck Temporal). "
                    f"See docs: dual Temporal causes ghost failures.")

        # Hard refuse if another start-dev is listening on the *other* common port
        # (classic zombie: workflow on 7233, worker on 7234).
        alt = 7233 if int(port) != 7233 else 7234
        if _tcp_reachable("127.0.0.1", alt) and _tcp_reachable(host, port):
            return (False,
                    f"Two Temporal servers detected (:{port} and :{alt}). "
                    f"Run `./scripts/forgecad down` (or free both ports) then Start Temporal once. "
                    f"Client+worker must share one TEMPORAL_ADDRESS.")

        # Start server if needed (under lock only for Popen handle)
        with _TLOCK:
            if not st["web_ui_reachable"] and not _server_proc_alive():
                if not st["grpc_reachable"]:
                    slog = open(LOGS / "temporal_server.log", "ab")
                    # Force process env to canonical address before spawn
                    try:
                        from temporal_harness.ports import apply_env
                        apply_env(os.environ)
                    except Exception:
                        pass
                    cmd = ["temporal", "server", "start-dev",
                           "--port", str(port), "--ui-port", str(ui_port)]
                    env = dict(os.environ)
                    env["TEMPORAL_ADDRESS"] = addr
                    _TPROCS["server"] = subprocess.Popen(
                        cmd, cwd=str(ROOT), stdout=slog, stderr=slog, env=env)
        if not st["grpc_reachable"]:
            for _ in range(30):
                if _tcp_reachable(host, port):
                    break
                time.sleep(0.5)
            if not _tcp_reachable(host, port):
                return (False, "Temporal server did not come up — see logs/temporal_server.log.")

        # Prefer soft-ensure: never kill an already-running worker (aborts concurrent runs).
        # Only force-respawn when no worker is alive.
        if _worker_alive():
            pass  # keep long-lived worker; activity list updates require idle Stop→Start
        elif not _respawn_temporal_worker(force=False):
            return (False, "Worker failed to start — see logs/temporal_worker.log. "
                           "Or uncheck Temporal and use direct mode.")
        st2 = _temporal_status()
        if st2["health"] == "healthy":
            return (True, f"Temporal healthy (gRPC {addr}, Web UI {st2['web_ui_url']}, "
                          f"worker alive — stages: create→clarify→rlm_design→host_finalize→export→ingest).")
        if st2["grpc_reachable"] and st2["worker_alive"]:
            return (True, "Temporal worker ready (current code).")
        return (True, "Temporal stack started.")
    except Exception as e:
        return (False, f"could not start Temporal: {type(e).__name__}: {e}")


def _stop_temporal_stack(force: bool = False):
    """Terminate the worker then the server (fail-open).

    At UI exit we do NOT kill the worker by default if durable runs are active or
    FORGECAD_KEEP_WORKER=1 — that cancels healthy RLM jobs (CancelledError).
    Explicit /temporal/stop still stops everything when force=True.
    """
    keep = os.environ.get("FORGECAD_KEEP_WORKER", "1") not in ("0", "false", "False", "no")
    if not force and keep and _active_durable_runs() > 0:
        print("[ui] atexit/stop: leaving worker alive (active durable runs); "
              "set FORGECAD_KEEP_WORKER=0 to always kill.", file=sys.stderr)
        return
    if not force and keep and _worker_alive() and not force:
        # On UI exit with keep=1: leave external/managed worker running for resume
        print("[ui] leaving Temporal worker running (FORGECAD_KEEP_WORKER=1). "
              "Use Temporal page → Stop or ./scripts/forgecad down.", file=sys.stderr)
        with _TLOCK:
            # Detach handle so we don't terminate on process teardown
            _TPROCS["worker"] = None
            p = _TPROCS.get("server")
            # Keep server too if we keep worker
            if p is not None:
                _TPROCS["server"] = None
        return
    try:
        _kill_forgecad_workers()
    except Exception:
        pass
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


def _atexit_temporal():
    _stop_temporal_stack(force=False)


atexit.register(_atexit_temporal)


def _tail(path, n=40):
    try:
        if path.exists():
            return "".join(path.read_text(errors="replace").splitlines(keepends=True)[-n:])
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Skills KB (UI only) — scan skills/kb/*.md. NOT primitives (separate page).
# Runtime agent recipes stay in skills/*.md + load_skill — untouched.
# ---------------------------------------------------------------------------
SKILLS_KB_DIR = ROOT / "skills" / "kb"
# Prefer this order when files exist; any extra .md files still appear (scan-only).
_SKILLS_PREFERRED_ORDER = ("joints", "patterns", "assembly")
_PRIMITIVE_CONTOUR_KEYS = frozenset({
    "lofted_box", "lofted_sections", "revolved_profile",
    "swept_circle", "swept_profile",
})
_PRIMITIVE_MODIFIERS = (
    {
        "name": "fillet",
        "description": "Round edges of the running solid.",
        "parameters": {
            "radius": {"type": "float", "description": "Fillet radius"},
            "edges": {"type": "str", "description": "all | vertical | top | bottom", "default": "all"},
        },
    },
    {
        "name": "chamfer",
        "description": "Bevel edges of the running solid.",
        "parameters": {
            "distance": {"type": "float", "description": "Chamfer distance"},
            "edges": {"type": "str", "description": "all | vertical | top | bottom", "default": "all"},
        },
    },
    {
        "name": "shell",
        "description": "Hollow the solid to a wall thickness; open one face.",
        "parameters": {
            "thickness": {"type": "float", "description": "Wall thickness"},
            "face": {"type": "str", "description": "top | bottom | left | right | front | back"},
        },
    },
)


def _skill_kb_safe_id(name: str) -> str:
    """Normalize skill id: basename without .md, safe chars only."""
    stem = Path(str(name or "")).stem.strip().lower()
    out = []
    for ch in stem:
        if ch.isalnum() or ch in "-_":
            out.append(ch)
        elif ch in " .":
            out.append("_")
    return "".join(out).strip("_") or ""


def _skill_kb_path(skill_id: str) -> Path | None:
    """Resolve id → skills/kb/<id>.md; reject path traversal."""
    sid = _skill_kb_safe_id(skill_id)
    if not sid or sid in (".", ".."):
        return None
    path = (SKILLS_KB_DIR / f"{sid}.md").resolve()
    try:
        path.relative_to(SKILLS_KB_DIR.resolve())
    except Exception:
        return None
    return path


def _skill_body_stats(text: str) -> tuple:
    lines = text.count("\n") + (1 if text and not text.endswith("\n") else 0)
    words = len(text.split()) if text else 0
    return len(text or ""), lines, words


def _skill_item_from_md(path: Path, *, include_body: bool) -> dict | None:
    sid = _skill_kb_safe_id(path.stem)
    if not sid:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return None
    title = sid.replace("_", " ").title()
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            title = s.lstrip("#").strip() or title
            break
    chars, lines, words = _skill_body_stats(text)
    item = {
        "id": sid,
        "title": title,
        "filename": f"{sid}.md",
        "path": f"skills/kb/{sid}.md",
        "chars": chars,
        "lines": lines,
        "words": words,
        "kind": "knowledge_base",
        "exists": True,
    }
    if include_body:
        item["body"] = text
    return item


def _list_skills(*, include_body: bool = False) -> list:
    """Scan skills/kb/*.md only — not hardcoded skill catalog, not primitives."""
    by_id = {}
    try:
        if SKILLS_KB_DIR.is_dir():
            for path in SKILLS_KB_DIR.glob("*.md"):
                item = _skill_item_from_md(path, include_body=include_body)
                if item:
                    by_id[item["id"]] = item
    except Exception:
        pass
    out = []
    seen = set()
    for sid in _SKILLS_PREFERRED_ORDER:
        if sid in by_id:
            out.append(by_id[sid])
            seen.add(sid)
    for sid in sorted(by_id.keys()):
        if sid not in seen:
            out.append(by_id[sid])
    return out


def _skill_detail(skill_id: str) -> dict | None:
    sid = _skill_kb_safe_id(skill_id)
    if not sid:
        return None
    path = _skill_kb_path(sid)
    if path is None or not path.is_file():
        return None
    return _skill_item_from_md(path, include_body=True)


def _skills_api_payload(skill_id: str = None) -> dict:
    """JSON for /api/skills and /api/skills/{id} — KB files only."""
    note = (
        "Layout craft skills (joints · patterns · assembly). "
        "Primitives live under /primitives. "
        "Add domain skills — coming soon."
    )
    upload = {
        "enabled": False,
        "status": "coming_soon",
        "message": "Upload domain skills — feature coming soon.",
    }
    if skill_id:
        detail = _skill_detail(skill_id)
        if not detail:
            return {"ok": False, "error": f"unknown skill '{skill_id}'",
                    "skills": [], "count": 0, "upload": upload, "note": note}
        return {"ok": True, "skill": detail, "count": 1, "upload": upload, "note": note}
    skills = _list_skills(include_body=False)
    return {
        "ok": True,
        "skills": skills,
        "count": len(skills),
        "upload": upload,
        "note": note,
    }


def _prim_param_rows(params) -> list:
    rows = []
    if not isinstance(params, dict):
        return rows
    for pk, pv in params.items():
        if not isinstance(pv, dict):
            pv = {"type": type(pv).__name__, "default": pv, "description": ""}
        rows.append({
            "name": pk,
            "type": str(pv.get("type") or ""),
            "default": "" if pv.get("default") is None else pv.get("default"),
            "description": str(pv.get("description") or ""),
        })
    return rows


def _prim_item_from_entry(name: str, entry: dict, *, section: str = "solids") -> dict:
    desc = (entry.get("description") or "").strip() or "—"
    if "." in desc:
        desc = desc.split(".")[0].strip() + "."
    ver = entry.get("verification") or []
    if not isinstance(ver, list):
        ver = []
    tmpl = entry.get("template")
    if tmpl is not None:
        tmpl = str(tmpl)
    return {
        "name": name,
        "description": desc,
        "parameters": _prim_param_rows(entry.get("parameters") or {}),
        "template": tmpl or "",
        "verification": [str(v) for v in ver],
        "section": section,
        "kind": "primitive" if section != "modifiers" else "modifier",
    }


# Idiomatic sketches for modifiers (not in primitives.json)
_MODIFIER_TEMPLATES = {
    "fillet": 'result = result.edges(edges).fillet(radius)  # edges: all|vertical|top|bottom',
    "chamfer": 'result = result.edges(edges).chamfer(distance)',
    "shell": 'result = result.faces(face).shell(thickness)  # open face: top|bottom|…',
}


def _primitives_catalog() -> dict:
    """Live library from schemas/primitives.json + host modifiers. Sections for UI."""
    prim_path = ROOT / "schemas" / "primitives.json"
    solids, contours = [], []
    by_name = {}
    err = None
    try:
        data = json.loads(prim_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("primitives.json is not an object")
        for name in sorted(data.keys()):
            entry = data[name]
            if not isinstance(entry, dict):
                continue
            sec = "contours" if name in _PRIMITIVE_CONTOUR_KEYS else "solids"
            item = _prim_item_from_entry(name, entry, section=sec)
            by_name[name] = item
            if sec == "contours":
                contours.append(item)
            else:
                solids.append(item)
    except Exception as e:
        err = str(e)
    modifiers = []
    for m in _PRIMITIVE_MODIFIERS:
        item = {
            "name": m["name"],
            "description": m["description"],
            "parameters": _prim_param_rows(m.get("parameters") or {}),
            "template": _MODIFIER_TEMPLATES.get(m["name"], ""),
            "verification": [],
            "section": "modifiers",
            "kind": "modifier",
        }
        modifiers.append(item)
        by_name[m["name"]] = item
    sections = [
        {"id": "solids", "title": "Solids", "items": solids},
        {"id": "contours", "title": "Contours", "items": contours},
        {"id": "modifiers", "title": "Modifiers", "items": modifiers},
    ]
    total = sum(len(s["items"]) for s in sections)
    return {
        "ok": err is None,
        "error": err,
        "source": "schemas/primitives.json",
        "total": total,
        "sections": sections,
        "by_name": by_name,
        "add": {
            "enabled": False,
            "status": "coming_soon",
            "message": "Add primitives to this section — feature coming soon.",
        },
    }


def _primitives_api_payload(name: str = None) -> dict:
    cat = _primitives_catalog()
    if name:
        key = str(name).strip()
        item = (cat.get("by_name") or {}).get(key)
        if not item:
            return {"ok": False, "error": f"unknown primitive '{key}'", "item": None,
                    "add": cat.get("add")}
        return {"ok": True, "item": item, "add": cat.get("add")}
    # slim list payload (no by_name dump)
    return {
        "ok": cat.get("ok"),
        "error": cat.get("error"),
        "source": cat.get("source"),
        "total": cat.get("total"),
        "sections": cat.get("sections"),
        "add": cat.get("add"),
    }


def _prim_detail_html(item: dict) -> str:
    """Server-render one primitive detail pane."""
    if not item:
        return "<p class='note'>Select a primitive from the library.</p>"
    name = html.escape(str(item.get("name") or ""))
    desc = html.escape(str(item.get("description") or ""))
    sec = html.escape(str(item.get("section") or ""))
    kind = html.escape(str(item.get("kind") or "primitive"))
    params = item.get("parameters") or []
    if params:
        rows = "".join(
            f"<tr><td><code>{html.escape(str(p.get('name')))}</code></td>"
            f"<td>{html.escape(str(p.get('type')))}</td>"
            f"<td class='mono'>{html.escape(str(p.get('default')))}</td>"
            f"<td>{html.escape(str(p.get('description')))}</td></tr>"
            for p in params
        )
        param_html = (
            f"<table class='prim-param-table prim-param-table-lg'>"
            f"<tr><th>parameter</th><th>type</th><th>default</th><th>description</th></tr>"
            f"{rows}</table>"
        )
    else:
        param_html = "<p class='note'>No parameters.</p>"
    tmpl = str(item.get("template") or "")
    if tmpl:
        tmpl_html = (
            f"<div class='prim-code-head'><span>CadQuery template</span>"
            f"<button type='button' class='btn prim-copy-btn' data-prim-copy='1'>Copy</button></div>"
            f"<pre class='prim-code' id='prim-template-code'>{html.escape(tmpl)}</pre>"
        )
    else:
        tmpl_html = "<p class='note'>No template on file for this entry.</p>"
    ver = item.get("verification") or []
    if ver:
        chips = "".join(
            f"<span class='prim-ver-chip'>{html.escape(str(v))}</span>" for v in ver
        )
        ver_html = f"<div class='prim-ver-row'>{chips}</div>"
    else:
        ver_html = (
            "<p class='note'>No dedicated probes listed"
            f"{' · modifier verb' if kind == 'modifier' else ''}.</p>"
        )
    return f"""
<div class="prim-detail-inner" data-prim-name="{name}">
  <div class="prim-detail-kicker mono">{sec} · {kind}</div>
  <h1 class="prim-detail-title"><code>{name}</code></h1>
  <p class="prim-detail-desc">{desc}</p>
  <h2 class="prim-detail-h">Parameters</h2>
  {param_html}
  <h2 class="prim-detail-h">CadQuery</h2>
  {tmpl_html}
  <h2 class="prim-detail-h">Verification</h2>
  {ver_html}
</div>
"""


def _primitives_page(selected: str = None) -> bytes:
    """Master–detail primitive library: rail list + full template/params/probes."""
    cat = _primitives_catalog()
    by_name = cat.get("by_name") or {}
    sel = (selected or "").strip()
    if not sel or sel not in by_name:
        # prefer box, else first solid, else first anything
        if "box" in by_name:
            sel = "box"
        else:
            for sec in cat.get("sections") or []:
                items = sec.get("items") or []
                if items:
                    sel = items[0].get("name") or ""
                    break
    rail_bits = []
    for sec in cat.get("sections") or []:
        sid = html.escape(sec.get("id") or "")
        title = html.escape(sec.get("title") or sid)
        items = sec.get("items") or []
        n = len(items)
        rows = []
        for it in items:
            nm = str(it.get("name") or "")
            active = " is-active" if nm == sel else ""
            rows.append(
                f'<button type="button" class="prim-rail-item{active}" '
                f'data-prim-name="{html.escape(nm)}" data-prim-section="{sid}">'
                f'<code>{html.escape(nm)}</code></button>'
            )
        rail_bits.append(
            f'<div class="prim-rail-sec" data-prim-section="{sid}">'
            f'<div class="prim-rail-sec-h">'
            f'<span>{title}</span>'
            f'<span class="prim-rail-sec-meta">'
            f'<span class="note">{n}</span> '
            f'<button type="button" class="prim-add-btn" data-prim-add="{sid}" '
            f'title="Add to {title}">+</button></span></div>'
            f'<div class="prim-rail-list">{"".join(rows)}</div></div>'
        )
    detail = _prim_detail_html(by_name.get(sel) if sel else None)
    total = int(cat.get("total") or 0)
    err = cat.get("error")
    err_html = f"<p class='err'>Library load issue: {html.escape(err)}</p>" if err else ""
    body = f"""
<div class="prim-lib" id="primitives-root" data-selected="{html.escape(sel or '')}">
  <aside class="prim-rail">
    <div class="prim-rail-head">
      <div class="prim-rail-h">Primitives</div>
      <div class="prim-rail-sub">{total} shapes · live library</div>
      <input type="search" class="prim-search" id="prim-search"
        placeholder="Search shapes…" autocomplete="off">
    </div>
    <div class="prim-rail-body" id="prim-rail-body">
      {"".join(rail_bits)}
    </div>
    <p class="note prim-rail-foot">Source <code>schemas/primitives.json</code>
      · Skills → <a href="/skills">layout craft</a></p>
  </aside>
  <section class="prim-viewer">
    {err_html}
    <div class="prim-detail" id="prim-detail">{detail}</div>
  </section>
</div>
<div class="skills-modal" id="prim-add-modal" hidden>
  <div class="skills-modal-backdrop" data-prim-modal-close="1"></div>
  <div class="skills-modal-panel skills-modal-sm op-card" role="dialog" aria-modal="true">
    <div class="skills-modal-head">
      <h2>Add primitive</h2>
      <button type="button" class="op-btn-ghost" data-prim-modal-close="1" aria-label="Close">✕</button>
    </div>
    <p><span class="skill-badge skill-badge-soon">Feature coming soon</span></p>
    <p class="note" id="prim-add-msg">Extend this section of the primitive library.
      New shapes will use the same host build path.</p>
    <button type="button" class="btn" data-prim-modal-close="1">Got it</button>
  </div>
</div>
"""
    return _console_shell(
        body, active="primitives", title="TrueSolids — Primitives", wide=True,
    )


def _simple_md_to_html(text: str) -> str:
    """Minimal markdown → HTML for skill viewer (headings, lists, tables, code, bold)."""
    import re as _re
    if not text:
        return "<p class='note'>Empty skill.</p>"
    lines = text.replace("\r\n", "\n").split("\n")
    html_parts = []
    i = 0
    in_code = False
    code_buf = []
    in_ul = False
    in_table = False
    table_rows = []

    def flush_ul():
        nonlocal in_ul
        if in_ul:
            html_parts.append("</ul>")
            in_ul = False

    def flush_table():
        nonlocal in_table, table_rows
        if not in_table:
            return
        html_parts.append('<div class="skill-md-tablewrap"><table class="skill-md-table">')
        for ri, row in enumerate(table_rows):
            tag = "th" if ri == 0 else "td"
            # skip separator row |---|
            if ri == 1 and all(_re.match(r"^:?-+:?$", c.strip()) for c in row if c.strip()):
                continue
            cells = "".join(f"<{tag}>{_inline_md(c.strip())}</{tag}>" for c in row)
            html_parts.append(f"<tr>{cells}</tr>")
        html_parts.append("</table></div>")
        in_table = False
        table_rows = []

    def _inline_md(s: str) -> str:
        s = html.escape(s)
        s = _re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = _re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = _re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", s)
        return s

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            flush_ul()
            flush_table()
            if not in_code:
                in_code = True
                code_buf = []
            else:
                block = html.escape("\n".join(code_buf))
                html_parts.append(f"<pre class='skill-md-code'><code>{block}</code></pre>")
                in_code = False
                code_buf = []
            i += 1
            continue
        if in_code:
            code_buf.append(line)
            i += 1
            continue
        if line.strip().startswith("|") and line.strip().endswith("|"):
            flush_ul()
            cells = [c for c in line.strip().strip("|").split("|")]
            if not in_table:
                in_table = True
                table_rows = []
            table_rows.append(cells)
            i += 1
            continue
        else:
            flush_table()
        m = _re.match(r"^(#{1,3})\s+(.*)$", line)
        if m:
            flush_ul()
            level = len(m.group(1))
            html_parts.append(f"<h{level} class='skill-md-h'>{_inline_md(m.group(2))}</h{level}>")
            i += 1
            continue
        if _re.match(r"^[-*]\s+", line.strip()):
            if not in_ul:
                html_parts.append("<ul class='skill-md-ul'>")
                in_ul = True
            item = _re.sub(r"^[-*]\s+", "", line.strip())
            html_parts.append(f"<li>{_inline_md(item)}</li>")
            i += 1
            continue
        flush_ul()
        if not line.strip():
            i += 1
            continue
        html_parts.append(f"<p class='skill-md-p'>{_inline_md(line.strip())}</p>")
        i += 1
    flush_ul()
    flush_table()
    if in_code and code_buf:
        block = html.escape("\n".join(code_buf))
        html_parts.append(f"<pre class='skill-md-code'><code>{block}</code></pre>")
    return "\n".join(html_parts)


def _skills_page(selected_id: str = None) -> bytes:
    """DTCM-style knowledge base: file list + markdown viewer + add (coming soon)."""
    skills = _list_skills(include_body=False)
    n = len(skills)
    sel = _skill_kb_safe_id(selected_id) if selected_id else ""
    if not sel and skills:
        sel = skills[0]["id"]
    detail = _skill_detail(sel) if sel else None

    list_items = []
    for s in skills:
        active = " is-active" if s["id"] == sel else ""
        list_items.append(
            f'<button type="button" class="skill-kb-item{active}" '
            f'data-skill-id="{html.escape(s["id"])}" '
            f'title="{html.escape(s.get("title") or s["id"])}">'
            f'<span class="skill-kb-ico">&#128196;</span>'
            f'<span class="skill-kb-name">{html.escape(s["id"])}</span>'
            f'</button>'
        )
    list_html = "".join(list_items) if list_items else (
        '<p class="note skill-kb-empty">No skills in knowledge base yet.</p>'
    )

    if detail:
        body_html = _simple_md_to_html(detail.get("body") or "")
        crumb = f'KB&nbsp;/&nbsp;{html.escape(detail.get("filename") or (sel + ".md"))}'
        kind = detail.get("kind") or "knowledge_base"
        src = "live catalog" if kind == "generated" else "Markdown"
        foot = (
            f'{int(detail.get("lines") or 0)} lines · '
            f'{int(detail.get("words") or 0)} words · {src}'
        )
        if detail.get("n_primitives"):
            foot = f'{int(detail["n_primitives"])} primitives · {foot}'
    else:
        body_html = "<p class='note'>Select a skill from the knowledge base.</p>"
        crumb = "KB"
        foot = ""

    body = f"""
<div class="skill-kb" id="skills-root" data-selected="{html.escape(sel or '')}">
  <aside class="skill-kb-rail">
    <div class="skill-kb-rail-head">
      <div class="skill-kb-rail-title">
        <span class="skill-kb-rail-ico">&#128214;</span>
        <div>
          <div class="skill-kb-rail-h">Skills</div>
          <div class="skill-kb-rail-sub">{n} file{"s" if n != 1 else ""}</div>
        </div>
      </div>
      <button type="button" class="skill-kb-add" id="skill-add-btn" title="Add skill"
        aria-label="Add skill">+</button>
    </div>
    <div class="skill-kb-section">
      <div class="skill-kb-section-lab">
        <span>Knowledge Base</span>
        <span class="skill-kb-section-n">{n}</span>
      </div>
      <div class="skill-kb-list" id="skill-kb-list" role="listbox" aria-label="Skills">
        {list_html}
      </div>
    </div>
    <p class="note skill-kb-footnote">Primitives → <a href="/primitives">Library</a> ·
      + skill <span class="skill-badge skill-badge-soon">soon</span></p>
  </aside>
  <section class="skill-kb-viewer" id="skill-kb-viewer">
    <header class="skill-kb-viewer-head">
      <div class="skill-kb-crumb mono" id="skill-kb-crumb">{crumb}</div>
    </header>
    <div class="skill-kb-body" id="skill-kb-body">{body_html}</div>
    <footer class="skill-kb-foot mono" id="skill-kb-foot">{html.escape(foot)}</footer>
  </section>
</div>

<div class="skills-modal" id="skill-add-modal" hidden>
  <div class="skills-modal-backdrop" data-skill-modal-close="1"></div>
  <div class="skills-modal-panel skills-modal-sm op-card" role="dialog" aria-modal="true">
    <div class="skills-modal-head">
      <h2>Add skill</h2>
      <button type="button" class="op-btn-ghost" data-skill-modal-close="1" aria-label="Close">✕</button>
    </div>
    <p><span class="skill-badge skill-badge-soon">Feature coming soon</span></p>
    <p class="note">Upload your own domain skills into this knowledge base.
      Host geometry checks stay unchanged.</p>
    <button type="button" class="btn" data-skill-modal-close="1">Got it</button>
  </div>
</div>
"""
    return _console_shell(
        body, active="skills", title="TrueSolids — Skills", wide=True,
    )


def _memory_page(object_key: str = None) -> bytes:
    """Hierarchical structure memory: object types → cards → parts → primitives."""
    try:
        import structure_store as _ss
        summ = _ss.summary()
        learn = _ss.learning_report()
    except Exception as e:
        return _console_shell(
            f"<h1>Knowledge Graph</h1><p class='err'>structure_store unavailable: "
            f"{html.escape(str(e))}</p>",
            active="memory", title="TrueSolids — Knowledge Graph", wide=True)

    hit = learn.get("hit_rate", 0)
    try:
        hit_pct = f"{round(float(hit) * 100)}%"
    except Exception:
        hit_pct = str(hit)

    kpis = f"""
<div class="op-kpis op-kpis-sm">
  <div class="op-kpi"><div class="op-kpi-v">{summ.get('n_cards', 0)}</div><div class="op-kpi-l">Structure cards</div></div>
  <div class="op-kpi accent"><div class="op-kpi-v">{html.escape(hit_pct)}</div><div class="op-kpi-l">Seed hit rate</div></div>
  <div class="op-kpi"><div class="op-kpi-v">{learn.get('avg_iters_seed') if learn.get('avg_iters_seed') is not None else '—'}</div>
    <div class="op-kpi-l">Avg iter (seeded)</div></div>
  <div class="op-kpi"><div class="op-kpi-v">{learn.get('avg_iters_cold') if learn.get('avg_iters_cold') is not None else '—'}</div>
    <div class="op-kpi-l">Avg iter (cold)</div></div>
  <div class="op-kpi ok"><div class="op-kpi-v">{summ.get('n_human_approved', 0)}</div><div class="op-kpi-l">Human-approved</div></div>
</div>
"""
    body = f"""

{kpis}
<div class="struct-toolbar">
  <button type="button" class="op-btn-ghost" id="struct-back">← Back</button>
  <button type="button" class="op-btn-ghost" id="struct-all">All</button>
  <nav class="struct-crumb" id="struct-crumb" aria-label="Breadcrumb"></nav>
  <span class="spacer"></span>
  <span class="note">Click a node to reveal the next layer</span>
</div>
<div class="struct-layout">
  <div class="struct-canvas op-card" id="struct-graph">
    <p class="note op-loading">Loading knowledge graph…</p>
  </div>
  <aside class="struct-side op-card" id="struct-detail">
    <span class="note">Select a node to inspect topology.</span>
  </aside>
</div>
<details class="op-footnote">
  <summary>How the knowledge graph works</summary>
  <p class="note">Host extracts structure cards from GeometryPlans (parts + attach mates) — not NLP.
  Freeform code is never seeded. Approve in Review promotes confidence.</p>
</details>
"""
    return _console_shell(
        body, active="memory", title="TrueSolids — Knowledge Graph", wide=True,
        extra_js='<script defer src="/static/structure.js?v=3"></script>',
    )


def _load_showcase() -> list:
    """Gallery cards: human-approved designs first, then curated ui/showcase.json.

    Approved entries come from gallery_store (written on Review → Approve).
    Operator-hidden curated ids (gallery_hidden.json) are filtered out.
    Fail-open: missing files still list if STL exists; skip only if both render and stl missing
    for curated items that required render.
    """
    out = []
    seen = set()
    hidden = set()
    try:
        import gallery_store as _gs
        hidden = set(_gs.load_hidden_ids())
    except Exception:
        hidden = set()

    def _add(item: dict, *, require_render: bool = False):
        if not isinstance(item, dict):
            return
        iid = item.get("id") or item.get("run_key") or item.get("title")
        if iid and str(iid) in hidden:
            return
        if iid and iid in seen:
            return
        ren = item.get("render") or ""
        stl = item.get("stl") or ""
        if require_render and ren and not (ROOT / ren).is_file():
            # curated demos need their poster; skip broken
            return
        if ren and not (ROOT / ren).is_file():
            item = dict(item)
            item["render"] = ""
        if stl and not (ROOT / stl).is_file():
            item = dict(item)
            item["stl"] = ""
        # skip empty shells
        if not (item.get("stl") or item.get("render") or item.get("step")):
            return
        if iid:
            seen.add(iid)
        out.append(item)

    # 1) Human-approved product PASS
    try:
        import gallery_store as _gs
        for item in _gs.load_user_gallery():
            _add(item, require_render=False)
    except Exception as e:
        print(f"[ui] gallery_user load failed: {e}", flush=True)

    # 2) Curated showcase
    try:
        if SHOWCASE_PATH.is_file():
            data = json.loads(SHOWCASE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for item in data:
                    _add(item, require_render=True)
    except Exception as e:
        print(f"[ui] showcase load failed: {e}", flush=True)
    return out


def _asset_url(rel: str) -> str:
    return "/asset?path=" + urllib.parse.quote(str(rel or "").lstrip("/"))


def _dl_url(rel: str) -> str:
    return "/download?path=" + urllib.parse.quote(str(rel or "").lstrip("/"))


def _img_url(rel: str) -> str:
    return "/render?path=" + urllib.parse.quote(str(rel or "").lstrip("/"))


def _resolve_repo_file(path_str: str):
    """Resolve an export/render path string to an absolute file Path under ROOT, or None.

    Handles absolute paths, repo-relative paths (exports/...), and bare filenames under exports/.
    Never invents a wrong folder-stripped path for URL building.
    """
    s = str(path_str or "").strip()
    if not s:
        return None
    root = ROOT.resolve()
    candidates = []
    p = Path(s)
    if p.is_absolute():
        candidates.append(p)
    else:
        rel = s.lstrip("/")
        candidates.append(root / rel)
        candidates.append(Path.cwd() / rel)
        # bare filename → only match under exports/ if unique-ish
        if "/" not in rel and "\\" not in rel:
            candidates.append(EXPORTS / rel)
    for c in candidates:
        try:
            rp = c.resolve()
        except Exception:
            continue
        if not rp.is_file():
            continue
        try:
            rp.relative_to(root)
        except ValueError:
            continue
        return rp
    return None


def _rel_under_root(path: Path) -> str:
    """POSIX path relative to repo root for /asset and /download."""
    try:
        return str(path.resolve().relative_to(ROOT.resolve())).replace("\\", "/")
    except Exception:
        s = str(path).replace("\\", "/")
        if "exports/" in s:
            return s[s.index("exports/"):]
        if "renders/" in s:
            return s[s.index("renders/"):]
        return Path(s).name


def _nav(mode: str = "product") -> str:
    """Dual chrome: product (users/investors) vs lab (technical presentation)."""
    mode = "lab" if mode == "lab" else "product"
    brand_href = "/" if mode == "product" else "/lab"
    brand = ('<a class="nav-brand" href="' + brand_href + '">'
             '<span class="nav-logo">TS</span>'
             '<span class="nav-title">TrueSolids'
             f'<span>{"engineering lab" if mode == "lab" else "text → verified CAD"}</span>'
             '</span></a>')
    # Session-aware auth chrome (TLS set by do_GET/do_POST)
    user = getattr(_TLS, "user", None) or {}
    # Real login: auth flag from session, or OAuth/guest session with a concrete username
    uname_raw = str(user.get("username") or "").strip()
    logged_in = bool(user.get("auth")) or (
        bool(uname_raw) and uname_raw not in ("default", "you", "anonymous")
        and (user.get("id") is not None or "@" in uname_raw)
    )
    auth_bit = ""
    if _auth_on():
        if logged_in:
            auth_bit = '<a class="btn" href="/logout">Log out</a>'
        else:
            auth_bit = '<a class="btn" href="/login">Log in</a>'

    if mode == "product":
        # Journey landing: Logo · Log out if session, else Log in; Console when logged in
        brand = ('<a class="nav-brand" href="/">'
                 '<span class="nav-logo">TS</span>'
                 '<span class="nav-title">TrueSolids</span></a>')
        if logged_in:
            uname = html.escape(uname_raw or "you")
            links = [
                f'<span class="note" style="margin-right:8px">Signed in as <b>{uname}</b></span>',
                '<a class="btn" href="/home">Console</a>',
                '<a class="btn btn-primary" href="/logout">Log out</a>',
            ]
        elif _auth_on():
            links = [
                '<a class="btn btn-primary" href="/login">Log in</a>',
            ]
        else:
            # Auth off: console without fake login
            links = [
                '<a class="btn btn-primary" href="/home">Open console</a>',
            ]
        return ('<div class="nav nav-product"><div class="nav-inner">' + brand
                + '<span class="spacer"></span>'
                + '<div class="nav-links">' + "".join(links) + '</div>'
                + '</div></div>')

    st = _temporal_status()
    ui_url = st.get("web_ui_url") or _temporal_ui_url()
    primary = [
        ("/studio", "Studio"),
        ("/board", "Live"),
        ("/review", "Review"),
        ("/runs", "History"),
        ("/temporal", "Durability"),
        ("/memory", "Knowledge Graph"),
        ("/primitives", "Primitives"),
        ("/skills", "Skills"),
    ]
    links = [f'<a class="btn" href="{html.escape(h)}">{html.escape(lab)}</a>'
             for h, lab in primary]
    more_items = [
        ("/status", "Focused live"),
        ("/gallery", "Gallery"),
        ("/analytics", "Analytics"),
        ("/", "Product home"),
    ]
    if st.get("web_ui_reachable"):
        more_items.append((ui_url, "Temporal Web UI ↗"))
    more_links = "".join(
        f'<a class="more-item" href="{html.escape(h)}"'
        f'{" target=_blank rel=noopener" if h.startswith("http") else ""}>'
        f'{html.escape(lab)}</a>'
        for h, lab in more_items
    )
    more = (f'<div class="nav-more">'
            f'<button type="button" class="btn secondary more-toggle" aria-expanded="false">More ▾</button>'
            f'<div class="more-panel" hidden>{more_links}</div></div>')

    health = st.get("health") or "off"
    if health == "healthy":
        badge = (f'<span class="badge on">Temporal: healthy</span>'
                 f'{_info("gRPC + Web UI + worker up. Prefer direct mode for demos.")}')
    elif health == "partial":
        reason = []
        if st.get("dual_listeners"):
            reason.append("dual Temporal on port")
        elif st.get("foreign_grpc"):
            reason.append("foreign Temporal")
        if not st.get("worker_alive"):
            reason.append("worker stopped")
        tip = "; ".join(reason) or "partial"
        badge = (f'<span class="badge warn">Temporal: partial</span>'
                 f'{_info(tip + ". Prefer direct mode, or Temporal → Start.")}')
    else:
        badge = ('<span class="badge off">Temporal: off</span>'
                 + _info("Normal demos use direct mode (no Temporal needed)."))

    return ('<div class="nav"><div class="nav-inner">' + brand
            + '<div class="nav-links">' + "".join(links) + more
            + '<a class="btn btn-ghost" href="/">Exit Lab</a></div>'
            + '<span class="spacer"></span>' + auth_bit + badge + '</div></div>')


def _stage_strip(active: str = "intent", export_done: bool = False, review_done: bool = False) -> str:
    """Visual product story: intent → durable stages → human PASS.
    export_done/review_done force those stages green (e.g. after artifacts exist / human Approve)."""
    stages = [
        ("intent", "Intent"),
        ("clarify", "Clarify"),
        ("rlm", "Plan · RLM"),
        ("gate", "Host gate"),
        ("export", "Export"),
        ("review", "Human PASS"),
    ]
    order = [s[0] for s in stages]
    ai = order.index(active) if active in order else 0
    bits = []
    for i, (key, label) in enumerate(stages):
        cls = "stage"
        if i < ai:
            cls += " done"
        elif i == ai:
            cls += " active"
        if key == "export" and export_done:
            cls = "stage done"
        if key == "review" and review_done:
            cls = "stage done"
        bits.append(f'<div class="{cls}" data-stage="{key}"><span class="stage-dot"></span>'
                    f'<span class="stage-label">{html.escape(label)}</span></div>')
        if i < len(stages) - 1:
            bits.append('<div class="stage-connector" aria-hidden="true"></div>')
    return f'<div class="stage-strip" role="list">{"".join(bits)}</div>'


def _view_file_modal_html() -> str:
    """Shared code/JSON popup modal + delegated click handler for every `.cns-view-file` button.

    A button opts in with `data-file-url` (fetched on click) and optional `data-file-name`
    (title + used to detect .json vs code). Injected into BOTH shells so the popup works on
    every page (result, review, gallery, run detail, …). Fail-open: any error shows a message
    inside the modal and never breaks the page.
    """
    return """
<div id="cns-file-modal" class="cns-file-modal" hidden aria-hidden="true">
  <div class="cns-file-backdrop" data-close="1"></div>
  <div class="cns-file-box" role="dialog" aria-modal="true">
    <div class="cns-file-head">
      <span class="cns-file-name" id="cns-file-name">file</span>
      <button type="button" class="cns-file-close" id="cns-file-close" aria-label="Close">&#10005;</button>
    </div>
    <div class="cns-file-body"><pre id="cns-file-pre"><code id="cns-file-code"></code></pre></div>
  </div>
</div>
<style>
.cns-file-modal{position:fixed;inset:0;z-index:9999;display:flex;align-items:center;justify-content:center}
.cns-file-modal[hidden]{display:none}
.cns-file-backdrop{position:absolute;inset:0;background:rgba(3,6,12,.72);backdrop-filter:blur(2px)}
.cns-file-box{position:relative;width:70vw;max-width:1100px;height:80vh;max-height:88vh;display:flex;
  flex-direction:column;background:#0d1117;border:1px solid #30363d;border-radius:14px;
  box-shadow:0 24px 80px rgba(0,0,0,.6);overflow:hidden}
.cns-file-head{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:12px 16px;border-bottom:1px solid #21262d;background:#111722}
.cns-file-name{font-family:'JetBrains Mono',monospace;font-size:13px;color:#e6edf3;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cns-file-close{background:transparent;border:0;color:#8b949e;font-size:18px;cursor:pointer;
  line-height:1;padding:4px 8px;border-radius:6px}
.cns-file-close:hover{color:#fff;background:#21262d}
.cns-file-body{flex:1;overflow:auto;padding:0}
.cns-file-body pre{margin:0;padding:18px 20px;font-family:'JetBrains Mono',monospace;font-size:12.5px;
  line-height:1.6;color:#c9d1d9;white-space:pre;tab-size:2}
.cns-file-body .tok-key{color:#7ee787}.cns-file-body .tok-str{color:#a5d6ff}
.cns-file-body .tok-num{color:#f0883e}.cns-file-body .tok-bool{color:#d2a8ff}
</style>
<script>
(function(){
  if (window.__cnsFileModalInit) return; window.__cnsFileModalInit = true;
  function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
  function highlightJson(txt){
    try{ txt = JSON.stringify(JSON.parse(txt), null, 2); }catch(e){}
    var safe = esc(txt);
    // strings (incl. keys), then numbers/booleans/null
    safe = safe.replace(/&quot;(\\\\.|[^&]|&(?!quot;))*?&quot;(\\s*:)?/g, function(m, _g, colon){
      return '<span class="'+(m.trim().endsWith(':')? 'tok-key':'tok-str')+'">'+m+'</span>';
    });
    safe = safe.replace(/\\b(-?\\d+(?:\\.\\d+)?(?:[eE][+-]?\\d+)?)\\b/g,'<span class="tok-num">$1</span>');
    safe = safe.replace(/\\b(true|false|null)\\b/g,'<span class="tok-bool">$1</span>');
    return safe;
  }
  var modal = document.getElementById('cns-file-modal');
  var codeEl = document.getElementById('cns-file-code');
  var nameEl = document.getElementById('cns-file-name');
  function open(){ if(!modal) return; modal.hidden=false; modal.setAttribute('aria-hidden','false'); }
  function close(){ if(!modal) return; modal.hidden=true; modal.setAttribute('aria-hidden','true'); }
  async function show(url, name){
    if(!modal||!codeEl) return;
    nameEl.textContent = name || url || 'file';
    codeEl.innerHTML = 'Loading…'; open();
    try{
      var r = await fetch(url);
      var txt = await r.text();
      var isJson = /\\.json(\\?|$)/i.test(url) || /\\.json$/i.test(name||'') ||
                   (txt.trim().startsWith('{')||txt.trim().startsWith('['));
      codeEl.innerHTML = isJson ? highlightJson(txt) : esc(txt);
    }catch(e){ codeEl.textContent = 'Failed to load: '+e; }
  }
  var closeBtn = document.getElementById('cns-file-close');
  if(closeBtn) closeBtn.addEventListener('click', close);
  document.addEventListener('keydown', function(ev){ if(ev.key==='Escape') close(); });
  window.cnsShowFile = show;
  // console.js already provides a [data-file-url] preview modal on the app shell (.cns-shell).
  // Only bind our delegated click handler on non-console pages to avoid a double popup.
  if(document.querySelector('.cns-shell')) return;
  document.addEventListener('click', function(ev){
    var btn = ev.target.closest && ev.target.closest('.cns-view-file');
    if(btn){ ev.preventDefault();
      show(btn.getAttribute('data-file-url'), btn.getAttribute('data-file-name')); return; }
    if(ev.target.closest && ev.target.closest('[data-close]')) { close(); }
  });
})();
</script>
"""


def _page(body: str, *, wide: bool = False, full: bool = False, title: str = "TrueSolids",
          mode: str = "product", viewer: bool = False) -> bytes:
    if full:
        shell = "shell full"
    elif wide:
        shell = "shell wide"
    else:
        shell = "shell"
    body_cls = "app-body mode-lab" if mode == "lab" else "app-body"
    # viewer.js before forgecad.js so Stage is defined when gallery/history mounts
    viewer_js = ('<script defer src="/static/viewer.js"></script>' + '<script defer src="/static/journey.js"></script>') if viewer else ""
    footer_lab = ('<a href="/board">Live</a> · <a href="/review">Review</a> · '
                  '<a href="/temporal">Temporal</a> · <a href="/">Product</a>')
    footer_prod = ('<a href="/login">Log in</a> · <a href="/lab">Engineering Lab</a>')
    return (f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Syne:wght@500;600;700;800&family=Geist:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<link rel="stylesheet" href="/static/forgecad.css">
{viewer_js}
<script defer src="/static/forgecad.js"></script>
</head>
<body class="{body_cls}">
{_nav(mode)}
<main class="{shell}">{body}</main>
<footer class="app-footer">
  <span>TrueSolids · RLM proposes · host grades · Geometry OK ≠ product PASS</span>
  <span class="footer-links">
    {footer_lab if mode == "lab" else footer_prod}
  </span>
</footer>
{_view_file_modal_html()}
</body></html>""").encode("utf-8")


def _console_shell(body: str, *, active: str = "", title: str = "TrueSolids",
                   wide: bool = False, viewer: bool = False,
                   extra_js: str = "") -> bytes:
    """TrueSolids operator console: nav sidebar · search · active chip · content.
    Design tokens aligned with landing (copper / teal / graphite)."""
    user = getattr(_TLS, "user", None) or {}
    uname = user.get("username") or "you"
    initial = (str(uname)[:1] or "u").upper()
    # viewer.js before forgecad.js so ForgeCADStage exists on DOMContentLoaded
    viewer_js = '<script defer src="/static/viewer.js"></script>' if viewer else ""
    build = os.environ.get("FORGECAD_BUILD") or os.environ.get("TRUESOLIDS_BUILD") or "local"
    try:
        cap = REGISTRY.max_concurrent() if REGISTRY else 4
    except Exception:
        cap = 4

    def nav_item(href, key, label, icon):
        cls = "cns-nav-item" + (" is-active" if active == key else "")
        return (f'<a class="{cls}" href="{href}"><span class="cns-nav-ico">{icon}</span>'
                f'<span class="cns-nav-lab">{label}</span></a>')

    sidebar = (
        '<aside class="cns-side">'
        '<a class="cns-brand" href="/" title="Product home"><span class="cns-logo">TS</span>'
        '<span class="cns-brand-txt"><span class="cns-brand-t">TrueSolids</span>'
        '<span class="cns-brand-sub">operator console</span></span></a>'
        '<nav class="cns-nav" aria-label="Primary">'
        + nav_item("/home", "home", "Dashboard", "&#9638;")
        + nav_item("/studio", "new", "Start", "&#10022;")
        + nav_item("/board", "board", "Live board", "&#8776;")
        + nav_item("/review", "review", "Review", "&#10003;")
        + nav_item("/gallery", "gallery", "Gallery", "&#9635;")
        + nav_item("/memory", "memory", "Knowledge Graph", "&#9672;")
        + nav_item("/primitives", "primitives", "Primitives", "&#9632;")
        + nav_item("/skills", "skills", "Skills", "&#9881;")
        + nav_item("/runs", "runs", "History", "&#128340;")
        + nav_item("/temporal", "temporal", "Durability", "&#9203;")
        + '</nav>'
        f'<div class="cns-side-foot"><span class="cns-dot"></span> host ready'
        f'<span class="cns-build">build {html.escape(build)}</span></div>'
        '</aside>'
    )
    topbar = (
        '<header class="cns-top">'
        '<div class="cns-search"><span class="cns-search-ico">&#9906;</span>'
        '<input type="search" id="cns-search" placeholder="Search runs…" autocomplete="off">'
        '<kbd class="cns-kbd">&#8984;K</kbd>'
        '<div class="cns-search-menu" id="cns-search-menu" hidden></div></div>'
        '<span class="spacer"></span>'
        f'<span class="cns-active-chip" id="cns-active-chip" data-cap="{cap}">'
        f'<span class="cns-active-dot"></span> 0 / {cap} active</span>'
        f'<span class="cns-user"><span class="cns-avatar">{html.escape(initial)}</span>'
        f'<span class="cns-uname">Signed in as <b>{html.escape(str(uname))}</b></span></span>'
        '<a class="cns-logout" href="/logout">Log out</a>'
        '</header>'
    )
    main_cls = "cns-main wide" if wide else "cns-main"
    # Live board: pin main to viewport so Activity scrolls inside its panel only
    if active == "board":
        main_cls += " board-main"
    body_cls = "app-body cns-body"
    if active == "board":
        body_cls += " cns-body-board"
    return (f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Syne:wght@500;600;700;800&family=Geist:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<link rel="stylesheet" href="/static/forgecad.css">
{viewer_js}
<script defer src="/static/forgecad.js"></script>
<script defer src="/static/console.js"></script>
{extra_js}
</head>
<body class="{body_cls}">
<div class="cns-shell">
{sidebar}
<div class="cns-col">
{topbar}
<main class="{main_cls}" data-active="{html.escape(active)}">{body}</main>
</div>
</div>
{_view_file_modal_html()}
</body></html>""").encode("utf-8")


def _history_href_for_run_id(run_id: str) -> str:
    """Same destination History rows use for a run id.

    forgecad* / ui-forgecad* → result theater `/run?run=…`
    else (trace-store / ui-*) → full history detail `/run_detail?run_id=…`
    """
    rid = (run_id or "").strip()
    if not rid:
        return ""
    q = urllib.parse.quote(rid)
    if rid.startswith("forgecad") or rid.startswith("ui-forgecad"):
        return f"/run?run={q}"
    return f"/run_detail?run_id={q}"


def _gallery_item_run_id(it: dict) -> str:
    """Best-effort run id for a gallery/showcase card (explicit keys or export folder)."""
    if not isinstance(it, dict):
        return ""
    for k in ("run_key", "run_id", "workflow_id"):
        v = str(it.get(k) or "").strip()
        if v:
            return v
    for path_key in ("stl", "step", "cq", "handoff", "render"):
        p = str(it.get(path_key) or "").replace("\\", "/")
        if not p.startswith("exports/"):
            continue
        if "/demo/" in p or p.startswith("exports/demo/"):
            continue
        parts = [x for x in p.split("/") if x]
        # exports/<folder>/file.ext
        if len(parts) >= 2 and parts[0] == "exports" and parts[1]:
            return parts[1]
    return ""


def _run_table_html(rows: list, *, include_when: bool = False) -> str:
    """Shared Design · Verdict · Tokens · Cost · Duration [· When] table."""
    import user_dashboard as ud
    if not rows:
        return '<p class="note">No runs yet — finish a design to see it here.</p>'
    head = "<tr><th>Design</th><th>Verdict</th><th>Tokens</th><th>Cost</th><th>Duration</th>"
    if include_when:
        head += "<th>When</th>"
    head += "</tr>"
    body = ""
    for r in rows:
        raw_id = str(r.get("run_id") or "")
        rid = html.escape(raw_id)
        design = html.escape(str(r.get("design") or r.get("title") or r.get("prompt") or rid)[:56])
        verdict = str(r.get("verdict") or r.get("final_verdict") or "—")
        pill = ud.verdict_pill_class(verdict)
        toks = r.get("tokens")
        if toks is None:
            toks = int(r.get("prompt_tokens") or 0) + int(r.get("completion_tokens") or 0)
        href = _history_href_for_run_id(raw_id) or f"/run_detail?run_id={urllib.parse.quote(raw_id)}"
        body += (
            f'<tr><td><a href="{html.escape(href)}">{design}</a></td>'
            f'<td><span class="op-pill {pill}">{html.escape(verdict)}</span></td>'
            f'<td class="mono">{html.escape(ud.fmt_tokens(toks))}</td>'
            f'<td class="mono">{html.escape(ud.fmt_cost(r.get("est_cost")))}</td>'
            f'<td class="mono">{html.escape(ud.fmt_duration(r.get("duration_s")))}</td>'
        )
        if include_when:
            body += f'<td class="note mono">{html.escape(ud.fmt_when(r.get("started_at")))}</td>'
        body += "</tr>"
    return f'<div class="tablewrap op-table"><table>{head}{body}</table></div>'


def _dashboard_body(summary: dict) -> str:
    """Operator dashboard: real KPIs, charts, active, top-3 recent (schema = History)."""
    import user_dashboard as ud
    s = summary or {}
    n = int(s.get("n_runs") or 0)
    passed = int(s.get("geometry_pass") or 0)
    rate = f"{round(100 * passed / n)}%" if n else "—"
    pin = int(s.get("prompt_tokens") or 0)
    pout = int(s.get("completion_tokens") or 0)
    total_tok = pin + pout
    cost = s.get("est_cost") or 0
    avg_dur = s.get("avg_duration_s")
    avg_tok = s.get("avg_tokens_per_run")
    avg_cost = s.get("avg_cost_per_run")
    series = s.get("series") or []
    scope = s.get("scope") or "user"
    scope_short = "Platform" if scope == "platform" else "Yours"
    # Only show a scope note when falling back with empty user attribution (not a permanent essay)
    scope_toolbar = ""
    if scope == "platform" and n:
        # silent: KPI sub already says Platform
        scope_toolbar = ""
    elif not n:
        scope_toolbar = "No runs yet"

    def kpi(v, label, sub="", accent=""):
        sub_h = f'<div class="op-kpi-sub">{html.escape(sub)}</div>' if sub else ""
        return (f'<div class="op-kpi {accent}" title="{html.escape(str(v))}">'
                f'<div class="op-kpi-v">{html.escape(str(v))}</div>'
                f'<div class="op-kpi-l">{html.escape(label)}</div>{sub_h}</div>')

    cards = "".join([
        kpi(f"{n:,}", "Designs run", scope_short),
        kpi(f"{passed:,}", "Builds passed", f"{rate} pass", "ok"),
        kpi(ud.fmt_tokens(total_tok), "Total tokens",
            f"{ud.fmt_tokens(pin)} in · {ud.fmt_tokens(pout)} out"),
        kpi(ud.fmt_cost(cost) if n else "$0", "Est. cost", accent="accent"),
        kpi(ud.fmt_duration(avg_dur), "Avg time", "per run"),
    ])

    series_js = json.dumps(series, default=str)
    charts = f"""
<div class="op-charts" id="dash-charts">
  <div class="op-chart-card">
    <div class="op-chart-head">
      <span class="op-chart-lab">Avg time / run</span>
      <span class="op-chart-val" title="{html.escape(ud.fmt_duration(avg_dur))}">{html.escape(ud.fmt_duration(avg_dur))}</span>
    </div>
    <canvas id="chart-duration" class="op-chart-canvas" height="110" aria-label="Duration chart"></canvas>
  </div>
  <div class="op-chart-card">
    <div class="op-chart-head">
      <span class="op-chart-lab">Avg tokens / run</span>
      <span class="op-chart-val">{html.escape(ud.fmt_tokens(avg_tok))}</span>
    </div>
    <canvas id="chart-tokens" class="op-chart-canvas" height="110" aria-label="Tokens chart"></canvas>
  </div>
  <div class="op-chart-card">
    <div class="op-chart-head">
      <span class="op-chart-lab">Avg cost / run</span>
      <span class="op-chart-val">{html.escape(ud.fmt_cost(avg_cost))}</span>
    </div>
    <canvas id="chart-cost" class="op-chart-canvas" height="110" aria-label="Cost chart"></canvas>
  </div>
</div>
<script type="application/json" id="dash-series-data">{series_js}</script>
<script>window.__FORGECAD_DASH_SERIES__={series_js};window.__TRUESOLIDS_DASH_SERIES__={series_js};</script>
<script defer src="/static/charts.js"></script>
"""

    active_n = len(s.get("active") or [])
    if active_n:
        active_rows = ""
        for r in (s.get("active") or []):
            rid = html.escape(str(r.get("run_id") or ""))
            pin_ = int(r.get("prompt_tokens") or 0)
            pout_ = int(r.get("completion_tokens") or 0)
            pcost_ = r.get("est_cost") or 0
            st = html.escape(str(r.get("status") or "running"))
            active_rows += (
                f'<tr class="dash-active-run" data-run-id="{rid}">'
                f'<td>{html.escape(str(r.get("prompt") or rid)[:64])}</td>'
                f'<td><span class="op-pill live">{st}</span></td>'
                f'<td class="mono"><span data-k="tin">{pin_:,}</span> / '
                f'<span data-k="tout">{pout_:,}</span></td>'
                f'<td class="mono">$<span data-k="cost">{pcost_}</span></td></tr>')
        active_html = (
            '<div class="tablewrap op-table"><table>'
            f'<tr><th>Prompt</th><th>Status</th><th>Tokens</th><th>Cost</th></tr>'
            f'{active_rows}</table></div>')
    else:
        active_html = ('<p class="note">No active runs. '
                       '<a href="/studio">Start a design</a>.</p>')

    preview = s.get("preview_recent") or (s.get("recent") or [])[:3]
    recent_html = _run_table_html(preview, include_when=False)

    refresh_js = """
<script>
(function(){
  function poll(){
    document.querySelectorAll('.dash-active-run[data-run-id]').forEach(function(el){
      var rid = el.getAttribute('data-run-id'); if(!rid) return;
      fetch('/api/status?run='+encodeURIComponent(rid),{cache:'no-store'})
        .then(function(r){return r.json();})
        .then(function(d){
          var u = (d && d.run && d.run.usage) || {};
          function set(k,v){ var n=el.querySelector('[data-k="'+k+'"]'); if(n&&v!=null) n.textContent=v; }
          set('tin',(u.prompt_tokens||0).toLocaleString());
          set('tout',(u.completion_tokens||0).toLocaleString());
          set('cost', u.est_cost!=null?u.est_cost:'0');
        }).catch(function(){});
    });
  }
  poll();
  setInterval(poll, 5000);
})();
</script>"""
    toolbar_note = (
        f'<p class="note op-toolbar-note">{html.escape(scope_toolbar)}</p>'
        if scope_toolbar else '<span></span>'
    )
    return (
        f'<div class="op-toolbar">'
        f'{toolbar_note}'
        f'<a class="op-cta" href="/studio">+ Start design</a></div>'
        + f'<div class="op-kpis">{cards}</div>'
        + charts
        + f'<div class="op-card"><div class="op-card-h">'
          f'<h2>Active now · {active_n}</h2>'
          f'<a class="op-link" href="/board">Live board →</a></div>{active_html}</div>'
        + f'<div class="op-card"><div class="op-card-h">'
          f'<h2>Recent runs</h2>'
          f'<a class="op-link" href="/runs">Full history →</a></div>'
          f'{recent_html}</div>'
        + refresh_js
    )


def _showcase_cards_html(items: list = None, *, limit: int = None) -> str:
    """Gallery cards: interactive 3D + Solid/Wireframe/X-ray + downloads + remove control."""
    items = items if items is not None else _load_showcase()
    if limit:
        items = items[:limit]
    cards = []
    for it in items:
        tags = it.get("tags") or []
        tag_html = "".join(
            f'<span class="tag">{html.escape(str(t).upper())}</span>' for t in tags
        )
        stl = it.get("stl") or ""
        step = it.get("step") or ""
        cq = it.get("cq") or ""
        handoff = it.get("handoff") or ""
        stl_url = _asset_url(stl) if stl else ""
        raw_title = it.get("title") or "Design"
        title = html.escape(raw_title)
        blurb = html.escape(it.get("blurb") or "")
        gid = str(it.get("id") or it.get("run_key") or raw_title or "").strip()
        gid_esc = html.escape(gid)
        title_attr = html.escape(raw_title, quote=True)
        src = str(it.get("source") or "")
        removable = "1" if gid else "0"
        # Same destination as History for this run
        hist_run = _gallery_item_run_id(it)
        hist_href = _history_href_for_run_id(hist_run) if hist_run else ""
        hist_href_esc = html.escape(hist_href) if hist_href else ""

        def _dl(label, path):
            if not path:
                return ""
            return (
                f'<a class="gallery-act" href="{html.escape(_dl_url(path))}" '
                f'download>{html.escape(label)}</a>'
            )

        def _view(label, path, name):
            if not path:
                return ""
            return (
                f'<button type="button" class="gallery-act cns-view-file" '
                f'data-file-url="{html.escape(_dl_url(path))}" '
                f'data-file-name="{html.escape(name)}">{html.escape(label)}</button>'
            )

        open_run = ""
        if hist_href:
            open_run = (
                f'<a class="gallery-act gallery-open-run" href="{hist_href_esc}">'
                f'Open run →</a>'
            )
        actions = "".join([
            _dl("STL", stl),
            _dl("STEP", step),
            _dl("CadQuery", cq),
            _dl("Handoff JSON", handoff),
            _view("View CadQuery", cq, f"{it.get('title') or 'design'}.cq.py"),
            _view("View JSON", handoff, f"{it.get('title') or 'design'}.handoff.json"),
            open_run,
        ]) or '<span class="note">No exports</span>'

        if stl_url:
            viewer = f"""
<div class="gallery-viewer">
  <div class="gallery-toolbar" role="toolbar" aria-label="View mode">
    <button type="button" class="gallery-mode active" data-mode="solid">Solid</button>
    <button type="button" class="gallery-mode" data-mode="wireframe">Wireframe</button>
    <button type="button" class="gallery-mode" data-mode="xray">X-ray</button>
  </div>
  <div class="gallery-stage stl-viewer-host" data-stl="{html.escape(stl_url)}"
       data-title="{title}">
    <div class="stl-viewer-loading">Loading 3D…</div>
  </div>
</div>"""
        else:
            viewer = (
                '<div class="gallery-stage-empty note">No STL model available for this design.</div>'
            )

        remove_btn = ""
        if removable == "1":
            remove_btn = (
                f'<button type="button" class="gallery-remove" '
                f'data-gallery-id="{gid_esc}" data-gallery-title="{title_attr}" '
                f'title="Remove from Gallery" aria-label="Remove {title} from Gallery">×</button>'
            )
        badge = ""
        if src == "human_approve" or str(gid).startswith("approved-"):
            badge = '<span class="gallery-src-badge">Approved</span> '

        if hist_href:
            title_html = (
                f'{badge}<a class="gallery-card-link" href="{hist_href_esc}">'
                f'{title}</a>'
            )
            data_hist = f' data-history-href="{hist_href_esc}" data-run-id="{html.escape(hist_run)}"'
            body_cls = "sc-body sc-body-clickable"
        else:
            title_html = f"{badge}{title}"
            data_hist = ""
            body_cls = "sc-body"

        cards.append(
            f'<article class="gallery-card" data-tags="{html.escape(",".join(tags))}" '
            f'data-gallery-id="{gid_esc}"{data_hist}>'
            f"{remove_btn}"
            f"{viewer}"
            f'<div class="{body_cls}">'
            f"<h3>{title_html}</h3>"
            f"<p>{blurb}</p>"
            f'<div class="tag-row">{tag_html}</div>'
            f'<div class="gallery-actions">{actions}</div>'
            f"</div></article>"
        )
    return "".join(cards) if cards else '<p class="note">No showcase assets found.</p>'


def _enrich_journey_episode(ep: dict) -> dict:
    """Attach real host handoff evidence to an episode (fail-open, never raises).

    Reads the episode's *.handoff.json (explicit `handoff` field, else derived from the STL path)
    and surfaces the host-measured bounding box, the feature names, and a short token prefix. The
    Plan stream and Ship panel then show honest, host-derived numbers instead of static text.
    """
    try:
        rel = ep.get("handoff")
        if not rel:
            stl = ep.get("stl") or ""
            if stl.endswith(".stl"):
                rel = stl[:-4] + ".handoff.json"
        if not rel:
            return ep
        p = Path(rel)
        if not p.is_absolute():
            p = ROOT / rel
        if not p.is_file():
            return ep
        data = json.loads(p.read_text(encoding="utf-8"))
        bb = data.get("measured_bbox") or {}
        w, l, h = bb.get("width"), bb.get("length"), bb.get("height")
        bbox_str = None
        if all(isinstance(v, (int, float)) for v in (w, l, h)):
            bbox_str = f"{round(w)} \u00d7 {round(l)} \u00d7 {round(h)} mm"
        feats = [f.get("name") for f in (data.get("features") or []) if f.get("name")]
        token = data.get("verification_token") or ""
        token_prefix = token[:10] if token else ""

        # Rebuild plan_lines with the measured bbox line (replace any existing bbox: line).
        lines = list(ep.get("plan_lines") or [])
        if bbox_str:
            replaced = False
            for i, ln in enumerate(lines):
                if isinstance(ln, str) and ln.strip().lower().startswith("bbox:"):
                    lines[i] = f"measured_bbox: {bbox_str}"
                    replaced = True
                    break
            if not replaced:
                # insert before the status line if present, else append
                idx = next((i for i, ln in enumerate(lines)
                            if isinstance(ln, str) and ln.strip().lower().startswith("status:")), len(lines))
                lines.insert(idx, f"measured_bbox: {bbox_str}")

        ep = dict(ep)
        ep["plan_lines"] = lines
        ep["evidence"] = {
            "bbox": bbox_str or "",
            "features": feats,
            "token": token_prefix,
        }
    except Exception as e:  # fail-open: a bad/missing handoff must never break the page
        print(f"[ui] journey episode enrich failed for {ep.get('id')}: {e}", flush=True)
    return ep


def _home() -> bytes:
    """Journey v10 scroll-story: Write → Plan → Build → Verify → Handoff.

    The real solid is hidden until the Handoff reveal (wireframe → solid, like the real
    post-generation reveal). Each step surfaces a genuine differentiator; no download buttons.
    """
    ep_path = UI_DIR / "journey_episodes.json"
    episodes = []
    try:
        if ep_path.is_file():
            episodes = json.loads(ep_path.read_text(encoding="utf-8"))
    except Exception:
        episodes = []
    episodes = [_enrich_journey_episode(ep) for ep in episodes]
    ep_json_raw = json.dumps(episodes)
    first_label = episodes[0].get("id") if episodes else "impeller"

    rail_items = [
        ("write", "01", "Write"),
        ("plan", "02", "Plan"),
        ("build", "03", "Build"),
        ("verify", "04", "Verify"),
        ("handoff", "05", "Handoff"),
    ]
    rail = "".join(
        f'<button type="button" class="jv-rail-item" data-step-nav="{cid}">'
        f'<span class="jv-rail-num">{num}</span><span class="jv-rail-lab">{title}</span></button>'
        for cid, num, title in rail_items
    )

    composer_html = (
        '<div id="jv-composer" class="nano-composer">'
        '<div class="nano-composer-glow"></div>'
        '<label class="nano-label">Describe a part — add a reference image if you have one</label>'
        '<textarea id="jv-input" class="nano-input" rows="3" placeholder="I need…" autocomplete="off"></textarea>'
        '<span id="jv-image-chip" class="jv-image-chip"></span>'
        '<div class="nano-bar">'
        '<button type="button" id="jv-attach" class="jv-attach" aria-label="Attach reference image">'
        '<span class="jv-attach-icon">&#128206;</span></button>'
        '<input type="file" id="jv-image" accept="image/*" hidden>'
        '<span class="nano-hint">It sends itself…</span>'
        '<button type="button" id="jv-enter" class="nano-enter" aria-label="Send">Enter <span>↵</span></button>'
        '</div></div>'
        '<div id="jv-chip" class="write-chip"></div>'
    )
    plan_html = (
        '<div class="jv-plan-panel">'
        '<div class="jv-plan-head">GeometryPlan <span class="jv-plan-live">live</span></div>'
        '<div id="jv-plan-stream" class="jv-plan-stream" aria-live="polite"></div>'
        '</div>'
    )
    build_html = (
        '<div id="jv-build-chamber" class="jv-build-chamber" aria-hidden="true">'
        '<div class="jv-chamber-core"></div>'
        '<div class="jv-chamber-scan"></div>'
        '<div class="jv-chamber-label">host kernel · building</div>'
        '<div class="jv-chamber-lock">SEALED</div>'
        '</div>'
    )
    verify_html = (
        '<ul id="jv-seals" class="jv-seals"></ul>'
        '<div id="jv-token" class="jv-token"><span class="jv-token-dot"></span>'
        ' Geometry OK · proof token minted</div>'
    )
    handoff_html = (
        '<div id="jv-artifact" class="jv-artifact">'
        '<div class="jv-artifact-tabs">'
        '<button type="button" data-facet="model" class="is-active">3D</button>'
        '<button type="button" data-facet="render">Render</button>'
        '<button type="button" data-facet="code">Code</button>'
        '</div>'
        '<div class="jv-artifact-body">'
        '<div class="jv-artifact-panel is-active" data-panel="model">'
        '<div id="jv-art-stage" class="jv-art-stage stl-viewer-host"></div>'
        '<div id="jv-wire-toggle" class="jv-wire-toggle">'
        '<button type="button" data-wire="wire">Wireframe</button>'
        '<button type="button" data-wire="solid" class="is-active">Solid</button>'
        '</div></div>'
        '<div class="jv-artifact-panel" data-panel="render"><img id="jv-art-img" alt="Host render"></div>'
        '<div class="jv-artifact-panel" data-panel="code"><pre id="jv-art-code" class="jv-art-code"></pre></div>'
        '</div>'
        '<p id="jv-art-evidence" class="jv-art-evidence"></p>'
        '<p class="jv-art-release">Geometry OK · <b>you</b> release the product.</p>'
        '</div>'
    )

    steps = [
        ("write", "01", "Write", "Say it in a sentence.",
         "Plain words plus an optional reference image — no CAD seat, no toolbars, no learning curve.",
         composer_html),
        ("plan", "02", "Plan", "It drafts a plan — it can’t trust itself.",
         "An AI reasoner proposes a structured GeometryPlan, then hands it to the host to judge. "
         "The proposer never grades its own geometry.",
         plan_html),
        ("build", "03", "Build", "The host builds it — sealed.",
         "A deterministic kernel (CadQuery · OCP) forges the solid in a sealed chamber. "
         "Repeatable geometry, never a lucky render.",
         build_html),
        ("verify", "04", "Verify", "Proven, or it fails loudly.",
         "Watertight · one body · clean mates · right size — one fixed battery on every solid, "
         "then an unforgeable proof token. No token, no pass.",
         verify_html),
        ("handoff", "05", "Handoff", "Manufacturing-ready. Revealed.",
         "Take the proven solid as STL, STEP and CadQuery — real files to make it real. "
         "A human gives the final release.",
         handoff_html),
    ]

    sections = []
    for cid, num, title, lead, why, out in steps:
        sections.append(
            f'<section class="jv-step" id="jv-step-{cid}" data-step="{cid}">'
            f'<div class="jv-step-inner">'
            f'<p class="jv-eyebrow">STEP {num} · {title.upper()}</p>'
            f'<h2 class="jv-title">{title}</h2>'
            f'<p class="jv-lead">{lead}</p>'
            f'<p class="jv-why">{why}</p>'
            f'<div class="jv-output">{out}</div>'
            f'</div></section>'
        )
    steps_html = "\n  ".join(sections)

    body = (
        '\n<div id="journey-root" class="journey journey-v10">\n'
        f'  <script type="application/json" id="journey-episodes-data">{ep_json_raw}</script>\n'
        '  <header class="jv-hero">\n'
        '    <span class="jv-hero-swap" id="jv-hero-swap" aria-hidden="true"></span>\n'
        '    <p class="jv-hero-line">Make it solid.</p>\n'
        '    <p class="jv-hero-sub">From one sentence to a host-verified, manufacturable solid.'
        ' Watch a single part built under oath.</p>\n'
        '    <p class="jv-scrollhint" id="jv-scrollhint">Begin</p>\n'
        f'    <p class="jv-episode-tag">this part · <span id="jv-episode-label">{first_label}</span></p>\n'
        '  </header>\n'
        f'  <nav class="jv-rail" aria-label="Journey steps">{rail}</nav>\n'
        f'  {steps_html}\n'
        '  <footer class="jv-close">\n'
        '    <p class="jv-close-line">Language in. A host-verified solid out.</p>\n'
        '    <p class="jv-close-sub">Return to the top to watch another part take shape.</p>\n'
        '  </footer>\n'
        '</div>\n'
    )
    return _page(body, full=True, title="TrueSolids — Make it solid.",
                 mode="product", viewer=True)

def _studio_page() -> bytes:
    """Start a design — operator create surface."""
    body = """

<div class="studio-center">
  <div class="op-card studio-card-op">
    <div class="studio-card-label"><span class="op-pill violet">Prompt</span></div>
    <form method="POST" action="/clarify" enctype="multipart/form-data">
      <textarea id="studio-prompt" name="prompt" rows="5"
        placeholder="e.g. L-bracket 60×40 mm, 4mm thick, two M4 mounting holes 40mm apart"></textarea>
      <div class="studio-examples op-chips">
        <button type="button" data-example="L-bracket 60x40 mm, 4mm thick, two M4 mounting holes 40mm apart">L-bracket 60×40 mm…</button>
        <button type="button" data-example="Circular flange OD 80mm, ID 30mm, 6 bolt holes M5 on 60mm PCD">Circular flange…</button>
        <button type="button" data-example="VESA 75 monitor mount plate, 5mm aluminum">VESA 75 plate…</button>
        <button type="button" data-example="Spur gear 24 teeth, module 1.5, 6mm bore, 8mm thick">Spur gear 24 teeth…</button>
      </div>
      <div class="studio-row studio-actions">
        <label class="op-file">
          <span>Attach reference image (optional)</span>
          <input type="file" name="image" accept="image/*">
        </label>
        <button type="submit" class="op-cta" id="studio-design-btn">Continue →</button>
      </div>
    </form>
  </div>
</div>
<script>
(function(){
  var form = document.querySelector('.studio-card-op form');
  var btn = document.getElementById('studio-design-btn');
  var ta = document.getElementById('studio-prompt');
  document.querySelectorAll('[data-example]').forEach(function(b){
    b.addEventListener('click', function(){ if(ta) ta.value = b.getAttribute('data-example') || ''; });
  });
  if(form && btn){
    form.addEventListener('submit', function(){
      btn.disabled = true;
      btn.classList.add('is-busy');
      btn.textContent = 'Processing\\u2026';
    });
  }
})();
</script>
"""
    return _console_shell(body, active="new", title="TrueSolids — Start")


def _result_page(run_id: str = None) -> bytes:
    """User-facing outcome theater."""
    rid = (run_id or "").strip()
    # Task 7f: light Export + Human PASS green once the run is human-approved (fail-open).
    export_done = review_done = False
    try:
        import review_store
        pkg = review_store.load(rid) if rid else None
        if pkg and (pkg.get("human_status") == "approved"):
            review_done = True
            export_done = True
    except Exception:
        pass
    body = f"""
{_stage_strip("rlm", export_done=export_done, review_done=review_done)}
<div id="result-root" data-run-id="{html.escape(rid)}" data-terminal="0">
  <div class="result-theater">
    <div class="result-main">
      <div class="viewer-toolbar" id="result-toolbar">
        <button type="button" data-mode="solid" class="active">Solid</button>
        <button type="button" data-mode="wireframe">Wireframe</button>
        <button type="button" data-mode="xray">X-ray</button>
        <button type="button" data-axes="1" id="result-axes-btn" title="Show XYZ axes at part origin (after STL loads)">Axes</button>
      </div>
      <div id="result-stl" class="stl-viewer-host" data-mode="solid">
        <div class="stl-viewer-loading">3D appears when STL is ready for <b>this</b> run. Multi-view previews stream below.</div>
      </div>
      <div class="result-dim-chip mono" id="result-dim-chip" hidden title="Measured overall bounding box (mm)"></div>
      <img id="result-preview-img" alt="Latest preview" class="result-preview-img" style="display:none">
      <div class="preview-strip" id="result-strip" data-gallery></div>
    </div>
    <div class="result-side">
      <div class="card result-status-card">
        <h2>Status</h2>
        <div id="result-badge" class="product-badge warn"><span class="pb-dot"></span> Starting…</div>
        <p class="note" id="result-phase">Connecting to run…</p>
        <div class="result-layers" id="result-layers" hidden>
          <div class="result-layer-row"><span class="rl-k">Geometry</span><span class="rl-v" id="rl-geom">—</span></div>
          <div class="result-layer-row"><span class="rl-k">Form</span><span class="rl-v" id="rl-form">—</span></div>
          <div class="result-layer-row"><span class="rl-k">Product</span><span class="rl-v" id="rl-product">Pending human Approve</span></div>
        </div>
        <ul class="result-reasons note" id="result-reasons" hidden></ul>
        <div class="download-row" id="result-downloads"></div>
        <p style="margin-top:18px;display:flex;flex-wrap:wrap;gap:8px">
          <a class="btn" id="result-eng-link" href="/run_detail?run_id={html.escape(rid)}">Full trace &amp; agent steps →</a>
          <a class="btn secondary" id="result-board-link" href="/board?run={html.escape(rid)}">Live board →</a>
          <a class="btn" href="/review">Review queue</a>
        </p>
        <p class="note" style="margin-top:12px"><b>Geometry OK</b> = host verify PASS + token.
        <b>Product PASS</b> always needs human Approve — form/proportions are not auto-released.</p>
      </div>
      <div class="card param-card" id="param-card">
        <div class="param-head">
          <span class="param-title">PARAMETERS <span id="param-count">(0)</span></span>
          <span class="param-verdict" id="param-verdict"></span>
        </div>
        <div class="param-states">
          <div>
            <b>States</b>
            <div class="note" id="param-state-note">Adjust a slider to rebuild the geometry.</div>
          </div>
          <div class="param-state-btns">
            <button type="button" class="btn secondary" id="param-reset">Reset</button>
            <button type="button" class="btn" id="param-save">Save</button>
          </div>
        </div>
        <div id="param-rows" class="param-rows">
          <p class="note" id="param-empty">Loading parameters…</p>
        </div>
        <div class="param-foot">
          <div><b>Export</b><div class="note" id="param-export-note">Rebuild to refresh downloads.</div></div>
          <div class="download-row" id="param-downloads"></div>
        </div>
      </div>
    </div>
  </div>
</div>
"""
    body += r"""
<style>
.result-main .stl-viewer-host{position:relative}
.result-preview-img{display:block;width:100%;max-height:340px;aspect-ratio:4/3;object-fit:contain;
  background:#0a0d12;border-radius:10px;margin-top:16px}
.result-main .preview-strip{margin-top:18px;padding-top:16px;border-top:1px solid #21262d}
.result-main .preview-strip img{max-height:96px;object-fit:contain;border-radius:8px}
.param-card{padding:0;overflow:hidden}
.param-head{display:flex;align-items:center;justify-content:space-between;padding:14px 16px;
  border-bottom:1px solid #21262d;letter-spacing:.06em}
.param-title{font-size:12px;color:#8b949e;font-weight:600}
.param-plan-title{font-size:11px;color:#6e7681;padding:0 16px 8px;font-family:'JetBrains Mono',monospace}
.param-verdict{font-size:12px;font-weight:700}
.param-verdict.ok{color:#3fb950}.param-verdict.fail{color:#f85149}.param-verdict.busy{color:#d29922}
.param-states{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;
  padding:12px 16px;border-bottom:1px solid #21262d;background:#0d1117}
.param-state-btns{display:flex;gap:8px}
.param-rows{padding:8px 16px;max-height:52vh;overflow:auto}
.param-row{padding:12px 0;border-bottom:1px solid #161b22}
.param-row:last-child{border-bottom:0}
.param-row-top{display:flex;align-items:center;justify-content:space-between;gap:10px}
.param-row-lab{font-size:14px;color:#e6edf3;font-weight:600}
.param-row-sub{font-size:11px;color:#6e7681;margin-top:2px}
.param-row-input{display:flex;align-items:center;gap:6px}
.param-row-input button{width:26px;height:26px;border:1px solid #30363d;background:#161b22;
  color:#c9d1d9;border-radius:6px;cursor:pointer;font-size:14px;line-height:1}
.param-row-input input[type=number]{width:74px;background:#0d1117;border:1px solid #30363d;
  color:#e6edf3;border-radius:6px;padding:5px 8px;font-family:'JetBrains Mono',monospace}
.param-row-input .param-unit{font-size:12px;color:#6e7681}
.param-row input[type=range]{width:100%;margin-top:10px;accent-color:#4f8bff}
.param-foot{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:14px 16px;border-top:1px solid #21262d;background:#0d1117}
</style>
<script>
(function(){
  var root = document.getElementById('result-root');
  if(!root) return;
  // URL is source of truth — never load another run's plan
  function resolveRunId(){
    try {
      var q = new URLSearchParams(location.search).get('run');
      if(q && q.trim()) return q.trim();
    } catch(e){}
    return (root.getAttribute('data-run-id') || '').trim();
  }
  var runId = resolveRunId();
  root.setAttribute('data-run-id', runId);
  // Pin links to this run only
  var eng = document.getElementById('result-eng-link');
  if(eng && runId) eng.href = '/run_detail?run_id=' + encodeURIComponent(runId);
  var boardL = document.getElementById('result-board-link');
  if(boardL && runId) boardL.href = '/board?run=' + encodeURIComponent(runId);

  var rowsEl = document.getElementById('param-rows');
  var countEl = document.getElementById('param-count');
  var verdictEl = document.getElementById('param-verdict');
  var stateNote = document.getElementById('param-state-note');
  var dlEl = document.getElementById('param-downloads');
  var exportNote = document.getElementById('param-export-note');
  var previewImg = document.getElementById('result-preview-img');
  var original = {};
  var params = [];
  var timer = null;
  var loadedForRun = '';
  var planTitle = '';

  function setVerdict(txt, cls){ if(verdictEl){ verdictEl.textContent = txt; verdictEl.className = 'param-verdict ' + (cls||''); } }
  function fmt(v, isInt){ return isInt ? String(Math.round(v)) : String(Math.round(v*1000)/1000); }

  function currentOverrides(){
    return params.map(function(p){
      var inp = document.getElementById('num_'+p.id);
      return {seq_id: p.seq_id, field: p.field, value: parseFloat(inp && inp.value)};
    });
  }

  function setDimChip(bb){
    var chip = document.getElementById('result-dim-chip');
    if(!chip || !bb) return;
    var L = bb.length != null ? bb.length : bb.y;
    var W = bb.width != null ? bb.width : bb.x;
    var H = bb.height != null ? bb.height : bb.z;
    if(L == null || W == null || H == null) return;
    function f(n){ return (Math.round(Number(n)*1000)/1000); }
    chip.textContent = f(W) + ' × ' + f(L) + ' × ' + f(H) + ' mm';
    chip.hidden = false;
  }
  function remountStl(url){
    var host = document.getElementById('result-stl');
    if(!host || !url || !window.ForgeCADViewer) return;
    host.dataset.loaded = url;
    var mode = host.dataset.mode || 'solid';
    var axesBtn = document.getElementById('result-axes-btn');
    var axesOn = axesBtn && axesBtn.classList.contains('active');
    // Axes only with mesh — never paint an empty origin gizmo
    window.ForgeCADViewer.mount(host, {
      url: url + (url.indexOf('?')>=0?'&':'?') + '_t=' + Date.now(),
      mode: mode,
      axes: !!axesOn
    });
  }
  async function rebuild(save){
    if(!runId){ setVerdict('no run','fail'); return; }
    if(!params.length){ setVerdict('no plan','fail'); stateNote.textContent='No plan for this run — cannot rebuild.'; return; }
    setVerdict('rebuilding…','busy');
    try{
      var r = await fetch(save ? '/api/save_variant' : '/api/rebuild', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({run_id: runId, params: currentOverrides()})
      });
      var res = await r.json();
      if(res.run_id && res.run_id !== runId){ setVerdict('stale','fail'); return; }
      if(res.verdict === 'PASS'){
        setVerdict(save ? 'saved ✓' : 'Geometry OK', 'ok');
        if(res.render_url && previewImg){ previewImg.src = res.render_url + '&_t=' + Date.now();
          previewImg.style.display = 'block'; }
        if(res.stl_url) remountStl(res.stl_url);
        if(res.measured_bbox) setDimChip(res.measured_bbox);
        if(res.downloads && res.downloads.length){
          dlEl.innerHTML = res.downloads.map(function(d){
            return '<a class="btn" href="'+d.url+'">'+d.name.split('.').pop().toUpperCase()+'</a>';}).join(' ');
          exportNote.textContent = res.downloads.length + ' file(s) ready';
        }
        stateNote.textContent = save ? 'Saved as a new variant (original preserved).'
                                     : 'Rebuilt + verified for this run. Download or Save.';
      } else {
        setVerdict('Geometry FAIL', 'fail');
        stateNote.textContent = 'FAIL: ' + ((res.failing_checks||[]).join(', ') || res.error || 'verify failed') + ' — export blocked.';
      }
    }catch(e){ setVerdict('error','fail'); stateNote.textContent = 'Rebuild error: '+e; }
  }
  function scheduleRebuild(){ clearTimeout(timer); timer = setTimeout(function(){ rebuild(false); }, 450); }

  function showEmpty(msg){
    params = [];
    original = {};
    countEl.textContent = '(0)';
    rowsEl.innerHTML = '<p class="note">'+msg+'</p>';
    var pt = document.getElementById('param-plan-title');
    if(pt) pt.textContent = '';
  }

  function renderRows(){
    countEl.textContent = '('+params.length+')';
    var pt = document.getElementById('param-plan-title');
    if(pt) pt.textContent = planTitle ? ('Plan: ' + planTitle) : '';
    if(!params.length){
      showEmpty('Parameters available after Geometry OK for <b>this</b> design.');
      return;
    }
    rowsEl.innerHTML = params.map(function(p){
      original[p.id] = p.value;
      return '<div class="param-row" data-id="'+p.id+'">'
        + '<div class="param-row-top"><div><div class="param-row-lab">'+p.label+'</div>'
        + '<div class="param-row-sub">'+p.min+' to '+p.max+'</div></div>'
        + '<div class="param-row-input"><button type="button" data-step="down" data-id="'+p.id+'">-</button>'
        + '<input type="number" id="num_'+p.id+'" value="'+fmt(p.value,p.is_int)+'" step="'+p.step+'" min="'+p.min+'" max="'+p.max+'">'
        + '<button type="button" data-step="up" data-id="'+p.id+'">+</button></div></div>'
        + '<input type="range" id="rng_'+p.id+'" min="'+p.min+'" max="'+p.max+'" step="'+p.step+'" value="'+p.value+'"></div>';
    }).join('');
    params.forEach(function(p){
      var rng = document.getElementById('rng_'+p.id), num = document.getElementById('num_'+p.id);
      if(!rng||!num) return;
      rng.addEventListener('input', function(){ num.value = fmt(parseFloat(rng.value),p.is_int); scheduleRebuild(); });
      num.addEventListener('change', function(){ rng.value = num.value; scheduleRebuild(); });
    });
    rowsEl.querySelectorAll('button[data-step]').forEach(function(b){
      b.addEventListener('click', function(){
        var p = params.find(function(x){ return x.id === b.getAttribute('data-id'); });
        if(!p) return;
        var num = document.getElementById('num_'+p.id), rng = document.getElementById('rng_'+p.id);
        var nv = parseFloat(num.value) + (b.getAttribute('data-step')==='up'? p.step : -p.step);
        nv = Math.max(p.min, Math.min(p.max, nv));
        num.value = fmt(nv,p.is_int); rng.value = nv; scheduleRebuild();
      });
    });
  }

  async function loadParams(force){
    runId = resolveRunId();
    if(!runId){
      showEmpty('No run id in URL — open a design from Live board or History.');
      return;
    }
    if(!force && loadedForRun === runId && params.length) return;
    try{
      var r = await fetch('/api/params?run='+encodeURIComponent(runId), {cache:'no-store'});
      var data = await r.json();
      // Reject cross-run / stale responses
      if(data.run_id && data.run_id !== runId){
        showEmpty('Ignored params for a different run.');
        return;
      }
      if(!data.plan_ready || !(data.params||[]).length){
        loadedForRun = runId;
        planTitle = '';
        showEmpty(data.message || 'Parameters available after Geometry OK for this design.');
        return;
      }
      params = data.params || [];
      planTitle = data.title || '';
      loadedForRun = runId;
      if(data.measured_bbox) setDimChip(data.measured_bbox);
      renderRows();
      stateNote.textContent = 'Adjust a slider to rebuild <b>this</b> design on the host.';
    }catch(e){ showEmpty('Failed to load parameters: '+e); }
  }

  // Expose for forgecad.js pollResult when status becomes done
  window.__forgecadReloadParams = function(){ loadParams(true); };

  var saveBtn = document.getElementById('param-save');
  if(saveBtn) saveBtn.addEventListener('click', function(){ rebuild(true); });
  var resetBtn = document.getElementById('param-reset');
  if(resetBtn) resetBtn.addEventListener('click', function(){
    if(!params.length) return;
    params.forEach(function(p){
      var num = document.getElementById('num_'+p.id), rng = document.getElementById('rng_'+p.id);
      if(num){ num.value = fmt(original[p.id],p.is_int); } if(rng){ rng.value = original[p.id]; }
    });
    stateNote.textContent = 'Reset to original values.'; rebuild(false);
  });
  // Insert plan title line under param head
  var head = document.querySelector('.param-head');
  if(head && !document.getElementById('param-plan-title')){
    var div = document.createElement('div');
    div.id = 'param-plan-title';
    div.className = 'param-plan-title';
    head.parentNode.insertBefore(div, head.nextSibling);
  }
  loadParams(true);
})();
</script>
"""
    return _console_shell(body, active="runs", title="TrueSolids — Run", wide=True, viewer=True)


def _lab_home() -> bytes:
    body = """
<div class="lab-banner">Engineering Lab — full technical surface for presentations (Temporal, traces, review, benchmarks).</div>
<h1>Engineering Lab</h1>
<p class="note">Everything the product surface hides: concurrent board, Temporal health, deep steps, HMAC review, honest MVP gates.</p>
<div class="caps" style="margin-top:24px">
  <a class="cap" href="/board" style="text-decoration:none;color:inherit">
    <div class="cap-icon">LIVE</div><h3>Multi-run board</h3>
    <p>Concurrent jobs + host tool timeline (BVR, joints, validate).</p>
  </a>
  <a class="cap" href="/temporal" style="text-decoration:none;color:inherit">
    <div class="cap-icon">TEMPORAL</div><h3>Durable orchestration</h3>
    <p>Coarse stages + health honesty. Prefer direct mode for demos.</p>
  </a>
  <a class="cap" href="/review" style="text-decoration:none;color:inherit">
    <div class="cap-icon">REVIEW</div><h3>Human PASS</h3>
    <p>Approve only after STL + multi-view + report.</p>
  </a>
  <a class="cap" href="/benchmark" style="text-decoration:none;color:inherit">
    <div class="cap-icon">BENCH</div><h3>Capability</h3>
    <p>Exports first; MVP log gates second — be honest.</p>
  </a>
  <a class="cap" href="/runs" style="text-decoration:none;color:inherit">
    <div class="cap-icon">TRACE</div><h3>History</h3>
    <p>Plans, CadQuery scripts, ingested events.</p>
  </a>
  <a class="cap" href="/studio" style="text-decoration:none;color:inherit">
    <div class="cap-icon">STUDIO</div><h3>Start a run</h3>
    <p>Back to the clean product create flow.</p>
  </a>
</div>
"""
    return _page(body, wide=True, title="TrueSolids — Lab", mode="lab")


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
    # Durable Temporal is the product default: the checkbox is checked by default regardless of
    # availability (when unavailable the run transparently falls back to direct — see the note).
    tchecked = " checked"
    return _console_shell(f"""
<div class="clarify-wrap">
  <div class="hero-kicker">Clarify</div>
  <h1>A few details, then we design</h1>
  <p class="studio-lead"><b>Prompt:</b> {html.escape(prompt)}</p>
  {img_note}
  <div class="studio-card">
  <form method="POST" action="/run">
    <input type="hidden" name="prompt" value="{html.escape(prompt)}">
    <input type="hidden" name="image_path" value="{html.escape(image_path or '')}">
    <input type="hidden" name="n" value="{len(questions)}">
    {qrows}
    <details class="advanced-box" open>
      <summary>Run mode</summary>
      <label class="inline">
        <input type="hidden" name="use_temporal" value="0">
        <input type="checkbox" name="use_temporal" value="1"{tchecked}>
        <span><b>Durable Temporal run</b> (default) — the run becomes a Temporal workflow you can
        watch in the Temporal Web UI with full, persisted history. Uncheck for a quick in-process
        direct run.{tnote}</span>
      </label>
    </details>
    <div class="studio-row" style="margin-top:18px">
      <button type="submit" class="btn-primary">Design &#9654;</button>
      <a class="btn" href="/studio">Back</a>
    </div>
  </form>
  </div>
</div>
""", active="new", title="TrueSolids — Clarify")


def _final_panel(result, run_id: str = None):
    """Final plan JSON + extracted CadQuery code + downloads for THIS run only.

    Never uses plan_store 'latest' — that leaked VESA params/plan into other runs' panels.
    """
    parts = []
    rid = (run_id or "").strip()
    if not rid and isinstance(result, dict):
        rid = str(result.get("run_id") or result.get("workflow_id") or "").strip()
    plan = _load_run_plan(rid) if rid else None
    if not isinstance(plan, dict) and isinstance(result, dict):
        # result may embed the plan from orchestrator finalize
        for key in ("plan", "plan_json", "geometry_plan"):
            cand = result.get(key)
            if isinstance(cand, dict) and cand.get("primitives_sequence"):
                plan = cand
                break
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
        # downloads: prefer exports/<this-run>/ only
        links = []
        folders = []
        if rid:
            for a in _resolve_trace_run_ids(rid):
                d = EXPORTS / a
                if d.is_dir():
                    folders.append(d)
        for d in folders:
            for fp in sorted(d.iterdir(), key=lambda q: q.stat().st_mtime, reverse=True):
                if fp.is_file() and fp.suffix.lower() in (".stl", ".step", ".stp"):
                    try:
                        rel = fp.relative_to(ROOT)
                    except ValueError:
                        rel = Path("exports") / fp.name
                    rel_quote = urllib.parse.quote(str(rel))
                    links.append(f'<a href="/download?path={rel_quote}">{html.escape(fp.name)}</a>')
                    if len(links) >= 6:
                        break
            if links:
                break
        if links:
            parts.append("<h2>Download</h2><p>" + " &nbsp; ".join(links) + "</p>")
    elif rid:
        parts.append(
            "<p class='note'>Plan not stored for this run yet "
            "(still designing, or pipeline_state not written).</p>"
        )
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


def _resolve_focus_run_id(run_id: str = None) -> str:
    """Pick the run the Live view should show. Prefer explicit ?run=, else registry, else _RUN."""
    rid = (run_id or "").strip() or None
    if rid and rid not in ("current", "live", "latest"):
        return rid
    if REGISTRY is not None:
        # Prefer an active run, then latest overall
        active = REGISTRY.list_runs(active_only=True, limit=1)
        if active:
            return active[0].get("run_id") or ""
        latest = REGISTRY.latest()
        if latest:
            return latest.get("run_id") or ""
    with _LOCK:
        return (_RUN.get("run_id") or "") or ""


def _run_state_for_status(run_id: str = None) -> dict:
    """Authoritative per-run state for Live. REGISTRY wins; _RUN only as last-resort single-run fallback.

    Always runs reconcile (disk + Temporal) so UI never stays "running/STALLED" after
    a successful host finalize that the watcher missed.
    """
    rid = (run_id or "").strip() or None
    if rid:
        try:
            _reconcile_run(rid)
        except Exception:
            pass
    if rid and REGISTRY is not None:
        r = REGISTRY.get(rid)
        if r:
            return {
                "run_id": r.get("run_id"),
                "status": r.get("status") or "idle",
                "prompt": r.get("prompt"),
                "mode": r.get("mode"),
                "workflow_id": r.get("workflow_id"),
                "result": r.get("result"),
                "error": r.get("error"),
                "log": list(r.get("log") or []),
                "start_ts": r.get("start_ts") or 0.0,
                "review_key": r.get("review_key"),
                "log_file": (
                    (r.get("result") or {}).get("log_file")
                    if isinstance(r.get("result"), dict) else None
                ) or r.get("log_file"),
                "phase": r.get("phase"),
            }
    with _LOCK:
        st = dict(_RUN)
    if rid and st.get("run_id") and st.get("run_id") != rid:
        # Focused a different run than global _RUN — do not leak global artifacts
        return {
            "run_id": rid,
            "status": "unknown",
            "prompt": None,
            "mode": None,
            "workflow_id": None,
            "result": None,
            "error": None,
            "log": [],
            "start_ts": 0.0,
            "review_key": None,
            "log_file": None,
            "phase": None,
        }
    st.setdefault("run_id", rid)
    st.setdefault("log_file", None)
    st.setdefault("phase", None)
    if isinstance(st.get("result"), dict) and not st.get("log_file"):
        st["log_file"] = st["result"].get("log_file")
    return st


# ---------------------------------------------------------------------------
# Run authority: disk + Temporal beat in-memory registry (anti-split-brain)
# ---------------------------------------------------------------------------
def _disk_run_snapshot(rid: str) -> dict:
    """Cheap disk truth for one run_id. Fail-open → empty dict."""
    out = {
        "phase": None,
        "has_final_export": False,
        "has_besteffort": False,
        "exports": [],
        "newest_artifact_ts": 0.0,
        "pipeline_state": None,
        "review_key": None,
        "title": None,
        "log_file": None,
    }
    if not rid:
        return out
    try:
        exp = EXPORTS / rid
        if exp.is_dir():
            files = list(exp.iterdir())
            out["exports"] = [p.name for p in files if p.is_file()]
            finals = [p for p in files if p.is_file() and p.name.startswith("output_")
                      and p.suffix.lower() in (".stl", ".step")]
            out["has_final_export"] = any(p.suffix.lower() == ".stl" for p in finals)
            out["has_besteffort"] = any(
                p.name.startswith("besteffort_") and p.suffix.lower() == ".stl"
                for p in files if p.is_file()
            )
            for p in files:
                try:
                    out["newest_artifact_ts"] = max(out["newest_artifact_ts"], p.stat().st_mtime)
                except Exception:
                    pass
            st_path = exp / ".pipeline_state.json"
            if st_path.is_file():
                try:
                    st = json.loads(st_path.read_text(encoding="utf-8"))
                    out["pipeline_state"] = st
                    out["phase"] = st.get("phase")
                    plan = st.get("plan_dict") or {}
                    out["title"] = plan.get("title")
                    out["log_file"] = st.get("log_file")
                    try:
                        out["newest_artifact_ts"] = max(
                            out["newest_artifact_ts"], st_path.stat().st_mtime)
                    except Exception:
                        pass
                except Exception:
                    pass
        rend = RENDERS / rid
        if rend.is_dir():
            for p in rend.glob("*.png"):
                try:
                    out["newest_artifact_ts"] = max(out["newest_artifact_ts"], p.stat().st_mtime)
                except Exception:
                    pass
        # Review package
        bare = rid.replace("forgecad-ui-", "") if rid.startswith("forgecad-ui-") else rid
        rk = f"ui-{bare}"
        if review_store is not None:
            try:
                pkg = review_store.load(rk)
                if pkg:
                    out["review_key"] = rk
                    if pkg.get("geometry_status") == "PASS":
                        out["has_final_export"] = out["has_final_export"] or bool(pkg.get("export_paths"))
                    if pkg.get("title"):
                        out["title"] = out["title"] or pkg.get("title")
            except Exception:
                pass
    except Exception:
        pass
    return out


def _temporal_workflow_status(workflow_id: str) -> dict:
    """describe() Temporal workflow. Fail-open → {known: False}."""
    if not workflow_id or not _temporal_available():
        return {"known": False}
    try:
        import asyncio
        from temporalio.client import Client
        _, _, addr = _temporal_grpc_addr()
        ns = os.environ.get("TEMPORAL_NAMESPACE", "default")

        async def _go():
            client = await Client.connect(addr, namespace=ns)
            handle = client.get_workflow_handle(workflow_id)
            desc = await handle.describe()
            status = getattr(getattr(desc, "status", None), "name", None) or str(
                getattr(desc, "status", ""))
            progress = None
            try:
                progress = await handle.query("get_progress")
            except Exception:
                progress = None
            return {"known": True, "status": status, "progress": progress}

        return asyncio.run(_go())
    except Exception as e:
        msg = str(e).lower()
        if "not found" in msg or "notfound" in msg:
            return {"known": True, "status": "NOT_FOUND", "error": str(e)}
        return {"known": False, "error": str(e)}


def _reconcile_run(rid: str) -> dict:
    """Update REGISTRY from disk + Temporal. Source of truth for Live status.

    Rules (highest wins for terminal):
      1. Disk phase finalized / final STL → done (Geometry OK path)
      2. Temporal COMPLETED → done (or use result)
      3. Temporal FAILED/TERMINATED/TIMED_OUT → failed (unless disk already PASS)
      4. Temporal RUNNING → keep running (never invent dead from render silence)
      5. Disk mid-phase only → running + phase label
    """
    info = {"reconciled": False, "status": None, "phase": None, "source": None}
    if not rid or REGISTRY is None:
        return info
    disk = _disk_run_snapshot(rid)
    rec = REGISTRY.get(rid)
    if not rec:
        # Rehydrate from disk/Temporal so refresh after UI restart still works
        if disk.get("phase") or disk.get("has_final_export") or disk.get("exports"):
            REGISTRY.ensure(
                rid,
                mode="temporal",
                status="running",
                prompt=disk.get("title") or rid,
                review_key=disk.get("review_key"),
                phase=disk.get("phase"),
            )
            rec = REGISTRY.get(rid)
        else:
            return info
    if not rec:
        return info

    cur = rec.get("status") or "idle"
    # Already terminal and disk agrees → nothing
    if cur in ("done", "failed", "cancelled") and not (
            cur == "running" or cur == "queued" or cur == "quiet"):
        # Still upgrade failed → done if disk has PASS exports
        if cur == "failed" and (disk.get("phase") == "finalized" or disk.get("has_final_export")):
            pass  # fall through to promote
        elif cur in ("done", "cancelled"):
            info.update(reconciled=True, status=cur, phase=disk.get("phase"), source="registry")
            return info

    # --- Disk success is strongest for product UI ---
    if disk.get("phase") == "finalized" or disk.get("has_final_export"):
        res = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        res = {
            **(res or {}),
            "ok": True,
            "title": disk.get("title") or res.get("title") or rid,
            "verdict": res.get("verdict") or "PASS",
            "geometry_status": "PASS",
            "trust_tier": res.get("trust_tier") or "needs_review",
            "log_file": disk.get("log_file") or res.get("log_file"),
            "exports": [
                str(EXPORTS / rid / n) for n in (disk.get("exports") or [])
                if n.startswith("output_")
            ] or res.get("exports"),
            "phase": "finalized",
        }
        REGISTRY.update(
            rid,
            status="done",
            result=res,
            error=None,
            phase="finalized",
            log_file=disk.get("log_file") or rec.get("log_file"),
            review_key=disk.get("review_key") or rec.get("review_key"),
        )
        _focus_run_if_idle_or_same(rid, status="done", result=res, error=None,
                                   review_key=disk.get("review_key") or rec.get("review_key"))
        info.update(reconciled=True, status="done", phase="finalized", source="disk")
        return info

    # --- Temporal describe ---
    wid = rec.get("workflow_id") or rid
    mode = str(rec.get("mode") or "")
    tw = {"known": False}
    if mode.startswith("temporal") or (wid and str(wid).startswith("forgecad-ui-")):
        tw = _temporal_workflow_status(wid)

    if tw.get("known"):
        tstatus = (tw.get("status") or "").upper()
        prog = tw.get("progress") if isinstance(tw.get("progress"), dict) else {}
        phase = prog.get("phase") or disk.get("phase")
        if phase:
            REGISTRY.update(rid, phase=phase)

        if "COMPLETED" in tstatus or tstatus.endswith("COMPLETED"):
            # Prefer disk PASS if present (already handled above when phase finalized)
            REGISTRY.update(rid, status="done", phase=phase or disk.get("phase") or "done")
            info.update(reconciled=True, status="done", phase=phase, source="temporal")
            return info

        if any(x in tstatus for x in ("FAILED", "TERMINATED", "TIMED_OUT", "CANCELED", "CANCELLED")):
            # Disk PASS already returned above; here Temporal failed without final export
            if disk.get("has_besteffort"):
                REGISTRY.update(
                    rid, status="failed",
                    error=(rec.get("error") or "Temporal workflow ended; best-effort artifacts on disk."),
                    phase=phase,
                )
            else:
                REGISTRY.update(
                    rid, status="failed",
                    error=rec.get("error") or f"Temporal workflow {tstatus}",
                    phase=phase,
                )
            info.update(reconciled=True, status="failed", phase=phase, source="temporal")
            return info

        if "RUNNING" in tstatus or tstatus in ("CONTINUED_AS_NEW",):
            REGISTRY.update(rid, status="running", phase=phase)
            info.update(reconciled=True, status="running", phase=phase, source="temporal")
            return info

    # Mid-flight disk phase without terminal
    if disk.get("phase") in ("rlm_done", "rlm_design", "host_finalize"):
        REGISTRY.update(rid, status="running", phase=disk.get("phase"))
        info.update(reconciled=True, status="running", phase=disk.get("phase"), source="disk_phase")
        return info

    info.update(reconciled=True, status=cur, phase=disk.get("phase"), source="registry")
    return info


def _liveness_snapshot(rid: str, log_path: Path = None, all_imgs: list = None) -> dict:
    """Multi-signal freshness. Never use only first 5 renders."""
    newest = 0.0
    sources = []
    try:
        imgs = all_imgs if all_imgs is not None else _renders_for_run(run_id=rid, limit=None)
        for p in imgs or []:
            try:
                t = p.stat().st_mtime
                if t > newest:
                    newest = t
                    sources.append("render")
            except Exception:
                pass
    except Exception:
        pass
    if log_path and getattr(log_path, "is_file", lambda: False)():
        try:
            t = log_path.stat().st_mtime
            if t >= newest:
                newest = t
                sources.append("log")
        except Exception:
            pass
    try:
        from temporal_harness import tracer
        ev = tracer.last_event(rid) or {}
        ts = float(ev.get("ts") or 0)
        if ts > newest:
            newest = ts
            sources.append("tracer")
    except Exception:
        pass
    try:
        st_path = EXPORTS / rid / ".pipeline_state.json"
        if st_path.is_file():
            t = st_path.stat().st_mtime
            if t > newest:
                newest = t
                sources.append("pipeline_state")
    except Exception:
        pass
    age = (time.time() - newest) if newest else None
    return {
        "newest_ts": newest,
        "age_s": age,
        "sources": sources,
    }


def _quiet_banner(age_s: float, phase: str = None, last_tool: str = None) -> str:
    """Honest UI: long silence is usually LLM/host work, not Temporal death."""
    phase_bit = f" Phase: <code>{html.escape(str(phase))}</code>." if phase else ""
    tool_bit = f" Last tool: <code>{html.escape(str(last_tool))}</code>." if last_tool else ""
    return (
        f"<div class='banner w'><b>Quiet (no new preview for {int(age_s)}s)</b> — "
        f"backend may still be designing (long LLM step, custom CadQuery, or host verify). "
        f"This is <b>not</b> the same as a Temporal crash. "
        f"Check Board timeline / Temporal Web UI / worker log."
        f"{phase_bit}{tool_bit} "
        f"Exports appear after Geometry PASS or best-effort salvage.</div>"
    )


def _status_payload(run_id: str = None) -> dict:
    """JSON for /api/status — drives live page without full reload.

    CRITICAL: every artifact (renders, steps JSONL, narrative log, review) is scoped by
    run_id. Time-based rglob/mtime selection across folders is forbidden here — that is
    what made a mouse prompt show phone-stand geometry and AI steps.
    """
    rid = _resolve_focus_run_id(run_id)
    st = _run_state_for_status(rid or None)
    rid = st.get("run_id") or rid or ""
    narrative = list(st.get("log") or [])[-120:]
    start_ts = st.get("start_ts") or 0.0

    log_path = _log_file_for_run(
        run_id=rid or None,
        since_ts=start_ts if not rid else None,
        explicit=st.get("log_file"),
    )
    steps = _parse_steps(log_path) if log_path else []
    all_imgs = _renders_for_run(run_id=rid or None, since_ts=start_ts if not rid else None, limit=None)
    imgs = all_imgs[:12]

    gallery_url = f"/gallery?run={urllib.parse.quote(rid)}" if rid else "/gallery?run=current"

    final_html = ""
    if st.get("status") == "done" and st.get("result"):
        r = st["result"]
        final_html = (
            f"<div class='section-card'><h2>Run complete</h2>"
            f"<p>Geometry verdict: <b class='{'ok' if r.get('verdict')=='PASS' else 'err'}'>"
            f"{html.escape(str(r.get('verdict')))}</b> · "
            f"Trust: {html.escape(str(r.get('trust_tier')))} · "
            f"Title: {html.escape(str(r.get('title')))}</p>"
            f"<p class='note'>Product <b>PASS</b> only after human Approve on the Review tab.</p>")
        try:
            final_html += _final_panel(r, run_id=rid)
        except Exception as e:
            final_html += f"<p class='note'>(final panel unavailable: {html.escape(str(e))})</p>"
        final_html += "</div>"
    elif st.get("status") == "failed":
        final_html = f"<div class='section-card'><p class='err'>FAILED: {html.escape(str(st.get('error')))}</p>"
        try:
            final_html += _final_panel(None, run_id=rid)
        except Exception:
            pass
        final_html += "</div>"

    n_all = len(all_imgs)
    renders_html = _imgs_html(imgs, limit=12)
    if not rid and not all_imgs:
        renders_html = "<p class='note'>No focused run — open a job from the Live board.</p>"
    elif n_all > 12:
        renders_html += (f"<p class='note'>{n_all} renders total · "
                         f"<a href='{html.escape(gallery_url)}'>Open full gallery →</a></p>")
    elif n_all:
        renders_html += (f"<p class='note'><a href='{html.escape(gallery_url)}'>"
                         f"Open gallery ({n_all}) →</a></p>")
    else:
        renders_html = renders_html or "<p class='note'>No renders yet for this run.</p>"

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
            # Only show renders that still belong under this run's folder when possible
            pkg_renders = []
            for x in (pkg.get("render_paths") or []):
                pp = Path(x)
                if not pp.exists():
                    continue
                if rid:
                    try:
                        rel = pp.resolve().relative_to((RENDERS / rid).resolve())
                        _ = rel
                    except Exception:
                        # drop cross-run pollution left by older review packages
                        continue
                pkg_renders.append(pp)
            rend = _imgs_html(pkg_renders, limit=6)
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

    # Liveness: long silence is "quiet" (still running), NOT "Temporal crashed".
    # Only after multi-signal silence AND Temporal not RUNNING would we escalate.
    quiet = False
    quiet_note = ""
    live_status = st.get("status") or "idle"
    phase = st.get("phase")
    last_tool = None
    age_s = None
    if live_status in ("running", "queued", "quiet") and rid:
        live = _liveness_snapshot(rid, log_path=log_path, all_imgs=all_imgs)
        age_s = live.get("age_s")
        try:
            from temporal_harness import tracer
            ev = tracer.last_event(rid) or {}
            last_tool = ev.get("tool") or ev.get("event_type")
            if not phase:
                det = ev.get("detail") if isinstance(ev.get("detail"), dict) else {}
                phase = (det or {}).get("phase") or phase
        except Exception:
            pass
        # Quiet threshold 180s: banner only. Status stays running/quiet (JS keeps polling).
        if age_s is not None and age_s > 180:
            quiet = True
            quiet_note = (
                f"No new preview/log/tracer event for {int(age_s)}s — "
                f"usually a long LLM or host finalize step, not a crash."
            )
            live_status = "quiet"
            final_html = _quiet_banner(age_s, phase=phase, last_tool=last_tool) + (final_html or "")
        # If disk already finalized mid-poll, force done UI (reconcile may have just run)
        disk = _disk_run_snapshot(rid)
        if disk.get("phase") == "finalized" or disk.get("has_final_export"):
            live_status = "done"
            quiet = False
            if not final_html or "Quiet" in (final_html or ""):
                title = disk.get("title") or rid
                final_html = (
                    f"<div class='section-card'><h2>Run complete (from disk)</h2>"
                    f"<p>Title: <b>{html.escape(str(title))}</b> · Geometry <b class='ok'>PASS</b></p>"
                    f"<p class='note'>Reconciled from exports — Temporal/UI watcher may still be catching up. "
                    f"Open <a href='/review'>Review</a> for product PASS.</p></div>"
                )

    # Product result theater helpers — first STL/STEP under this run
    stl_url = None
    export_links = []
    if rid:
        try:
            exp_dir = EXPORTS / rid
            if exp_dir.is_dir():
                stls = sorted(exp_dir.glob("*.stl"), key=lambda p: p.stat().st_mtime, reverse=True)
                for p in stls[:1]:
                    rel = str(p.relative_to(ROOT))
                    stl_url = _asset_url(rel)
                for p in sorted(exp_dir.iterdir(), key=lambda q: q.stat().st_mtime, reverse=True):
                    if p.suffix.lower() in (".stl", ".step", ".py", ".json") and p.is_file():
                        if p.name.startswith("."):
                            continue
                        export_links.append({
                            "name": p.name,
                            "download": _dl_url(str(p.relative_to(ROOT))),
                            "url": _asset_url(str(p.relative_to(ROOT))) if p.suffix.lower() == ".stl" else _dl_url(str(p.relative_to(ROOT))),
                        })
                        if len(export_links) >= 8:
                            break
        except Exception:
            pass

    pkg_live = None
    try:
        if review_store and rk:
            pkg_live = review_store.load(rk)
    except Exception:
        pkg_live = None
    if not isinstance(pkg_live, dict):
        pkg_live = {}

    return {
        "status": live_status,
        "prompt": st.get("prompt"),
        "mode": st.get("mode"),
        "workflow_id": st.get("workflow_id"),
        "run_id": rid,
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
        "review_key": rk or st.get("review_key"),
        "gallery_url": gallery_url,
        "render_count": n_all,
        "step_count": len(steps),
        "quiet": quiet,
        "quiet_note": quiet_note,
        "stalled": False,  # deprecated false-alarm; kept key for old clients
        "stall_note": "",
        "phase": phase,
        "last_tool": last_tool,
        "artifact_age_s": age_s,
        "stl_url": stl_url,
        "export_links": export_links,
        "artifact_hint": (
            "Live: logs/ + renders/<run_id>/ + Board timeline. "
            "STL/STEP under exports/<run_id>/ after Geometry PASS or salvage. "
            "Quiet ≠ crashed — Temporal may still be running."
        ),
        "geometry_status": pkg_live.get("geometry_status"),
        "trust_tier": pkg_live.get("trust_tier"),
        "form_status": pkg_live.get("fidelity_status"),
        "fidelity_status": pkg_live.get("fidelity_status"),
        "human_status": pkg_live.get("human_status"),
        "review_reasons": pkg_live.get("review_reasons") or [],
        "measured_bbox": _load_measured_bbox(rid) if rid else None,
    }



def _product_badge_html(pkg) -> str:
    if review_store is None or not pkg:
        return ""
    lab = review_store.product_label(pkg)
    level = lab.get("level") or "idle"
    cls = {"pass": "on", "fail": "off", "review": "warn"}.get(level, "off")
    return (f"<span class='badge {cls}'>{html.escape(lab.get('label') or '')}</span>"
            f"<span class='note' style='margin-left:8px'>{html.escape(lab.get('detail') or '')}</span>")


def _status_page(run_id: str = None) -> bytes:
    """Tabbed Live / Review / Trace — JS polls without full meta-refresh.

    Always bind the page to one run_id so /api/status?run=… and SSR stay aligned.
    """
    rid = _resolve_focus_run_id(run_id)
    st = _run_state_for_status(rid or None)
    rk = st.get("review_key")
    payload = _status_payload(run_id=rid or None)
    pkg = review_store.load(rk) if (review_store and rk) else None
    badge = _product_badge_html(pkg)
    review_link = f"/review?run={urllib.parse.quote(rk)}" if rk else "/review"
    rid_attr = html.escape(str(rid or ""))

    body = f"""
<div id="live-root" data-status="{html.escape(str(st.get('status') or 'idle'))}" data-run-id="{rid_attr}">
  <div class="status-head">
    <h1>This run</h1>
    <span id="live-status-label" class="badge {'live' if st.get('status') in ('running','queued','quiet') else ('on' if st.get('status')=='done' else 'off')}">{html.escape(str(st.get('status') or 'idle'))}</span>
    <span id="live-product-badge">{badge}</span>
    <a class="btn" href="/board" style="text-decoration:none">All jobs →</a>
  </div>
  <p class="note"><b>Run:</b> <code id="live-run-id">{rid_attr or '—'}</code>
     · <b>Prompt:</b> {html.escape(str(st.get('prompt') or '—'))}</p>
  <p class="note" id="live-phase"></p>
  <div id="live-mode">{payload.get('mode_html') or ''}</div>

  <div class="tabs" role="tablist" style="display:flex;gap:8px;flex-wrap:wrap;margin:16px 0 12px">
    <button type="button" class="secondary tab-btn active" data-tab="panel-live">Progress</button>
    <button type="button" class="secondary tab-btn" data-tab="panel-review">Review</button>
    <button type="button" class="secondary tab-btn" data-tab="panel-details">Details</button>
  </div>

  <div id="panel-live" class="tab-panel">
    <div style="display:grid;gap:16px">
      <div class="section-card">
        <h2>Geometry checks</h2>
        <p class="note">Host verify is hard. Product <b>PASS</b> only after human Approve (Review tab).</p>
        <div id="live-verdicts">{payload.get('verdicts_html') or "<p class='note'>No verdicts yet.</p>"}</div>
      </div>
      <div class="section-card">
        <h2>Renders</h2>
        <div id="live-renders">{payload.get('renders_html') or "<p class='note'>No renders yet.</p>"}</div>
        <p class="note"><a id="live-gallery-link" href="{html.escape(payload.get('gallery_url') or '/gallery')}">Full gallery →</a></p>
      </div>
      <div id="live-final">{payload.get('final_html') or ''}</div>
    </div>
  </div>

  <div id="panel-review" class="tab-panel" style="display:none">
    <div class="section-card" id="live-review-panel">
      <h2>Human review</h2>
      <p class="note">Geometry OK ≠ product PASS. <a href="{html.escape(review_link)}">Open full review page →</a></p>
      <div id="live-review-body">{payload.get('review_html') or '<p class="note">No package yet — finish a run first.</p>'}</div>
    </div>
  </div>

  <div id="panel-details" class="tab-panel" style="display:none">
    <div class="section-card">
      <h2>AI steps</h2>
      <p class="note">Advanced: expand steps to see code the RLM ran.</p>
      <div id="live-steps" class="trace-scroll" style="max-height:50vh;overflow:auto">{payload.get('steps_html') or ''}</div>
    </div>
    <div class="section-card">
      <h2>Log</h2>
      <pre class="box" id="live-log">{html.escape(payload.get('log_text') or '')}</pre>
    </div>
  </div>

  <p class="note" style="margin-top:16px"><a href="/">← Design</a> · <a href="/board">Live board</a> · <a href="/review">Review queue</a></p>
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
    return _console_shell(body, active="runs", title="TrueSolids — Run", wide=True, viewer=True)


def _review_page(run_key: str = None, msg: str = "", *, show_all: bool = False) -> bytes:
    """Human gate: final image + plan + code + JSON → Approve / Reject.

    Default queue is **pending only**. Approve/Reject leave the queue (status kept on disk).
    `show_all=True` (or ?show=all) lists decided packages for audit.
    """
    note = f"<div class='banner t'>{html.escape(msg)}</div>" if msg else ""
    if review_store is None:
        return _console_shell("<p class='err'>review_store unavailable</p>",
                             active="review", title="TrueSolids — Review")
    if run_key:
        pkg = review_store.load(run_key)
        if not pkg:
            packages = []
        else:
            hs = (pkg.get("human_status") or "pending").lower()
            if hs in ("approved", "rejected") and not show_all:
                # Decided packages leave the queue — don't keep them on screen after Approve
                lab = review_store.product_label(pkg)
                gallery_link = ' Open <a href="/gallery">Gallery →</a>' if hs == "approved" else ""
                body = (
                    note
                    + f"<div class='banner t'>{html.escape(lab.get('label') or hs)} — "
                    f"this item left the review queue.{gallery_link}</div>"
                    f"<p class='note'><a class='btn' href='/review'>← Back to pending queue</a> "
                    f"<a class='btn secondary' href='/review?show=all'>Show decided</a></p>"
                )
                return _console_shell(body, active="review", title="TrueSolids — Review", wide=True)
            packages = [pkg]
    elif show_all:
        packages = review_store.list_all(40)
    else:
        packages = review_store.list_pending(40)
    # Toolbar: pending vs decided
    n_pend = 0
    try:
        n_pend = len(review_store.list_pending(200))
    except Exception:
        n_pend = len(packages) if not show_all else 0
    mode_bar = (
        f'<div class="op-toolbar review-queue-bar">'
        f'<p class="note op-toolbar-note">'
        f'{"All packages (audit)" if show_all else f"{n_pend} waiting for review"}'
        f'</p>'
        f'<span style="display:flex;gap:8px;flex-wrap:wrap">'
        + (
            '<a class="op-link" href="/review">← Pending only</a>'
            if show_all else
            '<a class="op-link" href="/review?show=all">Show decided</a>'
        )
        + '<a class="op-link" href="/gallery">Gallery →</a>'
        + '</span></div>'
    )
    if not packages:
        empty_msg = (
            "No items waiting for review. Finish a design (or open Show decided)."
            if not show_all else
            "No review packages on disk."
        )
        body = (
            note + mode_bar
            + f'<div class="op-card"><p class="note">{empty_msg}</p>'
            f'<a class="op-cta" href="/studio">+ Start design</a></div>'
        )
        return _console_shell(body, active="review", title="TrueSolids — Review", wide=True)

    cards = []
    for i, pkg in enumerate(packages):
        if not pkg:
            continue
        lab = review_store.product_label(pkg)
        rk = pkg.get("run_key") or ""
        rk_q = urllib.parse.quote(str(rk))
        prompt = str(pkg.get("prompt") or "")
        hs = pkg.get("human_status") or "pending"
        geom_ok = str(pkg.get("geometry_status") or "").upper() in ("PASS", "OK", "GEOMETRY_OK")
        level = lab.get("level")
        bcls = {"pass": "on", "fail": "off", "review": "warn"}.get(level, "off")

        # Resolve trace run once (title, plan, CQ)
        tr = None
        try:
            tr = _get_run_by_any_id(rk)
        except Exception:
            tr = None

        plan = pkg.get("plan") or pkg.get("plan_json")
        if not isinstance(plan, dict) and tr:
            plan = tr.get("plan_json") if isinstance(tr.get("plan_json"), dict) else None

        # Human title over raw run_key slug
        title = str(
            pkg.get("title")
            or (plan.get("title") if isinstance(plan, dict) else None)
            or (tr.get("title") if tr else None)
            or rk
        )
        show_key = bool(rk and title != rk)

        # Hero: prefer final multi-view / besteffort over intermediate solid-* shots
        hero = ""
        rpaths = [Path(x) for x in (pkg.get("render_paths") or []) if Path(x).exists()]
        if rpaths:
            def _hero_rank(p: Path):
                n = p.name.lower()
                if n.startswith("besteffort_") or n.startswith("output_"):
                    return (0, -p.stat().st_mtime)
                if "multi" in n or "sheet" in n:
                    return (1, -p.stat().st_mtime)
                if n.startswith("solid-"):
                    return (3, -p.stat().st_mtime)
                return (2, -p.stat().st_mtime)
            fp = sorted(rpaths, key=_hero_rank)[0]
            try:
                rel = _render_url(fp)
            except Exception:
                rel = urllib.parse.quote(str(fp.name))
            hero = (
                f'<div class="review-hero">'
                f'<img src="/render?path={rel}" alt="{html.escape(title)}" loading="lazy">'
                f"</div>"
            )
        else:
            hero = '<div class="review-hero review-hero-empty note">No final render</div>'

        # Compact facts for right column (no duplicate failure essay)
        plan_bits = []
        if isinstance(plan, dict):
            if plan.get("title"):
                plan_bits.append(
                    f"<div><span class='mem-k'>title</span><b>{html.escape(str(plan.get('title')))}</b></div>")
            if plan.get("assembly_kind"):
                plan_bits.append(
                    f"<div><span class='mem-k'>kind</span><b>{html.escape(str(plan.get('assembly_kind')))}</b></div>")
            dims = plan.get("overall_dimensions") or {}
            if dims:
                plan_bits.append(
                    f"<div><span class='mem-k'>bbox</span><b>"
                    f"{html.escape(str(dims.get('width') or '—'))} × "
                    f"{html.escape(str(dims.get('length') or '—'))} × "
                    f"{html.escape(str(dims.get('height') or '—'))} mm</b></div>")
            seq = plan.get("primitives_sequence") or []
            if seq:
                types = []
                for s in seq[:12]:
                    if isinstance(s, dict) and s.get("primitive_type"):
                        types.append(str(s.get("primitive_type")))
                if types:
                    plan_bits.append(
                        f"<div><span class='mem-k'>primitives</span>"
                        f"<b class='mono'>{html.escape(', '.join(types[:10]))}</b></div>")
        plan_bits.append(
            f"<div><span class='mem-k'>geometry</span><b>{html.escape(str(pkg.get('geometry_status') or '—'))}</b></div>")
        plan_bits.append(
            f"<div><span class='mem-k'>trust</span><b>{html.escape(str(pkg.get('trust_tier') or '—'))}</b></div>")

        # Host & RLM feedback under image (deduped: error + checks, not triple reasons)
        fb_bits = []
        detail = (lab.get("detail") or "").strip()
        err = pkg.get("error")
        if err and str(err).strip():
            if detail and detail not in str(err):
                fb_bits.append(f'<p class="review-fb-summary">{html.escape(detail)}</p>')
            fb_bits.append(
                f'<div class="review-fb-block"><span class="mem-k">RLM / pipeline</span>'
                f'<pre class="review-fb-err">{html.escape(str(err)[:4000])}</pre></div>')
        elif detail:
            fb_bits.append(f'<p class="review-fb-summary">{html.escape(detail)}</p>')
        fb_bits.append(
            f'<div class="review-fb-meta">'
            f'<span class="mem-k">geometry</span><b>{html.escape(str(pkg.get("geometry_status") or "—"))}</b> '
            f'<span class="mem-k">verdict</span><b>{html.escape(str(pkg.get("verdict") or "—"))}</b> '
            f'<span class="mem-k">trust</span><b>{html.escape(str(pkg.get("trust_tier") or "—"))}</b>'
            f'</div>')
        fid = pkg.get("fidelity_status")
        if fid or pkg.get("fidelity_notes") or pkg.get("fidelity_missing"):
            miss = pkg.get("fidelity_missing") or []
            miss_s = ", ".join(str(x) for x in miss[:12]) if miss else ""
            fb_bits.append(
                f'<div class="review-fb-block"><span class="mem-k">form critic</span>'
                f'<b>{html.escape(str(fid or "—"))}</b>'
                + (f'<pre class="review-fb-err">{html.escape(str(pkg.get("fidelity_notes"))[:2000])}</pre>'
                   if pkg.get("fidelity_notes") else "")
                + (f'<p class="note">missing: {html.escape(miss_s)}</p>' if miss_s else "")
                + "</div>")
        for c in (pkg.get("geometry_checks") or []):
            if isinstance(c, dict) and not c.get("passed"):
                fb_bits.append(
                    f'<div class="review-fb-check fail">'
                    f'<b>{html.escape(str(c.get("name") or "check"))}</b> '
                    f'<span class="note">{html.escape(str(c.get("detail") or "")[:300])}</span></div>')
        # Only list reasons when no pipeline error (avoid triple-stating Geometry: FAIL)
        reasons = pkg.get("review_reasons") or []
        if reasons and not (err and str(err).strip()):
            fb_bits.append(
                "<ul class='review-fb-reasons'>"
                + "".join(f"<li>{html.escape(str(x))}</li>" for x in reasons[:8])
                + "</ul>")
        show_fb = bool(err) or bool(reasons) or hs == "pending" or not geom_ok
        feedback_html = (
            f'<div class="review-feedback">'
            f'<div class="review-feedback-h">Host &amp; RLM feedback</div>'
            + ("".join(fb_bits) if fb_bits else
               '<p class="note">No structured feedback stored for this package.</p>')
            + "</div>"
        ) if show_fb else ""

        # Geometry plan dropdown (full final plan JSON)
        if isinstance(plan, dict):
            plan_body = html.escape(json.dumps(plan, indent=2, default=str)[:50000])
            plan_panel = (
                f'<details class="review-panel">'
                f'<summary>Geometry plan</summary>'
                f'<pre class="review-pre">{plan_body}</pre>'
                f'</details>'
            )
        else:
            plan_panel = (
                f'<details class="review-panel">'
                f'<summary>Geometry plan</summary>'
                f'<pre class="review-pre note">No plan stored for this run.</pre>'
                f'</details>'
            )

        cq_text = ""
        if tr and (tr.get("cadquery_code") or "").strip():
            cq_text = str(tr.get("cadquery_code"))[:40000]
        # Open CQ when geometry OK (human release); keep closed when failure feedback is the focus
        cq_open = " open" if geom_ok and hs == "pending" else ""
        if cq_text:
            code_panel = (
                f'<details class="review-panel"{cq_open}>'
                f'<summary>CadQuery</summary>'
                f'<pre class="review-pre">{html.escape(cq_text)}</pre>'
                f'</details>'
            )
        else:
            code_panel = (
                f'<details class="review-panel"{cq_open}>'
                f'<summary>CadQuery</summary>'
                f'<pre class="review-pre" data-load-url="/cqscript?run_id={rk_q}">loading…</pre>'
                f'</details>'
            )
        json_panel = (
            f'<details class="review-panel">'
            f'<summary>Handoff JSON</summary>'
            f'<pre class="review-pre" data-load-url="/handoff?run_id={rk_q}">loading…</pre>'
            f'</details>'
        )

        if hs == "pending":
            g_cls = "ok" if geom_ok else "fail"
            chips = (
                f'<span class="op-pill {g_cls}">{"Geometry OK" if geom_ok else "Geometry FAIL"}</span> '
                f'<span class="op-pill warn">Needs review</span>'
            )
            form = f"""
<form method="POST" action="/review" class="review-actions">
  <input type="hidden" name="run_key" value="{html.escape(rk)}">
  <label class="review-notes"><span>Notes</span>
    <input type="text" name="notes" placeholder="optional"></label>
  <div class="review-btn-row">
    <button type="submit" name="decision" value="approve" class="btn-approve">Approve</button>
    <button type="submit" name="decision" value="reject" class="btn-reject">Reject</button>
  </div>
</form>"""
        else:
            p_cls = "ok" if bcls == "on" else ("fail" if bcls == "off" else "warn")
            chips = f'<span class="op-pill {p_cls}">{html.escape(lab.get("label") or hs)}</span>'
            form = ""

        key_line = (
            f'<p class="note mono review-runkey">{html.escape(rk)}</p>' if show_key else ""
        )
        cards.append(
            f'<article class="op-card review-card" style="--i:{i}">'
            f'<div class="review-card-head">'
            f'<div><h2 class="review-title">{html.escape(title)}</h2>'
            f'<p class="note review-prompt">{html.escape(prompt[:160])}</p>'
            f'{key_line}</div>'
            f'<div class="review-chips">{chips}</div></div>'
            f'<div class="review-decision">'
            f'<div class="review-visual-col">'
            f'{hero}'
            f'{feedback_html}'
            f'</div>'
            f'<div class="review-decision-side">'
            f'<div class="review-plan mem-fields">{"".join(plan_bits)}</div>'
            f'{plan_panel}{code_panel}{json_panel}{form}'
            f'</div></div></article>'
        )

    body = note + mode_bar + "".join(cards) + """
<script>
(function(){
  function looksLikeHtml(t){
    var s = (t||'').trim().slice(0, 80).toLowerCase();
    return s.indexOf('<!doctype') === 0 || s.indexOf('<html') === 0 || s.indexOf('<!doctype html') === 0;
  }
  function loadPre(pre){
    var url = pre.getAttribute('data-load-url');
    if(!url || pre.getAttribute('data-loaded')) return;
    pre.setAttribute('data-loaded','1');
    fetch(url,{credentials:'same-origin'}).then(function(r){
      return r.text().then(function(t){ return {ok:r.ok, t:t}; });
    }).then(function(res){
      var t = res.t || '';
      if(looksLikeHtml(t) || !res.ok){
        pre.textContent = res.ok ? '(script unavailable)' : (t.slice(0, 500) || '(unavailable)');
        return;
      }
      pre.textContent = t.slice(0, 40000) || '(empty)';
    }).catch(function(){ pre.textContent = '(unavailable)'; });
  }
  document.querySelectorAll('pre.review-pre[data-load-url]').forEach(function(pre){
    var det = pre.closest('details');
    if(det && det.open) loadPre(pre);
    if(det) det.addEventListener('toggle', function(){ if(det.open) loadPre(pre); });
  });
})();
</script>
"""
    return _console_shell(body, active="review", title="TrueSolids — Review", wide=True)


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

    # Honest overall score from real capability rates (0–100), not invented domains
    overall = None
    domain_bars = ""
    if cap:
        rates = []
        for k in ("geometry_ok_rate", "single_solid_ok_rate", "assembly_ok_rate", "token_rate"):
            if cap.get(k) is not None:
                try:
                    rates.append(float(cap[k]))
                except Exception:
                    pass
        if rates:
            overall = int(round(100 * sum(rates) / len(rates)))
        domains = [
            ("Geometry OK (token+STL)", cap.get("geometry_ok_rate")),
            ("Single solid OK", cap.get("single_solid_ok_rate")),
            ("Assembly OK", cap.get("assembly_ok_rate")),
            ("Token rate", cap.get("token_rate")),
        ]
        for name, rate in domains:
            if rate is None:
                continue
            try:
                pct = int(round(100 * float(rate)))
            except Exception:
                continue
            domain_bars += (
                f'<div class="op-meter"><div class="op-meter-lab"><span>{html.escape(name)}</span>'
                f'<span class="mono">{pct}</span></div>'
                f'<div class="op-meter-track"><div class="op-meter-fill" style="--w:{pct}%"></div></div></div>'
            )
    overall_html = ""
    if overall is not None:
        overall_html = (
            f'<div class="op-card bench-hero"><div class="bench-score">{overall}</div>'
            f'<div><h2 style="margin:0">Overall capability</h2>'
            f'<p class="note">Weighted mean of delivered host-token rates '
            f'(n={html.escape(str(cap.get("n_handoffs")))} handoffs).</p>'
            f'<div class="op-meter-track tall"><div class="op-meter-fill" style="--w:{overall}%"></div></div>'
            f'</div></div>'
            f'<div class="op-card"><h2>Capability domains</h2>{domain_bars or "<p class=note>No domain rates</p>"}</div>'
        )

    body = f"""
<div class="op-page-head"><div>
  <h1>Benchmark</h1>
  <p class="op-lead">Capability scorecard from delivered host-tokened exports and MVP gates.</p>
</div></div>
{overall_html}
<div class="op-card">
  {cap_html or "<p class='note'>No capability report yet — run <code>python scripts/run_benchmark.py --from-exports</code>.</p>"}
</div>
<div class="op-card">
  <h2>MVP scorecard {f"(n={sc.get('n')})" if sc else ""}</h2>
  {table}
</div>
{detail}
<div class="op-card">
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
    return _console_shell(body, active="benchmark", title="TrueSolids — Benchmark")


def _gallery_page(run: str = None) -> bytes:
    """Product gallery: curated showcase by default; ?run= for lab full dumps."""
    run = (run or "").strip()
    # Default product surface — curated investor showcase
    if run in ("", "showcase", "product", "work"):
        items = _load_showcase()
        body = f"""

<div class="filter-row op-chips gallery-filters">
  <button type="button" class="active" data-filter="all">all</button>
  <button type="button" data-filter="single_solid">single</button>
  <button type="button" data-filter="assembly">assembly</button>
  <button type="button" data-filter="custom">custom</button>
  <button type="button" data-filter="joints">joints</button>
</div>
<div class="work-grid gallery-grid">{_showcase_cards_html(items)}</div>
"""
        return _console_shell(body, active="gallery", title="TrueSolids — Gallery", wide=True, viewer=True)

    paths = []
    title = "Render gallery"
    if run in ("current", "live", "latest"):
        rid = _resolve_focus_run_id(None)
        paths = _renders_for_run(run_id=rid) if rid else []
        title = f"Gallery — {rid or 'no focused run'}"
        run = rid or "current"
    else:
        paths = _all_run_renders(run_label=run)
        title = f"Gallery — {run}"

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
<div class="lab-banner">Lab gallery — full per-run PNG dump</div>
<h1>{html.escape(title)}</h1>
<p class="note">{len(paths)} image(s) · click any to open lightbox (← → Esc)</p>
<div class="card" style="margin-bottom:16px">
  <p class="note" style="margin:0"><b>Runs:</b>
  <a href="/gallery">showcase</a> · <a href="/gallery?run=current">current</a> · {folder_links}</p>
</div>
{grid}
<p class="note" style="margin-top:16px"><a href="/board">← live board</a> · <a href="/status">focused live</a></p>
"""
    return _console_shell(body, active="gallery", title="TrueSolids — Gallery", wide=True)


def _board_page() -> bytes:
    """Live multi-run board — concurrent runs + activity feed (newest-first friendly)."""
    body = f"""
<div class="board-layout board-layout-v2">
  <div class="op-card board-list-card">
    <div class="op-card-h"><h2>Runs</h2></div>
    <div id="board-runs" class="board-runs">
      <p class="note">Loading…</p>
    </div>
  </div>
  <div class="op-card board-detail-card">
    <div class="op-card-h">
      <div>
        <h2>Activity</h2>
        <p class="note" id="board-focus-meta" style="margin:4px 0 0"></p>
      </div>
      <div class="board-detail-actions">
        <span class="mono note" id="board-focus-id"></span>
        <a class="op-link" id="board-open-live" href="/run">Live →</a>
        <a class="op-link" id="board-open-result" href="/runs">Result →</a>
      </div>
    </div>
    <div class="board-activity-tools" id="board-activity-tools" hidden>
      <div class="board-activity-filters" role="group" aria-label="Filter steps">
        <button type="button" class="board-act-chip is-active" data-act-filter="all">All</button>
        <button type="button" class="board-act-chip" data-act-filter="pass">PASS</button>
        <button type="button" class="board-act-chip" data-act-filter="fail">FAIL</button>
        <button type="button" class="board-act-chip" data-act-filter="error">error</button>
      </div>
      <div class="board-activity-nav">
        <button type="button" class="board-act-chip" id="board-act-order" title="Toggle step order">Newest first</button>
        <button type="button" class="btn board-act-btn" id="board-act-latest" title="Jump to latest step">Latest</button>
        <button type="button" class="btn board-act-btn secondary" id="board-act-oldest" title="Jump to first step">Oldest</button>
      </div>
    </div>
    <div class="board-activity-wrap">
      <div id="board-activity" class="board-activity">
        <p class="note">Select a run</p>
      </div>
      <button type="button" class="board-jump-latest" id="board-jump-latest" hidden>
        ↓ Jump to latest
      </button>
    </div>
  </div>
</div>
<script>
window.__FORGECAD_BOARD__ = true;
window.__TRUESOLIDS_BOARD__ = true;
window.__TRUESOLIDS_TEMPORAL_UI__ = {json.dumps(_temporal_ui_url())};
window.__TRUESOLIDS_TEMPORAL_NS__ = {json.dumps(os.environ.get("TEMPORAL_NAMESPACE", "default"))};
</script>
"""
    return _console_shell(body, active="board", title="TrueSolids — Live Board", wide=True)


# ----------------------------------------------------------------- run drivers
def _runs_page() -> bytes:
    """Full history — same row schema as Dashboard top-3 (Design · Verdict · Tokens · Cost · Duration · When)."""
    user = getattr(_TLS, "user", None) or {}
    uname = (user.get("username") or "default").strip()
    try:
        import user_dashboard as ud
        hist = ud.list_history_rows(uname, limit=200)
    except Exception as e:
        return _console_shell(
            f"<p class='note'>History unavailable: {html.escape(str(e))}</p>",
            active="runs", title="TrueSolids — History")
    rows = hist.get("rows") or []
    n = len(rows)
    if not rows:
        body = (
            f'<div class="op-toolbar"><span></span>'
            f'<a class="op-cta" href="/studio">+ Start design</a></div>'
            f'<p class="note">No runs recorded yet.</p>'
        )
        return _console_shell(body, active="runs", title="TrueSolids — History")
    body = (
        f'<div class="op-toolbar">'
        f'<p class="note op-toolbar-note">{n} runs</p>'
        f'<a class="op-link" href="/home">← Dashboard</a></div>'
        f'<div class="op-card">{_run_table_html(rows, include_when=True)}</div>'
    )
    return _console_shell(body, active="runs", title="TrueSolids — History", wide=True)


def _synthetic_run_from_live(run_id: str) -> dict | None:
    """When trace_store has no row yet (live Temporal/UI run), build a minimal run dict
    from registry + on-disk exports + tracer events so Full trace never 404s mid-run."""
    if not (run_id or "").strip():
        return None
    reg = None
    try:
        if REGISTRY is not None:
            # Prefer exact id first, then aliases
            reg = REGISTRY.get(run_id)
            if not reg:
                for a in _resolve_trace_run_ids(run_id):
                    reg = REGISTRY.get(a)
                    if reg:
                        break
    except Exception:
        reg = None
    steps = []
    try:
        steps = _trace_steps(run_id, limit=5) or []
    except Exception:
        steps = []
    # Tracer in-memory/db events (host BVR timeline) even when JSONL not linked yet
    n_events = 0
    try:
        from temporal_harness import tracer as _tr
        n_events = len(_tr.recent_events(run_id, limit=5) or [])
    except Exception:
        n_events = 0
    # Any export folder for this id?
    export_paths = []
    try:
        for a in _resolve_trace_run_ids(run_id):
            d = EXPORTS / a
            if d.is_dir():
                for p in sorted(d.glob("*"), key=lambda q: q.stat().st_mtime, reverse=True):
                    if p.is_file() and p.suffix.lower() in (".stl", ".step", ".stp", ".json", ".py"):
                        try:
                            export_paths.append(str(p.relative_to(ROOT)))
                        except ValueError:
                            export_paths.append(str(p))
            if export_paths:
                break
    except Exception:
        pass
    # Always succeed if registry knows this run (even empty exports / still designing)
    if not reg and not steps and not export_paths and not n_events:
        return None
    # Prefer registry status; if only exports exist, treat as finished (gallery/history click)
    st = str((reg or {}).get("status") or "").lower()
    if not st:
        st = "done" if export_paths else ("running" if n_events or steps else "unknown")
    prompt = str((reg or {}).get("prompt") or (reg or {}).get("title") or run_id)
    title = prompt[:80] if prompt else str(run_id)
    # Prefer title from handoff when available
    try:
        for ep in export_paths:
            if str(ep).endswith(".handoff.json"):
                hp = _resolve_repo_file(ep) or (ROOT / str(ep).lstrip("/"))
                if hp and Path(hp).is_file():
                    h = json.loads(Path(hp).read_text(encoding="utf-8"))
                    if h.get("title"):
                        title = str(h.get("title"))[:80]
                    if h.get("prompt") and not (reg or {}).get("prompt"):
                        prompt = str(h.get("prompt"))
                break
    except Exception:
        pass
    outcome = "running"
    final_verdict = None
    if st in ("done", "accepted", "completed"):
        outcome = "accepted"
        final_verdict = "PASS" if export_paths else "accepted"
    elif st in ("failed", "error"):
        outcome = "failed"
        final_verdict = "FAIL"
    elif st == "cancelled":
        outcome = "cancelled"
    plan = None
    try:
        plan = _load_run_plan(run_id)
    except Exception:
        plan = None
    return {
        "run_id": run_id,
        "title": (plan or {}).get("title") if isinstance(plan, dict) and (plan or {}).get("title") else title,
        "prompt": prompt,
        "final_verdict": final_verdict,
        "outcome": outcome,
        "trust_tier": "needs_review" if outcome == "accepted" else "—",
        "assembly_kind": (plan or {}).get("assembly_kind") if isinstance(plan, dict) else "—",
        "prompt_tokens": int((reg or {}).get("prompt_tokens") or 0),
        "completion_tokens": int((reg or {}).get("completion_tokens") or 0),
        "est_cost": (reg or {}).get("est_cost"),
        "duration_s": (reg or {}).get("duration_s"),
        "num_build_iterations": len(steps) or n_events or None,
        "export_paths": export_paths,
        "plan_json": plan if isinstance(plan, dict) else None,
        "cadquery_code": None,
        "_live_fallback": True,
        "_live_status": st,
    }


def _run_detail_page(run_id) -> bytes:
    """History / live artifact theater: 3D + renders + plan + CadQuery + agent steps.

    Uses trace_store when available; falls back to registry + live trace steps for
    in-flight Temporal/UI runs that are not ingested yet (so Full trace never 404s).
    """
    run = None
    try:
        run = _get_run_by_any_id(run_id)
    except Exception as e:
        # still try live fallback below
        store_err = str(e)
    else:
        store_err = None
    if not run:
        run = _synthetic_run_from_live(run_id)
    if not run:
        msg = f"no run {html.escape(str(run_id))}"
        if store_err:
            msg += f" <span class='note'>({html.escape(store_err)})</span>"
        rid_q = urllib.parse.quote(str(run_id or ""))
        return _console_shell(
            f"<h1>Run</h1><p class='err'>{msg}</p>"
            f"<p><a class='btn' href='/board?run={rid_q}'>Open on Live board</a> "
            f"<a class='btn' href='/run?run={rid_q}'>Result theater</a> "
            f"<a href='/runs'>&larr; History</a></p>",
            active="runs", title="TrueSolids — Run")

    rid = urllib.parse.quote(str(run_id))
    title = str(run.get("title") or "Run")
    prompt = str(run.get("prompt") or "")
    toks = (run.get("prompt_tokens") or 0) + (run.get("completion_tokens") or 0)
    verdict = str(run.get("final_verdict") or run.get("outcome") or "—")
    trust = str(run.get("trust_tier") or "—")
    kind = str(run.get("assembly_kind") or "—")
    vu = verdict.upper()
    import user_dashboard as _ud
    # Live status pills: running uses distinct "live" class
    live_st = str(run.get("_live_status") or "").lower()
    if live_st in ("running", "queued", "quiet") or (vu in ("RUNNING", "—") and run.get("_live_fallback")):
        pill = "live"
        if not run.get("final_verdict"):
            verdict = live_st or "running"
    else:
        pill = _ud.verdict_pill_class(verdict)
    trust_pill = "ok" if trust in ("certified", "pass") else (
        "warn" if "review" in trust.lower() or trust == "needs_review" else "warn")
    toks_s = _ud.fmt_tokens(toks)
    cost_s = _ud.fmt_cost(run.get("est_cost"))
    dur_s = _ud.fmt_duration(run.get("duration_s"))
    iters = run.get("num_build_iterations")
    iters_s = str(iters) if iters is not None else "—"
    # Agent step timeline (works for live + historical)
    try:
        trace_html = _trace_html(_trace_steps(run_id, limit=200))
    except Exception:
        trace_html = ""
    live_banner = ""
    if run.get("_live_fallback"):
        live_st_for_banner = str(run.get("_live_status") or "").lower()
        outcome_l = str(run.get("outcome") or "").lower()
        # Only claim "in-progress" when the run is actually live; finished disk reconstructions
        # (gallery / history clicks) use a quieter note or none.
        if live_st_for_banner in ("running", "queued", "quiet") or outcome_l in ("running",):
            live_banner = (
                "<div class='banner t'>Live / in-progress run — not yet fully ingested into "
                "history store. Showing registry status, exports on disk, and agent steps.</div>"
            )
        elif not run.get("final_verdict") and run.get("export_paths"):
            live_banner = (
                "<div class='banner t'>Reconstructed from exports on disk "
                "(not fully ingested into history store). 3D and files below are real.</div>"
            )

    # STL + downloads from export_paths (may be list or JSON string)
    stl_url = ""
    dl_links = []
    eps = run.get("export_paths") or []
    if isinstance(eps, str):
        try:
            eps = json.loads(eps)
        except Exception:
            eps = [eps] if eps else []
    resolved_files = []
    seen_files = set()
    for ep in eps:
        p = _resolve_repo_file(str(ep))
        if p is None:
            continue
        key = str(p)
        if key in seen_files:
            continue
        seen_files.add(key)
        resolved_files.append(p)
    # Disk fallback: ONLY folders that belong to this run (never EXPORTS root → no cross-run STL).
    if not any(p.suffix.lower() == ".stl" for p in resolved_files):
        for a in _resolve_trace_run_ids(run_id):
            folder = EXPORTS / a
            if not folder.is_dir():
                continue
            try:
                outs = sorted(folder.glob("output_*.stl"), key=lambda q: q.stat().st_mtime, reverse=True)
                bests = sorted(folder.glob("besteffort_*.stl"), key=lambda q: q.stat().st_mtime, reverse=True)
                any_stl = sorted(folder.glob("*.stl"), key=lambda q: q.stat().st_mtime, reverse=True)
                for p in outs + bests + any_stl:
                    if not p.is_file():
                        continue
                    key = str(p.resolve())
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    resolved_files.append(p.resolve())
            except Exception:
                pass
            if any(p.suffix.lower() == ".stl" for p in resolved_files):
                break
        # Alias substring match on folder names — require long needles to avoid collisions
        if not any(p.suffix.lower() == ".stl" for p in resolved_files):
            try:
                for a in _run_id_aliases(run_id):
                    if len(a) < 12:
                        continue
                    for d in EXPORTS.iterdir():
                        if d.is_dir() and a in d.name:
                            for p in sorted(d.glob("*.stl"), key=lambda q: q.stat().st_mtime, reverse=True):
                                if p.is_file():
                                    key = str(p.resolve())
                                    if key not in seen_files:
                                        seen_files.add(key)
                                        resolved_files.append(p.resolve())
                            break
            except Exception:
                pass
    for p in resolved_files:
        rel_s = _rel_under_root(p)
        if not rel_s:
            continue
        if p.suffix.lower() == ".stl" and not stl_url:
            stl_url = _asset_url(rel_s)
        label = p.suffix.upper().lstrip(".") or p.name
        if p.name.startswith("besteffort_"):
            label = f"{label} · besteffort"
        elif p.name.startswith("output_"):
            label = f"{label} · final"
        elif p.name.startswith("."):
            label = p.name  # e.g. .pipeline_state.json
        dl_links.append(
            f'<a class="gallery-act" href="/download?path={urllib.parse.quote(rel_s)}" download>'
            f'{html.escape(label)} · {html.escape(p.name[:40])}</a>')

    # Renders
    imgs_html = ""
    safe = _safe_label(title)
    img_paths = []
    for stem in (f"output_{safe}", f"besteffort_{safe}"):
        hits = sorted(RENDERS.rglob(f"{stem}.png"), key=lambda q: q.stat().st_mtime, reverse=True)
        if hits:
            img_paths.append(hits[0])
    if not img_paths:
        try:
            for a in _resolve_trace_run_ids(run_id):
                rdir = RENDERS / a
                if rdir.is_dir():
                    for p in sorted(rdir.glob("*.png"), key=lambda q: q.stat().st_mtime, reverse=True)[:6]:
                        img_paths.append(p)
                if img_paths:
                    break
        except Exception:
            pass
    if not img_paths:
        try:
            for p in sorted(RENDERS.rglob("*.png"), key=lambda q: q.stat().st_mtime, reverse=True)[:8]:
                if str(run_id)[:12] in str(p) or safe[:12] in p.name:
                    img_paths.append(p)
                    if len(img_paths) >= 4:
                        break
        except Exception:
            pass
    if img_paths:
        imgs_html = '<div class="history-renders imgs" data-gallery>'
        for fp in img_paths[:6]:
            rel = _render_url(fp)
            imgs_html += f"<img src='/render?path={rel}' alt='{html.escape(fp.name)}' loading='lazy'>"
        imgs_html += "</div>"

    plan = run.get("plan_json")
    if isinstance(plan, dict):
        plan_pre = html.escape(json.dumps(plan, indent=2, default=str)[:50000])
        plan_panel = (
            f'<details class="review-panel history-panel">'
            f'<summary>Geometry plan</summary>'
            f'<pre class="review-pre history-pre">{plan_pre}</pre>'
            f'</details>'
        )
    else:
        plan_panel = (
            f'<details class="review-panel history-panel">'
            f'<summary>Geometry plan</summary>'
            f'<pre class="review-pre note">No plan JSON stored for this run.</pre>'
            f'</details>'
        )

    code = run.get("cadquery_code")
    if code and str(code).strip():
        code_panel = (
            f'<details class="review-panel history-panel" open>'
            f'<summary>CadQuery</summary>'
            f'<pre class="review-pre history-pre">{html.escape(str(code)[:60000])}</pre>'
            f'</details>'
        )
    else:
        code_panel = (
            f'<details class="review-panel history-panel" open>'
            f'<summary>CadQuery</summary>'
            f'<pre class="review-pre" data-load-url="/cqscript?run_id={rid}">loading…</pre>'
            f'</details>'
        )
    json_panel = (
        f'<details class="review-panel history-panel">'
        f'<summary>Handoff JSON</summary>'
        f'<pre class="review-pre" data-load-url="/handoff?run_id={rid}">loading…</pre>'
        f'</details>'
    )

    # Mounted by forgecad.js on DOMContentLoaded (viewer.js loads first) — no inline race
    stl_host = (
        f'<div class="history-viewer">'
        f'<div class="gallery-toolbar history-view-modes" role="toolbar" aria-label="View mode">'
        f'<button type="button" class="gallery-mode active" data-mode="solid" data-history-mode="solid">Solid</button>'
        f'<button type="button" class="gallery-mode" data-mode="wireframe" data-history-mode="wireframe">Wireframe</button>'
        f'<button type="button" class="gallery-mode" data-mode="xray" data-history-mode="xray">X-ray</button>'
        f'</div>'
        f'<div id="history-stl" class="stl-viewer-host history-stl" data-stl="{html.escape(stl_url)}" data-mode="solid">'
        f'<div class="stl-viewer-loading">'
        f'{"Loading 3D model…" if stl_url else "No STL export for this run"}</div></div>'
        f'</div>'
    )

    chips = (
        f'<span class="op-pill {pill}">{html.escape(verdict)}</span> '
        f'<span class="op-pill {trust_pill}">{html.escape(trust)}</span>'
    )

    body = f"""
{live_banner}
<article class="op-card history-detail-card review-card">
  <div class="review-card-head history-detail-head">
    <div>
      <h2 class="review-title">{html.escape(title)}</h2>
      <p class="note review-prompt">{html.escape(prompt[:180])}</p>
    </div>
    <div class="history-head-meta">
      <div class="review-chips">{chips}</div>
      <a class="op-link" href="/run?run={rid}">Result →</a>
      <a class="op-link" href="/board?run={rid}">Board →</a>
      <a class="op-link" href="/runs">← History</a>
    </div>
  </div>
  <div class="history-theater">
    <div class="history-main">
      {stl_host}
      {imgs_html}
    </div>
    <aside class="history-side">
      <div class="history-side-h">Run metrics</div>
      <div class="mem-fields history-metrics">
        <div><span class="mem-k">tokens</span><b class="mono">{html.escape(toks_s)}</b></div>
        <div><span class="mem-k">cost</span><b class="mono">{html.escape(cost_s)}</b></div>
        <div><span class="mem-k">duration</span><b class="mono">{html.escape(dur_s)}</b></div>
        <div><span class="mem-k">iters</span><b class="mono">{html.escape(iters_s)}</b></div>
        <div><span class="mem-k">kind</span><b>{html.escape(kind)}</b></div>
        <div><span class="mem-k">trust</span><b>{html.escape(trust)}</b></div>
      </div>
      <div class="history-side-h" style="margin-top:16px">Exports</div>
      <div class="gallery-actions history-dls">
        {"".join(dl_links) or '<span class="note">No downloads</span>'}
      </div>
      <div class="history-side-h" style="margin-top:16px">Inspect</div>
      <div class="gallery-actions">
        <button type="button" class="gallery-act cns-view-file" data-file-url="/cqscript?run_id={rid}"
          data-file-name="{html.escape(title)}.cq.py">View CadQuery</button>
        <button type="button" class="gallery-act cns-view-file" data-file-url="/handoff?run_id={rid}"
          data-file-name="{html.escape(title)}.handoff.json">View JSON</button>
        <a class="gallery-act" href="/board?run={rid}">Live board</a>
      </div>
    </aside>
  </div>
</article>
<div class="op-card history-trace-card" style="margin-top:16px">
  <div class="op-card-h"><h2>Agent steps</h2>
    <a class="op-link" href="/board?run={rid}">Open on board →</a></div>
  {trace_html or "<p class='note'>No agent steps yet.</p>"}
</div>
<div class="history-panels">
  {plan_panel}
  {code_panel}
  {json_panel}
</div>
<script>
(function(){{
  function looksLikeHtml(t){{
    var s = (t||'').trim().slice(0, 80).toLowerCase();
    return s.indexOf('<!doctype') === 0 || s.indexOf('<html') === 0;
  }}
  function loadPre(pre){{
    var url = pre.getAttribute('data-load-url');
    if(!url || pre.getAttribute('data-loaded')) return;
    pre.setAttribute('data-loaded','1');
    fetch(url,{{credentials:'same-origin'}}).then(function(r){{
      return r.text().then(function(t){{ return {{ok:r.ok, t:t}}; }});
    }}).then(function(res){{
      var t = res.t || '';
      if(looksLikeHtml(t) || !res.ok){{
        pre.textContent = res.ok ? '(script unavailable)' : (t.slice(0, 500) || '(unavailable)');
        return;
      }}
      pre.textContent = t.slice(0, 40000) || '(empty)';
    }}).catch(function(){{ pre.textContent = '(unavailable)'; }});
  }}
  document.querySelectorAll('pre.review-pre[data-load-url]').forEach(function(pre){{
    var det = pre.closest('details');
    if(det && det.open) loadPre(pre);
    if(det) det.addEventListener('toggle', function(){{ if(det.open) loadPre(pre); }});
  }});
  // Solid / Wireframe / X-ray on history stage (same as gallery)
  var host = document.getElementById('history-stl');
  var tb = document.querySelector('.history-view-modes');
  if(tb && host){{
    tb.addEventListener('click', function(e){{
      var btn = e.target.closest('[data-history-mode]');
      if(!btn) return;
      var mode = btn.getAttribute('data-history-mode') || 'solid';
      tb.querySelectorAll('.gallery-mode').forEach(function(b){{
        b.classList.toggle('active', b === btn);
      }});
      host.setAttribute('data-mode', mode);
      var api = host._stageApi;
      if(api && typeof api.setMode === 'function') api.setMode(mode);
      else if(window.ForgeCADViewer && typeof window.ForgeCADViewer.setMode === 'function')
        window.ForgeCADViewer.setMode(host, mode);
    }});
  }}
}})();
</script>
"""
    return _console_shell(body, active="runs", title=f"TrueSolids — {title}", wide=True, viewer=True)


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
    return _console_shell(f"<h1>Analytics</h1><p>{badges}</p><pre class='box'>" + html.escape(rep) + "</pre>", active="board", title="TrueSolids — Analytics")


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
        dash = (f"<a class='op-link' href='{ui}' target='_blank' rel='noopener'>"
                f"Temporal Web UI ↗</a>")
    else:
        dash = f"<span class='note'>Web UI unreachable · <code>{ui}</code></span>"

    # Recent durable runs — LIVE Temporal server
    dur_html = ""
    try:
        wfs = _list_temporal_workflows(40)
        ns = os.environ.get("TEMPORAL_NAMESPACE", "default")
        ui_base = str(s.get("web_ui_url") or _temporal_ui_url()).rstrip("/")
        items = []
        for wf in wfs:
            wid = wf.get("wid") or ""
            rr = REGISTRY.get(wid) if REGISTRY is not None else None
            label = (rr or {}).get("prompt") or (rr or {}).get("title") or wid
            status = str(wf.get("status") or "?")
            live = status.lower() in ("running", "started")
            wf_link = f"{ui_base}/namespaces/{ns}/workflows/{urllib.parse.quote(str(wid))}"
            items.append(
                f"<tr><td><a href='/run?run={urllib.parse.quote(str(wid))}'>"
                f"{html.escape(str(label)[:60])}</a></td>"
                f"<td><span class='badge {'live' if live else 'on'}'>{html.escape(status)}</span></td>"
                f"<td><code>{html.escape(str(wid))}</code></td>"
                f"<td><a href='{html.escape(wf_link)}' target='_blank' rel='noopener'>Temporal &#8599;</a></td></tr>")
        if items:
            dur_html = ("<div class='op-card'><div class='op-card-h'><h2>Recent durable runs</h2>"
                        f"<a class='op-link' href='/runs'>History →</a></div>"
                        "<div class='tablewrap op-table'><table><tr><th>Run</th><th>Status</th>"
                        "<th>Workflow ID</th><th>Web UI</th></tr>" + "".join(items)
                        + "</table></div></div>")
        else:
            dur_html = ("<div class='op-card'><div class='op-card-h'><h2>Recent durable runs</h2></div>"
                        "<p class='note'>No live workflows. "
                        "<a href='/studio'>Start a design</a>.</p></div>")
    except Exception as e:
        print(f"[ui] durable runs list failed: {e}", flush=True)
        dur_html = ""

    # Compact controls: Start/Stop + Web UI. Health is in badges only (no duplicate KPI cards).
    controls = (
        f"<div class='op-toolbar durability-controls' style='margin:12px 0 16px'>"
        f"<div style='display:flex;flex-wrap:wrap;gap:8px;align-items:center'>{toggle} {dash}</div>"
        f"</div>"
    )
    body = note + badges + controls + dur_html
    wt = _tail(LOGS / "temporal_worker.log")
    stlog = _tail(LOGS / "temporal_server.log")
    if wt:
        body += ("<details class='op-footnote'><summary>Worker log (tail)</summary>"
                 f"<pre class='box'>{html.escape(wt)}</pre></details>")
    if stlog:
        body += ("<details class='op-footnote'><summary>Server log (tail)</summary>"
                 f"<pre class='box'>{html.escape(stlog)}</pre></details>")
    return _console_shell(body, active="temporal", title="TrueSolids — Durability")


def _register_review_from_result(prompt, result, error=None, start_ts=None, run_id=None):
    """After a run finishes, write a review package (Geometry OK ≠ product PASS).

    Renders are taken ONLY from this run's folder (or the result's own render path).
    Never `_recent_renders(start_ts)` — that mixed sibling concurrent runs into the package
    (evidence: phone-stand review listed mouse solid-*.png paths).
    """
    if review_store is None:
        return None
    try:
        rid = (run_id or "").strip() or None
        # Prefer stable review key derived from run_id so Live can re-open the same package
        if rid:
            bare = rid.replace("forgecad-ui-", "") if rid.startswith("forgecad-ui-") else rid
            run_key = f"ui-{bare}"
        else:
            run_key = f"ui-{int(start_ts or time.time())}"
        title = None
        exports = []
        renders = []
        geom = "FAIL"
        checks = []
        trust = "needs_review"
        verdict = None
        log_file = None
        fid_status = None
        fid_notes = None
        fid_missing = []
        auto_final_ok = None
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
            log_file = result.get("log_file")
            fid_status = result.get("fidelity_status") or result.get("form_status")
            fid_notes = result.get("fidelity_notes")
            fid_missing = result.get("fidelity_missing") or []
            auto_final_ok = result.get("auto_final_ok")
        if rid:
            for p in _all_run_renders(run_label=rid)[:24]:
                renders.append(str(p))
        # de-dupe renders + drop any path outside this run's folder when rid is known
        seen = set()
        rend_u = []
        for r in renders:
            if not r or r in seen:
                continue
            if rid:
                try:
                    Path(r).resolve().relative_to((RENDERS / rid).resolve())
                except Exception:
                    # also allow export-adjacent / absolute that still contains the run label
                    if rid not in str(r).replace("\\", "/"):
                        continue
            seen.add(r)
            rend_u.append(r)
        extra = {}
        if error:
            extra["error"] = error
        if auto_final_ok is not None:
            extra["auto_final_ok"] = auto_final_ok
        if result and isinstance(result, dict) and result.get("form_status"):
            extra["form_status"] = result.get("form_status")
        pkg = review_store.build_package_from_run(
            run_key=run_key,
            prompt=prompt,
            title=title,
            geometry_status=geom if not error else "FAIL",
            geometry_checks=checks,
            fidelity_status=fid_status,
            fidelity_notes=fid_notes,
            fidelity_missing=fid_missing,
            trust_tier=trust,
            render_paths=rend_u,
            export_paths=exports,
            log_file=log_file,
            verdict=verdict,
            extra=extra or None,
        )
        return pkg.get("run_key")
    except Exception as e:
        print(f"[ui] review package failed: {e}", file=sys.stderr)
        return None


def _focus_run_if_idle_or_same(rid, **fields):
    """Update legacy global `_RUN` only when it still refers to this run (or is idle).

    Concurrent jobs used to stomp each other on the shared `_RUN` dict — finishing a
    phone-stand job while a mouse job was focused rewrote Live to the wrong prompt.
    """
    with _LOCK:
        cur = _RUN.get("run_id")
        st = _RUN.get("status") or "idle"
        if cur and rid and cur != rid and st in ("running", "queued"):
            return  # another job is the focused Live run; leave it alone
        _RUN.update(**fields)


def _do_run(prompt, established_qa, image_path, run_id=None, user_id="default"):
    """Execute one direct-mode pipeline run. Multi-run safe via run_registry."""
    rid = run_id
    if REGISTRY is not None and not rid:
        try:
            rec = REGISTRY.create(prompt, user_id=user_id, mode="direct",
                                  reference_image=image_path or None)
            rid = rec["run_id"]
        except RuntimeError as e:
            with _LOCK:
                _RUN.update(status="failed", error=str(e), prompt=prompt)
            return
    start_ts = time.time()
    if REGISTRY is not None and rid:
        REGISTRY.update(rid, status="running", mode="direct", start_ts=start_ts)
    # Claim focused Live view for this run (new starts are allowed to take focus)
    with _LOCK:
        _RUN.update(status="running", result=None, error=None, prompt=prompt,
                    log=[], start_ts=start_ts, mode="direct", workflow_id=None,
                    review_key=None, run_id=rid)
    _TLS.run_id = rid
    # Per-thread env for THIS run only — never process-global when concurrent
    # (MCP children still get geom_env copies from orchestrator).
    os.environ["FORGECAD_RUN_LABEL"] = rid or f"direct-{int(time.time())}"
    os.environ["FORGECAD_RUN_ID"] = os.environ["FORGECAD_RUN_LABEL"]
    if user_id:
        os.environ["FORGECAD_USER_ID"] = user_id
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout = sys.stderr = _Tee(old_out, run_id=rid)
    result = None
    err = None
    try:
        result = orchestrator.run_pipeline(
            prompt, established_qa,
            reference_image_path=image_path or None,
            run_label=rid,
        )
        _focus_run_if_idle_or_same(rid, status="done", result=result, error=None)
        if REGISTRY is not None and rid:
            lf = result.get("log_file") if isinstance(result, dict) else None
            REGISTRY.update(rid, status="done", result=result, error=None, log_file=lf)
    except orchestrator.PipelineError as e:
        err = str(e)
        _focus_run_if_idle_or_same(rid, status="failed", error=err)
        if REGISTRY is not None and rid:
            REGISTRY.update(rid, status="failed", error=err)
            if getattr(e, "log_file", None):
                REGISTRY.update(rid, log_file=e.log_file)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        _focus_run_if_idle_or_same(rid, status="failed", error=err)
        if REGISTRY is not None and rid:
            REGISTRY.update(rid, status="failed", error=err)
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        try:
            del _TLS.run_id
        except Exception:
            pass
        rk = _register_review_from_result(
            prompt, result, error=err, start_ts=start_ts, run_id=rid)
        if rk:
            _focus_run_if_idle_or_same(rid, review_key=rk)
            if REGISTRY is not None and rid:
                REGISTRY.update(rid, review_key=rk)
        _ingest_quietly()


def _ingest_quietly():
    """Fold artifacts into the SQLite trace store. Fail-open: never raises into the run thread."""
    try:
        from temporal_harness import ingest
        ingest.ingest_all()
    except Exception:
        pass


def _apply_temporal_result(res, run_id=None):
    """Map a finished ForgeCADRunWorkflow result onto _RUN (+ registry). PURE + offline-testable."""
    build = (res or {}).get("build") or {}
    export = (res or {}).get("export") or {}
    err = None
    resu = None
    # Soft-fail workflows return ok=False at top level after finalize (no WorkflowFailureError)
    top_ok = (res or {}).get("ok")
    if build.get("ok"):
        resu = build.get("result") or {"ok": True}
        if isinstance(resu, dict) and export:
            resu = {**resu, "export_finalize": export}
        st = "done"
        _focus_run_if_idle_or_same(run_id, status="done", result=resu, error=None)
    else:
        raw = str(
            build.get("error")
            or (res or {}).get("error")
            or "the durable run did not complete cleanly"
        )
        err = _humanize_temporal_error(raw)
        # Attach export note so user knows besteffort may exist
        files = export.get("files") if isinstance(export, dict) else None
        if files:
            err = (err + f" Artifacts on disk: exports/{run_id or ''}/ "
                   f"({', '.join(str(f) for f in files[:8])}).")
        elif run_id:
            err = err + f" Check renders/{run_id}/ and exports/{run_id}/ for partial output."
        st = "failed"
        _focus_run_if_idle_or_same(run_id, status="failed", error=err,
                                   result={"ok": False, "export_finalize": export} if export else None)
    if REGISTRY is not None and run_id:
        if st == "done":
            lf = resu.get("log_file") if isinstance(resu, dict) else None
            REGISTRY.update(run_id, status="done", result=resu, error=None, log_file=lf)
        else:
            REGISTRY.update(run_id, status="failed", error=err)


def _await_temporal_result(workflow_id):
    """Block until Temporal finishes OR disk shows finalized PASS.

    Polls describe + disk every few seconds so a long RLM does not depend on a single
    50-minute wait_for that marks the UI failed while Temporal is still healthy.
    """
    import asyncio
    from temporalio.client import Client
    _, _, addr = _temporal_grpc_addr()
    ns = os.environ.get("TEMPORAL_NAMESPACE", "default")
    deadline = time.time() + 3 * 60 * 60  # 3h hard ceiling (budget is money/tokens)

    async def _go():
        client = await Client.connect(addr, namespace=ns)
        handle = client.get_workflow_handle(workflow_id)
        while time.time() < deadline:
            # Disk finished first (host_finalize wrote exports) — UI can complete without result()
            disk = _disk_run_snapshot(workflow_id)
            if disk.get("phase") == "finalized" or disk.get("has_final_export"):
                return {
                    "ok": True,
                    "build": {
                        "ok": True,
                        "result": {
                            "ok": True,
                            "title": disk.get("title"),
                            "verdict": "PASS",
                            "geometry_status": "PASS",
                            "trust_tier": "needs_review",
                            "log_file": disk.get("log_file"),
                            "exports": [
                                str(EXPORTS / workflow_id / n)
                                for n in (disk.get("exports") or [])
                                if n.startswith("output_")
                            ],
                            "phase": "finalized",
                        },
                    },
                    "export": {"ok": True, "files": disk.get("exports") or []},
                    "from_disk": True,
                }
            try:
                desc = await handle.describe()
                status = getattr(getattr(desc, "status", None), "name", None) or str(
                    getattr(desc, "status", ""))
                su = str(status).upper()
                if "RUNNING" in su or su in ("CONTINUED_AS_NEW", ""):
                    await asyncio.sleep(4.0)
                    continue
                # Terminal — fetch result (may raise WorkflowFailureError)
                return await handle.result()
            except Exception as e:
                msg = str(e).lower()
                if "not found" in msg or "notfound" in msg or "unknown workflow" in msg:
                    # Last chance disk
                    disk = _disk_run_snapshot(workflow_id)
                    if disk.get("has_final_export") or disk.get("phase") == "finalized":
                        return {
                            "ok": True,
                            "build": {"ok": True, "result": {
                                "ok": True, "title": disk.get("title"),
                                "verdict": "PASS", "geometry_status": "PASS",
                                "exports": disk.get("exports"), "phase": "finalized",
                            }},
                            "from_disk": True,
                        }
                    raise RuntimeError(
                        f"workflow {workflow_id!r} not found on {addr} (namespace={ns}). "
                        f"Usually dual Temporal stacks. Use one stack only."
                    ) from e
                # Other errors: if disk PASS, still succeed
                disk = _disk_run_snapshot(workflow_id)
                if disk.get("has_final_export") or disk.get("phase") == "finalized":
                    return {
                        "ok": True,
                        "build": {"ok": True, "result": {
                            "ok": True, "title": disk.get("title"),
                            "verdict": "PASS", "geometry_status": "PASS",
                            "phase": "finalized",
                        }},
                        "from_disk": True,
                    }
                raise
        # Deadline: disk or fail
        disk = _disk_run_snapshot(workflow_id)
        if disk.get("has_final_export") or disk.get("phase") == "finalized":
            return {
                "ok": True,
                "build": {"ok": True, "result": {
                    "ok": True, "title": disk.get("title"),
                    "verdict": "PASS", "geometry_status": "PASS", "phase": "finalized",
                }},
                "from_disk": True,
            }
        raise TimeoutError(
            f"workflow {workflow_id} still open after 3h watcher ceiling; "
            f"check Temporal UI and exports/{workflow_id}/"
        )

    return asyncio.run(_go())


def _watch_temporal(prompt, workflow_id, user_id="default"):
    """Watcher for a durable Temporal run — updates registry + legacy _RUN for the focused run."""
    rid = workflow_id
    if REGISTRY is not None:
        existing = REGISTRY.get(rid)
        if not existing:
            try:
                REGISTRY.create(prompt, user_id=user_id, mode="temporal", workflow_id=rid)
            except RuntimeError:
                pass
        REGISTRY.update(rid, status="running", mode="temporal", workflow_id=rid)
        REGISTRY.append_log(rid, f"[temporal] workflow {workflow_id} submitted; awaiting result.")
    start_ts = time.time()
    with _LOCK:
        _RUN.update(status="running", result=None, error=None, prompt=prompt,
                    log=[f"[temporal] workflow {workflow_id} submitted; awaiting result. "
                         f"Live build trace + renders appear below; full worker stdout is in "
                         f"logs/temporal_worker.log."],
                    start_ts=start_ts, mode="temporal", workflow_id=workflow_id,
                    review_key=None, run_id=rid)
    if REGISTRY is not None:
        REGISTRY.update(rid, start_ts=start_ts)
    _TLS.run_id = rid
    err = None
    result = None
    try:
        res = _await_temporal_result(workflow_id)
        _apply_temporal_result(res, run_id=rid)
        if REGISTRY is not None:
            rec = REGISTRY.get(rid) or {}
            result = rec.get("result")
            err = rec.get("error")
        else:
            with _LOCK:
                result = _RUN.get("result")
                err = _RUN.get("error")
    except Exception as e:
        raw = f"{type(e).__name__}: {e}"
        err = _humanize_temporal_error(raw)
        if err == raw:
            err = (f"Temporal watch failed ({raw}); the workflow may still have produced "
                   f"artifacts — check History and the Temporal Web UI.")
        _focus_run_if_idle_or_same(rid, status="failed", error=err)
        if REGISTRY is not None and rid:
            REGISTRY.update(rid, status="failed", error=err)
    finally:
        try:
            del _TLS.run_id
        except Exception:
            pass
        rk = _register_review_from_result(
            prompt, result, error=err, start_ts=start_ts, run_id=rid)
        if rk:
            _focus_run_if_idle_or_same(rid, review_key=rk)
            if REGISTRY is not None and rid:
                REGISTRY.update(rid, review_key=rk)
        _ingest_quietly()


_WATCHERS: dict = {}  # workflow_id -> Thread


def _start_watch_thread(prompt, workflow_id, user_id="default"):
    """Spawn Temporal watcher daemon for one workflow (multi-run: one thread per workflow).

    Idempotent: if a watcher for this workflow_id is already alive, do not start another.
    """
    global _WATCH_THREAD
    existing = _WATCHERS.get(workflow_id)
    if existing is not None and existing.is_alive():
        return existing
    t = threading.Thread(
        target=_watch_temporal, args=(prompt, workflow_id, user_id),
        name=f"watch-{workflow_id[-12:]}", daemon=True,
    )
    _WATCHERS[workflow_id] = t
    _WATCH_THREAD = t  # last watcher (compat)
    t.start()
    return t


def _reattach_temporal_watchers():
    """On UI boot: reattach watchers for active Temporal runs from persisted registry + disk.

    Without this, a UI restart leaves Temporal finishing while Live stays forever 'running'
    and the old STALLED banner appears.
    """
    try:
        if REGISTRY is None:
            return
        # Registry active temporal
        for rec in REGISTRY.list_runs(limit=30):
            if not str(rec.get("mode") or "").startswith("temporal"):
                continue
            if rec.get("status") not in ("running", "queued", "quiet"):
                continue
            wid = rec.get("workflow_id") or rec.get("run_id")
            if not wid:
                continue
            _start_watch_thread(rec.get("prompt") or wid, wid, rec.get("user_id") or "default")
        # Disk: export dirs with no terminal registry row but mid-flight state
        try:
            for d in EXPORTS.iterdir():
                if not d.is_dir() or not d.name.startswith("forgecad-ui-"):
                    continue
                rid = d.name
                rec = REGISTRY.get(rid)
                st_path = d / ".pipeline_state.json"
                phase = None
                if st_path.is_file():
                    try:
                        phase = json.loads(st_path.read_text(encoding="utf-8")).get("phase")
                    except Exception:
                        phase = None
                if phase == "finalized" or any(d.glob("output_*.stl")):
                    REGISTRY.ensure(rid, mode="temporal", status="running",
                                    prompt=rid, phase=phase)
                    _reconcile_run(rid)
                    continue
                if phase in ("rlm_done",) or st_path.is_file():
                    if not rec or rec.get("status") in ("running", "queued", "quiet", None):
                        REGISTRY.ensure(rid, mode="temporal", status="running",
                                        prompt=rid, phase=phase)
                        _start_watch_thread(rid, rid, "default")
        except Exception:
            pass
    except Exception as e:
        print(f"[ui] reattach watchers skipped: {e}", file=sys.stderr)


def _run_is_busy() -> bool:
    """True when we cannot accept another run (at concurrent capacity).

    Multi-run: capacity from FORGECAD_MAX_CONCURRENT_RUNS via REGISTRY.
    Always prunes ghost actives first (Live can show done while ghosts still block).
    """
    if REGISTRY is not None:
        try:
            REGISTRY.prune_stale_active(force_clear_abandoned=True)
        except Exception:
            pass
        return not REGISTRY.can_start()
    with _LOCK:
        status = _RUN.get("status")
        mode = _RUN.get("mode") or ""
    if status != "running":
        return False
    if mode.startswith("temporal"):
        t = _WATCH_THREAD
        return bool(t is not None and t.is_alive())
    return True


def _capacity_error_html() -> str:
    """Explain *who* blocks capacity — Live 'done' rows are not the same as registry slots."""
    cap = REGISTRY.max_concurrent() if REGISTRY else 1
    blockers = []
    try:
        blockers = REGISTRY.blocking_runs() if REGISTRY else []
    except Exception:
        blockers = []
    rows = "".join(
        f"<li><code>{html.escape(str(b.get('run_id')))}</code> · "
        f"{html.escape(str(b.get('status')))} · "
        f"{html.escape(str(b.get('prompt') or '')[:80])} "
        f"<span class='note'>({html.escape(str(b.get('age_s')))}s old)</span></li>"
        for b in blockers
    ) or "<li class='note'>(no active rows after prune — retry)</li>"
    return f"""
<div class="section-card">
  <h1 class="err">At concurrent capacity ({cap})</h1>
  <p>The lobby is full of <b>registry slots</b>, not necessarily live CAD work.
  Live can show jobs as <b>done</b> while ghost <code>running</code>/<code>queued</code>
  tickets still sit in <code>sessions/ui_runs.json</code> and block new designs.</p>
  <p><b>Slots holding capacity now:</b></p>
  <ul>{rows}</ul>
  <p class="note">
    <a href="/board">Open Live board</a> ·
    <a href="/api/runs">JSON /api/runs</a> ·
    Clear ghosts: <code>./scripts/forgecad runs clear</code>
    or <form method="POST" action="/api/runs/clear-stale" style="display:inline">
      <button type="submit" class="secondary">Clear abandoned slots</button>
    </form>
  </p>
  <p class="note">Or raise <code>FORGECAD_MAX_CONCURRENT_RUNS</code> (only if you truly need more parallel jobs).</p>
</div>
"""


def _runs_api_list(user_id=None):
    if REGISTRY is None:
        return {"runs": [], "active": 0, "max_concurrent": 1}
    runs = REGISTRY.list_runs(user_id=user_id, limit=50)
    # strip heavy result blobs for list view
    slim = []
    for r in runs:
        hint = ""
        try:
            if usage_live and r.get("status") in ("running", "queued", "done"):
                u = usage_live.sum_log_usage(run_label=r.get("run_id"))
                if u.get("total_tokens"):
                    hint = f"{u.get('total_tokens')} tok · ${u.get('est_cost') or 0}"
        except Exception:
            pass
        slim.append({
            "run_id": r.get("run_id"),
            "status": r.get("status"),
            "prompt": (r.get("prompt") or "")[:120],
            "user_id": r.get("user_id"),
            "mode": r.get("mode"),
            "workflow_id": r.get("workflow_id"),
            "start_ts": r.get("start_ts"),
            "end_ts": r.get("end_ts"),
            "error": r.get("error"),
            "review_key": r.get("review_key"),
            "usage_hint": hint,
        })
    return {
        "runs": slim,
        "active": REGISTRY.active_count(),
        "max_concurrent": REGISTRY.max_concurrent(),
    }


def _run_api_detail(run_id: str):
    if REGISTRY is None:
        return None
    r = REGISTRY.get(run_id)
    if not r:
        return None
    # attach live tracer timeline if available
    try:
        from temporal_harness import tracer
        live = tracer.recent_events(run_id, limit=80)
    except Exception:
        live = []
    usage = {}
    try:
        if usage_live:
            usage = usage_live.sum_log_usage(run_label=run_id)
        res = r.get("result") if isinstance(r.get("result"), dict) else {}
        if res.get("usage_summary"):
            usage = {**usage, **(res.get("usage_summary") or {})}
    except Exception:
        pass
    return {
        "run_id": r.get("run_id"),
        "status": r.get("status"),
        "prompt": r.get("prompt"),
        "user_id": r.get("user_id"),
        "mode": r.get("mode"),
        "workflow_id": r.get("workflow_id"),
        "start_ts": r.get("start_ts"),
        "end_ts": r.get("end_ts"),
        "error": r.get("error"),
        "review_key": r.get("review_key"),
        "log_tail": (r.get("log") or [])[-80:],
        "timeline": (r.get("timeline") or [])[-40:] or live,
        "result_ok": bool(isinstance(r.get("result"), dict) and r["result"].get("ok")),
        "usage": usage,
    }


# ------------------------------------------------- Live geometry rebuild (Task 4)
def _param_id(seq_id, field) -> str:
    return f"s{seq_id}__{field}"


def _extract_plan_params(plan: dict) -> list:
    """Derive editable numeric parameters from a plan's primitives_sequence.

    Every top-level scalar numeric field of each non-custom step's `parameters` becomes an
    editable param with a ±40% range (positive dims floored at a small positive min). Custom
    (freeform code) steps are skipped — their code_sketch is not slider-editable. Fail-open:
    returns [] on any error so the result page still renders.
    """
    out = []
    try:
        for st in (plan.get("primitives_sequence") or []):
            if not isinstance(st, dict) or st.get("primitive_type") == "custom":
                continue
            seq = st.get("sequence_id")
            params = st.get("parameters") or {}
            label_base = st.get("name") or st.get("primitive_type") or f"step {seq}"
            for k, v in params.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    continue
                val = float(v)
                span = abs(val) * 0.4 or 1.0
                lo, hi = val - span, val + span
                if val > 0:
                    lo = max(val * 0.6, 0.1)
                out.append({
                    "id": _param_id(seq, k), "seq_id": seq, "field": k,
                    "label": f"{label_base} · {k}", "value": val,
                    "min": round(lo, 3), "max": round(hi, 3),
                    "step": round(max((hi - lo) / 100.0, 0.01), 3),
                    "is_int": isinstance(v, int) and not isinstance(v, bool),
                })
    except Exception:
        return []
    return out


def _apply_plan_params(plan: dict, overrides: list) -> dict:
    """Return a deep copy of `plan` with numeric param overrides applied.
    overrides: [{seq_id, field, value}, ...]. Ints stay ints when the value is integral."""
    import copy
    p = copy.deepcopy(plan or {})
    ov = {}
    for o in (overrides or []):
        try:
            ov[(str(o.get("seq_id")), o.get("field"))] = float(o.get("value"))
        except Exception:
            continue
    for st in (p.get("primitives_sequence") or []):
        if not isinstance(st, dict):
            continue
        seq = str(st.get("sequence_id"))
        params = st.get("parameters") or {}
        for k in list(params.keys()):
            key = (seq, k)
            if key in ov:
                nv = ov[key]
                if isinstance(params[k], int) and not isinstance(params[k], bool) and float(nv).is_integer():
                    nv = int(nv)
                params[k] = nv
        st["parameters"] = params
    return p


def _plan_from_handoff_features(handoff: dict) -> dict | None:
    """Rebuild a GeometryPlan-shaped dict from handoff.features (for sliders when plan_dict missing)."""
    if not isinstance(handoff, dict):
        return None
    feats = handoff.get("features") or []
    if not feats:
        return None
    seq = []
    for f in feats:
        if not isinstance(f, dict):
            continue
        if f.get("kind") == "custom" or f.get("primitive_type") == "custom":
            continue
        pt = f.get("primitive_type")
        if not pt:
            continue
        params = f.get("parameters") or {}
        if not isinstance(params, dict):
            continue
        step = {
            "sequence_id": int(f.get("id") or f.get("sequence_id") or (len(seq) + 1)),
            "name": f.get("name") or f"step_{len(seq)+1}",
            "primitive_type": pt,
            "parameters": params,
            "operation": f.get("operation") or "new",
            "rationale": f.get("rationale") or f.get("name") or pt,
        }
        if f.get("part"):
            step["part"] = f["part"]
        if f.get("attach"):
            step["attach"] = f["attach"]
        pl = f.get("placement") or {}
        if isinstance(pl, dict):
            if pl.get("translation") is not None:
                step["position"] = list(pl["translation"])
            if pl.get("rotation_deg") is not None:
                step["rotation"] = list(pl["rotation_deg"])
        seq.append(step)
    if not seq:
        return None
    return {
        "title": handoff.get("title") or "Design",
        "assembly_kind": handoff.get("assembly_kind") or "single_solid",
        "primitives_sequence": seq,
        "requirements": [],
        "assumptions": ["reconstructed_from_handoff_features"],
    }


def _load_measured_bbox(run_id: str) -> dict | None:
    """measured_bbox from handoff if present (mm)."""
    try:
        for a in _resolve_trace_run_ids(run_id):
            d = EXPORTS / a
            if not d.is_dir():
                continue
            for hp in sorted(d.glob("*.handoff.json"), key=lambda q: q.stat().st_mtime, reverse=True):
                try:
                    h = json.loads(hp.read_text(encoding="utf-8"))
                    bb = h.get("measured_bbox")
                    if isinstance(bb, dict) and bb:
                        return bb
                except Exception:
                    continue
    except Exception:
        pass
    return None


def _load_run_plan(run_id: str):
    """Load GeometryPlan for param sliders / rebuild — **strict run isolation**.

    Never returns plan_store "latest" (that leaked previous runs into other result pages).
    Only loads from sources that belong to this exact run_id / its aliases.

    Order:
      1. trace_store plan_json (alias match)
      2. exports/<exact-alias>/.pipeline_state.json → plan_dict
         (reject if run_label present and does not match this run)
      3. exports/<exact-alias>/*.handoff.json features → synthetic plan
    Missing run_id or no plan → None.
    """
    rid = (run_id or "").strip()
    if not rid:
        return None  # never invent a plan for "no run"

    aliases = set(_resolve_trace_run_ids(rid))
    aliases.add(rid)

    def _label_ok(label: str) -> bool:
        lab = (label or "").strip()
        if not lab:
            return True  # unknown — allow
        if lab in aliases or rid in lab or lab in rid:
            return True
        for a in aliases:
            if len(a) >= 10 and (a in lab or lab in a):
                return True
        return False

    # 1) Trace store
    try:
        run = _get_run_by_any_id(rid)
        if run and isinstance(run.get("plan_json"), dict):
            pj = run["plan_json"]
            if pj.get("primitives_sequence"):
                return pj
    except Exception:
        pass

    # 2) Pipeline state — exact folder names only (no loose substring walks)
    try:
        for a in _resolve_trace_run_ids(rid):
            folder = EXPORTS / a
            ps = folder / ".pipeline_state.json"
            if not ps.is_file():
                continue
            data = json.loads(ps.read_text(encoding="utf-8"))
            # Prefer matching run_label when present
            rl = str(data.get("run_label") or data.get("run_id") or "")
            if rl and not _label_ok(rl):
                continue
            pd = data.get("plan_dict")
            if isinstance(pd, dict) and pd.get("primitives_sequence"):
                return pd
    except Exception:
        pass

    # 3) Handoff under exact export folder only
    try:
        for a in _resolve_trace_run_ids(rid):
            d = EXPORTS / a
            if not d.is_dir():
                continue
            for hp in sorted(d.glob("*.handoff.json"), key=lambda q: q.stat().st_mtime, reverse=True):
                try:
                    h = json.loads(hp.read_text(encoding="utf-8"))
                    syn = _plan_from_handoff_features(h)
                    if syn:
                        return syn
                except Exception:
                    continue
    except Exception:
        pass
    return None


def _rebuild_and_export(plan: dict, run_id: str, save: bool = False) -> dict:
    """FULL host gate for an edited plan: build -> verify_solid -> (PASS) mint token -> render +
    export STL/STEP. FAIL blocks export. When save=True, persist the edited plan as a NEW session
    (original untouched). Returns a JSON-safe dict. Never raises."""
    try:
        from cad_kernel import kernel, verify as verify_mod
    except Exception as e:
        return {"ok": False, "verdict": "FAIL", "failing_checks": ["kernel_unavailable"],
                "error": str(e)}
    try:
        build = kernel.build_plan(plan)
    except Exception as e:
        return {"ok": False, "verdict": "FAIL", "failing_checks": ["build_error"], "error": str(e)}
    if not build.get("ok"):
        return {"ok": True, "verdict": "FAIL", "failing_checks": ["build_failed"],
                "error": build.get("error") or f"failed step {build.get('failed_step')}"}
    solid = build.get("solid")
    meta = build.get("meta") or {}
    try:
        v = verify_mod.verify_solid(
            solid, declared_bbox=None, expected_components=meta.get("part_count", 1),
            plan=plan, part_solids=meta.get("part_solids"),
            fusion_audit=meta.get("fusion_audit"))
    except Exception as e:
        return {"ok": True, "verdict": "FAIL", "failing_checks": ["verify_error"], "error": str(e)}
    verdict = v.get("verdict")
    failing = [c.get("name") for c in (v.get("checks") or []) if not c.get("passed")]
    if verdict != "PASS":
        return {"ok": True, "verdict": "FAIL", "failing_checks": failing,
                "localized_fix": v.get("localized_fix")}
    # PASS -> mint a genuine token for the EDITED plan (fresh per-rebuild secret).
    token_minted = False
    try:
        import secrets as _secrets
        from cad_kernel import attestation
        _tok = attestation.make_token(_secrets.token_hex(16), plan)
        token_minted = bool(_tok)
    except Exception:
        token_minted = False
    rid = _safe_label(run_id or "current")
    base = f"variant_{_safe_label(plan.get('title') or 'design')}_{int(time.time())}"
    edir = EXPORTS / f"forgecad-variant-{rid}"
    rdir = RENDERS / f"forgecad-variant-{rid}"
    render_url, downloads = None, []
    try:
        rdir.mkdir(parents=True, exist_ok=True)
        from cad_kernel import render as render_mod
        png = render_mod.render_solid(solid, str(rdir / f"{base}.png"))
        render_url = "/render?path=" + urllib.parse.quote(str(Path(png).relative_to(ROOT)))
    except Exception as e:
        print(f"[ui] variant render warning: {e}", flush=True)
    stl_url = None
    try:
        edir.mkdir(parents=True, exist_ok=True)
        import cadquery as cq
        stl, step = edir / f"{base}.stl", edir / f"{base}.step"
        cq.exporters.export(solid, str(stl))
        cq.exporters.export(solid, str(step))
        stl_rel = str(stl.relative_to(ROOT)).replace("\\", "/")
        stl_url = "/asset?path=" + urllib.parse.quote(stl_rel)
        for f in (stl, step):
            downloads.append({"name": f.name,
                              "url": "/download?path=" + urllib.parse.quote(str(f.relative_to(ROOT)))})
    except Exception as e:
        print(f"[ui] variant export warning: {e}", flush=True)
    saved = None
    if save and plan_store is not None:
        try:
            saved = plan_store.save_plan(plan, label=(plan.get("title") or "variant") + "_variant")
        except Exception as e:
            print(f"[ui] variant save warning: {e}", flush=True)
    measured = None
    try:
        mb = (v or {}).get("measured_bbox") or (meta or {}).get("measured_bbox")
        if isinstance(mb, dict):
            measured = mb
        elif solid is not None:
            # bbox from solid if verify didn't attach one
            bb = solid.val().BoundingBox() if hasattr(solid, "val") else None
            if bb is not None:
                measured = {
                    "width": round(float(bb.xlen), 4),
                    "length": round(float(bb.ylen), 4),
                    "height": round(float(bb.zlen), 4),
                }
    except Exception:
        measured = None
    return {"ok": True, "verdict": "PASS", "failing_checks": [], "token_minted": token_minted,
            "render_url": render_url, "stl_url": stl_url, "downloads": downloads, "saved": saved,
            "measured_bbox": measured}


# ------------------------------------------------- Per-step agent trace (Task 7)
def _run_id_aliases(run_id: str) -> list:
    """Board / UI / review / trace id variants worth searching (no unrelated guesses)."""
    rid = (run_id or "").strip()
    if not rid:
        return []
    out = [rid]
    bare = rid
    for pref in ("ui-forgecad-ui-", "ui-forgecad-", "forgecad-ui-", "ui-", "forgecad-"):
        if bare.startswith(pref):
            bare = bare[len(pref):]
            break
    for v in (
        bare,
        f"forgecad-{bare}" if bare and not str(bare).startswith("forgecad") else None,
        f"forgecad-ui-{bare}" if bare else None,
        f"ui-{bare}" if bare else None,
        f"ui-forgecad-{bare}" if bare else None,
    ):
        if v and v not in out:
            out.append(v)
    m = re.search(r"(\d{10,})$", rid)
    if m:
        ts = m.group(1)
        if ts not in out:
            out.append(ts)
    return out


def _registry_log_path(run_id: str):
    """Absolute Path to geometry_planning JSONL from registry, or None."""
    if not run_id or REGISTRY is None:
        return None
    try:
        r = REGISTRY.get(run_id) or {}
        for p in (r.get("log_file"), (r.get("result") or {}).get("log_file")
                  if isinstance(r.get("result"), dict) else None):
            if p and Path(p).is_file():
                return Path(p)
    except Exception:
        pass
    return None


def _resolve_trace_run_ids(run_id: str) -> list:
    """Map board/ui keys → trace-store run_ids; always includes original aliases."""
    aliases = _run_id_aliases(run_id)
    found = list(aliases)
    if not run_id:
        return found
    try:
        from temporal_harness import trace_store
        conn = trace_store.connect()
        for a in list(aliases):
            try:
                row = conn.execute(
                    "SELECT run_id FROM runs WHERE run_id = ? LIMIT 1", (a,)
                ).fetchone()
                if row:
                    rid = row["run_id"] if hasattr(row, "keys") else row[0]
                    if rid and rid not in found:
                        found.append(rid)
            except Exception:
                pass
            try:
                rows = conn.execute(
                    "SELECT run_id FROM runs WHERE export_paths LIKE ? "
                    "ORDER BY started_at DESC LIMIT 8",
                    (f"%{a}%",),
                ).fetchall()
                for row in rows:
                    rid = row["run_id"] if hasattr(row, "keys") else row[0]
                    if rid and rid not in found:
                        found.append(rid)
            except Exception:
                pass
        # trailing millis → nearby started_at / run_id prefix
        m = re.search(r"(\d{13})$", str(run_id))
        if m:
            ts = m.group(1)
            try:
                rows = conn.execute(
                    "SELECT run_id FROM runs WHERE run_id LIKE ? OR CAST(started_at AS TEXT) LIKE ? "
                    "ORDER BY started_at DESC LIMIT 8",
                    (f"{ts[:10]}%", f"%{ts[:10]}%"),
                ).fetchall()
                for row in rows:
                    rid = row["run_id"] if hasattr(row, "keys") else row[0]
                    if rid and rid not in found:
                        found.append(rid)
            except Exception:
                pass
    except Exception:
        pass
    return found


def _get_run_by_any_id(run_id: str):
    """trace_store run dict for board/ui/trace id, or None."""
    if not run_id:
        return None
    try:
        from temporal_harness import trace_store
        conn = trace_store.connect()
        for rid in _resolve_trace_run_ids(run_id):
            run = trace_store.get_run(conn, rid)
            if run:
                return run
    except Exception:
        pass
    return None


def _find_run_log(run_id: str):
    """Map run_id to its geometry_planning JSONL. Never falls back to an unrelated latest log.

    RLM logs use an internal run_id (e.g. 1783987020415-75pb8wdhz) that is NOT the forgecad-*
    workflow id. So after alias / registry log_file miss, we match by distinctive prompt tokens
    within a time window of the registry start_ts — never plain mtime-latest.
    """
    if not (run_id or "").strip():
        return None
    for a in _run_id_aliases(run_id):
        reg = _registry_log_path(a)
        if reg:
            return reg
    needles = []
    for rid in _resolve_trace_run_ids(run_id):
        for a in _run_id_aliases(rid):
            if a and a not in needles:
                needles.append(a)
    # Prefer longer needles first (avoid short digit collisions)
    needles.sort(key=lambda x: -len(x))
    # Prompt tokens for content match (RLM log does not embed forgecad-* id)
    prompt = ""
    start_ts = 0.0
    try:
        if REGISTRY is not None:
            for a in _run_id_aliases(run_id):
                r = REGISTRY.get(a)
                if r:
                    prompt = str(r.get("prompt") or "")
                    start_ts = float(r.get("start_ts") or 0.0)
                    break
    except Exception:
        pass
    prompt_needles = []
    if prompt:
        # Distinctive chunks: full prompt (short), multi-digit dims, long tokens
        p_low = prompt.lower()
        if len(prompt) >= 12:
            prompt_needles.append(prompt[:80])
        for tok in re.findall(r"[A-Za-z][\w\-]{3,}|\d+(?:x\d+)+|\d+\s*mm", prompt):
            t = tok.strip()
            if len(t) >= 4 and t.lower() not in (
                "design", "with", "from", "that", "this", "have", "standard", "industry"
            ):
                prompt_needles.append(t)
        # de-dupe preserve order
        seen = set()
        uniq = []
        for t in prompt_needles:
            k = t.lower()
            if k not in seen:
                seen.add(k)
                uniq.append(t)
        prompt_needles = uniq[:12]
    try:
        cands = sorted(LOGS.glob("geometry_planning_*.jsonl"),
                       key=lambda x: x.stat().st_mtime, reverse=True)
    except Exception:
        return None
    for c in cands[:100]:
        try:
            head = c.read_text(errors="ignore")[:250000]
        except Exception:
            continue
        for n in needles:
            if len(n) < 8:
                continue
            if n in head:
                return c
    # Content match: ≥2 distinctive prompt tokens in log, prefer mtime near start_ts
    if prompt_needles and len(prompt_needles) >= 2:
        scored = []
        for c in cands[:40]:
            try:
                st = c.stat()
                head = c.read_text(errors="ignore")[:400000]
            except Exception:
                continue
            hits = sum(1 for t in prompt_needles if t in head or t.lower() in head.lower())
            if hits < 2:
                continue
            # Time proximity score (lower is better); allow ±2h window when start_ts known
            age = abs(st.st_mtime - start_ts) if start_ts else 0.0
            if start_ts and age > 7200:
                continue
            scored.append((hits, -age, c))
        if scored:
            scored.sort(key=lambda x: (-x[0], -x[1]))
            return scored[0][2]
    return None


def _trace_steps(run_id: str, limit: int = 200) -> list:
    """Normalized per-step agent trace: [{step, thought, input, output, verdict, error}].
    JSONL for that run only, then SQLite for all alias ids. Fail-open → [] (never another run's log)."""
    def _head(code: str) -> str:
        for ln in (code or "").splitlines():
            if ln.strip() and not ln.strip().startswith("#"):
                return ln.strip()
        return ""

    allowed = set(_resolve_trace_run_ids(run_id))
    steps = []
    try:
        log = _find_run_log(run_id)
        if log:
            # One geometry_planning_*.jsonl = one RLM session. File was already scoped by
            # _find_run_log (alias or prompt). Internal RLM run_id ≠ forgecad-* workflow id —
            # accept every execution_result in this file.
            for line in log.open(errors="ignore"):
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if o.get("event_type") != "execution_result" or o.get("step") in (None,):
                    continue
                code = (o.get("code") or "").strip()
                out = o.get("output")
                if not code and not out:
                    continue
                verdict = None
                if isinstance(out, str):
                    m = re.search(r'"verdict"\s*:\s*"(PASS|FAIL)"', out) or \
                        re.search(r'verdict[=:\s]+["\']?(PASS|FAIL)', out)
                    if m:
                        verdict = m.group(1)
                steps.append({"step": o.get("step"), "thought": _head(code)[:160],
                              "input": code[:6000], "output": (str(out)[:8000] if out else ""),
                              "verdict": verdict, "error": bool(o.get("hasError"))})
            if steps:
                return steps[-limit:]
    except Exception:
        pass
    try:
        from temporal_harness import trace_store
        conn = trace_store.connect()
        for rid in _resolve_trace_run_ids(run_id):
            for r in trace_store.steps_for(conn, rid):
                code = (r.get("code") or "").strip()
                steps.append({"step": r.get("step"), "thought": _head(code)[:160],
                              "input": code[:6000], "output": str(r.get("output") or "")[:8000],
                              "verdict": r.get("verdict"), "error": bool(r.get("has_error"))})
            if steps:
                return steps[-limit:]
            for e in trace_store.events_for(conn, rid):
                steps.append({"step": e.get("step"), "thought": e.get("event_type") or "",
                              "input": "", "output": str(e.get("detail") or ""),
                              "verdict": e.get("verdict"), "error": False})
            if steps:
                return steps[-limit:]
    except Exception:
        pass
    return steps[-limit:]


def _trace_html(steps: list) -> str:
    """Render a normalized trace (from _trace_steps) as a readable per-step timeline."""
    if not steps:
        return "<p class='note'>No trace steps recorded for this run yet.</p>"
    bits = ["""<style>
.trace-timeline{display:flex;flex-direction:column;gap:8px}
.trace-step{border:1px solid #21262d;border-radius:10px;background:#0d1117;overflow:hidden}
.trace-step>summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:10px;
  padding:10px 14px;font-size:13px}
.trace-step>summary::-webkit-details-marker{display:none}
.trace-step-n{font-family:'JetBrains Mono',monospace;color:#6e7681;min-width:34px}
.trace-thought{color:#c9d1d9;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.trace-step .chip{font-size:10px;padding:2px 7px;border-radius:20px;font-weight:700}
.trace-step .chip.ok{background:rgba(63,185,80,.18);color:#3fb950}
.trace-step .chip.err{background:rgba(248,81,73,.18);color:#f85149}
.trace-lab{font-size:10px;letter-spacing:.05em;color:#6e7681;text-transform:uppercase;padding:8px 14px 2px}
.trace-pre{margin:0 14px 12px;padding:10px 12px;background:#010409;border:1px solid #161b22;
  border-radius:8px;font-family:'JetBrains Mono',monospace;font-size:11.5px;line-height:1.55;
  color:#c9d1d9;max-height:320px;overflow:auto;white-space:pre-wrap}
.trace-pre.out{color:#8b949e}
</style><div class="trace-timeline">"""]
    for s in steps:
        vchip = ""
        if s.get("verdict") == "PASS":
            vchip += '<span class="chip ok">PASS</span>'
        elif s.get("verdict") == "FAIL":
            vchip += '<span class="chip err">FAIL</span>'
        if s.get("error"):
            vchip += '<span class="chip err">error</span>'
        thought = html.escape(s.get("thought") or f"step {s.get('step')}")
        bits.append(f'<details class="trace-step"><summary>'
                    f'<span class="trace-step-n">#{html.escape(str(s.get("step")))}</span>'
                    f'{vchip}<span class="trace-thought">{thought}</span></summary>')
        if s.get("input"):
            bits.append('<div class="trace-lab">input · what the RLM ran</div>'
                        f'<pre class="trace-pre">{html.escape(s["input"])}</pre>')
        if s.get("output"):
            bits.append('<div class="trace-lab">output · host / kernel response</div>'
                        f'<pre class="trace-pre out">{html.escape(s["output"])}</pre>')
        bits.append("</details>")
    bits.append("</div>")
    return "".join(bits)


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
    def _send(self, body: bytes, code=200, content_type="text/html; charset=utf-8",
              extra_headers: dict = None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if content_type.startswith("application/json"):
            self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass

    def _serve_plain_error(self, msg: str, code: int = 404):
        """Plain-text error for fetch panels (never full HTML shell)."""
        data = (msg or "error").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _serve_cqscript(self, run_id):
        """Serve a run's whole-design CadQuery script as .py (alias-aware). Plain text on miss."""
        try:
            run = _get_run_by_any_id(run_id)
            code = (run or {}).get("cadquery_code") or ""
            if not run or not str(code).strip():
                self._serve_plain_error("no CadQuery script for this run", 404)
                return
            data = str(code).encode("utf-8")
            fname = (_safe_label(run.get("title") or "forgecad_design") or "design") + ".py"
            self.send_response(200)
            self.send_header("Content-Type", "text/x-python; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'inline; filename="{fname}"')
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            try:
                self._serve_plain_error(f"error: {e}", 500)
            except Exception:
                pass

    def _serve_handoff(self, run_id):
        """Serve forgecad.handoff.v1 JSON; generate on demand if needed. Plain text on miss."""
        try:
            run = _get_run_by_any_id(run_id)
            if not run:
                self._serve_plain_error("no such run", 404)
                return
            payload = run.get("handoff_json")
            if not (payload and str(payload).strip()):
                plan = run.get("plan_json")
                if not isinstance(plan, dict):
                    self._serve_plain_error("no plan to build a handoff from", 404)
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
                self._serve_plain_error("could not produce a handoff", 404)
                return
            data = str(payload).encode("utf-8")
            fname = (_safe_label(run.get("title") or "forgecad_design") or "design") + ".handoff.json"
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'inline; filename="{fname}"')
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            try:
                self._serve_plain_error(f"error: {e}", 500)
            except Exception:
                pass

    def _login_and_redirect(self, username, nxt="/studio"):
        """Create a session for an OAuth/demo identity, set the cookie, and 302 to the dashboard."""
        try:
            user = _oauth_user(username)
            token = auth_store.create_session(user) if auth_store else None
        except Exception as e:
            print(f"[oauth] session create failed: {e}", flush=True)
            token = None
        if not token:
            self._send(_page(_login_page_body("Could not start a session — please try again."),
                             title="TrueSolids — Log in", mode="product"))
            return
        self.send_response(302)
        self.send_header("Location", nxt or "/studio")
        self.send_header("Set-Cookie",
                         f"{COOKIE_SESSION}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={72*3600}")
        self.send_header("Set-Cookie", f"{COOKIE_OAUTH_STATE}=; Path=/; Max-Age=0")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            _TLS.user = _current_user(self)
        except Exception:
            _TLS.user = None
        if parsed.path.startswith("/static/"):
            # Serve only under ui/static (path traversal rejected by _safe_serve)
            name = parsed.path[len("/static/"):].lstrip("/")
            _safe_serve(self, f"ui/static/{name}", STATIC)
        elif parsed.path == "/api/status":
            try:
                # ?run= is the isolation key. Without it, focus resolves to active/latest run.
                # Full payload (renders + steps + verdicts + log) is always scoped to that run_id —
                # never patch only prompt/log onto a global time-mixed payload.
                run_q = (qs.get("run") or [None])[0]
                obj = _status_payload(run_id=run_q)
                if REGISTRY is not None:
                    obj["active_runs"] = REGISTRY.active_count()
                    obj["max_concurrent"] = REGISTRY.max_concurrent()
                    obj["focused_run"] = obj.get("run_id") or run_q
                    det = _run_api_detail(obj.get("run_id") or run_q or "")
                    if det:
                        obj["run"] = det
                payload = json.dumps(obj).encode("utf-8")
                self._send(payload, content_type="application/json; charset=utf-8")
            except Exception as e:
                err = json.dumps({"status": "error", "error": str(e)}).encode("utf-8")
                self._send(err, code=500, content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/runs":
            user = (qs.get("user") or [None])[0] or self.headers.get("X-User")
            body = json.dumps(_runs_api_list(user)).encode("utf-8")
            self._send(body, content_type="application/json; charset=utf-8")
        elif parsed.path.startswith("/api/runs/"):
            rid = parsed.path[len("/api/runs/"):].strip("/").split("/")[0]
            sub = parsed.path[len("/api/runs/"):].strip("/").split("/")
            if len(sub) >= 2 and sub[1] == "timeline":
                # Timeline: SQLite (worker+UI process) + in-proc tracer + registry
                events = []
                try:
                    from temporal_harness import trace_store
                    conn = trace_store.connect()
                    rows = conn.execute(
                        "SELECT run_id, step, event_type, verdict, failing_checks, detail, token_minted "
                        "FROM events WHERE run_id = ? OR run_id LIKE ? ORDER BY id DESC LIMIT 100",
                        (rid, f"%{rid}%"),
                    ).fetchall()
                    for row in reversed(list(rows)):
                        d = dict(row)
                        det = d.get("detail")
                        tool = None
                        if isinstance(det, str) and det.startswith("{"):
                            try:
                                import json as _j
                                jd = _j.loads(det)
                                tool = jd.get("tool")
                            except Exception:
                                pass
                        events.append({
                            "run_id": d.get("run_id"),
                            "step": d.get("step"),
                            "event_type": d.get("event_type"),
                            "verdict": d.get("verdict"),
                            "failing_checks": d.get("failing_checks"),
                            "tool": tool or d.get("event_type"),
                            "detail": det,
                        })
                except Exception:
                    pass
                try:
                    from temporal_harness import tracer
                    for ev in tracer.recent_events(rid, limit=50):
                        events.append(ev)
                except Exception:
                    pass
                if REGISTRY is not None:
                    r = REGISTRY.get(rid) or {}
                    events = (r.get("timeline") or []) + events
                # de-dupe by (event_type, verdict, step) last wins order
                self._send(json.dumps({"run_id": rid, "events": events[-100:]}).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            else:
                det = _run_api_detail(rid)
                if not det:
                    self._send(json.dumps({"error": "not_found"}).encode("utf-8"),
                               code=404, content_type="application/json; charset=utf-8")
                else:
                    self._send(json.dumps(det).encode("utf-8"),
                               content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/health":
            tstat = _temporal_status()
            if REGISTRY is not None:
                try:
                    REGISTRY.prune_stale_active(force_clear_abandoned=True)
                except Exception:
                    pass
            health = {
                "ok": True,
                "ui": True,
                "temporal": tstat,
                "active_runs": REGISTRY.active_count() if REGISTRY else 0,
                "max_concurrent": REGISTRY.max_concurrent() if REGISTRY else 1,
                "blocking_runs": REGISTRY.blocking_runs() if REGISTRY else [],
                "registry_file": str(Path(__file__).resolve().parent / "sessions" / "ui_runs.json"),
            }
            self._send(json.dumps(health).encode("utf-8"),
                       content_type="application/json; charset=utf-8")
        elif parsed.path == "/render":
            _safe_serve(self, (qs.get("path") or [""])[0], RENDERS)
        elif parsed.path == "/download":
            _safe_serve(self, (qs.get("path") or [""])[0], EXPORTS, attachment=True)
        elif parsed.path == "/asset":
            # Inline-serve exports or renders (STL viewer needs non-attachment).
            raw = (qs.get("path") or [""])[0]
            rel = urllib.parse.unquote(raw or "").lstrip("/")
            if rel.startswith("exports/"):
                _safe_serve(self, rel, EXPORTS, attachment=False)
            elif rel.startswith("renders/"):
                _safe_serve(self, rel, RENDERS, attachment=False)
            else:
                self._send(_page("<p class='err'>asset path must be under exports/ or renders/</p>",
                                 mode="product"), code=400)
        elif parsed.path.startswith("/api/trace/"):
            rid = urllib.parse.unquote(parsed.path[len("/api/trace/"):].strip("/"))
            try:
                steps = _trace_steps(rid)
                aliases = _resolve_trace_run_ids(rid)
                self._send(json.dumps({
                    "ok": True, "run_id": rid,
                    "resolved_run_ids": aliases[:12],
                    "steps": steps,
                }).encode("utf-8"), content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e), "steps": []}).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/showcase":
            self._send(json.dumps(_load_showcase()).encode("utf-8"),
                       content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/params":
            # Editable numeric params — STRICTLY for the requested run_id (never "latest").
            try:
                rid = ((qs.get("run") or [None])[0] or "").strip()
                if not rid:
                    self._send(json.dumps({
                        "ok": False, "run_id": "", "params": [], "plan_ready": False,
                        "error": "run_id required",
                    }).encode("utf-8"), content_type="application/json; charset=utf-8")
                else:
                    plan = _load_run_plan(rid)
                    params = _extract_plan_params(plan) if isinstance(plan, dict) else []
                    bbox = _load_measured_bbox(rid)
                    obj = {
                        "ok": bool(plan),
                        "run_id": rid,
                        "params": params,
                        "plan_ready": bool(
                            isinstance(plan, dict) and plan.get("primitives_sequence") is not None
                        ),
                        "title": (plan or {}).get("title") if isinstance(plan, dict) else None,
                        "measured_bbox": bbox,
                        "n_steps": len((plan or {}).get("primitives_sequence") or []) if plan else 0,
                        "message": (
                            None if plan else
                            "Plan not ready for this run yet (still designing or no pipeline_state)."
                        ),
                    }
                    self._send(json.dumps(obj, default=str).encode("utf-8"),
                               content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e), "params": [],
                                       "run_id": ((qs.get("run") or [""])[0] or ""),
                                       "plan_ready": False}).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
        elif parsed.path in ("/studio", "/design"):
            self._send(_studio_page())
        elif parsed.path in ("/work",):
            self._send(_gallery_page("showcase"))
        elif parsed.path == "/result":
            self._send(_result_page((qs.get("run") or [None])[0]))
        elif parsed.path in ("/lab", "/lab/"):
            self.send_response(302)
            self.send_header("Location", "/home")
            self.end_headers()
            return
        elif parsed.path == "/lab/board":
            self._send(_board_page())
        elif parsed.path == "/lab/status":
            self._send(_status_page(run_id=(qs.get("run") or [None])[0]))
        elif parsed.path == "/lab/review":
            self._send(_review_page(
                (qs.get("run") or [""])[0] or None,
                msg=(qs.get("msg") or [""])[0] or "",
                show_all=((qs.get("show") or [""])[0] or "").lower() in ("all", "1", "true"),
            ))
        elif parsed.path == "/lab/runs":
            self._send(_runs_page())
        elif parsed.path == "/lab/temporal":
            self._send(_temporal_page())
        elif parsed.path == "/lab/benchmark":
            self._send(_benchmark_page())
        elif parsed.path == "/lab/analytics":
            self._send(_analytics_page())
        elif parsed.path == "/lab/gallery":
            self._send(_gallery_page((qs.get("run") or ["current"])[0]))
        elif parsed.path == "/lab/skills":
            self._send(_skills_page(selected_id=(qs.get("id") or [None])[0]))
        elif parsed.path == "/lab/primitives":
            self._send(_primitives_page(selected=(qs.get("name") or [None])[0]))
        elif parsed.path == "/board":
            self._send(_board_page())
        elif parsed.path == "/memory":
            self._send(_memory_page(object_key=(qs.get("object_key") or [None])[0]))
        elif parsed.path == "/skills":
            self._send(_skills_page(selected_id=(qs.get("id") or [None])[0]))
        elif parsed.path == "/primitives":
            self._send(_primitives_page(selected=(qs.get("name") or [None])[0]))
        elif parsed.path == "/api/primitives":
            self._send(json.dumps(
                _primitives_api_payload(name=(qs.get("name") or [None])[0]),
                default=str).encode("utf-8"),
                content_type="application/json; charset=utf-8")
        elif parsed.path.startswith("/api/primitives/"):
            pname = urllib.parse.unquote(parsed.path[len("/api/primitives/"):].strip("/"))
            payload = _primitives_api_payload(name=pname)
            code = 200 if payload.get("ok") else 404
            self._send(json.dumps(payload, default=str).encode("utf-8"),
                       code=code, content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/skills":
            self._send(json.dumps(_skills_api_payload(), default=str).encode("utf-8"),
                       content_type="application/json; charset=utf-8")
        elif parsed.path.startswith("/api/skills/"):
            sid = urllib.parse.unquote(parsed.path[len("/api/skills/"):].strip("/"))
            payload = _skills_api_payload(sid)
            code = 200 if payload.get("ok") else 404
            self._send(json.dumps(payload, default=str).encode("utf-8"),
                       code=code, content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/structure/graph":
            try:
                import structure_store as _ss
                payload = _ss.graph_payload(object_key_filter=(qs.get("object_key") or [None])[0])
                self._send(json.dumps(payload, default=str).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e)}).encode("utf-8"),
                           code=500, content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/structure/hierarchy":
            try:
                import structure_store as _ss
                level = (qs.get("level") or ["0"])[0]
                payload = _ss.hierarchy_payload(
                    level,
                    object_key=(qs.get("object_key") or [None])[0],
                    card_id=(qs.get("card_id") or [None])[0],
                    role=(qs.get("role") or [None])[0],
                )
                self._send(json.dumps(payload, default=str).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e)}).encode("utf-8"),
                           code=500, content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/structure/topology":
            try:
                import structure_store as _ss
                payload = _ss.object_topology_graph(
                    object_key=(qs.get("object_key") or [None])[0],
                    card_id=(qs.get("card_id") or [None])[0],
                )
                self._send(json.dumps(payload, default=str).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e)}).encode("utf-8"),
                           code=500, content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/structure/learning":
            try:
                import structure_store as _ss
                self._send(json.dumps(_ss.learning_report(), default=str).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e)}).encode("utf-8"),
                           code=500, content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/structure/summary":
            try:
                import structure_store as _ss
                self._send(json.dumps(_ss.summary(), default=str).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e)}).encode("utf-8"),
                           code=500, content_type="application/json; charset=utf-8")
        elif parsed.path == "/login":
            u = _current_user(self)
            if u and u.get("auth"):
                self.send_response(302)
                self.send_header("Location", "/studio")
                self.end_headers()
                return
            self._send(_page(_login_page_body(), title="TrueSolids — Log in", mode="product"))
        elif parsed.path == "/auth/google/login":
            if not _oauth_enabled():
                # Dev fallback: sign into a demo account so login → dashboard is demonstrable.
                self._login_and_redirect("guest@forgecad.local", "/studio")
                return
            c = _oauth_conf()
            state = secrets.token_urlsafe(16)
            auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
                "client_id": c["client_id"],
                "redirect_uri": _oauth_redirect_uri(self),
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "access_type": "online",
                "prompt": "select_account",
            })
            self.send_response(302)
            self.send_header("Location", auth_url)
            self.send_header("Set-Cookie",
                             f"{COOKIE_OAUTH_STATE}={state}; Path=/; HttpOnly; SameSite=Lax; Max-Age=600")
            self.end_headers()
            return
        elif parsed.path == "/auth/google/callback":
            code = (qs.get("code") or [""])[0]
            state = (qs.get("state") or [""])[0]
            saved = _parse_cookies(self).get(COOKIE_OAUTH_STATE)
            if not code or not state or state != saved:
                self._send(_page(_login_page_body("Sign-in state mismatch — please try again."),
                                 title="TrueSolids — Log in", mode="product"))
                return
            email = _oauth_exchange_google(code, _oauth_redirect_uri(self))
            if not email:
                self._send(_page(_login_page_body("Google sign-in failed — please try again."),
                                 title="TrueSolids — Log in", mode="product"))
                return
            self._login_and_redirect(email, "/studio")
            return
        elif parsed.path == "/register":
            if _auth_on():
                self._send(_page(auth_pages.register_body() if auth_pages else "",
                                 title="TrueSolids — Register"))
            else:
                self._send(_page("<p class='note'>Auth is off (<code>FORGECAD_AUTH=0</code>). "
                                 "Anyone can run designs as <code>default</code>.</p>"))
        elif parsed.path == "/logout":
            tok = _parse_cookies(self).get(COOKIE_SESSION)
            if auth_store and tok:
                auth_store.destroy_session(tok)
            body = _page("<p class='note'>Logged out. <a href='/'>home</a></p>")
            # clear cookie via custom send
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", f"{COOKIE_SESSION}=; Path=/; HttpOnly; Max-Age=0")
            self.end_headers()
            self.wfile.write(body)
            return
        elif parsed.path in ("/home", "/me"):
            user = _current_user(self)
            if _auth_on() and user is None:
                self._send(_page(_login_page_body("Please log in."), title="TrueSolids — Log in",
                                 mode="product"))
            else:
                uname = (user or {}).get("username") or "default"
                # Fail-open: re-import if module was missing at process start
                ud = user_dashboard
                if ud is None:
                    try:
                        import user_dashboard as ud  # type: ignore
                    except Exception:
                        ud = None
                summary = ud.user_summary(uname) if ud else {"username": uname, "n_runs": 0}
                try:
                    print(
                        f"[ui] dashboard user={uname!r} scope={summary.get('scope')} "
                        f"n_runs={summary.get('n_runs')} series={len(summary.get('series') or [])}",
                        flush=True,
                    )
                except Exception:
                    pass
                inner = _dashboard_body(summary)
                self._send(_console_shell(inner, active="home",
                                          title="TrueSolids — Dashboard", wide=True))
        elif parsed.path == "/run":
            self._send(_result_page((qs.get("run") or [""])[0]))
        elif parsed.path == "/status":
            self.send_response(302)
            self.send_header("Location", "/run" + (("?run=" + urllib.parse.quote((qs.get("run") or [""])[0]))
                                                   if (qs.get("run") or [""])[0] else ""))
            self.end_headers()
            return
        elif parsed.path == "/result":
            self.send_response(302)
            self.send_header("Location", "/run" + (("?run=" + urllib.parse.quote((qs.get("run") or [""])[0]))
                                                   if (qs.get("run") or [""])[0] else ""))
            self.end_headers()
            return
        elif parsed.path == "/lab":
            self.send_response(302)
            self.send_header("Location", "/home")
            self.end_headers()
            return
        elif parsed.path == "/api/me":
            user = _current_user(self)
            if _auth_on() and user is None:
                self._send(json.dumps({"error": "login_required"}).encode(), code=401,
                           content_type="application/json; charset=utf-8")
            else:
                uname = (user or {}).get("username") or "default"
                summary = user_dashboard.user_summary(uname) if user_dashboard else {"username": uname}
                self._send(json.dumps(summary).encode(), content_type="application/json; charset=utf-8")
        elif parsed.path == "/runs":
            self._send(_runs_page())
        elif parsed.path == "/run_detail":
            self._send(_run_detail_page((qs.get("run_id") or [""])[0]))
        elif parsed.path == "/gallery":
            self._send(_gallery_page((qs.get("run") or [""])[0]))
        elif parsed.path == "/review":
            self._send(_review_page(
                (qs.get("run") or [""])[0] or None,
                msg=(qs.get("msg") or [""])[0] or "",
                show_all=((qs.get("show") or [""])[0] or "").lower() in ("all", "1", "true"),
            ))
        elif parsed.path == "/benchmark":
            # Benchmark product page removed — redirect to dashboard
            self.send_response(302)
            self.send_header("Location", "/home")
            self.end_headers()
            return
        elif parsed.path == "/cqscript":
            self._serve_cqscript((qs.get("run_id") or [""])[0])
        elif parsed.path == "/handoff":
            self._serve_handoff((qs.get("run_id") or [""])[0])
        elif parsed.path == "/analytics":
            self._send(_analytics_page())
        elif parsed.path == "/temporal":
            self._send(_temporal_page())
        elif parsed.path.startswith("/status"):
            self._send(_status_page(run_id=(qs.get("run") or [None])[0]))
        else:
            self._send(_home())

    def do_POST(self):
        try:
            _TLS.user = _current_user(self)
        except Exception:
            _TLS.user = None
        if self.path.startswith("/api/rebuild") or self.path.startswith("/api/save_variant"):
            # Live geometry rebuild for the result-page sliders (full host gate).
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                payload = json.loads(raw or "{}")
                run_id = (payload.get("run_id") or "").strip()
                overrides = payload.get("params") or payload.get("overrides") or []
                if not run_id:
                    self._send(json.dumps({"ok": False, "verdict": "FAIL",
                                           "error": "run_id required"}).encode("utf-8"),
                               content_type="application/json; charset=utf-8")
                    return
                plan = _load_run_plan(run_id)
                if not isinstance(plan, dict) or not plan.get("primitives_sequence"):
                    self._send(json.dumps({"ok": False, "verdict": "FAIL",
                                           "error": "no plan for this run (not ready or missing)"}).encode("utf-8"),
                               content_type="application/json; charset=utf-8")
                    return
                edited = _apply_plan_params(plan, overrides)
                save = self.path.startswith("/api/save_variant")
                result = _rebuild_and_export(edited, run_id, save=save)
                result["run_id"] = run_id
                self._send(json.dumps(result, default=str).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "verdict": "FAIL", "error": str(e)}).encode("utf-8"),
                           code=500, content_type="application/json; charset=utf-8")
            return
        if self.path.startswith("/login"):
            length = int(self.headers.get("Content-Length", 0))
            data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
            user = (data.get("username", [""])[0]).strip()
            pw = (data.get("password", [""])[0])
            nxt = (data.get("next", ["/"])[0]) or "/"
            if not _auth_on():
                self._send(_page("<p class='note'>Auth is off. <a href='/'>home</a></p>"))
                return
            u = auth_store.authenticate(user, pw) if auth_store else None
            if not u:
                self._send(_page(auth_pages.login_body("Invalid username or password.", nxt),
                                 title="TrueSolids — Login"))
                return
            tok = auth_store.create_session(u)
            body = _page(f"<meta http-equiv='refresh' content='0;url={html.escape(nxt)}'>"
                         f"<p>Welcome <b>{html.escape(u['username'])}</b>…</p>")
            self._send(body, extra_headers={
                "Set-Cookie": f"{COOKIE_SESSION}={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={72*3600}"
            })
            return
        if self.path.startswith("/register"):
            length = int(self.headers.get("Content-Length", 0))
            data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
            user = (data.get("username", [""])[0]).strip()
            pw = (data.get("password", [""])[0])
            if not _auth_on():
                self._send(_page("<p class='note'>Auth is off.</p>"))
                return
            try:
                auth_store.create_user(user, pw)
                self._send(_page(auth_pages.login_body("Account created — log in.", "/"),
                                 title="TrueSolids — Login"))
            except Exception as e:
                self._send(_page(auth_pages.register_body(str(e)), title="TrueSolids — Register"))
            return
        if self.path.startswith("/api/runs/clear-stale") or self.path.startswith("/runs/clear-stale"):
            # Free capacity: cancel ghost actives (or mark done if disk finished).
            cleared = []
            if REGISTRY is not None:
                try:
                    REGISTRY.prune_stale_active(force_clear_abandoned=True)
                    cleared = REGISTRY.clear_all_active(
                        reason="cleared via UI /api/runs/clear-stale")
                except Exception as e:
                    self._send(json.dumps({"ok": False, "error": str(e)}).encode(),
                               code=500, content_type="application/json; charset=utf-8")
                    return
            # Prefer redirect to Design if form POST from browser
            accept = (self.headers.get("Accept") or "")
            if "text/html" in accept or "application/x-www-form-urlencoded" in (
                    self.headers.get("Content-Type") or ""):
                self._send(_page(
                    f"<h1>Capacity slots cleared</h1>"
                    f"<p>{len(cleared)} slot(s) released.</p>"
                    f"<pre class='box'>{html.escape(json.dumps(cleared, indent=2))}</pre>"
                    f"<p><a href='/'>New design →</a> · <a href='/board'>Board</a></p>",
                    title="TrueSolids — Slots cleared"))
            else:
                self._send(json.dumps({"ok": True, "cleared": cleared}).encode(),
                           content_type="application/json; charset=utf-8")
            return
        if self.path.startswith("/temporal/start"):
            ok, msg = _start_temporal_stack()
            self._send(_temporal_page(("OK — " if ok else "Could not start — ") + msg))
            return
        if self.path.startswith("/temporal/stop"):
            _stop_temporal_stack(force=True)
            self._send(_temporal_page("Temporal stopped."))
            return
        if self.path.startswith("/review"):
            if _auth_on() and _current_user(self) is None:
                self._send(_page(auth_pages.login_body("Log in to review.", "/review"),
                                 title="TrueSolids — Login"))
                return
            length = int(self.headers.get("Content-Length", 0))
            data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
            run_key = (data.get("run_key", [""])[0]).strip()
            decision = (data.get("decision", [""])[0]).strip()
            notes = (data.get("notes", [""])[0]).strip()
            if not run_key or not decision or review_store is None:
                self.send_response(302)
                self.send_header("Location", "/review?msg=" + urllib.parse.quote("Missing run_key or decision."))
                self.end_headers()
                return
            try:
                pkg = review_store.decide(run_key, decision, notes)
                lab = review_store.product_label(pkg)
                hs = (pkg.get("human_status") or "").lower()
                title = str(pkg.get("title") or pkg.get("prompt") or run_key)[:60]
                if hs == "approved":
                    flash = f"Approved — left queue · in Gallery: {title}"
                elif hs == "rejected":
                    flash = f"Rejected — left queue: {title}"
                else:
                    flash = f"Recorded: {lab.get('label') or decision}"
                # PRG: land on pending queue (decided item is gone)
                self.send_response(303)
                self.send_header(
                    "Location",
                    "/review?msg=" + urllib.parse.quote(flash),
                )
                self.end_headers()
            except Exception as e:
                self.send_response(302)
                self.send_header(
                    "Location",
                    "/review?msg=" + urllib.parse.quote(f"Error: {e}"),
                )
                self.end_headers()
            return
        if self.path.startswith("/api/gallery/remove") or self.path.startswith("/gallery/remove"):
            if _auth_on() and _current_user(self) is None:
                self._send(json.dumps({"ok": False, "error": "auth required"}).encode("utf-8"),
                           code=401, content_type="application/json; charset=utf-8")
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                ctype = (self.headers.get("Content-Type") or "").lower()
                card_id = ""
                if "application/json" in ctype or (raw or "").strip().startswith("{"):
                    try:
                        payload = json.loads(raw or "{}")
                    except Exception:
                        payload = {}
                    card_id = str(payload.get("id") or payload.get("card_id") or "").strip()
                else:
                    data = urllib.parse.parse_qs(raw)
                    card_id = (data.get("id") or data.get("card_id") or [""])[0].strip()
                if not card_id:
                    self._send(json.dumps({"ok": False, "error": "id required", "removed": 0}).encode("utf-8"),
                               content_type="application/json; charset=utf-8")
                    return
                import gallery_store as _gs
                result = _gs.remove_gallery_card(card_id)
                self._send(json.dumps(result, default=str).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e), "removed": 0}).encode("utf-8"),
                           code=500, content_type="application/json; charset=utf-8")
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
                self._send(_page("<p class='err'>Please enter a prompt.</p><a href='/studio'>back</a>",
                                 mode="product"))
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
            # Durable Temporal is the DEFAULT when the stack is healthy. The clarify form posts a
            # hidden use_temporal=0 plus a checkbox use_temporal=1, so the LAST value reflects the
            # user's choice; with no field at all (e.g. the studio quick form) we default ON.
            # Opt out globally with FORGECAD_UI_TEMPORAL=0. Health guards below fall back to direct.
            _uv = data.get("use_temporal")
            if _uv is None:
                use_temporal = os.environ.get("FORGECAD_UI_TEMPORAL", "1") != "0"
            else:
                use_temporal = str(_uv[-1]).strip().lower() not in ("0", "", "false", "off", "no")
            sess = _current_user(self)
            if _auth_on() and sess is None:
                self._send(_page(auth_pages.login_body("Log in to start a run.", "/"),
                                 title="TrueSolids — Login"))
                return
            if _auth_on() and sess:
                user_id = sess.get("username") or "default"
            else:
                user_id = (data.get("user", [""])[0]).strip() or self.headers.get("X-User") or "default"
            os.environ["FORGECAD_USER_ID"] = user_id
            established_qa = []
            for i in range(n):
                q = (data.get(f"q_{i}", [""])[0]).strip()
                a = (data.get(f"a_{i}", [""])[0]).strip()
                if q and a:
                    established_qa.append({"question": q, "answer": a})
            if _run_is_busy():
                self._send(_page(_capacity_error_html(), title="TrueSolids — Capacity"))
                return

            # Never submit durable runs into a dual/foreign Temporal stack — ghost "running"
            # forever and empty exports. Fall back to direct (the RLM path is identical).
            # Concurrent-safe: NEVER kill the worker here (that heartbeat-timeouts sibling runs).
            wanted_temporal = use_temporal
            if use_temporal:
                tstat = _temporal_status()
                if tstat.get("dual_listeners"):
                    print("[ui] dual Temporal listeners — using direct mode", flush=True)
                    use_temporal = False
                elif not tstat.get("grpc_reachable"):
                    print("[ui] Temporal gRPC down — using direct mode", flush=True)
                    use_temporal = False
                elif not _ensure_temporal_worker():
                    print("[ui] no worker available — using direct mode", flush=True)
                    use_temporal = False

            started_temporal = False
            run_link = "/studio"
            if use_temporal:
                # Register run before start so Board shows it immediately
                wid = _start_temporal(prompt, established_qa, image_path)
                if wid:
                    if REGISTRY is not None:
                        try:
                            if not REGISTRY.get(wid):
                                REGISTRY.create(
                                    prompt, user_id=user_id, mode="temporal",
                                    workflow_id=wid, reference_image=image_path or None)
                            REGISTRY.update(wid, status="running", mode="temporal",
                                            workflow_id=wid)
                        except Exception as e:
                            print(f"[ui] registry temporal create: {e}", flush=True)
                    _start_watch_thread(prompt, wid, user_id=user_id)
                    started_temporal = True
                    # Product theater by default; lab status remains for engineering detail
                    run_link = f"/result?run={urllib.parse.quote(wid)}"
            if not started_temporal:
                if wanted_temporal:
                    with _LOCK:
                        _RUN["mode"] = "direct (temporal unavailable — concurrent-safe fallback)"
                rid = None
                if REGISTRY is not None:
                    try:
                        rec = REGISTRY.create(prompt, user_id=user_id, mode="direct",
                                              reference_image=image_path or None)
                        rid = rec["run_id"]
                        run_link = f"/result?run={urllib.parse.quote(rid)}"
                    except RuntimeError as e:
                        self._send(_page(f"<p class='err'>{html.escape(str(e))}</p>"))
                        return
                threading.Thread(
                    target=_do_run,
                    args=(prompt, established_qa, image_path, rid, user_id),
                    daemon=True,
                ).start()
            eng = run_link.replace("/result?", "/status?", 1) if run_link.startswith("/result") else "/board"
            self._send(_page(
                f"<meta http-equiv='refresh' content='1;url={html.escape(run_link)}'>"
                f"<div class='studio-wrap'><h1>Designing &#9654;</h1>"
                f"<p class='studio-lead'>Opening your result theater&hellip; "
                f"(<a href='{html.escape(run_link)}'>{html.escape(run_link)}</a>).</p>"
                f"<p class='note'><a href='{html.escape(eng)}'>Engineering live view</a> · "
                f"<a href='/board'>All jobs board</a></p></div>",
                title="TrueSolids — Started", mode="product"))
        else:
            self._send(_home())


def main():
    port = int(os.environ.get("FORGECAD_UI_PORT", "8765"))
    try:
        if REGISTRY is not None:
            ch = REGISTRY.prune_stale_active(force_clear_abandoned=True)
            n = REGISTRY.active_count()
            print(f"[ui] registry prune: {len(ch)} change(s); active_slots={n}/{REGISTRY.max_concurrent()}",
                  flush=True)
            for c in ch[:8]:
                print(f"     {c.get('run_id')}: {c.get('old_status')}→{c.get('new_status')} ({c.get('reason')})",
                      flush=True)
            blockers = REGISTRY.blocking_runs()
            if blockers:
                print(f"[ui] still blocking capacity: {[b['run_id'] for b in blockers]}", flush=True)
                print("[ui] free slots with: ./scripts/forgecad runs clear", flush=True)
    except Exception as e:
        print(f"[ui] registry prune skipped: {e}", flush=True)
    try:
        _reattach_temporal_watchers()
        print("[ui] reattached Temporal watchers / reconciled disk runs", flush=True)
    except Exception as e:
        print(f"[ui] reattach skipped: {e}", flush=True)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"TrueSolids UI running at http://127.0.0.1:{port}/  (local only; Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down.")
        srv.shutdown()
    finally:
        # Do not force-kill worker if durable runs active (FORGECAD_KEEP_WORKER=1 default)
        _stop_temporal_stack(force=False)


if __name__ == "__main__":
    main()
