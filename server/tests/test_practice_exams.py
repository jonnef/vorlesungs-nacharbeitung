import json
import sqlite3

from app import main, practice_exams
from app.db import Database

from .test_api import AUTH, _post_lecture, client  # noqa: F401  (Fixture)
from .test_exam import _finish_all


def _upload(client, pdf, name="Klausur WS23.pdf"):
    with pdf.open("rb") as f:
        return client.post("/api/modules/Lineare Algebra/practice-exams", headers=AUTH,
                           files={"file": (name, f, "application/pdf")})


def _jobs(kind):
    with main.service.db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM jobs WHERE kind = ? ORDER BY id", (kind,))]


def _finish(fake_client):
    fake_client.finished = True
    main.service.poll_jobs()


def test_read_old_exam(client, fake_client, sample_pdf):
    r = _upload(client, sample_pdf)
    assert r.json()["created"] is True
    assert _upload(client, sample_pdf).json()["created"] is False  # gleiches PDF → kein Duplikat
    pe_id = r.json()["practice_exam_id"]

    [job] = _jobs("pexam_read")
    assert job["lecture_id"] is None and job["module_id"] and job["status"] == "submitted"
    request = fake_client.messages.batches.created[-1][0]["params"]
    document = request["messages"][0]["content"][0]
    assert document["type"] == "document" and document["source"]["media_type"] == "application/pdf"
    assert request["output_config"]["format"]["schema"] == practice_exams.READ_SCHEMA

    page = client.get(f"/probeklausuren/{pe_id}").text
    assert "Wird eingelesen" in page
    _finish(fake_client)

    pe = main.service.practice_exam(pe_id)
    assert pe["title"] == "Klausur WS 2023/24" and len(pe["data"]["aufgaben"]) == 2  # leere Aufgabe verworfen
    md = pe["markdown"]
    assert "*Bearbeitungszeit: 90 Minuten · Gesamtpunkte: 20 · Hilfsmittel: ein handbeschriebenes A4-Blatt*" in md
    assert "## Aufgabe 1: Eigenwerte (12 Punkte)" in md
    assert "> [!solution]- Musterlösung (von Claude erstellt)" in md and "> [!solution]- Lösung aus der Vorlage" in md
    assert pe["warnings"] == [
        "Die Aufgaben ergeben 18 Punkte, angegeben sind 20.",
        "Aufgabe 2: Die Lösung der Vorlage ist vermutlich fehlerhaft – Symmetrie reicht, ist aber nicht nötig: "
        "Es braucht eine Basis aus Eigenvektoren."]
    # Prüfung der Lösungen aus der Vorlage: Kennzeichnung und Prüfvermerk in der Lösung
    assert "> [!solution]- Lösung aus der Vorlage – ⚠ vermutlich fehlerhaft" in md
    assert "> **⚠ Prüfvermerk – vermutlich fehlerhaft:** Symmetrie reicht" in md
    request = fake_client.messages.batches.created[0][0]["params"]
    assert "Prüfe jede Lösung aus dem PDF" in request["system"]
    assert "loesung_pruefung" in request["output_config"]["format"]["schema"]["properties"]["aufgaben"]["items"]["required"]

    page = client.get(f"/probeklausuren/{pe_id}").text
    assert "Klausur starten" in page and 'data-minutes="90"' in page and "callout-solution" in page
    overview = client.get("/modules/1/probeklausuren").text
    assert "Klausur WS 2023/24" in overview and "2 Aufgaben" in overview and "Neue Probeklausur erstellen" in overview
    assert "⚠ 1 Lösung der Vorlage vermutlich fehlerhaft" in overview
    assert "Probeklausuren" in client.get("/modules/1").text
    assert client.get(f"/probeklausuren/{pe_id}.pdf").content == sample_pdf.read_bytes()
    assert "(Probeklausur eingelesen)" in client.get("/kosten").text

    # Neu einlesen legt einen weiteren Auftrag an
    assert client.post(f"/probeklausuren/{pe_id}/einlesen", follow_redirects=False).status_code == 303
    assert len(_jobs("pexam_read")) == 2


def test_rejects_invalid_pdf(client, tmp_path):
    bad = tmp_path / "kaputt.pdf"
    bad.write_bytes(b"kein PDF")
    r = _upload(client, bad, "kaputt.pdf")
    assert r.status_code == 400 and "kein lesbares PDF" in r.json()["detail"]


