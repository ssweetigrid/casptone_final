/**
 * ForgeCAD operator charts — lightweight canvas bars (no framework).
 * Expects elements: canvas[data-chart] with data-series JSON on a parent
 * #dash-charts or window.__FORGECAD_DASH_SERIES__.
 */
(function () {
  "use strict";

  function series() {
    if (window.__FORGECAD_DASH_SERIES__ && Array.isArray(window.__FORGECAD_DASH_SERIES__))
      return window.__FORGECAD_DASH_SERIES__;
    var el = document.getElementById("dash-series-data");
    if (!el) return [];
    try { return JSON.parse(el.textContent || "[]"); } catch (e) { return []; }
  }

  function pick(rows, key) {
    return rows.map(function (r) {
      var v = r[key];
      if (v == null || v === "") return 0;
      var n = Number(v);
      return isFinite(n) ? n : 0;
    });
  }

  function drawBar(canvas, values, color) {
    if (!canvas) return;
    var dpr = window.devicePixelRatio || 1;
    var w = canvas.clientWidth || 280;
    var h = canvas.clientHeight || 96;
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
    var ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    if (!values.length || values.every(function (v) { return !v; })) {
      ctx.fillStyle = "rgba(232,160,74,0.45)";
      ctx.font = "600 12px system-ui,sans-serif";
      ctx.fillText("No data yet", 12, h / 2 + 4);
      return;
    }

    var max = Math.max.apply(null, values.concat([0.0001]));
    var n = values.length;
    var gap = 3;
    var barW = Math.max(3, (w - gap * (n + 1)) / n);
    var padT = 10, padB = 6;
    var usable = h - padT - padB;

    // subtle grid
    ctx.strokeStyle = "rgba(232,160,74,0.1)";
    ctx.lineWidth = 1;
    for (var g = 0; g < 3; g++) {
      var gy = padT + (usable * g) / 2;
      ctx.beginPath();
      ctx.moveTo(0, gy);
      ctx.lineTo(w, gy);
      ctx.stroke();
    }

    for (var i = 0; i < n; i++) {
      var v = values[i];
      var bh = Math.max(2, (v / max) * usable);
      var x = gap + i * (barW + gap);
      var y = h - padB - bh;
      var grad = ctx.createLinearGradient(0, y, 0, y + bh);
      grad.addColorStop(0, color || "rgba(232,160,74,0.95)");
      grad.addColorStop(1, color || "rgba(180,120,50,0.45)");
      ctx.fillStyle = grad;
      // rounded top
      var r = Math.min(4, barW / 2);
      ctx.beginPath();
      ctx.moveTo(x, y + bh);
      ctx.lineTo(x, y + r);
      ctx.quadraticCurveTo(x, y, x + r, y);
      ctx.lineTo(x + barW - r, y);
      ctx.quadraticCurveTo(x + barW, y, x + barW, y + r);
      ctx.lineTo(x + barW, y + bh);
      ctx.closePath();
      ctx.fill();
    }
  }

  function paint() {
    var rows = series();
    var host = document.getElementById("dash-charts");
    if (!host) return;
    drawBar(
      document.getElementById("chart-duration"),
      pick(rows, "duration_s"),
      "rgba(46,230,197,0.95)"
    );
    drawBar(
      document.getElementById("chart-tokens"),
      pick(rows, "tokens"),
      "rgba(232,160,74,0.95)"
    );
    drawBar(
      document.getElementById("chart-cost"),
      pick(rows, "est_cost"),
      "rgba(52,211,153,0.9)"
    );
  }

  function boot() {
    if (!document.getElementById("dash-charts")) return;
    paint();
    window.addEventListener("resize", function () {
      clearTimeout(window.__fcChartT);
      window.__fcChartT = setTimeout(paint, 120);
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
