/* Student 360° Dashboard Interactive Controller (vanilla JS, Chart.js, strict CSP safe) */
(function () {
    "use strict";

    const root = document.getElementById("s360-root");
    if (!root) return;

    const studentId = root.dataset.studentId || "";
    const analyticsEndpoint = root.dataset.analyticsUrl || "";
    const isRtl = document.documentElement.getAttribute("dir") === "rtl";
    const locale = document.documentElement.getAttribute("lang") || "fa";

    let i18n = {};
    const i18nEl = document.getElementById("s360-i18n");
    if (i18nEl) {
        try {
            i18n = JSON.parse(i18nEl.textContent || "{}");
        } catch (_) {
            i18n = {};
        }
    }

    function t(key, fallback) {
        return (i18n && i18n[key]) || fallback || key;
    }

    function fmtNum(val, decimals) {
        if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
        const num = Number(val);
        const fixed = typeof decimals === "number" ? Number(num.toFixed(decimals)) : num;
        try {
            return new Intl.NumberFormat(locale === "fa" ? "fa-IR" : "en-US", {
                maximumFractionDigits: typeof decimals === "number" ? decimals : 1,
                useGrouping: false,
            }).format(fixed);
        } catch (_) {
            return String(fixed);
        }
    }

    function fmtPct(val) {
        if (val === null || val === undefined) return "—";
        return fmtNum(val, 1) + "%";
    }

    function fmtDelta(val, unit) {
        if (val === null || val === undefined) return t("no_prev_data", "—");
        const n = Number(val);
        const sign = n > 0 ? "+" : "";
        return sign + fmtNum(n, 1) + (unit || "");
    }

    function cssVar(name, fallback) {
        try {
            const val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
            return val || fallback;
        } catch (_) {
            return fallback;
        }
    }

    function hexOrVarRgba(hex, alpha, fallback) {
        const clean = (hex || "").trim();
        if (!/^#[0-9a-fA-F]{6}$/.test(clean)) return fallback;
        const r = parseInt(clean.slice(1, 3), 16);
        const g = parseInt(clean.slice(3, 5), 16);
        const b = parseInt(clean.slice(5, 7), 16);
        return "rgba(" + r + ", " + g + ", " + b + ", " + alpha + ")";
    }

    function getThemeColors() {
        const dark = document.documentElement.getAttribute("data-theme") === "dark";
        const c1 = cssVar("--chart-1", dark ? "#818cf8" : "#4f46e5");
        const c2 = cssVar("--chart-2", dark ? "#34d399" : "#10b981");
        const c3 = cssVar("--chart-3", dark ? "#38bdf8" : "#0ea5e9");
        const c4 = cssVar("--chart-4", dark ? "#fbbf24" : "#f59e0b");
        const c5 = cssVar("--chart-5", dark ? "#fb7185" : "#f43f5e");
        const c6 = cssVar("--chart-6", dark ? "#c084fc" : "#8b5cf6");
        const muted = cssVar("--text-muted", dark ? "#64748b" : "#94a3b8");
        return {
            dark,
            text: cssVar("--chart-text", dark ? "#cbd5e1" : "#475569"),
            title: cssVar("--chart-tooltip-text", cssVar("--text-primary", dark ? "#f8fafc" : "#0f172a")),
            grid: cssVar("--chart-grid", dark ? "rgba(148, 163, 184, 0.14)" : "rgba(15, 23, 42, 0.07)"),
            surface: cssVar("--chart-tooltip-bg", cssVar("--bg-surface", dark ? "#0f172a" : "#ffffff")),
            fontFamily: isRtl ? "Vazirmatn, system-ui, sans-serif" : "ui-sans-serif, system-ui, sans-serif",
            indigo: c1,
            indigoSoft: cssVar("--accent-soft", hexOrVarRgba(c1, dark ? 0.25 : 0.14, "rgba(79, 70, 229, 0.14)")),
            slate: muted,
            slateSoft: hexOrVarRgba(muted, dark ? 0.32 : 0.28, dark ? "rgba(100, 116, 139, 0.35)" : "rgba(148, 163, 184, 0.32)"),
            emerald: c2,
            amber: c4,
            rose: c5,
            sky: c3,
            purple: c6,
        };
    }

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    // ------------------------------------------------------------------
    // Tab Manager (URL sync, RTL-aware arrow keys, lazy tab loading)
    // ------------------------------------------------------------------
    const tabs = Array.from(root.querySelectorAll('[role="tab"][data-s360-tab]'));
    const panels = new Map();
    tabs.forEach(function (tab) {
        const key = tab.dataset.s360Tab;
        const panel = document.getElementById("panel-" + key);
        if (panel) panels.set(key, panel);
    });

    const loadedLazy = new Set();
    let analyticsLoaded = false;
    let analyticsDataCache = null;
    let analyticsState = { range: "30d", start_date: "", end_date: "", subject_id: "" };
    let analyticsAbort = null;
    const chartInstances = {};

    function activateTab(key, options) {
        const opts = options || {};
        if (!panels.has(key)) return;

        tabs.forEach(function (btn) {
            const active = btn.dataset.s360Tab === key;
            btn.setAttribute("aria-selected", active ? "true" : "false");
            btn.setAttribute("tabindex", active ? "0" : "-1");
            if (active && opts.focusBtn) btn.focus();
        });

        panels.forEach(function (panel, pKey) {
            panel.classList.toggle("hidden", pKey !== key);
        });

        if (opts.updateUrl !== false && window.history && window.history.replaceState) {
            try {
                const url = new URL(window.location.href);
                if (key === "overview") {
                    url.searchParams.delete("tab");
                } else {
                    url.searchParams.set("tab", key);
                }
                window.history.replaceState(null, "", url.pathname + url.search + url.hash);
            } catch (_) { }
        }

        // Lazy-load HTMX tab containers once
        const panel = panels.get(key);
        if (panel && !loadedLazy.has(key)) {
            const lazySlot = panel.querySelector("[data-s360-lazy]");
            if (lazySlot && window.htmx) {
                loadedLazy.add(key);
                window.htmx.trigger(lazySlot, "s360:load");
            }
        }

        if (key === "analytics" && analyticsEndpoint && !analyticsLoaded) {
            analyticsLoaded = true;
            fetchAnalytics();
        } else if (key === "analytics" && analyticsDataCache) {
            requestAnimationFrame(function () {
                Object.keys(chartInstances).forEach(function (k) {
                    if (chartInstances[k]) chartInstances[k].resize();
                });
            });
        }

        if (opts.scrollToTarget) {
            setTimeout(function () {
                const target = document.getElementById(opts.scrollToTarget);
                if (target) {
                    target.scrollIntoView({ behavior: "smooth", block: "center" });
                    if (typeof target.focus === "function") target.focus();
                }
            }, 180);
        }
    }

    tabs.forEach(function (btn, idx) {
        btn.addEventListener("click", function () {
            activateTab(btn.dataset.s360Tab, { updateUrl: true });
        });
        btn.addEventListener("keydown", function (evt) {
            let nextIdx = -1;
            const prevKey = isRtl ? "ArrowRight" : "ArrowLeft";
            const nextKey = isRtl ? "ArrowLeft" : "ArrowRight";
            if (evt.key === nextKey) nextIdx = (idx + 1) % tabs.length;
            else if (evt.key === prevKey) nextIdx = (idx - 1 + tabs.length) % tabs.length;
            else if (evt.key === "Home") nextIdx = 0;
            else if (evt.key === "End") nextIdx = tabs.length - 1;
            if (nextIdx >= 0) {
                evt.preventDefault();
                activateTab(tabs[nextIdx].dataset.s360Tab, { updateUrl: true, focusBtn: true });
            }
        });
    });

    root.addEventListener("click", function (evt) {
        const jump = evt.target && evt.target.closest ? evt.target.closest("[data-s360-goto-tab]") : null;
        if (!jump) return;
        const targetTab = jump.dataset.s360GotoTab;
        const focusId = jump.dataset.s360Focus || "";
        if (targetTab && panels.has(targetTab)) {
            evt.preventDefault();
            activateTab(targetTab, { updateUrl: true, scrollToTarget: focusId || undefined });
        }
    });

    // ------------------------------------------------------------------
    // Analytics Controller (Chart.js + Heatmap + Strengths/Weaknesses)
    // ------------------------------------------------------------------
    const analyticsPanel = document.getElementById("panel-analytics");

    function destroyChart(name) {
        if (chartInstances[name]) {
            chartInstances[name].destroy();
            chartInstances[name] = null;
        }
    }

    function setAnalyticsLoading(loading) {
        const skel = document.getElementById("s360-analytics-loading");
        const body = document.getElementById("s360-analytics-body");
        if (skel) skel.classList.toggle("hidden", !loading);
        if (body) body.classList.toggle("opacity-50", loading);
    }

    function showAnalyticsError(msg) {
        const errBox = document.getElementById("s360-analytics-error");
        if (!errBox) return;
        if (msg) {
            errBox.textContent = msg;
            errBox.classList.remove("hidden");
        } else {
            errBox.textContent = "";
            errBox.classList.add("hidden");
        }
    }

    function buildAnalyticsUrl() {
        const params = new URLSearchParams();
        params.set("range", analyticsState.range || "30d");
        if (analyticsState.range === "custom") {
            if (analyticsState.start_date) params.set("start_date", analyticsState.start_date);
            if (analyticsState.end_date) params.set("end_date", analyticsState.end_date);
        }
        if (analyticsState.subject_id) params.set("subject_id", analyticsState.subject_id);
        return analyticsEndpoint + "?" + params.toString();
    }

    function fetchAnalytics() {
        if (!analyticsEndpoint) return;
        if (analyticsAbort) analyticsAbort.abort();
        analyticsAbort = new AbortController();
        setAnalyticsLoading(true);
        showAnalyticsError("");

        fetch(buildAnalyticsUrl(), {
            credentials: "same-origin",
            headers: { Accept: "application/json" },
            signal: analyticsAbort.signal,
        })
            .then(function (resp) {
                if (!resp.ok) {
                    return resp.json().catch(function () { return {}; }).then(function (d) {
                        throw new Error(d.detail || t("analytics_load_error", "Failed to load analytics."));
                    });
                }
                return resp.json();
            })
            .then(function (data) {
                analyticsDataCache = data;
                renderAnalytics(data);
                setAnalyticsLoading(false);
            })
            .catch(function (err) {
                if (err && err.name === "AbortError") return;
                setAnalyticsLoading(false);
                showAnalyticsError(err && err.message ? err.message : t("analytics_load_error", "Failed to load analytics."));
            });
    }

    function renderSubjectPills(subjects, selectedId) {
        const container = document.getElementById("s360-analytics-subjects");
        if (!container) return;
        container.textContent = "";

        const allBtn = el("button", "s360-pill" + (!selectedId ? " is-active" : ""), t("all_subjects", "All Subjects"));
        allBtn.type = "button";
        allBtn.setAttribute("aria-pressed", !selectedId ? "true" : "false");
        allBtn.addEventListener("click", function () {
            analyticsState.subject_id = "";
            fetchAnalytics();
        });
        container.appendChild(allBtn);

        (subjects || []).forEach(function (sub) {
            const active = selectedId === sub.id;
            const btn = el("button", "s360-pill" + (active ? " is-active" : ""), sub.name);
            btn.type = "button";
            btn.setAttribute("aria-pressed", active ? "true" : "false");
            btn.addEventListener("click", function () {
                analyticsState.subject_id = sub.id;
                fetchAnalytics();
            });
            container.appendChild(btn);
        });
    }

    function renderAnalytics(data) {
        const body = document.getElementById("s360-analytics-body");
        if (body) body.classList.remove("hidden");

        const periodEl = document.getElementById("s360-period-label");
        if (periodEl) periodEl.textContent = data.period_label || "";

        renderSubjectPills(data.available_subjects || [], data.selected_subject_id || "");

        const studySec = document.getElementById("s360-study-analytics-section");
        if (studySec) {
            if (data.study) {
                studySec.classList.remove("hidden");
                renderStudyKpis(data.study.kpis);
                renderStudyTrendChart(data.study.trend || []);
                renderSubjectDistChart(data.study.subject_distribution || []);
                renderConsistencyHeatmap(data.study.consistency_calendar || [], data.study.consistency_leading_pad || 0);
            } else {
                studySec.classList.add("hidden");
                destroyChart("studyTrend");
                destroyChart("subjectDist");
            }
        }

        const examSec = document.getElementById("s360-exam-analytics-section");
        if (examSec) {
            if (data.exams) {
                examSec.classList.remove("hidden");
                renderExamKpis(data.exams.kpis);
                renderExamChart(data.exams.timeline || []);
                renderStrengthsWeaknesses(data.exams.strengths || [], data.exams.developing || [], data.exams.weaknesses || [], data.thresholds || {});
                renderExamHistoryTable(data.exams.history || []);
            } else {
                examSec.classList.add("hidden");
                destroyChart("examTrend");
            }
        }
    }

    function renderDeltaBadge(elNode, delta, unit, positiveIsGood) {
        if (!elNode) return;
        if (delta === null || delta === undefined) {
            elNode.textContent = t("no_prev_data", "No previous period");
            elNode.className = "text-[11px] font-semibold text-slate-400";
            return;
        }
        const n = Number(delta);
        const good = positiveIsGood ? n >= 0 : n <= 0;
        elNode.textContent = fmtDelta(n, unit) + " " + t("vs_prev", "vs prev");
        if (n === 0) {
            elNode.className = "text-[11px] font-bold text-slate-500 tnum";
        } else if (good) {
            elNode.className = "text-[11px] font-bold text-emerald-600 tnum";
        } else {
            elNode.className = "text-[11px] font-bold text-rose-600 tnum";
        }
    }

    function renderStudyKpis(kpis) {
        const hoursEl = document.getElementById("s360-an-study-hours");
        const hoursPlanEl = document.getElementById("s360-an-study-planned");
        const hoursDeltaEl = document.getElementById("s360-an-study-delta");
        const compEl = document.getElementById("s360-an-completion");
        const compSubEl = document.getElementById("s360-an-completion-sub");
        const compDeltaEl = document.getElementById("s360-an-completion-delta");
        const streakEl = document.getElementById("s360-an-streak");
        const streakSubEl = document.getElementById("s360-an-streak-sub");

        if (hoursEl) hoursEl.textContent = fmtNum(kpis.actual_hours, 1) + " " + t("hours_short", "h");
        if (hoursPlanEl) hoursPlanEl.textContent = t("planned_label", "Planned") + ": " + fmtNum(kpis.planned_hours, 1) + " " + t("hours_short", "h");
        renderDeltaBadge(hoursDeltaEl, kpis.hours_delta, " " + t("hours_short", "h"), true);

        if (compEl) compEl.textContent = kpis.completion_rate !== null ? fmtPct(kpis.completion_rate) : "—";
        if (compSubEl) compSubEl.textContent = fmtNum(kpis.completed_tasks, 0) + " / " + fmtNum(kpis.total_tasks, 0) + " " + t("tasks_word", "tasks");
        renderDeltaBadge(compDeltaEl, kpis.completion_delta_pct, "%", true);

        if (streakEl) streakEl.textContent = fmtNum(kpis.current_streak, 0) + " " + t("days_word", "days");
        if (streakSubEl) {
            streakSubEl.textContent = t("best_streak", "Best") + ": " + fmtNum(kpis.longest_streak, 0) + " · " + t("active_days", "Active") + ": " + fmtNum(kpis.active_days, 0);
        }
    }

    function renderExamKpis(kpis) {
        const avgEl = document.getElementById("s360-an-exam-avg");
        const avgDeltaEl = document.getElementById("s360-an-exam-delta");
        const bestEl = document.getElementById("s360-an-exam-best");
        const countEl = document.getElementById("s360-an-exam-count");
        if (avgEl) avgEl.textContent = kpis.avg_percent !== null ? fmtPct(kpis.avg_percent) : "—";
        renderDeltaBadge(avgDeltaEl, kpis.period_delta_percent, "%", true);
        if (bestEl) bestEl.textContent = kpis.best_percent !== null ? (t("best_score", "Best") + ": " + fmtPct(kpis.best_percent)) : t("no_exams", "No exams in range");
        if (countEl) countEl.textContent = fmtNum(kpis.attempts_count, 0) + " " + t("exams_word", "exams");
    }

    function renderStudyTrendChart(trend) {
        const canvas = document.getElementById("s360-chart-study-trend");
        const empty = document.getElementById("s360-chart-study-trend-empty");
        destroyChart("studyTrend");
        if (!canvas || typeof window.Chart !== "function") return;

        const hasData = trend.some(function (pt) { return pt.planned_minutes > 0 || pt.actual_minutes > 0; });
        canvas.classList.toggle("hidden", !hasData);
        if (empty) empty.classList.toggle("hidden", hasData);
        if (!hasData) return;

        const c = getThemeColors();
        chartInstances.studyTrend = new window.Chart(canvas, {
            type: "bar",
            data: {
                labels: trend.map(function (pt) { return pt.label; }),
                datasets: [
                    {
                        label: t("planned_hours", "Planned (h)"),
                        data: trend.map(function (pt) { return pt.planned_hours; }),
                        backgroundColor: c.slateSoft,
                        borderColor: c.slate,
                        borderWidth: 1,
                        borderRadius: 6,
                        order: 2,
                    },
                    {
                        label: t("actual_hours", "Actual (h)"),
                        data: trend.map(function (pt) { return pt.actual_hours; }),
                        backgroundColor: c.indigo,
                        borderRadius: 6,
                        order: 1,
                    },
                ],
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: "index", intersect: false },
                plugins: {
                    legend: {
                        position: "top",
                        rtl: isRtl,
                        labels: { color: c.text, font: { family: c.fontFamily, weight: "600", size: 11 }, usePointStyle: true },
                    },
                    tooltip: {
                        rtl: isRtl,
                        backgroundColor: c.surface,
                        titleColor: c.title,
                        bodyColor: c.text,
                        borderColor: c.grid,
                        borderWidth: 1,
                        titleFont: { family: c.fontFamily },
                        bodyFont: { family: c.fontFamily },
                    },
                },
                scales: {
                    x: {
                        grid: { display: false },
                        ticks: { color: c.text, maxRotation: 0, autoSkip: true, maxTicksLimit: 10, font: { family: c.fontFamily, size: 10 } },
                    },
                    y: {
                        beginAtZero: true,
                        grid: { color: c.grid },
                        ticks: { color: c.text, font: { family: c.fontFamily, size: 10 } },
                    },
                },
            },
        });
    }

    function renderSubjectDistChart(dist) {
        const canvas = document.getElementById("s360-chart-subject-dist");
        const empty = document.getElementById("s360-chart-subject-dist-empty");
        destroyChart("subjectDist");
        if (!canvas || typeof window.Chart !== "function") return;

        const hasData = dist.length > 0 && dist.some(function (s) { return s.actual_minutes > 0 || s.planned_minutes > 0; });
        canvas.classList.toggle("hidden", !hasData);
        if (empty) empty.classList.toggle("hidden", hasData);
        if (!hasData) return;

        const c = getThemeColors();
        const palette = [c.indigo, c.emerald, c.sky, c.amber, c.purple, c.rose];
        chartInstances.subjectDist = new window.Chart(canvas, {
            type: "bar",
            data: {
                labels: dist.map(function (s) { return s.subject_name; }),
                datasets: [
                    {
                        label: t("actual_hours", "Actual (h)"),
                        data: dist.map(function (s) { return s.actual_hours; }),
                        backgroundColor: dist.map(function (_, i) { return palette[i % palette.length]; }),
                        borderRadius: 6,
                    },
                    {
                        label: t("planned_hours", "Planned (h)"),
                        data: dist.map(function (s) { return s.planned_hours; }),
                        backgroundColor: c.slateSoft,
                        borderRadius: 6,
                    },
                ],
            },
            options: {
                indexAxis: "y",
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: {
                        position: "top",
                        rtl: isRtl,
                        labels: { color: c.text, font: { family: c.fontFamily, weight: "600", size: 11 }, usePointStyle: true },
                    },
                    tooltip: {
                        rtl: isRtl,
                        backgroundColor: c.surface,
                        titleColor: c.title,
                        bodyColor: c.text,
                        borderColor: c.grid,
                        borderWidth: 1,
                        titleFont: { family: c.fontFamily },
                        bodyFont: { family: c.fontFamily },
                    },
                },
                scales: {
                    x: {
                        beginAtZero: true,
                        grid: { color: c.grid },
                        ticks: { color: c.text, font: { family: c.fontFamily, size: 10 } },
                    },
                    y: {
                        grid: { display: false },
                        ticks: { color: c.text, font: { family: c.fontFamily, weight: "600", size: 11 } },
                    },
                },
            },
        });
    }

    function renderExamChart(timeline) {
        const canvas = document.getElementById("s360-chart-exam-trend");
        const empty = document.getElementById("s360-chart-exam-trend-empty");
        destroyChart("examTrend");
        if (!canvas || typeof window.Chart !== "function") return;

        const hasData = timeline.length > 0;
        canvas.classList.toggle("hidden", !hasData);
        if (empty) empty.classList.toggle("hidden", hasData);
        if (!hasData) return;

        const c = getThemeColors();
        const datasets = [
            {
                label: t("student_score", "Score (%)"),
                data: timeline.map(function (pt) { return pt.score_percent; }),
                borderColor: c.purple,
                backgroundColor: c.indigoSoft,
                borderWidth: 2.5,
                tension: 0.32,
                fill: true,
                pointRadius: 4,
                pointHoverRadius: 6,
            },
            {
                label: t("moving_avg", "Moving Avg (3)"),
                data: timeline.map(function (pt) { return pt.moving_avg; }),
                borderColor: c.emerald,
                borderWidth: 2,
                borderDash: [4, 4],
                tension: 0.3,
                fill: false,
                pointRadius: 0,
            },
        ];

        const hasPeer = timeline.some(function (pt) { return pt.peer_avg !== null && pt.peer_avg !== undefined; });
        if (hasPeer) {
            datasets.push({
                label: t("peer_avg", "Group Avg (%)"),
                data: timeline.map(function (pt) { return pt.peer_avg; }),
                borderColor: c.slate,
                borderWidth: 1.8,
                borderDash: [6, 4],
                tension: 0.25,
                fill: false,
                pointRadius: 2,
            });
        }

        chartInstances.examTrend = new window.Chart(canvas, {
            type: "line",
            data: {
                labels: timeline.map(function (pt) { return pt.label; }),
                datasets: datasets,
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: "index", intersect: false },
                plugins: {
                    legend: {
                        position: "top",
                        rtl: isRtl,
                        labels: { color: c.text, font: { family: c.fontFamily, weight: "600", size: 11 }, usePointStyle: true },
                    },
                    tooltip: {
                        rtl: isRtl,
                        backgroundColor: c.surface,
                        titleColor: c.title,
                        bodyColor: c.text,
                        borderColor: c.grid,
                        borderWidth: 1,
                        titleFont: { family: c.fontFamily },
                        bodyFont: { family: c.fontFamily },
                        callbacks: {
                            title: function (items) {
                                const idx = items[0] && items[0].dataIndex;
                                const pt = timeline[idx];
                                return pt ? pt.title + " (" + pt.full_label + ")" : "";
                            },
                        },
                    },
                },
                scales: {
                    x: {
                        grid: { display: false },
                        ticks: { color: c.text, maxRotation: 0, autoSkip: true, maxTicksLimit: 10, font: { family: c.fontFamily, size: 10 } },
                    },
                    y: {
                        min: 0,
                        max: 100,
                        grid: { color: c.grid },
                        ticks: { color: c.text, font: { family: c.fontFamily, size: 10 } },
                    },
                },
            },
        });
    }

    function renderConsistencyHeatmap(days, leadingPad) {
        const grid = document.getElementById("s360-heatmap-grid");
        const readout = document.getElementById("s360-heatmap-readout");
        if (!grid) return;
        grid.textContent = "";

        for (let i = 0; i < (leadingPad || 0); i++) {
            grid.appendChild(el("span", "s360-heat-pad"));
        }

        function showReadout(day) {
            if (!readout) return;
            const hrs = fmtNum((day.actual_minutes || 0) / 60, 1);
            readout.textContent = day.label + " — " + hrs + " " + t("hours_short", "h") + " · " + fmtNum(day.completed_tasks, 0) + "/" + fmtNum(day.total_tasks, 0) + " " + t("tasks_word", "tasks");
        }

        days.forEach(function (day) {
            const btn = el("button", "s360-heat-cell s360-heat-lvl-" + String(day.level || 0) + (day.is_today ? " s360-heat-today" : ""));
            btn.type = "button";
            const label = day.label + ": " + fmtNum((day.actual_minutes || 0) / 60, 1) + " " + t("hours_short", "h");
            btn.setAttribute("aria-label", label);
            btn.title = label;
            btn.addEventListener("mouseenter", function () { showReadout(day); });
            btn.addEventListener("focus", function () { showReadout(day); });
            btn.addEventListener("click", function () { showReadout(day); });
            grid.appendChild(btn);
        });
    }

    function renderMasteryList(containerId, items, barColorClass, emptyText) {
        const box = document.getElementById(containerId);
        if (!box) return;
        box.textContent = "";
        if (!items || !items.length) {
            box.appendChild(el("p", "text-xs text-slate-400 italic py-2", emptyText));
            return;
        }
        items.forEach(function (item) {
            const row = el("div", "space-y-1");
            const head = el("div", "flex items-center justify-between gap-2 text-xs");
            head.appendChild(el("span", "font-bold text-slate-800 truncate", item.subject_name));
            head.appendChild(el("span", "font-mono font-black tnum shrink-0", fmtPct(item.accuracy_percent)));
            const track = el("div", "w-full h-2 rounded-full bg-slate-200 overflow-hidden");
            const fill = el("div", "h-full rounded-full " + barColorClass);
            fill.style.width = Math.max(2, Math.min(100, Number(item.accuracy_percent || 0))) + "%";
            track.appendChild(fill);
            row.appendChild(head);
            row.appendChild(track);
            box.appendChild(row);
        });
    }

    function renderStrengthsWeaknesses(strengths, developing, weaknesses, thresholds) {
        const thNote = document.getElementById("s360-thresholds-note");
        if (thNote && thresholds && thresholds.mastered_threshold !== undefined) {
            thNote.textContent = t("strength_label", "Strong") + " ≥" + fmtNum(thresholds.mastered_threshold, 0) + "% · " + t("weak_label", "Focus") + " <" + fmtNum(thresholds.weak_threshold, 0) + "%";
        }
        renderMasteryList("s360-strengths-list", strengths, "bg-emerald-500", t("no_strengths", "No subjects above mastery threshold yet."));
        renderMasteryList("s360-weaknesses-list", weaknesses, "bg-rose-500", t("no_weaknesses", "No subjects flagged below focus threshold."));
        renderMasteryList("s360-developing-list", developing, "bg-indigo-500", t("no_developing", "No developing subjects in range."));
    }

    function renderExamHistoryTable(rows) {
        const tbody = document.getElementById("s360-exam-history-body");
        const empty = document.getElementById("s360-exam-history-empty");
        const wrap = document.getElementById("s360-exam-history-wrap");
        if (!tbody) return;
        tbody.textContent = "";

        if (!rows.length) {
            if (wrap) wrap.classList.add("hidden");
            if (empty) empty.classList.remove("hidden");
            return;
        }
        if (wrap) wrap.classList.remove("hidden");
        if (empty) empty.classList.add("hidden");

        rows.forEach(function (r) {
            const tr = el("tr", "border-t border-slate-100 hover:bg-slate-50/70");
            const tdTitle = el("td", "py-2.5 px-3 font-bold text-slate-900");
            const link = el("a", "hover:text-indigo-600 transition", r.title);
            link.href = r.url || "#";
            tdTitle.appendChild(link);
            tr.appendChild(tdTitle);

            tr.appendChild(el("td", "py-2.5 px-3 text-slate-500 tnum whitespace-nowrap", r.full_label));
            tr.appendChild(el("td", "py-2.5 px-3 text-slate-600", r.source));
            tr.appendChild(el("td", "py-2.5 px-3 font-mono font-black tnum text-indigo-700", fmtPct(r.score_percent)));
            tr.appendChild(el("td", "py-2.5 px-3 text-slate-500 font-mono tnum", r.peer_avg !== null && r.peer_avg !== undefined ? fmtPct(r.peer_avg) : "—"));
            tbody.appendChild(tr);
        });
    }

    // Wire range buttons & custom dates
    if (analyticsPanel) {
        const rangeButtons = Array.from(analyticsPanel.querySelectorAll("[data-s360-range]"));
        const customBox = document.getElementById("s360-custom-range-box");
        const startInput = document.getElementById("s360-range-start");
        const endInput = document.getElementById("s360-range-end");
        const applyBtn = document.getElementById("s360-range-apply");

        rangeButtons.forEach(function (btn) {
            btn.addEventListener("click", function () {
                const key = btn.dataset.s360Range;
                analyticsState.range = key;
                rangeButtons.forEach(function (b) {
                    const active = b.dataset.s360Range === key;
                    b.classList.toggle("is-active", active);
                    b.setAttribute("aria-pressed", active ? "true" : "false");
                });
                if (customBox) customBox.classList.toggle("hidden", key !== "custom");
                if (key !== "custom") fetchAnalytics();
            });
        });

        if (applyBtn) {
            applyBtn.addEventListener("click", function () {
                analyticsState.start_date = startInput ? startInput.value : "";
                analyticsState.end_date = endInput ? endInput.value : "";
                analyticsState.range = "custom";
                fetchAnalytics();
            });
        }
    }

    // Re-render charts on live Light/Dark theme switch
    const themeObserver = new MutationObserver(function (muts) {
        for (let i = 0; i < muts.length; i++) {
            if (muts[i].attributeName === "data-theme" && analyticsDataCache) {
                renderAnalytics(analyticsDataCache);
                break;
            }
        }
    });
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    window.addEventListener("vt:theme-mode-changed", function () {
        if (analyticsDataCache) renderAnalytics(analyticsDataCache);
    });

    // Initialize starting tab (URL param > data-initial-tab > overview)
    let initialTab = root.dataset.initialTab || "overview";
    try {
        const urlTab = new URLSearchParams(window.location.search).get("tab");
        if (urlTab && panels.has(urlTab)) initialTab = urlTab;
    } catch (_) { }
    if (!panels.has(initialTab)) initialTab = "overview";
    activateTab(initialTab, { updateUrl: false });
})();
