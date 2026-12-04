"""Owner-only controls for assistant credentials; never expose credential values."""
from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

from .storage import RuntimePaths


def _canonical_combo(value: str) -> bytes:
    from laptop_guard import normalize_combo

    # The guard recognises a set of pressed keys, not their textual order.
    combo = normalize_combo(value)
    return hashlib.sha256("+".join(sorted(combo)).encode("utf-8")).digest()


def read_owner_combo(path: Path) -> tuple[str, ...]:
    """Reject missing/corrupt settings instead of authenticating a default combo."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        combo = data["key_combo"]
        if not isinstance(combo, list) or not combo or not all(
            isinstance(key, str) and key for key in combo
        ):
            raise ValueError
        _canonical_combo("+".join(combo))
        return tuple(combo)
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("Owner settings are unavailable or invalid") from None


class OwnerAuthenticator:
    """Bound attempts for this administration window; no fallback credential."""

    def __init__(self, expected_combo, *, clock=time.monotonic):
        self._expected = _canonical_combo("+".join(expected_combo))
        self._clock = clock
        self._failures = 0
        self._blocked_until = 0.0

    @property
    def wait_seconds(self) -> int:
        return max(0, int(self._blocked_until - self._clock() + 0.999))

    def verify(self, supplied: str) -> bool:
        if self.wait_seconds:
            return False
        try:
            actual = _canonical_combo(supplied)
        except (ValueError, TypeError, AttributeError):
            actual = hashlib.sha256(b"invalid-combination").digest()
        if hmac.compare_digest(self._expected, actual):
            self._failures = 0
            return True
        self._failures += 1
        if self._failures >= 3:
            self._blocked_until = self._clock() + 30
            self._failures = 0
        return False


def status_text(status: dict, *, now=None) -> str:
    """Describe observed protection, never infer it from a requested session."""
    if not status.get("connected", False):
        return "Estado no confirmado: el servicio local no responde."
    now = time.time() if now is None else now
    guard = status.get("guard") or {}
    updated = guard.get("updated_at")
    fresh = isinstance(updated, (int, float)) and 0 <= now - updated <= 8
    state = guard.get("state") if fresh else None
    labels = {
        "armed": "Entrada bloqueada por Laptop Guard.",
        "monitoring_only": "Vigilancia activa; teclado y mouse NO bloqueados.",
        "supervised": "Entrada física liberada: trabajo visual supervisado.",
        "starting": "Aplicando protección; esperando confirmación.",
        "stopped": "La protección de entrada no está activa.",
    }
    message = labels.get(state, "Estado de protección no confirmado.")
    session = status.get("session")
    if session:
        seconds = max(0, int(session.get("remaining_seconds", 0)))
        mode = "visual supervisado" if session.get("mode") == "supervised" else "segundo plano"
        message += (
            f"\nSesión: {session.get('label', 'Asistente')} · {mode}"
            f" · {seconds // 60:02d}:{seconds % 60:02d} restantes."
        )
        if session.get("mode") == "supervised" and state != "supervised":
            message += "\nLa liberación del escritorio todavía no está confirmada."
    else:
        message += "\nNo hay una sesión de asistente autorizada."
    return message


class AssistantSettings:
    def __init__(self, root, paths=None):
        self.root = root
        self.paths = paths or RuntimePaths()
        self.store = None
        self._closed = False
        self._poll_id = None
        self._future = None
        self._executor = None
        self._clients = {}
        self.root.title("Laptop Guard — acceso de asistentes")
        self.root.resizable(True, True)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._clear()
        self.root.deiconify()
        if sys.platform != "win32":
            self._unavailable("El acceso de asistentes está disponible actualmente en Windows.")
            return
        from laptop_guard import CONFIG_FILE

        try:
            self._auth = OwnerAuthenticator(read_owner_combo(Path(CONFIG_FILE)))
        except ValueError:
            self._unavailable(
                "No se pudo verificar la configuración del propietario.\n"
                "Configura una combinación válida en Laptop Guard antes de autorizar asistentes."
            )
            return
        self._show_authentication()

    def _clear(self):
        for widget in self.root.winfo_children():
            widget.destroy()

    def _unavailable(self, text):
        ttk.Label(self.root, text=text, wraplength=640, padding=20).pack(fill="x")
        ttk.Button(self.root, text="Cerrar", command=self.close).pack(pady=(0, 15))

    def _show_authentication(self):
        frame = ttk.Frame(self.root, padding=20)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Verificar propietario", font=("Arial", 13, "bold")).pack(anchor="w")
        ttk.Label(
            frame,
            text="Escribe tu combinación actual, separando las teclas con +.\n"
                 "Se verifica localmente y no se guarda en los registros.",
            padding=(0, 10),
        ).pack(anchor="w")
        self._entry = ttk.Entry(frame, show="•", width=35)
        self._entry.pack(anchor="w", fill="x")
        self._entry.bind("<Return>", lambda event: self._authenticate())
        self._auth_message = ttk.Label(frame, text="", wraplength=550)
        self._auth_message.pack(anchor="w", pady=10)
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Continuar", command=self._authenticate).pack(side="left")
        ttk.Button(buttons, text="Cerrar", command=self.close).pack(side="right")
        self._entry.focus_set()

    def _authenticate(self):
        supplied = self._entry.get()
        self._entry.delete(0, "end")
        if not self._auth.verify(supplied):
            wait = self._auth.wait_seconds
            message = f"Espera {wait} segundos antes de volver a intentar." if wait else "No se pudo verificar la combinación."
            self._auth_message.config(text=message)
            return
        # Imports, registry reads and mutations happen only after owner verification.
        from .assistant_access import CredentialStore
        from .assistant_service import ensure_broker

        try:
            self.store = CredentialStore(self.paths)
            self.store.initialize()
        except Exception:
            self._clear()
            self._unavailable(
                "No se pudo abrir el almacén de credenciales.\n"
                "No se han reemplazado las credenciales existentes. Revisa la cuenta y los permisos de Windows."
            )
            return
        self._show_controls()
        try:
            ensure_broker(self.paths)
        except Exception:
            self._info.config(text="El servicio local no está disponible. Puedes volver a actualizar el estado.")
        self.refresh_clients()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="guard-assistant-ui")
        self._poll()

    def _show_controls(self):
        self._clear()
        frame = ttk.Frame(self.root, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Acceso de asistentes", font=("Arial", 14, "bold")).pack(anchor="w")
        ttk.Label(
            frame,
            text="Llaves locales por integración. Los secretos nunca se muestran aquí.",
            wraplength=780,
        ).pack(anchor="w", pady=(4, 8))
        self._status = ttk.Label(frame, text="Consultando estado…", wraplength=780)
        self._status.pack(anchor="w", pady=(0, 6))
        self._stop_button = ttk.Button(
            frame, text="Finalizar sesión activa", command=self._stop, state="disabled"
        )
        self._stop_button.pack(anchor="w", pady=(0, 10))

        # The management table and enrollment form are alternatives, not a long
        # vertical stack. Native notebook traversal keeps both reachable by
        # keyboard without reducing text size on high-DPI laptop displays.
        self._notebook = ttk.Notebook(frame)
        self._notebook.pack(fill="both", expand=True)
        self._integrations_page = ttk.Frame(self._notebook, padding=10)
        self._enrollment_page = ttk.Frame(self._notebook, padding=12)
        self._notebook.add(self._integrations_page, text="Integraciones", underline=0)
        self._notebook.add(self._enrollment_page, text="Autorizar integración", underline=0)
        self._notebook.enable_traversal()

        table = ttk.Frame(self._integrations_page)
        table.pack(fill="both", expand=True)
        columns = ("id", "label", "mode", "minutes", "state")
        self._tree = ttk.Treeview(table, columns=columns, show="headings", height=7, selectmode="browse")
        headings = (("id", "Identificador", 220), ("label", "Integración", 160),
                    ("mode", "Permisos", 175), ("minutes", "Máx. minutos", 95), ("state", "Credencial", 100))
        for key, text, width in headings:
            self._tree.heading(key, text=text)
            self._tree.column(key, width=width, minwidth=70, stretch=True)
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=scrollbar.set)
        self._tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self._tree.bind("<<TreeviewSelect>>", lambda event: self._selection_changed())

        row = ttk.Frame(self._integrations_page)
        row.pack(fill="x", pady=(10, 0))
        self._revoke_button = ttk.Button(row, text="Revocar seleccionada", command=self._revoke, state="disabled")
        self._revoke_button.pack(side="left")
        ttk.Button(row, text="Actualizar", command=self.refresh_clients).pack(side="right")

        enrollment = self._enrollment_page
        ttk.Label(enrollment, text="Nombre de la integración:").grid(row=0, column=0, sticky="w", padx=(0, 10))
        self._label = ttk.Entry(enrollment, width=32)
        self._label.grid(row=0, column=1, sticky="ew")
        ttk.Label(enrollment, text="Límite por sesión (minutos):").grid(row=1, column=0, sticky="w", pady=8)
        self._minutes = ttk.Spinbox(enrollment, from_=1, to=60, width=8)
        self._minutes.set("30")
        self._minutes.grid(row=1, column=1, sticky="w", pady=8)
        self._supervised = tk.BooleanVar(enrollment, value=False)
        ttk.Checkbutton(
            enrollment, text="Permitir modo visual supervisado", variable=self._supervised
        ).grid(row=2, column=0, columnspan=2, sticky="w")
        ttk.Label(
            enrollment,
            text="Libera teclado y mouse físicos durante la sesión. Alguien frente al equipo también podría usarlo.\n"
                 "Sin esta opción, la integración solo puede solicitar trabajo en segundo plano.",
            wraplength=740,
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 10))
        ttk.Button(enrollment, text="Crear credencial local", command=self._enroll).grid(row=4, column=0, columnspan=2, sticky="w")
        enrollment.columnconfigure(1, weight=1)
        self._info = ttk.Label(frame, text="", wraplength=780)
        self._info.pack(anchor="w", pady=(8, 4))
        ttk.Label(
            frame,
            text="Confía en tu cuenta de Windows; no aísla aplicaciones con esos mismos permisos.",
            wraplength=780,
        ).pack(anchor="w", pady=(0, 8))
        ttk.Button(frame, text="Cerrar administración", command=self.close).pack(anchor="e")

    def refresh_clients(self):
        if self._closed or self.store is None:
            return
        try:
            clients = self.store.list_clients()
        except Exception:
            self._info.config(text="No se pudo leer la lista de integraciones. No se ha modificado ninguna credencial.")
            return
        selected = self._tree.selection()
        self._tree.delete(*self._tree.get_children())
        self._clients = {client["id"]: client for client in clients}
        for client in clients:
            mode = "Segundo plano + visual" if client["allow_supervised"] else "Segundo plano"
            state = "Revocada" if client["revoked"] else "Habilitada"
            self._tree.insert("", "end", iid=client["id"], values=(client["id"], client["label"], mode, client["max_minutes"], state))
        if selected and selected[0] in self._clients:
            self._tree.selection_set(selected[0])
        self._selection_changed()

    def _selection_changed(self):
        selected = self._tree.selection()
        active = bool(selected and not self._clients.get(selected[0], {}).get("revoked", True))
        self._revoke_button.config(state="normal" if active else "disabled")

    def _enroll(self):
        label = self._label.get().strip()
        try:
            minutes = int(self._minutes.get())
            if not label or not 1 <= minutes <= 60:
                raise ValueError
        except (ValueError, TypeError):
            self._info.config(text="Escribe un nombre y un límite entero entre 1 y 60 minutos.")
            return
        try:
            client_id = self.store.enroll(label, allow_supervised=self._supervised.get(), max_minutes=minutes)
        except Exception:
            self._info.config(text="No se pudo crear la credencial. Revisa el nombre y los permisos del almacén.")
            return
        self._label.delete(0, "end")
        self._supervised.set(False)
        self.refresh_clients()
        self._tree.selection_set(client_id)
        self._tree.focus(client_id)
        self._tree.see(client_id)
        self._notebook.select(self._integrations_page)
        self._tree.focus_set()
        self._info.config(text=f"Credencial creada: {client_id}. Este identificador no es una contraseña. No se ha iniciado ninguna sesión.")

    def _revoke(self):
        selected = self._tree.selection()
        if not selected:
            return
        client = self._clients.get(selected[0])
        if not client or client["revoked"]:
            return
        if not messagebox.askyesno("Revocar acceso", f"¿Revocar la credencial de {client['label']}?\nSu sesión activa también finalizará.", parent=self.root):
            return
        try:
            self.store.revoke(client["id"])
        except Exception:
            self._info.config(text="No se pudo confirmar la revocación. Actualiza la lista y vuelve a intentarlo.")
            return
        self.refresh_clients()
        self._info.config(text="Credencial revocada. Esperando que el servicio confirme el cierre de cualquier sesión asociada.")

    def _stop(self):
        from .assistant_ipc import call

        try:
            result = call(self.paths, self.store.monitor_credential(), "owner_stop")
            if not result.get("ok"):
                raise RuntimeError
        except Exception:
            self._info.config(text="No se pudo confirmar el cierre. El tiempo máximo de la sesión sigue vigente.")
            return
        self._info.config(text="Finalización solicitada. Consulta el estado para confirmar que la protección se restauró.")

    def _poll(self):
        if self._closed:
            return
        from .assistant_ipc import monitor_status

        if self._future is None:
            self._future = self._executor.submit(monitor_status, self.paths)
        elif self._future.done():
            try:
                status = self._future.result()
            except Exception:
                status = {"connected": False}
            self._future = None
            self._status.config(text=status_text(status))
            self._stop_button.config(state="normal" if status.get("session") else "disabled")
        self._poll_id = self.root.after(500, self._poll)

    def close(self):
        self._closed = True
        if self._poll_id is not None:
            try:
                self.root.after_cancel(self._poll_id)
            except tk.TclError:
                pass
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def show(root, paths=None):
    """Use the supplied Tk root; closing controls does not alter protection."""
    AssistantSettings(root, paths)
    root.mainloop()
