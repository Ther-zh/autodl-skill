#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""autodl_manager.py — Safe adapter for AutoDL ordinary-instance management.

Wraps autodlctl (Playwright browser automation) with:

  * strict UTF-8 JSON output (invoke via `python -X utf8`)
  * full-pagination instance resolution (`list` covers all pages)
  * write ops that require an exact container_id plus --confirm
  * hard block on destructive actions (销毁/释放/删除)
  * credential redaction by default (--reveal-credentials to opt in)
  * diagnosis fields from the console API (started_at/stopped_at/status_at/
    timed_shutdown_at/oom_killed) to separate network loss from shutdown

Dependencies: autodlctl (pip package), playwright, Chrome or bundled Chromium.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from autodlctl.parsing import normalize_space

HOME = Path.home()
STATE_PATH = HOME / ".config" / "autodlctl" / "storage_state.json"
LIST_URL = "https://www.autodl.com/console/instance/list"
SEARCH_SELECTOR = 'input[placeholder="搜索实例名称/ID"]'
CONTAINER_ID_RE = re.compile(r"(?=[a-z0-9-]*\d)[a-z0-9]{8,12}-[a-z0-9]{8}", re.IGNORECASE)
DANGER_WORDS = ("销毁", "释放", "删除")
STOP_LABELS = ("关机", "停止", "关闭")
START_LABELS = ("开机", "启动", "启动实例", "启动容器", "开始")
NO_CARD_LABEL = "无卡模式开机"
RUNNING_MARKERS = ("运行中",)
STOPPED_MARKERS = ("已关机",)
SENSITIVE_KEYS = ("password", "token", "cookie", "authorization", "secret", "jupyter")


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable without browser)
# ---------------------------------------------------------------------------

def normalize_state(text: str | None) -> str:
    """Map console Chinese state text to a stable enum."""
    t = normalize_space(text or "")
    if not t:
        return "unknown"
    if "运行中" in t:
        return "running"
    if "已关机" in t:
        return "stopped"
    if "开机中" in t:
        return "starting"
    if "关机中" in t:
        return "stopping"
    if "开机失败" in t:
        return "error"
    return "unknown"


def is_full_container_id(text: str) -> bool:
    return bool(CONTAINER_ID_RE.fullmatch(normalize_space(text or "")))


def resolve_unique_instance(instances: list[dict[str, Any]], needle: str) -> dict[str, Any]:
    """Resolve a needle to exactly one instance.

    Exact container_id match wins; otherwise an exact name match that is
    unique. Never substring matching, never 'first row'.
    """
    needle = normalize_space(needle)
    if not needle:
        raise ValueError("empty instance needle")
    for inst in instances:
        cid = inst.get("container_id") or (inst.get("identity") or {}).get("instance_id")
        if cid and cid == needle:
            return inst
    named = [inst for inst in instances if (inst.get("identity") or {}).get("name") == needle]
    if not named:
        named = [
            inst
            for inst in instances
            if ((inst.get("identity") or {}).get("name") or "").casefold() == needle.casefold()
        ]
    if not named:
        raise ValueError(f"instance not found: {needle}")
    if len(named) > 1:
        raise ValueError(f"ambiguous instance name (matches {len(named)}): {needle}")
    return named[0]


def assert_safe_action(action: str) -> None:
    if action not in ("start", "stop"):
        raise ValueError(f"unsupported action: {action}")


def action_labels(mode: str) -> tuple[str, ...]:
    """Button labels for a start mode.

    gpu    -> normal boot with GPU
    nocard -> CPU-only boot (code inspection, config edits, no GPU work)
    """
    if mode == "nocard":
        return (NO_CARD_LABEL,)
    if mode == "gpu":
        return START_LABELS
    raise ValueError(f"unsupported mode: {mode}")


