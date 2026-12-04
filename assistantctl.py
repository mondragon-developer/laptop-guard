"""Assistant-only client. Owner enrollment and revocation live in the app UI.

No password is accepted on the command line. --client selects an already
enrolled local credential. A supervised lease temporarily releases physical
keyboard/mouse input and therefore requires an explicit acknowledgement.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time

from guard_runtime.storage import RuntimePaths


def _identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise argparse.ArgumentTypeError("Use the integration/session ID shown by Laptop Guard")
    return value


def _minutes(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Minutes must be an integer from 1 to 60") from None
    if not 1 <= number <= 60:
        raise argparse.ArgumentTypeError("Minutes must be an integer from 1 to 60")
    return number


def parser():
    result = argparse.ArgumentParser(description="Laptop Guard assistant access (Windows)")
    result.add_argument("--output", type=Path, help="Write safe JSON to this file (useful with the packaged app)")
    commands = result.add_subparsers(dest="operation", required=True)
    for operation in ("clients", "status", "start", "heartbeat", "stop", "run"):
        sub = commands.add_parser(operation)
        sub.add_argument("--output", type=Path, default=argparse.SUPPRESS)
        if operation != "clients":
            sub.add_argument("--client", required=True, type=_identifier)
        if operation in ("start", "run"):
            sub.add_argument("--mode", choices=("background", "supervised"), default="background")
            sub.add_argument("--minutes", type=_minutes, default=30)
            sub.add_argument("--acknowledge-physical-access", action="store_true")
        if operation in ("heartbeat", "stop"):
            sub.add_argument("--session", required=True, type=_identifier)
        if operation == "run":
            sub.add_argument("command", nargs=argparse.REMAINDER)
    return result


def parse_args(argv=None):
    argument_parser = parser()
    args = argument_parser.parse_args(argv)
    if args.operation in ("start", "run") and args.mode == "supervised" and not args.acknowledge_physical_access:
        argument_parser.error("Supervised mode releases physical input; add --acknowledge-physical-access")
    if args.operation == "run":
        if args.command[:1] == ["--"]:
            args.command = args.command[1:]
        if not args.command:
            argument_parser.error("run requires a command after --")
    return args


def _write_result(args, result):
    value = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(value, encoding="utf-8")
    elif sys.stdout is not None:
        sys.stdout.write(value)


def _stop_child(child):
    """Stop only the directly launched process; detached descendants are not managed."""
    if child is not None and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


def _guard_released(state):
    guard = state.get("guard") or {}
    updated = guard.get("updated_at")
    return (guard.get("state") == "supervised" and type(updated) in (int, float)
            and 0 <= time.time() - updated < 5)


def _run_task(args, paths, credential, started):
    from guard_runtime.assistant_ipc import call
    session = started.get("session") or {}
    session_id = session.get("id")
    if not session_id:
        return {"ok": False, "error": "session_not_started"}, 3
    child = None

    def perform():
        nonlocal child
        if args.mode == "supervised":
            deadline = time.monotonic() + 8
            while True:
                state = call(paths, credential, "status")
                current = state.get("session") or {}
                if current.get("id") != session_id or state.get("ok") is not True:
                    return {"ok": False, "error": "session_ended_before_task"}, 3
                if _guard_released(state):
                    break
                if time.monotonic() >= deadline:
                    return {"ok": False, "error": "guard_did_not_release_input"}, 3
                time.sleep(0.1)
        child = subprocess.Popen(args.command, shell=False)
        while True:
            try:
                code = child.wait(timeout=20)
                return {"ok": code == 0, "session_id": session_id,
                        "child_exit_code": code, "task_finished": True}, code if code >= 0 else 1
            except subprocess.TimeoutExpired:
                renewed = call(paths, credential, "heartbeat", {"session_id": session_id})
                current = renewed.get("session") or {}
                if renewed.get("ok") is not True or current.get("id") != session_id:
                    return {"ok": False, "error": "session_expired_or_revoked", "session_id": session_id}, 3
                if args.mode == "supervised" and not _guard_released(renewed):
                    return {"ok": False, "error": "guard_no_longer_released", "session_id": session_id}, 3

    try:
        result, code = perform()
    except KeyboardInterrupt:
        result, code = {"ok": False, "error": "interrupted", "session_id": session_id}, 130
    except (OSError, RuntimeError, ValueError):
        result, code = {"ok": False, "error": "task_or_session_unavailable", "session_id": session_id}, 3
    finally:
        child_stop_failed = False
        session_end_confirmed = False
        try:
            _stop_child(child)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            child_stop_failed = True
        finally:
            # A child cleanup failure may never skip the request to revoke its lease.
            try:
                stopped = call(paths, credential, "stop", {"session_id": session_id})
                session_end_confirmed = (
                    stopped.get("ok") is True
                    and (stopped.get("session") or {}).get("id") != session_id
                ) or stopped.get("error") == "no_session"
            except (OSError, RuntimeError, ValueError):
                # The broker/guard also enforce hard expiry and missed-heartbeat timeout.
                pass
    result.update(session_end_attempted=True, session_end_confirmed=session_end_confirmed)
    if child_stop_failed:
        result.update(ok=False, child_stop_confirmed=False)
        result.setdefault("error", "child_stop_failed")
        if code == 0:
            code = 3
    if not session_end_confirmed:
        result["ok"] = False
        result.setdefault("error", "session_end_unconfirmed")
        if code == 0:
            code = 3
    return result, code


def execute(args, paths):
    from guard_runtime.assistant_access import CredentialStore
    from guard_runtime.assistant_ipc import call
    from guard_runtime.assistant_service import ensure_broker, ensure_guard_host
    store = CredentialStore(paths)
    if args.operation == "clients":
        configured = store.exists()
        return {"ok": True, "configured": configured,
                "clients": store.list_clients() if configured else []}, 0
    if not store.exists():
        return {"ok": False, "error": "owner_enrollment_required"}, 3
    credential = store.credential(args.client)
    if credential.get("role") != "client":
        return {"ok": False, "error": "client_credential_required"}, 3
    if not ensure_broker(paths):
        return {"ok": False, "error": "broker_unavailable"}, 3
    operation = "start" if args.operation == "run" else args.operation
    payload = None
    if operation == "start":
        payload = {"mode": args.mode, "minutes": args.minutes,
                   "acknowledge_physical_access": args.acknowledge_physical_access}
    elif operation in ("heartbeat", "stop"):
        payload = {"session_id": args.session}
    result = call(paths, credential, operation, payload)
    if result.get("ok") is not True:
        return result, 3
    if operation == "start" and args.mode == "supervised":
        ensure_guard_host(paths)
    if args.operation == "run":
        return _run_task(args, paths, credential, result)
    return result, 0


def main(argv=None, paths=None):
    # Argument validation must happen before imports/storage/IPC side effects.
    args = parse_args(argv)
    if sys.platform != "win32":
        result, code = {"ok": False, "error": "windows_required"}, 3
    else:
        try:
            result, code = execute(args, paths or RuntimePaths())
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            # Never interpolate a command, credential, request, or exception into output.
            result, code = {"ok": False, "error": "assistant_access_unavailable"}, 3
    try:
        _write_result(args, result)
    except (OSError, ValueError):
        if sys.stderr is not None:
            sys.stderr.write("Could not write assistant status output.\n")
        return 3
    return code


if __name__ == "__main__":
    raise SystemExit(main())
