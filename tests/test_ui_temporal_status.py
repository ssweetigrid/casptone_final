"""
Lightweight tests for Temporal multi-signal health + UI payload shape.
No live server required for the status truth table.
"""
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import ui_server as u  # noqa: E402

ok = 0
total = 0


def check(label, cond, detail=""):
    global ok, total
    total += 1
    ok += bool(cond)
    print(f"  [{'OK ' if cond else '!! '}] {label}" + (f" — {detail}" if detail and not cond else ""))


# Foreign gRPC (Docker) + dead Web UI → partial + foreign_grpc
# Port must match whatever _temporal_grpc_addr resolves (default 7234 via ports.py).
_host, _gport, _ = u._temporal_grpc_addr()
with mock.patch.object(u, "_tcp_reachable",
                       side_effect=lambda h, p, timeout=0.25: int(p) == int(_gport)), \
     mock.patch.object(u, "_http_reachable", return_value=False), \
     mock.patch.object(u, "_server_proc_alive", return_value=False), \
     mock.patch.object(u, "_worker_alive", return_value=False), \
     mock.patch.object(u, "_dual_temporal_listeners", return_value=False), \
     mock.patch.object(u, "_temporal_cli_installed", return_value=True), \
     mock.patch.object(u, "_temporal_available", return_value=True):
    s = u._temporal_status()
    check("foreign gRPC flagged", s["foreign_grpc"] is True)
    check("health partial when only foreign gRPC", s["health"] == "partial")
    check("web_ui not reachable", s["web_ui_reachable"] is False)

# Fully healthy (single stack)
with mock.patch.object(u, "_tcp_reachable", return_value=True), \
     mock.patch.object(u, "_http_reachable", return_value=True), \
     mock.patch.object(u, "_server_proc_alive", return_value=True), \
     mock.patch.object(u, "_worker_alive", return_value=True), \
     mock.patch.object(u, "_dual_temporal_listeners", return_value=False), \
     mock.patch.object(u, "_temporal_cli_installed", return_value=True), \
     mock.patch.object(u, "_temporal_available", return_value=True):
    s = u._temporal_status()
    check("healthy when grpc+web+worker", s["health"] == "healthy")
    check("not foreign when owned", s["foreign_grpc"] is False)

# Dual listeners never healthy
with mock.patch.object(u, "_tcp_reachable", return_value=True), \
     mock.patch.object(u, "_http_reachable", return_value=True), \
     mock.patch.object(u, "_server_proc_alive", return_value=True), \
     mock.patch.object(u, "_worker_alive", return_value=True), \
     mock.patch.object(u, "_dual_temporal_listeners", return_value=True), \
     mock.patch.object(u, "_temporal_cli_installed", return_value=True), \
     mock.patch.object(u, "_temporal_available", return_value=True):
    s = u._temporal_status()
    check("dual listeners → partial", s["health"] == "partial")
    check("dual listeners → foreign", s["foreign_grpc"] is True)
    check("dual_listeners flag", s.get("dual_listeners") is True)

# All off
with mock.patch.object(u, "_tcp_reachable", return_value=False), \
     mock.patch.object(u, "_http_reachable", return_value=False), \
     mock.patch.object(u, "_server_proc_alive", return_value=False), \
     mock.patch.object(u, "_worker_alive", return_value=False), \
     mock.patch.object(u, "_dual_temporal_listeners", return_value=False):
    s = u._temporal_status()
    check("off when nothing up", s["health"] == "off")

# Payload shape
p = u._status_payload()
for k in ("status", "mode_html", "verdicts_html", "renders_html", "steps_html",
          "log_text", "final_html", "gallery_url"):
    check(f"payload has {k}", k in p)

# Pages render without exception
home = u._home()
check("home is product marketing", b"Make it solid" in home)
check("home is single journey", b"journey-root" in home and b"chapter-write" in home)
check("home has Write composer", b"nano-composer" in home and b"write-enter" in home)
check("home has plan stream", b"plan-stream" in home)
check("home has six chapters", home.count(b"journey-chapter") >= 6)
check("home has no multi work grid", b"work-3d-card" not in home)
check("studio page builds", b"Describe it" in u._studio_page() or b"studio-prompt" in u._studio_page())
check("lab home builds", b"Engineering Lab" in u._lab_home())
check("home loads design system", b"/static/forgecad.css" in u._home())
check("status is live-root (no meta refresh)", b"live-root" in u._status_page()
      and b"http-equiv='refresh'" not in u._status_page())
check("gallery page builds", b"Gallery" in u._gallery_page("current"))
check("board page builds", b"Live runs board" in u._board_page())
check("board has poll root", b"board-runs" in u._board_page())
check("product nav has Start", "/studio" in u._nav("product") and "Start" in u._nav("product"))
check("product nav hides Lab", "/lab" not in u._nav("product"))
check("lab nav includes Live board", "/board" in u._nav("lab"))
check("lab nav has More menu", "More" in u._nav("lab") or "more-toggle" in u._nav("lab"))
check("lab nav shows Temporal chip", "Temporal" in u._nav("lab"))
check("humanize stale worker", "Stale Temporal worker" in u._humanize_temporal_error(
    "NotFoundError: Activity function create_run_activity is not registered"))

print(f"\n{ok}/{total} ui temporal/status checks passed", "✓" if ok == total else "✗")
sys.exit(0 if ok == total else 1)
