/* Valhalla Tutor — CSP-Safe Client-Side Student Search + Grade & Track Pill Filters */
(function () {
    "use strict";

    var PERSIAN_MAP = {
        "\u064a": "\u06cc", // ي -> ی
        "\u0649": "\u06cc", // ى -> ی
        "\u0643": "\u06a9", // ك -> ک
        "\u0623": "\u0627", // أ -> ا
        "\u0625": "\u0627", // إ -> ا
        "\u0622": "\u0627", // آ -> ا
        "\u0629": "\u0647", // ة -> ه
        "\u200c": " ",      // ZWNJ -> space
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
        if (norm.indexOf("konkur") !== -1 || norm.indexOf("کنکور") !== -1) return "konkur";
        return norm;
    }

    function gradeLabel(gradeCode) {
        var fa = isRtl();
        if (gradeCode === "10") return fa ? "دهم (۱۰)" : "Grade 10";
        if (gradeCode === "11") return fa ? "یازدهم (۱۱)" : "Grade 11";
        if (gradeCode === "12") return fa ? "دوازدهم (۱۲)" : "Grade 12";
        if (gradeCode === "konkur") return fa ? "کنکور" : "Konkur";
        return gradeCode;
    }

    function getBarState(bar) {
        if (!bar._vtFilterState) {
            bar._vtFilterState = { grade: "", track: "" };
        }
        return bar._vtFilterState;
    }

    function applyBarFilters(bar) {
        var state = getBarState(bar);
        var input = bar.querySelector("[data-student-search], [data-student-select-filter]");
        if (!input) return;

        var query = normalizeText(input.value);
        var gradeFilter = state.grade;
        var trackFilter = normalizeText(state.track);
        var total = 0;
        var visible = 0;

        if (input.hasAttribute("data-student-search")) {
            var container = document.querySelector(input.getAttribute("data-student-search"));
            if (!container) return;
            var items = container.querySelectorAll("[data-student-item]");
            total = items.length;

            items.forEach(function (item) {
                var textMatch = !query || normalizeText(
                    item.getAttribute("data-student-search-text") || item.textContent || ""
                ).indexOf(query) !== -1;
                var itemGrade = normalizeGrade(item.getAttribute("data-student-grade") || "");
                var gradeMatch = !gradeFilter || itemGrade === gradeFilter;
                var itemTrack = normalizeText(item.getAttribute("data-student-track") || "");
                var trackMatch = !trackFilter || itemTrack === trackFilter;

                var show = textMatch && gradeMatch && trackMatch;
                item.classList.toggle("hidden", !show);
                if (show) visible += 1;
            });

            var emptySel = input.getAttribute("data-student-empty");
            var emptyEl = emptySel
                ? document.querySelector(emptySel)
                : container.querySelector("[data-student-empty]");
            if (emptyEl) {
                emptyEl.classList.toggle("hidden", visible > 0 || total === 0);
            }
        } else if (input.hasAttribute("data-student-select-filter")) {
            var select = document.querySelector(input.getAttribute("data-student-select-filter"));
            if (!select) return;
            ensureSelectCached(select);

            var currentValue = select.value;
            var fragment = document.createDocumentFragment();
            select._vtCachedOptions.forEach(function (optData) {
                if (optData.isPlaceholder) {
                    var ph = document.createElement("option");
                    ph.value = optData.value;
                    ph.textContent = optData.text;
                    if (currentValue === optData.value) ph.selected = true;
                    fragment.appendChild(ph);
                    return;
                }
                total += 1;
                var textMatch = !query || optData.searchNorm.indexOf(query) !== -1;
                var gradeMatch = !gradeFilter || optData.gradeNorm === gradeFilter;
                var trackMatch = !trackFilter || optData.trackNorm === trackFilter;
                var show = textMatch && gradeMatch && trackMatch;
                if (show) visible += 1;

                if (show || optData.value === currentValue) {
                    var opt = document.createElement("option");
                    opt.value = optData.value;
                    opt.textContent = optData.text;
                    if (optData.value === currentValue) opt.selected = true;
                    fragment.appendChild(opt);
                }
            });
            select.replaceChildren(fragment);
            if (currentValue) select.value = currentValue;
        }

        var countEl = bar.querySelector("[data-student-count]");
        if (countEl) {
            countEl.textContent = toLocalizedDigits(visible) + " / " + toLocalizedDigits(total);
        }
    }

    function ensureSelectCached(select) {
        if (select._vtCachedOptions) return;
        select._vtCachedOptions = Array.from(select.options).map(function (opt) {
            return {
                value: opt.value,
                text: opt.textContent,
                isPlaceholder: opt.value === "",
                searchNorm: normalizeText(opt.textContent),
                gradeNorm: normalizeGrade(opt.getAttribute("data-student-grade") || ""),
                trackNorm: normalizeText(opt.getAttribute("data-student-track") || ""),
            };
        });
    }

    function stylePill(btn, active) {
        btn.className = "px-2.5 py-1 rounded-full text-[11px] font-bold border transition cursor-pointer whitespace-nowrap " + (
            active
                ? "bg-indigo-600 text-white border-indigo-600 shadow-2xs"
                : "bg-slate-50 text-slate-600 border-slate-200 hover:bg-slate-100"
        );
        btn.setAttribute("aria-pressed", active ? "true" : "false");
    }

    function buildPillRow(wrap, items, activeValue, allLabel, onPick) {
        if (!wrap) return;
        if (!items.length) {
            wrap.classList.add("hidden");
            return;
        }
        wrap.classList.remove("hidden");

        var buttons = [];
        var allBtn = document.createElement("button");
        allBtn.type = "button";
        allBtn.textContent = allLabel;
        stylePill(allBtn, !activeValue);
        allBtn.addEventListener("click", function () {
            onPick("");
        });
        buttons.push(allBtn);

        items.forEach(function (it) {
            var b = document.createElement("button");
            b.type = "button";
            b.textContent = it.label;
            stylePill(b, activeValue === it.value);
            b.addEventListener("click", function () {
                onPick(activeValue === it.value ? "" : it.value);
            });
            buttons.push(b);
        });

        wrap.replaceChildren.apply(wrap, buttons);
    }

    function initFilterBar(bar) {
        if (!bar || bar.dataset.vtFilterInit === "1") return;
        bar.dataset.vtFilterInit = "1";

        var input = bar.querySelector("[data-student-search], [data-student-select-filter]");
        if (!input) return;

        var rawGrades = new Set();
        var rawTracks = new Map();

        if (input.hasAttribute("data-student-search")) {
            var container = document.querySelector(input.getAttribute("data-student-search"));
            if (container) {
                container.querySelectorAll("[data-student-item]").forEach(function (item) {
                    var g = normalizeGrade(item.getAttribute("data-student-grade") || "");
                    if (g) rawGrades.add(g);
                    var tr = (item.getAttribute("data-student-track") || "").trim();
                    if (tr) rawTracks.set(normalizeText(tr), tr);
                });
            }
        } else if (input.hasAttribute("data-student-select-filter")) {
            var select = document.querySelector(input.getAttribute("data-student-select-filter"));
            if (select) {
                ensureSelectCached(select);
                select._vtCachedOptions.forEach(function (o) {
                    if (o.isPlaceholder) return;
                    if (o.gradeNorm) rawGrades.add(o.gradeNorm);
                    var rawOpt = Array.from(select.options).find(function (x) { return x.value === o.value; });
                    var tr = rawOpt ? (rawOpt.getAttribute("data-student-track") || "").trim() : "";
                    if (tr) rawTracks.set(o.trackNorm, tr);
                });
            }
        }

        var gradeOrder = ["10", "11", "12", "konkur"];
        var gradeItems = Array.from(rawGrades)
            .sort(function (a, b) {
                var ia = gradeOrder.indexOf(a);
                var ib = gradeOrder.indexOf(b);
                if (ia !== -1 && ib !== -1) return ia - ib;
                if (ia !== -1) return -1;
                if (ib !== -1) return 1;
                return a.localeCompare(b);
            })
            .map(function (g) { return { value: g, label: gradeLabel(g) }; });

        var trackItems = Array.from(rawTracks.entries()).map(function (pair) {
            return { value: pair[0], label: pair[1] };
        });

        var state = getBarState(bar);
        var gradeWrap = bar.querySelector("[data-grade-filter]");
        var trackWrap = bar.querySelector("[data-track-filter]");

        function renderPills() {
            var fa = isRtl();
            buildPillRow(gradeWrap, gradeItems, state.grade, fa ? "همه پایه‌ها" : "All Grades", function (val) {
                state.grade = val;
                renderPills();
                applyBarFilters(bar);
            });
            buildPillRow(trackWrap, trackItems, state.track, fa ? "همه رشته‌ها" : "All Tracks", function (val) {
                state.track = val;
                renderPills();
                applyBarFilters(bar);
            });
        }

        renderPills();
        applyBarFilters(bar);
    }

    function initAll(root) {
        var scope = root && root.querySelectorAll ? root : document;
        scope.querySelectorAll("[data-student-filter-bar]").forEach(initFilterBar);
    }

    document.addEventListener("input", function (evt) {
        var target = evt.target;
        if (!target || !target.closest) return;
        var bar = target.closest("[data-student-filter-bar]");
        if (bar) {
            applyBarFilters(bar);
        }
    });

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () { initAll(document); });
    } else {
        initAll(document);
    }
    document.addEventListener("htmx:afterSwap", function (evt) {
        initAll(evt && evt.target ? evt.target : document);
    });
})();
