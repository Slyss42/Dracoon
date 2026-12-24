"""
autoaccept.py
Acceptation automatique : clique « Oui » en écrivant dans le pipe de la notification.

try_accept() s'arrête à la première condition non remplie et retourne False :
l'appelant enchaîne alors sur l'autofocus. Elle ne lève jamais d'exception.
"""

import logging
import os
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from logging.handlers import RotatingFileHandler
from pathlib import Path

from core.config import INVITE_PATTERNS

BUTTON_YES = "Oui"
SNORETOAST_VERSION = "0.9.1"
MAX_AGE_MS = 10_000          # au-delà, la bannière (et son pipe) a disparu
_PIPE_ROOT = "\\\\.\\pipe\\"


_TAG = re.compile(r"-\[[^\]]*\]$")


def normalize(pseudo: str) -> str:
    """Pseudo sans tag -[XXX], sans casse."""
    return _TAG.sub("", pseudo.strip()).casefold()


def parse_invite(body: str):
    """Retourne (type, expéditeur) ou None. Un MP (« de X : ... ») ne matche jamais."""
    text = body.strip()
    for type_key, pattern in INVITE_PATTERNS:
        m = pattern.fullmatch(text)
        if m:
            return type_key, m.group("sender")
    return None


def is_own(sender: str, connected: list) -> bool:
    return normalize(sender) in {normalize(p) for p in connected}


class WindowsIO:
    """Accès Windows (base des notifications et pipes), isolés pour les tests."""

    db_path = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Windows/Notifications/wpndatabase.db"

    def db_row(self, notif_id):
        """(Tag, Payload) de la notification, ou None. Lecture seule."""
        try:
            con = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=0.05)
            try:
                return con.execute("SELECT Tag, Payload FROM Notification WHERE Id = ?",
                                   (notif_id,)).fetchone()
            finally:
                con.close()
        except Exception:
            return None

    def list_pipes(self):
        return os.listdir(_PIPE_ROOT)

    def send(self, pipe: str, message: str, owner_ok) -> tuple:
        """Retourne ('OK' | 'OWNER' | 'WRITE', pid_serveur)."""
        import ctypes
        from ctypes import wintypes
        import win32file

        owner = None
        try:
            handle = win32file.CreateFile(_PIPE_ROOT + pipe, win32file.GENERIC_WRITE, 0, None,
                                          win32file.OPEN_EXISTING, 0, None)
        except Exception:
            return "WRITE", owner
        try:
            get_pid = ctypes.WinDLL("kernel32", use_last_error=True).GetNamedPipeServerProcessId
            get_pid.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
            pid = wintypes.ULONG()
            if not get_pid(int(handle), ctypes.byref(pid)):
                return "OWNER", owner
            owner = pid.value
            if not owner_ok(owner):
                return "OWNER", owner
            win32file.WriteFile(handle, message.encode("utf-16-le"))
            return "OK", owner
        except Exception:
            return "WRITE", owner
        finally:
            handle.Close()


def _squash(text: str) -> str:
    return " ".join(text.split())


def _from_db(row, pid: int, body: str):
    """(pipe, message) si la ligne de la base correspond bien à cette notification."""
    try:
        tag, payload = row
        if not re.fullmatch(rf"dofusretro-notif-{pid}-\d+", tag or ""):
            return None
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8")
        root = ET.fromstring(payload)
        texts = {e.get("id"): e.text or "" for e in root.iter("text")}
        if _squash(texts.get("2", "")) != _squash(body):
            return None
        for action in root.iter("action"):
            args = action.get("arguments", "")
            if (action.get("content") == BUTTON_YES
                    and args.startswith("action=buttonClicked;") and tag in args):
                return tag, args
    except Exception:
        pass
    return None


