// IdleMesh web chat (S9.3, S9.5). Plain JavaScript, no build step: the coordinator serves this file as is.
// It uses the public API only: sign-in, conversations, requests and their event stream.
// Model text is always inserted as text, never as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  cfg: null,          // GET /api/v1/chat/config
  me: null,           // GET /api/v1/auth/session
  csrf: null,
  models: [],
  current: null,      // the open conversation: {branch_id, title, temporary}
  active: null,       // the reply being written: {id, events, el, text, timer, done}
};

// --- API ----------------------------------------------------------------------------------------
class ApiError extends Error {
  constructor(status, body) {
    const e = (body && body.error) || {};
    super(e.message || `The coordinator answered ${status}.`);
    this.status = status; this.code = e.code; this.reference = e.reference; this.retryable = e.retryable;
  }
}

async function api(method, path, body, opts = {}) {
  const headers = { "Accept": "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && state.csrf) headers["X-CSRF-Token"] = state.csrf;
  const r = await fetch(path, { method, headers, credentials: "same-origin", keepalive: !!opts.keepalive,
                                body: body === undefined ? undefined : JSON.stringify(body) });
  if (r.status === 204) return null;
  const data = await r.json().catch(() => null);
  if (!r.ok) {
    const err = new ApiError(r.status, data);
    if (r.status === 401 && !opts.quiet) signedOut("Your session ended. Please sign in again.");
    throw err;
  }
  return data;
}

function describe(err) {
  const ref = err.reference ? ` (reference ${err.reference})` : "";
  return `${err.message}${ref}`;
}

// --- Start --------------------------------------------------------------------------------------
async function start() {
  try {
    state.cfg = await api("GET", "/api/v1/chat/config");
  } catch (err) {
    $("signin").hidden = false;
    $("signin-error").textContent = "The coordinator cannot be reached. " + describe(err);
    return;
  }
  try {
    state.me = await api("GET", "/api/v1/auth/session", undefined, { quiet: true });
    state.csrf = state.me.csrf_token;
    await showApp();
  } catch (err) {
    showSignin("");
  }
}

function showSignin(message) {
  const cfg = state.cfg || {};
  $("app").hidden = true;
  $("signin").hidden = false;
  showCard("signin-form");
  $("signin-group").textContent = cfg.group_name ? `Sign in to ${cfg.group_name}` : "Sign in";
  $("group-row").hidden = !!cfg.group_id;
  $("guest-box").hidden = !cfg.guests;
  $("guest-note").textContent = cfg.guests
    ? "Your chat is not kept: it is deleted when you sign out, close this tab, or leave it for " +
      `${cfg.guest_idle_min} minutes.` : "";
  $("signin-error").textContent = message || "";
  $("login").focus();
}

function signedOut(message) {
  stopActive();
  state.me = null; state.csrf = null; state.current = null;
  showSignin(message);
}

$("signin-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("signin-error").textContent = "";
  const group = state.cfg.group_id || $("group").value.trim();
  try {
    const out = await api("POST", "/api/v1/auth/login",
                          { group_id: group, login: $("login").value.trim(), passphrase: $("passphrase").value },
                          { quiet: true });
    state.csrf = out.csrf_token;
    $("passphrase").value = "";
    state.me = await api("GET", "/api/v1/auth/session");
    await showApp();
  } catch (err) {
    $("signin-error").textContent = describe(err);
  }
});

$("guest").addEventListener("click", async () => {
  $("signin-error").textContent = "";
  try {
    const out = await api("POST", "/api/v1/auth/guest", undefined, { quiet: true });
    state.csrf = out.csrf_token;
    state.me = await api("GET", "/api/v1/auth/session");
    await showApp();
  } catch (err) {
    $("signin-error").textContent = describe(err);
  }
});

