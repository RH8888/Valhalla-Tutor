/**
 * Global Spotlight/Raycast-inspired Command Palette (Alt+K / /).
 * Supports Persian/English fuzzy search, > command-only prefix, multi-step student pickers,
 * favorites, recent items, contextual suggestions, and keyboard navigation.
 */
(function () {
    "use strict";

    var modalBackdrop = null;
    var inputEl = null;
    var resultsEl = null;
    var chipEl = null;
    var commandsBtn, backBtn, opener;
    var touchLayout = window.matchMedia("(max-width: 1023px), (pointer: coarse)");
    var requestId = 0;
    var csrfToken = "";
    var previewToken = "";
    var activeIndex = -1;
    var flatItems = [];
    var stepMode = null; // null or { action, title, query }
    var debounceTimer = null;

    function getMeta() {
        csrfToken = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
        if (!csrfToken) {
            var hiddenCsrf = document.querySelector('input[name="csrf_token"]');
            if (hiddenCsrf) csrfToken = hiddenCsrf.value || "";
        }
        previewToken = document.body ? (document.body.getAttribute("data-preview-token") || "") : "";
    }

    function fitViewport() {
        var viewport = window.visualViewport;
        if (!viewport) return;
        modalBackdrop.style.setProperty("--cp-height", viewport.height + "px");
        modalBackdrop.style.setProperty("--cp-top", viewport.offsetTop + "px");
    }

    function showStep(step, query, focusInput) {
        stepMode = step;
        chipEl.textContent = step ? step.title : "";
        chipEl.classList.toggle("hidden", !step);
        backBtn.classList.toggle("hidden", !step);
        commandsBtn.classList.toggle("hidden", !!step);
        inputEl.placeholder = step ? inputEl.dataset.studentPlaceholder : inputEl.getAttribute("aria-label");
        inputEl.value = query;
        // Leave the on-screen keyboard closed until the user taps search.
        (focusInput || !touchLayout.matches ? inputEl : modalBackdrop).focus({ preventScroll: true });
        loadResults();
    }

    function openPalette(focusInput) {
        if (!modalBackdrop) return;
        getMeta();
        opener = document.activeElement;
        commandsBtn.setAttribute("aria-pressed", "false");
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
        requestId++;
        if (window.visualViewport) {
            window.visualViewport.removeEventListener("resize", fitViewport);
            window.visualViewport.removeEventListener("scroll", fitViewport);
        }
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
                    renderGroups([{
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
                    }]);
                })
                .catch(showError);
            return;
        }

        if (commandsBtn.getAttribute("aria-pressed") === "true" && !q.trim().startsWith(">")) q = ">" + q;
        fetch(
            "/api/command-palette/search?q=" + encodeURIComponent(q) + "&context_path=" + encodeURIComponent(window.location.pathname),
            { headers: buildHeaders(false) }
        )
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data) return showError();
                if (id === requestId) renderGroups(data.groups || []);
            })
            .catch(showError);
    }

    function renderGroups(groups) {
        if (!resultsEl) return;
        resultsEl.replaceChildren();
        resultsEl.scrollTop = 0;

        var nonEmpty = groups.filter(function (g) { return g.items && g.items.length; });
        if (!nonEmpty.length) {
            showMessage(resultsEl.dataset.emptyLabel);
            return;
        }

        nonEmpty.forEach(function (grp) {
            var gt = document.createElement("div");
            gt.className = "cp-group-title";
            gt.textContent = grp.label;
            resultsEl.appendChild(gt);

            grp.items.forEach(function (it) {
                var idx = flatItems.length;
                flatItems.push(it);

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

                row.addEventListener("pointerenter", function (ev) {
                    if (ev.pointerType === "mouse") setActive(idx);
                });
                row.addEventListener("click", function () { executeItem(it); });
                resultsEl.appendChild(row);
            });
        });

        if (flatItems.length && (!touchLayout.matches || document.activeElement === inputEl)) setActive(0);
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

    document.addEventListener("DOMContentLoaded", function () {
        modalBackdrop = document.getElementById("cp-backdrop");
        if (!modalBackdrop) return;
        inputEl = document.getElementById("cp-input");
        resultsEl = document.getElementById("cp-results");
        chipEl = document.getElementById("cp-step-chip");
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
            commandsBtn.setAttribute("aria-pressed", String(!pressed));
            loadResults();
        });

        document.querySelectorAll("[data-cp-open]").forEach(function (btn) {
            btn.addEventListener("click", function () { openPalette(); });
        });

        modalBackdrop.addEventListener("click", function (ev) {
            if (ev.target === modalBackdrop) closePalette();
        });

        if (inputEl) {
            inputEl.addEventListener("input", function () {
                requestId++;
                activeIndex = -1;
                if (debounceTimer) clearTimeout(debounceTimer);
                debounceTimer = setTimeout(loadResults, 120);
            });
            inputEl.addEventListener("keydown", function (ev) {
                if (ev.key === "ArrowDown") {
                    ev.preventDefault();
                    if (flatItems.length) setActive((activeIndex + 1) % flatItems.length);
                } else if (ev.key === "ArrowUp") {
                    ev.preventDefault();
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
