#!/usr/bin/python3
"""Restricted Cloudflare TXT helper for one delegated ACME DNS-01 identity."""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterator


DEFAULT_CONFIG = pathlib.Path("/etc/delegated-dns/client.json")
MAX_STDIN = 128
API_ROOT = "https://api.cloudflare.com/client/v4"
MARKER_PREFIX = "delegated-dns-01:"
DOMAIN_RE = re.compile(
    r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z"
)
DIGEST_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")


class HelperError(Exception):
    """A safe-to-report operational failure."""


def normalize_domain(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise HelperError(f"invalid {label}")
    normalized = value.rstrip(".").lower()
    if not DOMAIN_RE.fullmatch(normalized):
        raise HelperError(f"invalid {label}")
    return normalized


def normalize_owner(value: object) -> str:
    if not isinstance(value, str):
        raise HelperError("invalid TXT owner")
    normalized = value.rstrip(".").lower()
    prefix = "_acme-challenge."
    if not normalized.startswith(prefix):
        raise HelperError("invalid TXT owner")
    normalize_domain(normalized[len(prefix) :], "TXT owner hostname")
    return normalized


def normalize_txt_content(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        value = value[1:-1]
        if '"' in value:
            return None
    elif '"' in value:
        return None
    return value


def validate_digest(value: object) -> str:
    if not isinstance(value, str) or not DIGEST_RE.fullmatch(value):
        raise HelperError("invalid ACME challenge digest")
    try:
        decoded = base64.urlsafe_b64decode(value + "=")
    except Exception as exc:
        raise HelperError("invalid ACME challenge digest") from exc
    if len(decoded) != 32 or base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != value:
        raise HelperError("invalid ACME challenge digest")
    return value


def parse_request(command: str, raw: bytes) -> tuple[str, str]:
    if command not in {"present", "cleanup"}:
        raise HelperError("unsupported operation")
    if len(raw) > MAX_STDIN:
        raise HelperError("challenge input is too large")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise HelperError("challenge input must be ASCII") from exc
    if text.endswith("\n"):
        text = text[:-1]
    if "\n" in text or "\r" in text:
        raise HelperError("challenge input must contain one value")
    return command, validate_digest(text)


@dataclass(frozen=True)
class ServerConfig:
    zone_id: str
    hostname: str
    token_file: pathlib.Path
    state_dir: pathlib.Path
    propagation_timeout_seconds: float = 120.0
    poll_interval_seconds: float = 2.0

    @classmethod
    def from_mapping(cls, value: object) -> "ServerConfig":
        required = {"zone_id", "hostname", "token_file", "state_dir"}
        optional = {"propagation_timeout_seconds", "poll_interval_seconds"}
        if not isinstance(value, dict) or not required <= set(value) or set(value) - required - optional:
            raise HelperError("server configuration has missing or unknown keys")
        zone_id = value["zone_id"]
        if not isinstance(zone_id, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", zone_id):
            raise HelperError("invalid Cloudflare zone ID")
        hostname = normalize_domain(value["hostname"], "configured hostname")
        token_file = _absolute_path(value["token_file"], "token file")
        state_dir = _absolute_path(value["state_dir"], "state directory")
        try:
            timeout = float(value.get("propagation_timeout_seconds", 120.0))
            interval = float(value.get("poll_interval_seconds", 2.0))
        except (TypeError, ValueError) as exc:
            raise HelperError("invalid propagation timing") from exc
        if not 1 <= timeout <= 600 or not 0.1 <= interval <= 10:
            raise HelperError("propagation timing is outside its allowed range")
        return cls(zone_id.lower(), hostname, token_file, state_dir, timeout, interval)


def _absolute_path(value: object, label: str) -> pathlib.Path:
    if not isinstance(value, str) or not value.startswith("/"):
        raise HelperError(f"{label} must be an absolute path")
    path = pathlib.Path(value)
    if ".." in path.parts:
        raise HelperError(f"invalid {label}")
    return path


def _read_json(path: pathlib.Path, *, uid: int, mode: int, gid_ok: Callable[[int], bool]) -> object:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != mode:
            raise HelperError("protected file ownership or mode is invalid")
        if not gid_ok(info.st_gid):
            raise HelperError("protected file group is invalid")
        if info.st_size > 65536:
            raise HelperError("protected file is too large")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise HelperError("protected file cannot be opened") from exc
    try:
        opened = os.fstat(fd)
        if (opened.st_ino, opened.st_dev) != (info.st_ino, info.st_dev):
            raise HelperError("protected file changed while opening")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(65537)
    finally:
        os.close(fd)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HelperError("protected file is not valid JSON") from exc


def load_server_config(path: pathlib.Path = DEFAULT_CONFIG) -> ServerConfig:
    groups = set(os.getgroups()) | {os.getegid()}
    value = _read_json(path, uid=0, mode=0o640, gid_ok=lambda gid: gid in groups)
    return ServerConfig.from_mapping(value)


def read_token(path: pathlib.Path) -> str:
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 8192
        ):
            raise HelperError("Cloudflare token file ownership or mode is invalid")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise HelperError("Cloudflare token file cannot be opened") from exc
    try:
        opened = os.fstat(fd)
        if (opened.st_ino, opened.st_dev) != (info.st_ino, info.st_dev):
            raise HelperError("Cloudflare token file changed while opening")
        raw = os.read(fd, 8193)
    finally:
        os.close(fd)
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise HelperError("Cloudflare token file is not valid ASCII") from exc
    if not token or any(char.isspace() for char in token):
        raise HelperError("Cloudflare token file is empty or malformed")
    return token


class CloudflareClient:
    def __init__(self, token: str, timeout: float = 20.0):
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, body: object | None = None) -> object:
        url = API_ROOT + path
        data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "delegated-dns-01/1",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise HelperError("Cloudflare API request failed") from exc
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HelperError("Cloudflare API request failed") from exc
        if not isinstance(payload, dict) or payload.get("success") is not True:
            raise HelperError("Cloudflare API rejected the request")
        return payload.get("result")

    def zone_details(self, zone_id: str) -> dict:
        result = self._request("GET", "/zones/" + urllib.parse.quote(zone_id, safe=""))
        if not isinstance(result, dict):
            raise HelperError("Cloudflare zone could not be read")
        return result

    def list_txt(self, zone_id: str, name: str) -> list[dict]:
        query = urllib.parse.urlencode({"type": "TXT", "name": name, "per_page": "100"})
        payload = self._request(
            "GET", "/zones/" + urllib.parse.quote(zone_id, safe="") + "/dns_records?" + query
        )
        if not isinstance(payload, list):
            raise HelperError("Cloudflare TXT lookup failed")
        if len(payload) >= 100:
            raise HelperError("Cloudflare TXT lookup returned too many records")
        return [
            record
            for record in payload
            if isinstance(record, dict)
            and record.get("type") == "TXT"
            and _same_owner(record.get("name"), name)
        ]

    def create_txt(self, zone_id: str, name: str, content: str, comment: str) -> dict:
        result = self._request(
            "POST",
            "/zones/" + urllib.parse.quote(zone_id, safe="") + "/dns_records",
            {"type": "TXT", "name": name, "content": content, "ttl": 120, "proxied": False, "comment": comment},
        )
        if not isinstance(result, dict):
            raise HelperError("Cloudflare TXT creation failed")
        return result

    def get_record(self, zone_id: str, record_id: str) -> dict | None:
        result = self._request(
            "GET",
            "/zones/" + urllib.parse.quote(zone_id, safe="") + "/dns_records/" + urllib.parse.quote(record_id, safe=""),
        )
        if result is not None and not isinstance(result, dict):
            raise HelperError("Cloudflare TXT lookup failed")
        return result

    def delete_record(self, zone_id: str, record_id: str) -> None:
        result = self._request(
            "DELETE",
            "/zones/" + urllib.parse.quote(zone_id, safe="") + "/dns_records/" + urllib.parse.quote(record_id, safe=""),
        )
        if not isinstance(result, dict) or result.get("id") != record_id:
            raise HelperError("Cloudflare TXT deletion failed")


def _check_state_dir(path: pathlib.Path) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise HelperError("state directory cannot be inspected") from exc
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise HelperError("state directory ownership or mode is invalid")


class StateStore:
    def __init__(self, directory: pathlib.Path):
        self.directory = directory
        self.path = directory / "state.json"
        self.lock_path = directory / "state.lock"

    @contextlib.contextmanager
    def locked(self) -> Iterator[dict]:
        _check_state_dir(self.directory)
        try:
            fd = os.open(
                self.lock_path,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError as exc:
            raise HelperError("state lock cannot be opened") from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise HelperError("state lock ownership or mode is invalid")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield self._load()
        finally:
            os.close(fd)

    def _load(self) -> dict:
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return {"version": 1, "entries": {}}
        except OSError as exc:
            raise HelperError("state file cannot be inspected") from exc
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > 1024 * 1024
        ):
            raise HelperError("state file ownership or mode is invalid")
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            opened = os.fstat(fd)
            if (opened.st_ino, opened.st_dev) != (info.st_ino, info.st_dev):
                raise HelperError("state file changed while opening")
            with os.fdopen(fd, "rb") as stream:
                value = json.loads(stream.read(1024 * 1024 + 1).decode("utf-8"))
        except HelperError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HelperError("state file cannot be read") from exc
        if (
            not isinstance(value, dict)
            or value.get("version") != 1
            or not isinstance(value.get("entries"), dict)
            or set(value) != {"version", "entries"}
        ):
            raise HelperError("state file format is invalid")
        return value

    def save(self, value: dict) -> None:
        raw = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        name = ".state." + str(os.getpid()) + "." + secrets.token_hex(8) + ".tmp"
        temporary = self.directory / name
        try:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(temporary, self.path)
            directory_fd = os.open(self.directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as exc:
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise HelperError("state file cannot be saved") from exc


def _same_owner(value: object, owner: str) -> bool:
    try:
        return normalize_owner(value) == normalize_owner(owner)
    except HelperError:
        return False


def _record_matches(record: object, owner: str, digest: str, marker: str) -> bool:
    if not isinstance(record, dict):
        return False
    try:
        return (
            record.get("type") == "TXT"
            and normalize_owner(record.get("name")) == owner
            and normalize_txt_content(record.get("content")) == digest
            and record.get("comment") == marker
            and isinstance(record.get("id"), str)
            and bool(record.get("id"))
        )
    except HelperError:
        return False


class Dns01Helper:
    def __init__(
        self,
        config: ServerConfig,
        api: CloudflareClient,
        verify_visible: Callable[[list[str], str, str, float, float], bool] | None = None,
    ):
        self.config = config
        self.api = api
        self.verify_visible = verify_visible or wait_for_authoritative_txt
        self.store = StateStore(config.state_dir)

    def _zone(self) -> tuple[str, list[str]]:
        zone = self.api.zone_details(self.config.zone_id)
        if not isinstance(zone, dict):
            raise HelperError("Cloudflare zone could not be read")
        if zone.get("id") != self.config.zone_id or zone.get("status") != "active":
            raise HelperError("configured Cloudflare zone is not active")
        zone_name = normalize_domain(zone.get("name"), "Cloudflare zone name")
        if self.config.hostname != zone_name and not self.config.hostname.endswith("." + zone_name):
            raise HelperError("configured hostname is outside the Cloudflare zone")
        raw_nameservers = zone.get("name_servers")
        if not isinstance(raw_nameservers, list) or len(raw_nameservers) < 2:
            raise HelperError("Cloudflare authoritative nameservers are unavailable")
        nameservers = [normalize_domain(item, "authoritative nameserver") for item in raw_nameservers]
        if len(set(nameservers)) != len(nameservers):
            raise HelperError("Cloudflare authoritative nameservers are not unique")
        return zone_name, nameservers

    def _owner(self) -> str:
        return normalize_owner("_acme-challenge." + self.config.hostname)

    def _entry_key(self, owner: str, digest: str) -> str:
        return hashlib.sha256((owner + "\0" + digest).encode("ascii")).hexdigest()

    def run(self, action: str, digest: str) -> None:
        action = action if action in {"present", "cleanup"} else ""
        if not action:
            raise HelperError("unsupported operation")
        digest = validate_digest(digest)
        _, nameservers = self._zone()
        owner = self._owner()
        key = self._entry_key(owner, digest)
        with self.store.locked() as state:
            entries = state["entries"]
            entry = entries.get(key)
            if entry is not None:
                self._validate_entry(entry, owner, digest)
            if action == "present":
                self._present(state, key, entry, owner, digest, nameservers)
            else:
                self._cleanup(state, key, entry, owner, digest)

    @staticmethod
    def _validate_entry(entry: object, owner: str, digest: str) -> None:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"owner", "content", "marker", "record_id"}
            or entry.get("owner") != owner
            or entry.get("content") != digest
            or not isinstance(entry.get("marker"), str)
            or not entry["marker"].startswith(MARKER_PREFIX)
            or not re.fullmatch(re.escape(MARKER_PREFIX) + r"[0-9a-f]{48}", entry["marker"])
            or (entry.get("record_id") is not None and not isinstance(entry.get("record_id"), str))
        ):
            raise HelperError("ownership state is invalid")

    def _present(
        self, state: dict, key: str, entry: dict | None, owner: str, digest: str, nameservers: list[str]
    ) -> None:
        records = [
            record
            for record in self.api.list_txt(self.config.zone_id, owner)
            if normalize_txt_content(record.get("content")) == digest
        ]
        if len(records) > 1:
            raise HelperError("multiple matching TXT records exist")
        if entry is None:
            if records:
                raise HelperError("matching TXT record is not owned by this helper")
            entry = {
                "owner": owner,
                "content": digest,
                "marker": MARKER_PREFIX + secrets.token_hex(24),
                "record_id": None,
            }
            state["entries"][key] = entry
            self.store.save(state)

        record = records[0] if records else None
        if record is None and entry["record_id"]:
            record = self.api.get_record(self.config.zone_id, entry["record_id"])
            if record is not None and not _record_matches(record, owner, digest, entry["marker"]):
                raise HelperError("owned TXT record changed; refusing to modify it")
        if record is not None:
            if not _record_matches(record, owner, digest, entry["marker"]):
                raise HelperError("matching TXT record is not owned by this helper")
            record_id = record["id"]
            if entry["record_id"] not in (None, record_id):
                raise HelperError("TXT record ownership changed; refusing to modify it")
            if entry["record_id"] is None:
                entry["record_id"] = record_id
                self.store.save(state)
        else:
            record = self.api.create_txt(self.config.zone_id, owner, digest, entry["marker"])
            if not _record_matches(record, owner, digest, entry["marker"]):
                raise HelperError("Cloudflare returned an unexpected TXT record")
            entry["record_id"] = record["id"]
            self.store.save(state)

        if not self.verify_visible(
            nameservers,
            owner,
            digest,
            self.config.propagation_timeout_seconds,
            self.config.poll_interval_seconds,
        ):
            raise HelperError("TXT record did not appear on all authoritative nameservers")

    def _cleanup(
        self, state: dict, key: str, entry: dict | None, owner: str, digest: str
    ) -> None:
        records = [
            record
            for record in self.api.list_txt(self.config.zone_id, owner)
            if normalize_txt_content(record.get("content")) == digest
        ]
        if entry is None:
            if records:
                raise HelperError("matching TXT record is not owned by this helper")
            return
        if len(records) > 1:
            raise HelperError("multiple matching TXT records exist")
        record = records[0] if records else None
        if record is None and entry["record_id"]:
            record = self.api.get_record(self.config.zone_id, entry["record_id"])
        if record is None:
            del state["entries"][key]
            self.store.save(state)
            return
        if not _record_matches(record, owner, digest, entry["marker"]):
            raise HelperError("TXT record ownership changed; refusing cleanup")
        if entry["record_id"] not in (None, record["id"]):
            raise HelperError("TXT record ownership changed; refusing cleanup")
        self.api.delete_record(self.config.zone_id, record["id"])
        if self.api.get_record(self.config.zone_id, record["id"]) is not None:
            raise HelperError("Cloudflare TXT deletion could not be confirmed")
        del state["entries"][key]
        self.store.save(state)


