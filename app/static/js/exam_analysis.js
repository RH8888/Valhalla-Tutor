(function () {
    "use strict";

    var dataEl = document.getElementById("exam-analysis-data");
    if (!dataEl) return;

    var workspace;
    try {
        workspace = JSON.parse(dataEl.textContent || "{}");
    } catch (e) {
        return;
    }

    var csrfMeta = document.querySelector('meta[name="csrf-token"]');
    var csrfToken = csrfMeta ? csrfMeta.getAttribute("content") || "" : "";

    function t(key, vars) {
        if (typeof window.vt === "function") {
            return window.vt(key, vars);
        }
        return key;
    }

    function fmtDigits(val) {
        if (typeof window.vtDigits === "function") {
            return window.vtDigits(val);
        }
        return String(val == null ? "" : val);
    }

    function isRtl() {
        return typeof window.vtIsRtl === "function"
            ? window.vtIsRtl()
            : document.documentElement.dir === "rtl";
    }

    function itemKey(item) {
        if (item.id) return String(item.id);
        return String(item.raw_subject_name || "") + "::" + String(item.question_number);
    }

    var state = {
        items: Array.isArray(workspace.items) ? workspace.items : [],
        mistakeTags: Array.isArray(workspace.mistake_tags) ? workspace.mistake_tags : [],
        sourceType: workspace.source_type,
        sourceId: workspace.source_id,
        mode: workspace.mode,
        isManual: Boolean(workspace.is_manual_question_entry),
        filterStatus: "all",
        filterSubject: "all",
        filterTag: "all",
        reviewOnly: false,
        activeKey: null,
        timerRunning: false,
        timerInterval: null,
        dirtySaveTimer: null,
    };

    function baseUrl() {
        return "/student/exam-analysis/" + encodeURIComponent(state.sourceType) + "/" + encodeURIComponent(state.sourceId);
    }

    function showToast(msg, isError) {
        var el = document.getElementById("ea-toast");
        if (!el) return;
        el.textContent = msg;
        el.classList.remove("hidden", "bg-slate-900", "bg-rose-700", "bg-emerald-700");
        el.classList.add(isError ? "bg-rose-700" : "bg-emerald-700");
        clearTimeout(el._hideTimer);
        el._hideTimer = setTimeout(function () {
            el.classList.add("hidden");
        }, 2600);
    }

    function setSyncIndicator(text, tone) {
        var el = document.getElementById("save-sync-indicator");
        if (!el) return;
        el.textContent = text || "";
        el.className = "text-[11px] font-semibold " + (
            tone === "error" ? "text-rose-600" :
            tone === "saved" ? "text-emerald-600" :
            "text-slate-400"
        );
    }

    function getFilteredItems() {
        return state.items.filter(function (item) {
            if (state.reviewOnly && item.is_mastered) return false;
            if (state.filterStatus === "wrong" && item.status !== "wrong") return false;
            if (state.filterStatus === "unanswered" && item.status !== "unanswered") return false;
            if (state.filterStatus === "unmastered" && item.is_mastered) return false;
            if (state.filterStatus === "mastered" && !item.is_mastered) return false;
            if (state.filterSubject !== "all" && item.subject_name !== state.filterSubject) return false;
            if (state.filterTag !== "all") {
                var tags = Array.isArray(item.mistake_tags) ? item.mistake_tags : [];
                if (tags.indexOf(state.filterTag) === -1) return false;
            }
            return true;
        });
    }

    function getActiveItem(filtered) {
        if (!filtered.length) return null;
        for (var i = 0; i < filtered.length; i++) {
            if (itemKey(filtered[i]) === state.activeKey) {
                return filtered[i];
            }
        }
        state.activeKey = itemKey(filtered[0]);
        return filtered[0];
    }

    function formatClock(sec) {
        var total = Math.max(0, Number(sec || 0));
        var m = Math.floor(total / 60);
        var s = total % 60;
        var mm = (m < 10 ? "0" : "") + String(m);
        var ss = (s < 10 ? "0" : "") + String(s);
        return mm + ":" + ss;
    }

    function stopTimer() {
        state.timerRunning = false;
        if (state.timerInterval) {
            clearInterval(state.timerInterval);
            state.timerInterval = null;
        }
        var toggleBtn = document.getElementById("stopwatch-toggle");
        if (toggleBtn) toggleBtn.textContent = t("js_ea_timer_start");
    }

    function startTimer() {
        if (state.timerRunning) return;
        state.timerRunning = true;
        var toggleBtn = document.getElementById("stopwatch-toggle");
        if (toggleBtn) toggleBtn.textContent = t("js_ea_timer_stop");
        state.timerInterval = setInterval(function () {
            var filtered = getFilteredItems();
            var active = getActiveItem(filtered);
            if (!active) {
                stopTimer();
                return;
            }
            active.elapsed_seconds = Number(active.elapsed_seconds || 0) + 1;
            var disp = document.getElementById("stopwatch-display");
            if (disp) disp.textContent = formatClock(active.elapsed_seconds);
        }, 1000);
    }

    function createPillButton(label, isActive, onClick) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.textContent = label;
        btn.className = "px-2.5 py-1 rounded-full text-xs font-bold border transition cursor-pointer " + (
            isActive
                ? "bg-indigo-600 text-white border-indigo-600 shadow-xs"
                : "bg-slate-50 text-slate-600 border-slate-200 hover:bg-slate-100"
        );
        btn.addEventListener("click", onClick);
        return btn;
    }

    function renderHeaderStats() {
        var wrongCount = 0;
        var unansCount = 0;
        var masteredCount = 0;
        state.items.forEach(function (it) {
            if (it.status === "wrong") wrongCount++;
            else if (it.status === "unanswered") unansCount++;
            if (it.is_mastered) masteredCount++;
        });

        var wrongEl = document.getElementById("hdr-wrong-count");
        var unansEl = document.getElementById("hdr-unanswered-count");
        var progLabel = document.getElementById("mastery-progress-label");
        var progBar = document.getElementById("mastery-progress-bar");

        if (wrongEl) wrongEl.textContent = fmtDigits(wrongCount);
        if (unansEl) unansEl.textContent = fmtDigits(unansCount);
        if (progLabel) {
            progLabel.textContent = t("js_ea_mastery_progress", {
                done: fmtDigits(masteredCount),
                total: fmtDigits(state.items.length),
            });
        }
        if (progBar) {
            var pct = state.items.length > 0 ? Math.round((masteredCount / state.items.length) * 100) : 0;
            progBar.style.width = String(pct) + "%";
        }

        var revBtn = document.getElementById("btn-review-mode");
        if (revBtn) {
            revBtn.className = "inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-bold border transition cursor-pointer " + (
                state.reviewOnly
                    ? "bg-amber-500 text-white border-amber-500 shadow-xs"
                    : "bg-slate-100 text-slate-700 border-slate-200 hover:bg-slate-200"
            );
        }
    }

    function renderFilters() {
        var statusWrap = document.getElementById("status-filter-pills");
        var subjWrap = document.getElementById("subject-filter-pills");
        var tagWrap = document.getElementById("tag-filter-pills");

        if (statusWrap) {
            var statusDefs = [
                { id: "all", label: t("js_ea_filter_all", { count: fmtDigits(state.items.length) }) },
                { id: "wrong", label: t("js_ea_filter_wrong") },
                { id: "unanswered", label: t("js_ea_filter_unanswered") },
                { id: "unmastered", label: t("js_ea_filter_unmastered") },
                { id: "mastered", label: t("js_ea_filter_mastered") },
            ];
            var nodes = statusDefs.map(function (sd) {
                return createPillButton(sd.label, state.filterStatus === sd.id, function () {
                    state.filterStatus = sd.id;
                    renderAll();
                });
            });
            statusWrap.replaceChildren.apply(statusWrap, nodes);
        }

        if (subjWrap) {
            var subjects = [];
            var seenSubj = {};
            state.items.forEach(function (it) {
                if (it.subject_name && !seenSubj[it.subject_name]) {
                    seenSubj[it.subject_name] = true;
                    subjects.push(it.subject_name);
                }
            });
            var sNodes = [createPillButton(t("js_ea_filter_all_subjects"), state.filterSubject === "all", function () {
                state.filterSubject = "all";
                renderAll();
            })];
            subjects.forEach(function (sName) {
                sNodes.push(createPillButton(sName, state.filterSubject === sName, function () {
                    state.filterSubject = sName;
                    renderAll();
                }));
            });
            subjWrap.replaceChildren.apply(subjWrap, sNodes);
        }

        if (tagWrap) {
            var tNodes = [createPillButton(t("js_ea_filter_all_reasons"), state.filterTag === "all", function () {
                state.filterTag = "all";
                renderAll();
            })];
            state.mistakeTags.forEach(function (tag) {
                tNodes.push(createPillButton(tag.label, state.filterTag === tag.id, function () {
                    state.filterTag = tag.id;
                    renderAll();
                }));
            });
            tagWrap.replaceChildren.apply(tagWrap, tNodes);
        }
    }

    function renderQuestionMaps(filtered, active) {
        var desktopMap = document.getElementById("desktop-question-map");
        var mobileRail = document.getElementById("mobile-question-rail");
        var desktopCounter = document.getElementById("desktop-question-counter");
        var mobileCounter = document.getElementById("mobile-question-counter");

        var activeIdx = active ? filtered.indexOf(active) : -1;
        var counterText = filtered.length > 0
            ? fmtDigits(activeIdx + 1) + " / " + fmtDigits(filtered.length)
            : fmtDigits(0) + " / " + fmtDigits(0);

        if (desktopCounter) desktopCounter.textContent = counterText;
        if (mobileCounter) mobileCounter.textContent = counterText;

        function buildMapButton(item, compact) {
            var isAct = active && itemKey(item) === itemKey(active);
            var hasAnalysis = (item.mistake_tags && item.mistake_tags.length > 0) || Boolean(item.note);
            var btn = document.createElement("button");
            btn.type = "button";
            var baseCls = compact
                ? "ea-map-btn shrink-0 min-w-[46px] px-2.5 py-2 rounded-xl border text-xs font-extrabold ea-tnum relative cursor-pointer "
                : "ea-map-btn py-2 px-1 rounded-xl border text-xs font-extrabold ea-tnum relative cursor-pointer ";

            var toneCls;
            if (item.is_mastered) {
                toneCls = isAct
                    ? "bg-emerald-600 text-white border-emerald-700 ring-2 ring-emerald-300"
                    : "bg-emerald-50 text-emerald-700 border-emerald-200 hover:bg-emerald-100";
            } else if (item.status === "wrong") {
                toneCls = isAct
                    ? "bg-rose-600 text-white border-rose-700 ring-2 ring-rose-300"
                    : "bg-rose-50 text-rose-700 border-rose-200 hover:bg-rose-100";
            } else {
                toneCls = isAct
                    ? "bg-amber-500 text-white border-amber-600 ring-2 ring-amber-300"
                    : "bg-amber-50 text-amber-800 border-amber-200 hover:bg-amber-100";
            }

            btn.className = baseCls + toneCls;
            btn.title = (item.subject_name || "") + " — " + t("js_ea_question_n", { num: fmtDigits(item.question_number) });

            var numSpan = document.createElement("span");
            numSpan.textContent = fmtDigits(item.question_number);
            btn.appendChild(numSpan);

            if (hasAnalysis) {
                var dot = document.createElement("span");
                dot.className = "absolute top-1 end-1 w-1.5 h-1.5 rounded-full " + (isAct ? "bg-white" : "bg-indigo-600");
                btn.appendChild(dot);
            }

            btn.addEventListener("click", function () {
                stopTimer();
                state.activeKey = itemKey(item);
                renderAll();
            });
            return btn;
        }

        if (desktopMap) {
            desktopMap.replaceChildren.apply(desktopMap, filtered.map(function (it) { return buildMapButton(it, false); }));
        }
        if (mobileRail) {
            mobileRail.replaceChildren.apply(mobileRail, filtered.map(function (it) { return buildMapButton(it, true); }));
        }
    }

    function renderActiveCard(filtered, active) {
        var emptyEl = document.getElementById("empty-workshop-state");
        var cardEl = document.getElementById("active-question-card");
        if (!emptyEl || !cardEl) return;

        if (!active) {
            cardEl.classList.add("hidden");
            emptyEl.classList.remove("hidden");

            var iconEl = document.getElementById("empty-state-icon");
            var titleEl = document.getElementById("empty-state-title");
            var descEl = document.getElementById("empty-state-desc");

            if (state.items.length === 0) {
                if (state.isManual) {
                    if (iconEl) iconEl.textContent = "✍️";
                    if (titleEl) titleEl.textContent = t("js_ea_empty_manual_title");
                    if (descEl) descEl.textContent = t("js_ea_empty_manual_desc");
                } else {
                    if (iconEl) iconEl.textContent = "🎉";
                    if (titleEl) titleEl.textContent = t("js_ea_empty_perfect_title");
                    if (descEl) descEl.textContent = t("js_ea_empty_perfect_desc");
                }
            } else {
                if (iconEl) iconEl.textContent = "🔍";
                if (titleEl) titleEl.textContent = t("js_ea_empty_filter_title");
                if (descEl) descEl.textContent = t("js_ea_empty_filter_desc");
            }
            return;
        }

        emptyEl.classList.add("hidden");
        cardEl.classList.remove("hidden");

        var qnumBadge = document.getElementById("card-qnum-badge");
        var subjBadge = document.getElementById("card-subject-badge");
        var bookletBadge = document.getElementById("card-booklet-badge");
        var statusBadge = document.getElementById("card-status-badge");
        var masteredBadge = document.getElementById("card-mastered-badge");
        var deleteBtn = document.getElementById("btn-delete-question");

        if (qnumBadge) qnumBadge.textContent = t("js_ea_question_n", { num: fmtDigits(active.question_number) });
        if (subjBadge) subjBadge.textContent = active.subject_name || t("ea_general_subject");
        if (bookletBadge) {
            if (active.booklet_title) {
                bookletBadge.textContent = active.booklet_title;
                bookletBadge.classList.remove("hidden");
            } else {
                bookletBadge.classList.add("hidden");
            }
        }
        if (statusBadge) {
            if (active.status === "wrong") {
                statusBadge.textContent = t("js_ea_status_wrong_badge");
                statusBadge.className = "inline-flex items-center px-2.5 py-1 rounded-full text-xs font-bold bg-rose-100 text-rose-800";
            } else {
                statusBadge.textContent = t("js_ea_status_unanswered_badge");
                statusBadge.className = "inline-flex items-center px-2.5 py-1 rounded-full text-xs font-bold bg-amber-100 text-amber-800";
            }
        }
        if (masteredBadge) {
            masteredBadge.classList.toggle("hidden", !active.is_mastered);
        }
        if (deleteBtn) {
            deleteBtn.classList.toggle("hidden", !active.can_delete);
        }

        var stopwatchDisp = document.getElementById("stopwatch-display");
        if (stopwatchDisp) stopwatchDisp.textContent = formatClock(active.elapsed_seconds);

        // Manual Status Toggle
        var manualPanel = document.getElementById("manual-status-panel");
        if (manualPanel) {
            manualPanel.classList.toggle("hidden", !active.can_delete);
            if (active.can_delete) {
                manualPanel.querySelectorAll(".manual-status-btn").forEach(function (btn) {
                    var st = btn.getAttribute("data-manual-status");
                    var selected = st === active.status;
                    btn.className = "manual-status-btn px-3 py-1 rounded-lg border text-xs font-bold cursor-pointer transition " + (
                        selected
                            ? (st === "wrong" ? "bg-rose-600 text-white border-rose-600" : "bg-amber-500 text-white border-amber-500")
                            : "bg-white text-slate-600 border-slate-200 hover:bg-slate-50"
                    );
                });
            }
        }

        // Mistake Tags (update in-place when buttons already exist so clicks never tear down DOM mid-event)
        var tagsContainer = document.getElementById("mistake-tags-container");
        if (tagsContainer) {
            var activeTags = Array.isArray(active.mistake_tags) ? active.mistake_tags : [];
            var existingButtons = tagsContainer.querySelectorAll("button[data-tag-id]");
            var canUpdateInPlace = existingButtons.length === state.mistakeTags.length;
            if (canUpdateInPlace) {
                for (var ti = 0; ti < state.mistakeTags.length; ti++) {
                    if (existingButtons[ti].getAttribute("data-tag-id") !== state.mistakeTags[ti].id) {
                        canUpdateInPlace = false;
                        break;
                    }
                }
            }

            if (canUpdateInPlace) {
                state.mistakeTags.forEach(function (tag, idx) {
                    var b = existingButtons[idx];
                    var selected = activeTags.indexOf(tag.id) !== -1;
                    b.setAttribute("aria-pressed", selected ? "true" : "false");
                    b.textContent = (selected ? "✓ " : "") + tag.label;
                    b.className = "px-3 py-1.5 rounded-xl border text-xs font-bold transition cursor-pointer " + (
                        selected
                            ? "bg-indigo-600 text-white border-indigo-600 shadow-xs"
                            : "bg-slate-50 text-slate-700 border-slate-200 hover:bg-slate-100"
                    );
                });
            } else {
                var tagButtons = state.mistakeTags.map(function (tag) {
                    var selected = activeTags.indexOf(tag.id) !== -1;
                    var b = document.createElement("button");
                    b.type = "button";
                    b.setAttribute("data-tag-id", tag.id);
                    b.setAttribute("aria-pressed", selected ? "true" : "false");
                    b.textContent = (selected ? "✓ " : "") + tag.label;
                    b.className = "px-3 py-1.5 rounded-xl border text-xs font-bold transition cursor-pointer " + (
                        selected
                            ? "bg-indigo-600 text-white border-indigo-600 shadow-xs"
                            : "bg-slate-50 text-slate-700 border-slate-200 hover:bg-slate-100"
                    );
                    return b;
                });
                tagsContainer.replaceChildren.apply(tagsContainer, tagButtons);
            }
        }

        // Personal Note
        var noteInput = document.getElementById("question-note-input");
        if (noteInput && document.activeElement !== noteInput) {
            noteInput.value = active.note || "";
        }

        // Mastered button
        var masterBtn = document.getElementById("btn-toggle-mastered");
        var masterLabel = document.getElementById("btn-toggle-mastered-label");
        if (masterBtn && masterLabel) {
            if (active.is_mastered) {
                masterLabel.textContent = t("js_ea_unmark_mastered");
                masterBtn.className = "inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs sm:text-sm font-bold border transition cursor-pointer bg-emerald-600 text-white border-emerald-600 hover:bg-emerald-700";
            } else {
                masterLabel.textContent = t("js_ea_mark_mastered");
                masterBtn.className = "inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs sm:text-sm font-bold border transition cursor-pointer bg-emerald-50 text-emerald-700 border-emerald-200 hover:bg-emerald-100";
            }
        }

        // Prev / Next buttons
        var activeIdx = filtered.indexOf(active);
        var prevBtn = document.getElementById("btn-prev-question");
        var nextBtn = document.getElementById("btn-next-question");
        if (prevBtn) prevBtn.disabled = activeIdx <= 0;
        if (nextBtn) nextBtn.disabled = activeIdx === -1 || activeIdx >= filtered.length - 1;
    }

    function renderAll() {
        var filtered = getFilteredItems();
        var active = getActiveItem(filtered);
        renderHeaderStats();
        renderFilters();
        renderQuestionMaps(filtered, active);
        renderActiveCard(filtered, active);
    }

    function persistQuestion(item, silentToast) {
        if (!item) return Promise.resolve();
        item._saveSeq = (item._saveSeq || 0) + 1;
        setSyncIndicator(t("js_ea_saving"), "pending");
        var noteInput = document.getElementById("question-note-input");
        if (noteInput && getActiveItem(getFilteredItems()) === item) {
            item.note = noteInput.value;
        }

        if (item._saving) {
            var wasPending = Boolean(item._pendingSave);
            item._pendingSave = true;
            item._pendingSilent = wasPending ? Boolean(item._pendingSilent && silentToast) : Boolean(silentToast);
            return item._inFlightPromise || Promise.resolve();
        }

        item._saving = true;
        var reqSeq = item._saveSeq;
        var prevKey = itemKey(item);
        var wasActive = state.activeKey === prevKey;

        var reqPromise = fetch(baseUrl() + "/questions/save", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-CSRF-Token": csrfToken,
            },
            body: JSON.stringify({
                analysis_id: item.id || null,
                question_number: item.question_number,
                subject_name: item.raw_subject_name || "",
                question_status: item.status,
                mistake_tags: item.mistake_tags || [],
                note: item.note || "",
                is_mastered: Boolean(item.is_mastered),
                elapsed_seconds: Number(item.elapsed_seconds || 0),
            }),
        })
            .then(function (resp) {
                return resp.json().then(function (data) {
                    if (!resp.ok) {
                        throw new Error((data && data.detail) || t("js_ea_toast_save_err"));
                    }
                    return data;
                });
            })
            .then(function (data) {
                if (data && data.item) {
                    if (data.item.id) {
                        item.id = data.item.id;
                    }
                    if (wasActive && state.activeKey === prevKey) {
                        state.activeKey = itemKey(item);
                    }
                    if (reqSeq === item._saveSeq && !item._pendingSave) {
                        item.mistake_tags = data.item.mistake_tags;
                        item.note = data.item.note;
                        item.is_mastered = data.item.is_mastered;
                        item.status = data.item.status;
                    }
                }
                if (reqSeq === item._saveSeq && !item._pendingSave) {
                    setSyncIndicator(t("js_ea_saved"), "saved");
                }
                if (!silentToast) {
                    showToast(t("js_ea_toast_saved"), false);
                }
            })
            .catch(function (err) {
                setSyncIndicator(t("js_ea_save_error"), "error");
                showToast(err.message || t("js_ea_toast_save_err"), true);
            })
            .finally(function () {
                item._saving = false;
                if (item._pendingSave) {
                    var nextSilent = item._pendingSilent;
                    item._pendingSave = false;
                    item._pendingSilent = true;
                    persistQuestion(item, nextSilent);
                }
            });

        item._inFlightPromise = reqPromise;
        return reqPromise;
    }

    function openSummaryModal() {
        var modal = document.getElementById("analysis-summary-modal");
        var statsGrid = document.getElementById("summary-stats-grid");
        var tagsBreakdown = document.getElementById("summary-tags-breakdown");
        var unmasteredList = document.getElementById("summary-unmastered-list");
        if (!modal) return;

        var total = state.items.length;
        var mastered = 0;
        var wrong = 0;
        var unanswered = 0;
        var tagCounts = {};
        state.mistakeTags.forEach(function (tag) { tagCounts[tag.id] = 0; });

        var unmasteredItems = [];
        state.items.forEach(function (it) {
            if (it.is_mastered) mastered++;
            else unmasteredItems.push(it);
            if (it.status === "wrong") wrong++;
            else if (it.status === "unanswered") unanswered++;
            (it.mistake_tags || []).forEach(function (tid) {
                if (tagCounts[tid] !== undefined) tagCounts[tid]++;
            });
        });

        if (statsGrid) {
            var boxes = [
                { title: t("js_ea_stat_total"), value: fmtDigits(total), cls: "bg-slate-50 border-slate-200 text-slate-900" },
                { title: t("js_ea_stat_mastered"), value: fmtDigits(mastered), cls: "bg-emerald-50 border-emerald-200 text-emerald-700" },
                { title: t("js_ea_stat_wrong"), value: fmtDigits(wrong), cls: "bg-rose-50 border-rose-200 text-rose-700" },
                { title: t("js_ea_stat_unanswered"), value: fmtDigits(unanswered), cls: "bg-amber-50 border-amber-200 text-amber-800" },
            ];
            statsGrid.replaceChildren.apply(statsGrid, boxes.map(function (b) {
                var card = document.createElement("div");
                card.className = "rounded-xl border p-3 text-center " + b.cls;
                var l = document.createElement("span");
                l.className = "block text-[11px] font-bold opacity-80";
                l.textContent = b.title;
                var v = document.createElement("span");
                v.className = "block text-xl font-extrabold ea-tnum mt-1";
                v.textContent = b.value;
                card.appendChild(l);
                card.appendChild(v);
                return card;
            }));
        }

        if (tagsBreakdown) {
            var rows = state.mistakeTags.map(function (tag) {
                var count = tagCounts[tag.id] || 0;
                var pct = total > 0 ? Math.round((count / total) * 100) : 0;
                var rowBtn = document.createElement("button");
                rowBtn.type = "button";
                rowBtn.className = "w-full text-start p-2.5 rounded-xl border border-slate-200 hover:border-indigo-300 hover:bg-indigo-50/40 transition cursor-pointer space-y-1.5";

                var topRow = document.createElement("div");
                topRow.className = "flex items-center justify-between text-xs font-bold text-slate-800";
                var nameSpan = document.createElement("span");
                nameSpan.textContent = tag.label;
                var countSpan = document.createElement("span");
                countSpan.className = "ea-tnum text-indigo-700";
                countSpan.textContent = t("js_ea_count_questions", { count: fmtDigits(count) });
                topRow.appendChild(nameSpan);
                topRow.appendChild(countSpan);

                var track = document.createElement("div");
                track.className = "w-full h-2 rounded-full bg-slate-100 overflow-hidden";
                var fill = document.createElement("div");
                fill.className = "h-full bg-indigo-500 rounded-full";
                fill.style.width = String(pct) + "%";
                track.appendChild(fill);

                rowBtn.appendChild(topRow);
                rowBtn.appendChild(track);
                rowBtn.addEventListener("click", function () {
                    state.filterTag = tag.id;
                    modal.classList.add("hidden");
                    modal.classList.remove("flex");
                    renderAll();
                });
                return rowBtn;
            });
            tagsBreakdown.replaceChildren.apply(tagsBreakdown, rows);
        }

        if (unmasteredList) {
            if (!unmasteredItems.length) {
                var doneMsg = document.createElement("span");
                doneMsg.className = "text-xs font-semibold text-emerald-700";
                doneMsg.textContent = t("js_ea_all_mastered");
                unmasteredList.replaceChildren(doneMsg);
            } else {
                var jumpBtns = unmasteredItems.map(function (it) {
                    var jb = document.createElement("button");
                    jb.type = "button";
                    jb.className = "px-2.5 py-1 rounded-lg border text-xs font-bold ea-tnum cursor-pointer transition " + (
                        it.status === "wrong"
                            ? "bg-rose-50 text-rose-700 border-rose-200 hover:bg-rose-100"
                            : "bg-amber-50 text-amber-800 border-amber-200 hover:bg-amber-100"
                    );
                    var qLabel = t("js_ea_question_n", { num: fmtDigits(it.question_number) });
                    jb.textContent = (it.subject_name ? it.subject_name + " — " : "") + qLabel;
                    jb.addEventListener("click", function () {
                        state.filterStatus = "all";
                        state.filterSubject = "all";
                        state.filterTag = "all";
                        state.reviewOnly = false;
                        state.activeKey = itemKey(it);
                        modal.classList.add("hidden");
                        modal.classList.remove("flex");
                        renderAll();
                    });
                    return jb;
                });
                unmasteredList.replaceChildren.apply(unmasteredList, jumpBtns);
            }
        }

        modal.classList.remove("hidden");
        modal.classList.add("flex");
    }

    function wireEvents() {
        var tagsContainer = document.getElementById("mistake-tags-container");
        if (tagsContainer) {
            tagsContainer.addEventListener("click", function (ev) {
                var btn = ev.target && ev.target.closest ? ev.target.closest("button[data-tag-id]") : null;
                if (!btn || !tagsContainer.contains(btn)) return;
                var tagId = btn.getAttribute("data-tag-id");
                if (!tagId) return;
                var active = getActiveItem(getFilteredItems());
                if (!active) return;
                var currentTags = Array.isArray(active.mistake_tags) ? active.mistake_tags.slice() : [];
                var idx = currentTags.indexOf(tagId);
                if (idx === -1) currentTags.push(tagId);
                else currentTags.splice(idx, 1);
                active.mistake_tags = currentTags;
                renderAll();
                persistQuestion(active, true);
            });
        }

        var revBtn = document.getElementById("btn-review-mode");
        if (revBtn) {
            revBtn.addEventListener("click", function () {
                state.reviewOnly = !state.reviewOnly;
                stopTimer();
                renderAll();
            });
        }

        var openSumBtn = document.getElementById("btn-open-summary");
        if (openSumBtn) {
            openSumBtn.addEventListener("click", openSummaryModal);
        }

        var closeSumBtn = document.getElementById("btn-close-summary");
        var modal = document.getElementById("analysis-summary-modal");
        if (closeSumBtn && modal) {
            closeSumBtn.addEventListener("click", function () {
                modal.classList.add("hidden");
                modal.classList.remove("flex");
            });
            modal.addEventListener("click", function (ev) {
                if (ev.target === modal) {
                    modal.classList.add("hidden");
                    modal.classList.remove("flex");
                }
            });
        }

        var swToggle = document.getElementById("stopwatch-toggle");
        if (swToggle) {
            swToggle.addEventListener("click", function () {
                if (state.timerRunning) stopTimer();
                else startTimer();
            });
        }

        var swReset = document.getElementById("stopwatch-reset");
        if (swReset) {
            swReset.addEventListener("click", function () {
                stopTimer();
                var active = getActiveItem(getFilteredItems());
                if (!active) return;
                active.elapsed_seconds = 0;
                var disp = document.getElementById("stopwatch-display");
                if (disp) disp.textContent = "00:00";
                persistQuestion(active, true);
            });
        }

        var noteInput = document.getElementById("question-note-input");
        if (noteInput) {
            noteInput.addEventListener("input", function () {
                var active = getActiveItem(getFilteredItems());
                if (!active) return;
                active.note = noteInput.value;
                setSyncIndicator(t("js_ea_unsaved"), "pending");
                clearTimeout(state.dirtySaveTimer);
                state.dirtySaveTimer = setTimeout(function () {
                    persistQuestion(active, true);
                }, 900);
            });
        }

        var saveBtn = document.getElementById("btn-save-analysis");
        if (saveBtn) {
            saveBtn.addEventListener("click", function () {
                var active = getActiveItem(getFilteredItems());
                if (active) persistQuestion(active, false);
            });
        }

        var masterBtn = document.getElementById("btn-toggle-mastered");
        if (masterBtn) {
            masterBtn.addEventListener("click", function () {
                var active = getActiveItem(getFilteredItems());
                if (!active) return;
                active.is_mastered = !active.is_mastered;
                renderAll();
                persistQuestion(active, true);
                showToast(
                    active.is_mastered ? t("js_ea_toast_mastered_on") : t("js_ea_toast_mastered_off"),
                    false
                );
            });
        }

        document.querySelectorAll(".manual-status-btn").forEach(function (btn) {
            btn.addEventListener("click", function () {
                var active = getActiveItem(getFilteredItems());
                if (!active || !active.can_delete) return;
                var nextStatus = btn.getAttribute("data-manual-status");
                if (nextStatus && nextStatus !== active.status) {
                    active.status = nextStatus;
                    renderAll();
                    persistQuestion(active, true);
                }
            });
        });

        var prevBtn = document.getElementById("btn-prev-question");
        var nextBtn = document.getElementById("btn-next-question");
        function navigate(delta) {
            var filtered = getFilteredItems();
            var active = getActiveItem(filtered);
            if (!active) return;
            var idx = filtered.indexOf(active);
            var targetIdx = idx + delta;
            if (targetIdx >= 0 && targetIdx < filtered.length) {
                stopTimer();
                state.activeKey = itemKey(filtered[targetIdx]);
                renderAll();
            }
        }
        if (prevBtn) prevBtn.addEventListener("click", function () { navigate(-1); });
        if (nextBtn) nextBtn.addEventListener("click", function () { navigate(1); });

        // Delete manual question entry
        var delBtn = document.getElementById("btn-delete-question");
        if (delBtn) {
            delBtn.addEventListener("click", function () {
                var active = getActiveItem(getFilteredItems());
                if (!active || !active.can_delete || !active.id) return;
                stopTimer();
                fetch(baseUrl() + "/questions/" + encodeURIComponent(active.id) + "/delete", {
                    method: "POST",
                    headers: {
                        "Accept": "application/json",
                        "X-CSRF-Token": csrfToken,
                    },
                })
                    .then(function (resp) {
                        return resp.json().then(function (data) {
                            if (!resp.ok) throw new Error((data && data.detail) || t("js_ea_toast_delete_err"));
                            return data;
                        });
                    })
                    .then(function () {
                        state.items = state.items.filter(function (it) { return it.id !== active.id; });
                        state.activeKey = null;
                        renderAll();
                        showToast(t("js_ea_toast_deleted"), false);
                    })
                    .catch(function (err) {
                        showToast(err.message || t("js_ea_toast_delete_err"), true);
                    });
            });
        }

        // Manual quick add form
        var subjSelect = document.getElementById("manual-subject-select");
        var customSubjInput = document.getElementById("manual-custom-subject");
        if (subjSelect && customSubjInput) {
            subjSelect.addEventListener("change", function () {
                customSubjInput.classList.toggle("hidden", subjSelect.value !== "__custom__");
            });
        }

        function getSelectedManualSubject() {
            var selectedOpt = subjSelect ? subjSelect.options[subjSelect.selectedIndex] : null;
            var subjectIdVal = subjSelect && subjSelect.value !== "__custom__" ? subjSelect.value : "";
            var subjectNameVal = "";
            if (subjSelect && subjSelect.value === "__custom__" && customSubjInput) {
                subjectNameVal = customSubjInput.value.trim();
            } else if (selectedOpt) {
                subjectNameVal = selectedOpt.getAttribute("data-name") || "";
            }
            return {
                subject_id: subjectIdVal || null,
                subject_name: subjectNameVal,
            };
        }

        function applyImportedQuestionsResponse(data) {
            if (Array.isArray(data.items)) {
                state.items = data.items;
            }
            if (data.focus_question_number) {
                var match = state.items.find(function (it) {
                    return it.question_number === data.focus_question_number &&
                        (it.raw_subject_name || "") === (data.focus_subject_name || "");
                });
                if (match) state.activeKey = itemKey(match);
            }
            state.filterStatus = "all";
            state.filterSubject = "all";
            state.filterTag = "all";
            state.reviewOnly = false;
            renderAll();
            var msg = t("js_ea_toast_added", { count: fmtDigits(data.created || 0) });
            if (data.skipped) {
                msg += t("js_ea_toast_skipped_suffix", { count: fmtDigits(data.skipped) });
            }
            showToast(msg, false);
        }

        var addForm = document.getElementById("manual-add-form");
        if (addForm) {
            addForm.addEventListener("submit", function (ev) {
                ev.preventDefault();
                var errEl = document.getElementById("manual-add-error");
                if (errEl) errEl.classList.add("hidden");

                var qInput = document.getElementById("manual-qnums-input");
                var statusSelect = document.getElementById("manual-status-select");
                var subjInfo = getSelectedManualSubject();

                fetch(baseUrl() + "/questions/add", {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "X-CSRF-Token": csrfToken,
                    },
                    body: JSON.stringify({
                        subject_id: subjInfo.subject_id,
                        subject_name: subjInfo.subject_name,
                        question_status: statusSelect ? statusSelect.value : "wrong",
                        question_numbers: qInput ? qInput.value : "",
                    }),
                })
                    .then(function (resp) {
                        return resp.json().then(function (data) {
                            if (!resp.ok) throw new Error((data && data.detail) || t("js_ea_add_error"));
                            return data;
                        });
                    })
                    .then(function (data) {
                        if (qInput) qInput.value = "";
                        applyImportedQuestionsResponse(data);
                    })
                    .catch(function (err) {
                        if (errEl) {
                            errEl.textContent = err.message || t("js_ea_add_error");
                            errEl.classList.remove("hidden");
                        }
                    });
            });
        }

        // Answer-Sheet Image Parser & Review-Before-Save
        var sheetForm = document.getElementById("answer-sheet-import-form");
        var sheetReviewPanel = document.getElementById("answer-sheet-review-panel");
        var sheetWrongInput = document.getElementById("sheet-review-wrong");
        var sheetUnansInput = document.getElementById("sheet-review-unanswered");
        var sheetParseErr = document.getElementById("sheet-parse-error");
        var sheetSummary = document.getElementById("sheet-scan-summary");
        var sheetWarnings = document.getElementById("sheet-scan-warnings");
        var sheetParseBtn = document.getElementById("sheet-parse-submit");

        if (sheetForm) {
            sheetForm.addEventListener("submit", function (ev) {
                ev.preventDefault();
                if (sheetParseErr) sheetParseErr.classList.add("hidden");
                var fileInput = document.getElementById("sheet-image-input");
                var startInput = document.getElementById("sheet-start-qnum");
                if (!fileInput || !fileInput.files || !fileInput.files.length) {
                    if (sheetParseErr) {
                        sheetParseErr.textContent = t("js_ea_img_select_file");
                        sheetParseErr.classList.remove("hidden");
                    }
                    return;
                }

                var fd = new FormData();
                fd.append("image", fileInput.files[0]);
                fd.append("start_question_number", startInput ? (startInput.value || "1") : "1");

                if (sheetParseBtn) {
                    sheetParseBtn.disabled = true;
                    sheetParseBtn.textContent = t("js_ea_img_parsing");
                }

                fetch(baseUrl() + "/parse-answer-sheet", {
                    method: "POST",
                    headers: {
                        "Accept": "application/json",
                        "X-CSRF-Token": csrfToken,
                    },
                    body: fd,
                })
                    .then(function (resp) {
                        return resp.json().then(function (data) {
                            if (!resp.ok) throw new Error((data && data.detail) || t("js_ea_img_parse_error"));
                            return data;
                        });
                    })
                    .then(function (data) {
                        var wrongArr = Array.isArray(data.wrong_questions) ? data.wrong_questions : [];
                        var unansArr = Array.isArray(data.unanswered_questions) ? data.unanswered_questions : [];
                        if (sheetWrongInput) sheetWrongInput.value = wrongArr.join(", ");
                        if (sheetUnansInput) sheetUnansInput.value = unansArr.join(", ");
                        if (sheetSummary) {
                            sheetSummary.textContent = t("js_ea_img_scan_summary", {
                                rows: fmtDigits(data.total_rows_scanned || 0),
                                cols: fmtDigits(data.detected_columns || 0),
                                wrong: fmtDigits(wrongArr.length),
                                unans: fmtDigits(unansArr.length),
                            });
                        }
                        if (sheetWarnings) {
                            var warnList = Array.isArray(data.warnings) ? data.warnings.slice() : [];
                            if (!wrongArr.length && !unansArr.length) {
                                warnList.push(t("js_ea_img_nothing_found"));
                            }
                            if (warnList.length) {
                                sheetWarnings.textContent = warnList.join(" ");
                                sheetWarnings.classList.remove("hidden");
                            } else {
                                sheetWarnings.classList.add("hidden");
                            }
                        }
                        if (sheetReviewPanel) sheetReviewPanel.classList.remove("hidden");
                    })
                    .catch(function (err) {
                        if (sheetParseErr) {
                            sheetParseErr.textContent = err.message || t("js_ea_img_parse_error");
                            sheetParseErr.classList.remove("hidden");
                        }
                    })
                    .finally(function () {
                        if (sheetParseBtn) {
                            sheetParseBtn.disabled = false;
                            sheetParseBtn.textContent = "📷 " + t("ea_img_parse_btn");
                        }
                    });
            });
        }

        var sheetCancelBtn = document.getElementById("sheet-cancel-review");
        if (sheetCancelBtn && sheetReviewPanel) {
            sheetCancelBtn.addEventListener("click", function () {
                sheetReviewPanel.classList.add("hidden");
            });
        }

        var sheetConfirmBtn = document.getElementById("sheet-confirm-import");
        if (sheetConfirmBtn) {
            sheetConfirmBtn.addEventListener("click", function () {
                if (sheetParseErr) sheetParseErr.classList.add("hidden");
                var subjInfo = getSelectedManualSubject();
                fetch(baseUrl() + "/questions/import", {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "X-CSRF-Token": csrfToken,
                    },
                    body: JSON.stringify({
                        subject_id: subjInfo.subject_id,
                        subject_name: subjInfo.subject_name,
                        wrong_numbers: sheetWrongInput ? sheetWrongInput.value : "",
                        unanswered_numbers: sheetUnansInput ? sheetUnansInput.value : "",
                    }),
                })
                    .then(function (resp) {
                        return resp.json().then(function (data) {
                            if (!resp.ok) throw new Error((data && data.detail) || t("js_ea_add_error"));
                            return data;
                        });
                    })
                    .then(function (data) {
                        if (sheetReviewPanel) sheetReviewPanel.classList.add("hidden");
                        if (sheetWrongInput) sheetWrongInput.value = "";
                        if (sheetUnansInput) sheetUnansInput.value = "";
                        applyImportedQuestionsResponse(data);
                    })
                    .catch(function (err) {
                        if (sheetParseErr) {
                            sheetParseErr.textContent = err.message || t("js_ea_add_error");
                            sheetParseErr.classList.remove("hidden");
                        }
                    });
            });
        }

        // Keyboard shortcuts when not focused in inputs
        document.addEventListener("keydown", function (ev) {
            if (ev.key === "Escape" && modal && !modal.classList.contains("hidden")) {
                modal.classList.add("hidden");
                modal.classList.remove("flex");
                return;
            }
            var tag = ev.target && ev.target.tagName ? ev.target.tagName.toLowerCase() : "";
            if (tag === "input" || tag === "textarea" || tag === "select") return;
            if (isRtl()) {
                if (ev.key === "ArrowLeft") navigate(1);
                else if (ev.key === "ArrowRight") navigate(-1);
            } else {
                if (ev.key === "ArrowRight") navigate(1);
                else if (ev.key === "ArrowLeft") navigate(-1);
            }
        });
    }

    wireEvents();
    renderAll();
})();
