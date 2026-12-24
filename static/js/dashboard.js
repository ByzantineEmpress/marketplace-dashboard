/* ================================================================
   Dashboard page logic — Modernized
   Loads listings/stats, manages search/filters/pagination,
   and handles the interactive listing details modal.
   ================================================================ */

/* ================================================================
   Shared state.
   ================================================================

   Declared out here, not inside the DOMContentLoaded handler, because the view
   functions below (painting cards or the table, wiring their rows) run outside
   that handler and need the same state. Keeping a private copy inside would give
   two answers to "which view is showing" and "what is loaded".

   The three closures that genuinely belong to the handler — loading listings,
   opening the modal, toggling a group selection — are published on
   `dashboardActions` once the handler has defined them. */
const state = {
    page: 1,
    search: "",
    platform: "",
    status: "",
    team: "",
    missingCost: false,
    sort: "created_at",
    order: "desc",
    total: 0,
    pageSize: 50,
    metricsDays: "all",
    // Grouping selection mode (button-based; drag is a follow-up).
    groupingMode: false,
    selectedIds: new Set(),
};

let loadedListings = {};
// Set true right after a drag-drop so the click that follows a mouse drag does
// not also open the listing modal.
let suppressCardClick = false;

const dashboardActions = {
    loadListings: null,
    openListingModal: null,
    toggleGroupSelection: null,
};

