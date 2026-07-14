/**
 * TrueSolids Knowledge Graph
 * L0: multi-color object types
 * On object click: relation graph (parts + mates) + plan panel
 * Further drill: cards → parts → primitives
 */
(function () {
  "use strict";

  function $(s, r) { return (r || document).querySelector(s); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  var state = {
    view: "objects", // objects | topology | hierarchy
    level: 0,
    object_key: "",
    card_id: "",
    role: "",
    object_color: "",
    topo: null,
    hierarchy: null,
  };

  function sizeClass(n) {
    if (n >= 5) return "lg";
    if (n >= 3) return "md";
    return "sm";
  }

  /* ---------- breadcrumb ---------- */
  function renderBreadcrumb() {
    var el = $("#struct-crumb");
    if (!el) return;
    var parts = [{ label: "All objects", action: "home" }];
    if (state.object_key) {
      parts.push({ label: state.object_key, action: "object" });
    }
    if (state.view === "hierarchy" && state.level >= 2 && state.card_id) {
      parts.push({ label: "parts", action: "parts" });
    }
    if (state.view === "hierarchy" && state.level >= 3 && state.role) {
      parts.push({ label: state.role, action: "role" });
    }
    el.innerHTML = parts
      .map(function (p, i) {
        var last = i === parts.length - 1;
        if (last) return '<span class="struct-crumb-cur">' + esc(p.label) + "</span>";
        return (
          '<button type="button" class="struct-crumb-btn" data-act="' +
          p.action +
          '">' +
          esc(p.label) +
          '</button><span class="struct-crumb-sep">›</span>'
        );
      })
      .join("");
    el.querySelectorAll("[data-act]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var a = btn.getAttribute("data-act");
        if (a === "home") {
          state.view = "objects";
          state.level = 0;
          state.object_key = state.card_id = state.role = "";
          loadObjects();
        } else if (a === "object") {
          openObject(state.object_key, state.object_color);
        }
      });
    });
  }

  /* ---------- L0 objects ---------- */
  function loadObjects() {
    var graph = $("#struct-graph");
    if (graph) graph.innerHTML = '<p class="note op-loading">Loading knowledge graph…</p>';
    state.view = "objects";
    fetch("/api/structure/hierarchy?level=0", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (d) {
        if (!d || !d.ok) throw new Error((d && d.error) || "load failed");
        state.hierarchy = d;
        renderBreadcrumb();
        renderObjectNodes(d);
        renderDetailObjects(d);
      })
      .catch(function (e) {
        if (graph)
          graph.innerHTML =
            '<div class="struct-empty"><p class="err">Failed to load</p><p class="note">' +
            esc(e.message || e) +
            '</p><button type="button" class="op-btn-ghost" id="struct-retry">Retry</button></div>';
        var rt = $("#struct-retry");
        if (rt) rt.onclick = loadObjects;
      });
  }

  function renderObjectNodes(d) {
    var graph = $("#struct-graph");
    if (!graph) return;
    var nodes = d.nodes || [];
    if (!nodes.length) {
      graph.innerHTML =
        '<div class="struct-empty"><p>No structure cards yet.</p></div>';
      return;
    }
    graph.className = "struct-canvas op-card kg-canvas";
    var html = '<div class="struct-orbit level-0 kg-orbit">';
    nodes.forEach(function (n, i) {
      var col = n.color || "#e8a04a";
      var sz = sizeClass(n.n_cards || 1);
      html +=
        '<button type="button" class="struct-node kind-object sz-' +
        sz +
        '" data-idx="' +
        i +
        '" style="--i:' +
        i +
        ";--node-color:" +
        col +
        ";border-color:" +
        col +
        '">' +
        '<span class="struct-node-glow" style="background:radial-gradient(circle,' +
        col +
        "44,transparent 65%)" +
        '"></span>' +
        '<span class="struct-node-lab">' +
        esc(n.label) +
        "</span>" +
        '<span class="struct-node-meta">' +
        esc((n.n_cards || 0) + " card" + ((n.n_cards || 0) === 1 ? "" : "s")) +
        "</span></button>";
    });
    html += "</div>";
    html +=
      '<div class="kg-legend"><span class="note">Each object type has a unique color · click to open its relation graph</span></div>';
    graph.innerHTML = html;
    graph.querySelectorAll(".struct-node").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var n = nodes[parseInt(btn.getAttribute("data-idx"), 10)];
        if (!n || !n.drill) return;
        openObject(n.drill.object_key || n.label, n.color);
      });
    });
  }

  function renderDetailObjects(d) {
    var el = $("#struct-detail");
    if (!el) return;
    el.innerHTML =
      '<div class="struct-detail-head">' +
      '<span class="op-pill violet">object_types</span>' +
      "<h3>Object types in memory</h3>" +
      '<p class="note">Click a colored node to explore its part graph and plan mates.</p></div>' +
      '<div class="mem-fields">' +
      '<div><span class="mem-k">n object types</span><b>' +
      esc(String((d.nodes || []).length)) +
      "</b></div>" +
      '<div><span class="mem-k">n cards</span><b>' +
      esc(String((d.detail && d.detail.n_cards) || "—")) +
      "</b></div></div>";
  }

  /* ---------- topology view ---------- */
  function openObject(ok, color) {
    state.view = "topology";
    state.object_key = ok;
    state.object_color = color || "";
    state.card_id = "";
    state.role = "";
    state.level = 1;
    loadTopology(ok, null);
  }

  function loadTopology(ok, cardId) {
    var graph = $("#struct-graph");
    if (graph && !graph.querySelector("svg.kg-svg")) {
      graph.innerHTML = '<p class="note op-loading">Building relation graph…</p>';
    }
    var url =
      "/api/structure/topology?object_key=" +
      encodeURIComponent(ok || "") +
      (cardId ? "&card_id=" + encodeURIComponent(cardId) : "");
    fetch(url, { credentials: "same-origin", cache: "no-store" })
      .then(function (r) {
        return r.json();
      })
      .then(function (d) {
        if (!d || !d.ok) throw new Error((d && d.error) || "topology failed");
        state.topo = d;
        state.object_color = d.object_color || state.object_color;
        state.card_id = cardId || d.card_id || "";
        renderBreadcrumb();
        renderTopologyGraph(d);
        renderTopologyDetail(d);
      })
      .catch(function (e) {
        if (graph)
          graph.innerHTML =
            '<div class="struct-empty"><p class="err">' +
            esc(e.message || e) +
            "</p></div>";
      });
  }

  function layoutForce(nodes, edges, W, H) {
    // simple spring layout (enough for ≤20 parts)
    var pos = {};
    var n = nodes.length || 1;
    nodes.forEach(function (nd, i) {
      var a = (i / n) * Math.PI * 2 - Math.PI / 2;
      var rad = Math.min(W, H) * 0.32;
      pos[nd.id] = {
        x: W / 2 + Math.cos(a) * rad,
        y: H / 2 + Math.sin(a) * rad,
        vx: 0,
        vy: 0,
      };
    });
    var ids = nodes.map(function (nd) {
      return nd.id;
    });
    for (var iter = 0; iter < 80; iter++) {
      // repulsion
      for (var i = 0; i < ids.length; i++) {
        for (var j = i + 1; j < ids.length; j++) {
          var a = pos[ids[i]],
            b = pos[ids[j]];
          var dx = a.x - b.x,
            dy = a.y - b.y;
          var dist = Math.sqrt(dx * dx + dy * dy) || 1;
          var f = 2800 / (dist * dist);
          var fx = (dx / dist) * f,
            fy = (dy / dist) * f;
          a.vx += fx;
          a.vy += fy;
          b.vx -= fx;
          b.vy -= fy;
        }
      }
      // springs
      edges.forEach(function (e) {
        var a = pos[e.from],
          b = pos[e.to];
        if (!a || !b) return;
        var dx = b.x - a.x,
          dy = b.y - a.y;
        var dist = Math.sqrt(dx * dx + dy * dy) || 1;
        var f = (dist - 120) * 0.04;
        var fx = (dx / dist) * f,
          fy = (dy / dist) * f;
        a.vx += fx;
        a.vy += fy;
        b.vx -= fx;
        b.vy -= fy;
      });
      // center gravity + integrate
      ids.forEach(function (id) {
        var p = pos[id];
        p.vx += (W / 2 - p.x) * 0.01;
        p.vy += (H / 2 - p.y) * 0.01;
        p.x += p.vx * 0.6;
        p.y += p.vy * 0.6;
        p.vx *= 0.7;
        p.vy *= 0.7;
        p.x = Math.max(50, Math.min(W - 50, p.x));
        p.y = Math.max(50, Math.min(H - 50, p.y));
      });
    }
    return pos;
  }

  function renderTopologyGraph(d) {
    var graph = $("#struct-graph");
    if (!graph) return;
    graph.className = "struct-canvas op-card kg-canvas kg-topo-host";
    var nodes = d.nodes || [];
    var edges = d.edges || [];
    var W = Math.max(graph.clientWidth || 640, 480);
    var H = 440;
    if (!nodes.length) {
      graph.innerHTML =
        '<div class="struct-empty"><p>No part topology recorded for this object yet.</p></div>';
      return;
    }
    var pos = layoutForce(nodes, edges, W, H);
    var svg =
      '<svg class="kg-svg" viewBox="0 0 ' +
      W +
      " " +
      H +
      '" width="100%" height="' +
      H +
      '">' +
      "<defs>" +
      '<marker id="kg-arrow" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">' +
      '<path d="M0,0 L6,3 L0,6 Z" fill="#94a3b8"/></marker>' +
      "</defs>";

    // ambient glow rings
    svg +=
      '<circle class="kg-ambient" cx="' +
      W / 2 +
      '" cy="' +
      H / 2 +
      '" r="' +
      Math.min(W, H) * 0.38 +
      '" fill="none" stroke="' +
      esc(d.object_color || "#e8a04a") +
      '" stroke-opacity="0.12" stroke-width="40"/>';

    edges.forEach(function (e, i) {
      var a = pos[e.from],
        b = pos[e.to];
      if (!a || !b) return;
      var midX = (a.x + b.x) / 2,
        midY = (a.y + b.y) / 2;
      // curve self-edges
      var path;
      if (e.from === e.to || e.from_role === e.to_role) {
        path =
          "M" +
          a.x +
          "," +
          a.y +
          " C" +
          (a.x + 50) +
          "," +
          (a.y - 60) +
          " " +
          (a.x - 50) +
          "," +
          (a.y - 60) +
          " " +
          a.x +
          "," +
          a.y;
      } else {
        var cx = midX + (b.y - a.y) * 0.12;
        var cy = midY - (b.x - a.x) * 0.12;
        path =
          "M" + a.x + "," + a.y + " Q" + cx + "," + cy + " " + b.x + "," + b.y;
      }
      var dash = e.dashes ? ' stroke-dasharray="6 4"' : "";
      svg +=
        '<path class="kg-edge" d="' +
        path +
        '" fill="none" stroke="' +
        esc(e.color || "#94a3b8") +
        '" stroke-width="' +
        (e.width || 2) +
        '" opacity="0.85"' +
        dash +
        ' marker-end="url(#kg-arrow)" style="--ei:' +
        i +
        '"/>';
      if (e.label) {
        svg +=
          '<text class="kg-edge-lab" x="' +
          midX +
          '" y="' +
          (midY - 6) +
          '" fill="' +
          esc(e.color || "#94a3b8") +
          '">' +
          esc(e.label) +
          "</text>";
      }
    });

    nodes.forEach(function (n, i) {
      var p = pos[n.id];
      if (!p) return;
      var r = 22 + Math.min(14, (n.count || 1) * 2);
      var col = n.color || "#e8a04a";
      svg +=
        '<g class="kg-node" data-role="' +
        esc(n.role || n.label) +
        '" style="--ni:' +
        i +
        '">' +
        '<circle cx="' +
        p.x +
        '" cy="' +
        p.y +
        '" r="' +
        (r + 6) +
        '" fill="' +
        col +
        '" opacity="0.12" class="kg-node-halo"/>' +
        '<circle cx="' +
        p.x +
        '" cy="' +
        p.y +
        '" r="' +
        r +
        '" fill="#0c1016" stroke="' +
        col +
        '" stroke-width="2.5"' +
        (n.freeform ? ' class="kg-node-freeform"' : "") +
        "/>" +
        '<text x="' +
        p.x +
        '" y="' +
        (p.y + 4) +
        '" text-anchor="middle" class="kg-node-lab" fill="#f4f6fa">' +
        esc((n.label || "").slice(0, 10)) +
        "</text>" +
        '<text x="' +
        p.x +
        '" y="' +
        (p.y + r + 14) +
        '" text-anchor="middle" class="kg-node-sub" fill="#9aa6b8">×' +
        esc(String(n.count || 1)) +
        (n.n_primitives ? " · " + n.n_primitives + "p" : "") +
        "</text></g>";
    });
    svg += "</svg>";

    var legend =
      '<div class="kg-legend kg-edge-legend">' +
      '<span><i style="background:#e8a04a"></i>flush</span>' +
      '<span><i style="background:#2ee6c5"></i>self-mate</span>' +
      '<span><i style="background:#7dd3fc"></i>coaxial</span>' +
      '<span><i style="background:#a78bfa"></i>hinge</span>' +
      '<span class="note">' +
      esc(String(d.n_nodes || 0)) +
      " parts · " +
      esc(String(d.n_edges || 0)) +
      " mates" +
      (d.merged ? " · merged designs" : "") +
      "</span></div>";

    graph.innerHTML = svg + legend;

    graph.querySelectorAll(".kg-node").forEach(function (g) {
      g.addEventListener("click", function () {
        var role = g.getAttribute("data-role");
        if (!role || !state.card_id) {
          // pick first card to drill primitives
          var cards = (d.cards || []);
          if (cards[0]) {
            state.card_id = cards[0].card_id;
            state.role = role;
            state.view = "hierarchy";
            state.level = 3;
            loadHierarchy();
          }
          return;
        }
        state.role = role;
        state.view = "hierarchy";
        state.level = 3;
        loadHierarchy();
      });
    });
  }

  function renderTopologyDetail(d) {
    var el = $("#struct-detail");
    if (!el) return;
    var cards = d.cards || [];
    var lines = [];
    lines.push('<div class="struct-detail-head">');
    lines.push(
      '<span class="op-pill" style="background:' +
        esc(d.object_color || "#e8a04a") +
        "22;color:" +
        esc(d.object_color || "#e8a04a") +
        '">' +
        esc(d.object_key || "object") +
        "</span>"
    );
    lines.push("<h3>" + esc(d.title || d.object_key || "Topology") + "</h3>");
    lines.push(
      '<p class="note">Part roles and mate relations from host-extracted plans. Click a node to drill to primitives.</p>'
    );
    lines.push("</div>");
    lines.push('<div class="mem-fields">');
    lines.push(
      '<div><span class="mem-k">parts</span><b>' +
        esc(String(d.n_nodes || 0)) +
        "</b></div>"
    );
    lines.push(
      '<div><span class="mem-k">mates</span><b>' +
        esc(String(d.n_edges || 0)) +
        "</b></div>"
    );
    lines.push(
      '<div><span class="mem-k">designs</span><b>' +
        esc(String(d.n_cards || 0)) +
        "</b></div>"
    );
    if (d.assembly_kind)
      lines.push(
        '<div><span class="mem-k">assembly</span><b>' +
          esc(d.assembly_kind) +
          "</b></div>"
      );
    lines.push("</div>");

    if (cards.length) {
      lines.push('<h4 class="struct-subh">Designs in this type</h4>');
      lines.push('<div class="kg-card-list">');
      cards.forEach(function (c) {
        var on = state.card_id && state.card_id === c.card_id ? " is-on" : "";
        lines.push(
          '<button type="button" class="kg-card-item' +
            on +
            '" data-card="' +
            esc(c.card_id) +
            '">' +
            "<strong>" +
            esc(c.title || c.card_id) +
            "</strong>" +
            '<span class="note">' +
            esc(String(c.n_parts || 0)) +
            " parts · " +
            esc(String(c.n_mates || 0)) +
            " mates" +
            (c.human_approved ? " · approved" : "") +
            "</span></button>"
        );
      });
      lines.push("</div>");
    }

    if (d.constraints && d.constraints.length) {
      lines.push('<h4 class="struct-subh">Constraints</h4><ul class="struct-mates">');
      d.constraints.slice(0, 8).forEach(function (c) {
        lines.push("<li>" + esc(typeof c === "string" ? c : JSON.stringify(c)) + "</li>");
      });
      lines.push("</ul>");
    }
    if (d.build_outline && d.build_outline.length) {
      lines.push(
        '<h4 class="struct-subh">Build outline</h4><p class="mono note">' +
          esc(d.build_outline.join(" → ")) +
          "</p>"
      );
    }

    lines.push(
      '<button type="button" class="op-btn-ghost" id="kg-list-parts" style="margin-top:12px">List parts →</button>'
    );

    el.innerHTML = lines.join("");
    el.querySelectorAll("[data-card]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var cid = btn.getAttribute("data-card");
        state.card_id = cid;
        loadTopology(state.object_key, cid);
      });
    });
    var lp = $("#kg-list-parts");
    if (lp) {
      lp.addEventListener("click", function () {
        if (!state.card_id && cards[0]) state.card_id = cards[0].card_id;
        state.view = "hierarchy";
        state.level = 2;
        loadHierarchy();
      });
    }
  }

  /* ---------- classic hierarchy L2/L3 ---------- */
  function loadHierarchy() {
    var graph = $("#struct-graph");
    if (graph) graph.innerHTML = '<p class="note op-loading">Loading…</p>';
    var p = new URLSearchParams();
    p.set("level", String(state.level));
    if (state.object_key) p.set("object_key", state.object_key);
    if (state.card_id) p.set("card_id", state.card_id);
    if (state.role) p.set("role", state.role);
    fetch("/api/structure/hierarchy?" + p.toString(), {
      credentials: "same-origin",
      cache: "no-store",
    })
      .then(function (r) {
        return r.json();
      })
      .then(function (d) {
        if (!d || !d.ok) throw new Error((d && d.error) || "failed");
        state.hierarchy = d;
        renderBreadcrumb();
        renderHierarchyNodes(d);
        renderHierarchyDetail(d);
      })
      .catch(function (e) {
        if (graph)
          graph.innerHTML =
            '<div class="struct-empty"><p class="err">' +
            esc(e.message || e) +
            "</p></div>";
      });
  }

  function renderHierarchyNodes(d) {
    var graph = $("#struct-graph");
    if (!graph) return;
    graph.className = "struct-canvas op-card kg-canvas";
    var nodes = d.nodes || [];
    if (!nodes.length) {
      graph.innerHTML = '<div class="struct-empty"><p>No nodes at this level.</p></div>';
      return;
    }
    var html = '<div class="struct-orbit level-' + d.level + '">';
    nodes.forEach(function (n, i) {
      var col = n.color || state.object_color || "#e8a04a";
      html +=
        '<button type="button" class="struct-node kind-' +
        esc(n.kind || "node") +
        " sz-md\" data-idx=\"" +
        i +
        '" style="--i:' +
        i +
        ";--node-color:" +
        col +
        ";border-color:" +
        col +
        '">' +
        '<span class="struct-node-glow" style="background:radial-gradient(circle,' +
        col +
        "40,transparent 65%)\"></span>" +
        '<span class="struct-node-lab">' +
        esc(n.label) +
        "</span>" +
        (n.primitive_type
          ? '<span class="struct-node-meta">' + esc(n.primitive_type) + "</span>"
          : n.n_primitives != null
          ? '<span class="struct-node-meta">' +
            esc(String(n.n_primitives)) +
            " prims</span>"
          : "") +
        "</button>";
    });
    html += "</div>";
    graph.innerHTML = html;
    graph.querySelectorAll(".struct-node").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var n = nodes[parseInt(btn.getAttribute("data-idx"), 10)];
        if (!n) return;
        if (n.drill) {
          state.level = n.drill.level;
          state.object_key = n.drill.object_key || state.object_key;
          state.card_id = n.drill.card_id || state.card_id;
          state.role = n.drill.role || "";
          loadHierarchy();
        }
      });
    });
  }

  function renderHierarchyDetail(d) {
    var el = $("#struct-detail");
    if (!el) return;
    var det = d.detail || {};
    var html =
      '<div class="struct-detail-head"><span class="op-pill violet">' +
      esc(d.level_name || "level") +
      "</span><h3>" +
      esc(d.card_title || d.role || state.object_key || "Detail") +
      "</h3></div><div class=\"mem-fields\">";
    Object.keys(det).forEach(function (k) {
      var v = det[k];
      if (Array.isArray(v)) v = v.join(", ");
      if (v == null || v === "") return;
      html +=
        '<div><span class="mem-k">' +
        esc(k.replace(/_/g, " ")) +
        "</span><b>" +
        esc(String(v)) +
        "</b></div>";
    });
    html += "</div>";
    if (d.mates && d.mates.length) {
      html += '<h4 class="struct-subh">Mates</h4><ul class="struct-mates">';
      d.mates.forEach(function (m) {
        html +=
          "<li><code>" +
          esc(m.from_role) +
          "</code> → <code>" +
          esc(m.to_role) +
          "</code> " +
          esc(m.joint || "") +
          "</li>";
      });
      html += "</ul>";
    }
    html +=
      '<button type="button" class="op-btn-ghost" id="kg-back-topo" style="margin-top:12px">← Relation graph</button>';
    el.innerHTML = html;
    var b = $("#kg-back-topo");
    if (b)
      b.onclick = function () {
        openObject(state.object_key, state.object_color);
      };
  }

  function boot() {
    if (!$("#struct-graph")) return;
    var back = $("#struct-back");
    if (back) {
      back.addEventListener("click", function () {
        if (state.view === "hierarchy" && state.level >= 3) {
          state.level = 2;
          state.role = "";
          loadHierarchy();
        } else if (state.view === "hierarchy") {
          openObject(state.object_key, state.object_color);
        } else if (state.view === "topology") {
          state.view = "objects";
          state.object_key = state.card_id = "";
          loadObjects();
        }
      });
    }
    var all = $("#struct-all");
    if (all) {
      all.addEventListener("click", function () {
        state.view = "objects";
        state.level = 0;
        state.object_key = state.card_id = state.role = "";
        loadObjects();
      });
    }
    loadObjects();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
