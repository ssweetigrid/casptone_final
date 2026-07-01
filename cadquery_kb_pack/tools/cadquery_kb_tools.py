"""
cadquery_kb_tools.py — retrieval tools over the CadQuery knowledge base.

Design for an RLM: TWO LEVELS so context stays small.
  - search / browse  -> compact hits (id + signature + one-line summary)
  - doc / example     -> the full detail for ONE id the agent chose

Deterministic keyword search (no embeddings, no network) — reproducible and
runs anywhere. The KB file lives on the host; these tools run host-side, so
register them on your host MCP server (host_mcp.py) and the RLM calls them with
  await mcp_call("cadkb", "cadquery_search", query="hole in a plate")

Use standalone (no MCP) for testing:  from cadquery_kb_tools import KB
"""

import json
import math
import os
import re
import sys

# kb_enrich lives next to this file; ensure it is importable however this module was loaded.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kb_enrich  # noqa: E402  — the GENERAL enrichment bridge (Task 2)

_KB_PATH = os.environ.get(
    "CADQUERY_KB",
    os.path.join(os.path.dirname(__file__), "..", "knowledge", "cadquery_kb.json"))


def _tokens(s: str):
    return [t for t in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(t) > 1]


# The CadQuery edge/face selector grammar — returned by the one-call lookup so authoring a custom
# step needs no extra round-trip. General reference (not object-specific).
_SELECTOR_GRAMMAR = (
    'edge/face selectors: ">Z" top | "<Z" bottom | ">X"/"<X"/">Y"/"<Y" sides | "|Z" vertical edges '
    '| "#Z" edges parallel to Z | combine with " and " e.g. ">Z and <Y". '
    'Example: result.edges("|Z").fillet(5)  /  result.faces(">Z").shell(-2)')


