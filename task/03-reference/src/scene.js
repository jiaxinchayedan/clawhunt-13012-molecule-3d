/*
 * 乙醇球棍模型 · 场景脚本
 *
 * 零构建的经典脚本：依赖全局 THREE（vendor/three.min.js，r149）与 SCENE_DATA（src/scene-data.js）。
 * 坐标单位即 nm：原子位置直接取自 SCENE_DATA，不做二次换算。
 * 渲染按需触发（交互、镜头过渡、窗口变化），没有常驻的动画循环。
 */
(function () {
  'use strict';

  var T = window.THREE;
  var DATA = window.SCENE_DATA;

  var stage = document.getElementById('stage');
  var canvas = document.getElementById('scene');
  var reticle = document.getElementById('reticle');
  var resetButton = document.getElementById('reset');
  var fallback = document.getElementById('fallback');

  /* 影棚规范：取值与 01-brief/需求原文.md 的「影棚规范」表逐项一致。 */
  var STUDIO = {
    exposure: 1.08,
    hemi: { sky: 0xffffff, ground: 0xd6cfc2, intensity: 0.55 },
    sun: { color: 0xfff6e8, intensity: 2.0, position: [-0.07, 2.51, 1.67] },
    shadow: { mapSize: 1024, span: 0.7, near: 2.0, far: 4.5, bias: -0.0004, normalBias: 0.002 },
    env: { sigma: 0.04, sky: 0xcfc9bd, key: 0xfff6e8, keyGain: 2.2, rim: 0xdbeafe, floor: 0x8f887d },
    atom: { roughness: 0.32, clearcoat: 0.8, clearcoatRoughness: 0.18, envMapIntensity: 1.0, segments: [40, 28] },
    bond: { roughness: 0.36, clearcoat: 0.6, clearcoatRoughness: 0.25, envMapIntensity: 0.9, radius: 0.008, radialSegments: 24, heightSegments: 2, overlap: 0.3 },
    ground: { opacity: 0.26, size: 6 },
    accent: 0xe11d48,
    emissiveIntensity: 0.12,
    pixelRatioMax: 2
  };

  /* 交互与镜头过渡：取值与「版式规范」表里的镜头过渡一行一致。 */
  var MOTION = {
    rotate: 0.008,      // 弧度 / 像素
    zoom: 0.0012,       // 每单位滚轮 delta 的指数系数
    focusMs: 260,       // 点选后的镜头推近时长
    focusZoom: 0.8,     // 点选后距离乘以该系数，取消选中时除回去
    dragSlop: 4         // 像素；超过即算拖拽，不触发点选
  };

  function clamp(v, lo, hi) { return Math.min(hi, Math.max(lo, v)); }
  function deg2rad(d) { return d * Math.PI / 180; }
  function rad2deg(r) { return r * 180 / Math.PI; }
  function lerp(a, b, k) { return a + (b - a) * k; }
  function easeOutCubic(k) { return 1 - Math.pow(1 - k, 3); }

  function showFallback(message) {
    if (fallback) {
      fallback.textContent = message;
      fallback.hidden = false;
    }
    window.__MOLECULE__ = null;
  }

  function boot() {
    if (!T || !DATA) {
      showFallback('渲染库或场景数据未能加载，分子模型无法显示。');
      return;
    }

    var renderer;
    try {
      renderer = new T.WebGLRenderer({ canvas: canvas, antialias: true, alpha: true });
    } catch (err) {
      showFallback('当前浏览器无法创建 WebGL 上下文，分子模型无法显示。');
      return;
    }

    /* r149 默认是 legacy 颜色管线：十六进制颜色按原值当作线性量用。
       这里切到「sRGB 十六进制 → 线性工作空间 → sRGB 输出」，颜色才与图例一致。 */
    T.ColorManagement.legacyMode = false;
    renderer.outputEncoding = T.sRGBEncoding;
    renderer.toneMapping = T.ACESFilmicToneMapping;
    renderer.toneMappingExposure = STUDIO.exposure;
    renderer.physicallyCorrectLights = true;
    renderer.shadowMap.enabled = true;
    renderer.shadowMap.type = T.PCFSoftShadowMap;
    renderer.setClearColor(0x000000, 0);

    var scene = new T.Scene();
    var CAM = DATA.camera;
    var camera = new T.PerspectiveCamera(CAM.fov_deg, 1, 0.05, 12);

    /* ---- 质心、地面高度、相机目标点：都由数据算出 ---- */
    var nAtoms = DATA.atoms.length;
    var centroid = new T.Vector3();
    DATA.atoms.forEach(function (a) { centroid.x += a.x; centroid.y += a.y; centroid.z += a.z; });
    centroid.multiplyScalar(1 / nAtoms);

    var atomById = {};
    DATA.atoms.forEach(function (a) { atomById[a.id] = a; });
    var atomIndex = {};
    DATA.atoms.forEach(function (a, i) { atomIndex[a.id] = i; });

    var lowest = Infinity;
    DATA.atoms.forEach(function (a) {
      lowest = Math.min(lowest, a.y - DATA.elements[a.element].radius_nm);
    });
    var groundY = lowest - CAM.ground_clearance_nm;
    // 目标点在质心与「质心正下方的地面点」之间：分子与它的地面投影整体居中。
    var target = new T.Vector3(
      centroid.x,
      centroid.y - (centroid.y - groundY) * CAM.target_to_ground[0] / CAM.target_to_ground[1],
      centroid.z
    );

    /* ---- 程序化影棚环境：只放几块 MeshBasicMaterial 面板，经 PMREM 变成 scene.environment ---- */
    function buildEnvironment() {
      var env = new T.Scene();
      env.background = new T.Color(STUDIO.env.sky);

      var sunDir = new T.Vector3(
        STUDIO.sun.position[0] - centroid.x,
        STUDIO.sun.position[1] - centroid.y,
        STUDIO.sun.position[2] - centroid.z
      ).normalize();
      var keyMaterial = new T.MeshBasicMaterial({ color: STUDIO.env.key, side: T.DoubleSide });
      keyMaterial.color.multiplyScalar(STUDIO.env.keyGain);
      var key = new T.Mesh(new T.PlaneGeometry(26, 26), keyMaterial);
      key.position.copy(sunDir).multiplyScalar(15);
      key.lookAt(0, 0, 0);
      env.add(key);

      var rim = new T.Mesh(
        new T.PlaneGeometry(20, 14),
        new T.MeshBasicMaterial({ color: STUDIO.env.rim, side: T.DoubleSide })
      );
      rim.position.set(-sunDir.z * 13 - sunDir.x * 4, 5, sunDir.x * 13 - sunDir.z * 4);
      rim.lookAt(0, 0, 0);
      env.add(rim);

      var floor = new T.Mesh(
        new T.PlaneGeometry(40, 40),
        new T.MeshBasicMaterial({ color: STUDIO.env.floor, side: T.DoubleSide })
      );
      floor.rotation.x = -Math.PI / 2;
      floor.position.y = -6;
      env.add(floor);

      var pmrem = new T.PMREMGenerator(renderer);
      var envTarget = pmrem.fromScene(env, STUDIO.env.sigma);
      pmrem.dispose();
      env.traverse(function (o) {
        if (o.isMesh) {
          o.geometry.dispose();
          o.material.dispose();
        }
      });
      return envTarget.texture;
    }
    scene.environment = buildEnvironment();

    /* ---- 灯：一盏半球光 + 一盏平行光 ---- */
    var hemi = new T.HemisphereLight(STUDIO.hemi.sky, STUDIO.hemi.ground, STUDIO.hemi.intensity);
    var sun = new T.DirectionalLight(STUDIO.sun.color, STUDIO.sun.intensity);
    sun.position.set(STUDIO.sun.position[0], STUDIO.sun.position[1], STUDIO.sun.position[2]);
    sun.target.position.copy(centroid);
    sun.castShadow = true;
    sun.shadow.mapSize.set(STUDIO.shadow.mapSize, STUDIO.shadow.mapSize);
    sun.shadow.camera.left = -STUDIO.shadow.span;
    sun.shadow.camera.right = STUDIO.shadow.span;
    sun.shadow.camera.top = STUDIO.shadow.span;
    sun.shadow.camera.bottom = -STUDIO.shadow.span;
    sun.shadow.camera.near = STUDIO.shadow.near;
    sun.shadow.camera.far = STUDIO.shadow.far;
    sun.shadow.camera.updateProjectionMatrix();
    sun.shadow.bias = STUDIO.shadow.bias;
    sun.shadow.normalBias = STUDIO.shadow.normalBias;
    scene.add(hemi, sun, sun.target);

    /* ---- 原子：每个原子一个 SphereGeometry ---- */
    var atomMeshes = DATA.atoms.map(function (a) {
      var el = DATA.elements[a.element];
      var material = new T.MeshPhysicalMaterial({
        color: el.color,
        roughness: STUDIO.atom.roughness,
        metalness: 0,
        clearcoat: STUDIO.atom.clearcoat,
        clearcoatRoughness: STUDIO.atom.clearcoatRoughness,
        envMapIntensity: STUDIO.atom.envMapIntensity
      });
      var mesh = new T.Mesh(new T.SphereGeometry(el.radius_nm, STUDIO.atom.segments[0], STUDIO.atom.segments[1]), material);
      mesh.name = a.id;
      mesh.position.set(a.x, a.y, a.z);
      mesh.castShadow = true;
      mesh.receiveShadow = true;
      mesh.userData = { kind: 'atom', atomId: a.id, element: a.element };
      scene.add(mesh);
      return mesh;
    });
    var meshById = {};
    atomMeshes.forEach(function (m) { meshById[m.userData.atomId] = m; });

    /* ---- 键：每根键一根 CylinderGeometry，顶点色从 atom_a 的元素色渐变到 atom_b 的元素色 ---- */
    var bondMaterial = new T.MeshPhysicalMaterial({
      vertexColors: true,
      roughness: STUDIO.bond.roughness,
      metalness: 0,
      clearcoat: STUDIO.bond.clearcoat,
      clearcoatRoughness: STUDIO.bond.clearcoatRoughness,
      envMapIntensity: STUDIO.bond.envMapIntensity
    });
    var up = new T.Vector3(0, 1, 0);
    var bondMeshes = DATA.bonds.map(function (b) {
      var pa = meshById[b.a].position;
      var pb = meshById[b.b].position;
      var ra = DATA.elements[atomById[b.a].element].radius_nm;
      var rb = DATA.elements[atomById[b.b].element].radius_nm;
      var length = pa.distanceTo(pb);
      var overlap = Math.min(ra, rb) * STUDIO.bond.overlap;
      var height = length - ra - rb + 2 * overlap;
      var geometry = new T.CylinderGeometry(
        STUDIO.bond.radius, STUDIO.bond.radius, height,
        STUDIO.bond.radialSegments, STUDIO.bond.heightSegments, false
      );
      var colorA = new T.Color(DATA.elements[atomById[b.a].element].color);
      var colorB = new T.Color(DATA.elements[atomById[b.b].element].color);
      var colorMid = colorA.clone().lerp(colorB, 0.5);
      var position = geometry.attributes.position;
      var colors = new Float32Array(position.count * 3);
      for (var i = 0; i < position.count; i++) {
        var y = position.getY(i);
        var c = y > height / 4 ? colorA : (y < -height / 4 ? colorB : colorMid);
        colors[i * 3] = c.r;
        colors[i * 3 + 1] = c.g;
        colors[i * 3 + 2] = c.b;
      }
      geometry.setAttribute('color', new T.BufferAttribute(colors, 3));
      var mesh = new T.Mesh(geometry, bondMaterial);
      mesh.name = b.a + '-' + b.b;
      mesh.position.copy(pa).add(pb).multiplyScalar(0.5);
      // 局部 +y 指向 atom_a：柱顶是 atom_a 的颜色，柱底是 atom_b 的颜色。
      mesh.quaternion.setFromUnitVectors(up, pa.clone().sub(pb).normalize());
      mesh.castShadow = true;
      mesh.receiveShadow = true;
      mesh.userData = { kind: 'bond', atomA: b.a, atomB: b.b };
      scene.add(mesh);
      return mesh;
    });

    /* ---- 地面：只接阴影 ---- */
    var ground = new T.Mesh(
      new T.PlaneGeometry(STUDIO.ground.size, STUDIO.ground.size),
      new T.ShadowMaterial({ opacity: STUDIO.ground.opacity })
    );
    ground.name = 'ground';
    ground.rotation.x = -Math.PI / 2;
    ground.position.set(centroid.x, groundY, centroid.z);
    ground.receiveShadow = true;
    ground.userData = { kind: 'ground' };
    scene.add(ground);

    /* ---- 轨道相机：方位角、俯仰角、距离、目标点 ---- */
    var cam = {
      az: CAM.azimuth_deg,
      el: CAM.elevation_deg,
      dist: CAM.distance_nm,
      target: target.clone()
    };

    function applyCamera() {
      var az = deg2rad(cam.az);
      var el = deg2rad(cam.el);
      camera.position.set(
        cam.target.x + cam.dist * Math.cos(el) * Math.sin(az),
        cam.target.y + cam.dist * Math.sin(el),
        cam.target.z + cam.dist * Math.cos(el) * Math.cos(az)
      );
      camera.lookAt(cam.target);
      camera.updateMatrixWorld(true);
    }

    var unitPx = 1; // 视口的 u（px），取景环的留白用

    function projectAtom(atomId) {
      var mesh = meshById[atomId];
      var view = mesh.position.clone().applyMatrix4(camera.matrixWorldInverse);
      var ndc = mesh.position.clone().project(camera);
      var rect = canvas.getBoundingClientRect();
      var depth = -view.z;
      var pxPerNm = (rect.height / 2) / (Math.tan(deg2rad(camera.fov) / 2) * depth);
      return {
        x: rect.left + (ndc.x * 0.5 + 0.5) * rect.width,
        y: rect.top + (-ndc.y * 0.5 + 0.5) * rect.height,
        radius: DATA.elements[mesh.userData.element].radius_nm * pxPerNm,
        visible: depth > camera.near && ndc.z < 1 && Math.abs(ndc.x) < 1.05 && Math.abs(ndc.y) < 1.05
      };
    }

    function updateReticle() {
      if (!state.selected) {
        reticle.style.opacity = '0';
        return;
      }
      var p = projectAtom(state.selected);
      if (!p.visible) {
        reticle.style.opacity = '0';
        return;
      }
      var outer = p.radius * 1.22 + 9 * unitPx;
      reticle.style.width = (2 * outer).toFixed(2) + 'px';
      reticle.style.height = (2 * outer).toFixed(2) + 'px';
      reticle.style.transform = 'translate(' + (p.x - stage.getBoundingClientRect().left - outer).toFixed(2) + 'px,' +
        (p.y - stage.getBoundingClientRect().top - outer).toFixed(2) + 'px)';
      reticle.style.opacity = '1';
    }

    function render() {
      renderer.render(scene, camera);
      updateReticle();
    }

    /* ---- 镜头过渡（点选推近、取消拉回、复位） ---- */
    var reduceMotion = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    var tween = null;
    var rafPending = false;

    function stepTween(now) {
      if (!tween) {
        rafPending = false;
        return;
      }
      var k = tween.ms > 0 ? clamp((now - tween.t0) / tween.ms, 0, 1) : 1;
      var e = easeOutCubic(k);
      cam.az = lerp(tween.from.az, tween.to.az, e);
      cam.el = lerp(tween.from.el, tween.to.el, e);
      cam.dist = lerp(tween.from.dist, tween.to.dist, e);
      cam.target.lerpVectors(tween.from.target, tween.to.target, e);
      applyCamera();
      render();
      if (k < 1) {
        window.requestAnimationFrame(stepTween);
      } else {
        tween = null;
        rafPending = false;
        render();
      }
    }

    function startTween(to, ms) {
      tween = {
        from: { az: cam.az, el: cam.el, dist: cam.dist, target: cam.target.clone() },
        to: { az: to.az, el: to.el, dist: to.dist, target: to.target.clone() },
        t0: window.performance.now(),
        ms: reduceMotion ? 0 : ms
      };
      if (!rafPending) {
        rafPending = true;
        window.requestAnimationFrame(stepTween);
      }
    }

    function cancelTween() {
      tween = null;
    }

    /* ---- 选中状态、面板、图例 ---- */
    var state = { selected: null, focused: false };

    var elElement = document.getElementById('ro-element');
    var elId = document.getElementById('ro-id');
    var elX = document.getElementById('ro-x');
    var elY = document.getElementById('ro-y');
    var elZ = document.getElementById('ro-z');
    var bondCells = Array.prototype.slice.call(document.getElementById('ro-bonds').children);

    function updatePanel() {
      var a = state.selected ? atomById[state.selected] : null;
      if (a) {
        elElement.textContent = a.element + ' · ' + DATA.elements[a.element].name;
        elId.textContent = a.id;
        elX.textContent = a.x.toFixed(4);
        elY.textContent = a.y.toFixed(4);
        elZ.textContent = a.z.toFixed(4);
      } else {
        elElement.textContent = '—';
        elId.textContent = '—';
        elX.textContent = '—';
        elY.textContent = '—';
        elZ.textContent = '—';
      }
      var list = a ? DATA.bonds.filter(function (b) { return b.a === a.id || b.b === a.id; }) : [];
      bondCells.forEach(function (cell, i) {
        var b = list[i];
        cell.textContent = b ? b.a + '–' + b.b + ' ' + b.length_nm.toFixed(4) : '—';
      });
    }

    function updateHighlight() {
      atomMeshes.forEach(function (m) {
        var on = m.userData.atomId === state.selected;
        m.material.emissive.setHex(on ? STUDIO.accent : 0x000000);
        m.material.emissiveIntensity = on ? STUDIO.emissiveIntensity : 1;
      });
    }

    function select(atomId) {
      var next = atomId && atomById[atomId] ? atomId : null;
      if (next === state.selected) {
        return;
      }
      state.selected = next;
      updatePanel();
      updateHighlight();
      var to = { az: cam.az, el: cam.el, dist: cam.dist, target: cam.target };
      if (next && !state.focused) {
        to.dist = clamp(cam.dist * MOTION.focusZoom, CAM.distance_min_nm, CAM.distance_max_nm);
        state.focused = true;
        startTween(to, MOTION.focusMs);
      } else if (!next && state.focused) {
        to.dist = clamp(cam.dist / MOTION.focusZoom, CAM.distance_min_nm, CAM.distance_max_nm);
        state.focused = false;
        startTween(to, MOTION.focusMs);
      } else {
        render();
      }
    }

    function resetAll() {
      state.selected = null;
      state.focused = false;
      updatePanel();
      updateHighlight();
      // 方位角可能绕了几圈：先归到离默认方位最近的那一圈再过渡
      var turns = Math.round((cam.az - CAM.azimuth_deg) / 360);
      cam.az -= turns * 360;
      startTween({ az: CAM.azimuth_deg, el: CAM.elevation_deg, dist: CAM.distance_nm, target: target }, MOTION.focusMs);
    }

    function buildLegend() {
      var counts = {};
      DATA.atoms.forEach(function (a) { counts[a.element] = (counts[a.element] || 0) + 1; });
      var root = document.documentElement;
      var list = document.getElementById('legend-list');
      Object.keys(DATA.elements).forEach(function (symbol) {
        var el = DATA.elements[symbol];
        var cssName = '--cpk-' + symbol.toLowerCase();
        root.style.setProperty(cssName, el.color);
        var item = document.createElement('li');
        item.className = 'legend-item';
        item.setAttribute('data-element', symbol);
        var swatch = document.createElement('span');
        swatch.className = 'swatch';
        swatch.setAttribute('data-element', symbol);
        swatch.style.background = 'var(' + cssName + ')';
        var sym = document.createElement('span');
        sym.className = 'legend-symbol';
        sym.textContent = symbol;
        var name = document.createElement('span');
        name.className = 'legend-name';
        name.textContent = el.name;
        var count = document.createElement('span');
        count.className = 'legend-count num';
        count.textContent = '×' + (counts[symbol] || 0);
        item.appendChild(swatch);
        item.appendChild(sym);
        item.appendChild(name);
        item.appendChild(count);
        list.appendChild(item);
      });
      document.getElementById('count-atoms').textContent = String(DATA.atoms.length);
      document.getElementById('count-bonds').textContent = String(DATA.bonds.length);
    }

    /* ---- 拾取：只对九个原子球求交 ---- */
    var raycaster = new T.Raycaster();
    var ndc = new T.Vector2();

    function pickAt(clientX, clientY) {
      var rect = canvas.getBoundingClientRect();
      ndc.set(((clientX - rect.left) / rect.width) * 2 - 1, -((clientY - rect.top) / rect.height) * 2 + 1);
      raycaster.setFromCamera(ndc, camera);
      var hits = raycaster.intersectObjects(atomMeshes, false);
      select(hits.length ? hits[0].object.userData.atomId : null);
    }

    /* ---- 交互：拖拽旋转、滚轮缩放、点选、键盘 ---- */
    var drag = null;

    canvas.addEventListener('pointerdown', function (e) {
      if (e.button !== 0) {
        return;
      }
      drag = { id: e.pointerId, x0: e.clientX, y0: e.clientY, az0: cam.az, el0: cam.el, moved: false };
      try { canvas.setPointerCapture(e.pointerId); } catch (err) { /* 合成事件没有可捕获的指针 */ }
      canvas.classList.add('is-dragging');
    });

    window.addEventListener('pointermove', function (e) {
      if (!drag || e.pointerId !== drag.id) {
        return;
      }
      var dx = e.clientX - drag.x0;
      var dy = e.clientY - drag.y0;
      if (!drag.moved && Math.sqrt(dx * dx + dy * dy) > MOTION.dragSlop) {
        drag.moved = true;
      }
      if (!drag.moved) {
        return;
      }
      cancelTween();
      cam.az = drag.az0 - rad2deg(dx * MOTION.rotate);
      cam.el = clamp(drag.el0 + rad2deg(dy * MOTION.rotate), CAM.elevation_min_deg, CAM.elevation_max_deg);
      applyCamera();
      render();
    });

    function endDrag(e) {
      if (!drag || e.pointerId !== drag.id) {
        return;
      }
      var wasDrag = drag.moved;
      drag = null;
      canvas.classList.remove('is-dragging');
      if (!wasDrag && e.type === 'pointerup') {
        pickAt(e.clientX, e.clientY);
      }
    }
    window.addEventListener('pointerup', endDrag);
    window.addEventListener('pointercancel', endDrag);

    canvas.addEventListener('wheel', function (e) {
      e.preventDefault();
      var delta = e.deltaY;
      if (e.deltaMode === 1) { delta *= 16; } else if (e.deltaMode === 2) { delta *= 400; }
      cancelTween();
      cam.dist = clamp(cam.dist * Math.exp(delta * MOTION.zoom), CAM.distance_min_nm, CAM.distance_max_nm);
      applyCamera();
      render();
    }, { passive: false });

    stage.addEventListener('dblclick', function () { resetAll(); });
    resetButton.addEventListener('click', function () { resetAll(); });

    window.addEventListener('keydown', function (e) {
      if (e.altKey || e.ctrlKey || e.metaKey) {
        return;
      }
      if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
        var n = DATA.atoms.length;
        var step = e.key === 'ArrowRight' ? 1 : -1;
        var i = state.selected ? atomIndex[state.selected] : (step > 0 ? -1 : 0);
        select(DATA.atoms[(i + step + n) % n].id);
        e.preventDefault();
      } else if (e.key === 'Escape') {
        select(null);
      }
    });

    /* ---- 尺寸 ---- */
    function resize() {
      // 用舞台的实际 CSS 尺寸（可能是小数），后备缓冲按「CSS 尺寸 × 像素比」向下取整。
      var box = stage.getBoundingClientRect();
      var w = box.width;
      var h = box.height;
      if (w <= 0 || h <= 0) {
        return;
      }
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, STUDIO.pixelRatioMax));
      renderer.setSize(w, h, false);
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      unitPx = Math.max(0.5, Math.min(window.innerWidth, window.innerHeight) / 1080);
      applyCamera();
      render();
    }
    window.addEventListener('resize', resize);

    /* ---- 只读调试句柄：check.py 读真实相机、网格与材质，不读页面自报的状态 ---- */
    // whenIdle 只等镜头过渡结束；它不替页面补渲染，页面有没有在交互里渲染由判定脚本自己看。
    function whenIdle() {
      return new Promise(function (resolve) {
        (function wait() {
          if (tween || rafPending) {
            window.setTimeout(wait, 16);
            return;
          }
          resolve(true);
        })();
      });
    }

    buildLegend();
    updatePanel();
    updateHighlight();
    resize();

    window.__MOLECULE__ = {
      THREE: T,
      data: DATA,
      renderer: renderer,
      scene: scene,
      camera: camera,
      atoms: atomMeshes,
      bonds: bondMeshes,
      ground: ground,
      hemi: hemi,
      sun: sun,
      studio: STUDIO,
      motion: MOTION,
      whenIdle: whenIdle
    };
  }

  boot();
})();
