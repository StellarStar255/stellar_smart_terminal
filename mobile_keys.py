"""Protect each remembered desktop TLS key with a separate OS-held secret."""
import re
import secrets
import sys

from cryptography.fernet import Fernet


class StorageError(OSError):
    """No usable system credential, or the saved identity cannot be decrypted."""


def _backend():
    # Never fall back to a plugin or a plaintext file backend.
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
    elif sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring as Keyring
    elif sys.platform.startswith("linux"):
        from keyring.backends.SecretService import Keyring
    else:
        raise StorageError()
    store = Keyring()
    if sys.platform == "win32":
        store.persist = "local machine"
    return store


def _credential(ref):
    if not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{32}", ref):
        raise StorageError()
    # Separate targets also on Windows, where the service identifies the item.
    return "Stellar Smart Terminal Phone " + ref, "desktop"


def unlock(record):
    try:
        secret = _backend().get_password(*_credential(record["keyRef"]))
        return Fernet(secret.encode("ascii")).decrypt(record["sealedKey"].encode("ascii")).decode("ascii")
    except Exception:
        raise StorageError() from None


def forget(record):
    if "keyRef" not in record:
        return
    try:
        args = _credential(record["keyRef"])
        store = _backend()
        if store.get_password(*args) is not None:
            store.delete_password(*args)
    except Exception:
        raise StorageError() from None


def save(path, record, write):
    """Verify the vault round trip before atomically replacing a legacy file."""
    protected = dict(record)
    pem = protected.pop("key")
    ref = secrets.token_hex(16)
    secret = Fernet.generate_key()
    protected.update(keyRef=ref, sealedKey=Fernet(secret).encrypt(pem.encode("ascii")).decode("ascii"))
    try:
        _backend().set_password(*_credential(ref), secret.decode("ascii"))
    except Exception:
        raise StorageError() from None
    try:
        if unlock(protected) != pem:
            raise StorageError()
        write(path, protected)
    except Exception:
        try:
            forget(protected)
        except StorageError:
            pass
        raise
