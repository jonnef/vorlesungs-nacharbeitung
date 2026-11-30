"""Web-App: installierbar, Service Worker, Lernpaket für unterwegs und Abgleich offline gelernter Karten."""

import sqlite3
from datetime import date, timedelta

from app import main
from app.db import Database

from .test_api import client  # noqa: F401  (Fixture)
from .test_cards import _setup


def test_manifest_and_service_worker(client):
    m = client.get("/manifest.webmanifest")
    assert m.headers["content-type"].startswith("application/manifest+json")
    data = m.json()
    assert data["display"] == "standalone" and data["start_url"] == "./" and data["scope"] == "./"
    assert {i["sizes"] for i in data["icons"]} == {"192x192", "512x512"}
    for icon in data["icons"]:
        assert client.get("/" + icon["src"]).status_code == 200

    sw = client.get("/sw.js", headers={"X-Forwarded-Prefix": "/vorlesungen"})
    assert sw.headers["content-type"].startswith("application/javascript")
    assert sw.headers["service-worker-allowed"] == "/vorlesungen/" and sw.headers["cache-control"] == "no-cache"
    assert 'const BASE = "/vorlesungen";' in sw.text and "__VERSION__" not in sw.text

    page = client.get("/", headers={"X-Forwarded-Prefix": "/vorlesungen"}).text
    assert 'rel="manifest" href="/vorlesungen/manifest.webmanifest"' in page
    assert 'rel="apple-touch-icon" href="/vorlesungen/static/icons/icon-180.png"' in page
    assert f'/vorlesungen/static/app.js?v={main._asset_version()}' in page and 'id="offline-banner" hidden' in page
    assert client.get("/static/icons/icon-180.png").status_code == 200


def test_offline_package_and_page(client, fake_client, sample_pdf):
    _setup(client, fake_client, sample_pdf)
    today = date.today()
    data = client.get("/lernen/offline.json").json()
    assert data["heute"] == today.isoformat() and len(data["karten"]) == 3
    card = data["karten"][0]
    assert card["neu"] and card["vorderseite"].startswith("<p>") and [n["note"] for n in card["noten"]] == [1, 2, 3, 4]
    assert card["noten"][2]["abstand"] == "1 T."

    # Neues Tageslimit gilt, Wiederholungen für morgen sind mit dabei
    first = main.service.next_card(today)
    main.service.review_card(first["id"], 3, today)  # fällig morgen
    main.settings.new_cards_per_day = 1
    try:
        ids = [c["id"] for c in client.get("/lernen/offline.json").json()["karten"]]
        assert ids == [first["id"]]  # Limit (1) heute schon erreicht, die Wiederholung von morgen ist dabei
    finally:
        main.settings.new_cards_per_day = 20

    page = client.get("/lernen/offline").text
    assert "Ohne Verbindung" in page and "/static/vendor/katex/katex.min.js" in page


def test_sync_applies_reviews_once(client, fake_client, sample_pdf):
    _setup(client, fake_client, sample_pdf)
    svc, today = main.service, date.today()
    a, b, c = [x["id"] for x in svc.list_cards()]
    yesterday = (today - timedelta(days=1)).isoformat()
    batch = [{"id": "r1", "karte": a, "note": 1, "tag": yesterday},
             {"id": "r2", "karte": a, "note": 3, "tag": yesterday},
             {"id": "r3", "karte": b, "note": 4, "tag": today.isoformat()},
             {"id": "kaputt", "karte": "x", "note": 3, "tag": "gestern"},
             {"id": "r4", "karte": 99999, "note": 3, "tag": yesterday}]
    r = client.post("/lernen/sync", json={"bewertungen": batch})
    assert r.json() == {"uebernommen": 3, "uebersprungen": 2}
    # Gelernt wurde gestern: „Gut“ nach „Nochmal“ → morgen von gestern aus = heute fällig
    assert svc.card(a)["due"] == today.isoformat() and svc.card(a)["reps"] == 1
    assert svc.card(b)["due"] == (today + timedelta(days=4)).isoformat()
    # Ein zweiter Abgleich (z. B. nach Verbindungsabbruch) zählt nichts doppelt
    assert client.post("/lernen/sync", json={"bewertungen": batch}).json() == {"uebernommen": 0, "uebersprungen": 5}
    with svc.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM card_reviews").fetchone()[0] == 3
    # Gelöschte Karten werden übersprungen
    client.post(f"/lernen/{c}/loeschen", data={})
    assert client.post("/lernen/sync", json={"bewertungen": [{"id": "r5", "karte": c, "note": 3, "tag": yesterday}]}
                       ).json() == {"uebernommen": 0, "uebersprungen": 1}


def test_migration_adds_client_id(tmp_path):
    path = tmp_path / "alt.db"
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE card_reviews (id INTEGER PRIMARY KEY, card_id INTEGER NOT NULL,"
                       " grade INTEGER NOT NULL, first INTEGER NOT NULL, reviewed_on TEXT NOT NULL,"
                       " created_at TEXT NOT NULL);")
    conn.commit()
    conn.close()
    db = Database(path)
    with db.connect() as c:
        assert "client_id" in {r["name"] for r in c.execute("PRAGMA table_info(card_reviews)")}
