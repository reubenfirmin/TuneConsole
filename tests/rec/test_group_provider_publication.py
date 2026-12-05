"""Provider scheduling changes must not discard a completed musical calculation."""
from contextlib import closing

import pytest

from tests.enrichment_support import complete_entries
from tests.store_fixture_support import file_consumer_store
from tests.test_music_api import song
from yt_playlist.core.store import Store
from yt_playlist.rec import group_graph, group_similarity, live_group_worker
from yt_playlist.repos import group_neighbor_inputs


@pytest.mark.parametrize('change', ('cooldown', 'clear_cooldown', 'availability'))
@pytest.mark.parametrize('phase', ('after_calculation', 'after_guard'))
def test_provider_bookkeeping_publishes_and_next_pass_reads_current_priority(
        file_consumer_store, monkeypatch, change, phase):
    store = file_consumer_store
    songs = [song(store, f'provider-publication-{number}') for number in range(3)]
    complete_entries(store, [source for _recording, source in songs], now=1.)
    selected = songs[0][0]
    with store.conn.atomic():
        store.conn.execute('UPDATE recordings SET content_pending_position=NULL')
        store.conn.execute("INSERT INTO enrichment_provider_config(provider,fingerprint,status) "
                           "VALUES ('musicbrainz','configured','available') "
                           "ON CONFLICT(provider) DO UPDATE SET status='available'")
        store.conn.execute('''
            INSERT INTO enrichment_provider_state(
                recording_id,provider,cycle,at,status,failures,retry_at,error,queued)
            VALUES (?,'musicbrainz',-1,0,'queued',0,0,'',1)
            ON CONFLICT(recording_id,provider) DO UPDATE SET queued=1
        ''', (selected,))
    repository = store.enrichment_state.repository
    cooldown = {'provider': 'musicbrainz', 'failures': 1, 'retry_at': 900., 'error': 'HTTP 503'}
    if change == 'clear_cooldown':
        repository.store_integration_cooldown(cooldown)
    before = group_neighbor_inputs.pending_grooming_evidence(store.conn)
    assert selected in before
    queued = []
    fingerprints = []
    changed = False

    def evidence(reader):
        library = group_neighbor_inputs.library_identity_artists(reader.conn)
        dimensions = len(group_similarity.DIMENSIONS)
        # Real Library identities and publication/scoring, with controlled audio.
        rows = [group_similarity.likeness_recording(
            group_similarity.Recording(key, 'house', 'electronic', None,
                (.5,) + (0,) * (dimensions - 1), (1,) + (0,) * (dimensions - 1), 'test'),
            artist=recording) for key, (recording, _artist) in library.items()]
        fingerprints.append(group_graph._fingerprints(rows))
        return rows, library

    def edit():
        nonlocal changed
        if changed:
            return
        changed = True
        if change == 'cooldown':
            repository.store_integration_cooldown(cooldown)
        elif change == 'clear_cooldown':
            repository.clear_integration_cooldown('musicbrainz', 900.)
        else:
            with store.conn.atomic():
                store.conn.execute("UPDATE enrichment_provider_config SET status='disabled' "
                                   "WHERE provider='musicbrainz'")

    original_revisions = live_group_worker._revisions

    def revisions(*args, **kwargs):
        queued.append(set(kwargs['queued']))
        result = original_revisions(*args, **kwargs)
        if phase == 'after_calculation':
            edit()
        return result

    original_descriptions = live_group_worker.group_names.refreshed_live

    def descriptions(*args, **kwargs):
        if phase == 'after_guard':
            edit()
        return original_descriptions(*args, **kwargs)

    monkeypatch.setattr(group_graph, '_evidence', evidence)
    monkeypatch.setattr(live_group_worker, '_revisions', revisions)
    monkeypatch.setattr(live_group_worker.group_names, 'refreshed_live', descriptions)
    assert live_group_worker._groom_batch(store, 700.)
    assert changed
    assert group_graph._cursor(store)['at'] == 700.
    saved_fingerprints = dict(store.conn.execute('''
        SELECT r.identity_key,m.groomed_input_digest FROM group_members m
        JOIN recordings r ON r.id=m.recording_id
    '''))
    assert saved_fingerprints == fingerprints[0]

    after = group_neighbor_inputs.pending_grooming_evidence(store.conn)
    assert after == (before - {selected} if change == 'availability' else before)
    assert live_group_worker._groom_batch(store, 701.)
    assert queued == [before, after]
    assert fingerprints[0] == fingerprints[1]
    saved = group_graph._cursor(store)
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert group_graph._cursor(reopened) == saved
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
