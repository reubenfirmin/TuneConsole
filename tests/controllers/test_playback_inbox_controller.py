from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.core import fao
from yt_playlist.core.migrations.playback_action_formats import upgrade_inbox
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


@pytest.mark.parametrize('by_capture', [True, False])
def test_finished_offers_leave_both_indexes(tmp_path, by_capture):
    queue = inbox_for_database(tmp_path / 'state.db', 'private')
    for index in range(10):
        queue.record('choice_offer', {'record': {'id': index}}, 100)
        row = queue.next()
        if by_capture:
            queue.acknowledge(row['capture_id'])
        else:
            queue.discard(row)
        assert not queue._offer_files and not queue._file_offers


def test_concurrent_cold_reader_and_new_capture_survive_old_listing(tmp_path, monkeypatch):
    database = tmp_path / 'state.db'
    inbox_for_database(database, 'first').record('choice_offer', {'record': {'id': 'old'}}, 100)
    queue = inbox_for_database(database, 'second')
    listed, resume = Event(), Event()
    names = queue.file.names

    def pause_first_listing():
        result = names()
        if not listed.is_set():
            listed.set()
            assert resume.wait(5)
        return result

    monkeypatch.setattr(queue.file, 'names', pause_first_listing)
    with ThreadPoolExecutor(1) as workers:
        pending = workers.submit(queue.get, 'old')
        try:
            assert listed.wait(5)
            assert queue.get('old') == {'id': 'old'}
            queue.record('choice_offer', {'record': {'id': 'new'}}, 101)
        finally:
            resume.set()
        assert pending.result() == {'id': 'old'}
    assert set(queue._offer_files) == {'old', 'new'}


def test_upgrade_removes_duplicate_envelopes_without_losing_events(tmp_path, monkeypatch):
    database = tmp_path / 'state.db'
    queue = inbox_for_database(database, 'private')
    capture = queue.capture('choice_offer', None, {'data': {
        'record': {'id': 'menu', 'options': [{'id': 'a'}]}, 'context': {'artifact': 'model'}}}, 100)
    row = queue.next()
    row['body'].update(opportunity=row['body']['data']['record'],
                       context=row['body']['data']['context'], artifacts=['model'], references=[])
    queue.file._publish(row)
    with monkeypatch.context() as patch:
        patch.setattr(type(queue.file), '_publish', lambda *args: (_ for _ in ()).throw(OSError('interrupted')))
        untouched = inbox_for_database(database, 'interrupted')
        assert untouched.next() == row
        with pytest.raises(OSError, match='interrupted'):
            upgrade_inbox(untouched.file)
    assert queue.next()['capture_id'] == capture
    upgrade_inbox(queue.file)
    reopened = inbox_for_database(database, 'reopened')
    saved = reopened.next()
    assert saved == {**row, 'body': {'data': row['body']['data']}}
    assert reopened.artifacts() == {'model'}
    path = next(reopened.file.records.glob('*.json'))
    assert json.loads(fao.read(path).bytes) == saved
