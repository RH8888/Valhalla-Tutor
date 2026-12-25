/* Valhalla Tutor — Tutor/Admin Dashboard Interactivity & Cohort Chart */
(function () {
    "use strict";

    var PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹";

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
       1. Cohort Composition Chart (Chart.js, progressive enhancement)
       ---------------------------------------------------------------------- */
    var chartInstance = null;
    var activeMode = "grade";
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

    function getSeries(mode) {
        if (!cohortPayload) return [];
        var list = mode === "track" ? cohortPayload.tracks : cohortPayload.grades;
        return Array.isArray(list) ? list : [];
    }

    function renderCohortChart(mode) {
        var canvas = document.getElementById("vd-cohort-chart");
        var fallback = document.getElementById("vd-chart-fallback");
        if (!canvas || !window.Chart || !cohortPayload) return;

        var items = getSeries(mode);
        if (!items.length) {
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

        var maxVal = items.reduce(function (m, it) {
            return it.count > m ? it.count : m;
        }, 0);

        var accent = cssVar("--vd-accent", "#2541b2");
        var mutedInk = cssVar("--vd-ink-muted", "#646b78");
        var primaryInk = cssVar("--vd-ink", "#16181d");
        var borderClr = cssVar("--vd-border", "rgba(22,24,29,0.09)");
        var barRest = document.documentElement.getAttribute("data-theme") === "dark"
            ? "rgba(180, 188, 203, 0.28)"
            : "rgba(70, 76, 90, 0.18)";
        var fontFamily = isRtl()
            ? cssVar("--vd-font-fa", "Vazirmatn, sans-serif")
            : cssVar("--vd-font-en", "Geist, sans-serif");

        var labels = items.map(function (it) { return it.label; });
        var values = items.map(function (it) { return it.count; });
        var bgColors = items.map(function (it) {
            return it.count === maxVal && maxVal > 0 ? accent : barRest;
        });

        var rtl = isRtl();

        if (chartInstance) {
            chartInstance.destroy();
            chartInstance = null;
        }

        chartInstance = new window.Chart(canvas.getContext("2d"), {
            type: "bar",
            data: {
                labels: labels,
                datasets: [{
                    data: values,
                    backgroundColor: bgColors,
                    borderRadius: 6,
                    borderSkipped: false,
                    barThickness: items.length > 4 ? 16 : 22,
                    maxBarThickness: 26
                }]
            },
            options: {
                indexAxis: "y",
                responsive: true,
                maintainAspectRatio: false,
                animation: prefersReducedMotion() ? false : {
                    duration: 320,
                    easing: "easeOutQuart"
                },
                layout: {
                    padding: { top: 4, bottom: 2, left: 4, right: 8 }
                },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        rtl: rtl,
                        backgroundColor: document.documentElement.getAttribute("data-theme") === "dark"
                            ? "#1a1e29"
                            : "#16181d",
                        titleColor: "#f2f4f8",
                        bodyColor: "#f2f4f8",
                        padding: 10,
                        cornerRadius: 8,
                        displayColors: false,
                        titleFont: { family: fontFamily, size: 12, weight: "600" },
                        bodyFont: { family: fontFamily, size: 12, weight: "500" },
                        callbacks: {
                            label: function (ctx) {
                                var count = ctx.parsed.x;
                                var unit = rtl ? " دانش‌آموز" : " students";
                                return localizeDigits(count) + unit;
                            }
                        }
                    }
                },
                scales: {
                    x: {
                        beginAtZero: true,
                        position: "bottom",
                        grid: {
                            color: borderClr,
                            drawTicks: false
                        },
                        border: { display: false },
                        ticks: {
                            precision: 0,
                            color: mutedInk,
                            font: { family: fontFamily, size: 11, weight: "500" },
                            callback: function (v) {
                                return localizeDigits(v);
                            }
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

    function initCohortSection() {
        cohortPayload = parseCohortData();
        if (!cohortPayload) return;

        var modeBtns = document.querySelectorAll("[data-vd-chart-mode]");
        modeBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                var nextMode = btn.getAttribute("data-vd-chart-mode") || "grade";
                activeMode = nextMode;
                modeBtns.forEach(function (b) {
                    b.setAttribute("aria-pressed", b === btn ? "true" : "false");
                });
                renderCohortChart(activeMode);
            });
        });

        renderCohortChart(activeMode);

        // Keep Chart.js synced with light/dark theme toggles
        var observer = new MutationObserver(function (mutations) {
            for (var i = 0; i < mutations.length; i++) {
                if (mutations[i].attributeName === "data-theme") {
                    renderCohortChart(activeMode);
                    break;
                }
            }
        });
        observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
        window.addEventListener("vt:theme-mode-changed", function () {
            renderCohortChart(activeMode);
        });
    }

    /* ----------------------------------------------------------------------
       2. Roster Quick Status Pills + Empty Filter State (composes with student-search.js)
       ---------------------------------------------------------------------- */
    function initRosterFilters() {
        var tbody = document.getElementById("tutor-students-tbody");
        if (!tbody) return;

        var rows = Array.prototype.slice.call(tbody.querySelectorAll("tr[data-student-item]"));
        if (!rows.length) return;

        var bar = document.querySelector("[data-student-filter-bar]");
        var countEl = bar ? bar.querySelector("[data-student-count]") : null;
        var emptyEl = document.getElementById("vd-roster-empty-filter");
        var resetBtn = document.getElementById("vd-roster-reset-filters");
        var searchInput = bar ? bar.querySelector("[data-student-search]") : null;
        var statusBtns = Array.prototype.slice.call(document.querySelectorAll("[data-vd-status-filter]"));
        var activeStatus = "all";

        function syncVisibility() {
            var visible = 0;
            rows.forEach(function (row) {
                var isOnline = row.getAttribute("data-student-online") === "1";
                var isActive = row.getAttribute("data-student-status") === "active";
                var statusMatch =
                    activeStatus === "all" ||
                    (activeStatus === "online" && isOnline) ||
                    (activeStatus === "active" && isActive) ||
                    (activeStatus === "inactive" && !isActive);

                row.classList.toggle("vd-status-hidden", !statusMatch);

                if (statusMatch && !row.classList.contains("hidden")) {
                    visible += 1;
                }
            });

            if (countEl) {
                countEl.textContent = localizeDigits(visible) + " / " + localizeDigits(rows.length);
            }
            if (emptyEl) {
                emptyEl.classList.toggle("is-visible", visible === 0);
            }
        }

        statusBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                activeStatus = btn.getAttribute("data-vd-status-filter") || "all";
                statusBtns.forEach(function (b) {
                    b.setAttribute("aria-pressed", b === btn ? "true" : "false");
                });
                syncVisibility();
            });
        });

        if (searchInput) {
            searchInput.addEventListener("input", function () {
                // Run after student-search.js listener updates .hidden
                window.requestAnimationFrame(syncVisibility);
            });
        }

        // Re-sync after student-search.js dropdown filter clicks
        document.addEventListener("click", function (evt) {
            if (evt.target && evt.target.closest && evt.target.closest("[data-vt-student-menu-panel]")) {
                window.requestAnimationFrame(syncVisibility);
            }
        });

        if (resetBtn) {
            resetBtn.addEventListener("click", function () {
                activeStatus = "all";
                statusBtns.forEach(function (b) {
                    b.setAttribute("aria-pressed", b.getAttribute("data-vd-status-filter") === "all" ? "true" : "false");
                });
                if (searchInput) {
                    searchInput.value = "";
                    searchInput.dispatchEvent(new Event("input", { bubbles: true }));
                }
                // Trigger student-search.js internal clear button if present
                var clearMenuBtn = document.querySelector("[data-vt-student-menu-panel] button.text-rose-600");
                if (clearMenuBtn) {
                    clearMenuBtn.click();
                }
                window.requestAnimationFrame(syncVisibility);
            });
        }

        // Initial count sync after student-search.js initializes
        window.requestAnimationFrame(syncVisibility);
    }

    function boot() {
        initCohortSection();
        initRosterFilters();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }
})();
