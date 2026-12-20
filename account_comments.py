"""Two-reply cycles for personal accounts on administrator-approved discussions."""

import random
import re
import secrets
import sqlite3
import time

from campaign_telegram import can_write
from comment_schedule import SCHEMA as SCHEDULE_SCHEMA
from neurocomments import compose_reply, require_discussion_admin
from proxy_gate import ProxyBlocked
from telegram_bot import TelegramError


WAIT_LIMIT = 24 * 60 * 60
POLL_INTERVAL = 60
ACCESS_PHASES = {
    "check_channel", "join_channel", "wait_channel", "check_discussion",
    "join_discussion", "wait_discussion", "first_post", "first_reply",
}
CLEANUP = {"leave_discussion", "leave_channel"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS comment_account_cycles (
    account_id TEXT NOT NULL,
    channel_id INTEGER NOT NULL REFERENCES comment_channels(chat_id),
    discussion_id INTEGER NOT NULL,
    approved_by INTEGER NOT NULL,
    phase TEXT NOT NULL DEFAULT 'check_channel',
    next_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    owns_channel INTEGER NOT NULL DEFAULT 0,
    owns_discussion INTEGER NOT NULL DEFAULT 0,
    joined_channel INTEGER NOT NULL DEFAULT 0,
    joined_discussion INTEGER NOT NULL DEFAULT 0,
    requested_channel INTEGER NOT NULL DEFAULT 0,
    requested_discussion INTEGER NOT NULL DEFAULT 0,
    target_post INTEGER NOT NULL DEFAULT 0,
    first_cursor INTEGER NOT NULL DEFAULT 0,
    first_album INTEGER NOT NULL DEFAULT 0,
    random_id INTEGER NOT NULL DEFAULT 0,
    reply TEXT NOT NULL DEFAULT '',
    successful_replies INTEGER NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, channel_id)
);
"""


def verify_approval(bot, channel_id, discussion_id, owner):
    channel = bot.call("getChat", {"chat_id": channel_id})
    if channel.get("linked_chat_id") != discussion_id:
        raise ValueError("У канала изменилась привязанная группа обсуждений.")
    require_discussion_admin(bot, discussion_id, owner)


class AccountComments:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        with self.store.connect() as con:
            con.executescript(SCHEMA + SCHEDULE_SCHEMA)

    def start(self, owner, channel_id, account_id, *, from_search=False, run_id=None):
        if type(owner) is not int or owner <= 0:
            raise ValueError("Открой мини-приложение от своего аккаунта Telegram.")
        if account_id not in {account["id"] for account in self.app.accounts.summary()}:
            raise ValueError("Выбери подключённый Telegram-аккаунт.")
        bot = self.app.client
        if bot is None:
            raise ValueError("Бот ещё подключается к Telegram.")
        with self.store.connect() as con:
            channel = con.execute(
                "SELECT discussion_id FROM comment_channels WHERE chat_id=? AND archived=0",
                (channel_id,),
            ).fetchone()
        if channel is None:
            raise ValueError("Сначала подключи площадку.")
        discussion = channel["discussion_id"]
        verify_approval(bot, channel_id, discussion, owner)
        now = time.time()
        with self.store.connect(immediate=True) as con:
            if run_id is not None and not con.execute(
                "SELECT 1 FROM comment_search_runs WHERE id=? AND owner=? AND active=1", (run_id, owner)
            ).fetchone():
                raise ValueError("Нейрокомментинг остановлен.")
            if not con.execute("""
                SELECT 1 FROM comment_channels WHERE chat_id=? AND archived=0 AND discussion_id=?
            """, (channel_id, discussion)).fetchone():
                raise ValueError("Площадка изменилась. Открой её заново.")
            if from_search and con.execute("SELECT 1 FROM comment_account_cycles WHERE channel_id=?",
                                           (channel_id,)).fetchone():
                raise ValueError("Для этого канала уже запускали цикл.")
            started = con.execute("""
                INSERT OR IGNORE INTO comment_account_cycles
                (account_id, channel_id, discussion_id, approved_by, next_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (account_id, channel_id, discussion, owner, now, now + WAIT_LIMIT)).rowcount
            if not started:
                raise ValueError("Для этого аккаунта и канала уже есть запись в журнале циклов.")
            if run_id is not None:
                con.execute("INSERT INTO comment_search_run_cycles VALUES (?, ?, ?)",
                            (account_id, channel_id, run_id))

    def enqueue_from_search(self, channels, owner, *, account_ids=None, run_id=None, offset=0):
        """Connect and queue search results after checking the requesting administrator."""
        accounts = [a["id"] for a in self.app.accounts.summary() if a["status"] == "ready"]
        if account_ids is not None:
            accounts = [account for account in account_ids if account in accounts]
        bot = self.app.client
        if not accounts or bot is None or type(owner) is not int or owner <= 0:
            for channel in channels:
                channel["reason"] = ("Нет готовых аккаунтов" if not accounts else
                                     "Бот подключается" if bot is None else "Не определён пользователь")
            return 0
        with self.store.connect() as con:
            registered = {row["chat_id"]: row for row in con.execute("""
                SELECT c.chat_id, c.archived, c.approval,
                    (SELECT MAX(r.phase <> 'done') FROM comment_account_cycles r
                     WHERE r.channel_id=c.chat_id) AS active
                FROM comment_channels c
            """)}
        started = 0
        seen = set()
        for channel in channels:
            channel_id = int(channel["chat_id"])
            if channel_id in seen:
                channel["reason"] = "Повтор в выдаче"
                continue
            seen.add(channel_id)
            saved = registered.get(channel_id)
            if saved and saved["active"]:
                channel["reason"] = "В работе"
                continue
            if saved and (saved["archived"] or saved["active"] is not None):
                channel["reason"] = "В архиве" if saved["archived"] else "Уже есть в истории"
                continue
            if run_id is not None and not self.search_run_active(run_id):
                break
            try:
                if not saved or saved["approval"].strip() in ("", "search"):
                    self.app.neurocomments.add_channel(
                        bot, {"channel": channel.get("username") or str(channel_id)}, owner, expected_chat_id=channel_id,
                    )
                self.start(owner, channel_id, accounts[(offset + started) % len(accounts)],
                           from_search=True, run_id=run_id)
            except (ValueError, TelegramError) as error:
                channel["reason"] = str(error)[:200]
                self.store.event("account_comments", f"Цикл поиска для канала {channel_id}: {error}")
                if isinstance(error, TelegramError) and error.retry_after:
                    if not started:
                        raise
                    break
                continue
            channel["reason"] = "Цикл запущен"
            started += 1
        if started:
            self.store.event("account_comments", f"Автозапуск: {started} циклов из поиска.")
        return started

    def search_run_active(self, run_id):
        with self.store.connect() as con:
            return con.execute("SELECT 1 FROM comment_search_runs WHERE id=? AND active=1", (run_id,)).fetchone() is not None

    def overview(self):
        accounts = self.app.accounts.summary()
        names = {account["id"]: account["name"] for account in accounts}
        with self.store.connect() as con:
            rows = con.execute("""
                SELECT r.account_id, r.channel_id, r.phase, r.next_at, r.expires_at,
                    r.joined_channel, r.joined_discussion, r.successful_replies,
                    r.outcome, r.detail, c.title, c.username
                FROM comment_account_cycles r JOIN comment_channels c ON c.chat_id=r.channel_id
                ORDER BY r.rowid DESC
            """).fetchall()
        return {
            "accounts": [{"id": a["id"], "name": a["name"]} for a in accounts],
            "cycles": [
                {**dict(row), "channel_id": str(row["channel_id"]),
                 "account_name": names.get(row["account_id"], row["account_id"])}
                for row in rows
            ],
        }

    def update(self, job, phase=None, *, delay=0, **changes):
        changes["phase"] = phase or job["phase"]
        changes["next_at"] = time.time() + delay
        if changes["phase"] in ACCESS_PHASES:
            changes["next_at"] = min(changes["next_at"], job["expires_at"])
        fields = ", ".join(f"{key}=?" for key in changes)
        with self.store.connect(immediate=True) as con:
            con.execute(f"UPDATE comment_account_cycles SET {fields} WHERE account_id=? AND channel_id=?",
                        (*changes.values(), job["account_id"], job["channel_id"]))

    def finish(self, job, outcome, detail=""):
        self.update(job, "leave_discussion", outcome=outcome, detail=detail, reply="")

    def tick(self):
        with self.store.connect() as con:
            row = con.execute("""
                SELECT r.*, c.username, c.archived, c.discussion_id AS current_discussion, s.id AS run_id
                FROM comment_account_cycles r JOIN comment_channels c ON c.chat_id=r.channel_id
                LEFT JOIN comment_search_run_cycles l ON l.account_id=r.account_id AND l.channel_id=r.channel_id
                LEFT JOIN comment_search_runs s ON s.id=l.run_id
                WHERE r.phase<>'done' AND (r.next_at<=? OR
                    (s.active=0 AND r.phase NOT IN ('leave_discussion', 'leave_channel')))
                ORDER BY r.next_at, r.rowid LIMIT 1
            """, (time.time(),)).fetchone()
        if row is None:
            return
        job = dict(row)
        phase = job["phase"]
        if phase not in CLEANUP:
            if job["run_id"] is not None and not self.search_run_active(job["run_id"]):
                self.finish(job, "cancelled", "Нейрокомментинг остановлен.")
                return
            if job["archived"] or job["current_discussion"] != job["discussion_id"]:
                self.finish(job, "cancelled", "Площадка отключена или группа обсуждения изменилась.")
                return
            if phase in ACCESS_PHASES and time.time() >= job["expires_at"]:
                self.finish(job, "expired", "За 24 часа не удалось подтвердить первый комментарий.")
                return
        try:
            self.step(job)
        except ProxyBlocked:
            self.update(job, delay=POLL_INTERVAL)
        except TelegramError as error:
            name = getattr(error, "rpc_name", "")
            if str(error) == "Аккаунт выведен из работы.":
                self.update(job, "done", outcome="exit_unconfirmed", detail=str(error), reply="")
            elif phase in {"first_reply", "second_reply"} and name == "RandomIdDuplicateError":
                self.finish(job, "uncertain", "Telegram уже обработал идентификатор отправки. Проверь комментарий.")
            elif error.retry_after or error.code in (0, 409) or error.code >= 500:
                delay = error.retry_after or POLL_INTERVAL
                changes = {} if phase in CLEANUP else {"detail": str(error)[:200]}
                self.update(job, delay=delay, **changes)
            elif phase in {"first_post", "first_reply"} and name in {
                "ChatWriteForbiddenError", "ChatSendPlainForbiddenError", "UserNotParticipantError",
            }:
                self.update(job, delay=POLL_INTERVAL, detail=str(error)[:200])
            elif phase in CLEANUP:
                self.cleanup_error(job, error)
            else:
                self.finish(job, "failed", str(error)[:200])
        except ValueError as error:
            if phase in CLEANUP:
                self.cleanup_error(job, error)
            else:
                self.finish(job, "failed", str(error)[:200])

    def cleanup_error(self, job, error):
        following = "leave_channel" if job["phase"] == "leave_discussion" else "done"
        detail = f"{job['detail']} Выход не подтверждён: {error}".strip()
        self.update(job, following, outcome="exit_unconfirmed", detail=detail[:200])

    def step(self, job):
        phase = job["phase"]
        if phase in CLEANUP:
            group = phase == "leave_discussion"
            target = "discussion" if group else "channel"
            changes = {}
            if job[f"owns_{target}"]:
                outcome = self.app.accounts.comment_operation(job)
                if outcome.get("requested"):
                    detail = (job["detail"] + " В Telegram ещё видна заявка на вступление.").strip()
                    changes["detail"] = detail[:200]
            self.update(job, "leave_channel" if group else "done", **changes)
            return

        if phase.startswith("join_") or phase.endswith("_reply"):
            bot = self.app.client
            if bot is None:
                self.update(job, delay=POLL_INTERVAL)
                return
            verify_approval(bot, job["channel_id"], job["discussion_id"], job["approved_by"])
            if job.get("run_id") is not None and not self.search_run_active(job["run_id"]):
                self.finish(job, "cancelled", "Нейрокомментинг остановлен.")
                return
        result = self.app.accounts.comment_operation(job)
        if phase in ("first_reply", "second_reply"):
            if not result.get("confirmed"):
                self.finish(job, "uncertain", "Telegram не подтвердил отправку.")
                return
            sent = job["successful_replies"] + 1
            destination = "second_post" if phase == "first_reply" else "leave_discussion"
            self.update(job, destination, successful_replies=sent, reply="",
                        outcome="complete" if sent == 2 else "", detail="")
        elif phase in ("first_post", "second_post"):
            if not result.get("post_id"):
                self.update(job, delay=POLL_INTERVAL, detail=result.get("detail", "Ожидаем пост."))
                return
            context = result["text"].strip()[:3500]
            if not context:
                self.finish(job, "failed", "У выбранного поста нет текста для ответа.")
                return
            reply = compose_reply(self.app.data, self.app.proxy_gate, context, automatic=True)
            if reply.upper().rstrip(".! ") == "ПРОПУСК":
                self.finish(job, "failed", "Модель вернула ПРОПУСК. Комментарий не отправлен.")
                return
            if re.search(r"@\w+", reply):
                self.finish(job, "failed", "Ответ содержал @упоминание. Комментарий не отправлен.")
                return
            if re.search(r"https?://|\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b", reply, re.I):
                self.finish(job, "failed", "Ответ содержал ссылку или домен. Комментарий не отправлен.")
                return
            cursor = result["cursor"] if phase == "first_post" else job["first_cursor"]
            album = result["album"] if phase == "first_post" else job["first_album"]
            self.update(job, phase.replace("_post", "_reply"), target_post=result["post_id"],
                        first_cursor=cursor, first_album=album, random_id=secrets.randbits(63) or 1,
                        reply=reply, detail="")
        else:
            self.membership_step(job, result)

    def membership_step(self, job, result):
        action, target = job["phase"].split("_", 1)
        if result.get("member"):
            following = "check_discussion" if target == "channel" else "first_post"
            self.update(job, following, **{
                f"joined_{target}": job[f"owns_{target}"], f"requested_{target}": 0, "detail": "",
            })
        elif action == "check":
            delay = random.randint(240, 480) if target == "channel" else 0
            self.update(job, f"join_{target}", delay=delay, **{f"owns_{target}": 1})
        else:
            self.update(job, f"wait_{target}", delay=POLL_INTERVAL,
                        **{f"requested_{target}": 1, "detail": "Ожидаем одобрения заявки."})

    def run(self):
        while not self.app.stop.wait(2):
            try:
                self.tick()
            except (OSError, sqlite3.Error) as error:
                print(f"Циклы аккаунтов: {type(error).__name__}.", flush=True)


