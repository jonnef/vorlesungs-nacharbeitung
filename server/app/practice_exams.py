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
import json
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
  - loesung_pruefung: Lösungen aus Vorlagen sind nicht immer richtig. Prüfe jede Lösung aus dem PDF \
unabhängig, bevor du sie überträgst: Rechne Rechnungen selbst nach, prüfe Zwischenergebnisse, \
Endergebnis, Einheiten, Vorzeichen und die Argumentation. "korrekt", wenn sie stimmt (kleine \
Schreibfehler ohne Folgen sind egal); "fehlerhaft", wenn ein Ergebnis oder Schritt falsch ist bzw. \
Wesentliches fehlt; "unsicher", wenn du es nicht sicher entscheiden kannst (z. B. Abbildung fehlt, \
Aufgabe mehrdeutig). Für selbst erstellte Lösungen "eigene_loesung". Die Lösung in `loesung` bleibt \
trotzdem originalgetreu – Korrekturen gehören in pruefung_hinweis.
  - pruefung_hinweis: bei "fehlerhaft" kurz, was falsch ist, und das richtige Ergebnis bzw. den \
richtigen Schritt (mit Rechnung); bei "unsicher" warum; sonst leer.
- stil: 3–6 Sätze zur Machart der Klausur, damit neue Probeklausuren genauso aussehen: Aufbau, \
Mischung der Aufgabentypen, typische Formulierungen des Prüfers (wörtlich zitieren), \
Schwierigkeit, was besonders verlangt wird (Begründungen, Rechenwege, Fallbearbeitung im \
Gutachtenstil …).

