"""#75 Persist the extension's live now-playing reports as play events.

The cookie-era fast plays sync (30-minute get_history polls) was removed with the extension
migration; this is its replacement. Each report becomes a timestamped play_events row (the
fine-grained source of truth), also feeds the existing (track, day) history model so every
downstream consumer (charts, transient model, graduation) keeps working unchanged, stamps
last_plays_sync_at (#85: feeds the sync-status display badge, actions.sync_status; the
transient model no longer damps on sync staleness, each event decays on its own wall clock),
and folds likeStatus into the like/dislike model. The daily full sync's get_history() stays as
backfill for plays that happen while the app is not running; record_history_plays dedups per
(track, date), so the two sources never double-count a day."""
from dataclasses import dataclass

from yt_playlist.library import rating_projection as ratings
from yt_playlist.core import playback_inbox as playback_feedback
from yt_playlist.util.matching import identity_key as make_key

# Only explicit ratings act from the player pipeline. INDIFFERENT is deliberately excluded: the
# player's like-button readout shows INDIFFERENT before YTM hydrates the real rating, so folding it
# in would wrongly clear a genuine like (which then re-records on the next sync, the flap that
# ratcheted graduation). The authoritative un-like is the library sync's whole-run INDIFFERENT.
_STATUSES = {"LIKE", "DISLIKE"}


def resolve_identity(store, brand_id):
    """Map a report's brand id (ytcfg DELEGATED_SESSION_ID; empty on the main account) to an
    identity id. Unknown or ambiguous remote accounts cannot be attributed safely."""
    matches = [i.id for i in store.accounts.get_accounts()
               if (i.brand_account_id or '') == (brand_id or '')]
    return matches[0] if len(matches)==1 else None


@dataclass(frozen=True)
class LiveSelection:
    album: dict | None
    radio_id: int | None = None

    def matches_radio(self, store, playlist):
        if self.radio_id is None:
            return False
        # Resolve the captured local queue's mirror on the history thread.
        saved = store.playlists.get_playlist(self.radio_id)
        return saved is not None and playlist == (saved.provider_playlist_id or saved.playlist_scope_id)


def handle_play_event(ctx, msg, now) -> bool:
    from yt_playlist.composition.playback_composition import observations
    store = ctx.store
    msg = msg.copy()
    selection = msg.pop('_selection', None)
    if not isinstance(selection, LiveSelection):
        selection = None
    if msg.get('nativeRadioStart') is True:
        playlist = msg.get('playlist')
        if not isinstance(playlist, str) or not playlist:
            return False
        playlist = playlist.removeprefix('RDAMPL')
        # A live On Air queue can acquire its YouTube ID after the episode starts.
        active = (selection.matches_radio(store, playlist) if selection else
                  playlist in store.radio_checkpoints.protected_app_mirrors())
        if (not active and playlist not in store.transient_radio_playlists
                and playlist not in store.playlists.radio_playlist_ids()):
            return False
    return observations(store, getattr(ctx, 'rec_worker', None)).observe('live', msg, now, selection=selection)
