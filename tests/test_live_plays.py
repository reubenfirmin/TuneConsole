"""#75 live play ingestion: a {type:'play'} bridge frame becomes a play_events row, feeds the
(track, day) history model, stamps plays-freshness, and folds likeStatus into likes/dislikes."""
from yt_playlist.composition import playback_feedback
from yt_playlist.library import live_plays
from yt_playlist.util.matching import identity_key
import pytest


def _configure_accounts(s, *, with_brand=False):
    s.accounts.upsert_account("main", None, True)
    if with_brand:
        s.accounts.upsert_account("band", "10345", False)
    return s


def _ctx(s):
    return type("C", (), {"store": s})()


def _msg(**over):
    m = {"type": "play", "title": "Song", "artist": "Artist", "thumbnail": "",
         "likeStatus": "INDIFFERENT", "videoId": "v1", "playlist": "", "brandId": ""}
    m.update(over)
    return m


def test_play_persists_event_day_model_and_freshness(store):
    s = _configure_accounts(store)
    assert live_plays.handle_play_event(_ctx(s), _msg(), 1000.0) is True
    playback_feedback.drain(s)
    key = identity_key("Song", "Artist")
    evs = s.history.play_events_since(0)
    assert [e["identity_key"] for e in evs] == [key]
    # the (track, day) model saw the play too (bare key resolves to the event's day)
    n = s.history.listening_day_counts().get(key,0)
    assert n == 1
    assert s.settings.get_setting("last_plays_sync_at") == "1000.0"


def test_unverified_metadata_does_not_write_track_history_or_rating(store):
    s = _configure_accounts(store)
    assert live_plays.handle_play_event(_ctx(s), _msg(metadataVerified=False, likeStatus="LIKE"), 1000) is True
    playback_feedback.drain(s)
    assert s.playback_feedback.pending() == 0
    assert s.history.play_events_since(0) == []
    assert s.history.latest_dated_listening() is None
    assert s.history.listening_day_counts() == {}
    assert s.rec_model.recent_liked_keys() == []
    assert s.tracks.identity_key_for_video("v1") is None
    assert s.settings.get_setting("last_plays_sync_at") is None
    assert live_plays.handle_play_event(_ctx(s), _msg(metadataVerified=True), 1001) is True
    playback_feedback.drain(s)
    event, = s.history.play_events_since(0)
    assert (event['identity_key'], event['played_at']) == (identity_key('Song', 'Artist'), 1001)


def test_native_video_proof_records_known_song_without_importing_unverified_credits_or_rating(store):
    s = _configure_accounts(store)
    video = 'FDuJmIOtT7I'
    title = "Most Precious Love (DF's Future 3000 Extended Mix) (feat. Barbara Tucker)"
    s.tracks.upsert_track(video, title, 'Blaze', 'Most Precious Love', 480)
    before = s.tracks.track_detail(video)
    msg = _msg(videoId=video, title='A video title', artist='Video channel',
               metadataVerified=False, videoVerified=True, likeStatus='DISLIKE')
    assert live_plays.handle_play_event(_ctx(s), msg, 1000)
    playback_feedback.drain(s)
    assert s.tracks.track_detail(video) == before
    evidence, more = s.tracks.track_play_ledger(before['recording_id'])
    assert not more and len(evidence) == 1 and evidence[0]['kind'] == 'play'
    assert s.history.play_events_since(0)[0]['identity_key'] == before['identity_key']
    assert not s.rec_model.disliked_identity_keys()
    assert s.tracks.item_rating(1, video) is None
    # Hydrated credits can follow without manufacturing a second play.
    assert live_plays.handle_play_event(_ctx(s), _msg(videoId=video, title=title, artist='Blaze',
                                                    metadataVerified=True), 1001)
    playback_feedback.drain(s)
    assert s.playback_feedback.pending() == 0
    assert len(s.history.play_events_since(0)) == 1


