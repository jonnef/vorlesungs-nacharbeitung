# Vorlesungs-Nacharbeitung

Legt man ein Vorlesungsvideo in einen iCloud-Ordner, entsteht daraus automatisch ein
Transkript mit Zeitstempeln und daraus Lernnotizen nach Themen. Jede Aussage in den
Notizen ist mit dem Video-Zeitstempel `[hh:mm:ss]` und – wenn vorhanden – der
Skriptseite `[Kürzel S. 12]` belegt.

```
iCloud Drive/Dokumente/Studium/Vorlesungen/<Modul>/VL03.mp4
        │  MacBook (M4): mlx-whisper large-v3-turbo, lokal & kostenlos
        ▼
Raspberry Pi 5: Web-App ── passende Skriptseiten + Transkript ──▶ Claude (Opus 5, Batch-API)
        │                                                       Kosten vorab gezählt,
        ▼                                                       Monatsbudget als harte Grenze
iCloud Drive/Dokumente/Studium/<Modul>/Notizen/VL03.md   +   Weboberfläche http://raspberrypi.local:8000
```

| Ordner | Inhalt |
|---|---|
| `server/` | Web-App für den Pi (FastAPI + SQLite): Module, Skript-Upload, Claude-Jobs, Notizen, Kosten |
| `mac/` | Watcher für den Mac: iCloud-Ordner beobachten, transkribieren, Notizen zurückschreiben |
| `install.sh` | Einrichtung von Pi und Mac in einem Schritt (läuft auf dem Mac) |
| `scripts/setup-pi.sh` | Pi-Teil der Einrichtung (wird von `install.sh` per SSH aufgerufen) |

## 1. Claude API mit Kostenbremse einrichten

