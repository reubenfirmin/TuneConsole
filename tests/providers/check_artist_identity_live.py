"""Explicit public identity lookup check, excluded from ordinary test discovery.

Copy managed `artist-identity-inputs.json` and `named-artist-subjects.json` reports
to `/tmp/tuneconsole-1914-artist-inputs.json` and
`/tmp/tuneconsole-1914-artist-subjects.json` before running this file. Existing
captures are reused; remove the output report explicitly to refresh them.
No installed database, authenticated YouTube client, audio or account mutation is used.
"""
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path

import requests
from ytmusicapi import YTMusic

from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.providers import artist_identity


PAIRS = ((6774, 6869), (573, 2611), (3911, 5537),
         (6773, 6868), (6801, 6888), (6814, 6895))


def test_named_artist_provider_acquisition(monkeypatch):
    sources = json.loads(Path('/tmp/tuneconsole-1914-artist-inputs.json').read_text())
    recordings = {recording for pair in PAIRS for recording in pair}
    references = sorted({(member['provider'], member['provider_id'])
        for source in sources if source['recording_id'] in recordings
        for member in source['credits'] if member['provider'] in ('youtube', 'musicbrainz', 'discogs')})
    subjects = json.loads(Path('/tmp/tuneconsole-1914-artist-subjects.json').read_text())
    references = sorted(set(references) | {(provider, identity)
        for row in subjects for artist in row['subject']['artists']
        for provider, identity in artist['providers'] if provider in ('youtube', 'musicbrainz', 'discogs')})
    destination = Path('/tmp/tuneconsole-1914-live-artist-evidence.json')
    report = (json.loads(destination.read_text()) if destination.exists()
              else {'captured_at': datetime.now(timezone.utc).isoformat(), 'lookups': []})
    completed = {(row['provider'], row['identity']) for row in report['lookups']}
    with requests.Session() as session:
        session.request = partial(session.request, timeout=8)
        youtube = YTMusic(requests_session=session)
        methods = {'youtube': youtube.get_artist,
                   'musicbrainz': artist_identity.musicbrainz.artist_details,
                   'discogs': artist_identity.discogs.artist_details}
        captures = {}

        def capture(provider):
            def read(identity, **kwargs):
                try:
                    data = methods[provider](identity, **kwargs)
                except Exception as error:
                    captures[provider, identity] = {'parser_or_transport_error': type(error).__name__}
                    raise
                fields = ('name', 'channelId') if provider == 'youtube' else ('id', 'name', 'urls', 'relations')
                captures[provider, identity] = {'response': {key: data[key] for key in fields if key in data}}
                return data
            return read

        monkeypatch.setattr(youtube, 'get_artist', capture('youtube'))
        monkeypatch.setattr(artist_identity.musicbrainz, 'artist_details', capture('musicbrainz'))
        monkeypatch.setattr(artist_identity.discogs, 'artist_details', capture('discogs'))
        access = YouTubeMusicAccess.for_client(youtube)
        try:
            for provider, identity in references:
                if (provider, identity) in completed:
                    continue
                result = {'provider': provider, 'identity': identity,
                          'captured_at': datetime.now(timezone.utc).isoformat()}
                try:
                    result['proof'] = artist_identity.lookup(provider, identity, store=None, youtube=access)
                except Exception as error:
                    result.update(error=type(error).__name__, detail=str(error),
                                  http_status=getattr(error.__cause__, 'code', None))
                result.update(captures.get((provider, identity), {}))
                report['lookups'].append(result)
                destination.write_text(json.dumps(report, indent=2))
        finally:
            destination.write_text(json.dumps(report, indent=2))
    assert set(references) <= {(row['provider'], row['identity']) for row in report['lookups']}
    cj = next(row for row in report['lookups'] if row['provider'] == 'musicbrainz'
              and row['identity'] == '8ab9a62f-b8e6-4719-8e0a-0f9ea94b1955')
    assert ['discogs', '1196'] in (cj.get('proof') or {}).get('links', [])
