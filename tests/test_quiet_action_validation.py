"""Provider ValueError/JSONDecodeError must never become human validation UI."""
import json
import pytest
from fastapi.testclient import TestClient

from tests.quiet_validation_support import DIAGNOSTIC, prepare_quiet_actions
from tests.test_song_actions import SONG
from tests.test_playlist_mirroring import MirrorClient, settle_mirror
from yt_playlist.library import rating_actions


def _check_unknown_mirror_creation(case, playlist, monkeypatch, kind, after, caplog):
    """Run one real mirror worker turn with a lost/invalid create acknowledgement."""
    from yt_playlist.web.background_jobs import BackgroundJobs

    store, mirror = case['store'], MirrorClient()
    case['clients'][case['main_id']] = mirror
    create = mirror.create_playlist
    calls = []

    def fail_create(*args, **kwargs):
        calls.append('create_playlist')
        if after:
            create(*args, **kwargs)
        if kind == 'json':
            raise json.JSONDecodeError(DIAGNOSTIC, '<html>unavailable</html>', 0)
        raise ValueError(DIAGNOSTIC)

    # Keep the actual worker, journal and mirror algorithm. Restrict this turn
    # to the playlist under test instead of grooming the unrelated fixtures.
    with monkeypatch.context() as fault:
        fault.setattr(mirror, 'create_playlist', fail_create)
        fault.setattr(store.playlists.repository, 'mirror_batch', lambda *_, **__: [playlist])
        ctx = case['app'].state.ctx
        # Scheduled turns log provider faults and leave their durable unknown
        # result for reconciliation. Calling a turn directly exposes its Future.
        with pytest.raises(ValueError, match=DIAGNOSTIC):
            ctx.work.run_worker('playlist_mirror', BackgroundJobs(ctx)._mirror)
    assert DIAGNOSTIC in caplog.text
    assert calls == ['create_playlist']
    assert mirror.creations == int(after) and mirror.writes == 0
    assert store.playlists.device_playlist(playlist)['entries']
    assert store.playlists.playback_plan(playlist)['kind'] == 'local'
    assert case['http'].get(f'/playlist/{playlist}').status_code == 200
    assert calls == ['create_playlist'] and mirror.creations == int(after)
    # A marked playlist can be adopted after a lost response. An unobserved
    # outcome remains pending; absence of a result does not authorize replay.
    assert settle_mirror(store.playlists, playlist, case['clients']) == ('confirmed' if after else 'pending_create')
    assert mirror.creations == int(after)
    if after:
        assert len(mirror.playlists) == 1
        assert len(mirror.playlists['PL_MIRROR_1']['tracks']) == store.playlists.get_playlist(playlist).track_count


@pytest.fixture
def quiet_actions(store, monkeypatch):
    data = prepare_quiet_actions(store, monkeypatch)
    with TestClient(data['app'], base_url='http://127.0.0.1') as http:
        yield {**data, 'http': http}


@pytest.mark.parametrize('kind,after', [('value', False), ('json', True)])
def test_rating_provider_error_keeps_the_local_rating_and_retries_delivery_quietly(quiet_actions, monkeypatch, kind, after, caplog):
    case, provider, store = quiet_actions, quiet_actions['main'], quiet_actions['store']
    monkeypatch.setattr(case['app'].state.ctx, '_deliver_ratings', lambda: None)
    provider.fault, provider.kind, provider.after = 'rate_song', kind, after
    recording = store.tracks.recording_for_source('owned-song')
    response = case['http'].post(f'/track/recording/{recording}/rating', data={'status': 'LIKE'})
    # The click is saved locally and answered without waiting for the provider.
    assert response.status_code == 200 and response.json()['status'] == 'LIKE'
    assert DIAGNOSTIC not in response.text
    assert store.tracks.item_rating(case['main_id'], 'owned-song')['status'] == 'LIKE'
    assert provider.calls == []
    # A delivery turn logs the provider fault and retains the rating for the next turn.
    assert rating_actions.deliver(store, case['clients']) == 0
    assert DIAGNOSTIC in caplog.text
    attempted = len(provider.calls)
    assert attempted and set(provider.calls) == {'rate_song'}
    assert bool(provider.rated) == after
    assert store.tracks.item_rating(case['main_id'], 'owned-song')['status'] == 'LIKE'
    assert case['http'].get(f"/playlist/{case['source']}").status_code == 200
    assert len(provider.calls) == attempted
    provider.fault = None
    assert rating_actions.deliver(store, case['clients']) == 1
    delivered = len(provider.calls)
    assert delivered > attempted
    assert rating_actions.deliver(store, case['clients']) == 0
    assert len(provider.calls) == delivered


