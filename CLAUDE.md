# Hinweise für Claude

## Branches

- Branch-Namen beschreiben das Feature, keine zufälligen Namen:
  `feature/<kurzbeschreibung>` für neue Funktionen, `fix/<kurzbeschreibung>` für Fehlerbehebungen
  (Kleinbuchstaben, Bindestriche, deutsch), z. B. `feature/antworten-besprechen-sprache`,
  `fix/spracherkennung-audio-einlesen`.

## Entwicklung

- Oberfläche, Commit-Messages, README und Kommentare auf Deutsch.
- Tests: `cd server && .venv/bin/python -m pytest` (Claude-Client ist eine Attrappe, kostet nichts).
- Neue Funktionen im README beschreiben.
