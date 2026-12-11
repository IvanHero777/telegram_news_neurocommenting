"use strict";
const $ = (id) => document.getElementById(id);
const main = $("main");
const dialog = $("chat-dialog");
const panelRoot = location.pathname.startsWith("/outreach/") ? "/outreach/" : "/";
const miniApp = panelRoot !== "/" ? window.Telegram?.WebApp : null;
const apiBase = panelRoot + "api/";
const telegramHeaders = miniApp?.initData ? {"X-Telegram-Init-Data": miniApp.initData} : {};
miniApp?.ready();
miniApp?.expand();
const pathView = location.pathname.slice(panelRoot.length);
const routedViews = ["messenger", "shop", "account-stats", "working-chats", "neurocomments"];
const state = {view: routedViews.includes(pathView) ? pathView : "catalog",
  filters: {q: "", review: "", operator: "", writable: false}, offset: 0, activeChat: null, data: null};
let panelTheme = "light";
try {
  if (localStorage.getItem("outreach-theme") === "dark") panelTheme = "dark";
} catch {}
document.documentElement.dataset.theme = panelTheme;

document.addEventListener("change", (event) => {
  if (event.target.id !== "panel-theme") return;
  panelTheme = event.target.value;
  document.documentElement.dataset.theme = panelTheme;
  try { localStorage.setItem("outreach-theme", panelTheme); } catch {}
});

const reviewLabels = {review: "На проверке", waiting: "Ждёт согласования", approved: "Согласовано", excluded: "Исключён"};
const jobLabels = {queued: "В очереди", running: "В работе", simulated: "Проверено", sent: "Опубликовано", attention: "Сверить вручную", failed: "Ошибка", cancelled: "Отменено"};
const accessLabels = {unchecked: "Доступ не проверен", waiting: "Ждёт добавления или прав", ready: "Бот может публиковать"};
const number = new Intl.NumberFormat("ru-RU");
const time = new Intl.DateTimeFormat("ru-RU", {timeZone: "Europe/Moscow", dateStyle: "short", timeStyle: "short"});
const e = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[c]);
const fmt = (value) => value == null ? "—" : number.format(value);
const when = (value) => value ? time.format(new Date(value * 1000)) + " МСК" : "—";
const badge = (text, tone = "") => `<span class="status ${tone}">${e(text)}</span>`;
const reviewBadge = (review) => badge(reviewLabels[review] || review, review === "approved" ? "good" : review === "waiting" ? "wait" : "neutral");
const option = (value, title, selected) => `<option value="${e(value)}" ${String(value) === String(selected) ? "selected" : ""}>${e(title)}</option>`;
const operatorOptions = (selected, empty) => option("", empty, selected) + state.data.operators.map((item) => option(item.id, item.name, selected)).join("");
const heading = (title, copy, action = "") => `<div class="page-head"><div><h1>${title}</h1>${copy ? `<p>${copy}</p>` : ""}</div>${action}</div>`;
let toastTimer;
let renderToken = 0;

async function request(path, data) {
  let options = {headers: telegramHeaders};
  if (data !== undefined) {
    options = {method: "POST", headers: {...telegramHeaders, "X-Outreach-Request": "1", "Content-Type": "application/json"}, body: JSON.stringify(data)};
  }
  const response = await fetch(apiBase + path, options);
  const json = await response.json();
  if (!response.ok) throw new Error(json.error || "Ошибка запроса.");
  return json;
}

function notice(message, error = false) {
  const toast = $("toast");
  toast.hidden = false;
  toast.textContent = message;
  toast.className = error ? "error" : "";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, error ? 8500 : 4300);
}

async function perform(element, action) {
  if (element && element.disabled) return;
  if (element) element.disabled = true;
  try { await action(); }
  catch (error) { notice(error.message || String(error), true); }
  finally { if (element) element.disabled = false; }
}

