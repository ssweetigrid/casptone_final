/**
 * ForgeCAD UI client — live status poll, gallery lightbox, product landing,
 * showcase drawer + STL viewer, result theater, board.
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
  var lb = { el: null, imgs: [], idx: 0 };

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
    var nodes = root.querySelectorAll("[data-gallery] img, .gallery-grid img, .imgs img, .preview-strip img");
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

  function expandAll(sel, open) {
    document.querySelectorAll(sel || "details[data-persist]").forEach(function (d) {
      d.open = !!open;
    });
    persistDetails();
  }

  function esc(s) {
    var d = document.createElement("div");
    d.textContent = s == null ? "" : String(s);
    return d.innerHTML;
  }

  /* ---------- live status poll ---------- */
  function renderStatus(data) {
    var root = document.getElementById("live-root");
    if (!root) return;

    var label = document.getElementById("live-status-label");
    if (label) {
      var st = data.status || "?";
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
    if (modeEl && data.mode_html) modeEl.innerHTML = data.mode_html;

    var tableEl = document.getElementById("live-verdicts");
    if (tableEl && data.verdicts_html) tableEl.innerHTML = data.verdicts_html;

    var imgsEl = document.getElementById("live-renders");
    if (imgsEl && data.renders_html) {
      imgsEl.innerHTML = data.renders_html;
      collectGallery(imgsEl);
    }

    var stepsEl = document.getElementById("live-steps");
    if (stepsEl && data.steps_html != null) {
      var scrollY = stepsEl.scrollTop;
      persistDetails(stepsEl);
      var prev = stepsEl.getAttribute("data-sig") || "";
      var sig = String((data.step_count || 0) + ":" + (data.steps_html || "").length);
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

  /* ---------- result theater poll ---------- */
  function firstStlFromExports(exports) {
    if (!exports || !exports.length) return null;
    for (var i = 0; i < exports.length; i++) {
      var p = String(exports[i] || "");
      if (/\.stl$/i.test(p)) {
        var rel = p;
        if (rel.indexOf("exports/") === -1) {
          // may be absolute — extract from exports/
          var idx = rel.replace(/\\/g, "/").indexOf("/exports/");
          if (idx >= 0) rel = rel.slice(idx + 1);
          else rel = "exports/" + p.split(/[/\\]/).pop();
        }
        return "/asset?path=" + encodeURIComponent(rel.replace(/^\/+/, ""));
      }
    }
    return null;
  }

  function renderResult(data) {
    var root = document.getElementById("result-root");
    if (!root) return;

    var st = data.status || "idle";
    var badge = document.getElementById("result-badge");
    var humanApproved =
      data.human_status === "approved" ||
      (data.review_html && /PASS \(human/.test(data.review_html));
    var geomOk =
      st === "done" ||
      data.geometry_status === "PASS" ||
      data.verdict === "PASS";
    if (badge) {
      var label = st;
      var cls = "product-badge warn";
      if (humanApproved) {
        label = "PASS (human approved)";
        cls = "product-badge pass";
      } else if (geomOk && st !== "failed") {
        label = "Geometry OK — needs human review";
        cls = "product-badge ok";
      } else if (st === "failed") {
        label = "Geometry FAIL or run error";
        cls = "product-badge fail";
      } else if (st === "running" || st === "queued") {
        label = "Designing… host is verifying geometry";
        cls = "product-badge warn";
      } else if (st === "quiet") {
        label = "Still working — long planning steps are normal";
        cls = "product-badge warn";
      }
      badge.className = cls;
      badge.innerHTML = '<span class="pb-dot"></span> ' + esc(label);
    }

    // Geometry / Form / Product layers
    var layers = document.getElementById("result-layers");
    if (layers) {
      if (geomOk || st === "failed" || humanApproved) {
        layers.hidden = false;
        var rg = document.getElementById("rl-geom");
        var rf = document.getElementById("rl-form");
        var rp = document.getElementById("rl-product");
        if (rg) {
          rg.textContent = st === "failed" ? "FAIL" : geomOk ? "OK (host token)" : "—";
          rg.className = "rl-v" + (st === "failed" ? " bad" : geomOk ? " good" : "");
        }
        if (rf) {
          var fs = (data.form_status || data.fidelity_status || "").toLowerCase();
          var formLab = "Needs review (advisory)";
          if (fs === "pass" || fs === "ok") formLab = "OK (critic)";
          else if (fs === "reject") formLab = "Reject (critic)";
          else if ((data.trust_tier || "") === "certified") formLab = "Certified tier";
          rf.textContent = formLab;
          rf.className = "rl-v" + (fs === "reject" ? " bad" : fs === "pass" ? " good" : "");
        }
        if (rp) {
          rp.textContent = humanApproved
            ? "PASS (human approved)"
            : geomOk
            ? "Pending human Approve"
            : "—";
          rp.className = "rl-v" + (humanApproved ? " good" : "");
        }
      }
    }
    var reasonsEl = document.getElementById("result-reasons");
    if (reasonsEl) {
      var reasons = data.review_reasons || [];
      if (!reasons.length && geomOk && !humanApproved) {
        reasons = [
          "Host proved a sound solid (Geometry OK).",
          "Product PASS always requires human Approve on Review.",
          "Form/proportions are not auto-released.",
        ];
      }
      if (reasons.length) {
        reasonsEl.hidden = false;
        reasonsEl.innerHTML = reasons
          .slice(0, 6)
          .map(function (r) {
            return "<li>" + esc(String(r)) + "</li>";
          })
          .join("");
      }
    }

    var phase = document.getElementById("result-phase");
    if (phase) {
      var bits = [];
      if (data.phase) bits.push(data.phase);
      if (data.last_tool) bits.push(data.last_tool);
      if (data.prompt) bits.push((data.prompt || "").slice(0, 80));
      phase.textContent = bits.join(" · ") || "Waiting…";
    }

    var previewHost = document.getElementById("result-preview-img");
    var strip = document.getElementById("result-strip");
    if (data.renders_html && strip) {
      // Prefer parsing render URLs from status if available via DOM injection
    }

    // Use dedicated fields if present; else scrape from renders_html
    if (strip) {
      var tmp = document.createElement("div");
      tmp.innerHTML = data.renders_html || "";
      var imgs = tmp.querySelectorAll("img");
      if (imgs.length) {
        strip.innerHTML = "";
        imgs.forEach(function (img, i) {
          var im = document.createElement("img");
          im.src = img.src;
          im.alt = img.alt || "render " + (i + 1);
          strip.appendChild(im);
        });
        collectGallery(strip);
        if (previewHost && imgs[0]) {
          previewHost.src = imgs[0].src;
          previewHost.style.display = "";
        }
      }
    }

    var dl = document.getElementById("result-downloads");
    if (dl) {
      if (data.export_links && data.export_links.length) {
        dl.innerHTML = "";
        data.export_links.forEach(function (item) {
          var b = document.createElement("a");
          b.href = item.download || item.url;
          b.className = "btn btn-primary";
          b.textContent = item.name || "Download";
          b.style.textDecoration = "none";
          dl.appendChild(b);
        });
      } else if (data.final_html) {
        var t2 = document.createElement("div");
        t2.innerHTML = data.final_html;
        var links = t2.querySelectorAll("a[href*='/download']");
        if (links.length) {
          dl.innerHTML = "";
          links.forEach(function (a) {
            var b = document.createElement("a");
            b.href = a.href;
            b.className = "btn btn-primary";
            b.textContent = a.textContent || "Download";
            b.style.textDecoration = "none";
            dl.appendChild(b);
          });
        }
      }
    }

    // Mount STL only for THIS page's run (URL-bound). Never mount foreign STLs.
    var viewerEl = document.getElementById("result-stl");
    var pageRun =
      (typeof location !== "undefined" &&
        new URLSearchParams(location.search).get("run")) ||
      (root.getAttribute("data-run-id") || "");
    pageRun = String(pageRun || "").trim();
    var statusRun = String((data && data.run_id) || "").trim();
    var runMatches =
      !statusRun ||
      !pageRun ||
      statusRun === pageRun ||
      statusRun.indexOf(pageRun) >= 0 ||
      pageRun.indexOf(statusRun) >= 0;
    if (
      viewerEl &&
      window.ForgeCADViewer &&
      runMatches &&
      (data.status === "done" || data.stl_url)
    ) {
      var stlUrl = data.stl_url || null;
      if (!stlUrl && data.export_links) {
        for (var k = 0; k < data.export_links.length; k++) {
          if (/\.stl$/i.test(data.export_links[k].name || "")) {
            stlUrl = data.export_links[k].url;
            break;
          }
        }
      }
      if (stlUrl && viewerEl.dataset.loaded !== stlUrl) {
        viewerEl.dataset.loaded = stlUrl;
        var axesOn =
          document.getElementById("result-axes-btn") &&
          document.getElementById("result-axes-btn").classList.contains("active");
        window.ForgeCADViewer.mount(viewerEl, {
          url: stlUrl,
          mode: viewerEl.dataset.mode || "solid",
          axes: !!axesOn,
        });
      }
    }

    // Keep Full trace / board links pinned to the page run (URL), not a foreign status run_id.
    var linkRun = pageRun || statusRun;
    var eng = document.getElementById("result-eng-link");
    if (eng && linkRun) {
      eng.href = "/run_detail?run_id=" + encodeURIComponent(linkRun);
    }
    var boardL = document.getElementById("result-board-link");
    if (boardL && linkRun) {
      boardL.href = "/board?run=" + encodeURIComponent(linkRun);
    }
    // Overall dimensions chip (mm)
    if (data.measured_bbox) {
      var chip = document.getElementById("result-dim-chip");
      if (chip) {
        var bb = data.measured_bbox;
        var L = bb.length != null ? bb.length : bb.y;
        var W = bb.width != null ? bb.width : bb.x;
        var H = bb.height != null ? bb.height : bb.z;
        if (L != null && W != null && H != null) {
          function rf(n) {
            return Math.round(Number(n) * 1000) / 1000;
          }
          chip.textContent = rf(W) + " × " + rf(L) + " × " + rf(H) + " mm";
          chip.hidden = false;
        }
      }
    }

    // stage strip active
    var stages = document.querySelectorAll(".stage-strip .stage");
    if (stages.length) {
      var map = {
        idle: "intent",
        queued: "clarify",
        running: "rlm",
        quiet: "rlm",
        done: "export",
        failed: "gate",
      };
      var key = map[data.status] || "rlm";
      if (data.phase) {
        var ph = String(data.phase).toLowerCase();
        if (ph.indexOf("clarif") >= 0) key = "clarify";
        else if (ph.indexOf("rlm") >= 0 || ph.indexOf("design") >= 0) key = "rlm";
        else if (ph.indexOf("final") >= 0 || ph.indexOf("export") >= 0) key = "export";
        else if (ph.indexOf("host") >= 0 || ph.indexOf("gate") >= 0) key = "gate";
      }
      if (data.status === "done") key = "export";
      var order = ["intent", "clarify", "rlm", "gate", "export", "review"];
      var ai = order.indexOf(key);
      stages.forEach(function (el) {
        var k = el.getAttribute("data-stage");
        var i = order.indexOf(k);
        el.classList.remove("active", "done");
        if (i < ai) el.classList.add("done");
        else if (i === ai) el.classList.add("active");
      });
    }

    if (data.status === "done" || data.status === "failed") {
      root.dataset.terminal = "1";
    } else {
      root.dataset.terminal = "0";
    }
  }

  function pollResult() {
    var root = document.getElementById("result-root");
    if (!root) return;
    var params = new URLSearchParams(location.search);
    // URL is the isolation key — never adopt a foreign run_id from status.
    var runQ = (params.get("run") || root.getAttribute("data-run-id") || "").trim();
    if (!runQ) {
      // No run in URL: show idle theater, do not poll "latest" and leak params/STL.
      return;
    }
    var url = "/api/status?run=" + encodeURIComponent(runQ);
    fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" })
      .then(function (r) {
        return r.json();
      })
      .then(function (data) {
        if (!data) return;
        // Reject cross-run status payloads (stale poll / proxy mix-ups).
        if (data.run_id && data.run_id !== runQ) {
          var aliasesOk =
            String(data.run_id).indexOf(runQ) >= 0 ||
            String(runQ).indexOf(data.run_id) >= 0;
          if (!aliasesOk) {
            setTimeout(pollResult, 3000);
            return;
          }
        }
        // Keep URL run pinned on the root — do not overwrite with a different id.
        root.setAttribute("data-run-id", runQ);
        var wasTerminal = root.dataset.terminal === "1";
        renderResult(data);
        // When geometry finishes for THIS run, reload param sliders (plan may just have landed).
        if (
          (data.status === "done" || data.stl_url) &&
          typeof window.__forgecadReloadParams === "function"
        ) {
          if (!wasTerminal || data.stl_url) {
            try {
              window.__forgecadReloadParams();
            } catch (e) {}
          }
        }
        if (
          data.status === "running" ||
          data.status === "queued" ||
          data.status === "quiet" ||
          data.status === "idle"
        ) {
          setTimeout(pollResult, 2500);
        }
      })
      .catch(function () {
        setTimeout(pollResult, 4000);
      });
  }

  /* ---------- board ---------- */
  var boardFocus = null;

  function badgeClass(st) {
    if (st === "running" || st === "queued" || st === "quiet") return "live";
    if (st === "done" || st === "accepted" || st === "completed") return "on";
    if (st === "failed" || st === "error") return "off";
    if (st === "cancelled") return "warn";
    return "warn";
  }

  function fmtAge(ts) {
    if (!ts) return "—";
    var s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (s < 60) return s + "s";
    if (s < 3600) return Math.floor(s / 60) + "m";
    return Math.floor(s / 3600) + "h";
  }

  var boardListFp = "";
  var boardRunsCache = [];
  var activityCache = { rid: "", hash: "", html: "", steps: [] };
  var activityReq = 0;
  var activityLoading = false;
  /** Board activity UX: newest-first by default so long runs stay readable. */
  var actOrderNewest = true;
  var actFilter = "all"; // all | pass | fail | error
  var actFollowLive = true;
  var actUserScrolled = false;
  try {
    var _ao = sessionStorage.getItem("ts_board_act_order");
    if (_ao === "oldest") actOrderNewest = false;
    if (_ao === "newest") actOrderNewest = true;
  } catch (e) { /* ignore */ }

  function runModeLabel(r) {
    var m = String((r && r.mode) || "").toLowerCase();
    if (m.indexOf("temporal") >= 0 || String((r && r.workflow_id) || r && r.run_id || "").indexOf("forgecad") === 0)
      return "temporal";
    if (m.indexOf("direct") >= 0) return "direct";
    return m || "run";
  }

  function temporalWorkflowUrl(r) {
    var base = (window.__TRUESOLIDS_TEMPORAL_UI__ || window.__FORGECAD_TEMPORAL_UI__ || "").replace(/\/$/, "");
    var ns = window.__TRUESOLIDS_TEMPORAL_NS__ || "default";
    var wid = (r && (r.workflow_id || r.run_id)) || "";
    if (!wid) return "/temporal";
    if (!base) return "/temporal";
    return base + "/namespaces/" + encodeURIComponent(ns) + "/workflows/" + encodeURIComponent(wid);
  }

  function resultUrlForRun(r) {
    var id = (r && (r.run_id || r.id)) || "";
    if (!id) return "/runs";
    // UI registry ids open live result theater; trace-store ids open run_detail
    if (/^forgecad|^ui-forgecad|forgecad-ui/i.test(id) || (r && r.workflow_id))
      return "/run?run=" + encodeURIComponent(id);
    return "/run_detail?run_id=" + encodeURIComponent(id);
  }

  function statusPillClass(st) {
    var stLow = String(st || "").toLowerCase();
    if (stLow === "running" || stLow === "queued" || stLow === "quiet") return "live";
    if (stLow === "done" || stLow === "accepted" || stLow === "completed") return "ok";
    if (stLow === "cancelled") return "cancelled";
    if (stLow === "failed" || stLow === "error") return "fail";
    return "warn";
  }

  function runsFingerprint(runs) {
    return (runs || [])
      .map(function (r) {
        return [r.run_id, r.status, r.start_ts, r.mode, r.prompt].join("|");
      })
      .join(";;");
  }

  function activityHash(steps, events) {
    var s = steps || [];
    var e = events || [];
    var lastS = s.length ? s[s.length - 1] : {};
    var lastE = e.length ? e[e.length - 1] : {};
    return [
      s.length,
      lastS.step,
      lastS.verdict,
      (lastS.thought || "").slice(0, 40),
      e.length,
      lastE.verdict,
      lastE.tool || lastE.event_type,
    ].join("|");
  }

  function renderBoard(data) {
    var host = document.getElementById("board-runs");
    if (!host) return;
    var runs = (data && data.runs) || [];
    boardRunsCache = runs;
    var active = data.active != null ? data.active : 0;
    var maxc = data.max_concurrent != null ? data.max_concurrent : "?";
    // Prefer page chip, else global topbar chip (avoid double "0/2 active")
    var cap =
      document.getElementById("board-cap") ||
      document.getElementById("cns-active-chip");
    if (cap) {
      var label = active + " / " + maxc + " active";
      var busy = active > 0;
      if (cap.getAttribute("data-label") !== label) {
        cap.setAttribute("data-label", label);
        cap.innerHTML = '<span class="cns-active-dot"></span> ' + label;
      }
      cap.classList.toggle("is-busy", busy);
    }
    if (!runs.length) {
      if (boardListFp !== "empty") {
        boardListFp = "empty";
        host.innerHTML =
          '<p class="note">No runs yet. <a href="/studio">Start a design</a>.</p>';
      }
      return;
    }
    var fp = runsFingerprint(runs) + "::" + boardFocus;
    if (fp === boardListFp && host.querySelector(".board-run-list")) {
      // soft-patch ages only
      runs.forEach(function (r) {
        var ridAttr = String(r.run_id || "").replace(/\\/g, "\\\\").replace(/"/g, '\\"');
        var row = host.querySelector('.board-row[data-run-id="' + ridAttr + '"]');
        if (!row) return;
        var age = row.querySelector("[data-age]");
        if (age) age.textContent = fmtAge(r.start_ts) + " ago";
        var pill = row.querySelector(".op-pill");
        if (pill && pill.textContent !== String(r.status || "?")) {
          pill.textContent = r.status || "?";
          pill.className = "op-pill " + statusPillClass(r.status);
        }
        row.classList.toggle("is-selected", (r.run_id || "") === boardFocus);
      });
      return;
    }
    boardListFp = fp;
    var html = '<div class="board-run-list">';
    runs.forEach(function (r) {
      var id = r.run_id || "";
      var st = r.status || "?";
      var prompt = (r.prompt || "").slice(0, 80);
      var sel = boardFocus === id ? " is-selected" : "";
      var mode = runModeLabel(r);
      var tUrl = mode === "temporal" ? temporalWorkflowUrl(r) : resultUrlForRun(r);
      var tTarget = mode === "temporal" && tUrl.indexOf("http") === 0 ? ' target="_blank" rel="noopener"' : "";
      html +=
        '<button type="button" class="board-row board-run-item' +
        sel +
        '" data-run-id="' +
        esc(id) +
        '">' +
        '<div class="board-run-top">' +
        '<span class="op-pill ' +
        statusPillClass(st) +
        '">' +
        esc(st) +
        "</span>" +
        '<span class="note mono" data-age>' +
        esc(fmtAge(r.start_ts)) +
        " ago</span></div>" +
        '<div class="board-run-prompt">' +
        esc(prompt || "(no prompt)") +
        "</div>" +
        '<div class="board-run-id">' +
        '<a class="board-mode-link" href="' +
        esc(tUrl) +
        '"' +
        tTarget +
        ' onclick="event.stopPropagation()">' +
        esc(mode) +
        "</a></div></button>";
    });
    html += "</div>";
    host.innerHTML = html;
  }

  function setBoardLinks(rid) {
    var fid = document.getElementById("board-focus-id");
    var open = document.getElementById("board-open-live");
    var res = document.getElementById("board-open-result");
    var run = boardRunsCache.find(function (r) {
      return (r.run_id || "") === rid;
    }) || { run_id: rid };
    var mode = runModeLabel(run);
    if (fid) {
      if (rid && mode === "temporal") {
        var tUrl = temporalWorkflowUrl(run);
        var blank = tUrl.indexOf("http") === 0 ? ' target="_blank" rel="noopener"' : "";
        fid.innerHTML =
          '<a class="board-mode-link" href="' + esc(tUrl) + '"' + blank + ">temporal</a>";
      } else if (rid) {
        fid.innerHTML = "";
      } else fid.textContent = "";
    }
    if (open && rid) open.href = "/run?run=" + encodeURIComponent(rid);
    if (res && rid) res.href = resultUrlForRun(run);
  }

  function stepMatchesFilter(s, filter) {
    if (!filter || filter === "all") return true;
    var v = String(s.verdict || "").toUpperCase();
    if (filter === "pass") return v === "PASS";
    if (filter === "fail") return v === "FAIL";
    if (filter === "error") return !!s.error || v === "FAIL";
    return true;
  }

  function updateActOrderLabel() {
    var btn = document.getElementById("board-act-order");
    if (btn) btn.textContent = actOrderNewest ? "Newest first" : "Oldest first";
  }

  function showActTools(show) {
    var tools = document.getElementById("board-activity-tools");
    if (tools) tools.hidden = !show;
  }

  function scrollActivityToEdge(which) {
    var el = document.getElementById("board-activity");
    if (!el) return;
    var steps = el.querySelectorAll(".board-step");
    if (!steps.length) {
      el.scrollTop = which === "latest" ? el.scrollHeight : 0;
      return;
    }
    var target;
    if (which === "latest") {
      target = actOrderNewest ? steps[0] : steps[steps.length - 1];
    } else {
      target = actOrderNewest ? steps[steps.length - 1] : steps[0];
    }
    if (target) {
      try {
        target.open = true;
      } catch (e) { /* ignore */ }
      target.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
    actUserScrolled = false;
    actFollowLive = true;
    var jump = document.getElementById("board-jump-latest");
    if (jump) jump.hidden = true;
  }

  function onActivityScroll() {
    var el = document.getElementById("board-activity");
    var jump = document.getElementById("board-jump-latest");
    if (!el || !jump) return;
    var atLatest;
    if (actOrderNewest) {
      atLatest = el.scrollTop < 48;
    } else {
      atLatest = el.scrollTop + el.clientHeight >= el.scrollHeight - 48;
    }
    if (!atLatest) {
      actUserScrolled = true;
      actFollowLive = false;
      jump.hidden = false;
    } else {
      actUserScrolled = false;
      actFollowLive = true;
      jump.hidden = true;
    }
  }

  function renderActivity(rid, steps, events) {
    var el = document.getElementById("board-activity");
    var meta = document.getElementById("board-focus-meta");
    if (!el) return;
    setBoardLinks(rid);
    steps = steps || [];
    events = events || [];
    var hash = activityHash(steps, events) + "|" + (actOrderNewest ? "n" : "o") + "|" + actFilter;
    if (activityCache.rid === rid && activityCache.hash === hash && el.dataset.ready === "1") {
      return;
    }
    var nSteps = steps.length;
    if (meta) {
      var shortId = rid ? String(rid).slice(-14) : "";
      meta.textContent = nSteps
        ? nSteps + " steps · …" + shortId
        : "No steps yet · …" + shortId;
    }
    showActTools(!!nSteps);
    updateActOrderLabel();
    if (!nSteps) {
      var empty = '<p class="note">No agent steps recorded for this run yet.</p>';
      if (el.innerHTML !== empty) el.innerHTML = empty;
      activityCache = { rid: rid, hash: hash, html: empty, steps: [] };
      el.dataset.ready = "1";
      return;
    }
    var openSteps = {};
    el.querySelectorAll("details.board-step[open]").forEach(function (d) {
      var k = d.getAttribute("data-step");
      if (k != null) openSteps[k] = true;
    });
    var list = steps.slice().filter(function (s) {
      return stepMatchesFilter(s, actFilter);
    });
    if (actOrderNewest) list = list.slice().reverse();
    var maxStep = -1;
    steps.forEach(function (s) {
      var n = parseInt(s.step, 10);
      if (!isNaN(n) && n > maxStep) maxStep = n;
    });
    var html = '<div class="board-steps">';
    if (!list.length) {
      html += '<p class="note">No steps match this filter.</p>';
    }
    list.forEach(function (s) {
      var sid = String(s.step != null ? s.step : "");
      var sn = parseInt(sid, 10);
      var isLatest = !isNaN(sn) && sn === maxStep;
      var chip =
        s.verdict === "PASS"
          ? '<span class="op-pill ok">PASS</span>'
          : s.verdict === "FAIL"
          ? '<span class="op-pill fail">FAIL</span>'
          : "";
      if (s.error) chip += ' <span class="op-pill fail">error</span>';
      if (isLatest) chip += ' <span class="op-pill live">latest</span>';
      var title = s.thought || s.title || "step " + sid;
      var isOpen =
        openSteps[sid] ||
        s.verdict === "FAIL" ||
        !!s.error ||
        (isLatest && actOrderNewest);
      html +=
        '<details class="board-step' +
        (isLatest ? " is-latest" : "") +
        '" data-step="' +
        esc(sid) +
        '"' +
        (isOpen ? " open" : "") +
        "><summary>" +
        '<span class="mono note">#' +
        esc(sid || "·") +
        "</span> " +
        chip +
        ' <span class="board-step-t">' +
        esc(String(title).slice(0, 120)) +
        "</span></summary>";
      if (s.input)
        html +=
          '<div class="board-step-lab">input</div><pre class="board-pre">' +
          esc(s.input) +
          "</pre>";
      if (s.output)
        html +=
          '<div class="board-step-lab">output</div><pre class="board-pre out">' +
          esc(s.output) +
          "</pre>";
      if (!s.input && !s.output && s.error)
        html += '<pre class="board-pre out">' + esc(s.error) + "</pre>";
      html += "</details>";
    });
    html += "</div>";
    var prevScroll = el.scrollTop;
    var wasReady = el.dataset.ready === "1";
    el.innerHTML = html;
    el.dataset.ready = "1";
    activityCache = { rid: rid, hash: hash, html: html, steps: steps };

    // Follow latest: on first paint or live follow, pin to newest edge
    if (!wasReady || (actFollowLive && focusedRunIsLive()) || actOrderNewest) {
      if (!actUserScrolled || !wasReady) {
        if (actOrderNewest) el.scrollTop = 0;
        else el.scrollTop = el.scrollHeight;
      } else {
        el.scrollTop = prevScroll;
      }
    } else {
      el.scrollTop = prevScroll;
    }
    onActivityScroll();
  }

  function loadActivity(rid, opts) {
    opts = opts || {};
    var el = document.getElementById("board-activity");
    if (!el || !rid) return;
    var silent = !!opts.silent;
    var force = !!opts.force;
    // force always cancels in-flight (new req id); never drop a user click
    if (activityLoading && !force) return;
    var req = ++activityReq;
    activityLoading = true;
    if (!silent || force) {
      if (force || el.dataset.ready !== "1") {
        el.innerHTML = '<p class="note">Loading activity…</p>';
        el.dataset.ready = "0";
      }
    }
    setBoardLinks(rid);
    Promise.all([
      fetch("/api/trace/" + encodeURIComponent(rid), {
        headers: { Accept: "application/json" },
        cache: "no-store",
      })
        .then(function (r) {
          return r.json();
        })
        .catch(function () {
          return { steps: [] };
        }),
      fetch("/api/runs/" + encodeURIComponent(rid) + "/timeline", {
        headers: { Accept: "application/json" },
        cache: "no-store",
      })
        .then(function (r) {
          return r.json();
        })
        .catch(function () {
          return { events: [] };
        }),
    ]).then(function (pair) {
      activityLoading = false;
      if (req !== activityReq) return;
      var steps = (pair[0] && pair[0].steps) || [];
      var events = (pair[1] && pair[1].events) || [];
      renderActivity(rid, steps, events);
    }).catch(function () {
      if (req === activityReq) activityLoading = false;
    });
  }

  function focusedRunIsLive() {
    var r = boardRunsCache.find(function (x) {
      return (x.run_id || "") === boardFocus;
    });
    if (!r) return false;
    var st = String(r.status || "").toLowerCase();
    return st === "running" || st === "queued";
  }

  function pollBoard() {
    if (!document.getElementById("board-runs")) return;
    fetch("/api/runs", { headers: { Accept: "application/json" }, cache: "no-store" })
      .then(function (r) {
        return r.json();
      })
      .then(function (data) {
        var prevFocus = boardFocus;
        renderBoard(data);
        if (!boardFocus && data.runs && data.runs.length) {
          var active = data.runs.find(function (r) {
            return r.status === "running" || r.status === "queued";
          });
          boardFocus = (active || data.runs[0]).run_id;
        }
        if (boardFocus) {
          var focusChanged = boardFocus !== prevFocus;
          if (focusChanged) {
            activityCache = { rid: "", hash: "", html: "" };
            var act = document.getElementById("board-activity");
            if (act) act.dataset.ready = "0";
            loadActivity(boardFocus, { force: true, silent: false });
          } else if (focusedRunIsLive()) {
            loadActivity(boardFocus, { silent: true });
          }
          // finished runs: do NOT re-fetch every poll (eliminates blink)
        }
        setTimeout(pollBoard, 3000);
      })
      .catch(function () {
        setTimeout(pollBoard, 5000);
      });
  }

  /* ---------- marketing demo tabs ---------- */
  function initDemoTabs() {
    var root = document.querySelector("[data-demo]");
    if (!root) return;
    var tabs = root.querySelectorAll("[data-demo-tab]");
    var panels = root.querySelectorAll("[data-demo-panel]");
    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () {
        var id = tab.getAttribute("data-demo-tab");
        tabs.forEach(function (t) {
          t.classList.toggle("active", t === tab);
        });
        panels.forEach(function (p) {
          p.classList.toggle("active", p.getAttribute("data-demo-panel") === id);
        });
      });
    });
  }

  /* ---------- hero carousel (legacy, optional) ---------- */
  function initHeroCarousel() {
    var host = document.getElementById("hero-carousel");
    if (!host) return;
    var imgs = host.querySelectorAll("img[data-hero]");
    if (imgs.length < 2) return;
    var i = 0;
    imgs.forEach(function (img, idx) {
      img.style.opacity = idx === 0 ? "1" : "0";
      img.style.position = idx === 0 ? "relative" : "absolute";
      img.style.inset = "0";
      img.style.width = "100%";
      img.style.height = "100%";
      img.style.objectFit = "cover";
    });
    host.style.position = "relative";
    var chip = document.getElementById("hero-chip-label");
    setInterval(function () {
      imgs[i].style.opacity = "0";
      i = (i + 1) % imgs.length;
      imgs[i].style.opacity = "1";
      if (chip) chip.textContent = imgs[i].dataset.title || "";
    }, 4200);
  }

  /* ---------- showcase drawer ---------- */
  var drawer = { el: null, item: null };

  function ensureDrawer() {
    if (drawer.el) return drawer.el;
    var el = document.createElement("div");
    el.className = "drawer-backdrop";
    el.id = "fc-drawer";
    el.innerHTML =
      '<div class="drawer" role="dialog" aria-modal="true">' +
      '<div class="drawer-head">' +
      "<div><h2 id=\"drawer-title\">Showcase</h2><p class=\"note\" id=\"drawer-blurb\"></p></div>" +
      '<button type="button" class="drawer-close" aria-label="Close">&times;</button>' +
      "</div>" +
      '<div class="drawer-body">' +
      '<div class="drawer-viewer">' +
      '<div class="viewer-toolbar" id="drawer-toolbar">' +
      '<button type="button" data-mode="solid" class="active">Solid</button>' +
      '<button type="button" data-mode="wireframe">Wireframe</button>' +
      '<button type="button" data-mode="xray">X-ray</button>' +
      "</div>" +
      '<div id="drawer-stl" class="stl-viewer-host"></div>' +
      '<img id="drawer-fallback" alt="" style="display:none;width:100%;height:360px;object-fit:contain;background:#0a0d12">' +
      "</div>" +
      '<div class="drawer-meta">' +
      '<div class="tag-row" id="drawer-tags"></div>' +
      '<div class="download-row" id="drawer-downloads" style="margin-top:16px"></div>' +
      "</div></div></div>";
    document.body.appendChild(el);
    el.querySelector(".drawer-close").onclick = closeDrawer;
    el.addEventListener("click", function (e) {
      if (e.target === el) closeDrawer();
    });
    el.querySelector("#drawer-toolbar").addEventListener("click", function (e) {
      var btn = e.target.closest("button[data-mode]");
      if (!btn) return;
      el.querySelectorAll("#drawer-toolbar button").forEach(function (b) {
        b.classList.toggle("active", b === btn);
      });
      var mode = btn.getAttribute("data-mode");
      var host = document.getElementById("drawer-stl");
      if (window.ForgeCADViewer && host) {
        window.ForgeCADViewer.setMode(host, mode);
      }
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && el.classList.contains("open")) closeDrawer();
    });
    drawer.el = el;
    return el;
  }

  function closeDrawer() {
    if (!drawer.el) return;
    drawer.el.classList.remove("open");
    var host = document.getElementById("drawer-stl");
    if (window.ForgeCADViewer && host) window.ForgeCADViewer.unmount(host);
  }

  function openShowcase(item) {
    var el = ensureDrawer();
    drawer.item = item;
    document.getElementById("drawer-title").textContent = item.title || "Showcase";
    document.getElementById("drawer-blurb").textContent = item.blurb || "";
    var tags = document.getElementById("drawer-tags");
    tags.innerHTML = (item.tags || [])
      .map(function (t) {
        return '<span class="tag">' + esc(t) + "</span>";
      })
      .join("");
    var dls = document.getElementById("drawer-downloads");
    dls.innerHTML = "";
    function addDl(label, path) {
      if (!path) return;
      var a = document.createElement("a");
      a.className = "btn";
      a.href = "/download?path=" + encodeURIComponent(path);
      a.textContent = label;
      a.style.textDecoration = "none";
      dls.appendChild(a);
    }
    addDl("STL", item.stl);
    addDl("STEP", item.step);
    addDl("CadQuery", item.cq);
    addDl("Handoff JSON", item.handoff);
    // View (popup) buttons — console.js binds [data-file-url] to the preview modal.
    function addView(label, path, name) {
      if (!path) return;
      var b = document.createElement("button");
      b.type = "button";
      b.className = "btn cns-view-file";
      b.textContent = label;
      b.setAttribute("data-file-url", "/download?path=" + encodeURIComponent(path));
      b.setAttribute("data-file-name", name);
      dls.appendChild(b);
    }
    addView("View CadQuery", item.cq, (item.title || "design") + ".cq.py");
    addView("View JSON", item.handoff, (item.title || "design") + ".handoff.json");

    var stlHost = document.getElementById("drawer-stl");
    var fb = document.getElementById("drawer-fallback");
    fb.style.display = "none";
    stlHost.style.display = "";
    if (item.render) {
      fb.src = "/render?path=" + encodeURIComponent(item.render);
    }
    if (item.stl && window.ForgeCADViewer) {
      var url = "/asset?path=" + encodeURIComponent(item.stl);
      window.ForgeCADViewer.mount(stlHost, { url: url, mode: "solid" }).catch(function () {
        stlHost.style.display = "none";
        fb.style.display = "block";
      });
    } else {
      stlHost.style.display = "none";
      fb.style.display = "block";
    }
    el.classList.add("open");
  }

  function mountStlHost(host, opts) {
    opts = opts || {};
    if (!host || host._tsMounted) return;
    var url = host.getAttribute("data-stl") || opts.url || "";
    if (!url) {
      if (!host.querySelector("canvas")) {
        host.innerHTML =
          '<div class="note" style="padding:24px;text-align:center">No STL export for this run</div>';
      }
      return;
    }
    var Stage = window.ForgeCADStage || window.ForgeCADViewer;
    if (!Stage || !Stage.mount) {
      // viewer.js may still be loading — retry briefly
      if ((opts._tries || 0) < 40) {
        setTimeout(function () {
          mountStlHost(host, Object.assign({}, opts, { _tries: (opts._tries || 0) + 1 }));
        }, 50);
        return;
      }
      host.innerHTML =
        '<div class="note" style="padding:24px;text-align:center">3D viewer failed to load</div>';
      return;
    }
    host._tsMounted = true;
    var mode = host.getAttribute("data-mode") || opts.mode || "solid";
    Stage.mount(host, {
      url: url,
      mode: mode,
      autoRotate: opts.autoRotate !== false,
      autoRotateSpeed: opts.autoRotateSpeed != null ? opts.autoRotateSpeed : 0.85,
    })
      .then(function (api) {
        host._stageApi = api;
      })
      .catch(function () {
        host._tsMounted = false;
        host.innerHTML =
          '<div class="note" style="padding:24px;text-align:center">3D unavailable</div>';
      });
  }

  function mountOneGalleryStage(host) {
    mountStlHost(host, { autoRotate: true, autoRotateSpeed: 0.85 });
  }

  function mountHistoryStl() {
    var host = document.getElementById("history-stl");
    if (host) mountStlHost(host, { autoRotate: true });
    document.querySelectorAll(".stl-viewer-host[data-stl]:not(.gallery-stage)").forEach(function (h) {
      if (h.id === "history-stl" || h.id === "result-stl") return;
      if (h.getAttribute("data-stl")) mountStlHost(h, { autoRotate: true });
    });
  }

  function setGalleryMode(card, mode) {
    if (!card) return;
    var host = card.querySelector(".gallery-stage");
    if (!host) return;
    host.setAttribute("data-mode", mode);
    card.querySelectorAll(".gallery-mode").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-mode") === mode);
    });
    var api = host._stageApi;
    if (api && typeof api.setMode === "function") {
      api.setMode(mode);
      return;
    }
    if (window.ForgeCADViewer && typeof window.ForgeCADViewer.setMode === "function") {
      window.ForgeCADViewer.setMode(host, mode);
      return;
    }
    if (api && typeof api.morphTo === "function") {
      api.morphTo(mode, 400);
    }
  }

  function mountGalleryStages() {
    var stages = document.querySelectorAll(".gallery-stage[data-stl]");
    if (!stages.length) return;
    var io =
      window.IntersectionObserver &&
      new IntersectionObserver(
        function (entries) {
          entries.forEach(function (en) {
            if (!en.isIntersecting) return;
            mountOneGalleryStage(en.target);
            if (io) io.unobserve(en.target);
          });
        },
        { rootMargin: "120px", threshold: 0.05 }
      );
    stages.forEach(function (host) {
      if (io) io.observe(host);
      else mountOneGalleryStage(host);
    });
  }

  function initShowcase() {
    // Mode toolbar on each gallery card (Solid / Wireframe / X-ray)
    document.addEventListener("click", function (e) {
      var modeBtn = e.target.closest && e.target.closest(".gallery-mode");
      if (modeBtn) {
        e.preventDefault();
        e.stopPropagation();
        var card = modeBtn.closest(".gallery-card");
        setGalleryMode(card, modeBtn.getAttribute("data-mode") || "solid");
        return;
      }
    });
    // Legacy drawer open only for old showcase-card buttons
    document.querySelectorAll("[data-showcase-b64], [data-showcase]").forEach(function (card) {
      card.addEventListener("click", function () {
        try {
          var item;
          var b64 = card.getAttribute("data-showcase-b64");
          if (b64) item = JSON.parse(atob(b64));
          else item = JSON.parse(card.getAttribute("data-showcase"));
          openShowcase(item);
        } catch (err) {}
      });
    });
    mountGalleryStages();
    mountHistoryStl();
    // filters
    document.querySelectorAll("[data-filter]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var f = btn.getAttribute("data-filter");
        document.querySelectorAll("[data-filter]").forEach(function (b) {
          b.classList.toggle("active", b === btn);
        });
        document.querySelectorAll("[data-tags]").forEach(function (card) {
          var tags = (card.getAttribute("data-tags") || "").split(",");
          var show = f === "all" || tags.indexOf(f) >= 0;
          card.style.display = show ? "" : "none";
        });
      });
    });
  }

  function initStudioExamples() {
    var ta = document.querySelector("#studio-prompt, textarea[name=prompt]");
    document.querySelectorAll("[data-example]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (ta) ta.value = btn.getAttribute("data-example") || "";
      });
    });
  }

  function initGalleryRemove() {
    document.addEventListener("click", function (e) {
      var btn = e.target && e.target.closest && e.target.closest(".gallery-remove");
      if (!btn) return;
      e.preventDefault();
      e.stopPropagation();
      var id = btn.getAttribute("data-gallery-id") || "";
      var title = btn.getAttribute("data-gallery-title") || id || "this design";
      if (!id) return;
      if (
        !window.confirm(
          "Remove “" + title + "” from Gallery?\n\nThis only hides it from the Gallery list — STL files stay on disk."
        )
      ) {
        return;
      }
      var card = btn.closest(".gallery-card");
      if (card) card.classList.add("is-removing");
      fetch("/api/gallery/remove", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ id: id }),
      })
        .then(function (r) {
          return r.json().then(function (d) {
            return { ok: r.ok, d: d };
          });
        })
        .then(function (res) {
          if (res.d && res.d.ok) {
            if (card && card.parentNode) card.parentNode.removeChild(card);
            else location.reload();
          } else {
            if (card) card.classList.remove("is-removing");
            alert((res.d && res.d.error) || "Could not remove from gallery.");
          }
        })
        .catch(function () {
          if (card) card.classList.remove("is-removing");
          alert("Could not remove from gallery (network error).");
        });
    });
  }

  function initGalleryHistoryNav() {
    // Click card body / title area → same page as History. Never steal 3D, toolbar, downloads, remove.
    document.addEventListener("click", function (e) {
      var t = e.target;
      if (!t || !t.closest) return;
      if (
        t.closest(".gallery-remove") ||
        t.closest(".gallery-toolbar") ||
        t.closest(".gallery-mode") ||
        t.closest(".gallery-actions") ||
        t.closest(".gallery-act") ||
        t.closest("canvas") ||
        t.closest(".stl-viewer-host") ||
        t.closest(".gallery-viewer")
      ) {
        return;
      }
      var card = t.closest(".gallery-card[data-history-href]");
      if (!card) return;
      // Prefer explicit title link (browser handles it)
      if (t.closest("a.gallery-card-link")) return;
      var href = card.getAttribute("data-history-href");
      if (!href) return;
      // Body / padding / tags click
      if (t.closest(".sc-body") || t === card) {
        e.preventDefault();
        location.href = href;
      }
    });
  }

  function initViewerToolbar(resultRoot) {
    var tb = document.getElementById("result-toolbar");
    var host = document.getElementById("result-stl");
    if (!tb || !host) return;
    tb.addEventListener("click", function (e) {
      var axesBtn = e.target.closest("button[data-axes]");
      if (axesBtn) {
        e.preventDefault();
        var on = !axesBtn.classList.contains("active");
        axesBtn.classList.toggle("active", on);
        if (window.ForgeCADViewer && window.ForgeCADViewer.setAxes) {
          window.ForgeCADViewer.setAxes(host, on);
        }
        return;
      }
      var btn = e.target.closest("button[data-mode]");
      if (!btn) return;
      tb.querySelectorAll("button[data-mode]").forEach(function (b) {
        b.classList.toggle("active", b === btn);
      });
      host.dataset.mode = btn.getAttribute("data-mode");
      if (window.ForgeCADViewer) {
        window.ForgeCADViewer.setMode(host, host.dataset.mode);
      }
    });
  }

  /* ---------- init ---------- */
  document.addEventListener("DOMContentLoaded", function () {
    wireDetails(document);
    collectGallery(document);
    initHeroCarousel();
    initDemoTabs();
    initShowcase();
    initStudioExamples();
    initGalleryRemove();
    initGalleryHistoryNav();
    initViewerToolbar();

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
      var row = t.closest && t.closest(".board-row");
      if (row && row.dataset.runId) {
        e.preventDefault();
        var next = row.dataset.runId;
        if (next === boardFocus && document.getElementById("board-activity") &&
            document.getElementById("board-activity").dataset.ready === "1") {
          // re-click selected: still force refresh so user can recover stuck state
        }
        boardFocus = next;
        document.querySelectorAll(".board-row").forEach(function (el) {
          el.classList.toggle("is-selected", el.dataset.runId === boardFocus);
        });
        activityCache = { rid: "", hash: "", html: "" };
        var act = document.getElementById("board-activity");
        if (act) act.dataset.ready = "0";
        loadActivity(boardFocus, { force: true, silent: false });
      }
    });

    if (document.getElementById("live-root")) pollStatus();
    if (document.getElementById("result-root")) pollResult();
    if (document.getElementById("board-runs") || window.__FORGECAD_BOARD__) {
      var params = new URLSearchParams(location.search);
      if (params.get("run")) boardFocus = params.get("run");
      updateActOrderLabel();
      var actEl = document.getElementById("board-activity");
      if (actEl) actEl.addEventListener("scroll", onActivityScroll, { passive: true });
      document.addEventListener("click", function (e) {
        var t = e.target;
        if (!t || !t.closest) return;
        var chip = t.closest("[data-act-filter]");
        if (chip) {
          e.preventDefault();
          actFilter = chip.getAttribute("data-act-filter") || "all";
          document.querySelectorAll("[data-act-filter]").forEach(function (c) {
            c.classList.toggle("is-active", c === chip);
          });
          if (activityCache.steps && activityCache.rid) {
            activityCache.hash = "";
            renderActivity(activityCache.rid, activityCache.steps, []);
          }
          return;
        }
        if (t.closest("#board-act-order")) {
          e.preventDefault();
          actOrderNewest = !actOrderNewest;
          try {
            sessionStorage.setItem("ts_board_act_order", actOrderNewest ? "newest" : "oldest");
          } catch (err) { /* ignore */ }
          updateActOrderLabel();
          actUserScrolled = false;
          actFollowLive = true;
          if (activityCache.steps && activityCache.rid) {
            activityCache.hash = "";
            renderActivity(activityCache.rid, activityCache.steps, []);
          }
          return;
        }
        if (t.closest("#board-act-latest") || t.closest("#board-jump-latest")) {
          e.preventDefault();
          scrollActivityToEdge("latest");
          return;
        }
        if (t.closest("#board-act-oldest")) {
          e.preventDefault();
          scrollActivityToEdge("oldest");
        }
      });
      pollBoard();
    }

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

  window.ForgeCADUI = {
    expandAll: expandAll,
    showLightbox: showLb,
    collectGallery: collectGallery,
    openShowcase: openShowcase,
  };
})();
