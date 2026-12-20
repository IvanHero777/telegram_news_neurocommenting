"use strict";

let neurocommentsTab = "search";
const commentSearch = {topic: "", results: null, started: 0, accounts: null};
const commentHistory = {account: "", result: ""};
const commentTabs = [["search", "Поиск каналов"], ["used", "Использованные каналы"]];

async function neurocommentsView() {
  const {channels, personal, schedule, unavailable_discussions = []} = await request("neurocomments");
  const tabs = commentTabs.map(([key, label]) => `<button class="btn ${key === neurocommentsTab ? "primary" : ""}"
    type="button" data-comment-tab="${key}" aria-pressed="${key === neurocommentsTab}">${label}</button>`).join("");
  const archived = channels.filter(c => c.archived &&
    !personal.cycles.some(row => row.channel_id === c.chat_id) &&
    !unavailable_discussions.some(row => row.chat_id === c.chat_id));
  const panel = neurocommentsTab === "used"
    ? usedCommentChannels(personal.cycles.filter((cycle) => cycle.phase === "done"), [...unavailable_discussions, ...archived])
    : commentChannelSearch(channels, personal.cycles, personal.accounts, schedule);
  return `${heading("Нейрокомментинг")}
    <div class="actions" aria-label="Разделы нейрокомментинга">${tabs}</div>${panel}`;
}

function commentChannelSearch(channels, cycles, accounts, schedule) {
  const {topic, started} = commentSearch;
  const results = schedule ? schedule.results : commentSearch.results;
  const connected = new Map(channels.map((channel) => [channel.chat_id, channel]));
  const outcomes = new Map(cycles.map((cycle) => [cycle.channel_id, "Уже использован"]));
  const active = cycles.filter((cycle) => cycle.phase !== "done");
  for (const cycle of active) outcomes.set(cycle.channel_id, "В работе");
  const found = (results || []).map((channel) => `<tr>
    <td>${commentChannelLink(channel)}</td>
    <td>${channel.members == null ? "—" : fmt(channel.members)}</td>
    <td>${e(channel.reason || outcomes.get(channel.chat_id) ||
      (connected.get(channel.chat_id)?.archived ? "В архиве" : "Не обработан"))}</td>
    </tr>`).join("");
  const progress = results && `
    <p role="status">${results.length
      ? `Найдено: ${fmt(results.length)}. Запущено циклов: ${fmt(started)}.`
      : "По этой теме не нашлось каналов с обсуждениями."}</p>`;
  const selected = schedule ? schedule.accounts : commentSearch.accounts;
  const selectors = accounts.map((account) => `<label>
    <input type="checkbox" name="account" value="${e(account.id)}" ${selected?.includes(account.id) ? "checked" : ""}>
    ${e(account.name)}</label>`).join("");
  const form = schedule ? `<section class="card stack" id="comment-schedule-status">
    <h2>Нейрокомментинг запущен</h2>
    <p>${e(schedule.topic)} · ${schedule.accounts === null ? "Все подключённые аккаунты" :
      e(accounts.filter((account) => schedule.accounts.includes(account.id)).map((account) => account.name).join(", "))}</p>
    <p role="status">${e(schedule.detail || "Поиск в очереди.")}
      ${schedule.next_at ? ` Следующий поиск — ${e(when(schedule.next_at))}.` : ""}</p>
    <div class="actions"><button type="button" class="btn" data-comment-stop>Остановить</button></div>
  </section>` : `<form id="comment-search" class="card stack">
    <h2>Поиск каналов по теме</h2>
    <label>Тематика или @username<input name="topic" type="search" minlength="3" maxlength="100" required
      value="${e(topic)}" placeholder="Например, биткоин и криптовалюты"></label>
    <label>Аккаунты<select name="account_mode" id="comment-account-mode">
      ${option("all", "Все подключённые", selected === null ? "all" : "selected")}
      ${option("selected", "Выбрать аккаунты", selected === null ? "all" : "selected")}</select></label>
    <fieldset id="comment-account-options" ${selected === null ? "hidden" : ""}>
      <legend>Аккаунты для комментариев</legend>
      ${selectors || '<p class="muted">Подключённых аккаунтов пока нет.</p>'}
    </fieldset>
    <p class="muted">Запуск на каналах, где ты администратор обсуждения. Поиск запускается сразу. Перед попыткой вступления в канал аккаунт ждёт 4–8 минут.</p>
    <div class="actions"><button class="btn primary" value="repeat">Запустить нейрокомментинг</button>
      <button class="btn" value="once">Найти и запустить один раз</button></div>
    ${progress || ""}
  </form>`;
  return `${form}
  ${found || schedule?.finished_at ? `<section class="card stack"><h2>Последний поиск</h2>
    ${schedule?.finished_at ? `<p class="muted">Завершён ${e(when(schedule.finished_at))}</p>` : ""}
    ${found ? `
    <div class="table-scroll"><table><thead><tr><th>Канал</th><th>Подписчики</th><th>Статус</th></tr></thead>
    <tbody>${found}</tbody></table></div>` : "<p>Каналов для показа нет.</p>"}</section>` : ""}
  <section class="card stack"><h2>В работе</h2>
    ${active.length ? commentCycleTable(active) : '<p class="muted">Активных циклов пока нет.</p>'}
    <div class="actions"><button class="btn" type="button" data-comment-refresh>Обновить</button></div>
  </section>`;
}

