"""Actual audio owns identity; existing song membership owns queue attribution."""
import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from yt_playlist.controllers.playback_commands import PlaybackCommands
from yt_playlist.controllers.playback_observations import Observation, PlaybackObservations, player_snapshot
from yt_playlist.library.playback_context import matching_occurrence, validated_body
from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback
from yt_playlist.web.radio_projection import history_tracks


def saved_queue(store):
    account = store.accounts.upsert_account('main', None, True)
    source = store.tracks.observe_track_entry('saved', 'The Song', 'Artist', now=10)
    recording = store.tracks.recording_for_source('saved')
    pid = store.playlists.create_device_playlist('Queue', [(source, recording, None)], account_id=account)
    playlist = store.playlists.get_playlist(pid)
    occurrence = store.playlists.device_playlist(pid)['entries'][0]['id']
    return account, playlist, occurrence, recording


def command(player, store=None, radio=None):
    return PlaybackCommands(player, Mock(), store.tracks if store else Mock(),
        store.playlists if store else Mock(), Mock(), store.collection if store else Mock(),
        radio=radio, work=Mock(), now=lambda: 20, ops=Mock(), rating=lambda _: None,
        identity=lambda _: store.accounts.get_accounts()[0].id if store else 1,
        duration=Mock(), record_next=Mock(), paused=lambda: False, measure=Mock(), logger=Mock())


@pytest.mark.parametrize('kind', ['counterpart', 'recording', 'song', 'metadata', 'unrelated'])
def test_existing_playlist_accepts_alternate_audio_without_rewriting_identity(store, kind):
    account, playlist, occurrence, saved_recording = saved_queue(store)
    title, artist = ('Other title', 'Other artist')
    if kind == 'metadata':
        title, artist = 'The Song (Live Version)', 'ARTIST'
    store.tracks.observe_track_entry('actual', title, artist, now=11)
    actual_recording = store.tracks.recording_for_source('actual')
    if kind == 'recording':
        with store.conn:
            store.conn.execute('UPDATE track_sources SET recording_id=? WHERE video_id=?',
                               (saved_recording, 'actual'))
    elif kind == 'song':
        store.tracks.edit_recording_relationships('actual', 'link', other_video='saved', now=12)
    playing = dict(video_id='actual', title=title, artist=artist, output_ready=True,
        brand_known=True, brand_id='', playlist_ytm_id='PL-native',
        playlist_context=playlist.playlist_scope_id, paused=False)
    if kind == 'counterpart':
        playing['queue_item'] = {'video_id': 'saved', 'playlist': 'PL-native', 'index': 0}
    before = store.playlists.device_playlist(playlist.id)
    commands = command(NS(connected=True, now_playing=playing, now_playing_seen_at=None,
                          resumable_player=None), store)
    entry = commands.native_playlist_entry(playing)
    status = commands.status()['now_playing']
    if kind == 'unrelated':
        assert entry is None
        assert status['source'] is None
    else:
        assert entry['occurrenceId'] == occurrence
        assert entry['videoId'] == 'actual'
        assert entry['actualRecordingId'] == store.tracks.recording_for_source('actual')
        assert status['source']['kind'] == 'playlist'
    assert store.playlists.device_playlist(playlist.id) == before
    if kind != 'recording':
        assert store.tracks.recording_for_source('actual') == actual_recording != saved_recording


def test_loose_matching_needs_both_artist_and_title_and_disambiguates_repeats(store):
    _, playlist, occurrence, _ = saved_queue(store)
    rows = store.playlists.playback_context_entries(playlist.id)
    actual = dict(video_id='unknown', title='The Song (Remastered)', artist='Artist')
    assert matching_occurrence(rows, actual, store.tracks)['id'] == occurrence
    for fields in ({'artist': 'Someone else'}, {'artist': ''}, {'title': ''}, {'metadata_verified': False}):
        assert matching_occurrence(rows, {**actual, **fields}, store.tracks) is None
    repeated = [*rows, {**rows[0], 'id': occurrence + 1}]
    assert matching_occurrence(repeated, actual, store.tracks) is None
    assert matching_occurrence(repeated, {**actual, 'queue_item': {'index': 1}}, store.tracks)['id'] == occurrence + 1


