"""autodl_safe.browser — shared Playwright primitives for the AutoDL console.

Extracted from scripts/autodl_manager.py so the package and the legacy
adapter share one implementation of search/selectors.
"""

from __future__ import annotations

import asyncio
from typing import Any

LIST_URL = "https://www.autodl.com/console/instance/list"
SEARCH_SELECTOR = 'input[placeholder="搜索实例名称/ID"]'


async def fill_search(page, needle: str) -> None:
    """Fill the instance search box and press Enter (required to trigger filter)."""
    box = page.locator(SEARCH_SELECTOR).first
    await box.fill("")
    await box.fill(needle)
    await box.press("Enter")
    deadline = asyncio.get_running_loop().time() + 20
    while asyncio.get_running_loop().time() < deadline:
        if await page.get_by_role("row").filter(has_text=needle).count() > 0:
            return
        await page.wait_for_timeout(250)
    raise RuntimeError(f"row not found after search: {needle}")


async def find_unique_row(page, needle: str) -> Any:
    """Return the unique data row matching needle (raises otherwise)."""
    await fill_search(page, needle)
    rows = page.get_by_role("row").filter(has_text=needle)
    count = await rows.count()
    if count != 1:
        raise RuntimeError(f"expected exactly 1 row for {needle}, found {count}")
    return rows.first