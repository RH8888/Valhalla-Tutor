/* Valhalla Tutor — Unified Searchable Student Dropdown Menu & Compact Filter Menu */
(function () {
    "use strict";

    var PERSIAN_MAP = {
        "\u064a": "\u06cc",
        "\u0649": "\u06cc",
        "\u0643": "\u06a9",
        "\u0623": "\u0627",
        "\u0625": "\u0627",
        "\u0622": "\u0627",
        "\u0629": "\u0647",
        "\u200c": " ",
    };
    var DIGITS_MAP = {
        "۰": "0", "۱": "1", "۲": "2", "۳": "3", "۴": "4",
        "۵": "5", "۶": "6", "۷": "7", "۸": "8", "۹": "9",
        "٠": "0", "١": "1", "٢": "2", "٣": "3", "٤": "4",
        "٥": "5", "٦": "6", "٧": "7", "٨": "8", "٩": "9",
    };
    var PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹";

    function isRtl() {
        return document.documentElement.dir === "rtl";
    }

    function toLocalizedDigits(val) {
        var s = String(val);
        if (!isRtl()) return s;
        return s.replace(/[0-9]/g, function (d) {
            return PERSIAN_DIGITS[Number(d)];
        });
    }

    function normalizeText(text) {
        if (!text) return "";
        return String(text)
            .toLowerCase()
            .replace(/[\u064a\u0649\u0643\u0623\u0625\u0622\u0629\u200c]/g, function (ch) {
                return PERSIAN_MAP[ch] || ch;
            })
            .replace(/[۰-۹٠-٩]/g, function (d) {
                return DIGITS_MAP[d] || d;
            })
            .replace(/\s+/g, " ")
            .trim();
    }

    function normalizeGrade(raw) {
        var norm = normalizeText(raw);
        if (norm === "دهم" || norm === "10") return "10";
        if (norm === "یازدهم" || norm === "11") return "11";
        if (norm === "دوازدهم" || norm === "12") return "12";
        if (norm.indexOf("konkur") !== -1 || norm.indexOf("کنکور") !== -1 || norm.indexOf("graduate") !== -1 || norm.indexOf("فارغ") !== -1) return "konkur";
        return norm;
    }

    function gradeLabel(gradeCode) {
        var fa = isRtl();
        if (gradeCode === "10") return fa ? "پایه دهم" : "Grade 10";
        if (gradeCode === "11") return fa ? "پایه یازدهم" : "Grade 11";
        if (gradeCode === "12") return fa ? "پایه دوازدهم" : "Grade 12";
        if (gradeCode === "konkur") return fa ? "فارغ‌التحصیل" : "Graduate";
        return gradeCode;
    }

    function sortGradeItems(rawGrades) {
        var gradeOrder = ["10", "11", "12", "konkur"];
        return Array.from(rawGrades)
            .sort(function (a, b) {
                var ia = gradeOrder.indexOf(a);
                var ib = gradeOrder.indexOf(b);
                if (ia !== -1 && ib !== -1) return ia - ib;
                if (ia !== -1) return -1;
                if (ib !== -1) return 1;
                return a.localeCompare(b);
            })
            .map(function (g) { return { value: g, label: gradeLabel(g) }; });
    }

    function closeAllMenus(exceptMenu) {
        document.querySelectorAll("[data-vt-student-menu-panel]").forEach(function (panel) {
            if (panel !== exceptMenu) {
                panel.classList.add("hidden");
            }
        });
    }

    document.addEventListener("click", function (evt) {
        var inside = evt.target && evt.target.closest ? evt.target.closest("[data-vt-student-menu-wrap]") : null;
        if (!inside) {
            closeAllMenus(null);
        }
    });

    document.addEventListener("keydown", function (evt) {
        if (evt.key === "Escape") {
            closeAllMenus(null);
        }
    });

    function styleMenuChip(btn, active) {
        btn.className = "px-2 py-1 rounded-lg text-[11px] font-bold border transition cursor-pointer whitespace-nowrap " + (
            active
                ? "bg-indigo-600 text-white border-indigo-600"
                : "bg-slate-50 text-slate-600 border-slate-200 hover:bg-slate-100"
        );
        btn.setAttribute("aria-pressed", active ? "true" : "false");
    }

    function buildFilterMenuSection(titleText, items, activeValue, allLabel, onPick) {
        var sec = document.createElement("div");
        sec.className = "space-y-1.5";
        var lbl = document.createElement("div");
        lbl.className = "text-[10px] font-bold uppercase tracking-wider text-slate-400";
        lbl.textContent = titleText;
        sec.appendChild(lbl);

        var row = document.createElement("div");
        row.className = "flex flex-wrap gap-1";

        var allBtn = document.createElement("button");
        allBtn.type = "button";
        allBtn.textContent = allLabel;
        styleMenuChip(allBtn, !activeValue);
        allBtn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            onPick("");
        });
        row.appendChild(allBtn);

        items.forEach(function (it) {
            var b = document.createElement("button");
            b.type = "button";
            b.textContent = it.label;
            styleMenuChip(b, activeValue === it.value);
            b.addEventListener("click", function (ev) {
                ev.stopPropagation();
                onPick(activeValue === it.value ? "" : it.value);
            });
            row.appendChild(b);
        });

        sec.appendChild(row);
        return sec;
    }

    /* 1. Table / List / Checkbox Search + Filter Dropdown Menu */
    function initTableFilterBar(bar, searchInput) {
        var container = document.querySelector(searchInput.getAttribute("data-student-search"));
        if (!container) return;

        var items = container.querySelectorAll("[data-student-item]");
        var rawGrades = new Set();
        var rawTracks = new Map();
        items.forEach(function (item) {
            var g = normalizeGrade(item.getAttribute("data-student-grade") || "");
            if (g) rawGrades.add(g);
            var tr = (item.getAttribute("data-student-track") || "").trim();
            if (tr) rawTracks.set(normalizeText(tr), tr);
        });

        var gradeItems = sortGradeItems(rawGrades);
        var trackItems = Array.from(rawTracks.entries()).map(function (p) { return { value: p[0], label: p[1] }; });

        var oldGradeWrap = bar.querySelector("[data-grade-filter]");
        var oldTrackWrap = bar.querySelector("[data-track-filter]");
        if (oldGradeWrap && oldGradeWrap.parentElement) {
            var parentRow = oldGradeWrap.parentElement;
            if (parentRow && !parentRow.hasAttribute("data-student-filter-bar")) {
                parentRow.classList.add("hidden");
            }
        }
        if (oldGradeWrap) oldGradeWrap.classList.add("hidden");
        if (oldTrackWrap) oldTrackWrap.classList.add("hidden");

        var state = { grade: "", track: "" };
        var fa = isRtl();

        var menuWrap = null;
        var menuBtnLabel = null;
        var menuPanel = null;
        var menuContent = null;

        if (gradeItems.length || trackItems.length) {
            menuWrap = document.createElement("div");
            menuWrap.className = "relative inline-block";
            menuWrap.setAttribute("data-vt-student-menu-wrap", "1");

            var trigger = document.createElement("button");
            trigger.type = "button";
            trigger.className = "inline-flex items-center gap-1.5 px-3 py-2 rounded-xl border border-slate-300 bg-white hover:bg-slate-50 text-xs font-bold text-slate-700 transition cursor-pointer";

            menuBtnLabel = document.createElement("span");
            menuBtnLabel.textContent = fa ? "فیلتر" : "Filter";
            trigger.appendChild(menuBtnLabel);

            var chev = document.createElement("span");
            chev.className = "text-[10px] text-slate-400";
            chev.textContent = "▾";
            trigger.appendChild(chev);

            menuPanel = document.createElement("div");
            menuPanel.className = "hidden absolute end-0 top-full mt-1.5 w-64 rounded-xl bg-white border border-slate-200 shadow-xl p-3 z-40 space-y-3";
            menuPanel.setAttribute("data-vt-student-menu-panel", "1");

            menuContent = document.createElement("div");
            menuContent.className = "space-y-2.5";
            menuPanel.appendChild(menuContent);

            trigger.addEventListener("click", function (ev) {
                ev.stopPropagation();
                var willOpen = menuPanel.classList.contains("hidden");
                closeAllMenus(menuPanel);
                menuPanel.classList.toggle("hidden", !willOpen);
            });

            menuWrap.appendChild(trigger);
            menuWrap.appendChild(menuPanel);
            searchInput.insertAdjacentElement("afterend", menuWrap);
        }

        function updateTableFilter() {
            var q = normalizeText(searchInput.value);
            var total = items.length;
            var visible = 0;

            items.forEach(function (item) {
                var tMatch = !q || normalizeText(
                    item.getAttribute("data-student-search-text") || item.textContent || ""
                ).indexOf(q) !== -1;
                var gMatch = !state.grade || normalizeGrade(item.getAttribute("data-student-grade") || "") === state.grade;
                var trMatch = !state.track || normalizeText(item.getAttribute("data-student-track") || "") === state.track;
                var show = tMatch && gMatch && trMatch;
                item.classList.toggle("hidden", !show);
                if (show) visible += 1;
            });

            var countEl = bar.querySelector("[data-student-count]");
            if (countEl) {
                countEl.textContent = toLocalizedDigits(visible) + " / " + toLocalizedDigits(total);
            }
            if (menuBtnLabel) {
                var activeCount = (state.grade ? 1 : 0) + (state.track ? 1 : 0);
                var baseLbl = fa ? "فیلتر" : "Filter";
                menuBtnLabel.textContent = activeCount > 0
                    ? baseLbl + " (" + toLocalizedDigits(activeCount) + ")"
                    : baseLbl;
            }
        }

        function renderFilterMenu() {
            if (!menuContent) return;
            var nodes = [];
            if (gradeItems.length) {
                nodes.push(buildFilterMenuSection(
                    fa ? "پایه تحصیلی" : "Grade",
                    gradeItems,
                    state.grade,
                    fa ? "همه" : "All",
                    function (val) {
                        state.grade = val;
                        renderFilterMenu();
                        updateTableFilter();
                    }
                ));
            }
            if (trackItems.length) {
                nodes.push(buildFilterMenuSection(
                    fa ? "رشته تحصیلی" : "Track",
                    trackItems,
                    state.track,
                    fa ? "همه" : "All",
                    function (val) {
                        state.track = val;
                        renderFilterMenu();
                        updateTableFilter();
                    }
                ));
            }
            if (state.grade || state.track) {
                var resetBtn = document.createElement("button");
                resetBtn.type = "button";
                resetBtn.className = "w-full py-1.5 rounded-lg text-[11px] font-bold text-rose-600 bg-rose-50 hover:bg-rose-100 border border-rose-200 transition cursor-pointer";
                resetBtn.textContent = fa ? "پاک کردن فیلترها" : "Clear Filters";
                resetBtn.addEventListener("click", function (ev) {
                    ev.stopPropagation();
                    state.grade = "";
                    state.track = "";
                    renderFilterMenu();
                    updateTableFilter();
                });
                nodes.push(resetBtn);
            }
            menuContent.replaceChildren.apply(menuContent, nodes);
        }

        searchInput.addEventListener("input", updateTableFilter);
        renderFilterMenu();
        updateTableFilter();
    }

    /* 2. Unified Searchable Combobox Menu for <select> Student Pickers */
    function initSelectCombobox(bar, rawInput) {
        var select = document.querySelector(rawInput.getAttribute("data-student-select-filter"));
        if (!select) return;

        var fa = isRtl();
        var optionsData = Array.from(select.options).map(function (opt) {
            return {
                value: opt.value,
                text: opt.textContent.trim(),
                isPlaceholder: opt.value === "",
                searchNorm: normalizeText(opt.textContent),
                gradeNorm: normalizeGrade(opt.getAttribute("data-student-grade") || ""),
                trackRaw: (opt.getAttribute("data-student-track") || "").trim(),
                trackNorm: normalizeText(opt.getAttribute("data-student-track") || ""),
            };
        });

        var rawGrades = new Set();
        var rawTracks = new Map();
        optionsData.forEach(function (o) {
            if (o.isPlaceholder) return;
            if (o.gradeNorm) rawGrades.add(o.gradeNorm);
            if (o.trackRaw) rawTracks.set(o.trackNorm, o.trackRaw);
        });
        var gradeItems = sortGradeItems(rawGrades);
        var trackItems = Array.from(rawTracks.entries()).map(function (p) { return { value: p[0], label: p[1] }; });

        // Hide raw input, raw pill containers, and native <select> (keep native <select> in DOM for form submit!)
        rawInput.classList.add("hidden");
        select.classList.add("hidden");
        var oldGradeWrap = bar.querySelector("[data-grade-filter]");
        var oldTrackWrap = bar.querySelector("[data-track-filter]");
        if (oldGradeWrap && oldGradeWrap.parentElement && !oldGradeWrap.parentElement.hasAttribute("data-student-filter-bar")) {
            oldGradeWrap.parentElement.classList.add("hidden");
        }
        if (oldGradeWrap) oldGradeWrap.classList.add("hidden");
        if (oldTrackWrap) oldTrackWrap.classList.add("hidden");

        var state = { query: "", grade: "", track: "" };

        var wrap = document.createElement("div");
        wrap.className = "relative w-full";
        wrap.setAttribute("data-vt-student-menu-wrap", "1");

        var trigger = document.createElement("button");
        trigger.type = "button";
        trigger.className = "w-full flex items-center justify-between gap-2 px-3 py-2 rounded-xl border border-slate-300 bg-white hover:bg-slate-50 text-xs sm:text-sm font-semibold text-slate-800 transition cursor-pointer text-start";

        var triggerText = document.createElement("span");
        triggerText.className = "truncate";
        trigger.appendChild(triggerText);

        var chev = document.createElement("span");
        chev.className = "text-xs text-slate-400 shrink-0";
        chev.textContent = "▾";
        trigger.appendChild(chev);

        var panel = document.createElement("div");
        panel.className = "hidden absolute start-0 end-0 top-full mt-1.5 rounded-xl bg-white border border-slate-200 shadow-2xl z-50 overflow-hidden";
        panel.setAttribute("data-vt-student-menu-panel", "1");

        var panelHeader = document.createElement("div");
        panelHeader.className = "p-2.5 border-b border-slate-100 bg-slate-50/80 space-y-2";

        var menuSearch = document.createElement("input");
        menuSearch.type = "search";
        menuSearch.placeholder = fa ? "جستجوی دانش‌آموز..." : "Search student...";
        menuSearch.className = "w-full px-3 py-1.5 rounded-lg border border-slate-300 bg-white text-xs text-slate-900 focus:ring-2 focus:ring-indigo-500 focus:border-indigo-500";
        panelHeader.appendChild(menuSearch);

        var filtersWrap = document.createElement("div");
        filtersWrap.className = "space-y-1.5";
        panelHeader.appendChild(filtersWrap);

        var listEl = document.createElement("div");
        listEl.className = "max-h-56 overflow-y-auto divide-y divide-slate-100";

        panel.appendChild(panelHeader);
        panel.appendChild(listEl);
        wrap.appendChild(trigger);
        wrap.appendChild(panel);
        select.insertAdjacentElement("afterend", wrap);

        function syncTriggerLabel() {
            var currentVal = select.value;
            var match = optionsData.find(function (o) { return o.value === currentVal; });
            triggerText.textContent = match ? match.text : (fa ? "انتخاب دانش‌آموز..." : "Select student...");
        }

        function renderFilters() {
            var nodes = [];
            if (gradeItems.length) {
                nodes.push(buildFilterMenuSection(
                    fa ? "پایه" : "Grade",
                    gradeItems,
                    state.grade,
                    fa ? "همه" : "All",
                    function (val) {
                        state.grade = val;
                        renderFilters();
                        renderOptions();
                    }
                ));
            }
            if (trackItems.length) {
                nodes.push(buildFilterMenuSection(
                    fa ? "رشته" : "Track",
                    trackItems,
                    state.track,
                    fa ? "همه" : "All",
                    function (val) {
                        state.track = val;
                        renderFilters();
                        renderOptions();
                    }
                ));
            }
            filtersWrap.classList.toggle("hidden", nodes.length === 0);
            filtersWrap.replaceChildren.apply(filtersWrap, nodes);
        }

        function renderOptions() {
            var q = normalizeText(state.query);
            var currentVal = select.value;
            var rows = [];
            var total = 0;
            var visible = 0;

            optionsData.forEach(function (o) {
                if (!o.isPlaceholder) total += 1;
                var show = o.isPlaceholder
                    ? (!q && !state.grade && !state.track)
                    : ((!q || o.searchNorm.indexOf(q) !== -1) &&
                       (!state.grade || o.gradeNorm === state.grade) &&
                       (!state.track || o.trackNorm === state.track));

                if (!o.isPlaceholder && show) visible += 1;
                if (!show) return;

                var btn = document.createElement("button");
                btn.type = "button";
                var isSelected = o.value === currentVal;
                btn.className = "w-full px-3 py-2 text-start text-xs flex items-center justify-between gap-2 transition cursor-pointer " + (
                    isSelected
                        ? "bg-indigo-50 text-indigo-700 font-bold"
                        : "text-slate-700 hover:bg-slate-50"
                );

                var left = document.createElement("span");
                left.className = "truncate";
                left.textContent = o.text;
                btn.appendChild(left);

                var right = document.createElement("span");
                right.className = "flex items-center gap-1 shrink-0";
                if (o.trackRaw) {
                    var badge = document.createElement("span");
                    badge.className = "px-1.5 py-0.5 rounded bg-slate-100 text-slate-500 text-[10px] font-semibold";
                    badge.textContent = o.trackRaw;
                    right.appendChild(badge);
                }
                if (isSelected) {
                    var chk = document.createElement("span");
                    chk.className = "text-indigo-600 font-bold";
                    chk.textContent = "✓";
                    right.appendChild(chk);
                }
                btn.appendChild(right);

                btn.addEventListener("click", function (ev) {
                    ev.stopPropagation();
                    var changed = select.value !== o.value;
                    select.value = o.value;
                    syncTriggerLabel();
                    panel.classList.add("hidden");
                    if (changed) {
                        select.dispatchEvent(new Event("change", { bubbles: true }));
                    }
                });
                rows.push(btn);
            });

            if (!rows.length) {
                var empty = document.createElement("div");
                empty.className = "px-3 py-4 text-center text-xs text-slate-400";
                empty.textContent = fa ? "دانش‌آموزی یافت نشد." : "No matching students.";
                rows.push(empty);
            }

            listEl.replaceChildren.apply(listEl, rows);
            var countEl = bar.querySelector("[data-student-count]");
            if (countEl) {
                countEl.textContent = toLocalizedDigits(visible) + " / " + toLocalizedDigits(total);
            }
        }

        trigger.addEventListener("click", function (ev) {
            ev.stopPropagation();
            var willOpen = panel.classList.contains("hidden");
            closeAllMenus(panel);
            panel.classList.toggle("hidden", !willOpen);
            if (willOpen) {
                renderOptions();
                menuSearch.focus();
            }
        });

        menuSearch.addEventListener("input", function () {
            state.query = menuSearch.value;
            renderOptions();
        });

        syncTriggerLabel();
        renderFilters();
        renderOptions();
    }

    function initFilterBar(bar) {
        if (!bar || bar.dataset.vtFilterInit === "1") return;
        bar.dataset.vtFilterInit = "1";

        var tableInput = bar.querySelector("[data-student-search]");
        if (tableInput) {
            initTableFilterBar(bar, tableInput);
            return;
        }
        var selectInput = bar.querySelector("[data-student-select-filter]");
        if (selectInput) {
            initSelectCombobox(bar, selectInput);
        }
    }

    function initAll(root) {
        var scope = root && root.querySelectorAll ? root : document;
        scope.querySelectorAll("[data-student-filter-bar]").forEach(initFilterBar);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () { initAll(document); });
    } else {
        initAll(document);
    }
    document.addEventListener("htmx:afterSwap", function (evt) {
        initAll(evt && evt.target ? evt.target : document);
    });
})();
