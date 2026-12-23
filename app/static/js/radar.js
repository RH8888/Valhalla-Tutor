(function () {
  "use strict";

  function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  function collectRulePayload(form) {
    const checkedValues = (name) =>
      Array.from(form.querySelectorAll(`input[name="${name}"]:checked`)).map((el) => el.value);
    const selectValues = (name) => {
      const sel = form.querySelector(`select[name="${name}"]`);
      if (!sel) return [];
      return Array.from(sel.selectedOptions).map((o) => o.value);
    };
    return {
      is_enabled: !!form.querySelector('input[name="is_enabled"]')?.checked,
      threshold_value: Number(form.querySelector('input[name="threshold_value"]')?.value || 0),
      evaluation_period_days: Number(form.querySelector('input[name="evaluation_period_days"]')?.value || 7),
      priority: form.querySelector('select[name="priority"]')?.value || "medium",
      min_observations: Number(form.querySelector('input[name="min_observations"]')?.value || 0),
      notify_in_app: !!form.querySelector('input[name="notify_in_app"]')?.checked,
      notify_external: !!form.querySelector('input[name="notify_external"]')?.checked,
      respect_rest_days: !!form.querySelector('input[name="respect_rest_days"]')?.checked,
      applicable_grades: checkedValues("applicable_grades"),
      applicable_track_ids: checkedValues("applicable_track_ids"),
      excluded_student_ids: selectValues("excluded_student_ids"),
    };
  }

  function bindPreviewButtons() {
    document.querySelectorAll("[data-radar-preview-btn]").forEach((btn) => {
      if (btn.dataset.bound === "1") return;
      btn.dataset.bound = "1";
      btn.addEventListener("click", async () => {
        const ruleKey = btn.getAttribute("data-radar-preview-btn");
        const form = btn.closest("form");
        const box = form ? form.querySelector("[data-radar-preview-box]") : null;
        if (!ruleKey || !form || !box) return;

        box.classList.remove("hidden");
        box.textContent = btn.getAttribute("data-loading-text") || "...";

        try {
          const resp = await fetch(`/tutor/radar/settings/rules/${encodeURIComponent(ruleKey)}/preview`, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-CSRF-Token": getCsrfToken(),
            },
            body: JSON.stringify(collectRulePayload(form)),
          });
          const data = await resp.json();
          if (!resp.ok) {
            box.textContent = data.detail || "Preview failed.";
            return;
          }
          const isRtl = document.documentElement.getAttribute("dir") === "rtl";
          const summary = isRtl
            ? `پیش‌نمایش: ${data.affected_count} دانش‌آموز متأثر (فعلی: ${data.current_count} | جدید: +${data.newly_affected_count} | رفع‌شونده: ${data.would_resolve_count})`
            : `Preview: ${data.affected_count} affected (current: ${data.current_count} | new: +${data.newly_affected_count} | would resolve: ${data.would_resolve_count})`;
          box.textContent = "";
          const title = document.createElement("div");
          title.className = "font-bold";
          title.textContent = summary;
          box.appendChild(title);

          if (Array.isArray(data.sample_students) && data.sample_students.length > 0) {
            const list = document.createElement("div");
            list.className = "mt-1 text-[11px] opacity-85";
            list.textContent = data.sample_students
              .map((s) => `${s.name} (${s.observed})`)
              .join(" • ");
            box.appendChild(list);
          }
        } catch (_) {
          box.textContent = "Network error while loading preview.";
        }
      });
    });
  }

  function bindConfirmForms() {
    document.querySelectorAll("[data-radar-confirm]").forEach((form) => {
      if (form.dataset.confirmBound === "1") return;
      form.dataset.confirmBound = "1";
      form.addEventListener("submit", (evt) => {
        const msg = form.getAttribute("data-radar-confirm") || "Are you sure?";
        if (!window.confirm(msg)) {
          evt.preventDefault();
        }
      });
    });
  }

  function init() {
    bindPreviewButtons();
    bindConfirmForms();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
