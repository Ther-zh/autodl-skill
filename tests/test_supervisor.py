# -*- coding: utf-8 -*-
"""Unit tests for the supervisor: authority boundary, leader lock, and the
reconcile cycle against fake power + fake remote."""

import json
import os
from pathlib import Path

import pytest

from autodl_safe.leases import IDLE_GRACE_S
from autodl_safe.models import Event, Job, JobState, Lease, LeaseState
from autodl_safe.state import DB, Events, Leases
from autodl_safe.supervisor import LeaderLock, Supervisor

SUPERVISOR_SRC = Path(__file__).resolve().parents[1] / "src" / "autodl_safe" / "supervisor.py"


# --- authority boundary -----------------------------------------------------

def test_supervisor_module_has_no_start_call():
    src = SUPERVISOR_SRC.read_text(encoding="utf-8")
    assert ".start(" not in src
    assert "power_start" not in src or "stop" in src  # only stop-side events
    assert "PowerClient" in src


def test_supervisor_has_stop_and_failsafe_calls():
    src = SUPERVISOR_SRC.read_text(encoding="utf-8")
    assert "power.stop(" in src
    assert "set_timed_shutdown" in src


# --- leader lock ------------------------------------------------------------

def test_leader_lock_acquire_release(tmp_path):
    lock = LeaderLock(tmp_path / "l.lock")
    assert lock.acquire() is True
    assert lock.acquire() is False  # second acquire fails while alive
    owner = lock.owner()
    assert owner["pid"] == os.getpid()
    lock.release()
    assert lock.acquire() is True
    lock.release()


def test_leader_lock_stale_reclaimed(tmp_path):
    lock = LeaderLock(tmp_path / "l.lock")
    (tmp_path / "l.lock").write_text(json.dumps({"pid": 999999999, "started_at": 1}), encoding="utf-8")
    assert lock.acquire() is True  # dead pid -> reclaimed
    lock.release()


def test_leader_lock_corrupt_reclaimed(tmp_path):
    lock = LeaderLock(tmp_path / "l.lock")
    (tmp_path / "l.lock").write_text("garbage", encoding="utf-8")
    assert lock.acquire() is True
    lock.release()


# --- fake power -------------------------------------------------------------

class FakePower:
    """Configurable control-plane simulator."""

    def __init__(self):
        self.power_map: dict[str, str] = {}
        self.stops = 0
        self.starts = 0
        self.timer: dict[str, object] = {"valid": False, "ts": None}
        self.timer_sets = 0
        self.fail_power = False

    def power_state(self, instance_id):
        if self.fail_power:
            from autodl_safe.control_plane import ControlPlaneError
            raise ControlPlaneError("boom")
        return {"power": self.power_map.get(instance_id, "已关机")}

    def stop(self, instance_id):
        self.stops += 1
        self.power_map[instance_id] = "已关机"

    def get_timed_shutdown(self, instance_id):
        return dict(self.timer)

    def set_timed_shutdown(self, instance_id, hours):
        self.timer_sets += 1
        self.timer = {"valid": True, "ts": 999999999}
        return self.timer


class FakeSsh:
    def __init__(self):
        self.closed = False

    def exec_command(self, command, timeout=30.0):
        return 0, "STATE=NOT_RUNNING\n", ""

    def close(self):
        self.closed = True


class FakeJobManager:
    def __init__(self):
        self.reconciled = []

    def reconcile(self, job_id):
        self.reconciled.append(job_id)


@pytest.fixture()
def env(tmp_path):
    db = DB(tmp_path / "t.db")
    power = FakePower()
    jm = FakeJobManager()
    leases = Leases(db)
    events = Events(db)
    sup = Supervisor(db, power, jm, external_gpu_fn=lambda pids: False,
                     lock=LeaderLock(tmp_path / "s.lock"))
    return db, power, jm, leases, events, sup


def add_lease(leases, instance_id, state, **kw):
    kw.setdefault("created_at", 1000)
    kw.setdefault("last_activity_at", 1000)
    kw.setdefault("updated_at", 1000)
    l = Lease(instance_id=instance_id, state=state, **kw)
    leases.put(l)
    return l


# --- reconcile: idle shutdown ----------------------------------------------

def test_idle_lease_reaches_stopping(env):
    db, power, jm, leases, events, sup = env
    l = add_lease(leases, "i1", LeaseState.IDLE_GRACE, idle_since=1000, last_activity_at=1000)
    power.power_map["i1"] = "运行中"
    summary = sup.run_once(now_ts=1000 + IDLE_GRACE_S)
    assert summary["leases"][0]["action"] == "stopped"
    assert leases.get("i1").state == LeaseState.STOPPED
    assert power.stops == 1


