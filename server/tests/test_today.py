"""Klausurtermin (Lernplan, Wiederholungsabstände) und Startseite „Heute“."""

import sqlite3
from datetime import date, timedelta

from app import cards, main
from app.db import Database

from .test_api import AUTH, _post_lecture, client  # noqa: F401  (Fixture)
from .test_cards import _finish_notes_and_cards, _setup

TODAY = date(2026, 11, 9)
FRESH = {"reps": 0, "interval_days": 0, "ease": 2.5, "lapses": 0}
MATURE = {"reps": 5, "interval_days": 40, "ease": 2.5, "lapses": 0}


def test_schedule_caps_due_before_exam():
    exam = TODAY + timedelta(days=10)
    s = cards.schedule(MATURE, 3, TODAY, exam)
    assert s["due"] == (exam - timedelta(days=1)).isoformat()
    assert s["interval_days"] == 100  # Abstand wächst intern ungekürzt weiter
    assert cards.due_label(s, TODAY) == "9 T."
    # Kurze Abstände bleiben unverändert
    assert cards.schedule(FRESH, 3, TODAY, exam)["due"] == (TODAY + timedelta(days=1)).isoformat()
    # Klausur morgen: frühestens morgen wieder
    assert cards.schedule(MATURE, 3, TODAY, TODAY + timedelta(days=1))["due"] == (TODAY + timedelta(days=1)).isoformat()
    # Klausur vorbei oder heute: keine Kürzung
    for past in (TODAY, TODAY - timedelta(days=3)):
        assert cards.schedule(MATURE, 3, TODAY, past)["due"] == (TODAY + timedelta(days=100)).isoformat()
    # „Nochmal“ bleibt heute
    assert cards.schedule(MATURE, 1, TODAY, exam)["due"] == TODAY.isoformat()


def test_study_plan():
    assert cards.study_plan(None, TODAY, 50) is None
    assert cards.study_plan(TODAY - timedelta(days=1), TODAY, 50) is None
    p = cards.study_plan(TODAY + timedelta(days=13), TODAY, 50)
    assert p == {"days_left": 13, "plan_days": 10, "new_per_day": 5}
    assert cards.study_plan(TODAY + timedelta(days=13), TODAY, 51)["new_per_day"] == 6  # aufrunden
    assert cards.study_plan(TODAY + timedelta(days=2), TODAY, 7)["new_per_day"] == 7  # mindestens ein Tag
    assert cards.study_plan(TODAY, TODAY, 0)["new_per_day"] == 0
    assert [cards.countdown_label(d) for d in (0, 1, 5)] == ["heute", "morgen", "in 5 Tagen"]


