const DEFAULT_LOCAL_API = "http://127.0.0.1:8000";
const API = (() => {
  try {
    const qApi = new URLSearchParams(window.location.search).get("api");
    if (qApi) {
      const clean = qApi.replace(/\/+$/, "");
      localStorage.setItem("bf_api_base", clean);
      return clean;
    }
  } catch (_) {}
  const savedApi = localStorage.getItem("bf_api_base") || sessionStorage.getItem("bf_api_base");
  if (window.location.pathname.includes("/bike_rental_mysql/frontend/")) {
    return savedApi || DEFAULT_LOCAL_API;
  }
  if (window.location.protocol.startsWith("http")) {
    return window.location.origin;
  }
  return savedApi || DEFAULT_LOCAL_API;
})();
let staffToken = localStorage.getItem("bf_staff_token") || sessionStorage.getItem("bf_staff_token") || "";
let staffInfo = null;
let selectedFleetTier = "";
let chartDemand6 = null, chartFleetTier = null, chartPnlTimeline = null, chartExpenseMix = null, chartDemand24 = null;

function escapeText(v) {
  return String(v ?? "").replace(/[&<>"']/g, ch => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[ch]);
}

function staffFetch(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (staffToken) headers["X-Staff-Token"] = staffToken;
  return fetch(`${API}${path}`, {
    ...options,
    headers,
    credentials: "include",
  });
}

function showStaffLoginOverlay(msg = "") {
  const el = document.getElementById("staff-login-overlay");
  el.classList.add("open");
  const errEl = document.getElementById("stf-error");
  if (msg) { errEl.textContent = msg; errEl.style.display = "block"; }
  else { errEl.style.display = "none"; }
}

function closeStaffLoginOverlay() {
  if (staffInfo) {
    document.getElementById("staff-login-overlay").classList.remove("open");
  } else {
    window.location.href = "customer.html";
  }
}

document.addEventListener("keydown", e => {
  if (e.key === "Escape" && document.getElementById("staff-login-overlay").classList.contains("open")) {
    closeStaffLoginOverlay();
  }
});

async function ensureStaffSession() {
  try {
    const res = await staffFetch("/auth/staff-me");
    if (res.ok) {
      staffInfo = await res.json();
      document.getElementById("hdr-staff-name").textContent = `${staffInfo.username} (${staffInfo.role})`;
      document.getElementById("staff-login-overlay").classList.remove("open");
      return true;
    }
    if (res.status === 503) {
      let detail = "Database not configured or unreachable.";
      try {
        const d = await res.json();
        if (d && d.detail) detail = d.detail;
      } catch (_) {}
      staffInfo = null;
      showStaffLoginOverlay(detail);
      return false;
    }
    if (res.status === 401 || res.status === 403) {
      staffInfo = null;
      showStaffLoginOverlay();
      return false;
    }
  } catch (e) {
    if (staffInfo) return true;
    staffInfo = null;
    showStaffLoginOverlay(`Backend not reachable at ${API}. Run start_bikeflow.bat locally (or pass ?api=https://your-api).`);
    return false;
  }
  staffInfo = null;
  showStaffLoginOverlay();
  return false;
}

async function submitStaffLogin() {
  const username = document.getElementById("stf-user").value.trim();
  const password = document.getElementById("stf-pass").value;
  const errEl = document.getElementById("stf-error");
  const btn = document.getElementById("stf-submit-btn");
  btn.disabled = true;
  errEl.style.display = "none";

  try {
    const res = await fetch(`${API}/auth/staff-login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
      credentials: "include",
    });
    const d = await res.json();
    if (!res.ok) {
      errEl.textContent = d.detail || "Invalid credentials";
      errEl.style.display = "block";
      return;
    }
    staffToken = d.staff_token || "";
    staffInfo = d.staff;
    if (staffToken) {
      localStorage.setItem("bf_staff_token", staffToken);
      sessionStorage.setItem("bf_staff_token", staffToken);
    }
    document.getElementById("hdr-staff-name").textContent = `${staffInfo.username} (${staffInfo.role})`;
    document.getElementById("staff-login-overlay").classList.remove("open");
    document.getElementById("stf-pass").value = "";
    showToast(d.message);
    await loadDashboard();
    await loadDemandOverview();
  } catch (e) {
    errEl.textContent = `Cannot reach FastAPI server at ${API}.`;
    errEl.style.display = "block";
  } finally {
    btn.disabled = false;
  }
}

async function staffLogout() {
  try { await staffFetch("/auth/staff-logout", { method: "POST" }); } catch (e) {}
  staffToken = "";
  staffInfo = null;
  localStorage.removeItem("bf_staff_token");
  sessionStorage.removeItem("bf_staff_token");
  document.getElementById("hdr-staff-name").textContent = "Signed out";
  showStaffLoginOverlay("Signed out. Sign in again to manage BikeFlow.");
}

function showToast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 3200);
}

function fmtInr(v) {
  return "₹" + Number(v || 0).toLocaleString("en-IN", { maximumFractionDigits: 2 });
}

function showPage(id, btn) {
  document.querySelectorAll(".page").forEach(p => p.classList.remove("active"));
  document.querySelectorAll("nav button").forEach(b => b.classList.remove("active"));
  document.getElementById("page-" + id).classList.add("active");
  if (btn) btn.classList.add("active");
  window.scrollTo({ top: 0, behavior: "smooth" });
  if (!staffInfo) return;

  if (id === "overview") { loadDashboard(); setTimeout(loadDemandOverview, 80); }
  if (id === "financials") setTimeout(loadFinancials, 80);
  if (id === "demand") setTimeout(loadDemand, 80);
  if (id === "fleet") loadFleet();
  if (id === "maintenance") loadMaintenance();
  if (id === "bookings") loadBookings();
  if (id === "inreturn") loadInReturn();
  if (id === "vendors") { loadVendors(); loadPricing(); loadMonthlyPassPlans(); loadMonthlyPassRequests(); }
  if (id === "customers") loadCustomers();
}

function updateCustomerCount(count) {
  const formatted = Number(count || 0).toLocaleString();
  document.getElementById("kpi-customers").textContent = formatted;
  document.getElementById("nav-customers-btn").textContent = `Customers (${formatted})`;
}

async function refreshCustomerCount() {
  if (!staffInfo) return;
  try {
    const res = await staffFetch("/users/count");
    if (res.status === 401) { ensureStaffSession(); return; }
    if (!res.ok) return;
    const data = await res.json();
    updateCustomerCount(data.total_users);
  } catch (e) {}
}

async function loadCustomers() {
  const body = document.getElementById("tbl-customers");
  try {
    const res = await staffFetch("/users");
    if (res.status === 401) return ensureStaffSession();
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const users = await res.json();
    updateCustomerCount(users.length);
    body.replaceChildren();
    if (users.length === 0) {
      body.innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--muted);">No customer accounts yet.</td></tr>`;
      return;
    }
    users.forEach(user => {
      const row = document.createElement("tr");
      [user.user_id, user.name, user.phone, user.user_type, user.created_at].forEach(val => {
        const td = document.createElement("td");
        td.textContent = val || "—";
        row.appendChild(td);
      });
      body.appendChild(row);
    });
  } catch (e) {
    body.innerHTML = `<tr><td colspan="5" style="color:var(--red);">Unable to load customers: ${escapeText(e.message)} <button class="btn" onclick="loadCustomers()">Retry</button></td></tr>`;
  }
}

async function updateCornerWeather() {
  try {
    const r = await fetch(`${API}/weather/current`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const w = await r.json();
    document.getElementById("hdr-weather").textContent = `${w.temp_c}°C • ${w.condition} • ${w.local_time}`;
    document.getElementById("weather-source").textContent = w.source || "Weather source unknown";
  } catch (e) {
    document.getElementById("hdr-weather").textContent = "Weather unavailable";
    document.getElementById("weather-source").textContent = "Check FastAPI connection";
  }
}

function groupBookingsForView(rows) {
  const out = [];
  const byGrp = new Map();
  for (const r of (rows || [])) {
    if (r.group_booking_id) {
      let g = byGrp.get(r.group_booking_id);
      if (!g) {
        g = {
          isGroup: true,
          group_booking_id: r.group_booking_id,
          booking_id: r.group_booking_id,
          user_name: r.user_name,
          user_phone: r.user_phone || "",
          user_type: "group",
          booked_hours: r.booked_hours,
          booked_window: r.booked_window,
          time_slot: r.time_slot,
          actual_hours: r.actual_hours,
          return_time: r.return_time,
          is_overdue: Boolean(r.is_overdue),
          excess_hours: Number(r.excess_hours || r.overdue_hrs || 0),
          overdue_hrs: Number(r.overdue_hrs || r.excess_hours || 0),
          accrued_fine: 0,
          expected_revenue: 0,
          expected_money: 0,
          condition_at_start: Number(r.condition_at_start || 100),
          est_wear_drop: Number(r.est_wear_drop || 0),
          est_end_health: Number(r.est_end_health || 100),
          inspection_notes: r.inspection_notes || "",
          bike_status: r.bike_status || r.status,
          tierCounts: {},
          children: [],
        };
        byGrp.set(r.group_booking_id, g);
        out.push(g);
      }
      g.children.push(r);
      g.tierCounts[r.bike_type] = (g.tierCounts[r.bike_type] || 0) + 1;
      g.expected_revenue += Number(r.expected_revenue || 0);
      g.expected_money += Number(r.expected_money || r.expected_revenue || 0);
      g.accrued_fine += Number(r.accrued_fine || 0);
      if (r.is_overdue) g.is_overdue = true;
      g.excess_hours = Math.max(g.excess_hours, Number(r.excess_hours || r.overdue_hrs || 0));
      g.overdue_hrs = Math.max(g.overdue_hrs, Number(r.overdue_hrs || r.excess_hours || 0));
    } else {
      out.push({ isGroup: false, ...r, children: [r] });
    }
  }
  return out;
}

function fmtTierMix(tierCounts) {
  return Object.entries(tierCounts).map(([t, c]) => `${c}&times; ${escapeText(t)}`).join(", ");
}

async function loadDashboard() {
  if (!staffInfo) return;
  try {
    const res = await staffFetch("/dashboard");
    if (res.status === 401) return ensureStaffSession();
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const d = await res.json();

    document.getElementById("sync-dot").style.background = "#16a34a";
    document.getElementById("sync-text").textContent = `Live Sync Connected • ${d.total_bikes} Bikes`;
    updateCustomerCount(d.total_users);

    document.getElementById("kpi-avail").textContent = d.available_bikes.toLocaleString();
    document.getElementById("kpi-total-sub").textContent = `${d.in_use_bikes} in use • ${d.custody_hold_bikes || 0} custody hold`;
    document.getElementById("kpi-netprofit").textContent = (d.net_profit >= 0 ? "+" : "-") + fmtInr(Math.abs(d.net_profit));
    document.getElementById("kpi-netprofit").className = "kpi-val " + (d.net_profit >= 0 ? "green" : "red");
    document.getElementById("kpi-margin-sub").textContent = `Margin: ${d.profit_margin_pct}% (${d.profit_status})`;
    document.getElementById("kpi-below50").textContent = d.below_50_bikes;
    document.getElementById("kpi-overdue").textContent = d.overdue_count;
    document.getElementById("kpi-est-sub").textContent = `Est. pending: ${fmtInr(d.estimated_pending_total)}`;
    document.getElementById("avg-health-badge").textContent = `Avg Health: ${d.avg_fleet_health}%`;

    const irBtn = document.getElementById("nav-inreturn-btn");
    if (irBtn) irBtn.textContent = `In Return (${d.in_return_bikes || 0})`;
    const bkNavBtn = document.getElementById("nav-bookings-btn");
    if (bkNavBtn) bkNavBtn.textContent = `Bookings (${d.in_use_bikes || 0})`;
    const bkCntBadge = document.getElementById("bookings-cnt-badge");
    if (bkCntBadge) bkCntBadge.textContent = `${d.in_use_bikes || 0} Current Bookings`;

    const pnlBadge = document.getElementById("ov-pnl-badge");
    pnlBadge.className = "badge " + (d.profit_status === "PROFIT" ? "badge-green" : "badge-red");
    pnlBadge.textContent = `Finalized P&L: NET ${d.profit_status} (${d.profit_margin_pct}%)`;

    const labels = d.fleet_by_type.map(x => x.bike_type === "110cc_community" ? "110cc Comm." : x.bike_type);
    const rawAvail = d.fleet_by_type.map(x => Number(x.available || 0));
    const rawInUse = d.fleet_by_type.map(x => Number(x.in_use || 0));
    const rawMaint = d.fleet_by_type.map(x => Number(x.maintenance || 0));
    const rawHold = d.fleet_by_type.map(x => Number(x.custody_hold || 0));
    const visData = arr => arr.map(v => (v > 0 ? v : null));

    if (chartFleetTier) chartFleetTier.destroy();
    chartFleetTier = new Chart(document.getElementById("chartFleetTier"), {
      type: "bar",
      data: {
        labels,
        datasets: [
          { label: "Available", data: visData(rawAvail), _raw: rawAvail, backgroundColor: "#16a34a", borderRadius: 4, minBarLength: 10 },
          { label: "In Use", data: visData(rawInUse), _raw: rawInUse, backgroundColor: "#2563eb", borderRadius: 4, minBarLength: 10 },
          { label: "Maintenance", data: visData(rawMaint), _raw: rawMaint, backgroundColor: "#dc2626", borderRadius: 4, minBarLength: 10 },
          { label: "Custody Hold", data: visData(rawHold), _raw: rawHold, backgroundColor: "#d97706", borderRadius: 4, minBarLength: 10 }
        ]
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          tooltip: {
            callbacks: {
              label: ctx => `${ctx.dataset.label}: ${(ctx.dataset._raw?.[ctx.dataIndex] ?? 0).toLocaleString()} bikes`
            }
          }
        },
        scales: {
          x: { stacked: false, grid: { display: false } },
          y: { stacked: false, beginAtZero: true, grid: { color: "#f1f5f9" } }
        }
      }
    });

    document.getElementById("ov-fine-total-badge").textContent = `Est. Live Fines: ${fmtInr(d.total_live_overdue_fines)}`;
    const ob = document.getElementById("ov-overdue-body");
    ob.innerHTML = (!d.overdue_bikes || d.overdue_bikes.length === 0)
      ? `<tr><td colspan="6" style="text-align:center;color:var(--muted);">No overdue active bikes right now.</td></tr>`
      : d.overdue_bikes.map(b => `
        <tr>
          <td><span class="plate">${escapeText(b.number_plate)}</span> <small style="color:var(--muted);">${escapeText(b.bike_id)}</small></td>
          <td>${escapeText(b.user_name)} <small style="color:var(--muted);">(${escapeText(b.bike_type)})</small></td>
          <td><strong>${escapeText(b.booked_hours)} hrs</strong><br><small style="color:var(--muted);">${escapeText(b.booked_window)}</small></td>
          <td><span class="badge badge-red">+${escapeText(b.excess_hours)} hrs</span></td>
          <td style="font-weight:800;color:var(--red);">${fmtInr(b.fine_accrued)}</td>
          <td><span class="badge badge-amber">Est. Pending Return</span></td>
        </tr>`).join("");

    document.getElementById("ov-inuse-badge").textContent = `${d.in_use_bikes} Bikes Out Riding`;
    const groupedInUse = groupBookingsForView(d.bikes_in_use_list || []);
    document.getElementById("ov-inuse-body").innerHTML = groupedInUse.length === 0
      ? `<tr><td colspan="7" style="text-align:center;color:var(--muted);">No active bikes out riding right now.</td></tr>`
      : groupedInUse.map(r => {
        const platesHtml = r.children.map(c => `<span class="plate">${escapeText(c.number_plate)}</span>`).join(" ");
        return `
        <tr>
          <td>${platesHtml}${r.isGroup ? `<br><small style="color:var(--primary);font-weight:700;">${escapeText(r.group_booking_id)} (${r.children.length} bikes)</small>` : ` <small style="color:var(--muted);">${escapeText(r.bike_id)}</small>`}</td>
          <td>${r.isGroup ? `<span class="badge badge-blue">Group: ${fmtTierMix(r.tierCounts)}</span>` : `<span class="badge badge-blue">${escapeText(r.bike_type)}</span>`}</td>
          <td>${escapeText(r.user_name)}<br><small style="color:var(--muted);">${escapeText(r.user_phone || '')}</small></td>
          <td><small>${escapeText(r.time_slot)}</small></td>
          <td><strong>${escapeText(r.booked_hours)} hrs</strong></td>
          <td style="font-weight:700;color:var(--green);">${fmtInr(r.expected_revenue)}</td>
          <td><span class="badge ${r.is_overdue ? 'badge-red' : 'badge-green'}">${r.is_overdue ? 'Overdue +' + escapeText(r.excess_hours) + 'h' : 'Riding'}</span></td>
        </tr>`;
      }).join("");
  } catch (e) {
    document.getElementById("sync-dot").style.background = "#dc2626";
    document.getElementById("sync-text").textContent = `Offline / Retry Needed`;
  }
}

async function loadDemandOverview() {
  if (!staffInfo) return;
  try {
    const res = await staffFetch("/demand/predict?hours_ahead=6");
    if (!res.ok) return;
    const data = await res.json();
    if (chartDemand6) chartDemand6.destroy();
    chartDemand6 = new Chart(document.getElementById("chartDemand6"), {
      type: "line",
      data: {
        labels: data.map(d => d.hour_label),
        datasets: [
          { label: "Ensemble Forecast", data: data.map(d => d.predicted_cnt), borderColor: "#1d4ed8", backgroundColor: "rgba(37,99,235,0.10)", fill: true, tension: 0.35, borderWidth: 3 },
          { label: "Random Forest", data: data.map(d => d.predicted_rf), borderColor: "#0ea5e9", borderDash: [5, 4], tension: 0.35 },
          { label: "HistGB", data: data.map(d => d.predicted_hgb), borderColor: "#16a34a", borderDash: [3, 3], tension: 0.35 },
          { label: "ExtraTrees", data: data.map(d => d.predicted_et), borderColor: "#7c3aed", borderDash: [2, 2], tension: 0.35 }
        ]
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        scales: { y: { grid: { color: "#f1f5f9" } }, x: { grid: { display: false } } }
      }
    });
  } catch (e) {}
}

async function loadFinancials() {
  try {
    const res = await staffFetch("/financials/summary");
    if (res.status === 401) return ensureStaffSession();
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const d = await res.json();

    const ban = document.getElementById("pnl-banner");
    ban.className = "pnl-banner " + (d.status === "PROFIT" ? "pnl-profit" : "pnl-loss");
    document.getElementById("pnl-headline").textContent =
      d.status === "PROFIT"
        ? `REALIZED NET PROFIT: +${fmtInr(d.net_profit)} (Business Running Profitably)`
        : `REALIZED NET LOSS: -${fmtInr(Math.abs(d.net_profit))} (Expenses Exceed Realized Revenue)`;
    document.getElementById("pnl-margin-big").textContent = `${d.profit_margin_pct}%`;

    document.getElementById("fin-rev").textContent = fmtInr(d.total_revenue);
    document.getElementById("fin-exp").textContent = fmtInr(d.total_expenses);
    document.getElementById("fin-net").textContent = (d.net_profit >= 0 ? "+" : "-") + fmtInr(Math.abs(d.net_profit));
    document.getElementById("fin-net").className = "kpi-val " + (d.net_profit >= 0 ? "green" : "red");

    const est = d.estimated_receivables || {};
    document.getElementById("fin-est").textContent = fmtInr(est.total_estimated || 0);
    document.getElementById("fin-est-sub").textContent = `Fares ${fmtInr(est.active_fares)} + Fines ${fmtInr(est.live_overdue_fines)}`;

    const svcRow = d.expense_sources.find(x => x.category === "Bike Service Fee");
    document.getElementById("fin-svc-exp").textContent = fmtInr(svcRow ? svcRow.total_amount : 0);

    if (chartPnlTimeline) chartPnlTimeline.destroy();
    chartPnlTimeline = new Chart(document.getElementById("chartPnlTimeline"), {
      type: "bar",
      data: {
        labels: d.timeline.map(x => x.date.slice(5)),
        datasets: [
          { label: "Realized Revenue (₹)", data: d.timeline.map(x => x.revenue), backgroundColor: "rgba(22,163,74,0.75)", borderRadius: 4 },
          { label: "Finalized Expenses (₹)", data: d.timeline.map(x => x.expenses), backgroundColor: "rgba(220,38,38,0.70)", borderRadius: 4 },
          { label: "Net Profit (₹)", data: d.timeline.map(x => x.net_profit), type: "line", borderColor: "#1d4ed8", borderWidth: 3, tension: 0.3, fill: false }
        ]
      },
      options: { responsive: true, maintainAspectRatio: false, interaction: { mode: "index", intersect: false }, scales: { x: { grid: { display: false } }, y: { grid: { color: "#f1f5f9" } } } }
    });

    if (chartExpenseMix) chartExpenseMix.destroy();
    chartExpenseMix = new Chart(document.getElementById("chartExpenseMix"), {
      type: "doughnut",
      data: {
        labels: d.expense_sources.map(e => `${e.sub_category}`),
        datasets: [{ data: d.expense_sources.map(e => e.total_amount), backgroundColor: ["#1d4ed8", "#2563eb", "#60a5fa", "#f59e0b", "#64748b"] }]
      },
      options: { responsive: true, maintainAspectRatio: false }
    });

    document.getElementById("tbl-profit-sources").innerHTML = d.profit_sources.map(p => {
      const share = d.total_revenue > 0 ? ((p.total_amount / d.total_revenue) * 100).toFixed(1) : "0.0";
      return `<tr><td><strong>${escapeText(p.category)}</strong></td><td><span class="badge badge-blue">${escapeText(p.sub_category)}</span></td><td>${p.entries}</td><td style="font-weight:700;color:var(--green);">${fmtInr(p.total_amount)}</td><td>${share}%</td></tr>`;
    }).join("");

    document.getElementById("tbl-expense-sources").innerHTML = d.expense_sources.map(e => {
      const share = d.total_expenses > 0 ? ((e.total_amount / d.total_expenses) * 100).toFixed(1) : "0.0";
      return `<tr><td><strong>${escapeText(e.category)}</strong></td><td>${escapeText(e.sub_category)}</td><td>${e.entries}</td><td style="font-weight:700;color:var(--red);">${fmtInr(e.total_amount)}</td><td>${share}%</td></tr>`;
    }).join("");

    document.getElementById("tbl-daily-pnl").innerHTML = d.timeline.slice().reverse().map(t => `
      <tr>
        <td><strong>${escapeText(t.date)}</strong></td>
        <td style="color:var(--green);font-weight:600;">${fmtInr(t.revenue)}</td>
        <td style="color:var(--red);font-weight:600;">${fmtInr(t.expenses)}</td>
        <td style="font-weight:800;color:${t.net_profit >= 0 ? 'var(--green)' : 'var(--red)'};">${t.net_profit >= 0 ? '+' : '-'}${fmtInr(Math.abs(t.net_profit))}</td>
        <td><span class="badge ${t.status === 'PROFIT' ? 'badge-green' : 'badge-red'}">${escapeText(t.status)}</span></td>
      </tr>`).join("");
  } catch (e) { showToast(`Error loading Financials: ${e.message}`); }
}

async function loadDemand() {
  const city = document.getElementById("demand-city").value || "Hyderabad";
  const dayOffset = parseInt(document.getElementById("demand-day-offset")?.value || "0", 10);
  try {
    const [pRes, sRes, mRes] = await Promise.all([
      staffFetch(`/demand/predict?city=${encodeURIComponent(city)}&hours_ahead=24&day_offset=${dayOffset}`),
      staffFetch(`/demand/slots?city=${encodeURIComponent(city)}&day_offset=${dayOffset}`),
      staffFetch("/models/metrics")
    ]);
    if (pRes.status === 401) return ensureStaffSession();
    if (!pRes.ok || !sRes.ok || !mRes.ok) throw new Error("Forecast API error");
    const data = await pRes.json();
    const slots = await sRes.json();
    const metrics = await mRes.json();

    if (data.length > 0) {
      const w = data[0].weather;
      document.getElementById("dw-date").textContent = `${data[0].day_label} (${data[0].target_date})`;
      document.getElementById("dw-temp").textContent = `${w.temp_c}°C`;
      document.getElementById("dw-hum").textContent = `${w.humidity}%`;
      document.getElementById("dw-cond").textContent = w.condition;
      document.getElementById("dw-src").textContent = w.source;
    }

    if (chartDemand24) chartDemand24.destroy();
    chartDemand24 = new Chart(document.getElementById("chartDemand24"), {
      type: "line",
      data: {
        labels: data.map(d => d.hour_label),
        datasets: [
          { label: "Total Ensemble", data: data.map(d => d.predicted_cnt), borderColor: "#1d4ed8", backgroundColor: "rgba(37,99,235,0.10)", fill: true, borderWidth: 3, tension: 0.35 },
          { label: "HistGB", data: data.map(d => d.predicted_hgb), borderColor: "#0284c7", borderDash: [4, 4], tension: 0.35 },
          { label: "Random Forest", data: data.map(d => d.predicted_rf), borderColor: "#7c3aed", borderDash: [2, 2], tension: 0.35 },
          { label: "Weekday-Hr Baseline", data: data.map(d => d.weekday_hour_baseline), borderColor: "#94a3b8", borderDash: [6, 4], tension: 0.3 },
          { label: "Registered", data: data.map(d => d.predicted_registered), borderColor: "#16a34a", tension: 0.35 },
          { label: "Casual", data: data.map(d => d.predicted_casual), borderColor: "#d97706", tension: 0.35 }
        ]
      },
      options: { responsive: true, maintainAspectRatio: false, interaction: { mode: "index", intersect: false }, scales: { y: { grid: { color: "#f1f5f9" } }, x: { grid: { display: false } } } }
    });

    document.getElementById("tbl-slots").innerHTML = slots.slots.map(s => `
      <tr>
        <td><strong>${escapeText(s.slot_name)}</strong></td>
        <td><span class="badge badge-blue">${escapeText(s.representative_hour)}</span></td>
        <td style="font-weight:700;color:var(--primary);">${s.forecast_demand}</td>
        <td>${s.predicted_casual} / ${s.predicted_registered}</td>
        <td><small>110/125cc: ${s.recommended_readiness['110cc_and_125cc']} &bull; 150cc: ${s.recommended_readiness['150cc_sport']} &bull; Comm: ${s.recommended_readiness['110cc_community']}</small></td>
      </tr>`).join("");

    const df = metrics.demand_forecasting || {};
    const ct = df.chronological_future_test || {};
    const pm = metrics.predictive_maintenance || {};
    document.getElementById("ml-dataset-note").textContent =
      `Datasets: hour.csv (${metrics.datasets_used.hour_csv_rows.toLocaleString()} rows) + bergen.csv (${metrics.datasets_used.bergen_csv_trips.toLocaleString()} trips, avg ${metrics.datasets_used.bergen_avg_duration_min}m) | Split: ${df.chronological_split || '70/15/15'}`;

    const mlRows = [
      ["VotingRegressor Ensemble (Primary)", "Demand Forecast", `${df.ensemble.r2}`, `${ct.ensemble?.rmse ?? '-'} / ${ct.ensemble?.r2 ?? '-'}`, "-", "Active"],
      ["HistGradientBoostingRegressor", "Demand Base Model", `${df.hist_gradient_boosting.r2}`, `${ct.hist_gradient_boosting?.rmse ?? '-'} / ${ct.hist_gradient_boosting?.r2 ?? '-'}`, "-", "Parallel"],
      ["ExtraTreesRegressor", "Demand Base Model", `${df.extra_trees.r2}`, `${ct.extra_trees?.rmse ?? '-'} / ${ct.extra_trees?.r2 ?? '-'}`, "-", "Parallel"],
      ["RandomForestRegressor", "Demand Base Model", `${df.random_forest.r2}`, `${ct.random_forest?.rmse ?? '-'} / ${ct.random_forest?.r2 ?? '-'}`, "-", "Parallel"],
      ["Linear Regression", "Linear Baseline", `${df.linear_regression_baseline.r2}`, `${ct.linear_regression?.rmse ?? '-'} / ${ct.linear_regression?.r2 ?? '-'}`, "-", "Baseline"],
      ["Weekday-Hour Empirical Mean", "Chronological Baseline", "-", `${ct.weekday_hour_baseline?.rmse ?? '-'} / ${ct.weekday_hour_baseline?.r2 ?? '-'}`, "-", "Baseline"],
      ["Wear Predictor RF", "Continuous Ride Wear Drop", "-", "-", `${pm.wear_predictor_rf.r2} (R²)`, "Active"],
      ["Service Classifier GB", "Critical (<50%) Flag", "-", "-", `${(pm.service_classifier_gb.f1 * 100).toFixed(1)}% (F1)`, "Active"],
    ];
    document.getElementById("tbl-ml-comp").innerHTML = mlRows.map(r => `
      <tr>
        <td><strong>${escapeText(r[0])}</strong></td>
        <td>${escapeText(r[1])}</td>
        <td style="font-weight:700;color:var(--green);">${escapeText(r[2])}</td>
        <td style="font-weight:700;color:var(--primary);">${escapeText(r[3])}</td>
        <td style="font-weight:700;">${escapeText(r[4])}</td>
        <td><span class="badge ${r[5]==='Active' ? 'badge-green' : 'badge-blue'}">${escapeText(r[5])}</span></td>
      </tr>`).join("");
  } catch (e) { showToast(`Error loading Demand/ML: ${e.message}`); }
}

function setFleetTier(tier, btn) {
  selectedFleetTier = tier;
  document.querySelectorAll("#fleet-tier-pills .pill-btn").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  loadFleet();
}

async function loadFleet() {
  const body = document.getElementById("tbl-fleet");
  try {
    const status = document.getElementById("fleet-status").value;
    const search = document.getElementById("fleet-search").value;
    let url = "/bikes?limit=120";
    if (selectedFleetTier) url += `&bike_type=${encodeURIComponent(selectedFleetTier)}`;
    if (status) url += `&status=${encodeURIComponent(status)}`;
    if (search) url += `&search=${encodeURIComponent(search)}`;

    const res = await staffFetch(url);
    if (res.status === 401) return ensureStaffSession();
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    body.innerHTML = data.map(b => {
      const color = b.maintenance_score < 50 ? "#dc2626" : (b.maintenance_score < 70 ? "#d97706" : "#16a34a");
      const isTiming = activeTimers.has(b.bike_id) || b.in_service_timer;
      const remSec = activeTimers.has(b.bike_id) ? activeTimers.get(b.bike_id) : (b.timer_remaining_sec || 300);
      if (b.in_service_timer && !activeTimers.has(b.bike_id)) {
        runServiceTimer(b.bike_id, b.number_plate, b.timer_remaining_sec);
      }
      const stBadge = b.status === 'available' ? 'badge-green' : (b.status === 'in_use' ? 'badge-blue' : (b.status === 'in_return' ? 'badge-amber' : 'badge-red'));
      return `<tr>
        <td><strong>${escapeText(b.bike_id)}</strong></td>
        <td><span class="plate">${escapeText(b.number_plate)}</span></td>
        <td><span class="badge badge-blue">${escapeText(b.bike_type)}</span></td>
        <td><span class="meter"><span style="width:${b.maintenance_score}%;background:${color};"></span></span><strong style="color:${color};">${b.maintenance_score}%</strong></td>
        <td>${b.total_rides} rides / ${b.total_hours}h</td>
        <td>${b.consecutive_rides > 1 ? `<span class="badge badge-amber">${b.consecutive_rides}x continuous</span>` : b.consecutive_rides}</td>
        <td><small>${escapeText(b.vendor_name)}</small></td>
        <td><span class="badge ${stBadge}">${escapeText(b.status)}</span></td>
        <td>
          ${isTiming
            ? `<button class="btn btn-soft" id="fleet-timer-${escapeText(b.bike_id)}" style="padding:5px 10px;font-size:11px;color:var(--amber);background:#fef3c7;border-color:#fde68a;" disabled>In Service (${fmtMMSS(remSec)})</button>`
            : (b.status === 'custody_hold'
              ? `<span class="badge badge-red">Custody Hold</span>`
              : (b.status === 'maintenance' || (b.maintenance_score < 50 && b.status === 'available')
                ? `<button class="btn btn-success" id="fleet-btn-${escapeText(b.bike_id)}" style="padding:5px 10px;font-size:11px;" onclick="fleetStartService('${escapeText(b.bike_id)}', '${escapeText(b.number_plate)}')">Send Service (5m)</button>`
                : (b.status === 'available' ? `<span class="badge badge-green">Ready</span>` : `<small style="color:var(--muted);">${b.status === 'in_return' ? 'In Return' : 'On Ride'}</small>`)))}
        </td>
      </tr>`;
    }).join("");
  } catch (e) {
    body.innerHTML = `<tr><td colspan="9" style="color:var(--red);">Unable to load fleet: ${escapeText(e.message)} <button class="btn" onclick="loadFleet()">Retry</button></td></tr>`;
  }
}

async function fleetStartService(bikeId, plate) {
  const res = await staffFetch(`/maintenance/start/${encodeURIComponent(bikeId)}`, { method: "POST" });
  const d = await res.json();
  if (!res.ok) return showToast(d.detail || "Cannot start service");
  const btn = document.getElementById(`fleet-btn-${bikeId}`);
  if (btn) btn.outerHTML = `<button class="btn btn-soft" id="fleet-timer-${escapeText(bikeId)}" style="padding:5px 10px;font-size:11px;color:var(--amber);background:#fef3c7;border-color:#fde68a;" disabled>In Service (${fmtMMSS(d.duration_seconds || 300)})</button>`;
  showToast(d.message);
  runServiceTimer(bikeId, plate, d.duration_seconds || 300);
}

const activeTimers = new Map();
function fmtMMSS(sec) {
  const m = String(Math.floor(sec / 60)).padStart(2, "0");
  const s = String(sec % 60).padStart(2, "0");
  return `${m}:${s}`;
}

async function runServiceTimer(bikeId, numberPlate, initialSeconds = 300) {
  if (activeTimers.has(bikeId)) return;
  activeTimers.set(bikeId, initialSeconds);

  let rem = initialSeconds;
  while (rem > 0) {
    activeTimers.set(bikeId, rem);
    const label = `In Service (${fmtMMSS(rem)})`;
    const el = document.getElementById(`timer-${bikeId}`);
    if (el) el.textContent = label;
    const fel = document.getElementById(`fleet-timer-${bikeId}`);
    if (fel) fel.textContent = label;
    await new Promise(resolve => setTimeout(resolve, 1000));
    rem -= 1;
  }

  activeTimers.delete(bikeId);
  const elDone = document.getElementById(`timer-${bikeId}`);
  if (elDone) elDone.textContent = "Completing Service...";

  try {
    const res = await staffFetch(`/maintenance/complete/${encodeURIComponent(bikeId)}`, { method: "POST" });
    const d = await res.json();
    if (res.ok) {
      showToast(d.message);
      if (document.getElementById("page-maintenance").classList.contains("active")) loadMaintenance();
      if (document.getElementById("page-fleet").classList.contains("active")) loadFleet();
      loadDashboard();
    } else {
      showToast(d.detail || "Service timer validation active");
      if (document.getElementById("page-maintenance").classList.contains("active")) loadMaintenance();
    }
  } catch (e) {}
}

async function loadMaintenance() {
  try {
    const [mRes, aiRes] = await Promise.all([staffFetch("/maintenance/priority"), staffFetch("/maintenance/ai-schedule")]);
    if (mRes.status === 401) return ensureStaffSession();
    if (!mRes.ok) throw new Error(`HTTP ${mRes.status}`);
    const d = await mRes.json();
    const ai = aiRes.ok ? await aiRes.json() : null;

    if (ai) {
      document.getElementById("ai-svc-window").textContent = ai.best_window;
      document.getElementById("ai-svc-slot").textContent = ai.slot_name;
      document.getElementById("ai-svc-cap").textContent = `${ai.forecasted_demand_during_window} rentals/hr vs ${ai.healthy_available_bikes.toLocaleString()} ready`;
      document.getElementById("ai-svc-peak").textContent = ai.avoid_peak_window;
      document.getElementById("ai-svc-risk").textContent = `${ai.disruption_risk_pct}% Disruption Risk`;
      document.getElementById("ai-svc-reason").textContent = ai.ai_recommendation;
    }
    document.getElementById("maint-crit-badge").textContent = `${d.below_50_count} Bikes Below 50% (Locked)`;

    document.getElementById("tbl-below50").innerHTML = d.critical_below_50.length === 0
      ? `<tr><td colspan="8" style="text-align:center;color:var(--muted);">All bookable bikes are &ge;50% health!</td></tr>`
      : d.critical_below_50.map(b => {
        const remSec = activeTimers.has(b.bike_id) ? activeTimers.get(b.bike_id) : (b.in_service_timer ? b.timer_remaining_sec : 0);
        const isTiming = activeTimers.has(b.bike_id) || b.in_service_timer;
        if (b.in_service_timer && !activeTimers.has(b.bike_id)) runServiceTimer(b.bike_id, b.number_plate, b.timer_remaining_sec);
        return `<tr>
          <td><strong>${escapeText(b.bike_id)}</strong></td>
          <td><span class="plate">${escapeText(b.number_plate)}</span></td>
          <td><strong>${b.engine_cc}cc</strong></td>
          <td><span class="badge badge-blue">${escapeText(b.bike_type)}</span></td>
          <td><span class="badge badge-red">${b.maintenance_score}%</span></td>
          <td>${b.consecutive_rides}x</td>
          <td>${isTiming ? `<span class="badge badge-amber" id="timer-${escapeText(b.bike_id)}">In Service (${fmtMMSS(remSec)})</span>` : `<span class="badge badge-red">${escapeText(b.status)} (Locked)</span>`}</td>
          <td>${isTiming ? `<button class="btn btn-soft" style="padding:5px 10px;font-size:11px;" disabled>5:00 Bay Active</button>` : `<button class="btn btn-success" style="padding:5px 10px;font-size:12px;" onclick="sendSingleToService('${escapeText(b.bike_id)}', '${escapeText(b.number_plate)}')">Send to Service (5m) &rarr;</button>`}</td>
        </tr>`;
      }).join("");

    document.getElementById("tbl-watch").innerHTML = d.dispatch_next_queue.map(b => `
      <tr><td><strong>${escapeText(b.bike_id)}</strong></td><td><span class="plate">${escapeText(b.number_plate)}</span></td><td>${escapeText(b.bike_type)}</td><td><strong style="color:var(--amber);">${b.maintenance_score}%</strong></td><td>${b.total_rides}</td></tr>`).join("");

    document.getElementById("tbl-svc-logs").innerHTML = d.service_logs.map(l => `
      <tr><td><strong>${escapeText(l.bike_id)}</strong> <span class="plate">${escapeText(l.number_plate)}</span></td><td>${escapeText(l.bike_type)}</td><td>${l.pre_score}% &rarr; <strong style="color:var(--green);">${l.post_score}%</strong></td><td style="font-weight:700;color:var(--red);">₹${l.service_cost}</td><td><small>${escapeText(l.serviced_at)}</small></td></tr>`).join("");
  } catch (e) {
    document.getElementById("tbl-below50").innerHTML = `<tr><td colspan="8" style="color:var(--red);">Maintenance queue error: ${escapeText(e.message)} <button class="btn" onclick="loadMaintenance()">Retry</button></td></tr>`;
  }
}

async function sendSingleToService(bikeId, plate) {
  const res = await staffFetch(`/maintenance/start/${encodeURIComponent(bikeId)}`, { method: "POST" });
  const d = await res.json();
  if (!res.ok) return showToast(d.detail || "Cannot start service");
  showToast(d.message);
  await loadMaintenance();
  runServiceTimer(bikeId, plate, d.duration_seconds || 300);
}

async function sendAllToService() {
  const res = await staffFetch("/maintenance/start-all", { method: "POST" });
  const d = await res.json();
  if (!res.ok) return showToast(d.detail || "Cannot batch start service");
  showToast(d.message);
  await loadMaintenance();
  (d.bike_ids || []).forEach(bid => runServiceTimer(bid, bid, d.duration_seconds || 300));
}

async function loadBookings() {
  const body = document.getElementById("tbl-bookings");
  try {
    const res = await staffFetch("/bookings?status=active&limit=120");
    if (res.status === 401) return ensureStaffSession();
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const grouped = groupBookingsForView(data);
    const bkNavBtn = document.getElementById("nav-bookings-btn");
    if (bkNavBtn) bkNavBtn.textContent = `Bookings (${data.length})`;
    const bkCntBadge = document.getElementById("bookings-cnt-badge");
    if (bkCntBadge) bkCntBadge.textContent = `${data.length} Active Bikes (${grouped.length} Orders)`;
    body.innerHTML = grouped.length === 0
      ? `<tr><td colspan="8" style="text-align:center;color:var(--muted);">No active customer bookings right now.</td></tr>`
      : grouped.map(b => {
        const platesHtml = b.children.map(c => `<span class="plate">${escapeText(c.number_plate)}</span>`).join(" ");
        return `
        <tr>
          <td><strong>${escapeText(b.booking_id)}</strong>${b.isGroup ? `<br><span class="badge badge-blue">Group (${b.children.length} bikes)</span>` : ``}</td>
          <td>${platesHtml}${!b.isGroup ? ` <small style="color:var(--muted);">${escapeText(b.bike_id)}</small>` : ``}</td>
          <td>${b.isGroup ? `<span class="badge badge-blue">${fmtTierMix(b.tierCounts)}</span>` : `<span class="badge badge-blue">${escapeText(b.bike_type)}</span>`}</td>
          <td>${escapeText(b.user_name)}<br><small style="color:var(--muted);">${escapeText(b.user_phone || '')} &bull; ${escapeText(b.user_type)}</small></td>
          <td><strong>${escapeText(b.time_slot)}</strong><br><small style="color:var(--muted);">${b.booked_hours} hrs (${escapeText(b.booked_window)})</small></td>
          <td style="font-weight:800;color:var(--green);">${fmtInr(b.expected_money)} ${b.accrued_fine > 0 ? `<br><small style="color:var(--red);">(incl. ₹${b.accrued_fine} est. fine)</small>` : ''}</td>
          <td>${b.isGroup ? `<small>${b.children.length} bikes dispatched &ge;50%<br>Est. avg wear: -${b.est_wear_drop}%</small>` : `Start: <strong>${b.condition_at_start}%</strong><br><small style="color:var(--amber);">Est. Wear: -${b.est_wear_drop}% &rarr; <strong>${b.est_end_health}%</strong></small>`}</td>
          <td><span class="badge ${b.is_overdue ? 'badge-red' : 'badge-blue'}">${b.is_overdue ? 'Overdue +' + escapeText(b.overdue_hrs) + 'h' : (b.isGroup ? 'Group Riding (Return All)' : 'Active Ride')}</span></td>
        </tr>`;
      }).join("");
  } catch (e) {
    body.innerHTML = `<tr><td colspan="8" style="color:var(--red);">Unable to load bookings: ${escapeText(e.message)} <button class="btn" onclick="loadBookings()">Retry</button></td></tr>`;
  }
}

let inReturnCache = [];
let inReturnGrouped = [];
let custodyCache = [];
let custodyGrouped = [];
let selectedInspectOrder = null;
let selectedRecoveryOrder = null;
let verifyBusy = false;

async function loadInReturn() {
  try {
    const [irRes, dispRes] = await Promise.all([
      staffFetch("/bookings?status=in_return&limit=120"),
      staffFetch("/bookings?status=disputed&limit=120"),
    ]);
    if (irRes.status === 401) return ensureStaffSession();
    if (!irRes.ok || !dispRes.ok) throw new Error(`HTTP ${irRes.status}`);
    inReturnCache = await irRes.json();
    custodyCache = await dispRes.json();
    inReturnGrouped = groupBookingsForView(inReturnCache);
    custodyGrouped = groupBookingsForView(custodyCache);

    const irBtn = document.getElementById("nav-inreturn-btn");
    if (irBtn) irBtn.textContent = `In Return (${inReturnCache.length})`;
    document.getElementById("custody-cnt-badge").textContent = `${custodyCache.length} In Custody Hold`;

    document.getElementById("tbl-inreturn").innerHTML = inReturnGrouped.length === 0
      ? `<tr><td colspan="8" style="text-align:center;color:var(--muted);">No bikes waiting in physical return inspection queue.</td></tr>`
      : inReturnGrouped.map((b, idx) => {
        const platesHtml = b.children.map(c => `<span class="plate">${escapeText(c.number_plate)}</span>`).join(" ");
        return `
        <tr style="cursor:pointer;" onclick="openInspectBox(${idx})">
          <td><strong>${escapeText(b.booking_id)}</strong>${b.isGroup ? `<br><span class="badge badge-blue">Group (${b.children.length} bikes)</span>` : ``}</td>
          <td>${platesHtml}${!b.isGroup ? ` <small style="color:var(--muted);">${escapeText(b.bike_id)}</small>` : ``}</td>
          <td>${b.isGroup ? `<span class="badge badge-blue">${fmtTierMix(b.tierCounts)}</span>` : `<span class="badge badge-blue">${escapeText(b.bike_type)} (${b.engine_cc}cc)</span>`}</td>
          <td>${escapeText(b.user_name)}<br><small style="color:var(--muted);">${escapeText(b.user_phone || '')}</small></td>
          <td>${b.actual_hours || b.booked_hours} hrs <small style="color:var(--muted);">(booked ${b.booked_hours}h)</small></td>
          <td style="font-weight:700;color:var(--green);">${fmtInr(b.expected_money)} ${b.accrued_fine > 0 ? `<br><small style="color:var(--red);">incl. ₹${b.accrued_fine} fine</small>` : ''}</td>
          <td><small>${escapeText(b.return_time || '--')}</small></td>
          <td><button class="btn btn-primary" style="padding:5px 11px;font-size:12px;" onclick="event.stopPropagation(); openInspectBox(${idx})">${b.isGroup ? 'Inspect All' : 'Inspect'} &rarr;</button></td>
        </tr>`;
      }).join("");

    document.getElementById("tbl-custody").innerHTML = custodyGrouped.length === 0
      ? `<tr><td colspan="6" style="text-align:center;color:var(--muted);">No missing bikes in custody hold.</td></tr>`
      : custodyGrouped.map((b, idx) => {
        const platesHtml = b.children.map(c => `<span class="plate">${escapeText(c.number_plate)}</span>`).join(" ");
        return `
        <tr>
          <td><strong>${escapeText(b.booking_id)}</strong>${b.isGroup ? `<br><span class="badge badge-red">Group (${b.children.length})</span>` : ``}</td>
          <td>${platesHtml}</td>
          <td>${escapeText(b.user_name)}<br><small style="color:var(--muted);">${escapeText(b.user_phone || '')}</small></td>
          <td><small style="color:var(--red);">${escapeText(b.inspection_notes)}</small></td>
          <td><span class="badge badge-red">${escapeText(b.bike_status || 'custody_hold')}</span></td>
          <td><button class="btn btn-success" style="padding:5px 11px;font-size:12px;" onclick="openRecoveryBox(${idx})">${b.isGroup ? 'Recover Group' : 'Mark Recovered'} &rarr;</button></td>
        </tr>`;
      }).join("");
  } catch (e) {
    document.getElementById("tbl-inreturn").innerHTML = `<tr><td colspan="8" style="color:var(--red);">Unable to load return queue: ${escapeText(e.message)} <button class="btn" onclick="loadInReturn()">Retry</button></td></tr>`;
  }
}

function openInspectBox(idx) {
  const b = inReturnGrouped[idx];
  if (!b) return;
  selectedInspectOrder = b;
  document.getElementById("inspect-box").style.display = "block";
  document.getElementById("damage-entry-panel").style.display = "none";
  document.getElementById("insp-damage-amt").value = "0";
  document.getElementById("insp-notes").value = "";
  const platesHtml = b.children.map(c => `<span class="plate">${escapeText(c.number_plate)}</span>`).join(" ");
  document.getElementById("insp-summary").innerHTML = `
    <div style="background:#fff;padding:10px 12px;border-radius:10px;border:1px solid var(--border);"><small style="color:var(--muted);">${b.isGroup ? `Group Order (${b.children.length} Bikes)` : 'Booking / Bike'}</small><br><strong>${escapeText(b.booking_id)}</strong><br>${platesHtml}</div>
    <div style="background:#fff;padding:10px 12px;border-radius:10px;border:1px solid var(--border);"><small style="color:var(--muted);">Customer</small><br><strong>${escapeText(b.user_name)}</strong><br><small>${escapeText(b.user_phone || '')}</small></div>
    <div style="background:#fff;padding:10px 12px;border-radius:10px;border:1px solid var(--border);"><small style="color:var(--muted);">Hours &amp; Est. Health</small><br><strong>${b.actual_hours || b.booked_hours} hrs</strong> &bull; ${b.est_end_health}%</div>
    <div style="background:#fff;padding:10px 12px;border-radius:10px;border:1px solid var(--border);"><small style="color:var(--muted);">Total Fare + Late Fine</small><br><strong style="color:var(--green);">${fmtInr(b.expected_money)}</strong></div>`;
  document.getElementById("inspect-box").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function chooseReturnYes() { document.getElementById("damage-entry-panel").style.display = "block"; }

async function submitVerifyReturn(returned) {
  if (!selectedInspectOrder || verifyBusy) return;
  verifyBusy = true;
  document.getElementById("btn-ret-yes").disabled = true;
  document.getElementById("btn-ret-no").disabled = true;
  document.getElementById("btn-ret-finalize").disabled = true;

  try {
    const dmg = returned ? parseFloat(document.getElementById("insp-damage-amt").value || "0") : 0;
    const notes = document.getElementById("insp-notes").value.trim();
    const url = selectedInspectOrder.isGroup
      ? `/bookings/group/${encodeURIComponent(selectedInspectOrder.group_booking_id)}/verify-return`
      : `/bookings/${encodeURIComponent(selectedInspectOrder.booking_id)}/verify-return`;
    const res = await staffFetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ returned, damage_cost: dmg, notes }),
    });
    const d = await res.json();
    if (res.ok) {
      showToast(d.message);
      document.getElementById("inspect-box").style.display = "none";
      selectedInspectOrder = null;
      await loadInReturn();
      loadDashboard();
    } else {
      showToast(d.detail || "Verification failed");
    }
  } finally {
    verifyBusy = false;
    document.getElementById("btn-ret-yes").disabled = false;
    document.getElementById("btn-ret-no").disabled = false;
    document.getElementById("btn-ret-finalize").disabled = false;
  }
}

