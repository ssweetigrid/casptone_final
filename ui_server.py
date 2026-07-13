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

print("Starting ForgeCAD UI server, loading 3D kernels (this may take a few seconds)...", flush=True)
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
    handler._send(_page(body, title="ForgeCAD — Login"))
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
  <p class="login-brand">ForgeCAD</p>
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
    # Unique id per request (ms + counter-ish) so two submits same second never collide
    wid = f"forgecad-ui-{int(time.time() * 1000)}"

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


def _memory_page(object_key: str = None) -> bytes:
    """Colorful structure-memory graph + learning KPIs (proves self-learning)."""
    try:
        import structure_store as _ss
        summ = _ss.summary()
        learn = _ss.learning_report()
        ok_filter = (object_key or "").strip() or ""
    except Exception as e:
        return _page(f"<h1>Memory</h1><p class='err'>structure_store unavailable: "
                     f"{html.escape(str(e))}</p>", wide=True, title="ForgeCAD — Memory")

    kpis = f"""
<div class="kpi-row" style="display:flex;flex-wrap:wrap;gap:12px;margin:12px 0 20px">
  <div class="card" style="min-width:140px;padding:12px"><b>{summ.get('n_cards', 0)}</b><br><span class="note">structure cards</span></div>
  <div class="card" style="min-width:140px;padding:12px"><b>{learn.get('hit_rate', 0)}</b><br><span class="note">seed hit rate</span></div>
  <div class="card" style="min-width:140px;padding:12px"><b>{learn.get('avg_iters_seed') if learn.get('avg_iters_seed') is not None else '—'}</b>
    <br><span class="note">avg BVR when seeded</span></div>
  <div class="card" style="min-width:140px;padding:12px"><b>{learn.get('avg_iters_cold') if learn.get('avg_iters_cold') is not None else '—'}</b>
    <br><span class="note">avg BVR cold</span></div>
  <div class="card" style="min-width:140px;padding:12px"><b>{learn.get('avg_tokens_seed') if learn.get('avg_tokens_seed') is not None else '—'}</b>
    <br><span class="note">avg tokens seeded</span></div>
  <div class="card" style="min-width:140px;padding:12px"><b>{learn.get('avg_tokens_cold') if learn.get('avg_tokens_cold') is not None else '—'}</b>
    <br><span class="note">avg tokens cold</span></div>
  <div class="card" style="min-width:140px;padding:12px"><b>{summ.get('n_human_approved', 0)}</b><br><span class="note">human approved</span></div>
  <div class="card" style="min-width:140px;padding:12px"><b>{summ.get('n_freeform', 0)}</b><br><span class="note">freeform cards</span></div>
</div>
<p class="note">Getting smarter signal: <b>{"yes" if learn.get("getting_smarter_signal") else "building…"}</b>
 — extraction is a <b>structured plan walk</b> (parts + attach), not NLP regex.
 Freeform is in the graph; code is never seeded. Approve in Review promotes confidence.</p>
"""
    filt = html.escape(ok_filter)
    # Task 11: dropdown of recorded object_keys (from structure memory), excluding 'custom'.
    _keys = sorted(k for k in (summ.get("by_object_key") or {}).keys()
                   if k and str(k).lower() != "custom")
    _opts = ['<option value="">All objects</option>']
    for _k in _keys:
        _sel = " selected" if _k == ok_filter else ""
        _cnt = (summ.get("by_object_key") or {}).get(_k)
        _opts.append(f'<option value="{html.escape(str(_k))}"{_sel}>'
                     f'{html.escape(str(_k))} ({html.escape(str(_cnt))})</option>')
    ok_options = "".join(_opts)
    body = f"""
<h1>Structure Memory</h1>
{kpis}
<form method="get" action="/memory" style="margin-bottom:12px">
  <label>Filter object
    <select name="object_key" onchange="this.form.submit()">{ok_options}</select>
  </label>
  <button class="btn" type="submit">Filter</button>
  <a class="btn secondary" href="/memory">Clear</a>
</form>
<div id="mem-controls" class="mem-controls">
  <span class="mem-controls-lab">Show</span>
  <label class="mem-chk"><input type="checkbox" id="f-design" checked> <span style="color:#3b82f6">●</span> Designs</label>
  <label class="mem-chk"><input type="checkbox" id="f-role" checked> <span style="color:#a78bfa">●</span> Roles</label>
  <label class="mem-chk"><input type="checkbox" id="f-approved"> <span style="color:#22c55e">●</span> Approved only</label>
  <label class="mem-chk"><input type="checkbox" id="f-freeform"> <span style="color:#f97316">●</span> Freeform only</label>
  <span class="mem-controls-sep"></span>
  <label class="mem-chk"><input type="checkbox" id="f-mates" checked> <span style="color:#eab308">—</span> MATES</label>
  <label class="mem-chk"><input type="checkbox" id="f-used" checked> <span style="color:#ec4899">- -</span> USED_FROM</label>
</div>
<div id="mem-graph" style="height:560px;border:1px solid #334155;border-radius:12px;background:#0f172a"></div>
<div id="mem-detail" class="card" style="margin-top:16px;padding:12px;min-height:80px">
  <span class="note">Click a design node for details.</span>
</div>
<script src="https://unpkg.com/vis-network/standalone/umd/vis-network.min.js"></script>
<script>
(async function() {{
  const q = new URLSearchParams(location.search);
  const ok = q.get('object_key') || '';
  const url = '/api/structure/graph' + (ok ? ('?object_key=' + encodeURIComponent(ok)) : '');
  let data;
  try {{
    data = await (await fetch(url)).json();
  }} catch (e) {{
    document.getElementById('mem-detail').innerHTML = '<p class="err">Failed to load graph</p>';
    return;
  }}
  if (!data.ok) {{
    document.getElementById('mem-detail').innerHTML = '<p class="err">' + (data.error||'error') + '</p>';
    return;
  }}
  const allNodes = (data.nodes||[]).map(n => ({{
    id: n.id, label: n.label, title: n.title, color: n.color, group: n.group,
    font: {{ color: '#e2e8f0' }}, shape: n.group === 'design' ? 'box' : 'ellipse',
    card_id: n.card_id, object_key: n.object_key, human_approved: n.human_approved,
    contains_freeform: n.contains_freeform, confidence: n.confidence
  }}));
  const allEdges = (data.edges||[]).map((e,i) => ({{
    id: i, from: e.from, to: e.to, label: e.label || '', dashes: !!e.dashes,
    arrows: e.arrows || undefined, color: e.color || {{ color: '#94a3b8' }},
    font: {{ color: '#94a3b8', size: 10 }}, kind: e.kind
  }}));
  const nodes = new vis.DataSet(allNodes);
  const edges = new vis.DataSet(allEdges);
  const net = new vis.Network(document.getElementById('mem-graph'), {{nodes, edges}}, {{
    physics: {{ stabilization: true, barnesHut: {{ gravitationalConstant: -8000, springLength: 120 }} }},
    interaction: {{ hover: true, tooltipDelay: 80 }},
    edges: {{ smooth: {{ type: 'continuous' }} }},
  }});
  function chk(id) {{ const e = document.getElementById(id); return e ? e.checked : true; }}
  function applyFilter() {{
    const showDesign = chk('f-design'), showRole = chk('f-role');
    const approvedOnly = chk('f-approved'), freeformOnly = chk('f-freeform');
    const showMates = chk('f-mates'), showUsed = chk('f-used');
    const vis_nodes = allNodes.filter(n => {{
      if (n.group === 'design') {{
        if (!showDesign) return false;
        if (approvedOnly && !n.human_approved) return false;
        if (freeformOnly && !n.contains_freeform) return false;
        return true;
      }}
      return showRole;
    }});
    const ids = {{}}; vis_nodes.forEach(n => ids[n.id] = 1);
    const vis_edges = allEdges.filter(e => {{
      if (!ids[e.from] || !ids[e.to]) return false;
      const k = (e.kind || e.label || '').toString().toUpperCase();
      if (k.indexOf('USED') >= 0) return showUsed;
      if (k.indexOf('MATE') >= 0) return showMates;
      return true;
    }});
    nodes.clear(); nodes.add(vis_nodes);
    edges.clear(); edges.add(vis_edges);
  }}
  ['f-design','f-role','f-approved','f-freeform','f-mates','f-used'].forEach(function(id){{
    const el = document.getElementById(id);
    if (el) el.addEventListener('change', applyFilter);
  }});
  applyFilter();
  net.on('click', function(p) {{
    const el = document.getElementById('mem-detail');
    if (!p.nodes || !p.nodes.length) {{
      el.innerHTML = '<span class="note">Click a design node for details.</span>';
      return;
    }}
    const n = nodes.get(p.nodes[0]);
    if (!n) return;
    if (n.group === 'design') {{
      const conn = net.getConnectedNodes(n.id).map(function(id){{ const m = nodes.get(id); return m ? m.label : id; }});
      el.innerHTML = '<h3 style="margin:0 0 10px">' + (n.label||'') + '</h3>'
        + '<div class="mem-fields">'
        + '<div><span class="mem-k">object</span><b>' + (n.object_key||'—') + '</b></div>'
        + '<div><span class="mem-k">card id</span><code>' + (n.card_id||'—') + '</code></div>'
        + '<div><span class="mem-k">confidence</span><b>' + (n.confidence??'—') + '</b></div>'
        + '<div><span class="mem-k">freeform</span>' + (n.contains_freeform ? 'yes' : 'no') + '</div>'
        + '<div><span class="mem-k">human approved</span>' + (n.human_approved ? '<span class="ok">yes</span>' : 'no') + '</div>'
        + '<div><span class="mem-k">connected roles</span>' + (conn.length ? conn.join(', ') : '—') + '</div>'
        + '</div>'
        + '<p class="note" style="margin-top:10px">Extraction is a structured GeometryPlan walk '
        + '(parts + attach mates) — not NLP regex. Freeform code is never seeded; approving in '
        + 'Review promotes confidence.</p>';
    }} else {{
      const users = net.getConnectedNodes(n.id).map(function(id){{ const m = nodes.get(id); return m ? m.label : id; }});
      el.innerHTML = '<h3 style="margin:0 0 8px">Role: ' + (n.label||'') + '</h3>'
        + '<p class="note">A shared part role reused across designs (seat, leg, hub, blade …).</p>'
        + '<div class="mem-fields"><div><span class="mem-k">used in</span>' + (users.length ? users.join(', ') : '—') + '</div></div>';
    }}
  }});
}})();
</script>
<p class="note" style="margin-top:16px">
  CLI: <code>python -m structure_store learning-report</code> ·
  <code>python -m structure_store tree Office</code> ·
  <code>python -m structure_store seed "4-leg stool"</code>
</p>
"""
    return _console_shell(body, active="memory", title="ForgeCAD — Memory", wide=True)


