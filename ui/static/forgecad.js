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
    if (badge) {
      var label = st;
      var cls = "product-badge warn";
      if (st === "done") {
        label = "Geometry OK — needs human review";
        cls = "product-badge ok";
        if (data.review_html && /PASS \(human/.test(data.review_html)) {
          label = "PASS (human approved)";
          cls = "product-badge pass";
        }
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

    // Mount STL when available
    var viewerEl = document.getElementById("result-stl");
    if (viewerEl && window.ForgeCADViewer && (data.status === "done" || data.stl_url)) {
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
        window.ForgeCADViewer.mount(viewerEl, { url: stlUrl, mode: viewerEl.dataset.mode || "solid" });
      }
    }

    var eng = document.getElementById("result-eng-link");
    if (eng && data.run_id) {
      eng.href = "/run_detail?run_id=" + encodeURIComponent(data.run_id);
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
    var runQ = params.get("run") || root.getAttribute("data-run-id") || "";
    var url = "/api/status" + (runQ ? "?run=" + encodeURIComponent(runQ) : "");
    fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" })
      .then(function (r) {
        return r.json();
      })
      .then(function (data) {
        if (data && data.run_id) root.setAttribute("data-run-id", data.run_id);
        renderResult(data);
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
        '<p class="note">No runs yet. <a href="/studio">Start a design</a> — ' +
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
    if (meta) meta.textContent = events.length + " event(s) — newest last";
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
      '<p class="note" style="margin-top:16px">Real host-exported geometry from this ForgeCAD workspace — not mockups.</p>' +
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

  function initShowcase() {
    document.querySelectorAll("[data-showcase-b64], [data-showcase]").forEach(function (card) {
      card.addEventListener("click", function () {
        try {
          var item;
          var b64 = card.getAttribute("data-showcase-b64");
          if (b64) {
            item = JSON.parse(atob(b64));
          } else {
            item = JSON.parse(card.getAttribute("data-showcase"));
          }
          openShowcase(item);
        } catch (e) {}
      });
    });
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

  function initViewerToolbar(resultRoot) {
    var tb = document.getElementById("result-toolbar");
    var host = document.getElementById("result-stl");
    if (!tb || !host) return;
    tb.addEventListener("click", function (e) {
      var btn = e.target.closest("button[data-mode]");
      if (!btn) return;
      tb.querySelectorAll("button").forEach(function (b) {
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
        boardFocus = row.dataset.runId;
        pollBoard();
      }
    });

    if (document.getElementById("live-root")) pollStatus();
    if (document.getElementById("result-root")) pollResult();
    if (document.getElementById("board-runs") || window.__FORGECAD_BOARD__) {
      var params = new URLSearchParams(location.search);
      if (params.get("run")) boardFocus = params.get("run");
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
