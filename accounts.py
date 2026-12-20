"""Receive private messages and answer through explicitly authorised accounts."""
import asyncio
from concurrent.futures import CancelledError, TimeoutError as ReplyTimeout
import json
from pathlib import Path
import re
from secrets import choice
import sqlite3
import sys
import threading
import time
from urllib.parse import unquote, urlsplit

from proxy_gate import ProxyBlocked, normalize_proxy
from telegram_bot import TelegramError, credentials, reveal_secret

DEPENDENCIES = Path(__file__).resolve().parent / "data" / "python-deps"
if DEPENDENCIES.is_dir():
    sys.path.insert(0, str(DEPENDENCIES))


def proxy_settings(url):
    parsed = urlsplit(normalize_proxy(url))
    return {"proxy_type": "socks5", "addr": parsed.hostname, "port": parsed.port, "rdns": True,
            "username": unquote(parsed.username), "password": unquote(parsed.password)}


def create_client(session, api_id, api_hash, proxy, receive_updates=True):
    from telethon import TelegramClient

    return TelegramClient(str(session), api_id, api_hash, proxy=proxy_settings(proxy),
                          timeout=12, connection_retries=0, request_retries=0, auto_reconnect=False,
                          flood_sleep_threshold=0, raise_last_call_error=True,
                          sequential_updates=True, receive_updates=receive_updates,
                          device_model="Панель Клиент в один клик")


def account_configs(folder):
    records = {}
    if not folder.exists():
        return records
    for path in folder.glob("*.json"):
        if not re.fullmatch(r"[1-9]\d{0,15}", path.stem):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if str(data["id"]) != path.stem or not isinstance(data["name"], str):
                continue
            records[path.stem] = data
        except (OSError, KeyError, TypeError, ValueError):
            continue
    return records


def archive_peer_flood(folder, account_id, *, restricted=False):
    if not re.fullmatch(r"[1-9]\d{0,15}", account_id):
        raise ValueError("Некорректный ID аккаунта.")
    archive = folder / ("telegram-restricted" if restricted else "peer-flood")
    archive.mkdir(mode=0o700, exist_ok=True)
    source = folder / f"{account_id}.json"
    pending = archive / f"{account_id}.pending"
    try:
        source.rename(pending)
    except FileNotFoundError:
        return False
    return True


def private_message(event, own_id, sender):
    peer_id = event.chat_id
    if (not event.is_private or event.out or type(peer_id) is not int or peer_id <= 0
            or peer_id in (777000, own_id) or event.sender_id != peer_id or getattr(sender, "bot", False)):
        return None
    message = event.message
    result = {
        "chat": {"type": "private", "id": peer_id},
        "from": {"id": peer_id, "first_name": getattr(sender, "first_name", None),
                 "last_name": getattr(sender, "last_name", None), "username": getattr(sender, "username", None)},
        "message_id": message.id,
        "date": int(message.date.timestamp()),
        "text": event.raw_text or "",
    }
    for field in ("photo", "video", "animation", "audio", "voice", "video_note", "sticker", "document",
                  "contact", "location", "poll"):
        field_value = getattr(message, "gif" if field == "animation" else field, None)
        if field_value:
            result[field] = True
            break
    return result


