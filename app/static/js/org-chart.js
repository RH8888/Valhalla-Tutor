/**
 * Interactive Visual Organization Chart Studio (vanilla JS, zero external dependencies).
 * Features: zoom/pan/pinch/fit/fullscreen/minimap, auto subtree layout, nested departments,
 * 6 view modes, 3 accessible layouts (canvas/tree/list), drag-and-drop with impact preview
 * & optimistic locking, employee drawer, intelligence panel, delegations, VPS-safe transfers,
 * department/position/settings CRUD, and permission-filtered PNG/PDF export.
 */
(function () {
    "use strict";

    var cfgEl = document.getElementById("org-chart-config");
    if (!cfgEl) return;
    var CFG = JSON.parse(cfgEl.textContent || "{}");
    var T = CFG.i18n || {};
    var FA = CFG.locale === "fa";

    function tr(key, fallback) {
        return T[key] || fallback || key;
    }

    function getCsrf() {
        var m = document.querySelector('meta[name="csrf-token"]');
        if (m && m.content) return m.content;
        return CFG.csrf_token || "";
    }

    function api(url, opts) {
        opts = opts || {};
        var headers = Object.assign({ "Accept": "application/json" }, opts.headers || {});
        if (opts.body && typeof opts.body === "object") {
            headers["Content-Type"] = "application/json";
            opts.body = JSON.stringify(opts.body);
        }
        var csrf = getCsrf();
        if (csrf && opts.method && opts.method !== "GET") headers["X-CSRF-Token"] = csrf;
        return fetch(url, Object.assign({ headers: headers, credentials: "same-origin" }, opts))
            .then(function (r) {
                return r.json().catch(function () { throw new Error(tr("error")); }).then(function (data) {
                    if (!r.ok) {
                        var err = new Error(data.detail || ("HTTP " + r.status));
                        err.status = r.status;
                        err.data = data;
                        throw err;
                    }
                    return data;
                });
            });
    }

    function esc(s) {
        var d = document.createElement("div");
        d.textContent = s == null ? "" : String(s);
        return d.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    }

    function showToast(msg, isError) {
        var el = document.getElementById("org-toast");
        if (!el) return;
        el.textContent = msg;
        el.classList.toggle("is-error", Boolean(isError));
        el.classList.add("is-visible");
        clearTimeout(el._timer);
        el._timer = setTimeout(function () { el.classList.remove("is-visible"); }, 3400);
    }

    var state = {
        data: null,
        mode: (CFG.org_settings && CFG.org_settings.default_view_mode) || "hierarchy",
        layout: window.innerWidth < 768 ? "tree" : ((CFG.org_settings && CFG.org_settings.default_layout) || "canvas"),
        showArchived: Boolean(CFG.org_settings && CFG.org_settings.show_archived_by_default),
        showMinimap: true,
        zoom: 1,
        panX: 80,
        panY: 40,
        collapsed: {},
        expandedStudents: {},
        selectedId: null,
        subjectFilter: "",
        searchMatches: null,
        layoutNodes: [],
        layoutEdges: [],
        bounds: { minX: 0, minY: 0, maxX: 800, maxY: 600 },
    };
    var cardDrag = null;
    var positionRelationships;

    var studioEl = document.getElementById("org-studio");
    var stageEl = document.getElementById("org-stage");
    var worldEl = document.getElementById("org-world");
    var edgesSvg = document.getElementById("org-edges-svg");
    var nodesLayer = document.getElementById("org-nodes-layer");
    var altViewEl = document.getElementById("org-alt-view");
    var minimapWrap = document.getElementById("org-minimap");
    var minimapCanvas = document.getElementById("org-minimap-canvas");
    var searchInput = document.getElementById("org-search-input");
    var searchDropdown = document.getElementById("org-search-dropdown");

    function deptName(d) {
        if (!d) return "";
        return FA ? d.name : (d.name_en || d.name);
    }

    function jobTitle(s) {
        if (!s) return "";
        return FA ? (s.job_title || s.job_title_en || "") : (s.job_title_en || s.job_title || "");
    }

    var loadSequence = 0;
    var renderRelationships = window.initOrgRelationships(api, esc, showToast, function (fit) {
        return loadData(!fit);
    });

    function loadData(keepTransform) {
        var sequence = ++loadSequence;
        return api("/api/admin/org/chart?include_archived=" + (state.showArchived ? "true" : "false"))
            .then(function (data) {
                if (sequence !== loadSequence) return;
                state.data = data;
                if (state.mode === "permissions" && !data.viewer.can_view_roles) {
                    state.mode = "hierarchy";
                }
                renderToolbarState();
                renderKpiStrip();
                renderPrintReport();
                renderSubjectFilter();
                render();
                if (!keepTransform && state.layout === "canvas") {
                    setTimeout(fitToScreen, 40);
                }
            })
            .catch(function (err) {
                showToast(err.message || tr("error"), true);
            });
    }

    function renderToolbarState() {
        var viewer = (state.data && state.data.viewer) || {};
        document.querySelectorAll("[data-org-mode]").forEach(function (btn) {
            var m = btn.getAttribute("data-org-mode");
            if (m === "permissions") btn.classList.toggle("hidden", !viewer.can_view_roles);
            btn.classList.toggle("is-active", state.layout === "canvas" && m === state.mode);
        });
        document.querySelectorAll("[data-org-layout]").forEach(function (btn) {
            btn.classList.toggle("is-active", btn.getAttribute("data-org-layout") === state.layout);
        });
        document.querySelectorAll("[data-require-manage]").forEach(function (el) {
            el.classList.toggle("hidden", !viewer.can_manage);
        });
        document.querySelectorAll("[data-require-configure]").forEach(function (el) {
            el.classList.toggle("hidden", !viewer.can_configure);
        });
        document.querySelectorAll("[data-require-export]").forEach(function (el) {
            el.classList.toggle("hidden", !viewer.can_export);
        });
        document.querySelectorAll("[data-require-transfer]").forEach(function (el) {
            el.classList.toggle("hidden", !(viewer.can_transfer && viewer.can_assign_students));
        });
    }

    function renderKpiStrip() {
        var strip = document.getElementById("org-kpi-strip");
        if (!strip || !state.data) return;
        var sum = state.data.summary;
        var chips = [
            '<span class="org-kpi-chip">👥 ' + sum.active_staff + '/' + sum.total_staff + ' ' + esc(tr("staff")) + '</span>',
            '<span class="org-kpi-chip">🏛️ ' + sum.total_departments + ' ' + esc(tr("departments")) + '</span>',
            '<span class="org-kpi-chip">🎓 ' + sum.total_students + ' ' + esc(tr("students")) + '</span>',
        ];
        if (sum.overloaded_count > 0) {
            chips.push('<span class="org-kpi-chip is-danger">🔥 ' + sum.overloaded_count + ' ' + esc(tr("overloaded")) + '</span>');
        }
        if (sum.unassigned_student_count > 0) {
            chips.push('<span class="org-kpi-chip is-warn">⚠️ ' + sum.unassigned_student_count + ' ' + esc(tr("unassigned")) + '</span>');
        }
        if (sum.vacant_count > 0) {
            chips.push('<span class="org-kpi-chip is-warn">🪑 ' + sum.vacant_count + ' ' + esc(tr("vacant")) + '</span>');
        }
        if (sum.active_delegation_count > 0) {
            chips.push('<span class="org-kpi-chip is-info">⏳ ' + sum.active_delegation_count + ' ' + esc(tr("delegations")) + '</span>');
        }
        if (sum.pending_approvals_count > 0) {
            chips.push('<a href="/tutor/admin/approvals" class="org-kpi-chip is-info" style="text-decoration:none;">🔐 ' + sum.pending_approvals_count + ' ' + esc(tr("pending_vps")) + '</a>');
        }
        strip.innerHTML =
            '<div class="flex flex-wrap items-center gap-1.5">' + chips.join("") + '</div>' +
            '<div class="text-[11px] font-semibold opacity-80">🔒 ' + esc(tr("security_note")) + '</div>';
    }

    function renderSubjectFilter() {
        var sel = document.getElementById("org-subject-filter");
        if (!sel || !state.data) return;
        sel.classList.toggle("hidden", state.layout !== "canvas" || state.mode !== "subjects");
        var cur = state.subjectFilter;
        var opts = ['<option value="">' + esc(tr("all_subjects")) + '</option>'];
        (state.data.subjects || []).forEach(function (sub) {
            opts.push('<option value="' + esc(sub.id) + '"' + (cur === sub.id ? " selected" : "") + '>' + esc(sub.name) + '</option>');
        });
        sel.innerHTML = opts.join("");
    }

    function render() {
        if (!state.data) return;
        if (cardDrag) finishCardDrag(false);
        var isCanvas = state.layout === "canvas";
        stageEl.classList.toggle("hidden", !isCanvas);
        altViewEl.classList.toggle("hidden", isCanvas);
        document.getElementById("org-dock").classList.toggle("hidden", !isCanvas);
        minimapWrap.classList.toggle("hidden", !isCanvas || !state.showMinimap);

        if (isCanvas) {
            if (state.mode === "departments") renderDepartmentCanvas();
            else renderHierarchyCanvas();
            applyTransform(false);
        } else if (state.layout === "tree") {
            renderTreeView();
        } else {
            renderListView();
        }
        positionRelationships = renderRelationships(state.data, isCanvas && state.mode !== "departments" ? state.layoutNodes : null);
        document.getElementById("org-btn-export-png").classList.toggle("hidden",
            !isCanvas || !state.layoutNodes.length || !state.data.viewer.can_export);
    }

    // ---------- Automatic Subtree Layout Algorithm ----------
    function buildChildrenMap(staffList) {
        var byId = {};
        staffList.forEach(function (s) { byId[s.id] = s; });
        var children = {};
        var roots = [];
        staffList.forEach(function (s) {
            var mgr = s.effective_manager_id;
            if (mgr && byId[mgr] && mgr !== s.id) {
                if (!children[mgr]) children[mgr] = [];
                children[mgr].push(s);
            } else {
                roots.push(s);
            }
        });
        Object.keys(children).forEach(function (k) {
            children[k].sort(function (a, b) {
                return (a.sort_order - b.sort_order) || a.full_name.localeCompare(b.full_name);
            });
        });
        roots.sort(function (a, b) {
            if (a.is_owner !== b.is_owner) return a.is_owner ? -1 : 1;
            return a.full_name.localeCompare(b.full_name);
        });
        return { byId: byId, children: children, roots: roots };
    }

    function countDescendants(id, children) {
        var list = children[id] || [];
        var total = list.length;
        list.forEach(function (c) { total += countDescendants(c.id, children); });
        return total;
    }

    function collectDescendantIds(id, children, out) {
        out = out || {};
        (children[id] || []).forEach(function (c) {
            out[c.id] = true;
            collectDescendantIds(c.id, children, out);
        });
        return out;
    }

    function renderHierarchyCanvas() {
        var staffList = state.data.staff || [];
        var compact = Boolean(state.data.settings && state.data.settings.compact_cards);
        var cardW = compact ? 224 : 256;
        var cardH = state.mode === "hierarchy" ? (compact ? 116 : 148) : 178;
        var hGap = 56;
        var vGap = 100;

        var g = buildChildrenMap(staffList);
        var widthCache = {};

        function measure(id) {
            if (widthCache[id] != null) return widthCache[id];
            if (state.collapsed[id]) {
                widthCache[id] = cardW;
                return cardW;
            }
            var kids = g.children[id] || [];
            if (!kids.length) {
                widthCache[id] = cardW;
                return cardW;
            }
            var sum = 0;
            kids.forEach(function (k, idx) {
                sum += measure(k.id);
                if (idx > 0) sum += hGap;
            });
            widthCache[id] = Math.max(cardW, sum);
            return widthCache[id];
        }

        var nodes = [];
        var edges = [];

        function place(s, xLeft, y) {
            var totalW = measure(s.id);
            var x = xLeft + (totalW - cardW) / 2;
            nodes.push({ staff: s, x: x, y: y, w: cardW, h: cardH });
            if (state.collapsed[s.id]) return;
            var kids = g.children[s.id] || [];
            var cursor = xLeft;
            var kidsTotal = 0;
            kids.forEach(function (k, idx) {
                kidsTotal += measure(k.id) + (idx > 0 ? hGap : 0);
            });
            if (kidsTotal < totalW) cursor += (totalW - kidsTotal) / 2;
            kids.forEach(function (k) {
                var kw = measure(k.id);
                var ky = y + cardH + vGap;
                edges.push({ parent: s.id, child: k.id, implicit: Boolean(k.is_implicit_root_link),
                    highlight: state.selectedId === s.id || state.selectedId === k.id, type: "hierarchy" });
                place(k, cursor, ky);
                cursor += kw + hGap;
            });
        }

        var rootCursor = 0;
        g.roots.forEach(function (r) {
            place(r, rootCursor, 0);
            rootCursor += measure(r.id) + hGap * 2;
        });

        // Measure the real card heights once, including expanded student lists.
        drawStaffNodes(nodes, g.children, compact);
        var posById = {};
        var pinned = state.data.node_positions || {};
        nodes.forEach(function (n) {
            n.h = n.el.offsetHeight || cardH;
            posById[n.staff.id] = n;
        });
        edges.forEach(function (e) {
            var parent = posById[e.parent];
            posById[e.child].y = parent.y + parent.h + vGap;
        });
        nodes.forEach(function (n) {
            var saved = pinned["staff:" + n.staff.id];
            if (saved && saved.is_pinned) {
                n.x = saved.x;
                n.y = saved.y;
            }
            n.el.style.left = n.x + "px";
            n.el.style.top = n.y + "px";
        });
        (state.data.delegations || []).forEach(function (d) {
            var a = posById[d.delegator_user_id];
            var b = posById[d.delegate_user_id];
            if (!a || !b) return;
            edges.push({
                parent: d.delegator_user_id,
                child: d.delegate_user_id,
                type: "delegation",
                label: d.title,
            });
        });

        state.layoutNodes = nodes;
        state.layoutEdges = edges;
        computeBounds(nodes);
        drawSvgEdges(edges, posById);
    }

    function drawSvgEdges(edges, posById) {
        var b = state.bounds;
        var pad = 120;
        edgesSvg.setAttribute("width", Math.max(800, b.maxX - b.minX + pad * 2));
        edgesSvg.setAttribute("height", Math.max(600, b.maxY - b.minY + pad * 2));
        edgesSvg.style.transform = "translate(" + (b.minX - pad) + "px," + (b.minY - pad) + "px)";

        var ox = b.minX - pad;
        var oy = b.minY - pad;
        edgesSvg.replaceChildren();
        edges.forEach(function (e) {
            var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
            var delegation = e.type === "delegation";
            path.setAttribute("class", "org-edge-path" + (delegation ? " is-delegation" : "") +
                (e.implicit ? " is-implicit" : "") + (e.highlight ? " is-highlight" : ""));
            edgesSvg.appendChild(path);
            function positionEdge() {
                if (posById) {
                    var a = posById[e.parent], b = posById[e.child];
                    e.fromX = a.x + (delegation ? a.w : a.w / 2);
                    e.fromY = a.y + (delegation ? a.h / 2 : a.h);
                    e.toX = b.x + (delegation ? 0 : b.w / 2);
                    e.toY = b.y + (delegation ? b.h / 2 : 0);
                }
                var x1 = e.fromX - ox, y1 = e.fromY - oy;
                var x2 = e.toX - ox, y2 = e.toY - oy;
                var midY = (y1 + y2) / 2;
                var curve = delegation
                    ? " Q" + (x1 + x2) / 2 + " " + (Math.min(y1, y2) - 44)
                    : " C" + x1 + " " + midY + ", " + x2 + " " + midY + ",";
                path.setAttribute("d", "M" + x1 + " " + y1 + curve + " " + x2 + " " + y2);
            }
            positionEdge();
            if (posById) {
                posById[e.parent].updateEdges.push(positionEdge);
                posById[e.child].updateEdges.push(positionEdge);
            }
        });
    }

    function drawStaffNodes(nodes, children, compact) {
        var viewer = state.data.viewer || {};
        var showStudents = state.data.settings.show_student_counts_on_cards;
        var showBars = state.data.settings.show_workload_bars_on_cards;
        var canDrag = Boolean(viewer.can_manage);
        var connectionCounts = {};
        if (state.mode === "teams") (state.data.relationships || []).forEach(function (r) {
            if (r.relationship_type === "advisor_student") return;
            [r.source_user_id, r.target_user_id].forEach(function (id) {
                connectionCounts[id] = (connectionCounts[id] || 0) + 1;
            });
        });

        nodesLayer.innerHTML = "";
        nodes.forEach(function (item) {
            var s = item.staff;
            var card = document.createElement("div");
            item.el = card;
            item.updateEdges = [];
            card.className = "org-node"
                + (s.is_owner ? " is-owner" : "")
                + (!s.is_active ? " is-inactive" : "")
                + (compact ? " is-compact" : "")
                + (state.selectedId === s.id ? " is-selected" : "");
            if (state.mode === "subjects" && state.subjectFilter) {
                var hasSubj = (s.teacher_subjects || []).some(function (ts) { return ts.id === state.subjectFilter; });
                if (!hasSubj) card.classList.add("is-dimmed");
            }
            card.style.left = item.x + "px";
            card.style.top = item.y + "px";
            card.setAttribute("data-staff-id", s.id);
            card.setAttribute("role", "button");
            card.setAttribute("tabindex", "0");

            var accent = s.primary_department_color || (s.is_owner ? "#f59e0b" : "#6366f1");
            var initials = (s.full_name || "?").trim().charAt(0).toUpperCase();
            var roleChip = "";
            if (s.is_owner) roleChip = '<span class="org-chip is-owner">👑 ' + esc(tr("owner")) + '</span>';
            else if (s.role_names && s.role_names.length) {
                roleChip = '<span class="org-chip is-role">' + esc(s.role_names[0]) + (s.role_names.length > 1 ? " +" + (s.role_names.length - 1) : "") + '</span>';
            }

            var deptChip = s.primary_department_name
                ? '<span class="org-chip">' + esc(FA ? s.primary_department_name : (s.primary_department_name_en || s.primary_department_name)) + '</span>'
                : "";

            var extraHtml = "";
            if (state.mode === "teams") {
                extraHtml = '<div class="org-chip-row"><span class="org-chip">' +
                    esc(FA ? "ارتباط‌ها" : "Connections") + ' · ' + (connectionCounts[s.id] || 0) + '</span></div>';
            } else if (state.mode === "subjects") {
                var subjTags = (s.teacher_subjects || []).slice(0, 4).map(function (ts) {
                    return '<span class="org-chip is-subj">' + esc(ts.name) + '</span>';
                }).join("");
                extraHtml = '<div class="org-chip-row">' + (subjTags || '<span class="org-chip opacity-60">' + esc(tr("no_subjects")) + '</span>') + '</div>';
            } else if (state.mode === "permissions" && !s.permissions_redacted) {
                extraHtml = '<div class="org-chip-row">'
                    + '<span class="org-chip is-perm">🔐 ' + s.effective_permission_count + ' ' + esc(tr("perms")) + '</span>'
                    + '<span class="org-chip">' + esc(s.access_scope || "none") + '</span>'
                    + '</div>';
            }

            var meterHtml = "";
            if (showBars || state.mode === "workload") {
                var wl = s.workload || {};
                var pct = Math.min(100, wl.load_pct || 0);
                var fillCls = wl.status === "overloaded" ? "is-overloaded" : (wl.status === "warning" ? "is-warning" : "");
                meterHtml = '<div class="org-meter-wrap">'
                    + '<div class="org-meter-meta"><span>' + esc(tr("workload")) + '</span><span>' + (wl.load_pct || 0) + '%</span></div>'
                    + '<div class="org-meter-track"><div class="org-meter-fill ' + fillCls + '" style="width:' + pct + '%"></div></div>'
                    + '</div>';
            }

            var studentHtml = "";
            if ((showStudents || state.mode === "students") && (s.student_count > 0 || state.mode === "students")) {
                var expanded = Boolean(state.expandedStudents[s.id]);
                var listHtml = "";
                if (expanded) {
                    if (s.students_redacted) {
                        listHtml = '<div class="text-[10px] text-slate-400 mt-1">🔒 ' + esc(tr("students_redacted")) + '</div>';
                    } else if (s.students && s.students.length) {
                        listHtml = '<div class="org-student-list">' + s.students.map(function (st) {
                            return '<a class="org-student-item" href="/tutor/students/' + esc(st.id) + '"><span>' + esc(st.full_name) + '</span><span class="opacity-70">' + esc(st.grade) + '</span></a>';
                        }).join("") + '</div>';
                    } else {
                        listHtml = '<div class="text-[10px] text-slate-400 mt-1">' + esc(tr("none_in_scope")) + '</div>';
                    }
                }
                studentHtml = '<div class="org-student-expand">'
                    + '<button type="button" class="org-student-pill" data-expand-students="' + esc(s.id) + '">'
                    + '🎓 ' + s.student_count + ' ' + esc(tr("students")) + (expanded ? " ▴" : " ▾")
                    + '</button>' + listHtml + '</div>';
            }

            var kids = children[s.id] || [];
            var collapseBtn = "";
            if (kids.length > 0) {
                var isCol = Boolean(state.collapsed[s.id]);
                var hiddenCnt = countDescendants(s.id, children);
                collapseBtn = '<button type="button" class="org-collapse-btn" data-toggle-collapse="' + esc(s.id) + '" title="' + esc(isCol ? tr("expand") : tr("collapse")) + '">'
                    + (isCol ? "+" + hiddenCnt : "−")
                    + '</button>';
            }

            card.innerHTML =
                '<div class="org-node-accent" style="background:' + esc(accent) + '"></div>' +
                '<div class="org-node-head">' +
                '<div class="org-avatar" style="background:' + esc(accent) + '">' + esc(initials) + '<span class="org-status-dot is-' + esc(s.employment_status) + '"></span></div>' +
                '<div style="min-width:0;flex:1;">' +
                '<div class="org-node-name">' + esc(s.full_name) + '</div>' +
                '<div class="org-node-title">' + esc(jobTitle(s) || "@" + s.username) + '</div>' +
                '</div>' +
                '</div>' +
                '<div class="org-chip-row">' + roleChip + deptChip + '</div>' +
                extraHtml + meterHtml + studentHtml + collapseBtn;

            // Interactions
            card.addEventListener("click", function (ev) {
                if (item.suppressClick && ev.detail) return;
                if (ev.target.closest("a, .org-port")) return;
                var colBtn = ev.target.closest("[data-toggle-collapse]");
                if (colBtn) {
                    ev.stopPropagation();
                    var tid = colBtn.getAttribute("data-toggle-collapse");
                    state.collapsed[tid] = !state.collapsed[tid];
                    render();
                    return;
                }
                var stuBtn = ev.target.closest("[data-expand-students]");
                if (stuBtn) {
                    ev.stopPropagation();
                    var sid = stuBtn.getAttribute("data-expand-students");
                    state.expandedStudents[sid] = !state.expandedStudents[sid];
                    render();
                    return;
                }
                openStaffDrawer(s.id);
            });
            card.addEventListener("keydown", function (ev) {
                if (ev.target === card && (ev.key === "Enter" || ev.key === " ")) {
                    ev.preventDefault();
                    openStaffDrawer(s.id);
                }
            });

            if (canDrag && !s.is_owner) {
                card.classList.add("is-movable");
                card.addEventListener("pointerdown", function (ev) {
                    if (ev.button !== 0 || !ev.isPrimary || cardDrag || panActive !== null) return;
                    item.suppressClick = false;
                    if (item.saving || ev.target.closest("a, button, .org-port, .org-student-list")) return;
                    cardDrag = {
                        item: item, pointerId: ev.pointerId, children: children,
                        startX: ev.clientX, startY: ev.clientY, x: item.x, y: item.y
                    };
                    card.setPointerCapture(ev.pointerId);
                });
            }

            nodesLayer.appendChild(card);
        });
    }

    // Move the existing elements so dragging never rebuilds cards or loses pointer capture.
    function positionCard(item, x, y, stageRect) {
        item.x = x;
        item.y = y;
        item.el.style.left = x + "px";
        item.el.style.top = y + "px";
        item.updateEdges.forEach(function (update) { update(); });
        if (positionRelationships) positionRelationships();
        computeBounds(state.layoutNodes);
        renderMinimap(stageRect);
    }

    function previewCardDrag(drag, ev) {
        var item = drag.item;
        var rect = stageEl.getBoundingClientRect();
        var px = ev.clientX - rect.left, py = ev.clientY - rect.top;
        var cx = (px - state.panX) / state.zoom, cy = (py - state.panY) / state.zoom;
        var x = Math.round(drag.x + (ev.clientX - drag.startX) / state.zoom);
        var y = Math.round(drag.y + (ev.clientY - drag.startY) / state.zoom);
        drag.outside = px < 0 || py < 0 || px >= rect.width || py >= rect.height;
        var target = null, overlaps = false;
        state.layoutNodes.forEach(function (n) {
            if (n === item) return;
            if (cx >= n.x && cx < n.x + n.w && cy >= n.y && cy < n.y + n.h) target = n;
            if (x < n.x + n.w + 16 && x + item.w + 16 > n.x &&
                y < n.y + n.h + 16 && y + item.h + 16 > n.y) overlaps = true;
        });
        if (drag.target !== target) {
            if (drag.target) drag.target.el.classList.remove("is-drop-valid", "is-drop-invalid");
            if (target) target.el.classList.add(drag.descendants[target.staff.id] ? "is-drop-invalid" : "is-drop-valid");
            drag.target = target;
        }
        drag.invalid = drag.outside || (target ? !!drag.descendants[target.staff.id] : overlaps);
        item.el.classList.toggle("is-drop-invalid", drag.invalid);
        item.el.classList.toggle("is-over-staff", !!target);
        positionCard(item, x, y, rect);
    }

    stageEl.addEventListener("pointermove", function (ev) {
        var drag = cardDrag;
        if (!drag || drag.pointerId !== ev.pointerId) return;
        if (!drag.moving) {
            if (Math.hypot(ev.clientX - drag.startX, ev.clientY - drag.startY) < 5) return;
            drag.moving = true;
            drag.item.suppressClick = true;
            drag.descendants = collectDescendantIds(drag.item.staff.id, drag.children, {});
            drag.item.el.classList.add("is-moving");
        }
        drag.latest = ev;
        if (!drag.frame) drag.frame = requestAnimationFrame(function () {
            drag.frame = null;
            previewCardDrag(drag, drag.latest);
        });
    });

    function finishCardDrag(dropEvent) {
        var drag = cardDrag;
        cardDrag = null;
        var item = drag.item, card = item.el;
        if (card.hasPointerCapture(drag.pointerId)) card.releasePointerCapture(drag.pointerId);
        if (!drag.moving) return;
        cancelAnimationFrame(drag.frame);
        if (dropEvent) previewCardDrag(drag, dropEvent);
        card.classList.remove("is-moving", "is-drop-invalid", "is-over-staff");
        if (drag.target) drag.target.el.classList.remove("is-drop-valid", "is-drop-invalid");

        // A drop on another person previews a reporting change, never a layout pin.
        if (!dropEvent || drag.invalid || drag.target) {
            positionCard(item, drag.x, drag.y);
            if (!dropEvent || drag.outside) return;
            if (drag.target) {
                if (!drag.invalid) confirmMoveStaff(item.staff.id, drag.target.staff.id);
            } else {
                showToast(FA ? "فضای خالی بیشتری انتخاب کنید." : "Choose an open space away from other cards.", true);
            }
            return;
        }
        if (item.x === drag.x && item.y === drag.y) return;
        var key = "staff:" + item.staff.id;
        var positions = state.data.node_positions;
        var previous = positions[key];
        var pin = { x: item.x, y: item.y, is_pinned: true };
        // Keep the drop visible even if the user switches chart views while saving.
        positions[key] = pin;
        item.saving = true;
        api("/api/admin/org/node-positions", {
            method: "POST", body: { positions: [{ node_key: key, x: item.x, y: item.y }] },
        }).then(function () {
            if (state.layout === "canvas" && state.mode !== "departments" && positions === state.data.node_positions) {
                document.getElementById("org-btn-reset-pos").classList.remove("hidden");
            }
        }).catch(function (err) {
            if (positions[key] === pin && positions === state.data.node_positions) {
                if (previous) positions[key] = previous;
                else delete positions[key];
                if (card.isConnected) positionCard(item, drag.x, drag.y);
                else render();
            }
            showToast(err.message, true);
        }).finally(function () { item.saving = false; });
    }

    stageEl.addEventListener("pointerup", function (ev) {
        if (cardDrag && cardDrag.pointerId === ev.pointerId) finishCardDrag(ev);
    });
    function cancelCardDrag(ev) {
        if (cardDrag && (ev.type === "blur" || cardDrag.pointerId === ev.pointerId)) finishCardDrag(false);
    }
    stageEl.addEventListener("pointercancel", cancelCardDrag);
    stageEl.addEventListener("lostpointercapture", cancelCardDrag);
    window.addEventListener("blur", cancelCardDrag);

    function renderDepartmentCanvas() {
        var depts = state.data.departments || [];
        var staffList = state.data.staff || [];
        var byParent = {};
        var dMap = {};
        depts.forEach(function (d) { dMap[d.id] = d; });
        var roots = [];
        depts.forEach(function (d) {
            if (d.parent_department_id && dMap[d.parent_department_id]) {
                if (!byParent[d.parent_department_id]) byParent[d.parent_department_id] = [];
                byParent[d.parent_department_id].push(d);
            } else {
                roots.push(d);
            }
        });
        var cardW = 280, hGap = 40, vGap = 72;
        var wCache = {};
        function measureD(id) {
            if (wCache[id] != null) return wCache[id];
            var kids = byParent[id] || [];
            if (!kids.length) { wCache[id] = cardW; return cardW; }
            var sum = 0;
            kids.forEach(function (k, i) { sum += measureD(k.id) + (i > 0 ? hGap : 0); });
            wCache[id] = Math.max(cardW, sum);
            return wCache[id];
        }
        var dNodes = [];
        var edges = [];
        function placeD(d, xLeft, y) {
            var members = staffList.filter(function (s) { return (s.department_ids || []).indexOf(d.id) !== -1; });
            var h = 92 + Math.min(8, members.length) * 34;
            var tw = measureD(d.id);
            var x = xLeft + (tw - cardW) / 2;
            dNodes.push({ dept: d, members: members, x: x, y: y, w: cardW, h: h });
            var kids = byParent[d.id] || [];
            var cursor = xLeft;
            kids.forEach(function (k) {
                var kw = measureD(k.id);
                var kx = cursor + (kw - cardW) / 2;
                var ky = y + h + vGap;
                edges.push({ fromX: x + cardW / 2, fromY: y + h, toX: kx + cardW / 2, toY: ky, type: "hierarchy" });
                placeD(k, cursor, ky);
                cursor += kw + hGap;
            });
        }
        var rc = 0;
        roots.forEach(function (r) { placeD(r, rc, 0); rc += measureD(r.id) + hGap * 2; });

        state.layoutNodes = dNodes.map(function (dn) { return { x: dn.x, y: dn.y, w: dn.w, h: dn.h, dept: dn.dept }; });
        state.layoutEdges = edges;
        computeBounds(state.layoutNodes);
        drawSvgEdges(edges);
        nodesLayer.innerHTML = "";

        if (!dNodes.length) {
            nodesLayer.innerHTML = '<div style="padding:2rem;text-align:center;width:360px;" class="org-node">'
                + '<div class="font-bold text-sm mb-2">' + esc(tr("no_departments")) + '</div>'
                + (state.data.viewer.can_manage
                    ? '<button type="button" class="org-btn org-btn-primary" id="org-empty-starter-btn">✨ ' + esc(tr("create_starter")) + '</button>'
                    : '')
                + '</div>';
            var sb = document.getElementById("org-empty-starter-btn");
            if (sb) sb.addEventListener("click", seedStarter);
            var empty = nodesLayer.firstElementChild;
            empty.style.left = empty.style.top = "0px";
            state.zoom = Math.min(1, (stageEl.clientWidth - 24) / empty.offsetWidth);
            state.panX = (stageEl.clientWidth - empty.offsetWidth * state.zoom) / 2;
            state.panY = Math.max(12, (stageEl.clientHeight - empty.offsetHeight * state.zoom) / 2);
            return;
        }

        dNodes.forEach(function (dn) {
            var d = dn.dept;
            var el = document.createElement("div");
            el.className = "org-dept-node";
            el.style.left = dn.x + "px";
            el.style.top = dn.y + "px";
            var memHtml = dn.members.slice(0, 8).map(function (m) {
                return '<div class="org-dept-member" data-open-staff="' + esc(m.id) + '"><span class="truncate font-bold">' + esc(m.full_name) + '</span><span class="opacity-70 text-[10px]">' + m.student_count + ' 🎓</span></div>';
            }).join("");
            if (!memHtml) memHtml = '<div class="text-xs text-slate-400 text-center py-2">' + esc(tr("empty_dept")) + '</div>';
            var editBtn = state.data.viewer.can_manage
                ? '<button type="button" class="text-xs bg-white/20 hover:bg-white/30 px-2 py-0.5 rounded cursor-pointer" data-edit-dept="' + esc(d.id) + '">✎</button>'
                : "";
            el.innerHTML =
                '<div class="org-dept-head" style="background:' + esc(d.color) + '">' +
                '<div class="min-w-0"><div class="font-extrabold text-sm truncate">' + esc(d.icon) + ' ' + esc(deptName(d)) + '</div>' +
                '<div class="text-[10px] opacity-90 truncate">' + (d.head_name ? esc(d.head_name) : "⚠️ " + esc(tr("vacant_head"))) + '</div></div>' +
                editBtn + '</div>' +
                '<div class="org-dept-body">' + memHtml + '</div>';
            el.querySelectorAll("[data-open-staff]").forEach(function (mEl) {
                mEl.addEventListener("click", function () { openStaffDrawer(mEl.getAttribute("data-open-staff")); });
            });
            var eb = el.querySelector("[data-edit-dept]");
            if (eb) eb.addEventListener("click", function (ev) { ev.stopPropagation(); openDepartmentModal(d); });
            nodesLayer.appendChild(el);
        });
    }

    function computeBounds(nodes) {
        if (!nodes.length) {
            state.bounds = { minX: 0, minY: 0, maxX: 600, maxY: 400 };
            return;
        }
        var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
        nodes.forEach(function (n) {
            minX = Math.min(minX, n.x);
            minY = Math.min(minY, n.y);
            maxX = Math.max(maxX, n.x + n.w);
            maxY = Math.max(maxY, n.y + n.h);
        });
        state.bounds = { minX: minX, minY: minY, maxX: maxX, maxY: maxY };
    }

    function applyTransform(immediate) {
        worldEl.classList.toggle("is-dragging-view", Boolean(immediate));
        worldEl.style.transform = "translate(" + state.panX + "px," + state.panY + "px) scale(" + state.zoom + ")";
        var zEl = document.getElementById("org-zoom-label");
        if (zEl) zEl.textContent = Math.round(state.zoom * 100) + "%";
        if (!state.minimapFrame) {
            state.minimapFrame = requestAnimationFrame(function () {
                state.minimapFrame = null;
                renderMinimap();
            });
        }
    }

    function fitToScreen() {
        if (!state.layoutNodes.length || !stageEl) return;
        var rect = stageEl.getBoundingClientRect();
        var b = state.bounds;
        var contentW = Math.max(1, b.maxX - b.minX + 120);
        var contentH = Math.max(1, b.maxY - b.minY + 120);
        var scale = Math.min(1.15, Math.max(0.28, Math.min((rect.width - 40) / contentW, (rect.height - 80) / contentH)));
        state.zoom = scale;
        state.panX = (rect.width - (b.maxX - b.minX) * scale) / 2 - b.minX * scale;
        state.panY = Math.max(36, (rect.height - (b.maxY - b.minY) * scale) / 2) - b.minY * scale;
        applyTransform(false);
    }

    function focusStaffNode(staffId) {
        state.selectedId = staffId;
        if (state.layout !== "canvas" || state.mode === "departments") {
            openStaffDrawer(staffId);
            return;
        }
        // Auto-expand ancestor chain
        var byId = {};
        (state.data.staff || []).forEach(function (s) { byId[s.id] = s; });
        var cur = byId[staffId], visited = new Set();
        while (cur && cur.effective_manager_id && !visited.has(cur.id)) {
            visited.add(cur.id);
            state.collapsed[cur.effective_manager_id] = false;
            cur = byId[cur.effective_manager_id];
        }
        render();
        var node = state.layoutNodes.find(function (n) { return n.staff && n.staff.id === staffId; });
        if (node) {
            var rect = stageEl.getBoundingClientRect();
            state.zoom = Math.max(state.zoom, 0.92);
            state.panX = rect.width / 2 - (node.x + node.w / 2) * state.zoom;
            state.panY = rect.height / 2 - (node.y + node.h / 2) * state.zoom;
            applyTransform(false);
        }
        openStaffDrawer(staffId);
    }

    function renderMinimap(stageRect) {
        if (!minimapCanvas || !state.showMinimap || state.layout !== "canvas") return;
        var ctx = minimapCanvas.getContext("2d");
        var w = 184 * 2, h = 120 * 2;
        if (minimapCanvas.width !== w) minimapCanvas.width = w;
        if (minimapCanvas.height !== h) minimapCanvas.height = h;
        ctx.clearRect(0, 0, w, h);
        var b = state.bounds;
        var bw = Math.max(1, b.maxX - b.minX + 160);
        var bh = Math.max(1, b.maxY - b.minY + 160);
        var sc = Math.min(w / bw, h / bh);
        var ox = (w - bw * sc) / 2 - (b.minX - 80) * sc;
        var oy = (h - bh * sc) / 2 - (b.minY - 80) * sc;
        state.layoutNodes.forEach(function (n) {
            ctx.fillStyle = (n.staff && n.staff.is_owner) ? "#f59e0b" : (n.staff && state.selectedId === n.staff.id ? "#4f46e5" : "#94a3b8");
            ctx.fillRect(n.x * sc + ox, n.y * sc + oy, Math.max(6, n.w * sc), Math.max(4, n.h * sc));
        });
        var rect = stageRect || stageEl.getBoundingClientRect();
        var vx = (-state.panX / state.zoom) * sc + ox;
        var vy = (-state.panY / state.zoom) * sc + oy;
        var vw = (rect.width / state.zoom) * sc;
        var vh = (rect.height / state.zoom) * sc;
        ctx.strokeStyle = "#4f46e5";
        ctx.lineWidth = 3;
        ctx.strokeRect(vx, vy, vw, vh);
    }

    // ---------- Pan & Zoom Events ----------
    var panActive = null, panStartX = 0, panStartY = 0, startPanX = 0, startPanY = 0;
    stageEl.addEventListener("pointerdown", function (ev) {
        if (cardDrag) return;
        if (ev.button !== 0 || !ev.isPrimary || ev.target.closest("button, .org-node, .org-dept-node, .org-rel-edge, .org-dock, .org-minimap")) return;
        panActive = ev.pointerId;
        panStartX = ev.clientX;
        panStartY = ev.clientY;
        startPanX = state.panX;
        startPanY = state.panY;
        stageEl.classList.add("is-panning");
        stageEl.setPointerCapture(ev.pointerId);
    });
    stageEl.addEventListener("pointermove", function (ev) {
        if (panActive !== ev.pointerId) return;
        state.panX = startPanX + (ev.clientX - panStartX);
        state.panY = startPanY + (ev.clientY - panStartY);
        applyTransform(true);
    });
    stageEl.addEventListener("lostpointercapture", function (ev) {
        if (panActive !== ev.pointerId) return;
        panActive = null;
        stageEl.classList.remove("is-panning");
    });
    stageEl.addEventListener("wheel", function (ev) {
        if (ev.target.closest(".org-student-list")) return;
        ev.preventDefault();
        if (cardDrag) return;
        var rect = stageEl.getBoundingClientRect();
        var mx = ev.clientX - rect.left;
        var my = ev.clientY - rect.top;
        var factor = ev.deltaY < 0 ? 1.12 : 0.89;
        zoomAt(factor, mx, my, true);
    }, { passive: false });

    function zoomAt(factor, mx, my, immediate) {
        var nextZoom = Math.min(2.2, Math.max(0.25, state.zoom * factor));
        var ratio = nextZoom / state.zoom;
        state.panX = mx - (mx - state.panX) * ratio;
        state.panY = my - (my - state.panY) * ratio;
        state.zoom = nextZoom;
        applyTransform(immediate);
    }

    // ---------- Accessible Tree & List Views ----------
    function renderTreeView() {
        var g = buildChildrenMap(state.data.staff || []);
        function renderBranch(list, isRoot) {
            if (!list || !list.length) return "";
            var html = '<ul class="org-tree-list' + (isRoot ? " org-tree-root" : "") + '">';
            list.forEach(function (s) {
                var kids = g.children[s.id] || [];
                var roleStr = s.is_owner ? "👑 " + tr("owner") : (s.role_names || []).join(", ");
                html += '<li><div class="org-tree-row" tabindex="0" role="button" data-open-staff="' + esc(s.id) + '">' +
                    '<div class="flex items-center gap-2 min-w-0">' +
                    '<span class="inline-block w-2.5 h-2.5 rounded-full shrink-0" style="background:' + esc(s.primary_department_color) + '"></span>' +
                    '<div class="min-w-0"><div class="text-sm font-extrabold truncate">' + esc(s.full_name) + '</div>' +
                    '<div class="text-xs text-slate-500 truncate">' + esc(jobTitle(s) || "@" + s.username) + (roleStr ? " · " + esc(roleStr) : "") + '</div></div></div>' +
                    '<div class="flex items-center gap-2 text-xs font-bold shrink-0">' +
                    '<span class="org-chip">🎓 ' + s.student_count + '</span>' +
                    '<span class="org-chip ' + (s.workload.status === "overloaded" ? "is-owner" : "") + '">' + s.workload.load_pct + '%</span>' +
                    '</div></div>' + renderBranch(kids, false) + '</li>';
            });
            return html + "</ul>";
        }
        altViewEl.innerHTML = renderBranch(g.roots, true);
        altViewEl.querySelectorAll("[data-open-staff]").forEach(function (el) {
            el.addEventListener("click", function () { openStaffDrawer(el.getAttribute("data-open-staff")); });
            el.addEventListener("keydown", function (ev) { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); openStaffDrawer(el.getAttribute("data-open-staff")); } });
        });
    }

    function renderListView() {
        var rows = (state.data.staff || []).map(function (s) {
            return '<tr class="border-b border-slate-200 dark:border-slate-700 hover:bg-indigo-50/40 cursor-pointer" data-open-staff="' + esc(s.id) + '">' +
                '<td class="p-2.5 font-bold">' + (s.is_owner ? "👑 " : "") + esc(s.full_name) + '<div class="text-[11px] font-normal text-slate-500" dir="ltr">@' + esc(s.username) + '</div></td>' +
                '<td class="p-2.5 text-xs">' + esc(jobTitle(s) || "—") + '</td>' +
                '<td class="p-2.5 text-xs">' + esc(FA ? (s.primary_department_name || "—") : (s.primary_department_name_en || s.primary_department_name || "—")) + '</td>' +
                '<td class="p-2.5 text-xs">' + esc((s.role_names || []).join(", ") || "—") + '</td>' +
                '<td class="p-2.5 text-xs font-bold">' + s.student_count + '</td>' +
                '<td class="p-2.5 text-xs font-bold">' + s.workload.load_pct + '%</td>' +
                '</tr>';
        }).join("");
        altViewEl.innerHTML =
            '<div class="overflow-x-auto bg-white dark:bg-slate-900 rounded-xl border border-slate-200 dark:border-slate-700">' +
            '<table class="w-full text-start text-sm"><thead><tr class="bg-slate-50 dark:bg-slate-800 text-xs text-slate-500">' +
            '<th class="p-2.5 text-start">' + esc(tr("employee")) + '</th>' +
            '<th class="p-2.5 text-start">' + esc(tr("position")) + '</th>' +
            '<th class="p-2.5 text-start">' + esc(tr("department")) + '</th>' +
            '<th class="p-2.5 text-start">' + esc(tr("roles")) + '</th>' +
            '<th class="p-2.5 text-start">' + esc(tr("students")) + '</th>' +
            '<th class="p-2.5 text-start">' + esc(tr("workload")) + '</th>' +
            '</tr></thead><tbody>' + rows + '</tbody></table></div>';
        altViewEl.querySelectorAll("[data-open-staff]").forEach(function (el) {
            el.addEventListener("click", function () { openStaffDrawer(el.getAttribute("data-open-staff")); });
        });
    }

    // ---------- Impact Preview & Drag-and-Drop Confirm ----------
    function confirmMoveStaff(staffId, newManagerId) {
        api("/api/admin/org/impact-preview", {
            method: "POST",
            body: { operation: "move_staff", user_id: staffId, new_manager_id: newManagerId },
        }).then(function (prev) {
            var body = document.getElementById("org-modal-body");
            document.getElementById("org-modal-title").textContent = tr("impact_preview");
            var warnHtml = (prev.warnings || []).map(function (w) { return '<div class="p-2 rounded-lg bg-amber-50 text-amber-800 text-xs">⚠️ ' + esc(w) + '</div>'; }).join("");
            var blkHtml = (prev.blockers || []).map(function (b) { return '<div class="p-2 rounded-lg bg-rose-50 text-rose-800 text-xs">⛔ ' + esc(b) + '</div>'; }).join("");
            body.innerHTML =
                '<div class="space-y-3 text-xs">' +
                '<div class="p-3 rounded-xl bg-slate-50 dark:bg-slate-800 border border-slate-200 dark:border-slate-700">' +
                '<div class="font-bold mb-1">' + esc(tr("affected_staff")) + ': ' + prev.affected_staff_count + '</div>' +
                '<div class="text-slate-500">🔒 ' + esc(prev.access_note) + '</div></div>' +
                blkHtml + warnHtml +
                '<div class="flex justify-end gap-2 pt-2">' +
                '<button type="button" class="org-btn" data-close-modal>' + esc(tr("cancel")) + '</button>' +
                (prev.valid ? '<button type="button" class="org-btn org-btn-primary" id="org-confirm-move-btn">' + esc(tr("confirm_move")) + '</button>' : '') +
                '</div></div>';
            openModal();
            var cBtn = document.getElementById("org-confirm-move-btn");
            if (cBtn) cBtn.addEventListener("click", function () {
                api("/api/admin/org/staff/" + staffId + "/move", {
                    method: "POST",
                    body: { new_manager_id: newManagerId, expected_structure_version: state.data.structure_version },
                }).then(function () {
                    closeModal();
                    showToast(tr("saved"));
                    loadData(true);
                }).catch(function (err) {
                    closeModal();
                    showToast(err.message, true);
                    if (err.status === 409) loadData(true);
                });
            });
        }).catch(function (err) { showToast(err.message, true); });
    }

    // ---------- Employee Management Slide-Over Drawer ----------
    var drawerBackdrop = document.getElementById("org-drawer-backdrop");
    var drawerBody = document.getElementById("org-drawer-body");
    var drawerTitle = document.getElementById("org-drawer-title");
    var drawerSub = document.getElementById("org-drawer-sub");
    var activeDrawerTab = "overview";
    var activeDrawerDetail = null;

    function openStaffDrawer(staffId) {
        state.selectedId = staffId;
        activeDrawerTab = "overview";
        activeDrawerDetail = null;
        drawerTitle.textContent = drawerSub.textContent = "";
        nodesLayer.querySelectorAll("[data-staff-id]").forEach(function (el) {
            el.classList.toggle("is-selected", el.dataset.staffId === staffId);
        });
        drawerBackdrop.classList.remove("hidden");
        drawerBody.innerHTML = '<div class="text-xs text-slate-400 py-8 text-center">…</div>';
        api("/api/admin/org/staff/" + staffId).then(function (detail) {
            if (staffId !== state.selectedId || drawerBackdrop.classList.contains("hidden")) return;
            activeDrawerDetail = detail;
            drawerTitle.textContent = (detail.staff.is_owner ? "👑 " : "") + detail.staff.full_name;
            drawerSub.textContent = (jobTitle(detail.staff) || "") + " · @" + detail.staff.username;
            renderDrawerTab();
        }).catch(function (err) { showToast(err.message, true); });
    }

    function closeDrawer() {
        drawerBackdrop.classList.add("hidden");
        activeDrawerDetail = null;
    }

    function renderDrawerTab() {
        if (!activeDrawerDetail) return;
        document.querySelectorAll("[data-drawer-tab]").forEach(function (btn) {
            btn.classList.toggle("is-active", btn.getAttribute("data-drawer-tab") === activeDrawerTab);
        });
        var d = activeDrawerDetail;
        var s = d.staff;
        var acts = d.available_actions;
        var staffOpts = (state.data.staff || []).filter(function (x) { return x.id !== s.id; }).map(function (x) {
            return '<option value="' + esc(x.id) + '">' + esc(x.full_name) + '</option>';
        }).join("");
        var deptOpts = '<option value="">—</option>' + (state.data.departments || []).map(function (dp) {
            return '<option value="' + esc(dp.id) + '">' + esc(deptName(dp)) + '</option>';
        }).join("");

        if (activeDrawerTab === "overview") {
            var linksHtml = "";
            if (d.links.staff_admin) linksHtml += '<a href="' + esc(d.links.staff_admin) + '" class="org-btn">🛡️ ' + esc(tr("staff_admin")) + '</a>';
            if (d.links.teacher_admin) linksHtml += '<a href="' + esc(d.links.teacher_admin) + '" class="org-btn">👨‍🏫 ' + esc(tr("teacher_admin")) + '</a>';
            if (d.links.approvals && d.pending_approvals.length) linksHtml += '<a href="' + esc(d.links.approvals) + '" class="org-btn">🔐 ' + d.pending_approvals.length + ' VPS</a>';

            var memRows = (s.memberships || []).map(function (m) {
                return '<div class="flex items-center justify-between p-2 rounded-lg bg-slate-50 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 text-xs">' +
                    '<span><strong>' + esc(FA ? m.department_name : m.department_name_en) + '</strong>' + (m.position_title ? " · " + esc(m.position_title) : "") + (m.responsibility_label ? " (" + esc(m.responsibility_label) + ")" : "") + '</span>' +
                    '<span class="org-chip">' + m.allocation_pct + '%</span></div>';
            }).join("") || '<div class="text-xs text-slate-400">' + esc(tr("no_memberships")) + '</div>';

            var editForm = "";
            if (acts.can_edit_org) {
                editForm =
                    '<form id="org-staff-edit-form" class="space-y-2.5 p-3 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/70 dark:bg-slate-800/50">' +
                    '<div class="text-xs font-extrabold">' + esc(tr("edit_org_profile")) + '</div>' +
                    '<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">' +
                    '<div><label class="org-field-label">' + esc(tr("job_title_fa")) + '</label><input name="job_title" class="org-input" value="' + esc(s.job_title || "") + '"></div>' +
                    '<div><label class="org-field-label">' + esc(tr("job_title_en")) + '</label><input name="job_title_en" class="org-input" value="' + esc(s.job_title_en || "") + '"></div>' +
                    '</div>' +
                    '<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">' +
                    (!s.is_owner ? '<div><label class="org-field-label">' + esc(tr("manager")) + '</label><select name="manager_user_id" class="org-select"><option value="">— ' + esc(tr("owner_root")) + '</option>' + staffOpts.replace('value="' + esc(s.manager_user_id || "") + '"', 'value="' + esc(s.manager_user_id || "") + '" selected') + '</select></div>' : '') +
                    '<div><label class="org-field-label">' + esc(tr("primary_dept")) + '</label><select name="primary_department_id" class="org-select">' + deptOpts.replace('value="' + esc(s.primary_department_id || "") + '"', 'value="' + esc(s.primary_department_id || "") + '" selected') + '</select></div>' +
                    '</div>' +
                    '<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">' +
                    '<div><label class="org-field-label">' + esc(tr("status")) + '</label><select name="employment_status" class="org-select">' +
                    ["active", "on_leave", "acting", "external"].map(function (st) {
                        return '<option value="' + st + '"' + (s.employment_status === st ? " selected" : "") + '>' + esc(st) + '</option>';
                    }).join("") + '</select></div>' +
                    '<div><label class="org-field-label">' + esc(tr("student_cap_override")) + '</label><input name="max_student_capacity" type="number" min="0" class="org-input" value="' + esc(d.max_student_capacity_override == null ? "" : d.max_student_capacity_override) + '"></div>' +
                    '</div>' +
                    '<div><label class="org-field-label">' + esc(tr("notes")) + '</label><textarea name="notes" rows="2" class="org-textarea">' + esc(d.notes || "") + '</textarea></div>' +
                    '<button type="submit" class="org-btn org-btn-primary w-full justify-center">' + esc(tr("save")) + '</button></form>';
            }

            drawerBody.innerHTML =
                '<div class="flex flex-wrap gap-2">' + linksHtml + '</div>' +
                '<div class="grid grid-cols-3 gap-2 text-center">' +
                '<div class="p-2.5 rounded-xl bg-slate-50 dark:bg-slate-800"><div class="text-lg font-extrabold">' + s.student_count + '</div><div class="text-[10px] text-slate-500">' + esc(tr("students")) + '</div></div>' +
                '<div class="p-2.5 rounded-xl bg-slate-50 dark:bg-slate-800"><div class="text-lg font-extrabold">' + s.direct_reports_count + '</div><div class="text-[10px] text-slate-500">' + esc(tr("direct_reports")) + '</div></div>' +
                '<div class="p-2.5 rounded-xl bg-slate-50 dark:bg-slate-800"><div class="text-lg font-extrabold">' + s.workload.load_pct + '%</div><div class="text-[10px] text-slate-500">' + esc(tr("workload")) + '</div></div></div>' +
                '<div class="space-y-1.5"><div class="text-xs font-extrabold">' + esc(tr("memberships")) + '</div>' + memRows + '</div>' +
                editForm;

            var ef = document.getElementById("org-staff-edit-form");
            if (ef) ef.addEventListener("submit", function (ev) {
                ev.preventDefault();
                var fd = new FormData(ef);
                var body = {
                    expected_version: s.version,
                    expected_structure_version: state.data.structure_version,
                    job_title: fd.get("job_title"),
                    job_title_en: fd.get("job_title_en"),
                    primary_department_id: fd.get("primary_department_id") || null,
                    employment_status: fd.get("employment_status"),
                    max_student_capacity: fd.get("max_student_capacity") === "" ? null : Number(fd.get("max_student_capacity")),
                    notes: fd.get("notes"),
                };
                if (!s.is_owner) body.manager_user_id = fd.get("manager_user_id") || null;
                api("/api/admin/org/staff/" + s.id, { method: "PATCH", body: body })
                    .then(function () {
                        showToast(tr("saved"));
                        loadData(true).then(function () { openStaffDrawer(s.id); });
                    })
                    .catch(function (err) { showToast(err.message, true); });
            });
        } else if (activeDrawerTab === "students") {
            var stuHtml = s.students_redacted
                ? '<div class="p-3 rounded-xl bg-slate-50 dark:bg-slate-800 text-xs">🔒 ' + esc(tr("students_redacted")) + '</div>'
                : ((s.students || []).map(function (st) {
                    return '<a href="/tutor/students/' + esc(st.id) + '" class="flex items-center justify-between p-2 rounded-lg border border-slate-200 dark:border-slate-700 hover:bg-indigo-50/40 text-xs font-bold"><span>🎓 ' + esc(st.full_name) + '</span><span class="text-slate-500">' + esc(st.grade) + '</span></a>';
                }).join("") || '<div class="text-xs text-slate-400">' + esc(tr("none_in_scope")) + '</div>');
            var subHtml = (s.teacher_subjects || []).map(function (ts) {
                return '<span class="org-chip is-subj">' + esc(ts.name) + '</span>';
            }).join("") || '<div class="text-xs text-slate-400">' + esc(tr("no_subjects")) + '</div>';
            drawerBody.innerHTML =
                '<div class="space-y-2"><div class="text-xs font-extrabold">' + esc(tr("teaching_subjects")) + '</div><div class="flex flex-wrap gap-1.5">' + subHtml + '</div></div>' +
                '<div class="space-y-2"><div class="text-xs font-extrabold">' + esc(tr("assigned_students")) + ' (' + s.student_count + ')</div><div class="space-y-1.5">' + stuHtml + '</div></div>';
        } else if (activeDrawerTab === "permissions") {
            if (s.permissions_redacted) {
                drawerBody.innerHTML = '<div class="p-3 rounded-xl bg-slate-50 dark:bg-slate-800 text-xs">🔒 ' + esc(tr("perms_redacted")) + '</div>';
            } else {
                var rHtml = (s.role_names || []).map(function (rn) { return '<span class="org-chip is-role">' + esc(rn) + '</span>'; }).join("");
                var pHtml = (s.effective_permissions || []).map(function (pk) { return '<span class="org-chip is-perm" dir="ltr">' + esc(pk) + '</span>'; }).join("");
                drawerBody.innerHTML =
                    '<div class="p-2.5 rounded-lg bg-indigo-50 dark:bg-indigo-950/50 text-xs">🔒 ' + esc(tr("security_note")) + '</div>' +
                    '<div><div class="text-xs font-extrabold mb-1">' + esc(tr("roles")) + '</div><div class="flex flex-wrap gap-1">' + (rHtml || "—") + '</div></div>' +
                    '<div><div class="text-xs font-extrabold mb-1">' + esc(tr("access_scope")) + ': <span class="org-chip">' + esc(s.access_scope) + '</span></div></div>' +
                    '<div><div class="text-xs font-extrabold mb-1">' + esc(tr("effective_perms")) + ' (' + s.effective_permission_count + ')</div><div class="flex flex-wrap gap-1">' + pHtml + '</div></div>';
            }
        } else if (activeDrawerTab === "transfers") {
            var dlgRows = (d.delegations || []).map(function (dg) {
                var revBtn = (dg.status === "active" && acts.can_delegate)
                    ? '<button type="button" class="org-btn org-btn-danger py-0.5 px-2 text-[10px]" data-revoke-dlg="' + esc(dg.id) + '">' + esc(tr("revoke")) + '</button>'
                    : '<span class="org-chip">' + esc(dg.status) + '</span>';
                return '<div class="flex items-center justify-between gap-2 p-2 rounded-lg border border-slate-200 dark:border-slate-700 text-xs">' +
                    '<div><div class="font-bold">' + esc(dg.title) + '</div><div class="text-[10px] text-slate-500">' + esc(dg.delegator_name) + ' → ' + esc(dg.delegate_name) + '</div></div>' +
                    revBtn + '</div>';
            }).join("") || '<div class="text-xs text-slate-400">' + esc(tr("no_delegations")) + '</div>';

            var dlgForm = acts.can_delegate
                ? '<form id="org-dlg-form" class="space-y-2 p-3 rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/70 dark:bg-slate-800/50">' +
                '<div class="text-xs font-extrabold">' + esc(tr("create_delegation")) + '</div>' +
                '<input name="title" required class="org-input" placeholder="' + esc(tr("delegation_title")) + '">' +
                '<select name="delegate_user_id" required class="org-select">' + staffOpts + '</select>' +
                '<input name="expires_at" type="datetime-local" required class="org-input">' +
                '<button type="submit" class="org-btn org-btn-primary w-full justify-center">' + esc(tr("create")) + '</button></form>'
                : "";

            var trForm = acts.can_transfer
                ? '<form id="org-transfer-form" class="space-y-2 p-3 rounded-xl border border-slate-200 dark:border-slate-700">' +
                '<div class="text-xs font-extrabold">' + esc(tr("transfer_resp")) + '</div>' +
                '<select name="to_user_id" required class="org-select">' + staffOpts + '</select>' +
                '<label class="flex items-center gap-2 text-xs"><input type="checkbox" name="transfer_direct_reports" checked> ' + esc(tr("transfer_reports")) + '</label>' +
                '<label class="flex items-center gap-2 text-xs"><input type="checkbox" name="transfer_department_heads"> ' + esc(tr("transfer_heads")) + '</label>' +
                (acts.can_transfer_students ? '<label class="flex items-center gap-2 text-xs"><input type="checkbox" name="transfer_students"> ' + esc(tr("transfer_students_vps")) + '</label>' : '') +
                '<button type="submit" class="org-btn org-btn-primary w-full justify-center">' + esc(tr("execute_transfer")) + '</button>' +
                '<div id="org-transfer-result" class="text-xs"></div></form>'
                : "";

            drawerBody.innerHTML = dlgForm + trForm + '<div class="space-y-1.5"><div class="text-xs font-extrabold">' + esc(tr("delegations")) + '</div>' + dlgRows + '</div>';

            drawerBody.querySelectorAll("[data-revoke-dlg]").forEach(function (btn) {
                btn.addEventListener("click", function () {
                    api("/api/admin/org/delegations/" + btn.getAttribute("data-revoke-dlg") + "/revoke", { method: "POST", body: {} })
                        .then(function () { showToast(tr("saved")); loadData(true).then(function () { openStaffDrawer(s.id); }); })
                        .catch(function (err) { showToast(err.message, true); });
                });
            });
            var df = document.getElementById("org-dlg-form");
            if (df) df.addEventListener("submit", function (ev) {
                ev.preventDefault();
                var fd = new FormData(df);
                var rawExp = fd.get("expires_at");
                api("/api/admin/org/delegations", {
                    method: "POST",
                    body: { delegator_user_id: s.id, delegate_user_id: fd.get("delegate_user_id"), title: fd.get("title"), expires_at: new Date(rawExp).toISOString() },
                }).then(function () {
                    showToast(tr("saved"));
                    loadData(true).then(function () { openStaffDrawer(s.id); });
                }).catch(function (err) { showToast(err.message, true); });
            });
            var tf = document.getElementById("org-transfer-form");
            if (tf) tf.addEventListener("submit", function (ev) {
                ev.preventDefault();
                var fd = new FormData(tf);
                api("/api/admin/org/transfer", {
                    method: "POST",
                    body: {
                        from_user_id: s.id,
                        to_user_id: fd.get("to_user_id"),
                        transfer_direct_reports: Boolean(fd.get("transfer_direct_reports")),
                        transfer_department_heads: Boolean(fd.get("transfer_department_heads")),
                        transfer_students: Boolean(fd.get("transfer_students")),
                    },
                }).then(function (res) {
                    var box = document.getElementById("org-transfer-result");
                    if (res.student_transfer && res.student_transfer.vps_approval_required) {
                        tf.querySelector("button[type=submit]").disabled = true;
                        loadData(true);
                        box.innerHTML = '<div class="p-2.5 rounded-lg bg-amber-50 border border-amber-200 text-amber-900 mt-2">🔐 <strong>' + esc(tr("vps_required")) + '</strong><div class="font-mono mt-1" dir="ltr">' + esc(res.student_transfer.ssh_command) + '</div></div>';
                    } else {
                        showToast(tr("saved"));
                        loadData(true).then(function () { openStaffDrawer(s.id); });
                    }
                }).catch(function (err) { showToast(err.message, true); });
            });
        } else if (activeDrawerTab === "history") {
            drawerBody.innerHTML = (d.history || []).map(function (h) {
                return '<div class="p-2.5 rounded-lg border border-slate-200 dark:border-slate-700 text-xs">' +
                    '<div class="font-bold">' + esc(h.summary || h.action) + '</div>' +
                    '<div class="text-[10px] text-slate-500 mt-0.5">' + esc(h.actor_name) + ' · ' + esc((h.created_at || "").slice(0, 16).replace("T", " ")) + '</div></div>';
            }).join("") || '<div class="text-xs text-slate-400">' + esc(tr("no_history")) + '</div>';
        }
    }

    // ---------- Modals: Department, Settings, Intelligence, Bulk Reassign ----------
    var modalBackdrop = document.getElementById("org-modal-backdrop");
    function openModal() { modalBackdrop.classList.remove("hidden"); }
    function closeModal() { modalBackdrop.classList.add("hidden"); }

    function openDepartmentModal(existing) {
        var title = document.getElementById("org-modal-title");
        var body = document.getElementById("org-modal-body");
        title.textContent = existing ? tr("edit_dept") : tr("new_dept");
        var deptOpts = '<option value="">—</option>' + (state.data.departments || []).filter(function (d) { return !existing || d.id !== existing.id; }).map(function (d) {
            return '<option value="' + esc(d.id) + '"' + (existing && existing.parent_department_id === d.id ? " selected" : "") + '>' + esc(deptName(d)) + '</option>';
        }).join("");
        var staffOpts = '<option value="">—</option>' + (state.data.staff || []).map(function (s) {
            return '<option value="' + esc(s.id) + '"' + (existing && existing.head_user_id === s.id ? " selected" : "") + '>' + esc(s.full_name) + '</option>';
        }).join("");
        body.innerHTML =
            '<form id="org-dept-form" class="space-y-3">' +
            '<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">' +
            '<div><label class="org-field-label">' + esc(tr("name_fa")) + '</label><input name="name" required class="org-input" value="' + esc(existing ? existing.name : "") + '"></div>' +
            '<div><label class="org-field-label">' + esc(tr("name_en")) + '</label><input name="name_en" class="org-input" value="' + esc(existing ? existing.name_en : "") + '"></div></div>' +
            '<div class="grid grid-cols-1 sm:grid-cols-3 gap-2">' +
            '<div><label class="org-field-label">' + esc(tr("icon")) + '</label><input name="icon" class="org-input" value="' + esc(existing ? existing.icon : "🏢") + '"></div>' +
            '<div><label class="org-field-label">' + esc(tr("color")) + '</label><input name="color" type="color" class="org-input h-9" value="' + esc(existing ? existing.color : "#6366f1") + '"></div>' +
            '<div><label class="org-field-label">' + esc(tr("code")) + '</label><input name="code" class="org-input" value="' + esc(existing ? existing.code : "") + '"></div></div>' +
            '<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">' +
            '<div><label class="org-field-label">' + esc(tr("parent_dept")) + '</label><select name="parent_department_id" class="org-select">' + deptOpts + '</select></div>' +
            '<div><label class="org-field-label">' + esc(tr("dept_head")) + '</label><select name="head_user_id" class="org-select">' + staffOpts + '</select></div></div>' +
            '<div class="flex items-center justify-between pt-2">' +
            (existing ? '<button type="button" id="org-archive-dept-btn" class="org-btn org-btn-danger">' + esc(tr("archive")) + '</button>' : '<span></span>') +
            '<div class="flex gap-2"><button type="button" class="org-btn" data-close-modal>' + esc(tr("cancel")) + '</button><button type="submit" class="org-btn org-btn-primary">' + esc(tr("save")) + '</button></div></div></form>';
        openModal();

        document.getElementById("org-dept-form").addEventListener("submit", function (ev) {
            ev.preventDefault();
            var fd = new FormData(ev.target);
            var payload = {
                name: fd.get("name"),
                name_en: fd.get("name_en"),
                icon: fd.get("icon"),
                color: fd.get("color"),
                code: fd.get("code"),
                parent_department_id: fd.get("parent_department_id") || null,
                head_user_id: fd.get("head_user_id") || null,
                expected_structure_version: state.data.structure_version,
            };
            if (existing) payload.expected_version = existing.version;
            api(existing ? "/api/admin/org/departments/" + existing.id : "/api/admin/org/departments", {
                method: existing ? "PATCH" : "POST",
                body: payload,
            }).then(function () { closeModal(); showToast(tr("saved")); loadData(true); })
                .catch(function (err) { showToast(err.message, true); });
        });
        var ab = document.getElementById("org-archive-dept-btn");
        if (ab) ab.addEventListener("click", function () {
            api("/api/admin/org/departments/" + existing.id + "/archive", { method: "POST", body: {} })
                .then(function () { closeModal(); showToast(tr("saved")); loadData(true); })
                .catch(function (err) { showToast(err.message, true); });
        });
    }

    function openIntelligenceModal() {
        var intel = state.data.intelligence;
        document.getElementById("org-modal-title").textContent = tr("intelligence");
        var body = document.getElementById("org-modal-body");
        var ov = (intel.overloaded_staff || []).map(function (x) {
            return '<div class="flex justify-between p-2 rounded-lg bg-rose-50 text-rose-900 text-xs"><span>🔥 ' + esc(x.full_name) + '</span><span>' + x.load_pct + '%</span></div>';
        }).join("") || '<div class="text-xs text-slate-400">—</div>';
        var vac = (intel.vacant_positions || []).map(function (x) {
            return '<div class="flex justify-between p-2 rounded-lg bg-amber-50 text-amber-900 text-xs"><span>🪑 ' + esc(FA ? x.title : x.title_en) + '</span><span>' + x.filled_count + '/' + x.target_headcount + '</span></div>';
        }).join("") || '<div class="text-xs text-slate-400">—</div>';
        var inc = (intel.inconsistencies || []).map(function (x) {
            return '<div class="p-2 rounded-lg bg-slate-50 dark:bg-slate-800 border border-slate-200 dark:border-slate-700 text-xs"><strong>' + esc(x.label) + '</strong> — ' + esc(x.detail) + '</div>';
        }).join("") || '<div class="text-xs text-slate-400">—</div>';
        var unHtml = intel.unassigned_students_redacted
            ? '<div class="text-xs text-slate-400">🔒 ' + esc(tr("students_redacted")) + '</div>'
            : ((intel.unassigned_students || []).slice(0, 20).map(function (st) {
                return '<span class="org-chip">🎓 ' + esc(st.full_name) + '</span>';
            }).join("") || '<div class="text-xs text-slate-400">—</div>');
        body.innerHTML =
            '<div class="space-y-4 text-xs">' +
            '<div><div class="font-extrabold mb-1">' + esc(tr("overloaded")) + ' (' + intel.overloaded_staff.length + ')</div><div class="space-y-1">' + ov + '</div></div>' +
            '<div><div class="font-extrabold mb-1">' + esc(tr("vacant")) + ' (' + intel.vacant_positions.length + ')</div><div class="space-y-1">' + vac + '</div></div>' +
            '<div><div class="font-extrabold mb-1">' + esc(tr("unassigned")) + ' (' + state.data.summary.unassigned_student_count + ')</div><div class="flex flex-wrap gap-1">' + unHtml + '</div></div>' +
            '<div><div class="font-extrabold mb-1">' + esc(tr("inconsistencies")) + ' (' + intel.inconsistencies.length + ')</div><div class="space-y-1">' + inc + '</div></div>' +
            '<div class="flex justify-end"><button type="button" class="org-btn" data-close-modal>' + esc(tr("close")) + '</button></div></div>';
        openModal();
    }

    function openSettingsModal() {
        var s = state.data.settings;
        document.getElementById("org-modal-title").textContent = tr("settings");
        var body = document.getElementById("org-modal-body");
        body.innerHTML =
            '<form id="org-settings-form" class="space-y-3">' +
            '<div class="grid grid-cols-2 gap-2">' +
            '<div><label class="org-field-label">' + esc(tr("adv_warn")) + '</label><input name="advisor_student_warn_threshold" type="number" min="1" class="org-input" value="' + s.advisor_student_warn_threshold + '"></div>' +
            '<div><label class="org-field-label">' + esc(tr("adv_over")) + '</label><input name="advisor_student_overload_threshold" type="number" min="1" class="org-input" value="' + s.advisor_student_overload_threshold + '"></div>' +
            '<div><label class="org-field-label">' + esc(tr("qa_warn")) + '</label><input name="teacher_open_qa_warn_threshold" type="number" min="1" class="org-input" value="' + s.teacher_open_qa_warn_threshold + '"></div>' +
            '<div><label class="org-field-label">' + esc(tr("qa_over")) + '</label><input name="teacher_open_qa_overload_threshold" type="number" min="1" class="org-input" value="' + s.teacher_open_qa_overload_threshold + '"></div>' +
            '<div><label class="org-field-label">' + esc(tr("max_reports")) + '</label><input name="max_direct_reports_warn" type="number" min="1" class="org-input" value="' + s.max_direct_reports_warn + '"></div>' +
            '<div><label class="org-field-label">' + esc(tr("default_layout")) + '</label><select name="default_layout" class="org-select">' +
            ["canvas", "tree", "list"].map(function (l) { return '<option value="' + l + '"' + (s.default_layout === l ? " selected" : "") + '>' + l + '</option>'; }).join("") +
            '</select></div></div>' +
            '<label class="flex items-center gap-2 text-xs"><input type="checkbox" name="show_student_counts_on_cards"' + (s.show_student_counts_on_cards ? " checked" : "") + '> ' + esc(tr("show_student_counts")) + '</label>' +
            '<label class="flex items-center gap-2 text-xs"><input type="checkbox" name="show_workload_bars_on_cards"' + (s.show_workload_bars_on_cards ? " checked" : "") + '> ' + esc(tr("show_workload_bars")) + '</label>' +
            '<label class="flex items-center gap-2 text-xs"><input type="checkbox" name="compact_cards"' + (s.compact_cards ? " checked" : "") + '> ' + esc(tr("compact_cards")) + '</label>' +
            '<div class="flex justify-end gap-2 pt-2"><button type="button" class="org-btn" data-close-modal>' + esc(tr("cancel")) + '</button><button type="submit" class="org-btn org-btn-primary">' + esc(tr("save")) + '</button></div></form>';
        openModal();
        document.getElementById("org-settings-form").addEventListener("submit", function (ev) {
            ev.preventDefault();
            var fd = new FormData(ev.target);
            api("/api/admin/org/settings", {
                method: "PATCH",
                body: {
                    advisor_student_warn_threshold: Number(fd.get("advisor_student_warn_threshold")),
                    advisor_student_overload_threshold: Number(fd.get("advisor_student_overload_threshold")),
                    teacher_open_qa_warn_threshold: Number(fd.get("teacher_open_qa_warn_threshold")),
                    teacher_open_qa_overload_threshold: Number(fd.get("teacher_open_qa_overload_threshold")),
                    max_direct_reports_warn: Number(fd.get("max_direct_reports_warn")),
                    expected_structure_version: s.structure_version,
                    default_layout: fd.get("default_layout"),
                    show_student_counts_on_cards: Boolean(fd.get("show_student_counts_on_cards")),
                    show_workload_bars_on_cards: Boolean(fd.get("show_workload_bars_on_cards")),
                    compact_cards: Boolean(fd.get("compact_cards")),
                },
            }).then(function () { closeModal(); showToast(tr("saved")); loadData(true); })
                .catch(function (err) { showToast(err.message, true); });
        });
    }

    function seedStarter() {
        api("/api/admin/org/starter-structure", { method: "POST", body: {} })
            .then(function () { showToast(tr("saved")); loadData(false); })
            .catch(function (err) { showToast(err.message, true); });
    }

    // ---------- Local 2x PNG Export & Printable PDF ----------
    function exportPng() {
        if (!state.layoutNodes.length) return;
        var b = state.bounds;
        var pad = 64;
        var w = Math.max(800, b.maxX - b.minX + pad * 2);
        var h = Math.max(500, b.maxY - b.minY + pad * 2 + 56);
        var c = document.createElement("canvas");
        var dpr = Math.min(2, 8192 / Math.max(w, h), Math.sqrt(16000000 / (w * h)));
        if (dpr < 0.1) {
            showToast(FA ? "چیدمان برای تصویر بسیار بزرگ است." : "The layout is too large to export as an image.", true);
            return;
        }
        c.width = w * dpr;
        c.height = h * dpr;
        var ctx = c.getContext("2d");
        ctx.scale(dpr, dpr);
        ctx.textAlign = "left";
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, w, h);
        ctx.fillStyle = "#0f172a";
        ctx.font = "bold 18px sans-serif";
        ctx.fillText("Valhalla-Tutor — " + tr("title") + " (" + state.mode + ")", 24, 34);
        var ox = pad - b.minX;
        var oy = pad + 44 - b.minY;

        ctx.strokeStyle = "#94a3b8";
        ctx.lineWidth = 2;
        state.layoutEdges.forEach(function (e) {
            ctx.beginPath();
            ctx.moveTo(e.fromX + ox, e.fromY + oy);
            var midY = (e.fromY + e.toY) / 2;
            ctx.bezierCurveTo(e.fromX + ox, midY + oy, e.toX + ox, midY + oy, e.toX + ox, e.toY + oy);
            ctx.stroke();
        });
        var svgTransform = new DOMMatrix(getComputedStyle(edgesSvg).transform);
        edgesSvg.querySelectorAll(".org-rel-edge").forEach(function (edge) {
            ctx.save();
            ctx.translate(ox + svgTransform.e, oy + svgTransform.f);
            ctx.strokeStyle = edge.getAttribute("stroke");
            var dash = getComputedStyle(edge).strokeDasharray;
            if (dash && dash !== "none") ctx.setLineDash(dash.split(",").map(parseFloat));
            ctx.stroke(new Path2D(edge.getAttribute("d")));
            ctx.restore();
        });
        state.layoutNodes.forEach(function (n) {
            var x = n.x + ox, y = n.y + oy;
            ctx.fillStyle = "#f8fafc";
            ctx.strokeStyle = (n.staff && n.staff.is_owner) ? "#f59e0b" : "#cbd5e1";
            ctx.lineWidth = 1.5;
            ctx.fillRect(x, y, n.w, n.h);
            ctx.strokeRect(x, y, n.w, n.h);
            ctx.fillStyle = "#0f172a";
            ctx.font = "bold 14px sans-serif";
            var label = n.staff ? n.staff.full_name : (n.dept ? deptName(n.dept) : "");
            ctx.fillText(label, x + 14, y + 32);
            if (n.staff) {
                ctx.fillStyle = "#64748b";
                ctx.font = "11px sans-serif";
                ctx.fillText(jobTitle(n.staff) || "@" + n.staff.username, x + 14, y + 52);
                ctx.fillText(tr("students") + ": " + n.staff.student_count + " | " + tr("workload") + ": " + n.staff.workload.load_pct + "%", x + 14, y + 74);
            }
        });
        ctx.font = "bold 12px sans-serif";
        ctx.textAlign = "center";
        nodesLayer.querySelectorAll(".org-rel-badge").forEach(function (el) {
            var x = parseFloat(el.style.left) + ox;
            var y = parseFloat(el.style.top) + oy;
            ctx.fillStyle = "#fff";
            ctx.fillRect(x - el.offsetWidth / 2, y - 10, el.offsetWidth, 20);
            ctx.fillStyle = "#312e81";
            ctx.fillText(el.textContent, x, y + 4, el.offsetWidth);
        });
        var a = document.createElement("a");
        a.download = "valhalla-org-chart.png";
        a.href = c.toDataURL("image/png");
        a.click();
    }

    function renderPrintReport() {
        var box = document.getElementById("org-print-report");
        if (!box || !state.data) return;
        box.innerHTML =
            '<h1 style="font-size:20px;font-weight:800;margin-bottom:8px;">' + esc(tr("title")) + '</h1>' +
            '<p style="font-size:12px;color:#475569;margin-bottom:14px;">' + esc(tr("security_note")) + '</p>' +
            (state.data.staff || []).map(function (s) {
                return '<div class="org-print-card"><strong>' + esc(s.full_name) + '</strong> — ' + esc(jobTitle(s) || "@" + s.username) +
                    ' | ' + esc(tr("students")) + ': ' + s.student_count + ' | ' + esc(tr("workload")) + ': ' + s.workload.load_pct + '%</div>';
            }).join("");
    }

    // ---------- Wire Events ----------
    document.querySelectorAll("[data-org-mode]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            var changedLayout = state.layout !== "canvas" || state.mode === "departments";
            state.mode = btn.getAttribute("data-org-mode");
            state.layout = "canvas";
            renderToolbarState();
            renderSubjectFilter();
            render();
            if (changedLayout || state.mode === "departments") fitToScreen();
        });
    });
    document.querySelectorAll("[data-org-layout]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            state.layout = btn.getAttribute("data-org-layout");
            renderSubjectFilter();
            renderToolbarState();
            render();
            if (state.layout === "canvas") setTimeout(fitToScreen, 40);
        });
    });
    document.querySelectorAll("[data-drawer-tab]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            activeDrawerTab = btn.getAttribute("data-drawer-tab");
            renderDrawerTab();
        });
    });
    document.getElementById("org-subject-filter").addEventListener("change", function (ev) {
        state.subjectFilter = ev.target.value;
        render();
    });
    document.getElementById("org-zoom-in").addEventListener("click", function () { zoomAt(1.18, stageEl.clientWidth / 2, stageEl.clientHeight / 2, false); });
    document.getElementById("org-zoom-out").addEventListener("click", function () { zoomAt(1 / 1.18, stageEl.clientWidth / 2, stageEl.clientHeight / 2, false); });
    document.getElementById("org-fit-btn").addEventListener("click", fitToScreen);
    document.getElementById("org-minimap-btn").addEventListener("click", function () {
        state.showMinimap = !state.showMinimap;
        minimapWrap.classList.toggle("hidden", !state.showMinimap);
        renderMinimap();
    });
    document.getElementById("org-fullscreen-btn").addEventListener("click", function () {
        studioEl.classList.toggle("is-fullscreen");
        setTimeout(fitToScreen, 80);
    });
    document.getElementById("org-btn-intel").addEventListener("click", openIntelligenceModal);
    document.getElementById("org-btn-dept").addEventListener("click", function () { openDepartmentModal(null); });
    document.getElementById("org-btn-settings").addEventListener("click", openSettingsModal);
    document.getElementById("org-btn-export-png").addEventListener("click", exportPng);
    document.getElementById("org-btn-export-pdf").addEventListener("click", function () { window.print(); });
    document.getElementById("org-drawer-close").addEventListener("click", closeDrawer);
    drawerBackdrop.addEventListener("click", function (ev) { if (ev.target === drawerBackdrop) closeDrawer(); });
    modalBackdrop.addEventListener("click", function (ev) {
        if (ev.target === modalBackdrop || ev.target.closest("[data-close-modal]")) closeModal();
    });

    searchInput.addEventListener("input", function () {
        var q = searchInput.value.trim().toLowerCase();
        if (!q || !state.data) { searchDropdown.classList.add("hidden"); return; }
        var hits = (state.data.staff || []).filter(function (s) {
            return (s.full_name || "").toLowerCase().indexOf(q) !== -1
                || (s.username || "").toLowerCase().indexOf(q) !== -1
                || (s.job_title || "").toLowerCase().indexOf(q) !== -1;
        }).slice(0, 10);
        if (!hits.length) { searchDropdown.classList.add("hidden"); return; }
        searchDropdown.innerHTML = hits.map(function (s) {
            return '<button type="button" class="org-search-item" data-focus-id="' + esc(s.id) + '"><span class="font-bold">' + esc(s.full_name) + '</span><span class="text-[10px] text-slate-500">' + esc(jobTitle(s) || "@" + s.username) + '</span></button>';
        }).join("");
        searchDropdown.classList.remove("hidden");
        searchDropdown.querySelectorAll("[data-focus-id]").forEach(function (b) {
            b.addEventListener("click", function () {
                searchDropdown.classList.add("hidden");
                searchInput.value = "";
                focusStaffNode(b.getAttribute("data-focus-id"));
            });
        });
    });

    document.addEventListener("keydown", function (ev) {
        if (ev.key === "Escape") {
            if (cardDrag) { finishCardDrag(false); return; }
            var menu = document.getElementById("org-rel-ctx-menu");
            if (!menu.classList.contains("hidden")) menu.classList.add("hidden");
            else if (!modalBackdrop.classList.contains("hidden")) closeModal();
            else if (!drawerBackdrop.classList.contains("hidden")) closeDrawer();
            else if (!searchDropdown.classList.contains("hidden")) searchDropdown.classList.add("hidden");
            else if (studioEl.classList.contains("is-fullscreen")) {
                studioEl.classList.remove("is-fullscreen");
                fitToScreen();
            }
        }
    });

    loadData(false);
})();
