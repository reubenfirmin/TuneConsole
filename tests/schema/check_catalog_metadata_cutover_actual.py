"""Actual-library cutover check for #2087 (C372 + C373) on a private writable snapshot."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.metadata_values import has_corrected_field
from yt_playlist.core.migrations import (
    catalog_credits_and_relationships_cutover,
    catalog_metadata_storage_cutover,
    migrate,
    regular,
)
from tests import catalog_write_support as catalog_writes
from yt_playlist.repos import (
    artist_credit_storage,
    association_work,
    metadata_history,
    recording_relationships,
)


def test_actual_library_catalog_metadata_cutover_and_grooming_pass(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    boundary = next(
        i for i, change in enumerate(regular.CHANGES)
        if change.name == catalog_credits_and_relationships_cutover.NAME
    )
    end_2087 = next(
        i for i, change in enumerate(regular.CHANGES)
        if change.name == catalog_metadata_storage_cutover.NAME
    ) + 1

    store = Store(path)
    try:
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(
                store.conn,
                prepare_change=lambda name, now: store._application.prepare_migration(store, name, now),
            )

        conn = store.conn
        triggers_before = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        history_before = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))

        # Capture contrasting real-library populations and sample records before C372 + C373.
        pre_counts = {
            'artist_credits': conn.execute('SELECT count(*) FROM artist_credits').fetchone()[0],
            'multi_artist_credits': conn.execute(
                'SELECT count(*) FROM artist_credits WHERE json_array_length(members_json) > 1'
            ).fetchone()[0],
            'confirmed_obs': conn.execute(
                "SELECT count(*) FROM artist_credit_observations WHERE source LIKE 'confirmed_recording_credit:%'"
            ).fetchone()[0],
            'relationships': conn.execute('SELECT count(*) FROM recording_relationships').fetchone()[0],
            'enriched_recordings': conn.execute(
                "SELECT count(*) FROM recordings WHERE enrichment_run_history <> '[]'"
            ).fetchone()[0],
            'recording_selections': conn.execute(
                "SELECT count(*) FROM recordings WHERE metadata_selections <> '{}'"
            ).fetchone()[0],
            'source_selections': conn.execute(
                "SELECT count(*) FROM track_sources WHERE metadata_selections <> '{}'"
            ).fetchone()[0],
            'runtime_choices': conn.execute(
                "SELECT count(*) FROM track_sources WHERE runtime_metadata_choices <> '{}'"
            ).fetchone()[0],
            'corrected_sources': conn.execute(
                "SELECT count(*) FROM track_sources WHERE metadata_corrected_fields <> '{}'"
            ).fetchone()[0],
            'provider_histories': conn.execute(
                "SELECT count(*) FROM recordings WHERE metadata_provider_history <> '[]'"
            ).fetchone()[0],
            'recording_corrections': conn.execute(
                "SELECT count(*) FROM recordings WHERE metadata_corrections <> '[]'"
            ).fetchone()[0],
            'association_histories': conn.execute(
                "SELECT count(*) FROM track_sources WHERE association_history <> '[]'"
            ).fetchone()[0],
        }

        sample_credits = {
            row['id']: row['content_digest']
            for row in conn.execute(
                'SELECT id, content_digest FROM artist_credits ORDER BY json_array_length(members_json) DESC, id LIMIT 12'
            )
        }
        sample_rel = conn.execute(
            'SELECT id, recording_id, evidence FROM recording_relationships ORDER BY id DESC LIMIT 1'
        ).fetchone()
        sample_rel_expected = (
            (sample_rel['id'], sample_rel['recording_id'], json.loads(sample_rel['evidence']))
            if sample_rel is not None else None
        )
        sample_corrected = conn.execute(
            "SELECT id, metadata_corrected_fields FROM track_sources "
            "WHERE metadata_corrected_fields <> '{}' ORDER BY id LIMIT 5"
        ).fetchall()
        expected_corrected = [
            (row['id'], [k for k, v in json.loads(row['metadata_corrected_fields']).items() if v])
            for row in sample_corrected
        ]
        sample_correction_rec = conn.execute(
            "SELECT id, metadata_corrections FROM recordings WHERE metadata_corrections <> '[]' ORDER BY id LIMIT 1"
        ).fetchone()
        expected_corrections = (
            (sample_correction_rec['id'], json.loads(sample_correction_rec['metadata_corrections']))
            if sample_correction_rec is not None else None
        )
        sample_assoc = conn.execute(
            "SELECT video_id, association_history FROM track_sources "
            "WHERE video_id IS NOT NULL AND association_history <> '[]' ORDER BY id LIMIT 1"
        ).fetchone()
        expected_assoc_len = (
            (sample_assoc['video_id'], len(json.loads(sample_assoc['association_history'])))
            if sample_assoc is not None else None
        )
        sample_catalog_tracks = [
            dict(row)
            for row in conn.execute(
                'SELECT id, recording_id, title, artist, album, genre, mb_year, duration_s, '
                'first_enriched_at, last_enriched_at '
                'FROM catalog_tracks ORDER BY id LIMIT 25'
            )
        ]

        # Upgrade through C372 + C373.
        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:end_2087])
            store.init_schema()

        triggers_after = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        assert triggers_before - triggers_after == 20
        history_after = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        assert history_after[:len(history_before)] == history_before
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

        # Verify contrasting real-library cases after upgrade.
        for cid, expected_digest in sample_credits.items():
            credit = artist_credit_storage.read(conn, cid)
            assert credit is not None and credit.digest() == expected_digest

        if sample_rel_expected is not None:
            rel_id, rec_id, expected_ev = sample_rel_expected
            assert recording_relationships.relationship_evidence(conn, rec_id, rel_id) == expected_ev

        for entry_id, fields in expected_corrected:
            mask = conn.execute('SELECT corrected_fields_mask FROM track_sources WHERE id=?', (entry_id,)).fetchone()[0]
            for field_name in fields:
                assert has_corrected_field(mask, field_name)

        if expected_corrections is not None:
            rec_id, raw_events = expected_corrections
            migrated_events = metadata_history.corrections(conn, rec_id)
            assert len(migrated_events) == len(raw_events)
            assert [e[0] for e in migrated_events] == [e[0] for e in raw_events]

        if expected_assoc_len is not None:
            vid, count = expected_assoc_len
            assert len(association_work.history(conn, vid)) == count

        after_catalog_tracks = [
            dict(row)
            for row in conn.execute(
                'SELECT id, recording_id, title, artist, album, genre, mb_year, duration_s, '
                'first_enriched_at, last_enriched_at '
                'FROM catalog_tracks ORDER BY id LIMIT 25'
            )
        ]
        assert after_catalog_tracks == sample_catalog_tracks

        post_counts = {
            'artist_credit_members': conn.execute('SELECT count(*) FROM artist_credit_members').fetchone()[0],
            'recording_enrichment_runs': conn.execute('SELECT count(*) FROM recording_enrichment_runs').fetchone()[0],
            'source_association_events': conn.execute('SELECT count(*) FROM source_association_events').fetchone()[0],
            'source_metadata_choices': conn.execute('SELECT count(*) FROM source_metadata_choices').fetchone()[0],
            'field_metadata_selections': conn.execute('SELECT count(*) FROM field_metadata_selections').fetchone()[0],
            'recording_metadata_events': conn.execute('SELECT count(*) FROM recording_metadata_events').fetchone()[0],
            'triggers_remaining': triggers_after,
        }
    finally:
        store.conn.close()

    # Reopen and exercise an ordinary metadata correction/withdrawal + catalog grooming pass on the upgraded DB.
    reopened = Store(path)
    try:
        reopened.init_schema()
        target_track = reopened.conn.execute(
            "SELECT id, title FROM catalog_tracks WHERE video_id IS NOT NULL ORDER BY id LIMIT 1"
        ).fetchone()
        assert target_track is not None
        tid, original_title = target_track['id'], target_track['title']
        reopened.metadata_choices.choose(tid, 'title', 'Temporary 2087 Check Title', now=9999999999.0)
        assert reopened.conn.execute('SELECT title FROM catalog_tracks WHERE id=?', (tid,)).fetchone()[0] == (
            'Temporary 2087 Check Title'
        )
        with reopened.conn:
            catalog_writes.withdraw_choice(reopened.conn, tid, 'title', now=9999999999.5)
        assert reopened.conn.execute('SELECT title FROM catalog_tracks WHERE id=?', (tid,)).fetchone()[0] == (
            original_title
        )
        groomed = reopened.tracks.groom_catalog_batch(9999999999.0)
        assert isinstance(groomed, int)
        assert not reopened.conn.execute('PRAGMA foreign_key_check').fetchall()
        report.update(
            pre_counts=pre_counts,
            post_counts=post_counts,
            triggers_removed=20,
            ordinary_correction_and_reset='passed',
            groom_catalog_batch=groomed,
        )
    finally:
        reopened.conn.close()

    report_file('catalog-metadata-cutover-2087.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, sort_keys=True))