document.addEventListener("DOMContentLoaded", () => {
    let loadedTeams = [];

    const grid = document.getElementById("listing-grid");
    const pageInfo = document.getElementById("page-info");
    const prevBtn = document.getElementById("prev-page");
    const nextBtn = document.getElementById("next-page");

    // Clicking into a numeric field selects the value that is already there, so a
    // new number can be typed straight over it instead of backspacing first.
    //
    // Delegated on focusin because the modal fields are re-rendered every open.
    // The select() made on focus is normally undone by the click's own mouseup,
    // which collapses the selection back to a caret, so that first mouseup is
    // suppressed. A second click (field already focused) is left alone, which
    // lets a deliberate click place the caret to edit one digit.
    let selectingNumberField = false;

    document.addEventListener("focusin", (e) => {
        const el = e.target;
        if (!el || el.tagName !== "INPUT" || el.readOnly || el.type !== "number") return;
        selectingNumberField = true;
        try { el.select(); } catch (_) { /* harmless if refused */ }
    });

    document.addEventListener("mouseup", (e) => {
        if (!selectingNumberField) return;
        selectingNumberField = false;
        const el = e.target;
        if (el && el.tagName === "INPUT" && el.type === "number") {
            e.preventDefault();
            try { el.select(); } catch (_) { /* harmless if refused */ }
        }
    });

    // Modal elements
    const modalBackdrop = document.getElementById("listing-modal-backdrop");
    const modalCloseBtn = document.getElementById("modal-close-btn");
    const modalPlatformIcon = document.getElementById("modal-platform-icon");
    const modalTitle = document.getElementById("modal-title");
    const modalBody = document.getElementById("modal-body");
    const modalFooter = document.getElementById("modal-footer");

    async function loadListings() {
        const params = new URLSearchParams({
            page: state.page,
            search: state.search,
            platform: state.platform,
            status: state.status,
            team: state.team,
            sort: state.sort,
            order: state.order,
        });
        // Only sent when active, so the URL stays clean otherwise.
        if (state.missingCost) {
            params.set("missing_cost", "true");
        }

        try {
            grid.style.opacity = "0.6";
            const res = await fetch(`/api/listings?${params}`);
            if (res.status === 401) {
                window.location.href = "/login?error=session_expired";
                return;
            }
            const data = await res.json();
            grid.style.opacity = "1";

            state.total = data.total || 0;
            state.pageSize = data.page_size || 50;
            const totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));

            // Collapse grouped listings into one card each. The backend sends
            // every member plus a group_summary; we keep one representative card
            // and attach the member list so the modal can show the whole group.
            const raw = data.listings || [];
            const grouped = new Map();
            const order = [];
            raw.forEach(item => {
                if (item.group_summary && item.group_summary.id != null) {
                    const gid = item.group_summary.id;
                    if (!grouped.has(gid)) {
                        grouped.set(gid, { members: [] });
                        order.push(grouped.get(gid));
                    }
                    grouped.get(gid).members.push(item);
                } else {
                    order.push(item);
                }
            });
            const displayListings = order.map(entry => {
                if (entry.members) {
                    const rep = entry.members.find(
                        m => m.id === entry.members[0].group_summary.representative_id
                    ) || entry.members[0];
                    return {
                        ...rep,
                        group_member_list: entry.members,
                    };
                }
                return entry;
            });

            // Cache for modal lookup (every member, not just representatives).
            loadedListings = {};
            raw.forEach(item => { loadedListings[item.id] = item; });

            // Both views are painted from these, so switching view re-renders
            // what is already loaded instead of going back to the server.
            currentRows = raw;
            currentDisplay = displayListings;

            if (!displayListings || displayListings.length === 0) {
                renderEmptyState();
            } else {
                paintListings();
            }

            // Update pagination UI
            pageInfo.textContent = `Page ${state.page} of ${totalPages} (${state.total} listings)`;
            if (prevBtn) prevBtn.disabled = state.page <= 1;
            if (nextBtn) nextBtn.disabled = state.page >= totalPages;

        } catch (e) {
            grid.style.opacity = "1";
            showGridMessage();
            grid.innerHTML = `<div class="empty-state"><p class="empty-state-text">Could not load listings: ${escapeHtml(e.message)}</p></div>`;
        }
    }

    function renderEmptyState() {
        showGridMessage();
        const isFiltering = state.search || state.platform || state.status || state.team || state.missingCost;
        if (isFiltering) {
            grid.innerHTML = `
                <div class="empty-state">
                    <div class="empty-state-icon">
                        <svg viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
                    </div>
                    <h3 class="empty-state-title">No matching listings</h3>
                    <p class="empty-state-text">No listings matched your active filters or search terms. Try clearing your filters.</p>
                    <button class="btn btn--sm clear-filters-btn">Clear All Filters</button>
                </div>
            `;
            const clearBtn = grid.querySelector(".clear-filters-btn");
            if (clearBtn) {
                clearBtn.addEventListener("click", () => {
                    state.search = "";
                    state.platform = "";
                    state.status = "";
                    state.team = "";
                    state.missingCost = false;
                    state.page = 1;
                    document.getElementById("search-input").value = "";
                    document.getElementById("filter-platform").value = "";
                    document.getElementById("filter-status").value = "";
                    const teamSel = document.getElementById("filter-team");
                    if (teamSel) teamSel.value = "";
                    // Reset the missing-cost control too, or the filter would
                    // stay applied while its control looked cleared.
                    const costEl = document.getElementById("filter-missing-cost");
                    if (costEl) costEl.checked = false;
                    loadListings();
                    loadStats();
                });
            }
        } else {
            grid.innerHTML = `
                <div class="empty-state">
                    <div class="empty-state-icon">
                        <svg viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="currentColor" stroke-width="2"><path d="M6 2L3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"/><line x1="3" y1="6" x2="21" y2="6"/><path d="M16 10a4 4 0 0 1-8 0"/></svg>
                    </div>
                    <h3 class="empty-state-title">No listings synced yet</h3>
                    <p class="empty-state-text">Connect your own eBay or Etsy seller account to automatically sync your active listings.</p>
                    <a href="/marketplace-settings" class="btn btn--primary">Connect Your Accounts</a>
                </div>
            `;
        }
    }

    // Metrics time-range filter
    const metricsPeriodBadge = document.getElementById("metrics-period-badge");
    const metricsFilterGroup = document.getElementById("metrics-filter-group");
    const metricsBtn7d = document.getElementById("metrics-btn-7d");
    const metricsBtn30d = document.getElementById("metrics-btn-30d");
    const metricsBtnAll = document.getElementById("metrics-btn-all");

    function setMetricsPeriod(days) {
        state.metricsDays = days;
        const btns = [
            { el: metricsBtn7d, val: "7", label: "Last 7 Days" },
            { el: metricsBtn30d, val: "30", label: "Last 30 Days" },
            { el: metricsBtnAll, val: "all", label: "All Time" },
        ];
        btns.forEach(b => {
            if (b.el) {
                if (b.val === days) {
                    b.el.classList.add("is-active");
                    if (metricsPeriodBadge) metricsPeriodBadge.textContent = b.label;
                } else {
                    b.el.classList.remove("is-active");
                }
            }
        });
        loadStats();
    }

    if (metricsBtn7d) metricsBtn7d.addEventListener("click", () => setMetricsPeriod("7"));
    if (metricsBtn30d) metricsBtn30d.addEventListener("click", () => setMetricsPeriod("30"));
    if (metricsBtnAll) metricsBtnAll.addEventListener("click", () => setMetricsPeriod("all"));

    async function loadStats() {
        try {
            const params = new URLSearchParams();
            if (state.team) params.set("team", state.team);
            if (state.metricsDays && state.metricsDays !== "all") {
                params.set("days", state.metricsDays);
            }
            const query = params.toString() ? `?${params.toString()}` : "";
            const res = await fetch(`/api/stats${query}`);
            if (!res.ok) return;
            const stats = await res.json();
            const cur = stats.currency || "CAD";
            const sym = stats.currency_symbol || "$";

            const statActive = document.getElementById("stat-active");
            if (statActive) statActive.textContent = stats.active_listings || 0;

            const statSold = document.getElementById("stat-sold");
            if (statSold) statSold.textContent = stats.sold_listings || 0;

            const statTotal = document.getElementById("stat-total");
            if (statTotal) statTotal.textContent = stats.total_listings || 0;

            if (stats.total_value_cents !== undefined) {
                const total = (stats.total_value_cents / 100).toLocaleString(undefined, {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2,
                });
                const statVal = document.getElementById("stat-value");
                if (statVal) statVal.textContent = `${sym}${total} ${cur}`;
            }

            if (stats.total_cost_cents !== undefined) {
                const cost = (stats.total_cost_cents / 100).toLocaleString(undefined, {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2,
                });
                const statCost = document.getElementById("stat-cost");
                if (statCost) statCost.textContent = `${sym}${cost} ${cur}`;
            }

            // Gross Sales and Net Sales, side by side on purpose. Gross is what the
            // items sold for; net is what actually arrived, after the marketplaces
            // took their fee and passed on the buyer's postage. Showing only one of
            // them either hides the fee or makes it look like the sales grew.
            const money = (cents) => Math.abs(cents / 100).toLocaleString(undefined, {
                minimumFractionDigits: 2,
                maximumFractionDigits: 2,
            });

            if (stats.gross_sales_cents !== undefined) {
                const statGross = document.getElementById("stat-gross");
                if (statGross) {
                    statGross.textContent = `${sym}${money(stats.gross_sales_cents || 0)} ${cur}`;
                }
            }

            if (stats.net_sales_cents !== undefined) {
                const statNet = document.getElementById("stat-net");
                if (statNet) {
                    statNet.textContent = `${sym}${money(stats.net_sales_cents || 0)} ${cur}`;
                }
            }

            if (stats.sold_profit_cents !== undefined) {
                const profitVal = (stats.sold_profit_cents || 0) / 100;
                const profitStr = Math.abs(profitVal).toLocaleString(undefined, {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2,
                });
                const prefix = profitVal < 0 ? `-${sym}` : (profitVal > 0 ? `+${sym}` : `${sym}`);
                const statProfit = document.getElementById("stat-profit");
                if (statProfit) {
                    statProfit.textContent = `${prefix}${profitStr} ${cur}`;
                    statProfit.style.color = profitVal > 0 ? "var(--success)" : (profitVal < 0 ? "var(--danger)" : "var(--text)");
                }
            }

            // Render sales & profit timeline chart
            if (stats.timeline) {
                renderMetricsChart(stats.timeline, cur, sym);
            }
        } catch (e) { /* ignore */ }
    }

    // ====================================================================
    //  Timeline Chart Renderer (Native SVG, Zero CDN, 100% CSP compliant)
    // ====================================================================
    function renderMetricsChart(timeline, cur = "CAD", sym = "$") {
        const svg = document.getElementById("metrics-chart-svg");
        const emptyState = document.getElementById("chart-empty-state");
        const subtitle = document.getElementById("chart-period-subtitle");
        const tooltip = document.getElementById("chart-tooltip");
        const wrapper = document.getElementById("metrics-chart-wrapper");
        if (!svg) return;

        // Subtitle text based on state.metricsDays
        if (subtitle) {
            if (state.metricsDays === "7") subtitle.textContent = "(Last 7 Days)";
            else if (state.metricsDays === "30") subtitle.textContent = "(Last 30 Days)";
            else subtitle.textContent = "(All Time)";
        }

        const points = (timeline && Array.isArray(timeline.points)) ? timeline.points : [];
        const hasSales = points.some(p => (p.sold_count > 0 || p.revenue_cents > 0));

        if (emptyState) {
            emptyState.style.display = hasSales ? "none" : "flex";
        }

        // Setup dimensions
        const W = 800;
        const H = 220;
        const padL = 60;
        const padR = 25;
        const padT = 20;
        const padB = 35;
        const cW = W - padL - padR;
        const cH = H - padT - padB;

        if (points.length === 0) {
            svg.textContent = "";
            return;
        }

        // Determine value scales
        let maxVal = 0;
        let minVal = 0;
        points.forEach(p => {
            const rev = p.revenue || 0;
            const prof = p.profit || 0;
            if (rev > maxVal) maxVal = rev;
            if (prof > maxVal) maxVal = prof;
            if (prof < minVal) minVal = prof;
        });

        if (maxVal <= 0) maxVal = 100;
        const magnitude = Math.pow(10, Math.max(1, Math.floor(Math.log10(maxVal))));
        const normalized = maxVal / magnitude;
        let niceMultiplier = 1;
        if (normalized <= 1) niceMultiplier = 1;
        else if (normalized <= 2) niceMultiplier = 2;
        else if (normalized <= 5) niceMultiplier = 5;
        else niceMultiplier = 10;
        const niceMax = niceMultiplier * magnitude;
        const niceMin = minVal < 0 ? -niceMax * 0.25 : 0;
        const valRange = niceMax - niceMin;

        function getX(i) {
            if (points.length === 1) return padL + cW / 2;
            return padL + (i / (points.length - 1)) * cW;
        }

        function getY(val) {
            const ratio = (val - niceMin) / (valRange || 1);
            return padT + cH * (1 - ratio);
        }

        const zeroY = getY(0);
        const SVG_NS = "http://www.w3.org/2000/svg";
        function svgEl(tag, attrs, text) {
            const node = document.createElementNS(SVG_NS, tag);
            if (attrs) {
                Object.keys(attrs).forEach(k => node.setAttribute(k, String(attrs[k])));
            }
            if (text !== undefined && text !== null) node.textContent = String(text);
            return node;
        }

        svg.textContent = "";

        const defs = svgEl("defs");
        const grad = svgEl("linearGradient", { id: "chartRevGrad", x1: "0", y1: "0", x2: "0", y2: "1" });
        grad.appendChild(svgEl("stop", { offset: "0%", "stop-color": "#3b82f6", "stop-opacity": "0.32" }));
        grad.appendChild(svgEl("stop", { offset: "100%", "stop-color": "#3b82f6", "stop-opacity": "0.01" }));
        defs.appendChild(grad);
        svg.appendChild(defs);

        // Generate Grid Lines and Y-Axis labels (4 steps: 0, 33%, 66%, 100%)
        const steps = 4;
        for (let s = 0; s <= steps; s++) {
            const val = niceMin + (valRange * s / steps);
            const y = getY(val);
            const labelStr = `${sym}${Math.round(val)}`;
            svg.appendChild(svgEl("line", {
                x1: padL, y1: y.toFixed(1), x2: W - padR, y2: y.toFixed(1),
                stroke: "var(--border)", "stroke-width": "1", "stroke-dasharray": "3 3",
            }));
            svg.appendChild(svgEl("text", {
                x: padL - 8, y: (y + 4).toFixed(1),
                fill: "var(--text-muted)", "font-size": "11", "font-weight": "500", "text-anchor": "end",
            }, labelStr));
        }

        // X-Axis labels
        const n = points.length;
        let labelStep = 1;
        if (n > 14) labelStep = 5;
        else if (n > 8) labelStep = 2;

        points.forEach((p, i) => {
            if (i % labelStep === 0 || i === n - 1) {
                const x = getX(i);
                svg.appendChild(svgEl("text", {
                    x: x.toFixed(1), y: H - 12,
                    fill: "var(--text-muted)", "font-size": "11", "font-weight": "500", "text-anchor": "middle",
                }, p.label || ""));
            }
        });

        // Revenue Area & Line
        const revPoints = points.map((p, i) => `${getX(i).toFixed(1)},${getY(p.revenue || 0).toFixed(1)}`);
        let revAreaPath = "";
        if (points.length > 0) {
            const firstX = getX(0).toFixed(1);
            const lastX = getX(points.length - 1).toFixed(1);
            revAreaPath = `M ${firstX},${zeroY.toFixed(1)} L ` + revPoints.join(" L ") + ` L ${lastX},${zeroY.toFixed(1)} Z`;
        }
        const revLinePath = "M " + revPoints.join(" L ");

        // Profit Line
        const profPoints = points.map((p, i) => `${getX(i).toFixed(1)},${getY(p.profit || 0).toFixed(1)}`);
        const profLinePath = "M " + profPoints.join(" L ");

        svg.appendChild(svgEl("path", { d: revAreaPath, fill: "url(#chartRevGrad)" }));
        svg.appendChild(svgEl("path", {
            d: revLinePath, fill: "none", stroke: "#3b82f6", "stroke-width": "2.5",
            "stroke-linejoin": "round", "stroke-linecap": "round",
        }));
        svg.appendChild(svgEl("path", {
            d: profLinePath, fill: "none", stroke: "#10b981", "stroke-width": "2",
            "stroke-linejoin": "round", "stroke-linecap": "round",
        }));

        // Dots
        const bandWidth = points.length > 1 ? (cW / (points.length - 1)) : cW;
        points.forEach((p, i) => {
            const x = getX(i);
            const yRev = getY(p.revenue || 0);
            const yProf = getY(p.profit || 0);
            if (p.revenue > 0 || p.profit !== 0) {
                svg.appendChild(svgEl("circle", {
                    cx: x.toFixed(1), cy: yRev.toFixed(1), r: "3.5",
                    fill: "#3b82f6", stroke: "var(--bg-surface)", "stroke-width": "1.5",
                }));
                svg.appendChild(svgEl("circle", {
                    cx: x.toFixed(1), cy: yProf.toFixed(1), r: "3.5",
                    fill: "#10b981", stroke: "var(--bg-surface)", "stroke-width": "1.5",
                }));
            }
        });

        // Guidelines & active indicator points
        const guide = svgEl("line", {
            id: "chart-guideline", x1: "0", y1: padT, x2: "0", y2: padT + cH,
            stroke: "var(--text-muted)", "stroke-width": "1", "stroke-dasharray": "2 2", opacity: "0",
        });
        const dotR = svgEl("circle", {
            id: "chart-active-rev-dot", cx: "0", cy: "0", r: "5.5",
            fill: "#3b82f6", stroke: "#fff", "stroke-width": "2", opacity: "0",
        });
        const dotP = svgEl("circle", {
            id: "chart-active-prof-dot", cx: "0", cy: "0", r: "5.5",
            fill: "#10b981", stroke: "#fff", "stroke-width": "2", opacity: "0",
        });
        svg.appendChild(guide);
        svg.appendChild(dotR);
        svg.appendChild(dotP);

        function showTooltip(idx) {
            const p = points[idx];
            if (!p || !tooltip) return;

            const x = getX(idx);
            const yRev = getY(p.revenue || 0);
            const yProf = getY(p.profit || 0);

            if (guide) {
                guide.setAttribute("x1", x.toFixed(1));
                guide.setAttribute("x2", x.toFixed(1));
                guide.setAttribute("opacity", "0.7");
            }
            if (dotR) {
                dotR.setAttribute("cx", x.toFixed(1));
                dotR.setAttribute("cy", yRev.toFixed(1));
                dotR.setAttribute("opacity", "1");
            }
            if (dotP) {
                dotP.setAttribute("cx", x.toFixed(1));
                dotP.setAttribute("cy", yProf.toFixed(1));
                dotP.setAttribute("opacity", "1");
            }

            const profPrefix = (p.profit || 0) >= 0 ? "+" : "";
            const profColor = (p.profit || 0) >= 0 ? "var(--success)" : "var(--danger)";
            const countStr = `${p.sold_count || 0} ${p.sold_count === 1 ? 'sale' : 'sales'}`;

            tooltip.textContent = "";
            tooltip.appendChild(dashEl("div", { className: "chart-tooltip-date", text: p.date || p.label || "" }));

            const addTooltipRow = (labelText, labelColor, valText, valColor) => {
                const row = dashEl("div", { className: "chart-tooltip-row" });
                const lbl = dashEl("span", { className: "chart-tooltip-label", text: labelText });
                if (labelColor) lbl.style.color = labelColor;
                const val = dashEl("span", { className: "chart-tooltip-val", text: valText });
                if (valColor) val.style.color = valColor;
                row.appendChild(lbl);
                row.appendChild(val);
                tooltip.appendChild(row);
            };
            addTooltipRow("● Revenue:", "#3b82f6", `${sym}${(p.revenue || 0).toFixed(2)} ${cur}`);
            addTooltipRow("● Realized Profit:", "#10b981", `${profPrefix}${sym}${(p.profit || 0).toFixed(2)} ${cur}`, profColor);
            addTooltipRow("Volume:", "", countStr);

            if (wrapper) {
                const rect = wrapper.getBoundingClientRect();
                const posX = (x / W) * rect.width;
                const topTarget = (Math.min(yRev, yProf) / H) * rect.height;
                tooltip.style.left = `${posX}px`;
                tooltip.style.top = `${Math.max(topTarget - 12, 10)}px`;
                tooltip.style.display = "block";
            }
        }

        function hideTooltip() {
            if (tooltip) tooltip.style.display = "none";
            if (guide) guide.setAttribute("opacity", "0");
            if (dotR) dotR.setAttribute("opacity", "0");
            if (dotP) dotP.setAttribute("opacity", "0");
        }

        points.forEach((_p, i) => {
            const x = getX(i);
            const rx = x - bandWidth / 2;
            const band = svgEl("rect", {
                class: "chart-hover-band", "data-idx": i,
                x: rx.toFixed(1), y: padT, width: bandWidth.toFixed(1), height: cH.toFixed(1),
                fill: "transparent",
            });
            band.style.cursor = "pointer";
            band.addEventListener("mouseenter", () => showTooltip(i));
            band.addEventListener("mousemove", () => showTooltip(i));
            band.addEventListener("mouseleave", hideTooltip);
            band.addEventListener("touchstart", () => showTooltip(i), { passive: true });
            svg.appendChild(band);
        });

        if (wrapper) {
            wrapper.addEventListener("mouseleave", hideTooltip);
        }
    }

    // Teams dropdown and modal population
    async function loadTeams() {
        const sel = document.getElementById("filter-team");
        const manualTeamSel = document.getElementById("manual-team");
        const inviteTeamSel = document.getElementById("invite-team-select");
        const teamsContainer = document.getElementById("dashboard-teams-container");
        const inviteUrlInput = document.getElementById("share-invite-url");
        try {
            const res = await fetch("/api/teams");
            if (!res.ok) return;
            const teams = await res.json();
            if (Array.isArray(teams)) {
                loadedTeams = teams;

                if (sel) {
                    if (teams.length >= 2) {
                        sel.innerHTML = '<option value="">All My Teams</option>';
                        teams.forEach(t => {
                            const opt = document.createElement("option");
                            opt.value = String(t.id);
                            opt.textContent = t.name;
                            if (state.team === String(t.id)) opt.selected = true;
                            sel.appendChild(opt);
                        });
                        sel.style.display = "";
                    } else {
                        sel.style.display = "none";
                    }
                }

                if (manualTeamSel) {
                    manualTeamSel.innerHTML = "";
                    teams.forEach(t => {
                        const opt = document.createElement("option");
                        opt.value = String(t.id);
                        opt.textContent = t.name;
                        manualTeamSel.appendChild(opt);
                    });
                }

                if (inviteTeamSel) {
                    inviteTeamSel.innerHTML = "";
                    teams.forEach(t => {
                        const opt = document.createElement("option");
                        opt.value = String(t.id);
                        opt.textContent = t.name;
                        if (state.team === String(t.id)) opt.selected = true;
                        inviteTeamSel.appendChild(opt);
                    });
                }

                if (inviteUrlInput && teams.length > 0) {
                    const activeTeam = teams.find(t => String(t.id) === state.team) || teams[0];
                    inviteUrlInput.value = activeTeam.invite_url || "";
                }

                if (teamsContainer) {
                    if (teams.length === 0) {
                        teamsContainer.innerHTML = "<p style='color:var(--text-muted);'>No teams yet.</p>";
                    } else {
                        teamsContainer.innerHTML = teams.map(t => `
                            <div class="team-card" style="padding: 10px 12px; margin-bottom: 8px; border: 1px solid var(--border); border-radius: 6px; background: var(--bg);">
                                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                                    <strong>${escapeHtml(t.name)}</strong>
                                    <span class="team-role-badge team-role-badge--${escapeHtml(t.role)}">${escapeHtml(t.role)}</span>
                                </div>
                                <div style="font-size: 12px; color: var(--text-muted);">
                                    Members: ${t.members.map(m => escapeHtml(m.name || m.email)).join(", ")}
                                </div>
                            </div>
                        `).join("");
                    }
                }
            }
        } catch (e) { /* single-team setups */ }
    }

    // --- Interactive Listing Detail Modal ---
    function openListingModal(listing) {
        if (!modalBackdrop) return;

        modalPlatformIcon.innerHTML = renderPlatformBadges(listing.platforms, listing.platform);
        modalTitle.textContent = listing.title || "Listing Details";

        const price = listing.price_raw || `$${((listing.price_cents || 0) / 100).toFixed(2)}`;
        const image = listing.image_url || "/static/img/placeholder.svg";
        const safeImage = isSafeUrl(image) ? image : "/static/img/placeholder.svg";

        modalBody.textContent = "";

        // Media preview
        const mediaDiv = dashEl("div", { className: "modal-media" });
        const mediaImg = dashEl("img", {
            attrs: { src: safeImage, alt: listing.title || "Listing", loading: "lazy" },
        });
        mediaDiv.appendChild(mediaImg);
        modalBody.appendChild(mediaDiv);

        // Photo controls row
        const photoRow = dashEl("div", {
            style: "display: flex; justify-content: space-between; align-items: center; margin-top: 8px; margin-bottom: 12px; gap: 8px; flex-wrap: wrap;",
        });
        photoRow.appendChild(dashEl("span", { style: "font-size: 12px; color: var(--text-muted);", text: "Photo:" }));
        const photoControls = dashEl("div", { style: "display: flex; gap: 6px; align-items: center; flex-wrap: wrap;" });
        photoControls.appendChild(dashEl("input", {
            className: "detail-camera-file",
            style: "display: none;",
            attrs: { type: "file", accept: "image/*", capture: "environment" },
        }));
        photoControls.appendChild(dashEl("button", {
            className: "btn btn--sm btn--outline detail-camera-btn",
            attrs: { type: "button" },
            text: "Take Photo",
        }));
        photoControls.appendChild(dashEl("input", {
            className: "detail-image-file",
            style: "display: none;",
            attrs: { type: "file", accept: "image/*" },
        }));
        photoControls.appendChild(dashEl("button", {
            className: "btn btn--sm btn--outline detail-upload-img-btn",
            attrs: { type: "button" },
            text: "Gallery",
        }));
        const imgUrlInput = dashEl("input", {
            className: "detail-image-url-input form-input",
            style: "font-size: 12px; padding: 5px 8px; width: 165px;",
            attrs: { type: "text", placeholder: "Or paste image URL" },
        });
        imgUrlInput.value = listing.image_url || "";
        photoControls.appendChild(imgUrlInput);
        photoRow.appendChild(photoControls);
        modalBody.appendChild(photoRow);

        // Price & status row
        const priceRow = dashEl("div", { className: "modal-price-row" });
        const priceDiv = dashEl("div", { className: "modal-price" });
        if (listing.discount_cents > 0 && listing.original_price_cents > listing.price_cents) {
            priceDiv.appendChild(dashEl("span", {
                className: "price-orig-strike",
                text: `$${(listing.original_price_cents / 100).toFixed(2)}`,
            }));
            priceDiv.appendChild(document.createTextNode(" "));
        }
        priceDiv.appendChild(document.createTextNode(`${price} `));
        priceDiv.appendChild(dashEl("span", {
            style: "font-size:14px;font-weight:normal;color:var(--text-muted);",
            text: listing.currency || "CAD",
        }));
        if (listing.discount_cents > 0 && listing.original_price_cents > 0) {
            priceDiv.appendChild(document.createTextNode(" "));
            priceDiv.appendChild(dashEl("span", {
                className: "badge-discount",
                text: `−${Math.round((listing.discount_cents / listing.original_price_cents) * 100)}% off`,
            }));
        }
        priceRow.appendChild(priceDiv);
        const statusWrap = dashEl("div");
        const statusKey = listing.status || "unknown";
        statusWrap.appendChild(dashEl("span", {
            className: `card-status card-status--${statusKey}`,
            text: statusKey === "written_off" ? "Written Off" : statusKey,
        }));
        if (listing.is_sold && listing.status !== "sold") {
            statusWrap.appendChild(document.createTextNode(" "));
            statusWrap.appendChild(dashEl("span", { className: "card-status card-status--sold", text: "Sold" }));
        }
        priceRow.appendChild(statusWrap);
        modalBody.appendChild(priceRow);

        const groupSectionEl = buildGroupSectionEl(listing);
        if (groupSectionEl) modalBody.appendChild(groupSectionEl);

        // Multi-Channel Cross-Listing Section
        const platSection = dashEl("div", { className: "modal-platforms-section econ-card" });
        const platHead = dashEl("div", { className: "econ-card__head" });
        platHead.appendChild(dashEl("span", { className: "econ-card__title", text: "Listed On (Channels & Marketplaces)" }));
        platHead.appendChild(dashEl("span", { style: "font-size: 11.5px; color: var(--text-muted);", text: "Mark all active channels" }));
        platSection.appendChild(platHead);
        const platGrid = dashEl("div", { className: "platforms-grid detail-platforms-grid" });
        buildPlatformChipNodes(listing, "detail-platform-cb", "").forEach(n => platGrid.appendChild(n));
        platSection.appendChild(platGrid);
        modalBody.appendChild(platSection);

        // Details grid
        const detailsGrid = dashEl("div", { className: "modal-details-grid" });
        const addDetailItem = (label, value) => {
            const item = dashEl("div", { className: "modal-detail-item" });
            item.appendChild(dashEl("span", { className: "modal-detail-label", text: label }));
            item.appendChild(dashEl("span", { className: "modal-detail-value", text: String(value) }));
            detailsGrid.appendChild(item);
        };
        addDetailItem("Quantity", listing.available_quantity ?? "—");
        buildEngagementMetricNodes(listing).forEach(n => detailsGrid.appendChild(n));
        addDetailItem("SKU", listing.sku || "None");
        addDetailItem("Platform", listing.platform ? listing.platform.toUpperCase() : "—");
        modalBody.appendChild(detailsGrid);

        if (listing.description) {
            const descWrap = dashEl("div", { style: "margin-bottom: 14px;" });
            descWrap.appendChild(dashEl("span", {
                className: "modal-detail-label",
                style: "display:block;margin-bottom:6px;",
                text: "Description",
            }));
            descWrap.appendChild(dashEl("div", {
                className: "modal-description",
                text: String(listing.description).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim(),
            }));
            modalBody.appendChild(descWrap);
        }

        const econEl = buildSaleEconomicsEl(listing);
        if (econEl) modalBody.appendChild(econEl);

        // Costs, Parts & Profit Breakdown
        const costsSection = dashEl("div", { className: "modal-costs-section econ-card" });
        const costsHead = dashEl("div", { className: "econ-card__head" });
        costsHead.appendChild(dashEl("span", {
            className: "econ-card__title",
            text: `Costs, Postage & Parts (${listing.currency || "CAD"})`,
        }));
        costsHead.appendChild(dashEl("span", { style: "font-size: 11.5px; color: var(--text-muted);", text: "All platforms" }));
        costsSection.appendChild(costsHead);

        const costRow = dashEl("div", { className: "form-row form-row--3", style: "margin-bottom: 12px;" });
        const buildMoneyField = (labelText, inputClass, valStr, titleText) => {
            const grp = dashEl("div", { className: "form-group", style: "margin-bottom: 0;" });
            grp.appendChild(dashEl("label", {
                style: "font-size: 12px; font-weight: 600; display: block; margin-bottom: 4px;",
                text: labelText,
            }));
            const inpAttrs = { type: "number", step: "0.01", min: "0" };
            if (titleText) inpAttrs.title = titleText;
            const inp = dashEl("input", { className: `${inputClass} form-input`, attrs: inpAttrs });
            inp.value = valStr;
            grp.appendChild(inp);
            return grp;
        };

        const boughtGrp = buildMoneyField(
            "Bought For / Cost",
            "detail-purchase-price-input",
            (listing.purchase_price !== undefined ? listing.purchase_price : 0).toFixed(2)
        );
        const freeLabel = dashEl("label", {
            className: "cost-free-toggle",
            attrs: { title: "Records a deliberate $0 cost, so this listing stops counting as 'cost missing'" },
        });
        const freeCb = dashEl("input", { className: "detail-cost-free-cb", attrs: { type: "checkbox" } });
        freeCb.checked = Boolean(listing.cost_is_free);
        freeLabel.appendChild(freeCb);
        freeLabel.appendChild(dashEl("span", { text: "Got it free" }));
        boughtGrp.appendChild(freeLabel);
        costRow.appendChild(boughtGrp);

        costRow.appendChild(buildMoneyField(
            "Selling / Sold Price",
            "detail-selling-price-input",
            ((listing.price_cents || 0) / 100).toFixed(2)
        ));
        costRow.appendChild(buildMoneyField(
            "Postage You Paid",
            "detail-shipping-cost-input",
            ((listing.shipping_cost_cents || 0) / 100).toFixed(2),
            "What you paid to ship it (label + carrier adjustments)."
        ));
        costsSection.appendChild(costRow);

        const partsWrap = dashEl("div", { style: "margin-bottom: 10px;" });
        const partsHead = dashEl("div", {
            style: "display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;",
        });
        partsHead.appendChild(dashEl("label", { style: "font-size: 12px; font-weight: 600; margin: 0;", text: "Parts & Repairs Added" }));
        partsHead.appendChild(dashEl("button", {
            className: "btn btn--sm btn--outline detail-add-part-btn",
            attrs: { type: "button" },
            text: "+ Add Part",
        }));
        partsWrap.appendChild(partsHead);
        partsWrap.appendChild(dashEl("div", {
            className: "detail-parts-list",
            style: "display: flex; flex-direction: column; gap: 6px;",
        }));
        costsSection.appendChild(partsWrap);

        const summaryDiv = dashEl("div", {
            className: "detail-financial-summary",
            style: "padding: 8px 10px; background: var(--bg-elevated); border: 1px dashed var(--border); border-radius: 8px; font-size: 12.5px; display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px; margin-bottom: 12px;",
        });
        const invSpan = dashEl("span");
        invSpan.appendChild(document.createTextNode("Total Investment: "));
        invSpan.appendChild(dashEl("strong", { className: "detail-total-cost-val", text: "$0.00" }));
        const profSpan = dashEl("span");
        profSpan.appendChild(dashEl("span", { className: "detail-profit-label", text: "Est. Net Profit" }));
        profSpan.appendChild(document.createTextNode(": "));
        profSpan.appendChild(dashEl("strong", {
            className: "detail-net-profit-val",
            style: "color: var(--success);",
            text: "+$0.00",
        }));
        profSpan.appendChild(document.createTextNode(" "));
        profSpan.appendChild(dashEl("span", {
            className: "detail-margin-val",
            style: "color: var(--text-muted);",
            text: "(0%)",
        }));
        summaryDiv.appendChild(invSpan);
        summaryDiv.appendChild(profSpan);
        costsSection.appendChild(summaryDiv);

        const saveRow = dashEl("div", { style: "display: flex; justify-content: flex-end; align-items: center; gap: 10px;" });
        saveRow.appendChild(dashEl("span", { className: "detail-save-cost-status", style: "font-size: 12px;" }));
        saveRow.appendChild(dashEl("button", {
            className: "btn btn--sm btn--primary detail-save-cost-btn",
            attrs: { type: "button" },
            text: "Save Changes",
        }));
        costsSection.appendChild(saveRow);
        modalBody.appendChild(costsSection);

        // Wire Sale Economics Waterfall Editor (if present)
        const econEditToggle = modalBody.querySelector(".detail-econ-edit-toggle");
        const econEditPanel = modalBody.querySelector(".econ-edit-panel");
        const econSaveBtn = modalBody.querySelector(".detail-econ-save-btn");
        const econResetBtn = modalBody.querySelector(".detail-econ-reset-btn");
        if (econEditToggle && econEditPanel) {
            econEditToggle.addEventListener("click", () => {
                const opening = econEditPanel.hasAttribute("hidden");
                if (opening) {
                    econEditPanel.removeAttribute("hidden");
                    econEditToggle.textContent = "Hide Editor";
                } else {
                    econEditPanel.setAttribute("hidden", "");
                    econEditToggle.textContent = "Edit Sale Numbers";
                }
            });
        }
        if (econSaveBtn && econEditPanel) {
            econSaveBtn.addEventListener("click", async () => {
                econSaveBtn.disabled = true;
                econSaveBtn.textContent = "Saving…";
                try {
                    const payload = {
                        discount: parseFloat(econEditPanel.querySelector(".econ-input-discount")?.value || 0),
                        fees: parseFloat(econEditPanel.querySelector(".econ-input-fees")?.value || 0),
                        ad_fees: parseFloat(econEditPanel.querySelector(".econ-input-ad-fees")?.value || 0),
                        shipping_charged: parseFloat(econEditPanel.querySelector(".econ-input-ship-charged")?.value || 0),
                        shipping_cost: parseFloat(econEditPanel.querySelector(".econ-input-ship-cost")?.value || 0),
                        net_payout: parseFloat(econEditPanel.querySelector(".econ-input-payout")?.value || 0),
                        refund: parseFloat(econEditPanel.querySelector(".econ-input-refund")?.value || 0),
                        economics_manual_override: true,
                    };
                    const res = await fetch(`/api/listings/${listing.id}`, {
                        method: "PUT",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(payload),
                    });
                    const resData = await res.json();
                    if (resData.ok && resData.listing) {
                        loadedListings[listing.id] = { ...listing, ...resData.listing };
                        Object.assign(listing, resData.listing);
                        loadStats();
                        loadListings();
                        openListingModal(listing);
                    }
                } catch (err) {
                    console.warn("Failed to save sale economics:", err);
                } finally {
                    econSaveBtn.disabled = false;
                    econSaveBtn.textContent = "Save Sale Numbers";
                }
            });
        }
        if (econResetBtn) {
            econResetBtn.addEventListener("click", async () => {
                econResetBtn.disabled = true;
                try {
                    const res = await fetch(`/api/listings/${listing.id}`, {
                        method: "PUT",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ economics_manual_override: false }),
                    });
                    const resData = await res.json();
                    if (resData.ok && resData.listing) {
                        loadedListings[listing.id] = { ...listing, ...resData.listing };
                        Object.assign(listing, resData.listing);
                        openListingModal(listing);
                    }
                } finally {
                    econResetBtn.disabled = false;
                }
            });
        }

        // Wire Cost & Parts Breakdown Editor
        const partsContainer = modalBody.querySelector(".detail-parts-list");
        const addPartBtn = modalBody.querySelector(".detail-add-part-btn");
        const purchaseInput = modalBody.querySelector(".detail-purchase-price-input");
        const sellingInput = modalBody.querySelector(".detail-selling-price-input");
        const shippingInput = modalBody.querySelector(".detail-shipping-cost-input");
        const totalCostVal = modalBody.querySelector(".detail-total-cost-val");
        const netProfitVal = modalBody.querySelector(".detail-net-profit-val");
        const profitLabel = modalBody.querySelector(".detail-profit-label");
        const marginVal = modalBody.querySelector(".detail-margin-val");
        const saveCostBtn = modalBody.querySelector(".detail-save-cost-btn");
        const saveCostStatus = modalBody.querySelector(".detail-save-cost-status");
        const costFreeCb = modalBody.querySelector(".detail-cost-free-cb");

        // Wire the group's Ungroup buttons (one per member row).
        modalBody.querySelectorAll(".group-ungroup-btn").forEach(btn => {
            btn.addEventListener("click", async (e) => {
                e.stopPropagation();
                const memberId = Number(btn.dataset.id);
                btn.disabled = true;
                btn.textContent = "Removing…";
                try {
                    const res = await fetch(`/api/listings/${memberId}/ungroup`, {
                        method: "POST",
                    });
                    const data = await res.json();
                    if (!res.ok || !data.ok) {
                        throw new Error(data.error || "Ungroup failed");
                    }
                    closeModal();
                    loadListings();
                    loadStats();
                } catch (err) {
                    btn.disabled = false;
                    btn.textContent = "Ungroup";
                    alert(`Could not ungroup: ${err.message}`);
                }
            });
        });

        // Wire Photo Upload & Camera in detail modal
        const detailCameraFileInput = modalBody.querySelector(".detail-camera-file");
        const detailCameraBtn = modalBody.querySelector(".detail-camera-btn");
        const detailImgFileInput = modalBody.querySelector(".detail-image-file");
        const detailUploadImgBtn = modalBody.querySelector(".detail-upload-img-btn");
        const detailImgUrlInput = modalBody.querySelector(".detail-image-url-input");
        const modalImg = modalBody.querySelector(".modal-media img");

        async function uploadDetailImage(file, triggerBtn) {
            if (!file) return;
            const origText = triggerBtn ? triggerBtn.textContent : "";
            if (triggerBtn) {
                triggerBtn.textContent = "Uploading…";
                triggerBtn.disabled = true;
            }
            try {
                // Guard the size here so an oversized photo gives a useful
                // message instead of a 413 after a slow mobile upload.
                const MAX_BYTES = 15 * 1024 * 1024;
                if (file.size > MAX_BYTES) {
                    alert(`That photo is ${(file.size / 1048576).toFixed(1)} MB — the limit is 15 MB.\n\n` +
                          `Most phones can be set to a smaller photo size, or try the Gallery picker.`);
                    return;
                }
                const formData = new FormData();
                formData.append("file", file);
                const res = await fetch("/api/upload", { method: "POST", body: formData });
                // A 500 (or any non-JSON response) used to fall through to
                // res.json(), throw a SyntaxError, and surface as a bare
                // "network error" — which hid the real cause.
                let data = null;
                try {
                    data = await res.json();
                } catch (_) {
                    data = null;
                }
                if (data && data.ok) {
                    if (detailImgUrlInput) detailImgUrlInput.value = data.url;
                    if (modalImg) modalImg.src = data.url;
                } else if (data && data.error) {
                    alert("Upload failed: " + data.error);
                } else {
                    alert(`Upload failed (HTTP ${res.status}). ` +
                          `Check the server log if this keeps happening.`);
                }
            } catch (err) {
                alert("Upload error: " + err.message);
            } finally {
                if (triggerBtn) {
                    triggerBtn.textContent = origText;
                    triggerBtn.disabled = false;
                }
            }
        }

        if (detailCameraBtn && detailCameraFileInput) {
            detailCameraBtn.onclick = () => detailCameraFileInput.click();
            detailCameraFileInput.onchange = (e) => {
                const file = e.target.files && e.target.files[0];
                uploadDetailImage(file, detailCameraBtn);
            };
        }

        if (detailUploadImgBtn && detailImgFileInput) {
            detailUploadImgBtn.onclick = () => detailImgFileInput.click();
            detailImgFileInput.onchange = (e) => {
                const file = e.target.files && e.target.files[0];
                uploadDetailImage(file, detailUploadImgBtn);
            };
        }

        if (detailImgUrlInput) {
            detailImgUrlInput.oninput = (e) => {
                if (modalImg && e.target.value.trim()) {
                    modalImg.src = e.target.value.trim();
                }
            };
        }

        function renderDetailPartRow(desc = "", cost = "") {
            if (!partsContainer) return;
            const row = document.createElement("div");
            row.className = "detail-part-row";
            row.style.cssText = "display: flex; gap: 6px; align-items: center;";
            const descInput = dashEl("input", {
                className: "detail-part-desc",
                style: "flex: 2; padding: 5px 8px; font-size: 12px; border: 1px solid var(--border); border-radius: 4px; background: var(--bg-card); color: var(--text);",
                attrs: { type: "text", placeholder: "Part description (e.g. New power supply)", required: "" },
            });
            descInput.value = desc;
            const costInput = dashEl("input", {
                className: "detail-part-cost",
                style: "flex: 1; padding: 5px 8px; font-size: 12px; border: 1px solid var(--border); border-radius: 4px; background: var(--bg-card); color: var(--text);",
                attrs: { type: "number", step: "0.01", min: "0", placeholder: "0.00", required: "" },
            });
            costInput.value = cost !== "" ? cost : "";
            const removeBtn = dashEl("button", {
                className: "btn btn--sm btn--danger detail-remove-part-btn",
                style: "padding: 3px 7px; font-size: 12px;",
                attrs: { type: "button" },
                text: "×",
            });
            row.appendChild(descInput);
            row.appendChild(costInput);
            row.appendChild(removeBtn);
            partsContainer.appendChild(row);
        }

        const existingParts = Array.isArray(listing.parts) ? listing.parts : [];
        existingParts.forEach(p => {
            const c = p.cost !== undefined ? p.cost : ((p.cost_cents || 0) / 100);
            renderDetailPartRow(p.description || p.name || "", c ? c.toFixed(2) : "");
        });

        function updateDetailCalculations() {
            const purchasePrice = parseFloat(purchaseInput?.value || 0);
            let partsTotal = 0;
            if (partsContainer) {
                partsContainer.querySelectorAll(".detail-part-cost").forEach(input => {
                    partsTotal += parseFloat(input.value || 0);
                });
            }
            // Postage the seller paid belongs in the investment total: it is money
            // out of pocket on this item, exactly like a part.
            const shippingCost = parseFloat(shippingInput?.value || 0);
            const totalCost = purchasePrice + partsTotal + shippingCost;
            const sellingPrice = parseFloat(sellingInput?.value || 0);

            // Once an item has SOLD, the listed price is not its revenue: the
            // marketplace has already paid out, net of its fee, and that payout is
            // what profit has to be measured against. Showing a list-price estimate
            // next to the payout gave two different answers for the same sale.
            const payout = (listing.net_payout_cents || 0) / 100;
            const sold = payout > 0;
            const revenue = sold ? payout : sellingPrice;

            const netProfit = revenue - totalCost;
            const margin = revenue > 0 ? ((netProfit / revenue) * 100).toFixed(1) : "0.0";

            if (totalCostVal) totalCostVal.textContent = `$${totalCost.toFixed(2)} CAD`;
            if (profitLabel) {
                profitLabel.textContent = sold ? "Actual Profit / Loss" : "Est. Net Profit";
            }
            if (netProfitVal) {
                const sign = netProfit > 0 ? "+" : (netProfit < 0 ? "−" : "");
                netProfitVal.textContent = `${sign}$${Math.abs(netProfit).toFixed(2)} CAD`;
                netProfitVal.style.color = netProfit >= 0 ? "var(--success)" : "var(--danger)";
            }
            if (marginVal) {
                marginVal.textContent = `(${margin}%)`;
            }
        }

        updateDetailCalculations();

        // "Got it free" records a deliberate $0 cost. The amount field is zeroed
        // and disabled so the two can never contradict each other; the profit
        // figures then update against a known-zero cost.
        function applyCostFreeState() {
            const free = !!(costFreeCb && costFreeCb.checked);
            if (purchaseInput) {
                if (free) purchaseInput.value = "0.00";
                purchaseInput.disabled = free;
            }
            updateDetailCalculations();
        }
        if (costFreeCb) {
            costFreeCb.addEventListener("change", applyCostFreeState);
            applyCostFreeState();
        }

        if (addPartBtn) {
            addPartBtn.onclick = () => {
                renderDetailPartRow("", "");
                updateDetailCalculations();
            };
        }

        if (partsContainer) {
            partsContainer.oninput = () => updateDetailCalculations();
            partsContainer.onclick = (e) => {
                if (e.target.closest(".detail-remove-part-btn")) {
                    e.target.closest(".detail-part-row").remove();
                    updateDetailCalculations();
                }
            };
        }

        if (purchaseInput) purchaseInput.oninput = () => updateDetailCalculations();
        if (sellingInput) sellingInput.oninput = () => updateDetailCalculations();

        if (saveCostBtn) {
            saveCostBtn.onclick = async () => {
                saveCostBtn.disabled = true;
                if (saveCostStatus) saveCostStatus.innerHTML = "<span style='color:var(--text-muted);'>Saving…</span>";

                const parts = [];
                if (partsContainer) {
                    partsContainer.querySelectorAll(".detail-part-row").forEach(row => {
                        const desc = (row.querySelector(".detail-part-desc")?.value || "").trim();
                        const cost = parseFloat(row.querySelector(".detail-part-cost")?.value || 0);
                        if (desc) {
                            parts.push({ description: desc, cost });
                        }
                    });
                }

                const purchasePrice = parseFloat(purchaseInput?.value || 0);
                const sellingPrice = parseFloat(sellingInput?.value || 0);
                const shippingCost = parseFloat(shippingInput?.value || 0);

                const checkedPlatforms = [];
                modalBody.querySelectorAll(".detail-platform-cb:checked").forEach(cb => {
                    checkedPlatforms.push(cb.value);
                });
                const imgUrl = (detailImgUrlInput?.value || "").trim();

                try {
                    const res = await fetch(`/api/listings/${listing.id}`, {
                        method: "PUT",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            purchase_price: purchasePrice,
                            cost_is_free: !!(costFreeCb && costFreeCb.checked),
                            shipping_cost: shippingCost,
                            price: sellingPrice,
                            parts: parts,
                            platforms: checkedPlatforms,
                            image_url: imgUrl,
                        }),
                    });
                    const resData = await res.json();
                    if (resData.ok && resData.listing) {
                        loadedListings[listing.id] = { ...listing, ...resData.listing };
                        Object.assign(listing, resData.listing);

                        // Refresh the card in the grid, then close the modal.
                        // Saving is a "done" action, so leaving the modal open
                        // just meant closing it by hand every time; the updated
                        // card behind it is the confirmation.
                        const card = document.querySelector(`.listing-card[data-id="${listing.id}"]`);
                        if (card) {
                            const newCardEl = buildCardElement(listing);
                            card.replaceWith(newCardEl);
                            newCardEl.addEventListener("click", () => openListingModal(listing));
                        }

                        loadStats();
                        closeModal();
                    } else {
                        if (saveCostStatus) saveCostStatus.innerHTML = `<span class='flash flash--error flash--inline'>✗ ${escapeHtml(resData.error || "Save failed")}</span>`;
                    }
                } catch (err) {
                    if (saveCostStatus) saveCostStatus.innerHTML = `<span class='flash flash--error flash--inline'>✗ ${escapeHtml(err.message)}</span>`;
                } finally {
                    saveCostBtn.disabled = false;
                }
            };
        }

        const teamSelect = document.getElementById("modal-team-dropdown");
        const statusSpan = document.getElementById("modal-team-status");
        const markSoldBtn = document.getElementById("modal-mark-sold-btn");
        const writeOffBtn = document.getElementById("modal-write-off-btn");
        const restoreBtn = document.getElementById("modal-restore-btn");
        const deleteBtn = document.getElementById("modal-delete-btn");

        if (teamSelect) {
            teamSelect.textContent = "";
            const sharedOpt = document.createElement("option");
            sharedOpt.value = "";
            sharedOpt.textContent = "Shared (No team)";
            teamSelect.appendChild(sharedOpt);
            loadedTeams.forEach(t => {
                const opt = document.createElement("option");
                opt.value = String(t.id);
                opt.textContent = t.name;
                if (listing.team_id === t.id) opt.selected = true;
                teamSelect.appendChild(opt);
            });
        }
        if (statusSpan) {
            statusSpan.textContent = "";
        }

        const isWrittenOff = listing.status === "written_off";
        const isSold = Boolean(listing.is_sold);

        if (markSoldBtn) {
            markSoldBtn.style.display = (isSold || isWrittenOff) ? "none" : "";
            markSoldBtn.onclick = async () => {
                try {
                    const res = await fetch(`/api/listings/${listing.id}/mark-sold`, { method: "POST" });
                    const resData = await res.json();
                    if (resData.ok) {
                        listing.is_sold = true;
                        listing.status = "sold";
                        closeModal();
                        loadListings();
                        loadStats();
                    }
                } catch (err) {
                    alert("Could not mark listing as sold: " + err.message);
                }
            };
        }

        if (writeOffBtn) {
            writeOffBtn.style.display = (isSold || isWrittenOff) ? "none" : "";
            writeOffBtn.onclick = async () => {
                const titleStr = listing.title || "this item";
                if (!confirm(`Write off "${titleStr}" as an inventory loss?\n\nThis marks it as unsellable and removes it from active inventory.`)) return;
                try {
                    const res = await fetch(`/api/listings/${listing.id}/write-off`, { method: "POST" });
                    const resData = await res.json();
                    if (resData.ok) {
                        listing.status = "written_off";
                        listing.is_sold = false;
                        closeModal();
                        loadListings();
                        loadStats();
                    } else {
                        alert("Could not write off listing: " + (resData.error || "Unknown error"));
                    }
                } catch (err) {
                    alert("Could not write off listing: " + err.message);
                }
            };
        }

        if (restoreBtn) {
            restoreBtn.style.display = isWrittenOff ? "" : "none";
            restoreBtn.onclick = async () => {
                const titleStr = listing.title || "this item";
                if (!confirm(`Restore "${titleStr}" back to active inventory?`)) return;
                try {
                    const res = await fetch(`/api/listings/${listing.id}/restore`, { method: "POST" });
                    const resData = await res.json();
                    if (resData.ok) {
                        listing.status = "active";
                        listing.is_sold = false;
                        closeModal();
                        loadListings();
                        loadStats();
                    } else {
                        alert("Could not restore listing: " + (resData.error || "Unknown error"));
                    }
                } catch (err) {
                    alert("Could not restore listing: " + err.message);
                }
            };
        }

        if (deleteBtn) {
            deleteBtn.onclick = async () => {
                if (!confirm(`Delete listing "${listing.title}"?`)) return;
                try {
                    const res = await fetch(`/api/listings/${listing.id}`, { method: "DELETE" });
                    const resData = await res.json();
                    if (resData.ok) {
                        closeModal();
                        loadListings();
                        loadStats();
                    }
                } catch (err) {
                    alert("Could not delete listing: " + err.message);
                }
            };
        }

        // Wire team change in modal
        if (teamSelect) {
            teamSelect.onchange = async (e) => {
                const newTeamId = e.target.value ? Number(e.target.value) : null;
                if (statusSpan) statusSpan.textContent = "Updating…";
                try {
                    const res = await fetch(`/api/listings/${listing.id}`, {
                        method: "PUT",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ team_id: newTeamId }),
                    });
                    const resData = await res.json();
                    if (resData.ok) {
                        listing.team_id = newTeamId;
                        const teamObj = loadedTeams.find(t => t.id === newTeamId);
                        listing.team_name = teamObj ? teamObj.name : "Shared";
                        if (statusSpan) statusSpan.textContent = "✓ Saved";
                        loadListings();
                        loadStats();
                    } else {
                        if (statusSpan) statusSpan.textContent = "✗ Error";
                    }
                } catch (err) {
                    if (statusSpan) statusSpan.textContent = "✗ Network error";
                }
            };
        }

        modalBackdrop.classList.add("is-open");
        modalBackdrop.setAttribute("aria-hidden", "false");
    }

    function closeModal() {
        if (!modalBackdrop) return;
        modalBackdrop.classList.remove("is-open");
        modalBackdrop.setAttribute("aria-hidden", "true");
    }

    if (modalCloseBtn) modalCloseBtn.addEventListener("click", closeModal);
    if (modalBackdrop) {
        modalBackdrop.addEventListener("click", (e) => {
            if (e.target === modalBackdrop) closeModal();
        });
    }

    // Enter in any editor field performs the same save as the Save button (which
    // closes the modal). Registered once, here, rather than inside
    // openListingModal: the handler is delegated, and openListingModal runs on
    // every open, so registering it there would stack duplicate listeners and
    // fire the save once per previous open.
    //
    // Textareas keep Enter for newlines, buttons keep their own Enter
    // activation, and an in-progress or IME-composing keypress is ignored.
    if (modalBody) {
        modalBody.addEventListener("keydown", (e) => {
            if (e.key !== "Enter" || e.shiftKey || e.isComposing) return;
            const el = e.target;
            if (!el) return;
            if (el.tagName !== "INPUT" && el.tagName !== "SELECT") return;
            const saveBtn = modalBody.querySelector(".detail-save-cost-btn");
            if (!saveBtn || saveBtn.disabled) return;
            e.preventDefault();
            saveBtn.click();
        });
    }

    // --- Manual Listing Modal ---
    const manualModal = document.getElementById("manual-listing-modal");
    const openManualBtn = document.getElementById("add-manual-listing-btn");
    const closeManualBtn = document.getElementById("close-manual-modal-btn");
    const cancelManualBtn = document.getElementById("cancel-manual-modal-btn");
    const manualForm = document.getElementById("manual-listing-form");
    const manualAddPartBtn = document.getElementById("manual-add-part-btn");
    const manualPartsContainer = document.getElementById("manual-parts-container");
    const manualTotalCostPreview = document.getElementById("manual-total-cost-preview");
    const manualProfitPreview = document.getElementById("manual-profit-preview");
    const manualPriceInput = document.getElementById("manual-price");
    const manualPurchasePriceInput = document.getElementById("manual-purchase-price");

    function updateManualCalculations() {
        const price = parseFloat(manualPriceInput?.value || 0);
        const purchasePrice = parseFloat(manualPurchasePriceInput?.value || 0);
        let partsTotal = 0;
        if (manualPartsContainer) {
            manualPartsContainer.querySelectorAll(".manual-part-cost").forEach(input => {
                partsTotal += parseFloat(input.value || 0);
            });
        }
        const totalCost = purchasePrice + partsTotal;
        const profit = price - totalCost;

        if (manualTotalCostPreview) manualTotalCostPreview.textContent = `$${totalCost.toFixed(2)} CAD`;
        if (manualProfitPreview) {
            manualProfitPreview.textContent = `${profit > 0 ? "+" : ""}$${profit.toFixed(2)} CAD`;
            manualProfitPreview.style.color = profit >= 0 ? "var(--success)" : "var(--danger)";
        }
    }

    if (manualAddPartBtn && manualPartsContainer) {
        manualAddPartBtn.addEventListener("click", () => {
            const row = document.createElement("div");
            row.className = "manual-part-row";
            row.style.cssText = "display: flex; gap: 8px; align-items: center;";
            row.innerHTML = `
                <input type="text" class="manual-part-desc" placeholder="Part description (e.g. New power supply)" style="flex: 2; padding: 6px 8px; font-size: 12px; border: 1px solid var(--border); border-radius: 4px;" required>
                <input type="number" step="0.01" min="0" class="manual-part-cost" placeholder="Cost ($ CAD)" style="flex: 1; padding: 6px 8px; font-size: 12px; border: 1px solid var(--border); border-radius: 4px;" required>
                <button type="button" class="btn btn--sm btn--danger manual-remove-part-btn" style="padding: 4px 8px; font-size: 13px;">&times;</button>
            `;
            manualPartsContainer.appendChild(row);
            updateManualCalculations();
        });

        manualPartsContainer.addEventListener("input", updateManualCalculations);
        manualPartsContainer.addEventListener("click", (e) => {
            if (e.target.closest(".manual-remove-part-btn")) {
                e.target.closest(".manual-part-row").remove();
                updateManualCalculations();
            }
        });
    }

    if (manualPriceInput) manualPriceInput.addEventListener("input", updateManualCalculations);
    if (manualPurchasePriceInput) manualPurchasePriceInput.addEventListener("input", updateManualCalculations);

    const manualCameraFileInput = document.getElementById("manual-camera-file");
    const manualTakePhotoBtn = document.getElementById("manual-take-photo-btn");
    const manualImageFileInput = document.getElementById("manual-image-file");
    const manualChooseFileBtn = document.getElementById("manual-choose-file-btn");
    const manualImageUrlInput = document.getElementById("manual-image-url");
    const manualImagePreviewWrap = document.getElementById("manual-image-preview-wrap");
    const manualImagePreview = document.getElementById("manual-image-preview");
    const manualImageRemoveBtn = document.getElementById("manual-image-remove-btn");
    const manualImageUploadStatus = document.getElementById("manual-image-upload-status");

    async function handleManualFileUpload(file) {
        if (!file) return;
        const MAX_BYTES = 15 * 1024 * 1024;
        if (file.size > MAX_BYTES) {
            if (manualImageUploadStatus) {
                manualImageUploadStatus.textContent =
                    `✗ Photo is ${(file.size / 1048576).toFixed(1)} MB, limit is 15 MB`;
            }
            return;
        }
        if (manualImageUploadStatus) manualImageUploadStatus.textContent = "Uploading image...";
        if (manualImagePreviewWrap) manualImagePreviewWrap.style.display = "flex";
        const formData = new FormData();
        formData.append("file", file);
        try {
            const res = await fetch("/api/upload", {
                method: "POST",
                body: formData,
            });
            // Split parsing from the request so a non-JSON error body reports
            // the HTTP status instead of a bare "Network error". A 500 there
            // was previously indistinguishable from the phone losing signal.
            let data = null;
            try {
                data = await res.json();
            } catch (_) {
                data = null;
            }
            if (data && data.ok && data.url) {
                if (manualImageUrlInput) manualImageUrlInput.value = data.url;
                if (manualImagePreview) manualImagePreview.src = data.url;
                if (manualImageUploadStatus) manualImageUploadStatus.textContent = "✓ Uploaded";
            } else if (data && data.error) {
                if (manualImageUploadStatus) manualImageUploadStatus.textContent = "✗ " + data.error;
            } else {
                if (manualImageUploadStatus) {
                    manualImageUploadStatus.textContent =
                        `✗ Upload failed (HTTP ${res.status})`;
                }
            }
        } catch (err) {
            if (manualImageUploadStatus) {
                manualImageUploadStatus.textContent = "✗ " + (err.message || "Request failed");
            }
        }
    }

    if (manualTakePhotoBtn && manualCameraFileInput) {
        manualTakePhotoBtn.addEventListener("click", () => manualCameraFileInput.click());
    }
    if (manualChooseFileBtn && manualImageFileInput) {
        manualChooseFileBtn.addEventListener("click", () => manualImageFileInput.click());
    }

    if (manualCameraFileInput) {
        manualCameraFileInput.addEventListener("change", (e) => {
            const file = e.target.files && e.target.files[0];
            handleManualFileUpload(file);
        });
    }

    if (manualImageFileInput) {
        manualImageFileInput.addEventListener("change", (e) => {
            const file = e.target.files && e.target.files[0];
            handleManualFileUpload(file);
        });
    }

    if (manualImageUrlInput) {
        manualImageUrlInput.addEventListener("input", () => {
            const url = manualImageUrlInput.value.trim();
            if (url) {
                if (manualImagePreview) manualImagePreview.src = url;
                if (manualImagePreviewWrap) manualImagePreviewWrap.style.display = "flex";
                if (manualImageUploadStatus) manualImageUploadStatus.textContent = "";
            } else {
                if (manualImagePreviewWrap) manualImagePreviewWrap.style.display = "none";
                if (manualImagePreview) manualImagePreview.src = "";
                if (manualImageUploadStatus) manualImageUploadStatus.textContent = "";
            }
        });
    }

    if (manualImageRemoveBtn) {
        manualImageRemoveBtn.addEventListener("click", () => {
            if (manualCameraFileInput) manualCameraFileInput.value = "";
            if (manualImageFileInput) manualImageFileInput.value = "";
            if (manualImageUrlInput) manualImageUrlInput.value = "";
            if (manualImagePreview) manualImagePreview.src = "";
            if (manualImagePreviewWrap) manualImagePreviewWrap.style.display = "none";
            if (manualImageUploadStatus) manualImageUploadStatus.textContent = "";
        });
    }

    function openManualModal() {
        if (!manualModal) return;
        manualModal.classList.add("is-open");
        manualModal.setAttribute("aria-hidden", "false");
        if (manualCameraFileInput) manualCameraFileInput.value = "";
        if (manualImageFileInput) manualImageFileInput.value = "";
        if (manualImageUrlInput) manualImageUrlInput.value = "";
        if (manualImagePreview) manualImagePreview.src = "";
        if (manualImagePreviewWrap) manualImagePreviewWrap.style.display = "none";
        if (manualImageUploadStatus) manualImageUploadStatus.textContent = "";
        setTimeout(() => {
            const titleInput = document.getElementById("manual-title");
            if (titleInput) titleInput.focus();
        }, 50);
    }

    function closeManualModal() {
        if (!manualModal) return;
        manualModal.classList.remove("is-open");
        manualModal.setAttribute("aria-hidden", "true");
    }

    if (openManualBtn) openManualBtn.addEventListener("click", openManualModal);
    if (closeManualBtn) closeManualBtn.addEventListener("click", closeManualModal);
    if (cancelManualBtn) cancelManualBtn.addEventListener("click", closeManualModal);
    if (manualModal) {
        manualModal.addEventListener("click", (e) => {
            if (e.target === manualModal) closeManualModal();
        });
    }

    if (manualForm) {
        manualForm.addEventListener("submit", async (e) => {
            e.preventDefault();
            const submitBtn = document.getElementById("save-manual-listing-btn");
            if (submitBtn) submitBtn.disabled = true;

            const parts = [];
            if (manualPartsContainer) {
                manualPartsContainer.querySelectorAll(".manual-part-row").forEach(row => {
                    const desc = (row.querySelector(".manual-part-desc")?.value || "").trim();
                    const cost = parseFloat(row.querySelector(".manual-part-cost")?.value || 0);
                    if (desc) {
                        parts.push({ description: desc, cost: cost });
                    }
                });
            }

            const checkedPlatforms = [];
            const platformCbs = document.querySelectorAll("#manual-platforms-grid .manual-platform-cb:checked");
            platformCbs.forEach(cb => {
                if (cb.value) checkedPlatforms.push(cb.value);
            });
            if (checkedPlatforms.length === 0) {
                const fallbackPlatform = document.getElementById("manual-platform")?.value || "local";
                checkedPlatforms.push(fallbackPlatform);
            }

            const imgUrl = (manualImageUrlInput?.value || "").trim() || null;

            const payload = {
                title: document.getElementById("manual-title").value.trim(),
                price: parseFloat(document.getElementById("manual-price").value || 0),
                purchase_price: parseFloat(document.getElementById("manual-purchase-price")?.value || 0),
                parts: parts,
                quantity: parseInt(document.getElementById("manual-quantity").value || 1),
                platform: checkedPlatforms[0],
                platforms: checkedPlatforms,
                image_url: imgUrl,
                status: document.getElementById("manual-status").value,
                sku: document.getElementById("manual-sku").value.trim(),
                team_id: document.getElementById("manual-team").value ? parseInt(document.getElementById("manual-team").value) : null,
                description: document.getElementById("manual-desc").value.trim(),
            };

            try {
                const res = await fetch("/api/listings/manual", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });
                const data = await res.json();
                if (data.ok) {
                    manualForm.reset();
                    if (manualPartsContainer) manualPartsContainer.innerHTML = "";
                    if (manualCameraFileInput) manualCameraFileInput.value = "";
                    if (manualImageFileInput) manualImageFileInput.value = "";
                    if (manualImageUrlInput) manualImageUrlInput.value = "";
                    if (manualImagePreview) manualImagePreview.src = "";
                    if (manualImagePreviewWrap) manualImagePreviewWrap.style.display = "none";
                    if (manualImageUploadStatus) manualImageUploadStatus.textContent = "";
                    document.querySelectorAll("#manual-platforms-grid .manual-platform-cb").forEach(cb => {
                        cb.checked = (cb.value === "local");
                    });
                    updateManualCalculations();
                    closeManualModal();
                    loadListings();
                    loadStats();
                } else {
                    alert("Could not save listing: " + (data.error || "Unknown error"));
                }
            } catch (err) {
                alert("Network error: " + err.message);
            } finally {
                if (submitBtn) submitBtn.disabled = false;
            }
        });
    }

    // --- Teams & Invites Modal ---
    const teamsModal = document.getElementById("teams-modal");
    const openTeamsBtn = document.getElementById("open-teams-modal-btn");
    const closeTeamsBtn = document.getElementById("close-teams-modal-btn");
    const closeTeamsFooterBtn = document.getElementById("close-teams-modal-footer-btn");
    const copyInviteBtn = document.getElementById("copy-invite-link-btn");
    const copyFeedback = document.getElementById("copy-feedback");
    const sendInviteBtn = document.getElementById("send-email-invite-btn");
    const inviteEmailInput = document.getElementById("invite-email-input");
    const inviteEmailStatus = document.getElementById("invite-email-status");
    const inviteTeamSelect = document.getElementById("invite-team-select");
    const openMailtoBtn = document.getElementById("open-mailto-link-btn");
    const copyEmailTemplateBtn = document.getElementById("copy-email-template-btn");
    const emailInviteActions = document.getElementById("email-invite-actions");
    const createTeamBtn = document.getElementById("dashboard-create-team-btn");
    const newTeamNameInput = document.getElementById("dashboard-new-team-name");
    const createTeamStatus = document.getElementById("dashboard-create-team-status");

    function openTeamsModal() {
        if (!teamsModal) return;
        teamsModal.classList.add("is-open");
        teamsModal.setAttribute("aria-hidden", "false");
        loadTeams();
    }

    function closeTeamsModal() {
        if (!teamsModal) return;
        teamsModal.classList.remove("is-open");
        teamsModal.setAttribute("aria-hidden", "true");
    }

    if (openTeamsBtn) openTeamsBtn.addEventListener("click", openTeamsModal);
    if (closeTeamsBtn) closeTeamsBtn.addEventListener("click", closeTeamsModal);
    if (closeTeamsFooterBtn) closeTeamsFooterBtn.addEventListener("click", closeTeamsModal);
    if (teamsModal) {
        teamsModal.addEventListener("click", (e) => {
            if (e.target === teamsModal) closeTeamsModal();
        });
    }

    async function copyToClipboard(text, feedbackEl) {
        try {
            await navigator.clipboard.writeText(text);
        } catch (e) {
            const ta = document.createElement("textarea");
            ta.value = text;
            document.body.appendChild(ta);
            ta.select();
            document.execCommand("copy");
            document.body.removeChild(ta);
        }
        if (feedbackEl) {
            feedbackEl.style.display = "inline-block";
            setTimeout(() => { feedbackEl.style.display = "none"; }, 2500);
        }
    }

    if (copyInviteBtn) {
        copyInviteBtn.addEventListener("click", () => {
            const urlInput = document.getElementById("share-invite-url");
            if (urlInput && urlInput.value) {
                copyToClipboard(urlInput.value, copyFeedback);
            }
        });
    }

    async function handleAddMember() {
        const email = (inviteEmailInput?.value || "").trim();
        if (!email) return;
        const selectedTeamId = inviteTeamSelect?.value ? Number(inviteTeamSelect.value) : null;
        const teamId = selectedTeamId || state.team || (loadedTeams[0] ? loadedTeams[0].id : null);
        if (!teamId) {
            if (inviteEmailStatus) inviteEmailStatus.innerHTML = "<span class='flash flash--error flash--inline'>Create or select a team first.</span>";
            return;
        }
        if (sendInviteBtn) sendInviteBtn.disabled = true;
        if (inviteEmailStatus) inviteEmailStatus.innerHTML = "<span style='color:var(--text-muted);'>Processing invitation…</span>";

        try {
            const res = await fetch(`/api/teams/${teamId}/members`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ email }),
            });
            const data = await res.json();
            if (data.ok) {
                const teamName = data.team_name || "the team";
                if (data.email_sent) {
                    if (inviteEmailStatus) inviteEmailStatus.innerHTML = `<span class='flash flash--success flash--inline'>✓ Added &amp; sent email invite to ${escapeHtml(email)}!</span>`;
                } else {
                    if (inviteEmailStatus) inviteEmailStatus.innerHTML = `<span class='flash flash--success flash--inline'>✓ Added ${escapeHtml(email)} to ${escapeHtml(teamName)}! Ready to share invite:</span>`;
                }

                if (emailInviteActions && openMailtoBtn && copyEmailTemplateBtn) {
                    emailInviteActions.style.display = "flex";
                    const subject = encodeURIComponent(data.invite_subject || `Invitation to join ${teamName}`);
                    const bodyText = data.invite_body || `Join our team on Marketplace Dashboard: ${data.invite_url}`;
                    openMailtoBtn.href = `mailto:${encodeURIComponent(email)}?subject=${subject}&body=${encodeURIComponent(bodyText)}`;

                    copyEmailTemplateBtn.onclick = () => {
                        copyToClipboard(bodyText, inviteEmailStatus);
                        if (inviteEmailStatus) {
                            inviteEmailStatus.innerHTML = `<span class='flash flash--success flash--inline'>✓ Copied invite message to clipboard!</span>`;
                        }
                    };
                }
                loadTeams();
            } else {
                if (inviteEmailStatus) inviteEmailStatus.innerHTML = `<span class='flash flash--error flash--inline'>✗ ${escapeHtml(data.error || "Failed to add")}</span>`;
            }
        } catch (err) {
            if (inviteEmailStatus) inviteEmailStatus.innerHTML = `<span class='flash flash--error flash--inline'>✗ ${escapeHtml(err.message)}</span>`;
        } finally {
            if (sendInviteBtn) sendInviteBtn.disabled = false;
        }
    }

    if (sendInviteBtn) sendInviteBtn.addEventListener("click", handleAddMember);
    if (inviteEmailInput) {
        inviteEmailInput.addEventListener("keydown", (e) => {
            if (e.key === "Enter") {
                e.preventDefault();
                handleAddMember();
            }
        });
    }

    async function handleCreateTeam() {
        const name = (newTeamNameInput?.value || "").trim();
        if (!name) return;
        try {
            const res = await fetch("/api/teams", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name }),
            });
            const data = await res.json();
            if (data.ok) {
                if (newTeamNameInput) newTeamNameInput.value = "";
                if (createTeamStatus) createTeamStatus.innerHTML = `<span class='flash flash--success flash--inline'>✓ Team "${escapeHtml(name)}" created!</span>`;
                await loadTeams();
                loadListings();
            } else {
                if (createTeamStatus) createTeamStatus.innerHTML = `<span class='flash flash--error flash--inline'>✗ ${escapeHtml(data.error || "Failed")}</span>`;
            }
        } catch (err) {
            if (createTeamStatus) createTeamStatus.innerHTML = `<span class='flash flash--error flash--inline'>✗ ${escapeHtml(err.message)}</span>`;
        }
    }

    if (createTeamBtn) createTeamBtn.addEventListener("click", handleCreateTeam);
    if (newTeamNameInput) {
        newTeamNameInput.addEventListener("keydown", (e) => {
            if (e.key === "Enter") {
                e.preventDefault();
                handleCreateTeam();
            }
        });
    }

    document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") {
            if (modalBackdrop && modalBackdrop.classList.contains("is-open")) closeModal();
            if (manualModal && manualModal.classList.contains("is-open")) closeManualModal();
            if (teamsModal && teamsModal.classList.contains("is-open")) closeTeamsModal();
        }
    });

    // Event: search input (debounced)
    let searchTimeout;
    document.getElementById("search-input").addEventListener("input", (e) => {
        clearTimeout(searchTimeout);
        searchTimeout = setTimeout(() => {
            state.search = e.target.value;
            state.page = 1;
            loadListings();
        }, 300);
    });

    // Event: platform filter
    document.getElementById("filter-platform").addEventListener("change", (e) => {
        state.platform = e.target.value;
        state.page = 1;
        loadListings();
    });

    // Event: team filter
    const teamFilterEl = document.getElementById("filter-team");
    if (teamFilterEl) {
        teamFilterEl.addEventListener("change", (e) => {
            state.team = e.target.value;
            state.page = 1;
            loadListings();
            loadStats();
        });
    }

    // Event: status filter
    document.getElementById("filter-status").addEventListener("change", (e) => {
        state.status = e.target.value;
        state.page = 1;
        loadListings();
    });

    // Event: "missing cost" filter
    const missingCostEl = document.getElementById("filter-missing-cost");
    if (missingCostEl) {
        missingCostEl.addEventListener("change", (e) => {
            state.missingCost = e.target.checked;
            state.page = 1;
            loadListings();
        });
    }

    // -- Grouping selection mode (button-based; drag-and-drop is a follow-up) --

    const groupModeBtn = document.getElementById("group-mode-btn");
    const groupActionBar = document.getElementById("group-action-bar");
    const groupSelectionCount = document.getElementById("group-selection-count");
    const groupConfirmBtn = document.getElementById("group-confirm-btn");
    const groupCancelBtn = document.getElementById("group-cancel-btn");

    function setGroupingMode(on) {
        state.groupingMode = !!on;
        if (!on) {
            state.selectedIds.clear();
        }
        updateGroupingUI();
        loadListings();
    }

    function updateGroupingUI() {
        const count = state.selectedIds.size;
        if (groupActionBar) {
            groupActionBar.style.display = state.groupingMode ? "flex" : "none";
        }
        if (groupModeBtn) {
            // Named for what it starts -- selecting -- rather than for one of the things
        // you can then do with the selection. It sets cost of goods now too, and a
        // button called "Group Listings" gives no hint of that.
        groupModeBtn.textContent = state.groupingMode
            ? "✕ Exit selection" : "☑️ Select listings";
            groupModeBtn.classList.toggle("is-active", state.groupingMode);
        }
        if (groupSelectionCount) {
            groupSelectionCount.textContent = `${count} selected`;
        }
        if (groupConfirmBtn) {
            groupConfirmBtn.disabled = count < 2;
        }
        bulkCostPreview();
    }

    // -- Bulk cost of goods ---------------------------------------------------
    //
    // Buying a box of books is the normal case, and entering the cost one listing at
    // a time is what makes that unbearable. Two modes, because both are real ways of
    // buying: thirty books at $2 each, or $60 paid for the lot and divided.
    //
    // The running preview is the important part. For the dividing case the per-book
    // figure is what the seller is actually agreeing to, and seeing it before it is
    // applied beats discovering it in the profit column afterwards.

    let bulkCostMode = "each";

    function bulkCostEls() {
        return {
            amount: document.getElementById("bulk-cost-amount"),
            apply: document.getElementById("bulk-cost-apply"),
            preview: document.getElementById("bulk-cost-preview"),
            msg: document.getElementById("bulk-cost-msg"),
            each: document.getElementById("bulk-cost-mode-each"),
            total: document.getElementById("bulk-cost-mode-total"),
        };
    }

    function money(cents) {
        return "$" + (cents / 100).toFixed(2);
    }

    function bulkCostPreview() {
        const el = bulkCostEls();
        const count = state.selectedIds.size;
        const typed = el.amount ? parseFloat(el.amount.value) : NaN;
        // Negative and absent are both "nothing to do yet", not an error state.
        const usable = !isNaN(typed) && typed >= 0;

        if (el.each) el.each.classList.toggle("is-active", bulkCostMode === "each");
        if (el.total) el.total.classList.toggle("is-active", bulkCostMode === "total");

        if (el.apply) {
            el.apply.disabled = count < 1 || !usable;
            el.apply.textContent = count === 1 ? "Set cost" : `Set cost on ${count}`;
        }
        if (!el.preview) return;

        if (!count) {
            el.preview.textContent = "Select listings above, then set a cost.";
            return;
        }
        if (!usable) {
            el.preview.textContent = "";
            return;
        }
        if (bulkCostMode === "each") {
            const cents = Math.round(typed * 100);
            el.preview.textContent =
                `${count} \u00d7 ${money(cents)} = ${money(cents * count)} in total`;
        } else {
            // Mirrors the server's rounding exactly, so the figure promised here is
            // the figure that lands on the cards.
            const each = Math.round(Math.round(typed * 100) / count);
            el.preview.textContent = count === 1
                ? `${money(Math.round(typed * 100))} on the one listing`
                : `${money(Math.round(typed * 100))} \u00f7 ${count} = ${money(each)} each`;
        }
    }

    function setBulkCostMessage(text, isError) {
        const el = bulkCostEls();
        if (!el.msg) return;
        el.msg.textContent = text || "";
        el.msg.className = "bulk-cost-msg" + (text
            ? (isError ? " is-error" : " is-ok") : "");
    }

    async function applyBulkCost() {
        const el = bulkCostEls();
        const count = state.selectedIds.size;
        const typed = el.amount ? parseFloat(el.amount.value) : NaN;
        if (!count || isNaN(typed) || typed < 0) return;

        const btn = el.apply;
        const original = btn ? btn.textContent : "";
        if (btn) { btn.disabled = true; btn.textContent = "Applying\u2026"; }
        setBulkCostMessage("");

        try {
            const res = await fetch("/api/listings/bulk-cost", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    listing_ids: Array.from(state.selectedIds),
                    mode: bulkCostMode,
                    amount: typed,
                }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok || !data.ok) {
                throw new Error(data.error || `Could not set the cost (HTTP ${res.status})`);
            }
            setBulkCostMessage(
                `${data.updated} listing${data.updated === 1 ? "" : "s"} set to `
                + `${money(data.per_listing_cents)} each.`, false);
            // The cards carry the old cost until they are reloaded.
            loadListings();
        } catch (err) {
            setBulkCostMessage(err.message, true);
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = original; }
            bulkCostPreview();
        }
    }

    (function wireBulkCost() {
        const el = bulkCostEls();
        ["each", "total"].forEach((mode) => {
            const btn = document.getElementById(`bulk-cost-mode-${mode}`);
            if (btn) {
                btn.addEventListener("click", () => {
                    bulkCostMode = mode;
                    bulkCostPreview();
                });
            }
        });
        if (el.amount) {
            el.amount.addEventListener("input", bulkCostPreview);
            // Enter applies, which is what a number field invites.
            el.amount.addEventListener("keydown", (event) => {
                if (event.key === "Enter") { event.preventDefault(); applyBulkCost(); }
            });
        }
        if (el.apply) el.apply.addEventListener("click", applyBulkCost);
    })();

    function toggleGroupSelection(id, card) {
        if (state.selectedIds.has(id)) {
            state.selectedIds.delete(id);
        } else {
            state.selectedIds.add(id);
        }
        if (card) {
            card.classList.toggle("listing-card--selected", state.selectedIds.has(id));
        }
        updateGroupingUI();
    }

    if (groupModeBtn) {
        groupModeBtn.addEventListener("click", () => setGroupingMode(!state.groupingMode));
    }
    if (groupCancelBtn) {
        groupCancelBtn.addEventListener("click", () => setGroupingMode(false));
    }

    // Shared: group a set of listing ids, returning true on success. Used by the
    // button flow and by drag-and-drop so the request logic lives in one place.
    async function groupListingsByIds(ids) {
        try {
            const res = await fetch("/api/listings/group", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ listing_ids: ids }),
            });
            const data = await res.json();
            if (!res.ok || !data.ok) {
                throw new Error(data.error || "Grouping failed");
            }
            return true;
        } catch (err) {
            alert("Could not group listings: " + err.message);
            return false;
        }
    }

    if (groupConfirmBtn) {
        groupConfirmBtn.addEventListener("click", async () => {
            const ids = [...state.selectedIds];
            if (ids.length < 2) return;
            groupConfirmBtn.disabled = true;
            const ok = await groupListingsByIds(ids);
            groupConfirmBtn.disabled = false;
            if (ok) {
                setGroupingMode(false);
                loadStats();
            }
        });
    }

    // Drag one listing card onto another to group them. Mouse drags start after a
    // small movement; touch requires a 400ms hold first so a normal scroll swipe
    // is not mistaken for a drag (touch-action: pan-y keeps vertical scroll).
    function initDragToGroup(gridEl) {
        let drag = null;

        function reset() {
            if (!drag) return;
            if (drag.longPressTimer) clearTimeout(drag.longPressTimer);
            if (drag.ghost && drag.ghost.parentNode) drag.ghost.parentNode.removeChild(drag.ghost);
            if (drag.sourceCard) drag.sourceCard.classList.remove("listing-card--dragging");
            if (drag.targetCard) drag.targetCard.classList.remove("listing-card--drop-target");
            drag = null;
        }

        function cardAt(x, y) {
            const el = document.elementFromPoint(x, y);
            return el && el.closest ? el.closest(".listing-card") : null;
        }

        gridEl.addEventListener("pointerdown", function (e) {
            if (state.groupingMode) return;              // button mode owns taps
            if (e.pointerType === "mouse" && e.button !== 0) return;
            const card = e.target.closest ? e.target.closest(".listing-card") : null;
            if (!card) return;

            drag = {
                pointerId: e.pointerId,
                sourceCard: card,
                sourceId: Number(card.dataset.id),
                startX: e.clientX,
                startY: e.clientY,
                armed: e.pointerType !== "touch",
                dragging: false,
                ghost: null,
                targetCard: null,
                longPressTimer: null,
            };

            if (e.pointerType === "touch") {
                drag.longPressTimer = setTimeout(function () {
                    if (drag) drag.armed = true;
                }, 400);
            }
        });

        function beginDrag(e) {
            if (!drag) return;
            drag.dragging = true;
            drag.sourceCard.classList.add("listing-card--dragging");

            // A mini-card ghost — thumbnail, title and price — so it is obvious
            // which item is being dragged, not just a bare text label.
            const ghost = document.createElement("div");
            ghost.className = "drag-ghost";

            const imgEl = drag.sourceCard.querySelector(".card-image img");
            if (imgEl && imgEl.src) {
                const img = document.createElement("img");
                img.className = "drag-ghost-img";
                img.src = imgEl.src;
                img.alt = "";
                ghost.appendChild(img);
            }

            const body = document.createElement("div");
            body.className = "drag-ghost-body";

            const titleEl = drag.sourceCard.querySelector(".card-title");
            const title = document.createElement("div");
            title.className = "drag-ghost-title";
            title.textContent = titleEl ? titleEl.textContent : "Listing";
            body.appendChild(title);

            const priceEl = drag.sourceCard.querySelector(".card-price");
            if (priceEl && priceEl.textContent) {
                const price = document.createElement("div");
                price.className = "drag-ghost-price";
                price.textContent = priceEl.textContent;
                body.appendChild(price);
            }

            ghost.appendChild(body);
            document.body.appendChild(ghost);
            drag.ghost = ghost;

            try { drag.sourceCard.setPointerCapture(e.pointerId); } catch (err) {}
        }

        function moveGhost(e) {
            if (drag && drag.ghost) {
                drag.ghost.style.left = (e.clientX + 14) + "px";
                drag.ghost.style.top = (e.clientY + 14) + "px";
            }
        }

        gridEl.addEventListener("pointermove", function (e) {
            if (!drag || e.pointerId !== drag.pointerId) return;
            const dist = Math.hypot(e.clientX - drag.startX, e.clientY - drag.startY);

            if (!drag.dragging) {
                // A touch that moves before the hold elapses is a scroll, not a drag.
                if (e.pointerType === "touch" && !drag.armed && dist > 12) {
                    reset();
                    return;
                }
                if (drag.armed && dist > 8) beginDrag(e);
                if (!drag.dragging) return;
            }

            moveGhost(e);

            const card = cardAt(e.clientX, e.clientY);
            const target = card && card !== drag.sourceCard ? card : null;
            if (target !== drag.targetCard) {
                if (drag.targetCard) drag.targetCard.classList.remove("listing-card--drop-target");
                drag.targetCard = target;
                if (target) target.classList.add("listing-card--drop-target");
            }
        });

        function finish(e) {
            if (!drag || e.pointerId !== drag.pointerId) return;
            const sourceId = drag.sourceId;
            const targetId = drag.targetCard ? Number(drag.targetCard.dataset.id) : null;
            const wasDragging = drag.dragging;
            reset();
            if (wasDragging && targetId && targetId !== sourceId) {
                suppressCardClick = true;
                groupListingsByIds([sourceId, targetId]).then(function (ok) {
                    if (ok) {
                        loadListings();
                        loadStats();
                    }
                });
            }
        }

        gridEl.addEventListener("pointerup", finish);
        gridEl.addEventListener("pointercancel", reset);
        // Safety net: the native HTML5 image drag (which would otherwise hijack
        // a drag that starts on the thumbnail) is suppressed grid-wide.
        gridEl.addEventListener("dragstart", function (e) {
            e.preventDefault();
        });
    }

    initDragToGroup(grid);

    // Event: refresh button
    document.getElementById("refresh-btn").addEventListener("click", () => {
        loadListings();
        loadStats();
    });

    // Event: sync every connected marketplace at once.
    //
    // The server does the work; this only reports it. The button borrows its own
    // label as the progress indicator because a sync of two marketplaces can run
    // Mobile UI controls: collapsible metrics & filter drawer
    const mobileMetricsToggle = document.getElementById("mobile-metrics-toggle");
    const metricsCollapsible = document.getElementById("metrics-collapsible");
    if (mobileMetricsToggle && metricsCollapsible) {
        if (window.innerWidth <= 767) {
            metricsCollapsible.classList.add("is-collapsed");
            mobileMetricsToggle.setAttribute("aria-expanded", "false");
            const span = mobileMetricsToggle.querySelector("span");
            if (span) span.textContent = "More Stats & Chart";
        }
        mobileMetricsToggle.addEventListener("click", () => {
            const collapsed = metricsCollapsible.classList.toggle("is-collapsed");
            mobileMetricsToggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
            const span = mobileMetricsToggle.querySelector("span");
            if (span) span.textContent = collapsed ? "More Stats & Chart" : "Hide Charts";
        });
    }

    const mobileFiltersToggle = document.getElementById("mobile-filters-toggle");
    const toolbarFiltersCollapse = document.getElementById("toolbar-filters-collapse");
    if (mobileFiltersToggle && toolbarFiltersCollapse) {
        mobileFiltersToggle.addEventListener("click", () => {
            const open = toolbarFiltersCollapse.classList.toggle("is-open");
            mobileFiltersToggle.classList.toggle("is-open", open);
            mobileFiltersToggle.setAttribute("aria-expanded", open ? "true" : "false");
        });
    }

    const syncWarningBanner = document.getElementById("sync-warning-banner");
    const syncWarningText = document.getElementById("sync-warning-text");
    const syncWarningClose = document.getElementById("sync-warning-close");
    if (syncWarningClose && syncWarningBanner) {
        syncWarningClose.addEventListener("click", () => {
            syncWarningBanner.setAttribute("hidden", "");
        });
    }

    // for tens of seconds, and a button that looks idle while the request is in
    // flight invites a second click that starts a second sync.
    const syncAllBtn = document.getElementById("sync-all-btn");
    const syncProgressCard = document.getElementById("sync-progress-card");
    const syncProgressStage = document.getElementById("sync-progress-stage");
    const syncProgressElapsed = document.getElementById("sync-progress-elapsed");
    const syncProgressFill = document.getElementById("sync-progress-fill");
    if (syncAllBtn) {
        const labelEl = syncAllBtn.querySelector("span") || syncAllBtn;
        const iconEl = syncAllBtn.querySelector("svg");
        const idleLabel = labelEl.textContent;
        let restoreTimer = null;
        let progressInterval = null;
        let hideProgressTimer = null;

        const formatElapsed = (sec) => {
            const m = Math.floor(sec / 60);
            const s = sec % 60;
            return `${m}:${s < 10 ? "0" : ""}${s}`;
        };

        let serverStage = "";
        let serverPercent = 8;

        const startProgress = () => {
            if (!syncProgressCard) return;
            if (hideProgressTimer) clearTimeout(hideProgressTimer);
            const startedAt = Date.now();
            serverStage = "Starting marketplace sync…";
            serverPercent = 8;
            syncProgressCard.classList.remove("is-done");
            syncProgressCard.removeAttribute("hidden");
            if (syncProgressStage) syncProgressStage.textContent = serverStage;
            if (syncProgressElapsed) syncProgressElapsed.textContent = "0:00";
            if (syncProgressFill) syncProgressFill.style.width = "8%";

            progressInterval = setInterval(() => {
                const sec = Math.floor((Date.now() - startedAt) / 1000);
                if (syncProgressElapsed) syncProgressElapsed.textContent = formatElapsed(sec);
                const creep = Math.min(94, Math.round(serverPercent + (94 - serverPercent) * (1 - Math.exp(-sec / 70))));
                if (syncProgressFill) syncProgressFill.style.width = `${Math.max(serverPercent, creep)}%`;
                if (syncProgressStage && serverStage) syncProgressStage.textContent = serverStage;
            }, 1000);
        };

        const pollSyncJob = async (jobId) => {
            while (true) {
                await new Promise((r) => setTimeout(r, 2000));
                const pollRes = await fetch(`/api/accounts/sync-jobs/${encodeURIComponent(jobId)}`);
                const pollData = await pollRes.json().catch(() => ({}));
                if (!pollRes.ok) {
                    throw new Error(pollData.error || `HTTP ${pollRes.status}`);
                }
                if (pollData.stage) serverStage = pollData.stage;
                if (typeof pollData.percent === "number") serverPercent = Math.max(serverPercent, pollData.percent);
                if (syncProgressStage && serverStage) syncProgressStage.textContent = serverStage;
                if (pollData.status === "done") {
                    return pollData.result || {};
                }
                if (pollData.status === "error") {
                    throw new Error(pollData.error || "Background sync failed");
                }
            }
        };

        const finishProgress = (summaryText, ok) => {
            if (progressInterval) {
                clearInterval(progressInterval);
                progressInterval = null;
            }
            if (!syncProgressCard) return;
            if (!ok) {
                syncProgressCard.setAttribute("hidden", "");
                return;
            }
            syncProgressCard.classList.add("is-done");
            if (syncProgressFill) syncProgressFill.style.width = "100%";
            if (syncProgressStage) syncProgressStage.textContent = summaryText;
            hideProgressTimer = setTimeout(() => {
                syncProgressCard.setAttribute("hidden", "");
            }, 6000);
        };

        const setLabel = (text, ms) => {
            labelEl.textContent = text;
            if (restoreTimer) {
                clearTimeout(restoreTimer);
            }
            if (ms) {
                restoreTimer = setTimeout(() => {
                    labelEl.textContent = idleLabel;
                }, ms);
            }
        };

        syncAllBtn.addEventListener("click", async () => {
            if (syncAllBtn.disabled) {
                return; // One run at a time.
            }
            syncAllBtn.disabled = true;
            if (iconEl) iconEl.classList.add("sync-spin");
            setLabel("Syncing…");
            startProgress();

            try {
                const startRes = await fetch("/api/accounts/sync-all/start", { method: "POST" });
                const startData = await startRes.json().catch(() => ({}));

                if (!startRes.ok || !startData.job_id) {
                    setLabel("Sync failed", 6000);
                    finishProgress("", false);
                    if (syncWarningBanner && syncWarningText) {
                        syncWarningBanner.classList.add("sync-warning-banner--error");
                        syncWarningText.innerHTML =
                            `<strong>Sync failed:</strong> ${escapeHtml(startData.error || `HTTP ${startRes.status}`)} ` +
                            `<a href="/marketplace-settings">Check My Accounts &rarr;</a>`;
                        syncWarningBanner.removeAttribute("hidden");
                    }
                    console.warn("Sync all start failed:", startData.error || startRes.status);
                } else {
                    const data = await pollSyncJob(startData.job_id);
                    const results = data.results || {};
                    const fetched = Object.values(results).reduce(
                        (sum, r) => sum + (r.listings_fetched || 0), 0);
                    const added = Object.values(results).reduce(
                        (sum, r) => sum + (r.listings_added || 0), 0);
                    const salesChecked = Object.values(results).reduce(
                        (sum, r) => sum + ((r.sales || {}).fetched || 0), 0);
                    const sales = Object.values(results).reduce(
                        (sum, r) => sum + ((r.sales || {}).created || 0), 0);
                    const failed = (data.failed || []).length;

                    // Collect both hard errors and connector warnings
                    const errorLines = [];
                    const warningLines = [];
                    Object.entries(results).forEach(([plat, r]) => {
                        const label = plat.toUpperCase();
                        if (r && Array.isArray(r.errors) && r.errors.length) {
                            errorLines.push(`${label}: ${r.errors.join("; ")}`);
                        } else if (r && r.error) {
                            errorLines.push(`${label}: ${r.error}`);
                        }
                        if (r && r.sales && r.sales.supported && !r.sales.success && r.sales.error) {
                            errorLines.push(`${label} sales: ${r.sales.error}`);
                        }
                        const wList = (r && r.sales && r.sales.warnings) || [];
                        wList.forEach(w => warningLines.push(`${label}: ${w}`));
                    });

                    if (syncWarningBanner && syncWarningText) {
                        if (errorLines.length) {
                            syncWarningBanner.classList.add("sync-warning-banner--error");
                            const allMsgs = errorLines.concat(warningLines).map(escapeHtml).join("<br>");
                            syncWarningText.innerHTML =
                                `<strong>Sync error:</strong><br>${allMsgs}<br>` +
                                `<a href="/marketplace-settings">Fix in My Accounts &rarr;</a>`;
                            syncWarningBanner.removeAttribute("hidden");
                        } else if (warningLines.length) {
                            syncWarningBanner.classList.remove("sync-warning-banner--error");
                            syncWarningText.innerHTML =
                                `${warningLines.map(escapeHtml).join("<br>")} ` +
                                `<a href="/marketplace-settings">Open My Accounts &rarr;</a>`;
                            syncWarningBanner.removeAttribute("hidden");
                        } else {
                            syncWarningBanner.setAttribute("hidden", "");
                        }
                    }

                    if (failed || errorLines.length) {
                        setLabel(`${failed || errorLines.length} sync error`, 8000);
                        finishProgress("", false);
                        console.warn("Sync all partial:", data.results);
                    } else {
                        const parts = [];
                        if (added) parts.push(`${added} new`);
                        if (sales) parts.push(`${sales} sold`);
                        setLabel(parts.length ? `Synced: ${parts.join(", ")}` : "Up to date", 5000);
                        finishProgress(
                            `Sync complete — ${fetched} active listings & ${salesChecked} sales checked.`,
                            true
                        );
                    }
                }

                // Whatever happened, show what is actually stored now.
                loadListings();
                loadStats();
            } catch (e) {
                setLabel("Sync failed", 6000);
                finishProgress("", false);
                if (syncWarningBanner && syncWarningText) {
                    syncWarningBanner.classList.add("sync-warning-banner--error");
                    syncWarningText.innerHTML =
                        `<strong>Sync failed:</strong> ${escapeHtml(e.message || "Network error")} ` +
                        `<a href="/marketplace-settings">Open My Accounts &rarr;</a>`;
                    syncWarningBanner.removeAttribute("hidden");
                }
                console.warn("Sync all errored:", e);
            } finally {
                syncAllBtn.disabled = false;
                if (iconEl) iconEl.classList.remove("sync-spin");
            }
        });
    }

    // Event: pagination
    if (prevBtn) {
        prevBtn.addEventListener("click", () => {
            if (state.page > 1) {
                state.page--;
                loadListings();
            }
        });
    }
    if (nextBtn) {
        nextBtn.addEventListener("click", () => {
            const totalPages = Math.max(1, Math.ceil(state.total / state.pageSize));
            if (state.page < totalPages) {
                state.page++;
                loadListings();
            }
        });
    }

    // Publish the closures the view code outside this handler needs. Done here,
    // after the declarations, so the functions keep their names and hoisting.
    dashboardActions.loadListings = loadListings;
    dashboardActions.openListingModal = openListingModal;
    dashboardActions.toggleGroupSelection = toggleGroupSelection;

    // Initial load
    loadStats();
    loadTeams();
    loadListings();
});

