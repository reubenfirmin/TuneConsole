from datetime import datetime, timezone

import numpy as np
import pytest

from yt_playlist.library import mix_listening
from yt_playlist.composition import listening_composition
from yt_playlist.rec import embedding_vectors, rec_params
from yt_playlist.composition import taste_reading_composition
from yt_playlist.rec import scoring, transient
from tests.conftest import seed_catalog_track
from tests.group_support import publish_keyed


def test_flat_group_prior_uses_current_stable_identities(monkeypatch):
    head = {'groups': [{'group_id': 'a'}, {'group_id': 'b'}]}
    monkeypatch.setattr(mix_listening, '_read', lambda _store, _now: {
        'group_weights': {'a': .75, 'b': .25}, 'group_gain': .4})
    assert mix_listening.group_prior(None, head, 100.) == ({'a': .75, 'b': .25}, .4)
    monkeypatch.setattr(mix_listening, '_read', lambda _store, _now: {
        'group_weights': {'missing': 1.}, 'group_gain': .4})
    assert mix_listening.group_prior(None, head, 100.) == ({}, .4)


def test_prepared_reading_reuses_plays_and_updates_at_window_boundaries(store, monkeypatch):
    midnight = datetime(2026, 2, 20, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr('yt_playlist.library.listening_window.machine_timezone', lambda: 'UTC')
    account = store.accounts.upsert_account('main', None, True)
    keys = ['today-a', 'today-b', 'now-a', 'now-b']
    for key in keys:
        seed_catalog_track(store, key, key, 'Artist', video_id='v-' + key)
    groups = publish_keyed(store, [('Jazz', keys[:2], .1), ('House', keys[2:], .9)])
    head = {'groups': [{'group_id': group} for group in set(groups.values())]}
    monkeypatch.setattr(embedding_vectors, 'load_vectors', lambda *a, **kw: pytest.fail('unexpected vector read'))
    rec_params.set_param(store, 'now_min_events', 2)
    earlier = [(key, 'v-' + key, midnight - 7200 + i * 60) for i, key in enumerate(keys[:2])]
    store.history.import_listening_events(account, earlier, source_timezone='UTC')
    start = midnight - 60
    store.history.record_play_event(account, keys[2], 'v-now-a', start, source_timezone='UTC')
    assert mix_listening.prepare(store, start)
    half = rec_params.get_param(store, 'session_halflife_h')
    today_gain = rec_params.get_param(store, 'session_alpha')
    now_gain = rec_params.get_param(store, 'now_gain')
    shares, gain = mix_listening.group_prior(store, head, start)
    assert gain == today_gain
    expected = sum(2 ** ((ts - start) / (3600 * half)) for _, _, ts in earlier) / 2
    assert shares == pytest.approx({groups[keys[0]]: expected})

    def forbidden(*args, **kwargs):
        pytest.fail('a compatible reading must be reused without reacquiring play history')

    with monkeypatch.context() as patch:
        patch.setattr(mix_listening, '_capture', forbidden)
        at = start + 10
        assert not mix_listening.prepare(store, at)
        assert mix_listening.group_prior(store, head, at)[1] == pytest.approx(today_gain * 2 ** (-10 / (3600 * half)))

    at = start + 30
    store.history.record_play_event(account, keys[3], 'v-now-b', at, source_timezone='UTC')
    for moment in (at, midnight):
        assert mix_listening.prepare(store, moment)
        assert mix_listening.group_prior(store, head, moment) == ({groups[keys[2]]: 1.}, now_gain)
    expired = midnight + 1800
    assert mix_listening.prepare(store, expired)
    assert mix_listening.group_prior(store, head, expired)[0] == {}


@pytest.mark.parametrize('stream_position', [0, 950])
def test_generated_completion_carries_from_today_to_recent(file_backed_store, monkeypatch, stream_position):
    store = file_backed_store
    monkeypatch.setattr('yt_playlist.library.listening_window.machine_timezone', lambda: 'UTC')
    account = store.accounts.upsert_account('main', None, True)
    now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc).timestamp()
    mix = 'PLMIX'
    store.playlists.upsert_playlist(account, mix, 'Generated mix', 3, 'mix', now - 600)
    store.playlists.mark_generated_playlist(mix)
    keys = ('finished', 'skipped', 'autoplay', 'selected')
    directions = np.eye(len(keys), dtype=np.float32)
    for key in keys:
        seed_catalog_track(store, key, key, 'Artist', video_id='v-' + key, duration_s=200)
    store.rec_model.replace_rec_vectors([(key, direction.tobytes())
                                         for key, direction in zip(keys, directions, strict=True)])
    rec_params.set_param(store, 'now_min_events', 2)
    rec_params.set_param(store, 'now_gain', 0.)
    for key, age in (('autoplay', 550), ('finished', 300), ('skipped', 90), ('selected', 40)):
        store.history.record_play_event(account, key, 'v-' + key, now - age,
            playlist_ytm_id=mix if key != 'selected' else None, source_timezone='UTC')
    store.player_events.record_player_event(account, 'track_exit', 'v-skipped', 8, 200, mix, None, now - 82)
    store.player_events.record_player_event(account, 'state', 'v-autoplay', 4, 200, mix,
                                           '{"state":"paused"}', now - 546)
    store.player_events.record_player_event(account, 'ended', 'v-autoplay', 200, 200, mix, None, now - 46)

    assert listening_composition.today_coverage(store, now)['eligible_tracks'] == 1
    assert transient.recent_sources(store, now)[1] == []
    assert mix_listening.prepare(store, now)
    assert mix_listening.observed_context(store, now)["session_plays"] == 1

    # A delayed completion and its duplicate both refer to the same live play.
    if stream_position:
        store.player_events.record_player_event(account, 'tick', 'v-finished', stream_position,
                                               stream_position + 30, mix, None, now - 300.1)
        store.player_events.record_player_event(account, 'tick', 'v-finished', stream_position + 90,
                                               stream_position + 135, mix, None, now - 210)
    start = stream_position
    store.player_events.record_player_event(account, 'ended', 'v-finished', start + 200, start + 200,
                                           mix, None, now - 100)
    store.player_events.record_player_event(account, 'track_exit', 'v-finished', start + 198, start + 200,
                                           'RDAMPL' + mix, None, now - 99)
    assert mix_listening.prepare(store, now)
    assert store.history.import_listening_events(account, [('finished', 'v-finished', now - 300)],
                                                 source_timezone='UTC') == (0, 0)
    coverage = listening_composition.today_coverage(store, now)
    assert (coverage['tracks'], coverage['eligible_tracks']) == (4, 2)
    plays = listening_composition.layer_plays(store, now)
    assert plays.current == {"selected": now - 40, "finished": now - 300}
    assert plays.current_weights == {"finished": .5}
    assert plays.today == {}

    store.history.record_history_plays(account, now, [('finished', 'Today')], source_timezone='UTC')
    tomorrow = now + 86400
    index = {key: position for position, key in enumerate(keys)}
    rec_params.set_param(store, 'audio_transient_w', .3)
    store.rec_model.replace_rec_content_vectors([(key, direction.tobytes())
                                                 for key, direction in zip(keys, directions, strict=True)])
    content = (keys, directions, index)
    today_scores = scoring.personalized_track_components(store, None, directions, index, now, content_vecs=content)
    recent_scores = scoring.personalized_track_components(store, None, directions, index, tomorrow, content_vecs=content)
    finished, chosen = index['finished'], index['selected']
    assert today_scores["session"][finished] == today_scores["now"][finished] == 0.
    for component in ('transient', 'audio'):
        assert today_scores[component][finished] == today_scores[component][chosen] == 0.
        assert 0. < recent_scores[component][finished] < recent_scores[component][chosen]
    assert listening_composition.layer_plays(store, tomorrow).today == {}
    selected = dict(transient.recent_sources(store, tomorrow)[1])
    assert selected == {'selected': now - 40, 'finished': transient.CompletedPlay(now - 300, .5)}
    generated, = [event for event in taste_reading_composition.read(store, 'learning_progress', tomorrow)['events']
                  if event['kind'] == 'play' and event['keys'] == ['finished']]
    assert generated['at'] == now - 300 and generated['completed_generated']
    assert generated['original'] == rec_params.get_param(store, 'play_transient_w') * .5
    half_days = rec_params.get_param(store, 'play_halflife_d')
    assert generated['strength'] == pytest.approx(generated['original'] * 2 ** (-(86400 + 300) / (86400 * half_days)))


