"""Entry points for shared ranked candidate preparation and serving metadata."""
from yt_playlist.rec.mode_inputs import CARD_SURFACES, RANKING_CHURN_TABLES, ppr_report, unmodeled_bundles
from yt_playlist.rec.mode_inputs import (
    _publish_typed_bundles, _DeferredBundles, _calculate_bundles, _rank_pools,
)
from yt_playlist.rec.mode_rules import (
    bundle_metadata, _item_dict, _temporal_item, _diversify, _in_band, _CARD_LABELS, _BAND_LABELS)
from yt_playlist.rec.mode_selection import PROTO_SIZE


def prepare_scheduled(store, now, *, checkpoint=None):
    from yt_playlist.library.mode_composition import scheduled
    return scheduled(store, now, checkpoint=checkpoint)


def prepare_bundles(store, now):
    from yt_playlist.library.mode_composition import preparation
    return preparation(store).prepare(now)
