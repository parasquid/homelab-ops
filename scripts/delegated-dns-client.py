#!/usr/bin/python3
"""Certbot auth/cleanup hook for a pinned SSH delegated DNS-01 helper."""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable


DEFAULT_CONFIG = pathlib.Path("/etc/delegated-dns/client.json")
DOMAIN_RE = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z"
)
DIGEST_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}\Z")
KEY_RE = re.compile(r"ssh-ed25519 ([A-Za-z0-9+/]+={0,2})(?: [^\r\n]*)?\Z")


class ClientError(Exception):
    """A safe-to-report client-hook failure."""


def normalize_domain(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ClientError(f"invalid {label}")
    normalized = value.rstrip(".").lower()
    if not DOMAIN_RE.fullmatch(normalized):
        raise ClientError(f"invalid {label}")
    return normalized


def validate_digest(value: object) -> str:
    if not isinstance(value, str) or not DIGEST_RE.fullmatch(value):
        raise ClientError("invalid Certbot validation value")
    try:
        decoded = base64.urlsafe_b64decode(value + "=")
    except Exception as exc:
        raise ClientError("invalid Certbot validation value") from exc
    if len(decoded) != 32 or base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != value:
        raise ClientError("invalid Certbot validation value")
    return value


def domain_matches(certbot_domain: object, configured_hostname: str) -> bool:
    if not isinstance(certbot_domain, str):
        return False
    domain = certbot_domain.strip().lower().rstrip(".")
    if domain.startswith("*."):
        domain = domain[2:]
    try:
        domain = normalize_domain(domain, "Certbot domain")
    except ClientError:
        return False
    return domain == configured_hostname


@dataclass(frozen=True)
class ClientConfig:
    hostname: str
    ssh_host: str
    ssh_user: str
    identity_file: pathlib.Path
    known_hosts: pathlib.Path
    ssh_port: int = 22

    @classmethod
    def from_mapping(cls, value: object) -> "ClientConfig":
        required = {"hostname", "ssh_host", "ssh_user", "identity_file", "known_hosts"}
        optional = {"ssh_port"}
        if not isinstance(value, dict) or not required <= set(value) or set(value) - required - optional:
            raise ClientError("client configuration has missing or unknown keys")
        hostname = normalize_domain(value["hostname"], "configured hostname")
        host = value["ssh_host"]
        if not isinstance(host, str) or not host or len(host) > 253:
            raise ClientError("invalid SSH host")
        try:
            address = ipaddress.ip_address(host)
            if address.version != 4:
                raise ClientError("SSH host must use a DNS name or IPv4 address")
            host = str(address)
        except ValueError:
            host = normalize_domain(host, "SSH host")
        user = value["ssh_user"]
        if not isinstance(user, str) or not USER_RE.fullmatch(user):
            raise ClientError("invalid SSH user")
        identity_file = _absolute_path(value["identity_file"], "SSH identity file")
        known_hosts = _absolute_path(value["known_hosts"], "known_hosts file")
        port = value.get("ssh_port", 22)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ClientError("invalid SSH port")
        return cls(hostname, host, user, identity_file, known_hosts, port)


def _absolute_path(value: object, label: str) -> pathlib.Path:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or any(char.isspace() or char == "," for char in value)
    ):
        raise ClientError(f"{label} must be an absolute path")
    path = pathlib.Path(value)
    if ".." in path.parts:
        raise ClientError(f"invalid {label}")
    return path


def _read_protected_file(path: pathlib.Path, mode: int, max_size: int = 65536) -> bytes:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != mode:
            raise ClientError("client file ownership or mode is invalid")
        if info.st_size > max_size:
            raise ClientError("client file is too large")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ClientError("client file cannot be opened") from exc
    try:
        opened = os.fstat(fd)
        if (opened.st_ino, opened.st_dev) != (info.st_ino, info.st_dev):
            raise ClientError("client file changed while opening")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(max_size + 1)
    finally:
        os.close(fd)
    if len(raw) > max_size:
        raise ClientError("client file is too large")
    return raw


