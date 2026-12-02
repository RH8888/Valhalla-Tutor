(function () {
  'use strict';

  var SNOOZE_KEY = 'valhalla_pwa_dismissed_until';
  var INSTALLED_KEY = 'valhalla_pwa_installed';
  var SNOOZE_MS = 7 * 24 * 60 * 60 * 1000;

  if ('serviceWorker' in navigator) {
    window.addEventListener('load', function () {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function () {});
    });
  }

  function isStandaloneMode() {
    try {
      if (window.navigator.standalone === true) return true;
      if (window.matchMedia && (
        window.matchMedia('(display-mode: standalone)').matches ||
        window.matchMedia('(display-mode: fullscreen)').matches
      )) {
        return true;
      }
      if (localStorage.getItem(INSTALLED_KEY) === '1') return true;
    } catch (e) {}
    return false;
  }

  function isSnoozed() {
    try {
      var until = Number(localStorage.getItem(SNOOZE_KEY) || '0');
      return Number.isFinite(until) && until > Date.now();
    } catch (e) {
      return false;
    }
  }

  function detectMobilePlatform(uaInput, touchPoints) {
    var ua = String(uaInput || (navigator && navigator.userAgent) || '');
    var points = typeof touchPoints === 'number' ? touchPoints : (navigator.maxTouchPoints || 0);
    if (/Android/i.test(ua)) return 'android';
    if (/iPhone|iPad|iPod/i.test(ua)) return 'ios';
    if (/Macintosh/i.test(ua) && points > 1) return 'ios';
    return null;
  }

  var root = document.getElementById('vt-pwa-install');
  if (!root) {
    window.ValhallaPWA = { detectMobilePlatform: detectMobilePlatform };
    return;
  }

  var iosPanel = document.getElementById('vt-pwa-ios-panel');
  var androidPanel = document.getElementById('vt-pwa-android-panel');
  var androidNativeWrap = document.getElementById('vt-pwa-android-native');
  var androidGuideWrap = document.getElementById('vt-pwa-android-guide');
  var badgeText = document.getElementById('vt-pwa-platform-badge');
  var installBtn = document.getElementById('vt-pwa-install-btn');
  var closeBtn = document.getElementById('vt-pwa-close-btn');
  var dismissBtn = document.getElementById('vt-pwa-dismiss-btn');

  var deferredPrompt = null;
  var fallbackTimer = null;

  function showPrompt(platform, hasNativePrompt) {
    if (!root || isStandaloneMode()) return;

    var isRtl = document.documentElement.dir === 'rtl';
    if (badgeText) {
      if (platform === 'ios') {
        badgeText.textContent = isRtl ? 'آیفون / iOS' : 'iPhone • iOS';
      } else {
        badgeText.textContent = isRtl ? 'اندروید' : 'Android App';
      }
    }

    if (iosPanel) iosPanel.hidden = platform !== 'ios';
    if (androidPanel) androidPanel.hidden = platform !== 'android';

    if (platform === 'android') {
      if (androidNativeWrap) androidNativeWrap.hidden = !hasNativePrompt;
      if (androidGuideWrap) androidGuideWrap.hidden = Boolean(hasNativePrompt);
    }

    root.hidden = false;
    root.setAttribute('aria-hidden', 'false');
    requestAnimationFrame(function () {
      root.classList.add('is-visible');
    });
  }

  function hidePrompt(snoozeDays) {
    root.classList.remove('is-visible');
    root.setAttribute('aria-hidden', 'true');
    setTimeout(function () {
      if (!root.classList.contains('is-visible')) {
        root.hidden = true;
      }
    }, 260);
    if (snoozeDays) {
      try {
        localStorage.setItem(SNOOZE_KEY, String(Date.now() + SNOOZE_MS));
      } catch (e) {}
    }
  }

  if (closeBtn) {
    closeBtn.addEventListener('click', function () { hidePrompt(true); });
  }
  if (dismissBtn) {
    dismissBtn.addEventListener('click', function () { hidePrompt(true); });
  }
  document.querySelectorAll('[data-pwa-dismiss]').forEach(function (btn) {
    btn.addEventListener('click', function () { hidePrompt(true); });
  });

  if (installBtn) {
    installBtn.addEventListener('click', function () {
      if (!deferredPrompt) {
        if (androidNativeWrap) androidNativeWrap.hidden = true;
        if (androidGuideWrap) androidGuideWrap.hidden = false;
        return;
      }
      installBtn.disabled = true;
      deferredPrompt.prompt();
      Promise.resolve(deferredPrompt.userChoice)
        .then(function (choice) {
          if (choice && choice.outcome === 'accepted') {
            try { localStorage.setItem(INSTALLED_KEY, '1'); } catch (e) {}
            hidePrompt(false);
          } else {
            hidePrompt(true);
          }
        })
        .catch(function () {
          hidePrompt(false);
        })
        .finally(function () {
          deferredPrompt = null;
          installBtn.disabled = false;
        });
    });
  }

  window.addEventListener('appinstalled', function () {
    try { localStorage.setItem(INSTALLED_KEY, '1'); } catch (e) {}
    hidePrompt(false);
  });

  window.addEventListener('beforeinstallprompt', function (e) {
    e.preventDefault();
    deferredPrompt = e;
    if (fallbackTimer) {
      clearTimeout(fallbackTimer);
      fallbackTimer = null;
    }
    if (!isStandaloneMode() && !isSnoozed() && detectMobilePlatform() === 'android') {
      showPrompt('android', true);
    }
  });

  var detected = detectMobilePlatform();
  if (detected && !isStandaloneMode() && !isSnoozed()) {
    if (detected === 'ios') {
      fallbackTimer = setTimeout(function () {
        showPrompt('ios', false);
      }, 900);
    } else if (detected === 'android') {
      fallbackTimer = setTimeout(function () {
        showPrompt('android', Boolean(deferredPrompt));
      }, 1500);
    }
  }

  window.ValhallaPWA = {
    detectMobilePlatform: detectMobilePlatform,
    showPrompt: showPrompt,
    hidePrompt: hidePrompt
  };
})();
