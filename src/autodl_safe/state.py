"""autodl_safe.state — SQLite persistence (WAL), repos, transactions, audit.

Schema contract (v1):
  * profiles(alias PK, instance_id, mode, created_at)
  * leases(instance_id PK, state, created_at, last_activity_at, idle_since,
           hold_until, failsafe_until, timer_cas_token, remote_state_known, updated_at)
  * jobs(job_id PK, instance_id, op_id, state, remote_pid, exit_code,
         started_at, finished_at, log_path, created_at, updated_at)
  * operations(op_id PK, kind, instance_id, job_id, state, created_at, updated_at, detail)
  * events(id INTEGER PK AUTOINCREMENT, ts, instance_id, kind, source, before, after, reason)

Sensitive data (passwords/cookies/tokens/raw commands) never touch SQLite.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from autodl_safe.models import (
    Event,
    Job,
    JobState,
    Lease,
    LeaseState,
    OpState,
    Operation,
    Profile,
    now,
)

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS profiles (
    alias       TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    mode        TEXT NOT NULL DEFAULT 'gpu',
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS leases (
    instance_id         TEXT PRIMARY KEY,
    state               TEXT NOT NULL,
    created_at          INTEGER NOT NULL,
    last_activity_at    INTEGER NOT NULL,
    idle_since          INTEGER,
    hold_until          INTEGER NOT NULL DEFAULT 0,
    failsafe_until      INTEGER NOT NULL DEFAULT 0,
    timer_cas_token     TEXT,
    remote_state_known  INTEGER NOT NULL DEFAULT 0,
    updated_at          INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    job_id      TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    op_id       TEXT NOT NULL,
    state       TEXT NOT NULL,
    remote_pid  INTEGER,
    exit_code   INTEGER,
    started_at  INTEGER,
    finished_at INTEGER,
    log_path    TEXT NOT NULL DEFAULT '',
    token       TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS operations (
    op_id       TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    instance_id TEXT NOT NULL DEFAULT '',
    job_id      TEXT,
    state       TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL,
    detail      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    instance_id TEXT NOT NULL,
    kind        TEXT NOT NULL,
    source      TEXT NOT NULL,
    before      TEXT NOT NULL DEFAULT '',
    after       TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_jobs_instance ON jobs(instance_id);
CREATE INDEX IF NOT EXISTS idx_ops_instance ON operations(instance_id);
CREATE INDEX IF NOT EXISTS idx_events_instance ON events(instance_id, ts);
"""


def default_db_path() -> Path:
    return Path.home() / ".autodl-safe" / "state.db"


