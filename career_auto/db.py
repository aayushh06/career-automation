"""SQLite state: deduplication, daily quotas and run history."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


SCHEMA = """
CREATE TABLE IF NOT EXISTS company_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_name TEXT NOT NULL, domain TEXT, role_title TEXT, source TEXT,
    careers_url TEXT, hr_email TEXT, status TEXT NOT NULL, error_msg TEXT,
    created_at TEXT NOT NULL, sent_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_cc_email ON company_contacts(LOWER(hr_email));
CREATE INDEX IF NOT EXISTS idx_cc_domain ON company_contacts(LOWER(domain));
CREATE INDEX IF NOT EXISTS idx_cc_status ON company_contacts(status);
CREATE TABLE IF NOT EXISTS linkedin_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_url TEXT NOT NULL UNIQUE, full_name TEXT, first_name TEXT,
    headline TEXT, message_text TEXT, status TEXT NOT NULL, error_msg TEXT,
    sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL, finished_at TEXT, mode TEXT NOT NULL,
    emails_sent INTEGER DEFAULT 0, careers_found INTEGER DEFAULT 0,
    linkedin_sent INTEGER DEFAULT 0, summary TEXT
);
"""


class StateDB:
    def __init__(self, db_path: Path):
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def _q(self, sql, params=()):
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def _x(self, sql, params=()):
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    # ---------- email ----------
    def is_email_contacted(self, email: str) -> bool:
        return bool(self._q(
            "SELECT 1 FROM company_contacts WHERE LOWER(hr_email)=? AND status='sent' LIMIT 1",
            (email.lower(),)))

    def is_domain_contacted(self, domain: str, cooldown_days: int = 60) -> bool:
        return bool(self._q(
            "SELECT 1 FROM company_contacts WHERE LOWER(domain)=? AND status='sent' "
            "AND sent_at >= datetime('now','localtime',?) LIMIT 1",
            (domain.lower(), f"-{int(cooldown_days)} days")))

    def record_company_contact(self, company_name, status, domain=None, role_title=None,
                               source=None, careers_url=None, hr_email=None, error_msg=None) -> int:
        now = _now()
        if status == "careers_only" and careers_url:
            if self._q("SELECT 1 FROM company_contacts WHERE careers_url=? AND status='careers_only'",
                       (careers_url,)):
                return 0
        cur = self._x(
            "INSERT INTO company_contacts (company_name,domain,role_title,source,careers_url,"
            "hr_email,status,error_msg,created_at,sent_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (company_name, domain, role_title, source, careers_url, hr_email, status,
             error_msg, now, now if status == "sent" else None))
        return cur.lastrowid

    def count_emails_sent_today(self) -> int:
        return self._q("SELECT COUNT(*) c FROM company_contacts WHERE status='sent' "
                       "AND date(sent_at)=date('now','localtime')")[0]["c"]

    # ---------- linkedin ----------
    def is_profile_messaged(self, profile_url: str) -> bool:
        return bool(self._q(
            "SELECT 1 FROM linkedin_messages WHERE profile_url=? "
            "AND status IN ('sent','skipped_existing_chat') LIMIT 1", (profile_url,)))

    def record_linkedin_message(self, profile_url, status, full_name=None, first_name=None,
                                headline=None, message_text=None, error_msg=None) -> None:
        self._x("INSERT OR REPLACE INTO linkedin_messages (profile_url,full_name,first_name,"
                "headline,message_text,status,error_msg,sent_at) VALUES (?,?,?,?,?,?,?,?)",
                (profile_url, full_name, first_name, headline, message_text, status,
                 error_msg, _now()))

    def count_linkedin_sent_today(self) -> int:
        return self._q("SELECT COUNT(*) c FROM linkedin_messages WHERE status='sent' "
                       "AND date(sent_at)=date('now','localtime')")[0]["c"]

    # ---------- runs / stats ----------
    def start_run(self, mode: str) -> int:
        return self._x("INSERT INTO run_history (started_at, mode) VALUES (?,?)",
                       (_now(), mode)).lastrowid

    def finish_run(self, run_id, emails_sent, careers_found, linkedin_sent, summary) -> None:
        self._x("UPDATE run_history SET finished_at=?, emails_sent=?, careers_found=?, "
                "linkedin_sent=?, summary=? WHERE id=?",
                (_now(), emails_sent, careers_found, linkedin_sent, summary, run_id))

    def get_dashboard_stats(self) -> dict:
        one = lambda sql: self._q(sql)[0][0]
        return {
            "emails_today": self.count_emails_sent_today(),
            "linkedin_today": self.count_linkedin_sent_today(),
            "emails_total": one("SELECT COUNT(*) FROM company_contacts WHERE status='sent'"),
            "careers_total": one("SELECT COUNT(*) FROM company_contacts WHERE status='careers_only'"),
            "linkedin_total": one("SELECT COUNT(*) FROM linkedin_messages WHERE status='sent'"),
        }

    def get_recent_activity(self, limit: int = 25) -> dict:
        comp = self._q("SELECT company_name,hr_email,careers_url,status,COALESCE(sent_at,created_at) at_ "
                       "FROM company_contacts ORDER BY id DESC LIMIT ?", (limit,))
        li = self._q("SELECT full_name,profile_url,status,sent_at FROM linkedin_messages "
                     "ORDER BY id DESC LIMIT ?", (limit,))
        return {"companies": [dict(r) for r in comp], "linkedin": [dict(r) for r in li]}
