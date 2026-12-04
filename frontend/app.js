// SpaceFlow web client: plain JavaScript, no build step. Talks to the FastAPI backend.
"use strict";

const state = { token: null, user: null, tenant: null, role: null };
const $ = (sel) => document.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (iso) => iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "";
const pill = (s) => `<span class="pill ${esc(s)}">${esc(String(s).replace("_", " "))}</span>`;

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => (t.hidden = true), 4000);
}

async function api(path, { method = "GET", body, headers = {} } = {}) {
  const h = { "Content-Type": "application/json", ...headers };
  if (state.token) h.Authorization = `Bearer ${state.token}`;
  if (state.tenant) h["X-Tenant-ID"] = state.tenant;
  const res = await fetch(path, { method, headers: h, body: body ? JSON.stringify(body) : undefined });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) { logout(); throw new Error("Please sign in again"); }
  return { ok: res.ok, status: res.status, data };
}
const errText = (d) => d.error || d.detail?.[0]?.msg || d.detail || "Request failed";

// ------------------------------------------------------------------ session
$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  const r = await api("/api/auth/login", { method: "POST", body: { email: f.get("email"), password: f.get("password") } });
  if (!r.ok) { $("#login-error").textContent = errText(r.data); return; }
  state.token = r.data.access_token; state.user = r.data.user;
  sessionStorage.setItem("sf_token", state.token);
  startSession();
});

async function startSession() {
  if (!state.user) {
    const r = await api("/api/me"); if (!r.ok) return logout();
    state.user = r.data;
  }
  const sel = $("#tenant");
  sel.innerHTML = state.user.memberships.map((m) => `<option value="${esc(m.tenant_id)}">${esc(m.name)} (${esc(m.role)})</option>`).join("");
  if (!state.user.memberships.length) { toast("You are not a member of any organisation yet"); return; }
  selectTenant(sel.value);
  $("#who").textContent = state.user.display_name;
  $("#view-login").hidden = true; $("#nav").hidden = false; $("#session").hidden = false;
  show("book");
}

function selectTenant(tid) {
  state.tenant = tid;
  state.role = state.user.memberships.find((m) => m.tenant_id === tid)?.role;
  document.querySelectorAll(".staff-only").forEach((el) => (el.hidden = !["staff", "admin"].includes(state.role)));
  document.querySelectorAll(".admin-only").forEach((el) => (el.hidden = state.role !== "admin"));
}
$("#tenant").addEventListener("change", (e) => { selectTenant(e.target.value); show("book"); });

function logout() {
  Object.assign(state, { token: null, user: null, tenant: null, role: null });
  sessionStorage.removeItem("sf_token");
  document.querySelectorAll(".view").forEach((v) => (v.hidden = true));
  $("#view-login").hidden = false; $("#nav").hidden = true; $("#session").hidden = true;
}
$("#logout").addEventListener("click", logout);

document.querySelectorAll("button.tab").forEach((b) => b.addEventListener("click", () => show(b.dataset.view)));
function show(view) {
  document.querySelectorAll(".view").forEach((v) => (v.hidden = v.id !== `view-${view}`));
  document.querySelectorAll("button.tab").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  ({ mine: loadMine, admin: loadDashboard, simulate: loadPolicyForm })[view]?.();
}

// ------------------------------------------------------------------ book
function requestFromForm(form) {
  const f = new FormData(form);
  const start = new Date(`${f.get("date")}T${f.get("start")}`);
  const end = new Date(start.getTime() + Number(f.get("duration")) * 60000);
  return {
    start_at: start.toISOString(), end_at: end.toISOString(), group_size: Number(f.get("group_size")),
    resource_type: f.get("resource_type") || null,
    required_features: String(f.get("features") || "").split(",").map((s) => s.trim()).filter(Boolean),
    needs_accessible: f.get("needs_accessible") === "on",
  };
}

