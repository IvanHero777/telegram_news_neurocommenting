"use strict";

const accountStates = {
  new: ["Только что куплен, не использован", "neutral"],
  working: ["В работе", "good"],
  flood: ["Ограничение за флуд · отдыхает", "wait"],
  completed: ["Отдыхает, работу выполнил", "neutral"],
  blocked: ["Аккаунт заблокирован Telegram", "bad"],
};
const accountConnections = {ready: "Подключён", connecting: "Подключается",
  waiting: "Ожидает подключения", error: "Ошибка подключения", missing: "Сеанс не найден"};
const restrictionReasons = {
  FLOOD_WAIT: "Telegram ограничил частоту запросов",
  FLOOD_PREMIUM_WAIT: "Telegram ограничил частоту запросов",
  PEER_FLOOD: "Telegram ограничил отправку личных сообщений",
  USER_DEACTIVATED_BAN: "Telegram заблокировал аккаунт. Причина не указана",
  USER_BANNED_IN_CHANNEL: "Telegram запретил действие в чате. Причина не указана",
  CHAT_WRITE_FORBIDDEN: "Telegram запретил писать в чат. Причина не указана",
  CHAT_ACCESS_RESTRICTED: "Telegram ограничил доступ к чату. Причина не указана",
  SLOWMODE_WAIT: "В чате включён медленный режим",
};
const restrictionScopes = {connection: "Подключение", reply: "Ответ в мессенджере", group: "Чат", profile: "Профиль"};
const accountStats = {
  selected: null, items: [], since: null,
  overviewToken: 0, detailToken: 0, channelToken: 0,
  dialogue: null, channelCategory: "written",
};

function accountStatsView() {
  return heading("Статистика аккаунтов", "Аккаунты, купленные через эту панель",
    '<button class="btn" type="button" data-account-stats="refresh">Обновить</button>') + `
    <section class="card stack"><h2>Купленные аккаунты</h2>
      <p class="muted" id="dialogue-status" role="status"></p>
      <div id="purchased-account-list" aria-live="polite"><p class="muted">Загружаем аккаунты…</p></div></section>
    <section id="account-stats-details" class="card stack">
      <h2>Подробная статистика</h2>
      <label>Аккаунт<select id="account-stats-selection" disabled><option>Выбери аккаунт</option></select></label>
      <div id="account-stats-metrics"></div>
      <h3>Каналы</h3>
      <div id="account-stats-channel-tabs" class="actions" role="tablist"></div>
      <div id="account-channel-list"></div>
      <div id="account-restrictions"></div>
    </section>
    <dialog id="account-profile-dialog" aria-labelledby="account-profile-heading">
      <div class="dialog-head"><h2 id="account-profile-heading">Профиль аккаунта</h2>
        <button class="btn small" type="button" data-profile="close">Закрыть</button></div>
      <div class="dialog-body">
        <p class="muted" id="account-profile-status" role="status"></p>
        <form id="account-profile-names" class="card">
          <fieldset class="profile-fields stack" disabled>
            <label>Имя<input name="first_name" maxlength="64" autocomplete="off" required></label>
            <label>Фамилия<input name="last_name" maxlength="64" autocomplete="off"></label>
            <label>Описание<textarea name="about" maxlength="255" rows="3"></textarea></label>
            <button class="btn primary" type="submit">Сохранить профиль</button>
          </fieldset>
        </form>
        <form id="account-profile-avatar" class="card">
          <fieldset class="profile-fields stack" disabled>
            <div class="profile-avatar"><img id="profile-avatar-preview" alt="Фото профиля" hidden>
              <span id="profile-avatar-placeholder" class="muted">Без фото</span></div>
            <label>Новая аватарка<input name="avatar" type="file" accept="image/jpeg,image/png,image/webp" required></label>
            <p class="muted">JPEG, PNG или WebP · до 5 МБ</p>
            <button class="btn primary" type="submit">Сохранить аватарку</button>
          </fieldset>
        </form>
      </div>
    </dialog>`;
}

