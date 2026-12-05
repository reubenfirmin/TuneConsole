"""Function-scoped radio controller fixture with deterministic playlist I/O."""
import json
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from yt_playlist.library import generated_acquisition
from yt_playlist.web import radio_session
from yt_playlist.web.radio_session import PlaylistRadio


def run_monitor(controller, session, *, before_turn=None):
    """Drive the production iterator with controlled observations, without a clock wait."""
    steps = controller._monitor(session)
    try:
        for delay in steps:
            if before_turn is not None:
                before_turn(delay)
    finally:
        steps.close()


@pytest.fixture
def controlled_radio_checkpoints(monkeypatch):
    """Supply checkpoint storage beneath actual session encoding and journaling.

    File custody/recovery contracts stay in core/test_radio_publication.py and
    core/test_radio_choice_persistence.py. Genre controllers consume committed
    snapshots without exercising database/file publication on every tune.
    """
    return control_radio_checkpoints(monkeypatch)


def control_radio_checkpoints(monkeypatch):
    """Install the controller's completed checkpoint-storage collaborator."""
    from yt_playlist.controllers.radio_checkpoints import RadioCheckpoints

    saves = []

    def load(controller):
        if not saves:
            return None, None
        state = json.loads(saves[-1])
        return state, (state['episode_id'], len(saves))

    def save(controller, encoded, *, expected):
        saves.append(encoded)
        return json.loads(encoded)['episode_id'], len(saves)

    monkeypatch.setattr(RadioCheckpoints, 'load', load)
    monkeypatch.setattr(RadioCheckpoints, 'save', save)
    return saves


def seed_pool(store):
    pool = [{"key": f"k{i}", "video_id": f"v{i}", "title": f"Song {i}", "artist": f"Artist {i}"}
            for i in range(1, 33)]
    for track in pool:
        tid = store.tracks.upsert_track(track["video_id"], track["title"], track["artist"], "", None)
        track["key"] = store.tracks.catalog_subject(tid)["identity_key"]
    return pool


def seed_completed_pool(store):
    """The same 32 catalog subjects below controller tests, without ingestion."""
    from tests.recommendation_support import seed_publication_subjects
    from yt_playlist.util.matching import identity_key

    pool = [{'key': identity_key(f'Song {i}', f'Artist {i}'), 'video_id': f'v{i}',
             'title': f'Song {i}', 'artist': f'Artist {i}'} for i in range(1, 33)]
    seed_publication_subjects(store, pool)
    return pool


@pytest.fixture(scope='module')
def completed_radio_schema():
    from tests.store_fixture_support import bounded_consumer_schema

    with bounded_consumer_schema(()) as schema:
        yield schema


@pytest.fixture
def completed_radio_store(tmp_path, completed_radio_schema, monkeypatch):
    """Keep actual writer/readers and checkpoint publication below consumers."""
    from tests.store_fixture_support import _file_consumer_store, use_native_sql_calls

    with _file_consumer_store(tmp_path, completed_radio_schema) as store:
        # Catalog ingestion is a lower input. Restore instrumented SQL before
        # the subject so writer admission and concurrent reads remain real.
        with monkeypatch.context() as inputs:
            use_native_sql_calls(inputs)
            store._fixture_radio_pool = seed_completed_pool(store)
        yield store


@pytest.fixture
def completed_poc(completed_radio_store, monkeypatch):
    with radio_controller(monkeypatch, completed_radio_store,
                          completed_radio_store._fixture_radio_pool) as state:
        yield state


@pytest.fixture
def uncontended_poc(completed_radio_store, monkeypatch):
    """Real checkpoint SQL/files below synchronous controller consumers."""
    from tests.store_fixture_support import reuse_reporting_reader, use_native_sql_calls

    use_native_sql_calls(monkeypatch)
    with reuse_reporting_reader(completed_radio_store, monkeypatch):
        with radio_controller(monkeypatch, completed_radio_store,
                              completed_radio_store._fixture_radio_pool) as state:
            yield state


class Playlist:
    def __init__(self):
        self.ids = []
        self.creations = []
        self.adds = []
        self.removes = []
        self.fail_add = False
        self.lose_response = False
        self.fail_read = False
        self.after_add = lambda: None

    def create_playlist(self, title, description, *, video_ids=None):
        self.creations.append(title)
        self.ids = list(video_ids or ())
        return 'PLSESSION'

    def get_playlist(self, playlist, limit=None):
        assert playlist == "PLSESSION"
        if self.fail_read:
            self.fail_read = False
            raise RuntimeError("Read response lost")
        return {"tracks": [{"videoId": vid, "setVideoId": "set-" + vid} for vid in self.ids],
                "trackCount": len(self.ids)}

    def add_playlist_items(self, playlist, ids):
        assert playlist == "PLSESSION"
        self.adds.append(list(ids))
        if self.fail_add:
            return {"status": "STATUS_FAILED"}
        self.ids.extend(ids)
        self.after_add()
        if self.lose_response:
            raise RuntimeError("Add response lost")
        return {"status": "STATUS_SUCCEEDED"}

    def remove_playlist_items(self, playlist, tracks):
        assert playlist == "PLSESSION"
        ids = [t["videoId"] for t in tracks]
        self.removes.append(ids)
        for video in ids:
            self.ids.remove(video)
        return {"status": "STATUS_SUCCEEDED"}


