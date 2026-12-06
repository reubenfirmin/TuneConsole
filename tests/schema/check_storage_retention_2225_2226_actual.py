"""Opt-in actual-library check for #2225 and #2226 on a private writable snapshot."""
from contextlib import closing
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import embedding_files, embeddings, recommendation_outputs
from yt_playlist.core.store import Store


def test_actual_library_reclaims_superseded_files_and_receipts():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    with closing((store := Store(path)).conn):
        store.init_schema()
        now = time.time()

        # Baseline counts on the private snapshot
        before_cfw = store.conn.execute('SELECT COUNT(*) FROM collection_file_writes').fetchone()[0]
        before_alt_sel = store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes "
            "WHERE kind='runtime-metadata' AND owner_id->>0='alternatives' AND selected=1"
        ).fetchone()[0]
        before_meta_unsel = store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes "
            "WHERE kind='runtime-metadata' AND selected=0"
        ).fetchone()[0]
        before_rec_cfw = store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes WHERE kind='recommendation-output'"
        ).fetchone()[0]
        before_ev_unsel = store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes "
            "WHERE kind='listening-evidence' AND selected=0"
        ).fetchone()[0]

        # Sample an active recording's current enrichment provider state & active embedding vector before cleanup.
        sample_rec = store.conn.execute(
            "SELECT recording_id FROM enrichment_provider_state WHERE status='found' LIMIT 1"
        ).fetchone()[0]
        expected_providers = store.enrichment_state.enrichment_provider_state(sample_rec)
        sample_vec_key = store.conn.execute(
            "SELECT r.identity_key FROM recording_embedding_files e "
            "JOIN recordings r ON r.id=e.recording_id WHERE e.space='content_library' LIMIT 1"
        ).fetchone()[0]
        expected_vec = embeddings.rows(store.conn, 'rec_content_vectors', keys=[sample_vec_key])

        # Exercise bounded turns of the updated collectors on the actual snapshot.
        emb_removed = store.retention.collect_embeddings(now)
        meta_removed = store.enrichment_state.expire_provider_alternatives(now)
        managed_removed = store.retention.managed.maintain(now, max_seconds=1.0)

        collector = store.group_evidence.output_collector()
        rec_files_removed = 0
        try:
            for _ in range(4):
                progress = store.group_evidence.collect_output_files(collector)
                rec_files_removed += progress.files
                if not progress.pending or progress.blocked:
                    break
        finally:
            collector.close()

        after_cfw = store.conn.execute('SELECT COUNT(*) FROM collection_file_writes').fetchone()[0]
        after_alt_sel = store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes "
            "WHERE kind='runtime-metadata' AND owner_id->>0='alternatives' AND selected=1"
        ).fetchone()[0]
        after_meta_unsel = store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes "
            "WHERE kind='runtime-metadata' AND selected=0"
        ).fetchone()[0]
        after_rec_cfw = store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes WHERE kind='recommendation-output'"
        ).fetchone()[0]
        after_ev_unsel = store.conn.execute(
            "SELECT COUNT(*) FROM collection_file_writes "
            "WHERE kind='listening-evidence' AND selected=0"
        ).fetchone()[0]

        report.update({
            'before': {
                'collection_file_writes': before_cfw,
                'alternatives_selected': before_alt_sel,
                'metadata_unselected': before_meta_unsel,
                'recommendation_output': before_rec_cfw,
                'evidence_unselected': before_ev_unsel,
            },
            'after': {
                'collection_file_writes': after_cfw,
                'alternatives_selected': after_alt_sel,
                'metadata_unselected': after_meta_unsel,
                'recommendation_output': after_rec_cfw,
                'evidence_unselected': after_ev_unsel,
            },
            'removed': {
                'embeddings_files': emb_removed,
                'metadata_files': meta_removed,
                'managed_files': managed_removed,
                'recommendation_files': rec_files_removed,
            },
        })
        destination = report_file('storage-retention-2225-2226.json')
        if destination is not None:
            destination.write_text(json.dumps(report, indent=2), encoding='utf-8')

        # Must make real reclamation progress without breaking active reads or SQLite constraints.
        assert after_cfw < before_cfw
        assert after_meta_unsel < before_meta_unsel or after_alt_sel < before_alt_sel
        assert after_rec_cfw < before_rec_cfw or rec_files_removed > 0
        assert store.enrichment_state.enrichment_provider_state(sample_rec) == expected_providers
        assert embeddings.rows(store.conn, 'rec_content_vectors', keys=[sample_vec_key]) == expected_vec
        assert store.conn.execute('SELECT id FROM collection_file_writes WHERE id=0').fetchone()[0] == 0
        assert store.conn.execute('PRAGMA foreign_key_check').fetchone() is None
        store.retention.close()