class DB:
    """Thread-safe SQLite connection with WAL, busy timeout, and transactions."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def migrate(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA_V1)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "DB":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- transactions ------------------------------------------------------

    def tx(self) -> "Tx":
        return Tx(self)

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def execute(self, sql: str, params: tuple = ()) -> None:
        with self._lock:
            self._conn.execute(sql, params)
            self._conn.commit()


class Tx:
    """Exclusive transaction scope for side-effectful operations."""

    def __init__(self, db: DB) -> None:
        self._db = db

    def __enter__(self) -> "Tx":
        self._db._lock.acquire()
        self._db._conn.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if exc_type is None:
                self._db._conn.commit()
            else:
                self._db._conn.rollback()
        finally:
            self._db._lock.release()


# ---------------------------------------------------------------------------
# Repos
# ---------------------------------------------------------------------------

class Profiles:
    def __init__(self, db: DB) -> None:
        self.db = db

    def put(self, profile: Profile) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO profiles(alias, instance_id, mode, created_at) VALUES (?,?,?,?)",
            (profile.alias, profile.instance_id, profile.mode, profile.created_at or now()),
        )

    def get(self, alias: str) -> Profile | None:
        row = self.db.query("SELECT * FROM profiles WHERE alias=?", (alias,))
        if not row:
            return None
        r = row[0]
        return Profile(alias=r["alias"], instance_id=r["instance_id"], mode=r["mode"], created_at=r["created_at"])

    def by_instance(self, instance_id: str) -> Profile | None:
        row = self.db.query("SELECT * FROM profiles WHERE instance_id=?", (instance_id,))
        if not row:
            return None
        r = row[0]
        return Profile(alias=r["alias"], instance_id=r["instance_id"], mode=r["mode"], created_at=r["created_at"])

    def all(self) -> list[Profile]:
        return [
            Profile(alias=r["alias"], instance_id=r["instance_id"], mode=r["mode"], created_at=r["created_at"])
            for r in self.db.query("SELECT * FROM profiles ORDER BY alias")
        ]

    def remove(self, alias: str) -> bool:
        self.db.execute("DELETE FROM profiles WHERE alias=?", (alias,))
        return True


class Leases:
    def __init__(self, db: DB) -> None:
        self.db = db

    def put(self, lease: Lease) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO leases(instance_id, state, created_at, last_activity_at, "
            "idle_since, hold_until, failsafe_until, timer_cas_token, remote_state_known, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                lease.instance_id, lease.state.value, lease.created_at, lease.last_activity_at,
                lease.idle_since, lease.hold_until, lease.failsafe_until, lease.timer_cas_token,
                1 if lease.remote_state_known else 0, lease.updated_at or now(),
            ),
        )

    def get(self, instance_id: str) -> Lease | None:
        row = self.db.query("SELECT * FROM leases WHERE instance_id=?", (instance_id,))
        if not row:
            return None
        r = row[0]
        return Lease(
            instance_id=r["instance_id"], state=LeaseState(r["state"]),
            created_at=r["created_at"], last_activity_at=r["last_activity_at"],
            idle_since=r["idle_since"], hold_until=r["hold_until"],
            failsafe_until=r["failsafe_until"], timer_cas_token=r["timer_cas_token"],
            remote_state_known=bool(r["remote_state_known"]), updated_at=r["updated_at"],
        )

    def all(self) -> list[Lease]:
        return [self._row_to_lease(r) for r in self.db.query("SELECT * FROM leases")]

    def active(self) -> list[Lease]:
        return [self._row_to_lease(r) for r in self.db.query(
            "SELECT * FROM leases WHERE state NOT IN ('stopped','revoked','absent')"
        )]

    def delete(self, instance_id: str) -> None:
        self.db.execute("DELETE FROM leases WHERE instance_id=?", (instance_id,))

    @staticmethod
    def _row_to_lease(r: dict) -> Lease:
        return Lease(
            instance_id=r["instance_id"], state=LeaseState(r["state"]),
            created_at=r["created_at"], last_activity_at=r["last_activity_at"],
            idle_since=r["idle_since"], hold_until=r["hold_until"],
            failsafe_until=r["failsafe_until"], timer_cas_token=r["timer_cas_token"],
            remote_state_known=bool(r["remote_state_known"]), updated_at=r["updated_at"],
        )


class Jobs:
    def __init__(self, db: DB) -> None:
        self.db = db

    def put(self, job: Job) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO jobs(job_id, instance_id, op_id, state, remote_pid, exit_code, "
            "started_at, finished_at, log_path, token, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job.job_id, job.instance_id, job.op_id, job.state.value, job.remote_pid, job.exit_code,
                job.started_at, job.finished_at, job.log_path, job.token,
                job.created_at or now(), job.updated_at or now(),
            ),
        )

    def get(self, job_id: str) -> Job | None:
        row = self.db.query("SELECT * FROM jobs WHERE job_id=?", (job_id,))
        return self._row_to_job(row[0]) if row else None

    def for_instance(self, instance_id: str) -> list[Job]:
        return [self._row_to_job(r) for r in self.db.query(
            "SELECT * FROM jobs WHERE instance_id=? ORDER BY created_at", (instance_id,)
        )]

    def active_for_instance(self, instance_id: str) -> list[Job]:
        return [self._row_to_job(r) for r in self.db.query(
            "SELECT * FROM jobs WHERE instance_id=? AND state IN ('submitted','running')",
            (instance_id,),
        )]

    @staticmethod
    def _row_to_job(r: dict) -> Job:
        return Job(
            job_id=r["job_id"], instance_id=r["instance_id"], op_id=r["op_id"],
            state=JobState(r["state"]), remote_pid=r["remote_pid"], exit_code=r["exit_code"],
            started_at=r["started_at"], finished_at=r["finished_at"], log_path=r["log_path"],
            token=r["token"],
            created_at=r["created_at"], updated_at=r["updated_at"],
        )


class Operations:
    def __init__(self, db: DB) -> None:
        self.db = db

    def put(self, op: Operation) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO operations(op_id, kind, instance_id, job_id, state, created_at, updated_at, detail) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (op.op_id, op.kind, op.instance_id, op.job_id, op.state.value,
             op.created_at or now(), op.updated_at or now(), op.detail),
        )

    def get(self, op_id: str) -> Operation | None:
        row = self.db.query("SELECT * FROM operations WHERE op_id=?", (op_id,))
        if not row:
            return None
        r = row[0]
        return Operation(op_id=r["op_id"], kind=r["kind"], instance_id=r["instance_id"],
                         job_id=r["job_id"], state=OpState(r["state"]),
                         created_at=r["created_at"], updated_at=r["updated_at"], detail=r["detail"])

    def set_state(self, op_id: str, state: OpState, detail: str = "") -> None:
        self.db.execute("UPDATE operations SET state=?, updated_at=?, detail=? WHERE op_id=?",
                        (state.value, now(), detail, op_id))


class Events:
    def __init__(self, db: DB) -> None:
        self.db = db

    def add(self, event: Event) -> None:
        self.db.execute(
            "INSERT INTO events(ts, instance_id, kind, source, before, after, reason) VALUES (?,?,?,?,?,?,?)",
            (event.ts, event.instance_id, event.kind, event.source,
             event.before, event.after, event.reason),
        )

    def recent(self, instance_id: str | None = None, limit: int = 50) -> list[dict]:
        if instance_id:
            rows = self.db.query(
                "SELECT * FROM events WHERE instance_id=? ORDER BY ts DESC LIMIT ?", (instance_id, limit)
            )
        else:
            rows = self.db.query("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]


def snapshot(db: DB) -> dict:
    """Compact state snapshot for `status` / doctor output (no secrets)."""
    return {
        "profiles": [{"alias": p.alias, "instance_id": p.instance_id, "mode": p.mode} for p in Profiles(db).all()],
        "leases": [json.loads(json.dumps(l.__dict__, default=str)) for l in Leases(db).all()],
        "jobs": [json.loads(json.dumps(j.__dict__, default=str)) for j in db.query("SELECT * FROM jobs ORDER BY created_at")],
        "operations": db.query("SELECT * FROM operations ORDER BY created_at DESC LIMIT 20"),
    }