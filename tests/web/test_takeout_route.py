"""#61 Takeout import route: happy path report, idempotent re-post, HTML-export hint."""
import json

import pytest
from fastapi import FastAPI
from tests.template_support import web_templates
from starlette.testclient import TestClient

from yt_playlist.web.routes.setup import build as build_setup_route

_TEMPLATES_DIR = "src/yt_playlist/web/templates"


class _FakeRecWorker:
    def __init__(self):
        self.calls = 0

    def trigger(self):
        self.calls += 1


def _entry(title, artist, vid, iso):
    return {"header": "YouTube Music", "title": f"Watched {title}",
            "titleUrl": f"https://music.youtube.com/watch?v={vid}" if vid else None,
            "subtitles": [{"name": f"{artist} - Topic"}], "time": iso}


@pytest.fixture
def takeout_app(store):
    store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("vidA", "Suave", "Danny Wabbit", "", 200)
    rec_worker = _FakeRecWorker()
    templates = web_templates(directory=_TEMPLATES_DIR)
    ctx = type("C", (), {
        "store": store, "templates": templates, "setup": None,
        "auth_expired": {}, "clear_auth_expired": staticmethod(lambda account_id: None),
        "rec_worker": rec_worker, "now_fn": staticmethod(lambda: 1_700_000_000.0),
    })()
    app = FastAPI()
    app.include_router(build_setup_route(ctx))
    with TestClient(app) as client:
        yield client, store, rec_worker


def test_import_reports_and_leaves_recommendations_to_scheduled_worker(takeout_app):
    client, store, rec_worker = takeout_app
    entries = [_entry("Suave", "Danny Wabbit", "vidA", "2024-01-01T10:00:00Z"),
               _entry("Ghost Song", "Nobody", "NOVID9", "2024-01-02T10:00:00Z")]
    payload = json.dumps(entries).encode()

    # No seed_discovery field at all: a real browser omits unchecked checkboxes entirely, so this
    # is the true checkbox-off shape (an empty-string value would read as checked).
    resp = client.post("/import/takeout",
                       files={"file": ("watch-history.json", payload, "application/json")})

    assert resp.status_code == 200
    body = resp.text
    assert "Import complete" in body
    assert "plays matched your library" in body           # labeled stat, not a run-on sentence
    assert "not in your library" in body                  # unmatched gets a plain-language label
    # Success replaces the whole import block (form included), not just the note under the button.
    assert resp.headers.get("HX-Retarget") == "#takeout-import-block"
    assert rec_worker.calls == 0
    assert store.settings.get_setting("takeout_imported_at") is not None

    # Re-posting the same file is idempotent and never starts recommendation work.
    resp2 = client.post("/import/takeout",
                        files={"file": ("watch-history.json", payload, "application/json")})
    assert resp2.status_code == 200
    assert rec_worker.calls == 0


def test_genuinely_unreadable_takeout_gets_json_hint(takeout_app):
    # Neither JSON nor HTML (doesn't start with "<" and isn't valid JSON): the dispatcher can't
    # place it at all, so this is the one case that still raises TakeoutFormatError.
    client, store, rec_worker = takeout_app
    resp = client.post("/import/takeout",
                       files={"file": ("watch-history.txt", b"not json and not html",
                                       "text/plain")})
    assert resp.status_code == 200
    assert "JSON" in resp.text
    # Errors must NOT retarget: the note lands under the form, which survives for a retry.
    assert "HX-Retarget" not in resp.headers
    assert rec_worker.calls == 0
    assert store.settings.get_setting("takeout_imported_at") is None


def _html_row(title, video_id, artist, iso_date_text):
    return (
        '<div class="outer-cell mdl-cell mdl-cell--12-col mdl-shadow--2dp"><div class="mdl-grid">'
        '<div class="header-cell mdl-cell mdl-cell--12-col">'
        '<p class="mdl-typography--title">YouTube Music<br></p></div>'
        '<div class="content-cell mdl-cell mdl-cell--6-col mdl-typography--body-1">'
        f'Watched\xa0<a href="https://music.youtube.com/watch?v={video_id}">{title}</a><br>'
        f'<a href="https://www.youtube.com/channel/UCxxx">{artist} - Topic</a><br>'
        f'{iso_date_text}<br></div></div></div>'
    )