def test_on_air_match_cannot_insert_unrelated_audio_and_retains_real_retired_occurrences(store):
    account, playlist, occurrence, recording = saved_queue(store)
    with store.conn:
        store.conn.execute('UPDATE playlist_scopes SET provider_playlist_id=? WHERE id=?',
                           ('PL-native', playlist.playlist_scope_id))
    playback = RecordingRadioPlayback(store, Mock(), lambda: 20)
    playback.entries = lambda s, **kwargs: [dict(playlistId=playlist.id, occurrenceId=occurrence,
        recordingId=recording, source='youtube', videoId='saved', title='The Song', artist='Artist')]
    session = NS(local_id=playlist.id, position=0, edits=NS(recent_states=[]))
    playing = dict(video_id='actual', playlist_ytm_id='PL-native', title='The Song (Live)', artist='Artist')
    assert playback.observed_entry(session, playing, account)['occurrenceId'] == occurrence
    before = store.playlists.device_playlist(playlist.id)
    assert playback.observed_entry(session, {**playing, 'title': 'Unrelated'}, account) is None
    assert playback.retired_occurrence(session, {**playing, 'title': 'Unrelated'}, account) is None
    assert store.playlists.device_playlist(playlist.id) == before
    assert not hasattr(playback, 'adopt_output')
    session.edits.recent_states = [{'playlist': 'PL-native', 'account': account,
        'occurrences': [{'entry': dict(occurrenceId=occurrence + 1, recordingId=recording,
            videoId='saved', title='The Song', artist='Artist'), 'index': 1, 'item': []}]}]
    retired = playback.retired_occurrence(session, {**playing, 'queue_item': {'index': 1}}, account)
    assert retired['entry']['occurrenceId'] == occurrence + 1
    assert retired['entry']['videoId'] == 'actual'


def test_on_air_rotation_uses_the_saved_slot_without_reading_actual_output(store):
    _, playlist, occurrence, recording = saved_queue(store)
    store.tracks.observe_track_entry('live', 'The Song (Live Version)', 'Artist',
                                    thumbnail='actual-art', now=11)
    assert store.tracks.recording_for_source('live') != recording
    saved = {'key': store.tracks.identity_key_for_video('saved'), 'video_id': 'saved',
             'title': 'The Song', 'artist': 'Artist', 'recording_id': recording, 'thumbnail': 'saved-art'}
    session = NS(local_id=playlist.id, position=-1, furthest=-1, tracks=[saved],
        directions=NS(slots=[]), heard=[], starts={}, transition=0,
        selected_occurrence_id=None)
    playback = RecordingRadioPlayback(store, Mock(), lambda: 20)
    assert playback.rotate(session, occurrence) == 0
    heard = history_tracks(session.tracks, session.heard, session.position, session.furthest)
    assert len(heard) == 1 and heard[0]['radio_position'] == 0
    assert heard[0]['video_id'] == 'saved' and heard[0]['recording_id'] == recording
    assert heard[0]['title'] == 'The Song' and heard[0]['thumbnail'] == 'saved-art'
    assert session.tracks[0] == saved
    assert store.playlists.device_playlist(playlist.id)['entries'][0]['recording_id'] == recording


