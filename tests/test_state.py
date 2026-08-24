# -*- coding: utf-8 -*-
"""Unit tests for models (state machine) and state (SQLite repos)."""

import pytest

from autodl_safe.models import (
    Event,
    Job,
    JobState,
    Lease,
    LeaseState,
    Operation,
    OpState,
    Profile,
    now,
    transition,
)
from autodl_safe.state import DB, Events, Jobs, Leases, Operations, Profiles


@pytest.fixture()
def db(tmp_path):
    d = DB(tmp_path / "t.db")
    yield d
    d.close()


# --- models: lease state machine --------------------------------------------

def test_transition_legal_edges():
    transition(LeaseState.ABSENT, LeaseState.STARTING)
    transition(LeaseState.STARTING, LeaseState.ACTIVE)
    transition(LeaseState.ACTIVE, LeaseState.IDLE_GRACE)
    transition(LeaseState.IDLE_GRACE, LeaseState.STOPPING)
    transition(LeaseState.STOPPING, LeaseState.STOPPED)
    transition(LeaseState.STOPPED, LeaseState.STARTING)
    transition(LeaseState.ACTIVE, LeaseState.REVOKED)
    transition(LeaseState.ACTIVE, LeaseState.BLOCKED_IDLE)
    transition(LeaseState.ACTIVE, LeaseState.DEGRADED)


def test_transition_illegal_edges():
    with pytest.raises(ValueError):
        transition(LeaseState.ABSENT, LeaseState.ACTIVE)   # cannot skip STARTING
    with pytest.raises(ValueError):
        transition(LeaseState.REVOKED, LeaseState.ACTIVE)  # revoked is terminal
    with pytest.raises(ValueError):
        transition(LeaseState.STOPPED, LeaseState.STOPPED)  # no self-loop
    with pytest.raises(ValueError):
        transition(LeaseState.STARTING, LeaseState.IDLE_GRACE)


def test_profile_requires_fields():
    with pytest.raises(ValueError):
        Profile(alias="", instance_id="x")
    with pytest.raises(ValueError):
        Profile(alias="q", instance_id="")


def test_job_requires_fields():
    with pytest.raises(ValueError):
        Job(job_id="", instance_id="x", op_id="o")
    with pytest.raises(ValueError):
        Job(job_id="j", instance_id="", op_id="o")


def test_operation_requires_fields():
    with pytest.raises(ValueError):
        Operation(op_id="", kind="start")


# --- state: profiles --------------------------------------------------------

def test_profile_crud(db):
    repo = Profiles(db)
    repo.put(Profile(alias="qikan", instance_id="015c4bb84b-d1e7e35f", mode="gpu"))
    p = repo.get("qikan")
    assert p.instance_id == "015c4bb84b-d1e7e35f"
    assert p.mode == "gpu"
    assert repo.by_instance("015c4bb84b-d1e7e35f").alias == "qikan"
    repo.put(Profile(alias="czsl8", instance_id="801e469571-2bdfd1c3", mode="nocard"))
    assert len(repo.all()) == 2
    repo.remove("qikan")
    assert repo.get("qikan") is None


def test_profile_upsert(db):
    repo = Profiles(db)
    repo.put(Profile(alias="q", instance_id="a", mode="gpu"))
    repo.put(Profile(alias="q", instance_id="b", mode="nocard"))
    assert repo.get("q").instance_id == "b"


# --- state: leases ----------------------------------------------------------

def test_lease_crud_and_active_filter(db):
    repo = Leases(db)
    repo.put(Lease(instance_id="015c4bb84b-d1e7e35f", state=LeaseState.ACTIVE, last_activity_at=now()))
    repo.put(Lease(instance_id="801e469571-2bdfd1c3", state=LeaseState.STOPPED, last_activity_at=now()))
    assert len(repo.active()) == 1
    assert repo.active()[0].instance_id == "015c4bb84b-d1e7e35f"
    lease = repo.get("015c4bb84b-d1e7e35f")
    assert lease.state == LeaseState.ACTIVE
    repo.delete("015c4bb84b-d1e7e35f")
    assert repo.get("015c4bb84b-d1e7e35f") is None


def test_lease_state_persisted_as_enum(db):
    repo = Leases(db)
    repo.put(Lease(instance_id="x", state=LeaseState.BLOCKED_IDLE, remote_state_known=True))
    assert repo.get("x").state == LeaseState.BLOCKED_IDLE
    assert repo.get("x").remote_state_known is True


# --- state: jobs ------------------------------------------------------------

def test_job_crud_and_active_filter(db):
    repo = Jobs(db)
    repo.put(Job(job_id="j1", instance_id="i1", op_id="o1", state=JobState.RUNNING, remote_pid=42))
    repo.put(Job(job_id="j2", instance_id="i1", op_id="o2", state=JobState.SUCCEEDED, exit_code=0))
    assert len(repo.active_for_instance("i1")) == 1
    assert len(repo.for_instance("i1")) == 2
    j = repo.get("j1")
    assert j.remote_pid == 42
    assert j.state == JobState.RUNNING


def test_job_upsert_idempotent(db):
    repo = Jobs(db)
    repo.put(Job(job_id="j1", instance_id="i1", op_id="o1"))
    repo.put(Job(job_id="j1", instance_id="i1", op_id="o1", state=JobState.FAILED, exit_code=1))
    assert repo.get("j1").state == JobState.FAILED
    assert len(repo.for_instance("i1")) == 1  # no duplicate rows


# --- state: operations + events ---------------------------------------------

def test_operation_flow(db):
    repo = Operations(db)
    op = Operation(op_id="op-1", kind="start", instance_id="i1")
    repo.put(op)
    assert repo.get("op-1").state == OpState.PENDING
    repo.set_state("op-1", OpState.DONE, "ok")
    assert repo.get("op-1").state == OpState.DONE


def test_events_audit_trail(db):
    repo = Events(db)
    repo.add(Event(ts=now(), instance_id="i1", kind="power_stop", source="user", before="running", after="stopped", reason="manual"))
    repo.add(Event(ts=now(), instance_id="i1", kind="power_start", source="cli", before="stopped", after="running"))
    assert len(repo.recent("i1")) == 2
    assert repo.recent("i1")[0]["kind"] == "power_start"  # newest first


def test_db_roundtrip_no_secrets_schema(db):
    # schema must not contain any sensitive column
    cols = db.query("PRAGMA table_info(operations)")
    names = {c["name"] for c in cols}
    assert not (names & {"password", "token", "cookie"})
    cols = db.query("PRAGMA table_info(profiles)")
    names = {c["name"] for c in cols}
    assert "password" not in names


def test_wal_mode_enabled(db):
    row = db.query("PRAGMA journal_mode")
    assert row[0]["journal_mode"].lower() == "wal"


def test_concurrent_writers_no_corruption(db):
    import threading
    errors = []

    def worker(n):
        try:
            repo = Profiles(db)
            for i in range(20):
                repo.put(Profile(alias=f"w{n}-{i}", instance_id=f"i{n}-{i}"))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(Profiles(db).all()) == 80