@pytest.mark.parametrize('finishes', [False, True])
def test_generated_play_after_rewind_counts_distinct_progress(store, monkeypatch, finishes):
    monkeypatch.setattr('yt_playlist.library.listening_window.machine_timezone', lambda: 'UTC')
    account = store.accounts.upsert_account('main', None, True)
    now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc).timestamp()
    start, playlist = now - 400, 'PLMIX'
    store.playlists.upsert_playlist(account, playlist, 'Generated mix', 1, 'mix', start - 1)
    store.playlists.mark_generated_playlist(playlist)
    seed_catalog_track(store, 'rewound', 'Rewound', 'Artist', video_id='video', duration_s=240)
    store.history.record_play_event(account, 'rewound', 'video', start,
                                    playlist_ytm_id=playlist, source_timezone='UTC')
    for elapsed, position in ((0, 0), (119, 119), (120, 0), (239, 119)):
        store.player_events.record_player_event(account, 'tick', 'video', position, 240, playlist, None,
                                                start + elapsed)
    store.player_events.record_player_event(account, 'ended', 'video', 240, 240, playlist, None,
                                            start + (360 if finishes else 240))
    coverage = listening_composition.today_coverage(store, now)
    assert coverage['tracks'] == 1
    assert coverage['eligible_tracks'] == int(finishes)