@pytest.fixture
def poc(monkeypatch, store):
    pool = (seed_pool(store) if hasattr(store, '_fixture_intensity')
            else store._fixture_radio_pool)
    with radio_controller(monkeypatch, store, pool) as state:
        yield state


@contextmanager
def radio_controller(monkeypatch, store, pool):
    """Exercise installed native Radio sessions and their recovery protocol.

    New recording-based launches are covered by test_radio_recordings. These
    fixtures deliberately establish the older native session format so its
    continuing writes and recovery remain covered until that format is retired.
    """
    remote, frames, workers = Playlist(), [], []
    try:
        identity = store.accounts.get_master_account().id
    except ValueError:
        identity = store.accounts.upsert_account("main", None, True)
    from yt_playlist.core.bridge import Bridge, PreparedNavigation
    ownership = Bridge()

    def send_control(frame, *, intent=None):
        if intent is not None and not ownership.playback_intent_current(intent):
            return False
        if intent is None and frame.get('type') == 'navigate':
            ownership.begin_playback_intent()
        if isinstance(frame, PreparedNavigation):
            if (not frame.prepare() or frame.cancelled()
                    or not ownership.playback_intent_current(intent)):
                return False
        frames.append(dict(frame))
        return True

    bridge = SimpleNamespace(connected=True, now_playing=None, now_playing_seen_at=None,
                             begin_playback_intent=ownership.begin_playback_intent,
                             playback_intent_current=ownership.playback_intent_current,
                             current_playback_intent=ownership.current_playback_intent,
                             send_control=send_control, requests=[], native_ids=[], auto_adopt=True)

    def request_control(frame):
        bridge.requests.append(frame)
        player = dict(bridge.now_playing or {})
        video = player.get("video_id")
        expected = frame["videoIds"]
        hint = frame.get("removedCurrent") or {}
        retired = (video == hint.get("videoId") and video not in expected and video in bridge.native_ids
                   and player.get("playlist_ytm_id") == frame["playlist"])
        index = hint["afterIndex"] if retired else expected.index(video) if video in expected else None
        if frame["refresh"] and bridge.auto_adopt:
            bridge.native_ids = [video, *remote.ids[index + 1:]] if retired else list(remote.ids)
        native = bridge.native_ids
        synced = (player.get("playlist_ytm_id") == frame["playlist"]
                  and index is not None and video in native
                  and expected[index + 1:] == native[native.index(video) + 1:])
        return 200, json.dumps({"ok": True, "player": player, "playback_synced": synced,
            "native": {"available": True, "videoIds": native},
            "refresh": "requested" if frame["refresh"] else "not requested"})

    bridge.request_control_sync = request_control
    ctx = SimpleNamespace(bridge=bridge, store=store,
                          now_fn=lambda: 1234.0, client_provider=lambda: {identity: remote})
    controller = PlaylistRadio(ctx)
    ctx.radio = controller
    controllers = [controller]
    initialize = PlaylistRadio.__init__

    def restored_initialize(self, context):
        initialize(self, context)
        if context is ctx:
            controllers.append(self)

    monkeypatch.setattr(PlaylistRadio, '__init__', restored_initialize)
    def native_start(self, seed_video_id=None, local_date=None, menu_id=None, *, playlist_id=None,
                     intent=None, launch=None, recording_key=None, seed_playback_id=None):
        from contextlib import nullcontext
        from yt_playlist.core.activity import WorkClosing
        # The browser sends canonical recording keys. This fixture exercises
        # native recovery, so translate only its offered recordings to videos.
        if recording_key is not None and seed_video_id is None:
            seed_video_id = next((track['video_id'] for track in pool if track['key'] == recording_key), None)
        with (nullcontext(launch) if launch is not None else self.launch_request()) as launch:
            if launch.recover_seeded:
                return self.recover_seeded_start(launch, intent)
            if launch.replay:
                return self.replay_start(launch)
            if intent is None and not launch.cancelled.is_set():
                intent = self.ctx.bridge.begin_playback_intent()
            try:
                return self._start(seed_video_id, local_date, menu_id, playlist_id=playlist_id,
                                   intent=intent, launch=launch)
            except WorkClosing:
                launch.cancelled.set()
                return {'ok': False, 'reason': 'Stopped during start.', **self.status()}
    monkeypatch.setattr(PlaylistRadio, 'start', native_start)
    monkeypatch.setattr(controller.work, "start_worker", lambda *args, **kw: workers.append((args, kw)))
    schedule = controller.work.schedule

    def hold_monitor(name, target, **kwargs):
        if name.startswith('radio-session-'):
            # Wake advances the existing named turn; it does not start another
            # monitor. Match the production coordinator's coalescing here.
            if any(options.get('name') == name for _, options in workers):
                return
            workers.append(((target,), {'name': name, 'args': (), **kwargs}))
            return
        return schedule(name, target, **kwargs)

    monkeypatch.setattr(controller.work, 'schedule', hold_monitor)
    class Candidates:
        def __init__(self, store, now, tuning=None, *, now_source=None, initial_queue=False):
            self.store = store
            self.prepared = None
            self.tuning = radio_session.radio_tuning.controls(tuning or radio_session.radio_tuning.DEFAULTS)
            self.now_sampled_at = now
            self.eligibility_at = now
            self.encoding_model = store.rec_model.recording_encoder()
            self.now_posterior, self.now_gain = {}, 0.
            self.by_video = {t["video_id"]: t for t in pool}
            self.by_key = {t["key"]: t for t in pool}
            self.modes = {}
            self.refresh_exclusions(now)

        def refresh_exclusions(self, now=None):
            cutoff = self.now_sampled_at if now is None else now
            self.blocked = (store.rec_model.disliked_identity_keys()
                            | store.rec_model.suppressed_keys('for_you', cutoff))
            self.muted = {artist.casefold() for artist in store.rec_model.muted_artists()}

        def refresh_now(self, now):
            self.now_sampled_at = now

        def refresh_metadata(self, tracks):
            return False

        def close(self):
            pass

        def fits(self, track, anchor=None):
            return True

        def retain(self, tracks):
            self.by_video.update((t["video_id"], t) for t in tracks)
            self.by_key.update((t["key"], t) for t in tracks)

        def cluster_for(self, track):
            return int(track["video_id"][1:]) // 8

        def similarity(self, a, b):
            return float(a["key"] == b["key"])

        def seed_offer(self, n=16):
            return pool[:n]

        def next_track(self, history, *, target=None, feedback=None, excluded=(), current=None,
                       destination=(), recipe=None, policy='source', mix_position=None, reserved=()):
            used = {t["key"] for t in history} | set(excluded)
            ordered = list(reversed(pool)) if self.tuning["comfort"] < .5 else pool
            return next((t for t in ordered if t['key'] not in used and t.get('video_id') not in used
                         and t['key'] not in self.blocked), None)

        def direction_anchor(self, history, anchors, *, excluded=(), feedback=None, mix_position=None):
            return self.next_track(history + anchors, excluded=excluded)

    monkeypatch.setattr(radio_session, "RadioCandidates", Candidates)

    def create(store, title, tracks, client, now, identity, *, recipe=None, radio_readback=None, **options):
        assert title.startswith("Radio Session · ")
        assert identity == store.accounts.get_master_account().id
        remote.ids = [t["video_id"] for t in tracks]
        remote.creations.append(tuple(remote.ids))
        bridge.native_ids = list(remote.ids)
        pid = store.playlists.upsert_playlist(identity, "PLSESSION", title, len(tracks), "", now)
        track_ids = store.tracks.track_ids_for_videos(remote.ids)
        store.playlists.set_playlist_tracks(pid, [track_ids[video] for video in remote.ids])
        store.radio_checkpoints.remember_playlists(['PLSESSION'], identity)
        snapshot = radio_readback(client, 'PLSESSION', remote.ids) if radio_readback is not None else None
        return {"new_ytm": "PLSESSION", "pid": pid, "added": len(tracks), "tracks": tracks,
                "initial_snapshot": snapshot}

    monkeypatch.setattr(generated_acquisition, "create_generated_playlist", create)
    yield controller, remote, frames, workers, pool
    # Fixture disposal is not an explicit user Stop. A restart may have
    # replaced this controller's checkpoint; do not persist its stale session.
    try:
        for instance in controllers:
            instance.suspend()
    finally:
        # Restored controllers share this coordinator. Close their iterators
        # before the Store fixture closes, including after failed assertions.
        for instance in controllers:
            controller.work.coordinator.call(instance.stop_workers)
        controller.work.close_admission()
        controller.work.coordinator.shutdown()
        assert controller.work.coordinator.join(5)


def play(controller, video, playlist="PLSESSION", **extra):
    controller.ctx.bridge.now_playing = {"video_id": video, "playlist_ytm_id": playlist,
                                       "paused": False, "position": 30, "duration": 300, **extra}
    controller.ctx.bridge.now_playing_seen_at = time.monotonic()
    controller.listening.observe(controller.session)
    controller.advance(controller.session)


def replace_native_future(controller, remote):
    """Switch streams while Music retains a shortened copy of the previous queue."""
    assert controller.start()["ok"]
    for video in ("v1", "v2", "v3"):
        play(controller, video)
    assert remote.ids == ["v1", "v2", "v3", "v4"]
    bridge = controller.ctx.bridge
    bridge.auto_adopt = False
    bridge.native_ids = remote.ids[2:]
    state = controller.status()
    branch = state["directions"][1]
    successor = branch["tracks"][0]["video_id"]
    assert successor != "v4"
    assert controller.select(branch["id"], state["menu_id"])["ok"]
    controller.advance(controller.session)
    assert remote.ids == ["v1", "v2", "v3", successor]
    assert controller.status()["updating"]
    assert bridge.native_ids == ["v3", "v4"]
    return successor
