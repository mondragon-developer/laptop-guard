"""Authorization tests without input hooks, Windows accounts or real secrets."""
import copy
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import Mock

from guard_runtime.assistant_access import (
    AccessError, AccessService, CredentialStore, sign_request, verify_response,
)
from guard_runtime.storage import RuntimePaths


class TestProtector:
    """Explicit test-only reversible transform; never selected by production."""
    def encrypt(self, data):
        return b"test-only:" + bytes(value ^ 0xA7 for value in data)

    def decrypt(self, data):
        if not data.startswith(b"test-only:"):
            raise ValueError("corrupt")
        return bytes(value ^ 0xA7 for value in data[len(b"test-only:"):])


class Clock:
    def __init__(self):
        self.mono = 1000.0
        self.wall = 1800000000.0

    def advance(self, seconds):
        self.mono += seconds
        self.wall += seconds


class AccessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = RuntimePaths(temporary.name)
        self.store = CredentialStore(self.paths, protector=TestProtector())
        self.store.initialize()
        self.client_id = self.store.enroll("Commander", allow_supervised=True)
        self.client = self.store.credential(self.client_id)
        self.clock = Clock()
        self.audit = Mock()
        self.service = AccessService(self.store, clock=lambda: self.clock.mono,
                                     wall=lambda: self.clock.wall, audit=self.audit)

    def call(self, command, payload=None, credential=None):
        credential = self.client if credential is None else credential
        request = self.sign(credential, command, payload)
        return verify_response(credential, request, self.service.handle(request))

    def sign(self, credential, command, payload=None, now=None):
        return sign_request(credential, command, payload,
                            now=self.clock.wall if now is None else now,
                            challenge=self.service.challenge)

    def start(self, **kwargs):
        return self.call("start", {"mode": "supervised", "minutes": 30,
                                   "acknowledge_physical_access": True, **kwargs})

    def test_registry_is_encrypted_and_public_listing_has_no_secrets(self):
        stored = self.store.path.read_bytes()
        self.assertNotIn(self.client["secret"].encode(), stored)
        self.assertNotIn(b"Commander", stored)
        listing = self.store.list_clients()
        self.assertEqual(listing[0]["id"], self.client_id)
        self.assertNotIn("secret", json.dumps(listing))
        self.assertNotIn("owner-monitor", json.dumps(listing))

    def test_initialize_preserves_existing_credentials(self):
        self.store.initialize()
        self.assertEqual(self.store.credential(self.client_id), self.client)

    def test_corrupt_registry_is_not_reset(self):
        self.store.path.write_bytes(b"damaged")
        with self.assertRaises(AccessError):
            self.store.initialize()
        self.assertEqual(self.store.path.read_bytes(), b"damaged")
        with self.assertRaises(AccessError):
            self.store.list_clients()

    @unittest.skipIf(os.name == "nt", "Non-Windows fallback refusal")
    def test_production_protector_never_falls_back_to_plaintext(self):
        with tempfile.TemporaryDirectory() as folder:
            store = CredentialStore(RuntimePaths(folder))
            with self.assertRaises(AccessError):
                store.initialize()
            self.assertFalse(store.exists())

    def test_concurrent_enrollment_has_no_lost_updates(self):
        clients, errors = [], []
        def enroll():
            try:
                store = CredentialStore(self.paths, protector=TestProtector())
                clients.append(store.enroll("Parallel"))
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=enroll) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertFalse(errors)
        self.assertEqual(len(set(clients)), 4)
        self.assertEqual(len(self.store.list_clients()), 5)

    def test_wrong_key_and_modified_request_are_rejected(self):
        wrong = {**self.client, "secret": "0" * 64}
        for request in (
                self.sign(wrong, "status"),
                {**self.sign(self.client, "status"), "command": "start"}):
            self.assertEqual(self.service.handle(request), {"error": "unauthorized"})
        self.assertIsNone(self.service.snapshot()["session"])

    def test_replay_and_old_or_future_requests_are_rejected(self):
        request = self.sign(self.client, "status")
        self.assertTrue(verify_response(self.client, request, self.service.handle(request))["ok"])
        self.assertEqual(self.service.handle(request), {"error": "unauthorized"})
        for offset in (-61, 61):
            request = self.sign(self.client, "status", now=self.clock.wall + offset)
            self.assertEqual(self.service.handle(request), {"error": "unauthorized"})

    def test_response_authentication_and_nonce_binding(self):
        request = self.sign(self.client, "status")
        response = self.service.handle(request)
        altered = copy.deepcopy(response)
        altered["data"]["session"] = {"mode": "supervised"}
        another_request = self.sign(self.client, "status")
        for req, answer in ((request, altered), (another_request, response),
                            (request, {"error": "unauthorized"})):
            with self.assertRaises(AccessError):
                verify_response(self.client, req, answer)

    def test_start_does_not_claim_input_is_already_released(self):
        result = self.start()
        self.assertTrue(result["ok"])
        self.assertEqual(result["session"]["mode"], "supervised")
        self.assertEqual(result["guard"]["state"], "stopped")
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn(self.client["secret"], str(self.audit.call_args_list))

    def test_visual_access_requires_grant_and_explicit_acknowledgement(self):
        self.assertEqual(self.start(acknowledge_physical_access=False)["error"], "permission_denied")
        background = self.store.credential(self.store.enroll("Background"))
        result = self.call("start", {"mode": "supervised", "acknowledge_physical_access": True}, background)
        self.assertEqual(result["error"], "permission_denied")
        self.assertTrue(self.call("start", {"mode": "background"}, background)["ok"])

    def test_integer_duration_bounds_and_client_limit(self):
        for duration in (True, False, 0, -1, 61, 1.5, "30", None):
            with self.subTest(duration=duration):
                self.assertEqual(self.start(minutes=duration)["error"], "invalid_duration")
        self.assertEqual(self.start(minutes=31)["error"], "permission_denied")
        for duration in (float("inf"), float("nan")):
            with self.assertRaises(AccessError):
                self.sign(self.client, "start", {"minutes": duration})

    def test_new_start_cannot_replace_or_extend_active_session(self):
        first = self.start()["session"]
        self.clock.advance(10)
        self.assertEqual(self.start()["error"], "session_busy")
        current = self.service.snapshot()["session"]
        self.assertEqual(first["id"], current["id"])
        self.assertEqual(first["expires_at"], current["expires_at"])

    def test_heartbeat_expiry_restores_session_authority(self):
        self.start()
        self.clock.advance(90)
        result = self.service.snapshot()
        self.assertIsNone(result["session"])
        self.assertEqual(result["last_end_reason"], "heartbeat_expired")

    def test_heartbeat_cannot_extend_hard_deadline(self):
        session = self.start(minutes=1)["session"]
        self.clock.advance(50)
        self.assertTrue(self.call("heartbeat", {"session_id": session["id"]})["ok"])
        self.clock.advance(10)
        result = self.service.snapshot()
        self.assertIsNone(result["session"])
        self.assertEqual(result["last_end_reason"], "expired")

    def test_second_client_cannot_heartbeat_or_stop_another_session(self):
        session = self.start()["session"]
        second = self.store.credential(self.store.enroll("Other", allow_supervised=True))
        for command in ("heartbeat", "stop"):
            result = self.call(command, {"session_id": session["id"]}, second)
            self.assertEqual(result["error"], "session_mismatch")
        self.assertIsNotNone(self.service.snapshot()["session"])

    def test_client_cannot_claim_guard_state_or_use_owner_operations(self):
        self.start()
        for command, payload in (("guard_state", {"state": "supervised"}), ("owner_stop", {})):
            self.assertEqual(self.call(command, payload)["error"], "permission_denied")
        owner = self.store.monitor_credential()
        self.assertTrue(self.call("guard_state", {"state": "supervised"}, owner)["ok"])
        self.assertEqual(self.service.snapshot()["guard"]["state"], "supervised")
        self.assertTrue(self.call("guard_state", {"state": "monitoring_only"}, owner)["ok"])
        self.assertEqual(self.service.snapshot()["guard"]["state"], "monitoring_only")
        self.assertEqual(self.call("guard_state", {"state": "monitoring_only"})["error"], "permission_denied")
        self.assertTrue(self.call("owner_stop", {}, owner)["ok"])
        self.assertIsNone(self.service.snapshot()["session"])
        self.assertEqual(self.call("start", {}, owner)["error"], "permission_denied")

    def test_revocation_immediately_invalidates_session_and_key(self):
        self.start()
        self.store.revoke(self.client_id)
        self.assertIsNone(self.service.snapshot()["session"])
        request = self.sign(self.client, "status")
        self.assertEqual(self.service.handle(request), {"error": "unauthorized"})
        self.assertTrue(self.store.list_clients()[0]["revoked"])

    def test_clock_changes_fail_closed(self):
        for mono_delta, wall_delta in ((-1, 0), (1, -10), (1, 500)):
            with self.subTest(mono_delta=mono_delta, wall_delta=wall_delta):
                self.service = AccessService(self.store, clock=lambda: self.clock.mono,
                                             wall=lambda: self.clock.wall, audit=self.audit)
                self.start()
                self.clock.mono += mono_delta
                self.clock.wall += wall_delta
                self.assertIsNone(self.service.snapshot()["session"])
                self.assertEqual(self.service.last_end_reason, "clock_changed")

    def test_restart_never_recovers_a_previous_permission(self):
        captured = self.sign(self.client, "start", {"mode": "supervised", "minutes": 30,
                                                    "acknowledge_physical_access": True})
        original = self.service.handle(captured)
        self.assertTrue(verify_response(self.client, captured, original)["ok"])
        replacement = AccessService(self.store, clock=lambda: self.clock.mono,
                                     wall=lambda: self.clock.wall, audit=self.audit)
        self.assertNotEqual(replacement.challenge, self.service.challenge)
        self.assertEqual(replacement.handle(captured), {"error": "unauthorized"})
        self.assertIsNone(replacement.snapshot()["session"])

    def test_challenge_is_required_and_responses_bind_to_it(self):
        hello = self.service.handle({"version": 1, "command": "challenge"})
        self.assertEqual(hello, {"version": 1, "challenge": self.service.challenge})
        with self.assertRaises(AccessError):
            sign_request(self.client, "status")
        request = self.sign(self.client, "status")
        response = self.service.handle(request)
        changed_request = {**request, "challenge": "a" * 32}
        with self.assertRaises(AccessError):
            verify_response(self.client, changed_request, response)

    def test_audit_failure_cannot_grant_session_or_keep_one_alive(self):
        self.audit.side_effect = OSError("full")
        self.assertEqual(self.start()["error"], "audit_unavailable")
        self.assertIsNone(self.service.snapshot()["session"])
        self.audit.side_effect = None
        self.start()
        self.audit.side_effect = OSError("full")
        self.clock.advance(90)
        self.assertIsNone(self.service.snapshot()["session"])

    def test_oversized_and_malformed_messages_have_no_effect(self):
        for request in (None, [], {"payload": "x" * 10000},
                        {"version": True}, {"client_id": "../credentials"}):
            self.assertEqual(self.service.handle(request), {"error": "unauthorized"})
        with self.assertRaises(AccessError):
            self.sign(self.client, "start", {"large": "x" * 10000})
        request = self.sign(self.client, "status", now=10 ** 1000)
        self.assertEqual(self.service.handle(request), {"error": "unauthorized"})
        self.assertIsNone(self.service.snapshot()["session"])


if __name__ == "__main__":
    unittest.main()