def _load_showcase() -> list:
    """Curated investor demos from ui/showcase.json (fail-open)."""
    try:
        if SHOWCASE_PATH.is_file():
            data = json.loads(SHOWCASE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                out = []
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    ren = item.get("render") or ""
                    if ren and not (ROOT / ren).is_file():
                        continue
                    out.append(item)
                return out
    except Exception as e:
        print(f"[ui] showcase load failed: {e}", flush=True)
    return []


def _asset_url(rel: str) -> str:
    return "/asset?path=" + urllib.parse.quote(str(rel or "").lstrip("/"))


def _dl_url(rel: str) -> str:
    return "/download?path=" + urllib.parse.quote(str(rel or "").lstrip("/"))


def _img_url(rel: str) -> str:
    return "/render?path=" + urllib.parse.quote(str(rel or "").lstrip("/"))


def _nav(mode: str = "product") -> str:
    """Dual chrome: product (users/investors) vs lab (technical presentation)."""
    mode = "lab" if mode == "lab" else "product"
    brand_href = "/" if mode == "product" else "/lab"
    brand = ('<a class="nav-brand" href="' + brand_href + '">'
             '<span class="nav-logo">FC</span>'
             '<span class="nav-title">ForgeCAD'
             f'<span>{"engineering lab" if mode == "lab" else "text → verified CAD"}</span>'
             '</span></a>')
    auth_bit = ""
    if _auth_on():
        auth_bit = ('<a class="btn" href="/login">Log in</a>'
                    '<a class="btn" href="/logout">Log out</a>')

    if mode == "product":
        # Journey site: Logo · Log in only
        brand = ('<a class="nav-brand" href="/">'
                 '<span class="nav-logo">FC</span>'
                 '<span class="nav-title">ForgeCAD</span></a>')
        links = [
            '<a class="btn btn-primary" href="/login">Log in</a>',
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
        ("/temporal", "Temporal"),
        ("/benchmark", "Benchmark"),
        ("/memory", "Memory"),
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


def _page(body: str, *, wide: bool = False, full: bool = False, title: str = "ForgeCAD",
          mode: str = "product", viewer: bool = False) -> bytes:
    if full:
        shell = "shell full"
    elif wide:
        shell = "shell wide"
    else:
        shell = "shell"
    body_cls = "app-body mode-lab" if mode == "lab" else "app-body"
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
<script defer src="/static/forgecad.js"></script>
{viewer_js}
</head>
<body class="{body_cls}">
{_nav(mode)}
<main class="{shell}">{body}</main>
<footer class="app-footer">
  <span>ForgeCAD · RLM proposes · host grades · Geometry OK ≠ product PASS</span>
  <span class="footer-links">
    {footer_lab if mode == "lab" else footer_prod}
  </span>
</footer>
{_view_file_modal_html()}
</body></html>""").encode("utf-8")


def _console_shell(body: str, *, active: str = "", title: str = "ForgeCAD",
                   wide: bool = False, viewer: bool = False) -> bytes:
    """Authenticated console chrome: persistent left sidebar (New design + live Runs list + nav
    + Advanced) · top bar (search · Dashboard · user · Log out) · content. Consistent dark theme.
    Reads the current user from the request-scoped thread-local (_TLS.user)."""
    user = getattr(_TLS, "user", None) or {}
    uname = user.get("username") or "you"
    initial = (str(uname)[:1] or "u").upper()
    viewer_js = '<script defer src="/static/viewer.js"></script>' if viewer else ""
    build = os.environ.get("FORGECAD_BUILD") or "local"

    def nav_item(href, key, label, icon):
        cls = "cns-nav-item" + (" is-active" if active == key else "")
        return (f'<a class="{cls}" href="{href}"><span class="cns-nav-ico">{icon}</span>'
                f'<span class="cns-nav-lab">{label}</span></a>')

    sidebar = (
        '<aside class="cns-side">'
        '<a class="cns-brand" href="/"><span class="cns-logo">FC</span>'
        '<span class="cns-brand-t">ForgeCAD</span></a>'
        '<a class="cns-new" href="/studio"><span class="cns-new-plus">+</span> New design</a>'
        '<div class="cns-runs-head"><span>Runs</span>'
        '<span class="cns-runs-count" id="cns-runs-count"></span></div>'
        '<div class="cns-runs" id="console-runs">'
        '<p class="cns-runs-empty">Loading…</p></div>'
        '<nav class="cns-nav">'
        + nav_item("/review", "review", "Review", "&#10003;")
        + nav_item("/gallery", "gallery", "Gallery", "&#9635;")
        + nav_item("/board", "board", "Live board", "&#8776;")
        + nav_item("/temporal", "temporal", "Durability", "&#9203;")
        + nav_item("/benchmark", "benchmark", "Benchmark", "&#9636;")
        + nav_item("/memory", "memory", "Memory", "&#9672;")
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
        f'<a class="cns-top-link{" is-active" if active == "home" else ""}" href="/home">Dashboard</a>'
        f'<span class="cns-user"><span class="cns-avatar">{html.escape(initial)}</span>'
        f'<span class="cns-uname">{html.escape(str(uname))}</span></span>'
        '<a class="cns-logout" href="/logout">Log out</a>'
        '</header>'
    )
    main_cls = "cns-main wide" if wide else "cns-main"
    return (f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Syne:wght@500;600;700;800&family=Geist:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<link rel="stylesheet" href="/static/forgecad.css">
<script defer src="/static/forgecad.js"></script>
<script defer src="/static/console.js"></script>
{viewer_js}
</head>
<body class="app-body cns-body">
<div class="cns-shell">
{sidebar}
<div class="cns-col">
{topbar}
<main class="{main_cls}" data-active="{html.escape(active)}">{body}</main>
</div>
</div>
{_view_file_modal_html()}
</body></html>""").encode("utf-8")


def _dashboard_body(summary: dict) -> str:
    """Rich operator dashboard: headline stats + active + recent, all linked to /run."""
    s = summary or {}
    n = int(s.get("n_runs") or 0)
    passed = int(s.get("geometry_pass") or 0)
    rate = f"{round(100 * passed / n)}%" if n else "—"
    pin = int(s.get("prompt_tokens") or 0)
    pout = int(s.get("completion_tokens") or 0)
    pcached = int(s.get("cached_tokens") or 0)
    cost = s.get("est_cost") or 0
    uname = html.escape(str(s.get("username") or "you"))

    def card(v, label, accent=""):
        return (f'<div class="dash-card {accent}"><div class="dash-v">{v}</div>'
                f'<div class="dash-l">{label}</div></div>')

    cards = "".join([
        card(f"{n:,}", "Designs run"),
        card(f"{passed:,}", "Builds passed", "ok"),
        card(rate, "Pass rate"),
        card(f"{pin:,}", "Tokens in"),
        card(f"{pout:,}", "Tokens out"),
        card(f"{pcached:,}", "Cached"),
        card(f"${cost}", "Est. cost", "accent"),
    ])
    active_rows = ""
    for r in (s.get("active") or []):
        rid = html.escape(str(r.get("run_id") or ""))
        pin_ = int(r.get("prompt_tokens") or 0)
        pout_ = int(r.get("completion_tokens") or 0)
        pcac_ = int(r.get("cached_tokens") or 0)
        pcost_ = r.get("est_cost") or 0
        active_rows += (
            f'<a class="dash-run dash-active-run" data-run-id="{rid}" href="/run?run={rid}">'
            f'<span class="cns-run-dot run"></span>'
            f'<span class="dash-run-t">{html.escape(str(r.get("prompt") or rid))}</span>'
            f'<span class="dash-run-usage">'
            f'<span data-k="tin">{pin_:,}</span> in · <span data-k="tout">{pout_:,}</span> out · '
            f'<span data-k="cached">{pcac_:,}</span> cached · $<span data-k="cost">{pcost_}</span>'
            f'</span>'
            f'<span class="cns-run-badge run">{html.escape(str(r.get("status") or "running"))}</span></a>')
    active_html = active_rows or ('<p class="note">No active runs. Start a '
                                  '<a href="/studio">New design</a>.</p>')
    rows = ""
    for r in (s.get("recent") or [])[:20]:
        rid = html.escape(str(r.get("run_id") or ""))
        v = str(r.get("final_verdict") or "—")
        vcls = "ok" if v.upper() == "PASS" else ("err" if v.upper() == "FAIL" else "")
        rows += (f'<tr><td><a href="/run?run={rid}">'
                 f'{html.escape(str(r.get("title") or r.get("prompt") or rid)[:52])}</a></td>'
                 f'<td class="{vcls}">{html.escape(v)}</td>'
                 f'<td>{html.escape(str(r.get("prompt_tokens") or 0))}/'
                 f'{html.escape(str(r.get("completion_tokens") or 0))}</td>'
                 f'<td>{html.escape(str(r.get("cached_tokens") or 0))}</td>'
                 f'<td>${html.escape(str(r.get("est_cost") or 0))}</td>'
                 f'<td class="note">{html.escape(str(r.get("started_at") or "")[:16].replace("T", " "))}</td></tr>')
    recent_html = (f'<div class="tablewrap"><table><tr><th>design</th><th>verdict</th>'
                   f'<th>tok in/out</th><th>cached</th><th>cost</th><th>when</th></tr>{rows}</table></div>') if rows \
        else '<p class="note">No runs attributed yet — finish a run to see it here.</p>'
    note = html.escape(s.get("cost_note") or "")
    # Live usage for active runs + whole-page auto-refresh every 5s.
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
          set('cached',(u.cached_tokens||0).toLocaleString());
          set('cost', u.est_cost!=null?u.est_cost:'0');
        }).catch(function(){});
    });
  }
  poll();
  setInterval(poll, 5000);
  // refresh recent/stats every 5s by reloading the dashboard body (cheap, keeps it fully live)
  setInterval(function(){
    fetch('/api/me',{cache:'no-store'}).then(function(r){return r.json();}).then(function(){}).catch(function(){});
  }, 5000);
})();
</script>"""
    return (f'<div class="dash-head"><h1>Dashboard</h1>'
            f'<span class="dash-user"><span class="cns-avatar">{uname[:1].upper()}</span>{uname}</span>'
            f'<span class="spacer"></span>'
            f'<a class="btn-primary" href="/studio" style="text-decoration:none">+ New design</a></div>'
            f'<p class="note">Your designs, host verifications, token usage and estimated cost — '
            f'everything links through to the run. Active usage updates live (5s).</p>'
            + (f'<p class="note">{note}</p>' if note else '')
            + f'<div class="dash-cards">{cards}</div>'
            + f'<div class="section-card"><h2>Active now</h2>{active_html}</div>'
            + f'<div class="section-card"><h2>Recent runs</h2>{recent_html}</div>'
            + refresh_js)


def _showcase_cards_html(items: list = None, *, limit: int = None) -> str:
    import base64
    items = items if items is not None else _load_showcase()
    if limit:
        items = items[:limit]
    cards = []
    for it in items:
        payload_obj = {
            "id": it.get("id"),
            "title": it.get("title"),
            "blurb": it.get("blurb"),
            "tags": it.get("tags") or [],
            "render": it.get("render"),
            "stl": it.get("stl"),
            "step": it.get("step"),
            "cq": it.get("cq"),
            "handoff": it.get("handoff"),
        }
        b64 = base64.b64encode(
            json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        tags = it.get("tags") or []
        tag_html = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in tags)
        ren = it.get("render") or ""
        cards.append(
            f'<button type="button" class="showcase-card" data-showcase-b64="{b64}" '
            f'data-tags="{html.escape(",".join(tags))}">'
            f'<img src="{html.escape(_img_url(ren))}" alt="{html.escape(it.get("title") or "")}" loading="lazy">'
            f'<div class="sc-body"><h3>{html.escape(it.get("title") or "")}</h3>'
            f'<p>{html.escape(it.get("blurb") or "")}</p>'
            f'<div class="tag-row">{tag_html}</div></div></button>'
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
    return _page(body, full=True, title="ForgeCAD — Make it solid.",
                 mode="product", viewer=True)

def _studio_page() -> bytes:
    """Get Started — calm create surface."""
    body = """
