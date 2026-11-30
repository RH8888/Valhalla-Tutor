/* Shared Chat Client: File Attachments, MediaRecorder Voice Messages, Inline Edit, and Read-Tick Sync */
(function () {
    "use strict";

    const DOUBLE_TICK_SVG =
        '<svg class="w-4 h-4 text-sky-300" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2.2">' +
        '<path stroke-linecap="round" stroke-linejoin="round" d="M2.5 12.5l4 4L14.5 8.5" />' +
        '<path stroke-linecap="round" stroke-linejoin="round" d="M8.5 12.5l4 4L21 7.5" />' +
        "</svg>";

    let mediaRecorder = null;
    let recordedChunks = [];
    let recordingStream = null;
    let recordingTimer = null;
    let recordingSeconds = 0;
    let recordingCancelled = false;

    function getCsrfToken() {
        const meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.getAttribute("content") || "" : "";
    }

    function formatBytes(bytes) {
        if (!bytes || bytes <= 0) return "";
        if (bytes < 1024) return bytes + " B";
        if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
        return (bytes / (1024 * 1024)).toFixed(1) + " MB";
    }

    function formatTimer(sec) {
        const m = String(Math.floor(sec / 60)).padStart(2, "0");
        const s = String(sec % 60).padStart(2, "0");
        return m + ":" + s;
    }

    window.getLastMessageTime = function () {
        const list = document.querySelectorAll("#messages-list [data-created-at]");
        if (list.length > 0) {
            return list[list.length - 1].getAttribute("data-created-at") || "";
        }
        return "";
    };

    window.scrollToBottom = function () {
        const container = document.getElementById("messages-container");
        if (container) {
            container.scrollTop = container.scrollHeight;
        }
    };

    window.removeEmptyState = function () {
        const empty = document.getElementById("empty-state");
        if (empty) empty.remove();
    };

    window.resetComposerTextarea = function () {
        const input = document.getElementById("message-content");
        if (input) {
            input.style.height = "40px";
        }
    };

    window.clearChatAttachment = function () {
        const fileInput = document.getElementById("chat-file-input");
        const preview = document.getElementById("chat-file-preview");
        const nameEl = document.getElementById("chat-file-name");
        const sizeEl = document.getElementById("chat-file-size");
        if (fileInput) fileInput.value = "";
        if (preview) preview.classList.add("hidden");
        if (nameEl) nameEl.textContent = "";
        if (sizeEl) sizeEl.textContent = "";
    };

    window.openMessageEdit = function (msgId) {
        const bubble = document.getElementById("msg-" + msgId);
        if (!bubble) return;
        const body = bubble.querySelector(".msg-body-wrap");
        const editForm = bubble.querySelector(".msg-edit-form");
        const textarea = bubble.querySelector(".msg-edit-textarea");
        if (body) body.classList.add("hidden");
        if (editForm) editForm.classList.remove("hidden");
        if (textarea) {
            textarea.focus();
            textarea.setSelectionRange(textarea.value.length, textarea.value.length);
        }
    };

    window.cancelMessageEdit = function (msgId) {
        const bubble = document.getElementById("msg-" + msgId);
        if (!bubble) return;
        const body = bubble.querySelector(".msg-body-wrap");
        const editForm = bubble.querySelector(".msg-edit-form");
        if (editForm) editForm.classList.add("hidden");
        if (body) body.classList.remove("hidden");
    };

    function showChatError(msg) {
        const errEl = document.getElementById("chat-error-banner");
        if (!errEl) return;
        errEl.textContent = msg;
        errEl.classList.remove("hidden");
        setTimeout(() => errEl.classList.add("hidden"), 5000);
    }

    function stopRecordingCleanup() {
        if (recordingTimer) {
            clearInterval(recordingTimer);
            recordingTimer = null;
        }
        if (recordingStream) {
            recordingStream.getTracks().forEach((t) => t.stop());
            recordingStream = null;
        }
        const recBar = document.getElementById("voice-recording-bar");
        const composerRow = document.getElementById("chat-composer-row");
        if (recBar) recBar.classList.add("hidden");
        if (composerRow) composerRow.classList.remove("hidden");
    }

    function pickSupportedAudioMime() {
        if (typeof MediaRecorder === "undefined") return { mime: "", ext: "webm" };
        const candidates = [
            { mime: "audio/webm;codecs=opus", ext: "webm" },
            { mime: "audio/webm", ext: "webm" },
            { mime: "audio/ogg;codecs=opus", ext: "ogg" },
            { mime: "audio/ogg", ext: "ogg" },
            { mime: "audio/mp4", ext: "m4a" },
        ];
        for (const c of candidates) {
            if (MediaRecorder.isTypeSupported(c.mime)) return c;
        }
        return { mime: "", ext: "webm" };
    }

    window.startVoiceRecording = async function () {
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") {
            showChatError("Voice recording is not supported in this browser.");
            return;
        }
        if (mediaRecorder && mediaRecorder.state === "recording") return;

        try {
            recordingStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        } catch (err) {
            showChatError("Microphone permission denied or unavailable.");
            return;
        }

        const picked = pickSupportedAudioMime();
        recordedChunks = [];
        recordingCancelled = false;
        recordingSeconds = 0;

        try {
            mediaRecorder = picked.mime
                ? new MediaRecorder(recordingStream, { mimeType: picked.mime })
                : new MediaRecorder(recordingStream);
        } catch (e) {
            mediaRecorder = new MediaRecorder(recordingStream);
        }

        mediaRecorder.ondataavailable = (ev) => {
            if (ev.data && ev.data.size > 0) recordedChunks.push(ev.data);
        };

        mediaRecorder.onstop = async () => {
            const wasCancelled = recordingCancelled;
            const duration = Math.max(1, recordingSeconds);
            const rawMime = (mediaRecorder && mediaRecorder.mimeType) || picked.mime || "audio/webm";
            const ext = rawMime.includes("ogg") ? "ogg" : rawMime.includes("mp4") ? "m4a" : "webm";
            stopRecordingCleanup();
            mediaRecorder = null;

            if (wasCancelled || recordedChunks.length === 0) {
                recordedChunks = [];
                return;
            }

            const blob = new Blob(recordedChunks, { type: rawMime });
            recordedChunks = [];
            if (blob.size === 0) return;

            const form = document.querySelector("#chat-form, #tutor-chat-form");
            if (!form) return;
            const postUrl = form.getAttribute("hx-post") || form.getAttribute("action");
            if (!postUrl) return;

            const fd = new FormData();
            fd.append("csrf_token", getCsrfToken());
            fd.append("attachment_kind", "voice");
            fd.append("voice_duration_seconds", String(duration));
            fd.append("attachment", blob, "voice_" + Date.now() + "." + ext);

            const contentInput = document.getElementById("message-content");
            if (contentInput && contentInput.value.trim()) {
                fd.append("content", contentInput.value.trim());
            }

            try {
                const resp = await fetch(postUrl, {
                    method: "POST",
                    headers: { "X-CSRF-Token": getCsrfToken() },
                    body: fd,
                });
                if (!resp.ok) {
                    let msg = "Failed to send voice message.";
                    try {
                        const j = await resp.json();
                        if (j.detail) msg = j.detail;
                    } catch (_) {}
                    showChatError(msg);
                    return;
                }
                const html = await resp.text();
                const listEl = document.getElementById("messages-list");
                if (listEl && html.trim()) {
                    listEl.insertAdjacentHTML("beforeend", html);
                    if (window.htmx) window.htmx.process(listEl);
                    if (contentInput) {
                        contentInput.value = "";
                        window.resetComposerTextarea();
                    }
                    window.removeEmptyState();
                    window.scrollToBottom();
                }
            } catch (e) {
                showChatError("Network error while sending voice message.");
            }
        };

        const recBar = document.getElementById("voice-recording-bar");
        const composerRow = document.getElementById("chat-composer-row");
        const timerEl = document.getElementById("voice-recording-timer");
        if (composerRow) composerRow.classList.add("hidden");
        if (recBar) recBar.classList.remove("hidden");
        if (timerEl) timerEl.textContent = "00:00";

        mediaRecorder.start(250);
        recordingTimer = setInterval(() => {
            recordingSeconds += 1;
            if (timerEl) timerEl.textContent = formatTimer(recordingSeconds);
            if (recordingSeconds >= 300) {
                window.finishVoiceRecording();
            }
        }, 1000);
    };

    window.cancelVoiceRecording = function () {
        recordingCancelled = true;
        if (mediaRecorder && mediaRecorder.state === "recording") {
            mediaRecorder.stop();
        } else {
            stopRecordingCleanup();
        }
    };

    window.finishVoiceRecording = function () {
        recordingCancelled = false;
        if (mediaRecorder && mediaRecorder.state === "recording") {
            mediaRecorder.stop();
        }
    };

    async function syncChatState() {
        const syncCfg = document.getElementById("chat-sync-config");
        if (!syncCfg) return;
        const syncUrl = syncCfg.getAttribute("data-sync-url");
        if (!syncUrl) return;

        const msgEls = Array.from(document.querySelectorAll("#messages-list [data-msg-id]")).slice(-80);
        if (msgEls.length === 0) return;

        const ids = msgEls.map((el) => el.getAttribute("data-msg-id")).filter(Boolean);
        if (ids.length === 0) return;

        try {
            const resp = await fetch(syncUrl + "?ids=" + encodeURIComponent(ids.join(",")), {
                headers: { Accept: "application/json" },
            });
            if (!resp.ok) return;
            const data = await resp.json();

            const existingSet = new Set(data.existing_ids || []);
            const readSet = new Set(data.read_ids || []);
            const editedMap = data.edited || {};

            for (const el of msgEls) {
                const id = el.getAttribute("data-msg-id");
                if (!id) continue;

                // Remove deleted messages (unless inline edit is open)
                if (!existingSet.has(id)) {
                    el.remove();
                    continue;
                }

                // Upgrade single tick -> double tick for read sent messages
                if (readSet.has(id) && el.getAttribute("data-is-read") !== "true") {
                    el.setAttribute("data-is-read", "true");
                    const tickSlot = el.querySelector(".msg-tick");
                    if (tickSlot) {
                        tickSlot.innerHTML = DOUBLE_TICK_SVG;
                    }
                }

                // Update edited text if not currently editing locally
                if (editedMap[id]) {
                    const editForm = el.querySelector(".msg-edit-form");
                    const isEditingLocally = editForm && !editForm.classList.contains("hidden");
                    if (!isEditingLocally) {
                        const textEl = el.querySelector(".msg-text");
                        if (textEl) {
                            textEl.textContent = editedMap[id].content;
                            if (editedMap[id].content) {
                                textEl.classList.remove("hidden");
                            } else {
                                textEl.classList.add("hidden");
                            }
                        }
                        const badge = el.querySelector(".msg-edited-badge");
                        if (badge) badge.classList.remove("hidden");
                    }
                }
            }
        } catch (_) {
            // Silent ignore on transient network errors
        }
    }

    function bindComposerHandlers() {
        const input = document.getElementById("message-content");
        if (input && !input.dataset.boundEnter) {
            input.dataset.boundEnter = "1";
            const autoResize = function () {
                input.style.height = "40px";
                input.style.height = Math.min(input.scrollHeight, 128) + "px";
            };
            input.addEventListener("input", autoResize);
            input.addEventListener("keydown", function (e) {
                if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    const fileInput = document.getElementById("chat-file-input");
                    const hasFile = fileInput && fileInput.files && fileInput.files.length > 0;
                    if (this.value.trim().length > 0 || hasFile) {
                        this.form.requestSubmit();
                    }
                }
            });
        }

        const fileInput = document.getElementById("chat-file-input");
        if (fileInput && !fileInput.dataset.boundChange) {
            fileInput.dataset.boundChange = "1";
            fileInput.addEventListener("change", function () {
                const preview = document.getElementById("chat-file-preview");
                const nameEl = document.getElementById("chat-file-name");
                const sizeEl = document.getElementById("chat-file-size");
                if (this.files && this.files.length > 0) {
                    const f = this.files[0];
                    if (nameEl) nameEl.textContent = f.name;
                    if (sizeEl) sizeEl.textContent = formatBytes(f.size);
                    if (preview) preview.classList.remove("hidden");
                } else {
                    window.clearChatAttachment();
                }
            });
        }

        const form = document.querySelector("#chat-form, #tutor-chat-form");
        if (form && !form.dataset.boundValidate) {
            form.dataset.boundValidate = "1";
            form.addEventListener("htmx:beforeRequest", function (evt) {
                const textVal = (input ? input.value : "").trim();
                const hasFile = fileInput && fileInput.files && fileInput.files.length > 0;
                if (!textVal && !hasFile) {
                    evt.preventDefault();
                }
            });
            form.addEventListener("htmx:responseError", function (evt) {
                let msg = "Failed to send message.";
                try {
                    const j = JSON.parse(evt.detail.xhr.responseText);
                    if (j.detail) msg = j.detail;
                } catch (_) {}
                showChatError(msg);
            });
        }
    }

    document.addEventListener("DOMContentLoaded", function () {
        window.scrollToBottom();
        bindComposerHandlers();
        setInterval(syncChatState, 4000);
    });

    document.addEventListener("htmx:afterSwap", function (evt) {
        if (evt.target && evt.target.id === "conversation-pane") {
            window.cancelVoiceRecording();
            window.scrollToBottom();
            bindComposerHandlers();
        }
    });
})();
