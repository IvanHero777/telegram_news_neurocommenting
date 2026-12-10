"use strict";

let workingOffset = 0;
let workingView = "all";
const campaignLevels = {high: "Спам", medium: "Мало спама", low: "Без спама"};
const campaignStates = {
  joining: "Вступление проверяется", pending: "Заявка отправлена", joined: "Вступил",
  retry: "Вступление будет повторено", join_review: "Проверь вступление",
  pending_review: "Проверь статус заявки", duplicate: "Чат уже подключён",
  active: "В работе", sending: "Отправляет", removed: "Удалили из группы",
  forbidden: "Запретили писать", attention: "Проверь доставку", invalid: "Недоступен",
  subscription: "Требуется подписка", subscription_pending: "Ожидаем вступления в канал",
  confirm: "Проверка подписки", waiting_access: "Ждём разрешения писать", delivery: "Проверка доставки",
};

const campaignSelections = new WeakMap();

function campaignEditorHtml(text, ranges = []) {
  let html = "";
  let index = 0;
  for (const [start, end] of ranges) {
    html += e(text.slice(index, start)) + "<b>" + e(text.slice(start, end)) + "</b>";
    index = end;
  }
  return html + e(text.slice(index));
}

function readCampaignEditor(editor) {
  let text = "";
  const bold = [];
  function append(value, styled) {
    if (!value) return;
    const start = text.length;
    text += value;
    if (styled) {
      const previous = bold.at(-1);
      if (previous?.[1] === start) previous[1] = text.length;
      else bold.push([start, text.length]);
    }
  }

  function readChildren(parent, styled) {
    let previous;
    for (const node of parent.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) {
        if (previous?.block && !text.endsWith("\n")) append("\n", false);
        append(node.data, styled);
        if (node.data) previous = {block: false};
        continue;
      }
      if (node.nodeType !== Node.ELEMENT_NODE) continue;
      if (node.tagName === "BR") {
        if (node.nextSibling) {
          append("\n", styled);
          previous = {block: false};
        }
        continue;
      }
      const block = node.tagName === "DIV" || node.tagName === "P";
      if (previous && (block || previous.block)) append("\n", false);
      const weight = node.style.fontWeight;
      const isBold = weight ? weight === "bold" || Number(weight) >= 600
        : styled || ["B", "STRONG"].includes(node.tagName);
      readChildren(node, isBold);
      previous = {block};
    }
  }

  readChildren(editor, false);
  return {text, bold};
}

function styleCampaignSelection(entry, action) {
  const editor = entry.querySelector("[data-campaign-text]");
  const selection = window.getSelection();
  const current = selection.rangeCount ? selection.getRangeAt(0) : null;
  const range = current && editor.contains(current.commonAncestorContainer)
    ? current : campaignSelections.get(editor);
  if (!range || range.collapsed || !editor.contains(range.commonAncestorContainer)) {
    throw new Error("Сначала выдели фрагмент текста.");
  }
  editor.focus();
  selection.removeAllRanges();
  selection.addRange(range);
  if (action === "text-bold") {
    if (!document.queryCommandState("bold")) document.execCommand("bold");
  } else {
    document.execCommand("removeFormat");
  }
}

document.addEventListener("selectionchange", () => {
  const selection = window.getSelection();
  if (!selection?.rangeCount) return;
  const range = selection.getRangeAt(0);
  const node = range.commonAncestorContainer;
  const editor = (node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement)
    ?.closest("[data-campaign-text]");
  if (editor) campaignSelections.set(editor, range.cloneRange());
});

document.addEventListener("mousedown", (event) => {
  if (event.target.closest("[data-campaign-format]")) event.preventDefault();
});

document.addEventListener("paste", (event) => {
  if (!event.target.closest("[data-campaign-text]")) return;
  event.preventDefault();
  document.execCommand("insertText", false, event.clipboardData.getData("text/plain"));
});

document.addEventListener("drop", (event) => {
  if (event.target.closest("[data-campaign-text]")) event.preventDefault();
});

