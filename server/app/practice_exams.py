"""Probeklausuren: alte Klausuren einlesen und auf Abruf neue im selben Stil erstellen.

Einlesen: Das PDF geht direkt an Claude (als Dokument – so werden auch Scans, Formeln,
Tabellen und Skizzen erkannt). Zurück kommt eine Struktur mit Bearbeitungszeit, Punkten,
Hilfsmitteln und allen Aufgaben samt Lösung: aus dem PDF, falls dort eine steht, sonst eine
von Claude erstellte Musterlösung.

Neu erstellen: Aus den eingelesenen Vorlagen (Format, Aufgabentypen, Stil), den Notizen und
Prüfungshinweisen aller Vorlesungen entsteht eine neue Klausur mit neuen, teils selbst
erfundenen Fragen – für jedes Fach, nicht nur Rechenaufgaben. Kürzel wie in der
Klausurvorbereitung: Vorlesungen V1, V2, …, Vorlagen K1, K2, …
"""

import base64
import re
from html import escape

from . import exam

# Seitenlimit für PDFs in einer Claude-Anfrage (darüber lehnt die API ab).
MAX_PAGES = 100

READ_SYSTEM_PROMPT = """\
Du liest eine alte Klausur oder Probeklausur ein, damit Studierende damit üben und daraus neue \
Probeklausuren im selben Stil entstehen können. Das Fach kann alles sein: Mathematik, Informatik, \
Jura, BWL, Medizin, Sprachen, Geisteswissenschaften …

Übertrage die Klausur vollständig und originalgetreu:
- titel: kurzer Titel, z. B. „Klausur WS 2023/24“ oder „Probeklausur Kapitel 1–4“ (aus dem Deckblatt; \
sonst aus dem Dateinamen).
- bearbeitungszeit_min: Bearbeitungszeit in Minuten, 0 wenn nicht angegeben.
- gesamtpunkte: Gesamtpunktzahl, 0 wenn nicht angegeben.
- hilfsmittel: erlaubte Hilfsmittel laut Klausur, sonst leerer String.
- hinweise: sonstige Hinweise vom Deckblatt in 1–3 Sätzen (z. B. „3 von 4 Aufgaben wählen“), sonst leer.
- aufgaben: alle Aufgaben in der Reihenfolge der Klausur. Teilaufgaben bleiben in ihrer Aufgabe \
(a), b), … – jede in eigenem Absatz).
  - nr: Nummer wie in der Klausur („1“, „2.3“, „A4“).
  - titel: Überschrift der Aufgabe bzw. ein kurzes Stichwort zum Inhalt.
  - thema: Fachthema in 2–6 Wörtern (z. B. „Eigenwerte“, „Kaufvertrag Mängelrechte“).
  - typ: Aufgabentyp in wenigen Wörtern, z. B. Rechenaufgabe, Verständnisfrage, Definition, Beweis, \
Multiple Choice, Wahr/Falsch mit Begründung, Fallbearbeitung, Textanalyse, Essay, Programmieraufgabe, \
Zuordnung, Lückentext, Skizze/Diagramm.
  - punkte: Punkte der Aufgabe, 0 wenn nicht angegeben.
  - aufgabe: der vollständige Aufgabentext in Markdown, wörtlich. Formeln als LaTeX in $…$ bzw. \
$$…$$, Tabellen als Markdown-Tabellen, Code in Code-Blöcken. Abbildungen kurz in eckigen Klammern \
beschreiben: [Abbildung: …]. Antwortmöglichkeiten bei Multiple Choice als Liste.
  - loesung_aus_vorlage: true, wenn das PDF eine Lösung zu dieser Aufgabe enthält.
  - loesung: die Lösung in Markdown. Steht sie im PDF, übertrage sie. Sonst erstelle eine \
vollständige Musterlösung, wie sie in der Klausur volle Punktzahl bekäme (Lösungsweg, Begründung, \
Ergebnis), bei Teilaufgaben getrennt nach a), b), … Ist eine Aufgabe ohne die Abbildung nicht \
lösbar, sag das, statt zu raten.
- stil: 3–6 Sätze zur Machart der Klausur, damit neue Probeklausuren genauso aussehen: Aufbau, \
Mischung der Aufgabentypen, typische Formulierungen des Prüfers (wörtlich zitieren), \
Schwierigkeit, was besonders verlangt wird (Begründungen, Rechenwege, Fallbearbeitung im \
Gutachtenstil …).

Lässt sich eine Stelle nicht lesen, schreibe [unleserlich] statt etwas zu erfinden."""