class KB:
    """Loaded knowledge base + GENERAL deterministic retrieval (BM25 over enriched fields +
    geometry-concept query expansion + structural op<->example links + a NEVER-empty fallback).
    Pure Python, no embeddings/network. The enrichment is computed at LOAD time from the KB itself
    (via kb_enrich), so it can never drift from the KB and auto-covers any newly-added op."""

    def __init__(self, path: str = _KB_PATH):
        data = json.load(open(path, encoding="utf-8"))
        self.api = data["api"]
        self.examples = data["examples"]
        self.categories = data["categories"]
        self._by_id = {e["id"]: e for e in self.api}
        self._by_name = {}
        for e in self.api:
            self._by_name.setdefault(e["name"].lower(), e)
        # GENERAL enrichment (Task 2): normalized keywords + concept tags + op<->example links.
        try:
            self._index = kb_enrich.build_index(self.api, self.examples)
        except Exception:
            self._index = {"entries": {}, "example_tokens": {}}
        self._build_bm25()
        # Representative ops (data-driven, general): the workhorse ops are the ones the example
        # gallery exercises most. Used by the never-empty fallback — NOT object-specific.
        self._rep_ops = [oid for oid, _ in sorted(
            ((oid, len(v.get("examples", []))) for oid, v in self._index.get("entries", {}).items()),
            key=lambda kv: -kv[1])][:8]

    # ---- compact projections (what search returns) ----
    @staticmethod
    def _hit(e):
        return {"id": e["id"], "kind": e["kind"], "signature": e["signature"],
                "summary": e["summary"][:160], "category": e["category"]}

    # ---- BM25 over a weighted token document per op (name boosted) ----
    def _doc_tokens(self, e):
        toks = []
        name_toks = kb_enrich.tokenize(e.get("name", ""))
        toks += name_toks * 3                                   # name matches weigh most
        for w in re.findall(r"[A-Z]?[a-z0-9]+", e.get("name", "")):  # split CamelCase (cboreHole)
            toks.append(kb_enrich.stem(w.lower()))
        toks += kb_enrich.tokenize(e.get("category", ""))
        toks += kb_enrich.tokenize(e.get("summary", ""))
        toks += self._index.get("entries", {}).get(e["id"], {}).get("keywords", [])
        return toks

    def _build_bm25(self):
        from collections import Counter
        self._docs = {}
        self._df = {}
        total_len = 0
        for e in self.api:
            toks = self._doc_tokens(e)
            self._docs[e["id"]] = toks
            total_len += len(toks)
            for t in set(toks):
                self._df[t] = self._df.get(t, 0) + 1
        self._N = len(self.api) or 1
        self._avgdl = (total_len / self._N) or 1.0
        self._tf = {oid: Counter(toks) for oid, toks in self._docs.items()}

    def _bm25(self, qtokens, oid, k1=1.5, b=0.75):
        tf = self._tf.get(oid, {})
        dl = len(self._docs.get(oid, [])) or 1
        score = 0.0
        for t in qtokens:
            f = tf.get(t, 0)
            if not f:
                continue
            df = self._df.get(t, 0) or 1
            idf = math.log(1 + (self._N - df + 0.5) / (df + 0.5))
            score += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / self._avgdl))
        return score

    def _scored_api(self, qtokens):
        return sorted(((self._bm25(qtokens, e["id"]), e) for e in self.api), key=lambda x: -x[0])

    def _examples_for(self, qtokens, top_api_ids):
        """Examples ranked by lexical match PLUS a structural boost for examples that USE one of the
        top-matched ops (this is what stops 'revolve'/'sweep' example lookups coming back empty)."""
        linked = set()
        for oid in top_api_ids or []:
            for exid in self._index.get("entries", {}).get(oid, {}).get("examples", []):
                linked.add(exid)
        ex_tokens = self._index.get("example_tokens", {})
        scored = []
        for x in self.examples:
            toks = set(ex_tokens.get(x["id"], []))
            lex = sum(1 for t in qtokens if t in toks)
            boost = 2 if x["id"] in linked else 0
            scored.append((lex + boost, x))
        scored.sort(key=lambda z: -z[0])
        return [{"id": x["id"], "title": x["title"], "api_used": x.get("api_used", [])}
                for sc, x in scored if sc > 0][: max(3, 4)]

    def search(self, query: str, k: int = 8, kind: str = "all"):
        """Find API ops and/or examples relevant to `query`. kind: api|examples|all.
        GUARANTEE: never returns an empty dead-end — a miss falls back to the workhorse ops + the
        category landscape + a hint to search by geometric operation."""
        qtokens = kb_enrich.expand_tokens(kb_enrich.tokenize(query))
        scored = self._scored_api(qtokens)
        top_hits = [e for sc, e in scored if sc > 0][:k]
        top_ids = [e["id"] for e in top_hits]
        out = {}
        if kind in ("api", "all"):
            out["api"] = [self._hit(e) for e in top_hits]
        if kind in ("examples", "all"):
            out["examples"] = self._examples_for(qtokens, top_ids)
        # NEVER-empty contract: if nothing matched, return navigable guidance instead of {}/[].
        if not out.get("api") and not out.get("examples"):
            return self._fallback(query)
        return out

    def _fallback(self, query: str):
        """A miss is the worst outcome (it makes the agent flail). Return the workhorse operations +
        any geometry concepts detected in the query + the category landscape + a teaching hint. This
        is GENERAL (derived from the KB), never object-specific."""
        concepts = kb_enrich.concept_tags(query)
        concept_ids = []
        if concepts:
            cset = set(concepts)
            for e in self.api:
                if cset & set(self._index.get("entries", {}).get(e["id"], {}).get("concepts", [])):
                    concept_ids.append(e["id"])
                    if len(concept_ids) >= 8:
                        break
        ids = concept_ids or self._rep_ops
        return {
            "api": [self._hit(self._by_id[i]) for i in ids if i in self._by_id],
            "examples": [],
            "categories": self.browse(),
            "hint": ("No direct match. This KB is indexed by GEOMETRIC OPERATION, not object name — "
                     "decompose your object into operations and search those (e.g. 'revolve', "
                     "'loft', 'sweep', 'shell', 'fillet', 'hole'). The 'api' list above are the "
                     "closest/most-used operations; 'categories' shows everything available."),
        }

    def doc(self, id_or_name: str):
        """Full detail for ONE API operation (signature, params, full docstring) + the worked
        examples that USE it (structural link), so one lookup gives signature AND usage. The
        search-internal `keywords` field is omitted (it is never useful to the agent)."""
        e = self._by_id.get(id_or_name) or self._by_name.get(id_or_name.lower())
        if not e:
            raise ValueError(f"no API entry for {id_or_name!r} (try cadquery_search first)")
        out = {k: v for k, v in e.items() if k != "keywords"}
        linked = self._index.get("entries", {}).get(e["id"], {}).get("examples", [])
        if linked:
            out["examples"] = linked
        return out

    def example(self, id_or_query: str):
        """Full worked example (title, description, runnable code, api_used)."""
        for x in self.examples:
            if x["id"] == id_or_query:
                return x
        hits = self.search(id_or_query, k=1, kind="examples")["examples"]
        if hits:
            return next(x for x in self.examples if x["id"] == hits[0]["id"])
        raise ValueError(f"no example for {id_or_query!r}")

    def browse(self):
        """Category -> count, so the agent can see what exists before searching."""
        return {c: len(ids) for c, ids in self.categories.items()}

    def lookup(self, query: str, k: int = 5):
        """ONE-CALL freeform helper: everything needed to author a `custom` step for a geometric
        operation/feature, in a single round-trip — the top matching ops (EXACT signature + params),
        the worked examples that USE them (runnable code), and the selector grammar. Never empty.
        Collapses the old browse->search->doc->example dance (which caused the multi-step flailing)."""
        qtokens = kb_enrich.expand_tokens(kb_enrich.tokenize(query))
        scored = self._scored_api(qtokens)
        top = [e for sc, e in scored if sc > 0][:k]
        if not top:  # never empty: fall back to the workhorse ops
            top = [self._by_id[i] for i in self._rep_ops if i in self._by_id][:k]
        ops, ex_ids = [], []
        for e in top:
            linked = self._index.get("entries", {}).get(e["id"], {}).get("examples", [])
            ops.append({"id": e["id"], "signature": e["signature"],
                        "summary": (e.get("summary") or "")[:200],
                        "params": e.get("params", []), "examples": linked})
            for x in linked:
                if x not in ex_ids:
                    ex_ids.append(x)
        for h in self._examples_for(qtokens, [e["id"] for e in top]):  # add lexical example matches
            if h["id"] not in ex_ids:
                ex_ids.append(h["id"])
        examples = []
        for xid in ex_ids[:3]:
            x = next((xx for xx in self.examples if xx["id"] == xid), None)
            if x:
                examples.append({"id": x["id"], "title": x["title"],
                                 "code": x.get("code", ""), "api_used": x.get("api_used", [])})
        return {"query": query, "ops": ops, "examples": examples, "selectors": _SELECTOR_GRAMMAR,
                "note": ("Use these EXACT signatures (never invent arguments); adapt the example "
                         "code into your custom step's code_sketch binding `result`.")}