function campaignEntry(item, index) {
  return `<section class="card stack" data-campaign-entry data-photo="${e(item.photo)}">
    <label id="campaign-text-label-${index}">${index ? "Вариант " + index : "Основное сообщение"}</label>
    <div class="campaign-text-box">
      <div class="actions campaign-format" role="group" aria-label="Формат выделенного текста">
        <button type="button" class="btn small" data-campaign-format data-campaign-action="text-bold"><b>Жирный</b></button>
        <button type="button" class="btn small" data-campaign-format data-campaign-action="text-plain">Обычный</button>
      </div>
      <div id="${index ? "draft-variant-" + index : "draft-input"}" class="campaign-editor"
        data-campaign-text data-variant="${Boolean(index)}" contenteditable="true" role="textbox"
        aria-multiline="true" aria-labelledby="campaign-text-label-${index}">${campaignEditorHtml(item.text, item.bold)}</div>
    </div>
    <div class="actions">
      <label>Картинка<input type="file" accept="image/jpeg,image/png,image/webp" data-campaign-upload></label>
      <button type="button" class="btn small" data-campaign-action="remove-photo" ${item.photo ? "" : "hidden"}>Убрать картинку</button>
    </div>
    ${index ? `<label class="check"><input type="checkbox" data-campaign-inherit ${item.inherit === false ? "" : "checked"}>
      Использовать основную картинку, если своя не задана</label>` : ""}
    <div data-campaign-image></div>
  </section>`;
}

async function campaignPanel() {
  const data = await request("campaign");
  const enabled = data.accounts.filter((item) => item.enabled).length;
  return heading("Кампания", "Подготовь публикацию и выбери аккаунты для рассылки.") +
    `<div class="stack">
      <section class="card stack">
        <h2>Запуск рассылки</h2>
        <p class="muted">${fmt(data.eligible)} чатов для автоподбора · ${fmt(enabled)} активных аккаунтов</p>
        ${enabled || data.paused ? `<div class="actions">
          <button type="button" class="btn" aria-pressed="${data.paused}" data-campaign-action="toggle-pause">
            ${data.paused ? "Снять паузу" : "Поставить на паузу"}
          </button>
        </div>` : ""}
        ${!data.proxy_ready ? '<p class="muted">Ждём восстановления SOCKS5. Работа продолжится после подключения.</p>' : ""}
        ${!data.eligible ? '<p class="muted">В каталоге нет чатов, доступных для автоподбора.</p>' : ""}
        ${data.accounts.map((item) => `<label class="check">
          <input type="checkbox" data-campaign-account value="${e(item.account_id)}" ${item.enabled ? "checked" : ""}>
          ${e(item.name)} · ${fmt(item.joined_today)} / ${fmt(data.join_limit)} чатов с подтверждённым первым постом сегодня${!item.qualified ? " · ждёт переписки" : ""}${item.connection !== "ready" ? " · отключён" : ""}
          ${item.rest_until > Date.now() / 1000
            ? " · " + e(item.rest_reason) + " до " + e(when(item.rest_until))
            : " · посты за цикл: " + Object.entries(data.post_targets).map(([level, target]) =>
              e(campaignLevels[level]) + " " + fmt(item.cycle_posts[level] || 0) + "/" + fmt(target)).join(", ")}
        </label>`).join("") || '<p class="muted">Купленные аккаунты появятся здесь.</p>'}
        <p class="muted">Для первого запуска нужны минимум три аккаунта с допуском к рассылке.</p>
        <div class="actions">
          <button type="button" class="btn primary" data-campaign-action="start-selected">Запустить для выбранных</button>
          <button type="button" class="btn" data-campaign-action="start-all">Запустить для всех</button>
          ${enabled ? '<button type="button" class="btn" data-campaign-action="stop">Остановить рассылку</button>' : ""}
        </div>
      </section>
      <div id="campaign-base">${campaignEntry(data.base, 0)}</div>
      <div class="actions">
        <button type="button" class="btn primary" data-campaign-action="save">Сохранить кампанию</button>
        <button type="button" class="btn" data-campaign-action="generate">Сгенерировать 10 похожих вариантов</button>
        <button type="button" class="btn" data-campaign-action="add-variant">Добавить вариант</button>
      </div>
      <p class="muted">При каждой отправке выбирается случайный сохранённый вариант.</p>
      <div id="campaign-variants" class="stack">${data.variants.map((item, i) => campaignEntry(item, i + 1)).join("")}</div>
    ${campaign()}</div>`;
}

