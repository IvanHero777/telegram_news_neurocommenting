"""Read and mutate campaign groups on an already connected SOCKS5 client."""
import asyncio
import json
from io import BytesIO
import re
import time

from campaign import after_access_wait, classify
from catalog import telegram_link
from telegram_bot import TelegramError


def rejected(message, name="CampaignInvalid"):
    error = TelegramError(message, 400)
    error.rpc_name = name
    return error


async def target(client, row, *, joining=False, probe=False):
    from telethon import errors, functions, types, utils

    kind, value = row["key"].split(":", 1)
    peer_id = row.get("peer_id")
    if kind == "invite" and not peer_id:
        invite = await client(functions.messages.CheckChatInviteRequest(value))
        if isinstance(invite, types.ChatInviteAlready):
            return invite.chat, True
        if probe:
            return None, False
        if getattr(invite, "subscription_pricing", None):
            raise rejected("Для вступления нужен платёж Telegram Stars.", "StarsPaymentRequiredError")
        if (getattr(invite, "broadcast", False)
                or isinstance(invite, types.ChatInvitePeek) and getattr(invite.chat, "broadcast", False)):
            raise rejected("Ссылка ведёт в канал. Для постинга нужна ссылка на группу.")
        try:
            response = await client(functions.messages.ImportChatInviteRequest(value))
        except errors.UserAlreadyParticipantError:
            return await target(client, row, probe=True)
        group = next((chat for chat in response.chats if isinstance(chat, (types.Chat, types.Channel))), None)
        if isinstance(group, types.Channel):
            await client(functions.channels.GetParticipantRequest(group, types.InputPeerSelf()))
        elif group is not None and (getattr(group, "left", False) or getattr(group, "deactivated", False)):
            return None, False
        return group, False
    lookup = peer_id or "@" + value
    if kind == "public" and peer_id:
        # The session may have pruned the numeric entity cache.
        try:
            entity = await client.get_entity(peer_id)
        except ValueError:
            entity = await client.get_entity("@" + value)
    else:
        try:
            entity = await client.get_entity(lookup)
        except ValueError as error:
            if joining:
                raise rejected("Telegram не нашёл группу. Проверь её адрес.", "UsernameNotOccupiedError") from error
            raise
    if not isinstance(entity, (types.Chat, types.Channel)) or getattr(entity, "broadcast", False):
        raise rejected("Ссылка ведёт в канал или не является группой.")
    expected = peer_id or row.get("catalog_peer")
    if expected and utils.get_peer_id(entity) != expected:
        raise rejected("Группа Telegram не совпадает с каталогом.")
    if isinstance(entity, types.Channel):
        try:
            membership = await client(functions.channels.GetParticipantRequest(entity, types.InputPeerSelf()))
            participant = membership.participant
            if isinstance(participant, types.ChannelParticipantBanned):
                if participant.left or participant.banned_rights.view_messages:
                    if joining:
                        raise rejected("У аккаунта ограничен доступ к группе.", "UserBannedInChannelError")
                    return (None, False) if probe else (entity, False)
                entity.banned_rights = participant.banned_rights
            else:
                # The current participant record supersedes cached personal restrictions.
                entity.banned_rights = None
            return entity, True
        except errors.UserNotParticipantError:
            if joining:
                await client(functions.channels.JoinChannelRequest(entity))
                await client(functions.channels.GetParticipantRequest(entity, types.InputPeerSelf()))
                return entity, False
            return (None, False) if probe else (entity, False)
    return entity, not getattr(entity, "left", False) and not getattr(entity, "deactivated", False)


