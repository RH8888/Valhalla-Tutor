/**
 * Relationship-Driven Advisor Teams, n8n-Style Connection Editor, Team Settings & Access Inspector.
 * Extends the existing Organization Chart Studio cleanly with zero external dependencies.
 */
(function () {
    "use strict";

    var cfgEl = document.getElementById("org-chart-config");
    if (!cfgEl) return;
    var CFG = JSON.parse(cfgEl.textContent || "{}");
    var FA = CFG.locale === "fa";

    var relState = {
        data: null,
        highlightEdges: {},
        highlightNodes: {},
        wiringSourceId: null,
    };

    function csrf() {
        var m = document.querySelector('meta[name="csrf-token"]');
        return (m && m.content) || CFG.csrf_token || "";
    }

    function api(url, opts) {
        opts = opts || {};
        var headers = Object.assign({ "Accept": "application/json" }, opts.headers || {});
        if (opts.body && typeof opts.body === "object") {
            headers["Content-Type"] = "application/json";
            opts.body = JSON.stringify(opts.body);
        }
        var tok = csrf();
        if (tok && opts.method && opts.method !== "GET") headers["X-CSRF-Token"] = tok;
        return fetch(url, Object.assign({ headers: headers, credentials: "same-origin" }, opts)).then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (data) {
                if (!r.ok) {
                    var err = new Error(data.detail || ("HTTP " + r.status));
                    err.status = r.status;
                    throw err;
                }
                return data;
            });
        });
    }

    function esc(s) {
        var d = document.createElement("div");
        d.textContent = s == null ? "" : String(s);
        return d.innerHTML;
    }

    function toast(msg, isErr) {
        var el = document.getElementById("org-toast");
        if (!el) return;
        el.textContent = msg;
        el.classList.toggle("is-error", Boolean(isErr));
        el.classList.add("is-visible");
        clearTimeout(el._timer);
        el._timer = setTimeout(function () { el.classList.remove("is-visible"); }, 3600);
    }

    var modalBackdrop = document.getElementById("org-modal-backdrop");
    var modalTitle = document.getElementById("org-modal-title");
    var modalBody = document.getElementById("org-modal-body");
    var ctxMenu = document.getElementById("org-rel-ctx-menu");
    var nodesLayer = document.getElementById("org-nodes-layer");
    var edgesSvg = document.getElementById("org-edges-svg");
    var stageEl = document.getElementById("org-stage");

    function openModal(title, html) {
        if (!modalBackdrop) return;
        modalTitle.textContent = title;
        modalBody.innerHTML = html;
        modalBackdrop.classList.remove("hidden");
    }

    function closeModal() {
        if (modalBackdrop) modalBackdrop.classList.add("hidden");
    }

    function fetchChartData() {
        return api("/api/admin/org/chart?include_archived=false").then(function (d) {
            relState.data = d;
            var canRel = Boolean(d.viewer && d.viewer.can_manage_relationships);
            var canPos = Boolean(d.viewer && (d.viewer.can_manage_relationships || d.viewer.can_manage));
            var cBtn = document.getElementById("org-btn-connect");
            var rBtn = document.getElementById("org-btn-reset-pos");
            if (cBtn) cBtn.classList.toggle("hidden", !canRel);
            if (rBtn) rBtn.classList.toggle("hidden", !canPos);
            injectTeamOverlayAndEdges();
            return d;
        }).catch(function () { return null; });
    }

    function clearHighlights() {
        relState.highlightEdges = {};
        relState.highlightNodes = {};
        nodesLayer.querySelectorAll(".org-node").forEach(function (n) {
            n.classList.remove("is-highlighted", "is-rel-dimmed");
        });
        nodesLayer.querySelectorAll(".org-rel-badge").forEach(function (b) { b.style.opacity = ""; });
        edgesSvg.querySelectorAll(".org-rel-edge").forEach(function (e) { e.classList.remove("is-highlighted"); });
    }

    function applyHighlights(nodeIds, edgeIds) {
        clearHighlights();
        var nSet = {};
        var eSet = {};
        (nodeIds || []).forEach(function (id) { nSet[id] = true; });
        (edgeIds || []).forEach(function (id) { eSet[id] = true; });
        relState.highlightNodes = nSet;
        relState.highlightEdges = eSet;
        nodesLayer.querySelectorAll(".org-node").forEach(function (n) {
            var sid = n.getAttribute("data-staff-id");
            if (!sid) return;
            n.classList.toggle("is-highlighted", Boolean(nSet[sid]));
            n.classList.toggle("is-rel-dimmed", Object.keys(nSet).length > 0 && !nSet[sid]);
        });
        edgesSvg.querySelectorAll(".org-rel-edge").forEach(function (e) {
            var rid = e.getAttribute("data-rel-id");
            if (rid && eSet[rid]) e.classList.add("is-highlighted");
        });
    }

    function injectTeamOverlayAndEdges() {
        if (!relState.data || !nodesLayer || !edgesSvg) return;
        // Remove previous overlays
        nodesLayer.querySelectorAll(".org-rel-badge, .org-team-frame, .org-port").forEach(function (el) { el.remove(); });
        edgesSvg.querySelectorAll(".org-rel-edge, .org-live-wire").forEach(function (el) { el.remove(); });

        var d = relState.data;
        var canRel = Boolean(d.viewer && d.viewer.can_manage_relationships);
        var rels = (d.relationships || []).filter(function (r) { return r.relationship_type !== "advisor_student"; });
        var tplByType = {};
        (d.templates || []).forEach(function (t) { tplByType[t.relationship_type] = t; });

        var nodeRects = {};
        nodesLayer.querySelectorAll(".org-node[data-staff-id]").forEach(function (el) {
            var sid = el.getAttribute("data-staff-id");
            var x = parseFloat(el.style.left) || 0;
            var y = parseFloat(el.style.top) || 0;
            nodeRects[sid] = { x: x, y: y, w: el.offsetWidth || 256, h: el.offsetHeight || 140, el: el };

            // Add n8n-style connection ports when Owner can wire relationships
            if (canRel) {
                var pOut = document.createElement("span");
                pOut.className = "org-port org-port-out";
                pOut.title = FA ? "بکشید برای ایجاد ارتباط" : "Drag to create operational relationship";
                pOut.addEventListener("pointerdown", function (ev) {
                    ev.stopPropagation();
                    ev.preventDefault();
                    startWireDrag(sid, ev);
                });
                el.appendChild(pOut);

                var pIn = document.createElement("span");
                pIn.className = "org-port org-port-in";
                pIn.setAttribute("data-port-target", sid);
                el.appendChild(pIn);
            }
        });

        // Parse SVG offset
        var svgTf = (edgesSvg.style.transform || "").match(/translate\(([-\d.]+)px,\s*([-\d.]+)px\)/);
        var ox = svgTf ? parseFloat(svgTf[1]) : 0;
        var oy = svgTf ? parseFloat(svgTf[2]) : 0;

        // Draw subtle team frames for advisors who have teams
        (d.teams || []).forEach(function (tm) {
            var advRect = nodeRects[tm.advisor_user_id];
            if (!advRect) return;
            var minX = advRect.x, minY = advRect.y, maxX = advRect.x + advRect.w, maxY = advRect.y + advRect.h;
            rels.forEach(function (r) {
                if (r.source_user_id === tm.advisor_user_id && nodeRects[r.target_user_id]) {
                    var tr = nodeRects[r.target_user_id];
                    minX = Math.min(minX, tr.x); minY = Math.min(minY, tr.y);
                    maxX = Math.max(maxX, tr.x + tr.w); maxY = Math.max(maxY, tr.y + tr.h);
                }
            });
            var frame = document.createElement("div");
            frame.className = "org-team-frame";
            frame.style.left = (minX - 18) + "px";
            frame.style.top = (minY - 22) + "px";
            frame.style.width = (maxX - minX + 36) + "px";
            frame.style.height = (maxY - minY + 42) + "px";
            frame.style.borderColor = tm.color || "#6366f1";
            var lbl = document.createElement("button");
            lbl.type = "button";
            lbl.className = "org-team-label";
            lbl.innerHTML = esc(FA ? tm.name : tm.name_en) + " · 🎓 " + tm.student_count + (canRel ? " ⚙" : "");
            lbl.addEventListener("click", function (ev) {
                ev.stopPropagation();
                if (canRel) openTeamSettingsModal(tm);
            });
            frame.appendChild(lbl);
            nodesLayer.insertBefore(frame, nodesLayer.firstChild);
        });

        // Draw operational relationship edges + clickable midpoint labels
        rels.forEach(function (r, idx) {
            var a = nodeRects[r.source_user_id];
            var b = nodeRects[r.target_user_id];
            if (!a || !b) return;
            var tpl = tplByType[r.relationship_type] || {};
            var stroke = r.status === "pending_vps" ? "#f59e0b" : (r.status === "suspended" ? "#94a3b8" : (tpl.color || "#6366f1"));
            var x1 = a.x + a.w - ox;
            var y1 = a.y + a.h * 0.5 - oy;
            var x2 = b.x - ox;
            var y2 = b.y + b.h * 0.5 - oy;
            var cx = (x1 + x2) / 2;
            var bend = (idx % 2 === 0 ? -24 : 24);
            var cy = (y1 + y2) / 2 + bend;

            var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
            path.setAttribute("d", "M" + x1 + " " + y1 + " Q" + cx + " " + cy + " " + x2 + " " + y2);
            path.setAttribute("stroke", stroke);
            path.setAttribute("class", "org-rel-edge" + (r.status === "pending_vps" ? " is-pending" : "") + (r.status === "suspended" ? " is-suspended" : "") + (relState.highlightEdges[r.id] ? " is-highlighted" : ""));
            path.setAttribute("data-rel-id", r.id);
            path.addEventListener("click", function (ev) {
                ev.stopPropagation();
                openRelationshipEditor(r);
            });
            edgesSvg.appendChild(path);

            var badge = document.createElement("button");
            badge.type = "button";
            badge.className = "org-rel-badge" + (r.status === "pending_vps" ? " is-pending" : "") + (r.status === "suspended" ? " is-suspended" : "");
            badge.style.left = (0.25 * x1 + 0.5 * cx + 0.25 * x2 + ox) + "px";
            badge.style.top = (0.25 * y1 + 0.5 * cy + 0.25 * y2 + oy) + "px";
            badge.style.borderColor = stroke;
            var statusTag = r.status === "pending_vps" ? " ⏳" : (r.status === "suspended" ? " ⏸" : "");
            badge.textContent = (r.label || (FA ? (tpl.name || r.relationship_type) : (tpl.name_en || r.relationship_type))) + statusTag;
            badge.addEventListener("click", function (ev) {
                ev.stopPropagation();
                openRelationshipEditor(r);
            });
            nodesLayer.appendChild(badge);
        });
    }

    // ---------- Drag-to-Connect Live Wire ----------
    function startWireDrag(sourceId, startEvent) {
        relState.wiringSourceId = sourceId;
        var svgTf = (edgesSvg.style.transform || "").match(/translate\(([-\d.]+)px,\s*([-\d.]+)px\)/);
        var ox = svgTf ? parseFloat(svgTf[1]) : 0;
        var oy = svgTf ? parseFloat(svgTf[2]) : 0;
        var wire = document.createElementNS("http://www.w3.org/2000/svg", "path");
        wire.setAttribute("class", "org-live-wire");
        edgesSvg.appendChild(wire);

        function toWorld(ev) {
            var wEl = document.getElementById("org-world");
            var rect = stageEl.getBoundingClientRect();
            var m = (wEl.style.transform || "").match(/translate\(([-\d.]+)px,\s*([-\d.]+)px\)\s*scale\(([-\d.]+)\)/);
            var px = m ? parseFloat(m[1]) : 0;
            var py = m ? parseFloat(m[2]) : 0;
            var sc = m ? parseFloat(m[3]) : 1;
            return { x: (ev.clientX - rect.left - px) / sc - ox, y: (ev.clientY - rect.top - py) / sc - oy };
        }
        var p0 = toWorld(startEvent);

        function onMove(ev) {
            var p1 = toWorld(ev);
            var mx = (p0.x + p1.x) / 2;
            wire.setAttribute("d", "M" + p0.x + " " + p0.y + " C" + mx + " " + p0.y + ", " + mx + " " + p1.y + ", " + p1.x + " " + p1.y);
        }
        function onUp(ev) {
            document.removeEventListener("pointermove", onMove);
            document.removeEventListener("pointerup", onUp);
            wire.remove();
            var hit = document.elementFromPoint(ev.clientX, ev.clientY);
            var nodeEl = hit && hit.closest ? hit.closest(".org-node[data-staff-id]") : null;
            var targetId = nodeEl ? nodeEl.getAttribute("data-staff-id") : null;
            relState.wiringSourceId = null;
            if (targetId && targetId !== sourceId) {
                showContextMenu(ev.clientX, ev.clientY, sourceId, targetId);
            }
        }
        document.addEventListener("pointermove", onMove);
        document.addEventListener("pointerup", onUp);
    }

    function showContextMenu(cx, cy, sourceId, targetId) {
        var tpls = ((relState.data && relState.data.templates) || []).filter(function (t) {
            return t.relationship_type !== "advisor_student";
        });
        ctxMenu.innerHTML =
            '<div class="px-2 py-1 text-[10px] font-bold text-slate-400">' + esc(FA ? "نوع ارتباط عملیاتی:" : "Relationship type:") + '</div>' +
            tpls.map(function (t) {
                return '<button type="button" class="org-rel-ctx-btn" data-tpl-slug="' + esc(t.slug) + '">' +
                    '<span>' + esc(FA ? t.name : t.name_en) + '</span>' +
                    '<span class="inline-block w-2.5 h-2.5 rounded-full" style="background:' + esc(t.color) + '"></span></button>';
            }).join("") +
            '<button type="button" class="org-rel-ctx-btn" data-tpl-slug="__custom__">' + esc(FA ? "ارتباط سفارشی…" : "Custom relationship…") + '</button>';
        ctxMenu.style.left = Math.min(window.innerWidth - 240, cx) + "px";
        ctxMenu.style.top = Math.min(window.innerHeight - 260, cy) + "px";
        ctxMenu.classList.remove("hidden");
        ctxMenu.querySelectorAll("[data-tpl-slug]").forEach(function (btn) {
            btn.addEventListener("click", function () {
                ctxMenu.classList.add("hidden");
                var slug = btn.getAttribute("data-tpl-slug");
                var tpl = tpls.find(function (x) { return x.slug === slug; }) || null;
                openRelationshipEditor(null, sourceId, targetId, tpl);
            });
        });
    }

    // ---------- Connection Editor & Impact Preview Modal ----------
    function openRelationshipEditor(existing, sourceId, targetId, template) {
        var d = relState.data || {};
        var canRel = Boolean(d.viewer && d.viewer.can_manage_relationships);
        var staffOpts = (d.staff || []).map(function (s) {
            return '<option value="' + esc(s.id) + '">' + esc(s.full_name) + '</option>';
        }).join("");
        var selSource = existing ? existing.source_user_id : (sourceId || "");
        var selTarget = existing ? existing.target_user_id : (targetId || "");
        var selType = existing ? existing.relationship_type : (template ? template.relationship_type : "advisor_assistant");
        var selLabel = existing ? existing.label : (template ? (FA ? template.name : template.name_en) : "");
        var selPerms = existing ? (existing.permission_keys || []) : (template ? (template.default_permission_keys || []) : []);
        var selScope = existing ? existing.student_scope_mode : (template ? template.default_student_scope_mode : "team_all");
        var selRO = existing ? existing.read_only : (template ? template.default_read_only : false);
        var selHist = existing ? existing.historical_access_mode : (template ? template.default_historical_access : "none");
        var selAuto = existing ? existing.auto_include_future_students : true;

        var permHtml = "";
        var cat = d.permissions_catalog || {};
        Object.keys(cat).forEach(function (dom) {
            cat[dom].forEach(function (p) {
                var chk = selPerms.indexOf(p.key) !== -1 ? " checked" : "";
                permHtml += '<label class="flex items-center gap-1.5 text-[11px]"><input type="checkbox" name="perm" value="' + esc(p.key) + '"' + chk + (canRel ? "" : " disabled") + '> <span dir="ltr">' + esc(p.key) + '</span></label>';
            });
        });

        var statusBanner = "";
        if (existing && existing.status === "pending_vps") {
            statusBanner = '<div class="p-2.5 rounded-lg bg-amber-50 border border-amber-200 text-amber-900 text-xs">⏳ ' + esc(FA ? "در انتظار تأیید VPS — هیچ دسترسی فعالی ایجاد نشده است." : "Pending VPS approval — zero operational access is active yet.") + '</div>';
        } else if (existing && existing.status === "suspended") {
            statusBanner = '<div class="p-2.5 rounded-lg bg-slate-100 border border-slate-300 text-slate-700 text-xs">⏸ ' + esc(FA ? "این ارتباط موقتاً معلق است." : "This relationship is currently suspended.") + '</div>';
        }

        var btns = "";
        if (canRel) {
            btns = '<div class="flex flex-wrap items-center justify-between gap-2 pt-2">';
            if (existing) {
                btns += '<div class="flex gap-1.5">' +
                    (existing.status === "active" ? '<button type="button" id="org-rel-suspend" class="org-btn">⏸ ' + esc(FA ? "تعلیق" : "Suspend") + '</button>' : '') +
                    (existing.status === "suspended" ? '<button type="button" id="org-rel-resume" class="org-btn">▶ ' + esc(FA ? "ازسرگیری" : "Resume") + '</button>' : '') +
                    '<button type="button" id="org-rel-delete" class="org-btn org-btn-danger">🗑 ' + esc(FA ? "حذف" : "Remove") + '</button></div>';
            } else {
                btns += '<span></span>';
            }
            btns += '<div class="flex gap-2"><button type="button" class="org-btn" data-close-modal>' + esc(FA ? "بستن" : "Close") + '</button>' +
                '<button type="submit" class="org-btn org-btn-primary">' + esc(existing ? (FA ? "ذخیره تغییرات" : "Save Changes") : (FA ? "ایجاد ارتباط" : "Create Connection")) + '</button></div></div>';
        }

        var html = '<form id="org-rel-form" class="space-y-3 text-xs">' + statusBanner +
            '<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">' +
            '<div><label class="org-field-label">' + esc(FA ? "مشاور / مبدا" : "Source Advisor") + '</label><select name="source_user_id" class="org-select"' + (existing ? " disabled" : "") + '>' + staffOpts.replace('value="' + esc(selSource) + '"', 'value="' + esc(selSource) + '" selected') + '</select></div>' +
            '<div><label class="org-field-label">' + esc(FA ? "همکار / مقصد" : "Target Staff") + '</label><select name="target_user_id" class="org-select"' + (existing ? " disabled" : "") + '>' + staffOpts.replace('value="' + esc(selTarget) + '"', 'value="' + esc(selTarget) + '" selected') + '</select></div></div>' +
            '<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">' +
            '<div><label class="org-field-label">' + esc(FA ? "نوع ارتباط" : "Type") + '</label><select name="relationship_type" class="org-select"' + (existing ? " disabled" : "") + '>' +
            ["advisor_assistant", "advisor_finance", "advisor_teacher", "senior_advisor_supervision", "custom"].map(function (rt) {
                return '<option value="' + rt + '"' + (selType === rt ? " selected" : "") + '>' + rt + '</option>';
            }).join("") + '</select></div>' +
            '<div><label class="org-field-label">' + esc(FA ? "برچسب نمایشی" : "Label") + '</label><input name="label" class="org-input" value="' + esc(selLabel) + '"></div></div>' +
            '<div class="grid grid-cols-1 sm:grid-cols-2 gap-2">' +
            '<div><label class="org-field-label">' + esc(FA ? "محدوده دانش‌آموزان تیم" : "Team Student Scope") + '</label><select name="student_scope_mode" class="org-select">' +
            ["team_all", "selected", "team_filtered"].map(function (sm) {
                return '<option value="' + sm + '"' + (selScope === sm ? " selected" : "") + '>' + sm + '</option>';
            }).join("") + '</select></div>' +
            '<div><label class="org-field-label">' + esc(FA ? "دسترسی به سوابق قدیمی" : "Historical Access") + '</label><select name="historical_access_mode" class="org-select">' +
            '<option value="none"' + (selHist === "none" ? " selected" : "") + '>none</option>' +
            '<option value="read_only"' + (selHist === "read_only" ? " selected" : "") + '>read_only</option></select></div></div>' +
            '<div class="flex flex-wrap gap-3">' +
            '<label class="flex items-center gap-1.5"><input type="checkbox" name="auto_include_future_students"' + (selAuto ? " checked" : "") + '> ' + esc(FA ? "شامل دانش‌آموزان آینده تیم" : "Auto-include future students") + '</label>' +
            '<label class="flex items-center gap-1.5"><input type="checkbox" name="read_only"' + (selRO ? " checked" : "") + '> ' + esc(FA ? "فقط‌خواندنی" : "Read-only") + '</label></div>' +
            '<div><label class="org-field-label">' + esc(FA ? "دسترسی‌های مجاز در همین ارتباط" : "Permissions Granted on This Connection") + '</label><div class="org-perm-grid">' + permHtml + '</div></div>' +
            '<div id="org-rel-vps-box"></div>' + btns + '</form>';

        openModal(existing ? (FA ? "ویرایش ارتباط عملیاتی" : "Edit Operational Connection") : (FA ? "ایجاد ارتباط عملیاتی" : "New Operational Connection"), html);

        var form = document.getElementById("org-rel-form");
        if (form && canRel) {
            form.addEventListener("submit", function (ev) {
                ev.preventDefault();
                var fd = new FormData(form);
                var perms = [];
                form.querySelectorAll('input[name="perm"]:checked').forEach(function (c) { perms.push(c.value); });
                var body = {
                    label: fd.get("label"),
                    permission_keys: perms,
                    student_scope_mode: fd.get("student_scope_mode"),
                    historical_access_mode: fd.get("historical_access_mode"),
                    auto_include_future_students: Boolean(fd.get("auto_include_future_students")),
                    read_only: Boolean(fd.get("read_only")),
                };
                if (existing) {
                    body.expected_version = existing.version;
                } else {
                    body.source_user_id = fd.get("source_user_id");
                    body.target_user_id = fd.get("target_user_id");
                    body.relationship_type = fd.get("relationship_type");
                    if (template) body.template_id = template.id;
                }
                api(existing ? "/api/admin/org/relationships/" + existing.id : "/api/admin/org/relationships", {
                    method: existing ? "PATCH" : "POST",
                    body: body,
                }).then(function (res) {
                    if (res.vps_approval_required) {
                        document.getElementById("org-rel-vps-box").innerHTML =
                            '<div class="p-2.5 rounded-lg bg-amber-50 border border-amber-200 text-amber-900">🔐 <strong>' +
                            esc(FA ? "تأیید مستقل VPS لازم است (هنوز فعال نشده):" : "Independent VPS approval required (inactive until signed):") +
                            '</strong><div class="font-mono mt-1" dir="ltr">' + esc(res.ssh_command) + '</div></div>';
                        fetchChartData();
                    } else {
                        closeModal();
                        toast(FA ? "ارتباط ذخیره شد." : "Connection saved.");
                        fetchChartData();
                    }
                }).catch(function (err) { toast(err.message, true); });
            });
            var sb = document.getElementById("org-rel-suspend");
            if (sb) sb.addEventListener("click", function () {
                api("/api/admin/org/relationships/" + existing.id + "/suspend", { method: "POST", body: {} })
                    .then(function () { closeModal(); toast(FA ? "معلق شد." : "Suspended."); fetchChartData(); })
                    .catch(function (e) { toast(e.message, true); });
            });
            var rb = document.getElementById("org-rel-resume");
            if (rb) rb.addEventListener("click", function () {
                api("/api/admin/org/relationships/" + existing.id + "/resume", { method: "POST", body: {} })
                    .then(function () { closeModal(); toast(FA ? "فعال شد." : "Resumed."); fetchChartData(); })
                    .catch(function (e) { toast(e.message, true); });
            });
            var dbBtn = document.getElementById("org-rel-delete");
            if (dbBtn) dbBtn.addEventListener("click", function () {
                api("/api/admin/org/relationships/" + existing.id, { method: "DELETE" })
                    .then(function () { closeModal(); toast(FA ? "حذف شد." : "Removed."); fetchChartData(); })
                    .catch(function (e) { toast(e.message, true); });
            });
        }
    }

    // ---------- Team Settings Modal ----------
    function openTeamSettingsModal(team) {
        var html = '<form id="org-team-form" class="space-y-3 text-xs">' +
            '<div class="grid grid-cols-2 gap-2">' +
            '<div><label class="org-field-label">' + esc(FA ? "نام تیم (فارسی)" : "Team Name (FA)") + '</label><input name="name" class="org-input" value="' + esc(team.name) + '"></div>' +
            '<div><label class="org-field-label">' + esc(FA ? "نام تیم (انگلیسی)" : "Team Name (EN)") + '</label><input name="name_en" class="org-input" value="' + esc(team.name_en) + '"></div></div>' +
            '<div class="grid grid-cols-2 gap-2">' +
            '<div><label class="org-field-label">' + esc(FA ? "آستانه هشدار دانش‌آموز" : "Warn Student Limit") + '</label><input name="advisor_student_warn_override" type="number" min="1" class="org-input" value="' + esc(team.advisor_student_warn_override == null ? "" : team.advisor_student_warn_override) + '"></div>' +
            '<div><label class="org-field-label">' + esc(FA ? "آستانه اشباع دانش‌آموز" : "Overload Student Limit") + '</label><input name="advisor_student_overload_override" type="number" min="1" class="org-input" value="' + esc(team.advisor_student_overload_override == null ? "" : team.advisor_student_overload_override) + '"></div></div>' +
            '<label class="flex items-center gap-2"><input type="checkbox" name="allow_team_billing_ops"' + (team.allow_team_billing_ops ? " checked" : "") + '> ' + esc(FA ? "اجازه عملیات مالی تیمی" : "Allow team billing operations") + '</label>' +
            '<label class="flex items-center gap-2"><input type="checkbox" name="allow_team_academic_edits"' + (team.allow_team_academic_edits ? " checked" : "") + '> ' + esc(FA ? "اجازه ویرایش برنامه و آزمون تیمی" : "Allow team academic edits") + '</label>' +
            '<label class="flex items-center gap-2"><input type="checkbox" name="notify_on_student_transfer"' + (team.notify_on_student_transfer ? " checked" : "") + '> ' + esc(FA ? "اطلاع‌رسانی انتقال دانش‌آموز" : "Notify on student transfer") + '</label>' +
            '<div class="flex justify-end gap-2 pt-2"><button type="button" class="org-btn" data-close-modal>' + esc(FA ? "بستن" : "Close") + '</button>' +
            '<button type="submit" class="org-btn org-btn-primary">' + esc(FA ? "ذخیره" : "Save") + '</button></div></form>';
        openModal((FA ? "تنظیمات تیم: " : "Team Settings: ") + (FA ? team.name : team.name_en), html);
        document.getElementById("org-team-form").addEventListener("submit", function (ev) {
            ev.preventDefault();
            var fd = new FormData(ev.target);
            api("/api/admin/org/teams/" + team.id, {
                method: "PATCH",
                body: {
                    name: fd.get("name"),
                    name_en: fd.get("name_en"),
                    advisor_student_warn_override: fd.get("advisor_student_warn_override") === "" ? null : Number(fd.get("advisor_student_warn_override")),
                    advisor_student_overload_override: fd.get("advisor_student_overload_override") === "" ? null : Number(fd.get("advisor_student_overload_override")),
                    allow_team_billing_ops: Boolean(fd.get("allow_team_billing_ops")),
                    allow_team_academic_edits: Boolean(fd.get("allow_team_academic_edits")),
                    notify_on_student_transfer: Boolean(fd.get("notify_on_student_transfer")),
                    expected_version: team.version,
                },
            }).then(function () { closeModal(); toast(FA ? "ذخیره شد." : "Saved."); fetchChartData(); })
                .catch(function (e) { toast(e.message, true); });
        });
    }

    // ---------- Interactive Access Inspector Modal ----------
    function openAccessInspector() {
        var d = relState.data || {};
        var staffOpts = (d.staff || []).map(function (s) {
            return '<option value="' + esc(s.id) + '">' + esc(s.full_name) + '</option>';
        }).join("");
        var html = '<div class="space-y-3 text-xs">' +
            '<div class="flex gap-2"><select id="org-insp-staff-sel" class="org-select flex-1">' + staffOpts + '</select>' +
            '<button type="button" id="org-insp-run-btn" class="org-btn org-btn-primary">' + esc(FA ? "بررسی دسترسی" : "Inspect") + '</button>' +
            '<button type="button" id="org-insp-clear-btn" class="org-btn">' + esc(FA ? "پاک کردن هایلایت" : "Clear") + '</button></div>' +
            '<div id="org-insp-results" class="space-y-2 max-h-96 overflow-y-auto"></div></div>';
        openModal(FA ? "بازرس دسترسی و منشأ مجوزها" : "Interactive Access Inspector", html);
        document.getElementById("org-insp-clear-btn").addEventListener("click", clearHighlights);
        document.getElementById("org-insp-run-btn").addEventListener("click", function () {
            var uid = document.getElementById("org-insp-staff-sel").value;
            api("/api/admin/org/inspect/staff/" + uid).then(function (res) {
                applyHighlights(res.highlight_node_ids, res.highlight_relationship_ids);
                var box = document.getElementById("org-insp-results");
                var relCards = (res.relationships || []).map(function (r) {
                    return '<div class="p-2.5 rounded-lg border border-slate-200 dark:border-slate-700">' +
                        '<div class="font-bold">🔗 ' + esc(r.source_name) + ' → ' + esc(r.label) + (r.read_only ? " (read-only)" : "") + '</div>' +
                        '<div class="text-[11px] text-slate-500 mt-0.5">' + esc(FA ? "دانش‌آموزان جاری:" : "Current students:") + ' ' + r.current_student_count + ' | ' + esc(FA ? "سوابق:" : "Historical:") + ' ' + r.historical_student_count + '</div>' +
                        '<div class="text-[11px] text-rose-700 dark:text-rose-400 mt-1">' + esc(FA ? "اگر حذف شود:" : "If removed:") + ' −' + r.what_if_removed.lost_team_student_count + ' students, −' + r.what_if_removed.lost_permissions.length + ' perms</div></div>';
                }).join("") || '<div class="text-slate-400">' + esc(FA ? "ارتباط عملیاتی فعالی وجود ندارد." : "No active relationship grants.") + '</div>';
                box.innerHTML =
                    '<div class="p-2.5 rounded-lg bg-indigo-50 dark:bg-indigo-950/50"><strong>' + esc(res.user.full_name) + '</strong> · ' +
                    esc(FA ? "محدوده پایه:" : "Base scope:") + ' <code>' + esc(res.base_scope) + '</code> · ' +
                    res.effective_permission_count + ' ' + esc(FA ? "دسترسی مؤثر" : "effective perms") + '</div>' + relCards;
            }).catch(function (e) { toast(e.message, true); });
        });
    }

    // ---------- Wire UI Hooks ----------
    document.addEventListener("DOMContentLoaded", function () {
        var cBtn = document.getElementById("org-btn-connect");
        if (cBtn) cBtn.addEventListener("click", function () { openRelationshipEditor(null, null, null, null); });
        var iBtn = document.getElementById("org-btn-inspector");
        if (iBtn) iBtn.addEventListener("click", openAccessInspector);
        var rBtn = document.getElementById("org-btn-reset-pos");
        if (rBtn) rBtn.addEventListener("click", function () {
            api("/api/admin/org/node-positions", { method: "DELETE" })
                .then(function () { toast(FA ? "چیدمان خودکار بازیابی شد." : "Auto-layout restored."); fetchChartData(); });
        });
        document.addEventListener("click", function (ev) {
            if (!ev.target.closest("#org-rel-ctx-menu")) ctxMenu.classList.add("hidden");
        });
        // Wait for org-chart.js initial render and re-sync whenever nodes change
        var mo = new MutationObserver(function () {
            if (nodesLayer.querySelector(".org-node[data-staff-id]") && !nodesLayer.querySelector(".org-port") && relState.data) {
                injectTeamOverlayAndEdges();
            }
        });
        mo.observe(nodesLayer, { childList: true });
        setTimeout(fetchChartData, 250);
    });
})();
