"""Web-App (FastAPI): Oberfläche für Module/Notizen und API für den Mac-Watcher."""

import json
import logging
import re
import secrets
import tempfile
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, urlencode

import anthropic
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import (answercheck, cards, conceptmap, demo, exam, glossary, hints, learnpage, ordering, practice_exams, push, search,
               slides, speech)
from .config import settings
from .db import Database
from .render import render_inline, render_notes, strip_title, with_toc
from .service import BudgetError, Service, api_error_text
from .transcript import fmt_ts

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("vorlesung")

service = Service(settings, Database(settings.db_path))
pusher = push.Push(service.db, settings.data_dir, settings.push_contact)


def _notify_notes_done(job: dict) -> None:
    """Mitteilung „Notizen fertig“ – im Hintergrund, damit das Abholen der Ergebnisse nicht wartet."""
    if settings.demo_mode or not pusher.count():
        return
    with service.db.connect() as conn:
        lec = conn.execute("SELECT l.id, l.title, l.module_id, m.name FROM lectures l JOIN modules m"
                           " ON m.id = l.module_id WHERE l.id = ?", (job["lecture_id"],)).fetchone()
    if lec:
        threading.Thread(target=pusher.send, daemon=True, kwargs={
            "title": f"Notizen fertig: {lec['title']}", "body": lec["name"],
            "url": f"/lectures/{lec['id']}", "tag": f"notizen-{lec['module_id']}"}).start()


service.on_notes_done.append(_notify_notes_done)


def _notify_practice_exam_done(row: dict, job: dict) -> None:
    """Mitteilung, wenn eine auf Abruf erstellte Probeklausur fertig ist (Batch kann eine Weile dauern)."""
    if settings.demo_mode or row["origin"] != "erstellt" or not pusher.count():
        return
    threading.Thread(target=pusher.send, daemon=True, kwargs={
        "title": f"{row['title']} fertig", "body": row["module"],
        "url": f"/probeklausuren/{row['id']}", "tag": f"probeklausur-{row['id']}"}).start()


service.on_practice_exam_done.append(_notify_practice_exam_done)


def _notify_learnpage_done(job: dict) -> None:
    """Mitteilung, wenn eine Lernseite fertig ist."""
    if settings.demo_mode or not pusher.count():
        return
    with service.db.connect() as conn:
        module = conn.execute("SELECT name FROM modules WHERE id = ?", (job["module_id"],)).fetchone()["name"]
    threading.Thread(target=pusher.send, daemon=True, kwargs={
        "title": "Lernseite fertig", "body": module,
        "url": f"/modules/{job['module_id']}/lernseite", "tag": f"lernseite-{job['module_id']}"}).start()


service.on_learnpage_done.append(_notify_learnpage_done)


def send_reminder() -> None:
    """Tägliche Erinnerung an fällige und neue Karten (PUSH_REMINDER_TIME), höchstens einmal am Tag."""
    now_dt = datetime.now()
    if not push.reminder_due(settings.push_reminder_time, now_dt, pusher.state("erinnerung")):
        return
    pusher.set_state("erinnerung", now_dt.date().isoformat())
    if not pusher.count():
        return
    text = push.reminder_text(service.learning_counts(now_dt.date()), service.exam_plans(now_dt.date()), now_dt.date())
    if text:
        pusher.send(text[0], text[1], url="/lernen", tag="erinnerung")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["fmt_ts"] = fmt_ts
templates.env.globals["fmt_duration"] = lambda sec: f"{int(sec) // 3600}:{int(sec) % 3600 // 60:02d} h" if sec >= 3600 else f"{round(sec / 60)} min"
templates.env.globals["initial"] = glossary.initial
templates.env.globals["hint_kinds"] = hints.KINDS
templates.env.globals["demo"] = settings.demo_mode
templates.env.globals["demo_login_url"] = settings.demo_login_url
templates.env.globals["photo_placeholder"] = answercheck.PHOTO_PLACEHOLDER


def _worker(stop: threading.Event) -> None:
    while not stop.wait(settings.poll_interval_sec):
        # Jeder Schritt einzeln, damit ein Fehler (z. B. beim Glossar) die übrigen nicht blockiert.
        for step in (service.poll_jobs, send_reminder, service.retry_truncated_jobs, service.ensure_glossary_jobs, service.ensure_conceptmap_jobs,
                     service.ensure_hint_jobs,
                     service.ensure_card_jobs, service.ensure_cardcheck_jobs, service.ensure_exam_jobs):
            try:
                step()
            except Exception:
                log.exception("Fehler im Hintergrund-Worker (%s)", step.__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.demo_mode:
        # Vorschau: Beispieldaten anlegen, kein Hintergrund-Worker (keine Claude-Aufträge).
        demo.seed_if_empty(service.db)
        yield
        return
    stop = threading.Event()
    thread = threading.Thread(target=_worker, args=(stop,), daemon=True)
    thread.start()
    yield
    stop.set()


app = FastAPI(title="Vorlesungs-Nacharbeitung", lifespan=lifespan)
# Mitgelieferte Bibliotheken (KaTeX, Mermaid, Cytoscape) – kein CDN nötig, funktioniert auch offline.
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

# Hinter Caddy läuft die App unter einem Unterpfad (z. B. /vorlesungen). Caddy entfernt ihn und
# meldet ihn per X-Forwarded-Prefix; Links und Weiterleitungen setzen ihn wieder davor. Direkt
# über Port 8000 aufgerufen fehlt der Header und alles bleibt wie bisher.
PREFIX_RE = re.compile(r"^(/[A-Za-z0-9_-]+)*$")


@app.middleware("http")
async def forwarded_prefix(request: Request, call_next):
    prefix = request.headers.get("x-forwarded-prefix", "").rstrip("/")
    request.state.base = prefix if PREFIX_RE.match(prefix) else ""
    return await call_next(request)


@app.middleware("http")
async def read_only_preview(request: Request, call_next):
    """In der Vorschau ist nur Lesen erlaubt; die API für den Mac-Watcher gibt es dort nicht."""
    if settings.demo_mode:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "In der Vorschau nicht verfügbar."}, status_code=404)
        if request.method not in ("GET", "HEAD"):
            return PlainTextResponse("In der Vorschau mit Beispieldaten ist das nicht möglich.", status_code=403)
    return await call_next(request)


def _redirect(request: Request, path: str) -> RedirectResponse:
    return RedirectResponse(request.state.base + path, status_code=303)

# ---------- Zugriffsschutz ----------

basic = HTTPBasic(auto_error=False)


def web_auth(creds: HTTPBasicCredentials | None = Depends(basic)) -> None:
    if not settings.web_password:
        return
    if creds is None or not secrets.compare_digest(creds.password, settings.web_password):
        raise HTTPException(401, "Anmeldung erforderlich", headers={"WWW-Authenticate": "Basic"})


def api_auth(request: Request) -> None:
    if not settings.api_token:
        raise HTTPException(503, "API_TOKEN ist auf dem Server nicht gesetzt.")
    auth = request.headers.get("authorization", "")
    if not secrets.compare_digest(auth, f"Bearer {settings.api_token}"):
        raise HTTPException(401, "Ungültiges API-Token")


# ---------- Hilfen ----------

def _get(sql: str, *args) -> dict:
    with service.db.connect() as conn:
        row = conn.execute(sql, args).fetchone()
    if not row:
        raise HTTPException(404, "Nicht gefunden")
    return dict(row)


def _all(sql: str, *args) -> list[dict]:
    with service.db.connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _save_upload(upload: UploadFile) -> Path:
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix != ".pdf":
        raise HTTPException(400, f"Nur PDF-Dateien werden unterstützt ({upload.filename}).")
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    with tmp:
        while chunk := upload.file.read(1 << 20):
            tmp.write(chunk)
    return Path(tmp.name)


def _add_script(module_id: int, upload: UploadFile) -> tuple[int, bool]:
    tmp = _save_upload(upload)
    try:
        return service.add_script(module_id, upload.filename, tmp)
    finally:
        tmp.unlink(missing_ok=True)


def _add_lecture_slides(module_id: int, upload: UploadFile, lecture_id: int | None = None) -> dict:
    tmp = _save_upload(upload)
    try:
        return service.add_lecture_slides(module_id, upload.filename or "Folien.pdf", tmp, lecture_id)
    finally:
        tmp.unlink(missing_ok=True)


