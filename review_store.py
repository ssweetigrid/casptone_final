"""
review_store.py — human-in-the-loop approval for product PASS.

Geometry OK (token + host verify) is host-proven.
Platform PASS (released) requires a human who saw STL + render + report.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
REVIEWS_DIR = ROOT / "reviews"
REVIEWS_DIR.mkdir(exist_ok=True)


def _path(run_key: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in (run_key or "run"))[:80]
    return REVIEWS_DIR / f"{safe}.json"


def load(run_key: str) -> Optional[Dict[str, Any]]:
    p = _path(run_key)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save(package: Dict[str, Any]) -> Dict[str, Any]:
    run_key = package.get("run_key") or package.get("run_id") or f"run-{int(time.time())}"
    package = dict(package)
    package["run_key"] = run_key
    package.setdefault("human_status", "pending")  # pending | approved | rejected
    package.setdefault("created_at", time.time())
    package["updated_at"] = time.time()
    p = _path(run_key)
    p.write_text(json.dumps(package, indent=2, default=str), encoding="utf-8")
    return package


def decide(run_key: str, decision: str, notes: str = "") -> Dict[str, Any]:
    """decision: approve | reject

    On approve: promote structure card (freeform OK) so memory ranks human-proven designs higher.
    On reject: exclude matching card from retrieval. Fail-open if structure_store unavailable.
    """
    pkg = load(run_key) or {"run_key": run_key}
    d = (decision or "").strip().lower()
    if d not in ("approve", "reject", "approved", "rejected"):
        raise ValueError("decision must be approve or reject")
    pkg["human_status"] = "approved" if d.startswith("approve") else "rejected"
    pkg["human_notes"] = notes or ""
    pkg["decided_at"] = time.time()
    saved = save(pkg)

    # Structure memory promote / exclude (host-only; never breaks review)
    try:
        import structure_store as _ss
        title = pkg.get("title") or pkg.get("plan_title")
        plan = pkg.get("plan") if isinstance(pkg.get("plan"), dict) else None
        card_id = pkg.get("structure_card_id") or (pkg.get("structure_metrics") or {}).get("card_id")
        if pkg["human_status"] == "approved":
            r = _ss.promote_card(
                card_id,
                plan=plan,
                plan_ref=pkg.get("plan_ref") or pkg.get("session_path"),
                source_run=run_key,
                prompt=pkg.get("prompt"),
                title=title,
            )
            saved["structure_memory"] = r
        else:
            r = _ss.exclude_card(card_id, title=title, reason=notes or "human_reject")
            saved["structure_memory"] = r
    except Exception as e:
        saved["structure_memory"] = {"ok": False, "error": str(e)}

    # Gallery: product PASS → show in Gallery; reject → drop if present. Fail-open.
    try:
        import gallery_store as _gs
        if saved.get("human_status") == "approved":
            saved["gallery"] = _gs.add_from_review_package(saved)
        else:
            saved["gallery"] = _gs.remove_run_key(run_key)
    except Exception as e:
        saved["gallery"] = {"ok": False, "error": str(e)}

    return saved


def product_label(pkg: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Public product language for UI badges."""
    if not pkg:
        return {"label": "No review package", "level": "idle", "detail": ""}
    geom = (pkg.get("geometry_status") or "").upper()
    human = pkg.get("human_status") or "pending"
    fidelity = pkg.get("fidelity_status") or "unknown"
    issues = pkg.get("review_reasons") or []

    if geom == "FAIL" or geom == "FAILED":
        return {
            "label": "Geometry FAIL",
            "level": "fail",
            "detail": "; ".join(issues[:4]) or "Host verify did not pass",
        }
    if human == "approved":
        return {
            "label": "PASS (human approved)",
            "level": "pass",
            "detail": "Geometry OK + human release after STL/render review",
        }
    if human == "rejected":
        return {
            "label": "Rejected",
            "level": "fail",
            "detail": pkg.get("human_notes") or "Human rejected release",
        }
    # Geometry OK, awaiting human — surface form separately from geometry
    detail = "; ".join(issues[:5]) if issues else ""
    if fidelity == "reject":
        return {
            "label": "Geometry PASS · Form REJECT",
            "level": "warn",
            "detail": detail or (pkg.get("fidelity_notes") or "Form critic rejected — not product PASS"),
        }
    if fidelity == "pass" and human == "pending":
        return {
            "label": "Geometry PASS · Form OK — await approve",
            "level": "review",
            "detail": detail or "Host form critic accepted; human still required for product PASS",
        }
    if fidelity == "reject" or (pkg.get("trust_tier") == "needs_review"):
        return {
            "label": "Needs human review",
            "level": "review",
            "detail": detail or "Form/fidelity or policy requires human check before PASS",
        }
    return {
        "label": "Geometry OK — await approve",
        "level": "review",
        "detail": detail or "Sound solid; approve after inspecting STL + renders",
    }


def list_pending(limit: int = 20) -> List[Dict[str, Any]]:
    out = []
    for p in sorted(REVIEWS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            pkg = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if pkg.get("human_status", "pending") == "pending":
            out.append(pkg)
        if len(out) >= limit:
            break
    return out


def list_all(limit: int = 40) -> List[Dict[str, Any]]:
    out = []
    for p in sorted(REVIEWS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def build_package_from_run(
    *,
    run_key: str,
    prompt: str = None,
    title: str = None,
    geometry_status: str = "UNKNOWN",
    geometry_checks: list = None,
    fidelity_status: str = None,
    fidelity_notes: str = None,
    fidelity_missing: list = None,
    trust_tier: str = None,
    render_paths: list = None,
    export_paths: list = None,
    log_file: str = None,
    verdict: str = None,
    extra: dict = None,
) -> Dict[str, Any]:
    """Assemble a review package. Geometry OK if geometry_status PASS; product PASS only after decide()."""
    reasons = []
    if (geometry_status or "").upper() not in ("PASS", "OK", "GEOMETRY_OK"):
        reasons.append(f"Geometry: {geometry_status}")
        for c in geometry_checks or []:
            if isinstance(c, dict) and not c.get("passed"):
                reasons.append(f"{c.get('name')}: {c.get('detail', '')}"[:200])
    if fidelity_status == "reject":
        reasons.append("Form critic rejected visual fidelity")
        for m in fidelity_missing or []:
            reasons.append(f"Missing/wrong: {m}")
        if fidelity_notes:
            reasons.append(str(fidelity_notes)[:300])
    if trust_tier == "needs_review":
        reasons.append("trust_tier=needs_review (not auto-certified)")
    if not reasons and (geometry_status or "").upper() in ("PASS", "OK", "GEOMETRY_OK"):
        reasons.append("Geometry OK — confirm form/proportions before release")

    pkg = {
        "run_key": run_key,
        "prompt": prompt,
        "title": title,
        "geometry_status": (geometry_status or "UNKNOWN").upper(),
        "geometry_checks": geometry_checks or [],
        "fidelity_status": fidelity_status,
        "fidelity_notes": fidelity_notes,
        "fidelity_missing": fidelity_missing or [],
        "trust_tier": trust_tier or "needs_review",
        "verdict": verdict,
        "render_paths": render_paths or [],
        "export_paths": export_paths or [],
        "log_file": log_file,
        "review_reasons": reasons,
        "human_status": "pending",
    }
    if extra:
        pkg.update(extra)
    # Always require human for product PASS when geometry OK
    if pkg["geometry_status"] in ("PASS", "OK", "GEOMETRY_OK"):
        pkg["human_status"] = "pending"
    else:
        pkg["human_status"] = "pending"  # can still review failures
    return save(pkg)
