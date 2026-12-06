# autodl-skill

Safe management of [AutoDL](https://www.autodl.com) cloud GPU instances (agent skill).

Two layers, chosen by need:

| Layer | Purpose | Entry point |
|---|---|---|
| **Managed lifecycle CLI** (`autodl-safe` / `adl`) | leases, managed jobs, idle auto-shutdown, 72h platform failsafe, supervisor | `pip install -e .` → `adl <command>` |
| **Safe adapter** (ordinary console instances) | list/detail/diagnose/start/stop/balance with hard safety guards | `scripts/autodl_manager.py` |

| Instance type | How to tell | Management channel |
|---|---|---|
| Ordinary (console) instances | ID like `015c4bb84b-d1e7e35f` (no `pro-` prefix) | `adl` / `scripts/autodl_manager.py` — safe browser-automation adapter |
| Container Pro instances | ID starts with `pro-` | Official REST API (see SKILL.md channel B) |

The adapter wraps [`autodlctl`](https://pypi.org/project/autodlctl/) (Playwright browser automation) with hard safety guards.

## Features

- **Managed job lifecycle** — `exec`/`submit` launch remote jobs through a process-group wrapper (PID + start-token + logs + exit code); the wrapper is the only backgrounding mechanism, so commands cannot bypass it with `nohup`/`&`
- **Lease + idle reaper** — a local supervisor decides shutdown from multi-signal idle (no active jobs/operations/shells, no hold, known remote state, no external GPU process), with a two-phase 25-minute grace recheck; a registered running job never counts as idle
- **72h platform failsafe** — AutoDL timed shutdown is set at lease creation and rolling-renewed; only timers the CLI created are ever cancelled (CAS); foreign timers are never overwritten
- **Manual-shutdown revocation** — if the user stops an instance while a lease is active, the lease is permanently `REVOKED`; the supervisor never auto-restarts
- **Control boundary** — the foreground CLI is the only component with START authority; the supervisor module contains no start path (enforced by test)
- **Credential hygiene** — SSH passwords live only in the system keyring; SQLite stores no passwords/cookies/tokens/raw commands; key-first auth with TOFU host-key verification (change = hard block, `host-key trust --replace` to re-accept)
- **Full-pagination listing** — all instances across pages (upstream `detail/start/stop` only scan visible rows)
- **Strict UTF-8 JSON output** — always invoked via `python -X utf8`; no GBK/console mojibake ambiguity
- **Safe write ops** — `start`/`stop` require an exact `container_id` (regex-validated) plus an explicit `--confirm`; default is preview-only
- **Destructive-action guard** — overlays whose title/buttons contain 销毁/释放/删除 are hard-blocked (benign body wording like "GPU将会释放" is allowed)
- **Credential redaction** — SSH passwords default to `[REDACTED]`; opt-in via `--reveal-credentials`
- **Diagnosis verdicts** — `diagnose` combines console-API fields (`started_at`/`stopped_at`/`timed_shutdown_at`/`oom_killed`) with an SSH reachability probe to separate network loss from real shutdowns; never invents platform causes (a plain stopped instance is `control_plane_shutdown`, not "maintenance")
- **No-card mode** — `start --mode nocard` boots an instance without GPU (CPU-limited) for code inspection / config edits; SKILL.md enforces "shut down when done"
- **Refresh soon-to-expire instances** — `refresh` reads the console instance API (fully paginated, `stopped_at`-based countdown), finds stopped instances below the 5-day release threshold, boots each via `power_on` with `payload=non_gpu`, waits until the API confirms `running`, then calls `power_off` and verifies `shutdown`; it runs strictly serial, refuses to start when the platform's 2-nocard-instance limit is already reached, and skips `disk_health_status=alert` instances by default (a nearly full system disk may make shutdown unbootable)

## Requirements

- Python 3.10+
- `pip install -e .` (installs autodlctl, paramiko, keyring, psutil) plus `pip install playwright`
- Playwright browser: `playwright install chromium` (or use installed Chrome/Edge)
- A system keyring backend (Windows Credential Manager / macOS Keychain / Linux Secret Service)

### Third-party notices

| Dependency | License | Note |
|---|---|---|
| [autodlctl](https://pypi.org/project/autodlctl/) 0.1.2 | MIT — Copyright (c) 2026 LINGHAO ZHANG | The adapter imports its `runtime`/`parsing`/`page_ops` modules; used under its MIT terms |
| [playwright](https://pypi.org/project/playwright/) | Apache-2.0 | Runtime dependency for browser automation |
| Chrome / Chromium / Edge | Proprietary (Google/Microsoft) | Optional browser backend |

The AutoDL service itself is a third-party cloud service; this project is not affiliated with or endorsed by AutoDL.

## Quick start

```powershell
# 1. install
pip install -e . playwright

# 2. log in once (opens a browser; session is saved to ~/.config/autodlctl/storage_state.json)
autodlctl auth --headless false --pause-seconds 150

# 3. refresh instances whose 15-day release countdown is nearly over
#    (no instance id / no --confirm; preview with --dry-run)
#    disk-alert instances are skipped by default; override with --include-disk-alert
python -X utf8 scripts\autodl_manager.py refresh

# 4. list instances
python -X utf8 scripts\autodl_manager.py list

# 5. start (preview first, then confirm)
python -X utf8 scripts\autodl_manager.py start --instance <container_id> --confirm

# 6. stop (preview first, then confirm)
python -X utf8 scripts\autodl_manager.py stop --instance <container_id> --confirm
```

## Managed lifecycle CLI

```powershell
# register an alias (credentials are fetched from the console and stored in the keyring, never printed)
adl profile add qikan --instance <container_id> --mode gpu

# run a managed job in the foreground (auto-starts the instance, creates a lease, refreshes activity)
adl exec qikan -- python train.py --epochs 10
# if the follow times out or your agent exits, the job keeps running managed:
adl jobs
adl status <job_id>
adl logs <job_id> --tail 100
adl cancel <job_id>

# background launch
adl submit qikan -- python train.py

# transfers / one-off shell (each ensures the instance is running and refreshes the lease)
adl upload qikan local.txt /root/local.txt
adl download qikan /root/result.txt result.txt
adl shell qikan -- nvidia-smi

# keep alive / release
adl hold qikan --for 2
adl release qikan

# background lifecycle controller (STOP + failsafe renewal only; never starts)
adl supervisor start
adl supervisor status
adl supervisor stop
adl supervisor once        # one reconcile pass

# diagnostics
adl doctor
adl host-key               # list TOFU-known hosts
adl host-key --replace --instance <container_id>   # re-trust a changed host key

# refresh stopped instances below the 5-day release threshold (legacy passthrough)
adl refresh
adl refresh --dry-run --days 6
```

Power events, idle transitions, revocations and failsafe renewals are all recorded in the audit
events table (`~/.autodl-safe/state.db`) with source + reason + before/after state.

All commands print JSON with `success: true/false`. On Windows PowerShell 5.1 (GBK console), prefix
`$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8` to avoid mojibake — data is
always UTF-8 regardless of what the console displays.

## Safety model

- **Preview → confirm**: write operations never execute without `--confirm`. The one exception is
  `refresh`: it is a bounded maintenance loop (nocard boot + immediate stop for stopped instances below
  the release threshold), never destroys/releases an instance, and supports `--dry-run` for a preview.
  It uses the console's own `power_on`/`power_off` API, verifies `start_mode=non_gpu` and
  `status=running` before stopping, and skips `disk_health_status=alert` unless
  `--include-disk-alert` is given.
- **Exact identity**: only full `container_id` values are accepted for writes; names are read-only and must resolve uniquely (no substring/first-row matching).
- **Idempotent**: `start` on a running instance and `stop` on a stopped one are no-ops with a `skipped` receipt.
- **Receipts**: after every action the adapter re-reads the console API and returns `started_at`/`stopped_at`/`status_at`.

## Tests

```powershell
python -X utf8 -m pytest tests -v
```

202 unit tests cover state normalization, unique instance resolution, destructive-action blocking,
credential redaction, diagnosis classification, console-API normalization, release-countdown parsing,
refresh planning, nocard-slot counting, disk-alert preservation, the lease state machine, idle
heuristics, failsafe CAS semantics, job-wrapper command building (with a fake SSH remote), and the
supervisor authority boundary (its module contains no start call).

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Ther-zh.

This project is a skill document set (SKILL.md) plus a safe adapter around `autodlctl`; it is
not an official AutoDL product.