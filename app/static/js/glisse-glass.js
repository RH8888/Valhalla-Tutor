(function () {
    'use strict';

    var prefersReducedMotion = false;
    var supportsFinePointer = false;
    try {
        prefersReducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        supportsFinePointer = window.matchMedia && window.matchMedia('(pointer: fine)').matches;
    } catch (e) {}

    var scrollScheduled = false;

    function updateScrollBars() {
        scrollScheduled = false;
        var scrolled = window.scrollY > 8 ? 'true' : 'false';
        var topNav = document.querySelector('body > nav');
        if (topNav && topNav.getAttribute('data-lg-scrolled') !== scrolled) {
            topNav.setAttribute('data-lg-scrolled', scrolled);
        }
        document.querySelectorAll('.lg-glass-bar').forEach(function (bar) {
            if (bar.getAttribute('data-lg-scrolled') !== scrolled) {
                bar.setAttribute('data-lg-scrolled', scrolled);
            }
        });
    }

    function onScroll() {
        if (scrollScheduled) return;
        scrollScheduled = true;
        window.requestAnimationFrame(updateScrollBars);
    }

    function bindSpecularSheen(el) {
        if (!el || el.dataset.vtLgBound === '1') return;
        el.dataset.vtLgBound = '1';
        if (prefersReducedMotion || !supportsFinePointer) return;

        el.addEventListener('pointermove', function (evt) {
            if (document.documentElement.getAttribute('data-vt-liquid-glass') !== 'on' && !el.classList.contains('lg-glass') && !el.classList.contains('lg-glass-card')) {
                return;
            }
            var rect = el.getBoundingClientRect();
            if (rect.width <= 0 || rect.height <= 0) return;
            el.style.setProperty('--lg-x', Math.round(evt.clientX - rect.left) + 'px');
            el.style.setProperty('--lg-y', Math.round(evt.clientY - rect.top) + 'px');
        });
    }

    function scanGlassSurfaces(root) {
        var scope = root && root.querySelectorAll ? root : document;
        var isLg = document.documentElement.getAttribute('data-vt-liquid-glass') === 'on';
        scope.querySelectorAll('.lg-glass, .lg-glass-card, .lg-glass-pill, [data-lg-interactive], .lg-interactive').forEach(bindSpecularSheen);
        if (isLg) {
            scope.querySelectorAll('.vt-subj-pill, #billing-tabs-nav button, main a.bg-indigo-600, main button.bg-indigo-600, main .grid > .rounded-2xl.border').forEach(function (el) {
                el.setAttribute('data-lg-interactive', '1');
                bindSpecularSheen(el);
            });
        }
    }

    function init() {
        updateScrollBars();
        scanGlassSurfaces(document);
        window.addEventListener('scroll', onScroll, { passive: true });
        document.addEventListener('htmx:afterSwap', function (evt) {
            scanGlassSurfaces(evt && evt.target ? evt.target : document);
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
