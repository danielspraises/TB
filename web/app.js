"use strict";
// All dynamic text is inserted with text nodes / textContent — never innerHTML.

const $app = document.getElementById("app");
let ME = null;
let timer = null;
const openDecisions = new Set();

/* ---------------------------------------------------------------- helpers */
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v == null) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "open") el.open = !!v;
    else if (k === "style") el.style.cssText = v; // CSSOM assignment is allowed by the strict CSP; style attributes are not
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const svgEl = (tag, attrs) => { const e = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v); return e; };

async function api(method, path, body) {
  const opts = { method, headers: {}, credentials: "same-origin" };
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  else if (method !== "GET") opts.headers["Content-Type"] = "application/json";
  if (ME && method !== "GET") opts.headers["X-CSRF-Token"] = ME.csrf;
  let res;
  try { res = await fetch(path, opts); } catch { throw new Error("Can't reach the server."); }
  let data = {};
  try { data = await res.json(); } catch { /* empty */ }
  if (res.status === 401 && ME) { ME = null; location.hash = "#/login"; route(); throw new Error("Please sign in again."); }
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

const money = (v, cur) => { if (v == null) return "—"; try { return new Intl.NumberFormat(undefined, { style: "currency", currency: cur || "USD", maximumFractionDigits: 2 }).format(v); } catch { return Number(v).toFixed(2); } };
const signed = (v, cur) => (v == null ? "—" : (v > 0 ? "+" : v < 0 ? "−" : "") + money(Math.abs(v), cur));
const pct = (v, d = 2) => (v == null ? "—" : (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(d) + "%");
const cls = (v) => (v > 0 ? "good" : v < 0 ? "bad" : "");
const px = (v) => (v == null ? "—" : Number(v).toFixed(Math.abs(v) >= 20 ? 3 : 5));
function ago(iso) {
  if (!iso) return "never";
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 90) return "just now"; if (s < 5400) return Math.round(s / 60) + " min ago";
  if (s < 129600) return Math.round(s / 3600) + " h ago"; return Math.round(s / 86400) + " d ago";
}
const when = (iso) => (iso ? new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "—");

function confirmDialog({ title, body, phrase, danger, action }) {
  return new Promise((resolve) => {
    const input = phrase ? h("input", { type: "text", autocomplete: "off", "aria-label": `Type ${phrase}` }) : null;
    const msg = h("div", { class: "msg error", role: "alert" });
    const ok = h("button", { class: "btn " + (danger ? "danger" : "primary"), type: "button" }, action || "Confirm");
    const cancel = h("button", { class: "btn", type: "button" }, "Cancel");
    const dlg = h("dialog", {}, h("h2", {}, title), h("p", {}, body), phrase ? h("label", {}, `Type ${phrase} to confirm`) : null, input, msg, h("div", { class: "row", style: "margin-top:1rem;justify-content:flex-end" }, cancel, ok));
    const done = (v) => { dlg.close(); dlg.remove(); resolve(v); };
    cancel.onclick = () => done(null);
    dlg.addEventListener("cancel", () => done(null));
    ok.onclick = () => { if (phrase && input.value.trim() !== phrase) { msg.textContent = `Please type ${phrase} exactly.`; return; } done(input ? input.value.trim() : true); };
    document.body.append(dlg); dlg.showModal(); (input || ok).focus();
  });
}

function setMsg(el, text, ok) { el.textContent = text || ""; el.className = "msg " + (ok ? "ok" : "error"); }
async function guarded(btn, msgEl, fn) {
  btn.disabled = true; setMsg(msgEl, "");
  try { const r = await fn(); return r; } catch (e) { setMsg(msgEl, e.message); } finally { btn.disabled = false; }
}

/* ---------------------------------------------------------------- shell */
const NAV_USER = [["#/", "Dashboard"], ["#/settings", "Settings"]];
const NAV_ADMIN = [["#/admin", "Overview & users"], ["#/admin/settings", "System settings"], ["#/admin/audit", "Audit log"]];
const current = () => location.hash || "#/";
const BROKER_NAMES = { oanda: "OANDA", ctrader: "cTrader", metaapi: "MetaTrader", sim: "Practice simulator" };
const brokerName = (b) => BROKER_NAMES[b && b.broker] || "Broker";

function shell(content) {
  const cur = current();
  const link = ([href, label]) => h("a", { href, "aria-current": cur === href ? "page" : false }, label);
  const items = [...NAV_USER, ...(ME.user.role === "superadmin" ? NAV_ADMIN : [])];
  const logout = h("button", { type: "button", onclick: async () => { try { await api("POST", "/api/logout", {}); } catch { /* ignore */ } ME = null; location.hash = "#/login"; route(); } }, "Sign out");
  const side = h("aside", { class: "side" },
    h("div", { class: "brand" }, "TB · Trading agent"),
    h("nav", { class: "nav", "aria-label": "Main" }, link(NAV_USER[0]), link(NAV_USER[1]), ME.user.role === "superadmin" ? h("div", { class: "group" }, "Administration") : null, ...(ME.user.role === "superadmin" ? NAV_ADMIN.map(link) : [])),
    h("div", { class: "who" }, h("div", {}, ME.user.display_name), h("div", { class: "muted" }, ME.user.email), h("div", { class: "muted" }, ME.user.role === "superadmin" ? "Superadmin" : "User"), h("div", { class: "nav" }, logout)));
  const top = h("header", { class: "topbar" }, h("nav", { "aria-label": "Main" }, ...items.map(link)), h("button", { class: "btn", type: "button", onclick: () => logout.click() }, "Sign out"));
  return h("div", { class: "shell" }, side, h("div", {}, top, h("main", { class: "main" }, content)));
}

/* ---------------------------------------------------------------- auth screens */
function loginView() {
  const email = h("input", { type: "email", autocomplete: "username", required: true });
  const pass = h("input", { type: "password", autocomplete: "current-password", required: true });
  const msg = h("div", { class: "msg error", role: "alert" });
  const btn = h("button", { class: "btn primary", type: "submit" }, "Sign in");
  const form = h("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault();
    await guarded(btn, msg, async () => { await api("POST", "/api/login", { email: email.value, password: pass.value }); await boot(); });
  } }, h("h1", {}, "Sign in"), h("p", { class: "muted" }, "Accounts are created by invitation from your administrator."), h("label", {}, "Email"), email, h("label", {}, "Password"), pass, h("div", { style: "margin-top:1rem" }, btn), msg);
  $app.replaceChildren(h("div", { class: "authbox" }, form));
}

