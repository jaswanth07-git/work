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
let currentRole = "individual";
let activeModalTier = null;
let pendingRentTier = null;
let pendingBookingIdemKey = "";
let bookingBusy = false;
let returnBusy = false;
let tierLookup = {};
let loggedInUser = JSON.parse(localStorage.getItem("bf_customer") || sessionStorage.getItem("bf_customer") || "null");
let customerToken = localStorage.getItem("bf_customer_token") || sessionStorage.getItem("bf_customer_token") || "";
let groupBasket = {}; // { tier_key: { tier_key, display_name, engine_cc, qty, effRate } }

const CARD_STYLES = {
  "110cc": { bg: "linear-gradient(160deg, #d96b27 0%, #9a3412 100%)", desc: "Nimble city commuter built for traffic filtering and daily errands.", color: "#fed7aa" },
  "125cc": { bg: "linear-gradient(160deg, #0f766e 0%, #115e59 100%)", desc: "Extra mid-range punch and refined comfort for daily metro commutes.", color: "#99f6e4" },
  "150cc": { bg: "linear-gradient(160deg, #334155 0%, #0f172a 100%)", desc: "Crisp street sport handling, digital cluster, and agile cornering.", color: "#cbd5e1" },
  "440cc": { bg: "linear-gradient(160deg, #275338 0%, #143622 100%)", desc: "Steady torque and a relaxed riding position for long city cruises.", color: "#bbf7d0" },
  "650cc": { bg: "linear-gradient(160deg, #1e3a5f 0%, #09152b 100%)", desc: "Twin-cylinder highway powerhouse for touring and weekend escapes.", color: "#f97316" },
  "110cc_community": { bg: "linear-gradient(160deg, #645862 0%, #3f3842 100%)", desc: "Heavy-duty utility rack fleet priced for delivery partners — open to all riders.", color: "#fde047" }
};

function escapeText(v) {
  return String(v ?? "").replace(/[&<>"']/g, ch => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[ch]);
}

function apiFetch(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (customerToken) headers["X-Customer-Token"] = customerToken;
  return fetch(`${API}${path}`, {
    ...options,
    headers,
    credentials: "include",
  });
}

function bikeSvg(tier, accent) {
  const isComm = tier === "110cc_community";
  return `<svg viewBox="0 0 220 130" width="185" height="115" fill="none">
    <circle cx="52" cy="96" r="24" stroke="#18181b" stroke-width="7" fill="rgba(255,255,255,0.08)"/>
    <circle cx="52" cy="96" r="9" fill="#e5e7eb"/>
    <circle cx="168" cy="96" r="24" stroke="#18181b" stroke-width="7" fill="rgba(255,255,255,0.08)"/>
    <circle cx="168" cy="96" r="9" fill="#e5e7eb"/>
    <path d="M52 96 L88 64 L138 64 L168 96" stroke="#e5e7eb" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>
    <path d="M88 64 L118 46 L146 58 L138 64 Z" fill="${accent}"/>
    <path d="M138 64 L152 38 L166 40" stroke="#f8fafc" stroke-width="5" stroke-linecap="round"/>
    <circle cx="165" cy="48" r="6" fill="#fef08a"/>
    <path d="M72 64 Q85 52 106 58 L112 66 L74 68 Z" fill="#18181b"/>
    ${isComm ? `<rect x="44" y="34" width="32" height="24" rx="4" fill="#facc15" stroke="#18181b" stroke-width="2.5"/>` : ``}
  </svg>`;
}

function showToast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 3200);
}

function tickClock() {
  document.getElementById("corner-clock").textContent = new Date().toLocaleTimeString("en-IN", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true
  });
}
setInterval(tickClock, 1000);
tickClock();

async function refreshCornerWeather() {
  try {
    const r = await apiFetch("/weather/current");
    if (!r.ok) throw new Error();
    const w = await r.json();
    document.getElementById("corner-temp").textContent = `${w.temp_c}°C`;
    document.getElementById("corner-cond").textContent = `${w.condition} • ${w.date_label}`;
    document.getElementById("corner-weather-card").title = `${w.source} (${w.city})`;
  } catch (e) {
    document.getElementById("corner-cond").textContent = "Reference Time";
  }
}

