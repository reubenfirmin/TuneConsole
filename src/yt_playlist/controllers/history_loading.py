"""Capture library matches, then publish imported history through explicit ports."""
import hashlib

from yt_playlist.library.history_matching import import_identity, spotify_rows, takeout_rows
from yt_playlist.core import recording_matching
from yt_playlist.core.recording_matching import description_key
from yt_playlist.core.worker_coordinator import checkpoint


def _merge_retained_source(row, retained):
    if not retained:
        return row
    merged = dict(row)
    for field in ('artists', 'duration_s', 'provider_title'):
        if not merged.get(field) and retained.get(field):
            merged[field] = retained[field]
    if not merged.get('album') and retained.get('album'):
        merged['album'] = retained['album']
    return merged


def _resolve_identical_duplicate(outcome, matcher):
    matched = [item for item in outcome.get('comparisons', ()) if item.get('reason') == 'matched' and item.get('recording_id')]
    if not matched:
        return None
    signatures = {
        (
            recording_matching.title_key({'title': item.get('title', '')}),
            tuple(item.get('artists') or ()),
            recording_matching.album_key(item.get('album') or ''),
            item.get('duration_s'),
        )
        for item in matched
    }
    if len(signatures) != 1:
        return None
    chosen = min(matched, key=lambda item: (not bool(item.get('video_id')), item['recording_id']))
    for candidates in matcher.by_title.values():
        for row in candidates:
            if row.get('recording_id') == chosen['recording_id'] and row.get('identity_key'):
                return row
    return None


class SpotifyHistory:
    def __init__(self, *, accounts, parse, matcher, history, ensure_recording=None, load_retained=None):
        self.accounts, self.parse, self.matcher, self.history = accounts, parse, matcher, history
        self.ensure_recording, self.load_retained = ensure_recording, load_retained

    def run(self, raw, *, on_progress=None):
        ident = import_identity(self.accounts())
        if ident is None:
            return {'error': 'no identity configured'}
        progress = on_progress or (lambda text: None)
        progress('Reading Spotify history…')
        parsed, quality = self.parse(raw)
        if self.load_retained is not None:
            retained = self.load_retained(ident) or {}
            if retained:
                parsed = [_merge_retained_source(row, retained.get(row['spotify_uri'])) for row in parsed]
        progress(f'Matching {len(parsed):,} history entries…')
        matcher = self.matcher()
        matches = {}
        for row in parsed:
            # Matching may cover an entire export. Yield between lookups, with
            # no transaction open, so an urgent user command need not wait for it.
            checkpoint()
            credit = description_key(row)
            if credit not in matches:
                by_title = getattr(matcher, 'by_title', None)
                resolved_candidates = [
                    cand for key in recording_matching.index_keys(row)
                    for cand in by_title.get(key, ())
                    if cand.get('source_type') != 'unresolved'
                ] if isinstance(by_title, dict) else []
                outcome = (matcher.select(row, resolved_candidates, enrich=False)
                           if resolved_candidates else matcher.catalog(row))
                result = outcome['match']
                if result is None and outcome.get('status') == 'ambiguous':
                    result = _resolve_identical_duplicate(outcome, matcher)
                if result is not None:
                    if result.get('source_type') != 'unresolved' and self.ensure_recording is not None:
                        self.ensure_recording(row, target_recording_id=result['recording_id'])
                    matches[credit] = (result['identity_key'], result.get('source_type') != 'unresolved')
                elif outcome.get('status') == 'ambiguous':
                    matches[credit] = (None, False)
                elif self.ensure_recording is not None:
                    matches[credit] = (self.ensure_recording(row), False)
                else:
                    matches[credit] = (None, False)
        self.history.retain_spotify_sources(ident, parsed)
        matched, unmatched, listens = spotify_rows(parsed, matches)
        progress(f'Saving {len(matched):,} matched plays…')
        plays, events, added = self.history.import_spotify_listens(ident, listens)
        matched_existing = sum(1 for item in listens if len(item) < 5 or item[4])
        created_unresolved = len(matched) - matched_existing
        span = int((parsed[-1]['ts'] - parsed[0]['ts']) // 86400) if parsed else 0
        return {**quality, 'source': 'spotify_export', 'identity_id': ident,
                'matched': len(matched), 'matched_existing': matched_existing,
                'created_unresolved': created_unresolved,
                'unmatched': len(parsed) - len(matched),
                'pending_youtube': sum(unmatched.values()),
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
