"""Revocable assistant credentials and bounded, authenticated work sessions.

The service owns session authority in memory. A status file is never permission
to release input. A supervised session explicitly releases physical input; a
background session never does. Credentials authenticate integrations, not models.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .assistant_security import DPAPIProtector, restrict_path
from .storage import InstanceLock

MAX_REQUEST_BYTES = 8192
MAX_CLIENTS = 64
MAX_MINUTES = 60
HEARTBEAT_SECONDS = 90
REQUEST_WINDOW_SECONDS = 60
_IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_NONCE = re.compile(r"[a-f0-9]{32,64}\Z")
_SECRET = re.compile(r"[a-f0-9]{64}\Z")


class AccessError(RuntimeError):
    """A safe-to-display authorization or storage failure; never contains keys."""


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("utf-8")


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except (OverflowError, ValueError):
        return False


def _minutes(value):
    if type(value) is not int or not 1 <= value <= MAX_MINUTES:
        raise AccessError("Duration must be a whole number from 1 to 60 minutes")
    return value


def _mac(credential, value):
    return hmac.new(bytes.fromhex(credential["secret"]), _canonical(value),
                    hashlib.sha256).hexdigest()


def sign_request(credential, command, payload=None, now=None, nonce=None, challenge=None):
    if not isinstance(challenge, str) or not _NONCE.fullmatch(challenge):
        raise AccessError("A current broker challenge is required")
    request = {"version": 1, "client_id": credential["id"], "command": command,
               "payload": {} if payload is None else payload,
               "issued_at": time.time() if now is None else now,
               "nonce": secrets.token_hex(16) if nonce is None else nonce,
               "challenge": challenge}
    try:
        if len(_canonical(request)) > MAX_REQUEST_BYTES - 100:
            raise ValueError
        request["mac"] = _mac(credential, request)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise AccessError("Invalid assistant request") from None
    return request


def verify_response(credential, request, response):
    try:
        if not isinstance(response, dict) or set(response) != {"version", "nonce", "challenge", "data", "mac"}:
            raise ValueError
        if (type(response["version"]) is not int or response["version"] != 1
                or response["nonce"] != request["nonce"]
                or response["challenge"] != request["challenge"]
                or len(_canonical(response)) > MAX_REQUEST_BYTES):
            raise ValueError
        body = {key: response[key] for key in ("version", "nonce", "challenge", "data")}
        if not isinstance(response["mac"], str) or not hmac.compare_digest(response["mac"], _mac(credential, body)):
            raise ValueError
        if not isinstance(response["data"], dict):
            raise ValueError
        return response["data"]
    except (ValueError, TypeError, KeyError, RecursionError):
        raise AccessError("Invalid response authentication") from None


class CredentialStore:
    """One encrypted registry, with atomic replacement and cross-process writes."""

    def __init__(self, paths, protector=None):
        self.paths = paths
        self.directory = paths.root / "assistant_access"
        self.path = self.directory / "credentials.bin"
        self.protector = DPAPIProtector() if protector is None else protector
        self._mutex = threading.RLock()

    def exists(self):
        return self.path.is_file()

    def _prepare(self):
        self.paths.root.mkdir(parents=True, exist_ok=True)
        self.directory.mkdir(mode=0o700, exist_ok=True)
        if self.directory.is_symlink() or self.directory.resolve().parent != self.paths.root.resolve():
            raise AccessError("Assistant credential directory is not local to this installation")
        restrict_path(self.directory)

    @contextmanager
    def _locked(self):
        with self._mutex:
            self._prepare()
            lock = InstanceLock(self.directory / "store.lock")
            deadline = time.monotonic() + 3
            while True:
                try:
                    lock.acquire()
                    break
                except RuntimeError:
                    if time.monotonic() >= deadline:
                        raise AccessError("Assistant credentials are busy") from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                lock.release()

    @staticmethod
    def _validate(data):
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError
        records = data.get("clients")
        monitor = data.get("monitor")
        if not isinstance(records, dict) or len(records) > MAX_CLIENTS or not isinstance(monitor, dict):
            raise ValueError
        if monitor.get("id") != "owner-monitor" or monitor.get("role") != "monitor":
            raise ValueError
        for identifier, record in [("owner-monitor", monitor), *records.items()]:
            if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier):
                raise ValueError
            if not isinstance(record, dict) or record.get("id") != identifier:
                raise ValueError
            if not isinstance(record.get("secret"), str) or not _SECRET.fullmatch(record["secret"]):
                raise ValueError
            if identifier != "owner-monitor":
                if record.get("role") != "client" or type(record.get("revoked")) is not bool:
                    raise ValueError
                if type(record.get("allow_supervised")) is not bool:
                    raise ValueError
                _minutes(record.get("max_minutes"))
                if not isinstance(record.get("label"), str) or not 1 <= len(record["label"]) <= 80:
                    raise ValueError
        return data

    def _read(self):
        try:
            if self.path.is_symlink() or self.path.stat().st_size > 131072:
                raise ValueError
            plain = self.protector.decrypt(self.path.read_bytes())
            return self._validate(json.loads(plain))
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            raise AccessError("Assistant credentials are unavailable or damaged") from None

    def _save(self, data):
        temporary = None
        try:
            encrypted = self.protector.encrypt(_canonical(self._validate(data)))
            fd, name = tempfile.mkstemp(prefix=".credentials-", suffix=".tmp", dir=self.directory)
            temporary = Path(name)
            with os.fdopen(fd, "wb") as stream:
                restrict_path(temporary)
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            restrict_path(self.path)
        except (OSError, ValueError, TypeError, RuntimeError):
            raise AccessError("Could not securely save assistant credentials") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def initialize(self):
        with self._locked():
            if self.path.exists():
                self._read()  # A broken store must never be replaced with new authority.
                return
            self._save({"version": 1, "monitor": {
                "id": "owner-monitor", "role": "monitor", "label": "Laptop Guard",
                "secret": secrets.token_hex(32)}, "clients": {}})

    def list_clients(self):
        if not self.exists():
            return []
        keys = ("id", "label", "allow_supervised", "max_minutes", "revoked", "created_at")
        return [{key: record.get(key) for key in keys}
                for record in self._read()["clients"].values()]

    def enroll(self, label, allow_supervised=False, max_minutes=30):
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 80 or not label.isprintable():
            raise AccessError("Integration name must contain 1 to 80 printable characters")
        if type(allow_supervised) is not bool:
            raise AccessError("Invalid visual access permission")
        _minutes(max_minutes)
        with self._locked():
            data = self._read()
            if len(data["clients"]) >= MAX_CLIENTS:
                raise AccessError("The integration limit has been reached")
            slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:32] or "assistant"
            identifier = slug + "-" + secrets.token_hex(6)
            data["clients"][identifier] = {
                "id": identifier, "label": label.strip(), "role": "client",
                "secret": secrets.token_hex(32), "allow_supervised": allow_supervised,
                "max_minutes": max_minutes, "revoked": False, "created_at": time.time()}
            self._save(data)
            return identifier

    def revoke(self, client_id):
        if not isinstance(client_id, str) or not _IDENTIFIER.fullmatch(client_id):
            raise AccessError("Unknown integration")
        with self._locked():
            data = self._read()
            if client_id not in data["clients"]:
                raise AccessError("Unknown integration")
            data["clients"][client_id]["revoked"] = True
            self._save(data)

    def credential(self, client_id):
        if not isinstance(client_id, str) or not _IDENTIFIER.fullmatch(client_id):
            raise AccessError("Unknown integration")
        data = self._read()
        record = data["monitor"] if client_id == "owner-monitor" else data["clients"].get(client_id)
        if not record or record.get("revoked"):
            raise AccessError("Integration is unavailable")
        return dict(record)

    def monitor_credential(self):
        return self.credential("owner-monitor")


class AccessService:
    """Single broker authority. Restart deliberately invalidates all sessions."""

    def __init__(self, store, clock=time.monotonic, wall=time.time, audit=None):
        self.store, self.clock, self.wall, self.audit = store, clock, wall, audit
        self._lock = threading.RLock()
        self.challenge = secrets.token_hex(16)
        self._session = None
        self._seen = {}
        self._guard = {"state": "stopped", "updated_at": None}
        self.last_end_reason = None
        self._last_mono, self._last_wall = clock(), wall()

    def _emit(self, event, **details):
        if self.audit is not None:
            self.audit(event, **details)
            return
        self.store.paths.logs.mkdir(parents=True, exist_ok=True)
        # Only the elected broker writes this file. No keys, signatures or input.
        record = {"time": self.wall(), "event": event, **details}
        with (self.store.paths.logs / "assistant_access.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def _end(self, reason):
        session, self._session = self._session, None
        self.last_end_reason = reason
        if session is not None:
            try:
                self._emit("assistant_session_ended", session_id=session["id"],
                           client_id=session["client_id"], reason=reason)
            except OSError:
                # Loss of audit storage may never keep input released.
                self.last_end_reason = "audit_unavailable"

    def tick(self):
        with self._lock:
            now, wall = self.clock(), self.wall()
            clock_bad = (not _number(now) or not _number(wall)
                         or now < self._last_mono or wall < self._last_wall - 2
                         or abs((wall - self._last_wall) - (now - self._last_mono)) > 5)
            self._last_mono, self._last_wall = now, wall
            self._seen = {key: expiry for key, expiry in self._seen.items() if expiry > now}
            if self._session is None:
                return
            session = self._session
            if clock_bad:
                self._end("clock_changed")
            elif now >= session["_deadline"] or wall >= session["expires_at"]:
                self._end("expired")
            elif now - session["_heartbeat"] >= HEARTBEAT_SECONDS:
                self._end("heartbeat_expired")
            else:
                try:
                    self.store.credential(session["client_id"])
                except AccessError:
                    self._end("credential_revoked_or_unavailable")

    def snapshot(self):
        with self._lock:
            self.tick()
            session = None
            if self._session is not None:
                session = {key: value for key, value in self._session.items() if not key.startswith("_")}
                session["remaining_seconds"] = max(0, math.ceil(min(
                    self._session["_deadline"] - self.clock(), session["expires_at"] - self.wall())))
                session["heartbeat_remaining_seconds"] = max(0, math.ceil(
                    HEARTBEAT_SECONDS - (self.clock() - self._session["_heartbeat"])))
            return {"session": session, "guard": dict(self._guard),
                    "last_end_reason": self.last_end_reason}

    def _authenticate(self, request):
        try:
            if not isinstance(request, dict) or set(request) != {
                    "version", "client_id", "command", "payload", "issued_at", "nonce", "challenge", "mac"}:
                raise ValueError
            if len(_canonical(request)) > MAX_REQUEST_BYTES or type(request["version"]) is not int or request["version"] != 1:
                raise ValueError
            if (not isinstance(request["nonce"], str) or not _NONCE.fullmatch(request["nonce"])
                    or not _number(request["issued_at"])
                    or abs(self.wall() - request["issued_at"]) > REQUEST_WINDOW_SECONDS
                    or not isinstance(request["challenge"], str)
                    or not hmac.compare_digest(request["challenge"], self.challenge)
                    or not isinstance(request["command"], str) or len(request["command"]) > 40
                    or not isinstance(request["payload"], dict) or not isinstance(request["mac"], str)):
                raise ValueError
            credential = self.store.credential(request["client_id"])
            body = {key: value for key, value in request.items() if key != "mac"}
            if not hmac.compare_digest(request["mac"], _mac(credential, body)):
                raise ValueError
            replay_key = (credential["id"], request["nonce"])
            if replay_key in self._seen or len(self._seen) >= 4096:
                raise ValueError
            self._seen[replay_key] = self.clock() + REQUEST_WINDOW_SECONDS * 2 + 1
            return credential
        except (ValueError, TypeError, KeyError, AccessError, RecursionError):
            raise AccessError("unauthorized") from None

    def _dispatch(self, credential, command, payload):
        monitor = credential["role"] == "monitor"
        if command == "status":
            return
        if command in ("guard_state", "owner_stop"):
            if not monitor:
                raise AccessError("permission_denied")
            if command == "owner_stop":
                self._end("owner_revoked")
            else:
                state = payload.get("state")
                if state not in ("armed", "supervised", "starting", "stopped", "monitoring_only"):
                    raise AccessError("invalid_request")
                self._guard = {"state": state, "updated_at": self.wall()}
            return
        if monitor:
            raise AccessError("permission_denied")
        if command == "start":
            if self._session is not None:
                raise AccessError("session_busy")
            mode = payload.get("mode", "background")
            try:
                minutes = _minutes(payload.get("minutes", 30))
            except AccessError:
                raise AccessError("invalid_duration") from None
            if mode not in ("background", "supervised"):
                raise AccessError("invalid_request")
            if minutes > credential["max_minutes"]:
                raise AccessError("permission_denied")
            if mode == "supervised" and (not credential["allow_supervised"]
                                         or payload.get("acknowledge_physical_access") is not True):
                raise AccessError("permission_denied")
            now, wall = self.clock(), self.wall()
            session = {"id": secrets.token_hex(16), "client_id": credential["id"],
                       "label": credential["label"], "mode": mode,
                       "expires_at": wall + minutes * 60,
                       "_deadline": now + minutes * 60, "_heartbeat": now}
            try:
                self._emit("assistant_session_started", session_id=session["id"],
                           client_id=credential["id"], mode=mode, minutes=minutes)
            except OSError:
                raise AccessError("audit_unavailable") from None
            self._session, self.last_end_reason = session, None
        elif command in ("heartbeat", "stop"):
            if self._session is None:
                raise AccessError("no_session")
            if (self._session["client_id"] != credential["id"]
                    or payload.get("session_id") != self._session["id"]):
                raise AccessError("session_mismatch")
            if command == "heartbeat":
                self._session["_heartbeat"] = self.clock()
            else:
                self._end("client_finished")
        else:
            raise AccessError("invalid_command")

    def handle(self, request):
        with self._lock:
            self.tick()
            if (isinstance(request, dict) and set(request) == {"version", "command"}
                    and type(request["version"]) is int and request["version"] == 1
                    and request["command"] == "challenge"):
                # Public random challenge binds authenticated messages to this
                # exact broker lifetime. Replaying it only causes denial.
                return {"version": 1, "challenge": self.challenge}
            try:
                credential = self._authenticate(request)
            except AccessError:
                return {"error": "unauthorized"}
            try:
                self._dispatch(credential, request["command"], request["payload"])
                data = {"ok": True, **self.snapshot()}
            except AccessError as exc:
                data = {"ok": False, "error": str(exc)}
            response = {"version": 1, "nonce": request["nonce"],
                        "challenge": self.challenge, "data": data}
            response["mac"] = _mac(credential, response)
            return response