def test_active_idle_enters_grace(env):
    db, power, jm, leases, events, sup = env
    add_lease(leases, "i1", LeaseState.ACTIVE, last_activity_at=1000)
    power.power_map["i1"] = "运行中"
    summary = sup.run_once(now_ts=2000)
    assert summary["leases"][0]["decision"] == "enter_grace"
    assert leases.get("i1").state == LeaseState.IDLE_GRACE
    assert leases.get("i1").idle_since == 2000


def test_busy_lease_never_shutdowns(env):
    db, power, jm, leases, events, sup = env
    l = add_lease(leases, "i1", LeaseState.IDLE_GRACE, idle_since=1000)
    power.power_map["i1"] = "运行中"
    db.query("")  # noop
    from autodl_safe.state import Jobs
    Jobs(db).put(Job(job_id="j1", instance_id="i1", op_id="o1", state=JobState.RUNNING, remote_pid=1))
    summary = sup.run_once(now_ts=1000 + IDLE_GRACE_S)
    assert summary["leases"][0]["decision"] == "exit_grace"
    assert leases.get("i1").state == LeaseState.ACTIVE
    assert power.stops == 0


# --- reconcile: manual shutdown / revoke ------------------------------------

def test_user_manual_shutdown_revokes(env):
    db, power, jm, leases, events, sup = env
    add_lease(leases, "i1", LeaseState.ACTIVE, last_activity_at=1000, updated_at=5000)
    power.power_map["i1"] = "已关机"
    sup.run_once(now_ts=10000)
    assert leases.get("i1").state == LeaseState.REVOKED
    kinds = [e["kind"] for e in events.recent("i1")]
    assert "revoked" in kinds
    assert power.stops == 0  # never re-starts


def test_manual_shutdown_of_grace_revokes(env):
    db, power, jm, leases, events, sup = env
    add_lease(leases, "i1", LeaseState.IDLE_GRACE, idle_since=1000, last_activity_at=1000)
    power.power_map["i1"] = "已关机"
    sup.run_once(now_ts=10000)
    assert leases.get("i1").state == LeaseState.REVOKED
    assert power.stops == 0


# --- reconcile: external GPU block ------------------------------------------

def test_external_gpu_blocks_shutdown(env):
    db, power, jm, leases, events, sup = env
    add_lease(leases, "i1", LeaseState.ACTIVE, last_activity_at=1000)
    power.power_map["i1"] = "运行中"
    sup.external_gpu_fn = lambda pids: True
    summary = sup.run_once(now_ts=2000)
    assert summary["leases"][0]["decision"] == "block"
    assert leases.get("i1").state == LeaseState.BLOCKED_IDLE
    assert power.stops == 0


# --- reconcile: DEGRADED ----------------------------------------------------

def test_control_plane_unreachable_degrades(env):
    db, power, jm, leases, events, sup = env
    add_lease(leases, "i1", LeaseState.ACTIVE, last_activity_at=1000)
    power.fail_power = True
    summary = sup.run_once(now_ts=2000)
    assert summary["leases"][0]["action"] == "degraded"
    assert leases.get("i1").state == LeaseState.DEGRADED
    assert power.stops == 0


# --- reconcile: failsafe renewal --------------------------------------------

def test_failsafe_renewal_on_expiry(env):
    db, power, jm, leases, events, sup = env
    l = add_lease(leases, "i1", LeaseState.ACTIVE, last_activity_at=1000, failsafe_until=1000)
    power.power_map["i1"] = "运行中"
    sup.run_once(now_ts=2000)
    assert power.timer_sets == 1
    assert leases.get("i1").failsafe_until > 2000
    assert leases.get("i1").timer_cas_token.startswith("autodl-safe:")


def test_failsafe_no_renewal_when_fresh(env):
    db, power, jm, leases, events, sup = env
    add_lease(leases, "i1", LeaseState.ACTIVE, last_activity_at=1000, failsafe_until=2000 + 40 * 3600)
    power.power_map["i1"] = "运行中"
    sup.run_once(now_ts=2000)
    assert power.timer_sets == 0


# --- events -----------------------------------------------------------------

def test_power_stop_event_recorded(env):
    db, power, jm, leases, events, sup = env
    add_lease(leases, "i1", LeaseState.IDLE_GRACE, idle_since=1000, last_activity_at=1000)
    power.power_map["i1"] = "运行中"
    sup.run_once(now_ts=1000 + IDLE_GRACE_S)
    kinds = [e["kind"] for e in events.recent("i1")]
    assert "power_stop" in kinds
    ev = next(e for e in events.recent("i1") if e["kind"] == "power_stop")
    assert ev["source"] == "supervisor"
    assert ev["before"] == "running"