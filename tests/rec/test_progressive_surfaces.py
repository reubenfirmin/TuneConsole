"""Exercise the real worker, partial lists, and a session spanning subsequent turns."""
from contextlib import closing
from copy import deepcopy

from tests.group_support import library
from tests.recommendation_support import seed_publication_subjects
from tests.rec.test_recording_ranking import add_song
from yt_playlist.composition.vibe_readiness_pass import ReadinessPass
from yt_playlist.rec import (group_ranking, home_vibe, musical_character, ppr, recording_ranking,
                             vibe_pools, vibe_readiness)
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.repos import live_group_queries, track_sources


def test_group_turns_share_graph_but_use_current_membership(file_backed_store, monkeypatch):
    store = file_backed_store
    tracks, _ = library(store)
    keys = [t.key for t in tracks]
    recording_ranking.run_batch(store, 2000)
    repo = store.recommendations.repository
    first, second, *others = repo.ranking_groups()
    reads = []
    graph = ppr.transition_from_baskets([keys[:32], keys[32:], keys[24:42]])
    monkeypatch.setattr(ppr, 'build_transition', lambda reader: reads.append('graph') or graph)
    worker = group_ranking.GroupPass()
    assert worker.run(store, 2001)
    original = store.recommendations.page('radio', first, 'ppr')
    assert original and not store.recommendations.pool('radio', second, 'ppr')
    ids = dict(store.conn.execute('SELECT external_key,id FROM taste_groups'))
    moved = live_group_queries.ranking_members(store.conn, first)[0]
    with store.conn:
        live_group_queries.move_cohort(store.conn, [repo.recording_ids([moved])[moved]], ids[first], ids[second])
    worker.run(store, 2002)
    assert reads == ['graph']
    assert store.recommendations.page('radio', first, 'ppr') == original
    expected = ppr.rankings_from_members({second: live_group_queries.ranking_members(store.conn, second)}, graph,
        **solver_settings(store))
    assert [r['key'] for r in store.recommendations.page('radio', second, 'ppr')] == expected[second]
    with store.conn:
        store.conn.execute('UPDATE taste_groups SET name=NULL,display=NULL WHERE external_key=?', (first,))
    worker.run(store, 2003)
    assert not store.recommendations.pool('radio', first, 'ppr')
    assert store.recommendations.page('radio', second, 'ppr')


def solver_settings(store):
    from yt_playlist.rec import rec_params
    return {key: cast(rec_params.get_param(store, 'ppr_' + param))
            for key, param, cast in [('alpha', 'alpha', float), ('tol', 'tol', float),
                                     ('iters', 'iters', int), ('depth', 'rank_depth', int)]}


def test_partial_change_moves_fit_and_intensity_without_replacing_other_songs(file_backed_store, monkeypatch):
    store = file_backed_store
    keys = [add_song(store, i) for i in range(5)]
    scores = dict(zip(keys, [.9, .8, .7, .6, .5]))

    def profiles(reader, requested):
        result = {}
        for key in requested:
            fit = {'score': scores[key], 'support': 1., 'source': 'audio_measurement'}
            result[key] = {'vibes': {'fits': {'relax': fit}, 'intensity_fits': {'energize': fit}}}
        return result

    monkeypatch.setattr(musical_character, 'load', profiles)
    recording_ranking.run_batch(store, 1000)
    repo = store.recommendations
    def ordered():
        return [t['key'] for t in repo.page('vibe:relax', '', 'explore')]
    assert ordered() == keys
    scores[keys[-1]] = .98
    assert recording_ranking.run_batch(store, 1001, limit=2)
    assert ordered() == [keys[-1], *keys[:-1]]
    assert vibe_pools.candidates(store, 'relax', 'explore')[0]['key'] == keys[-1]
    radio = {row['key']: row['intensity_band'] for row in repo.page('radio', 'all', 'membership')}
    assert radio[keys[-1]] == 49
    assert radio[keys[0]] == 45
    readiness = ReadinessPass()
    for preset in home_vibe.PRESETS:
        readiness.run(store, 1002)
    assert vibe_readiness.load(store, (), ())['pools']['relax']['explore']


