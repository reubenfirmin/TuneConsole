"""Stream choices edit the app queue without a provider playback handshake."""
from copy import deepcopy
import json

import pytest

from tests.test_radio_queue_rotation import (
    _rotate, _saved, _settled, _start, queue_radio, rotation_library, silent_extension,  # noqa: F401
)
from tests.test_radio_one_way_launch import _wait_for
from yt_playlist.web import radio_persistence


def playing(h):
    _start(h)
    _rotate(h, 0)
    _settled(h, position=0)
    return h.radio.session


def heard_recordings(session):
    # Background work can fill in artist and music metadata on the same played track.
    return [(track['recording_id'], track['key'], track['video_id']) for track in session.heard]


def select(h, slot, index=None):
    s = h.radio.session
    branch = s.directions.slots[slot]
    body = {'proposal_id': branch['id'], 'menu_id': s.directions.menu_id}
    if index is not None:
        body['recording_key'] = branch['tracks'][index]['key']
    response = h.client.post('/radio/select', json=body)
    assert response.status_code == 200
    return response.json()


def prepared(h, position, slot):
    # Song selection returns the occurrence to the shared player. Its next
    # explicit Play owns a new dispatch intent; this backend check exercises
    # saved queue/stream work without pretending that selection played audio.
    def ready():
        s = h.radio.session
        if (s.position != position or s.directions.active != slot or h.radio.queue.filling(s)
                or s.directions_worker_active or s.directions.pending
                or len(s.directions.slots) != 4
                or not all(branch and len(branch['tracks']) == 6 for branch in s.directions.slots)):
            return False
        saved = [entry['identity_key'] for entry in _saved(h)['entries']]
        return len(saved) == position + 3 and saved == [track['key'] for track in s.tracks]
    _wait_for(ready, 'Selected source did not replenish its saved queue and streams')


@pytest.mark.parametrize('slot,index', [(0, 0), (0, 2), (1, 1), (3, 5)])
def test_song_choice_returns_saved_occurrence_and_rotation_refills_its_stream(queue_radio, slot, index):
    h = queue_radio
    s = playing(h)
    branch = deepcopy(s.directions.slots[slot])
    target = branch['tracks'][index]
    skipped = {track['key'] for track in branch['tracks'][:index]}
    history = heard_recordings(s)
    assert len(history) == 1
    before = deepcopy(_saved(h)['entries'][0])

    result = select(h, slot, index)
    assert result['ok'], result
    entry, = result['entries']
    assert entry['recordingKey'] == target['key']
    assert entry['radio']['episode_id'] == s.episode_id
    saved = _saved(h)
    occurrence = next(row for row in saved['entries'] if row['id'] == entry['occurrenceId'])
    assert occurrence['identity_key'] == target['key']
    assert saved['entries'][0] == before
    assert heard_recordings(s) == history
    assert s.position == 0, 'Selecting an entry cannot manufacture a playing-slot rotation'
    assert s.directions.active == slot and s.directions.slots[slot]['id'] == branch['id']

    position = next(i for i, row in enumerate(saved['entries']) if row['id'] == entry['occurrenceId'])
    _rotate(h, position)
    prepared(h, position, slot)
    assert heard_recordings(s) == history + [(target['recording_id'], target['key'], target['video_id'])]
    assert s.directions.slots[slot]['id'] == branch['id']
    future = s.directions.slots[slot]['tracks']
    assert len(future) == 6
    assert not skipped.intersection(track['key'] for track in future)
    assert [track['key'] for track in future[:2]] == [
        row['identity_key'] for row in _saved(h)['entries'][position + 1:position + 3]]
    assert h.bridge.now_playing is None


@pytest.mark.parametrize('slot', [0, 1, 3])
def test_heading_choice_saves_visible_head_next_without_changing_current_slot(queue_radio, slot):
    h = queue_radio
    s = playing(h)
    branch = deepcopy(s.directions.slots[slot])
    current = deepcopy(_saved(h)['entries'][0])
    history = heard_recordings(s)
    result = select(h, slot)
    assert result['ok'] and not result.get('entries')
    prepared(h, 0, slot)
    saved = _saved(h)['entries']
    assert saved[0] == current
    assert saved[1]['identity_key'] == branch['tracks'][0]['key']
    assert s.position == 0 and heard_recordings(s) == history
    assert s.directions.active == slot
    assert not any(frame.get('type') == 'navigate' for frame in h.frames)


