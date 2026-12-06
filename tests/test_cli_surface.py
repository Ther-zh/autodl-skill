# -*- coding: utf-8 -*-
"""CLI surface characteristic tests — freeze the legacy command surface so the
migration to autodl_safe cannot silently break behavior."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import autodl_manager as legacy


def _subcommands(parser) -> set[str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices.keys())
    return set()


def _has_argument(parser, cmd: str, flag: str) -> bool:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            sub = action.choices.get(cmd)
            if sub is None:
                return False
            for opt in sub._actions:
                if flag in opt.option_strings:
                    return True
    return False


def test_legacy_subcommand_set_stable():
    cmds = _subcommands(legacy.build_parser())
    assert cmds == {
        "list", "detail", "check-gpu", "diagnose", "watch",
        "start", "stop", "balance", "ssh-info", "refresh",
    }


def test_legacy_write_gates_present():
    parser = legacy.build_parser()
    assert _has_argument(parser, "start", "--confirm")
    assert _has_argument(parser, "start", "--skip-gpu-check")
    assert _has_argument(parser, "start", "--mode")
    assert _has_argument(parser, "start", "--reveal-credentials")
    assert _has_argument(parser, "stop", "--confirm")
    assert _has_argument(parser, "start", "--instance")
    assert _has_argument(parser, "stop", "--instance")


def test_legacy_read_commands_exist():
    parser = legacy.build_parser()
    for cmd in ("list", "detail", "check-gpu", "diagnose", "watch", "balance"):
        assert cmd in _subcommands(parser)
    assert _has_argument(parser, "watch", "--interval")
    assert _has_argument(parser, "watch", "--max-runs")
    assert _has_argument(parser, "diagnose", "--instance")
    assert _has_argument(parser, "check-gpu", "--instance")


def test_refresh_command_is_confirm_free():
    parser = legacy.build_parser()
    assert "refresh" in _subcommands(parser)
    assert _has_argument(parser, "refresh", "--days")
    assert _has_argument(parser, "refresh", "--dry-run")
    assert _has_argument(parser, "refresh", "--max-instances")
    assert _has_argument(parser, "refresh", "--include-disk-alert")
    assert not _has_argument(parser, "refresh", "--confirm")


def test_legacy_list_filters_present():
    parser = legacy.build_parser()
    for flag in ("--query", "--status", "--limit", "--sort-by", "--gpu-model", "--site"):
        assert _has_argument(parser, "list", flag)


def test_legacy_action_helpers_importable():
    assert legacy.normalize_state("运行中") == "running"
    assert legacy.is_full_container_id("015c4bb84b-d1e7e35f")
    inst = {"status": {"gpu_supply": "GPU充足"}, "host_info": {"gpu_free": 2, "gpu_total": 8}}
    assert legacy.evaluate_gpu(inst)["verdict"] == "ready"


def test_package_version():
    from autodl_safe import __version__
    assert __version__.count(".") == 2