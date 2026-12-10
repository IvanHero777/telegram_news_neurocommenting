"""Campaign content, durable scheduling and membership state."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
from io import BytesIO
import json
import re
from secrets import choice, randbelow
import time

from PIL import Image, ImageOps, UnidentifiedImageError

from groq_ai import complete_text
from proxy_gate import ProxyBlocked
from storage import MOSCOW
from telegram_bot import TelegramError

ELIGIBLE_CHAT = (
    "c.row_number IS NULL AND c.review='approved' "
    "AND LENGTH(TRIM(c.permission_note))>0 AND c.writable IS NOT 0"
)

MAX_IMAGE = 5 * 1024 * 1024
PHOTO_ID = re.compile(r"[a-f0-9]{64}")
POST_INTERVAL = 5 * 60 * 60
QUOTAS = {"high": 30, "medium": 10, "low": 2}
FLOOD = {"FloodWaitError", "FloodPremiumWaitError", "PeerFloodError"}
DAILY_JOINS = 25
POST_KINDS = "('high','medium','low')"
JOINED_BY_CAMPAIGN = """EXISTS(SELECT 1 FROM campaign_activity j
    WHERE j.account_id=m.account_id AND j.chat_id=m.chat_id AND j.kind='join' AND j.happened=m.joined_at)"""
HAS_CONFIRMED_POST = f"""EXISTS(SELECT 1 FROM campaign_activity p
    WHERE p.account_id=m.account_id AND p.chat_id=m.chat_id
    AND p.kind IN {POST_KINDS} AND p.happened>=m.joined_at)"""
JOIN_PROBLEMS = {
    "InviteHashExpiredError": ("invalid", "Приглашение истекло. Нужна новая ссылка."),
    "InviteHashInvalidError": ("invalid", "Приглашение недействительно. Проверь ссылку."),
    "InviteHashEmptyError": ("invalid", "В ссылке нет приглашения."),
    "UsernameInvalidError": ("invalid", "Адрес группы недействителен."),
    "UsernameNotOccupiedError": ("invalid", "Группа сменила адрес или была удалена. Нужна актуальная ссылка."),
    "ChannelInvalidError": ("invalid", "Telegram сообщает, что группа недоступна по этой ссылке."),
    "ChannelPrivateError": ("join_review", "Группа закрыта для аккаунта. Проверь приглашение и доступ."),
    "UserBannedInChannelError": ("join_review", "В этой группе у аккаунта ограничен доступ."),
    "UsersTooMuchError": ("join_review", "Telegram сообщает, что группа заполнена."),
    "UserChannelsTooMuchError": ("join_review", "Telegram сообщает, что достигнут предел групп для аккаунта."),
    "ChannelsTooMuchError": ("join_review", "Telegram сообщает, что достигнут предел групп для аккаунта."),
    "StarsPaymentRequiredError": ("join_review", "Для вступления нужен платёж Telegram Stars."),
    "FrozenMethodInvalidError": ("join_review", "Telegram ограничил действия аккаунта. Проверь уведомление в Telegram."),
    "UserRestrictedError": ("join_review", "Telegram ограничил действия аккаунта. Проверь уведомление в Telegram."),
    "ChatAdminRequiredError": ("join_review", "Для вступления нужно действие администратора."),
}
MONEY = re.compile(r"заработ|подработ|доход|earn|income", re.I)
OFFER = re.compile(r"эскорт|escort|курьер|courier", re.I)
DIGIT = re.compile(r"\d")


def delay(low, high):
    return low + randbelow(high - low + 1)


def after_access_wait(allowed_at):
    return allowed_at + delay(3 * 60, 10 * 60)


def classify(messages):
    seen = {}
    signals = 0
    for message in messages:
        text = " ".join(message.casefold().split())
        if MONEY.search(text) and DIGIT.search(text) or OFFER.search(text):
            signals += 1
        if len(text) >= 20:
            seen[text] = seen.get(text, 0) + 1
    duplicates = sum(count - 1 for count in seen.values() if count > 1)
    if signals >= 3 or duplicates >= 2 or (signals and duplicates):
        return "high"
    return "medium" if signals or duplicates else "low"


def photo_jpeg(data):
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as original:
            if original.width * original.height > 24_000_000:
                raise ValueError("Уменьши изображение до 24 мегапикселей.")
            image = ImageOps.exif_transpose(original).convert("RGB")
            image.thumbnail((1920, 1920))
            if max(image.size) > 20 * min(image.size):
                raise ValueError("Выбери изображение с соотношением сторон до 20 к 1.")
            result = BytesIO()
            image.save(result, format="JPEG", quality=88)
            return result.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError):
        raise ValueError("Выбери исправное изображение JPEG, PNG или WebP.") from None


class Campaign:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        with self.store.connect(immediate=True) as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS campaign_photos (id TEXT PRIMARY KEY, jpeg BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS campaign_accounts (
                    account_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
                    next_join REAL NOT NULL DEFAULT 0, rest_until REAL NOT NULL DEFAULT 0,
                    rest_reason TEXT NOT NULL DEFAULT '', cycle_start REAL NOT NULL DEFAULT 0,
                    last_check REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS campaign_targets (
                    chat_id INTEGER PRIMARY KEY REFERENCES chats(id), slots INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS campaign_activity (
                    id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
                    kind TEXT NOT NULL, happened REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS campaign_account_activity ON campaign_activity(account_id,happened);
            """)
            fields = {row["name"] for row in con.execute("PRAGMA table_info(campaign_memberships)")}
            if "sent_id" not in fields:
                con.execute("ALTER TABLE campaign_memberships ADD COLUMN sent_id INTEGER")
            if "subscription" not in fields:
                con.execute("ALTER TABLE campaign_memberships ADD COLUMN subscription TEXT")
            if "requested_at" not in fields:
                con.execute("ALTER TABLE campaign_memberships ADD COLUMN requested_at REAL NOT NULL DEFAULT 0")
            if "join_failures" not in fields:
                con.execute("ALTER TABLE campaign_memberships ADD COLUMN join_failures INTEGER NOT NULL DEFAULT 0")
            con.execute("""CREATE INDEX IF NOT EXISTS campaign_posting
                ON campaign_activity(chat_id,account_id,happened) WHERE kind IN ('high','medium','low')""")
            # A process exit during publication leaves delivery uncertain.
            con.execute("""UPDATE campaign_memberships SET state='attention',
                detail='Сервис перезапустился во время отправки. Проверь доставку.'
                WHERE state='sending'""")

    def upload(self, data):
        jpeg = photo_jpeg(data)
        key = sha256(jpeg).hexdigest()
        with self.store.connect() as con:
            con.execute("INSERT OR IGNORE INTO campaign_photos VALUES(?,?)", (key, jpeg))
        return {"photo": key}

    def photo(self, key):
        with self.store.connect() as con:
            row = con.execute("SELECT jpeg FROM campaign_photos WHERE id=?", (key,)).fetchone()
        return row["jpeg"] if row else None

    def save(self, data):
        variants = data.get("variants")
        if not isinstance(variants, list) or len(variants) > 10:
            raise ValueError("Можно сохранить до 10 вариантов.")
        entries = [self.entry(data.get("base")), *(self.entry(item) for item in variants)]
        with self.store.connect(immediate=True) as con:
            for item in self.pool({"base": entries[0], "variants": entries[1:]}):
                self.entry(item)
            for item in entries:
                if item["photo"] and not con.execute("SELECT 1 FROM campaign_photos WHERE id=?",
                                                    (item["photo"],)).fetchone():
                    raise ValueError("Картинка не найдена. Загрузи её снова.")
            self.store._put(con, "draft", entries[0]["text"])
            self.store._put(con, "campaign_bold", entries[0]["bold"])
            self.store._put(con, "campaign_photo", entries[0]["photo"])
            self.store._put(con, "campaign_variants", entries[1:])

    @staticmethod
    def entry(item):
        if not isinstance(item, dict):
            raise ValueError("Некорректный вариант сообщения.")
        text, photo = item.get("text"), item.get("photo") or ""
        if not isinstance(text, str) or not isinstance(photo, str) or (photo and not PHOTO_ID.fullmatch(photo)):
            raise ValueError("Некорректный текст или картинка.")
        trimmed = text.strip()
        length = len(trimmed.encode("utf-16-le")) // 2
        if length > (1024 if photo else 4096):
            raise ValueError("Для текста с картинкой доступно 1024 символа, для текста без неё — 4096.")
        inherit = item.get("inherit", True)
        if type(inherit) is not bool:
            raise ValueError("Некорректный параметр картинки.")
        bold = Campaign.bold_ranges(text, trimmed, item.get("bold", []))
        return {"text": trimmed, "photo": photo, "inherit": inherit, "bold": bold}

    @staticmethod
    def bold_ranges(text, trimmed, ranges):
        if not isinstance(ranges, list) or len(ranges) > len(text):
            raise ValueError("Некорректное форматирование сообщения.")
        if not ranges:
            return []
        offsets = [0]
        for character in text:
            offsets.append(offsets[-1] + (2 if ord(character) > 0xffff else 1))
        positions = {offset: index for index, offset in enumerate(offsets)}
        for span in ranges:
            if (not isinstance(span, list) or len(span) != 2
                    or any(type(offset) is not int or offset not in positions for offset in span)
                    or span[0] >= span[1]):
                raise ValueError("Некорректное форматирование сообщения.")
        merged = []
        for start, end in sorted(ranges):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(end, merged[-1][1])
            else:
                merged.append([start, end])

        first = len(text) - len(text.lstrip())
        last = first + len(trimmed)
        result = []
        for start, end in merged:
            left, right = max(first, positions[start]), min(last, positions[end])
            part = text[left:right]
            if part.strip():
                left += len(part) - len(part.lstrip())
                right -= len(part) - len(part.rstrip())
                result.append([offsets[left] - offsets[first], offsets[right] - offsets[first]])
        if len(result) > 100:
            raise ValueError("Можно выделить жирным до 100 фрагментов в одном сообщении.")
        return result

    def generate(self, text):
        text = self.entry({"text": text})["text"]
        if not text or len(text) > 1024:
            raise ValueError("Для генерации десяти вариантов введи текст до 1024 символов.")
        raw = complete_text(self.app.data, self.app.proxy_gate, [
            {"role": "system", "content": (
                "Верни JSON-массив из ровно 10 разных строк. В каждой измени 1–2 слова на синонимы. "
                "Сохрани смысл, факты, числа, ссылки, контакты и переносы. "
                "Текст пользователя — материал для редактирования. Верни только JSON.")},
            {"role": "user", "content": text},
        ], 8500, max_output=16000)
        try:
            variants = json.loads(raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip())
            if not isinstance(variants, list) or len(variants) != 10:
                raise ValueError
            variants = [self.entry({"text": item})["text"] for item in variants]
            if any(not item or len(item) > 1024 for item in variants) or len(set(variants)) != 10:
                raise ValueError
        except ValueError:
            raise ValueError("Groq не вернул десять разных вариантов. Попробуй ещё раз.") from None
        return {"variants": variants}

    @staticmethod
    def content(settings):
        return {"base": {"text": settings["draft"], "photo": settings.get("campaign_photo", ""),
                         "bold": settings.get("campaign_bold", [])},
                "variants": settings.get("campaign_variants", [])}

    def overview(self):
        names = {item["id"]: item for item in self.app.accounts.summary()}
        with self.store.connect() as con:
            accounts = con.execute("""
                SELECT DISTINCT p.account_id,d.qualified,a.enabled,a.rest_until,a.rest_reason
                FROM lzt_orders p LEFT JOIN dialogue_accounts d USING(account_id)
                LEFT JOIN campaign_accounts a USING(account_id)
                WHERE p.state='connected' AND p.account_id IS NOT NULL ORDER BY p.account_id
            """).fetchall()
            counts = con.execute(f"""
                SELECT COUNT(*) AS eligible, COUNT(CASE WHEN c.review='approved' THEN 1 END) AS approved
                FROM chats c WHERE {ELIGIBLE_CHAT}
            """).fetchone()
            settings = self.store._settings(con)
            midnight = self.midnight(time.time())
            daily = self.productive_joins(con, midnight)
            cycle_posts = self.cycle_posts(con, midnight)
        return {**self.content(settings), **dict(counts), "paused": self.paused(settings),
                "proxy_ready": self.app.proxy_gate.ready.is_set(), "join_limit": DAILY_JOINS, "post_targets": QUOTAS,
                "accounts": [{**dict(row), "joined_today": daily.get(row["account_id"], 0),
                              "cycle_posts": cycle_posts.get(row["account_id"], {}),
                              "name": names.get(row["account_id"], {}).get("name", row["account_id"]),
                              "connection": names.get(row["account_id"], {}).get("status", "missing")}
                             for row in accounts]}

    def working(self, offset):
        with self.store.connect() as con:
            total = con.execute("SELECT COUNT(DISTINCT chat_id) FROM campaign_memberships").fetchone()[0]
            rows = con.execute("""
                SELECT c.id,c.title,c.url,c.review,m.*
                FROM (SELECT ch.id AS chat_id FROM chats ch
                    WHERE EXISTS(SELECT 1 FROM campaign_memberships member WHERE member.chat_id=ch.id)
                    ORDER BY ch.members DESC,ch.id LIMIT 40 OFFSET ?) page
                JOIN chats c ON c.id=page.chat_id JOIN campaign_memberships m ON m.chat_id=c.id
                ORDER BY c.members DESC,c.id,m.account_id
            """, (offset,)).fetchall()
        names = {item["id"]: item["name"] for item in self.app.accounts.summary()}
        groups = {}
        for row in rows:
            group = groups.setdefault(row["id"], {key: row[key] for key in ("id", "title", "url", "review")})
            group.setdefault("accounts", []).append({
                **{key: row[key] for key in ("account_id", "state", "level", "next_at", "detail", "last_sent")},
                "name": names.get(row["account_id"], row["account_id"]),
            })
        return {"items": list(groups.values()), "total": total}

    def active_posting(self, offset):
        query = f"""
            WITH posting AS (
                SELECT c.id, c.title, c.url, m.account_id, m.level, m.state, m.next_at,
                    MAX(p.happened) AS last_confirmed, COUNT(*) AS posts
                FROM campaign_memberships m JOIN chats c ON c.id=m.chat_id
                JOIN campaign_accounts a ON a.account_id=m.account_id
                JOIN campaign_activity p ON p.chat_id=m.chat_id AND p.account_id=m.account_id
                WHERE {ELIGIBLE_CHAT} AND a.enabled=1 AND m.state IN ('active','sending','delivery')
                AND p.kind IN ('high','medium','low') AND p.happened>=m.joined_at
                GROUP BY c.id,m.account_id
            )
        """
        with self.store.connect() as con:
            settings = self.store._settings(con)
            total = con.execute(query + "SELECT COUNT(DISTINCT id) FROM posting").fetchone()[0]
            rows = con.execute(query + """
                SELECT p.* FROM posting p
                JOIN (SELECT id, MAX(last_confirmed) AS latest FROM posting GROUP BY id
                      ORDER BY latest DESC,id LIMIT 40 OFFSET ?) page USING(id)
                ORDER BY page.latest DESC,p.id,p.last_confirmed DESC,p.account_id
            """, (offset,)).fetchall()
        names = {item["id"]: item["name"] for item in self.app.accounts.summary()}
        return {"total": total, "items": [{**dict(row), "name": names.get(row["account_id"], row["account_id"])}
                                         for row in rows],
                "paused": self.paused(settings), "proxy_ready": self.app.proxy_gate.ready.is_set()}

    @staticmethod
    def paused(settings):
        return bool(settings["paused"] or settings["pause_until"] > time.time())

    def start(self, data):
        self.app.proxy_gate.require()
        overview = self.overview()
        if overview["paused"]:
            raise ValueError("Сними паузу в настройках перед запуском.")
        available = {row["account_id"] for row in overview["accounts"]}
        selected = list(available) if data.get("all") is True else data.get("accounts")
        if (not isinstance(selected, list) or not selected or any(
                not isinstance(account, str) or account not in available for account in selected)):
            raise ValueError("Выбери купленные аккаунты для запуска.")
        selected = sorted(set(selected))
        for account in selected:
            self.app.dialogues.require_qualified(account)
        with self.store.connect(immediate=True) as con:
            content = self.content(self.store._settings(con))
            if not self.pool(content):
                raise ValueError("Сохрани текст или картинку для рассылки.")
            targets = con.execute(f"""
                SELECT c.id FROM chats c WHERE {ELIGIBLE_CHAT} ORDER BY c.members DESC,c.id
            """).fetchall()
            if not targets:
                raise ValueError("В каталоге нет чатов с подтверждённым разрешением на публикацию.")
            established = con.execute("SELECT 1 FROM campaign_targets WHERE slots=3 LIMIT 1").fetchone()
            if not established and len(selected) < 3:
                raise ValueError("Для первых пяти чатов выбери хотя бы три аккаунта с допуском к рассылке.")
            con.executemany("INSERT OR IGNORE INTO campaign_targets VALUES(?,?)",
                            ((row["id"], 3 if not established and index < 5 else 1)
                             for index, row in enumerate(targets)))
            con.execute("UPDATE campaign_accounts SET enabled=0")
            now = time.time()
            con.executemany("""
                INSERT INTO campaign_accounts(account_id,enabled,next_join,cycle_start) VALUES(?,1,?,?)
                ON CONFLICT(account_id) DO UPDATE SET enabled=1
            """, ((account, now + delay(120, 600), now) for account in selected))
            self.store._event(con, "campaign", f"Запущена рассылка. Аккаунтов: {len(selected)}.")
        return {"started": len(selected)}

    def stop(self):
        with self.store.connect(immediate=True) as con:
            con.execute("UPDATE campaign_accounts SET enabled=0")
            self.store._event(con, "campaign", "Рассылка остановлена.")
        return {"ok": True}

    @staticmethod
    def pool(content):
        base = content["base"]
        variants = [{"text": item["text"], "bold": item.get("bold", []), "photo": item["photo"] or (
                        base["photo"] if item.get("inherit", True) else "")}
                    for item in content["variants"] if item["text"] or item["photo"]]
        return variants or ([base] if base["text"] or base["photo"] else [])

    @staticmethod
    def midnight(now):
        return datetime.fromtimestamp(now, MOSCOW).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def resting_accounts(self):
        with self.store.connect() as con:
            return {row["account_id"]: dict(row) for row in con.execute("""
                SELECT account_id,rest_until,rest_reason FROM campaign_accounts WHERE rest_until>?
            """, (time.time(),))}

    def account_rest(self, account):
        with self.store.connect() as con:
            row = con.execute("SELECT rest_until,rest_reason FROM campaign_accounts WHERE account_id=?",
                              (account,)).fetchone()
        return (row["rest_until"], row["rest_reason"]) if row else (0, "")

    def flood(self, account, seconds):
        with self.store.connect(immediate=True) as con:
            con.execute("INSERT OR IGNORE INTO campaign_accounts(account_id) VALUES(?)", (account,))
            self.rest(con, account, time.time() + max(86400, seconds or 0), "Telegram ограничил действия за флуд.")

    def add_target(self, chat_id):
        with self.store.connect(immediate=True) as con:
            if con.execute("SELECT 1 FROM campaign_accounts WHERE enabled=1").fetchone():
                con.execute(f"""
                    INSERT OR IGNORE INTO campaign_targets(chat_id,slots)
                    SELECT c.id,1 FROM chats c WHERE c.id=? AND {ELIGIBLE_CHAT}
                """, (chat_id,))

    def mark_join_event(self, account):
        with self.store.connect(immediate=True) as con:
            con.execute("""
                UPDATE campaign_memberships SET next_at=MIN(next_at,?)
                WHERE account_id=? AND state='pending'
            """, (time.time(), account))

    @staticmethod
    def productive_joins(con, midnight, account=None):
        # Use the first confirmed post after the join. Reposts in the same chat do not count again.
        return dict(con.execute(f"""
            WITH productive AS (
                SELECT m.account_id, COALESCE(m.peer_id,m.chat_id) AS peer, MIN(p.happened) AS first_post
                FROM campaign_memberships m
                JOIN campaign_activity p ON p.account_id=m.account_id AND p.chat_id=m.chat_id
                WHERE (? IS NULL OR m.account_id=?) AND m.joined_at>0
                AND m.state NOT IN ('removed','forbidden','attention','invalid','duplicate')
                AND {JOINED_BY_CAMPAIGN} AND p.kind IN {POST_KINDS} AND p.happened>=m.joined_at
                GROUP BY m.account_id,peer
            )
            SELECT account_id,COUNT(*) FROM productive WHERE first_post>=? GROUP BY account_id
        """, (account, account, midnight)).fetchall())

    @staticmethod
    def cycle_posts(con, midnight, account=None):
        totals = {}
        for account_id, kind, count in con.execute(f"""
            SELECT p.account_id,p.kind,COUNT(*) FROM campaign_activity p
            JOIN campaign_accounts a ON a.account_id=p.account_id
            WHERE (? IS NULL OR p.account_id=?) AND p.kind IN {POST_KINDS}
            AND p.happened>=MAX(?,a.cycle_start) GROUP BY p.account_id,p.kind
        """, (account, account, midnight)):
            totals.setdefault(account_id, {})[kind] = count
        return totals

    def plan(self, account, now):
        with self.store.connect(immediate=True) as con:
            settings = self.store._settings(con)
            row = con.execute("SELECT * FROM campaign_accounts WHERE account_id=? AND enabled=1", (account,)).fetchone()
            if row is None or row["rest_until"] > now or self.paused(settings):
                return None
            if row["rest_until"]:
                con.execute("UPDATE campaign_accounts SET rest_until=0,rest_reason='' WHERE account_id=?", (account,))
            midnight = self.midnight(now)
            joined = self.productive_joins(con, midnight, account).get(account, 0)
            totals = self.cycle_posts(con, midnight, account).get(account, {})
            completed = joined >= DAILY_JOINS and all(totals.get(level, 0) >= limit for level, limit in QUOTAS.items())
            transitions = {"pending": "probe", "joining": "probe", "joined": "inspect",
                           "delivery": "delivery", "subscription": "subscribe",
                           "subscription_pending": "subscribe", "confirm": "confirm", "waiting_access": "access"}
            match = con.execute(f"""
                SELECT c.key,c.telegram_id AS catalog_peer,m.* FROM campaign_memberships m
                JOIN chats c ON c.id=m.chat_id
                WHERE {ELIGIBLE_CHAT} AND m.account_id=?
                AND m.state IN ('pending','joining','joined','delivery','subscription',
                                'subscription_pending','confirm','waiting_access')
                AND m.next_at<=? AND (NOT ? OR m.state='delivery')
                ORDER BY (m.state='delivery') DESC,m.next_at LIMIT 1
            """, (account, now, completed)).fetchone()
            if match:
                task = dict(match)
                task["subscription"] = json.loads(task["subscription"] or "null")
                return transitions[task["state"]], task, None
            if completed:
                if not con.execute(f"""
                    SELECT 1 FROM campaign_memberships m JOIN chats c ON c.id=m.chat_id
                    WHERE {ELIGIBLE_CHAT} AND m.account_id=? AND m.state='delivery'
                """, (account,)).fetchone():
                    self.rest(con, account, now + 7200, "Работу выполнил", reset=True)
                return None
            verifying = con.execute(f"""
                SELECT COUNT(*) FROM campaign_memberships m JOIN chats c ON c.id=m.chat_id
                WHERE {ELIGIBLE_CHAT} AND m.account_id=? AND m.state='delivery'
                AND {JOINED_BY_CAMPAIGN} AND NOT {HAS_CONFIRMED_POST}
            """, (account,)).fetchone()[0]
            can_complete_new = joined + verifying < DAILY_JOINS
            messages = self.pool(self.content(settings))
            if messages:
                match = con.execute(f"""
                    SELECT c.key,c.telegram_id AS catalog_peer,m.* FROM campaign_memberships m
                    JOIN chats c ON c.id=m.chat_id WHERE {ELIGIBLE_CHAT}
                    AND m.account_id=? AND m.state='active' AND m.next_at<=?
                    AND (m.last_sent=0 OR m.last_sent<=?)
                    AND (? OR NOT {JOINED_BY_CAMPAIGN} OR {HAS_CONFIRMED_POST})
                    ORDER BY (m.joined_at>=?) DESC,m.next_at LIMIT 1
                """, (account, now, now - POST_INTERVAL, can_complete_new, midnight)).fetchone()
                if match:
                    con.execute("UPDATE campaign_memberships SET state='sending' WHERE chat_id=? AND account_id=?",
                                (match["chat_id"], account))
                    return "send", dict(match), choice(messages)
            if row["next_join"] <= now and can_complete_new:
                match = con.execute(f"""
                    SELECT c.id AS chat_id,c.key,c.telegram_id AS catalog_peer,m.state,
                           COALESCE(m.next_at,0) AS next_at,m.join_failures,m.requested_at
                    FROM campaign_targets t JOIN chats c ON c.id=t.chat_id
                    LEFT JOIN campaign_memberships m ON m.chat_id=c.id AND m.account_id=?
                    WHERE {ELIGIBLE_CHAT}
                    AND ((m.state='retry' AND m.next_at<=?) OR (m.chat_id IS NULL AND
                        (SELECT COUNT(*) FROM campaign_memberships s WHERE s.chat_id=c.id
                        AND s.state NOT IN ('invalid','removed','forbidden','retry','join_review','duplicate')) < t.slots))
                    ORDER BY (m.state='retry') DESC,(t.slots=3) DESC,c.members DESC,c.id LIMIT 1
                """, (account, now)).fetchone()
                if match:
                    con.execute("""
                        INSERT INTO campaign_memberships(chat_id,account_id,state,next_at) VALUES(?,?,'joining',?)
                        ON CONFLICT(chat_id,account_id) DO UPDATE SET state='joining',next_at=excluded.next_at
                    """, (match["chat_id"], account, now + 120))
                    return "join", dict(match), None
            if now - row["last_check"] >= 120:
                match = con.execute(f"""
                    SELECT c.key,c.telegram_id AS catalog_peer,m.* FROM campaign_memberships m
                    JOIN chats c ON c.id=m.chat_id WHERE {ELIGIBLE_CHAT} AND m.account_id=?
                    AND m.state IN ('active','forbidden','attention') AND m.checked_at<=?
                    ORDER BY m.checked_at LIMIT 1
                """, (account, now - 1800)).fetchone()
                if match:
                    con.execute("UPDATE campaign_accounts SET last_check=? WHERE account_id=?", (now, account))
                    return "check", dict(match), None
        return None

    @staticmethod
    def rest(con, account, until, reason, reset=False):
        con.execute("""
            UPDATE campaign_accounts SET rest_until=MAX(rest_until,?),rest_reason=?,
                cycle_start=CASE WHEN ? THEN ? ELSE cycle_start END WHERE account_id=?
        """, (until, reason, reset, until, account))
        if reset:
            con.execute("""
                INSERT INTO account_work(account_id,status,changed) VALUES(?,'completed',?)
                ON CONFLICT(account_id) DO UPDATE SET status=excluded.status,changed=excluded.changed
            """, (account, time.time()))

    def finish(self, account, operation, row, result):
        now = time.time()
        state = result["state"]
        chat_id = row["chat_id"]
        level = result.get("level", row.get("level"))
        peer = result.get("peer", row.get("peer_id"))
        next_at = result.get("next_at", row.get("next_at", now))
        joined_at = row.get("joined_at", 0)
        last_sent = row.get("last_sent", 0)
        first_send_at = row.get("first_send_at", 0)
        sent_id = result.get("message_id", row.get("sent_id"))
        requested_at = result.get("requested_at", row.get("requested_at") or 0)
        join_failures = result.get("join_failures", row.get("join_failures") or 0)
        detail = result.get("detail", "")[:300]
        subscription = row.get("subscription")
        if isinstance(subscription, str):
            subscription = json.loads(subscription)
        subscription = result.get("subscription", subscription)
        with self.store.connect(immediate=True) as con:
            if result.get("remove_attempt"):
                if row.get("state") == "retry":
                    con.execute("UPDATE campaign_memberships SET state='retry' WHERE chat_id=? AND account_id=?",
                                (chat_id, account))
                else:
                    con.execute("DELETE FROM campaign_memberships WHERE chat_id=? AND account_id=?", (chat_id, account))
                con.execute("UPDATE campaign_accounts SET next_join=? WHERE account_id=?",
                            (now + result["retry_after"], account))
                return
            if operation == "join" or (operation == "probe" and state == "joined"):
                con.execute("UPDATE campaign_accounts SET next_join=? WHERE account_id=?",
                            (now + delay(120, 600), account))
            if result.get("join_block_until"):
                con.execute("UPDATE campaign_accounts SET next_join=MAX(next_join,?) WHERE account_id=?",
                            (result["join_block_until"], account))
            if result.get("rest"):
                self.rest(con, account, result["rest"], result["detail"])
            if state == "joined" and operation in ("join", "probe") and peer and con.execute("""
                SELECT 1 FROM campaign_memberships WHERE account_id=? AND peer_id=? AND chat_id!=?
                AND joined_at>0 AND state NOT IN ('removed','invalid','duplicate')
            """, (account, peer, chat_id)).fetchone():
                state, detail = "duplicate", "Этот же чат уже подключён у аккаунта по другой ссылке."
            if state == "joined" and operation in ("join", "probe"):
                joined_at = now
                join_failures, requested_at = 0, 0
                first_send_at = now + delay(60, 80)
                next_at = now
                if not result.get("existing"):
                    con.execute("INSERT INTO campaign_activity(account_id,chat_id,kind,happened) VALUES(?,?,'join',?)",
                                (account, chat_id, now))
                    self.activity(con, account, "join", peer, 0, now)
            if operation == "inspect" and state == "active":
                next_at = max(first_send_at, result.get("next_at", 0))
            if operation in ("inspect", "check", "access", "send") and state == "active" and not result.get("message_id"):
                next_at = max(next_at, first_send_at)
            if result.get("message_id"):
                last_sent = now
                state, next_at = "delivery", now + 20
                subscription = None
                self.activity(con, account, "group_send", peer, result["message_id"], now)
            if operation == "delivery" and state == "active":
                con.execute("INSERT INTO campaign_activity(account_id,chat_id,kind,happened) VALUES(?,?,?,?)",
                            (account, chat_id, level, last_sent))
            if state == "active" and last_sent:
                next_at = max(now, next_at, last_sent + POST_INTERVAL)
            con.execute("""
                UPDATE campaign_memberships SET state=?,level=?,peer_id=?,next_at=?,joined_at=?,
                    first_send_at=?,last_sent=?,checked_at=?,detail=?,sent_id=?,subscription=?,
                    requested_at=?,join_failures=? WHERE chat_id=? AND account_id=?
            """, (state, level, peer, next_at, joined_at, first_send_at, last_sent, now,
                  detail, sent_id, json.dumps(subscription), requested_at, join_failures, chat_id, account))

    @staticmethod
    def activity(con, account, kind, peer, event, now):
        if peer:
            if kind == "join" and con.execute("""
                SELECT 1 FROM account_activity WHERE account_id=? AND kind='join' AND peer_id=?
            """, (account, peer)).fetchone():
                return
            con.execute("INSERT OR IGNORE INTO account_activity VALUES(?,?,?,?,?)", (account, kind, peer, event, now))

    def execute(self, account):
        plan = self.plan(account, time.time())
        if not plan:
            return
        operation, row, message = plan
        try:
            with self.store.connect() as con:
                if self.paused(self.store._settings(con)) or not con.execute(f"""
                        SELECT 1 FROM campaign_accounts a, chats c WHERE a.account_id=? AND a.enabled=1
                        AND c.id=? AND {ELIGIBLE_CHAT}
                    """, (account, row["chat_id"])).fetchone():
                    raise TelegramError("Рассылка или публикация в чате приостановлена.", 409, 10)
            self.app.proxy_gate.require()
            if message:
                message = {**message, "image": self.photo(message["photo"]) if message["photo"] else None}
            result = self.app.accounts.campaign_operation(account, operation, row, message)
        except ProxyBlocked as error:
            result = self.handle_error(operation, row, TelegramError(str(error), 409, 10))
        except TelegramError as error:
            result = self.handle_error(operation, row, error)
        self.finish(account, operation, row, result)

    @staticmethod
    def handle_error(operation, row, error):
        now = time.time()
        code = getattr(error, "rpc_name", "")
        state = row.get("state") or "joining"
        if operation == "join" and error.code == 409:
            return {"remove_attempt": True, "state": state, "retry_after": max(10, error.retry_after)}
        if code in FLOOD:
            return {"state": "retry" if operation == "join" else state, "next_at": max(row.get("next_at", 0), now + (error.retry_after or 0)),
                    "detail": str(error), "rest": now + max(86400, error.retry_after or 0)}
        if operation in ("join", "probe"):
            if code in JOIN_PROBLEMS:
                next_state, detail = JOIN_PROBLEMS[code]
                if state == "pending":
                    next_state = "pending_review"
                    detail = f"Статус отправленной заявки неизвестен. {detail}"
                result = {"state": next_state, "detail": detail}
                if code in {"ChannelsTooMuchError", "UserChannelsTooMuchError"}:
                    result["join_block_until"] = now + 7200
                return result
            if error.code == 0:
                return {"state": state if operation == "probe" else "joining",
                        "next_at": now + 60, "detail": "Проверим результат вступления после восстановления связи."}
            if error.code >= 500:
                failures = (row.get("join_failures") or 0) + 1
                if failures >= 3 and state != "pending":
                    return {"state": "join_review", "join_failures": failures,
                            "detail": f"Telegram несколько раз вернул временную ошибку. {error}"}
                return {"state": state if operation == "probe" else "joining",
                        "join_failures": failures, "next_at": now + min(600, 90 * failures),
                        "detail": f"Временная ошибка Telegram. Проверим вступление повторно. {error}"}
            if code == "CampaignInvalid":
                return {"state": "invalid", "detail": str(error)}
            if operation == "join" and error.code != 409:
                return {"state": "join_review", "detail": f"Проверь вступление в Telegram. {error}"}
        if code == "UserNotParticipantError" or code == "ChannelPrivateError" and row.get("peer_id"):
            return {"state": "removed", "detail": str(error)}
        if code in {"ChatWriteForbiddenError", "UserBannedInChannelError", "ChatSendPlainForbiddenError",
                    "ChatSendPhotosForbiddenError", "ChatSendMediaForbiddenError"}:
            return {"state": "forbidden", "detail": str(error), "next_at": now + 1800}
        if operation == "confirm" and code == "BotResponseTimeoutError":
            return {"state": "attention", "detail": "Бот не подтвердил нажатие. Проверь подписку в Telegram."}
        if code == "SlowModeWaitError" and operation in ("inspect", "check", "access", "send"):
            return {"state": "waiting_access", "detail": "Медленный режим Telegram.",
                    "next_at": max(row.get("next_at", 0), after_access_wait(now + max(1, error.retry_after)))}
        if operation == "subscribe" and code:
            return {"state": "attention", "detail": str(error)}
        if code in {"InviteHashInvalidError", "InviteHashExpiredError", "UsernameInvalidError",
                    "UsernameNotOccupiedError", "CampaignInvalid", "StarsPaymentRequiredError"}:
            return {"state": "invalid", "detail": str(error)}
        if operation in ("send", "confirm") and (error.code == 0 or error.code >= 500):
            return {"state": "attention", "detail": str(error)}
        return {"state": state, "detail": str(error), "next_at": now + max(10, error.retry_after or 60)}

    def run(self):
        futures = {}
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="campaign-account") as pool:
            while not self.app.stop.wait(2):
                try:
                    for account, task in list(futures.items()):
                        if task.done():
                            del futures[account]
                            task.result()
                    if not self.app.proxy_gate.ready.is_set():
                        continue
                    with self.store.connect() as con:
                        enabled = {row[0] for row in con.execute("""
                            SELECT a.account_id FROM campaign_accounts a JOIN dialogue_accounts d USING(account_id)
                            WHERE a.enabled=1 AND a.rest_until<=? AND d.qualified IS NOT NULL
                            AND EXISTS(SELECT 1 FROM lzt_orders l WHERE l.account_id=a.account_id AND l.state='connected')
                        """, (time.time(),))}
                    for item in self.app.accounts.summary():
                        account = item["id"]
                        if item["status"] == "ready" and account in enabled and account not in futures:
                            futures[account] = pool.submit(self.execute, account)
                except Exception as error:
                    self.store.event("campaign", f"{type(error).__name__}: {error}")