@pytest.mark.parametrize('operation,boundary,kind,after', [
    ('save-album', 'get_album', 'json', False),
    ('save-album', 'rate_playlist', 'value', False),
    ('save-album', 'rate_playlist', 'json', True),
    ('unsave-album', 'get_album', 'value', False),
    ('unsave-album', 'rate_playlist', 'json', False),
    ('unsave-album', 'rate_playlist', 'value', True),
])
def test_album_provider_errors_keep_membership_and_do_not_replay(
        quiet_actions, kind, operation, boundary, after, caplog):
    case, provider = quiet_actions, quiet_actions['main']
    store = case['store']
    if operation == 'unsave-album':
        store.collection.add_saved_album({'browse': 'MPRE_new', 'title': 'New Album'}, account_id=case['main_id'])
        provider.saved.add('QUIET-AUDIO')
    before = store.collection.saved_album_owners('MPRE_new')
    provider.fault, provider.kind, provider.after = boundary, kind, after
    response = case['http'].post('/collection/' + operation,
        data={'browse_id': 'MPRE_new', 'identity_id': case['main_id']})
    assert response.status_code == 202 and response.json() == {'outcome': 'pending'}
    assert 'hx-refresh' not in response.headers and DIAGNOSTIC not in response.text
    assert DIAGNOSTIC in caplog.text
    assert store.collection.saved_album_owners('MPRE_new') == before
    calls = ['get_album'] + (['rate_playlist'] if boundary == 'rate_playlist' else [])
    assert provider.calls == calls
    assert provider.album_ratings == ([('QUIET-AUDIO', 'LIKE' if operation == 'save-album' else 'INDIFFERENT')]
                                      if boundary == 'rate_playlist' and after else [])
    assert case['http'].get('/albums').status_code == 200
    assert provider.calls == calls
    provider.fault = None
    response = case['http'].get('/collection/album-state', params={
        'browse_id': 'MPRE_new', 'identity_id': case['main_id'], 'saved': operation == 'save-album'})
    assert response.status_code == 200 and response.json()['outcome'] == ('confirmed' if after else 'pending')
    assert 'hx-refresh' not in response.headers
    assert provider.calls == calls + ['get_album']
    expected_saved = (operation == 'save-album') if after else (operation != 'save-album')
    assert ('MPRE_new' in store.collection.saved_album_ids()) is expected_saved
    assert ('QUIET-AUDIO' in provider.saved) is expected_saved


@pytest.mark.parametrize('kind,after', [('value', False), ('json', True)])
def test_create_error_preserves_local_save_and_unknown_mirror_without_replay(
        quiet_actions, monkeypatch, kind, after, caplog):
    case, provider = quiet_actions, quiet_actions['main']
    before = case['store'].playlists.get_playlists()
    actions = case['store'].actions.get_actions()
    provider.fault, provider.kind, provider.after = 'create_playlist', kind, after
    response = case['http'].post('/songs/create-playlist', json={'name': 'Keep this draft', 'song': SONG})
    assert response.status_code == 200
    assert DIAGNOSTIC not in response.text
    playlist = int(response.json()['url'].rsplit('/', 1)[1])
    assert {row.id for row in case['store'].playlists.get_playlists()} == {row.id for row in before} | {playlist}
    assert case['store'].actions.get_actions() == actions
    assert provider.calls == [] and not provider.created and not provider.added
    _check_unknown_mirror_creation(case, playlist, monkeypatch, kind, after, caplog)


