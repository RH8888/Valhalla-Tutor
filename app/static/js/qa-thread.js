/* Q&A Thread Interactions: multi-file preview, voice recording, playback speed, templates, image lightbox */
(function () {
    "use strict";

    let recorder = null;
    let chunks = [];
    let stream = null;
    let timer = null;
    let seconds = 0;
    let voiceBlobFile = null;

    function formatSize(bytes) {
        if (!bytes || bytes <= 0) return "";
        if (bytes < 1024) return bytes + " B";
        if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
        return (bytes / (1024 * 1024)).toFixed(1) + " MB";
    }

    function fmtTimer(s) {
        const m = String(Math.floor(s / 60)).padStart(2, "0");
        const r = String(s % 60).padStart(2, "0");
        return m + ":" + r;
    }

    function pickAudioMime() {
        const candidates = [
            "audio/webm;codecs=opus",
            "audio/webm",
            "audio/ogg;codecs=opus",
            "audio/ogg",
            "audio/mp4",
        ];
        if (typeof MediaRecorder === "undefined") return "";
        for (const c of candidates) {
            if (MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(c)) return c;
        }
        return "";
    }

    function mimeToExt(mime) {
        const m = (mime || "").toLowerCase();
        if (m.includes("ogg")) return ".ogg";
        if (m.includes("mp4") || m.includes("m4a")) return ".m4a";
        return ".webm";
    }

    window.qaUpdateFileList = function (inputId, previewId) {
        const input = document.getElementById(inputId);
        const preview = document.getElementById(previewId);
        if (!input || !preview) return;
        preview.textContent = "";
        const files = Array.from(input.files || []);
        if (files.length === 0) {
            preview.classList.add("hidden");
            return;
        }
        preview.classList.remove("hidden");
        files.forEach((f) => {
            const chip = document.createElement("span");
            chip.className = "inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-indigo-50 border border-indigo-200 text-indigo-800 text-xs font-medium";
            chip.textContent = "📎 " + f.name + " (" + formatSize(f.size) + ")";
            preview.appendChild(chip);
        });
    };

    window.qaStartVoice = async function (formId) {
        const bar = document.getElementById("qa-voice-bar");
        const timerEl = document.getElementById("qa-voice-timer");
        const statusEl = document.getElementById("qa-voice-ready");
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") {
            if (window.vtShowErrorPopup) {
                window.vtShowErrorPopup("ضبط صدا در این مرورگر پشتیبانی نمی‌شود.");
            }
            return;
        }
        try {
            stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            const mime = pickAudioMime();
            recorder = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
            chunks = [];
            seconds = 0;
            recorder.ondataavailable = (e) => {
                if (e.data && e.data.size > 0) chunks.push(e.data);
            };
            recorder.onstop = () => {
                if (stream) {
                    stream.getTracks().forEach((t) => t.stop());
                    stream = null;
                }
                if (timer) {
                    clearInterval(timer);
                    timer = null;
                }
                if (bar) bar.classList.add("hidden");
                if (chunks.length === 0) return;
                const finalMime = recorder.mimeType || mime || "audio/webm";
                const blob = new Blob(chunks, { type: finalMime });
                const ext = mimeToExt(finalMime);
                voiceBlobFile = new File([blob], "voice_" + Date.now() + ext, { type: finalMime });
                const durInput = document.getElementById("qa-voice-duration");
                if (durInput) durInput.value = String(seconds);
                const hiddenFile = document.getElementById("qa-voice-file-input");
                if (hiddenFile && typeof DataTransfer !== "undefined") {
                    const dt = new DataTransfer();
                    dt.items.add(voiceBlobFile);
                    hiddenFile.files = dt.files;
                }
                if (statusEl) {
                    statusEl.textContent = "🎤 پیام صوتی آماده ارسال (" + fmtTimer(seconds) + ")";
                    statusEl.classList.remove("hidden");
                }
            };
            recorder.start();
            if (bar) bar.classList.remove("hidden");
            if (statusEl) statusEl.classList.add("hidden");
            if (timerEl) timerEl.textContent = "00:00";
            timer = setInterval(() => {
                seconds += 1;
                if (timerEl) timerEl.textContent = fmtTimer(seconds);
                if (seconds >= 300) window.qaStopVoice();
            }, 1000);
        } catch (err) {
            if (window.vtShowErrorPopup) {
                window.vtShowErrorPopup("دسترسی به میکروفون امکان‌پذیر نشد.");
            }
        }
    };

    window.qaStopVoice = function () {
        if (recorder && recorder.state === "recording") {
            recorder.stop();
        }
    };

    window.qaCancelVoice = function () {
        chunks = [];
        voiceBlobFile = null;
        if (recorder && recorder.state === "recording") {
            recorder.stop();
        }
        const hiddenFile = document.getElementById("qa-voice-file-input");
        if (hiddenFile) hiddenFile.value = "";
        const statusEl = document.getElementById("qa-voice-ready");
        if (statusEl) statusEl.classList.add("hidden");
        const bar = document.getElementById("qa-voice-bar");
        if (bar) bar.classList.add("hidden");
        if (timer) {
            clearInterval(timer);
            timer = null;
        }
        if (stream) {
            stream.getTracks().forEach((t) => t.stop());
            stream = null;
        }
    };

    window.qaSetAudioSpeed = function (btn, rate) {
        const wrap = btn.closest("[data-qa-voice-wrap]");
        if (!wrap) return;
        const audio = wrap.querySelector("audio");
        if (audio) audio.playbackRate = Number(rate) || 1;
        wrap.querySelectorAll("[data-qa-speed-btn]").forEach((b) => {
            const active = b === btn;
            b.classList.toggle("bg-indigo-600", active);
            b.classList.toggle("text-white", active);
            b.classList.toggle("bg-white", !active);
            b.classList.toggle("text-slate-600", !active);
        });
    };

    window.qaApplyTemplate = function (selectId, textareaId) {
        const sel = document.getElementById(selectId);
        const ta = document.getElementById(textareaId);
        if (!sel || !ta) return;
        const opt = sel.options[sel.selectedIndex];
        const tplText = opt ? opt.getAttribute("data-content") || "" : "";
        if (!tplText) return;
        ta.value = ta.value ? (ta.value.trimEnd() + "\n\n" + tplText) : tplText;
        ta.focus();
        ta.dispatchEvent(new Event("input", { bubbles: true }));
        sel.selectedIndex = 0;
    };

    window.qaOpenImageModal = function (src, alt) {
        const modal = document.getElementById("qa-image-modal");
        const img = document.getElementById("qa-image-modal-img");
        const cap = document.getElementById("qa-image-modal-caption");
        if (!modal || !img) return;
        img.src = src;
        img.alt = alt || "";
        if (cap) cap.textContent = alt || "";
        modal.classList.remove("hidden");
        modal.classList.add("flex");
    };

    window.qaCloseImageModal = function () {
        const modal = document.getElementById("qa-image-modal");
        const img = document.getElementById("qa-image-modal-img");
        if (!modal) return;
        modal.classList.add("hidden");
        modal.classList.remove("flex");
        if (img) img.src = "";
    };
})();
