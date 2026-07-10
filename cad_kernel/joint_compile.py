"""
joint_compile.py — deterministic expansion of a joint graph into a GeometryPlan.

Problem class this raises capability for (seen across many run logs, not one object):
  - disconnect / floating parts  → flush + coaxial + point place by construction
  - burial / mating gate thrash  → insertion pair metadata for verify
  - hand-rolled Euler tubes      → member joints → swept_circle (host owns orientation)
  - boolean fuse fragility       → default assembly_kind=assembly

The RLM authors plain-English layout intent as typed joints; this module does the
single-right-answer pose math. CadQuery KB remains for freeform *shape* construction only.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from schemas.joints import normalize_joint, validate_joint_graph, _as_vec3  # noqa: E402

# Metadata key stamped on compiled plans (ignored by GeometryPlan / token geometry identity).
JOINTS_META_KEY = "_joints"


# ---------------------------------------------------------------------------
# Vector / orientation helpers (host-owned math — never leave this to the RLM)
# ---------------------------------------------------------------------------

def _axis_vec(axis: Union[str, Sequence[float]]) -> Tuple[float, float, float]:
    if isinstance(axis, str):
        a = axis.upper()
        if a == "X":
            return (1.0, 0.0, 0.0)
        if a == "Y":
            return (0.0, 1.0, 0.0)
        if a == "Z":
            return (0.0, 0.0, 1.0)
        raise ValueError(f"axis must be X|Y|Z or [dx,dy,dz], got {axis!r}")
    v = _as_vec3(axis, "axis")
    mag = math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2)
    if mag < 1e-12:
        raise ValueError("axis vector has zero length")
    return (v[0] / mag, v[1] / mag, v[2] / mag)


def _euler_align_z_to(world_axis: Union[str, Sequence[float]]) -> List[float]:
    """Euler [rx,ry,rz] deg (kernel X-then-Y-then-Z) mapping local +Z to world_axis.

    Principal axes use exact tables; arbitrary vectors use yaw/pitch.
    """
    if isinstance(world_axis, str):
        a = world_axis.upper()
        if a == "Z":
            return [0.0, 0.0, 0.0]
        if a == "Y":
            return [90.0, 0.0, 0.0]
        if a == "X":
            return [0.0, -90.0, 0.0]
    ux, uy, uz = _axis_vec(world_axis)
    # R_z(yaw) R_y(pitch) (0,0,1) = (sin p cos y, sin p sin y, cos p)
    pitch = math.degrees(math.atan2(math.sqrt(ux * ux + uy * uy), uz))
    yaw = math.degrees(math.atan2(uy, ux)) if (abs(ux) + abs(uy)) > 1e-12 else 0.0
    return [0.0, pitch, yaw]


def _inv_rotate_vec(vec: Sequence[float], rotation: Sequence[float]) -> List[float]:
    """Inverse of kernel._rotate_vec (X then Y then Z) so translate-then-rotate placement
    lands the origin-centered solid's center at `vec` after rotation."""
    rx, ry, rz = (list(rotation or [0, 0, 0]) + [0, 0, 0])[:3]
    x, y, z = float(vec[0]), float(vec[1]), float(vec[2])
    if rz:
        a = math.radians(-float(rz)); c, s = math.cos(a), math.sin(a)
        x, y = x * c - y * s, x * s + y * c
    if ry:
        a = math.radians(-float(ry)); c, s = math.cos(a), math.sin(a)
        x, z = x * c + z * s, -x * s + z * c
    if rx:
        a = math.radians(-float(rx)); c, s = math.cos(a), math.sin(a)
        y, z = y * c - z * s, y * s + z * c
    return [x, y, z]


def _local_axis_to_z_euler(local_axis: str) -> List[float]:
    """Rotation that maps the part's local_axis onto +Z (so we can then map Z→world)."""
    a = (local_axis or "Z").upper()
    if a == "Z":
        return [0.0, 0.0, 0.0]
    if a == "Y":
        return [-90.0, 0.0, 0.0]  # Y → Z
    if a == "X":
        return [0.0, 90.0, 0.0]   # X → Z
    return [0.0, 0.0, 0.0]


