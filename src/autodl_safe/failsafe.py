"""autodl_safe.failsafe — 72h platform failsafe policy (pure, unit-testable).

Semantics (approved design):
  * on lease creation the CLI sets an AutoDL timed shutdown at now + 72h;
  * when the remaining time drops below 24h the supervisor renews it to
    now + 72h again (rolling renewal);
  * a pre-existing non-CLI timer is NEVER overwritten: conflict -> error or
    explicit user acceptance;
  * cancel only removes a timer WE created whose timestamp still matches
    (compare-and-swap against the recorded absolute time, with tolerance);
  * if failsafe capability is unavailable, managed job launch is refused by
    default (--allow-no-failsafe downgrades explicitly).
"""

from __future__ import annotations

from typing import Any

from autodl_safe.models import Lease, now

FAILSAFE_TTL_S = 72 * 3600
RENEW_THRESHOLD_S = 24 * 3600
CAS_TOLERANCE_S = 10 * 60  # 10-minute tolerance for clock drift


def failsafe_deadline(created_at: int, ttl_s: int = FAILSAFE_TTL_S) -> int:
    return created_at + ttl_s


def needs_renewal(lease: Lease, now_ts: int, threshold_s: int = RENEW_THRESHOLD_S) -> bool:
    """True when the failsafe timer must be extended this cycle."""
    if lease.failsafe_until <= 0:
        return True  # no timer yet
    return lease.failsafe_until - now_ts < threshold_s


def renew_target(now_ts: int, ttl_s: int = FAILSAFE_TTL_S) -> int:
    return now_ts + ttl_s


def cas_can_cancel(existing: dict[str, Any] | None, expected_ts: int, tolerance_s: int = CAS_TOLERANCE_S) -> bool:
    """May we cancel the current timer?

    existing: {'valid': bool, 'ts': int|None} from the control plane.
    We only cancel a timer whose absolute time still matches what WE set.
    """
    if existing is None or not existing.get("valid"):
        return False  # nothing to cancel
    ts = existing.get("ts")
    if ts is None:
        return False
    return abs(ts - expected_ts) <= tolerance_s


def conflict_detected(
    existing: dict[str, Any] | None,
    expected_ts: int,
    tolerance_s: int = CAS_TOLERANCE_S,
) -> bool:
    """A non-CLI timer (or a changed one) exists -> setting ours would clobber it."""
    if existing is None or not existing.get("valid"):
        return False
    ts = existing.get("ts")
    if ts is None:
        return True  # unknown timer state — treat as conflict
    return abs(ts - expected_ts) > tolerance_s


def timer_status(lease: Lease, existing: dict[str, Any] | None, now_ts: int) -> dict[str, Any]:
    """One-stop failsafe status for a lease (used by supervisor + doctor)."""
    remaining = (lease.failsafe_until - now_ts) if lease.failsafe_until > 0 else 0
    return {
        "failsafe_until": lease.failsafe_until,
        "remaining_s": max(0, remaining),
        "needs_renewal": needs_renewal(lease, now_ts),
        "platform_timer_valid": bool(existing and existing.get("valid")),
        "platform_timer_ts": (existing or {}).get("ts"),
        "cas_ok": cas_can_cancel(existing, lease.failsafe_until),
        "conflict": conflict_detected(existing, lease.failsafe_until),
        "ttl_s": FAILSAFE_TTL_S,
        "renew_threshold_s": RENEW_THRESHOLD_S,
    }