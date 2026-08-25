# -*- coding: utf-8 -*-
"""Tests for ssh-info command and credential refresh bugs.

These tests document the known failures that caused the "agent asks for
password" incident on 2026-08-25:
  1. _refresh_credentials called async function synchronously (coroutine object)
  2. ssh_for did not re-parse endpoint after credential refresh
  3. No standalone ssh-info command existed
  4. start --reveal-credentials skipped on already_running
"""

import asyncio
import inspect
from pathlib import Path

import pytest

from autodl_safe.cli import App, build_parser, cmd_ssh_info
from autodl_safe.credentials import CredentialStore, parse_ssh_command
from autodl_safe.ssh import AuthError
from autodl_safe.state import DB

# --- helpers ---------------------------------------------------------------

IID = "801e469571-2bdfd1c3"  # valid container_id format


class FakeKeyring:
    def __init__(self):
        self.data = {}

    def set_password(self, service, username, password):
        self.data[(service, username)] = password

    def get_password(self, service, username):
        return self.data.get((service, username))

    def delete_password(self, service, username):
        self.data.pop((service, username), None)


class FakePower:
    def __init__(self, power_map=None, creds_map=None):
        self.power_map = power_map or {}
        self.creds_map = creds_map or {}
        self.state_path = Path("NUL")

    def power_state(self, instance_id):
        p = self.power_map.get(instance_id, "已关机")
        return {"power": p, "text": p}

    def list_instances(self, query=None):
        return []

    def _legacy(self, args, timeout_s=300):
        return {"success": True}


# --- test: _refresh_credentials is truly async-safe ------------------------

def test_refresh_credentials_calls_asyncio_run(monkeypatch, tmp_path):
    """_refresh_credentials must use asyncio.run(), not bare call."""
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.power = FakePower(creds_map={})
    app.cred = CredentialStore(backend=FakeKeyring())

    called_with = []

    async def fake_fetch(instance_id, state_path):
        called_with.append((instance_id, state_path))
        return {"ssh_command": "ssh -p 22193 root@h", "ssh_password": "pw"}

    monkeypatch.setattr("autodl_safe.cli.fetch_console_credentials", fake_fetch)

    result = app._refresh_credentials(IID)
    assert called_with == [(IID, str(app.power.state_path))]
    assert result["ssh_command"] == "ssh -p 22193 root@h"
    assert result["ssh_password"] == "pw"
    app.db.close()


def test_refresh_credentials_not_coroutine(monkeypatch, tmp_path):
    """_refresh_credentials must NOT return a coroutine object."""
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.power = FakePower()
    app.cred = CredentialStore(backend=FakeKeyring())

    async def fake_fetch(instance_id, state_path):
        return {"ssh_command": "ssh -p 22193 root@h", "ssh_password": "pw"}

    monkeypatch.setattr("autodl_safe.cli.fetch_console_credentials", fake_fetch)

    result = app._refresh_credentials(IID)
    assert not inspect.iscoroutine(result), "_refresh_credentials returned a coroutine!"
    assert isinstance(result, dict)
    app.db.close()


# --- test: ssh_for re-parses endpoint after refresh -----------------------

def test_ssh_for_reparses_endpoint_after_refresh(monkeypatch, tmp_path):
    """After refresh, ssh_for must use the NEW host/port, not the stale one."""
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.power = FakePower(power_map={IID: "运行中"})
    kr = FakeKeyring()
    app.cred = CredentialStore(backend=kr)

    # stale keyring entry: old port 43384
    app.cred.set(IID, "ssh -p 43384 root@connect.nmb2.seetacloud.com", "oldpw")

    refresh_calls = []
    connect_calls = []

    async def fake_fetch(instance_id, state_path):
        refresh_calls.append(instance_id)
        return {"ssh_command": "ssh -p 22193 root@connect.nmb2.seetacloud.com", "ssh_password": "newpw"}

    monkeypatch.setattr("autodl_safe.cli.fetch_console_credentials", fake_fetch)

    class FakeSsh:
        def __init__(self, **kw):
            self.host = kw.get("host")
            self.port = kw.get("port")
            self.username = kw.get("username")
            self.ssh_password = kw.get("ssh_password")

        def connect(self, prefer_key=True, install_key=True):
            connect_calls.append({"host": self.host, "port": self.port, "password": self.ssh_password})
            if self.port == 43384:
                raise AuthError("auth failed on old port")

        def close(self):
            pass

    monkeypatch.setattr("autodl_safe.cli.Ssh", FakeSsh)

    ssh = app.ssh_for(IID)
    # should have refreshed (stale keyring existed) and used new port
    assert refresh_calls == [IID]
    assert ssh.port == 22193
    assert ssh.ssh_password == "newpw"
    app.db.close()