@pytest.mark.parametrize('boundary', ['recording', 'playlist'])
def test_storage_value_error_is_logged_instead_of_reclassified_as_validation(quiet_actions, monkeypatch, boundary, caplog):
    case = quiet_actions
    def fail(*args, **kwargs):
        raise ValueError(DIAGNOSTIC)
    if boundary == 'recording':
        monkeypatch.setattr(case['store'].tracks, 'recording_for_source', fail)
        response = case['http'].post('/now-playing/rate', json={
            'action': 'like', 'videoId': 'owned-song', 'likeStatus': 'LIKE'})
        assert response.status_code == 200 and response.json() == {'ok': False}
    else:
        monkeypatch.setattr(case['store'].playlists, 'get_playlist', fail)
        response = case['http'].post('/songs/add-to-playlist', json={
            'playlist_id': case['destination'], 'song': SONG})
        assert response.status_code == 502 and DIAGNOSTIC not in response.text
    assert DIAGNOSTIC in caplog.text
    assert not case['main'].calls and not case['other'].added


@pytest.mark.parametrize('boundary,kind,after', [
    ('get_album', 'json', False),
    ('create_playlist', 'value', False),
    ('create_playlist', 'json', True),
])
def test_album_creation_provider_error_keeps_unknown_work_and_never_replays(
        quiet_actions, monkeypatch, kind, after, boundary, caplog):
    case, provider = quiet_actions, quiet_actions['main']
    before = case['store'].playlists.get_playlists()
    actions = case['store'].actions.get_actions()
    provider.fault, provider.kind, provider.after = boundary, kind, after
    response = case['http'].post('/album/create-playlist', data={
        'browse_id': 'MPRE_new', 'name': 'Retained album draft'})
    # The command publishes album identity before the ordinary playback API
    # obtains its full queue. Neither operation waits for observation projection.
    assert provider.calls == ['get_album'] * (1 if boundary == 'get_album' else 2)
    if boundary == 'get_album':
        assert response.status_code == 503 and response.content == b''
        assert response.headers['hx-reswap'] == 'none'
        assert DIAGNOSTIC in caplog.text
        assert case['store'].playlists.get_playlists() == before
    else:
        assert response.status_code == 200 and DIAGNOSTIC not in response.text
        playlist, = [row for row in case['store'].playlists.get_playlists() if row.id not in {p.id for p in before}]
        assert playlist.title == 'Retained album draft' and playlist.track_count > 0
        _check_unknown_mirror_creation(case, playlist.id, monkeypatch, kind, after, caplog)
    assert not provider.created
    assert not provider.added
    assert case['store'].actions.get_actions() == actions
    provider.fault = None
    assert case['http'].get('/album?browse=MPRE_new').status_code == 200
    assert 'create_playlist' not in provider.calls
    assert not provider.added


def test_album_share_provider_error_keeps_diagnostic_in_logs(quiet_actions, caplog):
    caplog.set_level('INFO', logger='yt_playlist.web')
    case, provider = quiet_actions, quiet_actions['main']
    provider.fault, provider.kind = 'get_album', 'json'
    response = case['http'].get('/album/MPRE_new/share.txt')
    assert response.status_code == 503 and response.content == b''
    assert DIAGNOSTIC in caplog.text
    assert provider.calls == ['get_album'] and not provider.created and not provider.album_ratings


def test_album_feedback_storage_error_is_quiet(quiet_actions, monkeypatch, caplog):
    from yt_playlist.rec import album_feedback
    case, provider = quiet_actions, quiet_actions['main']
    provider.kind = 'value'
    def fail(*args, **kwargs):
        provider.fail()
    monkeypatch.setattr(case['store'].album_feedback, 'replace', fail)
    response = case['http'].post('/album/feedback', data={'browse_id': 'MPRE_new', 'kind': 'more'})
    assert response.status_code == 503 and response.content == b''
    assert DIAGNOSTIC in caplog.text
    assert album_feedback.state(case['store'], ['MPRE_new']) == {}
    assert not provider.calls


