"use strict";

const countryNames = new Intl.DisplayNames(["ru"], {type: "region", fallback: "code"});
const countryCodes = "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS XK YE YT ZA ZM ZW".split(" ");
const countries = countryCodes.map((code) => [code, countryNames.of(code)])
  .sort((first, second) => first[1].localeCompare(second[1], "ru"));
const registrationTypes = {autoreg: "Авторег", self_registration: "Саморег"};
const shopStates = {buying: "Покупается", importing: "Подключается", purchased: "Куплен",
  connected: "Добавлен в аккаунты", failed: "Покупка отклонена", uncertain: "Проверь заказ на LZT"};
const shopMoney = new Intl.NumberFormat("ru-RU", {style: "currency", currency: "RUB", maximumFractionDigits: 2});
const shopDate = new Intl.DateTimeFormat("ru-RU", {timeZone: "Europe/Moscow", dateStyle: "medium"});
const shop = {filters: {}, page: 1, catalog: null, quote: null, searchToken: 0, balanceToken: 0};

function shopView() {
  const f = shop.filters;
  return heading("Купить аккаунты", "Каталог Telegram-аккаунтов с LZT Market") + `
    <section class="card stack">
      <div class="actions shop-balance-header"><h2>Баланс LZT Market</h2>
        <button class="btn small" type="button" data-shop="balance">Обновить</button></div>
      <div id="shop-balance" class="shop-balance" aria-live="polite"><span class="muted">Загружаем баланс…</span></div>
    </section>
    <section class="card stack">
      <form id="shop-filters" class="shop-filters">
        <label>Страна<select name="country">${option("", "Все страны", f.country || "")}
          ${countries.map(([code, name]) => option(code, name, f.country)).join("")}</select></label>
        <label>Telegram Premium<select id="shop-premium" name="premium">
          ${option("", "Любой", f.premium || "")}${option("yes", "С Premium", f.premium)}${option("no", "Без Premium", f.premium)}</select></label>
        <label>Premium действует минимум до<input id="shop-premium-until" name="premium_until" type="date"
          value="${e(f.premium_until)}" ${f.premium === "yes" ? "" : "disabled"}></label>
        <label>Тип регистрации<select name="origin">${option("", "Авторег и саморег", f.origin || "")}
          ${Object.entries(registrationTypes).map(([value, label]) => option(value, label, f.origin)).join("")}</select></label>
        <label>Цена от, ₽<input name="pmin" type="number" inputmode="decimal" min="0.01" step="0.01" value="${e(f.pmin)}"></label>
        <label>Цена до, ₽<input name="pmax" type="number" inputmode="decimal" min="0.01" step="0.01" value="${e(f.pmax)}"></label>
        <button class="btn primary" type="submit">Найти аккаунты</button>
      </form>
      <div id="shop-results" aria-live="polite"></div>
    </section>
    <section class="card stack"><h2>Заказы панели</h2><div id="shop-orders"></div></section>`;
}

function premiumLabel(item) {
  if (item.premium === false) return "Без Premium";
  if (item.premium !== true) return "Статус Premium не указан";
  return item.premium_expires ? "Premium до " + shopDate.format(item.premium_expires * 1000) : "Premium · дата не указана";
}

function renderShopResults() {
  const target = $("shop-results");
  if (!target || !shop.catalog) return;
  const {items, page, has_next} = shop.catalog;
  const rows = items.map((item) => `<article class="item shop-item">
    <div><b>${e(item.title)}</b><span class="secondary">${e(item.country ? countryNames.of(item.country) : "Страна не указана")}
      · ${e(registrationTypes[item.origin])} · ${e(premiumLabel(item))}</span></div>
    <div class="actions"><strong>${e(shopMoney.format(item.price))}</strong>
      <button class="btn small" type="button" data-shop="quote" data-item="${item.id}">Купить</button></div>
  </article>`).join("");
  target.innerHTML = (rows || '<p class="empty">На этой странице нет подходящих лотов.</p>') +
    ((page > 1 || has_next) ? `<div class="paging"><span>Страница ${page}</span><div class="actions">
      <button class="btn small" data-shop="previous" ${page > 1 ? "" : "disabled"}>Назад</button>
      <button class="btn small" data-shop="next" ${has_next ? "" : "disabled"}>Далее</button></div></div>` : "");
}