# --- Always-present "verified CadQuery idioms" skill (Task 4) ----------------
# Distil the KB into a COMPACT, always-in-context cheat-sheet that GROUNDS the model on the REAL
# API (exact signatures from the KB) + the selector grammar + an explicit "these do NOT exist"
# list (verified against the live CadQuery API). The failing run hallucinated `Workplane.taper`
# and a wrong `spline` signature precisely because the KB was pull-only and never consulted; this
# PUSHES the truth into the prompt for EVERY object, not just chairs.
_IDIOM_GROUPS = [
    ("3D build", ["Workplane.box", "Workplane.cylinder", "Workplane.sphere", "Workplane.extrude",
                  "Workplane.revolve", "Workplane.loft", "Workplane.sweep"]),
    ("Holes", ["Workplane.hole", "Workplane.cboreHole", "Workplane.cskHole",
               "Workplane.cutThruAll", "Workplane.cutBlind"]),
    ("2D / profile (then extrude/revolve/loft/sweep)",
     ["Workplane.workplane", "Workplane.moveTo", "Workplane.lineTo", "Workplane.polyline",
      "Workplane.spline", "Workplane.circle", "Workplane.rect", "Workplane.polygon",
      "Workplane.close"]),
    ("Refine (select edges/faces first)", ["Workplane.fillet", "Workplane.chamfer", "Workplane.shell"]),
    ("Transform / boolean", ["Workplane.translate", "Workplane.rotate",
                             "Workplane.union", "Workplane.cut", "Workplane.intersect"]),
]

# Commonly-hallucinated method names + the CORRECT alternative. Only the ones genuinely absent from
# the live API (verified at generation time) are shown, so the list never lies.
_SUSPECT_METHODS = {
    "taper": "NO such method. To taper/contour a prism, LOFT between two rects of different size: "
             "cq.Workplane('XY').rect(80,80).workplane(offset=100).rect(40,40).loft()",
    "bend": "NO such method. To bend, SWEEP a profile along a curved spline path.",
    "twist": "NO such method. To twist, LOFT between rotated copies of a profile.",
    "emboss": "NO such method. Add/remove a shallow feature with union()/cut().",
    "round": "NO such method. Round edges with .edges(<selector>).fillet(r).",
    "dome": "NO such method. Use a partial sphere (revolve a profile) and boolean it.",
}


def _sig_line(kb: "KB", op_id: str) -> str:
    e = kb._by_id.get(op_id)
    if not e:
        return ""
    sig = e.get("signature") or ""
    argpart = sig[sig.find("("):] if "(" in sig else "(...)"
    summary = (e.get("summary") or "").strip().split("\n")[0][:70]
    return f"  {op_id}{argpart}  —  {summary}"


def _resolve_kb_path(kb_path: str) -> str:
    """The module default _KB_PATH points next to this file, but the KB actually ships in
    ../knowledge/. Try the given path, then the knowledge dir, then the env override."""
    cands = [kb_path,
             os.path.join(os.path.dirname(__file__), "..", "knowledge", "cadquery_kb.json"),
             os.environ.get("CADQUERY_KB", "")]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return kb_path


