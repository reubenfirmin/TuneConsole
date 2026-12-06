"""Current-listening policy is maintained without a visible/polling Radio page."""
import json
from concurrent.futures import Future
from dataclasses import replace

import pytest

from tests.group_support import publish_current as publish, recordings
from yt_playlist.repos import live_group_queries
from tests.radio_session_support import controlled_radio_checkpoints, poc, play, wait_for_preparation
from tests.store_fixture_support import bounded_consumer_schema, initialize_consumer, reuse_reporting_reader
from tests.recommendation_support import publish_bundles, seed_publication_subjects
from yt_playlist.core.store import Store
from yt_playlist.rec import embedding_vectors as embed, radio_tuning, rec_params
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.library import listening_composition
from yt_playlist.web import radio_recording_playback, radio_session


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Only the app's explicitly requested On Air work is under test."""


@pytest.fixture(scope='module')
def now_schema():
    # NOW consumes two published track groups. Taxonomy and startup have their own
    # owners. Keep actual candidate SQL and connection-local revision guards.
    with bounded_consumer_schema((('ambient', 'Ambient'), ('techno', 'Techno'))) as schema:
        yield schema



def prepare_now_candidates(store):
    corpus = recordings([('Ambient', 6, .1), ('Techno', 6, .9)])
    tracks = [{'key': f'track-{index}|artist {index}', 'video_id': f'track-{index}',
               'title': f'Track {index}', 'artist': f'Artist {index}', 'genre': track.genre}
              for index, track in enumerate(corpus)]
    bundles = {'all': {'wheelhouse': [], 'fresh': []},
               '_radio': {'space': embed.content_space_id(store), 'members': {'all': [t['key'] for t in tracks]}}}
    seed_publication_subjects(store, tracks)
    publish(store, [replace(track, key=row['key']) for track, row in zip(corpus, tracks)])
    membership = live_group_queries.member_keys(store.conn)
    assert len(set(membership.values())) == 2
    for index, track in enumerate(tracks):
        lane = 'wheelhouse' if index % 6 < 3 else 'fresh'
        bundles['all'][lane].append(track)
    publish_bundles(store, bundles)
    return tracks


@pytest.fixture
def store(now_schema, tmp_path, monkeypatch):
    source = Store(tmp_path / 'now.db')
    try:
        initialize_consumer(source, now_schema)
        source.conn.execute('PRAGMA synchronous=NORMAL')
        source.conn.execute('PRAGMA wal_autocheckpoint=0')
        source._fixture_radio_pool = []
        with reuse_reporting_reader(source, monkeypatch):
            yield source
    finally:
        source.conn.close()


@pytest.fixture
def prepared(store, monkeypatch):
    tracks = prepare_now_candidates(store)
    entries = store.tracks.track_ids_for_videos([track['video_id'] for track in tracks])
    account = store.accounts.upsert_account('main', None, True)
    # These are deliberate Library songs. Keep their ordinary playlist
    # provenance when the real app also saves them in a generated On Air queue;
    # otherwise that new queue can make fixture-only songs generated-only and
    # correctly remove their imported listens from NOW's eligible population.
    store.playlists.create_device_playlist('Library songs', [
        (entries[track['video_id']],
         store.tracks.catalog_subject(entries[track['video_id']])['recording_id'], None)
        for track in tracks], account_id=account)
    # Preserve actual membership/publication SQL without repeating lower-layer
    # catalog ingestion for these already prepared recordings.
    monkeypatch.setattr(store.tracks, 'upsert_track', lambda video, *args, **kwargs: entries[video])
    return tracks


