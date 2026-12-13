"""The On Air grid should show alternatives before repeating an artist."""
from collections import Counter
import random
from types import SimpleNamespace

from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_startup import diverse_seed_rows


def _clustered_pool():
    return [
        {'key': f'tycho-{i}', 'artist': 'Tycho'} for i in range(4)
    ] + [
        {'key': f'other-{i}', 'artist': f'Artist {i}'} for i in range(16)
    ]


def test_prepared_seed_offer_uses_broad_artist_alternatives(monkeypatch):
    monkeypatch.setattr("yt_playlist.rec.radio_ranking.choose", lambda model, eligible, *args, **kwargs: eligible[0])
    rows = _clustered_pool()
    candidate = SimpleNamespace(
        pools={'group': rows}, rng=random.Random(0), group_allocation={},
        cluster_members={}, prepared_at=10, eligibility_at=10, axes={},
        _load_taxonomy=lambda: None, refresh_exclusions=lambda: None,
        recurring_now=lambda *_: (None, None),
        _initial_track_group_pool=lambda _: rows,
        _allowed=lambda _: True,
        read_store=SimpleNamespace(radio_catalog=SimpleNamespace(
            seed_listening_counts=lambda *_args, **_kwargs: {rows[0]['key']: 2})),
    )
    offer = RadioCandidates._seed_offer(candidate, 16)
    assert len(offer) == 16
    assert rows[0]['key'] not in {track['key'] for track in offer}
    assert max(Counter(track['artist'] for track in offer).values()) == 1


def test_thin_artist_pool_fills_remaining_cards_evenly():
    rows = [{'key': f'a-{i}', 'artist': 'Artist A'} for i in range(6)] + [
        {'key': f'b-{i}', 'artist': 'Artist B'} for i in range(6)]
    offer = diverse_seed_rows(rows, 8)
    assert len(offer) == 8
    assert Counter(track['artist'] for track in offer) == {'Artist A': 4, 'Artist B': 4}
