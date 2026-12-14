"""Create and verify an owner-panel password using a private deployment setting."""

import hashlib
import hmac
import secrets
from getpass import getpass

_N = 2**17
_MAX_MEMORY = 160 * 1024 * 1024
_LIMIT = 1024


def _derive(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=_N, r=8, p=1,
                          maxmem=_MAX_MEMORY, dklen=32)


def hash_password(password: str) -> str:
    if len(password) < 15 or len(password.encode()) > _LIMIT:
        raise ValueError("Use at least 15 characters and at most 1,024 bytes.")
    salt = secrets.token_bytes(16)
    return "scrypt-v1:" + salt.hex() + ":" + _derive(password, salt).hex()


def verify(password: str, value: str) -> bool:
    if not password or len(password.encode()) > _LIMIT:
        return False
    try:
        version, salt_hex, digest_hex = value.split(":")
        salt, digest = bytes.fromhex(salt_hex), bytes.fromhex(digest_hex)
    except ValueError:
        return False
    return (version == "scrypt-v1" and len(salt) == 16 and len(digest) == 32
            and hmac.compare_digest(_derive(password, salt), digest))


def main() -> None:
    password = getpass("New admin panel password: ")
    if password != getpass("Confirm admin panel password: "):
        raise SystemExit("The passwords differ.")
    try:
        print("ADMIN_PANEL_PASSWORD_HASH=" + hash_password(password))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
