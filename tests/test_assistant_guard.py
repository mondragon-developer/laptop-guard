"""Regression coverage for lease handover without a desktop or input hooks."""
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from guard_runtime.assistant_guard import GuardBridge, _wait_for_session, run_guard
from guard_runtime.auto_guard import AutoWatcher, eligible, guard_busy, set_enabled
from guard_runtime.storage import InstanceLock, RuntimePaths
from laptop_guard import GuardConfig, InputGuard, LaptopGuard


def live_snapshot(**session):
    return {
        "connected": True,
        "session": {
            "id": "example-session", "mode": "supervised", "label": "Example",
            "remaining_seconds": 300, "heartbeat_remaining_seconds": 90, **session,
        },
    }


class GuardBridgeTests(unittest.TestCase):
    def test_revocation_and_ipc_failure_remove_permission_from_cached_queries(self):
        poll = Mock(side_effect=[live_snapshot(), {"connected": True, "session": None}, live_snapshot(), OSError("disconnected")])
        bridge = GuardBridge(Mock(), poll=poll, report=Mock(), clock=lambda: 100)
        bridge.refresh()
        self.assertTrue(bridge.should_pause())
        # UI queries must not perform IPC or prolong permission themselves.
        for _ in range(5):
            self.assertTrue(bridge.should_pause())
        self.assertEqual(poll.call_count, 1)
        bridge.refresh()
        self.assertFalse(bridge.should_pause())
        bridge.refresh()
        self.assertTrue(bridge.should_pause())
        bridge.refresh()
        self.assertFalse(bridge.should_pause())

    def test_cached_permission_expires_if_polling_stops(self):
        clock = [100.0]
        bridge = GuardBridge(Mock(), poll=lambda: live_snapshot(), report=Mock(), clock=lambda: clock[0])
        bridge.refresh()
        clock[0] = 102.1
        self.assertFalse(bridge.should_pause())

    def test_cached_remaining_time_cannot_outlive_a_nearer_heartbeat_deadline(self):
        clock = [100.0]
        bridge = GuardBridge(Mock(), poll=lambda: live_snapshot(heartbeat_remaining_seconds=1), report=Mock(), clock=lambda: clock[0])
        bridge.refresh()
        clock[0] = 101.1
        self.assertFalse(bridge.should_pause())

    def test_owner_restore_during_disconnect_cannot_reopen_the_same_lease(self):
        poll = Mock(side_effect=[live_snapshot(), OSError("disconnected"), live_snapshot()])
        bridge = GuardBridge(Mock(), poll=poll, report=Mock(), clock=lambda: 100)
        bridge.refresh()
        self.assertTrue(bridge.should_pause())
        bridge.refresh()
        self.assertFalse(bridge.should_pause())
        bridge.deny_current_session()
        bridge.refresh()
        self.assertFalse(bridge.should_pause())


class GuardHandoverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = RuntimePaths(temporary.name)
        self.paths.ensure()

    def records(self):
        return [json.loads(line) for line in (self.paths.logs / "guard.jsonl").read_text(encoding="utf-8").splitlines() if line]

    def guard(self, screen=None):
        return LaptopGuard(
            GuardConfig(), paths=self.paths, alarm=Mock(), screen=screen or Mock(),
            power=Mock(), recorder=Mock(), system_events=Mock(),
        )

    def test_existing_lease_never_installs_hooks_or_logs_owner_unlock(self):
        guard = self.guard()
        with patch.object(InputGuard, "start") as start:
            guard.activate(should_pause=lambda: True)
        start.assert_not_called()
        self.assertTrue(guard.paused_for_assistant)
        events = self.records()
        self.assertNotIn("guard_unlocked", [event["event"] for event in events])
        self.assertEqual(events[-1]["event"], "session_ended")
        self.assertEqual(events[-1]["reason"], "assistant_session")

    def test_lease_closes_existing_overlay_and_releases_hooks_without_owner_unlock(self):
        permission = [False]
        screen = Mock()
        guard = self.guard(screen)

        def simulate_input(input_guard):
            input_guard.ready.set()
            input_guard._handle_mouse("click")

        def show_overlay(should_close):
            permission[0] = True
            self.assertTrue(should_close())
            self.assertFalse(guard._input.is_active)

        screen.show.side_effect = show_overlay
        with patch.object(InputGuard, "start", simulate_input):
            guard.activate(should_pause=lambda: permission[0])
        screen.show.assert_called_once()
        self.assertTrue(guard.paused_for_assistant)
        events = self.records()
        self.assertNotIn("guard_unlocked", [event["event"] for event in events])
        self.assertEqual(events[-1]["reason"], "assistant_session")

    def test_host_lock_stays_owned_during_pause_and_rearm_ignores_old_idle_eligibility(self):
        bridge = Mock()
        permission = [True]
        bridge.should_pause.side_effect = lambda: permission[0]
        guard = Mock(paused_for_assistant=False)
        guard.activate.return_value = None

        def wait(root, active_bridge, paths):
            self.assertIs(active_bridge, bridge)
            self.assertTrue(guard_busy(paths))
            competing = InstanceLock(paths.logs / "guard_host.lock")
            with self.assertRaises(RuntimeError):
                competing.acquire()
            # The input lock is intentionally released during a visual lease.
            input_lock = InstanceLock(paths.logs / "guard.lock")
            input_lock.acquire()
            input_lock.release()
            permission[0] = False  # Revocation or IPC failure ends the lease.

        factory = Mock(return_value=guard)
        with patch("guard_runtime.assistant_guard.configured", return_value=True), patch("guard_runtime.assistant_service.ensure_broker"):
            result = run_guard(
                GuardConfig(), Mock(), paths=self.paths, activation_reason="idle",
                can_activate=lambda: False, bridge_factory=lambda paths: bridge,
                guard_factory=factory, wait_for_session=wait,
            )
        self.assertIsNone(result)
        self.assertEqual(guard.activate.call_args.kwargs["activation_reason"], "assistant_session_ended")
        self.assertIsNone(guard.activate.call_args.kwargs["can_activate"])
        bridge.stop.assert_called_once()
        self.assertFalse(guard_busy(self.paths))

    def test_a_second_host_cannot_take_over_an_existing_host_lease(self):
        lock = InstanceLock(self.paths.logs / "guard_host.lock")
        lock.acquire()
        bridge_factory, factory = Mock(), Mock()
        try:
            with patch("guard_runtime.assistant_guard.configured", return_value=True), patch("guard_runtime.assistant_service.ensure_broker"):
                self.assertIsNone(run_guard(GuardConfig(), Mock(), paths=self.paths, bridge_factory=bridge_factory, guard_factory=factory))
            bridge_factory.assert_not_called()
            factory.assert_not_called()
        finally:
            lock.release()

    def test_revoked_snapshot_during_ui_tick_exits_instead_of_stranding_mainloop(self):
        # The bridge is updated by a worker: a prior permissive read cannot
        # guarantee the next snapshot still contains a session.
        root, bridge = Mock(), Mock()
        root.winfo_children.return_value = []
        bridge.should_pause.return_value = True
        bridge.snapshot.return_value = {"connected": True, "session": None}
        with patch("guard_runtime.assistant_guard.tk.Label"), patch("guard_runtime.assistant_guard.tk.Button"), patch("laptop_guard._make_power"):
            _wait_for_session(root, bridge, self.paths)
        root.quit.assert_called_once()
        root.mainloop.assert_not_called()


class WatcherLeaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = RuntimePaths(temporary.name)
        self.paths.ensure()
        set_enabled(self.paths, True)

    def watcher(self):
        root, detector = Mock(), Mock()
        detector.desktop_available.return_value = True
        detector.seconds.return_value = 910
        with patch("guard_runtime.auto_guard.tk.Label"), patch("guard_runtime.auto_guard.tk.Button"):
            watcher = AutoWatcher(root, self.paths, detector)
        watcher.policy.reset(0)
        watcher.policy.last_poll = 909
        watcher.policy.warning_at = 900
        return watcher, detector

    def test_live_lease_prevents_last_moment_idle_arming(self):
        watcher, detector = self.watcher()
        watcher.warning_visible = True
        with patch("guard_runtime.auto_guard.supervised_active", return_value=True), patch("guard_runtime.auto_guard.guard_busy", return_value=True), patch("guard_runtime.auto_guard.launch") as launch, patch("guard_runtime.auto_guard.time.monotonic", return_value=910):
            self.assertFalse(eligible(self.paths, detector))
            watcher.tick()
        launch.assert_not_called()
        self.assertFalse(watcher.warning_visible)
        self.assertEqual(watcher.policy.since, 910)

    def test_live_lease_without_host_starts_a_restoration_host_not_an_idle_guard(self):
        watcher, _ = self.watcher()
        child = Mock()
        child.poll.return_value = None
        with patch("guard_runtime.auto_guard.supervised_active", return_value=True), patch("guard_runtime.auto_guard.guard_busy", return_value=False), patch("guard_runtime.auto_guard.launch", return_value=child) as launch, patch("guard_runtime.auto_guard.time.monotonic", return_value=910):
            watcher.tick()
            watcher.tick()
        launch.assert_called_once_with("--activate-assistant")


if __name__ == "__main__":
    unittest.main()
