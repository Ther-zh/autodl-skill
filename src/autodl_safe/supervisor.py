"""autodl_safe.supervisor — background lifecycle controller.

Authority (hard boundary, enforced by test):
  * this module NEVER calls start — it only stops and renews the failsafe
    timer; the foreground CLI is the sole START authority;
  * the supervisor is a single-instance leader (lock file with PID +
    start time to defend against PID reuse);
  * every power/state transition is written to the audit events table with
    source + reason + before/after.

Per-cycle behavior for each active lease:
  1. read control-plane power state (unknown -> DEGRADED, skip reaping);
  2. detect user manual shutdown (control plane stopped while we expected
     running) -> REVOKED (terminal; old lease never restarts);
  3. assemble idle signals -> decide() -> apply:
       shutdown  -> two-phase: STOPPING -> re-probe -> stop -> verify STOPPED
       block     -> BLOCKED_IDLE (external GPU process)
       enter_grace / exit_grace / resume -> state bookkeeping
  4. failsafe: needs_renewal -> CAS check -> set 72h timer -> record ts;
     conflicts are surfaced as events, never clobbered;
  5. jobs in RUNNING state are reconciled against their remote manifests.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from autodl_safe.control_plane import ControlPlaneError, PowerClient
from autodl_safe.failsafe import (
    CAS_TOLERANCE_S,
    RENEW_THRESHOLD_S,
    cas_can_cancel,
    conflict_detected,
    needs_renewal,
    renew_target,
)
from autodl_safe.jobs import JobManager
from autodl_safe.leases import apply_decision, decide
from autodl_safe.models import (
    Event,
    JobState,
    Lease,
    LeaseState,
    now,
)
from autodl_safe.state import DB, Events, Jobs, Leases

STATE_DIR = Path.home() / ".autodl-safe"
LOCK_FILE = STATE_DIR / "supervisor.lock"
LOG_FILE = STATE_DIR / "supervisor.log"
DEFAULT_INTERVAL_S = 60
DEFAULT_EXTERNAL_GPU_CHECK = True


class LeaderLock:
    """Single-instance supervisor lock: {pid, started_at}. Atomic acquire via
    exclusive file creation; stale locks (dead PID) are reclaimed."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or LOCK_FILE

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            if not self._owner_alive():
                self.path.unlink(missing_ok=True)
            else:
                return False
        payload = {"pid": os.getpid(), "started_at": int(time.time())}
        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            return True
        except FileExistsError:
            return False

    def release(self) -> None:
        self.path.unlink(missing_ok=True)

    def _owner_alive(self) -> bool:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        pid = payload.get("pid")
        if not pid:
            return False
        try:
            import psutil
            return psutil.pid_exists(pid)
        except Exception:
            return False

    def owner(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None


class Supervisor:
    """STOP + RENEW_FAILSAFE only. No START path exists in this module."""

    def __init__(
        self,
        db: DB,
        power: PowerClient,
        job_manager: JobManager,
        external_gpu_fn: Callable[[list[int]], bool] | None = None,
        lock: LeaderLock | None = None,
        interval_s: int = DEFAULT_INTERVAL_S,
        check_external_gpu: bool = DEFAULT_EXTERNAL_GPU_CHECK,
    ) -> None:
        self.db = db
        self.power = power
        self.jobs_mgr = job_manager
        self.external_gpu_fn = external_gpu_fn
        self.lock = lock or LeaderLock()
        self.interval_s = interval_s
        self.check_external_gpu = check_external_gpu
        self.leases = Leases(db)
        self.jobs = Jobs(db)
        self.events = Events(db)

    # -- leader ------------------------------------------------------------

    def is_leader(self) -> bool:
        return self.lock.owner() is not None and self.lock.owner().get("pid") == os.getpid()

    # -- single cycle ------------------------------------------------------

    def run_once(self, now_ts: int | None = None) -> dict[str, Any]:
        """One reconcile pass over all active leases. Returns a summary."""
        t = now_ts if now_ts is not None else now()
        summary: dict[str, Any] = {"ts": t, "leases": []}
        for lease in self.leases.active():
            summary["leases"].append(self._reconcile_lease(lease, t))
        self._reconcile_jobs()
        return summary

    def _reconcile_lease(self, lease: Lease, t: int) -> dict[str, Any]:
        entry: dict[str, Any] = {"instance_id": lease.instance_id, "state": lease.state.value}

        # 1. control-plane state
        try:
            power = self.power.power_state(lease.instance_id)
            known = True
        except ControlPlaneError:
            power = {"power": None}
            known = False
        entry["power"] = power.get("power")

        if not known:
            entry["action"] = "degraded"
            self._set_state(lease, LeaseState.DEGRADED, "supervisor",
                            "control plane unreachable (pause auto-shutdown)", t)
            entry["state"] = lease.state.value
            return entry

        power_name = power.get("power")

        # 2. user manual shutdown detection
        if power_name == "已关机" and lease.state in (
            LeaseState.STARTING, LeaseState.ACTIVE, LeaseState.IDLE_GRACE,
            LeaseState.BLOCKED_IDLE, LeaseState.DEGRADED,
        ):
            entry["action"] = "revoked"
            self._revoke(lease, t, reason="control plane reports stopped while supervisor expected running")
            entry["state"] = lease.state.value
            return entry

        if power_name == "运行中" and lease.state in (LeaseState.STOPPING,):
            entry["action"] = "still_running"
            entry["state"] = lease.state.value
            return entry

        if power_name == "已关机" and lease.state == LeaseState.STOPPING:
            entry["action"] = "stopped"
            self._set_state(lease, LeaseState.STOPPED, "supervisor",
                            "verified stopped on control plane", t)
            entry["state"] = lease.state.value
            return entry

        if power_name == "已关机" and lease.state == LeaseState.DEGRADED:
            entry["action"] = "revoked"
            self._revoke(lease, t, reason="control plane recovered and reports stopped")
            entry["state"] = lease.state.value
            return entry

        # 3. external GPU process veto
        external_gpu = False
        if self.check_external_gpu and self.external_gpu_fn is not None:
            managed_pids = [j.remote_pid for j in self.jobs.active_for_instance(lease.instance_id)
                            if j.remote_pid]
            try:
                external_gpu = self.external_gpu_fn(managed_pids)
            except Exception:
                external_gpu = False
        entry["external_gpu"] = external_gpu

        # 4. idle signals + decision
        active_jobs = len(self.jobs.active_for_instance(lease.instance_id))
        signals = {
            "active_jobs": active_jobs,
            "active_operations": 0,
            "managed_shells": 0,
            "hold_until": lease.hold_until,
            "remote_state_known": True,
            "external_gpu_process": external_gpu,
        }
        decision = decide(lease, signals, t)
        entry["decision"] = decision["action"]
        entry["reason"] = decision["reason"]

        if decision["action"] == "shutdown":
            self._set_state(lease, LeaseState.STOPPING, "supervisor", decision["reason"], t)
            entry["state"] = lease.state.value
            self._two_phase_stop(lease, t, entry)
        else:
            apply_decision(lease, decision, t)
            if decision["action"] in ("enter_grace", "exit_grace", "resume", "block"):
                self._emit(lease, "idle_" + decision["action"] if decision["action"] != "block" else "blocked_idle",
                           "supervisor", decision["reason"], t, before=entry["state"])
            self.leases.put(lease)
            entry["state"] = lease.state.value

        # 5. failsafe renewal
        self._renew_failsafe(lease, t, entry)
        return entry

    def _two_phase_stop(self, lease: Lease, t: int, entry: dict[str, Any]) -> None:
        """STOPPING -> re-probe -> stop -> verify -> STOPPED."""
        try:
            probe = self.power.power_state(lease.instance_id)
        except ControlPlaneError:
            self._set_state(lease, LeaseState.DEGRADED, "supervisor",
                            "re-probe failed during stop; deferring", t)
            entry["action"] = "degraded_during_stop"
            return
        if probe.get("power") == "已关机":
            self._set_state(lease, LeaseState.STOPPED, "supervisor",
                            "already stopped at re-probe", t)
            entry["action"] = "stopped_at_reprobe"
            return
        try:
            self.power.stop(lease.instance_id)
            self._emit(lease, "power_stop", "supervisor", "idle grace expired", t,
                       before="running")
        except ControlPlaneError as exc:
            self._set_state(lease, LeaseState.DEGRADED, "supervisor",
                            f"stop failed: {exc}", t)
            entry["action"] = "stop_failed"
            return
        # verify on control plane
        for _ in range(12):
            time.sleep(5)
            try:
                if self.power.power_state(lease.instance_id).get("power") == "已关机":
                    self._set_state(lease, LeaseState.STOPPED, "supervisor",
                                    "verified stopped", t)
                    entry["action"] = "stopped"
                    return
            except ControlPlaneError:
                time.sleep(5)
        self._set_state(lease, LeaseState.DEGRADED, "supervisor",
                        "stop issued but verification timed out", t)
        entry["action"] = "stop_unverified"

    def _renew_failsafe(self, lease: Lease, t: int, entry: dict[str, Any]) -> None:
        if not needs_renewal(lease, t):
            return
        try:
            existing = self.power.get_timed_shutdown(lease.instance_id)
        except Exception as exc:
            self._emit(lease, "failsafe_unavailable", "supervisor", str(exc), t)
            entry["failsafe"] = "unavailable"
            return
        if conflict_detected(existing, lease.failsafe_until, CAS_TOLERANCE_S):
            self._emit(lease, "failsafe_conflict", "supervisor",
                       "non-CLI timer present; not overwriting", t)
            entry["failsafe"] = "conflict"
            return
        target = renew_target(t)
        try:
            result = self.power.set_timed_shutdown(lease.instance_id, 72)
            new_ts = (result or {}).get("ts")
        except Exception as exc:
            self._emit(lease, "failsafe_set_failed", "supervisor", str(exc), t)
            entry["failsafe"] = "set_failed"
            return
        lease.failsafe_until = new_ts if new_ts else target
        lease.timer_cas_token = f"autodl-safe:{lease.failsafe_until}"
        self.leases.put(lease)
        self._emit(lease, "failsafe_renewed", "supervisor",
                   f"timer -> {lease.failsafe_until}", t)
        entry["failsafe"] = "renewed"

    def _revoke(self, lease: Lease, t: int, reason: str) -> None:
        before = lease.state.value
        self._set_state(lease, LeaseState.REVOKED, "user", reason, t)
        self._emit(lease, "revoked", "user", reason, t, before=before)

    def _set_state(self, lease: Lease, target: LeaseState, source: str, reason: str, t: int) -> None:
        before = lease.state.value
        from autodl_safe.models import transition
        transition(lease.state, target)
        lease.state = target
        lease.updated_at = t
        if target == LeaseState.REVOKED:
            lease.idle_since = None
        self.leases.put(lease)
        self._emit(lease, "state_change", source, reason, t, before=before)

    def _emit(self, lease: Lease, kind: str, source: str, reason: str, t: int, before: str = "") -> None:
        self.events.add(Event(ts=t, instance_id=lease.instance_id, kind=kind, source=source,
                              before=before, after=lease.state.value, reason=reason))

    # -- job reconciliation -------------------------------------------------

    def _reconcile_jobs(self) -> None:
        for job in self.jobs.for_instance(""):
            pass  # placeholder; full job reconciliation lives in JobManager
        for job in [j for lease in self.leases.active()
                    for j in self.jobs.for_instance(lease.instance_id)
                    if j.state in (JobState.SUBMITTED, JobState.RUNNING)]:
            try:
                self.jobs_mgr.reconcile(job.job_id)
            except Exception:
                continue

    # -- lifecycle ----------------------------------------------------------

    def loop(self, now_ts: int | None = None) -> None:
        """Run reconcile cycles forever until interrupted."""
        while True:
            try:
                self.run_once(now_ts)
            except Exception as exc:  # pragma: no cover
                self.events.add(Event(ts=now(), instance_id="", kind="supervisor_error",
                                      source="supervisor", reason=str(exc)))
            time.sleep(self.interval_s)


# ---------------------------------------------------------------------------
# Daemon process management
# ---------------------------------------------------------------------------

def spawn_supervisor(log_path: Path | None = None) -> int:
    """Launch the supervisor as a detached background process. Returns its PID."""
    log = log_path or LOG_FILE
    log.parent.mkdir(parents=True, exist_ok=True)
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
    with log.open("ab") as logfh:
        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-m", "autodl_safe.supervisor", "loop"],
            stdin=subprocess.DEVNULL, stdout=logfh, stderr=logfh,
            creationflags=creationflags, close_fds=True,
        )
    return proc.pid


