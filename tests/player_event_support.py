"""Test helpers for dispatching player events through the playback observation boundary."""
from yt_playlist.composition.playback_composition import observations
from yt_playlist.controllers.playback_observations import Observation
from yt_playlist.core.player_frames import (
    CURATION_KINDS, PLAYBACK_KINDS, _BODY_CAP, _PAYLOAD_EXTRAS, _RATE_STATUS,
    _curation_fields, _extract_action_from_url,
)


def handle_player_event(ctx, msg, now):
    return observations(ctx.store, getattr(ctx, 'rec_worker', None)).observe('player', msg, now)


def persist_player_event(ctx, msg, now, ident, *, capture_id=None):
    return observations(ctx.store, getattr(ctx, 'rec_worker', None)).project(
        Observation('player', ident, msg, now), capture_id=capture_id)