async function summary() {
  state.data = await request("dashboard");
  const bot = state.data.bot;
  $("mode").textContent = state.data.live ? "Размещения включены" : "Локальная проверка";
  $("mode").className = "status " + (state.data.live ? "good" : "neutral");
  $("bot-dot").className = "dot " + bot.status;
  $("bot-caption").textContent = bot.polling ? "Принимает сообщения" : bot.status === "ready" ? "Bot API подключён" : bot.status === "error" ? "Проверь подключение" : "Проверяем подключение";
  const unread = state.data.inbox_unread || 0;
  $("inbox-nav-unread").hidden = unread === 0;
  $("inbox-nav-unread").textContent = unread > 99 ? "99+" : fmt(unread);
  syncInboxSources();
}

function metric(label, value) {
  return `<div class="metric"><span>${label}</span><strong>${fmt(value)}</strong></div>`;
}

async function catalog() {
  const f = state.filters;
  const query = new URLSearchParams({q: f.q, review: f.review, operator: f.operator, writable: f.writable ? "1" : "0", offset: state.offset});
  const result = await request("chats?" + query);
  const data = state.data;
  const count = Object.values(data.chats).reduce((total, value) => total + value, 0);
  const rows = result.items.map((chat) => `<tr>
    <td><span class="chat-title">${e(chat.title)}</span><a class="secondary" href="${e(chat.url)}" target="_blank" rel="noopener noreferrer">${e(chat.url.replace("https://", ""))}</a></td>
    <td class="num">${fmt(chat.members)}</td><td class="num">${fmt(chat.daily)}</td>
    <td>${reviewBadge(chat.review)}<span class="secondary">${chat.requires_join === 1 ? "В Excel указана заявка" : chat.writable === 0 ? "В Excel указано «Нельзя писать»" : e(chat.operator || "Без ответственного")}</span></td>
    <td><button class="btn small" data-action="chat" data-id="${chat.id}">Открыть</button></td>
  </tr>`).join("");
  return `<div class="hero"><div><h1>База чатов</h1><p>Импортированные и найденные чаты. Записи из Excel исключены из автоподбора кампании.</p></div>
    <button class="btn inverse" data-action="import">Загрузить Excel</button></div>
    <div class="metrics">${metric("Чатов в базе", count)}${metric("Ждут согласования", data.chats.waiting || 0)}${metric("Согласовано", data.chats.approved || 0)}${metric("Опубликовано", data.jobs.sent || 0)}</div>
    <div class="card table-card">
      <form id="filters" class="filters">
        <label class="search">Поиск<input name="q" value="${e(f.q)}" placeholder="Название или ссылка" maxlength="120"></label>
        <label>Согласование<select name="review">${option("", "Все статусы", f.review)}${Object.entries(reviewLabels).map(([key, label]) => option(key, label, f.review)).join("")}</select></label>
        <label>Ответственный<select name="operator">${operatorOptions(f.operator, "Все")}</select></label>
        <label class="check"><input type="checkbox" name="writable" ${f.writable ? "checked" : ""}> Можно писать по Excel</label>
        <button class="btn primary" type="submit">Найти</button>
      </form>
      ${rows ? `<div class="table-scroll"><table><thead><tr><th>Чат</th><th aria-sort="descending">Участники ↓</th><th>Сообщений / сутки</th><th>Статус</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : '<p class="empty">По этим условиям чатов нет.</p>'}
      <div class="paging"><span>${result.total ? fmt(state.offset + 1) + "–" + fmt(Math.min(state.offset + result.items.length, result.total)) + " из " + fmt(result.total) : "0 результатов"}</span>
        <div class="actions"><button class="btn small" data-action="previous" ${state.offset ? "" : "disabled"}>Назад</button>
        <button class="btn small" data-action="next" ${state.offset + 40 < result.total ? "" : "disabled"}>Далее</button></div></div>
    </div>`;
}

function campaign() {
  return `<section class="card stack">
      <h2>Помощник по тексту</h2>
      <label>Задача для Groq<textarea id="ai-instruction" rows="3" maxlength="1500"
        placeholder="Например: напиши короткое объявление о вебинаре для начинающих предпринимателей"></textarea></label>
      <div class="actions">
        <button class="btn" type="button" data-action="ai-suggest">Предложить черновик</button>
        <button class="btn" type="button" data-action="ai-revise">Отредактировать текст</button>
      </div>
      <p class="muted" id="ai-status" role="status" hidden></p>
      <div id="ai-result" hidden><div class="stack">
        <label>Вариант от Groq<textarea id="ai-draft" rows="7" maxlength="4096"></textarea></label>
        <div class="actions"><button class="btn primary" type="button" data-action="ai-apply">Вставить в сообщение</button></div>
      </div></div>
    </section>`;
}

async function generateCampaignText(mode) {
  const status = $("ai-status");
  const result = $("ai-result");
  const buttons = document.querySelectorAll('[data-action="ai-suggest"], [data-action="ai-revise"]');
  buttons.forEach((button) => { button.disabled = true; });
  status.textContent = "Готовим вариант…";
  status.hidden = false;
  try {
    const response = await request("draft/ai", {
      mode, instruction: $("ai-instruction").value, draft: readCampaignEditor($("draft-input")).text,
    });
    if ($("ai-status") !== status) return;
    $("ai-draft").value = response.text;
    result.hidden = false;
  } finally {
    status.hidden = true;
    buttons.forEach((button) => { button.disabled = false; });
  }
}

function applyCampaignText() {
  const draft = $("draft-input");
  draft.textContent = $("ai-draft").value;
  draft.focus();
  notice("Вариант вставлен. Нажми «Сохранить кампанию», когда текст будет готов.");
}

function team() {
  const operators = state.data.operators;
  const list = operators.map((op) => `<div class="item"><b>${e(op.name)}</b><span class="muted">Чатов ${fmt(op.assigned)}</span></div>`).join("");
  return heading("Команда", "Партии назначаются из свободных чатов. Назначение сохраняется после перезапуска.") +
    `<div class="split"><section class="card stack"><h2>Ответственные</h2>${list || '<p class="muted">Добавь ответственного для проверки чатов.</p>'}
      <form id="operator-form" class="form-row"><label>Имя<input name="name" required minlength="2" maxlength="60" placeholder="Например, Ваня"></label><button class="btn primary" type="submit">Добавить</button></form>
    </section><form id="assign-form" class="card stack"><h2>Распределить чаты</h2>
      <label>Ответственный<select name="operator" required>${operatorOptions("", "Выбери человека")}</select></label>
      <label>Количество в партии<input name="size" type="number" value="${state.data.settings.batch_size}" min="1" max="100" required></label>
      <button class="btn primary" type="submit" ${operators.length ? "" : "disabled"}>Назначить свободные</button>
    </form></div>`;
}

function queueLabel(job) {
  if (job.mode === "live" && job.state === "queued") {
    if (job.review !== "approved") return "Ждёт согласования";
    if (job.access !== "ready") return "Ждёт прав бота";
  }
  return jobLabels[job.state] || job.state;
}

async function queue() {
  const jobs = await request("jobs");
  const s = state.data.settings;
  const pause = s.pause_until > Date.now() / 1000 ? "Telegram запросил паузу до " + when(s.pause_until) + "." : "";
  const rows = jobs.map((job) => `<tr><td><span class="chat-title">${e(job.title)}</span><span class="secondary">Задача №${job.id} · ${job.mode === "test" ? "Локальный тест" : "Telegram"}</span></td>
    <td class="num">${when(job.run_at)}</td>
    <td>${badge(queueLabel(job), ["sent", "simulated"].includes(job.state) ? "good" : ["failed", "attention"].includes(job.state) ? "bad" : "wait")}
      ${job.error ? `<span class="secondary">${e(job.error)}</span>` : ""}</td>
    <td>${job.state === "queued" ? `<button class="btn small" data-action="cancel" data-id="${job.id}">Отменить</button>` : job.state === "attention" ? `<button class="btn small" data-action="reconcile" data-id="${job.id}">Указать результат</button>` : job.remote_id ? `<span class="secondary">Сообщение №${job.remote_id}</span>` : ""}</td></tr>`).join("");
  const actions = `<div class="actions"><button class="btn" data-action="refresh">Обновить</button><button class="btn primary" data-action="pause">${s.paused ? "Возобновить" : "На паузу"}</button></div>`;
  return heading("Очередь", (s.paused ? "Очередь на паузе. " : "") + (pause || "Проверяй статус и время запуска задач. Новую задачу можно добавить из карточки чата."), actions) +
    `<div class="card table-card">${rows ? `<div class="table-scroll"><table><thead><tr><th>Площадка</th><th>Время</th><th>Статус</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : '<p class="empty">Задач пока нет. Сохрани текст кампании и открой карточку чата.</p>'}</div>`;
}