def test_same_app_slot_rotates_once_independently_of_provider_audio(store, monkeypatch):
    from fastapi.testclient import TestClient
    from tests.test_playlist_mirroring import MirrorClient, _playlist
    from yt_playlist.web.app import create_app

    account = store.accounts.upsert_account('main', None, True)
    original = _playlist(store, account, 'saved', 'second', 'third')
    store.tracks.observe_track_entry('live', 'saved (Live Version)', 'Artist',
                                    thumbnail='actual-art', now=11)
    actual_recording = store.tracks.recording_for_source('live')
    app = create_app(store, lambda: {account: MirrorClient()}, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)
        started = radio.start(playlist_id=original)
        entry = started['entries'][0]
        episode, occurrence = started['episode_id'], entry['occurrenceId']
        deadline = time.monotonic() + 5
        while radio.session.directions_worker_active:
            assert time.monotonic() < deadline
            time.sleep(.01)
        radio.work.command(lambda: None)
        session = radio.session
        saved = store.playlists.device_playlist(session.local_id)
        observed = dict(video_id='live', title='saved (Live Version)', artist='Artist',
            playlist_ytm_id='different-native-list', brand_known=True, brand_id='', output_ready=True)
        app.state.ctx.bridge.now_playing = observed
        app.state.ctx.bridge.now_playing_seen_at = time.monotonic()
        schedule = Mock()
        monkeypatch.setattr(radio.queue, 'prepare', schedule)
        assert radio.rotate_recording(episode, occurrence) == {'ok': True, 'changed': True}
        radio.work.command(lambda: None)
        schedule.assert_called_once_with(session)
        assert session.position == 0 and session.transition == 0 and len(session.heard) == 1
        heard = session.heard[0]
        initial_start = session.starts[heard['key']]
        assert heard['video_id'] == 'saved' and heard['recording_id'] != actual_recording
        assert radio.persistence.load()['heard'][0]['recording_id'] == heard['recording_id']
        assert store.playlists.device_playlist(session.local_id) == saved
        assert app.state.ctx.bridge.now_playing == observed
        assert store.history.play_events_since(0) == []
        assert radio.rotate_recording(episode, occurrence) == {'ok': True, 'changed': False}
        radio.work.command(lambda: None)
        assert schedule.call_count == 1 and len(session.heard) == 1 and session.transition == 0
        assert session.starts[heard['key']] == initial_start


def test_unrelated_retained_context_cannot_acquire_playlist_listen_or_exit_attribution(store):
    account, playlist, _, _ = saved_queue(store)
    actual = dict(videoId='actual', title='Unrelated music', artist='Someone else',
        playlist='PL-outside', playlistContext=playlist.playlist_scope_id, brandKnown=True,
        brandId='', metadataVerified=True, videoVerified=True, outputReady=True)
    history, events, record, exit = Mock(), Mock(), Mock(), Mock()
    history.record_play_event.return_value = (True, True)
    projector = PlaybackObservations(store.accounts, store.tracks, history, store.settings, events,
        capture=Mock(), album_context=lambda *args, **kwargs: None, record_playback=record,
        capture_start=Mock(), observe_exit=exit, rating_observations=Mock(), confirmed_rating=Mock(),
        observe_rating=Mock(), reconcile_ratings=Mock(), attributed=lambda *args: False,
        context_body=lambda body, owner: validated_body(store, body, owner))
    projector.project(Observation('live', account, actual, 20))
    assert history.record_play_event.call_args.kwargs['playlist_ytm_id'] == 'PL-outside'
    assert record.call_args.args[0]['playlist'] == 'PL-outside'
    projector.project(Observation('player', account, {**actual, 'kind': 'ended'}, 21))
    assert exit.call_args.args[1] == 'PL-outside'
    # If Music still reports the old native list, unrelated output is unowned.
    with store.conn:
        store.conn.execute('UPDATE playlist_scopes SET provider_playlist_id=? WHERE id=?',
                           ('PL-native', playlist.playlist_scope_id))
    projector.project(Observation('live', account, {**actual, 'playlist': 'PL-native'}, 30))
    assert history.record_play_event.call_args.kwargs['playlist_ytm_id'] is None
    snapshot = player_snapshot(actual)
    assert snapshot['playlist_context'] == playlist.playlist_scope_id