def test_active_on_air_mirror_admits_native_start_without_a_regular_report(store, monkeypatch):
    from fastapi.testclient import TestClient
    from tests.test_playlist_mirroring import MirrorClient, _playlist, settle_mirror
    from tests.radio_session_support import wait_for_preparation
    from yt_playlist.web.app import create_app

    account = store.accounts.upsert_account('main', None, True)
    video = 'radioSong02'
    original = _playlist(store, account, 'radioSong01', video, 'radioSong03')
    clients = {account: MirrorClient()}
    app = create_app(store, lambda: clients, background_work=False)
    with TestClient(app):
        radio = app.state.ctx.radio
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)
        started = radio.start(playlist_id=original)
        assert radio.rotate_recording(started['episode_id'], started['entries'][0]['occurrenceId'])['ok']
        wait_for_preparation(radio)
        assert settle_mirror(store.youtube, started['local_id'], clients) == 'confirmed'
        provider = store.playlists.get_playlist(started['local_id']).provider_playlist_id

    # A newly mirrored episode has no separately registered Radio origin.
    assert provider and provider not in store.playlists.radio_playlist_ids()
    native = dict(videoId=video, nativeRadioStart=True, videoVerified=True,
                  metadataVerified=False, brandKnown=True, brandId='')
    assert not live_plays.handle_play_event(_ctx(store), dict(native, playlist='PL_other'), 1000)
    assert live_plays.handle_play_event(_ctx(store), dict(native, playlist='RDAMPL' + provider), 1000)
    playback_feedback.drain(store)
    assert [e['video_id'] for e in store.history.play_events_since(0)] == [video]
    assert live_plays.handle_play_event(_ctx(store), _msg(videoId=video, title=video, playlist=provider), 1001)
    playback_feedback.drain(store)
    assert [e['video_id'] for e in store.history.play_events_since(0)] == [video]
    from yt_playlist.library.listening_evidence import eligible_plays
    store.player_events.record_player_event(account, 'ended', video, 180, 180, provider, None, 1180)
    occurrence, = store.history.listening_window_plays(0, 1180)
    assert occurrence['on_air']
    assert eligible_plays(store, 0, 1180, radio=set(), quarantined=set()) == []


def test_generated_mixed_play_requires_native_audio_and_stays_with_its_account(store):
    _configure_accounts(store, with_brand=True)
    generated = _msg(brandId='10345', brandKnown=True, videoVerified=True, outputReady=True,
                     generatedSelection=True)
    assert live_plays.handle_play_event(_ctx(store), generated, 1000)
    assert live_plays.handle_play_event(_ctx(store), generated, 1001)
    assert live_plays.handle_play_event(_ctx(store), _msg(videoId='v2', title='Other recording',
                                                        generatedSelection=True), 1100)
    playback_feedback.drain(store)
    assert store.playback_feedback.pending() == 0
    plays = store.history.listening_window_plays(0, 1200)
    assert len(plays) == 2
    assert {(row['account_id'], row['identity_key'], row['generated']) for row in plays} == {
        (2, identity_key('Song', 'Artist'), 1),
        (1, identity_key('Other recording', 'Artist'), 0),
    }


@pytest.mark.parametrize('overrides,accepted', [
    ({'videoVerified': False}, True), ({'videoId': 'unknown'}, True),
    ({'brandKnown': False}, False), ({'brandId': 'unknown'}, False),
    ({'muted': True}, False), ({'tabMuted': True}, False),
    ({'paused': True}, False), ({'volume': 0}, False),
])
def test_unverified_native_play_requires_known_video_account_and_audible_playback(store, overrides, accepted):
    s = _configure_accounts(store)
    s.tracks.upsert_track('v1', 'Canonical title', 'Canonical artist', '', 180)
    msg = _msg(**{'metadataVerified': False, 'videoVerified': True, **overrides})
    assert live_plays.handle_play_event(_ctx(s), msg, 1000) is accepted
    assert s.playback_feedback.pending() == int(accepted)
    playback_feedback.drain(s)
    assert s.playback_feedback.pending() == 0
    assert not s.history.play_events_since(0)
    assert s.tracks.identity_key_for_video('unknown') is None


