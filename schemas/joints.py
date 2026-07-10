"""
Joint IR — general, product-agnostic language for HOW parts meet in space.

This is intentionally separate from CadQuery KB (which is about local solid
construction ops). Joints describe layout intent; the host joint compiler expands
them into a GeometryPlan the existing kernel already builds.

Joint types (minimal numbers per type — never free Euler for members):
  flush      — face mates (existing attach algebra)
  member     — solid along two construction nodes (host owns orientation via path)
  coaxial    — parts share an axis through a point (axis as X|Y|Z or vector)
  point      — part centers meet at a point
  insertion  — policy: controlled volume overlap allowed between a part pair
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Tuple, Union

from pydantic import BaseModel, Field, field_validator, model_validator


AnchorName = str  # same grammar as AttachSpec: top/bottom/… or edge/corner
AxisName = Literal["X", "Y", "Z", "x", "y", "z"]
JointType = Literal["flush", "member", "coaxial", "point", "insertion"]


def _as_vec3(v: Any, field: str) -> List[float]:
    if v is None:
        raise ValueError(f"{field} is required")
    if not isinstance(v, (list, tuple)) or len(v) != 3:
        raise ValueError(f"{field} must be [x,y,z], got {v!r}")
    return [float(v[0]), float(v[1]), float(v[2])]


class FlushJoint(BaseModel):
    """Face-flush mate: part `a` seats onto part `b` (host → attach)."""
    name: str
    type: Literal["flush"] = "flush"
    a: str = Field(description="Moving part name (gets the attach)")
    b: str = Field(description="Target part name")
    at: str = Field(default="top", description="Anchor on target b")
    my_anchor: Optional[str] = Field(default=None, description="Anchor on a (default opposite of at)")
    gap: float = 0.0
    offset: Optional[List[float]] = None
    insertion: bool = False  # rare: allow burial on this pair too

    @field_validator("offset")
    @classmethod
    def _off(cls, v):
        if v is not None:
            return _as_vec3(v, "offset")
        return v


class MemberJoint(BaseModel):
    """Structural member between two construction nodes → host swept_circle (no Euler)."""
    name: str
    type: Literal["member"] = "member"
    # node name or inline [x,y,z]
    fr: Union[str, List[float]] = Field(alias="from", description="Start node name or [x,y,z]")
    to: Union[str, List[float]] = Field(description="End node name or [x,y,z]")
    radius: float = Field(gt=0)
    part: Optional[str] = Field(default=None, description="Assembly part group (default = name)")
    operation: Literal["new", "join"] = "new"

    model_config = {"populate_by_name": True}


class CoaxialJoint(BaseModel):
    """Parts share a world axis through a point (host computes position+rotation)."""
    name: str
    type: Literal["coaxial"] = "coaxial"
    at: Union[str, List[float]] = Field(description="Node name or [x,y,z] joint point")
    axis: Union[AxisName, List[float]] = Field(default="Z", description="World axis: X|Y|Z or [dx,dy,dz]")
    parts: List[str] = Field(min_length=1, description="Part names placed on this axis")
    insertion: bool = Field(default=False, description="Allow controlled interpenetration among these parts")
    max_overlap_frac: float = Field(default=0.5, ge=0.0, le=1.0)


class PointJoint(BaseModel):
    """Part centers meet at a point."""
    name: str
    type: Literal["point"] = "point"
    at: Union[str, List[float]]
    parts: List[str] = Field(min_length=1)
    insertion: bool = False
    max_overlap_frac: float = Field(default=0.5, ge=0.0, le=1.0)


class InsertionJoint(BaseModel):
    """Policy-only: allow burial between a pair (usually combined with coaxial/point)."""
    name: str
    type: Literal["insertion"] = "insertion"
    parts: List[str] = Field(min_length=2, max_length=2)
    max_overlap_frac: float = Field(default=0.5, ge=0.0, le=1.0)


Joint = Union[FlushJoint, MemberJoint, CoaxialJoint, PointJoint, InsertionJoint]


class PartDef(BaseModel):
    """Local geometry for a named part (no world pose — joints place it)."""
    primitive_type: str
    parameters: Dict[str, Any] = Field(default_factory=dict)
    local_axis: AxisName = Field(
        default="Z",
        description="Which local principal axis is the 'axle'/primary axis for coaxial joints. "
                    "Cylinder height is Z in host templates.")
    part: Optional[str] = Field(default=None, description="Assembly group name (default = dict key)")
    rationale: Optional[str] = None
    # optional freeform / custom fields pass-through
    # code_sketch etc. live inside parameters for custom


class JointGraph(BaseModel):
    """Full joint-centric design input to compile_joints."""
    title: str = "Joint-compiled design"
    assembly_kind: Literal["single_solid", "assembly"] = "assembly"
    nodes: Dict[str, List[float]] = Field(default_factory=dict)
    parts: Dict[str, PartDef] = Field(default_factory=dict)
    joints: List[Dict[str, Any]] = Field(default_factory=list)
    assumptions: List[str] = Field(default_factory=lambda: ["compiled from joint graph"])
    engineering_requirements: Optional[Dict[str, List[str]]] = None
    overall_dimensions: Optional[Dict[str, float]] = None

    @field_validator("nodes")
    @classmethod
    def _nodes(cls, v):
        out = {}
        for k, val in (v or {}).items():
            out[str(k)] = _as_vec3(val, f"nodes[{k}]")
        return out


def normalize_joint(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Parse one joint dict into a plain dict with validated fields (type-tagged)."""
    if not isinstance(raw, dict):
        raise ValueError(f"joint must be a dict, got {type(raw)}")
    jtype = (raw.get("type") or "").lower().strip()
    if jtype == "flush":
        return FlushJoint(**raw).model_dump()
    if jtype == "member":
        # accept "from" key
        return MemberJoint(**raw).model_dump(by_alias=False)
    if jtype == "coaxial":
        return CoaxialJoint(**raw).model_dump()
    if jtype == "point":
        return PointJoint(**raw).model_dump()
    if jtype == "insertion":
        return InsertionJoint(**raw).model_dump()
    raise ValueError(
        f"unknown joint type {jtype!r}; valid: flush, member, coaxial, point, insertion")