function hasPlatform(listing, p) {
    if (Array.isArray(listing.platforms) && listing.platforms.length > 0) {
        return listing.platforms.includes(p);
    }
    return (listing.platform || '').toLowerCase() === p.toLowerCase();
}

function dashEl(tag, opts, ...children) {
    const node = document.createElement(tag);
    if (opts) {
        if (opts.className) node.className = opts.className;
        if (opts.style) node.style.cssText = opts.style;
        if (opts.text !== undefined && opts.text !== null) node.textContent = String(opts.text);
        if (opts.attrs) {
            Object.keys(opts.attrs).forEach(k => node.setAttribute(k, String(opts.attrs[k])));
        }
        if (opts.dataset) {
            Object.keys(opts.dataset).forEach(k => { node.dataset[k] = String(opts.dataset[k]); });
        }
    }
    children.forEach(child => {
        if (child === null || child === undefined || child === false) return;
        node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    });
    return node;
}

const PLATFORM_ICON_SPECS = {
    ebay: ["eBay", "#e53238"],
    etsy: ["Etsy", "#F56400"],
    poshmark: ["Poshmark", "#8E1A34"],
    amazon: ["Amazon", "#FF9900"],
    local: ["Local", "#10b981"],
    facebook: ["FB Market", "#1877F2"],
    craigslist: ["Craigslist", "#795548"],
};