def test_paused_radio_return_link_requires_active_context_and_matching_song(store):
    _, playlist, _, recording = saved_queue(store)
    session = dict(active=True, local_id=playlist.id, title='On Air',
                   tracks=[dict(video_id='saved', recording_id=recording)])
    paused = dict(video_id='saved', paused=True, brand_known=True, brand_id='',
                  playlist_context=playlist.playlist_scope_id, album_browse_id='MPRE_album')
    player = NS(connected=True, now_playing=paused)
    commands = command(player, store, radio=NS(state=lambda **_: session))
    status = commands.status()['now_playing']
    assert status['source']['url'] == '/?panel=radio#radio'
    assert 'queue_entry' not in status

    for change in ({'video_id': 'unrelated'}, {'playlist_context': 'PL_OTHER'}, {'brand_known': False}):
        player.now_playing = {**paused, **change}
        assert commands.status()['now_playing']['source']['kind'] == 'album'
    session['active'] = False
    player.now_playing = paused
    assert commands.status()['now_playing']['source']['kind'] == 'album'


@pytest.mark.parametrize('retained', [False, True])
def test_album_status_matches_an_existing_song_and_retains_actual_recording(store, retained):
    _, playlist, _, saved_recording = saved_queue(store)
    source = store.conn.execute('SELECT id FROM track_sources WHERE video_id=?', ('saved',)).fetchone()[0]
    store.collection.cache_album_tracklist('MPRE_album', 'Album', 'Artist', None, [],
                                          entries=[{'entry_id': source}])
    album_id = store.collection.playback_context_entries('MPRE_album')[0]['album_id']
    store.tracks.observe_track_entry('live', 'The Song (Live Version)', 'Artist', now=11)
    actual_recording = store.tracks.recording_for_source('live')
    player = NS(connected=True, now_playing=dict(video_id='live', title='The Song (Live Version)',
        artist='Artist', album_browse_id='MPRE_album', playlist_ytm_id='OLAK5uy_album',
        brand_known=True, brand_id='', output_ready=True, duration_verified=False),
        now_playing_seen_at=None, resumable_player=None)
    if retained:
        player.now_playing.pop('album_browse_id')
        player.now_playing['album_context'] = album_id
        player.now_playing['playlist_ytm_id'] = 'PL_native_changed'
    commands = command(player, store)
    status = commands.status()['now_playing']
    assert status['recording_id'] == actual_recording != saved_recording
    assert status['album_entry'] == dict(albumId=album_id, recordingId=saved_recording,
        actualRecordingId=actual_recording, source='youtube', videoId='live')
    assert status['source']['kind'] == 'album'
    assert commands.native_album_entry(player.now_playing) == status['album_entry']
    raw = {'videoId': 'live', 'title': 'The Song (Live Version)', 'artist': 'Artist',
           'albumContext': album_id, 'playlist': 'PL_native_changed'}
    attributed = validated_body(store, raw, store.accounts.get_accounts()[0].id)
    assert attributed['albumBrowseId'] == 'MPRE_album'
    assert attributed['playlist'] is None
    assert player_snapshot(raw)['album_context'] == album_id
    player.now_playing = {**player.now_playing, 'title': 'Unrelated music', 'artist': 'Someone else',
                          'video_id': 'other'}
    status = commands.status()['now_playing']
    assert 'album_entry' not in status
    assert status['source'] is None
    rejected = validated_body(store, {**raw, 'videoId': 'other', 'title': 'Unrelated music'},
                              store.accounts.get_accounts()[0].id)
    assert 'albumBrowseId' not in rejected and 'albumContext' not in rejected


def test_album_dispatch_retains_only_a_positive_local_candidate():
    player = NS(send_control=Mock(return_value=True))
    commands = command(player)
    for album_id in (42, 0, -1, '42', True):
        assert commands.play('https://music.youtube.com/watch?v=actual', 1,
                             playback_id='a' * 32, album_id=album_id)['ok']
        frame = player.send_control.call_args.args[0]
        assert frame.get('albumContext') == (42 if type(album_id) is int and album_id > 0 else None)


