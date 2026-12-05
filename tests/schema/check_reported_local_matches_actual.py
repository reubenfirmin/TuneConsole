"""Read-only evidence for the reported One and Atacama catalog matches."""
from contextlib import closing
from inspect import unwrap
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.local_source_policy import metadata_conflicts, verified_identification
from yt_playlist.core.track_policy import equivalent_recording_metadata
from yt_playlist.core.store import Store
from yt_playlist.library import local_catalog_matching, local_filename_formats, track_detail
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.repos import catalog_artist_evidence, recording_relationships
from yt_playlist.repos.tracks import TrackRepo
from yt_playlist.util.matching import normalize, recording_title
from yt_playlist.util.recording_names import title_key


def test_reported_local_match_evidence():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        # Use the actual repository reader, without its Store connection wrapper.
        inputs = unwrap(TrackRepo.local_youtube_metadata_sources)(SimpleNamespace(conn=conn))
        formats = conn.execute('SELECT value FROM settings WHERE key=?',
                               (local_filename_formats.SETTING,)).fetchone()
        patterns = local_filename_formats.enabled(local_filename_formats.load(
            {local_filename_formats.SETTING: formats[0]} if formats else None))
        report['filename_formats'] = patterns
        cases = {
            'One': '6042ae0b-fcf2-4890-bc80-9e439fce67fb',
            'Atacama': '67dcdc42-d267-4ee6-9a09-11aa02454688',
        }
        report['cases'] = {}
        for title, reference in cases.items():
            selected = [row for row in inputs if row['mb_recording_id'] == reference
                        or ((row['title'] or '').casefold() == title.casefold()
                            or (row['title'] or '').casefold().startswith(title.casefold() + ' ('))
                        and (title == 'Atacama' or normalize(row['artist']) == 'u2')]
            recordings = sorted({row['recording_id'] for row in selected})
            assert recordings, title
            slots = ','.join('?' for _ in recordings)
            source_rows = [dict(row) for row in conn.execute(f'''
                SELECT s.id,s.recording_id,s.source_type,s.video_id,s.local_id,s.local_path,
                       s.local_present,s.available,s.effective_available,s.orig_title,s.orig_artist,
                       s.title,s.artist,s.album,s.duration_s,s.video_type,s.artist_browse_id,
                       s.album_browse_id,s.association_history,s.metadata_corrected_fields,
                       r.title recording_title,r.artist recording_artist,r.effective_album recording_album,
                       r.mb_recording_id,r.metadata_corrections
                FROM track_sources s JOIN recordings r ON r.id=s.recording_id
                WHERE s.recording_id IN ({slots}) ORDER BY s.id
            ''', recordings)]
            source_by_local = {row['local_id']: row for row in source_rows if row['local_id']}
            locals_ = []
            for local in selected:
                if local['source_type'] != 'local':
                    continue
                saved = json.loads(local['local_details'] or '{}')
                named = local_catalog_matching.names(saved, local, patterns)
                comparisons = []
                for candidate in selected:
                    if candidate['source_type'] != 'youtube':
                        continue
                    unlinked = saved.get('identity_review', {}).get('source_association', {})
                    comparisons.append({
                        'video_id': candidate['video_id'], 'recording_id': candidate['recording_id'],
                        'title': candidate['title'], 'artist': candidate['artist'],
                        'album': candidate['album'], 'duration': candidate['duration'],
                        'disposition': candidate['disposition'],
                        'reviewed_reference': candidate['reviewed_reference'],
                        'explicit_unlink': unlinked.get('video_id') == candidate['video_id']
                            or unlinked.get('recording_id') == candidate['recording_id'],
                        'reviewed_reference_conflict': bool(candidate['reviewed_reference']
                            and candidate['reviewed_reference'] != local['mb_recording_id']),
                        'identified_metadata_conflict': bool(verified_identification(saved)
                            and not any(not metadata_conflicts(saved, candidate, named=option) for option in named)),
                        'name_comparisons': [{
                            'basis': option['basis'],
                            'same_title_key': title_key(option) == title_key(candidate),
                            'same_artist_key': normalize(option['artist']) == normalize(candidate['artist']),
                            'duration_difference': option['duration'] - candidate['duration']
                                if option.get('duration') is not None and candidate['duration'] is not None else None,
                            'equivalent_recording_metadata': equivalent_recording_metadata(option, candidate),
                        } for option in named],
                    })
                locals_.append({
                    'source': source_by_local[local['local_id']],
                    'matching_metadata': {key: value for key, value in local.items()
                                          if key not in ('local_details', 'local_revision')},
                    'file_metadata': {key: saved[key] for key in (
                        'title', 'artist', 'album', 'duration', 'tagged', 'metadata', 'original_tags',
                        'identification', 'identity_review', 'source_association', 'probe_pending') if key in saved},
                    'identification_reason': saved.get('identity_evidence', {}).get('reason'),
                    'matching_names': [{key: option[key] for key in ('basis', 'title', 'version', 'artist', 'album', 'duration', 'performer_ids')
                                        if key in option} for option in named],
                    'filename_names': local_filename_formats.options(saved, patterns),
                    'comparisons': comparisons,
                })
            relationships = [dict(row) for row in conn.execute(
                f'SELECT * FROM recording_relationships WHERE recording_id IN ({slots}) ORDER BY id', recordings)]
            identifiers = [dict(row) for row in conn.execute(
                f'SELECT * FROM recording_identifiers WHERE recording_id IN ({slots}) ORDER BY id', recordings)]
            credits = catalog_artist_evidence.source_credits(conn, [row['id'] for row in source_rows])
            for local in locals_:
                metadata = local['matching_metadata']
                relationships_for_page = recording_relationships.detail(conn, None, local_id=metadata['local_id'])
                reader = SimpleNamespace(tracks=SimpleNamespace(recording_variant_inputs=lambda ids:
                    unwrap(TrackRepo.recording_variant_inputs)(SimpleNamespace(conn=conn), ids)))
                local['track_page_variants'] = [{key: row.get(key) for key in (
                    'recording_id', 'video_id', 'local_id', 'title', 'artist', 'duration', 'variant_source')}
                    for row in track_detail.variants(reader, metadata, relationships_for_page)]
            case = {'local': locals_, 'sources': source_rows, 'relationships': relationships,
                    'identifiers': identifiers, 'performing_credits': credits}
            report['cases'][title] = case
        report['database_writes'] = conn.total_changes
        assert conn.total_changes == 0
    report_file('reported-local-match-evidence.json').write_text(json.dumps(report, indent=2) + '\n')
    summary = {}
    for title, case in report['cases'].items():
        summary[title] = {
            'local': [{
                'matching_metadata': local['matching_metadata'],
                'file_metadata': {key: value for key, value in local['file_metadata'].items()
                                  if key not in ('identification', 'original_tags')},
                'identification': {key: value for key, value in local['file_metadata'].get('identification', {}).items()
                                   if key in ('recording_id', 'title', 'artist', 'artist_credit', 'duration',
                                              'musicbrainz_duration', 'year', 'album', 'disambiguation', 'composition')},
                'matching_names': local['matching_names'], 'comparisons': local['comparisons'],
                'filename_names': local['filename_names'], 'track_page_variants': local['track_page_variants'],
            } for local in case['local']],
            'sources': [{key: value for key, value in source.items()
                         if key not in ('association_history', 'metadata_corrections')}
                        for source in case['sources']],
            'relationships': [{key: value for key, value in row.items() if key != 'evidence'}
                              for row in case['relationships']],
            'identifiers': [{key: value for key, value in row.items() if key != 'evidence'}
                            for row in case['identifiers']],
            'performing_credits': case['performing_credits'],
        }
    report_file('reported-local-match-summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps({title: {'local_files': len(case['local']),
                             'youtube_sources': sum(row['source_type'] == 'youtube' for row in case['sources'])}
                      for title, case in report['cases'].items()}, indent=2))