@pytest.mark.parametrize("silent", [{"muted": True}, {"tabMuted": True}, {"volume": 0}, {"paused": True}])
def test_silent_play_does_not_write_but_unmute_records_once(store, silent):
    s = _configure_accounts(store)
    assert not live_plays.handle_play_event(_ctx(s), _msg(likeStatus="LIKE", **silent), 1000)
    assert s.playback_feedback.pending() == 0
    assert s.history.play_events_since(0) == []
    assert s.tracks.identity_key_for_video("v1") is None
    assert not s.rec_model.recent_liked_keys()
    assert live_plays.handle_play_event(_ctx(s), _msg(), 1001)
    assert live_plays.handle_play_event(_ctx(s), _msg(), 1002)
    playback_feedback.drain(s)
    assert s.playback_feedback.pending() == 0
    assert len(s.history.play_events_since(0)) == 1


def test_rereport_does_not_double_count_or_restamp(store):
    s = _configure_accounts(store)
    assert live_plays.handle_play_event(_ctx(s), _msg(), 1000.0)
    playback_feedback.drain(s)
    # Accept the repeat message, then check that processing does not add a play.
    assert live_plays.handle_play_event(_ctx(s), _msg(likeStatus="LIKE"), 1030.0)
    playback_feedback.drain(s)
    assert s.playback_feedback.pending() == 0
    key = identity_key("Song", "Artist")
    assert len(s.history.play_events_since(0)) == 1
    n = s.history.listening_day_counts().get(key,0)
    assert n == 1
    assert s.settings.get_setting("last_plays_sync_at") == "1000.0"


def test_like_status_feeds_dislike_model(store):
    s = _configure_accounts(store)
    assert live_plays.handle_play_event(_ctx(s), _msg(likeStatus="DISLIKE"), 1000.0)
    playback_feedback.drain(s)
    assert identity_key("Song", "Artist") in s.rec_model.disliked_identity_keys()


def test_like_status_feeds_like_channel(store):
    s = _configure_accounts(store)
    assert live_plays.handle_play_event(_ctx(s), _msg(likeStatus="LIKE"), 1000.0)
    playback_feedback.drain(s)
    assert identity_key("Song", "Artist") in set(s.rec_model.recent_liked_keys())


def test_brand_id_selects_matching_identity_and_unknown_reports_are_skipped(store):
    s = _configure_accounts(store, with_brand=True)
    ids = {i.brand_account_id: i.id for i in s.accounts.get_accounts()}
    assert live_plays.handle_play_event(_ctx(s), _msg(brandId="10345"), 1000.0)
    assert not live_plays.handle_play_event(_ctx(s), _msg(title="Other", brandId="nope"), 2000.0)
    assert s.playback_feedback.pending() == 1
    playback_feedback.drain(s)
    evs = s.history.play_events_since(0)
    assert evs[0]["account_id"] == ids["10345"]
    assert len(evs)==1


def test_untitled_or_unconfigured_is_skipped(store):
    # Exercise the empty account state before provisioning this private consumer.
    assert live_plays.handle_play_event(_ctx(store), _msg(), 1000.0) is False
    assert store.playback_feedback.pending() == 0
    assert store.history.play_events_since(0) == []
    s = _configure_accounts(store)
    assert live_plays.handle_play_event(_ctx(s), _msg(title=""), 1000.0) is True
    playback_feedback.drain(s)
    assert s.playback_feedback.pending() == 0
    assert s.history.play_events_since(0) == []
    assert s.tracks.identity_key_for_video('v1') is None


def test_playlist_provenance_recorded(store):
    s = _configure_accounts(store)
    assert live_plays.handle_play_event(_ctx(s), _msg(playlist="PLabc"), 1000.0)
    playback_feedback.drain(s)
    assert s.history.play_events_since(0)[0]["playlist_ytm_id"] == "PLabc"


def test_main_remote_account_matches_without_a_configured_master(store):
    s = store
    s.accounts.upsert_account("only", None, False)     # configured, but nothing is master
    ident = s.accounts.get_accounts()[0].id
    assert live_plays.handle_play_event(_ctx(s), _msg(), 1000.0) is True
    playback_feedback.drain(s)
    assert s.history.play_events_since(0)[0]["account_id"] == ident


