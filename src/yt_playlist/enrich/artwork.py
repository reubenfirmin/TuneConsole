"""Bounded optional artwork work; does not reopen or repeat a recording's metadata pass."""
from yt_playlist.integrations.base import AccessState, IntegrationUnavailable
from yt_playlist.providers import coverart, deezer, enrichment, itunes
from yt_playlist.providers.artwork import Artwork


def retry_due(store, now_fn, *, should_stop=lambda: False, on_progress=lambda event: None):
    def lookup(release_ids):
        with coverart.access(store):
            return coverart.lookup(release_ids)

    def provider_lookup(track, job):
        if store.tracks.repository.sibling_thumbnail(track['recording_id'], exclude_entry_id=track['id']):
            return 'sibling', coverart.CoverResult('absent', error='exhausted')
        release_ids = job.get('release_ids') or []
        is_local_backfill = job.get('source_type') == 'local' and (job.get('status') == 'absent' or not release_ids)
        if not is_local_backfill:
            if release_ids:
                return 'coverart', lookup(release_ids)
            return 'coverart', coverart.CoverResult('absent', error='exhausted')
        title = (track.get('title') or '').strip()
        artist = (track.get('artist') or '').strip()
        deferred = None
        if title and artist:
            enabled = {item['name'] for item in enrichment.load_config(store) if item.get('enabled')}
            if 'deezer' in enabled and deezer.available(store) and not deezer.tripped():
                try:
                    facts = deezer.lookup(title, artist, duration=track.get('duration_s'), store=store)
                    if facts.get('art'):
                        return 'deezer', coverart.CoverResult('found', facts['art'])
                except IntegrationUnavailable as error:
                    deferred = error
            if 'itunes' in enabled and itunes.available(store) and not itunes.tripped():
                try:
                    song = itunes._iao.lookup(
                        title, artist, album=track.get('album'),
                        duration=track.get('duration_s'), state=AccessState.for_store(store),
                    )
                    if song and song.art:
                        return 'itunes', coverart.CoverResult('found', song.art)
                except IntegrationUnavailable as error:
                    if deferred is None or error.retry_at < deferred.retry_at:
                        deferred = error
        if release_ids:
            outcome = lookup(release_ids)
            if outcome.status != 'absent':
                return 'coverart', outcome
        if deferred is not None:
            retry_in = max(1, int(deferred.retry_at - now_fn()))
            return 'coverart', coverart.CoverResult('retry', retry_in=retry_in, error=str(deferred))
        return 'coverart', coverart.CoverResult('absent', error='exhausted')

    return Artwork(store.enrichment_state, store.tracks, lookup, coverart.CoverResult,
                   now=now_fn, provider_lookup=provider_lookup).retry_due(
                       should_stop=should_stop, on_progress=on_progress)
