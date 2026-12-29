"""Lernseite pro Modul: erklärt vor dem Üben die Themen, die in den Probeklausuren geprüft werden.

Eingabe sind die ausgewählten Probeklausuren (alte: Kürzel K1, K2, …, neu erstellte: P1, P2, …)
samt Lösungen, die Notizen und Prüfungshinweise der Vorlesungen (V1, V2, …) und die Schwachstellen
aus früheren Versuchen. Die Aufgaben selbst verrät die Seite nicht – sie erklärt das Handwerkszeug
an eigenen Beispielen, damit die Klausur danach noch ein echter Test ist.
"""

import re
from html import escape

from . import exam, practice_exams

SYSTEM_PROMPT = """\
Du bist eine geduldige Tutorin. Die/der Studierende will sich gleich an eine Probeklausur setzen und \
braucht vorher eine Lernseite, die den nötigen Stoff verständlich erklärt. Das Fach kann alles sein \
(Mathematik, Informatik, Jura, BWL, Medizin, Sprachen, Geisteswissenschaften …).

Du bekommst, soweit vorhanden:
- <probeklausuren>: die Klausuren, auf die vorbereitet wird, mit Aufgaben und Lösungen \
(K1, K2, … = alte Klausuren, P1, P2, … = neu erstellte Probeklausuren),
- <vorlesung>: die Lernnotizen der Vorlesungen (Kürzel V1, V2, …) samt den Aussagen des Dozenten \
zur Klausur,
- <schwachstellen>: Aufgaben, bei denen die/der Studierende schon Punkte verloren hat, mit dem Fehler \
– erkläre diese Stellen besonders gründlich,
- <wuensche>: was besonders oder anders erklärt werden soll; das hat Vorrang.

Wähle die Themen nach den Klausuren: Was müsste man können, um dort volle Punkte zu bekommen? \
Zusammengehörige Aufgaben ergeben ein Thema. Sortiere nach Punkten und Häufigkeit; braucht ein Thema \
ein anderes als Grundlage, steht die Grundlage zuerst. Lass weg, was in keiner der Klausuren gebraucht wird.

Nichts verraten (sehr wichtig): Die Klausuren werden danach noch bearbeitet. Gib keine Aufgabe und \
keine Lösung daraus wieder, auch nicht sinngemäß mit denselben Zahlen, Fällen, Texten oder \
Ergebnissen. Nenne nur Thema und Aufgabentyp. Alle Beispiele und Kontrollfragen denkst du dir neu aus.

Erkläre so, dass man es auch versteht, wenn man die Vorlesung verpasst hat: einfache Sätze, erst die \
Idee, dann die genaue Fassung; jeden Fachbegriff und jedes Formelzeichen beim ersten Auftreten \
erklären; Notation und Begriffe wie in den Notizen.

Ausgabe auf Deutsch in Markdown, genau so aufgebaut (Abschnitte und Kästen sind aufklappbar):

# Lernseite – <Modul>

<2–3 Sätze: was die Klausuren verlangen und womit man bei wenig Zeit anfängt>

## Überblick

<Tabelle: Thema | Kommt vor in (z. B. „K1 Aufgabe 3, P2 Aufgabe 1“) | Punkte | Aufgabentyp>

## <Thema> (für jedes Thema ein eigener Abschnitt)

### Worum es geht
<die Idee anschaulich, wozu man es braucht>

### Das musst du wissen
<Begriffe, Formeln, Regeln, Schemata – jeweils kurz erklärt, mit Quellen>

### So gehst du vor
<nummerierte Schritte für den Aufgabentyp; woran man ihn erkennt und was für volle Punkte dastehen muss>

> [!example]+ Beispiel: <kurzer Titel>
> <neue Aufgabe, vollständig Schritt für Schritt gelöst, jeder Schritt begründet>

> [!warning]+ Typische Fehler
> <2–4 Fehler und wie man sie vermeidet>

> [!question]- Kontrollfrage: <kurze neue Frage oder Miniaufgabe>
> <Antwort mit Lösungsweg>

## Bevor du anfängst

<Checkliste, je Thema eine Zeile: „- [ ] Ich kann …“>

<2–4 Tipps zu Zeiteinteilung und Reihenfolge, passend zu Bearbeitungszeit und Punkten>

Regeln:
- Pro Thema 1–3 Kontrollfragen, jede in einem eigenen Kasten.
- Formeln als LaTeX in $…$ bzw. $$…$$, Tabellen als Markdown-Tabellen, Code in Code-Blöcken. Wo ein \
Ablauf oder Zusammenhang als Bild klarer ist, ein kleiner ```mermaid-Block (ohne Formeln darin).
- Kästen: jede Zeile beginnt mit „> “, Leerzeilen im Kasten als „>“; Kästen stehen nicht in \
Aufzählungen, davor und danach eine Leerzeile.
- Lösungen mit „Prüfvermerk – vermutlich fehlerhaft“ sind falsch; es gilt die Korrektur aus dem \
Vermerk. Rechne deine eigenen Beispiele sorgfältig nach.
- Quellen: Zeitstempel immer mit Vorlesungskürzel ([V2 00:41:10]) und nur solche, die in den Notizen \
der jeweiligen Vorlesung stehen; Skriptseiten wie in den Notizen ([Kürzel S. 12]). Erfinde keine \
Quellen. Steht etwas Nötiges nicht in den Notizen, erkläre es trotzdem und schreibe „(nicht in den \
Notizen)“ dazu.
- Gib nur die Lernseite aus, ohne Vorbemerkung."""


