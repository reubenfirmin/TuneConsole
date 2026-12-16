"""Spotify source selection and retained results."""
from collections import defaultdict
import csv
import io

JOB_KEY = 'spotify_library_import_job'
ACTIVE_STATUSES = {'queued', 'running'}


def retained_report(job):
    # The source descriptions are the user's retry input and failure spreadsheet.
    # Retain them in the existing compact import file, including completed reports.
    return job


def recovered(job, now):
    return {**job, 'status': 'error', 'finished_at': now,
            'error': 'TuneConsole stopped before the import finished. Open the same export '
                     'again to resume recorded transfers.'}


def source_counts(parsed):
    tracks = [track for playlist in parsed['playlists'] for track in playlist['tracks']]
    return {'playlists_found': len(parsed['playlists']), 'track_entries': len(tracks),
            'albums_found': len(parsed['albums'])}


def selection(parsed, indices, include_albums):
    indices = sorted({int(value) for value in indices})
    if any(index < 0 or index >= len(parsed['playlists']) for index in indices):
        raise ValueError('Invalid playlist selection')
    selected = {'playlists': [parsed['playlists'][i] for i in indices],
                'albums': parsed['albums'] if include_albums else []}
    if not selected['playlists'] and not selected['albums']:
        raise ValueError('Select at least one playlist or saved albums')
    return selected


REASONS = {
    'created': 'Playlist created', 'resumed': 'Existing import completed',
    'saved': 'Album saved', 'already_exists': 'Identical playlist kept',
    'previously_imported': 'Already imported', 'already_in_library': 'Already in Collection',
    'empty': 'No tracks in the export', 'no_tracks_matched': 'No matching recordings found',
    'unmatched': 'No matching recording found', 'ambiguous': 'Several different recordings match',
    'unavailable': 'Matching recording is unavailable', 'lookup_failed': 'Search unfinished',
    'unresolved_tracks': 'Playlist imported with missing tracks',
    'transfer_failed': 'Playlist transfer unfinished', 'no_confident_match': 'No matching album found',
    'lookup_or_save_failed': 'Album import unfinished',
}


def reason_label(kind, reason):
    if kind == 'Album' and reason == 'ambiguous':
        return 'Several different albums match'
    return REASONS.get(reason, 'Import unfinished')


def result_rows(report):
    details = report.get('details') or {}
    rows = []
    for item in details.get('playlists', ()):
        if not item.get('tracks_unmatched') and item.get('status') != 'failed':
            continue
        missing = item.get('tracks_unmatched', 0)
        rows.append({'kind': 'Playlist', 'name': item['name'], 'artist': '',
                     'result': reason_label('Playlist', item.get('reason')),
                     'missing': None if item.get('status') == 'failed' and not missing else missing})
    for item in details.get('albums', ()):
        if item.get('status') != 'unmatched':
            continue
        rows.append({'kind': 'Album', 'name': item['title'], 'artist': item['artist'],
                     'result': reason_label('Album', item.get('reason')),
                     'missing': 1})
    return rows


def failure_rows(report):
    details = report.get('details') or {}
    tracks = [dict(kind='Track', **item) for item in details.get('unmatched_tracks', ())]
    track_playlists = {item.get('playlist') for item in tracks}
    failed_playlists = [
        {'kind': 'Playlist', 'title': item['name'], 'artist': '', 'album': '',
         'playlist': item['name'], 'spotify_url': '', 'reason': item.get('reason')}
        for item in details.get('playlists', ())
        if item.get('status') == 'failed' and item['name'] not in track_playlists
    ]
    albums = [dict(kind='Album', **item) for item in details.get('albums', ()) if item.get('status') == 'unmatched']
    return tracks + failed_playlists + albums


def _missing_label(count):
    if count is None:
        return 'Whole playlist'
    return f"{count} track{'' if count == 1 else 's'}"


def report_view(report, *, playlist_links=None):
    """Build summary-first sections separating retryable items from unmatched items."""
    playlist_links = playlist_links or {}
    details = report.get('details') or {}
    playlists = details.get('playlists', ())
    albums = details.get('albums', ())
    tracks_by_playlist = defaultdict(list)
    for item in details.get('unmatched_tracks', ()):
        tracks_by_playlist[item.get('playlist', '')].append({
            **item,
            'reason_label': reason_label('Track', item.get('reason')),
        })

    retryable = []
    unmatched_playlists = []
    for item in playlists:
        name = item['name']
        tracks = tracks_by_playlist.get(name, ())
        href = playlist_links.get(name)
        if item.get('status') == 'failed':
            missing = len(tracks) if tracks else None
            retryable.append({
                'kind': 'Playlist', 'name': name, 'artist': '',
                'result': reason_label('Playlist', item.get('reason')),
                'missing_label': _missing_label(missing),
                'href': href, 'tracks': tracks,
            })
            continue
        if not item.get('tracks_unmatched'):
            continue
        transient = [track for track in tracks if track.get('reason') == 'lookup_failed']
        permanent = [track for track in tracks if track.get('reason') != 'lookup_failed']
        if transient:
            retryable.append({
                'kind': 'Playlist', 'name': name, 'artist': '',
                'result': reason_label('Playlist', 'lookup_failed'),
                'missing_label': _missing_label(len(transient)),
                'href': href, 'tracks': transient,
            })
        if permanent or not transient:
            shown = permanent or tracks
            missing = len(permanent) if permanent else item.get('tracks_unmatched', 0)
            unmatched_playlists.append({
                'kind': 'Playlist', 'name': name,
                'result': reason_label('Playlist', item.get('reason')),
                'missing': missing,
                'missing_label': _missing_label(missing),
                'href': href, 'tracks': shown,
            })

    unmatched_albums = []
    for item in albums:
        if item.get('status') != 'unmatched':
            continue
        entry = {
            'kind': 'Album', 'name': item['title'], 'artist': item.get('artist', ''),
            'result': reason_label('Album', item.get('reason')),
            'missing_label': 'Album',
        }
        if item.get('reason') == 'lookup_or_save_failed':
            retryable.append(entry)
        else:
            unmatched_albums.append(entry)

    has_issues = bool(retryable or unmatched_playlists or unmatched_albums or failure_rows(report))
    return {
        'summary': {
            'playlists_imported': report.get('playlists_imported', 0),
            'playlists_partial': sum(1 for item in playlists if item.get('status') == 'partial'),
            'playlists_failed': report.get('playlists_failed', 0),
            'playlists_skipped': report.get('playlists_skipped', 0),
            'tracks_imported': report.get('tracks_imported', 0),
            'tracks_unmatched': report.get('tracks_unmatched', 0),
            'albums_imported': report.get('albums_imported', 0),
            'albums_unmatched': report.get('albums_unmatched', 0),
            'has_issues': has_issues,
            'has_retryable': bool(retryable),
        },
        'retryable': retryable,
        'unmatched_playlists': unmatched_playlists,
        'unmatched_albums': unmatched_albums,
    }


def failure_spreadsheet(report):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(('Type', 'Title', 'Artist', 'Album', 'Playlist', 'Spotify URL', 'Reason'))
    def cell(value):
        value = str(value or '')
        return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) or value.startswith(('\t', '\r')) else value
    for item in failure_rows(report):
        writer.writerow([cell(value) for value in (item['kind'], item.get('title'), item.get('artist'),
            item.get('album'), item.get('playlist'), item.get('spotify_url'),
            reason_label(item['kind'], item.get('reason')))])
    return ('\ufeff' + stream.getvalue()).encode('utf-8')