1. In der [Claude Console](https://console.anthropic.com) unter **Billing** Guthaben
   aufladen (Prepaid) und **Auto-Reload ausschalten**. Mehr als das Guthaben kann dann nie
   abgebucht werden.
2. Unter **Workspaces** einen eigenen Workspace „Vorlesungen“ anlegen und dort ein
   **Spend Limit** pro Monat setzen (z. B. 10 $).
3. In diesem Workspace einen API-Key erzeugen. `install.sh` legt ihn nur auf dem Pi ab.

Zusätzlich kontrolliert die App die Kosten selbst:

- Vor jedem Job zählt sie die Tokens exakt (`count_tokens`) und berechnet die
  **Höchstkosten** (alle Input-Tokens + voll ausgeschöpfter Antwortdeckel).
- Ein Job startet nur, wenn diese Höchstkosten noch ins Monatsbudget passen
  (`MONTHLY_BUDGET_USD`, abzüglich schon ausgegebener und für laufende Jobs reservierter Beträge).
  Sonst bleibt er im Status „Budget reicht nicht“.
- Abgerechnet wird über die **Batch-API** (−50 %). Die tatsächlichen Kosten liest die App aus
  `usage` jeder Antwort und zeigt sie unter „Kosten“.
- Es werden nur die zur Vorlesung passenden Skriptseiten mitgeschickt
  (`SCRIPT_CONTEXT_TOKENS`, Standard 60 000).
- Mit `AUTO_SUBMIT=0` muss jeder Job per Klick freigegeben werden.

**Richtwert:** Eine 90-minütige Vorlesung kostet mit Opus 5 im Batch etwa **0,20–0,40 $**
(ca. 50–85 k Input-Tokens, 8–15 k Output-Tokens inkl. Denkprozess). Die Obergrenze pro Job
liegt bei den Standardeinstellungen um 0,45 $.

## 2. Installation (ein Befehl, auf dem Mac)

Voraussetzungen: Der Pi läuft mit Raspberry Pi OS, ist im selben Netz und hat SSH aktiviert
(im Raspberry Pi Imager unter „Dienste“ oder auf dem Pi mit `sudo raspi-config` →
Interface Options → SSH). Den Claude-API-Key aus Schritt 1 bereithalten.

Im Terminal auf dem Mac:

```bash
git clone https://github.com/jonnef/vorlesungs-nacharbeitung.git ~/vorlesungs-nacharbeitung
~/vorlesungs-nacharbeitung/install.sh
```

Ist das Repository privat und `git clone` fragt nach Zugangsdaten, geht auch: auf GitHub
„Code → Download ZIP“, entpacken nach `~/vorlesungs-nacharbeitung` und dann `install.sh` starten.

Das Skript fragt nach Pi-Adresse, Pi-Benutzer, Monatsbudget und API-Key und erledigt dann alles:

- **Pi:** kopiert die App per SSH, installiert sie, erzeugt das API-Token, trägt Key und Budget
  in `server/.env` ein und richtet den Dienst ein, der mit dem Pi startet.
- **Mac:** installiert Homebrew (falls nötig), ffmpeg, Python und mlx-whisper, lädt das
  Whisper-Modell (~1,6 GB), legt `Studium/Vorlesungen/` an (auf Wunsch mit einem Ordner pro
  vorhandenem Modul) und startet den Watcher als Hintergrunddienst.
- Falls macOS den Zugriff auf iCloud Drive blockiert, öffnet es die Systemeinstellungen an der
  richtigen Stelle. Dann musst du Python einmal den Festplattenvollzugriff geben.

Aktualisieren: `cd ~/vorlesungs-nacharbeitung && git pull && ./install.sh`. Die vorigen Antworten
werden vorgeschlagen, den API-Key fragt es nicht erneut ab.

Nur den Pi aktualisieren, ohne Mac – z. B. von **Windows**: `update-pi-windows.bat` herunterladen
und doppelklicken. Sie fragt nach Pi-Adresse und Branch, verbindet sich per SSH (in Windows 10/11
eingebaut), holt den Stand von GitHub nach `~/vorlesungs-nacharbeitung-src` auf dem Pi und führt
`scripts/update-pi.sh` aus. Daten und `.env` bleiben erhalten. Direkt auf dem Pi geht dasselbe mit
`bash ~/vorlesungs-nacharbeitung-src/scripts/update-pi.sh` (nach `git pull` im Klon).

### Automatisches Deployment (nach jedem Merge auf main)

Wie bei der Budget Book App: Auf dem Pi läuft ein GitHub-Actions-Runner. Workflow
`.github/workflows/ci-deploy.yml`:

1. Bei jedem Pull Request laufen die Tests auf GitHub (grünes Häkchen bzw. rotes Kreuz im PR).
2. Nach einem Merge auf `main` laufen sie noch einmal; sind sie grün, führt der Runner auf dem Pi
   `scripts/update-pi.sh` aus. Das Skript sichert vorher die Datenbank
   (`server/data/backups/`, die neuesten 10) und spielt den vorigen Stand zurück, wenn die App
   nach dem Update nicht antwortet – der Lauf wird dann rot.
3. Von Hand neu deployen: GitHub → Actions → „Tests & Deployment“ → „Run workflow“.

**Einmalig einrichten** (eigener Runner, unabhängig vom Budget-Book-Runner der Organisation):

1. GitHub → dieses Repository → Settings → Actions → Runners → „New self-hosted runner“ →
   Linux / ARM64. Den Token aus der Zeile `./config.sh … --token XXXX` kopieren (gilt eine Stunde).
2. Einen dieser Wege nehmen und bei „Jetzt einrichten?“ mit `j` antworten, Token einfügen:
   - **Mac:** im Repo `git pull`, dann `update-pi-mac.command` im Finder doppelklicken
     (oder `./install.sh` – fragt ebenfalls, solange noch kein Runner eingerichtet ist).
   - **Windows:** `update-pi-windows.bat` (Branch: Enter für `main`).
   - **Handy** (SSH-App wie Termius, Verbindung über Tailscale oder WLAN): als der Benutzer
     anmelden, unter dem die App läuft, und diese Zeile einfügen:

     ```bash
     cd ~ && { [ -d vorlesungs-nacharbeitung-src/.git ] || git clone https://github.com/jonnef/vorlesungs-nacharbeitung.git vorlesungs-nacharbeitung-src; } && cd vorlesungs-nacharbeitung-src && git fetch -q origin && git checkout -q -B main origin/main && bash scripts/update-pi.sh && bash scripts/install-runner.sh
     ```
3. Unter Settings → Actions → Runners steht der Runner danach als „Idle“.

Das Repository ist privat – ein Runner auf dem eigenen Gerät darf nicht an einem öffentlichen
Repository hängen, sonst könnten Pull Requests aus Forks Code auf dem Pi ausführen. Die `.bat`
fragt bei einem privaten Repository nach GitHub-Zugangsdaten (Benutzername + Personal Access
Token); sie wird nach der Einrichtung aber nur noch als Notlösung gebraucht.

Log eines Deployments: GitHub → Actions → jeweiliger Lauf; auf dem Pi
`journalctl -u 'actions.runner.*vorlesungen*' -n 50`.

Nützliches danach:

| | |
|---|---|
| Weboberfläche | `http://raspberrypi.local:8000` |
| Log Mac | `tail -f ~/Library/Logs/vorlesung-watcher.log` |
| Log Pi | `ssh pi@raspberrypi.local journalctl -u vorlesung -f` |
| Daten Pi (Backup) | `~/vorlesungs-nacharbeitung/server/data/` |
| Einstellungen Pi | `~/vorlesungs-nacharbeitung/server/.env`, danach `sudo systemctl restart vorlesung` |

Transkribiert wird nur, während der Mac wach ist. Eine 90-minütige Vorlesung dauert auf
einem M4 mit `large-v3-turbo` grob 5–10 Minuten.

## Benutzung

Alles liegt in `iCloud Drive/Dokumente/Studium/`:

```
Studium/
  Vorlesungen/
    Analysis II/         ← heruntergeladene Videos hier hineinlegen
  Analysis II/           ← dein vorhandener Modulordner
    Skripte/             ← PDFs des Dozenten (auch Unterordner)
    Transkripte/         ← legt der Watcher an
    Notizen/             ← fertige Lernnotizen (Markdown)
    Glossar.md           ← Glossar des Moduls, wächst mit jeder Vorlesung
    Klausurvorbereitung.md ← Klausurthemen des Moduls, wird mit jeder Vorlesung aktualisiert
    Prüfungshinweise.md    ← wörtliche Aussagen des Dozenten zur Klausur, mit Quellen
    Probeklausuren/        ← alte Klausuren/Probeklausuren als PDF hineinlegen
      Eingelesen/          ← legt der Watcher an: Aufgaben + Lösungen der alten Klausuren
      Erstellt/            ← legt der Watcher an: neu erstellte Probeklausuren
```

1. PDFs des Dozenten in `Studium/<Modul>/Skripte/` legen. Jedes Skript bekommt ein Kürzel, das
   in den Seitenangaben erscheint. Andere Dateien im Modulordner werden nicht angefasst.
2. Heruntergeladene Videos (Moodle/Panopto …) in `Studium/Vorlesungen/<Modul>/` legen. Der
   Ordnername muss genauso heißen wie der Modulordner. Ein gut lesbarer Dateiname wird zum Titel,
   z. B. `VL03 Eigenwerte.mp4`.
3. Der Watcher transkribiert, schickt das Transkript an den Pi, der Pi startet den Claude-Job.
   Nach meist unter einer Stunde liegen die Notizen in `Studium/<Modul>/Notizen/` und in der
   Weboberfläche.

In der Weboberfläche sieht man pro Vorlesung Status, Höchstkosten, Notizen, das komplette
Transkript und Warnungen, falls Claude eine Seite oder einen Zeitstempel zitiert, den es
nicht gibt. Werden später weitere Skripte hochgeladen, erzeugt „Neu erstellen“ die Notizen
mit dem neuen Material erneut (die aktualisierte Fassung landet auch wieder in iCloud).

## Aufbau der Weboberfläche

- Oben (auf dem Handy unten): **Heute**, **Module**, **Lernen** (mit der Zahl der heute fälligen und neuen
  Karten) und **Kosten**; rechts zeigt ein Balken, wie viel vom Monatsbudget verbraucht ist.
- Jedes Modul hat Reiter: **Übersicht** (Kacheln für Lernen, Glossar, Concept Map, Prüfungshinweise,
  Klausurvorbereitung, darunter Klausurtermin und Vorlesungen), **Glossar**, **Concept Map**,
  **Prüfungshinweise**, **Klausurvorbereitung**, **Lernseite**, **Probeklausuren** und **Materialien** (Skripte hochladen,
  bemalte Folien zuordnen).
- Vorlesungen mit noch nicht geöffneten Notizen sind mit „NEU“ markiert.

## Startseite „Heute“ und Klausurtermine

Die Startseite zeigt auf einen Blick, was ansteht:

- **Heute:** fällige Wiederholungen, neue Karten für heute und was du heute schon gelernt hast,
  mit „Lernen starten“.
- **Klausuren:** Trag in der Modul-Übersicht den Klausurtermin ein. Dann erscheint das Modul mit
  Countdown, Lernfortschritt (wie viele Karten schon einmal dran waren) und einem Pensum:
  „noch 120 neu → ca. 12 pro Tag“. Das Pensum ist so gerechnet, dass alle neuen Karten bis 3 Tage
  vor der Klausur einmal dran waren; die letzten Tage bleiben für Wiederholungen. Reicht
  `NEW_CARDS_PER_DAY` für alle Klausuren zusammen nicht, steht dort ein Hinweis.
- **Neue Notizen:** Vorlesungen, deren Notizen (oder deren neue Fassung) du noch nicht geöffnet hast.
- **Braucht Aufmerksamkeit:** Aufträge mit Fehler, die auf Freigabe warten (`AUTO_SUBMIT=0`) oder
  für die das Budget nicht reicht – mit Link dorthin, wo man sie neu anstößt.

Mit Klausurtermin passt sich auch das Lernen an:

- Eine Karte kommt **spätestens am Tag vor der Klausur** wieder dran, auch wenn ihr Abstand
  eigentlich länger wäre (die Knöpfe „Gut“/„Leicht“ zeigen den gekürzten Abstand). Nach der
  Klausur wachsen die Abstände normal weiter.
- **Neue Karten** aus dem Modul mit der nächsten Klausur kommen zuerst dran, Module ohne Termin
  oder mit vergangener Klausur danach.

## Lesen in der Weboberfläche

- **Inhaltsverzeichnis:** Am Mac steht rechts neben den Notizen das Inhaltsverzeichnis (der aktuelle
  Abschnitt ist markiert), darunter Karten, fällige Karten und Glossarbegriffe der Vorlesung mit
  „Diese VL lernen“ – das startet „Lernen“ nur mit den Karten dieser Vorlesung. Auf dem Handy liegt das
  Inhaltsverzeichnis aufklappbar über den Notizen.
- **Quellen** stehen als kleine graue Chips am Satzende: `▶ 00:05:00` springt im Transkript (unten auf
  der Seite) an die Stelle, `Skript S. 3` blendet die Folie ein. In der Klausurvorbereitung führt
  `▶ V2 00:05:00` direkt an die Stelle im Transkript der Vorlesung.
- **Aufklappen:** Jeder Abschnitt (## und ###) lässt sich einklappen, dazu „Alles aufklappen“ oben rechts.
  Unter „⋯“ stehen Job-Details, „Notizen neu erstellen“, Transkript und Vorlesungsfolien.
- **Beispiele, Herleitungen, Musterlösungen** stehen in zugeklappten Kästen direkt beim Thema –
  erst selbst überlegen, dann aufklappen. Beispiele des Dozenten tragen einen Zeitstempel, selbst
  ausgedachte sind als „(eigenes Beispiel)“ markiert.
- **Diagramme** (Abläufe, Zusammenhänge, Einteilungen, Funktionsverläufe) zeichnet der Browser
  aus Mermaid-Code, den Claude in die Notizen schreibt.
- **Formeln und Diagramme** funktionieren auch ohne Internet: KaTeX, Mermaid und Cytoscape (Concept Map)
  liegen mit auf dem Pi (`server/app/static/vendor/`).
- **Folien:** Ein Klick auf eine Seitenangabe wie `[Skript S. 12]` blendet die Seite aus dem
  Dozenten-PDF ein (der Pi rendert sie einmal und speichert sie zwischen).
- In den Markdown-Dateien stehen die Kästen in Obsidian-Schreibweise (`> [!example]- …`).
- **Bemalte Folien aus der Vorlesung:** PDFs mit den Anmerkungen des Dozenten aus einer
  bestimmten Vorlesung gehören nach `Studium/<Modul>/Vorlesungsfolien/` (nicht nach `Skripte/`).
  Der Pi ordnet sie über Nummer oder Datum im Dateinamen der Vorlesung zu (`VL03 …`,
  `Vorlesung 3 …`, `03_…`, `14.10.2026`, `2026-10-14`); was nicht eindeutig passt, ordnest du auf
  im Modul unter „Materialien → Folien ohne Vorlesung“ zu, oder du lädst es direkt in der Vorlesung hoch.
  Beim Klick auf eine Seitenangabe erscheint dann über der Skriptseite die bemalte Fassung – die
  passende Seite findet die App über den Folientext. Diese PDFs gehen nicht an Claude (keine Kosten).
- **Suche:** Auf jeder Modulseite durchsucht das Suchfeld die Notizen aller Vorlesungen
  (Groß-/Kleinschreibung egal, `ae`/`oe`/`ue`/`ss` finden auch Umlaute, `"…"` sucht eine Phrase,
  mehrere Wörter müssen im selben Abschnitt stehen). Auf Wunsch auch in den Transkripten. Ein Klick
  auf einen Treffer öffnet die Vorlesung mit allen Treffern markiert, unten rechts kann man von
  Treffer zu Treffer springen.

**Alle Notizen eines Moduls neu erstellen:** Modul → „Alle Notizen neu erstellen …“ zeigt vorher
erwartete und höchste Kosten (etwa 0,35–0,55 $ pro Vorlesung). Bis die neuen Fassungen fertig sind,
bleiben die bisherigen sichtbar. Danach entstehen Glossar und Prüfungshinweise neu und – erst wenn
alle Vorlesungen des Moduls fertig sind – einmal die Klausurvorbereitung.

## Glossar

Zu jedem Modul entsteht automatisch ein Glossar der wichtigsten Begriffe, Formeln und Sätze:

- Sobald die Notizen einer Vorlesung fertig sind, lässt der Pi Claude daraus Glossareinträge
  erstellen (Definition, Formel, Video-Zeitstempel, Skriptseite). Das kostet nur ein paar Cent
  pro Vorlesung, weil nur die Notizen und nicht das ganze Transkript ausgewertet werden.
- Vorlesungen, die schon vor dem Update fertig waren, werden automatisch nachgeholt.
- Kommt ein Begriff in mehreren Vorlesungen vor, wird er zu einem Eintrag mit allen Fundstellen
  zusammengeführt. Abweichende Definitionen bleiben aufklappbar sichtbar.
- Weboberfläche: Modul → „Glossar“, mit Suche und Filter (Begriffe, Formeln, Sätze).
  Der Watcher legt es zusätzlich als `Studium/<Modul>/Glossar.md` in iCloud ab.
- Wird eine Vorlesung neu erstellt, ersetzt ihr neues Glossar die alten Einträge dieser Vorlesung.

## Concept Map

Pro Modul zeigt Modul → „Concept Map“, wie die Begriffe zusammenhängen:

- Knoten sind die Glossarbegriffe (Begriffe, Formeln, Sätze) aus allen Vorlesungen, farbig nach
  Thema. Claude ergänzt die Verbindungen („ist Voraussetzung für“, „ist Spezialfall von“, „wird
  verwendet für“ …). Als Eingabe dient nur das kompakte Glossar, nicht die ganzen Notizen –
  das hält die Kosten klein (grob 0,05–0,15 $ pro Fassung).
- Die Map wird automatisch neu erstellt, sobald eine neue Vorlesung im Glossar ist (wie die
  Klausurvorbereitung wartet sie, bis alle laufenden Notizen und Glossare fertig sind).
- Begriff antippen oder suchen: Nachbarn werden hervorgehoben, darunter stehen Definition,
  Verbindungen und die Vorlesungen, in denen er vorkommt. „Alle Vorlesungen“ lässt sich auf eine
  Vorlesung einschränken, um zu sehen, was dort dazukam. Darunter gibt es alles auch als Liste.

## Lernen: Karteikarten und Übungsaufgaben

Unter „Lernen“ (oben in der Leiste) liegen Karteikarten und Übungsaufgaben aller Module in
einem gemeinsamen Stapel:

- Die Karten fragen den **Stoff** ab, nicht die Vorlesung: Verständnis, Begründungen,
  Vergleiche, Beispiele und Anwendung statt „Was stand auf Folie 12?“. Folien und Zeitstempel
  stehen nur als Quelle auf der Rückseite. Ältere Karten lassen sich unter „Karten verwalten →
  Karten neu erstellen …“ im neuen Stil neu erstellen (ungelernte werden ersetzt, gelernte
  archiviert).
- Sobald die Notizen einer Vorlesung fertig sind, erstellt Claude daraus Karteikarten
  (Frage → Antwort) und – bei Rechenstoff wie Mathe – Übungsaufgaben mit vollständigem
  Lösungsweg. Als Kontext dienen die Notizen und die darin zitierten Skriptseiten.
- Jede Aufgabe gibt es in 3 Varianten mit anderen Zahlen; bei jeder Wiederholung kommt die
  nächste, damit man den Rechenweg übt und nicht das Ergebnis auswendig lernt.
- Aufgaben, die einen Taschenrechner brauchen, sind markiert. Mit „Ohne Taschenrechner“ blendet
  man sie aus, z. B. unterwegs. Außerdem lässt sich nach Modul und Art (Karten/Aufgaben) filtern.
- **Aufbau:** Die Karte steht ganz oben, darunter „Antwort zeigen“ sowie „🎤 Sprechen“ und „✍︎ Tippen“
  (bei Aufgaben „📷 Foto vom Rechenweg“). Sobald du antwortest, rutschen Lösung und Bewertung unter
  das Gespräch, damit du nach Claudes Einschätzung direkt bewerten kannst. Modul, Art und „Ohne
  Taschenrechner“ stecken im Knopf oben rechts. Unter der Karte zeigen Balken den Fortschritt für heute
  und bis zur Klausur.
- Wiederholt wird wie bei Anki: Lösung aufdecken, dann „Nochmal“, „Schwer“, „Gut“ oder
  „Leicht“ (auch mit den Tasten 1–4). Leertaste deckt die Lösung auf. Pro Tag kommen höchstens `NEW_CARDS_PER_DAY` neue Karten dazu.
- Karten **archivieren** (kommen nicht mehr dran, wiederherstellbar) oder **löschen** (endgültig;
  entstehen auch bei einer neuen Fassung der Notizen nicht wieder) – direkt beim Lernen oder unter
  „Karten verwalten“, wo alle Karten nach Modul, aktiv/archiviert und per Suche aufgelistet sind.
- **Antworten besprechen** (optional): Unter jeder Karteikarte gibt es einen kleinen Chat. Du
  antwortest in eigenen Worten (getippt oder diktiert – Füllwörter und Versprecher stören nicht, die
  App zeigt, wie sie dich verstanden hat). Claude vergleicht deine Antwort mit der Musterantwort
  und schlägt einen Knopf vor (falsch → Nochmal, teilweise → Schwer, richtig → Gut). Danach kannst
  du widersprechen oder nachhaken; Claude geht darauf ein, passt die Bewertung an, wenn du recht
  hast, und sagt es, wenn die Musterantwort selbst ungenau ist. Bei Aufgaben rechnest du auf Papier
  und schickst ein **Foto vom Rechenweg** – Claude sagt, wo der erste Fehler steckt, und du kannst
  darüber ebenso diskutieren. Das läuft sofort (ohne Batch-Rabatt) mit Claude Haiku: grob
  0,02–0,05 Cent pro Nachricht, ein Foto etwas mehr; die Kosten erscheinen unter „Kosten“ und
  zählen zum Monatsbudget. Der Verlauf wird nicht gespeichert.
- **Sprechen:** Mit 🎤 nimmst du deine Antwort direkt in der App auf (■ beendet die Aufnahme). Der
  Pi erkennt sie mit **Whisper** (lokal, nichts verlässt den Pi), der Text landet als deine
  Nachricht im Chat. Die Kartenfrage hilft Whisper bei Fachbegriffen; Füllwörter und Versprecher
  entfernt Claude beim Besprechen („Verstanden als …“). Rechne mit einigen Sekunden Wartezeit,
  je nach Länge der Antwort. Die Aufnahme braucht HTTPS (Browser-Vorgabe) – siehe „HTTPS über
  Tailscale“; über `http://` bleibt das Diktieren der Handy-Tastatur.
- **Automatisch aussortiert** wird, was sicher nicht in die Klausur gehört: Organisatorisches
  (Termine, Abgaben, Anmeldung …), vom Dozenten ausdrücklich als „kommt nicht dran“ genannte
  Themen und Karten ohne Lerninhalt. Jede Karte wird einmal geprüft, sobald im Modul keine Notizen,
  Karten oder Prüfungshinweise mehr entstehen (ein paar Cent pro Modul). Aussortierte Karten landen
  mit Grund im Archiv und lassen sich wiederherstellen; wiederhergestellte werden nie erneut
  aussortiert. „Erneut prüfen“ unter „Karten verwalten“ prüft alle aktiven Karten noch einmal.
- Wird eine Vorlesung neu erstellt, werden ihre noch nie gelernten Karten ersetzt; schon gelernte
  bleiben samt Lernstand erhalten.
- **Kosten:** grob 0,05–0,20 $ pro Vorlesung (Batch). Auch für bereits vorhandene Vorlesungen
  werden einmalig Karten erstellt – das Monatsbudget gilt wie immer als harte Grenze.

## Prüfungshinweise

Getrennt von der Klausurvorbereitung (die gewichtet und zusammenfasst) gibt es pro Modul die
**Prüfungshinweise**: ausschließlich das, was der Dozent **ausdrücklich** zur Klausur gesagt hat.

- Pro Hinweis: wörtliches Zitat aus dem Transkript, Thema, ein Satz Einordnung, Vorlesung +
  Zeitstempel (Klick springt im Transkript an die Stelle) und passende Skriptseiten.
- Arten: **klausurrelevant**, **kommt nicht dran**, **Klausurformat & Organisation**
  (Hilfsmittel, Aufgabentypen, Punkte …) und **typischer Fehler** – in der Weboberfläche filterbar.
- Jedes Zitat wird gegen das Transkript geprüft; steht es dort nicht wörtlich, wird es markiert.
- Ausgewertet werden nur die Transkript-Stellen rund um Hinweiswörter („Klausur“, „kommt dran“,
  „müssen Sie können“, „Hilfsmittel“ …) mit etwas Kontext – das kostet nur wenige Cent pro
  Vorlesung. Ohne solche Stellen gibt es keinen Claude-Aufruf.
- Die Klausurvorbereitung nutzt die geprüften Hinweise als verlässlichste Quelle.
- Weboberfläche: Modul → „Prüfungshinweise“. Der Watcher legt sie als
  `Studium/<Modul>/Prüfungshinweise.md` in iCloud ab.

## Klausurvorbereitung

Zu jedem Modul entsteht außerdem eine **Klausurvorbereitung**: eine Datei mit den vom Dozenten
ausdrücklich genannten Klausurthemen, den Kernthemen nach Relevanz (mit Formeln), typischen
Fehlern, **8–12 Übungsaufgaben im Stil des Dozenten** (Aufgabentypen und Formulierungen aus
seinen Vorlesungen und Klausurhinweisen) mit aufklappbarem Tipp und Musterlösung, Kurzfragen
mit aufklappbarer Antwort und einer Checkliste zum Abhaken.

- Grundlage sind die fertigen Notizen aller Vorlesungen des Moduls plus die Stellen im
  Transkript, an denen der Dozent „Klausur“, „prüfungsrelevant“, „wichtig“ o. Ä. sagt – nicht
  die kompletten Transkripte.
- Sie wird neu erstellt, sobald neue Notizen fertig sind (erst wenn im Modul keine Notizen
  mehr in Arbeit sind). Für bereits vorhandene Vorlesungen entsteht sie automatisch nach dem Update.
- Quellen lauten `[V2 00:41:10]` (Vorlesung + Zeitstempel) und `[Kürzel S. 12]`; in der
  Weboberfläche führen sie direkt zur Vorlesung.
- Weboberfläche: Modul → „Klausurvorbereitung“ (mit „Neu erstellen“). Der Watcher legt sie
  als `Studium/<Modul>/Klausurvorbereitung.md` in iCloud ab.
- Kosten: je nach Anzahl der Vorlesungen etwa 0,20–0,60 $ pro Fassung (Batch-Preise).

## Probeklausuren

Pro Modul (Reiter **Probeklausuren**) lassen sich alte Klausuren einlesen und auf Knopfdruck neue
Probeklausuren im selben Stil erstellen – für jedes Fach, nicht nur Rechenaufgaben (Verständnisfragen,
Fallbearbeitungen, Essays, Multiple Choice, Programmieraufgaben …).

**Alte Klausuren einlesen**

- PDF hochladen (Web-App) oder in `Studium/<Modul>/Probeklausuren/` legen (der Watcher lädt es hoch).
  Auch eingescannte Klausuren gehen: Claude bekommt das PDF direkt und liest Text, Formeln, Tabellen und
  Skizzen.
- Heraus kommt die Klausur zum Üben: Bearbeitungszeit, Punkte, Hilfsmittel und alle Aufgaben mit
  zugeklappter Lösung – aus dem PDF, wenn eine drinsteht, sonst eine von Claude erstellte Musterlösung
  (so gekennzeichnet). **Mitgelieferte Lösungen werden nachgerechnet:** Claude prüft jede Lösung aus dem PDF
  unabhängig (Rechnung, Zwischenergebnisse, Argumentation) und markiert sie als „nachgerechnet ✓“,
  „⚠ vermutlich fehlerhaft“ (mit Prüfvermerk: was falsch ist und was richtig wäre) oder „nicht sicher
  geprüft“. Fehlerhafte stehen oben auf der Seite und in der Liste. Der Prüfvermerk gilt auch bei der
  Korrektur deiner Antworten und für neue Probeklausuren – wer richtig statt wie die fehlerhafte Vorlage
  rechnet, bekommt die Punkte. Hat eine Klausur eine Fassung mit und eine ohne Lösung, nur die mit Lösung
  hochladen (sonst steht sie doppelt in der Liste). Früher eingelesene Klausuren prüft „Neu einlesen“.
  Dazu eine kurze Beschreibung des Stils (Aufbau, Aufgabentypen, typische
  Formulierungen). Ergeben die Aufgaben nicht die angegebene Punktzahl oder war etwas unleserlich, steht
  ein Hinweis dabei.
- Eingelesene Klausuren fließen auch in die **Klausurvorbereitung** ein (Kürzel K1, K2, …): Themen aus
  Altklausuren gelten als hoch relevant, die Übungsaufgaben folgen ihrem Format. Nach dem Einlesen wird
  die Klausurvorbereitung deshalb automatisch neu erstellt.
- Kosten: etwa 0,05–0,30 $ pro Klausur (je nach Seitenzahl). Höchstens 100 Seiten pro PDF.

**Neue Probeklausur auf Abruf**

- „Neue Probeklausur erstellen“, optional mit Wünschen („nur Kapitel 3–5“, „mehr Verständnisfragen“,
  „45 Minuten“, „schwerer als die Altklausur“ …).
- Grundlage: die eingelesenen alten Klausuren (Format, Punkte, Aufgabentypen, Stil), die Notizen aller
  Vorlesungen und die Prüfungshinweise des Dozenten. Etwa die Hälfte der Aufgaben sind Abwandlungen der
  alten Aufgaben (andere Zahlen, anderer Fall, umgedrehte Frage), der Rest sind neu erfundene Fragen zu
  Themen aus den Vorlesungen. Was laut Dozent nicht drankommt, bleibt draußen.
- Jede Aufgabe hat eine zugeklappte **Musterlösung mit Punkteverteilung** und Quellen (`[V2 00:41:10]`
  führt zur Stelle in der Vorlesung). Jede neue Probeklausur kennt die Aufgaben der früheren und
  wiederholt sie nicht.
- Es geht auch ohne alte Klausur (dann im Format, das der Dozent angekündigt hat) oder nur mit alten
  Klausuren ohne Notizen.
- Probeklausuren lassen sich direkt in der App bearbeiten und korrigieren (siehe unten).
- Fertig nach meist einigen Minuten (Batch-API); mit Mitteilungen aufs Handy kommt „Probeklausur 3
  fertig“. Der Watcher legt sie als `Studium/<Modul>/Probeklausuren/Erstellt/Probeklausur 3.md` ab.
- Kosten: etwa 0,10–0,50 $ pro Probeklausur, je nach Zahl der Vorlesungen. Wie immer werden die
  Höchstkosten vorab gezählt und gegen das Monatsbudget geprüft.

**Bearbeiten und korrigieren lassen**

Unter jeder Aufgabe (neu erstellte wie eingelesene alte Klausuren) steht ein Feld **„Deine Lösung“**:

- **Tippen** (oder mit der Diktierfunktion der Tastatur sprechen) – Formeln gehen auch als Text, z. B.
  „lambda = 3“. Rechenwege auf Papier: **„📷 Foto hinzufügen“**, mehrere Seiten pro Aufgabe möglich.
  Alles wird beim Tippen gespeichert; ein angefangener Versuch ist beim nächsten Öffnen wieder da, auch
  auf einem anderen Gerät.
- **„Klausur starten“** startet den Countdown über die Bearbeitungszeit (ohne Angabe eine Stoppuhr) und
  klappt alle Lösungen zu. Die Zeit läuft auf dem Pi, also auch nach dem Neuladen weiter.
- **„Abgeben“** (Standard, wie in der echten Klausur): Claude korrigiert alle Aufgaben auf einmal (parallel,
  meist unter einer Minute) nach dem Bewertungsschema der Musterlösung – **Punkte pro Aufgabe und
  Teilaufgabe**, Folgefehler werden wie in einer echten Korrektur berücksichtigt, andere richtige Wege
  zählen genauso. Dazu kurze Rückmeldung, wo der **erste Fehler** steckt, was fehlt und was Claude auf den
  Fotos gelesen hat. Oben stehen Gesamtpunkte und Prozent.
- **„Jetzt prüfen“** korrigiert eine einzelne Aufgabe sofort, zum Üben zwischendurch. Bleibt die Antwort
  danach gleich, zählt diese Korrektur beim Abgeben mit; wird sie geändert, wird sie neu korrigiert.
- **Nachhaken oder widersprechen** unter jeder Korrektur („Mein Weg über die Spur ist doch auch richtig?“).
  Hat man recht, passt Claude die Punkte an.
- Alle Versuche bleiben gespeichert („Deine Versuche“, in der Liste „zuletzt 38/60 Punkte“). Aufgaben mit
  weniger als 60 % der Punkte gelten als **Schwachstellen**: Beim Erstellen einer neuen Probeklausur übt
  sie diese Fähigkeiten gezielt mit neuen Aufgaben (abwählbar).
- Kosten: Korrektur sofort, nicht über die Batch-API, mit `PROBEKLAUSUR_KORREKTUR_MODEL` (Standard
  Sonnet 5.5) – grob 0,01–0,03 $ pro Aufgabe, mit Fotos etwas mehr. Vor dem Abgeben wird geprüft, ob die
  Höchstkosten ins Monatsbudget passen; die Kosten stehen unter „Kosten“.

## Lernseite

Zum Lernen, **bevor** du dich an eine Probeklausur setzt: Der Reiter **Lernseite** erklärt die Themen, die
in deinen Probeklausuren geprüft werden.

- Unter „Neue Lernseite“ die Probeklausuren auswählen (alte und neu erstellte, voreingestellt alle) und bei
  Bedarf Wünsche angeben („Eigenwerte ganz von vorn“, „ich habe nur 30 Minuten“). Von einer Probeklausur
  führt **„💡 Themen vorher erklären lassen“** direkt dorthin, mit nur dieser Klausur ausgewählt.
- Oben steht ein Überblick, welches Thema in welcher Aufgabe vorkommt und wie viele Punkte es bringt. Zu
  jedem Thema: worum es geht, was man wissen muss, Vorgehen Schritt für Schritt, ein durchgerechnetes
  Beispiel, typische Fehler und zugeklappte Kontrollfragen. Am Ende eine Checkliste zum Abhaken (wird im
  Browser gemerkt).
- **Verrät die Aufgaben nicht:** Claude ist angewiesen, eigene Beispiele zu nehmen und weder Aufgaben noch
  Lösungen der Klausuren wiederzugeben – nur Thema, Aufgabentyp und Punkte.
- Grundlage sind außerdem die Notizen aller Vorlesungen, die Prüfungshinweise und deine **Schwachstellen**
  aus früheren Versuchen, die besonders gründlich erklärt werden. Quellen führen zur Stelle in der Vorlesung.
- Entsteht nur auf Abruf über die Batch-API: meist nach einigen Minuten fertig, manchmal später – also am
  besten etwas vor dem Lernen starten. Mit Mitteilungen aufs Handy kommt „Lernseite fertig“. Frühere
  Fassungen bleiben abrufbar.
- Die Höchstkosten werden wie immer vorab gegen das Monatsbudget geprüft (mit dem Standardmodell rund
  0,60 $ plus Eingabe; tatsächlich meist deutlich weniger).

## Als App aufs Handy (Home-Bildschirm)

Die Weboberfläche lässt sich wie eine App installieren – mit Icon, im Vollbild ohne Browserleiste und
mit Lernen ohne Verbindung. Voraussetzung ist HTTPS (siehe „HTTPS über Tailscale“ unten); über
`http://<IP>:8000` klappt nur das Icon, nicht der Offline-Teil.

- **iPhone/iPad:** die HTTPS-Adresse in **Safari** öffnen → Teilen → „Zum Home-Bildschirm“.
- **Android:** in Chrome → Menü → „App installieren“.

**Offline:**

- Jede Seite, die du angesehen hast, bleibt gespeichert und ist ohne Netz lesbar (Notizen, Glossar,
  Klausurvorbereitung …), ebenso angesehene Folienbilder. Oben erscheint dann „Offline · gespeicherte
  Ansicht“. Mit Netz kommt immer die frische Fassung; reagiert der Pi 5 Sekunden lang nicht, zeigt die App
  die gespeicherte.
- **Lernen ohne Verbindung:** Beim Öffnen von „Heute“ oder „Lernen“ speichert die App im Hintergrund ein
  Lernpaket – heute und morgen fällige Wiederholungen plus die neuen Karten des Tages (höchstens 150).
  Ohne Netz zeigt „Lernen“ diese Karten; die Bewertungen bleiben auf dem Gerät und werden automatisch
  übertragen, sobald der Pi wieder erreichbar ist (mit dem Tag, an dem du gelernt hast; doppelt
  übertragene zählen nicht doppelt). Besprechen mit Claude, Sprechen und Folien gehen nur online.
- iOS löscht gespeicherte Daten einer Web-App, wenn sie mehrere Wochen nicht geöffnet wurde – noch nicht
  übertragene Bewertungen also nicht ewig liegen lassen.

**Mitteilungen:** Auf „Heute“ unter „Mitteilungen“ → „Einschalten“ (pro Gerät; auf dem iPhone erst,
nachdem die App auf dem Home-Bildschirm liegt, ab iOS 16.4). Dann kommt eine Mitteilung,

- sobald die **Notizen** einer Vorlesung fertig sind (Antippen öffnet sie; bei „Alle Notizen neu erstellen“
  ersetzt jede neue die vorige desselben Moduls), und
- einmal am Tag um `PUSH_REMINDER_TIME` (Standard 18:00) eine **Erinnerung**, wenn noch Karten anstehen –
  z. B. „12 Karten für heute · 9 fällig · 3 neu · Analysis II: Klausur in 9 Tagen“.

„Test“ schickt eine Probe-Mitteilung. Die Mitteilungen laufen über den Push-Dienst des Geräts (Apple bzw.
Google), ihr Inhalt ist verschlüsselt; die Schlüssel dafür legt der Pi beim ersten Mal in
`server/data/vapid.pem` an. Kommt auf dem iPhone nichts an, in `server/.env` `PUSH_CONTACT=mailto:<deine
Adresse>` setzen (Apple prüft diesen Absender) und neu starten.

## HTTPS über Tailscale (optional)

Über `http://<IP>:8000` funktioniert alles außer dem Mikrofon-Knopf beim Lernen und dem Offline-Teil der
App – Browser geben beides nur auf HTTPS-Seiten frei. Mit Tailscale bekommt der Pi eine HTTPS-Adresse mit
gültigem Zertifikat, erreichbar nur in deinem Tailnet:

1. In der Tailscale-Verwaltung unter **DNS** „MagicDNS“ und „HTTPS Certificates“ einschalten.
2. Auf dem Pi: `sudo tailscale serve --bg 8000`
3. Die App ist dann unter `https://<pi-name>.<tailnet>.ts.net` erreichbar (`tailscale serve status`
   zeigt die Adresse).

Rückgängig: `sudo tailscale serve --https=443 off`.

## Entwicklung

```bash
cd server
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

Die Tests ersetzen den Claude-Client durch eine Attrappe und kosten nichts.

## Einstellungen (`server/.env`)

**Token-Deckel:** Jeder `…_MAX_TOKENS`-Wert begrenzt Antwort *und* Denkprozess. Wird eine Antwort beim
Deckel abgeschnitten, startet die App für Glossar, Prüfungshinweise, Karteikarten, Kartenprüfung,
Concept Map und Klausurvorbereitung automatisch einen neuen Versuch mit doppeltem Deckel (bis zur
Modellgrenze von 128 000 Tokens; das Monatsbudget gilt wie immer). Eine abgeschnittene
Klausurvorbereitung bleibt so lange sichtbar. Notizen werden nicht automatisch wiederholt (das zöge
Glossar, Karten und Hinweise mit sich) – dort bei Bedarf `MAX_OUTPUT_TOKENS` erhöhen und „Neu erstellen“.
Höhere Deckel kosten nur, was tatsächlich erzeugt wird; sie erhöhen aber die vorab reservierten
Höchstkosten eines Auftrags.

| Variable | Standard | Bedeutung |
|---|---|---|
| `CLAUDE_MODEL` | `claude-opus-5` | Modell für die Notizen |
| `CLAUDE_EFFORT` | `high` | Denkaufwand (`low` … `max`), beeinflusst Qualität und Kosten |
| `MAX_OUTPUT_TOKENS` | `32000` | Deckel für Antwort + Denkprozess |
| `SCRIPT_CONTEXT_TOKENS` | `60000` | max. Tokens an Skriptseiten pro Vorlesung |
| `MONTHLY_BUDGET_USD` | `10` | harte Monatsgrenze in der App |
| `AUTO_SUBMIT` | `1` | `0` = jeden Job manuell freigeben |
| `GLOSSARY_EFFORT` | `medium` | Denkaufwand für die Glossar-Auswertung |
| `GLOSSARY_MAX_TOKENS` | `10000` | Deckel für die Glossar-Antwort |
| `CONCEPTMAP_EFFORT` | `medium` | Denkaufwand für die Concept Map |
| `CONCEPTMAP_MAX_TOKENS` | `32000` | Deckel für die Concept-Map-Antwort (inkl. Denkprozess) |
| `CONCEPTMAP_MAX_TERMS` | `80` | Höchstens so viele Begriffe auf der Map – bei größeren Glossaren die zentralen |
| `CARDCHECK_EFFORT` | `medium` | Denkaufwand beim Aussortieren der Karten |
| `CARDCHECK_MAX_TOKENS` | `8000` | Deckel für die Antwort beim Aussortieren |
| `ANSWER_CHECK_MODEL` | `claude-haiku-5-5` | Modell für das Prüfen von Antworten beim Lernen (sofort, ohne Batch) |
| `ANSWER_PHOTO_MODEL` | (leer) | Modell für Fotos vom Rechenweg; leer = wie `ANSWER_CHECK_MODEL` (z. B. `claude-opus-5` für gründlichere Prüfung) |
| `ANSWER_CHECK_EFFORT` | `low` | Denkaufwand beim Prüfen (höher = gründlicher, langsamer) |
| `ANSWER_CHECK_MAX_TOKENS` | `4000` | Deckel für eine Prüfung (inkl. Denkprozess) |
| `WHISPER_MODEL` | `small` | Spracherkennung auf dem Pi: `base` schneller, `medium` genauer, aber deutlich langsamer |
| `WHISPER_BEAM` | `1` | `1` = schnell, `5` = etwas genauer und langsamer |
| `WHISPER_THREADS` | `4` | CPU-Kerne für die Spracherkennung |
| `CARDS_EFFORT` | `medium` | Denkaufwand für Karteikarten und Übungsaufgaben |
| `CARDS_MAX_TOKENS` | `32000` | Deckel für die Karteikarten-Antwort (inkl. Denkprozess) |
| `CARDS_SCRIPT_TOKENS` | `15000` | Wie viele Tokens zitierter Skriptseiten mitgeschickt werden |
| `NEW_CARDS_PER_DAY` | `20` | Neue Karten pro Tag beim Lernen (über alle Module) |
| `HINTS_EFFORT` | `medium` | Denkaufwand für die Prüfungshinweise |
| `HINTS_MAX_TOKENS` | `8000` | Deckel für die Prüfungshinweise einer Vorlesung |
| `EXAM_EFFORT` | `high` | Denkaufwand für die Klausurvorbereitung |
| `EXAM_MAX_TOKENS` | `64000` | Deckel für die Klausurvorbereitung (inkl. Denkprozess) |
| `PROBEKLAUSUR_EFFORT` | `high` | Denkaufwand beim Einlesen und Erstellen von Probeklausuren |
| `PROBEKLAUSUR_EINLESEN_MAX_TOKENS` | `32000` | Deckel fürs Einlesen einer alten Klausur (inkl. Musterlösungen) |
| `PROBEKLAUSUR_NEU_MAX_TOKENS` | `48000` | Deckel für eine neue Probeklausur |
| `PROBEKLAUSUR_KORREKTUR_MODEL` | `claude-sonnet-5-5` | Modell für die Korrektur deiner Lösungen (z. B. `claude-opus-5` für strengere Prüfung) |
| `PROBEKLAUSUR_KORREKTUR_EFFORT` | `medium` | Denkaufwand bei der Korrektur |
| `PROBEKLAUSUR_KORREKTUR_MAX_TOKENS` | `8000` | Deckel pro korrigierter Aufgabe bzw. Nachfrage |
| `LERNSEITE_EFFORT` | `medium` | Denkaufwand für die Lernseite |
| `LERNSEITE_MAX_TOKENS` | `48000` | Deckel für eine Lernseite (inkl. Denkprozess) |
| `PUSH_REMINDER_TIME` | `18:00` | Uhrzeit der täglichen Erinnerung an fällige Karten (leer = keine) |
| `PUSH_CONTACT` | `mailto:vorlesungen@example.org` | Absender-Kontakt für den Push-Dienst; bei Problemen auf dem iPhone die eigene Adresse eintragen |
| `API_TOKEN` | – | gemeinsamer Schlüssel für den Mac-Watcher |
| `WEB_PASSWORD` | – | optionales Passwort für die Weboberfläche |
