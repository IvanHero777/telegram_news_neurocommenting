"""Activity and observed restrictions for accounts purchased through the panel."""
import time


SCHEMA = """
CREATE TABLE IF NOT EXISTS account_activity (
    account_id TEXT NOT NULL, kind TEXT NOT NULL, peer_id INTEGER NOT NULL,
    event_id INTEGER NOT NULL, happened REAL NOT NULL,
    PRIMARY KEY(account_id, kind, peer_id, event_id)
);
CREATE TABLE IF NOT EXISTS account_work (
    account_id TEXT PRIMARY KEY, status TEXT NOT NULL, changed REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS account_restrictions (
    id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, code TEXT NOT NULL,
    scope TEXT NOT NULL, peer_id INTEGER, happened REAL NOT NULL, until REAL
);
CREATE INDEX IF NOT EXISTS account_restriction_history ON account_restrictions(account_id, id DESC);
"""
PURCHASED = "SELECT 1 FROM lzt_orders WHERE account_id=? AND state='connected'"
RESTRICTION_CODES = {
    "FloodWaitError": "FLOOD_WAIT",
    "FloodPremiumWaitError": "FLOOD_PREMIUM_WAIT",
    "PeerFloodError": "PEER_FLOOD",
    "UserDeactivatedBanError": "USER_DEACTIVATED_BAN",
    "UserBannedInChannelError": "USER_BANNED_IN_CHANNEL",
    "ChatWriteForbiddenError": "CHAT_WRITE_FORBIDDEN",
    "SlowModeWaitError": "SLOWMODE_WAIT",
}


def restriction_status(restriction, last_reply, now):
    if not restriction:
        return None
    code = restriction["code"]
    if code == "USER_DEACTIVATED_BAN":
        return "blocked"
    if code in ("FLOOD_WAIT", "FLOOD_PREMIUM_WAIT") and (restriction["until"] or 0) > now:
        return "flood"
    if code == "PEER_FLOOD" and restriction["happened"] > last_reply:
        return "flood"
    return None


