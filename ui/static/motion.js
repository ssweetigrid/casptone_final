/**
 * ForgeCAD marketing motion — GSAP ScrollTrigger when available,
 * fallback scroll listener otherwise.
 */
(function () {
  "use strict";

  var reduced =
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function loadScript(src) {
    return new Promise(function (resolve, reject) {
      if (document.querySelector('script[src="' + src + '"]')) {
        resolve();
        return;
      }
      var s = document.createElement("script");
      s.src = src;
      s.async = true;
      s.onload = resolve;
      s.onerror = reject;
      document.head.appendChild(s);
    });
  }

  function ensureGsap() {
    if (window.gsap && window.ScrollTrigger) return Promise.resolve();
    return loadScript("https://cdn.jsdelivr.net/npm/gsap@3.12.5/dist/gsap.min.js").then(
      function () {
        return loadScript(
          "https://cdn.jsdelivr.net/npm/gsap@3.12.5/dist/ScrollTrigger.min.js"
        );
      }
    );
  }

  function initHeroStage() {
    var host = document.getElementById("hero-stage");
    if (!host || !window.ForgeCADStage) return Promise.resolve(null);
    var url = host.getAttribute("data-stl");
    if (!url) return Promise.resolve(null);

    return window.ForgeCADStage.mount(host, {
      url: url,
      mode: reduced ? "solid" : "wireframe",
      autoRotate: !reduced,
      autoRotateSpeed: 1.2,
    }).then(function (api) {
      host._stageApi = api;
      // timed story if no scroll yet
      if (!reduced) {
        setTimeout(function () {
          if (host._stageApi && host._scrollP < 0.15) {
            host._stageApi.morphTo("solid", 1400);
            showHeroChrome(0.7);
          }
        }, 2200);
      } else {
        showHeroChrome(1);
      }
      return api;
    });
  }

  function showHeroChrome(p) {
    var drag = document.querySelector(".hero-drag-cue");
    var badge = document.querySelector(".hero-ok-badge");
    var ctas = document.querySelector(".mkt-hero-content .mkt-ctas");
    if (drag) drag.style.opacity = p < 0.45 ? "1" : "0.25";
    if (badge) {
      badge.classList.toggle("is-on", p > 0.55);
      badge.style.opacity = p > 0.55 ? "1" : "0";
    }
    if (ctas) ctas.style.opacity = p > 0.35 ? "1" : "0.85";
  }

  function initHeroScroll(api) {
    var pin = document.getElementById("hero-pin");
    var host = document.getElementById("hero-stage");
    if (!pin || !host) return;
    host._scrollP = 0;

    function apply(p) {
      host._scrollP = p;
      if (api && api.setProgress) api.setProgress(p);
      showHeroChrome(p);
      if (p > 0.62) {
        pin.classList.add("hero-minted");
      }
    }

    if (reduced) {
      apply(1);
      return;
    }

    if (window.gsap && window.ScrollTrigger) {
      window.gsap.registerPlugin(window.ScrollTrigger);
      window.ScrollTrigger.create({
        trigger: pin,
        start: "top top",
        end: "+=140%",
        pin: true,
        scrub: 0.65,
        onUpdate: function (self) {
          apply(self.progress);
        },
      });
    } else {
      // fallback
      function onScroll() {
        var rect = pin.getBoundingClientRect();
        var total = pin.offsetHeight - window.innerHeight;
        var scrolled = -rect.top;
        var p = total > 0 ? scrolled / total : 0;
        apply(Math.max(0, Math.min(1, p)));
      }
      window.addEventListener("scroll", onScroll, { passive: true });
      onScroll();
    }
  }

  function initCapStages() {
    var cards = document.querySelectorAll("[data-cap-stage]");
    cards.forEach(function (card, idx) {
      var host = card.querySelector(".cap-stage");
      var url = card.getAttribute("data-stl");
      if (!host || !url || !window.ForgeCADStage) return;

      var io = new IntersectionObserver(
        function (entries) {
          entries.forEach(function (en) {
            if (!en.isIntersecting || host._mounted) return;
            host._mounted = true;
            window.ForgeCADStage.mount(host, {
              url: url,
              mode: idx % 2 === 0 ? "wireframe" : "solid",
              autoRotate: true,
              autoRotateSpeed: 0.9,
            }).then(function (api) {
              host._stageApi = api;
              // gimmick per card
              var g = card.getAttribute("data-gimmick");
              if (g === "morph") {
                setTimeout(function () {
                  api.morphTo("solid", 1200);
                }, 600);
              } else if (g === "pulse") {
                setTimeout(function () {
                  api.pulse && api.pulse();
                }, 800);
              } else if (g === "failfix") {
                setTimeout(function () {
                  api.flashFail && api.flashFail();
                  setTimeout(function () {
                    api.morphTo("solid", 800);
                  }, 550);
                }, 500);
              }
            });
          });
        },
        { threshold: 0.25 }
      );
      io.observe(card);
    });
  }

  function initWorkThumbs() {
    document.querySelectorAll("[data-work-stl]").forEach(function (card) {
      var host = card.querySelector(".work-stage");
      var url = card.getAttribute("data-work-stl");
      if (!host || !url || !window.ForgeCADStage) return;
      var io = new IntersectionObserver(
        function (entries) {
          entries.forEach(function (en) {
            if (!en.isIntersecting || host._mounted) return;
            host._mounted = true;
            window.ForgeCADStage.mount(host, {
              url: url,
              mode: "wireframe",
              autoRotate: true,
              autoRotateSpeed: 0.7,
            }).then(function (api) {
              host._stageApi = api;
              card.addEventListener("mouseenter", function () {
                api.morphTo("solid", 700);
              });
              card.addEventListener("mouseleave", function () {
                api.morphTo("wireframe", 700);
              });
            });
          });
        },
        { threshold: 0.2 }
      );
      io.observe(card);
    });
  }

  function initHandoffStage() {
    var host = document.getElementById("handoff-stage");
    if (!host || !window.ForgeCADStage) return;
    var url = host.getAttribute("data-stl");
    if (!url) return;
    var io = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (en) {
          if (!en.isIntersecting || host._mounted) return;
          host._mounted = true;
          window.ForgeCADStage.mount(host, {
            url: url,
            mode: "solid",
            autoRotate: true,
          }).then(function (api) {
            host._stageApi = api;
            var pop = document.querySelector(".handoff-pop");
            if (pop) pop.classList.add("is-in");
          });
        });
      },
      { threshold: 0.3 }
    );
    io.observe(host);
  }

  function initFilmDrag() {
    var strip = document.querySelector(".film-strip-live");
    if (!strip) return;
    var isDown = false;
    var startX = 0;
    var scrollLeft = 0;
    strip.addEventListener("mousedown", function (e) {
      isDown = true;
      startX = e.pageX - strip.offsetLeft;
      scrollLeft = strip.scrollLeft;
      strip.classList.add("is-grabbing");
    });
    window.addEventListener("mouseup", function () {
      isDown = false;
      strip.classList.remove("is-grabbing");
    });
    strip.addEventListener("mousemove", function (e) {
      if (!isDown) return;
      e.preventDefault();
      var x = e.pageX - strip.offsetLeft;
      strip.scrollLeft = scrollLeft - (x - startX);
    });
  }

  function boot() {
    if (!document.querySelector(".mkt-v5")) return;
    var p = ensureGsap().catch(function () {
      return null;
    });
    p.then(function () {
      return initHeroStage();
    })
      .then(function (api) {
        initHeroScroll(api);
        initCapStages();
        initWorkThumbs();
        initHandoffStage();
        initFilmDrag();
      })
      .catch(function (e) {
        console.warn("[forgecad motion]", e);
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
