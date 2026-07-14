"""
gallery_store.py — human-approved designs → Gallery cards.

Curated demos stay in ui/showcase.json.
Approved product PASS entries live in ui/gallery_user.json and are merged on load.
Fail-open: never break review if gallery write fails.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
UI_DIR = ROOT / "ui"
GALLERY_USER_PATH = UI_DIR / "gallery_user.json"
GALLERY_HIDDEN_PATH = UI_DIR / "gallery_hidden.json"
EXPORTS = ROOT / "exports"
RENDERS = ROOT / "renders"


def _safe_id(s: str) -> str:
    t = re.sub(r"[^a-zA-Z0-9_-]+", "-", (s or "run").strip())[:72]
    return t.strip("-") or "run"


def load_user_gallery() -> List[Dict[str, Any]]:
    try:
        if GALLERY_USER_PATH.is_file():
            data = json.loads(GALLERY_USER_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [x for x in data if isinstance(x, dict)]
    except Exception:
        pass
    return []


def save_user_gallery(items: List[Dict[str, Any]]) -> None:
    UI_DIR.mkdir(parents=True, exist_ok=True)
    GALLERY_USER_PATH.write_text(
        json.dumps(items, indent=2, default=str) + "\n", encoding="utf-8"
    )


def _rel_if_under_root(path: Path) -> Optional[str]:
    try:
        p = path.resolve()
        rel = p.relative_to(ROOT.resolve())
        return str(rel).replace("\\", "/")
    except Exception:
        return None


def _first_existing(cands: List[Path]) -> Optional[Path]:
    for p in cands:
        try:
            if p.is_file():
                return p
        except Exception:
            continue
    return None


def _paths_from_package(pkg: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """Resolve stl/step/cq/handoff/render relative paths that exist on disk."""
    out = {"stl": None, "step": None, "cq": None, "handoff": None, "render": None}
    export_paths = list(pkg.get("export_paths") or [])
    render_paths = list(pkg.get("render_paths") or [])

    def consider_export(p: Path) -> None:
        rel = _rel_if_under_root(p)
        if not rel:
            return
        suf = p.suffix.lower()
        if suf == ".stl" and not out["stl"]:
            out["stl"] = rel
        elif suf in (".step", ".stp") and not out["step"]:
            out["step"] = rel
        elif suf == ".py" and not out["cq"]:
            out["cq"] = rel
        elif "handoff" in p.name.lower() and suf == ".json" and not out["handoff"]:
            out["handoff"] = rel
        elif suf == ".json" and not out["handoff"] and "handoff" in p.name.lower():
            out["handoff"] = rel

    for ep in export_paths:
        p = Path(str(ep))
        if not p.is_file():
            # try under exports/
            name = p.name
            cand = EXPORTS / name
            if cand.is_file():
                p = cand
            else:
                # search export subdirs by name
                for d in EXPORTS.iterdir() if EXPORTS.is_dir() else []:
                    if d.is_dir():
                        c2 = d / name
                        if c2.is_file():
                            p = c2
                            break
        if p.is_file():
            consider_export(p)

    for rp in render_paths:
        p = Path(str(rp))
        if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            rel = _rel_if_under_root(p)
            if rel and not out["render"]:
                out["render"] = rel

    # Folder scan by run_key / run_id fragments
    keys = []
    for k in (pkg.get("run_key"), pkg.get("run_id"), pkg.get("workflow_id")):
        if k:
            keys.append(str(k))
            bare = str(k).replace("ui-", "").replace("forgecad-ui-", "").replace("forgecad-", "")
            if bare and bare not in keys:
                keys.append(bare)

    for key in keys:
        if len(key) < 6:
            continue
        # exports dirs containing key
        try:
            for d in EXPORTS.iterdir() if EXPORTS.is_dir() else []:
                if not d.is_dir():
                    continue
                if key not in d.name and key[-12:] not in d.name:
                    continue
                for p in sorted(d.iterdir(), key=lambda q: q.stat().st_mtime, reverse=True):
                    if p.is_file():
                        consider_export(p)
        except Exception:
            pass
        try:
            for d in RENDERS.iterdir() if RENDERS.is_dir() else []:
                if not d.is_dir():
                    continue
                if key not in d.name and key[-12:] not in d.name:
                    continue
                pngs = sorted(d.glob("*.png"), key=lambda q: q.stat().st_mtime, reverse=True)
                if pngs and not out["render"]:
                    rel = _rel_if_under_root(pngs[0])
                    if rel:
                        out["render"] = rel
        except Exception:
            pass

    return out


def package_to_card(pkg: Dict[str, Any]) -> Dict[str, Any]:
    run_key = str(pkg.get("run_key") or pkg.get("run_id") or f"run-{int(time.time())}")
    title = str(pkg.get("title") or pkg.get("prompt") or "Approved design")[:80]
    notes = (pkg.get("human_notes") or "").strip()
    blurb = "Human-approved product PASS."
    if notes:
        blurb = f"Human-approved product PASS · {notes[:120]}"
    paths = _paths_from_package(pkg)
    kind = "single_solid"
    # best-effort tag from handoff path name
    tags = ["approved"]
    if paths.get("handoff"):
        try:
            h = json.loads((ROOT / paths["handoff"]).read_text(encoding="utf-8"))
            ak = str(h.get("assembly_kind") or "").lower()
            if ak:
                tags.append(ak)
                kind = ak
        except Exception:
            pass
    else:
        tags.append(kind)

    return {
        "id": f"approved-{_safe_id(run_key)}",
        "title": title,
        "blurb": blurb,
        "tags": tags,
        "render": paths.get("render") or "",
        "stl": paths.get("stl") or "",
        "step": paths.get("step") or "",
        "handoff": paths.get("handoff") or "",
        "cq": paths.get("cq") or "",
        "hero": False,
        "source": "human_approve",
        "run_key": run_key,
        "approved_at": pkg.get("decided_at") or time.time(),
    }


def add_from_review_package(pkg: Dict[str, Any]) -> Dict[str, Any]:
    """Idempotent upsert of an approved package into gallery_user.json."""
    if not isinstance(pkg, dict):
        return {"ok": False, "error": "invalid package"}
    if (pkg.get("human_status") or "").lower() not in ("approved", "approve"):
        return {"ok": False, "error": "not approved"}
    card = package_to_card(pkg)
    items = load_user_gallery()
    rid = card.get("run_key") or card.get("id")
    out = []
    replaced = False
    for it in items:
        if (it.get("run_key") == rid) or (it.get("id") == card.get("id")):
            out.append(card)
            replaced = True
        else:
            out.append(it)
    if not replaced:
        out.insert(0, card)
    save_user_gallery(out)
    return {"ok": True, "id": card["id"], "replaced": replaced, "card": card}


def remove_run_key(run_key: str) -> Dict[str, Any]:
    """Remove gallery entry for a rejected/removed run (fail-open)."""
    rk = (run_key or "").strip()
    if not rk:
        return {"ok": False, "error": "empty run_key"}
    items = load_user_gallery()
    nid = f"approved-{_safe_id(rk)}"
    kept = [it for it in items if it.get("run_key") != rk and it.get("id") != nid]
    save_user_gallery(kept)
    return {"ok": True, "removed": len(items) - len(kept)}


def remove_id(card_id: str) -> Dict[str, Any]:
    """Remove a human-approved gallery card by id or run_key."""
    cid = (card_id or "").strip()
    if not cid:
        return {"ok": False, "error": "empty id", "removed": 0}
    items = load_user_gallery()
    kept = [
        it for it in items
        if str(it.get("id") or "") != cid and str(it.get("run_key") or "") != cid
    ]
    n = len(items) - len(kept)
    if n:
        save_user_gallery(kept)
    return {"ok": True, "removed": n, "id": cid}


def load_hidden_ids() -> List[str]:
    """Curated showcase ids soft-hidden by the operator (do not edit showcase.json)."""
    try:
        if GALLERY_HIDDEN_PATH.is_file():
            data = json.loads(GALLERY_HIDDEN_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(x) for x in data if x]
            if isinstance(data, dict) and isinstance(data.get("ids"), list):
                return [str(x) for x in data["ids"] if x]
    except Exception:
        pass
    return []


def save_hidden_ids(ids: List[str]) -> None:
    UI_DIR.mkdir(parents=True, exist_ok=True)
    # de-dupe preserve order
    seen = set()
    out = []
    for x in ids:
        s = str(x).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    GALLERY_HIDDEN_PATH.write_text(
        json.dumps({"ids": out}, indent=2) + "\n", encoding="utf-8"
    )


def hide_showcase_id(card_id: str) -> Dict[str, Any]:
    """Soft-hide a curated showcase card (and no-op if already hidden)."""
    cid = (card_id or "").strip()
    if not cid:
        return {"ok": False, "error": "empty id"}
    ids = load_hidden_ids()
    if cid in ids:
        return {"ok": True, "id": cid, "already": True, "hidden": True}
    ids.append(cid)
    save_hidden_ids(ids)
    return {"ok": True, "id": cid, "already": False, "hidden": True}


def remove_gallery_card(card_id: str) -> Dict[str, Any]:
    """Operator remove: drop user-approved card, or soft-hide curated showcase id.

    Never deletes STL/exports on disk. Never rewrites ui/showcase.json.
    """
    cid = (card_id or "").strip()
    if not cid:
        return {"ok": False, "error": "empty id", "removed": 0}
    # Prefer removing from user gallery when present
    r = remove_id(cid)
    if r.get("removed"):
        return {
            "ok": True,
            "removed": r["removed"],
            "id": cid,
            "kind": "user",
        }
    # Soft-hide curated / unknown id so it leaves the UI
    h = hide_showcase_id(cid)
    return {
        "ok": True,
        "removed": 1 if h.get("ok") else 0,
        "id": cid,
        "kind": "showcase_hidden",
        "already": h.get("already", False),
    }
