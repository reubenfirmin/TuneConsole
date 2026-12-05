"""Read-only investigation of #1987 against a managed library and supplied exports."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import zipfile

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers import spotify_library as spotify
from yt_playlist.core.store import Store
from yt_playlist.library.spotify_data import prepare_streaming_history
from yt_playlist.util.matching import identity_key, normalize, recording_title


def _dump(name, value):
    report_file(name).write_text(json.dumps(value, indent=2, default=str) + '\n')


def test_capture_full_playlist_inputs_for_matching_simulation():
    """Read raw names and membership so the simulation does not reuse lossy keys."""
    capture = {}
    path = managed_database(report=capture)
    if path is None:
        pytest.skip('Requires the managed actual library')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        store.conn.execute('PRAGMA query_only=ON')
        before = store.conn.total_changes
        job = store.settings.spotify_import_job()
        assert job and isinstance(job.get('prepared'), dict)
        account = job['account_id']
        playlists = {playlist.id: dict(id=playlist.id, name=playlist.title,
            provider_id=playlist.provider_playlist_id, tracks=[])
            for playlist in store.playlists.get_playlists()
            if playlist.account_id == account and playlist.provider_playlist_id != 'LM'
            and not (playlist.provider_playlist_id or '').startswith('RD')
            and not store.playlists.is_quarantined_playlist(playlist.playlist_scope_id)}
        for row in store.conn.execute('''
            SELECT pt.playlist_id,pt.position,c.id,c.recording_id,c.identity_key,c.video_id,
                   c.title,c.artist,c.orig_title,c.orig_artist,c.album,c.duration_s,c.available
            FROM playlist_tracks pt JOIN catalog_tracks c ON c.id=pt.track_id
            JOIN active_playlists p ON p.id=pt.playlist_id
            WHERE p.account_id=? ORDER BY pt.playlist_id,pt.position
        ''', (account,)):
            if row['playlist_id'] in playlists:
                playlists[row['playlist_id']]['tracks'].append(dict(row))
        credits = defaultdict(list)
        for row in store.conn.execute('SELECT entry_id,artist_id,credit,source FROM entry_artists ORDER BY entry_id,position'):
            credits[row['entry_id']].append(dict(row))
        for playlist in playlists.values():
            for track in playlist['tracks']:
                track['credits'] = credits[track['id']]
        capture.update(account=account, prepared=job['prepared'], playlists=list(playlists.values()))
        _dump('spotify-playlist-simulation-inputs.json', capture)
        assert len(job['prepared']['playlists']) == 69
        assert sum(len(p['tracks']) for p in job['prepared']['playlists']) == 1247
        assert store.conn.total_changes == before
        print('Captured full original descriptions and', len(playlists), 'Collection playlists; no writes')


def test_reconcile_preview_collection_and_original_history():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires the managed actual library and read-only Downloads mount')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        store.conn.execute('PRAGMA query_only=ON')
        before = store.conn.total_changes
        job = store.settings.spotify_import_job()
        assert job and isinstance(job.get('prepared'), dict)
        prepared = job['prepared']
        account = job['account_id']
        rows = [row for playlist in prepared['playlists'] for row in playlist['resolution']]
        evidence['preview'] = dict(account=account, status=job['status'],
            playlists=len(prepared['playlists']), occurrences=len(rows),
            unique_songs=len({spotify._song_key(r['source']['title'], r['source']['artist']) for r in rows}),
            statuses=dict(Counter(r['status'] for r in rows)),
            album_statuses=dict(Counter(a['resolution'].get('reason') or a['resolution']['status']
                                        for a in prepared['albums'])))
        library = set(store.rec_query.library_keys())
        catalog = [dict(row) for row in store.conn.execute(
            'SELECT id,recording_id,identity_key,title,artist,orig_title,orig_artist,album,'
            'duration_s,video_id,available FROM catalog_tracks')]
        _dump('spotify-catalog-inputs.json', [row | {'in_library': row['identity_key'] in library}
                                                for row in catalog])
        _dump('spotify-recording-aliases.json', [dict(alias=alias, recording_id=recording)
            for alias, recording in store.conn.execute('SELECT alias,recording_id FROM recording_aliases')])
        by_alias = defaultdict(list)
        recording_rows = defaultdict(list)
        for row in catalog:
            recording_rows[row['recording_id']].append(row)
        for alias, recording in store.conn.execute('SELECT alias,recording_id FROM recording_aliases'):
            by_alias[alias].extend(recording_rows[recording])

        def production_match(title, artist):
            # Preserve the pre-fix policy only for this historical diagnosis.
            keys = {row['identity_key'] for row in by_alias[identity_key(title, artist)]
                    if recording_title(row['title']) == recording_title(title)
                    and normalize(row['artist']) == normalize(artist)}
            return next(iter(keys)) if len(keys) == 1 else None

        local_matches, local_counts = [], Counter()
        named = []
        for playlist in prepared['playlists']:
            for row in playlist['resolution']:
                source = row['source']
                key = production_match(source['title'], source['artist'])
                state = 'library' if key in library else 'catalog_only' if key else 'no_exact_catalog_match'
                local_counts[(row['status'], state)] += 1
                local_matches.append(dict(playlist=playlist['name'], source=source,
                    preview_status=row['status'], catalog_state=state, catalog_key=key))
                if playlist['name'].casefold() == 'ritueel':
                    # Retain same-artist alternatives even where strict normalization misses.
                    alternatives = [c for c in catalog if normalize(c['artist']) == normalize(source['artist'])
                        and (normalize(source['title']).split()[0] in normalize(c['title']).split()
                             or normalize(c['title']).split()[:1] == normalize(source['title']).split()[:1])]
                    match = ({key: row['match'].get(key) for key in ('videoId','title','artists','album')}
                             if row['match'] else None)
                    named.append(dict(source=source, status=row['status'], match=match,
                                      catalog_candidates=alternatives))
        evidence['local_reuse'] = [{ 'preview_status': status, 'catalog_state': state, 'occurrences': count}
            for (status, state), count in sorted(local_counts.items())]
        _dump('spotify-preview-catalog.json', local_matches)
        _dump('spotify-ritueel-catalog.json', named)

        existing, playlist_details = [], []
        for playlist in store.playlists.get_playlists():
            if playlist.account_id != account or playlist.provider_playlist_id == 'LM' or (
                playlist.provider_playlist_id or '').startswith('RD') or (
                store.playlists.is_quarantined_playlist(playlist.playlist_scope_id)):
                continue
            contents = store.playlists.get_playlist_tracks_with_meta(playlist.id)
            counts = Counter(spotify._song_key(t[2], t[3]) for t in contents)
            existing.append(dict(id=playlist.id, title=playlist.title, provider_id=playlist.provider_playlist_id,
                                 count=len(contents), counts=counts))
        _, receipts = spotify._playlist_transfers(store, account)
        evidence['transfer_receipts'] = dict(total=len(receipts),
            complete=sum(bool(t.get('complete')) for t in receipts.values()),
            complete_with_unresolved=sum(bool(t.get('complete')) and None in (t.get('source_video_ids') or [])
                                         for t in receipts.values()))
        duplicate_counts = Counter()
        for playlist in prepared['playlists']:
            counts = Counter(spotify._song_key(t['title'], t['artist']) for t in playlist['tracks'])
            same = [p for p in existing if normalize(p['title']) == normalize(playlist['name'])]
            exact = [p for p in same if p['counts'] == counts]
            anywhere = [p for p in existing if p['counts'] == counts and p not in exact and counts]
            duplicate_counts['exact_title_and_contents' if exact else 'same_name_different_contents' if same
                             else 'contents_under_other_name' if anywhere else 'no_equivalent_found'] += 1
            playlist_details.append(dict(name=playlist['name'], source_count=sum(counts.values()),
                resolved=sum(r['match'] is not None for r in playlist['resolution']),
                same_name=[{k:v for k,v in p.items() if k != 'counts'} | {
                    'overlap': sum((p['counts'] & counts).values()), 'exact': p['counts'] == counts,
                    'source_only': list((counts - p['counts']).items()),
                    'destination_only': list((p['counts'] - counts).items())} for p in same],
                other_names_with_identical_contents=[{k:v for k,v in p.items() if k != 'counts'} for p in anywhere]))
        evidence['playlist_duplicates'] = dict(duplicate_counts)
        evidence['exact_existing_playlists'] = [p['name'] for p in playlist_details
                                               if any(row['exact'] for row in p['same_name'])]
        evidence['confirmation_plan'] = {
            'exact_existing_skip': len(evidence['exact_existing_playlists']),
            'create_with_accepted_tracks': sum(p['resolved'] > 0 and not any(row['exact'] for row in p['same_name'])
                                              for p in playlist_details),
            'no_accepted_tracks': [p['name'] for p in playlist_details
                                   if p['resolved'] == 0 and not any(row['exact'] for row in p['same_name'])],
            'accepted_occurrences_in_new_playlists': sum(p['resolved'] for p in playlist_details
                                                         if not any(row['exact'] for row in p['same_name']))}
        _dump('spotify-playlist-duplicates.json', playlist_details)
        saved_albums = store.collection.get_saved_albums(account_id=account)
        album_details = []
        for album in prepared['albums']:
            near = []
            for candidate in saved_albums:
                if normalize(candidate.get('artist')) == normalize(album['artist']):
                    near.append({key: candidate.get(key) for key in ('title','artist','browse','year')})
            album_details.append(dict(source={k:v for k,v in album.items() if k != 'resolution'},
                resolution=album['resolution'], saved_same_artist=near))
        _dump('spotify-album-duplicates.json', album_details)

        receipt_rows = [dict(row) for row in store.conn.execute('SELECT * FROM spotify_history_listens')]
        receipt_index = {(r['track_uri'], r['ended_at']):r for r in receipt_rows if r['account_id'] == account}
        evidence['history_receipts'] = dict(total=len(receipt_rows),
            attributed=sum(r['event_id'] is not None for r in receipt_rows),
            unattributed=sum(r['event_id'] is None for r in receipt_rows))
        evidence['history_reader_stats'] = store.history.spotify_history_stats()
        attributed_ids = Counter(r['event_id'] for r in receipt_rows if r['event_id'] is not None)
        event_times = {row['id']: row['played_at'] for row in store.conn.execute(
            'SELECT id,played_at FROM play_events')}
        evidence['history_event_reconciliation'] = {
            'distinct_attributed_event_ids': len(attributed_ids),
            'receipts_sharing_an_event_beyond_first': sum(count - 1 for count in attributed_ids.values()),
            'shared_events': sum(count > 1 for count in attributed_ids.values()),
            'timestamp_delta_s': dict(Counter(round(abs(r['ended_at'] - event_times[r['event_id']]), 3)
                                             for r in receipt_rows if r['event_id'] in event_times))}
        evidence['history_saved_report'] = json.loads(store.settings.get_setting('spotify_import_report') or '{}')
        history_exports = []
        # The manager resolves the supplied Downloads symlink before mounting it.
        roots = {Path('/home/rfirmin/Downloads')}
        roots.update(Path(line.split()[4].replace('\\040', ' '))
                     for line in Path('/proc/self/mountinfo').read_text().splitlines())
        exports = sorted({export for root in roots for export in root.glob('my_spotify_data*.zip')})
        assert exports, 'The read-only mount must include the original Spotify exports'
        for export in exports:
            with zipfile.ZipFile(export) as archive:
                members = [m.filename for m in archive.infolist() if not m.is_dir()]
            entry = dict(file=export.name, members=[m for m in members if m.lower().endswith('.json')])
            if any(m.rsplit('/',1)[-1].lower().startswith('streaming_history_audio_') for m in members):
                history, quality = prepare_streaming_history(export.read_bytes())
                export_index = {(r['spotify_uri'],r['ts']):r for r in history}
                entry['quality'] = quality
                entry['receipts_not_in_export'] = len(receipt_index.keys() - export_index.keys())
                entry['export_not_in_receipts'] = len(export_index.keys() - receipt_index.keys())
                classification = Counter()
                classifications = defaultdict(list)
                rejection_causes, rejection_examples = Counter(), defaultdict(list)
                preview_uris = {row['source']['uri'] for row in rows}
                recoverable_from_preview = 0
                for occurrence, receipt in receipt_index.items():
                    if receipt['event_id'] is not None:
                        continue
                    source = export_index.get(occurrence)
                    if source is None:
                        classification['missing_from_export'] += 1
                        continue
                    title, artist = source['title'], source['artist']
                    exact = production_match(title, artist)
                    aliases = by_alias[identity_key(title, artist)]
                    if exact:
                        reason = 'matches_library_now' if exact in library else 'exact_catalog_outside_library'
                    elif aliases:
                        reason = 'catalog_alias_but_rejected_version_artist_or_ambiguity'
                        title_rows = [r for r in aliases if recording_title(r['title']) == recording_title(title)]
                        artist_rows = [r for r in aliases if normalize(r['artist']) == normalize(artist)]
                        both = {r['identity_key'] for r in title_rows if r in artist_rows}
                        detail = ('multiple_exact_recordings' if len(both) > 1 else
                                  'title_version_mismatch' if not title_rows and artist_rows else
                                  'artist_credit_mismatch' if title_rows and not artist_rows else
                                  'title_and_artist_mismatch')
                        rejection_causes[detail] += 1
                        if len(rejection_examples[detail]) < 4:
                            rejection_examples[detail].append(dict(title=title, artist=artist,
                                candidates=[{k:r[k] for k in ('recording_id','title','artist','video_id')}
                                            for r in aliases]))
                    else:
                        reason = 'no_catalog_alias'
                    classification[reason] += 1
                    recoverable_from_preview += source['spotify_uri'] in preview_uris
                    classifications[reason].append(dict(title=title, artist=artist, ts=source['ts'],
                        uri=source['spotify_uri'], exact_key=exact,
                        catalog_alternatives=[{k:c[k] for k in ('recording_id','identity_key','title','artist','video_id')}
                                              for c in aliases]))
                entry['unattributed_classification'] = dict(classification)
                entry['alias_rejection_causes'] = dict(rejection_causes)
                entry['alias_rejection_examples'] = dict(rejection_examples)
                entry['unattributed_titles_recoverable_from_current_preview'] = recoverable_from_preview
                entry['unique_unattributed_tracks'] = len({r['track_uri'] for r in receipt_index.values()
                                                         if r['event_id'] is None})
                _dump('spotify-history-unattributed-' + export.stem + '.json', classifications)
            else:
                try:
                    parsed = spotify.load_spotify_library(export.read_bytes())
                    entry['library'] = dict(playlists=len(parsed['playlists']),
                        occurrences=sum(len(p['tracks']) for p in parsed['playlists']), albums=len(parsed['albums']))
                except spotify.SpotifyLibraryFormatError:
                    pass
            history_exports.append(entry)
        evidence['exports'] = history_exports
        assert store.conn.total_changes == before
        evidence['read_only_after_private_schema_init'] = True
        _dump('spotify-import-diagnosis.json', evidence)
