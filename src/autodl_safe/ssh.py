"""autodl_safe.ssh — Paramiko SSH/SFTP with TOFU host-key verification.

TOFU: the first connection records the host key into a per-user known_hosts
file; any later change of the key hard-fails with HostKeyChanged (caller must
explicitly run `host-key trust --replace` to accept a new key).

Auth strategy: prefer the local SSH key (auto-installed on first password
login), fall back to the keyring password. Auth failures raise AuthError and
must never trigger power actions.
"""

from __future__ import annotations

import os
import socket
import tempfile
from pathlib import Path
from typing import Any

import paramiko

KNOWN_HOSTS_DIR = Path.home() / ".autodl-safe"
KNOWN_HOSTS_FILE = KNOWN_HOSTS_DIR / "known_hosts"
LOCAL_KEY_PATH = Path.home() / ".ssh" / "id_ed25519"


class AuthError(RuntimeError):
    pass


class HostKeyChanged(RuntimeError):
    pass


def _load_host_keys(path: Path | None = None) -> paramiko.HostKeys:
    keys = paramiko.HostKeys()
    p = path or KNOWN_HOSTS_FILE
    if p.is_file():
        try:
            keys.load(str(p))
        except Exception:
            pass  # corrupt file -> start fresh
    return keys


class Ssh:
    """Thin Paramiko wrapper with TOFU and key-first auth."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        ssh_password: str | None = None,
        local_key: Path | None = None,
        known_hosts_path: Path | None = None,
        connect_timeout: float = 15.0,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.username = username
        self.ssh_password = ssh_password
        self.local_key = local_key or LOCAL_KEY_PATH
        self.known_hosts_path = known_hosts_path or KNOWN_HOSTS_FILE
        self.connect_timeout = connect_timeout
        self.client: paramiko.SSHClient | None = None

    # -- connection -------------------------------------------------------

    def connect(self, prefer_key: bool = True, install_key: bool = True) -> None:
        """Establish an SSH session. Raises AuthError on auth failure,
        HostKeyChanged on TOFU violation, OSError on network issues."""
        client = paramiko.SSHClient()
        keys = _load_host_keys(self.known_hosts_path)
        client.set_missing_host_key_policy(_TofuPolicy(keys))
        client._host_keys = keys

        errors: list[str] = []
        attempts: list[tuple[str, Any]] = []

        if prefer_key and self.local_key.is_file():
            try:
                client.connect(
                    self.host, port=self.port, username=self.username,
                    key_filename=str(self.local_key),
                    timeout=self.connect_timeout, banner_timeout=20,
                    auth_timeout=20, look_for_keys=False, allow_agent=False,
                )
                self.client = client
                self._save_host_keys(keys)
                return
            except (paramiko.AuthenticationException, paramiko.SSHException) as exc:
                errors.append(f"key: {exc}")
                attempts.append(("key", exc))
            except (socket.error, EOFError) as exc:
                errors.append(f"network: {exc}")
                attempts.append(("network", exc))

        if self.ssh_password:
            try:
                client.connect(
                    self.host, port=self.port, username=self.username,
                    password=self.ssh_password,
                    timeout=self.connect_timeout, banner_timeout=20,
                    auth_timeout=20, look_for_keys=False, allow_agent=False,
                )
                self.client = client
                self._save_host_keys(keys)
                if install_key and prefer_key:
                    self.install_public_key()
                return
            except (paramiko.AuthenticationException, paramiko.SSHException) as exc:
                errors.append(f"password: {exc}")
                attempts.append(("password", exc))
            except (socket.error, EOFError) as exc:
                errors.append(f"network: {exc}")
                attempts.append(("network", exc))

        self.client = None
        if attempts and attempts[-1][0] == "network":
            raise OSError(f"SSH unreachable {self.host}:{self.port}: {errors[-1]}")
        raise AuthError(f"SSH auth failed for {self.username}@{self.host}:{self.port} ({'; '.join(errors)})")

    def _save_host_keys(self, keys: paramiko.HostKeys) -> None:
        self.known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
        with self._atomic_write(self.known_hosts_path) as fh:
            keys.save(fh)

    @staticmethod
    def _atomic_write(path: Path):
        class _Ctx:
            def __init__(self, target: Path):
                self.target = target
                self.fd = tempfile.TemporaryFile(mode="w+", encoding="utf-8")

            def __enter__(self):
                return self.fd

            def __exit__(self, *exc):
                self.fd.flush()
                self.fd.seek(0)
                content = self.fd.read()
                self.fd.close()
                if not exc[0]:
                    self.target.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self.target.with_suffix(".tmp")
                    tmp.write_text(content, encoding="utf-8")
                    tmp.replace(self.target)
                return False

        return _Ctx(path)

    # -- commands ---------------------------------------------------------

    def exec_command(self, command: str, timeout: float = 30.0) -> tuple[int, str, str]:
        if self.client is None:
            raise RuntimeError("not connected")
        stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout, get_pty=False)
        out = _read_limited(stdout, 2 * 1024 * 1024)
        err = _read_limited(stderr, 256 * 1024)
        code = stdout.channel.recv_exit_status()
        return code, out, err

    def exec_raw(self, command: str, timeout: float = 30.0) -> int:
        if self.client is None:
            raise RuntimeError("not connected")
        stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
        return stdout.channel.recv_exit_status()

    def read_remote_file(self, path: str, max_bytes: int = 2 * 1024 * 1024) -> str:
        if self.client is None:
            raise RuntimeError("not connected")
        sftp = self.client.open_sftp()
        try:
            with sftp.open(path, "rb") as fh:
                return fh.read(max_bytes).decode("utf-8", "replace")
        except FileNotFoundError:
            return ""
        finally:
            sftp.close()

    def sftp_put(self, local_path: str | Path, remote_path: str) -> None:
        if self.client is None:
            raise RuntimeError("not connected")
        sftp = self.client.open_sftp()
        try:
            sftp.put(str(local_path), remote_path)
        finally:
            sftp.close()

    def sftp_get(self, remote_path: str, local_path: str | Path) -> None:
        if self.client is None:
            raise RuntimeError("not connected")
        sftp = self.client.open_sftp()
        try:
            sftp.get(remote_path, str(local_path))
        finally:
            sftp.close()

    # -- key management ---------------------------------------------------

    def install_public_key(self) -> bool:
        """Install the local public key into remote ~/.ssh/authorized_keys.
        Returns True if newly installed, False if already authorized."""
        if not self.local_key.is_file():
            self._generate_key()
        pub = (self.local_key.with_suffix(".pub")).read_text(encoding="utf-8").strip()
        marker = pub.split(" ")[1] if len(pub.split(" ")) > 1 else pub
        check = f"grep -qF {_shq(marker)} ~/.ssh/authorized_keys 2>/dev/null || echo MISSING"
        code, _, err = self.exec_command(check)
        if code != 0 or "MISSING" not in err:
            return False  # already authorized (or check failed safely -> assume present)
        cmd = (
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            f"grep -qF {_shq(marker)} ~/.ssh/authorized_keys 2>/dev/null || "
            f"echo {_shq(pub)} >> ~/.ssh/authorized_keys && "
            "chmod 600 ~/.ssh/authorized_keys"
        )
        code, _, err2 = self.exec_command(cmd)
        if code != 0:
            raise AuthError(f"failed to install public key: {err2[:300]}")
        return True

    def _generate_key(self) -> None:
        self.local_key.parent.mkdir(parents=True, exist_ok=True)
        key = paramiko.RSAKey.generate(2048)
        key.write_private_key_file(str(self.local_key))
        with self.local_key.with_suffix(".pub").open("w", encoding="utf-8") as fh:
            fh.write(f"{key.get_name()} {key.get_base64()} {os.environ.get('USERNAME', 'autodl-safe')}\n")

    def close(self) -> None:
        if self.client is not None:
            try:
                self.client.close()
            finally:
                self.client = None

    def __enter__(self) -> "Ssh":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class _TofuPolicy(paramiko.MissingHostKeyPolicy):
    """AutoAdd on first contact; hard-fail if a known host's key changes."""

    def __init__(self, host_keys: paramiko.HostKeys) -> None:
        self._host_keys = host_keys

    def missing_host_key(self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey) -> None:
        if self._host_keys.lookup(hostname):
            raise HostKeyChanged(
                f"host key for {hostname} changed! Refusing to connect. "
                "Run `adl host-key trust --replace --instance <ID>` only if you trust the new key."
            )
        self._host_keys.add(hostname, key.get_name(), key)


def _read_limited(channel, limit: int) -> str:
    chunks = []
    total = 0
    while True:
        try:
            chunk = channel.read(65536)
        except Exception:
            break
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            chunks.append(chunk[: max(0, limit - (total - len(chunk)))])
            break
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", "replace")


def _shq(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"