READ_SCHEMA = {
    "type": "object",
    "properties": {
        "titel": {"type": "string"},
        "bearbeitungszeit_min": {"type": "integer"},
        "gesamtpunkte": {"type": "number"},
        "hilfsmittel": {"type": "string"},
        "hinweise": {"type": "string"},
        "aufgaben": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "nr": {"type": "string"},
                    "titel": {"type": "string"},
                    "thema": {"type": "string"},
                    "typ": {"type": "string"},
                    "punkte": {"type": "number"},
                    "aufgabe": {"type": "string"},
                    "loesung_aus_vorlage": {"type": "boolean"},
                    "loesung": {"type": "string"},
                },
                "required": ["nr", "titel", "thema", "typ", "punkte", "aufgabe", "loesung_aus_vorlage", "loesung"],
                "additionalProperties": False,
            },
        },
        "stil": {"type": "string"},
    },
    "required": ["titel", "bearbeitungszeit_min", "gesamtpunkte", "hilfsmittel", "hinweise", "aufgaben", "stil"],
    "additionalProperties": False,
}

NEW_SYSTEM_PROMPT = """\
Du erstellst für Studierende eine neue Probeklausur zu einem Modul – so, dass sie sich wie die \
echte Klausur anfühlt. Das Fach kann alles sein (Mathematik, Informatik, Jura, BWL, Medizin, \
Sprachen, Geisteswissenschaften …); richte Aufgabentypen und Lösungen nach dem Fach.

Du bekommst, soweit vorhanden:
- <vorlagen>: eingelesene alte Klausuren bzw. Probeklausuren des Dozenten (Kürzel K1, K2, …) mit \
Bearbeitungszeit, Punkten, Aufgaben, Lösungen und einer Beschreibung ihres Stils,
- <vorlesung>: die Lernnotizen der Vorlesungen (Kürzel V1, V2, …) samt den Aussagen des Dozenten \
zur Klausur,
- <bisherige_probeklausuren>: Aufgaben früher erstellter Probeklausuren – wiederhole sie nicht,
- <wuensche>: Wünsche der Studierenden (Themen, Umfang, Schwierigkeit …); sie haben Vorrang.

So gehst du vor:
- Format wie die Vorlagen: ähnliche Bearbeitungszeit und Gesamtpunktzahl, ähnliche Zahl und \
Länge der Aufgaben, dieselbe Mischung der Aufgabentypen, dieselben Formulierungen und dieselbe \
Schwierigkeit. Ohne Vorlagen: ein für das Fach übliches Format (meist 60–120 Minuten) – richte \
dich nach dem, was der Dozent über die Klausur gesagt hat.
- Inhalte: Schwerpunkt auf dem, was in den Vorlagen geprüft wurde und was der Dozent als \
klausurrelevant genannt hat. Verteile die Aufgaben über den ganzen Stoff der Notizen; was laut \
Dozent nicht drankommt, lässt du weg.
- Neue Aufgaben: keine Kopie der Vorlagen. Etwa die Hälfte sind Abwandlungen von \
Vorlagen-Aufgaben (andere Zahlen, anderer Fall, anderes Beispiel, umgedrehte Fragerichtung), \
der Rest sind selbst erfundene Fragen zu Themen aus den Vorlesungen im Stil des Dozenten – \
gern auch zu Themen, die in den Vorlagen fehlen. Konkrete Angaben statt Platzhaltern.
- Jede Aufgabe muss mit dem Stoff aus den Notizen lösbar sein.

Ausgabe in Markdown, genau so aufgebaut (die Seite zeigt die Lösungen zugeklappt):

# Probeklausur – <Modul>

*Bearbeitungszeit: <n> Minuten · Gesamtpunkte: <n> · Hilfsmittel: <…>*

<1–2 Sätze Hinweise wie auf einem Deckblatt, z. B. „Begründen Sie alle Antworten.“>

## Aufgabe 1: <Thema> (<n> Punkte)

<Aufgabentext, Teilaufgaben a), b), … jeweils in eigenem Absatz mit Punkten, z. B. „a) … (4 Punkte)“>

> [!solution]- Musterlösung und Bewertung
> <vollständige Lösung, wie sie volle Punkte bekäme; bei Teilaufgaben getrennt nach a), b), …>
>
> **Bewertung:** <wofür es wie viele Punkte gibt>
>
> **Quellen:** <[V2 00:41:10], [Kürzel S. 12], „angelehnt an K1 Aufgabe 3“ oder „neu“>

(weitere Aufgaben genauso)

Regeln:
- Formeln als LaTeX in $…$ bzw. $$…$$, Tabellen als Markdown-Tabellen, Code in Code-Blöcken.
- Kästen: jede Zeile beginnt mit „> “, Leerzeilen im Kasten als „>“; davor und danach eine Leerzeile.
- Punkte der Aufgaben ergeben zusammen die Gesamtpunkte.
- Zeitstempel immer mit Vorlesungskürzel ([V2 00:41:10]) und nur solche, die in den Notizen der \
jeweiligen Vorlesung stehen; Skriptseiten wie in den Notizen ([Kürzel S. 12]). Erfinde keine Quellen.
- Gib nur die Probeklausur aus, ohne Vorbemerkung."""