def test_new_practice_exam(client, fake_client, sample_pdf):
    main.service.get_or_create_module("Lineare Algebra")
    r = client.post("/modules/1/probeklausuren/neu", data={"wuensche": ""})
    assert r.status_code == 400  # weder Vorlage noch Notizen

    lecture_id = _post_lecture(client).json()["lecture_id"]
    _finish_all(fake_client)
    pe_old = _upload(client, sample_pdf).json()["practice_exam_id"]
    _finish(fake_client)

    r = client.post("/modules/1/probeklausuren/neu", data={"wuensche": "nur Eigenwerte, 60 Minuten"},
                    follow_redirects=False)
    assert r.status_code == 303
    pe_id = int(r.headers["location"].rsplit("/", 1)[1])
    [job] = _jobs("pexam_new")
    assert json.loads(job["source_ids"]) == {"probeklausur": pe_id, "vorlesungen": [lecture_id], "vorlagen": [pe_old]}
    content = fake_client.messages.batches.created[-1][0]["params"]["messages"][0]["content"]
    assert '<vorlage kuerzel="K1" titel="Klausur WS 2023/24">' in content and "Lösung:" in content
    assert "Prüfvermerk – vermutlich fehlerhaft:** Symmetrie reicht" in content  # Korrektur geht mit
    assert 'kuerzel="V1"' in content and "<wuensche>\nnur Eigenwerte, 60 Minuten\n</wuensche>" in content
    assert "<bisherige_probeklausuren>" not in content
    _finish(fake_client)

    pe = main.service.practice_exam(pe_id)
    assert pe["title"] == "Probeklausur 1" and pe["markdown"].startswith("# Probeklausur 1 – Lineare Algebra")
    assert pe["warnings"] == ["Zeitstempel [V1 09:00:00] liegt hinter dem Ende von „VL 01“."]
    page = client.get(f"/probeklausuren/{pe_id}").text
    assert f'href="/lectures/{lecture_id}#t-40">V1 00:00:40</a>' in page and 'data-minutes="60"' in page
    md = client.get(f"/probeklausuren/{pe_id}.md")
    assert md.headers["content-disposition"].startswith("attachment")
    assert md.text.startswith("> **Vorlesungen:** V1 = VL 01\n\n# Probeklausur 1")
    assert "(Probeklausur erstellt)" in client.get("/kosten").text

    # Die zweite kennt die Aufgaben der ersten und bekommt die nächste Nummer
    client.post("/modules/1/probeklausuren/neu", data={"wuensche": ""})
    content = fake_client.messages.batches.created[-1][0]["params"]["messages"][0]["content"]
    assert "<bisherige_probeklausuren>\nProbeklausur 1:\n- Aufgabe 1: Eigenwerte (12 Punkte)" in content
    assert "<wuensche>" not in content
    _finish(fake_client)
    titles = [p["title"] for p in main.service.module_practice_exams(1) if p["origin"] == "erstellt"]
    assert titles == ["Probeklausur 2", "Probeklausur 1"]

    # Für den Watcher: alle fertigen als Markdown
    items = client.get("/api/modules/Lineare Algebra/practice-exams", headers=AUTH).json()["items"]
    assert {i["origin"] for i in items} == {"original", "erstellt"} and len(items) == 3
    assert client.get("/api/modules/Unbekannt/practice-exams", headers=AUTH).json() == {"items": []}

    # Löschen
    assert client.post(f"/probeklausuren/{pe_old}/loeschen", follow_redirects=False).status_code == 303
    assert client.get(f"/probeklausuren/{pe_old}").status_code == 404
    assert len(main.service.module_practice_exams(1)) == 2


def test_old_exams_feed_exam_preparation(client, fake_client, sample_pdf):
    lecture_id = _post_lecture(client).json()["lecture_id"]
    _finish_all(fake_client)
    assert len(_jobs("exam")) == 1

    pe_id = _upload(client, sample_pdf).json()["practice_exam_id"]
    main.service.ensure_exam_jobs()  # wartet, solange die Klausur eingelesen wird
    assert len(_jobs("exam")) == 1
    _finish(fake_client)
    main.service.ensure_exam_jobs()
    exams = _jobs("exam")
    assert len(exams) == 2
    read_job = _jobs("pexam_read")[-1]["id"]
    assert json.loads(exams[-1]["source_ids"])[-1] == ["K", pe_id, read_job]
    content = json.loads(exams[-1]["request_json"])["messages"][0]["content"]
    assert '<altklausur kuerzel="K1" titel="Klausur WS 2023/24">' in content and "(12 P.) · Rechenaufgabe" in content
    _finish(fake_client)
    assert [l["id"] for l in main.service.module_exam(1)["lectures"]] == [lecture_id]  # ohne den K-Eintrag
    main.service.ensure_exam_jobs()  # nichts Neues
    assert len(_jobs("exam")) == 2