async function inviteView(token) {
  let info;
  try { info = await api("GET", "/api/invite/" + encodeURIComponent(token)); } catch (e) { $app.replaceChildren(h("div", { class: "authbox" }, h("div", { class: "card" }, h("h1", {}, "Invitation"), h("p", { class: "bad" }, e.message), h("a", { href: "#/login" }, "Go to sign in")))); return; }
  const p1 = h("input", { type: "password", autocomplete: "new-password", required: true, minlength: 12 });
  const p2 = h("input", { type: "password", autocomplete: "new-password", required: true });
  const msg = h("div", { class: "msg error", role: "alert" });
  const btn = h("button", { class: "btn primary", type: "submit" }, "Create account");
  const form = h("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault();
    if (p1.value !== p2.value) { setMsg(msg, "The passwords don't match."); return; }
    await guarded(btn, msg, async () => { await api("POST", "/api/invite/accept", { token, password: p1.value }); location.hash = "#/"; await boot(); });
  } }, h("h1", {}, "Welcome, " + info.display_name), h("p", { class: "muted" }, "Choose a password for " + info.email + ". At least 12 characters."), h("label", {}, "Password"), p1, h("label", {}, "Repeat password"), p2, h("div", { style: "margin-top:1rem" }, btn), msg);
  $app.replaceChildren(h("div", { class: "authbox" }, form));
}

/* ---------------------------------------------------------------- charts */
function equityChart(points, cur) {
  const wrap = h("div");
  if (points.length < 2) { wrap.append(h("p", { class: "empty" }, "The equity curve appears once a few snapshots have been recorded.")); return wrap; }
  const W = Math.max(wrap.clientWidth || 0, 320) || 640, H = 190, padL = 56, padR = 10, padT = 10, padB = 22;
  const host = h("div"); wrap.append(host);
  const draw = () => {
    const w = Math.max(host.clientWidth || 600, 280);
    const xs = points.map((p) => new Date(p[0]).getTime()), ys = points.map((p) => p[1]);
    let lo = Math.min(...ys), hi = Math.max(...ys); if (hi - lo < 1e-9) { lo -= 1; hi += 1; }
    const m = (hi - lo) * 0.1; lo -= m; hi += m;
    const x0 = Math.min(...xs), x1 = Math.max(...xs);
    const X = (t) => padL + ((t - x0) / (x1 - x0 || 1)) * (w - padL - padR), Y = (v) => padT + (1 - (v - lo) / (hi - lo)) * (H - padT - padB);
    const svg = svgEl("svg", { class: "chart", viewBox: `0 0 ${w} ${H}`, role: "img", "aria-label": `Equity over the last 7 days: from ${money(ys[0], cur)} to ${money(ys[ys.length - 1], cur)}` });
    const fs = w < 420 ? 11 : 12;
    for (let i = 0; i <= 3; i++) {
      const v = lo + ((hi - lo) * i) / 3, y = Y(v);
      svg.append(svgEl("line", { x1: padL, x2: w - padR, y1: y, y2: y, stroke: "currentColor", "stroke-opacity": ".12" }));
      const t = svgEl("text", { x: padL - 6, y: y + 4, "text-anchor": "end", "font-size": fs, fill: "currentColor", "fill-opacity": ".65" }); t.textContent = Number(v).toLocaleString(undefined, { maximumFractionDigits: 0 }); svg.append(t);
    }
    for (const t0 of [x0, x1]) { const t = svgEl("text", { x: X(t0), y: H - 5, "text-anchor": t0 === x0 ? "start" : "end", "font-size": fs, fill: "currentColor", "fill-opacity": ".65" }); t.textContent = new Date(t0).toLocaleDateString([], { month: "short", day: "numeric" }); svg.append(t); }
    const d = points.map((p, i) => (i ? "L" : "M") + X(new Date(p[0]).getTime()).toFixed(1) + " " + Y(p[1]).toFixed(1)).join(" ");
    const up = ys[ys.length - 1] >= ys[0];
    svg.append(svgEl("path", { d, fill: "none", stroke: up ? "var(--good)" : "var(--bad)", "stroke-width": 2, "stroke-linejoin": "round" }));
    host.replaceChildren(svg);
  };
  requestAnimationFrame(draw);
  new ResizeObserver(draw).observe(host);
  return wrap;
}

/* ---------------------------------------------------------------- dashboard */
const AI_MODES = [
  ["test_rules", "Test AI: simple rules (free)", "No Claude calls. A plain trend rule proposes trades on practice accounts so you can see the whole flow."],
  ["test_hold", "Test AI: always hold (free)", "No Claude calls and no new trades. Good for checking logins, accounts and screens."],
  ["claude", "Claude (paid API usage)", "Real analysis by Claude. Uses your Anthropic credit. Required for live (real-money) accounts."],
];
const aiLabel = (m) => (AI_MODES.find((x) => x[0] === m) || [m, m])[1];

const STATUS = { executed: ["Executed", "good"], rejected: ["Blocked by risk gate", "warn"], hold: ["Hold", ""], error: ["Error", "bad"], failed: ["Order failed", "bad"], skipped: ["Skipped", ""], pending: ["Pending", "info"] };

function bannerFor(sum, broker) {
  if (!broker) return null;
  const b = sum.bot;
  if (b.state === "KILLED") return h("div", { class: "banner bad", role: "status" }, h("strong", {}, b.scope === "system" ? "Stopped by the administrator" : "Kill-switch active"), h("span", {}, (b.reason || "Trading is locked.") + " Positions were closed. An administrator must reset this before trading can resume."));
  if (b.state === "PAUSED") return h("div", { class: "banner warn", role: "status" }, h("strong", {}, "Paused — no new trades"), h("span", {}, (b.reason || "") + (b.paused_until ? ` Resumes automatically ${when(b.paused_until)}.` : "") + " Open trades keep their stop-loss and take-profit."));
  if (b.state === "UNKNOWN") return h("div", { class: "banner info", role: "status" }, h("strong", {}, "Waiting for the first account snapshot"), h("span", {}, "The agent hasn't reported on your account yet. This usually takes a minute after connecting."));
  if (broker.status !== "ok") return h("div", { class: "banner bad", role: "status" }, h("strong", {}, "Trading account problem"), h("span", {}, broker.last_error || "Your trading account connection needs attention. Reconnect it in Settings."));
  return null;
}

function kpi(label, value, sub, klass) { return h("div", { class: "kpi" }, h("div", { class: "label" }, label), h("div", { class: "value " + (klass || "") }, value), h("div", { class: "sub" }, sub || "\u00a0")); }