function clearCustomerSessionLocal() {
  loggedInUser = null;
  customerToken = "";
  localStorage.removeItem("bf_customer");
  localStorage.removeItem("bf_customer_token");
  sessionStorage.removeItem("bf_customer");
  sessionStorage.removeItem("bf_customer_token");
  applyAuthUI();
}

function applyAuthUI() {
  const chip = document.getElementById("user-chip-wrap");
  const btnRet = document.getElementById("btn-return-bike");
  const btnLogin = document.getElementById("btn-login");
  const btnLogout = document.getElementById("btn-logout");

  if (loggedInUser) {
    chip.style.display = "inline-flex";
    btnRet.style.display = "inline-flex";
    btnLogout.style.display = "inline-flex";
    btnLogin.style.display = "none";
    document.getElementById("hdr-user-lbl").textContent = `${loggedInUser.name} • ${loggedInUser.phone}`;
    refreshMyBookingCount();
  } else {
    chip.style.display = "none";
    btnRet.style.display = "none";
    btnLogout.style.display = "none";
    btnLogin.style.display = "inline-flex";
  }
}

async function refreshMyBookingCount() {
  if (!loggedInUser) return;
  try {
    const res = await apiFetch(`/bookings/my?user_id=${encodeURIComponent(loggedInUser.user_id)}&status=active`);
    if (res.status === 401) { clearCustomerSessionLocal(); return; }
    if (!res.ok) return;
    const list = await res.json();
    document.getElementById("hdr-ret-cnt").textContent = `(${list.length})`;
  } catch (e) {}
}

function openLoginModal(nextTierKey) {
  pendingRentTier = nextTierKey;
  setAuthMode("login");
  document.getElementById("login-modal").classList.add("open");
}

function closeLoginModal() {
  document.getElementById("login-modal").classList.remove("open");
  pendingRentTier = null;
}

function setAuthMode(mode) {
  const isLogin = mode === "login";
  document.getElementById("login-form").hidden = !isLogin;
  document.getElementById("signup-form").hidden = isLogin;
  document.getElementById("tab-login").classList.toggle("active", isLogin);
  document.getElementById("tab-signup").classList.toggle("active", !isLogin);
}

