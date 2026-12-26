/* Valhalla Tutor — Academic Command Desk Controller (CSP-safe, RTL/LTR aware) */
(function () {
    "use strict";

    var PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹";
    var GRADE_ORDER = { "10": 1, "11": 2, "12": 3, "konkur": 4, "Konkur": 4 };

    function isRtl() {
        return document.documentElement.dir === "rtl";
    }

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

    function localizeDigits(val) {
        var s = String(val);
        if (!isRtl()) return s;
        return s.replace(/[0-9]/g, function (d) {
            return PERSIAN_DIGITS[Number(d)];
        });
    }

    function cssVar(name, fallback) {
        var val = getComputedStyle(document.documentElement).getPropertyValue(name);
        return (val && val.trim()) ? val.trim() : fallback;
    }

    /* ----------------------------------------------------------------------
       1. Two-Mode Workspace Switcher (Overview <-> Students) + Sliding Indicator
       ---------------------------------------------------------------------- */
    var workspace = null;
    var tabsEl = null;
    var tabButtons = [];
    var tabPanels = {};
    var activeView = "students";
    var chartInstance = null;
    var glideTimer = null;

    function getTabIndex(view) {
        for (var i = 0; i < tabButtons.length; i++) {
            if (tabButtons[i].getAttribute("data-vd-tab") === view) {
                return i;
            }
        }
        return -1;
    }

    function setActiveView(view, opts) {
        var options = opts || {};
        if (!tabPanels[view]) {
            view = tabPanels.overview ? "overview" : "students";
        }
        var prevView = activeView;
        var prevIdx = getTabIndex(prevView);
        var nextIdx = getTabIndex(view);
        var shouldAnimate = options.animate === true && prevIdx !== -1 && prevIdx !== nextIdx && !prefersReducedMotion();
        var enterClass = "";
        if (shouldAnimate) {
            var enterFromRight = isRtl() ? (nextIdx < prevIdx) : (nextIdx > prevIdx);
            enterClass = enterFromRight ? "is-enter-from-right" : "is-enter-from-left";
        }

        activeView = view;

        if (tabsEl) {
            if (shouldAnimate) {
                tabsEl.classList.remove("is-gliding");
                void tabsEl.offsetWidth;
                tabsEl.classList.add("is-gliding");
                if (glideTimer) window.clearTimeout(glideTimer);
                glideTimer = window.setTimeout(function () {
                    glideTimer = null;
                    if (tabsEl) tabsEl.classList.remove("is-gliding");
                }, 150);
            }
            tabsEl.setAttribute("data-active-tab", view);
        }

        tabButtons.forEach(function (btn) {
            var isMatch = btn.getAttribute("data-vd-tab") === view;
            btn.setAttribute("aria-selected", isMatch ? "true" : "false");
            btn.setAttribute("tabindex", isMatch ? "0" : "-1");
        });

        Object.keys(tabPanels).forEach(function (key) {
            var panel = tabPanels[key];
            if (!panel) return;
            var show = key === view;
            panel.classList.remove("is-enter-from-right", "is-enter-from-left");
            panel.classList.toggle("is-active", show);
            panel.hidden = !show;
            if (show && enterClass) {
                void panel.offsetWidth;
                panel.classList.add(enterClass);
            }
        });

        if (options.syncUrl !== false && window.history && typeof window.history.replaceState === "function") {
            try {
                var url = new URL(window.location.href);
                url.searchParams.set("view", view);
                window.history.replaceState(null, "", url.toString());
            } catch (_) {}
        }

        if (view === "overview" && chartInstance) {
            window.requestAnimationFrame(function () {
                try { chartInstance.resize(); } catch (_) {}
            });
        }

        if (options.focusSearch && view === "students") {
            var input = document.getElementById("vd-student-search");
            if (input) {
                window.requestAnimationFrame(function () { input.focus(); });
            }
        }
    }

    function initTabs() {
        workspace = document.querySelector(".vd-workspace");
        if (!workspace) return;

        tabsEl = workspace.querySelector(".vd-tabs");
        tabButtons = Array.prototype.slice.call(workspace.querySelectorAll("[data-vd-tab]"));
        var ovPanel = document.getElementById("vd-panel-overview");
        var stPanel = document.getElementById("vd-panel-students");
        if (ovPanel) tabPanels.overview = ovPanel;
        if (stPanel) tabPanels.students = stPanel;

        var defaultView = workspace.getAttribute("data-default-view") || "students";
        try {
            var params = new URLSearchParams(window.location.search);
            var qView = params.get("view");
            if (qView === "overview" || qView === "students") {
                defaultView = qView;
            }
        } catch (_) {}

        tabButtons.forEach(function (btn, idx) {
            btn.addEventListener("click", function () {
                setActiveView(btn.getAttribute("data-vd-tab"), { syncUrl: true, animate: true });
            });
            btn.addEventListener("keydown", function (evt) {
                var nextIdx = -1;
                var rtl = isRtl();
                if (evt.key === "ArrowRight") {
                    nextIdx = rtl ? idx - 1 : idx + 1;
                } else if (evt.key === "ArrowLeft") {
                    nextIdx = rtl ? idx + 1 : idx - 1;
                } else if (evt.key === "Home") {
                    nextIdx = 0;
                } else if (evt.key === "End") {
                    nextIdx = tabButtons.length - 1;
                }
                if (nextIdx < 0) return;
                evt.preventDefault();
                if (nextIdx >= tabButtons.length) nextIdx = 0;
                if (nextIdx < 0) nextIdx = tabButtons.length - 1;
                var target = tabButtons[nextIdx];
                setActiveView(target.getAttribute("data-vd-tab"), { syncUrl: true, animate: true });
                target.focus();
            });
        });

        setActiveView(defaultView, { syncUrl: false, animate: false });

        if (tabsEl) {
            window.requestAnimationFrame(function () {
                window.requestAnimationFrame(function () {
                    if (tabsEl) tabsEl.classList.add("is-ready");
                });
            });
        }
    }

    /* ----------------------------------------------------------------------
       2. Contextual Popover Menus (Header Shortcuts & Row Actions)
       ---------------------------------------------------------------------- */
    function closeAllMenus(exceptPanel) {
        document.querySelectorAll("[data-vd-menu-panel].is-open").forEach(function (panel) {
            if (panel === exceptPanel) return;
            panel.classList.remove("is-open", "is-up");
            var wrap = panel.closest("[data-vd-menu-wrap]");
            if (wrap) {
                var trigger = wrap.querySelector("[data-vd-menu-trigger]");
                if (trigger) trigger.setAttribute("aria-expanded", "false");
            }
            var row = panel.closest("tr");
            if (row) row.classList.remove("has-open-menu");
        });
    }

    function initMenus() {
        document.addEventListener("click", function (evt) {
            var trigger = evt.target && evt.target.closest ? evt.target.closest("[data-vd-menu-trigger]") : null;
            if (trigger) {
                evt.preventDefault();
                evt.stopPropagation();
                var wrap = trigger.closest("[data-vd-menu-wrap]");
                var panel = wrap ? wrap.querySelector("[data-vd-menu-panel]") : null;
                if (!panel) return;
                var willOpen = !panel.classList.contains("is-open");
                closeAllMenus(panel);
                if (willOpen) {
                    var rect = trigger.getBoundingClientRect();
                    var flipUp = (window.innerHeight - rect.bottom) < 220 && rect.top > 220;
                    panel.classList.toggle("is-up", flipUp);
                    panel.classList.add("is-open");
                    trigger.setAttribute("aria-expanded", "true");
                    var row = panel.closest("tr");
                    if (row) row.classList.add("has-open-menu");
                } else {
                    panel.classList.remove("is-open", "is-up");
                    trigger.setAttribute("aria-expanded", "false");
                    var closeRow = panel.closest("tr");
                    if (closeRow) closeRow.classList.remove("has-open-menu");
                }
                return;
            }
            if (!evt.target || !evt.target.closest || !evt.target.closest("[data-vd-menu-panel]")) {
                closeAllMenus(null);
            }
        });

        document.addEventListener("keydown", function (evt) {
            if (evt.key !== "Escape") return;
            var openPanel = document.querySelector("[data-vd-menu-panel].is-open");
            if (!openPanel) return;
            var wrap = openPanel.closest("[data-vd-menu-wrap]");
            var trigger = wrap ? wrap.querySelector("[data-vd-menu-trigger]") : null;
            closeAllMenus(null);
            if (trigger) trigger.focus();
        });
    }

    /* ----------------------------------------------------------------------
       3. Directory Filtering, Facet Drilldown & Sorting
       ---------------------------------------------------------------------- */
    var directoryState = {
        status: "all",
        facetType: "",
        facetValue: "",
        facetLabel: ""
    };

    var syncRosterFn = null;
    var applyStatusFn = null;

    function applyFacet(type, value, label) {
        directoryState.facetType = type || "";
        directoryState.facetValue = value || "";
        directoryState.facetLabel = label || "";
        var chipHost = document.getElementById("vd-active-facet-chip");
        if (chipHost) {
            if (directoryState.facetType && directoryState.facetValue) {
                var chip = document.createElement("span");
                chip.className = "vd-facet-chip";
                var text = document.createElement("span");
                text.textContent = directoryState.facetLabel || directoryState.facetValue;
                var rm = document.createElement("button");
                rm.type = "button";
                rm.setAttribute("aria-label", isRtl() ? "حذف فیلتر" : "Clear filter");
                rm.textContent = "×";
                rm.addEventListener("click", function () {
                    applyFacet("", "", "");
                });
                chip.appendChild(text);
                chip.appendChild(rm);
                chipHost.replaceChildren(chip);
                chipHost.hidden = false;
            } else {
                chipHost.replaceChildren();
                chipHost.hidden = true;
            }
        }
        if (syncRosterFn) syncRosterFn();
    }

    function initDirectory() {
        var tbody = document.getElementById("tutor-students-tbody");
        if (!tbody) return;

        var rows = Array.prototype.slice.call(tbody.querySelectorAll("tr[data-student-item]"));
        if (!rows.length) return;

        var bar = document.querySelector("[data-student-filter-bar]");
        var searchInput = document.getElementById("vd-student-search") || (bar ? bar.querySelector("[data-student-search]") : null);
        var clearBtn = document.getElementById("vd-search-clear");
        var countEl = bar ? bar.querySelector("[data-student-count]") : null;
        var emptyEl = document.getElementById("vd-roster-empty-filter");
        var resetBtn = document.getElementById("vd-roster-reset-filters");
        var sortSelect = document.getElementById("vd-roster-sort");
        var statusBtns = Array.prototype.slice.call(document.querySelectorAll("[data-vd-status-filter]"));

        function setStatus(nextStatus) {
            directoryState.status = nextStatus || "all";
            statusBtns.forEach(function (b) {
                b.setAttribute("aria-pressed", b.getAttribute("data-vd-status-filter") === directoryState.status ? "true" : "false");
            });
            syncVisibility();
        }
        applyStatusFn = setStatus;

        function syncVisibility() {
            var visible = 0;
            rows.forEach(function (row) {
                var isOnline = row.getAttribute("data-student-online") === "1";
                var isActive = row.getAttribute("data-student-status") === "active";
                var statusMatch =
                    directoryState.status === "all" ||
                    (directoryState.status === "online" && isOnline) ||
                    (directoryState.status === "active" && isActive) ||
                    (directoryState.status === "inactive" && !isActive);

                var facetMatch = true;
                if (directoryState.facetType === "grade") {
                    var rg = row.getAttribute("data-student-grade") || "none";
                    facetMatch = rg === directoryState.facetValue;
                } else if (directoryState.facetType === "track") {
                    var rt = row.getAttribute("data-student-track") || "none";
                    facetMatch = rt === directoryState.facetValue;
                }

                row.classList.toggle("vd-status-hidden", !statusMatch);
                row.classList.toggle("vd-facet-hidden", !facetMatch);

                if (statusMatch && facetMatch && !row.classList.contains("hidden")) {
                    visible += 1;
                }
            });

            if (countEl) {
                countEl.textContent = localizeDigits(visible) + " / " + localizeDigits(rows.length);
            }
            if (emptyEl) {
                emptyEl.classList.toggle("is-visible", visible === 0);
            }
            if (clearBtn && searchInput) {
                clearBtn.hidden = searchInput.value.length === 0;
            }
        }
        syncRosterFn = syncVisibility;

        function sortRows(mode) {
            var locale = isRtl() ? "fa" : "en";
            rows.sort(function (a, b) {
                var nameA = a.getAttribute("data-student-name") || "";
                var nameB = b.getAttribute("data-student-name") || "";
                if (mode === "online") {
                    var oa = a.getAttribute("data-student-online") === "1" ? 0 : 1;
                    var ob = b.getAttribute("data-student-online") === "1" ? 0 : 1;
                    if (oa !== ob) return oa - ob;
                    return nameA.localeCompare(nameB, locale);
                }
                if (mode === "grade") {
                    var ga = GRADE_ORDER[a.getAttribute("data-student-grade") || ""] || 9;
                    var gb = GRADE_ORDER[b.getAttribute("data-student-grade") || ""] || 9;
                    if (ga !== gb) return ga - gb;
                    return nameA.localeCompare(nameB, locale);
                }
                return nameA.localeCompare(nameB, locale);
            });
            var frag = document.createDocumentFragment();
            rows.forEach(function (r) { frag.appendChild(r); });
            tbody.appendChild(frag);
        }

        statusBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                setStatus(btn.getAttribute("data-vd-status-filter") || "all");
            });
        });

        if (searchInput) {
            searchInput.addEventListener("input", function () {
                window.requestAnimationFrame(syncVisibility);
            });
        }

        if (clearBtn && searchInput) {
            clearBtn.addEventListener("click", function () {
                searchInput.value = "";
                searchInput.dispatchEvent(new Event("input", { bubbles: true }));
                searchInput.focus();
            });
        }

        if (sortSelect) {
            sortSelect.addEventListener("change", function () {
                sortRows(sortSelect.value);
            });
        }

        document.addEventListener("click", function (evt) {
            if (evt.target && evt.target.closest && evt.target.closest("[data-vt-student-menu-panel]")) {
                window.requestAnimationFrame(syncVisibility);
            }
        });

        if (resetBtn) {
            resetBtn.addEventListener("click", function () {
                applyFacet("", "", "");
                setStatus("all");
                if (searchInput) {
                    searchInput.value = "";
                    searchInput.dispatchEvent(new Event("input", { bubbles: true }));
                }
                var clearMenuBtn = document.querySelector("[data-vt-student-menu-panel] button.text-rose-600");
                if (clearMenuBtn) clearMenuBtn.click();
                window.requestAnimationFrame(syncVisibility);
            });
        }

        // Cross-view jump triggers (e.g., clicking Online readiness stat in Overview)
        document.querySelectorAll("[data-vd-jump-students]").forEach(function (el) {
            el.addEventListener("click", function () {
                var status = el.getAttribute("data-vd-jump-status") || "all";
                applyFacet("", "", "");
                setStatus(status);
                setActiveView("students", { syncUrl: true, animate: true });
            });
        });

        window.requestAnimationFrame(syncVisibility);
    }

    /* ----------------------------------------------------------------------
       4. Interactive Cohort Distribution Chart (Chart.js + Drilldown)
       ---------------------------------------------------------------------- */
    var activeChartMode = "grade";
    var cohortPayload = null;

    function parseCohortData() {
        var el = document.getElementById("vd-cohort-data");
        if (!el) return null;
        try {
            return JSON.parse(el.textContent || "{}");
        } catch (_) {
            return null;
        }
    }

    function renderCohortChart(mode) {
        var canvas = document.getElementById("vd-cohort-chart");
        var fallback = document.getElementById("vd-chart-fallback");
        if (!canvas || !window.Chart || !cohortPayload) return;

        var items = mode === "track" ? cohortPayload.tracks : cohortPayload.grades;
        if (!Array.isArray(items) || !items.length) {
            if (chartInstance) {
                chartInstance.destroy();
                chartInstance = null;
            }
            if (fallback) fallback.classList.remove("is-hidden");
            canvas.style.display = "none";
            return;
        }

        canvas.style.display = "block";
        if (fallback) fallback.classList.add("is-hidden");

        var total = Number(cohortPayload.total) || 0;
        var maxVal = items.reduce(function (m, it) {
            return it.count > m ? it.count : m;
        }, 0);

        var accent = cssVar("--chart-1", cssVar("--vd-accent", "#1e40af"));
        var restBar = cssVar("--vd-bar-rest", "rgba(63,70,84,0.18)");
        var primaryInk = cssVar("--vd-ink", "#131822");
        var mutedInk = cssVar("--vd-ink-muted", "#5d6473");
        var borderClr = cssVar("--vd-border", "rgba(19,24,34,0.09)");
        var tooltipBg = cssVar("--vd-tooltip-bg", "#131822");
        var tooltipInk = cssVar("--vd-tooltip-ink", "#f5f3ee");
        var rtl = isRtl();
        var fontFamily = rtl
            ? cssVar("--vd-font-fa", "Vazirmatn, sans-serif")
            : cssVar("--vd-font-en", "Geist, sans-serif");

        if (chartInstance) {
            chartInstance.destroy();
            chartInstance = null;
        }

        chartInstance = new window.Chart(canvas.getContext("2d"), {
            type: "bar",
            data: {
                labels: items.map(function (it) { return it.label; }),
                datasets: [{
                    data: items.map(function (it) { return it.count; }),
                    backgroundColor: items.map(function (it) {
                        return it.count === maxVal && maxVal > 0 ? accent : restBar;
                    }),
                    hoverBackgroundColor: accent,
                    borderRadius: 6,
                    borderSkipped: false,
                    barThickness: items.length > 5 ? 16 : 22,
                    maxBarThickness: 26
                }]
            },
            options: {
                indexAxis: "y",
                responsive: true,
                maintainAspectRatio: false,
                animation: prefersReducedMotion() ? false : {
                    duration: 280,
                    easing: "easeOutQuart"
                },
                onClick: function (_evt, elements) {
                    if (!elements || !elements.length) return;
                    var picked = items[elements[0].index];
                    if (!picked) return;
                    if (applyStatusFn) applyStatusFn("all");
                    applyFacet(mode, picked.key || picked.label, picked.label);
                    setActiveView("students", { syncUrl: true, animate: true });
                },
                onHover: function (evt, elements) {
                    if (evt && evt.native && evt.native.target) {
                        evt.native.target.style.cursor = (elements && elements.length) ? "pointer" : "default";
                    }
                },
                layout: {
                    padding: { top: 4, bottom: 2, left: 4, right: 8 }
                },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        rtl: rtl,
                        backgroundColor: tooltipBg,
                        titleColor: tooltipInk,
                        bodyColor: tooltipInk,
                        padding: 10,
                        cornerRadius: 8,
                        displayColors: false,
                        titleFont: { family: fontFamily, size: 12, weight: "600" },
                        bodyFont: { family: fontFamily, size: 12, weight: "500" },
                        callbacks: {
                            label: function (ctx) {
                                var count = ctx.parsed.x;
                                var pct = total > 0 ? Math.round((count * 100) / total) : 0;
                                if (rtl) {
                                    return localizeDigits(count) + " دانش‌آموز (" + localizeDigits(pct) + "٪)";
                                }
                                return count + " students (" + pct + "%)";
                            }
                        }
                    }
                },
                scales: {
                    x: {
                        beginAtZero: true,
                        grid: { color: borderClr, drawTicks: false },
                        border: { display: false },
                        ticks: {
                            precision: 0,
                            color: mutedInk,
                            font: { family: fontFamily, size: 11, weight: "500" },
                            callback: function (v) { return localizeDigits(v); }
                        }
                    },
                    y: {
                        position: rtl ? "right" : "left",
                        grid: { display: false },
                        border: { display: false },
                        ticks: {
                            color: primaryInk,
                            padding: 8,
                            font: { family: fontFamily, size: 12, weight: "500" }
                        }
                    }
                }
            }
        });
    }

    function initCohort() {
        cohortPayload = parseCohortData();
        if (!cohortPayload) return;

        var modeBtns = Array.prototype.slice.call(document.querySelectorAll("[data-vd-chart-mode]"));
        modeBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                activeChartMode = btn.getAttribute("data-vd-chart-mode") || "grade";
                modeBtns.forEach(function (b) {
                    b.setAttribute("aria-pressed", b === btn ? "true" : "false");
                });
                renderCohortChart(activeChartMode);
            });
        });

        renderCohortChart(activeChartMode);

        var observer = new MutationObserver(function (mutations) {
            for (var i = 0; i < mutations.length; i++) {
                if (mutations[i].attributeName === "data-theme") {
                    renderCohortChart(activeChartMode);
                    break;
                }
            }
        });
        observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
        window.addEventListener("vt:theme-mode-changed", function () {
            renderCohortChart(activeChartMode);
        });
    }

    function boot() {
        initMenus();
        initDirectory();
        initCohort();
        initTabs();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }
})();