function renderAccountOverview() {
  const list = $("purchased-account-list");
  const select = $("account-stats-selection");
  if (!list || !select) return;
  const items = accountStats.items;
  const dialogue = accountStats.dialogue;
  const messages = {proxy: "Переписка остановлена: проверь SOCKS5 в настройках.",
    paused: "Переписка на паузе. Возобнови работу в «Очереди».",
    waiting: "Для ежедневной переписки включи как минимум два купленных аккаунта.",
    offline: "Переписка ждёт двух подключённых участников.",
    scheduled: "Переписка начнётся, когда участники подключатся.",
    running: "Дневная переписка активна · 08:00–22:00 МСК.",
    night: "Ночная пауза · до 08:00 МСК.",
    error: "Сегодняшняя переписка остановлена."};
  $("dialogue-status").textContent = [messages[dialogue?.status], dialogue?.detail].filter(Boolean).join(" ");

  if (!items.some((item) => item.account_id === accountStats.selected)) {
    accountStats.selected = items[0]?.account_id || null;
  }
  list.innerHTML = items.map((item) => `<article class="item account-stats-row">
    <div><b>${e(item.name)}</b><span class="secondary">${item.username ? e("@" + item.username) + " · " : ""}Лот №${item.item_id}</span>
      <span class="secondary">${e(accountConnections[item.connection] || item.connection)}</span>
      <span class="secondary">${item.dialogue_enabled ? `${item.dialogue_seconds >= 1800 ? "Дневной режим" : "Первые 30 минут: " + Math.floor((item.dialogue_seconds || 0) / 60) + " / 30 мин"} · ` : ""}
      ${item.dialogue_qualified ? "Допуск к рассылке получен" : "Рассылка недоступна до участия в переписке"}</span></div>
    <div class="actions">${badge(...accountStates[item.status])}
      <button type="button" class="btn small" data-dialogue-account="${e(item.account_id)}"
        data-dialogue-enabled="${item.dialogue_enabled}" aria-pressed="${item.dialogue_enabled}">
        ${item.dialogue_enabled ? "Выключить переписку" : "Включить в переписку"}</button>
      <button type="button" class="btn small" data-account-details="${e(item.account_id)}">Подробнее</button>
      ${item.connection !== "missing" ? `<button type="button" class="btn small" data-account-archive="${e(item.account_id)}">Убрать аккаунт</button>` : ""}</div>
  </article>`).join("") || '<p class="muted">Здесь появятся купленные и подключённые аккаунты.</p>';
  select.disabled = !items.length;
  select.innerHTML = items.map((item) => option(item.account_id,
    item.name + (item.username ? " · @" + item.username : " · лот №" + item.item_id), accountStats.selected)).join("")
    || option("", "Выбери аккаунт", "");
}

function renderAccountMetrics() {
  const target = $("account-stats-metrics");
  if (!target) return;
  const item = accountStats.items.find((account) => account.account_id === accountStats.selected);
  if (!item) {
    target.innerHTML = "";
    return;
  }
  const restriction = item.restriction;
  const canMark = item.status !== "blocked" && item.status !== "flood" && item.connection !== "missing";
  target.innerHTML = `<div class="account-stats-meta">
    <p class="muted">Добавлен ${e(when(item.added_at))} · Учёт чатов с ${e(when(Math.max(item.added_at, accountStats.since)))}</p>
    ${item.connection_detail ? `<p class="muted">${e(item.connection_detail)}</p>` : ""}
    ${restriction ? `<p class="muted">${e(restrictionReasons[restriction.code])}${restriction.until ? " · до " + e(when(restriction.until)) : ""}</p>` : ""}
    <div class="account-stats-counts">
      ${metric("Чатов, в которые вступил", item.joined)}
      ${metric("Сообщений в чатах", item.group_sent)}
      ${metric("Личных ответов из панели", item.private_sent)}
    </div>
    <div class="account-stats-counts">
      ${metric("Вступления в каналы", item.joined_channels || 0)}
      ${metric("Подтверждённые комментарии", item.channel_replies || 0)}
      ${metric("С комментарием", item.written_channels || 0)}
      ${metric("Без подтверждённого ответа", item.failed_channels || 0)}
      ${metric("Из них по таймауту", item.timeout_channels || 0)}
    </div>
    ${item.connection === "ready" ? '<button type="button" class="btn" data-profile="open">Редактировать профиль</button>' : ""}
    ${canMark ? `<div class="actions">
      ${item.status !== "working" ? '<button class="btn" type="button" data-account-stats="working">Отметить «В работе»</button>' : ""}
      ${item.status === "working" ? '<button class="btn" type="button" data-account-stats="completed">Работу выполнил</button>' : ""}
    </div>` : ""}
  </div>`;
}

