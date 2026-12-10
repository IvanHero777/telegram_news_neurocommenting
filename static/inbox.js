"use strict";

const inboxState = {
  active: null, kind: "people", source: "all", query: "", listToken: 0, threadToken: 0, messages: [], drafts: new Map(),
  requestKeys: new Map(), pending: new Set(), more: false, loading: false, timer: null, listStamp: "",
};
const replyStates = {sending: "Отправляется", sent: "Отправлено", failed: "Не отправлено", uncertain: "Доставка не подтверждена"};
const inboxClock = new Intl.DateTimeFormat("ru-RU", {timeZone: "Europe/Moscow", hour: "2-digit", minute: "2-digit"});
const inboxDay = new Intl.DateTimeFormat("ru-RU", {timeZone: "Europe/Moscow", day: "numeric", month: "long", year: "numeric"});

function inboxView() {
  return heading("Мессенджер", "Входящие и ответы от имени подключённых Telegram-аккаунтов.",
    '<button class="btn primary" type="button" data-inbox-action="connect">Аккаунты</button>') + `
    <div class="inbox-grid card" id="inbox-grid">
      <section class="inbox-sidebar" aria-label="Диалоги">
        <div class="inbox-search">
          <div class="actions" role="group" aria-label="Тип переписки">
            <button class="btn small" data-inbox-kind="people" type="button">С людьми</button>
            <button class="btn small" data-inbox-kind="dialogues" type="button">Между аккаунтами</button>
          </div>
          <div id="inbox-source-filter"><label>Получатель<select id="inbox-source"></select></label></div>
          <label>Диалоги<input id="inbox-query" type="search" maxlength="120" placeholder="Имя или @username" value="${e(inboxState.query)}"></label></div>
        <div id="inbox-list" class="inbox-list"><p class="empty">Загружаем диалоги…</p></div>
      </section>
      <section id="inbox-chat" class="inbox-chat" aria-label="Переписка"></section>
    </div>`;
}

function inboxMounted() {
  return state.view === "messenger" && Boolean($("inbox-grid"));
}

function initials(name) {
  return name.trim().split(/\s+/).slice(0, 2).map((part) => Array.from(part)[0]).join("").toUpperCase() || "?";
}

function senderAccountName(accountId) {
  if (accountId === "bot") return "@for_one_click_bot";
  const account = (state.data.accounts || []).find((item) => item.id === accountId);
  return account ? account.name + (account.username ? " · @" + account.username : "") : "Аккаунт " + accountId;
}

function syncInboxSources() {
  const select = $("inbox-source");
  if (!select) return;
  const automated = inboxState.kind === "dialogues";
  $("inbox-source-filter").hidden = automated;
  for (const button of $("inbox-grid").querySelectorAll("[data-inbox-kind]")) {
    const selected = button.dataset.inboxKind === inboxState.kind;
    button.classList.toggle("primary", selected);
    button.setAttribute("aria-pressed", String(selected));
  }
  const accounts = state.data.accounts || [];
  const statuses = {ready: "в сети", connecting: "подключается", waiting: "ожидает", error: "ошибка"};
  const html = option("all", "Все аккаунты и бот", inboxState.source) +
    option("accounts", "Все аккаунты", inboxState.source) +
    accounts.map((item) => option(item.id, senderAccountName(item.id) + " · " + (statuses[item.status] || "ожидает"), inboxState.source)).join("") +
    option("bot", "Диалоги бота", inboxState.source);
  const stamp = JSON.stringify([accounts, inboxState.source]);
  if (select.dataset.stamp !== stamp) {
    select.innerHTML = html;
    select.dataset.stamp = stamp;
  }
}

function renderAccounts(config) {
  $("inbox-account-rows").innerHTML = config.accounts.map((account) => `<div class="item">
    <div><b>${e(account.name)}</b>${account.username ? `<span class="secondary">${e("@" + account.username)}</span>` : ""}</div>
    ${badge(account.status === "ready" ? "Подключён" : account.detail || "Ожидает подключения", account.status === "ready" ? "good" : "wait")}
  </div>`).join("") || '<p class="muted">Подключённых аккаунтов пока нет.</p>';
}

