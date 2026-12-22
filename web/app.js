// Screen renderer: draws every screen from /api/_spec. Nothing here knows about any template.
"use strict";

let KC = "", CLIENT = "";                 // from /api/config; one Keycloak realm per tenant, named t-<tenant>
const $main = document.getElementById("main");
let SPEC = null;
const labelCache = {};                    // entity -> {id: label}
const peopleCache = {};                   // Keycloak user id -> display name

// ---------- tiny DOM helper (text only, never HTML) ----------
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v == null) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}
// Field names that read badly as words get a plain label instead.
const LABELS = { subject_label: "For", subject_type: "For type", subject_id: "For record", kind: "Type" };
const human = s => LABELS[s] || s.replace(/_/g, " ").replace(/^./, c => c.toUpperCase());
function toast(msg) { const t = document.getElementById("toast"); t.textContent = msg; t.className = "show"; clearTimeout(t._h); t._h = setTimeout(() => t.className = "", 3500); }

// ---------- sign-in: OpenID Connect code flow with PKCE ----------
const b64url = buf => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const tenant = () => localStorage.getItem("tenant");
const realmUrl = () => `${KC}/realms/t-${tenant()}/protocol/openid-connect`;
const redirectUri = () => location.origin + location.pathname;

async function login() {
  const verifier = b64url(crypto.getRandomValues(new Uint8Array(32)));
  const challenge = b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  const state = b64url(crypto.getRandomValues(new Uint8Array(16)));
  sessionStorage.setItem("pkce", JSON.stringify({ verifier, state, hash: location.hash }));
  const q = new URLSearchParams({ client_id: CLIENT, redirect_uri: redirectUri(), response_type: "code",
    scope: "openid", code_challenge: challenge, code_challenge_method: "S256", state });
  location.assign(`${realmUrl()}/auth?${q}`);
}

async function tokenRequest(body) {
  const r = await fetch(`${realmUrl()}/token`, { method: "POST", body: new URLSearchParams({ client_id: CLIENT, ...body }) });
  if (!r.ok) throw new Error("sign-in failed");
  const t = await r.json();
  t.expires_at = Date.now() + (t.expires_in - 20) * 1000;
  sessionStorage.setItem("tokens", JSON.stringify(t));
  return t;
}

async function finishLogin() {
  const p = new URLSearchParams(location.search);
  if (!p.get("code")) return false;
  const saved = JSON.parse(sessionStorage.getItem("pkce") || "{}");
  history.replaceState(null, "", redirectUri() + (saved.hash || ""));
  if (p.get("state") !== saved.state) throw new Error("sign-in state did not match; try again");
  await tokenRequest({ grant_type: "authorization_code", code: p.get("code"), redirect_uri: redirectUri(), code_verifier: saved.verifier });
  sessionStorage.removeItem("pkce");
  return true;
}

async function accessToken() {
  let t = JSON.parse(sessionStorage.getItem("tokens") || "null");
  if (!t) return null;
  if (Date.now() > t.expires_at) {
    try { t = await tokenRequest({ grant_type: "refresh_token", refresh_token: t.refresh_token }); }
    catch { sessionStorage.removeItem("tokens"); return null; }
  }
  return t.access_token;
}

function logout() {
  const t = JSON.parse(sessionStorage.getItem("tokens") || "{}");
  sessionStorage.removeItem("tokens");
  const q = new URLSearchParams({ client_id: CLIENT, post_logout_redirect_uri: redirectUri() });
  if (t.id_token) q.set("id_token_hint", t.id_token);
  location.assign(`${realmUrl()}/logout?${q}`);
}

// ---------- API ----------
async function api(path, opts = {}) {
  const token = await accessToken();
  if (!token) { await login(); throw new Error("signing in"); }
  const headers = { Authorization: `Bearer ${token}`, ...(opts.json ? { "Content-Type": "application/json" } : {}) };
  const r = await fetch(`/api${path}`, { method: opts.method || "GET", headers, body: opts.json ? JSON.stringify(opts.json) : opts.body });
  const body = r.status !== 204 && r.headers.get("content-type")?.includes("json") ? await r.json() : null;
  if (!r.ok) {
    const d = body?.detail;
    const msg = typeof d === "string" ? d : d?.message ? `${d.message}` : `request failed (${r.status})`;
    const err = new Error(msg); err.status = r.status; err.missing = d?.missing || []; throw err;
  }
  return body;
}

// ---------- values ----------
const fieldsOf = e => SPEC.entities[e]?.fields || {};
function labelOf(entity, row) {
  const f = fieldsOf(entity);
  // A record's name: its number, name or title, else its first unique text field, else its first text.
  for (const k of ["number", "name", "title"]) if (f[k] && row[k]) return row[k];
  for (const [k, d] of Object.entries(f)) if (d.type === "text" && d.unique && row[k]) return row[k];
  for (const [k, d] of Object.entries(f)) if (d.type === "ref" && d.to === "user" && peopleCache[row[k]]) return peopleCache[row[k]];
  for (const [k, d] of Object.entries(f)) if (d.type === "text" && row[k]) return row[k];
  return row.id?.slice(0, 8);
}
// The label and, where that is only a number, what the record is: "WO-12 · Laptop will not boot".
function headingOf(entity, row) {
  const label = labelOf(entity, row), name = row[SPEC.entities[entity].name];
  return name && name !== label ? `${label} · ${name}` : label;
}
async function labels(entity) {
  if (labelCache[entity]) return labelCache[entity];
  labelCache[entity] = {};
  if (!SPEC.entities[entity]) return labelCache[entity];
  try {
    const { items } = await api(`/${entity}?limit=200`);
    await people(entity, items);
    for (const r of items) labelCache[entity][r.id] = labelOf(entity, r);
  } catch { /* the caller may not read this entity: show ids */ }
  return labelCache[entity];
}
// Names for the people (user refs) in these rows, fetched once per id.
async function people(entity, rows) {
  const userFields = Object.entries(fieldsOf(entity)).filter(([, f]) => f.type === "ref" && f.to === "user").map(([n]) => n);
  const ids = [...new Set(rows.flatMap(r => userFields.map(n => r[n])).filter(v => v && !(v in peopleCache)))];
  for (let i = 0; i < ids.length; i += 100) {
    try { Object.assign(peopleCache, (await api(`/_people?ids=${ids.slice(i, i + 100).join(",")}`)).names); }
    catch { /* names are a nicety: fall back to "—" */ }
  }
}
// A value by its type alone.
function showAs(f, v) {
  if (v == null || v === "") return "";
  if (f.type === "money") return (v / 100).toFixed(2);
  if (f.type === "datetime") return new Date(v).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  if (f.type === "bool") return v ? "Yes" : "No";
  if (f.type === "choice") return human(v);
  if (f.type === "list") return v.join(", ");
  return String(v);
}
// A record's field: by its type, plus what only a record knows (names of others, its clock, its files).
function show(entity, name, v, row) {
  if (v == null || v === "") return "";
  const f = fieldsOf(entity)[name] || {};
  if (name === "status") return h("span", { class: "status" }, human(v));
  if (f.type === "datetime" || name.endsWith("_at")) {
    const late = name === SPEC.entities[entity]?.clock && new Date(v) < new Date();
    return h("span", { class: late ? "late" : "" }, showAs({ type: "datetime" }, v));
  }
  if (f.type === "ref" && f.to !== "user") return labelCache[f.to]?.[v] || String(v).slice(0, 8);
  if (f.type === "ref" && f.to === "user") return v === SPEC.user_id ? "You" : (peopleCache[v] || "—");
  if (f.type === "file") return row?.id ? h("button", { type: "button", onclick: () => download(entity, name, row) }, "Download") : "Attached";
  return showAs(f, v);
}

