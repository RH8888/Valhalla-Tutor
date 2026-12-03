(function () {
    'use strict';

    document.addEventListener('DOMContentLoaded', function () {
        var banner = document.getElementById('vt-tg-connect-banner');
        if (!banner) return;
        try {
            if (window.sessionStorage && window.sessionStorage.getItem('vt_tg_banner_dismissed') === '1') {
                banner.classList.add('hidden');
                return;
            }
        } catch (e) {}

        banner.querySelectorAll('[data-dismiss-tg-banner]').forEach(function (btn) {
            btn.addEventListener('click', function () {
                banner.classList.add('hidden');
                try {
                    if (window.sessionStorage) {
                        window.sessionStorage.setItem('vt_tg_banner_dismissed', '1');
                    }
                } catch (e) {}
            });
        });
    });
})();
