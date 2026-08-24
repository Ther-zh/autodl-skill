# -*- coding: utf-8 -*-
"""Unit tests for the pure lease/idle decision engine."""

import pytest

from autodl_safe.leases import (
    IDLE_GRACE_S,
    apply_decision,
    decide,
    enter_grace,
    is_idle,
    shutdown_eligible,
    touch_activity,
)
from autodl_safe.models import Lease, LeaseState


def signals(**over):
    base = {
        "active_jobs": 0,
        "active_operations": 0,
        "managed_shells": 0,
        "hold_until": 0,
        "remote_state_known": True,
        "external_gpu_process": False,
    }
    base.update(over)
    return base


def lease(state, **kw):
    kw.setdefault("created_at", 1000)
    kw.setdefault("last_activity_at", 1000)
    return Lease(instance_id="i1", state=state, **kw)


# --- is_idle ----------------------------------------------------------------

def test_idle_all_signals_hold():
    assert is_idle(signals(), 2000) is True


def test_not_idle_with_active_job():
    assert is_idle(signals(active_jobs=1), 2000) is False


def test_not_idle_with_active_operation():
    assert is_idle(signals(active_operations=2), 2000) is False


def test_not_idle_with_managed_shell():
    assert is_idle(signals(managed_shells=1), 2000) is False


def test_not_idle_while_held():
    assert is_idle(signals(hold_until=3000), 2000) is False


def test_not_idle_when_remote_unknown():
    assert is_idle(signals(remote_state_known=False), 2000) is False


def test_not_idle_with_external_gpu():
    assert is_idle(signals(external_gpu_process=True), 2000) is False


# --- decide: ACTIVE ---------------------------------------------------------

def test_active_idle_enters_grace():
    d = decide(lease(LeaseState.ACTIVE), signals(), 2000)
    assert d["action"] == "enter_grace"
    assert d["next_state"] == LeaseState.IDLE_GRACE


def test_active_busy_stays_active():
    d = decide(lease(LeaseState.ACTIVE), signals(active_jobs=1), 2000)
    assert d["action"] == "none"
    assert d["next_state"] == LeaseState.ACTIVE


def test_active_external_gpu_blocks():
    d = decide(lease(LeaseState.ACTIVE), signals(external_gpu_process=True), 2000)
    assert d["action"] == "block"
    assert d["next_state"] == LeaseState.BLOCKED_IDLE


# --- decide: IDLE_GRACE -----------------------------------------------------

def test_grace_activity_resume_exits():
    l = lease(LeaseState.IDLE_GRACE, idle_since=1000)
    d = decide(l, signals(managed_shells=1), 2000)
    assert d["action"] == "exit_grace"
    assert d["next_state"] == LeaseState.ACTIVE


def test_grace_short_window_no_shutdown():
    l = lease(LeaseState.IDLE_GRACE, idle_since=2000)
    d = decide(l, signals(), 2000 + IDLE_GRACE_S - 60)
    assert d["action"] == "none"
    assert d["next_state"] == LeaseState.IDLE_GRACE


def test_grace_expired_shutdown():
    l = lease(LeaseState.IDLE_GRACE, idle_since=1000)
    d = decide(l, signals(), 1000 + IDLE_GRACE_S)
    assert d["action"] == "shutdown"
    assert d["next_state"] == LeaseState.STOPPING


def test_grace_expired_but_job_back_aborts():
    l = lease(LeaseState.IDLE_GRACE, idle_since=1000)
    d = decide(l, signals(active_jobs=1), 1000 + IDLE_GRACE_S)
    assert d["action"] == "exit_grace"
    assert d["next_state"] == LeaseState.ACTIVE


# --- decide: BLOCKED_IDLE ---------------------------------------------------

def test_blocked_idle_stays_blocked():
    d = decide(lease(LeaseState.BLOCKED_IDLE), signals(external_gpu_process=True), 2000)
    assert d["action"] == "none"
    assert d["next_state"] == LeaseState.BLOCKED_IDLE


def test_blocked_clears_to_grace_if_still_idle():
    d = decide(lease(LeaseState.BLOCKED_IDLE), signals(), 2000)
    assert d["action"] == "resume"
    assert d["next_state"] == LeaseState.IDLE_GRACE


def test_blocked_clears_to_active_if_busy():
    d = decide(lease(LeaseState.BLOCKED_IDLE), signals(active_jobs=1), 2000)
    assert d["action"] == "resume"
    assert d["next_state"] == LeaseState.ACTIVE


# --- decide: STOPPING / STOPPED / REVOKED -----------------------------------

def test_stopping_requests_verify():
    d = decide(lease(LeaseState.STOPPING), signals(), 2000)
    assert d["action"] == "verify_stopped"


def test_stopped_none():
    d = decide(lease(LeaseState.STOPPED), signals(), 2000)
    assert d["action"] == "none"


def test_revoked_never_auto_restart():
    for st in (LeaseState.REVOKED,):
        d = decide(lease(st), signals(), 2000)
        assert d["action"] == "none"
        assert d["next_state"] == LeaseState.REVOKED


# --- apply / helpers --------------------------------------------------------

def test_apply_enter_grace_sets_idle_since_once():
    l = lease(LeaseState.ACTIVE)
    apply_decision(l, decide(l, signals(), 2000), 2000)
    assert l.state == LeaseState.IDLE_GRACE
    assert l.idle_since == 2000
    apply_decision(l, {"action": "none", "next_state": LeaseState.IDLE_GRACE, "reason": ""}, 2100)
    assert l.idle_since == 2000  # not overwritten


def test_apply_exit_grace_clears_idle_since():
    l = lease(LeaseState.IDLE_GRACE, idle_since=1000)
    apply_decision(l, {"action": "exit_grace", "next_state": LeaseState.ACTIVE, "reason": ""}, 2000)
    assert l.state == LeaseState.ACTIVE
    assert l.idle_since is None


def test_touch_activity_refreshes():
    l = lease(LeaseState.ACTIVE, idle_since=1000, last_activity_at=1000)
    touch_activity(l, 5000)
    assert l.last_activity_at == 5000
    assert l.idle_since is None


def test_enter_grace_preserves_existing_idle_since():
    l = lease(LeaseState.IDLE_GRACE, idle_since=1000)
    enter_grace(l, 2000)
    assert l.idle_since == 1000


def test_shutdown_eligible_only_at_expiry():
    l = lease(LeaseState.IDLE_GRACE, idle_since=1000)
    assert shutdown_eligible(l, signals(), 1000 + IDLE_GRACE_S) is True
    assert shutdown_eligible(l, signals(), 1000 + IDLE_GRACE_S - 60) is False
    assert shutdown_eligible(lease(LeaseState.ACTIVE), signals(), 2000) is False


def test_apply_revoked_illegal_move_rejected():
    l = lease(LeaseState.REVOKED)
    with pytest.raises(ValueError):
        apply_decision(l, {"action": "enter_grace", "next_state": LeaseState.IDLE_GRACE, "reason": ""}, 2000)