// ---------- files ----------
async function upload(file, name) {
  const fd = new FormData(); fd.append("file", file, name);
  return (await api("/files", { method: "POST", body: fd })).file;
}
async function download(entity, name, row) {
  try {
    const r = await fetch(`/api/${entity}/${row.id}/${name}`, { headers: { Authorization: `Bearer ${await accessToken()}` } });
    if (!r.ok) throw new Error(`could not download the file (${r.status})`);
    const url = URL.createObjectURL(await r.blob());
    h("a", { href: url, download: String(row[name]).split("/").pop() }).click();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (e) { toast(e.message); }
}

// One input per field, from its type in the spec.
async function input(entity, name, value) {
  const f = fieldsOf(entity)[name] || { type: "text" };
  const attrs = { name, required: f.required && f.type !== "bool" };
  if (f.type === "long_text") return h("textarea", attrs, value || "");
  if (f.type === "choice") return h("select", attrs, f.required || f.default != null ? null : h("option", { value: "" }, ""),
    f.of.map(o => h("option", { value: o, selected: (value ?? f.default) === o }, human(o))));
  if (f.type === "ref" && f.to === "user") {
    const { items } = await api(`/_people/choices?entity=${encodeURIComponent(entity)}&field=${encodeURIComponent(name)}`);
    return h("select", attrs, h("option", { value: "" }, f.required ? "Choose…" : "None"),
      items.map(p => h("option", { value: p.id, selected: value === p.id }, p.name)));
  }
  if (f.type === "ref" && f.to !== "user") {
    const opts = await labels(f.to);
    return h("select", attrs, h("option", { value: "" }, f.required ? "Choose…" : "None"),
      Object.entries(opts).map(([id, l]) => h("option", { value: id, selected: value === id }, l)));
  }
  if (f.type === "datetime") return h("input", { ...attrs, type: "datetime-local" });
  if (f.type === "date") return h("input", { ...attrs, type: "date", value: value || "" });
  if (f.type === "number") return h("input", { ...attrs, type: "number", step: "any", value: value ?? "" });
  if (f.type === "money") return h("input", { ...attrs, type: "number", step: "0.01", min: "0", value: value != null ? value / 100 : "" });
  if (f.type === "file") return h("input", { ...attrs, type: "file", accept: "image/png,image/jpeg,application/pdf" });
  if (f.type === "bool") return h("input", { ...attrs, type: "checkbox", checked: !!value });
  return h("input", { ...attrs, type: "text", value: value || "", placeholder: f.type === "list" ? "comma, separated" : null });
}
// The form's values, ready to send; a chosen file is uploaded first and becomes its key.
async function readInputs(entity, form) {
  const out = {};
  for (const el of form.querySelectorAll("[name]")) {
    const f = fieldsOf(entity)[el.name] || {};
    let v = el.type === "checkbox" ? el.checked : el.value;
    if (v === "" && f.type !== "bool") continue;
    if (f.type === "file") v = await upload(el.files[0], el.files[0].name);
    if (f.type === "number") v = Number(v);
    if (f.type === "money") v = Math.round(Number(v) * 100);
    if (f.type === "datetime") v = new Date(v).toISOString();
    if (f.type === "list") v = v.split(",").map(s => s.trim()).filter(Boolean);
    out[el.name] = v;
  }
  return out;
}
async function fieldset(entity, names, values = {}, required = []) {
  const els = [];
  for (const n of names) {
    const must = fieldsOf(entity)[n]?.required || required.includes(n);
    const el = await input(entity, n, values[n]);
    if (must && fieldsOf(entity)[n]?.type !== "bool") el.required = true;
    const f = fieldsOf(entity)[n];
    const preset = f?.type === "choice" && f.default != null;   // always has a value, so never "optional"
    els.push(h("label", {}, human(n) + (must || preset ? "" : " (optional)"), el));
  }
  return els;
}

// ---------- screens ----------
const kinds = { create: screenCreate, list: screenList, signoff: screenSignoff, report: screenReport };

async function screenCreate(form) {
  const err = h("p", { class: "error", role: "alert" });
  const el = h("form", { class: "fields card" }, await fieldset(form.entity, form.fields), err,
    h("div", { class: "actions" }, h("button", { class: "primary", type: "submit" }, "Send")));
  el.addEventListener("submit", async ev => {
    ev.preventDefault(); err.textContent = "";
    try {
      const r = await api(`/${form.entity}`, { method: "POST", json: await readInputs(form.entity, el) });
      const named = labelOf(form.entity, r);
      toast(named && named !== r.id?.slice(0, 8) ? `${named} created` : `${human(form.entity)} saved`); el.reset();
    } catch (e) { err.textContent = e.message; }
  });
  return [el];
}

// Moves to offer on a row: those the screen lists, that the server says this person may make now.
function movesFrom(row, allowed) {
  const now = row.allowed_moves || allowed;
  return SPEC.moves.filter(m => allowed.includes(m.name) && now.includes(m.name) && m.from === row.status);
}
const moveName = m => m.label || human(m.name);
// Why a move this person could make is not open yet, e.g. "waiting for approval AP-3".
function blockedNotes(row, allowed) {
  return Object.entries(row.blocked_moves || {}).filter(([n]) => allowed.includes(n))
    .map(([n, why]) => h("span", { class: "quiet" }, `${moveName(SPEC.moves.find(m => m.name === n) || { name: n })}: ${why}`));
}

async function moveButton(entity, row, m, after) {
  const fieldNeeds = m.needs.filter(n => fieldsOf(entity)[n]);
  const box = h("div");
  const btn = h("button", { type: "button", onclick: async () => {
    if (!fieldNeeds.length) return doMove({});
    if (box.firstChild) { box.replaceChildren(); return; }
    const err = h("p", { class: "error", role: "alert" });
    const f = h("form", { class: "inline" }, await fieldset(entity, fieldNeeds, row, fieldNeeds), err,
      h("div", { class: "actions" }, h("button", { class: "primary", type: "submit" }, moveName(m))));
    f.addEventListener("submit", async ev => { ev.preventDefault(); err.textContent = ""; try { await doMove(await readInputs(entity, f), err); } catch (e) { err.textContent = e.message; } });
    box.replaceChildren(f);
  } }, moveName(m));
  async function doMove(values, err) {
    try {
      await api(`/${entity}/${row.id}/moves/${m.name}`, { method: "POST", json: { version: row.version, ...values } });
      toast(`${labelOf(entity, row)}: ${moveName(m)} done`); after();
    } catch (e) {
      const msg = e.missing.length ? `${e.message}` : e.message;
      if (err) err.textContent = msg; else toast(msg);
    }
  }
  return [btn, box];
}

async function table(def, { onRow } = {}) {
  const { entity, columns, filter = {}, actions = [] } = def;
  for (const c of columns) { const f = fieldsOf(entity)[c]; if (f?.type === "ref" && f.to !== "user") await labels(f.to); }
  const q = new URLSearchParams(filter);
  const { items } = await api(`/${entity}?${q}&limit=100`);
  if (!items.length) return [h("p", { class: "quiet" }, "Nothing here.")];
  await people(entity, items);
  const wrap = h("div");
  const rows = [];
  for (const row of items) {
    const cells = columns.map((c, i) => h("td", { class: i > 2 ? "hide-sm" : "" }, show(entity, c, row[c], row)));
    const acts = [];
    for (const m of movesFrom(row, actions)) acts.push(...await moveButton(entity, row, m, () => render()));
    acts.push(...blockedNotes(row, actions));
    if (onRow) acts.push(h("button", { type: "button", onclick: () => onRow(row) }, "Open"));
    rows.push(h("tr", {}, cells, h("td", {}, h("div", { class: "actions" }, acts))));
  }
  wrap.append(h("table", {}, h("thead", {}, h("tr", {}, columns.map((c, i) => h("th", { class: i > 2 ? "hide-sm" : "" }, human(c))), h("th", {}, ""))), h("tbody", {}, rows)));
  return [wrap];
}

async function screenList(form) {
  const out = await table(form, form.children ? { onRow: row => { location.hash = `#/${SPEC.current}/${row.id}`; } } : {});
  return [...out, h("p", {}, h("a", { href: `#/${VIEWS}/screen/${SPEC.current}` }, "Filter or chart this list"))];
}

async function screenDetail(form, id) {
  const entity = form.entity;
  const row = await api(`/${entity}/${id}`);
  await people(entity, [row]);
  for (const c of form.columns || []) { const f = fieldsOf(entity)[c]; if (f?.type === "ref" && f.to !== "user") await labels(f.to); }
  // The screen's other columns, and any long text, so a decision can be made from this page alone.
  const clock = SPEC.entities[entity].clock;
  const shown = ["number", SPEC.entities[entity].name, "status", clock, "description"];
  const facts = [...(form.columns || []), ...Object.keys(fieldsOf(entity)).filter(n => fieldsOf(entity)[n].type === "long_text")]
    .filter((c, i, all) => !shown.includes(c) && all.indexOf(c) === i && row[c] != null && row[c] !== "")
    .map(c => h("p", {}, h("b", {}, `${human(c)}: `), show(entity, c, row[c], row)));
  const head = h("div", { class: "card" },
    h("h2", {}, headingOf(entity, row)),
    h("p", {}, show(entity, "status", row.status), " ", clock && row[clock] ? [`${human(clock)} `, show(entity, clock, row[clock])] : ""),
    row.description ? h("p", {}, row.description) : null,
    facts,
    h("div", { class: "actions" }, (await Promise.all(movesFrom(row, row.allowed_moves || []).map(m => moveButton(entity, row, m, () => render())))).flat(),
      blockedNotes(row, Object.keys(row.blocked_moves || {}))));
  const back = form.own ? h("button", { type: "button", onclick: () => history.back() }, "← Back") : h("a", { href: `#/${SPEC.current}` }, "← Back");
  const parts = [h("p", {}, back), head];
  const grid = h("div", { class: "detail" });
  for (const child of form.children || []) {
    const ref = Object.entries(fieldsOf(child)).find(([, f]) => f.type === "ref" && f.to === entity)[0];
    const shown = Object.keys(fieldsOf(child)).filter(n => n !== ref && (!fieldsOf(child)[n].computed || fieldsOf(child)[n].formula));
    const listed = await table({ entity: child, columns: shown, filter: { [ref]: id } });
    const err = h("p", { class: "error", role: "alert" });
    const mayAdd = SPEC.entities[child].can_create && !form.own, defaults = {};
    // Fields pointing at a person record (one sign-in, one record) start as the caller's own.
    if (mayAdd) for (const [n, f] of Object.entries(fieldsOf(child))) {
      const person = f.type === "ref" && SPEC.entities[f.to]?.person;
      if (!person) continue;
      const mine = await api(`/${f.to}?${person}=${encodeURIComponent(SPEC.user_id)}`).catch(() => ({ items: [] }));
      if (mine.items[0]) defaults[n] = mine.items[0].id;
    }
    const add = mayAdd && h("form", { class: "inline" }, await fieldset(child, shown.filter(n => !fieldsOf(child)[n].computed), defaults), err,
      h("div", { class: "actions" }, h("button", { class: "primary", type: "submit" }, `Add ${human(child).toLowerCase()}`)));
    if (add) add.addEventListener("submit", async ev => {
      ev.preventDefault(); err.textContent = "";
      try { await api(`/${child}`, { method: "POST", json: { ...await readInputs(child, add), [ref]: id } }); render(); }
      catch (e) { err.textContent = e.message; }
    });
    grid.append(h("section", { class: "card" }, h("h2", {}, human(child)), listed, add));
  }
  parts.push(grid);
  return parts;
}

async function screenSignoff(form) {
  const texts = form.texts || {};
  const m = SPEC.moves.find(x => x.name === form.move);
  const { items: all } = await api(`/${form.entity}?status=${encodeURIComponent(m.from)}&limit=100`);
  const items = all.filter(r => (r.allowed_moves || []).includes(m.name));
  const waiting = all.filter(r => r.blocked_moves?.[m.name])
    .map(r => h("li", {}, `${headingOf(form.entity, r)}: ${r.blocked_moves[m.name]}`));
  const note = waiting.length ? h("div", { class: "card" }, h("p", {}, "Not ready yet:"), h("ul", {}, waiting)) : null;
  if (!items.length) return [h("p", { class: "quiet" }, texts.none || `Nothing is ready to ${moveName(m).toLowerCase()}.`), note];
  const sel = h("select", { name: "record", required: true }, items.map(r => h("option", { value: r.id }, headingOf(form.entity, r))));
  const canvas = h("canvas", { class: "sign", "aria-label": "Signature pad" });
  const err = h("p", { class: "error", role: "alert" });
  let drawn = false;
  setTimeout(() => {
    canvas.width = canvas.clientWidth * devicePixelRatio; canvas.height = canvas.clientHeight * devicePixelRatio;
    const g = canvas.getContext("2d"); g.lineWidth = 2 * devicePixelRatio; g.lineCap = "round";
    let down = false;
    const at = e => { const r = canvas.getBoundingClientRect(); return [(e.clientX - r.left) * devicePixelRatio, (e.clientY - r.top) * devicePixelRatio]; };
    canvas.onpointerdown = e => { down = true; err.textContent = ""; g.beginPath(); g.moveTo(...at(e)); canvas.setPointerCapture(e.pointerId); };
    canvas.onpointermove = e => { if (down) { g.lineTo(...at(e)); g.stroke(); drawn = true; } };
    canvas.onpointerup = () => { down = false; };
  });
  const clear = h("button", { type: "button", onclick: () => { canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height); drawn = false; } }, "Clear");
  const submit = h("button", { class: "primary", type: "button", onclick: async () => {
    err.textContent = "";
    if (!drawn) { err.textContent = "The box is still empty: sign it first."; return; }
    submit.disabled = true;
    try {
      const blob = await new Promise(r => canvas.toBlob(r, "image/png"));
      let signed = await upload(blob, "signature.png");
      const record = items.find(r => r.id === sel.value);
      // The signature goes on the record itself, or in a record of its own that points back at it.
      const { field, set, at: signedAt } = form.signature, holder = fieldsOf(form.entity)[field];
      if (holder.type === "ref") {
        const has = Object.entries(fieldsOf(holder.to));
        const back = has.find(([, f]) => f.type === "ref" && f.to === form.entity)[0], fileField = has.find(([, f]) => f.type === "file")[0];
        signed = (await api(`/${holder.to}`, { method: "POST", json: { ...set, [back]: record.id, [fileField]: signed,
          ...(signedAt ? { [signedAt]: new Date().toISOString() } : {}) } })).id;
      }
      const fresh = await api(`/${form.entity}/${record.id}`);
      await api(`/${form.entity}/${record.id}/moves/${m.name}`, { method: "POST", json: { version: fresh.version, [field]: signed } });
      toast(`${labelOf(form.entity, record)} ${human(m.to).toLowerCase()}`); render();
    } catch (e) {
      err.textContent = e.missing.length ? `Not yet: ${e.missing.map(human).join(", ")} missing.` : e.message;
      submit.disabled = false;
    }
  } }, `Sign and ${moveName(m).toLowerCase()}`);
  return [h("div", { class: "card fields" }, h("label", {}, texts.record || human(form.entity), sel), h("p", { class: "quiet" }, texts.ask || "Sign below."), canvas, err,
    h("div", { class: "actions" }, clear, submit)), note];
}

