"""Regression checks for #2622, #2623, and #2625 storage and log retention fixes."""
from dataclasses import replace
import json
from pathlib import Path
import time

import pytest

from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from yt_playlist.composition import file_owners
from yt_playlist.controllers.playback_observations import player_projection
from yt_playlist.core import db_context, fao, file_collection, file_paths
from yt_playlist.core.recommendation_files import RecommendationFiles
from yt_playlist.core.worker_ledger import WorkerLedger
from yt_playlist.rec import group_roots, listening_analytics
from yt_playlist.repos import embedding_files, recommendation_outputs
from yt_playlist.repos.state_document_files import PLAYBACK


@pytest.fixture(scope='module')
def _schema():
    with bounded_consumer_schema((('rock', 'Rock'),)) as source:
        yield source


@pytest.fixture
def store(tmp_path, _schema):
    with _file_consumer_store(tmp_path, _schema) as database:
        try:
            yield database
        finally:
            database.retention.close()
            group_roots.close_retention(database)


def _expire_fao_file(path, age_seconds=20 * 60):
    with fao.read(path) as content:
        data, info = content.read(), content.info
    fao.write(path, fao.Content(data, metadata=replace(
        info,
        mtime_ns=info.mtime_ns - int(age_seconds * 10**9),
        ctime_ns=info.ctime_ns - int(age_seconds * 10**9),
    )))


def test_2622_orphan_collector_releases_ambient_read_scans_by_id_first_and_persists_cursor(store):
    root = recommendation_outputs.directory(store.conn)
    files = RecommendationFiles(root)
    encoded = recommendation_outputs.encode('album_prepared', '0', 'Ready')
    integrity = files.describe(encoded)

    # Seed all 256 empty legacy hex shard dirs at root level plus two expired by-id files.
    for index in range(256):
        (root / f'{index:02x}').mkdir(parents=True, exist_ok=True)
    stale_1 = Path(files.publish_reserved(41, encoded, expected=integrity)[0])
    stale_2 = Path(files.publish_reserved(42, encoded, expected=integrity)[0])
    for stale in (stale_1, stale_2):
        _expire_fao_file(stale)

    # External reader lease still blocks the collector.
    with files.retained():
        collector = recommendation_outputs.OrphanCollector(root)
        try:
            with collector.candidates(limit=16) as names:
                assert names is None
        finally:
            collector.close()

    # Calling-thread RequestRead must NOT self-block OrphanCollector!
    with db_context.RequestRead(store).entered():
        _ = db_context.request_view(store)
        collector = recommendation_outputs.OrphanCollector(root)
        try:
            with collector.candidates(limit=4) as names:
                assert names is not None
                assert isinstance(names, list)
        finally:
            collector.close()

    # Corrupt files must be skipped safely without aborting collection.
    corrupt_path = root / 'by-id' / '00' / '99999.json'
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b'not-a-valid-fao-file')

    # Persist cursor across collector restarts and drain via group_roots.maintain_retention.
    first = recommendation_outputs.OrphanCollector(root)
    try:
        with first.candidates(limit=2) as names:
            assert names is not None
            first.remove_unowned(set())
        assert (root / '.collect.json').is_file()
    finally:
        first.close()

    for _ in range(32):
        result = group_roots.maintain_retention(store)
        if not result['pending']:
            break
    assert not stale_1.exists()
    assert not stale_2.exists()
    assert corrupt_path.exists()


def test_2623_skips_redundant_playback_sidecar_writes_and_prunes_old_event_documents(store, monkeypatch):
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('vid1', 'Song', 'Artist', None, 180)
    db_path = Path(store._db_path)

    # Routine tick/state/exit with repeat='NONE' & shuffle=False must create zero files.
    for kind in ('tick', 'state', 'track_exit'):
        proj = player_projection({
            'kind': kind, 'videoId': 'vid1', 'position': 12.0, 'duration': 180.0,
            'repeat': 'NONE', 'shuffle': False, 'paused': False, 'muted': False,
        })
        store.player_events.record_player_event(
            account, proj['kind'], proj['video'], proj['position'],
            proj['duration'], proj['playlist'], json.dumps(proj['payload']) if proj['payload'] else None, 1000.0,
        )

    # capture_start with status=None omits null rating and writes zero files.
    monkeypatch.setattr('yt_playlist.core.features.listening_charts_enabled', lambda: True)
    listening_analytics.capture_start(store, account, 'vid1', None, None, 1001.0, album=False, inline=True)

    # Gzip/binary body on a rate frame is stripped rather than written as binary blob.
    rate_proj = player_projection({
        'kind': 'rate', 'url': 'https://music.youtube.com/youtubei/v1/like/like',
        'body': '\x1f\ufffd\x08\x00binary-gzip-payload', 'success': True, 'httpStatus': 200,
    })
    assert rate_proj['payload']['body'] == ''
    valid_rate = player_projection({
        'kind': 'rate', 'url': 'https://music.youtube.com/youtubei/v1/like/like',
        'body': '{"target":{"videoId":"vid1"}}', 'success': True, 'httpStatus': 200,
    })
    assert valid_rate['payload']['body'] == '{"target":{"videoId":"vid1"}}'

    assert store.conn.execute(
        "SELECT COUNT(*) FROM collection_file_writes WHERE kind='playback-documents'"
    ).fetchone()[0] == 0

    # Now seed historical per-event documents for tick (prunable), rate (preserved),
    # and a non-event playback document mirror-baseline (preserved).
    tick_eid = store.player_events.record_player_event(
        account, 'tick', 'vid1', 20.0, 180.0, None, json.dumps({'repeat': 'NONE'}), 1002.0,
    )
    rate_eid = store.player_events.record_player_event(
        account, 'rate', 'vid1', None, None, None, json.dumps({'httpStatus': 200}), 1003.0,
    )
    with store.conn.atomic():
        PLAYBACK.write(store.conn, 'mirror-baseline:1', ['vid1'])

    pb_root = db_path.with_name(db_path.name + '.playback-documents')
    assert PLAYBACK.reference(store.conn, f'event:{tick_eid}') is not None
    assert PLAYBACK.reference(store.conn, f'event:{rate_eid}') is not None

    # maintain_runtime_history removes event:<tick_eid> receipt, keeps rate & mirror-baseline.
    now = time.time() + 3600
    summary = store.retention.maintain_runtime_history(now)
    assert summary['playback_events'] >= 1
    assert PLAYBACK.reference(store.conn, f'event:{tick_eid}') is None
    assert PLAYBACK.reference(store.conn, f'event:{rate_eid}') is not None
    assert PLAYBACK.reference(store.conn, 'mirror-baseline:1') is not None

    # After 15m grace window, managed file maintenance removes the orphaned tick file.
    tick_files = list((pb_root / 'by-id').rglob('*.json'))
    for p in tick_files:
        _expire_fao_file(p)
    for _ in range(16):
        store.retention.maintain_managed_files(now)
        if not store.retention.managed_pending():
            break
    assert PLAYBACK.read(store.conn, f'event:{rate_eid}') == {'httpStatus': 200}
    assert PLAYBACK.read(store.conn, 'mirror-baseline:1') == ['vid1']
    assert len(list((pb_root / 'by-id').rglob('*.json'))) == 2