function openRecoveryBox(idx) {
  const b = custodyGrouped[idx];
  if (!b) return;
  selectedRecoveryOrder = b;
  document.getElementById("recovery-box").style.display = "block";
  const label = b.isGroup ? `Group ${b.group_booking_id} (${b.children.length} bikes)` : `${b.number_plate} (${b.booking_id})`;
  document.getElementById("rec-title").textContent = `Recover Missing Vehicle(s): ${label}`;
  document.getElementById("rec-damage-amt").value = "0";
  document.getElementById("rec-notes").value = "";
}

async function submitRecoverMissing() {
  if (!selectedRecoveryOrder) return;
  const dmg = parseFloat(document.getElementById("rec-damage-amt").value || "0");
  const notes = document.getElementById("rec-notes").value.trim();
  const url = selectedRecoveryOrder.isGroup
    ? `/bookings/group/${encodeURIComponent(selectedRecoveryOrder.group_booking_id)}/recover-missing`
    : `/bookings/${encodeURIComponent(selectedRecoveryOrder.booking_id)}/recover-missing`;
  const res = await staffFetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ damage_cost: dmg, notes }),
  });
  const d = await res.json();
  if (res.ok) {
    showToast(d.message);
    document.getElementById("recovery-box").style.display = "none";
    selectedRecoveryOrder = null;
    await loadInReturn();
    loadDashboard();
  } else {
    showToast(d.detail || "Recovery failed");
  }
}

