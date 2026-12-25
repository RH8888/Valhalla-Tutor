/* Developer Center chart & copy-to-clipboard controller (vanilla JS, Chart.js, CSP safe) */
(function () {
    "use strict";

    var isRtl = document.documentElement.getAttribute("dir") === "rtl";
    var chartInstance = null;

    function cssVar(name, fallback) {
        try {
            var val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
            return val || fallback;
        } catch (_) {
            return fallback;
        }
    }

    function getColors() {
        var dark = document.documentElement.getAttribute("data-theme") === "dark";
        return {
            text: cssVar("--chart-text", dark ? "#cbd5e1" : "#475569"),
            grid: cssVar("--chart-grid", dark ? "rgba(148,163,184,0.15)" : "rgba(15,23,42,0.08)"),
            surface: cssVar("--chart-tooltip-bg", cssVar("--bg-surface", dark ? "#0f172a" : "#ffffff")),
            title: cssVar("--chart-tooltip-text", cssVar("--text-primary", dark ? "#f8fafc" : "#0f172a")),
            bar: cssVar("--chart-1", cssVar("--accent", dark ? "#818cf8" : "#4f46e5")),
            font: isRtl ? "Vazirmatn, system-ui, sans-serif" : "ui-sans-serif, system-ui, sans-serif",
        };
    }

    function renderFrequencyChart() {
        var canvas = document.getElementById("bc-freq-chart");
        var dataEl = document.getElementById("bc-freq-chart-data");
        if (!canvas || !dataEl || typeof window.Chart !== "function") return;

        var series = [];
        try {
            series = JSON.parse(dataEl.textContent || "[]");
        } catch (_) {
            return;
        }
        if (chartInstance) {
            chartInstance.destroy();
            chartInstance = null;
        }
        var c = getColors();
        chartInstance = new window.Chart(canvas, {
            type: "bar",
            data: {
                labels: series.map(function (pt) { return pt.label; }),
                datasets: [
                    {
                        label: canvas.dataset.label || "Occurrences",
                        data: series.map(function (pt) { return pt.count; }),
                        backgroundColor: c.bar,
                        borderRadius: 6,
                    },
                ],
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        rtl: isRtl,
                        backgroundColor: c.surface,
                        titleColor: c.title,
                        bodyColor: c.text,
                        borderColor: c.grid,
                        borderWidth: 1,
                        titleFont: { family: c.font },
                        bodyFont: { family: c.font },
                    },
                },
                scales: {
                    x: { grid: { display: false }, ticks: { color: c.text, font: { family: c.font, size: 10 } } },
                    y: { beginAtZero: true, ticks: { precision: 0, color: c.text, font: { family: c.font, size: 10 } }, grid: { color: c.grid } },
                },
            },
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        renderFrequencyChart();

        var copyBtn = document.getElementById("bc-copy-debug-btn");
        var copySrc = document.getElementById("bc-debug-report-md");
        if (copyBtn && copySrc) {
            copyBtn.addEventListener("click", function () {
                var text = copySrc.value || copySrc.textContent || "";
                var orig = copyBtn.textContent;
                var doneText = copyBtn.dataset.copiedLabel || "Copied!";
                function onSuccess() {
                    copyBtn.textContent = doneText;
                    setTimeout(function () { copyBtn.textContent = orig; }, 1800);
                }
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    navigator.clipboard.writeText(text).then(onSuccess).catch(function () {
                        copySrc.select && copySrc.select();
                        document.execCommand && document.execCommand("copy");
                        onSuccess();
                    });
                } else {
                    copySrc.select && copySrc.select();
                    document.execCommand && document.execCommand("copy");
                    onSuccess();
                }
            });
        }
    });

    new MutationObserver(function (muts) {
        for (var i = 0; i < muts.length; i++) {
            if (muts[i].attributeName === "data-theme") {
                renderFrequencyChart();
                break;
            }
        }
    }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    window.addEventListener("vt:theme-mode-changed", function () {
        renderFrequencyChart();
    });
})();
