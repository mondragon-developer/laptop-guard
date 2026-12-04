"""User-session broker lifecycle. Credentials must be enrolled by the owner."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from .storage import InstanceLock, RuntimePaths


class _SessionPower:
    """Hold an idle-sleep request on the broker thread only while a lease exists."""
    def __init__(self, service, power):
        self.service, self.power = service, power
        self.held = False

    def tick(self):
        wanted = self.service.snapshot().get("session") is not None
        if wanted and not self.held:
            self.held = True
            self.power.prevent_shutdown()
        elif self.held and not wanted:
            self.close()

    def handle(self, wire):
        result = self.service.handle(wire)
        self.tick()
        return result

    def close(self):
        if self.held:
            try:
                self.power.restore()
            finally:
                self.held = False


def _launch(mode, paths):
    if getattr(sys, "frozen", False):
        command = [sys.executable, mode]
    else:
        command = [sys.executable, str(Path(__file__).resolve().parent.parent / "guard_app.py"), mode]
    command.extend(["--assistant-root", str(paths.root)])
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True,
                            env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def run(paths=None, stop_event=None):
    """Serve until this process exits. A restart never restores a prior lease."""
    if sys.platform != "win32":
        raise RuntimeError("Assistant access is currently Windows-only")
    from .assistant_access import AccessService, CredentialStore
    from .assistant_ipc import PipeServer
    from laptop_guard import WindowsPowerManager
    paths = paths or RuntimePaths()
    store = CredentialStore(paths)
    if not store.exists():
        return
    paths.ensure()
    lock = InstanceLock(paths.logs / "assistant_broker.lock")
    try:
        lock.acquire()
    except RuntimeError:
        return
    power = None
    try:
        service = AccessService(store)
        power = _SessionPower(service, WindowsPowerManager())
        # Pipe callbacks and final cleanup run on this same thread: the Win32
        # execution-state request is thread-scoped, including background leases.
        PipeServer(paths, power.handle, tick=power.tick).serve(stop_event or threading.Event())
    finally:
        try:
            if power is not None:
                power.close()
        finally:
            lock.release()


def ensure_broker(paths=None, timeout=4.0):
    """Start an enrolled broker, without creating credentials or enabling access."""
    if sys.platform != "win32":
        return False
    from .assistant_access import CredentialStore
    from .assistant_ipc import monitor_status, _timeout
    paths = paths or RuntimePaths()
    deadline = time.monotonic() + _timeout(timeout)
    try:
        if not CredentialStore(paths).exists():
            return False
        if monitor_status(paths, timeout=0.2).get("connected"):
            return True
        _launch("--assistant-broker", paths)
        while time.monotonic() < deadline:
            if monitor_status(paths, timeout=min(0.25, max(0.01, deadline - time.monotonic()))).get("connected"):
                return True
            time.sleep(0.05)
    except (OSError, RuntimeError, ValueError):
        pass
    return False


def ensure_guard_host(paths=None):
    """Ask the launcher to host a lease; its own lock and lease check are authoritative."""
    if sys.platform != "win32":
        return False
    from .assistant_ipc import monitor_status
    paths = paths or RuntimePaths()
    state = monitor_status(paths)
    session = state.get("session")
    if not state.get("connected") or not session or session.get("mode") != "supervised":
        return False
    guard = state.get("guard") or {}
    updated = guard.get("updated_at")
    if (guard.get("state") in ("armed", "supervised", "starting", "monitoring_only")
            and isinstance(updated, (int, float)) and 0 <= time.time() - updated < 5):
        return True
    try:
        _launch("--activate-assistant", paths)
        return True
    except OSError:
        return False
