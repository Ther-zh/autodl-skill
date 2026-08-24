"""autodl_safe.jobs — remote job wrapper management.

A job is a remote process group launched through a bash wrapper that owns:
  * process-group leadership (setsid) — killing the group is atomic;
  * PID + start-token files — token protects against PID reuse;
  * stdout.log / stderr.log / exit-code — the remote manifest.

Contract:
  * remote commands MUST run in the foreground through the wrapper;
    nohup/&/tmux/screen inside the command is forbidden (the wrapper IS the
    backgrounding mechanism);
  * a launch is idempotent by op_id: retrying a launch with the same job_id
    must not start a second process group;
  * raw command text never enters SQLite — only remote paths do.
"""

from __future__ import annotations

import base64
import secrets
import time
import uuid
from typing import Any, Callable

from autodl_safe.models import Job, JobState, Operation, OpState, now
from autodl_safe.state import DB, Jobs, Operations
from autodl_safe.ssh import Ssh

WRAPPER_SOURCE = r"""#!/bin/bash
# autodl-safe remote job wrapper (generated)
set -u
JOB_ID="$1"
TOKEN="$2"
CMD_B64="$3"
D="$HOME/.autodl-safe/jobs/$JOB_ID"
mkdir -p "$D"
echo "$$" > "$D/pid"
echo "$TOKEN" > "$D/start-token"
echo "$CMD_B64" | base64 -d > "$D/command"
chmod +x "$D/command"
"$D/command" > "$D/stdout.log" 2> "$D/stderr.log"
echo "$?" > "$D/exit-code"
"""


def generate_job_id() -> str:
    return uuid.uuid4().hex[:12]


def generate_token() -> str:
    return secrets.token_hex(16)


def build_wrapper_install_command(wrapper_b64: str) -> str:
    return (
        "mkdir -p ~/.autodl-safe && "
        f"printf '%s' '{wrapper_b64}' | base64 -d > ~/.autodl-safe/wrapper.sh && "
        "chmod +x ~/.autodl-safe/wrapper.sh"
    )


def build_submit_command(job_id: str, token: str, cmd_b64: str) -> str:
    return (
        "setsid bash ~/.autodl-safe/wrapper.sh "
        f"'{job_id}' '{token}' '{cmd_b64}' </dev/null >/dev/null 2>&1 & echo LAUNCHED=$!"
    )


def build_status_command(job_id: str, token: str) -> str:
    return (
        f"D=$HOME/.autodl-safe/jobs/{job_id}; "
        f'if [ -f "$D/start-token" ] && [ "$(cat "$D/start-token")" = "{token}" ] && '
        f'kill -0 "$(cat "$D/pid")" 2>/dev/null; then echo STATE=RUNNING; '
        'else echo STATE=NOT_RUNNING; fi; '
        f'if [ -f "$D/exit-code" ]; then echo "EXIT=$(cat "$D/exit-code")"; fi'
    )


def build_cancel_command(job_id: str, token: str) -> str:
    return (
        f"D=$HOME/.autodl-safe/jobs/{job_id}; "
        f'if [ -f "$D/start-token" ] && [ "$(cat "$D/start-token")" = "{token}" ]; then '
        f'kill -TERM -"$(cat "$D/pid")" 2>/dev/null; echo SENT_TERM; else echo NO_TARGET; fi'
    )


def build_kill_command(job_id: str, token: str) -> str:
    return (
        f"D=$HOME/.autodl-safe/jobs/{job_id}; "
        f'if [ -f "$D/start-token" ] && [ "$(cat "$D/start-token")" = "{token}" ]; then '
        f'kill -KILL -"$(cat "$D/pid")" 2>/dev/null; echo SENT_KILL; else echo NO_TARGET; fi'
    )


def build_logs_command(job_id: str, tail: int = 200) -> str:
    return (
        f"D=$HOME/.autodl-safe/jobs/{job_id}; "
        f'echo "--- stdout ---"; tail -n {tail} "$D/stdout.log" 2>/dev/null; '
        f'echo "--- stderr ---"; tail -n {tail} "$D/stderr.log" 2>/dev/null'
    )


def parse_status_output(out: str) -> dict[str, Any]:
    """Parse the remote status command output into a structured dict."""
    result: dict[str, Any] = {"state": "unknown"}
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("STATE="):
            result["state"] = line.split("=", 1)[1]
        elif line.startswith("EXIT="):
            try:
                result["exit_code"] = int(line.split("=", 1)[1])
            except ValueError:
                result["exit_code"] = None
    return result


def job_state_from_status(status: dict[str, Any]) -> JobState:
    """Map a remote status dict to a local JobState."""
    if status.get("state") == "RUNNING":
        return JobState.RUNNING
    if "exit_code" in status:
        return JobState.SUCCEEDED if status["exit_code"] == 0 else JobState.FAILED
    return JobState.LOST


