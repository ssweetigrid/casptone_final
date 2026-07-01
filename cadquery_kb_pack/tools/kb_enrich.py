"""
kb_enrich.py — GENERAL, deterministic enrichment of the CadQuery KB (no embeddings, no network,
no per-object hardcoding). This is the bridge that makes retrieval robust: it maps the geometry/
feature VOCABULARY a designer thinks in ("turn", "tube", "rounded", "hollow") onto the API
operation vocabulary the KB stores ("revolve", "cylinder", "fillet", "shell"), and it links every
operation to the worked examples that USE it (structurally, via api_used) so example lookups stop
coming back empty.

THE LINE WE DO NOT CROSS (what keeps this general, not a bandage):
  - Everything here is keyed on GENERAL geometric operations / features / generic shapes — the
    finite vocabulary of CAD that COMPOSES into any object.
  - NOTHING is keyed on a specific object ("spoon", "chair", "impeller", "bottle", ...). Mapping a
    specific object to a recipe is the bandage we are explicitly avoiding; the intelligent agent
    decomposes object -> operations, and this module makes operation -> API retrieval excellent.
  - A guard test (test_kb_enrich) asserts no specific-object word ever appears in the concept map.

Pure functions + plain data, so it is fully deterministic and reproducible, and can be used either
at LOAD time (the KB class calls it — never drifts from the KB) or dumped to a sidecar index for
inspection (scripts/build_kb_index.py).
"""

import re

# --- 1. Deterministic, conservative normalization (general morphology) -------------------------
# Only de-pluralize (safe). Verb inflections (revolve/revolved/revolving) are handled precisely by
# the concept clusters below, so the stemmer stays conservative to avoid mangling real tokens.
_PLURAL_RULES = (("ies", "y"), ("sses", "ss"), ("ches", "ch"), ("shes", "sh"),
                 ("xes", "x"), ("s", ""))


def stem(token: str) -> str:
    """Light, deterministic de-pluralization. 'holes'->'hole', 'edges'->'edge', 'boxes'->'box',
    'classes'->'class'. Words ending in '-ss' (boss, class) are left intact (not plurals)."""
    t = (token or "").lower()
    if len(t) <= 3:
        return t
    if t.endswith("ss"):
        return t
    for suf, repl in _PLURAL_RULES:
        if t.endswith(suf) and len(t) - len(suf) >= 2:
            return t[: -len(suf)] + repl
    return t


# General English function-word stopwords (uniform, domain-agnostic — standard IR hygiene, not a
# per-scenario list). Removing them stops queries like "how to make a hole" from matching on
# "to"/"a"/"make" noise. Kept conservative so no geometry term is ever dropped.
_STOPWORDS = frozenset("""
a an and are as at be been being but by can could did do does for from had has have how i if in
into is it its make makes making me my no nor not of off on or our out over should so some such than
that the their then there these they this to too use used uses using want was way we were what when
where which while will with would you your
""".split())


def tokenize(text: str) -> list:
    """Split free text into normalized search tokens (lowercased, de-pluralized, stopwords removed,
    len>1)."""
    out = []
    for t in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(t) <= 1 or t in _STOPWORDS:
            continue
        out.append(stem(t))
    return out


# --- 2. GENERAL geometry-concept clusters ------------------------------------------------------
# Each cluster is a set of EQUIVALENT geometry tokens (designer-language synonyms + the API term).
# Expansion is symmetric: any token in a cluster expands to all its siblings, so "turn"/"lathe"
# reach "revolve", "tube"/"pipe" reach "cylinder", "rounded" reaches "fillet", etc.
# These are CAD operations / features / GENERIC shape words only — NOT specific objects.
_CONCEPT_CLUSTERS = [
    {"revolve", "revolved", "revolution", "turn", "turned", "lathe", "lathed", "axisymmetric", "spin"},
    {"loft", "lofted", "blend", "blended", "transition", "morph", "taper", "tapered", "draft"},
    {"sweep", "swept", "trajectory", "follow"},
    {"extrude", "extruded", "extrusion", "prism", "protrude"},
    {"fillet", "filleted", "round", "rounded", "radius"},
    {"chamfer", "chamfered", "bevel", "beveled"},
    {"shell", "shelled", "hollow", "hollowed", "cavity", "wall", "thin", "hollowing"},
    {"hole", "bore", "bored", "drill", "drilled", "counterbore", "cbore", "countersink", "csk", "perforate"},
    {"box", "cube", "cuboid", "block", "rectangular", "slab", "plate", "rect", "rectangle", "square"},
    {"cylinder", "cylindrical", "rod", "shaft", "tube", "pipe", "disc", "disk", "bar", "column"},
    {"sphere", "spherical", "ball", "dome", "hemisphere"},
    {"spline", "bezier", "nurbs", "curve", "curved", "freeform", "organic", "smooth"},
    {"polyline", "polygon", "hexagon", "pentagon", "octagon", "ngon"},
    {"mirror", "mirrored", "reflect", "symmetric", "symmetry"},
    {"pattern", "array", "repeat", "repeated", "polar", "grid", "rarray", "polararray", "tile"},
    {"union", "fuse", "fused", "join", "combine", "merge", "boolean", "weld"},
    {"cut", "subtract", "remove", "difference", "pocket", "carve"},
    {"intersect", "intersection", "common", "overlap"},
    {"twist", "twisted", "helix", "helical", "spiral", "screw", "auger", "flute", "thread", "threaded"},
    {"ellipse", "elliptical", "oval"},
    {"circle", "circular"},
    {"text", "engrave", "engraved", "emboss", "embossed", "label", "lettering"},
    {"offset", "inset", "outset", "thicken"},
    {"rib", "gusset", "web", "stiffener"},
    {"boss", "pad", "protrusion", "stud"},
    {"groove", "slot", "channel", "recess", "notch", "keyway"},
    {"face", "faces", "facet"},
    {"edge", "edges"},
    {"vertex", "vertices", "corner", "corners"},
    {"workplane", "sketch", "plane", "datum"},
    {"wire", "profile", "section", "outline", "contour", "crosssection"},
]

