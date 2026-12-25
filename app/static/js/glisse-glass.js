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
  var MOBILE_REFRACT_CAP = 16;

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

  function prefersReducedMotion() {
    try {
      return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    } catch (_) {
      return false;
    }
  }

  function prefersReducedTransparency() {
    try {
      return Boolean(
        window.matchMedia &&
          window.matchMedia("(prefers-reduced-transparency: reduce), (prefers-contrast: more)").matches
      );
    } catch (_) {
      return false;
    }
  }

  function isMobileViewport() {
    try {
      return (
        window.innerWidth < 768 ||
        Boolean(window.matchMedia && window.matchMedia("(pointer: coarse)").matches)
      );
    } catch (_) {
      return window.innerWidth < 768;
    }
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

  function depthOf(shape, opts) {
    var d = opts.depth * Math.min(shape.width, shape.height);
    return opts.maxDepth !== undefined ? Math.min(d, opts.maxDepth) : d;
  }

  // ------------------------------------------------------------------
  // Colour parsing helper
  // ------------------------------------------------------------------
  var paletteCtx = null;

  function getPaletteCtx() {
    if (!paletteCtx) {
      var c = document.createElement("canvas");
      c.width = c.height = 1;
      paletteCtx = c.getContext("2d", { willReadFrequently: true });
    }
    return paletteCtx;
  }

  function parseColour(colour) {
    var ctx = getPaletteCtx();
    if (!ctx) return [0, 0, 0, 0];
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = "#0000";
    ctx.fillStyle = colour || "transparent";
    ctx.fillRect(0, 0, 1, 1);
    var d = ctx.getImageData(0, 0, 1, 1).data;
    return [d[0], d[1], d[2], d[3] / 255];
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
  // Ambient Refractive Backdrop Painter (zero continuous animation cost)
  // ------------------------------------------------------------------
  var lastBackdropKey = "";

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
    ctx.strokeStyle = isDark ? "rgba(255,255,255,0.12)" : "rgba(255,255,255,0.52)";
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
    var acrossData = new Uint8ClampedArray(cols * rows * 4);
    var downData = new Uint8ClampedArray(cols * rows * 4);
    var maskData = new Uint8ClampedArray(cols * rows * 4);
    var edge = { distance: 0, x: 0, y: 0 };

    for (var row = 0; row < rows; row++) {
      var y = ((row + 0.5) / rows) * height - hh;
      for (var col = 0; col < cols; col++) {
        var x = ((col + 0.5) / cols) * width - hw;
        var idx = (row * cols + col) * 4;
        edgeOf(x, y, hw, hh, radius, exponent, edge);
        var eDist = edge.distance;
        if (eDist >= 0) {
          acrossData[idx] = acrossData[idx + 1] = acrossData[idx + 2] = 128;
          acrossData[idx + 3] = 255;
          downData[idx] = downData[idx + 1] = downData[idx + 2] = 128;
          downData[idx + 3] = 255;
          maskData[idx] = maskData[idx + 1] = maskData[idx + 2] = 128;
          maskData[idx + 3] = 0;
          continue;
        }
        var dIn = -eDist;
        var amount = depth > 0 && dIn < depth ? bezelAt(dIn / depth) : 0;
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
        acrossData[idx] = acrossData[idx + 1] = acrossData[idx + 2] = gx;
        acrossData[idx + 3] = 255;
        downData[idx] = downData[idx + 1] = downData[idx + 2] = gy;
        downData[idx + 3] = 255;
        var bendsAlpha = Math.round(255 * Math.min(1, amount * 20, dIn));
        maskData[idx] = maskData[idx + 1] = maskData[idx + 2] = 128;
        maskData[idx + 3] = bendsAlpha;
      }
    }

    var canvas = document.createElement("canvas");
    canvas.width = cols;
    canvas.height = rows;
    var ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    var img = ctx.createImageData(cols, rows);
    function toPng(arr) {
      img.data.set(arr);
      ctx.putImageData(img, 0, 0);
      return canvas.toDataURL();
    }
    return {
      across: toPng(acrossData),
      down: toPng(downData),
      mask: toPng(maskData),
    };
  }

  function getOrCreateBackdropFilter(shape, reach, dispersion, density) {
    var mapKey = [
      shape.width,
      shape.height,
      Math.round(shape.radius * 2) / 2,
      shape.exponent,
      density,
    ].join("|");
    var filterKey = mapKey + "|" + reach.toFixed(1) + "|" + dispersion.toFixed(2);
    var cached = filterCache.get(filterKey);
    if (cached) return cached;

    var maps = lensMapCache.get(mapKey);
    if (!maps) {
      maps = buildLensMaps(shape, GLASS_OPTS, density);
      if (!maps) return null;
      if (lensMapCache.size > 48) lensMapCache.clear();
      lensMapCache.set(mapKey, maps);
    }

    var w = shape.width;
    var h = shape.height;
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

    filter.appendChild(imgPrim(maps.across, "across"));
    filter.appendChild(imgPrim(maps.down, "down"));
    filter.appendChild(imgPrim(maps.mask, "raw"));
    filter.appendChild(makeSvgEl("feFlood", { "flood-color": "rgb(128,128,128)", result: "neutral" }));

    var pulls = ["across", "down"];
    for (var p = 0; p < pulls.length; p++) {
      var name = pulls[p];
      filter.appendChild(
        makeSvgEl("feComposite", {
          in: name,
          in2: "neutral",
          operator: "over",
          result: name + "-grey",
        })
      );
      var ct = makeSvgEl("feComponentTransfer", { in: name + "-grey", result: name + "-pull" });
      ct.appendChild(makeSvgEl("feFuncA", { type: "linear", slope: 0, intercept: 0.5 }));
      filter.appendChild(ct);
    }

    var spectrum = [1 + 0.2 * dispersion, 1 + 0.1 * dispersion, 1.0];
    for (var i = 0; i < 3; i++) {
      var sc = (reach * spectrum[i]).toFixed(3);
      filter.appendChild(
        makeSvgEl("feDisplacementMap", {
          in: "SourceGraphic",
          in2: "across-pull",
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
          in2: "down-pull",
          xChannelSelector: "A",
          yChannelSelector: "R",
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
    filter.appendChild(makeSvgEl("feComposite", { in: "bent", in2: "raw", operator: "in", result: "inside" }));
    filter.appendChild(makeSvgEl("feComposite", { in: "SourceGraphic", in2: "raw", operator: "out", result: "outside" }));
    filter.appendChild(
      makeSvgEl("feComposite", { in: "inside", in2: "outside", operator: "arithmetic", k2: 1, k3: 1 })
    );

    if (filterCache.size > 48) {
      var oldestKey = filterCache.keys().next().value;
      var oldId = filterCache.get(oldestKey);
      var oldNode = document.getElementById(oldId);
      if (oldNode) oldNode.remove();
      filterCache.delete(oldestKey);
    }
    getDefs().appendChild(filter);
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
    var data = new Uint8ClampedArray(cols * rows * 4);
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

    var canvas = document.createElement("canvas");
    canvas.width = cols;
    canvas.height = rows;
    var ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    var img = ctx.createImageData(cols, rows);
    img.data.set(data);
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

  function paintRim(el, moving) {
    var style = getComputedStyle(el);
    var shape = shapeOf(el, style);
    if (!shape) return;
    var tuned = parseFloat(style.getPropertyValue("--lg-rim-shine"));
    var shine = isFinite(tuned) ? clamp(tuned, 0, 1) : 0.13;
    var isAlong = style.getPropertyValue("--lg-rim-lit").trim() === "along";
    var edgeColour = isAlong ? null : parseColour(style.getPropertyValue("--lg-edge").trim() || "transparent");
    var density = isMobileViewport() ? Math.min(window.devicePixelRatio || 1, 2) : Math.min(window.devicePixelRatio || 1, 2);
    var url = moving
      ? slicedRimUrl(shape, shine, edgeColour, density)
      : buildRimDataUrl(shape, shine, edgeColour, density);
    if (!url) return;
    el.style.setProperty("--lg-rim", 'url("' + url + '")');
    el.setAttribute("data-rim", "");
  }

  // ------------------------------------------------------------------
  // WebGL2 Optical Fallback Shader (non-Chromium over <canvas data-glisse-backdrop>)
  // ------------------------------------------------------------------
  var webglFallback = (function () {
    var glStage = undefined;
    var texture = null;
    var lastCanvasVer = -1;

    var VS =
      "#version 300 es\n" +
      "out vec2 st;\n" +
      "void main(){vec2 c=vec2(gl_VertexID==1?3.0:-1.0,gl_VertexID==2?3.0:-1.0);st=vec2(c.x+1.0,1.0-c.y)*0.5;gl_Position=vec4(c,0.0,1.0);}";
    var FS =
      "#version 300 es\n" +
      "precision highp float;\n" +
      "uniform sampler2D under;\n" +
      "uniform vec2 size, origin, span;\n" +
      "uniform float radius, depth, bend, split, saturation, gain;\n" +
      "uniform vec4 tint;\n" +
      "uniform vec3 light;\n" +
      "in vec2 st; out vec4 colour;\n" +
      "float outside(vec2 c,float r){return length(max(c,0.0))+min(max(c.x,c.y),0.0)-r;}\n" +
      "vec3 sampleBg(vec2 pt){return texture(under,clamp((origin+pt)/span,0.0,1.0)).rgb;}\n" +
      "void main(){\n" +
      "  vec2 pt=st*size, from=pt-size*0.5;\n" +
      "  float edge=outside(abs(from)-size*0.5+radius,radius);\n" +
      "  float turn=max(radius,depth);\n" +
      "  vec2 rnd=abs(from)-size*0.5+turn;\n" +
      "  vec2 out_=rnd.x>0.0&&rnd.y>0.0?sign(from)*normalize(rnd):(rnd.x>rnd.y?vec2(sign(from.x),0.0):vec2(0.0,sign(from.y)));\n" +
      "  float x=clamp(-edge/max(depth,0.001),0.0,1.0);\n" +
      "  float pull=bend*(1.0-sqrt(max(0.0,(2.0-x)*x)));\n" +
      "  vec2 base=pt-out_*pull, sp=out_*pull*split;\n" +
      "  vec3 col=vec3(sampleBg(base+sp).r,sampleBg(base).g,sampleBg(base-sp).b);\n" +
      "  col=min(col*gain,1.0);\n" +
      "  float g=dot(col,vec3(0.2126,0.7152,0.0722));\n" +
      "  col=clamp(mix(vec3(g),col,saturation),0.0,1.0);\n" +
      "  vec4 sh=vec4(col,1.0)*(1.0-tint.a)+vec4(tint.rgb*tint.a,tint.a);\n" +
      "  float line=clamp(1.0+edge/light.x,0.0,1.0);\n" +
      "  float key=clamp(dot(out_,vec2(-0.7071,-0.7071)),0.0,1.0);\n" +
      "  float fill=clamp(dot(out_,vec2(0.7071,0.7071)),0.0,1.0);\n" +
      "  float lit=light.y*(0.3+0.7*max(key,0.6*fill))*line*line;\n" +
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
        glStage = { canvas: c, gl: gl, prog: prog };
      } catch (_) {}
      return glStage;
    }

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
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
          gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
        } else {
          gl.bindTexture(gl.TEXTURE_2D, texture);
        }
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, src);
        lastCanvasVer = srcKey;
      }
      var rect = el.getBoundingClientRect();
      var style = getComputedStyle(el);
      var tint = parseColour(style.backgroundColor);
      var sat = parseFloat(style.getPropertyValue("--lg-saturate")) || 1.5;
      var gain = parseFloat(style.getPropertyValue("--lg-gain")) || 1.0;
      var shine = parseFloat(style.getPropertyValue("--lg-rim-shine")) || 0.2;
      var depth = depthOf(shape, GLASS_OPTS) * dpr;

      gl.viewport(0, 0, pw, ph);
      gl.clearColor(0, 0, 0, 0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.uniform2f(gl.getUniformLocation(st.prog, "size"), pw, ph);
      gl.uniform2f(gl.getUniformLocation(st.prog, "origin"), rect.left * dpr, rect.top * dpr);
      gl.uniform2f(gl.getUniformLocation(st.prog, "span"), window.innerWidth * dpr, window.innerHeight * dpr);
      gl.uniform1f(gl.getUniformLocation(st.prog, "radius"), shape.radius * dpr);
      gl.uniform1f(gl.getUniformLocation(st.prog, "depth"), depth);
      gl.uniform1f(gl.getUniformLocation(st.prog, "bend"), reach * dpr * 0.5);
      gl.uniform1f(gl.getUniformLocation(st.prog, "split"), dispersion * 0.16);
      gl.uniform1f(gl.getUniformLocation(st.prog, "saturation"), sat);
      gl.uniform1f(gl.getUniformLocation(st.prog, "gain"), gain);
      gl.uniform4f(gl.getUniformLocation(st.prog, "tint"), tint[0] / 255, tint[1] / 255, tint[2] / 255, Math.min(0.65, tint[3]));
      gl.uniform3f(gl.getUniformLocation(st.prog, "light"), 1.25 * dpr, shine, 5.0 * dpr);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      var outCtx = dst.getContext("2d");
      if (outCtx) {
        outCtx.clearRect(0, 0, pw, ph);
        outCtx.drawImage(st.canvas, 0, 0);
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

    return { drawEl: drawEl, clearEl: clearEl };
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

  function stepSprings(now) {
    springRaf = 0;
    var dt = Math.min(0.1, Math.max(0, (now - springLastTime) / 1000));
    springLastTime = now;
    movingSprings.forEach(function (s) {
      advanceSpring(s, dt);
      if (Math.abs(s.value - s.target) < 1e-4 && Math.abs(s.velocity) < 1e-3) {
        s.value = s.target;
        s.velocity = 0;
        movingSprings.delete(s);
      }
      s.paint(s.value);
    });
    if (movingSprings.size > 0) {
      springRaf = requestAnimationFrame(stepSprings);
    }
  }

  function createSpring(initial, stiffness, damping, paint) {
    var s = { value: initial, target: initial, velocity: 0, stiffness: stiffness, damping: damping, paint: paint };
    return {
      set: function (target, instant) {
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
    if (!el || boundInteractive.has(el)) return;
    var vals = [1, 1, 0, 0];
    var springs = vals.map(function (v, idx) {
      return createSpring(v, FEEL_POINTER.release[0], FEEL_POINTER.release[1], function (next) {
        vals[idx] = next;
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
      });
    });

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

    function onPointerMoveHover(evt) {
      if (!isGlobalGlassOn() && !isInPreview(el)) return;
      if (evt.pointerType === "touch") return;
      var box = el.getBoundingClientRect();
      updateSheen(evt, box);
    }

    function trackDrag(evt) {
      if (!pointerState) return;
      var box = pointerState.box;
      var feel = pointerState.feel;
      updateSheen(evt, box);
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
      window.addEventListener("pointermove", onWindowMove);
      window.addEventListener("pointerup", onWindowUp);
      window.addEventListener("pointercancel", onWindowUp);
      trackDrag(evt);
    }

    function onKeyDown(evt) {
      if (!isGlobalGlassOn() && !isInPreview(el)) return;
      if (evt.repeat || pointerState || (evt.key !== "Enter" && evt.key !== " ")) return;
      if (el.matches(":disabled, [aria-disabled='true']")) return;
      var box = el.getBoundingClientRect();
      el.style.setProperty("--lg-x", "50%");
      el.style.setProperty("--lg-y", "50%");
      el.setAttribute("data-pressed", "");
      var grown = 1 + FEEL_POINTER.grow / Math.max(box.width, box.height, 1);
      drive([grown, grown, 0, 0], FEEL_POINTER.press);
      setTimeout(function () {
        el.removeAttribute("data-pressed");
        drive([1, 1, 0, 0], FEEL_POINTER.release);
      }, 120);
    }

    el.addEventListener("pointermove", onPointerMoveHover, { passive: true });
    el.addEventListener("pointerdown", onPointerDown);
    el.addEventListener("keydown", onKeyDown);

    boundInteractive.set(el, function cleanup() {
      onWindowUp();
      springs.forEach(function (sp) { sp.stop(); });
      el.removeEventListener("pointermove", onPointerMoveHover);
      el.removeEventListener("pointerdown", onPointerDown);
      el.removeEventListener("keydown", onKeyDown);
      el.removeAttribute("data-pressed");
      el.style.removeProperty("scale");
      el.style.removeProperty("translate");
      el.style.removeProperty("--lg-x");
      el.style.removeProperty("--lg-y");
    });
  }

  // Authentic Switch lifting-lens feedback (.lg-switch)
  var boundSwitches = new WeakSet();
  function bindSwitch(sw) {
    if (!sw || boundSwitches.has(sw)) return;
    boundSwitches.add(sw);
    var liftSpring = createSpring(0, 1400, 56, function (val) {
      var clamped = clamp(val, 0, 1);
      sw.style.setProperty("--lg-lift", clamped.toFixed(3));
      var face = sw.querySelector(".lg-thumb-face");
      if (face) face.style.opacity = (1 - 0.72 * clamped).toFixed(3);
    });
    function down(evt) {
      if (sw.matches(":disabled, [aria-disabled='true']") || !evt.isPrimary) return;
      sw.setAttribute("data-pressed", "");
      liftSpring.set(1);
    }
    function up() {
      sw.removeAttribute("data-pressed");
      liftSpring.set(0);
    }
    sw.addEventListener("pointerdown", down);
    window.addEventListener("pointerup", up);
    window.addEventListener("pointercancel", up);
  }

  // ------------------------------------------------------------------
  // Component Discovery & Refraction Registry
  // ------------------------------------------------------------------
  var CHROME_SELECTORS = [
    ".vs-topbar",
    "body > nav",
    ".vs-sidebar",
    ".st-bottom-nav",
    ".chat-header",
    ".chat-composer-bar",
    ".chat-date-sep > span",
    ".chat-jump-latest",
    "#cp-floating-trigger",
    "#cp-modal",
    "[data-nav-dropdown-panel]",
    ".vs-pop",
    ".vd-menu-pop",
    ".chat-ctx-menu",
    ".chat-sheet",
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
    ".vt-ag-mode-switch",
    ".vd-tabs",
    ".s360-tabs-bar",
    ".st-tabs",
    ".vs-header-search",
    ".cp-input-shell",
    ".vd-search",
    ".vd-triage",
    ".s360-hero",
    ".s360-kpi-card",
    ".st-focus-panel",
    ".st-card-task",
    "#vt-appearance-root > div.bg-white",
    "#vt-appearance-root section.bg-white",
    "#vt-appearance-root .xl\\:sticky > div.bg-white",
    ".lg-glass",
  ].join(",");

  var INTERACTIVE_SELECTORS = [
    ".vs-header-btn",
    ".st-btn",
    ".vd-btn",
    ".s360-action-btn",
    ".vt-theme-btn",
    "#cp-floating-trigger",
    ".chat-jump-latest",
    ".vt-ai-trigger-btn",
    ".st-bnav-item",
    ".vt-lg-preview-pill",
    "main button.bg-indigo-600",
    "main a.bg-indigo-600",
    "[data-lg-interactive]",
    ".lg-interactive",
  ].join(",");

  // Priority selectors eligible for active Snell's Law backdrop refraction on mobile
  var REFRACT_PRIORITY_SELECTORS = [
    ".st-bottom-nav",
    ".vs-topbar",
    "body > nav",
    ".chat-composer-bar",
    ".chat-date-sep > span",
    ".chat-jump-latest",
    ".chat-header",
    "#cp-floating-trigger",
    "#cp-modal",
    ".vt-ai-trigger-btn",
    ".vt-lg-preview-bar",
    ".vt-lg-preview-card",
    ".vt-lg-preview-pill",
    ".vt-ag-mode-switch",
    ".vd-tabs",
    ".vs-header-btn",
    ".vs-header-search",
    ".lg-glass",
  ].join(",");

  var trackedEls = new Set();
  var visibleEls = new Set();
  var glassIO = null;
  var glassRO = null;
  var resizeTimers = new WeakMap();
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

  function applyGlassToEl(el, moving, refractedCount) {
    if (!el || !el.isConnected) return false;
    var active = isGlobalGlassOn() || isInPreview(el);
    if (!active || prefersReducedTransparency()) {
      removeGlassFromEl(el);
      return false;
    }

    var shape = shapeOf(el);
    if (!shape) return false;

    el.setAttribute("data-lg-surface", "1");
    var within = hasGlassAncestor(el);
    if (within) el.setAttribute("data-within", "");
    else el.removeAttribute("data-within");

    // Always paint authentic procedural SDF specular rim lighting
    paintRim(el, moving);

    // Determine whether this surface receives live optical refraction
    var mobile = isMobileViewport();
    var canRefract =
      !within &&
      !isRefractionFlat(el) &&
      shape.width * shape.height <= VAST_AREA &&
      (!mobile || el.matches(REFRACT_PRIORITY_SELECTORS)) &&
      (!mobile || refractedCount < MOBILE_REFRACT_CAP);

    if (!canRefract) {
      el.style.removeProperty("--lg-filter");
      webglFallback.clearEl(el);
      return false;
    }

    var style = getComputedStyle(el);
    var bendRaw = parseFloat(style.getPropertyValue(GLASS_OPTS.strengthProperty));
    var bendStrength = isFinite(bendRaw) ? bendRaw : GLASS_OPTS.strength;
    var dispRaw = parseFloat(style.getPropertyValue(GLASS_OPTS.dispersionProperty));
    var dispersion = isFinite(dispRaw) ? Math.max(0, dispRaw) : GLASS_OPTS.dispersion;
    var depth = depthOf(shape, GLASS_OPTS);
    var reach = bendStrength * depth;

    if (isChromium()) {
      webglFallback.clearEl(el);
      var density = mobile ? 1 : Math.min(window.devicePixelRatio || 1, 1.5);
      var filterId = getOrCreateBackdropFilter(shape, reach, dispersion, density);
      if (filterId) {
        el.style.setProperty("--lg-filter", 'url("#' + filterId + '") var(--lg-finish, brightness(var(--lg-gain, 1)) saturate(var(--lg-saturate, 1.5)))');
        return true;
      }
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
    el.style.removeProperty("--lg-filter");
    webglFallback.clearEl(el);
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
    var refractedCount = 0;
    trackedEls.forEach(function (el) {
      if (!el.isConnected) {
        trackedEls.delete(el);
        visibleEls.delete(el);
        return;
      }
      if (glassIO && !visibleEls.has(el) && !isInPreview(el)) {
        el.style.removeProperty("--lg-filter");
        return;
      }
      if (applyGlassToEl(el, Boolean(moving), refractedCount)) refractedCount++;
    });
  }

  function ensureObservers() {
    if (!glassIO && typeof IntersectionObserver !== "undefined") {
      glassIO = new IntersectionObserver(
        function (entries) {
          var count = 0;
          for (var i = 0; i < entries.length; i++) {
            var entry = entries[i];
            var target = entry.target;
            if (entry.isIntersecting) {
              visibleEls.add(target);
              if (applyGlassToEl(target, false, count)) count++;
            } else {
              visibleEls.delete(target);
              target.style.removeProperty("--lg-filter");
              webglFallback.clearEl(target);
            }
          }
        },
        { rootMargin: "80px 0px" }
      );
    }
    if (!glassRO && typeof ResizeObserver !== "undefined") {
      glassRO = new ResizeObserver(function (entries) {
        for (var i = 0; i < entries.length; i++) {
          (function (target) {
            if (!isGlobalGlassOn() && !isInPreview(target)) return;
            paintRim(target, true);
            var prev = resizeTimers.get(target);
            if (prev) clearTimeout(prev);
            resizeTimers.set(
              target,
              setTimeout(function () {
                resizeTimers.delete(target);
                applyGlassToEl(target, false, 0);
              }, 140)
            );
          })(entries[i].target);
        }
      });
    }
  }

  function scanSurfaces(root) {
    // Authentic switch lifting-lens always binds on .lg-switch (used on Appearance page too)
    (root || document).querySelectorAll(".lg-switch").forEach(bindSwitch);

    if (!hasActiveSurface() || prefersReducedTransparency()) {
      return;
    }

    ensureObservers();
    paintBackdropCanvas();

    var scope = root && root.querySelectorAll ? root : document;
    var candidates = [];
    if (isGlobalGlassOn()) {
      scope.querySelectorAll(CHROME_SELECTORS).forEach(function (el) { candidates.push(el); });
      scope.querySelectorAll('.vt-lg-preview-shell[data-lg-preview="on"] :is(.vt-lg-preview-bar, .vt-lg-preview-card, .vt-lg-preview-pill, .vt-ag-sim-composer, .lg-glass)').forEach(function (el) {
        if (candidates.indexOf(el) === -1) candidates.push(el);
      });
    } else {
      scope.querySelectorAll('.vt-lg-preview-shell[data-lg-preview="on"] :is(.vt-lg-preview-bar, .vt-lg-preview-card, .vt-lg-preview-pill, .vt-ag-sim-composer, .lg-glass)').forEach(function (el) {
        candidates.push(el);
      });
    }

    var refractedCount = 0;
    for (var i = 0; i < candidates.length; i++) {
      var el = candidates[i];
      if (el.closest("table")) continue;
      if (el.matches("input, select, textarea")) continue;
      if (!trackedEls.has(el)) {
        trackedEls.add(el);
        visibleEls.add(el);
        if (glassIO) glassIO.observe(el);
        if (glassRO) glassRO.observe(el);
      }
      if (applyGlassToEl(el, false, refractedCount)) refractedCount++;
    }

    if (isGlobalGlassOn()) {
      scope.querySelectorAll(INTERACTIVE_SELECTORS).forEach(bindPress);
    } else {
      scope.querySelectorAll('.vt-lg-preview-shell[data-lg-preview="on"] :is(.vt-lg-preview-pill, .vt-ag-sim-rail-item, .vt-ag-sim-btn)').forEach(bindPress);
    }
  }

  function teardownAll() {
    trackedEls.forEach(function (el) { removeGlassFromEl(el); });
    trackedEls.clear();
    visibleEls.clear();
    if (glassIO) { glassIO.disconnect(); glassIO = null; }
    if (glassRO) { glassRO.disconnect(); glassRO = null; }
    if (svgRoot && svgRoot.isConnected) {
      svgRoot.remove();
      svgRoot = null;
      svgDefs = null;
      filterCache.clear();
    }
    var canvas = document.getElementById("vt-glisse-backdrop");
    if (canvas && canvas.tagName === "CANVAS") {
      var ctx = canvas.getContext("2d");
      if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
    }
    lastBackdropKey = "";
  }

  function updateScrollBars() {
    scrollRaf = 0;
    var scrolled = window.scrollY > 8 ? "true" : "false";
    var topNav = document.querySelector("body > nav, .vs-topbar");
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
  function onResize() {
    clearTimeout(resizeDebounce);
    resizeDebounce = setTimeout(function () {
      if (!hasActiveSurface()) return;
      paintBackdropCanvas();
      refreshAllSurfaces(false);
    }, 120);
  }

  function startDocObservers() {
    if (docObserversStarted) return;
    docObserversStarted = true;

    htmlObserver = new MutationObserver(function (muts) {
      var changed = false;
      for (var i = 0; i < muts.length; i++) {
        var name = muts[i].attributeName;
        if (name === "data-vt-liquid-glass" || name === "data-theme" || name === REFRACT_ATTR) {
          changed = true;
          break;
        }
      }
      if (!changed) return;
      if (hasActiveSurface() && !prefersReducedTransparency()) {
        rimCache.clear();
        lastBackdropKey = "";
        scanSurfaces(document);
        refreshAllSurfaces(false);
      } else {
        teardownAll();
      }
    });
    htmlObserver.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-vt-liquid-glass", "data-theme", REFRACT_ATTR],
    });

    // Re-fit overlays/modals/command-palette when toggled open
    mutObserver = new MutationObserver(function (muts) {
      if (!isGlobalGlassOn()) return;
      for (var i = 0; i < muts.length; i++) {
        var t = muts[i].target;
        if (t && t.matches && t.matches("#cp-backdrop, .chat-sheet, [data-nav-dropdown-panel], #vt-error-modal, #new-chat-modal, #add-task-modal, #edit-task-modal, #modal-container, .vt-ai-panel, .vt-lg-preview-shell")) {
          if (t.matches(".vt-lg-preview-shell")) {
            scanSurfaces(t);
          } else {
            requestAnimationFrame(function () { scanSurfaces(document); });
          }
          break;
        }
      }
    });
    mutObserver.observe(document.body, {
      attributes: true,
      subtree: true,
      attributeFilter: ["class", "hidden", "data-lg-preview", "open"],
    });

    window.addEventListener("scroll", function () {
      if (!scrollRaf) scrollRaf = requestAnimationFrame(updateScrollBars);
    }, { passive: true });
    window.addEventListener("resize", onResize, { passive: true });
    window.addEventListener("vt:theme-mode-changed", function () {
      if (!hasActiveSurface()) return;
      rimCache.clear();
      lastBackdropKey = "";
      refreshAllSurfaces(false);
    });
    window.addEventListener("vt:liquid-glass-changed", function () {
      rimCache.clear();
      lastBackdropKey = "";
      if (hasActiveSurface() && !prefersReducedTransparency()) {
        scanSurfaces(document);
        refreshAllSurfaces(false);
      } else {
        teardownAll();
      }
    });
    document.addEventListener("htmx:afterSwap", function (evt) {
      if (!hasActiveSurface()) return;
      scanSurfaces(evt && evt.target ? evt.target : document);
    });
    document.addEventListener("htmx:afterSettle", function (evt) {
      if (!hasActiveSurface()) return;
      scanSurfaces(evt && evt.target ? evt.target : document);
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
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
