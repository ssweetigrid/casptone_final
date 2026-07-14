/**
 * TrueSolids console — operator shell behaviour.
 * Search palette, active-concurrency chip, file-preview modal.
 * Sidebar is navigation-only (no long runs list).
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

  var state = { runs: [], filter: "", cap: 6 };

  function normalizeRuns(data) {
    var runs;
    if (Array.isArray(data)) runs = data;
    else if (data && (data.active || data.recent)) runs = (data.active || []).concat(data.recent || []);
    else if (data && data.runs) runs = data.runs;
    else runs = [];
    if (data && data.max_concurrent) state.cap = data.max_concurrent;
    var seen = {}, out = [];
    runs.forEach(function (r) {
      var id = r.run_id || r.id;
      if (id && seen[id]) return;
      if (id) seen[id] = 1;
      out.push(r);
    });
    return out;
  }

  function activeCount(runs) {
    return runs.filter(function (r) {
      var s = (r.status || "").toString().toLowerCase();
      return s === "running" || s === "queued" || s === "active" || s === "in_progress";
    }).length;
  }

  function updateActiveChip() {
    var chip = $("#cns-active-chip");
    if (!chip) return;
    var n = activeCount(state.runs);
    var cap = state.cap || 6;
    chip.innerHTML = '<span class="cns-active-dot"></span> ' + n + " / " + cap + " active";
    chip.classList.toggle("is-busy", n > 0);
  }

  function renderSearchMenu() {
    var menu = $("#cns-search-menu");
    if (!menu) return;
    var f = (state.filter || "").toLowerCase();
    if (!f) {
      menu.hidden = true;
      menu.innerHTML = "";
      return;
    }
    var hits = state.runs.filter(function (r) {
      var t = ((r.title || "") + " " + (r.prompt || "") + " " + (r.run_id || r.id || "")).toLowerCase();
      return t.indexOf(f) >= 0;
    }).slice(0, 12);
    if (!hits.length) {
      menu.hidden = false;
      menu.innerHTML = '<div class="cns-search-empty">No matching runs</div>';
      return;
    }
    menu.hidden = false;
    menu.innerHTML = hits.map(function (r) {
      var id = r.run_id || r.id || "";
      var title = r.title || r.prompt || id || "design";
      var b = badge(r);
      return '<a class="cns-search-item" href="/run?run=' + encodeURIComponent(id) + '">' +
        '<span class="cns-run-dot ' + b.cls + '"></span>' +
        '<span class="cns-search-t">' + esc(title) + "</span>" +
        '<span class="cns-run-badge ' + b.cls + '">' + esc(b.label) + "</span></a>";
    }).join("");
  }

  function poll() {
    fetch("/api/runs", { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        state.runs = normalizeRuns(data);
        // Some payloads nest max on health — try /api/health once if missing
        updateActiveChip();
        renderSearchMenu();
      })
      .catch(function () {});
  }

  function bindSearch() {
    var input = $("#cns-search");
    if (!input) return;
    input.addEventListener("input", function () {
      state.filter = input.value || "";
      renderSearchMenu();
    });
    input.addEventListener("focus", function () {
      if (state.filter) renderSearchMenu();
    });
    document.addEventListener("click", function (e) {
      var menu = $("#cns-search-menu");
      if (!menu) return;
      if (!e.target.closest || !e.target.closest(".cns-search")) {
        menu.hidden = true;
      }
    });
    document.addEventListener("keydown", function (e) {
      if ((e.metaKey || e.ctrlKey) && (e.key === "k" || e.key === "K")) {
        e.preventDefault();
        input.focus();
        input.select();
      }
      if (e.key === "Escape" && document.activeElement === input) {
        input.value = "";
        state.filter = "";
        renderSearchMenu();
        input.blur();
      }
    });
  }

  /* ---------- file preview modal ---------- */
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

  /* ---------- Skills knowledge base (list + viewer + add coming soon) ---------- */
  function showModal(el) {
    if (!el) return;
    el.hidden = false;
    document.body.style.overflow = "hidden";
  }
  function hideAllSkillModals() {
    document.querySelectorAll(".skills-modal").forEach(function (m) {
      m.hidden = true;
    });
    document.body.style.overflow = "";
  }
  function escHtml(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }
  /** Lightweight markdown → HTML (mirrors server for client navigations). */
  function simpleMdToHtml(text) {
    if (!text) return "<p class='note'>Empty skill.</p>";
    var lines = String(text).replace(/\r\n/g, "\n").split("\n");
    var out = [], i = 0, inCode = false, codeBuf = [], inUl = false, inTable = false, tableRows = [];
    function inlineMd(s) {
      s = escHtml(s);
      s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
      s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
      s = s.replace(/(?<!\*)\*([^*]+)\*(?!\*)/g, "<em>$1</em>");
      return s;
    }
    function flushUl() {
      if (inUl) { out.push("</ul>"); inUl = false; }
    }
    function flushTable() {
      if (!inTable) return;
      out.push('<div class="skill-md-tablewrap"><table class="skill-md-table">');
      tableRows.forEach(function (row, ri) {
        if (ri === 1 && row.every(function (c) { return /^:?-+:?$/.test(String(c).trim()); })) return;
        var tag = ri === 0 ? "th" : "td";
        out.push("<tr>" + row.map(function (c) {
          return "<" + tag + ">" + inlineMd(String(c).trim()) + "</" + tag + ">";
        }).join("") + "</tr>");
      });
      out.push("</table></div>");
      inTable = false;
      tableRows = [];
    }
    while (i < lines.length) {
      var line = lines[i];
      if (/^\s*```/.test(line)) {
        flushUl(); flushTable();
        if (!inCode) { inCode = true; codeBuf = []; }
        else {
          out.push("<pre class='skill-md-code'><code>" + escHtml(codeBuf.join("\n")) + "</code></pre>");
          inCode = false; codeBuf = [];
        }
        i++; continue;
      }
      if (inCode) { codeBuf.push(line); i++; continue; }
      if (/^\s*\|.*\|\s*$/.test(line)) {
        flushUl();
        var cells = line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|");
        if (!inTable) { inTable = true; tableRows = []; }
        tableRows.push(cells);
        i++; continue;
      } else flushTable();
      var hm = /^(#{1,3})\s+(.*)$/.exec(line);
      if (hm) {
        flushUl();
        var lv = hm[1].length;
        out.push("<h" + lv + " class='skill-md-h'>" + inlineMd(hm[2]) + "</h" + lv + ">");
        i++; continue;
      }
      if (/^[-*]\s+/.test(line.trim())) {
        if (!inUl) { out.push("<ul class='skill-md-ul'>"); inUl = true; }
        out.push("<li>" + inlineMd(line.trim().replace(/^[-*]\s+/, "")) + "</li>");
        i++; continue;
      }
      flushUl();
      if (!line.trim()) { i++; continue; }
      out.push("<p class='skill-md-p'>" + inlineMd(line.trim()) + "</p>");
      i++;
    }
    flushUl(); flushTable();
    if (inCode && codeBuf.length) {
      out.push("<pre class='skill-md-code'><code>" + escHtml(codeBuf.join("\n")) + "</code></pre>");
    }
    return out.join("\n");
  }
  function selectSkill(id) {
    if (!id) return;
    var root = $("#skills-root");
    var body = $("#skill-kb-body");
    var crumb = $("#skill-kb-crumb");
    var foot = $("#skill-kb-foot");
    if (!body) return;
    document.querySelectorAll(".skill-kb-item").forEach(function (el) {
      el.classList.toggle("is-active", el.getAttribute("data-skill-id") === id);
    });
    if (root) root.setAttribute("data-selected", id);
    body.innerHTML = "<p class='note'>Loading…</p>";
    if (crumb) crumb.innerHTML = "KB&nbsp;/&nbsp;" + escHtml(id + ".md");
    if (foot) foot.textContent = "";
    try {
      history.replaceState(null, "", "/skills?id=" + encodeURIComponent(id));
    } catch (e) { /* ignore */ }
    fetch("/api/skills/" + encodeURIComponent(id), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var s = (data && data.skill) || {};
        if (!data || !data.ok) {
          body.innerHTML = "<p class='note'>" + escHtml((data && data.error) || "unavailable") + "</p>";
          return;
        }
        if (crumb) crumb.innerHTML = "KB&nbsp;/&nbsp;" + escHtml(s.filename || (id + ".md"));
        if (foot) {
          var src = s.kind === "generated" ? "live catalog" : "Markdown";
          var bits = [];
          if (s.n_primitives != null) bits.push(s.n_primitives + " primitives");
          if (s.lines != null) bits.push(s.lines + " lines");
          if (s.words != null) bits.push(s.words + " words");
          bits.push(src);
          foot.textContent = bits.join(" · ");
        }
        body.innerHTML = simpleMdToHtml(s.body || "");
      })
      .catch(function () {
        body.innerHTML = "<p class='note'>Unavailable</p>";
      });
  }
  function bindSkillsPage() {
    if (!$("#skills-root")) return;
    document.addEventListener("click", function (e) {
      var item = e.target.closest ? e.target.closest(".skill-kb-item[data-skill-id]") : null;
      if (item) {
        e.preventDefault();
        selectSkill(item.getAttribute("data-skill-id"));
        return;
      }
      if (e.target.closest && e.target.closest("#skill-add-btn")) {
        e.preventDefault();
        showModal($("#skill-add-modal"));
        return;
      }
      if (e.target.closest && e.target.closest("[data-skill-modal-close]")) {
        e.preventDefault();
        hideAllSkillModals();
      }
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") hideAllSkillModals();
    });
  }

  function renderPrimDetail(item) {
    var host = $("#prim-detail");
    if (!host) return;
    if (!item) {
      host.innerHTML = "<p class='note'>Select a primitive from the library.</p>";
      return;
    }
    var name = escHtml(item.name || "");
    var desc = escHtml(item.description || "");
    var sec = escHtml(item.section || "");
    var kind = escHtml(item.kind || "primitive");
    var params = item.parameters || [];
    var paramHtml;
    if (params.length) {
      paramHtml =
        "<table class='prim-param-table prim-param-table-lg'><tr>" +
        "<th>parameter</th><th>type</th><th>default</th><th>description</th></tr>" +
        params
          .map(function (p) {
            return (
              "<tr><td><code>" +
              escHtml(p.name) +
              "</code></td><td>" +
              escHtml(p.type) +
              "</td><td class='mono'>" +
              escHtml(p.default) +
              "</td><td>" +
              escHtml(p.description) +
              "</td></tr>"
            );
          })
          .join("") +
        "</table>";
    } else {
      paramHtml = "<p class='note'>No parameters.</p>";
    }
    var tmpl = item.template || "";
    var tmplHtml = tmpl
      ? "<div class='prim-code-head'><span>CadQuery template</span>" +
        "<button type='button' class='btn prim-copy-btn' data-prim-copy='1'>Copy</button></div>" +
        "<pre class='prim-code' id='prim-template-code'>" +
        escHtml(tmpl) +
        "</pre>"
      : "<p class='note'>No template on file for this entry.</p>";
    var ver = item.verification || [];
    var verHtml = ver.length
      ? "<div class='prim-ver-row'>" +
        ver.map(function (v) {
          return "<span class='prim-ver-chip'>" + escHtml(v) + "</span>";
        }).join("") +
        "</div>"
      : "<p class='note'>No dedicated probes listed" +
        (kind === "modifier" ? " · modifier verb" : "") +
        ".</p>";
    host.innerHTML =
      '<div class="prim-detail-inner" data-prim-name="' +
      name +
      '">' +
      '<div class="prim-detail-kicker mono">' +
      sec +
      " · " +
      kind +
      "</div>" +
      '<h1 class="prim-detail-title"><code>' +
      name +
      "</code></h1>" +
      '<p class="prim-detail-desc">' +
      desc +
      "</p>" +
      '<h2 class="prim-detail-h">Parameters</h2>' +
      paramHtml +
      '<h2 class="prim-detail-h">CadQuery</h2>' +
      tmplHtml +
      '<h2 class="prim-detail-h">Verification</h2>' +
      verHtml +
      "</div>";
  }

  function selectPrimitive(name) {
    if (!name) return;
    var root = $("#primitives-root");
    if (root) root.setAttribute("data-selected", name);
    document.querySelectorAll(".prim-rail-item").forEach(function (el) {
      el.classList.toggle("is-active", el.getAttribute("data-prim-name") === name);
    });
    try {
      history.replaceState(null, "", "/primitives?name=" + encodeURIComponent(name));
    } catch (e) { /* ignore */ }
    var host = $("#prim-detail");
    if (host) host.innerHTML = "<p class='note'>Loading…</p>";
    fetch("/api/primitives/" + encodeURIComponent(name), { cache: "no-store" })
      .then(function (r) {
        return r.json();
      })
      .then(function (data) {
        if (!data || !data.ok) {
          if (host)
            host.innerHTML =
              "<p class='note'>" + escHtml((data && data.error) || "unavailable") + "</p>";
          return;
        }
        renderPrimDetail(data.item);
      })
      .catch(function () {
        if (host) host.innerHTML = "<p class='note'>Unavailable</p>";
      });
  }

  function bindPrimitivesPage() {
    if (!$("#primitives-root")) return;
    var search = $("#prim-search");
    if (search) {
      search.addEventListener("input", function () {
        var q = (search.value || "").toLowerCase().trim();
        document.querySelectorAll(".prim-rail-item").forEach(function (el) {
          var nm = (el.getAttribute("data-prim-name") || "").toLowerCase();
          el.style.display = !q || nm.indexOf(q) >= 0 ? "" : "none";
        });
      });
    }
    document.addEventListener("click", function (e) {
      var item = e.target.closest ? e.target.closest(".prim-rail-item[data-prim-name]") : null;
      if (item) {
        e.preventDefault();
        selectPrimitive(item.getAttribute("data-prim-name"));
        return;
      }
      var copy = e.target.closest ? e.target.closest("[data-prim-copy]") : null;
      if (copy) {
        e.preventDefault();
        var code = $("#prim-template-code");
        var text = code ? code.textContent || "" : "";
        if (!text) return;
        (navigator.clipboard
          ? navigator.clipboard.writeText(text)
          : Promise.reject()
        )
          .then(function () {
            copy.textContent = "Copied";
            setTimeout(function () {
              copy.textContent = "Copy";
            }, 1200);
          })
          .catch(function () {
            /* ignore */
          });
        return;
      }
      var add = e.target.closest ? e.target.closest("[data-prim-add]") : null;
      if (add) {
        e.preventDefault();
        var sec = add.getAttribute("data-prim-add") || "section";
        var msg = $("#prim-add-msg");
        if (msg) {
          msg.textContent =
            "Add primitives to “" + sec + "” — feature coming soon. " +
            "New shapes will use the same host build path.";
        }
        showModal($("#prim-add-modal"));
        return;
      }
      if (e.target.closest && e.target.closest("[data-prim-modal-close]")) {
        e.preventDefault();
        hideAllSkillModals();
      }
    });
  }

  function boot() {
    if (!$(".cns-shell")) return;
    var capEl = $("#cns-active-chip");
    if (capEl && capEl.getAttribute("data-cap")) {
      state.cap = parseInt(capEl.getAttribute("data-cap"), 10) || 6;
    }
    bindSearch();
    bindFileViewers();
    bindSkillsPage();
    bindPrimitivesPage();
    poll();
    setInterval(poll, 4000);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
