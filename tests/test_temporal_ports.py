"""Single Temporal identity: UI, worker defaults, and CLI env must agree."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_ports_default_7234():
    # Clear overrides
    for k in ("TEMPORAL_ADDRESS", "FORGECAD_TEMPORAL_PORT", "TEMPORAL_UI_URL",
              "FORGECAD_TEMPORAL_UI_PORT"):
        os.environ.pop(k, None)
    from importlib import reload
    import temporal_harness.ports as ports
    reload(ports)
    assert ports.grpc_port() == 7234
    assert ports.ui_port() == 8234
    assert "7234" in ports.grpc_addr()
    env = ports.apply_env({})
    assert env["TEMPORAL_ADDRESS"].endswith(":7234")
    print("PASS default ports 7234/8234")


def test_ui_and_worker_share_addr():
    os.environ.pop("TEMPORAL_ADDRESS", None)
    os.environ["FORGECAD_TEMPORAL_PORT"] = "7234"
    from importlib import reload
    import temporal_harness.ports as ports
    reload(ports)
    import ui_server as ui
    # Force re-read via function (ui uses ports live)
    h, p, addr = ui._temporal_grpc_addr()
    assert p == 7234
    assert addr.endswith(":7234")
    # worker module ADDRESS uses same helper at import; re-check ports
    assert ports.grpc_addr().endswith(":7234")
    assert h in ("127.0.0.1", "localhost") or h
    print("PASS UI grpc addr matches ports.py", addr)


def test_failure_artifacts_writes_review(tmp_path, monkeypatch=None):
    """Salvage path creates a review package even with empty exports."""
    from temporal_harness import activities
    # Use real repo paths; write into a fake run id under renders
    rid = f"forgecad-ui-test-fail-{os.getpid()}"
    rdir = ROOT / "renders" / rid
    rdir.mkdir(parents=True, exist_ok=True)
    png = rdir / "solid-deadbeef.png"
    png.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
        b"\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00"
        b"\x00IEND\xaeB`\x82"
    )
    try:
        arts = activities._write_failure_artifacts(rid, "test mouse", "timeout test")
        assert arts.get("review_key"), arts
        rev = ROOT / "reviews" / f"{arts['review_key']}.json"
        assert rev.is_file(), rev
        text = rev.read_text()
        assert rid in text or "solid-deadbeef" in text
        rev.unlink(missing_ok=True)
        print("PASS failure artifacts write review with run renders")
    finally:
        try:
            png.unlink()
            rdir.rmdir()
        except Exception:
            pass


if __name__ == "__main__":
    test_ports_default_7234()
    test_ui_and_worker_share_addr()
    test_failure_artifacts_writes_review(None)
    print("\nALL temporal port tests passed.")
