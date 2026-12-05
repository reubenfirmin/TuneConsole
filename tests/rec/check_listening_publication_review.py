"""Independent review of the reported card across background input updates."""
from datetime import datetime, timezone
import json

import pytest

from tests.conftest import seed_catalog_track
from tests.rec.test_listening_editions import NOW
from yt_playlist.library import ratings
from yt_playlist.rec import listening_analytics, listening_editions


@pytest.mark.parametrize('update', ['none', 'recording', 'play'])
def test_completed_slow_heart_correction_survives_updates_for_the_next_pass(
        store, monkeypatch, update):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    account = store.accounts.upsert_account('Main', None, True)
    store.settings.set_setting('listening_timezone', 'UTC')
    source_id = seed_catalog_track(
        store, 'slow-heart', 'Flott Flyt', 'Diskjokke', video_id='slowheartvid')
    days = ('2024-04-28', '2024-04-30', '2025-03-27')
    for day in days:
        at = datetime.fromisoformat(day).replace(hour=12, tzinfo=timezone.utc).timestamp()
        store.history.record_play_event(account, 'slow-heart', 'slowheartvid', at)
    ratings.record_confirmed(store, account, 'slowheartvid', 'LIKE', NOW)
    assert listening_analytics.build(store, NOW) is not None
    analytics = store.listening_analytics
    old_edition = analytics.prepared('listening_edition')
    story = next(item for item in old_edition['stories'] if item['family'] == 'slow_heart')
    old_edition['version'] = listening_editions.VERSION - 1
    story['title'] = 'Flott Flyt. A slow-earned heart.'
    story['since'] = '2026-10-11'
    story['timeline'][0]['counts'] = {}
    analytics.publish(json.dumps(old_edition), NOW, surface='listening_edition')
    prepare = analytics.prepare_generation
    completed = []

    def prepare_then_receive_new_evidence(*args, **kwargs):
        generation = prepare(*args, **kwargs)
        completed.append(json.loads(args[2]))
        if update == 'recording':
            store.tracks.set_track_genre(source_id, 'House')
        elif update == 'play':
            store.history.record_play_event(account, 'slow-heart', 'slowheartvid', NOW + 1)
        return generation

    monkeypatch.setattr(analytics, 'prepare_generation', prepare_then_receive_new_evidence)
    result = listening_analytics.build(store, NOW)
    assert len(completed) == 1
    prepared_story = next(item for item in completed[0]['stories'] if item['family'] == 'slow_heart')
    assert completed[0]['version'] == listening_editions.VERSION
    assert prepared_story['title'] == 'Flott Flyt. A slowly earned heart.'
    assert prepared_story['timeline'][0]['counts'] == dict.fromkeys(days, 1)
    served = analytics.prepared('listening_edition')
    assert result is not None, {
        'update': update, 'completed_version': completed[0]['version'],
        'served_version': served['version'], 'served_stories': served['stories'],
    }
    served_story = next(item for item in served['stories'] if item['family'] == 'slow_heart')
    assert served['version'] == listening_editions.VERSION
    assert served_story['title'] == prepared_story['title']
    assert served_story['timeline'][0]['counts'] == dict.fromkeys(days, 1)