$("#search-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = requestFromForm(e.target);
  const q = new URLSearchParams({ start_at: body.start_at, end_at: body.end_at, group_size: body.group_size,
    needs_accessible: body.needs_accessible, features: body.required_features.join(",") });
  if (body.resource_type) q.set("resource_type", body.resource_type);
  const r = await api(`/api/availability?${q}`);
  const box = $("#search-result"); box.hidden = false;
  if (!r.ok) { box.innerHTML = `<p class="error">${esc(errText(r.data))}</p>`; return; }
  const d = r.data;
  if (d.ranked_candidates.length) {
    box.innerHTML = `<h2>${d.ranked_candidates.length} suitable space(s)</h2>
      <p class="hint">Ranked by fit (tight capacity match, no wasted special features). Policy v${esc(d.policy_version)}.</p>
      <table><tr><th>Space</th><th class="num">Fit</th><th></th></tr>
      ${d.ranked_candidates.slice(0, 8).map((c) => `<tr><td>${esc(c.resource_id)}</td><td class="num">${(c.compatibility * 100).toFixed(0)}%</td>
      <td><button data-reserve="${esc(c.resource_id)}">Reserve</button></td></tr>`).join("")}</table>`;
    box.querySelectorAll("[data-reserve]").forEach((b) => b.addEventListener("click", () => reserve({ ...body, resource_id: b.dataset.reserve })));
  } else {
    const reasons = [...d.request_reasons, ...new Set(Object.values(d.rejections).flat())];
    box.innerHTML = `<h2>No space available</h2><p>Reason: <code>${esc(d.outcome)}</code></p>
      <p class="hint">${esc([...new Set(reasons)].join(", "))}</p>
      ${d.waitlist_eligible ? `<button id="join-wl">Join the waitlist</button><p class="hint">If a matching space is released you get a time-limited offer.</p>` : ""}`;
    $("#join-wl")?.addEventListener("click", async () => {
      const w = await api("/api/waitlist", { method: "POST", body });
      toast(w.ok ? "Added to the waitlist" : errText(w.data));
    });
  }
});

async function reserve(body) {
  const key = crypto.randomUUID ? crypto.randomUUID() : String(Date.now());
  const r = await api("/api/reservations", { method: "POST", body, headers: { "Idempotency-Key": key } });
  if (r.status === 201) { toast(`Confirmed: ${r.data.reservation.resource_id}`); show("mine"); }
  else toast(`Not confirmed: ${r.data.outcome || errText(r.data)}`);
}

// ------------------------------------------------------------------ my bookings
async function loadMine() {
  const [res, wl] = await Promise.all([api("/api/reservations"), api("/api/waitlist")]);
  $("#my-reservations").innerHTML = res.data.length ? `<table><tr><th>When</th><th>Space</th><th>Status</th><th></th></tr>
    ${res.data.map((r) => `<tr><td>${fmt(r.start_at)} to ${new Date(r.end_at).toLocaleTimeString([], { timeStyle: "short" })}</td>
      <td>${esc(r.resource_id)}</td><td>${pill(r.status)}</td><td>${r.status === "confirmed" ? `
      <button class="secondary" data-qr="${esc(r.reservation_id)}">Check-in code</button>
      <button class="danger" data-cancel="${esc(r.reservation_id)}">Cancel</button>` : ""}</td></tr>`).join("")}</table>`
    : `<p class="hint">No reservations yet.</p>`;
  $("#my-waitlist").innerHTML = wl.data.length ? `<table><tr><th>Requested</th><th>Type</th><th>State</th><th></th></tr>
    ${wl.data.map((w) => `<tr><td>${fmt(w.start_at)}</td><td>${esc(w.resource_type || "any")}</td><td>${pill(w.state)}
      ${w.state === "offered" ? `<div class="hint">${esc(w.offered_resource_id)}, offer ends ${fmt(w.hold_expires_at)}</div>` : ""}</td>
      <td>${w.state === "offered" ? `<button data-accept="${esc(w.entry_id)}">Accept</button> <button class="secondary" data-decline="${esc(w.entry_id)}">Decline</button>` : ""}
      ${w.state === "waiting" ? `<button class="secondary" data-leave="${esc(w.entry_id)}">Leave</button>` : ""}</td></tr>`).join("")}</table>`
    : `<p class="hint">You are not on any waitlist.</p>`;

  document.querySelectorAll("[data-cancel]").forEach((b) => b.addEventListener("click", async () => {
    const r = await api(`/api/reservations/${b.dataset.cancel}/cancel`, { method: "POST" });
    toast(r.ok ? "Cancelled. The space is offered to the waitlist." : errText(r.data)); loadMine();
  }));
  document.querySelectorAll("[data-qr]").forEach((b) => b.addEventListener("click", () => showCheckin(b.dataset.qr)));
  const respond = (id, accept) => async () => {
    const r = await api(`/api/waitlist/${id}/respond`, { method: "POST", body: { accept } });
    toast(r.ok ? r.data.outcome : errText(r.data)); loadMine();
  };
  document.querySelectorAll("[data-accept]").forEach((b) => b.addEventListener("click", respond(b.dataset.accept, true)));
  document.querySelectorAll("[data-decline]").forEach((b) => b.addEventListener("click", respond(b.dataset.decline, false)));
  document.querySelectorAll("[data-leave]").forEach((b) => b.addEventListener("click", async () => {
    await api(`/api/waitlist/${b.dataset.leave}/cancel`, { method: "POST" }); loadMine();
  }));
}