function decisionRows(decisions) {
  if (!decisions.length) return h("p", { class: "empty" }, "No analysis yet. The agent reviews your pairs at the start of each hour.");
  const rows = decisions.map((d) => {
    const [label, k] = STATUS[d.status] || [d.status, ""];
    const key = String(d.id);
    const body = h("details", { class: "decision", open: openDecisions.has(key), ontoggle: (e) => { e.target.open ? openDecisions.add(key) : openDecisions.delete(key); } },
      h("summary", {}, d.action + (d.confidence != null ? ` · ${Math.round(d.confidence * 100)}%` : "")),
      d.thesis ? h("div", { class: "thesis" }, d.thesis) : null,
      d.invalidation ? h("div", { class: "thesis" }, "Invalidated if: " + d.invalidation) : null,
      d.reasons && d.reasons.length ? h("div", { class: "thesis bad" }, "Blocked: " + d.reasons.join("; ")) : null,
      d.error ? h("div", { class: "thesis bad" }, d.error) : null);
    return h("tr", {}, h("td", {}, d.instrument.replace("_", "/"), h("div", { class: "muted small" }, when(d.ts))), h("td", {}, body), h("td", {}, h("span", { class: "pill wrap " + k }, label)));
  });
  return h("div", { class: "tablewrap" }, h("table", {}, h("thead", {}, h("tr", {}, ...["Pair", "Decision", "Result"].map((t) => h("th", {}, t)))), h("tbody", {}, rows)));
}

function tradesTable(trades, cur, open) {
  if (!trades.length) return h("p", { class: "empty" }, open ? "No open trades." : "No closed trades yet.");
  const cols = open ? ["Pair", "Side", "Units", "Entry", "Stop", "Target", "P/L"] : ["Pair", "Side", "Entry", "Exit", "P/L"];
  const hide = open ? new Set([2, 5]) : new Set([1]); // dropped on phones
  const rows = trades.map((t) => open
    ? h("tr", {}, h("td", {}, String(t.instrument).replace("_", "/")), h("td", {}, t.units > 0 ? "Buy" : "Sell"), h("td", { class: "num hide-sm" }, Math.abs(t.units)), h("td", { class: "num" }, px(t.entry_price)), h("td", { class: "num" }, px(t.stop_loss)), h("td", { class: "num hide-sm" }, px(t.take_profit)), h("td", { class: "num " + cls(t.unrealized_pnl) }, signed(t.unrealized_pnl, cur)))
    : h("tr", {}, h("td", {}, String(t.instrument).replace("_", "/"), h("div", { class: "muted small" }, when(t.closed_at))), h("td", { class: "hide-sm" }, String(t.side).toLowerCase() === "buy" ? "Buy" : "Sell"), h("td", { class: "num" }, px(t.entry_price)), h("td", { class: "num" }, px(t.close_price)), h("td", { class: "num " + cls(t.realized_pnl) }, signed(t.realized_pnl, cur))));
  return h("div", { class: "tablewrap" }, h("table", {}, h("thead", {}, h("tr", {}, ...cols.map((c, i) => h("th", { class: (i >= (open ? 2 : 2) ? "num" : "") + (hide.has(i) ? " hide-sm" : "") }, c)))), h("tbody", {}, rows)));
}

async function dashboardView() {
  const target = h("div");
  $app.replaceChildren(shell(target));
  const broker = ME.broker;
  const render = async () => {
    if (current() !== "#/") return;
    let sum;
    try { sum = await api("GET", "/api/me/summary"); } catch (e) { target.replaceChildren(h("p", { class: "bad" }, e.message)); return; }
    const cur = sum.account && sum.account.currency;
    const eff = ME.settings.effective;
    const parts = [h("div", { class: "pagehead" }, h("div", {}, h("h1", {}, "Dashboard"), h("div", { class: "muted small" }, broker ? `${brokerName(broker)} · ${broker.env === "live" ? "LIVE" : "Practice"} account ${broker.oanda_account_id} · updated ${ago(sum.account && sum.account.ts)}` : "No trading account connected")), controls(sum, broker))];
    if (!broker) {
      parts.push(h("div", { class: "card" }, h("h2", {}, "Connect your trading account"), h("p", { class: "muted" }, "Link your cTrader, MetaTrader or OANDA account to let the agent trade for you within your risk limits. Start with a practice account."), h("a", { class: "btn primary", href: "#/settings" }, "Connect account")));
      target.replaceChildren(...parts.filter(Boolean)); return;
    }
    if (sum.ai_mode && sum.ai_mode !== "claude") parts.push(h("div", { class: "banner info", role: "status" }, h("strong", {}, "Test mode: Claude is switched off"), h("span", {}, "Decisions here come from a simple built-in test rule, not real AI analysis. Only practice accounts trade in this mode.")));
    const ban = bannerFor(sum, broker); if (ban) parts.push(ban);
    const a = sum.account, l = sum.loss;
    const used = l ? Math.min(100, (l.daily_loss_pct / eff.daily_loss_pct) * 100) : 0;
    parts.push(h("div", { class: "grid kpis" },
      kpi("Equity", a ? money(a.equity, cur) : "—", a ? `Balance ${money(a.balance, cur)}` : ""),
      kpi("Today", l ? signed(l.day_pnl, cur) : "—", l ? pct(l.day_pnl_pct) + " since 00:00 UTC" : "", l ? cls(l.day_pnl) : ""),
      kpi("This week", l ? signed(l.week_pnl, cur) : "—", l ? pct(l.week_pnl_pct) + " since Monday" : "", l ? cls(l.week_pnl) : ""),
      h("div", { class: "kpi" }, h("div", { class: "label" }, "Daily loss budget used"), h("div", { class: "value" }, l ? l.daily_loss_pct.toFixed(2) + "%" : "—"),
        h("div", { class: "bar" + (used > 75 ? " danger" : ""), role: "progressbar", "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": Math.round(used) }, h("span", { style: `width:${used}%` })),
        h("div", { class: "sub" }, `Limit ${eff.daily_loss_pct}% · pauses until next UTC day`))));
    parts.push(h("div", { class: "card" }, h("h2", {}, "Equity, last 7 days"), equityChart(sum.equity, cur)));
    parts.push(h("div", { class: "card" }, h("h2", {}, `Open trades (${sum.open_trades.length})`), tradesTable(sum.open_trades, cur, true)));
    parts.push(h("div", { class: "card" }, h("h2", {}, "Recent decisions"), decisionRows(sum.decisions)));
    parts.push(h("div", { class: "card" }, h("h2", {}, "Closed trades"), tradesTable(sum.closed_trades, cur, false)));
    target.replaceChildren(...parts.filter(Boolean));
  };
  await render();
  clearInterval(timer); timer = setInterval(render, 15000);
}