async function screenReport(form) {
  const out = [];
  for (const name of form.reports || []) {
    const { items, columns, chart } = await api(`/reports/${name}`);
    out.push(h("h2", {}, human(name)));
    if (!items.length) { out.push(h("p", { class: "quiet" }, "Nothing here.")); continue; }
    // Each column has a type, or names the field (entity.field) it is shown like.
    const cols = Object.keys(columns), num = c => ["money", "number"].includes(columns[c]);
    const cell = (c, v) => columns[c].includes(".") ? show(...columns[c].split("."), v) : showAs({ type: columns[c] }, v);
    if (chart) out.push(reportChart(name, chart, columns, items, (c, v) => { const x = cell(c, v); return x instanceof Node ? x.textContent : x; }));
    out.push(h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, cols.map(c => h("th", { class: num(c) ? "num" : "" }, human(c))))),
      h("tbody", {}, items.map(r => h("tr", {}, cols.map(c => h("td", { class: num(c) ? "num" : "" }, cell(c, r[c])))))))));
  }
  if (form.list) { out.push(h("h2", {}, form.list.title || human(form.list.entity))); out.push(...await table(form.list)); }
  return out;
}

// ---------- notifications ----------
const NOTES = "_notifications";
const $bell = document.getElementById("bell");
function setBell(unread) {
  $bell.textContent = unread ? `Notifications (${unread > 99 ? "99+" : unread})` : "Notifications";
  $bell.className = unread ? "bell new" : "bell";
  $bell.hidden = false;
}
async function readNotes(which) { setBell((await api("/notifications/read", { method: "POST", json: which })).unread); }

// The count again every minute. Not in a hidden or idle tab: asking renews the sign-in, which must
// still run out when nobody is there. An ended sign-in is left for the person's next click.
let lastActive = Date.now();
for (const e of ["pointerdown", "keydown"]) window.addEventListener(e, () => { lastActive = Date.now(); });
async function checkBell() {
  if (document.hidden || Date.now() - lastActive > 5 * 60000) return;
  try { if (await accessToken()) setBell((await api("/notifications?limit=1")).unread); } catch { /* next time */ }
}

async function screenNotes() {
  const list = h("ul", { class: "notes" });
  const older = h("button", { type: "button", onclick: () => more().catch(e => toast(e.message)) }, "Show older");
  let newest = 0, last = null;
  function line(n) {
    const li = h("li", { class: n.read_at ? "" : "unread" },
      h("div", {}, n.read_at ? n.message : h("strong", {}, n.message),
        h("time", { datetime: n.at }, `${showAs({ type: "datetime" }, n.at)}${n.read_at ? "" : " · unread"}`)));
    const read = async () => { if (!n.read_at) await readNotes({ ids: [n.id] }); };
    li.append(h("div", { class: "actions" },
      n.entity_id && (n.screen || SPEC.entities[n.entity]?.can_read) ? h("button", { type: "button", onclick: async () => {
        try { await read(); location.hash = recordLink(n.entity, n.entity_id, n.screen); } catch (e) { toast(e.message); }
      } }, "Open") : null,
      n.read_at ? null : h("button", { type: "button", onclick: async () => {
        try { await read(); li.replaceWith(line({ ...n, read_at: true })); } catch (e) { toast(e.message); }
      } }, "Mark as read")));
    return li;
  }
  async function more() {
    const page = await api(`/notifications?unread=false&limit=50${last ? `&before=${last}` : ""}`);
    setBell(page.unread);
    if (!newest && page.items.length) newest = page.items[0].id;
    list.append(...page.items.map(line));
    if (page.items.length) last = page.items.at(-1).id;
    older.hidden = !page.more;
    return page;
  }
  const first = await more();
  if (!first.items.length) return [h("p", { class: "quiet" }, "Nothing here yet.")];
  const all = first.unread ? h("div", { class: "actions bar-above" }, h("button", { type: "button", onclick: async () => {
    try { await readNotes({ up_to: newest }); render(); } catch (e) { toast(e.message); }
  } }, "Mark all as read")) : null;
  return [all, list, older];
}

