"""Regression tests for #2651 settings routing, direct worker documents, and shared file-write helpers."""
import json

import pytest

from yt_playlist.core import fao
from yt_playlist.rec import group_graph
from yt_playlist.repos import (
    catalog_grooming,
    collection_file_writes,
    content_preparation_state,
    enrichment_state,
    recommendation_file_writes,
    recommendation_work,
    sync_state,
    tracks,
    worker_documents,
)
from yt_playlist.repos.state_document_files import SPOTIFY, SYNC, WORKERS


def test_settings_routing_transactions_and_spotify_report_ownership(store):
    assert 'spotify_import_report' not in sync_state.IMPORT_STAMPS
    assert 'spotify_import_report' in worker_documents.KEYS
    assert worker_documents.JSON_OWNERS['spotify_import_report'] is SPOTIFY

    # set_setting and delete_setting work consistently for owned keys (including content_preparation_state)
    payload = {'serial': 4, 'rows': 12, 'at': 100.0}
    store.settings.set_setting('rec_preparation_basis', json.dumps(payload))
    assert store.settings.get_document('rec_preparation_basis') == payload
    assert content_preparation_state.fitted_revision(store.conn) == 4
    store.settings.delete_setting('rec_preparation_basis')
    assert store.settings.get_document('rec_preparation_basis') is None

    # spotify_import_report round-trips cleanly via get_document/set_document
    report = {'status': 'done', 'matched': 5, 'unmatched': 1}
    store.settings.set_document('spotify_import_report', report)
    assert store.settings.get_document('spotify_import_report') == report
    assert json.loads(store.settings.get_setting('spotify_import_report')) == report


def test_owner_entries_single_query_and_write_reserved_no_readback(store, monkeypatch):
    with store.conn.atomic():
        for i in range(4):
            SYNC.write(store.conn, f'account:{i}', {'i': i})

    sql_queries = []
    store.conn.set_trace_callback(sql_queries.append)
    try:
        entries = SYNC.entries(store.conn, 'account:')
    finally:
        store.conn.set_trace_callback(None)

    assert len(entries) == 4
    assert [name for name, _ in entries] == ['account:0', 'account:1', 'account:2', 'account:3']
    selects = [q for q in sql_queries if 'collection_file_writes' in q]
    assert len(selects) == 1

    # write_reserved should publish without calling fao.read back inside the transaction
    with monkeypatch.context() as mp:
        mp.setattr(fao, 'read', lambda *_a, **_kw: pytest.fail('redundant read-back inside write_reserved'))
        with store.conn.atomic():
            WORKERS.write(store.conn, 'recording_rank_progress', {'cursor': 42})
    assert WORKERS.read(store.conn, 'recording_rank_progress') == {'cursor': 42}