async function workingChats() {
  const posting = workingView === "posting";
  const data = await request("working-chats?" + new URLSearchParams({offset: workingOffset, view: workingView}));
  const description = posting
    ? `Чатов с подтверждёнными публикациями — ${fmt(data.total)}.`
    : `Чатов с историей вступлений и заявок — ${fmt(data.total)}.`;
  const tabs = `<div class="actions" role="group" aria-label="Список чатов">
    <button class="btn ${posting ? "" : "primary"}" aria-pressed="${!posting}" data-campaign-action="working-all">Все вступления</button>
    <button class="btn ${posting ? "primary" : ""}" aria-pressed="${posting}" data-campaign-action="working-posting">Активный постинг</button>
  </div>`;
  const pagination = `<div class="actions">
    ${workingOffset ? '<button class="btn" data-campaign-action="working-prev">Назад</button>' : ""}
    ${workingOffset + 40 < data.total ? '<button class="btn" data-campaign-action="working-next">Дальше</button>' : ""}
  </div>`;
  const header = heading("Работающие чаты", description,
    '<button class="btn" data-campaign-action="working-refresh">Обновить</button>') + tabs;
  if (posting) {
    const rows = data.items.map((item) => `<tr>
      <td><a href="${e(item.url)}" target="_blank" rel="noopener noreferrer">${e(item.title)}</a></td>
      <td>${e(item.name)}</td><td class="num">${fmt(item.posts)}</td>
      <td>${e(when(item.last_confirmed))}</td>
      <td>${e(item.state === "active" ? when(item.next_at) : campaignStates[item.state])}</td>
    </tr>`).join("");
    return header + `<div class="stack">
      ${data.paused ? '<p class="muted">Кампания на паузе.</p>' : !data.proxy_ready ? '<p class="muted">Ждём восстановления SOCKS5.</p>' : ""}
      <div class="card table-card">${rows ? `<div class="table-scroll"><table>
        <thead><tr><th>Чат</th><th>Аккаунт</th><th>Доставлено</th><th>Последняя публикация</th><th>Следующая отправка</th></tr></thead>
        <tbody>${rows}</tbody></table></div>` : '<p class="empty">Здесь появятся чаты активной кампании после подтверждения доставки.</p>'}</div>
      ${pagination}</div>`;
  }
  return header + `<div class="stack">
      ${data.items.map((group) => `<section class="card stack">
        <h2><a href="${e(group.url)}" target="_blank" rel="noopener noreferrer">${e(group.title)}</a></h2>
        ${group.accounts.map((account) => `<div class="stack">
          <div class="actions"><strong>${e(account.name)}</strong>
            ${badge(campaignStates[account.state] || account.state, account.state === "active" ? "good" : "neutral")}
            ${account.level ? badge(campaignLevels[account.level]) : ""}</div>
          <div class="muted">${account.detail ? e(account.detail) + " · " : ""}
            ${account.last_sent ? "Последняя отправка " + e(when(account.last_sent)) + " · " : ""}
            ${["active", "pending", "subscription_pending", "waiting_access"].includes(account.state) ? "Следующая проверка или отправка " + e(when(account.next_at)) : ""}</div>
        </div>`).join("")}
      </section>`).join("") || '<p class="empty">Здесь появятся заявки, вступления и статус каждого аккаунта в чате.</p>'}
      ${pagination}
    </div>`;
}

const campaignPhotoUrls = new Set();
const campaignPhotoState = new WeakMap();

function releaseCampaignPhotos() {
  for (const url of campaignPhotoUrls) URL.revokeObjectURL(url);
  campaignPhotoUrls.clear();
}

async function showCampaignPhoto(entry) {
  const key = entry.dataset.photo;
  const slot = entry.querySelector("[data-campaign-image]");
  const previous = campaignPhotoState.get(slot);
  if (previous) {
    URL.revokeObjectURL(previous);
    campaignPhotoUrls.delete(previous);
    campaignPhotoState.delete(slot);
  }
  slot.replaceChildren();
  entry.querySelector('[data-campaign-action="remove-photo"]').hidden = !key;
  if (!key) return;
  const response = await fetch(apiBase + "campaign/photo/" + key, {headers: telegramHeaders});
  if (!response.ok || !entry.isConnected || entry.dataset.photo !== key) return;
  const blob = await response.blob();
  if (!entry.isConnected || entry.dataset.photo !== key) return;
  const url = URL.createObjectURL(blob);
  campaignPhotoState.set(slot, url);
  campaignPhotoUrls.add(url);
  const image = new Image();
  image.alt = "Картинка к публикации";
  image.className = "campaign-image";
  image.src = url;
  slot.replaceChildren(image);
}

