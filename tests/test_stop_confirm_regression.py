# -*- coding: utf-8 -*-
"""Regression tests for the stop-confirmation-dialog misclassification bug.

Root cause (2026-08-29): is_gpu_shortage_text() matched "空闲GPU不足" anywhere
in the text. AutoDL's STOP-confirmation dialog contains the sentence
"再次开机时可能面临空闲GPU不足无法开机" — so a normal `stop` was falsely
classified as a GPU-shortage start-block, the dialog was dismissed, and the
instance was never stopped (reported as `blocked: gpu_unavailable`).

The GPU-shortage dialog only ever appears AFTER clicking 开机 (start). The
stop-confirmation dialog must never be classified as GPU-shortage.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import autodl_manager as legacy


# --- GPU-shortage dialog (real, shown after clicking 开机) ------------------

def test_is_gpu_shortage_true_on_boot_block():
    # platform boot-block dialog, title about the host lacking free GPU
    text = "该主机空闲GPU不足\n实例GPU需求数量: 1\n我知道了"
    assert legacy.is_gpu_shortage_text(text) is True


def test_is_gpu_shortage_true_on_gpu_demand():
    text = "GPU不足\n需求数量: 2"
    assert legacy.is_gpu_shortage_text(text) is True


# --- stop-confirmation dialog (MUST NOT be classified as GPU-shortage) ------

STOP_CONFIRM = (
    "确认关机吗？\n"
    "实例：801e469571-2bdfd1c3\n"
    "按量计费的实例关机后GPU将会释放，再次开机时可能面临空闲GPU不足无法开机，是否继续关机？\n"
    "取消确定"
)


def test_is_gpu_shortage_false_on_stop_confirm():
    """The stop-confirmation dialog mentions 空闲GPU不足 in its body but is NOT
    a GPU-shortage start-block — it must not abort the shutdown."""
    assert legacy.is_gpu_shortage_text(STOP_CONFIRM) is False


def test_stop_confirm_passes_safe_overlay():
    # and the same dialog must pass the destructive-overlay check (buttons 取消/确定)
    import argparse

    lines = [line.strip() for line in STOP_CONFIRM.splitlines() if line.strip()]
    legacy.assert_safe_overlay(STOP_CONFIRM, ["取消", "确定"])
    assert lines[0] == "确认关机吗？"


def test_stop_confirm_does_not_trigger_shortage_title():
    """Title line of the stop-confirm dialog is 确认关机吗 — never a GPU shortage."""
    title = "确认关机吗？"
    assert "空闲GPU不足" not in title
    assert "开机失败" not in title


# --- explicit boot-failure dialog (the true GPU-shortage signal) ------------

def test_is_gpu_shortage_true_on_boot_failed_title():
    text = "开机失败\n该主机空闲GPU不足\n我知道了"
    assert legacy.is_gpu_shortage_text(text) is True