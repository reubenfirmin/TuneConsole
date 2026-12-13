"""Prepared-region upgrades and metadata enrichment during playback."""
from types import SimpleNamespace
from tests.enrichment_support import seed_enrichment
import threading

import pytest
from yt_playlist.web import radio_session
from tests.radio_session_support import play, radio_controller, wait_for_preparation
from tests.test_radio_session import saved
from tests.recommendation_support import publish_bundles
from tests.store_fixture_support import file_consumer_store, without_query_timing


pytestmark = pytest.mark.usefixtures('without_query_timing', 'native_sql_calls')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    from tests.store_fixture_support import bounded_consumer_schema

    genres = (('ambient', 'Ambient'), ('techno', 'Techno'), ('jazz', 'Jazz'), ('rock', 'Rock'))
    with bounded_consumer_schema(genres) as schema:
        yield schema


@pytest.fixture
def poc(monkeypatch, file_consumer_store):
    from tests.recommendation_support import seed_publication_subjects
    from yt_playlist.util.matching import identity_key

    # Recovery consumes completed catalog rows; ingestion has its own owners.
    # Keep all 32 subjects, actual SQL, revision guards and published files.
    pool = [{'video_id': f'v{i}', 'title': f'Song {i}', 'artist': f'Artist {i}'}
            for i in range(1, 33)]
    for track in pool:
        track['key'] = identity_key(track['title'], track['artist'])
    seed_publication_subjects(file_consumer_store, pool)
    details = file_consumer_store.radio_catalog.details([track['video_id'] for track in pool])
    pool = [{**track, **details[track['video_id']]} for track in pool]
    with radio_controller(monkeypatch, file_consumer_store, pool) as state:
        yield state


def test_heartbeat_preparation_waits_until_maintenance_finishes(poc, monkeypatch):
    c, *_ = poc
    entered, release = threading.Event(), threading.Event()
    dispatch = c.work.start_worker
    calls, workers = [], []

    def held(target, **kwargs):
        def run():
            entered.set()
            assert release.wait(5)
            return target()
        workers.append(dispatch(run, **kwargs))
        return workers[-1]

    monkeypatch.setattr(c.work, 'start_worker', held)
    monkeypatch.setattr(c, 'join', lambda: calls.append('join'))
    monkeypatch.setattr(c, 'seeds', lambda: calls.append('seeds'))
    c.ctx.store.activity_paused = True
    c.prepare()
    assert not workers and not c.preparing
    c.ctx.store.activity_paused = False
    try:
        c.prepare()
        assert entered.wait(3) and len(workers) == 1 and c.preparing
        # A pause after admission also prevents work when the reader begins.
        c.ctx.store.activity_paused = True
    finally:
        release.set()
    workers[0].result(5)
    assert calls == [] and not c.preparing
    c.ctx.store.activity_paused = False
    c.prepare()
    workers[1].result(5)
    assert calls == ['join', 'seeds'] and not c.preparing


@pytest.mark.parametrize('reader_first', [False, True])
def test_prepared_reader_needs_no_lease_before_database_close(file_backed_store, reader_first):
    from yt_playlist.core import file_paths
    from yt_playlist.rec.stored_radio import PreparedRadio

    store = file_backed_store
    baseline_callbacks = len(store.conn._before_close_callbacks)
    publish_bundles(store, {'all': {}}, now=1000)
    reader = PreparedRadio(store, 1001)
    assert not store.recommendations.available('home')
    pending = file_paths.root_for_database(store._db_path, store._evidence_key, 'recommendations') / '.pending'
    assert not list(pending.glob('*.lock'))
    if reader_first:
        reader.close()
        assert len(store.conn._before_close_callbacks) == baseline_callbacks
    store.conn.close()
    assert not list(pending.glob('*.lock'))
    assert not store.conn._before_close_callbacks
    # A session or old candidate can outlive shutdown. Its finalizer must be
    # harmless after SQLite has closed, rather than attempting another write.
    reader.close()
    reader.close()


