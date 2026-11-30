"""Markdown → HTML für Notizen und Klausurvorbereitung.

Neben CommonMark (Tabellen, $…$-Formeln, Checklisten) versteht der Renderer Callouts in
Obsidian-Schreibweise, die als aufklappbare Kästen erscheinen:

    > [!example]- Beispiel: Basiswechsel
    > Inhalt …

„-“ = zugeklappt, „+“ oder nichts = aufgeklappt. ```mermaid-Blöcke werden im Browser zu
Diagrammen. Zeitstempel [hh:mm:ss] und Seitenangaben [Kürzel S. 12] werden hervorgehoben;
Seitenangaben öffnen die Folie.
"""

import re
from html import escape, unescape

from markdown_it import MarkdownIt
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.tasklists import tasklists_plugin

from .prompt import PAGE_RE, TS_RE
from .transcript import parse_ts

# CommonMark wie in üblichen Markdown-Editoren (Listen ohne Leerzeile, 2er-Einrückung),
# plus Tabellen und $…$/$$…$$-Formeln (im Browser mit KaTeX gesetzt). Kein Roh-HTML.
MARKDOWN = (
    MarkdownIt("commonmark", {"html": False})
    .enable(["table", "strikethrough"])
    .use(dollarmath_plugin, double_inline=True)
    .use(tasklists_plugin)  # "- [ ] …" in Checklisten
)

CALLOUT_RE = re.compile(r"^>\s*\[!([A-Za-z]+)\]([+-]?)[ \t]*(.*)$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")

# Typ → (Standardtitel, Symbol)
CALLOUTS = {
    "example": ("Beispiel", "✎"),
    "solution": ("Musterlösung", "✓"),
    "answer": ("Antwort", "✓"),
    "proof": ("Herleitung", "∴"),
    "diagram": ("Diagramm", "◇"),
    "question": ("Frage", "?"),
    "tip": ("Tipp", "💡"),
    "hint": ("Hinweis", "💡"),
    "note": ("Notiz", "ℹ"),
    "info": ("Info", "ℹ"),
    "warning": ("Achtung", "⚠"),
    "important": ("Wichtig", "!"),
}


def _split(markdown: str) -> list[tuple[str, object]]:
    """Zerlegt in ("md", text) und ("callout", (typ, faltung, titel, innen)) – Code-Blöcke bleiben ganz."""
    parts: list[tuple[str, object]] = []
    plain: list[str] = []
    lines = markdown.splitlines()
    i, in_fence = 0, False
    while i < len(lines):
        line = lines[i]
        if FENCE_RE.match(line):
            in_fence = not in_fence
        m = None if in_fence else CALLOUT_RE.match(line)
        if not m:
            plain.append(line)
            i += 1
            continue
        if plain:
            parts.append(("md", "\n".join(plain)))
            plain = []
        inner = []
        i += 1
        while i < len(lines) and lines[i].startswith(">"):
            inner.append(re.sub(r"^> ?", "", lines[i]))
            i += 1
        parts.append(("callout", (m.group(1).lower(), m.group(2), m.group(3).strip(), "\n".join(inner))))
    if plain:
        parts.append(("md", "\n".join(plain)))
    return parts


def _render_blocks(markdown: str) -> str:
    out = []
    for kind, value in _split(markdown):
        if kind == "md":
            out.append(MARKDOWN.render(value))
            continue
        ctype, fold, title, inner = value
        default_title, icon = CALLOUTS.get(ctype, (ctype.capitalize(), "•"))
        title_html = MARKDOWN.renderInline(title) if title else escape(default_title)
        is_open = "" if fold == "-" else " open"
        out.append(
            f'<details class="callout callout-{escape(ctype)}"{is_open}>'
            f'<summary><span class="callout-icon" aria-hidden="true">{icon}</span>{title_html}</summary>'
            f'<div class="callout-body">{_render_blocks(inner)}</div></details>\n'
        )
    return "".join(out)


TS_HTML = '<span class="ts" data-t="{sec}" title="Stelle im Transkript">{ts}</span>'
PAGE_HTML = ('<button type="button" class="page" data-k="{k}" data-p="{p}" title="Folie anzeigen">'
             '{k} S. {p}</button>')
# Aufeinanderfolgende Quellen (nur durch Leerraum getrennt) bilden eine Gruppe am Satzende.
CITE = r'(?:<span class="ts" [^>]*>[^<]*</span>|<button type="button" class="page" [^>]*>[^<]*</button>)'
CITE_GROUP_RE = re.compile(rf"\s*{CITE}(?:\s*{CITE})*")


def render_notes(markdown: str) -> str:
    """Markdown → HTML; Zeitstempel und Seitenangaben werden zu kleinen Quellen-Chips."""
    html = _render_blocks(markdown)
    html = TS_RE.sub(lambda m: TS_HTML.format(sec=parse_ts(m.group(1)), ts=m.group(1)), html)
    html = PAGE_RE.sub(lambda m: PAGE_HTML.format(k=escape(m.group(1)), p=escape(m.group(2))), html)
    return CITE_GROUP_RE.sub(lambda m: f'<span class="src">{m.group(0).strip()}</span>', html)


def strip_title(markdown: str) -> str:
    """Entfernt die erste Überschrift „# …“, wenn die Seite den Titel schon zeigt."""
    return re.sub(r"\A\s*# [^\n]*\n?", "", markdown, count=1)


def with_toc(html: str) -> tuple[str, list[dict]]:
    """Gibt ## und ### Sprungmarken (id="abschnitt-N") und liefert das Inhaltsverzeichnis dazu."""
    toc: list[dict] = []

    def anchor(m: re.Match) -> str:
        text = unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
        if not text:
            return m.group(0)
        toc.append({"level": int(m.group(1)), "text": text, "id": f"abschnitt-{len(toc) + 1}"})
        return f'<h{m.group(1)} id="{toc[-1]["id"]}">{m.group(2)}</h{m.group(1)}>'

    return re.sub(r"<h([23])>(.*?)</h\1>", anchor, html, flags=re.S), toc


def render_inline(text: str) -> str:
    """Einzeilige Markdown-Texte (Glossar-Definitionen) inkl. $…$-Formeln."""
    return MARKDOWN.renderInline(text)
