"""Function-scoped radio controller fixture with deterministic playlist I/O."""
import json
import time
from contextlib import contextmanager

import pytest
from yt_playlist.web import radio_session
from yt_playlist.web.radio_session import PlaylistRadio


def wait_for_preparation(controller, timeout=10):
    """Drain app planning and publication, with the periodic maintenance clock held.

    No playback observation or extension receipt is manufactured. Ordinary
    reader workers, finalizers and the real saved playlist own these results.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        controller.work.command(lambda: None)
        session = controller.session
        if controller.work.wait(.02):
            controller.work.command(lambda: None)
            if session is None or (not session.directions_worker_active
                    and id(session) not in controller._recording_fills
                    and id(session) not in controller._recording_fill_pending):
                return
        time.sleep(.005)
    raise AssertionError('App-owned Radio preparation did not finish')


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
    details = store.radio_catalog.details([track['video_id'] for track in pool])
    return [{**track, **details[track['video_id']]} for track in pool]


def seed_completed_pool(store):
    """The same 32 catalog subjects below controller tests, without ingestion."""
    from tests.recommendation_support import seed_publication_subjects
    from yt_playlist.util.matching import identity_key

    pool = [{'key': identity_key(f'Song {i}', f'Artist {i}'), 'video_id': f'v{i}',
             'title': f'Song {i}', 'artist': f'Artist {i}'} for i in range(1, 33)]
    seed_publication_subjects(store, pool)
    details = store.radio_catalog.details([track['video_id'] for track in pool])
    return [{**track, **details[track['video_id']]} for track in pool]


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


@pytest.fixture
def poc(monkeypatch, store):
    pool = (seed_pool(store) if hasattr(store, '_fixture_intensity')
            else store._fixture_radio_pool)
    with radio_controller(monkeypatch, store, pool) as state:
        yield state


@contextmanager
def radio_controller(monkeypatch, store, pool):
    """Run real app-owned launches with deterministic catalog/provider inputs.

    Only the provider transport, candidate ranking and periodic clock are
    controlled. Launch, source resolution, worker admission, app publication
    and saved occurrence rotation are the installed application paths.
    """
    from fastapi.testclient import TestClient
    from tests.test_playlist_mirroring import MirrorClient
    from yt_playlist.core.bridge import Bridge
    from yt_playlist.web.app import create_app
    from yt_playlist.web import radio_recording_playback

    remote, frames, workers = MirrorClient(), [], []
    try:
        identity = store.accounts.get_master_account().id
    except ValueError:
        identity = store.accounts.upsert_account("main", None, True)
    bridge = Bridge()
    # Preserve Bridge's actual intent checks. Its output transport is silent:
    # neither native queue adoption nor command completion is reported back.
    bridge._send = object()
    monkeypatch.setattr(bridge, '_queue_control', lambda frame: frames.append(dict(frame)))
    controllers = []
    initialize = PlaylistRadio.__init__

    def restored_initialize(self, context):
        initialize(self, context)
        controllers.append(self)

    monkeypatch.setattr(PlaylistRadio, '__init__', restored_initialize)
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

        def for_tuning(self, values):
            # This catalog collaborator has no shared prepared publication.
            # Let the real tuning path construct its independent replacement.
            return None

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
            return int(track.get('recording_id') or 0) // 8

        def similarity(self, a, b):
            return float(a["key"] == b["key"])

        def seed_offer(self, n=16):
            return pool[:n]

        def next_track(self, history, *, target=None, feedback=None, excluded=(), current=None,
                       destination=(), recipe=None, policy='source', mix_position=None, reserved=(),
                       hard_excluded=None, allow_relax=True, replay_history=None):
            used = {t["key"] for t in history} | set(excluded)
            ordered = list(reversed(pool)) if self.tuning["comfort"] < .5 else pool
            pick = next((t for t in ordered if t['key'] not in used and t.get('video_id') not in used
                         and t['key'] not in self.blocked), None)
            if pick is not None or not allow_relax:
                return pick
            source = history if replay_history is None else replay_history
            if not source:
                return None
            hard = set(hard_excluded) if hard_excluded is not None else set(excluded)
            if history:
                hard.add(history[-1]['key'])
            if current is not None:
                hard.add(current['key'])
            latest = {}
            for index, track in enumerate(source):
                latest[track['key']] = (index, track)
            replay = [track for _, track in sorted(latest.values(), key=lambda item: item[0])
                      if not track.get('unplayed') and track['key'] not in self.blocked
                      and track['key'] not in hard and track.get('video_id') not in hard]
            if not replay:
                return None
            return {**replay[0], '_radio_replay': True}

        def direction_anchor(self, history, anchors, *, excluded=(), feedback=None, mix_position=None,
                             hard_excluded=None, allow_relax=True):
            return self.next_track(history + anchors, excluded=excluded, hard_excluded=hard_excluded,
                                   allow_relax=allow_relax)

    monkeypatch.setattr(radio_session, "RadioCandidates", Candidates)
    monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', Candidates)
    # Scripted stream selections and decay deadlines assume an initial slot.
    monkeypatch.setattr(radio_recording_playback, 'randrange', lambda count: 0)
    app = create_app(store, lambda: {identity: remote}, bridge=bridge,
                     now_fn=lambda: 1234., background_work=False)
    controller = app.state.ctx.radio
    schedule = controller.work.schedule

    def hold_periodic_maintenance(name, target, **kwargs):
        if name.startswith('radio-session-'):
            if not any(options.get('name') == name for _, options in workers):
                workers.append(((target,), {'name': name, 'args': (), **kwargs}))
            return
        return schedule(name, target, **kwargs)

    monkeypatch.setattr(controller.work, 'schedule', hold_periodic_maintenance)
    with TestClient(app, base_url='http://localhost'):
        try:
            yield controller, remote, frames, workers, pool
        finally:
            # Disposal is not user Stop, and must not overwrite a checkpoint
            # published by a replacement controller sharing this app lifetime.
            for instance in controllers:
                controller.work.command(instance.stop_workers)


def play(controller, video):
    """Rotate the app's existing saved slot; never synthesize provider output."""
    wait_for_preparation(controller)
    session = controller.session
    entries = controller.recordings.entries(session)
    selected = next(entry for entry in entries if entry.get('videoId') == video)
    result = controller.rotate_recording(session.episode_id, selected['occurrenceId'])
    assert result['ok'], result
    wait_for_preparation(controller)
    return result