class JobManager:
    """Submit / exec / status / logs / cancel against a remote AutoDL instance.

    ssh_factory(instance_id) returns a CONNECTED Ssh (injected for
    testability; the CLI wires it to keyring-based credential resolution).
    """

    def __init__(self, db: DB, ssh_factory: Callable[[str], Ssh]) -> None:
        self.db = db
        self.jobs = Jobs(db)
        self.ops = Operations(db)
        self._ssh_factory = ssh_factory

    # -- submit -----------------------------------------------------------

    def submit(self, instance_id: str, command: list[str], op_id: str | None = None) -> Job:
        """Launch a managed remote job. Idempotent by job/op id."""
        op_id = op_id or generate_job_id()
        existing_op = self.ops.get(op_id)
        if existing_op is not None and existing_op.state == OpState.DONE:
            job = self.jobs.get(op_id)
            if job is not None:
                return job  # already launched once — return the same job
        job_id = op_id  # op id doubles as job id: retry reuses the same identity
        token = generate_token()
        cmd_b64 = base64.b64encode(" ".join(command).encode("utf-8")).decode("ascii")
        wrapper_b64 = base64.b64encode(WRAPPER_SOURCE.encode("utf-8")).decode("ascii")

        self.ops.put(Operation(op_id=job_id, kind="submit", instance_id=instance_id,
                               job_id=job_id, state=OpState.RUNNING))
        self.jobs.put(Job(job_id=job_id, instance_id=instance_id, op_id=op_id,
                          state=JobState.SUBMITTED, token=token))

        ssh = self._ssh_factory(instance_id)
        try:
            code, out, err = ssh.exec_command(build_wrapper_install_command(wrapper_b64), timeout=60)
            if code != 0:
                raise RuntimeError(f"wrapper install failed: {err[:300]}")
            code, out, err = ssh.exec_command(build_submit_command(job_id, token, cmd_b64), timeout=30)
            if code != 0:
                raise RuntimeError(f"submit failed: {err[:300]}")
            pid = self._wait_for_manifest(ssh, job_id, token, timeout_s=20)
        finally:
            ssh.close()

        job = self.jobs.get(job_id)
        job.remote_pid = pid
        job.state = JobState.RUNNING
        job.started_at = now()
        job.log_path = f"~/.autodl-safe/jobs/{job_id}/"
        self.jobs.put(job)
        self.ops.set_state(job_id, OpState.DONE, f"pid={pid}")
        return job

    def _wait_for_manifest(self, ssh: Ssh, job_id: str, token: str, timeout_s: float) -> int:
        deadline = time.time() + timeout_s
        last: dict[str, Any] = {}
        while time.time() < deadline:
            code, out, _ = ssh.exec_command(build_status_command(job_id, token), timeout=20)
            last = parse_status_output(out)
            if last.get("state") == "RUNNING":
                pid_out = ssh.exec_command(
                    f"cat ~/.autodl-safe/jobs/{job_id}/pid 2>/dev/null", timeout=20
                )[1].strip()
                if pid_out.isdigit():
                    return int(pid_out)
            time.sleep(0.5)
        raise RuntimeError(f"job {job_id} did not reach RUNNING; last status: {last}")

    # -- status / reconcile -----------------------------------------------

    def status(self, job_id: str) -> dict[str, Any]:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(f"unknown job: {job_id}")
        ssh = self._ssh_factory(job.instance_id)
        try:
            code, out, err = ssh.exec_command(build_status_command(job_id, job.token), timeout=30)
            if code != 0:
                raise RuntimeError(f"status failed: {err[:200]}")
            return parse_status_output(out)
        finally:
            ssh.close()

    def reconcile(self, job_id: str) -> Job:
        """Refresh local job state from the remote manifest."""
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(f"unknown job: {job_id}")
        status = self.status(job_id)
        new_state = job_state_from_status(status)
        if new_state != job.state:
            job.state = new_state
            job.exit_code = status.get("exit_code")
            if new_state in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED):
                job.finished_at = now()
            self.jobs.put(job)
        return job

    # -- logs -------------------------------------------------------------

    def logs(self, job_id: str, tail: int = 200) -> str:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(f"unknown job: {job_id}")
        ssh = self._ssh_factory(job.instance_id)
        try:
            code, out, err = ssh.exec_command(build_logs_command(job_id, tail), timeout=30)
            if code != 0:
                raise RuntimeError(f"logs failed: {err[:200]}")
            return out
        finally:
            ssh.close()

    # -- cancel -----------------------------------------------------------

    def cancel(self, job_id: str, grace_s: float = 30.0) -> dict[str, Any]:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(f"unknown job: {job_id}")
        token = job.token
        ssh = self._ssh_factory(job.instance_id)
        try:
            code, out, err = ssh.exec_command(build_cancel_command(job_id, token), timeout=30)
            if code != 0:
                raise RuntimeError(f"cancel failed: {err[:200]}")
            deadline = time.time() + grace_s
            while time.time() < deadline:
                status = parse_status_output(
                    ssh.exec_command(build_status_command(job_id, token), timeout=20)[1]
                )
                if "exit_code" in status or status.get("state") == "NOT_RUNNING":
                    job.state = JobState.CANCELLED
                    job.finished_at = now()
                    job.exit_code = status.get("exit_code")
                    self.jobs.put(job)
                    return {"cancelled": True, "exit_code": job.exit_code}
                time.sleep(1.0)
            ssh.exec_command(build_kill_command(job_id, token), timeout=30)
            job.state = JobState.CANCELLED
            job.finished_at = now()
            self.jobs.put(job)
            return {"cancelled": True, "escalated_to_kill": True}
        finally:
            ssh.close()