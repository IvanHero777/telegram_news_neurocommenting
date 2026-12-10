"""Private conversations with people who have messaged the Telegram bot."""
import re
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_dialogs (
    chat_id INTEGER PRIMARY KEY CHECK (chat_id > 0),
    account_id TEXT NOT NULL DEFAULT 'bot',
    peer_id INTEGER,
    name TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    read_through INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS inbox_messages (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES inbox_dialogs(chat_id),
    telegram_id INTEGER,
    direction TEXT NOT NULL CHECK (direction IN ('in','out')),
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    happened_at REAL NOT NULL,
    state TEXT NOT NULL,
    request_key TEXT UNIQUE,
    error TEXT NOT NULL DEFAULT '',
    UNIQUE (chat_id, telegram_id)
);
CREATE INDEX IF NOT EXISTS inbox_history ON inbox_messages(chat_id, id);
"""
MEDIA_TYPES = {
    "photo": "Фото", "video": "Видео", "animation": "Анимация", "audio": "Аудио",
    "document": "Файл", "voice": "Голосовое сообщение", "video_note": "Видеосообщение",
    "sticker": "Стикер", "contact": "Контакт", "location": "Геопозиция", "poll": "Опрос",
}


class Inbox:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript(SCHEMA)
        with store.connect(immediate=True) as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(inbox_dialogs)")}
            if "account_id" not in columns:
                db.execute("ALTER TABLE inbox_dialogs ADD COLUMN account_id TEXT NOT NULL DEFAULT 'bot'")
            if "peer_id" not in columns:
                db.execute("ALTER TABLE inbox_dialogs ADD COLUMN peer_id INTEGER")
            db.execute("UPDATE inbox_dialogs SET peer_id=chat_id WHERE peer_id IS NULL")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS inbox_source_peer ON inbox_dialogs(account_id,peer_id)")

    def receive(self, message, account_id="bot"):
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        chat_id, message_id = chat.get("id"), message.get("message_id")
        if (chat.get("type") != "private" or sender.get("is_bot") or chat_id == 777000
                or type(chat_id) is not int or chat_id <= 0 or sender.get("id") != chat_id
                or type(message_id) is not int or message_id <= 0):
            return
        body = str(message.get("text") or message.get("caption") or "")[:4096]
        kind = next((label for field, label in MEDIA_TYPES.items() if field in message), "")
        if not body and not kind:
            return
        username = str(sender.get("username") or "")[:64]
        name = " ".join(str(sender[key]).strip() for key in ("first_name", "last_name") if sender.get(key)).strip()
        happened_at = int(message.get("date") or time.time())
        with self.store.connect(immediate=True) as db:
            db.execute(
                "INSERT INTO inbox_dialogs(account_id,peer_id,name,username,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(account_id,peer_id) DO UPDATE SET name=excluded.name,username=excluded.username,"
                "updated_at=MAX(inbox_dialogs.updated_at,excluded.updated_at)",
                (account_id, chat_id, (name or username or "Собеседник")[:160], username, happened_at),
            )
            dialog_id = db.execute("SELECT chat_id FROM inbox_dialogs WHERE account_id=? AND peer_id=?",
                                   (account_id, chat_id)).fetchone()[0]
            db.execute(
                "INSERT INTO inbox_messages(chat_id,telegram_id,direction,kind,body,happened_at,state) "
                "VALUES(?,?,'in',?,?,?,'received') ON CONFLICT(chat_id,telegram_id) DO NOTHING",
                (dialog_id, message_id, kind, body, happened_at),
            )

    @staticmethod
    def people_filter(account_ids):
        peers = tuple(int(account_id) for account_id in account_ids)
        if not peers:
            return "", ()
        placeholders = ",".join("?" for _ in peers)
        return f" AND (d.peer_id IS NULL OR d.peer_id NOT IN ({placeholders}))", peers

    def unread(self, account_ids=()):
        people, peers = self.people_filter(account_ids)
        with self.store.connect() as db:
            return db.execute(
                "SELECT COUNT(*) FROM inbox_messages m JOIN inbox_dialogs d ON d.chat_id=m.chat_id "
                "WHERE m.direction='in' AND m.id>d.read_through" + people, peers
            ).fetchone()[0]

    def dialogs(self, search="", source="all", account_ids=()):
        term = search.strip().casefold().lstrip("@")
        people, peers = self.people_filter(account_ids)
        if source == "accounts":
            condition, filters = " AND d.account_id!='bot'", ()
        elif source != "all":
            condition, filters = " AND d.account_id=?", (source,)
        else:
            condition, filters = "", ()
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT d.chat_id,d.account_id,d.name,d.username,d.updated_at,"
                "(SELECT COUNT(*) FROM inbox_messages m WHERE m.chat_id=d.chat_id AND m.direction='in' AND m.id>d.read_through) unread,"
                "(SELECT COALESCE(NULLIF(m.body,''),m.kind) FROM inbox_messages m WHERE m.chat_id=d.chat_id ORDER BY m.id DESC LIMIT 1) preview "
                "FROM inbox_dialogs d WHERE (instr(casefold(d.name),?)>0 OR instr(casefold(d.username),?)>0)"
                + condition + people +
                "ORDER BY d.updated_at DESC,d.chat_id DESC LIMIT 100",
                (term, term, *filters, *peers),
            )
            return [dict(row) for row in rows]

    def route(self, dialog_id):
        with self.store.connect() as db:
            row = db.execute("SELECT account_id,peer_id FROM inbox_dialogs WHERE chat_id=?", (dialog_id,)).fetchone()
            if row is None:
                raise ValueError("Диалог не найден.")
            return dict(row)

    def history(self, chat_id, before=None):
        with self.store.connect() as db:
            dialog = db.execute(
                "SELECT chat_id,account_id,name,username,read_through FROM inbox_dialogs WHERE chat_id=?", (chat_id,)
            ).fetchone()
            if dialog is None:
                raise ValueError("Диалог не найден.")
            if before is None:
                rows = db.execute(
                    "SELECT * FROM inbox_messages WHERE chat_id=? ORDER BY id DESC LIMIT 51", (chat_id,)
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM inbox_messages WHERE chat_id=? AND id<? ORDER BY id DESC LIMIT 51",
                    (chat_id, before),
                ).fetchall()
            return {"dialog": dict(dialog), "messages": [dict(row) for row in reversed(rows[:50])],
                    "has_more": len(rows) > 50}

    def read(self, chat_id, through):
        if type(through) is not int or through < 0:
            raise ValueError("Некорректная отметка прочтения.")
        with self.store.connect(immediate=True) as db:
            latest = db.execute(
                "SELECT MAX(id) FROM inbox_messages WHERE chat_id=? AND direction='in' AND id<=?",
                (chat_id, through),
            ).fetchone()[0]
            if latest is not None:
                db.execute("UPDATE inbox_dialogs SET read_through=MAX(read_through,?) WHERE chat_id=?",
                           (latest, chat_id))

    def reserve_reply(self, chat_id, body, request_key):
        if not isinstance(body, str) or not 1 <= len(body.strip()) <= 4096:
            raise ValueError("Ответ должен содержать от 1 до 4096 символов.")
        if not isinstance(request_key, str) or not re.fullmatch(r"[0-9a-f-]{36}", request_key):
            raise ValueError("Некорректный идентификатор ответа.")
        body = body.strip()
        with self.store.connect(immediate=True) as db:
            existing = db.execute("SELECT * FROM inbox_messages WHERE request_key=?", (request_key,)).fetchone()
            if existing:
                if existing["chat_id"] != chat_id or existing["body"] != body:
                    raise ValueError("Этот идентификатор уже использован для другого ответа.")
                return dict(existing), False
            if not db.execute("SELECT 1 FROM inbox_dialogs WHERE chat_id=?", (chat_id,)).fetchone():
                raise ValueError("Ответить можно в существующем диалоге.")
            now = time.time()
            message_id = db.execute(
                "INSERT INTO inbox_messages(chat_id,direction,kind,body,happened_at,state,request_key) "
                "VALUES(?,'out','',?,?,'sending',?)", (chat_id, body, now, request_key),
            ).lastrowid
            db.execute("UPDATE inbox_dialogs SET updated_at=MAX(updated_at,?) WHERE chat_id=?", (now, chat_id))
            return dict(db.execute("SELECT * FROM inbox_messages WHERE id=?", (message_id,)).fetchone()), True

    def finish_reply(self, message_id, state, telegram_id=None, error=""):
        with self.store.connect(immediate=True) as db:
            db.execute(
                "UPDATE inbox_messages SET state=?,telegram_id=?,error=? WHERE id=? AND state='sending'",
                (state, telegram_id, error[:260], message_id),
            )
            return dict(db.execute("SELECT * FROM inbox_messages WHERE id=?", (message_id,)).fetchone())

    def recover(self):
        with self.store.connect(immediate=True) as db:
            db.execute(
                "UPDATE inbox_messages SET state='uncertain',error='Приложение остановилось во время отправки.' "
                "WHERE state='sending'"
            )
