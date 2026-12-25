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
  if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
  return response.json();
}

// ---- left column -------------------------------------------------------------

async function loadTickets() {
  const list = $("#ticket-list");
  try {
    const tickets = await api("/api/tickets");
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
    $("#ticket-count").textContent = `${tickets.length} ticket${tickets.length === 1 ? "" : "s"}`;

    const fromHash = Number((location.hash.match(/^#ticket-(\d+)$/) || [])[1]);
    if (fromHash && tickets.some((t) => t.id === fromHash)) selectTicket(fromHash);
  } catch (err) {
    list.replaceChildren(el("li", { class: "empty error", text: `Could not load tickets (${err.message}).` }));
  }
}

function markSelected(id) {
  for (const button of document.querySelectorAll(".ticket-item")) {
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

loadTickets();