def test_html_export_now_parses_and_reports_unreadable_dates(takeout_app):
    # Owner decision (#61 option B): the default HTML export is parsed too, honestly reporting
    # any entries whose date text didn't parse rather than silently dropping them.
    client, store, rec_worker = takeout_app
    doc = ('<html><body><div class="mdl-grid">' +
           _html_row("Suave", "vidA", "Danny Wabbit", "Jan 1, 2024, 10:00:00 AM UTC") +
           _html_row("Ghost Song", "NOVID9", "Nobody", "not a real date at all") +
           '</div></body></html>')
    resp = client.post("/import/takeout",
                       files={"file": ("watch-history.html", doc.encode(), "text/html")})
    assert resp.status_code == 200
    body = resp.text
    assert "Import complete" in body       # matched == 1 (Suave, in the library)
    assert "Skipped 1 entry with an unreadable date" in body
    assert rec_worker.calls == 0
    assert store.settings.get_setting("takeout_imported_at") is not None


def _unmatched_payload():
    # Three unmatched plays of the same artist so seeding clears the default min_plays=3 bar.
    entries = [_entry("Ghost Song", "Nobody", f"NOVID{i}", f"2024-01-0{i}T10:00:00Z")
              for i in (1, 2, 3)]
    return json.dumps(entries).encode()


def test_seeding_is_automatic_above_threshold(takeout_app):
    # Owner decision (2026-07-03): no opt-in checkbox; unmatched artists clearing the min-plays
    # gate always seed discovery.
    client, store, rec_worker = takeout_app
    resp = client.post("/import/takeout",
                       files={"file": ("watch-history.json", _unmatched_payload(), "application/json")})
    assert resp.status_code == 200
    assert "to Discovery, so TuneConsole can recommend their music." in resp.text
    pool = store.discovery.get_discovered_artists()
    assert len(pool) == 1
    assert pool[0]["artist"] == "Nobody"
    assert store.history.takeout_history_stats()['artists'] == 1
    origin = store.conn.execute(
        'SELECT o.takeout_import_id,t.account_id FROM discovery_origins o '
        'JOIN takeout_imports t ON t.id=o.takeout_import_id '
        "WHERE o.kind='takeout_export'").fetchone()
    assert origin['takeout_import_id'] is not None and origin['account_id'] == 1
    assert client.post('/import/takeout', files={
        'file': ('watch-history.json', _unmatched_payload(), 'application/json')}).status_code == 200
    assert store.history.takeout_history_stats()['artists'] == 1


def test_below_threshold_does_not_seed(takeout_app):
    client, store, rec_worker = takeout_app
    entries = [_entry("Ghost Song", "Nobody", f"NOVID{i}", f"2024-01-0{i}T10:00:00Z")
               for i in (1, 2)]                          # only 2 plays: under min_plays=3
    resp = client.post("/import/takeout",
                       files={"file": ("watch-history.json", json.dumps(entries).encode(),
                                       "application/json")})
    assert resp.status_code == 200
    assert "to Discovery, so TuneConsole can recommend their music." not in resp.text
    assert store.discovery.get_discovered_artists() == []
    assert store.history.takeout_history_stats()['artists'] == 0


def test_zero_match_import_snoozes_the_nag(takeout_app):
    # A zero-match import (typically pre-sync) must not re-nag on the next Home render: the route
    # stamps the 90-day snooze instead of the terminal takeout_imported_at.
    client, store, rec_worker = takeout_app
    entries = [_entry("Ghost Song", "Nobody", "NOVID1", "2024-01-01T10:00:00Z")]
    resp = client.post("/import/takeout",
                       files={"file": ("watch-history.json", json.dumps(entries).encode(),
                                       "application/json")})
    assert resp.status_code == 200
    assert store.settings.get_setting("takeout_imported_at") is None
    assert store.settings.get_setting("takeout_nag_dismissed_at") == "1700000000.0"


def test_import_does_not_purge_uncorroborated_history_between_events(takeout_app):
    client, store, _ = takeout_app
    store.history.record_history_plays(1, 1704672000.0, [('phone-play', 'Today')], source_timezone='UTC')
    entries = [_entry('Suave', 'Danny Wabbit', 'vidA', '2024-01-01T10:00:00Z'),
               _entry('Suave', 'Danny Wabbit', 'vidA', '2024-01-20T10:00:00Z')]
    response = client.post('/import/takeout', files={
        'file': ('watch-history.json', json.dumps(entries).encode(), 'application/json')})
    assert response.status_code == 200
    store.init_schema()  # Startup must not reinterpret the additive import as deletion authority.
    assert store.history.listening_day_counts(1)['phone-play'] == 1
