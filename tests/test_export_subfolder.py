"""
Task 3 (offline, deterministic): exports are folded per-run via FORGECAD_EXPORT_DIR (mirroring the
renders foldering), with a FLAT fallback when the env is unset — so existing direct-call code paths
and unit tests keep writing to exports/ exactly as before.

Builds a real box solid through the kernel (no Deno/LLM) and checks where _best_effort_salvage writes.
"""
import os
import sys
import shutil
import tempfile
from pathlib import Path

os.environ.setdefault("RLM_MODEL_API_KEY", "dummy")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PRIMITIVES_JSON_DATA", (ROOT / "schemas" / "primitives.json").read_text())

import orchestrator as orch  # noqa: E402


def _reqs():
    return {"functional": [], "environmental_thermal": [], "structural": [], "manufacturing_cost": []}


def _sound_plan():
    return {"title": "Export Dir Probe Box", "assembly_kind": "single_solid",
            "overall_dimensions": {"width": 30, "length": 30, "height": 30},
            "engineering_requirements": _reqs(), "assumptions": [],
            "primitives_sequence": [
                {"sequence_id": 1, "name": "body", "primitive_type": "box",
                 "parameters": {"length": 30, "width": 30, "height": 30}, "operation": "new",
                 "rationale": "a single sound box for the export-dir foldering test"}]}


def _clean_sessions_for(title):
    safe = title.replace(" ", "_")
    d = ROOT / "sessions"
    if not d.exists():
        return
    for p in d.glob("*.json"):
        if safe.replace(" ", "_")[:50] in p.name or "Export_Dir_Probe" in p.name:
            try:
                p.unlink()
            except Exception:
                pass


def test_export_dir_env_folders_exports():
    tmp = Path(tempfile.mkdtemp(prefix="forgecad_exp_"))
    rtmp = Path(tempfile.mkdtemp(prefix="forgecad_rnd_"))
    old_e, old_r = os.environ.get("FORGECAD_EXPORT_DIR"), os.environ.get("FORGECAD_RENDER_DIR")
    os.environ["FORGECAD_EXPORT_DIR"] = str(tmp)
    os.environ["FORGECAD_RENDER_DIR"] = str(rtmp)
    try:
        outs = orch._best_effort_salvage(_sound_plan())
        assert outs, "a sound plan must salvage"
        exp = [o for o in outs if str(o).endswith((".stl", ".step"))]
        assert exp, outs
        for o in exp:
            assert Path(o).parent == tmp, f"export {o} must be inside FORGECAD_EXPORT_DIR {tmp}"
            assert Path(o).exists(), o
        print(f"PASS exports honor FORGECAD_EXPORT_DIR -> {tmp}")
    finally:
        (os.environ.__setitem__("FORGECAD_EXPORT_DIR", old_e) if old_e is not None
         else os.environ.pop("FORGECAD_EXPORT_DIR", None))
        (os.environ.__setitem__("FORGECAD_RENDER_DIR", old_r) if old_r is not None
         else os.environ.pop("FORGECAD_RENDER_DIR", None))
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(rtmp, ignore_errors=True)
        _clean_sessions_for("Export Dir Probe Box")


def test_export_flat_fallback_when_env_unset():
    # No FORGECAD_EXPORT_DIR -> writes to the flat exports/ dir (backward-compat for direct calls).
    old_e, old_r = os.environ.pop("FORGECAD_EXPORT_DIR", None), os.environ.pop("FORGECAD_RENDER_DIR", None)
    flat = ROOT / "exports"
    try:
        outs = orch._best_effort_salvage(_sound_plan())
        assert outs, "a sound plan must salvage"
        exp = [o for o in outs if str(o).endswith((".stl", ".step"))]
        assert exp, outs
        for o in exp:
            assert Path(o).parent == flat, f"with env unset, export {o} must be flat in {flat}"
        print("PASS exports fall back to flat exports/ when FORGECAD_EXPORT_DIR is unset")
    finally:
        for o in (exp if "exp" in dir() else []):
            try:
                Path(o).exists() and Path(o).unlink()
            except Exception:
                pass
        for ext in (".stl", ".step", ".handoff.json", ".cq.py"):
            p = flat / f"besteffort_Export_Dir_Probe_Box{ext}"
            try:
                p.exists() and p.unlink()
            except Exception:
                pass
        if old_e is not None:
            os.environ["FORGECAD_EXPORT_DIR"] = old_e
        if old_r is not None:
            os.environ["FORGECAD_RENDER_DIR"] = old_r
        # also remove the flat render the salvage wrote
        rp = ROOT / "renders" / "besteffort_Export_Dir_Probe_Box.png"
        try:
            rp.exists() and rp.unlink()
        except Exception:
            pass
        _clean_sessions_for("Export Dir Probe Box")


if __name__ == "__main__":
    test_export_dir_env_folders_exports()
    test_export_flat_fallback_when_env_unset()
    print("\nALL export-subfolder tests passed.")
