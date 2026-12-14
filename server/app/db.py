"""SQLite-Datenbank (eine Datei, keine zusätzliche Software auf dem Pi nötig)."""

import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
-- exam_date: Klausurtermin (JJJJ-MM-TT) oder NULL – steuert Lernplan und Wiederholungsabstände.
CREATE TABLE IF NOT EXISTS modules (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    exam_date TEXT
);

CREATE TABLE IF NOT EXISTS scripts (
    id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    kuerzel TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    page_count INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (module_id, sha256),
    UNIQUE (module_id, kuerzel)
);

CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY,
    script_id INTEGER NOT NULL REFERENCES scripts(id) ON DELETE CASCADE,
    page_index INTEGER NOT NULL,
    label TEXT NOT NULL,
    text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lectures (
    id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    source_filename TEXT NOT NULL,
    duration_sec REAL NOT NULL,
    segments_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    read_job_id INTEGER,  -- zuletzt geöffnete Notizen-Fassung (für „Neue Notizen“ auf der Startseite)
    UNIQUE (module_id, source_filename)
);

-- kind: notes (Lernnotizen aus dem Transkript), glossary (Glossar aus den Notizen) oder
--       exam (Klausurvorbereitung des ganzen Moduls; hängt an dessen letzter Vorlesung,
--       source_ids = [[lecture_id, notes_job_id, hints_job_id], …, ["K", probeklausur_id, job_id], …]
--       der verwendeten Quellen) oder hints (Prüfungshinweise einer Vorlesung, source_job_id = Notizen-Job)
--       oder pexam_read / pexam_new (Probeklausur einlesen bzw. neu erstellen; ohne Vorlesung,
--       source_ids = {"probeklausur": id, …})
-- module_id: Modul des Jobs (bei Jobs ohne Vorlesung die einzige Zuordnung)
-- status: estimated (wartet auf Freigabe), blocked (Budget), submitted, done, failed
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    lecture_id INTEGER REFERENCES lectures(id) ON DELETE CASCADE,
    module_id INTEGER REFERENCES modules(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'notes',
    source_job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    source_ids TEXT,
    status TEXT NOT NULL,
    model TEXT NOT NULL,
    request_json TEXT NOT NULL,
    pages_json TEXT NOT NULL,
    input_tokens_est INTEGER NOT NULL,
    cost_est_usd REAL NOT NULL,
    batch_id TEXT,
    notes_md TEXT,
    warnings_json TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS glossary_entries (
    id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    lecture_id INTEGER NOT NULL REFERENCES lectures(id) ON DELETE CASCADE,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    term TEXT NOT NULL,
    norm TEXT NOT NULL,
    kind TEXT NOT NULL,
    definition TEXT NOT NULL,
    formula TEXT NOT NULL,
    timestamps_json TEXT NOT NULL,
    pages_json TEXT NOT NULL
);

-- Ausdrückliche Aussagen des Dozenten zur Klausur (kind: siehe hints.KINDS)
CREATE TABLE IF NOT EXISTS exam_hints (
    id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    lecture_id INTEGER NOT NULL REFERENCES lectures(id) ON DELETE CASCADE,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    topic TEXT NOT NULL,
    quote TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    seconds INTEGER NOT NULL,
    pages_json TEXT NOT NULL,
    note TEXT NOT NULL,
    verified INTEGER NOT NULL
);

-- Bemalte Folien aus einer Vorlesung (nur zum Anzeigen neben der Skriptseite).
-- lecture_id NULL = noch keiner Vorlesung zugeordnet.
CREATE TABLE IF NOT EXISTS lecture_slides (
    id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    lecture_id INTEGER REFERENCES lectures(id) ON DELETE SET NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    page_count INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (module_id, sha256)
);

CREATE TABLE IF NOT EXISTS lecture_slide_pages (
    slide_id INTEGER NOT NULL REFERENCES lecture_slides(id) ON DELETE CASCADE,
    page_index INTEGER NOT NULL,
    text TEXT NOT NULL
);

-- Lernen: Karteikarten (kind 'karte') und Übungsaufgaben ('aufgabe') aller Module in einem Pool.
-- variants_json: [{front, back, result}, …] – Aufgaben in mehreren Varianten mit anderen Zahlen.
-- Lernstand (SM-2): due (Datum), interval_days, ease, reps, lapses; views zählt Wiederholungen
-- (wählt die Variante); suspended = archiviert (kommt nicht dran, wiederherstellbar);
-- deleted_at = gelöscht: Zeile bleibt als Merker, damit die Karte bei einer neuen Fassung
-- der Notizen nicht wieder entsteht, erscheint aber nirgends mehr.
-- checked_at = von der automatischen Aussortier-Prüfung erfasst; archive_reason = deren Grund;
-- kept = vom Nutzer wiederhergestellt bzw. von Hand behandelt, wird nie automatisch aussortiert.
CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    lecture_id INTEGER NOT NULL REFERENCES lectures(id) ON DELETE CASCADE,
    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    topic TEXT NOT NULL,
    calculator INTEGER NOT NULL,
    variants_json TEXT NOT NULL,
    norm TEXT NOT NULL,
    timestamps_json TEXT NOT NULL,
    pages_json TEXT NOT NULL,
    due TEXT,
    interval_days INTEGER NOT NULL DEFAULT 0,
    ease REAL NOT NULL DEFAULT 2.5,
    reps INTEGER NOT NULL DEFAULT 0,
    lapses INTEGER NOT NULL DEFAULT 0,
    views INTEGER NOT NULL DEFAULT 0,
    last_reviewed TEXT,
    suspended INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT,
    checked_at TEXT,
    archive_reason TEXT,
    kept INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- client_id: Kennung einer offline gelernten Bewertung (vom Gerät), damit ein erneuter Abgleich
-- sie nicht doppelt zählt.
CREATE TABLE IF NOT EXISTS card_reviews (
    id INTEGER PRIMARY KEY,
    card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    grade INTEGER NOT NULL,
    first INTEGER NOT NULL,
    reviewed_on TEXT NOT NULL,
    created_at TEXT NOT NULL,
    client_id TEXT
);

-- Probeklausuren: origin 'original' = hochgeladene alte Klausur (PDF, wird von Claude eingelesen),
-- 'erstellt' = auf Abruf neu erstellt. Der Inhalt steht im neuesten Job dazu (pexam_read bzw. pexam_new,
-- source_ids.probeklausur = id); data_json = eingelesene Struktur (Aufgaben, Punkte, Zeit …) einer Vorlage.
-- wish: Wünsche zur neuen Probeklausur (z. B. „nur Kapitel 3–5“).
-- renamed: Titel von Hand vergeben (sonst nummeriert die App gleichnamige alte Klausuren durch).
CREATE TABLE IF NOT EXISTS practice_exams (
    id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    origin TEXT NOT NULL,
    title TEXT NOT NULL,
    filename TEXT,
    sha256 TEXT,
    page_count INTEGER,
    wish TEXT,
    data_json TEXT,
    renamed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- Bearbeitungen einer Probeklausur. status: offen (wird bearbeitet), korrektur (Claude korrigiert),
-- fehler (Korrektur abgebrochen, erneut abgebbar), abgegeben. timer_start/timer_min: Countdown, falls
-- mit „Klausur starten“ begonnen.
CREATE TABLE IF NOT EXISTS practice_attempts (
    id INTEGER PRIMARY KEY,
    practice_exam_id INTEGER NOT NULL REFERENCES practice_exams(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    timer_start TEXT,
    timer_min INTEGER,
    error TEXT,
    submitted_at TEXT,
    created_at TEXT NOT NULL
);

-- Antwort auf eine Aufgabe (task_index = Reihenfolge der Aufgaben in der Probeklausur): getippter Text,
-- Fotos (Dateinamen) und Korrektur; result_for = Fingerabdruck der Antwort, zu der die Korrektur gehört.
CREATE TABLE IF NOT EXISTS practice_answers (
    attempt_id INTEGER NOT NULL REFERENCES practice_attempts(id) ON DELETE CASCADE,
    task_index INTEGER NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    photos_json TEXT NOT NULL DEFAULT '[]',
    result_json TEXT,
    result_for TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (attempt_id, task_index)
);

CREATE TABLE IF NOT EXISTS usage_log (
    id INTEGER PRIMARY KEY,
    job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_creation_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    created_at TEXT NOT NULL,
    note TEXT  -- Sofort-Aufrufe ohne Job (z. B. „Antwort geprüft“)
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn) -> None:
        """Ergänzt Spalten in Datenbanken, die mit einer älteren Version angelegt wurden."""
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
        if "kind" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'notes'")
        if "source_job_id" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN source_job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL")
        if "source_ids" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN source_ids TEXT")
        job_info = {r["name"]: r for r in conn.execute("PRAGMA table_info(jobs)")}
        if "module_id" not in job_info or job_info["lecture_id"]["notnull"]:
            Database._rebuild_jobs(conn)
        if "renamed" not in {r["name"] for r in conn.execute("PRAGMA table_info(practice_exams)")}:
            conn.execute("ALTER TABLE practice_exams ADD COLUMN renamed INTEGER NOT NULL DEFAULT 0")
        if "note" not in {r["name"] for r in conn.execute("PRAGMA table_info(usage_log)")}:
            conn.execute("ALTER TABLE usage_log ADD COLUMN note TEXT")
        if "exam_date" not in {r["name"] for r in conn.execute("PRAGMA table_info(modules)")}:
            conn.execute("ALTER TABLE modules ADD COLUMN exam_date TEXT")
        if "read_job_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(lectures)")}:
            conn.execute("ALTER TABLE lectures ADD COLUMN read_job_id INTEGER")
            # Bestehende Notizen gelten als gelesen, sonst stünden nach dem Update alle unter „Neu“.
            if "notes_md" in {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}:
                conn.execute(
                    "UPDATE lectures SET read_job_id = (SELECT MAX(id) FROM jobs WHERE lecture_id = lectures.id"
                    " AND kind = 'notes' AND status = 'done' AND notes_md IS NOT NULL)")
        if "client_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(card_reviews)")}:
            conn.execute("ALTER TABLE card_reviews ADD COLUMN client_id TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS card_reviews_client_id ON card_reviews (client_id)"
                     " WHERE client_id IS NOT NULL")
        card_cols = {r["name"] for r in conn.execute("PRAGMA table_info(cards)")}
        for col, typ in (("deleted_at", "TEXT"), ("checked_at", "TEXT"), ("archive_reason", "TEXT"),
                         ("kept", "INTEGER NOT NULL DEFAULT 0")):
            if col not in card_cols:
                conn.execute(f"ALTER TABLE cards ADD COLUMN {col} {typ}")

    @staticmethod
    def _rebuild_jobs(conn) -> None:
        """Jobs ohne Vorlesung erlauben (lecture_id darf NULL sein) und module_id ergänzen.

        SQLite kann NOT NULL nicht per ALTER entfernen: Tabelle nach dem Muster aus der SQLite-Doku
        neu anlegen, Daten kopieren, umbenennen – mit ausgeschalteten Fremdschlüsseln, damit
        Glossar, Karten und Kosten, die auf Jobs verweisen, erhalten bleiben.
        """
        old_cols = [r["name"] for r in conn.execute("PRAGMA table_info(jobs)")]
        create = re.search(r"CREATE TABLE IF NOT EXISTS jobs \((.*?)\n\);", SCHEMA, re.S).group(1)
        cols = ", ".join(c for c in old_cols if c != "module_id")
        conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.executescript(
            f"BEGIN; CREATE TABLE jobs_neu ({create}\n);"
            f" INSERT INTO jobs_neu ({cols}) SELECT {cols} FROM jobs;"
            " UPDATE jobs_neu SET module_id = (SELECT module_id FROM lectures WHERE lectures.id = jobs_neu.lecture_id)"
            "  WHERE module_id IS NULL;"
            " DROP TABLE jobs; ALTER TABLE jobs_neu RENAME TO jobs; COMMIT;")
        conn.execute("PRAGMA foreign_keys = ON")

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()
