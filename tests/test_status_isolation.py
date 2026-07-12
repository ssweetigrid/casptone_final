"""
Regression: Live /api/status must NEVER mix renders or JSONL steps across concurrent runs.

Root cause this locks down:
  - `_recent_renders(start_ts)` rglob'd ALL run folders by mtime → phone-stand PNGs on a mouse run
  - `_current_log_file(start_ts)` picked newest JSONL by mtime → phone-stand AI steps on a mouse run
  - `/api/status?run=` only patched prompt/log, left renders_html/steps_html global

No LLM / Deno / Temporal. Creates throwaway folders under renders/ + logs/.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("PRIMITIVES_JSON_DATA", (ROOT / "schemas" / "primitives.json").read_text())
os.environ.setdefault("RLM_MODEL_API_KEY", "dummy")

import ui_server as ui  # noqa: E402
from run_registry import REGISTRY  # noqa: E402

# 1x1 PNG
_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00"
    b"\x00IEND\xaeB`\x82"
)


def _write_log(name: str, run_folder: str, product: str) -> Path:
    p = ui.LOGS / name
    # Mimic real geometry_planning JSONL: agent code mentions product + tool embeds render path
    events = [
        {"level": 30, "run_id": f"rlm-{product}", "depth": 0, "event_type": "agent_start"},
        {
            "level": 30,
            "run_id": f"rlm-{product}",
            "depth": 0,
            "step": 1,
            "event_type": "execution_result",
            "code": f'plan = {{"title": "{product}"}}',
            "output": (
                f'{{"png_path": "{ROOT}/renders/{run_folder}/solid-abc123.png", '
                f'"title": "{product}"}}'
            ),
            "hasError": False,
        },
        {
            "level": 30,
            "run_id": f"rlm-{product}",
            "depth": 0,
            "step": 2,
            "event_type": "execution_result",
            "code": "build_verify_render(plan)",
            "output": '{"verdict": "FAIL", "checks": [{"name": "islands", "passed": false}]}',
            "hasError": False,
        },
    ]
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return p


def test_renders_for_run_never_cross_folders():
    mouse = f"_iso_mouse_{os.getpid()}"
    phone = f"_iso_phone_{os.getpid()}"
    mdir = ui.RENDERS / mouse
    pdir = ui.RENDERS / phone
    mdir.mkdir(parents=True, exist_ok=True)
    pdir.mkdir(parents=True, exist_ok=True)
    mp = mdir / "solid-mouse.png"
    pp = pdir / "solid-phone.png"
    created = [mp, pp]
    try:
        mp.write_bytes(_PNG)
        time.sleep(0.05)
        pp.write_bytes(_PNG)  # newer mtime — old bug would prefer this for any start_ts

        only_mouse = ui._renders_for_run(run_id=mouse)
        only_phone = ui._renders_for_run(run_id=phone)
        assert mp in only_mouse and pp not in only_mouse, only_mouse
        assert pp in only_phone and mp not in only_phone, only_phone

        # _all_run_renders with label must not fall back to global rglob when folder empty-ish
        empty = ui._all_run_renders(run_label=f"_no_such_run_{os.getpid()}")
        assert empty == []
        print("PASS renders scoped to run folder only")
    finally:
        for p in created:
            try:
                p.unlink()
            except Exception:
                pass
        for d in (mdir, pdir):
            try:
                d.rmdir()
            except Exception:
                pass


def test_log_file_for_run_matches_by_render_path_not_mtime():
    mouse = f"_iso_mouse_log_{os.getpid()}"
    phone = f"_iso_phone_log_{os.getpid()}"
    # phone log is NEWER — old _current_log_file would always pick it
    lm = _write_log(f"_test_mouse_{os.getpid()}.jsonl", mouse, "Ergonomic Gaming Mouse")
    # rename pattern expected by glob
    lm2 = ui.LOGS / f"geometry_planning_test_mouse_{os.getpid()}.jsonl"
    lm.rename(lm2)
    time.sleep(0.05)
    lp = _write_log(f"geometry_planning_test_phone_{os.getpid()}.jsonl", phone, "Adjustable Phone Stand")

    try:
        got_m = ui._log_file_for_run(run_id=mouse)
        got_p = ui._log_file_for_run(run_id=phone)
        assert got_m is not None and got_m.resolve() == lm2.resolve(), got_m
        assert got_p is not None and got_p.resolve() == lp.resolve(), got_p

        # Unknown run_id must NOT silently return the newest sibling log
        assert ui._log_file_for_run(run_id=f"forgecad-ui-nope-{os.getpid()}") is None
        print("PASS log resolution is run-scoped (content match), not newest-mtime")
    finally:
        for p in (lm2, lp):
            try:
                p.unlink()
            except Exception:
                pass


def test_status_payload_isolation_two_registry_runs():
    mouse_id = f"forgecad-ui-iso-mouse-{os.getpid()}"
    phone_id = f"forgecad-ui-iso-phone-{os.getpid()}"
    mdir = ui.RENDERS / mouse_id
    pdir = ui.RENDERS / phone_id
    mdir.mkdir(parents=True, exist_ok=True)
    pdir.mkdir(parents=True, exist_ok=True)
    (mdir / "solid-mouse.png").write_bytes(_PNG)
    time.sleep(0.05)
    (pdir / "solid-phone.png").write_bytes(_PNG)

    lm = ui.LOGS / f"geometry_planning_iso_mouse_{os.getpid()}.jsonl"
    lp = ui.LOGS / f"geometry_planning_iso_phone_{os.getpid()}.jsonl"
    lm.write_text(
        json.dumps({
            "step": 1, "event_type": "execution_result",
            "code": 'plan={"title":"Mouse"}',
            "output": f'png at {ROOT}/renders/{mouse_id}/solid-mouse.png mouse body',
            "hasError": False, "depth": 0,
        }) + "\n",
        encoding="utf-8",
    )
    time.sleep(0.05)
    lp.write_text(
        json.dumps({
            "step": 1, "event_type": "execution_result",
            "code": 'plan={"title":"Phone Stand"}',
            "output": f'png at {ROOT}/renders/{phone_id}/solid-phone.png phone stand base',
            "hasError": False, "depth": 0,
        }) + "\n",
        encoding="utf-8",
    )

    # Seed registry as concurrent-ish history
    with REGISTRY._lock:
        REGISTRY._runs[mouse_id] = {
            "run_id": mouse_id,
            "status": "running",
            "prompt": "design a gaming mouse",
            "user_id": "default",
            "mode": "direct",
            "workflow_id": None,
            "result": None,
            "error": None,
            "log": ["[mouse] step 1"],
            "start_ts": time.time() - 30,
            "end_ts": None,
            "review_key": None,
            "timeline": [],
        }
        REGISTRY._runs[phone_id] = {
            "run_id": phone_id,
            "status": "running",
            "prompt": "Create an adjustable phone stand",
            "user_id": "default",
            "mode": "direct",
            "workflow_id": None,
            "result": None,
            "error": None,
            "log": ["[phone] step 1"],
            "start_ts": time.time() - 10,
            "end_ts": None,
            "review_key": None,
            "timeline": [],
        }
        # poison global _RUN as phone (simulates last-started stomp)
        with ui._LOCK:
            ui._RUN.update(
                status="running",
                prompt="Create an adjustable phone stand",
                run_id=phone_id,
                start_ts=time.time() - 10,
                log=["global phone log"],
                mode="direct",
                result=None,
                error=None,
                review_key=None,
            )

    try:
        mouse_payload = ui._status_payload(run_id=mouse_id)
        phone_payload = ui._status_payload(run_id=phone_id)

        assert mouse_payload["run_id"] == mouse_id
        assert phone_payload["run_id"] == phone_id
        assert "gaming mouse" in (mouse_payload.get("prompt") or "").lower()
        assert "phone stand" in (phone_payload.get("prompt") or "").lower()

        # Renders HTML must only reference this run's folder
        assert mouse_id in (mouse_payload.get("renders_html") or "")
        assert phone_id not in (mouse_payload.get("renders_html") or "")
        assert phone_id in (phone_payload.get("renders_html") or "")
        assert mouse_id not in (phone_payload.get("renders_html") or "")

        # Steps must come from the matching JSONL (product keyword)
        m_steps = mouse_payload.get("steps_html") or ""
        p_steps = phone_payload.get("steps_html") or ""
        assert "Mouse" in m_steps or "mouse" in m_steps.lower()
        assert "Phone" in p_steps or "phone" in p_steps.lower()
        assert "Phone Stand" not in m_steps and "phone stand" not in m_steps.lower()

        # Narrative log from registry, not global
        assert "mouse" in (mouse_payload.get("log_text") or "").lower()
        assert "phone" not in (mouse_payload.get("log_text") or "").lower() or "[mouse]" in mouse_payload["log_text"]

        print("PASS _status_payload fully isolated by run_id (prompt/renders/steps/log)")
    finally:
        with REGISTRY._lock:
            REGISTRY._runs.pop(mouse_id, None)
            REGISTRY._runs.pop(phone_id, None)
        for p in (lm, lp, mdir / "solid-mouse.png", pdir / "solid-phone.png"):
            try:
                p.unlink()
            except Exception:
                pass
        for d in (mdir, pdir):
            try:
                d.rmdir()
            except Exception:
                pass


def test_review_register_does_not_pull_sibling_renders():
    mouse_id = f"forgecad-ui-iso-rev-m-{os.getpid()}"
    phone_id = f"forgecad-ui-iso-rev-p-{os.getpid()}"
    mdir = ui.RENDERS / mouse_id
    pdir = ui.RENDERS / phone_id
    mdir.mkdir(parents=True, exist_ok=True)
    pdir.mkdir(parents=True, exist_ok=True)
    (mdir / "solid-m.png").write_bytes(_PNG)
    (pdir / "solid-p.png").write_bytes(_PNG)
    try:
        # Even if start_ts is old enough that BOTH folders would match _recent_renders
        rk = ui._register_review_from_result(
            "design a mouse",
            {"ok": True, "title": "Mouse", "verdict": "FAIL", "render": str(mdir / "solid-m.png")},
            start_ts=time.time() - 3600,
            run_id=mouse_id,
        )
        assert rk
        pkg = ui.review_store.load(rk)
        assert pkg is not None
        paths = pkg.get("render_paths") or []
        assert any(mouse_id in p for p in paths), paths
        assert not any(phone_id in p for p in paths), paths
        # cleanup review file
        try:
            (ROOT / "reviews" / f"{rk}.json").unlink()
        except Exception:
            pass
        print("PASS review package only lists this run's renders")
    finally:
        for p in (mdir / "solid-m.png", pdir / "solid-p.png"):
            try:
                p.unlink()
            except Exception:
                pass
        for d in (mdir, pdir):
            try:
                d.rmdir()
            except Exception:
                pass


if __name__ == "__main__":
    test_renders_for_run_never_cross_folders()
    test_log_file_for_run_matches_by_render_path_not_mtime()
    test_status_payload_isolation_two_registry_runs()
    test_review_register_does_not_pull_sibling_renders()
    print("\nALL status-isolation tests passed.")
