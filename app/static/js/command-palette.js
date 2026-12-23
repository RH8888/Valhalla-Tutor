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
    var csrfToken = "";
    var previewToken = "";
    var activeIndex = -1;
    var flatItems = [];
    var stepMode = null; // null or { action, title }
    var debounceTimer = null;

    function getMeta() {
        csrfToken = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";
        if (!csrfToken) {
            var hiddenCsrf = document.querySelector('input[name="csrf_token"]');
            if (hiddenCsrf) csrfToken = hiddenCsrf.value || "";
        }
        previewToken = document.body ? (document.body.getAttribute("data-preview-token") || "") : "";
    }

    function openPalette(prefill) {
        if (!modalBackdrop) return;
        getMeta();
        stepMode = null;
        if (chipEl) chipEl.classList.add("hidden");
        modalBackdrop.classList.remove("hidden");
        if (inputEl) {
            inputEl.value = typeof prefill === "string" ? prefill : "";
            inputEl.focus();
        }
        loadResults();
    }

    function closePalette() {
        if (!modalBackdrop) return;
        modalBackdrop.classList.add("hidden");
        stepMode = null;
        if (chipEl) chipEl.classList.add("hidden");
    }

    function buildHeaders(jsonBody) {
        var h = { "Accept": "application/json" };
        if (csrfToken) h["X-CSRF-Token"] = csrfToken;
        if (previewToken) h["X-Student-Preview-Token"] = previewToken;
        if (jsonBody) h["Content-Type"] = "application/json";
        return h;
    }

    function loadResults() {
        if (!resultsEl) return;
        var q = inputEl ? inputEl.value : "";
        if (stepMode) {
            fetch(
                "/api/command-palette/step-students?action=" + encodeURIComponent(stepMode.action) + "&q=" + encodeURIComponent(q),
                { headers: buildHeaders(false) }
            )
                .then(function (r) { return r.ok ? r.json() : null; })
                .then(function (data) {
                    var stu = (data && data.students) || [];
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
                .catch(function () {});
            return;
        }

        fetch(
            "/api/command-palette/search?q=" + encodeURIComponent(q) + "&context_path=" + encodeURIComponent(window.location.pathname),
            { headers: buildHeaders(false) }
        )
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                renderGroups((data && data.groups) || []);
            })
            .catch(function () {});
    }

    function renderGroups(groups) {
        if (!resultsEl) return;
        resultsEl.innerHTML = "";
        flatItems = [];
        activeIndex = -1;

        var nonEmpty = groups.filter(function (g) { return g.items && g.items.length; });
        if (!nonEmpty.length) {
            var empty = document.createElement("div");
            empty.className = "cp-empty";
            empty.textContent = resultsEl.getAttribute("data-empty-label") || "No matching results found.";
            resultsEl.appendChild(empty);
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
                    star.title = "Favorite";
                    star.textContent = it.is_favorite ? "★" : "☆";
                    star.addEventListener("click", function (ev) {
                        ev.stopPropagation();
                        toggleFavorite(it, star);
                    });
                    row.appendChild(star);
                }

                row.addEventListener("mouseenter", function () { setActive(idx); });
                row.addEventListener("click", function () { executeItem(it); });
                resultsEl.appendChild(row);
            });
        });

        if (flatItems.length > 0) setActive(0);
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
            stepMode = { action: it.step_action, title: it.title };
            if (chipEl) {
                chipEl.textContent = it.title;
                chipEl.classList.remove("hidden");
            }
            if (inputEl) {
                inputEl.value = "";
                inputEl.focus();
            }
            loadResults();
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

        document.querySelectorAll("[data-cp-open]").forEach(function (btn) {
            btn.addEventListener("click", function () { openPalette(); });
        });

        modalBackdrop.addEventListener("click", function (ev) {
            if (ev.target === modalBackdrop) closePalette();
        });

        if (inputEl) {
            inputEl.addEventListener("input", function () {
                if (debounceTimer) clearTimeout(debounceTimer);
                debounceTimer = setTimeout(loadResults, 120);
            });
            inputEl.addEventListener("keydown", function (ev) {
                if (ev.key === "ArrowDown") {
                    ev.preventDefault();
                    if (flatItems.length) setActive((activeIndex + 1) % flatItems.length);
                } else if (ev.key === "ArrowUp") {
                    ev.preventDefault();
                    if (flatItems.length) setActive((activeIndex - 1 + flatItems.length) % flatItems.length);
                } else if (ev.key === "Enter") {
                    ev.preventDefault();
                    if (activeIndex >= 0 && flatItems[activeIndex]) executeItem(flatItems[activeIndex]);
                } else if (ev.key === "Backspace" && !inputEl.value && stepMode) {
                    stepMode = null;
                    if (chipEl) chipEl.classList.add("hidden");
                    loadResults();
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
                if (modalBackdrop.classList.contains("hidden")) openPalette();
                else closePalette();
            } else if (isSlash && modalBackdrop.classList.contains("hidden")) {
                ev.preventDefault();
                openPalette();
            } else if (ev.key === "Escape" && !modalBackdrop.classList.contains("hidden")) {
                closePalette();
            }
        });
    });
})();