function usedCommentChannels(cycles, unavailable) {
  const accounts = new Map(cycles.map((cycle) => [cycle.account_id, cycle.account_name]));
  const {account, result} = commentHistory;
  const visible = cycles.filter((cycle) => (!account || cycle.account_id === account)
    && (!result || commentCycleResult(cycle) === result));
  const visibleUnavailable = !account ? unavailable.filter(c => !result || result === (c.archived ? "archived" : "unavailable")) : [];
  const hasHistory = cycles.length || unavailable.length;
  return `<section class="card stack"><h2>Использованные каналы</h2>
    ${hasHistory ? `<div class="actions">
      <label>Аккаунт<select id="comment-account-filter">${option("", "Все аккаунты", account)}
        ${Array.from(accounts, ([id, name]) => option(id, name, account)).join("")}</select></label>
      <label>Итог<select id="comment-result-filter">
        ${option("", "Все результаты", result)}
        ${option("sent", "Получилось написать", result)}
        ${option("unsent", "Не получилось написать", result)}
        ${option("archived", "В архиве", result)}
        ${option("unavailable", "Обсуждение недоступно", result)}</select></label>
    </div>` : ""}
    ${visible.length || visibleUnavailable.length ? commentCycleTable(visible, visibleUnavailable) : `<p class="muted">${hasHistory
      ? "По этому фильтру каналов нет." : "Использованных каналов пока нет."}</p>`}
    <div class="actions"><button class="btn" type="button" data-comment-refresh>Обновить</button></div>
  </section>`;
}

function commentCycleResult(cycle) {
  return cycle.successful_replies > 0 ? "sent" : "unsent";
}

function commentChannelLink({username, title}) {
  return username ? `<a href="https://t.me/${e(username)}" target="_blank" rel="noopener">${e(title)}</a>` : e(title);
}

function commentCycleTable(cycles, unavailable = []) {
  const rows = cycles.map((cycle) => `<tr>
    <td>${commentChannelLink(cycle)}</td><td>${e(cycle.account_name)}</td>
    <td>${e(personalCycleStatus(cycle))}<span class="secondary">${e(cycle.detail)}</span></td>
    <td>${fmt(cycle.successful_replies)} / 2</td>
  </tr>`).join("");
  const closed = unavailable.map((channel) => `<tr>
    <td>${commentChannelLink(channel)}</td><td>—</td><td>${channel.archived ? "В архиве" : "Обсуждение недоступно"}</td><td>—</td>
  </tr>`).join("");
  return `<div class="table-scroll"><table><thead><tr><th>Канал</th><th>Аккаунт</th><th>Состояние</th><th>Комментарии</th></tr></thead>
    <tbody>${rows}${closed}</tbody></table></div>`;
}

function personalCycleStatus(cycle) {
  const phases = {check_channel: "Проверка канала", join_channel: "Вступление в канал",
    wait_channel: "Заявка в канал", check_discussion: "Проверка обсуждения",
    join_discussion: "Вступление в обсуждение", wait_discussion: "Заявка в обсуждение",
    first_post: "Ожидает права писать или первого поста", first_reply: "Первый ответ",
    second_post: "Ожидает третий новый пост", second_reply: "Второй ответ",
    leave_discussion: "Выход из обсуждения", leave_channel: "Выход из канала"};
  const outcomes = {complete: "Цикл завершён", expired: "Истекли 24 часа",
    cancelled: "Цикл остановлен", uncertain: "Отправка не подтверждена",
    exit_unconfirmed: "Выход не подтверждён", failed: "Цикл остановлен с ошибкой"};
  if (cycle.phase === "done") return outcomes[cycle.outcome] || "Завершён";
  if (cycle.phase === "join_channel" && cycle.next_at > Date.now() / 1000) {
    return "Вступление запланировано на " + when(cycle.next_at);
  }
  if (["wait_channel", "wait_discussion", "first_post"].includes(cycle.phase)) {
    return phases[cycle.phase] + " до " + when(cycle.expires_at);
  }
  return phases[cycle.phase] || cycle.phase;
}

document.addEventListener("change", (event) => {
  const {id, value} = event.target;
  if (id === "comment-account-mode") {
    $("comment-account-options").hidden = value === "all";
    return;
  }
  if (id === "comment-account-filter") commentHistory.account = value;
  else if (id === "comment-result-filter") commentHistory.result = value;
  else return;
  perform(event.target, () => render(false));
});

document.addEventListener("click", (event) => {
  const tab = event.target.closest("[data-comment-tab]");
  if (tab) {
    neurocommentsTab = tab.dataset.commentTab;
    perform(tab, () => render(false));
    return;
  }
  const stop = event.target.closest("[data-comment-stop]");
  if (stop) {
    perform(stop, async () => {
      await request("neurocomments/schedule/stop", {});
      await render(false);
    });
    return;
  }
  const refresh = event.target.closest("[data-comment-refresh]");
  if (refresh) {
    perform(refresh, () => render(false));
  }
});

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (form.id !== "comment-search") return;
  event.preventDefault();
  perform(event.submitter, async () => {
    const fields = new FormData(form);
    const topic = fields.get("topic").trim();
    const accounts = fields.get("account_mode") === "all" ? null : fields.getAll("account");
    if (accounts && !accounts.length) throw new Error("Выбери хотя бы один аккаунт.");
    Object.assign(commentSearch, {topic, accounts});
    if (event.submitter?.value === "once") {
      const {channels, personal_started} = await request("neurocomments/search", {
        topic, accounts, start_personal_cycles: true,
      });
      Object.assign(commentSearch, {results: channels, started: personal_started});
    } else {
      await request("neurocomments/schedule", {topic, accounts});
      Object.assign(commentSearch, {results: null, started: 0});
    }
    if (state.view === "neurocomments" && neurocommentsTab === "search") await render(false);
  });
});

setInterval(() => {
  const status = $("comment-schedule-status");
  if (state.view === "neurocomments" && status && !status.querySelector("button:disabled")) {
    render(false).catch(() => {});
  }
}, 8000);