async function showCheckin(id) {
  const r = await api(`/api/reservations/${id}/checkin-token`);
  const box = $("#qr-box"); box.hidden = false;
  if (!r.ok) { box.innerHTML = `<p class="error">${esc(errText(r.data))}</p>`; return; }
  box.innerHTML = `<h2>Check-in code</h2>
    <p class="hint">Valid ${fmt(r.data.valid_from)} to ${fmt(r.data.valid_until)}. Encode this signed token as a QR code at the desk, or check in here.</p>
    <p class="mono">${esc(r.data.token)}</p><button id="do-checkin">I'm here: check in</button>`;
  $("#do-checkin").addEventListener("click", async () => {
    const c = await api("/api/checkin", { method: "POST", body: { token: r.data.token } });
    toast(c.ok ? "Checked in" : errText(c.data)); if (c.ok) { box.hidden = true; loadMine(); }
  });
}

// ------------------------------------------------------------------ dashboard
async function loadDashboard() {
  const [a, f, d] = await Promise.all([api("/api/analytics?days=28"), api("/api/forecast"), api("/api/decisions?limit=15")]);
  const k = a.data;
  const cards = [
    ["Requests", k.requests], ["Acceptance rate", k.acceptance_rate_pct, "%"], ["Utilisation", k.utilisation_pct, "%"],
    ["No-show rate", k.no_show_rate_pct, "%"], ["Waitlist accepted", k.waitlist_by_state?.accepted ?? 0],
    ["Fairness (Jain)", k.jain_index_allocation_share], ["Median wait", k.median_wait_min, " min"],
  ];
  $("#kpis").innerHTML = cards.map(([l, v, u = ""]) => `<div class="kpi"><b>${v ?? "n/a"}${v == null ? "" : u}</b><span>${l}</span></div>`).join("")
    + `<div class="kpi"><span>Rejected requests</span><div class="hint">${esc(Object.entries(k.requests_by_outcome || {})
      .filter(([o]) => o !== "CONFIRMED").map(([o, n]) => `${o}: ${n}`).join(" · ") || "none")}</div></div>`;

  if (f.data.status === "ok") {
    $("#forecast-meta").textContent = `Model ${f.data.model} (chosen by rolling-origin WAPE), trained until ${f.data.trained_until}.`;
    const types = [...new Set(f.data.predictions.map((p) => p.resource_type))];
    const sel = $("#forecast-type");
    sel.innerHTML = types.map((t) => `<option ${t === "seat" ? "selected" : ""}>${esc(t)}</option>`).join("");
    sel.onchange = () => drawForecast(f.data.predictions.filter((p) => p.resource_type === sel.value));
    sel.onchange();
    $("#forecast-eval").innerHTML = `<table><tr><th>Model</th><th class="num">MAE</th><th class="num">RMSE</th><th class="num">WAPE</th></tr>
      ${f.data.evaluation.map((m) => `<tr><td>${esc(m.model)}</td><td class="num">${m.MAE}</td><td class="num">${m.RMSE}</td><td class="num">${m.WAPE}</td></tr>`).join("")}</table>`;
  } else {
    $("#forecast-meta").textContent = f.data.detail || f.data.error || "Forecast unavailable";
  }

  $("#decisions").innerHTML = d.ok ? `<table><tr><th>Time</th><th>Action</th><th>Outcome</th><th>Reasons</th><th>Policy</th></tr>
    ${d.data.map((x) => `<tr><td>${fmt(x.created_at)}</td><td>${esc(x.action)}</td><td>${esc(x.outcome)}</td>
    <td><code>${esc(x.reason_codes.join(", "))}</code></td><td>${x.policy_version == null ? "" : `v${esc(x.policy_version)}`}</td></tr>`).join("")}</table>` : "";
}

$("#run-maintenance").addEventListener("click", async () => {
  const r = await api("/api/admin/maintenance", { method: "POST" });
  toast(r.ok ? `Released ${r.data.released}, offers made ${r.data.offers_made}, expired ${r.data.offers_expired}` : errText(r.data));
});