def _compose_euler(a: Sequence[float], b: Sequence[float]) -> List[float]:
    """Approximate composition for principal-axis cases: apply a then b.
    For our coaxial use (local→Z then Z→world) with principal axes this is exact enough;
    we implement via rotating basis vectors for generality."""
    # Rotate e1,e2,e3 by a then b; recover euler that maps Z to final Z and keeps X
    def apply(rot, vec):
        # same as kernel._rotate_vec
        rx, ry, rz = (list(rot) + [0, 0, 0])[:3]
        x, y, z = float(vec[0]), float(vec[1]), float(vec[2])
        if rx:
            ang = math.radians(rx); c, s = math.cos(ang), math.sin(ang)
            y, z = y * c - z * s, y * s + z * c
        if ry:
            ang = math.radians(ry); c, s = math.cos(ang), math.sin(ang)
            x, z = x * c + z * s, -x * s + z * c
        if rz:
            ang = math.radians(rz); c, s = math.cos(ang), math.sin(ang)
            x, y = x * c - y * s, x * s + y * c
        return [x, y, z]

    z_final = apply(b, apply(a, [0.0, 0.0, 1.0]))
    return _euler_align_z_to(z_final)


def _resolve_point(at: Union[str, Sequence[float]], nodes: Dict[str, List[float]], field: str) -> List[float]:
    if isinstance(at, str):
        if at not in nodes:
            raise ValueError(f"{field}: unknown node {at!r}")
        return list(nodes[at])
    return _as_vec3(at, field)


