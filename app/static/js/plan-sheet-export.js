/* Valhalla Tutor — Database-Backed Study Plan Sheet PNG & PDF Export */
(function () {
    "use strict";

    var HTML_TO_IMAGE_CDN = "https://cdn.jsdelivr.net/npm/html-to-image@1.11.11/dist/html-to-image.js";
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

    function sanitizeFilename(raw) {
        return (String(raw || "study-plan").trim().replace(/[\\/:*?"<>|]+/g, "-").replace(/\s+/g, "_")) || "study-plan";
    }

    function exportPng(root, btn, statusEl) {
        if (!root) return;
        if (btn) btn.disabled = true;
        if (statusEl && btn) {
            statusEl.textContent = btn.getAttribute("data-busy-label") || "Generating PNG...";
        }

        var fontsReady = (document.fonts && document.fonts.ready) ? document.fonts.ready : Promise.resolve();
        Promise.all([loadHtmlToImage(), fontsReady])
            .then(function (results) {
                var lib = results[0];
                var scale = Math.max(2, Math.min(3, window.devicePixelRatio || 2));
                return lib.toPng(root, {
                    pixelRatio: scale,
                    cacheBust: true,
                    backgroundColor: window.getComputedStyle(root).backgroundColor || "#ffffff",
                });
            })
            .then(function (dataUrl) {
                var name = root.getAttribute("data-sheet-filename") || "study-plan";
                var theme = root.getAttribute("data-sheet-theme") || "theme";
                var link = document.createElement("a");
                link.download = sanitizeFilename(name + "-" + theme) + ".png";
                link.href = dataUrl;
                document.body.appendChild(link);
                link.click();
                link.remove();
                if (statusEl) statusEl.textContent = "";
            })
            .catch(function () {
                if (statusEl && btn) {
                    statusEl.textContent = btn.getAttribute("data-error-label") || "PNG export failed; use PDF export.";
                }
            })
            .finally(function () {
                if (btn) btn.disabled = false;
            });
    }

    function exportPdf() {
        var fontsReady = (document.fonts && document.fonts.ready) ? document.fonts.ready : Promise.resolve();
        fontsReady.then(function () {
            window.print();
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        var root = document.getElementById("vt-sheet-root");
        var pngBtn = document.getElementById("vt-sheet-download-png");
        var pdfBtn = document.getElementById("vt-sheet-download-pdf");
        var statusEl = document.getElementById("vt-sheet-status");

        if (pngBtn) {
            pngBtn.addEventListener("click", function () {
                exportPng(root, pngBtn, statusEl);
            });
        }
        if (pdfBtn) {
            pdfBtn.addEventListener("click", exportPdf);
        }

        var autoFormat = (document.body.getAttribute("data-export-format") || "sheet").toLowerCase();
        if (autoFormat === "png" && root) {
            exportPng(root, pngBtn, statusEl);
        } else if (autoFormat === "pdf" && root) {
            exportPdf();
        }
    });
})();
