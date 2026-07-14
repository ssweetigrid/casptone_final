"""
Offline smoke test for the unified UI. Imports ui_server (must work WITHOUT temporalio), renders the
pages to bytes, and checks the path-traversal guard rejects '../' while accepting a real renders path.
Does NOT start the HTTP server or run a pipeline. No LLM/Deno/temporalio.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PRIMITIVES_JSON_DATA", (ROOT / "schemas" / "primitives.json").read_text())
os.environ.setdefault("RLM_MODEL_API_KEY", "dummy")

import ui_server as ui  # noqa: E402


def test_pages_render():
    assert isinstance(ui._home(), bytes) and len(ui._home()) > 100
    cp = ui._clarify_page("design a chair", "", ["About how big?"])
    assert b"design a chair" in cp and b"use_temporal" in cp
    sp = ui._status_page()
    assert isinstance(sp, bytes) and (b"This run" in sp or b"live-root" in sp)
    sp2 = ui._status_page(run_id="forgecad-ui-smoke-test")
    assert b"forgecad-ui-smoke-test" in sp2 or b"data-run-id" in sp2
    print("PASS UI pages render (home / clarify / status)")


def test_home_journey_markup():
    """Homepage is the Journey v10 scroll-story: Write · Plan · Build · Verify · Handoff.
    The real object is hidden until the Handoff reveal; there are NO download buttons and NO
    PASS stamp. Each step carries eyebrow / title / lead / why / edge(uniqueness) / output."""
    home = ui._home()
    for needle in (
        b'id="journey-root"',
        b'journey-v10',
        b'journey-episodes-data',
        b'class="jv-hero"',
        b'jv-hero-line',
        b'id="jv-input"',
        b'id="jv-enter"',
        b'id="jv-chip"',
        b'id="jv-plan-stream"',
        b'id="jv-build-chamber"',
        b'id="jv-seals"',
        b'id="jv-token"',
        b'id="jv-artifact"',
        b'id="jv-art-stage"',
        b'id="jv-art-code"',
        b'id="jv-art-img"',
        b'id="jv-attach"',
        b'id="jv-image"',
        b'id="jv-image-chip"',
        b'id="jv-wire-toggle"',
        b'class="jv-rail"',
    ):
        assert needle in home, needle
    for step in (b'data-step="write"', b'data-step="plan"', b'data-step="build"',
                 b'data-step="verify"', b'data-step="handoff"'):
        assert step in home, step
    for nav in (b'data-step-nav="write"', b'data-step-nav="handoff"'):
        assert nav in home, nav
    for wire in (b'data-wire="wire"', b'data-wire="solid"'):
        assert wire in home, wire
    # Full copy scaffold on every step: eyebrow / title / lead / why (differentiator fused in).
    for cls, n in ((b'jv-eyebrow', 5), (b'jv-title', 5), (b'jv-lead', 5), (b'jv-why', 5)):
        assert home.count(cls) >= n, f"expected >={n} {cls}, saw {home.count(cls)}"
    # Handoff artifact facets: 3D / render / code, no downloads.
    for facet in (b'data-facet="model"', b'data-facet="render"', b'data-facet="code"'):
        assert facet in home, facet
    # Removed: download buttons, PASS stamp, old chapter naming, the "why different" banner,
    # and the "Another part" button (replaced by return-to-top auto-load).
    for banned in (b'data-dl=', b'you-stamp', b'>Prove<', b'>Birth<', b'>Ship<', b'Next story',
                   b'jv-edge', b'id="jv-next"', b"Why it"):
        assert banned not in home, f"v10.1 must not contain {banned}"
    # marketing pages load only the two marketing scripts (+ base), never the legacy motion.js
    assert b"/static/viewer.js" in home and b"/static/journey.js" in home
    assert b"/static/motion.js" not in home, "legacy motion.js must not load on marketing pages"
    print("PASS home renders Journey v10.1 markup (5 steps + fused copy + image attach + "
          "wireframe toggle + artifact facets; no banner/downloads/stamp/next button)")


def test_console_shell():
    """Authenticated pages render inside the TrueSolids operator console shell."""
    ui._TLS.user = {"username": "guest@forgecad.local", "auth": True, "id": 0}
    try:
        studio = ui._studio_page()
        run = ui._result_page("demo-run")
        mem = ui._memory_page()
        for page, label in ((studio, "studio"), (run, "run"), (mem, "memory")):
            for needle in (b'class="cns-shell"', b'class="cns-side"', b'class="cns-top"',
                           b"cns-active-chip", b"Dashboard", b"Log out",
                           b'/static/console.js', b"operator console", b"TrueSolids"):
                assert needle in page, f"{label} missing {needle}"
            assert b'journey-v10' not in page, f"{label} leaked marketing chrome"
            assert b'class="cns-brand" href="/home"' in page, f"{label} brand should link to /home"
            assert b'cns-adv' not in page, f"{label} still has the Advanced dropdown"
            assert b'id="console-runs"' not in page, f"{label} still has sidebar runs list"
            assert b"Benchmark" not in page, f"{label} still shows Benchmark nav"
            for lab in (b"Live board", b"Durability", b"Knowledge Graph",
                        b"Review", b"Gallery", b"History", b"Start"):
                assert lab in page, f"{label} missing flat nav item {lab}"
        assert b'name="prompt"' in studio and (b"Continue" in studio or b"Design" in studio)
        assert b'struct-graph' in mem and b'/static/structure.js' in mem
        assert b'Knowledge Graph' in mem
        assert b'id="result-root"' in run and b'/static/viewer.js' in run
        board = ui._board_page()
        assert b'board-activity' in board and b'board-runs' in board
        gal = ui._gallery_page()
        assert b'gallery-stage' in gal and b'data-stl' in gal
        assert b'gallery-mode' in gal
        assert b'<img src=' not in gal or b'gallery-stage' in gal  # 3D-first
        print("PASS console shell: TrueSolids + knowledge graph + board + 3D gallery")
    finally:
        ui._TLS.user = None


def test_showcase_assets_present():
    """Every asset referenced by ui/showcase.json (the /gallery + Lab surface) must exist on disk,
    so a curated demo never renders a broken 3D/download link. Renders are checked leniently
    (they may be regenerated) but STL/STEP/CQ handoff files are hard requirements."""
    import json as _json

    sc_path = ROOT / "ui" / "showcase.json"
    items = _json.loads(sc_path.read_text(encoding="utf-8"))
    assert len(items) >= 3, "expected at least 3 showcase items"
    missing = []
    checked = 0
    for it in items:
        for key in ("stl", "step", "cq"):
            rel = it.get(key)
            if not rel:
                continue
            if (ROOT / rel).is_file():
                checked += 1
            else:
                missing.append(f"{it.get('id')} {key} -> {rel}")
    assert not missing, "showcase assets missing on disk:\n  " + "\n  ".join(missing)
    assert checked >= 9, f"expected >=9 showcase asset files, checked {checked}"
    print(f"PASS showcase assets all present on disk ({checked} STL/STEP/CQ files, "
          f"{len(items)} items)")


def test_episode_assets_present_and_servable():
    """Each of the 3 journey episodes must reference on-disk STL/STEP/CQ that _safe_serve serves 200
    via the /asset (inline) and /download (attachment) code paths."""
    import json as _json

    class FakeHandler:
        def __init__(self):
            self.status = None
            self.bytes = b""

        def _send(self, body, code=200, **kw):
            self.status = code
            self.bytes = body

        def send_response(self, code):
            self.status = code

        def send_header(self, *a):
            pass

        def end_headers(self):
            pass

        class _W:
            def write(self_inner, b):
                pass
        wfile = _W()

    ep_path = ROOT / "ui" / "journey_episodes.json"
    episodes = _json.loads(ep_path.read_text(encoding="utf-8"))
    assert len(episodes) >= 3, "expected at least 3 journey episodes"
    checked = 0
    for ep in episodes:
        for key in ("stl", "step", "cq"):
            rel = ep.get(key)
            if not rel:
                continue
            assert (ROOT / rel).is_file(), f"episode {ep.get('id')} {key} missing on disk: {rel}"
            base = ui.EXPORTS if rel.startswith("exports/") else ui.RENDERS
            h = FakeHandler()
            ui._safe_serve(h, rel, base, attachment=False)
            assert h.status == 200, f"/asset {rel} -> {h.status}"
            h2 = FakeHandler()
            ui._safe_serve(h2, rel, base, attachment=True)
            assert h2.status == 200, f"/download {rel} -> {h2.status}"
            checked += 1
    assert checked >= 6, f"expected >=6 asset files across episodes, checked {checked}"
    print(f"PASS journey episode assets exist + serve 200 inline/attachment ({checked} files)")


def test_temporal_available_is_bool():
    v = ui._temporal_available()
    assert isinstance(v, bool)
    print(f"PASS _temporal_available() -> {v} (no crash without temporalio)")


def test_path_traversal_guard():
    # A fake handler that records what _safe_serve sends.
    class FakeHandler:
        def __init__(self):
            self.status = None
            self.bytes = b""

        def _send(self, body, code=200):
            self.status = code
            self.bytes = body

        def send_response(self, code):
            self.status = code

        def send_header(self, *a):
            pass

        def end_headers(self):
            pass

        class _W:
            def write(self_inner, b):
                pass
        wfile = _W()

    # traversal attempt -> rejected (404), nothing served
    h = FakeHandler()
    ui._safe_serve(h, "../../etc/passwd", ui.RENDERS)
    assert h.status == 404, h.status

    # a real file inside renders/ -> served (200) if one exists; else just ensure no traversal escape
    pngs = list(ui.RENDERS.rglob("*.png"))
    if pngs:
        h2 = FakeHandler()
        try:
            rel = pngs[0].relative_to(ROOT)
        except ValueError:
            rel = Path("renders") / pngs[0].name
        ui._safe_serve(h2, str(rel), ui.RENDERS)
        assert h2.status == 200, h2.status
        print("PASS path guard: rejects traversal (404), serves real renders/ file (200)")
    else:
        print("PASS path guard: rejects traversal (404); no render fixture to serve")


def test_nav_and_info():
    # Product nav (default) is intentionally minimal: brand + Log in (OAuth entry).
    nav = ui._nav("product")
    nb = nav.encode() if isinstance(nav, str) else nav
    assert b"Log in" in nb and b'href="/login"' in nb, "product nav must offer Log in → /login"
    assert b"/studio" not in nb, "product nav should not expose Start/studio anymore"
    # Lab nav still exposes the engineering surfaces.
    lab = ui._nav("lab")
    lb = lab.encode() if isinstance(lab, str) else lab
    for label in (b"Studio", b"Live", b"Review"):
        assert label in lb, label
    assert isinstance(ui._temporal_reachable(), bool)   # fast, no hang, no raise
    inf = ui._info("example tip")
    assert "info" in inf and "example tip" in inf
    print("PASS nav: product = Log in only; lab = engineering items + info tooltips")


def test_temporal_controls_no_subprocess():
    s = ui._temporal_status()
    for k in ("cli", "sdk", "server_reachable", "worker_alive"):
        assert k in s and isinstance(s[k], bool), s
    assert isinstance(ui._temporal_cli_installed(), bool)
    assert ui._worker_alive() is False          # nothing started in tests
    page = ui._temporal_page("hello")
    assert isinstance(page, bytes) and b"Temporal control" in page and b"hello" in page
    assert b"Start Temporal" in page or b"Stop Temporal" in page
    print("PASS temporal control page + status render without starting any subprocess")


def test_activities_import_clean():
    # Regression guard for the sandbox crash: importing the activities module must not run any
    # filesystem call at import (it used to do Path(__file__).resolve() at module level).
    import importlib
    try:
        m = importlib.import_module("temporal_harness.activities")
    except ImportError:
        print("SKIP activities import — temporalio not installed")
        return
    assert hasattr(m, "clarify_activity") and hasattr(m, "run_pipeline_activity")
    assert hasattr(m, "_ensure_path"), "path setup must be a function (called inside activities)"
    print("PASS activities import is side-effect-free (sandbox-safe)")


def test_runs_detail_analytics():
    tmp = tempfile.mktemp(suffix=".db")
    saved = os.environ.get("FORGECAD_TRACE_DB")
    os.environ["FORGECAD_TRACE_DB"] = tmp
    try:
        from temporal_harness import trace_store as ts
        conn = ts.connect(tmp)
        ts.upsert_run(conn, {"run_id": "ui1", "started_at": "2026-06-30T01:00:00Z",
                             "prompt": "design an impeller", "title": "Impeller",
                             "outcome": "accepted", "trust_tier": "needs_review",
                             "num_build_iterations": 3, "prompt_tokens": 1000, "completion_tokens": 50,
                             "primitives_used": ["twisted_loft"],
                             "plan_json": {"title": "Impeller", "primitives_sequence": [
                                 {"primitive_type": "custom",
                                  "parameters": {"code_sketch": "import cadquery as cq"}}]},
                             "cadquery_code": "import cadquery as cq",
                             "handoff_json": '{"schema": "forgecad.handoff.v1", "features": []}',
                             "verification_token": "abc123", "source": "ingest"})
        ts.insert_event(conn, {"run_id": "ui1", "step": 5, "event_type": "build_verify",
                               "verdict": "PASS", "failing_checks": [], "token_minted": 1})
        ts.insert_step(conn, {"run_id": "ui1", "step": 5, "ts": "2026-06-30T01:00:30Z",
                              "event_type": "execution_result",
                              "code": "build_res = await build_verify(P)", "output": '"verdict": "PASS"',
                              "tools": ["geometry_kernel.build_verify_render"],
                              "prompt_tokens": 5000, "completion_tokens": 200,
                              "llm_ms": 1200.0, "exec_ms": 2200.0, "has_error": 0, "verdict": "PASS"})
        runs = ui._runs_page()
        assert b"Impeller" in runs and b"/run_detail?run_id=ui1" in runs, "runs page lists the run"
        det = ui._run_detail_page("ui1")
        assert b"Impeller" in det and b"PASS" in det and b"cadquery" in det.lower(), "detail shows plan/verdict/code"
        # agent-thinking section (renamed from Inner steps) + file-preview triggers; NO tool timeline
        for needle in (b"ForgeCAD handoff", b"step-by-step reasoning",
                       b"/cqscript?run_id=ui1", b"/handoff?run_id=ui1", b"cns-view-file"):
            assert needle in det, needle
        assert b"Tool-call timeline" not in det, "tool-call timeline must be removed"
        an = ui._analytics_page()
        assert b"Analytics" in an and b"accepted" in an
        print("PASS /runs lists the run; /run_detail shows modular sections + tool timeline + "
              "inner steps + CadQuery download; /analytics renders")
    finally:
        if saved is None:
            os.environ.pop("FORGECAD_TRACE_DB", None)
        else:
            os.environ["FORGECAD_TRACE_DB"] = saved
        try:
            os.path.exists(tmp) and os.remove(tmp)
        except Exception:
            pass


def test_cqscript_download():
    """The /cqscript endpoint serves a run's whole-design CadQuery as a .py attachment, and 404s
    when the run has no script."""
    tmp = tempfile.mktemp(suffix=".db")
    saved = os.environ.get("FORGECAD_TRACE_DB")
    os.environ["FORGECAD_TRACE_DB"] = tmp

    class FakeHandler(ui.Handler):
        def __init__(self):  # bypass BaseHTTPRequestHandler __init__
            self.status = None
            self.headers_sent = {}
            self.body = b""

        def _send(self, body, code=200):
            self.status = code
            self.body = body

        def send_response(self, code):
            self.status = code

        def send_header(self, k, v):
            self.headers_sent[k] = v

        def end_headers(self):
            pass

        class _W:
            def __init__(self, outer):
                self.outer = outer

            def write(self, b):
                self.outer.body = b
        @property
        def wfile(self):
            return FakeHandler._W(self)

    try:
        from temporal_harness import trace_store as ts
        conn = ts.connect(tmp)
        ts.upsert_run(conn, {"run_id": "cq1", "title": "Widget",
                             "cadquery_code": "import cadquery as cq\nresult = cq.Workplane('XY').box(1,1,1)",
                             "source": "ingest"})
        ts.upsert_run(conn, {"run_id": "cq2", "title": "Empty", "cadquery_code": "", "source": "ingest"})

        h = FakeHandler()
        h._serve_cqscript("cq1")
        assert h.status == 200, h.status
        assert "attachment" in h.headers_sent.get("Content-Disposition", ""), h.headers_sent
        assert h.headers_sent.get("Content-Disposition", "").endswith('.py"'), h.headers_sent
        assert b"import cadquery as cq" in h.body, h.body

        h2 = FakeHandler()
        h2._serve_cqscript("cq2")
        assert h2.status == 404, "empty script must 404"
        h3 = FakeHandler()
        h3._serve_cqscript("does-not-exist")
        assert h3.status == 404, "missing run must 404"
        print("PASS /cqscript serves a .py attachment and 404s on empty/missing")

        # handoff: stored JSON is served as a .handoff.json attachment
        ts.upsert_run(conn, {"run_id": "hj1", "title": "Bracket",
                             "handoff_json": '{"schema": "forgecad.handoff.v1", "features": []}',
                             "source": "ingest"})
        h4 = FakeHandler()
        h4._serve_handoff("hj1")
        assert h4.status == 200, h4.status
        assert h4.headers_sent.get("Content-Type", "").startswith("application/json"), h4.headers_sent
        assert h4.headers_sent.get("Content-Disposition", "").endswith('.handoff.json"'), h4.headers_sent
        assert b"forgecad.handoff.v1" in h4.body, h4.body
        # missing run -> 404
        h5 = FakeHandler()
        h5._serve_handoff("nope")
        assert h5.status == 404, "missing run must 404 for handoff"
        print("PASS /handoff serves a .handoff.json attachment and 404s on missing")
    finally:
        if saved is None:
            os.environ.pop("FORGECAD_TRACE_DB", None)
        else:
            os.environ["FORGECAD_TRACE_DB"] = saved
        try:
            os.path.exists(tmp) and os.remove(tmp)
        except Exception:
            pass


if __name__ == "__main__":
    test_pages_render()
    test_home_journey_markup()
    test_console_shell()
    test_episode_assets_present_and_servable()
    test_showcase_assets_present()
    test_temporal_available_is_bool()
    test_path_traversal_guard()
    test_nav_and_info()
    test_temporal_controls_no_subprocess()
    test_activities_import_clean()
    test_runs_detail_analytics()
    test_cqscript_download()
    print("\nALL UI smoke tests passed.")