class AccountStats:
    def __init__(self, store):
        self.store = store
        with store.connect() as con:
            con.executescript(SCHEMA)
            con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('account_stats_since',?)", (str(int(time.time())),))
            self.since = float(con.execute("SELECT value FROM settings WHERE key='account_stats_since'").fetchone()[0])

    def record_activity(self, account_id, kind, peer_id, event_id, happened):
        with self.store.connect() as con:
            con.execute(f"""
                INSERT OR IGNORE INTO account_activity(account_id,kind,peer_id,event_id,happened)
                SELECT ?,?,?,?,? WHERE EXISTS({PURCHASED} AND CAST(updated AS INTEGER)<=?) AND ?>=?
            """, (account_id, kind, peer_id, event_id, happened, account_id, happened, happened, self.since))

    def record_restriction(self, account_id, code, scope, peer_id=None, seconds=None):
        now = time.time()
        until = now + seconds if seconds is not None and seconds > 0 else None
        with self.store.connect() as con:
            con.execute(f"""
                INSERT INTO account_restrictions(account_id,code,scope,peer_id,happened,until)
                SELECT ?,?,?,?,?,? WHERE EXISTS({PURCHASED})
            """, (account_id, code, scope, peer_id, now, until, account_id))

    def record_rpc(self, account_id, error, scope):
        code = RESTRICTION_CODES.get(type(error).__name__)
        if code:
            self.record_restriction(account_id, code, scope, seconds=getattr(error, "seconds", None))

    def set_work(self, account_id, status):
        if status not in ("working", "completed"):
            raise ValueError("Выбери «В работе» или «Работу выполнил».")
        with self.store.connect(immediate=True) as con:
            result = con.execute(f"""
                INSERT INTO account_work(account_id,status,changed)
                SELECT ?,?,? WHERE EXISTS({PURCHASED})
                ON CONFLICT(account_id) DO UPDATE SET status=excluded.status,changed=excluded.changed
            """, (account_id, status, time.time(), account_id))
            if result.rowcount != 1:
                raise ValueError("Аккаунт не найден среди покупок панели.")

    def overview(self, accounts):
        connections = {item["id"]: item for item in accounts}
        with self.store.connect() as con:
            rows = con.execute("""
                WITH purchases AS (
                    SELECT account_id,item_id,updated,
                        ROW_NUMBER() OVER(PARTITION BY account_id ORDER BY updated DESC,item_id DESC) AS priority
                    FROM lzt_orders WHERE state='connected' AND account_id IS NOT NULL
                ), activity AS (
                    SELECT account_id,COUNT(DISTINCT CASE WHEN kind='join' THEN peer_id END) AS joined,
                        COUNT(CASE WHEN kind='group_send' THEN 1 END) AS group_sent,MAX(happened) AS last_activity
                    FROM account_activity GROUP BY account_id
                ), replies AS (
                    SELECT d.account_id, COUNT(*) AS sent, MAX(m.happened_at) AS last_reply
                    FROM inbox_messages m JOIN inbox_dialogs d ON d.chat_id=m.chat_id
                    JOIN purchases p ON p.account_id=d.account_id AND p.priority=1 AND m.happened_at>=p.updated
                    WHERE m.direction='out' AND m.state='sent' GROUP BY d.account_id
                )
                SELECT p.account_id,p.item_id,p.updated AS added_at,COALESCE(a.joined,0) AS joined,
                    COALESCE(a.group_sent,0) AS group_sent,COALESCE(r.sent,0) AS private_sent,
                    COALESCE(r.last_reply,0) AS last_reply,
                    MAX(COALESCE(a.last_activity,0),COALESCE(r.last_reply,0)) AS last_activity,
                    w.status AS work_status,COALESCE(w.changed,0) AS work_changed
                FROM purchases p LEFT JOIN activity a ON a.account_id=p.account_id
                LEFT JOIN replies r ON r.account_id=p.account_id
                LEFT JOIN account_work w ON w.account_id=p.account_id
                WHERE p.priority=1 ORDER BY p.updated DESC,p.item_id DESC
            """).fetchall()
            now = time.time()
            channel_metrics = self.account_channel_summary(con)
            result = []
            for row in rows:
                item = dict(row)
                key = item["account_id"]
                account = connections.get(key, {})
                restriction = con.execute("""
                    SELECT code,scope,happened,until FROM account_restrictions
                    WHERE account_id=? AND (
                        code='USER_DEACTIVATED_BAN'
                        OR (code IN ('FLOOD_WAIT','FLOOD_PREMIUM_WAIT') AND until>?)
                        OR (code='PEER_FLOOD' AND happened>?)
                    ) ORDER BY (code='USER_DEACTIVATED_BAN') DESC,id DESC LIMIT 1
                """, (key, now, item["last_reply"])).fetchone()
                active = restriction_status(restriction, item["last_reply"], now)
                if item["work_status"] == "completed" and item["last_activity"] <= item["work_changed"]:
                    status = "completed"
                else:
                    status = "working" if item["last_activity"] or item["work_status"] else "new"
                item.update(name=account.get("name") or f"Аккаунт {key}", username=account.get("username") or "",
                            connection=account.get("status") or "missing", connection_detail=account.get("detail") or "",
                            status=active or status, restriction=dict(restriction) if active else None)
                item.update(channel_metrics.get(key, {}))
                result.append(item)
        return {"accounts": result, "since": self.since}

    def require_purchased(self, account_id):
        with self.store.connect() as con:
            if not con.execute(PURCHASED, (account_id,)).fetchone():
                raise ValueError("Аккаунт не найден среди покупок панели.")

    def restrictions(self, account_id):
        self.require_purchased(account_id)
        with self.store.connect() as con:
            rows = con.execute("""
                SELECT code,scope,peer_id,happened,until FROM account_restrictions
                WHERE account_id=? ORDER BY id DESC LIMIT 12
            """, (account_id,)).fetchall()
            return [dict(row) for row in rows]

    @staticmethod
    def account_channel_summary(con):
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='comment_account_cycles'").fetchone():
            return {}
        return {row["account_id"]: dict(row) for row in con.execute("""
            SELECT account_id, SUM(joined_channel) AS joined_channels,
                SUM(successful_replies) AS channel_replies,
                SUM(successful_replies > 0) AS written_channels,
                SUM(phase='done' AND successful_replies=0) AS failed_channels,
                SUM(phase='done' AND outcome='expired' AND successful_replies=0) AS timeout_channels
            FROM comment_account_cycles GROUP BY account_id
        """)}

    def channel_results(self, account_id, category):
        self.require_purchased(account_id)
        conditions = {
            "written": "r.successful_replies > 0",
            "failed": "r.phase='done' AND r.successful_replies=0",
        }
        if category not in conditions:
            raise ValueError("Неизвестная категория.")
        with self.store.connect() as con:
            return [dict(row) for row in con.execute(f"""
                SELECT CAST(c.chat_id AS TEXT) AS channel_id, c.title, c.username,
                    r.phase, r.outcome, r.detail, r.successful_replies,
                    CASE WHEN r.phase='done' THEN r.next_at END AS finished_at
                FROM comment_account_cycles r
                JOIN comment_channels c ON c.chat_id=r.channel_id
                WHERE r.account_id=? AND {conditions[category]}
                ORDER BY r.rowid DESC
            """, (account_id,))]