function renderChannelTabs() {
  const tabs = $("account-stats-channel-tabs");
  if (!tabs) return;
  const item = accountStats.items.find((account) => account.account_id === accountStats.selected);
  if (!item) { tabs.innerHTML = ""; return; }
  const active = accountStats.channelCategory || "written";
  tabs.innerHTML = `
    <button type="button" class="btn small ${active === "written" ? "primary" : ""}"
      data-channel-category="written">С комментарием · ${item.written_channels || 0}</button>
    <button type="button" class="btn small ${active === "failed" ? "primary" : ""}"
      data-channel-category="failed">Без подтверждённого ответа · ${item.failed_channels || 0}</button>`;
}

async function refreshAccountRestrictions() {
  const target = $("account-restrictions");
  const selected = accountStats.selected;
  const token = ++accountStats.detailToken;
  if (!target) return;
  if (!selected) {
    target.innerHTML = "";
    return;
  }
  const {restrictions} = await request("account-stats/" + selected);
  if (token !== accountStats.detailToken || $("account-restrictions") !== target) return;
  const list = restrictions.map((item) => `<article class="item"><div>
    <b>${e(restrictionReasons[item.code] || item.code)}</b>
    <span class="secondary">${e(item.code)} · ${e(restrictionScopes[item.scope] || item.scope)}
      ${item.peer_id ? " · ID " + e(item.peer_id) : ""}</span></div>
    <span class="secondary">${e(when(item.happened))}
      ${item.until ? `<br>До ${e(when(item.until))}` : ""}</span></article>`).join("");
  target.innerHTML = '<h3>Последние ограничения Telegram</h3>' + (list || '<p class="muted">Ограничений не зафиксировано.</p>');
}

async function refreshChannelList() {
  const target = $("account-channel-list");
  const selected = accountStats.selected;
  const category = accountStats.channelCategory || "written";
  const token = ++accountStats.channelToken;
  if (!target) return;
  if (!selected) { target.innerHTML = ""; return; }
  const {items} = await request("account-stats/" + selected + "/channels?category=" + category);
  if (token !== accountStats.channelToken || $("account-channel-list") !== target) return;
  const heading = category === "written"
    ? "Каналы с подтверждённым комментарием"
    : "Завершённые циклы без подтверждённых комментариев";
  const list = items.map((item) => `<article class="item"><div>
    <b>${e(item.title || item.channel_id)}</b>
    <span class="secondary">${item.username ? e("@" + item.username) + " · " : ""}ID ${e(item.channel_id)}
      · Ответы ${fmt(item.successful_replies)} / 2</span>
    ${item.detail ? `<span class="secondary">${e(item.detail)}</span>` : ""}</div>
    <span class="secondary">${e(item.finished_at ? when(item.finished_at) : "В процессе")}</span></article>`).join("");
  target.innerHTML = list || `<p class="muted">${heading} не найдены.</p>`;
}

