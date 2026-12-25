/* Valhalla Tutor — Collapsible Vertical Sidebar Controller (CSP-safe, RTL/LTR aware) */
(function () {
    "use strict";

    var KEY_COLLAPSED = "valhalla_sidebar_collapsed";
    var KEY_SIDE = "valhalla_sidebar_side";
    var desktopMQ = window.matchMedia("(min-width: 1024px)");

    var root = document.documentElement;
    var sidebar = null;
    var tooltipEl = null;
    var flyoutEl = null;
    var flyoutTrigger = null;
    var notifEl = null;
    var notifTrigger = null;
    var lastDrawerOpener = null;

    function isRtl() {
        return root.dir === "rtl";
    }

    function isDesktop() {
        return desktopMQ.matches;
    }

    function isCollapsed() {
        return isDesktop() && root.getAttribute("data-vs-collapsed") === "1";
    }

    function getSide() {
        var s = root.getAttribute("data-vs-side");
        if (s === "left" || s === "right") return s;
        return isRtl() ? "right" : "left";
    }

    function setCollapsed(collapsed, persist) {
        var next = collapsed ? "1" : "0";
        root.setAttribute("data-vs-collapsed", next);
        if (persist !== false) {
            try { localStorage.setItem(KEY_COLLAPSED, next); } catch (_) {}
        }
        hideTooltip();
        closeFlyout();
        closeNotif();
        document.querySelectorAll("[data-vs-collapse-toggle]").forEach(function (btn) {
            btn.setAttribute("aria-expanded", collapsed ? "false" : "true");
            var expandLbl = btn.getAttribute("data-label-expand") || "Expand sidebar";
            var collapseLbl = btn.getAttribute("data-label-collapse") || "Collapse sidebar";
            var lbl = collapsed ? expandLbl : collapseLbl;
            btn.setAttribute("aria-label", lbl);
            btn.setAttribute("title", lbl + " (Alt+B)");
        });
        window.requestAnimationFrame(function () {
            window.dispatchEvent(new Event("resize"));
        });
    }

    function setSide(side, persist) {
        var next = side === "left" ? "left" : "right";
        root.setAttribute("data-vs-side", next);
        if (persist !== false) {
            try { localStorage.setItem(KEY_SIDE, next); } catch (_) {}
        }
        hideTooltip();
        closeFlyout();
        closeNotif();
        document.querySelectorAll("[data-vs-side-toggle]").forEach(function (btn) {
            var toLeft = btn.getAttribute("data-label-to-left") || "Move sidebar left";
            var toRight = btn.getAttribute("data-label-to-right") || "Move sidebar right";
            var lbl = next === "right" ? toLeft : toRight;
            btn.setAttribute("aria-label", lbl);
            btn.setAttribute("title", lbl);
        });
        window.requestAnimationFrame(function () {
            window.dispatchEvent(new Event("resize"));
        });
    }

    /* ----------------------------------------------------------------------
       Tooltip (Collapsed Icon Rail)
       ---------------------------------------------------------------------- */
    function showTooltip(el) {
        if (!tooltipEl || !isCollapsed()) return;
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
       Floating Flyout Submenu (Collapsed Icon Rail)
       ---------------------------------------------------------------------- */
    function closeFlyout() {
        if (flyoutEl) {
            flyoutEl.classList.remove("is-open");
        }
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
       Floating Notifications Popover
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
        closeFlyout();
        hideTooltip();
        var rect = trigger.getBoundingClientRect();
        if (isDesktop()) {
            var bottomPos = Math.max(12, window.innerHeight - rect.bottom);
            notifEl.style.top = "auto";
            notifEl.style.bottom = bottomPos + "px";
            if (getSide() === "right") {
                notifEl.style.right = (window.innerWidth - rect.left + 10) + "px";
                notifEl.style.left = "auto";
            } else {
                notifEl.style.left = (rect.right + 10) + "px";
                notifEl.style.right = "auto";
            }
        } else {
            notifEl.style.bottom = "auto";
            notifEl.style.top = Math.min(rect.bottom + 8, window.innerHeight - 160) + "px";
            if (isRtl()) {
                notifEl.style.left = "12px";
                notifEl.style.right = "auto";
            } else {
                notifEl.style.right = "12px";
                notifEl.style.left = "auto";
            }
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

    /* ----------------------------------------------------------------------
       Mobile Drawer (overrides global toggleMobileMenu for Tutor shell)
       ---------------------------------------------------------------------- */
    function toggleDrawer(forceClose) {
        var open = root.classList.contains("vs-drawer-open");
        var nextOpen = forceClose === true ? false : !open;
        root.classList.toggle("vs-drawer-open", nextOpen);
        document.body.classList.toggle("overflow-hidden", nextOpen);
        var btn = document.getElementById("mobile-menu-btn");
        if (btn) btn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
        closeNotif();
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
            var host = mirror.closest(".vs-link, .vs-group-btn, .vs-util-btn, .vs-mobile-icon-btn");
            if (host) {
                host.classList.toggle("has-unread", hasUnread);
            }
        });
    }

    function init() {
        sidebar = document.getElementById("vs-sidebar");
        if (!sidebar) return;

        tooltipEl = document.getElementById("vs-tooltip");
        flyoutEl = document.getElementById("vs-flyout");
        notifEl = document.getElementById("vs-notif-popover");

        // Sync initial button labels & state
        setCollapsed(root.getAttribute("data-vs-collapsed") === "1", false);
        setSide(getSide(), false);
        expandActiveGroups();

        // Override global mobile drawer toggle for Tutor sidebar shell
        window.toggleMobileMenu = toggleDrawer;

        document.addEventListener("click", function (evt) {
            var t = evt.target;
            if (!t || !t.closest) return;

            if (t.closest("[data-vs-collapse-toggle]")) {
                setCollapsed(!isCollapsed(), true);
                return;
            }
            if (t.closest("[data-vs-side-toggle]")) {
                setSide(getSide() === "right" ? "left" : "right", true);
                return;
            }
            if (t.closest("#vs-mobile-close") || t.closest("#vs-backdrop")) {
                toggleDrawer(true);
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
                if (isCollapsed()) {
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

        // Keyboard shortcuts: Escape closes popovers/drawer, Alt+B toggles collapse
        document.addEventListener("keydown", function (evt) {
            if (evt.key === "Escape") {
                if (flyoutEl && flyoutEl.classList.contains("is-open")) {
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
                setCollapsed(!isCollapsed(), true);
            }
        });

        // Close mobile drawer when resizing up to desktop
        desktopMQ.addEventListener("change", function (e) {
            if (e.matches && root.classList.contains("vs-drawer-open")) {
                toggleDrawer(true);
            }
            closeFlyout();
            closeNotif();
            hideTooltip();
        });

        // Keep HTMX unread badges synced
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
