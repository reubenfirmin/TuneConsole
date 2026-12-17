"""Exact duplicate cleanup and Merge agree on the saved recordings."""
import json
from pathlib import Path

import pytest

from tests.conftest import FakeClient, _track
from tests.test_cleanup_routes import keep_form
from tests.web_support import _client
from yt_playlist.core import fao


def _casa_blanca(store, *, alternate_upload=False, repeats=(None, None)):
    account = store.accounts.upsert_account('Main', None, True)
    shared = [_track(f's{i}', f'Shared {i}', 'Artist') for i in range(9)]
    tracks = shared + [_track('original', 'L&G Psychedelic', 'Almunia', 377)]
    other = shared + [_track('alternate', 'L&G Psychedelic', 'Almunia', 377)] if alternate_upload else tracks
    sources = {t['videoId']: store.playlists.observe_video(t) for t in tracks}
    if alternate_upload:
        store.playlists.observe_video(other[-1])
        recording = store.tracks.catalog_subject(sources['original'])['recording_id']
        store.tracks.associate_youtube_item('alternate', recording, source='test',
            evidence={'basis': 'test'}, now=1.0, same_recording=True)
        sources.update(store.tracks.track_ids_for_videos(['alternate']))
    client = FakeClient(tracks={
        remote: items + ([dict(items[index], setVideoId='repeat')] if index is not None else [])
        for remote, items, index in zip(('KEEP', 'COPY'), (tracks, other), repeats)
    })
    ids = [store.playlists.publish_playlist_snapshot(
        account, name, 'Casa Blanca', [sources[t['videoId']] for t in items], 1,
        expected_revision=0, remote_items=[{'video_id': t['videoId'], 'handle': t.get('setVideoId')} for t in items])
        for name, items in client._tracks.items()]
    return _client(store, lambda: {account: client}), client, ids


def test_keep_one_accepts_two_confirmed_uploads_of_one_recording(store, monkeypatch, tmp_path):
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    web, client, (keep, copy) = _casa_blanca(store, alternate_upload=True)
    page = web.get('/cleanup').text
    assert '2 identical copies' in page
    before = store.playlists.get_playlist_track_ids(keep)
    response = web.post('/dupe/keep-one', data=keep_form(page, keep))
    assert response.headers['hx-refresh'] == 'true'
    assert client.deleted == ['COPY']
    assert store.playlists.get_playlist(copy) is None
    assert store.playlists.get_playlist_track_ids(keep) == before
    assert store.actions.get_actions()[0].status == 'executed'


@pytest.mark.parametrize('changed', ['KEEP', 'COPY'])
def test_fresh_recording_difference_preserves_both_and_moves_to_merge(store, changed):
    web, client, (keep, copy) = _casa_blanca(store)
    assert '2 identical copies' in web.get('/cleanup').text
    client._tracks[changed] = client._tracks[changed][:-1] + [
        _track('short', 'L&G Psychedlic', 'Almunia', 354)]
    cleanup = web.get('/cleanup').text
    assert client.deleted == [] and not store.actions.get_actions()
    assert 'Keep this one' not in cleanup
    assert f'/merge?ids={keep},{copy}&amp;return=/cleanup%23near' in cleanup
    editor = web.get(f'/merge?ids={keep},{copy}').text
    assert '5:54' in editor and '6:17' in editor and '11 / 11' in editor
    assert 'L&amp;G Psychedlic' in editor and 'L&amp;G Psychedelic' in editor


def test_playback_substitute_does_not_hide_a_different_saved_recording(store):
    web, client, (keep, copy) = _casa_blanca(store)
    client._tracks['COPY'] = client._tracks['COPY'][:-1] + [
        {**_track('original', 'Alternate take', 'Almunia', 354), 'playlistVideoId': 'other-take'}]
    assert 'Keep this one' not in web.get('/cleanup').text
    assert client.deleted == []
    assert 'Alternate take' in web.get(f'/merge?ids={keep},{copy}').text


def test_playlist_edited_during_remote_read_is_neither_deleted_nor_overwritten(store, monkeypatch):
    web, client, (keep, copy) = _casa_blanca(store)
    get_playlist = client.get_playlist

    def edit_while_reading(playlistId, limit=None):
        if playlistId == 'KEEP':
            web.app.state.ctx.work.command(store.playlists.append_video_tracks, copy,
                                           [_track('extra', 'Local addition', 'Artist')])
        return get_playlist(playlistId, limit)

    monkeypatch.setattr(client, 'get_playlist', edit_while_reading)
    assert 'Keep this one' not in web.get('/cleanup').text
    assert client.deleted == [] and not store.actions.get_actions()
    assert 'Local addition' in web.get(f'/merge?ids={keep},{copy}').text


