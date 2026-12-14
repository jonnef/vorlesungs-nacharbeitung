import base64
import io
import time

from PIL import Image

from app import main, practice_exams

from .test_api import client  # noqa: F401  (Fixture)
from .test_practice_exams import _finish, _upload


def _photo() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _exam(client, fake_client, sample_pdf) -> int:
    """Neu erstellte Probeklausur mit Aufgabe 1 (12 Punkte) und Aufgabe 2 (8 Punkte)."""
    _upload(client, sample_pdf)
    _finish(fake_client)
    fake_client.finished = False
    pe_id = main.service.create_new_practice_exam(1)
    _finish(fake_client)
    return pe_id


def _wait(client, attempt_id, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        s = client.get(f"/versuche/{attempt_id}/status").json()
        if s["status"] != "korrektur":
            return s
        time.sleep(0.05)
    raise AssertionError("Korrektur nicht fertig geworden")


def test_split_tasks_and_slots():
    md = ("# K\n\n## Aufgabe 1: A (12 Punkte)\n\nText\n\n> [!solution]- Musterlösung\n> L1\n>\n> **Bewertung:** 6+6\n\n"
          "## Aufgabe 2: B (7,5 Punkte)\n\nFrage?\n\n## Stil dieser Klausur\n\nKurz.\n")
    tasks = practice_exams.split_tasks(md)
    assert [(t["heading"], t["points"], t["text"], t["solution"]) for t in tasks] == [
        ("Aufgabe 1: A (12 Punkte)", 12.0, "Text", "L1\n\n**Bewertung:** 6+6"),
        ("Aufgabe 2: B (7,5 Punkte)", 7.5, "Frage?", "")]
    slotted = practice_exams.with_answer_slots(md)
    assert slotted.index("ANTWORTFELD-0") < slotted.index("> [!solution]")
    assert slotted.index("Frage?") < slotted.index("ANTWORTFELD-1") < slotted.index("## Stil")
    assert practice_exams.max_points({"points": None}) == 10


def test_answer_check_and_submit(client, fake_client, sample_pdf):
    pe_id = _exam(client, fake_client, sample_pdf)
    page = client.get(f"/probeklausuren/{pe_id}").text
    assert page.count('class="pe-answer"') == 2 and "Jetzt prüfen" in page and "Abgeben" in page

    att = client.post(f"/probeklausuren/{pe_id}/versuch", json={"timer": True}).json()
    a = att["id"]
    assert att["timer_start"] and att["timer_min"] == 60
    assert client.post(f"/probeklausuren/{pe_id}/versuch", json={}).json()["id"] == a  # derselbe offene Versuch

    # Aufgabe 1 getippt, sofort prüfen
    assert client.post(f"/versuche/{a}/aufgaben/0/antwort", json={"text": "lambda = 4 und 5"}).json() == {"ok": True}
    r = client.post(f"/versuche/{a}/aufgaben/0/pruefen").json()
    assert "12 / 12 Punkte" in r["html"] and "Richtig" in r["html"]  # 99 Punkte werden auf 12 begrenzt
    assert main.service.attempt(a)["answers"][0]["checked"] is True

    # Aufgabe 2 als Foto
    photo = client.post(f"/versuche/{a}/aufgaben/1/fotos", json={"image": _photo()}).json()
    assert client.get(f"/versuche/{a}/fotos/{photo['name']}").headers["content-type"] == "image/jpeg"
    assert client.get(f"/versuche/{a}/fotos/..%2Fapp.db").status_code == 404
    assert client.post(f"/versuche/{a}/aufgaben/1/fotos", json={"image": "data:image/png;base64,kaputt"}).status_code == 400

    page = client.get(f"/probeklausuren/{pe_id}").text  # offener Versuch wird wieder angezeigt
    assert "lambda = 4 und 5" in page and photo["name"] in page and "12 / 12 Punkte" in page

    # Abgeben: Aufgabe 1 ist schon geprüft, nur Aufgabe 2 (Foto) wird korrigiert
    calls = len(fake_client.created)
    assert client.post(f"/versuche/{a}/abgeben").json() == {"ok": True, "aufgaben": 1}
    assert _wait(client, a)["status"] == "abgegeben"
    assert len(fake_client.created) == calls + 1
    image_call = fake_client.created[-1]["messages"][0]["content"]
    assert image_call[0]["type"] == "image" and "<erreichbare_punkte>8</erreichbare_punkte>" in image_call[-1]["text"]

    done = main.service.attempt(a)
    assert (done["points"], done["max_points"], done["percent"]) == (14, 20, 70)
    page = client.get(f"/probeklausuren/{pe_id}?versuch={a}").text
    assert "14 / 20 Punkte" in page and "70 %" in page and "Erster Fehler:" in page and "Neuer Versuch" in page
    assert "Zeile 2: Vorzeichen." in page and "<textarea data-text" not in page  # abgegeben: nur noch lesen
    assert client.post(f"/versuche/{a}/aufgaben/0/antwort", json={"text": "x"}).status_code == 400
    overview = client.get("/modules/1/probeklausuren").text
    assert "✓ bearbeitet ·" in overview and "14/20 P. (70 %)" in overview
    assert "Probeklausur korrigiert" in client.get("/kosten").text

    # Schwachstelle (2 von 8 Punkten) fließt in die nächste Probeklausur ein
    assert main.service.weak_spots(1) == ["Aufgabe 2: Begriffe (8 Punkte) – 2/8 Punkte: Zeile 2: Vorzeichen."]
    assert "Meine Schwachstellen gezielt üben" in client.get("/modules/1/probeklausuren").text
    client.post("/modules/1/probeklausuren/neu", data={"wuensche": "", "schwachstellen": "1"})
    content = fake_client.messages.batches.created[-1][0]["params"]["messages"][0]["content"]
    assert "<schwachstellen>\n- Aufgabe 2: Begriffe (8 Punkte) – 2/8 Punkte" in content
    client.post("/modules/1/probeklausuren/neu", data={"wuensche": ""})
    assert "<schwachstellen>" not in fake_client.messages.batches.created[-1][0]["params"]["messages"][0]["content"]

    # Nachhaken: Claude gibt recht → Punkte angepasst
    r = client.post(f"/versuche/{a}/aufgaben/1/besprechen",
                    json={"messages": [{"role": "user", "text": "Der Weg über die Spur ist doch auch richtig?"}]}).json()
    assert r["geaendert"] is True and r["punkte"] == 8 and "Spur" in r["antwort_html"]
    discuss = fake_client.created[-1]["messages"][0]["content"]
    assert '<korrektur punkte="2" bewertung="teilweise">' in discuss and "Gelesen: Ansatz" in discuss
    assert main.service.attempt(a)["points"] == 20 and main.service.weak_spots(1) == []
    assert "(nach Besprechung angepasst)" in client.get(f"/probeklausuren/{pe_id}?versuch={a}").text

    # Neuer Versuch: frische Seite ohne offenen Versuch; Versuch löschen entfernt die Fotos
    assert main.service.open_attempt(pe_id) is None
    photo_dir = main.settings.practice_photo_dir / str(a)
    assert photo_dir.exists()
    client.post(f"/versuche/{a}/loeschen")
    assert not photo_dir.exists() and main.service.attempts_of(pe_id) == []


def test_changed_answer_is_graded_again(client, fake_client, sample_pdf):
    pe_id = _exam(client, fake_client, sample_pdf)
    a = client.post(f"/probeklausuren/{pe_id}/versuch", json={}).json()["id"]
    assert main.service.attempt(a)["timer_start"] is None  # ohne „Klausur starten“ kein Countdown
    client.post(f"/versuche/{a}/aufgaben/0/antwort", json={"text": "erste Fassung"})
    client.post(f"/versuche/{a}/aufgaben/0/pruefen")
    client.post(f"/versuche/{a}/aufgaben/0/antwort", json={"text": "zweite Fassung"})
    att = main.service.attempt(a)
    assert att["answers"][0]["result"] and att["answers"][0]["checked"] is False
    assert 'class="stale"' in client.get(f"/probeklausuren/{pe_id}").text
    calls = len(fake_client.created)
    assert client.post(f"/versuche/{a}/abgeben").json()["aufgaben"] == 2
    _wait(client, a)
    assert len(fake_client.created) == calls + 1  # Aufgabe 2 ist leer: ohne Claude 0 Punkte
    assert "zweite Fassung" in fake_client.created[-1]["messages"][0]["content"][-1]["text"]
    done = main.service.attempt(a)
    assert done["answers"][1]["result"]["bewertung"] == "leer" and done["points"] == 12


def test_budget_and_errors(client, fake_client, sample_pdf):
    pe_id = _exam(client, fake_client, sample_pdf)
    a = client.post(f"/probeklausuren/{pe_id}/versuch", json={}).json()["id"]
    client.post(f"/versuche/{a}/aufgaben/0/antwort", json={"text": "x"})
    main.settings.monthly_budget_usd = 0.0
    r = client.post(f"/versuche/{a}/aufgaben/0/pruefen")
    assert r.status_code == 402 and "Monatsbudget" in r.json()["fehler"]
    r = client.post(f"/versuche/{a}/abgeben")
    assert r.status_code == 402 and main.service.attempt(a)["status"] == "offen"
    main.settings.monthly_budget_usd = 5.0
    assert client.post(f"/versuche/{a}/aufgaben/9/antwort", json={"text": "x"}).status_code == 400
    r = client.post(f"/versuche/{a}/aufgaben/1/besprechen", json={"messages": [{"role": "user", "text": "?"}]})
    assert r.status_code == 400 and "noch nicht korrigiert" in r.json()["fehler"]
    assert client.get("/versuche/9999/status").status_code == 404