function appendPlatformBadgeNodes(container, platforms, fallback) {
    const list = (Array.isArray(platforms) && platforms.length > 0) ? platforms : (fallback ? [fallback] : ["local"]);
    list.forEach(p => {
        const spec = PLATFORM_ICON_SPECS[(p || "").toLowerCase()];
        if (spec) {
            container.appendChild(dashEl("span", {
                className: "platform-icon",
                style: `color:${spec[1]};font-weight:bold`,
                text: spec[0],
            }));
        } else {
            container.appendChild(dashEl("span", { className: "platform-icon", text: p || "" }));
        }
    });
}

function buildEngagementMetricNodes(listing) {
    const p = (listing.platform || "").toLowerCase();
    const makeItem = (label, value) => dashEl(
        "div",
        { className: "modal-detail-item" },
        dashEl("span", { className: "modal-detail-label", text: label }),
        dashEl("span", { className: "modal-detail-value", text: String(value ?? 0) })
    );
    if (p === "etsy") {
        return [makeItem("Views", listing.views_count), makeItem("Favorites", listing.favorites_count)];
    }
    if (p === "ebay") {
        return [makeItem("Watchers", listing.watchers_count)];
    }
    return [makeItem("Views", listing.views_count)];
}

function buildSaleEconomicsEl(listing) {
    const payout = listing.net_payout_cents || 0;
    if (!payout && !listing.is_sold) return null;
    const money = (cents) => `$${((cents || 0) / 100).toFixed(2)}`;
    const priceCents = listing.price_cents || 0;
    const origCents = listing.original_price_cents || 0;
    const discountCents = listing.discount_cents || 0;
    const fees = listing.fees_cents || 0;
    const adFees = listing.ad_fees_cents || 0;
    const charged = listing.shipping_charged_cents || 0;
    const cogs = (listing.purchase_price_cents || 0) + (listing.parts_cost_cents || 0);
    const postage = listing.shipping_cost_cents || 0;
    const refund = listing.refund_cents || 0;
    const revenue = payout || priceCents;
    const profit = revenue - cogs - postage - adFees - refund;
    const margin = priceCents > 0 ? Math.round((profit / priceCents) * 1000) / 10 : 0;
    const color = profit >= 0 ? "var(--success)" : "var(--danger)";
    const discPct = origCents > 0 && discountCents > 0
        ? Math.round((discountCents / origCents) * 100) : 0;
    const postagePending = !postage && (listing.platform === "ebay" || charged > 0) && listing.is_sold;

    const card = dashEl("div", { className: "econ-card detail-sale-economics" });
    const head = dashEl("div", { className: "econ-card__head" });
    const title = dashEl("span", { className: "econ-card__title" }, "Sale Economics Breakdown");
    if (listing.economics_manual_override) {
        title.appendChild(document.createTextNode(" "));
        title.appendChild(dashEl("span", { className: "econ-badge--manual", text: "Manual Override" }));
    }
    head.appendChild(title);
    head.appendChild(dashEl("button", {
        className: "btn btn--sm btn--outline detail-econ-edit-toggle",
        attrs: { type: "button" },
        text: "Edit Sale Numbers",
    }));
    card.appendChild(head);

    const wf = dashEl("div", { className: "econ-waterfall" });
    const addRow = (mod, label, value, valueStyle) => {
        const cls = mod ? `econ-row ${mod}` : "econ-row";
        wf.appendChild(dashEl(
            "div",
            { className: cls },
            dashEl("span", { text: label }),
            dashEl("strong", { style: valueStyle || "", text: value })
        ));
    };
    if (origCents > 0 && discountCents > 0) {
        addRow("econ-row--sub", "Original List Price", money(origCents));
        addRow("econ-row--disc", `Discount / Offer Applied${discPct ? ` (${discPct}% off)` : ""}`, `−${money(discountCents)}`);
    }
    addRow("", "Actual Sale Price", money(priceCents));
    if (charged > 0) addRow("econ-row--sub", "+ Buyer Shipping Paid", `+${money(charged)}`);
    if (fees > 0) addRow("econ-row--neg", "− Marketplace Fees", `−${money(fees)}`);
    if (payout > 0) addRow("", "= Net Marketplace Payout", money(payout));
    if (adFees > 0) addRow("econ-row--neg", "− Promoted Listing / Ad Fees", `−${money(adFees)}`);
    if (postage > 0) {
        addRow("econ-row--neg", "− Postage / Label Paid", `−${money(postage)}`);
    } else if (postagePending) {
        addRow("econ-row--disc", "− Postage / Label Paid", "Pending from eBay · postpaid");
    }
    if (cogs > 0) addRow("econ-row--neg", "− Cost of Goods & Parts", `−${money(cogs)}`);
    if (refund > 0) addRow("econ-row--neg", "− Refund Issued", `−${money(refund)}`);
    addRow(
        "econ-row--total",
        `${profit >= 0 ? "True Net Profit" : "True Net Loss"} (${margin}%)`,
        `${profit >= 0 ? "+" : "−"}${money(Math.abs(profit))}`,
        `color:${color}`
    );
    card.appendChild(wf);

    const panel = dashEl("div", { className: "econ-edit-panel", attrs: { hidden: "" } });
    const grid = dashEl("div", { className: "econ-edit-grid" });
    [
        ["Discount ($)", "econ-input-discount", discountCents],
        ["Marketplace Fees ($)", "econ-input-fees", fees],
        ["Ad / Promoted Fees ($)", "econ-input-ad-fees", adFees],
        ["Buyer Shipping ($)", "econ-input-ship-charged", charged],
        ["Seller Postage Paid ($)", "econ-input-ship-cost", postage],
        ["Net Payout ($)", "econ-input-payout", payout],
        ["Refund Issued ($)", "econ-input-refund", refund],
    ].forEach(([label, cls, cents]) => {
        const inp = dashEl("input", { className: cls, attrs: { type: "number", step: "0.01", min: "0" } });
        inp.value = (cents / 100).toFixed(2);
        grid.appendChild(dashEl("div", { className: "econ-field" }, dashEl("label", { text: label }), inp));
    });
    panel.appendChild(grid);

    const actions = dashEl("div", { className: "modal-action-group", style: "justify-content: flex-end;" });
    if (listing.economics_manual_override) {
        actions.appendChild(dashEl("button", {
            className: "btn btn--sm btn--outline detail-econ-reset-btn",
            attrs: { type: "button" },
            text: "Re-enable Auto Sync",
        }));
    }
    actions.appendChild(dashEl("button", {
        className: "btn btn--sm btn--primary detail-econ-save-btn",
        attrs: { type: "button" },
        text: "Save Sale Numbers",
    }));
    panel.appendChild(actions);
    card.appendChild(panel);
    return card;
}

