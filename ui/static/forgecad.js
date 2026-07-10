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
      label.textContent = data.status || "?";
      label.className =
        "badge " +
        (data.status === "running"
          ? "live"
          : data.status === "done"
            ? "on"
            : data.status === "failed"
              ? "off"
              : "off");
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
    }
  }

  function pollStatus() {
    var root = document.getElementById("live-root");
    if (!root) return;
    if (root.dataset.terminal === "1" && root.dataset.pollOnce !== "1") return;

    fetch("/api/status", { headers: { Accept: "application/json" }, cache: "no-store" })
      .then(function (r) {
        return r.json();
      })
      .then(function (data) {
        renderStatus(data);
        if (data.status === "running") {
          setTimeout(pollStatus, 2500);
        }
      })
      .catch(function () {
        setTimeout(pollStatus, 4000);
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
    });

    if (document.getElementById("live-root")) {
      pollStatus();
    }
  });

  // export for inline handlers if needed
  window.ForgeCADUI = {
    expandAll: expandAll,
    showLightbox: showLb,
    collectGallery: collectGallery,
  };
})();
