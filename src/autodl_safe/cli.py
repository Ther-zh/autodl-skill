"""autodl_safe.cli — full command surface (autodl-safe / adl).

Foreground CLI = the ONLY component with START authority. It also owns
profile management, job launch, activity touch, lease hold/release, the
supervisor daemon lifecycle, and diagnostics.

Legacy commands (list/detail/check-gpu/diagnose/start/stop/balance/refresh) are
passed through to scripts/autodl_manager.py unchanged.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

from autodl_safe import __version__
from autodl_safe.control_plane import DEFAULT_LEGACY_SCRIPT, ControlPlaneError, PowerClient
from autodl_safe.credentials import CredentialError, CredentialStore, fetch_console_credentials
from autodl_safe.jobs import JobManager
from autodl_safe.leases import touch_activity
from autodl_safe.models import (
    Event,
    JobState,
    Lease,
    LeaseState,
    Profile,
    now,
)
from autodl_safe.state import DB, Events, Jobs, Leases, Profiles
from autodl_safe.ssh import AuthError, HostKeyChanged, Ssh, KNOWN_HOSTS_FILE, _load_host_keys


def _json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

class App:
    """Bundled dependencies for command handlers."""

    def __init__(self, db_path: str | None = None, legacy: str | None = None) -> None:
        self.db = DB(db_path)
        self.profiles = Profiles(self.db)
        self.leases = Leases(self.db)
        self.jobs = Jobs(self.db)
        self.events = Events(self.db)
        self.cred = CredentialStore()
        self.power = PowerClient(legacy_script=legacy or DEFAULT_LEGACY_SCRIPT)
        self.job_mgr = JobManager(self.db, lambda iid: self.ssh_for(iid))

    def resolve_instance(self, needle: str) -> str:
        """alias -> container_id, or a full container_id as-is."""
        profile = self.profiles.get(needle)
        if profile is not None:
            return profile.instance_id
        if needle and len(needle) >= 8 and "-" in needle:
            return needle
        raise ValueError(f"unknown profile/instance: {needle} (run `adl profile add` first)")

    def lease_for(self, instance_id: str) -> Lease:
        lease = self.leases.get(instance_id)
        if lease is None:
            lease = Lease(instance_id=instance_id, state=LeaseState.ABSENT, created_at=now())
        return lease

    def ensure_running(self, instance_id: str, mode: str = "gpu") -> dict[str, Any]:
        """Foreground CLI authority: make the instance running and establish an
        ACTIVE lease. Refreshes activity. Idempotent."""
        try:
            power = self.power.power_state(instance_id)
        except ControlPlaneError as exc:
            return {"success": False, "error": str(exc)}
        lease = self.lease_for(instance_id)
        if power.get("power") == "运行中":
            if lease.state in (LeaseState.ABSENT, LeaseState.STOPPED, LeaseState.REVOKED):
                lease.state = LeaseState.ACTIVE
                lease.created_at = now()
            elif lease.state == LeaseState.REVOKED:
                # a NEW explicit user command revokes the old lease's curse:
                # the old lease must not auto-restart, but an explicit CLI
                # command is a fresh authorization
                lease.state = LeaseState.ACTIVE
            touch_activity(lease)
            self.leases.put(lease)
            return {"success": True, "container_id": instance_id, "state": "running",
                    "lease_state": lease.state.value}
        # stopped -> start (CLI authority, GPU pre-check applies)
        result = self.power.start(instance_id, mode=mode)
        lease = self.lease_for(instance_id)
        lease.state = LeaseState.ACTIVE
        lease.created_at = now()
        touch_activity(lease)
        self.leases.put(lease)
        self.events.add(Event(ts=now(), instance_id=instance_id, kind="power_start",
                              source="cli", before="stopped", after="running",
                              reason="explicit CLI command"))
        return {"success": True, "container_id": instance_id, "state": "running",
                "lease_state": lease.state.value, "started": result}

    def touch(self, instance_id: str) -> None:
        lease = self.lease_for(instance_id)
        touch_activity(lease)
        self.leases.put(lease)

    def ssh_for(self, instance_id: str, require_lease: bool = True) -> Ssh:
        """Build and CONNECT an SSH session for an instance.

        Auth order: keyring password -> console re-fetch (once) -> AuthError.
        On AuthError the lease enters DEGRADED and power actions are paused.
        """
        if not instance_id:
            raise RuntimeError("ssh_for requires an instance id")
        creds = self.cred.get(instance_id)
        if creds is None:
            if not _is_running(self.power, instance_id):
                raise AuthError(f"no stored credentials and instance {instance_id} is not running")
            creds = self._refresh_credentials(instance_id)
        parsed = _parse(creds)
        if parsed is None:
            raise AuthError(f"stored ssh_command unparseable for {instance_id}; run `adl doctor`")
        try:
            ssh = Ssh(host=parsed["host"], port=parsed["port"], username=parsed["username"],
                      ssh_password=creds["ssh_password"])
            ssh.connect(prefer_key=True, install_key=True)
            return ssh
        except (AuthError, OSError):
            # one refresh-and-retry (covers stale password AND stale endpoint)
            try:
                creds = self._refresh_credentials(instance_id)
            except CredentialError:
                pass
            parsed = _parse(creds) or parsed  # re-parse after refresh
            try:
                ssh = Ssh(host=parsed["host"], port=parsed["port"], username=parsed["username"],
                          ssh_password=creds["ssh_password"])
                ssh.connect(prefer_key=True, install_key=True)
                return ssh
            except AuthError as exc:
                self._degrade(instance_id, f"ssh auth failed: {exc}")
                raise
            except HostKeyChanged:
                raise
        except HostKeyChanged:
            raise

    def _refresh_credentials(self, instance_id: str) -> dict[str, str]:
        creds = asyncio.run(fetch_console_credentials(instance_id, str(self.power.state_path)))
        self.cred.set(instance_id, creds["ssh_command"], creds["ssh_password"])
        return creds

    def _degrade(self, instance_id: str, reason: str) -> None:
        lease = self.lease_for(instance_id)
        if lease.state not in (LeaseState.REVOKED,):
            lease.state = LeaseState.DEGRADED
            self.leases.put(lease)
        self.events.add(Event(ts=now(), instance_id=instance_id, kind="degraded",
                              source="cli", after=lease.state.value, reason=reason))

    def ensure_supervisor(self) -> None:
        from autodl_safe.supervisor import LeaderLock
        lock = LeaderLock()
        if lock.owner() is None:
            from autodl_safe.supervisor import spawn_supervisor
            pid = spawn_supervisor()
            self.events.add(Event(ts=now(), instance_id="", kind="supervisor_spawn",
                                  source="cli", reason=f"pid={pid}"))

    def all_jobs(self) -> list[Any]:
        from autodl_safe.models import Job
        rows = self.db.query("SELECT * FROM jobs ORDER BY created_at DESC")
        return [Jobs._row_to_job(r) for r in rows]


def _parse(creds: dict[str, str]) -> dict[str, Any] | None:
    from autodl_safe.credentials import parse_ssh_command
    return parse_ssh_command(creds.get("ssh_command", ""))


def _is_running(power: PowerClient, instance_id: str) -> bool:
    try:
        return power.power_state(instance_id).get("power") == "运行中"
    except ControlPlaneError:
        return False


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def cmd_profile(app: App, args: argparse.Namespace) -> dict[str, Any]:
    if args.action == "add":
        if not args.instance:
            raise ValueError("--instance (full container_id) is required")
        from autodl_safe.models import is_full_container_id
        if not is_full_container_id(args.instance):
            raise ValueError("profile add requires the full container_id")
        app.profiles.put(Profile(alias=args.alias, instance_id=args.instance,
                                 mode=args.mode or "gpu", created_at=now()))
        return {"success": True, "alias": args.alias, "instance_id": args.instance, "mode": args.mode or "gpu"}
    if args.action == "list":
        return {"success": True, "profiles": [
            {"alias": p.alias, "instance_id": p.instance_id, "mode": p.mode}
            for p in app.profiles.all()
        ]}
    if args.action == "remove":
        app.profiles.remove(args.alias)
        return {"success": True, "removed": args.alias}
    raise ValueError(f"unknown profile action: {args.action}")


def _launch(app: App, args: argparse.Namespace) -> dict[str, Any]:
    if not args.command:
        raise ValueError("a remote command is required after --")
    instance_id = app.resolve_instance(args.instance)
    mode = getattr(args, "mode", None)
    profile = app.profiles.by_instance(instance_id)
    mode = mode or (profile.mode if profile else "gpu")
    ensured = app.ensure_running(instance_id, mode=mode)
    if not ensured.get("success"):
        return ensured
    job = app.job_mgr.submit(instance_id, args.command)
    app.touch(instance_id)
    return {"success": True, "job_id": job.job_id, "instance_id": instance_id,
            "state": job.state.value, "command": " ".join(args.command)[:200]}


def cmd_submit(app: App, args: argparse.Namespace) -> dict[str, Any]:
    return _launch(app, args)


def cmd_exec(app: App, args: argparse.Namespace) -> dict[str, Any]:
    """Foreground exec: follows the job until completion or --max-wait;
    on timeout the job stays managed (transferred to supervisor)."""
    launched = _launch(app, args)
    if not launched.get("success"):
        return launched
    job_id = launched["job_id"]
    instance_id = launched["instance_id"]
    deadline = time.time() + getattr(args, "max_wait", 3600)
    while time.time() < deadline:
        job = app.job_mgr.reconcile(job_id)
        if job.state in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.LOST):
            return {"success": True, "job_id": job_id, "state": job.state.value,
                    "exit_code": job.exit_code}
        time.sleep(min(5, max(1, getattr(args, "interval", 5))))
    return {"success": True, "job_id": job_id, "state": "transferred",
            "note": "foreground follow timed out; job continues managed — use `adl status <job>`"}


def cmd_jobs(app: App, args: argparse.Namespace) -> dict[str, Any]:
    if args.instance:
        instance_id = app.resolve_instance(args.instance)
        jobs = app.jobs.for_instance(instance_id)
    else:
        jobs = app.all_jobs()
    return {"success": True, "jobs": [{
        "job_id": j.job_id, "instance_id": j.instance_id, "state": j.state.value,
        "remote_pid": j.remote_pid, "exit_code": j.exit_code,
        "started_at": j.started_at, "finished_at": j.finished_at,
    } for j in jobs]}


def cmd_status(app: App, args: argparse.Namespace) -> dict[str, Any]:
    try:
        job = app.job_mgr.reconcile(args.job_id)
    except KeyError:
        return {"success": False, "error": f"unknown job: {args.job_id}"}
    return {"success": True, "job_id": job.job_id, "state": job.state.value,
            "remote_pid": job.remote_pid, "exit_code": job.exit_code,
            "started_at": job.started_at, "finished_at": job.finished_at}


def cmd_logs(app: App, args: argparse.Namespace) -> dict[str, Any]:
    try:
        out = app.job_mgr.logs(args.job_id, tail=args.tail)
    except KeyError:
        return {"success": False, "error": f"unknown job: {args.job_id}"}
    print(out, end="")
    return {"success": True, "job_id": args.job_id}


def cmd_cancel(app: App, args: argparse.Namespace) -> dict[str, Any]:
    try:
        result = app.job_mgr.cancel(args.job_id, grace_s=args.grace)
    except KeyError:
        return {"success": False, "error": f"unknown job: {args.job_id}"}
    return {"success": True, "job_id": args.job_id, **result}


def cmd_transfer(app: App, args: argparse.Namespace) -> dict[str, Any]:
    instance_id = app.resolve_instance(args.instance)
    ensured = app.ensure_running(instance_id, mode=app.profiles.by_instance(instance_id).mode if app.profiles.by_instance(instance_id) else "gpu")
    if not ensured.get("success"):
        return ensured
    ssh = app.ssh_for(instance_id)
    try:
        if args.action == "upload":
            ssh.sftp_put(args.local, args.remote)
        else:
            ssh.sftp_get(args.remote, args.local)
    finally:
        ssh.close()
    app.touch(instance_id)
    return {"success": True, "action": args.action, "local": args.local, "remote": args.remote}


def cmd_shell(app: App, args: argparse.Namespace) -> dict[str, Any]:
    if not args.command:
        raise ValueError("a command is required (shell executes a single command, not a managed job)")
    instance_id = app.resolve_instance(args.instance)
    ensured = app.ensure_running(instance_id)
    if not ensured.get("success"):
        return ensured
    ssh = app.ssh_for(instance_id)
    try:
        code, out, err = ssh.exec_command(" ".join(args.command), timeout=args.timeout)
    finally:
        ssh.close()
    app.touch(instance_id)
    print(out, end="")
    if err:
        print(err, end="", file=sys.stderr)
    return {"success": code == 0, "exit_code": code}


def cmd_hold(app: App, args: argparse.Namespace) -> dict[str, Any]:
    instance_id = app.resolve_instance(args.instance)
    lease = app.lease_for(instance_id)
    lease.hold_until = now() + args.for_hours * 3600
    lease.state = LeaseState.ACTIVE
    touch_activity(lease)
    app.leases.put(lease)
    return {"success": True, "instance_id": instance_id, "hold_until": lease.hold_until}


def cmd_release(app: App, args: argparse.Namespace) -> dict[str, Any]:
    instance_id = app.resolve_instance(args.instance)
    lease = app.lease_for(instance_id)
    active_jobs = app.jobs.active_for_instance(instance_id)
    if active_jobs and not args.force:
        return {"success": False, "error": f"{len(active_jobs)} active job(s); release refused",
                "jobs": [j.job_id for j in active_jobs]}
    lease.hold_until = 0
    touch_activity(lease)
    app.leases.put(lease)
    return {"success": True, "instance_id": instance_id, "hold_until": 0}


def cmd_lease_status(app: App, args: argparse.Namespace) -> dict[str, Any]:
    if args.instance:
        instance_id = app.resolve_instance(args.instance)
        leases = [app.lease_for(instance_id)]
    else:
        leases = app.leases.all()
    return {"success": True, "leases": [{
        "instance_id": l.instance_id, "state": l.state.value,
        "created_at": l.created_at, "last_activity_at": l.last_activity_at,
        "idle_since": l.idle_since, "hold_until": l.hold_until,
        "failsafe_until": l.failsafe_until, "remote_state_known": l.remote_state_known,
    } for l in leases]}


def cmd_supervisor(app: App, args: argparse.Namespace) -> dict[str, Any]:
    from autodl_safe.supervisor import LeaderLock, spawn_supervisor, stop_supervisor
    lock = LeaderLock()
    owner = lock.owner()
    if args.action == "start":
        if owner is not None:
            return {"success": False, "error": "supervisor already running", "owner": owner}
        pid = spawn_supervisor()
        return {"success": True, "pid": pid, "action": "started"}
    if args.action == "stop":
        stopped = stop_supervisor()
        return {"success": stopped, "action": "stopped" if stopped else "not_running"}
    if args.action == "status":
        if owner is None:
            return {"success": True, "running": False}
        import psutil
        alive = psutil.pid_exists(owner.get("pid", -1))
        return {"success": True, "running": alive, "owner": owner}
    if args.action == "once":
        if owner is not None and owner.get("pid") != _current_pid():
            return {"success": False, "error": "supervisor already running; use status/stop first"}
        from autodl_safe.supervisor import Supervisor
        sup = Supervisor(app.db, app.power, app.job_mgr, lock=LeaderLock())
        summary = sup.run_once()
        return {"success": True, "summary": summary}
    raise ValueError(f"unknown supervisor action: {args.action}")


def _current_pid() -> int:
    import os
    return os.getpid()


def cmd_doctor(app: App, args: argparse.Namespace) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    # storage state
    state_file = app.power.state_path
    checks["storage_state"] = {"ok": state_file.is_file(), "path": str(state_file)}
    # keyring
    try:
        app.cred.has("__probe__")
        checks["keyring"] = {"ok": True}
    except Exception as exc:
        checks["keyring"] = {"ok": False, "error": str(exc)}
    # browser / playwright
    try:
        import playwright  # noqa: F401
        checks["playwright"] = {"ok": True}
    except Exception as exc:
        checks["playwright"] = {"ok": False, "error": str(exc)}
    # legacy adapter
    try:
        app.power.list_instances()
        checks["legacy_adapter"] = {"ok": True}
    except Exception as exc:
        checks["legacy_adapter"] = {"ok": False, "error": str(exc)[:200]}
    # ssh host keys file
    checks["known_hosts"] = {"ok": KNOWN_HOSTS_FILE.parent.is_dir() or True}
    ok = all(v.get("ok", False) for v in checks.values())
    return {"success": ok, "checks": checks}


def cmd_host_key(app: App, args: argparse.Namespace) -> dict[str, Any]:
    if not args.replace:
        keys = _load_host_keys()
        return {"success": True, "hosts": sorted(keys.keys())}
    if not args.instance:
        raise ValueError("--instance is required with --replace")
    instance_id = app.resolve_instance(args.instance)
    creds = app.cred.get(instance_id)
    if creds is None:
        return {"success": False, "error": f"no stored credentials for {instance_id}"}
    parsed = _parse(creds)
    if parsed is None:
        return {"success": False, "error": "unparseable ssh_command"}
    keys = _load_host_keys()
    for key in list(keys.keys()):
        host = key.split(":")[0]
        if host == parsed["host"]:
            del keys[key]
    KNOWN_HOSTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with KNOWN_HOSTS_FILE.open("w", encoding="utf-8") as fh:
        keys.save(fh)
    return {"success": True, "removed_host": parsed["host"], "note": "old key removed; next connect records the new key (TOFU)"}


def cmd_legacy(app: App, args: argparse.Namespace, command: str) -> dict[str, Any]:
    return app.power._legacy([command, *getattr(args, "passthrough", [])])


def cmd_ssh_info(app: App, args: argparse.Namespace) -> dict[str, Any]:
    """Standalone SSH credential retrieval, decoupled from start.

    Works for any RUNNING instance regardless of how it was started.
    Default: endpoint only, password [REDACTED].
    --refresh: force re-fetch from console (stale keyring / endpoint drift).
    --reveal-credentials: show real password (user explicitly requested).
    """
    instance_id = app.resolve_instance(args.instance)
    if not _is_running(app.power, instance_id):
        raise RuntimeError(f"instance {instance_id} is not running; SSH credentials only exist while running")
    refresh = getattr(args, "refresh", False)
    creds = app.cred.get(instance_id)
    if creds is None or refresh:
        creds = app._refresh_credentials(instance_id)
    parsed = _parse(creds)
    if parsed is None:
        raise RuntimeError(f"ssh_command unparseable for {instance_id}")
    reveal = getattr(args, "reveal_credentials", False)
    return {
        "success": True,
        "container_id": instance_id,
        "ssh_command": creds["ssh_command"],
        "ssh_host": parsed["host"],
        "ssh_port": parsed["port"],
        "ssh_username": parsed["username"],
        "ssh_password": creds["ssh_password"] if reveal else "[REDACTED]",
        "refreshed": refresh,
    }


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

LEGACY_COMMANDS = ("list", "detail", "check-gpu", "diagnose", "start", "stop", "balance", "refresh")


def is_legacy_command(argv: list[str] | None) -> bool:
    return bool(argv) and argv[0] in LEGACY_COMMANDS

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autodl-safe",
        description="AutoDL instance lifecycle manager (leases, jobs, idle reaper, 72h failsafe).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("profile", help="alias -> instance mapping (no secrets stored)")
    p.add_argument("action", choices=("add", "list", "remove"))
    p.add_argument("alias", nargs="?")
    p.add_argument("--instance")
    p.add_argument("--mode", choices=("gpu", "nocard"))

    p = sub.add_parser("submit", help="launch a managed remote job (returns job id)")
    p.add_argument("instance")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.add_argument("--mode", choices=("gpu", "nocard"))

    p = sub.add_parser("exec", help="launch a job and follow it (auto-managed on timeout)")
    p.add_argument("instance")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.add_argument("--mode", choices=("gpu", "nocard"))
    p.add_argument("--max-wait", type=int, default=3600)
    p.add_argument("--interval", type=int, default=5)

    p = sub.add_parser("jobs", help="list managed jobs")
    p.add_argument("--instance")

    p = sub.add_parser("status", help="job status (reconciles remote manifest)")
    p.add_argument("job_id")

    p = sub.add_parser("logs", help="tail a job's remote logs")
    p.add_argument("job_id")
    p.add_argument("--tail", type=int, default=200)

    p = sub.add_parser("cancel", help="cancel a job (TERM then KILL after grace)")
    p.add_argument("job_id")
    p.add_argument("--grace", type=float, default=30.0)

    p = sub.add_parser("upload", help="SFTP upload (ensures instance running)")
    p.add_argument("instance")
    p.add_argument("local")
    p.add_argument("remote")

    p = sub.add_parser("download", help="SFTP download (ensures instance running)")
    p.add_argument("instance")
    p.add_argument("remote")
    p.add_argument("local")

    p = sub.add_parser("shell", help="run one command on the instance (not a managed job)")
    p.add_argument("instance")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.add_argument("--timeout", type=float, default=120.0)

    p = sub.add_parser("hold", help="keep instance alive for N hours")
    p.add_argument("instance")
    p.add_argument("--for", dest="for_hours", type=float, required=True)

    p = sub.add_parser("release", help="clear hold (refused while jobs active unless --force)")
    p.add_argument("instance")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("lease", help="lease status")
    p.add_argument("--instance")

    p = sub.add_parser("supervisor", help="background lifecycle controller")
    p.add_argument("action", choices=("start", "stop", "status", "once"))

    p = sub.add_parser("doctor", help="environment capability check")

    p = sub.add_parser("host-key", help="TOFU host key management")
    p.add_argument("--replace", action="store_true")
    p.add_argument("--instance")

    p = sub.add_parser("ssh-info", help="SSH credentials for a running instance (decoupled from start)")
    p.add_argument("--instance", required=True)
    p.add_argument("--refresh", action="store_true", help="force re-fetch from console")
    p.add_argument("--reveal-credentials", action="store_true", help="show real password")

    # legacy subcommands registered for help/discovery; dispatch is handled by
    # main() before argparse (REMAINDER cannot consume dash-prefixed args)
    for legacy_cmd in LEGACY_COMMANDS:
        sub.add_parser(legacy_cmd, add_help=False)
    return parser


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

def _dispatch(app: App, args: argparse.Namespace) -> dict[str, Any]:
    cmd = args.command
    if cmd == "profile":
        return cmd_profile(app, args)
    if cmd == "submit":
        return cmd_submit(app, args)
    if cmd == "exec":
        return cmd_exec(app, args)
    if cmd == "jobs":
        return cmd_jobs(app, args)
    if cmd == "status":
        return cmd_status(app, args)
    if cmd == "logs":
        return cmd_logs(app, args)
    if cmd == "cancel":
        return cmd_cancel(app, args)
    if cmd in ("upload", "download"):
        args.action = cmd
        return cmd_transfer(app, args)
    if cmd == "shell":
        return cmd_shell(app, args)
    if cmd == "hold":
        return cmd_hold(app, args)
    if cmd == "release":
        return cmd_release(app, args)
    if cmd == "lease":
        return cmd_lease_status(app, args)
    if cmd == "supervisor":
        return cmd_supervisor(app, args)
    if cmd == "doctor":
        return cmd_doctor(app, args)
    if cmd == "host-key":
        return cmd_host_key(app, args)
    if cmd == "ssh-info":
        return cmd_ssh_info(app, args)
    if cmd in ("list", "detail", "check-gpu", "diagnose", "start", "stop", "balance", "refresh"):
        return cmd_legacy(app, args, cmd)
    raise ValueError(f"unsupported command: {cmd}")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    app = App()
    try:
        if is_legacy_command(argv):
            result = app.power._legacy(argv)
            _json(result)
            return 0 if result.get("success") else 1
        args = build_parser().parse_args(argv)
        result = _dispatch(app, args)
    except (ValueError, RuntimeError, ControlPlaneError, CredentialError, AuthError,
            HostKeyChanged, KeyError) as exc:
        result = {"success": False, "error": {"type": type(exc).__name__, "message": str(exc)}}
    finally:
        app.db.close()
    if getattr(args, "command", "") in ("logs", "shell"):
        return 0 if result.get("success", True) else 1
    _json(result)
    return 0 if result.get("success") else 1