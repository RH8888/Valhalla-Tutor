(function () {
    'use strict';

    function copyText(text, btn) {
        if (!text) return;
        var labelEl = btn
            ? (btn.querySelector('[data-copy-label], .vt-lm-content > span') || btn)
            : null;
        var orig = btn ? btn.getAttribute('data-orig-label') || (labelEl ? labelEl.textContent : '') : '';
        if (btn && !btn.getAttribute('data-orig-label')) {
            btn.setAttribute('data-orig-label', orig);
        }

        function markCopied() {
            if (!btn) return;
            var copiedLabel = btn.getAttribute('data-copied-label') || 'کپی شد ✓';
            if (labelEl) labelEl.textContent = copiedLabel;
            btn.classList.add('ring-2', 'ring-emerald-400');
            window.setTimeout(function () {
                if (labelEl) labelEl.textContent = orig;
                btn.classList.remove('ring-2', 'ring-emerald-400');
            }, 1800);
        }

        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(markCopied).catch(function () {
                fallbackCopy(text, markCopied);
            });
        } else {
            fallbackCopy(text, markCopied);
        }
    }

    function fallbackCopy(text, cb) {
        try {
            var ta = document.createElement('textarea');
            ta.value = text;
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.focus();
            ta.select();
            document.execCommand('copy');
            document.body.removeChild(ta);
            cb();
        } catch (err) {}
    }

    function initCopyButtons() {
        document.querySelectorAll('[data-copy-value]').forEach(function (btn) {
            if (btn.dataset.vtCopyBound === '1') return;
            btn.dataset.vtCopyBound = '1';
            btn.addEventListener('click', function () {
                var val = btn.getAttribute('data-copy-value') || '';
                copyText(val, btn);
            });
        });
    }

    function initSecretToggle() {
        document.querySelectorAll('[data-toggle-secret]').forEach(function (btn) {
            if (btn.dataset.vtSecretBound === '1') return;
            btn.dataset.vtSecretBound = '1';
            btn.addEventListener('click', function () {
                var targetId = btn.getAttribute('data-toggle-secret');
                var el = targetId ? document.getElementById(targetId) : null;
                if (!el) return;
                var isMasked = el.getAttribute('data-masked') === '1';
                if (isMasked) {
                    el.textContent = el.getAttribute('data-raw-secret') || '';
                    el.setAttribute('data-masked', '0');
                    btn.textContent = btn.getAttribute('data-hide-label') || 'پنهان';
                } else {
                    el.textContent = '••••••••••••••••••••••••••••••••';
                    el.setAttribute('data-masked', '1');
                    btn.textContent = btn.getAttribute('data-show-label') || 'نمایش';
                }
            });
        });
    }

    function initBillingTabs() {
        var tabRoot = document.getElementById('billing-tabs-nav');
        if (!tabRoot) return;
        var buttons = tabRoot.querySelectorAll('[data-billing-tab]');
        var panels = document.querySelectorAll('[data-billing-panel]');
        if (!buttons.length || !panels.length) return;

        function activateTab(tabName, pushUrl) {
            buttons.forEach(function (b) {
                var active = b.getAttribute('data-billing-tab') === tabName;
                b.setAttribute('aria-selected', active ? 'true' : 'false');
                if (active) {
                    b.style.backgroundColor = 'var(--accent, #4f46e5)';
                    b.style.color = 'var(--accent-contrast, #ffffff)';
                    b.style.borderColor = 'var(--accent, #4f46e5)';
                } else {
                    b.style.backgroundColor = 'var(--bg-surface, #ffffff)';
                    b.style.color = 'var(--text-secondary, #475569)';
                    b.style.borderColor = 'var(--border-subtle, #e2e8f0)';
                }
            });
            panels.forEach(function (p) {
                var show = p.getAttribute('data-billing-panel') === tabName;
                p.classList.toggle('hidden', !show);
            });
            if (pushUrl && window.history && window.history.replaceState) {
                try {
                    var url = new URL(window.location.href);
                    url.searchParams.set('tab', tabName);
                    window.history.replaceState(null, '', url.toString());
                } catch (e) {}
            }
        }

        var initialTab = tabRoot.getAttribute('data-active-tab') || 'students';
        activateTab(initialTab, false);

        buttons.forEach(function (b) {
            b.addEventListener('click', function () {
                activateTab(b.getAttribute('data-billing-tab') || 'students', true);
            });
        });
    }

    function initCustomModeInputs() {
        document.querySelectorAll('select[data-billing-mode-select]').forEach(function (sel) {
            var row = sel.closest('tr, form');
            if (!row) return;
            var amountInput = row.querySelector('input[name="custom_tuition_amount"]');
            function syncState() {
                if (!amountInput) return;
                var isCustom = sel.value === 'custom';
                amountInput.disabled = !isCustom;
                amountInput.classList.toggle('opacity-45', !isCustom);
                if (isCustom && !amountInput.value && amountInput.placeholder) {
                    amountInput.required = true;
                } else {
                    amountInput.required = false;
                }
            }
            syncState();
            sel.addEventListener('change', syncState);
        });
    }

    function initRealtimePaymentRefresh() {
        var studentPage = document.getElementById('student-billing-page');
        if (!studentPage) return;
        window.addEventListener('vt:ws-message', function (evt) {
            var data = evt && evt.detail;
            if (!data || data.type !== 'tuition_paid') return;
            var banner = document.getElementById('student-payment-live-toast');
            if (banner) {
                banner.classList.remove('hidden');
            }
            window.setTimeout(function () {
                window.location.reload();
            }, 1400);
        });
    }

    function initPaymentProviderSwitcher() {
        var radios = document.querySelectorAll('input[name="payment_provider"]');
        if (!radios.length) return;

        function syncProviderUI(selected) {
            document.querySelectorAll('[data-provider-section]').forEach(function (sec) {
                var matches = sec.getAttribute('data-provider-section') === selected;
                sec.classList.toggle('hidden', !matches);
            });
            document.querySelectorAll('[data-provider-card]').forEach(function (card) {
                var active = card.getAttribute('data-provider-card') === selected;
                card.style.borderColor = active
                    ? 'var(--accent, #4f46e5)'
                    : 'var(--border-subtle, #e2e8f0)';
                card.style.backgroundColor = active
                    ? 'var(--accent-soft, rgba(79, 70, 229, 0.08))'
                    : 'var(--bg-surface-elevated, #f8fafc)';
            });
        }

        var checked = document.querySelector('input[name="payment_provider"]:checked');
        if (checked) {
            syncProviderUI(checked.value);
        }
        radios.forEach(function (r) {
            r.addEventListener('change', function () {
                if (r.checked) {
                    syncProviderUI(r.value);
                }
            });
        });
    }

    function initConfirmActions() {
        if (document.body && document.body.dataset.vtBillingConfirmBound === '1') return;
        if (document.body) {
            document.body.dataset.vtBillingConfirmBound = '1';
        }
        document.addEventListener('click', function (evt) {
            var trigger = evt.target && evt.target.closest ? evt.target.closest('[data-confirm]') : null;
            if (!trigger) return;
            var msg = trigger.getAttribute('data-confirm');
            if (msg && !window.confirm(msg)) {
                evt.preventDefault();
                evt.stopPropagation();
            }
        });
    }

    document.addEventListener('DOMContentLoaded', function () {
        initCopyButtons();
        initSecretToggle();
        initBillingTabs();
        initCustomModeInputs();
        initRealtimePaymentRefresh();
        initPaymentProviderSwitcher();
        initConfirmActions();
    });
})();