def test_direct_worker_documents_without_double_roundtrip(store, monkeypatch):
    with store.conn.atomic():
        WORKERS.write(store.conn, 'daily_model_schedule', {'next_at': 500.0, 'saved_at': 100.0})
        WORKERS.write(store.conn, 'metadata_expiry_checkpoint', {'gc_cursor': 3, 'gc_after': 10.0})
        WORKERS.write(store.conn, 'catalog_relationship_groom_v1', {'version_cursor': 7, 'song_versions_done': False})
        WORKERS.write(store.conn, 'catalog_duplicate_dedupe_sweep', {'cursor': 9})
        WORKERS.write(store.conn, 'graph_groom_cursor', {'after': 'x', 'cycle': 1, 'at': 5.0, 'window_at': 1.0, 'runtime': 0.5})
        WORKERS.write(store.conn, 'content_preparation_basis', {'serial': 11})

    loads_calls = 0
    dumps_calls = 0
    real_loads = json.loads
    real_dumps = json.dumps

    def counting_loads(s, *a, **kw):
        nonlocal loads_calls
        loads_calls += 1
        return real_loads(s, *a, **kw)

    def counting_dumps(obj, *a, **kw):
        nonlocal dumps_calls
        dumps_calls += 1
        return real_dumps(obj, *a, **kw)

    monkeypatch.setattr(json, 'loads', counting_loads)
    monkeypatch.setattr(json, 'dumps', counting_dumps)

    assert recommendation_work.read(store.conn, 'daily_model_schedule') == {'next_at': 500.0}
    assert loads_calls == 1 and dumps_calls == 0
    with store.conn.atomic():
        recommendation_work.write(store.conn, 'daily_model_schedule', {'next_at': 600.0}, 200.0)
    assert loads_calls == 1 and dumps_calls == 1
    assert recommendation_work.read(store.conn, 'daily_model_schedule') == {'next_at': 600.0}

    enrich_repo = enrichment_state.EnrichmentStateRepo(store)
    assert enrich_repo.expiry_state()['gc_cursor'] == 3
    enrich_repo.store_expiry_cursor(8, 25.0)
    assert enrich_repo.expiry_state()['gc_cursor'] == 8

    assert catalog_grooming._state(store.conn)['version_cursor'] == 7
    assert tracks.TrackRepo(store).duplicate_dedupe_state() == {'cursor': 9}
    assert group_graph._cursor(store)['cycle'] == 1
    assert content_preparation_state.fitted_revision(store.conn) == 11


def test_collection_file_writes_shared_helpers_and_store_reuse(store):
    with store.conn.atomic():
        fid = recommendation_file_writes.reserve(
            store.conn, 'listening_output_files', 'home', 'rev1', ('a' * 64, 12),
        )
    with pytest.raises(ValueError, match='different digest'):
        with store.conn.atomic():
            collection_file_writes.complete_ready(
                store.conn, 'recommendation-output', 'subject_id=? AND content_digest=?',
                (fid, 'b' * 64), error_message='different digest',
            )
    with store.conn.atomic():
        deleted = recommendation_file_writes.discard_pending(store.conn, [fid])
    assert deleted == 1

    # Single shared instances bound in Store
    assert store.vibe_predictions.metadata is store.musical_profiles.metadata is store.audio_vibes.metadata_files
    assert store.vibe_predictions.samples is store.audio_vibes.sample_files
    assert store.metadata_choices.files is store.enrichment.files is store.enrichment_state.files
    assert (
        store.settings.recovery
        is store.playlist_recipes.files
        is store.road_trip.recovery
        is store.discovery.files
        is store.radio_checkpoints.files
        is store.sync.recovery
        is store.actions.files
        is store.rec_model.recovery
        is store.history.source_files
    )


def test_collection_retention_root_is_path_and_maintains_cleanly(store):
    from pathlib import Path

    assert Path(store.retention.collections.root) == store.settings.recovery.root
    assert store.retention.maintain_collection_recovery() == 0


def test_get_document_and_set_document_dispatch_symmetrically(store):
    from yt_playlist.repos import local_document_state

    store.settings.set_document('album_menu_tuning', {
        'until': 999.0, 'values': {'novelty': 0.5}, 'genres': ['ambient'],
    })
    assert store.settings.get_document('album_menu_tuning') == {
        'until': 999.0, 'values': {'novelty': 0.5}, 'genres': ['ambient'],
    }

    decision = [{
        'decision': 'promote',
        'cohort': 'cohort-a',
        'reason': 'Confirmed win',
        'at': 123.0,
        'powered': True,
        'basis': 'paired',
        'live_evidence': {'ppr': 0.5, 'cosine': 0.4},
    }]
    store.settings.set_document('ppr_experiment_decisions', decision)
    assert store.settings.get_document('ppr_experiment_decisions') == decision

    store.settings.set_document('spotify_imported_at', 456.0)
    assert store.settings.get_document('spotify_imported_at') == '456.0'

    local_payload = {'folders': {}, 'files': {}}
    store.settings.set_document(next(iter(local_document_state.KEYS)), local_payload)
    assert store.settings.get_document(next(iter(local_document_state.KEYS))) == local_payload
