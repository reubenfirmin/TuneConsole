"""Spotify source selection and retained results."""
from itertools import islice
import csv
import io

from yt_playlist.core import recording_matching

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


def unfinished(item):
    return item.get('recheck') or item.get('status') == 'failed' or item.get('reason') in {
        'lookup_failed', 'transfer_failed', 'lookup_or_save_failed'}


def pending(report):
    details = (report or {}).get('details') or {}
    return any(unfinished(item) for group in ('playlists', 'albums', 'unmatched_tracks')
               for item in details.get(group, ()))


class ImportProgress:
    """Resume by export position. Names and even entire playlists can repeat."""
    def __init__(self, source, previous, publish, *, import_id=None, reassess=False):
        self.source, self.publish = source, publish
        self.import_id = import_id
        self.receipt_totals = {}
        self.matches = previous.get('matches', {})
        self.report = {}
        self.positions, self.saved, self.selected = {}, {}, {}
        details = previous.get('details') or {}
        for group in ('playlists', 'albums'):
            saved = self.saved[group] = {item.get('position', i): item
                for i, item in enumerate(details.get(group, ()))}
            if reassess:
                for index, item in saved.items():
                    if item.get('tracks_unmatched') or item['status'] == 'unmatched':
                        saved[index] = {**item, 'recheck': True}
            self.positions[group] = [i for i in range(len(source[group]))
                                     if i not in saved or unfinished(saved[i])]
            self.selected[group] = [source[group][i] for i in self.positions[group]]
        self.missing = {}
        tracks = iter(details.get('unmatched_tracks', ()))
        for index, item in self.saved['playlists'].items():
            self.missing[index] = list(islice(tracks, item.get('tracks_unmatched', 0)))

    def playlist_credit(self, index, receipt):
        # A receipt can reach disk before the batch report. A later import of
        # the same ZIP, or another copy of this playlist, gets its own count.
        if self.import_id is None:
            return None
        position = self.positions['playlists'][index]
        prior = (receipt or {}).get('import_credit', {})
        added = self.saved['playlists'].get(position, {}).get('tracks_added', 0)
        if prior.get('import_id') == self.import_id and prior['position'] == position:
            added = max(added, prior['added'])
        self.receipt_totals[position] = added
        return dict(import_id=self.import_id, position=position, added=added)

    def recognize_saved_albums(self, skip_reason):
        # A queued import retains earlier ambiguous results. Recheck those
        # against the destination Collection without repeating provider searches.
        for index, row in self.saved['albums'].items():
            if row['status'] == 'unmatched' and not unfinished(row):
                reason = skip_reason(self.source['albums'][index])
                if reason:
                    self.saved['albums'][index] = {**row, 'status': 'skipped', 'reason': reason, 'candidates': []}

    def remember(self, row):
        match = row['match']
        if match.get('video_id'):
            match = recording_matching.youtube_row(match)
        self.matches[row['source']['uri']] = dict(source=row['source'], status=row['status'], match=match)

    def update(self, label, index, total):
        self.publish(f'{label} · {index:,} of {total:,}', self)

    def checkpoint(self):
        self.publish('Transferring playlists', self, force=True)

    def snapshot(self):
        details = self.report.get('details', {})
        merged = {'unmatched_tracks': []}
        for group in ('playlists', 'albums'):
            rows = self.saved[group].copy()
            tracks = iter(details.get('unmatched_tracks', ()))
            for index, item in zip(self.positions[group], details.get(group, ())):
                row = {**item, 'position': index}
                if group == 'playlists':
                    previous = rows.get(index, {})
                    # Each pass reports only new local additions. The receipt
                    # and checkpoint cover overlapping work, so never sum them.
                    saved = previous.get('tracks_added', 0)
                    prior = self.receipt_totals.get(index, saved)
                    row['tracks_added'] += prior
                    pending_count = previous.get('pending_additions', 0)
                    if (prior or pending_count) and row.get('reason') == 'previously_imported':
                        row.update(status='imported', reason='resumed')
                    if row['status'] in ('imported', 'partial'):
                        row['tracks_added'] = max(row['tracks_added'], saved + pending_count)
                    self.missing[index] = [next(tracks) for _ in range(row['tracks_unmatched'])]
                rows[index] = row
            merged[group] = [rows[i] for i in sorted(rows)]
        merged['unmatched_tracks'] = [t for i in sorted(self.missing) for t in self.missing[i]]
        return {'details': merged, 'matches': self.matches}

    def finish(self, report):
        if 'details' not in report:
            return report
        self.report = report
        result = self.snapshot()
        details = result['details']
        result.update(source_counts(self.source))
        for group, statuses in [('playlists', ('imported', 'partial', 'failed', 'skipped')),
                                ('albums', ('imported', 'unmatched', 'skipped'))]:
            for status in statuses:
                result[group + '_' + status] = sum(row['status'] == status for row in details[group])
        result['tracks_imported'] = sum(row['tracks_added'] for row in details['playlists'])
        result['tracks_unmatched'] = len(details['unmatched_tracks'])
        if not pending(result):
            result.pop('matches')
        return result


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


def report_view(report):
    """Group finished outcomes, keeping each occurrence in its source playlist."""
    details = report.get('details') or {}
    playlists = details.get('playlists', ())
    albums = details.get('albums', ())
    tracks = iter(details.get('unmatched_tracks', ()))
    rows = []
    for item in playlists:
        missing = [{**track, 'result': reason_label('Track', track.get('reason'))}
                   for track in islice(tracks, item.get('tracks_unmatched', 0))]
        rows.append({**item, 'result': reason_label('Playlist', item.get('reason')), 'tracks': missing})
    order = {'partial': 0, 'unmatched': 0, 'imported': 1, 'skipped': 2}
    return {
        'complete': sum(row['status'] == 'imported' for row in playlists),
        'partial': sum(row['status'] == 'partial' for row in playlists),
        'playlists': sorted(rows, key=lambda row: 0 if row['tracks'] else order.get(row['status'], 3)),
        'albums': sorted(({**row, 'result': reason_label('Album', row.get('reason'))} for row in albums),
                         key=lambda row: order.get(row['status'], 3)),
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