def evaluate_gpu(inst: dict[str, Any]) -> dict[str, Any]:
    """Whether the instance's host machine has free GPU capacity for a gpu-mode boot.

    Verdicts:
      ready   -> GPU supply is sufficient (gpu_supply mentions 充足 or gpu_free > 0)
      tight   -> GPU is scarce (gpu_supply mentions 紧张/不足 or gpu_free == 0)
      unknown -> fields missing (running instances often show null); caller may
                 fall back to attempting the boot, which the console will still gate.
    """
    status = inst.get("status") or {}
    supply = status.get("gpu_supply") or ""
    host = inst.get("host_info") or {}
    try:
        free = int(host.get("gpu_free"))
    except (TypeError, ValueError):
        free = None
    try:
        total = int(host.get("gpu_total"))
    except (TypeError, ValueError):
        total = None

    if "紧张" in supply or "不足" in supply or free == 0:
        verdict = "tight"
    elif "充足" in supply or (free is not None and free > 0):
        verdict = "ready"
    else:
        verdict = "unknown"

    suggestion = {
        "ready": "GPU 充足，可直接 gpu 模式开机",
        "tight": "当前机器 GPU 不足：建议 --mode nocard 无卡模式开机，或等待/换实例；反复试 gpu 开机通常无效",
        "unknown": "GPU 状态未知：可尝试 gpu 模式开机（控制台仍会拦截），或先 --mode nocard",
    }[verdict]
    return {
        "verdict": verdict,
        "gpu_supply": supply or None,
        "gpu_free": free,
        "gpu_total": total,
        "suggestion": suggestion,
    }


def assert_no_danger(text: str | None) -> None:
    if not text:
        return
    hits = [w for w in DANGER_WORDS if w in text]
    if hits:
        raise ValueError(f"destructive action blocked (matched: {hits})")


def assert_safe_overlay(text: str | None, buttons: list[str] | None = None) -> None:
    """Block destructive overlays, but allow benign wording in the body.

    关机确认框正文会写 "GPU将会释放"（说明文字），不能误伤；
    只有标题行或按钮本身命中危险词（销毁/释放/删除）才硬拦截。
    """
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    title = lines[0] if lines else ""
    hits = [w for w in DANGER_WORDS if w in title]
    for btn in buttons or []:
        hits += [w for w in DANGER_WORDS if w in btn]
    if hits:
        raise ValueError(f"destructive action blocked (matched: {hits})")


def is_gpu_shortage_text(text: str | None) -> bool:
    """Detect the platform's GPU-shortage BOOT-BLOCK dialog.

    Shown only AFTER clicking 开机 when the host lacks a free GPU. Its title
    is a boot-failure message ("开机失败") or the message states the host has
    no free GPU ("该主机空闲GPU不足", "实例GPU需求数量…").

    IMPORTANT: this must NOT match the STOP-confirmation dialog, whose body
    warns "再次开机时可能面临空闲GPU不足无法开机" — matching that would
    abort a legitimate shutdown.
    """
    t = text or ""
    # stop-confirm dialog guard: title is 确认关机吗 — never a boot-block
    if "确认关机" in t and "取消" in t:
        return False
    return "开机失败" in t or "该主机空闲GPU" in t or ("GPU" in t and "需求数量" in t)