async function refreshConnectedAccounts() {
  const dialog = $("inbox-connect");
  if (!dialog.open) return;
  const config = await request("accounts");
  if (!dialog.open) return;
  state.data.accounts = config.accounts;
  syncInboxSources();
  const stamp = JSON.stringify(config);
  if (dialog.dataset.stamp !== stamp) {
    dialog.dataset.stamp = stamp;
    renderAccounts(config);
  }
}

async function showInboxConnect() {
  const config = await request("accounts");
  $("inbox-connect-content").innerHTML = `<div class="dialog-head"><h2 id="connect-heading">Аккаунты</h2>
    <button class="btn small" type="button" data-inbox-action="close-connect">Закрыть</button></div>
    <div class="dialog-body">
      <section class="card"><h3>Подключённые аккаунты</h3><div id="inbox-account-rows"></div></section>
      ${config.connect_command ? `<div class="card stack"><label>Команда для подключения своего аккаунта
        <input id="inbox-connect-command" readonly value="${e(config.connect_command)}"></label>
        <button class="btn" type="button" data-inbox-action="copy-connect">Копировать команду</button></div>` : ""}
    </div>`;
  renderAccounts(config);
  $("inbox-connect").dataset.stamp = JSON.stringify(config);
  $("inbox-connect").showModal();
}

async function refreshInboxList() {
  if (!inboxMounted()) return;
  const token = ++inboxState.listToken;
  const automated = inboxState.kind === "dialogues";
  const route = automated ? "dialogue-inbox" : "inbox";
  const params = new URLSearchParams({q: inboxState.query});
  if (!automated) params.set("source", inboxState.source);
  const threads = await request(route + "?" + params);
  if (!inboxMounted() || token !== inboxState.listToken) return;
  const stamp = JSON.stringify([threads, inboxState.active, inboxState.kind, inboxState.source, state.data.accounts?.length]);
  if (stamp === inboxState.listStamp) return;
  inboxState.listStamp = stamp;
  const list = $("inbox-list");
  const scroll = list.scrollTop;
  list.innerHTML = threads.length ? threads.map((thread) => `
    <button class="thread-row" data-inbox-chat="${thread.chat_id}" type="button"
        aria-pressed="${String(thread.chat_id) === inboxState.active}">
      <span class="inbox-avatar">${e(initials(thread.name))}</span>
      <span class="thread-copy"><b>${e(thread.name)}</b><span>${e(thread.preview || "Диалог")}</span>
        <span class="thread-account">${e(automated ? "Переписка аккаунтов" : senderAccountName(thread.account_id))}</span></span>
      ${thread.unread ? `<span class="unread" aria-label="Непрочитано ${thread.unread}">${fmt(thread.unread)}</span>` : ""}
    </button>`).join("") : `<p class="empty">${inboxState.query ? "Диалоги не найдены." : automated ? "Здесь появится переписка после первой подтверждённой отправки." : inboxState.source === "bot" ?
      "Здесь появятся личные сообщения боту." : inboxState.source === "all" ?
      "Здесь появятся личные сообщения аккаунтам и боту." : !(state.data.accounts || []).length ?
      "Подключи аккаунт, чтобы получать его входящие." : "Здесь появятся люди, которые напишут выбранным аккаунтам."}</p>`;
  list.scrollTop = scroll;
}

function drawInboxShell() {
  $("inbox-grid").classList.toggle("has-chat", Boolean(inboxState.active));
  const chat = $("inbox-chat");
  const automated = inboxState.kind === "dialogues";
  if (!inboxState.active) {
    chat.innerHTML = `<div class="inbox-placeholder"><span class="message-symbol" aria-hidden="true"></span>
      <h2>Выбери диалог</h2><p class="muted">${automated ? "Здесь можно читать сообщения между аккаунтами." : "Ответы придут собеседнику в Telegram."}</p></div>`;
    return;
  }
  chat.innerHTML = `<div class="inbox-chat-head">
      <button class="btn small inbox-back" type="button" data-inbox-action="back">‹ Диалоги</button>
      <span class="inbox-avatar" id="inbox-avatar" aria-hidden="true">…</span>
      <div class="thread-heading"><h2 id="inbox-name">Переписка</h2><span id="inbox-username" class="secondary"></span><span id="inbox-sender-account" class="secondary"></span></div>
    </div>
    <div class="inbox-messages" id="inbox-messages" aria-live="polite" aria-relevant="additions"></div>
    ${automated ? "" : `<form id="inbox-reply" class="inbox-compose">
      <label>Ответ<textarea id="inbox-draft" name="body" rows="2" maxlength="4096" required placeholder="Напиши сообщение">${e(inboxState.drafts.get(inboxState.active) || "")}</textarea></label>
      <button class="btn primary" type="submit" disabled>Отправить</button>
    </form>`}`;
}

