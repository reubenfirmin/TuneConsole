"""Exercise overlapping feedback and withdrawal through the normal HTTP entry."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import threading
import uuid

from fastapi.testclient import TestClient
import pytest

from tests.core.test_collection_owner_writes import seed_feedback_writers
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.store import Store
from yt_playlist.rec import album_feedback, group_roots
from yt_playlist.repos import album_feedback_storage, album_feedback_outbox
from yt_playlist.web.app import create_app


def test_http_feedback_can_commit_while_another_capture_owns_the_retirement_fence(tmp_path, monkeypatch):
    store = Store(tmp_path / 'feedback.db')
    store.init_schema()
    seed_feedback_writers(store)
    other = Store(store._db_path)
    other._bind_repositories()
    clock = [4]
    client = TestClient(create_app(other, lambda: {}, now_fn=lambda: clock[0], background_work=False),
                        base_url='http://127.0.0.1')
    held, release = threading.Event(), threading.Event()
    transaction = store.album_feedback.repository.transaction

    @contextmanager
    def hold_before_sql():
        held.set()
        assert release.wait(10), 'Independent HTTP action did not release the first capture'
        with transaction():
            yield

    try:
        with group_roots.admission(store), ThreadPoolExecutor(max_workers=1) as worker:
            with monkeypatch.context() as controlled:
                controlled.setattr(store.album_feedback.repository, 'transaction', hold_before_sql)
                first = worker.submit(album_feedback.set_feedback, store,
                                      'first-release', 'more', 3, 'first-release')
                try:
                    assert held.wait(5)
                    reply = client.post('/album/feedback', data={
                        'browse_id': 'second-release', 'kind': 'known', 'opportunity_id': 'second-release'})
                    assert reply.status_code == 204, reply.text
                    assert not first.done(), 'Overlap was not exercised'
                    assert album_feedback_storage.original(other.conn)['second-release']['kind'] == 'known'
                    # Releasing the second shared capture must not drop the
                    # still-running first capture's exclusion of retirement.
                    with pytest.raises(WorkBudgetExceeded), other.album_feedback.protection():
                        pytest.fail('Retirement entered while the first capture remained in flight')
                finally:
                    release.set()
                first.result(timeout=5)
            originals = album_feedback_storage.original(other.conn)
            pending = [dict(row) for row in album_feedback_outbox.pending(other.conn)]
            assert {row['opportunity_id'] for row in pending} == {'first-release', 'second-release'}
        album_feedback.drain(other)
        album_feedback.drain(other)  # The existing cursor can wrap after reordered captures.
        responses = {row['id']: row for row in other.rec_ledger.evidence().records('response')}
        for browse, kind, at in [('first-release', 'more', 3), ('second-release', 'known', 4)]:
            response = responses[originals[browse]['action_id']]
            assert (response['opportunity_id'], response['option_id'], response['observed_at'],
                    response['details']) == (browse, browse, at, {'kind': kind})
        clock[0] = 5
        cleared = client.post('/album/feedback', data={'browse_id': 'first-release', 'kind': 'clear'})
        assert cleared.status_code == 204, cleared.text
        remaining = album_feedback_storage.original(other.conn)
        assert 'first-release' not in remaining
        assert remaining['second-release'] == originals['second-release']
        published = {row['id']: row for row in other.rec_ledger.evidence().records('response')}
        original_action = originals['first-release']['action_id']
        withdrawal = uuid.uuid5(uuid.NAMESPACE_URL, 'album-feedback-withdrawal:' + original_action).hex
        assert published[original_action] == responses[original_action]
        assert published[withdrawal]['details'] == {'action_id': original_action}
        assert published[withdrawal]['observed_at'] == 5
        assert not album_feedback_outbox.pending(other.conn)
        Path('/tmp/tuneconsole-root-review-2043-http-20261204.json').write_text(json.dumps({
            'capture_http_status': reply.status_code, 'clear_http_status': cleared.status_code,
            'overlap_and_retirement_exclusion_observed': True,
            'originals': originals, 'captured_intents': pending,
            'published_responses': published, 'remaining_judgments': remaining,
            'limits': 'Private file-backed stores; controlled overlap, normal HTTP actions, no provider/audio.'
        }, indent=2))
    finally:
        release.set()
        client.close()
        other.conn.close()
        store.conn.close()