@pytest.mark.parametrize('action', ['pause', 'play', 'seek', 'toggle'])
def test_ordinary_controls_dispatch_guarded_desired_state_without_acknowledgements(action):
    player = NS(connected=True, now_playing=dict(video_id='actual', paused=False,
        brand_known=True, brand_id='brand', playlist_ytm_id='PL-native', queue_item={'index': 2}),
        resumable_player=None, send_control=Mock(return_value=True),
        request_control=Mock(side_effect=AssertionError('ordinary controls cannot await a reply')))
    commands = command(player)
    result = asyncio.run(commands.controls.seek('actual', 42) if action == 'seek' else
        commands.controls.toggle(action, videoId='actual'))
    assert result == {'ok': True}
    frame = player.send_control.call_args.args[0]
    assert frame == dict(type='playpause', action='pause' if action == 'toggle' else action,
        videoId='actual', brandId='brand', playlist='PL-native', queueIndex=2,
        **({'position': 42} if action == 'seek' else {}))
    player.request_control.assert_not_called()
    assert player.now_playing['paused'] is False


@pytest.mark.parametrize('action', ['pause', 'play', 'seek', 'next'])
@pytest.mark.parametrize('snapshot', [None, {'video_id': 'new', 'brand_known': True, 'brand_id': 'other'}])
def test_explicit_controls_dispatch_without_actual_output_confirmation(action, snapshot):
    player = NS(connected=True, now_playing=snapshot, resumable_player=None,
                send_control=Mock(return_value=True),
                request_control=Mock(side_effect=AssertionError('no completion wait')))
    commands = command(player)
    result = asyncio.run(commands.controls.seek('requested', 42) if action == 'seek' else
        commands.controls.skip('requested', brand_id='requested-account') if action == 'next' else
        commands.controls.toggle(action, videoId='requested', playlist='requested-playlist', queue_index=2))
    assert result == {'ok': True}
    expected = dict(type='next' if action == 'next' else 'playpause', videoId='requested')
    if action == 'next':
        expected['brandId'] = 'requested-account'
    else:
        expected['action'] = action
        expected.update({'position': 42} if action == 'seek' else
                        {'playlist': 'requested-playlist', 'queueIndex': 2})
    player.send_control.assert_called_once_with(expected)
    player.request_control.assert_not_called()
    assert player.now_playing == snapshot


def test_plain_toggle_requires_a_desired_state_and_seek_rejects_nonfinite_position():
    player = NS(connected=True, now_playing={'video_id': 'new'}, resumable_player=None, send_control=Mock())
    commands = command(player)
    assert asyncio.run(commands.controls.toggle('toggle', videoId='old'))['ok'] is False
    assert asyncio.run(commands.controls.seek('new', float('nan')))['ok'] is False
    player.send_control.assert_not_called()


def test_matching_occurrence_resolves_repeats_past_local_only_entries(store):
    from yt_playlist.library.playback_context import normalize_playlist_id

    assert normalize_playlist_id('RDAMPLPL123') == 'PL123'
    assert normalize_playlist_id('VLPL123') == 'PL123'
    assert normalize_playlist_id('@playlist:abc') == '@playlist:abc'
    assert normalize_playlist_id('') == ''

    entries = [
        {'id': 10, 'recording_id': 1, 'title': 'Local Intro', 'artist': 'Artist', 'youtube_ids': []},
        {'id': 11, 'recording_id': 2, 'title': 'Repeated', 'artist': 'Artist', 'youtube_ids': ['vid-rep']},
        {'id': 12, 'recording_id': 3, 'title': 'Middle Local', 'artist': 'Artist', 'youtube_ids': []},
        {'id': 13, 'recording_id': 2, 'title': 'Repeated', 'artist': 'Artist', 'youtube_ids': ['vid-rep']},
    ]
    playing = {'video_id': 'vid-rep', 'title': 'Repeated', 'artist': 'Artist', 'playlist_ytm_id': 'PL_MIX'}
    # Ambiguous without native index.
    assert matching_occurrence(entries, playing, store.tracks) is None
    # Native mirror index 0 -> first YouTube entry (occurrence 11); index 1 -> second (occurrence 13).
    assert matching_occurrence(entries, {**playing, 'queue_item': {'index': 0}}, store.tracks)['id'] == 11
    assert matching_occurrence(entries, {**playing, 'queue_item': {'index': 1}}, store.tracks)['id'] == 13
    # Out-of-range index fails closed rather than associating another occurrence.
    assert matching_occurrence(entries, {**playing, 'queue_item': {'index': 3}}, store.tracks) is None