def validate_joint_graph(
    parts: Dict[str, Any],
    joints: List[Dict[str, Any]],
    nodes: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Cheap structural validation (no CAD). Returns {ok, errors, warnings, normalized_joints}."""
    errors: List[str] = []
    warnings: List[str] = []
    nodes = nodes or {}
    part_names = set((parts or {}).keys())
    node_names = set(nodes.keys())
    normalized: List[Dict[str, Any]] = []

    if not joints and not parts:
        errors.append("joint graph is empty: provide parts and/or joints")

    for i, raw in enumerate(joints or []):
        try:
            j = normalize_joint(raw)
        except Exception as e:
            errors.append(f"joint[{i}]: {e}")
            continue
        normalized.append(j)
        jtype = j["type"]
        name = j.get("name", f"joint_{i}")

        def need_part(p: str, where: str):
            if p not in part_names and jtype != "member":
                # member may create its own solid without a parts[] entry
                if p not in part_names:
                    # for flush/coaxial/point, part must exist unless it will be created as member name
                    member_names = {
                        (x.get("name") if isinstance(x, dict) else None)
                        for x in (joints or [])
                        if isinstance(x, dict) and (x.get("type") or "").lower() == "member"
                    }
                    if p not in member_names and p not in part_names:
                        errors.append(f"joint {name!r}: {where} references unknown part {p!r}")

        if jtype == "flush":
            need_part(j["a"], "a")
            need_part(j["b"], "b")
        elif jtype == "member":
            for end, key in ((j.get("fr", j.get("from")), "from"), (j.get("to"), "to")):
                if isinstance(end, str) and end not in node_names:
                    # allow inline coords already normalized as list
                    errors.append(f"joint {name!r}: {key} node {end!r} not in nodes")
                elif isinstance(end, (list, tuple)):
                    try:
                        _as_vec3(end, key)
                    except Exception as e:
                        errors.append(f"joint {name!r}: {e}")
            if float(j.get("radius") or 0) <= 0:
                errors.append(f"joint {name!r}: radius must be > 0")
        elif jtype in ("coaxial", "point"):
            for p in j.get("parts") or []:
                need_part(p, "parts")
            at = j.get("at")
            if isinstance(at, str) and at not in node_names:
                errors.append(f"joint {name!r}: at node {at!r} not in nodes")
        elif jtype == "insertion":
            for p in j.get("parts") or []:
                need_part(p, "parts")

    # parts without any joint — warn (they will sit at origin)
    referenced = set()
    for j in normalized:
        if j["type"] == "flush":
            referenced.add(j["a"]); referenced.add(j["b"])
        elif j["type"] in ("coaxial", "point", "insertion"):
            referenced.update(j.get("parts") or [])
        elif j["type"] == "member":
            referenced.add(j.get("part") or j.get("name"))
    for p in part_names:
        if p not in referenced:
            warnings.append(
                f"part {p!r} is not referenced by any joint — it will be placed at the origin "
                f"unless you add a flush/coaxial/point joint")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "normalized_joints": normalized,
        "part_names": sorted(part_names),
        "node_names": sorted(node_names),
    }