Lässt sich eine Stelle nicht lesen, schreibe [unleserlich] statt etwas zu erfinden."""

# Prüfung der Lösungen aus der Vorlage beim Einlesen
CHECKS = ("korrekt", "fehlerhaft", "unsicher", "eigene_loesung")
CHECK_LABELS = {"korrekt": "Lösung aus der Vorlage (nachgerechnet ✓)",
                "fehlerhaft": "Lösung aus der Vorlage – ⚠ vermutlich fehlerhaft",
                "unsicher": "Lösung aus der Vorlage – nicht sicher geprüft"}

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
                    "loesung_pruefung": {"type": "string", "enum": list(CHECKS)},
                    "pruefung_hinweis": {"type": "string"},
                },
                "required": ["nr", "titel", "thema", "typ", "punkte", "aufgabe", "loesung_aus_vorlage", "loesung",
                             "loesung_pruefung", "pruefung_hinweis"],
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
- <schwachstellen>: Aufgaben, bei denen die/der Studierende in früheren Versuchen Punkte verloren hat, \
mit dem Fehler – nimm diese Fähigkeiten gezielt wieder auf (mit neuen Aufgaben, nicht denselben),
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
- Lösungen der Vorlagen mit „Prüfvermerk – vermutlich fehlerhaft“ übernimmst du nicht; es gilt die \
Korrektur aus dem Vermerk. Rechne deine eigenen Musterlösungen sorgfältig nach.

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
        check = t.get("loesung_pruefung")
        if not t.get("loesung_aus_vorlage"):
            check = "eigene_loesung"
        elif check not in CHECKS[:3]:
            check = None  # ältere Einlesung ohne Prüfung
        tasks.append({**t, "nr": str(t.get("nr") or len(tasks) + 1).strip(),
                      "titel": str(t.get("titel", "")).strip(), "punkte": max(0, t.get("punkte") or 0),
                      "loesung_pruefung": check, "pruefung_hinweis": str(t.get("pruefung_hinweis") or "").strip()})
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
            if not t.get("loesung_aus_vorlage"):
                label = "Musterlösung (von Claude erstellt)"
            else:
                label = CHECK_LABELS.get(t.get("loesung_pruefung"), "Lösung aus der Vorlage")
            lines += [f"> [!solution]- {label}", _quote_block(t["loesung"] + check_note(t)), ""]
    if data.get("stil"):
        lines += ["## Stil dieser Klausur", "", data["stil"].strip(), ""]
    return "\n".join(lines).strip() + "\n"


def check_note(task: dict) -> str:
    """Prüfvermerk unter der Lösung der Vorlage (geht so auch in Korrektur und neue Probeklausuren ein)."""
    hint = task.get("pruefung_hinweis", "")
    if task.get("loesung_pruefung") == "fehlerhaft":
        return f"\n\n**⚠ Prüfvermerk – vermutlich fehlerhaft:** {hint or 'siehe Lösungsweg'}"
    if task.get("loesung_pruefung") == "unsicher" and hint:
        return f"\n\n**Prüfvermerk – nicht sicher geprüft:** {hint}"
    return ""


def read_warnings(data: dict) -> list[str]:
    warnings = []
    if not data["aufgaben"]:
        warnings.append("In der Datei wurden keine Aufgaben erkannt.")
    total = sum(t["punkte"] for t in data["aufgaben"])
    if data["gesamtpunkte"] and total and abs(total - data["gesamtpunkte"]) > 0.01:
        warnings.append(f"Die Aufgaben ergeben {_num(total)} Punkte, angegeben sind {_num(data['gesamtpunkte'])}.")
    for t in data["aufgaben"]:
        if t.get("loesung_pruefung") == "fehlerhaft":
            warnings.append(f"Aufgabe {t['nr']}: Die Lösung der Vorlage ist vermutlich fehlerhaft – "
                            f"{t.get('pruefung_hinweis') or 'siehe Prüfvermerk in der Lösung'}")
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
            parts.append(f"Lösung:\n{t['loesung'].strip()}{check_note(t)}")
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
                      lectures: list[dict], previous: list[dict], wish: str,
                      weak_spots: list[str] | None = None) -> dict:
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
    if weak_spots:
        parts.append("\n<schwachstellen>\n" + escape("\n".join(f"- {w}" for w in weak_spots), quote=False)
                     + "\n</schwachstellen>")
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


# ---------- Bearbeiten und korrigieren ----------

SLOT = "ANTWORTFELD-{}"
SLOT_HTML_RE = re.compile(r"<p>ANTWORTFELD-(\d+)</p>")
POINTS_RE = re.compile(r"\((\d+(?:[.,]\d+)?)\s*(?:Punkte|Pkt\.?|P\.)\)", re.IGNORECASE)
SOLUTION_RE = re.compile(r"^>\s*\[!solution\]", re.IGNORECASE)
H2_RE = re.compile(r"^##\s")
DEFAULT_MAX_POINTS = 10  # wenn die Klausur keine Punkte nennt
GRADES = ("richtig", "teilweise", "falsch", "leer", "unleserlich")


def split_tasks(markdown: str) -> list[dict]:
    """Aufgaben einer Probeklausur: Überschrift, Punkte, Aufgabentext und Lösung (Inhalt der Lösungskästen).

    `slot_line`: Zeile, vor der das Antwortfeld steht (erster Lösungskasten bzw. Ende des Abschnitts).
    """
    lines = (markdown or "").splitlines()
    tasks, i = [], 0
    while i < len(lines):
        if not (H2_RE.match(lines[i]) and lines[i][3:].lstrip().lower().startswith("aufgabe")):
            i += 1
            continue
        heading = lines[i][3:].strip()
        j = i + 1
        while j < len(lines) and not H2_RE.match(lines[j]):
            j += 1
        text, solution, slot, k = [], [], None, i + 1
        while k < j:
            if SOLUTION_RE.match(lines[k]):
                slot = k if slot is None else slot
                k += 1
                while k < j and lines[k].startswith(">"):
                    solution.append(re.sub(r"^>\s?", "", lines[k]))
                    k += 1
                solution.append("")
                continue
            text.append(lines[k])
            k += 1
        while slot is None and j > i + 1 and not lines[j - 1].strip():
            j -= 1  # Antwortfeld vor die Leerzeilen am Abschnittsende
        m = POINTS_RE.search(heading)
        tasks.append({"index": len(tasks), "heading": heading,
                      "points": float(m.group(1).replace(",", ".")) if m else None,
                      "text": "\n".join(text).strip(), "solution": "\n".join(solution).strip(),
                      "slot_line": slot if slot is not None else j})
        i = max(j, i + 1)
    return tasks


def with_answer_slots(markdown: str) -> str:
    """Setzt vor jede Lösung (bzw. ans Aufgabenende) eine Platzhalterzeile fürs Antwortfeld."""
    lines = markdown.splitlines()
    for t in reversed(split_tasks(markdown)):
        lines[t["slot_line"]:t["slot_line"]] = ["", SLOT.format(t["index"]), ""]
    return "\n".join(lines)


def max_points(task: dict) -> float:
    return task["points"] if task["points"] else DEFAULT_MAX_POINTS


GRADE_SYSTEM = """\
Du korrigierst eine Klausuraufgabe wie eine faire, erfahrene Korrektorin. Du bekommst die Aufgabe, \
die Musterlösung (oft mit Bewertungsschema), die erreichbaren Punkte und die Lösung der/des \
Studierenden: getippt und/oder als Fotos handschriftlicher Seiten. Das Fach kann alles sein.

