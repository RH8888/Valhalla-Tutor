/* Shared Chat Client: Viewport/Keyboard Sync, Grouping, Date Separators, Contextual Menu,
   Composer Edit Mode, Lightbox, In-Chat Search, Voice Recorder, and Unified Live Rendering */
(function () {
    "use strict";

    var SINGLE_TICK_SVG =
        '<svg fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 13l4 4L19 7"/></svg>';
    var DOUBLE_TICK_SVG =
        '<svg fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 12.5l4 4L14.5 8.5"/><path d="M8.5 12.5l4 4L21 7.5"/></svg>';
    var MENU_DOTS_SVG =
        '<svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<circle cx="12" cy="5" r="1.2"/><circle cx="12" cy="12" r="1.2"/><circle cx="12" cy="19" r="1.2"/></svg>';
    var MIC_SVG =
        '<svg class="w-3.5 h-3.5 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<path d="M12 1a3 3 0 00-3 3v8a3 3 0 006 0V4a3 3 0 00-3-3z"/><path d="M19 10v2a7 7 0 01-14 0v-2"/></svg>';
    var FILE_SVG =
        '<svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">' +
        '<path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>';
    var DOWNLOAD_SVG =
        '<svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>';
    var DOWNLOAD_SM_SVG =
        '<svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>';

    var GROUP_WINDOW_MS = 5 * 60 * 1000;
    var VOICE_SPEED_KEY = "valhalla_voice_speed";
    var ALLOWED_VOICE_SPEEDS = ["0.5", "1", "1.5", "2"];

    var mediaRecorder = null;
    var recordedChunks = [];
    var recordingStream = null;
    var recordingTimer = null;
    var recordingSeconds = 0;
    var recordingCancelled = false;

    var previewObjectUrl = null;
    var editingState = null; // { msgId, editUrl, originalText }
    var activeMenuMsgId = null;
    var menuOpenedAt = 0;
    var unseenBelowCount = 0;
    var olderScrollSnapshot = null; // { scrollHeight, scrollTop }
    var searchHits = [];
    var searchCursor = -1;
    var errorTimer = null;
    var toastTimer = null;
    var lastFailedSubmit = false;
    var syncTimerId = null;

    var finePointerMQ = window.matchMedia ? window.matchMedia("(hover: hover) and (pointer: fine)") : null;
    var mobileTutorMQ = window.matchMedia ? window.matchMedia("(max-width: 767px)") : null;

    function t(key, fallback) {
        if (typeof window.vt === "function") {
            var val = window.vt(key);
            if (val && val !== key) return val;
        }
        return fallback !== undefined ? fallback : key;
    }

    function isRtlPersian() {
        var h = document.documentElement;
        return Boolean(h && (h.getAttribute("lang") === "fa" || h.getAttribute("dir") === "rtl"));
    }

    function toPersianDigits(str) {
        return String(str).replace(/[0-9]/g, function (d) {
            return "۰۱۲۳۴۵۶۷۸۹"[Number(d)];
        });
    }

    function localizeDigits(str) {
        return isRtlPersian() ? toPersianDigits(str) : String(str);
    }

    function getCsrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.getAttribute("content")) return meta.getAttribute("content");
        var hidden = document.querySelector('#chat-form input[name="csrf_token"], #tutor-chat-form input[name="csrf_token"]');
        return hidden ? hidden.value || "" : "";
    }

    function formatBytes(bytes) {
        if (!bytes || bytes <= 0) return "";
        if (bytes < 1024) return bytes + " B";
        if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
        return (bytes / (1024 * 1024)).toFixed(1) + " MB";
    }

    function formatTimer(sec) {
        var m = String(Math.floor(sec / 60)).padStart(2, "0");
        var s = String(sec % 60).padStart(2, "0");
        return m + ":" + s;
    }

    function formatTimeOnly(isoStr) {
        try {
            var dt = new Date(isoStr);
            if (isNaN(dt.getTime())) return "";
            if (isRtlPersian()) {
                var hh = String(dt.getHours()).padStart(2, "0");
                var mm = String(dt.getMinutes()).padStart(2, "0");
                return toPersianDigits(hh + ":" + mm);
            }
            var h = dt.getHours();
            var ampm = h >= 12 ? "PM" : "AM";
            h = h % 12;
            if (h === 0) h = 12;
            var min = String(dt.getMinutes()).padStart(2, "0");
            return h + ":" + min + " " + ampm;
        } catch (_) {
            return "";
        }
    }

    function getDateKey(isoStr) {
        try {
            var dt = new Date(isoStr);
            if (isNaN(dt.getTime())) return "";
            var y = dt.getFullYear();
            var m = String(dt.getMonth() + 1).padStart(2, "0");
            var d = String(dt.getDate()).padStart(2, "0");
            return y + "-" + m + "-" + d;
        } catch (_) {
            return "";
        }
    }

    function getDateLabel(isoStr) {
        try {
            var dt = new Date(isoStr);
            if (isNaN(dt.getTime())) return "";
            var now = new Date();
            var key = getDateKey(isoStr);
            var todayKey = getDateKey(now.toISOString());
            var yest = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
            var yestKey = getDateKey(yest.toISOString());
            if (key === todayKey) return t("chat_today", isRtlPersian() ? "امروز" : "Today");
            if (key === yestKey) return t("chat_yesterday", isRtlPersian() ? "دیروز" : "Yesterday");
            if (isRtlPersian() && typeof Intl !== "undefined" && Intl.DateTimeFormat) {
                return new Intl.DateTimeFormat("fa-IR", { year: "numeric", month: "2-digit", day: "2-digit" }).format(dt);
            }
            if (typeof Intl !== "undefined" && Intl.DateTimeFormat) {
                return new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric" }).format(dt);
            }
            return key;
        } catch (_) {
            return "";
        }
    }

    function getContainer() {
        return document.getElementById("messages-container");
    }

    function getList() {
        return document.getElementById("messages-list");
    }

    function getShell() {
        return document.getElementById("chat-shell-root");
    }

    function showToast(msg) {
        var el = document.getElementById("chat-toast");
        if (!el || !msg) return;
        el.textContent = msg;
        el.classList.add("is-visible");
        clearTimeout(toastTimer);
        toastTimer = setTimeout(function () {
            el.classList.remove("is-visible");
        }, 1800);
    }

    function showChatError(msg, canRetry) {
        var errEl = document.getElementById("chat-error-banner");
        var txtEl = document.getElementById("chat-error-text");
        var retryBtn = document.getElementById("chat-retry-btn");
        if (!errEl || !txtEl) return;
        txtEl.textContent = msg || t("chat_send_failed", "Failed to send message");
        if (retryBtn) {
            retryBtn.classList.toggle("hidden", !canRetry);
        }
        errEl.classList.remove("hidden");
        clearTimeout(errorTimer);
        if (!canRetry) {
            errorTimer = setTimeout(function () {
                errEl.classList.add("hidden");
            }, 5000);
        }
    }

    function hideChatError() {
        var errEl = document.getElementById("chat-error-banner");
        var retryBtn = document.getElementById("chat-retry-btn");
        if (errEl) errEl.classList.add("hidden");
        if (retryBtn) retryBtn.classList.add("hidden");
        lastFailedSubmit = false;
    }

    /* ----------------------------------------------------------------------
       Visual Viewport / Virtual Keyboard Management
       ---------------------------------------------------------------------- */
    var studentViewportWidth = 0;
    var studentViewportHeight = 0;

    function updateViewportMetrics() {
        var shell = getShell();
        if (!shell) return;
        var vv = window.visualViewport;
        var wasNearBottom = isNearBottom();
        if (vv) {
            shell.style.setProperty("--chat-vv-height", Math.round(vv.height) + "px");
            shell.style.setProperty("--chat-vv-top", Math.round(vv.offsetTop) + "px");
            var layoutHeight = window.innerHeight;
            if (shell.classList.contains("vt-chat-shell-student") && window.innerWidth < 1024) {
                // With interactive-widget=resizes-content the keyboard shrinks
                // both viewports. Keep the pre-focus height until rotation or blur.
                var editing = shell.contains(document.activeElement) &&
                    document.activeElement.matches("textarea, input[type=search]");
                if (!editing || studentViewportWidth !== window.innerWidth) {
                    studentViewportWidth = window.innerWidth;
                    studentViewportHeight = layoutHeight;
                }
                layoutHeight = Math.max(layoutHeight, studentViewportHeight);
            }
            var kbOpen = (layoutHeight - vv.height) > 120;
            shell.classList.toggle("is-keyboard-open", kbOpen);
            if (kbOpen && wasNearBottom) {
                window.requestAnimationFrame(function () {
                    window.scrollToBottom();
                });
            }
        } else {
            shell.style.removeProperty("--chat-vv-height");
            shell.style.removeProperty("--chat-vv-top");
            shell.classList.remove("is-keyboard-open");
        }
    }

    function bindViewportListeners() {
        updateViewportMetrics();
        if (window.visualViewport) {
            window.visualViewport.addEventListener("resize", updateViewportMetrics);
            window.visualViewport.addEventListener("scroll", updateViewportMetrics);
        }
        window.addEventListener("resize", updateViewportMetrics);
        window.addEventListener("orientationchange", function () {
            setTimeout(updateViewportMetrics, 150);
        });
    }

    /* ----------------------------------------------------------------------
       Scroll Helpers & Jump-to-Latest Control
       ---------------------------------------------------------------------- */
    function isNearBottom(threshold) {
        var c = getContainer();
        if (!c) return true;
        var limit = threshold !== undefined ? threshold : 96;
        return (c.scrollHeight - c.scrollTop - c.clientHeight) <= limit;
    }

    function updateJumpButton() {
        var btn = document.getElementById("chat-jump-latest");
        var badge = document.getElementById("chat-jump-badge");
        var c = getContainer();
        if (!btn || !c) return;
        var distFromBottom = c.scrollHeight - c.scrollTop - c.clientHeight;
        var show = distFromBottom > 220 || unseenBelowCount > 0;
        btn.classList.toggle("hidden", !show);
        if (distFromBottom <= 60) {
            unseenBelowCount = 0;
        }
        if (badge) {
            if (unseenBelowCount > 0) {
                badge.textContent = localizeDigits(unseenBelowCount > 99 ? "99+" : String(unseenBelowCount));
                badge.classList.remove("hidden");
            } else {
                badge.textContent = "";
                badge.classList.add("hidden");
            }
        }
    }

    window.getLastMessageTime = function () {
        var rows = document.querySelectorAll("#messages-list [data-created-at]");
        if (rows.length > 0) {
            return rows[rows.length - 1].getAttribute("data-created-at") || "";
        }
        return "";
    };

    window.scrollToBottom = function (smooth) {
        var c = getContainer();
        if (!c) return;
        unseenBelowCount = 0;
        if (smooth) {
            c.scrollTo({ top: c.scrollHeight, behavior: "smooth" });
        } else {
            c.scrollTop = c.scrollHeight;
        }
        updateJumpButton();
    };

    window.removeEmptyState = function () {
        var empty = document.getElementById("empty-state");
        if (empty) empty.remove();
    };

    function bindScrollControls() {
        var c = getContainer();
        if (c && !c.dataset.vtScrollBound) {
            c.dataset.vtScrollBound = "1";
            c.addEventListener("scroll", updateJumpButton, { passive: true });
        }
        var jumpBtn = document.getElementById("chat-jump-latest");
        if (jumpBtn && !jumpBtn.dataset.vtBound) {
            jumpBtn.dataset.vtBound = "1";
            jumpBtn.addEventListener("click", function () {
                window.scrollToBottom(true);
            });
        }
        updateJumpButton();
    }

    /* ----------------------------------------------------------------------
       Date Separators & Consecutive Sender Grouping
       ---------------------------------------------------------------------- */
    window.syncMessageGrouping = function () {
        var list = getList();
        if (!list) return;

        // First move any loaded older message rows sitting inside #older-messages-slot into #messages-list
        var slot = document.getElementById("older-messages-slot");
        if (slot) {
            var olderRows = Array.from(slot.querySelectorAll("[data-msg-id]"));
            if (olderRows.length > 0) {
                var frag = document.createDocumentFragment();
                olderRows.forEach(function (row) {
                    var existing = list.querySelector('[data-msg-id="' + row.getAttribute("data-msg-id") + '"]');
                    if (existing) {
                        row.remove();
                    } else {
                        frag.appendChild(row);
                    }
                });
                list.insertBefore(frag, list.firstChild);
            }
        }

        // Remove existing date separators so we can rebuild deterministically with zero orphans
        list.querySelectorAll(".chat-date-sep").forEach(function (sep) {
            sep.remove();
        });

        var rows = Array.from(list.querySelectorAll("[data-msg-id]"));
        var prevDateKey = "";

        for (var i = 0; i < rows.length; i++) {
            var row = rows[i];
            var dk = row.getAttribute("data-date-key") || getDateKey(row.getAttribute("data-created-at") || "");
            var dl = row.getAttribute("data-date-label") || getDateLabel(row.getAttribute("data-created-at") || "");
            if (dk && dk !== prevDateKey) {
                var sep = document.createElement("div");
                sep.className = "chat-date-sep";
                sep.setAttribute("data-date-sep", dk);
                var span = document.createElement("span");
                span.textContent = dl || dk;
                sep.appendChild(span);
                list.insertBefore(sep, row);
                prevDateKey = dk;
            }
        }

        for (var j = 0; j < rows.length; j++) {
            var cur = rows[j];
            var prev = j > 0 ? rows[j - 1] : null;
            var next = j < rows.length - 1 ? rows[j + 1] : null;

            var curSender = cur.getAttribute("data-sender-id") || cur.getAttribute("data-is-own");
            var curDate = cur.getAttribute("data-date-key") || "";
            var curTs = Date.parse(cur.getAttribute("data-created-at") || "") || 0;

            var sameAsPrev = false;
            if (prev) {
                var prevSender = prev.getAttribute("data-sender-id") || prev.getAttribute("data-is-own");
                var prevDate = prev.getAttribute("data-date-key") || "";
                var prevTs = Date.parse(prev.getAttribute("data-created-at") || "") || 0;
                sameAsPrev = prevSender === curSender && prevDate === curDate && Math.abs(curTs - prevTs) <= GROUP_WINDOW_MS;
            }

            var sameAsNext = false;
            if (next) {
                var nextSender = next.getAttribute("data-sender-id") || next.getAttribute("data-is-own");
                var nextDate = next.getAttribute("data-date-key") || "";
                var nextTs = Date.parse(next.getAttribute("data-created-at") || "") || 0;
                sameAsNext = nextSender === curSender && nextDate === curDate && Math.abs(nextTs - curTs) <= GROUP_WINDOW_MS;
            }

            cur.classList.toggle("is-grouped", sameAsPrev);
            cur.classList.remove("is-group-single", "is-group-start", "is-group-mid", "is-group-end");
            if (!sameAsPrev && !sameAsNext) cur.classList.add("is-group-single");
            else if (!sameAsPrev && sameAsNext) cur.classList.add("is-group-start");
            else if (sameAsPrev && sameAsNext) cur.classList.add("is-group-mid");
            else cur.classList.add("is-group-end");
        }
    };

    /* ----------------------------------------------------------------------
       Composer State, Smart Mic/Send, Attachment Preview & Edit Mode
       ---------------------------------------------------------------------- */
    function syncComposerActionState() {
        var input = document.getElementById("message-content");
        var fileInput = document.getElementById("chat-file-input");
        var bar = document.querySelector(".chat-composer-bar");
        if (!bar) return;
        var hasText = Boolean(input && input.value.trim().length > 0);
        var hasFile = Boolean(fileInput && fileInput.files && fileInput.files.length > 0);
        bar.classList.toggle("has-input", hasText || hasFile || Boolean(editingState));
    }

    function autoResizeTextarea() {
        var input = document.getElementById("message-content");
        if (!input) return;
        input.style.height = "40px";
        input.style.height = Math.min(input.scrollHeight, 120) + "px";
        syncComposerActionState();
    }

    window.resetComposerTextarea = function () {
        var input = document.getElementById("message-content");
        if (input) {
            input.style.height = "40px";
        }
        syncComposerActionState();
    };

    window.clearChatAttachment = function () {
        var fileInput = document.getElementById("chat-file-input");
        var preview = document.getElementById("chat-file-preview");
        var nameEl = document.getElementById("chat-file-name");
        var sizeEl = document.getElementById("chat-file-size");
        var thumb = document.getElementById("chat-file-thumb");
        if (previewObjectUrl) {
            try { URL.revokeObjectURL(previewObjectUrl); } catch (_) {}
            previewObjectUrl = null;
        }
        if (fileInput) fileInput.value = "";
        if (thumb) {
            thumb.src = "";
            thumb.classList.add("hidden");
        }
        if (preview) preview.classList.add("hidden");
        if (nameEl) nameEl.textContent = "";
        if (sizeEl) sizeEl.textContent = "";
        syncComposerActionState();
    };

    function enterEditMode(msgEl) {
        if (!msgEl) return;
        var msgId = msgEl.getAttribute("data-msg-id");
        var editUrl = msgEl.getAttribute("data-edit-url");
        var input = document.getElementById("message-content");
        var banner = document.getElementById("chat-edit-banner");
        var preview = document.getElementById("chat-edit-preview");
        var sendIco = document.getElementById("chat-send-ico");
        var saveIco = document.getElementById("chat-save-ico");
        var attachBtn = document.getElementById("chat-attach-btn");
        if (!msgId || !editUrl || !input) return;

        var textEl = msgEl.querySelector(".msg-text");
        var rawText = textEl ? (textEl.getAttribute("data-raw-text") || textEl.textContent || "") : "";
        window.clearChatAttachment();
        window.cancelVoiceRecording();

        editingState = { msgId: msgId, editUrl: editUrl, originalText: rawText };
        input.value = rawText;
        if (preview) preview.textContent = rawText || t("file_attachment_label", "Attachment");
        if (banner) banner.classList.remove("hidden");
        if (sendIco) sendIco.classList.add("hidden");
        if (saveIco) saveIco.classList.remove("hidden");
        if (attachBtn) attachBtn.classList.add("hidden");
        autoResizeTextarea();
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
    }

    function exitEditMode(clearInput) {
        editingState = null;
        var input = document.getElementById("message-content");
        var banner = document.getElementById("chat-edit-banner");
        var sendIco = document.getElementById("chat-send-ico");
        var saveIco = document.getElementById("chat-save-ico");
        var attachBtn = document.getElementById("chat-attach-btn");
        if (banner) banner.classList.add("hidden");
        if (sendIco) sendIco.classList.remove("hidden");
        if (saveIco) saveIco.classList.add("hidden");
        if (attachBtn) attachBtn.classList.remove("hidden");
        if (clearInput !== false && input) {
            input.value = "";
            window.resetComposerTextarea();
        } else {
            syncComposerActionState();
        }
    }

    window.openMessageEdit = function (msgId) {
        enterEditMode(document.getElementById("msg-" + msgId));
    };

    window.cancelMessageEdit = function () {
        exitEditMode(true);
    };

    async function submitEditMode() {
        if (!editingState) return;
        var input = document.getElementById("message-content");
        var sendBtn = document.getElementById("chat-send-btn");
        var targetId = editingState.msgId;
        var url = editingState.editUrl;
        var newContent = input ? input.value : "";

        if (sendBtn) sendBtn.disabled = true;
        hideChatError();
        try {
            var fd = new FormData();
            fd.append("csrf_token", getCsrfToken());
            fd.append("content", newContent);
            var resp = await fetch(url, {
                method: "POST",
                headers: { "X-CSRF-Token": getCsrfToken() },
                body: fd,
            });
            if (!resp.ok) {
                var detail = t("chat_send_failed", "Failed to save changes.");
                try {
                    var j = await resp.json();
                    if (j.detail) detail = j.detail;
                } catch (_) {}
                showChatError(detail, false);
                return;
            }
            var html = await resp.text();
            var existing = document.getElementById("msg-" + targetId);
            if (existing && html.trim()) {
                var probe = document.createElement("div");
                probe.innerHTML = html.trim();
                var fresh = probe.firstElementChild;
                if (fresh) {
                    existing.replaceWith(fresh);
                    if (window.htmx) window.htmx.process(fresh);
                    window.syncMessageGrouping();
                    applyVoiceSpeedUI(getSavedVoiceSpeed());
                }
            }
            exitEditMode(true);
        } catch (_) {
            showChatError(t("chat_send_failed", "Network error while saving."), false);
        } finally {
            if (sendBtn) sendBtn.disabled = false;
        }
    }

    /* ----------------------------------------------------------------------
       Contextual Action Menu (Long-Press / Tap on Mobile, Menu Btn / Right-Click on Desktop)
       ---------------------------------------------------------------------- */
    function closeActionMenu() {
        var backdrop = document.getElementById("chat-action-backdrop");
        var confirmBox = document.getElementById("chat-act-confirm");
        var delBtn = document.getElementById("chat-act-delete");
        if (backdrop) backdrop.classList.add("hidden");
        if (confirmBox) confirmBox.classList.add("hidden");
        if (delBtn && activeMenuMsgId) {
            var msgEl = document.getElementById("msg-" + activeMenuMsgId);
            if (msgEl && msgEl.getAttribute("data-is-own") === "true") {
                delBtn.classList.remove("hidden");
            }
        }
        activeMenuMsgId = null;
    }

    function openActionMenu(msgEl, anchorRect) {
        if (!msgEl) return;
        var backdrop = document.getElementById("chat-action-backdrop");
        var menu = document.getElementById("chat-action-menu");
        var snippet = document.getElementById("chat-action-snippet");
        var copyBtn = document.getElementById("chat-act-copy");
        var dlLink = document.getElementById("chat-act-download");
        var editBtn = document.getElementById("chat-act-edit");
        var delBtn = document.getElementById("chat-act-delete");
        var confirmBox = document.getElementById("chat-act-confirm");
        if (!backdrop || !menu) return;

        activeMenuMsgId = msgEl.getAttribute("data-msg-id");
        menuOpenedAt = Date.now();
        var isOwn = msgEl.getAttribute("data-is-own") === "true";
        var textEl = msgEl.querySelector(".msg-text");
        var textVal = textEl ? (textEl.getAttribute("data-raw-text") || textEl.textContent || "").trim() : "";
        var dlUrl = msgEl.getAttribute("data-download-url");
        var dlName = msgEl.getAttribute("data-download-name") || "file";

        if (snippet) {
            snippet.textContent = textVal || dlName;
        }
        if (copyBtn) copyBtn.classList.toggle("hidden", !textVal);
        if (dlLink) {
            if (dlUrl) {
                dlLink.href = dlUrl;
                dlLink.setAttribute("download", dlName);
                dlLink.classList.remove("hidden");
            } else {
                dlLink.classList.add("hidden");
            }
        }
        if (editBtn) editBtn.classList.toggle("hidden", !isOwn);
        if (delBtn) delBtn.classList.toggle("hidden", !isOwn);
        if (confirmBox) confirmBox.classList.add("hidden");

        // Reset positioning before showing
        menu.style.top = "";
        menu.style.left = "";
        menu.style.right = "";
        backdrop.classList.remove("hidden");

        // Desktop floating popover positioning
        if (window.innerWidth >= 640 && anchorRect) {
            var mw = menu.offsetWidth || 220;
            var mh = menu.offsetHeight || 140;
            var top = anchorRect.bottom + 4;
            if (top + mh > window.innerHeight - 12) {
                top = Math.max(12, anchorRect.top - mh - 4);
            }
            var left = anchorRect.left;
            if (isRtlPersian()) {
                left = anchorRect.right - mw;
            }
            left = Math.max(12, Math.min(left, window.innerWidth - mw - 12));
            menu.style.top = Math.round(top) + "px";
            menu.style.left = Math.round(left) + "px";
        }
    }

    async function performDeleteActiveMessage() {
        if (!activeMenuMsgId) return;
        var msgId = activeMenuMsgId;
        var msgEl = document.getElementById("msg-" + msgId);
        var deleteUrl = msgEl ? msgEl.getAttribute("data-delete-url") : null;
        closeActionMenu();
        if (!msgEl || !deleteUrl) return;

        try {
            var fd = new FormData();
            fd.append("csrf_token", getCsrfToken());
            var resp = await fetch(deleteUrl, {
                method: "POST",
                headers: { "X-CSRF-Token": getCsrfToken() },
                body: fd,
            });
            if (!resp.ok) {
                showChatError(t("chat_send_failed", "Failed to delete message."), false);
                return;
            }
            msgEl.remove();
            if (editingState && editingState.msgId === msgId) {
                exitEditMode(true);
            }
            window.syncMessageGrouping();
        } catch (_) {
            showChatError(t("chat_send_failed", "Network error while deleting."), false);
        }
    }

    function copyTextFallback(text) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            return navigator.clipboard.writeText(text).then(function () {
                showToast(t("chat_copied", "Copied"));
            }).catch(function () {
                fallbackExecCopy(text);
            });
        }
        fallbackExecCopy(text);
    }

    function fallbackExecCopy(text) {
        try {
            var ta = document.createElement("textarea");
            ta.value = text;
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            document.body.appendChild(ta);
            ta.select();
            document.execCommand("copy");
            ta.remove();
            showToast(t("chat_copied", "Copied"));
        } catch (_) {}
    }

    function bindActionMenu() {
        if (document.body.dataset.vtChatMenuBound) return;
        document.body.dataset.vtChatMenuBound = "1";

        var backdrop = document.getElementById("chat-action-backdrop");
        if (backdrop) {
            backdrop.addEventListener("click", function (e) {
                if (e.target === backdrop && Date.now() - menuOpenedAt > 300) closeActionMenu();
            });
        }

        document.addEventListener("click", function (e) {
            var tgt = e.target;
            if (!tgt || !tgt.closest) return;

            var menuBtn = tgt.closest("[data-chat-menu-btn]");
            if (menuBtn) {
                e.stopPropagation();
                var id = menuBtn.getAttribute("data-chat-menu-btn");
                var row = document.getElementById("msg-" + id);
                if (row) openActionMenu(row, menuBtn.getBoundingClientRect());
                return;
            }

            if (tgt.closest("#chat-act-copy")) {
                var rowCopy = activeMenuMsgId ? document.getElementById("msg-" + activeMenuMsgId) : null;
                var txtNode = rowCopy ? rowCopy.querySelector(".msg-text") : null;
                var txt = txtNode ? (txtNode.getAttribute("data-raw-text") || txtNode.textContent || "") : "";
                closeActionMenu();
                if (txt) copyTextFallback(txt);
                return;
            }

            if (tgt.closest("#chat-act-download")) {
                closeActionMenu();
                return;
            }

            if (tgt.closest("#chat-act-edit")) {
                var rowEdit = activeMenuMsgId ? document.getElementById("msg-" + activeMenuMsgId) : null;
                closeActionMenu();
                if (rowEdit) enterEditMode(rowEdit);
                return;
            }

            if (tgt.closest("#chat-act-delete")) {
                var delBtn = document.getElementById("chat-act-delete");
                var confirmBox = document.getElementById("chat-act-confirm");
                if (delBtn) delBtn.classList.add("hidden");
                if (confirmBox) confirmBox.classList.remove("hidden");
                return;
            }

            if (tgt.closest("#chat-act-confirm-no")) {
                var delBtn2 = document.getElementById("chat-act-delete");
                var confirmBox2 = document.getElementById("chat-act-confirm");
                if (confirmBox2) confirmBox2.classList.add("hidden");
                if (delBtn2) delBtn2.classList.remove("hidden");
                return;
            }

            if (tgt.closest("#chat-act-confirm-yes")) {
                performDeleteActiveMessage();
                return;
            }

            var imgBtn = tgt.closest("[data-chat-lightbox]");
            if (imgBtn) {
                openLightbox(
                    imgBtn.getAttribute("data-chat-lightbox"),
                    imgBtn.getAttribute("data-chat-lightbox-dl"),
                    imgBtn.getAttribute("data-chat-lightbox-alt")
                );
                return;
            }

            if (tgt.closest("#chat-lightbox-close") || tgt.id === "chat-image-lightbox") {
                closeLightbox();
                return;
            }

            if (tgt.closest("#chat-edit-cancel")) {
                exitEditMode(true);
                return;
            }

            if (tgt.closest("#chat-retry-btn")) {
                var form = document.querySelector("#chat-form, #tutor-chat-form");
                if (form && lastFailedSubmit) {
                    hideChatError();
                    form.requestSubmit();
                }
            }
        });

        // Desktop right-click menu on message bubble
        document.addEventListener("contextmenu", function (e) {
            var bubble = e.target && e.target.closest ? e.target.closest(".chat-bubble") : null;
            if (!bubble) return;
            if (e.target.closest("a, button, audio, input, textarea")) return;
            var sel = window.getSelection ? String(window.getSelection()) : "";
            if (sel && sel.trim().length > 0) return;
            var row = bubble.closest("[data-msg-id]");
            if (!row) return;
            e.preventDefault();
            openActionMenu(row, {
                left: e.clientX,
                right: e.clientX,
                top: e.clientY,
                bottom: e.clientY,
            });
        });

        // Mobile touch long-press (cancels on scroll movement)
        var pressTimer = null;
        var startX = 0;
        var startY = 0;
        var longPressed = false;

        document.addEventListener("touchstart", function (e) {
            longPressed = false;
            var bubble = e.target && e.target.closest ? e.target.closest(".chat-bubble") : null;
            if (!bubble || e.target.closest("a, button, audio, input, textarea")) return;
            var row = bubble.closest("[data-msg-id]");
            if (!row || !e.touches || !e.touches[0]) return;
            startX = e.touches[0].clientX;
            startY = e.touches[0].clientY;
            clearTimeout(pressTimer);
            pressTimer = setTimeout(function () {
                longPressed = true;
                openActionMenu(row, bubble.getBoundingClientRect());
            }, 420);
        }, { passive: true });

        document.addEventListener("touchmove", function (e) {
            if (!pressTimer || !e.touches || !e.touches[0]) return;
            if (Math.abs(e.touches[0].clientX - startX) > 10 || Math.abs(e.touches[0].clientY - startY) > 10) {
                clearTimeout(pressTimer);
                pressTimer = null;
            }
        }, { passive: true });

        document.addEventListener("touchend", function () {
            clearTimeout(pressTimer);
            pressTimer = null;
            if (longPressed) {
                longPressed = false;
            }
        }, { passive: true });

        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape") {
                var lb = document.getElementById("chat-image-lightbox");
                if (lb && !lb.classList.contains("hidden")) {
                    closeLightbox();
                } else {
                    var ab = document.getElementById("chat-action-backdrop");
                    if (ab && !ab.classList.contains("hidden")) {
                        closeActionMenu();
                    } else if (editingState) {
                        exitEditMode(true);
                    }
                }
            }
        });
    }

    /* ----------------------------------------------------------------------
       Image Lightbox
       ---------------------------------------------------------------------- */
    function openLightbox(src, dlUrl, alt) {
        var lb = document.getElementById("chat-image-lightbox");
        var img = document.getElementById("chat-lightbox-img");
        var dl = document.getElementById("chat-lightbox-dl");
        if (!lb || !img || !src) return;
        img.src = src;
        img.alt = alt || "";
        if (dl) dl.href = dlUrl || src;
        lb.classList.remove("hidden");
    }

    function closeLightbox() {
        var lb = document.getElementById("chat-image-lightbox");
        var img = document.getElementById("chat-lightbox-img");
        if (lb) lb.classList.add("hidden");
        if (img) img.src = "";
    }

    /* ----------------------------------------------------------------------
       In-Chat Search (Loaded Messages)
       ---------------------------------------------------------------------- */
    function clearSearchHighlights() {
        var list = getList();
        if (list) {
            list.querySelectorAll("[data-msg-id].is-search-hit, [data-msg-id].is-search-active").forEach(function (el) {
                el.classList.remove("is-search-hit", "is-search-active");
            });
            list.querySelectorAll(".msg-text[data-raw-text]").forEach(function (el) {
                el.textContent = el.getAttribute("data-raw-text");
                el.removeAttribute("data-raw-text");
            });
        }
        searchHits = [];
        searchCursor = -1;
        var cnt = document.getElementById("chat-search-count");
        if (cnt) cnt.textContent = "";
    }

    function focusSearchHit(index) {
        if (searchHits.length === 0) return;
        searchHits.forEach(function (el) { el.classList.remove("is-search-active"); });
        searchCursor = ((index % searchHits.length) + searchHits.length) % searchHits.length;
        var target = searchHits[searchCursor];
        target.classList.add("is-search-active");
        target.scrollIntoView({ behavior: "smooth", block: "center" });
        var cnt = document.getElementById("chat-search-count");
        if (cnt) {
            cnt.textContent = localizeDigits((searchCursor + 1) + " / " + searchHits.length);
        }
    }

    function runInChatSearch(query) {
        clearSearchHighlights();
        var q = (query || "").trim().toLowerCase();
        if (!q) return;
        var list = getList();
        if (!list) return;

        list.querySelectorAll("[data-msg-id]").forEach(function (row) {
            var textEl = row.querySelector(".msg-text");
            if (!textEl || textEl.classList.contains("hidden")) return;
            var raw = textEl.textContent || "";
            var lower = raw.toLowerCase();
            if (lower.indexOf(q) === -1) return;

            textEl.setAttribute("data-raw-text", raw);
            var frag = document.createDocumentFragment();
            var pos = 0;
            var idx = lower.indexOf(q, pos);
            while (idx !== -1) {
                if (idx > pos) frag.appendChild(document.createTextNode(raw.slice(pos, idx)));
                var mark = document.createElement("mark");
                mark.className = "chat-search-mark";
                mark.textContent = raw.slice(idx, idx + q.length);
                frag.appendChild(mark);
                pos = idx + q.length;
                idx = lower.indexOf(q, pos);
            }
            if (pos < raw.length) frag.appendChild(document.createTextNode(raw.slice(pos)));
            textEl.replaceChildren(frag);

            row.classList.add("is-search-hit");
            searchHits.push(row);
        });

        if (searchHits.length === 0) {
            var cnt = document.getElementById("chat-search-count");
            if (cnt) cnt.textContent = t("chat_search_no_matches", "No matches");
        } else {
            focusSearchHit(searchHits.length - 1);
        }
    }

    function bindSearchControls() {
        var toggle = document.getElementById("chat-search-toggle");
        var bar = document.getElementById("chat-search-bar");
        var input = document.getElementById("chat-search-input");
        var closeBtn = document.getElementById("chat-search-close");
        var prevBtn = document.getElementById("chat-search-prev");
        var nextBtn = document.getElementById("chat-search-next");

        if (toggle && bar && !toggle.dataset.vtBound) {
            toggle.dataset.vtBound = "1";
            toggle.addEventListener("click", function () {
                var willOpen = bar.classList.contains("hidden");
                bar.classList.toggle("hidden", !willOpen);
                toggle.setAttribute("aria-expanded", willOpen ? "true" : "false");
                if (willOpen && input) {
                    input.focus();
                } else {
                    if (input) input.value = "";
                    clearSearchHighlights();
                }
            });
        }
        if (input && !input.dataset.vtBound) {
            input.dataset.vtBound = "1";
            input.addEventListener("input", function () {
                runInChatSearch(input.value);
            });
            input.addEventListener("keydown", function (e) {
                if (e.key === "Enter") {
                    e.preventDefault();
                    focusSearchHit(e.shiftKey ? searchCursor + 1 : searchCursor - 1);
                } else if (e.key === "Escape") {
                    bar.classList.add("hidden");
                    toggle.setAttribute("aria-expanded", "false");
                    input.value = "";
                    clearSearchHighlights();
                }
            });
        }
        if (closeBtn && bar && !closeBtn.dataset.vtBound) {
            closeBtn.dataset.vtBound = "1";
            closeBtn.addEventListener("click", function () {
                bar.classList.add("hidden");
                if (toggle) toggle.setAttribute("aria-expanded", "false");
                if (input) input.value = "";
                clearSearchHighlights();
            });
        }
        if (prevBtn && !prevBtn.dataset.vtBound) {
            prevBtn.dataset.vtBound = "1";
            prevBtn.addEventListener("click", function () {
                focusSearchHit(searchCursor - 1);
            });
        }
        if (nextBtn && !nextBtn.dataset.vtBound) {
            nextBtn.dataset.vtBound = "1";
            nextBtn.addEventListener("click", function () {
                focusSearchHit(searchCursor + 1);
            });
        }
    }

    /* ----------------------------------------------------------------------
       Tutor Mobile List <-> Thread Navigation
       ---------------------------------------------------------------------- */
    function setTutorThreadOpen(open) {
        var shell = getShell();
        if (!shell || !shell.classList.contains("vt-chat-shell-split")) return;
        shell.classList.toggle("is-thread-open", Boolean(open));
        document.documentElement.classList.toggle("vt-chat-immersed", Boolean(open));
        document.body.classList.toggle("vt-chat-immersed", Boolean(open));
        updateViewportMetrics();
    }

    function bindTutorNavigation() {
        if (document.body.dataset.vtTutorNavBound) return;
        document.body.dataset.vtTutorNavBound = "1";

        document.addEventListener("click", function (e) {
            var tgt = e.target;
            if (!tgt || !tgt.closest) return;

            var convItem = tgt.closest("[data-chat-conv-item]");
            if (convItem) {
                document.querySelectorAll("[data-chat-conv-item].is-active").forEach(function (el) {
                    el.classList.remove("is-active");
                });
                convItem.classList.add("is-active");
                if (mobileTutorMQ && mobileTutorMQ.matches) {
                    setTutorThreadOpen(true);
                }
                return;
            }

            var backBtn = tgt.closest("[data-chat-back-list]");
            if (backBtn && mobileTutorMQ && mobileTutorMQ.matches && getShell() && getShell().classList.contains("vt-chat-shell-split")) {
                e.preventDefault();
                window.cancelVoiceRecording();
                exitEditMode(true);
                setTutorThreadOpen(false);
                if (window.history && window.history.pushState) {
                    window.history.pushState({ chatList: true }, "", "/tutor/messages");
                }
            }
        });

        window.addEventListener("popstate", function () {
            var shell = getShell();
            if (!shell || !shell.classList.contains("vt-chat-shell-split")) return;
            var hasStudentParam = /[?&]student_id=/.test(window.location.search || "");
            setTutorThreadOpen(hasStudentParam);
        });
    }

    /* ----------------------------------------------------------------------
       Voice Recording
       ---------------------------------------------------------------------- */
    function stopRecordingCleanup() {
        if (recordingTimer) {
            clearInterval(recordingTimer);
            recordingTimer = null;
        }
        if (recordingStream) {
            recordingStream.getTracks().forEach(function (tObj) { tObj.stop(); });
            recordingStream = null;
        }
        var recBar = document.getElementById("voice-recording-bar");
        var composerRow = document.getElementById("chat-composer-row");
        if (recBar) recBar.classList.add("hidden");
        if (composerRow) composerRow.classList.remove("hidden");
    }

    function pickSupportedAudioMime() {
        if (typeof MediaRecorder === "undefined") return { mime: "", ext: "webm" };
        var candidates = [
            { mime: "audio/webm;codecs=opus", ext: "webm" },
            { mime: "audio/webm", ext: "webm" },
            { mime: "audio/ogg;codecs=opus", ext: "ogg" },
            { mime: "audio/ogg", ext: "ogg" },
            { mime: "audio/mp4", ext: "m4a" },
        ];
        for (var i = 0; i < candidates.length; i++) {
            if (MediaRecorder.isTypeSupported(candidates[i].mime)) return candidates[i];
        }
        return { mime: "", ext: "webm" };
    }

    window.startVoiceRecording = async function () {
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") {
            showChatError(t("chat_mic_unsupported", "Voice recording is not supported in this browser."), false);
            return;
        }
        if (mediaRecorder && mediaRecorder.state === "recording") return;

        try {
            recordingStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        } catch (_) {
            showChatError(t("chat_mic_denied", "Microphone permission denied or unavailable."), false);
            return;
        }

        var picked = pickSupportedAudioMime();
        recordedChunks = [];
        recordingCancelled = false;
        recordingSeconds = 0;

        try {
            mediaRecorder = picked.mime
                ? new MediaRecorder(recordingStream, { mimeType: picked.mime })
                : new MediaRecorder(recordingStream);
        } catch (_) {
            mediaRecorder = new MediaRecorder(recordingStream);
        }

        mediaRecorder.ondataavailable = function (ev) {
            if (ev.data && ev.data.size > 0) recordedChunks.push(ev.data);
        };

        mediaRecorder.onstop = async function () {
            var wasCancelled = recordingCancelled;
            var duration = Math.max(1, recordingSeconds);
            var rawMime = (mediaRecorder && mediaRecorder.mimeType) || picked.mime || "audio/webm";
            var ext = rawMime.indexOf("ogg") !== -1 ? "ogg" : rawMime.indexOf("mp4") !== -1 ? "m4a" : "webm";
            stopRecordingCleanup();
            mediaRecorder = null;

            if (wasCancelled || recordedChunks.length === 0) {
                recordedChunks = [];
                return;
            }

            var blob = new Blob(recordedChunks, { type: rawMime });
            recordedChunks = [];
            if (blob.size === 0) return;

            var form = document.querySelector("#chat-form, #tutor-chat-form");
            if (!form) return;
            var postUrl = form.getAttribute("hx-post") || form.getAttribute("action");
            if (!postUrl) return;

            var fd = new FormData();
            fd.append("csrf_token", getCsrfToken());
            fd.append("attachment_kind", "voice");
            fd.append("voice_duration_seconds", String(duration));
            fd.append("attachment", blob, "voice_" + Date.now() + "." + ext);

            var contentInput = document.getElementById("message-content");
            if (contentInput && contentInput.value.trim()) {
                fd.append("content", contentInput.value.trim());
            }

            try {
                var resp = await fetch(postUrl, {
                    method: "POST",
                    headers: { "X-CSRF-Token": getCsrfToken() },
                    body: fd,
                });
                if (!resp.ok) {
                    var msg = t("chat_voice_send_failed", "Failed to send voice message.");
                    try {
                        var j = await resp.json();
                        if (j.detail) msg = j.detail;
                    } catch (_) {}
                    showChatError(msg, false);
                    return;
                }
                var html = await resp.text();
                var listEl = getList();
                if (listEl && html.trim()) {
                    if (typeof window.vtRemoveDuplicateMessages === "function") {
                        window.vtRemoveDuplicateMessages(html);
                    }
                    listEl.insertAdjacentHTML("beforeend", html);
                    if (window.htmx) window.htmx.process(listEl);
                    if (contentInput) {
                        contentInput.value = "";
                        window.resetComposerTextarea();
                    }
                    window.removeEmptyState();
                    window.syncMessageGrouping();
                    applyVoiceSpeedUI(getSavedVoiceSpeed());
                    window.scrollToBottom();
                }
            } catch (_) {
                showChatError(t("chat_voice_network_error", "Network error while sending voice message."), false);
            }
        };

        var recBar = document.getElementById("voice-recording-bar");
        var composerRow = document.getElementById("chat-composer-row");
        var timerEl = document.getElementById("voice-recording-timer");
        if (composerRow) composerRow.classList.add("hidden");
        if (recBar) recBar.classList.remove("hidden");
        if (timerEl) timerEl.textContent = "00:00";

        mediaRecorder.start(250);
        recordingTimer = setInterval(function () {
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

    /* ----------------------------------------------------------------------
       Unified Live Message Renderer (Parity with message_bubble.html)
       ---------------------------------------------------------------------- */
    window.vtAppendLiveMessage = function (msg, currentUserId) {
        if (!msg || !msg.id) return;
        if (document.getElementById("msg-" + msg.id)) return;
        var list = getList();
        if (!list) return;

        var isOwn = currentUserId && String(msg.sender_id) === String(currentUserId);
        if (isOwn) {
            var activeForm = document.querySelector("#chat-form.htmx-request, #tutor-chat-form.htmx-request");
            if (activeForm) return;
        }

        var wasNearBottom = isNearBottom();
        window.removeEmptyState();

        var cfg = document.getElementById("chat-sync-config");
        var role = cfg ? cfg.getAttribute("data-user-role") : "STUDENT";
        var prefix = role === "STUDENT" ? "/student/chat" : "/tutor/messages";
        var attUrl = prefix + "/attachments/" + msg.id;
        var attDlUrl = attUrl + "?download=1";
        var createdIso = msg.created_at || new Date().toISOString();
        var hasMedia = Boolean(msg.attachment_kind || msg.attachment_name);

        var row = document.createElement("div");
        row.id = "msg-" + msg.id;
        row.setAttribute("data-msg-id", msg.id);
        row.setAttribute("data-sender-id", msg.sender_id || "");
        row.setAttribute("data-is-own", isOwn ? "true" : "false");
        row.setAttribute("data-is-read", msg.is_read ? "true" : "false");
        row.setAttribute("data-created-at", createdIso);
        row.setAttribute("data-date-key", getDateKey(createdIso));
        row.setAttribute("data-date-label", getDateLabel(createdIso));
        row.setAttribute("data-has-attachment", hasMedia ? "true" : "false");
        if (hasMedia) {
            row.setAttribute("data-download-url", attDlUrl);
            row.setAttribute("data-download-name", msg.attachment_name || "file");
        }
        if (isOwn) {
            row.setAttribute("data-edit-url", prefix + "/messages/" + msg.id + "/edit");
            row.setAttribute("data-delete-url", prefix + "/messages/" + msg.id + "/delete");
        }
        row.className = "chat-row is-group-single " + (isOwn ? "is-own" : "is-other");

        var bubble = document.createElement("div");
        bubble.className = "chat-bubble " + (isOwn ? "is-own" : "is-other") + (hasMedia ? " has-media" : "");

        if (hasMedia) {
            if (msg.attachment_kind === "image") {
                var imgBtn = document.createElement("button");
                imgBtn.type = "button";
                imgBtn.className = "chat-img-btn";
                imgBtn.setAttribute("data-chat-lightbox", attUrl);
                imgBtn.setAttribute("data-chat-lightbox-dl", attDlUrl);
                imgBtn.setAttribute("data-chat-lightbox-alt", msg.attachment_name || "image");
                var img = document.createElement("img");
                img.src = attUrl;
                img.alt = msg.attachment_name || "image";
                img.loading = "lazy";
                imgBtn.appendChild(img);
                bubble.appendChild(imgBtn);
            } else if (msg.attachment_kind === "voice") {
                var vbox = document.createElement("div");
                vbox.className = "chat-voice-box";
                var vhead = document.createElement("div");
                vhead.className = "chat-voice-head";
                var vlbl = document.createElement("span");
                vlbl.className = "chat-voice-label";
                vlbl.innerHTML = MIC_SVG + "<span></span>";
                vlbl.lastChild.textContent = t("voice_message_label", "Voice message");
                vhead.appendChild(vlbl);
                var vctrls = document.createElement("div");
                vctrls.className = "chat-voice-controls";
                if (msg.voice_duration_seconds) {
                    var durSpan = document.createElement("span");
                    durSpan.className = "tnum";
                    durSpan.textContent = formatTimer(Number(msg.voice_duration_seconds) || 0);
                    vctrls.appendChild(durSpan);
                }
                var vdl = document.createElement("a");
                vdl.href = attDlUrl;
                vdl.setAttribute("download", msg.attachment_name || "voice");
                vdl.className = "chat-voice-dl";
                vdl.innerHTML = DOWNLOAD_SM_SVG;
                vctrls.appendChild(vdl);
                vhead.appendChild(vctrls);
                vbox.appendChild(vhead);

                var audio = document.createElement("audio");
                audio.controls = true;
                audio.preload = "metadata";
                audio.src = attUrl;
                audio.className = "vt-voice-audio chat-voice-audio";
                vbox.appendChild(audio);

                var speeds = document.createElement("div");
                speeds.className = "vt-voice-speeds chat-voice-speeds bidi-ltr";
                speeds.dir = "ltr";
                var savedSpeed = getSavedVoiceSpeed();
                ALLOWED_VOICE_SPEEDS.forEach(function (rv) {
                    var sbtn = document.createElement("button");
                    sbtn.type = "button";
                    sbtn.setAttribute("data-vt-speed", rv);
                    sbtn.setAttribute("data-own", isOwn ? "true" : "false");
                    sbtn.className = "vt-voice-speed-btn" + (rv === savedSpeed ? " is-active" : "");
                    sbtn.textContent = rv + "x";
                    speeds.appendChild(sbtn);
                });
                vbox.appendChild(speeds);
                bubble.appendChild(vbox);
            } else {
                var card = document.createElement("a");
                card.href = attDlUrl;
                card.setAttribute("download", msg.attachment_name || "file");
                card.className = "chat-file-card";
                var fico = document.createElement("span");
                fico.className = "chat-file-ico";
                fico.innerHTML = FILE_SVG;
                var fmeta = document.createElement("div");
                fmeta.className = "chat-file-meta";
                var fname = document.createElement("div");
                fname.className = "chat-file-name bidi-auto";
                fname.textContent = msg.attachment_name || t("file_attachment_label", "Attachment");
                fmeta.appendChild(fname);
                if (msg.attachment_size) {
                    var fsize = document.createElement("div");
                    fsize.className = "chat-file-size bidi-ltr";
                    fsize.dir = "ltr";
                    fsize.textContent = formatBytes(msg.attachment_size);
                    fmeta.appendChild(fsize);
                }
                var fdl = document.createElement("span");
                fdl.className = "chat-file-dl";
                fdl.innerHTML = DOWNLOAD_SVG;
                card.appendChild(fico);
                card.appendChild(fmeta);
                card.appendChild(fdl);
                bubble.appendChild(card);
            }
        }

        var textRow = document.createElement("div");
        textRow.className = "chat-text-row";
        var textDiv = document.createElement("div");
        textDiv.className = "chat-msg-text msg-text whitespace-pre-wrap break-words select-text bidi-auto" + (msg.content ? "" : " hidden");
        textDiv.textContent = msg.content || "";
        textRow.appendChild(textDiv);

        var meta = document.createElement("span");
        meta.className = "chat-meta";
        var editedBadge = document.createElement("span");
        editedBadge.className = "msg-edited-badge chat-edited-badge hidden";
        editedBadge.textContent = t("edited", "edited");
        meta.appendChild(editedBadge);
        var timeEl = document.createElement("time");
        timeEl.setAttribute("datetime", createdIso);
        timeEl.textContent = formatTimeOnly(createdIso);
        meta.appendChild(timeEl);
        if (isOwn) {
            var tick = document.createElement("span");
            tick.className = "msg-tick chat-tick " + (msg.is_read ? "is-read" : "is-sent");
            tick.innerHTML = msg.is_read ? DOUBLE_TICK_SVG : SINGLE_TICK_SVG;
            meta.appendChild(tick);
        }
        textRow.appendChild(meta);
        bubble.appendChild(textRow);

        var menuBtn = document.createElement("button");
        menuBtn.type = "button";
        menuBtn.className = "chat-row-menu-btn";
        menuBtn.setAttribute("data-chat-menu-btn", msg.id);
        menuBtn.setAttribute("aria-label", t("chat_actions_label", "Message actions"));
        menuBtn.innerHTML = MENU_DOTS_SVG;

        row.appendChild(bubble);
        row.appendChild(menuBtn);
        list.appendChild(row);

        window.syncMessageGrouping();
        applyVoiceSpeedUI(getSavedVoiceSpeed());
        if (wasNearBottom || isOwn) {
            window.scrollToBottom();
        } else {
            unseenBelowCount += 1;
            updateJumpButton();
        }
    };

    /* ----------------------------------------------------------------------
       Read-Receipt, Edit & Deletion Sync Polling
       ---------------------------------------------------------------------- */
    async function syncChatState() {
        if (document.hidden || (typeof navigator !== "undefined" && navigator.onLine === false)) return;
        var syncCfg = document.getElementById("chat-sync-config");
        if (!syncCfg) return;
        var syncUrl = syncCfg.getAttribute("data-sync-url");
        if (!syncUrl) return;

        var msgEls = Array.from(document.querySelectorAll("#messages-list [data-msg-id]")).slice(-80);
        if (msgEls.length === 0) return;
        var ids = msgEls.map(function (el) { return el.getAttribute("data-msg-id"); }).filter(Boolean);
        if (ids.length === 0) return;

        try {
            var resp = await fetch(syncUrl + "?ids=" + encodeURIComponent(ids.join(",")), {
                headers: { Accept: "application/json" },
            });
            if (!resp.ok) return;
            var data = await resp.json();

            var existingSet = new Set(data.existing_ids || []);
            var readSet = new Set(data.read_ids || []);
            var editedMap = data.edited || {};
            var changed = false;

            for (var i = 0; i < msgEls.length; i++) {
                var el = msgEls[i];
                var id = el.getAttribute("data-msg-id");
                if (!id) continue;

                if (!existingSet.has(id)) {
                    el.remove();
                    changed = true;
                    continue;
                }

                if (readSet.has(id) && el.getAttribute("data-is-read") !== "true") {
                    el.setAttribute("data-is-read", "true");
                    var tickSlot = el.querySelector(".msg-tick");
                    if (tickSlot) {
                        tickSlot.className = "msg-tick chat-tick is-read";
                        tickSlot.innerHTML = DOUBLE_TICK_SVG;
                    }
                }

                if (editedMap[id] && (!editingState || editingState.msgId !== id)) {
                    var textEl = el.querySelector(".msg-text");
                    if (textEl) {
                        textEl.textContent = editedMap[id].content;
                        textEl.classList.toggle("hidden", !editedMap[id].content);
                    }
                    var badge = el.querySelector(".msg-edited-badge");
                    if (badge) badge.classList.remove("hidden");
                }
            }
            if (changed) window.syncMessageGrouping();
        } catch (_) {}
    }

    /* ----------------------------------------------------------------------
       Connection Status Banner
       ---------------------------------------------------------------------- */
    function setConnectionStatus(state) {
        var el = document.getElementById("chat-connection-banner");
        if (!el) return;
        if (state === "offline") {
            el.textContent = t("chat_offline", "You are offline");
            el.classList.remove("hidden");
        } else if (state === "reconnecting") {
            el.textContent = t("chat_reconnecting", "Reconnecting...");
            el.classList.remove("hidden");
        } else {
            el.textContent = "";
            el.classList.add("hidden");
        }
    }

    function bindConnectionListeners() {
        if (document.body.dataset.vtConnBound) return;
        document.body.dataset.vtConnBound = "1";
        var leavingPage = false;
        var reconnecting = false;
        var reconnectBannerTimer = null;

        function syncReconnectBanner() {
            clearTimeout(reconnectBannerTimer);
            // Navigation can close the socket while the outgoing chat is still visible.
            if (!reconnecting || leavingPage || document.hidden) return;
            reconnectBannerTimer = setTimeout(function () {
                setConnectionStatus("reconnecting");
            }, 500);
        }

        function updateStatus(state) {
            reconnecting = state === "reconnecting";
            syncReconnectBanner();
            if (!reconnecting) setConnectionStatus(state);
        }

        function onLeave() {
            leavingPage = true;
            clearTimeout(reconnectBannerTimer);
        }
        window.addEventListener("beforeunload", onLeave);
        window.addEventListener("pagehide", onLeave);
        window.addEventListener("pageshow", function () {
            leavingPage = false;
            syncReconnectBanner();
        });
        document.addEventListener("visibilitychange", syncReconnectBanner);
        window.addEventListener("offline", function () { updateStatus("offline"); });
        window.addEventListener("online", function () { updateStatus("connected"); });
        window.addEventListener("vt:ws-state", function (e) {
            var st = e && e.detail ? e.detail.state : "connected";
            if (typeof navigator !== "undefined" && navigator.onLine === false) {
                updateStatus("offline");
            } else {
                updateStatus(st);
            }
        });
    }

    /* ----------------------------------------------------------------------
       Composer Form Binding
       ---------------------------------------------------------------------- */
    function bindComposerHandlers() {
        var input = document.getElementById("message-content");
        if (input && !input.dataset.boundEnter) {
            input.dataset.boundEnter = "1";
            input.addEventListener("input", autoResizeTextarea);
            input.addEventListener("keydown", function (e) {
                if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
                    // Only Enter-to-send on desktop fine-pointer devices; mobile Enter inserts a newline.
                    var isDesktopPointer = finePointerMQ ? finePointerMQ.matches : (window.innerWidth >= 1024);
                    if (!isDesktopPointer) return;
                    e.preventDefault();
                    if (editingState) {
                        submitEditMode();
                        return;
                    }
                    var fileInput = document.getElementById("chat-file-input");
                    var hasFile = fileInput && fileInput.files && fileInput.files.length > 0;
                    if (this.value.trim().length > 0 || hasFile) {
                        this.form.requestSubmit();
                    }
                }
            });
            autoResizeTextarea();
        }

        var fileInput = document.getElementById("chat-file-input");
        if (fileInput && !fileInput.dataset.boundChange) {
            fileInput.dataset.boundChange = "1";
            fileInput.addEventListener("change", function () {
                var preview = document.getElementById("chat-file-preview");
                var nameEl = document.getElementById("chat-file-name");
                var sizeEl = document.getElementById("chat-file-size");
                var thumb = document.getElementById("chat-file-thumb");
                if (previewObjectUrl) {
                    try { URL.revokeObjectURL(previewObjectUrl); } catch (_) {}
                    previewObjectUrl = null;
                }
                if (this.files && this.files.length > 0) {
                    var f = this.files[0];
                    if (nameEl) nameEl.textContent = f.name;
                    if (sizeEl) sizeEl.textContent = formatBytes(f.size);
                    if (thumb && f.type && f.type.indexOf("image/") === 0) {
                        previewObjectUrl = URL.createObjectURL(f);
                        thumb.src = previewObjectUrl;
                        thumb.classList.remove("hidden");
                    } else if (thumb) {
                        thumb.src = "";
                        thumb.classList.add("hidden");
                    }
                    if (preview) preview.classList.remove("hidden");
                } else {
                    window.clearChatAttachment();
                }
                syncComposerActionState();
            });
        }

        var form = document.querySelector("#chat-form, #tutor-chat-form");
        if (form && !form.dataset.boundValidate) {
            form.dataset.boundValidate = "1";
            form.addEventListener("submit", function (evt) {
                if (editingState) {
                    evt.preventDefault();
                    evt.stopImmediatePropagation();
                    submitEditMode();
                }
            }, true);

            form.addEventListener("htmx:beforeRequest", function (evt) {
                if (editingState) {
                    evt.preventDefault();
                    return;
                }
                var textVal = (input ? input.value : "").trim();
                var hasFile = fileInput && fileInput.files && fileInput.files.length > 0;
                if (!textVal && !hasFile) {
                    evt.preventDefault();
                    return;
                }
                var sendBtn = document.getElementById("chat-send-btn");
                if (sendBtn) sendBtn.disabled = true;
            });

            form.addEventListener("htmx:responseError", function (evt) {
                var sendBtn = document.getElementById("chat-send-btn");
                if (sendBtn) sendBtn.disabled = false;
                lastFailedSubmit = true;
                var msg = t("chat_send_failed", "Failed to send message");
                try {
                    var j = JSON.parse(evt.detail.xhr.responseText);
                    if (j.detail) msg = j.detail;
                } catch (_) {}
                showChatError(msg, true);
            });

            form.addEventListener("htmx:sendError", function () {
                var sendBtn = document.getElementById("chat-send-btn");
                if (sendBtn) sendBtn.disabled = false;
                lastFailedSubmit = true;
                showChatError(t("chat_send_failed", "Failed to send message"), true);
            });
        }

        if (form && form.hasAttribute("data-vt-chat-composer") && !form.dataset.vtComposerBound) {
            form.dataset.vtComposerBound = "1";
            form.addEventListener("htmx:afterRequest", function (evt) {
                var sendBtn = document.getElementById("chat-send-btn");
                if (sendBtn) sendBtn.disabled = false;
                if (evt.detail && evt.detail.successful) {
                    hideChatError();
                    form.reset();
                    window.resetComposerTextarea();
                    window.clearChatAttachment();
                    window.removeEmptyState();
                    window.syncMessageGrouping();
                    applyVoiceSpeedUI(getSavedVoiceSpeed());
                    window.scrollToBottom();
                }
            });
        }
    }

    /* ----------------------------------------------------------------------
       HTMX Poller & Older-Messages Scroll Preservation
       ---------------------------------------------------------------------- */
    document.addEventListener("htmx:configRequest", function (evt) {
        var target = evt.target;
        if (target && target.hasAttribute && target.hasAttribute("data-vt-chat-poller")) {
            evt.detail.parameters.after = window.getLastMessageTime();
        }
    });

    document.addEventListener("htmx:beforeRequest", function (evt) {
        var elt = evt.detail && evt.detail.elt;
        if (elt && elt.closest && elt.closest("#older-messages-slot")) {
            var c = getContainer();
            if (c) {
                olderScrollSnapshot = { scrollHeight: c.scrollHeight, scrollTop: c.scrollTop };
            }
        }
        var target = evt.detail && evt.detail.target;
        if (target && target.id === "messages-list" && evt.detail.elt && evt.detail.elt.hasAttribute("data-vt-chat-poller")) {
            target.dataset.wasNearBottom = isNearBottom() ? "1" : "0";
        }
    });

    document.addEventListener("htmx:afterRequest", function (evt) {
        var target = evt.target;
        if (target && target.hasAttribute && target.hasAttribute("data-vt-chat-poller")) {
            if (evt.detail && evt.detail.successful && evt.detail.xhr && evt.detail.xhr.responseText && evt.detail.xhr.responseText.trim()) {
                var list = getList();
                var stick = list ? list.dataset.wasNearBottom === "1" : true;
                window.removeEmptyState();
                window.syncMessageGrouping();
                applyVoiceSpeedUI(getSavedVoiceSpeed());
                if (stick) {
                    window.scrollToBottom();
                } else {
                    unseenBelowCount += 1;
                    updateJumpButton();
                }
            }
        }
    });

    /* ----------------------------------------------------------------------
       Voice Playback Speed Persistence
       ---------------------------------------------------------------------- */
    function getSavedVoiceSpeed() {
        try {
            var val = localStorage.getItem(VOICE_SPEED_KEY);
            if (ALLOWED_VOICE_SPEEDS.indexOf(val) !== -1) return val;
        } catch (_) {}
        return "1";
    }

    function applyVoiceSpeedUI(rateStr) {
        var rateNum = parseFloat(rateStr) || 1;
        document.querySelectorAll(".vt-voice-audio").forEach(function (audio) {
            audio.playbackRate = rateNum;
        });
        document.querySelectorAll(".vt-voice-speeds").forEach(function (group) {
            group.querySelectorAll(".vt-voice-speed-btn").forEach(function (btn) {
                btn.classList.toggle("is-active", btn.getAttribute("data-vt-speed") === rateStr);
            });
        });
    }

    window.vtSetVoiceSpeed = function (rateStr) {
        if (ALLOWED_VOICE_SPEEDS.indexOf(rateStr) === -1) return;
        try { localStorage.setItem(VOICE_SPEED_KEY, rateStr); } catch (_) {}
        applyVoiceSpeedUI(rateStr);
    };

    document.addEventListener("click", function (evt) {
        var btn = evt.target && evt.target.closest ? evt.target.closest(".vt-voice-speed-btn") : null;
        if (!btn) return;
        window.vtSetVoiceSpeed(btn.getAttribute("data-vt-speed"));
    });

    document.addEventListener("play", function (evt) {
        var audio = evt.target;
        if (!audio || !audio.classList || !audio.classList.contains("vt-voice-audio")) return;
        audio.playbackRate = parseFloat(getSavedVoiceSpeed()) || 1;
    }, true);

    /* ----------------------------------------------------------------------
       Initialization & HTMX Swap Lifecycle
       ---------------------------------------------------------------------- */
    var initialAnchorActive = false;

    function bindMediaScrollAnchor() {
        var c = getContainer();
        if (!c || c.dataset.vtMediaBound) return;
        c.dataset.vtMediaBound = "1";
        c.addEventListener("load", function (e) {
            if (e.target && e.target.tagName === "IMG") {
                if (initialAnchorActive || isNearBottom(260)) {
                    window.scrollToBottom();
                }
            }
        }, true);
        c.addEventListener("loadedmetadata", function (e) {
            if (e.target && e.target.tagName === "AUDIO") {
                if (initialAnchorActive || isNearBottom(260)) {
                    window.scrollToBottom();
                }
            }
        }, true);
    }

    function initThread() {
        window.syncMessageGrouping();
        bindComposerHandlers();
        bindScrollControls();
        bindMediaScrollAnchor();
        bindSearchControls();
        applyVoiceSpeedUI(getSavedVoiceSpeed());
        initialAnchorActive = true;
        window.scrollToBottom();
        setTimeout(function () {
            if (initialAnchorActive) {
                window.scrollToBottom();
                initialAnchorActive = false;
            }
        }, 650);
    }

    window.addEventListener("load", function () {
        if (initialAnchorActive) window.scrollToBottom();
    });

    document.addEventListener("DOMContentLoaded", function () {
        bindViewportListeners();
        bindActionMenu();
        bindTutorNavigation();
        bindConnectionListeners();
        initThread();
        if (typeof navigator !== "undefined" && navigator.onLine === false) {
            setConnectionStatus("offline");
        }
        if (syncTimerId) clearInterval(syncTimerId);
        syncTimerId = setInterval(syncChatState, 4000);
    });

    document.addEventListener("htmx:afterSwap", function (evt) {
        var tgt = evt.target;
        if (!tgt) return;

        if (tgt.id === "conversation-pane") {
            window.cancelVoiceRecording();
            exitEditMode(true);
            clearSearchHighlights();
            unseenBelowCount = 0;
            initThread();
            return;
        }

        if (tgt.id === "older-messages-slot") {
            var c = getContainer();
            window.syncMessageGrouping();
            applyVoiceSpeedUI(getSavedVoiceSpeed());
            if (c && olderScrollSnapshot) {
                var delta = c.scrollHeight - olderScrollSnapshot.scrollHeight;
                c.scrollTop = olderScrollSnapshot.scrollTop + delta;
                olderScrollSnapshot = null;
            }
            updateJumpButton();
            return;
        }

        applyVoiceSpeedUI(getSavedVoiceSpeed());
    });
})();