function campaignEntries() {
  return Array.from(main.querySelectorAll("[data-campaign-entry]"));
}

async function saveCampaign() {
  const [base, ...variants] = campaignEntries().map((entry) => ({
    ...readCampaignEditor(entry.querySelector("[data-campaign-text]")),
    photo: entry.dataset.photo,
    inherit: entry.querySelector("[data-campaign-inherit]")?.checked ?? true,
  }));
  await request("campaign", {base, variants});
}

document.addEventListener("change", (event) => {
  const input = event.target.closest("[data-campaign-upload]");
  if (!input?.files?.length) return;
  const entry = input.closest("[data-campaign-entry]");
  perform(input, async () => {
    if (input.files[0].size > 5 * 1024 * 1024) throw new Error("Выбери картинку до 5 МБ.");
    const response = await fetch(apiBase + "campaign/photo", {
      method: "POST", headers: {...telegramHeaders, "X-Outreach-Request": "1"},
      body: input.files[0],
    });
    const result = await response.json();
    input.value = "";
    if (!response.ok) throw new Error(result.error || "Картинку не удалось загрузить.");
    entry.dataset.photo = result.photo;
    await showCampaignPhoto(entry);
  });
});

document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-campaign-action]");
  if (!button) return;
  perform(button, async () => {
    const action = button.dataset.campaignAction;
    if (action.startsWith("working-")) {
      if (action === "working-all" || action === "working-posting") {
        workingView = action.slice("working-".length);
        workingOffset = 0;
      }
      if (action === "working-prev") workingOffset = Math.max(0, workingOffset - 40);
      if (action === "working-next") workingOffset += 40;
      await render(false);
    } else if (action === "text-bold" || action === "text-plain") {
      styleCampaignSelection(button.closest("[data-campaign-entry]"), action);
    } else if (action === "remove-photo") {
      const entry = button.closest("[data-campaign-entry]");
      entry.dataset.photo = "";
      await showCampaignPhoto(entry);
    } else if (action === "add-variant") {
      const index = campaignEntries().length;
      if (index > 10) throw new Error("Доступно до десяти вариантов.");
      $("campaign-variants").insertAdjacentHTML("beforeend", campaignEntry({text: "", photo: ""}, index));
      campaignEntries().at(-1).querySelector("[data-campaign-text]").focus();
    } else if (action === "generate") {
      const [base, ...existing] = campaignEntries();
      const label = button.textContent;
      button.textContent = "Генерируем варианты…";
      let result;
      try {
        const {text} = readCampaignEditor(base.querySelector("[data-campaign-text]"));
        result = await request("campaign/generate", {text});
      } finally {
        button.textContent = label;
      }
      if (!button.isConnected) return;
      $("campaign-variants").innerHTML = result.variants.map((text, index) =>
        campaignEntry({text, photo: existing[index]?.dataset.photo || "",
          inherit: existing[index]?.querySelector("[data-campaign-inherit]")?.checked ?? true}, index + 1)).join("");
      for (const entry of campaignEntries().slice(1)) showCampaignPhoto(entry).catch((error) => notice(error.message, true));
      notice("Готово. Отредактируй варианты и сохрани кампанию.");
    } else if (action === "save") {
      await saveCampaign();
      await summary();
      notice("Кампания сохранена.");
    } else if (action === "toggle-pause") {
      const paused = button.getAttribute("aria-pressed") !== "true";
      await request("settings", {paused});
      button.setAttribute("aria-pressed", String(paused));
      button.textContent = paused ? "Снять паузу" : "Поставить на паузу";
      notice(paused ? "Кампания на паузе." : "Пауза снята.");
    } else if (action === "stop") {
      await request("campaign/stop", {});
      await render();
      notice("Рассылка остановлена.");
    } else {
      const accounts = Array.from(main.querySelectorAll("[data-campaign-account]:checked"), (input) => input.value);
      const all = action === "start-all";
      if (!all && !accounts.length) throw new Error("Выбери хотя бы один аккаунт.");
      await saveCampaign();
      const result = await request("campaign/start", {all, accounts});
      await render();
      notice("Рассылка запущена. Аккаунтов — " + fmt(result.started));
    }
  });
});