def authoritative_txt_values(nameserver: str, owner: str) -> set[str]:
    dig = shutil.which("dig", path="/usr/sbin:/usr/bin:/sbin:/bin")
    if dig is None or not os.path.isabs(dig):
        raise HelperError("the dig utility is unavailable")
    try:
        result = subprocess.run(
            [dig, "+norecurse", "+time=2", "+tries=1", "+comments", "+answer", "@" + nameserver, owner, "TXT"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="ascii",
            errors="replace",
            timeout=8,
            check=False,
            env={"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HelperError("authoritative DNS query failed") from exc
    if result.returncode != 0:
        raise HelperError("authoritative DNS query failed")
    flags = re.search(r"^;; flags:([^;]*);", result.stdout, re.MULTILINE)
    status = re.search(r"^;; ->>HEADER<<- .*status: ([A-Z]+),", result.stdout, re.MULTILINE)
    if flags is None or "aa" not in flags.group(1).split():
        raise HelperError("DNS response was not authoritative")
    if status is None or status.group(1) not in {"NOERROR", "NXDOMAIN"}:
        raise HelperError("authoritative DNS query failed")
    values: set[str] = set()
    if status.group(1) == "NXDOMAIN":
        return values
    for line in result.stdout.splitlines():
        if not line or line.startswith(";"):
            continue
        fields = line.split()
        if len(fields) < 5 or fields[2].upper() != "IN" or fields[3].upper() != "TXT":
            continue
        if fields[0].rstrip(".").lower() != normalize_owner(owner):
            continue
        if len(fields) != 5:
            continue
        value = normalize_txt_content(fields[4])
        if value is not None:
            values.add(value)
    return values


def wait_for_authoritative_txt(
    nameservers: list[str],
    owner: str,
    digest: str,
    timeout: float,
    interval: float,
    query: Callable[[str, str], set[str]] | None = None,
) -> bool:
    query = query or authoritative_txt_values
    deadline = time.monotonic() + timeout
    while True:
        visible = True
        for nameserver in nameservers:
            try:
                values = query(nameserver, owner)
            except HelperError:
                visible = False
                break
            if digest not in values:
                visible = False
                break
        if visible:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    try:
        action = os.environ.get("SSH_ORIGINAL_COMMAND", "")
        raw = sys.stdin.buffer.read(MAX_STDIN + 1)
        action, digest = parse_request(action, raw)
        config = load_server_config(pathlib.Path(args.config))
        token = read_token(config.token_file)
        Dns01Helper(config, CloudflareClient(token)).run(action, digest)
    except (HelperError, OSError) as exc:
        print("delegated-dns: operation failed: " + str(exc), file=sys.stderr)
        return 1
    print("delegated-dns: " + action + " complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