function controls(sum, broker) {
  if (!broker) return h("div");
  const msg = h("div", { class: "msg", role: "status" });
  const paused = sum.bot.scope === "user" && sum.bot.state === "PAUSED";
  const locked = sum.bot.state === "KILLED" || sum.bot.scope === "system" && sum.bot.state !== "ACTIVE";
  const pauseBtn = h("button", { class: "btn", type: "button", disabled: locked, onclick: () => guarded(pauseBtn, msg, async () => { const r = await api("POST", paused ? "/api/me/resume" : "/api/me/pause", {}); setMsg(msg, r.message, true); setTimeout(() => route(), 600); }) }, paused ? "Resume trading" : "Pause trading");
  const flatBtn = h("button", { class: "btn ghost-danger", type: "button", onclick: async () => {
    const ok = await confirmDialog({ title: "Close all positions?", body: "This closes every open trade on your account at market now and pauses new trades.", phrase: "FLATTEN", danger: true, action: "Close all" });
    if (!ok) return;
    await guarded(flatBtn, msg, async () => { const r = await api("POST", "/api/me/flatten", { confirm: "FLATTEN" }); setMsg(msg, r.message, true); setTimeout(() => route(), 800); });
  } }, "Close all positions");
  return h("div", {}, h("div", { class: "row" }, pauseBtn, flatBtn), msg);
}

/* ---------------------------------------------------------------- settings */
const RISK_FIELDS = [
  ["risk_pct", "Risk per trade (% of equity)", "risk_pct", "0.01", "number"],
  ["daily_loss_pct", "Daily loss limit (%)", "daily_loss_pct", "0.1", "number"],
  ["weekly_loss_pct", "Weekly loss limit (%)", "weekly_loss_pct", "0.1", "number"],
  ["max_open_positions", "Max open positions", "max_open_positions", "1", "number"],
  ["min_confidence", "Minimum confidence (0–1)", "min_confidence", "0.01", "number"],
];
const CAP_WORD = { risk_pct: "at most", daily_loss_pct: "at most", weekly_loss_pct: "at most", max_open_positions: "at most", min_confidence: "at least" };

