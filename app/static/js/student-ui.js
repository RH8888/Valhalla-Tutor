/* Valhalla Tutor — Student Study Desk Interactions (CSP-safe, HTMX-ready) */
(function () {
    "use strict";

    var KEY_PLAN_VIEW = "valhalla_student_plan_view";
    var RING_CIRCUMFERENCE = 2 * Math.PI * 46;

    function isRtl() {
        return document.documentElement.dir === "rtl";
    }

    function toLocalizedDigits(val) {
        var str = String(val);
        if (!isRtl()) return str;
        var map = ["۰", "۱", "۲", "۳", "۴", "۵", "۶", "۷", "۸", "۹"];
        return str.replace(/\d/g, function (d) { return map[Number(d)]; });
    }

    function formatMinutes(total) {
        var m = Math.max(0, Math.round(Number(total) || 0));
        var h = Math.floor(m / 60);
        var rem = m % 60;
        if (isRtl()) {
            if (h > 0 && rem > 0) return toLocalizedDigits(h) + " ساعت و " + toLocalizedDigits(rem) + " دقیقه";
            if (h > 0) return toLocalizedDigits(h) + " ساعت";
            return toLocalizedDigits(rem) + " دقیقه";
        }
        if (h > 0 && rem > 0) return h + "h " + rem + "m";
        if (h > 0) return h + "h";
        return rem + "m";
    }

    /* ------------------------------------------------------------------
       Delegated Task Controls (Inline Log Drawer, Presets, Description)
       ------------------------------------------------------------------ */
    function closeAllLogDrawers(exceptDrawer) {
        document.querySelectorAll("[data-st-log-drawer]:not([hidden])").forEach(function (drawer) {
            if (drawer === exceptDrawer) return;
            drawer.hidden = true;
            var host = drawer.closest("[data-st-task]");
            if (host) {
                var openBtn = host.querySelector("[data-st-toggle-log='open']");
                if (openBtn) openBtn.hidden = false;
            }
        });
    }

    document.addEventListener("click", function (evt) {
        var target = evt.target;
        if (!target || !target.closest) return;

        // Open / close inline completion log drawer
        var logTrigger = target.closest("[data-st-toggle-log]");
        if (logTrigger) {
            evt.preventDefault();
            var host = logTrigger.closest("[data-st-task]");
            if (!host) return;
            var drawer = host.querySelector("[data-st-log-drawer]");
            var openBtn = host.querySelector("[data-st-toggle-log='open']");
            var mode = logTrigger.getAttribute("data-st-toggle-log");
            if (!drawer) return;

            if (mode === "open") {
                closeAllLogDrawers(drawer);
                drawer.hidden = false;
                if (openBtn) openBtn.hidden = true;
                var input = drawer.querySelector('input[name="actual_duration_minutes"]');
                if (input && typeof input.focus === "function") {
                    window.requestAnimationFrame(function () { input.focus(); input.select(); });
                }
            } else {
                drawer.hidden = true;
                if (openBtn) {
                    openBtn.hidden = false;
                    if (typeof openBtn.focus === "function") openBtn.focus();
                }
            }
            return;
        }

        // Quick duration preset buttons inside log drawer
        var presetBtn = target.closest("[data-st-preset-min]");
        if (presetBtn) {
            var minutes = presetBtn.getAttribute("data-st-preset-min");
            var form = presetBtn.closest("form");
            if (form) {
                var durInput = form.querySelector('input[name="actual_duration_minutes"]');
                if (durInput) {
                    durInput.value = minutes;
                    durInput.dispatchEvent(new Event("input", { bubbles: true }));
                }
            }
            return;
        }

        // Expand / collapse task description
        var descToggle = target.closest("[data-st-toggle-desc]");
        if (descToggle) {
            var card = descToggle.closest("[data-st-task]");
            if (!card) return;
            var desc = card.querySelector("[data-st-task-desc]");
            if (!desc) return;
            var expanded = desc.classList.toggle("is-expanded");
            descToggle.setAttribute("aria-expanded", expanded ? "true" : "false");
            return;
        }

        // Jump from "Next Up" spotlight to task item in checklist
        var jumpBtn = target.closest("[data-st-jump-task]");
        if (jumpBtn) {
            var taskId = jumpBtn.getAttribute("data-st-jump-task");
            var taskEl = document.getElementById("dash-task-item-" + taskId);
            if (taskEl) {
                evt.preventDefault();
                taskEl.scrollIntoView({ behavior: "smooth", block: "center" });
                var trigger = taskEl.querySelector("[data-st-toggle-log='open']");
                if (trigger) {
                    window.setTimeout(function () { trigger.click(); }, 180);
                }
            }
            return;
        }

        // Study Plan view mode toggle (Day Focus / 14-Day Grid)
        var viewBtn = target.closest("[data-st-plan-view-btn]");
        if (viewBtn) {
            setPlanView(viewBtn.getAttribute("data-st-plan-view-btn"), true);
            return;
        }

        // Day selector pill click
        var dayPill = target.closest("[data-st-day-pill]");
        if (dayPill) {
            setActiveDay(dayPill.getAttribute("data-st-day-pill"), true);
            return;
        }

        // Prev / Next day arrows inside day strip
        var dayStep = target.closest("[data-st-day-step]");
        if (dayStep) {
            stepActiveDay(Number(dayStep.getAttribute("data-st-day-step")) || 0);
        }
    });

    document.addEventListener("keydown", function (evt) {
        if (evt.key === "Escape") {
            closeAllLogDrawers(null);
        }
    });

    /* ------------------------------------------------------------------
       Live Dashboard Progress Recalculation on HTMX Task Swap
       ------------------------------------------------------------------ */
    function recalcDashboard(swappedEl) {
        var checklist = document.querySelector("[data-st-dashboard-checklist]");
        if (!checklist) return;

        var tasks = checklist.querySelectorAll("[data-st-task]");
        var total = tasks.length;
        var done = 0;
        var doneMinutes = 0;
        var nextTaskEl = null;

        tasks.forEach(function (el) {
            var isDone = el.getAttribute("data-st-completed") === "1";
            var recMin = Number(el.getAttribute("data-st-rec-min")) || 0;
            var actMin = Number(el.getAttribute("data-st-act-min")) || 0;
            if (isDone) {
                done += 1;
                doneMinutes += actMin > 0 ? actMin : recMin;
            } else if (!nextTaskEl) {
                nextTaskEl = el;
            }
        });

        var remaining = Math.max(0, total - done);
        var pct = total > 0 ? Math.round((done / total) * 100) : 0;

        var pctEl = document.getElementById("st-today-pct");
        if (pctEl) pctEl.textContent = toLocalizedDigits(pct) + (isRtl() ? "٪" : "%");

        var ratioEl = document.getElementById("st-today-ratio");
        if (ratioEl) ratioEl.textContent = toLocalizedDigits(done) + " / " + toLocalizedDigits(total);

        var remEl = document.getElementById("st-today-remaining");
        if (remEl) {
            remEl.textContent = isRtl()
                ? toLocalizedDigits(remaining) + " مورد باقی‌مانده"
                : remaining + " remaining";
        }

        var loggedEl = document.getElementById("st-today-logged-min");
        if (loggedEl) {
            loggedEl.textContent = isRtl()
                ? "ثبت‌شده: " + formatMinutes(doneMinutes)
                : "Logged: " + formatMinutes(doneMinutes);
        }

        var ringEl = document.getElementById("st-ring-progress");
        if (ringEl) {
            var offset = RING_CIRCUMFERENCE * (1 - pct / 100);
            ringEl.style.strokeDashoffset = String(offset);
        }

        var planBar = document.getElementById("st-plan-progress-bar");
        var planPctLabel = document.getElementById("st-plan-pct-label");
        if (planBar && planBar.hasAttribute("data-st-base-done") && planBar.hasAttribute("data-st-base-total")) {
            var otherDone = Number(planBar.getAttribute("data-st-base-done")) || 0;
            var planTotal = Number(planBar.getAttribute("data-st-base-total")) || 0;
            var planDone = otherDone + done;
            var planPct = planTotal > 0 ? Math.round((planDone / planTotal) * 100) : 0;
            planBar.style.transform = "scaleX(" + (planPct / 100) + ")";
            if (planPctLabel) {
                planPctLabel.textContent = toLocalizedDigits(planPct) + (isRtl() ? "٪" : "%");
            }
            var planRatioEl = document.getElementById("st-plan-ratio-label");
            if (planRatioEl) {
                planRatioEl.textContent = toLocalizedDigits(planDone) + " / " + toLocalizedDigits(planTotal);
            }
        }

        var spotlight = document.getElementById("st-next-spotlight");
        if (spotlight) {
            var spotTitle = document.getElementById("st-next-title");
            var spotMeta = document.getElementById("st-next-meta");
            var spotBtn = document.getElementById("st-next-jump-btn");
            if (nextTaskEl) {
                spotlight.classList.remove("is-all-done");
                var titleNode = nextTaskEl.querySelector(".st-task-title");
                var subjName = nextTaskEl.getAttribute("data-st-subject-name") || "";
                var nextRec = Number(nextTaskEl.getAttribute("data-st-rec-min")) || 0;
                var nextId = nextTaskEl.getAttribute("data-st-task-id") || "";
                if (spotTitle && titleNode) spotTitle.textContent = titleNode.textContent.trim();
                if (spotMeta) {
                    spotMeta.textContent = [subjName, formatMinutes(nextRec)].filter(Boolean).join(" • ");
                }
                if (spotBtn) {
                    spotBtn.hidden = false;
                    spotBtn.setAttribute("data-st-jump-task", nextId);
                }
            } else if (total > 0) {
                spotlight.classList.add("is-all-done");
                if (spotTitle) {
                    spotTitle.textContent = isRtl() ? "برنامه امروز کامل شد" : "Today's checklist is complete";
                }
                if (spotMeta) {
                    spotMeta.textContent = formatMinutes(doneMinutes);
                }
                if (spotBtn) spotBtn.hidden = true;
            }
        }

        if (swappedEl && swappedEl.getAttribute("data-st-completed") === "1") {
            swappedEl.classList.add("st-just-completed");
            window.setTimeout(function () {
                swappedEl.classList.remove("st-just-completed");
            }, 460);
        }
    }

    document.body.addEventListener("htmx:afterSwap", function (evt) {
        var target = evt.detail && evt.detail.target ? evt.detail.target : evt.target;
        var el = evt.target;
        if (el && el.hasAttribute && el.hasAttribute("data-st-task") && el.closest("[data-st-dashboard-checklist]")) {
            recalcDashboard(el);
        } else if (target && target.closest && target.closest("[data-st-dashboard-checklist]")) {
            recalcDashboard(null);
        }
    });

    /* ------------------------------------------------------------------
       Study Plan View Mode & Day Selector (/student/plan)
       ------------------------------------------------------------------ */
    function setPlanView(mode, persist) {
        var planRoot = document.getElementById("st-plan-root");
        if (!planRoot) return;
        var next = mode === "grid" ? "grid" : "day";

        var dayView = document.getElementById("st-plan-day-view");
        var gridView = document.getElementById("st-plan-grid-view");
        if (dayView) dayView.hidden = next !== "day";
        if (gridView) gridView.hidden = next !== "grid";

        planRoot.querySelectorAll("[data-st-plan-view-btn]").forEach(function (btn) {
            var active = btn.getAttribute("data-st-plan-view-btn") === next;
            btn.classList.toggle("is-active", active);
            btn.setAttribute("aria-pressed", active ? "true" : "false");
        });

        if (persist) {
            try { localStorage.setItem(KEY_PLAN_VIEW, next); } catch (_) {}
        }
        if (next === "day") {
            var activePill = planRoot.querySelector("[data-st-day-pill].is-active");
            if (activePill && typeof activePill.scrollIntoView === "function") {
                activePill.scrollIntoView({ inline: "center", block: "nearest", behavior: "auto" });
            }
        }
    }

    function setActiveDay(dayIso, scrollPill) {
        var planRoot = document.getElementById("st-plan-root");
        if (!planRoot || !dayIso) return;

        planRoot.querySelectorAll("[data-st-day-pill]").forEach(function (pill) {
            var active = pill.getAttribute("data-st-day-pill") === dayIso;
            pill.classList.toggle("is-active", active);
            pill.setAttribute("aria-selected", active ? "true" : "false");
            if (active && scrollPill && typeof pill.scrollIntoView === "function") {
                pill.scrollIntoView({ inline: "center", block: "nearest", behavior: "smooth" });
            }
        });

        planRoot.querySelectorAll("[data-st-day-panel]").forEach(function (panel) {
            var active = panel.getAttribute("data-st-day-panel") === dayIso;
            panel.hidden = !active;
        });
    }

    function stepActiveDay(delta) {
        var planRoot = document.getElementById("st-plan-root");
        if (!planRoot || !delta) return;
        var pills = Array.prototype.slice.call(planRoot.querySelectorAll("[data-st-day-pill]"));
        if (!pills.length) return;
        var idx = pills.findIndex(function (p) { return p.classList.contains("is-active"); });
        if (idx === -1) idx = 0;
        var nextIdx = Math.max(0, Math.min(pills.length - 1, idx + delta));
        if (nextIdx !== idx) {
            setActiveDay(pills[nextIdx].getAttribute("data-st-day-pill"), true);
        }
    }

    function initPlanPage() {
        var planRoot = document.getElementById("st-plan-root");
        if (!planRoot) return;
        var explicitDay = planRoot.getAttribute("data-st-explicit-day") === "1";
        var saved = null;
        try { saved = localStorage.getItem(KEY_PLAN_VIEW); } catch (_) {}

        var isMobile = window.matchMedia("(max-width: 767px)").matches;
        var initialMode;
        if (explicitDay) {
            initialMode = "day";
        } else if (isMobile) {
            initialMode = "day";
        } else if (saved === "day" || saved === "grid") {
            initialMode = saved;
        } else {
            initialMode = "grid";
        }
        setPlanView(initialMode, false);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initPlanPage);
    } else {
        initPlanPage();
    }
})();