def test_saved_recording_difference_overrides_matching_upload_in_cleanup_and_merge(store):
    web, client, (keep, copy) = _casa_blanca(store)
    replacement = store.tracks.upsert_track('another', 'Another recording', 'Other', None, 243, 1)
    recording = store.tracks.catalog_subject(replacement)['recording_id']
    entries = store.playlists.device_playlist(copy)['entries']
    entries[-1]['recording_id'] = recording
    store.playlists.replace_device_playlist(copy, [
        (e['id'], e['track_source_id'], e['recording_id'], e['recording_reference']) for e in entries])
    # A row refreshed on its own must stay on the same song as the full page.
    row = store.charts.playlist_tracks_detail(copy)[-1]
    assert row['recording_id'] == recording and row['title'] == 'Another recording'
    assert row['occurrence_id'] == entries[-1]['id']
    assert store.charts.playlist_track_detail(copy, row['video_id']) == (len(entries), row)
    assert store.charts.playlist_track_cells(copy)[-1]['identity_key'] == row['identity_key']
    cleanup = web.get('/cleanup').text
    assert 'Keep this one' not in cleanup
    assert f'/merge?ids={keep},{copy}&amp;return=/cleanup%23near' in cleanup
    assert 'Another recording' in web.get(f'/merge?ids={keep},{copy}').text
    web.post('/dupe/keep-one', data={'keep': keep})
    assert client.deleted == []


@pytest.mark.parametrize('difference', ['repeat', 'different-repeat', 'order', 'empty', 'incomplete'])
def test_keep_is_only_offered_for_confirmed_identical_sequences(store, monkeypatch, difference):
    web, client, (keep, copy) = _casa_blanca(store)
    tracks = client._tracks['KEEP']
    if difference == 'empty':
        client._tracks['COPY'] = []
    elif difference == 'order':
        client._tracks['COPY'] = list(reversed(tracks))
    elif difference == 'incomplete':
        original = client.get_playlist
        def incomplete(playlistId, limit=None):
            detail = original(playlistId, limit)
            if playlistId == 'COPY':
                detail['trackCount'] += 1
            return detail
        monkeypatch.setattr(client, 'get_playlist', incomplete)
    else:
        client._tracks['COPY'] = tracks + [dict(tracks[0], setVideoId='repeat')]
        if difference == 'different-repeat':
            client._tracks['KEEP'] = tracks + [dict(tracks[1], setVideoId='different')]
    page = web.get('/cleanup').text
    assert 'Keep this one' not in page and 'identical copies' not in page
    if difference == 'empty':
        assert 'id="empty"' in page
        assert not store.playlists.get_playlist_track_ids(copy)
    else:
        assert f'/merge?ids={keep},{copy}&amp;return=/cleanup%23near' in page
        if difference == 'incomplete':
            assert len(store.playlists.get_playlist_track_ids(copy)) == 10
        if difference in ('repeat', 'different-repeat'):
            assert '11 songs' in page and 'data-shared="10"' in page
    assert not client.deleted and not store.actions.get_actions()


def test_keep_uses_presented_group_and_backs_up_later_edits(store, monkeypatch, tmp_path):
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    web, client, (keep, copy) = _casa_blanca(store)
    original, reads = client.get_playlist, []

    def observed(playlistId, limit=None):
        reads.append(playlistId)
        return original(playlistId, limit)

    monkeypatch.setattr(client, 'get_playlist', observed)
    form = keep_form(web.get('/cleanup').text, keep)
    assert sorted(reads) == ['COPY', 'KEEP']
    reads.clear()
    account = store.playlists.get_playlist(keep).account_id
    later = store.playlists.upsert_playlist(account, 'LATER', 'Another copy', 10, 'h', 1)
    store.playlists.set_playlist_tracks(later, store.playlists.get_playlist_track_ids(keep))
    client._tracks['LATER'] = client._tracks['KEEP']
    client._tracks['COPY'] = client._tracks['COPY'] + [dict(client._tracks['COPY'][0], setVideoId='late')]
    web.post('/dupe/keep-one', data={**form, 'copies': json.dumps(['KEEP', 'LATER'])})
    assert not client.deleted and not store.actions.get_actions()
    response = web.post('/dupe/keep-one', data=form)
    assert response.headers['hx-refresh'] == 'true'
    assert client.deleted == ['COPY'] and set(reads) == {'COPY'}
    assert store.playlists.get_playlist(later) and store.playlists.get_playlist(keep)
    action, = store.actions.get_actions()
    deletion, = json.loads(action.undo_json)['deletions']
    backup = json.loads(fao.read(Path(deletion['backup'])).bytes)
    assert len(backup['tracks']) == 11 and backup['tracks'][-1]['set_video_id'] == 'late'


@pytest.mark.parametrize('repeats', [(None, 0), (0, 1), (0, 0)])
def test_existing_repeated_plays_count_in_the_organizer(store, repeats):
    web, client, (keep, copy) = _casa_blanca(store, repeats=repeats)
    page = web.get('/cleanup').text
    if repeats == (0, 0):
        assert '2 identical copies' in page and '11 tracks' in page
        assert page.count('Keep this one') == 2
    else:
        assert 'Keep this one' not in page and 'identical copies' not in page
        assert 'data-shared="10"' in page and '11 songs' in page
        assert f'/merge?ids={keep},{copy}&amp;return=/cleanup%23near' in page
    assert not client.deleted


def test_matching_remote_repeats_are_exact_on_first_display(store):
    web, client, _ = _casa_blanca(store)
    for remote, tracks in client._tracks.items():
        client._tracks[remote] = tracks + [dict(tracks[0], setVideoId='repeat-' + remote)]
    page = web.get('/cleanup').text
    assert '2 identical copies' in page and '11 tracks' in page
    assert page.count('Keep this one') == 2 and not client.deleted