function settingsView() {
  const s = ME.settings;
  const target = h("div");
  $app.replaceChildren(shell(target));

  // risk
  const inputs = {};
  const rmsg = h("div", { class: "msg", role: "status" });
  const rbtn = h("button", { class: "btn primary", type: "submit" }, "Save limits");
  const riskForm = h("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault();
    const body = {}; for (const [k] of RISK_FIELDS) body[k] = inputs[k].value === "" ? null : Number(inputs[k].value);
    await guarded(rbtn, rmsg, async () => { const r = await api("PUT", "/api/me/settings", body); ME.settings = r; setMsg(rmsg, "Saved. These apply from the next analysis.", true); });
  } }, h("h2", {}, "My risk limits"), h("p", { class: "muted small" }, "You can be stricter than the system limits, never looser. Leave a field empty to use the system limit."));
  const fg = h("div", { class: "formgrid" });
  for (const [k, label, , step] of RISK_FIELDS) {
    inputs[k] = h("input", { type: "number", step, inputmode: "decimal", id: "f_" + k, value: s.values[k] ?? "" });
    fg.append(h("div", {}, h("label", { for: "f_" + k }, label), inputs[k], h("div", { class: "hint" }, `System limit: ${CAP_WORD[k]} ${s.caps[k]} · currently applied: ${s.effective[k]}`)));
  }
  riskForm.append(fg, h("div", { style: "margin-top:1rem" }, rbtn), rmsg);

  // broker
  const b = ME.broker;
  const bmsg = h("div", { class: "msg", role: "status" });
  const kind = h("select", { id: "b_kind" }, h("option", { value: "sim" }, "Practice simulator (free, fake prices)"), h("option", { value: "ctrader" }, "cTrader (free)"), h("option", { value: "metaapi" }, "MetaTrader 4/5 (any broker)"), h("option", { value: "oanda" }, "OANDA"));
  if (b && ["oanda", "metaapi", "sim"].includes(b.broker)) kind.value = b.broker;
  const ctBtn = h("button", { class: "btn primary", type: "button", disabled: !ME.ctrader_available, onclick: () => guarded(ctBtn, bmsg, async () => { const r = await api("POST", "/api/me/ctrader/start", {}); location.href = r.url; }) }, b && b.broker === "ctrader" ? "Reconnect with cTrader" : "Connect with cTrader");
  const ctPanel = h("div", {},
    h("p", { class: "muted small" }, "You sign in on cTrader's own page and pick the account. We never see your cTrader password. The agent can place and close trades; it can't withdraw funds."),
    ME.ctrader_available ? null : h("p", { class: "warn small" }, "cTrader isn't set up on this system yet. Ask the administrator."),
    h("div", { class: "row" }, ctBtn));
  const env = h("select", { id: "b_env" }, h("option", { value: "practice" }, "Practice (demo money)"), ME.live_available ? h("option", { value: "live" }, "Live (real money)") : null);
  const acct = h("input", { type: "text", id: "b_acct", placeholder: "101-001-1234567-001", autocomplete: "off", spellcheck: "false" });
  const tok = h("input", { type: "password", id: "b_tok", autocomplete: "off", placeholder: b && b.broker === "oanda" ? "New token (replaces stored)" : "OANDA API token" });
  const ack = h("input", { type: "text", id: "b_ack", autocomplete: "off", placeholder: "YES_I_UNDERSTAND" });
  const ackRow = h("div", { hidden: true }, h("label", { for: "b_ack" }, "Live trading uses real money. Type YES_I_UNDERSTAND to confirm"), ack);
  env.onchange = () => { ackRow.hidden = env.value !== "live"; };
  const bbtn = h("button", { class: "btn primary", type: "submit" }, "Connect account");
  const oandaPanel = h("form", { onsubmit: async (e) => {
    e.preventDefault();
    await guarded(bbtn, bmsg, async () => {
      const r = await api("PUT", "/api/me/broker", { broker: "oanda", env: env.value, account_id: acct.value, token: tok.value, acknowledge: ack.value.trim() });
      tok.value = ""; ME.broker = r.broker; setMsg(bmsg, "Connected and verified.", true); setTimeout(() => route(), 700);
    });
  } },
    h("p", { class: "muted small" }, "Create an API token in your OANDA account (Manage API Access) and paste it here. Your token is encrypted on the server and never shown again."),
    h("div", { class: "formgrid" }, h("div", {}, h("label", { for: "b_env" }, "Environment"), env), h("div", {}, h("label", { for: "b_acct" }, "Account ID"), acct)),
    h("label", { for: "b_tok" }, "API token"), tok, ackRow, h("div", { class: "row", style: "margin-top:1rem" }, bbtn));
  const mtEnv = h("select", { id: "mt_env" }, h("option", { value: "practice" }, "Demo account"), ME.live_available ? h("option", { value: "live" }, "Live (real money)") : null);
  const mtPlat = h("select", { id: "mt_plat" }, h("option", { value: "mt5" }, "MetaTrader 5"), h("option", { value: "mt4" }, "MetaTrader 4"));
  const mtLogin = h("input", { type: "text", id: "mt_login", inputmode: "numeric", autocomplete: "off", placeholder: "e.g. 51234567" });
  const mtServer = h("input", { type: "text", id: "mt_server", autocomplete: "off", spellcheck: "false", placeholder: "as shown at MetaTrader login, e.g. Exness-MT5Real8" });
  const mtPass = h("input", { type: "password", id: "mt_pass", autocomplete: "off" });
  const mtAck = h("input", { type: "text", id: "mt_ack", autocomplete: "off", placeholder: "YES_I_UNDERSTAND" });
  const mtAckRow = h("div", { hidden: true }, h("label", { for: "mt_ack" }, "Live trading uses real money. Type YES_I_UNDERSTAND to confirm"), mtAck);
  mtEnv.onchange = () => { mtAckRow.hidden = mtEnv.value !== "live"; };
  const mtBtn = h("button", { class: "btn primary", type: "submit" }, "Log in to MetaTrader account");
  const mtPanel = h("form", { onsubmit: async (e) => {
    e.preventDefault();
    await guarded(mtBtn, bmsg, async () => {
      setMsg(bmsg, "Logging in to your broker... this can take up to a minute.", true);
      const r = await api("PUT", "/api/me/broker", { broker: "metaapi", env: mtEnv.value, platform: mtPlat.value, login: mtLogin.value, server: mtServer.value, password: mtPass.value, acknowledge: mtAck.value.trim() });
      mtPass.value = ""; ME.broker = r.broker; setMsg(bmsg, "Connected and verified.", true); setTimeout(() => route(), 700);
    });
  } },
    ME.metaapi_available ? null : h("p", { class: "warn small" }, "MetaTrader isn't set up on this system yet. Ask the administrator."),
    h("p", { class: "muted small" }, "Log in with your existing MT4/MT5 account (for example your Exness login). Nothing new is opened at your broker, and you can keep following trades in the MetaTrader phone app. Use the main trading password, not the read-only investor password. It is sent once to our connection provider (MetaApi) to log in and is not stored by us. Try a demo account first."),
    h("div", { class: "formgrid" }, h("div", {}, h("label", { for: "mt_plat" }, "Platform"), mtPlat), h("div", {}, h("label", { for: "mt_env" }, "Account type"), mtEnv), h("div", {}, h("label", { for: "mt_login" }, "MT login number (existing account)"), mtLogin), h("div", {}, h("label", { for: "mt_server" }, "Server name"), mtServer)),
    h("label", { for: "mt_pass" }, "MT trading password (not investor)"), mtPass, mtAckRow, h("div", { class: "row", style: "margin-top:1rem" }, mtBtn));
  const simBtn = h("button", { class: "btn primary", type: "button", onclick: () => guarded(simBtn, bmsg, async () => { const r = await api("PUT", "/api/me/broker", { broker: "sim" }); ME.broker = r.broker; setMsg(bmsg, "Connected.", true); setTimeout(() => route(), 700); }) }, "Use the practice simulator");
  const simPanel = h("div", {}, h("p", { class: "muted small" }, "A free demo account with $10,000 of pretend money on simulated prices. Prices are not real market data, so use it to try the app, not to judge a strategy. It resets when the server restarts."), h("div", { class: "row" }, simBtn));
  const showKind = () => { simPanel.hidden = kind.value !== "sim";  ctPanel.hidden = kind.value !== "ctrader"; mtPanel.hidden = kind.value !== "metaapi"; oandaPanel.hidden = kind.value !== "oanda"; };
  kind.onchange = showKind; showKind();
  const brokerCard = h("div", { class: "card" }, h("h2", {}, "Trading account"),
    b ? h("p", {}, h("span", { class: "pill " + (b.status === "ok" ? "good" : "bad") }, b.status === "ok" ? "Connected" : "Needs attention"), " ", `${brokerName(b)} · ${b.env === "live" ? "Live" : "Practice"} · ${b.oanda_account_id}${b.currency ? " · " + b.currency : ""}`) : h("p", { class: "muted" }, "Not connected. Choose where your trading account is."),
    b && b.last_error ? h("p", { class: "bad small" }, b.last_error) : null,
    h("label", { for: "b_kind" }, b ? "Replace with" : "Broker"), kind, simPanel, ctPanel, mtPanel, oandaPanel,
    b ? h("div", { class: "row", style: "margin-top:1rem" }, h("button", { class: "btn ghost-danger", type: "button", onclick: async () => { const ok = await confirmDialog({ title: "Disconnect your account?", body: "The agent will stop trading for you. You must have no open trades.", action: "Disconnect", danger: true }); if (!ok) return; try { await api("DELETE", "/api/me/broker"); ME.broker = null; route(); } catch (e2) { setMsg(bmsg, e2.message); } } }, "Disconnect")) : null, bmsg);

  // telegram
  const tmsg = h("div", { class: "msg", role: "status" });
  const tcode = h("div");
  const tbtn = h("button", { class: "btn", type: "button", onclick: () => guarded(tbtn, tmsg, async () => { const r = await api("POST", "/api/me/telegram/link", {}); tcode.replaceChildren(h("p", {}, "Open Telegram, find the bot", r.bot ? " (" + r.bot + ")" : "", " and send:"), h("p", { class: "invite" }, "/link " + r.code), h("p", { class: "muted small" }, `The code works once and expires in ${r.expires_in_minutes} minutes.`)); }) }, ME.user.telegram_linked ? "Link a different chat" : "Link Telegram");
  const tcard = h("div", { class: "card" }, h("h2", {}, "Telegram"), h("p", { class: "muted" }, ME.user.telegram_linked ? "Linked. You get alerts here and can use /status, /pause, /resume and /flatten for your own account." : "Get alerts and control your account from Telegram."), h("div", { class: "row" }, tbtn, ME.user.telegram_linked ? h("button", { class: "btn ghost-danger", type: "button", onclick: async () => { try { await api("DELETE", "/api/me/telegram"); ME.user.telegram_linked = false; route(); } catch (e) { setMsg(tmsg, e.message); } } }, "Unlink") : null), tcode, tmsg);

  // password
  const cur = h("input", { type: "password", autocomplete: "current-password", id: "p_cur" }), nw = h("input", { type: "password", autocomplete: "new-password", id: "p_new", minlength: 12 });
  const pmsg = h("div", { class: "msg", role: "status" }), pbtn = h("button", { class: "btn", type: "submit" }, "Change password");
  const pcard = h("form", { class: "card", onsubmit: async (e) => { e.preventDefault(); await guarded(pbtn, pmsg, async () => { await api("PUT", "/api/me/password", { current: cur.value, new: nw.value }); cur.value = nw.value = ""; setMsg(pmsg, "Password changed. Other sessions were signed out.", true); }); } },
    h("h2", {}, "Password"), h("div", { class: "formgrid" }, h("div", {}, h("label", { for: "p_cur" }, "Current password"), cur), h("div", {}, h("label", { for: "p_new" }, "New password (12+ characters)"), nw)), h("div", { style: "margin-top:1rem" }, pbtn), pmsg);

  target.append(h("div", { class: "pagehead" }, h("h1", {}, "Settings")), brokerCard, riskForm, tcard, pcard);
}

