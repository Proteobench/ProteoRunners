"""A small SQLite ledger: what was tried, what came of it, and what it cost.

It is what keeps an unattended loop from running the same suggestion every night,
and what the daily budget is checked against.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    key TEXT PRIMARY KEY, kind TEXT, module_id TEXT, tool TEXT, spec TEXT,
    status TEXT, attempts INTEGER DEFAULT 0, job_dir TEXT, summary TEXT,
    cost_usd REAL DEFAULT 0, created REAL, updated REAL
);
CREATE TABLE IF NOT EXISTS maintenance (
    key TEXT PRIMARY KEY, runner TEXT, version TEXT, reason TEXT,
    status TEXT, pr_url TEXT, summary TEXT, cost_usd REAL DEFAULT 0, created REAL, updated REAL
);
CREATE TABLE IF NOT EXISTS spend (day TEXT PRIMARY KEY, usd REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS fixes (
    key TEXT PRIMARY KEY, job_key TEXT, problems TEXT, status TEXT, report TEXT,
    cost_usd REAL DEFAULT 0, created REAL, updated REAL
);
"""

# A job in one of these states is not picked again until the cooldown has passed.
SETTLED = {"done_ok", "done_flagged", "failed", "not_runnable", "blocked"}


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for col in ("dataset TEXT", "kind TEXT DEFAULT 'version'", "title TEXT"):  # older ledgers
            try:
                self.db.execute(f"ALTER TABLE maintenance ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass

    # -- jobs
    def job(self, key: str):
        return self.db.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()

    def should_run(self, key: str, cooldown_days: float) -> bool:
        row = self.job(key)
        if row is None:
            return True
        if row["status"] == "skipped":
            return False  # set by hand with 'skip'
        if row["status"] == "running":
            # A job whose process crashed or was killed stays 'running'; treat it as stale after a day.
            return time.time() - row["updated"] > 86400
        return time.time() - row["updated"] > cooldown_days * 86400

    def upsert_job(self, key: str, spec: dict, status: str, **fields) -> None:
        now = time.time()
        row = self.job(key)
        if row is None:
            self.db.execute(
                "INSERT INTO jobs (key, kind, module_id, tool, spec, status, created, updated) VALUES (?,?,?,?,?,?,?,?)",
                (key, spec["rec"].get("kind"), spec["module_id"], spec["tool"], json.dumps(spec), status, now, now),
            )
        cols = {"status": status, "updated": now, **fields}
        sets = ", ".join(f"{k}=?" for k in cols)
        self.db.execute(f"UPDATE jobs SET {sets} WHERE key=?", (*cols.values(), key))
        self.db.commit()

    def bump_attempts(self, key: str) -> None:
        self.db.execute("UPDATE jobs SET attempts = attempts + 1 WHERE key=?", (key,))
        self.db.commit()

    # -- maintenance
    def maintenance(self, key: str):
        return self.db.execute("SELECT * FROM maintenance WHERE key=?", (key,)).fetchone()

    def request_version(self, runner: str, version: str, reason: str, dataset: str | None = None) -> bool:
        """Queue an 'add this version to ProteoRunners' PR task. False if it already exists."""
        key = f"{runner}:{version}"
        if self.maintenance(key):
            return False
        now = time.time()
        self.db.execute(
            "INSERT INTO maintenance (key, runner, version, reason, dataset, status, created, updated) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (key, runner, version, reason, dataset, "queued", now, now),
        )
        self.db.commit()
        return True

    def request_bugfix(self, title: str, details: str, runner: str | None, dataset: str | None) -> bool:
        """Queue a 'fix this ProteoRunners bug' PR task. False if the same title was reported before."""
        import hashlib

        key = "bug:" + hashlib.sha1(" ".join(title.lower().split()).encode()).hexdigest()[:10]
        if self.maintenance(key):
            return False
        now = time.time()
        self.db.execute(
            "INSERT INTO maintenance (key, runner, version, reason, dataset, kind, title, status, created, updated) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (key, runner, None, details, dataset, "bug", title, "queued", now, now),
        )
        self.db.commit()
        return True

    def queued_maintenance(self) -> list:
        return self.db.execute("SELECT * FROM maintenance WHERE status='queued' ORDER BY created").fetchall()

    def update_maintenance(self, key: str, **fields) -> None:
        fields["updated"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE maintenance SET {sets} WHERE key=?", (*fields.values(), key))
        self.db.commit()

    # -- fixes
    def fix(self, key: str):
        return self.db.execute("SELECT * FROM fixes WHERE key=?", (key,)).fetchone()

    def record_fix(self, key: str, job_key: str, problems: list, status: str, report: str, cost: float) -> None:
        now = time.time()
        self.db.execute(
            "INSERT INTO fixes (key, job_key, problems, status, report, cost_usd, created, updated) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET job_key=excluded.job_key, "
            "status=excluded.status, report=excluded.report, cost_usd=cost_usd+excluded.cost_usd, updated=excluded.updated",
            (key, job_key, json.dumps(problems), status, report, cost or 0, now, now),
        )
        self.db.commit()

    # -- money
    def add_spend(self, usd: float) -> None:
        day = time.strftime("%Y-%m-%d")
        self.db.execute("INSERT INTO spend (day, usd) VALUES (?, ?) ON CONFLICT(day) DO UPDATE SET usd = usd + ?",
                        (day, usd or 0, usd or 0))
        self.db.commit()

    def spent_today(self) -> float:
        row = self.db.execute("SELECT usd FROM spend WHERE day=?", (time.strftime("%Y-%m-%d"),)).fetchone()
        return row["usd"] if row else 0.0
