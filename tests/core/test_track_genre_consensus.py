"""Upgrade queues track lookups without blanking any recording genre."""
from types import SimpleNamespace

from yt_playlist.core.migrations import track_genre_consensus
from yt_playlist.repos import metadata_writes


def test_upgrade_preserves_current_genres_until_replacement_and_queues_providers(store):
    inherited = store.tracks.upsert_track('inherited', 'Insomnia (Moody Mix)', 'Faithless', None, 200)
    corrected = store.tracks.upsert_track('corrected', 'Other Mix', 'Faithless', None, 200)
    provider = store.tracks.upsert_track('provider', 'A New Way to Say Hooray', 'Shpongle', None, 200)
    store.discovery.upsert_discovered_album('release', 'Faithless', 'Insomnia', '1995', None, 1,
                                            genre='Trip Hop')
    with store.conn:
        metadata_writes.select(store.conn, inherited, 'genre', 'Trip Hop', 'discovery_import')
        metadata_writes.select(store.conn, corrected, 'genre', 'Trip Hop', 'discovery_import')
        metadata_writes.select(store.conn, provider, 'genre', 'Psybient', 'musicbrainz')
        recording = store.tracks.catalog_subject(provider)['recording_id']
        store.conn.execute('INSERT INTO enrichment_provider_state '
                           '(recording_id,provider,cycle,at,status,failures,retry_at,error,queued) '
                           "VALUES (?,'musicbrainz',-1,5,'found',0,0,'',0)", (recording,))
    store.tracks.set_track_genre(corrected, 'House')
    assert store.tracks.get_track_enrichment(inherited)[0] == 'Trip Hop'
    assert store.tracks.get_track_enrichment(corrected)[0] == 'House'
    assert store.tracks.get_track_enrichment(provider)[0] == 'Psybient'

    with store.conn:
        track_genre_consensus.install(store.conn, SimpleNamespace(now=10))
        track_genre_consensus.validate(store.conn)

    assert store.tracks.get_track_enrichment(inherited)[0] == 'Trip Hop'
    assert store.tracks.get_track_enrichment(corrected)[0] == 'House'
    assert store.tracks.get_track_enrichment(provider)[0] == 'Psybient'
    state = store.conn.execute('SELECT status,at,queued FROM enrichment_provider_state '
                               "WHERE recording_id=? AND provider='musicbrainz'", (recording,)).fetchone()
    assert tuple(state) == ('found', 5, 1)
    assert store.discovery.get_discovered_albums()[0]['genre'] is None
    assert store.conn.execute("SELECT 1 FROM recording_field_sources WHERE field='genre' "
                              "AND source='discovery_import'").fetchone()
    # Provider completion consumes the queue flag; the migration remains valid
    # when the application checks applied changes at its next launch.
    with store.conn:
        store.conn.execute("UPDATE enrichment_provider_state SET queued=0 WHERE recording_id=? "
                           "AND provider='musicbrainz'", (recording,))
        track_genre_consensus.validate(store.conn)