def redact_sensitive(obj: Any, reveal: bool = False) -> Any:
    """Recursively redact credential fields; reveal=True returns obj unchanged."""
    if reveal:
        return obj
    if isinstance(obj, dict):
        return {
            k: ("[REDACTED]" if any(s in k.lower() for s in SENSITIVE_KEYS) else redact_sensitive(v, reveal))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [redact_sensitive(v, reveal) for v in obj]
    return obj


def classify_diagnosis(api: dict[str, Any], ssh_reachable: bool | None) -> dict[str, Any]:
    """Classify an instance event without inventing platform causes.

    Console API status values observed: running / shutdown / starting.
    """
    raw_status = (api.get("status") or "").lower()
    if raw_status in ("running",):
        status = "running"
    elif raw_status in ("shutdown", "stopped"):
        status = "stopped"
    else:
        status = raw_status or "unknown"
    timed = bool((api.get("timed_shutdown_at") or {}).get("Valid"))
    oom = bool(api.get("oom_killed"))
    if status == "running" and ssh_reachable is False:
        verdict = "network_issue"  # instance up, SSH path down
    elif status == "stopped" and timed:
        verdict = "timed_shutdown"
    elif status == "stopped" and oom:
        verdict = "oom_killed"
    elif status == "stopped":
        verdict = "control_plane_shutdown"  # reason only visible in AutoDL backend logs
    else:
        verdict = "unknown"
    return {"status": status, "verdict": verdict}


# ---------------------------------------------------------------------------
# Subprocess bridge to autodlctl (always via `python -X utf8 -m autodlctl`)
# ---------------------------------------------------------------------------

def run_autodlctl_json(args: list[str], timeout_s: int = 180) -> dict[str, Any]:
    cmd = [sys.executable, "-X", "utf8", "-m", "autodlctl", *args, "--storage-state", str(STATE_PATH)]
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
    if proc.returncode != 0:
        raise RuntimeError(
            f"autodlctl failed (exit {proc.returncode}): "
            f"{proc.stderr.decode('utf-8', 'replace')[:500]}"
        )
    try:
        payload = proc.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            "autodlctl output is not UTF-8; always invoke via `python -X utf8 -m autodlctl`"
        ) from exc
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"autodlctl output is not JSON: {payload[:200]!r}") from exc


def _list_instances(query: str | None = None) -> list[dict[str, Any]]:
    args = ["list"]
    if query:
        args += ["--query", query]
    data = run_autodlctl_json(args)
    if not data.get("success"):
        raise RuntimeError(f"list failed: {data.get('error') or data.get('reason')}")
    return data.get("instances", [])


# ---------------------------------------------------------------------------
# Browser primitives
# ---------------------------------------------------------------------------

async def _fill_search(page, needle: str) -> None:
    box = page.locator(SEARCH_SELECTOR).first
    await box.fill("")
    await box.fill(needle)
    await box.press("Enter")  # 搜索必须回车才触发过滤
    deadline = asyncio.get_running_loop().time() + 20
    while asyncio.get_running_loop().time() < deadline:
        if await page.get_by_role("row").filter(has_text=needle).count() > 0:
            return
        await page.wait_for_timeout(250)
    raise RuntimeError(f"row not found after search: {needle}")


async def _capture_api_state(page, container_id: str) -> dict[str, Any]:
    tasks: list[asyncio.Task] = []
    result: dict[str, Any] = {}

    async def handle(resp):
        if not resp.url.rstrip("/").endswith("/api/v1/instance"):
            return
        try:
            data = await resp.json()
        except Exception:
            return
        for item in (data.get("data") or {}).get("list") or []:
            if item.get("uuid") == container_id:
                result.update(item)

    page.on("response", lambda r: tasks.append(asyncio.create_task(handle(r))))
    await page.reload(wait_until="domcontentloaded")
    await page.wait_for_timeout(4000)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    return result