DURATION_RE = re.compile(r"Bearbeitungszeit:?\**\s*(\d+)\s*Min", re.IGNORECASE)
TASK_HEADING_RE = re.compile(r"^##\s+(Aufgabe[^\n]*)", re.MULTILINE)
TITLE_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)


def template_code(index: int) -> str:
    return f"K{index + 1}"


# ---------- Einlesen ----------

def build_read_request(*, model: str, effort: str, max_tokens: int, module: str, filename: str,
                       pdf_bytes: bytes) -> dict:
    return {
        "model": model,
        "max_tokens": max_tokens,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": READ_SCHEMA}},
        "system": READ_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": [
            {"type": "document", "title": filename,
             "source": {"type": "base64", "media_type": "application/pdf",
                        "data": base64.standard_b64encode(pdf_bytes).decode()}},
            {"type": "text", "text": f'Modul: {module}\nDatei: {filename}\n\nLies diese Klausur ein.'},
        ]}],
    }


def _num(x) -> str:
    """12.0 → „12“, 7.5 → „7,5“."""
    if not x:
        return ""
    return str(int(x)) if float(x).is_integer() else str(x).replace(".", ",")


def _quote_block(text: str) -> str:
    return "\n".join("> " + line if line.strip() else ">" for line in text.strip().splitlines())


def meta_line(data: dict) -> str:
    parts = []
    if data.get("bearbeitungszeit_min"):
        parts.append(f"Bearbeitungszeit: {data['bearbeitungszeit_min']} Minuten")
    if data.get("gesamtpunkte"):
        parts.append(f"Gesamtpunkte: {_num(data['gesamtpunkte'])}")
    if data.get("hilfsmittel"):
        parts.append(f"Hilfsmittel: {data['hilfsmittel']}")
    return " · ".join(parts)


def clean(data: dict) -> dict:
    """Leere Aufgaben verwerfen, Zahlen und Texte glätten."""
    tasks = []
    for t in data.get("aufgaben", []):
        if not str(t.get("aufgabe", "")).strip():
            continue
        tasks.append({**t, "nr": str(t.get("nr") or len(tasks) + 1).strip(),
                      "titel": str(t.get("titel", "")).strip(), "punkte": max(0, t.get("punkte") or 0)})
    return {**data, "titel": str(data.get("titel", "")).strip(), "aufgaben": tasks,
            "bearbeitungszeit_min": max(0, int(data.get("bearbeitungszeit_min") or 0)),
            "gesamtpunkte": max(0, data.get("gesamtpunkte") or 0)}


def read_markdown(data: dict) -> str:
    """Eingelesene Klausur zum Üben: Aufgaben mit zugeklappten Lösungen."""
    lines = [f"# {data['titel'] or 'Klausur'}", ""]
    if meta_line(data):
        lines += [f"*{meta_line(data)}*", ""]
    if data.get("hinweise"):
        lines += [data["hinweise"].strip(), ""]
    for t in data["aufgaben"]:
        heading = f"## Aufgabe {t['nr']}"
        if t["titel"] and t["titel"] != t["nr"]:
            heading += f": {t['titel']}"
        if t["punkte"]:
            heading += f" ({_num(t['punkte'])} Punkte)"
        lines += [heading, "", t["aufgabe"].strip(), ""]
        if t.get("loesung", "").strip():
            label = "Lösung aus der Vorlage" if t.get("loesung_aus_vorlage") else "Musterlösung (von Claude erstellt)"
            lines += [f"> [!solution]- {label}", _quote_block(t["loesung"]), ""]
    if data.get("stil"):
        lines += ["## Stil dieser Klausur", "", data["stil"].strip(), ""]
    return "\n".join(lines).strip() + "\n"


def read_warnings(data: dict) -> list[str]:
    warnings = []
    if not data["aufgaben"]:
        warnings.append("In der Datei wurden keine Aufgaben erkannt.")
    total = sum(t["punkte"] for t in data["aufgaben"])
    if data["gesamtpunkte"] and total and abs(total - data["gesamtpunkte"]) > 0.01:
        warnings.append(f"Die Aufgaben ergeben {_num(total)} Punkte, angegeben sind {_num(data['gesamtpunkte'])}.")
    if any("[unleserlich]" in t["aufgabe"] for t in data["aufgaben"]):
        warnings.append("Einige Stellen waren nicht lesbar ([unleserlich]) – bitte mit dem PDF vergleichen.")
    return warnings