def test_radio_observed_entry_matches_alternate_youtube_source_and_vl_prefix(store):
    from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback
    from yt_playlist.web.radio_state import Session

    account, playlist, occurrence, recording_id = saved_queue(store)
    store.tracks.observe_track_entry('alt-upload', 'Different Upload Title', 'Other Label', now=12)
    with store.conn:
        store.conn.execute('UPDATE track_sources SET recording_id=? WHERE video_id=?',
                           (recording_id, 'alt-upload'))
        store.conn.execute('UPDATE playlist_scopes SET provider_playlist_id=? WHERE id=?',
                           ('PL_ON_AIR', playlist.playlist_scope_id))
    playback = RecordingRadioPlayback(
        store,
        lambda: NS(
            queue=lambda req: [{'source': 'youtube', 'videoId': 'saved', 'recordingId': recording_id,
                                'occurrenceId': occurrence, 'playlistId': playlist.id}],
            playlist_source=lambda pid, occ: {'source': 'youtube', 'videoId': 'saved',
                                              'recordingId': recording_id, 'occurrenceId': occ,
                                              'playlistId': pid},
        ),
        lambda: 100.0,
    )
    session = Session(NS(tuning={}), 'Radio', local_id=playlist.id)
    observed = playback.observed_entry(
        session,
        {'video_id': 'alt-upload', 'title': 'Different Upload Title', 'artist': 'Other Label',
         'playlist_ytm_id': 'VLPL_ON_AIR', 'output_ready': True, 'brand_known': True},
        account,
    )
    assert observed is not None
    assert observed['occurrenceId'] == occurrence
    assert observed['recordingId'] == recording_id
    assert observed['videoId'] == 'alt-upload'


