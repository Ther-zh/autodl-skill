# Managed Lifecycle CLI — Implementation Plan (executed)

> Status: complete. 162 tests passing; deployed via post-commit to `~/.cline/skills/autodl`
> and `~/.workbuddy/skills/autodl`; pushed to GitHub `Ther-zh/autodl-skill`.

**Goal:** a CLI that internally owns AutoDL instance start/stop lifecycle management so agents
never attach ad-hoc auto-recovery scripts.

**Architecture:** foreground CLI (START authority) + local supervisor (STOP + failsafe renewal) +
remote setsid job wrapper; Slurm/K8s-style lease + idle reaper + 72h platform failsafe.

**Tech stack:** Python 3.10+, autodlctl, playwright, paramiko, keyring, psutil, SQLite (WAL).

## Global Constraints

- SQLite never stores passwords/cookies/tokens/raw commands; credentials live in the keyring.
- The supervisor module must contain no `start` call (enforced by a test).
- Legacy `scripts/autodl_manager.py` surface must not change (characteristic tests freeze it).
- Tests must be network-free (pre-commit gate); real-machine tests need `AUTODL_E2E=1`.
- All timestamps are UTC epoch seconds.

---

### Task 1: Package skeleton & compatibility layer — DONE

- `pyproject.toml` (src layout, `autodl-safe` + `adl` console scripts, deps: autodlctl/paramiko/keyring/psutil).
- `src/autodl_safe/__init__.py` (version), `src/autodl_safe/cli.py` (entry, later expanded).
- `tests/conftest.py` (src on sys.path), `tests/test_cli_surface.py` — freezes the legacy command
  surface (8 subcommands, write gates `--confirm/--skip-gpu-check/--mode/--reveal-credentials`).

### Task 2: Domain models & SQLite — DONE

- `models.py`: `LeaseState`/`JobState`/`OpState` enums, `Profile`/`Lease`/`Job`/`Operation`/`Event`
  dataclasses, `transition()` state-machine guard, `is_full_container_id`.
- `state.py`: WAL SQLite, `DB`/`Tx` (BEGIN IMMEDIATE), repos `Profiles/Leases/Jobs/Operations/Events`,
  schema v1, no secret columns.
- Tests: CRUD, active filters, idempotent upsert, audit trail, WAL, concurrent writers.

### Task 3: Credentials & SSH — DONE

- `credentials.py`: `CredentialStore` (keyring, service `autodl-safe`), `parse_ssh_command`,
  `fetch_console_credentials` (Playwright clipboard read, only for RUNNING instances).
- `ssh.py`: `Ssh` with key-first auth (auto-generate RSA key, auto-install pubkey),
  password fallback, TOFU via `known_hosts` + custom policy (change → `HostKeyChanged`),
  atomic known-hosts writes, `_read_limited`, `_shq`, sftp put/get.
- Pitfall fixed: paramiko `Ed25519Key.generate` does not exist → RSAKey.generate(2048).

### Task 4: Remote job wrapper — DONE

- `jobs.py`: wrapper script source, command builders (install/submit/status/logs/cancel/kill),
  `parse_status_output`, `job_state_from_status`, `JobManager` (submit/status/reconcile/logs/cancel).
- Idempotency: op id == job id; DONE operation returns the existing job.
- Tests use a fake SSH remote (filesystem + process simulation).

### Task 5: Lease & idle engine — DONE

- `leases.py`: `is_idle`, `decide` (pure), `touch_activity`, `enter_grace`, `apply_decision`,
  `shutdown_eligible`. Two-phase 25-min grace; external-GPU veto; REVOKED terminal.
- Tests: 18 pure decision cases including grace expiry with activity return.

### Task 6: 72h failsafe + control plane — DONE

- `failsafe.py`: `failsafe_deadline`, `needs_renewal`, `renew_target`, `cas_can_cancel`,
  `conflict_detected`, `timer_status`.
- `control_plane.py`: `PowerClient` (legacy subprocess bridge for list/start/stop; Playwright
  get/set/cancel timed shutdown; `_parse_epoch`).

### Task 7: Supervisor — DONE

- `supervisor.py`: `LeaderLock` (O_EXCL, stale reclaim), `Supervisor.run_once` (control-plane
  probe → manual-shutdown REVOKE → idle decide → two-phase stop with verify → failsafe CAS
  renewal → job reconciliation), `spawn_supervisor`/`stop_supervisor`, `python -m autodl_safe.supervisor once|loop`.
- Pitfall fixed: Windows `os.kill(pid, 0)` can hang → `psutil.pid_exists`/`Process`.
- Authority test: module source contains no `.start(`.

### Task 8: Command surface, docs, release — DONE

- `cli.py`: `App` (db/profiles/leases/jobs/cred/power/job_mgr wiring), `ssh_for` (keyring →
  console refresh → DEGRADED), `ensure_running` (CLI-only start authority), all commands,
  legacy dispatch before argparse (REMAINDER cannot consume dash-prefixed args).
- README/SKILL.md updated with the managed channel and safety rules.
- Verification: 162 tests green; `adl lease/supervisor status/balance/host-key/doctor` smoke on
  the real machine; credential scan clean; three deploy copies hash-identical via post-commit.

## Verification commands

```powershell
python -X utf8 -m pytest tests -q     # 162 passed
adl doctor                            # storage_state/keyring/playwright/legacy_adapter/known_hosts
adl lease; adl supervisor status; adl host-key
```

## E2E gate (not in git hook)

Real-machine lifecycle acceptance requires `AUTODL_E2E=1` plus an explicit cheap instance id:
agent-exit job continuation without double-start, job-completion idle shutdown, no shutdown while
jobs active, manual shutdown never auto-restarts (10-min window), wrong password → DEGRADED only,
failsafe write/renew/conflict/own-timer-only cancel, hash-identical deploys, zero credential leaks.