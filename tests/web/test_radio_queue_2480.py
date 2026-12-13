"""Exercise saved queue publication independently of launch and player I/O."""
from threading import Lock, RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from yt_playlist.web.radio_queue import RadioQueue
from yt_playlist.web.radio_state import Session


@pytest.mark.parametrize('change', ['none', 'stop', 'replace', 'retune', 'switch', 'edit'])
def test_queue_rechecks_ownership_after_each_pick(change):
    songs = [dict(key=str(i), recording_id=i, video_id=None if i == 2 else f'video-{i}')
             for i in range(1, 5)]
    model = SimpleNamespace(version_policy=lambda: {})
    session = Session(model, 'On Air', local_id=7, tracks=songs[:1], heard=songs[:1], position=0)
    owner = session
    operation = Lock()
    saved, views, deliveries = [], [], []

    def pick(view):
        nonlocal owner
        assert not operation.locked()
        views.append([track['key'] for track in view.selected])
        if len(views) == 2:
            if change == 'stop':
                session.request_stop()
            elif change == 'replace':
                owner = Session(model, 'Another start')
            elif change == 'retune':
                session.candidates = object()
            elif change == 'switch':
                session.directions = SimpleNamespace(active=1, pending={}, slots=[None, {'id': 'new'}])
            elif change == 'edit':
                session.tracks[-1] = songs[-1]
        return songs[len(views)]

    def append(playlist_id, selection, **kwargs):
        assert operation.locked() and playlist_id == 7
        saved.append(selection.track_id)
        return {'added': True}

    listening = SimpleNamespace(lock=RLock(), policy=SimpleNamespace(next_track=pick),
                                direction_requests=lambda *args, **kwargs: ())
    recordings = SimpleNamespace(music=lambda: SimpleNamespace(add_recording=append))
    queue = RadioQueue(SimpleNamespace(accepting=True), listening, recordings, operation,
                       current=lambda s: s is owner, persist=Mock(), notify=Mock(),
                       deliver=lambda s: deliveries.append([t['key'] for t in s.tracks]))
    queue.fill_forward(session, 0)
    assert views == [['1'], ['1', '2']]
    assert saved == ([2, 3] if change == 'none' else [2])
    assert session.heard == songs[:1]
    if change in ('stop', 'replace'):
        assert deliveries == []
    else:
        assert deliveries == [[t['key'] for t in session.tracks]]


def test_repeated_refill_requests_coalesce_and_cancel_with_their_session():
    work = Mock(accepting=True)
    listening = SimpleNamespace(lock=RLock(), policy=Mock())
    queue = RadioQueue(work, listening, Mock(), Lock(), current=lambda s: True,
                       persist=Mock(), notify=Mock(), deliver=Mock())
    session = Session(None, 'On Air')
    for _ in range(3):
        queue.schedule_fill(session)
    work.schedule.assert_called_once()
    assert queue.filling(session)
    session.request_stop()
    queue.cancel(session)
    work.schedule.call_args.args[1]()
    assert not queue.filling(session)
    work.schedule.assert_called_once()
    listening.policy.next_track.assert_not_called()
    queue.deliver.assert_not_called()
