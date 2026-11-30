from app import pricing
from app.prompt import build_request, validate_citations
from app.scripts import extract_pages, make_kuerzel
from app.selection import select_pages
from app.transcript import fmt_ts, format_transcript, merge_segments, parse_ts

from .conftest import SEGMENTS


def test_timestamps_roundtrip():
    assert fmt_ts(3725.9) == "01:02:05"
    assert parse_ts("01:02:05") == 3725


def test_merge_segments_into_blocks():
    blocks = merge_segments(SEGMENTS, block_sec=30)
    assert len(blocks) == 2
    assert blocks[0]["text"].startswith("Heute") and "gestreckt" in blocks[0]["text"]
    assert format_transcript(SEGMENTS).splitlines()[1].startswith("[00:00:40]")


def test_extract_pages(sample_pdf):
    pages = extract_pages(sample_pdf)
    assert [p[1] for p in pages] == ["1", "2"]
    assert "Eigenwerte" in pages[0][2]


def test_kuerzel_unique():
    assert make_kuerzel("VL 3 – Lineare Algebra.pdf", set()) == "VL_3_Lineare_Algebra"
    assert make_kuerzel("a.pdf", {"a"}) == "a_2"


def test_select_all_pages_when_budget_allows():
    pages = [{"id": i, "text": f"Seite {i} Text"} for i in range(5)]
    assert select_pages(pages, SEGMENTS, token_budget=10_000) == pages


def test_select_relevant_pages_when_over_budget():
    filler = "Integral Stammfunktion Substitution " * 40
    pages = [{"id": i, "text": filler} for i in range(10)]
    pages[7] = {"id": 7, "text": "Eigenwerte Eigenvektor Matrix gestreckt " * 40}
    chosen = select_pages(pages, SEGMENTS, token_budget=600)
    assert [p["id"] for p in chosen] == [7]


def test_validate_citations():
    notes = "a [00:00:10] [Skript S. 1] b [02:00:00] [Skript S. 9] c [Andere S. 1]"
    warnings = validate_citations(notes, duration_sec=3600, known_pages={("Skript", "1")})
    assert len(warnings) == 3
    assert "02:00:00" in warnings[0]


def test_build_request_escapes_and_contains_rules():
    params = build_request(model="claude-opus-5", effort="high", max_tokens=1000, title="VL <1>",
                           segments=SEGMENTS, pages=[{"kuerzel": "S", "label": "3", "text": "a < b"}])
    content = params["messages"][0]["content"]
    assert 'kuerzel="S" seite="3"' in content and "a &lt; b" in content
    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"] == {"effort": "high"}


def test_cost_batch_discount():
    # 1 Mio. Input + 1 Mio. Output bei Opus 5: (5 + 25) * 0.5
    assert pricing.cost_usd("claude-opus-5", 1_000_000, 1_000_000) == 15.0
    assert pricing.cost_usd("claude-opus-5", 1_000_000, 0, batch=False) == 5.0


def test_render_notes_lists_math_and_citations():
    from app.main import render_notes

    html = render_notes(
        "# T\nText\n- Punkt $a_1 * b_2$ [00:01:02] [Skript S. 3]\n  - Unterpunkt\n- <b>x</b>\n\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n"
    )
    assert "<ul>\n<li>Punkt" in html and html.count("<ul>") == 2  # Liste ohne Leerzeile, verschachtelt
    assert '<span class="math inline">a_1 * b_2</span>' in html  # Formel unverändert
    assert '<span class="src"><span class="ts" data-t="62" title="Stelle im Transkript">00:01:02</span>' in html
    assert 'class="page" data-k="Skript" data-p="3"' in html and ">Skript S. 3</button></span>" in html
    assert "&lt;b&gt;" in html and "<table>" in html


def test_render_callouts_fold_and_nest():
    from app.render import render_notes

    html = render_notes(
        "Vorher\n\n> [!example]- Beispiel: Basis\n> Rechnung $x$\n>\n> > [!solution]+\n> > Lösung\n\n"
        "```\n> [!note] kein Callout im Code\n```\n\n> [!diagram] Ablauf\n> ```mermaid\n> graph TD; A-->B\n> ```\n"
    )
    assert '<details class="callout callout-example"><summary>' in html  # "-" = zugeklappt
    assert "Beispiel: Basis</summary>" in html and '<span class="math inline">x</span>' in html
    assert '<details class="callout callout-solution" open>' in html and "Musterlösung</summary>" in html
    assert "&gt; [!note] kein Callout im Code" in html
    assert '<details class="callout callout-diagram" open>' in html and 'class="language-mermaid"' in html
    assert "<p>Vorher</p>" in html