def test_exam_date_form_and_plan(client, fake_client, sample_pdf):
    _setup(client, fake_client, sample_pdf)
    module_id = main.service.get_or_create_module("Lineare Algebra")
    exam = date.today() + timedelta(days=13)
    r = client.post(f"/modules/{module_id}/klausurtermin", data={"exam_date": exam.isoformat()}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/modules/{module_id}"
    page = client.get(f"/modules/{module_id}").text
    assert "in 13 Tagen" in page and "noch 3 neue Karten" in page

    plans = main.service.exam_plans(date.today())
    assert [(p["name"], p["total"], p["new"], p["new_per_day"]) for p in plans] == [("Lineare Algebra", 3, 3, 1)]
    home = client.get("/").text
    assert "Klausuren" in home and "in 13 Tagen" in home and "ca. 1 pro Tag" in home and "Lernen starten" in home

    # Bewertung über die Karte berücksichtigt den Termin
    card = main.service.next_card(date.today())
    with main.service.db.connect() as conn:
        conn.execute("UPDATE cards SET reps = 5, interval_days = 40, last_reviewed = '2026-01-01' WHERE id = ?",
                     (card["id"],))
    state = main.service.review_card(card["id"], 3, date.today())
    assert state["due"] == (exam - timedelta(days=1)).isoformat()

    assert client.post(f"/modules/{module_id}/klausurtermin", data={"exam_date": "31.12."}).status_code == 400
    client.post(f"/modules/{module_id}/klausurtermin", data={"exam_date": exam.isoformat(), "entfernen": "1"})
    assert main.service.exam_plans(date.today()) == []
    assert "Klausuren" not in client.get("/").text


def test_plan_for_module_without_cards(client):
    module_id = main.service.get_or_create_module("Leer")
    main.service.set_exam_date(module_id, date.today() + timedelta(days=4))
    [plan] = main.service.exam_plans(date.today())
    assert (plan["total"], plan["new"], plan["new_per_day"]) == (0, 0, 0)
    assert "Noch keine Karteikarten." in client.get("/").text


def test_new_cards_of_nearest_exam_first(client, fake_client, sample_pdf):
    _setup(client, fake_client, sample_pdf)
    client.post("/api/modules/Analysis/lectures", headers=AUTH, json={
        "title": "VL 01", "source_filename": "VL01.mp4", "duration_sec": 3600,
        "segments": [{"start": 0.0, "end": 8.0, "text": "Heute geht es um Eigenwerte."}]})
    _finish_notes_and_cards(fake_client)
    svc = main.service
    la, an = svc.get_or_create_module("Lineare Algebra"), svc.get_or_create_module("Analysis")
    assert svc.next_card(TODAY)["module_id"] == la  # ohne Termin: in Eingangsreihenfolge
    svc.set_exam_date(an, TODAY + timedelta(days=5))
    assert svc.next_card(TODAY)["module_id"] == an
    svc.set_exam_date(la, TODAY + timedelta(days=3))
    assert svc.next_card(TODAY)["module_id"] == la
    svc.set_exam_date(la, TODAY - timedelta(days=1))  # vorbei → nach hinten
    assert svc.next_card(TODAY)["module_id"] == an


def test_unread_notes_and_attention(client, fake_client):
    svc = main.service
    lecture_id = _post_lecture(client).json()["lecture_id"]
    assert svc.unread_notes() == []  # noch keine fertigen Notizen
    fake_client.finished = True
    svc.poll_jobs()
    unread = svc.unread_notes()
    assert [(u["id"], u["is_update"]) for u in unread] == [(lecture_id, 0)]
    assert "Neue Notizen" in client.get("/").text

    client.get(f"/lectures/{lecture_id}")
    assert svc.unread_notes() == []
    assert "Neue Notizen" not in client.get("/").text

    # Neue Fassung, die fehlschlägt: erscheint unter „Braucht Aufmerksamkeit“
    main.settings.auto_submit = False
    try:
        client.post(f"/lectures/{lecture_id}/jobs")
    finally:
        main.settings.auto_submit = True
    att = svc.jobs_needing_attention()
    assert [(j["kind"], j["status"]) for j in att["jobs"]] == [("notes", "estimated")]
    home = client.get("/").text
    assert "Braucht Aufmerksamkeit" in home and "wartet auf Freigabe" in home

    # Freigeben und fertigstellen: gilt wieder als ungelesen, als neue Fassung
    svc.submit_job(att["jobs"][0]["id"])
    assert svc.jobs_needing_attention() == {"jobs": [], "running": 1}
    svc.poll_jobs()
    assert [(u["id"], u["is_update"]) for u in svc.unread_notes()] == [(lecture_id, 1)]
    assert "neue Fassung" in client.get("/").text


def test_migration_adds_columns(tmp_path):
    path = tmp_path / "alt.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE modules (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);"
        "CREATE TABLE lectures (id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL, title TEXT NOT NULL,"
        " source_filename TEXT NOT NULL, duration_sec REAL NOT NULL, segments_json TEXT NOT NULL,"
        " created_at TEXT NOT NULL, UNIQUE (module_id, source_filename));"
        "INSERT INTO modules VALUES (1, 'M', '2026-01-01');"
        "INSERT INTO lectures VALUES (1, 1, 'VL', 'VL.mp4', 60, '[]', '2026-01-01');"
        "INSERT INTO lectures VALUES (2, 1, 'VL2', 'VL2.mp4', 60, '[]', '2026-01-01');"
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, lecture_id INTEGER NOT NULL, kind TEXT NOT NULL DEFAULT 'notes',"
        " source_job_id INTEGER, source_ids TEXT, status TEXT NOT NULL, model TEXT NOT NULL,"
        " request_json TEXT NOT NULL, pages_json TEXT NOT NULL, input_tokens_est INTEGER NOT NULL,"
        " cost_est_usd REAL NOT NULL, batch_id TEXT, notes_md TEXT, warnings_json TEXT, error TEXT,"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
        "INSERT INTO jobs (id, lecture_id, status, model, request_json, pages_json, input_tokens_est, cost_est_usd,"
        " notes_md, created_at, updated_at) VALUES (7, 1, 'done', 'm', '{}', '[]', 1, 0.1, '# N', 'x', 'x');")
    conn.commit()
    conn.close()
    db = Database(path)
    with db.connect() as c:
        assert c.execute("SELECT exam_date FROM modules").fetchone()[0] is None
        assert [r[0] for r in c.execute("SELECT read_job_id FROM lectures ORDER BY id")] == [7, None]