def find_pipe(io, pid: int, notif_id, body: str):
    """
    (pipe, message, source) ou None.
    1) La base Windows désigne le pipe exact de cette notification.
    2) Sinon, on n'accepte que s'il n'existe qu'UN pipe pour ce PID.
    """
    pipes = io.list_pipes()
    row = io.db_row(notif_id)
    found = _from_db(row, pid, body) if row else None
    if found:
        return (*found, "db") if found[0] in pipes else None

    mine = [p for p in pipes if re.fullmatch(rf"dofusretro-notif-{pid}-\d+", p)]
    if len(mine) != 1:
        return None
    name = mine[0]
    message = (f"action=buttonClicked;notificationId={name};pipe={_PIPE_ROOT}{name};"
               f"button={BUTTON_YES};version={SNORETOAST_VERSION};")
    return name, message, "list"


def try_accept(*, enabled, app_id, title, body, notif_id, age_ms,
               list_windows, pid_of, is_dofus_pid, trace, on_accept=None, io=None) -> bool:

    def bypass(code: str) -> bool:
        trace.set(result=f"BYPASS:{code}")
        trace.mark("decide")
        return False

    try:
        if not enabled:
            return bypass("OFF")
        if "dofus" not in (app_id or "").lower():
            trace.set(app=repr(app_id))
            return bypass("APP")
        if age_ms is not None and age_ms > MAX_AGE_MS:
            return bypass("STALE")
        invite = parse_invite(body)
        if invite is None:
            return bypass("TYPE")
        type_key, sender = invite
        recipient = title.split(" - ")[0].strip()
        trace.set(type=type_key, to=recipient, sender=sender)

        windows = list_windows()
        if not is_own(sender, [p for _, p in windows]):
            return bypass("SENDER")
        targets = [h for h, p in windows if normalize(p) == normalize(recipient)]
        if len(targets) != 1:
            return bypass("WINDOW")
        pid = pid_of(targets[0])
        trace.set(pid=pid)
        trace.mark("decide")

        io = io or WindowsIO()
        found = find_pipe(io, pid, notif_id, body)
        trace.mark("find_pipe")
        if found is None:
            trace.set(result="BYPASS:PIPE")
            return False
        pipe, message, source = found
        trace.set(pipe=pipe, source=source)

        status, owner = io.send(pipe, message, lambda p: p == pid or is_dofus_pid(p))
        trace.mark("write")
        trace.set(owner=owner, result="ACCEPTED" if status == "OK" else f"BYPASS:{status}")
        if status == "OK" and on_accept:
            senders = [h for h, p in windows if normalize(p) == normalize(sender)]
            if len(senders) == 1:
                on_accept(senders[0], targets[0])
        return status == "OK"
    except Exception as e:
        trace.set(result="BYPASS:ERROR", error=repr(e))
        return False


# Log des notifications : %LOCALAPPDATA%\\Dracoon\\notif.log (corps des messages jamais écrit)

def get_logger(directory: str) -> logging.Logger:
    logger = logging.getLogger("Dracoon.notif")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        try:
            handler = RotatingFileHandler(os.path.join(directory, "notif.log"),
                                          maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(message)s",
                                                   "%Y-%m-%d %H:%M:%S"))
            logger.addHandler(handler)
        except Exception:
            logger.addHandler(logging.NullHandler())
    return logger


class NotifTrace:
    """Chronomètre d'une notification. mark(x) = durée depuis le marqueur précédent."""

    def __init__(self, notif_id, detect_ms=None):
        self.start = self.last = time.perf_counter_ns()
        self.fields = {"id": notif_id}
        self.times = {} if detect_ms is None else {"detect": detect_ms}

    def set(self, **kwargs):
        self.fields.update(kwargs)

    def mark(self, name: str):
        now = time.perf_counter_ns()
        self.times[name] = (now - self.last) / 1e6
        self.last = now

    def line(self) -> str:
        total = (time.perf_counter_ns() - self.start) / 1e6
        parts = [f"{k}={v}" for k, v in self.fields.items()]
        parts += [f"{k}={v:.2f}ms" for k, v in self.times.items()]
        return " ".join(parts + [f"total={total:.2f}ms"])
