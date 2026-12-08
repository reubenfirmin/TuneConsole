"""On Air can keep playing from a track group beyond Home's card proposals."""
from copy import deepcopy

import pytest
from tests.derived_rating_support import remove_rating, seed_dislike

from yt_playlist.rec import embedding_vectors, radio_tuning
from yt_playlist.repos.model_state import RecordingModelUpdate
from yt_playlist.rec.radio_candidates import CLUSTER_POOL_LIMIT, RadioCandidates
from tests.test_radio_catalog import catalog_track, seed, seed_catalog
from tests.musical_support import publish_intensities
from yt_playlist.rec import musical_character
from tests.recommendation_support import publish_bundles
from tests.radio_candidate_support import intensity_inputs
from tests.radio_timing_support import radio_costs
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.repos import live_group_queries


def indexed(store, seed, count=110, *, mixed=False, home=True):
    with atomic_write(store):
        tracks = [catalog_track(store, f'cluster-{i}', label='Indie Rock' if mixed and i % 2 else seed['genre'])[0]
                  for i in range(count)]
    keys = [seed['key'], *[track['key'] for track in tracks]]
    # The seed fixture already published a live group. Admit the added Library
    # recordings to that same stable identity, as a current membership change.
    with atomic_write(store):
        live_group_queries.ensure_scoped_rows(store.conn)
        group_id = store.conn.execute('''SELECT m.group_id FROM group_members m
            JOIN recordings r ON r.id=m.recording_id WHERE r.identity_key=?''',
            (seed['key'],)).fetchone()[0]
        store.conn.execute('''UPDATE group_members SET group_id=?
            WHERE group_id IS NULL AND recording_id IN
                (SELECT id FROM recordings WHERE identity_key IN (
                    ''' + ','.join('?' for _ in tracks) + '))',
            (group_id, *(track['key'] for track in tracks)))
    publish_bundles(store, {'all': {'wheelhouse': [seed] if home else []},
                            '_radio': {'generation': None, 'space': '', 'members': {'all': keys}}})
    return tracks


@pytest.fixture
def refill_library(intensity_inputs):
    """One published track group exceeds the finite Home and catalog lookahead.

    Real stored-page reads and live eligibility are owned by test_stored_radio;
    this fixture isolates candidate continuation policy from SQL/model setup.
    """
    inputs = intensity_inputs
    anchor = inputs.pools['1'][0]
    mode = inputs.modes['1']
    inputs.modes.clear()
    inputs.modes['1'] = mode
    inputs.pools.clear()
    tracks = []
    for index in range(110):
        key = f'continued-{index}'
        track = {**deepcopy(anchor), 'key': key, 'video_id': key,
                 'title': key, 'artist': f'Artist {index}'}
        inputs.tracks[key] = track
        inputs.profiles[key] = track['musical']
        inputs.vectors[key] = mode['centroid'].tobytes()
        tracks.append(track)
    inputs.pools['1'] = [anchor, *tracks]
    return inputs.store, anchor, tracks


@pytest.mark.parametrize('theme', [0, .5, 1])
def test_every_dial_position_refills_beyond_home_and_catalog_batch(refill_library, monkeypatch, theme):
    store, seed, tracks = refill_library
    c = RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'theme': theme})
    monkeypatch.setattr(embedding_vectors, 'load_content_vectors', lambda *a, **kw: pytest.fail('request loaded full vectors'))
    sizes, read = [], c._read_vectors
    def bounded(keys):
        sizes.append(len(keys))
        assert len(keys) <= CLUSTER_POOL_LIMIT
        return read(keys)
    monkeypatch.setattr(c, '_read_vectors', bounded)
    history = [seed]
    for _ in tracks:
        track = c.next_track(history)
        assert track is not None
        assert track['key'] not in {row['key'] for row in history}
        history.append(track)
    assert {row['key'] for row in history[1:]} == {row['key'] for row in tracks}
    replay = c.next_track(history)
    assert replay is not None and replay['key'] == seed['key'] and replay.get('_radio_replay')
    assert max(sizes) <= CLUSTER_POOL_LIMIT