async function loadVendors() {
  const grid = document.getElementById("vendor-cards-grid");
  try {
    const res = await staffFetch("/vendors");
    if (res.status === 401) return ensureStaffSession();
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    grid.innerHTML = data.map(v => {
      const due = Number(v.amount_due || v.monthly_contract || 0);
      const paid = Number(v.amount_paid || 0);
      const left = Number(v.amount_left ?? Math.max(0, due - paid));
      const pct = due > 0 ? Math.min(100, Math.round((paid / due) * 100)) : 100;
      return `
      <div class="vendor-tile">
        <div>
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span class="badge badge-blue">${escapeText(v.vendor_id)} &bull; ${escapeText(v.city)}</span>
            <span class="badge badge-green">${v.fleet_split_pct}% Fleet Split</span>
          </div>
          <h3 style="font-size:16px;font-weight:800;margin-top:10px;color:var(--text);">${escapeText(v.name)}</h3>
          <div style="font-size:12px;color:var(--muted);margin-top:2px;">Contact: ${escapeText(v.contact)} &bull; ${v.live_bike_count || v.bikes_supplied} Bikes</div>
        </div>

        <div style="background:var(--surface-soft);border-radius:12px;padding:12px;font-size:12px;display:grid;grid-template-columns:1fr 1fr;gap:8px;">
          <div><span style="color:var(--muted);">Total Cycle Due:</span><br><strong>${fmtInr(due)}</strong></div>
          <div><span style="color:var(--muted);">Paid So Far:</span><br><strong style="color:var(--green);">${fmtInr(paid)} (${pct}%)</strong></div>
          <div><span style="color:var(--muted);">Amount Left:</span><br><strong style="color:${left > 0 ? 'var(--red)' : 'var(--green)'};font-size:14px;">${fmtInr(left)}</strong></div>
          <div><span style="color:var(--muted);">Deadline:</span><br><strong>${escapeText(v.payment_deadline || '--')}</strong> <small style="color:var(--amber);">(${v.days_to_deadline ?? 0}d left)</small></div>
        </div>

        <div>
          <div class="meter" style="width:100%;height:8px;margin-bottom:10px;"><span style="width:${pct}%;background:var(--green);"></span></div>
          <div style="display:flex;gap:8px;align-items:center;">
            <input id="pay-amt-${escapeText(v.vendor_id)}" type="number" min="0.01" step="0.01" max="${left}" value="${Math.min(50000, Math.round(left))}" placeholder="Enter ₹ amount" style="flex:1;margin:0;" ${left <= 0 ? 'disabled' : ''}>
            <button class="btn btn-primary" onclick="payoutVendor('${escapeText(v.vendor_id)}')" ${left <= 0 ? 'disabled' : ''}>
              ${left <= 0 ? 'Paid Full' : 'Pay Now &rarr;'}
            </button>
          </div>
        </div>
      </div>`;
    }).join("");
  } catch (e) {
    grid.innerHTML = `<div class="card" style="color:var(--red);">Unable to load vendors: ${escapeText(e.message)} <button class="btn" onclick="loadVendors()">Retry</button></div>`;
  }
}

