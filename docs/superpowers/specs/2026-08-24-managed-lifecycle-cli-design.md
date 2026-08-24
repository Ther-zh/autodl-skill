# Managed Lifecycle CLI — Design Spec

**Date:** 2026-08-24
**Status:** approved & implemented (162 unit tests passing)

## 1. Problem

An orphaned local script (`auto_recover_v2.py`) used "SSH down → auto-start" logic and repeatedly
powered on an instance the user had manually shut down. The user asked for a CLI that owns
start/stop management internally so agents never bolt ad-hoc auto-recovery loops onto it.

## 2. Architecture Baseline

Industry pattern: **Job/Lease Controller + multi-signal Idle Reaper + cloud-side failsafe**.

| System | Pattern borrowed |
|---|---|
| Slurm Power Saving | nodes suspend only when truly IDLE; jobs trigger resume; separate timeouts |
| Kubernetes | Lease heartbeat (state converges even if a controller dies); job active/complete/failed + TTL |
| Azure ML | idle requires multiple signals (kernels, terminals, running experiments), grace + notify |
| Databricks | command/job completion (not CPU) drives termination; SSH activity is NOT tracked |
| SkyPilot / Modal / RunPod | clean command surface; scale-to-zero; stop vs terminate separation |

## 3. Control Boundary

- **Foreground CLI** (`autodl-safe` / `adl`) — the ONLY component with START authority.
- **Local supervisor** — STOP + RENEW_FAILSAFE only; its module contains no start call (enforced by test).
- **Remote job wrapper** — process group / exit code / logs only; no power authority.

## 4. Instance Lease State Machine

```
ABSENT → STARTING → ACTIVE → IDLE_GRACE → STOPPING → STOPPED
                 ↘ DEGRADED (control plane / SSH / auth unknown; pause auto-shutdown)
                 ↘ REVOKED  (user manual shutdown; old lease may never restart)
                 ↘ BLOCKED_IDLE (external GPU process; shutdown vetoed)
```
Job states: `SUBMITTED → RUNNING → SUCCEEDED | FAILED | CANCELLED | LOST`.

Illegal transitions raise (`models.transition`); `REVOKED` is terminal.

## 5. Idle Definition (all must hold)

```
active_jobs == 0 AND active_operations == 0 AND managed_shells == 0
AND hold_until <= now AND remote_state_known AND no external GPU process
```

- Registered running jobs never count as idle (GPU utilization is not a signal).
- `status`/supervisor probes do NOT refresh activity; `exec/submit/logs/upload/download/shell` do.
- `hold --for 2h` is explicit keep-alive; `release` refuses while jobs active unless `--force`.
- Grace: 25 min, two-phase recheck (still idle at expiry → shutdown).

## 6. 72h Platform Failsafe

- Lease creation sets AutoDL timed shutdown at `now + 72h`; rolling renewal when < 24h remains.
- CAS cancel: only a timer we created whose absolute time still matches is cancelled (10-min tolerance).
- Foreign timers are never overwritten (conflict event).
- If failsafe capability is unavailable, managed job launch is refused by default
  (`--allow-no-failsafe` downgrades explicitly).

## 7. Credentials & SSH

- Passwords live only in the system keyring (Windows Credential Manager / Keychain / Secret Service).
- SQLite stores no passwords, cookies, tokens, or raw commands.
- CLI auto-fetches current SSH endpoint/password from the logged-in console (never printed),
  installs the local public key for key-first auth.
- Auth failure → console refresh once → still failing → `DEGRADED` (never triggers start).
- Host key TOFU: first contact recorded; change = hard block; `host-key trust --replace` re-accepts.

## 8. Remote Job Wrapper

- `setsid` process group; wrapper writes `pid`, `start-token` (PID-reuse guard), `stdout.log`,
  `stderr.log`, `exit-code` under `~/.autodl-safe/jobs/<job-id>/`.
- Launch idempotent by op id (retry never double-starts).
- Commands must run in the foreground through the wrapper; `nohup`/`&` inside commands is forbidden.
- `exec` follows in foreground; on timeout or agent exit the job remains managed.
- `cancel` = TERM to the group, grace, then KILL.

## 9. Supervisor

- Single-instance leader lock (`supervisor.lock` with PID + start time; stale locks reclaimed).
- Per-cycle: control-plane probe (unknown → DEGRADED), manual-shutdown detection → REVOKED,
  idle signals → decide, two-phase stop with verification, failsafe CAS renewal,
  RUNNING-job reconciliation.
- All power/state transitions are audit events (source + reason + before/after).

## 10. Persistence & Concurrency

- SQLite WAL at `~/.autodl-safe/state.db` (profiles/leases/jobs/operations/events).
- One active lease per instance, many jobs; side-effect operations use exclusive transactions.
- Process-liveness checks via `psutil` (Windows `os.kill(pid, 0)` can hang — documented pitfall).

## 11. Command Surface

`profile add|list|remove`, `exec`, `submit`, `jobs`, `status`, `logs`, `cancel`, `upload`,
`download`, `shell`, `hold`, `release`, `lease`, `supervisor start|stop|status|once`, `doctor`,
`host-key`, plus legacy passthrough `list|detail|check-gpu|diagnose|start|stop|balance`
(unchanged behavior, frozen by characteristic tests).

## 12. Acceptance Gates (implemented)

- Pure-function unit tests: state machine, idle heuristics, timer ownership/CAS, PID reuse guard,
  retry idempotency, authority matrix (supervisor has no start), redaction.
- Fake control-plane + fake SSH integration: submit idempotency, reconcile success/fail/lost,
  cancel TERM→KILL, manual-shutdown revocation, external-GPU block, DEGRADED on unknown plane,
  failsafe renewal/conflict.
- Real-machine E2E (AUTODL_E2E=1, cheap instance, not in git hook): executed for legacy
  start/stop; lifecycle E2E requires an explicit env flag before any managed launch.