// ---------- search, and any record ----------
const FIND = "_search", RECORD = "_record";
const $find = document.getElementById("find"), $q = document.getElementById("q");
$find.addEventListener("submit", ev => {
  ev.preventDefault();
  const to = `#/${FIND}/${encodeURIComponent($q.value.trim())}`;
  if (location.hash === to) render(); else location.hash = to;
});
// Where a record opens: on a list screen of this person's, else on a page of its own.
const recordLink = (entity, id, screen) => screen ? `#/${screen}/${id}` : `#/${RECORD}/${entity}/${id}`;

async function screenFind(q) {
  $q.value = q;
  const { groups, people_searched } = await api(`/_search?q=${encodeURIComponent(q)}`);
  const out = [h("p", { class: "quiet" }, groups.length ? `Records matching “${q}”.` : `Nothing you can see matches “${q}”.`)];
  if (!people_searched) out.push(h("p", { class: "error" }, "People's names could not be searched just now."));
  for (const g of groups) {
    out.push(h("h2", {}, human(g.entity)), h("ul", { class: "notes hits" }, g.items.map(i => h("li", {}, h("div", {},
      h("a", { href: recordLink(i.opens.entity, i.opens.id, i.opens.screen) }, i.label), i.status ? h("span", { class: "status" }, human(i.status)) : null,
      i.parent ? h("div", {}, `On ${i.parent}`) : null,
      i.why.map(w => h("div", { class: "quiet" }, `${human(w.field)}: ${w.text}`)))))));
    if (g.more) out.push(h("p", { class: "quiet" }, `The first ${g.items.length} are shown. Add a word to narrow it down.`));
  }
  return out;
}

// A record on a page of its own, for someone with no list screen for it: all it holds, and what is under it.
async function screenRecord(entity, id) {
  if (!SPEC.entities[entity]?.can_read) throw new Error("There is no such record, or you may not see it.");
  const under = Object.keys(SPEC.entities).filter(e => SPEC.entities[e].can_read && !SPEC.workflows[e]
    && Object.values(fieldsOf(e)).find(f => f.type === "ref" && f.to === entity)?.required);
  return screenDetail({ entity, columns: Object.keys(fieldsOf(entity)), children: SPEC.workflows[entity] ? under : [], own: true }, id);
}

// ---------- admin: people, settings and the audit log ----------
const ADMIN_PAGES = { _people: ["People", screenPeople], _settings: ["Settings", screenSettings], _audit: ["Audit log", screenAudit] };
const labelled = (text, el) => h("label", {}, text, el);
// Runs a form's work: its button is off meanwhile, and a refusal shows under the fields.
function onSubmit(form, err, work) {
  form.addEventListener("submit", async ev => {
    ev.preventDefault(); err.textContent = "";
    const btn = form.querySelector("button[type=submit]"); btn.disabled = true;
    try { await work(); } catch (e) { err.textContent = e.message; } finally { btn.disabled = false; }
  });
  return form;
}
const errorLine = () => h("p", { class: "error", role: "alert" });

// A button that asks once more before it acts: the first click only changes its wording, for a few seconds.
function twice(label, sure, work) {
  let armed = null;
  const rest = () => { clearTimeout(armed); armed = null; b.textContent = label; b.className = ""; };
  const b = h("button", { type: "button", onclick: async () => {
    if (!armed) { b.textContent = sure; b.className = "sure"; armed = setTimeout(rest, 5000); return; }
    rest(); b.disabled = true;
    try { await work(); } catch (e) { toast(e.message); } finally { b.disabled = false; }
  } }, label);
  return b;
}

async function screenPeople() {
  const { items, roles } = await api("/_admin/people");
  const note = h("div"), body = h("tbody"), filter = h("input", { type: "search", "aria-label": "Filter people", placeholder: "Filter by name, email or role" });
  // Shown here only; it is not kept anywhere, so leaving the page loses it.
  const showPassword = (p, pw) => { note.replaceChildren(h("div", { class: "card", role: "status" },
    h("p", {}, "Temporary password for ", h("b", {}, p.username), ": ", h("code", { class: "secret" }, pw)),
    h("p", { class: "quiet" }, "It is shown only now. Pass it on safely; they choose their own when they first sign in."))); note.scrollIntoView({ block: "center" }); };
  const roleBoxes = held => h("fieldset", {}, h("legend", {}, "Roles"), roles.map(r => h("label", { class: "check" },
    h("input", { type: "checkbox", name: "role", value: r.name, checked: held.includes(r.name) }), human(r.name))));
  const text = (name, value, type = "text", more = {}) => h("input", { name, type, value, required: true, maxlength: 255, autocomplete: "off", ...more });
  const read = f => ({ ...Object.fromEntries([...f.querySelectorAll("input:not([type=checkbox])")].map(i => [i.name, i.value.trim()])),
    roles: [...f.querySelectorAll("[name=role]:checked")].map(i => i.value) });

  function line(p) {
    const cell = h("td", {}), you = p.id === SPEC.user_id;
    const tr = h("tr", {}, h("td", {}, p.name, you ? " (you)" : "", h("div", { class: "quiet" }, p.username)), h("td", {}, p.email),
      h("td", {}, p.roles.map(human).join(", ") || h("span", { class: "quiet" }, "None")),
      h("td", {}, p.enabled ? "Can sign in" : h("span", { class: "late" }, "Blocked")), cell);
    const change = async json => { const n = await api(`/_admin/people/${p.id}`, { method: "PATCH", json }); Object.assign(p, n); tr.replaceWith(line(p)); toast(`${n.name} saved`); };
    const box = h("div");
    cell.append(h("div", { class: "actions" },
      h("button", { type: "button", onclick: () => {
        if (box.firstChild) return box.replaceChildren();
        const err = errorLine();
        const f = h("form", { class: "inline" }, labelled("First name", text("first_name", p.first_name)), labelled("Last name", text("last_name", p.last_name)),
          labelled("Email", text("email", p.email, "email")), roleBoxes(p.roles), err, h("div", { class: "actions" }, h("button", { class: "primary", type: "submit" }, "Save")));
        box.replaceChildren(onSubmit(f, err, () => change(read(f))));
      } }, "Edit"),
      // Not for yourself: a new password ends your own session, and blocking yourself your access.
      you ? null : twice("New password", "Replace their password?", async () => showPassword(p, (await api(`/_admin/people/${p.id}/password`, { method: "POST" })).temporary_password)),
      you ? null : twice(p.enabled ? "Block" : "Unblock", p.enabled ? "Block their sign-in?" : "Let them sign in?", () => change({ enabled: !p.enabled }))), box);
    return tr;
  }
  const draw = () => { const q = filter.value.trim().toLowerCase();
    body.replaceChildren(...items.filter(p => [p.name, p.username, p.email, ...p.roles.map(human)].join(" ").toLowerCase().includes(q)).map(line)); };
  filter.addEventListener("input", draw); draw();

  const err = errorLine();
  const add = h("form", { class: "fields" }, labelled("Username", text("username", "", "text", { minlength: 3, maxlength: 100 })), labelled("First name", text("first_name", "")),
    labelled("Last name", text("last_name", "")), labelled("Email", text("email", "", "email")), roleBoxes([]), err,
    h("div", { class: "actions" }, h("button", { class: "primary", type: "submit" }, "Add")));
  onSubmit(add, err, async () => {
    const { temporary_password, ...p } = await api("/_admin/people", { method: "POST", json: read(add) });
    items.push(p); items.sort((a, b) => a.name.localeCompare(b.name)); add.reset(); draw(); showPassword(p, temporary_password);
  });
  const may = r => r.about || Object.entries(r.may).filter(([, v]) => v.length).map(([k, v]) => `${k}: ${v.map(x => human(x).toLowerCase()).join(", ")}`).join("; ") || "nothing yet";
  return [note, h("details", { class: "card" }, h("summary", {}, "Add a person"), add),
    h("details", { class: "card" }, h("summary", {}, "What each role may do"), h("ul", {}, roles.map(r => h("li", {}, h("b", {}, human(r.name)), ` · ${may(r)}`)))),
    h("p", {}, filter), h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Name", "Email", "Roles", "Sign-in", ""].map(t => h("th", {}, t)))), body)),
    h("p", { class: "quiet" }, "Someone blocked, or who loses a role, can keep a page that is already open for up to five minutes.")];
}

