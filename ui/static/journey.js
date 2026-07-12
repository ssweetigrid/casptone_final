/**
 * ForgeCAD Journey v10.1 — one part, built under oath.
 * Steps: Write → Plan → Build → Verify → Handoff.
 * The real solid is HIDDEN until Handoff, where it reveals via a scroll-scrubbed
 * wireframe → solid morph. Differentiators are fused into the copy (no banner).
 * The hero is the true first screen — Write arms itself only when scrolled into view.
 * Returning to the top and dwelling auto-loads the next generation.
 */
(function () {
  "use strict";

  var reduced =
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  var STEPS = ["write", "plan", "build", "verify", "handoff"];
  var SEALS = [
    "Plan holds", "Host builds", "Alive volume", "Watertight",
    "One body", "Clean mate", "Right size", "Proof sealed",
  ];
  var HOLD_MS = 950;
  var HOLD_MS_REDUCED = 420;
  var DWELL_MS = 3500; // return-to-top dwell before auto-loading the next part

  var state = {
    episodes: [], epIndex: 0, api: null, active: null,
    committed: false, storySeen: false,
    typeTimer: null, planTimer: null, sealTimer: null,
    commitTimer: null, pressTimer: null, dwellTimer: null,
    sealIdx: -1, failDone: false,
    revealed: {}, writeLockUntil: 0, codeCache: {},
    facet: "model", wireManual: false, scrubRAF: false,
  };

  function $(s, r) { return (r || document).querySelector(s); }
  function $all(s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); }
  function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }
  function assetUrl(rel) {
    if (!rel) return "";
    return rel.indexOf("/asset") === 0 ? rel : "/asset?path=" + encodeURIComponent(rel.replace(/^\//, ""));
  }
  function imgUrl(rel) { return rel ? "/render?path=" + encodeURIComponent(rel.replace(/^\//, "")) : ""; }
  function currentEp() { return state.episodes[state.epIndex] || state.episodes[0] || {}; }

  function clearComposerTimers() {
    if (state.commitTimer) { clearTimeout(state.commitTimer); state.commitTimer = null; }
    if (state.pressTimer) { clearTimeout(state.pressTimer); state.pressTimer = null; }
  }

  function loadEpisodes() {
    var el = $("#journey-episodes-data");
    if (el && el.textContent) {
      try { state.episodes = JSON.parse(el.textContent); return Promise.resolve(state.episodes); } catch (e) {}
    }
    return Promise.resolve((state.episodes = []));
  }

  /* ---------- rail ---------- */
  function setRail(id) {
    $all("[data-step-nav]").forEach(function (n) {
      var cid = n.getAttribute("data-step-nav");
      var idx = STEPS.indexOf(cid), cur = STEPS.indexOf(id);
      n.classList.toggle("is-active", cid === id);
      n.classList.toggle("is-done", idx >= 0 && cur >= 0 && idx < cur);
    });
  }

  /* ---------- composer (Write) ---------- */
  function typewriter(text, el, onDone) {
    if (!el) { if (onDone) onDone(); return; }
    if (state.typeTimer) clearTimeout(state.typeTimer);
    el.value = "";
    if (reduced) {
      el.value = text;
      var s0 = $("#jv-enter"); if (s0) s0.classList.add("is-ready");
      if (onDone) onDone();
      return;
    }
    var i = 0;
    (function tick() {
      el.value = text.slice(0, i); i++;
      if (i <= text.length) state.typeTimer = setTimeout(tick, 26);
      else { var send = $("#jv-enter"); if (send) send.classList.add("is-ready"); if (onDone) onDone(); }
    })();
  }

  function pressEnter() {
    var send = $("#jv-enter");
    if (send && !reduced) {
      send.classList.add("is-firing");
      setTimeout(function () { if (send) send.classList.remove("is-firing"); }, 260);
    }
    commitWrite();
  }

  function scheduleAutoCommit() {
    if (state.committed || state.storySeen) return; // once the story's been seen, the dwell owns the top
    clearComposerTimers();
    state.commitTimer = setTimeout(function () {
      state.commitTimer = null;
      if (state.committed || state.active !== "write") return;
      pressEnter();
    }, reduced ? HOLD_MS_REDUCED : HOLD_MS);
  }

  function commitWrite() {
    if (state.committed) return;
    state.committed = true;
    clearComposerTimers();
    state.writeLockUntil = (typeof performance !== "undefined" ? performance.now() : Date.now()) + 1800;
    var send = $("#jv-enter"); if (send) send.classList.remove("is-ready");
    var chip = $("#jv-chip"), ta = $("#jv-input");
    if (chip && ta) { chip.textContent = ta.value || currentEp().prompt || ""; chip.classList.add("is-on"); }
    var box = $("#jv-composer");
    if (box) { box.classList.remove("is-arriving"); box.classList.add("is-sent"); }
    setTimeout(function () { scrollToStep("plan"); }, reduced ? 60 : 480);
  }

  function armWrite() {
    var ep = currentEp();
    state.committed = false;
    clearComposerTimers();
    var send = $("#jv-enter"); if (send) send.classList.remove("is-ready", "is-firing");
    var box = $("#jv-composer");
    if (box) {
      box.classList.remove("is-sent", "is-arriving");
      void box.offsetWidth;
      box.classList.add("is-arriving");
      setTimeout(function () { if (box) box.classList.remove("is-arriving"); }, 900);
    }
    var chip = $("#jv-chip"); if (chip) chip.classList.remove("is-on");
    var imgChip = $("#jv-image-chip"); if (imgChip) imgChip.classList.remove("is-on");
    typewriter(ep.prompt || "", $("#jv-input"), scheduleAutoCommit);
  }

  /* ---------- plan stream ---------- */
  function streamPlan(lines) {
    var pre = $("#jv-plan-stream");
    if (!pre) return;
    if (state.planTimer) clearTimeout(state.planTimer);
    pre.innerHTML = "";
    var i = 0;
    (function add() {
      if (i >= lines.length) return;
      var line = document.createElement("div");
      line.className = "jv-plan-line";
      line.textContent = lines[i];
      pre.appendChild(line);
      pre.scrollTop = pre.scrollHeight;
      i++;
      state.planTimer = setTimeout(add, reduced ? 40 : 300);
    })();
  }

  /* ---------- build chamber ---------- */
  function runBuildChamber() {
    var ch = $("#jv-build-chamber");
    if (ch) ch.classList.add("is-forging");
  }

  /* ---------- verify seals ---------- */
  function buildSeals() {
    var list = $("#jv-seals");
    if (!list || list.children.length) return;
    SEALS.forEach(function (name, i) {
      var li = document.createElement("li");
      li.setAttribute("data-seal", String(i));
      li.innerHTML = '<span class="jv-seal-dot"></span><span class="jv-seal-name"></span>';
      li.querySelector(".jv-seal-name").textContent = name;
      list.appendChild(li);
    });
  }
  function animateSeals() {
    var list = $("#jv-seals");
    if (!list) return;
    if (state.sealTimer) clearTimeout(state.sealTimer);
    state.sealIdx = -1; state.failDone = false;
    list.querySelectorAll("[data-seal]").forEach(function (li) {
      li.classList.remove("is-on", "is-current", "is-fail", "is-healed");
    });
    var token = $("#jv-token"); if (token) token.classList.remove("is-on");
    (function next() {
      state.sealIdx++;
      if (state.sealIdx >= SEALS.length) { if (token) token.classList.add("is-on"); return; }
      list.querySelectorAll("[data-seal]").forEach(function (li) {
        var i = parseInt(li.getAttribute("data-seal"), 10);
        li.classList.toggle("is-on", i <= state.sealIdx);
        li.classList.toggle("is-current", i === state.sealIdx);
      });
      if (state.sealIdx === 5 && !state.failDone) {
        state.failDone = true;
        var li = list.querySelector('[data-seal="5"]');
        if (li) {
          li.classList.add("is-fail");
          setTimeout(function () { li.classList.remove("is-fail"); li.classList.add("is-healed"); }, 550);
        }
      }
      state.sealTimer = setTimeout(next, reduced ? 80 : 470);
    })();
  }

  /* ---------- handoff reveal (object appears here only) ---------- */
  function setFacet(which) {
    state.facet = which;
    $all("#jv-artifact [data-facet]").forEach(function (b) {
      b.classList.toggle("is-active", b.getAttribute("data-facet") === which);
    });
    $all("#jv-artifact [data-panel]").forEach(function (p) {
      p.classList.toggle("is-active", p.getAttribute("data-panel") === which);
    });
    if (which === "model") applyHandoffScrub(true);
  }

  function setWire(on) {
    state.wireManual = true;
    $all("#jv-wire-toggle [data-wire]").forEach(function (b) {
      b.classList.toggle("is-active", (b.getAttribute("data-wire") === "wire") === on);
    });
    if (!state.api) return;
    if (on) state.api.setMode("wireframe");
    else state.api.morphTo("solid", reduced ? 200 : 600);
  }

  // Scroll-scrubbed reveal: map the Handoff step's viewport position to wireframe→solid.
  function applyHandoffScrub(force) {
    if (state.active !== "handoff" || state.facet !== "model" || !state.api) return;
    if (state.wireManual && !force) return;
    if (reduced) { state.api.setProgress(1); return; }
    var step = document.getElementById("jv-step-handoff");
    if (!step) return;
    var vh = window.innerHeight;
    var top = step.getBoundingClientRect().top;
    var p = clamp((vh * 0.82 - top) / (vh * 0.6), 0, 1);
    if (!state.wireManual) state.api.setProgress(0.06 + p * 0.94);
    // passively reflect wire/solid on the toggle
    $all("#jv-wire-toggle [data-wire]").forEach(function (b) {
      var isWireBtn = b.getAttribute("data-wire") === "wire";
      b.classList.toggle("is-active", isWireBtn ? p < 0.5 : p >= 0.5);
    });
  }

  function loadCode(ep) {
    var codeEl = $("#jv-art-code");
    if (!codeEl) return;
    var rel = ep.cq;
    if (!rel) { codeEl.textContent = "// no script"; return; }
    if (state.codeCache[rel]) { codeEl.textContent = state.codeCache[rel]; return; }
    codeEl.textContent = "loading…";
    fetch(assetUrl(rel)).then(function (r) { return r.text(); }).then(function (t) {
      var lines = t.split("\n");
      while (lines.length && /^\s*#([ =*-]|$)/.test(lines[0])) lines.shift();
      var body = lines.join("\n").replace(/^\n+/, "") || t;
      if (body.length > 3600) body = body.slice(0, 3600) + "\n…";
      state.codeCache[rel] = body;
      codeEl.textContent = body;
    }).catch(function () { codeEl.textContent = "// unavailable"; });
  }

  function revealArtifact() {
    var ep = currentEp();
    state.wireManual = false;
    var img = $("#jv-art-img"); if (img) img.src = ep.render ? imgUrl(ep.render) : "";
    loadCode(ep);
    var ev = ep.evidence || {}, evEl = $("#jv-art-evidence");
    if (evEl) {
      var bits = [];
      if (ev.bbox) bits.push("Verified size " + ev.bbox);
      if (ev.token) bits.push("proof token " + ev.token + "…");
      evEl.textContent = bits.join("  ·  ");
    }
    var host = $("#jv-art-stage");
    if (host && window.ForgeCADStage && ep.stl) {
      var url = assetUrl(ep.stl);
      if (host._stlUrl !== url) {
        host._stlUrl = url;
        host.classList.add("is-loading");
        window.ForgeCADStage.unmount(host);
        window.ForgeCADStage
          .mount(host, { url: url, mode: "wireframe", autoRotate: true, autoRotateSpeed: 0.7 })
          .then(function (api) {
            state.api = api;
            host.classList.remove("is-loading");
            applyHandoffScrub(true);
          })
          .catch(function () { host.classList.remove("is-loading"); });
      } else if (state.api) {
        applyHandoffScrub(true);
      }
    }
    setFacet("model");
    state.storySeen = true;
  }

  /* ---------- step orchestration ---------- */
  function onStep(id) {
    if (state.active === id && id !== "write") return;
    state.active = id;
    setRail(id);
    $all(".jv-step").forEach(function (s) {
      s.classList.toggle("is-active", s.getAttribute("data-step") === id);
    });
    var activeEl = document.getElementById("jv-step-" + id);
    if (activeEl) activeEl.classList.add("is-revealed");

    if (id === "write") {
      if (typeof performance !== "undefined" && performance.now() < state.writeLockUntil) return;
      armWrite();
      return;
    }
    if (id === "plan" && !state.revealed.plan) {
      streamPlan(currentEp().plan_lines || ["title: design", "status: awaiting host verify…"]);
    }
    if (id === "build") runBuildChamber();
    if (id === "verify") animateSeals();
    if (id === "handoff") revealArtifact();
    state.revealed[id] = true;
  }

  function scrollToStep(id) {
    var el = document.getElementById("jv-step-" + id);
    if (el) el.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "start" });
  }

  /* swap to another generation silently (used by return-to-top dwell) */
  function swapEpisode() {
    if (state.episodes.length < 2) return;
    var prev = state.epIndex, n = prev;
    while (n === prev) n = Math.floor(Math.random() * state.episodes.length);
    state.epIndex = n;
    clearComposerTimers();
    state.writeLockUntil = 0;
    state.committed = false;
    state.revealed = {};
    state.storySeen = false;
    state.wireManual = false;
    state.api = null;
    var host = $("#jv-art-stage");
    if (host) { host._stlUrl = ""; window.ForgeCADStage && window.ForgeCADStage.unmount(host); }
    var label = $("#jv-episode-label"); if (label) label.textContent = currentEp().id || "";
    var pre = $("#jv-plan-stream"); if (pre) pre.innerHTML = "";
    var ch = $("#jv-build-chamber"); if (ch) ch.classList.remove("is-forging");
    var chip = $("#jv-chip"); if (chip) chip.classList.remove("is-on");
    var box = $("#jv-composer"); if (box) box.classList.remove("is-sent");
    var pulse = $("#jv-hero-swap");
    if (pulse) { pulse.classList.remove("is-on"); void pulse.offsetWidth; pulse.classList.add("is-on"); }
    // Reset the composer to a clean idle state; the new part plays when the user scrolls to Write.
    var ta = $("#jv-input"); if (ta) ta.value = "";
    state.active = null;
  }

  function observeSteps() {
    var io = new IntersectionObserver(function (entries) {
      var best = null;
      entries.forEach(function (en) {
        if (!en.isIntersecting) return;
        if (!best || en.intersectionRatio > best.intersectionRatio) best = en;
      });
      if (best) { var id = best.target.getAttribute("data-step"); if (id) onStep(id); }
    }, { threshold: [0.25, 0.45, 0.65], rootMargin: "-6% 0px -6% 0px" });
    $all(".jv-step[data-step]").forEach(function (n) { io.observe(n); });
  }

  /* scroll driver: handoff scrub + return-to-top dwell auto-rotate */
  function onScroll() {
    if (state.scrubRAF) return;
    state.scrubRAF = true;
    requestAnimationFrame(function () {
      state.scrubRAF = false;
      applyHandoffScrub(false);
      handleDwell();
    });
  }
  function handleDwell() {
    var atTop = window.scrollY < window.innerHeight * 0.55;
    if (atTop && state.storySeen) {
      if (!state.dwellTimer) {
        state.dwellTimer = setTimeout(function () {
          state.dwellTimer = null;
          if (window.scrollY < window.innerHeight * 0.55 && state.storySeen) swapEpisode();
        }, DWELL_MS);
      }
    } else if (state.dwellTimer) {
      clearTimeout(state.dwellTimer); state.dwellTimer = null;
    }
  }

  /* ---------- wiring ---------- */
  function bindComposer() {
    var enter = $("#jv-enter"), ta = $("#jv-input");
    if (enter) enter.addEventListener("click", function (e) { e.preventDefault(); pressEnter(); });
    if (ta) ta.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); pressEnter(); }
    });
    var attach = $("#jv-attach"), input = $("#jv-image"), imgChip = $("#jv-image-chip");
    if (attach && input) attach.addEventListener("click", function (e) { e.preventDefault(); input.click(); });
    if (input) input.addEventListener("change", function () {
      var f = input.files && input.files[0];
      if (f && imgChip) { imgChip.textContent = f.name; imgChip.classList.add("is-on"); }
    });
  }
  function bindArtifact() {
    $all("#jv-artifact [data-facet]").forEach(function (b) {
      b.addEventListener("click", function () { setFacet(b.getAttribute("data-facet")); });
    });
    $all("#jv-wire-toggle [data-wire]").forEach(function (b) {
      b.addEventListener("click", function () { setWire(b.getAttribute("data-wire") === "wire"); });
    });
  }
  function bindRail() {
    $all("[data-step-nav]").forEach(function (btn) {
      btn.addEventListener("click", function () { scrollToStep(btn.getAttribute("data-step-nav")); });
    });
    var hint = $("#jv-scrollhint");
    if (hint) hint.addEventListener("click", function () { scrollToStep("write"); });
  }

  function boot() {
    var root = $("#journey-root");
    if (!root) return;
    if ("scrollRestoration" in history) { try { history.scrollRestoration = "manual"; } catch (e) {} }
    root.classList.add("is-ready");
    buildSeals();
    bindComposer();
    bindArtifact();
    bindRail();
    loadEpisodes().then(function () {
      state.epIndex = 0;
      var label = $("#jv-episode-label"); if (label && currentEp().id) label.textContent = currentEp().id;
      // Start at the hero — Write arms itself only when scrolled into view.
      window.scrollTo(0, 0);
      observeSteps();
      window.addEventListener("scroll", onScroll, { passive: true });
      window.addEventListener("resize", onScroll, { passive: true });
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
