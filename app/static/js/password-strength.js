(function () {
  "use strict";

  const RULES = {
    length: (val) => val.length >= 8 && val.length <= 128,
    upper: (val) => /[A-Z]/.test(val),
    lower: (val) => /[a-z]/.test(val),
    symbol: (val) => /[^A-Za-z0-9]/.test(val),
  };

  function updateChecklist(input, listEl) {
    const val = input.value || "";
    const items = listEl.querySelectorAll("[data-pw-rule]");
    let allPassed = true;

    items.forEach((item) => {
      const ruleName = item.getAttribute("data-pw-rule");
      const checkFn = RULES[ruleName];
      const passed = typeof checkFn === "function" ? checkFn(val) : false;
      if (!passed) allPassed = false;

      const icon = item.querySelector("[data-pw-icon]");
      if (passed) {
        item.classList.remove("text-slate-500");
        item.classList.add("text-emerald-600", "font-medium");
        if (icon) icon.textContent = "✓";
      } else {
        item.classList.remove("text-emerald-600", "font-medium");
        item.classList.add("text-slate-500");
        if (icon) icon.textContent = "○";
      }
    });

    if (val.length > 0 && !allPassed) {
      input.setAttribute("aria-invalid", "true");
    } else {
      input.removeAttribute("aria-invalid");
    }
  }

  function initPasswordStrength() {
    document.querySelectorAll("[data-password-rules-for]").forEach((listEl) => {
      if (listEl.dataset.pwBound === "1") return;
      const targetId = listEl.getAttribute("data-password-rules-for");
      const input = targetId ? document.getElementById(targetId) : null;
      if (!input) return;

      listEl.dataset.pwBound = "1";
      const handler = () => updateChecklist(input, listEl);
      input.addEventListener("input", handler);
      handler();
    });
  }

  function initPasswordToggles() {
    document.querySelectorAll("[data-password-toggle]").forEach((btn) => {
      if (btn.dataset.pwToggleBound === "1") return;
      const targetId = btn.getAttribute("data-password-toggle");
      const input = targetId ? document.getElementById(targetId) : null;
      if (!input) return;

      btn.dataset.pwToggleBound = "1";
      btn.addEventListener("click", () => {
        const show = input.type === "password";
        input.type = show ? "text" : "password";
        btn.setAttribute("aria-pressed", show ? "true" : "false");
        const nextLabel = btn.getAttribute(show ? "data-hide-label" : "data-show-label");
        if (nextLabel) btn.setAttribute("aria-label", nextLabel);

        const openIcon = btn.querySelector("[data-pw-eye-open]");
        const closedIcon = btn.querySelector("[data-pw-eye-closed]");
        if (openIcon) openIcon.classList.toggle("hidden", show);
        if (closedIcon) closedIcon.classList.toggle("hidden", !show);
      });
    });
  }

  function initAll() {
    initPasswordStrength();
    initPasswordToggles();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }

  if (document.body) {
    document.body.addEventListener("htmx:afterSwap", initAll);
  } else {
    document.addEventListener("DOMContentLoaded", () => {
      if (document.body) document.body.addEventListener("htmx:afterSwap", initAll);
    });
  }
})();
