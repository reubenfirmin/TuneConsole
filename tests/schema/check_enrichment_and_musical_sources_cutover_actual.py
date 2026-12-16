"""Verify #2088 relational cutover and isolated provider success/miss/retry on the actual library."""
from contextlib import closing
import json
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import (
    enrichment_results_and_musical_sources_cutover as cutover,
    migrate,
    regular,
)
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.repos import metadata_native, paid_description_access, profile_files
from yt_playlist.repos.metadata_observations import MetadataObservation


def test_actual_library_enrichment_and_musical_sources_cutover_and_isolated_provider_lifecycle(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == cutover.NAME)
    store = Store(path)
    with closing(store.conn) as conn:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))

        # Capture pre-cutover totals and sample rows across all 4 domains
        pre_outcome_states = conn.execute(
            "SELECT count(*) FROM enrichment_provider_state WHERE outcomes<>'[]'"
        ).fetchone()[0]
        pre_outcome_elements = conn.execute(
            "SELECT COALESCE(SUM(json_array_length(outcomes)), 0) "
            "FROM enrichment_provider_state WHERE outcomes<>'[]'"
        ).fetchone()[0]
        sample_outcomes = {
            (rec_id, prov): [
                (float(item[0]), bool(item[1]), item[2])
                for item in json.loads(raw)
            ]
            for rec_id, prov, raw in conn.execute(
                "SELECT recording_id,provider,outcomes FROM enrichment_provider_state "
                "WHERE outcomes<>'[]' ORDER BY recording_id,provider LIMIT 200"
            )
        }

        pre_artwork_entries = conn.execute(
            'SELECT count(*) FROM track_sources WHERE artwork_release_ids IS NOT NULL'
        ).fetchone()[0]
        pre_artwork_elements = conn.execute(
            'SELECT COALESCE(SUM(json_array_length(artwork_release_ids)), 0) '
            'FROM track_sources WHERE artwork_release_ids IS NOT NULL'
        ).fetchone()[0]
        sample_artwork = {
            entry_id: [item.strip() for item in json.loads(raw)]
            for entry_id, raw in conn.execute(
                'SELECT id,artwork_release_ids FROM track_sources '
                'WHERE artwork_release_ids IS NOT NULL ORDER BY id LIMIT 100'
            )
        }

        pre_access_raw = conn.execute(
            "SELECT description_access FROM enrichment_provider_config "
            "WHERE provider='deepseek' AND description_access IS NOT NULL"
        ).fetchone()
        pre_access = json.loads(pre_access_raw[0]) if pre_access_raw else {}

        pre_sources_count = conn.execute('SELECT count(*) FROM rec_musical_sources').fetchone()[0]
        pre_links_count = conn.execute('SELECT count(*) FROM rec_musical_links').fetchone()[0]
        sample_sources = {
            rowid: (provider, scope, entity_id, revision, profile_ver)
            for rowid, provider, scope, entity_id, revision, profile_ver in conn.execute(
                'SELECT rowid,provider,scope,entity_id,revision,musical_profile_version '
                'FROM rec_musical_sources ORDER BY rowid LIMIT 100'
            )
        }
        profiled_source_sample = conn.execute(
            'SELECT rowid,provider,scope,entity_id FROM rec_musical_sources '
            'WHERE musical_profile_version IS NOT NULL ORDER BY rowid LIMIT 5'
        ).fetchall()
        served_ab_before = list(map(tuple, conn.execute(
            "SELECT recording_id,vibe,score FROM served_vibe_fits "
            "WHERE source='acousticbrainz_estimate' ORDER BY recording_id,vibe LIMIT 500"
        )))
        served_ab_count_before = conn.execute(
            "SELECT count(*) FROM served_vibe_fits WHERE source='acousticbrainz_estimate'"
        ).fetchone()[0]

        assert pre_outcome_states > 0 and pre_outcome_elements >= pre_outcome_states
        assert pre_sources_count > 0 and pre_links_count > 0

        # Upgrade to full HEAD (including C376)
        store.init_schema()

        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 0
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        for table, retired_col in (
            ('enrichment_provider_config', 'description_access'),
            ('track_sources', 'artwork_release_ids'),
            ('enrichment_provider_state', 'outcomes'),
            ('rec_musical_sources', 'source_key'),
            ('rec_musical_links', 'source_key'),
        ):
            assert retired_col not in {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}

        # Verify exact post-cutover counts & samples
        post_outcome_elements = conn.execute('SELECT count(*) FROM enrichment_provider_outcomes').fetchone()[0]
        assert post_outcome_elements == pre_outcome_elements
        for (rec_id, prov), expected_items in sample_outcomes.items():
            actual_items = [
                (completed_at, bool(found), genre)
                for completed_at, found, genre in conn.execute(
                    'SELECT completed_at,found,offered_genre FROM enrichment_provider_outcomes '
                    'WHERE recording_id=? AND provider=? ORDER BY position',
                    (rec_id, prov),
                )
            ]
            assert actual_items == expected_items

        post_artwork_elements = conn.execute('SELECT count(*) FROM track_source_artwork_releases').fetchone()[0]
        assert post_artwork_elements == pre_artwork_elements
        for entry_id, expected_releases in sample_artwork.items():
            actual_releases = [
                r[0]
                for r in conn.execute(
                    'SELECT release_id FROM track_source_artwork_releases WHERE entry_id=? ORDER BY position',
                    (entry_id,),
                )
            ]
            assert actual_releases == expected_releases

        post_access_count = conn.execute('SELECT count(*) FROM paid_description_access').fetchone()[0]
        assert post_access_count == len(pre_access)
        for raw_key, expected_entry in pre_access.items():
            scope, credential = raw_key.split(':', 1)
            assert paid_description_access.read(conn, scope, credential) == expected_entry

        assert conn.execute('SELECT count(*) FROM rec_musical_sources').fetchone()[0] == pre_sources_count
        assert conn.execute('SELECT count(*) FROM rec_musical_links').fetchone()[0] == pre_links_count
        for sid, expected_tuple in sample_sources.items():
            actual_tuple = tuple(
                conn.execute(
                    'SELECT provider,scope,entity_id,revision,musical_profile_version '
                    'FROM rec_musical_sources WHERE id=?',
                    (sid,),
                ).fetchone()
            )
            assert actual_tuple == expected_tuple

        # Verify existing detached native runtime metadata files & source profile packs remain readable on disk
        sample_sid = next(iter(sample_sources))
        assert isinstance(metadata_native.source_values(conn, sample_sid), dict)
        for sid, prov, scope, ent in profiled_source_sample:
            body = profile_files.read(conn, 'source', sid)
            assert body and json.loads(body)['scope'] == scope
            assert native_source_key(prov, scope, ent)

        # Verify served_vibe_fits AcousticBrainz estimates parity
        assert conn.execute(
            "SELECT count(*) FROM served_vibe_fits WHERE source='acousticbrainz_estimate'"
        ).fetchone()[0] == served_ab_count_before
        assert list(map(tuple, conn.execute(
            "SELECT recording_id,vibe,score FROM served_vibe_fits "
            "WHERE source='acousticbrainz_estimate' ORDER BY recording_id,vibe LIMIT 500"
        ))) == served_ab_before

        # Verify provider outcomes report runs cleanly against populated actual-library outcomes
        outcomes_report = store.enrichment_reports.provider_outcomes(persist=False)
        assert outcomes_report['providers'] and outcomes_report['total'] > 0

        # Exercise subsequent provider success, confirmed miss, and temporary failure in isolation
        target_row = conn.execute(
            'SELECT e.id AS entry_id,e.recording_id,e.video_id,r.identity_key '
            'FROM track_sources e JOIN recordings r ON r.id=e.recording_id '
            "WHERE e.source_type='youtube' AND e.video_id IS NOT NULL AND r.has_saved_source=1 "
            'ORDER BY e.id LIMIT 1'
        ).fetchone()
        assert target_row is not None
        entry_id = target_row['entry_id']
        rec_id = target_row['recording_id']
        video_id = target_row['video_id']
        identity_key = target_row['identity_key']

        far_future = 4_000_000_000.0
        before_deezer_count = conn.execute(
            "SELECT count(*) FROM enrichment_provider_outcomes WHERE recording_id=? AND provider='deezer'",
            (rec_id,),
        ).fetchone()[0]
        before_itunes_count = conn.execute(
            "SELECT count(*) FROM enrichment_provider_outcomes WHERE recording_id=? AND provider='itunes'",
            (rec_id,),
        ).fetchone()[0]
        before_lastfm_count = conn.execute(
            "SELECT count(*) FROM enrichment_provider_outcomes WHERE recording_id=? AND provider='lastfm'",
            (rec_id,),
        ).fetchone()[0]

        # 1. Provider success
        store.enrichment_state.record_enrichment_attempt(
            identity_key, 'deezer', {'genre': 'Electronic'},
            now=far_future + 1.0, video_id=video_id, run_id='actual-iso-success',
        )
        # 2. Confirmed miss
        store.enrichment_state.record_enrichment_attempt(
            identity_key, 'itunes', {},
            now=far_future + 2.0, video_id=video_id, run_id='actual-iso-miss',
        )
        # 3. Temporary failure (retry) — must not append to enrichment_provider_outcomes
        store.enrichment_state.record_enrichment_attempt(
            identity_key, 'lastfm', {},
            retry=True, error='isolated timeout', retry_after=far_future + 60.0,
            now=far_future + 3.0, video_id=video_id, run_id='actual-iso-retry',
        )

        latest_deezer = conn.execute(
            "SELECT completed_at,found,offered_genre FROM enrichment_provider_outcomes "
            "WHERE recording_id=? AND provider='deezer' ORDER BY position DESC LIMIT 1",
            (rec_id,),
        ).fetchone()
        assert tuple(latest_deezer) == (far_future + 1.0, 1, 'Electronic')
        assert conn.execute(
            "SELECT count(*) FROM enrichment_provider_outcomes WHERE recording_id=? AND provider='deezer'",
            (rec_id,),
        ).fetchone()[0] == before_deezer_count + 1

        latest_itunes = conn.execute(
            "SELECT completed_at,found,offered_genre FROM enrichment_provider_outcomes "
            "WHERE recording_id=? AND provider='itunes' ORDER BY position DESC LIMIT 1",
            (rec_id,),
        ).fetchone()
        assert tuple(latest_itunes) == (far_future + 2.0, 0, None)
        assert conn.execute(
            "SELECT count(*) FROM enrichment_provider_outcomes WHERE recording_id=? AND provider='itunes'",
            (rec_id,),
        ).fetchone()[0] == before_itunes_count + 1

        lastfm_state = conn.execute(
            "SELECT status,failures,retry_at FROM enrichment_provider_state "
            "WHERE recording_id=? AND provider='lastfm'",
            (rec_id,),
        ).fetchone()
        assert lastfm_state['status'] == 'retry' and lastfm_state['failures'] >= 1
        assert conn.execute(
            "SELECT count(*) FROM enrichment_provider_outcomes WHERE recording_id=? AND provider='lastfm'",
            (rec_id,),
        ).fetchone()[0] == before_lastfm_count

        # Exercise artwork retry & DeepSeek access & native observation on upgraded snapshot
        store.enrichment_state.record_artwork_result(
            entry_id, ['mb-rel-iso-1', 'mb-rel-iso-2'],
            SimpleNamespace(status='retry', retry_in=30, error='coverart 503'),
            now=far_future,
        )
        due_art = [
            item for item in store.enrichment_state.due_artwork_retries(far_future + 1000.0, limit=5000)
            if item['entry_id'] == entry_id
        ]
        assert len(due_art) == 1 and due_art[0]['release_ids'] == ['mb-rel-iso-1', 'mb-rel-iso-2']

        with conn.atomic():
            paid_description_access.write(conn, {
                'scope': 'credential',
                'credential': 'iso-cred-hash',
                'status': 'rate_limit',
                'retry_at': far_future + 120.0,
                'updated_at': far_future,
            })
        assert paid_description_access.read(conn, 'credential', 'iso-cred-hash') == {
            'status': 'rate_limit',
            'retry_at': far_future + 120.0,
            'updated_at': far_future,
        }

        store.enrichment_state.record_metadata_observations(
            entry_id, 'musicbrainz',
            [MetadataObservation('tags', [{'name': 'Electronic', 'count': 9}], 'recording', 'mb-rec-actual-iso', 'reported')],
            run_id='actual-iso-native', now=far_future + 4.0,
        )
        new_sid = conn.execute(
            "SELECT id FROM rec_musical_sources WHERE provider='musicbrainz' AND scope='recording' AND entity_id='mb-rec-actual-iso'"
        ).fetchone()[0]
        assert metadata_native.source_values(conn, new_sid)['tags']['value'][0]['name'] == 'Electronic'
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

        report.update(
            pre_outcome_states=pre_outcome_states,
            migrated_outcome_rows=post_outcome_elements,
            pre_artwork_entries=pre_artwork_entries,
            migrated_artwork_rows=post_artwork_elements,
            migrated_access_rows=post_access_count,
            migrated_musical_sources=pre_sources_count,
            migrated_musical_links=pre_links_count,
            served_ab_estimates=served_ab_count_before,
            report_providers=len(outcomes_report['providers']),
        )
