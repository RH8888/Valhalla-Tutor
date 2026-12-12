/* Valhalla Tutor — Weekly/14-Day Study Plan Theme Switcher, PNG & PDF Export */
(function () {
    "use strict";

    var HTML_TO_IMAGE_CDN = "https://cdn.jsdelivr.net/npm/html-to-image@1.11.11/dist/html-to-image.js";
    var STORAGE_KEY = "vt_plan_export_theme";
    var VALID_THEMES = ["light", "dark", "emerald", "amber"];
    var loaderPromise = null;

    function loadHtmlToImage() {
        if (window.htmlToImage && typeof window.htmlToImage.toPng === "function") {
            return Promise.resolve(window.htmlToImage);
        }
        if (loaderPromise) return loaderPromise;
        loaderPromise = new Promise(function (resolve, reject) {
            var script = document.createElement("script");
            script.src = HTML_TO_IMAGE_CDN;
            script.async = true;
            script.onload = function () {
                if (window.htmlToImage && typeof window.htmlToImage.toPng === "function") {
                    resolve(window.htmlToImage);
                } else {
                    reject(new Error("htmlToImage unavailable"));
                }
            };
            script.onerror = function () {
                reject(new Error("Failed to load image export library"));
            };
            document.head.appendChild(script);
        });
        return loaderPromise;
    }

    function applyTheme(root, theme) {
        if (!root) return;
        var chosen = VALID_THEMES.indexOf(theme) !== -1 ? theme : "light";
        root.setAttribute("data-export-theme", chosen);
        try {
            localStorage.setItem(STORAGE_KEY, chosen);
        } catch (e) {}

        var buttons = document.querySelectorAll("[data-export-theme-choice]");
        buttons.forEach(function (btn) {
            var isMatch = btn.getAttribute("data-export-theme-choice") === chosen;
            btn.setAttribute("aria-pressed", isMatch ? "true" : "false");
        });
    }

    function sanitizeFilename(raw) {
        var cleaned = String(raw || "study-plan")
            .trim()
            .replace(/[\\/:*?"<>|]+/g, "-")
            .replace(/\s+/g, "_");
        return cleaned || "study-plan";
    }

    function setBusy(btn, busy) {
        if (!btn) return;
        btn.disabled = !!busy;
        btn.style.opacity = busy ? "0.65" : "";
    }

    function exportPlanAsPng(root, btn, statusEl) {
        if (!root) return;
        setBusy(btn, true);
        if (statusEl) {
            statusEl.textContent = btn.getAttribute("data-busy-label") || "Generating PNG...";
        }

        var title = root.getAttribute("data-plan-title") || "study-plan";
        var theme = root.getAttribute("data-export-theme") || "light";

        var cloneHost = document.createElement("div");
        cloneHost.style.position = "fixed";
        cloneHost.style.left = "-99999px";
        cloneHost.style.top = "0";
        cloneHost.style.zIndex = "-1";
        cloneHost.style.pointerEvents = "none";
        cloneHost.setAttribute("dir", document.documentElement.getAttribute("dir") || "rtl");

        var clone = root.cloneNode(true);
        clone.classList.add("vt-plan-export-capture");
        clone.style.width = "max-content";
        clone.style.minWidth = "1280px";
        clone.style.maxWidth = "none";

        var hiddenEls = clone.querySelectorAll(".vt-plan-export-hide");
        hiddenEls.forEach(function (el) {
            el.remove();
        });

        cloneHost.appendChild(clone);
        document.body.appendChild(cloneHost);

        var fontsReady = (document.fonts && document.fonts.ready) ? document.fonts.ready : Promise.resolve();
        Promise.all([loadHtmlToImage(), fontsReady])
            .then(function (results) {
                var lib = results[0];
                var scale = Math.max(2, Math.min(3, window.devicePixelRatio || 2));
                return lib.toPng(clone, {
                    pixelRatio: scale,
                    cacheBust: true,
                    backgroundColor: window.getComputedStyle(clone).backgroundColor || "#ffffff",
                });
            })
            .then(function (dataUrl) {
                var link = document.createElement("a");
                link.download = sanitizeFilename(title + "-" + theme) + ".png";
                link.href = dataUrl;
                document.body.appendChild(link);
                link.click();
                link.remove();
                if (statusEl) statusEl.textContent = "";
            })
            .catch(function () {
                if (statusEl) {
                    statusEl.textContent = btn.getAttribute("data-error-label") || "PNG export failed; try PDF export.";
                }
            })
            .finally(function () {
                cloneHost.remove();
                setBusy(btn, false);
            });
    }

    function exportPlanAsPdf() {
        window.print();
    }

    document.addEventListener("DOMContentLoaded", function () {
        var root = document.getElementById("vt-plan-export-root");
        if (!root) return;

        var savedTheme = "light";
        try {
            var stored = localStorage.getItem(STORAGE_KEY);
            if (stored && VALID_THEMES.indexOf(stored) !== -1) {
                savedTheme = stored;
            } else if (document.documentElement.getAttribute("data-theme") === "dark") {
                savedTheme = "dark";
            }
        } catch (e) {}
        applyTheme(root, savedTheme);

        document.querySelectorAll("[data-export-theme-choice]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                applyTheme(root, btn.getAttribute("data-export-theme-choice"));
            });
        });

        var pngBtn = document.getElementById("vt-export-plan-png");
        var pdfBtn = document.getElementById("vt-export-plan-pdf");
        var statusEl = document.getElementById("vt-plan-export-status");

        if (pngBtn) {
            pngBtn.addEventListener("click", function () {
                exportPlanAsPng(root, pngBtn, statusEl);
            });
        }
        if (pdfBtn) {
            pdfBtn.addEventListener("click", function () {
                exportPlanAsPdf();
            });
        }
    });
})();
