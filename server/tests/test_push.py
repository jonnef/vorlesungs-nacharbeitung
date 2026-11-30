"""Mitteilungen aufs Handy: Schlüssel, Abos, Senden, Erinnerung, „Notizen fertig“."""

from datetime import date, datetime

import pytest

from app import main, push

from .test_api import _post_lecture, client  # noqa: F401  (Fixture)

SUB = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "BPk", "auth": "xyz"}}


@pytest.fixture
def sent(monkeypatch):
    """Ersetzt den Versand an den Push-Dienst; merkt sich, was geschickt worden wäre."""
    calls = []

    def fake_webpush(info, payload, **kw):
        calls.append({"endpoint": info["endpoint"], "payload": payload, **kw})
    monkeypatch.setattr(push, "webpush", fake_webpush)
    with main.service.db.connect() as conn:
        conn.execute("DELETE FROM push_subscriptions")
        conn.execute("DELETE FROM push_state")
    return calls


def test_key_subscribe_test_unsubscribe(client, sent):
    key = client.get("/push/schluessel").json()
    assert len(key["schluessel"]) == 87 and key["geraete"] == 0  # 65 Bytes, base64url ohne „=“
    assert client.get("/push/schluessel").json()["schluessel"] == key["schluessel"]  # bleibt gleich
    assert client.post("/push/abo", json={"endpoint": "http://unsicher", "keys": {}}).status_code == 400
    assert client.post("/push/abo", json=SUB).json()["geraete"] == 1
    assert client.post("/push/abo", json=SUB).json()["geraete"] == 1  # doppelt angemeldet = ein Gerät
    assert client.post("/push/test").json() == {"zugestellt": 1, "geraete": 1}
    assert '"titel": "Mitteilungen sind an"' in sent[0]["payload"] and sent[0]["vapid_claims"]["sub"].startswith("mailto:")
    assert client.post("/push/abmelden", json={"endpoint": SUB["endpoint"]}).json()["geraete"] == 0


def test_dead_subscription_is_removed(client, sent, monkeypatch):
    client.post("/push/abo", json=SUB)

    class Gone:
        status_code = 410

    def gone(*a, **kw):
        raise push.WebPushException("weg", response=Gone())
    monkeypatch.setattr(push, "webpush", gone)
    assert main.pusher.send("x", "y") == 0 and main.pusher.count() == 0


def test_notes_done_notifies(client, fake_client, sent):
    client.post("/push/abo", json=SUB)
    lecture_id = _post_lecture(client).json()["lecture_id"]
    fake_client.finished = True
    main.service.poll_jobs()
    for t in list(__import__("threading").enumerate()):
        if t.name != "MainThread" and t.daemon and t.is_alive():
            t.join(timeout=2)
    assert len(sent) == 1 and '"titel": "Notizen fertig: VL 01"' in sent[0]["payload"]
    assert f'"url": "/lectures/{lecture_id}"' in sent[0]["payload"]


def test_reminder_rules():
    at = datetime(2026, 11, 30, 18, 5)
    assert push.reminder_due("18:00", at, None) and not push.reminder_due("18:30", at, None)
    assert not push.reminder_due("18:00", at, "2026-11-30") and push.reminder_due("18:00", at, "2026-11-29")
    assert not push.reminder_due("", at, None) and not push.reminder_due("abends", at, None)
    assert push.reminder_text({"due": 0, "new": 0}, [], date.today()) is None
    title, body = push.reminder_text({"due": 3, "new": 1}, [{"name": "LA", "countdown": "in 9 Tagen"}], date.today())
    assert title == "4 Karten für heute" and body == "3 fällig · 1 neu · LA: Klausur in 9 Tagen"


def test_daily_reminder_once(client, fake_client, sent, monkeypatch):
    client.post("/push/abo", json=SUB)
    _post_lecture(client)
    fake_client.finished = True
    main.service.poll_jobs()
    main.service.ensure_card_jobs()
    main.service.poll_jobs()
    sent.clear()
    monkeypatch.setattr(main.settings, "push_reminder_time", "00:00")
    main.send_reminder()
    main.send_reminder()
    assert len(sent) == 1 and "Karten für heute" in sent[0]["payload"]
