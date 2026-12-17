(function () {
    "use strict";

    var root = document.getElementById("vt-ai-support-root");
    if (!root) return;

    var toggleBtn = document.getElementById("vt-ai-support-toggle");
    var closeBtn = document.getElementById("vt-ai-support-close");
    var clearBtn = document.getElementById("vt-ai-support-clear");
    var panel = document.getElementById("vt-ai-support-panel");
    var messagesEl = document.getElementById("vt-ai-support-messages");
    var errorEl = document.getElementById("vt-ai-support-error");
    var formEl = document.getElementById("vt-ai-support-form");
    var inputEl = document.getElementById("vt-ai-support-input");
    var sendBtn = document.getElementById("vt-ai-support-send");

    var csrfMeta = document.querySelector('meta[name="csrf-token"]');
    var csrfToken = csrfMeta ? (csrfMeta.getAttribute("content") || "") : "";
    var userId = root.getAttribute("data-user-id") || "anon";
    var storageKey = "vt_ai_support_history_v1:" + userId;
    var maxStoredMessages = 14;
    var loading = false;

    function t(key) {
        if (typeof window.vt === "function") {
            return window.vt(key);
        }
        return key;
    }

    function readHistory() {
        try {
            var raw = sessionStorage.getItem(storageKey);
            if (!raw) return [];
            var parsed = JSON.parse(raw);
            if (!Array.isArray(parsed)) return [];
            return parsed.filter(function (item) {
                return item &&
                    (item.role === "user" || item.role === "assistant") &&
                    typeof item.content === "string" &&
                    item.content.trim().length > 0;
            });
        } catch (e) {
            return [];
        }
    }

    function writeHistory(items) {
        try {
            sessionStorage.setItem(storageKey, JSON.stringify(items.slice(-maxStoredMessages)));
        } catch (e) {}
    }

    function setError(msg) {
        if (!errorEl) return;
        if (!msg) {
            errorEl.textContent = "";
            errorEl.classList.remove("is-visible");
            return;
        }
        errorEl.textContent = msg;
        errorEl.classList.add("is-visible");
    }

    function renderMessages() {
        if (!messagesEl) return;
        var history = readHistory();
        if (!history.length && !loading) {
            var empty = document.createElement("div");
            empty.className = "vt-ai-empty";
            empty.textContent = t("js_ai_welcome");
            messagesEl.replaceChildren(empty);
            return;
        }

        var nodes = history.map(function (item) {
            var div = document.createElement("div");
            div.className = "vt-ai-bubble " + (
                item.role === "user" ? "vt-ai-bubble-user" : "vt-ai-bubble-assistant"
            );
            div.textContent = item.content;
            return div;
        });

        if (loading) {
            var typing = document.createElement("div");
            typing.className = "vt-ai-bubble vt-ai-bubble-assistant";
            typing.textContent = t("js_ai_thinking");
            nodes.push(typing);
        }

        messagesEl.replaceChildren.apply(messagesEl, nodes);
        messagesEl.scrollTop = messagesEl.scrollHeight;
    }

    function setOpen(open) {
        if (!panel || !toggleBtn) return;
        panel.classList.toggle("is-open", open);
        toggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
        if (open) {
            renderMessages();
            if (inputEl) inputEl.focus();
        }
    }

    if (toggleBtn) {
        toggleBtn.addEventListener("click", function () {
            var currentlyOpen = panel && panel.classList.contains("is-open");
            setOpen(!currentlyOpen);
        });
    }

    if (closeBtn) {
        closeBtn.addEventListener("click", function () {
            setOpen(false);
        });
    }

    if (clearBtn) {
        clearBtn.addEventListener("click", function () {
            try {
                sessionStorage.removeItem(storageKey);
            } catch (e) {}
            setError("");
            renderMessages();
        });
    }

    document.addEventListener("keydown", function (ev) {
        if (ev.key === "Escape" && panel && panel.classList.contains("is-open")) {
            setOpen(false);
        }
    });

    if (formEl) {
        formEl.addEventListener("submit", function (ev) {
            ev.preventDefault();
            if (loading || !inputEl) return;

            var text = (inputEl.value || "").trim();
            if (!text) return;

            setError("");
            var historyBefore = readHistory();
            var updated = historyBefore.concat([{ role: "user", content: text }]);
            writeHistory(updated);
            inputEl.value = "";
            loading = true;
            if (sendBtn) sendBtn.disabled = true;
            renderMessages();

            var controller = typeof AbortController === "function" ? new AbortController() : null;
            var timeoutId = controller ? setTimeout(function () { controller.abort(); }, 25000) : null;

            fetch("/api/support-chat", {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "X-CSRF-Token": csrfToken,
                },
                signal: controller ? controller.signal : undefined,
                body: JSON.stringify({
                    message: text,
                    history: historyBefore.slice(-6),
                }),
            })
                .then(function (resp) {
                    return resp.json().catch(function () { return {}; }).then(function (data) {
                        if (!resp.ok) {
                            throw new Error((data && data.detail) || t("js_ai_error"));
                        }
                        return data;
                    });
                })
                .then(function (data) {
                    var replyText = data && typeof data.reply === "string" ? data.reply.trim() : "";
                    if (!replyText) {
                        throw new Error(t("js_ai_error"));
                    }
                    var latest = readHistory().concat([{ role: "assistant", content: replyText }]);
                    writeHistory(latest);
                })
                .catch(function (err) {
                    if (err && err.name === "AbortError") {
                        setError(t("js_ai_error"));
                        return;
                    }
                    setError((err && err.message) || t("js_ai_error"));
                })
                .finally(function () {
                    if (timeoutId) clearTimeout(timeoutId);
                    loading = false;
                    if (sendBtn) sendBtn.disabled = false;
                    renderMessages();
                });
        });
    }

    renderMessages();
})();