# ---------- Neu erstellen ----------

def template_prompt(code: str, data: dict) -> str:
    """Eine eingelesene Vorlage für den Prompt (inkl. Lösungen, damit Niveau und Bewertung klar sind)."""
    parts = [f'<vorlage kuerzel="{code}" titel="{escape(data["titel"])}">']
    if meta_line(data):
        parts.append(meta_line(data))
    if data.get("hinweise"):
        parts.append(f"Hinweise: {data['hinweise']}")
    if data.get("stil"):
        parts.append(f"Stil: {data['stil']}")
    for t in data["aufgaben"]:
        head = f"Aufgabe {t['nr']}: {t['titel']} · Thema: {t['thema']} · Typ: {t['typ']}"
        if t["punkte"]:
            head += f" · {_num(t['punkte'])} Punkte"
        parts.append(f"\n### {head}\n{t['aufgabe'].strip()}")
        if t.get("loesung", "").strip():
            parts.append(f"Lösung:\n{t['loesung'].strip()}")
    parts.append("</vorlage>")
    return "\n".join(parts)


def exam_summary(code: str, data: dict) -> str:
    """Kurzfassung einer Vorlage für die Klausurvorbereitung: Format und Aufgaben ohne Lösungen."""
    parts = [f'<altklausur kuerzel="{code}" titel="{escape(data["titel"])}">']
    if meta_line(data):
        parts.append(meta_line(data))
    if data.get("stil"):
        parts.append(f"Stil: {data['stil']}")
    for t in data["aufgaben"]:
        pts = f" ({_num(t['punkte'])} P.)" if t["punkte"] else ""
        parts.append(f"- Aufgabe {t['nr']}{pts} · {t['typ']} · {t['thema']}: {t['aufgabe'].strip()}")
    parts.append("</altklausur>")
    return "\n".join(parts)


def task_headings(markdown: str) -> list[str]:
    return [h.strip() for h in TASK_HEADING_RE.findall(markdown or "")]


def build_new_request(*, model: str, effort: str, max_tokens: int, module: str, templates: list[dict],
                      lectures: list[dict], previous: list[dict], wish: str) -> dict:
    """`templates`: eingelesene Vorlagen (clean()-Struktur); `lectures`: wie exam.build_request
    (title, notes, segments, hints); `previous`: frühere Probeklausuren (title, markdown)."""
    parts = [f'<modul name="{escape(module)}">']
    if templates:
        parts.append("<vorlagen>")
        parts += [template_prompt(template_code(i), t) for i, t in enumerate(templates)]
        parts.append("</vorlagen>")
    for i, lec in enumerate(lectures):
        parts.append(f'<vorlesung kuerzel="{exam.code(i)}" titel="{escape(lec["title"])}">')
        parts.append("<notizen>\n" + lec["notes"] + "\n</notizen>")
        if lec.get("hints"):
            parts.append("<pruefungshinweise_des_dozenten>\n" + escape(lec["hints"], quote=False)
                         + "\n</pruefungshinweise_des_dozenten>")
        parts.append("</vorlesung>")
    if previous:
        parts.append("<bisherige_probeklausuren>")
        for p in previous:
            parts.append(f"{p['title']}:\n" + "\n".join(f"- {h}" for h in task_headings(p["markdown"])))
        parts.append("</bisherige_probeklausuren>")
    parts.append("</modul>")
    if wish.strip():
        parts.append(f"\n<wuensche>\n{escape(wish.strip(), quote=False)}\n</wuensche>")
    parts.append("\nErstelle jetzt eine neue Probeklausur für dieses Modul.")
    return {
        "model": model,
        "max_tokens": max_tokens,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort},
        "system": NEW_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": "\n".join(parts)}],
    }


def new_title(number: int) -> str:
    return f"Probeklausur {number}"


def set_title(markdown: str, title: str, module: str) -> str:
    """Überschrift einheitlich „Probeklausur 3 – Modul“, damit die Fassungen unterscheidbar sind."""
    heading = f"# {title} – {module}"
    if TITLE_RE.search(markdown):
        return TITLE_RE.sub(heading, markdown, count=1)
    return heading + "\n\n" + markdown


def duration_min(markdown: str) -> int:
    m = DURATION_RE.search(markdown or "")
    return int(m.group(1)) if m else 0


def new_warnings(markdown: str, lectures: list[dict]) -> list[str]:
    warnings = exam.validate(markdown, lectures)
    if not task_headings(markdown):
        warnings.insert(0, "Keine Aufgaben erkannt (Überschriften „## Aufgabe …“ fehlen).")
    return warnings