function settings() {
  const {bot, settings: s} = state.data;
  return heading("Настройки", "Задай темп работы и проверь подключение бота.") +
    `<section class="card stack theme-settings"><h2>Оформление</h2>
    <label>Тема<select id="panel-theme">${option("light", "Светлая", panelTheme)}${option("dark", "Тёмная", panelTheme)}</select></label>
    </section><div class="split"><form id="limits-form" class="card stack">
      <h2>Темп размещений</h2>
      <label>Публикаций в день<input name="daily_limit" type="number" min="1" max="100" value="${s.daily_limit}" required></label>
      <label>Интервал между публикациями, мин<input name="gap_minutes" type="number" min="1" max="1440" value="${s.gap_minutes}" required></label>
      <label>Повтор в том же чате, дней<input name="repeat_days" type="number" min="1" max="365" value="${s.repeat_days}" required></label>
      <label>Чатов на одну проверку<input name="batch_size" type="number" min="1" max="100" value="${s.batch_size}" required></label>
      <button class="btn primary" type="submit">Сохранить</button>
    </form><section class="card stack"><h2>Подключение Telegram</h2>
      <div class="item"><b>${e("@" + bot.username)}</b>${badge(bot.status === "ready" ? "Подключён" : bot.status === "error" ? "Ошибка" : "Проверяем", bot.status === "ready" ? "good" : "wait")}</div>
      <div class="item"><span>Прокси</span><b>${bot.proxy ? "SOCKS5 подключён" : "Отправки заблокированы"}</b></div>
      <div class="item"><span>Команды владельца</span><b>${bot.polling ? "Принимаются" : "Остановлены"}</b></div>
      ${bot.detail ? `<p class="muted">${e(bot.detail)}</p>` : ""}
      <div class="actions"><button class="btn" data-action="bot-check">Проверить соединение</button><a href="https://t.me/for_one_click_bot" target="_blank" rel="noopener noreferrer">Открыть бота</a></div>
    </section></div>`;
}