def test_same_cluster_directions_use_distinct_positions_and_preserve_existing_plans(store, seed):
    indexed(store, seed, 30)
    c = RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'theme': 1})
    anchors = []
    for _ in range(4):
        anchor = c.direction_anchor([seed], anchors)
        assert anchor is not None and anchor['video_id'] not in {row['video_id'] for row in anchors}
        anchors.append(anchor)
    snapshot = [dict(row) for row in anchors]
    c.next_track([seed], excluded=[row['video_id'] for row in anchors], target=anchors[0])
    assert anchors == snapshot


def test_refill_rechecks_feedback_and_survives_an_unrelated_model_publication(store, seed):
    tracks = indexed(store, seed, 5)
    c = RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'theme': 1})
    seed_dislike(store, tracks[0]['key'], 1001, 1)
    store.rec_model.publish_model_state(recording=RecordingModelUpdate(generation='new-generation'))
    # An active session retains its published membership and directions. A new
    # incompatible basis is never decoded against the old saved centroids.
    store.rec_model.publish_model_state(recording=RecordingModelUpdate(encoder='{"new":"basis"}'))
    history = [seed]
    for _ in range(4):
        track = c.next_track(history)
        assert track is not None and track['key'] != tracks[0]['key']
        history.append(track)
    replay = c.next_track(history)
    assert replay is not None and replay['key'] == seed['key'] and replay.get('_radio_replay')


def test_indexed_cluster_without_a_home_card_is_still_available(store, seed):
    tracks = indexed(store, seed, 3, home=False)
    c = RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'theme': 1})
    assert c.next_track([seed])['key'] in {row['key'] for row in tracks}
    assert c.seed_offer()


def test_continuing_refill_uses_shared_intensity_for_unprepared_recordings(store, seed):
    tracks = indexed(store, seed, 3)
    publish_intensities(store, {track['key']: .99 if i == 2 else .01 for i, track in enumerate(tracks)})
    c = RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'theme': 1, 'energy': 1})
    track = c.next_track([seed])
    assert track['key'] == tracks[2]['key']
    assert musical_character.intensity(track) == .99
    assert track['musical']['version'] == musical_character.VERSION


def test_correcting_feedback_readmits_a_recording_in_the_same_session(store, seed):
    track = indexed(store, seed, 1)[0]
    c = RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'theme': 1})
    seed_dislike(store, track['key'], 1001, 1)
    fallback = c.next_track([seed])
    assert fallback is not None and fallback['key'] != track['key'] and fallback.get('_radio_replay')
    remove_rating(store, track['key'], 'dislike')
    assert c.next_track([seed])['key'] == track['key']


def test_themed_streams_pin_the_playing_genre_inside_mixed_clusters(refill_library):
    from yt_playlist.rec.radio_directions import RadioDirections
    store, seed, tracks = refill_library
    for index, track in enumerate(tracks):
        if index % 2:
            track['genre'] = 'Indie Rock'
    c = RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'theme': 1})
    directions = RadioDirections(c, seed)
    directions.update([seed], [], 0)
    assert len(directions.public([], transition=0)) == 4
    assert all(len(branch['tracks']) == 6 for branch in directions.slots)
    assert all(t['genre'] == seed['genre'] for branch in directions.slots for t in branch['tracks'])
    first = [dict(branch) for branch in directions.slots]
    # Polling alone preserves the already valid genre-constrained plans.
    assert not directions.update([seed], [], 0)
    assert directions.slots == first


def test_pinned_refill_reads_past_a_full_page_of_other_genres(refill_library):
    store, seed, tracks = refill_library
    # The candidate policy must continue beyond an ineligible first page.
    # Real SQL paging through rarer genres is independently exercised by
    # test_stored_radio's two-page pinned-genre owner.
    wrong = tracks[:CLUSTER_POOL_LIMIT]
    matching = tracks[CLUSTER_POOL_LIMIT:]
    assert len(wrong) == CLUSTER_POOL_LIMIT and matching
    for track in wrong:
        track['genre'] = 'Indie Rock'
    c = RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'theme': 1})
    history = [seed]
    for _ in matching:
        track = c.next_track(history)
        assert track is not None and track['genre'] == seed['genre']
        history.append(track)
    assert {t['key'] for t in history[1:]} == {t['key'] for t in matching}
    relaxed = c.next_track(history)
    assert relaxed is not None and relaxed['key'] in {t['key'] for t in wrong}
    assert relaxed.get('_radio_relaxed_genre') == seed['genre'].casefold()