def test_ssh_for_refreshes_on_auth_failure(monkeypatch, tmp_path):
    """When stored password fails, ssh_for should refresh once and retry."""
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.power = FakePower(power_map={IID: "运行中"})
    kr = FakeKeyring()
    app.cred = CredentialStore(backend=kr)
    app.cred.set(IID, "ssh -p 22193 root@h", "wrongpw")

    refresh_calls = []

    async def fake_fetch(instance_id, state_path):
        refresh_calls.append(instance_id)
        return {"ssh_command": "ssh -p 22193 root@h", "ssh_password": "correctpw"}

    monkeypatch.setattr("autodl_safe.cli.fetch_console_credentials", fake_fetch)

    attempt_passwords = []

    class FakeSsh:
        def __init__(self, **kw):
            self.host = kw.get("host")
            self.port = kw.get("port")
            self.ssh_password = kw.get("ssh_password")

        def connect(self, prefer_key=True, install_key=True):
            attempt_passwords.append(self.ssh_password)
            if self.ssh_password == "wrongpw":
                raise AuthError("wrong password")

        def close(self):
            pass

    monkeypatch.setattr("autodl_safe.cli.Ssh", FakeSsh)

    ssh = app.ssh_for(IID)
    assert refresh_calls == [IID]
    assert attempt_passwords == ["wrongpw", "correctpw"]
    app.db.close()


def test_ssh_for_refreshes_on_network_error(monkeypatch, tmp_path):
    """When stored endpoint is unreachable (OSError), refresh and retry."""
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.power = FakePower(power_map={IID: "运行中"})
    kr = FakeKeyring()
    app.cred = CredentialStore(backend=kr)
    app.cred.set(IID, "ssh -p 43384 root@h", "pw")

    refresh_calls = []

    async def fake_fetch(instance_id, state_path):
        refresh_calls.append(instance_id)
        return {"ssh_command": "ssh -p 22193 root@h", "ssh_password": "pw"}

    monkeypatch.setattr("autodl_safe.cli.fetch_console_credentials", fake_fetch)

    connect_ports = []

    class FakeSsh:
        def __init__(self, **kw):
            self.port = kw.get("port")

        def connect(self, prefer_key=True, install_key=True):
            connect_ports.append(self.port)
            if self.port == 43384:
                raise OSError("connection refused")

        def close(self):
            pass

    monkeypatch.setattr("autodl_safe.cli.Ssh", FakeSsh)

    ssh = app.ssh_for(IID)
    assert refresh_calls == [IID]
    assert connect_ports == [43384, 22193]
    app.db.close()


# --- test: ssh-info command surface ----------------------------------------

def test_ssh_info_in_legacy_parser():
    parser = build_parser()
    from autodl_safe.cli import is_legacy_command
    # ssh-info is NOT a legacy command
    assert not is_legacy_command(["ssh-info", "--instance", "x"])


def test_ssh_info_subcommand_exists():
    parser = build_parser()
    subs = set()
    for action in parser._actions:
        if hasattr(action, "choices") and action.choices:
            subs.update(action.choices.keys())
    assert "ssh-info" in subs


def test_ssh_info_requires_instance():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["ssh-info"])


def test_ssh_info_default_redacts(monkeypatch, tmp_path):
    """ssh-info must NOT print the password by default."""
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.power = FakePower(power_map={IID: "运行中"})
    app.cred = CredentialStore(backend=FakeKeyring())
    app.cred.set(IID, "ssh -p 22193 root@h", "secretpw")

    import argparse
    args = argparse.Namespace(instance=IID, reveal_credentials=False, refresh=False)
    result = cmd_ssh_info(app, args)
    assert result["success"] is True
    assert result["ssh_password"] == "[REDACTED]"
    assert "22193" in result["ssh_command"]
    app.db.close()


def test_ssh_info_reveal_shows_password(monkeypatch, tmp_path):
    """ssh-info --reveal-credentials shows the real password."""
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.power = FakePower(power_map={IID: "运行中"})
    app.cred = CredentialStore(backend=FakeKeyring())
    app.cred.set(IID, "ssh -p 22193 root@h", "secretpw")

    import argparse
    args = argparse.Namespace(instance=IID, reveal_credentials=True, refresh=False)
    result = cmd_ssh_info(app, args)
    assert result["ssh_password"] == "secretpw"
    app.db.close()


def test_ssh_info_refreshes_when_stale(monkeypatch, tmp_path):
    """ssh-info --refresh fetches from console even if keyring has data."""
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.power = FakePower(power_map={IID: "运行中"})
    app.cred = CredentialStore(backend=FakeKeyring())
    app.cred.set(IID, "ssh -p 43384 root@h", "oldpw")

    refresh_calls = []

    async def fake_fetch(instance_id, state_path):
        refresh_calls.append(instance_id)
        return {"ssh_command": "ssh -p 22193 root@h", "ssh_password": "newpw"}

    monkeypatch.setattr("autodl_safe.cli.fetch_console_credentials", fake_fetch)

    import argparse
    args = argparse.Namespace(instance=IID, reveal_credentials=False, refresh=True)
    result = cmd_ssh_info(app, args)
    assert refresh_calls == [IID]
    assert "22193" in result["ssh_command"]
    app.db.close()


def test_ssh_info_not_running_raises(monkeypatch, tmp_path):
    """ssh-info on a stopped instance raises (no SSH credentials exist)."""
    db = DB(tmp_path / "t.db")
    app = App(db_path=str(tmp_path / "t.db"))
    app.power = FakePower(power_map={IID: "已关机"})
    app.cred = CredentialStore(backend=FakeKeyring())

    import argparse
    args = argparse.Namespace(instance=IID, reveal_credentials=False, refresh=False)
    with pytest.raises(Exception):
        cmd_ssh_info(app, args)
    app.db.close()