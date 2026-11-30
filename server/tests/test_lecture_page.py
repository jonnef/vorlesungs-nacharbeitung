"""Vorlesungsseite: Kopf, Inhaltsverzeichnis, Quellen-Chips, „Diese VL lernen“, mitgelieferte Bibliotheken."""

from datetime import date

from app import main

from .test_api import AUTH, client  # noqa: F401  (Fixture)
from .test_cards import _finish_notes_and_cards, _setup

NOTES = ("# VL 01\n\nEinleitung [00:00:10].\n\n## Eigenwerte\n- Definition [00:00:10] [Skript S. 1]\n"
         "### Berechnung\n- Formel\n## Ausblick\n- Mehr")


def test_lecture_page_layout(client, fake_client, sample_pdf):
    fake_client.notes = NOTES
    lecture_id = _setup(client, fake_client, sample_pdf)
    page = client.get(f"/lectures/{lecture_id}").text
    # Titel nur einmal (als Seitentitel), nicht noch einmal als erste Überschrift der Notizen
    notes = page[page.index('<article class="card notes">'):page.index("</article>")]
    assert page.count("<h1>VL 01</h1>") == 1 and "<h1>" not in notes and notes.count("<p>Einleitung") == 1
    # Inhaltsverzeichnis mit Sprungmarken
    assert '<h2 id="abschnitt-1">Eigenwerte</h2>' in page and '<h3 id="abschnitt-2">Berechnung</h3>' in page
    assert 'href="#abschnitt-1" class="l2" data-target="abschnitt-1">Eigenwerte</a>' in page
    assert 'class="l3" data-target="abschnitt-2">Berechnung</a>' in page and "Inhalt (2 Themen)" in page
    # Quellen als Chips; Zeitstempel springen ins Transkript
    assert '<span class="src"><span class="ts" data-t="10"' in page and ">Skript S. 1</button></span>" in page
    # Kopf: Status, Karten, Aktionen; Kasten mit Lernstand und Link zum Lernen nur dieser Vorlesung
    assert "✓ fertig" in page and "3 Karten" in page and "↓ Markdown" in page and "Notizen neu erstellen" in page
    assert f'href="/lernen?vorlesung={lecture_id}">Diese VL lernen</a>' in page
    assert 'href="/modules/1">Lineare Algebra</a>' in page


def test_learn_single_lecture(client, fake_client, sample_pdf):
    first = _setup(client, fake_client, sample_pdf)
    client.post("/api/modules/Lineare Algebra/lectures", headers=AUTH, json={
        "title": "VL 02", "source_filename": "VL02.mp4", "duration_sec": 3600,
        "segments": [{"start": 0.0, "end": 8.0, "text": "Fourier-Reihen."}]})
    _finish_notes_and_cards(fake_client)
    svc, today = main.service, date.today()
    assert svc.learning_counts(today)["total"] == 6
    assert svc.learning_counts(today, lecture_id=first)["total"] == 3
    assert svc.next_card(today, lecture_id=first)["lecture_id"] == first

    page = client.get(f"/lernen?vorlesung={first}").text
    assert "Nur VL 01" in page and f'name="vorlesung" value="{first}"' in page
    assert "Im Stapel <strong>3</strong>" in page
    card = svc.next_card(today, lecture_id=first)
    r = client.post(f"/lernen/{card['id']}/bewerten", data={"grade": "3", "vorlesung": str(first)}, follow_redirects=False)
    assert r.headers["location"] == f"/lernen?modul=1&vorlesung={first}"
    # Unbekannte Vorlesung wird ignoriert
    assert "Nur " not in client.get("/lernen?vorlesung=9999").text


def test_vendored_libraries_are_served(client):
    for path in ("/static/vendor/katex/katex.min.js", "/static/vendor/katex/katex.min.css",
                 "/static/vendor/katex/fonts/KaTeX_Main-Regular.woff2", "/static/vendor/mermaid/mermaid.min.js",
                 "/static/vendor/cytoscape/cytoscape.min.js"):
        assert client.get(path).status_code == 200, path
    for page in ("/modules/1/glossar", "/lernen"):
        assert "cdn.jsdelivr.net" not in client.get(page).text