async function showApp() {
  $("signin").hidden = true;
  $("app").hidden = false;
  const guest = state.me.guest;
  $("me-name").textContent = guest ? "Guest" : state.me.display_name;
  $("temporary-row").hidden = guest;
  $("keys-open").hidden = guest;
  $("people-open").hidden = state.me.role !== "admin";
  $("me-name").title = state.me.priority ? `${state.me.role} · priority ${state.me.priority}` : state.me.role;
  $("conversations").hidden = guest;
  if (guest) notice(`Guest chat: it is deleted when you sign out, close this tab, or leave it for ` +
                    `${state.cfg.guest_idle_min} minutes. Keep the tab open until your answer arrives.`);
  else if (state.cfg.history_days) notice(`Your chats are kept for ${state.cfg.history_days} days.`, 6000);
  await loadModels();
  await loadConversations();
  newChat();
}

// --- Models -------------------------------------------------------------------------------------
async function loadModels() {
  try {
    const out = await api("GET", "/v1/models");
    state.models = out.data.map((m) => m.id);
  } catch (err) {
    state.models = [];
  }
  const sel = $("model");
  const saved = localStorage.getItem("idlemesh.model");
  sel.replaceChildren(...state.models.map((id) => {
    const o = document.createElement("option");
    o.value = id; o.textContent = id === "group-default" ? "Default" : id;
    return o;
  }));
  if (saved && state.models.includes(saved)) sel.value = saved;
  if (!state.models.length) notice("No model is ready right now. Try again in a few minutes.");
  updateComposer();
}
$("model").addEventListener("change", () => localStorage.setItem("idlemesh.model", $("model").value));

// --- Conversations ------------------------------------------------------------------------------
async function loadConversations() {
  const nav = $("conversations");
  if (state.me.guest) { nav.replaceChildren(); return; }
  let list = [];
  try { list = (await api("GET", "/api/v1/conversations")).conversations; } catch (err) { /* shown on use */ }
  nav.replaceChildren(...list.filter((c) => c.owner_id === state.me.member_id).map((c) => {
    const b = document.createElement("button");
    b.type = "button"; b.textContent = c.title; b.title = c.title;
    if (state.current && state.current.branch_id === c.branch_id) b.className = "current";
    b.addEventListener("click", () => openConversation(c));
    return b;
  }));
}

async function forgetTemporary(opts = {}) {
  // "Don't save this chat" (S9.5): leaving the chat deletes it. The coordinator deletes it later anyway.
  const c = state.current;
  if (c && c.temporary && !state.me.guest) {
    try { await api("DELETE", `/api/v1/conversations/${c.branch_id}`, undefined, opts); } catch (err) { /* later */ }
  }
}

function newChat() {
  if (state.active && !state.active.done) return;
  forgetTemporary();
  state.current = null;
  $("chat-title").textContent = "New chat";
  const empty = document.createElement("div");
  empty.className = "empty";
  const h = document.createElement("h2"); h.textContent = "What can I help with?";
  const p = document.createElement("p");
  p.textContent = "Answers come from a model running on idle campus computers. Long answers can take a while; " +
                  "you will see your place in the queue.";
  empty.append(h, p);
  $("messages").replaceChildren(empty);
  $("status").textContent = "";
  closeSidebar();
  $("prompt").focus();
  loadConversations();
}
$("new-chat").addEventListener("click", newChat);

async function openConversation(c) {
  if (state.active && !state.active.done) return;
  await forgetTemporary();
  closeSidebar();
  try {
    const full = await api("GET", `/api/v1/conversations/${c.branch_id}`);
    state.current = { branch_id: full.branch_id, title: full.title, temporary: full.temporary };
    $("chat-title").textContent = full.title;
    $("messages").replaceChildren();
    for (const m of full.messages) {
      if (m.role === "system") continue;
      const el = addMessage(m.role, m.content);
      if (m.completion_state !== "complete") meta(el, "This answer was not finished.");
    }
    scrollDown(true);
    loadConversations();
  } catch (err) {
    notice(describe(err));
  }
}

// --- Messages -----------------------------------------------------------------------------------
function addMessage(role, text) {
  const empty = $("messages").querySelector(".empty");
  if (empty) empty.remove();
  const el = document.createElement("div");
  el.className = `msg ${role}`;
  const body = document.createElement("div");
  body.className = "body";
  el.append(body);
  render(body, role, text);
  $("messages").append(el);
  return el;
}