def test_2625_retires_groups_annotations_preparation_empty_shards_and_expired_phase_logs(store, tmp_path):
    db_path = Path(store._db_path)

    # groups must NOT be in retained_roots, so opening read_view never creates state.db.groups.
    roots = file_owners.retained_roots(store)
    groups_dir = db_path.with_name(db_path.name + '.groups')
    assert groups_dir not in roots
    with store.read_view():
        pass
    assert not groups_dir.exists()

    # Create retired directories and empty vs non-empty legacy shard dirs.
    annotations_dir = db_path.with_name(db_path.name + '.annotations')
    preparation_dir = db_path.with_name(db_path.name + '.preparation')
    for directory in (groups_dir, annotations_dir, preparation_dir):
        (directory / 'sub').mkdir(parents=True, exist_ok=True)
        (directory / 'sub' / 'old.json').write_bytes(b'old')

    rec_root = file_paths.root_for_database(db_path, store._evidence_key, 'recommendations')
    empty_shard = rec_root / '0a'
    nonempty_shard = rec_root / '0b'
    by_id_dir = rec_root / 'by-id'
    empty_shard.mkdir(parents=True, exist_ok=True)
    nonempty_shard.mkdir(parents=True, exist_ok=True)
    (nonempty_shard / 'keep.json').write_bytes(b'keep')
    by_id_dir.mkdir(parents=True, exist_ok=True)

    for _ in range(16):
        store.retention.maintain_managed_files(time.time())
        if not store.retention.managed_pending():
            break

    assert not groups_dir.exists()
    assert not annotations_dir.exists()
    assert not preparation_dir.exists()
    assert not empty_shard.exists()
    assert nonempty_shard.is_dir() and (nonempty_shard / 'keep.json').is_file()
    assert by_id_dir.is_dir()

    # WorkerLedger.audit() prunes expired phases-*.jsonl without waiting for a write.
    ledger_dir = tmp_path / 'worker-executions'
    ledger_dir.mkdir()
    expired_phase = ledger_dir / 'phases-2026-12-10.jsonl'
    fresh_phase = ledger_dir / 'phases-2026-12-14.jsonl'
    expired_phase.write_text('{}\n', encoding='utf-8')
    fresh_phase.write_text('', encoding='utf-8')
    ledger = WorkerLedger(ledger_dir)
    # 2026-12-14 12:00:00 UTC -> phase_retain_days=1 keeps >= 2026-12-13.
    ledger.audit(lambda: 1797249600.0)
    assert not expired_phase.exists()
    assert fresh_phase.exists()


def test_2622_group_evidence_collect_output_files_releases_active_pooled_reader(store):
    from yt_playlist.core.worker_coordinator import WorkerCoordinator

    db_path = Path(store._db_path)
    rec_root = file_paths.root_for_database(db_path, store._evidence_key, 'recommendations')
    orphan = rec_root / 'by-id' / '01' / '1.json'
    fao.write(orphan, json.dumps({'orphan': True}).encode('utf-8'))
    _expire_fao_file(orphan)

    collector = recommendation_outputs.OrphanCollector(rec_root)
    coordinator = WorkerCoordinator(store)

    def run_turn():
        store.settings.get_setting('any_setting')
        return store.group_evidence.collect_output_files(collector)

    try:
        progress = coordinator.submit(run_turn, name='retention-orphan-test').result(timeout=10)
    finally:
        coordinator.shutdown()
        assert coordinator.join(10)
    assert not progress.blocked
    assert progress.files == 1
    assert not orphan.exists()
