"""Explicit, read-only provider check; excluded from ordinary test discovery.

The source facts below are official YouTube metadata from the named catalog
examples. No cloud audio or installed database is accessed.
"""
import json
from functools import partial
from pathlib import Path

import requests
from ytmusicapi import YTMusic

from yt_playlist.providers import musicbrainz


def test_named_cover_provider_coverage():
    cases = (
        ('The Sky Was Pink (Holden Remix)', 'Nathan Fake', 'The Sky Was Pink', 571),
        ('The Sky Was Pink', 'Vessels', 'The Sky Was Pink', 339),
        ('Zombie', 'Fela Kuti', 'Zombie', 746),
        ('Zombie', 'Newen Afrobeat', 'Newen Plays Fela (Vol. II)', 675),
    )
    destination = Path('/tmp/tuneconsole-1793-provider-work-coverage.json')
    report = json.loads(destination.read_text()) if destination.exists() else []
    by_credit = {(item['title'], item['artist']): item for item in report}
    try:
        for title, artist, album, duration in cases:
            item = by_credit.get((title, artist))
            if item is not None and item.get('search_metadata') != [album, duration]:
                item = None
            if item is None:
                results = musicbrainz.recording_candidates(title, artist, album=album, duration_s=duration)
                item = {'title': title, 'artist': artist, 'search_metadata': [album, duration],
                        'search': results, 'details': []}
                report = [row for row in report if (row['title'], row['artist']) != (title, artist)]
                report.append(item)
            results = item['search']
            source = dict(orig_title=title, orig_artist=artist, album=album, duration_s=duration,
                          video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='known', album_browse_id='known')
            for result in results:
                if musicbrainz.album_recording_source(result, [source]) is not None:
                    if not any(row['id'] == result['id'] for row in item['details']):
                        item['details'].append(musicbrainz.recording_details(result['id']))
                    if len(item['details']) == 4:
                        break
    finally:
        destination.write_text(json.dumps(report, indent=2))
    assert len(report) == len(cases)


def test_named_cover_youtube_credits():
    """Inspect public release credits, without cookies, audio or library writes."""
    cases = (
        ('pN0QzsTbgmg', 'MPREb_2lkKmzjWVku'),
        ('-BsnwLc5xCw', 'MPREb_TVMAACASU6i'),
        ('qk3U9Pqy9R0', 'MPREb_aJHCw5h9Gma'),
        ('N4YJWri8NPI', 'MPREb_Huc78xQv2O8'),
    )
    destination = Path('/tmp/tuneconsole-1793-youtube-credits.json')
    report = json.loads(destination.read_text()) if destination.exists() else []
    completed = {item['video_id'] for item in report if 'credits' in item}
    with requests.Session() as session:
        session.request = partial(session.request, timeout=8)
        youtube = YTMusic(requests_session=session)
        try:
            for video, release in cases:
                if video in completed:
                    continue
                album = youtube.get_album(release)
                tracks = [row for row in album.get('tracks') or [] if row.get('videoId') == video]
                details = youtube.get_song(video).get('videoDetails') or {}
                item = {'video_id': video, 'release': release, 'title': album.get('title'),
                        'tracks': tracks, 'video_details': details}
                for row in tracks:
                    if row.get('creditsBrowseId'):
                        item['credits'] = youtube.get_song_credits(row['creditsBrowseId'])
                if 'credits' not in item:
                    item['credits'] = youtube.get_song_credits('MPTC' + video)
                report = [row for row in report if row['video_id'] != video]
                report.append(item)
        finally:
            destination.write_text(json.dumps(report, indent=2))
    assert len(report) == len(cases)


def test_named_credit_work_provider_coverage():
    """Save public composition facts for an isolated, repeatable catalog replay."""
    destination = Path('/tmp/tuneconsole-1793-writer-work-coverage.json')
    report = json.loads(destination.read_text()) if destination.exists() else []
    try:
        for title, writer in (('The Sky Was Pink', 'Nathan Fake'), ('Zombie', 'Fela Kuti')):
            item = next((row for row in report if row['title'] == title), None)
            if item is None:
                item = {'title': title, 'writers': [writer],
                        'search': musicbrainz.work_candidates(title, [writer]), 'details': []}
                report.append(item)
            for row in item['search']:
                if not any(detail['id'] == row['id'] for detail in item['details']):
                    item['details'].append(musicbrainz.work_details(row['id']))
    finally:
        destination.write_text(json.dumps(report, indent=2))
    assert len(report) == 2
    for item in report:
        assert len([detail for detail in item['details'] if musicbrainz.writer_work_candidate(
            detail['id'], detail, item['title'], item['writers'])]) == 1


def test_save_named_cover_replay_inputs():
    """Prepare retained provider facts for a network-free private-library check."""
    youtube = json.loads(Path('/tmp/tuneconsole-1793-youtube-credits.json').read_text())
    works = json.loads(Path('/tmp/tuneconsole-1793-writer-work-coverage.json').read_text())
    recordings = json.loads(Path('/tmp/tuneconsole-1793-provider-work-coverage.json').read_text())
    assert len(youtube) == 4 and len(works) == 2 and len(recordings) == 4
    for item in youtube:
        item['video_details'] = {key: value for key, value in item['video_details'].items()
                                 if key in ('videoId', 'title', 'lengthSeconds', 'channelId', 'musicVideoType')}
        item.pop('tracks', None)
    destination = Path('/tmp/tuneconsole-1793-covers-actual/test-0001/provider-inputs.json')
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps({'youtube': youtube, 'works': works, 'recordings': recordings}, indent=2))
