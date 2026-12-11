"""Spotify source selection and retained results."""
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


def result_rows(report):
    details = report.get('details') or {}
    rows = []
    for item in details.get('playlists', ()):
        if not item.get('tracks_unmatched') and item.get('status') != 'failed':
            continue
        rows.append({'kind': 'Playlist', 'name': item['name'], 'artist': '',
                     'result': REASONS.get(item.get('reason'), 'Import unfinished'),
                     'missing': item.get('tracks_unmatched', 0)})
    for item in details.get('albums', ()):
        if item.get('status') != 'unmatched':
            continue
        rows.append({'kind': 'Album', 'name': item['title'], 'artist': item['artist'],
                     'result': REASONS.get(item.get('reason'), 'Import unfinished'),
                     'missing': 1})
    return rows


def failure_rows(report):
    details = report.get('details') or {}
    return [dict(kind='Track', **item) for item in details.get('unmatched_tracks', ())] + [
        dict(kind='Album', **item) for item in details.get('albums', ()) if item.get('status') == 'unmatched']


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
            REASONS.get(item.get('reason'), 'Import unfinished'))])
    return ('\ufeff' + stream.getvalue()).encode('utf-8')
