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
from datetime import datetime, timedelta, timezone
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
RELEASE_COUNTDOWN_RE = re.compile(
    r"(?:(\d+)\s*天)?\s*(?:(\d+)\s*(?:小时|时))?\s*(?:(\d+)\s*分)?\s*(?:(\d+)\s*秒)?\s*后释放"
)
NOCARD_INSTANCE_LIMIT = 2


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


def parse_release_countdown(text: str | None) -> dict[str, Any] | None:
    """Parse AutoDL's lifecycle cell, e.g. ``5天20小时26分后释放``.

    Returns ``None`` when the text is missing or is not a countdown. Running
    instances show ``关机15天后释放`` — that parses as 15 days, so callers must
    check the power state first (only stopped instances have a live release
    countdown).
    """
    normalized = normalize_space(text or "")
    if not normalized:
        return None
    match = RELEASE_COUNTDOWN_RE.search(normalized)
    if not match or not any(match.groups()):
        return None
    days, hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    return {
        "raw": normalized,
        "days": days,
        "hours": hours,
        "minutes": minutes,
        "seconds": seconds,
        "total_seconds": total,
        "total_days": round(total / 86400, 2),
    }


def parse_api_time(value: Any) -> datetime | None:
    """Parse an AutoDL API time (ISO string or ``{Time, Valid}`` object)."""
    if isinstance(value, dict):
        if not value.get("Valid"):
            return None
        value = value.get("Time")
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.year < 1970:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def api_release_countdown(raw: dict[str, Any], now: datetime | None = None) -> dict[str, Any] | None:
    """Compute the 15-day release countdown from a console API record.

    AutoDL starts the release timer at the shutdown timestamp; ``status_at``
    is a fallback for records where ``stopped_at`` is not populated.
    """
    status = (raw.get("status") or "").lower()
    if status not in ("shutdown", "stopped"):
        return None
    stopped = parse_api_time(raw.get("stopped_at")) or parse_api_time(raw.get("status_at"))
    if stopped is None:
        return None
    release_at = stopped + timedelta(days=15)
    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    remaining = int((release_at - now_dt).total_seconds())
    if remaining < 0:
        remaining = 0
    return {
        "stopped_at": stopped.isoformat(),
        "release_at": release_at.isoformat(),
        "total_seconds": remaining,
        "total_days": round(remaining / 86400, 2),
    }


