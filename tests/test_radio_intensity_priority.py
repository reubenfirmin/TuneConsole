"""Requested intensity can change a stream's track group within the chosen genre."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.radio_candidate_support import intensity_inputs
from tests.radio_session_support import radio_controller, play, wait_for_preparation
from tests.store_fixture_support import bounded_consumer_schema, without_query_timing
from yt_playlist.repos import catalog_writes as catalog
from yt_playlist.rec import embedding_vectors, musical_character, radio_intensity, radio_tuning
from yt_playlist.rec.radio_candidates import CLUSTER_POOL_LIMIT, GENRE_POOL_LIMIT, RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_policy import RadioPolicy
from yt_playlist.web import radio_recording_playback, radio_session
from yt_playlist.web.database_reads import DatabaseReadMiddleware
from yt_playlist.web.routes import radio_session as radio_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('electronic', 'Electronic'), ('ambient', 'Ambient'))) as schema:
        yield schema


@pytest.fixture
def intensity_controller(store, intensity_inputs, monkeypatch):
    # Keep the original nine track groups and 110-track quiet tail. Prepared inputs
    # are controlled below RadioCandidates; controller SQL and playback are real.
    tracks = [track for rows in intensity_inputs.pools.values() for track in rows]
    for recording_id, track in enumerate(tracks, 1):
        track['recording_id'] = recording_id
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(id,identity_key,title,artist,unresolved_genre) VALUES (?,?,?,?,?)',
            [(i, t['key'], t['title'], t['artist'], t['genre']) for i, t in enumerate(tracks, 1)])
        store.conn.executemany('INSERT INTO track_sources(id,recording_id,video_id,title,artist,source_type) VALUES (?,?,?,?,?,?)',
            [(i, i, t['video_id'], t['title'], t['artist'], 'youtube') for i, t in enumerate(tracks, 1)])
        store.conn.executemany("UPDATE track_sources SET library_origin='observed',library_added_at=1 WHERE id=? AND library_origin IS NULL",
            [(i,) for i in range(1, len(tracks) + 1)])
        from yt_playlist.repos import source_metadata
        source_metadata.refresh_entries(store.conn, range(1, len(tracks) + 1))
    with radio_controller(monkeypatch, store, tracks) as state:
        entries = {t['video_id']: i for i, t in enumerate(tracks, 1)}

        def known_track(conn, video, *args, **kwargs):
            assert conn is store.conn
            return entries[video]

        # Metadata ingestion is below these controller checks; its real atomic
        # publication contracts are covered in repos/test_confirmed_playlist.py.
        monkeypatch.setattr(catalog, 'upsert', Mock(spec=catalog.upsert, side_effect=known_track))

        def candidates(_store, *args, **kwargs):
            assert _store is store
            result = RadioCandidates(intensity_inputs.store, *args, **kwargs)
            # Candidate scoring is the lower-layer policy tested above. These
            # controller checks consume controlled, measured candidate results
            # and keep real direction composition, playback and persistence.
            if result.tuning['energy'] == 0 and result.tuning['theme'] != 1:
                offered = intensity_inputs.pools['9'][12:]
            else:
                offered = [track for track in tracks
                           if track['genre'] == 'Electronic']
            offered = [track for track in offered
                       if radio_intensity.allows(track, result.tuning['energy'])]

            def next_track(history, *, excluded=(), **kwargs):
                used = {track['video_id'] for track in history} | set(excluded)
                track = next((track for track in offered if track['video_id'] not in used), None)
                if track is not None:
                    result.retain([track])
                return track

            result.next_track = Mock(spec=RadioCandidates.next_track, side_effect=next_track)
            result.direction_anchor = Mock(spec=RadioCandidates.direction_anchor,
                side_effect=lambda history, anchors, **kwargs: next_track(history + anchors, **kwargs))
            result.recurring_now = Mock(spec=RadioCandidates.recurring_now, return_value=(None, None))
            return result

        monkeypatch.setattr(radio_session, 'RadioCandidates', candidates)
        monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', candidates)
        yield state


def candidate(store, **tuning):
    return RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'theme': 1, 'energy': 0, **tuning})


@pytest.mark.parametrize('one_artist', [False, True])
def test_parallel_choices_space_collaborators_and_keep_thin_previews_full(
        intensity_inputs, request, monkeypatch, one_artist):
    inputs = intensity_inputs
    seed = inputs.pools['1'][0]
    credits = {}
    for group, tracks in inputs.pools.items():
        for index, track in enumerate(tracks):
            if track is not seed:
                # Unique displayed collaborations with one performer in common
                # across the otherwise highest-ranked recordings of each group.
                credits[track['key']] = [1 if one_artist else 1 + index, 1000 + len(credits)]
    inputs.store.artists.track_keys = lambda *, keys: {k: credits[k] for k in keys if k in credits}
    c = candidate(inputs.store, theme=.5, energy=.5)
    request.addfinalizer(c.close)
    monkeypatch.setattr(c, '_score', lambda t, *_: -100 * credits[t['key']][0])
    menu = RadioDirections(c, seed)
    menu.active = 3
    for slot in (3, 0, 1, 2):
        menu.update_slot(slot, [seed], [], 0, force=True, draw=('adjacent', set()))
    assert all(len(branch['tracks']) == 6 for branch in menu.slots)
    if not one_artist:
        for index in range(6):
            assert len({branch['tracks'][index]['artist_ids'][0] for branch in menu.slots}) == 4


@pytest.mark.parametrize('depth', [1, 6])
def test_on_air_previews_nearby_and_distant_destinations(intensity_inputs, request, monkeypatch, depth):
    c = candidate(intensity_inputs.store, theme=.5, energy=.5)
    request.addfinalizer(c.close)
    c.rng.seed(5)
    groups = {'1': ['2', '3', '4', '5'], '2': ['6'], '4': ['7'], '7': ['8'], '8': ['9']}
    monkeypatch.setattr(c, '_neighbours', lambda group: groups.get(group, []))
    targets = []
    stream_pool = c.streams.stream_pool

    def sample(group, history, excluded, **kwargs):
        tracks = stream_pool(group, history, excluded, **kwargs)
        if kwargs.get('limit') == 1 and tracks:
            targets.append((group, tracks[0]['key']))
        return tracks

    monkeypatch.setattr(c.streams, 'stream_pool', sample)
    history = [intensity_inputs.pools['1'][0]]
    directions = RadioDirections(c, history[0])
    directions.update(history, [], 0, force=True, depth=depth)
    if depth == 1:
        heads = [branch['tracks'][0]['key'] for branch in directions.slots]
        directions.fill(history, selected=0)
        assert [branch['tracks'][0]['key'] for branch in directions.slots] == heads

    assert {group for group, _ in targets} == {'6', '9'}
    assert len(targets) == 2
    tracks = [branch['tracks'] for branch in directions.slots]
    assert all(len(branch) == len({track['key'] for track in branch}) == 6 for branch in tracks)
    assert {c.cluster_for(track) for track in tracks[0]} <= {'1', '2', '3', '4', '5'}
    assert {track['key'] for branch in tracks for track in branch}.isdisjoint(key for _, key in targets)
    ends = {c.cluster_for(branch[-1]) for branch in tracks[1:]}
    assert {'6', '8'} <= ends


@pytest.mark.parametrize('thin_destination', [False, True])
def test_disconnected_stream_guides_diverge_before_the_last_song(
        intensity_inputs, request, monkeypatch, thin_destination):
    c = candidate(intensity_inputs.store, theme=.5, energy=.5)
    request.addfinalizer(c.close)
    c.rng.seed(5)
    neighbours = {'1': ['2', '3', '4', '5'], '6': ['7'], '9': ['8']}
    monkeypatch.setattr(c, '_neighbours', lambda group: neighbours.get(group, []))
    for group, value in [('2', .5), ('3', .3), ('4', .1), ('5', .9), ('7', .5), ('8', .5)]:
        c.modes[group]['medians'] = {'danceability': value}
    if thin_destination:
        stream_pool = c.streams.stream_pool

        def only_held_out_at_destination(group, history, excluded, **kwargs):
            if group == '6' and kwargs.get('limit') != 1:
                return []
            return stream_pool(group, history, excluded, **kwargs)

        monkeypatch.setattr(c.streams, 'stream_pool', only_held_out_at_destination)
    history = [intensity_inputs.pools['1'][0]]
    directions = RadioDirections(c, history[0])
    guided = {}
    compose = directions._guided_tracks

    def record(role, *args, **kwargs):
        tracks = compose(role, *args, **kwargs)
        if role in ('nearby', 'distant'):
            guided[role] = [c.cluster_for(track) for track in tracks]
        return tracks

    monkeypatch.setattr(directions, '_guided_tracks', record)
    directions.update(history, [], 0, force=True)

    nearby, distant = guided['nearby'], guided['distant']
    assert len(nearby) == len(distant) == 6
    assert nearby[0] != distant[0]
    assert '7' in nearby[:5]
    assert nearby[-1] == ('7' if thin_destination else '6')
    assert '8' in distant[:5]


@pytest.mark.parametrize('theme', [0, .5, 1])
def test_intensity_switches_groups_within_the_genre_and_relabels_each_stream(intensity_inputs, monkeypatch, request, theme):
    store = intensity_inputs.store
    pools, quiet = intensity_inputs.pools, intensity_inputs.quiet
    if theme == 1:
        for track in pools['5']:
            intensity_inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']['score'] = .4
    assert len(quiet) == 110 > CLUSTER_POOL_LIMIT
    seed = pools['1'][0]
    c = candidate(store, theme=theme, comfort=1)
    request.addfinalizer(c.close)
    assert '9' not in c._neighbours('1')
    assert all(t['key'] not in {q['key'] for q in quiet} for t in c.pools['9'])
    monkeypatch.setattr(embedding_vectors, 'load_content_vectors', lambda *a, **k: pytest.fail('full vector read'))
    reads, read = [], c._read_vectors
    def bounded(keys):
        reads.append(len(keys))
        assert len(keys) <= CLUSTER_POOL_LIMIT
        return read(keys)
    monkeypatch.setattr(c, '_read_vectors', bounded)
    directions = RadioDirections(c, seed)
    directions.update([seed], [], 0)
    assert len(directions.public([], transition=0)) == 4
    for branch in directions.slots:
        assert len(branch['tracks']) == 6
        expected_intensity = .4 if theme == 1 else .04
        assert branch['cluster_id'] in ({'5'} if theme == 1 else {'9'})
        assert branch['label'] == ('Electronic' if theme == 1 else 'Ambient')
        assert all(musical_character.intensity(t) == expected_intensity for t in branch['tracks'])
        if theme == 1:
            assert all(t['genre'] == seed['genre'] for t in branch['tracks'])
        else:
            assert c.fits(branch['tracks'][0], seed)
    before = directions.public([], transition=0)
    assert not directions.update([seed], [], 0)
    assert directions.public([], transition=0) == before
    assert max(reads) <= CLUSTER_POOL_LIMIT


def test_intensity_refills_the_suitable_group_beyond_one_lookahead(intensity_inputs, request):
    store = intensity_inputs.store
    pools, quiet = intensity_inputs.pools, intensity_inputs.quiet
    c, history = candidate(store, theme=.5), [pools['1'][0]]
    request.addfinalizer(c.close)
    for _ in quiet:
        track = c.next_track(history, target=history[0])
        assert track and musical_character.intensity(track) == .04
        history.append(track)
    assert {t['key'] for t in history[1:]} == {t['key'] for t in quiet}
    full_reads = [used for mid, limit, used in intensity_inputs.reads
                  if mid == '9' and limit == CLUSTER_POOL_LIMIT]
    assert len(full_reads) >= 2
    assert max(len(used) for used in full_reads) > CLUSTER_POOL_LIMIT


@pytest.mark.parametrize('stronger,softer', [(.96, .4), (.72, .4)],
                         ids=['wide-range', 'both-below-former-cutoff'])
def test_full_on_share_advances_with_playback_and_keeps_softer_variety(
        intensity_inputs, request, stronger, softer):
    pools = intensity_inputs.pools
    for track in intensity_inputs.tracks.values():
        if track not in intensity_inputs.quiet:
            fit = intensity_inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']
            fit['score'] = softer if track['genre'] in ('Jazz', 'Rock') else stronger
    c = candidate(intensity_inputs.store, theme=.22, comfort=.28, energy=.79)
    c.rng.seed(1933)
    request.addfinalizer(c.close)
    history = [*pools['1'][:7]]
    directions = RadioDirections(c, history[-1])
    directions.energy_start = len(history)
    directions.update(history, [], 6, force=True, depth=1)
    heads = [branch['tracks'][0] for branch in directions.slots]
    assert len({track['video_id'] for track in heads}) == 4
    assert all(musical_character.intensity(track) in (stronger, softer) for track in heads)
    directions.fill(history, selected=0)
    assert [branch['tracks'][0] for branch in directions.slots] == heads

    upcoming = []
    for transition in range(7, 27):
        track, *scheduled = directions.slots[0]['tracks']
        upcoming.append(musical_character.intensity(track))
        history.append(track)
        directions.update(history, scheduled, transition)
    # The position schedule biases weighted draws; it no longer assigns every
    # energetic position to the single strongest available band.
    assert set(upcoming) == {stronger, softer}
    assert upcoming.count(stronger) > upcoming.count(softer)
    assert directions.energy_start == 7


@pytest.mark.parametrize('score', [.30, .96],
                         ids=['softer-candidates', 'same-intensity'])
def test_full_on_share_without_a_closer_softer_band(intensity_inputs, request, score):
    pools = intensity_inputs.pools
    for track in pools['5']:
        fit = intensity_inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']
        fit['score'] = score

    c = candidate(intensity_inputs.store, energy=.79)
    c.rng.seed(1933)
    request.addfinalizer(c.close)
    seed = pools['1'][0]
    directions = RadioDirections(c, seed)
    directions.energy_start = 1
    upcoming = directions.continue_sequence([seed], [], seed, (), depth=10)

    scores = [musical_character.intensity(track) for track in upcoming]
    assert len(scores) == 10
    assert set(scores) == {score, .96}
    assert scores.count(.96) > len(scores) / 2


def test_active_stream_can_use_full_on_songs_held_by_alternatives(intensity_inputs, request):
    pools = intensity_inputs.pools
    full_on = {pools[mid][0]['key'] for mid in ('1', '2', '3', '4', '5', '6')}
    for key, track in intensity_inputs.tracks.items():
        if key not in full_on and track not in intensity_inputs.quiet:
            intensity_inputs.profiles[key]['vibes']['intensity_fits']['energize']['score'] = .4
    c = candidate(intensity_inputs.store, theme=.22, comfort=.28, energy=.79)
    c.rng.seed(1933)
    request.addfinalizer(c.close)
    history = [pools['9'][0]]
    directions = RadioDirections(c, history[-1])
    directions.energy_start = len(history)
    directions.update(history, [], 0, force=True, depth=1)
    heads = [branch['tracks'][0] for branch in directions.slots]
    assert len({track['key'] for track in heads}) == 4
    reserved = {track['key'] for track in heads[1:]} & full_on
    assert reserved

    directions.fill(history, selected=0)
    assert [branch['tracks'][0] for branch in directions.slots] == heads
    for transition in range(1, 9):
        track, *scheduled = directions.slots[0]['tracks']
        history.append(track)
        directions.update(history, scheduled, transition)

    assert {track['key'] for track in history[1:]} & reserved
    assert all(musical_character.intensity(track) in (.96, .4) for track in history[1:])


def test_equally_suitable_current_group_is_kept_and_midpoint_still_pins(intensity_inputs, request):
    store = intensity_inputs.store
    pools = intensity_inputs.pools
    seed = pools['1'][0]
    neutral = candidate(store, energy=.5)
    request.addfinalizer(neutral.close)
    assert neutral.cluster_for(neutral.next_track([seed])) == '1'
    neutral.configure({**neutral.tuning, 'theme': .5})
    assert neutral.cluster_members and len(neutral._neighbours('1')) == GENRE_POOL_LIMIT
    played = [t for mid in neutral._neighbours('1') for t in pools[mid]] + [seed]
    for draw in (1, 0):  # Current first, then neighbours first.
        neutral.rng.seed(draw)
        neutral.prepared.tracks.reset_mock()
        pick = neutral.next_track(played, target=seed)
        assert pick and pick['key'] in {t['key'] for t in pools['1'][1:]}
        assert len({call.args[1] for call in neutral.prepared.tracks.call_args_list}) <= GENRE_POOL_LIMIT
    local = pools['1'][1]
    intensity_inputs.profiles[local['key']]['vibes']['intensity_fits']['energize']['score'] = .04
    c = candidate(store, theme=.5)
    request.addfinalizer(c.close)
    assert c.next_track([seed])['key'] == local['key']
    # Once the current group has no remaining fit, only that stream changes.
    assert c.cluster_for(c.next_track([seed, local], target=seed)) == '9'


def test_explicit_genre_mute_cannot_be_escaped_for_intensity(intensity_inputs, request):
    store = intensity_inputs.store
    pools, quiet = intensity_inputs.pools, intensity_inputs.quiet
    c = candidate(store)
    request.addfinalizer(c.close)
    intensity_inputs.weights['genre:ambient'] = 0
    track = pools['5'][0]
    intensity_inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']['score'] = .4
    pick = c.next_track([pools['1'][0]])
    assert pick and pick['genre'] != 'Ambient'
    assert not c._allowed(quiet[0])


def test_unindexed_fully_themed_genre_pin_allows_group_switch_inside_genre(intensity_inputs, request):
    store, pools = intensity_inputs.store, intensity_inputs.pools
    intensity_inputs.indexed = False
    for mid, rows in pools.items():
        for track in rows:
            intensity_inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']['score'] = (
                .04 if mid in ('5', '9') else .96)
    # Group 9 is also quiet, but its Ambient genre is outside this pinned request.
    c = candidate(store)
    request.addfinalizer(c.close)
    pick = c.next_track([pools['1'][0]])
    assert pick['genre'] == 'Electronic'
    assert c.cluster_for(pick) == '5'


@pytest.mark.parametrize('energy', [0, .5, 1])
@pytest.mark.parametrize('path', ['next', 'alternative', 'continuation'])
def test_indexed_fully_themed_pins_genre_across_all_selection_paths(intensity_inputs, request, energy, path):
    store = intensity_inputs.store
    pools, quiet = intensity_inputs.pools, intensity_inputs.quiet
    for track in pools['5']:
        intensity_inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']['score'] = .4
    seed = pools['1'][0]
    c = candidate(store, energy=energy)
    request.addfinalizer(c.close)
    assert c.cluster_members
    if path == 'next':
        tracks = [c.next_track([seed], target=quiet[0], current=seed)]
    elif path == 'alternative':
        tracks = [c.direction_anchor([seed], [quiet[0]])]
    else:
        tracks = RadioDirections(c, seed).continue_sequence([seed], [quiet[0]], quiet[0], ())
    assert tracks and all(track and track['genre'] == seed['genre'] for track in tracks)
    assert not c.fits(quiet[0], seed)
    view, history = SimpleNamespace(candidates=c), SimpleNamespace(current=seed)
    assert RadioPolicy.genre_mismatch(view, history, quiet[0])
    assert all(not RadioPolicy.genre_mismatch(view, history, track) for track in tracks)


def test_indexed_genre_pin_follows_playback_instead_of_an_old_group_anchor(intensity_inputs, request):
    store = intensity_inputs.store
    pools, quiet = intensity_inputs.pools, intensity_inputs.quiet
    seed, playing = pools['1'][0], pools['7'][0]
    c = candidate(store, energy=.5)
    request.addfinalizer(c.close)
    tracks = [c.next_track([seed, playing, quiet[0]], target=seed, current=playing),
              c.direction_anchor([seed, playing], [seed])]
    tracks += RadioDirections(c, seed).continue_sequence([seed, playing], [quiet[0]], seed, ())
    assert tracks and all(track and track['genre'] == playing['genre'] for track in tracks)


def test_indexed_intensity_can_switch_groups_inside_the_pinned_genre(intensity_inputs, request):
    store, pools = intensity_inputs.store, intensity_inputs.pools
    for track in pools['5']:
        intensity_inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']['score'] = .04
    c = candidate(store)
    request.addfinalizer(c.close)
    seed = pools['1'][0]
    pick = c.next_track([seed], current=seed)
    assert pick['genre'] == seed['genre']
    assert c.cluster_for(pick) == '5'
    assert musical_character.intensity(pick) == .04


@pytest.mark.parametrize('energy', [0, .5, 1])
def test_indexed_genre_pin_relaxes_progressively_on_exhaustion_or_unknown_genre(intensity_inputs, request, energy):
    store, pools = intensity_inputs.store, intensity_inputs.pools
    seed = pools['1'][0]
    c = candidate(store, energy=energy)
    request.addfinalizer(c.close)
    excluded = {track['video_id'] for rows in pools.values() for track in rows if track['genre'] == seed['genre']}
    pick = c.next_track([seed], excluded=excluded)
    assert pick is not None and pick.get('_radio_relaxed_genre') == 'electronic'
    anchor = c.direction_anchor([seed], [], excluded=excluded)
    assert anchor is not None and anchor.get('_radio_relaxed_genre') == 'electronic'
    if energy == 0:
        assert musical_character.intensity(pick) <= .5
        assert musical_character.intensity(anchor) <= .5
    else:
        assert pick['genre'] == 'Synthwave'
        assert anchor['genre'] == 'Synthwave'
    unknown = c.next_track([{**seed, 'genre': None}])
    assert unknown is not None and unknown.get('_radio_relaxed_genre') is True
    if energy == 0:
        assert musical_character.intensity(unknown) <= .5


@pytest.mark.parametrize('theme', [.5, 1])
def test_live_retune_respects_genre_without_restarting_current_playback(intensity_controller, intensity_inputs, theme):
    controller, remote, frames, _, _ = intensity_controller
    pools = intensity_inputs.pools
    assert controller.start(pools['1'][0]['video_id'])['ok']
    play(controller, pools['1'][0]['video_id'])
    playlist = controller.session.local_id
    navigations = [frame for frame in frames if frame.get('type') == 'navigate']
    heard, playing = list(controller.session.heard), controller.session.observed_video
    # Fully themed keeps Electronic, whose controlled pool contains Full On
    # songs only. Test that genre pin at Both; the real-candidate Chill cases
    # below separately require calm evidence within the pinned genre.
    energy = .5 if theme == 1 else 0
    assert controller.tune({**radio_tuning.DEFAULTS, 'theme': theme, 'energy': energy})['ok']
    wait_for_preparation(controller)
    assert controller.session.local_id == playlist
    assert controller.session.heard == heard
    assert controller.session.observed_video == playing
    assert [frame for frame in frames if frame.get('type') == 'navigate'] == navigations
    future = controller.session.tracks[controller.session.position + 1:]
    assert future and all(musical_character.intensity(t) == (.96 if theme == 1 else .04) for t in future)
    if theme == 1:
        assert all(t['genre'] == pools['1'][0]['genre'] for t in future)
    else:
        assert all(b['cluster_id'] == '9' for b in controller.session.directions.slots)
    play(controller, future[0]['video_id'])
    assert controller.session.observed_video == future[0]['key']
    assert not controller.session.rejected


@pytest.mark.parametrize('calm_in_genre', [False, True])
def test_chill_retune_keeps_the_range_with_real_genre_pinned_candidates(
        intensity_controller, intensity_inputs, monkeypatch, calm_in_genre):
    """A genre pin cannot turn queued Full On songs into acceptable Chill picks."""
    controller, remote, frames, *_ = intensity_controller
    if calm_in_genre:
        for track in intensity_inputs.pools['5']:
            fit = intensity_inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']
            fit['score'] = .4

    # Retain the prepared-data fixture, but exercise real selection and direction
    # composition instead of the controller fixture's supplied candidate picks.
    def candidates(_store, *args, **kwargs):
        result = RadioCandidates(intensity_inputs.store, *args, **kwargs)
        # No recurring-time model is present in these prepared fixture inputs.
        result.recurring_now = Mock(spec=RadioCandidates.recurring_now, return_value=(None, None))
        return result

    monkeypatch.setattr(radio_session, 'RadioCandidates', candidates)
    monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', candidates)
    assert controller.start(intensity_inputs.pools['1'][0]['video_id'])['ok']
    play(controller, intensity_inputs.pools['1'][0]['video_id'])
    navigations = [frame for frame in frames if frame.get('type') == 'navigate']
    heard, playing = list(controller.session.heard), controller.session.observed_video

    controller.tune({**radio_tuning.DEFAULTS, 'theme': 1, 'energy': 0})
    wait_for_preparation(controller)

    assert controller.session.heard == heard
    assert controller.session.observed_video == playing
    assert [frame for frame in frames if frame.get('type') == 'navigate'] == navigations
    future = controller.session.tracks[controller.session.position + 1:]
    previews = [track for branch in controller.session.directions.slots for track in branch['tracks']]
    assert future and previews
    for track in [*future, *previews]:
        if calm_in_genre:
            assert track['genre'] == 'Electronic'
        assert musical_character.intensity(track) <= .5


@pytest.mark.parametrize('restored', [False, True])
def test_real_tuning_route_replans_measured_candidates_and_persists_controls(intensity_controller, intensity_inputs, monkeypatch, restored):
    controller, remote, frames, *_ = intensity_controller
    pools = intensity_inputs.pools
    # Controlled earned access, with the production access guard and route.
    controller.ctx.store.onboarding_progress.record(1234, used=('vibes',))
    assert controller.start(pools['1'][0]['video_id'])['ok']
    play(controller, pools['1'][0]['video_id'])
    if restored:
        controller.stop_workers()
        controller._persist(controller.session)
        controller = radio_session.PlaylistRadio(controller.ctx)
        controller.ctx.radio = controller
        assert controller.join()['active']
    history, playing = list(controller.session.heard), controller.session.observed_video
    navigations = [frame for frame in frames if frame.get('type') == 'navigate']
    store = controller.ctx.store
    taste = (store.rec_model.recent_liked_with_ts(limit=200), store.rec_model.disliked_with_ts(),
             store.rec_model.get_weights(now=1234))
    app = FastAPI()
    app.include_router(radio_routes.build(controller.ctx))
    app.add_middleware(DatabaseReadMiddleware, store=store)
    planning_owners = []
    update = RadioDirections.update_slot

    def update_with_writer_ownership(*args, **kwargs):
        planning_owners.append(controller.work.coordinator.writing)
        return update(*args, **kwargs)

    monkeypatch.setattr(RadioDirections, 'update_slot', update_with_writer_ownership)
    menus = []
    with TestClient(app) as client:
        for energy in (0., 1.):
            values = {'comfort': 1., 'theme': .5, 'energy': energy}
            result = client.post('/radio/tune', json=values)
            assert result.status_code == 200, result.text
            result = result.json()
            assert result['ok'] and result['tuning'] == values
            # Apply publishes controls; independent workers publish each stream.
            # No extension receipt or Now Playing event participates.
            wait_for_preparation(controller)
            future = [track for branch in controller.status()['directions'] for track in branch['tracks']]
            assert future and all(musical_character.intensity(t) == (.04 if energy == 0 else .96)
                                  for t in future)
            menus.append({t['video_id'] for t in future})
            assert client.get('/radio/status').json()['tuning'] == values
            assert not controller.work.coordinator.current
            assert controller.persistence.load()['tuning'] == values
            assert controller.session.heard == history
            assert controller.session.observed_video == playing
            assert [frame for frame in frames if frame.get('type') == 'navigate'] == navigations
        assert menus[0].isdisjoint(menus[1])
    assert planning_owners and set(planning_owners) == {0}
    assert (store.rec_model.recent_liked_with_ts(limit=200), store.rec_model.disliked_with_ts(),
            store.rec_model.get_weights(now=1234)) == taste
