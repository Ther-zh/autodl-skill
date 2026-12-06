# -*- coding: utf-8 -*-
"""Unit tests for the new autodl-safe CLI surface (no network)."""

import argparse

import pytest

from autodl_safe.cli import App, build_parser, cmd_profile
from autodl_safe.control_plane import ControlPlaneError
from autodl_safe.models import is_full_container_id
from autodl_safe.state import DB


def _subcommands(parser) -> set[str]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return set(action.choices.keys())
    return set()


def test_cli_subcommand_surface():
    cmds = _subcommands(build_parser())
    assert {
        "profile", "submit", "exec", "jobs", "status", "logs", "cancel",
        "upload", "download", "shell", "hold", "release", "lease",
        "supervisor", "doctor", "host-key",
    } <= cmds
    # legacy passthrough preserved
    assert {"list", "detail", "check-gpu", "diagnose", "start", "stop", "balance", "refresh"} <= cmds


def test_profile_add_requires_full_id(tmp_path):
    app = App(db_path=str(tmp_path / "t.db"))
    try:
        with pytest.raises(ValueError):
            cmd_profile(app, argparse.Namespace(action="add", alias="qikan",
                                                instance=None, mode="gpu"))
    finally:
        app.db.close()


def test_profile_add_rejects_non_container_id(tmp_path):
    app = App(db_path=str(tmp_path / "t.db"))
    try:
        with pytest.raises(ValueError):
            cmd_profile(app, argparse.Namespace(action="add", alias="q",
                                                instance="QiKan", mode="gpu"))
    finally:
        app.db.close()


def test_is_full_container_id_in_models():
    assert is_full_container_id("015c4bb84b-d1e7e35f")
    assert not is_full_container_id("QiKan")


def test_legacy_dispatch_detection():
    from autodl_safe.cli import is_legacy_command
    assert is_legacy_command(["start", "--instance", "015c4bb84b-d1e7e35f", "--confirm"])
    assert is_legacy_command(["balance"])
    assert not is_legacy_command(["exec", "qikan", "--", "echo", "hi"])


def test_exec_requires_command_parses_to_empty():
    args = build_parser().parse_args(["exec", "qikan"])
    assert args.command == []


def test_hold_requires_for():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["hold", "qikan"])


def test_resolve_instance_alias(tmp_path):
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.profiles.put(__import__("autodl_safe.models", fromlist=["Profile"]).Profile(
        alias="q", instance_id="015c4bb84b-d1e7e35f"))
    assert app.resolve_instance("q") == "015c4bb84b-d1e7e35f"
    assert app.resolve_instance("801e469571-2bdfd1c3") == "801e469571-2bdfd1c3"
    with pytest.raises(ValueError):
        app.resolve_instance("nope")
    app.db.close()


def test_ssh_for_no_credentials_and_not_running(tmp_path):
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))

    class FakePower:
        state_path = tmp_path / "state.json"

        def power_state(self, instance_id):
            return {"power": "已关机"}

    app.power = FakePower()  # type: ignore[assignment]
    from autodl_safe.ssh import AuthError
    with pytest.raises(AuthError):
        app.ssh_for("015c4bb84b-d1e7e35f")
    app.db.close()