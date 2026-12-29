import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

# Vor dem Import der App: Daten in ein temporäres Verzeichnis, Token setzen, kein Auto-Polling.
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="vorlesung-test-")
os.environ["API_TOKEN"] = "test-token"
os.environ["POLL_INTERVAL_SEC"] = "3600"
os.environ["MONTHLY_BUDGET_USD"] = "5"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class FakeBatches:
    def __init__(self, parent):
        self.parent = parent
        self.created = []

    def create(self, requests):
        self.created.append(requests)
        return SimpleNamespace(id=f"msgbatch_{len(self.created)}")

    def retrieve(self, batch_id):
        return SimpleNamespace(processing_status="ended" if self.parent.finished else "in_progress")

    def results(self, batch_id):
        idx = int(batch_id.split("_")[1]) - 1
        request = self.created[idx][0]
        is_glossary = "format" in request["params"].get("output_config", {})
        system = request["params"]["system"]
        is_exam = "Klausurvorbereitung" in system
        is_hints = "AUSDRÜCKLICH über die Klausur" in system
        is_cardcheck = "räumst die Lernkarten" in system
        is_cards = "Wiederholung in wachsenden Abständen" in system
        is_conceptmap = "Concept Map" in system
        is_pexam_read = "Du liest eine alte Klausur" in system
        is_pexam_new = "neue Probeklausur zu einem Modul" in system
        is_learnpage = "Erstelle jetzt die Lernseite" in str(request["params"]["messages"])
        text = (self.parent.learnpage_md if is_learnpage else self.parent.pexam_read_json if is_pexam_read else self.parent.pexam_new_md if is_pexam_new
                else self.parent.cardcheck_answer(request["params"]) if is_cardcheck
                else self.parent.conceptmap_json if is_conceptmap else self.parent.cards_json if is_cards
                else self.parent.hints_json if is_hints else self.parent.glossary_json if is_glossary
                else self.parent.exam_md if is_exam else self.parent.notes)
        msg = SimpleNamespace(
            model="claude-opus-5",
            stop_reason=self.parent.stop_reason,
            content=[
                SimpleNamespace(type="thinking", thinking=""),
                SimpleNamespace(type="text", text=text),
            ],
            usage=SimpleNamespace(input_tokens=10_000, output_tokens=4_000,
                                  cache_creation_input_tokens=0, cache_read_input_tokens=0),
        )
        yield SimpleNamespace(custom_id=request["custom_id"], result=SimpleNamespace(type="succeeded", message=msg))


