"""Replay Kula Shaker selection on a private actual-library snapshot."""
from contextlib import closing
import json
from time import perf_counter

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import radio_rotation
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_policy import CandidateView, RadioPolicy
from yt_playlist.rec.radio_startup import prepared_launch_tracks


def test_saved_kula_queue():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        state, revision = store.radio_checkpoints.load()
        if not state or not state['tracks'] or state['tracks'][0]['artist'] != 'Kula Shaker':
            pytest.skip('The captured session no longer starts with Kula Shaker')
        seed = dict(state['tracks'][0])
        now = state['started_at']
        report = dict(checkpoint=revision, seed=seed)
        # The two saved songs have distinct provider identities in the reported
        # library. Compare their displayed credit independently of those IDs.
        saved = state['tracks'][:2]
        assert all(track['artist'] == 'Kula Shaker' for track in saved)
        assert radio_rotation.artist_gap(saved[1], saved[:1]) == 1
        with store.read_view() as reader:
            started = perf_counter()
            picks = prepared_launch_tracks(reader, [dict(seed)], 2, now, 3600)
            report['initial_pick_ms'] = (perf_counter() - started) * 1000
            assert len(picks) == 2
            assert len({track['artist'].casefold() for track in [seed, *picks]}) == 3
            report['initial_picks'] = picks
        model = RadioCandidates(store, now)
        try:
            model.retain([seed])
            report['plans'] = []
            for history in ([seed], saved):
                directions = RadioDirections(model, history[0])
                started = perf_counter()
                directions.update(history, [], 0, force=True)
                branches = [branch['tracks'] for branch in directions.slots if branch]
                plan = dict(history=history, preview_ms=(perf_counter() - started) * 1000,
                            branches=branches)
                assert len(branches) == 4
                for tracks in branches:
                    assert len(tracks) == 6
                    sequence = [*history, *tracks]
                    for i in range(len(history), len(sequence)):
                        recent = {' '.join(previous['artist'].casefold().split())
                                  for previous in sequence[max(0, i - 6):i]}
                        assert ' '.join(sequence[i]['artist'].casefold().split()) not in recent
                view = CandidateView(model, directions, tuple(history), frozenset(), frozenset())
                pick = RadioPolicy(store, lambda: now).next_track(view)
                assert pick['artist'] != 'Kula Shaker'
                plan['append'] = pick
                report['plans'].append(plan)
            print('KULA_SPACING=' + json.dumps({
                'initial_pick_ms': report['initial_pick_ms'],
                'initial_artists': [track['artist'] for track in picks],
                'previews': [{'preview_ms': plan['preview_ms'],
                              'artists': [[track['artist'] for track in branch] for branch in plan['branches']],
                              'append_artist': plan['append']['artist']} for plan in report['plans']]}))
            report_file('kula-spacing.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
        finally:
            model.close()
