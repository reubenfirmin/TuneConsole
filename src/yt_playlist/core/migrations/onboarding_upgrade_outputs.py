"""Former output-based completion checks, used only by the installed upgrade."""
import json


def presented_offer(surface, shown, offer=None):
    if surface == 'home_shown':
        signatures = shown.get('signatures')
        return isinstance(signatures, list) and any(isinstance(value, str) and value for value in signatures)
    identity = shown.get('opportunity_id')
    return bool(isinstance(identity, str) and identity and not (
        surface == 'choice_window:mixes' and offer is not None and len(offer.get('options', [])) < 4))


def setup_completed(store, opportunity):
    if store.settings.get_setting('onboard_setup_complete') == '1':
        return True
    for surface in ('home_shown', 'choice_window:mixes', 'choice_window:albums'):
        # The onboarding change runs before the Home offer file conversion.
        raw = store.settings.get_setting(surface) if surface == 'home_shown' else None
        shown = json.loads(raw) if raw else store.rec_proposals.get_proposals(surface) or {}
        if not isinstance(shown, dict):
            continue
        offer = None
        if surface == 'choice_window:mixes' and isinstance(shown.get('opportunity_id'), str) and shown['opportunity_id']:
            offer = opportunity(store, shown['opportunity_id'])
        if presented_offer(surface, shown, offer):
            return True
    return False
