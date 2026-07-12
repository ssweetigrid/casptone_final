/**
 * ForgeCAD console — authenticated app-shell behaviour.
 * Live Runs list (Active pinned + Past-runs dropdown), search, active highlight,
 * and a file-preview modal (Copy + Download — never auto-downloads on a stray click).
 */
(function () {
  "use strict";
  function $(s, r) { return (r || document).querySelector(s); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }

  function badge(run) {
    var s = (run.status || run.state || run.outcome || "").toString().toLowerCase();
    var v = (run.final_verdict || run.verdict || "").toString().toUpperCase();
    var tier = (run.trust_tier || "").toString().toLowerCase();
    if (s === "running" || s === "queued" || s === "active" || s === "in_progress")
      return { cls: "run", label: "Running" };
    if (v === "FAIL" || s === "failed" || s === "error")
      return { cls: "fail", label: "Geometry FAIL" };
    if (s === "approved" || tier === "approved" || run.approved)
      return { cls: "pass", label: "PASS" };
    if (tier === "needs_review" || s === "needs_review")
      return { cls: "warn", label: "Needs review" };
    if (v === "PASS" || s === "accepted" || s === "done" || s === "completed")
      return { cls: "ok", label: "Geometry OK" };
    return { cls: "warn", label: s ? (s[0].toUpperCase() + s.slice(1)) : "Pending" };
  }

  function currentRunId() {
    var m = /[?&]run=([^&]+)/.exec(location.search);
    return m ? decodeURIComponent(m[1]) : "";
  }

  var state = { runs: [], filter: "", pastOpen: false };

  function row(x, cur) {
    var r = x.r, b = x.b;
    var id = r.run_id || r.id || "";
    var title = r.title || r.prompt || id || "design";
    var when = (r.started_at || r.created_at || "").toString().slice(0, 16).replace("T", " ");
    var on = id && id === cur ? " is-current" : "";
    return '<a class="cns-run' + on + '" href="/run?run=' + encodeURIComponent(id) + '" title="' + esc(title) + '">' +
      '<span class="cns-run-dot ' + b.cls + '"></span>' +
      '<span class="cns-run-body"><span class="cns-run-title">' + esc(title) + '</span>' +
      '<span class="cns-run-meta"><span class="cns-run-badge ' + b.cls + '">' + esc(b.label) + '</span>' +
      (when ? '<span class="cns-run-when">' + esc(when) + '</span>' : "") + '</span></span></a>';
  }

  function render() {
    var host = $("#console-runs");
    if (!host) return;
    var cur = currentRunId();
    var f = state.filter.toLowerCase();
    var runs = state.runs.filter(function (r) {
      if (!f) return true;
      var t = ((r.title || "") + " " + (r.prompt || "") + " " + (r.run_id || r.id || "")).toLowerCase();
      return t.indexOf(f) >= 0;
    });
    var countEl = $("#cns-runs-count");
    if (countEl) countEl.textContent = state.runs.length ? String(state.runs.length) : "";
    if (!runs.length) {
      host.innerHTML = '<p class="cns-runs-empty">' +
        (state.runs.length ? "No matches." : "No runs yet — start a New design.") + "</p>";
      return;
    }
    var active = [], past = [];
    runs.forEach(function (r) {
      var b = badge(r);
      (b.label === "Running" ? active : past).push({ r: r, b: b });
    });
    var html = "";
    // Active always visible while a run is live
    if (active.length) {
      html += '<div class="cns-runs-group cns-runs-active">Active</div>';
      html += active.map(function (x) { return row(x, cur); }).join("");
    }
    // Past runs collapsed under a dropdown (or auto-open when searching / viewing a past run)
    if (past.length) {
      var openAttr = (state.pastOpen || f || past.some(function (x) {
        return (x.r.run_id || x.r.id) === cur;
      })) ? " open" : "";
      html += '<details class="cns-past" id="cns-past"' + openAttr + '>' +
        '<summary>Past runs <span class="cns-past-count">' + past.length + '</span></summary>' +
        '<div class="cns-past-list">' + past.slice(0, 60).map(function (x) { return row(x, cur); }).join("") + '</div>' +
        '</details>';
    }
    host.innerHTML = html;
    var det = $("#cns-past");
    if (det) det.addEventListener("toggle", function () { state.pastOpen = det.open; });
  }

  function poll() {
    fetch("/api/runs", { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var runs;
        if (Array.isArray(data)) runs = data;
        else if (data && (data.active || data.recent)) runs = (data.active || []).concat(data.recent || []);
        else if (data && data.runs) runs = data.runs;
        else runs = [];
        var seen = {}, out = [];
        runs.forEach(function (r) {
          var id = r.run_id || r.id;
          if (id && seen[id]) return;
          if (id) seen[id] = 1;
          out.push(r);
        });
        state.runs = out;
        render();
      })
      .catch(function () {});
  }

  function bindSearch() {
    var input = $("#cns-search");
    if (!input) return;
    input.addEventListener("input", function () { state.filter = input.value || ""; render(); });
    document.addEventListener("keydown", function (e) {
      if ((e.metaKey || e.ctrlKey) && (e.key === "k" || e.key === "K")) {
        e.preventDefault(); input.focus(); input.select();
      }
      if (e.key === "Escape" && document.activeElement === input) {
        input.value = ""; state.filter = ""; render(); input.blur();
      }
    });
  }

  /* ---------- file preview modal (Copy + Download; no bluff downloads) ---------- */
  function ensureModal() {
    var m = $("#cns-modal");
    if (m) return m;
    m = document.createElement("div");
    m.id = "cns-modal";
    m.className = "cns-modal";
    m.hidden = true;
    m.innerHTML =
      '<div class="cns-modal-backdrop" data-close></div>' +
      '<div class="cns-modal-card" role="dialog" aria-modal="true">' +
        '<div class="cns-modal-head"><span class="cns-modal-name" id="cns-modal-name"></span>' +
        '<div class="cns-modal-actions">' +
          '<button type="button" class="cns-modal-btn" id="cns-modal-copy">Copy</button>' +
          '<button type="button" class="cns-modal-btn primary" id="cns-modal-dl">Download</button>' +
          '<button type="button" class="cns-modal-btn ghost" data-close aria-label="Close">✕</button>' +
        '</div></div>' +
        '<pre class="cns-modal-body" id="cns-modal-body">loading…</pre>' +
      '</div>';
    document.body.appendChild(m);
    m.addEventListener("click", function (e) {
      if (e.target.hasAttribute("data-close")) closeModal();
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !m.hidden) closeModal();
    });
    return m;
  }
  function closeModal() { var m = $("#cns-modal"); if (m) m.hidden = true; }
  function openFile(url, name) {
    var m = ensureModal();
    m.hidden = false;
    var body = $("#cns-modal-body"), nameEl = $("#cns-modal-name");
    nameEl.textContent = name || "file";
    body.textContent = "loading…";
    var copyBtn = $("#cns-modal-copy"), dlBtn = $("#cns-modal-dl");
    copyBtn.textContent = "Copy";
    fetch(url, { credentials: "same-origin" })
      .then(function (r) { return r.text(); })
      .then(function (t) {
        body.textContent = t;
        copyBtn.onclick = function () {
          (navigator.clipboard ? navigator.clipboard.writeText(t) : Promise.reject())
            .then(function () { copyBtn.textContent = "Copied"; setTimeout(function () { copyBtn.textContent = "Copy"; }, 1400); })
            .catch(function () {
              var r = document.createRange(); r.selectNode(body);
              var sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(r);
            });
        };
        dlBtn.onclick = function () {
          var blob = new Blob([t], { type: "text/plain" });
          var a = document.createElement("a");
          a.href = URL.createObjectURL(blob);
          a.download = name || "file.txt";
          document.body.appendChild(a); a.click(); a.remove();
          setTimeout(function () { URL.revokeObjectURL(a.href); }, 2000);
        };
      })
      .catch(function () { body.textContent = "// unavailable"; });
  }
  function bindFileViewers() {
    document.addEventListener("click", function (e) {
      var t = e.target.closest ? e.target.closest("[data-file-url]") : null;
      if (!t) return;
      e.preventDefault();
      openFile(t.getAttribute("data-file-url"), t.getAttribute("data-file-name") || "file");
    });
  }

  function boot() {
    if (!$(".cns-shell")) return;
    bindSearch();
    bindFileViewers();
    poll();
    setInterval(poll, 4000);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
