# -*- coding: utf-8 -*-
"""Unit tests for remote job wrapper: command builders, status parsing, and
integration against a fake SSH remote (no network)."""

import base64

import pytest

from autodl_safe.jobs import (
    JobManager,
    build_cancel_command,
    build_kill_command,
    build_logs_command,
    build_status_command,
    build_submit_command,
    build_wrapper_install_command,
    generate_job_id,
    generate_token,
    job_state_from_status,
    parse_status_output,
)
from autodl_safe.models import JobState
from autodl_safe.state import DB


# --- command builders -------------------------------------------------------

def test_build_wrapper_install():
    cmd = build_wrapper_install_command("QUJDRA==")
    assert "wrapper.sh" in cmd
    assert "QUJDRA==" in cmd
    assert "chmod +x" in cmd


def test_build_submit_command_uses_setsid_foreground_wrapper():
    cmd = build_submit_command("job1", "tok", "Y21k")
    assert cmd.startswith("setsid bash ~/.autodl-safe/wrapper.sh")
    assert "'job1' 'tok' 'Y21k'" in cmd
    assert "nohup" not in cmd


def test_build_status_command_token_guard():
    cmd = build_status_command("job1", "tok123")
    assert '"tok123"' in cmd
    assert "kill -0" in cmd
    assert "EXIT=" in cmd


def test_build_cancel_and_kill_group_signals():
    c = build_cancel_command("job1", "tok")
    k = build_kill_command("job1", "tok")
    assert "kill -TERM -" in c
    assert "kill -KILL -" in k
    assert "cat \"$D/pid\"" in c


def test_build_logs_command():
    cmd = build_logs_command("job1", 50)
    assert "tail -n 50" in cmd
    assert "stdout.log" in cmd
    assert "stderr.log" in cmd


def test_generate_ids():
    assert len(generate_job_id()) == 12
    assert len(generate_token()) == 32


# --- status parsing ---------------------------------------------------------

def test_parse_status_running():
    r = parse_status_output("STATE=RUNNING\n")
    assert r == {"state": "RUNNING"}


def test_parse_status_exit():
    r = parse_status_output("STATE=NOT_RUNNING\nEXIT=0\n")
    assert r["state"] == "NOT_RUNNING"
    assert r["exit_code"] == 0


def test_parse_status_exit_nonzero():
    r = parse_status_output("STATE=NOT_RUNNING\nEXIT=1\n")
    assert r["exit_code"] == 1


def test_parse_status_bad_exit():
    r = parse_status_output("STATE=NOT_RUNNING\nEXIT=abc\n")
    assert r["exit_code"] is None


def test_job_state_mapping():
    assert job_state_from_status({"state": "RUNNING"}) == JobState.RUNNING
    assert job_state_from_status({"state": "NOT_RUNNING", "exit_code": 0}) == JobState.SUCCEEDED
    assert job_state_from_status({"state": "NOT_RUNNING", "exit_code": 3}) == JobState.FAILED
    assert job_state_from_status({"state": "NOT_RUNNING"}) == JobState.LOST


# --- fake-SSH integration ---------------------------------------------------

class FakeRemote:
    """Simulates the remote ~/.autodl-safe filesystem + process group."""

    def __init__(self):
        self.files: dict[str, str] = {}
        self.running = False
        self.pid = 1000
        self.term_sent = False

    def exec_command(self, command: str, timeout: float = 30.0):
        out, err = "", ""
        if "wrapper.sh" in command and "setsid" in command:
            # submit: launch simulated process group
            self.running = True
            self.files["pid"] = str(self.pid)
            self.files["start-token"] = "tok"
            out = "LAUNCHED=12345\n"
            code = 0
        elif "kill -TERM" in command:
            self.term_sent = True
            self.running = False
            self.files["exit-code"] = "143"
            out = "SENT_TERM\n"
            code = 0
        elif "kill -KILL" in command:
            self.running = False
            self.files["exit-code"] = "137"
            out = "SENT_KILL\n"
            code = 0
        elif "STATE=" in command:
            if self.running:
                out = "STATE=RUNNING\n"
            elif "exit-code" in self.files:
                out = f"STATE=NOT_RUNNING\nEXIT={self.files['exit-code']}\n"
            else:
                out = "STATE=NOT_RUNNING\n"
            code = 0
        elif "tail -n" in command:
            out = "--- stdout ---\nhello\n--- stderr ---\n"
            code = 0
        elif "cat" in command and "pid" in command:
            out = self.files.get("pid", "") + "\n"
            code = 0
        else:
            code = 0
        return code, out, err


class FakeSsh:
    def __init__(self, remote: FakeRemote):
        self.remote = remote
        self.closed = False

    def exec_command(self, command: str, timeout: float = 30.0):
        return self.remote.exec_command(command, timeout)

    def close(self):
        self.closed = True


@pytest.fixture()
def env(tmp_path):
    db = DB(tmp_path / "t.db")
    remote = FakeRemote()
    ssh_factory = lambda instance_id: FakeSsh(remote)
    mgr = JobManager(db, ssh_factory)
    yield db, remote, mgr
    db.close()


def test_submit_reaches_running(env):
    db, remote, mgr = env
    job = mgr.submit("i1", ["python", "-c", "print(1)"])
    assert job.state == JobState.RUNNING
    assert job.remote_pid == 1000
    assert remote.running is True


def test_submit_idempotent_by_op_id(env):
    db, remote, mgr = env
    op_id = "fixed-op-1"
    j1 = mgr.submit("i1", ["python", "-c", "print(1)"], op_id=op_id)
    j2 = mgr.submit("i1", ["python", "-c", "print(2)"], op_id=op_id)
    assert j1.job_id == j2.job_id
    assert len(db.query("SELECT * FROM jobs")) == 1  # no double launch


def test_reconcile_success(env):
    db, remote, mgr = env
    job = mgr.submit("i1", ["true"])
    remote.running = False
    remote.files["exit-code"] = "0"
    reconciled = mgr.reconcile(job.job_id)
    assert reconciled.state == JobState.SUCCEEDED
    assert reconciled.exit_code == 0
    assert reconciled.finished_at is not None


def test_reconcile_failed(env):
    db, remote, mgr = env
    job = mgr.submit("i1", ["false"])
    remote.running = False
    remote.files["exit-code"] = "2"
    assert mgr.reconcile(job.job_id).state == JobState.FAILED


def test_reconcile_lost_when_no_exit(env):
    db, remote, mgr = env
    job = mgr.submit("i1", ["cmd"])
    remote.running = False
    remote.files.pop("exit-code", None)
    assert mgr.reconcile(job.job_id).state == JobState.LOST


def test_cancel_term_then_verify(env):
    db, remote, mgr = env
    job = mgr.submit("i1", ["sleep", "100"])
    result = mgr.cancel(job.job_id, grace_s=0.1)
    assert result["cancelled"] is True
    assert db.query("SELECT state FROM jobs")[0]["state"] == "cancelled"


def test_logs(env):
    db, remote, mgr = env
    job = mgr.submit("i1", ["cmd"])
    out = mgr.logs(job.job_id, tail=10)
    assert "hello" in out


def test_status_unknown_job(env):
    db, remote, mgr = env
    with pytest.raises(KeyError):
        mgr.status("nope")


def test_job_token_stored_not_command(env):
    db, remote, mgr = env
    job = mgr.submit("i1", ["python", "secret_script.py", "--secret", "pw123"])
    row = db.query("SELECT * FROM jobs")[0]
    assert row["token"] == job.token
    # raw command text must not be in the DB
    assert "pw123" not in str(row)
    assert "secret_script.py" not in str(row)