function drawInboxMessages(scrollMode) {
  const box = $("inbox-messages");
  const oldTop = box.scrollTop;
  const oldHeight = box.scrollHeight;
  const nearBottom = oldHeight - oldTop - box.clientHeight < 80;
  let previousDay = "";
  const bubbles = inboxState.messages.map((message) => {
    const date = message.happened_at == null ? null : new Date(message.happened_at * 1000);
    const day = date ? inboxDay.format(date) : inboxDay.format(new Date(message.day + "T12:00:00+03:00"));
    const marker = day !== previousDay ? `<div class="inbox-day">${e(day)}</div>` : "";
    previousDay = day;
    const meta = replyStates[message.state] || "";
    return marker + `<div class="message-row ${message.direction === "out" ? "out" : "in"}">
      <article class="message-bubble ${message.state === "failed" || message.state === "uncertain" ? "delivery-error" : ""}">
        ${message.kind ? `<b class="message-kind">${e(message.kind)}</b>` : ""}
        ${message.body ? `<p class="message-body">${e(message.body)}</p>` : ""}
        <div class="message-meta">${date ? `<time datetime="${date.toISOString()}">${inboxClock.format(date)}</time>` : ""}
          ${meta ? `<span>${e(meta)}</span>` : ""}</div>
        ${message.error ? `<p class="message-error">${e(message.error)}</p>` : ""}
      </article>
    </div>`;
  }).join("");
  box.innerHTML = (inboxState.more ? '<button type="button" class="btn small inbox-older" data-inbox-action="older">Ранние сообщения</button>' : "") + bubbles;
  if (scrollMode === "older") box.scrollTop = oldTop + box.scrollHeight - oldHeight;
  else if (scrollMode === "bottom" || nearBottom) box.scrollTop = box.scrollHeight;
  else box.scrollTop = oldTop;
}

async function loadInboxHistory({before = null, bottom = false} = {}) {
  const id = inboxState.active;
  if (!id || !inboxMounted()) return;
  const token = ++inboxState.threadToken;
  const suffix = before ? "?before=" + encodeURIComponent(before) : "";
  const automated = inboxState.kind === "dialogues";
  const view = await request((automated ? "dialogue-inbox/" : "inbox/") + id + suffix);
  if (!inboxMounted() || id !== inboxState.active || token !== inboxState.threadToken) return;
  $("inbox-name").textContent = view.dialog.name;
  $("inbox-username").textContent = view.dialog.username ? "@" + view.dialog.username : "";
  $("inbox-sender-account").textContent = automated ? "Автоматический диалог · просмотр" : "Ответ от " + senderAccountName(view.dialog.account_id);
  $("inbox-avatar").textContent = initials(view.dialog.name);
  const previous = inboxState.messages;
  const combined = new Map(previous.map((message) => [message.id, message]));
  for (const message of view.messages) combined.set(message.id, message);
  const next = [...combined.values()].sort((a, b) => a.id - b.id);
  const more = before || !previous.length ? view.has_more : inboxState.more;
  if (bottom || more !== inboxState.more || JSON.stringify(next) !== JSON.stringify(previous)) {
    inboxState.messages = next;
    inboxState.more = more;
    drawInboxMessages(before ? "older" : bottom ? "bottom" : "");
  }
  if (automated) return;
  $("inbox-reply").querySelector("button").disabled = inboxState.pending.has(id);
  if (!before && !document.hidden) {
    const last = view.messages.at(-1)?.id || 0;
    if (last > view.dialog.read_through && view.messages.some((message) => message.direction === "in" && message.id > view.dialog.read_through)) {
      await request("inbox/" + id + "/read", {through: last});
      await refreshInboxList();
    }
  }
}

async function openInboxDialog(id) {
  inboxState.active = id;
  inboxState.threadToken += 1;
  inboxState.messages = [];
  inboxState.more = false;
  drawInboxShell();
  await Promise.all([refreshInboxList(), loadInboxHistory({bottom: true})]);
}