def _add_practice_exam(module_id: int, upload: UploadFile) -> tuple[int, bool]:
    tmp = _save_upload(upload)
    try:
        return service.add_practice_exam(module_id, upload.filename or "Klausur.pdf", tmp)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    finally:
        tmp.unlink(missing_ok=True)


def _practice_markdown(pe: dict) -> str:
    """Probeklausur als Datei; bei neu erstellten vorneweg die Kürzel der Vorlesungen."""
    md = pe["markdown"].strip() + "\n"
    if pe["lecture_ids"]:
        titles = {r["id"]: r["title"] for r in _all(
            "SELECT id, title FROM lectures WHERE module_id = ?", pe["module_id"])}
        md = exam.legend([{"title": titles.get(i, "(gelöscht)")} for i in pe["lecture_ids"]]) + "\n\n" + md
    return md


def _create_job(lecture_id: int) -> int:
    try:
        return service.create_job(lecture_id)
    except anthropic.APIError as e:
        log.error("Token-Zählung für Vorlesung %s fehlgeschlagen: %s", lecture_id, api_error_text(e))
        raise HTTPException(502, f"Claude-API-Fehler bei der Token-Zählung: {api_error_text(e)}") from e


templates.env.filters["inline_md"] = render_inline
templates.env.filters["fromjson"] = lambda s: json.loads(s or "[]")
templates.env.filters["task_count"] = lambda md: len(practice_exams.task_headings(md))
templates.env.filters["pts"] = lambda x: practice_exams._num(x) or "0"
templates.env.filters["notes_html"] = render_notes


def _glossary_markdown(module: dict) -> str:
    groups = service.module_glossary(module["id"])
    return glossary.to_markdown(module["name"], groups, datetime.now().strftime("%d.%m.%Y"))


def _exam_markdown(module: dict, data: dict) -> str:
    """Klausurvorbereitung als Datei: Legende der Vorlesungskürzel + Inhalt."""
    return exam.legend(data["lectures"]) + "\n\n" + data["markdown"].strip() + "\n"


def _exam_countdown(exam_date: str | None) -> dict | None:
    """Countdown bis zur Klausur für Kopfzeilen; None ohne Termin oder wenn sie vorbei ist."""
    d = service.exam_date({"exam_date": exam_date})
    if not d or d < date.today():
        return None
    days = (d - date.today()).days
    return {"days": days, "label": cards.countdown_label(days)}


templates.env.globals["exam_countdown"] = _exam_countdown


def _budget() -> dict:
    counts = service.learning_counts(date.today())
    return {
        "todo": counts["due"] + counts["new"],
        "budget": settings.monthly_budget_usd,
        "spent": service.month_spent_usd(),
        "reserved": service.reserved_usd(),
        "left": service.budget_left_usd(),
        "model": settings.model,
    }


# ---------- API für den Mac ----------

class LectureIn(BaseModel):
    title: str
    source_filename: str
    duration_sec: float
    segments: list[dict]


@app.post("/api/modules/{module_name}/scripts", dependencies=[Depends(api_auth)])
def api_upload_script(module_name: str, file: UploadFile = File(...)):
    module_id = service.get_or_create_module(module_name)
    script_id, created = _add_script(module_id, file)
    return {"script_id": script_id, "created": created}


@app.post("/api/modules/{module_name}/lecture-slides", dependencies=[Depends(api_auth)])
def api_upload_lecture_slides(module_name: str, file: UploadFile = File(...)):
    """Bemalte Folien aus einer Vorlesung; die Vorlesung ergibt sich aus dem Dateinamen."""
    module_id = service.get_or_create_module(module_name)
    res = _add_lecture_slides(module_id, file)
    title = None
    if res["lecture_id"]:
        title = _get("SELECT title FROM lectures WHERE id = ?", res["lecture_id"])["title"]
    return {**res, "lecture_title": title}


@app.post("/api/modules/{module_name}/practice-exams", dependencies=[Depends(api_auth)])
def api_upload_practice_exam(module_name: str, file: UploadFile = File(...)):
    """Alte Klausur bzw. Probeklausur (PDF) aus Studium/<Modul>/Probeklausuren/ – wird eingelesen."""
    module_id = service.get_or_create_module(module_name)
    pe_id, created = _add_practice_exam(module_id, file)
    return {"practice_exam_id": pe_id, "created": created}


@app.get("/api/modules/{module_name}/practice-exams", dependencies=[Depends(api_auth)])
def api_practice_exams(module_name: str):
    """Fertige Probeklausuren als Markdown (der Watcher legt sie in iCloud ab)."""
    row = _all("SELECT id FROM modules WHERE name = ?", module_name)
    items = service.module_practice_exams(row[0]["id"]) if row else []
    return {"items": [{"id": p["id"], "origin": p["origin"], "title": p["title"], "filename": p["filename"],
                       "updated_at": p["updated_at"], "markdown": _practice_markdown(p)}
                      for p in items if p["markdown"]]}


@app.post("/api/modules/{module_name}/lectures", dependencies=[Depends(api_auth)])
def api_add_lecture(module_name: str, body: LectureIn):
    module_id = service.get_or_create_module(module_name)
    lecture_id = service.add_lecture(
        module_id, body.title, body.source_filename, body.duration_sec, body.segments
    )
    job_id = _create_job(lecture_id)
    return {"lecture_id": lecture_id, "job_id": job_id}


@app.get("/api/lectures/{lecture_id}", dependencies=[Depends(api_auth)])
def api_lecture(lecture_id: int):
    lec = _get("SELECT l.id, l.title, m.name AS module FROM lectures l"
               " JOIN modules m ON m.id = l.module_id WHERE l.id = ?", lecture_id)
    job = service.latest_job(lecture_id) or {}
    notes = service.latest_notes(lecture_id) or {}
    return {
        **lec,
        "status": job.get("status", "none"),
        # Neueste fertige Fassung – auch während eine neue entsteht.
        "notes_md": notes.get("notes_md"),
        "notes_job_id": notes.get("id"),
        "warnings": json.loads(notes.get("warnings_json") or "[]"),
        "error": job.get("error"),
    }


@app.get("/api/modules/{module_name}/notes-versions", dependencies=[Depends(api_auth)])
def api_notes_versions(module_name: str):
    """Je Vorlesung die ID der neuesten fertigen Notizen – der Mac erkennt daran neue Fassungen."""
    rows = _all(
        "SELECT l.id, (SELECT MAX(j.id) FROM jobs j WHERE j.lecture_id = l.id AND j.kind = 'notes'"
        " AND j.status = 'done' AND j.notes_md IS NOT NULL) AS notes_job_id"
        " FROM lectures l JOIN modules m ON m.id = l.module_id WHERE m.name = ?", module_name)
    return {str(r["id"]): r["notes_job_id"] for r in rows}


@app.get("/api/modules/{module_name}/glossary", dependencies=[Depends(api_auth)])
def api_glossary(module_name: str):
    with service.db.connect() as conn:
        row = conn.execute("SELECT * FROM modules WHERE name = ?", (module_name,)).fetchone()
    if not row:
        return {"count": 0, "markdown": ""}
    groups = service.module_glossary(row["id"])
    if not groups:
        return {"count": 0, "markdown": ""}
    return {"count": len(groups), "markdown": _glossary_markdown(dict(row))}


@app.get("/api/modules/{module_name}/hints", dependencies=[Depends(api_auth)])
def api_hints(module_name: str):
    with service.db.connect() as conn:
        row = conn.execute("SELECT * FROM modules WHERE name = ?", (module_name,)).fetchone()
    if not row or not service.hints_status(row["id"])["lectures"]:
        return {"count": 0, "markdown": ""}
    items = service.module_hints(row["id"])
    return {"count": len(items), "markdown": hints.to_markdown(row["name"], items, datetime.now().strftime("%d.%m.%Y"))}


@app.get("/api/modules/{module_name}/exam", dependencies=[Depends(api_auth)])
def api_exam(module_name: str):
    with service.db.connect() as conn:
        row = conn.execute("SELECT * FROM modules WHERE name = ?", (module_name,)).fetchone()
    data = service.module_exam(row["id"]) if row else None
    if not data or not data["markdown"]:
        return {"markdown": "", "updated_at": None}
    return {"markdown": _exam_markdown(dict(row), data), "updated_at": data["updated_at"]}


# ---------- Weboberfläche ----------

