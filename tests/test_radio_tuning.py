"""Shared controls, bounded NOW evidence and staggered radio alternatives."""
from types import SimpleNamespace
from collections import Counter
from contextlib import contextmanager
import time
from tests.enrichment_support import seed_enrichment

import numpy as np
import pytest

from tests.conftest import memory_store
from tests.group_support import publish_keyed
from yt_playlist.library import ratings
from yt_playlist.rec import embedding_vectors as embed, musical_character, radio_tuning, rec_params
from yt_playlist.rec.radio_candidates import RadioCandidates, CLUSTER_POOL_LIMIT
from yt_playlist.rec.radio_directions import RadioDirections
from tests.musical_support import prepare_profiles, publish_intensities
from yt_playlist.repos import radio_provenance
from yt_playlist.core.db_writes import atomic_write
from tests.recommendation_support import publish_bundles, seed_publication_subjects
from tests.prepared_fixture_support import prepared_template, roots
from tests.store_fixture_support import file_consumer_store as store


def prepare_tuning(store):
    tracks = []
    genres = ("Ambient", "Techno")
    for mid, label in enumerate(genres, 1):
        for i in range(12):
            vid = f"m{mid}-{i}"
            key = f'{vid}|artist {vid}'
            track = dict(key=key, video_id=vid, title=vid, artist=f"Artist {vid}", genre=label, year="2001")
            tracks.append(track)
    seed_publication_subjects(store, [{**track, 'duration_s': 200, 'year': '2001'} for track in tracks],
                              discoveries=[track['key'] for track in tracks if int(track['video_id'].split('-')[1]) >= 6])
    store.rec_ledger.record_recommendation_outcomes('heard', 'start',
        [track['key'] for track in tracks if int(track['video_id'].split('-')[1]) < 6], 1)
    publish_keyed(store, [(genre, [track['key'] for track in tracks
                                  if track['genre'] == genre and int(track['video_id'].split('-')[1]) < 6], character)
                                       for genre, character in zip(genres, (.1, .9))])
    lanes = {'wheelhouse': [], 'fresh': []}
    for track in tracks:
        lane = 'fresh' if int(track['video_id'].split('-')[1]) >= 6 else 'wheelhouse'
        lanes[lane].append(track)
    publish_bundles(store, {'all': lanes, '_radio': {'members': {'all': [track['key'] for track in tracks]}}})
    prepare_profiles(store)
    publish_intensities(store, {track['key']: .02 if track['genre'] == 'Ambient' else .98 for track in tracks})
    return tracks


@pytest.fixture(scope='module')
def radio_tuning_template(_pristine_current_schema):
    with prepared_template(_pristine_current_schema, prepare_tuning) as template:
        yield template


@pytest.fixture
def prepared(store, radio_tuning_template):
    return radio_tuning_template.restore(store)


def set_release_years(store, tracks):
    years = {track['video_id']: 1960 + 10 * (index % 6) for index, track in enumerate(tracks)}
    entries = store.tracks.track_ids_for_videos(years)
    for video, year in years.items():
        store.tracks.metadata_choices.select(entries[video], 'mb_year', str(year), 'musicbrainz', now=1)
    return years


def assert_saved_radio(controller, provider):
    from tests.test_playlist_mirroring import settle_mirror

    session = controller.session
    saved = controller.ctx.store.playlists.device_playlist(session.local_id)['entries']
    assert [row['identity_key'] for row in saved] == [track['key'] for track in session.tracks]
    mirror = controller.ctx.store.youtube.mirror_state(session.local_id)
    desired = [track['video_id'] for track in session.tracks]
    projected = provider.playlists[mirror['provider_playlist_id']]['tracks']
    assert set(desired).issubset({row['videoId'] for row in projected})
    if provider.requirements:
        assert [item['videoId'] for item in provider.requirements[-1]] == desired
    assert controller.work.start_worker(settle_mirror,
        args=(controller.ctx.store.youtube, session.local_id,
              controller.ctx.client_provider())).result(10) == 'confirmed'
    projected = provider.playlists[mirror['provider_playlist_id']]['tracks']
    assert [row['videoId'] for row in projected] == desired
    return saved


def test_prepared_tuning_copies_keep_owned_files_and_mutations_private(
        memory_store, file_backed_store, radio_tuning_template):
    store = memory_store
    template = radio_tuning_template
    first, second = template.restore(store), template.restore(file_backed_store)
    assert len(first) == 24 and first == second == template.result
    from yt_playlist.repos import live_group_queries
    groups = live_group_queries.member_keys(template.source.conn)
    assert len(set(groups.values())) == 2
    keys = [track['key'] for track in first]
    profiles = template.source.musical_profiles.by_keys(keys)
    assert len(profiles) == 24
    for target in (store, file_backed_store):
        assert target.musical_profiles.by_keys(keys) == profiles
        owned = roots(target.conn)
        for name, source in template.files.items():
            assert owned[name] != source
            for path in source.rglob('*'):
                if path.is_file():
                    copy = owned[name] / path.relative_to(source)
                    assert copy.read_bytes() == path.read_bytes()
                    assert (copy.stat().st_dev, copy.stat().st_ino) != (path.stat().st_dev, path.stat().st_ino)
    assert set(roots(store.conn).values()).isdisjoint(roots(file_backed_store.conn).values())
    first[0]['title'] = 'Private track edit'
    store._fixture_bundle_payload['all']['wheelhouse'].clear()
    store.settings.set_setting('private_tuning_fixture', 'first')
    assert second == template.result
    for other in (template.source, file_backed_store):
        assert other.settings.get_setting('private_tuning_fixture') is None
        assert len(other._fixture_bundle_payload['all']['wheelhouse']) == 12


def candidate(store, **values):
    result = RadioCandidates(store, 100_000, {**radio_tuning.DEFAULTS, **values})
    result.rng.seed(3)
    return result


@pytest.mark.parametrize("bad", [None, [], {}, {**radio_tuning.DEFAULTS, "other": .5},
    {**radio_tuning.DEFAULTS, "energy": float("nan")}, {**radio_tuning.DEFAULTS, "energy": float("inf")},
    {**radio_tuning.DEFAULTS, "comfort": True}, {**radio_tuning.DEFAULTS, "theme": -.1},
    {**radio_tuning.DEFAULTS, "journey": "road_trip"}, {**radio_tuning.DEFAULTS, "journey": []}])
def test_controls_reject_invalid_input(bad):
    with pytest.raises(ValueError):
        radio_tuning.controls(bad)