async function screenSettings() {
  const { calendar, settings } = await api("/_admin/settings");
  // Sends only what was changed, so nothing else is written.
  function form(title, about, fields, toBody) {
    const err = errorLine(), inputs = fields.map(([name, label, value, hint, optional]) => [name, h("input", { name, value, required: !optional, placeholder: hint, "data-was": value }), label]);
    const f = h("form", { class: "fields card" }, h("h2", {}, title), about ? h("p", { class: "quiet" }, about) : null, inputs.map(([, el, label]) => labelled(label, el)), err,
      h("div", { class: "actions" }, h("button", { class: "primary", type: "submit" }, "Save")));
    return onSubmit(f, err, async () => {
      const changed = inputs.filter(([, el]) => el.value.trim() !== el.dataset.was).map(([n, el]) => [n, el.value.trim()]);
      if (!changed.length) { err.textContent = "Nothing has changed."; return; }
      await api("/_admin/settings", { method: "PATCH", json: toBody(Object.fromEntries(changed)) });
      toast("Settings saved"); render();
    });
  }
  const hint = s => s.type === "money" ? "1000.00" : "90m, 4h or 1d";
  // Named by what it is for, which the template says; its own name is for scripts.
  const about = s => s.about ? human(s.about) : human(s.name);
  const fields = settings.flatMap(s => s.choices
    ? s.choices.map(c => [`${s.name}.${c}`, `${about(s)}: ${human(c).toLowerCase()}`, s.value[c], s.partial ? "Default" : hint(s), s.partial])
    : [[s.name, about(s), s.value, hint(s), false]]);
  return [h("p", { class: "quiet" }, "Changes apply from now on. Times already worked out for existing records stay as they are."),
    form("Working calendar", null, [["tz", "Time zone", calendar.tz, "Europe/London"], ["days", "Working days", calendar.days, "mon-fri"], ["hours", "Working hours", calendar.hours, "09:00-17:00"]], b => b),
    settings.length ? form("Application settings", "Times are working time: 90m, 4h, or 1d for one working day.", fields, sets => ({ sets })) : null];
}

async function screenAudit() {
  const action = h("select", { name: "action" }, h("option", { value: "" }, "Everything")), since = h("input", { type: "date", name: "since" }), until = h("input", { type: "date", name: "until" });
  const list = h("ul", { class: "notes" }), err = errorLine();
  const older = h("button", { type: "button", onclick: () => more().catch(e => toast(e.message)) }, "Show older");
  const plain = v => v == null ? "" : Array.isArray(v) ? v.map(plain).join(", ") || "none" : typeof v === "object"
    ? Object.entries(v).map(([k, x]) => `${human(k).toLowerCase()} ${plain(x)}`).join(", ") : v === true ? "yes" : v === false ? "no" : String(v);
  function line(r) {
    const keys = [...new Set([...Object.keys(r.before || {}), ...Object.keys(r.after || {})])].filter(k => plain(r.before?.[k]) !== plain(r.after?.[k]));
    const kind = r.entity ? human(r.entity.replace(/^_/, "")) : "";
    const on = !r.entity ? null : r.subject || (SPEC.entities[r.entity]?.can_read && r.entity_id
      ? h("a", { href: recordLink(r.entity, r.entity_id) }, kind) : `${kind}${r.entity_id ? ` ${r.entity_id.slice(0, 8)}` : ""}`);
    const what = r.hidden ? h("p", { class: "quiet" }, `Fields: ${r.fields.map(human).join(", ") || "none"}. Your roles do not let you see what was in this record.`)
      : keys.length ? h("ul", {}, keys.map(k => h("li", {}, h("b", {}, `${human(k)}: `), plain(r.before?.[k]), r.before && k in r.before ? " → " : "", plain(r.after?.[k])))) : null;
    return h("li", {}, h("div", {}, h("b", {}, human(r.action.replace(/\./g, " "))), on ? [" · ", on].map(x => x instanceof Node ? x : document.createTextNode(x)) : null,
      h("time", { datetime: r.at }, `${showAs({ type: "datetime" }, r.at)} · ${r.actor === "system" ? "the system" : r.actor}`),
      what ? h("details", {}, h("summary", {}, "Details"), what) : null));
  }
  let last = null, asked = 0;
  async function more() {
    const mine = asked, q = new URLSearchParams();
    for (const el of [action, since, until]) if (el.value) q.set(el.name, el.value);
    if (last) q.set("before", last);
    const page = await api(`/_admin/audit?${q}`);
    if (mine !== asked) return;                       // the filter changed while this was on its way
    if (action.options.length === 1) action.append(...page.actions.map(a => h("option", { value: a }, human(a.replace(/\./g, " ")))));
    if (!last && !page.items.length) list.append(h("li", {}, "Nothing here."));
    list.append(...page.items.map(line));
    if (page.items.length) last = page.items.at(-1).id;
    older.hidden = !page.more;
  }
  for (const el of [action, since, until]) el.addEventListener("change", async () => {
    asked++; last = null; err.textContent = ""; list.replaceChildren();
    try { await more(); } catch (e) { err.textContent = e.message; }
  });
  await more();
  return [h("div", { class: "filters" }, labelled("What happened", action), labelled("From", since), labelled("To", until)), err, list, older];
}

