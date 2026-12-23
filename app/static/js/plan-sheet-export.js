/* Valhalla Tutor — Editorial S+ Study Plan Sheet View Toggle, Notes & A4 Print */
(function () {
    "use strict";

    function storageKey() {
        var pid = document.body.getAttribute("data-plan-id") || "default";
        return "vt-splus-notes-" + pid;
    }

    function readSavedNotes() {
        try {
            var raw = window.localStorage.getItem(storageKey());
            var parsed = raw ? JSON.parse(raw) : [];
            return Array.isArray(parsed) ? parsed.slice(0, 4).map(function (s) { return String(s || ""); }) : [];
        } catch (_) {
            return [];
        }
    }

    function writeSavedNotes(lines) {
        try {
            window.localStorage.setItem(storageKey(), JSON.stringify(lines.slice(0, 4)));
        } catch (_) {
            /* ignore quota/private-mode errors */
        }
    }

    function renderNotes(lines) {
        document.querySelectorAll("[data-note-slot]").forEach(function (el) {
            var idx = parseInt(el.getAttribute("data-note-slot") || "0", 10);
            el.textContent = lines[idx] || "";
        });
    }

    function setView(mode) {
        var gridEl = document.getElementById("planner-canvas");
        var dailyEl = document.getElementById("vt-daily-view");
        var gridBtn = document.getElementById("vt-view-grid");
        var dailyBtn = document.getElementById("vt-view-daily");
        var isDaily = mode === "daily";

        if (gridEl) gridEl.style.display = isDaily ? "none" : "block";
        if (dailyEl) dailyEl.style.display = isDaily ? "flex" : "none";
        if (gridBtn) gridBtn.setAttribute("aria-pressed", isDaily ? "false" : "true");
        if (dailyBtn) dailyBtn.setAttribute("aria-pressed", isDaily ? "true" : "false");
    }

    function triggerPrint() {
        setView("grid");
        var fontsReady = (document.fonts && document.fonts.ready) ? document.fonts.ready : Promise.resolve();
        fontsReady.then(function () {
            window.print();
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        var gridBtn = document.getElementById("vt-view-grid");
        var dailyBtn = document.getElementById("vt-view-daily");
        var pdfBtn = document.getElementById("vt-sheet-download-pdf");
        var notesBtn = document.getElementById("vt-notes-btn");
        var dialog = document.getElementById("vt-notes-dialog");
        var notesInput = document.getElementById("vt-notes-input");
        var notesCancel = document.getElementById("vt-notes-cancel");
        var notesSave = document.getElementById("vt-notes-save");

        renderNotes(readSavedNotes());

        if (gridBtn) {
            gridBtn.addEventListener("click", function () { setView("grid"); });
        }
        if (dailyBtn) {
            dailyBtn.addEventListener("click", function () { setView("daily"); });
        }
        if (pdfBtn) {
            pdfBtn.addEventListener("click", triggerPrint);
        }

        if (notesBtn && dialog && notesInput) {
            notesBtn.addEventListener("click", function () {
                notesInput.value = readSavedNotes().join("\n");
                if (typeof dialog.showModal === "function") {
                    dialog.showModal();
                } else {
                    dialog.setAttribute("open", "open");
                }
            });
        }
        if (notesCancel && dialog) {
            notesCancel.addEventListener("click", function () {
                if (typeof dialog.close === "function") dialog.close();
                else dialog.removeAttribute("open");
            });
        }
        if (notesSave && dialog && notesInput) {
            notesSave.addEventListener("click", function () {
                var lines = notesInput.value.split(/\r?\n/).slice(0, 4).map(function (s) { return s.trim(); });
                writeSavedNotes(lines);
                renderNotes(lines);
                if (typeof dialog.close === "function") dialog.close();
                else dialog.removeAttribute("open");
            });
        }

        var autoFormat = (document.body.getAttribute("data-export-format") || "sheet").toLowerCase();
        if (autoFormat === "pdf") {
            triggerPrint();
        }
    });
})();
