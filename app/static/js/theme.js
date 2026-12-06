/* Valhalla Tutor — Predictable, Synchronized Light/Dark Theme Transitions & Lifecycle Sync */
(function () {
    "use strict";

    var THEME_SWITCH_CLASS = "vt-theme-switching";
    var activeTransition = null;

    function prefersReducedMotion() {
        try {
            return Boolean(
                window.matchMedia &&
                window.matchMedia("(prefers-reduced-motion: reduce)").matches
            );
        } catch (_) {
            return false;
        }
    }

    function normalizeTheme(theme) {
        return theme === "dark" ? "dark" : "light";
    }

    function getCurrentTheme() {
        return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    }

    function syncThemeControls(theme) {
        var isDark = theme === "dark";
        document.querySelectorAll('.vt-theme-btn, [data-action="theme"]').forEach(function (btn) {
            btn.setAttribute("aria-pressed", String(isDark));
        });
        document.querySelectorAll(".h-captcha, .g-recaptcha").forEach(function (el) {
            el.setAttribute("data-theme", theme);
        });
    }

    function applyValhallaTheme(theme, options) {
        var next = normalizeTheme(theme);
        var opts = options || {};
        var root = document.documentElement;

        root.setAttribute("data-theme", next);
        root.classList.toggle("dark", next === "dark");
        root.style.colorScheme = next;
        syncThemeControls(next);

        if (opts.persist !== false) {
            try {
                localStorage.setItem("valhalla_theme", next);
            } catch (_) {}
        }
        return next;
    }

    function clearThemeSwitchingClass() {
        document.documentElement.classList.remove(THEME_SWITCH_CLASS);
    }

    function commitThemeUpdate(next, isCustom) {
        var root = document.documentElement;
        if (isCustom) {
            root.setAttribute("data-vt-locked-theme", next);
        }
        applyValhallaTheme(next);
    }

    function persistCustomThemeIfNeeded(next, isCustom) {
        if (!isCustom) return;
        try {
            var meta = document.querySelector('meta[name="csrf-token"]');
            var csrf = meta ? meta.getAttribute("content") || "" : "";
            if (csrf) {
                fetch("/api/settings/appearance", {
                    method: "POST",
                    keepalive: true,
                    headers: {
                        "Content-Type": "application/json",
                        "X-CSRF-Token": csrf,
                    },
                    body: JSON.stringify({ mode: next }),
                }).catch(function () {});
            }
        } catch (_) {}
        window.dispatchEvent(new CustomEvent("vt:theme-mode-changed", { detail: { mode: next } }));
    }

    function toggleValhallaTheme() {
        var root = document.documentElement;
        var next = getCurrentTheme() === "dark" ? "light" : "dark";
        var isCustom = root.hasAttribute("data-vt-locked-theme");

        if (activeTransition && typeof activeTransition.skipTransition === "function") {
            try {
                activeTransition.skipTransition();
            } catch (_) {}
            activeTransition = null;
        }

        var canViewTransition =
            typeof document.startViewTransition === "function" &&
            !prefersReducedMotion() &&
            !root.classList.contains("vt-lang-switching");

        root.classList.add(THEME_SWITCH_CLASS);

        if (canViewTransition) {
            try {
                var transition = document.startViewTransition(function () {
                    commitThemeUpdate(next, isCustom);
                });
                activeTransition = transition;
                Promise.resolve(transition.finished)
                    .catch(function () {})
                    .finally(function () {
                        if (activeTransition === transition) {
                            activeTransition = null;
                        }
                        clearThemeSwitchingClass();
                    });
            } catch (_) {
                commitThemeUpdate(next, isCustom);
                window.requestAnimationFrame(clearThemeSwitchingClass);
            }
        } else {
            commitThemeUpdate(next, isCustom);
            window.requestAnimationFrame(clearThemeSwitchingClass);
        }

        persistCustomThemeIfNeeded(next, isCustom);
    }

    window.applyValhallaTheme = applyValhallaTheme;
    window.toggleValhallaTheme = toggleValhallaTheme;

    document.addEventListener("click", function (evt) {
        if (evt.defaultPrevented) return;
        var btn = evt.target && evt.target.closest
            ? evt.target.closest('.vt-theme-btn, [data-action="theme"]')
            : null;
        if (!btn) return;
        evt.preventDefault();
        toggleValhallaTheme();
    });

    window.addEventListener("storage", function (evt) {
        if (evt.key === "valhalla_theme" && (evt.newValue === "dark" || evt.newValue === "light")) {
            var root = document.documentElement;
            root.classList.add(THEME_SWITCH_CLASS);
            if (root.hasAttribute("data-vt-locked-theme")) {
                root.setAttribute("data-vt-locked-theme", evt.newValue);
            }
            applyValhallaTheme(evt.newValue, { persist: false });
            window.requestAnimationFrame(clearThemeSwitchingClass);
            window.dispatchEvent(new CustomEvent("vt:theme-mode-changed", { detail: { mode: evt.newValue } }));
        }
    });

    function syncThemeOnRestore() {
        clearThemeSwitchingClass();
        var root = document.documentElement;
        if (!root.hasAttribute("data-vt-locked-theme")) {
            try {
                var saved = localStorage.getItem("valhalla_theme");
                if (saved === "dark" || saved === "light") {
                    if (getCurrentTheme() !== saved) {
                        root.classList.add(THEME_SWITCH_CLASS);
                        applyValhallaTheme(saved, { persist: false });
                        window.requestAnimationFrame(clearThemeSwitchingClass);
                        return;
                    }
                }
            } catch (_) {}
        }
        syncThemeControls(getCurrentTheme());
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", syncThemeOnRestore);
    } else {
        syncThemeOnRestore();
    }
    window.addEventListener("pageshow", syncThemeOnRestore);
    window.addEventListener("pagehide", clearThemeSwitchingClass);
})();