def test_active_stream_widens_past_exhausted_local_groups_under_default_tuning(intensity_inputs):
    from yt_playlist.rec.radio_directions import RadioDirections

    store, pools = intensity_inputs.store, intensity_inputs.pools
    c = RadioCandidates(store, 1000, dict(radio_tuning.DEFAULTS))
    try:
        seed = pools['1'][0]
        # Exhaust the anchor group and its four immediate neighbours.
        local = [seed, *pools['1'][1:], *(t for mid in ('2', '3', '4', '5') for t in pools[mid])]
        pick = c.next_track(local, target=seed)
        assert pick is not None
        assert c.cluster_for(pick) not in {'1', '2', '3', '4', '5'}

        directions = RadioDirections(c, seed)
        directions.update(local, [], 1)
        assert len(directions.slots[0]['tracks']) == 6
    finally:
        c.close()


@pytest.mark.parametrize('destination_exists', [True, False])
def test_stream_picker_and_group_pick_follow_live_group_consolidation(intensity_inputs, monkeypatch, destination_exists):
    store, pools = intensity_inputs.store, intensity_inputs.pools
    c = RadioCandidates(store, 1000, dict(radio_tuning.DEFAULTS))
    try:
        seed = pools['1'][0]
        target_group = '6' if destination_exists else 'split-new-group'
        if not destination_exists:
            moved_tracks = [
                {**deepcopy(pools['6'][i]), 'key': f'split-{i}', 'video_id': f'split-{i}',
                 'title': f'split-{i}', 'artist': f'Split Artist {i}'}
                for i in range(6)
            ]
            pools[target_group] = moved_tracks
            for row in moved_tracks:
                intensity_inputs.tracks[row['key']] = row
                intensity_inputs.profiles[row['key']] = row['musical']
                intensity_inputs.vectors[row['key']] = intensity_inputs.modes['6']['centroid'].tobytes()
        # Simulate live_group_worker emptying groups 1..5 while moving seed into target_group.
        for mid in ('1', '2', '3', '4', '5'):
            pools[mid] = []
            c.pools[mid] = []
        monkeypatch.setattr(c, '_live_group', lambda track: target_group if track['key'] == seed['key'] else None)

        picker = c.stream_picker('1', anchor=seed)
        stream_pick = picker([seed], seed, {}, set())
        assert stream_pick is not None
        assert stream_pick['key'] in {t['key'] for t in pools[target_group]}

        next_pick = c.next_track([seed], target=seed)
        assert next_pick is not None
        assert next_pick['key'] in {t['key'] for t in pools[target_group]}
    finally:
        c.close()


def test_intensity_relaxation_picks_nearest_intensity_before_replaying(intensity_inputs):
    store, pools = intensity_inputs.store, intensity_inputs.pools
    # Remove all calm tracks so strict Chill (energy=0) has zero matches anywhere.
    for track in pools['9']:
        track['musical']['vibes']['intensity_fits']['energize']['score'] = .7
        intensity_inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']['score'] = .7
    pools['8'][0]['musical']['vibes']['intensity_fits']['energize']['score'] = .55
    intensity_inputs.profiles[pools['8'][0]['key']]['vibes']['intensity_fits']['energize']['score'] = .55

    c = RadioCandidates(store, 1000, {**radio_tuning.DEFAULTS, 'energy': 0.})
    try:
        seed = pools['1'][0]
        pick = c.next_track([seed], mix_position=1)
        assert pick is not None
        assert pick.get('_radio_relaxed_intensity') == 0.0
        assert not pick.get('_radio_replay')
        assert musical_character.intensity(pick) == pytest.approx(.55)
    finally:
        c.close()


def test_radio_template_has_no_exhausted_stream_notice():
    from pathlib import Path
    template = Path('src/yt_playlist/web/templates/_partials/radio.html').read_text()
    assert 'No more eligible songs for this stream.' not in template
    assert 'state.exhausted' not in template
