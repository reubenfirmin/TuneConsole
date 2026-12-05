"""Former output-based completion checks, used only by the installed upgrade."""
import logging

from yt_playlist.rec import home_cards, home_prepared, home_vibe, taste_analysis


def presented_offer(surface, shown, offer=None):
    if surface == 'home_shown':
        signatures = shown.get('signatures')
        return isinstance(signatures, list) and any(isinstance(value, str) and value for value in signatures)
    identity = shown.get('opportunity_id')
    return bool(isinstance(identity, str) and identity and not (
        surface == 'choice_window:mixes' and offer is not None and len(offer.get('options', [])) < 4))


def mixes_ready(store, now):
    with home_vibe.natural():
        service = home_cards.HomeCards.live(store, home_prepared._NoJobs(), logging.getLogger(__name__),
                                           taste_analysis.library_summary(store))
        return len(service.cards(home_cards.CardsRequest(now, use_genre_request=False, record=False)).protos) >= 4


def setup_completed(store):
    if store.settings.get_setting('onboard_setup_complete') == '1':
        return True
    for surface in ('home_shown', 'choice_window:mixes', 'choice_window:albums'):
        shown = store.rec_proposals.get_proposals(surface) or {}
        if not isinstance(shown, dict):
            continue
        offer = None
        if surface == 'choice_window:mixes' and isinstance(shown.get('opportunity_id'), str) and shown['opportunity_id']:
            from yt_playlist.rec import choice_evidence
            offer = choice_evidence.opportunity(store, shown['opportunity_id'])
        if presented_offer(surface, shown, offer):
            return True
    return False
