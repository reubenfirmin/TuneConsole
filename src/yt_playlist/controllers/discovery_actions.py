"""Discovery page facts and visible impressions."""
from datetime import datetime, timezone


def _format_first_shown(rows):
    for row in rows:
        shown = row.get('first_shown')
        if shown is None:
            row['first_shown_iso'] = ''
            row['first_shown_date'] = ''
        else:
            dt_utc = datetime.fromtimestamp(shown, timezone.utc)
            row['first_shown_iso'] = f'{dt_utc:%Y-%m-%dT%H:%M:%S}.{dt_utc.microsecond // 1000:03d}Z'
            row['first_shown_date'] = datetime.fromtimestamp(shown).strftime('%Y-%m-%d')
    return rows


class DiscoveryActions:
    def __init__(self, discovery, collection, *, retention_days, capture):
        self.discovery = discovery
        self.collection = collection
        self.retention_days = retention_days
        self.capture = capture

    def page(self, now, *, tab=None, page=1, per_page=100):
        days = self.retention_days()
        counts = self.discovery.discovery_counts()
        if tab is None:
            tab = ('tracks' if counts['tracks'] or not (counts['albums'] or counts['artists'])
                   else 'albums' if counts['albums'] else 'artists')
        elif tab not in ('tracks', 'albums', 'artists'):
            tab = 'tracks'
        per_page = max(1, int(per_page))
        result = {
            'gc_days': days, 'now': now, 'tab': tab, 'counts': counts,
            'tracks': [], 'albums': [], 'artists': [], 'saved_owners': {},
        }
        if tab == 'tracks':
            all_tracks = self.discovery.discovery_track_view(now, days)
            total = len(all_tracks)
            pages = max(1, (total + per_page - 1) // per_page)
            page = min(max(1, int(page)), pages)
            start = (page - 1) * per_page
            result['all_tracks'] = all_tracks
            result['tracks'] = _format_first_shown(all_tracks[start:start + per_page])
        elif tab == 'albums':
            all_albums = self.discovery.discovery_album_view(now, days)
            total = len(all_albums)
            pages = max(1, (total + per_page - 1) // per_page)
            page = min(max(1, int(page)), pages)
            start = (page - 1) * per_page
            albums_slice = _format_first_shown(all_albums[start:start + per_page])
            browse_ids = [row['browse_id'] for row in albums_slice if row.get('browse_id')]
            result['albums'] = albums_slice
            result['saved_owners'] = (
                self.collection.saved_album_owners(browse_ids=browse_ids) if browse_ids else {}
            )
        else:
            all_artists = self.discovery.discovery_artist_view(now, days)
            total = len(all_artists)
            pages = max(1, (total + per_page - 1) // per_page)
            page = min(max(1, int(page)), pages)
            start = (page - 1) * per_page
            result['artists'] = all_artists[start:start + per_page]
        result.update(page=page, pages=pages, total=total, per_page=per_page)
        return result

    def impressions(self, kind, ids, view_id, now, *, recording_ids=(), surface=None, offer_id=None):
        return self.capture.record('discovery', {'kind': kind, 'ids': list(ids), 'view_id': view_id,
            'recording_ids': list(recording_ids), 'surface': surface, 'offer_id': offer_id}, now)
