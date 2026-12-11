"""Persist recurring, administrator-approved channel searches."""
import json
import random
import sqlite3
import time

from comment_search import find_channels
from telegram_bot import TelegramError


SCHEMA = """
CREATE TABLE IF NOT EXISTS comment_search_runs (
    id INTEGER PRIMARY KEY,
    owner INTEGER NOT NULL,
    topic TEXT NOT NULL,
    accounts TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    next_at REAL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS comment_search_one_active
    ON comment_search_runs(active) WHERE active=1;
CREATE TABLE IF NOT EXISTS comment_search_run_cycles (
    account_id TEXT NOT NULL,
    channel_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL REFERENCES comment_search_runs(id),
    PRIMARY KEY (account_id, channel_id),
    FOREIGN KEY (account_id, channel_id) REFERENCES comment_account_cycles(account_id, channel_id)
);
CREATE INDEX IF NOT EXISTS comment_search_run_cycles_by_run ON comment_search_run_cycles(run_id);
"""


class CommentSchedule:
    def __init__(self, app):
        self.app = app
        self.store = app.store

    def validate_accounts(self, accounts):
        if accounts is None:
            return None
        available = {a["id"] for a in self.app.accounts.summary()}
        if (not isinstance(accounts, list) or not accounts
                or any(type(account) is not str or account not in available for account in accounts)):
            raise ValueError("Выбери хотя бы один подключённый аккаунт.")
        return list(dict.fromkeys(accounts))

    def start(self, owner, topic, accounts):
        if type(owner) is not int or owner <= 0:
            raise ValueError("Открой мини-приложение из Telegram, чтобы запустить поиск.")
        accounts = self.validate_accounts(accounts)
        with self.store.connect(immediate=True) as con:
            if con.execute("SELECT 1 FROM comment_search_runs WHERE active=1").fetchone():
                raise ValueError("Нейрокомментинг уже запущен.")
            con.execute(
                "INSERT INTO comment_search_runs(owner, topic, accounts, next_at) VALUES (?, ?, ?, ?)",
                (owner, topic, json.dumps(accounts) if accounts is not None else None, time.time()),
            )

    def stop(self):
        with self.store.connect(immediate=True) as con:
            con.execute("UPDATE comment_search_runs SET active=0 WHERE active=1")

    def overview(self):
        with self.store.connect() as con:
            row = con.execute("""
                SELECT topic, next_at, detail, accounts FROM comment_search_runs WHERE active=1
            """).fetchone()
        return dict(row, accounts=json.loads(row["accounts"]) if row["accounts"] is not None else None) if row else None

    def tick(self):
        now = time.time()
        with self.store.connect(immediate=True) as con:
            job = con.execute("""
                SELECT r.*,
                    EXISTS (SELECT 1 FROM comment_search_run_cycles l
                            JOIN comment_account_cycles c USING (account_id, channel_id)
                            WHERE l.run_id=r.id AND c.phase<>'done') AS running,
                    (SELECT count(*) FROM comment_search_run_cycles WHERE run_id=r.id) AS assigned
                FROM comment_search_runs r WHERE active=1
            """).fetchone()
            if job is None or job["running"]:
                return
            if job["next_at"] is None:
                con.execute("UPDATE comment_search_runs SET next_at=? WHERE id=?",
                            (now + random.randint(240, 480), job["id"]))
                return
            if job["next_at"] > now:
                return
            con.execute("UPDATE comment_search_runs SET next_at=NULL, detail=? WHERE id=?",
                        ("Идёт поиск каналов.", job["id"]))
        job_id = job["id"]
        accounts = json.loads(job["accounts"]) if job["accounts"] is not None else None
        try:
            channels = find_channels(
                self.app.accounts, self.app.proxy_gate, job["topic"],
                self.app.neurocomments.record_discussions, refresh=True, account_ids=accounts,
            )
            started = self.app.account_comments.enqueue_from_search(
                channels, job["owner"], account_ids=accounts, run_id=job_id, offset=job["assigned"],
            )
            detail = f"Найдено каналов: {len(channels)}. Запущено циклов: {started}."
            retry_after = 0
        except (ValueError, TelegramError, OSError) as error:
            started = 0
            detail = str(error)[:250]
            retry_after = getattr(error, "retry_after", 0) or 0
        next_at = None if started else time.time() + max(retry_after, random.randint(240, 480))
        with self.store.connect(immediate=True) as con:
            con.execute("UPDATE comment_search_runs SET next_at=?, detail=? WHERE id=? AND active=1",
                        (next_at, detail, job_id))

    def run(self):
        while not self.app.stop.wait(2):
            try:
                self.tick()
            except sqlite3.Error as error:
                print(f"Расписание нейрокомментинга: {type(error).__name__}.", flush=True)
