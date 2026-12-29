// IdleMesh web chat (S9.2, S9.3, S9.5, S9.6). Plain JavaScript, no build step: the coordinator serves this file as is.
// It uses the public API only: sign-in, conversations, requests and their event stream.
// Model text is always inserted as text, never as HTML.
// One question at a time in a chat: the composer stays locked until the answer ends. Another chat can ask
// something else meanwhile, and every waiting question keeps its own progress bar (Colin, 2026-12-29).
"use strict";

const $ = (id) => document.getElementById(id);
const LEFT_QUEUE = "You left the queue. This question was cancelled and not answered.";
const state = {
  cfg: null,           // GET /api/v1/chat/config
  me: null,            // GET /api/v1/auth/session
  csrf: null,
  models: [],
  current: null,       // the open chat: {branch_id, title, temporary}; null for a new chat
  saved: [],           // the person's saved chats, newest first
  temps: new Map(),    // chats this tab will not keep (guests, "Don't save this chat"): branch_id -> chat
  jobs: new Map(),     // questions waiting for an answer: branch_id -> job
  starting: null,      // the job of a new chat while its conversation is being made
  openSeq: 0,          // the latest openConversation call wins
};

// --- Theme --------------------------------------------------------------------------------------
const darkQuery = matchMedia("(prefers-color-scheme: dark)");
function applyTheme() { document.documentElement.dataset.theme = darkQuery.matches ? "dark" : "light"; }
applyTheme();
darkQuery.addEventListener("change", applyTheme);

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

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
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
  $("who").hidden = true;
  $("signin").hidden = false;
  showCard("signin-form");
  $("signin-group").textContent = cfg.group_name ? `IdleMesh for ${cfg.group_name}` : "";
  $("group-row").hidden = !!cfg.group_id;
  $("guest-box").hidden = !cfg.guests;
  $("guest-note").textContent = cfg.guests
    ? "A guest chat is not kept: it is deleted when you sign out, close this tab, or leave it for " +
      `${cfg.guest_idle_min} minutes.` : "";
  $("signin-error").textContent = message || "";
  $("login").focus();
}

function signedOut(message) {
  for (const job of state.jobs.values()) stopFollowing(job);
  if (state.starting) stopFollowing(state.starting);
  state.jobs.clear(); state.temps.clear(); state.starting = null;
  state.me = null; state.csrf = null; state.current = null; state.saved = [];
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
  $("who").hidden = false;
  const me = state.me, guest = me.guest;
  $("me-name").textContent = guest ? "Guest" : me.display_name;
  const tag = me.priority ? `Priority: ${me.priority}` : me.role === "admin" ? "Admin" :
              me.role === "professor" ? "Professor" : "";
  $("me-tag").textContent = tag; $("me-tag").hidden = guest || !tag;
  $("keys-open").hidden = guest;
  $("people-open").hidden = me.role !== "admin";
  $("history-note").textContent = guest
    ? `Guest chats are deleted when you sign out, close this tab, or leave it for ${state.cfg.guest_idle_min} minutes.`
    : state.cfg.history_days ? `Saved chats are kept for ${state.cfg.history_days} days.` : "";
  await loadModels();
  await loadConversations();
  newChat();
}

// --- Models -------------------------------------------------------------------------------------
function modelLabel(id) { return !id ? "" : id === "group-default" ? "Default model" : id; }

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
    const o = el("option", "", id === "group-default" ? "Default" : id);
    o.value = id;
    return o;
  }));
  if (saved && state.models.includes(saved)) sel.value = saved;
  notice(state.models.length ? "" : "No model is ready right now. Try again in a few minutes.");
  updateComposer();
}
$("model").addEventListener("change", () => localStorage.setItem("idlemesh.model", $("model").value));

// --- Chats in the sidebar -----------------------------------------------------------------------
async function loadConversations() {
  if (!state.me.guest) {
    try {
      state.saved = (await api("GET", "/api/v1/conversations")).conversations
        .filter((c) => c.owner_id === state.me.member_id);
    } catch (err) { /* shown when used */ }
  }
  renderSidebar();
}