def _rationale(text: str) -> str:
    t = (text or "").strip()
    if len(t) >= 15:
        return t
    return (t + " — joint-compiled placement").strip()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def compile_member(
    from_pt: Sequence[float],
    to_pt: Sequence[float],
    radius: float,
    name: str = "member",
    sequence_id: int = 1,
    part: Optional[str] = None,
    operation: str = "new",
    rationale: Optional[str] = None,
) -> Dict[str, Any]:
    """Host-owned tube/rod between two points.

    Emits a cylinder with HOST-computed position+rotation (kernel Z-aligned template).
    The RLM never invents Euler — that is the capability: intent (A→B, radius) in,
    correct solid out. (swept_circle is reserved for multi-point / bent paths.)
    """
    a = _as_vec3(from_pt, "from_pt")
    b = _as_vec3(to_pt, "to_pt")
    dx, dy, dz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    length = math.sqrt(dx * dx + dy * dy + dz * dz)
    if length < 1e-9:
        raise ValueError(f"compile_member {name!r}: from and to are the same point")
    if radius <= 0:
        raise ValueError(f"compile_member {name!r}: radius must be > 0")
    # Template cylinder is centered at origin, height along +Z.
    rot = _euler_align_z_to((dx / length, dy / length, dz / length))
    mid = [(a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0, (a[2] + b[2]) / 2.0]
    local_t = _inv_rotate_vec(mid, rot)
    return {
        "sequence_id": int(sequence_id),
        "name": name,
        "primitive_type": "cylinder",
        "parameters": {"radius": float(radius), "height": float(length)},
        "operation": operation if operation in ("new", "join", "cut", "intersect") else "new",
        "position": local_t,
        "rotation": rot,
        "part": part or name,
        "rationale": _rationale(
            rationale or f"Member {name} spanning {length:.1f}mm between construction nodes "
                         f"(host-computed orientation)"),
    }


def compile_joints(
    parts: Optional[Dict[str, Any]] = None,
    joints: Optional[List[Dict[str, Any]]] = None,
    nodes: Optional[Dict[str, Any]] = None,
    assembly_kind: str = "assembly",
    title: str = "Joint-compiled design",
    assumptions: Optional[List[str]] = None,
    engineering_requirements: Optional[Dict[str, List[str]]] = None,
    overall_dimensions: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Expand a joint graph into a GeometryPlan dict + joint metadata.

    Returns:
      {
        ok: bool,
        plan: GeometryPlan-like dict (if ok),
        joint_map: {joint_name: {type, steps, ...}},
        insertion_pairs: [[a,b], ...],
        warnings: [...],
        errors: [...],
      }
    """
    parts = dict(parts or {})
    joints = list(joints or [])
    nodes_in = dict(nodes or {})

    # normalize nodes to float triples
    nodes: Dict[str, List[float]] = {}
    for k, v in nodes_in.items():
        try:
            nodes[str(k)] = _as_vec3(v, f"nodes[{k}]")
        except Exception as e:
            return {"ok": False, "errors": [str(e)], "warnings": [], "plan": None}

    v = validate_joint_graph(parts, joints, nodes)
    if not v["ok"]:
        return {"ok": False, "errors": v["errors"], "warnings": v.get("warnings") or [],
                "plan": None, "joint_map": {}, "insertion_pairs": []}

    warnings = list(v.get("warnings") or [])
    norm_joints = v["normalized_joints"]

    # --- placement state per part name ---
    # pose: {name: {position, rotation, attach, placed_by}}
    poses: Dict[str, Dict[str, Any]] = {}
    insertion_pairs: List[Tuple[str, str]] = []
    joint_map: Dict[str, Dict[str, Any]] = {}
    member_steps: List[Dict[str, Any]] = []

    def ensure_pose(name: str):
        if name not in poses:
            poses[name] = {
                "position": [0.0, 0.0, 0.0],
                "rotation": [0.0, 0.0, 0.0],
                "attach": None,
                "placed_by": None,
            }

    # Pre-register parts
    for pname in parts:
        ensure_pose(pname)

    # Pass 1: insertion policy + members + coaxial/point absolute poses + flush attaches
    for j in norm_joints:
        jtype = j["type"]
        jname = j["name"]

        if jtype == "insertion":
            a, b = j["parts"][0], j["parts"][1]
            insertion_pairs.append(tuple(sorted((a, b))))
            joint_map[jname] = {"type": "insertion", "parts": [a, b],
                                "max_overlap_frac": j.get("max_overlap_frac", 0.5)}
            continue

        if jtype == "member":
            # MemberJoint dumps fr not from when by_alias=False
            fr = j.get("fr", j.get("from"))
            to = j.get("to")
            try:
                a = _resolve_point(fr, nodes, f"{jname}.from")
                b = _resolve_point(to, nodes, f"{jname}.to")
            except Exception as e:
                return {"ok": False, "errors": [str(e)], "warnings": warnings,
                        "plan": None, "joint_map": joint_map, "insertion_pairs": []}
            step = compile_member(
                a, b, float(j["radius"]), name=jname,
                part=j.get("part") or jname,
                operation=j.get("operation") or "new",
            )
            member_steps.append(step)
            joint_map[jname] = {
                "type": "member", "steps": [jname], "part": step["part"],
                "from": a, "to": b, "radius": float(j["radius"]),
                "length_mm": round(math.dist(a, b), 4),
            }
            continue

        if jtype == "coaxial":
            try:
                pt = _resolve_point(j["at"], nodes, f"{jname}.at")
                world_axis = j.get("axis", "Z")
            except Exception as e:
                return {"ok": False, "errors": [str(e)], "warnings": warnings,
                        "plan": None, "joint_map": joint_map, "insertion_pairs": []}
            rot_world = _euler_align_z_to(world_axis)
            step_names = []
            for pname in j["parts"]:
                ensure_pose(pname)
                if poses[pname]["attach"] is not None:
                    warnings.append(
                        f"joint {jname!r}: part {pname!r} already has a flush attach; "
                        f"coaxial absolute pose takes precedence and clears attach")
                    poses[pname]["attach"] = None
                # local_axis from part def
                pdef = parts.get(pname) or {}
                if hasattr(pdef, "model_dump"):
                    pdef = pdef.model_dump()
                local_axis = (pdef.get("local_axis") if isinstance(pdef, dict) else None) or "Z"
                rot_local = _local_axis_to_z_euler(str(local_axis))
                rot = _compose_euler(rot_local, rot_world) if any(rot_local) else rot_world
                local_t = _inv_rotate_vec(pt, rot)
                poses[pname]["position"] = local_t
                poses[pname]["rotation"] = rot
                poses[pname]["placed_by"] = jname
                step_names.append(pname)
            if j.get("insertion"):
                ps = j["parts"]
                for i in range(len(ps)):
                    for k in range(i + 1, len(ps)):
                        insertion_pairs.append(tuple(sorted((ps[i], ps[k]))))
            joint_map[jname] = {
                "type": "coaxial", "steps": step_names, "at": pt,
                "axis": world_axis if isinstance(world_axis, str) else list(world_axis),
                "insertion": bool(j.get("insertion")),
                "max_overlap_frac": j.get("max_overlap_frac", 0.5),
            }
            continue

        if jtype == "point":
            try:
                pt = _resolve_point(j["at"], nodes, f"{jname}.at")
            except Exception as e:
                return {"ok": False, "errors": [str(e)], "warnings": warnings,
                        "plan": None, "joint_map": joint_map, "insertion_pairs": []}
            step_names = []
            for pname in j["parts"]:
                ensure_pose(pname)
                poses[pname]["attach"] = None
                poses[pname]["position"] = list(pt)  # no rotation; center at pt (identity rot)
                poses[pname]["rotation"] = [0.0, 0.0, 0.0]
                # For identity rotation, translate-then-rotate: center = t. Good.
                poses[pname]["placed_by"] = jname
                step_names.append(pname)
            if j.get("insertion"):
                ps = j["parts"]
                for i in range(len(ps)):
                    for k in range(i + 1, len(ps)):
                        insertion_pairs.append(tuple(sorted((ps[i], ps[k]))))
            joint_map[jname] = {"type": "point", "steps": step_names, "at": pt,
                                "insertion": bool(j.get("insertion"))}
            continue

        if jtype == "flush":
            a, b = j["a"], j["b"]
            ensure_pose(a); ensure_pose(b)
            if poses[a]["placed_by"] and poses[a]["position"] != [0.0, 0.0, 0.0]:
                # Already has absolute pose from coaxial — still allow attach override? Prefer attach for flush chain.
                # If coaxial already placed it, skip absolute clear and set attach only if not absolutely placed.
                warnings.append(
                    f"joint {jname!r}: part {a!r} already absolutely placed by "
                    f"{poses[a]['placed_by']!r}; flush attach applied (attach wins for kernel if set)")
            att = {
                "to": b,
                "at": j.get("at") or "top",
                "gap": float(j.get("gap") or 0.0),
            }
            if j.get("my_anchor"):
                att["my_anchor"] = j["my_anchor"]
            if j.get("offset"):
                att["offset"] = list(j["offset"])
            poses[a]["attach"] = att
            # When attach is set, kernel ignores absolute translate for mate resolution —
            # clear position to [0,0,0] so attach path is clean (rotation may still apply).
            poses[a]["position"] = [0.0, 0.0, 0.0]
            poses[a]["placed_by"] = jname
            if j.get("insertion"):
                insertion_pairs.append(tuple(sorted((a, b))))
            joint_map[jname] = {"type": "flush", "steps": [a, b], "attach": att,
                                "insertion": bool(j.get("insertion"))}
            continue

    # Pass 2: build primitives_sequence
    seq: List[Dict[str, Any]] = []
    sid = 1

    # Emit declared parts first (so flush targets exist before attachers if we sort carefully).
    # Order: parts with no attach first, then attached parts, then members.
    bare = []
    attached = []
    for pname, pdef in parts.items():
        if hasattr(pdef, "model_dump"):
            pdef = pdef.model_dump()
        if not isinstance(pdef, dict):
            return {"ok": False, "errors": [f"part {pname!r} must be a dict"], "warnings": warnings,
                    "plan": None}
        ensure_pose(pname)
        if poses[pname]["attach"]:
            attached.append((pname, pdef))
        else:
            bare.append((pname, pdef))

    def emit_part(pname: str, pdef: dict):
        nonlocal sid
        ptype = pdef.get("primitive_type")
        if not ptype:
            raise ValueError(f"part {pname!r} missing primitive_type")
        params = dict(pdef.get("parameters") or {})
        pose = poses[pname]
        # assembly: each part is its own body (operation new).
        # single_solid: first body new, subsequent flush-attached bodies join so they fuse.
        op = "new"
        if pose["attach"] and assembly_kind == "single_solid":
            op = "join"
        step = {
            "sequence_id": sid,
            "name": pname,
            "primitive_type": ptype,
            "parameters": params,
            "operation": op,
            "position": list(pose["position"]),
            "rotation": list(pose["rotation"]),
            "part": pdef.get("part") or pname,
            "rationale": _rationale(
                pdef.get("rationale") or f"Part {pname} placed by joint graph ({pose['placed_by'] or 'origin'})"),
        }
        if pose["attach"]:
            step["attach"] = dict(pose["attach"])
        sid += 1
        seq.append(step)

    try:
        for pname, pdef in bare:
            emit_part(pname, pdef)
        for pname, pdef in attached:
            emit_part(pname, pdef)
    except Exception as e:
        return {"ok": False, "errors": [str(e)], "warnings": warnings,
                "plan": None, "joint_map": joint_map, "insertion_pairs": []}

    for m in member_steps:
        m = dict(m)
        m.pop("_member_ends", None)  # not part of GeometryPlan schema
        m["sequence_id"] = sid
        sid += 1
        # For single_solid fuse, member operation can be join if not first
        if assembly_kind == "single_solid" and seq:
            m["operation"] = "join"
        seq.append(m)

    if not seq:
        return {"ok": False, "errors": ["compile produced zero steps"], "warnings": warnings,
                "plan": None, "joint_map": joint_map, "insertion_pairs": []}

    # Deduplicate insertion pairs
    ip_set = sorted({(a, b) for a, b in insertion_pairs})
    insertion_list = [[a, b] for a, b in ip_set]

    eng = engineering_requirements or {
        "functional": ["Joint-compiled assembly"],
        "environmental_thermal": ["Unspecified"],
        "structural": ["Joints define connectivity"],
        "manufacturing_cost": ["Unspecified"],
    }
    dims = overall_dimensions or {"width": 1000.0, "length": 1000.0, "height": 1000.0}
    # rough dims from nodes if present
    if nodes and overall_dimensions is None:
        xs = [p[0] for p in nodes.values()]
        ys = [p[1] for p in nodes.values()]
        zs = [p[2] for p in nodes.values()]
        dims = {
            "width": max(100.0, max(xs) - min(xs) + 100.0),
            "length": max(100.0, max(ys) - min(ys) + 100.0),
            "height": max(100.0, max(zs) - min(zs) + 100.0),
        }

    plan = {
        "title": title,
        "assembly_kind": assembly_kind if assembly_kind in ("single_solid", "assembly") else "assembly",
        "overall_dimensions": dims,
        "engineering_requirements": eng,
        "assumptions": list(assumptions or ["compiled from joint graph by host joint_compile"]),
        "clarifications": [],
        "primitives_sequence": seq,
        JOINTS_META_KEY: {
            "joint_map": joint_map,
            "insertion_pairs": insertion_list,
            "nodes": nodes,
            "version": 1,
        },
    }

    return {
        "ok": True,
        "plan": plan,
        "joint_map": joint_map,
        "insertion_pairs": insertion_list,
        "warnings": warnings,
        "errors": [],
    }


def insertion_pairs_from_plan(plan: Optional[dict]) -> List[Tuple[str, str]]:
    """Read insertion-allowed part pairs from plan metadata."""
    if not plan:
        return []
    meta = plan.get(JOINTS_META_KEY) or plan.get("joints_meta") or {}
    pairs = meta.get("insertion_pairs") or []
    out = []
    for p in pairs:
        if isinstance(p, (list, tuple)) and len(p) >= 2:
            out.append(tuple(sorted((str(p[0]), str(p[1])))))
    # also from joint_map flags
    for jname, j in (meta.get("joint_map") or {}).items():
        if not isinstance(j, dict):
            continue
        if j.get("insertion") and j.get("type") in ("coaxial", "point", "flush"):
            steps = j.get("steps") or j.get("parts") or []
            if j.get("type") == "flush" and len(steps) >= 2:
                out.append(tuple(sorted((str(steps[0]), str(steps[1])))))
            else:
                for i in range(len(steps)):
                    for k in range(i + 1, len(steps)):
                        out.append(tuple(sorted((str(steps[i]), str(steps[k])))))
        if j.get("type") == "insertion":
            ps = j.get("parts") or j.get("steps") or []
            if len(ps) >= 2:
                out.append(tuple(sorted((str(ps[0]), str(ps[1])))))
    return sorted(set(out))


def diagnose_joints(plan: dict, part_frames: Optional[Dict[str, Any]] = None,
                    coherence: Optional[dict] = None) -> List[Dict[str, Any]]:
    """Build per-joint status reports for agent feedback (no CAD required if frames given)."""
    meta = (plan or {}).get(JOINTS_META_KEY) or {}
    joint_map = meta.get("joint_map") or {}
    if not joint_map:
        return []

    part_frames = part_frames or {}
    coh = coherence or {}
    inter = {(x.get("partA"), x.get("partB")): x for x in (coh.get("interpenetrations") or [])}
    inter.update({(x.get("partB"), x.get("partA")): x for x in (coh.get("interpenetrations") or [])})
    isolated = {x.get("part"): x for x in (coh.get("isolated_parts") or [])}

    reports = []
    for jname, j in joint_map.items():
        jtype = j.get("type")
        rep = {"joint": jname, "type": jtype, "status": "pass", "metrics": {}, "fix": ""}
        steps = j.get("steps") or j.get("parts") or []

        if jtype == "member":
            rep["metrics"] = {
                "length_mm": j.get("length_mm"),
                "radius": j.get("radius"),
            }
            # members are usually fine if build succeeded
            reports.append(rep)
            continue

        if jtype == "insertion":
            rep["metrics"] = {"policy": "insertion_allowed", "parts": steps}
            reports.append(rep)
            continue

        # isolated?
        for s in steps:
            if s in isolated:
                rep["status"] = "fail"
                gap = isolated[s].get("gap_mm")
                rep["metrics"]["gap_mm"] = gap
                rep["fix"] = (
                    f"Part {s!r} is isolated (gap {gap}mm to main body). "
                    f"Fix joint {jname!r}: check node/axis/attach targets.")
                break

        # coaxial axis miss if we have frames
        if jtype == "coaxial" and len(steps) >= 2 and all(s in part_frames for s in steps[:2]):
            f0 = part_frames[steps[0]]
            f1 = part_frames[steps[1]]
            c0 = f0.get("center") or [0, 0, 0]
            c1 = f1.get("center") or [0, 0, 0]
            miss = math.dist(c0, c1)
            rep["metrics"]["center_miss_mm"] = round(miss, 3)
            # target point
            at = j.get("at")
            if at and isinstance(at, (list, tuple)):
                rep["metrics"]["center0_to_joint_mm"] = round(math.dist(c0, at), 3)
                rep["metrics"]["center1_to_joint_mm"] = round(math.dist(c1, at), 3)
                if rep["metrics"]["center0_to_joint_mm"] > 2.0 or rep["metrics"]["center1_to_joint_mm"] > 2.0:
                    rep["status"] = "fail"
                    rep["fix"] = (
                        f"Coaxial joint {jname!r}: part centers miss joint point "
                        f"(misses {rep['metrics'].get('center0_to_joint_mm')}/"
                        f"{rep['metrics'].get('center1_to_joint_mm')} mm). "
                        f"Move node or re-check axis.")

        if jtype in ("coaxial", "point", "flush") and j.get("insertion"):
            # burial is OK — if interpenetration listed, annotate as allowed
            for s0 in steps:
                for s1 in steps:
                    if s0 >= s1:
                        continue
                    if (s0, s1) in inter or (s1, s0) in inter:
                        rep["metrics"]["overlap_allowed"] = True
                        rep["fix"] = (
                            (rep["fix"] + " " if rep["fix"] else "") +
                            f"Overlap between {s0} and {s1} is allowed (insertion joint). "
                            f"Do NOT pull to flush; fix axis/node if alignment is wrong.")

        if jtype == "flush" and not j.get("insertion"):
            for s in steps:
                if s in isolated:
                    rep["status"] = "fail"
                    rep["fix"] = (
                        f"Flush joint {jname!r}: {isolated[s].get('hint') or 'parts not touching'}. "
                        f"Check at/my_anchor or use a coaxial/point joint if face anchors are wrong.")

        reports.append(rep)
    return reports


def compute_part_frames(part_solids: Optional[dict]) -> Dict[str, Any]:
    """Observational frames from built part solids (center + AABB). Fail-open."""
    if not part_solids:
        return {}
    frames = {}
    for name, wp in part_solids.items():
        try:
            bb = wp.val().BoundingBox()
            frames[name] = {
                "center": [
                    round((bb.xmin + bb.xmax) / 2.0, 4),
                    round((bb.ymin + bb.ymax) / 2.0, 4),
                    round((bb.zmin + bb.zmax) / 2.0, 4),
                ],
                "bbox": {
                    "xmin": round(bb.xmin, 4), "xmax": round(bb.xmax, 4),
                    "ymin": round(bb.ymin, 4), "ymax": round(bb.ymax, 4),
                    "zmin": round(bb.zmin, 4), "zmax": round(bb.zmax, 4),
                },
                "size": [
                    round(bb.xmax - bb.xmin, 4),
                    round(bb.ymax - bb.ymin, 4),
                    round(bb.zmax - bb.zmin, 4),
                ],
            }
        except Exception:
            frames[name] = {"center": None, "bbox": None}
    return frames


def pair_gaps_from_coherence(coherence: Optional[dict]) -> List[List[Any]]:
    """Compact [[part, nearest, gap_mm], ...] from isolated_parts."""
    out = []
    for iso in (coherence or {}).get("isolated_parts") or []:
        out.append([
            iso.get("part"),
            iso.get("nearest_in_main_body"),
            iso.get("gap_mm"),
        ])
    return out
