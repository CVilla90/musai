"""The private line between the helper that Claude starts and the open MUS+AI.

One connection on this computer for each question. Before a word is read, each side proves that it has the key (kept in
Windows Credential Manager) without ever sending it, so a web page or a program without the key gets nothing, and a program
that takes MUS+AI's place on the port learns nothing. It isn't HTTP: what a browser can send is never understood here.
"""

import hashlib
import hmac
import json
import secrets
import socket
import struct
import time

HOST = "127.0.0.1"
#: Where the key waits in Credential Manager: `{"email", "key", "port"}`.
SERVICE, ENTRY = "MUS+AI", "own-ai"
NONCE = PROOF = 32
MOST_ASKED, MOST_ANSWERED = 32 * 1024, 2 * 1024 * 1024
#: Seconds to prove the key and ask. The answer may need Moodle, so it gets longer.
TO_ASK, TO_ANSWER = 5.0, 180.0


class Closed(RuntimeError):
    """Nobody answers: MUS+AI isn't open, or its own AI connection is off."""


class Stranger(RuntimeError):
    """The other side doesn't have the key."""


def new_key() -> str:
    return secrets.token_hex(32)


def _proof(key: str, side: bytes, asked: bytes, answered: bytes) -> bytes:
    return hmac.digest(bytes.fromhex(key), b"musai own ai 1:" + side + asked + answered, hashlib.sha256)


def _take(sock: socket.socket, count: int, until: float) -> bytes:
    """Exactly `count` bytes before `until`. A side that sends one byte at a time can't hold the line longer."""
    got = bytearray()
    while len(got) < count:
        left = until - time.monotonic()
        if left <= 0:
            raise Closed("too slow")
        sock.settimeout(left)
        piece = sock.recv(min(count - len(got), 65536))
        if not piece:
            raise Closed("the line was closed")
        got += piece
    return bytes(got)


def _read(sock: socket.socket, most: int, until: float):
    (size,) = struct.unpack(">I", _take(sock, 4, until))
    if size > most:
        raise ValueError("too long")
    return json.loads(_take(sock, size, until))


def send(sock: socket.socket, value, most: int) -> None:
    body = json.dumps(value, ensure_ascii=False, default=str).encode()
    if len(body) > most:
        raise ValueError("too long")
    sock.settimeout(TO_ASK)
    sock.sendall(struct.pack(">I", len(body)) + body)


def welcome(sock: socket.socket, key: str):
    """The app's side: who calls has the key, and what it asks. `Stranger` otherwise."""
    until = time.monotonic() + TO_ASK
    ours = secrets.token_bytes(NONCE)
    sock.settimeout(TO_ASK)
    sock.sendall(ours)
    said = _take(sock, NONCE + PROOF, until)
    theirs, proof = said[:NONCE], said[NONCE:]
    if not hmac.compare_digest(proof, _proof(key, b"helper", ours, theirs)):
        raise Stranger
    sock.sendall(_proof(key, b"app", theirs, ours))
    return _read(sock, MOST_ASKED, until)


def ask(port: int, key: str, request: dict, *, wait: float = TO_ANSWER):
    """The helper's side: one question, one answer."""
    try:
        with socket.create_connection((HOST, port), timeout=TO_ASK) as sock:
            until = time.monotonic() + TO_ASK
            theirs, ours = _take(sock, NONCE, until), secrets.token_bytes(NONCE)
            sock.sendall(ours + _proof(key, b"helper", theirs, ours))
            if not hmac.compare_digest(_take(sock, PROOF, until), _proof(key, b"app", ours, theirs)):
                raise Stranger
            send(sock, request, MOST_ASKED)
            return _read(sock, MOST_ANSWERED, time.monotonic() + wait)
    except OSError as error:
        raise Closed(type(error).__name__) from None