@pytest.mark.parametrize('operation,kind', [
    ('add-tracks', 'json'), ('retry-placement', 'value'),
    ('rename', 'json'), ('remove-track', 'value'),
])
def test_playlist_mutation_lookup_failure_cannot_render_a_technical_toast(
        quiet_actions, monkeypatch, kind, operation, caplog):
    case, provider = quiet_actions, quiet_actions['main']
    store, pid = case['store'], case['source']
    before = store.charts.playlist_tracks_detail(pid)
    playlists = store.playlists.get_playlists()
    lookups = []

    def fail_lookup(playlist_id):
        lookups.append(playlist_id)
        if kind == 'json':
            raise json.JSONDecodeError(DIAGNOSTIC, '<html>unavailable</html>', 0)
        raise ValueError(DIAGNOSTIC)

    forms = {
        'add-tracks': {'track': json.dumps({'videoId': 'owned-live', 'title': 'Owned Song (Live)',
            'artists': [{'name': 'Artist & Friends'}], 'duration_seconds': 240}),
            'after_video_id': 'owned-song'},
        'retry-placement': {},
        'rename': {'title': 'Keep this playlist'},
        'remove-track': {'video_id': 'owned-song'},
    }
    with monkeypatch.context() as failing:
        lookup = 'get_playlist' if operation in ('add-tracks', 'retry-placement') else 'device_playlist'
        failing.setattr(store.playlists, lookup, fail_lookup)
        response = case['http'].post(f'/playlist/{pid}/{operation}', data=forms[operation])

    assert lookups == [pid]
    assert response.status_code >= 400
    assert DIAGNOSTIC not in response.text
    assert 'toast-err' not in response.text
    assert DIAGNOSTIC in caplog.text
    assert 'hx-refresh' not in response.headers and 'hx-redirect' not in response.headers
    assert store.charts.playlist_tracks_detail(pid) == before
    assert store.playlists.get_playlists() == playlists
    assert not provider.created and not provider.added and not provider.deleted
    assert not provider.edited and not provider.rated
    assert case['http'].get(f'/playlist/{pid}').status_code == 200
    assert lookups == [pid]
    assert store.charts.playlist_tracks_detail(pid) == before
    assert not provider.created and not provider.added and not provider.deleted
    assert not provider.edited and not provider.rated


@pytest.mark.parametrize('operation,kind', [
    ('rename', 'json'), ('remove-track', 'value'),
])
def test_playlist_refresh_failure_preserves_the_committed_local_edit(
        quiet_actions, monkeypatch, operation, kind, caplog):
    case, store, provider = quiet_actions, quiet_actions['store'], quiet_actions['main']
    pid = case['source']
    before = store.playlists.device_playlist(pid)
    reads = []

    def fail_refresh(identity):
        reads.append(identity)
        if kind == 'json':
            raise json.JSONDecodeError(DIAGNOSTIC, '<html>unavailable</html>', 0)
        raise ValueError(DIAGNOSTIC)

    form = {'title': 'Edited locally'} if operation == 'rename' else {'video_id': 'owned-song'}
    with monkeypatch.context() as fault:
        fault.setattr(store.playlists, 'get_playlist', fail_refresh)
        response = case['http'].post(f'/playlist/{pid}/{operation}', data=form)
    assert response.status_code == 503 and response.content == b''
    assert response.headers['hx-reswap'] == 'none'
    assert DIAGNOSTIC not in response.text and DIAGNOSTIC in caplog.text
    assert reads == [pid]
    saved = store.playlists.device_playlist(pid)
    assert saved['content_hash'] != before['content_hash']
    if operation == 'rename':
        assert saved['title'] == 'Edited locally' and saved['entries'] == before['entries']
    else:
        assert [item['primary_video_id'] for item in saved['entries']] == [
            item['primary_video_id'] for item in before['entries'] if item['primary_video_id'] != 'owned-song']
    assert case['http'].get(f'/playlist/{pid}').status_code == 200
    assert store.playlists.device_playlist(pid) == saved
    assert not provider.created and not provider.added and not provider.deleted and not provider.edited