function buildPlatformChipNodes(listing, checkboxClass, nameAttr) {
    const options = [
        ["ebay", "eBay", "#e53238"],
        ["etsy", "Etsy", "#F56400"],
        ["facebook", "FB Marketplace", "#1877F2"],
        ["local", "Local / In-Person", "#10b981"],
        ["poshmark", "Poshmark", "#8E1A34"],
        ["amazon", "Amazon", "#FF9900"],
        ["craigslist", "Craigslist / Kijiji", "#795548"],
    ];
    return options.map(([value, label, color]) => {
        const attrs = { type: "checkbox" };
        if (nameAttr) attrs.name = nameAttr;
        const cb = dashEl("input", { className: checkboxClass, attrs });
        cb.value = value;
        cb.checked = hasPlatform(listing, value);
        return dashEl(
            "label",
            { className: "platform-chip" },
            cb,
            dashEl("span", { className: "platform-chip-label", style: `color:${color}`, text: label }),
            dashEl("span", { className: "platform-chip-check", text: "✓" })
        );
    });
}

function buildGroupSectionEl(listing) {
    const summary = listing.group_summary;
    if (!summary || !summary.members || summary.members.length < 2) return null;

    const section = dashEl("div", {
        className: "modal-group-section",
        style: "margin-bottom: 14px; padding: 12px 14px; background: var(--bg); border: 1px solid var(--accent); border-radius: var(--radius);",
    });
    const header = dashEl("div", {
        style: "display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;",
    });
    header.appendChild(dashEl("h4", {
        style: "margin:0;font-size:13.5px;font-weight:600;",
        text: `🔗 Grouped Item · ${summary.members.length} channels`,
    }));
    header.appendChild(dashEl("span", {
        style: "font-size:11.5px;color:var(--text-muted);",
        text: `One unit, listed ${summary.members.length} places`,
    }));
    section.appendChild(header);

    if (summary.needs_delist) {
        section.appendChild(dashEl("div", {
            className: "card-delist-alert",
            style: "margin-bottom: 8px;",
            text: `Sold on ${(summary.sold_platforms || []).join(", ")} — delist from ${(summary.active_platforms || []).join(", ")}`,
        }));
    }

    summary.members.forEach(m => {
        const row = dashEl("div", { className: "group-member-row" });
        appendPlatformBadgeNodes(row, [m.platform], m.platform);
        row.appendChild(dashEl("span", { className: "group-member-title", text: m.title || "Untitled" }));
        const sold = m.is_sold || m.status === "sold";
        row.appendChild(dashEl("span", {
            className: `card-status ${sold ? "card-status--sold" : "card-status--active"}`,
            text: sold ? "Sold" : "Active",
        }));
        row.appendChild(dashEl("button", {
            className: "btn btn--sm btn--outline group-ungroup-btn",
            attrs: { type: "button" },
            dataset: { id: m.id },
            text: "Ungroup",
        }));
        section.appendChild(row);
    });

    section.appendChild(dashEl("div", {
        style: "font-size:11.5px;color:var(--text-muted);margin-top:8px;",
        text: `Shared qty: ${summary.available_quantity ?? 1} · Shared cost: $${((summary.total_cost_cents || 0) / 100).toFixed(2)} CAD`,
    }));
    return section;
}