JOB_KIND_LABELS = {"notes": "Notizen", "glossary": "Glossar", "hints": "Prüfungshinweise", "cards": "Karteikarten",
                   "cardcheck": "Karten aussortieren", "conceptmap": "Concept Map", "exam": "Klausurvorbereitung",
                   "pexam_read": "Probeklausur einlesen", "pexam_new": "Probeklausur erstellen",
                   "learnpage": "Lernseite"}


def _job_link(job: dict) -> str:
    """Wo man einen hängenden Job sieht bzw. neu anstößt."""
    m = job["module_id"]
    return {"glossary": f"/modules/{m}/glossar", "hints": f"/modules/{m}/pruefungshinweise",
            "cards": f"/lernen/karten?modul={m}", "cardcheck": f"/lernen/karten?modul={m}",
            "conceptmap": f"/modules/{m}/concept-map", "exam": f"/modules/{m}/klausur",
            "pexam_read": f"/modules/{m}/probeklausuren", "pexam_new": f"/modules/{m}/probeklausuren",
            "learnpage": f"/modules/{m}/lernseite",
            }.get(job["kind"], f"/lectures/{job['lecture_id']}")


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def index(request: Request):
    today = date.today()
    modules = _all("SELECT id FROM modules LIMIT 1")
    plans = service.exam_plans(today)
    attention = service.jobs_needing_attention()
    for j in attention["jobs"]:
        j["label"], j["link"] = JOB_KIND_LABELS.get(j["kind"], j["kind"]), _job_link(j)
    new_per_day = sum(p["new_per_day"] for p in plans)
    return templates.TemplateResponse(request, "index.html", {
        "has_modules": bool(modules), "b": _budget(), "today": today, "counts": service.learning_counts(today),
        "plans": plans, "plan_new_per_day": new_per_day, "new_cards_per_day": settings.new_cards_per_day,
        "unread": service.unread_notes(), "attention": attention, "push_reminder": settings.push_reminder_time})