async def can_write(client, entity, photo=False, *, check_slowmode=True):
    from telethon import functions, types

    now = time.time()
    if getattr(entity, "creator", False) or getattr(entity, "admin_rights", None):
        return 0, ""
    until = 0
    for field, reason in (("default_banned_rights", "В группе запрещены сообщения участников."),
                          ("banned_rights", "У аккаунта нет права писать в группе.")):
        rights = getattr(entity, field, None)
        if rights is None:
            continue
        if rights.send_messages or getattr(rights, "send_plain", False) and not photo or photo and (
                rights.send_media or getattr(rights, "send_photos", False)):
            expires = rights.until_date.timestamp() if rights.until_date else 0
            if not now < expires <= now + 366 * 86400:
                return 0, reason
            until = max(until, expires)
    detail = "Telegram временно ограничил отправку в группе." if until else ""
    if check_slowmode and isinstance(entity, types.Channel):
        full = await client(functions.channels.GetFullChannelRequest(entity))
        slowmode = getattr(full.full_chat, "slowmode_next_send_date", None)
        if slowmode and slowmode.timestamp() > max(now, until):
            return slowmode.timestamp(), "Медленный режим Telegram."
    return until, detail


REQUIRES_SUBSCRIPTION = re.compile(
    r"(?:(?:писать|отправ|разблок|сообщен|post|send|write|unmute).{0,180}"
    r"(?:подпис|подпиш|subscribe|join)|(?:подпис|подпиш|subscribe|join).{0,180}"
    r"(?:писать|отправ|разблок|сообщен|post|send|write|unmute))", re.I | re.S)
