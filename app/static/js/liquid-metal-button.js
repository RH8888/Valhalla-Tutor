/*!
 * Valhalla Tutor — Shared WebGL Liquid Metal Shader Engine (Vanilla JS)
 * Faithfully adapts Paper Shaders' liquidMetalFragmentShader with @johuniq parameters:
 *   u_repetition = 4.0, u_softness = 0.5, u_shiftRed = 0.3, u_shiftBlue = 0.3,
 *   u_distortion = 0.0, u_contour = 0.0, u_angle = 45.0, u_scale = 8.0,
 *   u_offsetX = 0.1, u_offsetY = -0.1, idle speed = 0.6, hover = 1.0, burst = 2.4 (300ms).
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
    var SPEED_IDLE = 0.6;
    var SPEED_HOVER = 1.0;
    var SPEED_BURST = 2.4;
    var BURST_MS = 300;
    var SCROLL_PAUSE_MS = 160;
    var MAX_SURFACE_W = 520;
    var MAX_SURFACE_H = 128;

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
        var back = parseRgb01(cs.getPropertyValue("--lm-shader-back"), [0.06, 0.08, 0.16]);
        var tint = parseRgb01(cs.getPropertyValue("--lm-shader-tint"), [0.76, 0.80, 0.90]);
        var hi = parseRgb01(cs.getPropertyValue("--lm-shader-hi"), [0.97, 0.98, 1.0]);
        var chromaRaw = parseFloat(cs.getPropertyValue("--lm-shader-chroma"));
        var chroma = isFinite(chromaRaw) ? Math.max(0, Math.min(1.5, chromaRaw)) : 0.6;
        return {
            back: back,
            tint: tint,
            hi: hi,
            chroma: chroma,
        };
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

    // Faithful adaptation of Paper Shaders' liquidMetalFragmentShader
    // with @johuniq parameters and pill-contour metallic reflection shaping.
    var FRAG_SRC = [
        "precision highp float;",
        "varying vec2 v_uv;",
        "uniform float u_time;",
        "uniform vec2 u_resolution;",
        "uniform float u_repetition;",
        "uniform float u_softness;",
        "uniform float u_shiftRed;",
        "uniform float u_shiftBlue;",
        "uniform float u_distortion;",
        "uniform float u_contour;",
        "uniform float u_angle;",
        "uniform float u_scale;",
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
        "float getColorChanges(float c1, float c2, float stripeP, vec3 w, float blur, float bump, float tint) {",
        "  float ch = mix(c2, c1, smoothstep(0.0, 2.0 * blur, stripeP));",
        "  float border = w.x;",
        "  ch = mix(ch, c2, smoothstep(border, border + 2.0 * blur, stripeP));",
        "  bump = smoothstep(0.2, 0.8, bump);",
        "  border = w.x + 0.4 * (1.0 - bump) * w.y;",
        "  ch = mix(ch, c1, smoothstep(border, border + 2.0 * blur, stripeP));",
        "  border = w.x + 0.5 * (1.0 - bump) * w.y;",
        "  ch = mix(ch, c2, smoothstep(border, border + 2.0 * blur, stripeP));",
        "  border = w.x + w.y;",
        "  ch = mix(ch, c1, smoothstep(border, border + 2.0 * blur, stripeP));",
        "  float gradientT = (stripeP - w.x - w.y) / max(w.z, 0.0001);",
        "  float gradient = mix(c1, c2, smoothstep(0.0, 1.0, gradientT));",
        "  ch = mix(ch, gradient, smoothstep(border, border + 0.5 * blur, stripeP));",
        "  ch = mix(ch, 1.0 - min(1.0, (1.0 - ch) / max(tint, 0.0001)), 0.14);",
        "  return ch;",
        "}",
        "",
        "void main() {",
        "  vec2 uv = v_uv - 0.5;",
        "  float aspect = u_resolution.x / max(u_resolution.y, 1.0);",
        "  vec2 shapeUv = uv;",
        "  shapeUv.x *= aspect;",
        "",
        "  // Pill signed distance field for authentic metallic bevel reflection",
        "  float halfH = 0.5;",
        "  float halfW = max(halfH, aspect * 0.5);",
        "  vec2 q = abs(shapeUv) - vec2(halfW - halfH, 0.0);",
        "  float pillD = length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - halfH;",
        "  float edge = clamp(1.0 + pillD * 9.0, 0.0, 1.0);",
        "",
        "  // Subtle coordinate scale + offset + rotation matching @johuniq",
        "  vec2 flowUv = shapeUv * (u_scale * 0.125) + vec2(u_offsetX, u_offsetY);",
        "  float rad = u_angle * PI / 180.0;",
        "  flowUv = rotate(flowUv, rad);",
        "",
        "  float t = u_time * 0.35;",
        "  float n1 = snoise(flowUv * 1.4 + vec2(t * 0.32, -t * 0.24));",
        "  float n2 = snoise(flowUv * 2.6 - vec2(t * 0.21, t * 0.29) + n1 * 0.45);",
        "  float contourWarp = (n1 * 0.5 + n2 * 0.28) * (0.28 + u_distortion * 0.4 + u_contour * 0.22);",
        "",
        "  // Continuous liquid-metal reflection sweep around the perimeter",
        "  float perim = atan(shapeUv.y, shapeUv.x) / (2.0 * PI) + 0.5;",
        "  float diag = (flowUv.x * 0.62 + flowUv.y * 0.38) + contourWarp;",
        "  float stripeCoord = diag * u_repetition * 0.5 + perim * 1.25 - t * 0.55;",
        "  float stripe = fract(stripeCoord);",
        "",
        "  float softness = max(0.06, 0.16 * u_softness);",
        "  vec3 w = vec3(0.18, 0.34, 0.48);",
        "  float bump = clamp(0.5 + 0.5 * sin((flowUv.x - flowUv.y) * 3.0 + t + n1), 0.0, 1.0);",
        "",
        "  // Chromatic phase shifts for prismatic edge dispersion",
        "  float sr = u_shiftRed * 0.085;",
        "  float sb = u_shiftBlue * 0.085;",
        "  float pR = fract(stripeCoord + sr);",
        "  float pG = stripe;",
        "  float pB = fract(stripeCoord - sb);",
        "",
        "  vec3 b = u_colorBack;",
        "  vec3 hi = u_colorHighlight;",
        "  vec3 ti = u_colorTint;",
        "",
        "  float vR = getColorChanges(hi.r, b.r, pR, w, softness, bump, max(ti.r, 0.08));",
        "  float vG = getColorChanges(hi.g, b.g, pG, w, softness, bump, max(ti.g, 0.08));",
        "  float vB = getColorChanges(hi.b, b.b, pB, w, softness, bump, max(ti.b, 0.08));",
        "  vec3 metal = vec3(vR, vG, vB);",
        "",
        "  // Secondary sharp travelling specular crest (chrome sheen)",
        "  float specA = pow(max(0.0, cos((stripeCoord - 0.15) * 2.0 * PI)), 10.0);",
        "  float specB = pow(max(0.0, cos((stripeCoord + 0.38) * 2.0 * PI)), 14.0);",
        "  vec3 tintedMetal = mix(metal, metal * ti * 1.18 + ti * 0.14, 0.42);",
        "  vec3 col = tintedMetal + hi * (specA * 0.55 + specB * 0.42);",
        "",
        "  // Crisp metallic edge darkening/brightening for 3D bevel illusion",
        "  float rimBoost = smoothstep(0.0, 0.45, edge);",
        "  col = mix(b * 0.65, col, 0.55 + 0.45 * rimBoost);",
        "  // Slight iridescent rainbow gleam at crest boundaries",
        "  vec3 prism = vec3(pR - pG, 0.0, pB - pG) * (specA * 1.8);",
        "  col = clamp(col + prism * max(u_shiftRed, u_shiftBlue), 0.0, 1.0);",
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
                "u_time", "u_resolution", "u_repetition", "u_softness",
                "u_shiftRed", "u_shiftBlue", "u_distortion", "u_contour",
                "u_angle", "u_scale", "u_offsetX", "u_offsetY",
                "u_colorBack", "u_colorTint", "u_colorHighlight",
            ];
            glUniforms = {};
            for (var i = 0; i < uNames.length; i++) {
                glUniforms[uNames[i]] = gl.getUniformLocation(prog, uNames[i]);
            }

            // Static @johuniq shader parameters
            gl.uniform1f(glUniforms.u_repetition, 4.0);
            gl.uniform1f(glUniforms.u_softness, 0.5);
            gl.uniform1f(glUniforms.u_distortion, 0.0);
            gl.uniform1f(glUniforms.u_contour, 0.0);
            gl.uniform1f(glUniforms.u_angle, 45.0);
            gl.uniform1f(glUniforms.u_scale, 8.0);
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

    function renderEntry(st) {
        if (!webglReady || !gl || !st.w || !st.h || !st.ctx2d) return;
        var bw = st.bw;
        var bh = st.bh;
        if (bw <= 0 || bh <= 0) return;

        if (glCanvas.width < bw || glCanvas.height < bh) {
            glCanvas.width = Math.max(glCanvas.width, bw);
            glCanvas.height = Math.max(glCanvas.height, bh);
        }

        gl.viewport(0, 0, bw, bh);
        gl.useProgram(glProgram);
        gl.uniform1f(glUniforms.u_time, st.time);
        gl.uniform2f(glUniforms.u_resolution, bw, bh);
        gl.uniform1f(glUniforms.u_shiftRed, 0.3 * st.palette.chroma);
        gl.uniform1f(glUniforms.u_shiftBlue, 0.3 * st.palette.chroma);
        gl.uniform3fv(glUniforms.u_colorBack, st.palette.back);
        gl.uniform3fv(glUniforms.u_colorTint, st.palette.tint);
        gl.uniform3fv(glUniforms.u_colorHighlight, st.palette.hi);
        gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);

        // Blit bottom-left viewport region of WebGL canvas into button's 2D canvas
        var sy = glCanvas.height - bh;
        st.ctx2d.clearRect(0, 0, bw, bh);
        st.ctx2d.drawImage(glCanvas, 0, sy, bw, bh, 0, 0, bw, bh);

        if (st.el.getAttribute("data-lm-webgl") !== "ready") {
            st.el.setAttribute("data-lm-webgl", "ready");
        }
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
        var dpr = Math.min(window.devicePixelRatio || 1, isMobile() ? 1.25 : 1.5);
        var bw = Math.min(MAX_SURFACE_W, Math.max(1, Math.round(w * dpr)));
        var bh = Math.min(MAX_SURFACE_H, Math.max(1, Math.round(h * dpr)));
        var changed = bw !== st.bw || bh !== st.bh;
        st.w = w;
        st.h = h;
        st.bw = bw;
        st.bh = bh;
        if (changed) {
            st.canvas.width = bw;
            st.canvas.height = bh;
        }
        return true;
    }

    function spawnRipple(st, clientX, clientY) {
        if (isReducedMotion() || isDisabledOrBusy(st.el)) return;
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

    function bindEntry(el) {
        if (!el || !isEligible(el) || entries.has(el)) return;
        var layers = ensureLayers(el);
        var ctx2d = layers.canvas.getContext("2d");
        var st = {
            el: el,
            canvas: layers.canvas,
            ctx2d: ctx2d,
            ripples: layers.ripples,
            palette: readPalette(el),
            time: (seedSeq++ * 1.37) % 10,
            speed: SPEED_IDLE,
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
            if (evt.button !== 0 && evt.pointerType === "mouse") return;
            if (isDisabledOrBusy(el)) return;
            st.pressed = true;
            el.classList.add("is-pressed");
        }
        function onUp() {
            st.pressed = false;
            el.classList.remove("is-pressed");
        }
        function onClick(evt) {
            if (isDisabledOrBusy(el)) return;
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
    function hasActiveInteraction(now) {
        var active = false;
        visibleEntries.forEach(function (st) {
            if (st.hovered || st.pressed || st.focused || now < st.burstUntil) {
                active = true;
            }
        });
        return active;
    }

    function targetIntervalMs(now) {
        if (hasActiveInteraction(now)) return 16; // 60fps active
        if (isGlisseOn() || isMobile()) return 50; // 20fps idle with Glisse / mobile
        return 33; // 30fps idle
    }

    function tick(now) {
        rafId = 0;
        if (document.hidden || !webglReady || isReducedMotion() || !visibleEntries.size) {
            return;
        }

        var active = hasActiveInteraction(now);
        if (!active && now < scrollUntil) {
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

        visibleEntries.forEach(function (st) {
            if (!st.el.isConnected) {
                unbindEntry(st.el);
                return;
            }
            if (!st.w || !st.h) return;
            if (isDisabledOrBusy(st.el)) {
                renderEntry(st);
                return;
            }
            if (now >= st.burstUntil) {
                var target = st.hovered ? SPEED_HOVER : SPEED_IDLE;
                st.speed += (target - st.speed) * Math.min(1, dt * 8.0);
            }
            st.time += dt * st.speed;
            renderEntry(st);
        });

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
        visibleEntries.forEach(function (st) {
            if (st.el.isConnected && measureEntry(st)) {
                renderEntry(st);
            }
        });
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
        if (scope.matches && scope.matches(BTN_SELECTOR) && isEligible(scope)) {
            bindEntry(scope);
        }
        scope.querySelectorAll(BTN_SELECTOR).forEach(function (el) {
            if (isEligible(el)) bindEntry(el);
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