async def _wait_message_box(page, timeout_s: int = 8) -> dict[str, Any] | None:
    """Return {'text': ..., 'buttons': [...]} of the visible confirmation box."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        box = page.locator(".el-message-box")
        count = await box.count()
        for i in range(count):
            el = box.nth(i)
            try:
                if await el.is_visible():
                    text = await el.inner_text()
                    btns = el.get_by_role("button")
                    buttons = [await btns.nth(j).inner_text() for j in range(await btns.count())]
                    return {"text": text, "buttons": buttons}
            except Exception:
                continue
        await page.wait_for_timeout(250)
    return None


async def _click_confirm(page) -> None:
    for label in ("确定", "确认"):
        cand = page.locator(".el-message-box").get_by_role("button", name=label, exact=True)
        if await cand.count() > 0:
            await cand.first.click()
            return
    raise RuntimeError("confirmation button (确定/确认) not found in message box")


async def _dismiss_box(page) -> None:
    for label in ("我知道了", "知道了", "关闭"):
        cand = page.locator(".el-message-box").get_by_role("button", name=label, exact=True)
        if await cand.count() > 0:
            await cand.first.click()
            return


async def _wait_row_state(page, container_id: str, markers: tuple[str, ...], timeout_s: int = 120) -> str:
    deadline = asyncio.get_running_loop().time() + timeout_s
    last = ""
    while asyncio.get_running_loop().time() < deadline:
        rows = page.get_by_role("row").filter(has_text=container_id)
        if await rows.count() > 0:
            last = normalize_space(await rows.first.inner_text())
            if any(m in last for m in markers):
                return last
        await page.wait_for_timeout(500)
    raise RuntimeError(
        f"row state did not reach any of {markers}; last row text: {last[:200]!r}"
    )


async def _find_row_button(row, labels: tuple[str, ...]):
    for label in labels:
        cand = row.get_by_role("button", name=label, exact=True)
        if await cand.count() == 1:
            return cand.first
    return None


async def _click_more_menu_item(page, row, label: str) -> bool:
    """Open the row's 更多 dropdown and click an exact menu item."""
    more = row.get_by_role("button", name="更多", exact=True)
    if await more.count() != 1:
        return False
    await more.first.click()
    await page.wait_for_timeout(800)
    item = page.locator(".el-dropdown-menu__item").filter(has_text=label)
    if await item.count() == 0:
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(300)
        return False
    await item.first.click()
    return True


async def _activate_start(page, row, mode: str) -> bool:
    """Click the start button for the requested mode (in-row or 更多 menu)."""
    labels = action_labels(mode)
    btn = await _find_row_button(row, labels)
    if btn is not None:
        await btn.click()
        return True
    for label in labels:
        if await _click_more_menu_item(page, row, label):
            return True
    return False


# ---------------------------------------------------------------------------
# Read-only commands
# ---------------------------------------------------------------------------

async def cmd_list(args: argparse.Namespace) -> dict[str, Any]:
    autodl_args = ["list"]
    for flag, value in (
        ("--query", args.query),
        ("--status", args.status),
        ("--limit", args.limit),
        ("--sort-by", args.sort_by),
        ("--gpu-model", args.gpu_model),
        ("--site", args.site),
    ):
        if value is not None:
            autodl_args += [flag, str(value)]
    data = run_autodlctl_json(autodl_args)
    if not data.get("success"):
        raise RuntimeError(f"list failed: {data.get('error') or data.get('reason')}")
    return data


async def cmd_balance() -> dict[str, Any]:
    return run_autodlctl_json(["balance"])


async def cmd_detail(args: argparse.Namespace) -> dict[str, Any]:
    from autodlctl.commands.instances import wait_for_instance_list_ready
    from autodlctl.page_ops import wait_for_detail_panel

    instances = _list_instances()
    inst = resolve_unique_instance(instances, args.instance)
    cid = inst["container_id"]
    from autodlctl.runtime import browser_page

    async with browser_page(headless=True, timeout_ms=120000, storage_state_path=str(STATE_PATH)) as (_ctx, page):
        await page.goto(LIST_URL, wait_until="domcontentloaded")
        await wait_for_instance_list_ready(page, timeout_ms=120000)
        await _fill_search(page, cid)
        rows = page.get_by_role("row").filter(has_text=cid)
        if await rows.count() != 1:
            raise RuntimeError(f"expected exactly 1 row for {cid}, found {await rows.count()}")
        row = rows.first
        btn = row.get_by_role("button", name="查看详情", exact=True)
        if await btn.count() != 1:
            raise RuntimeError(f"查看详情 button not found for {cid}")
        await btn.first.click()
        panel = await wait_for_detail_panel(page, timeout_ms=10000)
        if not panel.get("found"):
            raise RuntimeError("detail panel did not appear")
        row_text = normalize_space(await row.inner_text())
        return {
            "success": True,
            "container_id": cid,
            "name": (inst.get("identity") or {}).get("name"),
            "site": (inst.get("identity") or {}).get("site"),
            "host": (inst.get("identity") or {}).get("host"),
            "power": normalize_state(row_text),
            "detail": redact_sensitive(panel.get("field_map", {})),
        }


