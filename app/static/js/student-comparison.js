/**
 * Student Comparison Dashboard interactive controller.
 * Uses locally vendored Chart.js and html-to-image (zero external CDNs).
 */
(function () {
    "use strict";

    var MIN_SEL = 2;
    var MAX_SEL = 6;
    var charts = {};

    function isDark() {
        return document.documentElement.getAttribute("data-theme") === "dark";
    }

    function cssVar(name, fallback) {
        try {
            var val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
            return val || fallback;
        } catch (_) {
            return fallback;
        }
    }

    function gridColor() {
        return cssVar("--chart-grid", isDark() ? "rgba(148,163,184,0.18)" : "rgba(15,23,42,0.08)");
    }

    function tickColor() {
        return cssVar("--chart-text", isDark() ? "#cbd5e1" : "#475569");
    }

    function hexToRgba(hex, alpha) {
        var clean = (hex || "#4f46e5").replace("#", "");
        if (clean.length !== 6) return "rgba(79,70,229," + alpha + ")";
        var r = parseInt(clean.slice(0, 2), 16);
        var g = parseInt(clean.slice(2, 4), 16);
        var b = parseInt(clean.slice(4, 6), 16);
        return "rgba(" + r + "," + g + "," + b + "," + alpha + ")";
    }

    function destroyChart(key) {
        if (charts[key]) {
            try { charts[key].destroy(); } catch (_) {}
            delete charts[key];
        }
    }

    function readJson(id) {
        var el = document.getElementById(id);
        if (!el) return null;
        try { return JSON.parse(el.textContent || "null"); } catch (_) { return null; }
    }

    /* ---------------- Student Picker Filtering & Selection ---------------- */
    function initPicker() {
        var form = document.getElementById("sc-picker-form");
        if (!form) return;

        var listEl = document.getElementById("sc-student-list");
        var countEl = document.getElementById("sc-selected-count");
        var submitBtn = document.getElementById("sc-run-compare-btn");
        var rangeSel = document.getElementById("sc-range-select");
        var customDates = document.getElementById("sc-custom-dates");
        var searchInput = document.getElementById("sc-filter-q");
        var gradeSel = document.getElementById("sc-filter-grade");
        var trackSel = document.getElementById("sc-filter-track");
        var advisorSel = document.getElementById("sc-filter-advisor");
        var statusSel = document.getElementById("sc-filter-status");
        var hiddenGroupInput = document.getElementById("sc-save-student-ids");

        var selectedIds = new Set();
        try {
            var initIds = JSON.parse(form.getAttribute("data-selected-ids") || "[]");
            initIds.forEach(function (id) { if (id) selectedIds.add(String(id)); });
        } catch (_) {}

        function syncCount() {
            var n = selectedIds.size;
            if (countEl) countEl.textContent = String(n);
            if (submitBtn) submitBtn.disabled = n < MIN_SEL || n > MAX_SEL;
            if (hiddenGroupInput) hiddenGroupInput.value = Array.from(selectedIds).join(",");

            // Keep hidden inputs in sync for form GET submit
            form.querySelectorAll("input[data-sc-hidden-student]").forEach(function (el) {
                el.remove();
            });
            selectedIds.forEach(function (id) {
                var inp = document.createElement("input");
                inp.type = "hidden";
                inp.name = "students";
                inp.value = id;
                inp.setAttribute("data-sc-hidden-student", "1");
                form.appendChild(inp);
            });
        }

        function bindOptionClicks() {
            if (!listEl) return;
            listEl.querySelectorAll("[data-sc-student-id]").forEach(function (card) {
                card.addEventListener("change", function () {
                    var cb = card.querySelector('input[type="checkbox"]');
                    var sid = card.getAttribute("data-sc-student-id");
                    if (!cb || !sid) return;
                    if (cb.checked) {
                        if (selectedIds.size >= MAX_SEL) {
                            cb.checked = false;
                            return;
                        }
                        selectedIds.add(sid);
                        card.classList.add("is-selected");
                    } else {
                        selectedIds.delete(sid);
                        card.classList.remove("is-selected");
                    }
                    syncCount();
                });
            });
        }

        function renderFilteredStudents(rows) {
            if (!listEl) return;
            listEl.innerHTML = "";
            if (!rows.length) {
                var empty = document.createElement("p");
                empty.className = "text-xs text-slate-500 p-2";
                empty.textContent = listEl.getAttribute("data-empty-label") || "No students found.";
                listEl.appendChild(empty);
                return;
            }
            rows.forEach(function (st) {
                var label = document.createElement("label");
                var isSel = selectedIds.has(st.id);
                label.className = "sc-student-option" + (isSel ? " is-selected" : "");
                label.setAttribute("data-sc-student-id", st.id);

                var left = document.createElement("div");
                left.className = "flex items-center gap-2 min-w-0";

                var cb = document.createElement("input");
                cb.type = "checkbox";
                cb.checked = isSel;
                cb.className = "rounded border-slate-300 text-indigo-600";

                var textWrap = document.createElement("div");
                textWrap.className = "min-w-0";

                var nameEl = document.createElement("div");
                nameEl.className = "text-xs font-bold text-slate-900 truncate";
                nameEl.textContent = st.full_name;

                var metaEl = document.createElement("div");
                metaEl.className = "text-[11px] text-slate-500 truncate";
                var parts = [];
                if (st.grade) parts.push(st.grade);
                if (st.track_name) parts.push(st.track_name);
                if (!st.is_active) parts.push("inactive");
                metaEl.textContent = parts.join(" · ") || "@" + st.username;

                textWrap.appendChild(nameEl);
                textWrap.appendChild(metaEl);
                left.appendChild(cb);
                left.appendChild(textWrap);
                label.appendChild(left);
                listEl.appendChild(label);
            });
            bindOptionClicks();
        }

        var fetchTimer = null;
        function fetchStudents() {
            if (fetchTimer) clearTimeout(fetchTimer);
            fetchTimer = setTimeout(function () {
                var params = new URLSearchParams();
                if (searchInput && searchInput.value.trim()) params.set("q", searchInput.value.trim());
                if (gradeSel && gradeSel.value) params.set("grade", gradeSel.value);
                if (trackSel && trackSel.value) params.set("track_id", trackSel.value);
                if (advisorSel && advisorSel.value) params.set("advisor_id", advisorSel.value);
                if (statusSel && statusSel.value) params.set("status_filter", statusSel.value);
                fetch("/api/tutor/compare/students?" + params.toString(), {
                    headers: { "Accept": "application/json" }
                })
                    .then(function (r) { return r.ok ? r.json() : null; })
                    .then(function (data) {
                        if (data && Array.isArray(data.students)) {
                            renderFilteredStudents(data.students);
                        }
                    })
                    .catch(function () {});
            }, 180);
        }

        [searchInput, gradeSel, trackSel, advisorSel, statusSel].forEach(function (el) {
            if (!el) return;
            el.addEventListener(el.tagName === "INPUT" ? "input" : "change", fetchStudents);
        });

        if (rangeSel && customDates) {
            rangeSel.addEventListener("change", function () {
                customDates.classList.toggle("hidden", rangeSel.value !== "custom");
            });
        }

        var clearBtn = document.getElementById("sc-clear-selection-btn");
        if (clearBtn) {
            clearBtn.addEventListener("click", function () {
                selectedIds.clear();
                if (listEl) {
                    listEl.querySelectorAll("label.sc-student-option").forEach(function (card) {
                        card.classList.remove("is-selected");
                        var cb = card.querySelector('input[type="checkbox"]');
                        if (cb) cb.checked = false;
                    });
                }
                syncCount();
            });
        }

        bindOptionClicks();
        syncCount();
    }

    /* ---------------- Mode Tabs ---------------- */
    function initModeTabs() {
        var root = document.getElementById("sc-results-root");
        if (!root) return;
        var buttons = root.querySelectorAll("[data-sc-mode-btn]");
        var panels = root.querySelectorAll("[data-sc-mode-panel]");
        var modeInput = document.getElementById("sc-mode-input");

        function activate(mode) {
            buttons.forEach(function (btn) {
                var active = btn.getAttribute("data-sc-mode-btn") === mode;
                btn.classList.toggle("is-active", active);
                btn.setAttribute("aria-selected", active ? "true" : "false");
            });
            panels.forEach(function (p) {
                p.classList.toggle("hidden", p.getAttribute("data-sc-mode-panel") !== mode);
            });
            if (modeInput) modeInput.value = mode;
            try {
                var url = new URL(window.location.href);
                url.searchParams.set("mode", mode);
                window.history.replaceState({}, "", url.toString());
            } catch (_) {}
            // Resize any visible charts
            Object.keys(charts).forEach(function (k) {
                try { charts[k].resize(); } catch (_) {}
            });
        }

        buttons.forEach(function (btn) {
            btn.addEventListener("click", function () {
                activate(btn.getAttribute("data-sc-mode-btn"));
            });
        });
    }

    /* ---------------- Accessible Tooltip Toggles ---------------- */
    function initTooltips() {
        document.querySelectorAll("[data-sc-tip-toggle]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                var targetId = btn.getAttribute("data-sc-tip-toggle");
                var panel = document.getElementById(targetId);
                if (!panel) return;
                var hidden = panel.classList.toggle("hidden");
                btn.setAttribute("aria-expanded", hidden ? "false" : "true");
            });
        });
    }

    /* ---------------- Chart.js Rendering ---------------- */
    function renderAllCharts() {
        if (typeof window.Chart === "undefined") return;
        var payload = readJson("sc-charts-data");
        if (!payload) return;

        var gColor = gridColor();
        var tColor = tickColor();

        // 1. Radar Chart
        var radarEl = document.getElementById("sc-chart-radar");
        if (radarEl && payload.radar) {
            destroyChart("radar");
            charts.radar = new window.Chart(radarEl, {
                type: "radar",
                data: {
                    labels: payload.radar.labels,
                    datasets: payload.radar.datasets.map(function (ds) {
                        return {
                            label: ds.label,
                            data: ds.data,
                            borderColor: ds.color,
                            backgroundColor: hexToRgba(ds.color, 0.16),
                            pointBackgroundColor: ds.color,
                            borderWidth: 2,
                            spanGaps: false
                        };
                    })
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    scales: {
                        r: {
                            min: 0,
                            max: 100,
                            ticks: { color: tColor, backdropColor: "transparent", stepSize: 25 },
                            pointLabels: { color: tColor, font: { weight: "700", size: 11 } },
                            grid: { color: gColor },
                            angleLines: { color: gColor }
                        }
                    },
                    plugins: { legend: { position: "bottom", labels: { color: tColor, boxWidth: 12 } } }
                }
            });
        }

        // 2. Interactive Metric Bar Chart
        var metricEl = document.getElementById("sc-chart-metric");
        var metricSel = document.getElementById("sc-metric-select");
        function drawMetricBar() {
            if (!metricEl || !payload.metric_bars) return;
            var metricKey = metricSel ? metricSel.value : "exam_avg_pct";
            var vals = payload.metric_bars[metricKey] || [];
            destroyChart("metric");
            charts.metric = new window.Chart(metricEl, {
                type: "bar",
                data: {
                    labels: payload.student_labels,
                    datasets: [{
                        label: metricSel ? metricSel.options[metricSel.selectedIndex].text : metricKey,
                        data: vals,
                        backgroundColor: payload.student_colors.map(function (c) { return hexToRgba(c, 0.85); }),
                        borderColor: payload.student_colors,
                        borderWidth: 1,
                        borderRadius: 8
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: { legend: { display: false } },
                    scales: {
                        x: { ticks: { color: tColor }, grid: { display: false } },
                        y: { ticks: { color: tColor }, grid: { color: gColor } }
                    }
                }
            });
        }
        drawMetricBar();
        if (metricSel) metricSel.addEventListener("change", drawMetricBar);

        // 3. Trend Line Chart
        var trendEl = document.getElementById("sc-chart-trend");
        if (trendEl && payload.trend && payload.trend.labels.length) {
            destroyChart("trend");
            charts.trend = new window.Chart(trendEl, {
                type: "line",
                data: {
                    labels: payload.trend.labels,
                    datasets: payload.trend.datasets.map(function (ds) {
                        return {
                            label: ds.label,
                            data: ds.data,
                            borderColor: ds.color,
                            backgroundColor: ds.color,
                            tension: 0.3,
                            spanGaps: true,
                            borderWidth: 2.5,
                            pointRadius: 3.5
                        };
                    })
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    scales: {
                        x: { ticks: { color: tColor }, grid: { color: gColor } },
                        y: { min: 0, max: 100, ticks: { color: tColor }, grid: { color: gColor } }
                    },
                    plugins: { legend: { position: "bottom", labels: { color: tColor, boxWidth: 12 } } }
                }
            });
        }

        // 4. Weekly Study Hours Grouped Bar Chart
        var wkEl = document.getElementById("sc-chart-weekly");
        if (wkEl && payload.weekly_study && payload.weekly_study.labels.length) {
            destroyChart("weekly");
            charts.weekly = new window.Chart(wkEl, {
                type: "bar",
                data: {
                    labels: payload.weekly_study.labels,
                    datasets: payload.weekly_study.datasets.map(function (ds) {
                        return {
                            label: ds.label,
                            data: ds.data,
                            backgroundColor: hexToRgba(ds.color, 0.85),
                            borderRadius: 6
                        };
                    })
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    scales: {
                        x: { ticks: { color: tColor }, grid: { display: false } },
                        y: { beginAtZero: true, ticks: { color: tColor }, grid: { color: gColor } }
                    },
                    plugins: { legend: { position: "bottom", labels: { color: tColor, boxWidth: 12 } } }
                }
            });
        }

        // 5. Shared Subjects Grouped Bar Chart
        var sharedEl = document.getElementById("sc-chart-shared");
        if (sharedEl && payload.shared_subjects_bar && payload.shared_subjects_bar.labels.length) {
            destroyChart("shared");
            charts.shared = new window.Chart(sharedEl, {
                type: "bar",
                data: {
                    labels: payload.shared_subjects_bar.labels,
                    datasets: payload.shared_subjects_bar.datasets.map(function (ds) {
                        return {
                            label: ds.label,
                            data: ds.data,
                            backgroundColor: hexToRgba(ds.color, 0.85),
                            borderRadius: 6
                        };
                    })
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    scales: {
                        x: { ticks: { color: tColor }, grid: { display: false } },
                        y: { min: 0, max: 100, ticks: { color: tColor }, grid: { color: gColor } }
                    },
                    plugins: { legend: { position: "bottom", labels: { color: tColor, boxWidth: 12 } } }
                }
            });
        }

        // 6. Individual Subject Deep Dive Chart
        var ddEl = document.getElementById("sc-chart-deep-dive");
        var ddPayload = readJson("sc-deep-dive-data");
        if (ddEl && ddPayload && ddPayload.labels && ddPayload.labels.length) {
            destroyChart("deep_dive");
            charts.deep_dive = new window.Chart(ddEl, {
                type: "line",
                data: {
                    labels: ddPayload.labels,
                    datasets: ddPayload.datasets.map(function (ds) {
                        return {
                            label: ds.label,
                            data: ds.data,
                            borderColor: ds.color,
                            backgroundColor: ds.color,
                            tension: 0.25,
                            spanGaps: true,
                            borderWidth: 2.5,
                            pointRadius: 4
                        };
                    })
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    scales: {
                        x: { ticks: { color: tColor }, grid: { color: gColor } },
                        y: { min: 0, max: 100, ticks: { color: tColor }, grid: { color: gColor } }
                    },
                    plugins: { legend: { position: "bottom", labels: { color: tColor, boxWidth: 12 } } }
                }
            });
        }
    }

    /* ---------------- Export PNG & Print ---------------- */
    function initExports() {
        var printBtn = document.getElementById("sc-print-btn");
        if (printBtn) {
            printBtn.addEventListener("click", function () { window.print(); });
        }
        var pngBtn = document.getElementById("sc-png-btn");
        if (pngBtn) {
            pngBtn.addEventListener("click", function () {
                var target = document.getElementById("sc-export-area");
                if (!target || typeof window.htmlToImage === "undefined" || !window.htmlToImage.toPng) {
                    return;
                }
                pngBtn.disabled = true;
                var bg = isDark() ? "#020617" : "#f8fafc";
                window.htmlToImage.toPng(target, {
                    backgroundColor: bg,
                    pixelRatio: 2,
                    filter: function (node) {
                        return !(node && node.classList && node.classList.contains("sc-no-print"));
                    }
                })
                    .then(function (dataUrl) {
                        var link = document.createElement("a");
                        link.download = "student-comparison.png";
                        link.href = dataUrl;
                        link.click();
                    })
                    .catch(function () {})
                    .finally(function () { pngBtn.disabled = false; });
            });
        }
    }

    function initDeepDiveSelect() {
        var sel = document.getElementById("sc-deep-dive-select");
        if (!sel) return;
        sel.addEventListener("change", function () {
            var url = new URL(window.location.href);
            url.searchParams.set("mode", "subject_deep_dive");
            url.searchParams.set("subject_family", sel.value);
            window.location.href = url.toString();
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        initPicker();
        initModeTabs();
        initTooltips();
        initDeepDiveSelect();
        initExports();
        renderAllCharts();

        var obs = new MutationObserver(function (mutations) {
            for (var i = 0; i < mutations.length; i++) {
                if (mutations[i].attributeName === "data-theme") {
                    renderAllCharts();
                    break;
                }
            }
        });
        obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
        window.addEventListener("vt:theme-mode-changed", function () {
            renderAllCharts();
        });
    });
})();
