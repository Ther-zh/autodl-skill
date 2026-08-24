"""autodl_safe.credentials — credential storage (system keyring) and the
browser-assisted fetch of current SSH credentials from the logged-in AutoDL
console.

Contract:
  * passwords/endpoints NEVER touch SQLite, stdout, logs, or session files;
  * the keyring service name is "autodl-safe", username is the container_id;
  * fetch never prints credentials; it returns them to the caller only.
"""

from __future__ import annotations

import re
from typing import Any

import keyring
import keyring.errors

SERVICE = "autodl-safe"
SSH_CMD_RE = re.compile(
    r"^ssh\s+(?:-p\s+(\d+))?\s*(\S+)@(\S+)\s*$", re.IGNORECASE
)


class CredentialError(RuntimeError):
    pass


def parse_ssh_command(cmd: str) -> dict[str, Any] | None:
    """Parse an AutoDL ssh_command string.

    Accepts: "ssh -p 43384 root@connect.nmb2.seetacloud.com"
    Returns {'port': int|22, 'username': str, 'host': str} or None.
    """
    m = SSH_CMD_RE.match((cmd or "").strip())
    if not m:
        return None
    port, username, host = m.groups()
    return {"port": int(port) if port else 22, "username": username, "host": host}


class CredentialStore:
    """System-keyring-backed storage for per-instance SSH credentials."""

    def __init__(self, backend: Any | None = None) -> None:
        self._backend = backend if backend is not None else keyring.get_keyring()

    def set(self, instance_id: str, ssh_command: str, ssh_password: str) -> None:
        if not instance_id or not ssh_command or ssh_password is None:
            raise CredentialError("instance_id, ssh_command, ssh_password are required")
        self._backend.set_password(SERVICE, f"{instance_id}:cmd", ssh_command)
        self._backend.set_password(SERVICE, f"{instance_id}:pw", ssh_password)

    def get(self, instance_id: str) -> dict[str, str] | None:
        cmd = self._safe_get(instance_id, "cmd")
        pw = self._safe_get(instance_id, "pw")
        if cmd is None or pw is None:
            return None
        return {"ssh_command": cmd, "ssh_password": pw}

    def has(self, instance_id: str) -> bool:
        return self.get(instance_id) is not None

    def delete(self, instance_id: str) -> None:
        for suffix in ("cmd", "pw"):
            try:
                self._backend.delete_password(SERVICE, f"{instance_id}:{suffix}")
            except keyring.errors.PasswordDeleteError:
                pass

    def _safe_get(self, instance_id: str, suffix: str) -> str | None:
        try:
            return self._backend.get_password(SERVICE, f"{instance_id}:{suffix}")
        except keyring.errors.KeyringError:
            return None


def redact(ssh_command: str) -> str:
    """Show a safe form of the ssh command (never includes the password)."""
    return (ssh_command or "").strip()


async def fetch_console_credentials(instance_id: str, state_path: str) -> dict[str, str]:
    """Read current SSH command + password for a RUNNING instance from the
    logged-in AutoDL console via Playwright (clipboard). Never prints secrets.

    Raises CredentialError when the instance is not running, the row is not
    found, or the clipboard read fails.
    """
    from autodlctl.commands.instances import wait_for_instance_list_ready
    from autodlctl.page_ops import copy_running_instance_credentials
    from autodlctl.runtime import browser_page

    import autodl_safe.browser as br

    async with browser_page(headless=True, timeout_ms=120000,
                            storage_state_path=state_path,
                            permissions=["clipboard-read", "clipboard-write"]) as (_ctx, page):
        await page.goto(br.LIST_URL, wait_until="domcontentloaded")
        if not await wait_for_instance_list_ready(page, timeout_ms=120000):
            raise CredentialError("instance list did not become ready")
        await br.fill_search(page, instance_id)
        rows = page.get_by_role("row").filter(has_text=instance_id)
        if await rows.count() != 1:
            raise CredentialError(f"expected exactly 1 row for {instance_id}, found {await rows.count()}")
        row_text = await rows.first.inner_text()
        if "运行中" not in row_text:
            raise CredentialError(f"instance {instance_id} is not running; SSH credentials only exist while running")
        creds = await copy_running_instance_credentials(page, rows.first)
        if not creds or not creds.get("ssh_command"):
            raise CredentialError("console returned no SSH credentials")
        return {"ssh_command": creds["ssh_command"], "ssh_password": creds.get("ssh_password", "")}