async def cmd_diagnose(args: argparse.Namespace) -> dict[str, Any]:
    from autodlctl.commands.instances import wait_for_instance_list_ready
    from autodlctl.runtime import browser_page

    instances = _list_instances()
    inst = resolve_unique_instance(instances, args.instance)
    cid = inst["container_id"]

    async with browser_page(headless=True, timeout_ms=120000, storage_state_path=str(STATE_PATH)) as (_ctx, page):
        await page.goto(LIST_URL, wait_until="domcontentloaded")
        await wait_for_instance_list_ready(page, timeout_ms=120000)
        await _fill_search(page, cid)
        await page.wait_for_timeout(1500)
        api = await _capture_api_state(page, cid)

    if not api:
        raise RuntimeError(f"console API returned no record for {cid}")

    ssh_reachable = None
    proxy_host = api.get("proxy_host")
    ssh_port = api.get("ssh_port")
    if api.get("status") == "running" and proxy_host and ssh_port:
        try:
            with socket.create_connection((proxy_host, int(ssh_port)), timeout=8):
                ssh_reachable = True
        except OSError:
            ssh_reachable = False

    diagnosis = classify_diagnosis(api, ssh_reachable)
    return {
        "success": True,
        "container_id": cid,
        "name": api.get("name"),
        "region": api.get("region_name"),
        "host": api.get("machine_alias"),
        "status": api.get("status"),
        "status_at": api.get("status_at"),
        "started_at": (api.get("started_at") or {}).get("Time"),
        "stopped_at": (api.get("stopped_at") or {}).get("Time"),
        "timed_shutdown_at": (api.get("timed_shutdown_at") or {}).get("Time"),
        "oom_killed": api.get("oom_killed"),
        "charge_type": api.get("charge_type"),
        "payg_price": api.get("payg_price"),
        "ssh_reachable": ssh_reachable,
        "ssh_command": api.get("ssh_command"),
        "ssh_port": api.get("ssh_port"),
        "verdict": diagnosis["verdict"],
        "note": (
            "control_plane_shutdown: reason is only visible in AutoDL backend logs; "
            "submit a ticket with instance id + status_at before concluding."
            if diagnosis["verdict"] == "control_plane_shutdown"
            else None
        ),
    }


async def cmd_check_gpu(args: argparse.Namespace) -> dict[str, Any]:
    instances = _list_instances(query=args.instance)
    inst = resolve_unique_instance(instances, args.instance)
    cid = inst["container_id"]
    gpu = evaluate_gpu(inst)
    return {
        "success": True,
        "container_id": cid,
        "name": (inst.get("identity") or {}).get("name"),
        "host": (inst.get("identity") or {}).get("host"),
        "gpu_model": inst.get("gpu_model"),
        "state": normalize_state((inst.get("status") or {}).get("text")),
        "gpu": gpu,
        "can_start_gpu_mode": gpu["verdict"] == "ready",
    }