def test_existing_local_copies_associate_and_appear_on_track_page():
    """Exercise the startup association job on a private actual-library snapshot."""
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    pairs = {
        'local-969ed32321215effafc91fb052d57dca': ('b02QSIHuW0Y', ('oNAMQkFg5QU', 'OFjwnn28Uss')),
        'local-21d4e42fd86f5be8a16c781577b4986e': ('5HtmuO0NaPI', ('h_ACSvw1rAs', 'Twf7MhvoA5A')),
    }
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
        original_identifications = {identity: music.snapshot['files'][identity]['identification'] for identity in pairs}
        retained_sql = {
            'listens': 'SELECT id,raw_identity_key,video_id,played_at,audible_s FROM play_events ORDER BY id',
            'ratings': 'SELECT rowid,account_id,video_id,recording_reference,status,source,observed_at FROM item_ratings ORDER BY rowid',
            'playlist_sources': 'SELECT id,track_source_id FROM playlist_items ORDER BY id',
        }
        retained = {key: list(map(tuple, store.conn.execute(sql))) for key, sql in retained_sql.items()}
        started = time.perf_counter()
        music._associate_metadata()
        report['association_seconds'] = time.perf_counter() - started
        report['pairs'] = []
        for identity, (video, others) in pairs.items():
            recording = store.tracks.recording_for_source(identity)
            assert recording == store.tracks.recording_for_source(video), (identity, video)
            assert all(recording != store.tracks.recording_for_source(other) for other in others)
            assert music.snapshot['files'][identity]['identification'] == original_identifications[identity]
            relationships = store.tracks.recording_relationships(identity, local=True)
            metadata = next(row for row in store.tracks.repository.local_youtube_metadata_sources(video)
                            if row['local_id'] == identity)
            variants = track_detail.variants(store, metadata, relationships)
            assert video in {row.get('video_id') for row in variants}, variants
            report['pairs'].append({'local_id': identity, 'video_id': video, 'recording_id': recording,
                'variants': [{key: row.get(key) for key in ('video_id', 'local_id', 'title', 'artist', 'variant_source')}
                             for row in variants]})
        assert {key: list(map(tuple, store.conn.execute(sql))) for key, sql in retained_sql.items()} == retained
        music._publish(music.snapshot)
        restarted = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
        restarted._associate_metadata()
        assert all(store.tracks.recording_for_source(identity) == store.tracks.recording_for_source(video)
                   for identity, (video, _) in pairs.items())
        report['retained'] = {key: len(rows) for key, rows in retained.items()}
        report['restart_preserved_matches'] = True
    report_file('reported-local-match-repair.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


@pytest.mark.browser
def test_reported_local_matches_render_from_library_navigation(page, monkeypatch):
    """Open both named files through Local and inspect their actual Versions rows."""
    import socket
    import uvicorn
    from playwright.sync_api import expect

    from tests.live_server import LiveServer
    from yt_playlist.web.app import create_app

    report = {'pages': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{port}'
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    for name, identity, video in (
                        ('one', 'local-969ed32321215effafc91fb052d57dca', 'b02QSIHuW0Y'),
                        ('atacama', 'local-21d4e42fd86f5be8a16c781577b4986e', '5HtmuO0NaPI'),
                    ):
                        assert page.goto(base + '/playlists').ok
                        toggle = page.get_by_role('button', name='Navigation menu', exact=True)
                        if toggle.is_visible() and toggle.get_attribute('aria-expanded') != 'true':
                            toggle.click()
                            expect(page.locator('#app-navigation-menu')).to_have_css('opacity', '1')
                        page.get_by_role('navigation', name='Main navigation').get_by_role(
                            'link', name='Local', exact=True).click()
                        page.get_by_role('searchbox', name='Search local tracks', exact=True).fill(name)
                        page.locator('.local-track-search').get_by_role('button', name='Search', exact=True).click()
                        table = page.get_by_role('table', name='All local tracks')
                        row = table.locator('tbody tr').filter(
                            has=page.locator(f'[data-song-context*="{identity}"]'))
                        expect(row).to_have_count(1)
                        row.locator('.local-track-title a.ptitle').click()
                        page.wait_for_function('!navigation.transition')
                        expect(page.locator('.track-detail h1')).to_be_in_viewport()
                        variants = page.get_by_role('table', name='Versions', exact=True)
                        expect(variants).to_be_visible()
                        recording = str(store.tracks.recording_for_source(identity))
                        youtube = variants.locator(f'tr[data-vid="{video}"]')
                        expect(youtube).to_have_attribute('data-recording-id', recording)
                        local = variants.locator('tbody tr').filter(
                            has=page.locator(f'[data-song*="{identity}"]'))
                        expect(local).to_have_attribute('data-recording-id', recording)
                        expect(local.locator('.track-variant-variation')).to_contain_text('Local')
                        expect(page.locator('main')).to_have_css('opacity', '1')
                        page.screenshot(path=report_file(f'reported-{name}-track-{width}.png'), full_page=True)
                        report['pages'].append({
                            'name': name, 'width': width, 'url': page.url,
                            'entry': 'Playlists > navigation > Local > named file',
                            'recording_id': recording, 'video_id': video,
                            'heading': page.locator('.track-detail h1').inner_text(),
                            'versions': variants.inner_text(),
                            'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                            'browser': page.context.browser.version,
                        })
    report_file('reported-local-matches-rendered.json').write_text(json.dumps(report, indent=2) + '\n')
