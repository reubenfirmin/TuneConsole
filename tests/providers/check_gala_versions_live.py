"""Explicit public-provider inspection for the reported Gala version pair."""
from functools import partial
import json

import requests
from ytmusicapi import YTMusic

from tests.library_image.fixtures import report_file


def test_capture_exact_gala_video_credits():
    report = []
    with requests.Session() as session:
        session.request = partial(session.request, timeout=8)
        youtube = YTMusic(requests_session=session)
        try:
            for video in ('Qvu033SBMYU', 'bPj-4GmqGME'):
                details = youtube.get_song(video).get('videoDetails') or {}
                item = {'video_id': video, 'details': {key: details.get(key) for key in (
                    'videoId', 'title', 'lengthSeconds', 'channelId', 'musicVideoType')},
                    'credits': youtube.get_song_credits('MPTC' + video)}
                report.append(item)
        finally:
            report_file('/tmp/tuneconsole-2016-gala-public-credits.json').write_text(
                json.dumps(report, indent=2))
    assert len(report) == 2
