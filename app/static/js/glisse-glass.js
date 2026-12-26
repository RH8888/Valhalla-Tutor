/*!
 * Valhalla Tutor — Glisse Liquid Glass Optical & Physics Engine (Vanilla JS)
 * Adapted from 0kzh/glisse (https://github.com/0kzh/glisse)
 * MIT License — Copyright (c) 2026 Kelvin Zhang
 *
 * Self-hosted, zero-dependency, CSP-safe port providing:
 * - Snell's Law (n=1.5) squircle bezel displacement maps (greyscale X/Y)
 * - 3-ray R/G/B chromatic dispersion SVG filters for live Chromium backdrop-filter
 * - Procedural directional SDF rim lighting (rimMap & alongRimMap + 9-slice resize)
 * - WebGL2 optical fallback shader over <canvas data-glisse-backdrop> (non-Chromium)
 * - Analytical damped-spring elastic press/drag physics & pointer specular glow
 * - Rich theme-derived ambient backdrop canvas painter (zero idle animation cost)
 * - Offscreen IntersectionObserver pause, mobile DPR/budget caps & HTMX lifecycle
 */
(function () {
  "use strict";

  var SVG_NS = "http://www.w3.org/2000/svg";
  var MARK_ATTR = "data-glisse-backdrop";
  var REFRACT_ATTR = "data-glisse-refraction";
  var VAST_AREA = 80000;
  var RIM_WIDTH = 1.22;
  var EDGE_WIDTH = 0.5;
  var GLOW = 0.31;
  var GLOW_FALL = 2.1;
  var GLOW_REACH = 7;
  var SLICED_PAST = 3;
  var SLICED_BETWEEN = 2;
  var MAX_REFRACT_DESKTOP = 8;
  var MAX_REFRACT_MOBILE = 5;

  // Authentic Glisse GLASS optics preset (from src/internal/refraction.ts)
  var GLASS_OPTS = {
    strength: 2.0,
    strengthProperty: "--lg-glass-bend",
    dispersion: 0.6,
    dispersionProperty: "--lg-glass-dispersion",
    depth: 0.3,
    maxDepth: 36,
    bezel: true,
    paintsLight: true,
  };

  // Authentic Glisse press spring feel (from src/internal/press.ts)
  var FEEL_POINTER = { grow: 6, press: [417.6, 29.2], release: [230, 23.7] };
  var FEEL_TOUCH = { grow: 15, press: [515, 27.3], release: [250, 11.8] };

  var CHANNELS = [
    "1 0 0 0 0  0 0 0 0 0  0 0 0 0 0",
    "0 0 0 0 0  0 1 0 0 0  0 0 0 0 0",
    "0 0 0 0 0  0 0 0 0 0  0 0 1 0 0",
  ];

  // Exact 256-sample Snell's Law (n=1.5) squircle bezel LUT (from src/internal/lens.ts)
  var BEZEL_LUT = (function () {
    var samples = new Float32Array(256);
    var most = 0;
    for (var i = 0; i < samples.length; i++) {
      var t = Math.max(0.004, i / (samples.length - 1));
      var surface = Math.pow(1 - Math.pow(1 - t, 4), 0.25);
      var incident = Math.atan(Math.pow(1 - t, 3) / Math.pow(surface, 3));
      var refracted = Math.asin(Math.sin(incident) / 1.5);
      var val = Math.tan(incident - refracted) * (0.6 + surface);
      samples[i] = val;
      if (val > most) most = val;
    }
    for (var j = 0; j < samples.length; j++) samples[j] = samples[j] / most;
    return samples;
  })();

  function clamp(v, lo, hi) {
    return v < lo ? lo : v > hi ? hi : v;
  }

  function isChromium() {
    return /Chrom(?:e|ium)\//.test(navigator.userAgent || "");
  }

  // MediaQueryList.matches stays live across preference and device changes.
  function mediaQuery(query) {
    try {
      return window.matchMedia && window.matchMedia(query);
    } catch (_) {
      return null;
    }
  }

  var reducedMotion = mediaQuery("(prefers-reduced-motion: reduce)");
  var reducedTransparency = mediaQuery("(prefers-reduced-transparency: reduce), (prefers-contrast: more)");
  var coarsePointer = mediaQuery("(pointer: coarse)");

  function prefersReducedMotion() {
    return Boolean(reducedMotion && reducedMotion.matches);
  }

  function prefersReducedTransparency() {
    return Boolean(reducedTransparency && reducedTransparency.matches);
  }

  function isMobileViewport() {
    return window.innerWidth < 768 || Boolean(coarsePointer && coarsePointer.matches);
  }

  function isGlobalGlassOn() {
    return document.documentElement.getAttribute("data-vt-liquid-glass") === "on";
  }

  function isRefractionFlat(el) {
    var hit = el && el.closest ? el.closest("[" + REFRACT_ATTR + "]") : null;
    return hit ? hit.getAttribute(REFRACT_ATTR) === "off" : false;
  }

  function isInPreview(el) {
    return Boolean(el && el.closest && el.closest('.vt-lg-preview-shell[data-lg-preview="on"]'));
  }

  function hasActiveSurface() {
    return isGlobalGlassOn() || Boolean(document.querySelector('.vt-lg-preview-shell[data-lg-preview="on"]'));
  }

  function getCssVar(el, name, fallback) {
    try {
      var val = getComputedStyle(el || document.documentElement).getPropertyValue(name).trim();
      return val || fallback;
    } catch (_) {
      return fallback;
    }
  }

  // ------------------------------------------------------------------
  // SVG <defs> container
  // ------------------------------------------------------------------
  var svgRoot = null;
  var svgDefs = null;

  function makeSvgEl(name, attrs) {
    var el = document.createElementNS(SVG_NS, name);
    var keys = Object.keys(attrs || {});
    for (var i = 0; i < keys.length; i++) {
      el.setAttribute(keys[i], String(attrs[keys[i]]));
    }
    return el;
  }

  function getDefs() {
    if (svgDefs && svgDefs.isConnected) return svgDefs;
    svgRoot = makeSvgEl("svg", {
      width: 0,
      height: 0,
      "aria-hidden": "true",
      "data-glisse-svg-defs": "1",
    });
    svgRoot.style.cssText = "position:absolute;width:0;height:0;overflow:hidden;pointer-events:none;";
    svgDefs = makeSvgEl("defs", {});
    svgRoot.appendChild(svgDefs);
    document.body.appendChild(svgRoot);
    return svgDefs;
  }

  // ------------------------------------------------------------------
  // SDF Geometry (exact port of edgeOf / squarer / shapeOf from lens.ts)
  // ------------------------------------------------------------------
  var CORNER_SHAPES = {
    round: 1,
    squircle: 2,
    square: Infinity,
    bevel: 0,
    scoop: -1,
    notch: -Infinity,
  };

  function squarenessOf(style) {
    var raw = (style.getPropertyValue("corner-top-left-shape") || "").trim();
    if (!raw) return 1;
    if (Object.prototype.hasOwnProperty.call(CORNER_SHAPES, raw)) return CORNER_SHAPES[raw];
    var m = /^superellipse\(\s*(.+?)\s*\)$/.exec(raw);
    if (!m) return 1;
    var kStr = m[1];
    if (kStr.indexOf("infinity") !== -1) return kStr.charAt(0) === "-" ? -Infinity : Infinity;
    var v = parseFloat(kStr);
    return isFinite(v) ? v : 1;
  }

  function shapeOf(el, style) {
    var s = style || getComputedStyle(el);
    var width = el.offsetWidth;
    var height = el.offsetHeight;
    if (!width || !height) return null;
    var corner = s.borderTopLeftRadius || "0px";
    var k = squarenessOf(s);
    var r =
      k >= 10
        ? 0
        : Math.min(
            width / 2,
            height / 2,
            corner.slice(-1) === "%"
              ? (Math.min(width, height) * parseFloat(corner)) / 100
              : parseFloat(corner) || 0
          );
    return k > 1 && r > 0
      ? { width: width, height: height, radius: r, exponent: Math.pow(2, k) }
      : { width: width, height: height, radius: r, exponent: 2 };
  }

  function squarer(x, y, radius, exponent, edge) {
    var most = Math.max(x, y);
    var across = x / most;
    var down = y / most;
    var level = most * Math.pow(Math.pow(across, exponent) + Math.pow(down, exponent), 1 / exponent);
    var nx = Math.pow(across, exponent - 1);
    var ny = Math.pow(down, exponent - 1);
    var len = Math.hypot(nx, ny) || 1;
    var slope = len / Math.pow(level / most, exponent - 1);
    var depth = radius - level;
    var eased = depth > 0 ? slope + ((1 - slope) * depth) / radius : slope;
    edge.distance = -Math.min(radius, depth / eased);
    edge.x = nx / len;
    edge.y = ny / len;
  }

  function edgeOf(x, y, hw, hh, radius, exponent, edge) {
    var qx = Math.abs(x) - hw + radius;
    var qy = Math.abs(y) - hh + radius;
    if (qx > 0 && qy > 0) {
      if (exponent === 2 || radius <= 0) {
        var len = Math.hypot(qx, qy) || 1;
        edge.distance = len - radius;
        edge.x = qx / len;
        edge.y = qy / len;
      } else {
        squarer(qx, qy, radius, exponent, edge);
      }
    } else if (qx > qy) {
      edge.distance = qx - radius;
      edge.x = 1;
      edge.y = 0;
    } else {
      edge.distance = qy - radius;
      edge.x = 0;
      edge.y = 1;
    }
  }

  function bezelAt(t) {
    var at = clamp(t, 0, 1) * (BEZEL_LUT.length - 1);
    var lo = Math.floor(at);
    var a = BEZEL_LUT[lo];
    var b = BEZEL_LUT[Math.min(lo + 1, BEZEL_LUT.length - 1)];
    return a + (b - a) * (at - lo);
  }

  function quantizeDim(n) {
    return Math.max(1, Math.round(n / 2) * 2);
  }

  function depthOf(shape, opts, style) {
    var share = opts.depth;
    if (style) {
      var raw = parseFloat(style.getPropertyValue("--lg-glass-depth"));
      if (isFinite(raw)) share = clamp(raw, 0.1, 1.0);
    }
    var d = share * Math.min(shape.width, shape.height);
    return opts.maxDepth !== undefined ? Math.min(d, opts.maxDepth) : d;
  }

  // ------------------------------------------------------------------
  // Colour parsing helper
  // ------------------------------------------------------------------
  var paletteCtx = null;
  var paletteColours = new Map();

  function getPaletteCtx() {
    if (!paletteCtx) {
      var c = document.createElement("canvas");
      c.width = c.height = 1;
      paletteCtx = c.getContext("2d", { willReadFrequently: true });
    }
    return paletteCtx;
  }

  function parseColour(colour) {
    var cached = paletteColours.get(colour);
    if (cached) return cached;
    var ctx = getPaletteCtx();
    if (!ctx) return [0, 0, 0, 0];
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = "#0000";
    ctx.fillStyle = colour || "transparent";
    ctx.fillRect(0, 0, 1, 1);
    var d = ctx.getImageData(0, 0, 1, 1).data;
    var rgba = [d[0], d[1], d[2], d[3] / 255];
    if (paletteColours.size >= 64) paletteColours.clear();
    paletteColours.set(colour, rgba);
    return rgba;
  }

  function hexToRgb(colour) {
    var rgba = parseColour(colour);
    return [rgba[0], rgba[1], rgba[2]];
  }

  function rgbaStr(rgb, a) {
    return "rgba(" + Math.round(rgb[0]) + "," + Math.round(rgb[1]) + "," + Math.round(rgb[2]) + "," + a + ")";
  }

  function mixRgb(a, b, t) {
    return [
      a[0] + (b[0] - a[0]) * t,
      a[1] + (b[1] - a[1]) * t,
      a[2] + (b[2] - a[2]) * t,
    ];
  }

  // ------------------------------------------------------------------
  // Ambient Refractive Backdrop Painter (stationary, zero scroll thrash)
  // ------------------------------------------------------------------
  var lastBackdropKey = "";
  var scrollUntil = 0;
  var scrollCalmTimer = 0;
  var scrollFitFrame = 0;
  var pendingRefractEls = new Set();
  var scanRaf = 0;

  function isAchromaticRgb(rgb) {
    return Math.max(rgb[0], rgb[1], rgb[2]) - Math.min(rgb[0], rgb[1], rgb[2]) < 20;
  }

  function paintBackdropCanvas() {
    var canvas = document.getElementById("vt-glisse-backdrop");
    if (!canvas || canvas.tagName !== "CANVAS") return;
    if (!isGlobalGlassOn() || prefersReducedTransparency()) {
      lastBackdropKey = "";
      return;
    }

    var w = Math.max(1, window.innerWidth);
    var h = Math.max(1, window.innerHeight);
    var isDark = document.documentElement.getAttribute("data-theme") === "dark";
    var accentHex = getCssVar(document.documentElement, "--accent", isDark ? "#3b82f6" : "#4f46e5");
    var canvasHex = getCssVar(document.documentElement, "--bg-canvas", isDark ? "#09090b" : "#f5f5f7");
    var c2Hex = getCssVar(document.documentElement, "--chart-2", isDark ? "#34d399" : "#0f766e");
    var c3Hex = getCssVar(document.documentElement, "--chart-3", isDark ? "#38bdf8" : "#0284c7");
    var c4Hex = getCssVar(document.documentElement, "--chart-4", isDark ? "#fbbf24" : "#d97706");

    var dpr = isMobileViewport() ? 1 : Math.min(window.devicePixelRatio || 1, 1.5);
    var key = [w, h, dpr, isDark, canvasHex, accentHex, c2Hex, c3Hex, c4Hex].join("|");
    if (key === lastBackdropKey) return;
    lastBackdropKey = key;

    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    var ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    var base = hexToRgb(canvasHex);
    var acc = hexToRgb(accentHex);
    var c2 = hexToRgb(c2Hex);
    var c3 = hexToRgb(c3Hex);
    var c4 = hexToRgb(c4Hex);
    var mono = isAchromaticRgb(acc) && isAchromaticRgb(c2);

    if (mono) {
      // Architectural monochrome silver/graphite light planes for Pure B&W / Clean Mono
      var mGrad = ctx.createLinearGradient(0, 0, w, h);
      if (isDark) {
        mGrad.addColorStop(0, "rgb(18,18,20)");
        mGrad.addColorStop(0.5, "rgb(8,8,10)");
        mGrad.addColorStop(1, "rgb(22,22,26)");
      } else {
        mGrad.addColorStop(0, "rgb(242,242,245)");
        mGrad.addColorStop(0.48, "rgb(252,252,254)");
        mGrad.addColorStop(1, "rgb(232,232,236)");
      }
      ctx.fillStyle = mGrad;
      ctx.fillRect(0, 0, w, h);

      var cones = isDark
        ? [
            { x: w * 0.18, y: h * 0.16, r: Math.max(w, h) * 0.45, c: [220, 220, 228], a: 0.16 },
            { x: w * 0.84, y: h * 0.28, r: Math.max(w, h) * 0.42, c: [180, 180, 190], a: 0.14 },
            { x: w * 0.52, y: h * 0.82, r: Math.max(w, h) * 0.46, c: [240, 240, 245], a: 0.10 },
          ]
        : [
            { x: w * 0.16, y: h * 0.14, r: Math.max(w, h) * 0.46, c: [90, 90, 98], a: 0.12 },
            { x: w * 0.86, y: h * 0.26, r: Math.max(w, h) * 0.40, c: [110, 110, 118], a: 0.10 },
            { x: w * 0.54, y: h * 0.82, r: Math.max(w, h) * 0.44, c: [70, 70, 76], a: 0.09 },
          ];
      for (var mi = 0; mi < cones.length; mi++) {
        var mc = cones[mi];
        var mrg = ctx.createRadialGradient(mc.x, mc.y, 0, mc.x, mc.y, mc.r);
        mrg.addColorStop(0, rgbaStr(mc.c, mc.a));
        mrg.addColorStop(0.55, rgbaStr(mc.c, mc.a * 0.3));
        mrg.addColorStop(1, rgbaStr(mc.c, 0));
        ctx.fillStyle = mrg;
        ctx.fillRect(0, 0, w, h);
      }

      // Sculpted folded monochrome ribbon arcs for crisp bevel refraction
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(-w * 0.1, h * 0.34);
      ctx.bezierCurveTo(w * 0.24, h * 0.08, w * 0.56, h * 0.58, w * 1.12, h * 0.22);
      ctx.lineTo(w * 1.12, h * 0.46);
      ctx.bezierCurveTo(w * 0.58, h * 0.78, w * 0.22, h * 0.26, -w * 0.1, h * 0.56);
      ctx.closePath();
      var mrGrad = ctx.createLinearGradient(0, h * 0.1, w, h * 0.6);
      if (isDark) {
        mrGrad.addColorStop(0, "rgba(255,255,255,0.16)");
        mrGrad.addColorStop(0.5, "rgba(180,180,190,0.08)");
        mrGrad.addColorStop(1, "rgba(255,255,255,0.12)");
      } else {
        mrGrad.addColorStop(0, "rgba(24,24,28,0.14)");
        mrGrad.addColorStop(0.5, "rgba(90,90,98,0.06)");
        mrGrad.addColorStop(1, "rgba(24,24,28,0.12)");
      }
      ctx.fillStyle = mrGrad;
      ctx.fill();

      ctx.beginPath();
      ctx.moveTo(-w * 0.1, h * 0.34);
      ctx.bezierCurveTo(w * 0.24, h * 0.08, w * 0.56, h * 0.58, w * 1.12, h * 0.22);
      ctx.strokeStyle = isDark ? "rgba(255,255,255,0.22)" : "rgba(0,0,0,0.14)";
      ctx.lineWidth = 1.5;
      ctx.stroke();
      ctx.restore();
      return;
    }

    // 1. Base field
    var bgGrad = ctx.createLinearGradient(0, 0, w, h);
    if (isDark) {
      bgGrad.addColorStop(0, rgbaStr(mixRgb(base, acc, 0.14), 1));
      bgGrad.addColorStop(0.5, rgbaStr(base, 1));
      bgGrad.addColorStop(1, rgbaStr(mixRgb(base, c3, 0.12), 1));
    } else {
      bgGrad.addColorStop(0, rgbaStr(mixRgb(base, c3, 0.16), 1));
      bgGrad.addColorStop(0.45, rgbaStr(mixRgb(base, [255, 255, 255], 0.45), 1));
      bgGrad.addColorStop(1, rgbaStr(mixRgb(base, acc, 0.14), 1));
    }
    ctx.fillStyle = bgGrad;
    ctx.fillRect(0, 0, w, h);

    // 2. Soft Sonoma/Tahoe-inspired luminous colour fields
    var orbs = isDark
      ? [
          { x: w * 0.16, y: h * 0.12, r: Math.max(w, h) * 0.46, col: acc, a: 0.48 },
          { x: w * 0.85, y: h * 0.22, r: Math.max(w, h) * 0.44, col: c3, a: 0.38 },
          { x: w * 0.72, y: h * 0.88, r: Math.max(w, h) * 0.48, col: c2, a: 0.28 },
          { x: w * 0.22, y: h * 0.84, r: Math.max(w, h) * 0.36, col: c4, a: 0.20 },
        ]
      : [
          { x: w * 0.14, y: h * 0.10, r: Math.max(w, h) * 0.48, col: acc, a: 0.42 },
          { x: w * 0.86, y: h * 0.18, r: Math.max(w, h) * 0.44, col: c3, a: 0.40 },
          { x: w * 0.68, y: h * 0.90, r: Math.max(w, h) * 0.46, col: c2, a: 0.30 },
          { x: w * 0.24, y: h * 0.86, r: Math.max(w, h) * 0.38, col: c4, a: 0.22 },
        ];

    for (var i = 0; i < orbs.length; i++) {
      var o = orbs[i];
      var rg = ctx.createRadialGradient(o.x, o.y, 0, o.x, o.y, o.r);
      rg.addColorStop(0, rgbaStr(o.col, o.a));
      rg.addColorStop(0.55, rgbaStr(o.col, o.a * 0.32));
      rg.addColorStop(1, rgbaStr(o.col, 0));
      ctx.fillStyle = rg;
      ctx.fillRect(0, 0, w, h);
    }

    // 3. Sculpted optical ribbon arcs (gives curved glass rims crisp edges to refract!)
    ctx.save();
    var ribbonA = isDark ? 0.28 : 0.34;
    ctx.beginPath();
    ctx.moveTo(-w * 0.1, h * 0.34);
    ctx.bezierCurveTo(w * 0.24, h * 0.08, w * 0.56, h * 0.58, w * 1.12, h * 0.22);
    ctx.lineTo(w * 1.12, h * 0.46);
    ctx.bezierCurveTo(w * 0.58, h * 0.78, w * 0.22, h * 0.26, -w * 0.1, h * 0.56);
    ctx.closePath();
    var rGrad1 = ctx.createLinearGradient(0, h * 0.1, w, h * 0.6);
    rGrad1.addColorStop(0, rgbaStr(acc, ribbonA * 1.25));
    rGrad1.addColorStop(0.5, rgbaStr(c3, ribbonA));
    rGrad1.addColorStop(1, rgbaStr(c2, ribbonA * 0.9));
    ctx.fillStyle = rGrad1;
    ctx.fill();

    // Subtle crisp crest edge along top of ribbon for unmistakable prism bending
    ctx.beginPath();
    ctx.moveTo(-w * 0.1, h * 0.34);
    ctx.bezierCurveTo(w * 0.24, h * 0.08, w * 0.56, h * 0.58, w * 1.12, h * 0.22);
    ctx.strokeStyle = isDark ? "rgba(255,255,255,0.14)" : "rgba(255,255,255,0.56)";
    ctx.lineWidth = 1.5;
    ctx.stroke();

    // Secondary lower translucent caustic wave
    ctx.beginPath();
    ctx.moveTo(-w * 0.08, h * 0.88);
    ctx.bezierCurveTo(w * 0.32, h * 0.64, w * 0.64, h * 1.04, w * 1.1, h * 0.72);
    ctx.lineTo(w * 1.1, h * 1.08);
    ctx.lineTo(-w * 0.08, h * 1.08);
    ctx.closePath();
    var rGrad2 = ctx.createLinearGradient(0, h * 0.68, w, h);
    rGrad2.addColorStop(0, rgbaStr(c4, isDark ? 0.14 : 0.16));
    rGrad2.addColorStop(0.5, rgbaStr(c2, isDark ? 0.16 : 0.18));
    rGrad2.addColorStop(1, rgbaStr(acc, isDark ? 0.22 : 0.20));
    ctx.fillStyle = rGrad2;
    ctx.fill();
    ctx.restore();
  }

  // ------------------------------------------------------------------
  // Displacement Maps + Chromatic Dispersion SVG Filter (from lens.ts)
  // ------------------------------------------------------------------
  var lensMapCache = new Map();
  var filterCache = new Map();
  var filterSeq = 0;

  function buildLensMaps(shape, opts, density) {
    var width = shape.width;
    var height = shape.height;
    var hw = width / 2;
    var hh = height / 2;
    var radius = clamp(shape.radius, 0, Math.min(hw, hh));
    var exponent = shape.exponent || 2;
    var depth = depthOf(shape, opts);
    var round = clamp(Math.max(radius, depth), 0, Math.min(hw, hh));

    var cols = Math.max(1, Math.round(width * density));
    var rows = Math.max(1, Math.round(height * density));
    var canvas = document.createElement("canvas");
    canvas.width = cols;
    canvas.height = rows;
    var ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    // Both displacement fields are opaque. Pack them into R and G so the
    // compositor can sample one image for both axes on every scroll frame.
    var pull = ctx.createImageData(cols, rows);
    var mask = ctx.createImageData(cols, rows);
    var pullData = pull.data;
    var maskData = mask.data;

    // Between the rounded ends, each row has a constant vertical pull
    // and no horizontal pull. Copy the first full RGBA pixel across it.
    var start = Math.ceil(round * cols / width);
    var end = cols - start;
    var planes = [pullData, maskData].map(function (data) {
      return new Uint32Array(data.buffer, data.byteOffset, cols * rows);
    });
    var edge = { distance: 0, x: 0, y: 0 };

    // The mask and horizontal pull mirror across the midline. Compute the
    // vertical pull with the opposite sign before rounding (neutral is 128).
    for (var row = 0; row < rows; row++) {
      var y = ((row + 0.5) / rows) * height - hh;
      var mirrorRow = rows - 1 - row;
      // Fractional DPR can put opposite samples on different sides of a
      // rounding boundary. Evaluate those rows independently for exact parity.
      var mirrorY = ((mirrorRow + 0.5) / rows) * height - hh;
      if (mirrorY !== -y) mirrorRow = row;
      if (mirrorRow < row) continue;
      for (var col = 0; col < cols; col++) {
        var x = ((col + 0.5) / cols) * width - hw;
        var idx = (row * cols + col) * 4;
        edgeOf(x, y, hw, hh, radius, exponent, edge);
        var eDist = edge.distance;
        var dIn = Math.max(0, -eDist);
        var amount = dIn > 0 && dIn < depth ? bezelAt(dIn / depth) : 0;
        var px = 0;
        var py = 0;
        if (amount > 0) {
          var qx = Math.abs(x) - hw + round;
          var qy = Math.abs(y) - hh + round;
          if (qx > 0 && qy > 0) {
            var most = Math.max(qx, qy);
            var tx = exponent === 2 ? qx : Math.pow(qx / most, exponent - 1);
            var ty = exponent === 2 ? qy : Math.pow(qy / most, exponent - 1);
            var ln = Math.hypot(tx, ty) || 1;
            px = ((x < 0 ? -1 : 1) * tx) / ln;
            py = ((y < 0 ? -1 : 1) * ty) / ln;
          } else if (qx > qy) {
            px = x < 0 ? -1 : 1;
          } else {
            py = y < 0 ? -1 : 1;
          }
        }
        var gx = Math.round((0.5 - 0.5 * px * amount) * 255);
        var gy = Math.round((0.5 - 0.5 * py * amount) * 255);
        pullData[idx] = gx;
        pullData[idx + 1] = gy;
        pullData[idx + 2] = 128;
        pullData[idx + 3] = 255;
        var bendsAlpha = Math.round(255 * Math.min(1, amount * 20, dIn));
        maskData[idx] = maskData[idx + 1] = maskData[idx + 2] = 128;
        maskData[idx + 3] = bendsAlpha;
        var mirror = mirrorRow * cols + col;
        if (mirrorRow !== row) {
          planes[0][mirror] = planes[0][row * cols + col];
          pullData[mirror * 4 + 1] = Math.round((0.5 + 0.5 * py * amount) * 255);
          planes[1][mirror] = planes[1][row * cols + col];
        }
        if (col === start && end > start + 1) {
          var first = row * cols + start;
          for (var p = 0; p < planes.length; p++) {
            planes[p].fill(planes[p][first], first + 1, row * cols + end);
            if (mirrorRow !== row) planes[p].fill(planes[p][mirror], mirror + 1, mirrorRow * cols + end);
          }
          col = end - 1;
        }
      }
    }

    function toPng(img) {
      ctx.putImageData(img, 0, 0);
      return canvas.toDataURL();
    }
    return { pull: toPng(pull), mask: toPng(mask) };
  }

  function getOrCreateBackdropFilter(el, shape, reach, dispersion, density, writes) {
    var qw = quantizeDim(shape.width);
    var qh = quantizeDim(shape.height);
    var qShape = { width: qw, height: qh, radius: shape.radius, exponent: shape.exponent };
    var mapKey = [
      qw,
      qh,
      Math.round(shape.radius * 2) / 2,
      shape.exponent,
      density,
    ].join("|");
    var filterKey = mapKey + "|" + reach.toFixed(1) + "|" + dispersion.toFixed(2);
    var cached = filterCache.get(filterKey);
    if (cached) return cached;

    // Only schedule work when scrolling actually encounters a new lens.
    var remaining = scrollUntil - performance.now();
    if (remaining > 0) {
      pendingRefractEls.add(el);
      if (!scrollCalmTimer && !scrollFitFrame) scrollCalmTimer = setTimeout(finishScroll, remaining);
      return null;
    }

    var maps = lensMapCache.get(mapKey);
    if (!maps) {
      maps = buildLensMaps(qShape, GLASS_OPTS, density);
      if (!maps) return null;
      if (lensMapCache.size >= 48) lensMapCache.delete(lensMapCache.keys().next().value);
      lensMapCache.set(mapKey, maps);
    }

    var w = qw;
    var h = qh;
    var id = "glisse-backdrop-" + filterSeq++;
    var filter = makeSvgEl("filter", {
      id: id,
      x: 0,
      y: 0,
      width: w,
      height: h,
      filterUnits: "userSpaceOnUse",
      primitiveUnits: "userSpaceOnUse",
      "color-interpolation-filters": "sRGB",
    });

    function imgPrim(href, result) {
      return makeSvgEl("feImage", {
        href: href,
        x: 0,
        y: 0,
        width: w,
        height: h,
        preserveAspectRatio: "none",
        result: result,
      });
    }

    filter.appendChild(imgPrim(maps.pull, "axes"));
    filter.appendChild(imgPrim(maps.mask, "raw"));
    // Keep the original exact half-alpha for the inactive axis. The opaque
    // input needs no neutral flood or compositing before this transfer.
    var ct = makeSvgEl("feComponentTransfer", { in: "axes", result: "pull" });
    ct.appendChild(makeSvgEl("feFuncA", { type: "linear", slope: 0, intercept: 0.5 }));
    filter.appendChild(ct);

    if (dispersion <= 0.05) {
      // Fast 2-pass single-ray Snell's Law refraction (3x cheaper on mobile GPUs)
      var scFast = reach.toFixed(3);
      filter.appendChild(
        makeSvgEl("feDisplacementMap", {
          in: "SourceGraphic",
          in2: "pull",
          xChannelSelector: "R",
          yChannelSelector: "A",
          scale: scFast,
          x: 0,
          y: 0,
          width: w,
          height: h,
          result: "across-fast",
        })
      );
      filter.appendChild(
        makeSvgEl("feDisplacementMap", {
          in: "across-fast",
          in2: "pull",
          xChannelSelector: "A",
          yChannelSelector: "G",
          scale: scFast,
          result: "bent",
        })
      );
    } else {
      var spectrum = [1 + 0.2 * dispersion, 1 + 0.1 * dispersion, 1.0];
      for (var i = 0; i < 3; i++) {
        var sc = (reach * spectrum[i]).toFixed(3);
        filter.appendChild(
          makeSvgEl("feDisplacementMap", {
            in: "SourceGraphic",
            in2: "pull",
            xChannelSelector: "R",
            yChannelSelector: "A",
            scale: sc,
            x: 0,
            y: 0,
            width: w,
            height: h,
            result: "across-" + i,
          })
        );
        filter.appendChild(
          makeSvgEl("feDisplacementMap", {
            in: "across-" + i,
            in2: "pull",
            xChannelSelector: "A",
            yChannelSelector: "G",
            scale: sc,
            result: "ray-" + i,
          })
        );
        filter.appendChild(
          makeSvgEl("feColorMatrix", {
            in: "ray-" + i,
            type: "matrix",
            values: CHANNELS[i] + "  0 0 0 0.3333 0",
            result: "light-" + i,
          })
        );
      }

      filter.appendChild(
        makeSvgEl("feComposite", {
          in: "light-0",
          in2: "light-1",
          operator: "arithmetic",
          k2: 1,
          k3: 1,
          result: "light-01",
        })
      );
      filter.appendChild(
        makeSvgEl("feComposite", {
          in: "light-01",
          in2: "light-2",
          operator: "arithmetic",
          k2: 1,
          k3: 1,
          result: "spread",
        })
      );
      filter.appendChild(
        makeSvgEl("feColorMatrix", {
          in: "spread",
          type: "matrix",
          values: "3 0 0 0 0  0 3 0 0 0  0 0 3 0 0  0 0 0 1 0",
          result: "bent",
        })
      );
    }
    filter.appendChild(makeSvgEl("feComposite", { in: "bent", in2: "raw", operator: "in", result: "inside" }));
    filter.appendChild(makeSvgEl("feComposite", { in: "SourceGraphic", in2: "raw", operator: "out", result: "outside" }));
    filter.appendChild(
      makeSvgEl("feComposite", { in: "inside", in2: "outside", operator: "arithmetic", k2: 1, k3: 1 })
    );

    if (filterCache.size >= 48) {
      // A frequently reused filter can be the oldest entry in the cache.
      // Evict only unused definitions so visible lenses keep their URLs.
      var used = new Set(appliedFilters.values());
      for (var entry of filterCache) {
        if (used.has(entry[1])) continue;
        var oldNode = document.getElementById(entry[1]);
        if (oldNode) oldNode.remove();
        filterCache.delete(entry[0]);
        break;
      }
    }
    writes.push(function () { getDefs().appendChild(filter); });
    filterCache.set(filterKey, id);
    return id;
  }

  // ------------------------------------------------------------------
  // Procedural Directional SDF Rim Lighting (from src/internal/refraction.ts)
  // ------------------------------------------------------------------
  var rimCache = new Map();

  function buildRimDataUrl(shape, shine, edgeColour, density) {
    var key = [
      shape.width,
      shape.height,
      Math.round(shape.radius * 2) / 2,
      shape.exponent,
      shine.toFixed(2),
      edgeColour ? edgeColour.join(",") : "along",
      density,
    ].join("|");
    var hit = rimCache.get(key);
    if (hit) return hit;

    var w = shape.width;
    var h = shape.height;
    var hw = w / 2;
    var hh = h / 2;
    var corner = clamp(shape.radius, 0, Math.min(hw, hh));
    var exponent = shape.exponent || 2;
    var cols = Math.max(1, Math.round(w * density));
    var rows = Math.max(1, Math.round(h * density));
    var canvas = document.createElement("canvas");
    canvas.width = cols;
    canvas.height = rows;
    var ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    var img = ctx.createImageData(cols, rows);
    var data = img.data;
    var half = 0.5 / density;
    var at = { distance: 0, x: 0, y: 0 };

    if (edgeColour) {
      var band = 2 * RIM_WIDTH + 2 / density;
      for (var row = 0; row < rows; row++) {
        var y = ((row + 0.5) / rows) * h - hh;
        var down = hh - Math.abs(y);
        var inner = down > band ? hw - Math.max(band, down < corner ? corner : 0) : 0;
        var skipFrom = inner > 0 ? Math.ceil(((hw - inner) / w) * cols) : cols;
        var skipTo = cols - skipFrom;
        for (var col = 0; col < cols; col++) {
          if (col === skipFrom && skipTo > skipFrom) col = skipTo;
          var x = ((col + 0.5) / cols) * w - hw;
          edgeOf(x, y, hw, hh, corner, exponent, at);
          var depth = -at.distance;
          if (depth < -half || depth > 2 * RIM_WIDTH) continue;
          var nx = (x < 0 ? -1 : 1) * at.x;
          var ny = (y < 0 ? -1 : 1) * at.y;
          var facing = Math.abs(nx + ny);
          var along = Math.max(0, depth) / (RIM_WIDTH * Math.sqrt(Math.max(1, facing)));
          var cover = clamp((depth + half) * density, 0, 1);
          var lined = clamp((Math.min(EDGE_WIDTH, depth + half) - Math.max(0, depth - half)) * density, 0, 1);
          var light = along < 1 ? shine * Math.pow(Math.min(1, facing), 1.5) * (1 - Math.pow(along, 1.5)) * cover : 0;
          var line = edgeColour[3] * lined * (1 - light);
          var alpha = light + line;
          if (alpha <= 0) continue;
          var idx = (row * cols + col) * 4;
          data[idx] = Math.round((255 * light + edgeColour[0] * line) / alpha);
          data[idx + 1] = Math.round((255 * light + edgeColour[1] * line) / alpha);
          data[idx + 2] = Math.round((255 * light + edgeColour[2] * line) / alpha);
          data[idx + 3] = Math.round(255 * alpha);
        }
      }
    } else {
      var aBand = GLOW_REACH + 2 / density;
      for (var ar = 0; ar < rows; ar++) {
        var ay = ((ar + 0.5) / rows) * h - hh;
        if (hh - Math.abs(ay) > aBand) continue;
        for (var ac = 0; ac < cols; ac++) {
          var ax = ((ac + 0.5) / cols) * w - hw;
          edgeOf(ax, ay, hw, hh, corner, exponent, at);
          var aDepth = -at.distance;
          if (aDepth < -half || aDepth > GLOW_REACH) continue;
          var aFacing = at.y;
          if (aFacing <= 0) continue;
          var inside = Math.max(0, aDepth);
          var aAlong = inside / RIM_WIDTH;
          var aLine = aAlong < 1 ? 1 - Math.pow(aAlong, 1.5) : 0;
          var aGlow = GLOW * Math.exp(-inside / GLOW_FALL) * (1 - inside / GLOW_REACH);
          var aAlpha = shine * Math.pow(aFacing, 3) * Math.max(aLine, aGlow) * clamp((aDepth + half) * density, 0, 1);
          if (aAlpha <= 0) continue;
          var aIdx = (ar * cols + ac) * 4;
          data[aIdx] = data[aIdx + 1] = data[aIdx + 2] = 255;
          data[aIdx + 3] = Math.round(255 * aAlpha);
        }
      }
    }

    ctx.putImageData(img, 0, 0);
    var url = canvas.toDataURL();
    if (rimCache.size > 96) rimCache.delete(rimCache.keys().next().value);
    rimCache.set(key, url);
    return url;
  }

  function slicedRimUrl(shape, shine, edgeColour, density) {
    var corner = clamp(shape.radius, 0, Math.min(shape.width, shape.height) / 2);
    var past = edgeColour ? SLICED_PAST : GLOW_REACH;
    var most = 2 * (corner + past) + SLICED_BETWEEN;
    var wide = shape.width > most;
    var tall = shape.height > most;
    if (!wide && !tall) return buildRimDataUrl(shape, shine, edgeColour, density);
    var tile = {
      width: wide ? Math.ceil(most) : shape.width,
      height: tall ? Math.ceil(most) : shape.height,
      radius: corner,
      exponent: shape.exponent,
    };
    var pic = buildRimDataUrl(tile, shine, edgeColour, density);
    if (!pic) return null;
    function axes(size, tiled, stretched) {
      var end = stretched ? (tiled - SLICED_BETWEEN) / 2 : size / 2;
      var pieces = [
        [0, end, 0, end],
        [size - end, end, tiled - end, end],
      ];
      if (stretched) pieces.push([end, size - 2 * end, end, SLICED_BETWEEN]);
      return pieces;
    }
    var xs = axes(shape.width, tile.width, wide);
    var ys = axes(shape.height, tile.height, tall);
    var body = "";
    for (var i = 0; i < xs.length; i++) {
      for (var j = 0; j < ys.length; j++) {
        body +=
          "<svg x='" + xs[i][0] + "' y='" + ys[j][0] + "' width='" + xs[i][1] + "' height='" + ys[j][1] +
          "' viewBox='" + xs[i][2] + " " + ys[j][2] + " " + xs[i][3] + " " + ys[j][3] +
          "' preserveAspectRatio='none'><use href='#t'/></svg>";
      }
    }
    return (
      "data:image/svg+xml," +
      encodeURIComponent(
        "<svg xmlns='http://www.w3.org/2000/svg' width='" + shape.width + "' height='" + shape.height + "'>" +
          "<defs><image id='t' width='" + tile.width + "' height='" + tile.height +
          "' preserveAspectRatio='none' href='" + pic + "'/></defs>" + body + "</svg>"
      )
    );
  }

  var paintedRims = new WeakMap();
  var slicedRims = new Map();

  function paintRim(el, moving, shape, style, density, writes) {
    var tuned = parseFloat(style.getPropertyValue("--lg-rim-shine"));
    var shine = isFinite(tuned) ? clamp(tuned, 0, 1) : 0.13;
    var isAlong = style.getPropertyValue("--lg-rim-lit").trim() === "along";
    var edgeColour = isAlong ? null : parseColour(style.getPropertyValue("--lg-edge").trim() || "transparent");
    var useSlice = moving || shape.width > 96 || shape.height > 96;
    var key = [shape.width, shape.height, shape.radius, shape.exponent, shine, edgeColour, density, useSlice].join("|");
    if (paintedRims.get(el) === key && el.hasAttribute("data-rim")) return;
    var url = useSlice && slicedRims.get(key);
    if (!url) {
      url = useSlice
        ? slicedRimUrl(shape, shine, edgeColour, density)
        : buildRimDataUrl(shape, shine, edgeColour, density);
      if (url && useSlice) {
        if (slicedRims.size >= 64) slicedRims.delete(slicedRims.keys().next().value);
        slicedRims.set(key, url);
      }
    }
    if (!url) return;
    writes.push(function () {
      el.style.setProperty("--lg-rim", 'url("' + url + '")');
      paintedRims.set(el, key);
      if (!el.hasAttribute("data-rim")) el.setAttribute("data-rim", "");
    });
  }

  // ------------------------------------------------------------------
  // WebGL2 Optical Fallback Shader (parity with 0kzh/glisse src/internal/optics.ts)
  // ------------------------------------------------------------------
  var webglFallback = (function () {
    var glStage = undefined;
    var texture = null;
    var lastCanvasVer = -1;
    var losses = 0;
    var made = 0;

    var VS =
      "#version 300 es\n" +
      "out vec2 st;\n" +
      "void main(){vec2 c=vec2(gl_VertexID==1?3.0:-1.0,gl_VertexID==2?3.0:-1.0);st=vec2(c.x+1.0,1.0-c.y)*0.5;gl_Position=vec4(c,0.0,1.0);}";
    var FS =
      "#version 300 es\n" +
      "precision highp float;\n" +
      "uniform sampler2D under;\n" +
      "uniform vec2 size, origin, span;\n" +
      "uniform float radius, curve, depth, bend, split, saturation, gain, soft;\n" +
      "uniform vec4 tint;\n" +
      "uniform vec3 light;\n" +
      "in vec2 st; out vec4 colour;\n" +
      "vec2 facing(vec2 at, float e){return normalize(pow(at/max(at.x,at.y),vec2(e-1.0)));}\n" +
      "vec2 onto(vec2 at, float e){float m=max(at.x,at.y);return at/(m*pow(pow(at.x/m,e)+pow(at.y/m,e),1.0/e));}\n" +
      "float outside(vec2 corner, float r, float e){\n" +
      "  if(e==2.0||r<=0.0||corner.x<=0.0||corner.y<=0.0)\n" +
      "    return length(max(corner,0.0))+min(max(corner.x,corner.y),0.0)-r;\n" +
      "  vec2 at=corner/r, near=onto(at,e);\n" +
      "  for(int i=0;i<6;i++){vec2 al=facing(near,e).yx*vec2(-1.0,1.0);near=onto(max(near+al*dot(at-near,al),1e-6),e);}\n" +
      "  return sign(dot(at-near,facing(near,e)))*distance(at,near)*r;\n" +
      "}\n" +
      "vec3 sampleBg(vec2 pt, float lod){\n" +
      "  vec2 uv=clamp((origin+pt)/span,0.0,1.0);\n" +
      "  if(lod<0.5) return textureLod(under,uv,lod).rgb;\n" +
      "  float f=max(lod-1.0,0.0);\n" +
      "  vec2 stp=exp2(f)/vec2(textureSize(under,0));\n" +
      "  vec3 sum=textureLod(under,uv,f).rgb*4.0;\n" +
      "  sum+=(textureLod(under,uv+vec2(stp.x,0.0),f).rgb+textureLod(under,uv-vec2(stp.x,0.0),f).rgb+" +
      "        textureLod(under,uv+vec2(0.0,stp.y),f).rgb+textureLod(under,uv-vec2(0.0,stp.y),f).rgb)*2.0;\n" +
      "  sum+=textureLod(under,uv+stp,f).rgb+textureLod(under,uv-stp,f).rgb+" +
      "       textureLod(under,uv+vec2(stp.x,-stp.y),f).rgb+textureLod(under,uv+vec2(-stp.x,stp.y),f).rgb;\n" +
      "  return sum/16.0;\n" +
      "}\n" +
      "void main(){\n" +
      "  vec2 pt=st*size, from=pt-size*0.5;\n" +
      "  float edge=outside(abs(from)-size*0.5+radius,radius,curve);\n" +
      "  float turn=max(radius,depth);\n" +
      "  vec2 rnd=abs(from)-size*0.5+turn;\n" +
      "  vec2 out_=rnd.x>0.0&&rnd.y>0.0?sign(from)*(curve==2.0?normalize(rnd):facing(rnd,curve)):(rnd.x>rnd.y?vec2(sign(from.x),0.0):vec2(0.0,sign(from.y)));\n" +
      "  float x=clamp(-edge/max(depth,0.001),0.0,1.0);\n" +
      "  float pull=bend*(1.0-sqrt(max(0.0,(2.0-x)*x)));\n" +
      "  vec2 base=pt-out_*pull, sp=out_*pull*split;\n" +
      "  vec3 col;\n" +
      "  if(dot(sp,sp)<0.04){col=sampleBg(base,soft);}\n" +
      "  else{\n" +
      "    float w=max(soft,log2(max(length(sp)/3.0,1.0)));\n" +
      "    vec3 a=sampleBg(base+sp,w),b=sampleBg(base+sp*0.6667,w),c=sampleBg(base+sp*0.3333,w);\n" +
      "    vec3 d=sampleBg(base,w),e=sampleBg(base-sp*0.3333,w),f=sampleBg(base-sp*0.6667,w),g=sampleBg(base-sp,w);\n" +
      "    col=vec3((a.r+b.r*0.6667+c.r*0.3333)*0.5,(b.g*0.3333+c.g*0.6667+d.g+e.g*0.6667+f.g*0.3333)/3.0,(e.b*0.3333+f.b*0.6667+g.b)*0.5);\n" +
      "  }\n" +
      "  col=min(col*gain,1.0);\n" +
      "  float gr=dot(col,vec3(0.2126,0.7152,0.0722));\n" +
      "  col=clamp(mix(vec3(gr),col,saturation),0.0,1.0);\n" +
      "  vec4 sh=vec4(col,1.0)*(1.0-tint.a)+vec4(tint.rgb*tint.a,tint.a);\n" +
      "  float line=clamp(1.0+edge/light.x,0.0,1.0);\n" +
      "  float glow=clamp(1.0+edge/light.z,0.0,1.0);\n" +
      "  float key=clamp(dot(out_,vec2(-0.7071,-0.7071)),0.0,1.0);\n" +
      "  float fill=clamp(dot(out_,vec2(0.7071,0.7071)),0.0,1.0);\n" +
      "  float lit=light.y*(0.3+0.7*max(key,0.6*fill))*max(line*line,0.45*glow*glow);\n" +
      "  sh=sh*(1.0-lit)+vec4(lit);\n" +
      "  colour=sh*clamp(0.5-edge,0.0,1.0);\n" +
      "}";

    function ensureStage() {
      if (glStage !== undefined) return glStage;
      glStage = null;
      try {
        var c = document.createElement("canvas");
        var gl = c.getContext("webgl2", { antialias: false, depth: false, stencil: false, premultipliedAlpha: true });
        if (!gl) return null;
        c.addEventListener(
          "webglcontextlost",
          function () {
            if (document.visibilityState !== "hidden") {
              losses = performance.now() - made > 10000 ? 1 : losses + 1;
            }
            glStage = losses > 3 ? null : undefined;
            texture = null;
            lastCanvasVer = -1;
          },
          { once: true }
        );
        made = performance.now();
        var prog = gl.createProgram();
        var pairs = [
          [gl.VERTEX_SHADER, VS],
          [gl.FRAGMENT_SHADER, FS],
        ];
        for (var i = 0; i < 2; i++) {
          var s = gl.createShader(pairs[i][0]);
          gl.shaderSource(s, pairs[i][1]);
          gl.compileShader(s);
          gl.attachShader(prog, s);
        }
        gl.linkProgram(prog);
        if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) return null;
        gl.useProgram(prog);
        gl.uniform1i(gl.getUniformLocation(prog, "under"), 0);
        var uniforms = {};
        ["size", "origin", "span", "radius", "curve", "depth", "bend", "split", "saturation", "gain", "soft", "tint", "light"].forEach(function (name) {
          uniforms[name] = gl.getUniformLocation(prog, name);
        });
        glStage = { canvas: c, gl: gl, uniforms: uniforms };
      } catch (_) {}
      return glStage;
    }

    var drawn = new WeakMap();
    function drawEl(el, shape, reach, dispersion) {
      var st = ensureStage();
      var src = document.getElementById("vt-glisse-backdrop");
      if (!st || !src || src.tagName !== "CANVAS" || !src.width || !src.height) return false;
      var layer = el.querySelector(":scope > .lg-drawn");
      if (!layer) {
        layer = document.createElement("i");
        layer.className = "lg-drawn";
        layer.setAttribute("aria-hidden", "true");
        layer.appendChild(document.createElement("canvas"));
        el.prepend(layer);
      }
      var dst = layer.firstChild;
      var dpr = Math.min(window.devicePixelRatio || 1, isMobileViewport() ? 1 : 2);
      var pw = Math.max(1, Math.round(shape.width * dpr));
      var ph = Math.max(1, Math.round(shape.height * dpr));
      var rect = el.getBoundingClientRect();
      var srcRect = src.getBoundingClientRect();
      var style = getComputedStyle(el);
      var tint = parseColour(style.backgroundColor);
      var sat = parseFloat(style.getPropertyValue("--lg-saturate")) || 1.5;
      var gain = parseFloat(style.getPropertyValue("--lg-gain")) || 1.0;
      var shine = parseFloat(style.getPropertyValue("--lg-rim-shine")) || 0.2;
      var blurPx = parseFloat(style.getPropertyValue("--lg-blur")) || 3;
      var depth = depthOf(shape, GLASS_OPTS, style) * dpr;

      // Preserve the existing texture and canvas when an observer reports
      // the same geometry, backdrop and material as the previous draw.
      var key = [lastBackdropKey, rect.left - srcRect.left, rect.top - srcRect.top,
        srcRect.width, srcRect.height, pw, ph, dpr, shape.radius, shape.exponent,
        reach, dispersion, tint, sat, gain, shine, blurPx, depth].join("|");
      if (drawn.get(dst) === key) return true;
      var gl = st.gl;
      if (st.canvas.width !== pw || st.canvas.height !== ph) {
        st.canvas.width = pw;
        st.canvas.height = ph;
      }
      if (dst.width !== pw || dst.height !== ph) {
        dst.width = pw;
        dst.height = ph;
      }
      var srcKey = lastBackdropKey;
      if (!texture || lastCanvasVer !== srcKey) {
        if (!texture) {
          texture = gl.createTexture();
          gl.bindTexture(gl.TEXTURE_2D, texture);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
        } else {
          gl.bindTexture(gl.TEXTURE_2D, texture);
        }
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, src);
        gl.generateMipmap(gl.TEXTURE_2D);
        lastCanvasVer = srcKey;
      }
      gl.viewport(0, 0, pw, ph);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.uniform2f(st.uniforms.size, pw, ph);
      gl.uniform2f(st.uniforms.origin, (rect.left - srcRect.left) * dpr, (rect.top - srcRect.top) * dpr);
      gl.uniform2f(st.uniforms.span, Math.max(1, srcRect.width) * dpr, Math.max(1, srcRect.height) * dpr);
      gl.uniform1f(st.uniforms.radius, shape.radius * dpr);
      gl.uniform1f(st.uniforms.curve, shape.exponent || 2.0);
      gl.uniform1f(st.uniforms.depth, depth);
      gl.uniform1f(st.uniforms.bend, reach * dpr * 0.5);
      gl.uniform1f(st.uniforms.split, dispersion * 0.16);
      gl.uniform1f(st.uniforms.saturation, sat);
      gl.uniform1f(st.uniforms.gain, gain);
      gl.uniform1f(st.uniforms.soft, Math.min(3.5, Math.log2(Math.max(1, blurPx * 0.45))));
      gl.uniform4f(st.uniforms.tint, tint[0] / 255, tint[1] / 255, tint[2] / 255, Math.min(0.65, tint[3]));
      gl.uniform3f(st.uniforms.light, 1.25 * dpr, shine, 5.5 * dpr);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      var outCtx = dst.getContext("2d");
      if (outCtx) {
        outCtx.clearRect(0, 0, pw, ph);
        outCtx.drawImage(st.canvas, 0, 0);
        drawn.set(dst, key);
      }
      el.setAttribute("data-drawn", "whole");
      return true;
    }

    function clearEl(el) {
      if (!el) return;
      var layer = el.querySelector(":scope > .lg-drawn");
      if (layer) layer.remove();
      el.removeAttribute("data-drawn");
    }

    function releaseBackdrop() {
      if (!glStage) return;
      if (texture) glStage.gl.deleteTexture(texture);
      texture = null;
      lastCanvasVer = -1;
      glStage.canvas.width = glStage.canvas.height = 1;
    }

    return { drawEl: drawEl, clearEl: clearEl, releaseBackdrop: releaseBackdrop };
  })();

  // ------------------------------------------------------------------
  // Analytical Damped Harmonic Oscillator (exact port of src/internal/spring.ts)
  // ------------------------------------------------------------------
  var movingSprings = new Set();
  var springRaf = 0;
  var springLastTime = 0;

  function advanceSpring(s, dt) {
    var x = s.value - s.target;
    var v = s.velocity;
    var half = s.damping / 2;
    var disc = half * half - s.stiffness;
    if (Math.abs(disc) < 1e-4) {
      var d0 = Math.exp(-half * dt);
      var b = v + half * x;
      s.value = s.target + d0 * (x + b * dt);
      s.velocity = d0 * (v - half * b * dt);
    } else if (disc > 0) {
      var root = Math.sqrt(disc);
      var r1 = -half + root;
      var r2 = -half - root;
      var A = (v - r2 * x) / (r1 - r2);
      var B = x - A;
      s.value = s.target + A * Math.exp(r1 * dt) + B * Math.exp(r2 * dt);
      s.velocity = A * r1 * Math.exp(r1 * dt) + B * r2 * Math.exp(r2 * dt);
    } else {
      var omega = Math.sqrt(-disc);
      var d1 = Math.exp(-half * dt);
      var cs = Math.cos(omega * dt);
      var sn = Math.sin(omega * dt);
      s.value = s.target + d1 * (x * cs + ((v + half * x) / omega) * sn);
      s.velocity = d1 * (v * cs - ((half * v + s.stiffness * x) / omega) * sn);
    }
  }

  // A control can have several springs, but only its final state for
  // this frame needs to reach the DOM. Instant updates stay synchronous.
  var springPaints = new Set();
  var stepping = false;
  function paintOnce(paint) {
    if (stepping) springPaints.add(paint);
    else paint();
  }

  function stepSprings(now) {
    springRaf = 0;
    var dt = Math.min(0.1, Math.max(0, (now - springLastTime) / 1000));
    springLastTime = now;
    stepping = true;
    movingSprings.forEach(function (s) {
      advanceSpring(s, dt);
      if (Math.abs(s.value - s.target) < 1e-4 && Math.abs(s.velocity) < 1e-3) {
        s.value = s.target;
        s.velocity = 0;
        movingSprings.delete(s);
      }
      s.paint(s.value);
    });
    stepping = false;
    springPaints.forEach(function (paint) { paint(); });
    springPaints.clear();
    if (movingSprings.size > 0) {
      springRaf = requestAnimationFrame(stepSprings);
    }
  }

  function createSpring(initial, stiffness, damping, paint) {
    var s = { value: initial, target: initial, velocity: 0, stiffness: stiffness, damping: damping, paint: paint };
    return {
      set: function (target, instant) {
        if (!instant && target === s.target && !movingSprings.has(s)) return;
        s.target = target;
        if (instant || document.hidden || prefersReducedMotion()) {
          s.value = target;
          s.velocity = 0;
          movingSprings.delete(s);
          paint(target);
          return;
        }
        movingSprings.add(s);
        if (!springRaf) {
          springLastTime = performance.now();
          springRaf = requestAnimationFrame(stepSprings);
        }
      },
      tune: function (k, d) {
        s.stiffness = k;
        s.damping = d;
      },
      stop: function () {
        movingSprings.delete(s);
      },
    };
  }

  // ------------------------------------------------------------------
  // Elastic Press/Drag Physics + Pointer Specular Sheen (from press.ts)
  // ------------------------------------------------------------------
  var boundInteractive = new WeakMap();

  function bindPress(el) {
    if (!el || boundInteractive.has(el) || el.matches(".vt-lm-btn")) return;
    var hasSheen = el.matches(SHEEN_SELECTORS);
    var vals = [1, 1, 0, 0];
    var springs = vals.map(function (v, idx) {
      return createSpring(v, FEEL_POINTER.release[0], FEEL_POINTER.release[1], function (next) {
        vals[idx] = next;
        paintOnce(paintPress);
      });
    });

    function paintPress() {
      if (
        Math.abs(vals[0] - 1) < 1e-3 &&
        Math.abs(vals[1] - 1) < 1e-3 &&
        Math.abs(vals[2]) < 0.05 &&
        Math.abs(vals[3]) < 0.05 &&
        !pointerState
      ) {
        el.style.removeProperty("scale");
        el.style.removeProperty("translate");
      } else {
        el.style.scale = vals[0].toFixed(4) + " " + vals[1].toFixed(4);
        el.style.translate = vals[2].toFixed(2) + "px " + vals[3].toFixed(2) + "px";
      }
    }

    var pointerState = null;

    function drive(targets, feelPair) {
      for (var i = 0; i < 4; i++) {
        springs[i].tune(feelPair[0], feelPair[1]);
        springs[i].set(targets[i]);
      }
    }

    function updateSheen(evt, box) {
      if (!box || box.width <= 0 || box.height <= 0) return;
      el.style.setProperty("--lg-x", (((evt.clientX - box.left) / box.width) * 100).toFixed(1) + "%");
      el.style.setProperty("--lg-y", (((evt.clientY - box.top) / box.height) * 100).toFixed(1) + "%");
    }

    var hoverFrame = 0;
    var hoverEvent;
    function paintHover() {
      hoverFrame = 0;
      if (!pointerState && el.isConnected) updateSheen(hoverEvent, el.getBoundingClientRect());
      hoverEvent = null;
    }

    function onPointerMoveHover(evt) {
      if (!isGlobalGlassOn() && !isInPreview(el)) return;
      if (pointerState || evt.pointerType === "touch") return;
      hoverEvent = evt;
      if (!hoverFrame) hoverFrame = requestAnimationFrame(paintHover);
    }

    function trackDrag(evt) {
      if (!pointerState) return;
      var box = pointerState.box;
      var feel = pointerState.feel;
      if (hasSheen) updateSheen(evt, box);
      if (prefersReducedMotion()) return;
      var w = Math.max(box.width, 1);
      var h = Math.max(box.height, 1);
      var base = 1 + feel.grow / Math.max(w, h);
      var aspect = w / h;
      var dx = (evt.clientX - pointerState.x) / aspect;
      var dy = evt.clientY - pointerState.y;
      var len = Math.hypot(dx, dy);
      if (!len || !pointerState.stretches) {
        drive([base, base, 0, 0], feel.press);
        return;
      }
      var nx = dx / len;
      var ny = dy / len;
      var rubber = 1 - 1 / (1 + len / h / (5 * aspect));
      var stretch = 1 + (6 / h) * rubber * Math.abs(Math.abs(nx) - Math.abs(ny));
      var horiz = Math.abs(nx) > Math.abs(ny);
      drive(
        [
          base * (horiz ? stretch : 1 / stretch),
          base * (horiz ? 1 / stretch : stretch),
          nx * 8 * rubber,
          ny * 8 * rubber,
        ],
        feel.press
      );
    }

    function onWindowMove(evt) {
      if (pointerState && evt.pointerId === pointerState.id) trackDrag(evt);
    }

    function onWindowUp(evt) {
      if (!pointerState || (evt && evt.pointerId !== pointerState.id)) return;
      var rel = pointerState.feel.release;
      pointerState = null;
      el.removeAttribute("data-pressed");
      if (!keyState) window.removeEventListener("blur", onWindowBlur);
      window.removeEventListener("pointermove", onWindowMove);
      window.removeEventListener("pointerup", onWindowUp);
      window.removeEventListener("pointercancel", onWindowUp);
      drive([1, 1, 0, 0], rel);
    }

    function onPointerDown(evt) {
      if (!isGlobalGlassOn() && !isInPreview(el)) return;
      if (!evt.isPrimary || evt.button !== 0 || pointerState) return;
      if (el.matches(":disabled, [aria-disabled='true']")) return;
      var stretches = getComputedStyle(el).getPropertyValue("--lg-press-stretch").trim() !== "none";
      pointerState = {
        id: evt.pointerId,
        x: evt.clientX,
        y: evt.clientY,
        box: el.getBoundingClientRect(),
        feel: evt.pointerType === "mouse" ? FEEL_POINTER : FEEL_TOUCH,
        stretches: stretches,
      };
      el.setAttribute("data-pressed", "");
      window.addEventListener("blur", onWindowBlur);
      window.addEventListener("pointermove", onWindowMove);
      window.addEventListener("pointerup", onWindowUp);
      window.addEventListener("pointercancel", onWindowUp);
      trackDrag(evt);
    }

    var keyState = null;

    function liftKey() {
      if (!keyState) return;
      clearTimeout(keyState.timer);
      keyState = null;
      window.removeEventListener("keyup", onKeyUp);
      if (!pointerState) window.removeEventListener("blur", onWindowBlur);
      if (pointerState) return;
      el.removeAttribute("data-pressed");
      drive([1, 1, 0, 0], FEEL_POINTER.release);
    }

    function onKeyUp(evt) {
      if (!keyState || (evt && evt.key !== keyState.key)) return;
      clearTimeout(keyState.timer);
      keyState.timer = setTimeout(liftKey, Math.max(0, 120 - (performance.now() - keyState.since)));
    }

    function onKeyDown(evt) {
      if (!isGlobalGlassOn() && !isInPreview(el)) return;
      if (evt.repeat || keyState || pointerState || (evt.key !== "Enter" && evt.key !== " ")) return;
      if (el.matches(":disabled, [aria-disabled='true']")) return;
      if (hasSheen) {
        el.style.setProperty("--lg-x", "50%");
        el.style.setProperty("--lg-y", "50%");
      }
      el.setAttribute("data-pressed", "");
      var box = el.getBoundingClientRect();
      var grown = 1 + FEEL_POINTER.grow / Math.max(box.width, box.height, 1);
      drive([grown, grown, 0, 0], FEEL_POINTER.press);
      keyState = { key: evt.key, since: performance.now(), timer: 0 };
      window.addEventListener("blur", onWindowBlur);
      window.addEventListener("keyup", onKeyUp);
    }

    function onWindowBlur() {
      onWindowUp();
      liftKey();
    }

    if (hasSheen) el.addEventListener("pointermove", onPointerMoveHover, { passive: true });
    el.addEventListener("pointerdown", onPointerDown);
    el.addEventListener("keydown", onKeyDown);

    boundInteractive.set(el, function cleanup() {
      cancelAnimationFrame(hoverFrame);
      onWindowBlur();
      springs.forEach(function (sp) { sp.stop(); });
      el.removeEventListener("pointermove", onPointerMoveHover);
      el.removeEventListener("pointerdown", onPointerDown);
      el.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("blur", onWindowBlur);
      el.removeAttribute("data-pressed");
      el.style.removeProperty("scale");
      el.style.removeProperty("translate");
      el.style.removeProperty("--lg-x");
      el.style.removeProperty("--lg-y");
    });
  }

  // Authentic Draggable Lifting-Lens Switch (ported from 0kzh/glisse src/switch.tsx)
  var boundSwitches = new WeakSet();
  function bindSwitch(sw) {
    if (!sw || boundSwitches.has(sw)) return;
    boundSwitches.add(sw);
    var thumb = sw.querySelector(".lg-switch-thumb");
    var face = sw.querySelector(".lg-thumb-face");
    var fill = sw.querySelector(".lg-switch-fill");
    var travel = 22;

    function isRtl() {
      return (getComputedStyle(sw).direction || document.documentElement.dir) === "rtl";
    }
    function isChecked() {
      return sw.getAttribute("aria-checked") === "true";
    }

    var xVal = isChecked() ? 1 : 0;
    var liftVal = 0;

    function paintThumb() {
      if (!thumb) return;
      var dirSign = isRtl() ? -1 : 1;
      var px = xVal * travel * dirSign;
      var sc = 1 + 0.18 * clamp(liftVal, 0, 1);
      thumb.style.transform = "translate(" + px.toFixed(2) + "px, -50%) scale(" + sc.toFixed(3) + ")";
    }

    var posSpring = createSpring(xVal, 1000, 80, function (v) {
      xVal = v;
      paintOnce(paintThumb);
    });
    var colorSpring = createSpring(xVal, 1000, 80, function (v) {
      if (fill) fill.style.opacity = clamp(v, 0, 1).toFixed(3);
    });
    var liftSpring = createSpring(0, 1600, 68, function (v) {
      liftVal = clamp(v, 0, 1);
      sw.style.setProperty("--lg-lift", liftVal.toFixed(3));
      if (face) face.style.opacity = (1 - 0.76 * liftVal).toFixed(3);
      paintOnce(paintThumb);
    });

    paintThumb();
    if (fill) fill.style.opacity = isChecked() ? "1" : "0";

    var mo = new MutationObserver(function () {
      var target = isChecked() ? 1 : 0;
      posSpring.set(target);
      colorSpring.set(target);
    });
    mo.observe(sw, { attributes: true, attributeFilter: ["aria-checked"] });

    var gesture = null;
    var ignoreClick = false;

    function syncChecked() {
      var t = isChecked() ? 1 : 0;
      posSpring.set(t);
      colorSpring.set(t);
    }

    function finish(shouldToggle) {
      var old = gesture;
      gesture = null;
      sw.removeAttribute("data-pressed");
      liftSpring.set(0);
      if (old && sw.hasPointerCapture && sw.hasPointerCapture(old.id)) {
        try { sw.releasePointerCapture(old.id); } catch (_) {}
      }
      if (shouldToggle) {
        ignoreClick = false;
        sw.click();
        ignoreClick = true;
        setTimeout(function () { ignoreClick = false; }, 300);
      } else {
        syncChecked();
      }
    }

    sw.addEventListener("pointerdown", function (evt) {
      if (sw.matches(":disabled, [aria-disabled='true']") || !evt.isPrimary || evt.button !== 0) return;
      ignoreClick = false;
      gesture = {
        id: evt.pointerId,
        x: evt.clientX,
        y: evt.clientY,
        from: isChecked() ? 1 : 0,
        moved: false,
        at: performance.now(),
        box: sw.getBoundingClientRect(),
      };
      sw.setAttribute("data-pressed", "");
      if (sw.setPointerCapture) {
        try { sw.setPointerCapture(evt.pointerId); } catch (_) {}
      }
      liftSpring.set(1);
    });

    sw.addEventListener("pointermove", function (evt) {
      if (!gesture || evt.pointerId !== gesture.id) return;
      var dirSign = isRtl() ? -1 : 1;
      var dx = (evt.clientX - gesture.x) * dirSign;
      var dy = Math.abs(evt.clientY - gesture.y);
      if (!gesture.moved && performance.now() - gesture.at < 180 && dy > 10 && dy > Math.abs(dx) + 4) {
        ignoreClick = true;
        return finish(false);
      }
      if (!gesture.moved && Math.abs(dx) < 4) return;
      gesture.moved = true;
      var raw = gesture.from + dx / travel;
      var overshoot = raw < 0 ? raw : raw > 1 ? raw - 1 : 0;
      posSpring.set(clamp(raw, 0, 1) + overshoot / 22);
      colorSpring.set(raw > 0.5 ? 1 : 0);
    });

    function onEnd(evt) {
      if (!gesture || (evt && evt.pointerId !== gesture.id)) return;
      var g = gesture;
      var dirSign = isRtl() ? -1 : 1;
      var val = g.from + ((evt ? evt.clientX : g.x) - g.x) * dirSign / travel;
      var cur = isChecked();
      if (g.moved) {
        ignoreClick = true;
        var next = val > 0.5;
        finish(next !== cur);
      } else {
        finish(false);
      }
    }

    sw.addEventListener("pointerup", onEnd);
    sw.addEventListener("pointercancel", function () {
      if (gesture) {
        ignoreClick = true;
        finish(false);
      }
    });
    sw.addEventListener("click", function (evt) {
      if (ignoreClick) {
        evt.stopImmediatePropagation();
        evt.preventDefault();
        ignoreClick = false;
      }
    }, true);
  }

  // ------------------------------------------------------------------
  // Fluid Spring Segmented / TabBar Indicator (inspired by segments.tsx)
  // ------------------------------------------------------------------
  var SEGMENTED_SELECTORS = [
    ".vt-ag-mode-switch",
    ".vd-tabs",
    ".s360-tabs-bar",
    ".st-tabs",
    ".st-bottom-nav",
    ".vt-ag-sim-range-group",
    "#calendar-root div.inline-flex",
  ].join(",");

  var ITEM_SELECTOR = "a, button, [role='tab']";
  var ACTIVE_ITEM_SELECTOR = ".is-active, [aria-selected='true'], [aria-pressed='true'], [aria-current='page'], .bg-white.text-indigo-700";
  var boundSegmented = new Map();

  function isEligibleSegmented(el) {
    if (!el || !el.isConnected) return false;
    if (el.matches("#calendar-root div.inline-flex")) {
      return Boolean(el.querySelector('a[href*="view=month"]'));
    }
    var items = el.querySelectorAll(ITEM_SELECTOR);
    return items.length >= 2 && items.length <= 6;
  }

  function bindSegmentedBar(bar) {
    if (!bar || boundSegmented.has(bar) || !isEligibleSegmented(bar)) return;
    if (prefersReducedTransparency()) return;

    var indicator = document.createElement("span");
    indicator.className = "lg-fluid-indicator";
    indicator.setAttribute("aria-hidden", "true");
    bar.setAttribute("data-lg-segmented", "1");
    bar.prepend(indicator);

    var state = { x: 0, y: 0, w: 0, h: 0, lift: 0, ready: false };

    function paint() {
      if (!state.ready || state.w <= 0) {
        indicator.style.opacity = "0";
        return;
      }
      indicator.style.opacity = "1";
      indicator.style.width = state.w.toFixed(1) + "px";
      indicator.style.height = state.h.toFixed(1) + "px";
      var sx = 1 + 0.08 * state.lift;
      var sy = 1 + 0.12 * state.lift;
      indicator.style.transform =
        "translate3d(" + state.x.toFixed(2) + "px, " + state.y.toFixed(2) + "px, 0) scale(" +
        sx.toFixed(4) + ", " + sy.toFixed(4) + ")";
    }

    var xSp = createSpring(0, 460, 34, function (v) { state.x = v; paintOnce(paint); });
    var ySp = createSpring(0, 460, 34, function (v) { state.y = v; paintOnce(paint); });
    var wSp = createSpring(0, 460, 34, function (v) { state.w = v; paintOnce(paint); });
    var hSp = createSpring(0, 460, 34, function (v) { state.h = v; paintOnce(paint); });
    var liftSp = createSpring(0, 900, 44, function (v) { state.lift = clamp(v, 0, 1); paintOnce(paint); });

    function getItems() {
      return Array.prototype.slice.call(bar.querySelectorAll(":scope > " + ITEM_SELECTOR));
    }

    // Student tabs navigate to a new document. The outgoing page's active
    // class still describes the old route until the browser replaces it.
    var pendingNavigation = null;
    function getActiveItem() {
      if (pendingNavigation && !pendingNavigation.event.defaultPrevented) {
        return pendingNavigation.link;
      }
      var items = getItems();
      for (var i = 0; i < items.length; i++) {
        if (items[i].matches(ACTIVE_ITEM_SELECTOR)) return items[i];
      }
      return null;
    }

    function moveToItem(item, instant) {
      if (!item || !item.offsetWidth || !item.offsetHeight) {
        state.ready = false;
        paint();
        return;
      }
      var nx = item.offsetLeft;
      var ny = item.offsetTop;
      var nw = item.offsetWidth;
      var nh = item.offsetHeight;
      var first = !state.ready;
      state.ready = true;
      var snap = Boolean(instant || first || prefersReducedMotion());
      xSp.set(nx, snap);
      ySp.set(ny, snap);
      wSp.set(nw, snap);
      hSp.set(nh, snap);
    }

    function itemAtPoint(clientX) {
      var items = getItems();
      var best = null;
      var bestDist = Infinity;
      for (var i = 0; i < items.length; i++) {
        var r = items[i].getBoundingClientRect();
        if (clientX >= r.left && clientX <= r.right) return items[i];
        var mid = (r.left + r.right) / 2;
        var d = Math.abs(clientX - mid);
        if (d < bestDist) {
          bestDist = d;
          best = items[i];
        }
      }
      return best;
    }

    moveToItem(getActiveItem(), true);

    var drag = null;

    function onDown(evt) {
      if (!isGlobalGlassOn() && !isInPreview(bar)) return;
      if (!evt.isPrimary || evt.button !== 0) return;
      if (evt.metaKey || evt.ctrlKey || evt.shiftKey || evt.altKey) return;
      var hit = evt.target && evt.target.closest ? evt.target.closest(ITEM_SELECTOR) : null;
      if (!hit || !bar.contains(hit)) return;
      drag = {
        id: evt.pointerId,
        startX: evt.clientX,
        startY: evt.clientY,
        startItem: hit,
        target: hit,
        moved: false,
      };
      bar.setAttribute("data-lifted", "1");
      moveToItem(hit, false);
      liftSp.set(1);
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    }

    function onMove(evt) {
      if (!drag || evt.pointerId !== drag.id) return;
      var dx = Math.abs(evt.clientX - drag.startX);
      var dy = Math.abs(evt.clientY - drag.startY);
      if (!drag.moved && dy > 12 && dy > dx + 4) {
        return onUp(evt, true);
      }
      if (dx > 5) drag.moved = true;
      var over = itemAtPoint(evt.clientX);
      if (over && over !== drag.target) {
        drag.target = over;
        moveToItem(over, false);
      }
    }

    function onUp(evt, cancelled) {
      if (!drag || (evt && evt.pointerId !== drag.id)) return;
      var d = drag;
      drag = null;
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      bar.removeAttribute("data-lifted");
      liftSp.set(0);
      if (!evt) return;
      if (!cancelled && evt.type !== "pointercancel" && d.moved && d.target && d.target !== d.startItem) {
        d.target.click();
      }
      syncActive();
    }

    function onNavigate(evt) {
      if (evt.defaultPrevented || evt.button !== 0 || evt.metaKey || evt.ctrlKey || evt.shiftKey || evt.altKey) return;
      var link = evt.target.closest('a[href^="/student/"]');
      if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) return;
      pendingNavigation = { link: link, event: evt };
      syncActive();
    }

    function onRestore(evt) {
      if (!evt.persisted) return;
      pendingNavigation = null;
      moveToItem(getActiveItem(), true);
    }

    bar.addEventListener("pointerdown", onDown);
    if (bar.matches(".st-tabs, .st-bottom-nav")) {
      bar.addEventListener("click", onNavigate);
      window.addEventListener("pageshow", onRestore);
    }

    var activeFrame = 0;
    function syncActive() {
      if (drag || activeFrame) return;
      activeFrame = requestAnimationFrame(function () {
        activeFrame = 0;
        if (!drag) moveToItem(getActiveItem(), false);
      });
    }
    var mo = new MutationObserver(syncActive);
    mo.observe(bar, {
      attributes: true,
      subtree: true,
      attributeFilter: ["class", "aria-selected", "aria-pressed", "aria-current"],
    });

    var ro = null;
    if (typeof ResizeObserver !== "undefined") {
      ro = new ResizeObserver(function () {
        moveToItem(drag ? drag.target : getActiveItem(), true);
      });
      ro.observe(bar);
      // Font swaps can move a plan tab without resizing the bar itself.
      if (bar.matches(".st-plan-tabs")) {
        getItems().forEach(function (item) { ro.observe(item); });
      }
    }

    boundSegmented.set(bar, function cleanup() {
      onUp(null, true);
      cancelAnimationFrame(activeFrame);
      mo.disconnect();
      if (ro) ro.disconnect();
      xSp.stop();
      ySp.stop();
      wSp.stop();
      hSp.stop();
      liftSp.stop();
      bar.removeEventListener("pointerdown", onDown);
      bar.removeEventListener("click", onNavigate);
      window.removeEventListener("pageshow", onRestore);
      bar.removeAttribute("data-lg-segmented");
      bar.removeAttribute("data-lifted");
      if (indicator.parentNode === bar) bar.removeChild(indicator);
    });
  }

  // ------------------------------------------------------------------
  // Range Slider Liquid Glass Progress & Active Lens
  // ------------------------------------------------------------------
  var boundSliders = new WeakMap();

  function bindSlider(input) {
    if (!input || boundSliders.has(input)) return;
    function syncProgress() {
      var min = parseFloat(input.min);
      var max = parseFloat(input.max);
      var val = parseFloat(input.value);
      if (!isFinite(min)) min = 0;
      if (!isFinite(max) || max <= min) max = 100;
      if (!isFinite(val)) val = min;
      var pct = clamp((val - min) / (max - min), 0, 1);
      input.style.setProperty("--lg-progress", pct.toFixed(4));
    }
    function onDown() {
      input.setAttribute("data-lg-slider-active", "1");
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    }
    function onUp() {
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      input.removeAttribute("data-lg-slider-active");
    }

    syncProgress();
    input.addEventListener("input", syncProgress);
    input.addEventListener("change", syncProgress);
    input.addEventListener("pointerdown", onDown);

    boundSliders.set(input, function cleanup() {
      input.removeEventListener("input", syncProgress);
      input.removeEventListener("change", syncProgress);
      input.removeEventListener("pointerdown", onDown);
      onUp();
      input.style.removeProperty("--lg-progress");
    });
  }

  // ------------------------------------------------------------------
  // Menu Drop-Morph & Sliding Highlight Plate (inspired by menu.tsx)
  // ------------------------------------------------------------------
  var MENU_SELECTORS = "[data-nav-dropdown-panel], .vs-pop, .vd-menu-pop, .chat-ctx-menu, #chat-action-menu";
  var boundMenus = new Map();

  function bindMenuSurface(menu) {
    if (!menu || boundMenus.has(menu)) return;
    var plate = document.createElement("span");
    plate.className = "lg-menu-plate";
    plate.setAttribute("aria-hidden", "true");
    if (getComputedStyle(menu).position === "static") {
      menu.style.position = "relative";
    }
    menu.prepend(plate);

    function showPlate(item) {
      if (!item || !menu.contains(item)) {
        plate.style.opacity = "0";
        return;
      }
      var mr = menu.getBoundingClientRect();
      var ir = item.getBoundingClientRect();
      if (!mr.width || !ir.width) return;
      plate.style.width = ir.width.toFixed(1) + "px";
      plate.style.height = ir.height.toFixed(1) + "px";
      plate.style.transform =
        "translate3d(" + (ir.left - mr.left).toFixed(1) + "px, " + (ir.top - mr.top).toFixed(1) + "px, 0)";
      plate.style.opacity = "1";
    }

    var plateFrame = 0;
    var hoveredItem;
    function paintPlate() {
      plateFrame = 0;
      showPlate(hoveredItem);
      hoveredItem = null;
    }

    function hidePlate() {
      cancelAnimationFrame(plateFrame);
      plateFrame = 0;
      hoveredItem = null;
      plate.style.opacity = "0";
    }

    function onPointerMove(evt) {
      if (!isGlobalGlassOn()) return;
      var item = evt.target && evt.target.closest ? evt.target.closest("a, button, [role='menuitem']") : null;
      if (!item || !menu.contains(item) || item.matches(":disabled, .hidden")) return hidePlate();
      hoveredItem = item;
      if (!plateFrame) plateFrame = requestAnimationFrame(paintPlate);
    }

    function onFocusIn(evt) {
      if (!isGlobalGlassOn()) return;
      var item = evt.target && evt.target.closest ? evt.target.closest("a, button, [role='menuitem']") : null;
      if (item && menu.contains(item)) {
        hidePlate();
        showPlate(item);
      }
    }

    menu.addEventListener("pointermove", onPointerMove, { passive: true });
    menu.addEventListener("pointerleave", hidePlate);
    menu.addEventListener("focusin", onFocusIn);
    menu.addEventListener("focusout", hidePlate);

    boundMenus.set(menu, function cleanup() {
      cancelAnimationFrame(plateFrame);
      menu.removeEventListener("pointermove", onPointerMove);
      menu.removeEventListener("pointerleave", hidePlate);
      menu.removeEventListener("focusin", onFocusIn);
      menu.removeEventListener("focusout", hidePlate);
      menu.removeAttribute("data-lg-menu-open");
      if (plate.parentNode === menu) menu.removeChild(plate);
    });
  }

  function triggerMenuOpenAnim(menu) {
    if (!menu || prefersReducedMotion() || !isGlobalGlassOn()) return;
    if (menu.classList.contains("hidden")) return;
    var r = menu.getBoundingClientRect();
    var rise = r.bottom > window.innerHeight - 16 && r.top > r.height;
    var isRtl = (getComputedStyle(menu).direction || document.documentElement.dir) === "rtl";
    menu.style.transformOrigin = (isRtl ? "top left" : "top right");
    if (rise) menu.style.transformOrigin = isRtl ? "bottom left" : "bottom right";
    menu.removeAttribute("data-lg-menu-open");
    void menu.offsetWidth;
    menu.setAttribute("data-lg-menu-open", "1");
  }

  // ------------------------------------------------------------------
  // Draggable Bottom Sheet Physics (ported from 0kzh/glisse src/sheet.tsx)
  // ------------------------------------------------------------------
  var SHEET_SELECTORS = "#chat-action-menu, .chat-sheet";
  var boundSheets = new Map();

  function rubberBand(past, room) {
    return (1 - 1 / ((past * 0.55) / Math.max(1, room) + 1)) * room;
  }

  function bindSheet(sheet) {
    if (!sheet || boundSheets.has(sheet)) return;
    var backdrop = sheet.closest("#chat-action-backdrop") || sheet.parentElement;
    var yVal = 0;
    var ySpring = createSpring(0, 380, 39, function (v) {
      yVal = v;
      if (Math.abs(v) < 0.25 && !drag) {
        sheet.style.removeProperty("translate");
        if (backdrop && backdrop.id === "chat-action-backdrop") backdrop.style.removeProperty("background-color");
      } else {
        sheet.style.translate = "0 " + v.toFixed(2) + "px";
        if (backdrop && backdrop.id === "chat-action-backdrop") {
          var h = Math.max(120, sheet.offsetHeight);
          var fade = clamp(1 - Math.max(0, v) / h, 0, 1);
          backdrop.style.backgroundColor = "rgba(10, 14, 24, " + (0.42 * fade).toFixed(3) + ")";
        }
      }
    });

    var drag = null;

    function onDown(evt) {
      if (!isGlobalGlassOn() || !isMobileViewport()) return;
      if (!evt.isPrimary || evt.button !== 0) return;
      if (evt.target && evt.target.closest("input, textarea, select, [contenteditable]")) return;
      var handle = evt.target && evt.target.closest(".chat-action-handle");
      if (!handle && sheet.scrollTop > 0) return;
      drag = { id: evt.pointerId, startY: evt.clientY, held: false, trail: [] };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    }

    function onMove(evt) {
      if (!drag || evt.pointerId !== drag.id) return;
      var dy = evt.clientY - drag.startY;
      if (!drag.held) {
        if (Math.abs(dy) < 5) return;
        drag.held = true;
        sheet.setAttribute("data-dragging", "1");
      }
      var room = Math.max(120, sheet.offsetHeight);
      var next = dy < 0 ? -rubberBand(-dy, room * 0.4) : dy;
      drag.trail.push([evt.timeStamp, evt.clientY]);
      if (drag.trail.length > 6) drag.trail.shift();
      ySpring.set(next, true);
    }

    function onUp(evt) {
      if (!drag || (evt && evt.pointerId !== drag.id)) return;
      var d = drag;
      drag = null;
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      sheet.removeAttribute("data-dragging");
      if (!d.held) return;
      if (!evt) return ySpring.set(0, true);

      var recent = d.trail.filter(function (pt) { return (evt ? evt.timeStamp : pt[0]) - pt[0] <= 100; });
      var speed = 0;
      if (recent.length >= 2) {
        var f = recent[0];
        var l = recent[recent.length - 1];
        if (l[0] > f[0]) speed = (l[1] - f[1]) / (l[0] - f[0]);
      }
      var threshold = Math.max(60, sheet.offsetHeight * 0.25);
      if (speed > 0.4 || yVal > threshold) {
        ySpring.set(0, true);
        if (backdrop && backdrop.id === "chat-action-backdrop") {
          backdrop.click();
        }
      } else {
        ySpring.tune(380, 31);
        ySpring.set(0);
      }
    }

    sheet.addEventListener("pointerdown", onDown);
    boundSheets.set(sheet, function cleanup() {
      onUp(null);
      ySpring.stop();
      sheet.removeEventListener("pointerdown", onDown);
      sheet.removeAttribute("data-dragging");
      sheet.style.removeProperty("translate");
    });
  }

  // ------------------------------------------------------------------
  // Component Discovery & Refraction Registry
  // ------------------------------------------------------------------
  var CHROME_SELECTORS = [
    ".vs-topbar",
    "body > nav:not(.st-bottom-nav)",
    ".vs-sidebar",
    ".vt-footer",
    ".st-bottom-nav",
    ".chat-header",
    ".chat-composer-bar",
    ".chat-date-sep > span",
    ".chat-jump-latest",
    ".chat-search-bar",
    "#chat-action-menu",
    ".chat-lightbox-btn",
    ".chat-toast",
    ".vp-readonly-toast",
    "#student-payment-live-toast",
    "#vt-appearance-status",
    "#cp-floating-trigger",
    "#cp-modal",
    "[data-nav-dropdown-panel]",
    ".vs-pop",
    ".vd-menu-pop",
    ".chat-ctx-menu",
    ".chat-sheet",
    "#mobile-menu",
    "#vt-error-modal > div",
    "#new-chat-modal > div",
    "#add-task-modal > div",
    "#edit-task-modal > div",
    "#modal-container > div",
    ".org-modal",
    ".vt-ai-trigger-btn",
    ".vt-ai-panel",
    ".vt-lg-preview-bar",
    ".vt-lg-preview-card",
    ".vt-lg-preview-pill",
    ".vt-ag-sim-composer",
    ".vt-ag-mode-switch",
    ".vd-tabs",
    ".s360-tabs-bar",
    ".st-tabs",
    ".vs-header-search",
    ".cp-input-shell",
    ".vd-search",
    ".vd-triage",
    ".vd-kpi",
    ".s360-hero",
    ".s360-kpi-card",
    ".s360-card",
    ".st-panel",
    ".st-banner",
    ".st-focus-panel",
    ".st-cadence-panel",
    ".st-next-spotlight",
    "#calendar-root > div.bg-white",
    "#calendar-root div.inline-flex",
    "#vt-appearance-root > div.bg-white",
    "#vt-appearance-root section.bg-white",
    "#vt-appearance-root .xl\\:sticky > div.bg-white",
    ".lg-glass",
  ].join(",");

  // Only controls with the radial ::after highlight need pointer coordinates.
  var SHEEN_SELECTORS = [
    ".vs-header-btn",
    ".st-btn",
    ".vd-btn",
    ".s360-action-btn",
    ".vt-theme-btn",
    "#cp-floating-trigger",
    ".chat-jump-latest",
    ".vt-ai-trigger-btn",
    "[data-lg-interactive]",
  ].join(",");

  var INTERACTIVE_SELECTORS = [
    SHEEN_SELECTORS,
    ".chat-lightbox-btn",
    ".st-bnav-item",
    ".st-pill",
    ".vd-chip",
    ".vt-lg-preview-pill",
    ".vt-ag-sim-rail-item",
    ".vt-ag-sim-btn",
    ".vt-ag-card",
    ".vt-ag-opt-card",
    "#calendar-root a.px-3",
    "#calendar-root a.p-1\\.5",
    "#calendar-root button",
    "main button.bg-indigo-600",
    "main a.bg-indigo-600",
    ".lg-interactive",
  ].join(",");

  // Hero floating chrome eligible for active Snell's Law SVG refraction (capped for high FPS)
  var REFRACT_HERO_SELECTORS = [
    ".vs-topbar",
    "body > nav:not(.st-bottom-nav)",
    ".st-bottom-nav",
    ".chat-header",
    ".chat-composer-bar",
    ".chat-date-sep > span",
    ".chat-jump-latest",
    ".chat-lightbox-btn",
    "#cp-floating-trigger",
    ".vt-ai-trigger-btn",
    ".vt-ag-mode-switch",
    ".vd-tabs",
    ".vs-header-search",
    ".vt-lg-preview-bar",
    ".vt-lg-preview-card",
    ".vt-lg-preview-pill",
    ".vt-ag-sim-composer",
    ".lg-glass",
  ].join(",");

  var trackedEls = new Set();
  var visibleEls = new Set();
  var glassIO = null;
  var glassRO = null;
  var fittedSizes = new WeakMap();
  var resized = new Set();
  var scanRoots = new Set();
  // The SVG budget spans all scans, including incremental intersections,
  // HTMX swaps and resize callbacks. A null ID reserves a pending scroll fit.
  var appliedFilters = new Map();
  var waitingFilters = new Set();
  var refillFrame = 0;
  var docObserversStarted = false;
  var mutObserver = null;
  var htmlObserver = null;
  var scrollRaf = 0;

  function hasGlassAncestor(el) {
    for (var at = el.parentElement; at && at !== document.body; at = at.parentElement) {
      if (at.getAttribute("data-lg-surface") === "1") {
        if (at.matches("#cp-modal, .chat-sheet, dialog, [data-nav-dropdown-panel], .vs-pop, .vd-menu-pop")) {
          return false;
        }
        return true;
      }
    }
    return false;
  }

  function filterLimit() {
    return isMobileViewport() ? MAX_REFRACT_MOBILE : MAX_REFRACT_DESKTOP;
  }

  function refillFilters() {
    refillFrame = 0;
    var limit = filterLimit();
    for (var el of waitingFilters) {
      if (appliedFilters.size >= limit) break;
      waitingFilters.delete(el);
      if (visibleEls.has(el) && el.isConnected) fitSurfaces([el], false);
    }
  }

  function clearRefraction(el) {
    waitingFilters.delete(el);
    pendingRefractEls.delete(el);
    if (appliedFilters.delete(el)) {
      el.style.removeProperty("--lg-filter");
      if (waitingFilters.size && !refillFrame) refillFrame = requestAnimationFrame(refillFilters);
    }
    if (el.hasAttribute("data-drawn")) webglFallback.clearEl(el);
  }

  function fitSurfaces(elements, moving) {
    if (!elements.length) return;
    // Mark parents before testing nesting. Avoid invalidating styles between
    // consecutive size reads, especially during the initial page transition.
    elements.forEach(function (el) {
      if (!el.hasAttribute("data-lg-surface")) el.setAttribute("data-lg-surface", "1");
    });
    elements.forEach(function (el) {
      var within = hasGlassAncestor(el);
      if (within !== el.hasAttribute("data-within")) el.toggleAttribute("data-within", within);
    });
    var writes = [];
    var count = 0;
    elements.forEach(function (el) {
      if (applyGlassToEl(el, moving, count, writes)) count++;
    });
    writes.forEach(function (commit) { commit(); });
  }

  function applyGlassToEl(el, moving, refractedCount, writes) {
    if (!el || !el.isConnected) return false;
    if ((!isGlobalGlassOn() && !isInPreview(el)) || prefersReducedTransparency()) {
      removeGlassFromEl(el);
      return false;
    }

    var style = getComputedStyle(el);
    var shape = shapeOf(el, style);
    if (!shape) {
      clearRefraction(el);
      return false;
    }
    var mobile = isMobileViewport();
    var density = mobile ? 1 : Math.min(window.devicePixelRatio || 1, 1.5);
    fittedSizes.set(el, shape);
    resized.delete(el);
    paintRim(el, moving, shape, style, density, writes);

    // Determine whether this surface receives live optical refraction (strict hero budget for high FPS)
    var chromium = isChromium();
    var canRefract =
      !el.hasAttribute("data-within") &&
      !isRefractionFlat(el) &&
      shape.width * shape.height <= VAST_AREA &&
      el.matches(REFRACT_HERO_SELECTORS) &&
      (chromium || refractedCount < filterLimit());

    if (!canRefract) {
      clearRefraction(el);
      return false;
    }

    if (chromium && !appliedFilters.has(el)) {
      if (appliedFilters.size >= filterLimit()) {
        waitingFilters.add(el);
        return false;
      }
      waitingFilters.delete(el);
      appliedFilters.set(el, null);
    }

    var bendRaw = parseFloat(style.getPropertyValue(GLASS_OPTS.strengthProperty));
    var bendStrength = isFinite(bendRaw) ? bendRaw : GLASS_OPTS.strength;
    var dispRaw = parseFloat(style.getPropertyValue(GLASS_OPTS.dispersionProperty));
    var dispersion = mobile ? 0 : (isFinite(dispRaw) ? Math.max(0, dispRaw) : GLASS_OPTS.dispersion);
    var depth = depthOf(shape, GLASS_OPTS, style);
    var reach = bendStrength * depth;

    if (chromium) {
      var filterId = getOrCreateBackdropFilter(el, shape, reach, dispersion, density, writes);
      if (filterId) {
        pendingRefractEls.delete(el);
        if (appliedFilters.get(el) === filterId) return true;
        appliedFilters.set(el, filterId);
        writes.push(function () {
          el.style.setProperty("--lg-filter", 'url("#' + filterId + '") var(--lg-finish, brightness(var(--lg-gain, 1)) saturate(var(--lg-saturate, 1.5)))');
        });
        return true;
      }
      if (!pendingRefractEls.has(el)) clearRefraction(el);
    } else if (!moving && !isInPreview(el)) {
      // Non-Chromium WebGL2 fallback over <canvas data-glisse-backdrop>
      return webglFallback.drawEl(el, shape, reach, dispersion);
    }
    return false;
  }

  function removeGlassFromEl(el) {
    if (!el) return;
    el.removeAttribute("data-lg-surface");
    el.removeAttribute("data-within");
    el.removeAttribute("data-rim");
    el.style.removeProperty("--lg-rim");
    clearRefraction(el);
    paintedRims.delete(el);
    fittedSizes.delete(el);
    resized.delete(el);
    var cleanup = boundInteractive.get(el);
    if (cleanup) {
      cleanup();
      boundInteractive.delete(el);
    }
  }

  function refreshAllSurfaces(moving) {
    if (!hasActiveSurface() || prefersReducedTransparency()) {
      teardownAll();
      return;
    }
    paintBackdropCanvas();
    // A viewport change can lower the budget. Reassign only the excess.
    var limit = filterLimit();
    if (appliedFilters.size > limit) {
      Array.from(appliedFilters.keys()).slice(limit).forEach(clearRefraction);
    }
    visibleEls.forEach(function (el) { if (!el.isConnected) untrack(el); });
    fitSurfaces(Array.from(visibleEls), Boolean(moving));
  }

  function untrack(el) {
    if (glassIO) glassIO.unobserve(el);
    if (glassRO) glassRO.unobserve(el);
    trackedEls.delete(el);
    visibleEls.delete(el);
    removeGlassFromEl(el);
  }

  function ensureObservers() {
    if (!glassIO && typeof IntersectionObserver !== "undefined") {
      glassIO = new IntersectionObserver(function (entries) {
        var entering = [];
        entries.forEach(function (entry) {
          var el = entry.target;
          if (!trackedEls.has(el)) return;
          if (!el.isConnected) return untrack(el);
          if (!entry.isIntersecting) {
            visibleEls.delete(el);
            resized.delete(el);
            clearRefraction(el);
            if (glassRO) glassRO.unobserve(el);
          } else if (!visibleEls.has(el)) {
            visibleEls.add(el);
            if (glassRO) glassRO.observe(el);
            entering.push(el);
          }
        });
        fitSurfaces(entering, false);
      }, { rootMargin: "80px 0px" });
    }
    if (!glassRO && typeof ResizeObserver !== "undefined") {
      glassRO = new ResizeObserver(function (entries) {
        var changed = false;
        var writes = [];
        entries.forEach(function (entry) {
          var el = entry.target;
          if (!visibleEls.has(el) || !el.isConnected) return;
          // The observer also reports the initial size. Do not fit the same
          // pane a second time, or compile filters at intermediate sizes.
          var previous = fittedSizes.get(el);
          if (previous && previous.width === el.offsetWidth && previous.height === el.offsetHeight) return;
          var style = getComputedStyle(el);
          var shape = shapeOf(el, style);
          if (!shape) return;
          fittedSizes.set(el, shape);
          paintRim(el, true, shape, style, isMobileViewport() ? 1 : Math.min(window.devicePixelRatio || 1, 1.5), writes);
          resized.add(el);
          changed = true;
        });
        writes.forEach(function (commit) { commit(); });
        if (changed) scheduleRefit();
      });
    }
  }

  function scanSurfaces(root) {
    var scope = root && root.querySelectorAll ? root : document;
    function each(selector, bind) {
      if (scope.matches && scope.matches(selector)) bind(scope);
      scope.querySelectorAll(selector).forEach(bind);
    }

    // Authentic switch lifting-lens always binds on .lg-switch (used on Appearance page too)
    each(".lg-switch", bindSwitch);

    if (!hasActiveSurface() || prefersReducedTransparency()) {
      return;
    }

    ensureObservers();
    // Fragment swaps and menu toggles don't change the root palette.
    if (scope === document || !lastBackdropKey) paintBackdropCanvas();

    var selector = isGlobalGlassOn() ? CHROME_SELECTORS :
      '.vt-lg-preview-shell[data-lg-preview="on"] :is(.vt-lg-preview-bar, .vt-lg-preview-card, .vt-lg-preview-pill, .vt-ag-sim-composer, .lg-glass)';
    var ready = [];
    // Read initial bounds together before any style writes. Fit the first
    // viewport synchronously and let intersection events bring in the rest.
    each(selector, function (el) {
      if (el.closest("table") || el.matches("input, select, textarea")) return;
      if (!trackedEls.has(el)) {
        trackedEls.add(el);
        if (glassIO) {
          glassIO.observe(el);
          var rect = el.getBoundingClientRect();
          if (!rect.width || !rect.height || rect.bottom < -80 || rect.top > window.innerHeight + 80 ||
              rect.right < 0 || rect.left > window.innerWidth) return;
        }
        visibleEls.add(el);
        if (glassRO) glassRO.observe(el);
      }
      if (visibleEls.has(el)) ready.push(el);
    });
    fitSurfaces(ready, false);

    if (isGlobalGlassOn()) {
      each(INTERACTIVE_SELECTORS, bindPress);
      each(SEGMENTED_SELECTORS, bindSegmentedBar);
      each('input[type="range"]', bindSlider);
      each(MENU_SELECTORS, bindMenuSurface);
      each(SHEET_SELECTORS, bindSheet);
    } else {
      each('.vt-lg-preview-shell[data-lg-preview="on"] :is(.vt-lg-preview-pill, .vt-ag-sim-rail-item, .vt-ag-sim-btn)', bindPress);
      each('.vt-lg-preview-shell[data-lg-preview="on"] .vt-ag-sim-range-group', bindSegmentedBar);
    }
  }

  function teardownAll() {
    clearTimeout(resizeDebounce);
    clearTimeout(scrollCalmTimer);
    cancelAnimationFrame(scrollFitFrame);
    scrollFitFrame = 0;
    cancelAnimationFrame(scanRaf);
    cancelAnimationFrame(scrollRaf);
    scanRaf = scrollRaf = 0;
    scrollUntil = scrollCalmTimer = 0;
    viewportChanged = false;
    scanRoots.clear();
    resized.clear();
    cancelAnimationFrame(refillFrame);
    refillFrame = 0;
    waitingFilters.clear();
    pendingRefractEls.clear();
    trackedEls.forEach(function (el) { removeGlassFromEl(el); });
    trackedEls.clear();
    visibleEls.clear();
    // Buttons and pills also bind press springs without being glass surfaces.
    document.querySelectorAll(INTERACTIVE_SELECTORS).forEach(function (el) {
      var cleanup = boundInteractive.get(el);
      if (cleanup) {
        cleanup();
        boundInteractive.delete(el);
      }
    });
    boundSegmented.forEach(function (cleanup) { cleanup(); });
    boundSegmented.clear();
    boundMenus.forEach(function (cleanup) { cleanup(); });
    boundMenus.clear();
    boundSheets.forEach(function (cleanup) { cleanup(); });
    boundSheets.clear();
    document.querySelectorAll('input[type="range"]').forEach(function (el) {
      var cleanup = boundSliders.get(el);
      if (cleanup) {
        cleanup();
        boundSliders.delete(el);
      }
    });
    if (glassIO) { glassIO.disconnect(); glassIO = null; }
    if (glassRO) { glassRO.disconnect(); glassRO = null; }
    webglFallback.releaseBackdrop();
    if (svgRoot) {
      svgRoot.remove();
      svgRoot = null;
      svgDefs = null;
      filterCache.clear();
    }
    var canvas = document.getElementById("vt-glisse-backdrop");
    if (canvas && canvas.tagName === "CANVAS") {
      canvas.style.removeProperty("transform");
      canvas.width = canvas.height = 1;
    }
    lastBackdropKey = "";
  }

  function finishScroll() {
    scrollCalmTimer = scrollFitFrame = 0;
    if (!pendingRefractEls.size || !hasActiveSurface()) return;
    var remaining = scrollUntil - performance.now();
    if (remaining > 0) {
      scrollCalmTimer = setTimeout(finishScroll, remaining);
      return;
    }
    // Only cache misses enter this queue. Avoid a burst of synchronous
    // displacement-map builds and PNG encodes on the first frame at rest.
    for (var el of pendingRefractEls) {
      pendingRefractEls.delete(el);
      if (!el.isConnected || !visibleEls.has(el)) {
        clearRefraction(el);
        continue;
      }
      fitSurfaces([el], false);
      break;
    }
    if (pendingRefractEls.size) scrollFitFrame = requestAnimationFrame(finishScroll);
  }

  var lastScrolled;
  function updateScrollBars() {
    scrollRaf = 0;
    lastScrolled = window.scrollY > 8;
    var scrolled = lastScrolled ? "true" : "false";
    var topNav = document.querySelector("body > nav:not(.st-bottom-nav), .vs-topbar");
    if (topNav && topNav.getAttribute("data-lg-scrolled") !== scrolled) {
      topNav.setAttribute("data-lg-scrolled", scrolled);
    }
    document.querySelectorAll(".lg-glass-bar").forEach(function (bar) {
      if (bar.getAttribute("data-lg-scrolled") !== scrolled) {
        bar.setAttribute("data-lg-scrolled", scrolled);
      }
    });
  }

  var resizeDebounce = 0;
  var viewportChanged = false;

  function scheduleRefit() {
    clearTimeout(resizeDebounce);
    resizeDebounce = setTimeout(function () {
      if (viewportChanged) {
        viewportChanged = false;
        refreshAllSurfaces(false);
      } else {
        fitSurfaces(Array.from(resized), false);
      }
      resized.clear();
    }, 140);
  }

  function onResize() {
    if (!hasActiveSurface()) return;
    viewportChanged = true;
    scheduleRefit();
  }

  function startDocObservers() {
    if (docObserversStarted) return;
    docObserversStarted = true;

    function scheduleScan(target) {
      scanRoots.add(target || document);
      if (scanRaf) return;
      scanRaf = requestAnimationFrame(function () {
        scanRaf = 0;
        if (hasActiveSurface()) {
          if (scanRoots.has(document)) scanSurfaces(document);
          else scanRoots.forEach(function (root) {
            if (root.isConnected) scanSurfaces(root);
          });
        }
        scanRoots.clear();
      });
    }

    // The theme controls dispatch events and update HTML attributes together.
    // Reuse the same palette/geometry caches and run a single scan per frame.
    function themeChanged() {
      if (hasActiveSurface() && !prefersReducedTransparency()) {
        if (isGlobalGlassOn()) updateScrollBars();
        scheduleScan(document);
      } else if (trackedEls.size || lastBackdropKey || scanRaf) {
        teardownAll();
      }
    }
    htmlObserver = new MutationObserver(themeChanged);
    htmlObserver.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-vt-liquid-glass", "data-theme", REFRACT_ATTR],
    });

    // Re-fit overlays/modals/command-palette when toggled open
    mutObserver = new MutationObserver(function (muts) {
      if (!isGlobalGlassOn()) return;
      for (var i = 0; i < muts.length; i++) {
        var t = muts[i].target;
        if (t && t.matches && t.matches("#cp-backdrop, #chat-action-backdrop, #chat-action-menu, .chat-sheet, [data-nav-dropdown-panel], .vs-pop, .vd-menu-pop, .chat-ctx-menu, #mobile-menu, #vt-error-modal, #new-chat-modal, #add-task-modal, #edit-task-modal, #modal-container, .vt-ai-panel, .vt-lg-preview-shell")) {
          if (t.matches(".vt-lg-preview-shell")) {
            scheduleScan(t);
          } else {
            if (t.matches(MENU_SELECTORS) && !t.classList.contains("hidden")) {
              triggerMenuOpenAnim(t);
            } else if (t.id === "chat-action-backdrop" && !t.classList.contains("hidden")) {
              var menuEl = t.querySelector("#chat-action-menu");
              if (menuEl) triggerMenuOpenAnim(menuEl);
            }
            scheduleScan(t);
          }
        }
      }
    });
    mutObserver.observe(document.body, {
      attributes: true,
      subtree: true,
      attributeFilter: ["class", "hidden", "data-lg-preview", "open"],
    });

    // Element scroll events do not bubble. Capture them too, so chat and
    // other overflow containers never compile uncached lenses mid-scroll.
    window.addEventListener("scroll", function (event) {
      if (!isGlobalGlassOn()) return;
      scrollUntil = performance.now() + 120;
      if (event.target !== document && event.target !== window) return;
      if (!scrollRaf && (window.scrollY > 8) !== lastScrolled) {
        scrollRaf = requestAnimationFrame(updateScrollBars);
      }
    }, { passive: true, capture: true });
    window.addEventListener("resize", onResize, { passive: true });
    window.addEventListener("vt:theme-mode-changed", themeChanged);
    window.addEventListener("vt:liquid-glass-changed", themeChanged);
    var bindings = [boundInteractive, boundSegmented, boundMenus, boundSheets, boundSliders];
    // HTMX fires this event for each outgoing node, including descendants.
    document.addEventListener("htmx:beforeCleanupElement", function (evt) {
      var el = (evt.detail && evt.detail.elt) || evt.target;
      if (trackedEls.has(el)) untrack(el);
      scanRoots.delete(el);
      bindings.forEach(function (map) {
        var dispose = map.get(el);
        if (!dispose) return;
        dispose();
        map.delete(el);
      });
    });
    document.addEventListener("htmx:afterSwap", function (evt) {
      if (!hasActiveSurface()) return;
      scheduleScan(evt && evt.target ? evt.target : document);
    });
    document.addEventListener("htmx:afterSettle", function (evt) {
      if (!hasActiveSurface()) return;
      scheduleScan(evt && evt.target ? evt.target : document);
    });
  }

  function init() {
    startDocObservers();
    updateScrollBars();
    scanSurfaces(document);
  }

  window.ValhallaGlisse = {
    scan: scanSurfaces,
    refresh: refreshAllSurfaces,
    teardown: teardownAll,
    paintBackdrop: paintBackdropCanvas,
  };

  if (document.readyState === "loading") {
    // The enabled theme loads in the head. Fit the completed markup as soon
    // as parsing ends, before unrelated deferred scripts and DOMContentLoaded.
    document.addEventListener("readystatechange", init, { once: true });
  } else {
    init();
  }
})();
