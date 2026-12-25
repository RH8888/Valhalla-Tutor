/* Valhalla Tutor — Live Preview Controller for White-Label Branding Settings */
(function () {
    "use strict";

    function init() {
        var card = document.getElementById("vt-brand-preview-card");
        if (!card) return;

        var locale = card.getAttribute("data-locale") === "en" ? "en" : "fa";
        var bar = document.getElementById("vt-bp-bar");
        var footer = document.getElementById("vt-bp-footer");
        var logoLight = document.getElementById("vt-bp-logo-light");
        var logoDark = document.getElementById("vt-bp-logo-dark");
        var appNameEl = document.getElementById("vt-bp-app-name");
        var orgNameEl = document.getElementById("vt-bp-org-name");
        var taglineEl = document.getElementById("vt-bp-tagline");
        var copyEl = document.getElementById("vt-bp-copy");
        var pillEl = document.getElementById("vt-bp-pill");
        var btnPrimary = document.getElementById("vt-bp-btn-primary");
        var btnSecondary = document.getElementById("vt-bp-btn-secondary");

        function applyPreviewMode(mode) {
            var dark = mode === "dark";
            card.setAttribute("data-mode", dark ? "dark" : "light");
            card.className = "rounded-xl border overflow-hidden transition-colors " + (
                dark ? "border-slate-700 bg-slate-950 text-slate-100" : "border-slate-200 bg-slate-50 text-slate-900"
            );
            if (bar) {
                bar.className = "px-4 py-3 border-b flex items-center justify-between gap-2 " + (
                    dark ? "border-slate-800 bg-slate-900" : "border-slate-200 bg-white"
                );
            }
            if (footer) {
                footer.className = "pt-3 border-t text-[10px] opacity-75 flex flex-col gap-1 " + (
                    dark ? "border-slate-800" : "border-slate-200/80"
                );
            }
            if (logoLight) logoLight.classList.toggle("hidden", dark);
            if (logoDark) logoDark.classList.toggle("hidden", !dark);

            document.querySelectorAll("[data-preview-mode]").forEach(function (btn) {
                var active = btn.getAttribute("data-preview-mode") === (dark ? "dark" : "light");
                btn.className = "px-2.5 py-1 rounded-md cursor-pointer " + (
                    active ? "bg-white text-slate-900 shadow-2xs" : "text-slate-600 dark:text-slate-300"
                );
            });
        }

        document.querySelectorAll("[data-preview-mode]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                applyPreviewMode(btn.getAttribute("data-preview-mode"));
            });
        });

        // Color picker <-> hex input sync
        document.querySelectorAll("[data-color-sync]").forEach(function (picker) {
            var targetId = picker.getAttribute("data-color-sync");
            var hexInput = document.getElementById(targetId);
            if (!hexInput) return;

            picker.addEventListener("input", function () {
                hexInput.value = picker.value;
                updatePreviewColors();
            });
            hexInput.addEventListener("input", function () {
                var val = (hexInput.value || "").trim();
                if (/^#[0-9a-fA-F]{6}$/.test(val)) {
                    picker.value = val;
                    updatePreviewColors();
                }
            });
        });

        function updatePreviewColors() {
            var pInput = document.querySelector('[data-brand-preview="primary_color"]');
            var sInput = document.querySelector('[data-brand-preview="secondary_color"]');
            var p = pInput ? pInput.value.trim() : "";
            var s = sInput ? sInput.value.trim() : "";
            if (/^#[0-9a-fA-F]{6}$/.test(p)) {
                if (pillEl) pillEl.style.backgroundColor = p;
                if (btnPrimary) btnPrimary.style.backgroundColor = p;
            }
            if (/^#[0-9a-fA-F]{6}$/.test(s)) {
                if (btnSecondary) {
                    btnSecondary.style.color = s;
                    btnSecondary.style.borderColor = s;
                }
            }
        }

        // Live text preview binding
        function bindText(field, el) {
            var input = document.querySelector('[data-brand-preview="' + field + '"]');
            if (!input || !el) return;
            input.addEventListener("input", function () {
                var val = (input.value || "").trim();
                el.textContent = val || input.getAttribute("placeholder") || "";
            });
        }

        bindText("app_name_" + locale, appNameEl);
        bindText("org_name_" + locale, orgNameEl);
        bindText("tagline_" + locale, taglineEl);

        var copyInput = document.querySelector('[data-brand-preview="copyright_holder_' + locale + '"]');
        var orgInput = document.querySelector('[data-brand-preview="org_name_' + locale + '"]');
        if (copyInput && copyEl) {
            var syncCopy = function () {
                var year = locale === "fa" ? "۲۰۲۶" : "2026";
                var holder = (copyInput.value || "").trim() || (orgInput ? orgInput.value.trim() : "") || "";
                copyEl.textContent = holder ? (holder + " © " + year) : year;
            };
            copyInput.addEventListener("input", syncCopy);
            if (orgInput) orgInput.addEventListener("input", syncCopy);
        }

        // Instant FileReader logo preview
        document.querySelectorAll("[data-file-preview]").forEach(function (fileInput) {
            fileInput.addEventListener("change", function () {
                var slot = fileInput.getAttribute("data-file-preview");
                var file = fileInput.files && fileInput.files[0];
                if (!file || !/^image\/(png|jpeg|webp)$/i.test(file.type)) return;
                var reader = new FileReader();
                reader.onload = function (evt) {
                    var src = String(evt.target && evt.target.result || "");
                    if (!src) return;
                    var thumb = document.querySelector('[data-preview-img="' + slot + '"]');
                    if (thumb) thumb.src = src;
                    if (slot === "logo_light" && logoLight) logoLight.src = src;
                    if (slot === "logo_dark" && logoDark) logoDark.src = src;
                };
                reader.readAsDataURL(file);
            });
        });

        // Reset confirmation
        var resetForm = document.getElementById("vt-branding-reset");
        if (resetForm) {
            resetForm.addEventListener("submit", function (evt) {
                var msg = locale === "fa"
                    ? "آیا مطمئن هستید که تنظیمات برند و لوگوها به پیش‌فرض Valhalla بازنشانی شوند؟"
                    : "Reset all branding settings and uploaded logos back to Valhalla defaults?";
                if (!window.confirm(msg)) {
                    evt.preventDefault();
                }
            });
        }

        applyPreviewMode("light");
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
