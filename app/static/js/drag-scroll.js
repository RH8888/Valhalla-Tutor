(function () {
    'use strict';

    var DRAG_THRESHOLD_PX = 5;
    var INTERACTIVE_SELECTOR = 'input, textarea, select, option, [contenteditable="true"], [data-no-drag-scroll]';
    var CANDIDATE_SELECTOR = '.overflow-x-auto, .overflow-auto, [data-drag-scroll], .drag-scroll, [class*="overflow-x-"], [style*="overflow-x"], nav';
    var scanPending = false;

    function isHorizontallyScrollable(el) {
        if (!el || el.nodeType !== 1) return false;
        if (el.clientWidth <= 0) return false;
        if (el.scrollWidth <= el.clientWidth + 2) return false;

        var explicit = el.hasAttribute('data-drag-scroll') || el.classList.contains('drag-scroll');
        var style = window.getComputedStyle(el);
        var ox = style ? style.overflowX : '';
        if (ox === 'auto' || ox === 'scroll') return true;
        return explicit && ox !== 'hidden';
    }

    function clickedNativeScrollbar(el, e) {
        var rect = el.getBoundingClientRect();
        var hScrollbar = el.offsetHeight - el.clientHeight;
        if (hScrollbar > 0 && e.clientY >= rect.bottom - hScrollbar) {
            return true;
        }
        var vScrollbar = el.offsetWidth - el.clientWidth;
        if (vScrollbar > 0) {
            var style = window.getComputedStyle(el);
            var isRtl = style && style.direction === 'rtl';
            if (isRtl) {
                if (e.clientX <= rect.left + vScrollbar) return true;
            } else {
                if (e.clientX >= rect.right - vScrollbar) return true;
            }
        }
        return false;
    }

    function bindDragScroll(el) {
        if (el.dataset.vtDragScrollBound === '1') return;
        el.dataset.vtDragScrollBound = '1';

        var isPointerDown = false;
        var hasDragged = false;
        var suppressNextClick = false;
        var startX = 0;
        var startScrollLeft = 0;

        el.addEventListener('mousedown', function (e) {
            if (e.button !== 0) return;
            if (!el.classList.contains('is-x-scrollable')) return;
            if (e.target && e.target.closest && e.target.closest(INTERACTIVE_SELECTOR)) return;
            if (clickedNativeScrollbar(el, e)) return;

            isPointerDown = true;
            hasDragged = false;
            suppressNextClick = false;
            startX = e.pageX;
            startScrollLeft = el.scrollLeft;
        });

        window.addEventListener('mousemove', function (e) {
            if (!isPointerDown) return;
            var dx = e.pageX - startX;
            if (!hasDragged) {
                if (Math.abs(dx) <= DRAG_THRESHOLD_PX) return;
                hasDragged = true;
                el.classList.add('is-dragging');
            }
            e.preventDefault();
            el.scrollLeft = startScrollLeft - dx;
        });

        function endDrag() {
            if (!isPointerDown) return;
            isPointerDown = false;
            el.classList.remove('is-dragging');
            if (hasDragged) {
                suppressNextClick = true;
                setTimeout(function () {
                    suppressNextClick = false;
                    hasDragged = false;
                }, 0);
            }
        }

        window.addEventListener('mouseup', endDrag);
        window.addEventListener('blur', endDrag);

        el.addEventListener('dragstart', function (e) {
            if (isPointerDown || hasDragged) {
                e.preventDefault();
            }
        });

        el.addEventListener('click', function (e) {
            if (!suppressNextClick) return;
            e.preventDefault();
            e.stopPropagation();
            if (typeof e.stopImmediatePropagation === 'function') {
                e.stopImmediatePropagation();
            }
            suppressNextClick = false;
        }, true);
    }

    function scanScrollableContainers() {
        scanPending = false;
        if (!document.body) return;

        var seen = new Set();
        var candidates = document.querySelectorAll(CANDIDATE_SELECTOR);
        for (var i = 0; i < candidates.length; i++) {
            seen.add(candidates[i]);
        }

        // Also catch any existing .is-x-scrollable elements that may no longer overflow after resize
        var marked = document.querySelectorAll('.is-x-scrollable');
        for (var j = 0; j < marked.length; j++) {
            seen.add(marked[j]);
        }

        seen.forEach(function (el) {
            if (isHorizontallyScrollable(el)) {
                el.classList.add('is-x-scrollable');
                bindDragScroll(el);
            } else {
                el.classList.remove('is-x-scrollable', 'is-dragging');
            }
        });
    }

    function scheduleScan() {
        if (scanPending) return;
        scanPending = true;
        if (typeof window.requestAnimationFrame === 'function') {
            window.requestAnimationFrame(scanScrollableContainers);
        } else {
            setTimeout(scanScrollableContainers, 16);
        }
    }

    function init() {
        scanScrollableContainers();
        window.addEventListener('resize', scheduleScan, { passive: true });
        document.addEventListener('htmx:afterSwap', scheduleScan);
        document.addEventListener('htmx:afterSettle', scheduleScan);

        if (typeof MutationObserver === 'function' && document.body) {
            var observer = new MutationObserver(scheduleScan);
            observer.observe(document.body, { childList: true, subtree: true });
        }

        // Click-to-expand truncated task titles & descriptions in study plan tables
        document.addEventListener('click', function (e) {
            var trigger = e.target && e.target.closest ? e.target.closest('[data-vt-expand-task]') : null;
            if (!trigger) return;
            var titleEl = trigger.querySelector('[data-vt-task-title]');
            if (titleEl) {
                var isTruncated = titleEl.classList.contains('truncate');
                titleEl.classList.toggle('truncate', !isTruncated);
                titleEl.classList.toggle('whitespace-normal', isTruncated);
                titleEl.classList.toggle('break-words', isTruncated);
            }
            var card = trigger.parentElement && trigger.parentElement.parentElement;
            if (card) {
                var descEl = card.querySelector('[data-vt-task-desc]');
                if (descEl) {
                    var isClamped = descEl.classList.contains('line-clamp-1');
                    descEl.classList.toggle('line-clamp-1', !isClamped);
                    descEl.classList.toggle('whitespace-normal', isClamped);
                    descEl.classList.toggle('break-words', isClamped);
                }
            }
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    window.vtRefreshDragScroll = scanScrollableContainers;
})();
