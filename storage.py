"""Persistent chat assignments, campaign drafts, and publication queue."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import time

MOSCOW = timezone(timedelta(hours=3))
REVIEWS = ("review", "waiting", "approved", "excluded")
DEFAULTS = {
    "daily_limit": 3, "gap_minutes": 5, "repeat_days": 7, "batch_size": 10,
    "paused": False, "pause_until": 0, "draft": "",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS operators (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
    members INTEGER, daily INTEGER, spam TEXT, writable INTEGER, requires_join INTEGER,
    description TEXT, source TEXT, sheet TEXT, row_number INTEGER,
    review TEXT NOT NULL DEFAULT 'review', permission_note TEXT NOT NULL DEFAULT '',
    operator_id INTEGER REFERENCES operators(id), assigned_at REAL,
    telegram_id INTEGER, access TEXT NOT NULL DEFAULT 'unchecked', access_checked REAL
);
CREATE TABLE IF NOT EXISTS campaign_memberships (
    chat_id INTEGER NOT NULL REFERENCES chats(id), account_id TEXT NOT NULL, state TEXT NOT NULL,
    level TEXT, peer_id INTEGER, next_at REAL NOT NULL DEFAULT 0,
    joined_at REAL NOT NULL DEFAULT 0, first_send_at REAL NOT NULL DEFAULT 0,
    last_sent REAL NOT NULL DEFAULT 0, checked_at REAL NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '', PRIMARY KEY(chat_id,account_id)
);
CREATE INDEX IF NOT EXISTS campaign_membership_queue ON campaign_memberships(account_id,state,next_at);
CREATE INDEX IF NOT EXISTS chats_review ON chats(review, operator_id);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL REFERENCES chats(id),
    body TEXT NOT NULL, campaign_hash TEXT NOT NULL, mode TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued', run_at REAL NOT NULL, created REAL NOT NULL,
    started REAL, finished REAL, remote_id INTEGER, error TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS active_publications ON jobs(chat_id, campaign_hash, mode)
    WHERE state IN ('queued','running','sent','simulated','attention');
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(state, mode, run_at);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, happened REAL NOT NULL, type TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lzt_orders (
    item_id INTEGER PRIMARY KEY, state TEXT NOT NULL, updated REAL NOT NULL,
    account_id TEXT, detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path):
        self.path = path
        with self.connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(SCHEMA)
            columns = {row["name"] for row in con.execute("PRAGMA table_info(jobs)")}
            if "sender_account_id" not in columns:
                con.execute("ALTER TABLE jobs ADD COLUMN sender_account_id TEXT")
            if "bold_ranges" not in columns:
                con.execute("ALTER TABLE jobs ADD COLUMN bold_ranges TEXT NOT NULL DEFAULT '[]'")

    @contextmanager
    def connect(self, immediate=False):
        con = sqlite3.connect(self.path, timeout=15)
        con.row_factory = sqlite3.Row
        con.create_function("casefold", 1, lambda value: str(value or "").casefold(), deterministic=True)
        con.execute("PRAGMA foreign_keys=ON")
        try:
            if immediate:
                con.execute("BEGIN IMMEDIATE")
            yield con
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()

    @staticmethod
    def _event(con, kind, detail):
        con.execute("INSERT INTO events(happened,type,detail) VALUES(?,?,?)", (time.time(), kind, detail[:500]))

    @staticmethod
    def _settings(con):
        values = dict(DEFAULTS)
        for row in con.execute("SELECT key,value FROM settings"):
            values[row["key"]] = json.loads(row["value"])
        return values

    @staticmethod
    def _put(con, key, value):
        con.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value, ensure_ascii=False)))

    def event(self, kind, detail):
        with self.connect() as con:
            self._event(con, kind, detail)

    def get_settings(self):
        with self.connect() as con:
            return self._settings(con)

    def set_settings(self, updates):
        limits = {"daily_limit": (1, 100), "gap_minutes": (1, 1440), "repeat_days": (1, 365), "batch_size": (1, 100)}
        valid = {}
        for key, (low, high) in limits.items():
            if key in updates:
                value = updates[key]
                if type(value) is not int or not low <= value <= high:
                    raise ValueError(f"Значение {key} должно быть от {low} до {high}.")
                valid[key] = value
        if "draft" in updates:
            if not isinstance(updates["draft"], str) or len(updates["draft"]) > 4096:
                raise ValueError("Текст должен быть не длиннее 4096 символов.")
            valid["draft"] = updates["draft"].strip()
            valid["campaign_bold"] = []
        if "paused" in updates:
            if type(updates["paused"]) is not bool:
                raise ValueError("Некорректное значение паузы.")
            valid["paused"] = updates["paused"]
        with self.connect(immediate=True) as con:
            for key, value in valid.items():
                self._put(con, key, value)
            if valid:
                self._event(con, "settings", "Сохранены настройки или текст кампании.")
            return self._settings(con)

    def import_catalog(self, records, stats):
        fields = ("key", "url", "title", "members", "daily", "spam", "writable", "requires_join",
                  "description", "source", "sheet", "row_number")
        sql = (
            "INSERT INTO chats(" + ",".join(fields) + ") VALUES(" + ",".join("?" for _ in fields) + ") "
            "ON CONFLICT(key) DO UPDATE SET " + ",".join(f"{name}=excluded.{name}" for name in fields[1:])
        )
        with self.connect(immediate=True) as con:
            before = con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            con.executemany(sql, (tuple(record[name] for name in fields) for record in records))
            total = con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            result = {**stats, "added": total - before, "updated": len(records) - (total - before), "total": total}
            self._put(con, "last_import", result)
            self._event(con, "import", f"Импортировано {len(records)} ссылок. Новых {result['added']}, обновлено {result['updated']}.")
        return result

    def dashboard(self):
        with self.connect() as con:
            counts = dict(con.execute("SELECT review,COUNT(*) FROM chats GROUP BY review"))
            jobs = dict(con.execute("SELECT state,COUNT(*) FROM jobs GROUP BY state"))
            operators = [dict(row) for row in con.execute(
                "SELECT o.id,o.name,COUNT(c.id) assigned FROM operators o LEFT JOIN chats c ON c.operator_id=o.id "
                "GROUP BY o.id ORDER BY o.id"
            )]
            return {"chats": counts, "jobs": jobs, "operators": operators, "settings": self._settings(con)}

    def lzt_orders(self):
        with self.connect() as con:
            return [dict(row) for row in con.execute(
                "SELECT item_id,state,account_id,detail FROM lzt_orders ORDER BY updated DESC"
            )]

    def begin_lzt_order(self, item_id):
        with self.connect(immediate=True) as con:
            return con.execute(
                "INSERT INTO lzt_orders(item_id,state,updated) VALUES (?,'buying',?) "
                "ON CONFLICT(item_id) DO UPDATE SET state='buying',updated=excluded.updated,detail='' "
                "WHERE lzt_orders.state='failed'", (item_id, time.time())
            ).rowcount == 1

    def begin_lzt_import(self, item_id):
        with self.connect(immediate=True) as con:
            return con.execute(
                "UPDATE lzt_orders SET state='importing',updated=?,detail='' "
                "WHERE item_id=? AND state='purchased'", (time.time(), item_id)
            ).rowcount == 1

    def update_lzt_order(self, item_id, state, detail="", account_id=None):
        with self.connect() as con:
            con.execute("UPDATE lzt_orders SET state=?,updated=?,detail=?,account_id=? WHERE item_id=?",
                        (state, time.time(), detail, account_id, item_id))

    def recover_lzt_orders(self):
        with self.connect() as con:
            con.execute("UPDATE lzt_orders SET state='uncertain',detail=? WHERE state='buying'",
                        ("Панель перезапустилась во время покупки. Проверь заказ на LZT Market.",))
            con.execute("UPDATE lzt_orders SET state='purchased' WHERE state='importing'")

    def list_chats(self, search="", review="", offset=0, writable=False, operator=None):
        filters = ["(c.row_number IS NOT NULL OR NOT EXISTS(SELECT 1 FROM campaign_memberships m "
                   "WHERE m.chat_id=c.id AND m.joined_at>0))"]
        args = []
        if search:
            term = "%" + search.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            filters.append("(casefold(c.title) LIKE ? ESCAPE '\\' OR casefold(c.url) LIKE ? ESCAPE '\\')")
            args.extend([term, term])
        if review in REVIEWS:
            filters.append("c.review=?")
            args.append(review)
        if writable:
            filters.append("c.writable=1")
        if operator is not None:
            filters.append("c.operator_id=?")
            args.append(operator)
        clause = " WHERE " + " AND ".join(filters) if filters else ""
        with self.connect() as con:
            total = con.execute("SELECT COUNT(*) FROM chats c" + clause, args).fetchone()[0]
            rows = con.execute("SELECT c.*,o.name operator FROM chats c LEFT JOIN operators o ON o.id=c.operator_id"
                               + clause + " ORDER BY c.members DESC,c.id LIMIT 40 OFFSET ?",
                               [*args, offset])
            return {"total": total, "items": [dict(row) for row in rows]}

    def chat(self, chat_id):
        with self.connect() as con:
            row = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if row is None:
                raise ValueError("Чат не найден.")
            return dict(row)

    def add_operator(self, name):
        name = str(name or "").strip()
        if not 2 <= len(name) <= 60:
            raise ValueError("Имя ответственного должно содержать 2–60 символов.")
        with self.connect() as con:
            try:
                op_id = con.execute("INSERT INTO operators(name,created) VALUES(?,?)", (name, time.time())).lastrowid
            except sqlite3.IntegrityError as error:
                raise ValueError("Ответственный с таким именем уже есть.") from error
            self._event(con, "assignment", f"Добавлен ответственный {name}.")
            return op_id

    def assign(self, operator_id, size=None):
        with self.connect(immediate=True) as con:
            operator = con.execute("SELECT name FROM operators WHERE id=?", (operator_id,)).fetchone()
            if operator is None:
                raise ValueError("Ответственный не найден.")
            if size is None:
                size = self._settings(con)["batch_size"]
            if type(size) is not int or not 1 <= size <= 100:
                raise ValueError("Размер партии должен быть от 1 до 100.")
            rows = con.execute("SELECT id FROM chats WHERE operator_id IS NULL AND review='review' "
                               "AND writable IS NOT 0 AND NOT EXISTS(SELECT 1 FROM campaign_memberships m "
                               "WHERE m.chat_id=chats.id AND m.joined_at>0) ORDER BY COALESCE(daily,0) DESC,members DESC,id LIMIT ?", (size,))
            ids = [row["id"] for row in rows]
            con.executemany("UPDATE chats SET operator_id=?,assigned_at=? WHERE id=?",
                            ((operator_id, time.time(), cid) for cid in ids))
            self._event(con, "assignment", f"{operator['name']} получил {len(ids)} чатов на проверку.")
            return ids

    def review_chat(self, chat_id, status, note, operator_id):
        if status not in REVIEWS:
            raise ValueError("Некорректный статус чата.")
        note = str(note or "").strip()[:600]
        if status == "approved" and len(note) < 5:
            raise ValueError("Укажи, где согласована публикация, например ссылку на правила или договорённость с администратором.")
        with self.connect(immediate=True) as con:
            if operator_id is not None and not con.execute("SELECT 1 FROM operators WHERE id=?", (operator_id,)).fetchone():
                raise ValueError("Ответственный не найден.")
            result = con.execute("UPDATE chats SET review=?,permission_note=?,operator_id=?,assigned_at=? WHERE id=?",
                                 (status, note, operator_id, time.time() if operator_id else None, chat_id))
            if not result.rowcount:
                raise ValueError("Чат не найден.")
            if status == "excluded":
                con.execute("UPDATE jobs SET state='cancelled',finished=?,error='Согласование изменено' "
                            "WHERE chat_id=? AND state='queued'", (time.time(), chat_id))
            self._event(con, "review", f"Сохранено согласование для чата #{chat_id}.")

    def set_access(self, chat_id, telegram_id, access):
        with self.connect(immediate=True) as con:
            old = con.execute("SELECT telegram_id FROM chats WHERE id=?", (chat_id,)).fetchone()
            if old is None:
                raise ValueError("Чат не найден.")
            if old["telegram_id"] is not None and old["telegram_id"] != telegram_id:
                raise ValueError("У чата уже сохранён другой Telegram ID.")
            duplicate = con.execute("SELECT id FROM chats WHERE telegram_id=? AND id<>?", (telegram_id, chat_id)).fetchone()
            if duplicate is not None:
                raise ValueError("Этот Telegram чат уже привязан к другой записи каталога.")
            con.execute("UPDATE chats SET telegram_id=?,access=?,access_checked=? WHERE id=?",
                        (telegram_id, access, time.time(), chat_id))
            self._event(con, "access", f"Проверен доступ бота к чату #{chat_id}: {access}.")

    def queue(self, chat_id, mode, run_at, live_enabled, sender_account_id=None):
        if mode not in ("test", "live") or (mode == "live" and not live_enabled):
            raise ValueError("Публикации в Telegram требуют запуска в режиме размещений.")
        with self.connect(immediate=True) as con:
            settings = self._settings(con)
            body = settings["draft"].strip()
            if not body:
                raise ValueError("Сначала сохрани текст в разделе «Кампания».")
            chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            if not chat or chat["review"] == "excluded":
                raise ValueError("Выбери чат, который не исключён из размещений.")
            digest = hashlib.sha256(body.encode()).hexdigest()
            try:
                job = con.execute(
                    "INSERT INTO jobs(chat_id,body,campaign_hash,mode,run_at,created,sender_account_id,bold_ranges) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (chat_id, body, digest, mode, max(time.time(), run_at), time.time(), sender_account_id,
                     json.dumps(settings.get("campaign_bold", []))),
                ).lastrowid
            except sqlite3.IntegrityError as error:
                raise ValueError("Такой текст уже есть в очереди или опубликован в этом чате.") from error
            self._event(con, "queue", f"Задача #{job} добавлена в очередь.")
            return job

    def list_jobs(self):
        with self.connect() as con:
            return [dict(row) for row in con.execute(
                "SELECT j.*,c.title,c.url,c.review,c.access FROM jobs j JOIN chats c ON c.id=j.chat_id ORDER BY j.id DESC LIMIT 100"
            )]

    def events(self):
        with self.connect() as con:
            return [dict(row) for row in con.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100")]

    def cancel(self, job_id):
        with self.connect() as con:
            result = con.execute("UPDATE jobs SET state='cancelled',finished=? WHERE id=? AND state='queued'", (time.time(), job_id))
            if not result.rowcount:
                raise ValueError("Отменить можно задачу, которая ещё ждёт запуска.")
            self._event(con, "queue", f"Задача #{job_id} отменена.")

    def recover(self):
        with self.connect(immediate=True) as con:
            con.execute("UPDATE jobs SET state='attention',finished=?,error='Работа прервана. Сверь публикацию в чате.' "
                        "WHERE state='running'", (time.time(),))

    def claim(self, live_enabled):
        now = time.time()
        day_start = datetime.now(MOSCOW).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self.connect(immediate=True) as con:
            settings = self._settings(con)
            if settings["paused"]:
                return None
            test = con.execute("SELECT id FROM jobs WHERE state='queued' AND mode='test' AND run_at<=? ORDER BY run_at,id LIMIT 1", (now,)).fetchone()
            if test:
                job_id = test["id"]
            else:
                if not live_enabled or settings["pause_until"] > now:
                    return None
                if con.execute("SELECT 1 FROM jobs WHERE state='running' AND mode='live' LIMIT 1").fetchone():
                    return None
                daily = con.execute("SELECT COUNT(*) FROM jobs WHERE mode='live' AND state IN ('sent','attention') AND started>=?", (day_start,)).fetchone()[0]
                last = con.execute("SELECT MAX(started) FROM jobs WHERE mode='live'").fetchone()[0] or 0
                if daily >= settings["daily_limit"] or now - last < settings["gap_minutes"] * 60:
                    return None
                job = con.execute(
                    "SELECT j.id FROM jobs j JOIN chats c ON c.id=j.chat_id "
                    "WHERE j.state='queued' AND j.mode='live' AND j.run_at<=? AND c.review='approved' "
                    "AND c.access='ready' AND c.telegram_id IS NOT NULL "
                    "AND NOT EXISTS(SELECT 1 FROM jobs old WHERE old.chat_id=j.chat_id "
                    "AND old.state IN ('sent','attention') AND old.mode='live' AND old.started>?) ORDER BY j.run_at,j.id LIMIT 1",
                    (now, now - settings["repeat_days"] * 86400),
                ).fetchone()
                if not job:
                    return None
                job_id = job["id"]
            con.execute("UPDATE jobs SET state='running',started=? WHERE id=?", (now, job_id))
            return dict(con.execute("SELECT j.*,c.telegram_id,c.review,c.access FROM jobs j JOIN chats c ON c.id=j.chat_id "
                                    "WHERE j.id=?", (job_id,)).fetchone())

    def finish(self, job_id, state, error="", remote_id=None, retry_after=0):
        with self.connect(immediate=True) as con:
            if retry_after:
                until = time.time() + retry_after
                self._put(con, "pause_until", max(until, self._settings(con)["pause_until"]))
                con.execute("UPDATE jobs SET state='queued',run_at=?,error=? WHERE id=? AND state='running'",
                            (until, error[:500], job_id))
            else:
                con.execute("UPDATE jobs SET state=?,finished=?,error=?,remote_id=? WHERE id=? AND state='running'",
                            (state, time.time(), error[:500], remote_id, job_id))
            self._event(con, "queue", f"Задача #{job_id} → {state}." + (f" {error}" if error else ""))

    def reconcile(self, job_id, remote_id):
        if remote_id is not None and (type(remote_id) is not int or remote_id < 1):
            raise ValueError("ID опубликованного сообщения должен быть положительным числом.")
        state = "sent" if remote_id else "cancelled"
        with self.connect(immediate=True) as con:
            result = con.execute("UPDATE jobs SET state=?,finished=?,remote_id=?,error='' WHERE id=? AND state='attention'",
                                 (state, time.time(), remote_id, job_id))
            if not result.rowcount:
                raise ValueError("Эта задача не ждёт ручной сверки.")
            self._event(con, "queue", f"Результат задачи #{job_id} подтверждён вручную.")
