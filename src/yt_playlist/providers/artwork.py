"""One bounded artwork retry, independent of the metadata pass and transport."""
from yt_playlist.util.thumbnails import needs_art
from yt_playlist.core.worker_coordinator import finalizer


def resolve(sink, plan, lookup, result, now, *, allow_absent=True):
    """Publish the selected cover, acquiring archive fallback only when requested."""
    art, release_ids, kind = plan
    if kind == 'retained':
        sink.record_artwork([], result('found', art), now())
        return None
    if not art and not release_ids and not allow_absent:
        return None
    outcome = result('found', art) if art else lookup(release_ids) if release_ids else result('absent')
    source = kind if (art and kind in ('deezer', 'itunes')) else ('deezer' if art else 'coverart')
    sink.set_art(outcome.url, source=source)
    sink.record_artwork(release_ids, outcome, now())
    return outcome


class Artwork:
    def __init__(self, state, tracks, lookup, result, *, now, provider_lookup=None):
        self.state, self.tracks = state, tracks
        self.lookup, self.result, self.now = lookup, result, now
        self.provider_lookup = provider_lookup

    def retry_due(self, *, should_stop=lambda: False, on_progress=lambda event: None):
        completed = 0
        for job in self.state.due_artwork_retries(self.now(), limit=1):
            if should_stop():
                break
            track = self.tracks.catalog_subject(job['entry_id'])
            if not track:
                continue
            completed += self._retry(track, job, on_progress)
        return completed

    def _retry(self, track, job, on_progress):
        # A retained archive image can be refreshed. A later user or other
        # provider image completes the old request without replacing it.
        art_source = 'coverart'
        if needs_art(track) or self.tracks.artwork_source(track['id']) == 'coverart':
            if self.provider_lookup is not None and needs_art(track):
                art_source, outcome = self.provider_lookup(track, job)
            else:
                outcome = self.lookup(job['release_ids'])
        else:
            outcome = self.result('found', track.get('thumbnail'))
        self._publish(track, job, outcome, art_source=art_source)
        if outcome.status == 'retry':
            on_progress({'type': 'info', 'warning': True,
                         'text': f"Artwork retry for {track['title']} failed: {outcome.error}"})
            return 0
        return 1

    @finalizer
    def _publish(self, track, job, outcome, *, art_source='coverart'):
        # The provider answer belongs to the captured recording. Recheck that
        # destination under the writer, including a user's intervening art choice.
        with self.state.subject_guard(track['id'], track['recording_id']):
            current = self.tracks.catalog_subject(track['id'])
            if outcome.url and (needs_art(current) or self.tracks.artwork_source(track['id']) == 'coverart'):
                self.tracks.set_track_art(track['id'], outcome.url, source=art_source)
            self.state.record_artwork_result(track['id'], job['release_ids'], outcome, self.now())
