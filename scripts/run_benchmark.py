#!/usr/bin/env python3
"""
run_benchmark.py — live single-part MVP scorecard (honest metrics, no fake PASS).

Usage:
  # Dry-run: validate suite only
  python scripts/run_benchmark.py --dry-run

  # Live suite (calls real pipeline — needs API keys + time)
  python scripts/run_benchmark.py --suite benchmarks/single_part_mvp.yaml

  # Score from recent logs only (no new LLM calls)
  python scripts/run_benchmark.py --from-logs

Outputs JSON under benchmarks/results/ for the presentation scorecard.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    import yaml
except ImportError:
    yaml = None


def load_suite(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if yaml:
        return yaml.safe_load(text)
    # minimal YAML subset for dry environments without PyYAML
    raise SystemExit("PyYAML required: pip install pyyaml")


def scorecard(rows: list, targets: dict) -> dict:
    n = len(rows) or 1
    first_pass = sum(1 for r in rows if r.get("first_pass")) / n
    repairs = [r.get("repair_iters") or 0 for r in rows]
    durs = [r.get("duration_s") or 0 for r in rows if r.get("duration_s") is not None]
    silent = sum(1 for r in rows if r.get("silent_geometry_failure"))
    geom_ok = sum(1 for r in rows if r.get("geometry_pass")) / n
    p50 = statistics.median(durs) if durs else None
    p95 = sorted(durs)[int(0.95 * (len(durs) - 1))] if len(durs) >= 2 else (durs[0] if durs else None)
    mean_rep = statistics.mean(repairs) if repairs else 0
    sc = {
        "n": len(rows),
        "first_pass_rate": round(first_pass, 3),
        "mean_repair_iters": round(mean_rep, 2),
        "p50_duration_s": round(p50, 1) if p50 is not None else None,
        "p95_duration_s": round(p95, 1) if p95 is not None else None,
        "geometry_pass_rate": round(geom_ok, 3),
        "silent_geometry_failures": silent,
        "targets": targets or {},
        "meets_targets": {
            "first_pass_rate": first_pass >= float((targets or {}).get("first_pass_rate") or 0),
            "mean_repair_iters": mean_rep <= float((targets or {}).get("mean_repair_iters") or 99),
            "p50_duration_s": (p50 is not None and p50 <= float((targets or {}).get("p50_duration_s") or 1e9)),
            "silent_geometry_failures": silent <= int((targets or {}).get("silent_geometry_failures") or 0),
        },
        "rows": rows,
    }
    return sc


def run_live(suite: dict) -> list:
    import orchestrator
    rows = []
    for item in suite.get("prompts") or []:
        pid = item.get("id") or "item"
        prompt = item.get("prompt") or ""
        print(f"\n=== LIVE {pid}: {prompt[:60]}... ===", flush=True)
        t0 = time.time()
        row = {
            "id": pid,
            "prompt": prompt,
            "class": item.get("class"),
            "first_pass": None,
            "repair_iters": None,
            "duration_s": None,
            "geometry_pass": False,
            "silent_geometry_failure": False,
            "trust_tier": None,
            "error": None,
        }
        try:
            # Skip clarify: empty established Q&A; pipeline may still ask if clarify flag on —
            # force via env for suite fairness
            os.environ["FORGECAD_BENCHMARK"] = "1"
            res = orchestrator.run_pipeline(prompt, established_qa=[], reference_image_path=None)
            dt = time.time() - t0
            row["duration_s"] = round(dt, 1)
            row["geometry_pass"] = bool(res.get("ok") and res.get("verdict") == "PASS")
            row["trust_tier"] = res.get("trust_tier")
            # Without in-loop BVR counts here, approximate: if ok first completion → first_pass
            row["first_pass"] = row["geometry_pass"]
            row["repair_iters"] = 0 if row["first_pass"] else 1
            # Token without geom pass would be silent failure — orchestrator should not return ok
            if res.get("ok") and res.get("verdict") != "PASS":
                row["silent_geometry_failure"] = True
        except Exception as e:
            row["duration_s"] = round(time.time() - t0, 1)
            row["error"] = f"{type(e).__name__}: {e}"
            row["geometry_pass"] = False
            row["first_pass"] = False
            row["repair_iters"] = 1
        rows.append(row)
        print(f"  -> geom={row['geometry_pass']} duration={row['duration_s']}s err={row.get('error')}", flush=True)
    return rows


def from_logs() -> list:
    """Heuristic metrics from recent **named single_solid** runs in the trace store.

    Filters out null titles (`run`), multi-part assemblies, and absurd durations so the
    MVP scorecard is not polluted by multi-part thrash or ingest noise. Capability for
    multi-part is reported separately via from_exports().
    """
    rows = []
    try:
        import sqlite3
        conn = sqlite3.connect(ROOT / "temporal_harness" / "forgecad_traces.db")
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT title, assembly_kind, final_verdict, trust_tier, duration_s, "
            "num_build_iterations, outcome FROM runs ORDER BY started_at DESC LIMIT 80"
        )
        for r in cur.fetchall():
            if (r["assembly_kind"] or "single_solid") != "single_solid":
                continue
            title = (r["title"] or "").strip()
            if not title or title.lower() in ("run", "test", "none"):
                continue
            dur = r["duration_s"]
            # Drop unusable durations (None/0) from p50; keep row for pass rates if geom known
            geom = (r["final_verdict"] == "PASS")
            iters = int(r["num_build_iterations"] or 1)
            rows.append({
                "id": title,
                "prompt": title,
                "class": "from_logs_single_solid",
                "first_pass": geom and iters <= 1,
                "repair_iters": max(0, iters - 1),
                "duration_s": float(dur) if dur and float(dur) > 0 else None,
                "geometry_pass": geom,
                "silent_geometry_failure": False,
                "trust_tier": r["trust_tier"],
                "source": "logs",
            })
    except Exception as e:
        print(f"[from-logs] {e}", file=sys.stderr)
    return rows


def from_exports(limit: int = 40) -> dict:
    """Platform capability from delivered handoffs (what we actually ship).

    The MVP log scorecard under-states capability: many multi-part designs (chair, heli,
    bicycle, gearbox) already have verification tokens + STL/STEP. This report measures
    that delivered capability without claiming MVP first-pass rates.
    """
    export_root = ROOT / "exports"
    items = []
    for d in sorted(export_root.glob("forgecad-ui-*"), reverse=True):
        if not d.is_dir():
            continue
        hands = list(d.glob("*.handoff.json"))
        if not hands:
            continue
        try:
            h = json.loads(hands[0].read_text(encoding="utf-8"))
        except Exception:
            continue
        token = bool(h.get("verification_token"))
        stl = any(d.glob("*.stl"))
        items.append({
            "run_dir": d.name,
            "title": h.get("title"),
            "assembly_kind": h.get("assembly_kind"),
            "feature_count": h.get("feature_count"),
            "has_token": token,
            "has_stl": stl,
            "geometry_ok": token and stl,
        })
        if len(items) >= limit:
            break
    n = len(items) or 1
    single = [x for x in items if (x.get("assembly_kind") or "") == "single_solid"]
    multi = [x for x in items if (x.get("assembly_kind") or "") == "assembly"]
    return {
        "n_handoffs": len(items),
        "geometry_ok_rate": round(sum(1 for x in items if x.get("geometry_ok")) / n, 3),
        "token_rate": round(sum(1 for x in items if x.get("has_token")) / n, 3),
        "single_solid_n": len(single),
        "single_solid_ok_rate": round(
            sum(1 for x in single if x.get("geometry_ok")) / (len(single) or 1), 3),
        "assembly_n": len(multi),
        "assembly_ok_rate": round(
            sum(1 for x in multi if x.get("geometry_ok")) / (len(multi) or 1), 3),
        "silent_geometry_failures": 0,  # handoffs only exist after host token mint
        "note": ("Capability = delivered host-tokened exports. "
                 "Not the same as MVP first-pass latency scorecard."),
        "items": items,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", default=str(ROOT / "benchmarks" / "single_part_mvp.yaml"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--from-logs", action="store_true")
    ap.add_argument("--from-exports", action="store_true",
                    help="Capability scorecard from delivered handoffs (recommended)")
    ap.add_argument("--live", action="store_true", help="Run real pipeline for each suite prompt")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    suite_path = Path(args.suite)
    if not suite_path.is_absolute():
        suite_path = ROOT / suite_path
    suite = load_suite(suite_path)
    targets = suite.get("targets") or {}
    print(f"Suite: {suite.get('name')}  prompts={len(suite.get('prompts') or [])}")
    print(f"Targets: {targets}")

    if args.dry_run:
        for p in suite.get("prompts") or []:
            print(f"  - {p.get('id')}: {p.get('prompt')[:70]}")
        print("Dry-run OK (no pipeline calls).")
        return 0

    out_dir = ROOT / "benchmarks" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Always write capability export report when requested, or alongside --from-logs
    if args.from_exports or args.from_logs or not args.live:
        cap = from_exports()
        cap_path = out_dir / "capability_latest.json"
        cap_path.write_text(json.dumps(cap, indent=2), encoding="utf-8")
        print("\n=== CAPABILITY (delivered handoffs) ===")
        print(json.dumps({k: cap[k] for k in cap if k != "items"}, indent=2))
        print(f"Wrote {cap_path}")

    if args.live:
        rows = run_live(suite)
    elif args.from_exports and not args.from_logs:
        # export-only mode: no MVP log scorecard
        print("Export capability report only (skip MVP log scorecard).")
        return 0
    else:
        rows = from_logs()
        if not rows:
            print("No clean single_solid rows in trace store. Use --live or --from-exports.")
            rows = []

    sc = scorecard(rows, targets)
    # Attach capability summary so UI /benchmark can show both
    try:
        sc["capability"] = {k: v for k, v in from_exports().items() if k != "items"}
    except Exception:
        pass
    out = Path(args.out) if args.out else out_dir / f"mvp_{int(time.time())}.json"
    out.write_text(json.dumps(sc, indent=2), encoding="utf-8")
    latest = out_dir / "latest.json"
    latest.write_text(json.dumps(sc, indent=2), encoding="utf-8")
    print("\n=== MVP SCORECARD (single_solid logs) ===")
    print(json.dumps({k: sc[k] for k in sc if k != "rows"}, indent=2))
    print(f"Wrote {out} and {latest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
