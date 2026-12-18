"""Check isolation of provider outcomes."""
from yt_playlist.repos.metadata_observations import MetadataObservation


def test_post_cutover_provider_success_miss_and_temporary_failure_isolation(file_backed_store):
    store = file_backed_store
    entry = store.tracks.upsert_track('vid-iso', 'Isolation Song', 'Isolation Artist', '', 210)
    rec_id = store.tracks.catalog_subject(entry)['recording_id']

    # 1. Provider success with genre
    store.enrichment_state.record_enrichment_attempt(
        'isolation song|isolation artist', 'deezer', {'genre': 'Jazz'}, now=100.0, video_id='vid-iso', run_id='r1'
    )
    # 2. Provider confirmed miss (no_match)
    store.enrichment_state.record_enrichment_attempt(
        'isolation song|isolation artist', 'itunes', {}, now=105.0, video_id='vid-iso', run_id='r1'
    )
    # 3. Temporary failure on a new provider (creates retry state with 0 completed outcomes)
    store.enrichment_state.record_enrichment_attempt(
        'isolation song|isolation artist', 'lastfm', {}, retry=True, error='rate limited',
        retry_after=160.0, now=110.0, video_id='vid-iso', run_id='r1'
    )
    # 4. Temporary failure after an earlier completed success preserves completed outcome history
    store.enrichment_state.record_enrichment_attempt(
        'isolation song|isolation artist', 'deezer', {}, retry=True, error='upstream 503',
        retry_after=180.0, now=115.0, video_id='vid-iso', run_id='r2'
    )

    states = {
        row['provider']: dict(row)
        for row in store.conn.execute(
            'SELECT provider,status,failures,retry_at,error FROM enrichment_provider_state WHERE recording_id=?',
            (rec_id,),
        )
    }
    assert states['deezer']['status'] == 'retry' and states['deezer']['failures'] == 1
    assert states['itunes']['status'] == 'no_match' and states['itunes']['failures'] == 0
    assert states['lastfm']['status'] == 'retry' and states['lastfm']['failures'] == 1

    outcomes = list(map(tuple, store.conn.execute(
        'SELECT provider,position,completed_at,found,offered_genre '
        'FROM enrichment_provider_outcomes WHERE recording_id=? ORDER BY provider,position',
        (rec_id,),
    )))
    assert outcomes == [
        ('deezer', 0, 100.0, 1, 'Jazz'),
        ('itunes', 0, 105.0, 0, None),
    ]

    # Queued job finish restores last completed outcome for deezer and drops uncompleted queued-only state
    store.enrichment_state.queue_provider_jobs(entry, rec_id, ['deezer', 'discogs'])
    with store.conn.atomic():
        store.conn.execute(
            "UPDATE enrichment_provider_state SET status='queued' WHERE recording_id=? AND provider IN ('deezer','discogs')",
            (rec_id,),
        )
    store.enrichment_state.finish_provider_job(entry, rec_id, 'deezer')
    store.enrichment_state.finish_provider_job(entry, rec_id, 'discogs')

    after_finish = {
        row['provider']: dict(row)
        for row in store.conn.execute(
            'SELECT provider,status,at,queued FROM enrichment_provider_state WHERE recording_id=?',
            (rec_id,),
        )
    }
    assert 'discogs' not in after_finish
    assert after_finish['deezer'] == {'provider': 'deezer', 'status': 'found', 'at': 100.0, 'queued': 0}

    # Native musical source observation & CASCADE cleanup verification
    store.enrichment_state.record_metadata_observations(
        entry,
        'musicbrainz',
        [MetadataObservation('tags', [{'name': 'Jazz', 'count': 5}], 'recording', 'mb-rec-iso', 'reported')],
        run_id='r1',
        now=120.0,
    )
    obs = store.enrichment_state.metadata_observations('isolation song|isolation artist')
    assert len(obs) == 1 and obs[0]['provider'] == 'musicbrainz'