def test_live_vibe_finds_rare_artist_genre_and_each_year_band(file_backed_store):
    store = file_backed_store
    songs = [{'key': f'key-{i}', 'video_id': f'video-{i}', 'title': f'Title {i}',
              'artist': 'Prolific' if i < 200 else 'Another artist',
              'year': str(1980 + 20 * (i % 3)), 'genre': 'House' if i < 200 else 'Jazz',
              'duration_s': 180, 'album': 'Songs'} for i in range(201)]
    ids = seed_publication_subjects(store, songs)
    with store.conn:
        track_sources.refresh_projection(store.conn, ids.values())
    for turn in range(4):
        recording_ranking.run_batch(store, 1000 + turn)
    family = store.genres.feature_axes(['Jazz'])['Jazz'][0]
    assert family
    picks = vibe_pools.candidates(store, 'relax', 'explore')
    # The normal artist cap relaxes just enough to fill one mix.
    assert len(picks) == 12
    assert any(t['key'] == 'key-200' for t in picks)
    jazz = vibe_pools.candidates(store, 'relax', 'explore', include_genres=[family])
    assert [t['key'] for t in jazz] == ['key-200']
    for band in range(3):
        temporal = vibe_pools.candidates(store, 'relax', f'temporal:{band}')
        assert temporal and {int(t['year']) for t in temporal} == {1980 + 20 * band}


def test_vibes_survive_newer_home_and_first_partial_turn(file_backed_store, vibe_menu_template):
    store = file_backed_store
    vibe_menu_template.restore(store)
    rec = store.recommendations
    before = vibe_readiness.ready(store, 1000, 0)
    assert before
    rec.repository.clear_surface('home')
    assert not rec.available('home') and rec.available('vibe:relax')
    assert vibe_readiness.ready(store, 1001, 0) == before
    recording_ranking.run_batch(store, 1002, limit=2)
    assert vibe_readiness.ready(store, 1002, 0) == before


def test_running_session_rechecks_removed_and_disliked_songs(file_backed_store):
    store = file_backed_store
    keys = [add_song(store, i) for i in range(8)]
    recording_ranking.run_batch(store, 100)
    with closing(RadioCandidates(store, 100)) as radio:
        issued = radio.seed_offer(4)
        assert issued
        queued = deepcopy(issued)
        store.rec_model.record_feedback('home', keys[0], 'dislike', now=101)
        with store.conn:
            store.conn.execute('UPDATE recordings SET has_saved_source=0 WHERE identity_key=?', (keys[1],))
        radio.refresh_exclusions(now=102)
        more = radio.seed_offer(8)
        assert more and not {t['key'] for t in more}.intersection(keys[:2])
        assert issued == queued


def _preview_corpus(store):
    from tests.group_support import publish_current, recordings

    tracks = recordings([('House', 48, .1), ('Jazz', 48, .9)])
    pool = [dict(key=row.key, title=f'Track {index}', artist=f'Artist {index}', album=f'Album {index}',
                 video_id=f'vid{index}', genre=row.genre, year=2000, thumbnail='')
            for index, row in enumerate(tracks)]
    seed_publication_subjects(store, pool)
    publish_current(store, tracks)
    recording_ranking.run_batch(store, 2000)
    return tracks


