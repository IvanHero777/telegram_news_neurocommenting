"use strict";

let neurocommentsTab = "channels";
const commentSearches = {
  channels: {topic: "", results: null},
  replies: {topic: "", results: null},
  personal: {topic: "", results: null, started: null},
};
const commentTabs = [["channels", "Площадки"], ["replies", "Автоответы"], ["drafts", "Черновики"],
  ["used", "Использованные каналы"], ["personal", "Циклы аккаунтов"], ["stats", "Переходы"]];
const commentStatus = {draft: "Черновик", approved: "Одобрен", published: "Опубликован"};

async function neurocommentsView() {
  const {channels, drafts, unique, personal} = await request("neurocomments");
  const tabs = commentTabs.map(([key, label]) => `<button class="btn ${key === neurocommentsTab ? "primary" : ""}"
    type="button" data-comment-tab="${key}" aria-pressed="${key === neurocommentsTab}">${label}</button>`).join("");
  const panels = {channels: () => commentChannels(channels), replies: () => commentAutoReplies(channels),
    drafts: () => commentDrafts(channels, drafts),
    used: () => usedCommentChannels(channels), personal: () => commentPersonalCycles(channels, personal),
    stats: () => commentAnalytics(drafts, unique)};
  return `${heading("Нейрокомментинг", "Ответы на посты, черновики и статистика площадок.")}
    <div class="actions" aria-label="Разделы нейрокомментинга">${tabs}</div>${panels[neurocommentsTab]()}`;
}

