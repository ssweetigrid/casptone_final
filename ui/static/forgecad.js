/**
 * ForgeCAD UI client — live status poll (no full page reload), gallery lightbox,
 * persistent <details> open state.
 */
(function () {
  "use strict";

  /* ---------- details persistence ---------- */
  function storageKey(id) {
    return "fc_details_" + (id || location.pathname);
  }

  function persistDetails(scope) {
    var root = scope || document;
    var open = [];
    root.querySelectorAll("details[data-persist]").forEach(function (d) {
      if (d.open && d.dataset.persist) open.push(d.dataset.persist);
    });
    try {
      sessionStorage.setItem(storageKey(scope && scope.id), JSON.stringify(open));
    } catch (e) {}
  }

  function restoreDetails(scope) {
    var root = scope || document;
    var raw;
    try {
      raw = sessionStorage.getItem(storageKey(scope && scope.id));
    } catch (e) {
      return;
    }
    if (!raw) return;
    var open = [];
    try {
      open = JSON.parse(raw) || [];
    } catch (e) {
      return;
    }
    var set = {};
    open.forEach(function (k) {
      set[k] = true;
    });
    root.querySelectorAll("details[data-persist]").forEach(function (d) {
      if (d.dataset.persist && set[d.dataset.persist]) d.open = true;
    });
  }

  function wireDetails(scope) {
    var root = scope || document;
    root.querySelectorAll("details[data-persist]").forEach(function (d) {
      if (d.dataset.wired) return;
      d.dataset.wired = "1";
      d.addEventListener("toggle", function () {
        persistDetails(root);
      });
    });
    restoreDetails(root);
  }

  /* ---------- lightbox gallery ---------- */
  var lb = {
    el: null,
    imgs: [],
    idx: 0,
  };

  function ensureLightbox() {
    if (lb.el) return lb.el;
    var el = document.createElement("div");
    el.className = "lightbox";
    el.id = "fc-lightbox";
    el.innerHTML =
      '<button type="button" class="lightbox-close" aria-label="Close">&times;</button>' +
      '<button type="button" class="lightbox-nav prev" aria-label="Previous">&#8249;</button>' +
      '<img alt="">' +
      '<button type="button" class="lightbox-nav next" aria-label="Next">&#8250;</button>' +
      '<div class="lightbox-cap"></div>';
    document.body.appendChild(el);
    el.querySelector(".lightbox-close").onclick = closeLb;
    el.querySelector(".prev").onclick = function () {
      showLb(lb.idx - 1);
    };
    el.querySelector(".next").onclick = function () {
      showLb(lb.idx + 1);
    };
    el.addEventListener("click", function (e) {
      if (e.target === el) closeLb();
    });
    document.addEventListener("keydown", function (e) {
      if (!el.classList.contains("open")) return;
      if (e.key === "Escape") closeLb();
      if (e.key === "ArrowLeft") showLb(lb.idx - 1);
      if (e.key === "ArrowRight") showLb(lb.idx + 1);
    });
    lb.el = el;
    return el;
  }

  function showLb(i) {
    if (!lb.imgs.length) return;
    lb.idx = (i + lb.imgs.length) % lb.imgs.length;
    var item = lb.imgs[lb.idx];
    var el = ensureLightbox();
    el.querySelector("img").src = item.src;
    el.querySelector(".lightbox-cap").textContent =
      (item.caption || item.name || "") + "  ·  " + (lb.idx + 1) + " / " + lb.imgs.length;
    el.classList.add("open");
  }

  function closeLb() {
    if (lb.el) lb.el.classList.remove("open");
  }

  function collectGallery(root) {
    root = root || document;
    var nodes = root.querySelectorAll("[data-gallery] img, .gallery-grid img, .imgs img");
    lb.imgs = [];
    nodes.forEach(function (img, i) {
      var src = img.currentSrc || img.src;
      var cap = img.alt || img.dataset.name || "";
      lb.imgs.push({ src: src, caption: cap, name: cap });
      img.style.cursor = "zoom-in";
      img.onclick = function () {
        showLb(i);
      };
    });
  }

  /* ---------- expand / collapse all ---------- */
  function expandAll(sel, open) {
    document.querySelectorAll(sel || "details[data-persist]").forEach(function (d) {
      d.open = !!open;
    });
    persistDetails();
  }

  /* ---------- live status poll ---------- */
  function esc(s) {
    var d = document.createElement("div");
    d.textContent = s == null ? "" : String(s);
    return d.innerHTML;
  }

  function renderStatus(data) {
    var root = document.getElementById("live-root");
    if (!root) return;

    var label = document.getElementById("live-status-label");
    if (label) {
      var st = data.status || "?";
      // quiet = still running (long LLM); never treat as terminal
      if (st === "quiet") st = "quiet (designing)";
      label.textContent = st;
      label.className =
        "badge " +
        (data.status === "running" || data.status === "quiet" || data.status === "queued"
          ? "live"
          : data.status === "done"
            ? "on"
            : data.status === "failed"
              ? "off"
              : "off");
    }
    var phaseEl = document.getElementById("live-phase");
    if (phaseEl) {
      var bits = [];
      if (data.phase) bits.push("phase: " + data.phase);
      if (data.last_tool) bits.push("tool: " + data.last_tool);
      if (data.artifact_age_s != null && data.artifact_age_s > 30)
        bits.push("quiet " + Math.round(data.artifact_age_s) + "s");
      phaseEl.textContent = bits.join(" · ");
    }

    var modeEl = document.getElementById("live-mode");
    if (modeEl) modeEl.innerHTML = data.mode_html || "";

    var tableEl = document.getElementById("live-verdicts");
    if (tableEl) tableEl.innerHTML = data.verdicts_html || "";

    var imgsEl = document.getElementById("live-renders");
    if (imgsEl) {
      imgsEl.innerHTML = data.renders_html || "";
      collectGallery(imgsEl);
    }

    var stepsEl = document.getElementById("live-steps");
    if (stepsEl && data.steps_html != null) {
      // Preserve open keys + scroll position (avoid jump when expanding)
      var scrollY = stepsEl.scrollTop;
      persistDetails(stepsEl);
      var prev = stepsEl.getAttribute("data-sig") || "";
      var sig = String((data.step_count || 0) + ":" + (data.steps_html || "").length);
      // Only rewrite when content signature changes
      if (sig !== prev) {
        stepsEl.setAttribute("data-sig", sig);
        stepsEl.innerHTML = data.steps_html || "";
        wireDetails(stepsEl);
        stepsEl.scrollTop = scrollY;
      }
    }

    var logEl = document.getElementById("live-log");
    if (logEl && data.log_text != null) logEl.textContent = data.log_text || "";

    var finalEl = document.getElementById("live-final");
    if (finalEl && data.final_html != null) finalEl.innerHTML = data.final_html || "";

    var rev = document.getElementById("live-review-body");
    if (rev && data.review_html) rev.innerHTML = data.review_html;

    var galleryLink = document.getElementById("live-gallery-link");
    if (galleryLink && data.gallery_url) {
      galleryLink.href = data.gallery_url;
      galleryLink.style.display = "";
    }

    if (data.status === "done" || data.status === "failed") {
      root.dataset.terminal = "1";
    } else {
      root.dataset.terminal = "0";
    }
  }

  function pollStatus() {
    var root = document.getElementById("live-root");
    if (!root) return;
    if (root.dataset.terminal === "1" && root.dataset.pollOnce !== "1") return;

    // Prefer explicit ?run=; else data-run-id baked into the SSR page so polls never
    // fall back to a time-mixed global status when concurrent jobs exist.
    var params = new URLSearchParams(location.search);
    var runQ = params.get("run") || root.getAttribute("data-run-id") || "";
    var url = "/api/status" + (runQ ? "?run=" + encodeURIComponent(runQ) : "");

    fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" })
      .then(function (r) {
        return r.json();
      })
      .then(function (data) {
        if (data && data.run_id && root && !root.getAttribute("data-run-id")) {
          root.setAttribute("data-run-id", data.run_id);
        }
        var ridEl = document.getElementById("live-run-id");
        if (ridEl && data && data.run_id) ridEl.textContent = data.run_id;
        renderStatus(data);
        // quiet = long LLM / host work — keep polling (old "stalled" froze the UI story)
        if (
          data.status === "running" ||
          data.status === "queued" ||
          data.status === "quiet"
        ) {
          setTimeout(pollStatus, 2500);
        }
      })
      .catch(function () {
        setTimeout(pollStatus, 4000);
      });
  }

  /* ---------- live multi-run board ---------- */
  var boardFocus = null;

  function badgeClass(st) {
    if (st === "running" || st === "queued" || st === "quiet") return "live";
    if (st === "done") return "on";
    if (st === "failed") return "off";
    return "warn";
  }

  function fmtAge(ts) {
    if (!ts) return "—";
    var s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (s < 60) return s + "s";
    if (s < 3600) return Math.floor(s / 60) + "m";
    return Math.floor(s / 3600) + "h";
  }

  function renderBoard(data) {
    var host = document.getElementById("board-runs");
    if (!host) return;
    var runs = (data && data.runs) || [];
    var active = data.active != null ? data.active : 0;
    var maxc = data.max_concurrent != null ? data.max_concurrent : "?";
    var cap = document.getElementById("board-cap");
    if (cap) {
      cap.textContent = active + " / " + maxc + " active";
      cap.className = "badge " + (active > 0 ? "live" : "on");
    }
    if (!runs.length) {
      host.innerHTML =
        '<p class="note">No runs in this UI process yet. <a href="/">Start a design</a> — ' +
        "multiple runs can execute concurrently.</p>";
      return;
    }
    var html = "";
    runs.forEach(function (r) {
      var id = r.run_id || "";
      var st = r.status || "?";
      var prompt = (r.prompt || "").slice(0, 90);
      var sel = boardFocus === id ? " selected" : "";
      var usageHint = r.usage_hint || "";
      html +=
        '<button type="button" class="board-row' +
        sel +
        '" data-run-id="' +
        esc(id) +
        '">' +
        '<span class="badge ' +
        badgeClass(st) +
        '">' +
        esc(st) +
        "</span>" +
        '<span class="board-row-main">' +
        '<span class="board-prompt">' +
        esc(prompt || "(no prompt)") +
        "</span>" +
        '<span class="board-meta">' +
        esc(id) +
        " · " +
        esc(r.mode || "") +
        " · user " +
        esc(r.user_id || "default") +
        " · " +
        fmtAge(r.start_ts) +
        " ago" +
        (usageHint ? " · " + esc(usageHint) : "") +
        "</span>" +
        "</span>" +
        '<a class="board-open" href="/status?run=' +
        encodeURIComponent(id) +
        '" onclick="event.stopPropagation()">Live →</a>' +
        "</button>";
    });
    host.innerHTML = html;
  }

  function renderTimeline(payload) {
    var el = document.getElementById("board-timeline");
    var meta = document.getElementById("board-focus-meta");
    var fid = document.getElementById("board-focus-id");
    var open = document.getElementById("board-open-live");
    if (!el) return;
    var rid = (payload && payload.run_id) || boardFocus || "";
    if (fid) fid.textContent = rid ? "(" + rid + ")" : "";
    if (open && rid) open.href = "/status?run=" + encodeURIComponent(rid);
    var events = (payload && payload.events) || [];
    if (!events.length) {
      el.innerHTML =
        '<p class="note">No tool events yet (run may be starting, or live trace disabled).</p>';
      if (meta) meta.textContent = "Waiting for host MCP / build_verify events…";
      return;
    }
    if (meta) {
      meta.textContent = events.length + " event(s) — newest last";
    }
    var lines = events
      .slice(-80)
      .map(function (ev) {
        var tool = ev.tool || ev.event_type || "?";
        var v = ev.verdict || "";
        var fail = ev.failing_checks
          ? Array.isArray(ev.failing_checks)
            ? ev.failing_checks.join(",")
            : String(ev.failing_checks)
          : "";
        var cls = v === "PASS" || v === "pass" ? "ok" : v === "FAIL" || v === "fail" ? "err" : "note";
        return (
          '<div class="tl-row"><span class="tl-tool">' +
          esc(tool) +
          '</span> <span class="' +
          cls +
          '">' +
          esc(v || "—") +
          "</span>" +
          (fail ? ' <span class="err">' + esc(fail) + "</span>" : "") +
          "</div>"
        );
      })
      .join("");
    el.innerHTML = lines;
    el.scrollTop = el.scrollHeight;
  }

  function pollBoard() {
    if (!document.getElementById("board-runs")) return;
    fetch("/api/runs", { headers: { Accept: "application/json" }, cache: "no-store" })
      .then(function (r) {
        return r.json();
      })
      .then(function (data) {
        renderBoard(data);
        // Auto-focus first active run if none selected
        if (!boardFocus && data.runs && data.runs.length) {
          var active = data.runs.find(function (r) {
            return r.status === "running" || r.status === "queued";
          });
          boardFocus = (active || data.runs[0]).run_id;
        }
        if (boardFocus) {
          return fetch("/api/runs/" + encodeURIComponent(boardFocus) + "/timeline", {
            headers: { Accept: "application/json" },
            cache: "no-store",
          }).then(function (r) {
            return r.json();
          });
        }
        return null;
      })
      .then(function (tl) {
        if (tl) renderTimeline(tl);
        setTimeout(pollBoard, 2500);
      })
      .catch(function () {
        setTimeout(pollBoard, 4000);
      });
  }

  /* ---------- init ---------- */
  document.addEventListener("DOMContentLoaded", function () {
    wireDetails(document);
    collectGallery(document);

    // Event delegation so Expand/Collapse still work after live poll rewrites HTML
    document.addEventListener("click", function (e) {
      var t = e.target;
      if (!t) return;
      if (t.hasAttribute && t.hasAttribute("data-expand-all")) {
        e.preventDefault();
        expandAll(t.getAttribute("data-expand-all") || "details[data-persist]", true);
      }
      if (t.hasAttribute && t.hasAttribute("data-collapse-all")) {
        e.preventDefault();
        expandAll(t.getAttribute("data-collapse-all") || "details[data-persist]", false);
      }
      // board row select
      var row = t.closest && t.closest(".board-row");
      if (row && row.dataset.runId) {
        e.preventDefault();
        boardFocus = row.dataset.runId;
        pollBoard();
      }
    });

    if (document.getElementById("live-root")) {
      pollStatus();
    }
    if (document.getElementById("board-runs") || window.__FORGECAD_BOARD__) {
      var params = new URLSearchParams(location.search);
      if (params.get("run")) boardFocus = params.get("run");
      pollBoard();
    }
    // Nav "More" menu
    document.querySelectorAll(".more-toggle").forEach(function (btn) {
      btn.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        var panel = btn.parentElement && btn.parentElement.querySelector(".more-panel");
        if (!panel) return;
        var open = panel.hasAttribute("hidden");
        panel.toggleAttribute("hidden", !open);
        btn.setAttribute("aria-expanded", open ? "true" : "false");
      });
    });
    document.addEventListener("click", function () {
      document.querySelectorAll(".more-panel").forEach(function (p) {
        p.setAttribute("hidden", "");
      });
      document.querySelectorAll(".more-toggle").forEach(function (b) {
        b.setAttribute("aria-expanded", "false");
      });
    });
  });

  // export for inline handlers if needed
  window.ForgeCADUI = {
    expandAll: expandAll,
    showLightbox: showLb,
    collectGallery: collectGallery,
  };
})();