// ---------- charts: one measure, one colour, so no legend; the numbers are also in a table ----------
const svg = (tag, attrs = {}, ...kids) => {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) el.setAttribute(k, v);
  el.append(...kids.flat().filter(k => k != null));
  return el;
};
const amount = (type, v, short) => {
  const n = type === "money" ? v / 100 : v;
  if (short && Math.abs(n) >= 10000) return n.toLocaleString([], { notation: "compact", maximumFractionDigits: 1 });
  return n.toLocaleString([], type === "money" && !short ? { minimumFractionDigits: 2, maximumFractionDigits: 2 } : { maximumFractionDigits: 2 });
};
const measure = document.createElement("canvas").getContext("2d");
const textWidth = t => { measure.font = "13px system-ui, sans-serif"; return measure.measureText(t).width; };
function fitted(text, width) {
  if (textWidth(text) <= width) return text;
  let t = text;
  while (t.length > 1 && textWidth(`${t}…`) > width) t = t.slice(0, -1);
  return `${t.trim()}…`;
}
// A bar from the baseline to its value, rounded at the value's end only. `up` is a column.
function barPath(up, base, end, at, thick) {
  const r = Math.min(4, Math.abs(end - base), thick / 2), d = Math.sign(end - base) || 1;
  return up ? `M${at},${base}V${end - d * r}Q${at},${end} ${at + r},${end}H${at + thick - r}Q${at + thick},${end} ${at + thick},${end - d * r}V${base}Z`
    : `M${base},${at}H${end - d * r}Q${end},${at} ${end},${at + r}V${at + thick - r}Q${end},${at + thick} ${end - d * r},${at + thick}H${base}Z`;
}
// Round steps from min to max, at most five, always with zero.
function ticksFor(min, max, whole) {
  const span = max - min || 1, raw = span / 4, p = 10 ** Math.floor(Math.log10(raw));
  let step = [1, 2, 5, 10].map(m => m * p).find(s => s >= raw);
  if (whole) step = Math.max(1, Math.ceil(step));
  const out = [];
  for (let i = Math.floor(min / step); i * step < max + step; i++) out.push(i * step);
  return out;
}
// points: [{label, short?, value}]. over: the points run through time, drawn as a line or columns.
function drawChart({ title, kind, over, type, points }) {
  const box = h("div", { class: "chart" }), tip = h("div", { class: "tip", hidden: true });
  const say = p => `${p.label}: ${amount(type, p.value)}`;
  const showTip = (p, x, y) => {
    tip.replaceChildren(h("strong", {}, amount(type, p.value)), h("span", {}, p.label)); tip.hidden = false;
    tip.style.left = `${Math.max(0, Math.min(x - tip.offsetWidth / 2, box.clientWidth - tip.offsetWidth))}px`;
    tip.style.top = `${Math.max(0, y - tip.offsetHeight - 10)}px`;
  };
  const hideTip = () => { tip.hidden = true; };

  function bars(W) {
    const row = 30, thick = 18, low = Math.min(0, ...points.map(p => p.value)), high = Math.max(0, ...points.map(p => p.value));
    const names = Math.min(Math.max(...points.map(p => textWidth(p.label))) + 4, W * 0.4), room = Math.max(...points.map(p => textWidth(amount(type, p.value)))) + 10;
    const left = names + 8 + (low < 0 ? room : 0), x = v => left + (v - low) / (high - low || 1) * Math.max(W - left - room, 20);
    return svg("svg", { width: W, height: points.length * row + 4, role: "group", "aria-label": title }, points.map((p, i) => {
      const y = i * row + (row - thick) / 2, end = x(p.value), g = svg("g", { class: "mark", tabindex: 0, role: "img", "aria-label": say(p) },
        svg("rect", { x: 0, y: i * row, width: W, height: row, fill: "transparent" }),
        svg("text", { x: names, y: y + thick / 2, "text-anchor": "end", "dominant-baseline": "central" }, fitted(p.label, names)),
        p.value ? svg("path", { d: barPath(false, x(0), end, y, thick) }) : null,
        svg("text", { class: "value", x: end + (p.value < 0 ? -6 : 6), y: y + thick / 2, "text-anchor": p.value < 0 ? "end" : "start", "dominant-baseline": "central" }, amount(type, p.value)));
      for (const e of ["pointerenter", "focus"]) g.addEventListener(e, () => showTip(p, (x(0) + end) / 2, i * row + 4));
      for (const e of ["pointerleave", "blur"]) g.addEventListener(e, hideTip);
      return g;
    }), svg("line", { class: "axis", x1: x(0), x2: x(0), y1: 0, y2: points.length * row }));
  }

  function time(W) {
    const H = 240, top = 22, bottom = 26, values = points.map(p => p.value);
    const ticks = ticksFor(Math.min(0, ...values) / (type === "money" ? 100 : 1), Math.max(0, ...values) / (type === "money" ? 100 : 1), values.every(Number.isInteger) && type !== "money")
      .map(t => type === "money" ? t * 100 : t);
    const lo = ticks[0], hi = ticks.at(-1), left = Math.max(...ticks.map(t => textWidth(amount(type, t, true)))) + 10;
    const last = points.at(-1), right = kind === "line" ? textWidth(amount(type, last.value)) + 14 : 8;
    const band = (W - left - right) / points.length, x = i => left + band * (i + 0.5), y = v => top + (hi - v) / (hi - lo) * (H - top - bottom);
    const every = Math.ceil((Math.max(...points.map(p => textWidth(p.short))) + 16) / band);
    const hair = svg("line", { class: "hair", y1: top, y2: H - bottom, visibility: "hidden" }), dot = svg("circle", { class: "dot", r: 4.5, visibility: "hidden" });
    const thick = Math.max(1, Math.min(24, band - 2));
    const cols = kind === "bar" ? points.map((p, i) => p.value ? svg("path", { d: barPath(true, y(0), y(p.value), x(i) - thick / 2, thick) }) : null) : [];
    const el = svg("svg", { class: "time", width: W, height: H, tabindex: 0, role: "img", "aria-label": `${title}. ${points.length} points, from ${say(points[0])} to ${say(last)}. Arrow keys read each one.` },
      ticks.map(t => [svg("line", { class: t === 0 ? "axis" : "grid", x1: left, x2: W - right, y1: y(t), y2: y(t) }),
        svg("text", { x: left - 8, y: y(t), "text-anchor": "end", "dominant-baseline": "central" }, amount(type, t, true))]).flat(),
      points.map((p, i) => i % every ? null : svg("text", { x: Math.max(x(i), textWidth(p.short) / 2), y: H - 8, "text-anchor": "middle" }, p.short)), hair, cols,
      kind === "line" ? [svg("polyline", { class: "line", points: points.map((p, i) => `${x(i)},${y(p.value)}`).join(" ") }),
        svg("circle", { class: "dot", r: 4.5, cx: x(points.length - 1), cy: y(last.value) }),
        svg("text", { class: "value", x: x(points.length - 1) + 9, y: y(last.value), "dominant-baseline": "central" }, amount(type, last.value))] : [], dot);
    let at = points.length - 1;
    const go = i => {
      at = Math.max(0, Math.min(points.length - 1, i));
      for (const [k, v] of [["x1", x(at)], ["x2", x(at)], ["visibility", kind === "line" ? "visible" : "hidden"]]) hair.setAttribute(k, v);
      for (const [k, v] of [["cx", x(at)], ["cy", y(points[at].value)], ["visibility", kind === "line" ? "visible" : "hidden"]]) dot.setAttribute(k, v);
      cols.forEach((c, j) => c?.classList.toggle("on", j === at));
      showTip(points[at], x(at), y(points[at].value));
    };
    const leave = () => { hideTip(); hair.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); cols.forEach(c => c?.classList.remove("on")); };
    el.addEventListener("pointermove", e => go(Math.floor((e.clientX - el.getBoundingClientRect().left - left) / band)));
    el.addEventListener("pointerleave", leave); el.addEventListener("blur", leave); el.addEventListener("focus", () => go(at));
    el.addEventListener("keydown", e => { const d = { ArrowLeft: -1, ArrowRight: 1 }[e.key]; if (d) { e.preventDefault(); go(at + d); } });
    return el;
  }

  let width = 0;
  new ResizeObserver(() => {
    const w = Math.floor(box.clientWidth);
    if (!w || w === width) return;
    width = w; hideTip(); box.replaceChildren(over ? time(w) : bars(w), tip);
  }).observe(box);
  return h("figure", { class: "card" }, h("figcaption", {}, title), box,
    h("details", {}, h("summary", {}, "Show the numbers"), h("table", {}, h("tbody", {}, points.map(p => h("tr", {}, h("td", {}, p.label), h("td", { class: "num" }, amount(type, p.value))))))));
}
// A day, or the week or month that starts on it.
function dayLabels(key, each) {
  const d = new Date(`${key}T00:00`), day = { day: "numeric", month: "short" };
  if (each === "month") return { label: d.toLocaleDateString([], { month: "long", year: "numeric" }), short: d.toLocaleDateString([], { month: "short", year: "2-digit" }) };
  const full = d.toLocaleDateString([], { ...day, year: "numeric" });
  return { label: each === "week" ? `Week from ${full}` : full, short: d.toLocaleDateString([], day) };
}
// A report's chart, drawn from its own rows; `text` gives a cell as the table shows it.
function reportChart(name, { kind, by, value }, columns, items, text) {
  const over = kind === "line", rows = items.filter(r => r[by] != null).sort((a, b) => over ? String(a[by]).localeCompare(String(b[by])) : 0);
  const shown = over ? rows : rows.slice(0, 20), type = columns[value].includes(".") ? fieldsOf(columns[value].split(".")[0])[columns[value].split(".")[1]]?.type : columns[value];
  if (!shown.length) return null;
  const chart = drawChart({ title: `${human(value)} by ${human(by).toLowerCase()}${shown.length < rows.length ? `, first ${shown.length} of ${rows.length}` : ""}`, kind, over, type,
    points: shown.map(r => ({ label: text(by, r[by]), short: text(by, r[by]), value: r[value] ?? 0 })) });
  return chart;
}

// ---------- views: a list set up by the person, saved or not ----------
const VIEWS = "_views";
const viewsOpen = () => Object.keys(SPEC.entities).filter(e => SPEC.entities[e].can_read);
// The fields a view may use, with status and when a record was made and last changed.
const viewFields = e => ({ ...(SPEC.workflows[e] ? { status: { type: "choice", of: SPEC.workflows[e] } } : {}), ...fieldsOf(e), created_at: { type: "datetime" }, updated_at: { type: "datetime" } });
const options = (items, chosen) => items.map(([v, t]) => h("option", { value: v, selected: v === (chosen ?? "") }, t));

// What a list screen shows, as a definition to start from.
function fromScreen({ entity, columns, filter = {} }) {
  const fields = viewFields(entity), filters = Object.entries(filter).map(([field, v]) => {
    const f = fields[field] || {};
    if (field === "status") return { field, in: String(v).split(",") };
    if (f.type === "bool") return { field, is: String(v) === "true" };
    if (["number", "money"].includes(f.type)) return { field, min: Number(v), max: Number(v) };
    if (["text", "long_text", "auto"].includes(f.type)) return { field, contains: String(v) };
    return f.type === "date" ? { field, from: v, to: v } : { field, in: [String(v)] };
  });
  return { entity, columns: columns.filter(c => fields[c]), filters };
}