/* ---------------------------------------------------------------- admin */
async function adminView() {
  const target = h("div");
  $app.replaceChildren(shell(target));
  const render = async () => {
    if (current() !== "#/admin") return;
    let o;
    try { o = await api("GET", "/api/admin/overview"); } catch (e) { target.replaceChildren(h("p", { class: "bad" }, e.message)); return; }
    const sysMsg = h("div", { class: "msg", role: "status" });
    const sysAct = (label, path, opts) => h("button", { class: "btn " + (opts.danger ? "danger" : ""), type: "button", onclick: async () => {
      let body = {};
      if (opts.phrase) { const v = await confirmDialog({ title: opts.title, body: opts.body, phrase: opts.phrase, danger: opts.danger, action: label }); if (!v) return; body = { confirm: opts.phrase }; }
      try { const r = await api("POST", path, body); setMsg(sysMsg, r.message, true); setTimeout(render, 500); } catch (e) { setMsg(sysMsg, e.message); }
    } }, label);
    const sys = o.system;
    const sysBanner = sys.state === "KILLED" ? h("div", { class: "banner bad", role: "status" }, h("strong", {}, "System kill-switch is ON"), h("span", {}, sys.reason + " No account can trade until you reset it."))
      : sys.state === "PAUSED" ? h("div", { class: "banner warn", role: "status" }, h("strong", {}, "System paused"), h("span", {}, "No new trades for any account.")) : null;
    const aiSel = h("select", { id: "ai_mode", "aria-label": "AI mode" }, ...AI_MODES.map(([v, l]) => h("option", { value: v }, l)));
    aiSel.value = o.settings.ai_mode;
    const aiMsg = h("div", { class: "msg", role: "status" });
    const aiHint = h("p", { class: "muted small" }, (AI_MODES.find((x) => x[0] === aiSel.value) || [])[2] || "");
    aiSel.onchange = () => { aiHint.textContent = (AI_MODES.find((x) => x[0] === aiSel.value) || [])[2] || ""; };
    const aiBtn = h("button", { class: "btn primary", type: "button", onclick: () => guarded(aiBtn, aiMsg, async () => {
      await api("PUT", "/api/admin/settings", { ai_mode: aiSel.value });
      setMsg(aiMsg, "Switched to: " + aiLabel(aiSel.value) + ". Applies from the next analysis.", true); setTimeout(render, 400);
    }) }, "Apply");
    const aiCard = h("div", { class: "card" }, h("h2", {}, "AI mode"), h("p", { class: "muted small" }, "Switch any time; no restart. Currently: " + aiLabel(o.settings.ai_mode) + "."), h("div", { class: "row" }, aiSel, aiBtn), aiHint, aiMsg,
      o.settings.ai_mode === "claude" && !o.claude_key_configured ? h("p", { class: "bad small" }, "No ANTHROPIC_API_KEY on the server: every analysis will HOLD until you add one.") : null);
    const invMsg = h("div", { class: "msg", role: "status" }), invOut = h("div");
    const em = h("input", { type: "email", id: "i_em", required: true, autocomplete: "off" }), nm = h("input", { type: "text", id: "i_nm", autocomplete: "off" });
    const role = h("select", { id: "i_role" }, h("option", { value: "user" }, "User"), h("option", { value: "superadmin" }, "Superadmin"));
    const invBtn = h("button", { class: "btn primary", type: "submit" }, "Create invitation");
    const showInvite = (r) => invOut.replaceChildren(h("p", {}, "Send this link to the user. It is shown only once and expires in " + r.expires_in_hours + " hours."), h("p", { class: "invite" }, r.invite_url));
    const invite = h("form", { class: "card", onsubmit: async (e) => { e.preventDefault(); await guarded(invBtn, invMsg, async () => { const r = await api("POST", "/api/admin/users", { email: em.value, display_name: nm.value, role: role.value }); em.value = nm.value = ""; showInvite(r); setTimeout(render, 300); }); } },
      h("h2", {}, "Invite a user"), h("div", { class: "formgrid" }, h("div", {}, h("label", { for: "i_em" }, "Email"), em), h("div", {}, h("label", { for: "i_nm" }, "Name"), nm), h("div", {}, h("label", { for: "i_role" }, "Role"), role)), h("div", { style: "margin-top:1rem" }, invBtn), invMsg, invOut);

    const act = (u, label, path, danger) => h("button", { class: "btn" + (danger ? " ghost-danger" : ""), type: "button", onclick: async () => {
      if (path.endsWith("/disable") || path.endsWith("/kill")) { const ok = await confirmDialog({ title: label + " " + u.email + "?", body: path.endsWith("/kill") ? "Closes all their positions and locks trading until you reset it." : "They are signed out and trading stops. Open trades keep their stop-loss/take-profit.", action: label, danger: true }); if (!ok) return; }
      try { const r = await api("POST", path, {}); if (r.invite_url) showInvite(r); else setMsg(sysMsg, r.message || r.note || "Done.", true); setTimeout(render, 300); } catch (e) { setMsg(sysMsg, e.message); }
    } }, label);
    const rows = o.users.map((u) => {
      const acts = [];
      if (u.status === "invited") acts.push(act(u, "New invite link", `/api/admin/users/${u.id}/reinvite`));
      if (u.status === "active" && u.id !== ME.user.id) acts.push(act(u, "Reset password link", `/api/admin/users/${u.id}/reinvite`));
      if (u.status === "active" && u.id !== ME.user.id) acts.push(act(u, "Disable", `/api/admin/users/${u.id}/disable`, true));
      if (u.status === "disabled") acts.push(act(u, "Enable", `/api/admin/users/${u.id}/enable`));
      if (u.broker && u.state === "KILLED") acts.push(act(u, "Reset kill", `/api/admin/users/${u.id}/reset-kill`));
      if (u.broker && u.status === "active") acts.push(act(u, "Kill", `/api/admin/users/${u.id}/kill`, true));
      const st = u.status !== "active" ? [u.status, u.status === "disabled" ? "bad" : "info"] : !u.broker ? ["No account", ""] : u.broker.status !== "ok" ? ["Broker issue", "bad"] : u.state === "KILLED" ? ["Killed", "bad"] : u.state === "PAUSED" ? ["Paused", "warn"] : u.state === "ACTIVE" ? ["Trading", "good"] : ["Waiting", ""];
      const L = (label, cell, extra) => { cell.setAttribute("data-label", label); if (extra) cell.className = extra; return cell; };
      return h("tr", {}, L("", h("td", {}, h("div", {}, u.display_name), h("div", { class: "muted small" }, u.email)), "first"), L("Role", h("td", {}, u.role === "superadmin" ? "Admin" : "User")), L("Status", h("td", {}, h("span", { class: "pill " + st[1] }, st[0]))),
        L("Account", h("td", {}, u.broker ? `${u.broker.env === "live" ? "Live" : "Practice"}` : "—")), L("Equity", h("td", {}, u.equity != null ? money(u.equity, u.currency) : "—"), "num"), L("Today", h("td", {}, u.day_pnl_pct != null ? pct(u.day_pnl_pct) : "—"), "num " + cls(u.day_pnl_pct)),
        L("Open trades", h("td", {}, String(u.open_trades ?? "—")), "num"), L("Telegram", h("td", {}, u.telegram_linked ? "Yes" : "No")), L("", h("td", {}, h("div", { class: "row" }, ...acts)), "acts"));
    });
    const table = h("div", { class: "tablewrap" }, h("table", { class: "stack" }, h("thead", {}, h("tr", {}, ...["User", "Role", "Status", "Account", "Equity", "Today", "Open", "Telegram", ""].map((t, i) => h("th", { class: [4, 5, 6].includes(i) ? "num" : "" }, t)))), h("tbody", {}, rows)));
    const c = o.counts;
    target.replaceChildren(
      ...[h("div", { class: "pagehead" }, h("div", {}, h("h1", {}, "Overview & users"), h("div", { class: "muted small" }, `Last analysis ${ago(sys.last_cycle_at)} · AI: ${aiLabel(o.settings.ai_mode)} · live trading ${o.settings.allow_live ? "allowed" : "off"}${o.live_armed ? "" : " (not armed on the server)"}`))),
      sysBanner, aiCard,
      h("div", { class: "grid kpis" }, kpi("Active users", c.active || 0), kpi("Connected accounts", c.connected || 0), kpi("Invited", c.invited || 0), kpi("Disabled", c.disabled || 0)),
      h("div", { class: "card" }, h("h2", {}, "Whole system"), h("div", { class: "row" },
        sys.state === "PAUSED" ? sysAct("Resume all", "/api/admin/system/resume", {}) : sysAct("Pause all", "/api/admin/system/pause", {}),
        sys.state === "KILLED" ? sysAct("Reset system kill", "/api/admin/system/reset-kill", { phrase: "RESET", title: "Reset the system kill-switch?", body: "Accounts stay paused until each user resumes. Make sure the cause is resolved." }) : sysAct("Emergency kill", "/api/admin/system/kill", { phrase: "KILL", danger: true, title: "Kill everything?", body: "Closes every position on every connected account and locks all trading until you reset it." })), sysMsg),
      h("div", { class: "card" }, h("h2", {}, `Users (${o.users.length})`), table), invite].filter(Boolean));
  };
  await render();
  clearInterval(timer); timer = setInterval(render, 20000);
}