Bewerte wie in einer echten Klausur:
- Halte dich an das Bewertungsschema der Musterlösung; ohne Schema verteile die Punkte sinnvoll \
auf die Teilaufgaben bzw. Schritte.
- Andere korrekte Wege, Formulierungen und Begründungen zählen genauso.
- Folgefehler: Wer mit einem falschen Zwischenergebnis richtig weiterrechnet bzw. folgerichtig \
weiterargumentiert, bekommt die Punkte für die folgenden Schritte.
- Ergebnis ohne nachvollziehbaren Weg gibt nur dann volle Punkte, wenn die Aufgabe keinen Weg verlangt.
- Bei Text- und Fallaufgaben zählt der Inhalt (Argumente, Fachbegriffe, Struktur), nicht der Stil.
- Halbe Punkte sind erlaubt. Nie mehr als die erreichbaren Punkte.
- Steht in der Musterlösung ein „Prüfvermerk – vermutlich fehlerhaft“, gilt die Korrektur aus dem \
Vermerk: Wer richtig statt wie die fehlerhafte Vorlage rechnet, bekommt die Punkte.

Getippte Antworten sind oft schnell oder diktiert geschrieben: Tipp- und Erkennungsfehler und \
ausgeschriebene Formeln („lambda gleich 3“) sind kein Abzug.

Felder:
- bewertung: "richtig" (volle oder fast volle Punkte), "teilweise", "falsch" (kaum Punkte), \
"leer" (keine verwertbare Antwort) oder "unleserlich" (Foto nicht sicher lesbar – dann rate nicht, \
sag in rueckmeldung, was fehlt, und gib 0 Punkte).
- punkte: erreichte Punkte.
- teilaufgaben: bei Teilaufgaben bzw. Bewertungsschritten je ein Eintrag (teil z. B. "a)", punkte, \
max_punkte, kommentar in einem Satz); sonst leere Liste.
- rueckmeldung: 2–5 Sätze mit „du“: was gut war und was gefehlt hat; kein Lob-Vorspann.
- erster_fehler: wo der ERSTE Fehler steckt (welcher Schritt, was dort richtig wäre); leer, wenn alles stimmt.
- fehlt: fehlende Punkte bzw. Schritte als kurze Stichpunkte.
- gelesen: was du auf den Fotos gelesen hast bzw. die Antwort in 1–3 Sätzen zusammengefasst \
(damit man später ohne die Fotos darüber sprechen kann).
- musterloesung_hinweis: nur wenn die Musterlösung selbst fehlerhaft oder unvollständig ist, sonst leer.
Deutsch; Formeln als LaTeX in $…$."""

GRADE_SCHEMA = {
    "type": "object",
    "properties": {
        "bewertung": {"type": "string", "enum": list(GRADES)},
        "punkte": {"type": "number"},
        "teilaufgaben": {"type": "array", "items": {
            "type": "object",
            "properties": {"teil": {"type": "string"}, "punkte": {"type": "number"},
                           "max_punkte": {"type": "number"}, "kommentar": {"type": "string"}},
            "required": ["teil", "punkte", "max_punkte", "kommentar"], "additionalProperties": False}},
        "rueckmeldung": {"type": "string"},
        "erster_fehler": {"type": "string"},
        "fehlt": {"type": "array", "items": {"type": "string"}},
        "gelesen": {"type": "string"},
        "musterloesung_hinweis": {"type": "string"},
    },
    "required": ["bewertung", "punkte", "teilaufgaben", "rueckmeldung", "erster_fehler", "fehlt", "gelesen",
                 "musterloesung_hinweis"],
    "additionalProperties": False,
}

DISCUSS_SYSTEM = """\
Du hast eine Klausuraufgabe korrigiert und besprichst die Korrektur jetzt mit der/dem Studierenden. \
Du kennst Aufgabe, Musterlösung, erreichbare Punkte, die Lösung der/des Studierenden (getippt \
und/oder was du auf den Fotos gelesen hast) und deine bisherige Korrektur.

Geh direkt auf die Frage bzw. den Einwand ein. Hat die/der Studierende recht (z. B. ein anderer \
Weg ist auch richtig, ein Schritt stand doch da, ein Folgefehler wurde nicht berücksichtigt), sag \
das klar und passe die Punkte an; sonst erkläre sachlich, warum es bei der Bewertung bleibt. \
Erklärungen zum Stoff („wie hätte ich das rechnen müssen?“) sind willkommen.