function jobTag(job) {
  if (!job) return "";
  return ["started", "writing", "recovering"].includes(job.phase) ? "Answering" : "Waiting";
}

function renderSidebar() {
  const chats = [...state.temps.values()].reverse().concat(state.saved);
  const nav = $("conversations");
  if (!chats.length) {
    nav.replaceChildren(el("p", "muted small side-note", "Your chats appear here."));
    return;
  }
  nav.replaceChildren(...chats.map((c) => {
    const b = el("button", "thread");
    b.type = "button"; b.title = c.title;
    b.append(el("span", "thread-name", c.title));
    const job = state.jobs.get(c.branch_id);
    if (job) b.append(el("span", "tag busy", jobTag(job)));
    else if (c.temporary && !state.me.guest) b.append(el("span", "tag", "Not saved"));
    if (state.current && state.current.branch_id === c.branch_id) b.setAttribute("aria-current", "true");
    b.addEventListener("click", () => openConversation(c));
    return b;
  }));
}

function newChat() {
  state.openSeq++;
  state.current = null;
  $("chat-title").textContent = "New chat";
  const empty = el("div", "empty");
  empty.append(el("p", "", "Ask a question. A model running on idle computers on this campus network answers it."),
               el("p", "", "When many people are asking, you see your place in the queue. You can start another " +
                           "chat while you wait."));
  $("messages").replaceChildren(empty);
  $("temporary").checked = false;
  closeSidebar();
  renderSidebar();
  updateComposer();
  $("prompt").focus();
}
$("new-chat").addEventListener("click", newChat);
$("lock-new").addEventListener("click", newChat);

async function openConversation(c) {
  const seq = ++state.openSeq;
  closeSidebar();
  try {
    const full = await api("GET", `/api/v1/conversations/${c.branch_id}`);
    if (seq !== state.openSeq) return;  // another chat was opened meanwhile
    state.current = { branch_id: full.branch_id, title: full.title, temporary: full.temporary };
    $("chat-title").textContent = full.title;
    $("messages").replaceChildren();
    const msgs = full.messages.filter((m) => m.role !== "system");
    let job = state.jobs.get(full.branch_id);
    msgs.forEach((m, i) => {
      const turn = m.role === "user" ? userTurn(m.content) : agentTurn("", m.content);
      if (m.role !== "user" && m.completion_state !== "complete") footText(turn, "This answer was not finished.", "warn");
      // A question stopped or failed before its first word has no stored answer: say so.
      const last = i === msgs.length - 1;
      if (m.role === "user" && (last ? !job && !full.pending_request : msgs[i + 1].role === "user")) {
        turn.append(el("p", "no-answer", "No answer: it was stopped or failed before it began."));
      }
    });
    if (!job && full.pending_request) job = adopt(full);  // waiting since another tab or before a reload
    if (job) $("messages").append(job.turn.el);
    renderSidebar();
    updateComposer();
    scrollDown(true);
    $("chat-title").focus();
  } catch (err) {
    if (seq === state.openSeq) notice(describe(err));
  }
}

// --- Turns --------------------------------------------------------------------------------------
function clearEmpty() { const e = $("messages").querySelector(".empty"); if (e) e.remove(); }

function userTurn(text) {
  clearEmpty();
  const t = el("article", "turn user");
  t.setAttribute("aria-label", "You");
  t.append(el("h2", "turn-head", "You"), el("div", "body", text));
  $("messages").append(t);
  return t;
}

function agentTurn(model, text) {
  clearEmpty();
  const t = el("article", "turn agent");
  t.setAttribute("aria-label", "IdleMesh answer");
  t.dataset.model = model || "";
  const head = el("h2", "turn-head");
  const mark = el("span", "agent-mark", "I"); mark.setAttribute("aria-hidden", "true");
  const ai = el("button", "ai-label", "AI");
  ai.type = "button";
  ai.setAttribute("aria-label", "AI-generated. About this answer");
  ai.addEventListener("click", () => {
    $("about-model").textContent = modelLabel(t.dataset.model) || "This group's model";
    $("about-ai").showModal();
  });
  head.append(mark, "IdleMesh", ai);
  if (model) head.append(el("span", "model-name", modelLabel(model)));
  const body = el("div", "body");
  t.append(head, body, el("div", "turn-foot"));
  render(body, text || "");
  $("messages").append(t);
  return t;
}