@pytest.mark.parametrize('operation,kind', [
    ('keep-one', 'json'), ('delete-empty', 'value'), ('forget-empty', 'json'),
])
def test_cleanup_lookup_failure_cannot_render_a_technical_toast(
        quiet_actions, monkeypatch, kind, operation, caplog):
    case, store = quiet_actions, quiet_actions['store']
    playlists = store.playlists.get_playlists()
    actions = store.actions.get_actions()
    tracks = {pid: store.charts.playlist_tracks_detail(pid)
              for pid in (case['source'], case['destination'])}
    pid = case['source'] if operation == 'keep-one' else case['destination']
    lookups = []

    def fail_lookup(playlist_id):
        lookups.append(playlist_id)
        if kind == 'json':
            raise json.JSONDecodeError(DIAGNOSTIC, '<html>unavailable</html>', 0)
        raise ValueError(DIAGNOSTIC)

    path = '/dupe/keep-one' if operation == 'keep-one' else '/playlist/' + operation
    form = {'keep' if operation == 'keep-one' else 'playlist': pid}
    with monkeypatch.context() as failing:
        failing.setattr(store.playlists, 'get_playlist', fail_lookup)
        response = case['http'].post(path, data=form)

    assert lookups == [pid]
    assert response.status_code >= 500
    assert DIAGNOSTIC not in response.text and 'toast-err' not in response.text
    assert response.headers['hx-reswap'] == 'none'
    assert 'hx-refresh' not in response.headers and 'hx-redirect' not in response.headers
    assert DIAGNOSTIC in caplog.text
    assert store.playlists.get_playlists() == playlists
    assert store.actions.get_actions() == actions
    assert {key: store.charts.playlist_tracks_detail(key) for key in tracks} == tracks
    assert case['http'].get('/cleanup').status_code == 200
    assert lookups == [pid]
    for provider in (case['main'], case['other']):
        assert not provider.created and not provider.added and not provider.deleted
        assert not provider.edited and not provider.rated


def test_merge_provider_parse_failure_cannot_render_a_technical_toast(
        quiet_actions, monkeypatch, caplog):
    from functools import partial
    from yt_playlist.library import executor
    from yt_playlist.util.retry import with_retry

    case, store, provider = quiet_actions, quiet_actions['store'], quiet_actions['main']
    ids = f"{case['source']},{case['destination']}"
    url = '/merge?ids=' + ids
    assert case['http'].get(url).status_code == 200
    from tests.web_support import complete_merge_update
    complete_merge_update(case['http'], '/merge/update?ids=' + ids,
                          data={'field': 'setall', 'value': '0'})
    draft = store.actions.get_draft(ids)
    playlists = store.playlists.get_playlists()
    actions = store.actions.get_actions()
    tracks = {pid: store.charts.playlist_tracks_detail(pid)
              for pid in (case['source'], case['destination'])}
    reads = []

    def fail_read(playlist_id, limit=100):
        reads.append(playlist_id)
        raise json.JSONDecodeError(DIAGNOSTIC, '<html>unavailable</html>', 0)

    with monkeypatch.context() as failing:
        failing.setattr(provider, 'get_playlist', fail_read)
        # Keep the real retry policy and its three reads; skip only backoff sleep.
        failing.setattr(executor, 'with_retry', partial(with_retry, sleep=lambda delay: None))
        response = case['http'].post('/merge/apply?ids=' + ids)

    assert reads == ['SOURCE'] * 3
    assert response.status_code >= 500
    assert DIAGNOSTIC not in response.text and 'toast-err' not in response.text
    assert response.headers['hx-reswap'] == 'none'
    assert 'hx-refresh' not in response.headers and 'hx-redirect' not in response.headers
    assert 'YouTube Music response could not be read' in caplog.text
    assert store.actions.get_draft(ids) == draft
    assert store.actions.get_actions() == actions
    assert store.playlists.get_playlists() == playlists
    assert {pid: store.charts.playlist_tracks_detail(pid) for pid in tracks} == tracks
    assert case['http'].get(url).status_code == 200
    refreshed = store.actions.get_draft(ids)
    assert refreshed.id == draft.id and refreshed.params_json == draft.params_json
    assert reads == ['SOURCE'] * 3
    for client in (provider, case['other']):
        assert not client.created and not client.added and not client.deleted
        assert not client.edited and not client.rated