async function payoutVendor(vid) {
  const amt = parseFloat(document.getElementById(`pay-amt-${vid}`)?.value || "0");
  if (!Number.isFinite(amt) || amt <= 0) return showToast("Enter a valid payment amount");
  const idemKey = crypto.randomUUID ? crypto.randomUUID() : `vp-${Date.now()}`;
  const res = await staffFetch(`/vendors/${encodeURIComponent(vid)}/payout`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Idempotency-Key": idemKey },
    body: JSON.stringify({ amount: amt, idempotency_key: idemKey })
  });
  const d = await res.json();
  if (res.ok) { showToast(d.message); loadVendors(); loadDashboard(); }
  else showToast(d.detail || "Payment rejected");
}

async function addVendor() {
  const payload = {
    name: document.getElementById("nv-name").value.trim(),
    contact: document.getElementById("nv-contact").value.trim(),
    bikes_supplied: parseInt(document.getElementById("nv-bikes").value || "50", 10),
    hire_rate_day_avg: parseFloat(document.getElementById("nv-rate").value || "48"),
  };
  if (!payload.name) return showToast("Enter vendor name");
  const res = await staffFetch("/vendors", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload)
  });
  if (res.ok) { showToast("New vendor added to MySQL"); loadVendors(); document.getElementById("nv-name").value = ""; }
}

