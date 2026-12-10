/* Valhalla Tutor — CSP-Safe Client-Side Student Search (Tables, Lists, Checkboxes & Selects) */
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

    function normalizeQuery(text) {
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

    function filterContainerItems(input) {
        var selector = input.getAttribute("data-student-search");
        if (!selector) return;
        var container = document.querySelector(selector);
        if (!container) return;

        var query = normalizeQuery(input.value);
        var items = container.querySelectorAll("[data-student-item]");
        var visibleCount = 0;

        items.forEach(function (item) {
            var haystack = normalizeQuery(
                item.getAttribute("data-student-search-text") || item.textContent || ""
            );
            var matched = !query || haystack.indexOf(query) !== -1;
            item.classList.toggle("hidden", !matched);
            if (matched) visibleCount += 1;
        });

        var emptySel = input.getAttribute("data-student-empty");
        var emptyEl = emptySel
            ? document.querySelector(emptySel)
            : container.querySelector("[data-student-empty]");
        if (emptyEl) {
            emptyEl.classList.toggle("hidden", visibleCount > 0 || items.length === 0);
        }
    }

    function filterSelectOptions(input) {
        var selector = input.getAttribute("data-student-select-filter");
        if (!selector) return;
        var select = document.querySelector(selector);
        if (!select) return;

        if (!select._vtCachedOptions) {
            select._vtCachedOptions = Array.from(select.options).map(function (opt) {
                return {
                    value: opt.value,
                    text: opt.textContent,
                    selected: opt.selected,
                    isPlaceholder: opt.value === "",
                    searchNorm: normalizeQuery(opt.textContent),
                };
            });
        }

        var currentValue = select.value;
        var query = normalizeQuery(input.value);
        var fragment = document.createDocumentFragment();

        select._vtCachedOptions.forEach(function (optData) {
            if (optData.isPlaceholder || optData.value === currentValue || !query || optData.searchNorm.indexOf(query) !== -1) {
                var opt = document.createElement("option");
                opt.value = optData.value;
                opt.textContent = optData.text;
                if (optData.value === currentValue) {
                    opt.selected = true;
                }
                fragment.appendChild(opt);
            }
        });

        select.replaceChildren(fragment);
        if (currentValue) {
            select.value = currentValue;
        }
    }

    document.addEventListener("input", function (evt) {
        var target = evt.target;
        if (!target || !target.getAttribute) return;
        if (target.hasAttribute("data-student-search")) {
            filterContainerItems(target);
        } else if (target.hasAttribute("data-student-select-filter")) {
            filterSelectOptions(target);
        }
    });
})();
