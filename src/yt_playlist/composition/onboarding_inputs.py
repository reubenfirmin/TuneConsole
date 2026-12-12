"""Bind installed onboarding capture to the live read-only feature services."""
import logging

from yt_playlist.composition import into_recently
from yt_playlist.controllers.growth_readiness import GrowthReadiness
from yt_playlist.core.migrations.onboarding_upgrade_readiness import MIN_ALBUMS, POOL_TRACKS, MIN_MIXES
from yt_playlist.library.onboarding_evidence import arrival
from yt_playlist.providers import enrichment, lastfm
from yt_playlist.providers.deepseek import settings as description_settings
from yt_playlist.rec.account_growth import journey
from yt_playlist.rec.artist_start import MIN_ARTISTS, first_set
from yt_playlist.rec.choice_evidence import opportunity
from yt_playlist.rec.group_viz import prepared
from yt_playlist.rec.home_preferences import PANELS
from yt_playlist.rec.home_prepared import collections
from yt_playlist.rec.home_vibe import natural
from yt_playlist.rec.onboarding_outputs import starter_album
from yt_playlist.rec.radio_startup import eligible_seeds
from yt_playlist.rec.tv import draw_number

from yt_playlist.rec import (album_choices, album_tuning, choice_evidence, fresh_pool, group_viz, home_cards,
                             home_prepared, mix_tuning, taste_analysis, tv)


def tv_ready(reader, now):
    return len(tv.queue(reader, now)) >= tv.QUEUE_SIZE


def lastfm_configuration(reader):
    return enrichment.provider_configuration(reader, {'lastfm': lastfm})['lastfm']


def story_groups(reader, now):
    return into_recently.story_groups(into_recently.load(reader, now)[0])


def mixes_ready(store, now):
    with natural():
        service = home_cards.HomeCards.live(store, home_prepared._NoJobs(), logging.getLogger(__name__),
                                           taste_analysis.library_summary(store))
        request = home_cards.CardsRequest(now, use_genre_request=False, record=False)
        return len(service.cards(request).protos) >= MIN_MIXES


def foundation(store, now):
    """Read prepared preference evidence and the current usable Fresh reserve."""
    def contexts():
        payload = store.rec_proposals.proposal_fields(album_choices.SURFACE, ('context',)) or {}
        try:
            yield choice_evidence.resolve_context(store, payload.get('context') or {})
        except ValueError:
            return  # Collected evidence is pending preparation, not a broken Home.
    def reserve():
        return fresh_pool.pick(store, now, size=POOL_TRACKS, minimum=1)
    def configuration():
        recording = store.rec_model.recording_state()
        return recording.generation, recording.fit_fingerprint
    command = GrowthReadiness(modes=lambda: (group_viz.prepared(store) or {}).get('groups', ()),
        contexts=contexts, configuration=configuration, reserve=reserve, album_menu=lambda: [])
    return store.memoized_read(('growth-foundation', 1, int(now // 60)), lambda: command.foundation(POOL_TRACKS))


def albums(store, now):
    def menu():
        payload = album_choices.load(store, now)
        if not payload:
            return []
        tuning = album_tuning.state(store, now)
        _, selected, _ = album_choices.selection(store, payload['items'], now,
            tuning['values'], home_cards._epoch(store, 'album_choices'), tuning['genres'])
        return selected
    return GrowthReadiness(modes=None, contexts=None, configuration=None, reserve=None, album_menu=menu).albums(MIN_ALBUMS)


def vibes(store, now):
    """Every displayed preset needs four useful, evidenced cards, not just Relax."""
    from yt_playlist.rec import vibe_readiness
    genres = mix_tuning.genre_request(store, now)
    requested = genres if mix_tuning.genre_active(store, genres) else {}
    return vibe_readiness.ready(store, now, home_cards._epoch(store, 'cards'),
        include_genres=requested.get('include_genres', ()),
        avoid_genres=requested.get('avoid_genres', ()))
