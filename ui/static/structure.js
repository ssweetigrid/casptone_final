/**
 * TrueSolids Knowledge Graph — Focus & Expand
 *
 * One continuous SVG network. Click a node → camera pans/zooms; neighbors
 * brighten by hop-distance; distant nodes fade. Never wipe the canvas on API errors.
 */
(function () {
  "use strict";

  function $(s, r) {
    return (r || document).querySelector(s);
  }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }
  function reduceMotion() {
    try {
      return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    } catch (e) {
      return false;
    }
  }

  var G = {
    nodes: [], // {id, kind, label, color, x, y, meta…}
    edges: [], // {from, to, label, color, dashes}
    focusId: null,
    camera: { cx: 400, cy: 280, scale: 1 },
    targetCam: null,
    anim: null,
    W: 800,
    H: 560,
    object_key: "",
    object_color: "#e8a04a",
    card_id: "",
    role_cards: {},
    cards: [],
    topo: null,
    mode: "universe", // universe | cluster
    // pan state
    panning: false,
    panLast: null,
    titlesByObject: {}, // object_key → [titles]
  };

  /* Calm TrueSolids palette — by kind, not rainbow */
  var PAL = {
    bg: "#0a0e14",
    objectFill: "#141b24",
    objectStroke: "#e8a04a",
    designFill: "#121a24",
    designStroke: "#5b9dff",
    designApproved: "#3fb950",
    partFill: "#121820",
    partStroke: "#8b9cb3",
    label: "#eef2f7",
    labelMuted: "#9aa8bc",
    mate: "#c4893a",
    has: "#4b5568",
    focus: "#f0b86a",
  };

  function kindStroke(n) {
    if (n.kind === "object") return PAL.objectStroke;
    if (n.kind === "design") return n.human_approved ? PAL.designApproved : PAL.designStroke;
    if (n.kind === "part") return PAL.partStroke;
    return PAL.objectStroke;
  }
  function kindFill(n) {
    if (n.kind === "object") return PAL.objectFill;
    if (n.kind === "design") return PAL.designFill;
    return PAL.partFill;
  }
  function nodeRadius(n) {
    if (n.kind === "object") return G.mode === "universe" ? 14 : 20;
    if (n.kind === "design") return 18;
    if (n.kind === "part") return 15;
    return 14;
  }
  function shortLabel(s, max) {
    s = String(s || "");
    max = max || 20;
    if (s.length <= max) return s;
    return s.slice(0, max - 1) + "\u2026";
  }

  /* ---------- hop distance ---------- */
  function buildAdj() {
    var adj = {};
    G.nodes.forEach(function (n) {
      adj[n.id] = [];
    });
    G.edges.forEach(function (e) {
      if (!adj[e.from]) adj[e.from] = [];
      if (!adj[e.to]) adj[e.to] = [];
      adj[e.from].push(e.to);
      adj[e.to].push(e.from);
    });
    return adj;
  }

  function hopDist(focusId) {
    var dist = {};
    G.nodes.forEach(function (n) {
      dist[n.id] = Infinity;
    });
    if (!focusId || dist[focusId] === undefined) {
      G.nodes.forEach(function (n) {
        dist[n.id] = 0;
      });
      return dist;
    }
    dist[focusId] = 0;
    var q = [focusId];
    var adj = buildAdj();
    while (q.length) {
      var u = q.shift();
      (adj[u] || []).forEach(function (v) {
        if (dist[v] > dist[u] + 1) {
          dist[v] = dist[u] + 1;
          q.push(v);
        }
      });
    }
    return dist;
  }

  function opacityFor(d) {
    if (!G.focusId || G.mode === "universe") return 1;
    // Keep dense assemblies readable (never “vanish” parts)
    if (d <= 1) return 1;
    if (d === 2) return 0.78;
    if (d === 3) return 0.52;
    return 0.38;
  }

  function cancelCameraAnim() {
    if (G.anim) {
      cancelAnimationFrame(G.anim);
      G.anim = null;
    }
  }

  /* ---------- layouts ---------- */
  /** Readable universe: even grid with room for labels under each node */
  function layoutUniverseGrid(nodes, W, H) {
    var n = nodes.length || 1;
    var cols = Math.ceil(Math.sqrt(n * 1.15));
    var rows = Math.ceil(n / cols);
    var padX = 56;
    var padY = 48;
    var cellW = (W - padX * 2) / Math.max(cols, 1);
    var cellH = (H - padY * 2) / Math.max(rows, 1);
    cellW = Math.max(cellW, 88);
    cellH = Math.max(cellH, 72);
    nodes.forEach(function (nd, i) {
      var c = i % cols;
      var r = Math.floor(i / cols);
      // center grid in canvas
      var gridW = cols * cellW;
      var gridH = rows * cellH;
      var ox = (W - gridW) / 2 + cellW / 2;
      var oy = (H - gridH) / 2 + cellH / 2 - 8;
      nd.x = ox + c * cellW;
      nd.y = oy + r * cellH;
    });
  }

  /**
   * Cluster layout for designs + many parts.
   * World grows with part count (two rings) so bikes are not crushed into a blob.
   */
  function layoutCluster(nodes, edges, W, H) {
    var parts = nodes.filter(function (n) {
      return n.kind === "part";
    });
    var designs = nodes.filter(function (n) {
      return n.kind === "design";
    });
    var objects = nodes.filter(function (n) {
      return n.kind === "object";
    });
    var nParts = Math.max(parts.length, 1);
    var R = Math.max(200, 70 + nParts * 22);
    var world = Math.max(W, H, R * 2 + 280);
    G.world = world;
    var cx = world / 2;
    var cy = world / 2;

    objects.forEach(function (n) {
      n.x = cx;
      n.y = cy - Math.min(R * 0.48, 160);
    });
    designs.forEach(function (n, i) {
      if (designs.length === 1) {
        n.x = cx;
        n.y = cy;
      } else {
        var a = (i / designs.length) * Math.PI * 2 - Math.PI / 2;
        var rad = 90 + designs.length * 14;
        n.x = cx + Math.cos(a) * rad;
        n.y = cy + Math.sin(a) * rad * 0.55;
      }
    });
    var ring1 = Math.ceil(nParts * 0.55);
    parts.forEach(function (n, i) {
      var onOuter = i >= ring1 && nParts > 10;
      var idx = onOuter ? i - ring1 : i;
      var count = onOuter ? nParts - ring1 : Math.min(ring1, nParts);
      var a = (idx / Math.max(count, 1)) * Math.PI * 2 - Math.PI / 2;
      var rad = onOuter ? R * 1.1 : R * 0.72;
      n.x = cx + Math.cos(a) * rad;
      n.y = cy + Math.sin(a) * rad;
    });
    layoutForce(nodes, edges, world, world, Math.min(100, 50 + nParts * 2), true);
  }

  function layoutForce(nodes, edges, W, H, maxIter, looseBounds) {
    var pos = {};
    var n = nodes.length || 1;
    nodes.forEach(function (nd, i) {
      if (nd.x != null && nd.y != null) {
        pos[nd.id] = { x: nd.x, y: nd.y, vx: 0, vy: 0 };
        return;
      }
      var a = (i / n) * Math.PI * 2 - Math.PI / 2;
      var rad = Math.min(W, H) * 0.28;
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
    var iters = maxIter != null ? maxIter : Math.min(100, 30 + ids.length * 3);
    var margin = looseBounds ? 100 : 70;
    for (var iter = 0; iter < iters; iter++) {
      for (var i = 0; i < ids.length; i++) {
        for (var j = i + 1; j < ids.length; j++) {
          var a = pos[ids[i]],
            b = pos[ids[j]];
          var dx = a.x - b.x,
            dy = a.y - b.y;
          var dist = Math.sqrt(dx * dx + dy * dy) || 1;
          var f = (looseBounds ? 12000 : 4200) / (dist * dist);
          a.vx += (dx / dist) * f;
          a.vy += (dy / dist) * f;
          b.vx -= (dx / dist) * f;
          b.vy -= (dy / dist) * f;
        }
      }
      edges.forEach(function (e) {
        var a = pos[e.from],
          b = pos[e.to];
        if (!a || !b) return;
        var dx = b.x - a.x,
          dy = b.y - a.y;
        var dist = Math.sqrt(dx * dx + dy * dy) || 1;
        var rest = e.kind === "HAS" ? (looseBounds ? 150 : 95) : looseBounds ? 170 : 115;
        var f = (dist - rest) * 0.038;
        a.vx += (dx / dist) * f;
        a.vy += (dy / dist) * f;
        b.vx -= (dx / dist) * f;
        b.vy -= (dy / dist) * f;
      });
      ids.forEach(function (id) {
        var p = pos[id];
        p.vx += (W / 2 - p.x) * (looseBounds ? 0.005 : 0.015);
        p.vy += (H / 2 - p.y) * (looseBounds ? 0.005 : 0.015);
        p.x += p.vx * 0.42;
        p.y += p.vy * 0.42;
        p.vx *= 0.68;
        p.vy *= 0.68;
        p.x = Math.max(margin, Math.min(W - margin, p.x));
        p.y = Math.max(margin, Math.min(H - margin, p.y));
      });
    }
    nodes.forEach(function (nd) {
      var p = pos[nd.id];
      if (p) {
        nd.x = p.x;
        nd.y = p.y;
      }
    });
  }

  /* ---------- camera (viewBox) ---------- */
  function syncViewSize() {
    var host = $("#struct-graph");
    if (!host) return;
    G.viewW = Math.max(host.clientWidth || 720, 400);
    G.viewH = 560;
    G.W = G.viewW;
    G.H = G.viewH;
  }

  function viewBoxStr() {
    var c = G.camera;
    var vw = (G.viewW || G.W || 800) / c.scale;
    var vh = (G.viewH || G.H || 560) / c.scale;
    return c.cx - vw / 2 + " " + (c.cy - vh / 2) + " " + vw + " " + vh;
  }

  function animateCamera(to, ms) {
    ms = reduceMotion() ? 0 : ms != null ? ms : 280;
    cancelCameraAnim();
    if (!ms) {
      G.camera = { cx: to.cx, cy: to.cy, scale: to.scale };
      applyViewBox();
      return;
    }
    var from = { cx: G.camera.cx, cy: G.camera.cy, scale: G.camera.scale };
    var t0 = performance.now();
    function step(now) {
      var t = Math.min(1, (now - t0) / ms);
      var e = 1 - Math.pow(1 - t, 3);
      G.camera.cx = from.cx + (to.cx - from.cx) * e;
      G.camera.cy = from.cy + (to.cy - from.cy) * e;
      G.camera.scale = from.scale + (to.scale - from.scale) * e;
      applyViewBox();
      if (t < 1) G.anim = requestAnimationFrame(step);
      else G.anim = null;
    }
    G.anim = requestAnimationFrame(step);
  }

  function applyViewBox() {
    var svg = $("#struct-graph svg.kg-svg");
    if (svg) svg.setAttribute("viewBox", viewBoxStr());
  }

  function focusCameraOn(nodeId, scale) {
    var n = G.nodes.find(function (x) {
      return x.id === nodeId;
    });
    if (!n) return;
    // Gentle center only — do not zoom so hard the rest of the assembly vanishes
    var sc = scale != null ? scale : 1.0;
    sc = Math.max(0.4, Math.min(1.2, sc));
    animateCamera({ cx: n.x, cy: n.y, scale: sc }, 220);
  }

  function fitAll(pad) {
    syncViewSize();
    pad = pad != null ? pad : G.mode === "universe" ? 1.25 : 1.28;
    if (!G.nodes.length) {
      G.camera = { cx: (G.viewW || G.W) / 2, cy: (G.viewH || G.H) / 2, scale: 1 };
      applyViewBox();
      return;
    }
    var xs = G.nodes.map(function (n) {
      return n.x;
    });
    var ys = G.nodes.map(function (n) {
      return n.y;
    });
    var minX = Math.min.apply(null, xs) - 90,
      maxX = Math.max.apply(null, xs) + 90;
    var minY = Math.min.apply(null, ys) - 70,
      maxY = Math.max.apply(null, ys) + 90;
    var cx = (minX + maxX) / 2,
      cy = (minY + maxY) / 2;
    var spanX = Math.max(maxX - minX, 220);
    var spanY = Math.max(maxY - minY, 220);
    var sx = (G.viewW || G.W) / (spanX * pad);
    var sy = (G.viewH || G.H) / (spanY * pad);
    var scale = Math.min(sx, sy);
    scale = Math.max(0.25, Math.min(G.mode === "universe" ? 1.1 : 2.4, scale));
    animateCamera({ cx: cx, cy: cy, scale: scale }, 300);
  }

  /* ---------- render ---------- */
  function renderGraph() {
    var host = $("#struct-graph");
    if (!host) return;
    host.className = "struct-canvas op-card kg-canvas-host";
    syncViewSize();

    if (!G.nodes.length) {
      host.innerHTML =
        '<div class="struct-empty kg-empty"><p>No structure cards yet.</p>' +
        '<p class="note">Finish a design to seed the graph from host plans.</p></div>';
      return;
    }

    var dist = hopDist(G.focusId);
    // Legend sits in a fixed bar under the SVG (not clipped by overflow)
    var svg =
      '<div class="kg-svg-wrap">' +
      '<svg class="kg-svg" viewBox="' +
      viewBoxStr() +
      '" width="100%" height="100%" role="img" aria-label="Knowledge graph">' +
      "<defs>" +
      '<marker id="kg-arr" markerWidth="7" markerHeight="7" refX="6" refY="3" orient="auto">' +
      '<path d="M0,0 L6,3 L0,6 Z" fill="#6b7a8f"/></marker>' +
      '<pattern id="kg-grid" width="24" height="24" patternUnits="userSpaceOnUse">' +
      '<circle cx="1" cy="1" r="0.8" fill="#ffffff" opacity="0.045"/></pattern>' +
      "</defs>" +
      '<rect class="kg-bg" x="-8000" y="-8000" width="16000" height="16000" fill="' +
      PAL.bg +
      '"/>' +
      '<rect x="-8000" y="-8000" width="16000" height="16000" fill="url(#kg-grid)"/>';

    G.edges.forEach(function (e) {
      var a = G.nodes.find(function (n) {
        return n.id === e.from;
      });
      var b = G.nodes.find(function (n) {
        return n.id === e.to;
      });
      if (!a || !b) return;
      var da = dist[e.from],
        db = dist[e.to];
      var dEdge = Math.min(da, db);
      // Keep more edges visible in dense graphs
      if (G.focusId && G.mode === "cluster" && dEdge > 3) return;
      var isHas = e.kind === "HAS";
      var op = opacityFor(dEdge) * (isHas ? 0.55 : 0.88);
      var midX = (a.x + b.x) / 2,
        midY = (a.y + b.y) / 2;
      var cpx = midX + (b.y - a.y) * 0.08;
      var cpy = midY - (b.x - a.x) * 0.08;
      var path =
        "M" + a.x + "," + a.y + " Q" + cpx + "," + cpy + " " + b.x + "," + b.y;
      var col = isHas ? PAL.has : e.color || PAL.mate;
      var dash = isHas || e.dashes ? ' stroke-dasharray="5 4"' : "";
      svg +=
        '<path class="kg-edge" d="' +
        path +
        '" fill="none" stroke="' +
        esc(col) +
        '" stroke-width="' +
        (isHas ? 1.4 : e.width || 2) +
        '" opacity="' +
        op +
        '"' +
        dash +
        (isHas ? "" : ' marker-end="url(#kg-arr)"') +
        "/>";
      if (e.label && !isHas && (!G.focusId || dEdge <= 1)) {
        svg +=
          '<text class="kg-edge-lab" x="' +
          midX +
          '" y="' +
          (midY - 6) +
          '" fill="' +
          PAL.labelMuted +
          '" opacity="' +
          op +
          '">' +
          esc(String(e.label).slice(0, 16)) +
          "</text>";
      }
    });

    G.nodes.forEach(function (n) {
      var d = dist[n.id];
      var op = opacityFor(d);
      if (G.focusId && G.mode === "cluster" && d > 4) return;
      var r = nodeRadius(n);
      var stroke = kindStroke(n);
      var fill = kindFill(n);
      var focused = n.id === G.focusId;
      var ring = focused ? 3.2 : 2;
      var ringCol = focused ? PAL.focus : stroke;
      var lab = shortLabel(n.label, n.kind === "design" ? 22 : 18);
      var sub = shortLabel(n.sub || "", 22);
      svg +=
        '<g class="kg-node' +
        (focused ? " is-focus" : "") +
        '" data-id="' +
        esc(n.id) +
        '" data-kind="' +
        esc(n.kind) +
        '" opacity="' +
        op +
        '">' +
        // Invisible hit pad (labels + small rings are easy to miss)
        '<circle class="kg-hit" cx="' +
        n.x +
        '" cy="' +
        n.y +
        '" r="' +
        (r + 28) +
        '" fill="transparent" stroke="none"/>' +
        (focused
          ? '<circle class="kg-halo" cx="' +
            n.x +
            '" cy="' +
            n.y +
            '" r="' +
            (r + 12) +
            '" fill="none" stroke="' +
            PAL.focus +
            '" stroke-width="1.5" opacity="0.45"/>'
          : "") +
        '<circle cx="' +
        n.x +
        '" cy="' +
        n.y +
        '" r="' +
        r +
        '" fill="' +
        fill +
        '" stroke="' +
        ringCol +
        '" stroke-width="' +
        ring +
        '"/>' +
        // label OUTSIDE node for readability
        '<text x="' +
        n.x +
        '" y="' +
        (n.y + r + 16) +
        '" text-anchor="middle" class="kg-node-lab" fill="' +
        PAL.label +
        '">' +
        esc(lab) +
        "</text>" +
        (sub
          ? '<text x="' +
            n.x +
            '" y="' +
            (n.y + r + 30) +
            '" text-anchor="middle" class="kg-node-sub" fill="' +
            PAL.labelMuted +
            '">' +
            esc(sub) +
            "</text>"
          : "") +
        "</g>";
    });

    svg += "</svg></div>";
    svg +=
      '<div class="kg-legend kg-edge-legend" role="list">' +
      '<span role="listitem"><i class="kg-dot object" aria-hidden="true"></i>object type</span>' +
      '<span role="listitem"><i class="kg-dot design" aria-hidden="true"></i>design</span>' +
      '<span role="listitem"><i class="kg-dot part" aria-hidden="true"></i>part</span>' +
      '<span role="listitem"><i class="kg-line" aria-hidden="true"></i>mate</span>' +
      "</div>";

    host.innerHTML = svg;
    wireSvgEvents(host);
  }

  function clientToWorld(svg, clientX, clientY) {
    var rect = svg.getBoundingClientRect();
    var px = clientX - rect.left;
    var py = clientY - rect.top;
    var vw = (G.viewW || G.W) / G.camera.scale;
    var vh = (G.viewH || G.H) / G.camera.scale;
    var x0 = G.camera.cx - vw / 2;
    var y0 = G.camera.cy - vh / 2;
    return {
      x: x0 + (px / Math.max(rect.width, 1)) * vw,
      y: y0 + (py / Math.max(rect.height, 1)) * vh,
    };
  }

  function wireSvgEvents(host) {
    var svg = host.querySelector("svg.kg-svg");
    if (!svg) return;
    svg.classList.add("kg-svg-interactive");

    // Hover tips only — selection is on pointerup (click is unreliable with capture)
    host.querySelectorAll(".kg-node").forEach(function (g) {
      g.addEventListener("mouseenter", function () {
        if (!G.panning && !G._didPan) showTip(g, g.getAttribute("data-id"));
      });
      g.addEventListener("mouseleave", hideTip);
    });

    svg.addEventListener("dblclick", function (e) {
      e.preventDefault();
      zoomOut();
    });

    svg.addEventListener(
      "wheel",
      function (e) {
        e.preventDefault();
        cancelCameraAnim();
        hideTip();
        var before = clientToWorld(svg, e.clientX, e.clientY);
        var factor = e.deltaY > 0 ? 0.88 : 1.14;
        var ns = Math.max(0.2, Math.min(4.5, G.camera.scale * factor));
        G.camera.scale = ns;
        var after = clientToWorld(svg, e.clientX, e.clientY);
        G.camera.cx += before.x - after.x;
        G.camera.cy += before.y - after.y;
        applyViewBox();
      },
      { passive: false }
    );

    // Tap node = open. Drag (move > 8px) = pan. Never rely on click.
    svg.addEventListener("pointerdown", function (e) {
      if (e.button !== 0) return;
      cancelCameraAnim();
      G.panning = true;
      G._didPan = false;
      G._panNodeId = null;
      G.panStart = { x: e.clientX, y: e.clientY };
      G.panLast = { x: e.clientX, y: e.clientY };
      var ng = e.target && e.target.closest ? e.target.closest(".kg-node") : null;
      if (ng) G._panNodeId = ng.getAttribute("data-id");
      try {
        svg.setPointerCapture(e.pointerId);
      } catch (err) {}
    });
    svg.addEventListener("pointermove", function (e) {
      if (!G.panning || !G.panLast) return;
      var dx = e.clientX - G.panLast.x;
      var dy = e.clientY - G.panLast.y;
      var adx = Math.abs(e.clientX - (G.panStart ? G.panStart.x : e.clientX));
      var ady = Math.abs(e.clientY - (G.panStart ? G.panStart.y : e.clientY));
      if (!G._didPan && adx + ady > 8) {
        G._didPan = true;
        hideTip();
        svg.classList.add("is-panning");
      }
      if (!G._didPan) return;
      G.panLast = { x: e.clientX, y: e.clientY };
      var rect = svg.getBoundingClientRect();
      var vw = (G.viewW || G.W) / G.camera.scale;
      var vh = (G.viewH || G.H) / G.camera.scale;
      G.camera.cx -= (dx / Math.max(rect.width, 1)) * vw;
      G.camera.cy -= (dy / Math.max(rect.height, 1)) * vh;
      applyViewBox();
    });
    function endPan(e) {
      if (!G.panning) return;
      var wasPan = G._didPan;
      var nodeId = G._panNodeId;
      G.panning = false;
      G.panLast = null;
      G.panStart = null;
      G._panNodeId = null;
      svg.classList.remove("is-panning");
      try {
        if (e && e.pointerId != null) svg.releasePointerCapture(e.pointerId);
      } catch (err) {}
      if (!wasPan && nodeId) {
        hideTip();
        try {
          onNodeClick(nodeId);
        } catch (err2) {
          console.error("[kg] onNodeClick", err2);
          setDetailError(String((err2 && err2.message) || err2));
        }
      }
      G._didPan = false;
    }
    svg.addEventListener("pointerup", endPan);
    svg.addEventListener("pointercancel", endPan);
  }

  function showTip(el, id) {
    hideTip();
    var n = G.nodes.find(function (x) {
      return x.id === id;
    });
    if (!n) return;
    var host = $("#struct-graph");
    if (!host) return;
    var tip = document.createElement("div");
    tip.className = "kg-tip";
    tip.id = "kg-tip";
    var lines = ["<strong>" + esc(n.label) + "</strong>"];
    lines.push('<span class="note">' + esc(n.kind) + (n.sub ? " · " + esc(n.sub) : "") + "</span>");
    if (n.kind === "object") {
      var titles = G.titlesByObject[n.object_key || n.label] || n.titles || [];
      if (titles.length) {
        lines.push("<ul class='kg-tip-list'>");
        titles.slice(0, 5).forEach(function (t) {
          lines.push("<li>" + esc(t) + "</li>");
        });
        lines.push("</ul>");
      }
      lines.push(
        '<span class="note">Family key: <code>' +
          esc(n.object_key || n.label) +
          "</code> — host designs sharing this type</span>"
      );
    }
    tip.innerHTML = lines.join("");
    host.appendChild(tip);
  }
  function hideTip() {
    var t = $("#kg-tip");
    if (t && t.parentNode) t.parentNode.removeChild(t);
  }

  /* ---------- side panel ---------- */
  function setDetail(html) {
    var el = $("#struct-detail");
    if (el) el.innerHTML = html;
  }

  function setDetailError(msg) {
    setDetail(
      '<div class="struct-detail-head"><span class="op-pill warn">note</span>' +
        "<h3>Could not load detail</h3></div>" +
        '<p class="note">' +
        esc(msg) +
        "</p>" +
        '<p class="note">The graph is unchanged — try another node.</p>'
    );
  }

  function renderBreadcrumb() {
    var el = $("#struct-crumb");
    if (!el) return;
    var parts = [{ label: "All objects", act: "home" }];
    if (G.object_key) parts.push({ label: G.object_key, act: "object" });
    if (G.card_id && G.topo && G.topo.title)
      parts.push({ label: String(G.topo.title).slice(0, 28), act: "design" });
    if (G.focusId && G.focusId.indexOf("role:") === 0)
      parts.push({ label: G.focusId.replace("role:", ""), act: "part" });
    el.innerHTML = parts
      .map(function (p, i) {
        if (i === parts.length - 1)
          return '<span class="struct-crumb-cur">' + esc(p.label) + "</span>";
        return (
          '<button type="button" class="struct-crumb-btn" data-act="' +
          p.act +
          '">' +
          esc(p.label) +
          '</button><span class="struct-crumb-sep">›</span>'
        );
      })
      .join("");
    el.querySelectorAll("[data-act]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var a = btn.getAttribute("data-act");
        if (a === "home") loadUniverse();
        else if (a === "object") expandObject(G.object_key, G.object_color, null);
        else if (a === "design") expandObject(G.object_key, G.object_color, G.card_id);
      });
    });
  }

  /* ---------- data load ---------- */
  function loadUniverse() {
    G.mode = "universe";
    G.object_key = "";
    G.card_id = "";
    G.focusId = null;
    G.topo = null;
    G.role_cards = {};
    G.cards = [];
    var host = $("#struct-graph");
    if (host && !host.querySelector("svg.kg-svg"))
      host.innerHTML = '<p class="note op-loading">Loading knowledge graph…</p>';
    fetch("/api/structure/hierarchy?level=0", {
      credentials: "same-origin",
      cache: "no-store",
    })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (d) {
        if (!d || !d.ok) throw new Error((d && d.error) || "load failed");
        G.nodes = (d.nodes || []).map(function (n) {
          return {
            id: n.id || "object:" + n.label,
            kind: "object",
            label: n.label,
            color: PAL.objectStroke,
            sub: (n.n_cards || 0) + " design" + ((n.n_cards || 0) === 1 ? "" : "s"),
            n_cards: n.n_cards,
            n_approved: n.n_approved,
            object_key: n.drill && n.drill.object_key ? n.drill.object_key : n.label,
          };
        });
        G.edges = [];
        var hostU = $("#struct-graph");
        if (hostU) {
          G.W = Math.max(hostU.clientWidth || 720, 520);
          G.H = 560;
        }
        layoutUniverseGrid(G.nodes, G.W, G.H);
        G.camera = { cx: G.W / 2, cy: G.H / 2, scale: 1 };
        renderGraph();
        fitAll();
        renderBreadcrumb();
        // Keep example titles for tooltips / detail
        G.titlesByObject = {};
        (d.nodes || []).forEach(function (n) {
          var k = (n.drill && n.drill.object_key) || n.label;
          G.titlesByObject[k] = n.titles || [];
        });
        setDetail(
          '<div class="struct-detail-head"><span class="op-pill violet">universe</span>' +
            '<h3>Object types</h3>' +
            '<p class="note">Each circle is a <b>family</b> of host-extracted designs that share a coarse type key ' +
            '(e.g. <code>stand</code> = laptop stands, <code>chair</code> = chairs). ' +
            'Not a CAD model — structure memory from GeometryPlans.</p></div>' +
            '<div class="mem-fields"><div><span class="mem-k">types</span><b>' +
            esc(String(G.nodes.length)) +
            '</b></div><div><span class="mem-k">cards</span><b>' +
            esc(String((d.detail && d.detail.n_cards) || "\u2014")) +
            '</b></div></div>' +
            '<p class="note" style="margin-top:12px">Drag empty space to pan · scroll to zoom · Esc / Back to zoom out</p>'
        );
      })
      .catch(function (e) {
        var host = $("#struct-graph");
        if (host)
          host.innerHTML =
            '<div class="struct-empty"><p class="err">Failed to load</p><p class="note">' +
            esc(e.message || e) +
            '</p><button type="button" class="op-btn-ghost" id="struct-retry">Retry</button></div>';
        var rt = $("#struct-retry");
        if (rt) rt.onclick = loadUniverse;
      });
  }

  function expandObject(ok, color, cardId) {
    G.mode = "cluster";
    G.object_key = ok;
    G.object_color = color || G.object_color || "#e8a04a";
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
        G.topo = d;
        G.card_id = cardId || d.card_id || "";
        G.role_cards = d.role_cards || {};
        G.cards = d.cards || [];
        G.object_color = d.object_color || G.object_color;

        var nodes = [];
        var edges = [];
        var objId = "object:" + ok;
        nodes.push({
          id: objId,
          kind: "object",
          label: ok,
          color: PAL.objectStroke,
          sub: "object type",
          object_key: ok,
        });

        (d.cards || []).forEach(function (c) {
          var did = "design:" + c.card_id;
          nodes.push({
            id: did,
            kind: "design",
            label: c.title || c.card_id || "design",
            color: c.human_approved ? PAL.designApproved : PAL.designStroke,
            sub: (c.n_parts || 0) + " parts · " + (c.n_mates || 0) + " mates",
            card_id: c.card_id,
            human_approved: !!c.human_approved,
            n_parts: c.n_parts,
            n_mates: c.n_mates,
          });
          edges.push({
            from: objId,
            to: did,
            kind: "HAS",
            color: PAL.has,
            width: 1.4,
            label: "",
          });
        });

        // Parts for active design only (API already defaults to one design)
        var activeDesign = G.card_id ? "design:" + G.card_id : null;
        (d.nodes || []).forEach(function (p) {
          var pid = p.id || "role:" + p.role;
          nodes.push({
            id: pid,
            kind: "part",
            label: p.label || p.role,
            color: PAL.partStroke,
            sub: "×" + (p.count || 1) + (p.n_primitives ? " · " + p.n_primitives + " prim" : ""),
            role: p.role,
            freeform: p.freeform,
            card_ids: p.card_ids || G.role_cards[p.role] || [],
            primitive_types: p.primitive_types || [],
            n_primitives: p.n_primitives,
          });
          if (activeDesign) {
            edges.push({
              from: activeDesign,
              to: pid,
              kind: "HAS",
              color: PAL.has,
              width: 1.3,
              dashes: true,
              label: "",
            });
          } else if ((d.cards || [])[0]) {
            edges.push({
              from: "design:" + d.cards[0].card_id,
              to: pid,
              kind: "HAS",
              color: PAL.has,
              width: 1.3,
              dashes: true,
              label: "",
            });
          }
        });
        (d.edges || []).forEach(function (e) {
          edges.push({
            from: e.from,
            to: e.to,
            kind: "MATES",
            color: PAL.mate,
            width: e.width || 2,
            dashes: e.dashes,
            label: e.label || e.joint || "",
          });
        });

        G.nodes = nodes;
        G.edges = edges;
        var hostC = $("#struct-graph");
        if (hostC) {
          G.W = Math.max(hostC.clientWidth || 720, 520);
          G.H = 560;
        }
        layoutCluster(G.nodes, G.edges, G.W, G.H);

        // Focus object or active design
        var focus =
          activeDesign &&
          G.nodes.some(function (n) {
            return n.id === activeDesign;
          })
            ? activeDesign
            : objId;
        G.focusId = focus;
        renderGraph();
        fitAll(1.22);
        renderBreadcrumb();
        renderClusterDetail();
      })
      .catch(function (e) {
        // Keep previous graph; only update side panel
        setDetailError(e.message || String(e));
      });
  }

  function renderClusterDetail() {
    var d = G.topo || {};
    var lines = [];
    lines.push('<div class="struct-detail-head">');
    lines.push(
      '<span class="op-pill" style="background:' +
        esc(G.object_color) +
        "22;color:" +
        esc(G.object_color) +
        '">' +
        esc(G.object_key) +
        "</span>"
    );
    lines.push("<h3>" + esc(d.title || G.object_key) + "</h3>");
    lines.push(
      '<p class="note">Family <code>' +
        esc(G.object_key) +
        "</code> — real structure cards from your runs (not a fake mix). " +
        "Click a design to see only that plan’s parts; drag canvas to pan.</p>"
    );
    lines.push("</div>");
    lines.push('<div class="mem-fields">');
    lines.push(
      '<div><span class="mem-k">parts</span><b>' + esc(String(d.n_nodes || 0)) + "</b></div>"
    );
    lines.push(
      '<div><span class="mem-k">mates</span><b>' + esc(String(d.n_edges || 0)) + "</b></div>"
    );
    lines.push(
      '<div><span class="mem-k">designs</span><b>' + esc(String(d.n_cards || 0)) + "</b></div>"
    );
    lines.push("</div>");
    if (G.cards.length) {
      lines.push('<h4 class="struct-subh">Designs in this family</h4><div class="kg-card-list">');
      G.cards.forEach(function (c) {
        var on = G.card_id === c.card_id ? " is-on" : "";
        lines.push(
          '<button type="button" class="kg-card-item' +
            on +
            '" data-card="' +
            esc(c.card_id) +
            '"><strong>' +
            esc(c.title || c.card_id) +
            '</strong><span class="note">' +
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
    if (d.build_outline && d.build_outline.length) {
      lines.push(
        '<h4 class="struct-subh">Build outline</h4><p class="mono note">' +
          esc(d.build_outline.join(" → ")) +
          "</p>"
      );
    }
    setDetail(lines.join(""));
    var side = $("#struct-detail");
    if (side) {
      side.querySelectorAll("[data-card]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          expandObject(G.object_key, G.object_color, btn.getAttribute("data-card"));
        });
      });
    }
  }

  function showPartDetail(node) {
    var role = node.role || node.label;
    var cardIds = node.card_ids || G.role_cards[role] || [];
    var cid =
      (cardIds && cardIds[0]) ||
      G.card_id ||
      (G.cards[0] && G.cards[0].card_id) ||
      "";
    // Prefer approved card that owns role
    if (cardIds.length && G.cards.length) {
      var approved = G.cards.find(function (c) {
        return c.human_approved && cardIds.indexOf(c.card_id) >= 0;
      });
      if (approved) cid = approved.card_id;
      else if (cardIds.indexOf(G.card_id) >= 0) cid = G.card_id;
      else cid = cardIds[0];
    }
    G.card_id = cid || G.card_id;

    setDetail(
      '<div class="struct-detail-head"><span class="op-pill">part</span><h3>' +
        esc(role) +
        '</h3><p class="note">Loading primitives…</p></div>'
    );

    var p = new URLSearchParams();
    p.set("level", "3");
    if (G.object_key) p.set("object_key", G.object_key);
    if (cid) p.set("card_id", cid);
    p.set("role", role);
    fetch("/api/structure/hierarchy?" + p.toString(), {
      credentials: "same-origin",
      cache: "no-store",
    })
      .then(function (r) {
        return r.json();
      })
      .then(function (d) {
        // Always keep graph; only update panel
        var warn = (d.detail && d.detail.warning) || (!d.ok && d.error);
        var html =
          '<div class="struct-detail-head"><span class="op-pill">part</span><h3>' +
          esc(role) +
          "</h3></div>";
        if (warn) html += '<p class="note">' + esc(warn) + "</p>";
        html += '<div class="mem-fields">';
        if (node.n_primitives != null)
          html +=
            '<div><span class="mem-k">primitives</span><b>' +
            esc(String(node.n_primitives)) +
            "</b></div>";
        if (cid)
          html +=
            '<div><span class="mem-k">design</span><b class="mono">' +
            esc(String(cid).slice(0, 16)) +
            "</b></div>";
        html += "</div>";
        var prims = (d.nodes || []).map(function (n) {
          return n.label || n.primitive_type;
        });
        if (prims.length) {
          html += '<h4 class="struct-subh">Primitives</h4><ul class="struct-mates">';
          prims.forEach(function (x) {
            html += "<li><code>" + esc(x) + "</code></li>";
          });
          html += "</ul>";
        } else if (node.primitive_types && node.primitive_types.length) {
          html += '<h4 class="struct-subh">Primitives</h4><ul class="struct-mates">';
          node.primitive_types.forEach(function (x) {
            html += "<li><code>" + esc(x) + "</code></li>";
          });
          html += "</ul>";
        }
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
        setDetail(html);
      })
      .catch(function (e) {
        setDetailError(e.message || String(e));
      });
  }

  function onNodeClick(id) {
    var n = G.nodes.find(function (x) {
      return x.id === id;
    });
    if (!n) return;
    hideTip();

    if (n.kind === "object") {
      expandObject(n.object_key || n.label, n.color, null);
      return;
    }
    if (n.kind === "design") {
      expandObject(G.object_key, G.object_color, n.card_id);
      return;
    }
    if (n.kind === "part") {
      // Soft focus only — no re-layout, gentle pan, keep assembly on screen
      G.focusId = id;
      renderGraph();
      focusCameraOn(id, Math.min(1.12, Math.max(0.85, G.camera.scale)));
      showPartDetail(n);
      renderBreadcrumb();
      return;
    }
  }

  function zoomOut() {
    if (G.mode === "cluster" && G.focusId && G.focusId.indexOf("role:") === 0) {
      // up to design
      var did = G.card_id ? "design:" + G.card_id : null;
      if (did) {
        G.focusId = did;
        renderGraph();
        focusCameraOn(did, 1.25);
        renderClusterDetail();
        renderBreadcrumb();
        return;
      }
    }
    if (G.mode === "cluster") {
      loadUniverse();
      return;
    }
    fitAll();
  }

  function boot() {
    if (!$("#struct-graph")) return;
    var back = $("#struct-back");
    if (back) back.addEventListener("click", zoomOut);
    var all = $("#struct-all");
    if (all) all.addEventListener("click", loadUniverse);
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && $("#struct-graph")) zoomOut();
    });
    // measure after layout
    G.W = Math.max(($("#struct-graph") && $("#struct-graph").clientWidth) || 720, 520);
    G.H = 560;
    loadUniverse();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