function buildCardElement(listing) {
    const groupMembers = listing.group_member_list || [];
    const isGroup = groupMembers.length > 1;
    const isSold = Boolean(listing.is_sold) || listing.status === "sold";
    const platformList = isGroup
        ? [...new Set(groupMembers.map(m => m.platform))]
        : listing.platforms;
    const price = listing.price_raw || `$${((listing.price_cents || 0) / 100).toFixed(2)} CAD`;
    const image = listing.image_url || "/static/img/placeholder.svg";
    const safeImage = isSafeUrl(image) ? image : "/static/img/placeholder.svg";
    const isFree = !!listing.cost_is_free;
    const missingCost = listing.missing_cost !== undefined
        ? !!listing.missing_cost
        : (!((listing.purchase_price_cents || 0) > 0) && !isFree);
    const hasCost = (listing.total_cost_cents || 0) > 0;
    const totalCostText = `$${(listing.total_cost || 0).toFixed(2)} CAD`;
    const estFees = listing.est_fees_cents || 0;
    const estNet = (((listing.price_cents || 0) - (listing.total_cost_cents || 0) - estFees) / 100);
    const netProfit = listing.net_profit !== undefined && !estFees ? listing.net_profit : estNet;
    const profitSign = netProfit > 0 ? "+" : (netProfit < 0 ? "−" : "");
    const profitColor = netProfit >= 0 ? "var(--success)" : "var(--danger)";
    const payout = listing.net_payout_cents || 0;
    const hasPayout = payout > 0;
    const actualProfit = listing.actual_profit !== undefined
        ? listing.actual_profit
        : ((payout || listing.price_cents || 0) - (listing.total_cost_cents || 0) - (listing.shipping_cost_cents || 0)) / 100;
    const costsOnSale = (listing.total_cost_cents || 0) + (listing.shipping_cost_cents || 0) + (listing.ad_fees_cents || 0) + (listing.refund_cents || 0);

    const freeOn = [];
    const chargedOn = [];
    const considerShipping = (item) => {
        if (!item || !item.platform) return;
        if (item.free_shipping === true) freeOn.push(item.platform);
        else if (item.free_shipping === false) chargedOn.push(item.platform);
    };
    if (isGroup) groupMembers.forEach(considerShipping);
    considerShipping(listing);
    const freePlatforms = [...new Set(freeOn)];
    const chargedPlatforms = [...new Set(chargedOn)];

    const card = dashEl("div", {
        className: `listing-card${isSold ? " listing-card--sold" : ""}${missingCost ? " listing-card--missing-cost" : ""}${isGroup ? " listing-card--group" : ""}`,
        dataset: { id: listing.id, platform: listing.platform || "" },
    });
    card.appendChild(dashEl("span", { className: "card-select-check", text: "✓" }));

    const badgeDiv = dashEl("div", {
        className: "card-platform-badge",
        style: "display:flex;gap:4px;flex-wrap:wrap;max-width:85%;",
    });
    appendPlatformBadgeNodes(badgeDiv, platformList, listing.platform);
    card.appendChild(badgeDiv);

    const imgWrap = dashEl("div", { className: "card-image" });
    imgWrap.appendChild(dashEl("img", {
        attrs: { src: safeImage, alt: listing.title || "Listing", loading: "lazy", draggable: "false" },
    }));
    card.appendChild(imgWrap);

    const body = dashEl("div", { className: "card-body" });
    body.appendChild(dashEl("h3", { className: "card-title", text: listing.title || "Untitled" }));

    const priceEl = dashEl("p", { className: "card-price" });
    if (listing.discount_cents > 0 && listing.original_price_cents > listing.price_cents) {
        priceEl.appendChild(dashEl("span", {
            className: "price-orig-strike",
            text: `$${(listing.original_price_cents / 100).toFixed(2)}`,
        }));
    }
    priceEl.appendChild(document.createTextNode(price));
    if (listing.discount_cents > 0 && listing.original_price_cents > 0) {
        priceEl.appendChild(document.createTextNode(" "));
        priceEl.appendChild(dashEl("span", {
            className: "badge-discount",
            text: `−${Math.round((listing.discount_cents / listing.original_price_cents) * 100)}%`,
        }));
    }
    body.appendChild(priceEl);

    const groupSummary = listing.group_summary;
    if (groupSummary && groupSummary.needs_delist) {
        body.appendChild(dashEl("div", {
            className: "card-delist-alert",
            attrs: { title: "This item sold on one channel but is still listed elsewhere." },
            text: `Sold on ${(groupSummary.sold_platforms || []).join(", ")} — delist from ${(groupSummary.active_platforms || []).join(", ")}`,
        }));
    }

    if (missingCost) {
        body.appendChild(dashEl("div", {
            className: "card-cost-missing",
            attrs: { title: "No purchase price recorded for this listing" },
            text: "No COGS recorded — profit unknown",
        }));
    } else {
        const costLine = dashEl("div", { className: "card-cost-line" });
        if (listing.status === "written_off") {
            const span = dashEl("span", null, "Written off · ");
            span.appendChild(dashEl("span", {
                style: "color: var(--danger); font-weight: 500;",
                text: `Loss: −$${(listing.total_cost || 0).toFixed(2)} CAD`,
            }));
            costLine.appendChild(span);
        } else if (hasPayout) {
            costLine.appendChild(dashEl(
                "div",
                { className: "card-cost-working" },
                dashEl("span", {
                    attrs: { title: "What the marketplace paid out, after its fee" },
                    text: `Payout $${(payout / 100).toFixed(2)}`,
                }),
                " · ",
                dashEl("span", {
                    attrs: { title: "Cost of goods plus the postage you paid" },
                    text: `Costs $${(costsOnSale / 100).toFixed(2)}`,
                })
            ));
            costLine.appendChild(dashEl("div", {
                className: "card-actual-profit",
                style: `color: ${actualProfit >= 0 ? "var(--success)" : "var(--danger)"};`,
                attrs: { title: "Payout less all costs" },
                text: `${actualProfit >= 0 ? "Profit +" : "Loss −"}$${Math.abs(actualProfit).toFixed(2)} CAD`,
            }));
        } else {
            const working = dashEl("div", { className: "card-cost-working" });
            working.appendChild(dashEl("span", { text: isFree && !hasCost ? "Free" : `Cost: ${totalCostText}` }));
            if (estFees) {
                working.appendChild(document.createTextNode(" · "));
                const feeBasis = listing.est_fee_basis === "category"
                    ? "Estimated from the fees this category has actually cost you"
                    : "Estimated from the fees this platform has actually cost you";
                working.appendChild(dashEl("span", {
                    className: "card-est-fee",
                    attrs: { title: `${feeBasis} — ${((listing.est_fee_rate || 0) * 100).toFixed(1)}% of the listed price` },
                    text: `Est. fees −$${(estFees / 100).toFixed(2)}`,
                }));
            }
            costLine.appendChild(working);
            costLine.appendChild(dashEl("div", {
                className: "card-actual-profit",
                style: `color: ${profitColor};`,
                attrs: { title: "Listed price less costs and the estimated platform fee" },
                text: `Est. net: ${profitSign}$${Math.abs(netProfit).toFixed(2)} CAD`,
            }));
        }
        body.appendChild(costLine);
    }

    const flags = dashEl("div", { className: "card-flags" });
    const statusKey = listing.status || "unknown";
    flags.appendChild(dashEl("span", {
        className: `card-status card-status--${statusKey}`,
        text: statusKey === "written_off" ? "Written Off" : statusKey,
    }));
    if (freePlatforms.length) {
        const scope = isGroup && chargedPlatforms.length
            ? `Free shipping on ${freePlatforms.join(", ")} — ${chargedPlatforms.join(", ")} charges postage`
            : "This listing advertises free shipping: you absorb the postage";
        flags.appendChild(dashEl("span", {
            className: "card-chip card-chip--freeship",
            attrs: { title: scope },
            text: `Free shipping${isGroup && chargedPlatforms.length ? ` · ${freePlatforms.join(", ")}` : ""}`,
        }));
    }
    if (isGroup) {
        flags.appendChild(dashEl("span", {
            className: "card-status card-status--group",
            attrs: { title: `Same item on ${groupMembers.length} channels` },
            text: `Group · ${groupMembers.length}`,
        }));
    }
    if (missingCost) {
        flags.appendChild(dashEl("span", {
            className: "card-status card-status--missing-cost",
            attrs: { title: "No purchase price recorded" },
            text: "No Cost",
        }));
    }
    body.appendChild(flags);

    const plat = (listing.platform || "").toLowerCase();
    if (plat === "ebay" || plat === "etsy") {
        const metricsDiv = dashEl("div", { className: "card-metrics" });
        const addChip = (label, value) => {
            metricsDiv.appendChild(dashEl(
                "span",
                { className: "card-metric" },
                dashEl("span", { className: "card-metric-label", text: label }),
                dashEl("span", { className: "card-metric-value", text: String(value ?? 0) })
            ));
        };
        if (plat === "ebay") {
            addChip("Views", listing.views_count);
            addChip("Watchers", listing.watchers_count);
        } else {
            addChip("Views", listing.views_count);
            addChip("Favorites", listing.favorites_count);
        }
        body.appendChild(metricsDiv);
    }

    if (listing.team_name) {
        body.appendChild(dashEl(
            "div",
            { className: "card-footer" },
            dashEl("span", { className: "card-team", attrs: { title: "Team" }, text: listing.team_name })
        ));
    }
    card.appendChild(body);
    return card;
}

