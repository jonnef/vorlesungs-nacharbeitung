from reportlab.pdfgen import canvas

from app import main

from .test_api import client  # noqa: F401  (Fixture)
from .test_practice_exams import _finish, _upload


def _pdf(tmp_path, name, text):
    path = tmp_path / name
    c = canvas.Canvas(str(path))
    c.drawString(72, 720, text)
    c.showPage()
    c.save()
    return path


def _titles():
    return [p["title"] for p in reversed(main.service.module_practice_exams(1)) if p["origin"] == "original"]


def test_same_titles_are_numbered_and_renamable(client, fake_client, tmp_path):
    # Die Attrappe liefert für jede Klausur denselben Titel vom Deckblatt
    first = _upload(client, _pdf(tmp_path, "a.pdf", "Klausur A"), "a.pdf").json()["practice_exam_id"]
    _finish(fake_client)
    assert _titles() == ["Klausur WS 2023/24"]  # allein: ohne Nummer
    fake_client.finished = False
    second = _upload(client, _pdf(tmp_path, "b.pdf", "Klausur B"), "b.pdf").json()["practice_exam_id"]
    assert _titles() == ["Klausur WS 2023/24", "b"]  # noch nicht eingelesen: Dateiname
    _finish(fake_client)
    _upload(client, _pdf(tmp_path, "c.pdf", "Klausur C"), "c.pdf")
    _finish(fake_client)
    assert _titles() == ["Klausur WS 2023/24 (1)", "Klausur WS 2023/24 (2)", "Klausur WS 2023/24 (3)"]
    page = client.get("/modules/1/probeklausuren").text
    assert "Klausur WS 2023/24 (2)" in page and "Umbenennen" in client.get(f"/probeklausuren/{second}").text

    # Umbenennen: bleibt so, die übrigen werden neu durchgezählt; neu einlesen überschreibt den Namen nicht
    client.post(f"/probeklausuren/{second}/umbenennen", data={"titel": "  Mathe   WS 23 "})
    assert _titles() == ["Klausur WS 2023/24 (1)", "Mathe WS 23", "Klausur WS 2023/24 (2)"]
    client.post(f"/probeklausuren/{second}/einlesen")
    _finish(fake_client)
    assert _titles()[1] == "Mathe WS 23"
    # Vorlagen im Prompt tragen die Titel aus der App
    assert [t["data"]["titel"] for t in main.service.practice_exam_templates(1)] == _titles()

    # Leerer Titel: wieder automatisch
    client.post(f"/probeklausuren/{second}/umbenennen", data={"titel": ""})
    assert _titles() == ["Klausur WS 2023/24 (1)", "Klausur WS 2023/24 (2)", "Klausur WS 2023/24 (3)"]
    main.service.delete_practice_exam(first)
    assert _titles() == ["Klausur WS 2023/24 (1)", "Klausur WS 2023/24 (2)"]


def test_progress_in_list_and_tile(client, fake_client, sample_pdf):
    pe_id = _upload(client, sample_pdf).json()["practice_exam_id"]
    _finish(fake_client)
    assert "noch nicht bearbeitet" in client.get("/modules/1/probeklausuren").text
    assert "bearbeitet · 0 erstellt, 1 alte Klausur" in client.get("/modules/1").text

    a = client.post(f"/probeklausuren/{pe_id}/versuch", json={}).json()["id"]
    assert "noch nicht bearbeitet" in client.get("/modules/1/probeklausuren").text  # leerer Versuch zählt nicht
    client.post(f"/versuche/{a}/aufgaben/0/antwort", json={"text": "lambda = 1 und 3"})
    assert "angefangen" in client.get("/modules/1/probeklausuren").text

    client.post(f"/versuche/{a}/abgeben")
    from .test_practice_attempts import _wait
    _wait(client, a)
    page = client.get("/modules/1/probeklausuren").text
    assert "✓ bearbeitet ·" in page and "12/18 P. (67 %)" in page  # 12 + 0 (Aufgabe 2 leer) von 12 + 6

    # Zweiter Versuch: Anzahl und bestes Ergebnis
    b = client.post(f"/probeklausuren/{pe_id}/versuch", json={}).json()["id"]
    for i, text in enumerate(["lambda = 1 und 3", "Basis aus Eigenvektoren"]):
        client.post(f"/versuche/{b}/aufgaben/{i}/antwort", json={"text": text})
    client.post(f"/versuche/{b}/abgeben")
    _wait(client, b)
    summary = main.service.attempt_summary(pe_id)
    assert summary["count"] == 2 and summary["best"]["percent"] == 100 and not summary["started"]
    assert "2× · bestes 100 %" in client.get("/modules/1/probeklausuren").text
    assert "1<span class=\"s\"> / 1</span>" in client.get("/modules/1").text
