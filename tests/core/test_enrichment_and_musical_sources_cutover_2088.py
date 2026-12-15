"""Verify #2088 cutover for provider outcomes, artwork releases, DeepSeek access, and musical source IDs."""
from contextlib import closing
import hashlib
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core import fao, file_paths, metadata_file_contract
from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
from yt_playlist.core.migrations import (
    MigrationError,
    enrichment_results_and_musical_sources_cutover as cutover,
    migrate,
    regular,
    schema_bootstrap,
)
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.repos import metadata_native, metadata_runtime_files, paid_description_access, profile_files
from yt_playlist.repos.managed_file_retention import ManagedFileRetentionRepo
from yt_playlist.repos.metadata_observations import MetadataObservation


@pytest.fixture(scope='module')
def pre_2088_template(tmp_path_factory):
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == cutover.NAME)
    path = tmp_path_factory.mktemp('pre-2088') / 'template.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.0)
        with pytest.MonkeyPatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, clock=lambda: 1.0)
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == boundary
    return path, boundary


def _pre_cutover_store(db_path, pre_2088_template):
    template_path, boundary = pre_2088_template
    shutil.copyfile(template_path, db_path)
    return Store(db_path), boundary


def test_populated_pre_cutover_upgrades_all_four_domains_and_preserves_detached_files(tmp_path, pre_2088_template):
    db_path = tmp_path / 'upgrade_2088.db'
    store, boundary = _pre_cutover_store(db_path, pre_2088_template)
    conn = store.conn
    digest = 'a' * 64
    evidence_path = str(tmp_path / 'receipt.json')
    mbid = '11111111-2222-3333-4444-555555555555'
    ab_key = native_source_key('acousticbrainz', 'recording', mbid)
    mb_key = native_source_key('musicbrainz', 'artist', 'artist-mb-1')
    raw_profile = '{"dimensions":{},"version":"v1"}'
    profile_digest = hashlib.sha256(raw_profile.encode()).hexdigest()

    try:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            rec1 = conn.execute(
                "INSERT INTO recordings(identity_key,has_saved_source,effective_title,effective_artist,"
                "mb_recording_id,effective_mb_recording_id,acousticbrainz_relax,first_enriched_at,last_enriched_at) "
                "VALUES ('song-1|artist-1',1,'Song 1','Artist 1',?,?,0.81,10.0,20.0)",
                (mbid, mbid),
            ).lastrowid
            rec2 = conn.execute(
                "INSERT INTO recordings(identity_key,has_saved_source,effective_title,effective_artist,"
                "first_enriched_at,last_enriched_at) "
                "VALUES ('song-2|artist-2',1,'Song 2','Artist 2',10.0,15.0)"
            ).lastrowid
            entry1 = conn.execute(
                "INSERT INTO track_sources(recording_id,video_id,source_type,library_origin,"
                "title,artist,orig_title,orig_artist,effective_orig_title,effective_orig_artist,"
                "artwork_release_ids,artwork_status,artwork_failures,artwork_retry_at,artwork_error) "
                "VALUES (?,'vid-1','youtube','sync','Song 1','Artist 1','Song 1','Artist 1','Song 1','Artist 1',"
                "?,'retry',2,50.0,'temp')",
                (rec1, json.dumps(['rel-alpha', 'rel-beta'])),
            ).lastrowid
            conn.execute(
                "INSERT INTO track_sources(recording_id,video_id,source_type,library_origin,"
                "title,artist,orig_title,orig_artist,effective_orig_title,effective_orig_artist) "
                "VALUES (?,'vid-2','youtube','sync','Song 2','Artist 2','Song 2','Artist 2','Song 2','Artist 2')",
                (rec2,),
            )
            conn.execute(
                "INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,status,observed_at) "
                "VALUES (?,'musicbrainz','recording',?,'musicbrainz','accepted',10.0)",
                (rec1, mbid),
            )
            conn.execute(
                "INSERT INTO enrichment_provider_config(provider,description_access) VALUES ('deepseek',?)",
                (
                    json.dumps({
                        'credential:cred-hash-1': {
                            'status': 'auth',
                            'retry_at': 0.0,
                            'updated_at': 123.0,
                            'evidence_filename': evidence_path,
                            'evidence_digest': digest,
                        },
                        'host:': {
                            'status': 'unavailable',
                            'retry_at': 999.0,
                            'updated_at': 900.0,
                        },
                        'credential:legacy-receipt': {
                            'evidence_filename': str(tmp_path / 'legacy.json'),
                            'evidence_digest': 'b' * 64,
                        },
                    }),
                ),
            )
            conn.execute(
                "INSERT INTO enrichment_provider_state("
                "recording_id,provider,cycle,at,status,failures,retry_at,error,queued,outcomes) "
                "VALUES (?,'deezer',20.0,20.0,'found',0,0.0,'',0,?), "
                "(?,'lastfm',15.0,15.0,'no_match',0,0.0,'',0,'[]')",
                (rec1, json.dumps([[10.0, False, None], [20.0, True, 'Rock']]), rec2),
            )

            # Seed native runtime metadata file and source profile pack on disk using pre-cutover layout
            runtime_root = metadata_runtime_files.directory(conn)
            encoded_native = metadata_file_contract.encode(
                'native', (ab_key,), 2, {'observations': {'bpm': {'value': 128, 'provenance': {}}}}
            )
            native_digest = hashlib.sha256(encoded_native).hexdigest()
            conn.execute(
                "INSERT INTO collection_file_writes(id,kind,owner_id,content_digest,byte_size,file_status,selected) "
                "VALUES (101,'runtime-metadata',?,?,?,'ready',1)",
                (
                    json.dumps(['native', json.dumps([ab_key], separators=(',', ':')), '2']),
                    native_digest,
                    len(encoded_native),
                ),
            )
            native_path = metadata_file_contract.record_path(runtime_root, 101)
            fao.write(native_path, encoded_native)

            pack, = profile_files.ProfileFiles.describe(
                'source', [(mb_key, mb_key, raw_profile, 'v1', profile_digest)]
            )
            conn.execute(
                "INSERT INTO collection_file_writes(id,kind,owner_id,content_digest,byte_size,file_status,selected) "
                "VALUES (102,'profile','source',?,?, 'ready',0)",
                (pack['digest'].hex(), pack['size']),
            )
            prof_root = profile_files.directory(conn)
            prof_path = prof_root / file_paths.profile_record_path('source', 102)
            fao.write(prof_path, pack['raw'])

            ab_rowid = conn.execute(
                "INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id,revision,"
                "accepted_run,accepted_at) VALUES (?,'acousticbrainz','recording',?,2,'run-ab',20.0)",
                (ab_key, mbid),
            ).lastrowid
            mb_rowid = conn.execute(
                "INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id,revision,"
                "musical_profile_version,musical_profile_digest,musical_profile_prepared_at,"
                "musical_profile_publication,musical_profile_size,musical_profile_file_id) "
                "VALUES (?,'musicbrainz','artist','artist-mb-1',1,'v1',?,25.0,?,?,102)",
                (mb_key, profile_digest, pack['digest'], len(raw_profile.encode())),
            ).lastrowid
            classifier_cols = ','.join(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
            conn.execute(
                f"INSERT INTO rec_musical_links(source_key,recording_id,delivery_id,{classifier_cols}) "
                "VALUES (?,?,'run-ab',0.1,0.2,0.3,0.4,0.5,0.6,0.7,0.8)",
                (ab_key, rec1),
            )
            conn.execute(
                "INSERT INTO rec_musical_links(source_key,recording_id,delivery_id) VALUES (?,?,'run-mb')",
                (mb_key, rec1),
            )

        served_before = list(map(tuple, conn.execute(
            'SELECT recording_id,vibe,score,source FROM served_vibe_fits ORDER BY recording_id,vibe'
        )))
        assert served_before == [(rec1, 'relax', 0.81, 'acousticbrainz_estimate')]
    finally:
        store.conn.close()

    upgraded = Store(db_path)
    with closing(upgraded.conn) as uconn:
        upgraded.init_schema()
        assert uconn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 0
        assert not uconn.execute('PRAGMA foreign_key_check').fetchall()

        # 1. paid_description_access
        assert paid_description_access.read(uconn, 'credential', 'cred-hash-1') == {
            'status': 'auth',
            'retry_at': 0.0,
            'updated_at': 123.0,
            'evidence_filename': evidence_path,
            'evidence_digest': digest,
        }
        assert paid_description_access.read(uconn, 'host', '') == {
            'status': 'unavailable',
            'retry_at': 999.0,
            'updated_at': 900.0,
        }
        assert paid_description_access.read(uconn, 'credential', 'legacy-receipt') == {
            'evidence_filename': str(tmp_path / 'legacy.json'),
            'evidence_digest': 'b' * 64,
        }
        retention = ManagedFileRetentionRepo(upgraded)
        assert retention.required('descriptions', evidence_path) is True
        assert retention.required('descriptions', tmp_path / 'other.json') is False

        # 2. track_source_artwork_releases
        due = upgraded.enrichment_state.due_artwork_retries(100.0, limit=5)
        assert len(due) == 1
        assert due[0]['entry_id'] == entry1
        assert due[0]['release_ids'] == ['rel-alpha', 'rel-beta']

        # 3. enrichment_provider_outcomes
        outcomes = list(map(tuple, uconn.execute(
            'SELECT recording_id,provider,position,completed_at,found,offered_genre '
            'FROM enrichment_provider_outcomes ORDER BY recording_id,provider,position'
        )))
        assert outcomes == [
            (rec1, 'deezer', 0, 10.0, 0, None),
            (rec1, 'deezer', 1, 20.0, 1, 'Rock'),
        ]

        # 4. rec_musical_sources & rec_musical_links + detached files + served_vibe_fits
        sources = {
            row['id']: (row['provider'], row['scope'], row['entity_id'])
            for row in uconn.execute('SELECT id,provider,scope,entity_id FROM rec_musical_sources')
        }
        assert sources == {
            ab_rowid: ('acousticbrainz', 'recording', mbid),
            mb_rowid: ('musicbrainz', 'artist', 'artist-mb-1'),
        }
        links = set(map(tuple, uconn.execute(
            'SELECT source_id,recording_id,delivery_id FROM rec_musical_links'
        )))
        assert links == {(ab_rowid, rec1, 'run-ab'), (mb_rowid, rec1, 'run-mb')}
        assert metadata_native.source_values(uconn, ab_rowid)['bpm']['value'] == 128
        assert profile_files.read(uconn, 'source', mb_rowid) == raw_profile
        served_after = list(map(tuple, uconn.execute(
            'SELECT recording_id,vibe,score,source FROM served_vibe_fits ORDER BY recording_id,vibe'
        )))
        assert served_after == served_before


@pytest.mark.parametrize(
    ('corruption', 'expected_error'),
    [
        (
            "INSERT INTO enrichment_provider_config(provider,description_access) "
            "VALUES ('deepseek','{\"bad_no_colon\":{\"status\":\"auth\",\"retry_at\":0,\"updated_at\":1}}')",
            'Invalid stored paid description access',
        ),
        (
            "UPDATE track_sources SET artwork_release_ids='[\"ok\",\"  \"]'",
            'Invalid stored artwork release IDs',
        ),
        (
            "INSERT INTO enrichment_provider_state(recording_id,provider,cycle,at,status,failures,retry_at,error,outcomes) "
            "VALUES (1,'bad',0,10,'found',0,0,'','[[10, \"not_bool\", null]]')",
            'Invalid stored enrichment provider outcomes',
        ),
        (
            "INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id) "
            "VALUES ('k1','musicbrainz','artist','dup'), ('k2','musicbrainz','artist','dup')",
            'Duplicate musical source identity',
        ),
    ],
)
def test_cutover_fails_closed_and_rolls_back_on_malformed_pre_cutover_data(
    tmp_path, monkeypatch, pre_2088_template, corruption, expected_error
):
    db_path = tmp_path / 'corrupt_2088.db'
    store, boundary = _pre_cutover_store(db_path, pre_2088_template)
    try:
        with store.conn:
            store.conn.execute("INSERT INTO recordings(id,identity_key) VALUES (1,'s|a')")
            store.conn.execute(
                "INSERT INTO track_sources(id,recording_id,video_id,source_type) VALUES (1,1,'v1','youtube')"
            )
            store.conn.execute(corruption)
        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            with pytest.raises(MigrationError, match=expected_error):
                migrate(store.conn)
        assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == boundary
        existing_tables = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert existing_tables.isdisjoint(cutover.NEW_TABLES)
    finally:
        store.conn.close()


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