async function logs() {
  const items = await request("events");
  const labels = {import: "Импорт", queue: "Очередь", assignment: "Команда", review: "Согласование", access: "Доступ", error: "Ошибка", settings: "Настройки", bot: "Бот"};
  return heading("Журнал", "Последние действия с каталогом, задачами и подключениями.", '<button class="btn" data-action="refresh">Обновить</button>') +
    `<div class="card table-card">${items.length ? `<div class="table-scroll"><table><thead><tr><th>Событие</th><th>Раздел</th><th>Время</th></tr></thead><tbody>
      ${items.map((item) => `<tr><td>${e(item.detail)}</td><td>${e(labels[item.type] || item.type)}</td><td class="num">${when(item.happened)}</td></tr>`).join("")}
      </tbody></table></div>` : '<p class="empty">Журнал пока пуст.</p>'}</div>`;
}

const views = {catalog, campaign: campaignPanel, "working-chats": workingChats, queue, team, settings, logs, messenger: inboxView, shop: shopView, "account-stats": accountStatsView, neurocomments: neurocommentsView};
async function render(refresh = true) {
  const token = ++renderToken;
  if (refresh) await summary();
  const view = state.view;
  const output = await views[view]();
  if (token === renderToken) {
    releaseCampaignPhotos();
    main.innerHTML = output;
    if (view === "campaign") {
      for (const entry of campaignEntries()) showCampaignPhoto(entry).catch((error) => notice(error.message, true));
    }
    if (view === "messenger") await mountInbox();
    if (view === "shop") mountShop();
    if (view === "account-stats") await refreshAccountStats();
  }
}

