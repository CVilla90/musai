"""SUSAI's webhook refuses unsigned events, including when the app secret is missing (task 07)."""

import hashlib
import hmac

from fastapi.testclient import TestClient

from musai.config import settings
from musai.susai import webhook


def _client():
    from musai.web.app import app

    return TestClient(app)


def test_without_the_app_secret_every_event_is_refused(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "")
    called = []
    monkeypatch.setattr(webhook, "_process", lambda payload: called.append(payload))
    r = _client().post("/webhook", content=b'{"entry": []}')
    assert r.status_code == 403 and called == []


def test_a_signed_event_is_accepted_and_a_forged_one_is_not(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "synthetic-secret")
    monkeypatch.setattr(webhook, "_process", lambda payload: None)
    body = b'{"entry": []}'
    good = "sha256=" + hmac.new(b"synthetic-secret", body, hashlib.sha256).hexdigest()
    assert _client().post("/webhook", content=body, headers={"X-Hub-Signature-256": good}).status_code == 200
    assert _client().post("/webhook", content=body, headers={"X-Hub-Signature-256": "sha256=00"}).status_code == 403


def test_the_subscription_check_needs_a_configured_token(monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_verify_token", "")
    r = _client().get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "42"})
    assert r.text != "42"
