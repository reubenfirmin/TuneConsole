from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.core import fao
from yt_playlist.composition.playback_inbox_composition import inbox_for_database

pytestmark = pytest.mark.usefixtures('no_database')


def test_interrupted_capture_preserves_published_records(tmp_path, monkeypatch):
    database = tmp_path / 'state.db'
    queue = inbox_for_database(database, 'private')
    first = queue.capture('player', 7, {'videoId': 'first'}, 100)
    path = next(queue.file.records.glob('*.json'))
    original = fao.read(path).bytes

    def interrupted(*args, **kwargs):
        raise OSError('interrupted publication')

    with monkeypatch.context() as patch:
        patch.setattr(fao._PreparedFile, 'publish', interrupted)
        with pytest.raises(OSError, match='interrupted publication'):
            queue.capture('player', 7, {'videoId': 'second'}, 101)
    assert fao.read(path).bytes == original
    reopened = inbox_for_database(database, 'reopened')
    assert reopened.pending() == 1 and reopened.next()['capture_id'] == first
    reopened.acknowledge(first)
    assert reopened.pending() == 0


def test_independent_queue_bindings_preserve_all_concurrent_captures(tmp_path):
    database = tmp_path / 'state.db'
    queues = [inbox_for_database(database, 'private') for _ in range(4)]

    def capture(index):
        return queues[index % len(queues)].capture('player', 7, {'videoId': str(index)}, 100 + index)

    with ThreadPoolExecutor(max_workers=4) as workers:
        expected = set(workers.map(capture, range(16)))
    assert queues[0].pending() == len(expected) == 16
    for sequence in range(1, 17):
        row = queues[0].next()
        assert row['sequence'] == sequence
        expected.remove(row['capture_id'])
        queues[1].acknowledge(row['capture_id'])
        queues[2].acknowledge(row['capture_id'])
    assert not expected and queues[3].pending() == 0


def test_single_copy_offer_lookup_references_and_restart(tmp_path):
    database = tmp_path / 'state.db'
    queue = inbox_for_database(database, 'private')
    record = {'id': 'menu', 'album_pool': 'pool', 'options': [{'id': 'a'}]}
    context = {'artifact': 'model'}
    assert queue.record('choice_offer', {'record': record, 'context': context}, 100, deduplicate=True)
    assert queue.record('choice_offer', {'record': record, 'context': context}, 101, deduplicate=True)
    assert queue.pending() == 1
    assert set(queue.next()['body']) == {'data'}
    assert queue.get('menu') == record and queue.context('menu') == context
    queue.record('choice_response', {'opportunity_id': 'menu', 'kind': 'choice'}, 102)
    reopened = inbox_for_database(database, 'reopened')
    assert reopened.artifacts() == {'pool', 'model'}
    assert reopened.opportunities() == {'menu'}
    assert reopened.get('menu') == record
    reopened.get('menu')['options'].clear()
    assert queue.get('menu')['options'] == [{'id': 'a'}]


def test_upgrade_removes_duplicate_envelopes_without_losing_events(tmp_path, monkeypatch):
    database = tmp_path / 'state.db'
    queue = inbox_for_database(database, 'private')
    capture = queue.capture('choice_offer', None, {'data': {
        'record': {'id': 'menu', 'options': [{'id': 'a'}]}, 'context': {'artifact': 'model'}}}, 100)
    row = queue.next()
    row['body'].update(opportunity=row['body']['data']['record'],
                       context=row['body']['data']['context'], artifacts=['model'], references=[])
    queue.file._publish(row)
    fao.delete(queue.file.version)
    with monkeypatch.context() as patch:
        patch.setattr(type(queue.file), '_publish', lambda *args: (_ for _ in ()).throw(OSError('interrupted')))
        with pytest.raises(OSError, match='interrupted'):
            inbox_for_database(database, 'interrupted')
    assert queue.next()['capture_id'] == capture
    reopened = inbox_for_database(database, 'reopened')
    saved = reopened.next()
    assert saved == {**row, 'body': {'data': row['body']['data']}}
    assert reopened.artifacts() == {'model'}
    path = next(reopened.file.records.glob('*.json'))
    assert json.loads(fao.read(path).bytes) == saved
