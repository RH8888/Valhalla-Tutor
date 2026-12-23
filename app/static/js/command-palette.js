/**
 * Global Spotlight/Raycast-inspired Command Palette (Alt+K / /).
 * Desktop: centered keyboard-first modal with hover & shortcut hints.
 * Mobile/Touch: native bottom sheet with swipe-to-dismiss, filter tabs,
 * one-tap quick-action tiles, grouped cards, and soft-keyboard awareness.
 */
(function () {
    "use strict";

    var modalBackdrop = null;
    var modalEl = null;
    var dragZoneEl = null;
    var inputRowEl = null;
    var inputEl = null;
    var resultsEl = null;
    var chipEl = null;
    var sheetTitleEl = null;
    var defaultSheetTitle = "";
    var filterStripEl = null;
    var commandsBtn, backBtn, opener;
    var touchLayout = window.matchMedia("(max-width: 1023px), (pointer: coarse)");
    var requestId = 0;
    var csrfToken = "";
    var previewToken = "";
    var activeIndex = -1;
    var activeFilter = "all"; // all | commands | favorites | recent | navigation
    var flatItems = [];
    var lastGroups = [];
    var stepMode = null; // null or { action, title, query }
    var debounceTimer = null;
    var dismissTimer = null;

    function getMeta() {
        csrfToken = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
        if (!csrfToken) {
            var hiddenCsrf = document.querySelector('input[name="csrf_token"]');
            if (hiddenCsrf) csrfToken = hiddenCsrf.value || "";
        }
        previewToken = document.body ? (document.body.getAttribute("data-preview-token") || "") : "";
    }

    function syncClearState() {
        if (!inputRowEl || !inputEl) return;
        inputRowEl.classList.toggle("has-value", inputEl.value.length > 0);
    }

    function setFilter(nextFilter, reload) {
        activeFilter = nextFilter || "all";
        if (commandsBtn) {
            commandsBtn.setAttribute("aria-pressed", String(activeFilter === "commands"));
        }
        if (filterStripEl) {
            filterStripEl.querySelectorAll("[data-cp-filter]").forEach(function (pill) {
                var selected = pill.getAttribute("data-cp-filter") === activeFilter;
                pill.classList.toggle("is-selected", selected);
                pill.setAttribute("aria-selected", String(selected));
            });
        }
        if (reload) {
            if (activeFilter === "commands" || lastGroups.length === 0 || inputEl.value.trim()) {
                loadResults();
            } else {
                renderGroups(lastGroups);
            }
        }
    }

    function fitViewport() {
        var viewport = window.visualViewport;
        if (!viewport || !modalBackdrop) return;
        modalBackdrop.style.setProperty("--cp-height", viewport.height + "px");
        modalBackdrop.style.setProperty("--cp-top", viewport.offsetTop + "px");
        var kbOpen = (window.innerHeight - viewport.height) > 140;
        modalBackdrop.classList.toggle("cp-keyboard-open", kbOpen);
    }

    function resetModalTransform() {
        if (!modalEl) return;
        modalEl.classList.remove("is-dragging", "is-settling");
        modalEl.style.transform = "";
        modalBackdrop.style.background = "";
    }

    function showStep(step, query, focusInput) {
        stepMode = step;
        chipEl.textContent = step ? step.title : "";
        chipEl.classList.toggle("hidden", !step);
        backBtn.classList.toggle("hidden", !step);
        commandsBtn.classList.toggle("hidden", !!step);
        if (filterStripEl) filterStripEl.classList.toggle("hidden", !!step);
        if (sheetTitleEl) {
            sheetTitleEl.textContent = step ? (step.title || resultsEl.dataset.stepHint || defaultSheetTitle) : defaultSheetTitle;
        }
        inputEl.placeholder = step ? inputEl.dataset.studentPlaceholder : inputEl.getAttribute("aria-label");
        inputEl.value = query;
        syncClearState();
        if (resultsEl) resultsEl.classList.remove("cp-keyboard-nav");
        // Leave the on-screen keyboard closed until the user taps search on touch devices.
        (focusInput || !touchLayout.matches ? inputEl : modalBackdrop).focus({ preventScroll: true });
        loadResults();
    }

    function openPalette(focusInput) {
        if (!modalBackdrop) return;
        getMeta();
        opener = document.activeElement;
        resetModalTransform();
        setFilter("all", false);
        modalBackdrop.classList.remove("hidden");
        if (window.visualViewport) {
            fitViewport();
            window.visualViewport.addEventListener("resize", fitViewport);
            window.visualViewport.addEventListener("scroll", fitViewport);
        }
        showStep(null, "", focusInput);
    }

    function closePalette() {
        if (!modalBackdrop) return;
        clearTimeout(debounceTimer);
        clearTimeout(dismissTimer);
        dismissTimer = null;
        requestId++;
        if (window.visualViewport) {
            window.visualViewport.removeEventListener("resize", fitViewport);
            window.visualViewport.removeEventListener("scroll", fitViewport);
        }
        modalBackdrop.classList.remove("cp-keyboard-open");
        resetModalTransform();
        if (modalBackdrop.contains(document.activeElement)) document.activeElement.blur();
        modalBackdrop.classList.add("hidden");
        if (opener) opener.focus({ preventScroll: true });
    }

    function buildHeaders(jsonBody) {
        var h = { "Accept": "application/json" };
        if (csrfToken) h["X-CSRF-Token"] = csrfToken;
        if (previewToken) h["X-Student-Preview-Token"] = previewToken;
        if (jsonBody) h["Content-Type"] = "application/json";
        return h;
    }

    function showMessage(label) {
        var message = document.createElement("div");
        message.className = "cp-empty";
        message.textContent = label;
        resultsEl.replaceChildren(message);
    }

    function makeChevronEl() {
        var wrap = document.createElement("span");
        wrap.className = "cp-item-chevron";
        wrap.setAttribute("aria-hidden", "true");
        var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("width", "16");
        svg.setAttribute("height", "16");
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("fill", "none");
        svg.setAttribute("stroke", "currentColor");
        svg.setAttribute("stroke-width", "2.2");
        svg.setAttribute("stroke-linecap", "round");
        svg.setAttribute("stroke-linejoin", "round");
        var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
        path.setAttribute("d", "M9 6l6 6-6 6");
        svg.appendChild(path);
        wrap.appendChild(svg);
        return wrap;
    }

    function loadResults() {
        if (!resultsEl) return;
        clearTimeout(debounceTimer);
        var id = ++requestId;
        var q = inputEl.value;
        showMessage(resultsEl.dataset.loadingLabel);
        flatItems = [];
        activeIndex = -1;
        function showError() {
            if (id === requestId) showMessage(resultsEl.dataset.errorLabel);
        }
        if (stepMode) {
            fetch(
                "/api/command-palette/step-students?action=" + encodeURIComponent(stepMode.action) + "&q=" + encodeURIComponent(q),
                { headers: buildHeaders(false) }
            )
                .then(function (r) { return r.ok ? r.json() : null; })
                .then(function (data) {
                    if (id !== requestId) return;
                    if (!data) return showError();
                    var stu = data.students || [];
                    lastGroups = [{
                        id: "step_students",
                        label: stepMode.title,
                        items: stu.map(function (s) {
                            return {
                                key: "step:" + stepMode.action + ":" + s.id,
                                type: s.method === "POST" ? "post_preview" : "link",
                                student_id: s.id,
                                title: s.title,
                                subtitle: s.subtitle,
                                url: s.url,
                                icon: s.icon || "🎓"
                            };
                        })
                    }];
                    renderGroups(lastGroups);
                })
                .catch(showError);
            return;
        }

        if ((activeFilter === "commands" || commandsBtn.getAttribute("aria-pressed") === "true") && !q.trim().startsWith(">")) {
            q = ">" + q;
        }
        fetch(
            "/api/command-palette/search?q=" + encodeURIComponent(q) + "&context_path=" + encodeURIComponent(window.location.pathname),
            { headers: buildHeaders(false) }
        )
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data) return showError();
                if (id === requestId) {
                    lastGroups = data.groups || [];
                    renderGroups(lastGroups);
                }
            })
            .catch(showError);
    }

    function createRowEl(it, idx) {
        var row = document.createElement("div");
        row.className = "cp-item";
        row.setAttribute("role", "option");
        row.setAttribute("data-cp-idx", String(idx));

        var main = document.createElement("div");
        main.className = "cp-item-main";

        var icon = document.createElement("div");
        icon.className = "cp-item-icon";
        icon.textContent = it.icon || "⚡";

        var txt = document.createElement("div");
        txt.style.minWidth = "0";
        var titleEl = document.createElement("div");
        titleEl.className = "cp-item-title";
        titleEl.textContent = it.title;
        txt.appendChild(titleEl);

        if (it.subtitle) {
            var subEl = document.createElement("div");
            subEl.className = "cp-item-sub";
            subEl.textContent = it.subtitle;
            txt.appendChild(subEl);
        }

        main.appendChild(icon);
        main.appendChild(txt);
        row.appendChild(main);

        if (it.type === "link" && !previewToken) {
            var star = document.createElement("button");
            star.type = "button";
            star.className = "cp-fav-btn" + (it.is_favorite ? " is-fav" : "");
            star.title = resultsEl.dataset.favoriteLabel;
            star.setAttribute("aria-label", star.title + " " + it.title);
            star.setAttribute("aria-pressed", String(!!it.is_favorite));
            star.textContent = it.is_favorite ? "★" : "☆";
            star.addEventListener("click", function (ev) {
                ev.stopPropagation();
                toggleFavorite(it, star);
            });
            row.appendChild(star);
        }

        row.appendChild(makeChevronEl());

        row.addEventListener("pointerenter", function (ev) {
            if (ev.pointerType === "mouse") setActive(idx);
        });
        row.addEventListener("pointerdown", function (ev) {
            if (ev.pointerType !== "mouse" && resultsEl) {
                resultsEl.classList.remove("cp-keyboard-nav");
            }
        });
        row.addEventListener("click", function () { executeItem(it); });
        return row;
    }

    function renderGroups(groups) {
        if (!resultsEl) return;
        resultsEl.replaceChildren();
        resultsEl.scrollTop = 0;
        flatItems = [];
        activeIndex = -1;

        var filtered = groups.filter(function (g) {
            if (!g.items || !g.items.length) return false;
            if (stepMode || activeFilter === "all") return true;
            return g.id === activeFilter;
        });

        if (!filtered.length) {
            showMessage(resultsEl.dataset.emptyLabel);
            return;
        }

        var isTouch = touchLayout.matches;
        var hasQuery = inputEl.value.trim().length > 0;
        var quickUsedKeys = {};

        // On touch devices with empty search & "All" tab, float up to 6 one-tap Quick Action tiles at the top.
        if (isTouch && !stepMode && !hasQuery && activeFilter === "all") {
            var quickPool = [];
            ["contextual", "favorites", "commands"].forEach(function (gid) {
                var grp = filtered.find(function (g) { return g.id === gid; });
                if (!grp) return;
                grp.items.forEach(function (it) {
                    if (quickPool.length < 6 && !quickUsedKeys[it.key]) {
                        quickUsedKeys[it.key] = true;
                        quickPool.push(it);
                    }
                });
            });
            if (quickPool.length >= 2) {
                var qTitle = document.createElement("div");
                qTitle.className = "cp-group-title";
                qTitle.textContent = resultsEl.dataset.quickLabel || "";
                resultsEl.appendChild(qTitle);

                var grid = document.createElement("div");
                grid.className = "cp-quick-grid";
                quickPool.forEach(function (it) {
                    var idx = flatItems.length;
                    flatItems.push(it);
                    var tile = document.createElement("button");
                    tile.type = "button";
                    tile.className = "cp-quick-tile";
                    tile.setAttribute("data-cp-idx", String(idx));

                    var ic = document.createElement("span");
                    ic.className = "cp-quick-tile-icon";
                    ic.textContent = it.icon || "⚡";

                    var tl = document.createElement("span");
                    tl.className = "cp-quick-tile-title";
                    tl.textContent = it.title;

                    tile.appendChild(ic);
                    tile.appendChild(tl);
                    tile.addEventListener("click", function () { executeItem(it); });
                    grid.appendChild(tile);
                });
                resultsEl.appendChild(grid);
            }
        }

        filtered.forEach(function (grp) {
            var visibleItems = (isTouch && !stepMode && !hasQuery && activeFilter === "all" && grp.id === "commands")
                ? grp.items.filter(function (it) { return !quickUsedKeys[it.key]; })
                : grp.items;
            if (!visibleItems.length) return;

            var gt = document.createElement("div");
            gt.className = "cp-group-title";
            gt.textContent = grp.label;
            resultsEl.appendChild(gt);

            var container = isTouch ? document.createElement("div") : resultsEl;
            if (isTouch) container.className = "cp-group-card";

            visibleItems.forEach(function (it) {
                var idx = flatItems.length;
                flatItems.push(it);
                container.appendChild(createRowEl(it, idx));
            });

            if (isTouch) resultsEl.appendChild(container);
        });

        // Auto-select item 0 only on desktop keyboard layout; avoid stuck selection bar on touch.
        if (flatItems.length && !isTouch) setActive(0);
    }

    function setActive(idx) {
        if (!resultsEl) return;
        activeIndex = idx;
        resultsEl.querySelectorAll(".cp-item").forEach(function (el) {
            var match = Number(el.getAttribute("data-cp-idx")) === idx;
            el.classList.toggle("is-active", match);
            if (match) el.scrollIntoView({ block: "nearest" });
        });
    }

    function trackUsage(it) {
        if (!it || previewToken || !it.url || it.type !== "link") return;
        fetch("/api/command-palette/track", {
            method: "POST",
            headers: buildHeaders(true),
            body: JSON.stringify({
                key: it.key,
                item_type: it.item_type || "link",
                title: it.title,
                subtitle: it.subtitle || "",
                url: it.url,
                icon: it.icon || "⚡"
            })
        }).catch(function () {});
    }

    function toggleFavorite(it, btn) {
        fetch("/api/command-palette/favorite", {
            method: "POST",
            headers: buildHeaders(true),
            body: JSON.stringify({
                key: it.key,
                item_type: it.item_type || "link",
                title: it.title,
                subtitle: it.subtitle || "",
                url: it.url,
                icon: it.icon || "⚡"
            })
        })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data) return;
                it.is_favorite = Boolean(data.is_favorite);
                btn.setAttribute("aria-pressed", String(it.is_favorite));
                btn.classList.toggle("is-fav", it.is_favorite);
                btn.textContent = it.is_favorite ? "★" : "☆";
            })
            .catch(function () {});
    }

    function submitPostForm(actionUrl, fields) {
        var f = document.createElement("form");
        f.method = "POST";
        f.action = actionUrl;
        f.style.display = "none";
        if (csrfToken) {
            var c = document.createElement("input");
            c.type = "hidden"; c.name = "csrf_token"; c.value = csrfToken;
            f.appendChild(c);
        }
        Object.keys(fields || {}).forEach(function (k) {
            var inp = document.createElement("input");
            inp.type = "hidden"; inp.name = k; inp.value = fields[k];
            f.appendChild(inp);
        });
        document.body.appendChild(f);
        f.submit();
    }

    function executeItem(it) {
        if (!it) return;
        if (it.type === "multi_step" && it.multi_step === "student_picker") {
            showStep({ action: it.step_action, title: it.title, query: inputEl.value }, "");
            return;
        }
        if (it.type === "post_preview" && it.student_id) {
            submitPostForm("/tutor/preview/start", {
                student_id: it.student_id,
                return_url: window.location.pathname + window.location.search,
                viewport: "desktop"
            });
            return;
        }
        if (it.type === "action") {
            if (it.action === "toggle_theme") {
                var tb = document.querySelector('[data-action="theme"]');
                if (tb) tb.click();
                closePalette();
                return;
            }
            if (it.action === "open_bug_modal") {
                closePalette();
                var bm = document.querySelector("[data-bug-report-open]");
                if (bm) bm.click();
                return;
            }
            if (it.action === "exit_preview") {
                submitPostForm("/tutor/preview/exit", { pv_token: previewToken });
                return;
            }
            if (it.action === "logout") {
                if (it.confirm_required && !window.confirm(it.title + "?")) return;
                submitPostForm("/auth/logout", {});
                return;
            }
        }
        if (it.url) {
            trackUsage(it);
            window.location.href = it.url;
        }
    }

    function bindSwipeToDismiss() {
        if (!dragZoneEl || !modalEl) return;
        var startY = 0;
        var startT = 0;
        var dragging = false;
        var lastDy = 0;

        dragZoneEl.addEventListener("pointerdown", function (ev) {
            if (!touchLayout.matches || ev.target.closest("button")) return;
            dragging = true;
            startY = ev.clientY;
            startT = Date.now();
            lastDy = 0;
            modalEl.classList.add("is-dragging");
            modalEl.classList.remove("is-settling");
            if (dragZoneEl.setPointerCapture) dragZoneEl.setPointerCapture(ev.pointerId);
        });

        dragZoneEl.addEventListener("pointermove", function (ev) {
            if (!dragging) return;
            var dy = Math.max(0, ev.clientY - startY);
            lastDy = dy;
            modalEl.style.transform = "translateY(" + dy + "px)";
            var fade = Math.max(0.12, 0.48 - dy / 700);
            modalBackdrop.style.background = "rgba(15, 23, 42, " + fade.toFixed(3) + ")";
        });

        function finishDrag() {
            if (!dragging) return;
            dragging = false;
            modalEl.classList.remove("is-dragging");
            var elapsed = Math.max(1, Date.now() - startT);
            var velocity = lastDy / elapsed;
            if (lastDy > 90 || (lastDy > 45 && velocity > 0.45)) {
                modalEl.classList.add("is-settling");
                modalEl.style.transform = "translateY(100%)";
                clearTimeout(dismissTimer);
                dismissTimer = setTimeout(closePalette, 180);
            } else {
                modalEl.classList.add("is-settling");
                modalEl.style.transform = "";
                modalBackdrop.style.background = "";
            }
        }

        dragZoneEl.addEventListener("pointerup", finishDrag);
        dragZoneEl.addEventListener("pointercancel", finishDrag);
    }

    document.addEventListener("DOMContentLoaded", function () {
        modalBackdrop = document.getElementById("cp-backdrop");
        if (!modalBackdrop) return;
        modalEl = document.getElementById("cp-modal");
        dragZoneEl = document.getElementById("cp-drag-zone");
        inputRowEl = document.getElementById("cp-input-row");
        inputEl = document.getElementById("cp-input");
        resultsEl = document.getElementById("cp-results");
        chipEl = document.getElementById("cp-step-chip");
        sheetTitleEl = document.getElementById("cp-sheet-title");
        defaultSheetTitle = sheetTitleEl ? sheetTitleEl.textContent : "";
        filterStripEl = document.getElementById("cp-filter-strip");
        commandsBtn = document.getElementById("cp-commands");
        backBtn = document.getElementById("cp-back");

        document.getElementById("cp-close").addEventListener("click", closePalette);
        document.getElementById("cp-clear").addEventListener("click", function () {
            showStep(stepMode, "", true);
        });
        backBtn.addEventListener("click", function () {
            showStep(null, stepMode.query);
        });
        commandsBtn.addEventListener("click", function () {
            var pressed = commandsBtn.getAttribute("aria-pressed") === "true";
            setFilter(pressed ? "all" : "commands", true);
        });

        if (filterStripEl) {
            filterStripEl.querySelectorAll("[data-cp-filter]").forEach(function (pill) {
                pill.addEventListener("click", function () {
                    setFilter(pill.getAttribute("data-cp-filter"), true);
                    pill.scrollIntoView({ behavior: "smooth", inline: "center", block: "nearest" });
                });
            });
        }

        bindSwipeToDismiss();

        document.querySelectorAll("[data-cp-open]").forEach(function (btn) {
            btn.addEventListener("click", function () { openPalette(); });
        });

        modalBackdrop.addEventListener("click", function (ev) {
            if (ev.target === modalBackdrop) closePalette();
        });

        if (inputEl) {
            inputEl.addEventListener("input", function () {
                syncClearState();
                // Typing while on empty-only tabs (favorites/recent) switches smoothly to All.
                if (inputEl.value.trim() && (activeFilter === "favorites" || activeFilter === "recent")) {
                    setFilter("all", false);
                }
                requestId++;
                activeIndex = -1;
                if (debounceTimer) clearTimeout(debounceTimer);
                debounceTimer = setTimeout(loadResults, 120);
            });
            inputEl.addEventListener("keydown", function (ev) {
                if (ev.key === "ArrowDown") {
                    ev.preventDefault();
                    if (resultsEl) resultsEl.classList.add("cp-keyboard-nav");
                    if (flatItems.length) setActive((activeIndex + 1) % flatItems.length);
                } else if (ev.key === "ArrowUp") {
                    ev.preventDefault();
                    if (resultsEl) resultsEl.classList.add("cp-keyboard-nav");
                    if (flatItems.length) setActive(activeIndex <= 0 ? flatItems.length - 1 : activeIndex - 1);
                } else if (ev.key === "Enter") {
                    ev.preventDefault();
                    if (activeIndex >= 0 && flatItems[activeIndex]) executeItem(flatItems[activeIndex]);
                } else if (ev.key === "Backspace" && !inputEl.value && stepMode) {
                    ev.preventDefault();
                    showStep(null, stepMode.query, true);
                } else if (ev.key === "Escape") {
                    closePalette();
                }
            });
        }

        function isEditableTarget(target) {
            if (!target || typeof target !== "object") return false;
            var el = target.nodeType === 1 ? target : target.parentElement;
            if (!el) return false;
            if (el.isContentEditable) return true;
            var tag = (el.tagName || "").toUpperCase();
            if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
            if (typeof el.closest === "function" && el.closest("input, textarea, select, [contenteditable=''], [contenteditable='true']")) {
                return true;
            }
            return false;
        }

        document.addEventListener("keydown", function (ev) {
            var isAltK = ev.altKey && !ev.ctrlKey && !ev.metaKey && ((ev.key && ev.key.toLowerCase() === "k") || ev.code === "KeyK");
            var isSlash = !ev.ctrlKey && !ev.metaKey && !ev.altKey && ev.key === "/" && !isEditableTarget(ev.target);
            if (isAltK) {
                ev.preventDefault();
                if (modalBackdrop.classList.contains("hidden")) openPalette(true);
                else closePalette();
            } else if (isSlash && modalBackdrop.classList.contains("hidden")) {
                ev.preventDefault();
                openPalette(true);
            } else if (ev.key === "Escape" && !modalBackdrop.classList.contains("hidden")) {
                closePalette();
            }
        });
    });
})();
