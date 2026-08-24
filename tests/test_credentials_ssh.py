# -*- coding: utf-8 -*-
"""Unit tests for credentials parsing/redaction and SSH TOFU/key logic
(no network, no keyring side effects — backends are injected fakes)."""

import pytest

from autodl_safe.credentials import CredentialError, CredentialStore, parse_ssh_command, redact
from autodl_safe.ssh import AuthError, Ssh, _shq, _load_host_keys


# --- parse_ssh_command ------------------------------------------------------

def test_parse_ssh_command_standard():
    r = parse_ssh_command("ssh -p 43384 root@connect.nmb2.seetacloud.com")
    assert r == {"port": 43384, "username": "root", "host": "connect.nmb2.seetacloud.com"}


def test_parse_ssh_command_no_port():
    r = parse_ssh_command("ssh root@example.com")
    assert r == {"port": 22, "username": "root", "host": "example.com"}


def test_parse_ssh_command_invalid():
    assert parse_ssh_command("") is None
    assert parse_ssh_command("scp -p 1 x@y") is None
    assert parse_ssh_command("not a command") is None


def test_redact_never_contains_password():
    assert "password" not in redact("ssh -p 1 root@host")
    assert redact("") == ""


# --- CredentialStore with fake backend --------------------------------------

class FakeKeyring:
    def __init__(self):
        self.data = {}

    def set_password(self, service, username, password):
        self.data[(service, username)] = password

    def get_password(self, service, username):
        return self.data.get((service, username))

    def delete_password(self, service, username):
        if (service, username) not in self.data:
            from keyring.errors import PasswordDeleteError
            raise PasswordDeleteError("missing")
        del self.data[(service, username)]


@pytest.fixture()
def store():
    return CredentialStore(backend=FakeKeyring())


def test_store_roundtrip(store):
    store.set("015c4bb84b-d1e7e35f", "ssh -p 43384 root@h", "secretpw")
    creds = store.get("015c4bb84b-d1e7e35f")
    assert creds["ssh_command"] == "ssh -p 43384 root@h"
    assert creds["ssh_password"] == "secretpw"


def test_store_missing_returns_none(store):
    assert store.get("unknown-id") is None
    assert store.has("unknown-id") is False


def test_store_delete(store):
    store.set("i1", "cmd", "pw")
    store.delete("i1")
    assert store.get("i1") is None
    store.delete("i1")  # idempotent


def test_store_requires_fields(store):
    with pytest.raises(CredentialError):
        store.set("i1", "", "pw")
    with pytest.raises(CredentialError):
        store.set("i1", "cmd", None)


# --- SSH TOFU / helpers -----------------------------------------------------

def test_load_host_keys_missing_file_ok(tmp_path):
    keys = _load_host_keys(tmp_path / "nope")
    assert len(keys) == 0


def test_shq_quoting():
    assert _shq("a'b") == "'a'\\''b'"
    assert _shq("plain") == "'plain'"


def test_tofu_policy_rejects_changed_key(tmp_path):
    import paramiko
    from autodl_safe.ssh import _TofuPolicy

    key1 = paramiko.RSAKey.generate(2048)
    key2 = paramiko.RSAKey.generate(2048)
    keys = _load_host_keys(tmp_path / "kh")
    keys.add("host:22", key1.get_name(), key1)

    policy = _TofuPolicy(keys)
    with pytest.raises(Exception) as exc:
        policy.missing_host_key(None, "host:22", key2)
    assert "changed" in str(exc.value).lower()


def test_tofu_policy_adds_first_time(tmp_path):
    import paramiko
    from autodl_safe.ssh import _TofuPolicy

    key = paramiko.RSAKey.generate(2048)
    keys = _load_host_keys(tmp_path / "kh")
    policy = _TofuPolicy(keys)
    policy.missing_host_key(None, "fresh:22", key)
    assert keys.check("fresh:22", key) is not None


def test_ssh_connect_network_error_raises_oserror(tmp_path):
    s = Ssh(host="127.0.0.1", port=1, username="root", ssh_password="x",
            known_hosts_path=tmp_path / "kh")
    with pytest.raises(OSError):
        s.connect(prefer_key=False, install_key=False)


def test_ssh_exec_before_connect_raises(tmp_path):
    s = Ssh(host="h", port=22, username="u", known_hosts_path=tmp_path / "kh")
    with pytest.raises(RuntimeError):
        s.exec_command("echo hi")