async function refreshAccountStats() {
  const target = $("purchased-account-list");
  if (!target) return;
  const token = ++accountStats.overviewToken;
  const data = await request("account-stats");
  if (token !== accountStats.overviewToken || $("purchased-account-list") !== target) return;
  const stamp = JSON.stringify(data);
  if (target.dataset.stamp !== stamp) {
    target.dataset.stamp = stamp;
    accountStats.items = data.accounts;
    accountStats.since = data.since;
    accountStats.dialogue = data.dialogue;
    renderAccountOverview();
    renderAccountMetrics();
    renderChannelTabs();
  }
  await Promise.all([refreshAccountRestrictions(), refreshChannelList()]);
}

async function selectAccountStats(id, scroll) {
  accountStats.selected = id;
  const select = $("account-stats-selection");
  if (!select) {
    document.querySelector('[data-view="account-stats"]').click();
    return;
  }
  select.value = id;
  $("account-restrictions").innerHTML = "";
  $("account-channel-list").innerHTML = "";
  renderAccountMetrics();
  renderChannelTabs();
  if (scroll) $("account-stats-details").scrollIntoView({block: "start"});
  await Promise.all([refreshAccountRestrictions(), refreshChannelList()]);
}

document.addEventListener("change", (event) => {
  if (event.target.id === "account-stats-selection") {
    perform(null, () => selectAccountStats(event.target.value, false));
  }
});

document.addEventListener("click", (event) => {
  const categoryButton = event.target.closest("[data-channel-category]");
  if (categoryButton) {
    accountStats.channelCategory = categoryButton.dataset.channelCategory;
    perform(categoryButton, async () => {
      await refreshChannelList();
      renderChannelTabs();
    });
    return;
  }
  const dialogueButton = event.target.closest("[data-dialogue-account]");
  if (dialogueButton) {
    perform(dialogueButton, async () => {
      const id = dialogueButton.dataset.dialogueAccount;
      await request("account-stats/" + id + "/dialogue", {enabled: dialogueButton.dataset.dialogueEnabled !== "true"});
      await refreshAccountStats();
    });
    return;
  }
  const archive = event.target.closest("[data-account-archive]");
  if (archive) {
    if (window.confirm("Убрать аккаунт из работы и сохранить его сессию в архиве?")) {
      perform(archive, async () => {
        await request("account-stats/" + archive.dataset.accountArchive + "/archive", {});
        await refreshAccountStats();
      });
    }
    return;
  }
  const detail = event.target.closest("[data-account-details]");
  if (detail) {
    perform(detail, () => selectAccountStats(detail.dataset.accountDetails, true));
    return;
  }
  const button = event.target.closest("[data-account-stats]");
  if (!button || button.disabled) return;
  perform(button, async () => {
    const status = button.dataset.accountStats;
    if (status !== "refresh") {
      await request("account-stats/" + accountStats.selected + "/work", {status});
    }
    await refreshAccountStats();
  });
});

setInterval(() => refreshAccountStats().catch(() => {}), 12000);


let profilePhotoUrl;
let profilePhotoToken = 0;
let profileEditorEpoch = 0;

function showProfilePhoto(blob) {
  if (profilePhotoUrl) URL.revokeObjectURL(profilePhotoUrl);
  profilePhotoUrl = blob ? URL.createObjectURL(blob) : null;
  const image = $("profile-avatar-preview");
  if (!image) return;
  if (profilePhotoUrl) image.src = profilePhotoUrl;
  else image.removeAttribute("src");
  image.hidden = !profilePhotoUrl;
  $("profile-avatar-placeholder").hidden = Boolean(profilePhotoUrl);
}

function profilePath(id, field) {
  return "account-stats/" + encodeURIComponent(id) + "/" + field;
}

async function loadProfilePhoto(popup, id) {
  const token = ++profilePhotoToken;
  const response = await fetch(apiBase + profilePath(id, "avatar"), {headers: telegramHeaders});
  if (!response.ok) throw new Error((await response.json()).error || "Не удалось загрузить аватарку.");
  const blob = response.status === 204 ? null : await response.blob();
  if (popup.open && popup.dataset.accountId === id && token === profilePhotoToken) showProfilePhoto(blob);
}

