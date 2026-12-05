"""Read-only diagnosis of registered files and their recording matches."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.local_source_policy import display_metadata
from yt_playlist.core.store import Store
from yt_playlist.core.track_policy import equivalent_recording_metadata
from yt_playlist.library import local_filename_formats, local_identification
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.repos import local_sources
from yt_playlist.util.matching import normalize, recording_title


def test_read_local_match_inventory():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires the managed actual-library snapshot and read-only music mount')
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        snapshot = local_sources.load(conn, time.time())
        report['folders'] = snapshot.get('folders', {})
        report['retries'] = snapshot.get('identity_retry', {})
        raw_formats = conn.execute('SELECT value FROM settings WHERE key=?',
                                   (local_filename_formats.SETTING,)).fetchone()
        patterns = local_filename_formats.enabled(local_filename_formats.load(
            {local_filename_formats.SETTING: raw_formats[0]} if raw_formats else None))
        report['filename_formats'] = patterns
        sources = [dict(row) for row in conn.execute('''
            SELECT s.id,s.recording_id,s.source_type,s.local_id,s.local_path,s.local_root,
                s.local_present,s.available,s.video_id,s.orig_title,s.orig_artist,
                s.association_history,s.local_details,c.title,c.artist,c.album,c.duration_s duration,
                r.identity_key,r.mb_recording_id,r.effective_mb_recording_id
            FROM track_sources s JOIN catalog_tracks c ON c.id=s.id
            JOIN recordings r ON r.id=s.recording_id ORDER BY s.id
        ''')]
        locals_by_id = {row['local_id']: row for row in sources if row['source_type'] == 'local'}
        youtube = [row for row in sources if row['source_type'] == 'youtube']
        by_path, by_display = defaultdict(list), defaultdict(list)
        files = []
        for identity, row in snapshot.get('files', {}).items():
            source = locals_by_id[identity]
            physical = Path(source['local_path'])
            stat = physical.stat() if physical.is_file() else None
            display = display_metadata(row)
            named = local_filename_formats.embedded_names(row) if local_filename_formats.tagged(row) else None
            candidates = []
            for candidate in row.get('identity_evidence', {}).get('candidates', ()):
                candidates.append({**candidate,
                    'current_name_rank': local_identification.candidate_name_rank(candidate, row, patterns=patterns),
                    'current_duration_conflict': local_identification.candidate_duration_conflict(candidate, row.get('duration'))})
            catalog_candidates = [{key: value for key, value in candidate.items() if key != 'local_details'}
                for candidate in youtube if
                    recording_title(candidate['title']) in {
                        recording_title(display['title']), recording_title(source['title']),
                        *(recording_title(option['title']) for option in local_filename_formats.options(row, patterns))}
                    or (normalize(candidate['artist']) and normalize(candidate['artist']) in {
                        normalize(display['artist']), normalize(source['artist'])}
                        and any(word in recording_title(candidate['title']).split()
                                for word in recording_title(display['title']).split() if len(word) > 3))]
            for candidate in catalog_candidates:
                candidate['metadata_equivalent'] = equivalent_recording_metadata(source, candidate)
            item = {'local_id': identity, 'source': {key: value for key, value in source.items() if key != 'local_details'},
                    'file_exists': stat is not None,
                    'current_stat': [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns] if stat else None,
                    'display': display, 'embedded_names': named,
                    'filename_options': local_filename_formats.options(row, patterns),
                    'reason': LocalMusic._identity_reason(row, snapshot, True),
                    'file': row, 'candidates': candidates, 'catalog_candidates': catalog_candidates}
            files.append(item)
            by_path[source['local_path']].append(identity)
            by_display[(source['title'], source['artist'])].append(identity)
        report['files'] = files
        report['missing_files'] = snapshot.get('missing_files', {})
        report['duplicate_paths'] = {key: value for key, value in by_path.items() if len(value) > 1}
        report['duplicate_display'] = {str(key): value for key, value in by_display.items() if len(value) > 1}
        report['counts'] = dict(Counter(item['reason'] for item in files))
        report['database_writes'] = conn.total_changes
        assert conn.total_changes == 0
        report_file('local-match-inventory.json').write_text(json.dumps(report, indent=2) + '\n')
        print('LOCAL_COUNTS=' + json.dumps(report['counts']))
        print('DUPLICATE_PATHS=' + json.dumps(report['duplicate_paths']))
        print('DUPLICATE_DISPLAY=' + json.dumps(report['duplicate_display']))
        for item in files:
            source = item['source']
            print(json.dumps({'local_id': item['local_id'], 'path': source['local_path'],
                'source_id': source['id'], 'recording_id': source['recording_id'],
                'title': source['title'], 'artist': source['artist'], 'reason': item['reason'],
                'exists': item['file_exists'],
                'candidates': [{key: candidate.get(key) for key in
                    ('recording_id', 'title', 'artist', 'score', 'verification', 'current_name_rank',
                     'confirmable', 'musicbrainz_duration', 'current_duration_conflict')}
                    for candidate in item['candidates']],
                'fallback_complete': item['file'].get('identity_evidence', {}).get('fallback', {}).get('complete')}))


def test_summarize_saved_local_inventory():
    path = Path('/tmp/tuneconsole-299-match-analysis/test-0001/local-match-inventory.json')
    if not path.exists():
        pytest.skip('Acquire the read-only library inventory first')
    saved = json.loads(path.read_text())
    summary = {'counts': saved['counts'], 'duplicate_paths': saved['duplicate_paths'],
               'duplicate_display': saved['duplicate_display'], 'unmatched': []}
    for item in saved['files']:
        if item['reason'] == 'identified':
            continue
        fallback = item['file'].get('identity_evidence', {}).get('fallback', {})
        name_options = [option for option in item['filename_options'] if option.get('artist')]
        name_options += [{'title': hint['title'], 'artist': credit['name']}
                         for hint in fallback.get('youtube_hints', ())
                         for credit in hint.get('credits') or [{'name': hint['artist']}]]
        parsed_matches = [{'video_id': candidate['video_id'], 'title': option['title'],
                           'artist': option['artist'], 'local_duration': item['file']['duration'],
                           'youtube_duration': candidate['duration']}
                          for option in name_options for candidate in item['catalog_candidates']
                          if equivalent_recording_metadata({**option, 'duration': item['file']['duration']}, candidate)]
        summary['unmatched'].append({
            'file': item['source']['local_path'], 'duration': item['file']['duration'],
            'reason': item['reason'], 'candidates': item['candidates'],
            'metadata_match_with_parsed_names': parsed_matches,
            'fallback': {key: value for key, value in fallback.items()
                         if key not in ('searches', 'youtube_searches', 'filename_formats')},
            'searches': [{'title': search['title'], 'artist': search['artist'],
                         'results': [{'id': candidate['id'], 'title': candidate['title'],
                                      'length': candidate.get('length'),
                                      'artists': [credit.get('name') or credit.get('artist', {}).get('name')
                                                  for credit in candidate.get('artist-credit', ()) if isinstance(credit, dict)]}
                                     for candidate in search['candidates']]}
                        for search in fallback.get('searches', ())],
            'catalog': [{key: value for key, value in candidate.items() if key in
                        ('id', 'recording_id', 'title', 'artist', 'duration', 'video_id',
                         'orig_title', 'orig_artist', 'metadata_equivalent')}
                        for candidate in item['catalog_candidates']],
        })
    destination = Path('/tmp/tuneconsole-299-matching-analysis-summary.json')
    destination.write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary, indent=2))


def test_read_matching_target_review_decisions():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    videos = ('IHYDUFCD78g', 'EMEOc6uOyTo', 'hwAwkA1XkX0', 'TaOlSxTyBfs',
              'I_NKwXgm738', 'XekUXId2kbA', 'chPM7XPflfw', 'cwZRBQWZRno')
    marks = ','.join('?' for _ in videos)
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        report['reviews'] = [dict(row) for row in conn.execute(f'''
            SELECT id,input_video_id,recording_id,source,status,review_disposition,value
            FROM recording_identifiers WHERE input_video_id IN ({marks})
              AND source IN ('user','audio_verified') ORDER BY id
        ''', videos)]
        report['database_writes'] = conn.total_changes
        assert conn.total_changes == 0
    report_file('local-match-target-reviews.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report['reviews'], indent=2))


def test_metadata_association_on_private_library():
    """Replay saved file/provider facts; do not acquire audio or provider replies."""
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    targets = {
        'local-b40d0d8409c65344a2ed40437889c445': 'IHYDUFCD78g',
        'local-91130c159cf552a59769ebdc3e0c48f4': 'hwAwkA1XkX0',
        'local-ab913c8fbdf656c599f07588e2ab5f7d': 'TaOlSxTyBfs',
        'local-a02f20fae34e5e3a861dceeccd40bbdc': 'I_NKwXgm738',
        'local-7f1875349ca05a5ca8ab3748b2eac78a': 'XekUXId2kbA',
        'local-b41be916fe11596799a47d0f005a933b': 'chPM7XPflfw',
        'local-2b9d66b4d22b5e53be4de0b403fc8282': 'cwZRBQWZRno',
    }
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
        before = music.snapshot
        def retained():
            return {
                'raw_listens': [tuple(row) for row in store.conn.execute('''
                    SELECT id,raw_identity_key,video_id,played_at,local_recording_reference,local_entry_id,
                           audible_s,local_completed_at FROM play_events ORDER BY id''')],
                'source_pins': [tuple(row) for row in store.conn.execute(
                    'SELECT id,track_source_id FROM playlist_items WHERE track_source_id IS NOT NULL ORDER BY id')],
                'ratings': [tuple(row) for row in store.conn.execute('''
                    SELECT rowid,account_id,video_id,recording_reference,status,source,observed_at
                    FROM item_ratings ORDER BY rowid''')],
            }
        saved = retained()
        started = time.perf_counter()
        music._associate_metadata()
        report['association_seconds'] = time.perf_counter() - started
        report['matches'] = []
        for identity, video in targets.items():
            row = music.snapshot['files'][identity]
            local = store.tracks.recording_for_source(identity)
            youtube = store.tracks.recording_for_source(video)
            assert local == youtube, (identity, video, row.get('source_association'))
            assert row.get('identification') == before['files'][identity].get('identification')
            assert row['identity_evidence'] == before['files'][identity]['identity_evidence']
            assert row['source_association']['basis'] == 'recording_metadata'
            assert music.identity_review(identity)['source_match']['video_id'] == video
            report['matches'].append({'local_id': identity, 'video_id': video, 'recording_id': local,
                                      'basis': row['source_association']['local']['basis']})
        assert len(music.snapshot['files']) == len(before['files']) == 53
        assert all(row['identified'] for row in music.local_tracks())
        assert retained() == saved
        music._publish(music.snapshot)
        restarted = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
        assert all(restarted.identity_review(identity)['source_match'] for identity in targets)
        # Exercise the ordinary correction path on a real no-MusicBrainz match.
        identity, video = next(iter(targets.items()))
        review = restarted.identity_review(identity)
        assert restarted.review_identity(identity, review['token'], 'unlink_source', video)
        assert store.tracks.recording_for_source(identity) != store.tracks.recording_for_source(video)
        store.tracks.associate_local_metadata(time.time())
        assert store.tracks.recording_for_source(identity) != store.tracks.recording_for_source(video)
        review = restarted.identity_review(identity)
        assert restarted.review_identity(identity, review['token'], 'undo', '')
        assert store.tracks.recording_for_source(identity) == store.tracks.recording_for_source(video)
        assert retained() == saved
        report['preserved'] = {key: len(rows) for key, rows in saved.items()}
        report['local_files'] = 53
        report['all_identified'] = True
        report['unlink_undo'] = True
        report['provider_requests'] = 0
        report_file('local-metadata-association.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))