@app.get("/module", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def modules_page(request: Request):
    today = date.today()
    modules = _all(
        "SELECT m.*, (SELECT COUNT(*) FROM lectures l WHERE l.module_id = m.id) AS lectures,"
        " (SELECT COUNT(*) FROM scripts s WHERE s.module_id = m.id) AS scripts"
        " FROM modules m ORDER BY m.name"
    )
    for m in modules:
        counts = service.learning_counts(today, module_id=m["id"])
        m["todo"] = counts["due"] + counts["new"]
    return templates.TemplateResponse(request, "modules.html", {"modules": modules, "b": _budget()})


@app.post("/modules", dependencies=[Depends(web_auth)])
def create_module(request: Request, name: str = Form(...)):
    try:
        module_id = service.get_or_create_module(name)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return _redirect(request, f"/modules/{module_id}")


@app.get("/modules/{module_id}", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def module_page(request: Request, module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    lectures = _all("SELECT id, title, source_filename, duration_sec, created_at, read_job_id FROM lectures"
                    " WHERE module_id = ? ORDER BY source_filename", module_id)
    sort_basis = ordering.annotate(lectures)
    lectures.sort(key=lambda l: l["sort_key"], reverse=True)  # neueste zuerst; im Browser umstellbar
    card_counts = {r["lecture_id"]: r["n"] for r in _all(
        "SELECT lecture_id, COUNT(*) AS n FROM cards WHERE module_id = ? AND suspended = 0 AND deleted_at IS NULL"
        " GROUP BY lecture_id", module_id)}
    for lec in lectures:
        lec["job"] = service.latest_job(lec["id"])
        notes = service.latest_notes(lec["id"])
        lec["unread"] = bool(notes and notes["id"] != lec["read_job_id"])
        lec["cards"] = card_counts.get(lec["id"], 0)
    return templates.TemplateResponse(request, "module.html", {
        "module": module, "lectures": lectures, "sort_basis": sort_basis, "b": _budget(),
        "learn": service.learning_counts(date.today(), module_id=module_id),
        "glossary_count": len(service.module_glossary(module_id)),
        "glossary_status": service.glossary_status(module_id),
        "exam": service.module_exam(module_id),
        "open_slides": service.lecture_slides_of(module_id=module_id),
        "hint_count": len(service.module_hints(module_id)),
        "hints_status": service.hints_status(module_id),
        "cards_status": service.cards_status(module_id),
        "plan": next((p for p in service.exam_plans(date.today()) if p["id"] == module_id), None),
        "practice": service.module_practice_exams(module_id),
        "learnpages": service.module_learnpages(module_id),
        "conceptmap": service.module_conceptmap(module_id)})


@app.get("/modules/{module_id}/materialien", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def materials_page(request: Request, module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    return templates.TemplateResponse(request, "materials.html", {
        "module": module, "b": _budget(),
        "scripts": _all("SELECT * FROM scripts WHERE module_id = ? ORDER BY id", module_id),
        "lectures": _all("SELECT id, title FROM lectures WHERE module_id = ? ORDER BY source_filename", module_id),
        "open_slides": service.lecture_slides_of(module_id=module_id)})


@app.post("/modules/{module_id}/klausurtermin", dependencies=[Depends(web_auth)])
def set_exam_date(request: Request, module_id: int, exam_date: str = Form(""), entfernen: str = Form(""),
                  back: str = Form("")):
    _get("SELECT id FROM modules WHERE id = ?", module_id)
    try:
        value = date.fromisoformat(exam_date.strip()) if exam_date.strip() and not entfernen else None
    except ValueError as e:
        raise HTTPException(400, "Ungültiges Datum (erwartet JJJJ-MM-TT).") from e
    service.set_exam_date(module_id, value)
    safe = back.startswith("/") and not back.startswith("//")
    return _redirect(request, back if safe else f"/modules/{module_id}")


@app.get("/modules/{module_id}/suche", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def search_page(request: Request, module_id: int, q: str = "", transkript: bool = False):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    needles = search.terms(q)
    results, total = [], 0
    if needles:
        lectures = _all("SELECT id, title, segments_json FROM lectures WHERE module_id = ? ORDER BY source_filename",
                        module_id)
        for lec in lectures:
            notes = service.latest_notes(lec["id"])
            note_hits = search.search_notes(notes["notes_md"], needles) if notes else []
            transcript_hits = (search.search_transcript(json.loads(lec["segments_json"]), needles)
                               if transkript else [])
            if note_hits or transcript_hits:
                results.append({"id": lec["id"], "title": lec["title"], "notes": note_hits,
                                "transcript": transcript_hits})
                total += len(note_hits) + len(transcript_hits)
    return templates.TemplateResponse(request, "search.html", {
        "module": module, "q": q, "transkript": transkript, "results": results, "total": total,
        "searched": bool(needles), "b": _budget()})


@app.get("/modules/{module_id}/neu-erstellen", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def regenerate_confirm(request: Request, module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    return templates.TemplateResponse(request, "regenerate.html", {
        "module": module, "plan": service.regeneration_plan(module_id), "b": _budget()})


@app.post("/modules/{module_id}/neu-erstellen", dependencies=[Depends(web_auth)])
def regenerate_module(request: Request, module_id: int):
    _get("SELECT id FROM modules WHERE id = ?", module_id)
    try:
        service.regenerate_module(module_id)
    except anthropic.APIError as e:
        log.error("Neu erstellen für Modul %s abgebrochen: %s", module_id, api_error_text(e))
        raise HTTPException(502, f"Claude-API-Fehler bei der Token-Zählung: {api_error_text(e)}") from e
    return _redirect(request, f"/modules/{module_id}")


@app.get("/modules/{module_id}/pruefungshinweise", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def hints_page(request: Request, module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    items = service.module_hints(module_id)
    lectures: list[dict] = []
    for h in items:
        if not lectures or lectures[-1]["id"] != h["lecture_id"]:
            lectures.append({"id": h["lecture_id"], "title": h["lecture_title"], "hints": []})
        lectures[-1]["hints"].append(h)
    counts = {k: sum(1 for h in items if h["kind"] == k) for k in hints.KINDS}
    return templates.TemplateResponse(request, "hints.html", {
        "module": module, "lectures": lectures, "counts": counts, "total": len(items),
        "status": service.hints_status(module_id), "b": _budget()})


@app.get("/modules/{module_id}/pruefungshinweise.md", response_class=PlainTextResponse,
         dependencies=[Depends(web_auth)])
def hints_md(module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    text = hints.to_markdown(module["name"], service.module_hints(module_id), datetime.now().strftime("%d.%m.%Y"))
    filename = quote(f"Prüfungshinweise {module['name']}.md")
    return PlainTextResponse(text, media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})


@app.get("/modules/{module_id}/klausur", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def exam_page(request: Request, module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    data = service.module_exam(module_id)
    html = None
    if data["markdown"]:
        html = exam.link_citations(render_notes(data["markdown"]), [l["id"] for l in data["lectures"]],
                                   request.state.base)
    return templates.TemplateResponse(request, "exam.html", {
        "module": module, "data": data, "html": html,
        "lecture_count": len(service.exam_lectures(module_id)), "b": _budget()})


@app.get("/modules/{module_id}/klausur.md", response_class=PlainTextResponse, dependencies=[Depends(web_auth)])
def exam_md(module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    data = service.module_exam(module_id)
    if not data["markdown"]:
        raise HTTPException(404, "Noch keine Klausurvorbereitung")
    filename = quote(f"Klausurvorbereitung {module['name']}.md")
    return PlainTextResponse(_exam_markdown(module, data), media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})


@app.post("/modules/{module_id}/klausur", dependencies=[Depends(web_auth)])
def exam_regenerate(request: Request, module_id: int):
    _get("SELECT id FROM modules WHERE id = ?", module_id)
    try:
        service.create_exam_job(module_id)
    except anthropic.APIError as e:
        raise HTTPException(502, f"Claude-API-Fehler bei der Token-Zählung: {api_error_text(e)}") from e
    return _redirect(request, f"/modules/{module_id}/klausur")


@app.get("/modules/{module_id}/probeklausuren", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def practice_exams_page(request: Request, module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    items = service.module_practice_exams(module_id)
    for p in items:  # letzter abgegebener Versuch für die Liste
        p["last_attempt"] = next((a for a in reversed(service.attempts_of(p["id"])) if a["status"] == "abgegeben"),
                                 None) if p["markdown"] else None
    return templates.TemplateResponse(request, "practice_exams.html", {
        "weak_spot_count": len(service.weak_spots(module_id)),
        "module": module, "b": _budget(),
        "created": [p for p in items if p["origin"] == "erstellt"],
        "originals": [p for p in items if p["origin"] == "original"],
        "lecture_count": len(service.exam_lectures(module_id)),
        "template_count": len(service.practice_exam_templates(module_id))})


@app.post("/modules/{module_id}/probeklausuren/hochladen", dependencies=[Depends(web_auth)])
def practice_exams_upload(request: Request, module_id: int, files: list[UploadFile] = File(...)):
    _get("SELECT id FROM modules WHERE id = ?", module_id)
    for f in files:
        _add_practice_exam(module_id, f)
    return _redirect(request, f"/modules/{module_id}/probeklausuren")


@app.post("/modules/{module_id}/probeklausuren/neu", dependencies=[Depends(web_auth)])
def practice_exams_new(request: Request, module_id: int, wuensche: str = Form(""), schwachstellen: str = Form("")):
    _get("SELECT id FROM modules WHERE id = ?", module_id)
    try:
        pe_id = service.create_new_practice_exam(module_id, wuensche[:2000], weak_spots=bool(schwachstellen))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except anthropic.APIError as e:
        raise HTTPException(502, f"Claude-API-Fehler bei der Token-Zählung: {api_error_text(e)}") from e
    return _redirect(request, f"/probeklausuren/{pe_id}")


def _learnpage(module_id: int, fassung: int) -> tuple[dict, dict | None]:
    """Alle Lernseiten des Moduls und die gewählte Fassung (0 = neueste)."""
    data = service.module_learnpages(module_id)
    if not fassung:
        return data, data["pages"][0] if data["pages"] else None
    page = next((p for p in data["pages"] if p["id"] == fassung), None)
    if not page:
        raise HTTPException(404, "Diese Lernseite gibt es nicht.")
    return data, page


@app.get("/modules/{module_id}/lernseite", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def learnpage_page(request: Request, module_id: int, fassung: int = 0, klausur: int = 0):
    """`klausur`: nur diese Probeklausur im Formular vorauswählen (Link von der Probeklausur-Seite)."""
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    data, page = _learnpage(module_id, fassung)
    html, toc = None, []
    if page:
        html, toc = with_toc(exam.link_citations(render_notes(strip_title(page["notes_md"])),
                                                 page["sources"]["vorlesungen"], request.state.base))
    exams = service.learnpage_exams(module_id)
    return templates.TemplateResponse(request, "learnpage.html", {
        "module": module, "b": _budget(), "data": data, "page": page, "html": html,
        "toc": [t for t in toc if t["level"] == 2], "exams": exams,
        "selected": klausur if any(e["id"] == klausur for e in exams) else 0,
        "weak_spot_count": len(service.weak_spots(module_id))})


@app.get("/modules/{module_id}/lernseite.md", response_class=PlainTextResponse, dependencies=[Depends(web_auth)])
def learnpage_md(module_id: int, fassung: int = 0):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    _, page = _learnpage(module_id, fassung)
    if not page:
        raise HTTPException(404, "Noch keine Lernseite")
    text = learnpage.legend(page["sources"]["klausuren"], service._lectures_by_id(page["sources"]["vorlesungen"]))
    filename = quote(f"Lernseite {module['name']}.md")
    return PlainTextResponse(f"{text}\n\n{page['notes_md'].strip()}\n", media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})


@app.post("/modules/{module_id}/lernseite", dependencies=[Depends(web_auth)])
def learnpage_create(request: Request, module_id: int, klausuren: list[int] = Form([]), wuensche: str = Form("")):
    _get("SELECT id FROM modules WHERE id = ?", module_id)
    try:
        service.create_learnpage_job(module_id, klausuren, wuensche[:2000])
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except anthropic.APIError as e:
        raise HTTPException(502, f"Claude-API-Fehler bei der Token-Zählung: {api_error_text(e)}") from e
    return _redirect(request, f"/modules/{module_id}/lernseite")


def _practice_or_404(pe_id: int) -> dict:
    try:
        return service.practice_exam(pe_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@app.get("/probeklausuren/{pe_id}.md", response_class=PlainTextResponse, dependencies=[Depends(web_auth)])
def practice_exam_md(pe_id: int):
    pe = _practice_or_404(pe_id)
    if not pe["markdown"]:
        raise HTTPException(404, "Noch nicht fertig")
    filename = quote(f"{pe['title']} {pe['module']}.md")
    return PlainTextResponse(_practice_markdown(pe), media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})


@app.get("/probeklausuren/{pe_id}.pdf", dependencies=[Depends(web_auth)])
def practice_exam_pdf(pe_id: int):
    pe = _practice_or_404(pe_id)
    if pe["origin"] != "original":
        raise HTTPException(404, "Kein PDF")
    return FileResponse(service.practice_exam_path(pe), media_type="application/pdf", filename=pe["filename"])


def _practice_minutes(pe: dict) -> int:
    return (pe["data"] or {}).get("bearbeitungszeit_min") or practice_exams.duration_min(pe["markdown"])


def _result_html(request: Request, attempt_id: int, task: dict, result: dict) -> str:
    return templates.env.get_template("_pexam_result.html").render(
        request=request, attempt_id=attempt_id, task=task, r=result, demo=settings.demo_mode)


@app.get("/probeklausuren/{pe_id}", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def practice_exam_page(request: Request, pe_id: int, versuch: int = 0):
    pe = _practice_or_404(pe_id)
    module = _get("SELECT * FROM modules WHERE id = ?", pe["module_id"])
    html, attempts, attempt = None, [], None
    if pe["markdown"]:
        attempts = service.attempts_of(pe_id)
        attempt = next((a for a in attempts if a["id"] == versuch), None) if versuch else service.open_attempt(pe_id)
        tasks = practice_exams.split_tasks(pe["markdown"])
        html = exam.link_citations(render_notes(practice_exams.with_answer_slots(pe["markdown"])), pe["lecture_ids"],
                                   request.state.base)
        box = templates.env.get_template("_pexam_answer.html")

        def slot(m: re.Match) -> str:
            i = int(m.group(1))
            if i >= len(tasks):
                return ""
            answer = attempt["answers"].get(i) if attempt else None
            return box.render(request=request, task=tasks[i], answer=answer, attempt=attempt, demo=settings.demo_mode,
                              result_html=_result_html(request, attempt["id"], tasks[i], answer["result"])
                              if answer and answer["result"] else "")
        html = practice_exams.SLOT_HTML_RE.sub(slot, html)
    return templates.TemplateResponse(request, "practice_exam.html", {
        "module": module, "pe": pe, "html": html, "b": _budget(), "minutes": _practice_minutes(pe),
        "attempt": attempt, "attempts": [a for a in attempts if a["status"] == "abgegeben"]})


# ---------- Probeklausur bearbeiten: Antworten, Fotos, Korrektur ----------

class AttemptIn(BaseModel):
    timer: bool = False


class TextIn(BaseModel):
    text: str = ""


class PhotoIn(BaseModel):
    image: str


class DiscussIn(BaseModel):
    messages: list[dict] = []


def _json_call(fn, what: str):
    """Fehler der Bearbeitungs-Endpunkte als JSON {"fehler": …} (wie bei der Antwortprüfung beim Lernen)."""
    try:
        return fn()
    except BudgetError as e:
        return JSONResponse({"fehler": str(e)}, status_code=402)
    except ValueError as e:
        return JSONResponse({"fehler": str(e)}, status_code=400)
    except anthropic.APIError as e:
        log.error("%s fehlgeschlagen: %s", what, api_error_text(e))
        return JSONResponse({"fehler": f"Claude ist gerade nicht erreichbar: {api_error_text(e)}"}, status_code=502)


@app.post("/probeklausuren/{pe_id}/versuch", dependencies=[Depends(web_auth)])
def practice_attempt_start(pe_id: int, body: AttemptIn):
    """Offenen Versuch holen bzw. anlegen; mit timer=true läuft ab jetzt die Bearbeitungszeit."""
    pe = _practice_or_404(pe_id)

    def run():
        att = service.start_attempt(pe_id, _practice_minutes(pe) if body.timer else None)
        return {"id": att["id"], "timer_start": att["timer_start"], "timer_min": att["timer_min"]}
    return _json_call(run, "Versuch anlegen")


@app.post("/versuche/{attempt_id}/aufgaben/{task_index}/antwort", dependencies=[Depends(web_auth)])
def practice_answer_save(attempt_id: int, task_index: int, body: TextIn):
    return _json_call(lambda: service.save_answer(attempt_id, task_index, body.text) or {"ok": True},
                      "Antwort speichern")


@app.post("/versuche/{attempt_id}/aufgaben/{task_index}/fotos", dependencies=[Depends(web_auth)])
def practice_photo_add(request: Request, attempt_id: int, task_index: int, body: PhotoIn):
    def run():
        name = service.add_answer_photo(attempt_id, task_index, body.image)
        return {"name": name, "url": f"{request.state.base}/versuche/{attempt_id}/fotos/{name}"}
    return _json_call(run, "Foto speichern")


@app.post("/versuche/{attempt_id}/aufgaben/{task_index}/fotos/{name}/loeschen", dependencies=[Depends(web_auth)])
def practice_photo_remove(attempt_id: int, task_index: int, name: str):
    return _json_call(lambda: service.remove_answer_photo(attempt_id, task_index, name) or {"ok": True},
                      "Foto löschen")


@app.get("/versuche/{attempt_id}/fotos/{name}", dependencies=[Depends(web_auth)])
def practice_photo(attempt_id: int, name: str):
    try:
        path = service.photo_path(attempt_id, name)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    if not path.exists():
        raise HTTPException(404, "Foto nicht gefunden")
    return FileResponse(path, media_type="image/jpeg")


@app.post("/versuche/{attempt_id}/aufgaben/{task_index}/pruefen", dependencies=[Depends(web_auth)])
def practice_task_check(request: Request, attempt_id: int, task_index: int):
    """„Jetzt prüfen“: diese Aufgabe sofort korrigieren."""
    def run():
        result = service.check_task(attempt_id, task_index)
        att = service.attempt(attempt_id)
        return {"html": _result_html(request, attempt_id, att["tasks"][task_index], result),
                "verlauf_text": practice_exams.grade_text(result)}
    return _json_call(run, f"Korrektur (Versuch {attempt_id})")


@app.post("/versuche/{attempt_id}/abgeben", dependencies=[Depends(web_auth)])
def practice_attempt_submit(attempt_id: int):
    """Abgeben: Die übrigen Aufgaben werden im Hintergrund korrigiert; die Seite fragt den Stand ab."""
    def run():
        todo = service.submit_attempt(attempt_id)
        threading.Thread(target=_grade_in_background, args=(attempt_id, todo), daemon=True).start()
        return {"ok": True, "aufgaben": len(todo)}
    return _json_call(run, f"Abgabe (Versuch {attempt_id})")


def _grade_in_background(attempt_id: int, todo: list[dict]) -> None:
    try:
        service.grade_attempt(attempt_id, todo)
    except Exception:
        log.exception("Korrektur von Versuch %s fehlgeschlagen", attempt_id)
        with service.db.connect() as conn:
            conn.execute("UPDATE practice_attempts SET status = 'fehler', error = 'Korrektur abgebrochen – bitte"
                         " erneut abgeben.' WHERE id = ?", (attempt_id,))


@app.get("/versuche/{attempt_id}/status", dependencies=[Depends(web_auth)])
def practice_attempt_status(attempt_id: int):
    try:
        att = service.attempt(attempt_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    return {"status": att["status"], "korrigiert": att["graded"], "aufgaben": len(att["tasks"]), "fehler": att["error"]}


@app.post("/versuche/{attempt_id}/aufgaben/{task_index}/besprechen", dependencies=[Depends(web_auth)])
def practice_task_discuss(attempt_id: int, task_index: int, body: DiscussIn):
    def run():
        r = service.discuss_task(attempt_id, task_index, body.messages)
        r["antwort_html"] = render_notes(r["antwort"])
        return r
    return _json_call(run, f"Besprechung (Versuch {attempt_id})")


@app.post("/versuche/{attempt_id}/loeschen", dependencies=[Depends(web_auth)])
def practice_attempt_delete(request: Request, attempt_id: int):
    try:
        pe_id = service.delete_attempt(attempt_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    return _redirect(request, f"/probeklausuren/{pe_id}")


@app.post("/probeklausuren/{pe_id}/einlesen", dependencies=[Depends(web_auth)])
def practice_exam_reread(request: Request, pe_id: int):
    pe = _practice_or_404(pe_id)
    if pe["origin"] != "original":
        raise HTTPException(400, "Nur hochgeladene Klausuren lassen sich neu einlesen.")
    try:
        service.create_practice_read_job(pe_id)
    except anthropic.APIError as e:
        raise HTTPException(502, f"Claude-API-Fehler bei der Token-Zählung: {api_error_text(e)}") from e
    return _redirect(request, f"/probeklausuren/{pe_id}")


@app.post("/probeklausuren/{pe_id}/loeschen", dependencies=[Depends(web_auth)])
def practice_exam_delete(request: Request, pe_id: int):
    pe = _practice_or_404(pe_id)
    service.delete_practice_exam(pe_id)
    return _redirect(request, f"/modules/{pe['module_id']}/probeklausuren")


@app.get("/modules/{module_id}/glossar", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def glossary_page(request: Request, module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    return templates.TemplateResponse(request, "glossary.html", {
        "module": module, "groups": service.module_glossary(module_id),
        "status": service.glossary_status(module_id), "b": _budget()})


@app.get("/modules/{module_id}/glossar.md", response_class=PlainTextResponse, dependencies=[Depends(web_auth)])
def glossary_md(module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    filename = quote(f"Glossar {module['name']}.md")
    return PlainTextResponse(_glossary_markdown(module), media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})


@app.get("/modules/{module_id}/concept-map", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def conceptmap_page(request: Request, module_id: int):
    module = _get("SELECT * FROM modules WHERE id = ?", module_id)
    data = service.module_conceptmap(module_id)
    if data["map"]:
        for n in data["map"]["nodes"]:
            n["definition_html"] = render_inline(n["definition"])
    return templates.TemplateResponse(request, "conceptmap.html", {
        "module": module, "data": data, "kinds": conceptmap.KINDS,
        "glossary_status": service.glossary_status(module_id), "b": _budget()})


@app.post("/modules/{module_id}/concept-map", dependencies=[Depends(web_auth)])
def conceptmap_regenerate(request: Request, module_id: int):
    _get("SELECT id FROM modules WHERE id = ?", module_id)
    try:
        service.create_conceptmap_job(module_id)
    except anthropic.APIError as e:
        raise HTTPException(502, f"Claude-API-Fehler bei der Token-Zählung: {api_error_text(e)}") from e
    return _redirect(request, f"/modules/{module_id}/concept-map")


# ---------- Lernen ----------

def _learn_filters(modul: str, art: str, ohne_tr: str, vorlesung: str = "") -> dict:
    """Auswahl beim Lernen: Modul (leer = alle), Art (leer = beides), nur ohne Taschenrechner,
    optional nur eine Vorlesung (dann gehört das Modul dazu)."""
    f = {"modul": int(modul) if modul.isdigit() else None,
         "art": art if art in cards.KINDS else "",
         "ohne_tr": ohne_tr in ("1", "on", "true"),
         "vorlesung": None, "vorlesung_titel": ""}
    if vorlesung.isdigit():
        with service.db.connect() as conn:
            row = conn.execute("SELECT id, module_id, title FROM lectures WHERE id = ?", (int(vorlesung),)).fetchone()
        if row:
            f.update(vorlesung=row["id"], vorlesung_titel=row["title"], modul=row["module_id"])
    return f


def _learn_query(f: dict) -> str:
    params = {k: v for k, v in (("modul", f["modul"] or ""), ("art", f["art"]), ("ohne_tr", "1" if f["ohne_tr"] else ""),
                                ("vorlesung", f["vorlesung"] or "")) if v}
    return ("?" + urlencode(params)) if params else ""


@app.get("/lernen", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def learn_page(request: Request, modul: str = "", art: str = "", ohne_tr: str = "", vorlesung: str = "", nr: int = 0):
    f = _learn_filters(modul, art, ohne_tr, vorlesung)
    today = date.today()
    sel = {"module_id": f["modul"], "kind": f["art"] or None, "no_calculator": f["ohne_tr"],
           "lecture_id": f["vorlesung"]}
    card = service.next_card(today, **sel)
    demo_count = 0
    if settings.demo_mode:
        # Vorschau: Lernstand wird nicht gespeichert, „Nächste Karte“ blättert durch die Beispiele.
        where, args = service._card_where(sel["module_id"], sel["kind"], sel["no_calculator"], sel["lecture_id"])
        ids = [r["id"] for r in _all(f"SELECT c.id FROM cards c WHERE {where} ORDER BY c.id", *args)]
        demo_count = len(ids)
        card = service.card(ids[nr % len(ids)]) if ids else None
    view = None
    if card:
        variant_index, variant = cards.variant_for(card)
        front, back = cards.card_markdown(card, variant)
        view = {"front": render_notes(front), "back": render_notes(back), "variant": variant_index + 1,
                "variants": len(card["variants"]),
                "grades": [(g, label, cards.due_label(cards.schedule(card, g, today, service.exam_date(card)), today))
                           for g, label in cards.GRADES.items()]}
    return templates.TemplateResponse(request, "learn.html", {
        "f": f, "query": _learn_query(f), "card": card, "view": view, "nr": nr, "demo_count": demo_count,
        "counts": service.learning_counts(today, **sel), "modules": service.learning_modules(today),
        "plans": [p for p in service.exam_plans(today) if p["total"] and (not f["modul"] or p["id"] == f["modul"])][:2],
        "all_modules": _all("SELECT id, name FROM modules ORDER BY name"),
        "archived": service.archived_count(f["modul"]), "b": _budget()})


# ---------- Web-App (PWA): Installieren, offline lesen und lernen ----------

@app.get("/manifest.webmanifest")
def manifest(request: Request):
    """Macht die Seite installierbar („Zum Home-Bildschirm“). Pfade relativ – funktioniert auch unter /vorlesungen."""
    return JSONResponse({
        "name": "Vorlesungs-Nacharbeitung", "short_name": "Vorlesungen", "lang": "de",
        "start_url": "./", "scope": "./", "display": "standalone",
        "background_color": "#f7f7f5", "theme_color": "#2563eb",
        "icons": [{"src": "static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                  {"src": "static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                  {"src": "static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    }, media_type="application/manifest+json")


SW_PATH = Path(__file__).parent / "static" / "sw.js"


@app.get("/sw.js")
def service_worker(request: Request):
    """Service Worker unter dem Basis-Pfad, damit er für die ganze App gilt. Die Version hängt am Inhalt
    der mitgelieferten Dateien – nach einem Update lädt das Handy sie einmal neu."""
    js = SW_PATH.read_text(encoding="utf-8").replace("__BASE__", request.state.base).replace("__VERSION__", _asset_version())
    return Response(js, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": request.state.base + "/"})


_ASSET_VERSION: str | None = None


def _asset_version() -> str:
    global _ASSET_VERSION
    if _ASSET_VERSION is None:
        import hashlib
        h = hashlib.sha256()
        static = Path(__file__).parent / "static"
        for f in sorted(static.rglob("*")):
            if f.is_file():
                h.update(f.relative_to(static).as_posix().encode())
                h.update(str(f.stat().st_size).encode())
        h.update(SW_PATH.read_bytes())
        _ASSET_VERSION = h.hexdigest()[:12]
    return _ASSET_VERSION


templates.env.globals["asset_version"] = _asset_version


def _offline_card(card: dict, today: date) -> dict:
    variant_index, variant = cards.variant_for(card)
    front, back = cards.card_markdown(card, variant)
    exam_date = service.exam_date(card)
    return {
        "id": card["id"], "art": card["kind"], "modul": card["module_name"], "modul_id": card["module_id"],
        "thema": card["topic"], "vorlesung": card["lecture_title"], "vorlesung_id": card["lecture_id"],
        "taschenrechner": bool(card["calculator"]), "neu": card["last_reviewed"] is None,
        "faellig": card["due"], "variante": variant_index + 1, "varianten": len(card["variants"]),
        "vorderseite": render_notes(front), "rueckseite": render_notes(back),
        "noten": [{"note": g, "text": label,
                   "abstand": cards.due_label(cards.schedule(card, g, today, exam_date), today)}
                  for g, label in cards.GRADES.items()],
    }


@app.get("/lernen/offline.json", dependencies=[Depends(web_auth)])
def learn_offline_data():
    """Lernpaket für unterwegs: wird beim Öffnen von „Lernen“ im Browser gespeichert."""
    today = date.today()
    return {"stand": datetime.now().isoformat(timespec="seconds"), "heute": today.isoformat(),
            "karten": [_offline_card(c, today) for c in service.offline_cards(today)]}


class SyncIn(BaseModel):
    bewertungen: list[dict] = []


@app.post("/lernen/sync", dependencies=[Depends(web_auth)])
def learn_sync(body: SyncIn):
    """Offline gesammelte Bewertungen übernehmen (doppelt geschickte werden erkannt)."""
    return service.sync_reviews(body.bewertungen[:1000])


@app.get("/push/schluessel", dependencies=[Depends(web_auth)])
def push_key():
    return {"schluessel": pusher.public_key(), "geraete": pusher.count(),
            "erinnerung": settings.push_reminder_time}


class PushSubIn(BaseModel):
    endpoint: str
    keys: dict = {}


@app.post("/push/abo", dependencies=[Depends(web_auth)])
def push_subscribe(body: PushSubIn):
    try:
        pusher.subscribe(body.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "geraete": pusher.count()}


class PushEndpointIn(BaseModel):
    endpoint: str


@app.post("/push/abmelden", dependencies=[Depends(web_auth)])
def push_unsubscribe(body: PushEndpointIn):
    pusher.unsubscribe(body.endpoint)
    return {"ok": True, "geraete": pusher.count()}


@app.post("/push/test", dependencies=[Depends(web_auth)])
def push_test():
    sent = pusher.send("Mitteilungen sind an", "So sieht es aus, wenn Notizen fertig sind oder Karten warten.",
                       url="/", tag="test")
    return {"zugestellt": sent, "geraete": pusher.count()}


@app.get("/lernen/offline", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def learn_offline_page(request: Request):
    """Lernen ohne Verbindung – der Service Worker zeigt diese Seite, wenn das Netz fehlt."""
    return templates.TemplateResponse(request, "learn_offline.html", {"b": _budget()})


@app.post("/lernen/{card_id}/bewerten", dependencies=[Depends(web_auth)])
def learn_grade(request: Request, card_id: int, grade: int = Form(...), modul: str = Form(""),
                art: str = Form(""), ohne_tr: str = Form(""), vorlesung: str = Form("")):
    try:
        service.review_card(card_id, grade, date.today())
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return _redirect(request, "/lernen" + _learn_query(_learn_filters(modul, art, ohne_tr, vorlesung)))


class AnswerIn(BaseModel):
    messages: list[dict] = []
    image: str = ""


@app.post("/lernen/{card_id}/antwort-pruefen", dependencies=[Depends(web_auth)])
def learn_check(card_id: int, body: AnswerIn):
    """Antwort bzw. Foto vom Rechenweg sofort mit Claude besprechen (Verlauf kommt vom Browser)."""
    try:
        r = service.check_answer(card_id, history=body.messages, image=body.image)
    except BudgetError as e:
        return JSONResponse({"fehler": str(e)}, status_code=402)
    except ValueError as e:
        return JSONResponse({"fehler": str(e)}, status_code=400)
    except anthropic.APIError as e:
        log.error("Antwortprüfung für Karte %s fehlgeschlagen: %s", card_id, api_error_text(e))
        return JSONResponse({"fehler": f"Claude ist gerade nicht erreichbar: {api_error_text(e)}"}, status_code=502)
    # Texte mit Formeln schon hier in HTML umwandeln (KaTeX setzt sie im Browser).
    r["antwort_html"] = render_notes(r["antwort"])
    r["fehlt_html"] = [render_inline(f) for f in r["fehlt"]]
    r["fehler_html"] = render_inline(r["fehler"]) if r["fehler"] else ""
    r["verstanden_html"] = render_inline(r["verstanden"]) if r["verstanden"] else ""
    r["hinweis_html"] = render_inline(r["musterantwort_hinweis"]) if r["musterantwort_hinweis"] else ""
    r["vorschlag_text"] = cards.GRADES.get(r["vorschlag"]) if r["vorschlag"] else None
    return r


@app.post("/lernen/sprache/vorbereiten", dependencies=[Depends(web_auth)])
def speech_prepare():
    """Lädt das Whisper-Modell im Hintergrund (die Lernseite ruft das beim Öffnen auf)."""
    speech.preload(settings.whisper_model, settings.whisper_threads)
    return {"ok": True}


@app.post("/lernen/{card_id}/sprache", dependencies=[Depends(web_auth)])
def speech_transcribe(card_id: int, audio: UploadFile = File(...)):
    """Aufnahme aus dem Browser → Text (Whisper auf dem Pi). Die Kartenfrage hilft bei Fachbegriffen."""
    card = service.card(card_id)
    if not card or card["deleted_at"]:
        return JSONResponse({"fehler": "Karte nicht gefunden."}, status_code=404)
    suffix = {"audio/mp4": ".m4a", "audio/aac": ".m4a", "audio/ogg": ".ogg", "audio/wav": ".wav"}.get(
        (audio.content_type or "").split(";")[0], ".webm")
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    size = 0
    try:
        with tmp:
            while chunk := audio.file.read(1 << 20):
                size += len(chunk)
                if size > speech.MAX_AUDIO_BYTES:
                    return JSONResponse({"fehler": "Die Aufnahme ist zu groß."}, status_code=400)
                tmp.write(chunk)
        _i, variant = cards.variant_for(card)
        text = speech.transcribe(tmp.name, model=settings.whisper_model, threads=settings.whisper_threads,
                                 beam_size=settings.whisper_beam, prompt=speech.prompt_for(variant["front"], card["topic"]))
    except speech.SpeechUnavailable as e:
        return JSONResponse({"fehler": str(e)}, status_code=503)
    except ValueError as e:
        return JSONResponse({"fehler": str(e)}, status_code=400)
    except Exception as e:  # kaputte Aufnahme, unbekanntes Format, Modell lässt sich nicht laden …
        log.exception("Spracherkennung fehlgeschlagen (%s, %d Bytes)", audio.content_type, size)
        return JSONResponse({"fehler": f"Die Aufnahme ließ sich nicht auswerten ({type(e).__name__}: {e})."[:300]},
                            status_code=400)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {"text": text}


def _safe_back(back: str, fallback: str = "/lernen") -> str:
    return back if back.startswith("/") and not back.startswith("//") else fallback


@app.post("/lernen/{card_id}/archivieren", dependencies=[Depends(web_auth)])
def learn_archive(request: Request, card_id: int, wieder: str = Form(""), back: str = Form("/lernen")):
    _get("SELECT id FROM cards WHERE id = ? AND deleted_at IS NULL", card_id)
    service.set_card_archived(card_id, not wieder)
    return _redirect(request, _safe_back(back))


@app.post("/lernen/{card_id}/loeschen", dependencies=[Depends(web_auth)])
def learn_delete(request: Request, card_id: int, back: str = Form("/lernen")):
    _get("SELECT id FROM cards WHERE id = ? AND deleted_at IS NULL", card_id)
    service.delete_card(card_id)
    return _redirect(request, _safe_back(back))


@app.get("/lernen/karten", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def cards_page(request: Request, modul: str = "", archiv: str = ""):
    module_id = int(modul) if modul.isdigit() else None
    archived = archiv == "1"
    items = service.list_cards(module_id, archived)
    for c in items:
        c["front_html"] = render_inline(c["variants"][0]["front"])
    params = {k: v for k, v in (("modul", module_id or ""), ("archiv", "1" if archived else "")) if v}
    return templates.TemplateResponse(request, "cards.html", {
        "items": items, "module_id": module_id, "archived": archived,
        "back": "/lernen/karten" + ("?" + urlencode(params) if params else ""),
        "active_count": len(service.list_cards(module_id, False)) if archived else len(items),
        "archived_count": service.archived_count(module_id),
        "all_modules": _all("SELECT id, name FROM modules ORDER BY name"), "today": date.today().isoformat(),
        "check": service.cardcheck_status(module_id), "regen": service.card_regeneration_plan(module_id),
        "cards_running": _all(
            "SELECT COUNT(*) AS c FROM jobs j JOIN lectures l ON l.id = j.lecture_id WHERE j.kind = 'cards'"
            " AND j.status IN ('estimated', 'blocked', 'submitted') AND (? IS NULL OR l.module_id = ?)",
            module_id, module_id)[0]["c"],
        "b": _budget()})


@app.post("/lernen/karten/neu-erstellen", dependencies=[Depends(web_auth)])
def cards_regenerate(request: Request, modul: str = Form(""), back: str = Form("/lernen/karten")):
    """Karten im neuen Stil neu erstellen (Modul oder alle): ungelernte ersetzen, gelernte archivieren."""
    module_id = _get("SELECT id FROM modules WHERE id = ?", int(modul))["id"] if modul.isdigit() else None
    try:
        service.regenerate_cards(module_id)
    except anthropic.APIError as e:
        raise HTTPException(502, f"Claude-API-Fehler bei der Token-Zählung: {api_error_text(e)}") from e
    return _redirect(request, _safe_back(back, "/lernen/karten"))


@app.post("/lernen/karten/pruefen", dependencies=[Depends(web_auth)])
def cards_recheck(request: Request, modul: str = Form(""), back: str = Form("/lernen/karten")):
    """Alle aktiven Karten (eines Moduls oder aller Module) erneut aussortieren lassen."""
    if modul.isdigit():
        module_ids = [_get("SELECT id FROM modules WHERE id = ?", int(modul))["id"]]
    else:
        module_ids = [r["module_id"] for r in _all("SELECT DISTINCT module_id FROM cards WHERE deleted_at IS NULL")]
    try:
        for module_id in module_ids:
            service.create_cardcheck_job(module_id, recheck=True)
    except anthropic.APIError as e:
        raise HTTPException(502, f"Claude-API-Fehler bei der Token-Zählung: {api_error_text(e)}") from e
    return _redirect(request, _safe_back(back, "/lernen/karten"))


@app.post("/modules/{module_id}/scripts", dependencies=[Depends(web_auth)])
def upload_scripts(request: Request, module_id: int, files: list[UploadFile] = File(...)):
    _get("SELECT id FROM modules WHERE id = ?", module_id)
    for f in files:
        _add_script(module_id, f)
    return _redirect(request, f"/modules/{module_id}/materialien")


@app.get("/modules/{module_id}/folie/{kuerzel}/{label}.png", dependencies=[Depends(web_auth)])
def slide_image(module_id: int, kuerzel: str, label: str):
    """Seite aus dem Dozenten-PDF als Bild – für die Seitenangaben [Kürzel S. 12] in den Notizen."""
    row = _get(
        "SELECT s.id, s.sha256, s.filename, p.page_index, p.text FROM scripts s JOIN pages p ON p.script_id = s.id"
        " WHERE s.module_id = ? AND s.kuerzel = ? AND p.label = ? ORDER BY p.page_index LIMIT 1",
        module_id, kuerzel, label,
    )
    cache = settings.data_dir / "folien" / str(row["id"]) / f"{row['page_index']}.png"
    if settings.demo_mode and row["sha256"] == "beispiel":  # Vorschau: Folie aus dem Beispieltext
        return FileResponse(slides.text_png(f"{kuerzel} · Seite {label}", row["text"], cache), media_type="image/png")
    pdf = settings.upload_dir / str(module_id) / f"{row['sha256'][:12]}_{row['filename']}"
    if not pdf.exists():
        raise HTTPException(404, "Das PDF liegt nicht mehr auf dem Server.")
    try:
        png = slides.page_png(pdf, row["page_index"], cache)
    except Exception as e:  # kaputte oder verschlüsselte PDFs
        log.warning("Folie %s S. %s nicht darstellbar: %s", kuerzel, label, e)
        raise HTTPException(404, "Diese Seite lässt sich nicht als Bild darstellen.") from e
    return FileResponse(png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/lectures/{lecture_id}/folie/{kuerzel}/{label}.png", dependencies=[Depends(web_auth)])
def annotated_slide_image(lecture_id: int, kuerzel: str, label: str):
    """Die bemalte Fassung der Skriptseite aus dieser Vorlesung (404, wenn es keine gibt)."""
    page = service.annotated_page(lecture_id, kuerzel, label)
    if not page:
        raise HTTPException(404, "Keine bemalte Folie zu dieser Seite.")
    pdf = service.lecture_slides_path(page)
    if not pdf.exists():
        raise HTTPException(404, "Das PDF liegt nicht mehr auf dem Server.")
    cache = settings.data_dir / "folien-vorlesung" / str(page["slide_id"]) / f"{page['page_index']}.png"
    try:
        png = slides.page_png(pdf, page["page_index"], cache)
    except Exception as e:
        log.warning("Bemalte Folie %s S. %s nicht darstellbar: %s", kuerzel, label, e)
        raise HTTPException(404, "Diese Seite lässt sich nicht als Bild darstellen.") from e
    return FileResponse(png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/vorlesungsfolien/{slide_id}.pdf", dependencies=[Depends(web_auth)])
def lecture_slides_pdf(slide_id: int):
    row = _get("SELECT * FROM lecture_slides WHERE id = ?", slide_id)
    path = service.lecture_slides_path(row)
    if not path.exists():
        raise HTTPException(404, "Das PDF liegt nicht mehr auf dem Server.")
    return FileResponse(path, media_type="application/pdf", filename=row["filename"],
                        content_disposition_type="inline")


@app.post("/lectures/{lecture_id}/vorlesungsfolien", dependencies=[Depends(web_auth)])
def upload_lecture_slides(request: Request, lecture_id: int, files: list[UploadFile] = File(...)):
    lec = _get("SELECT id, module_id FROM lectures WHERE id = ?", lecture_id)
    for f in files:
        _add_lecture_slides(lec["module_id"], f, lecture_id)
    return _redirect(request, f"/lectures/{lecture_id}")


@app.post("/vorlesungsfolien/{slide_id}/zuordnen", dependencies=[Depends(web_auth)])
def assign_lecture_slides(request: Request, slide_id: int, lecture_id: str = Form(""), back: str = Form("/")):
    row = _get("SELECT * FROM lecture_slides WHERE id = ?", slide_id)
    target = int(lecture_id) if lecture_id else None
    if target is not None:
        _get("SELECT id FROM lectures WHERE id = ? AND module_id = ?", target, row["module_id"])
    service.assign_lecture_slides(slide_id, target)
    return _redirect(request, back if back.startswith("/") and not back.startswith("//") else "/")


@app.post("/vorlesungsfolien/{slide_id}/loeschen", dependencies=[Depends(web_auth)])
def delete_lecture_slides(request: Request, slide_id: int, back: str = Form("/")):
    _get("SELECT id FROM lecture_slides WHERE id = ?", slide_id)
    service.delete_lecture_slides(slide_id)
    return _redirect(request, back if back.startswith("/") and not back.startswith("//") else "/")


@app.get("/lectures/{lecture_id}", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def lecture_page(request: Request, lecture_id: int):
    lec = _get("SELECT l.*, m.name AS module FROM lectures l JOIN modules m ON m.id = l.module_id"
               " WHERE l.id = ?", lecture_id)
    job = service.latest_job(lecture_id)
    notes = service.latest_notes(lecture_id)
    notes_html, toc = with_toc(render_notes(strip_title(notes["notes_md"]))) if notes else (None, [])
    warnings = json.loads(notes["warnings_json"]) if notes and notes.get("warnings_json") else []
    segments = json.loads(lec.pop("segments_json"))
    ordering.annotate([lec])
    module = _get("SELECT * FROM modules WHERE id = ?", lec["module_id"])
    if notes and not settings.demo_mode:
        service.mark_notes_read(lecture_id, notes["id"])
    today = date.today()
    learn = service.learning_counts(today, lecture_id=lecture_id)
    glossary_terms = _get("SELECT COUNT(DISTINCT norm) AS n FROM glossary_entries WHERE lecture_id = ?", lecture_id)["n"]
    return templates.TemplateResponse(request, "lecture.html", {
        "lec": lec, "module": module, "job": job, "notes": notes, "notes_html": notes_html, "toc": toc,
        "warnings": warnings, "learn": learn, "glossary_terms": glossary_terms,
        "newer_pending": bool(job and notes and job["id"] != notes["id"]),
        "lecture_slides": service.lecture_slides_of(lecture_id=lecture_id),
        "segments": segments, "b": _budget()})


@app.get("/lectures/{lecture_id}/notizen.md", response_class=PlainTextResponse,
         dependencies=[Depends(web_auth)])
def lecture_notes_md(lecture_id: int):
    job = service.latest_notes(lecture_id)
    if not job:
        raise HTTPException(404, "Noch keine Notizen")
    title = _get("SELECT title FROM lectures WHERE id = ?", lecture_id)["title"]
    filename = quote(f"{title}.md")  # RFC 5987, damit Umlaute im Dateinamen funktionieren
    return PlainTextResponse(job["notes_md"], media_type="text/markdown; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})


@app.post("/lectures/{lecture_id}/jobs", dependencies=[Depends(web_auth)])
def new_job(request: Request, lecture_id: int):
    _get("SELECT id FROM lectures WHERE id = ?", lecture_id)
    _create_job(lecture_id)
    return _redirect(request, f"/lectures/{lecture_id}")


@app.post("/jobs/{job_id}/submit", dependencies=[Depends(web_auth)])
def submit_job(request: Request, job_id: int, back: str = Form("")):
    job = _get("SELECT * FROM jobs WHERE id = ?", job_id)
    try:
        service.submit_job(job_id)
    except BudgetError:
        pass  # Grund steht im Job und wird angezeigt
    except anthropic.APIError as e:
        service._set(job_id, error=f"Abschicken fehlgeschlagen: {api_error_text(e)}")
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if back:
        return _redirect(request, _safe_back(back, "/"))
    return _redirect(request, f"/lectures/{job['lecture_id']}" if job["lecture_id"] else "/")


@app.post("/poll", dependencies=[Depends(web_auth)])
def poll_now(request: Request, back: str = Form("/")):
    service.poll_jobs()
    safe = back.startswith("/") and not back.startswith("//")
    return _redirect(request, back if safe else "/")


@app.get("/kosten", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
def usage_page(request: Request):
    rows = _all(
        "SELECT u.*, l.title, l.id AS lecture_id, j.kind, m.name AS module_name FROM usage_log u"
        " LEFT JOIN jobs j ON j.id = u.job_id LEFT JOIN lectures l ON l.id = j.lecture_id"
        " LEFT JOIN modules m ON m.id = j.module_id"
        " ORDER BY u.id DESC LIMIT 200"
    )
    return templates.TemplateResponse(request, "usage.html", {"rows": rows, "b": _budget()})