def test_stream_sequencing_changes_the_saved_future_and_survives_rejoin(store, prepared, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tests.radio_session_support import play, radio_controller, wait_for_preparation
    from yt_playlist.web import radio_recording_playback, radio_session
    from yt_playlist.web.routes import radio_session as routes

    years = set_release_years(store, prepared)
    controls = {**radio_tuning.DEFAULTS, 'theme': 1., 'comfort': 1.}
    with radio_controller(monkeypatch, store, prepared) as (controller, remote, frames, _, _):
        monkeypatch.setattr(radio_session, 'RadioCandidates', RadioCandidates)
        monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', RadioCandidates)
        remote.get_song = lambda video: {'videoDetails': {'lengthSeconds': '200'}}
        controller.ctx.now_fn = lambda: 1_000_000.
        current = prepared[0]['video_id']
        assert controller.start(current)['ok']
        play(controller, current)
        assert len(controller.session.tracks) == 3
        session = controller.session
        # Planning can hydrate internal ranking metadata. The songs the user
        # heard, their displayed details and playback positions must stay put.
        def heard(radio=controller):
            return [tuple(t.get(field) for field in ('recording_id', 'key', 'video_id',
                    'radio_position', 'title', 'artist', 'duration', 'year'))
                    for t in radio.status()['history']]
        history = heard()
        assert history
        head = assert_saved_radio(controller, remote)[0]
        app = FastAPI()
        app.include_router(routes.build(controller.ctx))
        with TestClient(app) as client:
            upcoming = []
            for journey in ('time_machine', 'throwback'):
                response = client.post('/radio/tune', json={**controls, 'journey': journey}).json()
                assert response['ok'] and response['tuning']['journey'] == journey
                wait_for_preparation(controller)
                upcoming.append(session.tracks[1]['video_id'])
                assert controller.session is session
                assert assert_saved_radio(controller, remote)[0] == head and heard() == history
                assert controller.ctx.bridge.now_playing is None
                assert not any(frame['type'] == 'navigate' for frame in frames)
            assert years[upcoming[0]] < years[upcoming[1]]
            assert controller.persistence.load()['tuning']['journey'] == 'throwback'
            energy_start = session.directions.energy_start
            assert energy_start == len(session.heard)
        wait_for_preparation(controller)
        controller.work.command(controller.stop_workers)
        rejoined = radio_session.PlaylistRadio(controller.ctx)
        controller.ctx.radio = rejoined
        monkeypatch.setattr(rejoined, '_start_monitor', lambda *args, **kwargs: None)
        try:
            rejoined.join()
            assert rejoined.session
            assert rejoined.status()['tuning']['journey'] == 'throwback'
            assert rejoined.session.directions.energy_start == energy_start
            restored = rejoined.tune({**controls, 'journey': None})
            assert restored['ok'] and restored['tuning'] == controls
            wait_for_preparation(rejoined)
            assert heard(rejoined) == history
            assert assert_saved_radio(rejoined, remote)[0] == head
        finally:
            rejoined.work.coordinator.call(rejoined.stop_workers)


@pytest.mark.parametrize('handoff', ['selected', 'rotated', 'during_apply', 'restored'])
@pytest.mark.parametrize('repeated', [False, True])
def test_style_change_resequences_an_explicit_song_continuation(store, prepared, monkeypatch, handoff, repeated):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tests.radio_session_support import play, radio_controller, wait_for_preparation
    from yt_playlist.web import radio_recording_playback, radio_session
    from yt_playlist.web.routes import radio_session as routes

    set_release_years(store, prepared)
    controls = {**radio_tuning.DEFAULTS, 'theme': 1., 'comfort': 1.}
    with radio_controller(monkeypatch, store, prepared) as (controller, remote, frames, _, _):
        monkeypatch.setattr(radio_session, 'RadioCandidates', RadioCandidates)
        monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', RadioCandidates)
        remote.get_song = lambda video: {'videoDetails': {'lengthSeconds': '200'}}
        controller.ctx.now_fn = lambda: 1_000_000.
        current = prepared[0]['video_id']
        assert controller.start(current)['ok']
        play(controller, current)
        session = controller.session
        history = controller.status()['history']
        head = assert_saved_radio(controller, remote)[0]

        def restart(previous):
            wait_for_preparation(previous)
            previous.work.command(previous.stop_workers)
            reopened = type(previous)(previous.ctx)
            previous.ctx.radio = reopened
            monkeypatch.setattr(reopened, '_start_monitor', lambda session: None)
            # radio_controller owns every restored controller on this context
            # and joins them before closing their shared coordinator.
            state = reopened.join()
            assert state['active'] and reopened.session
            assert reopened.session.episode_id == previous.session.episode_id
            wait_for_preparation(reopened)
            return reopened, reopened.session

        def displayed_history(rows):
            return [(row['video_id'], row['title'], row['artist']) for row in rows]

        app = FastAPI()
        app.include_router(routes.build(controller.ctx))
        with TestClient(app) as client:
            assert client.post('/radio/tune', json={**controls, 'journey': 'throwback'}).json()['ok']
            wait_for_preparation(controller)
            state = controller.status()
            branch = next(direction for direction in state['directions'] if direction['active'])
            old_plan = [track['video_id'] for track in branch['tracks']]
            assert len(old_plan) == 6
            # The first two previews are already saved current+2 successors.
            # Choose the third to exercise an explicit new continuation head.
            skipped, target = old_plan[0], old_plan[2]
            assert target not in {track['video_id'] for track in session.tracks}
            chosen = next(track for track in branch['tracks'] if track['video_id'] == target)
            choice = {'proposal_id': branch['id'], 'menu_id': state['menu_id'], 'recording_key': chosen['key']}
            selected = client.post('/radio/select', json=choice).json()
            assert selected['ok'] and len(selected['entries']) == 1
            occurrence = selected['entries'][0]['occurrenceId']
            wait_for_preparation(controller)
            selected_row = next(row for row in assert_saved_radio(controller, remote) if row['id'] == occurrence)

            def rotate():
                assert controller.rotate_recording(session.episode_id, occurrence)['ok']

            if handoff in ('rotated', 'restored'):
                rotate()
                wait_for_preparation(controller)
            if handoff == 'restored':
                controller, session = restart(controller)

            with monkeypatch.context() as admission:
                if handoff == 'during_apply':
                    prepare = controller.recordings.prepare_tuning

                    def prepare_then_rotate(active, values):
                        result = prepare(active, values)
                        rotate()
                        return result

                    admission.setattr(controller.recordings, 'prepare_tuning', prepare_then_rotate)
                first_style = 'warm_up' if repeated else 'time_machine'
                response = client.post('/radio/tune', json={**controls, 'journey': first_style}).json()
                assert response['ok'] and response['tuning']['journey'] == first_style
            wait_for_preparation(controller)
            if repeated:
                response = client.post('/radio/tune', json={**controls, 'journey': 'time_machine'}).json()
                assert response['ok']
                wait_for_preparation(controller)

            # A song click has committed an exact occurrence for Play. Retuning
            # must retain it even when its independent slot event arrives later.
            rows = assert_saved_radio(controller, remote)
            assert rows[:2] == [head, selected_row]
            assert sum(row['identity_key'] == chosen['key'] for row in rows) == 1
            assert displayed_history(controller.status()['history'][:len(history)]) == displayed_history(history)
            expected_history = [current] if handoff == 'selected' else [current, target]
            assert [track['video_id'] for track in controller.status()['history']] == expected_history
            assert controller.persistence.load()['tuning']['journey'] == 'time_machine'
            if handoff == 'selected':
                rotate()
                wait_for_preparation(controller)
            active = next(direction for direction in controller.status()['directions'] if direction['active'])
            offered = [track['video_id'] for track in active['tracks']]
            assert skipped not in offered and target not in offered
            assert offered[:2] == [track['video_id'] for track in session.tracks[2:4]]
            assert controller.ctx.bridge.now_playing is None
            assert not any(frame['type'] == 'navigate' for frame in frames)


def prepare_rotation(store):
    tracks = [dict(key=f'{kind}-{i}', video_id=f'{kind}-{i}', title=f'{kind}-{i}',
        artist=f'Artist {kind}-{i}', genre='Ambient', duration_s=200)
        for kind in ('familiar', 'unplayed', 'new') for i in range(128)]
    seed_publication_subjects(store, tracks, discoveries=[t['key'] for t in tracks[256:]])
    for track in tracks:
        track.pop('duration_s')
    account = store.accounts.upsert_account('rotation', None, True)
    with atomic_write(store):
        store.conn.executemany('INSERT INTO play_events(account_id,recording_id,video_id,played_at,is_generated) '
            'SELECT ?,r.id,?, ?,0 FROM recordings r WHERE r.identity_key=?',
            [(account, track['video_id'], 1 + day * 86400, track['key'])
             for track in tracks[:128] for day in range(10)])
        store.conn.executemany("INSERT INTO rec_feedback(surface,item_key,kind,scope,created_at) "
            "VALUES ('like',?,'like','',1)", [(track['key'],) for track in tracks[:128]])
    keys = [track['key'] for track in tracks]
    publish_keyed(store, [('Ambient', keys[:256], .1)])
    publish_bundles(store, {'all': {'wheelhouse': tracks[:48], 'comfort': tracks[:48],
        'explore': tracks[128:224], 'fresh': tracks[256:]},
        '_radio': {'space': embed.content_space_id(store), 'members': {'all': keys}}},
        fresh=tracks[256:])
    return tracks


@pytest.fixture(scope='module')
def radio_rotation_template(_pristine_current_schema):
    with prepared_template(_pristine_current_schema, prepare_rotation) as template:
        yield template


@pytest.mark.parametrize('comfort,launch', [(0, None), (.5, None), (1, None),
    (.5, 'direct'), (.5, 'playlist'), (.5, 'missing-allocation')])
def test_discovery_and_comfort_use_current_listening_and_ownership(
        store, radio_rotation_template, comfort, launch, record_property, monkeypatch):
    prepared = radio_rotation_template.restore(store)
    if launch:
        from tests.radio_session_support import radio_controller, play, wait_for_preparation
        from yt_playlist.web import radio_recording_playback, radio_session
        from yt_playlist.web.radio_session import PlaylistRadio

        with radio_controller(monkeypatch, store, prepared) as (c, remote, _, _, _):
            # Only provider I/O is controlled. Keep real initial creation, SQL
            # readback, listening evidence, planning and checkpoint restoration.
            monkeypatch.setattr(radio_session, 'RadioCandidates', RadioCandidates)
            monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', RadioCandidates)
            remote.get_song = lambda video: {'videoDetails': {'lengthSeconds': '200'}}
            c.ctx.now_fn = lambda: 1_000_000.
            if launch == 'playlist':
                account = store.accounts.get_master_account().id
                pid = store.playlists.upsert_playlist(account, 'PLSOURCE', 'Source', 3, '', 1)
                videos = ['unplayed-0', 'new-0', 'familiar-0']
                ids = store.tracks.track_ids_for_videos(videos)
                store.playlists.set_playlist_tracks(pid, [ids[video] for video in videos])
                result = c.start(playlist_id=pid)
            else:
                result = c.start(seed_video_id='unplayed-0')
            assert result['ok'], result
            wait_for_preparation(c)
            if launch != 'playlist':
                play(c, 'unplayed-0')
            initial = list(c.session.tracks)
            assert len(initial) == 3
            assert {t.get('_radio_rotation_slot') for t in initial} == {'familiar', 'unplayed', 'new'}, [
                (track['key'], track.get('_radio_rotation_slot')) for track in initial]

            def listen(video):
                key = store.tracks.identity_key_for_video(video)
                store.rec_ledger.record_recommendation_outcomes(f'launch:{video}', 'start', [key],
                    c.ctx.now_fn(), generated=True)
                play(c, video)

            for track in initial:
                assert track['_radio_rotation_slot'] == track['key'].split('-')[0]
                listen(track['video_id'])
            while len(c.session.heard) < 7:
                listen(c.session.tracks[c.session.position + 1]['video_id'])
            assert len(c.session.heard) == 7
            saved = c.persistence.load()
            assert all(t.get('_radio_rotation_slot') for t in saved['tracks'])
            c.work.command(c.stop_workers)
            restored = PlaylistRadio(c.ctx)
            c.ctx.radio = restored
            monkeypatch.setattr(restored, '_start_monitor', lambda *args, **kwargs: None)
            if launch == 'missing-allocation':
                # Missing allocation metadata must not relabel issued slots
                # using newer facts after these generated starts were heard.
                for tracks in (saved['tracks'], saved['heard']):
                    for track in tracks[:3]:
                        track.pop('_radio_rotation_slot', None)
                        track['_radio_rotation'] = 'familiar'
                monkeypatch.setattr(restored.persistence, 'load', lambda: saved)
            try:
                restored.join()
                assert restored.session
                assert restored.tune({**radio_tuning.DEFAULTS, 'theme': .51})['ok']
                wait_for_preparation(restored)
                directions = restored.session.directions
                assert len(directions.slots) == 4
                first_choices = []
                for branch in directions.slots:
                    assert len(branch['tracks']) == 6
                    track = branch['tracks'][0]
                    first_choices.append(track['key'])
                assert len(set(first_choices)) == 4
                assert not restored.session.directions.pending
                assert [branch['tracks'][0]['key'] for branch in restored.session.directions.slots] == first_choices
                for branch in restored.session.directions.slots:
                    counts = Counter(t['key'].split('-')[0] for t in branch['tracks'])
                    assert all(1 <= counts[kind] <= 3 for kind in ('familiar', 'unplayed', 'new')), counts
                    assert counts['familiar'] == 2, counts
                # Fresh facts change after listening; allocation stays as issued.
                facts = store.radio_catalog.rotation_facts(t['key'] for t in initial)
                assert all(facts[t['key']]['heard'] for t in initial)
            finally:
                restored.work.coordinator.call(restored.stop_workers)
        return

    def sequence(comfort):
        c = candidate(store, comfort=comfort)
        history = [prepared[0]]
        try:
            for _ in range(120):
                chosen = c.next_track(history)
                assert chosen and chosen['key'] not in {t['key'] for t in history}
                history.append(chosen)
            return history[1:]
        finally:
            c.close()
    chosen = sequence(comfort)
    counts = Counter(t['key'].split('-')[0] for t in chosen)
    record_property('rotation', dict(comfort=comfort, counts=dict(counts)))
    if comfort == .5:
        assert all(35 <= counts[kind] <= 45 for kind in ('familiar', 'unplayed', 'new')), counts
        for start in range(0, 120, 24):
            window = Counter(t['key'].split('-')[0] for t in chosen[start:start + 24])
            assert all(window[kind] >= 6 for kind in ('familiar', 'unplayed', 'new')), window
    elif comfort == 0:
        assert counts['new'] >= 100 and counts['unplayed'] >= 15 and not counts['familiar'], counts
    else:
        assert counts == {'familiar': 120}


def test_middle_uses_style_and_energy_while_themed_pins_the_playing_genre(store, prepared):
    chill = candidate(store, theme=.5, energy=0)
    chill.now_posterior, chill.now_gain = {"2": 1}, 2
    for _ in range(5):
        assert chill.next_track([prepared[0]], target=prepared[-1])["genre"] == "Ambient"
    full = candidate(store, theme=.5, energy=1)
    assert full.next_track([prepared[0]], target=prepared[-1])["genre"] == "Techno"
    themed = candidate(store, theme=1)
    themed.now_posterior, themed.now_gain = {"2": 1}, 2
    assert themed.next_track([prepared[0]], target=prepared[-1])["genre"] == "Ambient"


def test_enrichment_updates_visible_metadata_and_intensity(store, prepared):
    c = candidate(store, energy=0)
    tid = store.tracks.upsert_track("missing", "Missing", "Artist", "", 200)
    track = {"key": store.tracks.catalog_subject(tid)["identity_key"], "video_id": "missing"}
    c.retain([track])
    seed_enrichment(store, tid, "hardcore", "2020")
    prepare_profiles(store)
    assert c.refresh_metadata([track])
    assert track["year"] == "2020"
    assert c.fits(track)
    assert musical_character.intensity_evidence(track) == (None, 0)
    assert not c.refresh_metadata([track])

    # A newly measured score changes the track's priority for a Chill pick,
    # while leaving the already offered track eligible as a fallback.
    publish_intensities(store, {track['key']: .95}, 1001)
    assert c.refresh_metadata([track])
    assert c.fits(track)
    assert musical_character.intensity_evidence(track) == (.95, 1)
    assert not c.refresh_metadata([track])


@pytest.fixture(params=['feedback', 'artist', 'genre', 'overlong'])
def cold_start_catalog(store, request):
    rejection = request.param
    account = store.accounts.upsert_account('main', None, True)
    rec_params.set_param(store, 'max_track_minutes', 5)
    tracks = [dict(key=f'cold-{index}|artist {index}', video_id=f'cold-{index}',
                   title=f'cold-{index}', artist=f'Artist {index}',
                   duration_s=9000 if index < 2 * CLUSTER_POOL_LIMIT and rejection == 'overlong' else 180,
                   genre='Jazz' if index < 2 * CLUSTER_POOL_LIMIT and rejection == 'genre' else None)
              for index in range(3 * CLUSTER_POOL_LIMIT + 7)]
    # Pagination consumes completed library membership, not provider ingestion.
    # Keep all three full pages and the short tail in actual SQL.
    seed_publication_subjects(store, tracks)
    if rejection == 'feedback':
        ratings.record_observations(store, account,
            {track['video_id']: 'DISLIKE' for track in tracks[:2 * CLUSTER_POOL_LIMIT]},
            source='sync', now=1000)
    elif rejection == 'artist':
        with atomic_write(store):
            for track in tracks[:2 * CLUSTER_POOL_LIMIT]:
                store.rec_model.record_feedback('for_you', 'artist:' + track['artist'], 'mute', now=1000)
    elif rejection == 'genre':
        family = store.genres.feature_axes(['Jazz'])['Jazz'][0]
        store.rec_model.set_weight('genre:' + family, 0, lo=0, now=1000)
    assert store.rec_model.recording_encoder() is None
    expected = {track['video_id'] for track in tracks[2 * CLUSTER_POOL_LIMIT:]}
    return SimpleNamespace(account=account, expected=expected, tracks=tracks, rejection=rejection)


def test_cold_start_pages_past_ineligible_prefix_without_overfilling(store, monkeypatch, cold_start_catalog):
    pages, read = [], store.radio_catalog.fallback_tracks

    def paged(limit, *, after=0):
        rows = read(limit, after=after)
        pages.append((after, [row['id'] for row in rows]))
        assert limit == CLUSTER_POOL_LIMIT and len(rows) <= limit
        return rows

    monkeypatch.setattr(store.radio_catalog, 'fallback_tracks', paged)
    c = candidate(store)
    assert len(c.pools['local']) == CLUSTER_POOL_LIMIT
    assert {t['video_id'] for t in c.pools['local']} <= cold_start_catalog.expected
    assert len({t['key'] for t in c.pools['local']}) == CLUSTER_POOL_LIMIT
    assert len(pages) == 3 and all(len(ids) == CLUSTER_POOL_LIMIT for _, ids in pages)
    assert [cursor for cursor, _ in pages] == [0, pages[0][1][-1], pages[1][1][-1]]
    c.close()


def test_cold_start_routes_offer_eligible_tracks_and_launch_without_prepared_output(
        store, monkeypatch, cold_start_catalog):
    from fastapi.testclient import TestClient
    from tests.conftest import FakeClient, _track
    from yt_playlist.web.app import create_app

    expected, account = cold_start_catalog.expected, cold_start_catalog.account
    # Exercise real seed/start routes without prepared output or a supplied pool.
    provider = FakeClient(catalog={v: _track(v, v, f'Artist {v.split("-")[-1]}') for v in expected})
    app = create_app(store, lambda: {account: provider}, now_fn=lambda: 100_000)
    ctx, frames = app.state.ctx, []
    ctx.bridge._send = lambda frame: None
    monkeypatch.setattr(ctx.bridge, 'send_control', lambda frame, **kw: frames.append(frame) or True)
    monkeypatch.setattr(ctx.radio, '_start_monitor', lambda *args, **kw: None)
    store.settings.set_setting('onboard_listening_format', 'radio')
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            offer = client.get('/radio/seeds').json()
            assert len(offer['tracks']) == 16
            assert {t['video_id'] for t in offer['tracks']} <= expected
            if cold_start_catalog.rejection == 'overlong':
                seed = offer['tracks'][0]['video_id']
                started = client.post('/radio/start', json={
                    'video_id': seed, 'menu_id': offer['menu_id'],
                    'launch_id': 'cold-prefix'}).json()
                assert started['ok']
                assert started['app_owned'] and started['playlist_id']
                assert [entry['videoId'] for entry in started['entries']] == [seed]
                # Preparation may publish its saved/provider playlist at once.
                # This route returns the app entry; it never dispatches audio.
                assert not any(frame['type'] == 'navigate' for frame in frames)
                assert client.post('/radio/stop', json={'launch_id': 'cold-prefix'}).json()['ok']
    finally:
        ctx.radio.work.coordinator.shutdown()
        assert ctx.radio.work.coordinator.join(5)


def test_cold_start_exhausts_the_short_tail_without_choices(store, monkeypatch, cold_start_catalog):
    # Exhaustion walks every remaining page, then terminates with no choices.
    ratings.record_observations(store, cold_start_catalog.account,
        {track['video_id']: 'DISLIKE' for track in cold_start_catalog.tracks[2 * CLUSTER_POOL_LIMIT:]},
        source='sync', now=1000)
    pages, read = [], store.radio_catalog.fallback_tracks

    def paged(limit, *, after=0):
        rows = read(limit, after=after)
        pages.append(rows)
        assert limit == CLUSTER_POOL_LIMIT and len(rows) <= limit
        return rows

    monkeypatch.setattr(store.radio_catalog, 'fallback_tracks', paged)
    c = candidate(store)
    assert not c.pools['local'] and not c.seed_offer()
    assert len(pages) == 4 and len(pages[-1]) == 7
    c.close()


def test_cold_start_cancels_after_one_rejected_page(store, monkeypatch, cold_start_catalog):
    from yt_playlist.core.activity import WorkClosing, cancellable_work

    # Cancel after one rejected page, before admitting another page.
    pages, read = [], store.radio_catalog.fallback_tracks

    def paged(limit, *, after=0):
        rows = read(limit, after=after)
        pages.append(rows)
        return rows

    monkeypatch.setattr(store.radio_catalog, 'fallback_tracks', paged)
    with pytest.raises(WorkClosing), cancellable_work(lambda: bool(pages)):
        candidate(store)
    assert len(pages) == 1


def test_cold_start_combines_library_and_discovery_with_bounded_lookahead(store):
    familiar = [dict(key=f'song {i}|artist {i}', video_id=f'v{i}', title=f'Song {i}',
                     artist=f'Artist {i}', duration_s=200) for i in range(CLUSTER_POOL_LIMIT + 1)]
    fresh = [dict(key=f'fresh{i}', video_id=f'f{i}', title=f'Fresh {i}', artist=f'New Artist {i}',
                  duration_s=200) for i in range(CLUSTER_POOL_LIMIT + 1)]
    seed_publication_subjects(store, familiar + fresh, discoveries=[track['key'] for track in fresh])
    publish_bundles(store, {}, fresh=[{key: value for key, value in track.items() if key != 'duration_s'}
                                     for track in fresh])
    c = candidate(store, comfort=0)
    assert len(c.pools["local"]) == CLUSTER_POOL_LIMIT
    assert any(not t.get("_radio_fresh") for t in c.pools["local"])
    assert any(t.get("_radio_fresh") for t in c.pools["local"])
    assert {t['video_id'] for t in c.pools['local'] if t.get('_radio_fresh')} <= {t['video_id'] for t in fresh}


@pytest.mark.parametrize("cache", ["fresh", "expired", "different_model"])
def test_retuning_refreshes_live_group_now_without_loading_library_vectors(store, prepared, monkeypatch, cache):
    previous = candidate(store)
    version = previous.cluster_for(prepared[0])
    previous.now_posterior, previous.now_gain = {version: 1., "retired": .5}, 2.
    if cache == "different_model":
        previous.encoding_model = "old-model"
    now = 100_000 + (radio_tuning.NOW_REFRESH_SECONDS if cache == "expired" else 1)

    def unexpected_load(*args, **kwargs):
        pytest.fail("Retuning must use cached NOW evidence, without a full library snapshot or matrix")

    monkeypatch.setattr(store.rec_model, "content_generation", unexpected_load)
    monkeypatch.setattr(embed, "load_content_vectors", unexpected_load)
    updated = RadioCandidates(store, now, {**radio_tuning.DEFAULTS, "comfort": 0}, now_source=previous)
    assert updated.now_posterior == {}
    assert updated.now_gain == 0
    assert updated.now_sampled_at == now
    assert updated.tuning["comfort"] == 0
    assert updated.next_track([prepared[0]])


@pytest.mark.parametrize("base", [-2., 0., 2.])
def test_now_bonus_is_positive_bounded_and_neutral_at_zero_gain(base):
    assert radio_tuning.now_bonus(base, 1, 0) == base
    assert radio_tuning.now_bonus(base, .5, 2) > base
    assert radio_tuning.now_bonus(base, 1, 2) == pytest.approx(base + .12)


@pytest.mark.parametrize("evidence", ["organic", "thin", "old", "radio", "unmapped", "gain_zero"])
def test_now_uses_persisted_confidence_gated_evidence_without_sampling_on_picks(store, prepared, monkeypatch, evidence):
    iid = store.accounts.upsert_account("main", None, True)
    keys = [t["key"] for t in prepared[:3]]
    def load(*args, **kwargs):
        pytest.fail("Group evidence must not load library vectors")
    monkeypatch.setattr(embed, "load_content_vectors", load)
    if evidence == "gain_zero":
        rec_params.set_param(store, "now_gain", 0)
        rec_params.set_param(store, "session_alpha", 0)
    with store.conn:
        radio_provenance.remember(store.conn, 'PLRADIO', iid)
    assert radio_provenance.ids(store.conn) == ['PLRADIO']
    for i, key in enumerate(keys[:2] if evidence == "thin" else keys):
        at = 100_000 - i * 60 - (24 * 3600 if evidence == "old" else 0)
        store.history.record_play_event(iid, f'unknown-{i}' if evidence == "unmapped" else key,
            None if evidence == "unmapped" else prepared[i]["video_id"], at,
            playlist_ytm_id="PLRADIO" if evidence == "radio" else None)
    c = candidate(store)
    assert c.now_posterior == ({c.cluster_for(prepared[0]): 1.} if evidence == "organic" else {})
    monkeypatch.setattr(c, 'sample_now', load)
    for _ in range(5):
        c.next_track([prepared[0]])


def test_persisted_now_evidence_changes_a_future_choice_and_keeps_existing_directions(store, prepared, monkeypatch):
    iid = store.accounts.upsert_account("main", None, True)
    neutral = candidate(store, theme=0)
    before = neutral.next_track([])
    preferred = [t for t in prepared if t["genre"] != before["genre"]][:3]
    keys = [t["key"] for t in preferred]
    vector = [1., 0.] if preferred[0]["genre"] == "Ambient" else [0., 1.]
    monkeypatch.setattr(embed, "load_content_vectors", lambda *_args, **_kwargs: (
        keys, np.array([vector] * len(keys), dtype=np.float32), {k: i for i, k in enumerate(keys)}))
    for i, track in enumerate(preferred):
        store.history.record_play_event(iid, track["key"], track["video_id"], 100_000 - i * 60)
    influenced = candidate(store, theme=0)
    assert influenced.next_track([])["genre"] == preferred[0]["genre"]
    assert influenced.next_track([])["genre"] != before["genre"]

    plans = RadioDirections(influenced, prepared[0])
    history = [prepared[0]]
    plans.update(history, [], 0)
    selected = plans.slots[2]
    plans.activate(selected["id"])
    plans.update(history, [], 0)
    saved = plans.public([], transition=0)
    # Refreshing evidence only affects future planning, never a selected or visible plan.
    rec_params.set_param(store, "now_gain", 0)
    influenced.refresh_now(100_001)
    assert not plans.update(history, [], 0)
    assert plans.public([], transition=0) == saved
    assert plans.active == 2
    assert plans.slots[2]["id"] == selected["id"]


def directions():
    tracks = [dict(key=str(i), video_id=str(i), artist=str(i)) for i in range(1000)]
    def pick(history, excluded=(), **kwargs):
        used = set(excluded) | {t["video_id"] for t in history}
        return next((t for t in tracks if t["video_id"] not in used), None)
    pool = SimpleNamespace(next_track=pick, direction_anchor=lambda h, a, **kw: pick(h + a, **kw),
                           cluster_for=lambda t: "local", modes={})
    return RadioDirections(pool, tracks[0]), [tracks[0]]


@contextmanager
def stream_workers(session, listening):
    """Exercise independent readers and their ordinary writer finalizers."""
    from yt_playlist.core.activity import Activity
    from yt_playlist.web.radio_direction_jobs import RadioDirectionJobs

    work = Activity()
    jobs = RadioDirectionJobs(work, listening, lambda current: current is session, lambda *_args: None)
    try:
        yield work, jobs
    finally:
        jobs.cancel(session)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def wait_for_streams(work, session):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        work.command(lambda: None)
        if not session.directions_worker_active:
            assert not session.directions.pending
            return
        work.wait(.01)
    pytest.fail('Independent stream preparation did not finish')


def test_partly_refreshed_stream_menu_keeps_choice_without_mixing_scores(memory_store, monkeypatch):
    from experiments.investigations.recurring_choice_live import audit
    from yt_playlist.composition import playback_feedback
    from yt_playlist.rec import choice_evidence, recurring_choices
    from yt_playlist.web.radio_listening import RadioListening

    menu, history = directions()
    candidates = menu.candidates
    candidates.prepared_streams = True
    candidates.refresh_exclusions = lambda: None
    candidates.streams = SimpleNamespace()
    candidates.streams.stream_picker = lambda group, **_kwargs: lambda *args: None
    candidates.streams.alternative_pools = lambda history, active, retained, count, *args, **kwargs: [[] for _ in range(count)]
    candidates.tuning, candidates.now_posterior = {}, {}
    candidates.now_sampled_at = 0
    monkeypatch.setattr(recurring_choices, 'track_cues', lambda track, axes: {f"genre:{track['key']}": 1.})
    first = 1795530000.
    clock = [first]
    session = SimpleNamespace(directions=menu, candidates=candidates, episode_id='switch', heard=history,
                              transition=0)
    listening = RadioListening(memory_store, None, None, lambda: clock[0])

    def fit(decision, now, *args, **kwargs):
        context = recurring_choices.context(now, 'UTC')
        publication = 11 if now == first else 22
        return context, recurring_choices.Correction(publication, f"hour={context['contexts']['hour']}", {}, 1., {})

    def next_in_pool(pool, heard, target, feedback, excluded, *, recurring=None, record_recurring=False, **kwargs):
        track = candidates.next_track(heard, excluded)
        if record_recurring:
            return {**track, '_recurring_baseline': 1., '_recurring_projected': 1. + recurring.publication_id / 10}
        return track

    candidates.recurring_now = fit
    candidates.streams.next_in_pool = next_in_pool

    def capture():
        listening.capture_menu(session)
        return choice_evidence.opportunity(memory_store, menu.exposure_id)['recurring']

    def choose(shown, selected):
        choice_evidence.respond(memory_store, menu.exposure_id, 'visible', clock[0] + 1, visible=list(shown))
        choice_evidence.respond(memory_store, menu.exposure_id, 'choice', clock[0] + 2, option_id=selected)

    menu.offer_time = first
    assert menu.update(history, [], 0, force=True)
    held = {row['id'] for row in menu.public([], transition=session.transition) if not row['active']}
    original_id, original = menu.exposure_id, capture()
    choose(held, next(iter(held)))
    assert all(original['options'][key]['score_offer'] == original_id for key in held)

    clock[0] += 20
    menu.offer_time = clock[0]
    session.transition = 3
    assert menu.update(history, [], 3)
    shown = {row['id'] for row in menu.public([], transition=session.transition) if not row['active']}
    retained = held & shown
    assert len(retained) == 2
    refreshed, = shown - held
    current = capture()
    assert current['projection']['publication_id'] == 22
    assert current['options'][refreshed]['score_offer'] == menu.exposure_id
    assert all(current['options'][key]['projected'] is None for key in retained)
    assert choice_evidence.opportunity(memory_store, original_id)['recurring'] == original
    choose(shown, refreshed)

    # Capture is durable admission; this bare controller has no Ctx worker.
    # Project the actual ordered journal before querying the persisted audit.
    while memory_store.playback_feedback.pending():
        assert playback_feedback.drain(memory_store) > 0
    report = audit(memory_store.rec_ledger.evidence(), clock[0] + 3, since=first,
                   horizon=3600, timezone='UTC')['radio_switch']
    assert report['comparable_choices'] == 2 and report['paired_choices'] == 1
    assert report['paired_publications'] == [11]
    assert report['chosen_rank'] == {'ordinary_now': 2., 'recurring_now': 2.}


def test_filling_a_recovered_selection_keeps_its_skipped_prefix():
    import json
    from threading import RLock

    from yt_playlist.rec.radio_policy import RadioPolicy
    from yt_playlist.web import radio_persistence
    from yt_playlist.web.radio_listening import RadioListening
    from yt_playlist.web.radio_state import Phase, Session

    menu, history = directions()
    candidates = menu.candidates
    candidates.tuning = radio_tuning.DEFAULTS
    candidates.retain = lambda tracks: None
    candidates.refresh_exclusions = lambda now: None
    candidates.blocked = candidates.muted = set()
    menu.update(history, [], 0)
    branch = menu.slots[menu.active]
    skipped, chosen = branch['tracks'][:2]
    branch['tracks'] = [chosen]
    menu.filling = True
    menu.continuation_excluded.add(skipped['key'])
    queue = [*history, chosen]
    session = Session(candidates, 'Test', phase=Phase.PLAYING,
                      tracks=queue,
                      heard=history, position=0, furthest=0, directions=menu)

    def restore(state):
        return radio_persistence.restore(json.loads(state), candidates)

    session = restore(radio_persistence.encode(session))
    lock, now = RLock(), lambda: 10.
    policy = RadioPolicy(None, now)
    listening = RadioListening(None, policy, lock, now)
    with stream_workers(session, listening) as (work, jobs):
        jobs.request(session)
        wait_for_streams(work, session)
    # Another checkpoint keeps both the saved chosen head and skipped prefix,
    # without rebuilding a provider handoff or waiting for actual output.
    resumed = restore(radio_persistence.encode(session))
    with stream_workers(resumed, listening) as (work, jobs):
        jobs.request(resumed)
        wait_for_streams(work, resumed)
    tracks = resumed.directions.slots[resumed.directions.active]['tracks']
    assert tracks[0] == chosen
    assert skipped not in tracks
    assert skipped['key'] in resumed.directions.continuation_excluded
    assert policy.next_track(resumed.candidate_view()) == tracks[1]


def test_decay_replaces_one_unused_stream_per_song_and_polls_are_stable():
    d, history = directions()
    d.update(history, [], 0)
    assert list(d.decay.values()) == [5, 4, 3]
    assert [(b["decay_remaining"], b["decay_total"]) for b in d.public([], transition=0) if not b["active"]] == [
        (5, 5), (4, 5), (3, 5)]
    for transition in range(1, 10):
        previous = [b["id"] for b in d.slots]
        history.append(d.slots[d.active]["tracks"][0])
        d.update(history, [], transition)
        assert sum(d.slots[i]["id"] != previous[i] for i in range(4) if i != d.active) == int(transition >= 3)
        if transition < 3:
            assert [(b["decay_remaining"], b["decay_total"]) for b in d.public([], transition=transition) if not b["active"]] == [
                (5 - transition, 5), (4 - transition, 5), (3 - transition, 5)]
        else:
            assert sorted(d.decay.values()) == list(range(transition + 1, transition + 4))
            assert sorted((b['decay_remaining'], b['decay_total'])
                          for b in d.public([], transition=transition) if not b['active']) == [
                (1, 5), (2, 5), (3, 5)]
        stable = [b["id"] for b in d.slots]
        assert not d.update(history, [], transition)
        assert [b["id"] for b in d.slots] == stable


@pytest.mark.parametrize('changes', [1, 2, 3])
def test_app_slot_decay_advances_during_preparation_and_jobs_catch_up(changes, monkeypatch):
    import json
    from threading import Event, RLock

    from yt_playlist.rec.radio_policy import RadioPolicy
    from yt_playlist.web import radio_persistence
    from yt_playlist.web.radio_listening import RadioListening
    from yt_playlist.web.radio_projection import saved_view, status_view
    from yt_playlist.web.radio_state import Phase, Session

    menu, history = directions()
    candidates = menu.candidates
    candidates.tuning = radio_tuning.DEFAULTS
    candidates.retain = lambda tracks: None
    menu.update(history, [], 0)
    original = [branch['tracks'][0]['key'] for branch in menu.slots]
    heard = history + menu.slots[menu.active]['tracks'][:changes]
    for branch in menu.slots:
        branch['tracks'] = branch['tracks'][:1]
    menu.filling = True
    session = Session(candidates, 'Test', phase=Phase.PLAYING,
                      tracks=heard, heard=heard,
                      position=changes, furthest=changes, transition=changes, directions=menu)
    listening = RadioListening(None, RadioPolicy(None, lambda: 10.), RLock(), lambda: 10.)

    def progress(state):
        return [(branch['decay_remaining'], branch['decay_total'])
                for branch in state['directions'] if not branch['active']]

    expected = [(5 - changes, 5), (4 - changes, 5), (3 - changes, 5)]
    entered, release = Event(), Event()
    prepare = listening.prepare_direction

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return prepare(*args, **kwargs)

    monkeypatch.setattr(listening, 'prepare_direction', held)
    with stream_workers(session, listening) as (work, jobs):
        try:
            jobs.request(session)
            assert entered.wait(5)
            assert session.directions.pending
            # The app has already rotated its slot. Visible and restored decay
            # follow that timeline even while every preparation is held.
            assert progress(status_view(session, active=True, connected=True, now=10.)) == expected
            checkpoint = json.loads(radio_persistence.encode(session))
            assert progress(saved_view(checkpoint, active=True)) == expected
            restored = radio_persistence.restore(checkpoint, candidates)
            assert progress(status_view(restored, active=True, connected=True, now=10.)) == expected
            assert 'transition' not in vars(menu)
            assert 'transition' not in vars(restored.directions)
        finally:
            release.set()
        wait_for_streams(work, session)
    assert not session.directions.filling
    assert all(len(branch['tracks']) == 6 for branch in session.directions.slots)
    # The oldest expired alternative refreshes on its independent job; the
    # other two retain their original countdowns and visible song heads.
    assert session.transition == changes
    changed_heads = {slot for slot in (1, 2, 3)
                     if session.directions.slots[slot]['tracks'][0]['key'] != original[slot]}
    # A newly calculated expired stream may still choose the same best head.
    # It is the only slot permitted to replace its previously useful content.
    assert changed_heads <= ({3} if changes == 3 else set())
    if changes == 3:
        expected[-1] = (3, 5)
    assert progress(status_view(session, active=True, connected=True, now=10.)) == expected
    checkpoint = json.loads(radio_persistence.encode(session))
    assert progress(saved_view(checkpoint, active=True)) == expected


def test_radio_replans_for_membership_changes(store):
    menu, history = directions()
    menu.candidates.store = store
    original = store.tracks.upsert_track('0', 'Original', 'Studio artist', '', 200, True)
    store.tracks.upsert_track('1', 'Cover', 'Cover artist', '', 200, True)
    history[0]['key'] = store.tracks.catalog_subject(original)['identity_key']
    exclusions = []

    def tuned_heads(history, anchor, excluded, feedback, *, mix_position):
        exclusions.append(excluded - {'0'})
        return [{'key': str(i), 'video_id': str(i), 'artist': str(i)}
                for i in sorted({1, 2, 3, 4, 5} -
                                {int(video) for video in excluded if str(video).isdecimal()})[:4]]

    menu.candidates.streams = SimpleNamespace(tuned_heads=tuned_heads)

    def load_menu():
        assert menu.update(history, [], 0, depth=1)
        assert not menu.update(history, [], 0, depth=1)
        return menu.slots[menu.active]['tracks'][0]['video_id']

    assert load_menu() == '1'
    store.tracks.edit_recording_relationships('1', 'link', now=20, kind='cover_of', other_video='0')
    assert load_menu() == '2'
    assert exclusions == [{history[0]['key']}, {history[0]['key'], '1'}]


def test_switch_and_explicit_retuning_preserve_staggered_deadlines():
    d, history = directions()
    d.update(history, [], 0)
    saved = dict(d.decay)
    d.activate(d.slots[1]["id"])
    d.update(history, [], 0)
    assert 1 not in d.decay
    assert all(d.decay[slot] == saved[slot] for slot in (2, 3))
    assert d.decay[0] == saved[1]
    for transition in range(1, 8):
        history.append(d.slots[d.active]['tracks'][0])
        d.update(history, [], transition)
    saved = dict(d.decay)
    previous = [branch['id'] for branch in d.slots]
    assert d.update(history, [], 7, force=True)
    assert d.decay == saved
    assert all(branch['id'] != previous[slot] for slot, branch in enumerate(d.slots))
    assert sorted((b['decay_remaining'], b['decay_total'])
                  for b in d.public([], transition=7) if not b['active']) == [(1, 5), (2, 5), (3, 5)]


@pytest.mark.parametrize('transition', [2, 3])
def test_fast_retuning_only_renews_an_already_expired_deadline(transition):
    menu, history = directions()
    menu.update(history, [], 0)
    for change in range(1, transition):
        history.append(menu.slots[menu.active]['tracks'][0])
        menu.update(history, [], change)
    history.append(menu.slots[menu.active]['tracks'][0])
    original = dict(menu.decay)

    def tuned_heads(heard, anchor, excluded, feedback, **kwargs):
        heads = []
        for _ in range(4):
            heads.append(menu.candidates.next_track(heard + heads, excluded))
        return heads

    menu.candidates.streams = SimpleNamespace(tuned_heads=tuned_heads)
    assert menu.update(history, [], transition, force=True, depth=1)
    assert menu.filling
    assert menu.decay[1] == original[1] and menu.decay[2] == original[2]
    assert menu.decay[3] == (6 if transition == 3 else original[3])
    assert len(set(menu.decay.values())) == 3
    assert all(deadline > transition for deadline in menu.decay.values())


@pytest.mark.parametrize('kind', ['like', 'skip', 'exclusion'])
def test_feedback_preserves_countdowns_and_valid_previews_at_song_eight(kind):
    import json
    from threading import RLock

    from yt_playlist.rec.radio_policy import FeedbackUpdate, RadioPolicy
    from yt_playlist.web import radio_persistence
    from yt_playlist.web.radio_listening import RadioListening
    from yt_playlist.web.radio_projection import saved_view, status_view
    from yt_playlist.web.radio_state import Phase, Session

    menu, history = directions()
    candidates = menu.candidates
    candidates.tuning = radio_tuning.DEFAULTS
    candidates.retain = lambda tracks: None
    menu.update(history, [], 0)
    session = Session(candidates, 'Test', phase=Phase.PLAYING,
                      tracks=history, heard=history,
                      position=0, furthest=0, directions=menu)
    listening = RadioListening(None, RadioPolicy(None, lambda: 10.), RLock(), lambda: 10.)
    with stream_workers(session, listening) as (work, jobs):
        for transition in range(1, 8):
            history.append(session.directions.slots[0]['tracks'][0])
            session.position = session.furthest = session.transition = transition
            jobs.request(session)
            wait_for_streams(work, session)

        original = session.directions
        deadlines = dict(original.decay)
        choices = [branch['id'] for branch in original.slots]
        excluded = original.slots[1]['tracks'][0]['key'] if kind == 'exclusion' else None
        feedback = {history[-2]['key']: .45 if kind == 'like' else -.18} if not excluded else {}
        session.accept_feedback(FeedbackUpdate(frozenset({excluded} if excluded else ()), frozenset(), feedback, True))
        jobs.request(session)
        wait_for_streams(work, session)
    assert not session.feedback_dirty
    assert session.directions.decay == deadlines
    assert session.directions.feedback == feedback
    assert all(branch['id'] == choices[slot] for slot, branch in enumerate(session.directions.slots)
               if slot != 1 or not excluded)
    if excluded:
        assert session.directions.slots[1]['id'] != choices[1]
        assert all(track['key'] != excluded for branch in session.directions.slots for track in branch['tracks'])

    checkpoint = json.loads(radio_persistence.encode(session))
    restored = radio_persistence.restore(checkpoint, candidates)
    for view in (status_view(session, active=True, connected=True, now=10.),
                 saved_view(checkpoint, active=True),
                 status_view(restored, active=True, connected=True, now=10.)):
        assert sorted((branch['decay_remaining'], branch['decay_total'])
                      for branch in view['directions'] if not branch['active']) == [(1, 5), (2, 5), (3, 5)]


def test_retune_does_not_requeue_discarded_tracks_before_active_rebuild(store, monkeypatch):
    import threading
    from tests.radio_session_support import radio_controller, seed_completed_pool, wait_for_preparation

    pool = seed_completed_pool(store)
    with radio_controller(monkeypatch, store, pool) as (c, _remote, _frames, _workers, _pool):
        assert c.start(seed_video_id='v1')['ok']
        wait_for_preparation(c)
        assert [t['video_id'] for t in c.session.tracks] == ['v1', 'v2', 'v3']

        entered, release = threading.Event(), threading.Event()
        prepare = c.listening.prepare_direction

        def hold_forced_active(s, slot, *, force=False, **options):
            result = prepare(s, slot, force=force, **options)
            if slot == s.directions.active and force and not entered.is_set():
                entered.set()
                assert release.wait(5)
            return result

        monkeypatch.setattr(c.listening, 'prepare_direction', hold_forced_active)
        try:
            assert c.tune({**radio_tuning.DEFAULTS, 'comfort': 0.0})['ok']
            assert entered.wait(5)
            assert [t['video_id'] for t in c.session.tracks] == ['v1']
            # A leftover queue fill running before the forced active stream
            # publishes must not resurrect discarded pre-tuning preview tracks.
            c.queue._refill(c.session)
            c.queue.schedule_fill(c.session)
            assert [t['video_id'] for t in c.session.tracks] == ['v1']
            release.set()
            wait_for_preparation(c)
            assert [t['video_id'] for t in c.session.tracks] == ['v1', 'v32', 'v31']
            active = c.session.directions.slots[c.session.directions.active]
            assert [t['video_id'] for t in active['tracks'][:2]] == ['v32', 'v31']
        finally:
            release.set()
