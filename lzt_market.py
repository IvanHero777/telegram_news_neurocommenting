"""LZT Market access for operator-confirmed purchases."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import getpass
import json
import os
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode

from proxy_gate import ProxyBlocked
from telegram_bot import credentials, reveal_secret, protect_secret, normalize_proxy, proxy_curl


BASE_URL = "https://api.lzt.market"
REGISTRATION_TYPES = ("autoreg", "self_registration")
MOSCOW = timezone(timedelta(hours=3))


class MarketError(Exception):
    pass


@dataclass(frozen=True)
class Wallet:
    id: int | None
    name: str
    amount: Decimal
    currency: str

    def display(self):
        return {"name": self.name, "amount": format(self.amount, "f"), "currency": self.currency}


def wallet_amount(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise MarketError("LZT не вернул остаток кошелька.") from None
    if not result.is_finite():
        raise MarketError("LZT вернул некорректный остаток кошелька.")
    return result


def market_price(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise MarketError("Укажи корректную цену в рублях.") from None
    if not result.is_finite() or not Decimal("0.01") <= result <= Decimal("1000000000"):
        raise MarketError("Цена должна быть от 0,01 ₽.")
    return result


class PurchaseUncertain(MarketError):
    pass


def market_token(data):
    token = os.environ.get("LZT_TOKEN")
    if token is None:
        path = data / "lzt-token.dat"
        token = reveal_secret(path.read_text(encoding="ascii")) if path.is_file() else ""
    return token.strip()


def configure_market(data):
    token = getpass.getpass("Токен LZT Market: ").strip()
    Market(token, credentials(data)[1]).check()
    data.mkdir(parents=True, exist_ok=True)
    encrypted = protect_secret(token)
    with NamedTemporaryFile(mode="w", encoding="ascii", dir=data, delete=False) as file:
        staging = file.name
        file.write(encrypted)
    try:
        os.replace(staging, data / "lzt-token.dat")
    finally:
        if os.path.exists(staging):
            os.unlink(staging)


class Market:
    def __init__(self, token, proxy, gate=None):
        if not token or any(char.isspace() for char in token):
            raise MarketError("Настрой токен командой python app.py --configure-lzt.")
        self.token = token
        self.proxy = normalize_proxy(gate.url if gate else proxy)
        self.gate = gate
        self.curl = shutil.which("curl.exe" if os.name == "nt" else "curl")
        if not self.curl:
            raise MarketError("Для связи с LZT Market через прокси нужен curl.")

    @classmethod
    def for_panel(cls, data, gate=None):
        return cls(market_token(data), gate.url if gate else credentials(data)[1], gate)

    def request(self, path, price=None, balance_id=None):
        purchase = price is not None
        options = [
            'header = "Accept: application/json"',
            "header = " + json.dumps(f"Authorization: Bearer {self.token}"),
            'write-out = "\\n%{http_code}"',
        ]
        if purchase:
            fields = {"price": format(price, "f")}
            if balance_id is not None:
                fields["balance_id"] = balance_id
            options.append("data = " + json.dumps(urlencode(fields)))
        uncertain = "LZT не подтвердил результат. Проверь заказ на Маркете перед повторной покупкой."
        try:
            result = proxy_curl(self.curl, self.proxy, BASE_URL + path, 310 if purchase else 15, options, self.gate)
        except ProxyBlocked as error:
            raise MarketError(str(error)) from None
        except (subprocess.TimeoutExpired, OSError):
            if self.gate:
                self.gate.trip()
            if purchase:
                raise PurchaseUncertain(uncertain) from None
            raise MarketError("Не удалось получить ответ LZT Market через прокси.") from None
        body, _, http_status = result.stdout.rpartition("\n")
        if result.returncode or not http_status.isdigit():
            if purchase:
                raise PurchaseUncertain(uncertain)
            raise MarketError("Не удалось получить ответ LZT Market через прокси.")
        status = int(http_status)
        if not 200 <= status < 300:
            if purchase and status >= 500:
                raise PurchaseUncertain(uncertain)
            if status in (401, 403) and not purchase:
                raise MarketError(f"LZT отклонил доступ (HTTP {status}). Проверь токен и доступ market.")
            raise MarketError(f"LZT отклонил запрос (HTTP {status}). Проверь лот и баланс на Маркете.")
        try:
            reply = json.loads(body)
        except ValueError:
            reply = None
        if not isinstance(reply, dict):
            if purchase:
                raise PurchaseUncertain(uncertain)
            raise MarketError("LZT вернул неожиданный ответ.")
        if reply.get("errors") or reply.get("error"):
            raise MarketError("LZT отклонил запрос. Проверь лот, баланс и доступ на Маркете.")
        return reply

    def search_telegram(self, filters):
        country = filters.get("country", "").upper()
        premium = filters.get("premium") or ""
        origin = filters.get("origin") or ""
        if country and not re.fullmatch(r"[A-Z]{2}", country):
            raise MarketError("Выбери страну из списка.")
        if premium not in ("", "yes", "no") or origin not in ("", *REGISTRATION_TYPES):
            raise MarketError("Проверь фильтры Premium и регистрации.")
        bounds = {key: market_price(filters[key]) for key in ("pmin", "pmax") if filters.get(key)}
        if bounds.get("pmin", 0) > bounds.get("pmax", Decimal("Infinity")):
            raise MarketError("Минимальная цена выше максимальной.")
        page = int(filters.get("page") or 1)
        if page < 1:
            raise MarketError("Неверная страница каталога.")
        params = {"page": page, "currency": "rub", "order_by": "price_to_up",
                  "origin[]": [origin] if origin else REGISTRATION_TYPES,
                  **{key: format(value, "f") for key, value in bounds.items()}}
        if country:
            params["country[]"] = country
        if premium:
            params["premium"] = premium
        minimum_expiry = None
        if filters.get("premium_until"):
            if premium == "no":
                raise MarketError("Дата окончания доступна для Premium-аккаунтов.")
            until = date.fromisoformat(filters["premium_until"])
            now = datetime.now(MOSCOW)
            minimum_expiry = datetime.combine(until, time.min, MOSCOW).timestamp()
            params["premium"] = "yes"
            days = (until - now.date()).days - 1
            if days > 0:
                params.update(premium_expiration=days, premium_expiration_period="day")
        response = self.request("/telegram?" + urlencode(params, doseq=True))
        rows = response.get("items")
        if not isinstance(rows, list):
            raise MarketError("LZT не вернул каталог Telegram.")
        items = []
        for item in rows:
            if not isinstance(item, dict) or item.get("item_state") != "active":
                continue
            item_id = str(item.get("item_id"))
            actual_country = str(item.get("telegram_country") or "").upper()
            actual_origin = item.get("item_origin")
            actual_premium = {"0": False, "1": True}.get(str(item.get("telegram_premium")))
            raw_expiry = str(item.get("telegram_premium_expires") or "")
            expiry = int(raw_expiry) if raw_expiry.isascii() and raw_expiry.isdigit() and len(raw_expiry) <= 10 else None
            if (not re.fullmatch(r"[1-9][0-9]{0,14}", item_id)
                    or actual_origin not in params["origin[]"]
                    or (country and actual_country != country)
                    or (params.get("premium") == "yes" and actual_premium is not True)
                    or (premium == "no" and actual_premium is not False)
                    or (minimum_expiry is not None and (expiry is None or expiry < minimum_expiry))):
                continue
            try:
                price = market_price(item.get("rub_price") or item.get("price"))
            except MarketError:
                continue
            if not bounds.get("pmin", 0) <= price <= bounds.get("pmax", Decimal("Infinity")):
                continue
            items.append({"id": int(item_id), "title": str(item.get("title") or f"Лот №{item_id}")[:150],
                          "price": format(price, "f"), "country": actual_country if re.fullmatch(r"[A-Z]{2}", actual_country) else "",
                          "origin": actual_origin, "premium": actual_premium, "premium_expires": expiry or None})
        return {"items": items, "page": page, "has_next": bool(response.get("hasNextPage"))}

    def profile(self):
        user = self.request("/me").get("user")
        if not isinstance(user, dict):
            raise MarketError("LZT не подтвердил доступ к профилю Маркета.")
        return user

    def check(self):
        self.profile()

    def wallets(self):
        profile = self.profile()
        currency = str(profile.get("currency") or "").upper()
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise MarketError("LZT не вернул валюту кошелька.")
        wallets = [Wallet(None, "Основной кошелёк", wallet_amount(profile.get("balance")), currency)]
        for row in profile.get("balances") or ():
            if not isinstance(row, dict) or row.get("type") != "account":
                continue
            balance_id = str(row.get("balance_id") or "")
            if not re.fullmatch(r"[1-9][0-9]{0,17}", balance_id):
                continue
            title = str(row.get("title") or "Дополнительный кошелёк")[:100]
            wallets.append(Wallet(int(balance_id), title, wallet_amount(row.get("balance")), currency))
        return wallets

    def payment_wallet(self, price, currency, selected=None):
        wallets = self.wallets()
        for wallet in wallets:
            if (wallet.currency == currency and wallet.amount >= price
                    and (selected is None or wallet.id == selected.id)):
                return wallet
        if selected is not None:
            raise MarketError("На выбранном кошельке LZT недостаточно средств. Проверь баланс и запроси цену ещё раз.")
        raise MarketError("На кошельках LZT недостаточно средств для этого лота.")

    def item(self, item_id):
        item = self.request(f"/{item_id}").get("item")
        if not isinstance(item, dict) or str(item.get("item_id")) != str(item_id):
            raise MarketError("Лот не найден на LZT Market.")
        if str(item.get("category_id")) != "24":
            raise MarketError("Укажи лот из категории Telegram.")
        return item

    def quote(self, item_id):
        item = self.item(item_id)
        if item.get("item_state") != "active":
            raise MarketError("Лот сейчас недоступен для покупки.")
        try:
            price = Decimal(str(item.get("price")))
        except InvalidOperation:
            raise MarketError("LZT не вернул цену лота.") from None
        currency = str(item.get("price_currency") or item.get("currency") or "")
        if not currency and price.is_finite() and str(item.get("rub_price")) == format(price, "f"):
            currency = "RUB"
        if not price.is_finite() or not Decimal("0.01") <= price <= Decimal("1000000000") or not (currency.isascii() and currency.isalpha() and len(currency) == 3):
            raise MarketError("LZT вернул некорректную цену или валюту.")
        return price, currency.upper()

    def buy(self, item_id, price, wallet):
        self.payment_wallet(price, wallet.currency, selected=wallet)
        reply = self.request(f"/{item_id}/fast-buy", price=price, balance_id=wallet.id)
        item = reply.get("item")
        if reply.get("status") != "ok" or not isinstance(item, dict) or str(item.get("item_id")) != str(item_id):
            raise PurchaseUncertain("LZT не подтвердил покупку. Проверь заказ на Маркете перед повтором.")
        return item