def test_detached_stream_previews_recheck_withdrawn_and_disliked_recordings(file_backed_store):
    from threading import RLock
    from types import SimpleNamespace
    from yt_playlist.controllers.music_api import MusicAPI
    from yt_playlist.rec.radio_directions import RadioDirections
    from yt_playlist.rec.radio_policy import RadioPolicy
    from yt_playlist.rec.radio_restored import RestoredCandidates
    from yt_playlist.repos.music_api import MusicAPIRepo
    from yt_playlist.web.radio_listening import RadioListening
    from yt_playlist.web.radio_queue import RadioQueue
    from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback
    from yt_playlist.web.radio_state import Session

    store = file_backed_store
    store.accounts.upsert_account('Main', None, True)
    tracks = _preview_corpus(store)
    policy = RadioPolicy(store, lambda: 2010)
    listening = RadioListening(store, policy, RLock(), lambda: 2010)

    for launch in ('card', 'direct'):
        with closing(RestoredCandidates(store, lambda: 2001, {}, RadioCandidates, initial_queue=True)) as candidates:
            if launch == 'card':
                candidates.planning_model().rng.seed(31)
                start = candidates.seed_offer(1)[0]
            else:
                key = tracks[-1].key
                start = store.radio_catalog.recording_details([key])[key]
                candidates.retain([start])
                candidates.planning_model().rng.seed(31)
            session = Session(candidates, 'Live', tracks=[start], heard=[start], position=0, furthest=0,
                              directions=RadioDirections(candidates, start), started_at=2001)
            result = listening.prepare_direction(session, 0, force=True, cancelled=lambda: False)
            assert listening.publish_direction(session, result)
            branch = session.directions.slots[0]['tracks']
            selected = deepcopy(session.tracks)
            with candidates.prepared.planning_read():
                before = policy.next_track(session.candidate_view())
            assert before and before['key'] in {track['key'] for track in branch}
            try:
                with store.conn:
                    store.conn.execute('UPDATE recordings SET has_saved_source=0 WHERE identity_key=?', (before['key'],))
                assert store.radio_catalog.withdrawn({before['key']}) == {before['key']}
                with candidates.prepared.planning_read():
                    after = policy.next_track(session.candidate_view())
                assert session.tracks == selected
                assert before['key'] in candidates.blocked
                assert after and after['key'] != before['key']
            finally:
                with store.conn:
                    store.conn.execute('UPDATE recordings SET has_saved_source=1 WHERE identity_key=?', (before['key'],))

    api = MusicAPI(MusicAPIRepo(store), profiles=store.musical_profiles, tracks=store.tracks,
                   playlists=store.playlists.repository, predictions=store.vibe_predictions,
                   music=SimpleNamespace(catalog={'tracks': {}, 'copies': {}, 'albums': {}}))
    playback = RecordingRadioPlayback(store, lambda: api, lambda: 2001)
    queue = RadioQueue(SimpleNamespace(accepting=False), listening, playback, RLock(), current=lambda _s: True,
                       persist=None, notify=None, deliver=None)
    for action in ('withdraw', 'dislike', 'no-change'):
        session = playback.start(seed_key=tracks[-1].key)
        with closing(session.candidates):
            session.position = session.furthest = 0
            session.heard.append(session.tracks[0])
            session.candidates.planning_model().rng.seed(31)
            active = session.directions.active
            result = listening.prepare_direction(session, active, force=True, cancelled=lambda: False)
            assert listening.publish_direction(session, result)
            blocked = session.directions.slots[active]['tracks'][0]['key']
            try:
                if action == 'withdraw':
                    with store.conn:
                        store.conn.execute('UPDATE recordings SET has_saved_source=0 WHERE identity_key=?', (blocked,))
                    assert store.radio_catalog.withdrawn({blocked}) == {blocked}
                elif action == 'dislike':
                    store.rec_model.record_feedback('home', blocked, 'dislike', now=2008)
                assert queue.fill_forward(session, 0)
                saved = [track['key'] for track in session.tracks]
                on_disk = [row[0] for row in store.conn.execute(
                    'SELECT r.identity_key FROM playlist_items p '
                    'JOIN track_sources source ON source.id=p.track_source_id '
                    'JOIN recordings r ON COALESCE(p.recording_id,source.recording_id)=r.id '
                    'WHERE p.playlist_id=? ORDER BY p.position', (session.local_id,))]
                assert saved == on_disk and len(saved) == 3
                assert (blocked in saved) is (action == 'no-change')
            finally:
                with store.conn:
                    store.conn.execute('UPDATE recordings SET has_saved_source=1 WHERE identity_key=?', (blocked,))
                    store.conn.execute('DELETE FROM rec_feedback WHERE item_key=?', (blocked,))