function meta(el, text, isError) {
  let m = el.querySelector(".meta");
  if (!m) { m = document.createElement("div"); el.append(m); }
  m.className = isError ? "meta error" : "meta";
  m.textContent = text;
}

// A little Markdown, built as DOM nodes: code blocks, inline code, bold and paragraphs.
function render(body, role, text) {
  if (role !== "assistant") { body.textContent = text; return; }
  const parts = text.split(/```/);
  const nodes = [];
  parts.forEach((part, i) => {
    if (i % 2 === 1) {  // inside a fence; the first line may name the language
      const pre = document.createElement("pre");
      const code = document.createElement("code");
      code.textContent = part.replace(/^[\w+-]*\n/, "");
      pre.append(code);
      nodes.push(pre);
      return;
    }
    for (const para of part.split(/\n{2,}/)) {
      if (!para.trim()) continue;
      const p = document.createElement("p");
      inline(p, para.replace(/^\n+|\n+$/g, ""));
      nodes.push(p);
    }
  });
  body.replaceChildren(...nodes);
}

function inline(p, text) {
  const re = /(`[^`\n]+`|\*\*[^*\n]+\*\*)/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) p.append(text.slice(last, m.index));
    const tok = m[0];
    const el = document.createElement(tok.startsWith("`") ? "code" : "strong");
    el.textContent = tok.startsWith("`") ? tok.slice(1, -1) : tok.slice(2, -2);
    p.append(el);
    last = m.index + tok.length;
  }
  if (last < text.length) p.append(text.slice(last));
}

function scrollDown(force) {
  const box = $("messages");
  if (force || box.scrollHeight - box.scrollTop - box.clientHeight < 120) box.scrollTop = box.scrollHeight;
}

function notice(text, ms) {
  const n = $("notice");
  n.textContent = text; n.hidden = !text;
  if (ms) setTimeout(() => { if (n.textContent === text) n.hidden = true; }, ms);
}

// --- Sending and streaming ----------------------------------------------------------------------
function newId() {
  if (crypto.randomUUID) return crypto.randomUUID();  // only on HTTPS or localhost
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}

function updateComposer() {
  const busy = !!(state.active && !state.active.done);
  $("send").hidden = busy; $("stop").hidden = !busy;
  $("send").disabled = !state.models.length;
}

$("composer").addEventListener("submit", (ev) => { ev.preventDefault(); send(); });
$("prompt").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); send(); }
});
$("prompt").addEventListener("input", () => {
  const t = $("prompt"); t.style.height = "auto"; t.style.height = `${t.scrollHeight}px`;
});

async function send() {
  const text = $("prompt").value.trim();
  if (!text || (state.active && !state.active.done) || !state.models.length) return;
  $("prompt").value = ""; $("prompt").style.height = "auto";
  addMessage("user", text);
  const reply = addMessage("assistant", "");
  meta(reply, "Sending…");
  scrollDown(true);
  state.active = { el: reply, text: "", done: false };
  updateComposer();
  try {
    if (!state.current) {
      const temporary = state.me.guest || $("temporary").checked;
      const c = await api("POST", "/api/v1/conversations",
                          { visibility: "private", title: text.slice(0, 60), temporary });
      state.current = { branch_id: c.branch_id, title: c.title, temporary: c.temporary };
      $("chat-title").textContent = c.title;
    }
    const out = await api("POST", "/api/v1/requests", {
      model: $("model").value, visibility: "private", branch_id: state.current.branch_id,
      messages: [{ role: "user", content: text }], client_request_id: newId(),
    });
    state.active.id = out.request_id;
    follow(out.request_id, out.events_url);
    if (state.active.stopWanted) cancel(state.active);  // Stop was pressed while the request was being sent
    loadConversations();
  } catch (err) {
    finish(describe(err), true);
    if (err.code === "MODEL_UNAVAILABLE" || err.code === "UNKNOWN_MODEL") loadModels();
  }
}

