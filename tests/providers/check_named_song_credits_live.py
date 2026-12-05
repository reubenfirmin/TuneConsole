"""Explicit public-provider inspection for the outstanding catalog examples."""
from datetime import datetime, timezone
from functools import partial
import json

import requests
from ytmusicapi import YTMusic

from tests.library_image.fixtures import report_file


def test_capture_named_video_evidence():
    report = {'captured_at': datetime.now(timezone.utc).isoformat(), 'sources': []}
    with requests.Session() as session:
        session.request = partial(session.request, timeout=8)
        youtube = YTMusic(requests_session=session)
        try:
            for video in ('MFkfLDm4OMg', 'D_7PleqXx54', 'pN0QzsTbgmg', '-BsnwLc5xCw',
                          'qk3U9Pqy9R0', 'N4YJWri8NPI'):
                item = {'video_id': video}
                report['sources'].append(item)
                for key, method, identity in (
                        ('song', youtube.get_song, video),
                        ('credits', youtube.get_song_credits, 'MPTC' + video)):
                    try:
                        item[key] = method(identity)
                    except Exception as error:
                        item[key + '_error'] = f'{type(error).__name__}: {error}'
                if video == 'MFkfLDm4OMg':
                    for key, method, identity in (
                            ('watch', partial(youtube.get_watch_playlist, limit=1), video),
                            ('album', youtube.get_album, 'MPREb_9xXvj6wznz1')):
                        try:
                            item[key] = method(identity)
                        except Exception as error:
                            item[key + '_error'] = f'{type(error).__name__}: {error}'
        finally:
            report_file('/tmp/tuneconsole-1793-named-public-evidence.json').write_text(
                json.dumps(report, indent=2))
    assert len(report['sources']) == 6


def test_capture_rust_release_playlist():
    with requests.Session() as session:
        session.request = partial(session.request, timeout=8)
        youtube = YTMusic(requests_session=session)
        result = youtube.get_playlist('OLAK5uy_mA4xH5QXcSbduNG25WNxsqzd-7i9_8FVM', limit=100)
        report_file('/tmp/tuneconsole-1793-rust-release-playlist.json').write_text(json.dumps(result, indent=2))
    assert result['tracks']


def test_capture_rust_musicbrainz_metadata():
    from yt_playlist.providers import musicbrainz

    report = {'captured_at': datetime.now(timezone.utc).isoformat()}
    for key, lookup in (
            ('recording', lambda: musicbrainz.recording_details('57a4065a-3155-4af5-a5a7-e5d351a23977')),
            ('search', lambda: musicbrainz.recording_candidates('Rust (Mixed)', 'Ben Böhmer',
                album='Global Underground: Select #10 (Mixed)', duration_s=295))):
        try:
            report[key] = lookup()
        except Exception as error:
            report[key + '_error'] = f'{type(error).__name__}: {error}'
    report_file('/tmp/tuneconsole-1793-rust-musicbrainz.json').write_text(json.dumps(report, indent=2))
    assert 'recording' in report or 'recording_error' in report
