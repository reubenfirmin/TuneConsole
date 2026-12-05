"""Independent review of the served reading across listening-evidence boundaries."""
from datetime import UTC, datetime
import json
import re

import pytest

from tests.conftest import seed_catalog_track
from tests.taste_support import _client
from tests.test_eclecticism import publish_profiles


@pytest.mark.parametrize('seconds_before_midnight', [120, 20], ids=['same-day', 'cross-midnight'])
def test_same_listening_keeps_served_score_when_audible_counter_arrives(
        file_backed_store, seconds_before_midnight):
    store = file_backed_store
    zone = 'America/Costa_Rica'
    boundary = datetime(2026, 12, 3, 6, tzinfo=UTC).timestamp()
    store.settings.set_setting('listening_timezone', zone)
    account = store.accounts.upsert_account('main', None, True)
    for title in ('soft', 'forceful'):
        seed_catalog_track(store, f'{title}|artist', title, 'Artist',
                           video_id=title, genre='Techno', duration_s=40)
    publish_profiles(store, {'soft|artist': {'intensity': 0},
                             'forceful|artist': {'intensity': 1}})
    # Confirm identical listening with and without a midnight crossing. The
    # soft recording repeats the next day, alongside one contrasting recording.
    for title, start, listen_id in (
        ('soft', boundary - seconds_before_midnight, 'first'),
        ('soft', boundary + 60, 'repeat'),
        ('forceful', boundary + 200, 'contrast'),
    ):
        assert store.history.record_play_event(
            account, f'{title}|artist', title, start, playlist_ytm_id='queue',
            source_timezone=zone, browser_listen_id=listen_id)
        for offset in (0, 20, 40):
            store.player_events.record_player_event(
                account, 'tick', title, offset, 40, 'queue', '{}', start + offset)
        store.player_events.record_player_event(
            account, 'ended', title, 40, 40, 'queue', '{"outputEnded":true}', start + 40)

    client = _client(store, now=boundary + 300)

    def served():
        response = client.get('/taste/panels/profile')
        assert response.status_code == 200
        match = re.search(r'data-eclecticism>(.*?)</script>', response.text, re.S)
        assert match is not None
        return json.loads(match[1])

    before = served()
    assert before['listening']['qualified_plays'] == 3
    # Confirming the same 40 audible seconds adds no music or listening.
    assert store.history.record_browser_duration(
        account, 'soft', 'first', 40, audible=True)
    after = served()
    print(json.dumps({'entry': '/taste/panels/profile',
                      'seconds_before_midnight': seconds_before_midnight,
                      'before_score': before['score'], 'after_score': after['score'],
                      'before_listening': before['listening'],
                      'after_listening': after['listening']}))
    assert after['listening'] == before['listening']
    assert after['score'] == pytest.approx(before['score'])
