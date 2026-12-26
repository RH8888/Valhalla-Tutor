/*!
 * Valhalla Tutor — Shared WebGL Liquid Metal Shader Engine (Vanilla JS)
 * Refined, understated polished-metal shader inspired by @johuniq/liquid-metal-button:
 *   - Analytic pill SDF bezel normal (seam-free curved endcaps & straight edges)
 *   - Broad, continuous satin-metal studio reflection (2 calm inflection points, zero noise)
 *   - Whisper-subtle chromatic micro-dispersion only at dark-to-light reflection pinches
 *   - Almost imperceptible idle drift (0.085), fluid awakening on hover (0.95) & press (2.6)
 *
 * Performance safeguards:
 * - Single shared offscreen WebGL context blitted to per-button 2D canvases (1 GL context per page)
 * - IntersectionObserver + ResizeObserver (0 GPU cost for offscreen or hidden 0x0 buttons)
 * - Single RAF loop; pauses when tab is hidden, scrolled, or under prefers-reduced-motion
 * - Adaptive FPS: 60fps active, 30fps idle, 20fps idle on mobile or when Glisse is active
 * - Graceful CSS gradient fallback on WebGL failure or context loss
 */
(function () {
    "use strict";

    var BTN_SELECTOR = ".vt-lm-btn";
    var AUTO_SELECTORS = [
        ".vs-header-btn",
        ".vt-theme-btn",
        "[data-action=\"theme\"]",
        ".vs-profile-trigger",
        ".vs-icon-btn",
        ".bc-nav-trigger",
        "#cp-floating-trigger",
        "#vt-ai-support-toggle",
        ".chat-jump-latest",
        ".chat-lightbox-btn",
        ".chat-composer-attach",
        ".chat-composer-mic",
        ".st-btn",
        ".vd-btn",
        ".s360-action-btn",
        "#vt-appearance-reset-btn",
        "main button:not([type=\"hidden\"])",
        "main a[class*=\"rounded-\"][class*=\"px-\"]",
        ".vt-ag-mode-switch",
        ".st-seg-switch",
        ".vt-ag-sim-range-group",
        "#calendar-root div.inline-flex",
        ".st-pill",
        ".vd-chip",
        ".vt-lg-preview-pill",
    ].join(",");

    var STATIC_AUTO_SELECTOR = ".vt-ag-mode-switch, .st-seg-switch, .vt-ag-sim-range-group, #calendar-root div.inline-flex, .st-pill, .vd-chip, .vt-lg-preview-pill";

    var EXCLUDE_SELECTOR = [
        ".is-danger",
        ".st-btn-danger",
        ".st-pill-danger",
        "[class*=\"text-red-\"]",
        "[class*=\"text-rose-\"]",
        "[class*=\"bg-red-\"]",
        "[class*=\"bg-rose-\"]",
        ".lg-switch",
        "[role=\"switch\"]",
        "[role=\"menuitem\"]",
        "[role=\"menuitemradio\"]",
        ".vs-link",
        ".vs-sublink",
        ".vs-group-btn",
        ".vs-menu-item",
        ".vs-lang-item",
        ".st-bnav-item",
        ".vd-menu-item",
        ".vd-tab-btn",
        ".st-tab",
        ".s360-tab",
        ".vt-ag-mode-btn",
        ".st-seg-btn",
        ".vt-ag-sim-range-btn",
        ".cp-filter-pill",
        ".vt-ag-card",
        ".vt-ag-opt-card",
        ".vt-ag-swatch-btn",
        ".vt-ag-sim-rail-item",
        ".vt-ag-sim-jump",
        ".vt-ag-sim-bar-col",
        ".vt-ag-sim-brand",
        ".vt-ag-sim-back-btn",
        ".vt-ag-sim-send-btn",
        "td button",
        "td a",
        "th button",
        "th a",
        "[data-dismiss-tg-banner]",
        ".chat-banner-dismiss",
        ".chat-row-menu-btn",
        ".vt-ai-icon-btn",
        ".cp-touch-cmd-btn",
        "#cp-clear",
        "#cp-close",
        "[data-lm-exclude]",
    ].join(",");

    var IDLE_BUCKETS = [
        { w: 72, h: 72 },   // 0: square / circle icon buttons
        { w: 180, h: 52 },  // 1: standard pills & small controls
        { w: 280, h: 48 },  // 2: wide pills / search / segmented containers
    ];

    var SPEED_IDLE = 0.085;
    var SPEED_HOVER = 0.95;
    var SPEED_BURST = 2.6;
    var BURST_MS = 420;
    var SCROLL_PAUSE_MS = 160;
    var MAX_SURFACE_W = 520;
    var MAX_SURFACE_H = 128;
    var idleSharedTime = 0;

    // Media queries (live)
    var mqReducedMotion = safeMedia("(prefers-reduced-motion: reduce)");
    var mqCoarse = safeMedia("(pointer: coarse)");

    function safeMedia(q) {
        try {
            return window.matchMedia ? window.matchMedia(q) : null;
        } catch (_) {
            return null;
        }
    }

    function isReducedMotion() {
        return Boolean(mqReducedMotion && mqReducedMotion.matches);
    }

    function isMobile() {
        return window.innerWidth < 768 || Boolean(mqCoarse && mqCoarse.matches);
    }

    function isGlisseOn() {
        return document.documentElement.getAttribute("data-vt-liquid-glass") === "on";
    }

    function isInActivePreview(el) {
        return Boolean(el && el.closest && el.closest('.vt-lg-preview-shell[data-lg-preview="on"]'));
    }

    function isEligible(el) {
        return isGlisseOn() || isInActivePreview(el);
    }

    function hasActiveSurface() {
        return isGlisseOn() || Boolean(document.querySelector('.vt-lg-preview-shell[data-lg-preview="on"]'));
    }

    // ------------------------------------------------------------------
    // Color Parsing (hex / rgb / rgba -> [r, g, b] in 0..1)
    // ------------------------------------------------------------------
    var colorCanvas = null;
    var colorCtx = null;
    var colorCache = new Map();

    function parseRgb01(str, fallback) {
        var key = (str || "").trim();
        if (!key) return fallback;
        if (colorCache.has(key)) return colorCache.get(key);

        // Fast path for #rrggbb
        if (/^#[0-9a-fA-F]{6}$/.test(key)) {
            var resHex = [
                parseInt(key.slice(1, 3), 16) / 255,
                parseInt(key.slice(3, 5), 16) / 255,
                parseInt(key.slice(5, 7), 16) / 255,
            ];
            if (colorCache.size > 64) colorCache.clear();
            colorCache.set(key, resHex);
            return resHex;
        }

        if (!colorCanvas) {
            colorCanvas = document.createElement("canvas");
            colorCanvas.width = 1;
            colorCanvas.height = 1;
            colorCtx = colorCanvas.getContext("2d", { willReadFrequently: true });
        }
        if (!colorCtx) return fallback;
        colorCtx.clearRect(0, 0, 1, 1);
        colorCtx.fillStyle = "#000000";
        colorCtx.fillStyle = key;
        colorCtx.fillRect(0, 0, 1, 1);
        var d = colorCtx.getImageData(0, 0, 1, 1).data;
        var res = [d[0] / 255, d[1] / 255, d[2] / 255];
        if (colorCache.size > 64) colorCache.clear();
        colorCache.set(key, res);
        return res;
    }

    function readPalette(el) {
        var cs = getComputedStyle(el);
        var back = parseRgb01(cs.getPropertyValue("--lm-shader-back"), [0.15, 0.17, 0.22]);
        var tint = parseRgb01(cs.getPropertyValue("--lm-shader-tint"), [0.64, 0.68, 0.77]);
        var hi = parseRgb01(cs.getPropertyValue("--lm-shader-hi"), [0.87, 0.89, 0.94]);
        var chromaRaw = parseFloat(cs.getPropertyValue("--lm-shader-chroma"));
        var chroma = isFinite(chromaRaw) ? Math.max(0, Math.min(1.5, chromaRaw)) : 0.30;
        var key = [
            back[0].toFixed(2), back[1].toFixed(2), back[2].toFixed(2),
            tint[0].toFixed(2), tint[1].toFixed(2), tint[2].toFixed(2),
            hi[0].toFixed(2), hi[1].toFixed(2), hi[2].toFixed(2),
            chroma.toFixed(2),
        ].join(",");
        return {
            key: key,
            back: back,
            tint: tint,
            hi: hi,
            chroma: chroma,
        };
    }

    function bucketIndexFor(w, h) {
        var aspect = w / Math.max(h, 1);
        if (aspect < 1.35) return 0;
        if (aspect < 3.4) return 1;
        return 2;
    }

    // ------------------------------------------------------------------
    // Shared Offscreen WebGL Liquid Metal Shader (1 Context Total)
    // ------------------------------------------------------------------
    var glCanvas = null;
    var gl = null;
    var glProgram = null;
    var glUniforms = null;
    var webglFailed = false;
    var webglReady = false;

    var VERT_SRC = [
        "attribute vec2 a_pos;",
        "varying vec2 v_uv;",
        "void main() {",
        "  v_uv = a_pos * 0.5 + 0.5;",
        "  gl_Position = vec4(a_pos, 0.0, 1.0);",
        "}",
    ].join("\n");

    // Refined broad-reflection studio liquid metal shader:
    // Analytic pill SDF bezel normal + 2 calm studio inflection points + whisper chroma.
    var FRAG_SRC = [
        "precision highp float;",
        "varying vec2 v_uv;",
        "uniform float u_time;",
        "uniform float u_activity;",
        "uniform vec2 u_resolution;",
        "uniform float u_shiftRed;",
        "uniform float u_shiftBlue;",
        "uniform float u_angle;",
        "uniform float u_offsetX;",
        "uniform float u_offsetY;",
        "uniform vec3 u_colorBack;",
        "uniform vec3 u_colorTint;",
        "uniform vec3 u_colorHighlight;",
        "",
        "const float PI = 3.14159265359;",
        "",
        "vec3 mod289(vec3 x) { return x - floor(x * (1.0 / 289.0)) * 289.0; }",
        "vec2 mod289(vec2 x) { return x - floor(x * (1.0 / 289.0)) * 289.0; }",
        "vec3 permute(vec3 x) { return mod289(((x * 34.0) + 1.0) * x); }",
        "",
        "float snoise(vec2 v) {",
        "  const vec4 C = vec4(0.211324865405187, 0.366025403784439, -0.577350269189626, 0.024390243902439);",
        "  vec2 i = floor(v + dot(v, C.yy));",
        "  vec2 x0 = v - i + dot(i, C.xx);",
        "  vec2 i1 = (x0.x > x0.y) ? vec2(1.0, 0.0) : vec2(0.0, 1.0);",
        "  vec4 x12 = x0.xyxy + C.xxzz;",
        "  x12.xy -= i1;",
        "  i = mod289(i);",
        "  vec3 p = permute(permute(i.y + vec3(0.0, i1.y, 1.0)) + i.x + vec3(0.0, i1.x, 1.0));",
        "  vec3 m = max(0.5 - vec3(dot(x0, x0), dot(x12.xy, x12.xy), dot(x12.zw, x12.zw)), 0.0);",
        "  m = m * m;",
        "  m = m * m;",
        "  vec3 x = 2.0 * fract(p * C.www) - 1.0;",
        "  vec3 h = abs(x) - 0.5;",
        "  vec3 ox = floor(x + 0.5);",
        "  vec3 a0 = x - ox;",
        "  m *= 1.79284291400159 - 0.85373472095314 * (a0 * a0 + h * h);",
        "  vec3 g;",
        "  g.x = a0.x * x0.x + h.x * x0.y;",
        "  g.yz = a0.yz * x12.xz + h.yz * x12.yw;",
        "  return 130.0 * dot(m, g);",
        "}",
        "",
        "vec2 rotate(vec2 uv, float th) {",
        "  float c = cos(th);",
        "  float s = sin(th);",
        "  return mat2(c, s, -s, c) * uv;",
        "}",
        "",
        "// Smooth broad studio reflection transfer function:",
        "// - Quiet satin mid-metal plateau across most of the bezel (0.58 - 0.72)",
        "// - Smooth shallow dark-steel valley (~0.20) at each inflection point",
        "// - Single soft restrained specular crest (~0.88 - 0.94 on interaction)",
        "float studioMetal(float phase, float lift) {",
        "  float p = fract(phase);",
        "  // Calm broad mid-tone baseline",
        "  float tone = 0.63 + 0.09 * sin((p - 0.12) * 2.0 * PI);",
        "  // Gentle dark-steel valley (smooth, never a harsh black cut)",
        "  float dV = min(abs(p - 0.36), 1.0 - abs(p - 0.36));",
        "  float valley = exp(-(dV * dV) / 0.011);",
        "  tone = mix(tone, 0.21, valley * 0.88);",
        "  // Soft broad studio specular crest right beside the valley",
        "  float dC = min(abs(p - 0.21), 1.0 - abs(p - 0.21));",
        "  float crest = exp(-(dC * dC) / 0.014);",
        "  tone = mix(tone, 0.87 + 0.07 * lift, crest * (0.76 + 0.14 * lift));",
        "  // Broad gentle secondary satin sheen across opposite arc",
        "  float dS = min(abs(p - 0.78), 1.0 - abs(p - 0.78));",
        "  float softArc = exp(-(dS * dS) / 0.045);",
        "  tone = mix(tone, 0.78 + 0.04 * lift, softArc * 0.48);",
        "  return clamp(tone, 0.0, 1.0);",
        "}",
        "",
        "void main() {",
        "  vec2 uv = v_uv - 0.5;",
        "  float aspect = u_resolution.x / max(u_resolution.y, 1.0);",
        "  vec2 shapeUv = vec2(uv.x * aspect, uv.y);",
        "",
        "  // Analytic outward pill SDF normal (seam-free around caps & straight edges)",
        "  float halfH = 0.5;",
        "  float halfW = max(halfH, aspect * 0.5);",
        "  vec2 q = abs(shapeUv) - vec2(halfW - halfH, 0.0);",
        "  vec2 qSign = vec2(shapeUv.x < 0.0 ? -1.0 : 1.0, shapeUv.y < 0.0 ? -1.0 : 1.0);",
        "  vec2 grad;",
        "  if (q.x > 0.0 && q.y > 0.0) {",
        "    grad = normalize(q) * qSign;",
        "  } else if (q.x > q.y) {",
        "    grad = vec2(qSign.x, 0.0);",
        "  } else {",
        "    grad = vec2(0.0, qSign.y);",
        "  }",
        "  float pillD = length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - halfH;",
        "  float edge = clamp(1.0 + pillD * 8.0, 0.0, 1.0);",
        "",
        "  // Low-frequency rotated studio environment + subtle fluid liquid warp",
        "  float rad = u_angle * PI / 180.0;",
        "  vec2 envUv = rotate(shapeUv * 0.48 + vec2(u_offsetX, u_offsetY), rad);",
        "  float t = u_time * 0.42;",
        "  float n1 = snoise(envUv * 1.05 + vec2(t * 0.24, -t * 0.18));",
        "  float n2 = snoise(envUv * 1.75 - vec2(t * 0.15, t * 0.20) + n1 * 0.30);",
        "  float warpAmt = 0.75 + 0.45 * u_activity;",
        "  float flow = (n1 * 0.14 + n2 * 0.06) * warpAmt;",
        "",
        "  // Slowly rotating studio light direction + broad bezel normal dot product",
        "  vec2 lightDir = vec2(cos(t * 0.55 + 0.85), sin(t * 0.55 + 0.85));",
        "  float ndl = dot(grad, lightDir);",
        "  float diag = (envUv.x * 0.52 + envUv.y * 0.32) * 0.42;",
        "  // Single broad reflection phase wrapping smoothly for ~2 calm studio transitions",
        "  float phase = ndl * 0.38 + diag + flow + t * 0.12;",
        "",
        "  // Whisper-subtle chromatic micro-dispersion strictly at dark-to-light pinches",
        "  float sr = u_shiftRed * 0.032;",
        "  float sb = u_shiftBlue * 0.032;",
        "  float r = studioMetal(phase + sr, u_activity);",
        "  float g = studioMetal(phase, u_activity);",
        "  float b = studioMetal(phase - sb, u_activity);",
        "  vec3 bandRGB = vec3(r, g, b);",
        "",
        "  // Restrained studio metallic color grading",
        "  vec3 baseMetal = mix(u_colorBack, u_colorTint, bandRGB);",
        "  vec3 hiMix = smoothstep(0.68, 0.96, bandRGB) * (0.56 + 0.16 * u_activity);",
        "  vec3 col = mix(baseMetal, u_colorHighlight, hiMix);",
        "",
        "  // Gentle outer-edge bevel grounding so the thin rim feels machined",
        "  float bevel = mix(0.86, 1.0, smoothstep(0.0, 0.55, edge));",
        "  col = clamp(col * bevel, 0.0, 1.0);",
        "",
        "  gl_FragColor = vec4(col, 1.0);",
        "}",
    ].join("\n");

    function compileShader(ctx, type, src) {
        var shader = ctx.createShader(type);
        if (!shader) return null;
        ctx.shaderSource(shader, src);
        ctx.compileShader(shader);
        if (!ctx.getShaderParameter(shader, ctx.COMPILE_STATUS)) {
            ctx.deleteShader(shader);
            return null;
        }
        return shader;
    }

    function initSharedGL() {
        if (webglReady) return true;
        if (webglFailed) return false;

        try {
            glCanvas = document.createElement("canvas");
            glCanvas.width = 256;
            glCanvas.height = 64;
            var opts = {
                antialias: false,
                alpha: true,
                depth: false,
                stencil: false,
                premultipliedAlpha: true,
                preserveDrawingBuffer: true,
                powerPreference: "default",
            };
            gl = glCanvas.getContext("webgl2", opts) || glCanvas.getContext("webgl", opts);
            if (!gl) {
                webglFailed = true;
                return false;
            }

            var vs = compileShader(gl, gl.VERTEX_SHADER, VERT_SRC);
            var fs = compileShader(gl, gl.FRAGMENT_SHADER, FRAG_SRC);
            if (!vs || !fs) {
                webglFailed = true;
                return false;
            }

            var prog = gl.createProgram();
            gl.attachShader(prog, vs);
            gl.attachShader(prog, fs);
            gl.linkProgram(prog);
            if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
                webglFailed = true;
                return false;
            }
            gl.useProgram(prog);
            glProgram = prog;

            var buf = gl.createBuffer();
            gl.bindBuffer(gl.ARRAY_BUFFER, buf);
            gl.bufferData(
                gl.ARRAY_BUFFER,
                new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]),
                gl.STATIC_DRAW
            );
            var locPos = gl.getAttribLocation(prog, "a_pos");
            gl.enableVertexAttribArray(locPos);
            gl.vertexAttribPointer(locPos, 2, gl.FLOAT, false, 0, 0);

            var uNames = [
                "u_time", "u_activity", "u_resolution",
                "u_shiftRed", "u_shiftBlue",
                "u_angle", "u_offsetX", "u_offsetY",
                "u_colorBack", "u_colorTint", "u_colorHighlight",
            ];
            glUniforms = {};
            for (var i = 0; i < uNames.length; i++) {
                glUniforms[uNames[i]] = gl.getUniformLocation(prog, uNames[i]);
            }

            // Static studio angle & subtle offset
            gl.uniform1f(glUniforms.u_angle, 45.0);
            gl.uniform1f(glUniforms.u_offsetX, 0.1);
            gl.uniform1f(glUniforms.u_offsetY, -0.1);

            glCanvas.addEventListener("webglcontextlost", function (evt) {
                evt.preventDefault();
                webglReady = false;
                stopLoop();
                entries.forEach(function (st) {
                    st.el.removeAttribute("data-lm-webgl");
                });
            });
            glCanvas.addEventListener("webglcontextrestored", function () {
                webglFailed = false;
                webglReady = false;
                if (initSharedGL()) {
                    renderAllVisibleOnce();
                    ensureLoop();
                }
            });

            webglReady = true;
            return true;
        } catch (_) {
            webglFailed = true;
            return false;
        }
    }

    function drawGL(bw, bh, time, activity, palette) {
        if (!webglReady || !gl || bw <= 0 || bh <= 0) return false;
        if (glCanvas.width < bw || glCanvas.height < bh) {
            glCanvas.width = Math.max(glCanvas.width, bw);
            glCanvas.height = Math.max(glCanvas.height, bh);
        }
        gl.viewport(0, 0, bw, bh);
        gl.useProgram(glProgram);
        gl.uniform1f(glUniforms.u_time, time);
        gl.uniform1f(glUniforms.u_activity, activity);
        gl.uniform2f(glUniforms.u_resolution, bw, bh);
        gl.uniform1f(glUniforms.u_shiftRed, palette.chroma);
        gl.uniform1f(glUniforms.u_shiftBlue, palette.chroma);
        gl.uniform3fv(glUniforms.u_colorBack, palette.back);
        gl.uniform3fv(glUniforms.u_colorTint, palette.tint);
        gl.uniform3fv(glUniforms.u_colorHighlight, palette.hi);
        gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
        return true;
    }

    function blitFromGL(st, srcW, srcH) {
        var bw = st.bw;
        var bh = st.bh;
        if (!st.ctx2d || bw <= 0 || bh <= 0) return;
        var sy = glCanvas.height - srcH;
        st.ctx2d.clearRect(0, 0, bw, bh);
        if (st.flip) {
            st.ctx2d.save();
            st.ctx2d.translate(bw, 0);
            st.ctx2d.scale(-1, 1);
            st.ctx2d.drawImage(glCanvas, 0, sy, srcW, srcH, 0, 0, bw, bh);
            st.ctx2d.restore();
        } else {
            st.ctx2d.drawImage(glCanvas, 0, sy, srcW, srcH, 0, 0, bw, bh);
        }
        if (st.el.getAttribute("data-lm-webgl") !== "ready") {
            st.el.setAttribute("data-lm-webgl", "ready");
        }
    }

    function renderEntry(st) {
        if (!webglReady || !gl || !st.w || !st.h || !st.ctx2d) return;
        if (!drawGL(st.bw, st.bh, st.time, st.activity, st.palette)) return;
        blitFromGL(st, st.bw, st.bh);
    }

    // ------------------------------------------------------------------
    // Per-Button State & Hydration
    // ------------------------------------------------------------------
    var entries = new Map();
    var visibleEntries = new Set();
    var io = null;
    var ro = null;
    var rafId = 0;
    var lastFrameTs = 0;
    var lastRenderTs = 0;
    var scrollUntil = 0;
    var scrollWakeTimer = 0;
    var seedSeq = 0;

    function isDisabledOrBusy(el) {
        return Boolean(
            el.disabled ||
            el.getAttribute("aria-disabled") === "true" ||
            el.getAttribute("aria-busy") === "true"
        );
    }

    function ensureLayers(el) {
        var rim = el.querySelector(":scope > .vt-lm-rim");
        var face = el.querySelector(":scope > .vt-lm-face");
        var ripples = el.querySelector(":scope > .vt-lm-ripples");
        var content = el.querySelector(":scope > .vt-lm-content");

        if (!content) {
            content = document.createElement("span");
            content.className = "vt-lm-content";
            var existing = Array.prototype.slice.call(el.childNodes);
            for (var i = 0; i < existing.length; i++) {
                var n = existing[i];
                if (
                    n.nodeType === 1 &&
                    (n.classList.contains("vt-lm-rim") ||
                     n.classList.contains("vt-lm-face") ||
                     n.classList.contains("vt-lm-ripples"))
                ) {
                    continue;
                }
                content.appendChild(n);
            }
            el.appendChild(content);
        }

        if (!ripples) {
            ripples = document.createElement("span");
            ripples.className = "vt-lm-ripples";
            ripples.setAttribute("aria-hidden", "true");
            el.insertBefore(ripples, content);
        }

        if (!face) {
            face = document.createElement("span");
            face.className = "vt-lm-face";
            face.setAttribute("aria-hidden", "true");
            el.insertBefore(face, ripples);
        }

        if (!rim) {
            rim = document.createElement("span");
            rim.className = "vt-lm-rim";
            rim.setAttribute("aria-hidden", "true");
            el.insertBefore(rim, face);
        }

        var canvas = rim.querySelector(".vt-lm-canvas");
        if (!canvas) {
            canvas = document.createElement("canvas");
            canvas.className = "vt-lm-canvas";
            canvas.setAttribute("aria-hidden", "true");
            rim.appendChild(canvas);
        }

        return { rim: rim, canvas: canvas, face: face, ripples: ripples, content: content };
    }

    function isAutoCandidate(el) {
        if (!el || el.nodeType !== 1) return false;
        if (el.classList.contains("vt-lm-btn")) return false;
        if (el.matches(EXCLUDE_SELECTOR)) return false;
        // Skip anything nested inside an explicit Liquid Metal button or another auto surface
        var p = el.parentElement;
        if (p && p.closest && p.closest(".vt-lm-btn, [data-lm-auto]")) return false;
        var rect = el.getBoundingClientRect();
        if (rect.width < 18 || rect.height < 18 || rect.width > 440 || rect.height > 72) return false;
        return true;
    }

    function ensureAutoLayers(el, isStatic) {
        var rim = el.querySelector(":scope > .vt-lm-rim");
        var face = el.querySelector(":scope > .vt-lm-face");
        var ripples = isStatic ? null : el.querySelector(":scope > .vt-lm-ripples");
        var injected = [];

        if (!rim) {
            rim = document.createElement("span");
            rim.className = "vt-lm-rim";
            rim.setAttribute("aria-hidden", "true");
            rim.setAttribute("data-lm-injected", "1");
            el.insertBefore(rim, el.firstChild);
            injected.push(rim);
        }

        var canvas = rim.querySelector(".vt-lm-canvas");
        if (!canvas) {
            canvas = document.createElement("canvas");
            canvas.className = "vt-lm-canvas";
            canvas.setAttribute("aria-hidden", "true");
            rim.appendChild(canvas);
        }

        if (!face) {
            face = document.createElement("span");
            face.className = "vt-lm-face";
            face.setAttribute("aria-hidden", "true");
            face.setAttribute("data-lm-injected", "1");
            el.insertBefore(face, rim.nextSibling);
            injected.push(face);
        }

        if (!isStatic && !ripples) {
            ripples = document.createElement("span");
            ripples.className = "vt-lm-ripples";
            ripples.setAttribute("aria-hidden", "true");
            ripples.setAttribute("data-lm-injected", "1");
            el.appendChild(ripples);
            injected.push(ripples);
        }

        return { rim: rim, canvas: canvas, face: face, ripples: ripples, injected: injected };
    }

    function measureEntry(st) {
        var rect = st.el.getBoundingClientRect();
        var w = Math.round(rect.width);
        var h = Math.round(rect.height);
        if (w <= 0 || h <= 0) {
            st.w = 0;
            st.h = 0;
            st.bw = 0;
            st.bh = 0;
            return false;
        }
        var maxDpr = st.isAuto ? 1.25 : (isMobile() ? 1.25 : 1.5);
        var dpr = Math.min(window.devicePixelRatio || 1, maxDpr);
        var bw = Math.min(MAX_SURFACE_W, Math.max(1, Math.round(w * dpr)));
        var bh = Math.min(MAX_SURFACE_H, Math.max(1, Math.round(h * dpr)));
        var changed = bw !== st.bw || bh !== st.bh;
        st.w = w;
        st.h = h;
        st.bw = bw;
        st.bh = bh;
        st.bucket = bucketIndexFor(w, h);
        if (changed) {
            st.canvas.width = bw;
            st.canvas.height = bh;
        }
        return true;
    }

    function spawnRipple(st, clientX, clientY) {
        if (!st.ripples || st.isStatic || isReducedMotion() || isDisabledOrBusy(st.el)) return;
        var rect = st.el.getBoundingClientRect();
        var x = typeof clientX === "number" && (clientX !== 0 || clientY !== 0)
            ? clientX - rect.left
            : rect.width / 2;
        var y = typeof clientY === "number" && (clientX !== 0 || clientY !== 0)
            ? clientY - rect.top
            : rect.height / 2;

        var dot = document.createElement("span");
        dot.className = "vt-lm-ripple";
        dot.style.left = x + "px";
        dot.style.top = y + "px";
        st.ripples.appendChild(dot);

        // Cap simultaneous ripples to avoid DOM churn on rapid taps
        while (st.ripples.children.length > 4) {
            st.ripples.firstChild.remove();
        }
        window.setTimeout(function () {
            if (dot.parentNode) dot.remove();
        }, 650);
    }

    function triggerBurst(st) {
        if (isDisabledOrBusy(st.el)) return;
        st.burstUntil = performance.now() + BURST_MS;
        st.speed = SPEED_BURST;
        ensureLoop();
    }

    function bindEntry(el, isAuto) {
        if (!el || !isEligible(el) || entries.has(el)) return;
        var auto = Boolean(isAuto);
        var isStatic = auto && el.matches(STATIC_AUTO_SELECTOR);
        if (auto && !isAutoCandidate(el)) return;

        var layers = auto ? ensureAutoLayers(el, isStatic) : ensureLayers(el);
        if (auto) {
            el.setAttribute("data-lm-auto", "surface");
            if (isStatic) el.setAttribute("data-lm-static", "1");
        }
        var ctx2d = layers.canvas.getContext("2d");
        var seed = seedSeq++;
        var st = {
            el: el,
            isAuto: auto,
            isStatic: isStatic,
            injected: layers.injected || [],
            canvas: layers.canvas,
            ctx2d: ctx2d,
            ripples: layers.ripples,
            palette: readPalette(el),
            time: idleSharedTime,
            speed: SPEED_IDLE,
            activity: 0.0,
            bucket: 1,
            flip: auto && (seed % 2 === 1),
            hovered: false,
            pressed: false,
            focused: false,
            burstUntil: 0,
            w: 0,
            h: 0,
            bw: 0,
            bh: 0,
            visible: false,
            cleanups: [],
        };

        function onEnter(evt) {
            if (evt.pointerType === "touch" || isDisabledOrBusy(el)) return;
            st.hovered = true;
            if (performance.now() >= st.burstUntil) st.speed = SPEED_HOVER;
            ensureLoop();
        }
        function onLeave() {
            st.hovered = false;
            st.pressed = false;
            el.classList.remove("is-pressed");
            if (performance.now() >= st.burstUntil) st.speed = SPEED_IDLE;
        }
        function onDown(evt) {
            if (isStatic) return;
            if (evt.button !== 0 && evt.pointerType === "mouse") return;
            if (isDisabledOrBusy(el)) return;
            st.pressed = true;
            el.classList.add("is-pressed");
        }
        function onUp() {
            if (isStatic) return;
            st.pressed = false;
            el.classList.remove("is-pressed");
        }
        function onClick(evt) {
            if (isStatic || isDisabledOrBusy(el)) return;
            spawnRipple(st, evt.clientX, evt.clientY);
            triggerBurst(st);
        }
        function onFocus() {
            try {
                if (el.matches(":focus-visible")) {
                    st.focused = true;
                    ensureLoop();
                }
            } catch (_) {}
        }
        function onBlur() {
            st.focused = false;
        }

        el.addEventListener("pointerenter", onEnter);
        el.addEventListener("pointerleave", onLeave);
        el.addEventListener("pointerdown", onDown);
        el.addEventListener("pointerup", onUp);
        el.addEventListener("pointercancel", onUp);
        el.addEventListener("click", onClick);
        el.addEventListener("focus", onFocus);
        el.addEventListener("blur", onBlur);

        st.cleanups.push(function () {
            el.removeEventListener("pointerenter", onEnter);
            el.removeEventListener("pointerleave", onLeave);
            el.removeEventListener("pointerdown", onDown);
            el.removeEventListener("pointerup", onUp);
            el.removeEventListener("pointercancel", onUp);
            el.removeEventListener("click", onClick);
            el.removeEventListener("focus", onFocus);
            el.removeEventListener("blur", onBlur);
        });

        entries.set(el, st);
        ensureObservers();
        if (io) io.observe(el);
        if (ro) ro.observe(el);

        if (measureEntry(st)) {
            st.visible = true;
            visibleEntries.add(st);
            if (initSharedGL()) {
                renderEntry(st);
                ensureLoop();
            }
        }
    }

    function unbindEntry(el) {
        var st = entries.get(el);
        if (!st) return;
        for (var i = 0; i < st.cleanups.length; i++) st.cleanups[i]();
        el.classList.remove("is-pressed");
        el.removeAttribute("data-lm-webgl");
        if (st.isAuto) {
            el.removeAttribute("data-lm-auto");
            el.removeAttribute("data-lm-static");
            for (var j = 0; j < st.injected.length; j++) {
                if (st.injected[j] && st.injected[j].parentNode === el) {
                    st.injected[j].remove();
                }
            }
        }
        if (io) io.unobserve(el);
        if (ro) ro.unobserve(el);
        visibleEntries.delete(st);
        entries.delete(el);
        if (!visibleEntries.size) stopLoop();
    }

    function teardownAll() {
        stopLoop();
        if (scrollWakeTimer) {
            clearTimeout(scrollWakeTimer);
            scrollWakeTimer = 0;
        }
        Array.from(entries.keys()).forEach(unbindEntry);
        if (io) {
            io.disconnect();
            io = null;
        }
        if (ro) {
            ro.disconnect();
            ro = null;
        }
    }

    function ensureObservers() {
        if (!io && typeof IntersectionObserver !== "undefined") {
            io = new IntersectionObserver(function (list) {
                var added = false;
                for (var i = 0; i < list.length; i++) {
                    var item = list[i];
                    var st = entries.get(item.target);
                    if (!st) continue;
                    if (!item.target.isConnected) {
                        unbindEntry(item.target);
                        continue;
                    }
                    if (item.isIntersecting) {
                        st.visible = true;
                        visibleEntries.add(st);
                        if (measureEntry(st) && initSharedGL()) {
                            renderEntry(st);
                        }
                        added = true;
                    } else {
                        st.visible = false;
                        visibleEntries.delete(st);
                    }
                }
                if (added) ensureLoop();
                else if (!visibleEntries.size) stopLoop();
            }, { rootMargin: "120px 0px" });
        }

        if (!ro && typeof ResizeObserver !== "undefined") {
            ro = new ResizeObserver(function (list) {
                for (var i = 0; i < list.length; i++) {
                    var item = list[i];
                    var st = entries.get(item.target);
                    if (!st || !item.target.isConnected) continue;
                    var hasSize = measureEntry(st);
                    if (hasSize && st.visible) {
                        visibleEntries.add(st);
                        if (initSharedGL()) renderEntry(st);
                        ensureLoop();
                    } else if (!hasSize) {
                        visibleEntries.delete(st);
                    }
                }
            });
        }
    }

    // ------------------------------------------------------------------
    // Single Shared RAF Loop with Adaptive FPS & Scroll Throttling
    // ------------------------------------------------------------------
    function isEntryActive(st, now) {
        return Boolean(
            st.hovered || st.pressed || st.focused || now < st.burstUntil || st.activity > 0.01
        );
    }

    function hasActiveInteraction(now) {
        var active = false;
        visibleEntries.forEach(function (st) {
            if (isEntryActive(st, now)) active = true;
        });
        return active;
    }

    function targetIntervalMs(now) {
        if (hasActiveInteraction(now)) return 16; // 60fps active
        if (visibleEntries.size > 6) return 66;   // 15fps idle when many controls visible
        if (isGlisseOn() || isMobile()) return 50; // 20fps idle with Glisse / mobile
        return 33; // 30fps idle
    }

    function renderIdleBuckets(idleList) {
        if (!idleList.length) return;
        var groups = Object.create(null);
        for (var i = 0; i < idleList.length; i++) {
            var st = idleList[i];
            var gk = st.palette.key + "|" + st.bucket;
            var arr = groups[gk];
            if (!arr) {
                arr = [];
                groups[gk] = arr;
            }
            arr.push(st);
        }
        var keys = Object.keys(groups);
        for (var k = 0; k < keys.length; k++) {
            var bucketList = groups[keys[k]];
            var sample = bucketList[0];
            var dim = IDLE_BUCKETS[sample.bucket] || IDLE_BUCKETS[1];
            if (!drawGL(dim.w, dim.h, idleSharedTime, 0.0, sample.palette)) continue;
            for (var j = 0; j < bucketList.length; j++) {
                blitFromGL(bucketList[j], dim.w, dim.h);
            }
        }
    }

    function tick(now) {
        rafId = 0;
        if (document.hidden || !webglReady || isReducedMotion() || !visibleEntries.size) {
            return;
        }

        var activeAny = hasActiveInteraction(now);
        if (!activeAny && now < scrollUntil) {
            scheduleScrollWake();
            return;
        }

        var minInterval = targetIntervalMs(now);
        if (now - lastRenderTs < minInterval) {
            rafId = requestAnimationFrame(tick);
            return;
        }

        var dt = lastFrameTs ? Math.min(0.08, (now - lastFrameTs) / 1000) : 0.016;
        lastFrameTs = now;
        lastRenderTs = now;
        idleSharedTime += dt * SPEED_IDLE;

        var idleList = [];
        visibleEntries.forEach(function (st) {
            if (!st.el.isConnected) {
                unbindEntry(st.el);
                return;
            }
            if (!st.w || !st.h) return;
            if (isDisabledOrBusy(st.el)) {
                idleList.push(st);
                return;
            }
            if (isEntryActive(st, now)) {
                if (now >= st.burstUntil) {
                    var target = st.hovered ? SPEED_HOVER : SPEED_IDLE;
                    st.speed += (target - st.speed) * Math.min(1, dt * 8.0);
                }
                var targetActivity = (st.hovered || st.pressed || st.focused || now < st.burstUntil) ? 1.0 : 0.0;
                st.activity += (targetActivity - st.activity) * Math.min(1, dt * 6.5);
                if (st.activity < 0.008 && targetActivity === 0) {
                    st.activity = 0.0;
                    st.time = idleSharedTime;
                } else {
                    st.time += dt * st.speed;
                }
                renderEntry(st);
            } else {
                st.time = idleSharedTime;
                idleList.push(st);
            }
        });

        renderIdleBuckets(idleList);

        if (visibleEntries.size && !document.hidden && !isReducedMotion()) {
            rafId = requestAnimationFrame(tick);
        }
    }

    function ensureLoop() {
        if (rafId || document.hidden || isReducedMotion() || !visibleEntries.size) return;
        if (!initSharedGL()) return;
        lastFrameTs = performance.now();
        rafId = requestAnimationFrame(tick);
    }

    function stopLoop() {
        if (rafId) {
            cancelAnimationFrame(rafId);
            rafId = 0;
        }
    }

    function scheduleScrollWake() {
        if (scrollWakeTimer) return;
        var wait = Math.max(20, scrollUntil - performance.now() + 8);
        scrollWakeTimer = window.setTimeout(function () {
            scrollWakeTimer = 0;
            ensureLoop();
        }, wait);
    }

    function renderAllVisibleOnce() {
        if (!initSharedGL()) return;
        var idleList = [];
        visibleEntries.forEach(function (st) {
            if (st.el.isConnected && measureEntry(st)) {
                idleList.push(st);
            }
        });
        renderIdleBuckets(idleList);
    }

    function refreshPalette() {
        if (!hasActiveSurface()) {
            teardownAll();
            return;
        }
        scan(document);
        entries.forEach(function (st) {
            if (!st.el.isConnected || !isEligible(st.el)) {
                unbindEntry(st.el);
                return;
            }
            st.palette = readPalette(st.el);
        });
        renderAllVisibleOnce();
        ensureLoop();
    }

    function scan(root) {
        if (!hasActiveSurface()) {
            teardownAll();
            return;
        }
        // Drop any button that is no longer eligible (e.g. preview toggled off)
        Array.from(entries.keys()).forEach(function (el) {
            if (!el.isConnected || !isEligible(el)) unbindEntry(el);
        });
        var scope = root && root.querySelectorAll ? root : document;
        // Tier 1: explicit primary Liquid Metal buttons
        if (scope.matches && scope.matches(BTN_SELECTOR) && isEligible(scope)) {
            bindEntry(scope, false);
        }
        scope.querySelectorAll(BTN_SELECTOR).forEach(function (el) {
            if (isEligible(el)) bindEntry(el, false);
        });
        // Tier 2: auto-hydrated buttons, toggles, and small pill divs
        if (scope.matches && scope.matches(AUTO_SELECTORS) && isEligible(scope)) {
            bindEntry(scope, true);
        }
        scope.querySelectorAll(AUTO_SELECTORS).forEach(function (el) {
            if (isEligible(el)) bindEntry(el, true);
        });
    }

    function init() {
        scan(document);

        // Observe DOM additions (HTMX swaps, modals, dynamic partials)
        if (typeof MutationObserver !== "undefined") {
            var bodyObs = new MutationObserver(function (mutations) {
                for (var i = 0; i < mutations.length; i++) {
                    var m = mutations[i];
                    for (var j = 0; j < m.addedNodes.length; j++) {
                        var node = m.addedNodes[j];
                        if (node.nodeType === 1) scan(node);
                    }
                    for (var k = 0; k < m.removedNodes.length; k++) {
                        var rem = m.removedNodes[k];
                        if (rem.nodeType !== 1) continue;
                        if (entries.has(rem)) unbindEntry(rem);
                        if (rem.querySelectorAll) {
                            rem.querySelectorAll(BTN_SELECTOR).forEach(unbindEntry);
                        }
                    }
                }
            });
            bodyObs.observe(document.body, { childList: true, subtree: true });

            var htmlObs = new MutationObserver(function () {
                refreshPalette();
            });
            htmlObs.observe(document.documentElement, {
                attributes: true,
                attributeFilter: ["data-theme", "data-vt-liquid-glass", "data-vt-locked-theme", "dir"],
            });

            var previewShell = document.getElementById("vt-preview-canvas");
            if (previewShell) {
                var previewObs = new MutationObserver(function () {
                    refreshPalette();
                });
                previewObs.observe(previewShell, {
                    attributes: true,
                    attributeFilter: ["data-lg-preview"],
                });
            }
        }

        document.addEventListener("htmx:afterSwap", function (evt) {
            scan(evt.target || document);
        });
        document.addEventListener("htmx:beforeCleanupElement", function (evt) {
            var target = evt.target;
            if (!target) return;
            if (entries.has(target)) unbindEntry(target);
        });

        window.addEventListener("vt:theme-mode-changed", function () {
            window.requestAnimationFrame(refreshPalette);
        });
        window.addEventListener("vt:liquid-glass-changed", function () {
            window.requestAnimationFrame(refreshPalette);
        });
        window.addEventListener("vt:appearance-preview-updated", function () {
            window.requestAnimationFrame(refreshPalette);
        });

        document.addEventListener("visibilitychange", function () {
            if (document.hidden) {
                stopLoop();
            } else {
                renderAllVisibleOnce();
                ensureLoop();
            }
        });

        window.addEventListener("scroll", function () {
            scrollUntil = performance.now() + SCROLL_PAUSE_MS;
        }, { passive: true });

        if (mqReducedMotion && mqReducedMotion.addEventListener) {
            mqReducedMotion.addEventListener("change", function () {
                if (isReducedMotion()) {
                    stopLoop();
                    renderAllVisibleOnce();
                } else {
                    ensureLoop();
                }
            });
        }

        window.addEventListener("pagehide", stopLoop);
        window.addEventListener("pageshow", function () {
            refreshPalette();
        });
    }

    window.ValhallaLiquidMetal = {
        scan: scan,
        refreshPalette: refreshPalette,
    };

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
