"""Sign in to one personally controlled Telegram account from a local terminal."""
import argparse
import asyncio
import getpass
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from accounts import create_client, proxy_settings
from telegram_bot import credentials, protect_secret

DATA = Path(__file__).resolve().parent / "data"


async def connect(data):
    _, proxy = credentials(data)
    proxy_settings(proxy)
    api_id = int(os.getenv("OUTREACH_TG_API_ID") or input("API ID из my.telegram.org: ").strip())
    api_hash = (os.getenv("OUTREACH_TG_API_HASH") or getpass.getpass("API hash: ")).strip()
    if api_id <= 0 or not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        raise ValueError("Проверь API ID и API hash приложения Telegram.")
    phone = input("Номер своего аккаунта с кодом страны (+…): ").strip()
    if not re.fullmatch(r"\+[0-9]{7,16}", phone):
        raise ValueError("Укажи номер в международном формате, например +7…")
    folder = data / "accounts"
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="login-", dir=folder) as work:
        session = Path(work) / "telegram.session"
        client = create_client(session, api_id, api_hash, proxy, receive_updates=False)
        try:
            await client.start(phone=phone, code_callback=lambda: getpass.getpass("Код из Telegram: "),
                               password=lambda: getpass.getpass("Двухэтапный пароль Telegram: "), max_attempts=2)
            user = await client.get_me()
            if user is None or user.bot:
                raise ValueError("Подключи обычный аккаунт Telegram.")
            account_id = str(user.id)
            name = " ".join(part for part in (user.first_name, user.last_name) if part)
            name = input(f"Имя в панели [{name or account_id}]: ").strip() or name or account_id
            record = {"id": user.id, "name": name[:100], "username": user.username or "",
                      "api_id": api_id, "api_hash": protect_secret(api_hash)}
        finally:
            await client.disconnect()
        target = folder / account_id
        descriptor = folder / (account_id + ".json")
        if target.exists() or descriptor.exists():
            raise ValueError("Этот аккаунт уже добавлен. Запись и действующий сеанс сохранены.")
        if not target.resolve().is_relative_to(folder.resolve()):
            raise ValueError("Неверный путь к сеансу.")
        target.mkdir()
        session.replace(target / "telegram.session")
        staging = Path(work) / "account.json"
        staging.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        staging.replace(descriptor)
    print(f"Аккаунт «{name}» добавлен. Открой http://127.0.0.1:9011/messenger.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=DATA)
    args = parser.parse_args()
    try:
        asyncio.run(connect(args.data_dir))
    except KeyboardInterrupt:
        print("\nВход прерван.")
    except (ValueError, ImportError) as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        raise SystemExit(f"Не удалось войти в Telegram ({type(error).__name__}). Проверь прокси и повтори вход.") from None
