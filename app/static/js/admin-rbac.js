/* Valhalla-Tutor Multi-Admin RBAC UI Controller */
(function () {
    "use strict";

    function initPermissionMatrix(root) {
        if (!root) return;
        const searchInput = root.querySelector("[data-pm-search]");
        const filterBtns = root.querySelectorAll("[data-pm-filter]");
        const selectAllBtn = root.querySelector("[data-pm-select-all]");
        const clearAllBtn = root.querySelector("[data-pm-clear-all]");
        const totalBadge = root.querySelector("[data-pm-total-count]");
        const sensitiveBadge = root.querySelector("[data-pm-sensitive-count]");
        const previewEl = root.querySelector("[data-pm-preview]");
        const emptyEl = root.querySelector("[data-pm-empty]");
        const domainCards = root.querySelectorAll("[data-pm-domain]");
        let activeFilter = "all";

        const metaScript = root.querySelector("[data-pm-meta]");
        let permMeta = {};
        if (metaScript) {
            try {
                permMeta = JSON.parse(metaScript.textContent || "{}");
            } catch (_) {
                permMeta = {};
            }
        }

        function getCheckboxes() {
            return Array.from(root.querySelectorAll('input[type="checkbox"][data-pm-key]'));
        }

        function updateCountsAndPreview() {
            const cbs = getCheckboxes();
            const checked = cbs.filter((cb) => cb.checked);
            if (totalBadge) {
                totalBadge.textContent = `${checked.length} / ${cbs.length}`;
            }
            const sensCount = checked.filter((cb) => cb.dataset.pmSensitive === "1").length;
            if (sensitiveBadge) {
                sensitiveBadge.textContent = String(sensCount);
                const sensWrap = sensitiveBadge.closest("[data-pm-sensitive-wrap]");
                if (sensWrap) {
                    sensWrap.classList.toggle("hidden", sensCount === 0);
                }
            }

            domainCards.forEach((card) => {
                const groupCbs = Array.from(card.querySelectorAll('input[type="checkbox"][data-pm-key]'));
                const groupChecked = groupCbs.filter((cb) => cb.checked).length;
                const counter = card.querySelector("[data-pm-domain-count]");
                if (counter) {
                    counter.textContent = `${groupChecked} / ${groupCbs.length}`;
                }
            });

            if (previewEl) {
                if (checked.length === 0) {
                    previewEl.innerHTML = `<p class="text-xs text-slate-400">${previewEl.dataset.emptyText || "No permissions selected."}</p>`;
                } else {
                    const grouped = {};
                    checked.forEach((cb) => {
                        const key = cb.dataset.pmKey;
                        const info = permMeta[key] || { domain_label: cb.dataset.pmDomainLabel || "Other", label: key };
                        const dom = info.domain_label || cb.dataset.pmDomainLabel || "Other";
                        if (!grouped[dom]) grouped[dom] = [];
                        grouped[dom].push({
                            key,
                            label: info.label || key,
                            sensitive: cb.dataset.pmSensitive === "1",
                            ownerOnly: cb.dataset.pmOwnerOnly === "1",
                        });
                    });
                    const frag = document.createDocumentFragment();
                    Object.keys(grouped).forEach((dom) => {
                        const block = document.createElement("div");
                        block.className = "space-y-1";
                        const title = document.createElement("div");
                        title.className = "text-[11px] font-bold text-slate-700";
                        title.textContent = dom;
                        block.appendChild(title);
                        const wrap = document.createElement("div");
                        wrap.className = "flex flex-wrap gap-1";
                        grouped[dom].forEach((item) => {
                            const chip = document.createElement("span");
                            chip.className =
                                "inline-flex items-center px-2 py-0.5 rounded-md text-[10px] font-semibold border " +
                                (item.ownerOnly
                                    ? "bg-rose-50 text-rose-700 border-rose-200"
                                    : item.sensitive
                                      ? "bg-amber-50 text-amber-800 border-amber-200"
                                      : "bg-indigo-50 text-indigo-700 border-indigo-200");
                            chip.textContent = item.label;
                            wrap.appendChild(chip);
                        });
                        block.appendChild(wrap);
                        frag.appendChild(block);
                    });
                    previewEl.innerHTML = "";
                    previewEl.appendChild(frag);
                }
            }
        }

        function applyFilters() {
            const q = (searchInput ? searchInput.value : "").trim().toLowerCase();
            let visibleDomains = 0;
            domainCards.forEach((card) => {
                const items = Array.from(card.querySelectorAll("[data-pm-item]"));
                let visibleInDomain = 0;
                items.forEach((item) => {
                    const cb = item.querySelector('input[type="checkbox"][data-pm-key]');
                    const hay = (item.dataset.pmSearch || "").toLowerCase();
                    const matchText = !q || hay.includes(q);
                    let matchFilter = true;
                    if (activeFilter === "selected") {
                        matchFilter = Boolean(cb && cb.checked);
                    } else if (activeFilter === "sensitive") {
                        matchFilter = Boolean(cb && (cb.dataset.pmSensitive === "1" || cb.dataset.pmOwnerOnly === "1"));
                    }
                    const show = matchText && matchFilter;
                    item.classList.toggle("hidden", !show);
                    if (show) visibleInDomain += 1;
                });
                card.classList.toggle("hidden", visibleInDomain === 0);
                if (visibleInDomain > 0) visibleDomains += 1;
            });
            if (emptyEl) {
                emptyEl.classList.toggle("hidden", visibleDomains > 0);
            }
        }

        if (searchInput) {
            searchInput.addEventListener("input", applyFilters);
        }

        filterBtns.forEach((btn) => {
            btn.addEventListener("click", () => {
                activeFilter = btn.dataset.pmFilter || "all";
                filterBtns.forEach((b) => {
                    const active = b === btn;
                    b.classList.toggle("bg-indigo-600", active);
                    b.classList.toggle("text-white", active);
                    b.classList.toggle("border-indigo-600", active);
                    b.classList.toggle("bg-white", !active);
                    b.classList.toggle("text-slate-600", !active);
                    b.classList.toggle("border-slate-200", !active);
                });
                applyFilters();
            });
        });

        if (selectAllBtn) {
            selectAllBtn.addEventListener("click", () => {
                getCheckboxes().forEach((cb) => {
                    if (!cb.disabled) cb.checked = true;
                });
                updateCountsAndPreview();
                applyFilters();
            });
        }

        if (clearAllBtn) {
            clearAllBtn.addEventListener("click", () => {
                getCheckboxes().forEach((cb) => {
                    if (!cb.disabled) cb.checked = false;
                });
                updateCountsAndPreview();
                applyFilters();
            });
        }

        domainCards.forEach((card) => {
            const grpSel = card.querySelector("[data-pm-group-select]");
            const grpClr = card.querySelector("[data-pm-group-clear]");
            if (grpSel) {
                grpSel.addEventListener("click", () => {
                    card.querySelectorAll('input[type="checkbox"][data-pm-key]').forEach((cb) => {
                        if (!cb.disabled) cb.checked = true;
                    });
                    updateCountsAndPreview();
                    applyFilters();
                });
            }
            if (grpClr) {
                grpClr.addEventListener("click", () => {
                    card.querySelectorAll('input[type="checkbox"][data-pm-key]').forEach((cb) => {
                        if (!cb.disabled) cb.checked = false;
                    });
                    updateCountsAndPreview();
                    applyFilters();
                });
            }
        });

        root.addEventListener("change", (evt) => {
            if (evt.target && evt.target.matches('input[type="checkbox"][data-pm-key]')) {
                updateCountsAndPreview();
                if (activeFilter === "selected") applyFilters();
            }
        });

        updateCountsAndPreview();
        applyFilters();
    }

    function initRolePreview(form) {
        const previewEl = form.querySelector("[data-role-preview]");
        const roleDataEl = form.querySelector("[data-role-perms-json]");
        const permMetaEl = form.querySelector("[data-perm-meta-json]");
        if (!previewEl || !roleDataEl) return;
        let roleMap = {};
        let permMeta = {};
        try {
            roleMap = JSON.parse(roleDataEl.textContent || "{}");
            if (permMetaEl) permMeta = JSON.parse(permMetaEl.textContent || "{}");
        } catch (_) {
            return;
        }

        function refresh() {
            const selectedIds = Array.from(form.querySelectorAll('input[name="role_ids"]:checked')).map((i) => i.value);
            const permSet = new Set();
            selectedIds.forEach((rid) => {
                const info = roleMap[rid];
                if (info && Array.isArray(info.permissions)) {
                    info.permissions.forEach((p) => permSet.add(p));
                }
            });
            const countEl = form.querySelector("[data-role-preview-count]");
            if (countEl) countEl.textContent = String(permSet.size);

            if (permSet.size === 0) {
                previewEl.innerHTML = `<p class="text-xs text-slate-400">${previewEl.dataset.emptyText || "No permissions granted."}</p>`;
                return;
            }
            const grouped = {};
            Array.from(permSet)
                .sort()
                .forEach((key) => {
                    const meta = permMeta[key] || { domain_label: "Other", label: key };
                    const dom = meta.domain_label || "Other";
                    if (!grouped[dom]) grouped[dom] = [];
                    grouped[dom].push({ key, label: meta.label || key, sensitive: Boolean(meta.is_sensitive) });
                });
            const frag = document.createDocumentFragment();
            Object.keys(grouped).forEach((dom) => {
                const row = document.createElement("div");
                row.className = "space-y-1";
                const heading = document.createElement("div");
                heading.className = "text-[11px] font-bold text-slate-700";
                heading.textContent = dom;
                row.appendChild(heading);
                const list = document.createElement("div");
                list.className = "flex flex-wrap gap-1";
                grouped[dom].forEach((p) => {
                    const chip = document.createElement("span");
                    chip.className =
                        "inline-flex px-2 py-0.5 rounded text-[10px] font-semibold border " +
                        (p.sensitive
                            ? "bg-amber-50 text-amber-800 border-amber-200"
                            : "bg-indigo-50 text-indigo-700 border-indigo-200");
                    chip.textContent = p.label;
                    list.appendChild(chip);
                });
                row.appendChild(list);
                frag.appendChild(row);
            });
            previewEl.innerHTML = "";
            previewEl.appendChild(frag);
        }

        form.addEventListener("change", (evt) => {
            if (evt.target && evt.target.name === "role_ids") {
                refresh();
            }
        });
        refresh();
    }

    function initScopePicker(container) {
        const radios = container.querySelectorAll('input[name="scope_type"]');
        const filteredBox = container.querySelector("[data-scope-filtered-box]");
        const assignedBox = container.querySelector("[data-scope-assigned-box]");

        function sync() {
            const checked = container.querySelector('input[name="scope_type"]:checked');
            const val = checked ? checked.value : "none";
            if (filteredBox) filteredBox.classList.toggle("hidden", val !== "filtered");
            if (assignedBox) assignedBox.classList.toggle("hidden", val !== "assigned");
            container.querySelectorAll("[data-scope-card]").forEach((card) => {
                const isSelected = card.dataset.scopeCard === val;
                card.classList.toggle("border-indigo-500", isSelected);
                card.classList.toggle("bg-indigo-50/70", isSelected);
                card.classList.toggle("ring-1", isSelected);
                card.classList.toggle("ring-indigo-400", isSelected);
                card.classList.toggle("border-slate-200", !isSelected);
            });
        }

        radios.forEach((r) => r.addEventListener("change", sync));
        sync();
    }

    function initStudentMultiSelect(container) {
        const searchInput = container.querySelector("[data-ss-search]");
        const gradeSelect = container.querySelector("[data-ss-grade]");
        const trackSelect = container.querySelector("[data-ss-track]");
        const selectVisibleBtn = container.querySelector("[data-ss-select-visible]");
        const clearAllBtn = container.querySelector("[data-ss-clear-all]");
        const countBadge = container.querySelector("[data-ss-count]");
        const items = Array.from(container.querySelectorAll("[data-ss-item]"));

        function updateCount() {
            const selected = items.filter((item) => {
                const cb = item.querySelector('input[type="checkbox"]');
                return cb && cb.checked;
            }).length;
            if (countBadge) countBadge.textContent = String(selected);
        }

        function applyFilters() {
            const q = (searchInput ? searchInput.value : "").trim().toLowerCase();
            const g = gradeSelect ? gradeSelect.value : "";
            const t = trackSelect ? trackSelect.value : "";
            items.forEach((item) => {
                const hay = (item.dataset.ssSearch || "").toLowerCase();
                const itemGrade = item.dataset.ssGrade || "";
                const itemTrack = item.dataset.ssTrack || "";
                const show = (!q || hay.includes(q)) && (!g || itemGrade === g) && (!t || itemTrack === t);
                item.classList.toggle("hidden", !show);
            });
        }

        if (searchInput) searchInput.addEventListener("input", applyFilters);
        if (gradeSelect) gradeSelect.addEventListener("change", applyFilters);
        if (trackSelect) trackSelect.addEventListener("change", applyFilters);

        if (selectVisibleBtn) {
            selectVisibleBtn.addEventListener("click", () => {
                items.forEach((item) => {
                    if (!item.classList.contains("hidden")) {
                        const cb = item.querySelector('input[type="checkbox"]');
                        if (cb && !cb.disabled) cb.checked = true;
                    }
                });
                updateCount();
            });
        }
        if (clearAllBtn) {
            clearAllBtn.addEventListener("click", () => {
                items.forEach((item) => {
                    const cb = item.querySelector('input[type="checkbox"]');
                    if (cb && !cb.disabled) cb.checked = false;
                });
                updateCount();
            });
        }
        container.addEventListener("change", (evt) => {
            if (evt.target && evt.target.type === "checkbox") updateCount();
        });
        updateCount();
        applyFilters();
    }

    function initUnsavedGuard() {
        const forms = Array.from(document.querySelectorAll("form[data-unsaved-guard]"));
        if (forms.length === 0) return;
        let isDirty = false;
        forms.forEach((form) => {
            form.addEventListener("input", () => {
                isDirty = true;
            });
            form.addEventListener("change", () => {
                isDirty = true;
            });
            form.addEventListener("submit", () => {
                isDirty = false;
            });
        });
        window.addEventListener("beforeunload", (evt) => {
            if (!isDirty) return;
            evt.preventDefault();
            evt.returnValue = "";
        });
    }

    function initConfirmForms() {
        document.querySelectorAll("form[data-confirm-message]").forEach((form) => {
            form.addEventListener("submit", (evt) => {
                const msg = form.getAttribute("data-confirm-message");
                if (msg && !window.confirm(msg)) {
                    evt.preventDefault();
                }
            });
        });
    }

    function initSlugAutoFill() {
        document.querySelectorAll("[data-slug-source]").forEach((nameInput) => {
            const targetSel = nameInput.getAttribute("data-slug-target");
            const slugInput = targetSel ? document.querySelector(targetSel) : null;
            if (!slugInput || slugInput.value.trim()) return;
            let userEditedSlug = false;
            slugInput.addEventListener("input", () => {
                userEditedSlug = true;
            });
            nameInput.addEventListener("input", () => {
                if (userEditedSlug) return;
                slugInput.value = nameInput.value
                    .toLowerCase()
                    .trim()
                    .replace(/[^a-z0-9]+/g, "_")
                    .replace(/^_+|_+$/g, "")
                    .slice(0, 60);
            });
        });
    }

    function initCopyButtons() {
        document.addEventListener("click", (evt) => {
            const btn = evt.target && evt.target.closest ? evt.target.closest("[data-copy-cmd]") : null;
            if (!btn) return;
            const text = btn.getAttribute("data-copy-cmd") || "";
            if (!text) return;
            const origLabel = btn.textContent;
            const copiedLabel = btn.getAttribute("data-copied-label") || "Copied";
            const done = () => {
                btn.textContent = copiedLabel;
                setTimeout(() => {
                    btn.textContent = origLabel;
                }, 1800);
            };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).then(done).catch(() => {});
            } else {
                const ta = document.createElement("textarea");
                ta.value = text;
                ta.style.position = "fixed";
                ta.style.opacity = "0";
                document.body.appendChild(ta);
                ta.select();
                try {
                    document.execCommand("copy");
                    done();
                } catch (_) {}
                document.body.removeChild(ta);
            }
        });
    }

    function updateCountdowns() {
        const nowMs = Date.now();
        document.querySelectorAll("[data-expires-at]").forEach((el) => {
            const iso = el.getAttribute("data-expires-at");
            if (!iso) return;
            const targetMs = Date.parse(iso);
            if (!Number.isFinite(targetMs)) return;
            const diffSec = Math.floor((targetMs - nowMs) / 1000);
            if (diffSec <= 0) {
                el.textContent = el.getAttribute("data-expired-label") || "Expired";
                return;
            }
            const mins = Math.floor(diffSec / 60);
            const secs = diffSec % 60;
            el.textContent = `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
        });
    }

    document.addEventListener("DOMContentLoaded", () => {
        document.querySelectorAll("[data-permission-matrix]").forEach(initPermissionMatrix);
        document.querySelectorAll("form[data-role-preview-form]").forEach(initRolePreview);
        document.querySelectorAll("[data-scope-picker]").forEach(initScopePicker);
        document.querySelectorAll("[data-student-multiselect]").forEach(initStudentMultiSelect);
        initUnsavedGuard();
        initConfirmForms();
        initSlugAutoFill();
        initCopyButtons();
        updateCountdowns();
        if (document.querySelector("[data-expires-at]")) {
            setInterval(updateCountdowns, 1000);
        }
        document.body.addEventListener("htmx:afterSwap", updateCountdowns);
    });
})();