function follow(id, url) {
  const a = state.active;
  a.events = new EventSource(url, { withCredentials: true });
  const on = (type, fn) => a.events.addEventListener(type, (e) => { try { fn(JSON.parse(e.data).payload || {}); }
                                                                     catch (err) { /* ignore a bad event */ } });
  on("queued", (p) => queued(p.position));
  on("started", () => status("Answering…"));
  on("token", (p) => {
    a.text += p.text || "";
    if (!a.frame) a.frame = requestAnimationFrame(() => {
      a.frame = 0; render(a.el.querySelector(".body"), "assistant", a.text); meta(a.el, ""); scrollDown();
    });
  });
  on("recovering", () => status("A computer serving your answer left. Moving it to another one…"));
  on("recovered", () => status("Answering…"));
  on("completed", (p) => finish(p.finish_reason === "length" ? "Stopped at the length limit." : ""));
  on("cancelled", () => finish("Stopped."));
  on("failed", (p) => finish(`${p.message || "The answer failed."}` +
                             (p.reference ? ` (reference ${p.reference})` : ""), true));
  a.events.onerror = () => {
    // The browser reconnects by itself and replays what it missed. A closed stream means the coordinator no
    // longer has it: the status poll below finds the outcome.
    if (a.events.readyState === EventSource.CLOSED && !a.done) poll(true);
  };
  // The poll shows the queue position and keeps the session alive during long waits (S9.5 idle rules).
  a.timer = setInterval(() => poll(false), 10000);
  meta(a.el, "");
  status("Sent. Waiting for a computer…");
}

async function poll(streamGone) {
  const a = state.active;
  if (!a || a.done || !a.id) return;
  try {
    const r = await api("GET", `/api/v1/requests/${a.id}`);
    if (r.status === "queued") queued(r.position);
    const terminal = ["completed", "failed", "cancelled", "expired"].includes(r.status);
    if (terminal && (streamGone || a.events.readyState === EventSource.CLOSED)) {
      // The stream is gone: show the stored answer.
      const full = await api("GET", `/api/v1/conversations/${state.current.branch_id}`);
      const last = full.messages.filter((m) => m.role === "assistant").pop();
      if (last) { a.text = last.content; render(a.el.querySelector(".body"), "assistant", a.text); }
      finish(r.status === "completed" ? "" : r.status === "cancelled" ? "Stopped." :
             `The answer failed${r.error_reference ? ` (reference ${r.error_reference})` : ""}.`,
             r.status !== "completed" && r.status !== "cancelled");
    }
  } catch (err) { /* a 401 already shows the sign-in page */ }
}

function queued(position) {
  if (position === null || position === undefined) status("Waiting in the queue…");
  else status(position <= 1 ? "You are next in the queue." : `Waiting in the queue: position ${position}.`);
}

function status(text) { $("status").textContent = text; }

function finish(text, isError) {
  const a = state.active;
  if (!a || a.done) return;
  a.done = true;
  if (a.frame) cancelAnimationFrame(a.frame);
  if (a.events) a.events.close();
  clearInterval(a.timer);
  render(a.el.querySelector(".body"), "assistant", a.text);
  if (text) meta(a.el, text, isError); else meta(a.el, "");
  if (!a.text && !text) meta(a.el, "The model gave an empty answer.", true);
  status("");
  updateComposer();
  scrollDown();
  $("prompt").focus();
}

function stopActive() {
  const a = state.active;
  if (a && !a.done) { a.done = true; if (a.events) a.events.close(); clearInterval(a.timer); }
  updateComposer();
}

$("stop").addEventListener("click", () => {
  const a = state.active;
  if (!a || a.done) return;
  status("Stopping…");
  if (a.id) cancel(a); else a.stopWanted = true;  // send() cancels as soon as it has the request's ID
});

async function cancel(a) {
  try { await api("POST", `/api/v1/requests/${a.id}/cancel`, {}); } catch (err) { finish(describe(err), true); }
}

// --- Sign out and leaving -----------------------------------------------------------------------
$("signout").addEventListener("click", async () => {
  await forgetTemporary();
  try { await api("POST", "/api/v1/auth/logout", {}, { quiet: true }); } catch (err) { /* signed out anyway */ }
  signedOut("");
});

