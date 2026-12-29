import json

from app import main

from .test_api import _post_lecture, client  # noqa: F401  (Fixture)
from .test_exam import _finish_all
from .test_practice_exams import _finish, _jobs, _upload


def _prepare(client, fake_client, sample_pdf):
    """Modul mit Notizen, einer alten und einer neu erstellten Probeklausur."""
    lecture_id = _post_lecture(client).json()["lecture_id"]
    _finish_all(fake_client)
    old = _upload(client, sample_pdf).json()["practice_exam_id"]
    _finish(fake_client)
    r = client.post("/modules/1/probeklausuren/neu", data={"wuensche": ""}, follow_redirects=False)
    _finish(fake_client)
    return lecture_id, old, int(r.headers["location"].rsplit("/", 1)[1])


def test_needs_practice_exam(client):
    main.service.get_or_create_module("Lineare Algebra")
    page = client.get("/modules/1/lernseite").text
    assert "Dafür braucht es zuerst eine" in page and "Lernseite erstellen</button>" not in page
    assert client.post("/modules/1/lernseite", data={}).status_code == 400
    assert client.get("/modules/1/lernseite.md").status_code == 404
    assert client.get("/modules/99/lernseite").status_code == 404


def test_create_learnpage(client, fake_client, sample_pdf):
    lecture_id, old, new = _prepare(client, fake_client, sample_pdf)
    page = client.get("/modules/1/lernseite").text
    assert page.count(" checked>") == 2  # voreingestellt: alle Klausuren
    assert f"/modules/1/lernseite?klausur={new}#neu" in client.get(f"/probeklausuren/{new}").text
    page = client.get(f"/modules/1/lernseite?klausur={new}").text
    assert page.count(" checked>") == 1 and f'value="{new}" checked>' in page

    fake_client.finished = False
    r = client.post("/modules/1/lernseite", data={"klausuren": [old, new], "wuensche": "Eigenwerte <von vorn>"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/modules/1/lernseite"
    [job] = _jobs("learnpage")
    assert job["module_id"] == 1 and job["lecture_id"] is None and job["status"] == "submitted"
    assert json.loads(job["source_ids"]) == {
        "klausuren": [{"id": old, "code": "K1", "title": "Klausur WS 2023/24"},
                      {"id": new, "code": "P1", "title": "Probeklausur 1"}],
        "vorlesungen": [lecture_id], "wunsch": "Eigenwerte <von vorn>"}
    content = fake_client.messages.batches.created[-1][0]["params"]["messages"][0]["content"]
    assert '<vorlage kuerzel="K1"' in content and '<probeklausur kuerzel="P1" titel="Probeklausur 1">' in content
    assert "Prüfvermerk – vermutlich fehlerhaft" in content and 'kuerzel="V1"' in content
    assert "Eigenwerte &lt;von vorn&gt;" in content and "<schwachstellen>" not in content
    page = client.get("/modules/1/lernseite").text
    assert "in Arbeit" in page and "Lernseite erstellen</button>" not in page

    done = []
    main.service.on_learnpage_done.append(done.append)
    try:
        _finish(fake_client)
    finally:
        main.service.on_learnpage_done.remove(done.append)
    assert [j["id"] for j in done] == [job["id"]]
    page = client.get("/modules/1/lernseite").text
    assert f'href="/lectures/{lecture_id}#t-40">V1 00:00:40</a>' in page
    assert '<a href="#abschnitt-2">Eigenwerte</a>' in page and 'id="abschnitt-2"' in page
    assert "callout-question" in page and f'href="/probeklausuren/{old}"' in page
    assert "Zeitstempel [V1 09:00:00] liegt hinter dem Ende" in page
    md = client.get("/modules/1/lernseite.md").text
    assert md.startswith("> **Klausuren:** K1 = Klausur WS 2023/24 · P1 = Probeklausur 1\n>\n> **Vorlesungen:** V1 = VL 01")
    assert "(Lernseite)" in client.get("/kosten").text and "💡 Lernseite" in client.get("/modules/1").text

    # Zweite Fassung nur zu einer Klausur; die erste bleibt abrufbar, auch wenn ihre Klausur gelöscht ist
    client.post("/modules/1/lernseite", data={"klausuren": [new]})
    _finish(fake_client)
    assert "Alle Fassungen (2)" in client.get("/modules/1/lernseite").text
    client.post(f"/probeklausuren/{old}/loeschen")
    page = client.get(f"/modules/1/lernseite?fassung={job['id']}").text
    assert "K1 Klausur WS 2023/24" in page and f'href="/probeklausuren/{old}"' not in page
    assert client.get("/modules/1/lernseite?fassung=9999").status_code == 404


def test_weak_spots_and_blocked_budget(client, fake_client, sample_pdf, monkeypatch):
    _, old, _ = _prepare(client, fake_client, sample_pdf)
    monkeypatch.setattr(main.service, "weak_spots", lambda module_id: ["Eigenwerte – 2/12 Punkte: Vorzeichen"])
    monkeypatch.setattr(main.settings, "monthly_budget_usd", 0.01)
    client.post("/modules/1/lernseite", data={"klausuren": [old]})
    [job] = _jobs("learnpage")
    content = json.loads(job["request_json"])["messages"][0]["content"]
    assert job["status"] == "blocked" and "<schwachstellen>\n- Eigenwerte – 2/12 Punkte: Vorzeichen\n" in content
    page = client.get("/modules/1/lernseite").text
    assert "Budget reicht nicht" in page and "Jetzt starten" in page
    home = client.get("/").text
    assert "Lernseite" in home and "/modules/1/lernseite" in home  # auf „Heute“ sichtbar


def test_truncated_is_retried_with_higher_limit(client, fake_client, sample_pdf, monkeypatch):
    _, old, _ = _prepare(client, fake_client, sample_pdf)
    monkeypatch.setattr(main.settings, "monthly_budget_usd", 50)
    client.post("/modules/1/lernseite", data={"klausuren": [old]})
    fake_client.stop_reason = "max_tokens"
    main.service.poll_jobs()
    first, second = _jobs("learnpage")
    assert first["status"] == "failed" and "automatisch neu" in first["error"]
    assert json.loads(second["request_json"])["max_tokens"] == 96000 and second["module_id"] == 1
    fake_client.stop_reason = "end_turn"
    main.service.poll_jobs()
    assert len(main.service.module_learnpages(1)["pages"]) == 1