const SYS_FIELDS = [
  ["risk_pct_cap", "Max risk per trade (%)", "0.05"], ["daily_loss_pct_cap", "Max daily loss (%)", "0.25"], ["weekly_loss_pct_cap", "Max weekly loss (%)", "0.5"],
  ["max_open_positions_cap", "Max open positions per user", "1"], ["min_confidence_floor", "Minimum confidence floor", "0.01"],
  ["max_data_age_seconds", "Max price age (seconds)", "5"], ["news_blackout_minutes", "News blackout (± minutes)", "5"], ["claude_total_timeout_s", "Claude timeout (seconds)", "5"],
];
async function adminSettingsView() {
  const target = h("div"); $app.replaceChildren(shell(target));
  let d; try { d = await api("GET", "/api/admin/settings"); } catch (e) { target.append(h("p", { class: "bad" }, e.message)); return; }
  const s = d.settings, ins = {}, msg = h("div", { class: "msg", role: "status" });
  const fg = h("div", { class: "formgrid" });
  for (const [k, label, step] of SYS_FIELDS) { ins[k] = h("input", { type: "number", step, id: "s_" + k, value: s[k] }); fg.append(h("div", {}, h("label", { for: "s_" + k }, label), ins[k])); }
  const tf = h("select", { id: "s_tf" }, h("option", { value: "H1" }, "H1 (hourly)"), h("option", { value: "M15" }, "M15 (every 15 min)")); tf.value = s.analysis_timeframe;
  const pairs = h("input", { type: "text", id: "s_pairs", value: s.enabled_pairs.join(", ") });
  const models = h("datalist", { id: "model_list" }, ...["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"].map((m) => h("option", { value: m })));
  const m1 = h("input", { type: "text", id: "s_m1", list: "model_list", value: s.claude_model_analysis }), m2 = h("input", { type: "text", id: "s_m2", list: "model_list", value: s.claude_model_light });
  const aiMode = h("select", { id: "s_ai" }, ...AI_MODES.map(([v, l]) => h("option", { value: v }, l))); aiMode.value = s.ai_mode;
  const live = h("input", { type: "checkbox", id: "s_live", disabled: !d.live_armed }); live.checked = s.allow_live;
  fg.append(h("div", {}, h("label", { for: "s_ai" }, "AI mode"), aiMode, h("div", { class: "hint" }, d.claude_key_configured ? "Claude key found on the server." : "No Claude key on the server: Claude mode is unavailable.")), models,
    h("div", {}, h("label", { for: "s_tf" }, "Analysis timeframe"), tf), h("div", {}, h("label", { for: "s_pairs" }, "Pairs (comma separated)"), pairs), h("div", {}, h("label", { for: "s_m1" }, "Analysis model"), m1), h("div", {}, h("label", { for: "s_m2" }, "Light model (alerts)"), m2));
  const btn = h("button", { class: "btn primary", type: "submit" }, "Save settings");
  const form = h("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault();
    const body = { ai_mode: aiMode.value, analysis_timeframe: tf.value, enabled_pairs: pairs.value.split(",").map((x) => x.trim()).filter(Boolean), claude_model_analysis: m1.value.trim(), claude_model_light: m2.value.trim(), allow_live: live.checked };
    for (const [k] of SYS_FIELDS) body[k] = Number(ins[k].value);
    if (live.checked && !s.allow_live) { const v = await confirmDialog({ title: "Allow live accounts?", body: "Users will be able to connect real-money trading accounts. Be sure you are permitted to operate this for other people.", phrase: "YES_I_UNDERSTAND", danger: true, action: "Allow live" }); if (!v) return; body.confirm_live = "YES_I_UNDERSTAND"; }
    await guarded(btn, msg, async () => { const r = await api("PUT", "/api/admin/settings", body); Object.assign(s, r.settings); setMsg(msg, r.changed.length ? "Saved: " + r.changed.join(", ") + ". Applies from the next cycle; users' own limits are re-clamped to the new caps." : "No changes.", true); });
  } }, h("h2", {}, "Limits and behaviour"), h("p", { class: "muted small" }, "These are hard caps: users can only be stricter. Changes are written to the audit log."), fg,
    h("div", { style: "margin-top:1rem" }, h("label", { for: "s_live" }, live, " Allow live (real-money) accounts"), h("div", { class: "hint" }, d.live_armed ? "The server is armed for live trading." : "Disabled: set LIVE_TRADING_ARMED on the server first.")),
    h("div", { style: "margin-top:1rem" }, btn), msg);
  target.append(h("div", { class: "pagehead" }, h("h1", {}, "System settings")), form);
}

