# -*- coding: utf-8 -*-
"""Unit tests for the 72h failsafe policy (pure) and control-plane helpers."""

from autodl_safe.failsafe import (
    CAS_TOLERANCE_S,
    FAILSAFE_TTL_S,
    RENEW_THRESHOLD_S,
    cas_can_cancel,
    conflict_detected,
    failsafe_deadline,
    needs_renewal,
    renew_target,
    timer_status,
)
from autodl_safe.control_plane import _parse_epoch
from autodl_safe.models import Lease


def lease(failsafe_until=0):
    return Lease(instance_id="i1", failsafe_until=failsafe_until)


def test_failsafe_deadline():
    assert failsafe_deadline(1000) == 1000 + FAILSAFE_TTL_S


def test_renew_target():
    assert renew_target(5000) == 5000 + FAILSAFE_TTL_S


def test_needs_renewal_no_timer():
    assert needs_renewal(lease(0), 1000) is True


def test_needs_renewal_above_threshold():
    l = lease(failsafe_until=1000 + 40 * 3600)
    assert needs_renewal(l, 1000) is False


def test_needs_renewal_below_threshold():
    l = lease(failsafe_until=1000 + 20 * 3600)
    assert needs_renewal(l, 1000) is True


def test_cas_cancel_matching_timer():
    existing = {"valid": True, "ts": 5000}
    assert cas_can_cancel(existing, 5000) is True


def test_cas_cancel_tolerance():
    existing = {"valid": True, "ts": 5000 + 300}
    assert cas_can_cancel(existing, 5000) is True
    beyond = {"valid": True, "ts": 5000 + CAS_TOLERANCE_S + 1}
    assert cas_can_cancel(beyond, 5000) is False


def test_cas_cancel_no_timer():
    assert cas_can_cancel({"valid": False, "ts": None}, 5000) is False
    assert cas_can_cancel(None, 5000) is False


def test_conflict_detected_foreign_timer():
    existing = {"valid": True, "ts": 999999}
    assert conflict_detected(existing, 5000) is True


def test_conflict_detected_own_timer_no_conflict():
    existing = {"valid": True, "ts": 5000}
    assert conflict_detected(existing, 5000) is False


def test_conflict_detected_unknown_ts_is_conflict():
    assert conflict_detected({"valid": True, "ts": None}, 5000) is True
    assert conflict_detected(None, 5000) is False
    assert conflict_detected({"valid": False, "ts": None}, 5000) is False


def test_timer_status_report():
    l = lease(failsafe_until=1000 + 40 * 3600)
    s = timer_status(l, {"valid": True, "ts": 1000 + 40 * 3600}, 1000)
    assert s["needs_renewal"] is False
    assert s["cas_ok"] is True
    assert s["conflict"] is False
    assert s["remaining_s"] == 40 * 3600


def test_timer_status_conflict_surface():
    l = lease(failsafe_until=1000 + 40 * 3600)
    s = timer_status(l, {"valid": True, "ts": 999999}, 1000)
    assert s["conflict"] is True
    assert s["cas_ok"] is False


# --- _parse_epoch -----------------------------------------------------------

def test_parse_epoch_iso_with_tz():
    from datetime import datetime
    ts = _parse_epoch("2026-08-24T03:00:00+08:00")
    assert ts == int(datetime.fromisoformat("2026-08-24T03:00:00+08:00").timestamp())


def test_parse_epoch_none():
    assert _parse_epoch(None) is None
    assert _parse_epoch("") is None
    assert _parse_epoch("garbage") is None


def test_parse_epoch_utc():
    ts = _parse_epoch("2026-08-24T03:00:00Z")
    assert ts is not None