async function chatDetails(id) {
  const chat = await request("chats/" + id);
  state.activeChat = chat;
  const status = chat.requires_join === 1 ? "В таблице указана заявка на вступление." : "Статус вступления уточняется по правилам сообщества.";
  const canQueue = chat.review !== "excluded" && state.data.settings.draft;
  const senders = canQueue ? (await request("account-stats")).accounts : [];
  $("chat-details").innerHTML = `<div class="dialog-head"><div><h2 id="chat-heading">${e(chat.title)}</h2>
    <a class="secondary" href="${e(chat.url)}" target="_blank" rel="noopener noreferrer">Открыть в Telegram ↗</a></div>
    <button class="btn small" data-action="close-chat">Закрыть</button></div>
    <div class="dialog-body">
      <div class="card stack">
        <div class="actions">${reviewBadge(chat.review)} ${badge(accessLabels[chat.access] || chat.access, chat.access === "ready" ? "good" : "neutral")}</div>
        <p class="muted">${fmt(chat.members)} участников · ${fmt(chat.daily)} сообщений в сутки по Excel</p>
        <p class="muted">${status}</p>
        ${chat.description ? `<p class="description">${e(chat.description)}</p>` : ""}
      </div>
      <form id="review-form" class="card stack">
        <h3>Согласование публикации</h3>
        <label>Статус<select name="review">${Object.entries(reviewLabels).map(([key, label]) => option(key, label, chat.review)).join("")}</select></label>
        <label>Правила чата или договорённость<textarea name="note" rows="2" maxlength="600" placeholder="Ссылка на правила или кто согласовал размещение">${e(chat.permission_note)}</textarea></label>
        <label>Ответственный<select name="operator">${operatorOptions(chat.operator_id ?? "", "Без ответственного")}</select></label>
        <button class="btn primary" type="submit">Сохранить согласование</button>
      </form>
      <section class="card stack"><h3>Доступ бота</h3>
        <p class="muted">Когда администратор добавит бота, проверь право публикации.</p>
        ${chat.key.startsWith("invite:") && !chat.telegram_id ? '<label>Telegram ID закрытого чата<input id="telegram-id" inputmode="numeric" placeholder="-100…"></label>' : ""}
        <button class="btn" data-action="verify">Проверить доступ</button>
      </section>
      <section class="card stack"><h3>Поставить в очередь</h3>
        ${canQueue ? `<label>Отправитель<select id="queue-sender">${option("", "@for_one_click_bot", "")}
          ${senders.map((item) => option(item.account_id, item.name + (item.dialogue_qualified ? "" : " · ждёт переписки"), "")).join("")}
          </select></label><label>Время запуска по часам компьютера<input id="run-at" type="datetime-local"></label><div class="actions">
          <button class="btn" data-action="queue-test">Проверить локально</button>
          ${state.data.live ? '<button class="btn primary" data-action="queue-live">Запланировать публикацию</button>' : ""}
        </div>` : `<p class="muted">${chat.review === "excluded" ? "Чат исключён из размещений." : "Сохрани текст в разделе «Кампания», чтобы создать задачу."}</p>`}
      </section>
    </div>`;
  if (!dialog.open) dialog.showModal();
}

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!form.id) return;
  event.preventDefault();
  const values = new FormData(form);
  const actions = {
    filters: async () => {
      state.filters = {q: String(values.get("q")).trim(), review: values.get("review"), operator: values.get("operator"), writable: values.has("writable")};
      state.offset = 0;
      await render(false);
    },
    "operator-form": async () => { await request("operators", {name: values.get("name")}); await render(); notice("Ответственный добавлен."); },
    "assign-form": async () => {
      const result = await request("assign", {operator_id: Number(values.get("operator")), size: Number(values.get("size"))});
      await render();
      notice("Назначено чатов — " + fmt(result.assigned.length));
    },
    "limits-form": async () => {
      await request("settings", Object.fromEntries([...values].map(([key, value]) => [key, Number(value)])));
      await render();
      notice("Настройки сохранены.");
    },
    "review-form": async () => {
      const id = state.activeChat.id;
      await request("chats/" + id + "/review", {review: values.get("review"), note: values.get("note"), operator_id: Number(values.get("operator")) || null});
      await render();
      await chatDetails(id);
      notice("Согласование сохранено.");
    },
  };
  if (actions[form.id]) perform(event.submitter, actions[form.id]);
});