async function mountInbox() {
  inboxState.listStamp = "";
  syncInboxSources();
  await openInboxDialog(inboxState.active);
}

async function refreshInbox() {
  if (!inboxMounted() || document.hidden || inboxState.loading) return;
  inboxState.loading = true;
  try {
    await refreshInboxList();
    await loadInboxHistory();
  } finally {
    inboxState.loading = false;
  }
}

document.addEventListener("click", (event) => {
  const kind = event.target.closest("[data-inbox-kind]");
  if (kind && inboxMounted()) {
    if (kind.dataset.inboxKind === inboxState.kind) return;
    inboxState.kind = kind.dataset.inboxKind;
    inboxState.query = "";
    $("inbox-query").value = "";
    clearTimeout(inboxState.timer);
    syncInboxSources();
    reloadInboxSelection();
    return;
  }
  const thread = event.target.closest("[data-inbox-chat]");
  if (thread && inboxMounted()) {
    perform(null, () => openInboxDialog(thread.dataset.inboxChat));
    return;
  }
  const action = event.target.closest("[data-inbox-action]");
  if (!action || !inboxMounted()) return;
  if (action.dataset.inboxAction === "connect") perform(action, showInboxConnect);
  if (action.dataset.inboxAction === "close-connect") $("inbox-connect").close();
  if (action.dataset.inboxAction === "copy-connect") {
    perform(action, async () => {
      await navigator.clipboard.writeText($("inbox-connect-command").value);
      notice("Команда скопирована.");
    });
  }
  if (action.dataset.inboxAction === "back") perform(null, () => openInboxDialog(null));
  if (action.dataset.inboxAction === "older") {
    perform(action, () => loadInboxHistory({before: inboxState.messages[0]?.id}));
  }
});

function reloadInboxSelection() {
  inboxState.listStamp = "";
  $("inbox-list").innerHTML = '<p class="empty">Загружаем диалоги…</p>';
  perform(null, () => openInboxDialog(null));
}

document.addEventListener("change", (event) => {
  if (event.target.id === "inbox-source") {
    inboxState.source = event.target.value;
    reloadInboxSelection();
  }
});

document.addEventListener("input", (event) => {
  if (event.target.id === "inbox-query") {
    inboxState.query = event.target.value;
    clearTimeout(inboxState.timer);
    inboxState.timer = setTimeout(() => refreshInboxList().catch((error) => notice(error.message, true)), 220);
  }
  if (event.target.id === "inbox-draft" && inboxState.active) {
    inboxState.drafts.set(inboxState.active, event.target.value);
  }
});

document.addEventListener("submit", (event) => {
  if (event.target.id !== "inbox-reply" || !inboxState.active) return;
  event.preventDefault();
  const id = inboxState.active;
  if (inboxState.pending.has(id)) return;
  const text = $("inbox-draft").value.trim();
  if (!text) return;
  const saved = inboxState.requestKeys.get(id);
  const key = saved?.text === text ? saved.key : crypto.randomUUID();
  inboxState.requestKeys.set(id, {text, key});
  inboxState.pending.add(id);
  const button = event.target.querySelector("button");
  button.disabled = true;
  button.textContent = "Отправляем…";
  perform(null, async () => {
    try {
      const message = await request("inbox/" + id + "/reply", {body: text, request_key: key});
      if (message.state === "sent") {
        inboxState.requestKeys.delete(id);
        if ((inboxState.drafts.get(id) || "").trim() === text) {
          inboxState.drafts.delete(id);
          if (inboxMounted() && id === inboxState.active) $("inbox-draft").value = "";
        }
        notice("Ответ отправлен.");
      } else if (message.state === "failed") {
        inboxState.requestKeys.delete(id);
        notice(message.error || "Ответ не отправлен.", true);
      } else {
        notice("Доставка пока не подтверждена. Статус есть в переписке.", true);
      }
    } finally {
      inboxState.pending.delete(id);
      button.disabled = false;
      button.textContent = "Отправить";
      if (inboxMounted() && inboxState.active === id) {
        await loadInboxHistory({bottom: true});
        await refreshInboxList();
      }
    }
  });
});

setInterval(() => {
  refreshInbox().catch(() => {});
  refreshConnectedAccounts().catch(() => {});
}, 5000);
