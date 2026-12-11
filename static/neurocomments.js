"use strict";

let neurocommentsTab = "search";
const commentSearch = {topic: "", results: null, started: 0};
const commentHistory = {account: "", result: ""};
const commentTabs = [["search", "Поиск каналов"], ["used", "Использованные каналы"]];

async function neurocommentsView() {
  const {channels, personal, unavailable_discussions = []} = await request("neurocomments");
  const tabs = commentTabs.map(([key, label]) => `<button class="btn ${key === neurocommentsTab ? "primary" : ""}"
    type="button" data-comment-tab="${key}" aria-pressed="${key === neurocommentsTab}">${label}</button>`).join("");
  const panel = neurocommentsTab === "used"
    ? usedCommentChannels(personal.cycles.filter((cycle) => cycle.phase === "done"), unavailable_discussions)
    : commentChannelSearch(channels, personal.cycles);
  return `${heading("Нейрокомментинг")}
    <div class="actions" aria-label="Разделы нейрокомментинга">${tabs}</div>${panel}`;
}

function commentChannelSearch(channels, cycles) {
  const {topic, results, started} = commentSearch;
  const connected = new Map(channels.map((channel) => [channel.chat_id, channel]));
  const outcomes = new Map(cycles.map((cycle) => [cycle.channel_id, "Уже использован"]));
  const active = cycles.filter((cycle) => cycle.phase !== "done");
  for (const cycle of active) outcomes.set(cycle.channel_id, "В работе");
  const found = (results || []).map((channel) => `<tr>
    <td>${commentChannelLink(channel)}</td>
    <td>${fmt(channel.members)}</td>
    <td>${badge(outcomes.get(channel.chat_id) ||
      (connected.get(channel.chat_id)?.archived ? "В архиве" : "Без запуска"))}</td>
    </tr>`).join("");
  const progress = results && `
    <p role="status">${results.length
      ? `Найдено: ${fmt(results.length)}. Запущено циклов: ${fmt(started)}.`
      : "По этой теме не нашлось каналов с обсуждениями."}</p>`;
  return `<form id="comment-search" class="card stack">
    <h2>Поиск каналов по теме</h2>
    <label>Тематика или @username<input name="topic" type="search" minlength="3" maxlength="100" required
      value="${e(topic)}" placeholder="Например, биткоин и криптовалюты"></label>
    <p class="muted">На каналах, где ты администратор обсуждения, поиск сразу запускает циклы.</p>
    <div class="actions"><button class="btn primary">Найти каналы и запустить</button></div>
    ${progress || ""}
  </form>
  ${found ? `<section class="card stack"><h2>Найденные каналы</h2>
    <div class="table-scroll"><table><thead><tr><th>Канал</th><th>Подписчики</th><th>Статус</th></tr></thead>
    <tbody>${found}</tbody></table></div></section>` : ""}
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
  const visibleUnavailable = !account && (!result || result === "unavailable") ? unavailable : [];
  const hasHistory = cycles.length || unavailable.length;
  return `<section class="card stack"><h2>Использованные каналы</h2>
    ${hasHistory ? `<div class="actions">
      <label>Аккаунт<select id="comment-account-filter">${option("", "Все аккаунты", account)}
        ${Array.from(accounts, ([id, name]) => option(id, name, account)).join("")}</select></label>
      <label>Итог<select id="comment-result-filter">
        ${option("", "Все результаты", result)}
        ${option("sent", "Получилось написать", result)}
        ${option("unsent", "Не получилось написать", result)}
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
    <td>${commentChannelLink(channel)}</td><td>—</td><td>Обсуждение недоступно</td><td>—</td>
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
  if (["wait_channel", "wait_discussion", "first_post"].includes(cycle.phase)) {
    return phases[cycle.phase] + " до " + when(cycle.expires_at);
  }
  return phases[cycle.phase] || cycle.phase;
}

document.addEventListener("change", (event) => {
  const {id, value} = event.target;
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
    const topic = form.elements.namedItem("topic").value.trim();
    const {channels, personal_started} = await request("neurocomments/search", {
      topic, start_personal_cycles: true,
    });
    Object.assign(commentSearch, {topic, results: channels, started: personal_started});
    if (state.view === "neurocomments" && neurocommentsTab === "search") await render(false);
  });
});