async function auditView() {
  const target = h("div"); $app.replaceChildren(shell(target));
  let d; try { d = await api("GET", "/api/admin/audit"); } catch (e) { target.append(h("p", { class: "bad" }, e.message)); return; }
  const rows = d.entries.map((a) => h("tr", {}, h("td", {}, when(a.ts)), h("td", {}, a.actor_email || (a.actor_id == null ? "system" : "#" + a.actor_id)), h("td", {}, a.action), h("td", { class: "mono" }, a.detail || "")));
  target.append(h("div", { class: "pagehead" }, h("h1", {}, "Audit log")), h("div", { class: "card" }, d.entries.length ? h("div", { class: "tablewrap" }, h("table", {}, h("thead", {}, h("tr", {}, ...["When", "Who", "Action", "Detail"].map((t) => h("th", {}, t)))), h("tbody", {}, rows))) : h("p", { class: "empty" }, "Nothing recorded yet.")));
}

/* ---------------------------------------------------------------- cTrader account chooser */
async function connectCtrader(flag) {
  const target = h("div"); $app.replaceChildren(shell(target));
  const head = h("div", { class: "pagehead" }, h("h1", {}, "Connect cTrader"));
  const msg = h("div", { class: "msg", role: "status" });
  const retry = h("a", { class: "btn", href: "#/settings" }, "Back to settings");
  if (flag !== "choose") {
    target.append(head, h("div", { class: "card" }, h("p", {}, flag === "failed" ? "cTrader didn't accept the sign-in. Nothing was connected." : "That sign-in link expired or was already used."), retry));
    return;
  }
  let data;
  try { data = await api("GET", "/api/me/ctrader/accounts"); } catch (e) { target.append(head, h("div", { class: "card" }, h("p", { class: "bad" }, e.message), retry)); return; }
  if (data.expired || !data.accounts.length) { target.append(head, h("div", { class: "card" }, h("p", {}, data.expired ? "The sign-in expired. Start again from Settings." : "That cTrader login has no trading accounts. Create a demo account in cTrader first."), retry)); return; }
  const sel = h("select", { id: "ct_acct" }, ...data.accounts.map((a) => h("option", { value: a.account_id }, `${a.env === "live" ? "LIVE" : "Demo"} · ${a.account_id}${a.login ? " · login " + a.login : ""}${a.broker ? " · " + a.broker : ""}`)));
  const ack = h("input", { type: "text", id: "ct_ack", autocomplete: "off", placeholder: "YES_I_UNDERSTAND" });
  const ackRow = h("div", { hidden: true }, h("label", { for: "ct_ack" }, "Live trading uses real money. Type YES_I_UNDERSTAND to confirm"), ack);
  const isLive = () => (data.accounts.find((a) => a.account_id === sel.value) || {}).env === "live";
  sel.onchange = () => { ackRow.hidden = !isLive(); };
  const btn = h("button", { class: "btn primary", type: "submit" }, "Use this account");
  target.append(head, h("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault();
    await guarded(btn, msg, async () => {
      const r = await api("PUT", "/api/me/broker", { broker: "ctrader", account_id: sel.value, acknowledge: ack.value.trim() });
      ME.broker = r.broker; setMsg(msg, "Connected and verified.", true); setTimeout(() => { location.hash = "#/"; }, 700);
    });
  } }, h("h2", {}, "Choose the account to trade"), h("p", { class: "muted small" }, "Start with a demo account. You can switch later in Settings."), h("label", { for: "ct_acct" }, "Account"), sel, ackRow, h("div", { class: "row", style: "margin-top:1rem" }, btn, retry), msg));
}

/* ---------------------------------------------------------------- router */
async function route() {
  clearInterval(timer);
  const hash = current();
  const inv = hash.match(/^#\/invite\/(.+)$/);
  if (inv) { if (ME) { ME = null; } return inviteView(decodeURIComponent(inv[1])); }
  if (!ME) { if (hash !== "#/login") { location.hash = "#/login"; return; } return loginView(); }
  if (hash === "#/login") { location.hash = "#/"; return; }
  const admin = ME.user.role === "superadmin";
  if (hash === "#/") return dashboardView();
  if (hash === "#/settings") return settingsView();
  const ct = hash.match(/^#\/connect-ctrader\/(choose|expired|failed)$/);
  if (ct) return connectCtrader(ct[1]);
  if (hash === "#/admin" && admin) return adminView();
  if (hash === "#/admin/settings" && admin) return adminSettingsView();
  if (hash === "#/admin/audit" && admin) return auditView();
  location.hash = "#/";
}

async function boot() {
  try {
    const s = await api("GET", "/api/session");
    ME = s.signed_in ? await api("GET", "/api/me") : null;
  } catch { ME = null; }
  await route();
}
window.addEventListener("hashchange", route);
boot();
