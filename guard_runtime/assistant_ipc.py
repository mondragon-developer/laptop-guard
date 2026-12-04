"""Bounded local IPC for assistant access; no TCP listener or bearer secrets.

Windows uses an overlapped, message-mode named pipe restricted to the current
Windows user and SYSTEM. HMAC authentication is supplied by assistant_access.
The Unix-domain transport exists for hardware-free development tests only;
production credential storage and broker startup remain Windows-only.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import stat
import struct
import threading
import time

MAX_MESSAGE = 16 * 1024
CONNECTION_SECONDS = 2.0


class PipeError(RuntimeError):
    """The local broker is unavailable or sent an invalid message."""


def _encode(value):
    try:
        data = json.dumps(value, ensure_ascii=True, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise PipeError("Invalid IPC message") from exc
    if not isinstance(value, dict) or len(data) > MAX_MESSAGE:
        raise PipeError("Invalid IPC message")
    return data


def _decode(data):
    if not data or len(data) > MAX_MESSAGE:
        raise PipeError("Invalid IPC message")
    try:
        def reject_constant(value):
            raise ValueError("Non-finite number")
        value = json.loads(data.decode("utf-8"), parse_constant=reject_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise PipeError("Invalid IPC message") from exc
    if not isinstance(value, dict):
        raise PipeError("Invalid IPC message")
    return value


def _timeout(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("Timeout must be positive and finite")
    return float(value)


def endpoint(paths):
    if os.name == "nt":
        from .assistant_security import current_user_sid
        identity = current_user_sid()
        key = os.path.normcase(str(Path(paths.root).resolve())) + "\0" + identity
        suffix = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return r"\\.\pipe\LaptopGuardAssistant-" + suffix
    return str(Path(paths.root) / "assistant_access" / "broker.sock")


class _WindowsPipe:
    """Small Win32 wrapper. Every pending operation is cancellable."""
    PENDING = 997
    CONNECTED = 535
    INVALID_HANDLE = ctypes.c_void_p(-1).value

    def __init__(self):
        from ctypes import wintypes as w
        self.w = w
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi = ctypes.WinDLL("advapi32", use_last_error=True)

        class Overlapped(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                        ("Offset", w.DWORD), ("OffsetHigh", w.DWORD), ("hEvent", w.HANDLE)]

        class SecurityAttributes(ctypes.Structure):
            _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                        ("bInheritHandle", w.BOOL)]

        self.Overlapped, self.SecurityAttributes = Overlapped, SecurityAttributes
        declarations = {
            "CreateNamedPipeW": ([w.LPCWSTR, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD,
                                  w.DWORD, ctypes.c_void_p], w.HANDLE),
            "CreateFileW": ([w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD,
                             w.DWORD, w.HANDLE], w.HANDLE),
            "ConnectNamedPipe": ([w.HANDLE, ctypes.c_void_p], w.BOOL),
            "DisconnectNamedPipe": ([w.HANDLE], w.BOOL),
            "SetNamedPipeHandleState": ([w.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                         ctypes.c_void_p], w.BOOL),
            "CreateEventW": ([ctypes.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR], w.HANDLE),
            "CloseHandle": ([w.HANDLE], w.BOOL),
            "ReadFile": ([w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.c_void_p, ctypes.c_void_p], w.BOOL),
            "WriteFile": ([w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.c_void_p, ctypes.c_void_p], w.BOOL),
            "WaitForSingleObject": ([w.HANDLE, w.DWORD], w.DWORD),
            "GetOverlappedResult": ([w.HANDLE, ctypes.c_void_p, ctypes.c_void_p, w.BOOL], w.BOOL),
            "CancelIoEx": ([w.HANDLE, ctypes.c_void_p], w.BOOL),
            "LocalFree": ([ctypes.c_void_p], ctypes.c_void_p),
        }
        for name, (args, result) in declarations.items():
            fn = getattr(self.kernel, name)
            fn.argtypes, fn.restype = args, result
        fn = self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        fn.argtypes = [w.LPCWSTR, w.DWORD, ctypes.c_void_p, ctypes.c_void_p]
        fn.restype = w.BOOL

    def create(self, name):
        from .assistant_security import current_user_sid
        # No inherited/default ACL: only this account and SYSTEM may connect.
        sddl = f"D:P(A;;GA;;;SY)(A;;GA;;;{current_user_sid()})"
        descriptor = ctypes.c_void_p()
        if not self.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(descriptor), None):
            raise PipeError("Cannot secure assistant pipe")
        try:
            attributes = self.SecurityAttributes(ctypes.sizeof(self.SecurityAttributes), descriptor, False)
            # DUPLEX | FIRST_PIPE_INSTANCE | OVERLAPPED; MESSAGE | READMODE_MESSAGE | REJECT_REMOTE_CLIENTS.
            handle = self.kernel.CreateNamedPipeW(name, 0x3 | 0x80000 | 0x40000000,
                                                  0x4 | 0x2 | 0x8, 1,
                                                  MAX_MESSAGE, MAX_MESSAGE, 0, ctypes.byref(attributes))
            if handle == self.INVALID_HANDLE:
                raise PipeError("Cannot create assistant pipe")
            return handle
        finally:
            self.kernel.LocalFree(descriptor)

    def open(self, name, deadline):
        while time.monotonic() < deadline:
            handle = self.kernel.CreateFileW(name, 0x80000000 | 0x40000000, 0, None,
                                             3, 0x40000000, None)  # OPEN_EXISTING, OVERLAPPED
            if handle != self.INVALID_HANDLE:
                mode = self.w.DWORD(0x2)  # message-read mode (client defaults to byte mode)
                if not self.kernel.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None):
                    self.close(handle)
                    raise PipeError("Cannot configure assistant pipe")
                return handle
            if ctypes.get_last_error() not in (2, 231):  # not found / all instances busy
                raise PipeError("Cannot connect to assistant broker")
            time.sleep(min(0.02, max(0, deadline - time.monotonic())))
        raise PipeError("Assistant broker timed out")

    def close(self, handle):
        self.kernel.CloseHandle(handle)

    def _operation(self, handle, invoke, deadline, stop=None, tick=None, connected_ok=False):
        event = self.kernel.CreateEventW(None, True, False, None)
        if not event:
            raise PipeError("Cannot create pipe operation")
        overlapped = self.Overlapped()
        overlapped.hEvent = event
        count = self.w.DWORD()
        pending = False
        try:
            if not invoke(ctypes.byref(count), ctypes.byref(overlapped)):
                error = ctypes.get_last_error()
                if connected_ok and error == self.CONNECTED:
                    return 0
                if error != self.PENDING:
                    raise PipeError("Assistant pipe operation failed")
                pending = True
                while True:
                    if stop is not None and stop.is_set():
                        raise PipeError("Assistant broker stopped")
                    if deadline is not None and time.monotonic() >= deadline:
                        raise PipeError("Assistant broker timed out")
                    if tick is not None:
                        tick()
                    wait_ms = 50 if deadline is None else max(1, min(50, int((deadline - time.monotonic()) * 1000)))
                    waited = self.kernel.WaitForSingleObject(event, wait_ms)
                    if waited == 0:
                        break
                    if waited != 258:  # WAIT_TIMEOUT
                        raise PipeError("Assistant pipe wait failed")
                pending = False
            if not self.kernel.GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(count), False):
                raise PipeError("Assistant pipe operation failed")
            return count.value
        finally:
            if pending:
                # Wait for cancellation completion before releasing buffers/OVERLAPPED.
                self.kernel.CancelIoEx(handle, ctypes.byref(overlapped))
                self.kernel.GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(count), True)
            self.close(event)

    def connect(self, handle, stop, tick):
        self._operation(handle, lambda count, ov: self.kernel.ConnectNamedPipe(handle, ov),
                        None, stop, tick, connected_ok=True)

    def read(self, handle, deadline, stop=None, tick=None):
        buffer = ctypes.create_string_buffer(MAX_MESSAGE + 1)
        count = self._operation(handle, lambda n, ov: self.kernel.ReadFile(handle, buffer, MAX_MESSAGE + 1, n, ov),
                                deadline, stop, tick)
        if not 0 < count <= MAX_MESSAGE:
            raise PipeError("Invalid IPC message")
        return buffer.raw[:count]

    def write(self, handle, data, deadline, stop=None, tick=None):
        buffer = ctypes.create_string_buffer(data)
        count = self._operation(handle, lambda n, ov: self.kernel.WriteFile(handle, buffer, len(data), n, ov),
                                deadline, stop, tick)
        if count != len(data):
            raise PipeError("Incomplete IPC message")


def _socket_receive(sock, deadline=None):
    deadline = time.monotonic() + (sock.gettimeout() or CONNECTION_SECONDS) if deadline is None else deadline
    def exact(length):
        chunks = bytearray()
        while len(chunks) < length:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PipeError("Assistant broker timed out")
            sock.settimeout(remaining)
            item = sock.recv(length - len(chunks))
            if not item:
                raise PipeError("Incomplete IPC message")
            chunks.extend(item)
        return bytes(chunks)
    size = struct.unpack("!I", exact(4))[0]
    if not 0 < size <= MAX_MESSAGE:
        raise PipeError("Invalid IPC message")
    return exact(size)


def _socket_send(sock, data):
    sock.sendall(struct.pack("!I", len(data)) + data)


class PipeServer:
    def __init__(self, paths, handler, tick=None):
        self.paths, self.handler = paths, handler
        self.tick = tick or (lambda: None)
        self.ready = threading.Event()

    def serve(self, stop_event):
        if os.name == "nt":
            self._serve_windows(stop_event)
        else:
            self._serve_unix(stop_event)

    def _respond(self, data):
        try:
            return _encode(self.handler(_decode(data)))
        except (ValueError, TypeError, RuntimeError, OSError):
            return _encode({"error": "request_failed"})

    def _serve_windows(self, stop):
        api = _WindowsPipe()
        handle = api.create(endpoint(self.paths))
        self.ready.set()
        try:
            while not stop.is_set():
                try:
                    api.connect(handle, stop, self.tick)
                    deadline = time.monotonic() + CONNECTION_SECONDS
                    data = api.read(handle, deadline, stop, self.tick)
                    api.write(handle, self._respond(data), deadline, stop, self.tick)
                    # Client acknowledges after reading. This replaces an unbounded FlushFileBuffers.
                    api.read(handle, min(deadline, time.monotonic() + 0.25), stop, self.tick)
                except PipeError:
                    pass
                finally:
                    api.kernel.DisconnectNamedPipe(handle)
                self.tick()
        finally:
            self.ready.clear()
            api.close(handle)

    def _serve_unix(self, stop):
        path = Path(endpoint(self.paths))
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        details = path.parent.lstat()
        if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.getuid():
            raise PipeError("Unsafe local IPC directory")
        path.parent.chmod(0o700)
        if path.exists() or path.is_symlink():
            details = path.lstat()
            if not stat.S_ISSOCK(details.st_mode) or details.st_uid != os.getuid():
                raise PipeError("Unsafe local IPC path")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise PipeError("Assistant pipe is already in use")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(4)
            listener.settimeout(0.1)
            self.ready.set()
            try:
                while not stop.is_set():
                    self.tick()
                    try:
                        client, _ = listener.accept()
                    except socket.timeout:
                        continue
                    with client:
                        client.settimeout(CONNECTION_SECONDS)
                        try:
                            _socket_send(client, self._respond(_socket_receive(client)))
                        except (OSError, PipeError):
                            pass
            finally:
                self.ready.clear()
                path.unlink(missing_ok=True)


def request(paths, wire, timeout=2.0):
    data = _encode(wire)  # validate before opening any connection
    timeout = _timeout(timeout)
    if os.name == "nt":
        api = _WindowsPipe()
        deadline = time.monotonic() + timeout
        handle = api.open(endpoint(paths), deadline)
        try:
            api.write(handle, data, deadline)
            result = _decode(api.read(handle, deadline))
            api.write(handle, b"ack", deadline)
            return result
        finally:
            api.close(handle)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            deadline = time.monotonic() + timeout
            sock.settimeout(timeout)
            sock.connect(endpoint(paths))
            _socket_send(sock, data)
            return _decode(_socket_receive(sock, deadline))
    except OSError as exc:
        raise PipeError("Assistant broker unavailable") from exc


def call(paths, credential, command, payload=None, timeout=2.0):
    from .assistant_access import sign_request, verify_response
    deadline = time.monotonic() + _timeout(timeout)
    challenge = request(paths, {"version": 1, "command": "challenge"}, timeout)
    if (not isinstance(challenge, dict) or set(challenge) != {"version", "challenge"}
            or type(challenge.get("version")) is not int or challenge["version"] != 1
            or not isinstance(challenge.get("challenge"), str)
            or not re.fullmatch(r"[a-f0-9]{32}", challenge["challenge"])):
        raise PipeError("Invalid broker challenge")
    wire = sign_request(credential, command, payload, challenge=challenge["challenge"])
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PipeError("Assistant broker timed out")
    return verify_response(credential, wire, request(paths, wire, remaining))


def monitor_status(paths, timeout=0.5):
    """No initialization/relaunch side effects, and no permissive cache."""
    unavailable = {"connected": False, "session": None,
                   "guard": {"state": "unknown", "updated_at": None},
                   "last_end_reason": "broker_unavailable"}
    try:
        from .assistant_access import CredentialStore
        store = CredentialStore(paths)
        if not store.exists():
            return unavailable
        result = call(paths, store.monitor_credential(), "status", timeout=timeout)
        if result.get("ok") is not True:
            return unavailable
        return {**result, "connected": True}
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return unavailable
