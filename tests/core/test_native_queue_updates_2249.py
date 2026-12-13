"""Native revisions restart bounded work without changing its queue position."""
from yt_playlist.providers.base import MetadataObservation
from yt_playlist.repos import musical_source_queue


def test_source_revision_restarts_pending_cursor_and_exact_replay_is_quiet(store):
    entry = store.tracks.upsert_track('native-restart', 'Native restart', 'Native artist')
    def deliver(tag, run, at):
        store.enrichment_state.record_metadata_observations(entry, 'restart-provider', [MetadataObservation(
            'tags', [{'name': tag}], 'artist', 'artist-id', 'reported')], run_id=run, now=at)
    deliver('Ambient', 'first', 10.)
    source = store.conn.execute('SELECT id,pending_position,revision FROM rec_musical_sources '
                                "WHERE provider='restart-provider'").fetchone()
    source_id, position, revision = tuple(source)
    with store.conn.atomic():
        store.conn.execute('UPDATE rec_musical_sources SET pending_cursor=42 WHERE id=?', (source_id,))
    deliver('Jazz', 'second', 11.)
    assert tuple(store.conn.execute('SELECT pending_position,pending_cursor,revision FROM rec_musical_sources '
                                    'WHERE id=?', (source_id,)).fetchone()) == (position, 0, revision+1)
    with store.conn.atomic():
        store.conn.execute('UPDATE rec_musical_sources SET pending_cursor=7 WHERE id=?', (source_id,))
    deliver('Jazz', 'second', 11.)
    assert store.conn.execute('SELECT pending_cursor FROM rec_musical_sources WHERE id=?', (source_id,)).fetchone()[0] == 7
    with store.conn.atomic():
        musical_source_queue.enqueue(store.conn, source_id)
    assert store.conn.execute('SELECT pending_cursor FROM rec_musical_sources WHERE id=?', (source_id,)).fetchone()[0] == 7


def test_identifier_batch_queues_once_and_replay_is_quiet(store):
    entry = store.tracks.upsert_track('native-identifiers', 'Identifiers', 'Native artist')
    rid = store.tracks.recording_for_source('native-identifiers')
    def revision():
        return store.conn.execute('SELECT q.revision FROM content_refreshes q '
                                  'JOIN recordings r USING(identity_key) WHERE r.id=?', (rid,)).fetchone()[0]
    before = revision()
    inputs = dict(entry_id=entry, recording_id=rid, video_id='native-identifiers')
    identifiers = ['df8a8389-e774-43b7-abd5-0fb61cc62a20', 'a88ccaa9-72ae-4cc7-9d9d-5cb5917718f6']
    for i in range(2):
        store.enrichment_state.repository.store_enrichment_log(inputs, 'identifiers', 'musicbrainz', 'id', '', 10.,
            scope='recording', scheme='musicbrainz', identifiers=identifiers)
        assert revision() == before+1