def test_search_notes_sections_umlauts_and_phrases():
    from app import search

    notes = ("# VL\n\n## Themen\n\n### Eigenwerte\n- $\\lambda$ ist **Eigenwert**, wenn $Av = \\lambda v$ [00:05:00]\n"
             "\n> [!example]- Beispiel: Größe der Matrix\n> Die Matrix ist quadratisch.\n"
             "\n> [!diagram]+ Ablauf\n> ```mermaid\n> flowchart TD; A[\"Eigenwert\"]-->B\n> ```\n"
             "\n### Basis\n- Eine Basis ist linear unabhängig\n")
    hits = search.search_notes(notes, search.terms("eigenwert"))
    assert [h["section"] for h in hits] == ["Themen › Eigenwerte"]
    assert hits[0]["lines"] == ['<span class="math inline">\\lambda</span> ist <mark>Eigenwert</mark>, wenn '
                                '<span class="math inline">Av = \\lambda v</span> [00:05:00]']
    assert search.search_notes(notes, search.terms("lambda")) == []  # LaTeX-Befehle zählen nicht
    # ae/oe/ue/ss finden Umlaute, Groß-/Kleinschreibung egal
    assert search.search_notes(notes, search.terms("GROESSE"))[0]["lines"] == [
        "Beispiel: <mark>Größe</mark> der Matrix"]
    # Mehrere Wörter: alle im selben Abschnitt; Phrase zusammenhängend
    assert search.search_notes(notes, search.terms("basis eigenwert")) == []
    assert len(search.search_notes(notes, search.terms('"linear unabhängig"'))) == 1
    assert search.search_notes(notes, search.terms('"unabhängig linear"')) == []


def test_search_transcript_blocks():
    from app import search

    segs = [{"start": 0.0, "end": 5.0, "text": "Heute Eigenwerte."},
            {"start": 65.0, "end": 70.0, "text": "Das kommt in der Prüfung."}]
    hits = search.search_transcript(segs, search.terms("pruefung"))
    assert hits == [{"seconds": 65, "ts": "00:01:05", "text": "Das kommt in der <mark>Prüfung</mark>."}]


def test_lecture_order_by_date_number_or_arrival():
    from app import ordering

    by_date = [{"source_filename": "LA 21.10.2026.mp4", "created_at": "2026-10-01"},
               {"source_filename": "LA 2026-10-07.mp4", "created_at": "2026-10-20"},
               {"source_filename": "LA 14.10.26.mp4", "created_at": "2026-10-02"}]
    assert ordering.annotate(by_date) == "date"
    assert [l["sort_key"] for l in by_date] == [2, 0, 1]
    assert by_date[2]["lecture_date"] == "2026-10-14"

    by_number = [{"source_filename": "VL10 Fourier.mp4", "created_at": "2026-10-01"},
                 {"source_filename": "VL9 Reihen.mp4", "created_at": "2026-10-20"}]
    assert ordering.annotate(by_number) == "number"
    assert [l["sort_key"] for l in by_number] == [1, 0]  # 10 nach 9, nicht alphabetisch

    mixed = [{"source_filename": "Einführung.mp4", "created_at": "2026-10-20"},
             {"source_filename": "VL02.mp4", "created_at": "2026-10-01"}]
    assert ordering.annotate(mixed) == "added"
    assert [l["sort_key"] for l in mixed] == [1, 0]


def test_render_groups_citations_and_headings():
    from app.render import render_notes, strip_title, with_toc

    html = render_notes("Satz [00:00:05] [S S. 1] [00:00:09]. Und [S S. 2] weiter [00:01:00]")
    assert html.count('<span class="src">') == 3
    assert '<span class="src"><span class="ts" data-t="5"' in html and 'data-t="9"' in html
    md = strip_title("# VL 01 Titel\n\nEinleitung\n\n## Erstes $x$\n### Unter & mehr\n## Zweites")
    assert md.startswith("\nEinleitung") or md.startswith("Einleitung")
    assert strip_title("Kein Titel\n# Später") == "Kein Titel\n# Später"
    html, toc = with_toc(render_notes(md))
    assert [(t["level"], t["text"]) for t in toc] == [(2, "Erstes x"), (3, "Unter & mehr"), (2, "Zweites")]
    assert '<h2 id="abschnitt-1">Erstes' in html and '<h3 id="abschnitt-2">' in html
