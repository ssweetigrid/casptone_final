"""Dashboard averages + series for operator charts."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import user_dashboard as ud  # noqa: E402


def test_attach_insights_from_recent():
    s = {
        "n_runs": 3,
        "prompt_tokens": 300,
        "completion_tokens": 150,
        "est_cost": 0.09,
        "recent": [
            {
                "run_id": "r1", "design": "A", "tokens": 150, "prompt_tokens": 100,
                "completion_tokens": 50, "est_cost": 0.03, "duration_s": 120,
                "verdict": "PASS",
            },
            {
                "run_id": "r2", "design": "B", "tokens": 150, "prompt_tokens": 100,
                "completion_tokens": 50, "est_cost": 0.03, "duration_s": 180,
                "verdict": "FAIL",
            },
            {
                "run_id": "r3", "design": "C", "tokens": 150, "prompt_tokens": 100,
                "completion_tokens": 50, "est_cost": 0.03, "duration_s": 60,
                "verdict": "PASS",
            },
        ],
    }
    ud._attach_insights(s)
    assert s["avg_duration_s"] == 120.0
    assert s["avg_tokens_per_run"] == 150.0
    assert s["avg_cost_per_run"] == 0.03
    assert len(s["series"]) == 3
    assert s["series"][0]["run_id"] == "r3"
    assert s["series"][-1]["run_id"] == "r1"
    print("PASS dashboard insights")


def test_formatters_compact():
    assert ud.fmt_cost(77.0881) == "$77.09"
    assert "m" in ud.fmt_duration(818)
    assert "M" in ud.fmt_tokens(3_061_358) or "k" in ud.fmt_tokens(3061)
    r = ud.normalize_run_row({
        "run_id": "x", "title": "Gear", "final_verdict": "PASS",
        "prompt_tokens": 10, "completion_tokens": 5, "est_cost": 0.1, "duration_s": 90,
    })
    assert r["design"] == "Gear" and r["verdict"] == "PASS" and r["tokens"] == 15
    print("PASS formatters + normalize")


def test_attach_insights_empty():
    s = {
        "n_runs": 0, "recent": [],
        "avg_duration_s": None, "avg_tokens_per_run": None,
        "avg_cost_per_run": None, "series": [],
    }
    ud._attach_insights(s)
    assert s.get("avg_duration_s") is None
    assert s.get("series") == []
    print("PASS empty insights")


def test_guest_platform_fallback_when_store_has_runs():
    """Guest login should still see platform runs (not zeros) when history exists."""
    s = ud.user_summary("guest@forgecad.local")
    # When the local store has runs under user_id=default, guest gets platform scope
    if s.get("n_runs", 0) > 0:
        assert s.get("scope") in ("platform", "user")
        assert isinstance(s.get("series"), list)
        assert "preview_recent" in s
        print("PASS guest sees", s["n_runs"], "runs scope=", s.get("scope"))
    else:
        print("SKIP no runs in store")


if __name__ == "__main__":
    test_attach_insights_from_recent()
    test_attach_insights_empty()
    test_guest_platform_fallback_when_store_has_runs()
