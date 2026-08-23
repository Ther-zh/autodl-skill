# autodl-skill

Safe management of [AutoDL](https://www.autodl.com) cloud GPU instances (agent skill).

Two channels, chosen by instance type:

| Instance type | How to tell | Management channel |
|---|---|---|
| Ordinary (console) instances | ID like `015c4bb84b-d1e7e35f` (no `pro-` prefix) | `scripts/autodl_manager.py` — safe browser-automation adapter |
| Container Pro instances | ID starts with `pro-` | Official REST API (see SKILL.md channel B) |

The adapter wraps [`autodlctl`](https://pypi.org/project/autodlctl/) (Playwright browser automation) with hard safety guards.

## Features

- **Full-pagination listing** — all instances across pages (upstream `detail/start/stop` only scan visible rows)
- **Strict UTF-8 JSON output** — always invoked via `python -X utf8`; no GBK/console mojibake ambiguity
- **Safe write ops** — `start`/`stop` require an exact `container_id` (regex-validated) plus an explicit `--confirm`; default is preview-only
- **Destructive-action guard** — overlays whose title/buttons contain 销毁/释放/删除 are hard-blocked (benign body wording like "GPU将会释放" is allowed)
- **Credential redaction** — SSH passwords default to `[REDACTED]`; opt-in via `--reveal-credentials`
- **Diagnosis verdicts** — `diagnose` combines console-API fields (`started_at`/`stopped_at`/`timed_shutdown_at`/`oom_killed`) with an SSH reachability probe to separate network loss from real shutdowns; never invents platform causes (a plain stopped instance is `control_plane_shutdown`, not "maintenance")
- **No-card mode** — `start --mode nocard` boots an instance without GPU (CPU-limited) for code inspection / config edits; SKILL.md enforces "shut down when done"

## Requirements

- Python 3.10+
- `pip install autodlctl playwright`
- Playwright browser: `playwright install chromium` (or use installed Chrome/Edge)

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
pip install autodlctl playwright

# 2. log in once (opens a browser; session is saved to ~/.config/autodlctl/storage_state.json)
autodlctl auth --headless false --pause-seconds 150

# 3. list instances
python -X utf8 scripts\autodl_manager.py list

# 4. start (preview first, then confirm)
python -X utf8 scripts\autodl_manager.py start --instance <container_id> --confirm

# 5. stop (preview first, then confirm)
python -X utf8 scripts\autodl_manager.py stop --instance <container_id> --confirm
```

All commands print JSON with `success: true/false`. On Windows PowerShell 5.1 (GBK console), prefix
`$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8` to avoid mojibake — data is
always UTF-8 regardless of what the console displays.

## Safety model

- **Preview → confirm**: write operations never execute without `--confirm`.
- **Exact identity**: only full `container_id` values are accepted for writes; names are read-only and must resolve uniquely (no substring/first-row matching).
- **Idempotent**: `start` on a running instance and `stop` on a stopped one are no-ops with a `skipped` receipt.
- **Receipts**: after every action the adapter re-reads the console API and returns `started_at`/`stopped_at`/`status_at`.

## Tests

```powershell
python -X utf8 -m pytest tests -v
```

Unit tests cover state normalization, unique instance resolution, destructive-action blocking,
credential redaction, and diagnosis classification.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Ther-zh.

This project is a skill document set (SKILL.md) plus a thin safe adapter around `autodlctl`; it is
not an official AutoDL product.