TELEGRAM_LINK = re.compile(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/[^\s<>]+", re.I)
CONFIRM = re.compile(r"^(?:[✅✔☑️]\s*)?(?:я )?(?:подписал(?:ся|ась)|проверить подписку|i subscribed|check subscription)[! .]*$", re.I)
WAIT = re.compile(r"(?:через|after)\s+(?:(\d{1,2})\s*)?(час(?:а|ов)?|минут(?:у|ы)?|hours?|minutes?)\b", re.I)
MISSING_POST = "Публикация исчезла. Требование подписки не удалось подтвердить."


def clear_wait(job, detail):
    now = time.time()
    wait = job.get("wait_seconds", 0)
    next_at = after_access_wait(now + wait) if wait else now + 60
    return {"state": "waiting_access", "next_at": next_at, "detail": detail,
            "subscription": {**job, "completed_at": now}}


def mentioned_users(prompt):
    from telethon import types

    result = set()
    for entity in prompt.entities or []:
        if isinstance(entity, types.MessageEntityMentionName):
            result.add(entity.user_id)
        elif isinstance(entity, types.MessageEntityTextUrl):
            match = re.fullmatch(r"tg://user\?id=(\d+)", entity.url)
            if match:
                result.add(int(match[1]))
    return result


async def addressed_to_account(client, prompt, account_id, sent_id):
    from telethon import types

    if (sent_id and prompt.reply_to_msg_id == sent_id) or account_id in mentioned_users(prompt):
        return True
    if isinstance(prompt.reply_to, types.MessageReplyHeader) and prompt.reply_to.reply_to_msg_id:
        original = await prompt.get_reply_message()
        if original:
            action = getattr(original, "action", None)
            if isinstance(action, types.MessageActionChatAddUser):
                return account_id in action.users
            if isinstance(action, (types.MessageActionChatJoinedByLink, types.MessageActionChatJoinedByRequest)):
                return original.sender_id == account_id
    mentions = prompt.get_entities_text(types.MessageEntityMention)
    if mentions:
        me = await client.get_me()
        names = {name.username.casefold() for name in me.usernames or [] if name.active}
        if me.username:
            names.add(me.username.casefold())
        return any(name.lstrip("@").casefold() in names for _, name in mentions)
    return False


def required_channels(prompt):
    from telethon import types

    sources = [
        *TELEGRAM_LINK.findall(prompt.raw_text or ""),
        *(entity.url for entity, _ in prompt.get_entities_text(types.MessageEntityTextUrl)),
        *(button.url for line in prompt.buttons or [] for button in line if button.url),
    ]
    links = set()
    for source in sources:
        source = source.rstrip(".,!?;:)]}")
        if TELEGRAM_LINK.fullmatch(source) and (link := telegram_link(source)):
            links.add(link[0])
    return sorted(links)


async def find_subscription(client, entity, row, history=None, *, after_delivery=False):
    from telethon import errors, types

    if history is None:
        history = await client.get_messages(entity, limit=75)
    sent_id = row.get("sent_id") if after_delivery else None
    since = (row.get("last_sent", 0) if after_delivery else row.get("joined_at", 0)) - 120
    job = row.get("subscription")
    if isinstance(job, str):
        job = json.loads(job)
    for prompt in history:
        if not prompt or not prompt.date or prompt.date.timestamp() < since:
            continue
        if job and prompt.id <= job["message_id"]:
            continue
        text = prompt.raw_text or ""
        if not REQUIRES_SUBSCRIPTION.search(text):
            continue
        links = required_channels(prompt)
        if not 1 <= len(links) <= 3 or not await addressed_to_account(client, prompt, int(row["account_id"]), sent_id):
            continue
        sender = await prompt.get_sender()
        if not isinstance(sender, types.User) or not sender.bot:
            continue
        try:
            permissions = await client.get_permissions(entity, sender)
        except (errors.UserNotParticipantError, errors.ChatAdminRequiredError):
            continue
        if not (permissions.is_admin or permissions.is_creator):
            continue
        wait = WAIT.search(text)
        seconds = (int(wait[1] or 1) * (3600 if wait[2].lower().startswith(("час", "hour")) else 60)
                   if wait else 0)
        return {"state": "subscription", "next_at": time.time(),
                "detail": "Бот-администратор требует подписаться на канал.",
                "subscription": {"message_id": prompt.id, "bot_id": sender.id, "links": links, "index": 0,
                                 "reply_to": prompt.reply_to_msg_id, "wait_seconds": seconds}}
    return None


async def check_delivery(client, entity, row):
    sent_id = row["sent_id"]
    if not sent_id:
        return {"state": "attention", "detail": "Нет идентификатора публикации для проверки доставки."}
    post = await client.get_messages(entity, ids=sent_id)
    if post:
        until, detail = await can_write(client, entity, bool(post.photo), check_slowmode=False)
        if not detail:
            return {"state": "active"}
        if until:
            return {"state": "waiting_access", "next_at": after_access_wait(until), "detail": detail}
        request = await find_subscription(client, entity, row, after_delivery=True)
        if request:
            return request
        return {"state": "forbidden", "next_at": time.time() + 1800, "detail": detail}
    request = await find_subscription(client, entity, row, after_delivery=True)
    return request or {"state": "attention", "detail": MISSING_POST}


async def subscription_channel(client, gate, key, pending):
    from telethon import errors, functions, types

    # Old queued subscriptions stored a bare public username.
    kind, value = key.split(":", 1) if ":" in key else ("public", key)
    if kind == "public":
        channel = await client.get_entity("@" + value)
        if not isinstance(channel, types.Channel) or not channel.broadcast:
            raise rejected("Ссылка бота ведёт не на канал Telegram.")
        if not channel.left:
            return channel
        if pending:
            return None
        if gate:
            gate.require()
        await client(functions.channels.JoinChannelRequest(channel))
        channel = await client.get_entity("@" + value)
        return channel if not channel.left else None
    invite = await client(functions.messages.CheckChatInviteRequest(value))
    if isinstance(invite, types.ChatInviteAlready):
        channel = invite.chat
        if isinstance(channel, types.Channel) and channel.broadcast:
            return channel
        raise rejected("Приглашение бота ведёт не на канал Telegram.")
    candidate = invite.chat if isinstance(invite, types.ChatInvitePeek) else invite
    if not getattr(candidate, "broadcast", False) or getattr(invite, "subscription_pricing", None):
        raise rejected("Приглашение ведёт не на канал или требует платной подписки.")
    if pending:
        return None
    if gate:
        gate.require()
    try:
        await client(functions.messages.ImportChatInviteRequest(value))
    except errors.UserAlreadyParticipantError:
        pass
    return await subscription_channel(client, gate, key, pending=True)


async def subscribe(client, gate, row):
    from telethon import errors, functions, types, utils

    job = row["subscription"]
    index = job["index"]
    pending = job.get("pending_since", 0)
    try:
        channel = await subscription_channel(client, gate, job["links"][index], pending)
    except errors.InviteRequestSentError:
        channel = None
    except (errors.InviteHashInvalidError, errors.InviteHashExpiredError, errors.ChannelPrivateError):
        return {"state": "attention", "detail": "Ссылка на канал недоступна. Проверь приглашение."}
    except TelegramError as error:
        return {"state": "attention", "detail": str(error)}
    if channel is None:
        now = time.time()
        if pending and now - pending >= 86400:
            return {"state": "attention", "detail": "Вступление в канал не подтверждено за сутки."}
        return {"state": "subscription_pending", "next_at": now + 300,
                "subscription": {**job, "pending_since": pending or now},
                "detail": "Ожидаем подтверждения вступления в канал."}
    filters = await client(functions.messages.GetDialogFiltersRequest())
    filters = filters.filters
    folder = next((item for item in filters if isinstance(item, types.DialogFilter)
                   and str(getattr(item.title, "text", item.title)).casefold() == "каналы"), None)
    if folder is None:
        used = {getattr(item, "id", 0) for item in filters}
        folder_id = next((value for value in range(2, 255) if value not in used), None)
        if folder_id is None:
            return {"state": "attention", "detail": "Telegram не разрешил добавить папку «Каналы»."}
        folder = types.DialogFilter(id=folder_id, title=types.TextWithEntities(text="Каналы", entities=[]),
                                   pinned_peers=[], include_peers=[], exclude_peers=[])
    if gate:
        gate.require()
    if channel.left:
        await client(functions.channels.JoinChannelRequest(channel))
    peer = utils.get_input_peer(channel)
    if not any(utils.get_peer_id(item) == utils.get_peer_id(peer) for item in folder.include_peers):
        folder.exclude_peers = [item for item in folder.exclude_peers
                                if utils.get_peer_id(item) != utils.get_peer_id(peer)]
        folder.include_peers.append(peer)
        await client(functions.messages.UpdateDialogFilterRequest(id=folder.id, filter=folder))
    job = {**job, "index": index + 1}
    job.pop("pending_since", None)
    return {"state": "subscription" if job["index"] < len(job["links"]) else "confirm",
            "subscription": job, "next_at": time.time() + 10,
            "detail": "Подписка оформлена, канал добавлен в папку «Каналы»."}


async def confirm_subscription(client, gate, entity, row):
    from telethon import functions

    job = row["subscription"]
    reply = await client.get_messages(entity, ids=job["message_id"])
    if not reply:
        return clear_wait(job, "Подписка оформлена. Проверим права отправки в группе.")
    if reply.sender_id != job["bot_id"] or reply.reply_to_msg_id != job.get("reply_to", row.get("sent_id")):
        return {"state": "attention", "detail": "Запрос подписки изменился. Проверь его в Telegram."}
    buttons = []
    for line in reply.buttons or []:
        for button in line:
            callback = getattr(button.button, "type", button.button)
            if (isinstance(getattr(callback, "data", None), bytes)
                    and not callback.requires_password and CONFIRM.fullmatch(button.text.strip())):
                buttons.append(callback)
    if len(buttons) > 1:
        return {"state": "attention", "detail": "Бот показал несколько кнопок подтверждения. Проверь в Telegram."}
    if not buttons:
        return clear_wait(job, "Подписка оформлена. Проверим, когда группа откроет отправку.")
    if gate:
        gate.require()
    await client(functions.messages.GetBotCallbackAnswerRequest(entity, reply.id, data=buttons[0].data))
    return clear_wait(job, "Подписка подтверждена кнопкой. Ждём разрешения писать.")


def unconfirmed_join(row, now):
    failures = (row.get("join_failures") or 0) + 1
    if failures >= 3:
        return {"state": "join_review", "join_failures": failures, "rest": now + 7200,
                "detail": "Telegram трижды не подтвердил вступление. Открой чат этим аккаунтом и проверь, что требует группа."}
    return {"state": "joining", "next_at": now + 7200, "rest": now + 7200, "join_failures": failures,
            "detail": "Telegram не подтвердил вступление. Аккаунт на отдыхе 2 часа."}


async def perform(client, gate, operation, row, message, own_ids):
    from telethon import errors, types, utils

    try:
        entity, existing = await target(client, row, joining=operation == "join", probe=operation == "probe")
    except errors.InviteRequestSentError:
        now = time.time()
        return {"state": "pending", "next_at": now + 20, "requested_at": row.get("requested_at") or now,
                "detail": "Заявка отправлена. Ждём решения администратора."}
    except errors.UserNotParticipantError:
        if operation == "join":
            return unconfirmed_join(row, time.time())
        raise
    now = time.time()
    if entity is None:
        if operation == "join":
            return unconfirmed_join(row, now)
        if row["state"] == "joining":
            return {"state": "retry", "next_at": now, "detail": row.get("detail", "")}
        requested_at = row.get("requested_at") or row.get("checked_at") or now
        age = now - requested_at
        detail = ("Заявка ждёт более суток. Проверь в Telegram, если администратор уже принял решение."
                  if age >= 86400 else "Заявка отправлена. Ждём решения администратора.")
        return {"state": "pending", "next_at": now + (300 if age >= 120 else 20),
                "requested_at": requested_at, "detail": detail}
    if not isinstance(entity, (types.Chat, types.Channel)) or getattr(entity, "broadcast", False):
        raise rejected("Ссылка ведёт в канал или не является группой.")
    peer = utils.get_peer_id(entity)
    if row.get("catalog_peer") and row["catalog_peer"] != peer:
        raise rejected("Группа Telegram не совпадает с каталогом.")
    if operation in ("join", "probe"):
        return {"state": "joined", "peer": peer, "existing": existing and operation == "join"}
    if not existing:
        return {"state": "removed", "detail": "Аккаунт больше не состоит в группе."}
    if operation == "delivery":
        return await check_delivery(client, entity, row)
    if operation == "subscribe":
        return await subscribe(client, gate, row)
    if operation == "confirm":
        return await confirm_subscription(client, gate, entity, row)
    if operation == "check" and row["state"] == "attention":
        if row["detail"] == MISSING_POST:
            request = await find_subscription(client, entity, row, after_delivery=True)
            if request:
                return request
        return {"state": "attention", "detail": row["detail"]}

    until, detail = await can_write(client, entity, bool(message and message["photo"]))
    if until:
        return {"state": "waiting_access", "next_at": after_access_wait(until), "detail": detail}
    if detail:
        request = await find_subscription(client, entity, row)
        if request:
            return request
        if operation == "access":
            job = row.get("subscription") or {}
            completed = job.get("completed_at", 0)
            if completed and now - completed < 86400:
                return {"state": "waiting_access", "next_at": now + 300,
                        "detail": "Подписка оформлена. Группа пока не открыла отправку."}
        return {"state": "forbidden", "next_at": now + 1800, "detail": detail}
    if operation in ("inspect", "check", "access"):
        level = row.get("level")
        if not level or operation in ("inspect", "check"):
            history = await client.get_messages(entity, limit=35)
            texts = [item.raw_text for item in history if item and item.raw_text and item.sender_id not in own_ids]
            level = classify(texts)
        return {"state": "active", "level": level, "next_at": max(row["next_at"], now),
                "detail": detail}
    if gate:
        gate.require()
    entities = [types.MessageEntityBold(start, end - start) for start, end in message.get("bold", [])]
    if message["photo"]:
        if not message["image"]:
            raise rejected("Картинка отсутствует в хранилище. Сохрани её снова.")
        image = BytesIO(message["image"])
        image.name = "campaign.jpg"
        sent = await asyncio.wait_for(
            client.send_file(entity, image, caption=message["text"], parse_mode=None,
                             formatting_entities=entities), 30)
    else:
        sent = await asyncio.wait_for(
            client.send_message(entity, message["text"], parse_mode=None,
                                formatting_entities=entities, link_preview=False), 25)
    return {"state": "active", "message_id": sent.id}
