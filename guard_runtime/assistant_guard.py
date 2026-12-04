"""Coordinate an authenticated assistant lease with the existing input guard.

Only an acknowledged, live ``supervised`` lease releases local input. The host
stays alive through that pause and rearms when the lease ends or IPC fails.
The broker's status file is never trusted as an authorization source.
"""
from __future__ import annotations

import sys
import math
import threading
import time
import tkinter as tk

from .storage import InstanceLock, RuntimePaths


def configured(paths=None):
    if sys.platform != "win32":
        return False
    from .assistant_access import CredentialStore
    return CredentialStore(paths or RuntimePaths()).exists()


def supervised_snapshot(snapshot):
    """Treat malformed, disconnected and expired snapshots as no permission."""
    if not isinstance(snapshot, dict) or snapshot.get("connected") is not True:
        return False
    session = snapshot.get("session")
    if not isinstance(session, dict) or session.get("mode") != "supervised":
        return False
    try:
        values = (session["remaining_seconds"], session["heartbeat_remaining_seconds"])
        return all(type(value) in (int, float) and math.isfinite(value) and value > 0
                   for value in values)
    except (KeyError, TypeError, ValueError):
        return False


def supervised_active(paths=None):
    paths = paths or RuntimePaths()
    if not configured(paths):
        return False
    from .assistant_ipc import monitor_status
    return supervised_snapshot(monitor_status(paths, timeout=0.4))


