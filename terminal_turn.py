"""Per-process editing state shared by the terminal and mobile clients."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import secrets
import time

DESKTOP = object()


@dataclass
class InputTurn:
    backend: object
    owner: object | None
    pending: bool
    ticket: str | None = None
    revision: str = field(default_factory=lambda: secrets.token_hex(12))
    protected_until: float = field(default_factory=lambda: time.monotonic() + 3)


@contextmanager
def phone_write(term):
    previous = getattr(term, "_writing_from_phone", False)
    term._writing_from_phone = True
    try:
        yield
    finally:
        term._writing_from_phone = previous


def local_input(term, data):
    """Track editing conservatively, without retaining command contents."""
    if getattr(term, "_writing_from_phone", False):
        return
    if not data or data.startswith((b"\x1b[<", b"\x1b[M")) or data in (b"\x1b[I", b"\x1b[O", b"\x0c"):
        return
    if data.endswith((b"\r", b"\x03")):
        term._phone_input = None
    else:
        term._phone_input = InputTurn(term._backend, DESKTOP, True)