function renderPlatformBadges(platforms, fallback) {
    const list = (Array.isArray(platforms) && platforms.length > 0) ? platforms : (fallback ? [fallback] : []);
    if (list.length === 0) return getPlatformIcon("local");
    return list.map(p => getPlatformIcon(p)).join("");
}

// Per-platform engagement metrics. eBay has watchers (Trading API WatchCount)
// and no reliable view count; Etsy has views and favorites. Other platforms keep
// the generic "Views" label.
function renderEngagementMetrics(listing) {
    const p = (listing.platform || '').toLowerCase();
    if (p === 'etsy') {
        return `
            <div class="modal-detail-item">
                <span class="modal-detail-label">Views</span>
                <span class="modal-detail-value">${listing.views_count ?? 0}</span>
            </div>
            <div class="modal-detail-item">
                <span class="modal-detail-label">Favorites</span>
                <span class="modal-detail-value">${listing.favorites_count ?? 0}</span>
            </div>`;
    }
    if (p === 'ebay') {
        return `
            <div class="modal-detail-item">
                <span class="modal-detail-label">Watchers</span>
                <span class="modal-detail-value">${listing.watchers_count ?? 0}</span>
            </div>`;
    }
    return `
        <div class="modal-detail-item">
            <span class="modal-detail-label">Views</span>
            <span class="modal-detail-value">${listing.views_count ?? 0}</span>
        </div>`;
}

// Marketplace economics for a completed sale. The listed price is not revenue:
// the marketplace takes a fee, and the buyer's postage was never the seller's to
// keep. The payout is the only honest basis for profit, so it is shown alongside
// the numbers that produced it.
//
// The deduction line matters as much as the total. Showing the payout and then a
// final figure, with no visible subtraction, reads as though cost of goods and
// postage were never taken off — and the fees are buried inside the payout, so
// they need naming too.
function renderSaleEconomics(listing) {
    const payout = listing.net_payout_cents || 0;
    if (!payout && !listing.is_sold) return "";
    const money = (cents) => `$${((cents || 0) / 100).toFixed(2)}`;
    const priceCents = listing.price_cents || 0;
    const origCents = listing.original_price_cents || 0;
    const discountCents = listing.discount_cents || 0;
    const fees = listing.fees_cents || 0;
    const adFees = listing.ad_fees_cents || 0;
    const charged = listing.shipping_charged_cents || 0;
    const cogs = (listing.purchase_price_cents || 0) + (listing.parts_cost_cents || 0);
    const postage = listing.shipping_cost_cents || 0;
    const refund = listing.refund_cents || 0;
    const revenue = payout || priceCents;
    const profit = revenue - cogs - postage - adFees - refund;
    const margin = priceCents > 0 ? Math.round((profit / priceCents) * 1000) / 10 : 0;
    const color = profit >= 0 ? "var(--success)" : "var(--danger)";
    const discPct = origCents > 0 && discountCents > 0
        ? Math.round((discountCents / origCents) * 100) : 0;
    const postagePending = !postage && (listing.platform === "ebay" || charged > 0) && listing.is_sold;

    return `
        <div class="econ-card detail-sale-economics">
            <div class="econ-card__head">
                <span class="econ-card__title">
                    Sale Economics Breakdown
                    ${listing.economics_manual_override ? '<span class="econ-badge--manual">Manual Override</span>' : ''}
                </span>
                <button type="button" class="btn btn--sm btn--outline detail-econ-edit-toggle">Edit Sale Numbers</button>
            </div>
            <div class="econ-waterfall">
                ${origCents > 0 && discountCents > 0 ? `
                    <div class="econ-row econ-row--sub">
                        <span>Original List Price</span>
                        <strong>${money(origCents)}</strong>
                    </div>
                    <div class="econ-row econ-row--disc">
                        <span>Discount / Offer Applied${discPct ? ` (${discPct}% off)` : ''}</span>
                        <strong>−${money(discountCents)}</strong>
                    </div>
                ` : ''}
                <div class="econ-row">
                    <span>Actual Sale Price</span>
                    <strong>${money(priceCents)}</strong>
                </div>
                ${charged > 0 ? `
                    <div class="econ-row econ-row--sub">
                        <span>+ Buyer Shipping Paid</span>
                        <strong>+${money(charged)}</strong>
                    </div>
                ` : ''}
                ${fees > 0 ? `
                    <div class="econ-row econ-row--neg">
                        <span>− Marketplace Fees</span>
                        <strong>−${money(fees)}</strong>
                    </div>
                ` : ''}
                ${payout > 0 ? `
                    <div class="econ-row">
                        <span>= Net Marketplace Payout</span>
                        <strong>${money(payout)}</strong>
                    </div>
                ` : ''}
                ${adFees > 0 ? `
                    <div class="econ-row econ-row--neg">
                        <span>− Promoted Listing / Ad Fees</span>
                        <strong>−${money(adFees)}</strong>
                    </div>
                ` : ''}
                ${postage > 0 ? `
                    <div class="econ-row econ-row--neg">
                        <span>− Postage / Label Paid</span>
                        <strong>−${money(postage)}</strong>
                    </div>
                ` : (postagePending ? `
                    <div class="econ-row econ-row--disc">
                        <span>− Postage / Label Paid</span>
                        <strong>Pending from eBay · postpaid</strong>
                    </div>
                ` : '')}
                ${cogs > 0 ? `
                    <div class="econ-row econ-row--neg">
                        <span>− Cost of Goods &amp; Parts</span>
                        <strong>−${money(cogs)}</strong>
                    </div>
                ` : ''}
                ${refund > 0 ? `
                    <div class="econ-row econ-row--neg">
                        <span>− Refund Issued</span>
                        <strong>−${money(refund)}</strong>
                    </div>
                ` : ''}
                <div class="econ-row econ-row--total">
                    <span>${profit >= 0 ? "True Net Profit" : "True Net Loss"} (${margin}%)</span>
                    <strong style="color:${color}">${profit >= 0 ? "+" : "−"}${money(Math.abs(profit))}</strong>
                </div>
            </div>
            <div class="econ-edit-panel" hidden>
                <div class="econ-edit-grid">
                    <div class="econ-field">
                        <label>Discount ($)</label>
                        <input type="number" step="0.01" min="0" class="econ-input-discount" value="${(discountCents / 100).toFixed(2)}">
                    </div>
                    <div class="econ-field">
                        <label>Marketplace Fees ($)</label>
                        <input type="number" step="0.01" min="0" class="econ-input-fees" value="${(fees / 100).toFixed(2)}">
                    </div>
                    <div class="econ-field">
                        <label>Ad / Promoted Fees ($)</label>
                        <input type="number" step="0.01" min="0" class="econ-input-ad-fees" value="${(adFees / 100).toFixed(2)}">
                    </div>
                    <div class="econ-field">
                        <label>Buyer Shipping ($)</label>
                        <input type="number" step="0.01" min="0" class="econ-input-ship-charged" value="${(charged / 100).toFixed(2)}">
                    </div>
                    <div class="econ-field">
                        <label>Seller Postage Paid ($)</label>
                        <input type="number" step="0.01" min="0" class="econ-input-ship-cost" value="${(postage / 100).toFixed(2)}">
                    </div>
                    <div class="econ-field">
                        <label>Net Payout ($)</label>
                        <input type="number" step="0.01" min="0" class="econ-input-payout" value="${(payout / 100).toFixed(2)}">
                    </div>
                    <div class="econ-field">
                        <label>Refund Issued ($)</label>
                        <input type="number" step="0.01" min="0" class="econ-input-refund" value="${(refund / 100).toFixed(2)}">
                    </div>
                </div>
                <div class="modal-action-group" style="justify-content: flex-end;">
                    ${listing.economics_manual_override ? '<button type="button" class="btn btn--sm btn--outline detail-econ-reset-btn">Re-enable Auto Sync</button>' : ''}
                    <button type="button" class="btn btn--sm btn--primary detail-econ-save-btn">Save Sale Numbers</button>
                </div>
            </div>
        </div>`;
}

// Engagement stats for a card, as labelled rectangular boxes so they stand out
// from the rounded status/alerts. eBay has views + watchers; Etsy has views +
// favorites. Always shown, including while the value is still zero.
function renderEngagementChip(listing) {
    const p = (listing.platform || '').toLowerCase();
    const box = (label, value) =>
        `<span class="card-metric"><span class="card-metric-label">${label}</span>` +
        `<span class="card-metric-value">${value ?? 0}</span></span>`;

    if (p === 'ebay') {
        return box("Views", listing.views_count) + box("Watchers", listing.watchers_count);
    }
    if (p === 'etsy') {
        return box("Views", listing.views_count) + box("Favorites", listing.favorites_count);
    }
    return '';
}

// Consistent platform selector chips. The previous version was a grid of bare
// checkboxes with differently-sized coloured labels, which read as scrambled.
// Each chip has the platform name, a stable checkmark, and a highlighted
// "checked" state via :has(input:checked).
function renderPlatformChips(listing, checkboxClass, nameAttr) {
    const options = [
        ["ebay", "eBay", "#e53238"],
        ["etsy", "Etsy", "#F56400"],
        ["facebook", "FB Marketplace", "#1877F2"],
        ["local", "Local / In-Person", "#10b981"],
        ["poshmark", "Poshmark", "#8E1A34"],
        ["amazon", "Amazon", "#FF9900"],
        ["craigslist", "Craigslist / Kijiji", "#795548"],
    ];
    const name = nameAttr ? `name="${nameAttr}"` : "";
    return options.map(([value, label, color]) => {
        const checked = hasPlatform(listing, value) ? "checked" : "";
        return `
            <label class="platform-chip">
                <input type="checkbox" class="${checkboxClass}" value="${value}" ${name} ${checked}>
                <span class="platform-chip-label" style="color:${color}">${label}</span>
                <span class="platform-chip-check">✓</span>
            </label>`;
    }).join("");
}

// The grouped-listing section inside the detail modal. Shows every channel the
// item is listed on, plus an Ungroup control; a channel sold while others are
// live becomes a "delist elsewhere" alert.
function renderGroupSection(listing) {
    const summary = listing.group_summary;
    if (!summary || !summary.members || summary.members.length < 2) return "";

    const memberRows = summary.members.map(m => {
        const badges = renderPlatformBadges([m.platform], m.platform);
        const status = m.is_sold || (m.status === "sold")
            ? `<span class="card-status card-status--sold">Sold</span>`
            : `<span class="card-status card-status--active">Active</span>`;
        return `<div class="group-member-row">
            ${badges}
            <span class="group-member-title">${escapeHtml(m.title || "Untitled")}</span>
            ${status}
            <button type="button" class="btn btn--sm btn--outline group-ungroup-btn" data-id="${m.id}">Ungroup</button>
        </div>`;
    }).join("");

    const alert = summary.needs_delist
        ? `<div class="card-delist-alert" style="margin-bottom: 8px;">Sold on ${escapeHtml((summary.sold_platforms || []).join(", "))} — delist from ${escapeHtml((summary.active_platforms || []).join(", "))}</div>`
        : "";

    return `
        <div class="modal-group-section" style="margin-bottom: 14px; padding: 12px 14px; background: var(--bg); border: 1px solid var(--accent); border-radius: var(--radius);">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
                <h4 style="margin:0;font-size:13.5px;font-weight:600;">🔗 Grouped Item · ${summary.members.length} channels</h4>
                <span style="font-size:11.5px;color:var(--text-muted);">One unit, listed ${summary.members.length} places</span>
            </div>
            ${alert}
            ${memberRows}
            <div style="font-size:11.5px;color:var(--text-muted);margin-top:8px;">
                Shared qty: ${summary.available_quantity ?? 1} ·
                Shared cost: $${((summary.total_cost_cents || 0) / 100).toFixed(2)} CAD
            </div>
        </div>`;
}

// ---------------------------------------------------------------------------
// Table view.
//
// The same listings the cards show, but one row per listing rather than one per
// group, with every figure in its own column so the set can be read down a
// column and sorted on it. Sorting is done by the server: the page holds only 50
// rows, so sorting in the browser would order the visible page and call it the
// answer, which is wrong the moment there is a second page.
// ---------------------------------------------------------------------------

// `sort` names the Listing column the server orders by. Anything without one is
// derived here and cannot be sorted server-side.
const TABLE_COLUMNS = [
    { key: "thumb", label: "", sortable: false, locked: true },
    { key: "title", label: "Item", sort: "title", sortable: true, locked: true,
      title: true },
    { key: "platform", label: "Channel", sort: "platform", sortable: true },
    { key: "status", label: "Status", sort: "status", sortable: true },
    { key: "price_cents", label: "Price", sort: "price_cents", sortable: true, money: true },
    { key: "total_cost_cents", label: "Cost", sort: "purchase_price_cents", sortable: true, money: true,
      hint: "Purchase price plus parts" },
    { key: "shipping_cost_cents", label: "Postage", sort: "shipping_cost_cents", sortable: true, money: true,
      hint: "What you paid to ship it" },
    { key: "shipping_charged_cents", label: "Ship+", sort: "shipping_charged_cents", sortable: true, money: true,
      hint: "What the buyer paid for shipping" },
    { key: "fees_cents", label: "Fees", sort: "fees_cents", sortable: true, money: true },
    { key: "net_payout_cents", label: "Payout", sort: "net_payout_cents", sortable: true, money: true },
    { key: "profit", label: "Profit / Loss", sortable: false, money: true, signed: true,
      hint: "Payout less costs and postage once sold; estimated net before that" },
    { key: "views_count", label: "Views", sort: "views_count", sortable: true, numeric: true },
    { key: "watchers_count", label: "Watchers", sort: "watchers_count", sortable: true, numeric: true },
    { key: "favorites_count", label: "Favourites", sort: "favorites_count", sortable: true, numeric: true },
    { key: "category", label: "Category", sort: "category", sortable: true },
    { key: "sku", label: "SKU", sort: "sku", sortable: true },
    { key: "available_quantity", label: "Qty", sort: "available_quantity", sortable: true, numeric: true },
    { key: "sold_at", label: "Sold", sort: "sold_at", sortable: true, date: true },
    { key: "created_at", label: "Listed", sort: "created_at", sortable: true, date: true },
];

// Enough to be useful without a horizontal scroll on a laptop. The rest are one
// click away in the chooser, and the choice is remembered.
const TABLE_DEFAULT_COLUMNS = [
    "thumb", "title", "platform", "status", "price_cents", "total_cost_cents",
    "profit", "created_at",
];

const TABLE_STORAGE_KEY = "marketplace.tableColumns";

function loadTableColumns() {
    try {
        const raw = window.localStorage.getItem(TABLE_STORAGE_KEY);
        if (!raw) {
            return TABLE_DEFAULT_COLUMNS.slice();
        }
        const parsed = JSON.parse(raw);
        if (!Array.isArray(parsed)) {
            return TABLE_DEFAULT_COLUMNS.slice();
        }
        // Keep only columns that still exist, then force the locked ones back in:
        // a stored set from an older build must not be able to hide the item name
        // and leave a table of anonymous numbers.
        const known = new Set(TABLE_COLUMNS.map(c => c.key));
        const kept = parsed.filter(k => known.has(k));
        TABLE_COLUMNS.filter(c => c.locked).forEach(c => {
            if (kept.indexOf(c.key) === -1) kept.push(c.key);
        });
        return kept.length ? kept : TABLE_DEFAULT_COLUMNS.slice();
    } catch (e) {
        return TABLE_DEFAULT_COLUMNS.slice();
    }
}

function saveTableColumns(keys) {
    try {
        window.localStorage.setItem(TABLE_STORAGE_KEY, JSON.stringify(keys));
    } catch (e) {
        // Private mode: the choice applies to this view only.
    }
}

function visibleTableColumns() {
    const keys = loadTableColumns();
    // Ordered by the registry, not by the stored list, so columns cannot be
    // reordered into nonsense by a stale value.
    return TABLE_COLUMNS.filter(c => keys.indexOf(c.key) !== -1);
}

function tableCellValue(listing, column) {
    if (column.key === "profit") {
        // Once sold, the payout is the only honest basis; before that the listed
        // price less costs, which is what the card already shows as an estimate.
        const payout = listing.net_payout_cents || 0;
        if (payout > 0) {
            return listing.actual_profit !== undefined
                ? Number(listing.actual_profit)
                : (payout - (listing.total_cost_cents || 0)
                   - (listing.shipping_cost_cents || 0)) / 100;
        }
        return (listing.price_cents || 0) / 100
             - (listing.total_cost_cents || 0) / 100
             - (listing.est_fees_cents || 0) / 100;
    }
    if (column.money) {
        return (listing[column.key] || 0) / 100;
    }
    return listing[column.key];
}