function drawForecast(rows) {
  const c = $("#forecast-chart"), ctx = c.getContext("2d");
  const W = (c.width = c.clientWidth * devicePixelRatio), H = (c.height = 260 * devicePixelRatio);
  ctx.clearRect(0, 0, W, H);
  const pad = 30 * devicePixelRatio, max = Math.max(1, ...rows.map((r) => r.upper));
  const bw = (W - pad * 2) / rows.length;
  const y = (v) => H - pad - (v / max) * (H - pad * 2);
  ctx.font = `${11 * devicePixelRatio}px system-ui`; ctx.fillStyle = "#5d6676";
  rows.forEach((r, i) => {
    const x = pad + i * bw;
    ctx.fillStyle = "#2f6fdb"; ctx.fillRect(x + 1, y(r.predicted_demand), Math.max(1, bw - 2), H - pad - y(r.predicted_demand));
    ctx.strokeStyle = "#1d2433"; ctx.beginPath(); ctx.moveTo(x + bw / 2, y(r.lower)); ctx.lineTo(x + bw / 2, y(r.upper)); ctx.stroke();
    if (r.time_bucket.endsWith("T08:00")) {
      ctx.fillStyle = "#5d6676";
      ctx.fillText(new Date(r.time_bucket).toLocaleDateString([], { weekday: "short", day: "numeric" }), x, H - pad / 3);
    }
  });
  ctx.fillStyle = "#5d6676"; ctx.fillText(`${max.toFixed(0)} req/h`, 2, pad - 6);
}

// ------------------------------------------------------------------ simulation
async function loadPolicyForm() {
  const r = await api("/api/policy"); if (!r.ok) return;
  const form = $("#sim-form");
  for (const k of ["max_duration_minutes", "checkin_grace_minutes", "max_active_bookings", "offer_expiry_minutes", "advance_window_days"]) {
    form.elements[k].value = r.data[k]; form.elements[k].dataset.current = r.data[k];
  }
}

// colour only changes whose direction has a clear meaning; volumes such as releases stay neutral
const HIGHER_IS_BETTER = new Set(["confirmed_direct", "served_via_waitlist", "acceptance_rate_pct", "utilisation_pct",
  "attended_hours", "offers_accepted", "reallocation_success_pct", "jain_index_allocation_share"]);
const LOWER_IS_BETTER = new Set(["no_shows", "late_arrivals", "no_show_rate_pct", "median_wait_min", "p90_wait_min",
  "unserved_waitlist_entries", "gini_granted_hours", "conflicting_bookings", "booked_but_unused_hours",
  "offers_expired", "offers_declined"]);

$("#sim-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const changes = {};
  for (const el of e.target.elements) {
    if (el.name && el.value !== "" && el.value !== el.dataset.current) changes[el.name] = Number(el.value);
  }
  const box = $("#sim-result"); box.hidden = false; box.innerHTML = "<p>Replaying history under three policies…</p>";
  const r = await api("/api/simulate", { method: "POST", body: { changes } });
  if (!r.ok) { box.innerHTML = `<p class="error">${esc(errText(r.data))}</p>`; return; }
  const d = r.data;
  const cls = (row) => {
    if (row.change == null || row.change === 0) return "";
    if (!HIGHER_IS_BETTER.has(row.kpi) && !LOWER_IS_BETTER.has(row.kpi)) return "";
    const better = LOWER_IS_BETTER.has(row.kpi) ? row.change < 0 : row.change > 0;
    return better ? "better" : "worse";
  };
  box.innerHTML = `<h2>Results (${esc(d.status)})</h2>
    <p class="hint">Changes: <code>${esc(JSON.stringify(d.candidate_changes))}</code>. Live data modified: ${d.live_data_modified ? "yes" : "no"}.</p>
    <table><tr><th>KPI</th><th class="num">FCFS baseline</th><th class="num">Active policy</th><th class="num">Candidate</th><th class="num">Change</th></tr>
    ${d.comparison.map((row) => `<tr><td>${esc(row.kpi.replaceAll("_", " "))}</td><td class="num">${row.fcfs_baseline ?? ""}</td>
      <td class="num">${row.active_policy}</td><td class="num">${row.candidate_policy}</td>
      <td class="num ${cls(row)}">${row.change > 0 ? "+" : ""}${row.change ?? ""}</td></tr>`).join("")}</table>
    <h2 style="margin-top:1rem">Assumptions</h2><ul>${d.assumptions.map((a) => `<li class="hint">${esc(a)}</li>`).join("")}</ul>
    ${d.warnings.length ? `<p class="error">${esc(d.warnings.join(" "))}</p>` : ""}
    <p class="hint">The candidate is not applied. An administrator approves a policy change separately (PUT /api/policy).</p>`;
});

// ------------------------------------------------------------------ boot
document.querySelector('#search-form [name="date"]').valueAsDate = new Date();
const saved = sessionStorage.getItem("sf_token");
if (saved) { state.token = saved; startSession(); }
