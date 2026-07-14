/**
 * ForgeCADStage — cinematic marketing 3D engine.
 * Three.js r128 globals via CDN.
 *
 * Design goals (peak / Vizcom-class):
 *  - ONE source of truth for object orientation (a pivot group yaw). Idle auto-spin, user drag,
 *    and scroll-scrub never fight each other.
 *  - Per-object bounding-sphere auto-framing + a tuned 3/4 hero camera so impeller/lamp/gear all
 *    read beautifully without hand-tuned numbers.
 *  - Cinematic lighting: procedural studio environment map (PMREM) + ACES filmic tone mapping.
 *  - Soft radial contact-shadow floor instead of a "lab" grid.
 *  - Copper wireframe edges; smooth damped OrbitControls drag.
 *
 * Public API (unchanged): mount / setMode / morphTo / setProgress / pulse / flashFail /
 * setAutoRotate / unmount, exposed as ForgeCADStage and ForgeCADViewer.
 */
(function (global) {
  "use strict";

  var CDN = {
    three: "https://cdn.jsdelivr.net/npm/three@0.128.0/build/three.min.js",
    stl: "https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/loaders/STLLoader.js",
    orbit: "https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/controls/OrbitControls.js",
  };

  var COPPER = 0xe8a04a;
  var METAL = 0xc8d0dc;
  var loading = null;
  var instances = new WeakMap();

  function loadScript(src) {
    return new Promise(function (resolve, reject) {
      if (document.querySelector('script[src="' + src + '"]')) {
        resolve();
        return;
      }
      var s = document.createElement("script");
      s.src = src;
      s.async = true;
      s.onload = function () {
        resolve();
      };
      s.onerror = function () {
        reject(new Error("Failed to load " + src));
      };
      document.head.appendChild(s);
    });
  }

  function ensureThree() {
    if (global.THREE && global.THREE.STLLoader && global.THREE.OrbitControls) {
      return Promise.resolve();
    }
    if (loading) return loading;
    loading = loadScript(CDN.three)
      .then(function () {
        return loadScript(CDN.stl);
      })
      .then(function () {
        return loadScript(CDN.orbit);
      })
      .catch(function (e) {
        loading = null;
        throw e;
      });
    return loading;
  }

  /* Procedural studio environment: a soft vertical gradient with a bright soft "key" bloom near the
     top. PMREM-filtered into an env map so metal picks up gradient reflections (no external HDRI). */
  function makeEnvTexture(THREE) {
    var c = document.createElement("canvas");
    c.width = 512;
    c.height = 256;
    var ctx = c.getContext("2d");
    var g = ctx.createLinearGradient(0, 0, 0, 256);
    g.addColorStop(0.0, "#20262f"); // upper sky-ish
    g.addColorStop(0.42, "#0e1218");
    g.addColorStop(1.0, "#05070a"); // floor-dark
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 512, 256);
    // soft key light bloom (warm) upper-right
    var kr = ctx.createRadialGradient(360, 54, 8, 360, 54, 150);
    kr.addColorStop(0, "rgba(255,225,180,0.85)");
    kr.addColorStop(1, "rgba(255,225,180,0)");
    ctx.fillStyle = kr;
    ctx.fillRect(0, 0, 512, 256);
    // cool fill glow upper-left
    var fr = ctx.createRadialGradient(150, 70, 8, 150, 70, 170);
    fr.addColorStop(0, "rgba(150,180,255,0.35)");
    fr.addColorStop(1, "rgba(150,180,255,0)");
    ctx.fillStyle = fr;
    ctx.fillRect(0, 0, 512, 256);
    var tex = new THREE.CanvasTexture(c);
    tex.mapping = THREE.EquirectangularReflectionMapping;
    tex.encoding = THREE.sRGBEncoding;
    return tex;
  }

  /* Soft radial contact shadow as a floor plane texture (dark center → transparent edge). */
  function makeShadowTexture(THREE) {
    var c = document.createElement("canvas");
    c.width = 256;
    c.height = 256;
    var ctx = c.getContext("2d");
    var g = ctx.createRadialGradient(128, 128, 4, 128, 128, 126);
    g.addColorStop(0, "rgba(0,0,0,0.55)");
    g.addColorStop(0.55, "rgba(0,0,0,0.28)");
    g.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 256, 256);
    var tex = new THREE.CanvasTexture(c);
    tex.encoding = THREE.sRGBEncoding;
    return tex;
  }

  function disposeInstance(inst) {
    if (!inst) return;
    if (inst.raf) cancelAnimationFrame(inst.raf);
    if (inst.ro) inst.ro.disconnect();
    if (inst.renderer) {
      inst.renderer.dispose();
      if (inst.renderer.domElement && inst.renderer.domElement.parentNode) {
        inst.renderer.domElement.parentNode.removeChild(inst.renderer.domElement);
      }
    }
    if (inst.mesh) {
      if (inst.mesh.geometry) inst.mesh.geometry.dispose();
      if (inst.mesh.material) inst.mesh.material.dispose();
    }
    if (inst.wireMesh) {
      if (inst.wireMesh.geometry) inst.wireMesh.geometry.dispose();
      if (inst.wireMesh.material) inst.wireMesh.material.dispose();
    }
    if (inst.floor) {
      if (inst.floor.geometry) inst.floor.geometry.dispose();
      if (inst.floor.material) {
        if (inst.floor.material.map) inst.floor.material.map.dispose();
        inst.floor.material.dispose();
      }
    }
    if (inst.envTex) inst.envTex.dispose();
    if (inst.envRT) inst.envRT.dispose();
    if (inst.controls) inst.controls.dispose();
  }

  // t = 0 wireframe … 1 solid. Single visual function for every state.
  function applyVisual(inst, mode, t) {
    if (t == null) {
      t = mode === "solid" ? 1 : mode === "xray" ? 0.45 : 0;
    }
    t = Math.max(0, Math.min(1, t));
    inst.blend = t;
    if (inst.mesh && inst.mesh.material) {
      var sm = inst.mesh.material;
      sm.transparent = true;
      sm.opacity = 0.12 + t * 0.88;
      sm.color.setHex(t > 0.5 ? METAL : 0x8a9099);
      sm.metalness = 0.55 + t * 0.35;
      sm.roughness = 0.42 - t * 0.16;
      sm.envMapIntensity = 0.55 + t * 0.65;
      sm.needsUpdate = true;
      inst.mesh.visible = t > 0.04;
    }
    if (inst.wireMesh && inst.wireMesh.material) {
      var wm = inst.wireMesh.material;
      wm.transparent = true;
      wm.opacity = (1 - t) * 0.95;
      wm.color.setHex(COPPER);
      wm.needsUpdate = true;
      inst.wireMesh.visible = t < 0.96;
    }
    if (inst.floor && inst.floor.material) {
      inst.floor.material.opacity = 0.35 + t * 0.4;
    }
    if (mode === "xray" && inst.mesh && inst.mesh.material) {
      inst.mesh.material.opacity = 0.3;
      inst.mesh.material.color.setHex(0x2ee6c5);
      inst.mesh.material.envMapIntensity = 0.4;
      inst.mesh.visible = true;
      if (inst.wireMesh) {
        inst.wireMesh.material.opacity = 0.4;
        inst.wireMesh.visible = true;
      }
    }
  }

  // Position the camera at a flattering 3/4 hero angle that fits the object's bounding sphere.
  function frameObject(inst, THREE) {
    var cam = inst.camera;
    var r = inst.radius || 60;
    var center = inst.center || new THREE.Vector3(0, r, 0);
    var fov = (cam.fov * Math.PI) / 180;
    var dist = (r / Math.sin(fov / 2)) * 1.15;
    // 3/4 hero direction: front-right, slightly above.
    var dir = new THREE.Vector3(0.82, 0.52, 1).normalize();
    inst.camHome = center.clone().add(dir.multiplyScalar(dist));
    inst.camDist = dist;
    cam.position.copy(inst.camHome);
    cam.near = Math.max(0.1, dist / 100);
    cam.far = dist * 12;
    cam.updateProjectionMatrix();
    if (inst.controls) {
      inst.controls.target.copy(center);
      inst.controls.minDistance = dist * 0.5;
      inst.controls.maxDistance = dist * 2.4;
      inst.controls.update();
    }
  }

  function mount(container, opts) {
    opts = opts || {};
    if (!container) return Promise.reject(new Error("no container"));
    var url = opts.url;
    if (!url) return Promise.reject(new Error("no stl url"));

    disposeInstance(instances.get(container));
    container.innerHTML = '<div class="stl-viewer-loading">Loading wireframe…</div>';
    container.classList.add("stl-viewer-host", "stage-host");

    return ensureThree().then(function () {
      var THREE = global.THREE;
      var w = container.clientWidth || 640;
      var h = container.clientHeight || 420;

      var scene = new THREE.Scene();
      scene.background = new THREE.Color(0x06080b);
      scene.fog = new THREE.Fog(0x06080b, 260, 620);

      var camera = new THREE.PerspectiveCamera(38, w / h, 0.1, 5000);
      camera.position.set(120, 90, 150);

      var renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      renderer.setSize(w, h);
      renderer.outputEncoding = THREE.sRGBEncoding;
      renderer.toneMapping = THREE.ACESFilmicToneMapping;
      renderer.toneMappingExposure = 1.08;
      container.innerHTML = "";
      container.appendChild(renderer.domElement);

      // Procedural studio environment (PMREM) for metal reflections.
      var envTex = makeEnvTexture(THREE);
      var envRT = null;
      try {
        var pmrem = new THREE.PMREMGenerator(renderer);
        pmrem.compileEquirectangularShader();
        envRT = pmrem.fromEquirectangular(envTex);
        scene.environment = envRT.texture;
        pmrem.dispose();
      } catch (e) {
        scene.environment = envTex; // graceful fallback
      }

      // Soft directional key + cool fill + copper rim (support the env, don't dominate).
      var amb = new THREE.AmbientLight(0xffffff, 0.18);
      scene.add(amb);
      var key = new THREE.DirectionalLight(0xffe6c2, 0.85);
      key.position.set(90, 150, 80);
      scene.add(key);
      var fill = new THREE.DirectionalLight(0x8fb0ff, 0.3);
      fill.position.set(-100, 50, -80);
      scene.add(fill);
      var rim = new THREE.DirectionalLight(COPPER, 0.35);
      rim.position.set(-30, -20, -120);
      scene.add(rim);

      // Pivot group: the ONE thing that carries object yaw.
      var pivot = new THREE.Group();
      scene.add(pivot);

      // Soft contact-shadow floor.
      var shadowTex = makeShadowTexture(THREE);
      var floorMat = new THREE.MeshBasicMaterial({
        map: shadowTex,
        transparent: true,
        opacity: 0.5,
        depthWrite: false,
      });
      var floor = new THREE.Mesh(new THREE.PlaneGeometry(1, 1), floorMat);
      floor.rotation.x = -Math.PI / 2;
      floor.position.y = 0.02;
      scene.add(floor);

      var controls = new THREE.OrbitControls(camera, renderer.domElement);
      controls.enableDamping = true;
      controls.dampingFactor = 0.08;
      controls.autoRotate = false; // we drive idle spin via the pivot, not the camera
      controls.enablePan = false;
      controls.rotateSpeed = 0.85;

      var inst = {
        scene: scene,
        camera: camera,
        renderer: renderer,
        controls: controls,
        pivot: pivot,
        floor: floor,
        mesh: null,
        wireMesh: null,
        envTex: envTex,
        envRT: envRT,
        mode: opts.mode || "wireframe",
        blend: opts.mode === "solid" ? 1 : 0,
        progress: 0,
        radius: 60,
        center: new THREE.Vector3(0, 60, 0),
        yaw: 0,
        autoSpin: opts.autoRotate !== false,
        spinSpeed: (opts.autoRotateSpeed != null ? opts.autoRotateSpeed : 1) * 0.16, // rad/s
        userDragging: false,
        scrubUntil: 0,
        lastT: performance.now(),
        raf: 0,
        ro: null,
      };
      instances.set(container, inst);

      controls.addEventListener("start", function () {
        inst.userDragging = true;
        container.classList.add("is-dragging");
      });
      controls.addEventListener("end", function () {
        inst.userDragging = false;
        container.classList.remove("is-dragging");
      });

      function animate() {
        inst.raf = requestAnimationFrame(animate);
        var now = performance.now();
        var dt = Math.min(0.05, (now - inst.lastT) / 1000);
        inst.lastT = now;
        var scrubbing = now < inst.scrubUntil;
        // Single yaw source: idle auto-spin only when not dragging and not scrubbing.
        if (inst.autoSpin && !inst.userDragging && !scrubbing) {
          inst.yaw += inst.spinSpeed * dt;
        }
        inst.pivot.rotation.y = inst.yaw;
        controls.update();
        renderer.render(scene, camera);
      }
      animate();

      function onResize() {
        var nw = container.clientWidth || w;
        var nh = container.clientHeight || h;
        camera.aspect = nw / nh;
        camera.updateProjectionMatrix();
        renderer.setSize(nw, nh);
      }
      if (typeof ResizeObserver !== "undefined") {
        inst.ro = new ResizeObserver(onResize);
        inst.ro.observe(container);
      }

      return new Promise(function (resolve, reject) {
        var loader = new THREE.STLLoader();
        loader.load(
          url,
          function (geometry) {
            geometry.computeVertexNormals();
            geometry.center();
            geometry.computeBoundingBox();
            var size = new THREE.Vector3();
            geometry.boundingBox.getSize(size);
            var maxDim = Math.max(size.x, size.y, size.z) || 1;
            var scale = 100 / maxDim;
            geometry.scale(scale, scale, scale);
            geometry.computeBoundingBox();
            geometry.computeBoundingSphere();

            var bs = geometry.boundingSphere;
            var bbMin = geometry.boundingBox.min;
            var height = geometry.boundingBox.max.y - bbMin.y;

            var solidMat = new THREE.MeshStandardMaterial({
              color: METAL,
              metalness: 0.75,
              roughness: 0.34,
              envMapIntensity: 0.9,
              transparent: true,
              opacity: 1,
            });
            var mesh = new THREE.Mesh(geometry, solidMat);
            // sit the object on the floor (min.y -> 0) inside the pivot
            mesh.position.y = -bbMin.y;
            pivot.add(mesh);
            inst.mesh = mesh;

            // XYZ axes at part origin — only after mesh exists (opts.axes defaults false)
            var axisLen = Math.max(bs.radius * 0.55, maxDim * scale * 0.25, 12);
            var axes = new THREE.AxesHelper(axisLen);
            axes.position.set(0, 0, 0); // mesh-local origin (bbox center after geometry.center())
            axes.visible = opts.axes === true;
            mesh.add(axes);
            inst.axes = axes;
            inst.showAxes = opts.axes === true;

            // Copper edge wireframe overlay (cleaner than material.wireframe).
            var edges = new THREE.EdgesGeometry(geometry, 24);
            var wireMat = new THREE.LineBasicMaterial({
              color: COPPER,
              transparent: true,
              opacity: 0.92,
            });
            var wireMesh = new THREE.LineSegments(edges, wireMat);
            wireMesh.position.copy(mesh.position);
            pivot.add(wireMesh);
            inst.wireMesh = wireMesh;

            // Framing: object center sits at (0, height/2, 0) after floor placement.
            inst.radius = bs.radius;
            inst.center = new THREE.Vector3(0, height * 0.5, 0);

            // Size the contact shadow to the footprint.
            var foot = Math.max(size.x, size.z) * scale * 1.9;
            floor.scale.set(foot, foot, 1);

            frameObject(inst, THREE);
            applyVisual(inst, inst.mode);

            container.classList.add("stage-ready");
            if (typeof opts.onReady === "function") opts.onReady(inst);
            resolve(apiFor(container, inst));
          },
          undefined,
          function (err) {
            container.innerHTML =
              '<div class="stl-viewer-error">3D unavailable. Check network / STL path.</div>';
            reject(err);
          }
        );
      });
    });
  }

  function apiFor(container, inst) {
    var THREE = global.THREE;
    return {
      container: container,
      setMode: function (mode) {
        inst.mode = mode || "solid";
        if (mode === "wireframe") applyVisual(inst, mode, 0);
        else if (mode === "solid") applyVisual(inst, mode, 1);
        else applyVisual(inst, mode);
      },
      morphTo: function (mode, duration) {
        duration = duration || 900;
        var from = inst.blend != null ? inst.blend : 0;
        var to = mode === "solid" ? 1 : mode === "wireframe" ? 0 : 0.45;
        var start = performance.now();
        inst.mode = mode;
        function step(now) {
          var u = Math.min(1, (now - start) / duration);
          var e = u < 0.5 ? 2 * u * u : 1 - Math.pow(-2 * u + 2, 2) / 2;
          applyVisual(inst, mode, from + (to - from) * e);
          if (u < 1) requestAnimationFrame(step);
        }
        requestAnimationFrame(step);
      },
      // Scroll-scrubbed driver: 0 = wireframe hero … 1 = solid + gentle camera dolly.
      // Owns the object yaw while scrubbing so idle-spin never fights the scroll.
      setProgress: function (p) {
        p = Math.max(0, Math.min(1, p));
        inst.progress = p;
        applyVisual(inst, p > 0.55 ? "solid" : "wireframe", p);
        inst.scrubUntil = performance.now() + 260; // pause idle spin briefly after each scrub
        if (!inst.userDragging) {
          // one continuous quarter-turn across the whole story
          inst.yaw = p * Math.PI * 0.5;
          if (inst.camHome && inst.controls) {
            // subtle dolly-in + lift as it solidifies
            var dir = inst.camHome.clone().sub(inst.controls.target).normalize();
            var d = inst.camDist * (1.06 - p * 0.16);
            var pos = inst.controls.target.clone().add(dir.multiplyScalar(d));
            pos.y += p * inst.radius * 0.12;
            inst.camera.position.copy(pos);
          }
        }
      },
      pulse: function () {
        if (!inst.mesh) return;
        var m = inst.mesh.material;
        m.emissive = m.emissive || new THREE.Color(0x000000);
        m.emissive.setHex(COPPER);
        m.emissiveIntensity = 0.4;
        setTimeout(function () {
          m.emissiveIntensity = 0;
        }, 420);
      },
      flashFail: function () {
        if (!inst.mesh) return;
        var m = inst.mesh.material;
        var c = m.color.getHex();
        m.color.setHex(0xfb7185);
        m.emissive = m.emissive || new THREE.Color(0x000000);
        m.emissive.setHex(0xfb7185);
        m.emissiveIntensity = 0.3;
        setTimeout(function () {
          m.color.setHex(c);
          m.emissiveIntensity = 0;
          applyVisual(inst, inst.mode, inst.blend);
        }, 520);
      },
      setAutoRotate: function (on) {
        inst.autoSpin = !!on;
      },
      setAxes: function (on) {
        // Axes only exist as children of the mesh — never invent an empty origin gizmo.
        inst.showAxes = !!on;
        if (inst.axes) {
          inst.axes.visible = !!on && !!inst.mesh;
        }
      },
      resetView: function () {
        if (global.THREE) frameObject(inst, global.THREE);
      },
      unmount: function () {
        unmount(container);
      },
    };
  }

  function setMode(container, mode) {
    var inst = instances.get(container);
    if (!inst) return;
    apiFor(container, inst).setMode(mode);
  }

  function unmount(container) {
    disposeInstance(instances.get(container));
    instances.delete(container);
    if (container) {
      container.innerHTML = "";
      container.classList.remove("stage-ready", "is-dragging");
    }
  }

  function legacyMount(container, opts) {
    return mount(container, opts).then(function (api) {
      return api;
    });
  }

  function setAxes(container, on) {
    var inst = instances.get(container);
    if (!inst) return;
    apiFor(container, inst).setAxes(on);
  }

  global.ForgeCADStage = {
    mount: mount,
    setMode: setMode,
    setAxes: setAxes,
    unmount: unmount,
  };
  global.ForgeCADViewer = {
    mount: legacyMount,
    setMode: setMode,
    setAxes: setAxes,
    unmount: unmount,
  };
})(typeof window !== "undefined" ? window : this);
