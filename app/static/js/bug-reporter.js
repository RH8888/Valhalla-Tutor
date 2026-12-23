/* Valhalla-Tutor Manual & Automatic Client-Side Bug Reporter (vanilla JS, strict CSP safe) */
(function () {
    "use strict";

    var CLIENT_ERR_ENDPOINT = "/api/bugs/client-error";
    var DEDUP_WINDOW_MS = 60000;
    var recentSent = new Map();
    var lastErrorRef = "";
    var isReporting = false;

    function getCsrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? (meta.getAttribute("content") || "") : "";
    }

    function safeRoutePath(raw) {
        try {
            var u = new URL(raw || window.location.href, window.location.origin);
            return u.pathname
                .replace(/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/g, "{id}")
                .replace(/\/\d+(?=\/|$)/g, "/{id}")
                .slice(0, 180);
        } catch (_) {
            return "/";
        }
    }

    function getClientContext() {
        return {
            route_template: safeRoutePath(window.location.href),
            locale: document.documentElement.getAttribute("lang") || "fa",
            theme: document.documentElement.getAttribute("data-theme") || "light",
            viewport: String(window.innerWidth || 0) + "x" + String(window.innerHeight || 0),
        };
    }

    function shouldSkipPath(path) {
        return path.indexOf("/api/bugs") === 0 || path === "/bugs" || path.indexOf("/bugs/") === 0;
    }

    function sendClientError(payload) {
        if (isReporting || !getCsrfToken()) return;
        var route = safeRoutePath(payload.route || window.location.href);
        if (shouldSkipPath(route)) return;

        var key = String(payload.source || "") + "|" + String(payload.exception_type || "") + "|" + route;
        var now = Date.now();
        var prev = recentSent.get(key) || 0;
        if (now - prev < DEDUP_WINDOW_MS) return;
        recentSent.set(key, now);

        var body = {
            source: payload.source || "frontend_js",
            exception_type: String(payload.exception_type || "ClientError").split(/[:\s]/)[0].slice(0, 100),
            stack: String(payload.stack || "").slice(0, 5000),
            route: route,
            method: payload.method || null,
            status_code: payload.status_code || null,
            theme: document.documentElement.getAttribute("data-theme") || "light",
            viewport: String(window.innerWidth || 0) + "x" + String(window.innerHeight || 0),
            htmx_trigger: payload.htmx_trigger || null,
        };

        isReporting = true;
        try {
            fetch(CLIENT_ERR_ENDPOINT, {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRF-Token": getCsrfToken(),
                },
                body: JSON.stringify(body),
                keepalive: true,
            })
                .then(function (resp) {
                    if (!resp || !resp.ok) return null;
                    return resp.json().catch(function () { return null; });
                })
                .then(function (data) {
                    if (data && data.reference_id) {
                        lastErrorRef = data.reference_id;
                    }
                })
                .catch(function () { })
                .finally(function () { isReporting = false; });
        } catch (_) {
            isReporting = false;
        }
    }

    // 1. JS Runtime Errors
    window.addEventListener("error", function (evt) {
        if (!evt) return;
        var src = evt.filename || "";
        if (src && (src.indexOf("chrome-extension://") === 0 || src.indexOf("moz-extension://") === 0)) return;
        var msg = String(evt.message || "");
        if (msg.toLowerCase().indexOf("resizeobserver loop") !== -1) return;
        var errObj = evt.error;
        var excName = (errObj && errObj.name) ? errObj.name : "JavaScriptError";
        var stack = (errObj && errObj.stack) ? errObj.stack : (src ? ("at " + src + ":" + (evt.lineno || 0) + ":" + (evt.colno || 0)) : "");
        sendClientError({
            source: "frontend_js",
            exception_type: excName,
            stack: stack,
            route: window.location.href,
        });
    });

    // 2. Unhandled Promise Rejections
    window.addEventListener("unhandledrejection", function (evt) {
        if (!evt) return;
        var reason = evt.reason;
        var excName = "UnhandledPromiseRejection";
        var stack = "";
        if (reason && typeof reason === "object") {
            if (reason.name === "AbortError") return;
            excName = reason.name || excName;
            stack = reason.stack || "";
        }
        sendClientError({
            source: "frontend_promise",
            exception_type: excName,
            stack: stack,
            route: window.location.href,
        });
    });

    // 3. HTMX 5xx Errors (never captures expected 4xx validation/auth)
    document.addEventListener("DOMContentLoaded", function () {
        if (document.body) {
            document.body.addEventListener("htmx:responseError", function (evt) {
                var xhr = evt.detail && evt.detail.xhr;
                if (!xhr) return;
                var errRefHeader = xhr.getResponseHeader && xhr.getResponseHeader("X-Error-Ref");
                if (errRefHeader) lastErrorRef = errRefHeader;
                if (xhr.status < 500) return;
                var elt = evt.detail && evt.detail.elt;
                var triggerPath = (evt.detail && evt.detail.pathInfo && evt.detail.pathInfo.requestPath) || window.location.href;
                sendClientError({
                    source: "htmx_api",
                    exception_type: "HTMX" + String(xhr.status),
                    route: triggerPath,
                    method: (evt.detail && evt.detail.requestConfig && evt.detail.requestConfig.verb) || "GET",
                    status_code: xhr.status,
                    htmx_trigger: elt && elt.id ? String(elt.id).slice(0, 60) : null,
                });
            });
        }
    });

    // 4. Accessible Manual Bug Report Modal Controller
    var lastTrigger = null;

    function openBugModal(triggerEl) {
        var modal = document.getElementById("vt-bug-modal");
        if (!modal) {
            window.location.assign("/bugs/report");
            return;
        }
        lastTrigger = triggerEl || document.activeElement;
        var ctx = getClientContext();
        var ctxInput = document.getElementById("vt-bug-context-input");
        var ctxPreview = document.getElementById("vt-bug-context-preview");
        var refInput = document.getElementById("vt-bug-err-ref");
        var formWrap = document.getElementById("vt-bug-form-wrap");
        var successWrap = document.getElementById("vt-bug-success-wrap");
        var errBox = document.getElementById("vt-bug-modal-error");

        if (ctxInput) ctxInput.value = JSON.stringify(ctx);
        if (ctxPreview) ctxPreview.textContent = JSON.stringify(ctx, null, 2);
        if (refInput && !refInput.value && lastErrorRef) refInput.value = lastErrorRef;
        if (formWrap) formWrap.classList.remove("hidden");
        if (successWrap) successWrap.classList.add("hidden");
        if (errBox) { errBox.classList.add("hidden"); errBox.textContent = ""; }

        modal.classList.add("is-open");
        var titleInput = document.getElementById("vt-bug-title");
        if (titleInput) setTimeout(function () { titleInput.focus(); }, 20);
    }

    function closeBugModal() {
        var modal = document.getElementById("vt-bug-modal");
        if (!modal) return;
        modal.classList.remove("is-open");
        if (lastTrigger && typeof lastTrigger.focus === "function") {
            lastTrigger.focus();
            lastTrigger = null;
        }
    }

    document.addEventListener("click", function (evt) {
        var opener = evt.target && evt.target.closest ? evt.target.closest("[data-bug-report-open]") : null;
        if (opener) {
            evt.preventDefault();
            var m = document.getElementById("mobile-menu");
            if (m && !m.classList.contains("hidden") && typeof window.toggleMobileMenu === "function") {
                window.toggleMobileMenu(true);
            }
            openBugModal(opener);
            return;
        }
        var closer = evt.target && evt.target.closest ? evt.target.closest("[data-bug-modal-close]") : null;
        if (closer) {
            evt.preventDefault();
            closeBugModal();
            return;
        }
        var modal = document.getElementById("vt-bug-modal");
        if (modal && evt.target === modal) {
            closeBugModal();
        }
    });

    document.addEventListener("keydown", function (evt) {
        if (evt.key === "Escape") {
            var modal = document.getElementById("vt-bug-modal");
            if (modal && modal.classList.contains("is-open")) closeBugModal();
        }
    });

    document.addEventListener("DOMContentLoaded", function () {
        var form = document.getElementById("vt-bug-modal-form");
        if (form) {
            form.addEventListener("submit", function (evt) {
                evt.preventDefault();
                var submitBtn = document.getElementById("vt-bug-submit-btn");
                var errBox = document.getElementById("vt-bug-modal-error");
                var formWrap = document.getElementById("vt-bug-form-wrap");
                var successWrap = document.getElementById("vt-bug-success-wrap");
                var successRef = document.getElementById("vt-bug-success-ref");
                var successLink = document.getElementById("vt-bug-success-link");

                if (errBox) { errBox.classList.add("hidden"); errBox.textContent = ""; }
                if (submitBtn) submitBtn.disabled = true;

                var fd = new FormData(form);
                fetch("/bugs/report", {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "Accept": "application/json",
                        "X-CSRF-Token": getCsrfToken(),
                    },
                    body: fd,
                })
                    .then(function (resp) {
                        return resp.json().catch(function () { return {}; }).then(function (data) {
                            if (!resp.ok) throw new Error(data.detail || "Submission failed.");
                            return data;
                        });
                    })
                    .then(function (data) {
                        form.reset();
                        if (successRef) successRef.textContent = data.reference_id || "";
                        if (successLink && data.detail_url) successLink.href = data.detail_url;
                        if (formWrap) formWrap.classList.add("hidden");
                        if (successWrap) successWrap.classList.remove("hidden");
                    })
                    .catch(function (err) {
                        if (errBox) {
                            errBox.textContent = err && err.message ? err.message : "Failed to submit report.";
                            errBox.classList.remove("hidden");
                        }
                    })
                    .finally(function () {
                        if (submitBtn) submitBtn.disabled = false;
                    });
            });
        }

        // Populate standalone report page preview if present
        var standaloneCtxInput = document.getElementById("vt-bug-page-context-input");
        var standaloneCtxPre = document.getElementById("vt-bug-page-context-preview");
        if (standaloneCtxInput || standaloneCtxPre) {
            var pCtx = getClientContext();
            var prefillRoute = (standaloneCtxInput && standaloneCtxInput.dataset.prefillRoute) || "";
            if (prefillRoute) pCtx.route_template = prefillRoute;
            if (standaloneCtxInput) standaloneCtxInput.value = JSON.stringify(pCtx);
            if (standaloneCtxPre) standaloneCtxPre.textContent = JSON.stringify(pCtx, null, 2);
        }
    });
})();
