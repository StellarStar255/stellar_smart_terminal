"""Per-process editing state shared by the terminal and mobile clients."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import re
import secrets
import time

DESKTOP = object()
_HORIZONTAL = re.compile(rb"(?:\x1b[O\[][CD])+")
_ARROWS = re.compile(rb"(?:\x1b[O\[][ABCD])+")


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
        previous = getattr(term, "_phone_input", None)
        pending = previous and previous.backend is term._backend and previous.pending
        # Up/down can recall a shell command. Only treat those as navigation
        # on the alternate screen, and never discard a pending edit when moving the cursor.
        alternate = getattr(getattr(term, "screen", None), "_in_alt_screen", False)
        navigation = (_ARROWS if alternate else _HORIZONTAL).fullmatch(data)
        term._phone_input = InputTurn(term._backend, DESKTOP, bool(pending or not navigation))