@pytest.mark.parametrize('fault', ['disconnected', 'provider-write'])
def test_choice_commits_without_extension_or_provider_completion(queue_radio, monkeypatch, fault):
    h = queue_radio
    s = playing(h)
    target = s.directions.slots[1]['tracks'][2]['key']
    if fault == 'disconnected':
        h.bridge.disconnect()
    else:
        provider = next(iter(h.radio.ctx.client_provider().values()))
        monkeypatch.setattr(provider, 'add_playlist_items', lambda *a, **kw: {'status': 'STATUS_FAILED'})
    result = select(h, 1, 2)
    assert result['ok'] and result['entries'][0]['recordingKey'] == target
    assert any(row['identity_key'] == target for row in _saved(h)['entries'])
    assert s.position == 0 and h.bridge.now_playing is None


def test_checkpoint_restores_selected_queue_without_replaying_song_choice(queue_radio):
    h = queue_radio
    s = playing(h)
    selected = select(h, 2, 3)
    assert selected['ok']
    # Queue readiness must remain observable while other app work is outstanding.
    release = h.radio.work.admit('unrelated activity')
    try:
        prepared(h, 0, 2)
    finally:
        release()
    before = deepcopy(h.frames)
    saved = radio_persistence.encode(s)
    restored = radio_persistence.restore(json.loads(saved), s.candidates)
    assert restored.local_id == s.local_id and restored.position == s.position
    assert [track['key'] for track in restored.tracks] == [track['key'] for track in s.tracks]
    assert restored.directions.active == 2
    assert not getattr(restored, 'requested_direction', None)
    assert h.frames == before


@pytest.mark.parametrize('body', [
    {'proposal_id': 'old', 'menu_id': 'old', 'recording_key': 'outside|artist'},
    {'proposal_id': '', 'menu_id': '', 'recording_key': ''},
])
def test_stale_or_invalid_song_choice_leaves_saved_queue_unchanged(queue_radio, body):
    h = queue_radio
    playing(h)
    before = deepcopy(_saved(h))
    result = h.client.post('/radio/select', json=body)
    assert result.status_code == 422 or not result.json().get('ok')
    assert _saved(h) == before


def test_outside_song_cannot_be_substituted_for_selected_stream(queue_radio):
    h = queue_radio
    s = playing(h)
    branch = s.directions.slots[1]
    outside = next(track['key'] for track in h.pool
                   if track['key'] not in {t['key'] for t in branch['tracks']})
    before = deepcopy(_saved(h))
    result = h.client.post('/radio/select', json={
        'proposal_id': branch['id'], 'menu_id': s.directions.menu_id,
        'recording_key': outside}).json()
    assert not result['ok'] and result['stale']
    assert _saved(h) == before


def test_stopped_session_ignores_late_stream_choice(queue_radio):
    h = queue_radio
    s = playing(h)
    branch = s.directions.slots[1]
    body = {'proposal_id': branch['id'], 'menu_id': s.directions.menu_id,
            'recording_key': branch['tracks'][1]['key']}
    assert h.client.post('/radio/stop', json={'episode_id': s.episode_id}).json()['ok']
    _wait_for(lambda: s.stopped_by_user, 'Stop did not cancel the selected episode')
    before = deepcopy(_saved(h))
    assert not h.client.post('/radio/select', json=body).json()['ok']
    assert _saved(h) == before


def test_switching_streams_discards_old_queued_tail_even_when_target_overlaps(queue_radio):
    h = queue_radio
    s = playing(h)
    # Parallel active/alternative planning can produce opposite ordering with distinct
    # heads: active queued [seed, target, skipped] while another slot offers [skipped, target, ...].
    target, skipped = s.tracks[1], s.tracks[2]
    slot = (s.directions.active + 1) % 4
    branch = s.directions.slots[slot]
    tail = [track for track in branch['tracks'] if track['key'] not in {skipped['key'], target['key']}]
    branch['tracks'] = [skipped, target, *tail[:4]]

    result = select(h, slot, 1)
    assert result['ok'], result
    entry, = result['entries']
    assert entry['recordingKey'] == target['key']
    saved = _saved(h)['entries']
    assert [row['identity_key'] for row in saved[:2]] == [s.tracks[0]['key'], target['key']]
    assert skipped['key'] not in {row['identity_key'] for row in saved}
    assert skipped['key'] in s.directions.continuation_excluded

    _rotate(h, 1)
    prepared(h, 1, slot)
    future = s.directions.slots[slot]['tracks']
    assert len(future) == 6
    assert skipped['key'] not in {track['key'] for track in future}
    assert skipped['key'] not in {row['identity_key'] for row in _saved(h)['entries'][2:]}