def build_request(*, model: str, effort: str, max_tokens: int, module: str, exams: list[dict],
                  lectures: list[dict], weak_spots: list[str], wish: str = "") -> dict:
    """`exams`: dicts mit code, title, data (eingelesene Struktur oder None), markdown;
    `lectures`: dicts mit title, notes, hints – in Vorlesungsreihenfolge."""
    parts = [f'<modul name="{escape(module)}">', "<probeklausuren>"]
    for e in exams:
        if e["data"]:
            parts.append(practice_exams.template_prompt(e["code"], e["data"]))
        else:
            parts.append(f'<probeklausur kuerzel="{e["code"]}" titel="{escape(e["title"])}">\n'
                         f'{e["markdown"].strip()}\n</probeklausur>')
    parts.append("</probeklausuren>")
    for i, lec in enumerate(lectures):
        parts.append(f'<vorlesung kuerzel="{exam.code(i)}" titel="{escape(lec["title"])}">')
        parts.append("<notizen>\n" + lec["notes"] + "\n</notizen>")
        if lec.get("hints"):
            parts.append("<pruefungshinweise_des_dozenten>\n" + escape(lec["hints"], quote=False)
                         + "\n</pruefungshinweise_des_dozenten>")
        parts.append("</vorlesung>")
    parts.append("</modul>")
    if weak_spots:
        parts.append("\n<schwachstellen>\n" + escape("\n".join(f"- {w}" for w in weak_spots), quote=False)
                     + "\n</schwachstellen>")
    if wish.strip():
        parts.append(f"\n<wuensche>\n{escape(wish.strip(), quote=False)}\n</wuensche>")
    parts.append("\nErstelle jetzt die Lernseite zu diesen Probeklausuren.")
    return {
        "model": model,
        "max_tokens": max_tokens,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort},
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": "\n".join(parts)}],
    }


def topics(markdown: str) -> list[str]:
    """Themen der Seite (## ohne Überblick und Schlussteil)."""
    heads = [h.strip() for h in re.findall(r"^##\s+([^\n]+)$", markdown or "", re.MULTILINE)]
    return [h for h in heads if h not in ("Überblick", "Bevor du anfängst")]


def legend(exams: list[dict], lectures: list[dict]) -> str:
    """Kürzel der Klausuren und Vorlesungen, steht vor der heruntergeladenen Datei."""
    text = "> **Klausuren:** " + " · ".join(f"{e['code']} = {e['title']}" for e in exams)
    return text + ("\n>\n" + exam.legend(lectures) if lectures else "")
