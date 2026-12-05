"""Library fallback cards served while current musical groups are preparing."""

from yt_playlist.rec import group_roots, home_themes
from yt_playlist.rec.eligibility import home_exclusions


def unmodeled_slots(generation):
    return [('home', generation, 'all', lane) for lane in ('wheelhouse', 'explore', 'comfort')]


def unmodeled_cards(store, now, *, card_builder, include=(), avoid=(), preparation=None, batch=None):
    """Offer bounded cached library selections while the first groups are pending."""
    if batch is not None:
        return (_unmodeled_cards(store, batch.home_generation, now, include, avoid, preparation,
                                 card_builder, batch.candidates) if batch.home_generation is not None else [])
    if not getattr(store, '_read_only', False):
        with store.read_view() as reader:
            return unmodeled_cards(reader, now, card_builder=card_builder,
                                   include=include, avoid=avoid, preparation=preparation)
    generation, close = group_roots.pending_head(store, ('home',), now)
    try:
        if generation is None:
            return []
        if not getattr(store, '_read_only', False):
            with store.read_view() as reader:
                return _unmodeled_cards(reader, generation, now, include, avoid, preparation, card_builder)
        return _unmodeled_cards(store, generation, now, include, avoid, preparation, card_builder)
    finally:
        if close:
            close()


def _unmodeled_cards(reader, generation, now, include, avoid, preparation, card_builder, mix_candidates=None):
    from yt_playlist.rec.mode_selection import CARD_LABELS, ROTATION_POOL
    muted, protos = reader.rec_model.muted_artists(), []
    slots = unmodeled_slots(generation)
    ranked = (mix_candidates.candidates(slots) if mix_candidates is not None
              else reader.recommendations.complete_candidates(slots)[0])
    for source in slots:
        lane = source[-1]
        used = {track['key'] for proto in protos for track in proto['tracks']} if lane == 'explore' else set()
        eligible = home_themes.matching_genres(reader, ranked.get(source, ()), include=include, avoid=avoid)
        blocked = home_exclusions(reader, [track['key'] for track in eligible], now)
        tracks = [track for track in eligible if track['key'] not in blocked
                  and track['key'] not in used and track.get('artist') not in muted][:ROTATION_POOL]
        if len(tracks) >= 4:
            if mix_candidates is None:
                reader.recommendations.explain_candidates(source, tracks)
            proto = card_builder(reader, lane, CARD_LABELS[lane], tracks, now, preparation)
            if len(proto['tracks']) >= 4:
                protos.append(proto)
    return protos
