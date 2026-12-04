"""Native account encryption and owner UI checks; never arm real input hooks."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from guard_runtime.storage import RuntimePaths


@unittest.skipUnless(os.name == "nt", "Windows account protection only")
class WindowsAccountTests(unittest.TestCase):
    def test_real_dpapi_store_is_encrypted_and_revocation_survives_reopen(self):
        from guard_runtime.assistant_access import AccessError, CredentialStore
        from guard_runtime.assistant_security import DPAPIProtector
        with tempfile.TemporaryDirectory() as folder:
            paths = RuntimePaths(folder)
            store = CredentialStore(paths)
            store.initialize()
            identifier = store.enroll("Native account test", allow_supervised=True)
            credential = store.credential(identifier)
            ciphertext = store.path.read_bytes()
            self.assertTrue(credential["secret"].encode() not in ciphertext,
                            "The registry must not store a plaintext credential")
            self.assertTrue(b'"clients"' not in ciphertext)
            reopened = CredentialStore(paths)
            self.assertTrue(reopened.credential(identifier) == credential)
            store.revoke(identifier)
            with self.assertRaises(AccessError):
                reopened.credential(identifier)
            protector = DPAPIProtector()
            damaged = bytearray(ciphertext)
            damaged[-1] ^= 1
            with self.assertRaises(RuntimeError):
                protector.decrypt(bytes(damaged))

    def test_owner_panel_builds_hidden_without_arming_or_starting_broker(self):
        import json
        import tkinter as tk
        from guard_runtime.assistant_ui import AssistantSettings
        with tempfile.TemporaryDirectory() as folder:
            paths = RuntimePaths(folder)
            config = Path(folder) / "owner.json"
            config.write_text(json.dumps({"key_combo": ["ctrl", "shift", "k"]}), encoding="utf-8")
            root = tk.Tk()
            root.withdraw()
            panel = None
            try:
                with patch.object(root, "deiconify"), \
                        patch("laptop_guard.CONFIG_FILE", str(config)), \
                        patch("guard_runtime.assistant_service.ensure_broker", return_value=False) as broker, \
                        patch("guard_runtime.assistant_ipc.monitor_status", return_value={"connected": False}), \
                        patch("laptop_guard.InputGuard.start") as input_start:
                    panel = AssistantSettings(root, paths)
                    self.assertIsNone(panel.store)
                    panel._entry.insert(0, "ctrl+shift+k")
                    panel._authenticate()
                    root.update_idletasks()
                    self.assertIsNotNone(panel.store)
                    self.assertEqual(panel._tree.get_children(), ())
                    self.assertFalse(panel._supervised.get())
                    self.assertLess(root.winfo_reqwidth(), root.winfo_screenwidth())
                    self.assertLess(root.winfo_reqheight(), root.winfo_screenheight())
                    input_start.assert_not_called()
                    broker.assert_called_once()
            finally:
                if panel is not None:
                    panel.close()
                else:
                    root.destroy()


if __name__ == "__main__":
    unittest.main()
