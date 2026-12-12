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

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initPasswordStrength);
  } else {
    initPasswordStrength();
  }
})();
