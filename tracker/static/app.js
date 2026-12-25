"use strict";

// All data is inserted with textContent: email content is untrusted.

const STATE_LABELS = {
  waiting: "Waiting",
  action_needed: "Action needed",
  rejected: "Rejected",
};

const $ = (sel) => document.querySelector(sel);
let selectedId = null;

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children) {
    if (child !== null && child !== undefined) node.append(child);
  }
  return node;
}

function badge(state) {
  return el("span", { class: `badge ${state || "none"}`, text: STATE_LABELS[state] || "No updates" });
}

function formatDate(iso) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function formatAge(days) {
  if (days === 0) return "today";
  return days === 1 ? "1 day" : `${days} days`;
}

function senderText(name, address) {
  if (name && address) return `${name} <${address}>`;
  return name || address || "—";
}

function gmailLink(url) {
  if (!url) return null;
  return el("a", { class: "gmail-link", href: url, target: "_blank", rel: "noopener noreferrer", text: "Open in Gmail ↗" });
}

async function api(path) {
  const response = await fetch(path);
  if (!response.ok) {
    const error = new Error(`${response.status} ${response.statusText}`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

// ---- sorting -----------------------------------------------------------------
// Options come from the server (SORTS in tracker/web.py): a dropdown picks the
// sort, a toggle flips its direction. Sorting is optional: if anything about it
// fails, the list still loads in the server's default order.

const SORT_STORAGE_KEY = "tracker.sort";
const ORDER_STORAGE_KEY = "tracker.order";
const sorting = { options: [], order: "" }; // order: "asc" | "desc" | "" (server default)

const store = {
  get(key) { try { return localStorage.getItem(key); } catch { return null; } },
  set(key, value) { try { localStorage.setItem(key, value); } catch { /* storage blocked */ } },
  remove(key) { try { localStorage.removeItem(key); } catch { /* storage blocked */ } },
};

function currentSort() {
  const select = $("#sort");
  return select && !select.disabled ? select.value : "";
}

function currentOption() {
  return sorting.options.find((o) => o.key === currentSort()) || null;
}

const isOrder = (value) => value === "asc" || value === "desc";

function defaultOrder() {
  const order = currentOption()?.default_order;
  return isOrder(order) ? order : "desc";
}

// The toggle is always visible; it is only disabled when sorting is unavailable.
function renderOrderToggle() {
  const toggle = $("#sort-order");
  if (!toggle) return;
  if (!currentSort()) {
    toggle.disabled = true;
    toggle.textContent = "↓ Default order";
    toggle.title = "Sorting is unavailable";
    return;
  }
  const option = currentOption() || {};
  const ascLabel = option.asc_label || "Ascending";
  const descLabel = option.desc_label || "Descending";
  const asc = sorting.order === "asc";
  toggle.disabled = false;
  toggle.textContent = `${asc ? "↑" : "↓"} ${asc ? ascLabel : descLabel}`;
  toggle.title = `Switch to: ${asc ? descLabel : ascLabel}`;
}

async function loadSorts() {
  const select = $("#sort");
  if (!select) { renderOrderToggle(); return; } // page without a sort dropdown
  try {
    const { default: fallback, options } = await api("/api/sorts");
    sorting.options = options;
    select.replaceChildren(...options.map((o) => el("option", { value: o.key, text: o.label })));
    const saved = store.get(SORT_STORAGE_KEY);
    select.value = options.some((o) => o.key === saved) ? saved : fallback;
    const savedOrder = store.get(ORDER_STORAGE_KEY);
    sorting.order = isOrder(savedOrder) ? savedOrder : defaultOrder();
  } catch {
    select.disabled = true;
    renderOrderToggle();
    return;
  }
  renderOrderToggle();

  select.addEventListener("change", () => {
    sorting.order = defaultOrder(); // each sort starts in its natural direction
    store.set(SORT_STORAGE_KEY, select.value);
    store.set(ORDER_STORAGE_KEY, sorting.order);
    renderOrderToggle();
    loadTickets();
  });
  $("#sort-order")?.addEventListener("click", () => {
    sorting.order = sorting.order === "asc" ? "desc" : "asc";
    store.set(ORDER_STORAGE_KEY, sorting.order);
    renderOrderToggle();
    loadTickets();
  });
}

async function fetchTickets() {
  const sort = currentSort();
  if (!sort) return api("/api/tickets");
  const params = new URLSearchParams({ sort });
  if (sorting.order) params.set("order", sorting.order);
  try {
    return await api(`/api/tickets?${params}`);
  } catch (err) {
    if (err.status !== 400) throw err;
    // Unknown sort or order (e.g. a stale saved choice): forget it, use the default order.
    store.remove(SORT_STORAGE_KEY);
    store.remove(ORDER_STORAGE_KEY);
    return api("/api/tickets");
  }
}

// ---- left column -------------------------------------------------------------

async function loadTickets() {
  const list = $("#ticket-list");
  try {
    const tickets = await fetchTickets();
    list.replaceChildren(...tickets.map((t) => el("li", {},
      el("button", {
        type: "button",
        class: `ticket-item state-${t.state || "none"}`,
        "data-id": t.id,
        title: `${t.company || "Unknown company"} — ${t.title || "Untitled role"}`,
        onclick: () => selectTicket(t.id),
      },
        el("div", { class: "row" },
          el("span", { class: "company", text: t.company || "Unknown company" }),
          badge(t.state),
        ),
        el("span", { class: "title", text: t.title || "Untitled role" }),
      ),
    )));
    $("#list-empty").hidden = tickets.length > 0;
    setCount("tickets", plural(tickets.length, "ticket"));

    if (selectedId !== null) {
      markSelected(selectedId); // re-sorted: keep the current selection
    } else {
      const fromHash = Number((location.hash.match(/^#ticket-(\d+)$/) || [])[1]);
      if (fromHash && tickets.some((t) => t.id === fromHash)) selectTicket(fromHash);
    }
  } catch (err) {
    list.replaceChildren(el("li", { class: "empty error", text: `Could not load tickets (${err.message}).` }));
  }
}

function markSelected(id) {
  for (const button of document.querySelectorAll("#ticket-list .ticket-item")) {
    button.setAttribute("aria-current", String(Number(button.dataset.id) === id));
  }
}

// ---- right column ------------------------------------------------------------

async function selectTicket(id) {
  selectedId = id;
  markSelected(id);
  history.replaceState(null, "", `#ticket-${id}`);
  const pane = $("#detail");
  try {
    const t = await api(`/api/tickets/${id}`);
    if (selectedId !== id) return; // a different ticket was clicked meanwhile
    const latest = t.latest_email;
    pane.replaceChildren(
      el("div", { class: "detail-head" },
        el("h2", { text: t.company || "Unknown company" }),
        badge(t.state),
        t.state === "action_needed" ? handledButton(t.id) : null,
      ),
      el("p", { class: "detail-title", text: t.title || "Untitled role" }),
      el("dl", { class: "facts" },
        el("dt", { text: "Company" }), el("dd", { text: t.company || "—" }),
        el("dt", { text: "Title" }), el("dd", { text: t.title || "—" }),
        el("dt", { text: "State" }), el("dd", {}, badge(t.state)),
        el("dt", { text: "Age" }), el("dd", { text: formatAge(t.age_days) }),
        el("dt", { text: "Created" }), el("dd", { text: formatDate(t.first_created_utc) }),
        el("dt", { text: "Last updated" }), el("dd", { text: formatDate(t.last_updated_utc) }),
        el("dt", { text: "Latest sender" }),
        el("dd", { text: latest ? senderText(latest.sender_name, latest.sender_address) : "—" }),
        el("dt", { text: "Latest subject" }),
        el("dd", {}, latest ? latest.subject || "(no subject)" : "—", latest ? " " : null, latest ? gmailLink(latest.gmail_url) : null),
      ),
      el("div", { class: "boxes" },
        box("Update log", null, "log-body"),
        box("Emails", String(t.email_count), "emails-body"),
      ),
    );
    loadLog(id);
    loadEmails(id);
  } catch (err) {
    pane.replaceChildren(el("p", { class: "empty error", text: `Could not load ticket (${err.message}).` }));
  }
}

// "Handled action": logs a user update back to waiting, then refreshes the views.
function handledButton(id) {
  const status = el("span", { class: "error handled-error" });
  const button = el("button", {
    type: "button",
    class: "handled-btn",
    text: "Handled action",
    onclick: () => markHandled(id, button, status),
  });
  return el("div", { class: "handled" }, status, button);
}

async function markHandled(id, button, status) {
  button.disabled = true;
  button.textContent = "Saving…";
  status.textContent = "";
  try {
    const response = await fetch(`/api/tickets/${id}/handled`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    if (!response.ok) {
      const error = new Error(`${response.status} ${response.statusText}`);
      error.status = response.status;
      throw error;
    }
  } catch (err) {
    button.disabled = false;
    button.textContent = "Handled action";
    // 404/405: the page and app.js are newer than the running Python process
    // (static files are read from disk, routes are not). Say so plainly.
    status.textContent = err.status === 404 || err.status === 405
      ? `Could not save: the server is out of date (${err.message}). Restart tracker.web and reload the page.`
      : `Could not save (${err.message}).`;
    return;
  }
  loadTickets();
  if (selectedId === id) selectTicket(id);
}

function box(title, count, bodyId) {
  return el("section", { class: "box" },
    el("header", { class: "box-head" },
      el("h3", { text: title }),
      count === null ? null : el("span", { class: "muted", text: count }),
    ),
    el("div", { class: "box-body", id: bodyId }, el("p", { class: "muted", text: "Loading…" })),
  );
}

// ---- update log + emails boxes ----------------------------------------------

function describe(entry) {
  if (entry.kind === "created") return "Ticket created";
  return `State → ${STATE_LABELS[entry.state] || entry.state}`;
}

function via(entry) {
  if (entry.cause === "user") return "Changed by you";
  if (entry.cause === "email") {
    const subject = entry.subject ? `: ${entry.subject}` : "";
    return `Email from ${entry.sender || "unknown sender"}${subject}`;
  }
  return null;
}

// Each loader fills its box only if that ticket is still the selected one.
async function loadLog(id) {
  let content;
  try {
    const entries = await api(`/api/tickets/${id}/log`);
    content = el("ol", { class: "timeline" }, ...entries.map((entry) => el("li", {},
      el("time", { class: "when", datetime: entry.date_utc, text: formatDate(entry.date_utc) }),
      el("div", { class: "what" },
        el("strong", { text: describe(entry) }),
        via(entry) ? el("span", { class: "via", text: via(entry) }) : null,
        gmailLink(entry.gmail_url),
      ),
    )));
  } catch (err) {
    content = el("p", { class: "error", text: `Could not load the log (${err.message}).` });
  }
  const body = $("#log-body");
  if (selectedId === id && body) body.replaceChildren(content);
}

async function loadEmails(id) {
  let content;
  try {
    const emails = await api(`/api/tickets/${id}/emails`);
    content = emails.length === 0
      ? [el("p", { class: "muted", text: "No emails linked to this ticket." })]
      : emails.map((e) => el("article", { class: "email-card" },
        el("div", { class: "meta", text: formatDate(e.date_utc) }),
        el("div", { class: "subject", text: e.subject || "(no subject)" }),
        el("div", { class: "meta", text: senderText(e.sender_name, e.sender_address) }),
        gmailLink(e.gmail_url),
        el("details", {},
          el("summary", { text: "Show message" }),
          el("pre", { text: e.text || "(empty)" }),
        ),
      ));
  } catch (err) {
    content = [el("p", { class: "error", text: `Could not load emails (${err.message}).` })];
  }
  const body = $("#emails-body");
  if (selectedId === id && body) body.replaceChildren(...content);
}

// ---- tabs ----------------------------------------------------------------------
// Three views share the ribbon: tickets, the error log and manual review. The
// sort controls only apply to tickets, so they are hidden on the other tabs.

const VIEWS = ["tickets", "errors", "review"];
const VIEW_STORAGE_KEY = "tracker.view";
const counts = { tickets: "", errors: "", review: "" }; // topbar text per view
let currentView = "tickets";

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

function setCount(view, text) {
  counts[view] = text;
  if (view === currentView) $("#ticket-count").textContent = text;
}

function showView(view) {
  if (!VIEWS.includes(view)) view = "tickets";
  currentView = view;
  for (const name of VIEWS) $(`#view-${name}`).hidden = name !== view;
  for (const tab of document.querySelectorAll(".tab")) {
    tab.setAttribute("aria-selected", String(tab.dataset.view === view));
  }
  $(".sort-controls").hidden = view !== "tickets";
  $("#ticket-count").textContent = counts[view];
  store.set(VIEW_STORAGE_KEY, view);
  if (view === "errors") loadErrors();
}

for (const tab of document.querySelectorAll(".tab")) {
  tab.addEventListener("click", () => showView(tab.dataset.view));
}

// ---- error log -----------------------------------------------------------------

const KIND_LABELS = { process: "Email processing", scrape: "Scrape run" };
let selectedError = null; // "kind-id"

const errorKey = (kind, id) => `${kind}-${id}`;
const firstLine = (text) => (text || "").split("\n")[0];

function kindBadge(kind) {
  return el("span", { class: "badge kind", text: KIND_LABELS[kind] || kind });
}

function auditBadge(audited) {
  if (audited === null || audited === undefined) return null;
  return el("span", { class: `badge ${audited ? "audited" : "unaudited"}`, text: audited ? "Audited" : "Not audited" });
}

async function loadErrors() {
  const list = $("#error-list");
  try {
    const errors = await api("/api/errors");
    list.replaceChildren(...errors.map((e) => el("li", {},
      el("button", {
        type: "button",
        class: `ticket-item ${e.audited ? "state-audited" : "state-error"}`,
        "data-key": errorKey(e.kind, e.id),
        title: e.error_message || "",
        onclick: () => selectError(e.kind, e.id),
      },
        el("div", { class: "row" },
          el("span", { class: "company", text: e.error_type || "Error" }),
          kindBadge(e.kind),
        ),
        el("span", { class: "title", text: `${formatDate(e.date_utc)} · ${firstLine(e.error_message)}` }),
      ),
    )));
    $("#error-list-empty").hidden = errors.length > 0;
    setCount("errors", plural(errors.length, "error"));
    if (selectedError) markSelectedError(selectedError);
  } catch (err) {
    list.replaceChildren(el("li", { class: "empty error", text: `Could not load errors (${err.message}).` }));
  }
}

function markSelectedError(key) {
  for (const button of document.querySelectorAll("#error-list .ticket-item")) {
    button.setAttribute("aria-current", String(button.dataset.key === key));
  }
}

function fact(label, value) {
  return [el("dt", { text: label }), el("dd", {}, value ?? "—")];
}

function textBox(title, text) {
  return el("section", { class: "box" },
    el("header", { class: "box-head" }, el("h3", { text: title })),
    el("div", { class: "box-body" }, el("pre", { class: "code", text: text })),
  );
}

function openTicket(id) {
  showView("tickets");
  selectTicket(id);
}

function processFacts(e) {
  const email = e.email;
  return [
    ...fact("Kind", KIND_LABELS.process),
    ...fact("Status", auditBadge(e.audited)),
    ...fact("Occurred", formatDate(e.occurred_at_utc)),
    ...fact("Error type", e.error_type || "—"),
    ...fact("Message id", e.message_id),
    ...fact("Email", email
      ? el("span", {}, email.subject || "(no subject)", " ", gmailLink(e.gmail_url))
      : el("span", {}, "Not stored ", gmailLink(e.gmail_url))),
    ...fact("Sender", email ? email.sender || "—" : "—"),
    ...fact("Email date", email ? formatDate(email.date_utc) : "—"),
    ...fact("Ticket", email && email.ticket_id !== null
      ? el("button", { type: "button", class: "link-btn", text: `Open ticket #${email.ticket_id}`, onclick: () => openTicket(email.ticket_id) })
      : "—"),
    ...fact("Scrape run", e.scrape_run
      ? `#${e.scrape_run.id} · ${formatDate(e.scrape_run.started_at_utc)}${e.scrape_run.succeeded ? "" : " (failed)"}`
      : "—"),
  ];
}

function scrapeFacts(e) {
  return [
    ...fact("Kind", KIND_LABELS.scrape),
    ...fact("Run", `#${e.id}`),
    ...fact("Started", formatDate(e.started_at_utc)),
    ...fact("Finished", formatDate(e.finished_at_utc)),
    ...fact("Duration", `${(e.duration_ms / 1000).toFixed(1)} s`),
    ...fact("Error type", e.error_type || "—"),
    ...fact("Account", e.account_email || "—"),
    ...fact("Start history id", e.start_history_id === null ? "—" : String(e.start_history_id)),
    ...fact("Latest history id", e.latest_history_id === null ? "—" : String(e.latest_history_id)),
    ...fact("Mails scraped", String(e.mails_scraped)),
    ...fact("Processing errors", String(e.process_error_count)),
  ];
}

async function selectError(kind, id) {
  const key = errorKey(kind, id);
  selectedError = key;
  markSelectedError(key);
  const pane = $("#error-detail");
  try {
    const e = await api(`/api/errors/${kind}/${id}`);
    if (selectedError !== key) return; // a different error was clicked meanwhile
    pane.replaceChildren(
      el("div", { class: "detail-head" },
        el("h2", { text: e.error_type || "Error" }),
        kindBadge(kind),
        auditBadge(kind === "process" ? e.audited : null),
      ),
      el("p", { class: "detail-title", text: firstLine(e.error_message) }),
      el("dl", { class: "facts" }, ...(kind === "process" ? processFacts(e) : scrapeFacts(e))),
      el("div", { class: "error-boxes" },
        textBox("Error message", e.error_message || "(empty)"),
        kind === "process" ? textBox("Traceback", e.traceback || "No traceback recorded.") : null,
      ),
    );
  } catch (err) {
    pane.replaceChildren(el("p", { class: "empty error", text: `Could not load error (${err.message}).` }));
  }
}

// ---- start -----------------------------------------------------------------------

// A #ticket-N link opens the tickets view; otherwise restore the last tab.
showView(/^#ticket-\d+$/.test(location.hash) ? "tickets" : store.get(VIEW_STORAGE_KEY) || "tickets");

// Sorting never blocks the list: tickets load even if loadSorts fails.
loadSorts().catch(() => {}).finally(loadTickets);
