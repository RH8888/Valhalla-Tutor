/**
 * Read-only per-tab View as Student preview guard.
 * Propagates _pv token on navigation links & HTMX requests (never cookies -> zero cross-tab leakage)
 * and blocks accidental mutations client-side (server-side ALSO strictly enforces 403).
 */
(function () {
    "use strict";

    var body = document.body;
    if (!body) return;
    var token = body.getAttribute("data-preview-token");
    if (!token) return;
    var isEmbed = body.getAttribute("data-preview-embed") === "1";
    var readonlyMsg = body.getAttribute("data-preview-readonly-msg") || "Read-only preview mode: modifications are disabled.";
    var toastTimer = null;

    function showReadonlyToast(msg) {
        var el = document.getElementById("vp-readonly-toast");
        if (!el) {
            el = document.createElement("div");
            el.id = "vp-readonly-toast";
            el.className = "vp-readonly-toast";
            el.setAttribute("role", "status");
            document.body.appendChild(el);
        }
        el.textContent = "🔒 " + (msg || readonlyMsg);
        el.classList.add("is-visible");
        if (toastTimer) clearTimeout(toastTimer);
        toastTimer = setTimeout(function () {
            el.classList.remove("is-visible");
        }, 2800);
    }

    function appendPv(rawHref) {
        if (!rawHref) return rawHref;
        try {
            var u = new URL(rawHref, window.location.origin);
            if (u.origin !== window.location.origin) return rawHref;
            if (!u.pathname.startsWith("/student/")) return rawHref;
            u.searchParams.set("_pv", token);
            if (isEmbed) u.searchParams.set("_pv_embed", "1");
            return u.pathname + u.search + u.hash;
        } catch (_) {
            return rawHref;
        }
    }

    function rewriteLinks(root) {
        (root || document).querySelectorAll('a[href^="/student/"]').forEach(function (a) {
            var href = a.getAttribute("href");
            if (href) a.setAttribute("href", appendPv(href));
        });
    }

    function markMutatingControls(root) {
        (root || document).querySelectorAll("form").forEach(function (f) {
            var action = (f.getAttribute("action") || "").trim();
            if (action.startsWith("/tutor/preview/") || action === "/auth/logout") return;
            var method = (f.getAttribute("method") || "GET").toUpperCase();
            if (method !== "GET") {
                f.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]').forEach(function (btn) {
                    btn.classList.add("vp-readonly-disabled");
                    btn.setAttribute("aria-disabled", "true");
                });
            }
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        rewriteLinks(document);
        markMutatingControls(document);

        // Live click guard to guarantee dynamic /student/ links keep _pv
        document.addEventListener("click", function (evt) {
            var a = evt.target && evt.target.closest ? evt.target.closest('a[href^="/student/"]') : null;
            if (!a) return;
            var href = a.getAttribute("href");
            if (href && href.indexOf("_pv=") === -1) {
                a.setAttribute("href", appendPv(href));
            }
        }, true);

        // Block mutating form submits client-side (except preview exit/switch)
        document.addEventListener("submit", function (evt) {
            var f = evt.target;
            if (!f || f.tagName !== "FORM") return;
            var action = (f.getAttribute("action") || "").trim();
            if (action.startsWith("/tutor/preview/")) return;
            var method = (f.getAttribute("method") || "GET").toUpperCase();
            if (method !== "GET") {
                evt.preventDefault();
                showReadonlyToast();
            }
        }, true);

        // Attach preview token header to HTMX GETs and cancel HTMX mutations
        document.body.addEventListener("htmx:configRequest", function (evt) {
            var verb = (evt.detail.verb || "get").toLowerCase();
            var path = evt.detail.path || "";
            if (verb !== "get" && !path.startsWith("/tutor/preview/")) {
                evt.preventDefault();
                showReadonlyToast();
                return;
            }
            evt.detail.headers["X-Student-Preview-Token"] = token;
        });

        // Wrap same-origin fetch() calls in preview mode so AJAX filters (e.g. progress analytics)
        // keep the previewed student context and block accidental mutations.
        if (typeof window.fetch === "function") {
            var origFetch = window.fetch.bind(window);
            window.fetch = function (input, init) {
                try {
                    var rawUrl = typeof input === "string" ? input : (input && input.url ? input.url : "");
                    var u = new URL(rawUrl, window.location.origin);
                    if (u.origin === window.location.origin) {
                        var isPreviewScoped = u.pathname.startsWith("/student/") || u.pathname.startsWith("/api/analytics/my-progress");
                        var method = ((init && init.method) || (input && input.method) || "GET").toUpperCase();
                        if (method !== "GET" && method !== "HEAD" && !u.pathname.startsWith("/tutor/preview/")) {
                            showReadonlyToast();
                            return Promise.reject(new Error(readonlyMsg));
                        }
                        if (isPreviewScoped) {
                            var nextInit = Object.assign({}, init || {});
                            var hdrs = new Headers((init && init.headers) || (input && input.headers) || undefined);
                            if (!hdrs.has("X-Student-Preview-Token")) {
                                hdrs.set("X-Student-Preview-Token", token);
                            }
                            nextInit.headers = hdrs;
                            if (!nextInit.credentials) nextInit.credentials = "same-origin";
                            return origFetch(input, nextInit);
                        }
                    }
                } catch (_) {}
                return origFetch(input, init);
            };
        }

        // Countdown timer in banner
        var timerEl = document.getElementById("vp-countdown");
        if (timerEl) {
            var expIso = timerEl.getAttribute("data-expires-at");
            if (expIso) {
                var expMs = Date.parse(expIso);
                function tick() {
                    var remSec = Math.max(0, Math.floor((expMs - Date.now()) / 1000));
                    var mm = Math.floor(remSec / 60);
                    var ss = remSec % 60;
                    timerEl.textContent = String(mm).padStart(2, "0") + ":" + String(ss).padStart(2, "0");
                }
                tick();
                setInterval(tick, 1000);
            }
        }
    });
})();
