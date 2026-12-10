"""Local outreach administration and one Telegram bot."""
import argparse
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit
from zipfile import BadZipFile

from proxy_gate import ProxyBlocked, ProxyGate
from account_profile import MAX_AVATAR_BYTES, avatar_jpeg, profile_fields
from account_comments import AccountComments
from account_stats import AccountStats
from accounts import Accounts
from campaign import Campaign, MAX_IMAGE, PHOTO_ID
from catalog import read_catalog
from comment_search import find_channels
from dialogues import Dialogues
from groq_ai import draft_text
from inbox import Inbox
from lzt_import import import_config, import_session, session_details
from lzt_market import Market, MarketError, PurchaseUncertain, configure_market
from miniapp_auth import owner_from_init_data
from neurocomments import Neurocomments, compose_reply, field as comment_field
from storage import Store
from telegram_bot import Telegram, TelegramError, credentials
from tools.managed_discovery import worker as discovery_worker

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
PRIMARY_OWNER_ID = 902585472
OWNER_IDS = {int(value) for value in os.environ.get("OUTREACH_OWNER_IDS", str(PRIMARY_OWNER_ID)).split(",") if value.strip().isdigit()}
EXPECTED_BOT = "for_one_click_bot"


class Application:
    def __init__(self, data_dir, enable_bot=False, live=False):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(data_dir / "outreach.db")
        self.neurocomments = Neurocomments(self.store, EXPECTED_BOT)
        self.inbox = Inbox(self.store)
        self.account_stats = AccountStats(self.store)
        self.data = data_dir
        self.enable_bot = enable_bot
        self.live = live
        self.stop = threading.Event()
        self.client = None
        self.bot_id = None
        self.bot_lock = threading.Lock()
        self.lzt_quotes = {}
        miniapp_path = data_dir / "miniapp-url.txt"
        self.miniapp_url = miniapp_path.read_text(encoding="ascii").strip() if miniapp_path.exists() else ""
        miniapp = urlsplit(self.miniapp_url)
        if self.miniapp_url and (miniapp.scheme != "https" or not miniapp.netloc or miniapp.path != "/outreach/"):
            raise ValueError("Для Mini App нужен HTTPS-адрес с путём /outreach/.")
        self.miniapp_host = miniapp.netloc
        self.miniapp_origin = f"https://{miniapp.netloc}" if self.miniapp_url else ""
        self.lzt_lock = threading.Lock()
        self.bot = {"username": EXPECTED_BOT, "status": "unchecked", "proxy": False, "polling": False, "detail": ""}
        try:
            self.bot_token, proxy = credentials(data_dir)
        except (ValueError, OSError):
            self.bot_token, proxy = "", ""
        self.proxy_gate = ProxyGate(proxy, self.on_proxy_fault)
        self.accounts = Accounts(data_dir, self.inbox, self.account_stats, self.proxy_gate)
        self.account_comments = AccountComments(self)
        self.dialogues = Dialogues(self)
        self.campaign = Campaign(self)
        self.accounts.campaign = self.campaign

    def on_proxy_fault(self, detail):
        self.bot.update(status="error", proxy=False, polling=False, detail=detail)
        self.client, self.bot_id = None, None
        with self.lzt_lock:
            self.lzt_quotes.clear()
        self.store.event("proxy", "Отправки ждут восстановления настроенного SOCKS5.")

    def connect_bot(self, recheck=False):
        with self.bot_lock:
            try:
                if recheck:
                    self.proxy_gate.check(recover=True)
                self.proxy_gate.require()
                client = Telegram(self.bot_token, self.proxy_gate.url, self.proxy_gate)
                identity = client.call("getMe")
                if not identity.get("is_bot") or str(identity.get("username", "")).lower() != EXPECTED_BOT:
                    raise ValueError("Токен принадлежит другому боту.")
                hook = client.call("getWebhookInfo")
                self.client, self.bot_id = client, identity["id"]
                self.bot.update(status="ready", proxy=True, detail="", webhook=bool(hook.get("url")))
            except (ValueError, OSError, TelegramError) as error:
                self.client, self.bot_id = None, None
                self.bot.update(status="error", proxy=self.proxy_gate.ready.is_set(), detail=str(error)[:240], polling=False)
            return dict(self.bot)

    def verify(self, chat_id, candidate_id=None):
        self.proxy_gate.require()
        chat = self.store.chat(chat_id)
        if self.client is None:
            self.connect_bot()
        client, bot_id = self.client, self.bot_id
        if client is None:
            raise ValueError("Бот не подключён. Проверь раздел «Подключения».")
        if chat["telegram_id"] is not None:
            target = chat["telegram_id"]
        elif chat["key"].startswith("public:"):
            target = "@" + chat["key"].split(":", 1)[1]
        elif type(candidate_id) is int and candidate_id < 0:
            target = candidate_id
        else:
            raise ValueError("Для закрытого чата укажи его Telegram ID после добавления бота.")
        telegram_id, status = client.chat_access(target, bot_id)
        self.store.set_access(chat_id, telegram_id, status)
        return {"telegram_id": telegram_id, "access": status}

    def process_one(self):
        client, bot_id = self.client, self.bot_id
        job = self.store.claim(self.live and client is not None and self.proxy_gate.ready.is_set())
        if not job:
            return False
        job_id = job["id"]
        sender = job["sender_account_id"]
        if sender:
            try:
                self.dialogues.require_qualified(sender)
            except ValueError as error:
                self.store.finish(job_id, "failed", str(error))
                return True
        if job["mode"] == "test":
            detail = "Проверка прошла. В реальном режиме задача ждала бы согласования."
            if job["review"] == "approved":
                detail = ("Проверка прошла. Согласование и доступ готовы." if job["access"] == "ready"
                          else "Проверка прошла. В реальном режиме задача ждала бы прав бота.")
            self.store.finish(job_id, "simulated", detail)
            return True
        try:
            chat = self.store.chat(job["chat_id"])
            if chat["review"] != "approved" or chat["telegram_id"] != job["telegram_id"]:
                self.store.finish(job_id, "cancelled", "Проверь актуальность согласования и ID чата.")
                return True
            if self.store.get_settings()["paused"]:
                self.store.finish(job_id, "queued", "Очередь поставлена на паузу.")
                return True
            telegram_id, access = client.chat_access(job["telegram_id"], bot_id)
            self.store.set_access(job["chat_id"], telegram_id, access)
            if access != "ready":
                self.store.finish(job_id, "failed", "Бот ждёт добавления или права публикации.")
                return True
        except (ValueError, TelegramError) as error:
            self.handle_publish_error(job_id, error, may_be_sent=False)
            return True
        try:
            bold = json.loads(job["bold_ranges"])
            if sender:
                hint = "@" + chat["key"].split(":", 1)[1] if chat["key"].startswith("public:") else None
                remote_id = self.accounts.send(sender, telegram_id, job["body"], "group", hint, bold=bold)
            else:
                remote_id = client.publish(telegram_id, job["body"], bold=bold)
        except (ValueError, TelegramError) as error:
            self.handle_publish_error(job_id, error, may_be_sent=True)
        else:
            self.store.finish(job_id, "sent", remote_id=remote_id)
        return True

    def handle_publish_error(self, job_id, error, may_be_sent):
        if isinstance(error, ProxyBlocked) or (not may_be_sent and not self.proxy_gate.ready.is_set()):
            self.store.finish(job_id, "queued", self.proxy_gate.fault or str(error))
        elif isinstance(error, TelegramError) and (error.code == 429 or error.code == 409 and error.retry_after):
            self.store.finish(job_id, "queued", str(error), retry_after=max(1, error.retry_after or 60))
        elif isinstance(error, TelegramError) and (error.code == 0 or error.code >= 500) and may_be_sent:
            self.store.finish(job_id, "attention", "Проверь чат перед повтором: результат отправки неизвестен.")
        else:
            self.store.finish(job_id, "failed", str(error))

    def queue_loop(self):
        while not self.stop.is_set():
            try:
                self.process_one()
            except Exception as error:
                self.store.event("error", f"Ошибка обработчика очереди: {type(error).__name__}.")
                self.stop.wait(4)
            self.stop.wait(1)

    def bot_text(self):
        view = self.store.dashboard()
        settings = view["settings"]
        state = "На паузе" if settings["paused"] or settings["pause_until"] > time.time() else "Работает"
        mode = "Размещения" if self.live else "Локальная проверка"
        panel = self.miniapp_url or f"http://127.0.0.1:{self.port}/"
        return (
            f"Клиент в один клик · {mode}\n\n"
            f"Чаты в базе — {sum(view['chats'].values())}\n"
            f"Согласовано — {view['chats'].get('approved', 0)}\n"
            f"Ждут в очереди — {view['jobs'].get('queued', 0)}\n"
            f"Опубликовано — {view['jobs'].get('sent', 0)}\n"
            f"Непрочитанных сообщений — {self.inbox.unread()}\n"
            f"Очередь — {state}\n\n"
            f"Панель — {panel}\n"
            "LZT Market — /lzt ID_лота"
        )

    def keyboard(self):
        rows = [
            [{"text": "Сводка", "callback_data": "status"}, {"text": "Очередь", "callback_data": "queue"}],
            [{"text": "Пауза", "callback_data": "pause"}, {"text": "Возобновить", "callback_data": "resume"}],
        ]
        if self.miniapp_url:
            rows.insert(0, [{"text": "Открыть панель", "web_app": {"url": self.miniapp_url}}])
        return {"inline_keyboard": rows}

    def quote_lzt(self, client, chat_id, user_id, argument):
        try:
            quote = self.prepare_lzt(user_id, argument)
            wallet = quote["wallet"]
            text = (f"Лот Telegram №{quote['item_id']} · {quote['price']} {quote['currency']}\n"
                    f"Кошелёк LZT: {wallet['name']} · {wallet['amount']} {wallet['currency']}")
            markup = {"inline_keyboard": [[
                {"text": "Подтвердить покупку", "callback_data": f"lzt:{quote['nonce']}"},
            ]]}
            client.call("sendMessage", {"chat_id": chat_id, "text": text, "reply_markup": markup})
        except (MarketError, ValueError, OSError) as error:
            client.call("sendMessage", {"chat_id": chat_id, "text": str(error)})

    def prepare_lzt(self, user_id, argument):
        if not re.fullmatch(r"[1-9][0-9]{0,14}", str(argument)):
            raise MarketError("Укажи числовой ID лота Telegram.")
        item_id = int(argument)
        self.proxy_gate.require()
        market = Market.for_panel(self.data, self.proxy_gate)
        import_config(self.data, market.proxy)
        price, currency = market.quote(item_id)
        wallet = market.payment_wallet(price, currency)
        nonce = secrets.token_hex(12)
        with self.lzt_lock:
            self.proxy_gate.require()
            self.lzt_quotes[user_id] = (nonce, item_id, price, market, wallet, time.monotonic() + 300)
        return {"item_id": item_id, "price": format(price, "f"), "currency": currency,
                "wallet": wallet.display(), "nonce": nonce}

    def confirm_lzt(self, user_id, nonce, notify=None):
        self.proxy_gate.require()
        with self.lzt_lock:
            quote = self.lzt_quotes.get(user_id)
            if quote is None or quote[0] != nonce or quote[5] < time.monotonic():
                raise MarketError("Запроси актуальную цену лота.")
            _, item_id, price, market, wallet, _ = self.lzt_quotes.pop(user_id)
            if not self.store.begin_lzt_order(item_id):
                raise MarketError("Этот лот уже есть в заказах панели.")
        try:
            threading.Thread(target=self.purchase_lzt, args=(market, item_id, price, wallet, notify),
                             name="lzt-purchase", daemon=True).start()
        except RuntimeError:
            self.store.update_lzt_order(item_id, "failed", "Не удалось запустить покупку.")
            raise MarketError("Не удалось запустить покупку.") from None
        return item_id

    def purchase_lzt(self, market, item_id, price, wallet, notify=None):
        try:
            item = market.buy(item_id, price, wallet)
        except PurchaseUncertain as error:
            text = str(error)
            self.store.update_lzt_order(item_id, "uncertain", text)
        except MarketError as error:
            text = str(error)
            self.store.update_lzt_order(item_id, "failed", text)
        else:
            self.store.update_lzt_order(item_id, "purchased")
            text = self.import_lzt(market, item_id, item)
        if notify:
            try:
                notify(f"{text}\nhttps://lzt.market/{item_id}/")
            except TelegramError:
                self.store.event("error", f"Не доставлен результат заказа LZT, лот №{item_id}.")

    def import_lzt(self, market, item_id, item=None):
        if not self.store.begin_lzt_import(item_id):
            return "Заказ уже обрабатывается."
        try:
            config = import_config(self.data, market.proxy)
            for attempt in range(3):
                if item is not None:
                    try:
                        session_details(item)
                        break
                    except MarketError:
                        pass
                if attempt:
                    time.sleep(2)
                item = market.item(item_id)
            account_id = asyncio.run(import_session(self.data, item_id, item, config, market))
        except Exception as error:
            detail = str(error) if isinstance(error, MarketError) else f"Ошибка подключения ({type(error).__name__})."
            self.store.update_lzt_order(item_id, "purchased", detail)
            return f"Лот куплен. {detail}"
        self.store.update_lzt_order(item_id, "connected", account_id=account_id)
        return "Аккаунт куплен и добавлен в «Аккаунты»."

    def retry_lzt_import(self, item_id):
        if not any(order["item_id"] == item_id and order["state"] == "purchased" for order in self.store.lzt_orders()):
            raise MarketError("Повтор доступен для подтверждённых покупок панели.")
        market = Market.for_panel(self.data, self.proxy_gate)
        threading.Thread(target=self.import_lzt, args=(market, item_id),
                         name="lzt-import", daemon=True).start()

    def handle_update(self, update):
        client = self.client
        self.proxy_gate.require()
        if client is None:
            raise ProxyBlocked("Бот ещё подключается через SOCKS5.")
        membership = update.get("my_chat_member")
        if membership:
            chat = membership.get("chat") or {}
            username = str(chat.get("username") or "").lower()
            key = "public:" + username if username else ""
            with self.store.connect() as con:
                target = con.execute("SELECT id FROM chats WHERE telegram_id=? OR key=? LIMIT 1",
                                     (chat.get("id"), key)).fetchone()
            if target and chat.get("type") in ("group", "supergroup", "channel"):
                member = membership.get("new_chat_member") or {}
                if member.get("status") in ("left", "kicked"):
                    self.store.set_access(target["id"], chat["id"], "waiting")
                else:
                    self.verify(target["id"])
            return
        callback = update.get("callback_query")
        if callback:
            if callback.get("data") == "news:approve":
                from news_review import approve_news
                approve_news(client, callback)
                return
            if (callback.get("from") or {}).get("id") not in OWNER_IDS:
                return
            message = callback.get("message") or {}
            chat = message.get("chat") or {}
            if chat.get("type") != "private":
                return
            action = callback.get("data") or ""
            if action.startswith("lzt:"):
                answer = {"callback_query_id": callback["id"]}
                def notify(text):
                    client.call("sendMessage", {"chat_id": chat["id"], "text": text})
                try:
                    self.confirm_lzt(callback["from"]["id"], action[4:], notify)
                except MarketError as error:
                    answer["text"] = str(error)
                else:
                    answer["text"] = "Запрос отправляется на LZT Market."
                client.call("answerCallbackQuery", answer)
                return
            if action in ("pause", "resume"):
                self.set_settings({"paused": action == "pause"})
            client.call("answerCallbackQuery", {"callback_query_id": callback["id"]})
            body = self.bot_text()
            if action == "queue":
                items = self.store.list_jobs()[:4]
                body += "\n\n" + "\n".join(f"#{item['id']} · {item['title'][:65]} · {item['state']}" for item in items)
            client.call("sendMessage", {"chat_id": chat["id"], "text": body, "reply_markup": self.keyboard()})
            return
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        if chat.get("type") != "private":
            self.neurocomments.queue_auto_reply(message)
            return
        command = str(message.get("text") or "").split(maxsplit=1)
        if (len(command) == 2 and command[0] in ("/start", f"/start@{EXPECTED_BOT}")
                and sender.get("id") not in OWNER_IDS):
            self.neurocomments.record_start(command[1].strip(), sender.get("id"), self.bot_token)
        owner_command = command[0].split("@", 1)[0] if sender.get("id") in OWNER_IDS and command else ""
        if owner_command == "/lzt":
            self.quote_lzt(client, chat["id"], sender["id"], command[1].strip() if len(command) > 1 else "")
            return
        if owner_command in ("/start", "/status"):
            client.call("sendMessage", {"chat_id": chat["id"], "text": self.bot_text(),
                                            "reply_markup": self.keyboard()})
            return
        self.inbox.receive(message)

    def set_settings(self, values):
        return self.store.set_settings(values)

    def reply(self, chat_id, body, request_key):
        self.proxy_gate.require()
        route = self.inbox.route(chat_id)
        client = self.client
        if route["account_id"] == "bot" and client is None:
            raise ValueError("Бот не подключён. Проверь соединение в настройках.")
        message, fresh = self.inbox.reserve_reply(chat_id, body, request_key)
        if not fresh:
            return message
        try:
            if route["account_id"] == "bot":
                result = client.call("sendMessage", {
                    "chat_id": route["peer_id"], "text": message["body"],
                    "link_preview_options": {"is_disabled": True},
                })
                telegram_id = result.get("message_id") if isinstance(result, dict) else None
            else:
                telegram_id = self.accounts.reply(route["account_id"], route["peer_id"], message["body"])
            if type(telegram_id) is not int or telegram_id <= 0:
                raise TelegramError("Telegram не подтвердил отправку.")
        except ProxyBlocked as error:
            return self.inbox.finish_reply(message["id"], "failed", error=str(error))
        except TelegramError as error:
            state = "failed" if 400 <= error.code < 500 else "uncertain"
            return self.inbox.finish_reply(message["id"], state, error=str(error))
        except OSError:
            return self.inbox.finish_reply(message["id"], "uncertain", error="Соединение прервалось во время отправки.")
        return self.inbox.finish_reply(message["id"], "sent", telegram_id)

    def notify_archived_account(self, client):
        if PRIMARY_OWNER_ID not in OWNER_IDS:
            return
        archive = self.accounts.folder / "peer-flood"
        for pending in sorted(archive.glob("*.pending")):
            config = json.loads(pending.read_text(encoding="utf-8"))
            name = str(config.get("name") or pending.stem)[:160]
            client.call("sendMessage", {"chat_id": PRIMARY_OWNER_ID, "text":
                f"Аккаунт «{name}» ({pending.stem}) выведен из работы. Telegram вернул PEER_FLOOD."})
            pending.rename(pending.with_suffix(".archived"))
            break

    def comment_reply_loop(self):
        while not self.stop.wait(2):
            client, bot_id = self.client, self.bot_id
            if client is None or bot_id is None or not self.proxy_gate.ready.is_set():
                continue
            try:
                retry_at = self.neurocomments.process_auto_reply(client, bot_id, self.data, self.proxy_gate)
                if retry_at:
                    self.stop.wait(max(retry_at - time.time(), 0))
            except ProxyBlocked:
                continue
            except (OSError, sqlite3.Error) as error:
                print(f"Автоответы: {type(error).__name__}.", flush=True)

    def bot_loop(self):
        self.connect_bot(recheck=True)
        if not self.enable_bot:
            return
        offset = int(self.store.get_settings().get("bot_offset", 0))
        try:
            while not self.stop.is_set():
                client = self.client
                if not self.proxy_gate.ready.is_set() or client is None:
                    self.bot["polling"] = False
                    self.stop.wait(0.5)
                    continue
                if self.bot.get("webhook"):
                    self.bot["detail"] = "У бота настроен вебхук. Локальный приём сообщений ожидает свободное подключение."
                    return
                self.bot["polling"] = True
                try:
                    try:
                        self.notify_archived_account(client)
                    except (OSError, ValueError, TelegramError) as error:
                        self.store.event("bot", f"Уведомление об отключении аккаунта ожидает отправки ({type(error).__name__}).")
                    updates = client.call("getUpdates", {"offset": offset, "timeout": 18,
                                          "allowed_updates": ["message", "callback_query", "my_chat_member"]}, timeout=24)
                except ProxyBlocked:
                    continue
                except TelegramError as error:
                    if not self.proxy_gate.ready.is_set():
                        continue
                    self.bot["detail"] = str(error)
                    if error.code in (401, 409):
                        return
                    self.stop.wait(max(4, error.retry_after))
                    continue
                if not self.proxy_gate.ready.is_set():
                    continue
                self.bot["detail"] = ""
                for update in updates:
                    if not self.proxy_gate.ready.is_set():
                        break
                    try:
                        try:
                            self.handle_update(update)
                        except ProxyBlocked:
                            break
                        except (ValueError, TelegramError) as error:
                            self.store.event("bot", str(error))
                        next_offset = update["update_id"] + 1
                        with self.store.connect(immediate=True) as con:
                            self.store._put(con, "bot_offset", next_offset)
                        offset = next_offset
                    except sqlite3.Error:
                        self.bot["detail"] = "База временно недоступна. Приём обновлений будет повторён."
                        self.stop.wait(3)
                        break
        finally:
            self.bot["polling"] = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    @property
    def app(self):
        return self.server.app

    def response(self, status, data, content_type="application/json; charset=utf-8"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        frames = "https://web.telegram.org https://*.telegram.org" if self.public_request() else "'none'"
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' https://telegram.org; "
                         f"img-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors {frames}")
        self.end_headers()
        self.wfile.write(data)

    def body(self, limit=65536):
        size = int(self.headers.get("Content-Length", 0))
        if size <= 0 or size > limit:
            raise ValueError("Размер запроса недопустим.")
        return self.rfile.read(size)

    def json_body(self, limit=65536):
        value = json.loads(self.body(limit).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Ожидались параметры запроса.")
        return value

    def public_request(self):
        return bool(self.app.miniapp_host and self.headers.get("Host") == self.app.miniapp_host)

    def route(self):
        path = urlsplit(self.path).path
        if self.public_request():
            return path.removeprefix("/outreach") if path.startswith("/outreach/") else None
        return path

    def authorized_owner(self):
        host = self.headers.get("Host", "")
        if host in {f"127.0.0.1:{self.app.port}", f"localhost:{self.app.port}"}:
            return 0
        if not self.public_request():
            return None
        return owner_from_init_data(self.headers.get("X-Telegram-Init-Data"), self.app.bot_token, OWNER_IDS)

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = self.route()
        public_static = {"/", "/messenger", "/shop", "/account-stats", "/account-stats.js", "/campaign.js", "/working-chats", "/app.css", "/app.js", "/inbox.js", "/shop.js", "/neurocomments", "/neurocomments.js"}
        if self.authorized_owner() is None and not (self.public_request() and path in public_static):
            return self.response(403, {"error": "Открой панель из личного чата бота под учётной записью владельца."})
        try:
            static = {
                "/": ("index.html", "text/html"), "/messenger": ("index.html", "text/html"),
                "/account-stats": ("index.html", "text/html"),
                "/working-chats": ("index.html", "text/html"),
                "/campaign.js": ("campaign.js", "text/javascript"),
                "/account-stats.js": ("account-stats.js", "text/javascript"),
                "/shop": ("index.html", "text/html"), "/shop.js": ("shop.js", "text/javascript"),
                "/app.css": ("app.css", "text/css"), "/app.js": ("app.js", "text/javascript"),
                "/inbox.js": ("inbox.js", "text/javascript"),
                "/neurocomments": ("index.html", "text/html"),
                "/neurocomments.js": ("neurocomments.js", "text/javascript"),
            }
            if path in static:
                filename, mime = static[path]
                return self.response(200, (ROOT / "static" / filename).read_bytes(), mime + "; charset=utf-8")
            if path == "/api/dashboard":
                return self.response(200, {**self.app.store.dashboard(), "bot": self.app.bot,
                                           "live": self.app.live, "inbox_unread": self.app.inbox.unread(
                                               account["id"] for account in self.app.accounts.summary()),
                                           "accounts": self.app.accounts.summary()})
            if path == "/api/campaign":
                return self.response(200, self.app.campaign.overview())
            if path == "/api/neurocomments":
                return self.response(200, {
                    **self.app.neurocomments.overview(),
                    "personal": self.app.account_comments.overview(),
                })
            if path == "/api/working-chats":
                params = parse_qs(parsed.query)
                offset = max(0, min(1_000_000, int(params.get("offset", ["0"])[0])))
                if params.get("view") == ["posting"]:
                    return self.response(200, self.app.campaign.active_posting(offset))
                return self.response(200, self.app.campaign.working(offset))
            if path and path.startswith("/api/campaign/photo/"):
                key = path.rsplit("/", 1)[-1]
                photo = self.app.campaign.photo(key) if PHOTO_ID.fullmatch(key) else None
                return (self.response(200, photo, "image/jpeg") if photo
                        else self.response(404, {"error": "Картинка не найдена."}))
            if path == "/api/lzt/balance":
                market = Market.for_panel(self.app.data, self.app.proxy_gate)
                return self.response(200, {"wallets": [wallet.display() for wallet in market.wallets()]})
            if path == "/api/lzt/search":
                filters = {key: values[0] for key, values in parse_qs(parsed.query).items()}
                market = Market.for_panel(self.app.data, self.app.proxy_gate)
                return self.response(200, market.search_telegram(filters))
            if path == "/api/account-stats":
                overview = self.app.dialogues.overview(self.app.account_stats.overview(self.app.accounts.summary()))
                campaign_accounts = self.app.campaign.resting_accounts()
                for item in overview["accounts"]:
                    work = campaign_accounts.get(item["account_id"], {})
                    until = work.get("rest_until") or 0
                    if until > time.time():
                        item["campaign_rest"] = {"until": until, "reason": work["rest_reason"]}
                return self.response(200, overview)
            match = re.fullmatch(r"/api/account-stats/([1-9][0-9]{0,15})", path)
            if match:
                return self.response(200, {"restrictions": self.app.account_stats.restrictions(match[1])})
            match = re.fullmatch(r"/api/account-stats/([1-9][0-9]{0,15})/channels", path)
            if match:
                category = parse_qs(parsed.query).get("category", ["written"])[0]
                items = self.app.account_stats.channel_results(match[1], category)
                return self.response(200, {"items": items})
            match = re.fullmatch(r"/api/account-stats/([1-9][0-9]{0,15})/(profile|avatar)", path)
            if match:
                self.app.account_stats.require_purchased(match[1])
                if match[2] == "avatar":
                    photo = self.app.accounts.profile_operation(match[1], "avatar")
                    return self.response(200, photo, "image/jpeg") if photo else self.response(204, b"")
                return self.response(200, self.app.accounts.profile_operation(match[1], "read"))
            if path == "/api/accounts":
                result = {"accounts": self.app.accounts.summary(), "orders": self.app.store.lzt_orders()}
                if not self.public_request():
                    result["connect_command"] = f'python "{ROOT / "connect_account.py"}" --data-dir "{self.app.data}"'
                return self.response(200, result)
            if path == "/api/dialogue-inbox":
                query = parse_qs(parsed.query).get("q", [""])[0][:120]
                return self.response(200, self.app.dialogues.inbox_threads(query))
            match = re.fullmatch(r"/api/dialogue-inbox/([1-9][0-9]{0,15})-([1-9][0-9]{0,15})", path)
            if match:
                before = parse_qs(parsed.query).get("before", [None])[0]
                if before is not None and not re.fullmatch(r"[1-9][0-9]{0,17}", before):
                    raise ValueError("Некорректная страница переписки.")
                return self.response(200, self.app.dialogues.inbox_history(
                    match[1], match[2], int(before) if before else None))
            if path == "/api/inbox":
                params = parse_qs(parsed.query)
                query = params.get("q", [""])[0][:120]
                source = params.get("source", ["accounts"])[0][:16]
                return self.response(200, self.app.inbox.dialogs(
                    query, source, (account["id"] for account in self.app.accounts.summary())))
            match = re.fullmatch(r"/api/inbox/(\d{1,16})", path)
            if match:
                before = parse_qs(parsed.query).get("before", [None])[0]
                return self.response(200, self.app.inbox.history(int(match[1]), int(before) if before else None))
            if path == "/api/chats":
                q = parse_qs(parsed.query)
                first = lambda name, default="": q.get(name, [default])[0]
                operator = first("operator")
                result = self.app.store.list_chats(first("q")[:120], first("review"), max(0, int(first("offset", "0"))),
                                                  first("writable") == "1", int(operator) if operator else None)
                return self.response(200, result)
            match = re.fullmatch(r"/api/chats/(\d+)", path)
            if match:
                return self.response(200, self.app.store.chat(int(match[1])))
            if path == "/api/jobs":
                return self.response(200, self.app.store.list_jobs())
            if path == "/api/events":
                return self.response(200, self.app.store.events())
            return self.response(404, {"error": "Страница не найдена."})
        except (ValueError, TelegramError, MarketError, OSError, sqlite3.Error) as error:
            return self.response(400, {"error": str(error)[:240]})

    def do_POST(self):
        allowed_origins = {f"http://127.0.0.1:{self.app.port}", f"http://localhost:{self.app.port}"}
        if self.public_request():
            allowed_origins = {self.app.miniapp_origin}
        owner = self.authorized_owner()
        origin = self.headers.get("Origin")
        if (owner is None or self.headers.get("X-Outreach-Request") != "1"
                or (origin and origin not in allowed_origins)):
            return self.response(403, {"error": "Открой панель из личного чата бота под учётной записью владельца."})
        path = self.route()
        db = self.app.store
        try:
            if path == "/api/campaign/photo":
                return self.response(200, self.app.campaign.upload(self.body(MAX_IMAGE)))
            if path == "/api/import":
                filename = unquote(self.headers.get("X-Workbook-Name", "import.xlsx"))
                if not filename.lower().endswith(".xlsx"):
                    raise ValueError("Выбери файл .xlsx.")
                records, stats = read_catalog(self.body(16 * 1024 * 1024), filename)
                return self.response(200, db.import_catalog(records, stats))
            match = re.fullmatch(r"/api/account-stats/([1-9][0-9]{0,15})/(profile|avatar)", path)
            if match:
                self.app.account_stats.require_purchased(match[1])
                if match[2] == "avatar":
                    photo = avatar_jpeg(self.body(MAX_AVATAR_BYTES))
                    return self.response(200, self.app.accounts.profile_operation(match[1], "upload", photo))
                fields = profile_fields(self.json_body())
                return self.response(200, self.app.accounts.profile_operation(match[1], "fields", fields))
            data = self.json_body(256 * 1024) if path == "/api/campaign" else self.json_body()
            if path == "/api/neurocomments/channel":
                if self.app.client is None:
                    raise ValueError("Бот ещё не подключился к Telegram.")
                return self.response(200, self.app.neurocomments.add_channel(self.app.client, data, owner))
            if path == "/api/neurocomments/search":
                client = self.app.client
                if client is None:
                    raise ValueError("Бот ещё не подключился к Telegram.")
                topic = comment_field(data, "topic", 100, "Укажи тематику, до 100 символов.")
                credentials_dir = os.environ.get("CREDENTIALS_DIRECTORY")
                if not credentials_dir:
                    raise ValueError("Поиск по теме ещё не подключён.")
                channels = find_channels(client, self.app.proxy_gate, Path(credentials_dir), self.app.data, topic)
                started = None
                if data.get("start_personal_cycles") is True:
                    started = self.app.account_comments.enqueue_from_search(channels, owner)
                elif data.get("start_replies") is True:
                    channels = self.app.neurocomments.start_auto_replies_for_results(
                        client, self.app.bot_id, self.app.proxy_gate, channels,
                    )
                return self.response(200, {"channels": channels, "personal_started": started})
            if path == "/api/neurocomments/generate":
                self.app.neurocomments.draft_context(data)
                post = comment_field(data, "context", 3500, "Вставь текст поста, до 3500 символов.")
                return self.response(200, {"text": compose_reply(self.app.data, self.app.proxy_gate, post)})
            if path == "/api/neurocomments/draft":
                return self.response(200, self.app.neurocomments.save_draft(data))
            if path == "/api/neurocomments/account-cycle":
                channel_id = comment_field(data, "channel_id", 24, "Выбери подключённый канал.")
                account_id = comment_field(data, "account_id", 24, "Выбери Telegram-аккаунт.")
                self.app.account_comments.start(owner, int(channel_id), account_id)
                return self.response(200, {"ok": True})
            match = re.fullmatch(r"/api/neurocomments/draft/([1-9][0-9]{0,15})/(approve|published)", path)
            if match:
                action = self.app.neurocomments.approve if match[2] == "approve" else self.app.neurocomments.published
                action(int(match[1]), data)
                return self.response(200, {"ok": True})
            match = re.fullmatch(r"/api/neurocomments/channel/(-100[0-9]{6,15})/archive", path)
            if match:
                self.app.neurocomments.archive(int(match[1]))
                return self.response(200, {"ok": True})
            match = re.fullmatch(r"/api/neurocomments/channel/(-100[0-9]{6,15})/auto-reply", path)
            if match:
                self.app.neurocomments.set_auto_reply(self.app.client, self.app.bot_id, int(match[1]), data.get("enabled"))
                return self.response(200, {"ok": True})
            match = re.fullmatch(r"/api/account-stats/([1-9][0-9]{0,15})/work", path)
            if match:
                self.app.account_stats.set_work(match[1], data.get("status"))
                return self.response(200, {"ok": True})
            match = re.fullmatch(r"/api/account-stats/([1-9][0-9]{0,15})/dialogue", path)
            if match:
                self.app.dialogues.set_enabled(match[1], data.get("enabled"))
                return self.response(200, {"ok": True})
            if path == "/api/lzt/quote":
                return self.response(200, self.app.prepare_lzt(owner, data.get("item_id")))
            if path == "/api/lzt/confirm":
                return self.response(202, {"item_id": self.app.confirm_lzt(owner, data.get("nonce"))})
            if path == "/api/lzt/retry":
                self.app.retry_lzt_import(int(data.get("item_id")))
                return self.response(202, {"ok": True})
            match = re.fullmatch(r"/api/inbox/(\d{1,16})/(read|reply)", path)
            if match:
                chat_id = int(match[1])
                if match[2] == "read":
                    self.app.inbox.read(chat_id, data.get("through"))
                    return self.response(200, {"ok": True})
                return self.response(200, self.app.reply(chat_id, data.get("body"), data.get("request_key")))
            if path == "/api/campaign":
                self.app.campaign.save(data)
                return self.response(200, {"ok": True})
            if path == "/api/campaign/generate":
                return self.response(200, self.app.campaign.generate(data.get("text")))
            if path == "/api/campaign/start":
                return self.response(200, self.app.campaign.start(data))
            if path == "/api/campaign/stop":
                return self.response(200, self.app.campaign.stop())
            if path == "/api/draft/ai":
                return self.response(200, {"text": draft_text(self.app.data, self.app.proxy_gate, data)})
            if path == "/api/operators":
                return self.response(200, {"id": db.add_operator(data.get("name"))})
            if path == "/api/assign":
                return self.response(200, {"assigned": db.assign(data.get("operator_id"), data.get("size"))})
            if path == "/api/settings":
                return self.response(200, self.app.set_settings(data))
            if path == "/api/bot/check":
                return self.response(200, self.app.connect_bot(recheck=True))
            match = re.fullmatch(r"/api/chats/(\d+)/(review|verify)", path)
            if match:
                chat_id = int(match[1])
                if match[2] == "verify":
                    return self.response(200, self.app.verify(chat_id, data.get("telegram_id")))
                db.review_chat(chat_id, data.get("review"), data.get("note"), data.get("operator_id"))
                self.app.campaign.add_target(chat_id)
                return self.response(200, {"ok": True})
            if path == "/api/jobs":
                run_at = float(data.get("run_at") or time.time())
                if not math.isfinite(run_at) or run_at > time.time() + 365 * 86400:
                    raise ValueError("Выбери дату в пределах ближайшего года.")
                sender = data.get("sender_account_id")
                if sender not in (None, ""):
                    if not isinstance(sender, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", sender):
                        raise ValueError("Выбери аккаунт из списка.")
                    self.app.dialogues.require_qualified(sender)
                return self.response(200, {"id": db.queue(data.get("chat_id"), data.get("mode"), run_at,
                                                          self.app.live, sender or None)})
            match = re.fullmatch(r"/api/jobs/(\d+)/cancel", path)
            if match:
                db.cancel(int(match[1]))
                return self.response(200, {"ok": True})
            match = re.fullmatch(r"/api/jobs/(\d+)/reconcile", path)
            if match:
                db.reconcile(int(match[1]), data.get("remote_id"))
                return self.response(200, {"ok": True})
            return self.response(404, {"error": "Действие не найдено."})
        except (ValueError, TypeError, BadZipFile, TelegramError, MarketError, OSError, sqlite3.Error) as error:
            return self.response(400, {"error": str(error)[:260]})


def main():
    parser = argparse.ArgumentParser(description="Локальная панель размещений")
    parser.add_argument("--port", type=int, default=9011)
    parser.add_argument("--data-dir", type=Path, default=DATA)
    parser.add_argument("--bot", action="store_true", help="Включить команды бота для владельца")
    parser.add_argument("--live", action="store_true", help="Разрешить запланированные размещения в согласованных чатах")
    parser.add_argument("--import-xlsx", type=Path, help="Импортировать книгу и завершить работу")
    parser.add_argument("--check-bot", action="store_true", help="Проверить Bot API и прокси без чтения обновлений")
    market_commands = parser.add_mutually_exclusive_group()
    market_commands.add_argument("--configure-lzt", action="store_true", help="Проверить и сохранить токен LZT Market")
    market_commands.add_argument("--check-lzt", action="store_true", help="Проверить доступ к LZT Market без покупки")
    args = parser.parse_args()
    if args.configure_lzt or args.check_lzt:
        try:
            if args.configure_lzt:
                configure_market(args.data_dir)
            else:
                Market.for_panel(args.data_dir).check()
        except (MarketError, ValueError, OSError) as error:
            raise SystemExit(str(error)) from None
        print("Доступ к LZT Market подтверждён.")
        return
    if args.import_xlsx:
        args.data_dir.mkdir(parents=True, exist_ok=True)
        db = Store(args.data_dir / "outreach.db")
        records, stats = read_catalog(args.import_xlsx.read_bytes(), args.import_xlsx.name)
        print(json.dumps(db.import_catalog(records, stats), ensure_ascii=False))
        return
    app = Application(args.data_dir, enable_bot=args.bot, live=args.live)
    if args.check_bot:
        status = app.connect_bot(recheck=True)
        print(json.dumps(status, ensure_ascii=False))
        raise SystemExit(0 if status["status"] == "ready" else 1)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        app.store.recover()
        app.store.recover_lzt_orders()
        app.inbox.recover()
        app.port = server.server_address[1]
        server.app = app
        workers = [
            threading.Thread(target=app.proxy_gate.monitor, args=(app.stop,),
                             kwargs={"reconnect": lambda: app.connect_bot(recheck=True)},
                             name="proxy-health", daemon=True),
            threading.Thread(target=app.dialogues.run, name="dialogues", daemon=True),
            threading.Thread(target=app.campaign.run, name="campaign", daemon=True),
            threading.Thread(target=app.queue_loop, name="queue", daemon=True),
            threading.Thread(target=app.bot_loop, name="telegram", daemon=True),
            threading.Thread(target=app.comment_reply_loop, name="comment-replies", daemon=True),
            threading.Thread(target=app.account_comments.run, name="account-comments", daemon=True),
            threading.Thread(target=app.accounts.start, args=(app.stop,), name="accounts", daemon=True),
            threading.Thread(target=discovery_worker, args=(app,), name="discovery", daemon=True),
        ]
        for worker in workers:
            worker.start()
        print(f"Панель открыта на http://127.0.0.1:{app.port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            app.stop.set()


if __name__ == "__main__":
    main()