window.addEventListener("pagehide", () => {
  // D-26: a guest's chat goes when they leave. keepalive lets the request finish after the tab closes.
  if (!state.me) return;
  if (state.me.guest) api("POST", "/api/v1/auth/logout", {}, { keepalive: true, quiet: true }).catch(() => {});
  else forgetTemporary({ keepalive: true, quiet: true });
});

// --- Joining with an invitation (S9.2) -------------------------------------------------------------
function showCard(id) {
  for (const c of ["signin-form", "join-form", "recovery"]) $(c).hidden = c !== id;
}
$("join-open").addEventListener("click", () => { showCard("join-form"); $("join-code").focus(); });
$("join-back").addEventListener("click", () => { showCard("signin-form"); });
$("join-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("join-error").textContent = "";
  const login = $("join-login").value.trim(), pass = $("join-pass").value;
  try {
    const out = await api("POST", "/api/v1/invitations/redeem", {
      code: $("join-code").value.trim(), login, display_name: $("join-name").value.trim(), passphrase: pass,
    }, { quiet: true });
    const signed = await api("POST", "/api/v1/auth/login", { group_id: out.group_id, login, passphrase: pass },
                             { quiet: true });
    state.csrf = signed.csrf_token;
    $("join-pass").value = "";
    $("recovery-code").textContent = out.recovery_code;
    showCard("recovery");
  } catch (err) {
    $("join-error").textContent = describe(err);
  }
});
$("recovery-done").addEventListener("click", async () => {
  $("recovery-code").textContent = "";
  showCard("signin-form");
  try { state.me = await api("GET", "/api/v1/auth/session"); await showApp(); }
  catch (err) { showSignin(describe(err)); }
});

// --- People, roles and priority (S9.2, administrators) ---------------------------------------------
function option(value, label, selected) {
  const o = document.createElement("option");
  o.value = value; o.textContent = label; o.selected = selected;
  return o;
}

async function loadPeople() {
  $("people-error").textContent = "";
  const gid = state.me.group_id;
  try {
    const [{ members }, { levels, roles }] = await Promise.all([
      api("GET", `/api/v1/groups/${gid}/members`), api("GET", `/api/v1/groups/${gid}/priority-levels`)]);
    $("people-list").replaceChildren(...members.map((m) => {
      const tr = document.createElement("tr");
      const name = document.createElement("td");
      name.textContent = m.display_name;
      const login = document.createElement("span"); login.className = "login"; login.textContent = m.login || "";
      name.append(login);
      const change = async (body, sel, previous) => {
        try { await api("PATCH", `/api/v1/groups/${gid}/members/${m.member_id}`, body); $("people-error").textContent = ""; }
        catch (err) { $("people-error").textContent = describe(err); sel.value = previous; }
        if (m.member_id === state.me.member_id) state.me = await api("GET", "/api/v1/auth/session");
      };
      const role = document.createElement("select");
      role.setAttribute("aria-label", `Role of ${m.display_name}`);
      role.append(...roles.map((r) => option(r, r, r === m.role)));
      role.addEventListener("change", () => { const was = m.role; m.role = role.value; change({ role: role.value }, role, was); });
      const prio = document.createElement("select");
      prio.setAttribute("aria-label", `Priority of ${m.display_name}`);
      prio.append(option("", "none", !m.priority), ...levels.map((l) => option(l, l, l === m.priority)));
      if (m.priority && !levels.includes(m.priority)) prio.append(option(m.priority, `${m.priority} (retired)`, true));
      prio.addEventListener("change", () => {
        const was = m.priority || ""; m.priority = prio.value || null; change({ priority: prio.value || null }, prio, was);
      });
      const tdRole = document.createElement("td"); tdRole.append(role);
      const tdPrio = document.createElement("td"); tdPrio.append(prio);
      const tdAct = document.createElement("td");
      if (m.member_id !== state.me.member_id) {
        const rm = document.createElement("button");
        rm.type = "button"; rm.textContent = "Remove";
        rm.addEventListener("click", async () => {
          if (!confirm(`Remove ${m.display_name}? Their sessions, keys and queued questions end now.`)) return;
          try { await api("DELETE", `/api/v1/groups/${gid}/members/${m.member_id}`); loadPeople(); }
          catch (err) { $("people-error").textContent = describe(err); }
        });
        tdAct.append(rm);
      }
      tr.append(name, tdRole, tdPrio, tdAct);
      return tr;
    }));
  } catch (err) {
    $("people-error").textContent = describe(err);
  }
}

