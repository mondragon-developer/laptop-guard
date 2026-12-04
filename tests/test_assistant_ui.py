"""Security checks for owner verification and truthful status, without a desktop."""
import json
from pathlib import Path
import tempfile
import unittest

from guard_runtime.assistant_ui import OwnerAuthenticator, read_owner_combo, status_text


class OwnerAuthenticationTests(unittest.TestCase):
    def test_combo_modifiers_are_order_independent_and_aliases_normalized(self):
        auth = OwnerAuthenticator(("ctrl", "shift", "q"))
        self.assertTrue(auth.verify("Shift + Control + Q"))
        self.assertFalse(auth.verify("ctrl+shift+w"))

    def test_three_failures_temporarily_reject_even_the_correct_combo(self):
        clock = [100.0]
        auth = OwnerAuthenticator(("ctrl", "shift", "q"), clock=lambda: clock[0])
        for _ in range(3):
            self.assertFalse(auth.verify("wrong"))
        self.assertEqual(auth.wait_seconds, 30)
        self.assertFalse(auth.verify("ctrl+shift+q"))
        clock[0] = 130.1
        self.assertTrue(auth.verify("ctrl+shift+q"))

    def test_missing_and_malformed_settings_never_fall_back_to_default(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "guard_config.json"
            with self.assertRaises(ValueError):
                read_owner_combo(path)
            for data in ({}, {"key_combo": []}, {"key_combo": ["q"]}, {"key_combo": "ctrl+q"}, {"key_combo": [1, "q"]}, []):
                path.write_text(json.dumps(data), encoding="utf-8")
                with self.subTest(data=data), self.assertRaises(ValueError):
                    read_owner_combo(path)
            path.write_text('{"key_combo":', encoding="utf-8")
            with self.assertRaises(ValueError):
                read_owner_combo(path)

    def test_valid_owner_settings_are_used(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "guard_config.json"
            path.write_text(json.dumps({"key_combo": ["ctrl", "alt", "x"]}), encoding="utf-8")
            self.assertEqual(read_owner_combo(path), ("ctrl", "alt", "x"))


class StatusTests(unittest.TestCase):
    def test_unknown_or_stale_guard_never_claims_blocked_input(self):
        for status in (
            {"connected": False, "guard": {"state": "armed", "updated_at": 100}},
            {"connected": True, "guard": {"state": "armed", "updated_at": 10}},
            {"connected": True, "guard": {"state": "armed", "updated_at": 200}},
        ):
            with self.subTest(status=status):
                self.assertNotIn("Entrada bloqueada", status_text(status, now=100))

    def test_supervised_permission_does_not_assert_actual_release(self):
        status = {
            "connected": True,
            "guard": {"state": "armed", "updated_at": 100},
            "session": {"mode": "supervised", "label": "Example", "remaining_seconds": 60},
        }
        text = status_text(status, now=100)
        self.assertIn("Entrada bloqueada", text)
        self.assertIn("todavía no está confirmada", text)
        self.assertNotIn("Entrada física liberada", text)

    def test_actual_release_is_explicit(self):
        status = {"connected": True, "guard": {"state": "supervised", "updated_at": 100}}
        self.assertIn("Entrada física liberada", status_text(status, now=100))

    def test_passive_fallback_never_claims_blocked_input(self):
        status = {"connected": True, "guard": {"state": "monitoring_only", "updated_at": 100}}
        text = status_text(status, now=100)
        self.assertIn("teclado y mouse NO bloqueados", text)
        self.assertNotIn("Entrada bloqueada", text)


if __name__ == "__main__":
    unittest.main()