@pytest.fixture
def active(controlled_radio_checkpoints, prepared, poc, monkeypatch):
    controller, _, _, _, _ = poc
    store = controller.ctx.store
    # Ordinary reads are lower-layer inputs; the refresh worker retains its
    # real isolated read_snapshot and revision fencing. Reader lifetime has
    # separate coverage in core/test_reporting_reads.
    clock = [100_000.]
    controller.ctx.now_fn = lambda: clock[0]
    monkeypatch.setattr(radio_session, "RadioCandidates", RadioCandidates)
    monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', RadioCandidates)
    neutral = RadioCandidates(store, clock[0], {**radio_tuning.DEFAULTS, "theme": 0})
    neutral.rng.seed(3)
    neutral_genre = neutral.next_track([])["genre"]
    neutral.close()
    preferred = [t for t in prepared if t["genre"] != neutral_genre][:3]
    reads = []

    def vectors(*args, **kwargs):
        reads.append(1)
        pytest.fail("Radio must not load the complete content matrix")

    monkeypatch.setattr(embed, "load_content_vectors", vectors)
    iid = store.accounts.get_master_account().id
    store.history.import_play_events(iid, [(track['key'], track['video_id'], clock[0] - i * 60)
                                         for i, track in enumerate(preferred)])
    evidence = listening_composition.layer_plays(store, clock[0])
    assert len(evidence.today) == 3, (evidence, store.history.play_events_since(0))
    assert set(evidence.today).issubset(live_group_queries.member_keys(store.conn))
    assert controller.start()["ok"]
    wait_for_preparation(controller)
    # Initial app-owned saves use the cheap cold-start pool. The recurring app
    # job adopts the already published groups, then samples listening evidence;
    # neither step waits for a playback report.
    controller._maintain_recordings(controller.session)
    wait_for_preparation(controller)
    clock[0] += radio_tuning.NOW_REFRESH_SECONDS + 1
    controller._refresh_now(controller.session)
    wait_for_preparation(controller)
    play(controller, controller.session.tracks[0]['video_id'])
    assert controller.session.candidates.now_posterior
    reads.clear()
    jobs = []
    start_worker = controller.work.start_worker

    def capture(target, **kwargs):
        if kwargs.get('name') == 'radio-now':
            jobs.append(target)
            return Future()
        return start_worker(target, **kwargs)

    def run_sample():
        assert len(jobs) == 1
        start_worker(jobs.pop(), name='radio-now-test').result(10)

    monkeypatch.setattr(controller.work, 'start_worker', capture)
    return controller, jobs, clock, reads, run_sample


@pytest.mark.parametrize("invalidation", ["quiet_window", "disabled_gain"])
def test_hidden_radio_monitor_refreshes_invalid_now_evidence(active, monkeypatch, invalidation):
    controller, jobs, clock, reads, run_sample = active
    store, session = controller.ctx.store, controller.session
    if invalidation == "quiet_window":
        clock[0] += 24 * 3600
    else:
        rec_params.set_param(store, "now_gain", 0)
        rec_params.set_param(store, "session_alpha", 0)
        clock[0] += radio_tuning.NOW_REFRESH_SECONDS + 1
    saved = controller.ctx.store.playlists.device_playlist(session.local_id)
    # Exercise the recurring application job, with no page poll, playback
    # observation or extension completion to authorize the maintenance turn.
    monitor = controller._monitor_recordings(session)
    assert next(monitor) == 2
    try:
        controller.work.start_worker(lambda: next(monitor), worker='radio_session').result(10)
    finally:
        monitor.close()
    assert len(jobs) == 1 and not reads
    run_sample()
    assert controller.status()['active'] and controller.ctx.bridge.now_playing is None
    assert controller.ctx.store.playlists.device_playlist(session.local_id) == saved
    cached = session.candidates
    assert cached.now_sampled_at == clock[0] and cached.now_posterior == {}
    if invalidation == "disabled_gain":
        assert cached.now_gain == 0 and not reads
    cached.configure({**radio_tuning.DEFAULTS, "theme": 0})
    cached.rng.seed(3)
    anchor = session.tracks[0]
    cached_genre = cached.next_track([anchor])["genre"]
    fresh = RadioCandidates(store, clock[0], cached.tuning)
    fresh.rng.seed(3)
    assert fresh.now_posterior == cached.now_posterior and fresh.now_gain == cached.now_gain
    assert cached_genre == fresh.next_track([anchor])["genre"]