$("people-open").addEventListener("click", () => {
  $("invite-new").hidden = true; $("invite-code").textContent = "";
  $("people").showModal(); loadPeople();
});
$("people-close").addEventListener("click", () => $("people").close());
$("people").addEventListener("close", () => { $("invite-code").textContent = ""; $("invite-new").hidden = true; });
$("invite-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    const out = await api("POST", `/api/v1/groups/${state.me.group_id}/invites`, { role: $("invite-role").value });
    $("invite-code").textContent = out.code;
    $("invite-new").hidden = false;
  } catch (err) {
    $("people-error").textContent = describe(err);
  }
});
$("invite-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("invite-code").textContent); $("invite-copy").textContent = "Copied"; }
  catch (err) { $("invite-copy").textContent = "Select and copy"; }
  setTimeout(() => { $("invite-copy").textContent = "Copy"; }, 2000);
});

// --- API keys (S9.6) ----------------------------------------------------------------------------
async function loadKeys() {
  $("keys-error").textContent = "";
  try {
    const list = (await api("GET", "/api/v1/credentials")).credentials;
    $("key-list").replaceChildren(...list.map((k) => {
      const li = document.createElement("li");
      const name = document.createElement("span");
      const gone = k.revoked || new Date(k.expires_at) <= new Date();
      name.textContent = `${k.name} · ${k.revoked ? "revoked" : gone ? "expired" : "until " +
                         new Date(k.expires_at).toLocaleDateString()}`;
      if (gone) name.className = "gone";
      li.append(name);
      if (!gone) {
        const b = document.createElement("button");
        b.type = "button"; b.textContent = "Revoke";
        b.addEventListener("click", async () => {
          try { await api("DELETE", `/api/v1/credentials/${k.credential_id}`); loadKeys(); }
          catch (err) { $("keys-error").textContent = describe(err); }
        });
        li.append(b);
      }
      return li;
    }));
  } catch (err) {
    $("keys-error").textContent = describe(err);
  }
}

$("keys-open").addEventListener("click", () => {
  $("key-new").hidden = true; $("key-secret").textContent = "";
  $("keys").showModal(); loadKeys();
});
$("keys-close").addEventListener("click", () => $("keys").close());
$("keys").addEventListener("close", () => { $("key-secret").textContent = ""; $("key-new").hidden = true; });
$("key-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("keys-error").textContent = "";
  try {
    const out = await api("POST", "/api/v1/credentials",
                          { name: $("key-name").value.trim(), expires_days: Number($("key-days").value) || 30 });
    $("key-name").value = "";
    $("key-secret").textContent = out.secret;
    $("key-example").textContent =
      `curl ${location.origin}/v1/chat/completions \\
  -H "Authorization: Bearer ${out.secret}" \\
` +
      `  -H "Content-Type: application/json" \\
` +
      `  -d '{"model": "group-default", "messages": [{"role": "user", "content": "Hello"}]}'`;
    $("key-new").hidden = false;
    loadKeys();
  } catch (err) {
    $("keys-error").textContent = describe(err);
  }
});
$("key-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("key-secret").textContent); $("key-copy").textContent = "Copied"; }
  catch (err) { $("key-copy").textContent = "Select and copy"; }
  setTimeout(() => { $("key-copy").textContent = "Copy"; }, 2000);
});

// --- Phones -------------------------------------------------------------------------------------
function closeSidebar() { $("sidebar").classList.remove("open"); }
$("menu").addEventListener("click", () => $("sidebar").classList.toggle("open"));

start();