<div class="studio-wrap studio-calm">
  <h1 class="mkt-promise mkt-promise-sm">Describe it.</h1>
  <p class="studio-lead">We’ll return host-verified CAD you can download.</p>
  <div class="studio-card">
    <form method="POST" action="/clarify" enctype="multipart/form-data">
      <textarea id="studio-prompt" name="prompt" rows="5"
        placeholder="e.g. centrifugal compressor impeller with seven blades"></textarea>
      <div class="studio-examples">
        <button type="button" data-example="design a centrifugal compressor impeller">Impeller</button>
        <button type="button" data-example="design a mug with handle, 100mm tall">Mug</button>
        <button type="button" data-example="design a mounting flange with lofted neck">Flange</button>
        <button type="button" data-example="design a simple bicycle frame assembly">Bicycle</button>
      </div>
      <div class="studio-row" style="margin-top:20px">
        <div class="studio-field">
          <label class="muted">Reference image (optional)</label>
          <input type="file" name="image" accept="image/*">
        </div>
        <button type="submit" class="btn-primary" id="studio-design-btn">Design</button>
      </div>
    </form>
  </div>
</div>
<script>
(function(){
  var form = document.querySelector('.studio-card form');
  var btn = document.getElementById('studio-design-btn');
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
    return _console_shell(body, active="new", title="ForgeCAD — New design")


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
      </div>
      <div id="result-stl" class="stl-viewer-host" data-mode="solid">
        <div class="stl-viewer-loading">3D appears when STL is ready. Multi-view previews stream below.</div>
        <div class="axis-gizmo" aria-hidden="true">
          <span class="ax ax-x">X</span><span class="ax ax-y">Y</span><span class="ax ax-z">Z</span>
        </div>
      </div>
      <img id="result-preview-img" alt="Latest preview" class="result-preview-img" style="display:none">
      <div class="preview-strip" id="result-strip" data-gallery></div>
    </div>
    <div class="result-side">
      <div class="card result-status-card">
        <h2>Status</h2>
        <div id="result-badge" class="product-badge warn"><span class="pb-dot"></span> Starting…</div>
        <p class="note" id="result-phase">Connecting to run…</p>
        <div class="download-row" id="result-downloads"></div>
        <p style="margin-top:18px">
          <a class="btn" id="result-eng-link" href="/run_detail?run_id={html.escape(rid)}">Full trace &amp; agent steps →</a>
          <a class="btn" href="/review">Review queue</a>
        </p>
        <p class="note" style="margin-top:12px">Geometry OK means host verify PASS + token.
        Product PASS still needs human Approve.</p>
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
/* result viewer layout: padding + image ratio + axis gizmo (Task 6) */
.result-main .stl-viewer-host{position:relative}
.axis-gizmo{position:absolute;right:14px;bottom:14px;width:54px;height:54px;pointer-events:none;
  opacity:.85;z-index:5}
.axis-gizmo .ax{position:absolute;font:700 11px 'JetBrains Mono',monospace;left:50%;top:50%}
.axis-gizmo .ax::before{content:'';position:absolute;left:-2px;top:50%;height:2px;transform-origin:left center}
.axis-gizmo .ax-x{color:#f85149;transform:translate(0,-6px)}
.axis-gizmo .ax-x::before{width:22px;background:#f85149;transform:rotate(0deg)}
.axis-gizmo .ax-y{color:#3fb950;transform:translate(-16px,10px)}
.axis-gizmo .ax-y::before{width:22px;background:#3fb950;transform:rotate(-120deg)}
.axis-gizmo .ax-z{color:#4f8bff;transform:translate(-2px,-20px)}
.axis-gizmo .ax-z::before{width:22px;background:#4f8bff;transform:rotate(-90deg)}
.result-preview-img{display:block;width:100%;max-height:340px;aspect-ratio:4/3;object-fit:contain;
  background:#0a0d12;border-radius:10px;margin-top:16px}
.result-main .preview-strip{margin-top:18px;padding-top:16px;border-top:1px solid #21262d}
.result-main .preview-strip img{max-height:96px;object-fit:contain;border-radius:8px}
.param-card{padding:0;overflow:hidden}
.param-head{display:flex;align-items:center;justify-content:space-between;padding:14px 16px;
  border-bottom:1px solid #21262d;letter-spacing:.06em}
.param-title{font-size:12px;color:#8b949e;font-weight:600}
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
  var runId = root.getAttribute('data-run-id') || '';
  var rowsEl = document.getElementById('param-rows');
  var countEl = document.getElementById('param-count');
  var verdictEl = document.getElementById('param-verdict');
  var stateNote = document.getElementById('param-state-note');
  var dlEl = document.getElementById('param-downloads');
  var exportNote = document.getElementById('param-export-note');
  var previewImg = document.getElementById('result-preview-img');
  var original = {};   // id -> original value
  var params = [];
  var timer = null;

  function setVerdict(txt, cls){ verdictEl.textContent = txt; verdictEl.className = 'param-verdict ' + (cls||''); }
  function fmt(v, isInt){ return isInt ? String(Math.round(v)) : String(Math.round(v*1000)/1000); }

  function currentOverrides(){
    return params.map(function(p){
      var inp = document.getElementById('num_'+p.id);
      return {seq_id: p.seq_id, field: p.field, value: parseFloat(inp.value)};
    });
  }

  async function rebuild(save){
    setVerdict('rebuilding…','busy');
    try{
      var r = await fetch(save ? '/api/save_variant' : '/api/rebuild', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({run_id: runId, params: currentOverrides()})
      });
      var res = await r.json();
      if(res.verdict === 'PASS'){
        setVerdict(save ? 'saved ✓' : 'Geometry OK', 'ok');
        if(res.render_url && previewImg){ previewImg.src = res.render_url + '&_t=' + Date.now();
          previewImg.style.display = 'block'; }
        if(res.downloads && res.downloads.length){
          dlEl.innerHTML = res.downloads.map(function(d){
            return '<a class="btn" href="'+d.url+'">'+d.name.split('.').pop().toUpperCase()+'</a>';}).join(' ');
          exportNote.textContent = res.downloads.length + ' file(s) ready';
        }
        stateNote.textContent = save ? 'Saved as a new variant (original preserved).'
                                     : 'Rebuilt + verified. Download or Save.';
      } else {
        setVerdict('Geometry FAIL', 'fail');
        stateNote.textContent = 'FAIL: ' + ((res.failing_checks||[]).join(', ') || res.error || 'verify failed') + ' — export blocked.';
      }
    }catch(e){ setVerdict('error','fail'); stateNote.textContent = 'Rebuild error: '+e; }
  }
  function scheduleRebuild(){ clearTimeout(timer); timer = setTimeout(function(){ rebuild(false); }, 450); }

  function renderRows(){
    countEl.textContent = '('+params.length+')';
    if(!params.length){ rowsEl.innerHTML = '<p class="note">No adjustable numeric parameters for this design.</p>'; return; }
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
      rng.addEventListener('input', function(){ num.value = fmt(parseFloat(rng.value),p.is_int); scheduleRebuild(); });
      num.addEventListener('change', function(){ rng.value = num.value; scheduleRebuild(); });
    });
    rowsEl.querySelectorAll('button[data-step]').forEach(function(b){
      b.addEventListener('click', function(){
        var p = params.find(function(x){ return x.id === b.getAttribute('data-id'); });
        var num = document.getElementById('num_'+p.id), rng = document.getElementById('rng_'+p.id);
        var nv = parseFloat(num.value) + (b.getAttribute('data-step')==='up'? p.step : -p.step);
        nv = Math.max(p.min, Math.min(p.max, nv));
        num.value = fmt(nv,p.is_int); rng.value = nv; scheduleRebuild();
      });
    });
  }

  async function load(){
    try{
      var r = await fetch('/api/params?run='+encodeURIComponent(runId));
      var data = await r.json();
      params = data.params || [];
      renderRows();
    }catch(e){ rowsEl.innerHTML = '<p class="err">Failed to load parameters: '+e+'</p>'; }
  }
  var saveBtn = document.getElementById('param-save');
  if(saveBtn) saveBtn.addEventListener('click', function(){ rebuild(true); });
  var resetBtn = document.getElementById('param-reset');
  if(resetBtn) resetBtn.addEventListener('click', function(){
    params.forEach(function(p){
      var num = document.getElementById('num_'+p.id), rng = document.getElementById('rng_'+p.id);
      if(num){ num.value = fmt(original[p.id],p.is_int); } if(rng){ rng.value = original[p.id]; }
    });
    stateNote.textContent = 'Reset to original values.'; rebuild(false);
  });
  load();
})();
</script>
"""
    return _console_shell(body, active="runs", title="ForgeCAD — Run", wide=True, viewer=True)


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
    return _page(body, wide=True, title="ForgeCAD — Lab", mode="lab")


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
""", active="new", title="ForgeCAD — Clarify")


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
            final_html += _final_panel(r)
        except Exception as e:
            final_html += f"<p class='note'>(final panel unavailable: {html.escape(str(e))})</p>"
        final_html += "</div>"
    elif st.get("status") == "failed":
        final_html = f"<div class='section-card'><p class='err'>FAILED: {html.escape(str(st.get('error')))}</p>"
        try:
            final_html += _final_panel(None)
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
    return _console_shell(body, active="runs", title="ForgeCAD — Run", wide=True, viewer=True)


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
        return _console_shell(body, active="review", title="ForgeCAD — Review")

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
<form method="POST" action="/review" class="card review-actions" style="margin-top:12px">
  <input type="hidden" name="run_key" value="{html.escape(rk)}">
  <label>Notes<input type="text" name="notes" placeholder="optional"></label>
  <div class="review-btn-row">
    <button type="submit" name="decision" value="approve" class="btn-approve">Approve → product PASS</button>
    <button type="submit" name="decision" value="reject" class="btn-reject">Reject</button>
  </div>
</form>"""
        level = lab.get("level")
        bcls = {"pass": "on", "fail": "off", "review": "warn"}.get(level, "off")
        rk_q = urllib.parse.quote(str(rk))
        view_files = (
            f'<p class="file-view-row" style="margin-top:8px">'
            f'<button type="button" class="btn cns-view-file" data-file-url="/cqscript?run_id={rk_q}" '
            f'data-file-name="{html.escape(str(pkg.get("title") or rk))}.cq.py">View CadQuery (.py)</button> '
            f'<button type="button" class="btn cns-view-file" data-file-url="/handoff?run_id={rk_q}" '
            f'data-file-name="{html.escape(str(pkg.get("title") or rk))}.handoff.json">View handoff (.json)</button></p>'
        )
        cards.append(
            f"<div class='section-card' style='margin-bottom:16px'>"
            f"<h2>{html.escape(str(pkg.get('title') or rk))}</h2>"
            f"<p class='note'><b>Prompt:</b> {html.escape(str(pkg.get('prompt') or ''))}</p>"
            f"<p><span class='badge {bcls}'>{html.escape(lab.get('label') or '')}</span> "
            f"<span class='note'>{html.escape(lab.get('detail') or '')}</span></p>"
            f"<p><b>Geometry:</b> {html.escape(str(pkg.get('geometry_status')))} · "
            f"<b>Human:</b> {html.escape(hs)} · <b>Trust:</b> {html.escape(str(pkg.get('trust_tier')))}</p>"
            f"<ul>{reasons}</ul>"
            f"<p><b>Downloads:</b> {' · '.join(arts) or '—'}</p>{view_files}"
            f"<div class='review-render'>{rend}</div>{form}</div>"
        )
    body = (f"{note}<h1>Human review queue</h1>"
            "<p class='note'>Platform PASS = Geometry OK + human Approve after inspecting "
            "STL and multi-view renders. Fidelity is non-blocking for geometry tokens but "
            "blocks auto-certified product PASS.</p>"
            + "".join(cards)
            + """
<style>
.review-render .imgs img{max-height:300px;aspect-ratio:4/3;object-fit:contain;background:#0a0d12;border-radius:10px}
.review-actions .review-btn-row{display:flex;gap:12px;margin-top:12px;flex-wrap:wrap}
.review-actions .btn-approve,.review-actions .btn-reject{
  flex:1;min-width:160px;padding:11px 18px;border-radius:10px;font-weight:700;font-size:14px;
  cursor:pointer;border:1px solid transparent;text-align:center}
.review-actions .btn-approve{background:#e3b341;color:#1a1205;border-color:#f0c14b}
.review-actions .btn-approve:hover{background:#f0c14b}
.review-actions .btn-reject{background:#da3633;color:#fff;border-color:#f85149}
.review-actions .btn-reject:hover{background:#f85149}
</style>""")
    return _console_shell(body, active="review", title="ForgeCAD — Review", wide=True)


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
    return _console_shell(body, active="benchmark", title="ForgeCAD — Benchmark")


def _gallery_page(run: str = None) -> bytes:
    """Product gallery: curated showcase by default; ?run= for lab full dumps."""
    run = (run or "").strip()
    # Default product surface — curated investor showcase
    if run in ("", "showcase", "product", "work"):
        items = _load_showcase()
        body = f"""
<div class="mkt-section mkt-work-page">
  <p class="mkt-eyebrow">Work</p>
  <h1 class="mkt-h2">Real exports</h1>
  <div class="filter-row">
    <button type="button" class="active" data-filter="all">All</button>
    <button type="button" data-filter="single_solid">Single solid</button>
    <button type="button" data-filter="assembly">Assembly</button>
    <button type="button" data-filter="custom">Custom</button>
    <button type="button" data-filter="joints">Joints</button>
  </div>
  <div class="work-grid">{_showcase_cards_html(items)}</div>
  <p class="mkt-caption" style="margin-top:28px">
    <a href="/studio">Start</a> · <a href="/gallery?run=current">Lab renders</a>
  </p>
</div>
"""
        return _console_shell(body, active="gallery", title="ForgeCAD — Gallery", wide=True, viewer=True)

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
    return _console_shell(body, active="gallery", title="ForgeCAD — Gallery", wide=True)


def _board_page() -> bytes:
    """Live multi-run board — polls /api/runs + optional focused timeline."""
    cap = REGISTRY.max_concurrent() if REGISTRY else 1
    body = f"""
<div class="status-head">
  <h1>Live Board</h1>
  <span class="badge on" id="board-cap">0 / {cap} active</span>
  <a class="btn" href="/" style="text-decoration:none">+ New run</a>
</div>

<div class="board-layout">
  <div class="section-card board-list-card">
    <h2 style="margin-top:0">Active &amp; recent</h2>
    <div id="board-runs" class="board-runs">
      <p class="note">Loading…</p>
    </div>
  </div>
  <div class="section-card board-detail-card">
    <h2 style="margin-top:0">Run trace <span class="note" id="board-focus-id"></span></h2>
    <p class="note" id="board-focus-meta">Click a run to see its step-by-step agent trace —
    what the RLM thought, its input, and the host/kernel output for each step.</p>
    <div id="board-trace" class="board-trace">
      <p class="note">No run selected.</p>
    </div>
    <details style="margin-top:14px"><summary class="note">Host tool timeline</summary>
      <div id="board-timeline" class="board-timeline mono-scroll">
        <p class="note">No run selected.</p>
      </div>
    </details>
    <p class="note" style="margin-top:12px;margin-bottom:0">
      <a id="board-open-live" href="/status">Open focused Live view →</a>
      · <a href="/api/runs">raw JSON</a>
      · <a href="/api/health">health</a>
    </p>
  </div>
</div>

<style>
.board-trace{{display:flex;flex-direction:column;gap:8px;max-height:66vh;overflow:auto}}
.board-trace details{{border:1px solid #21262d;border-radius:10px;background:#0d1117;overflow:hidden}}
.board-trace summary{{list-style:none;cursor:pointer;display:flex;align-items:center;gap:10px;
  padding:10px 14px;font-size:13px}}
.board-trace summary::-webkit-details-marker{{display:none}}
.board-trace .tn{{font-family:'JetBrains Mono',monospace;color:#6e7681;min-width:34px}}
.board-trace .th{{color:#c9d1d9;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}}
.board-trace .chip{{font-size:10px;padding:2px 7px;border-radius:20px;font-weight:700}}
.board-trace .chip.ok{{background:rgba(63,185,80,.18);color:#3fb950}}
.board-trace .chip.err{{background:rgba(248,81,73,.18);color:#f85149}}
.board-trace .lab{{font-size:10px;letter-spacing:.05em;color:#6e7681;text-transform:uppercase;padding:8px 14px 2px}}
.board-trace pre{{margin:0 14px 12px;padding:10px 12px;background:#010409;border:1px solid #161b22;
  border-radius:8px;font-family:'JetBrains Mono',monospace;font-size:11.5px;line-height:1.55;
  color:#c9d1d9;max-height:280px;overflow:auto;white-space:pre-wrap}}
.board-trace pre.out{{color:#8b949e}}
</style>
<script>
window.__FORGECAD_BOARD__ = true;
(function(){{
  function esc(s){{return String(s==null?'':s).replace(/[&<>]/g,function(c){{
    return {{'&':'&amp;','<':'&lt;','>':'&gt;'}}[c];}});}}
  var host = document.getElementById('board-trace');
  var meta = document.getElementById('board-focus-meta');
  function renderTrace(steps, rid){{
    if(!host) return;
    if(!steps || !steps.length){{ host.innerHTML = '<p class="note">No trace steps recorded for this run yet.</p>';
      if(meta) meta.textContent = 'Run '+rid+' — no steps yet.'; return; }}
    if(meta) meta.textContent = steps.length + ' step(s) for run '+rid;
    host.innerHTML = steps.map(function(s){{
      var chip = s.verdict==='PASS' ? '<span class="chip ok">PASS</span>' :
                 s.verdict==='FAIL' ? '<span class="chip err">FAIL</span>' : '';
      if(s.error) chip += '<span class="chip err">error</span>';
      var h = '<details><summary><span class="tn">#'+esc(s.step)+'</span>'+chip+
              '<span class="th">'+esc(s.thought||('step '+s.step))+'</span></summary>';
      if(s.input) h += '<div class="lab">input · what the RLM ran</div><pre>'+esc(s.input)+'</pre>';
      if(s.output) h += '<div class="lab">output · host / kernel response</div><pre class="out">'+esc(s.output)+'</pre>';
      return h + '</details>';
    }}).join('');
  }}
  async function loadTrace(rid){{
    if(!rid || !host) return;
    host.innerHTML = '<p class="note">Loading trace…</p>';
    try{{ var r = await fetch('/api/trace/'+encodeURIComponent(rid));
      var d = await r.json(); renderTrace(d.steps||[], rid); }}
    catch(e){{ host.innerHTML = '<p class="err">Failed to load trace: '+e+'</p>'; }}
  }}
  document.addEventListener('click', function(ev){{
    var row = ev.target.closest && ev.target.closest('.board-row');
    if(row && row.dataset.runId) loadTrace(row.dataset.runId);
  }});
  // auto-load the first run's trace shortly after the board populates
  setTimeout(function(){{
    var first = document.querySelector('.board-row');
    if(first && first.dataset.runId) loadTrace(first.dataset.runId);
  }}, 1500);
}})();
</script>
"""
    return _console_shell(body, active="board", title="ForgeCAD — Live Board", wide=True)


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
    return _console_shell("\n".join(out), active="runs", title="ForgeCAD — Runs")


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

    # ---- 1b. Agent trace (reliable: JSONL primary, SQLite fallback) --------
    try:
        _tsteps = _trace_steps(run_id)
    except Exception:
        _tsteps = []
    if _tsteps:
        b.append("<h2>Agent trace " + _info("Per-step: what the RLM ran (input) and the host/kernel "
                 "response (output). JSONL log primary, trace-store fallback.") + "</h2>")
        b.append(_trace_html(_tsteps))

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
    b.append("<p class='file-view-row'>"
             f"<button type='button' class='btn cns-view-file' data-file-url='/cqscript?run_id={rid}' "
             f"data-file-name='{html.escape(str(run.get('title') or rid))}.cq.py'>View CadQuery (.py)</button> "
             f"<button type='button' class='btn cns-view-file' data-file-url='/handoff?run_id={rid}' "
             f"data-file-name='{html.escape(str(run.get('title') or rid))}.handoff.json'>View handoff (.json)</button>"
             "</p>"
             "<p class='note'>Opens a preview — copy or download from there. Nothing downloads on a stray click.</p>")
    if not (code and str(code).strip()):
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

    # ---- 6. Inner steps — full code + output + tokens + latency -------------
    if steps:
        b.append("<h2>Agent &mdash; step-by-step reasoning &amp; actions " + _info("The RLM's "
                 "complete per-step working: the exact code it generated (its decision/action, "
                 "including any CadQuery and its reasoning written as comments) and the response that "
                 "came back, with tokens and timing. Captured from the run log.")
                 + "</h2>"
                 "<p class='note'>The exact code and comments the agent wrote each step — for this "
                 "code-RLM, its reasoning <b>is</b> the code it writes.</p>")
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
    return _console_shell("\n".join(b), active="runs", title="ForgeCAD — Run detail")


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
    return _console_shell(f"<h1>Analytics</h1><p>{badges}</p><pre class='box'>" + html.escape(rep) + "</pre>", active="board", title="ForgeCAD — Analytics")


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

    # Recent durable runs — every Temporal run, linked to its detail + the Temporal Web UI workflow.
    dur_html = ""
    try:
        rows = REGISTRY.list_runs(limit=80) if REGISTRY is not None else []
        durs = [r for r in rows if (r.get("mode") == "temporal") or r.get("workflow_id")]
        ns = os.environ.get("TEMPORAL_NAMESPACE", "default")
        ui_base = str(s.get("web_ui_url") or _temporal_ui_url()).rstrip("/")
        items = []
        for r in durs[:30]:
            rid = r.get("run_id") or r.get("workflow_id") or ""
            wid = r.get("workflow_id") or rid
            title = r.get("title") or r.get("prompt") or rid
            status = str(r.get("status") or "?")
            live = status in ("running", "queued")
            wf_link = f"{ui_base}/namespaces/{ns}/workflows/{urllib.parse.quote(str(wid))}"
            items.append(
                f"<tr><td><a href='/run?run={urllib.parse.quote(str(rid))}'>"
                f"{html.escape(str(title)[:60])}</a></td>"
                f"<td><span class='badge {'live' if live else 'on'}'>{html.escape(status)}</span></td>"
                f"<td><code>{html.escape(str(wid))}</code></td>"
                f"<td><a href='{html.escape(wf_link)}' target='_blank' rel='noopener'>Temporal &#8599;</a></td></tr>")
        if items:
            dur_html = ("<div class='section-card'><h2>Recent durable runs</h2>"
                        "<div class='tablewrap'><table><tr><th>run</th><th>status</th>"
                        "<th>workflow id</th><th>Web&nbsp;UI</th></tr>" + "".join(items)
                        + "</table></div></div>")
        else:
            dur_html = ("<div class='section-card'><h2>Recent durable runs</h2>"
                        "<p class='note'>No durable runs yet — start one from "
                        "<a href='/studio'>New design</a> (durable is the default when Temporal is "
                        "healthy) and it will appear here and in the Temporal Web UI.</p></div>")
    except Exception as e:
        print(f"[ui] durable runs list failed: {e}", flush=True)
        dur_html = ""

    body = (f"<h1>Temporal control {_info('Multi-signal health: gRPC, Web UI, worker, ownership.')}</h1>"
            + note + badges + f"<div style='margin:12px 0'>{toggle}</div>" + dash + hint + dur_html)
    wt = _tail(LOGS / "temporal_worker.log")
    stlog = _tail(LOGS / "temporal_server.log")
    if wt:
        body += "<div class='section-card'><h2>worker log (tail)</h2><pre class='box'>" + html.escape(wt) + "</pre></div>"
    if stlog:
        body += "<div class='section-card'><h2>server log (tail)</h2><pre class='box'>" + html.escape(stlog) + "</pre></div>"
    return _console_shell(body, active="temporal", title="ForgeCAD — Durability")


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


def _load_run_plan(run_id: str):
    """Load a run's plan dict: trace_store first (plan_json), then plan_store 'latest'. Fail-open."""
    plan = None
    try:
        from temporal_harness import trace_store
        conn = trace_store.connect()
        run = trace_store.get_run(conn, run_id) if run_id else None
        if run and isinstance(run.get("plan_json"), dict):
            plan = run["plan_json"]
    except Exception:
        plan = None
    if plan is None and plan_store is not None:
        try:
            plan = plan_store.load_plan("latest")
        except Exception:
            plan = None
    return plan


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
    try:
        edir.mkdir(parents=True, exist_ok=True)
        import cadquery as cq
        stl, step = edir / f"{base}.stl", edir / f"{base}.step"
        cq.exporters.export(solid, str(stl))
        cq.exporters.export(solid, str(step))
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
    return {"ok": True, "verdict": "PASS", "failing_checks": [], "token_minted": token_minted,
            "render_url": render_url, "downloads": downloads, "saved": saved}


# ------------------------------------------------- Per-step agent trace (Task 7)
def _find_run_log(run_id: str):
    """Best-effort map a run_id to its geometry_planning JSONL (head match, else most recent)."""
    try:
        cands = sorted(LOGS.glob("geometry_planning_*.jsonl"),
                       key=lambda x: x.stat().st_mtime, reverse=True)
    except Exception:
        return None
    if run_id:
        needle = str(run_id).replace("forgecad-ui-", "").replace("forgecad-", "")
        for c in cands[:40]:
            try:
                head = c.read_text(errors="ignore")[:8000]
                if run_id in head or (needle and needle in head):
                    return c
            except Exception:
                continue
    return cands[0] if cands else None


def _trace_steps(run_id: str, limit: int = 200) -> list:
    """Normalized per-step agent trace: [{step, thought, input, output, verdict, error}].
    JSONL primary (richest, live), SQLite steps then events fallback. Fail-open -> []."""
    def _head(code: str) -> str:
        for ln in (code or "").splitlines():
            if ln.strip() and not ln.strip().startswith("#"):
                return ln.strip()
        return ""
    steps = []
    try:
        log = _find_run_log(run_id)
        if log:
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
        for r in trace_store.steps_for(conn, run_id):
            code = (r.get("code") or "").strip()
            steps.append({"step": r.get("step"), "thought": _head(code)[:160],
                          "input": code[:6000], "output": str(r.get("output") or "")[:8000],
                          "verdict": r.get("verdict"), "error": bool(r.get("has_error"))})
        if steps:
            return steps[-limit:]
        for e in trace_store.events_for(conn, run_id):
            steps.append({"step": e.get("step"), "thought": e.get("event_type") or "",
                          "input": "", "output": str(e.get("detail") or ""),
                          "verdict": e.get("verdict"), "error": False})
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
                             title="ForgeCAD — Log in", mode="product"))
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
                self._send(json.dumps({"ok": True, "run_id": rid, "steps": steps}).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e), "steps": []}).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/showcase":
            self._send(json.dumps(_load_showcase()).encode("utf-8"),
                       content_type="application/json; charset=utf-8")
        elif parsed.path == "/api/params":
            # Editable numeric params derived from a run's plan (for the result-page sliders).
            try:
                rid = (qs.get("run") or [None])[0]
                plan = _load_run_plan(rid)
                params = _extract_plan_params(plan) if isinstance(plan, dict) else []
                obj = {"ok": bool(plan), "run_id": rid, "params": params,
                       "title": (plan or {}).get("title") if isinstance(plan, dict) else None}
                self._send(json.dumps(obj).encode("utf-8"),
                           content_type="application/json; charset=utf-8")
            except Exception as e:
                self._send(json.dumps({"ok": False, "error": str(e), "params": []}).encode("utf-8"),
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
            self._send(_review_page((qs.get("run") or [""])[0] or None))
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
        elif parsed.path == "/board":
            self._send(_board_page())
        elif parsed.path == "/memory":
            self._send(_memory_page(object_key=(qs.get("object_key") or [None])[0]))
        elif parsed.path == "/api/structure/graph":
            try:
                import structure_store as _ss
                payload = _ss.graph_payload(object_key_filter=(qs.get("object_key") or [None])[0])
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
            self._send(_page(_login_page_body(), title="ForgeCAD — Log in", mode="product"))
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
                                 title="ForgeCAD — Log in", mode="product"))
                return
            email = _oauth_exchange_google(code, _oauth_redirect_uri(self))
            if not email:
                self._send(_page(_login_page_body("Google sign-in failed — please try again."),
                                 title="ForgeCAD — Log in", mode="product"))
                return
            self._login_and_redirect(email, "/studio")
            return
        elif parsed.path == "/register":
            if _auth_on():
                self._send(_page(auth_pages.register_body() if auth_pages else "",
                                 title="ForgeCAD — Register"))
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
                self._send(_page(_login_page_body("Please log in."), title="ForgeCAD — Log in",
                                 mode="product"))
            else:
                uname = (user or {}).get("username") or "default"
                summary = user_dashboard.user_summary(uname) if user_dashboard else {"username": uname}
                inner = _dashboard_body(summary)
                self._send(_console_shell(inner, active="home",
                                          title="ForgeCAD — Dashboard", wide=True))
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
                plan = _load_run_plan(run_id)
                if not isinstance(plan, dict):
                    self._send(json.dumps({"ok": False, "verdict": "FAIL",
                                           "error": "no plan for this run"}).encode("utf-8"),
                               content_type="application/json; charset=utf-8")
                    return
                edited = _apply_plan_params(plan, overrides)
                save = self.path.startswith("/api/save_variant")
                result = _rebuild_and_export(edited, run_id, save=save)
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
                                 title="ForgeCAD — Login"))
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
                                 title="ForgeCAD — Login"))
            except Exception as e:
                self._send(_page(auth_pages.register_body(str(e)), title="ForgeCAD — Register"))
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
                    title="ForgeCAD — Slots cleared"))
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
                                 title="ForgeCAD — Login"))
                return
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
                                 title="ForgeCAD — Login"))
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
                self._send(_page(_capacity_error_html(), title="ForgeCAD — Capacity"))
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
                title="ForgeCAD — Started", mode="product"))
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
    print(f"ForgeCAD UI running at http://127.0.0.1:{port}/  (local only; Ctrl+C to stop)", flush=True)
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
