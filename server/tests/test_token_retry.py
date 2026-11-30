"""Am Token-Deckel abgeschnittene Antworten werden automatisch mit doppeltem Deckel wiederholt."""

import json

from app import main, pricing

from .test_api import _post_lecture, client  # noqa: F401  (Fixture)


def _jobs(kind):
    with main.service.db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM jobs WHERE kind = ? ORDER BY id", (kind,))]


def _notes_done(client, fake_client):
    _post_lecture(client, "VL01.mp4")
    fake_client.finished = True
    main.service.poll_jobs()


def test_cards_retry_doubles_until_model_limit(client, fake_client):
    _notes_done(client, fake_client)
    old = main.settings.cards_max_tokens
    main.settings.cards_max_tokens = 32000
    try:
        fake_client.stop_reason = "max_tokens"
        main.service.ensure_card_jobs()
        for _ in range(5):
            main.service.poll_jobs()
        jobs = _jobs("cards")
        assert [json.loads(j["request_json"])["max_tokens"] for j in jobs] == [32000, 64000, pricing.MAX_OUTPUT_TOKENS]
        assert all(j["status"] == "failed" for j in jobs)
        assert "automatisch neu mit 64.000 Tokens" in jobs[0]["error"]
        assert "CARDS_MAX_TOKENS" in jobs[-1]["error"]  # an der Modellgrenze: kein weiterer Versuch
        # Die Notizen bekommen keinen zusätzlichen Karten-Auftrag, das Nachholen legt nichts mehr an
        main.service.ensure_card_jobs()
        main.service.retry_truncated_jobs()
        assert len(_jobs("cards")) == 3
        # Auf „Heute“ erscheint nur der letzte Versuch
        att = [j for j in main.service.jobs_needing_attention()["jobs"] if j["kind"] == "cards"]
        assert [j["id"] for j in att] == [jobs[-1]["id"]]
    finally:
        main.settings.cards_max_tokens = old
        fake_client.stop_reason = "end_turn"


def test_truncated_exam_stays_visible_until_retry_is_done(client, fake_client):
    _notes_done(client, fake_client)
    main.service.ensure_hint_jobs()
    main.service.poll_jobs()
    fake_client.stop_reason = "max_tokens"
    try:
        main.service.ensure_exam_jobs()
        main.service.poll_jobs()  # abgeschnitten → bleibt sichtbar, neuer Versuch läuft
        first, retry = _jobs("exam")
        assert first["status"] == "done" and "automatisch mit höherem Deckel" in json.loads(first["warnings_json"])[0]
        assert json.loads(retry["request_json"])["max_tokens"] == 2 * main.settings.exam_max_tokens
        assert "Klausurvorbereitung" in main.service.module_exam(1)["markdown"]
        main.service.ensure_exam_jobs()
        assert len(_jobs("exam")) == 2
        fake_client.stop_reason = "end_turn"
        main.service.poll_jobs()
        assert [j["status"] for j in _jobs("exam")] == ["done", "done"]
        main.service.retry_truncated_jobs()
        assert len(_jobs("exam")) == 2
    finally:
        fake_client.stop_reason = "end_turn"


def test_catch_up_retries_jobs_truncated_before_update(client, fake_client):
    _notes_done(client, fake_client)
    main.service.ensure_card_jobs()
    main.service.poll_jobs()
    [cards_job] = _jobs("cards")
    with main.service.db.connect() as conn:  # so sah ein abgeschnittener Auftrag vor dem Update aus
        conn.execute("UPDATE jobs SET status = 'failed', error = ? WHERE id = ?",
                     ("Karteikarten beim Token-Deckel abgeschnitten (CARDS_MAX_TOKENS erhöhen).", cards_job["id"]))
    main.service.retry_truncated_jobs()
    jobs = _jobs("cards")
    assert len(jobs) == 2 and jobs[1]["source_job_id"] == cards_job["source_job_id"]
    assert json.loads(jobs[1]["request_json"])["max_tokens"] == 2 * json.loads(cards_job["request_json"])["max_tokens"]
    main.service.retry_truncated_jobs()  # nur einmal
    assert len(_jobs("cards")) == 2