class Accounts:
    def __init__(self, data, inbox, stats=None, gate=None):
        self.data = Path(data)
        self.folder = self.data / "accounts"
        self.inbox = inbox
        self.stats = stats
        self.gate = gate
        self.loop = None
        self.clients = {}
        self.identities = {}
        self._state = {}
        self._profile_names = {}
        self._guard = threading.Lock()
        self._active_actions = set()
        self._last_action = {}
        self._startup_action_at = time.monotonic()
        self.campaign = None

    def status(self, key, status, detail=""):
        with self._guard:
            self._state[key] = {"status": status, "detail": detail}

    def summary(self):
        records = account_configs(self.folder)
        with self._guard:
            return [{"id": key, "name": self._profile_names.get(key, item["name"]),
                     "username": item.get("username", ""),
                     **self._state.get(key, {"status": "waiting", "detail": ""})}
                    for key, item in records.items()]

    async def watch_guarded(self, key, config, stop):
        if self.gate is None:
            return await self.watch(key, config, stop)
        loop = asyncio.get_running_loop()
        try:
            with self.gate.track(asyncio.current_task, lambda task: loop.call_soon_threadsafe(task.cancel)):
                await self.watch(key, config, stop)
        except ProxyBlocked:
            self.status(key, "error", self.gate.fault)
            raise asyncio.CancelledError from None
        except asyncio.CancelledError:
            if not self.gate.ready.is_set():
                self.status(key, "error", self.gate.fault)
            raise

    async def watch(self, key, config, stop):
        from python_socks import ProxyError
        from telethon import errors, events, types, utils

        while not stop.is_set():
            client = None
            reconnect_delay = 20
            try:
                self.status(key, "connecting")
                proxy = self.gate.url if self.gate else credentials(self.data)[1]
                session = self.folder / key / "telegram.session"
                if not session.is_file():
                    self.status(key, "error", "Файл сеанса отсутствует. Требуется вход в Telegram.")
                    return
                client = create_client(session, config["api_id"], reveal_secret(config["api_hash"]), proxy)

                async def on_message(event):
                    if not event.is_private or event.out or event.chat_id in (777000, int(key)):
                        return
                    sender = event.sender
                    if sender is None:
                        try:
                            sender = await event.get_sender()
                        except (errors.RPCError, ValueError, OSError):
                            pass
                    message = private_message(event, int(key), sender)
                    if message:
                        while not stop.is_set():
                            try:
                                await asyncio.to_thread(self.inbox.receive, message, key)
                                break
                            except sqlite3.OperationalError:
                                await asyncio.sleep(2)

                if self.stats is not None:
                    async def on_group_send(event):
                        if event.is_group and event.chat_id is not None:
                            await asyncio.to_thread(self.stats.record_activity, key, "group_send",
                                                    event.chat_id, event.id, event.date.timestamp())

                    async def on_join(event):
                        if (event.is_group and event.chat_id is not None and (event.user_joined or event.user_added)
                                and int(key) in event.user_ids):
                            message = event.action_message
                            await asyncio.to_thread(self.stats.record_activity, key, "join", event.chat_id,
                                                    0, message.date.timestamp() if message else time.time())
                            if self.campaign:
                                await asyncio.to_thread(self.campaign.mark_join_event, key)

                    async def on_participant(update):
                        if not isinstance(update, types.UpdateChannelParticipant) or update.user_id != int(key):
                            return
                        participant = update.new_participant
                        if self.campaign and isinstance(participant, (types.ChannelParticipant, types.ChannelParticipantSelf)):
                            await asyncio.to_thread(self.campaign.mark_join_event, key)
                        if not isinstance(participant, types.ChannelParticipantBanned):
                            return
                        rights = participant.banned_rights
                        if rights.view_messages or rights.send_messages:
                            code = "CHAT_ACCESS_RESTRICTED" if rights.view_messages else "CHAT_WRITE_FORBIDDEN"
                            seconds = rights.until_date.timestamp() - time.time() if rights.until_date else None
                            peer_id = utils.get_peer_id(types.PeerChannel(update.channel_id))
                            await asyncio.to_thread(self.stats.record_restriction, key, code, "group",
                                                    peer_id, seconds)

                    client.add_event_handler(on_group_send, events.NewMessage(outgoing=True))
                    client.add_event_handler(on_join, events.ChatAction())
                    client.add_event_handler(on_participant, events.Raw(types.UpdateChannelParticipant))
                client.add_event_handler(on_message, events.NewMessage(incoming=True))
                await asyncio.wait_for(client.connect(), timeout=25)
                me = await asyncio.wait_for(client.get_me(), timeout=18)
                if me is None or me.bot or str(me.id) != key:
                    self.status(key, "error", "Сеанс недействителен или относится к другому аккаунту.")
                    return
                if await self.check_frozen(key, client):
                    return
                if config.get("source") == "lzt":
                    self.cache_profile_name(key, me)
                self.identities[key] = me
                self.clients[key] = client
                self.status(key, "ready")
                await client.catch_up()
                disconnected = client.disconnected
                while not stop.is_set():
                    done, _ = await asyncio.wait((disconnected,), timeout=15 * 60)
                    if done:
                        await disconnected
                        break
                    if await self.check_frozen(key, client):
                        return
                if self.gate and not stop.is_set():
                    self.gate.trip(source="Telegram account session disconnected")
                self.status(key, "waiting", "Связь прервалась. Подключение будет повторено.")
            except (errors.UserDeactivatedBanError, errors.FrozenMethodInvalidError) as error:
                await self.note_restriction(key, error, "connection")
                self.status(key, "error", "Telegram сообщил, что аккаунт заблокирован.")
                return
            except errors.PeerFloodError as error:
                await self.note_restriction(key, error, "connection")
                return
            except (errors.FloodWaitError, errors.FloodPremiumWaitError) as error:
                await self.note_restriction(key, error, "connection")
                reconnect_delay = max(reconnect_delay, error.seconds)
                self.status(key, "waiting", f"Telegram просит подождать {error.seconds} сек.")
            except (errors.AuthKeyUnregisteredError, errors.SessionRevokedError):
                self.status(key, "error", "Telegram отозвал сеанс. Требуется повторный вход.")
                return
            except (OSError, TimeoutError, ProxyError) as error:
                if self.gate:
                    self.gate.trip(source=f"Telegram account connection: {type(error).__name__}")
                self.status(key, "error", "Связь с Telegram через SOCKS5 прервана.")
            except (ValueError, KeyError, TypeError) as error:
                self.status(key, "error", str(error)[:180])
                return
            except Exception as error:
                self.status(key, "error", f"Соединение с Telegram через прокси недоступно ({type(error).__name__}).")
            finally:
                self.clients.pop(key, None)
                self.identities.pop(key, None)
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception as error:
                        self.status(key, "error", f"Не удалось завершить соединение ({type(error).__name__}).")
            await asyncio.sleep(reconnect_delay)

    async def run(self, stop):
        self.loop = asyncio.get_running_loop()
        tasks = {}
        try:
            while not stop.is_set():
                configs = account_configs(self.folder)
                for key in tasks.keys() - configs.keys():
                    task = tasks.pop(key)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    self.status(key, "waiting")
                for key in [key for key, task in tasks.items() if task.cancelled()]:
                    tasks.pop(key)
                for key, config in configs.items():
                    if key in tasks or (self.gate and not self.gate.ready.is_set()):
                        continue
                    try:
                        import telethon  # noqa: F401
                    except ImportError:
                        self.status(key, "error", "Установи зависимости Telethon из requirements.txt.")
                        continue
                    tasks[key] = asyncio.create_task(self.watch_guarded(key, config, stop))
                await asyncio.sleep(3)
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            self.loop = None

    def start(self, stop):
        asyncio.run(self.run(stop))

    async def check_frozen(self, account_id, client):
        from telethon import functions

        settings = await asyncio.wait_for(client(functions.help.GetAppConfigRequest(hash=0)), timeout=18)
        fields = getattr(getattr(settings, "config", None), "value", ())
        if any(field.key == "freeze_since_date" and getattr(field.value, "value", 0) for field in fields):
            await self.archive_restricted(account_id)
            return True
        return False

    async def archive_restricted(self, account_id):
        await asyncio.to_thread(archive_peer_flood, self.folder, account_id, restricted=True)
        self.status(account_id, "error", "Telegram заморозил или заблокировал аккаунт.")

    async def note_restriction(self, account_id, error, scope):
        kind = type(error).__name__
        if kind == "PeerFloodError":
            await asyncio.to_thread(archive_peer_flood, self.folder, account_id)
            self.status(account_id, "error", "Аккаунт выведен из работы: PEER_FLOOD.")
        elif kind in {"UserDeactivatedBanError", "FrozenMethodInvalidError"}:
            await self.archive_restricted(account_id)
        elif self.campaign and kind in {"FloodWaitError", "FloodPremiumWaitError"}:
            await asyncio.to_thread(self.campaign.flood, account_id, getattr(error, "seconds", 0))
        if self.stats is not None:
            try:
                await asyncio.to_thread(self.stats.record_rpc, account_id, error, scope)
            except sqlite3.Error:
                # Preserve the Telegram error returned by the original operation.
                pass

    def cache_profile_name(self, account_id, user):
        name = " ".join(part for part in (user.first_name, user.last_name) if part) or account_id
        with self._guard:
            self._profile_names[account_id] = name

    async def _profile_operation(self, account_id, action, value):
        self.require_active(account_id)
        if self.gate:
            self.gate.require()
        from telethon import errors, functions, types

        client = self.clients.get(account_id)
        if client is None or not client.is_connected():
            raise TelegramError("Аккаунт сейчас не подключён.", 409)
        try:
            if action == "avatar":
                return await client.download_profile_photo("me", file=bytes, download_big=False)
            if action == "upload":
                upload = await client.upload_file(value, file_name="avatar.jpg")
                await client(functions.photos.UploadProfilePhotoRequest(file=upload))
                return {"ok": True}
            if action == "fields":
                first_name, last_name, about = value
                user = await client(functions.account.UpdateProfileRequest(first_name=first_name, last_name=last_name,
                                                                          about=about))
            else:
                full = await client(functions.users.GetFullUserRequest(types.InputUserSelf()))
                user = next((user for user in full.users if user.id == full.full_user.id), None)
                about = full.full_user.about or ""
            if user is None:
                raise TelegramError("Сеанс аккаунта недействителен. Подключи аккаунт заново.", 409)
            self.cache_profile_name(account_id, user)
            return {"first_name": user.first_name or "", "last_name": user.last_name or "",
                    "about": about, "has_avatar": bool(user.photo)}
        except (OSError, TimeoutError) as error:
            if self.gate:
                self.gate.trip(source=f"Telegram account profile: {type(error).__name__}")
            raise TelegramError("Связь с Telegram через SOCKS5 прервана.") from error
        except errors.AboutTooLongError as error:
            raise TelegramError("Описание длиннее лимита Telegram для этого аккаунта.", 400) from error
        except (errors.FloodWaitError, errors.FloodPremiumWaitError) as error:
            await self.note_restriction(account_id, error, "profile")
            raise TelegramError(f"Telegram просит подождать {error.seconds} сек.", 429, error.seconds) from error
        except errors.RPCError as error:
            await self.note_restriction(account_id, error, "profile")
            raise TelegramError(f"Telegram отклонил операцию с профилем ({type(error).__name__}).",
                                int(error.code or 0)) from error

    def profile_operation(self, account_id, action, value=None):
        loop = self.loop
        if loop is None or not loop.is_running():
            raise TelegramError("Подключение аккаунтов остановлено.", 409)
        future = asyncio.run_coroutine_threadsafe(self._profile_operation(account_id, action, value), loop)
        try:
            return future.result(timeout=40)
        except ReplyTimeout as error:
            future.cancel()
            raise TelegramError("Telegram не подтвердил результат. Открой профиль снова, чтобы проверить изменения.") from error
        except CancelledError as error:
            raise TelegramError("Соединение с Telegram прервалось.") from error

    async def _send(self, account_id, peer_id, body, scope='reply', peer_hint=None, bold=()):
        if self.gate:
            self.gate.require()
        from telethon import errors, functions, types, utils

        client = self.clients.get(account_id)
        if client is None or not client.is_connected():
            raise TelegramError("Аккаунт сейчас не подключён.", 409)
        try:
            lookup = peer_id
            if scope == "dialogue":
                target = self.identities.get(str(peer_id))
                if target is None or not self.stats:
                    raise ValueError("Собеседник отключён.")
                try:
                    peer = await client.get_input_entity(peer_id)
                except ValueError:
                    if target.username:
                        peer = await client.get_input_entity(f"@{target.username}")
                    elif target.phone:
                        resolved = await client(functions.contacts.ResolvePhoneRequest(phone=target.phone))
                        peer = next((utils.get_input_peer(user) for user in resolved.users if user.id == peer_id), None)
                    else:
                        raise
                if not isinstance(peer, types.InputPeerUser) or peer.user_id != peer_id:
                    raise ValueError("Получатель не совпадает с выбранным аккаунтом.")
            elif scope == "group":
                entity = await client.get_entity(peer_hint or peer_id)
                if (utils.get_peer_id(entity) != peer_id
                        or not isinstance(entity, (types.Chat, types.Channel))
                        or getattr(entity, "left", False) or getattr(entity, "deactivated", False)
                        or getattr(entity, "broadcast", False)):
                    raise ValueError("У аккаунта нет доступа к согласованной группе.")
                peer = utils.get_input_peer(entity)
            else:
                peer = await client.get_input_entity(lookup)
            if self.gate:
                self.gate.require()
            if scope == "dialogue" and body is None:
                async def send_sticker():
                    pack = await client(functions.messages.GetStickerSetRequest(
                        stickerset=types.InputStickerSetShortName("Animals"), hash=0))
                    if not pack.documents:
                        raise ValueError("В наборе нет стикеров.")
                    if self.gate:
                        self.gate.require()
                    return await client.send_file(peer, choice(pack.documents))
                result = await asyncio.wait_for(send_sticker(), timeout=18)
            else:
                entities = [types.MessageEntityBold(start, end - start) for start, end in bold]
                result = await asyncio.wait_for(
                    client.send_message(peer, body, parse_mode=None, formatting_entities=entities, link_preview=False),
                    timeout=18)
            return result.id
        except (OSError, TimeoutError) as error:
            if self.gate:
                self.gate.trip(source=f"Telegram account send: {type(error).__name__}")
            raise TelegramError("Связь с Telegram через SOCKS5 прервана.") from error
        except ValueError as error:
            message = {
                "dialogue": "Не удалось открыть личный чат между купленными аккаунтами. Проверь имя пользователя или доступность контакта.",
                "group": "Аккаунт не смог открыть согласованную группу. Проверь, что он в неё вступил.",
            }.get(scope, "Аккаунт не смог найти собеседника. Дождись нового входящего сообщения.")
            raise TelegramError(message, 400) from error
        except (errors.FloodWaitError, errors.FloodPremiumWaitError) as error:
            await self.note_restriction(account_id, error, scope)
            raise TelegramError(f"Telegram просит подождать {error.seconds} сек.", 429, error.seconds) from error
        except errors.RPCError as error:
            await self.note_restriction(account_id, error, scope)
            raise TelegramError(f"Telegram отклонил ответ ({type(error).__name__}).", int(error.code or 0)) from error

    def archive_manually(self, account_id):
        if not re.fullmatch(r"[1-9]\d{0,15}", account_id):
            raise ValueError("Некорректный ID аккаунта.")
        archive = self.folder / "removed"
        archive.mkdir(mode=0o700, exist_ok=True)
        source = self.folder / f"{account_id}.json"
        target = archive / source.name
        try:
            if target.exists() and source.exists():
                raise ValueError("В архиве уже есть запись этого аккаунта.")
            source.rename(target)
        except FileNotFoundError:
            if not target.is_file():
                raise ValueError("Подключённый аккаунт не найден.") from None

    def require_active(self, account_id):
        if not (self.folder / f"{account_id}.json").is_file():
            raise TelegramError("Аккаунт выведен из работы.", 409)

    async def _serialized(self, account_id, operation, *args):
        self.require_active(account_id)
        now = time.monotonic()
        if account_id in self._active_actions:
            raise TelegramError("У аккаунта уже выполняется действие.", 409, 10)
        wait = self._last_action.get(account_id, self._startup_action_at) + 10 - now
        if wait > 0:
            raise TelegramError("Пауза между действиями аккаунта.", 409, int(wait) + 1)
        self._active_actions.add(account_id)
        try:
            if self.campaign:
                until, reason = await asyncio.to_thread(self.campaign.account_rest, account_id)
                remaining = int(until - time.time())
                if remaining > 0:
                    raise TelegramError(reason, 409, remaining + 1)
            if self.gate:
                loop = asyncio.get_running_loop()
                with self.gate.track(asyncio.current_task, lambda task: loop.call_soon_threadsafe(task.cancel)):
                    return await operation(account_id, *args)
            return await operation(account_id, *args)
        finally:
            self._last_action[account_id] = time.monotonic()
            self._active_actions.discard(account_id)

    async def _campaign_operation(self, account_id, operation, row, message):
        self.require_active(account_id)
        from python_socks import ProxyError
        from telethon import errors
        from campaign_telegram import perform

        if self.gate:
            self.gate.require()
        client = self.clients.get(account_id)
        if client is None or not client.is_connected():
            raise TelegramError("Аккаунт сейчас не подключён.", 409)
        try:
            if operation == "comment":
                from account_comments import perform_account_comment
                task = perform_account_comment(client, row)
            else:
                task = perform(client, self.gate, operation, row, message, set(map(int, self.identities)))
            return await asyncio.wait_for(task, 45)
        except (OSError, TimeoutError, ProxyError) as error:
            if self.gate:
                self.gate.trip(source=f"Telegram account campaign: {type(error).__name__}")
            raise TelegramError("Связь с Telegram через SOCKS5 прервана. Проверь результат в группе.") from error
        except errors.RPCError as error:
            await self.note_restriction(account_id, error, "group")
            name = type(error).__name__
            result = TelegramError(f"Telegram отклонил действие ({name}).",
                                   int(error.code or 0), getattr(error, "seconds", 0))
            result.rpc_name = name
            raise result from error
        except ValueError as error:
            detail = str(error) if operation == "comment" else "Telegram не смог открыть группу."
            raise TelegramError(detail, 400) from error

    def campaign_operation(self, account_id, operation, row, message):
        loop = self.loop
        if loop is None or not loop.is_running():
            raise TelegramError("Подключение аккаунтов остановлено.", 409)
        call = (self._serialized(account_id, self._campaign_operation, operation, row, message)
                if operation in ("join", "send", "subscribe", "confirm", "comment")
                else self._campaign_operation(account_id, operation, row, message))
        future = asyncio.run_coroutine_threadsafe(call, loop)
        try:
            return future.result(timeout=50)
        except ReplyTimeout as error:
            future.cancel()
            raise TelegramError("Telegram не подтвердил результат. Проверь группу.") from error
        except CancelledError as error:
            raise TelegramError("Соединение с Telegram прервалось.") from error

    async def _search_comment_sources(self, account_id, search, items, youtube, on_unavailable):
        from comment_sources import collect
        from telethon import errors

        client = self.clients.get(account_id)
        if client is None or not client.is_connected():
            raise TelegramError("Аккаунт поиска сейчас не подключён.", 409)
        try:
            return await asyncio.wait_for(collect(client, search, items, youtube, on_unavailable=on_unavailable), timeout=70)
        except errors.FloodWaitError as error:
            await self.note_restriction(account_id, error, "group")
            raise TelegramError(f"Telegram ограничил поиск на {error.seconds} сек.", 429, error.seconds) from error
        except errors.FrozenMethodInvalidError as error:
            await self.note_restriction(account_id, error, "group")
            raise TelegramError("Аккаунт не может выполнять поиск в Telegram.", 403) from error
        except (RuntimeError, TimeoutError) as error:
            if "report" in search:
                search["report"]["warning"] = ("Проверка заняла 70 секунд. Результаты могут быть неполными."
                                              if isinstance(error, TimeoutError) else "Проверка прервалась. Возможна неполная выдача.")
            if items:
                return
            raise ValueError("Поиск каналов временно недоступен. Попробуй позже.") from error

    def search_comment_sources(self, search, items, youtube, on_unavailable, *, account_ids=None):
        loop = self.loop
        if loop is None or not loop.is_running():
            raise ValueError("Подключение аккаунтов для поиска остановлено.")
        for account in self.summary():
            if account["status"] != "ready" or (account_ids is not None and account["id"] not in account_ids):
                continue
            future = asyncio.run_coroutine_threadsafe(
                self._serialized(account["id"], self._search_comment_sources, search, items, youtube, on_unavailable), loop)
            try:
                return future.result(timeout=75)
            except TelegramError as error:
                if error.code not in (403, 409):
                    raise
            except ReplyTimeout as error:
                future.cancel()
                raise ValueError("Время ожидания поиска истекло.") from error
            except CancelledError as error:
                raise ProxyBlocked("Связь с Telegram прервалась во время поиска.") from error
        raise ValueError("Нет готового аккаунта для поиска каналов. Проверь подключение или повтори поиск позже.")

    def comment_operation(self, job):
        return self.campaign_operation(job["account_id"], "comment", job, None)

    def reply(self, account_id, peer_id, body):
        return self.send(account_id, peer_id, body)

    def dialogue(self, account_id, recipient, body):
        return self.send(account_id, int(recipient), body, "dialogue")

    def send(self, account_id, peer_id, body, scope="reply", peer_hint=None, *, bold=()):
        loop = self.loop
        if loop is None or not loop.is_running():
            raise TelegramError("Приём сообщений аккаунтов остановлен.", 409)
        future = asyncio.run_coroutine_threadsafe(
            self._serialized(account_id, self._send, peer_id, body, scope, peer_hint, bold), loop)
        try:
            return future.result(timeout=25)
        except ReplyTimeout as error:
            future.cancel()
            raise TelegramError("Время ожидания ответа Telegram истекло.") from error
        except CancelledError as error:
            raise TelegramError("Соединение прервалось во время ответа.") from error