async function submitCustomerAuth(mode) {
  const isSignup = mode === "signup";
  const name = document.getElementById(isSignup ? "s-name" : "l-name").value.trim();
  const phone = document.getElementById(isSignup ? "s-phone" : "l-phone").value.trim();
  const preferred_role = isSignup ? document.getElementById("s-role").value : currentRole;
  const btn = document.getElementById(isSignup ? "btn-signup-submit" : "btn-login-submit");

  if (!name || !phone) {
    showToast("Please enter both your Name and Phone Number.");
    return;
  }
  btn.disabled = true;
  try {
    const res = await apiFetch(`/auth/${isSignup ? "customer-signup" : "customer-login"}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(isSignup ? { name, phone, preferred_role } : { name, phone }),
    });
    const d = await res.json();
    if (!res.ok) {
      showToast(d.detail || "Authentication failed");
      return;
    }
    loggedInUser = d.user;
    customerToken = d.customer_token || "";
    localStorage.setItem("bf_customer", JSON.stringify(loggedInUser));
    if (customerToken) localStorage.setItem("bf_customer_token", customerToken);
    sessionStorage.setItem("bf_customer", JSON.stringify(loggedInUser));
    if (customerToken) sessionStorage.setItem("bf_customer_token", customerToken);
    showToast(`${d.message} (Active rides: ${d.active_bookings_count})`);

    const targetTier = pendingRentTier;
    closeLoginModal();
    applyAuthUI();
    await loadDeck();
    if (targetTier) openRentModal(targetTier);
  } catch (e) {
    showToast("Unable to connect to BikeFlow API.");
  } finally {
    btn.disabled = false;
  }
}

async function logoutCustomer() {
  try { await apiFetch("/auth/customer-logout", { method: "POST" }); } catch (e) {}
  clearCustomerSessionLocal();
  loadDeck();
  showToast("Signed out.");
}

function setRole(role, btn) {
  currentRole = role;
  document.querySelectorAll(".seg-btn").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  if (role !== "group") groupBasket = {};
  updateGroupBasketChip();
  loadDeck();
}

function getGroupBasketTotalQty() {
  return Object.values(groupBasket).reduce((s, it) => s + it.qty, 0);
}

function updateGroupBasketChip() {
  const chip = document.getElementById("btn-group-basket");
  const totalQty = getGroupBasketTotalQty();
  if (chip) {
    chip.style.display = (currentRole === "group" && totalQty > 0) ? "inline-flex" : "none";
    document.getElementById("hdr-basket-cnt").textContent = `(${totalQty})`;
  }
}

function renderGroupBasketInsideModal() {
  const listEl = document.getElementById("group-basket-list");
  if (!listEl) return;
  const items = Object.values(groupBasket);
  if (!items.length) {
    listEl.innerHTML = `<span style="color:#78716c;">Tip: Set qty &amp; click <strong>+ Add &amp; Pick More Tiers</strong> to combine e.g. 2&times; 110cc + 3&times; 650cc in one booking.</span>`;
    return;
  }
  listEl.innerHTML = `<div style="font-weight:700;color:#9a3412;margin-bottom:5px;">Bikes queued in your Group Basket:</div>` +
    items.map(it => `
      <div style="display:flex;justify-content:space-between;align-items:center;padding:4px 8px;background:#fff;border-radius:8px;border:1px solid #fed7aa;margin-bottom:4px;">
        <span><strong>${it.qty}&times;</strong> ${escapeText(it.display_name)} (${it.engine_cc}cc) &mdash; ₹${it.effRate}/hr</span>
        <button type="button" style="border:none;background:none;color:#b91c1c;font-weight:800;cursor:pointer;padding:2px 6px;" onclick="removeFromGroupBasket('${escapeText(it.tier_key)}')">&times;</button>
      </div>`).join("");
}

function removeFromGroupBasket(tierKey) {
  delete groupBasket[tierKey];
  updateGroupBasketChip();
  renderGroupBasketInsideModal();
  updateFareEstimate();
}

function addCurrentTierToGroupBasket() {
  if (!activeModalTier) return;
  const qty = Math.max(1, parseInt(document.getElementById("m-qty").value || "1", 10));
  if (qty > activeModalTier.avail) {
    showToast(`Only ${activeModalTier.avail} bikes available in ${activeModalTier.display_name}.`);
    return;
  }
  const existing = groupBasket[activeModalTier.tier_key]?.qty || 0;
  const newQty = Math.min(activeModalTier.avail, existing + qty);
  groupBasket[activeModalTier.tier_key] = {
    tier_key: activeModalTier.tier_key,
    display_name: activeModalTier.display_name,
    engine_cc: activeModalTier.engine_cc,
    qty: newQty,
    effRate: activeModalTier.effRate,
  };
  updateGroupBasketChip();
  showToast(`Added ${newQty}x ${activeModalTier.display_name} to Group Basket. Select another tier or checkout!`);
  closeModal();
}

function openGroupBasketModal() {
  const firstItem = Object.values(groupBasket)[0];
  if (firstItem && tierLookup[firstItem.tier_key]) openRentModal(firstItem.tier_key);
}

function resolveDisplayRate(tier) {
  const col = currentRole === "community" ? "community_rate" : (currentRole === "group" ? "group_rate" : "individual_rate");
  let raw = Number(tier[col] || 0);
  if (raw <= 0) raw = Number(tier.community_rate || 0) > 0 ? Number(tier.community_rate) : Number(tier.individual_rate || 0);
  return Math.round(raw * (tier.surge_multiplier || 1.0));
}

async function loadDeck() {
  try {
    const [pRes, cRes] = await Promise.all([apiFetch("/pricing"), apiFetch("/catalog/availability")]);
    if (!pRes.ok || !cRes.ok) {
      let msg = "Unable to load bike catalog";
      try {
        const errBody = await (!pRes.ok ? pRes : cRes).json();
        if (errBody && errBody.detail) msg = errBody.detail;
      } catch (_) {}
      throw new Error(msg);
    }
    const pricing = await pRes.json();
    const cat = await cRes.json();

    const stats = {};
    (cat.fleet_by_type || []).forEach(x => { stats[x.bike_type] = x; });
    document.getElementById("total-ready-lbl").textContent = `${cat.available_bikes.toLocaleString()} bikes ready to ride right now`;
    document.getElementById("c-dot").style.background = "#16a34a";
    document.getElementById("c-status").textContent = loggedInUser
      ? `Signed in as ${loggedInUser.name} — all tiers (Regular & Community) unlocked.`
      : "Sign in with your Name & Phone to rent a bike or click Return Bike.";

    tierLookup = {};
    // ZERO account-type lockouts: all 6 tiers remain open for every user!
    document.getElementById("deck-stage").innerHTML = pricing.map(t => {
      const st = stats[t.tier_key] || { available: 0, total: 0 };
      const isComm = t.category === "community";
      const effRate = resolveDisplayRate(t);
      const pct = st.total > 0 ? Math.round((Number(st.available) / Number(st.total)) * 100) : 0;
      const meta = CARD_STYLES[t.tier_key] || CARD_STYLES["110cc"];
      const availCount = Number(st.available || 0);

      tierLookup[t.tier_key] = { ...t, effRate, avail: availCount };

      return `
        <div class="bike-card" style="background:${meta.bg};" onclick="openRentModal('${escapeText(t.tier_key)}')">
          <div class="card-top-pills">
            <span class="cc-pill">${t.engine_cc}cc</span>
            ${isComm ? `<span class="tag-pill">Utility / Open All</span>` : ``}
          </div>

          <div class="card-illus">${bikeSvg(t.tier_key, meta.color)}</div>

          <div class="card-bottom">
            <div class="card-title-row">
              <div>
                <div class="card-name">${escapeText(t.display_name)}</div>
                <div class="card-avail">${availCount} of ${st.total} available</div>
              </div>
              <div class="card-price">₹${effRate}<small>per hour</small></div>
            </div>

            <div class="card-reveal">
              <div class="card-desc">${meta.desc}</div>
              <div class="cap-bar"><span style="width:${pct}%;"></span></div>
              <button class="rent-btn" ${availCount === 0 ? 'disabled' : ''} onclick="event.stopPropagation(); openRentModal('${escapeText(t.tier_key)}')">
                ${availCount === 0 ? 'Unavailable' : (loggedInUser ? 'Rent now &#x2197;' : 'Sign in &amp; Rent &#x2197;')}
              </button>
            </div>
          </div>
        </div>
      `;
    }).join("");
  } catch (e) {
    document.getElementById("c-dot").style.background = "#dc2626";
    const errText = (e && e.message && e.message !== "Failed to fetch")
      ? escapeText(e.message)
      : "API Offline — Start FastAPI server to rent live bikes.";
    document.getElementById("c-status").innerHTML = `${errText} <button class="hdr-btn" style="padding:3px 10px;font-size:11px;margin-left:8px;" onclick="loadDeck()">Retry</button>`;
  }
}

function openRentModal(tierKey) {
  if (!loggedInUser) {
    showToast("Please sign in with Name & Phone Number first!");
    openLoginModal(tierKey);
    return;
  }
  const t = tierLookup[tierKey];
  if (!t || t.avail < 1) {
    showToast("No bikes in this tier are currently available.");
    return;
  }
  activeModalTier = t;
  pendingBookingIdemKey = crypto.randomUUID ? crypto.randomUUID() : `bk-${Date.now()}-${Math.random()}`;
  document.getElementById("modal-form-view").style.display = "block";
  document.getElementById("modal-success-view").style.display = "none";
  const ferr = document.getElementById("m-form-error");
  if (ferr) { ferr.style.display = "none"; ferr.textContent = ""; }
  document.getElementById("m-tier-badge").textContent = `${t.engine_cc}cc • ${currentRole} rate`;
  document.getElementById("m-title").textContent = currentRole === "group" ? `Group Order — ${t.display_name}` : t.display_name;
  document.getElementById("m-sub").textContent = `₹${t.effRate}/hr • ${t.avail} healthy units available right now`;
  document.getElementById("m-auth-rider").textContent = `${loggedInUser.name} (${loggedInUser.phone})`;

  const grpBox = document.getElementById("group-controls-box");
  const qtyInput = document.getElementById("m-qty");
  if (currentRole === "group") {
    grpBox.style.display = "block";
    qtyInput.max = String(t.avail);
    qtyInput.value = groupBasket[tierKey] ? "0" : "1";
    renderGroupBasketInsideModal();
  } else {
    grpBox.style.display = "none";
    qtyInput.value = "1";
  }
  updateFareEstimate();
  document.getElementById("booking-modal").classList.add("open");
}

function buildEffectiveGroupItems() {
  const merged = {};
  for (const it of Object.values(groupBasket)) merged[it.tier_key] = { ...it };
  if (activeModalTier) {
    const qty = parseInt(document.getElementById("m-qty")?.value || "0", 10);
    if (Number.isFinite(qty) && qty > 0) {
      merged[activeModalTier.tier_key] = {
        tier_key: activeModalTier.tier_key,
        display_name: activeModalTier.display_name,
        engine_cc: activeModalTier.engine_cc,
        qty: (merged[activeModalTier.tier_key]?.qty || 0) + qty,
        effRate: activeModalTier.effRate,
      };
    }
  }
  return Object.values(merged);
}

function updateFareEstimate() {
  if (!activeModalTier) return;
  let hrs = parseFloat(document.getElementById("m-hours").value || "1");
  if (!Number.isFinite(hrs) || hrs < 1) hrs = 1;
  if (hrs > 24) hrs = 24;
  if (currentRole === "group") {
    const items = buildEffectiveGroupItems();
    const totBikes = items.reduce((s, it) => s + it.qty, 0);
    const totRate = items.reduce((s, it) => s + it.qty * it.effRate, 0);
    document.getElementById("m-est-label").textContent = `Group Total (${totBikes} bike${totBikes === 1 ? "" : "s"} × ${hrs}h)`;
    document.getElementById("m-est-fare").textContent = `₹${(totRate * hrs).toLocaleString("en-IN")}`;
    document.getElementById("btn-confirm-booking").textContent = `Confirm Group Booking (${totBikes} Bikes) →`;
  } else {
    document.getElementById("m-est-label").textContent = "Estimated Total Fare";
    document.getElementById("m-est-fare").textContent = `₹${(activeModalTier.effRate * hrs).toLocaleString("en-IN")}`;
    document.getElementById("btn-confirm-booking").textContent = "Confirm & Assign Number Plate →";
  }
}

function closeModal() {
  if (!bookingBusy) document.getElementById("booking-modal").classList.remove("open");
}

async function confirmModalBooking() {
  if (!activeModalTier || !loggedInUser || bookingBusy) return;
  const hrs = parseFloat(document.getElementById("m-hours").value);
  if (!Number.isFinite(hrs) || hrs < 1 || hrs > 24) {
    showToast("Rental duration must be between 1 and 24 hours.");
    return;
  }

  const btn = document.getElementById("btn-confirm-booking");
  bookingBusy = true;
  btn.disabled = true;

  try {
    if (currentRole === "group") {
      const items = buildEffectiveGroupItems();
      if (!items.length) {
        showToast("Select at least 1 bike for your group booking.");
        return;
      }
      const res = await apiFetch("/bookings/group", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Idempotency-Key": pendingBookingIdemKey },
        body: JSON.stringify({
          user_id: loggedInUser.user_id,
          user_name: loggedInUser.name,
          phone: loggedInUser.phone,
          user_type: "group",
          items: items.map(it => ({ bike_type: it.tier_key, quantity: it.qty })),
          booked_hours: hrs,
          idempotency_key: pendingBookingIdemKey,
        }),
      });
      const d = await res.json();
      if (!res.ok) {
        if (res.status === 401) clearCustomerSessionLocal();
        const ferr = document.getElementById("m-form-error");
        const msg = d.detail || `HTTP ${res.status}: Group booking failed`;
        if (ferr) { ferr.textContent = msg; ferr.style.display = "block"; }
        showToast(msg);
        await loadDeck();
        return;
      }
      groupBasket = {};
      updateGroupBasketChip();
      document.getElementById("modal-form-view").style.display = "none";
      document.getElementById("modal-success-view").style.display = "block";
      document.getElementById("ms-tier").textContent = `Group Order (${d.total_bikes} Bikes)`;
      document.getElementById("ms-plates-container").innerHTML = `
        <div style="font-size:10px;font-weight:700;text-transform:uppercase;color:#854d0e;margin-bottom:6px;">Assigned Vehicle Number Plates (${d.total_bikes} Bikes)</div>
        <div style="display:flex;flex-wrap:wrap;gap:6px;justify-content:center;">
          ${(d.bookings || []).map(bk => `<span class="plate-mini">${escapeText(bk.number_plate)} <small>(${escapeText(bk.bike_type)})</small></span>`).join("")}
        </div>`;
      document.getElementById("ms-bkid").textContent = d.group_booking_id;
      document.getElementById("ms-fare").textContent = `₹${d.total_fare}`;
      document.getElementById("ms-dur").textContent = `${d.booked_hours} hours`;
      document.getElementById("ms-due").textContent = d.due_time.substring(11, 16);
      showToast(d.message);
      refreshMyBookingCount();
      loadDeck();
      return;
    }

    const res = await apiFetch("/bookings", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Idempotency-Key": pendingBookingIdemKey },
      body: JSON.stringify({
        user_id: loggedInUser.user_id,
        user_name: loggedInUser.name,
        phone: loggedInUser.phone,
        user_type: currentRole,
        bike_type: activeModalTier.tier_key,
        booked_hours: hrs,
        idempotency_key: pendingBookingIdemKey,
      }),
    });
    const d = await res.json();
    if (!res.ok) {
      if (res.status === 401) clearCustomerSessionLocal();
      const ferr = document.getElementById("m-form-error");
      const msg = d.detail || `HTTP ${res.status}: Booking failed`;
      if (ferr) { ferr.textContent = msg; ferr.style.display = "block"; }
      showToast(msg);
      await loadDeck();
      return;
    }

    const bk = d.booking;
    document.getElementById("modal-form-view").style.display = "none";
    document.getElementById("modal-success-view").style.display = "block";
    document.getElementById("ms-tier").textContent = `${bk.bike_type} (${bk.engine_cc}cc)`;
    document.getElementById("ms-plates-container").innerHTML = `
      <div style="font-size:10px;font-weight:700;text-transform:uppercase;color:#854d0e;">Assigned Vehicle Plate</div>
      <div class="plate-code" id="ms-plate">${escapeText(bk.number_plate)}</div>
      <div style="font-size:11px;color:#713f12;margin-top:4px;" id="ms-unit">Bike ID: ${escapeText(bk.bike_id)} • Inspected Condition: ${bk.condition_at_start}%</div>`;
    document.getElementById("ms-bkid").textContent = bk.booking_id;
    document.getElementById("ms-fare").textContent = `₹${bk.fare}`;
    document.getElementById("ms-dur").textContent = `${bk.booked_hours} hours`;
    document.getElementById("ms-due").textContent = bk.due_time.substring(11, 16);

    showToast(`Confirmed! Your bike plate is ${bk.number_plate}`);
    refreshMyBookingCount();
    loadDeck();
  } catch (e) {
    showToast("Booking request interrupted. Retry safely (duplicate booking prevented).");
  } finally {
    bookingBusy = false;
    btn.disabled = false;
  }
}

/* ── Customer "Return Bike & Booking History" Modal (All-at-Once Group Returns) ── */
async function openReturnModal() {
  if (!loggedInUser) { openLoginModal(null); return; }
  document.getElementById("return-modal").classList.add("open");
  const wrap = document.getElementById("ret-list-wrap");
  const statusFilter = document.getElementById("booking-filter").value || "active";
  wrap.innerHTML = `<div style="padding:20px;text-align:center;color:var(--muted);">Loading your bookings...</div>`;

  try {
    const res = await apiFetch(`/bookings/my?user_id=${encodeURIComponent(loggedInUser.user_id)}&status=${encodeURIComponent(statusFilter)}`);
    if (res.status === 401) { clearCustomerSessionLocal(); closeReturnModal(); return; }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const list = await res.json();
    refreshMyBookingCount();

    if (!list || list.length === 0) {
      wrap.innerHTML = `<div style="padding:26px;text-align:center;background:#fafaf9;border-radius:14px;border:1px solid var(--border);color:var(--muted);">
        No rentals matching "<strong>${escapeText(statusFilter)}</strong>" for <strong>${escapeText(loggedInUser.name)}</strong> (${escapeText(loggedInUser.phone)}).
      </div>`;
      return;
    }

    const grouped = [];
    const grpMap = new Map();
    for (const r of list) {
      if (r.group_booking_id) {
        const key = `${r.group_booking_id}:${r.status}`;
        let g = grpMap.get(key);
        if (!g) {
          g = { ...r, isGroup: true, children: [], tierCounts: {}, sum_fare: 0, sum_fine: 0, sum_dmg: 0, sum_total: 0 };
          grpMap.set(key, g);
          grouped.push(g);
        }
        g.children.push(r);
        g.tierCounts[r.bike_type] = (g.tierCounts[r.bike_type] || 0) + 1;
        g.sum_fare += Number(r.fare || 0);
        g.sum_fine += Number(r.accrued_fine || 0);
        g.sum_dmg += Number(r.damage_fee || 0);
        g.sum_total += Number(r.charge_state === "billed" ? r.total_charge : r.total_with_fine);
        if (r.is_overdue) g.is_overdue = true;
      } else {
        grouped.push({ ...r, isGroup: false, children: [r], sum_fare: Number(r.fare || 0), sum_fine: Number(r.accrued_fine || 0), sum_dmg: Number(r.damage_fee || 0), sum_total: Number(r.charge_state === "billed" ? r.total_charge : r.total_with_fine) });
      }
    }

    const stLabels = { active: "On Ride", in_return: "Pending Inspection", disputed: "Custody Hold", completed: "Completed (Finalized)" };
    wrap.innerHTML = grouped.map(b => {
      const billed = b.charge_state === "billed";
      const badgeStyle = b.status === "completed"
        ? "background:#dcfce7;color:#15803d;"
        : (b.status === "disputed" ? "background:#fee2e2;color:#b91c1c;" : (b.is_overdue ? "background:#fee2e2;color:#b91c1c;" : "background:#eff6ff;color:#1d4ed8;"));
      const platesHtml = b.children.map(c => `<span class="plate-mini" style="margin-right:4px;margin-bottom:4px;">${escapeText(c.number_plate)}</span>`).join("");
      const tierTxt = b.isGroup ? Object.entries(b.tierCounts).map(([t, c]) => `${c}× ${escapeText(t)}`).join(", ") : `${escapeText(b.bike_type)} (${b.engine_cc}cc)`;

      return `
      <div class="ret-card">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:8px;gap:8px;">
          <div>
            ${platesHtml}
            <div style="margin-top:4px;font-weight:800;">${b.isGroup ? `Group Order (${b.children.length} Bikes): ${tierTxt}` : tierTxt}</div>
          </div>
          <span style="font-size:11px;font-weight:800;padding:3px 10px;border-radius:999px;white-space:nowrap;${badgeStyle}">
            ${b.status === 'active' && b.is_overdue ? `OVERDUE +${b.overdue_hrs} hrs` : escapeText(stLabels[b.status] || b.status)}
          </span>
        </div>

        <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;font-size:12px;margin:10px 0;">
          <div><span style="color:var(--muted);">${b.isGroup ? 'Group ID:' : 'Booking ID:'}</span><br><strong>${escapeText(b.isGroup ? b.group_booking_id : b.booking_id)}</strong></div>
          <div><span style="color:var(--muted);">Booked Window:</span><br><strong>${b.booked_hours} hrs</strong><br><small style="color:var(--muted);">${escapeText(b.booked_window)}</small></div>
          <div><span style="color:var(--muted);">${billed ? 'Finalized Bill' : 'Estimated Charge'} (₹50/hr fine):</span><br>
            <strong>₹${b.sum_fare.toFixed(2)}</strong> ${b.sum_fine > 0 ? `+ <span style="color:var(--red);font-weight:800;">₹${b.sum_fine.toFixed(2)} fine</span>` : ''} ${billed && b.sum_dmg > 0 ? `+ <span style="color:var(--red);">₹${b.sum_dmg.toFixed(2)} dmg</span>` : ''}
            <div style="font-size:15px;font-weight:800;color:var(--accent);">Total: ₹${b.sum_total.toFixed(2)}</div>
          </div>
        </div>

        ${b.status === "active" ? (b.isGroup
          ? `<button class="m-submit" style="margin-top:4px;background:#1d4ed8;" onclick="submitGroupReturn('${escapeText(b.group_booking_id)}', ${b.elapsed_hours}, this)">
               Return All ${b.children.length} Group Bikes Together &amp; Submit Inspection &rarr;
             </button>`
          : `<button class="m-submit" style="margin-top:4px;background:#1d4ed8;" onclick="submitCustomerReturn('${escapeText(b.booking_id)}', ${b.elapsed_hours}, this)">
               Return Bike (${escapeText(b.number_plate)}) &amp; Submit for Bay Inspection &rarr;
             </button>`) : ``}
        ${b.status === "in_return" ? `<div style="font-size:12px;color:#1d4ed8;font-weight:600;margin-top:6px;">${b.isGroup ? `All ${b.children.length} bikes in bay return queue` : 'Bike in bay return queue'} — waiting for hub staff physical check.</div>` : ``}
        ${b.status === "disputed" ? `<div style="font-size:12px;color:var(--red);font-weight:600;margin-top:6px;">Custody Hold: staff could not verify physical return. Please contact the hub team.</div>` : ``}
      </div>`;
    }).join("");
  } catch (e) {
    wrap.innerHTML = `<div style="padding:20px;text-align:center;color:var(--red);">Unable to load bookings (${escapeText(e.message)}). <button class="hdr-btn" onclick="openReturnModal()">Retry</button></div>`;
  }
}

function closeReturnModal() {
  document.getElementById("return-modal").classList.remove("open");
}

async function submitGroupReturn(groupBookingId, elapsedHrs, btn) {
  if (returnBusy) return;
  returnBusy = true;
  if (btn) btn.disabled = true;
  try {
    const res = await apiFetch(`/bookings/group/${encodeURIComponent(groupBookingId)}/initiate-return`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ actual_hours: elapsedHrs }),
    });
    const d = await res.json();
    if (!res.ok) { showToast(d.detail || "Unable to submit group return"); return; }
    showToast(d.message);
    await openReturnModal();
    refreshMyBookingCount();
    loadDeck();
  } catch (e) {
    showToast("Return request interrupted. Refreshing bookings...");
  } finally {
    returnBusy = false;
    if (btn) btn.disabled = false;
  }
}

async function submitCustomerReturn(bookingId, elapsedHrs, btn) {
  if (returnBusy) return;
  returnBusy = true;
  if (btn) btn.disabled = true;

  try {
    const res = await apiFetch(`/bookings/${encodeURIComponent(bookingId)}/initiate-return`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ actual_hours: elapsedHrs }),
    });
    const d = await res.json();
    if (!res.ok) {
      showToast(d.detail || "Unable to submit return");
      return;
    }
    showToast(`Return submitted for ${d.number_plate}! Pending Admin Bay Check.`);
    await openReturnModal();
    refreshMyBookingCount();
    loadDeck();
  } catch (e) {
    showToast("Return request interrupted. Refreshing bookings...");
  } finally {
    returnBusy = false;
    if (btn) btn.disabled = false;
  }
}

// Escape key support for all modals
document.addEventListener("keydown", e => {
  if (e.key === "Escape") {
    closeLoginModal();
    closeModal();
    closeReturnModal();
  }
});

// Restore server customer session if cookie/token still valid
async function initCustomer() {
  try {
    const r = await apiFetch("/auth/customer-me");
    if (r.ok) {
      const d = await r.json();
      if (d.user) {
        loggedInUser = d.user;
        sessionStorage.setItem("bf_customer", JSON.stringify(loggedInUser));
      }
    } else if (r.status === 401 && loggedInUser) {
      clearCustomerSessionLocal();
    }
  } catch (e) {}
  applyAuthUI();
  await loadDeck();
}

refreshCornerWeather();
setInterval(refreshCornerWeather, 15000);
initCustomer();
setInterval(() => {
  loadDeck();
  if (loggedInUser) refreshMyBookingCount();
}, 6000);
