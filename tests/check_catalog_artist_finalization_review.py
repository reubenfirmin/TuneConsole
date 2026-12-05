"""Artist reconciliation and its served Versions outcome through recurring turns."""
import json
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers import artist_identity
from yt_playlist.rec import catalog_source_grooming, catalog_work_grooming
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.repos import worker_settings


@pytest.mark.parametrize('initial_connection', ['disconnected', 'temporary-failure'])
def test_recurring_artist_repair_serves_independent_versions_and_recovers_after_restart(
        file_backed_store, monkeypatch, record_property, initial_connection):
    store = file_backed_store
    ids = {letter: 'UC' + letter * 22 for letter in 'ABCDEFG'}
    rows = []
    for name, channels in [('Alpha', 'AB'), ('Beta', 'DE'), ('Gamma', 'FG')]:
        for index, letter in enumerate(channels):
            video = name.lower() + str(index)
            entry = store.tracks.upsert_track(video, name + ' song' + (' (Mixed)' if index else ''),
                name, video, 200, True, video_type='MUSIC_VIDEO_TYPE_ATV',
                artist_browse_id=ids[letter], album_browse_id='release-' + video, library=True)
            rows.append(store.tracks.catalog_subject(entry))
    beta = store.artists.repository.provider_id('youtube', ids['D'])
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(beta, 'discogs', '123')
    original_sources = [tuple(row) for row in store.conn.execute(
        'SELECT id,recording_id,video_id,artist_browse_id FROM track_sources ORDER BY id')]
    stage, current = ['partial'], [None]
    acquisitions, publications, recurring = [], [], []
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *_args, **_kwargs: False)

    def phase(operation):
        return (stage[0], operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    def artist(identity):
        acquisitions.append(phase('youtube:' + identity))
        if stage[0] == 'partial':
            raise IntegrationUnavailable('youtube_music', 'controlled artist outage', 1000)
        return {'name': 'Alpha' if identity in (ids['A'], ids['B']) else 'Gamma',
                'channelId': ids['C'] if identity in (ids['A'], ids['B']) else identity}

    def discogs(identity, **_kwargs):
        acquisitions.append(phase('discogs:' + identity))
        return {'id': 123, 'name': 'Beta', 'urls': ['https://youtube.com/channel/' + ids['E']]}

    monkeypatch.setattr(artist_identity.discogs, 'artist_details', discogs)
    provider = SimpleNamespace(get_artist=artist)

    def clients():
        return {} if stage[0] == 'partial' and initial_connection == 'disconnected' else {1: provider}

    def together(index):
        members = store.tracks.version_policy()['confirmed_memberships']
        return bool(set(members.get(rows[index]['identity_key'], ())) &
                    set(members.get(rows[index + 1]['identity_key'], ())))

    def run_stage(done):
        worker = RecWorker(SimpleNamespace(store=store, client_provider=clients,
                           now_fn=lambda: 100. if stage[0] == 'partial' else 101.,
                           logger=logging.getLogger(__name__)))
        work = current[0] = worker.work
        finalize = work.coordinator.finalize
        completed = Event()

        def observed_finalize(target, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
                return target(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
        actual_work, actual_groom = worker._catalog_work_turn, worker._poll_catalog_groom

        def work_turn():
            recurring.append(phase('catalog-work'))
            return actual_work()

        def grooming():
            recurring.append(phase('relationship-grooming'))
            result = actual_groom()
            if done():
                completed.set()
            return result

        worker._periodic('catalog work', work_turn, 60, 0)
        worker._periodic('catalog grooming', grooming, .5, .5)
        try:
            assert completed.wait(20), (stage[0], store.tracks.version_policy(), acquisitions)
            assert work.wait(5)
        finally:
            worker.shutdown()
            worker.join(5)
            work.close_admission()
            work.coordinator.shutdown()
            assert work.coordinator.join(5)

    run_stage(lambda: together(2))
    record_property('partial_memberships', store.tracks.version_policy()['confirmed_memberships'])
    record_property('partial_cursor', json.loads(worker_settings.read(
        store.conn, 'catalog_artist_identity_sweep', '{}')))
    assert together(2) and not together(0) and not together(4)
    assert store.artists.repository.provider_id('youtube', ids['A']) != \
        store.artists.repository.provider_id('youtube', ids['B'])
    assert store.artists.repository.provider_id('youtube', ids['D']) == \
        store.artists.repository.provider_id('youtube', ids['E'])
    stage[0] = 'recovered'
    run_stage(lambda: together(0) and all(any(row[0] == 'recovered' and row[1] == 'youtube:' + ids[k]
                                            for row in acquisitions) for k in ('F', 'G')))
    record_property('final_memberships', store.tracks.version_policy()['confirmed_memberships'])
    record_property('final_cursor', json.loads(worker_settings.read(
        store.conn, 'catalog_artist_identity_sweep', '{}')))
    redirects = [dict(row) for row in store.conn.execute('''
        SELECT id,redirect_artist_id,redirect_source FROM artists
        WHERE redirect_artist_id IS NOT NULL ORDER BY id
    ''')]
    record_property('saved_redirect_proofs', redirects)
    record_property('provider_phases', acquisitions)
    record_property('publication_phases', publications)
    record_property('recurring_turns', recurring)
    assert together(0) and together(2) and not together(4)
    assert store.artists.repository.provider_id('youtube', ids['A']) == \
        store.artists.repository.provider_id('youtube', ids['B'])
    assert store.artists.repository.provider_id('youtube', ids['F']) != \
        store.artists.repository.provider_id('youtube', ids['G'])
    assert [tuple(row) for row in store.conn.execute(
        'SELECT id,recording_id,video_id,artist_browse_id FROM track_sources ORDER BY id')] == original_sources
    identity_proofs = [json.loads(row['redirect_source']) for row in redirects
                       if row['redirect_source'].startswith('{')]
    assert any(proof['source'] == 'catalog_artist_identity' and
               ['youtube_channel', ids['C']] in proof['shared_references']
               for proof in identity_proofs)
    assert any(proof['source'] == 'catalog_artist_identity' and
               ['youtube', ids['E']] in proof['shared_references']
               for proof in identity_proofs)
    assert acquisitions and all(row[2:4] == (1, True) for row in acquisitions + recurring)
    assert publications and all(row[2:4] == (0, True) for row in publications)
    record_property('entry_point', 'RecWorker._periodic -> catalog-work and catalog-grooming turns')
