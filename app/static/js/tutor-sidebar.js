/* Valhalla Tutor — Hybrid Navigation Controller (3-State Sidebar + Auto RTL/LTR + Slim Header) */
(function () {
    "use strict";

    var KEY_STATE = "valhalla_sidebar_state";       // "expanded" | "collapsed" | "hidden"
    var KEY_LAST_OPEN = "valhalla_sidebar_last_open"; // "expanded" | "collapsed"
    var KEY_POS = "valhalla_sidebar_position";      // "auto" | "right" | "left"
    var KEY_LEGACY_SIDE = "valhalla_sidebar_side";
    var desktopMQ = window.matchMedia("(min-width: 1024px)");

    var root = document.documentElement;
    var sidebar = null;
    var tooltipEl = null;
    var flyoutEl = null;
    var flyoutTrigger = null;
    var notifEl = null;
    var notifTrigger = null;
    var langMenu = null;
    var langTrigger = null;
    var profileMenu = null;
    var profileTrigger = null;
    var lastDrawerOpener = null;

    function isRtl() {
        return root.dir === "rtl";
    }

    function isDesktop() {
        return desktopMQ.matches;
    }

    function getState() {
        var s = root.getAttribute("data-vs-state");
        if (s === "expanded" || s === "collapsed" || s === "hidden") return s;
        return "expanded";
    }

    function getPosPref() {
        var p = root.getAttribute("data-vs-position-pref");
        if (p === "right" || p === "left" || p === "auto") return p;
        return "auto";
    }

    function getSide() {
        var s = root.getAttribute("data-vs-side");
        if (s === "left" || s === "right") return s;
        return isRtl() ? "right" : "left";
    }

    function isCollapsedRail() {
        return isDesktop() && getState() === "collapsed";
    }

    function syncControlLabels() {
        var st = getState();
        var pref = getPosPref();

        document.querySelectorAll("[data-vs-set-state]").forEach(function (btn) {
            btn.setAttribute("aria-pressed", btn.getAttribute("data-vs-set-state") === st ? "true" : "false");
        });
        document.querySelectorAll("[data-vs-set-pos]").forEach(function (btn) {
            btn.setAttribute("aria-pressed", btn.getAttribute("data-vs-set-pos") === pref ? "true" : "false");
        });
        document.querySelectorAll("[data-vs-toggle-visibility]").forEach(function (btn) {
            var visible = isDesktop() ? (st !== "hidden") : root.classList.contains("vs-drawer-open");
            btn.setAttribute("aria-expanded", visible ? "true" : "false");
            var showLbl = btn.getAttribute("data-label-show") || "Show sidebar";
            var hideLbl = btn.getAttribute("data-label-hide") || "Hide sidebar";
            btn.setAttribute("aria-label", visible ? hideLbl : showLbl);
        });
        document.querySelectorAll("[data-vs-toggle-rail]").forEach(function (btn) {
            var isExpanded = st === "expanded";
            btn.setAttribute("aria-expanded", isExpanded ? "true" : "false");
            var collapseLbl = btn.getAttribute("data-label-collapse") || "Collapse to icons";
            var expandLbl = btn.getAttribute("data-label-expand") || "Expand sidebar";
            btn.setAttribute("aria-label", isExpanded ? collapseLbl : expandLbl);
            btn.setAttribute("title", (isExpanded ? collapseLbl : expandLbl) + " (Alt+B)");
        });
    }

    function setState(nextState, persist) {
        if (nextState !== "expanded" && nextState !== "collapsed" && nextState !== "hidden") {
            nextState = "expanded";
        }
        root.setAttribute("data-vs-state", nextState);
        if (persist !== false) {
            try {
                localStorage.setItem(KEY_STATE, nextState);
                if (nextState === "expanded" || nextState === "collapsed") {
                    localStorage.setItem(KEY_LAST_OPEN, nextState);
                }
            } catch (_) {}
        }
        hideTooltip();
        closeFlyout();
        syncControlLabels();
        window.requestAnimationFrame(function () {
            window.dispatchEvent(new Event("resize"));
        });
    }

    function getLastOpenState() {
        try {
            var saved = localStorage.getItem(KEY_LAST_OPEN);
            if (saved === "expanded" || saved === "collapsed") return saved;
        } catch (_) {}
        return window.innerWidth >= 1280 ? "expanded" : "collapsed";
    }

    function applyPosition(pref, persist) {
        if (pref !== "auto" && pref !== "right" && pref !== "left") {
            pref = "auto";
        }
        var effectiveSide = pref === "auto" ? (isRtl() ? "right" : "left") : pref;
        root.setAttribute("data-vs-position-pref", pref);
        root.setAttribute("data-vs-side", effectiveSide);
        if (persist !== false) {
            try {
                localStorage.setItem(KEY_POS, pref);
            } catch (_) {}
        }
        hideTooltip();
        closeFlyout();
        closeNotif();
        syncControlLabels();
        window.requestAnimationFrame(function () {
            window.dispatchEvent(new Event("resize"));
        });
    }

    /* ----------------------------------------------------------------------
       Tooltip (Collapsed Icon Rail)
       ---------------------------------------------------------------------- */
    function showTooltip(el) {
        if (!tooltipEl || !isCollapsedRail()) return;
        var text = el.getAttribute("data-vs-tip");
        if (!text) return;
        var rect = el.getBoundingClientRect();
        tooltipEl.textContent = text;
        tooltipEl.style.top = (rect.top + rect.height / 2) + "px";
        if (getSide() === "right") {
            tooltipEl.style.right = (window.innerWidth - rect.left + 10) + "px";
            tooltipEl.style.left = "auto";
        } else {
            tooltipEl.style.left = (rect.right + 10) + "px";
            tooltipEl.style.right = "auto";
        }
        tooltipEl.classList.add("is-open");
    }

    function hideTooltip() {
        if (tooltipEl) tooltipEl.classList.remove("is-open");
    }

    /* ----------------------------------------------------------------------
       Flyout Submenu (Collapsed Icon Rail)
       ---------------------------------------------------------------------- */
    function closeFlyout() {
        if (flyoutEl) flyoutEl.classList.remove("is-open");
        if (flyoutTrigger) {
            flyoutTrigger.setAttribute("aria-expanded", "false");
            flyoutTrigger = null;
        }
    }

    function openFlyout(trigger) {
        if (!flyoutEl) return;
        var item = trigger.closest(".vs-group-item");
        if (!item) return;
        var titleEl = trigger.querySelector(".vs-label");
        var links = item.querySelectorAll(".vs-submenu .vs-sublink");
        if (!links.length) return;

        var nodes = [];
        var hdr = document.createElement("div");
        hdr.className = "vs-flyout-title";
        hdr.textContent = titleEl ? titleEl.textContent.trim() : "";
        nodes.push(hdr);

        links.forEach(function (src) {
            var a = document.createElement("a");
            a.href = src.getAttribute("href") || "#";
            a.className = "vs-flyout-link" + (src.classList.contains("is-active") ? " is-active" : "");
            var span = document.createElement("span");
            span.textContent = src.textContent.trim();
            a.appendChild(span);
            if (src.hasAttribute("aria-current")) {
                a.setAttribute("aria-current", src.getAttribute("aria-current"));
            }
            a.addEventListener("click", closeFlyout);
            nodes.push(a);
        });

        flyoutEl.replaceChildren.apply(flyoutEl, nodes);
        var rect = trigger.getBoundingClientRect();
        var topPos = Math.min(Math.max(8, rect.top - 4), Math.max(8, window.innerHeight - 280));
        flyoutEl.style.top = topPos + "px";
        if (getSide() === "right") {
            flyoutEl.style.right = (window.innerWidth - rect.left + 10) + "px";
            flyoutEl.style.left = "auto";
        } else {
            flyoutEl.style.left = (rect.right + 10) + "px";
            flyoutEl.style.right = "auto";
        }
        flyoutTrigger = trigger;
        trigger.setAttribute("aria-expanded", "true");
        flyoutEl.classList.add("is-open");
    }

    /* ----------------------------------------------------------------------
       Header Notifications Popover & Profile Menu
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
        closeFlyout();
        hideTooltip();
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
            var host = mirror.closest(".vs-link, .vs-group-btn, .vs-header-btn");
            if (host) host.classList.toggle("has-unread", hasUnread);
        });
    }

    function init() {
        sidebar = document.getElementById("vs-sidebar");
        if (!sidebar) return;

        tooltipEl = document.getElementById("vs-tooltip");
        flyoutEl = document.getElementById("vs-flyout");
        notifEl = document.getElementById("vs-notif-popover");
        langMenu = document.getElementById("vs-lang-menu");
        langTrigger = document.querySelector("[data-vs-lang-trigger]");
        profileMenu = document.getElementById("vs-profile-menu");
        profileTrigger = document.querySelector("[data-vs-profile-trigger]");

        // Clear stale legacy manual side key so automatic RTL/LTR works reliably
        try { localStorage.removeItem(KEY_LEGACY_SIDE); } catch (_) {}

        var savedPos = "auto";
        try {
            var p = localStorage.getItem(KEY_POS);
            if (p === "auto" || p === "right" || p === "left") savedPos = p;
        } catch (_) {}
        applyPosition(savedPos, false);

        var savedState = root.getAttribute("data-vs-state") || "expanded";
        setState(savedState, false);
        expandActiveGroups();

        window.toggleMobileMenu = toggleDrawer;

        // Re-sync automatic sidebar side whenever <html dir> changes
        var dirObserver = new MutationObserver(function (mutations) {
            for (var i = 0; i < mutations.length; i++) {
                if (mutations[i].attributeName === "dir" && getPosPref() === "auto") {
                    applyPosition("auto", false);
                    break;
                }
            }
        });
        dirObserver.observe(root, { attributes: true, attributeFilter: ["dir"] });

        window.addEventListener("pageshow", function () {
            if (getPosPref() === "auto") applyPosition("auto", false);
            syncControlLabels();
        });

        document.addEventListener("click", function (evt) {
            var t = evt.target;
            if (!t || !t.closest) return;

            if (t.closest("[data-vs-toggle-visibility]")) {
                if (isDesktop()) {
                    setState(getState() === "hidden" ? getLastOpenState() : "hidden", true);
                } else {
                    toggleDrawer();
                }
                return;
            }
            if (t.closest("[data-vs-toggle-rail]")) {
                setState(getState() === "collapsed" ? "expanded" : "collapsed", true);
                return;
            }
            if (t.closest("[data-vs-hide-sidebar]")) {
                setState("hidden", true);
                return;
            }
            var setStateBtn = t.closest("[data-vs-set-state]");
            if (setStateBtn) {
                setState(setStateBtn.getAttribute("data-vs-set-state"), true);
                return;
            }
            var setPosBtn = t.closest("[data-vs-set-pos]");
            if (setPosBtn) {
                applyPosition(setPosBtn.getAttribute("data-vs-set-pos"), true);
                return;
            }
            if (t.closest("#vs-mobile-close") || t.closest("#vs-backdrop")) {
                toggleDrawer(true);
                return;
            }

            if (t.closest("[data-vs-lang-trigger]")) {
                evt.preventDefault();
                evt.stopPropagation();
                closeNotif();
                closeProfile();
                closeFlyout();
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
                    if (getPosPref() === "auto") {
                        applyPosition("auto", false);
                    }
                }
                return;
            }

            if (t.closest("[data-vs-profile-trigger]")) {
                evt.preventDefault();
                evt.stopPropagation();
                closeNotif();
                closeLang();
                closeFlyout();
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
                if (isCollapsedRail()) {
                    if (flyoutEl && flyoutEl.classList.contains("is-open") && flyoutTrigger === grpBtn) {
                        closeFlyout();
                    } else {
                        openFlyout(grpBtn);
                    }
                } else {
                    var grp = grpBtn.closest(".vs-group-item");
                    if (!grp) return;
                    var nextOpen = !grp.classList.contains("is-open");
                    grp.classList.toggle("is-open", nextOpen);
                    grpBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
                }
                return;
            }

            if (flyoutEl && flyoutEl.classList.contains("is-open") && !t.closest("#vs-flyout")) {
                closeFlyout();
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

        // Tooltips on collapsed icon rail
        sidebar.addEventListener("pointerenter", function (evt) {
            var el = evt.target && evt.target.closest ? evt.target.closest("[data-vs-tip]") : null;
            if (el) showTooltip(el);
        }, true);
        sidebar.addEventListener("pointerleave", function (evt) {
            var el = evt.target && evt.target.closest ? evt.target.closest("[data-vs-tip]") : null;
            if (el) hideTooltip();
        }, true);
        sidebar.addEventListener("focusin", function (evt) {
            var el = evt.target && evt.target.closest ? evt.target.closest("[data-vs-tip]") : null;
            if (el) showTooltip(el);
        });
        sidebar.addEventListener("focusout", function () {
            hideTooltip();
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
                } else if (flyoutEl && flyoutEl.classList.contains("is-open")) {
                    var fBtn = flyoutTrigger;
                    closeFlyout();
                    if (fBtn) fBtn.focus();
                } else if (notifEl && notifEl.classList.contains("is-open")) {
                    var nBtn = notifTrigger;
                    closeNotif();
                    if (nBtn) nBtn.focus();
                } else if (root.classList.contains("vs-drawer-open")) {
                    toggleDrawer(true);
                }
            } else if (evt.altKey && !evt.ctrlKey && !evt.metaKey && evt.key.toLowerCase() === "b" && isDesktop()) {
                evt.preventDefault();
                if (evt.shiftKey) {
                    setState(getState() === "hidden" ? getLastOpenState() : "hidden", true);
                } else {
                    var cur = getState();
                    var next = cur === "expanded" ? "collapsed" : (cur === "collapsed" ? "hidden" : "expanded");
                    setState(next, true);
                }
            }
        });

        desktopMQ.addEventListener("change", function (e) {
            if (e.matches && root.classList.contains("vs-drawer-open")) {
                toggleDrawer(true);
            }
            closeFlyout();
            closeNotif();
            closeLang();
            closeProfile();
            hideTooltip();
            syncControlLabels();
        });

        document.body.addEventListener("htmx:afterSwap", function (evt) {
            var tgt = evt.target;
            if (tgt && ["tutor-unread-badge", "teacher-qa-unread-badge", "vt-notif-badge"].indexOf(tgt.id) !== -1) {
                syncUnreadIndicator(tgt.id);
            }
        });
        document.body.addEventListener("htmx:afterSettle", expandActiveGroups);
        window.requestAnimationFrame(function () {
            syncUnreadIndicator("tutor-unread-badge");
            syncUnreadIndicator("teacher-qa-unread-badge");
            syncUnreadIndicator("vt-notif-badge");
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