Felder: antwort (1–6 Sätze mit „du“, Markdown erlaubt), punkte (Punkte nach der Besprechung), \
bewertung ("richtig", "teilweise", "falsch", "leer" oder "unleserlich"). Deutsch; Formeln als LaTeX in $…$."""

DISCUSS_SCHEMA = {
    "type": "object",
    "properties": {"antwort": {"type": "string"}, "punkte": {"type": "number"},
                   "bewertung": {"type": "string", "enum": list(GRADES)}},
    "required": ["antwort", "punkte", "bewertung"],
    "additionalProperties": False,
}


def _task_block(task: dict) -> str:
    pts = max_points(task)
    note = "" if task["points"] else " (die Klausur nennt keine Punkte – bewerte auf dieser Skala)"
    return (f"<aufgabe titel=\"{escape(task['heading'])}\">\n{escape(task['text'], quote=False)}\n</aufgabe>\n"
            f"<musterloesung>\n{escape(task['solution'] or '(keine Musterlösung vorhanden)', quote=False)}\n"
            f"</musterloesung>\n<erreichbare_punkte>{_num(pts)}{note}</erreichbare_punkte>\n")


def grade_request(*, model: str, effort: str, max_tokens: int, task: dict, answer: str,
                  images_b64: list[str]) -> dict:
    content: list[dict] = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b}}
                           for b in images_b64]
    text = _task_block(task)
    if answer.strip():
        text += f"<antwort_getippt>\n{escape(answer.strip(), quote=False)}\n</antwort_getippt>\n"
    if images_b64:
        text += f"<fotos>{len(images_b64)} Foto(s) der handschriftlichen Lösung, oben in Reihenfolge der Seiten</fotos>\n"
    content.append({"type": "text", "text": text + "\nKorrigiere die Lösung."})
    return {
        "model": model, "max_tokens": max_tokens, "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": GRADE_SCHEMA}},
        "system": GRADE_SYSTEM, "messages": [{"role": "user", "content": content}],
    }


def parse_grade(text: str, task: dict) -> dict:
    data = json.loads(text)
    if data.get("bewertung") not in GRADES:
        raise ValueError(f"Unbekannte Bewertung {data.get('bewertung')!r}")
    top = max_points(task)
    return {
        "bewertung": data["bewertung"],
        "punkte": min(max(float(data.get("punkte") or 0), 0.0), top),
        "max_punkte": top,
        "teilaufgaben": [t for t in data.get("teilaufgaben") or [] if isinstance(t, dict)],
        "rueckmeldung": (data.get("rueckmeldung") or "").strip(),
        "erster_fehler": (data.get("erster_fehler") or "").strip(),
        "fehlt": [f.strip() for f in data.get("fehlt") or [] if f and f.strip()],
        "gelesen": (data.get("gelesen") or "").strip(),
        "musterloesung_hinweis": (data.get("musterloesung_hinweis") or "").strip(),
    }


def empty_grade(task: dict) -> dict:
    return {"bewertung": "leer", "punkte": 0.0, "max_punkte": max_points(task), "teilaufgaben": [],
            "rueckmeldung": "Keine Antwort abgegeben.", "erster_fehler": "", "fehlt": [], "gelesen": "",
            "musterloesung_hinweis": ""}


def discuss_request(*, model: str, effort: str, max_tokens: int, task: dict, answer: str, grade: dict,
                    history: list[dict]) -> dict:
    """`history`: bereinigter Verlauf (answercheck.clean_history), beginnt mit einer Frage der/des Studierenden."""
    context = _task_block(task)
    if answer.strip():
        context += f"<antwort_getippt>\n{escape(answer.strip(), quote=False)}\n</antwort_getippt>\n"
    context += (f"<korrektur punkte=\"{_num(grade['punkte']) or 0}\" bewertung=\"{grade['bewertung']}\">\n"
                f"{escape(grade_text(grade), quote=False)}\n</korrektur>\n")
    messages = []
    for i, m in enumerate(history):
        text = escape(m["text"], quote=False)
        messages.append({"role": m["role"], "content": f"{context}\n<nachricht>\n{text}\n</nachricht>" if i == 0 else text})
    return {
        "model": model, "max_tokens": max_tokens, "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": DISCUSS_SCHEMA}},
        "system": DISCUSS_SYSTEM, "messages": messages,
    }


def grade_text(grade: dict) -> str:
    """Korrektur als Text (für die Besprechung und als Verlauf im Browser)."""
    parts = [grade["rueckmeldung"]]
    if grade.get("gelesen"):
        parts.append(f"Gelesen: {grade['gelesen']}")
    if grade.get("erster_fehler"):
        parts.append(f"Erster Fehler: {grade['erster_fehler']}")
    if grade.get("fehlt"):
        parts.append("Fehlt: " + "; ".join(grade["fehlt"]))
    return "\n".join(p for p in parts if p)


def weak_spot_text(heading: str, grade: dict) -> str:
    detail = grade.get("erster_fehler") or "; ".join(grade.get("fehlt") or []) or grade.get("rueckmeldung", "")
    return f"{heading} – {_num(grade['punkte']) or 0}/{_num(grade['max_punkte'])} Punkte: {detail}"
