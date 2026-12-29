"""Kernlogik: Module, Skripte, Vorlesungen und Claude-Jobs mit Budgetkontrolle."""

import base64
import hashlib
import json
import logging
import shutil
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request

from . import (answercheck, cardcheck, cards, conceptmap, exam, glossary, hints, learnpage, lecture_slides,
               practice_exams, pricing)
from .config import Settings
from .db import Database, now
from .prompt import build_request, validate_citations
from pypdf import PdfReader

from .scripts import extract_pages, make_kuerzel
from .selection import select_pages

log = logging.getLogger(__name__)


class BudgetError(Exception):
    pass


def api_error_text(e: anthropic.APIError) -> str:
    """Lesbare Fehlermeldung der Claude-API inkl. Begründung und Request-ID."""
    status = getattr(e, "status_code", None)
    body = getattr(e, "body", None)
    detail = ""
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        detail = f"{err.get('type', '')}: {err.get('message', '')}".strip(": ")
    elif body:
        detail = str(body)
    else:
        response = getattr(e, "response", None)
        detail = (response.text if response is not None else "") or e.message
    request_id = getattr(e, "request_id", None)
    parts = [f"HTTP {status}" if status else type(e).__name__, detail[:500]]
    if request_id:
        parts.append(f"(Request-ID {request_id})")
    return " ".join(p for p in parts if p)