def format_release_countdown(seconds: int) -> str:
    days, rem = divmod(max(0, int(seconds)), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    return f"{days}天{hours}小时{minutes}分后释放"


def normalize_api_instance(raw: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Map a console API record to the adapter's list-summary shape."""
    status = (raw.get("status") or "").lower()
    state_text = {
        "running": "运行中",
        "shutdown": "已关机",
        "stopped": "已关机",
        "starting": "开机中",
        "shutting_down": "关机中",
        "stopping": "关机中",
        "error": "开机失败",
    }.get(status, status or "unknown")
    start_mode = (raw.get("start_mode") or "").lower()
    if status in ("running", "starting", "shutting_down", "stopping") and start_mode == "non_gpu":
        state_text += " 无卡模式"

    countdown = api_release_countdown(raw, now) if status in ("shutdown", "stopped") else None
    gpu_model = raw.get("snapshot_gpu_alias_name") or raw.get("user_define_gpu_name") or None
    gpu_cards = raw.get("req_gpu_amount")
    spec = f"{gpu_model} * {gpu_cards}卡" if gpu_model and gpu_cards else gpu_model
    return {
        "container_id": raw.get("uuid"),
        "identity": {
            "site": raw.get("region_name"),
            "host": raw.get("machine_alias"),
            "instance_id": raw.get("uuid"),
            "name": raw.get("name"),
        },
        "status": {"text": state_text, "power": state_text, "gpu_supply": None},
        "gpu_model": gpu_model,
        "gpu_cards": gpu_cards,
        "spec": spec,
        "billing": "按量计费" if raw.get("charge_type") == "payg" else raw.get("charge_type"),
        "lifecycle": (
            format_release_countdown(countdown["total_seconds"])
            if countdown
            else ("关机15天后释放" if status == "running" else None)
        ),
        "remaining_seconds": countdown["total_seconds"] if countdown else None,
        "release_at": countdown["release_at"] if countdown else None,
        "disk_health_status": raw.get("disk_health_status"),
        "root_fs_used_rate": raw.get("root_fs_used_rate"),
        "start_mode": start_mode or None,
        "raw_status": status,
        "actions": {"labels": [], "keys": []},
    }


def is_nocard_active(inst: dict[str, Any]) -> bool:
    """True when an instance currently occupies a no-card-mode slot."""
    status = inst.get("status") or {}
    state_text = status.get("text") or status.get("power") or ""
    state = normalize_state(state_text)
    return state in ("running", "starting", "stopping") and "无卡" in f"{status.get('text') or ''} {status.get('power') or ''}"


def count_nocard_active(instances: list[dict[str, Any]]) -> int:
    return sum(1 for inst in instances if is_nocard_active(inst))


def is_nocard_slot_limit_text(text: str | None) -> bool:
    """Detect the platform dialog/API error for the 2-nocard-instance limit."""
    t = text or ""
    lower = t.lower()
    if "nocard" in lower and any(word in lower for word in ("limit", "max", "exceed")):
        return True
    if "无卡" not in t:
        return False
    return any(word in t for word in ("上限", "最多", "限制", "达到"))


def plan_refresh(instances: list[dict[str, Any]], threshold_days: float = 5.0) -> dict[str, Any]:
    """Split instances into refresh candidates and safe skips.

    A candidate is a STOPPED instance whose release countdown is below
    ``threshold_days``. Running instances are never touched: the 15-day
    release timer only runs while the instance is stopped.
    """
    if threshold_days < 0:
        raise ValueError("threshold_days must be >= 0")
    threshold_seconds = threshold_days * 86400.0
    candidates: list[dict[str, Any]] = []
    not_due: list[dict[str, Any]] = []
    unparsed: list[dict[str, Any]] = []
    running: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []

    for inst in instances:
        identity = inst.get("identity") or {}
        status = inst.get("status") or {}
        cid = inst.get("container_id") or identity.get("instance_id")
        state = normalize_state(status.get("text"))
        lifecycle = inst.get("lifecycle")
        explicit_seconds = inst.get("remaining_seconds")
        if isinstance(explicit_seconds, (int, float)):
            parsed = {
                "total_seconds": int(explicit_seconds),
                "total_days": round(int(explicit_seconds) / 86400, 2),
            }
        else:
            parsed = parse_release_countdown(lifecycle)
        entry: dict[str, Any] = {
            "container_id": cid,
            "name": identity.get("name"),
            "state": state,
            "lifecycle": lifecycle,
            "nocard": is_nocard_active(inst),
            "disk_health_status": inst.get("disk_health_status"),
            "root_fs_used_rate": inst.get("root_fs_used_rate"),
        }
        if parsed is not None:
            entry["remaining_days"] = parsed["total_days"]
            entry["remaining_seconds"] = parsed["total_seconds"]

        if state == "running":
            running.append(entry)
        elif state != "stopped":
            other.append(entry)
        elif parsed is None:
            unparsed.append(entry)
        elif parsed["total_seconds"] < threshold_seconds:
            candidates.append(entry)
        else:
            not_due.append(entry)

    candidates.sort(key=lambda item: item.get("remaining_seconds", 0))
    return {
        "threshold_days": threshold_days,
        "candidates": candidates,
        "not_due": not_due,
        "unparsed": unparsed,
        "running": running,
        "other": other,
    }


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
    instances: list[dict[str, Any]] = []
    # The visible-table collector can race the pagination widget and hide a
    # page-2 row. A targeted query must not fail just because of that race.
    for _attempt in range(2):
        data = run_autodlctl_json(args)
        if not data.get("success"):
            raise RuntimeError(f"list failed: {data.get('error') or data.get('reason')}")
        instances = data.get("instances", [])
        if instances or not query:
            return instances
    return instances


async def _fetch_api_instances(page) -> list[dict[str, Any]]:
    """Read every instance through the console's own fully-paginated API.

    The visible table's pagination widget races the first render; scraping it
    can silently return only page 1 (10 rows). The console API is the source
    of truth used by the page itself.
    """
    page_size = 100
    items: list[dict[str, Any]] = []
    for page_index in range(1, 21):
        payload = await page.evaluate(
            """
            async ({pageIndex, pageSize}) => {
              const token = localStorage.getItem('token');
              if (!token) return {code: 'NoToken', data: null, msg: 'localStorage.token missing'};
              const appVersion = localStorage.getItem('app_version') || 'v6.60.1';
              const r = await fetch('/api/v1/instance', {
                method: 'POST',
                headers: {
                  'Content-Type': 'application/json;charset=UTF-8',
                  'authorization': token,
                  'appversion': appVersion
                },
                credentials: 'include',
                body: JSON.stringify({
                  page_index: pageIndex,
                  page_size: pageSize,
                  status: [],
                  charge_type: [],
                  sub_name: '',
                  unbind_sub_user: false
                })
              });
              return await r.json();
            }
            """,
            {"pageIndex": page_index, "pageSize": page_size},
        )
        code = payload.get("code")
        if code != "Success":
            raise RuntimeError(
                f"console instance API failed: {code} {payload.get('msg') or ''}".strip()
            )
        batch = (payload.get("data") or {}).get("list") or []
        items.extend(batch)
        if len(batch) < page_size:
            break
    return items


async def _api_get_instance(page, cid: str) -> dict[str, Any] | None:
    payload = await page.evaluate(
        """
        async (cid) => {
          const token = localStorage.getItem('token');
          if (!token) return {code: 'NoToken', data: null, msg: 'localStorage.token missing'};
          const appVersion = localStorage.getItem('app_version') || 'v6.60.1';
          const r = await fetch('/api/v1/instance', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json;charset=UTF-8',
              'authorization': token,
              'appversion': appVersion
            },
            credentials: 'include',
            body: JSON.stringify({
              page_index: 1,
              page_size: 10,
              status: [],
              charge_type: [],
              name: cid,
              sub_name: '',
              unbind_sub_user: false
            })
          });
          return await r.json();
        }
        """,
        cid,
    )
    if payload.get("code") != "Success":
        raise RuntimeError(
            f"console instance API failed: {payload.get('code')} {payload.get('msg') or ''}".strip()
        )
    for item in (payload.get("data") or {}).get("list") or []:
        if item.get("uuid") == cid:
            return item
    return None


async def _api_power(page, cid: str, action: str, mode: str = "nocard") -> dict[str, Any]:
    """Call the console's power_on/power_off endpoint (same API the UI uses)."""
    if action not in ("start", "stop"):
        raise ValueError(f"unsupported action: {action}")
    endpoint = "power_on" if action == "start" else "power_off"
    return await page.evaluate(
        """
        async ({endpoint, cid, mode}) => {
          const token = localStorage.getItem('token');
          if (!token) return {code: 'NoToken', data: null, msg: 'localStorage.token missing'};
          const appVersion = localStorage.getItem('app_version') || 'v6.60.1';
          const body = {instance_uuid: cid};
          if (endpoint === 'power_on') {
            body.payload = (mode === 'nocard' ? 'non_gpu' : 'gpu');
          }
          const r = await fetch('/api/v1/instance/' + endpoint, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json;charset=UTF-8',
              'authorization': token,
              'appversion': appVersion
            },
            credentials: 'include',
            body: JSON.stringify(body)
          });
          return await r.json();
        }
        """,
        {"endpoint": endpoint, "cid": cid, "mode": mode},
    )


async def _wait_api_status(
    page,
    cid: str,
    targets: tuple[str, ...],
    timeout_s: int,
    interval_s: float = 3.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(1, timeout_s)
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        raw = await _api_get_instance(page, cid)
        if raw is not None:
            last = raw
            status = (raw.get("status") or "").lower()
            if status in targets:
                return raw
            # A start that falls back to shutdown/error will never reach
            # "running"; return immediately instead of burning the full timeout.
            if "running" in targets and status in ("shutdown", "stopped", "error", "shutting_down"):
                return raw
        await asyncio.sleep(interval_s)
    return last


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

    def schedule(resp):
        tasks.append(asyncio.create_task(handle(resp)))

    page.on("response", schedule)
    try:
        await page.reload(wait_until="domcontentloaded")
        await page.wait_for_timeout(4000)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        try:
            page.remove_listener("response", schedule)
        except Exception:
            pass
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
    box = page.locator(".el-message-box")
    labels: list[tuple[int, str]] = []
    for i in range(await box.count()):
        el = box.nth(i)
        try:
            if not await el.is_visible():
                continue
        except Exception:
            continue
        btns = el.get_by_role("button")
        for j in range(await btns.count()):
            try:
                labels.append((j, (await btns.nth(j).inner_text()).strip()))
            except Exception:
                labels.append((j, ""))
        for want in ("确定", "确认", "开机", "启动", "继续", "是"):
            for j, lab in labels:
                if want in lab:
                    await btns.nth(j).click()
                    return
        break
    raise RuntimeError(f"confirmation button not found in message box; buttons={labels}")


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


def _redacted_access() -> dict[str, Any]:
    return {
        "ssh_command": "[REDACTED]",
        "ssh_password": "[REDACTED]",
        "note": "rerun start with --reveal-credentials only if the user explicitly needs the SSH password",
    }


async def _perform_action_on_page(
    page,
    cid: str,
    action: str,
    mode: str,
    max_wait_s: int,
    reveal_credentials: bool = False,
) -> dict[str, Any]:
    """Run one start/stop action on an already-open instance-list page.

    Kept separate from ``cmd_action`` so ``refresh`` can reuse one browser
    session for many sequential nocard boot/stop cycles.
    """
    assert_safe_action(action)
    if not is_full_container_id(cid):
        raise ValueError("write ops require the exact container_id")
    await _fill_search(page, cid)
    rows = page.get_by_role("row").filter(has_text=cid)
    if await rows.count() != 1:
        raise RuntimeError(f"expected exactly 1 row for {cid}, found {await rows.count()}")
    row = rows.first
    row_text_before = normalize_space(await row.inner_text())

    # Re-check the row before clicking: a user (or another process) may have
    # changed the state since the list snapshot was taken.
    if action == "start" and "运行中" in row_text_before:
        return {
            "success": True,
            "container_id": cid,
            "action": action,
            "state": "running",
            "skipped": "already_running",
            "access": _redacted_access(),
        }
    if action == "stop" and "已关机" in row_text_before:
        return {
            "success": True,
            "container_id": cid,
            "action": action,
            "state": "stopped",
            "skipped": "already_stopped",
        }

    if action == "start":
        activated = await _activate_start(page, row, mode)
    else:
        btn = await _find_row_button(row, STOP_LABELS)
        activated = False
        if btn is not None:
            await btn.click()
            activated = True
    if not activated:
        hint = ""
        if action == "start" and mode == "gpu":
            hint = "; no 开机 button found — if the instance is GPU-starved it only offers 无卡模式开机, retry with --mode nocard"
        raise RuntimeError(f"action button not found in row for {cid}{hint}")

    box_text = await _wait_message_box(page)
    if box_text is not None:
        if action == "start" and mode == "nocard" and is_nocard_slot_limit_text(box_text.get("text")):
            await _dismiss_box(page)
            return {
                "success": True,
                "container_id": cid,
                "action": action,
                "mode": mode,
                "blocked": "nocard_slot_limit",
                "message": "平台提示无卡模式实例数量已达上限（同一时间最多 2 个），已中止开机",
            }
        if is_gpu_shortage_text(box_text.get("text")):
            await _dismiss_box(page)
            return {
                "success": True,
                "container_id": cid,
                "action": action,
                "mode": mode,
                "blocked": "gpu_unavailable",
                "message": "平台提示该主机空闲 GPU 不足，已中止开机；建议 --mode nocard 无卡模式开机或等待/换实例",
            }
        assert_safe_overlay(box_text.get("text"), box_text.get("buttons"))
        await _click_confirm(page)

    markers = RUNNING_MARKERS if action == "start" else STOPPED_MARKERS
    row_text = await _wait_row_state(page, cid, markers, timeout_s=max_wait_s)

    state = normalize_state(row_text)
    api = await _capture_api_state(page, cid)
    receipt: dict[str, Any] = {
        "success": True,
        "container_id": cid,
        "action": action,
        "mode": mode if action == "start" else None,
        "state": state,
        "started_at": (api.get("started_at") or {}).get("Time"),
        "stopped_at": (api.get("stopped_at") or {}).get("Time"),
        "status_at": api.get("status_at"),
    }
    if action == "start":
        if reveal_credentials:
            from autodlctl.page_ops import copy_running_instance_credentials
            credentials = await copy_running_instance_credentials(page, row)
            receipt["access"] = credentials
        else:
            receipt["access"] = _redacted_access()
    return receipt


async def cmd_action(args: argparse.Namespace, action: str) -> dict[str, Any]:
    from autodlctl.commands.instances import wait_for_instance_list_ready
    from autodlctl.runtime import browser_page

    assert_safe_action(action)
    if not is_full_container_id(args.instance):
        raise ValueError(
            "write ops require the exact container_id (e.g. 015c4bb84b-d1e7e35f); "
            "run `list` first and copy the id"
        )
    cid = args.instance

    try:
        instances = _list_instances(query=cid)
        inst = resolve_unique_instance(instances, cid)
    except ValueError:
        # The visible-table list can race pagination and silently hide an
        # instance that does exist. The UI action below re-checks the row, so
        # proceed with an unknown precheck state instead of failing outright.
        inst = None
    if inst is not None:
        current_text = (inst.get("status") or {}).get("text") or ""
        current_state = normalize_state(current_text)
    else:
        current_state = "unknown"

    if action == "start" and current_state == "running":
        if getattr(args, "reveal_credentials", False):
            # fetch credentials for already-running instance (decoupled from start)
            return await _fetch_running_credentials(cid)
        return {"success": True, "container_id": cid, "skipped": "already_running", "state": current_state}
    if action == "stop" and current_state == "stopped":
        return {"success": True, "container_id": cid, "skipped": "already_stopped", "state": current_state}

    mode = getattr(args, "mode", "gpu")
    if (
        action == "start"
        and mode == "gpu"
        and not getattr(args, "skip_gpu_check", False)
        and inst is not None
    ):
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
        return await _perform_action_on_page(
            page,
            cid,
            action,
            getattr(args, "mode", "gpu"),
            args.max_wait_s,
            getattr(args, "reveal_credentials", False),
        )


async def cmd_refresh(args: argparse.Namespace) -> dict[str, Any]:
    """Refresh stopped instances whose release countdown is nearly over.

    Uses the console's own instance API for planning and power actions. The
    API is fully paginated and exposes ``stopped_at``/``start_mode`` directly,
    so refresh does not depend on the visible table's pagination widget (which
    can race and silently return only the first page).

    AutoDL releases a stopped instance after 15 days without a boot. A nocard
    boot followed by a shutdown resets that timer. The platform allows at most
    two nocard instances at a time, so this command refreshes one instance at a
    time and refuses to start when two nocard slots are already occupied.
    """
    from autodlctl.commands.instances import wait_for_instance_list_ready
    from autodlctl.runtime import browser_page

    threshold_days = float(args.days)
    if threshold_days < 0:
        raise ValueError("--days must be >= 0")
    if args.max_instances is not None and args.max_instances < 1:
        raise ValueError("--max-instances must be >= 1")
    if args.start_wait_s < 1 or args.stop_wait_s < 1:
        raise ValueError("--start-wait-s and --stop-wait-s must be >= 1")

    report: dict[str, Any] = {
        "success": True,
        "threshold_days": threshold_days,
        "dry_run": bool(args.dry_run),
        "refreshed": [],
        "failed": [],
        "skipped": [],
        "blocked": None,
    }

    async with browser_page(
        headless=True, timeout_ms=120000, storage_state_path=str(STATE_PATH)
    ) as (_ctx, page):
        await page.goto(LIST_URL, wait_until="domcontentloaded")
        await wait_for_instance_list_ready(page, timeout_ms=120000)

        try:
            raw_instances = await _fetch_api_instances(page)
        except Exception as exc:
            report["blocked"] = "api_unavailable"
            report["all_ok"] = False
            report["message"] = (
                f"控制台实例 API 读取失败：{type(exc).__name__}: {exc}；"
                "若为 AuthorizeFailed/NoToken，请重新登录 "
                "`autodlctl auth --headless false --pause-seconds 150`"
            )
            return report

        now = datetime.now(timezone.utc)
        instances = [normalize_api_instance(raw, now) for raw in raw_instances]
        plan = plan_refresh(instances, threshold_days)
        nocard_active = count_nocard_active(instances)
        candidates = list(plan["candidates"])
        report.update({
            "total_instances": len(instances),
            "nocard_active": nocard_active,
            "nocard_limit": NOCARD_INSTANCE_LIMIT,
            "counts": {
                "total": len(instances),
                "candidates": len(plan["candidates"]),
                "not_due": len(plan["not_due"]),
                "running": len(plan["running"]),
                "unparsed": len(plan["unparsed"]),
                "other": len(plan["other"]),
            },
            "candidates": candidates,
            "disk_warnings": [
                {
                    "container_id": entry.get("container_id"),
                    "name": entry.get("name"),
                    "root_fs_used_rate": entry.get("root_fs_used_rate"),
                }
                for entry in candidates
                if entry.get("disk_health_status") == "alert"
            ],
        })

        # A nearly full system disk is a real boot hazard: AutoDL's shutdown
        # dialog warns that the instance may never boot again. Skip it by
        # default; the user can clean the disk or explicitly override.
        disk_alert_candidates = [
            entry for entry in candidates if entry.get("disk_health_status") == "alert"
        ]
        if not args.include_disk_alert:
            candidates = [
                entry for entry in candidates if entry.get("disk_health_status") != "alert"
            ]
            for skipped in disk_alert_candidates:
                report["skipped"].append({**skipped, "reason": "disk_alert"})
        disk_alert_skipped = bool(disk_alert_candidates) and not args.include_disk_alert
        report["candidates"] = candidates
        report["counts"]["candidates"] = len(candidates)
        report["counts"]["disk_alert"] = len(disk_alert_candidates)

        if args.max_instances is not None and len(candidates) > args.max_instances:
            for skipped in candidates[args.max_instances:]:
                report["skipped"].append({**skipped, "reason": "max_instances"})
            candidates = candidates[: args.max_instances]
            report["candidates"] = candidates
            report["counts"]["candidates"] = len(candidates)

        if args.dry_run:
            report["message"] = f"dry run: {len(candidates)} instance(s) would be refreshed"
            report["all_ok"] = not disk_alert_skipped
            return report

        if not candidates:
            if disk_alert_candidates:
                report["message"] = (
                    "所有临期实例都处于磁盘预警（disk_alert），已跳过；"
                    "请先清理磁盘，或显式使用 --include-disk-alert"
                )
            else:
                report["message"] = "no stopped instance is below the refresh threshold"
            report["all_ok"] = not disk_alert_skipped
            return report

        if nocard_active >= NOCARD_INSTANCE_LIMIT:
            report["blocked"] = "nocard_slot_limit"
            report["all_ok"] = False
            report["message"] = (
                f"当前已有 {nocard_active} 个无卡模式实例（上限 {NOCARD_INSTANCE_LIMIT}），"
                "刷新未执行；请先释放一个无卡实例后重试"
            )
            return report

        for index, candidate in enumerate(candidates, 1):
            cid = candidate.get("container_id")
            label = candidate.get("name") or cid
            base = dict(candidate)
            if not cid or not is_full_container_id(cid):
                report["failed"].append({**base, "stage": "validate", "error": "invalid container_id"})
                continue

            # Fresh full list before each start: re-check the state and the
            # account-wide nocard slot count, never trust the initial snapshot.
            try:
                all_raw = await _fetch_api_instances(page)
                all_now = [normalize_api_instance(raw, datetime.now(timezone.utc)) for raw in all_raw]
            except Exception as exc:
                report["failed"].append({
                    **base,
                    "stage": "precheck",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                report["blocked"] = "api_unavailable"
                report["message"] = "刷新前重新读取实例 API 失败，已中止剩余刷新"
                break

            current = next((inst for inst in all_now if inst.get("container_id") == cid), None)
            nocard_active = count_nocard_active(all_now)
            if current is None:
                report["failed"].append({**base, "stage": "precheck", "error": "instance disappeared"})
                continue
            current_state = normalize_state((current.get("status") or {}).get("text"))
            if current_state == "running":
                report["skipped"].append({**base, "reason": "already_running"})
                continue
            if current_state != "stopped":
                report["skipped"].append({**base, "reason": f"state_{current_state}"})
                continue
            if current.get("disk_health_status") == "alert" and not args.include_disk_alert:
                report["skipped"].append({
                    **base,
                    "reason": "disk_alert",
                    "disk_health_status": "alert",
                    "root_fs_used_rate": current.get("root_fs_used_rate"),
                })
                continue
            if nocard_active >= NOCARD_INSTANCE_LIMIT:
                report["blocked"] = "nocard_slot_limit"
                report["message"] = (
                    f"刷新 {label} 前检测到已有 {nocard_active} 个无卡模式实例"
                    f"（上限 {NOCARD_INSTANCE_LIMIT}），已中止剩余刷新"
                )
                break

            base.update({
                "before_lifecycle": current.get("lifecycle"),
                "before_seconds": current.get("remaining_seconds"),
                "disk_health_status": current.get("disk_health_status"),
                "root_fs_used_rate": current.get("root_fs_used_rate"),
                "disk_warning": current.get("disk_health_status") == "alert",
            })

            print(
                f"[refresh] ({index}/{len(candidates)}) {label} {cid} "
                f"remaining={base.get('remaining_days')}d -> nocard start",
                file=sys.stderr,
                flush=True,
            )
            try:
                start_resp = await _api_power(page, cid, "start", "nocard")
            except Exception as exc:
                report["failed"].append({
                    **base,
                    "stage": "start",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                continue
            if start_resp.get("code") != "Success":
                message = str(start_resp.get("msg") or start_resp.get("code") or "power_on failed")
                report["failed"].append({
                    **base,
                    "stage": "start",
                    "api_code": start_resp.get("code"),
                    "error": message,
                })
                if is_nocard_slot_limit_text(message):
                    report["blocked"] = "nocard_slot_limit"
                    report["message"] = message
                    break
                continue

            try:
                running_raw = await _wait_api_status(page, cid, ("running",), args.start_wait_s)
            except Exception as exc:
                report["failed"].append({
                    **base,
                    "stage": "start",
                    "error": f"polling failed: {type(exc).__name__}: {exc}",
                    "left_running_warning": True,
                })
                report["blocked"] = "start_poll_failed"
                report["message"] = "开机状态轮询失败，已中止剩余刷新；请人工确认该实例状态"
                break

            running_status = (running_raw.get("status") or "").lower()
            if running_status != "running":
                report["failed"].append({
                    **base,
                    "stage": "start",
                    "error": f"start did not reach running (last status={running_status or 'unknown'})",
                    "last_status": running_status or "unknown",
                })
                if running_status in ("starting", "shutting_down"):
                    report["blocked"] = "start_timeout"
                    report["message"] = "开机未在超时内进入运行中，已中止剩余刷新；请人工确认该实例状态"
                    break
                continue

            if (running_raw.get("start_mode") or "").lower() == "gpu":
                # Safety: refresh must never consume a GPU. Stop immediately.
                try:
                    await _api_power(page, cid, "stop")
                except Exception:
                    pass
                report["failed"].append({
                    **base,
                    "stage": "start",
                    "error": "unexpected gpu start_mode for nocard refresh",
                    "left_running_warning": False,
                })
                report["blocked"] = "unexpected_gpu_mode"
                report["message"] = "实例以 GPU 模式启动，与 nocard 刷新意图不符，已尝试关机并中止"
                break

            print(f"[refresh] {label} {cid} is running -> stop", file=sys.stderr, flush=True)
            stop_resp: dict[str, Any] = {}
            try:
                stop_resp = await _api_power(page, cid, "stop")
                stopped_raw = await _wait_api_status(page, cid, ("shutdown", "stopped"), args.stop_wait_s)
                stopped_status = (stopped_raw.get("status") or "").lower()
                if stopped_status not in ("shutdown", "stopped"):
                    await asyncio.sleep(3)
                    stop_resp = await _api_power(page, cid, "stop")
                    stopped_raw = await _wait_api_status(page, cid, ("shutdown", "stopped"), args.stop_wait_s)
                    stopped_status = (stopped_raw.get("status") or "").lower()
            except Exception as exc:
                report["failed"].append({
                    **base,
                    "stage": "stop",
                    "error": f"{type(exc).__name__}: {exc}",
                    "left_running_warning": True,
                })
                report["blocked"] = "stop_failed"
                report["message"] = "关机请求/轮询失败，已中止剩余刷新（避免无卡实例越积越多）"
                break

            if stopped_status not in ("shutdown", "stopped"):
                report["failed"].append({
                    **base,
                    "stage": "stop",
                    "error": f"stop did not confirm shutdown (last status={stopped_status or 'unknown'})",
                    "api_code": stop_resp.get("code"),
                    "left_running_warning": True,
                })
                report["blocked"] = "stop_failed"
                report["message"] = "关机未确认完成，已中止剩余刷新（避免无卡实例越积越多）"
                break

            after = api_release_countdown(stopped_raw, datetime.now(timezone.utc))
            before_seconds = base.get("before_seconds") or 0
            entry = {
                **base,
                "started_at": (running_raw.get("started_at") or {}).get("Time"),
                "stopped_at": (stopped_raw.get("stopped_at") or {}).get("Time"),
                "after_lifecycle": format_release_countdown(after["total_seconds"]) if after else None,
                "after_days": after["total_days"] if after else None,
                "reset_verified": bool(after and after["total_seconds"] > before_seconds + 60),
            }
            if not entry["reset_verified"]:
                entry["warning"] = "开机+关机后释放倒计时未见明显增加，请人工确认刷新是否生效"
            report["refreshed"].append(entry)
            print(f"[refresh] {label} {cid} refreshed", file=sys.stderr, flush=True)

    refreshed = len(report["refreshed"])
    failed = len(report["failed"])
    skipped = len(report["skipped"])
    unverified = [entry for entry in report["refreshed"] if not entry.get("reset_verified")]
    report["all_ok"] = (
        failed == 0
        and not report.get("blocked")
        and not unverified
        and not disk_alert_skipped
    )
    report["summary"] = {
        "refreshed": refreshed,
        "failed": failed,
        "skipped": skipped,
        "unverified": len(unverified),
        "nocard_active_before": report.get("nocard_active"),
        "threshold_days": threshold_days,
    }
    if "message" not in report:
        report["message"] = f"refreshed {refreshed}, failed {failed}, skipped {skipped}"
    return report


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

    p_refresh = sub.add_parser(
        "refresh",
        help="Refresh stopped instances whose release countdown is below --days (nocard boot + stop)",
    )
    p_refresh.add_argument(
        "--days",
        type=float,
        default=5.0,
        help="refresh when remaining release time is below this many days (default: 5)",
    )
    p_refresh.add_argument(
        "--dry-run",
        action="store_true",
        help="show the refresh plan only; no power actions",
    )
    p_refresh.add_argument(
        "--max-instances",
        type=int,
        default=None,
        help="cap how many instances are refreshed in one run",
    )
    p_refresh.add_argument(
        "--include-disk-alert",
        action="store_true",
        help=(
            "also refresh instances whose system disk is nearly full "
            "(disk_health_status=alert); AutoDL warns shutdown may make them unbootable"
        ),
    )
    p_refresh.add_argument(
        "--start-wait-s",
        type=int,
        default=300,
        help="max seconds to wait for nocard boot to reach 运行中 (default: 300)",
    )
    p_refresh.add_argument(
        "--stop-wait-s",
        type=int,
        default=180,
        help="max seconds to wait for shutdown to reach 已关机 (default: 180)",
    )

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
    if args.command == "refresh":
        return await cmd_refresh(args)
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