def test_blocked_job_needs_attention(client, fake_client, sample_pdf):
    main.settings.monthly_budget_usd = 0.0
    pe_id = _upload(client, sample_pdf).json()["practice_exam_id"]
    [job] = _jobs("pexam_read")
    assert job["status"] == "blocked"
    home = client.get("/").text
    assert "Probeklausur einlesen" in home and "/modules/1/probeklausuren" in home
    main.settings.monthly_budget_usd = 5.0
    r = client.post(f"/jobs/{job['id']}/submit", data={"back": f"/probeklausuren/{pe_id}"}, follow_redirects=False)
    assert r.headers["location"] == f"/probeklausuren/{pe_id}" and _jobs("pexam_read")[0]["status"] == "submitted"
    assert "Probeklausur einlesen" not in client.get("/").text


def test_truncated_new_exam_is_retried(client, fake_client, sample_pdf):
    _upload(client, sample_pdf)
    _finish(fake_client)
    fake_client.finished = False
    main.service.create_new_practice_exam(1)
    fake_client.stop_reason = "max_tokens"
    _finish(fake_client)
    first, retry = _jobs("pexam_new")
    assert first["status"] == "failed" and "automatisch neu" in first["error"]
    assert json.loads(retry["request_json"])["max_tokens"] == 2 * main.settings.practice_exam_new_max_tokens
    assert retry["module_id"] == first["module_id"] and retry["source_ids"] == first["source_ids"]
    fake_client.stop_reason = "end_turn"


def test_migration_allows_jobs_without_lecture(tmp_path):
    """Ältere Datenbank: jobs.lecture_id NOT NULL, ohne module_id – Daten und Verweise bleiben erhalten."""
    path = tmp_path / "alt.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE modules (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
        CREATE TABLE lectures (id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL REFERENCES modules(id),
            title TEXT NOT NULL, source_filename TEXT NOT NULL, duration_sec REAL NOT NULL,
            segments_json TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE jobs (id INTEGER PRIMARY KEY, lecture_id INTEGER NOT NULL REFERENCES lectures(id) ON DELETE CASCADE,
            status TEXT NOT NULL, model TEXT NOT NULL, request_json TEXT NOT NULL, pages_json TEXT NOT NULL,
            input_tokens_est INTEGER NOT NULL, cost_est_usd REAL NOT NULL, batch_id TEXT, notes_md TEXT,
            warnings_json TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE usage_log (id INTEGER PRIMARY KEY, job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
            model TEXT NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
            cache_creation_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cost_usd REAL NOT NULL,
            created_at TEXT NOT NULL);
        INSERT INTO modules VALUES (1, 'LA', 'x');
        INSERT INTO lectures VALUES (7, 1, 'VL 01', 'VL01.mp4', 60, '[]', 'x');
        INSERT INTO jobs VALUES (3, 7, 'done', 'm', '{}', '[]', 1, 0.1, NULL, '# N', '[]', NULL, 'x', 'x');
        INSERT INTO usage_log VALUES (1, 3, 'm', 1, 1, 0, 0, 0.1, 'x');
    """)
    conn.close()

    db = Database(path)
    with db.connect() as conn:
        cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(jobs)")}
        assert not cols["lecture_id"]["notnull"] and "module_id" in cols
        job = dict(conn.execute("SELECT * FROM jobs").fetchone())
        assert job["id"] == 3 and job["module_id"] == 1 and job["notes_md"] == "# N" and job["kind"] == "notes"
        assert conn.execute("SELECT job_id FROM usage_log").fetchone()[0] == 3
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        conn.execute("INSERT INTO jobs (module_id, kind, status, model, request_json, pages_json, input_tokens_est,"
                     " cost_est_usd, created_at, updated_at) VALUES (1, 'pexam_new', 'done', 'm', '{}', '[]', 1, 0, 'x', 'x')")
        conn.execute("DELETE FROM lectures WHERE id = 7")  # Fremdschlüssel greifen weiterhin
        assert [r[0] for r in conn.execute("SELECT kind FROM jobs")] == ["pexam_new"]
    Database(path)  # zweiter Start: nichts mehr umzubauen