class FakeClient:
    def __init__(self):
        self.finished = False
        self.stop_reason = "end_turn"
        self.notes = "# Notizen\n- Punkt [00:00:10] [Skript S. 1]\n- Falsch [09:00:00] [Skript S. 99]"
        self.glossary_json = json.dumps({"eintraege": [
            {"begriff": "Eigenwert", "art": "Begriff", "definition": "Skalar $\\lambda$ mit $Av = \\lambda v$.",
             "formel": "Av = \\lambda v", "zeitstempel": ["00:00:10", "09:00:00"], "seiten": ["Skript S. 1", "Skript S. 99"]},
            {"begriff": "Ähnlichkeit", "art": "Satz", "definition": "Ähnliche Matrizen haben dieselben Eigenwerte.",
             "formel": "", "zeitstempel": [], "seiten": []},
        ]})
        self.exam_md = ("# Klausurvorbereitung – Lineare Algebra\n\n## Vom Dozenten ausdrücklich genannt\n"
                        "- Eigenwerte kommen dran [V1 00:00:40]\n- Falsch [V9 00:00:10] und [V1 05:00:00]\n\n"
                        "## Checkliste\n- [ ] Eigenwerte üben")
        self.hints_json = json.dumps({"hinweise": [
            {"art": "klausurrelevant", "thema": "Klausur", "zitat": "Das kommt garantiert in der Klausur.",
             "zeitstempel": "00:00:40", "seiten": ["Skript S. 1", "Skript S. 99"], "erlaeuterung": "Wird geprüft."},
            {"art": "typischer_fehler", "thema": "Erfunden", "zitat": "Das hat der Dozent so nie gesagt.",
             "zeitstempel": "00:00:08", "seiten": [], "erlaeuterung": ""},
            {"art": "klausurrelevant", "thema": "Zu spät", "zitat": "Heute geht es um Eigenwerte.",
             "zeitstempel": "05:00:00", "seiten": [], "erlaeuterung": ""},
        ]})
        self.cards_json = json.dumps({"eintraege": [
            {"art": "karte", "thema": "Eigenwerte", "taschenrechner": False,
             "varianten": [{"vorderseite": "Was ist ein Eigenwert?", "rueckseite": "Ein $\\lambda$ mit $Av = \\lambda v$.",
                            "ergebnis": ""}, {"vorderseite": "Überzählig", "rueckseite": "x", "ergebnis": ""}],
             "zeitstempel": ["00:00:10", "09:00:00"], "seiten": ["Skript S. 1", "Skript S. 99"]},
            {"art": "aufgabe", "thema": "Eigenwerte berechnen", "taschenrechner": False,
             "varianten": [{"vorderseite": f"Eigenwerte von $\\mathrm{{diag}}({a},{b})$?",
                            "rueckseite": "Diagonalmatrix: Eigenwerte stehen auf der Diagonale.",
                            "ergebnis": f"$\\lambda = {a}, {b}$"} for a, b in ((1, 2), (3, 4), (5, 6))],
             "zeitstempel": [], "seiten": []},
            {"art": "aufgabe", "thema": "Logarithmus", "taschenrechner": True,
             "varianten": [{"vorderseite": "Berechne $\\ln 7$.", "rueckseite": "Mit dem Taschenrechner.",
                            "ergebnis": "1,9459"}], "zeitstempel": [], "seiten": []},
            {"art": "karte", "thema": "Leer", "taschenrechner": False, "varianten": [], "zeitstempel": [], "seiten": []},
        ]})
        self.conceptmap_json = json.dumps({
            "knoten": [{"begriff": "Eigenwert", "gruppe": "Eigenwerte"}, {"begriff": "Erfunden", "gruppe": "X"}],
            "kanten": [
                {"von": "Ähnlichkeit", "nach": "eigenwert", "art": "verwendet", "beschriftung": "erhält die"},
                {"von": "Ähnlichkeit", "nach": "Eigenwert", "art": "verwandt", "beschriftung": "doppelt"},
                {"von": "Eigenwert", "nach": "Eigenwert", "art": "verwandt", "beschriftung": "Schleife"},
                {"von": "Eigenwert", "nach": "Erfunden", "art": "teil", "beschriftung": "unbekannt"},
            ]})
        self.pexam_read_json = json.dumps({
            "titel": "Klausur WS 2023/24", "bearbeitungszeit_min": 90, "gesamtpunkte": 20,
            "hilfsmittel": "ein handbeschriebenes A4-Blatt", "hinweise": "Begründen Sie alle Antworten.",
            "aufgaben": [
                {"nr": "1", "titel": "Eigenwerte", "thema": "Eigenwerte", "typ": "Rechenaufgabe", "punkte": 12,
                 "aufgabe": "Berechnen Sie die Eigenwerte von $A = \\begin{pmatrix}2&1\\\\1&2\\end{pmatrix}$.",
                 "loesung_aus_vorlage": False, "loesung": "$\\lambda_1 = 1$, $\\lambda_2 = 3$.",
                 "loesung_pruefung": "korrekt", "pruefung_hinweis": ""},
                {"nr": "2", "titel": "Begriffe", "thema": "Diagonalisierbarkeit", "typ": "Verständnisfrage",
                 "punkte": 6, "aufgabe": "Erläutern Sie, wann eine Matrix diagonalisierbar ist.",
                 "loesung_aus_vorlage": True, "loesung": "Wenn sie symmetrisch ist.",
                 "loesung_pruefung": "fehlerhaft",
                 "pruefung_hinweis": "Symmetrie reicht, ist aber nicht nötig: Es braucht eine Basis aus Eigenvektoren."},
                {"nr": "3", "titel": "Leer", "thema": "", "typ": "", "punkte": 0, "aufgabe": "  ",
                 "loesung_aus_vorlage": False, "loesung": "", "loesung_pruefung": "eigene_loesung",
                 "pruefung_hinweis": ""},
            ],
            "stil": "Kurze Aufgaben, „Berechnen Sie …“, „Erläutern Sie …“."})
        self.pexam_new_md = ("# Probeklausur – Lineare Algebra\n\n"
                             "*Bearbeitungszeit: 60 Minuten · Gesamtpunkte: 20 · Hilfsmittel: keine*\n\n"
                             "## Aufgabe 1: Eigenwerte (12 Punkte)\n\nBerechnen Sie die Eigenwerte von diag(4, 5).\n\n"
                             "> [!solution]- Musterlösung und Bewertung\n> 4 und 5.\n>\n"
                             "> **Quellen:** [V1 00:00:40], angelehnt an K1 Aufgabe 1\n\n"
                             "## Aufgabe 2: Begriffe (8 Punkte)\n\nWas ist ein Eigenvektor? [V1 09:00:00]\n")
        self.learnpage_md = ("# Lernseite – Lineare Algebra\n\nFang mit Eigenwerten an.\n\n## Überblick\n\n"
                             "| Thema | Kommt vor in |\n|---|---|\n| Eigenwerte | K1 Aufgabe 1 |\n\n"
                             "## Eigenwerte\n\n### Worum es geht\n\nRichtungen, die bleiben. [V1 00:00:40]\n\n"
                             "> [!question]- Kontrollfrage: Eigenwerte von diag(7, 9)?\n> 7 und 9.\n\n"
                             "## Bevor du anfängst\n\n- [ ] Ich kann Eigenwerte berechnen. [V1 09:00:00]")
        self.counted = []
        self.messages = SimpleNamespace(count_tokens=self._count, batches=FakeBatches(self), create=self._create)
        self.created = []  # Sofort-Aufrufe (Antwortprüfung)
        self.check_stop_reason = "end_turn"

    def with_options(self, **_):
        return self

    def _create(self, **params):
        """Antwortprüfung: liefert je nach Prompt eine passende JSON-Bewertung."""
        self.created.append(params)
        system = params["system"]
        content = params["messages"][0]["content"]
        if "Du korrigierst eine Klausuraufgabe" in system:  # Probeklausur: Foto → 2 Punkte, getippt → zu viele
            photo = isinstance(content, list) and any(b["type"] == "image" for b in content)
            data = {"bewertung": "teilweise" if photo else "richtig", "punkte": 2 if photo else 99,
                    "teilaufgaben": [{"teil": "a)", "punkte": 2, "max_punkte": 4, "kommentar": "Ansatz stimmt."}] if photo else [],
                    "rueckmeldung": "Du hast $\\lambda$ richtig angesetzt.", "erster_fehler": "Zeile 2: Vorzeichen." if photo else "",
                    "fehlt": ["Probe"] if photo else [], "gelesen": "Ansatz det(A - λE) = 0", "musterloesung_hinweis": ""}
        elif "besprichst die Korrektur" in system:
            data = {"antwort": "Stimmt, dein Weg über die Spur ist auch richtig.", "punkte": 8, "bewertung": "richtig"}
        elif "handschriftlichen Rechenweg" in system:
            data = {"bewertung": "teilweise", "antwort": "Du hast $(2-\\lambda)^2 - 1$ angesetzt, aber $\\lambda_2$ ist falsch.",
                    "fehlt": ["Probe"], "fehler": "Zeile 3: Vorzeichenfehler.", "musterantwort_hinweis": ""}
        elif len(params["messages"]) == 1:
            data = {"bewertung": "falsch", "antwort": "Es fehlt $v \\neq 0$.", "fehlt": ["$v \\neq 0$"],
                    "verstanden": "Ein Skalar mit Av = λv.", "musterantwort_hinweis": ""}
        else:
            data = {"bewertung": "richtig", "antwort": "Du hast recht, das war gemeint.", "fehlt": [],
                    "verstanden": "", "musterantwort_hinweis": "Die Musterantwort könnte v ≠ 0 betonen."}
        return SimpleNamespace(
            model=params["model"], stop_reason=self.check_stop_reason,
            content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=json.dumps(data))],
            usage=SimpleNamespace(input_tokens=800, output_tokens=300, cache_creation_input_tokens=0,
                                  cache_read_input_tokens=0))

    @staticmethod
    def cardcheck_answer(params):
        """Sortiert Karten mit „Anmeldung“ aus – plus eine unbekannte ID, die verworfen werden muss."""
        import re
        content = params["messages"][0]["content"]
        flagged = [{"id": int(i), "grund": "organisatorisch", "begruendung": "Termin, kein Fachinhalt."}
                   for i, front in re.findall(r'<karte id="(\d+)"[^>]*>\nVorderseite: ([^\n]*)', content)
                   if "Anmeldung" in front]
        return json.dumps({"aussortieren": flagged + [{"id": 99999, "grund": "organisatorisch", "begruendung": ""}]})

    def _count(self, **params):
        self.counted.append(params)
        content = params["messages"][0]["content"]
        if isinstance(content, list):  # Dokument (PDF) + Text: PDF grob mit 1500 Tokens je Seite
            content = "".join(b.get("text", "x" * 4500) for b in content)
        text = params["system"] + content
        return SimpleNamespace(input_tokens=len(text) // 3)


@pytest.fixture
def fake_client():
    return FakeClient()


@pytest.fixture
def sample_pdf(tmp_path) -> Path:
    from reportlab.pdfgen import canvas

    path = tmp_path / "Skript.pdf"
    c = canvas.Canvas(str(path))
    for text in ["Eigenwerte und Eigenvektoren einer Matrix", "Fourier-Reihen und Konvergenz"]:
        c.drawString(72, 720, text)
        c.showPage()
    c.save()
    return path


SEGMENTS = [
    {"start": 0.0, "end": 8.0, "text": "Heute geht es um Eigenwerte."},
    {"start": 8.0, "end": 20.0, "text": "Ein Eigenvektor einer Matrix wird nur gestreckt."},
    {"start": 40.0, "end": 55.0, "text": "Das kommt garantiert in der Klausur."},
]