function formatTableDate(value) {
    if (!value) return "—";
    const d = new Date(value);
    if (isNaN(d.getTime())) return "—";
    return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

// ---------------------------------------------------------------------------

// Render the table: header from the visible columns, one row per listing.
// Sort state lives in `state`, so the header arrows and the loaded order can
// never disagree.
function renderTable(listings) {
    const headEl = document.getElementById("listing-table-head");
    const bodyEl = document.getElementById("listing-table-body");
    const noteEl = document.getElementById("listing-table-note");
    if (!headEl || !bodyEl) return;

    const columns = visibleTableColumns();
    const sortKey = state.sort;
    const sortOrder = state.order;

    headEl.textContent = "";
    const headRow = dashEl("tr");
    columns.forEach(column => {
        if (!column.sortable) {
            headRow.appendChild(dashEl("th", {
                className: column.key === "thumb" ? "col-thumb" : "",
                text: column.label,
            }));
            return;
        }
        const active = column.sort === sortKey;
        const aria = active ? (sortOrder === "asc" ? "ascending" : "descending") : "none";
        const arrow = active ? (sortOrder === "asc" ? " ↑" : " ↓") : "";
        const th = dashEl(
            "th",
            {
                className: `sortable${active ? " sorted" : ""}`,
                dataset: { sort: column.sort },
                attrs: {
                    "aria-sort": aria,
                    tabindex: "0",
                    role: "button",
                    title: `Sort by ${column.label}`,
                },
            },
            column.label,
            dashEl("span", { className: "sort-arrow", text: arrow })
        );
        headRow.appendChild(th);
    });
    headEl.appendChild(headRow);

    bodyEl.textContent = "";
    listings.forEach(listing => {
        const tr = dashEl("tr", { dataset: { id: listing.id }, attrs: { tabindex: "0" } });
        columns.forEach(column => {
            if (column.key === "thumb") {
                const rawSrc = listing.image_url || "/static/img/placeholder.svg";
                const src = isSafeUrl(rawSrc) ? rawSrc : "/static/img/placeholder.svg";
                const img = dashEl("img", {
                    attrs: { src, alt: "", loading: "lazy", draggable: "false" },
                });
                img.addEventListener("error", () => { img.src = "/static/img/placeholder.svg"; }, { once: true });
                tr.appendChild(dashEl("td", { className: "col-thumb" }, img));
                return;
            }
            const raw = tableCellValue(listing, column);
            if (column.date) {
                tr.appendChild(dashEl("td", { className: "num", text: formatTableDate(raw) }));
                return;
            }
            if (column.money || column.numeric) {
                const n = Number(raw) || 0;
                if (column.money) {
                    const sign = column.signed && n > 0 ? "+" : (n < 0 ? "−" : "");
                    const style = column.signed
                        ? `color: ${n >= 0 ? "var(--success)" : "var(--danger)"}; font-weight: 600;`
                        : "";
                    tr.appendChild(dashEl("td", {
                        className: "num",
                        style,
                        text: `${sign}$${Math.abs(n).toFixed(2)}`,
                    }));
                    return;
                }
                tr.appendChild(dashEl("td", { className: "num", text: n.toLocaleString() }));
                return;
            }
            if (column.key === "title") {
                const td = dashEl("td", { className: "col-title" });
                if (listing.group_summary) {
                    td.appendChild(dashEl("span", {
                        className: "table-group-mark",
                        attrs: { title: "Part of a group — same item on several channels" },
                        text: "⧉",
                    }));
                }
                td.appendChild(document.createTextNode(listing.title || "Untitled"));
                tr.appendChild(td);
                return;
            }
            if (column.key === "status") {
                const status = listing.status || "unknown";
                tr.appendChild(dashEl(
                    "td",
                    null,
                    dashEl("span", {
                        className: `card-status card-status--${status}`,
                        text: status === "written_off" ? "Written Off" : status,
                    })
                ));
                return;
            }
            if (column.key === "platform") {
                const td = dashEl("td");
                appendPlatformBadgeNodes(td, [listing.platform], listing.platform);
                tr.appendChild(td);
                return;
            }
            const value = raw === null || raw === undefined || raw === "" ? "—" : raw;
            tr.appendChild(dashEl("td", { text: String(value) }));
        });
        bodyEl.appendChild(tr);
    });

    if (noteEl) {
        const shown = columns.length;
        const total = TABLE_COLUMNS.length;
        noteEl.textContent =
            `${listings.length} row${listings.length === 1 ? "" : "s"} · ` +
            `${shown} of ${total} columns · click a column heading to sort`;
    }
}

// ---------------------------------------------------------------------------
// View painting.
//
// One place decides which view is on screen, so the toggle, the initial load and
// a re-render after an edit can never disagree about it.
//
// These run outside the DOMContentLoaded closure, so each looks up the elements
// it needs rather than closing over that handler's consts.
// ---------------------------------------------------------------------------

let currentView = "comfortable";
let currentRows = [];      // every listing on this page, group members included
let currentDisplay = [];   // one entry per group, for the cards

function isTableView() {
    return currentView === "table";
}

function applyViewVisibility() {
    const table = isTableView();
    const gridEl = document.getElementById("listing-grid");
    const wrapEl = document.getElementById("listing-table-wrap");
    const colsEl = document.getElementById("columns-control");
    if (gridEl) gridEl.hidden = table;
    if (wrapEl) wrapEl.hidden = !table;
    if (colsEl) colsEl.hidden = !table;
}

// Empty states and error messages are rendered into the grid, so in table view
// they would land on a hidden element and the page would look blank. Put the grid
// back on screen for them; the next successful load restores the chosen view.
function showGridMessage() {
    const gridEl = document.getElementById("listing-grid");
    const wrapEl = document.getElementById("listing-table-wrap");
    const colsEl = document.getElementById("columns-control");
    if (gridEl) gridEl.hidden = false;
    if (wrapEl) wrapEl.hidden = true;
    if (colsEl) colsEl.hidden = true;
}

function paintListings() {
    applyViewVisibility();
    if (isTableView()) {
        // Every member gets a row: reading down the Channel or Fees column is the
        // whole point of the table, and collapsing groups would hide exactly the
        // per-channel figures being compared.
        renderTable(currentRows);
        wireTableRows();
        return;
    }
    const gridEl = document.getElementById("listing-grid");
    if (!gridEl) return;
    gridEl.innerHTML = currentDisplay.map(listing => renderCard(listing)).join("");
    wireCards(gridEl);
}

function wireCards(gridEl) {
    (gridEl || document.getElementById("listing-grid")).querySelectorAll(".listing-card").forEach(card => {
        card.classList.add("listing-card--selectable");
        if (state.groupingMode) {
            card.classList.add("listing-card--grouping-mode");
        }
        const id = Number(card.dataset.id);
        if (state.selectedIds.has(id)) {
            card.classList.add("listing-card--selected");
        }
        card.addEventListener("click", () => {
            if (suppressCardClick) {
                suppressCardClick = false;
                return;
            }
            if (state.groupingMode) {
                dashboardActions.toggleGroupSelection(id, card);
                return;
            }
            if (loadedListings[id]) {
                dashboardActions.openListingModal(loadedListings[id]);
            }
        });
    });
}

function wireTableRows() {
    const headEl = document.getElementById("listing-table-head");
    const bodyEl = document.getElementById("listing-table-body");
    if (!headEl || !bodyEl) return;

    // Sorting. The listener is attached after each render, so it always matches
    // the headings currently on screen.
    headEl.querySelectorAll("th.sortable").forEach(th => {
        const sort = th.dataset.sort;
        const go = () => {
            if (state.sort === sort) {
                state.order = state.order === "asc" ? "desc" : "asc";
            } else {
                state.sort = sort;
                // Money and counts are most useful biggest-first; names read
                // better A-Z. Guessing wrong costs one extra click.
                state.order = sort === "title" || sort === "category" || sort === "sku"
                    ? "asc" : "desc";
            }
            state.page = 1;
            dashboardActions.loadListings();
        };
        th.addEventListener("click", go);
        th.addEventListener("keydown", (e) => {
            if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                go();
            }
        });
    });

    bodyEl.querySelectorAll("tr").forEach(row => {
        const open = () => {
            const id = Number(row.dataset.id);
            if (loadedListings[id]) {
                dashboardActions.openListingModal(loadedListings[id]);
            }
        };
        row.addEventListener("click", open);
        row.addEventListener("keydown", (e) => {
            if (e.key === "Enter") {
                open();
            }
        });
    });
}

// ---------------------------------------------------------------------------

// Render a single listing card
function renderCard(listing) {
    const groupMembers = (listing.group_member_list || []);
    const isGroup = groupMembers.length > 1;
    // Sold cards get a folded corner and a green outline: the item is finished,
    // so the card should say so before it is read.
    const isSold = Boolean(listing.is_sold) || listing.status === "sold";
    const platformList = isGroup
        ? [...new Set(groupMembers.map(m => m.platform))]
        : listing.platforms;
    const platformBadges = renderPlatformBadges(platformList, listing.platform);

    const price = listing.price_raw || `$${((listing.price_cents || 0) / 100).toFixed(2)} CAD`;
    const image = listing.image_url || "/static/img/placeholder.svg";

    // Prefer the server's verdict so the badge and the filter can never
    // disagree; fall back to the purchase price and the free flag, which is what
    // it is based on.
    const isFree = !!listing.cost_is_free;
    const missingCost = listing.missing_cost !== undefined
        ? !!listing.missing_cost
        : (!((listing.purchase_price_cents || 0) > 0) && !isFree);
    const hasCost = (listing.total_cost_cents || 0) > 0;
    const totalCostText = `$${(listing.total_cost || 0).toFixed(2)} CAD`;

    // Until an item sells there is no payout to reason from, so the best available
    // figure is the listed price less what it cost — and less the fee the platform
    // will take, estimated from the rates this account has actually been charged.
    // Without that last part an active card reads as pure profit.
    const estFees = listing.est_fees_cents || 0;
    const estNet = (((listing.price_cents || 0) - (listing.total_cost_cents || 0) - estFees) / 100);
    const netProfit = listing.net_profit !== undefined && !estFees
        ? listing.net_profit
        : estNet;
    const profitSign = netProfit > 0 ? "+" : (netProfit < 0 ? "−" : "");
    const profitColor = netProfit >= 0 ? "var(--success)" : "var(--danger)";

    // A completed sale has real economics: the marketplace's payout is what
    // actually arrived, after its fee and the buyer's postage. That is the only
    // figure worth showing as profit once it exists, because the listed price
    // overstates it by the fee every time.
    const payout = (listing.net_payout_cents || 0);
    const hasPayout = payout > 0;
    const actualProfit = listing.actual_profit !== undefined
        ? listing.actual_profit
        : ((payout || listing.price_cents || 0)
           - (listing.total_cost_cents || 0)
           - (listing.shipping_cost_cents || 0)) / 100;

    // With no purchase price there is no profit figure to trust: the listing
    // would otherwise show its full sale price as margin. Say so instead of
    // printing a misleading green number.
    //
    // Once the cost is known — including a deliberate $0 from "got it free" —
    // the profit is real and always shown, so a free item no longer displays no
    // cost information at all.
    // Everything spent on a sale: cost of goods plus the postage the seller paid.
    // Shown as its own figure so the profit is visibly the payout less this, rather
    // than a number that appears from nowhere.
    const costsOnSale = (listing.total_cost_cents || 0) + (listing.shipping_cost_cents || 0) + (listing.ad_fees_cents || 0) + (listing.refund_cents || 0);

    // Free shipping is worth flagging: it is money the seller has decided to
    // absorb, and it changes what a sale is worth before anything else is
    // deducted. Only a definite true earns the badge — a platform that never
    // stated the terms must not be shown as either answer.
    //
    // On a grouped card this is asked of EVERY member, not just the one the card
    // happens to be built from. Postage terms are set per channel, so an item that
    // ships free on one channel and not another showed no badge at all when the
    // charged member was the card's subject — the free listing's own terms were
    // simply invisible.
    const freeOn = [];
    const chargedOn = [];
    const unknownOn = [];
    const considerShipping = (item) => {
        if (!item || !item.platform) return;
        if (item.free_shipping === true) freeOn.push(item.platform);
        else if (item.free_shipping === false) chargedOn.push(item.platform);
        else unknownOn.push(item.platform);
    };
    if (isGroup) {
        groupMembers.forEach(considerShipping);
    }
    considerShipping(listing);

    const freePlatforms = [...new Set(freeOn)];
    const chargedPlatforms = [...new Set(chargedOn)];
    let freeShippingChip = "";
    if (freePlatforms.length) {
        // Say which channel, because it is rarely all of them.
        const scope = isGroup && chargedPlatforms.length
            ? `Free shipping on ${freePlatforms.join(", ")} — ${chargedPlatforms.join(", ")} charges postage`
            : "This listing advertises free shipping: you absorb the postage";
        freeShippingChip =
            `<span class="card-chip card-chip--freeship" title="${escapeHtml(scope)}">Free shipping${
                isGroup && chargedPlatforms.length ? ` · ${escapeHtml(freePlatforms.join(", "))}` : ""
            }</span>`;
    }

    const costLine = missingCost
        ? `<div class="card-cost-missing" title="No purchase price recorded for this listing">No COGS recorded — profit unknown</div>`
        : `
                    <div class="card-cost-line">
                        ${listing.status === 'written_off'
                            ? `<span>Written off · <span style="color: var(--danger); font-weight: 500;">Loss: −$${(listing.total_cost || 0).toFixed(2)} CAD</span></span>`
                            : (hasPayout
                                ? `<div class="card-cost-working"><span title="What the marketplace paid out, after its fee">Payout $${(payout / 100).toFixed(2)}</span>
                                   · <span title="Cost of goods plus the postage you paid">Costs $${(costsOnSale / 100).toFixed(2)}</span></div>
                                   <div class="card-actual-profit" style="color: ${actualProfit >= 0 ? 'var(--success)' : 'var(--danger)'};" title="Payout less all costs">${actualProfit >= 0 ? 'Profit +' : 'Loss −'}$${Math.abs(actualProfit).toFixed(2)} CAD</div>`
                                : `<div class="card-cost-working"><span>${isFree && !hasCost ? "Free" : `Cost: ${totalCostText}`}</span>${
                                       estFees
                                           ? ` · <span class="card-est-fee" title="${
                                                 listing.est_fee_basis === "category"
                                                     ? "Estimated from the fees this category has actually cost you"
                                                     : "Estimated from the fees this platform has actually cost you"
                                             } — ${((listing.est_fee_rate || 0) * 100).toFixed(1)}% of the listed price">Est. fees −$${(estFees / 100).toFixed(2)}</span>`
                                           : ""
                                   }</div>
                                   <div class="card-actual-profit" style="color: ${profitColor};" title="Listed price less costs and the estimated platform fee">Est. net: ${profitSign}$${Math.abs(netProfit).toFixed(2)} CAD</div>`)}
                    </div>
                `;

    const groupSummary = listing.group_summary;
    const delistAlert = (groupSummary && groupSummary.needs_delist)
        ? `<div class="card-delist-alert" title="This item sold on one channel but is still listed elsewhere.">
            Sold on ${escapeHtml((groupSummary.sold_platforms || []).join(", "))} — delist from ${escapeHtml((groupSummary.active_platforms || []).join(", "))}
        </div>`
        : "";

    const groupChip = isGroup
        ? `<span class="card-status card-status--group" title="Same item on ${groupMembers.length} channels">Group · ${groupMembers.length}</span>`
        : "";

    const metricsHtml = renderEngagementChip(listing);

    return `
        <div class="listing-card${isSold ? " listing-card--sold" : ""}${missingCost ? " listing-card--missing-cost" : ""}${isGroup ? " listing-card--group" : ""}" data-id="${escapeHtml(listing.id)}" data-platform="${escapeHtml(listing.platform)}">
            <span class="card-select-check">✓</span>
            <div class="card-platform-badge" style="display:flex;gap:4px;flex-wrap:wrap;max-width:85%;">${platformBadges}</div>
            <div class="card-image">
                <img src="${escapeHtml(isSafeUrl(image) ? image : '/static/img/placeholder.svg')}" alt="${escapeHtml(listing.title || 'Listing')}" loading="lazy" draggable="false">
            </div>
            <div class="card-body">
                <h3 class="card-title">${escapeHtml(listing.title || "Untitled")}</h3>
                <p class="card-price">${listing.discount_cents > 0 && listing.original_price_cents > listing.price_cents ? `<span class="price-orig-strike">$${(listing.original_price_cents / 100).toFixed(2)}</span>` : ""}${escapeHtml(price)}${listing.discount_cents > 0 && listing.original_price_cents > 0 ? ` <span class="badge-discount">−${Math.round((listing.discount_cents / listing.original_price_cents) * 100)}%</span>` : ""}</p>
                ${delistAlert}
                ${costLine}
                <div class="card-flags">
                    <span class="card-status card-status--${escapeHtml(listing.status || 'unknown')}">${listing.status === 'written_off' ? 'Written Off' : escapeHtml(listing.status || "unknown")}</span>
                    ${freeShippingChip}
                    ${groupChip}
                    ${missingCost ? `<span class="card-status card-status--missing-cost" title="No purchase price recorded">No Cost</span>` : ""}
                </div>
                ${metricsHtml ? `<div class="card-metrics">${metricsHtml}</div>` : ""}
                ${listing.team_name ? `<div class="card-footer"><span class="card-team" title="Team">${escapeHtml(listing.team_name)}</span></div>` : ""}
            </div>
        </div>
    `;
}

function getPlatformIcon(platform) {
    const p = (platform || '').toLowerCase();
    const icons = {
        ebay: '<span class="platform-icon" style="color:#e53238;font-weight:bold">eBay</span>',
        etsy: '<span class="platform-icon" style="color:#F56400;font-weight:bold">Etsy</span>',
        poshmark: '<span class="platform-icon" style="color:#8E1A34;font-weight:bold">Poshmark</span>',
        amazon: '<span class="platform-icon" style="color:#FF9900;font-weight:bold">Amazon</span>',
        local: '<span class="platform-icon" style="color:#10b981;font-weight:bold">Local</span>',
        facebook: '<span class="platform-icon" style="color:#1877F2;font-weight:bold">FB Market</span>',
        craigslist: '<span class="platform-icon" style="color:#795548;font-weight:bold">Craigslist</span>',
    };
    return icons[p] || `<span class="platform-icon">${escapeHtml(platform || '')}</span>`;
}

// ---------------------------------------------------------------------------
// Card density and back-to-top.
//
// Both are pure presentation, independent of the listing data, so they sit
// outside the data-loading flow: changing density must not refetch anything, and
// the back-to-top button has to work whatever the page length.
// ---------------------------------------------------------------------------
(function initViewControls() {
    const STORAGE_KEY = "marketplace.cardView";
    const VIEWS = ["comfortable", "compact", "table"];
    const toggleButtons = Array.prototype.slice.call(
        document.querySelectorAll(".view-toggle-btn")
    );

    function applyView(view) {
        const chosen = VIEWS.indexOf(view) >= 0 ? view : "comfortable";
        document.body.dataset.cardView = chosen;
        // One source of truth for which view is on screen: the same value keeps
        // the CSS, the toggle's pressed state and the painting in step.
        currentView = chosen;
        toggleButtons.forEach(function (btn) {
            // aria-pressed rather than a class alone: it is the state the
            // assistive tech reads, and the styling hangs off the same attribute
            // so the two can never disagree.
            btn.setAttribute("aria-pressed", String(btn.dataset.view === chosen));
        });
        // Repaint from what is already loaded rather than refetching: the two
        // views show the same page of listings.
        if (typeof paintListings === "function" && currentDisplay.length) {
            paintListings();
        } else if (typeof applyViewVisibility === "function") {
            applyViewVisibility();
        }
        return chosen;
    }

    function remember(view) {
        try {
            window.localStorage.setItem(STORAGE_KEY, view);
        } catch (e) {
            // Private browsing or storage disabled. The toggle still works for
            // this view; it just will not be remembered.
        }
    }

    function recall() {
        try {
            return window.localStorage.getItem(STORAGE_KEY);
        } catch (e) {
            return null;
        }
    }

    applyView(recall());

    toggleButtons.forEach(function (btn) {
        btn.addEventListener("click", function () {
            remember(applyView(btn.dataset.view));
        });
    });

    // -- Column chooser -----------------------------------------------------
    //
    // Built from the registry so a new column appears here automatically, and the
    // locked ones are disabled rather than merely absent — a chooser that silently
    // refuses to hide something is more confusing than one that shows why.
    (function initColumnChooser() {
        const button = document.getElementById("columns-btn");
        const popover = document.getElementById("columns-popover");
        const list = document.getElementById("columns-list");
        const reset = document.getElementById("columns-reset");
        if (!button || !popover || !list) {
            return;
        }

        function renderList() {
            const chosen = loadTableColumns();
            list.innerHTML = TABLE_COLUMNS.filter(c => c.label).map(column => {
                const on = chosen.indexOf(column.key) !== -1;
                const hint = column.hint ? ` title="${escapeHtml(column.hint)}"` : "";
                return `<label class="columns-item"${hint}>
                    <input type="checkbox" data-column="${column.key}"
                           ${on ? "checked" : ""}
                           ${column.locked ? "disabled" : ""}>
                    <span>${escapeHtml(column.label)}</span>
                    ${column.locked ? '<span class="columns-locked">always</span>' : ""}
                </label>`;
            }).join("");
        }

        function close() {
            popover.hidden = true;
            button.setAttribute("aria-expanded", "false");
        }

        function open() {
            renderList();
            popover.hidden = false;
            button.setAttribute("aria-expanded", "true");
        }

        button.addEventListener("click", (e) => {
            e.stopPropagation();
            if (popover.hidden) {
                open();
            } else {
                close();
            }
        });

        // Stop clicks inside the panel from closing it.
        popover.addEventListener("click", (e) => e.stopPropagation());

        list.addEventListener("change", (e) => {
            const box = e.target;
            if (!box || box.type !== "checkbox") return;
            const key = box.dataset.column;
            const chosen = loadTableColumns();
            const at = chosen.indexOf(key);
            if (box.checked && at === -1) {
                chosen.push(key);
            } else if (!box.checked && at !== -1) {
                chosen.splice(at, 1);
            }
            saveTableColumns(chosen);
            if (isTableView()) {
                renderTable(currentRows);
                wireTableRows();
            }
        });

        if (reset) {
            reset.addEventListener("click", () => {
                saveTableColumns(TABLE_DEFAULT_COLUMNS.slice());
                renderList();
                if (isTableView()) {
                    renderTable(currentRows);
                    wireTableRows();
                }
            });
        }

        // Clicking away, or pressing Escape, closes it.
        document.addEventListener("click", () => {
            if (!popover.hidden) close();
        });
        document.addEventListener("keydown", (e) => {
            if (e.key === "Escape" && !popover.hidden) {
                close();
                button.focus();
            }
        });
    })();

    // -- Back to top --------------------------------------------------------
    const backToTop = document.getElementById("back-to-top");
    if (!backToTop) {
        return;
    }

    // About a screen and a half. Below that the top is a short flick away and
    // the button would only be clutter over the inventory.
    const SHOW_AFTER = 600;
    let queued = false;

    function syncVisibility() {
        queued = false;
        backToTop.hidden = window.scrollY <= SHOW_AFTER;
    }

    window.addEventListener("scroll", function () {
        // One update per frame. The check is cheap but scroll fires constantly.
        if (queued) {
            return;
        }
        queued = true;
        window.requestAnimationFrame(syncVisibility);
    }, { passive: true });

    backToTop.addEventListener("click", function () {
        const reduced = window.matchMedia
            && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        window.scrollTo({ top: 0, behavior: reduced ? "auto" : "smooth" });

        // Scrolling alone does nothing for a keyboard or screen-reader user, so
        // move focus to the top of the page as well.
        const heading = document.querySelector("h1");
        if (heading) {
            heading.setAttribute("tabindex", "-1");
            heading.focus({ preventScroll: true });
        }
    });

    syncVisibility();
})();