let pricingCache = [];
async function loadPricing() {
  const res = await staffFetch("/pricing");
  if (!res.ok) return;
  pricingCache = await res.json();
  document.getElementById("tbl-pricing").innerHTML = pricingCache.map((p, idx) => `
    <tr>
      <td><strong>${escapeText(p.display_name)}</strong> <small style="color:var(--muted);">(${escapeText(p.tier_key)})</small></td>
      <td><input id="pi-${idx}" type="number" step="0.01" value="${p.individual_rate}" style="width:85px;"></td>
      <td><input id="pg-${idx}" type="number" step="0.01" value="${p.group_rate}" style="width:85px;"></td>
      <td><input id="pc-${idx}" type="number" step="0.01" value="${p.community_rate}" style="width:85px;"></td>
      <td><input id="pv-${idx}" type="number" step="0.01" value="${p.vendor_hire_day}" style="width:85px;"></td>
      <td><input id="ps-${idx}" type="number" step="0.1" value="${p.surge_multiplier}" style="width:70px;"></td>
    </tr>`).join("");
}

async function savePricing() {
  const tiers = pricingCache.map((p, idx) => ({
    tier_key: p.tier_key,
    individual_rate: parseFloat(document.getElementById(`pi-${idx}`).value || 0),
    group_rate: parseFloat(document.getElementById(`pg-${idx}`).value || 0),
    community_rate: parseFloat(document.getElementById(`pc-${idx}`).value || 0),
    vendor_hire_day: parseFloat(document.getElementById(`pv-${idx}`).value || 0),
    fine_per_hour: 50.0,
    surge_multiplier: parseFloat(document.getElementById(`ps-${idx}`).value || 1.0)
  }));
  const res = await staffFetch("/pricing", {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ tiers })
  });
  if (res.ok) showToast("Pricing updated in MySQL & synced live to Customer Portal!");
}