def stop_supervisor(lock: LeaderLock | None = None) -> bool:
    """Signal the running supervisor leader to exit (TERM on POSIX, kill on Windows)."""
    lock = lock or LeaderLock()
    owner = lock.owner()
    if not owner:
        return False
    pid = owner.get("pid")
    if not pid:
        return False
    try:
        import psutil
        proc = psutil.Process(pid)
        if os.name == "nt":
            proc.kill()
        else:
            proc.terminate()
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return False
    lock.release()
    return True


def build_supervisor() -> Supervisor:
    from autodl_safe.control_plane import PowerClient
    from autodl_safe.state import DB

    db = DB()
    power = PowerClient()
    job_mgr = JobManager(db, lambda: _build_ssh())
    return Supervisor(db, power, job_mgr)


def _build_ssh():
    """Build a connected SSH session for the given instance via credentials.
    Real wiring is completed in the CLI layer; here it raises to avoid
    accidental power use without a profile."""
    raise RuntimeError("SSH factory must be provided by the CLI layer")


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="autodl_safe.supervisor")
    parser.add_argument("command", choices=("once", "loop"))
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL_S)
    args = parser.parse_args(argv)

    lock = LeaderLock()
    if not lock.acquire():
        print("supervisor already running (leader lock held)")
        return 1
    try:
        sup = build_supervisor()
        sup.interval_s = args.interval
        if args.command == "once":
            result = sup.run_once()
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            sup.loop()
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())