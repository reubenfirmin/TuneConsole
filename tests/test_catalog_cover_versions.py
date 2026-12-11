"""Songwriter attribution links covers without identifying their recordings as equal."""
import json
from types import SimpleNamespace

import pytest

from tests.store_fixture_support import file_consumer_store as store  # noqa: F401
from tests.test_catalog_song_versions import grouped, sweep
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.repos import catalog_grooming, recording_relationships, worker_settings


def covers(store, monkeypatch, *, homonym=False, deferred=False):
    sources = []
    credits = {}
    for video, artist, identity, duration in (
            ('original', 'The Writer', 'writer', 300),
            ('cover', 'The Writer' if homonym else 'A Different Band', 'band', 210)):
        entry = store.tracks.upsert_track(video, 'A Song', artist, video, duration, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id=identity, album_browse_id='release-' + video,
            credits=[{'name': artist, 'id': identity}], library=True)
        sources.append(store.tracks.catalog_subject(entry))
        credits[video] = {'performed_by': {'data': [artist]}, 'written_by': {'data': ['The Writer']}}

    def unavailable(*_, **__):
        raise IntegrationUnavailable('musicbrainz', 'MusicBrainz HTTP 503', 100, outage=True, deferred=deferred)

    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', unavailable)
    facts = {row['video_id']: {'videoDetails': dict(videoId=row['video_id'], title='A Song',
        lengthSeconds=str(row['duration_s']), channelId='writer' if row['video_id'] == 'original' else 'band',
        musicVideoType='MUSIC_VIDEO_TYPE_ATV')} for row in sources}
    youtube = SimpleNamespace(get_song=lambda video: facts[video],
        get_song_credits=lambda browse: credits[browse.removeprefix('MPTC')],
        get_watch_playlist=lambda *_, **__: {'tracks': []},
        get_album=lambda *_: {'tracks': []},
        get_artist=lambda *_: {})
    return sources, credits, lambda: {1: youtube}


@pytest.mark.parametrize('deferred', [False, True])
def test_writer_attributed_original_and_cover_link_without_musicbrainz(store, monkeypatch, deferred):
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    (first, second), _, clients = covers(store, monkeypatch, deferred=deferred)
    monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *_: False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_: False)
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM track_sources ORDER BY id')]
    assert catalog_work_grooming.run_one(store, 30, clients=clients)
    sweep(store, 32)
    assert grouped(store, first, second)
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE scheme='musicbrainz'").fetchone()
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM track_sources ORDER BY id')] == before
    # Host-wide MusicBrainz outages pause the work cursor in place without bloating retries.
    work_state = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE, '{}'))
    assert 'retries' not in work_state


@pytest.mark.parametrize('case', ['different-writer', 'unattributed-writer', 'homonym'])
def test_equal_titles_do_not_establish_a_cover(store, monkeypatch, case):
    (first, second), credits, clients = covers(store, monkeypatch, homonym=case == 'homonym')
    if case == 'different-writer':
        credits['cover']['written_by']['data'] = ['Other Writer']
    elif case == 'unattributed-writer':
        credits['original']['written_by']['data'] = ['Unidentified Composer']
        credits['cover']['written_by']['data'] = ['Unidentified Composer']
    assert catalog_work_grooming.run_one(store, 30, clients=clients)
    sweep(store, 32)
    assert not grouped(store, first, second)


@pytest.mark.parametrize('case', ['conflicting-work', 'component', 'manual-split'])
def test_cover_attribution_preserves_contrary_relationship_decisions(store, monkeypatch, case):
    (first, second), _, clients = covers(store, monkeypatch)
    if case != 'manual-split':
        with store.conn.atomic():
            for row in (first, second):
                work = store.conn.execute('INSERT INTO musical_works(title) VALUES (?)', (row['video_id'],)).lastrowid
                recording_relationships._add(store.conn, row['recording_id'],
                    'component_of' if case == 'component' and row == second else 'performance_of',
                    'work_id', work, 'accepted', {}, row['video_id'], 20)
    catalog_work_grooming.run_one(store, 30, clients=clients)
    sweep(store, 32)
    if case == 'manual-split':
        assert grouped(store, first, second)
        relationship = next(row['id'] for row in store.tracks.recording_relationships('original')['relationships']
                            if row['status'] == 'accepted' and row['kind'] == 'version_group')
        store.tracks.edit_recording_relationships('original', 'split', relationship=relationship, now=40)
        sweep(store, 32 + catalog_grooming.REVISIT_SECONDS)
    assert not grouped(store, first, second)