def prepare_radio_track_groups(controller, pool, monkeypatch):
    """Publish four real prepared regions after a session has already started cold."""
    from tests.group_support import publish_keyed
    from yt_playlist.rec.radio_candidates import RadioCandidates
    from tests.model_support import build_content_model
    from yt_playlist.repos import recording_library

    store = controller.ctx.store
    ids = store.tracks.track_ids_for_videos([t["video_id"] for t in pool])
    tracks = []
    genres = ("Ambient", "Techno", "Jazz", "Rock")
    for index, track in enumerate(pool):
        seed_enrichment(store, ids[track["video_id"]], genres[index // 8], "2001")
    build_content_model(store)
    groups = [
        (genre, [track['key'] for track in pool[index * 8:(index + 1) * 8]], .1 + index * .25)
        for index, genre in enumerate(genres)]

    def publish_radio_groups():
        # Playback is live. Check and publish the same Library on its writer.
        with store._lock:
            keys = [key for _, members, _ in groups for key in members]
            assert len(set(keys)) == len(keys) == 32, keys
            library = dict(store.conn.execute(recording_library.RECORDINGS_SQL))
            missing = set(keys) - set(library.values())
            assert not missing, missing
            assigned = [(rid, library[rid], group) for rid, group in store.conn.execute(
                'SELECT recording_id,group_id FROM group_members WHERE group_id IS NOT NULL')
                if rid in library]
            assert not assigned, assigned
            members = publish_keyed(store, groups, now=1234)
            assert members.keys() == set(keys)

    controller.work.command(publish_radio_groups)
    for index, genre in enumerate(genres):
        tracks.extend({**dict(track),
                       'genre': genre, 'year': '2001'} for track in pool[index * 8:(index + 1) * 8])
    publish_bundles(store, {'all': {'wheelhouse': tracks},
                            '_radio': {'members': {'all': [track['key'] for track in tracks]}}}, 1234)
    monkeypatch.setattr(radio_session, "RadioCandidates", RadioCandidates)


def maintain(controller):
    """Exercise the recurring app maintenance operation on its actual reader."""
    controller.work.coordinator.submit(
        lambda: controller._maintain_recordings(controller.session)).result(20)
    wait_for_preparation(controller)


def test_app_maintenance_upgrades_fallback_without_changing_saved_queue(poc, monkeypatch):
    from yt_playlist.rec import content_model, embedding_training as training, embedding_vectors as embed

    c, remote, frames, _, pool = poc
    c.start()
    play(c, "v2")
    s, original = c.session, c.session.candidates
    tracks, heard, choices = list(s.tracks), list(s.heard), dict(s.choices)
    active = s.directions.slots[s.directions.active]
    queue = list(active["tracks"])
    prepare_radio_track_groups(c, pool, monkeypatch)

    def forbidden(*args, **kwargs):
        pytest.fail("Radio recovery must reuse prepared pools without loading or fitting the full model")

    monkeypatch.setattr(embed, "load_content_vectors", forbidden)
    monkeypatch.setattr(training, "build_vectors_from_baskets", forbidden)
    monkeypatch.setattr(content_model, "build_library_content", forbidden)
    monkeypatch.setattr(c.ctx.store.rec_model, "content_generation", forbidden)
    maintain(c)

    assert s.candidates is not original and s.candidates is s.directions.candidates
    assert len(s.candidates.modes) == 4
    assert len({b["cluster_id"] for b in c.status()["directions"]}) == 4
    assert c.status()["active"]
    assert s.tracks == tracks and s.heard == heard and s.choices == choices
    assert s.directions.slots[s.directions.active]["id"] == active["id"]
    assert s.directions.slots[s.directions.active]["tracks"] == queue
    assert c.ctx.bridge.now_playing is None
    assert [entry['identity_key'] for entry in saved(c)['entries']] == [t['key'] for t in tracks]
    assert not any(frame['type'] == 'navigate' for frame in frames)
    checkpoint = c.persistence.load()
    assert 'fingerprint' not in checkpoint


def test_explicit_selected_source_survives_late_prepared_pool_upgrade(poc, monkeypatch):
    c, remote, _, _, pool = poc
    c.start()
    play(c, "v2")
    s, original = c.session, c.session.candidates
    branch = c.status()["directions"][2]
    assert c.select(branch["id"], c.status()["menu_id"])['ok']
    wait_for_preparation(c)
    assert s.directions.active == 2
    selected = [track['key'] for track in s.directions.slots[2]['tracks']]
    saved_ids = [entry['identity_key'] for entry in saved(c)['entries']]
    prepare_radio_track_groups(c, pool, monkeypatch)
    maintain(c)
    assert s.candidates is not original
    assert s.directions.active == 2
    assert s.directions.slots[2]['id'] == branch['id']
    assert [track['key'] for track in s.directions.slots[2]['tracks']] == selected
    assert [entry['identity_key'] for entry in saved(c)['entries']] == saved_ids
    assert s.position == 1 and c.ctx.bridge.now_playing is None


def test_missing_pools_keep_the_menu_stable_until_scheduled_preparation(poc):
    c, remote, *_ = poc
    c.start()
    play(c, "v2")
    s, original = c.session, c.session.candidates
    menu = c.status()["menu_id"]
    maintain(c)
    s.candidates_checked_at = 0
    maintain(c)
    assert s.candidates is original and c.status()["menu_id"] == menu
    assert [entry['identity_key'] for entry in saved(c)['entries']] == [track['key'] for track in s.tracks]


def test_shared_publication_keeps_fallback_without_rebuilding_candidates(poc, monkeypatch):
    c, remote, frames, _, pool = poc
    assert c.start()['ok']
    play(c, 'v2')
    session = c.session
    original = session.candidates
    directions = c.status()['directions']
    playlist = session.local_id

    prepare_radio_track_groups(c, pool, monkeypatch)
    store = c.ctx.store
    grouped = store._fixture_bundle_payload
    partial = [dict(track) for track in pool[:8]]
    publish_bundles(store, {'all': {'wheelhouse': partial}}, 1235)
    production = radio_session.RadioCandidates
    builds = []

    def build(*args, **kwargs):
        builds.append(True)
        return production(*args, **kwargs)

    monkeypatch.setattr(radio_session, 'RadioCandidates', build)
    for _ in range(3):
        session.candidates_checked_at = 0
        maintain(c)
        assert session.candidates is original and c.status()['directions'] == directions
    assert not builds

    publish_bundles(store, grouped, 1236)
    session.candidates_checked_at = 0
    maintain(c)
    assert builds == [True] and len(session.candidates.modes) == 4
    assert c.session is session and session.local_id == playlist
    assert c.ctx.bridge.now_playing is None
    assert not any(frame['type'] == 'navigate' for frame in frames)


def test_failed_pool_upgrade_preserves_the_existing_streams_until_retry(poc, monkeypatch):
    c, remote, _, _, pool = poc
    c.start()
    play(c, "v2")
    s, candidates = c.session, c.session.candidates
    directions, menu = s.directions, c.status()["menu_id"]
    prepare_radio_track_groups(c, pool, monkeypatch)
    factory = radio_session.RadioCandidates

    def fail(*args, **kwargs):
        raise RuntimeError("Temporary preparation failure")

    monkeypatch.setattr(radio_session, 'RadioCandidates', fail)
    with pytest.raises(RuntimeError, match="Temporary preparation failure"):
        maintain(c)
    assert s.candidates is candidates and s.directions is directions
    assert c.status()["menu_id"] == menu
    assert len(c.status()["directions"]) == 4
    monkeypatch.setattr(radio_session, 'RadioCandidates', factory)
    s.candidates_checked_at = 0
    maintain(c)
    assert s.candidates is not candidates and len(s.candidates.modes) == 4
    assert [entry['identity_key'] for entry in saved(c)['entries']] == [track['key'] for track in s.tracks]


def test_metadata_enrichment_is_requested_only_after_render_and_bad_fit_is_replaced(poc, monkeypatch):
    c, *_ = poc
    requests = []
    monkeypatch.setattr(c.ctx.enrich_worker, 'prioritize', lambda keys: requests.append(list(keys)))
    c.start()
    play(c, "v1")
    assert not requests
    s = c.session
    c.seen(s.directions.menu_id)
    c.seen(s.directions.menu_id)
    assert len(requests) == 1
    assert requests[0][0] == s.tracks[0]["key"]
    committed = saved(c)['entries']
    committed_keys = {entry['identity_key'] for entry in committed}
    # Saved upcoming occurrences keep their deliberate audio source. Challenge
    # a tentative recommendation so enrichment must repair every preview that
    # contains it without rewriting the queue already promised to the listener.
    old = next(track for track in s.directions.slots[1]['tracks']
               if track['key'] not in committed_keys)

    def enriched(tracks):
        for track in tracks:
            if track['key'] == old['key']:
                track.update(genre='Metal', year='2000')
        return True

    model = s.candidates.planning_model()
    monkeypatch.setattr(model, 'refresh_metadata', enriched)
    monkeypatch.setattr(model, "fits", lambda track, anchor: track["video_id"] != old["video_id"])
    maintain(c)
    assert s.metadata_revision == 1
    assert old['video_id'] in s.metadata_rejected
    assert all(old["video_id"] not in [t["video_id"] for t in b["tracks"]] for b in s.directions.slots), {
        'rejected': sorted(s.metadata_rejected),
        'blocked': sorted(s.directions.blocked),
        'slots': [[t['video_id'] for t in branch['tracks']] for branch in s.directions.slots],
    }
    assert saved(c)['entries'] == committed
    assert s.position == 0 and c.ctx.bridge.now_playing is None


def test_radio_refreshes_metadata_for_current_and_played_table_rows(poc, monkeypatch):
    from yt_playlist.rec.radio_candidates import RadioCandidates

    c, *_ = poc
    requests = []
    monkeypatch.setattr(c.ctx.enrich_worker, 'prioritize', lambda keys: requests.append(list(keys)))
    c.start()
    play(c, "v1")
    play(c, "v2")
    s = c.session
    c.seen(s.directions.menu_id)
    assert requests[0][:2] == [s.tracks[1]["key"], s.tracks[0]["key"]]
    ids = c.ctx.store.tracks.track_ids_for_videos([t["video_id"] for t in s.tracks[:2]])
    for track in s.tracks[:2]:
        tid = ids[track["video_id"]]
        seed_enrichment(c.ctx.store, tid, "Techno", "2001")
    # Use the production catalog refresh against the fixture's deterministic sampler.
    model = s.candidates.planning_model()
    model.store = c.ctx.store
    model.read_store = c.ctx.store
    from yt_playlist.controllers.radio_inputs import inputs_for
    model.inputs = inputs_for(c.ctx.store)
    model.affinities = {}
    model._credit_cache = {}
    model.prepared = SimpleNamespace(track_facts=lambda kind, keys, load: load(keys))
    # Bind hydration to each detached candidate copy, rather than closing over
    # the live model and silently bypassing the worker's publication boundary.
    monkeypatch.setattr(type(model), '_rotation_facts', RadioCandidates._rotation_facts, raising=False)
    monkeypatch.setattr(type(model), '_energy', lambda self, tracks: False, raising=False)
    monkeypatch.setattr(type(model), '_artist_credits', RadioCandidates._artist_credits, raising=False)
    monkeypatch.setattr(type(model), 'refresh_metadata', RadioCandidates.refresh_metadata)
    maintain(c)
    state = c.status()
    assert state["metadata_revision"] == 1
    assert all(t["genre"] == "Techno" and t["year"] == "2001" for t in state["tracks"][:2])
    assert state["position"] == 1


