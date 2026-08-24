"""autodl_safe.leases — pure lease decision engine.

The supervisor applies `decide()` each cycle; the CLI refreshes activity via
`touch_activity()`. All functions are pure and unit-testable.

Idle definition (ALL must hold for idle):
  active_jobs == 0 AND active_operations == 0 AND managed_shells == 0
  AND hold_until <= now AND remote_state_known AND no external GPU process.

Notes:
  * a RUNNING registered job never counts as idle, even if GPU util is low;
  * status/supervisor probes do NOT refresh activity;
  * exec/submit/logs/upload/download/shell refresh activity (CLI layer);
  * an unregistered GPU process only vetoes shutdown (BLOCKED_IDLE);
  * a revoked lease is terminal: it may never auto-restart.
"""

from __future__ import annotations

from typing import Any

from autodl_safe.models import Lease, LeaseState, now

IDLE_GRACE_S = 25 * 60  # default grace before shutdown (two-phase recheck)


def is_idle(signals: dict[str, Any], now_ts: int) -> bool:
    return bool(
        signals.get("active_jobs", 0) == 0
        and signals.get("active_operations", 0) == 0
        and signals.get("managed_shells", 0) == 0
        and signals.get("hold_until", 0) <= now_ts
        and signals.get("remote_state_known", False)
        and not signals.get("external_gpu_process", False)
    )


def decide(lease: Lease, signals: dict[str, Any], now_ts: int, grace_s: int = IDLE_GRACE_S) -> dict[str, Any]:
    """One-cycle pure decision.

    Returns {'action', 'next_state', 'reason'}. Actions:
      none / enter_grace / exit_grace / shutdown / block / resume / verify_stopped
    """
    st = lease.state
    idle_now = is_idle(signals, now_ts)

    # external GPU process vetoes shutdown everywhere
    if signals.get("external_gpu_process", False):
        if st in (LeaseState.STARTING, LeaseState.ACTIVE, LeaseState.IDLE_GRACE):
            return {"action": "block", "next_state": LeaseState.BLOCKED_IDLE,
                    "reason": "external GPU process detected (shutdown vetoed)"}
        if st == LeaseState.BLOCKED_IDLE:
            return {"action": "none", "next_state": st, "reason": "still blocked"}
        return {"action": "none", "next_state": st,
                "reason": "stop already in progress; not interrupted"}

    if st == LeaseState.BLOCKED_IDLE:
        if idle_now:
            return {"action": "resume", "next_state": LeaseState.IDLE_GRACE,
                    "reason": "external GPU gone and still idle"}
        return {"action": "resume", "next_state": LeaseState.ACTIVE,
                "reason": "external GPU gone, activity present"}

    if st == LeaseState.ACTIVE:
        if idle_now:
            return {"action": "enter_grace", "next_state": LeaseState.IDLE_GRACE,
                    "reason": "all idle signals hold"}
        return {"action": "none", "next_state": st, "reason": "activity present"}

    if st == LeaseState.IDLE_GRACE:
        if not idle_now:
            return {"action": "exit_grace", "next_state": LeaseState.ACTIVE,
                    "reason": "activity resumed during grace"}
        since = lease.idle_since or now_ts
        if now_ts - since >= grace_s:
            # two-phase recheck: we are STILL idle at grace expiry
            return {"action": "shutdown", "next_state": LeaseState.STOPPING,
                    "reason": f"idle grace expired after {now_ts - since}s"}
        return {"action": "none", "next_state": st,
                "reason": f"grace ongoing ({now_ts - since}s of {grace_s}s)"}

    if st == LeaseState.STOPPING:
        return {"action": "verify_stopped", "next_state": st, "reason": "verify control plane"}

    if st == LeaseState.STOPPED:
        return {"action": "none", "next_state": st, "reason": "stopped"}

    if st == LeaseState.REVOKED:
        return {"action": "none", "next_state": st,
                "reason": "revoked by user manual shutdown: never auto-restart"}

    return {"action": "none", "next_state": st, "reason": "no transition"}


def touch_activity(lease: Lease, now_ts: int | None = None) -> Lease:
    """Refresh activity: last_activity_at = now, idle_since = None."""
    t = now_ts if now_ts is not None else now()
    lease.last_activity_at = t
    lease.idle_since = None
    lease.updated_at = t
    return lease


def enter_grace(lease: Lease, now_ts: int | None = None) -> Lease:
    """Set idle_since (only once) when moving ACTIVE -> IDLE_GRACE."""
    t = now_ts if now_ts is not None else now()
    lease.idle_since = lease.idle_since or t
    lease.updated_at = t
    return lease


def apply_decision(lease: Lease, decision: dict[str, Any], now_ts: int | None = None) -> Lease:
    """Apply a decide() result to the lease object (mutates and returns it)."""
    t = now_ts if now_ts is not None else now()
    target = decision["next_state"]
    if target != lease.state:
        from autodl_safe.models import transition
        transition(lease.state, target)
        lease.state = target
    lease.updated_at = t
    if decision["action"] == "enter_grace":
        enter_grace(lease, t)
    elif decision["action"] in ("exit_grace", "resume"):
        lease.idle_since = None
    return lease


def shutdown_eligible(lease: Lease, signals: dict[str, Any], now_ts: int, grace_s: int = IDLE_GRACE_S) -> bool:
    """True when the instance should actually be stopped this cycle."""
    return decide(lease, signals, now_ts, grace_s)["action"] == "shutdown"