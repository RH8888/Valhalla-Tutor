(function () {
    'use strict';

    var HEARTBEAT_MS = 25000;
    var BACKOFF_DELAYS = [1000, 2000, 4000, 8000, 15000];

    var ws = null;
    var heartbeatTimer = null;
    var reconnectTimer = null;
    var reconnectAttempt = 0;

    function getActiveConfig() {
        var cfg = document.getElementById('chat-sync-config');
        if (!cfg) {
            return { threadId: null, userId: null, userRole: null };
        }
        return {
            threadId: cfg.getAttribute('data-thread-id') || null,
            userId: cfg.getAttribute('data-user-id') || null,
            userRole: cfg.getAttribute('data-user-role') || null
        };
    }

    function updateUnreadBadge(count) {
        var n = Math.max(0, Number(count) || 0);
        var label = n > 99 ? '99+' : String(n);
        document.querySelectorAll('[data-unread-badge]').forEach(function (host) {
            if (n <= 0) {
                host.textContent = '';
                var inner = host.querySelector('[data-unread-pill]');
                if (inner) inner.style.display = 'none';
                return;
            }
            host.textContent = '';
            var pill = document.createElement('span');
            pill.setAttribute('data-unread-pill', '1');
            pill.className = 'ms-1.5 inline-flex items-center px-1.5 py-0.5 rounded-full text-xs font-semibold bg-red-500 text-white tnum';
            pill.textContent = label;
            host.appendChild(pill);
        });
    }

    function updateThreadBadge(threadId, count) {
        if (!threadId) return;
        var n = Math.max(0, Number(count) || 0);
        var label = n > 99 ? '99+' : String(n);
        document.querySelectorAll('[data-thread-unread="' + threadId + '"]').forEach(function (badge) {
            if (n <= 0) {
                badge.textContent = '';
                badge.classList.add('hidden');
                badge.style.display = 'none';
            } else {
                badge.textContent = label;
                badge.classList.remove('hidden');
                badge.style.display = '';
            }
        });
    }

    function sendWsFrame(payload) {
        if (!ws || ws.readyState !== 1) return false;
        try {
            ws.send(JSON.stringify(payload));
            return true;
        } catch (err) {
            return false;
        }
    }

    function sendPresence() {
        var cfg = getActiveConfig();
        var visible = !document.visibilityState || document.visibilityState === 'visible';
        return sendWsFrame({
            type: 'presence',
            visible: visible,
            active_thread_id: cfg.threadId || null
        });
    }

    function sendMarkRead(threadId) {
        if (!threadId) return false;
        if (document.visibilityState && document.visibilityState !== 'visible') return false;
        return sendWsFrame({ type: 'mark_read', thread_id: threadId });
    }

    function isRtlPersianUi() {
        var htmlEl = document.documentElement;
        return htmlEl && (htmlEl.getAttribute('lang') === 'fa' || htmlEl.getAttribute('dir') === 'rtl');
    }

    function toPersianDigits(str) {
        return String(str).replace(/[0-9]/g, function (d) {
            return '۰۱۲۳۴۵۶۷۸۹'[Number(d)];
        });
    }

    function formatBubbleTime(isoStr) {
        try {
            var dt = new Date(isoStr);
            if (isNaN(dt.getTime())) return '';
            var hh = String(dt.getHours()).padStart(2, '0');
            var mm = String(dt.getMinutes()).padStart(2, '0');
            var out = hh + ':' + mm;
            return isRtlPersianUi() ? toPersianDigits(out) : out;
        } catch (e) {
            return '';
        }
    }

    function removeDuplicateMessagesInContainer(rawHtml) {
        var list = document.getElementById('messages-list');
        if (!list || !rawHtml) return;
        try {
            var probe = document.createElement('div');
            probe.innerHTML = rawHtml;
            probe.querySelectorAll('[id^="msg-"]').forEach(function (node) {
                if (!node.id) return;
                var existing = document.getElementById(node.id);
                if (existing && list.contains(existing)) {
                    existing.remove();
                }
            });
        } catch (e) {}
    }

    function appendLiveMessageBubble(msg, currentUserId) {
        if (!msg || !msg.id) return;
        if (document.getElementById('msg-' + msg.id)) return;

        var list = document.getElementById('messages-list');
        if (!list) return;

        var isOwn = currentUserId && String(msg.sender_id) === String(currentUserId);
        // When this tab just submitted via HTMX (#chat-form / #tutor-chat-form), let the HTMX swap render the full server bubble.
        if (isOwn) {
            var activeForm = document.querySelector('#chat-form.htmx-request, #tutor-chat-form.htmx-request');
            if (activeForm) return;
        }

        var emptyState = document.getElementById('empty-state');
        if (emptyState) emptyState.remove();

        var outer = document.createElement('div');
        outer.id = 'msg-' + msg.id;
        outer.setAttribute('data-msg-id', msg.id);
        outer.setAttribute('data-is-own', isOwn ? 'true' : 'false');
        outer.setAttribute('data-is-read', msg.is_read ? 'true' : 'false');
        outer.setAttribute('data-created-at', msg.created_at || new Date().toISOString());
        outer.className = 'flex w-full mb-2.5 ' + (isOwn ? 'justify-end' : 'justify-start');

        var bubble = document.createElement('div');
        bubble.className = 'max-w-[86%] sm:max-w-[72%] rounded-2xl px-3.5 py-2.5 shadow-xs text-sm relative group ' +
            (isOwn ? 'text-white rounded-ee-xs' : 'vt-msg-in border rounded-es-xs');
        if (isOwn) {
            bubble.style.backgroundColor = 'var(--accent, #4f46e5)';
            bubble.style.color = 'var(--accent-contrast, #ffffff)';
        } else {
            bubble.style.backgroundColor = 'var(--bg-surface, #ffffff)';
            bubble.style.borderColor = 'var(--border-subtle, #e2e8f0)';
            bubble.style.color = 'var(--text-primary, #1e293b)';
        }

        if (msg.content) {
            var textDiv = document.createElement('div');
            textDiv.className = 'msg-text whitespace-pre-wrap break-words font-normal leading-relaxed text-sm select-text bidi-auto';
            textDiv.textContent = msg.content;
            bubble.appendChild(textDiv);
        } else if (msg.attachment_name || msg.attachment_kind) {
            var attDiv = document.createElement('div');
            attDiv.className = 'text-xs font-semibold opacity-90';
            attDiv.textContent = msg.attachment_kind === 'voice'
                ? '🎤 ' + (msg.attachment_name || 'Voice message')
                : '📎 ' + (msg.attachment_name || 'Attachment');
            bubble.appendChild(attDiv);
        }

        var meta = document.createElement('div');
        meta.className = 'mt-1.5 flex items-center justify-end gap-1.5 text-[11px] opacity-80';
        var timeSpan = document.createElement('span');
        timeSpan.className = 'tnum';
        timeSpan.textContent = formatBubbleTime(msg.created_at);
        meta.appendChild(timeSpan);
        if (isOwn) {
            var tickSpan = document.createElement('span');
            tickSpan.className = msg.is_read
                ? 'msg-tick inline-flex items-center ms-0.5 text-sky-300 font-bold text-[11px]'
                : 'msg-tick inline-flex items-center ms-0.5 opacity-80 text-[11px]';
            tickSpan.textContent = msg.is_read ? '✓✓' : '✓';
            meta.appendChild(tickSpan);
        }
        bubble.appendChild(meta);

        outer.appendChild(bubble);
        list.appendChild(outer);

        if (typeof window.scrollToBottom === 'function') {
            window.scrollToBottom();
        } else {
            var container = document.getElementById('messages-container');
            if (container) container.scrollTop = container.scrollHeight;
        }
    }

    function markVisibleOwnTicksAsRead() {
        document.querySelectorAll('#messages-list [data-is-own="true"][data-is-read="false"]').forEach(function (el) {
            el.setAttribute('data-is-read', 'true');
            var tickWrap = el.querySelector('.msg-tick');
            if (tickWrap) {
                tickWrap.textContent = '✓✓';
                tickWrap.className = 'msg-tick inline-flex items-center ms-0.5 text-sky-300 font-bold text-[11px]';
            }
        });
    }

    function stopHeartbeat() {
        if (heartbeatTimer) {
            clearInterval(heartbeatTimer);
            heartbeatTimer = null;
        }
    }

    function startHeartbeat() {
        stopHeartbeat();
        heartbeatTimer = setInterval(function () {
            if (document.hidden) return;
            sendWsFrame({ type: 'ping' });
        }, HEARTBEAT_MS);
    }

    function scheduleReconnect() {
        if (reconnectTimer) return;
        var delay = BACKOFF_DELAYS[Math.min(reconnectAttempt, BACKOFF_DELAYS.length - 1)];
        reconnectAttempt += 1;
        reconnectTimer = setTimeout(function () {
            reconnectTimer = null;
            connectWebSocket();
        }, delay);
    }

    function connectWebSocket() {
        if (ws && (ws.readyState === 0 || ws.readyState === 1)) return;
        if (typeof navigator !== 'undefined' && navigator.onLine === false) return;
        var proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        var cfg = getActiveConfig();
        var visParam = (!document.visibilityState || document.visibilityState === 'visible') ? '1' : '0';
        var qs = '?visible=' + visParam;
        if (cfg.threadId) {
            qs += '&thread_id=' + encodeURIComponent(cfg.threadId);
        }
        var url = proto + '//' + window.location.host + '/ws/messages' + qs;

        try {
            ws = new WebSocket(url);
        } catch (err) {
            scheduleReconnect();
            return;
        }

        ws.addEventListener('open', function () {
            reconnectAttempt = 0;
            startHeartbeat();
            sendPresence();
            var activeCfg = getActiveConfig();
            if (activeCfg.threadId) {
                sendMarkRead(activeCfg.threadId);
            }
        });

        ws.addEventListener('message', function (evt) {
            var data;
            try {
                data = JSON.parse(evt.data);
            } catch (e) {
                return;
            }
            if (!data || !data.type || data.type === 'pong') return;
            window.dispatchEvent(new CustomEvent('vt:ws-message', { detail: data }));

            var cfg = getActiveConfig();
            if (data.type === 'unread_sync') {
                updateUnreadBadge(data.unread_count);
                if (data.thread_id) {
                    updateThreadBadge(data.thread_id, data.thread_unread_count || 0);
                }
                return;
            }

            if (data.type === 'messages_read') {
                if (cfg.threadId && data.thread_id === cfg.threadId) {
                    markVisibleOwnTicksAsRead();
                }
                return;
            }

            if (data.type === 'new_message') {
                var msg = data.message;
                var inActiveThread = Boolean(cfg.threadId && data.thread_id === cfg.threadId);
                if (inActiveThread) {
                    appendLiveMessageBubble(msg, cfg.userId);
                    var fromOther = msg && cfg.userId && String(msg.sender_id) !== String(cfg.userId);
                    if (fromOther && document.visibilityState === 'visible') {
                        updateUnreadBadge(Math.max(0, (Number(data.unread_count) || 1) - 1));
                        updateThreadBadge(data.thread_id, 0);
                        sendMarkRead(cfg.threadId);
                    } else {
                        updateUnreadBadge(data.unread_count);
                        updateThreadBadge(data.thread_id, data.thread_unread_count);
                    }
                } else {
                    updateUnreadBadge(data.unread_count);
                    updateThreadBadge(data.thread_id, data.thread_unread_count);
                }
            }
        });

        ws.addEventListener('close', function (evt) {
            ws = null;
            stopHeartbeat();
            var code = evt && typeof evt.code === 'number' ? evt.code : 0;
            if (code === 1000 || code === 1008 || code === 4401 || code === 4403) {
                return;
            }
            scheduleReconnect();
        });

        ws.addEventListener('error', function () {
            stopHeartbeat();
            try { if (ws) ws.close(); } catch (e) {}
        });
    }

    window.addEventListener('online', function () {
        reconnectAttempt = 0;
        connectWebSocket();
    });

    var wakeSyncTimer = null;
    function scheduleWakeSync() {
        clearTimeout(wakeSyncTimer);
        wakeSyncTimer = setTimeout(function () {
            if (document.hidden) return;
            if (!ws || ws.readyState > 1) {
                reconnectAttempt = 0;
                connectWebSocket();
                return;
            }
            sendPresence();
            var cfg = getActiveConfig();
            if (cfg.threadId) sendMarkRead(cfg.threadId);
        }, 180);
    }

    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible') {
            scheduleWakeSync();
        } else {
            sendPresence();
        }
    });

    window.addEventListener('focus', function () {
        if (!document.hidden) {
            scheduleWakeSync();
        }
    });

    document.addEventListener('htmx:beforeSwap', function (evt) {
        var target = evt.detail && evt.detail.target;
        if (!target || target.id !== 'messages-list') return;
        removeDuplicateMessagesInContainer(evt.detail.serverResponse || '');
    });

    document.addEventListener('htmx:afterSwap', function () {
        sendPresence();
        var cfg = getActiveConfig();
        if (cfg.threadId) {
            sendMarkRead(cfg.threadId);
        }
    });

    window.vtRemoveDuplicateMessages = removeDuplicateMessagesInContainer;
    window.vtUpdateUnreadBadge = updateUnreadBadge;
    window.vtSendWsMessage = function (threadId, content) {
        return sendWsFrame({ type: 'send_message', thread_id: threadId, content: content });
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', connectWebSocket);
    } else {
        connectWebSocket();
    }
})();