function footText(turn, text, kind) {
  const foot = turn.querySelector(".turn-foot");
  foot.replaceChildren();
  if (text) foot.append(el("span", kind || "", text));
  return foot;
}

// A little Markdown, built as DOM nodes: code blocks, inline code, bold and paragraphs.
function render(body, text) {
  const parts = text.split(/```/);
  const nodes = [];
  parts.forEach((part, i) => {
    if (i % 2 === 1) {  // inside a fence; the first line may name the language
      const pre = el("pre"), code = el("code");
      code.textContent = part.replace(/^[\w+-]*\n/, "");
      pre.append(code);
      nodes.push(pre);
      return;
    }
    for (const para of part.split(/\n{2,}/)) {
      if (!para.trim()) continue;
      const p = el("p");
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
    const e = el(tok.startsWith("`") ? "code" : "strong");
    e.textContent = tok.startsWith("`") ? tok.slice(1, -1) : tok.slice(2, -2);
    p.append(e);
    last = m.index + tok.length;
  }
  if (last < text.length) p.append(text.slice(last));
}

function scrollDown(force) {
  const box = $("transcript");
  if (force || box.scrollHeight - box.scrollTop - box.clientHeight < 160) box.scrollTop = box.scrollHeight;
}

function notice(text, ms) {
  const n = $("notice");
  n.textContent = text; n.hidden = !text;
  if (ms) setTimeout(() => { if (n.textContent === text) n.hidden = true; }, ms);
}

// --- The composer -------------------------------------------------------------------------------
function viewJob() { return state.current ? state.jobs.get(state.current.branch_id) : state.starting; }
function isVisible(job) { return job === viewJob(); }

function updateComposer() {
  if (!state.me) return;
  const job = viewJob(), locked = !!job;
  const p = $("prompt");
  p.disabled = locked;
  p.placeholder = locked ? "Waiting for the answer" : "Ask a question";
  $("composer-box").classList.toggle("locked", locked);
  $("send").hidden = locked;
  $("send").disabled = !state.models.length;
  $("stop").hidden = !locked;
  $("stop").disabled = !!(job && job.stopping);
  $("stop").textContent = !job ? "Stop" : job.stopping ? (job.leaving ? "Leaving the queue" : "Stopping")
                         : waiting(job) ? "Leave the queue" : "Stop";
  $("model").disabled = locked;
  $("lock-note").hidden = !locked;
  $("shortcut").hidden = locked;
  $("temporary-row").hidden = state.me.guest || !!state.current;
}

$("composer").addEventListener("submit", (ev) => { ev.preventDefault(); send(); });
$("prompt").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); send(); }
});
$("prompt").addEventListener("input", () => {
  const t = $("prompt"); t.style.height = "auto"; t.style.height = `${t.scrollHeight}px`;
});

function newId() {
  if (crypto.randomUUID) return crypto.randomUUID();  // only on HTTPS or localhost
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}

// --- Asking and following an answer -------------------------------------------------------------
function makeJob(model, prompt) {
  const job = { branch: null, id: null, text: "", model, prompt, phase: "sending", position: null, startPos: null,
                t0: Date.now(), done: false, stopping: false, stopWanted: false, events: null, timer: 0, tick: 0,
                frame: 0, userEl: null };
  job.turn = progressTurn(job);
  job.tick = setInterval(() => showTime(job), 1000);
  showPhase(job);
  return job;
}

