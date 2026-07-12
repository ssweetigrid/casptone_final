"""
Task 2 (offline): renders now live in per-run subfolders (renders/<run_label>/...). The UI must
find + serve them again (the per-run-folder change had broken display because the UI globbed only
the top level and built basename-only URLs). Backward-compat: a legacy top-level PNG still resolves.

No LLM/Deno/temporalio. Creates a throwaway subfolder under renders/ and cleans it up.
"""
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PRIMITIVES_JSON_DATA", (ROOT / "schemas" / "primitives.json").read_text())
os.environ.setdefault("RLM_MODEL_API_KEY", "dummy")

import ui_server as ui  # noqa: E402

# 1x1 PNG
_PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
        b"\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00"
        b"\x00IEND\xaeB`\x82")


class FakeHandler:
    def __init__(self):
        self.status = None
    def _send(self, body, code=200):
        self.status = code
    def send_response(self, code):
        self.status = code
    def send_header(self, *a):
        pass
    def end_headers(self):
        pass
    class _W:
        def write(self, b):
            pass
    wfile = _W()


def _serve(path_arg):
    h = FakeHandler()
    ui._safe_serve(h, path_arg, ui.RENDERS)
    return h.status


def test_subfolder_renders_found_and_served():
    label = f"_test_run_{os.getpid()}"
    sub = ui.RENDERS / label
    sub.mkdir(parents=True, exist_ok=True)
    solid = sub / "solid-deadbeef.png"
    final = sub / "output_Test_Widget.png"
    legacy = ui.RENDERS / f"output_Legacy_{os.getpid()}.png"   # top-level, backward-compat
    created = []
    try:
        for p in (solid, final, legacy):
            p.write_bytes(_PNG)
            created.append(p)
        since = time.time() - 30

        found = ui._recent_renders(since, limit=20)
        assert solid in found, "subfolder solid-*.png must be found by _recent_renders (rglob)"
        assert final in found, "subfolder output_*.png must be found"
        assert legacy in found, "legacy top-level PNG must still be found (backward-compat)"

        # URL carries the subfolder, not just the basename
        url = ui._render_url(final)
        assert url.startswith("renders/") and label in url, url
        assert _serve(url) == 200, f"subfolder render must serve 200 via {url}"

        # _resolve_render handles absolute, ROOT-relative, and bare-name references
        assert ui._resolve_render(str(final)) == final, "absolute path under renders/ resolves"
        assert ui._resolve_render(f"renders/{label}/output_Test_Widget.png") == final, "ROOT-rel resolves"
        assert ui._resolve_render("solid-deadbeef.png") == solid, "bare name resolves via rglob"
        assert ui._resolve_render("/etc/passwd") is None, "paths outside renders/ are rejected"

        print("PASS subfolder renders found by rglob, served via subfolder URL, resolved 3 ways; "
              "legacy top-level still works")
    finally:
        for p in created:
            try:
                p.exists() and p.unlink()
            except Exception:
                pass
        try:
            sub.exists() and sub.rmdir()
        except Exception:
            pass


if __name__ == "__main__":
    test_subfolder_renders_found_and_served()
    print("\nALL render-subfolder tests passed.")