async function searchShop(page) {
  const target = $("shop-results");
  const token = ++shop.searchToken;
  target.innerHTML = '<p class="empty">Загружаем предложения LZT Market…</p>';
  try {
    const query = new URLSearchParams({...shop.filters, page});
    const result = await request("lzt/search?" + query);
    if (token !== shop.searchToken || $("shop-results") !== target) return;
    shop.page = page;
    shop.catalog = result;
    renderShopResults();
  } catch (error) {
    if (token === shop.searchToken && $("shop-results") === target) {
      target.textContent = error.message;
    }
  }
}

function displayShopMoney(amount, currency) {
  return currency === "RUB" ? shopMoney.format(amount) : amount + " " + currency;
}

async function refreshShopBalance() {
  const target = $("shop-balance");
  if (!target) return;
  const token = ++shop.balanceToken;
  try {
    const {wallets} = await request("lzt/balance");
    if (token !== shop.balanceToken || $("shop-balance") !== target) return;
    target.innerHTML = wallets.map((wallet) => `<div><span class="secondary">${e(wallet.name)}</span>
      <strong>${e(displayShopMoney(wallet.amount, wallet.currency))}</strong></div>`).join("");
  } catch (error) {
    if (token === shop.balanceToken && $("shop-balance") === target) target.textContent = error.message;
  }
}

async function refreshShopOrders() {
  const target = $("shop-orders");
  if (!target) return;
  const {orders} = await request("accounts");
  if ($("shop-orders") !== target) return;
  const stamp = JSON.stringify(orders);
  if (target.dataset.stamp === stamp) return;
  if (target.dataset.stamp !== undefined) refreshShopBalance();
  target.dataset.stamp = stamp;
  target.innerHTML = orders.map((order) => `<div class="item"><div>
    <a href="https://lzt.market/${Number(order.item_id)}/" target="_blank" rel="noopener noreferrer">Лот №${Number(order.item_id)}</a>
    <span class="secondary">${e(shopStates[order.state])}${order.detail ? " · " + e(order.detail) : ""}</span></div>
    ${order.state === "purchased" ? `<button class="btn small" data-shop="retry" data-item="${Number(order.item_id)}">Повторить подключение</button>` : ""}
    ${order.state === "connected" && order.account_id ? `<button type="button" class="btn small"
      data-account-details="${e(order.account_id)}">Статистика</button>` : ""}
  </div>`).join("") || '<p class="muted">Заказов пока нет.</p>';
}

function mountShop() {
  refreshShopBalance();
  if (shop.catalog) renderShopResults();
  else searchShop(shop.page);
  refreshShopOrders().catch((error) => notice(error.message, true));
}

document.addEventListener("change", (event) => {
  if (event.target.id !== "shop-premium") return;
  const date = $("shop-premium-until");
  date.disabled = event.target.value !== "yes";
  if (date.disabled) date.value = "";
});

document.addEventListener("submit", (event) => {
  if (event.target.id !== "shop-filters") return;
  event.preventDefault();
  shop.filters = Object.fromEntries(new FormData(event.target));
  shop.catalog = null;
  shop.page = 1;
  perform(event.submitter, () => searchShop(1));
});

document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-shop]");
  if (!button || button.disabled) return;
  const purchaseDialog = $("shop-dialog");
  const itemId = button.dataset.item;
  const actions = {
    balance: refreshShopBalance,
    previous: () => searchShop(shop.page - 1),
    next: () => searchShop(shop.page + 1),
    quote: async () => {
      const quote = await request("lzt/quote", {item_id: itemId});
      if (!$("shop-results")) return;
      shop.quote = quote;
      const wallet = quote.wallet;
      $("shop-confirm-text").textContent = `Лот №${quote.item_id} · ${displayShopMoney(quote.price, quote.currency)}\nКошелёк: ${wallet.name}\nБаланс: ${displayShopMoney(wallet.amount, wallet.currency)}`;
      purchaseDialog.showModal();
    },
    close: () => purchaseDialog.close(),
    confirm: async () => {
      const result = await request("lzt/confirm", {nonce: shop.quote.nonce});
      shop.quote = null;
      purchaseDialog.close();
      notice("Заказ №" + result.item_id + " принят.");
      await refreshShopOrders();
    },
    retry: async () => {
      await request("lzt/retry", {item_id: Number(itemId)});
      await refreshShopOrders();
    },
  };
  if (actions[button.dataset.shop]) perform(button, actions[button.dataset.shop]);
});

setInterval(() => refreshShopOrders().catch(() => {}), 5000);