function progressTurn(job) {
  const t = agentTurn(job.model, "");
  t.remove();  // the caller places it
  const box = el("div", "progress");
  const head = el("div", "progress-head");
  const st = el("span", "progress-state"); st.setAttribute("role", "status");
  const time = el("span", "progress-time");
  head.append(st, time);
  const bar = el("div", "bar");
  bar.setAttribute("role", "progressbar");
  bar.setAttribute("aria-label", "Progress of your question");
  bar.append(el("div", "bar-fill"));
  // Leaving the queue (Colin, 2026-12-29): someone who sees a long wait can back out of it in one click.
  const leave = el("button", "secondary", "Leave the queue");
  leave.type = "button";
  leave.addEventListener("click", () => stopJob(job));
  const foot = el("div", "progress-foot");
  foot.append(el("div", "progress-detail"), leave);
  box.append(head, bar, foot);
  t.querySelector(".body").after(box);
  return { el: t, body: t.querySelector(".body"), box, st, time, bar, fill: bar.firstChild, leave,
           detail: box.querySelector(".progress-detail") };
}

function elapsed(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s`;
}
function showTime(job) { job.turn.time.textContent = `${elapsed(Date.now() - job.t0)} elapsed`; }

function showPhase(job) {
  const t = job.turn, p = job.position;
  let text, detail = "", fraction = null;
  if (job.stopping) { text = job.leaving ? "Leaving the queue" : "Stopping"; }
  else if (job.phase === "sending") { text = "Sending your question"; }
  else if (job.phase === "queued" && p) {
    job.startPos = Math.max(job.startPos || 0, p);
    fraction = (job.startPos - p + 1) / (job.startPos + 1);
    text = p <= 1 ? "Next in the queue" : `Position ${p} in the queue`;
    detail = p <= 1 ? "Your question starts when a computer is free."
                    : `${p - 1} question${p === 2 ? "" : "s"} ahead of yours.`;
  } else if (job.phase === "queued") { text = "Waiting in the queue"; }
  else if (job.phase === "started") { text = "Preparing the answer"; detail = "A computer has your question."; }
  else if (job.phase === "writing") { text = "Writing the answer"; }
  else if (job.phase === "recovering") {
    text = "Moving to another computer"; detail = "A computer serving your answer left. The answer continues there.";
  }
  if (job.phase === "queued" && !job.stopping) {
    detail += " You can start a new chat while you wait, or leave the queue to cancel this question.";
  }
  t.leave.hidden = !waiting(job) || job.stopping;
  t.st.textContent = text;
  t.detail.textContent = detail.trim();
  t.detail.hidden = !detail.trim();
  t.bar.classList.toggle("indeterminate", fraction === null);
  if (fraction === null) { t.bar.removeAttribute("aria-valuenow"); t.fill.style.width = ""; }
  else {
    const pct = Math.round(fraction * 100);
    t.bar.setAttribute("aria-valuemin", "0"); t.bar.setAttribute("aria-valuemax", "100");
    t.bar.setAttribute("aria-valuenow", String(pct));
    t.fill.style.width = `${pct}%`;
  }
  t.bar.setAttribute("aria-valuetext", text);
  showTime(job);
  if (job.branch) renderSidebar();
  if (isVisible(job)) updateComposer();
}

async function send(retryText) {
  const text = (retryText || $("prompt").value).trim();
  if (!text || viewJob() || !state.models.length || !state.me) return;
  const model = $("model").value;
  $("prompt").value = ""; $("prompt").style.height = "auto";
  const job = makeJob(model, text);
  job.userEl = userTurn(text);
  $("messages").append(job.turn.el);
  if (state.current) { job.branch = state.current.branch_id; state.jobs.set(job.branch, job); }
  else state.starting = job;
  updateComposer();
  scrollDown(true);
  try {
    if (!state.current) {
      const temporary = state.me.guest || $("temporary").checked;
      const c = await api("POST", "/api/v1/conversations",
                          { visibility: "private", title: text.slice(0, 60), temporary });
      const chat = { branch_id: c.branch_id, title: c.title, temporary: c.temporary };
      if (chat.temporary) state.temps.set(chat.branch_id, chat);
      job.branch = chat.branch_id;
      state.jobs.set(job.branch, job);
      if (state.starting === job) {  // still on this chat
        state.starting = null;
        state.current = chat;
        $("chat-title").textContent = chat.title;
      }
    }
    const out = await api("POST", "/api/v1/requests", {
      model, visibility: "private", branch_id: job.branch,
      messages: [{ role: "user", content: text }], client_request_id: newId(),
    });
    job.id = out.request_id;
    job.phase = "queued"; showPhase(job);
    follow(job, out.events_url);
    if (job.stopWanted) cancel(job);  // Stop was pressed while the question was being sent
    if (!chatOf(job.branch).temporary) loadConversations();
  } catch (err) {
    if (state.starting === job) state.starting = null;
    finish(job, describe(err), true);
    if (err.code === "MODEL_UNAVAILABLE" || err.code === "UNKNOWN_MODEL") loadModels();
  }
}

function chatOf(branch) {
  return state.temps.get(branch) || state.saved.find((c) => c.branch_id === branch) ||
         (state.current && state.current.branch_id === branch ? state.current : { branch_id: branch, title: "" });
}

// A chat opened after a reload, or from another tab, is still waiting: follow that question from the start.
function adopt(full) {
  const job = makeJob("", "");
  job.branch = full.branch_id;
  job.id = full.pending_request.request_id;
  job.phase = "queued";
  state.jobs.set(job.branch, job);
  showPhase(job);
  follow(job, full.pending_request.events_url);
  poll(job, false);
  return job;
}

function follow(job, url) {
  job.events = new EventSource(url, { withCredentials: true });
  const on = (type, fn) => job.events.addEventListener(type, (e) => {
    let payload;
    try { payload = JSON.parse(e.data).payload || {}; } catch (err) { return; }  // ignore a bad event
    fn(payload);
  });
  const phase = (ph) => { if (job.phase !== ph) { job.phase = ph; showPhase(job); } };
  on("queued", (p) => { job.phase = "queued"; job.position = p.position ?? null; showPhase(job); });
  on("started", () => phase(job.text ? "writing" : "started"));
  on("token", (p) => {
    job.text += p.text || "";
    phase("writing");
    if (!job.frame) job.frame = requestAnimationFrame(() => {
      job.frame = 0; render(job.turn.body, job.text); if (isVisible(job)) scrollDown();
    });
  });
  on("recovering", () => phase("recovering"));
  on("recovered", () => phase(job.text ? "writing" : "started"));
  on("completed", (p) => finish(job, p.finish_reason === "length" ? "Stopped at the length limit." : ""));
  on("cancelled", () => finish(job, job.text ? "Stopped." : LEFT_QUEUE, false, !job.text));
  on("failed", (p) => finish(job, `${p.message || "The answer failed."}` +
                              (p.reference ? ` (reference ${p.reference})` : ""), true));
  job.events.onerror = () => {
    // The browser reconnects by itself and replays what it missed. A closed stream means the coordinator no
    // longer has it: the status poll finds the outcome.
    if (job.events.readyState === EventSource.CLOSED && !job.done) poll(job, true);
  };
  // The poll refreshes the queue position and keeps the session alive during long waits (S9.5 idle rules).
  job.timer = setInterval(() => poll(job, false), 10000);
}

async function poll(job, streamGone) {
  if (job.done || !job.id) return;
  try {
    const r = await api("GET", `/api/v1/requests/${job.id}`);
    if (job.done) return;
    if (r.status === "queued" && r.position !== undefined && r.position !== job.position) {
      job.position = r.position; showPhase(job);
    }
    const terminal = ["completed", "failed", "cancelled", "expired"].includes(r.status);
    if (terminal && (streamGone || !job.events || job.events.readyState === EventSource.CLOSED)) {
      const full = await api("GET", `/api/v1/conversations/${job.branch}`);  // the stream is gone: use the stored answer
      const last = full.messages.filter((m) => m.role === "assistant").pop();
      if (last) job.text = last.content;
      finish(job, r.status === "completed" ? "" : r.status === "cancelled" ? (job.text ? "Stopped." : LEFT_QUEUE) :
             `The answer failed${r.error_reference ? ` (reference ${r.error_reference})` : ""}.`,
             r.status !== "completed" && r.status !== "cancelled");
    }
  } catch (err) { /* a 401 already shows the sign-in page */ }
}

function stopFollowing(job) {
  job.done = true;
  if (job.frame) cancelAnimationFrame(job.frame);
  if (job.events) job.events.close();
  clearInterval(job.timer); clearInterval(job.tick);
}

function finish(job, text, isError, askAgain) {
  if (job.done) return;
  const visible = isVisible(job);
  stopFollowing(job);
  if (job.branch && state.jobs.get(job.branch) === job) state.jobs.delete(job.branch);
  job.turn.box.remove();
  render(job.turn.body, job.text);
  const foot = footText(job.turn.el, text, isError ? "fail" : text ? "warn" : "");
  if (!job.text && !text) footText(job.turn.el, "The model gave an empty answer.", "fail");
  if ((isError || askAgain) && job.prompt) {
    const again = el("button", "secondary", isError ? "Try again" : "Ask again");
    again.type = "button";
    again.addEventListener("click", () => {
      if (viewJob()) return;
      job.turn.el.remove(); if (job.userEl) job.userEl.remove();
      send(job.prompt);
    });
    foot.append(again);
  }
  renderSidebar();
  if (visible) {
    updateComposer();
    scrollDown();
    $("prompt").focus();
  } else if (job.branch && !isError) {
    notice(`The answer in "${chatOf(job.branch).title}" is ready.`, 8000);
  }
}

function waiting(job) { return job.phase === "sending" || job.phase === "queued"; }

// Stop an answer, or leave the queue before it starts: the coordinator takes the question out of the queue.
function stopJob(job) {
  if (!job || job.done || job.stopping) return;
  job.stopping = true;
  job.leaving = waiting(job);
  showPhase(job);
  if (job.id) cancel(job); else job.stopWanted = true;  // send() cancels as soon as it has the request's ID
}
$("stop").addEventListener("click", () => stopJob(viewJob()));

async function cancel(job) {
  try { await api("POST", `/api/v1/requests/${job.id}/cancel`, {}); }
  catch (err) { job.stopping = false; finish(job, describe(err), true); }
}

// --- Sign out and leaving -----------------------------------------------------------------------
// "Don't save this chat" (S9.5): this tab deletes its unsaved chats when it closes or signs out. The coordinator
// deletes them later anyway (D-26).
function forgetTemporary(opts = {}) {
  if (!state.me || state.me.guest) return [];
  return [...state.temps.keys()].map((bid) => {
    const job = state.jobs.get(bid);
    if (job && job.id) api("POST", `/api/v1/requests/${job.id}/cancel`, {}, opts).catch(() => {});
    return api("DELETE", `/api/v1/conversations/${bid}`, undefined, opts).catch(() => {});
  });
}

$("signout").addEventListener("click", async () => {
  await Promise.all(forgetTemporary({ quiet: true }));
  try { await api("POST", "/api/v1/auth/logout", {}, { quiet: true }); } catch (err) { /* signed out anyway */ }
  signedOut("");
});

window.addEventListener("pagehide", () => {
  // D-26: a guest's chat goes when they leave. keepalive lets the request finish after the tab closes.
  if (!state.me) return;
  if (state.me.guest) api("POST", "/api/v1/auth/logout", {}, { keepalive: true, quiet: true }).catch(() => {});
  else forgetTemporary({ keepalive: true, quiet: true });
});

// --- Joining with an invitation (S9.2) ----------------------------------------------------------
function showCard(id) {
  for (const c of ["signin-form", "join-form", "recovery"]) $(c).hidden = c !== id;
}
$("join-open").addEventListener("click", () => { showCard("join-form"); $("join-code").focus(); });
$("join-back").addEventListener("click", () => { showCard("signin-form"); $("login").focus(); });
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
    $("recovery-done").focus();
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

// --- Confirming a change ------------------------------------------------------------------------
function confirmAction({ title, body, ok }) {
  const d = $("confirm");
  $("confirm-title").textContent = title;
  $("confirm-body").textContent = body;
  $("confirm-ok").textContent = ok;
  return new Promise((resolve) => {
    const done = (yes) => () => { cleanup(); d.close(); resolve(yes); };
    const yes = done(true), no = done(false);
    const onClose = () => { cleanup(); resolve(false); };
    function cleanup() {
      $("confirm-ok").removeEventListener("click", yes);
      $("confirm-cancel").removeEventListener("click", no);
      d.removeEventListener("close", onClose);
    }
    $("confirm-ok").addEventListener("click", yes);
    $("confirm-cancel").addEventListener("click", no);
    d.addEventListener("close", onClose);
    d.showModal();
    $("confirm-cancel").focus();
  });
}

for (const b of document.querySelectorAll("[data-close]")) b.addEventListener("click", () => b.closest("dialog").close());

// --- People, roles and priority (S9.2, administrators) ------------------------------------------
function option(value, label, selected) {
  const o = el("option", "", label);
  o.value = value; o.selected = selected;
  return o;
}

function peopleSaid(text, isError) {
  $("people-error").textContent = isError ? text : "";
  $("people-status").textContent = isError ? "" : text;
}

async function loadPeople() {
  const gid = state.me.group_id;
  try {
    const [{ members }, { levels, roles }] = await Promise.all([
      api("GET", `/api/v1/groups/${gid}/members`), api("GET", `/api/v1/groups/${gid}/priority-levels`)]);
    $("people-count").textContent = `${members.length} ${members.length === 1 ? "person" : "people"} in this group`;
    $("people-list").replaceChildren(...members.map((m) => {
      const tr = el("tr");
      const name = el("td", "", m.display_name);
      name.append(el("span", "login", m.login || ""));
      const change = async (body, sel, previous, what) => {
        try {
          await api("PATCH", `/api/v1/groups/${gid}/members/${m.member_id}`, body);
          peopleSaid(`Saved: ${m.display_name} ${what}. Change it back here at any time.`);
        } catch (err) { peopleSaid(describe(err), true); sel.value = previous; }
        if (m.member_id === state.me.member_id) state.me = await api("GET", "/api/v1/auth/session");
      };
      const role = el("select");
      role.setAttribute("aria-label", `Role of ${m.display_name}`);
      role.append(...roles.map((r) => option(r, r, r === m.role)));
      role.addEventListener("change", () => {
        const was = m.role; m.role = role.value;
        change({ role: role.value }, role, was, `is now ${role.value}`);
      });
      const prio = el("select");
      prio.setAttribute("aria-label", `Priority of ${m.display_name}`);
      prio.append(option("", "none", !m.priority), ...levels.map((l) => option(l, l, l === m.priority)));
      if (m.priority && !levels.includes(m.priority)) prio.append(option(m.priority, `${m.priority} (retired)`, true));
      prio.addEventListener("change", () => {
        const was = m.priority || ""; m.priority = prio.value || null;
        change({ priority: prio.value || null }, prio, was,
               prio.value ? `has priority ${prio.value}` : "has no priority level");
      });
      const tdRole = el("td"); tdRole.append(role);
      const tdPrio = el("td"); tdPrio.append(prio);
      const tdAct = el("td");
      if (m.member_id !== state.me.member_id) {
        const rm = el("button", "secondary", "Remove");
        rm.type = "button";
        rm.setAttribute("aria-label", `Remove ${m.display_name}`);
        rm.addEventListener("click", async () => {
          const yes = await confirmAction({
            title: `Remove ${m.display_name}?`,
            body: "Their sessions and API keys end now, and their waiting questions are cancelled. Their saved " +
                  "chats are not deleted. This cannot be undone; to bring them back, send a new invitation.",
            ok: "Remove",
          });
          if (!yes) return;
          try { await api("DELETE", `/api/v1/groups/${gid}/members/${m.member_id}`); peopleSaid(`Removed ${m.display_name}.`); loadPeople(); }
          catch (err) { peopleSaid(describe(err), true); }
        });
        tdAct.append(rm);
      }
      tr.append(name, tdRole, tdPrio, tdAct);
      return tr;
    }));
  } catch (err) {
    peopleSaid(describe(err), true);
  }
}

$("people-open").addEventListener("click", () => {
  $("invite-new").hidden = true; $("invite-code").textContent = ""; peopleSaid("");
  $("people").showModal(); loadPeople();
});
$("people-close").addEventListener("click", () => $("people").close());
$("invite-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    const out = await api("POST", `/api/v1/groups/${state.me.group_id}/invites`, { role: $("invite-role").value });
    $("invite-code").textContent = out.code;
    $("invite-new").hidden = false;
    peopleSaid("");
  } catch (err) {
    peopleSaid(describe(err), true);
  }
});

async function copyFrom(button, source) {
  try { await navigator.clipboard.writeText($(source).textContent); button.textContent = "Copied"; }
  catch (err) { button.textContent = "Select and copy"; }
  setTimeout(() => { button.textContent = "Copy"; }, 2000);
}
$("invite-copy").addEventListener("click", () => copyFrom($("invite-copy"), "invite-code"));

// --- API keys (S9.6) ----------------------------------------------------------------------------
async function loadKeys() {
  try {
    const list = (await api("GET", "/api/v1/credentials")).credentials;
    if (!list.length) { $("key-list").replaceChildren(el("li", "muted", "No keys yet.")); return; }
    $("key-list").replaceChildren(...list.map((k) => {
      const li = el("li");
      const gone = k.revoked || new Date(k.expires_at) <= new Date();
      const name = el("span", gone ? "gone" : "", `${k.name} · ${k.revoked ? "revoked" : gone ? "expired" :
        "valid until " + new Date(k.expires_at).toLocaleDateString(undefined, { dateStyle: "medium" })}`);
      li.append(name);
      if (!gone) {
        const b = el("button", "secondary", "Revoke");
        b.type = "button";
        b.setAttribute("aria-label", `Revoke ${k.name}`);
        b.addEventListener("click", async () => {
          const yes = await confirmAction({
            title: `Revoke the key "${k.name}"?`,
            body: "Programs that use this key stop working at once. This cannot be undone; make a new key if you " +
                  "need one again.",
            ok: "Revoke",
          });
          if (!yes) return;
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

function clearNewKey() { $("key-secret").textContent = ""; $("key-example").textContent = ""; $("key-new").hidden = true; }

$("keys-open").addEventListener("click", () => {
  clearNewKey(); $("keys-error").textContent = "";
  $("keys").showModal(); loadKeys();
});
$("keys-close").addEventListener("click", () => { clearNewKey(); $("keys").close(); });
$("key-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("keys-error").textContent = "";
  try {
    const out = await api("POST", "/api/v1/credentials",
                          { name: $("key-name").value.trim(), expires_days: Number($("key-days").value) || 30 });
    $("key-name").value = "";
    $("key-secret").textContent = out.secret;
    $("key-example").textContent =
      `curl ${location.origin}/v1/chat/completions \\\n` +
      `  -H "Authorization: Bearer ${out.secret}" \\\n` +
      `  -H "Content-Type: application/json" \\\n` +
      `  -d '{"model": "group-default", "messages": [{"role": "user", "content": "Hello"}]}'`;
    $("key-new").hidden = false;
    loadKeys();
  } catch (err) {
    $("keys-error").textContent = describe(err);
  }
});
$("key-copy").addEventListener("click", () => copyFrom($("key-copy"), "key-secret"));

// --- Phones: the chat list is a drawer ----------------------------------------------------------
function openSidebar() {
  $("sidebar").classList.add("open");
  $("scrim").hidden = false;
  $("menu").setAttribute("aria-expanded", "true");
  ($("conversations").querySelector("[aria-current]") || $("new-chat")).focus();
}
function closeSidebar() {
  if (!$("sidebar").classList.contains("open")) return;
  $("sidebar").classList.remove("open");
  $("scrim").hidden = true;
  $("menu").setAttribute("aria-expanded", "false");
}
$("menu").addEventListener("click", () => ($("sidebar").classList.contains("open") ? closeSidebar() : openSidebar()));
$("scrim").addEventListener("click", closeSidebar);
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && $("sidebar").classList.contains("open")) { closeSidebar(); $("menu").focus(); }
});

start();