def _validate_known_hosts(config: ClientConfig, raw: bytes) -> None:
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ClientError("known_hosts file is not valid ASCII") from exc
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    host_token = config.ssh_host if config.ssh_port == 22 else f"[{config.ssh_host}]:{config.ssh_port}"
    if len(lines) != 1:
        raise ClientError("known_hosts must contain one exact pinned host key")
    fields = lines[0].split()
    if len(fields) < 3 or fields[0] != host_token or fields[1] != "ssh-ed25519":
        raise ClientError("known_hosts does not pin the configured SSH host")
    match = KEY_RE.fullmatch(" ".join(fields[1:]))
    if match is None:
        raise ClientError("known_hosts contains an unsupported host key")
    try:
        blob = base64.b64decode(match.group(1), validate=True)
    except ValueError as exc:
        raise ClientError("known_hosts contains a malformed host key") from exc
    if len(blob) < 4:
        raise ClientError("known_hosts contains a malformed host key")
    algorithm_length = int.from_bytes(blob[:4], "big")
    key_length_offset = 4 + algorithm_length
    if (
        blob[4:key_length_offset] != b"ssh-ed25519"
        or len(blob) != key_length_offset + 4 + 32
        or int.from_bytes(blob[key_length_offset : key_length_offset + 4], "big") != 32
    ):
        raise ClientError("known_hosts contains a mismatched key type")


def load_client_config(path: pathlib.Path = DEFAULT_CONFIG) -> ClientConfig:
    if os.geteuid() != 0:
        raise ClientError("Certbot hook must run as root")
    raw = _read_protected_file(path, 0o600)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ClientError("client configuration is not valid JSON") from exc
    config = ClientConfig.from_mapping(value)
    _read_protected_file(config.identity_file, 0o600, max_size=1024 * 1024)
    known_hosts = _read_protected_file(config.known_hosts, 0o600)
    _validate_known_hosts(config, known_hosts)
    return config


def validate_certbot_environment(environment: dict[str, str], config: ClientConfig) -> str:
    if not domain_matches(environment.get("CERTBOT_DOMAIN"), config.hostname):
        raise ClientError("Certbot requested a hostname outside this delegated identity")
    return validate_digest(environment.get("CERTBOT_VALIDATION"))


class CertbotHook:
    def __init__(self, config: ClientConfig, run: Callable = subprocess.run):
        self.config = config
        self.run_process = run

    def command(self, action: str) -> list[str]:
        if action not in {"present", "cleanup"}:
            raise ClientError("unsupported hook operation")
        config = self.config
        return [
            "/usr/bin/ssh",
            "-F",
            "/dev/null",
            "-T",
            "-p",
            str(config.ssh_port),
            "-i",
            str(config.identity_file),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "UserKnownHostsFile=" + str(config.known_hosts),
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "HostKeyAlgorithms=ssh-ed25519",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "IdentityAgent=none",
            "-o",
            "ForwardAgent=no",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "RequestTTY=no",
            "-o",
            "ControlMaster=no",
            "-o",
            "ControlPath=none",
            "-o",
            "PasswordAuthentication=no",
            "-o",
            "KbdInteractiveAuthentication=no",
            "-o",
            "PreferredAuthentications=publickey",
            "-o",
            "ProxyCommand=none",
            "-o",
            "ProxyJump=none",
            config.ssh_user + "@" + config.ssh_host,
            action,
        ]

    def run(self, action: str, digest: str) -> None:
        if action not in {"present", "cleanup"}:
            raise ClientError("unsupported hook operation")
        digest = validate_digest(digest)
        try:
            result = self.run_process(
                self.command(action),
                input=(digest + "\n").encode("ascii"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=180,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ClientError("delegated DNS SSH operation failed") from exc
        if result.returncode != 0:
            raise ClientError("delegated DNS SSH operation failed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("present", "cleanup"))
    args = parser.parse_args(argv)
    try:
        config = load_client_config()
        digest = validate_certbot_environment(os.environ, config)
        CertbotHook(config).run(args.operation, digest)
    except ClientError as exc:
        print("delegated-dns: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
