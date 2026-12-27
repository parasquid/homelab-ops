#!/usr/bin/env python3
"""Offline tests for the delegated DNS-01 SSH helper and Certbot hooks."""

from __future__ import annotations

import importlib.util
import base64
import pathlib
import sys
import tempfile
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_script(name: str, module_name: str):
    path = ROOT / "scripts" / name
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


server = load_script("delegated-dns-server.py", "delegated_dns_server")
client = load_script("delegated-dns-client.py", "delegated_dns_client")


VALIDATION = "A" * 43


class FakeCloudflare:
    def __init__(self):
        self.records = {}
        self.next_id = 1
        self.fail_after_create_once = False

    def zone_details(self, zone_id):
        return {
            "id": zone_id,
            "name": "example.com",
            "status": "active",
            "name_servers": ["ns1.example.net", "ns2.example.net"],
        }

    def list_txt(self, zone_id, name):
        return [
            dict(record)
            for record in self.records.values()
            if record["type"] == "TXT"
            and record["name"].lower().rstrip(".") == name.lower().rstrip(".")
        ]

    def create_txt(self, zone_id, name, content, comment):
        record = {
            "id": str(self.next_id),
            "type": "TXT",
            "name": name,
            "content": content,
            "comment": comment,
        }
        self.next_id += 1
        self.records[record["id"]] = record
        if self.fail_after_create_once:
            self.fail_after_create_once = False
            raise server.HelperError("simulated lost create response")
        return dict(record)

    def get_record(self, zone_id, record_id):
        return self.records.get(record_id)

    def delete_record(self, zone_id, record_id):
        self.records.pop(record_id, None)


class DelegatedDnsServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state_dir = pathlib.Path(self.temp.name) / "state"
        self.state_dir.mkdir(mode=0o700)
        self.config = server.ServerConfig(
            zone_id="a" * 32,
            hostname="sync.example.com",
            token_file=pathlib.Path(self.temp.name) / "token",
            state_dir=self.state_dir,
            propagation_timeout_seconds=1.0,
            poll_interval_seconds=0.01,
        )
        self.api = FakeCloudflare()
        self.helper = server.Dns01Helper(
            self.config,
            self.api,
            verify_visible=lambda name_servers, owner, value, timeout, interval: True,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_present_is_idempotent_and_cleanup_removes_only_owned_record(self):
        self.helper.run("present", VALIDATION)
        self.helper.run("present", VALIDATION)
        self.assertEqual(len(self.api.records), 1)
        record = next(iter(self.api.records.values()))
        self.assertEqual(record["name"], "_acme-challenge.sync.example.com")
        self.assertEqual(record["content"], VALIDATION)

        self.helper.run("cleanup", VALIDATION)
        self.helper.run("cleanup", VALIDATION)
        self.assertEqual(self.api.records, {})

    def test_preexisting_matching_record_is_never_claimed_or_deleted(self):
        existing = {
            "id": "unrelated",
            "type": "TXT",
            "name": "_acme-challenge.sync.example.com",
            "content": VALIDATION,
            "comment": "managed elsewhere",
        }
        self.api.records[existing["id"]] = existing
        with self.assertRaises(server.HelperError):
            self.helper.run("present", VALIDATION)
        with self.assertRaises(server.HelperError):
            self.helper.run("cleanup", VALIDATION)
        self.assertEqual(self.api.records, {"unrelated": existing})

    def test_retry_recovers_record_after_create_response_is_lost(self):
        self.api.fail_after_create_once = True
        with self.assertRaises(server.HelperError):
            self.helper.run("present", VALIDATION)
        self.helper.run("present", VALIDATION)
        self.assertEqual(len(self.api.records), 1)

    def test_cleanup_fails_closed_if_owned_record_is_changed(self):
        self.helper.run("present", VALIDATION)
        record = next(iter(self.api.records.values()))
        record["content"] = "changed-by-another-actor"
        with self.assertRaises(server.HelperError):
            self.helper.run("cleanup", VALIDATION)
        self.assertIn(record["id"], self.api.records)

    def test_other_challenge_values_at_the_same_owner_are_preserved(self):
        other = "B" * 43
        record = {
            "id": "other-challenge",
            "type": "TXT",
            "name": "_acme-challenge.sync.example.com",
            "content": other,
            "comment": "owned-by-another-challenge",
        }
        self.api.records[record["id"]] = record
        self.helper.run("present", VALIDATION)
        self.helper.run("cleanup", VALIDATION)
        self.assertEqual(self.api.records, {record["id"]: record})

    def test_quoted_cloudflare_value_is_recovered_and_cleaned_exactly(self):
        self.helper.run("present", VALIDATION)
        record = next(iter(self.api.records.values()))
        record["content"] = '"' + VALIDATION + '"'
        self.helper.run("present", VALIDATION)
        self.helper.run("cleanup", VALIDATION)
        self.assertEqual(self.api.records, {})

    def test_present_requires_authoritative_visibility(self):
        helper = server.Dns01Helper(
            self.config,
            self.api,
            verify_visible=lambda *args: False,
        )
        with self.assertRaises(server.HelperError):
            helper.run("present", VALIDATION)
        self.assertEqual(len(self.api.records), 1)

    def test_server_accepts_only_exact_operation_and_digest(self):
        for action, value in (("rm", VALIDATION), ("present now", VALIDATION),
                              ("present", VALIDATION + "="), ("present", "short")):
            with self.assertRaises(server.HelperError):
                server.parse_request(action, (value + "\n").encode("ascii"))

    def test_hostname_must_be_inside_configured_zone(self):
        bad = server.ServerConfig(
            zone_id=self.config.zone_id,
            hostname="sync.other.example",
            token_file=self.config.token_file,
            state_dir=self.state_dir,
            propagation_timeout_seconds=1.0,
            poll_interval_seconds=0.01,
        )
        with self.assertRaises(server.HelperError):
            server.Dns01Helper(bad, self.api, verify_visible=lambda *args: True).run(
                "present", VALIDATION
            )

    def test_txt_matching_accepts_raw_or_one_quoted_value_only(self):
        self.assertEqual(server.normalize_txt_content(VALIDATION), VALIDATION)
        self.assertEqual(server.normalize_txt_content('"' + VALIDATION + '"'), VALIDATION)
        self.assertIsNone(server.normalize_txt_content('""' + VALIDATION + '""'))

    def test_authoritative_check_requires_aa_and_exact_single_txt_answer(self):
        output = (
            ";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n"
            ";; flags: qr aa; QUERY: 1, ANSWER: 1, AUTHORITY: 0, ADDITIONAL: 0\n"
            "_acme-challenge.sync.example.com. 120 IN TXT \"" + VALIDATION + "\"\n"
        )
        completed = subprocess_result(output)
        with mock.patch.object(server.subprocess, "run", return_value=completed) as run:
            values = server.authoritative_txt_values("ns1.example.net", "_acme-challenge.sync.example.com")
        self.assertEqual(values, {VALIDATION})
        self.assertIn("+norecurse", run.call_args.args[0])

        non_authoritative = subprocess_result(output.replace("qr aa", "qr"))
        with mock.patch.object(server.subprocess, "run", return_value=non_authoritative):
            with self.assertRaises(server.HelperError):
                server.authoritative_txt_values("ns1.example.net", "_acme-challenge.sync.example.com")


def subprocess_result(stdout: str):
    return server.subprocess.CompletedProcess(["dig"], 0, stdout, "")


class DelegatedDnsClientTests(unittest.TestCase):
    def setUp(self):
        self.config = client.ClientConfig(
            hostname="sync.example.com",
            ssh_host="validator.example.net",
            ssh_user="dns-client-sync",
            identity_file=pathlib.Path("/etc/letsencrypt/keys/delegated-dns"),
            known_hosts=pathlib.Path("/etc/letsencrypt/keys/delegated-dns-known_hosts"),
            ssh_port=22,
        )

    def test_hook_matches_only_configured_hostname_and_valid_digest(self):
        self.assertTrue(client.domain_matches("sync.example.com", self.config.hostname))
        self.assertTrue(client.domain_matches("*.sync.example.com", self.config.hostname))
        self.assertFalse(client.domain_matches("other.example.com", self.config.hostname))
        self.assertEqual(
            client.validate_certbot_environment(
                {"CERTBOT_DOMAIN": "sync.example.com", "CERTBOT_VALIDATION": VALIDATION},
                self.config,
            ),
            VALIDATION,
        )
        with self.assertRaises(client.ClientError):
            client.validate_certbot_environment(
                {"CERTBOT_DOMAIN": "other.example.com", "CERTBOT_VALIDATION": VALIDATION},
                self.config,
            )

    def test_ssh_uses_strict_pinned_host_and_sends_only_digest_on_stdin(self):
        captured = {}

        def fake_run(argv, **kwargs):
            captured["argv"] = argv
            captured.update(kwargs)
            return client.subprocess.CompletedProcess(argv, 0, b"", b"")

        hook = client.CertbotHook(self.config, run=fake_run)
        hook.run("present", VALIDATION)
        argv = captured["argv"]
        self.assertIn("-F", argv)
        self.assertIn("/dev/null", argv)
        self.assertIn("StrictHostKeyChecking=yes", " ".join(argv))
        self.assertIn("UserKnownHostsFile=/etc/letsencrypt/keys/delegated-dns-known_hosts", argv)
        self.assertIn("dns-client-sync@validator.example.net", argv)
        self.assertEqual(argv[-1], "present")
        self.assertEqual(captured["input"], (VALIDATION + "\n").encode("ascii"))
        self.assertEqual(captured["stdout"], client.subprocess.DEVNULL)

    def test_invalid_hook_operation_is_rejected_before_ssh(self):
        run = mock.Mock()
        hook = client.CertbotHook(self.config, run=run)
        with self.assertRaises(client.ClientError):
            hook.run("shell", VALIDATION)
        run.assert_not_called()

    def test_known_hosts_requires_one_exact_ed25519_pin(self):
        algorithm = b"ssh-ed25519"
        key = bytes(range(32))
        blob = (
            len(algorithm).to_bytes(4, "big")
            + algorithm
            + len(key).to_bytes(4, "big")
            + key
        )
        encoded = base64.b64encode(blob).decode("ascii")
        pin = f"validator.example.net ssh-ed25519 {encoded} example\n".encode("ascii")
        client._validate_known_hosts(self.config, pin)
        with self.assertRaises(client.ClientError):
            client._validate_known_hosts(self.config, pin.replace(b"validator.example.net", b"wrong.example.net"))
        with self.assertRaises(client.ClientError):
            client._validate_known_hosts(self.config, pin + pin)


if __name__ == "__main__":
    unittest.main()
