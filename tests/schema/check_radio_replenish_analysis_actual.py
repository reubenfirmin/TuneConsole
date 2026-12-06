"""Read the captured On Air preview evidence without changing its library."""

from contextlib import closing
from copy import deepcopy
import json
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import collection_recovery, radio_checkpoint_policy
from yt_playlist.web.radio_projection import saved_view


def test_captured_preview_lengths():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed library capture')
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        header = conn.execute('''
            SELECT s.*, p.id AS local_playlist_id
            FROM radio_sessions s
            LEFT JOIN active_playlists p ON p.playlist_scope_id=s.playlist_scope_id
            WHERE s.id=?
        ''', ('93bc847f657a41c3afe5a6d93ee39907',)).fetchone()
        assert header is not None, 'Capture must contain the reported episode'
        state = collection_recovery.read(header['recovery_filename'],
            header['recovery_digest'], header['recovery_bytes'],
            kind='radio-session', owner=header['id'])
        queue = [dict(row) for row in conn.execute('''
            SELECT q.*, r.identity_key FROM radio_queue_items q
            JOIN recordings r ON r.id=q.recording_id
            WHERE q.session_id=? ORDER BY q.position
        ''', (header['id'],))]
        radio_checkpoint_policy.project_queue(state, dict(header), queue)
        original = deepcopy(state)
        visible = saved_view(state, active=True)
        evidence.update(episode=header['id'], revision=header['revision'],
                        position=state['position'], transition=state['transition'],
                        filling=state['directions'].get('filling', False),
                        tuning=state['tuning'], queue_length=len(queue),
                        heard=[dict(key=t['key'], title=t['title'], artist=t['artist'])
                               for t in state['heard']],
                        raw_previews=[None if branch is None else
                            [dict(key=t['key'], title=t['title'], artist=t['artist'])
                             for t in branch['tracks']]
                            for branch in state['directions']['slots']],
                        visible_previews=[dict(slot=branch['slot'],
                            pending=branch['more_pending'],
                            tracks=[dict(key=t['key'], title=t['title'], artist=t['artist'])
                                    for t in branch['tracks']])
                            for branch in visible['directions']])
        assert state == original, 'Projection must not change the captured plan'
        assert conn.total_changes == 0
    report_file('radio-2174-captured-previews.json').write_text(json.dumps(evidence, indent=2))
    print(json.dumps({key: evidence[key] for key in
                     ('episode', 'revision', 'position', 'transition', 'filling',
                      'tuning', 'queue_length', 'visible_previews')}, indent=2))


def test_current_refill_on_captured_short_preview():
    from threading import RLock

    from yt_playlist.core.store import Store
    from yt_playlist.rec.radio_candidates import RadioCandidates
    from yt_playlist.rec.radio_policy import RadioPolicy
    from yt_playlist.web.radio_listening import RadioListening
    from yt_playlist.web.radio_persistence import restore
    from yt_playlist.web.radio_projection import status_view

    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed library capture')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        state, _ = store.radio_checkpoints.load()
        assert state['episode_id'] == '93bc847f657a41c3afe5a6d93ee39907'
        now = evidence['managed_library']['created_at']
        candidates = RadioCandidates(store, now, state['tuning'])
        try:
            session = restore(state, None, None, candidates)
            listening = RadioListening(store, RadioPolicy(store, lambda: now), RLock(), lambda: now)

            def lengths():
                view = status_view(session, active=True, connected=True, now=now)
                return [len(branch['tracks']) for branch in view['directions']]

            evidence['before'] = lengths()
            evidence['active_slot'] = session.directions.active
            evidence['original_filling'] = session.directions.filling
            listening.fill_tuned_streams(session, cancelled=lambda: False)
            evidence['ordinary_fill'] = lengths()
            assert evidence['ordinary_fill'] == evidence['before']
            evidence['ordinary_update_applied'] = listening.update(session, cancelled=lambda: False)
            evidence['ordinary_update'] = lengths()
            session = restore(state, None, None, candidates)
            # Diagnostic only: ask the existing method to run on this private
            # copy. No checkpoint or playback queue is saved by this check.
            session.directions.filling = True
            listening.fill_tuned_streams(session, cancelled=lambda: False)
            evidence['requested_fill'] = lengths()
            evidence['filling_after_request'] = session.directions.filling
            evidence['tracks_after_request'] = [
                [dict(title=t['title'], artist=t['artist']) for t in branch['tracks']]
                for branch in session.directions.slots if branch]
        finally:
            candidates.close()
            report_file('radio-2174-current-refill.json').write_text(json.dumps(evidence, indent=2))
        print(json.dumps(evidence, indent=2))