def test_refresh_keeps_completed_sample_then_uses_new_policy_on_the_next_pass(active, monkeypatch):
    controller, jobs, clock, reads, run_sample = active
    session, store = controller.session, controller.ctx.store
    candidates = session.candidates
    sampled_at = candidates.now_sampled_at
    before = json.dumps(session.directions.public([], transition=session.transition), sort_keys=True)
    saved_tracks = list(session.tracks)
    saved_queue = controller.ctx.store.playlists.device_playlist(session.local_id)
    clock[0] += radio_tuning.NOW_REFRESH_SECONDS + 1
    original = candidates.sample_now
    prior_gain = candidates.now_gain

    def policy_changed(now, *, store):
        sample = original(now, store=store)
        # The detached calculation must not expose partial state or block serving writes.
        assert candidates.now_sampled_at == sampled_at
        rec_params.set_param(controller.ctx.store, "now_gain", 0)
        rec_params.set_param(controller.ctx.store, "session_alpha", 0)
        return sample

    monkeypatch.setattr(candidates, "sample_now", policy_changed)
    for _ in range(20):
        controller._refresh_now(session)
    assert len(jobs) == 1 and not reads
    run_sample()
    # New evidence does not discard a completed useful calculation. Concrete
    # candidate/session identity remains the publication guard; the next pass
    # incorporates the settings changed while this sample was calculating.
    assert candidates.now_sampled_at == clock[0]
    assert candidates.now_gain == prior_gain and candidates.now_posterior
    assert not session.now_refreshing
    controller._refresh_now(session)
    assert not jobs  # The ordinary cadence also bounds requests after a write.
    monkeypatch.setattr(candidates, "sample_now", original)
    clock[0] += radio_tuning.NOW_REFRESH_SECONDS
    controller._refresh_now(session)
    run_sample()
    assert candidates.now_gain == 0 and candidates.now_posterior == {}
    assert candidates.now_sampled_at == clock[0]
    assert json.dumps(session.directions.public([], transition=session.transition), sort_keys=True) == before
    assert session.tracks == saved_tracks
    assert controller.ctx.store.playlists.device_playlist(session.local_id) == saved_queue


def test_new_session_crosses_groups_without_any_fixed_modes(store, prepared):
    assert not store.modes.list_modes()
    c = RadioCandidates(store, 100_000, {**radio_tuning.DEFAULTS, 'theme': 0})
    try:
        assert set(c.pools) == set(live_group_queries.member_keys(store.conn).values())
        seeds = c.seed_offer(2)
        assert len({c.cluster_for(track) for track in seeds}) == 2
        anchor = seeds[0]
        crossed = c.next_track([anchor])
        assert crossed and c.cluster_for(crossed) != c.cluster_for(anchor)
        alternate = c.next_track([anchor], excluded={crossed['video_id']})
        assert alternate and alternate['video_id'] not in {crossed['video_id'], anchor['video_id']}
        c.configure({**c.tuning, 'theme': 1})
        themed = c.next_track([anchor])
        assert themed and c.cluster_for(themed) == c.cluster_for(anchor)
    finally:
        c.close()


@pytest.mark.parametrize("change", ["stop", "replacement", "retune"])
def test_obsolete_session_sample_is_not_published(active, change):
    controller, jobs, clock, _, run_sample = active
    session = controller.session
    candidates = session.candidates
    sampled_at = candidates.now_sampled_at
    clock[0] += radio_tuning.NOW_REFRESH_SECONDS + 1
    controller._refresh_now(session)
    assert len(jobs) == 1
    if change == "stop":
        controller.stop()
    elif change == "retune":
        session.candidates = RadioCandidates(controller.ctx.store, clock[0], now_source=candidates)
    else:
        controller.session = None
    run_sample()
    assert candidates.now_sampled_at == sampled_at
    assert not session.now_refreshing