def test_player_snapshot_and_context_match_wrapper_counterparts_and_upload_titles(store):
    from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback
    from yt_playlist.web.radio_state import Session

    account = store.accounts.upsert_account('main', None, True)
    upload_source = store.tracks.observe_track_entry('NRSAe5IKS2w', 'Plaid - Sincetta', 'concretecorner', now=10)
    upload_rec = store.tracks.recording_for_source('NRSAe5IKS2w')
    store.tracks.observe_track_entry('gtL6SDmXhjc', 'Sincetta', 'Plaid', now=11)
    official_rec = store.tracks.recording_for_source('gtL6SDmXhjc')
    assert official_rec != upload_rec

    pid = store.playlists.create_device_playlist('On Air', [(upload_source, upload_rec, None)], account_id=account)
    playlist = store.playlists.get_playlist(pid)
    occurrence = store.playlists.device_playlist(pid)['entries'][0]['id']
    with store.conn:
        store.conn.execute('UPDATE playlist_scopes SET provider_playlist_id=? WHERE id=?',
                           ('PL_ON_AIR', playlist.playlist_scope_id))

    # 1. player_snapshot retains bounded deduplicated wrapper IDs across VL/RDAMPL playlists.
    snap = player_snapshot({
        'videoId': 'gtL6SDmXhjc', 'title': 'Sincetta', 'artist': 'Plaid',
        'playlist': 'PL_ON_AIR', 'outputReady': True, 'brandKnown': True, 'brandId': '',
        'queueItem': {
            'videoId': 'gtL6SDmXhjc',
            'videoIds': ['gtL6SDmXhjc', 'NRSAe5IKS2w', 'gtL6SDmXhjc', '', 123, *[f'id{i}' for i in range(10)]],
            'playlist': 'VLPL_ON_AIR',
            'index': 0,
        },
    })
    assert snap['queue_item']['video_id'] == 'gtL6SDmXhjc'
    assert snap['queue_item']['video_ids'] == ['gtL6SDmXhjc', 'NRSAe5IKS2w', 'id0', 'id1', 'id2', 'id3', 'id4', 'id5']
    assert snap['queue_item']['index'] == 0

    rows = store.playlists.playback_context_entries(playlist.id)
    assert matching_occurrence(rows, snap, store.tracks)['id'] == occurrence

    # 2. Without queue_item, RecordingMatcher matches official audio to queued "Artist - Title" upload.
    no_queue = {
        'video_id': 'gtL6SDmXhjc', 'title': 'Sincetta', 'artist': 'Plaid',
        'playlist_ytm_id': 'PL_ON_AIR', 'output_ready': True, 'brand_known': True, 'brand_id': '',
    }
    assert matching_occurrence(rows, no_queue, store.tracks)['id'] == occurrence
    attributed = validated_body(store, {
        'videoId': 'gtL6SDmXhjc', 'title': 'Sincetta', 'artist': 'Plaid',
        'playlist': 'PL_ON_AIR', 'brandKnown': True, 'brandId': '',
    }, account)
    assert attributed['playlist'] == 'PL_ON_AIR'

    playback = RecordingRadioPlayback(
        store,
        lambda: NS(
            queue=lambda req: [{'source': 'youtube', 'videoId': 'NRSAe5IKS2w', 'recordingId': upload_rec,
                                'occurrenceId': occurrence, 'playlistId': pid}],
            playlist_source=lambda p, occ: {'source': 'youtube', 'videoId': 'NRSAe5IKS2w',
                                            'recordingId': upload_rec, 'occurrenceId': occ, 'playlistId': p},
        ),
        lambda: 100.0,
    )
    session = Session(NS(tuning={}), 'On Air', local_id=pid)
    observed = playback.observed_entry(session, no_queue, account)
    assert observed is not None
    assert observed['occurrenceId'] == occurrence
    assert observed['recordingId'] == upload_rec
    assert observed['actualRecordingId'] == official_rec
    assert observed['videoId'] == 'gtL6SDmXhjc'

    # 3. Reverse direction: queued official song matched by playing upload "Artist - Title (Official Video)".
    official_entries = [{'id': 99, 'recording_id': official_rec, 'title': 'Sincetta',
                         'artist': 'Plaid', 'youtube_ids': ['gtL6SDmXhjc']}]
    assert matching_occurrence(official_entries, {
        'video_id': 'alt-upload', 'title': 'Plaid - Sincetta (Official Video)',
        'artist': 'concretecorner', 'playlist_ytm_id': 'PL_ON_AIR',
    }, store.tracks)['id'] == 99

    # 4. Safety checks still fail closed.
    for bad in (
        {'title': 'Other - Song', 'artist': 'concretecorner'},
        {'video_id': 'unknown', 'title': 'Sincetta', 'artist': ''},
        {'video_id': 'unknown', 'title': 'Sincetta', 'artist': 'Plaid', 'metadata_verified': False},
        {'title': 'Sincetta - Live', 'artist': 'Wrong Artist'},
    ):
        assert matching_occurrence(rows, {**no_queue, **bad}, store.tracks) is None

    # 5. Repeated occurrences of an upload still require queue_item.index.
    repeated = [rows[0], {**rows[0], 'id': occurrence + 1}]
    assert matching_occurrence(repeated, no_queue, store.tracks) is None
    assert matching_occurrence(repeated, {**no_queue, 'queue_item': {'index': 1}}, store.tracks)['id'] == occurrence + 1