async function openAccountProfile() {
  const popup = $("account-profile-dialog");
  const id = accountStats.selected;
  const names = $("account-profile-names");
  const avatar = $("account-profile-avatar");
  const message = $("account-profile-status");
  popup.dataset.accountId = id;
  const epoch = ++profileEditorEpoch;
  popup.addEventListener("close", () => {
    profilePhotoToken++;
    if (epoch === profileEditorEpoch) showProfilePhoto(null);
  }, {once: true});
  names.reset();
  avatar.reset();
  names.querySelector("fieldset").disabled = true;
  avatar.querySelector("fieldset").disabled = true;
  message.textContent = "Загружаем профиль…";
  showProfilePhoto(null);
  popup.showModal();
  try {
    const profile = await request(profilePath(id, "profile"));
    if (!popup.open || epoch !== profileEditorEpoch) return;
    names.elements.first_name.value = profile.first_name;
    names.elements.last_name.value = profile.last_name;
    names.elements.about.value = profile.about || '';
    names.querySelector("fieldset").disabled = false;
    avatar.querySelector("fieldset").disabled = false;
    message.textContent = "";
    if (profile.has_avatar) await loadProfilePhoto(popup, id);
  } catch (error) {
    if (popup.open && epoch === profileEditorEpoch) message.textContent = error.message;
  }
}

document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-profile]");
  if (!button) return;
  if (button.dataset.profile === "open") perform(button, openAccountProfile);
  else $("account-profile-dialog").close();
});

document.addEventListener("change", (event) => {
  if (event.target.form?.id !== "account-profile-avatar") return;
  profilePhotoToken++;
  const file = event.target.files[0];
  if (!file) return;
  const message = $("account-profile-status");
  if (file.size > 5 * 1024 * 1024) {
    event.target.value = "";
    message.textContent = "Файл больше 5 МБ.";
    return;
  }
  message.textContent = "";
  showProfilePhoto(file);
});

document.addEventListener("submit", (event) => {
  const form = event.target;
  const changeNames = form.id === "account-profile-names";
  if (!changeNames && form.id !== "account-profile-avatar") return;
  event.preventDefault();
  const popup = $("account-profile-dialog");
  const id = popup.dataset.accountId;
  const epoch = profileEditorEpoch;
  const fieldset = form.querySelector("fieldset");
  const fields = new FormData(form);
  const message = $("account-profile-status");
  perform(event.submitter, async () => {
    fieldset.disabled = true;
    try {
      message.textContent = "Сохраняем в Telegram…";
      if (changeNames) {
        const saved = await request(profilePath(id, "profile"), Object.fromEntries(fields));
        if (popup.open && epoch === profileEditorEpoch) {
          form.elements.first_name.value = saved.first_name;
          form.elements.last_name.value = saved.last_name;
          form.elements.about.value = saved.about || "";
          message.textContent = "Профиль сохранён.";
        }
        refreshAccountStats().catch(() => {});
      } else {
        const file = fields.get("avatar");
        const response = await fetch(apiBase + profilePath(id, "avatar"), {method: "POST",
          headers: {...telegramHeaders, "X-Outreach-Request": "1", "Content-Type": "application/octet-stream"},
          body: file});
        const result = await response.json();
        if (!response.ok) throw new Error(result.error);
        if (popup.open && epoch === profileEditorEpoch) {
          form.reset();
          message.textContent = "Аватарка сохранена.";
          loadProfilePhoto(popup, id).catch(() => {});
        }
      }
    } catch (error) {
      if (popup.open && epoch === profileEditorEpoch) message.textContent = error.message;
    } finally {
      if (popup.open && epoch === profileEditorEpoch) fieldset.disabled = false;
    }
  });
});
