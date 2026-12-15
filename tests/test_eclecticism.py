"""The real Taste reading uses canonical, scoped, currently retained evidence."""
from datetime import UTC, datetime
import json
import re

import pytest

from tests.conftest import seed_catalog_track
from tests.derived_rating_support import seed_like
from tests.taste_support import _client
from yt_playlist.library import eclecticism
from yt_playlist.rec import musical_profiles
from yt_playlist.repos import track_sources
from yt_playlist.repos.recording_library import ENRICHMENT_SQL


def publish_profiles(store, definitions):
    rows = []
    for key, values in definitions.items():
        profile = musical_profiles.resolve([], overrides=values)
        rows.append((key, musical_profiles.canonical(profile), profile['version'], musical_profiles.digest(profile)))
    store.musical_profiles.publish_recordings(rows, 1)


def test_reading_keeps_unresolved_likes_and_restricts_feature_reads_to_shared_scope(file_backed_store):
    store = file_backed_store
    keys = ['soft|artist', 'hard|artist', 'outside|artist']
    for key in keys:
        seed_catalog_track(store, key, key.split('|')[0], 'Artist', video_id=key, genre='Techno')
    publish_profiles(store, {keys[0]: {'intensity': 0}, keys[1]: {'intensity': 1},
                             keys[2]: {'intensity': .9}})
    for key in keys[:2] + ['missing|artist']:
        seed_like(store, key, 1)
    with store.conn:
        track_sources.remove_from_library(store.conn, keys[2])
    scope = {row['identity_key'] for row in store.conn.execute(ENRICHMENT_SQL)}
    assert keys[2] not in scope
    assert set(store.listening_analytics.eclecticism_catalog()) == scope
    assert set(store.listening_analytics.eclecticism_catalog(keys)) == set(keys[:2])
    result = eclecticism.read(store, 1000)
    assert result['likes'] == result['recordings'] == 3
    assert result['sound_recordings'] == 2
    assert result['score'] is not None and result['estimated']
    assert result['listening']['recordings'] == 0
    # Removing an explicit like changes the next reading without a preparation
    # job, side table, data version, or modification of the published profiles.
    with store.conn:
        store.conn.execute("DELETE FROM rec_feedback WHERE item_key=? AND kind='like'", (keys[1],))
    assert eclecticism.read(store, 1000)['score'] is None


def test_served_taste_uses_the_catalog_reference_instead_of_its_own_endpoints(file_backed_store):
    store = file_backed_store
    profiles = {}
    for index in range(101):
        key = f'song-{index}|artist'
        seed_catalog_track(store, key, f'Song {index}', 'Artist', video_id=f'v{index}')
        profiles[key] = {'intensity': index/100}
    publish_profiles(store, profiles)
    for index in (49, 50, 51):
        seed_like(store, f'song-{index}|artist', 1)
    narrow = eclecticism.read(store, 1000)
    assert narrow['score'] < 2
    assert narrow['recordings'] == 3
    for index in (0, 100):
        seed_like(store, f'song-{index}|artist', 1)
    broad = eclecticism.read(store, 1000)
    assert broad['score'] > narrow['score'] + 50
    assert broad['recordings'] == 5


def test_generated_native_progress_enters_reading_without_like_or_completion(file_backed_store):
    store = file_backed_store
    key = 'new sound|artist'
    seed_catalog_track(store, key, 'New sound', 'Artist', video_id='generated', genre='Jazz', duration_s=120)
    publish_profiles(store, {key: {'intensity': .3}})
    account = store.accounts.upsert_account('main', None, True)
    store.history.record_play_event(account, key, 'generated', 1000, playlist_ytm_id='generated-queue',
                                    source_timezone='UTC')
    with store.conn:
        store.conn.execute("UPDATE play_events SET is_generated=1 WHERE video_id='generated'")
    for at, position in ((1000, 0), (1030, 30), (1060, 60)):
        store.player_events.record_player_event(account, 'tick', 'generated', position, 120,
                                                'generated-queue', '{}', at)
    result = eclecticism.read(store, 1100)
    assert result['likes'] == 0
    assert result['listening']['qualified_plays'] == result['listening']['recordings'] == 1
    assert result['layers']['listening']['recordings'] == 1
    assert result['score'] == 0


@pytest.mark.parametrize('before_midnight, expected_score', [(120, 400/9), (20, 48)])
def test_audible_confirmation_preserves_daily_listening_in_served_profile(
        file_backed_store, before_midnight, expected_score, record_property):
    store = file_backed_store
    zone = 'America/Costa_Rica'
    midnight = datetime(2026, 12, 3, 6, tzinfo=UTC).timestamp()
    store.settings.set_setting('listening_timezone', zone)
    account = store.accounts.upsert_account('main', None, True)
    for title in ('soft', 'forceful'):
        seed_catalog_track(store, f'{title}|artist', title, 'Artist', video_id=title,
                           genre='Techno', duration_s=40)
    publish_profiles(store, {'soft|artist': {'intensity': 0}, 'forceful|artist': {'intensity': 1}})
    for title, start, listen in (('soft', midnight-before_midnight, 'first'),
                                 ('soft', midnight+60, 'repeat'),
                                 ('forceful', midnight+200, 'contrast')):
        assert store.history.record_play_event(account, f'{title}|artist', title, start,
            playlist_ytm_id='queue', source_timezone=zone, browser_listen_id=listen)
        for offset in (0, 20, 40):
            store.player_events.record_player_event(account, 'tick', title, offset, 40,
                                                     'queue', '{}', start+offset)
        store.player_events.record_player_event(account, 'ended', title, 40, 40,
                                                'queue', '{"outputEnded":true}', start+40)
    client = _client(store, now=midnight+300)

    def reading():
        response = client.get('/taste/panels/profile')
        assert response.status_code == 200
        return json.loads(re.search(r'data-eclecticism>(.*?)</script>', response.text, re.S)[1])

    before = reading()
    assert before['score'] == pytest.approx(expected_score)
    assert before['listening']['qualified_plays'] == 3
    assert store.history.record_browser_duration(account, 'soft', 'first', 40, audible=True) is True
    assert reading() == before
    assert store.history.record_browser_duration(account, 'soft', 'first', 40, audible=True) is False
    assert reading() == before
    record_property('eclecticism_confirmation', json.dumps({
        'entry': '/taste/panels/profile', 'seconds_before_midnight': before_midnight,
        'score_before_and_after': before['score'], 'listening': before['listening']}))