let monthlyPassPlanCache = [];
async function loadMonthlyPassPlans() {
  const body = document.getElementById("tbl-monthly-pass-plans");
  const res = await staffFetch("/monthly-pass-plans");
  if (!res.ok) return;
  monthlyPassPlanCache = await res.json();
  body.replaceChildren();
  monthlyPassPlanCache.forEach((plan, index) => {
    const row = document.createElement("tr");
    const c1 = document.createElement("td"); c1.textContent = plan.display_name;
    const c2 = document.createElement("td"); c2.textContent = `${plan.engine_cc}cc`;
    const c3 = document.createElement("td");
    const inp = document.createElement("input");
    inp.type = "number"; inp.min = "0.01"; inp.step = "0.01";
    inp.id = `monthly-pass-price-${index}`; inp.value = plan.monthly_price ?? ""; inp.placeholder = "Disabled"; inp.style.width = "130px";
    c3.appendChild(inp);
    row.append(c1, c2, c3);
    body.appendChild(row);
  });
}

async function saveMonthlyPassPlans() {
  const plans = [];
  for (let i = 0; i < monthlyPassPlanCache.length; i += 1) {
    const raw = document.getElementById(`monthly-pass-price-${i}`).value.trim();
    const price = raw === "" ? null : Number(raw);
    if (price !== null && (!Number.isFinite(price) || price <= 0)) return showToast("Price must be > 0 or blank.");
    plans.push({ bike_type: monthlyPassPlanCache[i].bike_type, monthly_price: price });
  }
  const res = await staffFetch("/monthly-pass-plans", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ plans }) });
  const d = await res.json();
  if (res.ok) { showToast(d.message); loadMonthlyPassPlans(); }
}