class Service:
    def __init__(self, settings: Settings, db: Database, client: anthropic.Anthropic | None = None):
        self.settings = settings
        self.db = db
        self._client = client
        self._submit_lock = threading.Lock()
        self._photo_lock = threading.Lock()
        self.on_notes_done: list = []  # Rückrufe nach fertigen Notizen (z. B. Mitteilung aufs Handy)
        self.on_practice_exam_done: list = []  # Rückrufe nach eingelesener bzw. neu erstellter Probeklausur
        self.on_learnpage_done: list = []  # Rückrufe nach fertiger Lernseite

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic()  # liest ANTHROPIC_API_KEY
        return self._client

    # ---------- Module & Skripte ----------

    def get_or_create_module(self, name: str) -> int:
        name = name.strip()
        if not name:
            raise ValueError("Modulname fehlt.")
        with self.db.connect() as conn:
            row = conn.execute("SELECT id FROM modules WHERE name = ?", (name,)).fetchone()
            if row:
                return row["id"]
            return conn.execute(
                "INSERT INTO modules (name, created_at) VALUES (?, ?)", (name, now())
            ).lastrowid

    def add_script(self, module_id: int, filename: str, tmp_path: Path) -> tuple[int, bool]:
        """Speichert ein PDF und extrahiert die Seiten. Rückgabe: (script_id, neu angelegt)."""
        sha = hashlib.sha256(tmp_path.read_bytes()).hexdigest()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id FROM scripts WHERE module_id = ? AND sha256 = ?", (module_id, sha)
            ).fetchone()
            if row:
                return row["id"], False
            pages = extract_pages(tmp_path)
            taken = {r["kuerzel"] for r in conn.execute(
                "SELECT kuerzel FROM scripts WHERE module_id = ?", (module_id,))}
            kuerzel = make_kuerzel(filename, taken)
            dest = self.settings.upload_dir / str(module_id) / f"{sha[:12]}_{Path(filename).name}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(tmp_path, dest)
            script_id = conn.execute(
                "INSERT INTO scripts (module_id, filename, kuerzel, sha256, page_count, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (module_id, Path(filename).name, kuerzel, sha, len(pages), now()),
            ).lastrowid
            conn.executemany(
                "INSERT INTO pages (script_id, page_index, label, text) VALUES (?, ?, ?, ?)",
                [(script_id, i, label, text) for i, label, text in pages],
            )
            return script_id, True

    def module_pages(self, module_id: int) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT p.id, p.label, p.text, s.kuerzel FROM pages p"
                " JOIN scripts s ON s.id = p.script_id WHERE s.module_id = ?"
                " ORDER BY s.id, p.page_index",
                (module_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------- Bemalte Folien aus der Vorlesung ----------

    def lecture_slides_path(self, row: dict) -> Path:
        return self.settings.lecture_slides_dir / str(row["module_id"]) / f"{row['sha256'][:12]}_{row['filename']}"

    def add_lecture_slides(self, module_id: int, filename: str, tmp_path: Path,
                           lecture_id: int | None = None) -> dict:
        """Speichert ein PDF mit bemalten Folien; ohne lecture_id über den Dateinamen zugeordnet."""
        sha = hashlib.sha256(tmp_path.read_bytes()).hexdigest()
        with self.db.connect() as conn:
            lectures = [dict(r) for r in conn.execute(
                "SELECT id, title, source_filename FROM lectures WHERE module_id = ?", (module_id,))]
            if lecture_id is None:
                lecture_id = lecture_slides.match_lecture(filename, lectures)
            row = conn.execute("SELECT * FROM lecture_slides WHERE module_id = ? AND sha256 = ?",
                               (module_id, sha)).fetchone()
            if row:
                if lecture_id is not None and row["lecture_id"] != lecture_id:
                    conn.execute("UPDATE lecture_slides SET lecture_id = ? WHERE id = ?", (lecture_id, row["id"]))
                return {"slide_id": row["id"], "lecture_id": lecture_id or row["lecture_id"], "created": False}
            pages = extract_pages(tmp_path)
            row = {"module_id": module_id, "sha256": sha, "filename": Path(filename).name}
            dest = self.lecture_slides_path(row)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(tmp_path, dest)
            slide_id = conn.execute(
                "INSERT INTO lecture_slides (module_id, lecture_id, filename, sha256, page_count, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (module_id, lecture_id, row["filename"], sha, len(pages), now()),
            ).lastrowid
            conn.executemany(
                "INSERT INTO lecture_slide_pages (slide_id, page_index, text) VALUES (?, ?, ?)",
                [(slide_id, i, text) for i, _label, text in pages],
            )
        return {"slide_id": slide_id, "lecture_id": lecture_id, "created": True}

    def assign_lecture_slides(self, slide_id: int, lecture_id: int | None) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE lecture_slides SET lecture_id = ? WHERE id = ?", (lecture_id, slide_id))

    def delete_lecture_slides(self, slide_id: int) -> None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM lecture_slides WHERE id = ?", (slide_id,)).fetchone()
            if not row:
                return
            conn.execute("DELETE FROM lecture_slides WHERE id = ?", (slide_id,))
        self.lecture_slides_path(dict(row)).unlink(missing_ok=True)
        shutil.rmtree(self.settings.data_dir / "folien-vorlesung" / str(slide_id), ignore_errors=True)

    def _assign_unmatched_slides(self, module_id: int) -> None:
        """Noch nicht zugeordnete Folien einer neu hinzugekommenen Vorlesung zuordnen."""
        with self.db.connect() as conn:
            open_slides = conn.execute(
                "SELECT id, filename FROM lecture_slides WHERE module_id = ? AND lecture_id IS NULL",
                (module_id,)).fetchall()
            if not open_slides:
                return
            lectures = [dict(r) for r in conn.execute(
                "SELECT id, title, source_filename FROM lectures WHERE module_id = ?", (module_id,))]
            for s in open_slides:
                lecture_id = lecture_slides.match_lecture(s["filename"], lectures)
                if lecture_id is not None:
                    conn.execute("UPDATE lecture_slides SET lecture_id = ? WHERE id = ?", (lecture_id, s["id"]))

    def lecture_slides_of(self, *, lecture_id: int | None = None, module_id: int | None = None) -> list[dict]:
        """Folien einer Vorlesung bzw. die noch nicht zugeordneten eines Moduls."""
        with self.db.connect() as conn:
            if lecture_id is not None:
                rows = conn.execute("SELECT * FROM lecture_slides WHERE lecture_id = ? ORDER BY id", (lecture_id,))
            else:
                rows = conn.execute("SELECT * FROM lecture_slides WHERE module_id = ? AND lecture_id IS NULL"
                                    " ORDER BY id", (module_id,))
            return [dict(r) for r in rows]

    def annotated_page(self, lecture_id: int, kuerzel: str, label: str) -> dict | None:
        """Bemalte Seite aus der Vorlesung, die zur Skriptseite [Kürzel S. Seite] passt."""
        with self.db.connect() as conn:
            script_page = conn.execute(
                "SELECT p.text, p.page_index, s.page_count FROM pages p JOIN scripts s ON s.id = p.script_id"
                " JOIN lectures l ON l.module_id = s.module_id"
                " WHERE l.id = ? AND s.kuerzel = ? AND p.label = ? ORDER BY p.page_index LIMIT 1",
                (lecture_id, kuerzel, label)).fetchone()
            if not script_page:
                return None
            pages = [dict(r) for r in conn.execute(
                "SELECT ls.id AS slide_id, ls.module_id, ls.sha256, ls.filename, ls.page_count, lp.page_index, lp.text"
                " FROM lecture_slides ls JOIN lecture_slide_pages lp ON lp.slide_id = ls.id"
                " WHERE ls.lecture_id = ? ORDER BY ls.id, lp.page_index", (lecture_id,))]
        return lecture_slides.best_page(script_page["text"], pages, script_page["page_count"],
                                        script_page["page_index"])

    # ---------- Vorlesungen ----------

    def add_lecture(self, module_id: int, title: str, source_filename: str,
                    duration_sec: float, segments: list[dict]) -> int:
        segments = [
            {"start": float(s["start"]), "end": float(s["end"]), "text": str(s.get("text", ""))}
            for s in segments
        ]
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT id FROM lectures WHERE module_id = ? AND source_filename = ?",
                (module_id, source_filename),
            ).fetchone()
            if row:  # erneut hochgeladenes Transkript ersetzt das alte
                conn.execute(
                    "UPDATE lectures SET title = ?, duration_sec = ?, segments_json = ? WHERE id = ?",
                    (title, duration_sec, json.dumps(segments), row["id"]),
                )
                return row["id"]
            lecture_id = conn.execute(
                "INSERT INTO lectures (module_id, title, source_filename, duration_sec,"
                " segments_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (module_id, title, source_filename, duration_sec, json.dumps(segments), now()),
            ).lastrowid
        self._assign_unmatched_slides(module_id)
        return lecture_id

    def latest_job(self, lecture_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE lecture_id = ? AND kind = 'notes' ORDER BY id DESC LIMIT 1",
                (lecture_id,),
            ).fetchone()
        return dict(row) if row else None

    def latest_notes(self, lecture_id: int) -> dict | None:
        """Neueste fertige Notizen – bleiben sichtbar, während eine neue Fassung entsteht."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE lecture_id = ? AND kind = 'notes' AND status = 'done'"
                " AND notes_md IS NOT NULL ORDER BY id DESC LIMIT 1",
                (lecture_id,),
            ).fetchone()
        return dict(row) if row else None

    def regeneration_plan(self, module_id: int) -> dict:
        """Welche Vorlesungen „Alle Notizen neu erstellen“ anfasst und was es ungefähr kostet.

        Höchstkosten wie bei jedem Job (Input + voll ausgeschöpfter Deckel); die Erwartung
        nimmt die tatsächlichen Kosten der letzten Fassung mal 1,4 (Beispiele und Diagramme
        machen die Notizen länger), ohne bisherige Kosten die Hälfte der Höchstkosten.
        """
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT l.id, l.title, j.status, j.input_tokens_est,"
                " (SELECT COALESCE(SUM(u.cost_usd), 0) FROM usage_log u WHERE u.job_id = j.id) AS cost"
                " FROM lectures l LEFT JOIN jobs j ON j.id ="
                "  (SELECT MAX(id) FROM jobs WHERE lecture_id = l.id AND kind = 'notes')"
                " WHERE l.module_id = ? ORDER BY l.source_filename",
                (module_id,),
            ).fetchall()
        todo, busy = [], []
        worst = expected = 0.0
        for r in rows:
            if r["status"] in ("estimated", "blocked", "submitted"):
                busy.append(dict(r))
                continue
            todo.append(dict(r))
            cap = pricing.worst_case_usd(self.settings.model, r["input_tokens_est"] or 0, self.settings.max_output_tokens)
            worst += cap
            expected += r["cost"] * 1.4 if r["cost"] else cap / 2
        return {"todo": todo, "busy": busy, "worst_usd": worst, "expected_usd": expected,
                "budget_left_usd": self.budget_left_usd()}

    def regenerate_module(self, module_id: int) -> int:
        """Legt für jede Vorlesung des Moduls (ohne laufenden Job) neue Notizen an. Rückgabe: Anzahl."""
        created = 0
        for lec in self.regeneration_plan(module_id)["todo"]:
            self.create_job(lec["id"])
            created += 1
        return created

    # ---------- Budget ----------

    def month_spent_usd(self) -> float:
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) AS s FROM usage_log WHERE substr(created_at, 1, 7) = ?",
                (month,),
            ).fetchone()
        return row["s"]

    def reserved_usd(self) -> float:
        """Worst-Case-Kosten der Jobs, die gerade bei Anthropic laufen."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_est_usd), 0) AS s FROM jobs WHERE status = 'submitted'"
            ).fetchone()
        return row["s"]

    def budget_left_usd(self) -> float:
        return self.settings.monthly_budget_usd - self.month_spent_usd() - self.reserved_usd()

    # ---------- Jobs ----------

    def create_job(self, lecture_id: int) -> int:
        """Baut die Anfrage, zählt die Tokens exakt und legt einen Job mit Kostenschätzung an."""
        with self.db.connect() as conn:
            lec = conn.execute("SELECT * FROM lectures WHERE id = ?", (lecture_id,)).fetchone()
        if not lec:
            raise ValueError("Vorlesung nicht gefunden.")
        segments = json.loads(lec["segments_json"])
        pages = select_pages(
            self.module_pages(lec["module_id"]), segments, self.settings.script_context_tokens
        )
        params = build_request(
            model=self.settings.model,
            effort=self.settings.effort,
            max_tokens=self.settings.max_output_tokens,
            title=lec["title"],
            segments=segments,
            pages=pages,
        )
        return self._insert_job(lecture_id, "notes", params,
                                [[p["kuerzel"], p["label"]] for p in pages])

    def _insert_job(self, lecture_id: int | None, kind: str, params: dict, pages: list,
                    source_job_id: int | None = None, source_ids: list | dict | None = None,
                    module_id: int | None = None) -> int:
        """Zählt die Tokens, legt den Job mit Höchstkosten an und startet ihn ggf. automatisch.

        Jobs ohne Vorlesung (Probeklausuren) brauchen module_id; sonst ergibt es sich aus der Vorlesung.
        """
        input_tokens = self._count_tokens(params)
        estimate = pricing.worst_case_usd(params["model"], input_tokens, params["max_tokens"])
        with self.db.connect() as conn:
            if module_id is None and lecture_id is not None:
                module_id = conn.execute("SELECT module_id FROM lectures WHERE id = ?", (lecture_id,)).fetchone()[0]
            job_id = conn.execute(
                "INSERT INTO jobs (lecture_id, module_id, kind, source_job_id, source_ids, status, model, request_json,"
                " pages_json, input_tokens_est, cost_est_usd, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, 'estimated', ?, ?, ?, ?, ?, ?, ?)",
                (lecture_id, module_id, kind, source_job_id,
                 json.dumps(source_ids) if source_ids is not None else None,
                 params["model"], json.dumps(params),
                 json.dumps(pages), input_tokens, estimate, now(), now()),
            ).lastrowid
        log.info("Job %s (%s): %s Input-Tokens, max. %.3f USD", job_id, kind, input_tokens, estimate)
        if self.settings.auto_submit:
            try:
                self.submit_job(job_id)
            except BudgetError as e:
                log.warning("Job %s nicht gestartet: %s", job_id, e)
            except anthropic.APIError as e:
                # Job bleibt „wartet auf Freigabe“ und kann in der Weboberfläche erneut gestartet werden.
                log.error("Job %s konnte nicht abgeschickt werden: %s", job_id, api_error_text(e))
                self._set(job_id, error=f"Abschicken fehlgeschlagen: {api_error_text(e)}")
        return job_id

    def _count_tokens(self, params: dict) -> int:
        base = {"model": params["model"], "system": params["system"], "messages": params["messages"]}
        try:
            return self.client.messages.count_tokens(
                **base, thinking=params["thinking"], output_config=params["output_config"]
            ).input_tokens
        except anthropic.BadRequestError as e:
            # Falls der Endpunkt thinking/output_config nicht annimmt: ohne zählen. Die
            # Abweichung ist klein (die Kostenschätzung rechnet ohnehin mit dem vollen Deckel).
            log.warning("Token-Zählung mit thinking/effort abgelehnt (%s), zähle ohne.", api_error_text(e))
            return self.client.messages.count_tokens(**base).input_tokens

    # ---------- Glossar ----------

    def ensure_glossary_jobs(self) -> None:
        """Legt für jede fertige Notiz ohne Glossar einen Glossar-Job an (auch für ältere Vorlesungen).

        Läuft im Hintergrund-Worker. Wird eine Vorlesung neu erstellt, bekommt die neue Fassung
        ebenfalls einen Glossar-Job, der die alten Einträge dieser Vorlesung ersetzt.
        """
        with self.db.connect() as conn:
            pending = conn.execute(
                "SELECT n.id, n.lecture_id, n.notes_md, n.pages_json, l.title FROM jobs n"
                " JOIN lectures l ON l.id = n.lecture_id"
                " WHERE n.kind = 'notes' AND n.status = 'done' AND n.notes_md IS NOT NULL"
                " AND n.id = (SELECT MAX(id) FROM jobs WHERE lecture_id = n.lecture_id AND kind = 'notes')"
                " AND NOT EXISTS (SELECT 1 FROM jobs g WHERE g.kind = 'glossary' AND g.source_job_id = n.id)"
            ).fetchall()
            blocked = [r["id"] for r in conn.execute(
                "SELECT id FROM jobs WHERE kind = 'glossary' AND status = 'blocked'")]
        for n in pending:
            params = glossary.build_request(
                model=self.settings.model, effort=self.settings.glossary_effort,
                max_tokens=self.settings.glossary_max_tokens, title=n["title"], notes=n["notes_md"],
            )
            try:
                self._insert_job(n["lecture_id"], "glossary", params, json.loads(n["pages_json"]),
                                 source_job_id=n["id"])
            except anthropic.APIError as e:
                log.warning("Glossar-Job für Vorlesung %s nicht angelegt: %s", n["lecture_id"], api_error_text(e))
                return
        if self.settings.auto_submit:
            for job_id in blocked:  # klein und günstig – bei frei gewordenem Budget nachholen
                try:
                    self.submit_job(job_id)
                except (BudgetError, ValueError, anthropic.APIError):
                    break

    def module_glossary(self, module_id: int) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT g.*, l.title AS lecture_title FROM glossary_entries g"
                " JOIN lectures l ON l.id = g.lecture_id WHERE g.module_id = ?"
                " ORDER BY l.source_filename, g.id",
                (module_id,),
            ).fetchall()
        entries = []
        for r in rows:
            e = dict(r)
            e["timestamps"] = json.loads(e.pop("timestamps_json"))
            e["pages"] = json.loads(e.pop("pages_json"))
            entries.append(e)
        return glossary.group_entries(entries)

    def glossary_status(self, module_id: int) -> dict:
        """Wie viele Vorlesungen im Glossar stecken bzw. noch ausgewertet werden."""
        with self.db.connect() as conn:
            done = conn.execute(
                "SELECT COUNT(DISTINCT lecture_id) AS c FROM glossary_entries WHERE module_id = ?",
                (module_id,)).fetchone()["c"]
            running = conn.execute(
                "SELECT COUNT(*) AS c FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE l.module_id = ? AND j.kind = 'glossary' AND j.status IN ('estimated', 'blocked', 'submitted')",
                (module_id,)).fetchone()["c"]
        return {"lectures": done, "pending": running}

    def _store_glossary(self, job: dict, text: str) -> None:
        with self.db.connect() as conn:
            lec = conn.execute("SELECT module_id, duration_sec FROM lectures WHERE id = ?",
                               (job["lecture_id"],)).fetchone()
            entries = glossary.parse_entries(text, lec["duration_sec"],
                                             {tuple(p) for p in json.loads(job["pages_json"])})
            conn.execute("DELETE FROM glossary_entries WHERE lecture_id = ?", (job["lecture_id"],))
            conn.executemany(
                "INSERT INTO glossary_entries (module_id, lecture_id, job_id, term, norm, kind,"
                " definition, formula, timestamps_json, pages_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(lec["module_id"], job["lecture_id"], job["id"], e["term"], e["norm"], e["kind"],
                  e["definition"], e["formula"], json.dumps(e["timestamps"]), json.dumps(e["pages"]))
                 for e in entries],
            )
        self._set(job["id"], status="done", error=None)
        log.info("Glossar-Job %s fertig: %d Einträge", job["id"], len(entries))

    # ---------- Prüfungshinweise ----------

    def ensure_hint_jobs(self) -> None:
        """Wertet jede fertige Notiz (neueste Fassung je Vorlesung) einmal auf Prüfungshinweise aus.

        Enthält das Transkript keine einzige Hinweisstelle, wird ohne Claude-Aufruf ein leeres
        Ergebnis gespeichert.
        """
        with self.db.connect() as conn:
            pending = conn.execute(
                "SELECT n.id, n.lecture_id, n.notes_md, n.pages_json, l.title, l.segments_json FROM jobs n"
                " JOIN lectures l ON l.id = n.lecture_id"
                " WHERE n.kind = 'notes' AND n.status = 'done' AND n.notes_md IS NOT NULL"
                " AND n.id = (SELECT MAX(id) FROM jobs WHERE lecture_id = n.lecture_id AND kind = 'notes')"
                " AND NOT EXISTS (SELECT 1 FROM jobs h WHERE h.kind = 'hints' AND h.source_job_id = n.id)"
            ).fetchall()
            blocked = [r["id"] for r in conn.execute("SELECT id FROM jobs WHERE kind = 'hints' AND status = 'blocked'")]
        for n in pending:
            blocks = hints.candidate_blocks(json.loads(n["segments_json"]))
            params = hints.build_request(
                model=self.settings.model, effort=self.settings.hints_effort,
                max_tokens=self.settings.hints_max_tokens, title=n["title"], notes=n["notes_md"], blocks=blocks,
            )
            if not blocks:
                self._empty_hints_job(n["lecture_id"], n["id"], params, json.loads(n["pages_json"]))
                continue
            try:
                self._insert_job(n["lecture_id"], "hints", params, json.loads(n["pages_json"]), source_job_id=n["id"])
            except anthropic.APIError as e:
                log.warning("Prüfungshinweise für Vorlesung %s nicht angelegt: %s", n["lecture_id"], api_error_text(e))
                return
        if self.settings.auto_submit:
            for job_id in blocked:
                try:
                    self.submit_job(job_id)
                except (BudgetError, ValueError, anthropic.APIError):
                    break

    def _empty_hints_job(self, lecture_id: int, notes_job_id: int, params: dict, pages: list) -> None:
        with self.db.connect() as conn:
            job_id = conn.execute(
                "INSERT INTO jobs (lecture_id, kind, source_job_id, status, model, request_json, pages_json,"
                " input_tokens_est, cost_est_usd, created_at, updated_at)"
                " VALUES (?, 'hints', ?, 'done', ?, '{}', ?, 0, 0, ?, ?)",
                (lecture_id, notes_job_id, params["model"], json.dumps(pages), now(), now()),
            ).lastrowid
            conn.execute("DELETE FROM exam_hints WHERE lecture_id = ?", (lecture_id,))
        log.info("Prüfungshinweise (Job %s): keine Hinweisstellen im Transkript", job_id)

    def _store_hints(self, job: dict, text: str) -> None:
        with self.db.connect() as conn:
            lec = conn.execute("SELECT module_id, duration_sec, segments_json FROM lectures WHERE id = ?",
                               (job["lecture_id"],)).fetchone()
            transcript = " ".join(s.get("text", "") for s in json.loads(lec["segments_json"]))
            entries = hints.parse(text, duration_sec=lec["duration_sec"], transcript=transcript,
                                  known_pages={tuple(p) for p in json.loads(job["pages_json"])})
            conn.execute("DELETE FROM exam_hints WHERE lecture_id = ?", (job["lecture_id"],))
            conn.executemany(
                "INSERT INTO exam_hints (module_id, lecture_id, job_id, kind, topic, quote, timestamp, seconds,"
                " pages_json, note, verified) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(lec["module_id"], job["lecture_id"], job["id"], e["kind"], e["topic"], e["quote"], e["timestamp"],
                  e["seconds"], json.dumps(e["pages"]), e["note"], int(e["verified"])) for e in entries],
            )
        self._set(job["id"], status="done", error=None)
        log.info("Prüfungshinweise (Job %s) fertig: %d Hinweise", job["id"], len(entries))

    def module_hints(self, module_id: int) -> list[dict]:
        """Alle Hinweise des Moduls, chronologisch (Vorlesung, dann Zeitstempel)."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT h.*, l.title AS lecture_title FROM exam_hints h JOIN lectures l ON l.id = h.lecture_id"
                " WHERE h.module_id = ? ORDER BY l.source_filename, h.seconds",
                (module_id,),
            ).fetchall()
        result = []
        for r in rows:
            h = dict(r)
            h["pages"] = json.loads(h.pop("pages_json"))
            h["verified"] = bool(h["verified"])
            result.append(h)
        return result

    def hints_status(self, module_id: int) -> dict:
        with self.db.connect() as conn:
            done = conn.execute(
                "SELECT COUNT(DISTINCT j.lecture_id) AS c FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE l.module_id = ? AND j.kind = 'hints' AND j.status = 'done'", (module_id,)).fetchone()["c"]
            running = conn.execute(
                "SELECT COUNT(*) AS c FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE l.module_id = ? AND j.kind = 'hints' AND j.status IN ('estimated', 'blocked', 'submitted')",
                (module_id,)).fetchone()["c"]
        return {"lectures": done, "pending": running}

    # ---------- Lernen: Karteikarten und Übungsaufgaben ----------

    def ensure_card_jobs(self) -> None:
        """Erstellt für jede fertige Notiz (neueste Fassung je Vorlesung) einmal Karten und Aufgaben."""
        with self.db.connect() as conn:
            pending = conn.execute(
                "SELECT n.id, n.lecture_id, n.notes_md, n.pages_json, l.title, l.module_id FROM jobs n"
                " JOIN lectures l ON l.id = n.lecture_id"
                " WHERE n.kind = 'notes' AND n.status = 'done' AND n.notes_md IS NOT NULL"
                " AND n.id = (SELECT MAX(id) FROM jobs WHERE lecture_id = n.lecture_id AND kind = 'notes')"
                " AND NOT EXISTS (SELECT 1 FROM jobs c WHERE c.kind = 'cards' AND c.source_job_id = n.id)"
            ).fetchall()
            blocked = [r["id"] for r in conn.execute("SELECT id FROM jobs WHERE kind = 'cards' AND status = 'blocked'")]
        for n in pending:
            try:
                self._create_card_job(dict(n))
            except anthropic.APIError as e:
                log.warning("Karteikarten für Vorlesung %s nicht angelegt: %s", n["lecture_id"], api_error_text(e))
                return
        if self.settings.auto_submit:
            for job_id in blocked:
                try:
                    self.submit_job(job_id)
                except (BudgetError, ValueError, anthropic.APIError):
                    break

    REPLACE = "ersetzen"  # Markierung in source_ids: alte Karten der Vorlesung werden ersetzt
    OLD_VERSION_REASON = "Alte Fassung: durch neu erstellte Karten ersetzt"

    def _create_card_job(self, n: dict, replace: bool = False) -> int:
        """`n`: Notizen-Job mit lecture_id, notes_md, pages_json, title, module_id (und id)."""
        pages = cards.cited_pages(n["notes_md"], self.module_pages(n["module_id"]), self.settings.cards_script_tokens)
        params = cards.build_request(
            model=self.settings.model, effort=self.settings.cards_effort,
            max_tokens=self.settings.cards_max_tokens, title=n["title"], notes=n["notes_md"], pages=pages,
        )
        return self._insert_job(n["lecture_id"], "cards", params, json.loads(n["pages_json"]), source_job_id=n["id"],
                                source_ids=[self.REPLACE] if replace else None)

    def card_regeneration_plan(self, module_id: int | None = None) -> dict:
        """Vorlesungen mit fertigen Notizen, deren Karten „Neu erstellen“ ersetzen würde, und grobe Kosten."""
        where, args = ("AND l.module_id = ?", [module_id]) if module_id else ("", [])
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT n.id, n.lecture_id, n.notes_md, n.pages_json, l.title, l.module_id FROM jobs n"
                " JOIN lectures l ON l.id = n.lecture_id"
                " WHERE n.kind = 'notes' AND n.status = 'done' AND n.notes_md IS NOT NULL"
                " AND n.id = (SELECT MAX(id) FROM jobs WHERE lecture_id = n.lecture_id AND kind = 'notes'"
                "             AND status = 'done' AND notes_md IS NOT NULL)"
                f" AND NOT EXISTS (SELECT 1 FROM jobs c WHERE c.lecture_id = l.id AND c.kind = 'cards'"
                f"                 AND c.status IN ('estimated', 'blocked', 'submitted')) {where}"
                " ORDER BY l.module_id, l.source_filename", args)]
            avg = conn.execute(
                "SELECT AVG(s) AS a FROM (SELECT SUM(u.cost_usd) AS s FROM usage_log u JOIN jobs j ON j.id = u.job_id"
                " WHERE j.kind = 'cards' GROUP BY j.id)").fetchone()["a"]
        return {"lectures": rows, "expected_usd": (avg or 0.2) * len(rows)}

    def regenerate_cards(self, module_id: int | None = None) -> int:
        """Erstellt die Karten der Vorlesungen neu. Noch nie gelernte alte Karten werden ersetzt,
        schon gelernte archiviert (wiederherstellbar). Rückgabe: Anzahl der Aufträge."""
        created = 0
        for n in self.card_regeneration_plan(module_id)["lectures"]:
            self._create_card_job(n, replace=True)
            created += 1
        return created

    def _store_cards(self, job: dict, text: str) -> None:
        """Ersetzt die noch nie gelernten Karten der Vorlesung; schon gelernte bleiben samt Lernstand
        (beim Neu-Erstellen werden sie archiviert)."""
        with self.db.connect() as conn:
            lec = conn.execute("SELECT module_id, duration_sec FROM lectures WHERE id = ?",
                               (job["lecture_id"],)).fetchone()
            items = cards.parse(text, lec["duration_sec"], {tuple(p) for p in json.loads(job["pages_json"])})
            if self.REPLACE in json.loads(job.get("source_ids") or "[]"):
                conn.execute("UPDATE cards SET suspended = 1, archive_reason = ? WHERE lecture_id = ?"
                             " AND last_reviewed IS NOT NULL AND suspended = 0 AND deleted_at IS NULL",
                             (self.OLD_VERSION_REASON, job["lecture_id"]))
            # Gelöschte und archivierte Karten bleiben stehen, damit sie nicht neu entstehen.
            conn.execute("DELETE FROM cards WHERE lecture_id = ? AND last_reviewed IS NULL AND deleted_at IS NULL"
                         " AND suspended = 0", (job["lecture_id"],))
            known = {r["norm"] for r in conn.execute("SELECT norm FROM cards WHERE lecture_id = ?",
                                                     (job["lecture_id"],))}
            new = [c for c in items if c["norm"] not in known]
            conn.executemany(
                "INSERT INTO cards (module_id, lecture_id, job_id, kind, topic, calculator, variants_json, norm,"
                " timestamps_json, pages_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(lec["module_id"], job["lecture_id"], job["id"], c["kind"], c["topic"], int(c["calculator"]),
                  json.dumps(c["variants"]), c["norm"], json.dumps(c["timestamps"]), json.dumps(c["pages"]), now())
                 for c in new],
            )
        self._set(job["id"], status="done", error=None)
        log.info("Karteikarten (Job %s) fertig: %d neu", job["id"], len(new))

    @staticmethod
    def _card_where(module_id: int | None, kind: str | None, no_calculator: bool,
                    lecture_id: int | None = None) -> tuple[str, list]:
        where, args = ["c.suspended = 0", "c.deleted_at IS NULL"], []
        if lecture_id:
            where.append("c.lecture_id = ?")
            args.append(lecture_id)
        if module_id:
            where.append("c.module_id = ?")
            args.append(module_id)
        if kind in cards.KINDS:
            where.append("c.kind = ?")
            args.append(kind)
        if no_calculator:
            where.append("c.calculator = 0")
        return " AND ".join(where), args

    def new_cards_left_today(self, today) -> int:
        with self.db.connect() as conn:
            seen = conn.execute("SELECT COUNT(*) AS c FROM card_reviews WHERE first = 1 AND reviewed_on = ?",
                                (today.isoformat(),)).fetchone()["c"]
        return max(0, self.settings.new_cards_per_day - seen)

    def learning_counts(self, today, module_id: int | None = None, kind: str | None = None,
                        no_calculator: bool = False, lecture_id: int | None = None) -> dict:
        """Fällige Wiederholungen, heute noch mögliche neue Karten und Gesamtzahl für die Auswahl."""
        where, args = self._card_where(module_id, kind, no_calculator, lecture_id)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total,"
                " COALESCE(SUM(c.last_reviewed IS NOT NULL AND c.due <= ?), 0) AS due,"
                " COALESCE(SUM(c.last_reviewed IS NULL), 0) AS new"
                f" FROM cards c WHERE {where}", [today.isoformat(), *args]).fetchone()
            reviewed = conn.execute("SELECT COUNT(*) AS c FROM card_reviews WHERE reviewed_on = ?",
                                    (today.isoformat(),)).fetchone()["c"]
        return {"total": row["total"], "due": row["due"], "new_total": row["new"],
                "new": min(row["new"], self.new_cards_left_today(today)), "reviewed_today": reviewed}

    def next_card(self, today, module_id: int | None = None, kind: str | None = None,
                  no_calculator: bool = False, lecture_id: int | None = None) -> dict | None:
        """Reihenfolge: fällige Wiederholungen, dann neue Karten (Tageslimit), dann heute vergessene."""
        where, args = self._card_where(module_id, kind, no_calculator, lecture_id)
        t = today.isoformat()
        queries = [
            ("c.last_reviewed IS NOT NULL AND c.due <= ? AND substr(c.last_reviewed, 1, 10) < ?",
             [t, t], "c.due, c.id"),
        ]
        if self.new_cards_left_today(today):
            # Neue Karten aus dem Modul mit der nächsten Klausur zuerst, Module ohne Termin danach.
            queries.append(("c.last_reviewed IS NULL", [t],
                            "(m.exam_date IS NULL OR m.exam_date < ?), m.exam_date, c.lecture_id, c.id"))
        queries.append(("c.last_reviewed IS NOT NULL AND c.due <= ?", [t], "c.last_reviewed, c.id"))
        with self.db.connect() as conn:
            for cond, extra, order in queries:
                row = conn.execute(f"SELECT c.id FROM cards c JOIN modules m ON m.id = c.module_id"
                                   f" WHERE {where} AND {cond} ORDER BY {order} LIMIT 1",
                                   [*args, *extra]).fetchone()
                if row:
                    return self.card(row["id"])
        return None

    def card(self, card_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT c.*, l.title AS lecture_title, m.name AS module_name, m.exam_date FROM cards c"
                " JOIN lectures l ON l.id = c.lecture_id JOIN modules m ON m.id = c.module_id WHERE c.id = ?",
                (card_id,)).fetchone()
        if not row:
            return None
        c = dict(row)
        c["variants"] = json.loads(c.pop("variants_json"))
        c["timestamps"] = json.loads(c.pop("timestamps_json"))
        c["pages"] = json.loads(c.pop("pages_json"))
        return c

    def review_card(self, card_id: int, grade: int, today, client_id: str | None = None) -> dict:
        card = self.card(card_id)
        if not card:
            raise ValueError("Karte nicht gefunden.")
        state = cards.schedule(card, grade, today, self.exam_date(card))
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE cards SET reps = ?, interval_days = ?, ease = ?, lapses = ?, due = ?, views = views + 1,"
                " last_reviewed = ? WHERE id = ?",
                (state["reps"], state["interval_days"], state["ease"], state["lapses"], state["due"],
                 datetime.now().isoformat(timespec="seconds"), card_id))
            conn.execute(
                "INSERT INTO card_reviews (card_id, grade, first, reviewed_on, created_at, client_id)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, grade, int(card["last_reviewed"] is None), today.isoformat(), now(), client_id))
        return state

    @staticmethod
    def exam_date(row: dict) -> date | None:
        """Klausurtermin aus einer Zeile mit Spalte exam_date (Modul oder Karte)."""
        try:
            return date.fromisoformat(row["exam_date"]) if row.get("exam_date") else None
        except ValueError:
            return None

    def set_exam_date(self, module_id: int, exam_date: date | None) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE modules SET exam_date = ? WHERE id = ?",
                         (exam_date.isoformat() if exam_date else None, module_id))

    def mark_notes_read(self, lecture_id: int, job_id: int) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE lectures SET read_job_id = ? WHERE id = ?", (job_id, lecture_id))

    def exam_plans(self, today) -> list[dict]:
        """Module mit anstehender Klausur, die nächste zuerst – mit Lernstand und Pensum pro Tag."""
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT m.id, m.name, m.exam_date,"
                " COUNT(c.id) AS total,"
                " COALESCE(SUM(c.last_reviewed IS NOT NULL AND c.due <= ?), 0) AS due,"
                " COALESCE(SUM(c.id IS NOT NULL AND c.last_reviewed IS NULL), 0) AS new"
                " FROM modules m LEFT JOIN cards c ON c.module_id = m.id AND c.suspended = 0 AND c.deleted_at IS NULL"
                " WHERE m.exam_date >= ? GROUP BY m.id ORDER BY m.exam_date, m.name",
                (today.isoformat(), today.isoformat()))]
        for r in rows:
            r.update(cards.study_plan(self.exam_date(r), today, r["new"]))
            r["countdown"] = cards.countdown_label(r["days_left"])
            r["seen"] = r["total"] - r["new"]
        return rows

    def unread_notes(self, limit: int = 10) -> list[dict]:
        """Vorlesungen, deren neueste fertige Notizen seit dem letzten Öffnen entstanden sind."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT l.id, l.title, l.module_id, m.name AS module, j.updated_at AS done_at,"
                " l.read_job_id IS NOT NULL AS is_update FROM lectures l"
                " JOIN modules m ON m.id = l.module_id"
                " JOIN jobs j ON j.id = (SELECT MAX(id) FROM jobs WHERE lecture_id = l.id AND kind = 'notes'"
                "                        AND status = 'done' AND notes_md IS NOT NULL)"
                " WHERE l.read_job_id IS NULL OR j.id != l.read_job_id"
                " ORDER BY j.updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    MODULE_JOB_KINDS = ("exam", "conceptmap", "cardcheck")  # gehören zum ganzen Modul, nicht zur Vorlesung

    def jobs_needing_attention(self) -> dict:
        """Neueste Jobs je Vorlesung (bzw. Modul) und Art, die hängen: Fehler, Freigabe, Budget."""
        kinds = ", ".join(f"'{k}'" for k in self.MODULE_JOB_KINDS)
        with self.db.connect() as conn:
            # Probeklausur-Jobs hängen an keiner Vorlesung: Titel aus der Probeklausur, ersetzt durch einen
            # neueren Job derselben Probeklausur; gelöschte Probeklausuren zählen nicht.
            rows = [dict(r) for r in conn.execute(
                "SELECT j.id, j.kind, j.status, j.error, j.cost_est_usd, j.lecture_id,"
                " COALESCE(l.title, pe.title, 'zu Probeklausuren') AS title, m.id AS module_id, m.name AS module FROM jobs j"
                " LEFT JOIN lectures l ON l.id = j.lecture_id"
                " LEFT JOIN practice_exams pe ON j.lecture_id IS NULL"
                "  AND pe.id = json_extract(j.source_ids, '$.probeklausur')"
                " JOIN modules m ON m.id = COALESCE(l.module_id, j.module_id)"
                " WHERE j.status IN ('estimated', 'blocked', 'failed') "
                " AND (l.id IS NOT NULL OR pe.id IS NOT NULL OR j.kind = 'learnpage')"
                " AND NOT EXISTS ("
                "   SELECT 1 FROM jobs n LEFT JOIN lectures nl ON nl.id = n.lecture_id"
                "   WHERE n.kind = j.kind AND n.id > j.id"
                f"   AND (n.lecture_id = j.lecture_id OR (j.kind IN ({kinds}) AND nl.module_id = l.module_id)"
                "        OR (j.kind = 'learnpage' AND n.module_id = j.module_id)"
                "        OR (j.lecture_id IS NULL AND n.source_ids = j.source_ids)))"
                " ORDER BY j.status = 'failed' DESC, j.id DESC")]
            running = conn.execute("SELECT COUNT(*) AS c FROM jobs WHERE status = 'submitted'").fetchone()["c"]
        return {"jobs": rows, "running": running}

    OFFLINE_MAX_CARDS = 150

    def offline_cards(self, today) -> list[dict]:
        """Karten fürs Lernen ohne Verbindung: heute und morgen fällige Wiederholungen, dazu die neuen
        Karten, die heute noch dran wären (Tageslimit; nächste Klausur zuerst)."""
        tomorrow = (today + timedelta(days=1)).isoformat()
        with self.db.connect() as conn:
            due = [r["id"] for r in conn.execute(
                "SELECT c.id FROM cards c WHERE c.suspended = 0 AND c.deleted_at IS NULL"
                " AND c.last_reviewed IS NOT NULL AND c.due <= ? ORDER BY c.due, c.id LIMIT ?",
                (tomorrow, self.OFFLINE_MAX_CARDS))]
            new = [r["id"] for r in conn.execute(
                "SELECT c.id FROM cards c JOIN modules m ON m.id = c.module_id"
                " WHERE c.suspended = 0 AND c.deleted_at IS NULL AND c.last_reviewed IS NULL"
                " ORDER BY (m.exam_date IS NULL OR m.exam_date < ?), m.exam_date, c.lecture_id, c.id LIMIT ?",
                (today.isoformat(), self.new_cards_left_today(today)))]
        return [self.card(i) for i in (due + new)[:self.OFFLINE_MAX_CARDS]]

    def sync_reviews(self, reviews: list[dict]) -> dict:
        """Offline gesammelte Bewertungen übernehmen – in der Reihenfolge, in der gelernt wurde.
        Schon übernommene (gleiche client_id) und inzwischen gelöschte Karten werden übersprungen."""
        done = skipped = 0
        for r in reviews:
            client_id = str(r.get("id") or "")[:64]
            try:
                card_id, grade = int(r["karte"]), int(r["note"])
                day = date.fromisoformat(str(r["tag"]))
            except (KeyError, TypeError, ValueError):
                skipped += 1
                continue
            with self.db.connect() as conn:
                seen = client_id and conn.execute("SELECT 1 FROM card_reviews WHERE client_id = ?",
                                                  (client_id,)).fetchone()
                card = conn.execute("SELECT deleted_at FROM cards WHERE id = ?", (card_id,)).fetchone()
            if seen or not card or card["deleted_at"] or grade not in cards.GRADES:
                skipped += 1
                continue
            self.review_card(card_id, grade, day, client_id=client_id or None)
            done += 1
        return {"uebernommen": done, "uebersprungen": skipped}

    def set_card_archived(self, card_id: int, archived: bool) -> None:
        """Von Hand archivieren bzw. wiederherstellen; ein automatischer Grund entfällt dabei.
        Wiederhergestellte Karten gelten als geprüft und werden nicht erneut aussortiert."""
        with self.db.connect() as conn:
            conn.execute("UPDATE cards SET suspended = ?, archive_reason = NULL, checked_at = COALESCE(checked_at, ?),"
                         " kept = 1 WHERE id = ?", (int(archived), now(), card_id))

    # ---------- Antworten prüfen (sofort) ----------

    def check_answer(self, card_id: int, *, history: list | None = None, image: str = "") -> dict:
        """Bespricht die Antwort zur aktuell gezeigten Variante der Karte.

        - `history`: Gesprächsverlauf [{role, text}, …] aus dem Browser; die erste Nachricht ist
          die Antwort auf die Karte, danach Diskussion. Endet mit einer Nachricht der/des Lernenden.
        - `image`: Foto vom Rechenweg (nur Aufgaben) – startet das Gespräch.
        Läuft ohne Batch-API, damit die Antwort sofort kommt; Kosten gehen ins Monatsbudget.
        """
        card = self.card(card_id)
        if not card or card["deleted_at"]:
            raise ValueError("Karte nicht gefunden.")
        _i, variant = cards.variant_for(card)
        s = self.settings
        image_tokens = 0
        reference = variant["back"] + (f"\n\nErgebnis: {variant['result']}" if variant.get("result") else "")
        if image:
            if card["kind"] != "aufgabe":
                raise ValueError("Fotos lassen sich nur bei Aufgaben prüfen.")
            image_b64, image_tokens = answercheck.prepare_image(image)
            params = answercheck.photo_request(
                model=s.answer_photo_model or s.answer_check_model, effort=s.answer_check_effort,
                max_tokens=s.answer_check_max_tokens, task=variant["front"], solution=variant["back"],
                result=variant.get("result", ""), image_b64=image_b64)
            note = f"Rechenweg geprüft (Karte {card_id})"
        else:
            msgs = answercheck.clean_history(history or [])
            params = answercheck.chat_request(
                model=s.answer_check_model, effort=s.answer_check_effort, max_tokens=s.answer_check_max_tokens,
                question=variant["front"], reference=reference, history=msgs,
                photo_context=msgs[0]["text"] == answercheck.PHOTO_PLACEHOLDER)
            note = (f"Antwort geprüft (Karte {card_id})" if len(msgs) == 1
                    else f"Antwort besprochen (Karte {card_id})")
        worst = pricing.worst_case_usd(params["model"], answercheck.estimate_tokens(params, image_tokens),
                                       params["max_tokens"], batch=False)
        left = self.budget_left_usd()
        if worst > left:
            raise BudgetError(f"Monatsbudget reicht nicht für die Prüfung ({left:.2f} USD verfügbar).")
        msg = self.client.with_options(timeout=90).messages.create(**params)
        u = msg.usage
        cost = pricing.cost_usd(msg.model if msg.model in pricing.PRICES else params["model"], u.input_tokens,
                                u.output_tokens, u.cache_creation_input_tokens or 0, u.cache_read_input_tokens or 0,
                                batch=False)
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO usage_log (job_id, model, input_tokens, output_tokens, cache_creation_tokens,"
                " cache_read_tokens, cost_usd, created_at, note) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                (msg.model, u.input_tokens, u.output_tokens, u.cache_creation_input_tokens or 0,
                 u.cache_read_input_tokens or 0, cost, now(), note))
        if msg.stop_reason == "refusal":
            raise ValueError("Claude hat die Prüfung abgelehnt.")
        if msg.stop_reason == "max_tokens":
            raise ValueError("Die Antwort wurde abgeschnitten (ANSWER_CHECK_MAX_TOKENS erhöhen).")
        text = "".join(b.text for b in msg.content if b.type == "text").strip()
        try:
            result = answercheck.parse(text)
        except (json.JSONDecodeError, ValueError) as e:
            raise ValueError(f"Antwort von Claude nicht lesbar: {e}") from e
        result["verlauf_text"] = answercheck.history_text(result)  # für die nächste Nachricht
        result["kosten_usd"] = cost
        return result

    # ---------- Karten aussortieren ----------

    MAX_CARDS_PER_CHECK = 400

    def _cards_to_check(self, module_id: int) -> list[int]:
        with self.db.connect() as conn:
            return [r["id"] for r in conn.execute(
                "SELECT id FROM cards WHERE module_id = ? AND suspended = 0 AND deleted_at IS NULL"
                " AND checked_at IS NULL ORDER BY id LIMIT ?", (module_id, self.MAX_CARDS_PER_CHECK))]

    def _latest_cardcheck_job(self, module_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT j.* FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE l.module_id = ? AND j.kind = 'cardcheck' ORDER BY j.id DESC LIMIT 1", (module_id,)).fetchone()
        return dict(row) if row else None

    def create_cardcheck_job(self, module_id: int, recheck: bool = False) -> int | None:
        """Prüft die noch nicht geprüften Karten des Moduls; `recheck` nimmt alle aktiven Karten erneut dazu."""
        latest = self._latest_cardcheck_job(module_id)
        if latest and latest["status"] in ("estimated", "blocked", "submitted"):
            return None  # läuft schon
        if recheck:
            with self.db.connect() as conn:
                conn.execute("UPDATE cards SET checked_at = NULL WHERE module_id = ? AND suspended = 0"
                             " AND deleted_at IS NULL AND kept = 0", (module_id,))
        ids = self._cards_to_check(module_id)
        if not ids:
            return None
        items = [self.card(i) for i in ids]
        with self.db.connect() as conn:
            module = conn.execute("SELECT name FROM modules WHERE id = ?", (module_id,)).fetchone()["name"]
        by_lecture: dict[int, list[dict]] = {}
        for h in self.module_hints(module_id):
            by_lecture.setdefault(h["lecture_id"], []).append(h)
        hint_text = "\n".join(f"{hs[0]['lecture_title']}:\n{hints.for_exam_prompt(hs)}" for hs in by_lecture.values())
        params = cardcheck.build_request(model=self.settings.model, effort=self.settings.cardcheck_effort,
                                         max_tokens=self.settings.cardcheck_max_tokens, module=module,
                                         cards=items, hints=hint_text)
        return self._insert_job(items[-1]["lecture_id"], "cardcheck", params, [], source_ids=ids)

    def ensure_cardcheck_jobs(self) -> None:
        """Prüft neue Karten einmal automatisch – sobald im Modul keine Notizen, Karten oder
        Prüfungshinweise mehr entstehen. Ein fehlgeschlagener Lauf wird nicht automatisch wiederholt."""
        with self.db.connect() as conn:
            modules = [r["module_id"] for r in conn.execute(
                "SELECT DISTINCT module_id FROM cards WHERE suspended = 0 AND deleted_at IS NULL AND checked_at IS NULL")]
            busy = {r["module_id"] for r in conn.execute(
                "SELECT DISTINCT l.module_id FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE j.kind IN ('notes', 'cards', 'hints', 'cardcheck')"
                " AND j.status IN ('estimated', 'blocked', 'submitted')")}
            blocked = [r["id"] for r in conn.execute("SELECT id FROM jobs WHERE kind = 'cardcheck' AND status = 'blocked'")]
        if self.settings.auto_submit:
            for job_id in blocked:
                try:
                    self.submit_job(job_id)
                except (BudgetError, ValueError, anthropic.APIError):
                    break
        for module_id in modules:
            if module_id in busy:
                continue
            latest = self._latest_cardcheck_job(module_id)
            if latest and latest["status"] == "failed" and \
                    json.loads(latest["source_ids"] or "[]") == self._cards_to_check(module_id):
                continue
            try:
                self.create_cardcheck_job(module_id)
            except anthropic.APIError as e:
                log.warning("Kartenprüfung für Modul %s nicht angelegt: %s", module_id, api_error_text(e))
                return

    def _store_cardcheck(self, job: dict, text: str) -> None:
        checked = json.loads(job["source_ids"] or "[]")
        flagged = cardcheck.parse(text, set(checked))
        with self.db.connect() as conn:
            # Nur Karten anfassen, die seitdem nicht von Hand geändert oder gelöscht wurden.
            for card_id, reason in flagged.items():
                conn.execute("UPDATE cards SET suspended = 1, archive_reason = ? WHERE id = ? AND suspended = 0"
                             " AND deleted_at IS NULL AND checked_at IS NULL", (reason, card_id))
            conn.executemany("UPDATE cards SET checked_at = ? WHERE id = ? AND checked_at IS NULL",
                             [(now(), i) for i in checked])
        self._set(job["id"], status="done", error=None)
        log.info("Kartenprüfung (Job %s): %d von %d Karten aussortiert", job["id"], len(flagged), len(checked))

    def cardcheck_status(self, module_id: int | None = None) -> dict:
        """Laufende Prüfungen und Zahl automatisch aussortierter Karten (für „Karten verwalten“)."""
        where, args = ("AND l.module_id = ?", [module_id]) if module_id else ("", [])
        cwhere = "AND module_id = ?" if module_id else ""
        with self.db.connect() as conn:
            running = conn.execute(
                "SELECT COUNT(*) AS c FROM jobs j JOIN lectures l ON l.id = j.lecture_id WHERE j.kind = 'cardcheck'"
                f" AND j.status IN ('estimated', 'blocked', 'submitted') {where}", args).fetchone()["c"]
            failed = conn.execute(
                "SELECT j.error FROM jobs j JOIN lectures l ON l.id = j.lecture_id WHERE j.kind = 'cardcheck'"
                f" {where} ORDER BY j.id DESC LIMIT 1", args).fetchone()
            sorted_out = conn.execute(
                "SELECT COUNT(*) AS c FROM cards WHERE archive_reason IS NOT NULL AND suspended = 1"
                f" AND archive_reason != ? AND deleted_at IS NULL {cwhere}",
                [self.OLD_VERSION_REASON, *args]).fetchone()["c"]
            unchecked = conn.execute(
                "SELECT COUNT(*) AS c FROM cards WHERE checked_at IS NULL AND suspended = 0"
                f" AND deleted_at IS NULL {cwhere}", args).fetchone()["c"]
        return {"running": running, "sorted_out": sorted_out, "unchecked": unchecked,
                "error": failed["error"] if failed else None}

    def delete_card(self, card_id: int) -> None:
        """Endgültig löschen: aus Lernen, Archiv und Listen entfernen; der Merker verhindert,
        dass die Karte bei einer neuen Fassung der Notizen wieder entsteht."""
        with self.db.connect() as conn:
            conn.execute("UPDATE cards SET deleted_at = ?, suspended = 0 WHERE id = ?", (now(), card_id))

    def list_cards(self, module_id: int | None = None, archived: bool = False) -> list[dict]:
        """Alle Karten (aktiv oder archiviert) für die Verwaltung, nach Modul und Vorlesung sortiert."""
        where, args = ["c.deleted_at IS NULL", "c.suspended = ?"], [int(archived)]
        if module_id:
            where.append("c.module_id = ?")
            args.append(module_id)
        with self.db.connect() as conn:
            ids = [r["id"] for r in conn.execute(
                "SELECT c.id FROM cards c JOIN lectures l ON l.id = c.lecture_id JOIN modules m ON m.id = c.module_id"
                f" WHERE {' AND '.join(where)} ORDER BY m.name, l.source_filename, c.id", args)]
        return [self.card(i) for i in ids]

    def learning_modules(self, today) -> list[dict]:
        """Übersicht je Modul: Karten, Aufgaben, fällig, neu, ausgesetzt."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT m.id, m.name,"
                " COALESCE(SUM(c.kind = 'karte' AND c.suspended = 0), 0) AS karten,"
                " COALESCE(SUM(c.kind = 'aufgabe' AND c.suspended = 0), 0) AS aufgaben,"
                " COALESCE(SUM(c.suspended = 0 AND c.last_reviewed IS NOT NULL AND c.due <= ?), 0) AS due,"
                " COALESCE(SUM(c.suspended = 0 AND c.last_reviewed IS NULL), 0) AS new,"
                " COALESCE(SUM(c.suspended), 0) AS suspended"
                " FROM modules m JOIN cards c ON c.module_id = m.id AND c.deleted_at IS NULL"
                " GROUP BY m.id ORDER BY m.name",
                (today.isoformat(),)).fetchall()
        return [dict(r) for r in rows]

    def cards_status(self, module_id: int) -> dict:
        with self.db.connect() as conn:
            total = conn.execute("SELECT COUNT(*) AS c FROM cards WHERE module_id = ? AND suspended = 0"
                                 " AND deleted_at IS NULL",
                                 (module_id,)).fetchone()["c"]
            running = conn.execute(
                "SELECT COUNT(*) AS c FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE l.module_id = ? AND j.kind = 'cards' AND j.status IN ('estimated', 'blocked', 'submitted')",
                (module_id,)).fetchone()["c"]
        return {"total": total, "pending": running}

    def archived_count(self, module_id: int | None = None) -> int:
        sql = "SELECT COUNT(*) AS c FROM cards WHERE suspended = 1 AND deleted_at IS NULL"
        args: list = []
        if module_id:
            sql += " AND module_id = ?"
            args.append(module_id)
        with self.db.connect() as conn:
            return conn.execute(sql, args).fetchone()["c"]

    # ---------- Concept Map ----------

    def _conceptmap_sources(self, module_id: int) -> list[list[int]]:
        """[[lecture_id, glossary_job_id], …] der Glossareinträge, aus denen die Map entsteht."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT g.lecture_id, MAX(g.job_id) AS job_id FROM glossary_entries g"
                " JOIN lectures l ON l.id = g.lecture_id WHERE g.module_id = ?"
                " GROUP BY g.lecture_id ORDER BY MIN(l.source_filename)", (module_id,)).fetchall()
        return [[r["lecture_id"], r["job_id"]] for r in rows]

    def latest_conceptmap_job(self, module_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT j.* FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE l.module_id = ? AND j.kind = 'conceptmap' ORDER BY j.id DESC LIMIT 1", (module_id,)).fetchone()
        return dict(row) if row else None

    def create_conceptmap_job(self, module_id: int) -> int | None:
        sources = self._conceptmap_sources(module_id)
        groups = self.module_glossary(module_id)
        if not sources or len(groups) < 2:
            return None
        with self.db.connect() as conn:
            module = conn.execute("SELECT name FROM modules WHERE id = ?", (module_id,)).fetchone()["name"]
        params = conceptmap.build_request(model=self.settings.model, effort=self.settings.conceptmap_effort,
                                          max_tokens=self.settings.conceptmap_max_tokens, module=module, groups=groups,
                                          max_terms=self.settings.conceptmap_max_terms)
        return self._insert_job(sources[-1][0], "conceptmap", params, [], source_ids=sources)

    def ensure_conceptmap_jobs(self) -> None:
        """Erstellt die Concept Map neu, sobald neue Glossareinträge da sind.

        Wartet wie die Klausurvorbereitung, solange im Modul noch Notizen oder Glossare
        entstehen, damit nicht für jede Vorlesung eines Stapels eine eigene Fassung entsteht.
        """
        with self.db.connect() as conn:
            modules = [r["id"] for r in conn.execute("SELECT id FROM modules")]
            busy = {r["module_id"] for r in conn.execute(
                "SELECT DISTINCT l.module_id FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE j.kind IN ('notes', 'glossary') AND j.status IN ('estimated', 'blocked', 'submitted')")}
        for module_id in modules:
            if module_id in busy:
                continue
            sources = self._conceptmap_sources(module_id)
            if not sources:
                continue
            latest = self.latest_conceptmap_job(module_id)
            if latest and json.loads(latest["source_ids"] or "[]") == sources \
                    and not self._conceptmap_retry_allowed(latest):
                if latest["status"] == "blocked" and self.settings.auto_submit:
                    try:
                        self.submit_job(latest["id"])
                    except (BudgetError, ValueError, anthropic.APIError):
                        pass
                continue
            try:
                self.create_conceptmap_job(module_id)
            except anthropic.APIError as e:
                log.warning("Concept Map für Modul %s nicht angelegt: %s", module_id, api_error_text(e))
                return

    def _conceptmap_retry_allowed(self, job: dict) -> bool:
        """Ein am Token-Deckel gescheiterter Versuch wird einmal wiederholt, sobald der Deckel höher ist.
        Andere Fehler werden nicht automatisch wiederholt (sonst entstünden laufend Kosten)."""
        if job["status"] != "failed" or "Token-Deckel" not in (job["error"] or ""):
            return False
        return json.loads(job["request_json"]).get("max_tokens", 0) < self.settings.conceptmap_max_tokens

    def _store_conceptmap(self, job: dict, text: str) -> None:
        with self.db.connect() as conn:
            module_id = conn.execute("SELECT module_id FROM lectures WHERE id = ?",
                                     (job["lecture_id"],)).fetchone()["module_id"]
            known = {r["norm"] for r in conn.execute("SELECT DISTINCT norm FROM glossary_entries WHERE module_id = ?",
                                                     (module_id,))}
        data, warnings = conceptmap.parse(text, known)
        self._set(job["id"], status="done", notes_md=json.dumps(data, ensure_ascii=False),
                  warnings_json=json.dumps(warnings), error=None)
        log.info("Concept Map (Job %s) fertig: %d Begriffe, %d Beziehungen",
                 job["id"], len(data["nodes"]), len(data["edges"]))

    def module_conceptmap(self, module_id: int) -> dict:
        """Neueste fertige Concept Map (für die Seite aufbereitet) und Status der neuesten Fassung."""
        latest = self.latest_conceptmap_job(module_id)
        with self.db.connect() as conn:
            done = conn.execute(
                "SELECT j.* FROM jobs j JOIN lectures l ON l.id = j.lecture_id WHERE l.module_id = ?"
                " AND j.kind = 'conceptmap' AND j.status = 'done' ORDER BY j.id DESC LIMIT 1", (module_id,)).fetchone()
            lectures = [dict(r) for r in conn.execute(
                "SELECT id, title FROM lectures WHERE module_id = ? ORDER BY source_filename", (module_id,))]
        result = {"latest": latest, "map": None, "warnings": [], "updated_at": None}
        if done and done["notes_md"]:
            result.update(map=conceptmap.view(json.loads(done["notes_md"]), self.module_glossary(module_id), lectures),
                          warnings=json.loads(done["warnings_json"] or "[]"), updated_at=done["updated_at"])
        return result

    # ---------- Klausurvorbereitung ----------

    def exam_lectures(self, module_id: int) -> list[dict]:
        """Vorlesungen des Moduls mit fertigen Notizen (jeweils die neueste Fassung), in Reihenfolge."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT l.id, l.title, l.duration_sec, l.segments_json, n.id AS notes_job_id, n.notes_md,"
                " (SELECT MAX(h.id) FROM jobs h WHERE h.kind = 'hints' AND h.source_job_id = n.id"
                "  AND h.status IN ('done', 'failed')) AS hints_job_id"
                " FROM lectures l JOIN jobs n ON n.lecture_id = l.id AND n.kind = 'notes'"
                "  AND n.id = (SELECT MAX(id) FROM jobs WHERE lecture_id = l.id AND kind = 'notes'"
                "              AND status = 'done' AND notes_md IS NOT NULL)"
                " WHERE l.module_id = ?"
                " ORDER BY l.source_filename",
                (module_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def latest_exam_job(self, module_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT j.* FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE l.module_id = ? AND j.kind = 'exam' ORDER BY j.id DESC LIMIT 1",
                (module_id,),
            ).fetchone()
        return dict(row) if row else None

    def create_exam_job(self, module_id: int) -> int | None:
        lectures = self.exam_lectures(module_id)
        if not lectures:
            return None
        with self.db.connect() as conn:
            module = conn.execute("SELECT name FROM modules WHERE id = ?", (module_id,)).fetchone()["name"]
        by_lecture: dict[int, list[dict]] = {}
        for h in self.module_hints(module_id):
            by_lecture.setdefault(h["lecture_id"], []).append(h)
        templates = self.practice_exam_templates(module_id)
        params = exam.build_request(
            model=self.settings.model, effort=self.settings.exam_effort,
            max_tokens=self.settings.exam_max_tokens, module=module,
            lectures=[{"title": l["title"], "notes": l["notes_md"], "segments": json.loads(l["segments_json"]),
                       "hints": hints.for_exam_prompt(by_lecture.get(l["id"], []))}
                      for l in lectures],
            altklausuren=[practice_exams.exam_summary(practice_exams.template_code(i), t["data"])
                          for i, t in enumerate(templates)],
        )
        return self._insert_job(lectures[-1]["id"], "exam", params, [],
                                source_ids=self._exam_sources(lectures, templates))

    @staticmethod
    def _exam_sources(lectures: list[dict], templates: list[dict]) -> list[list]:
        return ([[l["id"], l["notes_job_id"], l["hints_job_id"]] for l in lectures]
                + [["K", t["id"], t["job_id"]] for t in templates])

    def ensure_exam_jobs(self) -> None:
        """Erstellt die Klausurvorbereitung neu, sobald neue Notizen fertig sind.

        Wartet, solange im Modul noch Notizen entstehen (auch wenn sie auf Budget oder
        Freigabe warten), damit nicht für jede einzelne Vorlesung eines Stapels – etwa nach
        „Alle Notizen neu erstellen“ – eine eigene, kostenpflichtige Fassung entsteht.
        """
        with self.db.connect() as conn:
            modules = [r["id"] for r in conn.execute("SELECT id FROM modules")]
            busy = {r["module_id"] for r in conn.execute(
                "SELECT DISTINCT COALESCE(l.module_id, j.module_id) AS module_id FROM jobs j"
                " LEFT JOIN lectures l ON l.id = j.lecture_id"
                " WHERE j.kind IN ('notes', 'hints', 'pexam_read') AND j.status IN ('estimated', 'blocked', 'submitted')")}
        for module_id in modules:
            if module_id in busy:
                continue
            lectures = self.exam_lectures(module_id)
            if not lectures or any(l["hints_job_id"] is None for l in lectures):
                continue  # erst die Prüfungshinweise aller Vorlesungen abwarten
            sources = self._exam_sources(lectures, self.practice_exam_templates(module_id))
            latest = self.latest_exam_job(module_id)
            if latest and json.loads(latest["source_ids"] or "[]") == sources:
                if latest["status"] == "blocked" and self.settings.auto_submit:
                    try:
                        self.submit_job(latest["id"])
                    except (BudgetError, ValueError, anthropic.APIError):
                        pass
                continue
            try:
                self.create_exam_job(module_id)
            except anthropic.APIError as e:
                log.warning("Klausurvorbereitung für Modul %s nicht angelegt: %s", module_id, api_error_text(e))
                return

    def module_exam(self, module_id: int) -> dict:
        """Aktuelle Klausurvorbereitung (neueste fertige Fassung) und Status der neuesten Fassung."""
        latest = self.latest_exam_job(module_id)
        with self.db.connect() as conn:
            done = conn.execute(
                "SELECT j.* FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                " WHERE l.module_id = ? AND j.kind = 'exam' AND j.status = 'done' ORDER BY j.id DESC LIMIT 1",
                (module_id,),
            ).fetchone()
            lectures = []
            if done:
                for lecture_id in exam.source_lecture_ids(json.loads(done["source_ids"] or "[]")):
                    row = conn.execute("SELECT id, title FROM lectures WHERE id = ?", (lecture_id,)).fetchone()
                    lectures.append(dict(row) if row else {"id": None, "title": "(gelöscht)"})
        return {
            "markdown": done["notes_md"] if done else None,
            "warnings": json.loads(done["warnings_json"] or "[]") if done else [],
            "updated_at": done["updated_at"] if done else None,
            "lectures": lectures,
            "latest": latest,
        }

    # ---------- Probeklausuren ----------

    PRACTICE_KINDS = ("pexam_read", "pexam_new")

    def practice_exam_path(self, row: dict) -> Path:
        return self.settings.practice_exam_dir / str(row["module_id"]) / f"{row['sha256'][:12]}_{row['filename']}"

    def add_practice_exam(self, module_id: int, filename: str, tmp_path: Path) -> tuple[int, bool]:
        """Speichert eine alte Klausur (PDF) und legt den Auftrag zum Einlesen an. Rückgabe: (id, neu angelegt)."""
        data = tmp_path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        with self.db.connect() as conn:
            row = conn.execute("SELECT id FROM practice_exams WHERE module_id = ? AND origin = 'original'"
                               " AND sha256 = ?", (module_id, sha)).fetchone()
        if row:
            return row["id"], False
        try:
            page_count = len(PdfReader(str(tmp_path)).pages)
        except Exception as e:
            raise ValueError(f"„{filename}“ ist kein lesbares PDF.") from e
        if page_count > practice_exams.MAX_PAGES:
            raise ValueError(f"„{filename}“ hat {page_count} Seiten – mehr als {practice_exams.MAX_PAGES} "
                             "kann Claude in einem Auftrag nicht lesen. Bitte nur die Klausur hochladen.")
        name = Path(filename).name
        with self.db.connect() as conn:
            pe_id = conn.execute(
                "INSERT INTO practice_exams (module_id, origin, title, filename, sha256, page_count, created_at)"
                " VALUES (?, 'original', ?, ?, ?, ?, ?)",
                (module_id, Path(name).stem, name, sha, page_count, now())).lastrowid
        dest = self.practice_exam_path({"module_id": module_id, "sha256": sha, "filename": name})
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tmp_path, dest)
        try:
            self.create_practice_read_job(pe_id)
        except anthropic.APIError as e:
            # Datei bleibt gespeichert; „Neu einlesen“ in der Weboberfläche startet den Auftrag später.
            log.error("Probeklausur %s: Einlesen nicht angelegt: %s", pe_id, api_error_text(e))
        return pe_id, True

    def _practice_row(self, pe_id: int) -> dict:
        with self.db.connect() as conn:
            row = conn.execute("SELECT p.*, m.name AS module FROM practice_exams p JOIN modules m"
                               " ON m.id = p.module_id WHERE p.id = ?", (pe_id,)).fetchone()
        if not row:
            raise ValueError("Probeklausur nicht gefunden.")
        return dict(row)

    def create_practice_read_job(self, pe_id: int) -> int:
        row = self._practice_row(pe_id)
        params = practice_exams.build_read_request(
            model=self.settings.model, effort=self.settings.practice_exam_effort,
            max_tokens=self.settings.practice_exam_read_max_tokens, module=row["module"],
            filename=row["filename"], pdf_bytes=self.practice_exam_path(row).read_bytes())
        return self._insert_job(None, "pexam_read", params, [], source_ids={"probeklausur": pe_id},
                                module_id=row["module_id"])

    def _practice_jobs(self, pe_id: int, done: bool = False) -> dict | None:
        with self.db.connect() as conn:
            # Ohne request_json: beim Einlesen steckt darin das ganze PDF.
            row = conn.execute(
                "SELECT id, kind, status, error, cost_est_usd, notes_md, warnings_json, source_ids, updated_at"
                " FROM jobs WHERE kind IN ('pexam_read', 'pexam_new')"
                " AND json_extract(source_ids, '$.probeklausur') = ?"
                + (" AND status = 'done'" if done else "") + " ORDER BY id DESC LIMIT 1", (pe_id,)).fetchone()
        return dict(row) if row else None

    def practice_exam_templates(self, module_id: int) -> list[dict]:
        """Fertig eingelesene alte Klausuren des Moduls (Kürzel K1, K2, … in dieser Reihenfolge)."""
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT id, title FROM practice_exams WHERE module_id = ? AND origin = 'original'"
                " AND data_json IS NOT NULL ORDER BY id", (module_id,))]
        out = []
        for r in rows:
            job = self._practice_jobs(r["id"], done=True)
            with self.db.connect() as conn:
                data = conn.execute("SELECT data_json FROM practice_exams WHERE id = ?", (r["id"],)).fetchone()[0]
            out.append({**r, "data": json.loads(data), "job_id": job["id"] if job else None})
        return out

    def create_new_practice_exam(self, module_id: int, wish: str = "", weak_spots: bool = True) -> int:
        """Neue Probeklausur auf Abruf: legt sie an und startet den Auftrag. Rückgabe: ID der Probeklausur."""
        with self.db.connect() as conn:
            module = conn.execute("SELECT name FROM modules WHERE id = ?", (module_id,)).fetchone()
            if not module:
                raise ValueError("Modul nicht gefunden.")
            titles = {r["title"] for r in conn.execute(
                "SELECT title FROM practice_exams WHERE module_id = ? AND origin = 'erstellt'", (module_id,))}
        templates = self.practice_exam_templates(module_id)
        lectures = self.exam_lectures(module_id)
        if not templates and not lectures:
            raise ValueError("Für eine Probeklausur braucht es eine eingelesene alte Klausur oder fertige Notizen.")
        by_lecture: dict[int, list[dict]] = {}
        for h in self.module_hints(module_id):
            by_lecture.setdefault(h["lecture_id"], []).append(h)
        previous = [p for p in self.module_practice_exams(module_id)
                    if p["origin"] == "erstellt" and p["markdown"]]
        number = len(titles) + 1
        while practice_exams.new_title(number) in titles:
            number += 1
        title = practice_exams.new_title(number)
        params = practice_exams.build_new_request(
            model=self.settings.model, effort=self.settings.practice_exam_effort,
            max_tokens=self.settings.practice_exam_new_max_tokens, module=module["name"],
            templates=[t["data"] for t in templates],
            lectures=[{"title": l["title"], "notes": l["notes_md"],
                       "hints": hints.for_exam_prompt(by_lecture.get(l["id"], []))} for l in lectures],
            previous=previous, wish=wish, weak_spots=self.weak_spots(module_id) if weak_spots else None)
        with self.db.connect() as conn:
            pe_id = conn.execute(
                "INSERT INTO practice_exams (module_id, origin, title, wish, created_at)"
                " VALUES (?, 'erstellt', ?, ?, ?)", (module_id, title, wish.strip() or None, now())).lastrowid
        try:
            self._insert_job(None, "pexam_new", params, [], module_id=module_id, source_ids={
                "probeklausur": pe_id, "vorlesungen": [l["id"] for l in lectures],
                "vorlagen": [t["id"] for t in templates]})
        except anthropic.APIError:
            with self.db.connect() as conn:
                conn.execute("DELETE FROM practice_exams WHERE id = ?", (pe_id,))
            raise
        return pe_id

    def _store_practice_exam(self, job: dict, text: str) -> None:
        sources = json.loads(job["source_ids"] or "{}")
        try:
            row = self._practice_row(sources["probeklausur"])
        except ValueError:  # inzwischen gelöscht – Ergebnis trotzdem am Job ablegen
            self._set(job["id"], status="done", notes_md=text, warnings_json="[]", error=None)
            return
        if job["kind"] == "pexam_read":
            data = practice_exams.clean(json.loads(text))
            with self.db.connect() as conn:
                conn.execute("UPDATE practice_exams SET title = ?, data_json = ? WHERE id = ?",
                             (data["titel"] or row["title"], json.dumps(data, ensure_ascii=False), row["id"]))
            self._set(job["id"], status="done", notes_md=practice_exams.read_markdown(data),
                      warnings_json=json.dumps(practice_exams.read_warnings(data)), error=None)
            log.info("Probeklausur %s eingelesen: %d Aufgaben", row["id"], len(data["aufgaben"]))
        else:
            markdown = practice_exams.set_title(text, row["title"], row["module"])
            with self.db.connect() as conn:
                lectures = [dict(conn.execute("SELECT title, duration_sec FROM lectures WHERE id = ?",
                                              (lecture_id,)).fetchone() or {"title": "?", "duration_sec": 0})
                            for lecture_id in sources.get("vorlesungen", [])]
            self._set(job["id"], status="done", notes_md=markdown,
                      warnings_json=json.dumps(practice_exams.new_warnings(markdown, lectures)), error=None)
            log.info("%s für Modul %s fertig", row["title"], row["module"])
        for callback in self.on_practice_exam_done:
            try:
                callback(row, job)
            except Exception:
                log.exception("Rückruf nach fertiger Probeklausur fehlgeschlagen")

    def module_practice_exams(self, module_id: int) -> list[dict]:
        """Alle Probeklausuren des Moduls (neueste zuerst) mit Status des neuesten Auftrags und fertigem Inhalt."""
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM practice_exams WHERE module_id = ? ORDER BY id DESC", (module_id,))]
        for r in rows:
            r["latest"] = self._practice_jobs(r["id"])
            done = self._practice_jobs(r["id"], done=True)
            r["markdown"] = done["notes_md"] if done else None
            r["warnings"] = json.loads(done["warnings_json"] or "[]") if done else []
            r["updated_at"] = done["updated_at"] if done else None
            r["data"] = json.loads(r["data_json"]) if r["data_json"] else None
            r["lecture_ids"] = json.loads(done["source_ids"] or "{}").get("vorlesungen", []) if done else []
        return rows

    def practice_exam(self, pe_id: int) -> dict:
        row = self._practice_row(pe_id)
        return next(r for r in self.module_practice_exams(row["module_id"]) if r["id"] == pe_id) | {
            "module": row["module"]}

    def delete_practice_exam(self, pe_id: int) -> None:
        row = self._practice_row(pe_id)
        with self.db.connect() as conn:
            attempt_ids = [r["id"] for r in conn.execute(
                "SELECT id FROM practice_attempts WHERE practice_exam_id = ?", (pe_id,))]
        for attempt_id in attempt_ids:
            shutil.rmtree(self.settings.practice_photo_dir / str(attempt_id), ignore_errors=True)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM practice_exams WHERE id = ?", (pe_id,))
            # Noch nicht abgeschickte Aufträge braucht es nicht mehr.
            conn.execute("UPDATE jobs SET status = 'failed', error = 'Probeklausur gelöscht.'"
                             " WHERE kind IN ('pexam_read', 'pexam_new') AND status IN ('estimated', 'blocked')"
                             " AND json_extract(source_ids, '$.probeklausur') = ?", (pe_id,))
        if row["origin"] == "original":
            self.practice_exam_path(row).unlink(missing_ok=True)

    # ---------- Lernseite ----------

    def learnpage_exams(self, module_id: int) -> list[dict]:
        """Fertige Probeklausuren des Moduls als Grundlage: alte (K1, K2, …), dann neu erstellte (P1, P2, …)."""
        ready = [p for p in reversed(self.module_practice_exams(module_id)) if p["markdown"]]
        old = [p for p in ready if p["origin"] == "original" and p["data"]]
        new = [p for p in ready if p["origin"] == "erstellt"]
        return ([{**p, "code": practice_exams.template_code(i)} for i, p in enumerate(old)]
                + [{**p, "code": f"P{i + 1}"} for i, p in enumerate(new)])

    def create_learnpage_job(self, module_id: int, exam_ids: list[int], wish: str = "") -> int:
        with self.db.connect() as conn:
            module = conn.execute("SELECT name FROM modules WHERE id = ?", (module_id,)).fetchone()["name"]
        exams = [e for e in self.learnpage_exams(module_id) if e["id"] in exam_ids]
        if not exams:
            raise ValueError("Bitte mindestens eine fertige Probeklausur auswählen.")
        lectures = self.exam_lectures(module_id)
        by_lecture: dict[int, list[dict]] = {}
        for h in self.module_hints(module_id):
            by_lecture.setdefault(h["lecture_id"], []).append(h)
        params = learnpage.build_request(
            model=self.settings.model, effort=self.settings.learnpage_effort,
            max_tokens=self.settings.learnpage_max_tokens, module=module, exams=exams,
            lectures=[{"title": l["title"], "notes": l["notes_md"],
                       "hints": hints.for_exam_prompt(by_lecture.get(l["id"], []))} for l in lectures],
            weak_spots=self.weak_spots(module_id), wish=wish)
        return self._insert_job(None, "learnpage", params, [], module_id=module_id, source_ids={
            "klausuren": [{"id": e["id"], "code": e["code"], "title": e["title"]} for e in exams],
            "vorlesungen": [l["id"] for l in lectures], "wunsch": wish.strip()})

    def _store_learnpage(self, job: dict, text: str) -> None:
        sources = json.loads(job["source_ids"])
        warnings = exam.validate(text, self._lectures_by_id(sources["vorlesungen"]))
        if not learnpage.topics(text):
            warnings.insert(0, "Keine Themen erkannt – bitte neu erstellen.")
        self._set(job["id"], status="done", notes_md=text, warnings_json=json.dumps(warnings), error=None)
        log.info("Lernseite (Job %s) fertig", job["id"])
        for callback in self.on_learnpage_done:
            try:
                callback(job)
            except Exception:
                log.exception("Rückruf nach fertiger Lernseite fehlgeschlagen")

    def _lectures_by_id(self, lecture_ids: list[int]) -> list[dict]:
        """Vorlesungen in der gegebenen Reihenfolge; gelöschte bleiben als Platzhalter, damit V1, V2, … stimmen."""
        with self.db.connect() as conn:
            rows = [conn.execute("SELECT id, title, duration_sec FROM lectures WHERE id = ?", (i,)).fetchone()
                    for i in lecture_ids]
        return [dict(r) if r else {"id": None, "title": "(gelöscht)", "duration_sec": 0} for r in rows]

    def module_learnpages(self, module_id: int) -> dict:
        """Fertige Lernseiten des Moduls (neueste zuerst) und der neueste Auftrag."""
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT id, status, error, cost_est_usd, notes_md, warnings_json, source_ids, updated_at FROM jobs"
                " WHERE module_id = ? AND kind = 'learnpage' ORDER BY id DESC", (module_id,))]
        for r in rows:
            r["sources"] = json.loads(r["source_ids"])
            r["warnings"] = json.loads(r["warnings_json"] or "[]")
        return {"pages": [r for r in rows if r["status"] == "done"], "latest": rows[0] if rows else None}

    # ---------- Probeklausuren bearbeiten und korrigieren ----------

    MAX_PHOTOS_PER_TASK = 8
    MAX_ANSWER_CHARS = 20000
    GRADE_WORKERS = 4  # so viele Aufgaben werden beim Abgeben gleichzeitig korrigiert
    PHOTO_NAME_RE = re.compile(r"^\d+-[0-9a-f]{12}\.jpg$")

    def practice_tasks(self, pe_id: int) -> list[dict]:
        return practice_exams.split_tasks(self.practice_exam(pe_id)["markdown"] or "")

    def _attempt_row(self, attempt_id: int) -> dict:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM practice_attempts WHERE id = ?", (attempt_id,)).fetchone()
        if not row:
            raise ValueError("Versuch nicht gefunden.")
        return dict(row)

    def open_attempt(self, pe_id: int) -> dict | None:
        """Der noch nicht abgegebene Versuch einer Probeklausur (es gibt höchstens einen)."""
        with self.db.connect() as conn:
            row = conn.execute("SELECT id FROM practice_attempts WHERE practice_exam_id = ? AND status != 'abgegeben'"
                               " ORDER BY id DESC LIMIT 1", (pe_id,)).fetchone()
        return self.attempt(row["id"]) if row else None

    def start_attempt(self, pe_id: int, timer_min: int | None = None) -> dict:
        """Offenen Versuch holen bzw. anlegen; mit timer_min startet der Countdown (0 = Stoppuhr)."""
        if not self.practice_exam(pe_id)["markdown"]:
            raise ValueError("Die Probeklausur ist noch nicht fertig.")
        att = self.open_attempt(pe_id)
        with self.db.connect() as conn:
            if not att:
                attempt_id = conn.execute("INSERT INTO practice_attempts (practice_exam_id, status, created_at)"
                                          " VALUES (?, 'offen', ?)", (pe_id, now())).lastrowid
            else:
                attempt_id = att["id"]
            if timer_min is not None:
                conn.execute("UPDATE practice_attempts SET timer_start = ?, timer_min = ? WHERE id = ?"
                             " AND timer_start IS NULL AND status = 'offen'", (now(), max(0, timer_min), attempt_id))
        return self.attempt(attempt_id)

    @staticmethod
    def _fingerprint(text: str, photos: list[str]) -> str:
        return hashlib.sha256(json.dumps([text.strip(), photos]).encode()).hexdigest()[:16]

    def attempt(self, attempt_id: int) -> dict:
        """Versuch mit Antworten je Aufgabe (text, photos, result, checked) und Punktestand."""
        att = self._attempt_row(attempt_id)
        tasks = self.practice_tasks(att["practice_exam_id"])
        with self.db.connect() as conn:
            rows = {r["task_index"]: dict(r) for r in conn.execute(
                "SELECT * FROM practice_answers WHERE attempt_id = ?", (attempt_id,))}
        answers = {}
        for t in tasks:
            r = rows.get(t["index"]) or {"text": "", "photos_json": "[]", "result_json": None, "result_for": None}
            photos = json.loads(r["photos_json"])
            result = json.loads(r["result_json"]) if r["result_json"] else None
            answers[t["index"]] = {"text": r["text"], "photos": photos, "result": result,
                                   "checked": bool(result) and r["result_for"] == self._fingerprint(r["text"], photos)}
        graded = [a["result"] for a in answers.values() if a["result"]]
        total = sum(practice_exams.max_points(t) for t in tasks)
        points = sum(g["punkte"] for g in graded)
        return {**att, "answers": answers, "tasks": tasks, "points": points, "max_points": total,
                "percent": round(100 * points / total) if total else 0, "graded": len(graded),
                "editable": att["status"] in ("offen", "fehler")}

    def attempts_of(self, pe_id: int) -> list[dict]:
        with self.db.connect() as conn:
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM practice_attempts WHERE practice_exam_id = ? ORDER BY id", (pe_id,))]
        return [self.attempt(i) for i in ids]

    def _editable_attempt(self, attempt_id: int, task_index: int) -> dict:
        att = self._attempt_row(attempt_id)
        if att["status"] == "korrektur":
            raise ValueError("Der Versuch wird gerade korrigiert.")
        if att["status"] == "abgegeben":
            raise ValueError("Dieser Versuch ist schon abgegeben – für einen neuen auf „Neuer Versuch“ tippen.")
        tasks = self.practice_tasks(att["practice_exam_id"])
        if not 0 <= task_index < len(tasks):
            raise ValueError("Aufgabe nicht gefunden.")
        return {**att, "task": tasks[task_index]}

    def save_answer(self, attempt_id: int, task_index: int, text: str) -> None:
        self._editable_attempt(attempt_id, task_index)
        if len(text) > self.MAX_ANSWER_CHARS:
            raise ValueError(f"Die Antwort ist zu lang (höchstens {self.MAX_ANSWER_CHARS} Zeichen).")
        with self.db.connect() as conn:
            conn.execute("INSERT INTO practice_answers (attempt_id, task_index, text, updated_at) VALUES (?, ?, ?, ?)"
                         " ON CONFLICT (attempt_id, task_index) DO UPDATE SET text = excluded.text,"
                         " updated_at = excluded.updated_at", (attempt_id, task_index, text, now()))

    def photo_path(self, attempt_id: int, name: str) -> Path:
        if not self.PHOTO_NAME_RE.match(name):
            raise ValueError("Unbekanntes Foto.")
        return self.settings.practice_photo_dir / str(attempt_id) / name

    def _photos(self, attempt_id: int, task_index: int) -> list[str]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT photos_json FROM practice_answers WHERE attempt_id = ? AND task_index = ?",
                               (attempt_id, task_index)).fetchone()
        return json.loads(row["photos_json"]) if row else []

    def _set_photos(self, attempt_id: int, task_index: int, photos: list[str]) -> None:
        with self.db.connect() as conn:
            conn.execute("INSERT INTO practice_answers (attempt_id, task_index, photos_json, updated_at)"
                         " VALUES (?, ?, ?, ?) ON CONFLICT (attempt_id, task_index) DO UPDATE SET"
                         " photos_json = excluded.photos_json, updated_at = excluded.updated_at",
                         (attempt_id, task_index, json.dumps(photos), now()))

    def add_answer_photo(self, attempt_id: int, task_index: int, image: str) -> str:
        """Foto eines handschriftlichen Lösungsblatts (Data-URL) speichern. Rückgabe: Dateiname."""
        self._editable_attempt(attempt_id, task_index)
        image_b64, _tokens = answercheck.prepare_image(image)
        with self._photo_lock:
            photos = self._photos(attempt_id, task_index)
            if len(photos) >= self.MAX_PHOTOS_PER_TASK:
                raise ValueError(f"Höchstens {self.MAX_PHOTOS_PER_TASK} Fotos pro Aufgabe.")
            name = f"{task_index}-{uuid.uuid4().hex[:12]}.jpg"
            path = self.photo_path(attempt_id, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(image_b64))
            self._set_photos(attempt_id, task_index, photos + [name])
        return name

    def remove_answer_photo(self, attempt_id: int, task_index: int, name: str) -> None:
        self._editable_attempt(attempt_id, task_index)
        with self._photo_lock:
            photos = self._photos(attempt_id, task_index)
            if name in photos:
                self._set_photos(attempt_id, task_index, [p for p in photos if p != name])
                self.photo_path(attempt_id, name).unlink(missing_ok=True)

    def _instant_call(self, params: dict, note: str, image_tokens: int = 0, check_budget: bool = True) -> str:
        """Sofort-Aufruf ohne Batch-API: Budget prüfen, Kosten verbuchen, Text der Antwort zurückgeben."""
        if check_budget:
            worst = pricing.worst_case_usd(params["model"], answercheck.estimate_tokens(params, image_tokens),
                                           params["max_tokens"], batch=False)
            left = self.budget_left_usd()
            if worst > left:
                raise BudgetError(f"Monatsbudget reicht nicht für die Korrektur ({left:.2f} USD verfügbar).")
        msg = self.client.with_options(timeout=180).messages.create(**params)
        u = msg.usage
        cost = pricing.cost_usd(msg.model if msg.model in pricing.PRICES else params["model"], u.input_tokens,
                                u.output_tokens, u.cache_creation_input_tokens or 0, u.cache_read_input_tokens or 0,
                                batch=False)
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO usage_log (job_id, model, input_tokens, output_tokens, cache_creation_tokens,"
                " cache_read_tokens, cost_usd, created_at, note) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                (msg.model, u.input_tokens, u.output_tokens, u.cache_creation_input_tokens or 0,
                 u.cache_read_input_tokens or 0, cost, now(), note))
        if msg.stop_reason == "refusal":
            raise ValueError("Claude hat die Korrektur abgelehnt.")
        if msg.stop_reason == "max_tokens":
            raise ValueError("Die Korrektur wurde abgeschnitten (PROBEKLAUSUR_KORREKTUR_MAX_TOKENS erhöhen).")
        return "".join(b.text for b in msg.content if b.type == "text").strip()

    def _grade_params(self, attempt_id: int, task: dict, text: str, photos: list[str]) -> tuple[dict, int]:
        images = [base64.standard_b64encode(self.photo_path(attempt_id, n).read_bytes()).decode("ascii")
                  for n in photos if self.photo_path(attempt_id, n).exists()]
        s = self.settings
        params = practice_exams.grade_request(
            model=s.practice_grade_model, effort=s.practice_grade_effort, max_tokens=s.practice_grade_max_tokens,
            task=task, answer=text, images_b64=images)
        return params, 1600 * len(images)  # Bild-Tokens grob (Fotos sind auf 1568 px verkleinert)

    def _grade_and_store(self, attempt_id: int, task: dict, check_budget: bool = True) -> dict:
        with self.db.connect() as conn:
            row = conn.execute("SELECT text, photos_json FROM practice_answers WHERE attempt_id = ? AND task_index = ?",
                               (attempt_id, task["index"])).fetchone()
        text, photos = (row["text"], json.loads(row["photos_json"])) if row else ("", [])
        if not text.strip() and not photos:
            result = practice_exams.empty_grade(task)
        else:
            params, image_tokens = self._grade_params(attempt_id, task, text, photos)
            raw = self._instant_call(params, f"Probeklausur korrigiert (Versuch {attempt_id}, {task['heading'][:40]})",
                                     image_tokens, check_budget)
            try:
                result = practice_exams.parse_grade(raw, task)
            except (json.JSONDecodeError, ValueError, TypeError) as e:
                raise ValueError(f"Korrektur von Claude nicht lesbar: {e}") from e
        result["aufgabe"] = task["heading"]
        with self.db.connect() as conn:
            conn.execute("INSERT INTO practice_answers (attempt_id, task_index, result_json, result_for, updated_at)"
                         " VALUES (?, ?, ?, ?, ?) ON CONFLICT (attempt_id, task_index) DO UPDATE SET"
                         " result_json = excluded.result_json, result_for = excluded.result_for",
                         (attempt_id, task["index"], json.dumps(result, ensure_ascii=False),
                          self._fingerprint(text, photos), now()))
        return result

    def check_task(self, attempt_id: int, task_index: int) -> dict:
        """„Jetzt prüfen“: eine Aufgabe sofort korrigieren (zählt beim Abgeben mit, solange die Antwort gleich bleibt)."""
        att = self._editable_attempt(attempt_id, task_index)
        return self._grade_and_store(attempt_id, att["task"])

    def submit_attempt(self, attempt_id: int) -> list[dict]:
        """Abgeben: markiert den Versuch und gibt die noch zu korrigierenden Aufgaben zurück.

        Die Korrektur selbst (grade_attempt) läuft danach im Hintergrund. Vorab wird geprüft, ob die
        Höchstkosten aller nötigen Korrekturen ins Monatsbudget passen.
        """
        att = self.attempt(attempt_id)
        if not att["editable"]:
            raise ValueError("Dieser Versuch ist schon abgegeben." if att["status"] == "abgegeben"
                             else "Der Versuch wird gerade korrigiert.")
        todo = [t for t in att["tasks"] if not att["answers"][t["index"]]["checked"]]
        worst = 0.0
        for t in todo:
            a = att["answers"][t["index"]]
            if a["text"].strip() or a["photos"]:
                params, image_tokens = self._grade_params(attempt_id, t, a["text"], a["photos"])
                worst += pricing.worst_case_usd(params["model"], answercheck.estimate_tokens(params, image_tokens),
                                                params["max_tokens"], batch=False)
        left = self.budget_left_usd()
        if worst > left:
            raise BudgetError(f"Monatsbudget reicht nicht für die Korrektur (bis {worst:.2f} USD, "
                              f"verfügbar {left:.2f} USD).")
        with self.db.connect() as conn:
            conn.execute("UPDATE practice_attempts SET status = 'korrektur', error = NULL WHERE id = ?", (attempt_id,))
        return todo

    def grade_attempt(self, attempt_id: int, todo: list[dict]) -> None:
        """Korrigiert die übrigen Aufgaben parallel; danach ist der Versuch abgegeben (oder „fehler“)."""
        errors = []

        def grade(task):
            try:
                self._grade_and_store(attempt_id, task, check_budget=False)
            except (ValueError, anthropic.APIError, OSError) as e:
                errors.append(f"{task['heading']}: {api_error_text(e) if isinstance(e, anthropic.APIError) else e}")

        with ThreadPoolExecutor(max_workers=self.GRADE_WORKERS) as pool:
            list(pool.map(grade, todo))
        with self.db.connect() as conn:
            if errors:
                conn.execute("UPDATE practice_attempts SET status = 'fehler', error = ? WHERE id = ?",
                             ("Korrektur unvollständig – „Abgeben“ versucht die fehlenden Aufgaben erneut. "
                              + " · ".join(errors[:3]), attempt_id))
            else:
                conn.execute("UPDATE practice_attempts SET status = 'abgegeben', submitted_at = ?, error = NULL"
                             " WHERE id = ?", (now(), attempt_id))
        log.info("Versuch %s korrigiert (%d Aufgaben, %d Fehler)", attempt_id, len(todo), len(errors))

    def discuss_task(self, attempt_id: int, task_index: int, history: list) -> dict:
        """Über die Korrektur einer Aufgabe sprechen; passt die Punkte an, wenn Claude zustimmt."""
        att = self.attempt(attempt_id)
        if not 0 <= task_index < len(att["tasks"]):
            raise ValueError("Aufgabe nicht gefunden.")
        task, answer = att["tasks"][task_index], att["answers"][task_index]
        if not answer["result"]:
            raise ValueError("Diese Aufgabe ist noch nicht korrigiert.")
        msgs = answercheck.clean_history(history)
        s = self.settings
        params = practice_exams.discuss_request(
            model=s.practice_grade_model, effort=s.practice_grade_effort, max_tokens=s.practice_grade_max_tokens,
            task=task, answer=answer["text"], grade=answer["result"], history=msgs)
        raw = self._instant_call(params, f"Korrektur besprochen (Versuch {attempt_id})")
        try:
            data = json.loads(raw)
            punkte = min(max(float(data["punkte"]), 0.0), answer["result"]["max_punkte"])
            bewertung = data["bewertung"] if data["bewertung"] in practice_exams.GRADES else answer["result"]["bewertung"]
            reply = str(data["antwort"]).strip()
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
            raise ValueError(f"Antwort von Claude nicht lesbar: {e}") from e
        result = answer["result"]
        changed = punkte != result["punkte"] or bewertung != result["bewertung"]
        if changed:
            result = {**result, "punkte": punkte, "bewertung": bewertung, "angepasst": True}
            with self.db.connect() as conn:
                conn.execute("UPDATE practice_answers SET result_json = ? WHERE attempt_id = ? AND task_index = ?",
                             (json.dumps(result, ensure_ascii=False), attempt_id, task_index))
        return {"antwort": reply, "punkte": punkte, "max_punkte": result["max_punkte"], "bewertung": bewertung,
                "geaendert": changed}

    def delete_attempt(self, attempt_id: int) -> int:
        att = self._attempt_row(attempt_id)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM practice_attempts WHERE id = ?", (attempt_id,))
        shutil.rmtree(self.settings.practice_photo_dir / str(attempt_id), ignore_errors=True)
        return att["practice_exam_id"]

    def weak_spots(self, module_id: int, limit: int = 15) -> list[str]:
        """Aufgaben aus abgegebenen Versuchen mit weniger als 60 % der Punkte (neueste zuerst)."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT a.result_json FROM practice_answers a JOIN practice_attempts t ON t.id = a.attempt_id"
                " JOIN practice_exams p ON p.id = t.practice_exam_id"
                " WHERE p.module_id = ? AND t.status = 'abgegeben' AND a.result_json IS NOT NULL"
                " ORDER BY t.submitted_at DESC, a.task_index", (module_id,)).fetchall()
        spots = []
        for r in rows:
            g = json.loads(r["result_json"])
            if g["bewertung"] != "leer" and g["max_punkte"] and g["punkte"] / g["max_punkte"] < 0.6:
                spots.append(practice_exams.weak_spot_text(g.get("aufgabe", "Aufgabe"), g))
        return spots[:limit]

    def submit_job(self, job_id: int) -> None:
        # Budgetprüfung und Abschicken nicht parallel, sonst könnten zwei Jobs dasselbe Restbudget nutzen.
        with self._submit_lock:
            self._submit_job(job_id)

    def _submit_job(self, job_id: int) -> None:
        with self.db.connect() as conn:
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            raise ValueError("Job nicht gefunden.")
        if job["status"] not in ("estimated", "blocked"):
            raise ValueError(f"Job ist bereits im Status {job['status']}.")
        left = self.budget_left_usd()
        if job["cost_est_usd"] > left:
            self._set(job_id, status="blocked", error=(
                f"Monatsbudget reicht nicht: Job bis {job['cost_est_usd']:.2f} USD,"
                f" verfügbar {left:.2f} USD."))
            raise BudgetError(f"Budget reicht nicht ({left:.2f} USD verfügbar).")
        params = json.loads(job["request_json"])
        batch = self.client.messages.batches.create(
            requests=[Request(custom_id=f"job-{job_id}", params=MessageCreateParamsNonStreaming(**params))]
        )
        self._set(job_id, status="submitted", batch_id=batch.id, error=None)
        log.info("Job %s abgeschickt (Batch %s)", job_id, batch.id)

    def poll_jobs(self) -> None:
        """Fragt laufende Batches ab und speichert fertige Notizen samt tatsächlichen Kosten."""
        with self.db.connect() as conn:
            jobs = conn.execute("SELECT * FROM jobs WHERE status = 'submitted'").fetchall()
        for job in jobs:
            try:
                batch = self.client.messages.batches.retrieve(job["batch_id"])
                if batch.processing_status != "ended":
                    continue
                found = False
                for result in self.client.messages.batches.results(job["batch_id"]):
                    if result.custom_id == f"job-{job['id']}":
                        found = True
                        self._store_result(dict(job), result.result)
                if not found:
                    self._set(job["id"], status="failed", error="Batch beendet, aber kein Ergebnis gefunden.")
            except anthropic.APIConnectionError as e:
                log.warning("Keine Verbindung zu Anthropic: %s", e)
                return
            except anthropic.APIStatusError as e:
                log.error("Fehler beim Abfragen von Job %s: %s", job["id"], api_error_text(e))

    def _store_result(self, job: dict, result) -> None:
        if result.type != "succeeded":
            detail = getattr(getattr(result, "error", None), "error", None)
            self._set(job["id"], status="failed", error=f"Batch-Ergebnis: {result.type} {detail or ''}".strip())
            return
        msg = result.message
        u = msg.usage
        cost = pricing.cost_usd(
            job["model"], u.input_tokens, u.output_tokens,
            u.cache_creation_input_tokens or 0, u.cache_read_input_tokens or 0,
        )
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO usage_log (job_id, model, input_tokens, output_tokens,"
                " cache_creation_tokens, cache_read_tokens, cost_usd, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (job["id"], msg.model, u.input_tokens, u.output_tokens,
                 u.cache_creation_input_tokens or 0, u.cache_read_input_tokens or 0, cost, now()),
            )
        if msg.stop_reason == "refusal":
            self._set(job["id"], status="failed", error="Claude hat die Anfrage abgelehnt (refusal).")
            return
        text = "".join(b.text for b in msg.content if b.type == "text").strip()
        retry_id = None
        if msg.stop_reason == "max_tokens" and job["kind"] in self.RETRY_KINDS:
            retry_id = self._retry_truncated(job)
            if retry_id and job["kind"] != "exam":
                return  # Exam: die abgeschnittene Fassung bleibt sichtbar, bis der neue Versuch fertig ist
        if job["kind"] == "glossary":
            if msg.stop_reason == "max_tokens":
                self._set(job["id"], status="failed",
                          error="Glossar beim Token-Deckel abgeschnitten (GLOSSARY_MAX_TOKENS erhöhen).")
                return
            try:
                self._store_glossary(job, text)
            except (json.JSONDecodeError, AttributeError) as e:
                self._set(job["id"], status="failed", error=f"Glossar-Antwort nicht lesbar: {e}")
            return
        if job["kind"] == "hints":
            if msg.stop_reason == "max_tokens":
                self._set(job["id"], status="failed",
                          error="Prüfungshinweise beim Token-Deckel abgeschnitten (HINTS_MAX_TOKENS erhöhen).")
                return
            try:
                self._store_hints(job, text)
            except (json.JSONDecodeError, AttributeError) as e:
                self._set(job["id"], status="failed", error=f"Antwort nicht lesbar: {e}")
            return
        if job["kind"] == "conceptmap":
            if msg.stop_reason == "max_tokens":
                self._set(job["id"], status="failed",
                          error="Concept Map beim Token-Deckel abgeschnitten (CONCEPTMAP_MAX_TOKENS erhöhen).")
                return
            try:
                self._store_conceptmap(job, text)
            except (json.JSONDecodeError, AttributeError, TypeError) as e:
                self._set(job["id"], status="failed", error=f"Antwort nicht lesbar: {e}")
            return
        if job["kind"] == "cardcheck":
            if msg.stop_reason == "max_tokens":
                self._set(job["id"], status="failed",
                          error="Kartenprüfung beim Token-Deckel abgeschnitten (CARDCHECK_MAX_TOKENS erhöhen).")
                return
            try:
                self._store_cardcheck(job, text)
            except (json.JSONDecodeError, AttributeError, TypeError) as e:
                self._set(job["id"], status="failed", error=f"Antwort nicht lesbar: {e}")
            return
        if job["kind"] == "cards":
            if msg.stop_reason == "max_tokens":
                self._set(job["id"], status="failed",
                          error="Karteikarten beim Token-Deckel abgeschnitten (CARDS_MAX_TOKENS erhöhen).")
                return
            try:
                self._store_cards(job, text)
            except (json.JSONDecodeError, AttributeError) as e:
                self._set(job["id"], status="failed", error=f"Antwort nicht lesbar: {e}")
            return
        if job["kind"] in ("pexam_read", "pexam_new"):
            if msg.stop_reason == "max_tokens":
                if not retry_id:
                    self._set(job["id"], status="failed", error="Probeklausur beim Token-Deckel abgeschnitten "
                              "(PROBEKLAUSUR_EINLESEN_MAX_TOKENS bzw. PROBEKLAUSUR_NEU_MAX_TOKENS erhöhen).")
                return
            try:
                self._store_practice_exam(job, text)
            except (json.JSONDecodeError, AttributeError, TypeError, KeyError) as e:
                self._set(job["id"], status="failed", error=f"Antwort nicht lesbar: {e}")
            return
        if job["kind"] == "learnpage":
            if msg.stop_reason == "max_tokens":
                if not retry_id:
                    self._set(job["id"], status="failed",
                              error="Lernseite beim Token-Deckel abgeschnitten (LERNSEITE_MAX_TOKENS erhöhen).")
                return
            self._store_learnpage(job, text)
            return
        if job["kind"] == "exam":
            sources = json.loads(job["source_ids"] or "[]")
            with self.db.connect() as conn:
                lectures = [dict(conn.execute("SELECT title, duration_sec FROM lectures WHERE id = ?",
                                              (lecture_id,)).fetchone() or {"title": "?", "duration_sec": 0})
                            for lecture_id in exam.source_lecture_ids(sources)]
            warnings = exam.validate(text, lectures)
            if msg.stop_reason == "max_tokens":
                warnings.insert(0, "Antwort wurde beim Token-Deckel abgeschnitten – wird automatisch mit höherem Deckel "
                                   "neu erstellt." if retry_id else
                                   "Antwort wurde beim Token-Deckel abgeschnitten (EXAM_MAX_TOKENS erhöhen).")
            self._set(job["id"], status="done", notes_md=text, warnings_json=json.dumps(warnings), error=None)
            log.info("Klausurvorbereitung (Job %s) fertig, %.3f USD", job["id"], cost)
            return
        notes = text
        with self.db.connect() as conn:
            duration = conn.execute(
                "SELECT duration_sec FROM lectures WHERE id = ?", (job["lecture_id"],)
            ).fetchone()["duration_sec"]
        known = {tuple(p) for p in json.loads(job["pages_json"])}
        warnings = validate_citations(notes, duration, known)
        if msg.stop_reason == "max_tokens":
            warnings.insert(0, "Antwort wurde beim Token-Deckel abgeschnitten (MAX_OUTPUT_TOKENS erhöhen).")
        self._set(job["id"], status="done", notes_md=notes, warnings_json=json.dumps(warnings), error=None)
        log.info("Job %s fertig, %.3f USD", job["id"], cost)
        for callback in self.on_notes_done:
            try:
                callback(job)
            except Exception:
                log.exception("Rückruf nach fertigen Notizen fehlgeschlagen")
        # Das Glossar dieser Fassung legt der Hintergrund-Worker an (ensure_glossary_jobs).

    # Bei diesen Arten wird eine am Token-Deckel abgeschnittene Antwort automatisch mit doppeltem Deckel
    # wiederholt. Notizen nicht: eine neue Fassung zöge Glossar, Karten und Hinweise mit sich.
    RETRY_KINDS = ("glossary", "hints", "cards", "cardcheck", "conceptmap", "exam", "pexam_read", "pexam_new",
                   "learnpage")

    def _retry_truncated(self, job: dict) -> int | None:
        """Neuer Versuch desselben Auftrags mit doppeltem Deckel (bis zur Modellgrenze).

        Quellen (source_job_id, source_ids) werden übernommen – so legen die ensure_*-Schritte keinen
        zusätzlichen Auftrag an. Das Monatsbudget gilt wie immer (Höchstkosten vorab).
        """
        params = json.loads(job["request_json"])
        old = int(params.get("max_tokens", 0))
        new = min(old * 2, pricing.MAX_OUTPUT_TOKENS)
        if new <= old:
            log.warning("Job %s auch mit %d Tokens abgeschnitten – keine weitere Wiederholung", job["id"], old)
            return None
        params["max_tokens"] = new
        try:
            retry_id = self._insert_job(job["lecture_id"], job["kind"], params, json.loads(job["pages_json"]),
                                        source_job_id=job["source_job_id"],
                                        source_ids=json.loads(job["source_ids"]) if job["source_ids"] else None,
                                        module_id=job.get("module_id"))
        except anthropic.APIError as e:
            log.error("Wiederholung von Job %s nicht angelegt: %s", job["id"], api_error_text(e))
            return None
        note = (f"Beim Token-Deckel ({old:,} Tokens) abgeschnitten – automatisch neu mit {new:,} Tokens "
                f"(Job #{retry_id}).").replace(",", ".")
        if job["status"] == "done":
            self._set(job["id"], error=note)
        else:
            self._set(job["id"], status="failed", error=note)
        log.info("Job %s (%s) abgeschnitten, neuer Versuch #%s mit %d Tokens", job["id"], job["kind"], retry_id, new)
        return retry_id

    def retry_truncated_jobs(self) -> None:
        """Holt früher abgeschnittene Aufträge nach (z. B. vor diesem Update), jeweils nur den neuesten
        seiner Art und Quelle. Eine Klausurvorbereitung, die abgeschnitten als fertig gilt, zählt mit."""
        kinds = ", ".join(f"'{k}'" for k in self.RETRY_KINDS)
        module_kinds = ", ".join(f"'{k}'" for k in self.MODULE_JOB_KINDS)
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT j.* FROM jobs j JOIN lectures l ON l.id = j.lecture_id"
                f" WHERE j.kind IN ({kinds}) AND ("
                "   (j.status = 'failed' AND j.error LIKE '%Token-Deckel%' AND j.error NOT LIKE '%automatisch neu%')"
                "   OR (j.kind = 'exam' AND j.status = 'done' AND j.warnings_json LIKE '%Token-Deckel abgeschnitten (%'"
                "       AND j.error IS NULL))"
                " AND NOT EXISTS (SELECT 1 FROM jobs n JOIN lectures nl ON nl.id = n.lecture_id"
                "   WHERE n.kind = j.kind AND n.id > j.id"
                f"   AND (n.lecture_id = j.lecture_id OR (j.kind IN ({module_kinds}) AND nl.module_id = l.module_id)))"
                " ORDER BY j.id")]
        for job in rows:
            self._retry_truncated(job)

    def _set(self, job_id: int, **fields) -> None:
        fields["updated_at"] = now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.db.connect() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))
