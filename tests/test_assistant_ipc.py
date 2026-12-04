"""Local transport and CLI tests; never install input hooks or show a window."""
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import assistantctl
from guard_runtime.assistant_access import AccessError, AccessService, CredentialStore, sign_request, verify_response
from guard_runtime.assistant_ipc import (MAX_MESSAGE, PipeError, PipeServer, _decode, _encode,
                                        _socket_receive, call, endpoint, monitor_status, request)
from guard_runtime.storage import RuntimePaths
from guard_runtime.assistant_service import _SessionPower, ensure_guard_host


class TestProtector:
    def encrypt(self, data):
        return b"test:" + bytes(value ^ 0x97 for value in data)

    def decrypt(self, data):
        if not data.startswith(b"test:"):
            raise ValueError("invalid test fixture")
        return bytes(value ^ 0x97 for value in data[5:])


class PipeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = RuntimePaths(folder.name)

    def start_server(self, handler, tick=None):
        stop = threading.Event()
        server = PipeServer(self.paths, handler, tick=tick)
        errors = []
        def serve():
            try:
                server.serve(stop)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        def cleanup():
            stop.set()
            thread.join(3)
            self.assertFalse(thread.is_alive(), "IPC server did not stop")
            self.assertFalse(errors)
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 3
        while not server.ready.wait(0.02) and not errors and time.monotonic() < deadline:
            pass
        if os.name != "nt" and errors and isinstance(errors[0], PermissionError) and errors[0].errno == 1:
            errors.clear()
            self.skipTest("This sandbox forbids binding local sockets; run native pipe tests on Windows")
        self.assertTrue(server.ready.is_set(), repr(errors))
        return server, stop

    def test_multiple_round_trips_and_clean_shutdown(self):
        ticks = Mock()
        self.start_server(lambda wire: {"received": wire["value"]}, tick=ticks)
        for number in range(5):
            self.assertEqual(request(self.paths, {"value": number}), {"received": number})
        self.assertTrue(ticks.called)

    def test_real_signed_exchange_rejects_replay_and_does_not_transmit_secret(self):
        store = CredentialStore(self.paths, protector=TestProtector())
        store.initialize()
        credential = store.credential(store.enroll("Transport test"))
        service = AccessService(store)
        self.start_server(service.handle, service.tick)
        hello = request(self.paths, {"version": 1, "command": "challenge"})
        wire = sign_request(credential, "start", {"mode": "background", "minutes": 1}, challenge=hello["challenge"])
        self.assertNotIn(credential["secret"], json.dumps(wire))
        response = request(self.paths, wire)
        state = verify_response(credential, wire, response)
        self.assertTrue(state["ok"])
        self.assertEqual(state["session"]["mode"], "background")
        with self.assertRaises(AccessError):
            verify_response(credential, wire, request(self.paths, wire))

    def test_client_handshake_binds_request_to_running_broker(self):
        store = CredentialStore(self.paths, protector=TestProtector())
        store.initialize()
        credential = store.credential(store.enroll("Protocol test"))
        service = AccessService(store)
        with patch("guard_runtime.assistant_ipc.request", side_effect=lambda paths, wire, timeout: service.handle(wire)) as exchange:
            result = call(self.paths, credential, "status")
        self.assertTrue(result["ok"])
        self.assertEqual(exchange.call_count, 2)
        signed = exchange.call_args_list[1].args[1]
        self.assertEqual(signed["challenge"], service.challenge)
        self.assertNotIn(credential["secret"], json.dumps(signed))

    def test_invalid_server_challenge_is_rejected_before_signing(self):
        with patch("guard_runtime.assistant_ipc.request", return_value={"version": 1, "challenge": "bad"}), \
                patch("guard_runtime.assistant_access.sign_request") as sign:
            with self.assertRaises(PipeError):
                call(self.paths, {}, "status")
        sign.assert_not_called()

    def test_oversized_request_is_rejected_before_opening_transport(self):
        with patch("guard_runtime.assistant_ipc.socket.socket") as opened:
            with self.assertRaises(PipeError):
                request(self.paths, {"large": "x" * MAX_MESSAGE})
            opened.assert_not_called()

    def test_invalid_json_types_and_nonfinite_numbers(self):
        for value in ([], None, {"value": float("inf")}, {"value": float("nan")}):
            with self.subTest(value=type(value).__name__), self.assertRaises(PipeError):
                _encode(value)
        for wire in (b"[]", b"null", b'{"value":NaN}', b"\xff", b"x" * (MAX_MESSAGE + 1)):
            with self.assertRaises(PipeError):
                _decode(wire)

    def test_missing_server_has_bounded_failure(self):
        started = time.monotonic()
        with self.assertRaises(PipeError):
            request(self.paths, {"command": "status"}, timeout=0.15)
        self.assertLess(time.monotonic() - started, 1)

    def test_bad_timeout_never_opens_transport(self):
        for value in (True, 0, -1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                request(self.paths, {}, timeout=value)

    def test_monitor_failure_has_no_cached_permission(self):
        with patch("guard_runtime.assistant_access.CredentialStore") as store:
            store.return_value.exists.return_value = True
            with patch("guard_runtime.assistant_ipc.call", side_effect=PipeError("unavailable")):
                status = monitor_status(self.paths)
        self.assertFalse(status["connected"])
        self.assertIsNone(status["session"])
        self.assertEqual(status["guard"]["state"], "unknown")

    @unittest.skipIf(os.name == "nt", "Unix test transport only")
    def test_unix_socket_permissions_and_existing_server(self):
        self.start_server(lambda wire: {"ok": True})
        path = Path(endpoint(self.paths))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        with self.assertRaises(PipeError):
            PipeServer(self.paths, lambda wire: wire).serve(threading.Event())
        self.assertEqual(request(self.paths, {}), {"ok": True})

    @unittest.skipIf(os.name == "nt", "Unix test transport only")
    def test_slow_partial_message_uses_total_deadline(self):
        one, two = socket.socketpair()
        self.addCleanup(one.close)
        self.addCleanup(two.close)
        one.settimeout(0.15)
        def drip():
            try:
                for byte in struct.pack("!I", 10) + b"0123456789":
                    two.send(bytes([byte]))
                    time.sleep(0.05)
            except OSError:
                pass
        producer = threading.Thread(target=drip, daemon=True)
        producer.start()
        started = time.monotonic()
        with self.assertRaises((PipeError, OSError)):
            _socket_receive(one)
        self.assertLess(time.monotonic() - started, 0.35)
        one.close()
        producer.join(1)


class ClientTests(unittest.TestCase):
    def test_parse_supervised_requires_acknowledgement_before_side_effects(self):
        with patch.object(assistantctl, "execute") as execute, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as failed:
                assistantctl.main(["start", "--client", "example", "--mode", "supervised"])
        self.assertEqual(failed.exception.code, 2)
        execute.assert_not_called()

    def test_duration_and_run_command_are_validated(self):
        for argv in (["start", "--client", "c", "--minutes", "61"],
                     ["start", "--client", "c", "--minutes", "nan"],
                     ["run", "--client", "c"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                assistantctl.parse_args(argv)

    def test_default_mode_and_output_placement(self):
        for argv in (["--output", "status.json", "status", "--client", "c"],
                     ["status", "--client", "c", "--output", "status.json"]):
            args = assistantctl.parse_args(argv)
            self.assertEqual(args.output, Path("status.json"))
        args = assistantctl.parse_args(["run", "--client", "c", "--", "python", "a.py"])
        self.assertEqual(args.mode, "background")
        self.assertEqual(args.command, ["python", "a.py"])

    def test_cli_does_not_offer_owner_authority(self):
        for operation in ("enroll", "revoke", "owner-stop"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                assistantctl.parse_args([operation])

    def test_cli_exception_does_not_expose_secret(self):
        captured = io.StringIO()
        with patch.object(assistantctl.sys, "platform", "win32"), \
                patch.object(assistantctl, "execute", side_effect=RuntimeError("DO-NOT-PRINT-SECRET")), \
                contextlib.redirect_stdout(captured):
            code = assistantctl.main(["status", "--client", "c"])
        self.assertEqual(code, 3)
        self.assertNotIn("DO-NOT-PRINT-SECRET", captured.getvalue())
        self.assertEqual(json.loads(captured.getvalue())["error"], "assistant_access_unavailable")

    def test_run_heartbeats_and_stops_lease_without_shell(self):
        args = assistantctl.parse_args(["run", "--client", "c", "--", "python", "job.py"])
        child = Mock()
        child.wait.side_effect = [subprocess.TimeoutExpired("child", 20), 0]
        child.poll.return_value = 0
        state = {"ok": True, "session": {"id": "session"}}
        with patch("guard_runtime.assistant_ipc.call", side_effect=[state, {"ok": True, "session": None}]) as call, \
                patch.object(assistantctl.subprocess, "Popen", return_value=child) as launch:
            result, code = assistantctl._run_task(args, None, {"id": "c"}, state)
        self.assertEqual(code, 0)
        self.assertTrue(result["task_finished"])
        self.assertTrue(result["session_end_confirmed"])
        self.assertNotIn("session_finished", result)
        launch.assert_called_once_with(["python", "job.py"], shell=False)
        self.assertEqual([item.args[2] for item in call.call_args_list], ["heartbeat", "stop"])

    def test_run_does_not_launch_before_guard_acknowledges_visual_release(self):
        args = assistantctl.parse_args(["run", "--client", "c", "--mode", "supervised",
                                       "--acknowledge-physical-access", "--", "python", "job.py"])
        state = {"ok": True, "session": {"id": "session"}, "guard": {"state": "armed", "updated_at": time.time()}}
        with patch("guard_runtime.assistant_ipc.call", return_value=state) as call, \
                patch.object(assistantctl.time, "monotonic", side_effect=[0, 10]), \
                patch.object(assistantctl.subprocess, "Popen") as launch:
            result, code = assistantctl._run_task(args, None, {"id": "c"}, state)
        self.assertEqual(code, 3)
        self.assertEqual(result["error"], "guard_did_not_release_input")
        launch.assert_not_called()
        self.assertEqual(call.call_args_list[-1].args[2], "stop")

    def test_successful_task_does_not_claim_session_finished_if_stop_failed(self):
        args = assistantctl.parse_args(["run", "--client", "c", "--", "python", "job.py"])
        child = Mock()
        child.wait.return_value = child.poll.return_value = 0
        with patch("guard_runtime.assistant_ipc.call", side_effect=PipeError("unavailable")), \
                patch.object(assistantctl.subprocess, "Popen", return_value=child):
            result, code = assistantctl._run_task(args, None, {"id": "c"}, {"session": {"id": "session"}})
        self.assertEqual(code, 3)
        self.assertFalse(result["ok"])
        self.assertTrue(result["task_finished"])
        self.assertTrue(result["session_end_attempted"])
        self.assertFalse(result["session_end_confirmed"])
        self.assertEqual(result["error"], "session_end_unconfirmed")

    def test_child_cleanup_failure_still_requests_session_stop(self):
        args = assistantctl.parse_args(["run", "--client", "c", "--", "python", "job.py"])
        child = Mock()
        child.wait.side_effect = subprocess.TimeoutExpired("child", 20)
        child.poll.return_value = None
        child.terminate.side_effect = OSError("Cannot terminate")
        with patch("guard_runtime.assistant_ipc.call", side_effect=[
                {"ok": False, "error": "no_session"}, {"ok": True, "session": None}]) as call, \
                patch.object(assistantctl.subprocess, "Popen", return_value=child):
            result, code = assistantctl._run_task(args, None, {"id": "c"}, {"session": {"id": "session"}})
        self.assertEqual(code, 3)
        self.assertFalse(result["child_stop_confirmed"])
        self.assertTrue(result["session_end_confirmed"])
        self.assertEqual([item.args[2] for item in call.call_args_list], ["heartbeat", "stop"])

    def test_visual_task_stops_on_stale_or_rearmed_guard(self):
        args = assistantctl.parse_args(["run", "--client", "c", "--mode", "supervised",
                                       "--acknowledge-physical-access", "--", "python", "job.py"])
        for guard in ({"state": "armed", "updated_at": time.time()},
                      {"state": "supervised", "updated_at": time.time() - 10}):
            child = Mock()
            child.wait.side_effect = [subprocess.TimeoutExpired("child", 20), 0]
            child.poll.return_value = None
            session = {"id": "session"}
            with self.subTest(guard=guard), patch("guard_runtime.assistant_ipc.call", side_effect=[
                    {"ok": True, "session": session, "guard": {"state": "supervised", "updated_at": time.time()}},
                    {"ok": True, "session": session, "guard": guard},
                    {"ok": True, "session": None}]) as call, \
                    patch.object(assistantctl.subprocess, "Popen", return_value=child):
                result, code = assistantctl._run_task(args, None, {"id": "c"}, {"session": session})
            self.assertEqual(code, 3)
            self.assertEqual(result["error"], "guard_no_longer_released")
            self.assertTrue(result["session_end_confirmed"])
            child.terminate.assert_called_once()
            self.assertEqual(call.call_args_list[-1].args[2], "stop")

    def test_visual_ipc_failure_terminates_child_and_attempts_stop(self):
        args = assistantctl.parse_args(["run", "--client", "c", "--mode", "supervised",
                                       "--acknowledge-physical-access", "--", "python", "job.py"])
        child = Mock()
        child.wait.side_effect = [subprocess.TimeoutExpired("child", 20), 0]
        child.poll.return_value = None
        session = {"id": "session"}
        with patch("guard_runtime.assistant_ipc.call", side_effect=[
                {"ok": True, "session": session, "guard": {"state": "supervised", "updated_at": time.time()}},
                PipeError("do not expose transport details"), {"ok": True, "session": None}]) as call, \
                patch.object(assistantctl.subprocess, "Popen", return_value=child):
            result, code = assistantctl._run_task(args, None, {"id": "c"}, {"session": session})
        self.assertEqual(code, 3)
        self.assertEqual(result["error"], "task_or_session_unavailable")
        self.assertTrue(result["session_end_confirmed"])
        child.terminate.assert_called_once()
        self.assertEqual(call.call_args_list[-1].args[2], "stop")


class ServiceTests(unittest.TestCase):
    def test_monitoring_only_host_does_not_spawn_a_second_host(self):
        state = {"connected": True, "session": {"mode": "supervised"},
                 "guard": {"state": "monitoring_only", "updated_at": time.time()}}
        with patch("guard_runtime.assistant_service.sys.platform", "win32"), \
                patch("guard_runtime.assistant_ipc.monitor_status", return_value=state), \
                patch("guard_runtime.assistant_service._launch") as launch:
            self.assertTrue(ensure_guard_host(Mock()))
        launch.assert_not_called()

    def test_power_request_follows_lease_without_changing_power_plan(self):
        service, power = Mock(), Mock()
        lease_power = _SessionPower(service, power)
        service.snapshot.return_value = {"session": None}
        lease_power.tick()
        power.prevent_shutdown.assert_not_called()
        service.snapshot.return_value = {"session": {"mode": "background"}}
        lease_power.handle({"command": "start"})
        lease_power.tick()
        power.prevent_shutdown.assert_called_once()
        service.snapshot.return_value = {"session": None}
        lease_power.tick()
        lease_power.close()
        power.restore.assert_called_once()

    def test_power_request_is_released_on_broker_cleanup(self):
        service, power = Mock(), Mock()
        service.snapshot.return_value = {"session": {"mode": "supervised"}}
        lease_power = _SessionPower(service, power)
        lease_power.tick()
        lease_power.close()
        power.restore.assert_called_once()
        self.assertFalse(lease_power.held)


if __name__ == "__main__":
    unittest.main()