async function loadMonthlyPassRequests() {
  const body = document.getElementById("tbl-monthly-pass-requests");
  const res = await staffFetch("/monthly-passes");
  if (!res.ok) return;
  const reqs = await res.json();
  body.replaceChildren();
  if (reqs.length === 0) {
    body.innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--muted);">No monthly pass requests yet.</td></tr>`;
    return;
  }
  reqs.forEach(pass => {
    const row = document.createElement("tr");
    const c1 = document.createElement("td"); c1.textContent = `${pass.user_name} · ${pass.user_phone}`;
    const c2 = document.createElement("td"); c2.textContent = `${pass.display_name} · ${fmtInr(pass.monthly_price)}`;
    const c3 = document.createElement("td"); c3.textContent = pass.status.replace("_", " ");
    const c4 = document.createElement("td"); c4.textContent = `${pass.days_used} days`;
    const c5 = document.createElement("td");
    const addBtn = (lbl, act, msg) => {
      const b = document.createElement("button"); b.className = "btn btn-soft"; b.textContent = lbl; b.style.marginRight = "5px";
      b.onclick = () => updateMonthlyPass(pass.pass_id, act, msg);
      c5.appendChild(b);
    };
    if (pass.status === "pending") { addBtn("Confirm payment & activate", "activate", "Activate pass?"); addBtn("Decline", "cancel", "Decline request?"); }
    else if (pass.status === "cancel_requested") { addBtn("Approve cancel", "cancel", "Cancel pass?"); addBtn("Keep active", "keep-active", "Keep pass active?"); }
    else if (pass.status === "active") { addBtn("Cancel pass", "cancel", "Cancel active pass?"); }
    row.append(c1, c2, c3, c4, c5);
    body.appendChild(row);
  });
}

async function updateMonthlyPass(passId, action, msg) {
  if (!confirm(msg)) return;
  const res = await staffFetch(`/monthly-passes/${encodeURIComponent(passId)}/${action}`, { method: "POST" });
  const d = await res.json();
  if (res.ok) { showToast(d.message); loadMonthlyPassRequests(); if (action === "activate") loadDashboard(); }
  else showToast(d.detail || "Update failed");
}

// Initial Load + Auth Verification + 4s Auto Sync
(async function initConsole() {
  updateCornerWeather();
  setInterval(updateCornerWeather, 15000);
  const ok = await ensureStaffSession();
  if (ok) {
    loadDashboard();
    loadDemandOverview();
  }
  setInterval(() => {
    if (!staffInfo) return;
    if (document.getElementById("page-overview").classList.contains("active")) loadDashboard();
    else if (document.getElementById("page-customers").classList.contains("active")) loadCustomers();
    else refreshCustomerCount();
  }, 4000);
})();
