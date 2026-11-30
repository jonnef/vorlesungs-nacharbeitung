"""Mitteilungen aufs Handy (Web Push): Notizen fertig, tägliche Erinnerung an fällige Karten.

Die VAPID-Schlüssel entstehen beim ersten Gebrauch und liegen im Datenordner (vapid.pem). Gesendet wird
über den Push-Dienst des Geräts (Apple, Google, Mozilla); der Inhalt ist Ende-zu-Ende verschlüsselt.
"""

import base64
import json
import logging
from datetime import date, datetime
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid02
from pywebpush import WebPushException, webpush

from .db import Database, now

log = logging.getLogger("vorlesung.push")

SCHEMA = """
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY,
    endpoint TEXT NOT NULL UNIQUE,
    keys_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_ok TEXT,
    failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS push_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""
MAX_FAILURES = 5  # danach gilt ein Abo als tot (z. B. App gelöscht)


class Push:
    def __init__(self, db: Database, data_dir: Path, contact: str):
        self.db, self.key_path, self.contact = db, data_dir / "vapid.pem", contact
        with db.connect() as conn:
            conn.executescript(SCHEMA)
        self._vapid: Vapid02 | None = None

    # ---------- Schlüssel ----------

    def vapid(self) -> Vapid02:
        if self._vapid is None:
            if self.key_path.exists():
                self._vapid = Vapid02.from_file(str(self.key_path))
            else:
                v = Vapid02()
                v.generate_keys()
                self.key_path.parent.mkdir(parents=True, exist_ok=True)
                v.save_key(str(self.key_path))
                self.key_path.chmod(0o600)
                log.info("Neue VAPID-Schlüssel für Mitteilungen angelegt (%s)", self.key_path)
                self._vapid = v
        return self._vapid

    def public_key(self) -> str:
        """Öffentlicher Schlüssel im Format, das der Browser bei pushManager.subscribe erwartet."""
        raw = self.vapid().public_key.public_bytes(serialization.Encoding.X962,
                                                   serialization.PublicFormat.UncompressedPoint)
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    # ---------- Abos ----------

    def subscribe(self, sub: dict) -> None:
        endpoint, keys = sub.get("endpoint", ""), sub.get("keys") or {}
        if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
            raise ValueError("Ungültiges Abo.")
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO push_subscriptions (endpoint, keys_json, created_at) VALUES (?, ?, ?)"
                " ON CONFLICT(endpoint) DO UPDATE SET keys_json = excluded.keys_json, failures = 0",
                (endpoint, json.dumps({"p256dh": keys["p256dh"], "auth": keys["auth"]}), now()))

    def unsubscribe(self, endpoint: str) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def count(self) -> int:
        with self.db.connect() as conn:
            return conn.execute("SELECT COUNT(*) AS c FROM push_subscriptions").fetchone()["c"]

    # ---------- Senden ----------

    def send(self, title: str, body: str, url: str = "/", tag: str | None = None) -> int:
        """An alle Geräte schicken; gibt die Zahl der erfolgreich zugestellten zurück."""
        with self.db.connect() as conn:
            subs = [dict(r) for r in conn.execute("SELECT * FROM push_subscriptions")]
        if not subs:
            return 0
        payload = json.dumps({"titel": title, "text": body, "url": url, "tag": tag}, ensure_ascii=False)
        ok = 0
        for s in subs:
            info = {"endpoint": s["endpoint"], "keys": json.loads(s["keys_json"])}
            try:
                webpush(info, payload, vapid_private_key=self.vapid(), vapid_claims={"sub": self.contact},
                        ttl=24 * 3600, timeout=10)
            except WebPushException as e:
                status = getattr(e.response, "status_code", None)
                with self.db.connect() as conn:
                    if status in (404, 410):  # Gerät hat das Abo beendet
                        conn.execute("DELETE FROM push_subscriptions WHERE id = ?", (s["id"],))
                    else:
                        conn.execute("UPDATE push_subscriptions SET failures = failures + 1 WHERE id = ?", (s["id"],))
                        conn.execute("DELETE FROM push_subscriptions WHERE id = ? AND failures >= ?",
                                     (s["id"], MAX_FAILURES))
                log.warning("Mitteilung nicht zugestellt (%s): %s", status, e)
                continue
            except Exception as e:  # Netz weg o. Ä. – nächstes Mal wieder
                log.warning("Mitteilung nicht zugestellt: %s", e)
                continue
            ok += 1
            with self.db.connect() as conn:
                conn.execute("UPDATE push_subscriptions SET last_ok = ?, failures = 0 WHERE id = ?", (now(), s["id"]))
        return ok

    # ---------- Zustand (z. B. „Erinnerung heute schon geschickt“) ----------

    def state(self, key: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT value FROM push_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_state(self, key: str, value: str) -> None:
        with self.db.connect() as conn:
            conn.execute("INSERT INTO push_state (key, value) VALUES (?, ?)"
                         " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def reminder_due(reminder_time: str, now_dt: datetime, last_sent: str | None) -> bool:
    """Ist die tägliche Erinnerung jetzt fällig? `reminder_time` „HH:MM“, leer = aus."""
    if not reminder_time:
        return False
    try:
        hh, mm = (int(x) for x in reminder_time.split(":"))
    except ValueError:
        return False
    if last_sent == now_dt.date().isoformat():
        return False
    return (now_dt.hour, now_dt.minute) >= (hh, mm)


def reminder_text(counts: dict, plans: list[dict], today: date) -> tuple[str, str] | None:
    """Titel und Text der Erinnerung – oder None, wenn heute nichts mehr ansteht."""
    todo = counts["due"] + counts["new"]
    if not todo:
        return None
    parts = []
    if counts["due"]:
        parts.append(f"{counts['due']} fällig")
    if counts["new"]:
        parts.append(f"{counts['new']} neu")
    body = " · ".join(parts)
    if plans:
        p = plans[0]
        body += f" · {p['name']}: Klausur {p['countdown']}"
    title = f"{todo} Karte{'' if todo == 1 else 'n'} für heute"
    return title, body