function commentPersonalCycles(channels, {accounts, cycles}) {
  const active = channels.filter((channel) => !channel.archived && !channel.auto_reply);
  const channelOptions = active.map((channel) => option(channel.chat_id, channel.title, "")).join("");
  const accountOptions = accounts.map((account) => option(account.id, account.name, "")).join("");
  const form = active.length && accounts.length ? `
    <form data-comment-action="account-cycle" class="stack">
      <label>Канал<select name="channel_id" required>${option("", "Выбери площадку", "")}${channelOptions}</select></label>
      <label>Telegram-аккаунт<select name="account_id" required>${option("", "Выбери аккаунт", "")}${accountOptions}</select></label>
      <div class="actions"><button type="submit" class="btn primary">Разрешить два автоответа и запустить</button></div>
    </form>` : '<p class="muted">Добавь свою площадку и подключи личный аккаунт. На площадке должен быть выключен режим ответов от имени бота.</p>';
  const totals = new Map(accounts.map((account) => [account.id, {name: account.name, channels: 0, groups: 0, replies: 0}]));
  const rows = cycles.map((cycle) => {
    const total = totals.get(cycle.account_id) || {name: cycle.account_name, channels: 0, groups: 0, replies: 0};
    total.channels += cycle.joined_channel;
    total.groups += cycle.joined_discussion;
    total.replies += cycle.successful_replies;
    totals.set(cycle.account_id, total);
    const result = cycle.phase !== "done" ? "active" : cycle.successful_replies > 0 ? "sent" : "unsent";
    return `<tr data-personal-account="${e(cycle.account_id)}" data-personal-result="${result}">
      <td>${e(cycle.account_name)}</td><td>${e(cycle.title)}</td>
      <td>${e(personalCycleStatus(cycle))}<span class="secondary">${e(cycle.detail)}</span></td>
      <td>${fmt(cycle.successful_replies)} / 2</td>
    </tr>`;
  }).join("");
  const summary = Array.from(totals.values()).map((total) => `<tr><td>${e(total.name)}</td>
    <td>${fmt(total.channels)}</td><td>${fmt(total.groups)}</td><td>${fmt(total.replies)}</td></tr>`).join("");
  const filters = rows ? `<div class="actions">
    <label>Аккаунт<select id="personal-account-filter">${option("", "Все аккаунты", "")}
      ${Array.from(totals, ([id, total]) => option(id, total.name, "")).join("")}</select></label>
    <label>Итог<select id="personal-result-filter">
      <option value="">Все циклы</option><option value="active">В процессе</option>
      <option value="sent">Получилось написать</option><option value="unsent">Завершились без публикаций</option>
    </select></label></div>
    <div class="table-scroll"><table><thead><tr><th>Аккаунт</th><th>Канал</th><th>Состояние</th><th>Ответы</th></tr></thead>
    <tbody>${rows}</tbody></table></div><p class="muted" id="personal-filter-empty" hidden>По этому фильтру циклов нет.</p>`
    : '<p class="muted">Пока нет запущенных циклов.</p>';
  return `<section class="card stack"><h2>Запустить цикл личного аккаунта</h2>
    <p>Один цикл на аккаунт и канал. Запуск подтверждает администратор группы обсуждений.</p>${form}</section>
    ${commentChannelSearch("personal")}
    <section class="card stack"><h2>Статистика аккаунтов</h2>
      ${summary ? `<div class="table-scroll"><table><thead><tr><th>Аккаунт</th><th>Вступления в каналы</th>
      <th>Вступления в обсуждения</th><th>Комментариев</th></tr></thead><tbody>${summary}</tbody></table></div>` : ""}
      ${filters}<div class="actions"><button class="btn" type="button" data-comment-refresh>Обновить</button></div></section>`;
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

function commentChannelTable(channels, title, empty, filterResult = false) {
  const rows = channels.map((channel) => `<tr data-comment-channel-row="${channel.published > 0 ? "sent" : "unsent"}">
    <td>${channel.username
      ? `<a href="https://t.me/${e(channel.username)}" target="_blank" rel="noopener">${e(channel.title)}</a>`
      : e(channel.title)}<span class="secondary">${channel.username ? "@" + e(channel.username) : e(channel.chat_id)}</span></td>
    <td>${fmt(channel.published)}</td>
    <td>${channel.archived ? badge("В архиве") : `${badge(channel.auto_reply ? "Автоответы включены" : "Автоответы выключены")}
      <form id="comment-channel-${e(channel.chat_id)}"
      data-comment-action="archive" data-id="${e(channel.chat_id)}"><button class="btn">В архив</button></form>`}</td>
    </tr>`).join("");
  return `<section class="card stack"><h2>${e(title)}</h2>
    ${rows ? `<label>Поиск в списке<input id="comment-channel-filter" type="search" placeholder="Название или @username"></label>
      ${filterResult ? `<label>Итог публикации<select id="comment-result-filter">
        <option value="">Все каналы</option>
        <option value="sent">Есть опубликованные комментарии</option>
        <option value="unsent">Без опубликованных комментариев</option>
      </select></label>` : ""}
      <div class="table-scroll"><table><thead><tr><th>Канал</th><th>Опубликовано</th><th>Статус</th></tr></thead>
      <tbody>${rows}</tbody></table></div><p class="muted" id="comment-filter-empty" hidden>По этому фильтру каналов нет.</p>` : `<p class="muted">${e(empty)}</p>`}
  </section>`;
}

function commentAutoReplies(channels) {
  const cards = channels.filter((channel) => !channel.archived).map((channel) => `<section class="card stack">
    <h3>${e(channel.title)}</h3>
    ${badge(channel.auto_reply ? "Включены" : "Выключены", channel.auto_reply ? "good" : "neutral")}
    <form class="actions" data-comment-action="auto-reply" data-id="${e(channel.chat_id)}">
      <input type="hidden" name="enabled" value="${!channel.auto_reply}">
      <button class="btn ${channel.auto_reply ? "" : "primary"}">${channel.auto_reply ? "Выключить автоответы" : "Включить автоответы"}</button>
    </form>
  </section>`).join("");
  return `${commentChannelSearch("replies")}
  <section class="card stack"><h2>Автоответы на посты</h2>
    <p>Бот отвечает на первый пост с текстом или подписью, пропускает два поста и отвечает на следующий пост с текстом. Затем площадка переходит в «Использованные каналы».</p>
    ${cards ? "" : '<p class="muted">Пока нет подключённых каналов.</p><div class="actions"><button type="button" class="btn primary" data-comment-add-channel>Добавить канал</button></div>'}
  </section>${cards}`;
}

function usedCommentChannels(channels) {
  return commentChannelTable(channels.filter((channel) => channel.published > 0 || channel.archived),
    "Использованные каналы", "Здесь появятся площадки с опубликованными ответами и архивные каналы.", true);
}

function commentChannelSearch(mode) {
  const {topic, results, started} = commentSearches[mode];
  const activate = mode === "replies";
  const personal = mode === "personal";
  const action = personal ? "Найти площадки и запустить циклы" : activate ? "Найти и включить автоответы" : "Найти каналы";
  const found = (results || []).map((channel) => `<tr>
    <td><a href="https://t.me/${e(channel.username)}" target="_blank" rel="noopener">${e(channel.title)}</a>
      <span class="secondary">@${e(channel.username)}</span></td>
    <td>${e(channel.description)}<span class="secondary">${e(channel.sources.join(", "))}</span></td>
    <td>${fmt(channel.members)}</td><td>${fmt(channel.relevant_posts)}</td>
    <td>${activate ? badge(channel.reply_note, channel.reply_status === "enabled" ? "good" : "neutral") : ""}
      ${!activate || channel.reply_status === "unregistered"
        ? `<button class="btn" type="button" data-comment-select="${e(channel.username)}">${activate ? "Добавить" : "Выбрать"}</button>`
        : ""}</td>
    </tr>`).join("");
  return `<form data-comment-action="search" data-comment-search="${mode}" class="card stack">
    <h2>Поиск каналов по теме</h2>
    <label>Тематика или @username<input name="topic" type="search" minlength="3" maxlength="100" required
      value="${e(topic)}" placeholder="Например, биткоин и криптовалюты"></label>
    ${personal ? '<p class="muted">Запускаются циклы на подключённых площадках, где у тебя есть права администратора обсуждения.</p>' : ''}
    <div class="actions"><button class="btn primary">${action}</button></div>
    ${personal && started != null ? `<p role="status">Запущено циклов — ${fmt(started)}.</p>` : ""}
    ${found ? `<div class="table-scroll"><table><thead><tr><th>Канал</th><th>Описание и источники</th><th>Подписчики</th><th>Посты по теме за 7 дней</th><th>${activate ? "Автоответы" : ""}</th></tr></thead>
      <tbody>${found}</tbody></table></div>` : results ? '<p class="muted">По этой теме не нашлось каналов с обсуждениями.</p>' : ''}
  </form>`;
}

function commentChannels(channels) {
  return `${commentChannelSearch("channels")}
  <form id="comment-channel" data-comment-action="channel" class="card stack">
    <h2>Проверить и добавить канал</h2>
    <label>Канал<input name="channel" required maxlength="120" placeholder="@канал или ссылка t.me"></label>
    <div class="actions"><button class="btn primary">Проверить обсуждение и сохранить</button></div>
  </form>
  ${commentChannelTable(channels.filter((channel) => !channel.archived),
    "Площадки", "Действующих площадок пока нет.")}`;
}

function commentDrafts(channels, drafts) {
  const active = channels.filter((channel) => !channel.archived);
  const options = active.map((channel) => option(channel.chat_id, channel.title, "")).join("");
  const editor = active.length ? `<form id="comment-compose" data-comment-action="draft" class="card stack">
    <h2>Новый комментарий</h2>
    <label>Площадка<select name="channel_id" required>${option("", "Выбери канал", "")}${options}</select></label>
    <label>Ответственный<input name="operator" required maxlength="80"></label>
    <label>Ссылка на пост<input name="post_url" type="url" required maxlength="220" placeholder="https://t.me/канал/123"></label>
    <label>Текст поста<textarea name="context" rows="3" maxlength="3500" placeholder="Нужен для генерации черновика"></textarea></label>
    <label>Комментарий<textarea name="body" rows="3" maxlength="900"></textarea></label>
    <div class="actions"><button class="btn" type="button" data-comment-generate>Предложить текст</button>
      <button class="btn primary">Сохранить черновик</button></div>
  </form>` : '<p class="card empty">Сначала добавь площадку в разделе «Площадки».</p>';
  const cards = drafts.map((draft) => {
    const approve = draft.status === "draft" && !draft.archived ? `<form id="comment-approve-${draft.id}"
      data-comment-action="approve" data-id="${draft.id}" class="stack">
      <label>Комментарий<textarea name="body" rows="3" maxlength="900" required>${e(draft.body)}</textarea></label>
      <div class="actions"><button class="btn primary">Одобрить и создать ссылку</button></div></form>`
      : `<p>${e(draft.body)}</p>`;
    const publication = draft.status === "approved" ? `<label>Ссылка для учёта запусков бота
      <input value="${e(draft.link)}" readonly></label>
      <form id="comment-published-${draft.id}" data-comment-action="published" data-id="${draft.id}" class="stack">
        <label>Ссылка на размещённый комментарий<input name="url" type="url" required maxlength="220"></label>
        <div class="actions"><button class="btn primary">Отметить опубликованным</button></div>
      </form>` : draft.published_url ? `<a href="${e(draft.published_url)}" target="_blank" rel="noopener">Открыть комментарий</a>` : "";
    return `<section class="card stack"><div class="actions">${badge(commentStatus[draft.status])}
      <a href="${e(draft.post_url)}" target="_blank" rel="noopener">${e(draft.channel)} · пост</a></div>
      <p class="muted">${e(draft.operator)} · ${e(when(draft.created))}</p>${approve}${publication}</section>`;
  }).join("");
  return editor + cards;
}

function commentAnalytics(drafts, unique) {
  const rows = drafts.filter((draft) => draft.status !== "draft").map((draft) => `<tr>
    <td>${draft.published_url
      ? `<a href="${e(draft.published_url)}" target="_blank" rel="noopener">${e(draft.channel)}</a>`
      : e(draft.channel)}<span class="secondary">${e(draft.body.slice(0, 130))}</span></td>
    <td>${e(draft.operator)}</td><td>${fmt(draft.starts)}</td></tr>`).join("");
  return `<section class="card stack"><h2>Запуски бота по комментариям</h2>
    <p>Уникальных посетителей по всем ссылкам — <strong>${fmt(unique)}</strong>.</p>
    <p class="muted">Учитываются запуски бота по индивидуальной ссылке, размещённой рядом с комментарием.</p>
    ${rows ? `<div class="table-scroll"><table><thead><tr><th>Комментарий</th><th>Ответственный</th><th>Уникальные запуски</th></tr></thead>
      <tbody>${rows}</tbody></table></div>` : '<p class="empty">Сначала одобри первый черновик.</p>'}</section>`;
}

function filterCommentChannels() {
  const query = $("comment-channel-filter").value.trim().toLocaleLowerCase("ru");
  const result = $("comment-result-filter")?.value;
  let visible = 0;
  main.querySelectorAll("[data-comment-channel-row]").forEach((row) => {
    const matchesName = row.cells[0].textContent.toLocaleLowerCase("ru").includes(query);
    row.hidden = !matchesName || Boolean(result && row.dataset.commentChannelRow !== result);
    if (!row.hidden) visible += 1;
  });
  $("comment-filter-empty").hidden = visible > 0;
}

document.addEventListener("input", (event) => {
  if (event.target.id === "comment-channel-filter") filterCommentChannels();
});

document.addEventListener("change", (event) => {
  if (event.target.id === "comment-result-filter") filterCommentChannels();
  if (["personal-account-filter", "personal-result-filter"].includes(event.target.id)) {
    const account = $("personal-account-filter").value;
    const result = $("personal-result-filter").value;
    let visible = false;
    for (const row of main.querySelectorAll("[data-personal-account]")) {
      row.hidden = Boolean(account && row.dataset.personalAccount !== account
        || result && row.dataset.personalResult !== result);
      if (!row.hidden) visible = true;
    }
    $("personal-filter-empty").hidden = visible;
  }
});

document.addEventListener("click", (event) => {
  const refresh = event.target.closest("[data-comment-refresh]");
  if (refresh) {
    perform(refresh, () => render(false));
    return;
  }
  const addChannel = event.target.closest("[data-comment-add-channel], [data-comment-select]");
  if (addChannel) {
    perform(addChannel, async () => {
      if (neurocommentsTab !== "channels") {
        neurocommentsTab = "channels";
        await render(false);
      }
      const form = $("comment-channel");
      if (!form) return;
      const username = addChannel.dataset.commentSelect;
      const input = form.elements.namedItem("channel");
      if (username) input.value = "@" + username;
      input.focus();
    });
    return;
  }
  const tab = event.target.closest("[data-comment-tab]");
  if (tab) {
    neurocommentsTab = tab.dataset.commentTab;
    perform(tab, () => render(false));
    return;
  }
  const generate = event.target.closest("[data-comment-generate]");
  if (generate) {
    const form = generate.form;
    perform(generate, async () => {
      const {text} = await request("neurocomments/generate", Object.fromEntries(new FormData(form)));
      form.elements.namedItem("body").value = text;
    });
  }
});

document.addEventListener("submit", (event) => {
  const form = event.target;
  const action = form.dataset.commentAction;
  if (!action) return;
  event.preventDefault();
  const id = form.dataset.id;
  const paths = {search: "search", channel: "channel", draft: "draft", archive: `channel/${id}/archive`,
    "account-cycle": "account-cycle",
    "auto-reply": `channel/${id}/auto-reply`,
    approve: `draft/${id}/approve`, published: `draft/${id}/published`};
  perform(event.submitter, async () => {
    const fields = Object.fromEntries(new FormData(form));
    if (action === "auto-reply") fields.enabled = fields.enabled === "true";
    if (action === "draft" && !fields.body.trim()) throw new Error("Добавь текст комментария.");
    if (action === "search") {
      const mode = form.dataset.commentSearch;
      const {channels, personal_started} = await request("neurocomments/search", {
        ...fields, start_replies: mode === "replies", start_personal_cycles: mode === "personal",
      });
      commentSearches[mode] = {topic: fields.topic.trim(), results: channels, started: personal_started};
      if (state.view === "neurocomments" && neurocommentsTab === mode) await render(false);
      return;
    }
    await request("neurocomments/" + paths[action], fields);
    await render(false);
    notice("Сохранено.");
  });
});
