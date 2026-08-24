"""autodl_safe.models — domain data structures and state enums.

Design contract:
  * the database NEVER stores passwords, cookies, tokens, or raw commands
    (credentials live only in the system keyring);
  * timestamps are UNIX epoch seconds (UTC) — plain ints, no tz pitfalls;
  * every power-affecting transition is recorded as an audit Event with
    source + reason + before/after state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re

CONTAINER_ID_RE = re.compile(r"(?=[a-z0-9-]*\d)[a-z0-9]{8,12}-[a-z0-9]{8}", re.IGNORECASE)


def is_full_container_id(text: str) -> bool:
    return bool(CONTAINER_ID_RE.fullmatch((text or "").strip()))


class LeaseState(str, Enum):
    ABSENT = "absent"
    STARTING = "starting"
    ACTIVE = "active"
    IDLE_GRACE = "idle_grace"
    STOPPING = "stopping"
    STOPPED = "stopped"
    REVOKED = "revoked"        # user manually shut down: old lease may never restart
    DEGRADED = "degraded"      # control-plane/SSH/auth unknown: pause auto-shutdown
    BLOCKED_IDLE = "blocked_idle"  # external GPU process found: shutdown vetoed


class JobState(str, Enum):
    SUBMITTED = "submitted"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LOST = "lost"              # remote manifest unreachable / pid gone without exit


class OpState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


@dataclass
class Profile:
    """alias -> instance mapping. Never stores credentials."""

    alias: str
    instance_id: str
    mode: str = "gpu"          # gpu | nocard
    created_at: int = 0

    def __post_init__(self) -> None:
        if not self.alias or not self.instance_id:
            raise ValueError("alias and instance_id are required")


@dataclass
class Lease:
    """One active lifecycle contract per instance (max one active per instance)."""

    instance_id: str
    state: LeaseState = LeaseState.ABSENT
    created_at: int = 0
    last_activity_at: int = 0      # refreshed by exec/submit/logs/upload/download/shell
    idle_since: int | None = None  # set when entering IDLE_GRACE, cleared on activity
    hold_until: int = 0            # explicit keep-alive deadline (hold --for)
    failsafe_until: int = 0        # AutoDL timed shutdown deadline (now + 72h on create)
    timer_cas_token: str | None = None  # opaque token proving WE created the timer
    remote_state_known: bool = False    # control-plane status is known
    updated_at: int = 0

    def __post_init__(self) -> None:
        if not self.instance_id:
            raise ValueError("instance_id is required")


@dataclass
class Job:
    """A submitted/managed remote task."""

    job_id: str
    instance_id: str
    op_id: str                       # launch operation id — retries reuse the same id
    state: JobState = JobState.SUBMITTED
    remote_pid: int | None = None
    exit_code: int | None = None
    started_at: int | None = None
    finished_at: int | None = None
    log_path: str = ""               # remote manifest/log path, not content
    token: str = ""                  # start token (PID-reuse guard; not a secret)
    created_at: int = 0
    updated_at: int = 0

    def __post_init__(self) -> None:
        if not self.job_id or not self.instance_id:
            raise ValueError("job_id and instance_id are required")


@dataclass
class Operation:
    """Idempotency record for side-effectful operations."""

    op_id: str
    kind: str                        # start|stop|submit|exec|cancel|failsafe_set|failsafe_cancel
    instance_id: str = ""
    job_id: str | None = None
    state: OpState = OpState.PENDING
    created_at: int = 0
    updated_at: int = 0
    detail: str = ""                 # short status text, no secrets

    def __post_init__(self) -> None:
        if not self.op_id or not self.kind:
            raise ValueError("op_id and kind are required")


@dataclass
class Event:
    """Immutable audit trail for power/lifecycle transitions."""

    ts: int
    instance_id: str
    kind: str                        # power_start|power_stop|idle_enter|revoked|degraded|...
    source: str                      # cli|supervisor|user|platform
    before: str = ""
    after: str = ""
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "ts": self.ts,
            "instance_id": self.instance_id,
            "kind": self.kind,
            "source": self.source,
            "before": self.before,
            "after": self.after,
            "reason": self.reason,
        }


def now() -> int:
    """UTC epoch seconds."""
    import time
    return int(time.time())


def transition(current: LeaseState, target: LeaseState) -> None:
    """Allowed lease state transitions (pure, raise on illegal move).

    Legal edges:
      ABSENT      -> STARTING
      STARTING    -> ACTIVE | STOPPED | DEGRADED | REVOKED
      ACTIVE      -> IDLE_GRACE | STOPPING | DEGRADED | REVOKED | BLOCKED_IDLE
      IDLE_GRACE  -> ACTIVE | STOPPING | DEGRADED | REVOKED | BLOCKED_IDLE
      STOPPING    -> STOPPED | ACTIVE | DEGRADED | REVOKED
      STOPPED     -> STARTING | REVOKED
      BLOCKED_IDLE-> ACTIVE | DEGRADED | REVOKED
      DEGRADED    -> ACTIVE | STARTING | STOPPED | REVOKED
      REVOKED     -> (terminal; only a NEW lease may start)
    """
    edges = {
        LeaseState.ABSENT: {LeaseState.STARTING},
        LeaseState.STARTING: {LeaseState.ACTIVE, LeaseState.STOPPED, LeaseState.DEGRADED, LeaseState.REVOKED},
        LeaseState.ACTIVE: {LeaseState.IDLE_GRACE, LeaseState.STOPPING, LeaseState.DEGRADED, LeaseState.REVOKED, LeaseState.BLOCKED_IDLE},
        LeaseState.IDLE_GRACE: {LeaseState.ACTIVE, LeaseState.STOPPING, LeaseState.DEGRADED, LeaseState.REVOKED, LeaseState.BLOCKED_IDLE},
        LeaseState.STOPPING: {LeaseState.STOPPED, LeaseState.ACTIVE, LeaseState.DEGRADED, LeaseState.REVOKED},
        LeaseState.STOPPED: {LeaseState.STARTING, LeaseState.REVOKED},
        LeaseState.BLOCKED_IDLE: {LeaseState.ACTIVE, LeaseState.DEGRADED, LeaseState.REVOKED},
        LeaseState.DEGRADED: {LeaseState.ACTIVE, LeaseState.STARTING, LeaseState.STOPPED, LeaseState.REVOKED},
        LeaseState.REVOKED: set(),
    }
    if target not in edges[current]:
        raise ValueError(f"illegal lease transition: {current.value} -> {target.value}")