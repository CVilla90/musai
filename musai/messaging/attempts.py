"""Atomic local dispatch guard, including sends with an unknown outcome.

No credentials or message text are stored here. SQLite serializes claims, so two local
callers cannot both dispatch the same message. Unknown/unfinished attempts never expire
automatically; a verified successful send can be repeated explicitly or after 12 hours.
"""
import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

PATH = Path(__file__).resolve().parents[2] / '.musai-cache' / 'message_attempts.sqlite3'
REPEAT_SECONDS = 12 * 60 * 60


class AttemptRefused(RuntimeError):
    pass


@contextmanager
def _connect():
    PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(PATH, timeout=10)
    try:
        with conn:
            conn.execute('CREATE TABLE IF NOT EXISTS attempts '
                         '(key TEXT PRIMARY KEY, token TEXT NOT NULL, created REAL NOT NULL, '
                         'state TEXT NOT NULL, detail TEXT NOT NULL)')
            conn.execute('CREATE TABLE IF NOT EXISTS recipient_attempts '
                         '(key TEXT NOT NULL, recipient TEXT NOT NULL, token TEXT NOT NULL, '
                         'created REAL NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL, '
                         'PRIMARY KEY (key, recipient))')
            conn.execute('BEGIN IMMEDIATE')
            yield conn
    finally:
        conn.close()


def claim(*, username, host, idc, body_hash, only_me, again=False, recipients=()):
    key = hashlib.sha256(json.dumps([username, host, str(idc), body_hash, bool(only_me)]).encode()).hexdigest()
    token = uuid.uuid4().hex
    now = time.time()
    recipients = set(recipients)
    with _connect() as conn:
        previous = conn.execute('SELECT created, state FROM attempts WHERE key=?', (key,)).fetchone()
        claims = conn.execute('SELECT recipient, created, state FROM recipient_attempts WHERE key=?', (key,))
        overlapping = [(created, state) for uid, created, state in claims
                       if not recipients or uid in recipients]
        if previous:
            overlapping.append(previous)
        for created, state in overlapping:
            if state != 'sent':
                raise AttemptRefused('Hay un envío previo con resultado desconocido o parcial. '
                                     'NO REINTENTAR: verificar primero los mensajes enviados.')
            if not again and now - created < REPEAT_SECONDS:
                raise AttemptRefused('Ese mismo mensaje ya se envió recientemente a algún destinatario.')
        if recipients:
            conn.executemany('INSERT OR REPLACE INTO recipient_attempts VALUES (?, ?, ?, ?, ?, ?)',
                             [(key, uid, token, now, 'attempted', '{}') for uid in recipients])
        else:
            conn.execute('INSERT OR REPLACE INTO attempts VALUES (?, ?, ?, ?, ?)',
                         (key, token, now, 'attempted', '{}'))
    return key, token


def finish(claimed, result):
    key, token = claimed
    state = 'sent' if result.get('ok') is True else 'unknown'
    detail = {name: result.get(name) for name in
              ('ok', 'transport', 'sent_at', 'delivery_unknown', 'delivery_results')}
    with _connect() as conn:
        conn.execute('UPDATE attempts SET state=?, detail=? WHERE key=? AND token=?',
                     (state, json.dumps(detail), key, token))
        conn.execute('UPDATE recipient_attempts SET state=?, detail=? WHERE key=? AND token=?',
                     (state, json.dumps(detail), key, token))