document.addEventListener("click", (event) => {
  const nav = event.target.closest("[data-view]");
  if (nav) {
    state.view = nav.dataset.view;
    const path = panelRoot + (routedViews.includes(state.view) ? state.view : "");
    if (location.pathname !== path) history.replaceState(null, "", path);
    document.querySelectorAll("[data-view]").forEach((node) => node.removeAttribute("aria-current"));
    nav.setAttribute("aria-current", "page");
    perform(null, () => render());
    return;
  }
  const button = event.target.closest("[data-action]");
  if (!button || button.disabled) return;
  const id = Number(button.dataset.id);
  const actions = {
    import: async () => $("workbook").click(),
    next: async () => { state.offset += 40; await render(false); },
    previous: async () => { state.offset = Math.max(0, state.offset - 40); await render(false); },
    chat: async () => chatDetails(id),
    "close-chat": async () => dialog.close(),
    refresh: async () => render(),
    pause: async () => { await request("settings", {paused: !state.data.settings.paused}); await render(); },
    cancel: async () => { await request("jobs/" + id + "/cancel", {}); await render(); notice("Задача отменена."); },
    reconcile: async () => {
      const value = prompt("После сверки с чатом введи ID сообщения. Введи 0, если публикации не было.");
      if (value === null) return;
      if (!/^\d+$/.test(value.trim())) throw new Error("Укажи числовой ID или 0.");
      await request("jobs/" + id + "/reconcile", {remote_id: Number(value) || null});
      await render();
    },
    verify: async () => {
      const chat = state.activeChat;
      const input = $("telegram-id");
      const result = await request("chats/" + chat.id + "/verify", {telegram_id: input && input.value ? Number(input.value) : null});
      await chatDetails(chat.id);
      notice(accessLabels[result.access]);
    },
    "bot-check": async () => {
      const result = await request("bot/check", {});
      await render();
      const paused = state.data.settings.paused;
      notice(result.status === "ready" ? (paused ? "Прокси проверен. Очередь на паузе." : "Прокси проверен.") : result.detail,
        result.status !== "ready");
    },
    "ai-suggest": () => generateCampaignText("suggest"),
    "ai-revise": () => generateCampaignText("revise"),
    "ai-apply": applyCampaignText,
    "queue-test": async () => queueChat("test"),
    "queue-live": async () => queueChat("live"),
  };
  if (actions[button.dataset.action]) perform(button, actions[button.dataset.action]);
});

async function queueChat(mode) {
  const value = $("run-at").value;
  const runAt = value ? new Date(value).getTime() / 1000 : 0;
  if (!Number.isFinite(runAt)) throw new Error("Укажи корректную дату.");
  const result = await request("jobs", {chat_id: state.activeChat.id, mode, run_at: runAt,
    sender_account_id: $("queue-sender")?.value || null});
  dialog.close();
  document.querySelector('[data-view="queue"]').click();
  notice("Задача №" + result.id + " добавлена.");
}

$("workbook").addEventListener("change", (event) => {
  const file = event.target.files[0];
  if (!file) return;
  event.target.value = "";
  perform(null, async () => {
    if (file.size > 16 * 1024 * 1024) throw new Error("Файл больше 16 МБ.");
    notice("Читаем книгу Excel…");
    const response = await fetch(apiBase + "import", {method: "POST", headers: {
      ...telegramHeaders,
      "X-Outreach-Request": "1", "X-Workbook-Name": encodeURIComponent(file.name), "Content-Type": "application/octet-stream",
    }, body: file});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    state.offset = 0;
    await render();
    notice("Добавлено " + fmt(result.added) + ", обновлено " + fmt(result.updated) + ".");
  });
});

document.querySelectorAll("[data-view]").forEach((button) => {
  if (button.dataset.view === state.view) button.setAttribute("aria-current", "page");
  else button.removeAttribute("aria-current");
});
perform(null, async () => {
  try { await render(); }
  catch (error) { main.textContent = "Не удалось открыть панель. " + error.message; throw error; }
});
setInterval(() => {
  if (!dialog.open && state.view === "queue") render().catch(() => {});
  else summary().catch(() => {});
}, 7000);
