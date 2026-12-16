"""Artist predictions need recording identity, not a masked metadata profile."""

from yt_playlist.rec import vibe_recording_rules


def test_heuristic_uses_credits_genre_album_and_recording_without_a_profile():
    class Evidence:

        def __init__(self):
            self.inputs = {}

        def predict(self, artists, genre, *, album, recording):
            self.inputs[recording] = (artists, genre, album)
            return {'score': .7, 'support': 1.}

    evidence = Evidence()
    tracks = {key: {'genre': 'psybient'}
              for key in ('with-profile', 'without-profile')}
    estimates = vibe_recording_rules.heuristic_values(
        evidence, {key: ['shared'] for key in tracks}, {'with-profile': 2, 'without-profile': 3},
        tracks, {'with-profile': 10})

    assert set(estimates) == set(tracks)
    assert estimates['without-profile']['score'] == .7
    assert evidence.inputs == {2: (['shared'], 'psybient', 10), 3: (['shared'], 'psybient', None)}
