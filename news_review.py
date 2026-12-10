"""Publish approved news from the editorial supergroup."""

import json
import re
import sqlite3
import subprocess
from contextlib import closing

from telegram_bot import TelegramError, proxy_curl
from news_copy import clean_telegram_entities


REVIEW_CHAT = -1005865558230
NEWS_CHANNEL = -1003674754293
ACTION = "news:approve"
APPROVE = {"inline_keyboard": [[{"text": "✅ Одобрить", "callback_data": ACTION}]]}
REPUBLISH = {"inline_keyboard": [[{"text": "↻ Опубликовать снова", "callback_data": ACTION}]]}
DATABASE = "/var/lib/outreach-newsdesk/drafts.db"
SOURCE_FOOTER = re.compile(
    r"\n+(?:Источник: [^\n]+|Найдено через (?:GDELT|Currents))"
    r"(?:\n+(?:Источник: [^\n]+|Найдено через (?:GDELT|Currents)))*"
    r"(?=\n+Фото(?: для иллюстрации)?: |\Z)"
)
PHOTO_CREDIT = re.compile(r"(?:\A|\n)Фото(?: для иллюстрации)?: (.+)\Z")


def create_publications(db):
    db.execute("""CREATE TABLE IF NOT EXISTS publications (
        draft_id INTEGER PRIMARY KEY,
        state TEXT NOT NULL DEFAULT 'ready',
        channel_message_id INTEGER
    )""")


def publication_text(text, entities):
    def units(value):
        return len(value.encode("utf-16-le")) // 2

    text = text.removesuffix(". Уменьшено, добавлена рамка.").removesuffix(
        "\nИллюстрация создана с помощью ИИ."
    )
    credit = PHOTO_CREDIT.search(text)
    if credit:
        text = text[:credit.start()].rstrip()
    limit = units(text)
    entities = [entity for entity in entities if entity["offset"] + entity["length"] <= limit]

    footer = SOURCE_FOOTER.search(text)
    if not footer:
        return clean_telegram_entities(text, entities)
    start, end = units(text[:footer.start()]), units(text[:footer.end()])
    shifted = []
    for entity in entities:
        offset = entity["offset"]
        if offset + entity["length"] <= start:
            shifted.append(entity)
        elif offset >= end:
            shifted.append({**entity, "offset": offset - (end - start)})
    return clean_telegram_entities(text[:footer.start()] + text[footer.end():], shifted)


def channel_post_exists(client, message_id):
    # Posts are published with an empty keyboard. Setting the same markup lets Telegram
    # distinguish an existing message from a deleted message without sending a copy.
    if type(message_id) is not int or message_id <= 0:
        raise ValueError("Invalid stored channel message id")
    params = {"chat_id": NEWS_CHANNEL, "message_id": message_id, "reply_markup": {"inline_keyboard": []}}
    options = ['header = "Content-Type: application/json"',
               "data = " + json.dumps(json.dumps(params))]
    result = proxy_curl(client.curl, client.proxy, f"https://api.telegram.org/bot{client.token}/editMessageReplyMarkup",
                        10, options, client.gate)
    if result.returncode:
        raise OSError("Telegram publication check failed")
    response = json.loads(result.stdout)
    if response.get("ok"):
        return True
    description = str(response.get("description", "")).casefold()
    if response.get("error_code") == 400:
        if "message is not modified" in description:
            return True
        if description.removeprefix("bad request: ") in {"message to edit not found", "message_id_invalid"}:
            return False
    raise OSError("Telegram did not confirm the publication status")


def approve_news(client, callback):
    message = callback.get("message") or {}
    draft_id = message.get("message_id")

    def answer(text, alert=False):
        client.call("answerCallbackQuery", {
            "callback_query_id": callback["id"], "text": text, "show_alert": alert,
        })

    if (message.get("chat") or {}).get("id") != REVIEW_CHAT or not isinstance(draft_id, int):
        return answer("Эта кнопка работает в группе черновиков.", True)

    member = client.call("getChatMember", {
        "chat_id": REVIEW_CHAT, "user_id": callback["from"]["id"],
    })
    if member.get("status") not in {"creator", "administrator"}:
        return answer("Одобрять новости могут администраторы группы.", True)

    if not isinstance(message.get("caption"), str) and not isinstance(message.get("text"), str):
        return answer("Черновик недоступен. Открой его в группе и попробуй снова.", True)

    with closing(sqlite3.connect(DATABASE)) as db:
        row = db.execute("SELECT state,channel_message_id FROM publications WHERE draft_id=?", (draft_id,)).fetchone()
        if row is None:
            return answer("Черновик не зарегистрирован. Попробуй ещё раз.", True)
        state, previous_post = row
        if state == "published":
            try:
                exists = channel_post_exists(client, previous_post)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                return answer("Не удалось проверить пост в канале. Попробуй ещё раз.", True)
            if exists:
                return answer("Этот пост уже есть в канале.")
        elif state != "ready":
            return answer("Проверь канал перед повторной публикацией.", True)

        caption = message.get("caption")
        with db:
            claimed = db.execute(
                "UPDATE publications SET state='sending' WHERE draft_id=? AND state=? AND channel_message_id IS ?",
                (draft_id, state, previous_post),
            ).rowcount
        if not claimed:
            return answer("Публикация уже обрабатывается.")

        try:
            copy = {
                "chat_id": NEWS_CHANNEL, "from_chat_id": REVIEW_CHAT, "message_id": draft_id,
                "reply_markup": {"inline_keyboard": []},
            }
            text = message.get("text")
            if isinstance(caption, str):
                original_entities = message.get("caption_entities") or []
                clean, entities = publication_text(caption, original_entities)
                if clean != caption or entities != original_entities:
                    copy.update(caption=clean, caption_entities=entities)
            if isinstance(text, str):
                clean, entities = publication_text(text, message.get("entities") or [])
                result = client.call("sendMessage", {
                    "chat_id": NEWS_CHANNEL, "text": clean, "entities": entities,
                    "link_preview_options": {"is_disabled": True},
                })
            else:
                result = client.call("copyMessage", copy)
        except TelegramError as error:
            if error.code in {400, 403, 429}:
                with db:
                    db.execute("UPDATE publications SET state='ready' WHERE draft_id=?", (draft_id,))
                return answer("Telegram отклонил публикацию. Проверь права бота в канале и повтори.", True)
            return answer("Публикация не подтверждена. Проверь канал.", True)
        except (OSError, ValueError):
            return answer("Публикация не подтверждена. Проверь канал.", True)

        post_id = result["message_id"]
        with db:
            db.execute("UPDATE publications SET state='published', channel_message_id=? WHERE draft_id=?",
                       (post_id, draft_id))
    try:
        answer("Пост опубликован снова." if previous_post else "Новость опубликована.")
    finally:
        client.call("editMessageReplyMarkup", {
            "chat_id": REVIEW_CHAT, "message_id": draft_id,
            "reply_markup": REPUBLISH,
        })