// The inputs for one condition: what they show now, and how to read them back.
async function condition(f, c = {}) {
  const num = (v, name) => h("input", { type: "number", step: "any", "aria-label": name, placeholder: name, value: v == null ? "" : f.type === "money" ? v / 100 : v });
  const back = el => el.value === "" ? undefined : f.type === "money" ? Math.round(Number(el.value) * 100) : Number(el.value);
  if (f.type === "bool") { const el = h("select", { "aria-label": "Is" }, options([["true", "Yes"], ["false", "No"]], String(c.is ?? true))); return { els: [el], read: () => ({ is: el.value === "true" }) }; }
  if (["number", "money"].includes(f.type)) { const lo = num(c.min, "At least"), hi = num(c.max, "At most"); return { els: [lo, hi], read: () => ({ min: back(lo), max: back(hi) }) }; }
  if (["date", "datetime"].includes(f.type)) {
    const how = h("select", { "aria-label": "When" }, options([["last_days", "In the last … days"], ["next_days", "In the next … days"], ["past", "Already past"], ["between", "Between two days"]],
      c.next_days ? "next_days" : c.past ? "past" : c.from || c.to ? "between" : "last_days"));
    const days = h("input", { type: "number", min: 1, max: 3660, required: true, "aria-label": "Days, counting today", value: c.last_days || c.next_days || 30 });
    const from = h("input", { type: "date", "aria-label": "From", value: c.from || "" }), to = h("input", { type: "date", "aria-label": "To", value: c.to || "" });
    const fit = () => { const counted = how.value.endsWith("_days"); days.hidden = days.disabled = !counted; from.hidden = to.hidden = how.value !== "between"; };
    how.addEventListener("change", fit); fit();
    return { els: [how, days, from, to], read: () => how.value === "past" ? { past: true } : how.value === "between" ? { from: from.value || undefined, to: to.value || undefined } : { [how.value]: Number(days.value) } };
  }
  if (f.type === "ref" && f.to === "user") {
    const who = h("select", { "aria-label": "Who" }, options([["me", "Me (whoever is looking)"], ["name", "Someone named…"]], c.contains ? "name" : "me"));
    const name = h("input", { type: "text", maxlength: 200, required: true, "aria-label": "Name", value: c.contains || "" });
    const fit = () => { name.hidden = name.disabled = who.value === "me"; }; who.addEventListener("change", fit); fit();
    return { els: [who, name], read: () => who.value === "me" ? { me: true } : { contains: name.value } };
  }
  if (f.type === "ref" || f.type === "choice") {
    const has = c.in || [], known = f.type === "ref" ? Object.entries(await labels(f.to)) : [...f.of, ...(f.internal || [])].map(o => [o, human(o)]);
    const all = [...known, ...has.filter(v => !known.some(([k]) => k === v)).map(v => [v, v.slice(0, 8)])];
    const boxes = all.map(([v, t]) => h("label", { class: "check" }, h("input", { type: "checkbox", value: v, checked: has.includes(v) }), t));
    const el = h("div", { class: "picks", role: "group", "aria-label": "Any of" }, boxes);
    return { els: [el], read: () => ({ in: [...el.querySelectorAll(":checked")].map(b => b.value) }) };
  }
  const el = h("input", { type: "text", maxlength: 200, required: true, "aria-label": "Contains", placeholder: "Contains…", value: c.contains || "" });
  return { els: [el], read: () => ({ contains: el.value }) };
}

// The form for a definition; read() gives it back as the server takes it.
async function viewForm(d) {
  const fields = viewFields(d.entity), names = Object.keys(fields), of = types => names.filter(n => types.includes(fields[n].type));
  const named = list => list.map(n => [n, human(n)]);
  // Columns keep the order they came in; new ones follow.
  const cols = [...d.columns, ...names.filter(n => !d.columns.includes(n))].map(n => h("label", { class: "check" }, h("input", { type: "checkbox", value: n, checked: d.columns.includes(n) }), human(n)));
  const colSet = h("fieldset", {}, h("legend", {}, "Columns"), cols);

  const rows = h("div", { class: "conditions" }), live = new Map();
  async function addRow(c) {
    const { els, read } = await condition(fields[c.field], c);
    const row = h("div", { class: "condition", role: "group", "aria-label": human(c.field) }, h("b", {}, human(c.field)), els, h("button", { type: "button", "aria-label": `Remove the ${human(c.field).toLowerCase()} filter`, onclick: () => { live.delete(row); row.remove(); } }, "Remove"));
    live.set(row, () => ({ field: c.field, ...read() })); rows.append(row);
  }
  for (const c of d.filters || []) if (fields[c.field]) await addRow(c);
  const adder = h("select", { "aria-label": "Add a filter" }, options([["", "Add a filter…"], ...named(names.filter(n => !["list", "file"].includes(fields[n].type)))]));
  adder.addEventListener("change", async () => { const field = adder.value; adder.value = ""; if (field) await addRow({ field }).catch(e => toast(e.message)); });

  const sort = h("select", {}, options([["", "Newest first"], ...named(names.filter(n => !["ref", "list", "file"].includes(fields[n].type)))], d.sort?.field));
  const way = h("select", { "aria-label": "Order" }, options([["", "Lowest or earliest first"], ["desc", "Highest or latest first"]], d.sort?.desc ? "desc" : ""));

  const times = of(["date", "datetime"]), sums = of(["number", "money"]), c = d.chart;
  const kind = h("select", {}, options([["", "None"], ["bar", "Bars"], ["line", "Line over time"]], c?.kind));
  const by = h("select", {}), each = h("select", {}, options([["day", "Day"], ["week", "Week"], ["month", "Month"]], c?.each || "month"));
  const sum = h("select", {}, options([["", "Number of records"], ...sums.map(n => [n, `Total ${human(n).toLowerCase()}`])], c?.sum));
  const parts = [["By", by], ["Each", each], ["Show", sum]].map(([t, el]) => labelled(t, el));
  function fit() {
    const can = named(kind.value === "line" ? times : [...of(["choice", "bool", "ref"]), ...times]), was = by.value || c?.by;
    by.replaceChildren(...options(can, can.some(([n]) => n === was) ? was : can[0]?.[0]));
    parts.forEach(p => { p.hidden = !kind.value; }); parts[1].hidden = !kind.value || !times.includes(by.value);
    way.hidden = !sort.value;
  }
  for (const el of [kind, by, sort]) el.addEventListener("change", fit); fit();

  return { els: [colSet, h("fieldset", { class: "stack" }, h("legend", {}, "Filters"), rows, adder),
    h("div", { class: "filters" }, labelled("Sort by", h("span", { class: "pair" }, sort, way)), labelled("Chart", kind), parts)],
    read: () => {
      const columns = [...colSet.querySelectorAll(":checked")].map(b => b.value), filters = [...live.values()].map(r => r());
      if (!columns.length) throw new Error("Choose at least one column.");
      for (const f of filters) if (!Object.entries(f).some(([k, v]) => k !== "field" && v !== undefined && !(Array.isArray(v) && !v.length))) throw new Error(`Fill in the ${human(f.field).toLowerCase()} filter, or remove it.`);
      return { entity: d.entity, columns, filters, ...(sort.value ? { sort: { field: sort.value, desc: !!way.value } } : {}),
        ...(kind.value ? { chart: { kind: kind.value, by: by.value, ...(times.includes(by.value) ? { each: each.value } : {}), ...(sum.value ? { sum: sum.value } : {}) } } : {}) };
    } };
}

function viewChart(entity, c) {
  const fields = viewFields(entity), by = fields[c.by], over = !!c.each;
  const name = p => p.key === "hidden" ? "Not visible to you" : p.key == null ? "None" : p.label || (by.type === "ref" ? "Unknown" : showAs(by, p.key));
  const points = c.points.map(p => ({ ...(over ? dayLabels(p.key, c.each) : { label: name(p) }), value: p.value }));
  const notes = [c.others && `${c.others.count} more, together ${amount(c.type, c.others.value)}, are not drawn.`,
    c.left_out && `${c.left_out} ${c.left_out === 1 ? "record has" : "records have"} no ${human(c.by).toLowerCase()} and ${c.left_out === 1 ? "is" : "are"} left out.`].filter(Boolean);
  const title = `${c.sum ? `Total ${human(c.sum).toLowerCase()}` : human(entity) + " records"} by ${over ? `${c.each}, ${human(c.by).toLowerCase()}` : human(c.by).toLowerCase()}`;
  return [points.length ? drawChart({ title, kind: c.kind, over, type: c.type, points }) : null, notes.map(n => h("p", { class: "quiet" }, n))].flat();
}

// The answer to a definition: its chart, then its records.
async function viewResult(d) {
  const PAGE = 50, first = await api("/_views/run", { method: "POST", json: { definition: d, limit: PAGE } });
  if (!first.total) return [h("p", { class: "quiet" }, "Nothing here.")];
  const fields = viewFields(d.entity), num = c => ["money", "number"].includes(fields[c].type), body = h("tbody"), count = h("p", { class: "quiet", role: "status" });
  let shown = 0;
  function add({ items, names, total }) {
    body.append(...items.map(row => h("tr", {}, d.columns.map(c => h("td", { class: num(c) ? "num" : "" },
      row[c] != null && fields[c].type === "ref" ? names[c]?.[row[c]] || "—" : show(d.entity, c, row[c], row))),
      h("td", {}, h("a", { href: recordLink(d.entity, row.id) }, "Open")))));
    shown += items.length; count.textContent = `${shown} of ${total} shown`; more.hidden = shown >= total || !items.length;
  }
  const more = h("button", { type: "button", onclick: async () => {
    more.disabled = true;
    try { add(await api("/_views/run", { method: "POST", json: { definition: d, limit: PAGE, offset: shown } })); } catch (e) { toast(e.message); } finally { more.disabled = false; }
  } }, "Show more");
  add(first);
  return [first.chart ? viewChart(d.entity, first.chart) : null, h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, d.columns.map(c => h("th", { class: num(c) ? "num" : "" }, human(c))), h("th", {}, ""))), body)), count, more].flat().filter(Boolean);
}