async def resolve_channel(client, job):
    from telethon import types, utils

    try:
        channel = await client.get_entity(job["channel_id"])
    except ValueError:
        if not job["username"]:
            raise ValueError("Канал недоступен этому аккаунту. Для первого входа нужен публичный адрес.")
        username = "@" + job["username"]
        try:
            channel = await client.get_entity(username)
        except ValueError as error:
            raise ValueError(f"Telegram не смог открыть {username} с выбранного аккаунта.") from error
    if (not isinstance(channel, types.Channel) or not channel.broadcast
            or utils.get_peer_id(channel) != job["channel_id"]):
        raise ValueError("Адрес Telegram не совпадает с подключённым каналом.")
    return channel


async def resolve_discussion(client, channel, job):
    from telethon import functions, types, utils

    expected = job["discussion_id"]
    full = await client(functions.channels.GetFullChannelRequest(channel))
    for chat in full.chats:
        if (isinstance(chat, types.Channel) and chat.megagroup
                and utils.get_peer_id(chat) == expected and full.full_chat.linked_chat_id == chat.id):
            return chat
    raise ValueError("Аккаунту недоступна привязанная группа обсуждений.")


async def membership(client, entity):
    from telethon import errors, functions, types

    try:
        result = await client(functions.channels.GetParticipantRequest(entity, types.InputPeerSelf()))
    except errors.UserNotParticipantError:
        return False
    participant = result.participant
    if isinstance(participant, types.ChannelParticipantLeft):
        return False
    if isinstance(participant, types.ChannelParticipantBanned):
        if participant.left or participant.banned_rights.view_messages:
            return False
        entity.banned_rights = participant.banned_rights
    else:
        entity.banned_rights = None
    return True