# token -> indices of clusters that contain it (built once, deterministic).
_TOKEN_TO_CLUSTERS = {}
for _i, _cl in enumerate(_CONCEPT_CLUSTERS):
    for _t in _cl:
        _TOKEN_TO_CLUSTERS.setdefault(_t, set()).add(_i)


def concept_siblings(token: str) -> set:
    """All geometry-equivalent tokens for `token` (itself + every cluster sibling). Empty if the
    token is not a known geometry concept (then only its own normalized form is used)."""
    t = (token or "").lower()
    out = set()
    for ci in _TOKEN_TO_CLUSTERS.get(t, ()):  # exact surface form
        out |= _CONCEPT_CLUSTERS[ci]
    st = stem(t)                              # de-pluralized surface form
    if st != t:
        for ci in _TOKEN_TO_CLUSTERS.get(st, ()):
            out |= _CONCEPT_CLUSTERS[ci]
    return out


def expand_tokens(tokens) -> list:
    """Expand a token list with geometry-concept siblings (de-duplicated, order-stable). This is the
    query/keyword bridge: ['turn'] -> ['turn','revolve','revolved','lathe',...]."""
    seen = {}
    for t in tokens or []:
        for x in (stem(t), *concept_siblings(t)):
            if x and x not in seen:
                seen[x] = True
    return list(seen)


def concept_tags(*texts) -> list:
    """The general concept KEYS implied by some text (name/summary/category). E.g. a summary
    mentioning 'revolve a shape' -> ['revolve']; used to tag entries with their geometry concepts."""
    toks = set()
    for txt in texts:
        toks |= set(tokenize(txt))
        toks |= {t.lower() for t in re.findall(r"[a-z0-9]+", (txt or "").lower())}
    tags = []
    for i, cl in enumerate(_CONCEPT_CLUSTERS):
        if toks & cl:
            # name the cluster by a stable representative (its alphabetically-first API-ish token)
            tags.append(sorted(cl)[0])
    return sorted(set(tags))


# --- 3. Per-entry enrichment (general; derived from the entry's OWN fields) --------------------
def enrich_keywords(entry: dict) -> list:
    """Normalized + concept-expanded keyword set for ONE API entry, derived only from its own
    name / summary / category / existing keywords. Uniform rule over every entry (no per-op code)."""
    base = []
    base += tokenize(entry.get("name", ""))
    # split CamelCase names too (cboreHole -> cbore, hole)
    for w in re.findall(r"[A-Z]?[a-z0-9]+", entry.get("name", "")):
        base.append(stem(w.lower()))
    base += tokenize(entry.get("summary", ""))
    base += tokenize(entry.get("category", ""))
    base += [stem(k) for k in entry.get("keywords", []) or []]
    return sorted(expand_tokens(base))


def crosslink_examples(api: list, examples: list):
    """STRUCTURAL op<->example links via api_used (not text matching), plus a normalized search blob
    per example. Returns (op_id_to_example_ids, example_id_to_tokens). This is what fixes
    'cadquery_search("revolve")["examples"] == []': the link exists because the example USES revolve.
    """
    by_id = {e["id"]: e for e in api}
    by_name = {}
    for e in api:
        by_name.setdefault(e["name"].lower(), e["id"])

    op_to_ex = {}
    ex_tokens = {}
    for x in examples or []:
        xid = x.get("id")
        blob = " ".join([x.get("title", ""), x.get("description", "")] + list(x.get("api_used", [])))
        ex_tokens[xid] = sorted(expand_tokens(tokenize(blob)))
        for used in x.get("api_used", []) or []:
            # api_used entries look like 'Workplane.revolve' or 'revolve'
            oid = None
            if used in by_id:
                oid = used
            else:
                short = used.split(".")[-1].lower()
                oid = by_name.get(used.lower()) or by_name.get(short)
            if oid:
                op_to_ex.setdefault(oid, [])
                if xid not in op_to_ex[oid]:
                    op_to_ex[oid].append(xid)
    return op_to_ex, ex_tokens


def build_index(api: list, examples: list) -> dict:
    """Assemble the full enrichment index for a KB (additive; the source KB is never mutated).
    Deterministic — same KB in, same index out."""
    op_to_ex, ex_tokens = crosslink_examples(api, examples)
    entries = {}
    for e in api:
        entries[e["id"]] = {
            "keywords": enrich_keywords(e),
            "concepts": concept_tags(e.get("name", ""), e.get("summary", ""), e.get("category", "")),
            "examples": op_to_ex.get(e["id"], []),
        }
    return {
        "version": "enrich-1",
        "entries": entries,
        "example_tokens": ex_tokens,
        "concept_clusters": [sorted(c) for c in _CONCEPT_CLUSTERS],
    }