async function screenViews(which, from) {
  const { items, share_with } = await api("/_views");
  if (!which) {
    const kind = h("select", {}, viewsOpen().map(e => h("option", { value: e }, human(e))));
    const list = (title, vs) => vs.length ? [h("h2", {}, title), h("ul", { class: "notes hits" }, vs.map(v => h("li", {}, h("div", {}, h("a", { href: `#/${VIEWS}/${v.id}` }, v.name),
      h("div", { class: "quiet" }, [human(v.definition.entity), v.mine ? v.shared_with && `shared with ${human(v.shared_with).toLowerCase()}` : `from ${v.owner || "someone"}`].filter(Boolean).join(" · "))))))] : [];
    return [...list("Yours", items.filter(v => v.mine)), ...list("Shared with you", items.filter(v => !v.mine)),
      items.length ? null : h("p", { class: "quiet" }, "A view is a list you set up yourself: which records, which columns, and a chart if you like."),
      h("div", { class: "filters card" }, labelled("New view of", kind), h("button", { type: "button", class: "primary", onclick: () => { location.hash = `#/${VIEWS}/new/${kind.value}`; } }, "Start"))];
  }
  const v = items.find(x => x.id === which);
  let d = v?.definition;
  if (which === "screen" && SPEC.forms[from]?.entity) d = fromScreen(SPEC.forms[from]);
  // The first few fields, its number or name first.
  if (which === "new" && SPEC.entities[from]?.can_read) d = { entity: from, filters: [], columns: [...Object.keys(fieldsOf(from)).slice(0, 2), ...Object.keys(viewFields(from))].filter((n, i, all) => all.indexOf(n) === i).filter(n => !["long_text", "file", "list"].includes(fieldsOf(from)[n]?.type) && !["subject_type", "subject_id", "updated_at"].includes(n)).slice(0, 6) };
  if (!d || !SPEC.entities[d.entity]?.can_read) throw new Error("There is no such view, or you may not see it.");

  // A saved view made before the template changed may no longer fit: its form still opens, without what is gone.
  const has = viewFields(d.entity), kept = d.columns.filter(c => has[c]);
  const form = await viewForm({ ...d, columns: kept }), result = h("div"), err = errorLine(), saveErr = errorLine();
  const run = async def => { result.classList.add("busy"); try { result.replaceChildren(...await viewResult(def)); } finally { result.classList.remove("busy"); } };
  const f = onSubmit(h("form", { class: "view" }, form.els, err, h("div", { class: "actions" }, h("button", { class: "primary", type: "submit" }, "Show"))), err, () => run(form.read()));

  const name = h("input", { type: "text", required: true, maxlength: 80, value: v?.mine ? v.name : "" });
  const roles = share_with[d.entity] || [], role = v?.mine && v.shared_with && !roles.includes(v.shared_with) ? [v.shared_with] : [];
  const share = h("select", {}, options([["", "Nobody: only you"], ...[...roles, ...role].map(r => [r, `Everyone with the role ${human(r).toLowerCase()}`])], v?.mine ? v.shared_with : ""));
  const store = async fresh => {
    if (!f.reportValidity()) return;
    const json = { name: name.value, shared_with: share.value || null, definition: form.read() };
    const saved = await api(fresh ? "/_views" : `/_views/${v.id}`, { method: fresh ? "POST" : "PUT", json });
    toast(`${saved.name} saved`);
    if (location.hash === `#/${VIEWS}/${saved.id}`) render(); else location.hash = `#/${VIEWS}/${saved.id}`;
  };
  const copy = v?.mine ? h("button", { type: "button", onclick: async () => { saveErr.textContent = ""; try { if (keep.reportValidity()) await store(true); } catch (e) { saveErr.textContent = e.message; } } }, "Save as another") : null;
  const keep = onSubmit(h("form", { class: "filters" }, labelled("Name", name), roles.length || role.length ? labelled("Share with", share) : null,
    h("div", { class: "actions" }, h("button", { type: "submit" }, v?.mine ? "Save changes" : "Save"), copy), saveErr), saveErr, () => store(!v?.mine));
  const drop = v?.can_delete ? twice("Delete view", v.shared_with ? "Delete it for everyone?" : "Delete it?", async () => { await api(`/_views/${v.id}`, { method: "DELETE" }); toast(`${v.name} deleted`); location.hash = `#/${VIEWS}`; }) : null;
  try { await run(d); } catch (e) { result.replaceChildren(h("p", { class: "error" }, e.message)); }
  return [h("p", {}, h("a", { href: which === "screen" ? `#/${from}` : `#/${VIEWS}` }, "← Back")),
    h("h2", {}, v ? v.name : `New view: ${human(d.entity).toLowerCase()}`), v && !v.mine ? h("p", { class: "quiet" }, `Shared by ${v.owner || "someone"}. Save it to keep your own copy.`) : null,
    h("details", { class: "card", open: !v }, h("summary", {}, v ? "Change this view" : "Set it up"), f, keep, drop), result];
}

// ---------- shell ----------
async function render() {
  const [, name, id, rid] = (location.hash || "").split("/");
  const names = Object.keys(SPEC.forms), notes = name === NOTES;
  const special = { [NOTES]: () => screenNotes(), [FIND]: () => screenFind(decodeURIComponent(id || "")), [RECORD]: () => screenRecord(id, rid), [VIEWS]: () => screenViews(id, rid) }[name]
    || (SPEC.admin && Object.hasOwn(ADMIN_PAGES, name || "") ? ADMIN_PAGES[name][1] : null);
  SPEC.current = names.includes(name) ? name : names[0];
  for (const a of document.querySelectorAll("#nav a")) {
    if (a.dataset.name === (special ? name : SPEC.current)) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  if (notes) $bell.setAttribute("aria-current", "page"); else { $bell.removeAttribute("aria-current"); checkBell(); }
  if (!SPEC.current && !special) { $main.replaceChildren(h("p", {}, "You have no screens. Ask an admin for a role.")); return; }
  const form = special ? { title: { [NOTES]: "Notifications", [FIND]: "Search", [RECORD]: human(id || "Record"), [VIEWS]: "Views" }[name] || ADMIN_PAGES[name][0] } : SPEC.forms[SPEC.current];
  $main.replaceChildren(h("p", { class: "quiet" }, "Loading…"));
  try {
    const body = special ? await special() : id && form.kind === "list" ? await screenDetail(form, id) : await kinds[form.kind](form);
    $main.replaceChildren(h("h1", {}, form.title || human(SPEC.current)), ...body.filter(Boolean));
  } catch (e) {
    if (e.message !== "signing in") $main.replaceChildren(h("h1", {}, form.title), h("p", { class: "error" }, e.message));
  }
}

function askTenant() {
  const inp = h("input", { name: "tenant", required: true, pattern: "[a-z][a-z0-9-]{1,40}", value: tenant() || "pilot-it" });
  const f = h("form", { class: "fields card" }, h("label", {}, "Organisation", inp), h("button", { class: "primary", type: "submit" }, "Sign in"));
  f.addEventListener("submit", ev => { ev.preventDefault(); localStorage.setItem("tenant", inp.value); login(); });
  $main.replaceChildren(h("h1", {}, "Sign in"), f);
}

async function start() {
  try {
    const cfg = await (await fetch("/api/config")).json();
    KC = cfg.keycloak_url; CLIENT = cfg.client_id;
    document.title = document.getElementById("brand").textContent = cfg.name;
  } catch (e) { $main.replaceChildren(h("p", { class: "error" }, "Could not load settings.")); return; }
  const p = new URLSearchParams(location.search);
  if (p.get("tenant")) localStorage.setItem("tenant", p.get("tenant"));
  if (!tenant()) return askTenant();
  try { await finishLogin(); } catch (e) { $main.replaceChildren(h("p", { class: "error" }, e.message)); return; }
  if (!(await accessToken())) return askTenant();
  try {
    SPEC = await api("/_spec");
    SPEC.user_id = (await api("/me")).user_id;
  } catch (e) { if (e.message !== "signing in") $main.replaceChildren(h("p", { class: "error" }, e.message)); return; }
  document.getElementById("nav").replaceChildren(...Object.entries(SPEC.forms).map(([n, f]) => h("a", { href: `#/${n}`, "data-name": n }, f.title || human(n))),
    ...(viewsOpen().length ? [h("a", { href: `#/${VIEWS}`, "data-name": VIEWS }, "Views")] : []),
    ...(SPEC.admin ? Object.entries(ADMIN_PAGES).map(([n, [title]]) => h("a", { href: `#/${n}`, "data-name": n }, title)) : []));
  // Someone who is only an admin starts on their own pages.
  if (SPEC.admin && !Object.keys(SPEC.forms).length && !location.hash) history.replaceState(null, "", "#/_people");
  const covering = (SPEC.standing_in_for || []).map(s => `standing in for ${s.name} until ${new Date(s.until + "T00:00").toLocaleDateString()}`);
  document.getElementById("who").replaceChildren(...[`${SPEC.username} · ${SPEC.tenant}`,
    covering.length ? h("span", { class: "quiet" }, ` · ${covering.join("; ")}`) : null,
    h("button", { type: "button", onclick: logout }, "Sign out")].filter(Boolean));
  $find.hidden = false;
  window.addEventListener("hashchange", render);
  setInterval(checkBell, 60000);
  render();
}
start();