async def cmd_watch(args: argparse.Namespace) -> dict[str, Any]:
    instances = _list_instances()
    inst = resolve_unique_instance(instances, args.instance)
    cid = inst["container_id"]
    interval = max(5, args.interval)
    max_runs = max(1, args.max_runs)
    out = Path(args.out) if args.out else None
    events: list[dict[str, Any]] = []
    last_state = None
    f = out.open("a", encoding="utf-8") if out else None
    try:
        for run in range(max_runs):
            current = _list_instances(query=cid)
            cur = resolve_unique_instance(current, cid)
            state = normalize_state((cur.get("status") or {}).get("text"))
            ts = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            if state != last_state:
                event = {"ts": ts, "container_id": cid, "state": state}
                events.append(event)
                line = f"[{ts}] {cid} state={state}"
                print(line, flush=True)
                if f:
                    f.write(line + "\n")
                    f.flush()
                last_state = state
            if run + 1 < max_runs:
                await asyncio.sleep(interval)
    finally:
        if f:
            f.close()
    return {"success": True, "container_id": cid, "watch_done": True, "events": events}


# ---------------------------------------------------------------------------
# Write commands (start / stop) — preview by default, require --confirm
# ---------------------------------------------------------------------------

async def _fetch_running_credentials(cid: str) -> dict[str, Any]:
    """Fetch SSH credentials for a RUNNING instance (browser + clipboard).

    Used by ssh-info and by start --reveal-credentials when already running.
    """
    from autodlctl.commands.instances import wait_for_instance_list_ready
    from autodlctl.page_ops import copy_running_instance_credentials
    from autodlctl.runtime import browser_page

    async with browser_page(headless=True, timeout_ms=120000, storage_state_path=str(STATE_PATH),
                            permissions=["clipboard-read", "clipboard-write"]) as (_ctx, page):
        await page.goto(LIST_URL, wait_until="domcontentloaded")
        await wait_for_instance_list_ready(page, timeout_ms=120000)
        await _fill_search(page, cid)
        rows = page.get_by_role("row").filter(has_text=cid)
        if await rows.count() != 1:
            raise RuntimeError(f"expected exactly 1 row for {cid}, found {await rows.count()}")
        row = rows.first
        row_text = normalize_space(await row.inner_text())
        if "运行中" not in row_text:
            raise RuntimeError(f"instance {cid} is not running; SSH credentials only exist while running")
        creds = await copy_running_instance_credentials(page, row)
        if not creds or not creds.get("ssh_command"):
            raise RuntimeError("console returned no SSH credentials")
        return {
            "success": True,
            "container_id": cid,
            "ssh_command": creds["ssh_command"],
            "ssh_password": creds.get("ssh_password", ""),
        }


async def cmd_ssh_info(args: argparse.Namespace) -> dict[str, Any]:
    """Standalone SSH credential retrieval, decoupled from start.

    Works for any RUNNING instance regardless of how it was started.
    Default: endpoint only, password [REDACTED].
    --reveal-credentials: show real password (user explicitly requested).
    """
    if not is_full_container_id(args.instance):
        raise ValueError(
            "ssh-info requires the exact container_id (e.g. 015c4bb84b-d1e7e35f); "
            "run `list` first and copy the id"
        )
    cid = args.instance
    instances = _list_instances(query=cid)
    inst = resolve_unique_instance(instances, cid)
    current_state = normalize_state((inst.get("status") or {}).get("text"))
    if current_state != "running":
        raise RuntimeError(f"instance {cid} is not running (state={current_state}); SSH credentials only exist while running")
    result = await _fetch_running_credentials(cid)
    if not getattr(args, "reveal_credentials", False):
        result["ssh_password"] = "[REDACTED]"
    return result


