"""Capture library matches, then publish imported history through explicit ports."""
import hashlib

from yt_playlist.library.history_matching import import_identity, spotify_rows, takeout_rows
from yt_playlist.core.recording_matching import description_key
from yt_playlist.core.worker_coordinator import checkpoint


class SpotifyHistory:
    def __init__(self, *, accounts, parse, matcher, history):
        self.accounts, self.parse, self.matcher, self.history = accounts, parse, matcher, history

    def run(self, raw, *, on_progress=None):
        ident = import_identity(self.accounts())
        if ident is None:
            return {'error': 'no identity configured'}
        progress = on_progress or (lambda text: None)
        progress('Reading Spotify history…')
        parsed, quality = self.parse(raw)
        progress(f'Matching {len(parsed):,} history entries…')
        matcher = self.matcher()
        matches = {}
        for row in parsed:
            # Matching may cover an entire export. Yield between lookups, with
            # no transaction open, so an urgent user command need not wait for it.
            checkpoint()
            credit = description_key(row)
            if credit not in matches:
                result = matcher.catalog(row)['match']
                matches[credit] = result['identity_key'] if result else None
        self.history.retain_spotify_sources(ident, parsed)
        matched, unmatched, listens = spotify_rows(parsed, matches)
        progress(f'Saving {len(matched):,} matched plays…')
        plays, events, added = self.history.import_spotify_listens(ident, listens)
        span = int((parsed[-1]['ts'] - parsed[0]['ts']) // 86400) if parsed else 0
        return {**quality, 'source': 'spotify_export', 'identity_id': ident,
                'matched': len(matched), 'unmatched': sum(unmatched.values()),
                'plays_added': plays, 'events_added': events, 'listens_added': added,
                'span_days': span, 'unmatched_artists': self.history.spotify_unmatched_artists(ident)}


class TakeoutHistory:
    def __init__(self, *, identity, parse, library_keys, video_key, matcher, history, now):
        self.identity, self.parse, self.library_keys = identity, parse, library_keys
        self.video_key, self.matcher, self.history, self.now = video_key, matcher, history, now

    def run(self, raw, *, on_progress=None):
        ident = self.identity()
        if ident is None:
            return {'error': 'no identity configured'}
        progress = on_progress or (lambda text: None)
        progress('Reading Takeout history…')
        parsed, unparsed = self.parse(raw)
        progress(f'Matching {len(parsed):,} history entries to your library…')
        owned = set(self.library_keys())
        videos = {}
        for video in dict.fromkeys(r['video_id'] for r in parsed if r['video_id']):
            checkpoint()
            videos[video] = self.video_key(video)
        credits = dict.fromkeys((r['title'], r['artist']) for r in parsed if not r['video_id'])
        matcher = self.matcher() if credits else None
        recordings = {}
        for title, artist in credits:
            checkpoint()
            match = matcher.catalog({'title': title, 'artist': artist})['match']
            recordings[title, artist] = match['identity_key'] if match else None
        matched, unmatched = takeout_rows(parsed, owned, videos, recordings)
        progress(f'Saving {len(matched):,} matched plays…')
        plays, events = self.history.import_listening_events(ident, matched)
        data = raw.encode() if isinstance(raw, str) else raw
        import_id = self.history.record_takeout_import(
            hashlib.sha256(data).hexdigest(), ident, self.now(), parsed, unparsed)
        span = int((parsed[-1]['ts'] - parsed[0]['ts']) // 86400) if parsed else 0
        return {'matched': len(matched), 'unmatched': sum(unmatched.values()),
                'plays_added': plays, 'events_added': events, 'span_days': span,
                'unmatched_artists': dict(unmatched), 'unparsed_dates': unparsed, 'import_id': import_id}
