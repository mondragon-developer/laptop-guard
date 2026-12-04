"""Exercise the Windows executable in an isolated data folder without input hooks.

The smoke test uses temporary credentials and a background session only. It never
starts a visual guard, reads owner settings, or changes a running installation.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from guard_runtime.assistant_access import CredentialStore
from guard_runtime.assistant_ipc import monitor_status
from guard_runtime.storage import RuntimePaths
from guard_runtime.version import VERSION


def verify(executable):
    if sys.platform != "win32":
        raise RuntimeError("Run this smoke test on Windows")
    environment = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    broker = None
    with tempfile.TemporaryDirectory(prefix="LaptopGuard-assistant-smoke-") as folder:
        paths = RuntimePaths(folder)
        app = paths.root / "LaptopGuard.exe"
        shutil.copy2(executable, app)
        store = CredentialStore(paths)
        store.initialize()
        client_id = store.enroll("Isolated packaged smoke", max_minutes=1)
        try:
            report = paths.root / "check.json"
            subprocess.run([str(app), "--check", "--check-output", str(report)],
                           check=True, timeout=45, env=environment,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            checked = json.loads(report.read_text(encoding="utf-8"))
            if checked.get("version") != VERSION or checked.get("status") != "ok":
                raise RuntimeError("Packaged version check failed")
            broker = subprocess.Popen([str(app), "--assistant-broker"], env=environment,
                                      creationflags=subprocess.CREATE_NO_WINDOW)
            deadline = time.monotonic() + 12
            while not monitor_status(paths, timeout=0.3).get("connected"):
                if time.monotonic() >= deadline:
                    raise RuntimeError("Packaged broker did not start")
                time.sleep(0.1)

            sequence = [0]
            def client(*arguments, expected=0):
                sequence[0] += 1
                output = paths.root / f"response-{sequence[0]}.json"
                completed = subprocess.run(
                    [str(app), "--assistant-client", "--output", str(output), *arguments],
                    env=environment, timeout=45, creationflags=subprocess.CREATE_NO_WINDOW)
                if completed.returncode != expected:
                    raise RuntimeError("Packaged assistant client returned an unexpected exit code")
                return json.loads(output.read_text(encoding="utf-8"))

            listed = client("clients")
            if not any(item["id"] == client_id for item in listed.get("clients", [])):
                raise RuntimeError("Packaged client could not read enrolled metadata")
            started = client("start", "--client", client_id, "--mode", "background", "--minutes", "1")
            session = started.get("session") or {}
            if not started.get("ok") or session.get("mode") != "background":
                raise RuntimeError("Packaged background lease did not start")
            renewed = client("heartbeat", "--client", client_id, "--session", session["id"])
            if not renewed.get("ok"):
                raise RuntimeError("Packaged heartbeat was rejected")
            stopped = client("stop", "--client", client_id, "--session", session["id"])
            if not stopped.get("ok") or stopped.get("session") is not None:
                raise RuntimeError("Packaged session did not end")
            ran = client("run", "--client", client_id, "--mode", "background", "--minutes", "1",
                         "--", sys.executable, "-c", "pass")
            if not ran.get("task_finished") or not ran.get("session_end_confirmed"):
                raise RuntimeError("Packaged task cleanup was not confirmed")
            store.revoke(client_id)
            rejected = client("status", "--client", client_id, expected=3)
            if rejected.get("ok") is not False:
                raise RuntimeError("Packaged client accepted a revoked credential")
            return {"ok": True, "version": VERSION, "packaged_broker": True,
                    "packaged_background_session": True, "heartbeat": True,
                    "run_cleanup": True, "revocation": True, "real_input_hooks_started": False}
        finally:
            if broker is not None and broker.poll() is None:
                # This is only the process tree created by this isolated test.
                subprocess.run(["taskkill", "/PID", str(broker.pid), "/T", "/F"],
                               capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
                broker.wait(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.executable.resolve()), indent=2))
