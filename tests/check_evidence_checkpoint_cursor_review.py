"""Distinguish a saved blank cursor from a stalled checkpoint scan."""
import json

from tests.rec.test_evidence_storage_finalization import workers
from yt_playlist.rec import choice_evidence, choice_retention


def test_checkpointed_prefix_advances_between_worker_turns_with_blank_saved_cursor(
        file_backed_store, record_property):
    store = file_backed_store
    ledger = store.rec_ledger.evidence()
    context = ledger.artifact({'at': 1})
    for index in range(choice_retention.BATCH * 2 + 1):
        identity = f'cursor-review-{index:03}'
        ledger.put('opportunity', identity, {
            'schema': 1, 'id': identity, 'format': 'radio', 'at': 1,
            'observed_at': 1, 'episode_id': identity, 'context': context,
            'options': [{'id': 'quiet'}],
        })

    with workers(store) as work:
        initial = work.start_worker(choice_evidence.maintain_storage,
            args=(store, 100), worker='evidence_storage').result(20)
        assert not initial.get('deferred')
        checkpoint = ledger.get('checkpoint', context)
        assert checkpoint is not None
        expected = {row['id'] for row in ledger.records('opportunity')}
        assert len(expected) == choice_retention.BATCH * 2 + 1

        # A later pass starts at the ordinary persisted inventory boundary.
        # Pending capture yields after each real checkpoint prefix, as in the
        # production dispatcher; no scan or publication method is replaced.
        turns = []
        for _ in range(3):
            result = work.start_worker(choice_evidence.maintain_storage,
                args=(store, 101), kwargs={'should_yield': lambda: True},
                worker='evidence_storage').result(20)
            scan = getattr(store, '_choice_retention_scan', None)
            turns.append({
                'result': result,
                'saved': store.evidence_files.maintenance_state(),
                'next_path': str(scan.path) if scan and scan.path else None,
                'next_stem': scan.path.stem if scan and scan.path else None,
            })
        record_property('checkpoint_cursor_turns', json.dumps(turns))
        record_property('checkpoint_context', context)

        assert all(turn['result'].get('deferred') for turn in turns)
        assert all(turn['saved']['checkpoint_after'] == '' for turn in turns)
        assert [turn['saved']['phase'] for turn in turns] == [
            'checkpoint', 'checkpoint', 'retention',
        ]
        assert turns[0]['next_path'] and turns[1]['next_path']
        assert turns[0]['next_stem'] < turns[1]['next_stem']
        assert turns[2]['next_path'] is None
        assert ledger.get('checkpoint', context) == checkpoint
        assert {row['id'] for row in ledger.records('opportunity')} == expected

        completed = work.start_worker(choice_evidence.maintain_storage,
            args=(store, 101), worker='evidence_storage').result(20)
        assert not completed.get('deferred')
        assert not store.evidence_files.maintenance_state()['pending']
