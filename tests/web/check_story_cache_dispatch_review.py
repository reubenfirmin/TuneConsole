"""Independent worker-path checks for partial story acquisition and recovery."""
import json

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import returning_listener
from yt_playlist.controllers.story_preparation import StoryPreparation
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND, require_compute_phase
from yt_playlist.providers.base import LookupUnavailable
from yt_playlist.rec import into_recently
from yt_playlist.web.app import create_app


NOW = 1_800_000_000.


@pytest.mark.parametrize('old_article', [False, True], ids=['cold-outage', 'stale-outage'])
def test_unavailable_first_story_preserves_later_hit_and_miss_across_restart(
        file_backed_store, monkeypatch, record_property, old_article):
    store = file_backed_store
    subjects = [{'kind': 'artist', 'display': name, 'subject': 'artist:' + name}
                for name in ('Unavailable', 'Absent', 'Ready', 'Also ready', 'Third ready')]
    keys = {}
    for index, subject in enumerate(subjects):
        video = f'review-story-{index}'
        store.tracks.upsert_track(video, subject['display'] + ' song', subject['display'],
                                  thumbnail='https://artwork.invalid/song.jpg')
        keys[subject['subject']] = store.tracks.identity_key_for_video(video)
    returning_listener(store, 'vibes', now=NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *_: subjects)

    def article(display, extract=None):
        return {'title': display, 'extract': extract or display + ' completed article.',
                'url': 'https://en.wikipedia.org/wiki/' + display.replace(' ', '_'),
                'thumbnail': 'https://artwork.invalid/' + display.replace(' ', '-') + '.jpg'}

    if old_article:
        store.wiki.put(subjects[0]['subject'], 'artist', 'Unavailable',
                       article('Unavailable', 'Retained old article.'), 0)
    # Supply two other usable cached articles so ordinary Home discovery is
    # available while the first three provider decisions remain independent.
    for subject in subjects[3:]:
        store.wiki.put(subject['subject'], 'artist', subject['display'],
                       article(subject['display']), NOW)
    calls = []

    def unavailable(kind, display):
        require_compute_phase()
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        calls.append(display)
        if display == 'Unavailable':
            raise LookupUnavailable('Controlled disconnected story provider')
        return None if display == 'Absent' else article(display)

    app = create_app(store, dict, now_fn=lambda: NOW, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        work = app.state.ctx.work
        assert not work.start_worker(lambda: into_recently.prepare(
            store, NOW, fetch_fn=unavailable)).result(10)
        work.coordinator.submit(lambda: None, priority=BACKGROUND).result(10)
        assert calls == ['Unavailable', 'Absent', 'Ready']
        saved = {s['subject']: store.wiki.get(s['subject']) for s in subjects}
        if old_article:
            assert saved[subjects[0]['subject']]['fetched_at'] == 0
        else:
            assert saved[subjects[0]['subject']] is None
        assert not saved[subjects[1]['subject']]['found']
        assert saved[subjects[2]['subject']]['found']
        cards, pending = into_recently.load(store, NOW)
        assert not pending
        expected = {'artist:Ready', 'artist:Also ready', 'artist:Third ready'}
        if old_article:
            expected.add('artist:Unavailable')
        assert {c['subject'] for c in cards} == expected
        assert all([song['key'] for song in c['songs']] == [keys[c['subject']]] for c in cards)
        response = client.get('/home/into-recently')
        assert response.status_code == 200
        assert 'Ready completed article.' in response.text and 'Ready song' in response.text
        assert 'Absent completed article.' not in response.text
        if old_article:
            assert 'Retained old article.' in response.text
        record_property('partial_cache', json.dumps(saved))
        record_property('partial_cards', json.dumps(cards))

    path = store._db_path
    store.conn.close()
    reopened = Store.open_current(path)
    try:
        assert {s['subject']: reopened.wiki.get(s['subject']) for s in subjects} == saved
        assert into_recently.load(reopened, NOW) == (cards, pending)
        recovered_calls = []

        def recovered(kind, display):
            require_compute_phase()
            recovered_calls.append(display)
            return article(display, 'Recovered after restarting.')

        later = NOW + 61
        second_app = create_app(reopened, dict, now_fn=lambda: later, background_work=False)
        with TestClient(second_app, base_url='http://localhost') as client:
            work = second_app.state.ctx.work
            assert not work.start_worker(lambda: into_recently.prepare(
                reopened, later, fetch_fn=recovered)).result(10)
            work.coordinator.submit(lambda: None, priority=BACKGROUND).result(10)
            assert recovered_calls == ['Unavailable']
            assert reopened.wiki.get('artist:Unavailable')['fetched_at'] == later
            assert reopened.wiki.get('artist:Absent') == saved['artist:Absent']
            response = client.get('/home/into-recently')
            assert response.status_code == 200
            assert 'Recovered after restarting.' in response.text
            assert 'Unavailable song' in response.text
            assert 'Ready completed article.' in response.text
            record_property('recovered_subjects', recovered_calls)
            record_property('recovered_cards', json.dumps(into_recently.load(reopened, later)[0]))
    finally:
        reopened.conn.close()
