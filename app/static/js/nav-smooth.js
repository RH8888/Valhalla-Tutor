/* Valhalla Tutor — Lightweight Committed-Press Prefetch Hints (Zero Hover DB Spam) */
(function () {
    "use strict";

    var MAX_HINTED_URLS = 24;
    var hintedUrls = new Set();
    var SKIP_PREFIXES = ["/set-language", "/auth/", "/api/", "/ws/"];
    var SKIP_SEGMENTS = ["/download", "/export", "/pdf", "/backup", "/logout"];

    function shouldSaveData() {
        try {
            return Boolean(navigator.connection && navigator.connection.saveData);
        } catch (_) {
            return false;
        }
    }

    function isSafePrefetchTarget(anchor) {
        if (!anchor) return null;
        if (anchor.hasAttribute("download") || anchor.hasAttribute("data-lang-switch") || anchor.hasAttribute("data-no-prefetch")) {
            return null;
        }
        var target = (anchor.getAttribute("target") || "").trim().toLowerCase();
        if (target && target !== "_self") return null;

        if (
            anchor.hasAttribute("hx-get") ||
            anchor.hasAttribute("hx-post") ||
            anchor.hasAttribute("hx-put") ||
            anchor.hasAttribute("hx-patch") ||
            anchor.hasAttribute("hx-delete")
        ) {
            return null;
        }

        var rawHref = (anchor.getAttribute("href") || "").trim();
        if (!rawHref || rawHref.charAt(0) === "#") return null;
        var lowerHref = rawHref.toLowerCase();
        if (
            lowerHref.indexOf("javascript:") === 0 ||
            lowerHref.indexOf("mailto:") === 0 ||
            lowerHref.indexOf("tel:") === 0 ||
            lowerHref.indexOf("tg:") === 0
        ) {
            return null;
        }

        var parsed;
        try {
            parsed = new URL(anchor.href, window.location.href);
        } catch (_) {
            return null;
        }

        if (parsed.origin !== window.location.origin) return null;
        if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
        if (parsed.pathname === window.location.pathname && parsed.search === window.location.search) {
            return null;
        }

        var path = parsed.pathname || "/";
        for (var i = 0; i < SKIP_PREFIXES.length; i += 1) {
            if (path.indexOf(SKIP_PREFIXES[i]) === 0) return null;
        }
        var lowerPath = path.toLowerCase();
        for (var j = 0; j < SKIP_SEGMENTS.length; j += 1) {
            if (lowerPath.indexOf(SKIP_SEGMENTS[j]) !== -1) return null;
        }

        return parsed.pathname + parsed.search;
    }

    function emitPrefetchHint(url) {
        if (!url || hintedUrls.has(url) || hintedUrls.size >= MAX_HINTED_URLS) return;
        if (!document.head) return;
        hintedUrls.add(url);

        var link = document.createElement("link");
        link.rel = "prefetch";
        link.as = "document";
        link.href = url;
        document.head.appendChild(link);
    }

    function handlePress(evt) {
        if (shouldSaveData()) return;
        if (evt.type === "pointerdown" && evt.button !== 0) return;
        if (evt.metaKey || evt.ctrlKey || evt.shiftKey || evt.altKey) return;

        var anchor = evt.target && evt.target.closest ? evt.target.closest("a[href]") : null;
        var targetUrl = isSafePrefetchTarget(anchor);
        if (targetUrl) {
            emitPrefetchHint(targetUrl);
        }
    }

    document.addEventListener("pointerdown", handlePress, { passive: true });
    document.addEventListener("touchstart", handlePress, { passive: true });
})();
