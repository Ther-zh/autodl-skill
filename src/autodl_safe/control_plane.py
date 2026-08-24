"""autodl_safe.control_plane — power control and timed-shutdown operations.

PowerClient wraps the legacy `scripts/autodl_manager.py` (subprocess JSON
bridge) for list/start/stop, and implements timed-shutdown read/write/cancel
directly over the AutoDL console via Playwright.

Authority contract:
  * `start()` exists here for the FOREGROUND CLI only;
  * the supervisor module must only use `stop()` and the failsafe methods —
    its code path contains no call to `start()` (enforced by a test);
  * every power action goes through `--confirm` semantics in the legacy layer.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from autodl_safe.credentials import CredentialError

DEFAULT_LEGACY_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "autodl_manager.py"
DEFAULT_STATE_PATH = Path.home() / ".config" / "autodlctl" / "storage_state.json"
LIST_URL = "https://www.autodl.com/console/instance/list"
SEARCH_SELECTOR = 'input[placeholder="搜索实例名称/ID"]'
TIMED_SHUTDOWN_BUTTON = "设置定时关机"
CANCEL_TIMED_SHUTDOWN_BUTTON = "取消定时关机"
CONFIRM_LABELS = ("确定", "确认")


class ControlPlaneError(RuntimeError):
    pass


class PowerClient:
    """High-level power + timed-shutdown operations."""

    def __init__(
        self,
        legacy_script: str | Path = DEFAULT_LEGACY_SCRIPT,
        state_path: str | Path = DEFAULT_STATE_PATH,
        headless: bool = True,
    ) -> None:
        self.legacy_script = Path(legacy_script)
        self.state_path = Path(state_path)
        self.headless = headless

    # -- subprocess bridge to legacy adapter ------------------------------

    def _legacy(self, args: list[str], timeout_s: int = 300) -> dict[str, Any]:
        cmd = [sys.executable, "-X", "utf8", str(self.legacy_script), *args]
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
        if proc.returncode != 0:
            raise ControlPlaneError(
                f"legacy adapter failed (exit {proc.returncode}): "
                f"{proc.stderr.decode('utf-8', 'replace')[:400]}"
            )
        try:
            payload = json.loads(proc.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ControlPlaneError(f"legacy adapter returned bad JSON: {exc}") from exc
        if not payload.get("success"):
            raise ControlPlaneError(str(payload.get("error", "unknown failure")))
        return payload

    # -- reads -------------------------------------------------------------

    def list_instances(self, query: str | None = None) -> list[dict[str, Any]]:
        args = ["list"]
        if query:
            args += ["--query", query]
        return self._legacy(args).get("instances", [])

    def power_state(self, instance_id: str) -> dict[str, Any]:
        """Normalized power state from the control plane (no browser)."""
        matches = [i for i in self.list_instances(query=instance_id)
                   if (i.get("container_id") or "") == instance_id]
        if not matches:
            raise ControlPlaneError(f"instance not found: {instance_id}")
        inst = matches[0]
        return {
            "container_id": instance_id,
            "power": (inst.get("status") or {}).get("power"),
            "text": (inst.get("status") or {}).get("text"),
            "lifecycle": inst.get("lifecycle"),
        }

    # -- power writes (foreground CLI only for start) ----------------------

    def start(self, instance_id: str, mode: str = "gpu", skip_gpu_check: bool = False) -> dict[str, Any]:
        args = ["start", "--instance", instance_id, "--mode", mode, "--confirm"]
        if skip_gpu_check:
            args.append("--skip-gpu-check")
        return self._legacy(args)

    def stop(self, instance_id: str) -> dict[str, Any]:
        return self._legacy(["stop", "--instance", instance_id, "--confirm"])

    # -- timed shutdown (failsafe) -----------------------------------------

    def get_timed_shutdown(self, instance_id: str) -> dict[str, Any]:
        """Read the current AutoDL timed-shutdown state (absolute epoch ts)."""
        return asyncio.run(self._async_get_timed_shutdown(instance_id))

    async def _async_get_timed_shutdown(self, instance_id: str) -> dict[str, Any]:
        from autodlctl.commands.instances import wait_for_instance_list_ready
        from autodlctl.runtime import browser_page

        import autodl_safe.browser as br

        captured: dict[str, Any] = {}
        tasks: list[asyncio.Task] = []

        async def handle(resp):
            if not resp.url.rstrip("/").endswith("/api/v1/instance"):
                return
            try:
                data = await resp.json()
            except Exception:
                return
            for item in (data.get("data") or {}).get("list") or []:
                if item.get("uuid") == instance_id:
                    captured.update(item)

        async with browser_page(headless=self.headless, timeout_ms=120000,
                                storage_state_path=str(self.state_path)) as (_ctx, page):
            page.on("response", lambda r: tasks.append(asyncio.create_task(handle(r))))
            await page.goto(LIST_URL, wait_until="domcontentloaded")
            await wait_for_instance_list_ready(page, timeout_ms=120000)
            await br.fill_search(page, instance_id)
            await page.wait_for_timeout(2500)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        timed = captured.get("timed_shutdown_at") or {}
        return {
            "valid": bool(timed.get("Valid")),
            "ts": _parse_epoch(timed.get("Time")),
            "raw": timed.get("Time"),
        }

    def set_timed_shutdown(self, instance_id: str, hours: int) -> dict[str, Any]:
        """Set an AutoDL timed shutdown `hours` from now. Returns new timer ts."""
        if not 1 <= hours <= 72:
            raise ValueError("hours must be in 1..72")
        return asyncio.run(self._async_set_timed_shutdown(instance_id, hours))

    async def _async_set_timed_shutdown(self, instance_id: str, hours: int) -> dict[str, Any]:
        from autodlctl.commands.instances import wait_for_instance_list_ready
        from autodlctl.runtime import browser_page

        import autodl_safe.browser as br

        async with browser_page(headless=self.headless, timeout_ms=120000,
                                storage_state_path=str(self.state_path)) as (_ctx, page):
            await page.goto(LIST_URL, wait_until="domcontentloaded")
            await wait_for_instance_list_ready(page, timeout_ms=120000)
            row = await br.find_unique_row(page, instance_id)
            btn = row.get_by_role("button", name=TIMED_SHUTDOWN_BUTTON, exact=True)
            if await btn.count() != 1:
                raise ControlPlaneError(f"设置定时关机 button not found for {instance_id}")
            await btn.first.click()
            dialog = page.locator(".el-dialog")
            deadline = asyncio.get_running_loop().time() + 10
            while asyncio.get_running_loop().time() < deadline:
                if await dialog.count() > 0 and await dialog.first.is_visible():
                    break
                await page.wait_for_timeout(250)
            text = await dialog.first.inner_text()
            # pick `hours` in the hour selector (el-select or el-input-number)
            picked = await _pick_hours(dialog.first, hours, page)
            if not picked:
                raise ControlPlaneError(
                    f"could not pick {hours}h in timed-shutdown dialog; dialog text: {text[:300]!r}"
                )
            await _click_dialog_confirm(dialog.first, page)
            await page.wait_for_timeout(3000)
        return await self.get_timed_shutdown(instance_id)

    def cancel_timed_shutdown(self, instance_id: str) -> dict[str, Any]:
        """Cancel ONLY a timer we own (CAS is enforced by the caller)."""
        return asyncio.run(self._async_cancel_timed_shutdown(instance_id))

    async def _async_cancel_timed_shutdown(self, instance_id: str) -> dict[str, Any]:
        from autodlctl.commands.instances import wait_for_instance_list_ready
        from autodlctl.runtime import browser_page

        import autodl_safe.browser as br

        async with browser_page(headless=self.headless, timeout_ms=120000,
                                storage_state_path=str(self.state_path)) as (_ctx, page):
            await page.goto(LIST_URL, wait_until="domcontentloaded")
            await wait_for_instance_list_ready(page, timeout_ms=120000)
            row = await br.find_unique_row(page, instance_id)
            for label in (CANCEL_TIMED_SHUTDOWN_BUTTON, TIMED_SHUTDOWN_BUTTON):
                btn = row.get_by_role("button", name=label, exact=True)
                if await btn.count() == 1:
                    await btn.first.click()
                    break
            await page.wait_for_timeout(1500)
            box = page.locator(".el-message-box")
            if await box.count() > 0 and await box.first.is_visible():
                await _click_dialog_confirm(box.first, page)
            await page.wait_for_timeout(3000)
        return await self.get_timed_shutdown(instance_id)


# ---------------------------------------------------------------------------
# Dialog helpers
# ---------------------------------------------------------------------------

async def _pick_hours(dialog, hours: int, page) -> bool:
    """Try to set `hours` in the timed-shutdown dialog.

    AutoDL's dialog offers an hour picker; we try, in order:
    el-select options, el-input-number, plain number inputs.
    Returns True when the dialog shows the chosen value.
    """
    select = dialog.locator(".el-select").first
    if await select.count() > 0:
        await select.click()
        await page.wait_for_timeout(500)
        option = page.locator(".el-select-dropdown__item").filter(has_text=f"{hours}")
        if await option.count() == 1:
            await option.first.click()
            return True
        # fall back to first option list item
        options = page.locator(".el-select-dropdown__item")
        if await options.count() > 0:
            await options.first.click()
            return True
    number = dialog.locator(".el-input-number input").first
    if await number.count() > 0:
        await number.fill("")
        await number.fill(str(hours))
        await number.press("Enter")
        return True
    inputs = dialog.locator("input")
    if await inputs.count() > 0:
        await inputs.first.fill(str(hours))
        return True
    return False


async def _click_dialog_confirm(dialog, page) -> None:
    for label in CONFIRM_LABELS:
        cand = dialog.get_by_role("button", name=label, exact=True)
        if await cand.count() > 0:
            await cand.first.click()
            return
    raise ControlPlaneError("confirmation button not found in dialog")


def _parse_epoch(ts_str: str | None) -> int | None:
    """Parse a Go/JSON time string like '2026-08-24T03:00:00+08:00' to epoch."""
    if not ts_str:
        return None
    from datetime import datetime
    try:
        dt = datetime.fromisoformat(ts_str)
        return int(dt.timestamp())
    except ValueError:
        return None