def test_layout_navigation_and_module_tabs(client, fake_client, sample_pdf):
    _setup(client, fake_client, sample_pdf)
    module_id = main.service.get_or_create_module("Lineare Algebra")
    main.service.set_exam_date(module_id, date.today() + timedelta(days=12))

    # Hauptnavigation: aktiver Bereich und Zahl der heute zu lernenden Karten
    home = client.get("/").text
    assert 'href="/" class="on"' in home and '<span class="count" aria-label="3 zu lernen">3</span>' in home
    modules = client.get("/module").text
    assert 'href="/module" class="on"' in modules and "Lineare Algebra" in modules and "Klausur in 12 Tagen" in modules

    # Alle Modulseiten haben denselben Kopf mit Reitern; der passende Reiter ist markiert
    for path, label in (("", "Übersicht"), ("/glossar", "Glossar"), ("/concept-map", "Concept Map"),
                        ("/pruefungshinweise", "Prüfungshinweise"), ("/klausur", "Klausurvorbereitung"),
                        ("/materialien", "Materialien")):
        page = client.get(f"/modules/{module_id}{path}").text
        assert f'href="/modules/{module_id}{path}" class="on" aria-current="page">{label}</a>' in page, path
        assert "⏱ Klausur in 12 Tagen" in page and 'href="/module" class="on"' in page

    overview = client.get(f"/modules/{module_id}").text
    assert "Lernen starten" in overview and "3 Karten" in overview and "NEU" in overview
    lecture_id = main.service.unread_notes()[0]["id"]
    client.get(f"/lectures/{lecture_id}")
    assert "NEU" not in client.get(f"/modules/{module_id}").text

    # Skripte liegen jetzt unter „Materialien“, Upload führt dorthin zurück
    assert "Skript.pdf" in client.get(f"/modules/{module_id}/materialien").text
    assert "Dozenten-Materialien" not in overview


def test_learn_page_layout(client, fake_client, sample_pdf):
    _setup(client, fake_client, sample_pdf)
    module_id = main.service.get_or_create_module("Lineare Algebra")
    main.service.set_exam_date(module_id, date.today() + timedelta(days=12))
    page = client.get("/lernen?art=karte").text
    # Karte vor den Gesprächsknöpfen, Filter im Menü (mit Zähler für die zusätzliche Auswahl)
    assert page.index('id="answer"') < page.index('id="talk"') < page.index('id="check"')
    assert 'id="talk-type"' in page and 'id="talk-speak" hidden' in page
    assert 'id="filter-menu"' in page and '<span class="n">+1</span>' in page
    # Fortschritt: heute und bis zur Klausur
    assert "Lineare Algebra · Klausur in 12 Tagen" in page and "0 / 3" in page
    task = client.get("/lernen?art=aufgabe").text
    assert '<label for="check-photo"' in task and 'id="photo-row" hidden' in task and 'id="talk-type"' not in task
    # Nichts mehr fällig: „Geschafft“ und die Modulliste aufgeklappt
    main.settings.new_cards_per_day = 0
    try:
        done = client.get("/lernen").text
        assert "Geschafft für heute." in done and '<details class="card modules-box" open>' in done
    finally:
        main.settings.new_cards_per_day = 20
