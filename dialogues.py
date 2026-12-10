"""Daily private dialogue between opted-in accounts purchased in this panel."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import re
import secrets
import time

from groq_ai import complete_text
from storage import MOSCOW
from telegram_bot import TelegramError


DURATION = 1800
MIN_INTERVAL = 40
MAX_INTERVAL = 120
DAY_INTERVAL = (7 * 60, 14 * 60)
RANDOM = secrets.SystemRandom()
TOPICS = ("книги", "готовка", "настольные игры", "музыка", "путешествия", "фотография", "кино")


class Dialogues:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        self.active = {}
        self.last_tick = None
        with self.store.connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS dialogue_accounts(
                    account_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL, qualified REAL
                );
                CREATE TABLE IF NOT EXISTS dialogue_days(
                    day TEXT PRIMARY KEY, started REAL NOT NULL, next_turn REAL NOT NULL,
                    turn INTEGER NOT NULL DEFAULT 0, participants TEXT NOT NULL, detail TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS dialogue_sender_schedule(
                    day TEXT NOT NULL, sender TEXT NOT NULL, due REAL NOT NULL,
                    remaining TEXT NOT NULL, PRIMARY KEY(day,sender)
                );
                CREATE TABLE IF NOT EXISTS dialogue_daily_progress(
                    day TEXT NOT NULL, account_id TEXT NOT NULL, seconds REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY(day,account_id)
                );
                CREATE TABLE IF NOT EXISTS dialogue_intro(
                    account_id TEXT PRIMARY KEY, seconds REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS dialogue_turns(
                    day TEXT NOT NULL, turn INTEGER NOT NULL, sender TEXT NOT NULL,
                    recipient TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY(day, turn)
                );
            """)
            columns = {row["name"] for row in con.execute("PRAGMA table_info(dialogue_turns)")}
            if "sent_at" not in columns:
                con.execute("ALTER TABLE dialogue_turns ADD COLUMN sent_at REAL")
            con.execute("CREATE INDEX IF NOT EXISTS dialogue_turns_pair ON dialogue_turns(sender,recipient)")
            columns = {row["name"] for row in con.execute("PRAGMA table_info(dialogue_sender_schedule)")}
            if "fast" not in columns:
                con.execute("ALTER TABLE dialogue_sender_schedule ADD COLUMN fast INTEGER")
            con.execute("""
                INSERT OR IGNORE INTO dialogue_intro(account_id,seconds)
                SELECT account_id,MAX(seconds) FROM dialogue_daily_progress GROUP BY account_id
            """)

    @staticmethod
    def progress(con):
        return {row["account_id"]: row["seconds"] for row in con.execute("SELECT * FROM dialogue_intro")}

    @staticmethod
    def daytime(now):
        return 8 <= datetime.fromtimestamp(now, MOSCOW).hour < 22

    def tick_progress(self, con, day, ready, now):
        previous = self.last_tick
        self.last_tick = (day, set(ready), now)
        if previous is None or previous[0] != day:
            return
        shared = previous[1].intersection(ready)
        elapsed = now - previous[2]
        if len(shared) < 2 or not 0 < elapsed <= 5:
            return
        con.executemany("UPDATE dialogue_intro SET seconds=MIN(?,seconds+?) "
                        "WHERE account_id=? AND seconds<?",
                        [(DURATION, elapsed, account, DURATION) for account in shared])

    def account_names(self):
        return {account["id"]: account["name"] for account in self.app.accounts.summary()}

    def inbox_threads(self, query):
        names = self.account_names()
        with self.store.connect() as con:
            rows = con.execute("""
                SELECT t.sender,t.recipient,t.body,t.sent_at,t.day FROM dialogue_turns t
                JOIN (
                    SELECT MAX(rowid) AS latest FROM dialogue_turns
                    GROUP BY MIN(sender,recipient),MAX(sender,recipient)
                ) pairs ON pairs.latest=t.rowid
                ORDER BY t.rowid DESC
            """).fetchall()
        result = []
        term = query.strip().casefold()
        for row in rows:
            first, second = sorted((row["sender"], row["recipient"]))
            title = " ↔ ".join(names.get(key, f"Аккаунт {key}") for key in (first, second))
            if term and term not in title.casefold():
                continue
            result.append({"chat_id": f"{first}-{second}", "name": title, "preview": row["body"], "unread": 0})
        return result[:100]

    def inbox_history(self, first, second, before):
        names = self.account_names()
        with self.store.connect() as con:
            rows = con.execute("""
                SELECT rowid AS id,sender,recipient,body,sent_at,day FROM dialogue_turns
                WHERE ((sender=? AND recipient=?) OR (sender=? AND recipient=?))
                    AND (? IS NULL OR rowid<?)
                ORDER BY rowid DESC LIMIT 51
            """, (first, second, second, first, before, before)).fetchall()
        if first >= second or (not rows and before is None):
            raise ValueError("Переписка не найдена.")
        messages = [
            {"id": row["id"], "direction": "out" if row["sender"] == first else "in",
             "body": row["body"], "kind": names.get(row["sender"], f"Аккаунт {row['sender']}"),
             "happened_at": row["sent_at"], "day": row["day"], "state": "sent"}
            for row in reversed(rows[:50])
        ]
        name = " ↔ ".join(names.get(key, f"Аккаунт {key}") for key in (first, second))
        return {"dialog": {"name": name, "username": ""}, "messages": messages, "has_more": len(rows) > 50}

    def set_enabled(self, account_id, enabled):
        if type(enabled) is not bool:
            raise ValueError("Укажи, включить ли аккаунт в переписку.")
        self.app.account_stats.require_purchased(account_id)
        with self.store.connect(immediate=True) as con:
            con.execute("INSERT INTO dialogue_accounts(account_id,enabled) VALUES(?,?) "
                        "ON CONFLICT(account_id) DO UPDATE SET enabled=excluded.enabled", (account_id, enabled))

    def overview(self, result):
        with self.store.connect() as con:
            records = {row["account_id"]: row for row in con.execute("SELECT * FROM dialogue_accounts")}
            today = self.day()
            day = con.execute("SELECT * FROM dialogue_days WHERE day=?", (today,)).fetchone()
            progress = self.progress(con)
        enabled = sum(bool(records.get(row["account_id"]) and records[row["account_id"]]["enabled"])
                      for row in result["accounts"])
        for row in result["accounts"]:
            record = records.get(row["account_id"])
            row["dialogue_enabled"] = bool(record and record["enabled"])
            row["dialogue_qualified"] = bool(record and record["qualified"])
            row["dialogue_seconds"] = int(progress.get(row["account_id"], 0))
        online = sum(row["dialogue_enabled"] and row["connection"] == "ready"
                     and row["status"] not in ("blocked", "flood") for row in result["accounts"])
        result["dialogue"] = {
            "enabled": enabled,
            "status": ("proxy" if not self.app.proxy_gate.ready.is_set() else
                       "night" if not self.daytime(time.time()) else
                       "waiting" if enabled < 2 else
                       "offline" if online < 2 else "running" if day else "scheduled"),
            "detail": day["detail"] if day else "",
        }
        return result

    def require_qualified(self, account_id):
        self.app.account_stats.require_purchased(account_id)
        with self.store.connect() as con:
            ready = con.execute("SELECT qualified FROM dialogue_accounts WHERE account_id=?", (account_id,)).fetchone()
        if not ready or not ready["qualified"]:
            name = next((row["name"] for row in self.app.accounts.summary() if row["id"] == account_id), account_id)
            raise ValueError(f"Рассылка с аккаунта «{name}» пока недоступна. Сначала он должен поучаствовать в переписке.")

    @staticmethod
    def day():
        return datetime.now(MOSCOW).date().isoformat()

    def enabled_ids(self):
        with self.store.connect() as con:
            return {row[0] for row in con.execute("""
                SELECT a.account_id FROM dialogue_accounts a
                WHERE a.enabled=1 AND EXISTS (
                    SELECT 1 FROM lzt_orders WHERE account_id=a.account_id AND state='connected'
                )
            """)}

    def plan(self):
        now, day = time.time(), self.day()
        if not self.app.proxy_gate.ready.is_set() or not self.daytime(now):
            self.last_tick = None
            return []
        eligible = self.enabled_ids()
        if len(eligible) < 2:
            self.last_tick = None
            return []
        stats = self.app.account_stats.overview(self.app.accounts.summary())
        ready = sorted(eligible & {row["account_id"] for row in stats["accounts"]
                                   if row["connection"] == "ready" and row["status"] not in ("blocked", "flood")})
        if len(ready) < 2:
            self.last_tick = None
            return []
        with self.store.connect(immediate=True) as con:
            self.tick_progress(con, day, ready, now)
            progress = self.progress(con)
            pending = {account for account in ready if progress.get(account, 0) < DURATION}
            con.execute("INSERT OR IGNORE INTO dialogue_days(day,started,next_turn,participants) VALUES(?,?,?,?)",
                        (day, now, now, json.dumps(ready)))
            window = con.execute("SELECT turn FROM dialogue_days WHERE day=?", (day,)).fetchone()
            con.execute("DELETE FROM dialogue_sender_schedule WHERE day<>?", (day,))
            for sender in ready:
                fast = bool(pending)
                con.execute(
                    """INSERT INTO dialogue_sender_schedule(day,sender,due,remaining,fast) VALUES(?,?,?,?,?)
                    ON CONFLICT(day,sender) DO UPDATE SET due=excluded.due,fast=excluded.fast
                    WHERE dialogue_sender_schedule.fast IS NOT excluded.fast""",
                    (day, sender, now if sender in pending else now + self.delay(fast), "[]", fast),
                )
            available = 16 - len(self.active)
            if available <= 0:
                return []
            due = con.execute("SELECT sender,remaining FROM dialogue_sender_schedule "
                              "WHERE day=? AND due<=? ORDER BY due", (day, now)).fetchall()
            plans = []
            turn = window["turn"]
            for row in due:
                sender = row["sender"]
                if sender in self.active or sender not in ready:
                    continue
                peers = pending if pending and sender not in pending else set(ready) - {sender}
                remaining = json.loads(row["remaining"])
                candidates = sorted(peers.intersection(remaining))
                if not candidates:
                    remaining = sorted(peers)
                    candidates = remaining.copy()
                recipient = RANDOM.choice(candidates)
                remaining.remove(recipient)
                con.execute("UPDATE dialogue_sender_schedule SET due=?,remaining=? WHERE day=? AND sender=?",
                            (now + MAX_INTERVAL, json.dumps(remaining), day, sender))
                plans.append((day, turn, sender, recipient))
                turn += 1
                if len(plans) == available:
                    break
            if plans:
                con.execute("UPDATE dialogue_days SET turn=?,detail='' WHERE day=?", (turn, day))
        return plans

    @staticmethod
    def delay(fast):
        return RANDOM.uniform(*((MIN_INTERVAL, MAX_INTERVAL) if fast else DAY_INTERVAL))

    def send_turn(self, day, turn, sender, recipient):
        retry_after = 0
        try:
            with self.store.connect() as con:
                history = list(reversed(con.execute(
                    """SELECT sender,body FROM dialogue_turns WHERE day=? AND
                    ((sender=? AND recipient=?) OR (sender=? AND recipient=?))
                    ORDER BY turn DESC LIMIT 8""",
                    (day, sender, recipient, recipient, sender),
                ).fetchall()))
            sticker = bool(history) and history[-1]["body"] != "[Стикер]" and RANDOM.randrange(8) == 0
            length = RANDOM.choice(((1, 1), (2, 2), (3, 7), (8, 15), (12, 25), (30, 50)))
            topic = TOPICS[datetime.fromisoformat(day).toordinal() % len(TOPICS)]
            messages = [{"role": "system", "content":
                         "Составь одну разговорную реплику для закрытой беседы между аккаунтами одного владельца. "
                         "Реагируй на последнюю реплику. Избегай пафоса, шаблонных похвал и повторения начала предыдущих сообщений. "
                         "Не вставляй ссылки, рекламу или персональные данные. Пиши по-русски. "
                         "Верни только реплику без подписи, имени отправителя и префикса «ИИ»."},
                        {"role": "user", "content": f"Тема: {topic}.\n" + "\n".join(
                            f"Участник {1 if r['sender'] == sender else 2}: {r['body']}" for r in history)
                            + f"\nСледующая реплика участника 1. Длина: от {length[0]} до {length[1]} слов."}]
            body = "[Стикер]"
            if not sticker:
                body = complete_text(self.app.data, self.app.proxy_gate, messages, 600)
                body = re.sub(r"^(?:🤖\s*)?(?:(?:ИИ|AI|ассистент)\s*[:：·—–-]\s*)+", "", body,
                              flags=re.IGNORECASE).strip()
                words = body.split()
                if not words:
                    raise ValueError("Groq вернул пустую реплику.")
                if len(words) > length[1]:
                    body = " ".join(words[:length[1]])
            if (not {sender, recipient} <= self.enabled_ids() or self.app.stop.is_set()
                    or self.day() != day or not self.daytime(time.time())):
                return
            self.app.proxy_gate.require()
            self.app.accounts.dialogue(sender, recipient, None if sticker else body)
            with self.store.connect(immediate=True) as con:
                con.execute("INSERT INTO dialogue_turns(day,turn,sender,recipient,body,sent_at) VALUES(?,?,?,?,?,?)",
                            (day, turn, sender, recipient, body, time.time()))
                for account in (sender, recipient):
                    con.execute("INSERT OR IGNORE INTO dialogue_intro(account_id) VALUES(?)", (account,))
                    con.execute("""
                        UPDATE dialogue_accounts SET qualified=? WHERE account_id=? AND qualified IS NULL
                        AND EXISTS(SELECT 1 FROM dialogue_turns WHERE day=? AND sender=?)
                        AND EXISTS(SELECT 1 FROM dialogue_turns WHERE day=? AND recipient=?)
                    """, (time.time(), account, day, account, day, account))
        except (TelegramError, ValueError) as error:
            retry_after = getattr(error, "retry_after", 0) or 0
            if self.app.proxy_gate.ready.is_set():
                with self.store.connect() as con:
                    con.execute("UPDATE dialogue_days SET detail=? WHERE day=?", (str(error)[:240], day))
        finally:
            with self.store.connect() as con:
                schedule = con.execute("SELECT fast FROM dialogue_sender_schedule WHERE day=? AND sender=?",
                                       (day, sender)).fetchone()
                if schedule:
                    con.execute("UPDATE dialogue_sender_schedule SET due=? WHERE day=? AND sender=?",
                                (time.time() + max(retry_after, self.delay(schedule["fast"])), day, sender))

    def run(self):
        with ThreadPoolExecutor(max_workers=16, thread_name_prefix="dialogue") as workers:
            while not self.app.stop.wait(0.5):
                try:
                    for sender, future in list(self.active.items()):
                        if future.done():
                            del self.active[sender]
                            if future.exception():
                                self.store.event("error", f"Ошибка ежедневной переписки: {type(future.exception()).__name__}.")
                    for plan in self.plan():
                        self.active[plan[2]] = workers.submit(self.send_turn, *plan)
                except Exception as error:
                    self.store.event("error", f"Ошибка расписания переписки: {type(error).__name__}.")
                    self.app.stop.wait(10)