class GuardBridge:
    """Poll authenticated IPC off the Tk/input threads; never extend a lease."""

    def __init__(self, paths, *, poll=None, report=None, clock=time.monotonic):
        self.paths = paths
        self.clock = clock
        self._poll = poll
        self._report = report
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._snapshot = {}
        self._received = float("-inf")
        self._state = "starting"
        self._last_report = (None, float("-inf"))
        self._denied_sessions = set()
        self._last_supervised_id = None

    def _read(self):
        if self._poll:
            return self._poll()
        from .assistant_ipc import monitor_status
        return monitor_status(self.paths, timeout=0.4)

    def _send_state(self, state):
        if self._report:
            return self._report(state)
        from .assistant_access import CredentialStore
        from .assistant_ipc import call
        credential = CredentialStore(self.paths).monitor_credential()
        return call(self.paths, credential, "guard_state", {"state": state}, timeout=0.4)

    def refresh(self):
        try:
            snapshot = self._read()
        except Exception:
            snapshot = {}
        now = self.clock()
        with self._lock:
            self._snapshot = snapshot if isinstance(snapshot, dict) else {}
            if supervised_snapshot(self._snapshot):
                self._last_supervised_id = self._snapshot["session"].get("id")
            elif self._snapshot.get("connected") is not True and self._last_supervised_id:
                # Reconnecting must not silently reuse a lease whose loss already
                # caused this host to restore protection.
                self._denied_sessions.add(self._last_supervised_id)
            self._received = now
            state = self._state
        if (state != self._last_report[0]
                or now - self._last_report[1] >= 5):
            try:
                self._send_state(state)
                self._last_report = state, now
            except Exception:
                pass

    def snapshot(self):
        with self._lock:
            snapshot, age = self._snapshot, self.clock() - self._received
        if age < 0 or age > 2:
            self.deny_current_session()
            return {}
        # Do not let cached remaining values survive their deadline.
        value = {**snapshot}
        if isinstance(snapshot.get("session"), dict):
            session = {**snapshot["session"]}
            for key in ("remaining_seconds", "heartbeat_remaining_seconds"):
                try:
                    raw = session[key]
                    if type(raw) not in (int, float) or not math.isfinite(raw):
                        return {}
                    session[key] = max(0.0, raw - age)
                except (KeyError, TypeError, ValueError):
                    return {}
            value["session"] = session
        return value

    def should_pause(self):
        snapshot = self.snapshot()
        if not supervised_snapshot(snapshot):
            return False
        with self._lock:
            return snapshot["session"].get("id") not in self._denied_sessions

    def deny_current_session(self):
        """Owner restore/error wins even if the broker temporarily cannot reply."""
        with self._lock:
            session = self._snapshot.get("session")
            if isinstance(session, dict):
                self._denied_sessions.add(session.get("id"))
            if self._last_supervised_id:
                self._denied_sessions.add(self._last_supervised_id)

    def report_state(self, state):
        with self._lock:
            self._state = state

    def _run(self):
        while not self._stop.is_set():
            self.refresh()
            self._stop.wait(0.35)

    def start(self):
        self.refresh()
        self._thread = threading.Thread(target=self._run, name="guard-assistant-monitor", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        try:
            self._send_state("stopped")
        except Exception:
            pass


def _wait_for_session(root, bridge, paths):
    """A minimized status window, never a topmost overlay or focus grab."""
    from laptop_guard import _make_power
    from .assistant_access import CredentialStore
    from .assistant_ipc import call

    for widget in root.winfo_children():
        widget.destroy()
    root.resizable(False, False)
    root.attributes("-topmost", False)
    label = tk.Label(root, justify="left", padx=24, pady=18, font=("Arial", 11))
    label.pack()

    def restore():
        bridge.deny_current_session()
        try:
            call(paths, CredentialStore(paths).monitor_credential(), "owner_stop", timeout=0.5)
        except Exception:
            pass  # Local denial already guarantees rearm on the next tick.

    tk.Button(root, text="Restaurar protección ahora", command=restore).pack(padx=20, pady=(0, 12))
    root.protocol("WM_DELETE_WINDOW", root.iconify)
    pending = None

    def tick():
        nonlocal pending
        pending = None
        try:
            snapshot = bridge.snapshot()
            if not supervised_snapshot(snapshot) or not bridge.should_pause():
                root.quit()
                return
            session = snapshot["session"]
            remaining = max(0, int(session["remaining_seconds"]))
            root.title(f"Laptop Guard — asistente {remaining // 60:02d}:{remaining % 60:02d}")
            label.config(text=(f"Asistente autorizado: {session.get('label', '')}\n"
                               f"Tiempo restante: {remaining // 60:02d}:{remaining % 60:02d}\n\n"
                               "Teclado y mouse físicos LIBERADOS temporalmente.\n"
                               "La protección se restaurará al terminar la sesión.\n"
                               "Cerrar esta ventana solo la minimiza."))
            pending = root.after(250, tick)
        except Exception:
            bridge.deny_current_session()
            root.quit()

    power = _make_power()
    try:
        power.prevent_shutdown()
        bridge.report_state("supervised")
        tick()
        if pending is not None:
            # Tk's iconic state shows a taskbar entry without covering the app.
            root.iconify()
            root.mainloop()
    finally:
        if pending is not None:
            root.after_cancel(pending)
        root.withdraw()
        power.restore()


def run_guard(config, root, *, paths=None, activation_reason="manual", can_activate=None,
              bridge_factory=GuardBridge, guard_factory=None, wait_for_session=_wait_for_session):
    """Own the host for the whole lease, including pauses between input guards."""
    from laptop_guard import LaptopGuard
    paths = paths or RuntimePaths()
    guard_factory = guard_factory or LaptopGuard
    if not configured(paths):
        return guard_factory(config, root=root, paths=paths).activate(
            activation_reason=activation_reason, can_activate=can_activate)
    from .assistant_service import ensure_broker
    ensure_broker(paths)
    paths.ensure()
    host_lock = InstanceLock(paths.logs / "guard_host.lock")
    try:
        host_lock.acquire()
    except RuntimeError:
        return None  # Another host owns both arming and restoration.
    bridge = bridge_factory(paths)
    try:
        bridge.start()
        reason = activation_reason
        eligibility = can_activate
        while True:
            if bridge.should_pause():
                try:
                    wait_for_session(root, bridge, paths)
                except Exception:
                    # Rendering/monitor failures must restore input protection.
                    bridge.deny_current_session()
                # A granted pause always returns to protection, even if automatic
                # idle activation was disabled or input became recently active.
                eligibility = None
                reason = "assistant_session_ended"
            bridge.report_state("starting")
            guard = guard_factory(config, root=root, paths=paths)
            failure = guard.activate(
                activation_reason=reason, can_activate=eligibility,
                should_pause=bridge.should_pause,
                on_ready=lambda suppressed: bridge.report_state(
                    "armed" if suppressed else "monitoring_only"))
            if failure:
                return failure
            if not guard.paused_for_assistant:
                return None  # Owner unlock/cancellation retains existing behavior.
            eligibility = None
    finally:
        bridge.stop()
        host_lock.release()