def test_publication_clears_wait_and_the_next_conflict_starts_a_new_one(file_backed_store, monkeypatch):
    store = file_backed_store
    now = 1795104000.
    account = store.accounts.upsert_account('main', None, True)
    tracks = [('first', [1, 0]), ('second', [1, 0]), ('third', [0, 1]), ('fourth', [0, 1])]
    for key, _ in tracks:
        seed_catalog_track(store, key, key, 'Artist', video_id='v-' + key)
    store.rec_model.replace_rec_vectors([(key, np.array(direction, dtype=np.float32).tobytes())
                                         for key, direction in tracks])
    rec_params.set_param(store, 'now_min_events', 2)
    for offset, key in enumerate(('first', 'second')):
        assert store.history.record_play_event(account, key, 'v-' + key, now - 30 + 10 * offset)
    assert mix_listening.prepare(store, now)
    previous = mix_listening.observed_context(store, now)
    assert previous

    capture = mix_listening._capture
    diagnostics = store.maintenance_diagnostics
    clock = [diagnostics.clock()]
    monkeypatch.setattr(diagnostics, 'clock', lambda: clock[0])
    phase = mix_listening.PHASE

    def defer(at):
        def concurrent_catalog_write(reader, timestamp, checkpoint):
            result = capture(reader, timestamp, checkpoint)
            store.tracks.upsert_track(f'unrelated-{at}', f'Unrelated {at}', 'Other Artist', '', 200)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(mix_listening, '_capture', concurrent_catalog_write)
            assert not mix_listening.prepare(store, at)

    assert store.history.record_play_event(account, 'third', 'v-third', now + 10)
    defer(now + 10)
    assert mix_listening.observed_context(store, now + 10) == previous
    assert diagnostics.waiting[phase] == clock[0]
    assert diagnostics.reasons[phase, 'source:recordings'] == 1

    clock[0] += 1
    assert mix_listening.prepare(store, now + 11)
    applied = mix_listening.observed_context(store, now + 11)
    assert applied != previous
    assert applied["session_plays"] == 3
    assert phase not in diagnostics.waiting

    clock[0] += 1
    assert store.history.record_play_event(account, 'fourth', 'v-fourth', now + 20)
    defer(now + 20)
    assert mix_listening.observed_context(store, now + 20) == applied
    assert diagnostics.waiting[phase] == clock[0]
    assert diagnostics.reasons[phase, 'source:recordings'] == 2