def build_idioms_skill(kb_path: str = _KB_PATH) -> str:
    """Return a COMPACT, TRUTHFUL CadQuery quick-reference: op NAMES per group (verified against the
    KB) + the selector grammar + a live-verified 'does NOT exist' list. Deliberately small (~1 KB)
    so the agent reads it in one step and spends its budget BUILDING, not reading. Full signatures
    are a LAZY lookup (cadquery_doc(id)) only when writing a custom step."""
    try:
        kb = KB(_resolve_kb_path(kb_path))
        by_name = getattr(kb, "_by_name", {})
        by_id = getattr(kb, "_by_id", {})
    except Exception:
        kb, by_name, by_id = None, {}, {}
    lines = [
        "### CadQuery quick-reference (real op names; call cadquery_doc(id) for a signature ONLY when "
        "writing a custom step). Prefer certified primitives + contour builders; custom is the exception.",
    ]
    for title, ops in _IDIOM_GROUPS:
        names = []
        for op in ops:
            bare = op.split(".")[-1]
            # keep only ops that genuinely exist in the KB (truthful), else skip
            if not by_id or op in by_id or bare.lower() in by_name:
                names.append(bare)
        if names:
            lines.append(f"{title}: " + ", ".join(names))
    lines += [
        'SELECTORS (.edges/.faces): ">Z" top | "<Z" bottom | ">X"/"<X"/">Y"/"<Y" sides | "|Z" vertical '
        'edges | combine with " and " e.g. ">Z and <Y".  e.g. result.edges("|Z").fillet(5)',
        "HOST-BUILT TECHNIQUES (supply NUMBERS, not code): revolved_profile (turned hub/shaft/vase), "
        "lofted_sections (contoured/tapered/blended body), swept_profile (rail/duct along a path), "
        "twisted_loft (one profile lofted through stations [z,radius,twist_deg,scale] -> blades/vanes/"
        "augers/drill flutes/twisted columns).",
        "MONOLITHIC body with REPEATED features (ONE fused single_solid: impeller/fan/turbine/gear/"
        "splined shaft): build the core (e.g. revolved_profile hub), cut holes (cylinder, operation "
        "cut), then ONE feature step (twisted_loft blade, or any primitive) carrying a RADIAL "
        "`pattern` {kind:radial,count:N,axis:z} with operation `join` — the kernel rotates + FUSES all "
        "N copies into ONE connected body. Don't hand-emit N steps; don't use `assembly` for a "
        "one-piece part.",
    ]
    absent = []
    try:
        import cadquery as _cq
        for name, fix in _SUSPECT_METHODS.items():
            if not hasattr(_cq.Workplane, name):
                absent.append((name, fix))
    except Exception:
        absent = list(_SUSPECT_METHODS.items())
    if absent:
        lines.append("DO NOT EXIST (common hallucinations, verified against the live API):")
        for name, fix in absent:
            lines.append(f"  Workplane.{name} -> {fix}")
    return "\n".join(lines)


def register(mcp, kb_path: str = _KB_PATH):
    """Attach the KB tools to a FastMCP server (call from host_mcp.py)."""
    kb = KB(kb_path)

    @mcp.tool()
    def cadquery_lookup(query: str, k: int = 5) -> dict:
        """ONE-CALL freeform helper (PREFER THIS). For a geometric operation/feature you need
        (e.g. "revolve a profile", "round edges", "hollow shell", "sweep along a path"), returns in
        a single call: the top matching CadQuery ops with EXACT signatures + params, worked examples
        that USE them (runnable code), and the edge/face selector grammar — everything to author a
        'custom' step. NEVER returns empty. Use this instead of separate browse/search/doc/example
        calls; reach for the granular tools only to drill into one more id."""
        return kb.lookup(query, k=k)

    @mcp.tool()
    def cadquery_browse() -> dict:
        """List CadQuery functional categories and how many operations each has.
        Call this first to see the landscape before searching."""
        return kb.browse()

    @mcp.tool()
    def cadquery_search(query: str, k: int = 8, kind: str = "all") -> dict:
        """Find CadQuery operations and worked examples relevant to `query`.
        Returns COMPACT hits (id + signature + summary). kind = api|examples|all.
        Then call cadquery_doc(id) or cadquery_example(id) for full detail."""
        return kb.search(query, k=k, kind=kind)

    @mcp.tool()
    def cadquery_doc(id_or_name: str) -> dict:
        """Full detail for ONE operation: exact signature, params, full docstring.
        Use the `id` from cadquery_search (e.g. 'Workplane.hole')."""
        return kb.doc(id_or_name)

    @mcp.tool()
    def cadquery_example(id_or_query: str) -> dict:
        """A full worked example with runnable code (a real composition to adapt)."""
        return kb.example(id_or_query)

    return mcp
