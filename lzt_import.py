"""Install sessions delivered with confirmed LZT Telegram orders."""
import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import time
from tempfile import TemporaryDirectory

from accounts import create_client, proxy_settings
from lzt_market import MarketError
from telegram_bot import credentials, reveal_secret, protect_secret


DC_IPS = {1: "149.154.175.53", 2: "149.154.167.51", 3: "149.154.175.100",
          4: "149.154.167.91", 5: "91.108.56.130"}


def import_config(data, proxy=None):
    path = data / "lzt-telegram.dat"
    saved = json.loads(reveal_secret(path.read_text(encoding="ascii"))) if path.is_file() else {}
    api_id = str(os.environ.get("OUTREACH_TG_API_ID") or saved.get("id", ""))
    api_hash = str(os.environ.get("OUTREACH_TG_API_HASH") or saved.get("hash", ""))
    if not re.fullmatch(r"[1-9][0-9]{0,9}", api_id) or not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        raise MarketError("Для импорта настрой API ID и API hash приложения Telegram.")
    if proxy is None:
        _, proxy = credentials(data)
    proxy_settings(proxy)
    return int(api_id), api_hash, proxy


def telegram_details(item):
    details = item.get("telegram_json") or {}
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except ValueError:
            return {}
    return details if isinstance(details, dict) else {}


def session_details(item):
    details = telegram_details(item)
    login_data = item.get("loginData")
    login = login_data.get("login") if isinstance(login_data, dict) else ""
    auth_key = details.get("auth_key") or details.get("authKey") or login or item.get("login") or ""
    auth_key = str(auth_key).split(":", 1)[0]
    dc_id = str(details.get("dc_id") or details.get("dcId") or item.get("telegram_dc_id") or "")
    if not re.fullmatch(r"[0-9a-fA-F]{512}", auth_key) or not dc_id.isdigit() or int(dc_id) not in DC_IPS:
        raise MarketError("LZT пока не выдал данные готового сеанса Telegram.")
    return bytes.fromhex(auth_key), int(dc_id)


def login_codes(market, item_id):
    codes = market.request(f"/{item_id}/telegram-login-code").get("codes") or []
    if isinstance(codes, dict):
        codes = [codes]
    records = {}
    for row in codes:
        if not isinstance(row, dict):
            continue
        date, code = str(row.get("date", "")), str(row.get("code", ""))
        if date.isdigit() and re.fullmatch(r"[0-9]{4,8}", code):
            records[code] = int(date)
    return records


async def sign_in_by_code(client, market, item_id, item):
    from telethon.errors import SessionPasswordNeededError

    phone = "+" + str(item.get("telegram_phone") or "").strip().lstrip("+")
    if not re.fullmatch(r"[+][0-9]{7,16}", phone):
        raise MarketError("LZT пока не выдал сеанс или телефон. Повтори подключение в «Аккаунтах».")
    old_codes = await asyncio.to_thread(login_codes, market, item_id)
    sent_at = int(time.time())
    sent = await asyncio.wait_for(client.send_code_request(phone), timeout=20)
    for _ in range(4):
        await asyncio.sleep(6)
        codes = await asyncio.to_thread(login_codes, market, item_id)
        fresh = [code for code, date in codes.items() if date >= sent_at - 2 and code not in old_codes]
        if not fresh:
            continue
        code = max(fresh, key=codes.get)
        try:
            await asyncio.wait_for(client.sign_in(phone, code, phone_code_hash=sent.phone_code_hash), timeout=20)
        except SessionPasswordNeededError:
            login_data = item.get("loginData")
            password = (login_data.get("password") if isinstance(login_data, dict) else None)
            password = (password or item.get("telegram_password_value") or item.get("telegram_2fa_password")
                        or item.get("password_2fa") or telegram_details(item).get("twoFA"))
            if not password or str(password).lower() in {"0", "none", "null", "false"}:
                raise MarketError("Telegram запросил пароль 2FA, которого нет в заказе LZT.") from None
            await asyncio.wait_for(client.sign_in(password=str(password)), timeout=20)
        return
    raise MarketError("Свежий код входа от LZT не пришёл. Повтори подключение в «Аккаунтах».")


async def import_session(data, item_id, item, config, market):
    from python_socks import ProxyError
    from telethon.crypto import AuthKey
    from telethon.sessions import SQLiteSession

    api_id, api_hash, proxy = config
    folder = data / "accounts"
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="lzt-", dir=folder) as work:
        work = Path(work)
        session_path = work / "telegram.session"
        try:
            auth_key, dc_id = session_details(item)
        except MarketError:
            auth_key = None
        if auth_key is not None:
            session = SQLiteSession(str(session_path))
            try:
                session.set_dc(dc_id, DC_IPS[dc_id], 443)
                session.auth_key = AuthKey(auth_key)
                session.save()
            finally:
                session.close()
        client = create_client(session_path, api_id, api_hash, proxy, receive_updates=False)
        gate = market.gate
        loop = asyncio.get_running_loop()
        active = gate.track(asyncio.current_task, lambda task: loop.call_soon_threadsafe(task.cancel)) if gate else nullcontext()
        try:
            with active:
                await asyncio.wait_for(client.connect(), timeout=25)
                if auth_key is None:
                    await sign_in_by_code(client, market, item_id, item)
                user = await asyncio.wait_for(client.get_me(), timeout=18)
                if user is None or user.bot or not re.fullmatch(r"[1-9][0-9]{0,15}", str(user.id)):
                    raise MarketError("Telegram не подтвердил сеанс купленного аккаунта.")
                account_id = str(user.id)
                name = " ".join(part for part in (user.first_name, user.last_name) if part) or account_id
                record = {"id": user.id, "name": name[:100], "username": user.username or "",
                          "api_id": api_id, "api_hash": protect_secret(api_hash),
                          "source": "lzt", "lzt_item_id": item_id}
        except asyncio.CancelledError:
            if gate and not gate.ready.is_set():
                raise MarketError(gate.fault) from None
            raise
        except (OSError, TimeoutError, ProxyError):
            if gate:
                gate.trip()
            raise
        finally:
            await client.disconnect()
        target = folder / account_id
        descriptor = folder / f"{account_id}.json"
        if descriptor.exists():
            if (target / "telegram.session").is_file():
                return account_id
            raise MarketError("Для этого Telegram ID уже есть запись без файла сеанса.")
        target.mkdir(exist_ok=True)
        saved_session = target / "telegram.session"
        if not saved_session.exists():
            os.rename(session_path, saved_session)
        staging = work / "account.json"
        staging.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        os.rename(staging, descriptor)
        return account_id