def test_live_play_and_history_backfill_share_browser_date(store):
    import datetime

    s = _configure_accounts(store)
    now = datetime.datetime(2026, 10, 21, 0, 30, tzinfo=datetime.timezone.utc).timestamp()
    assert live_plays.handle_play_event(_ctx(s), _msg(timeZone="America/Costa_Rica"), now)
    playback_feedback.drain(s)
    assert s.history.record_history_plays(1, now + 3600, [("song|artist", "Today")],
                                  source_timezone="America/Costa_Rica") == 0
    assert s.history.latest_dated_listening() == '2026-10-20'
    assert s.history.listening_day_counts(1) == {'song|artist': 1}
    assert s.history.play_events_since(0)[0]["played_at"] == now


@pytest.mark.parametrize('already_in_history', [False, True])
@pytest.mark.parametrize('browse_only', [False, True])
def test_selected_album_playback_is_context_evidence_not_organic_track_learning(
        store, already_in_history, browse_only):
    from yt_playlist.repos import album_playback_context
    from tests import player_event_support as player_events
    from yt_playlist.library import listening_evidence
    from yt_playlist.rec import choice_evidence, choice_learning, transient

    s = _configure_accounts(store, with_brand=True)
    s.tracks.upsert_track('v1', 'Song', 'Artist', None, None)
    s.tracks.upsert_track('v2', 'Next', 'Artist', None, None)
    oid = choice_evidence.issue(s, 'albums', [{'id': 'album', 'keys': ['song|artist']}], 990, context={})
    choice_evidence.respond(s, oid, 'choice', 991, option_id='album', action_id='chosen')
    with s.conn:
        album_playback_context.put(s.conn, {'opportunity_id': oid,
            'browse': 'album', 'playlist': 'OLAK-album', 'videos': ['v1', 'v2'],
            'at': 991, 'action_id': 'chosen'})
    if already_in_history:
        s.history.import_play_events(1, [('song|artist', 'v1', 1000)])
    queue = {'playlist': '', 'albumBrowseId': 'album'} if browse_only else {'playlist': 'OLAK-album'}
    assert live_plays.handle_play_event(_ctx(s), _msg(**queue), 1000)
    playback_feedback.drain(s)
    assert s.playback_feedback.pending() == 0
    event, = s.history.play_events_since(0)
    assert event['played_at'] == 1000
    assert event['playlist_ytm_id'] == (None if browse_only else 'OLAK-album')
    ledger, _ = s.tracks.track_play_ledger(s.tracks.track_detail('v1')['recording_id'])
    recorded, = [row for row in ledger if row['kind'] == 'play']
    assert recorded['is_generated'] == 1
    assert listening_evidence.eligible_plays(s, 0, 1001) == []
    assert dict(transient.recent_sources(s, 1001)[1]) == {}
    assert choice_evidence.compile_report(s, 1001)['formats']['albums']['starts'] == 1
    interest, = choice_learning.contexts(s, 1001)
    assert interest['choice_action_id'] == 'chosen' and interest['choice_start_at'] == 1000
    # The first verified account owns the pending queue; another account is not attributed.
    pending = album_playback_context.load(s.conn)
    assert pending['account_id'] == 1
    assert choice_evidence.album_playback_context(s, _msg(playlist='OLAK-album'), 1001,
                                                 account_id=2) is None
    assert choice_evidence.album_playback_context(s, _msg(playlist='OLAK-album', videoId='outside',
                                                        title='Unrelated song', artist='Another artist'),
                                                 1001, account_id=1) is None
    if browse_only:
        ending = {'kind': 'ended', 'videoId': 'v1', 'brandId': '', 'playlist': '',
                  'position': 100, 'duration': 100}
        assert player_events.handle_player_event(_ctx(s), {**ending, 'videoId': 'v2'}, 1101)
        assert player_events.handle_player_event(_ctx(s), {**ending, 'brandId': '10345'}, 1102)
        assert player_events.handle_player_event(_ctx(s), {**ending, 'playlist': 'PL-unrelated'}, 1102.5)
        playback_feedback.drain(s)
        episodes = choice_evidence.compile_report(s, 1103)['formats']['albums']
        assert episodes['unknown_ending_episodes'] == 1
        assert episodes['completion_episodes'] == 0
        assert player_events.handle_player_event(_ctx(s), ending, 1104)
        assert player_events.handle_player_event(_ctx(s), {**ending, 'kind': 'track_exit'}, 1105)
        playback_feedback.drain(s)
        episodes = choice_evidence.compile_report(s, 1106)['formats']['albums']
        assert episodes['observed_exit_episodes'] == episodes['completion_episodes'] == 1
        assert episodes['unknown_ending_episodes'] == 0
    # Album continuation stays quarantined even though it contains multiple tracks.
    assert live_plays.handle_play_event(_ctx(s), _msg(**queue, title='Next', videoId='v2'), 1200)
    playback_feedback.drain(s)
    current = [play for play in listening_evidence.eligible_plays(s, 0, 1200) if play["identity_key"] == "song|artist"]
    assert [(play["played_at"], play["weight"]) for play in current] == ([(1000, .5)] if browse_only else [])
    assert transient.recent_sources(s, 1200)[1] == []
    # A later independent direct choice has its own organic evidence.
    assert live_plays.handle_play_event(_ctx(s), _msg(), 5000)
    playback_feedback.drain(s)
    assert listening_evidence.eligible_plays(s, 0, 5000)[-1]["played_at"] == 5000
    assert dict(transient.recent_sources(s, 5000 + 86400)[1]) == {"song|artist": 5000}
    if browse_only:
        assert player_events.handle_player_event(_ctx(s), {**ending, 'kind': 'track_exit', 'position': 2}, 5002)
        playback_feedback.drain(s)
        outcomes = list(s.rec_ledger.evidence().records('response'))
        assert sorted(row['at'] for row in outcomes if row['details'].get('player_event_id')) == [1104, 1105]