async def cmd_action(args: argparse.Namespace, action: str) -> dict[str, Any]:
    from autodlctl.commands.instances import wait_for_instance_list_ready
    from autodlctl.page_ops import copy_running_instance_credentials
    from autodlctl.runtime import browser_page

    assert_safe_action(action)
    if not is_full_container_id(args.instance):
        raise ValueError(
            "write ops require the exact container_id (e.g. 015c4bb84b-d1e7e35f); "
            "run `list` first and copy the id"
        )
    cid = args.instance

    instances = _list_instances(query=cid)
    inst = resolve_unique_instance(instances, cid)
    current_text = (inst.get("status") or {}).get("text") or ""
    current_state = normalize_state(current_text)

    if action == "start" and current_state == "running":
        if getattr(args, "reveal_credentials", False):
            # fetch credentials for already-running instance (decoupled from start)
            return await _fetch_running_credentials(cid)
        return {"success": True, "container_id": cid, "skipped": "already_running", "state": current_state}
    if action == "stop" and current_state == "stopped":
        return {"success": True, "container_id": cid, "skipped": "already_stopped", "state": current_state}

    mode = getattr(args, "mode", "gpu")
    if action == "start" and mode == "gpu" and not getattr(args, "skip_gpu_check", False):
        gpu = evaluate_gpu(inst)
        if gpu["verdict"] == "tight":
            return {
                "success": True,
                "container_id": cid,
                "action": action,
                "mode": mode,
                "blocked": "gpu_unavailable",
                "gpu": gpu,
                "message": "GPU 不足，已拦截 gpu 模式开机。建议 --mode nocard 无卡模式开机，或等待/换实例（--skip-gpu-check 可强制尝试）",
            }
    if not args.confirm:
        return {
            "success": True,
            "container_id": cid,
            "action": action,
            "mode": mode if action == "start" else None,
            "current_state": current_state,
            "preview": True,
            "message": f"preview only — rerun with --confirm to {action} instance {cid}",
        }

    permissions = ["clipboard-read", "clipboard-write"] if action == "start" else None
    async with browser_page(
        headless=True, timeout_ms=120000, storage_state_path=str(STATE_PATH), permissions=permissions
    ) as (_ctx, page):
        await page.goto(LIST_URL, wait_until="domcontentloaded")
        await wait_for_instance_list_ready(page, timeout_ms=120000)
        await _fill_search(page, cid)
        rows = page.get_by_role("row").filter(has_text=cid)
        if await rows.count() != 1:
            raise RuntimeError(f"expected exactly 1 row for {cid}, found {await rows.count()}")
        row = rows.first

        if action == "start":
            activated = await _activate_start(page, row, getattr(args, "mode", "gpu"))
        else:
            btn = await _find_row_button(row, STOP_LABELS)
            activated = False
            if btn is not None:
                await btn.click()
                activated = True
        if not activated:
            hint = ""
            if action == "start" and getattr(args, "mode", "gpu") == "gpu":
                hint = "; no 开机 button found — if the instance is GPU-starved it only offers 无卡模式开机, retry with --mode nocard"
            raise RuntimeError(f"action button not found in row for {cid}{hint}")

        box_text = await _wait_message_box(page)
        if box_text is not None:
            if is_gpu_shortage_text(box_text.get("text")):
                await _dismiss_box(page)
                return {
                    "success": True,
                    "container_id": cid,
                    "action": action,
                    "mode": getattr(args, "mode", "gpu"),
                    "blocked": "gpu_unavailable",
                    "message": "平台提示该主机空闲 GPU 不足，已中止开机；建议 --mode nocard 无卡模式开机或等待/换实例",
                }
            assert_safe_overlay(box_text.get("text"), box_text.get("buttons"))
            await _click_confirm(page)

        markers = RUNNING_MARKERS if action == "start" else STOPPED_MARKERS
        row_text = await _wait_row_state(page, cid, markers, timeout_s=args.max_wait_s)

        state = normalize_state(row_text)
        api = await _capture_api_state(page, cid)
        receipt = {
            "success": True,
            "container_id": cid,
            "action": action,
            "mode": getattr(args, "mode", "gpu") if action == "start" else None,
            "state": state,
            "started_at": (api.get("started_at") or {}).get("Time"),
            "stopped_at": (api.get("stopped_at") or {}).get("Time"),
            "status_at": api.get("status_at"),
        }
        if action == "start":
            if args.reveal_credentials:
                credentials = await copy_running_instance_credentials(page, row)
                receipt["access"] = credentials
            else:
                receipt["access"] = {
                    "ssh_command": "[REDACTED]",
                    "ssh_password": "[REDACTED]",
                    "note": "rerun start with --reveal-credentials only if the user explicitly needs the SSH password",
                }
        return receipt


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autodl_manager",
        description="Safe AutoDL instance manager (wraps autodlctl).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List all ordinary instances (full pagination)")
    p_list.add_argument("--query")
    p_list.add_argument("--status")
    p_list.add_argument("--limit", type=int)
    p_list.add_argument("--sort-by", choices=("name", "host", "gpu_model", "status", "billing"))
    p_list.add_argument("--gpu-model")
    p_list.add_argument("--site")

    p_detail = sub.add_parser("detail", help="Read-only detail panel for one instance (name or id)")
    p_detail.add_argument("--instance", required=True)

    p_diag = sub.add_parser("diagnose", help="Diagnose one instance from console API + SSH probe")
    p_diag.add_argument("--instance", required=True)

    p_gpu = sub.add_parser("check-gpu", help="Check GPU availability before a gpu-mode boot (read-only)")
    p_gpu.add_argument("--instance", required=True)

    p_watch = sub.add_parser("watch", help="Log state transitions only (never auto-acts)")
    p_watch.add_argument("--instance", required=True)
    p_watch.add_argument("--interval", type=int, default=60)
    p_watch.add_argument("--max-runs", type=int, default=60)
    p_watch.add_argument("--out")

    p_start = sub.add_parser("start", help="Start an instance (preview unless --confirm)")
    p_start.add_argument("--instance", required=True)
    p_start.add_argument(
        "--mode",
        choices=("gpu", "nocard"),
        default="gpu",
        help="gpu=有卡开机（默认，跑代码/训练）；nocard=无卡模式开机（只检查/改代码、配置环境，不跑 GPU 任务）",
    )
    p_start.add_argument(
        "--skip-gpu-check",
        action="store_true",
        help="跳过开机前 GPU 预检（GPU 不足时默认拦截 gpu 模式开机）",
    )
    p_start.add_argument("--confirm", action="store_true")
    p_start.add_argument("--reveal-credentials", action="store_true")
    p_start.add_argument("--max-wait-s", type=int, default=180)

    p_stop = sub.add_parser("stop", help="Stop an instance (preview unless --confirm)")
    p_stop.add_argument("--instance", required=True)
    p_stop.add_argument("--confirm", action="store_true")
    p_stop.add_argument("--max-wait-s", type=int, default=120)

    sub.add_parser("balance", help="Query account balance")

    p_ssh = sub.add_parser("ssh-info", help="SSH credentials for a running instance (decoupled from start)")
    p_ssh.add_argument("--instance", required=True)
    p_ssh.add_argument("--reveal-credentials", action="store_true", help="show real password (default: [REDACTED])")

    return parser


async def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "list":
        return await cmd_list(args)
    if args.command == "balance":
        return await cmd_balance()
    if args.command == "detail":
        return await cmd_detail(args)
    if args.command == "diagnose":
        return await cmd_diagnose(args)
    if args.command == "check-gpu":
        return await cmd_check_gpu(args)
    if args.command == "watch":
        return await cmd_watch(args)
    if args.command in ("start", "stop"):
        return await cmd_action(args, args.command)
    if args.command == "ssh-info":
        return await cmd_ssh_info(args)
    raise ValueError(f"unsupported command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not STATE_PATH.is_file():
        print(json.dumps(
            {"success": False, "error": f"storage state not found: {STATE_PATH}; run `autodlctl auth` first"},
            ensure_ascii=False, indent=2,
        ))
        return 1
    try:
        result = asyncio.run(_dispatch(args))
    except Exception as exc:
        result = {"success": False, "error": {"type": type(exc).__name__, "message": str(exc)}}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())