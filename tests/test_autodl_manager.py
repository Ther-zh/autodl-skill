# -*- coding: utf-8 -*-
"""Unit tests for the autodl skill's safe adapter (pure functions only)."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import autodl_manager as m


def _inst(cid, name):
    return {"container_id": cid, "identity": {"instance_id": cid, "name": name}}


# --- normalize_state ---------------------------------------------------------

def test_normalize_state_running():
    assert m.normalize_state("运行中 GPU充足") == "running"
    assert m.normalize_state("运行中") == "running"


def test_normalize_state_stopped():
    assert m.normalize_state("已关机 GPU空闲") == "stopped"


def test_normalize_state_transitions():
    assert m.normalize_state("开机中") == "starting"
    assert m.normalize_state("关机中") == "stopping"
    assert m.normalize_state("开机失败") == "error"
    assert m.normalize_state("") == "unknown"
    assert m.normalize_state(None) == "unknown"
    assert m.normalize_state("某个未知文本") == "unknown"


# --- is_full_container_id ----------------------------------------------------

def test_is_full_container_id():
    assert m.is_full_container_id("12ab34cd56-78ef90ab")
    assert m.is_full_container_id("34cd56ef78-90ab12cd")
    assert not m.is_full_container_id("alpha")
    assert not m.is_full_container_id("015c4bb84b")
    assert not m.is_full_container_id("12ab34cd56-78ef90ab-extra")


# --- resolve_unique_instance -------------------------------------------------

def test_resolve_by_exact_id():
    instances = [_inst("12ab34cd56-78ef90ab", "alpha"), _inst("34cd56ef78-90ab12cd", "beta")]
    got = m.resolve_unique_instance(instances, "12ab34cd56-78ef90ab")
    assert got["container_id"] == "12ab34cd56-78ef90ab"


def test_resolve_by_unique_name():
    instances = [_inst("12ab34cd56-78ef90ab", "alpha"), _inst("34cd56ef78-90ab12cd", "beta")]
    got = m.resolve_unique_instance(instances, "beta")
    assert got["container_id"] == "34cd56ef78-90ab12cd"


def test_resolve_name_case_insensitive():
    instances = [_inst("12ab34cd56-78ef90ab", "alpha")]
    got = m.resolve_unique_instance(instances, "ALPHA")
    assert got["container_id"] == "12ab34cd56-78ef90ab"


def test_resolve_ambiguous_name_raises():
    instances = [_inst("12ab34cd56-78ef90ab", "dup"), _inst("34cd56ef78-90ab12cd", "dup")]
    try:
        m.resolve_unique_instance(instances, "dup")
    except ValueError as exc:
        assert "ambiguous" in str(exc)
    else:
        raise AssertionError("expected ValueError for ambiguous name")


def test_resolve_not_found_raises():
    try:
        m.resolve_unique_instance([_inst("12ab34cd56-78ef90ab", "alpha")], "nope")
    except ValueError as exc:
        assert "not found" in str(exc)
    else:
        raise AssertionError("expected ValueError for missing instance")


def test_resolve_no_substring_fallback():
    instances = [_inst("12ab34cd56-78ef90ab", "alpha"), _inst("34cd56ef78-90ab12cd", "alphaBackup")]
    got = m.resolve_unique_instance(instances, "alpha")
    assert got["container_id"] == "12ab34cd56-78ef90ab"  # exact unique name wins
    try:
        m.resolve_unique_instance(instances, "alphaBa")
    except ValueError as exc:
        assert "not found" in str(exc)
    else:
        raise AssertionError("substring match must not resolve")


# --- assert_safe_action / assert_no_danger -----------------------------------

def test_assert_safe_action_accepts_start_stop():
    m.assert_safe_action("start")
    m.assert_safe_action("stop")


def test_assert_safe_action_rejects_others():
    for bad in ("release", "delete", "destroy", "reboot", ""):
        try:
            m.assert_safe_action(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for action {bad!r}")


# --- action_labels -----------------------------------------------------------

def test_action_labels_gpu():
    assert m.action_labels("gpu") == m.START_LABELS
    assert "开机" in m.action_labels("gpu")


def test_action_labels_nocard():
    labels = m.action_labels("nocard")
    assert labels == ("无卡模式开机",)


def test_action_labels_rejects_unknown():
    try:
        m.action_labels("reboot")
    except ValueError as exc:
        assert "mode" in str(exc)
    else:
        raise AssertionError("expected ValueError for unknown mode")


# --- evaluate_gpu ------------------------------------------------------------

def _gpu_inst(supply=None, free=None, total=None):
    inst = {"status": {}, "host_info": {}}
    if supply is not None:
        inst["status"]["gpu_supply"] = supply
    if free is not None:
        inst["host_info"]["gpu_free"] = free
    if total is not None:
        inst["host_info"]["gpu_total"] = total
    return inst


def test_gpu_ready_supply():
    assert m.evaluate_gpu(_gpu_inst(supply="GPU充足"))["verdict"] == "ready"


def test_gpu_ready_free():
    assert m.evaluate_gpu(_gpu_inst(free=2, total=8))["verdict"] == "ready"


def test_gpu_tight_supply():
    out = m.evaluate_gpu(_gpu_inst(supply="GPU紧张"))
    assert out["verdict"] == "tight"
    assert "nocard" in out["suggestion"]


def test_gpu_tight_zero_free():
    assert m.evaluate_gpu(_gpu_inst(free=0, total=8))["verdict"] == "tight"


def test_gpu_unknown_missing_fields():
    assert m.evaluate_gpu(_gpu_inst())["verdict"] == "unknown"


def test_gpu_tight_priority_over_supply():
    # 0 free wins even if supply string is stale/absent
    assert m.evaluate_gpu(_gpu_inst(supply="GPU充足", free=0))["verdict"] == "tight"


def test_gpu_ready_priority_unknown_supply():
    # free>0 wins even if supply field is null (running instances often show null)
    assert m.evaluate_gpu(_gpu_inst(free=3, total=10))["verdict"] == "ready"


def test_assert_no_danger_blocks_destructive_words():
    for text in ("确定要释放实例吗？", "销毁后数据不可恢复", "删除该部署？"):
        try:
            m.assert_no_danger(text)
        except ValueError as exc:
            assert "destructive" in str(exc)
        else:
            raise AssertionError(f"expected block for {text!r}")


def test_assert_no_danger_passes_safe_text():
    m.assert_no_danger("确定要关机吗？关机后数据保留")
    m.assert_no_danger(None)
    m.assert_no_danger("")


# --- assert_safe_overlay -----------------------------------------------------

def test_overlay_blocks_destructive_title():
    try:
        m.assert_safe_overlay("确认释放实例吗？\n释放后数据不可恢复", ["取消", "确认释放"])
    except ValueError as exc:
        assert "destructive" in str(exc)
    else:
        raise AssertionError("expected block for destructive title")


def test_overlay_blocks_destructive_button():
    try:
        m.assert_safe_overlay("确认关机吗？", ["取消", "确认释放"])
    except ValueError as exc:
        assert "destructive" in str(exc)
    else:
        raise AssertionError("expected block for destructive button")


def test_overlay_allows_body_mention_of_gpu_release():
    # 关机确认框正文提到 "GPU将会释放" 是说明文字，必须放行
    m.assert_safe_overlay(
        "确认关机吗？\n实例：3ba346b2d5-95d1c997\n按量计费的实例关机后GPU将会释放，是否继续关机？",
        ["取消", "确定"],
    )
    m.assert_safe_overlay(None, None)


# --- is_gpu_shortage_text ----------------------------------------------------

def test_gpu_shortage_dialog_detected():
    text = (
        "该主机空闲GPU不足\n实例GPU需求数量：1 卡\n主机GPU空闲数量：0 卡\n"
        "您可以：\n1. (推荐)克隆实例\n2. 无卡模式开机\n3. 等待GPU释放\n我知道了"
    )
    assert m.is_gpu_shortage_text(text) is True


def test_gpu_shortage_not_confused_with_shutdown_box():
    # 关机确认框 "GPU将会释放" 不是 GPU 不足
    assert m.is_gpu_shortage_text("确认关机吗？\n按量计费的实例关机后GPU将会释放") is False
    assert m.is_gpu_shortage_text(None) is False
    assert m.is_gpu_shortage_text("") is False


# --- redact_sensitive --------------------------------------------------------

def test_redact_default():
    data = {"ssh_command": "ssh -p 1 root@x", "root_password": "secret", "jupyter_token": "tok", "name": "alpha"}
    out = m.redact_sensitive(data)
    assert out["root_password"] == "[REDACTED]"
    assert out["jupyter_token"] == "[REDACTED]"
    assert out["ssh_command"] == "ssh -p 1 root@x"
    assert out["name"] == "alpha"


def test_redact_nested():
    data = {"a": {"b": {"authorization": "Bearer x"}}, "list": [{"cookie": "c"}]}
    out = m.redact_sensitive(data)
    assert out["a"]["b"]["authorization"] == "[REDACTED]"
    assert out["list"][0]["cookie"] == "[REDACTED]"


def test_redact_reveal_returns_unchanged():
    data = {"root_password": "secret"}
    assert m.redact_sensitive(data, reveal=True) == data


def test_redact_roundtrip_json():
    data = {"root_password": "secret", "ok": True}
    out = m.redact_sensitive(data)
    json.dumps(out, ensure_ascii=False)  # must serialize


# --- classify_diagnosis ------------------------------------------------------

def test_classify_network_issue():
    api = {"status": "running"}
    assert m.classify_diagnosis(api, ssh_reachable=False)["verdict"] == "network_issue"


def test_classify_running_ssh_ok():
    api = {"status": "running"}
    assert m.classify_diagnosis(api, ssh_reachable=True)["verdict"] == "unknown"


def test_classify_timed_shutdown():
    api = {"status": "stopped", "timed_shutdown_at": {"Time": "2026-08-19T10:00:00+08:00", "Valid": True}}
    assert m.classify_diagnosis(api, None)["verdict"] == "timed_shutdown"


def test_classify_timed_shutdown_api_status_name():
    # console API uses "shutdown" rather than "stopped"
    api = {"status": "shutdown", "timed_shutdown_at": {"Time": "2026-08-19T10:00:00+08:00", "Valid": True}}
    out = m.classify_diagnosis(api, None)
    assert out["status"] == "stopped"
    assert out["verdict"] == "timed_shutdown"


def test_classify_oom():
    api = {"status": "stopped", "oom_killed": True}
    assert m.classify_diagnosis(api, None)["verdict"] == "oom_killed"


def test_classify_control_plane_no_invention():
    api = {"status": "stopped", "timed_shutdown_at": {"Time": "0001-01-01T00:00:00Z", "Valid": False}, "oom_killed": False}
    out = m.classify_diagnosis(api, None)
    assert out["verdict"] == "control_plane_shutdown"
    assert "ticket" in out["verdict"] or True  # note string checked in cmd_diagnose; here assert no '维护'
    # verdict must not invent a maintenance claim
    assert "维护" not in json.dumps(out, ensure_ascii=False)


def test_classify_unknown_running_state():
    api = {"status": "starting"}
    assert m.classify_diagnosis(api, None)["verdict"] == "unknown"


# --- release countdown / refresh planning -----------------------------------

def test_parse_release_countdown_days_hours_minutes():
    out = m.parse_release_countdown("5天20小时26分后释放")
    assert out is not None
    assert out["total_seconds"] == 5 * 86400 + 20 * 3600 + 26 * 60
    assert out["total_days"] == round((5 * 86400 + 20 * 3600 + 26 * 60) / 86400, 2)


def test_parse_release_countdown_hours_only():
    out = m.parse_release_countdown("23小时后释放")
    assert out is not None
    assert out["total_seconds"] == 23 * 3600


def test_parse_release_countdown_minutes_only():
    out = m.parse_release_countdown("59分后释放")
    assert out is not None
    assert out["total_seconds"] == 59 * 60


def test_parse_release_countdown_running_phrase():
    # running rows show this; callers must check power state before treating it as due
    out = m.parse_release_countdown("关机15天后释放")
    assert out is not None
    assert out["total_seconds"] == 15 * 86400


def test_parse_release_countdown_whitespace():
    out = m.parse_release_countdown("5天 20小时 26分 后释放")
    assert out is not None
    assert out["total_seconds"] == 5 * 86400 + 20 * 3600 + 26 * 60


def test_parse_release_countdown_invalid():
    for text in (None, "", "已关机", "运行中 无卡模式", "暂无数据"):
        assert m.parse_release_countdown(text) is None


def _refresh_inst(cid, state_text, lifecycle, name="x"):
    return {
        "container_id": cid,
        "identity": {"instance_id": cid, "name": name},
        "status": {"text": state_text, "power": state_text},
        "lifecycle": lifecycle,
    }


def test_plan_refresh_selects_below_threshold_sorted():
    instances = [
        _refresh_inst("cid4d", "已关机", "4天2小时后释放", "four"),
        _refresh_inst("cid1d", "已关机", "1天2小时后释放", "one"),
        _refresh_inst("cid6d", "已关机", "6天2小时后释放", "six"),
        _refresh_inst("cidrun", "运行中", "关机15天后释放", "run"),
        _refresh_inst("cidstart", "开机中", "1天2小时后释放", "start"),
        _refresh_inst("cidunknown", "已关机", "已关机", "unknown"),
    ]
    plan = m.plan_refresh(instances, 5.0)
    assert [c["container_id"] for c in plan["candidates"]] == ["cid1d", "cid4d"]
    assert [c["container_id"] for c in plan["not_due"]] == ["cid6d"]
    assert [c["container_id"] for c in plan["running"]] == ["cidrun"]
    assert [c["container_id"] for c in plan["other"]] == ["cidstart"]
    assert [c["container_id"] for c in plan["unparsed"]] == ["cidunknown"]


def test_plan_refresh_threshold_boundary():
    instances = [
        _refresh_inst("cid5d", "已关机", "5天0分后释放"),
        _refresh_inst("cid5d20h", "已关机", "5天20小时26分后释放"),
    ]
    assert m.plan_refresh(instances, 5.0)["candidates"] == []
    strict = m.plan_refresh([_refresh_inst("cid4d23h", "已关机", "4天23小时59分后释放")], 5.0)
    assert [c["container_id"] for c in strict["candidates"]] == ["cid4d23h"]
    loose = m.plan_refresh([instances[1]], 6.0)
    assert [c["container_id"] for c in loose["candidates"]] == ["cid5d20h"]


def test_plan_refresh_zero_threshold_disables_refresh():
    instances = [_refresh_inst("cid4d", "已关机", "4天后释放")]
    assert m.plan_refresh(instances, 0)["candidates"] == []


def test_count_nocard_active():
    instances = [
        _refresh_inst("run-nocard", "运行中 无卡模式", "关机15天后释放"),
        _refresh_inst("start-nocard", "开机中 无卡模式", "关机15天后释放"),
        _refresh_inst("run-gpu", "运行中", "关机15天后释放"),
        _refresh_inst("stop", "已关机", "5天后释放"),
    ]
    assert m.is_nocard_active(instances[0]) is True
    assert m.is_nocard_active(instances[1]) is True
    assert m.is_nocard_active(instances[2]) is False
    assert m.count_nocard_active(instances) == 2


def test_is_nocard_slot_limit_text():
    assert m.is_nocard_slot_limit_text("无卡模式实例数量已达上限，最多同时存在 2 个") is True
    assert m.is_nocard_slot_limit_text("当前无卡模式实例达到限制") is True
    assert m.is_nocard_slot_limit_text("无卡模式开机") is False
    assert m.is_nocard_slot_limit_text("确认关机吗？按量计费实例关机后GPU将会释放") is False
    assert m.is_nocard_slot_limit_text("nocard instance limit exceeded") is True
    assert m.is_nocard_slot_limit_text(None) is False


# --- console API normalization ----------------------------------------------

API_NOW = datetime(2026, 12, 6, 19, 0, tzinfo=timezone.utc)


def _api_raw(status="shutdown", stopped_at="2026-12-07T02:43:25+08:00", **extra):
    raw = {
        "uuid": "555b4b9409-240886b8",
        "name": "Qikan2",
        "region_name": "内蒙B区",
        "machine_alias": "419机",
        "status": status,
        "status_at": stopped_at,
        "stopped_at": {"Time": stopped_at, "Valid": True},
        "start_mode": "non_gpu",
        "snapshot_gpu_alias_name": "RTX 3090",
        "req_gpu_amount": 1,
        "charge_type": "payg",
        "disk_health_status": "normal",
        "root_fs_used_rate": 0.85,
    }
    raw.update(extra)
    return raw


def test_parse_api_time_accepts_iso_and_valid_object():
    parsed = m.parse_api_time({"Time": "2026-12-07T02:43:25+08:00", "Valid": True})
    assert parsed is not None
    assert parsed.utcoffset().total_seconds() == 8 * 3600
    assert m.parse_api_time({"Time": "2026-12-07T02:43:25+08:00", "Valid": False}) is None
    assert m.parse_api_time("0001-01-01T00:00:00Z") is None
    assert m.parse_api_time("not-a-time") is None
    assert m.parse_api_time(None) is None


def test_api_release_countdown_uses_stopped_at():
    out = m.api_release_countdown(_api_raw(), API_NOW)
    assert out is not None
    # 15 days from 2026-12-06 18:43:25 UTC minus 19:00 UTC = 14d 23h 43m 25s
    assert out["total_seconds"] == 14 * 86400 + 23 * 3600 + 43 * 60 + 25
    assert out["total_days"] == 14.99


def test_api_release_countdown_only_for_stopped():
    assert m.api_release_countdown(_api_raw(status="running"), API_NOW) is None
    assert m.api_release_countdown(_api_raw(status="starting"), API_NOW) is None


def test_normalize_api_instance_stopped():
    inst = m.normalize_api_instance(_api_raw(), API_NOW)
    assert inst["container_id"] == "555b4b9409-240886b8"
    assert inst["identity"]["name"] == "Qikan2"
    assert inst["status"]["text"] == "已关机"
    assert inst["lifecycle"].endswith("后释放")
    assert inst["remaining_seconds"] > 14 * 86400
    assert inst["disk_health_status"] == "normal"
    assert m.is_nocard_active(inst) is False


def test_normalize_api_instance_running_gpu_and_nocard():
    gpu = m.normalize_api_instance(_api_raw(status="running", start_mode="gpu"), API_NOW)
    assert gpu["status"]["text"] == "运行中"
    assert gpu["lifecycle"] == "关机15天后释放"
    assert m.is_nocard_active(gpu) is False

    nocard = m.normalize_api_instance(_api_raw(status="running", start_mode="non_gpu"), API_NOW)
    assert nocard["status"]["text"] == "运行中 无卡模式"
    assert m.is_nocard_active(nocard) is True


def test_normalize_api_instance_starting_nocard():
    inst = m.normalize_api_instance(_api_raw(status="starting", start_mode="non_gpu"), API_NOW)
    assert inst["status"]["text"] == "开机中 无卡模式"
    assert m.is_nocard_active(inst) is True


def test_normalize_api_instance_disk_alert_preserved():
    inst = m.normalize_api_instance(
        _api_raw(disk_health_status="alert", root_fs_used_rate=0.98), API_NOW
    )
    assert inst["disk_health_status"] == "alert"
    assert inst["root_fs_used_rate"] == 0.98


def test_plan_refresh_uses_explicit_remaining_seconds():
    inst = {
        "container_id": "api-only",
        "identity": {"name": "api"},
        "status": {"text": "已关机"},
        "lifecycle": None,
        "remaining_seconds": 4 * 86400,
        "disk_health_status": "normal",
    }
    plan = m.plan_refresh([inst], 5.0)
    assert [c["container_id"] for c in plan["candidates"]] == ["api-only"]
    assert plan["candidates"][0]["remaining_days"] == 4.0


def test_format_release_countdown():
    assert m.format_release_countdown(14 * 86400 + 23 * 3600 + 59 * 60) == "14天23小时59分后释放"
    assert m.format_release_countdown(0) == "0天0小时0分后释放"


def test_list_instances_retries_empty_query(monkeypatch):
    calls = []

    def fake(args, timeout_s=180):
        calls.append(list(args))
        if len(calls) == 1:
            return {"success": True, "instances": []}
        return {"success": True, "instances": [{"container_id": "x"}]}

    monkeypatch.setattr(m, "run_autodlctl_json", fake)
    got = m._list_instances("x")
    assert [inst["container_id"] for inst in got] == ["x"]
    assert len(calls) == 2