/* Valhalla Tutor — Hybrid Navigation Controller (2-State Sidebar + Auto RTL/LTR + Slim Header) */
(function () {
    "use strict";

    var KEY_STATE = "valhalla_sidebar_state"; // "expanded" | "closed"
    var desktopMQ = window.matchMedia("(min-width: 1024px)");

    var root = document.documentElement;
    var sidebar = null;
    var notifEl = null;
    var notifTrigger = null;
    var langMenu = null;
    var langTrigger = null;
    var profileMenu = null;
    var profileTrigger = null;
    var lastDrawerOpener = null;
    var resizeTimer = null;

    function isRtl() {
        return root.dir === "rtl";
    }

    function isDesktop() {
        return desktopMQ.matches;
    }

    function getState() {
        var s = root.getAttribute("data-vs-state");
        return s === "closed" ? "closed" : "expanded";
    }

    function syncControlLabels() {
        var st = getState();
        document.querySelectorAll("[data-vs-toggle-visibility]").forEach(function (btn) {
            var visible = isDesktop() ? (st === "expanded") : root.classList.contains("vs-drawer-open");
            btn.setAttribute("aria-expanded", visible ? "true" : "false");
            var showLbl = btn.getAttribute("data-label-show") || "Show sidebar";
            var hideLbl = btn.getAttribute("data-label-hide") || "Hide sidebar";
            btn.setAttribute("aria-label", visible ? hideLbl : showLbl);
        });
    }

    function scheduleResize() {
        window.requestAnimationFrame(function () {
            window.dispatchEvent(new Event("resize"));
        });
        if (resizeTimer) window.clearTimeout(resizeTimer);
        resizeTimer = window.setTimeout(function () {
            resizeTimer = null;
            window.dispatchEvent(new Event("resize"));
        }, 260);
    }

    function setState(nextState, persist) {
        var normalized = nextState === "closed" ? "closed" : "expanded";
        root.setAttribute("data-vs-state", normalized);
        if (persist !== false) {
            try {
                localStorage.setItem(KEY_STATE, normalized);
            } catch (_) {}
        }
        syncControlLabels();
        scheduleResize();
    }

    function syncSide() {
        root.setAttribute("data-vs-side", isRtl() ? "right" : "left");
        closeNotif();
        syncControlLabels();
    }

    /* ----------------------------------------------------------------------
       Header Popovers (Notifications, Language Flags, Profile Menu)
       ---------------------------------------------------------------------- */
    function closeNotif() {
        if (notifEl) notifEl.classList.remove("is-open");
        if (notifTrigger) {
            notifTrigger.setAttribute("aria-expanded", "false");
            notifTrigger = null;
        }
    }

    function openNotif(trigger) {
        if (!notifEl) return;
        closeLang();
        closeProfile();
        var rect = trigger.getBoundingClientRect();
        notifEl.style.bottom = "auto";
        notifEl.style.top = Math.min(rect.bottom + 8, Math.max(12, window.innerHeight - 160)) + "px";
        if (isRtl()) {
            var leftEdge = Math.max(12, Math.min(rect.left, window.innerWidth - 340));
            notifEl.style.left = leftEdge + "px";
            notifEl.style.right = "auto";
        } else {
            var rightOffset = Math.max(12, window.innerWidth - rect.right);
            notifEl.style.right = rightOffset + "px";
            notifEl.style.left = "auto";
        }
        notifTrigger = trigger;
        trigger.setAttribute("aria-expanded", "true");
        notifEl.classList.add("is-open");

        if (window.htmx && typeof window.htmx.ajax === "function") {
            window.htmx.ajax("GET", "/notifications/dropdown", {
                target: "#vs-notif-popover-body",
                swap: "innerHTML"
            });
        }
    }

    function closeLang() {
        if (langMenu) langMenu.classList.remove("is-open");
        if (langTrigger) langTrigger.setAttribute("aria-expanded", "false");
    }

    function closeProfile() {
        if (profileMenu) profileMenu.classList.remove("is-open");
        if (profileTrigger) profileTrigger.setAttribute("aria-expanded", "false");
    }

    /* ----------------------------------------------------------------------
       Mobile Overlay Drawer
       ---------------------------------------------------------------------- */
    function toggleDrawer(forceClose) {
        var open = root.classList.contains("vs-drawer-open");
        var nextOpen = forceClose === true ? false : !open;
        root.classList.toggle("vs-drawer-open", nextOpen);
        document.body.classList.toggle("overflow-hidden", nextOpen);
        syncControlLabels();
        closeNotif();
        closeLang();
        closeProfile();
        if (nextOpen) {
            lastDrawerOpener = document.activeElement;
            var closeBtn = document.getElementById("vs-mobile-close") || (sidebar && sidebar.querySelector("a, button"));
            if (closeBtn) window.setTimeout(function () { closeBtn.focus(); }, 20);
        } else if (lastDrawerOpener && typeof lastDrawerOpener.focus === "function") {
            lastDrawerOpener.focus();
            lastDrawerOpener = null;
        }
    }

    /* ----------------------------------------------------------------------
       Active Submenu Auto-Expansion & Badge Mirroring
       ---------------------------------------------------------------------- */
    function expandActiveGroups() {
        if (!sidebar) return;
        sidebar.querySelectorAll(".vs-group-item").forEach(function (group) {
            var hasActive = Boolean(group.querySelector(".vs-sublink.is-active, .vs-sublink[aria-current='page']"));
            group.classList.toggle("has-active", hasActive);
            if (hasActive) {
                group.classList.add("is-open");
                var btn = group.querySelector("[data-vs-group-toggle]");
                if (btn) btn.setAttribute("aria-expanded", "true");
            }
        });
    }

    function syncUnreadIndicator(sourceId) {
        var src = document.getElementById(sourceId);
        if (!src) return;
        var text = (src.textContent || "").trim();
        var hasUnread = !src.classList.contains("hidden") && text.length > 0 && text !== "0";

        document.querySelectorAll('[data-sync-badge="' + sourceId + '"]').forEach(function (mirror) {
            if (sourceId === "vt-notif-badge") {
                mirror.className = src.className;
            }
            var clones = Array.prototype.map.call(src.childNodes, function (n) { return n.cloneNode(true); });
            mirror.replaceChildren.apply(mirror, clones);
            var host = mirror.closest(".vs-link, .vs-group-btn, .vs-header-btn, .st-bnav-item");
            if (host) host.classList.toggle("has-unread", hasUnread);
        });
    }

    function init() {
        sidebar = document.getElementById("vs-sidebar");
        if (!sidebar) return;

        notifEl = document.getElementById("vs-notif-popover");
        langMenu = document.getElementById("vs-lang-menu");
        langTrigger = document.querySelector("[data-vs-lang-trigger]");
        profileMenu = document.getElementById("vs-profile-menu");
        profileTrigger = document.querySelector("[data-vs-profile-trigger]");

        // Remove legacy 3-state & manual-side keys
        try {
            localStorage.removeItem("valhalla_sidebar_side");
            localStorage.removeItem("valhalla_sidebar_position");
            localStorage.removeItem("valhalla_sidebar_last_open");
        } catch (_) {}

        syncSide();

        var initialState = root.getAttribute("data-vs-state");
        if (initialState === "hidden") initialState = "closed";
        setState(initialState === "closed" ? "closed" : "expanded", false);
        expandActiveGroups();

        // Enable slide transitions only after initial paint so page loads never flash
        window.requestAnimationFrame(function () {
            window.requestAnimationFrame(function () {
                root.classList.add("vs-ready");
            });
        });

        window.toggleMobileMenu = toggleDrawer;

        // Automatically mirror sidebar edge whenever <html dir> changes
        var dirObserver = new MutationObserver(function (mutations) {
            for (var i = 0; i < mutations.length; i++) {
                if (mutations[i].attributeName === "dir") {
                    syncSide();
                    break;
                }
            }
        });
        dirObserver.observe(root, { attributes: true, attributeFilter: ["dir"] });

        window.addEventListener("pageshow", function () {
            syncSide();
        });

        document.addEventListener("click", function (evt) {
            var t = evt.target;
            if (!t || !t.closest) return;

            if (t.closest("[data-vs-toggle-visibility]")) {
                if (isDesktop()) {
                    setState(getState() === "closed" ? "expanded" : "closed", true);
                } else {
                    toggleDrawer();
                }
                return;
            }
            if (t.closest("[data-vs-close-sidebar], #vs-mobile-close")) {
                if (isDesktop()) {
                    setState("closed", true);
                    var toggleBtn = document.getElementById("mobile-menu-btn");
                    if (toggleBtn && typeof toggleBtn.focus === "function") toggleBtn.focus();
                } else {
                    toggleDrawer(true);
                }
                return;
            }
            if (t.closest("#vs-backdrop")) {
                toggleDrawer(true);
                return;
            }

            if (t.closest("[data-vs-lang-trigger]")) {
                evt.preventDefault();
                evt.stopPropagation();
                closeNotif();
                closeProfile();
                if (langMenu) {
                    var openLang = !langMenu.classList.contains("is-open");
                    langMenu.classList.toggle("is-open", openLang);
                    if (langTrigger) langTrigger.setAttribute("aria-expanded", openLang ? "true" : "false");
                }
                return;
            }

            var langItem = t.closest("#vs-lang-menu [data-lang-switch]");
            if (langItem) {
                var targetLang = (langItem.getAttribute("data-lang-switch") || "").trim();
                closeLang();
                if (targetLang && targetLang === root.lang) {
                    evt.preventDefault();
                    evt.stopImmediatePropagation();
                    return;
                }
                if (targetLang === "fa" || targetLang === "en") {
                    root.setAttribute("dir", targetLang === "fa" ? "rtl" : "ltr");
                    root.setAttribute("lang", targetLang);
                    syncSide();
                }
                return;
            }

            if (t.closest("[data-vs-profile-trigger]")) {
                evt.preventDefault();
                evt.stopPropagation();
                closeNotif();
                closeLang();
                if (profileMenu) {
                    var openNext = !profileMenu.classList.contains("is-open");
                    profileMenu.classList.toggle("is-open", openNext);
                    if (profileTrigger) profileTrigger.setAttribute("aria-expanded", openNext ? "true" : "false");
                }
                return;
            }

            var notifBtn = t.closest("[data-vs-notif-trigger]");
            if (notifBtn) {
                evt.preventDefault();
                evt.stopPropagation();
                if (notifEl && notifEl.classList.contains("is-open") && notifTrigger === notifBtn) {
                    closeNotif();
                } else {
                    openNotif(notifBtn);
                }
                return;
            }

            var grpBtn = t.closest("[data-vs-group-toggle]");
            if (grpBtn) {
                evt.preventDefault();
                var grp = grpBtn.closest(".vs-group-item");
                if (!grp) return;
                var nextOpen = !grp.classList.contains("is-open");
                grp.classList.toggle("is-open", nextOpen);
                grpBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
                return;
            }

            if (t.closest('#vs-notif-popover [hx-target="#modal-container"]')) {
                closeNotif();
                return;
            }
            if (notifEl && notifEl.classList.contains("is-open") && !t.closest("#vs-notif-popover")) {
                closeNotif();
            }
            if (langMenu && langMenu.classList.contains("is-open") && !t.closest(".vs-lang-wrap")) {
                closeLang();
            }
            if (profileMenu && profileMenu.classList.contains("is-open") && !t.closest(".vs-profile-wrap")) {
                closeProfile();
            }
        });

        // Keyboard shortcuts
        document.addEventListener("keydown", function (evt) {
            if (evt.key === "Escape") {
                if (langMenu && langMenu.classList.contains("is-open")) {
                    closeLang();
                    if (langTrigger) langTrigger.focus();
                } else if (profileMenu && profileMenu.classList.contains("is-open")) {
                    closeProfile();
                    if (profileTrigger) profileTrigger.focus();
                } else if (notifEl && notifEl.classList.contains("is-open")) {
                    var nBtn = notifTrigger;
                    closeNotif();
                    if (nBtn) nBtn.focus();
                } else if (root.classList.contains("vs-drawer-open")) {
                    toggleDrawer(true);
                }
            } else if (evt.altKey && !evt.ctrlKey && !evt.metaKey && evt.key.toLowerCase() === "b" && isDesktop()) {
                evt.preventDefault();
                setState(getState() === "closed" ? "expanded" : "closed", true);
            }
        });

        desktopMQ.addEventListener("change", function (e) {
            if (e.matches && root.classList.contains("vs-drawer-open")) {
                toggleDrawer(true);
            }
            closeNotif();
            closeLang();
            closeProfile();
            syncControlLabels();
        });

        document.body.addEventListener("htmx:afterSwap", function (evt) {
            var tgt = evt.target;
            if (tgt && ["tutor-unread-badge", "teacher-qa-unread-badge", "student-unread-badge", "student-qa-unread-badge", "vt-notif-badge"].indexOf(tgt.id) !== -1) {
                syncUnreadIndicator(tgt.id);
            }
            if (tgt && tgt.id === "vs-notif-popover-body") {
                var verb = evt.detail && evt.detail.requestConfig ? String(evt.detail.requestConfig.verb || "").toLowerCase() : "";
                if (verb === "post" && window.htmx && typeof window.htmx.ajax === "function" && document.getElementById("vt-notif-badge")) {
                    window.htmx.ajax("GET", "/notifications/unread-badge", {
                        target: "#vt-notif-badge",
                        swap: "outerHTML"
                    });
                }
            }
        });
        document.body.addEventListener("htmx:afterSettle", expandActiveGroups);
        window.requestAnimationFrame(function () {
            syncUnreadIndicator("tutor-unread-badge");
            syncUnreadIndicator("teacher-qa-unread-badge");
            syncUnreadIndicator("student-unread-badge");
            syncUnreadIndicator("student-qa-unread-badge");
            syncUnreadIndicator("vt-notif-badge");
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