async def perform_account_comment(client, job):
    from telethon import errors, functions, types, utils

    phase = job["phase"]
    if phase == "leave_discussion":
        try:
            entity = await client.get_entity(job["discussion_id"])
        except ValueError:
            entity = await resolve_discussion(client, await resolve_channel(client, job), job)
        if not isinstance(entity, types.Channel) or not entity.megagroup or utils.get_peer_id(entity) != job["discussion_id"]:
            raise ValueError("Не удалось подтвердить адрес группы для выхода.")
    else:
        channel = await resolve_channel(client, job)
        entity = (channel if phase.endswith("_channel") else
                  await resolve_discussion(client, channel, job))
    if phase in CLEANUP:
        try:
            await client(functions.channels.LeaveChannelRequest(entity))
        except errors.UserNotParticipantError:
            target = phase.removeprefix("leave_")
            return {"requested": bool(job[f"requested_{target}"])}
        return {}

    member = await membership(client, entity)
    if phase.startswith(("check_", "wait_")):
        return {"member": member}
    if phase.startswith("join_"):
        if not member:
            try:
                await client(functions.channels.JoinChannelRequest(entity))
            except errors.InviteRequestSentError:
                return {"member": False, "requested": True}
            except errors.UserAlreadyParticipantError:
                pass
        return {"member": member or await membership(client, entity)}
    if not member:
        raise TelegramError("Аккаунт пока не принят в группу обсуждений.", 409, POLL_INTERVAL)

    allowed_at, reason = await can_write(client, entity)
    if reason:
        raise TelegramError(reason, 409, max(POLL_INTERVAL, int(allowed_at - time.time())))
    if phase == "first_post":
        from comment_sources import latest_publications, open_post

        messages = await client.get_messages(channel, limit=10)
        publications = await latest_publications(client, channel, messages)
        if not publications:
            return {}
        post = open_post(publications)
        if post is None:
            raise ValueError("У последних публикаций нет открытого обсуждения.")
        newest = publications[0][0]
        text = post.raw_text
        if not text and post.grouped_id:
            text = next((m.raw_text for group in publications for m in group
                         if m.grouped_id == post.grouped_id and m.raw_text), "")
        return {"post_id": post.id, "cursor": newest.id,
                "album": newest.grouped_id or 0, "text": text or ""}
    elif phase == "second_post":
        posts = set()
        async for message in client.iter_messages(channel, min_id=job["first_cursor"], reverse=True):
            if not isinstance(message, types.Message) or not message.post:
                continue
            if message.grouped_id and message.grouped_id == job["first_album"]:
                continue
            posts.add(("album", message.grouped_id) if message.grouped_id else ("post", message.id))
            if len(posts) == 3:
                post = message
                break
        else:
            return {"detail": f"После первого ответа вышло {len(posts)} из 3 постов."}
    else:
        discussion = await client(functions.messages.GetDiscussionMessageRequest(channel, job["target_post"]))
        if not discussion.messages or utils.get_peer_id(discussion.messages[-1].peer_id) != job["discussion_id"]:
            raise ValueError("Telegram не подтвердил нужную ветку комментариев.")
        result = await client(functions.messages.SendMessageRequest(
            peer=entity, message=job["reply"], random_id=job["random_id"], no_webpage=True,
            reply_to=types.InputReplyToMessage(reply_to_msg_id=discussion.messages[-1].id),
            send_as=types.InputPeerSelf(),
        ))
        confirmed = isinstance(result, types.UpdateShortSentMessage) or any(
            isinstance(update, types.UpdateMessageID) and update.random_id == job["random_id"]
            for update in getattr(result, "updates", ())
        )
        return {"confirmed": confirmed}

    album = post.grouped_id or 0
    cursor = post.id
    if album:
        nearby = await client.get_messages(channel, ids=list(range(max(1, post.id - 9), post.id + 10)))
        members = [message for message in nearby if isinstance(message, types.Message) and message.grouped_id == album]
        if members:
            cursor = max(message.id for message in members)
            post = next((message for message in members if message.raw_text), post)
    return {"post_id": post.id, "cursor": cursor, "album": album, "text": post.raw_text or ""}