def test_album_attribution_reads_committed_context_during_another_write(file_backed_store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from yt_playlist.repos import album_playback_context
    from yt_playlist.rec import choice_evidence

    store = file_backed_store
    writing, release = Event(), Event()
    try:
        account = store.accounts.upsert_account('main', None, True)
        pending = {'opportunity_id': 'chosen', 'browse': 'album', 'playlist': 'OLAK-album',
                   'videos': ['v1'], 'at': 991, 'account_id': account}
        with store._lock, store.conn:
            album_playback_context.put(store.conn, pending)

        def write_next_queue():
            with store._lock, store.conn:
                album_playback_context.put(store.conn, {**pending, 'playlist': 'OLAK-next'})
                writing.set()
                assert release.wait(10)

        with ThreadPoolExecutor(max_workers=1) as executor:
            writer = executor.submit(write_next_queue)
            try:
                assert writing.wait(5)
                # A refill or playback writer may be mid-transaction. Attribution
                # must see the committed queue without touching that transaction.
                actual = choice_evidence.album_playback_context(
                    store, _msg(playlist='OLAK-album'), 1000, account_id=account)
                assert actual == pending
            finally:
                release.set()
            writer.result(timeout=5)
        assert album_playback_context.load(store.conn)['playlist'] == 'OLAK-next'
    finally:
        release.set()


def test_live_play_for_existing_catalog_song_preserves_title_and_artist_without_field_sources(store):
    s = _configure_accounts(store)
    video = 'seedVid0003'
    entry = s.tracks.upsert_track(video, 'Song 3', 'Artist 3', 'Album 3', 210)
    recording_id = s.tracks.catalog_subject(entry)['recording_id']
    with s.conn:
        s.conn.execute('DELETE FROM field_metadata_selections WHERE recording_id=?', (recording_id,))

    msg = {'type': 'play', 'title': 'Actual song', 'videoId': video,
           'playlist': 'ACTUAL_PROVIDER_QUEUE', 'paused': False}
    assert live_plays.handle_play_event(_ctx(s), msg, 1000.0) is True
    playback_feedback.drain(s)

    detail = s.tracks.track_detail(video)
    assert detail['title'] == 'Song 3'
    assert detail['artist'] == 'Artist 3'
    assert [e['identity_key'] for e in s.history.play_events_since(0)] == [detail['identity_key']]
