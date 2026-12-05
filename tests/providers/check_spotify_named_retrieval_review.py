"""Independent fresh public-metadata check of #1987's remaining named version."""
from datetime import datetime, timezone
from functools import partial
import io
import json
from pathlib import Path

import requests
from ytmusicapi import YTMusic

from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.controllers.spotify_library import source_description
from yt_playlist.integrations.spotify import SpotifyIAO


def test_the_few_requested_version_with_fresh_provider_metadata():
    capture = json.loads(Path('/tmp/tuneconsole-1987-replay/spotify-0004.json').read_text())
    raw = ('<script id="__NEXT_DATA__">' + json.dumps(capture['metadata']) + '</script>').encode()
    source = source_description(capture['source'], SpotifyIAO._track_description(io.BytesIO(raw)))
    assert source['duration_s'] == 218.032
    assert [credit['name'] for credit in source['artists']] == [
        'Douglas Greed', 'Ben Lukas Boysen', 'Odd Beholder']
    evidence = {'started_at': datetime.now(timezone.utc).isoformat(), 'source': source,
                'transport': 'Fresh unauthenticated public metadata; no audio or provider writes',
                'requests': []}
    destination = Path('/tmp/tuneconsole-dev-1987-few-expanded-20261204.json')

    def save():
        destination.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + '\n')

    with requests.Session() as session:
        session.request = partial(session.request, timeout=(5, 15))
        provider = YTMusic(requests_session=session)

        class ObservedProvider:
            def search(self, query, filter, **options):
                entry = {'query': query, 'filter': filter, 'options': options}
                evidence['requests'].append(entry)
                try:
                    entry['results'] = provider.search(query, filter=filter, **options)
                    return entry['results']
                except Exception as error:
                    entry['error'] = {'class': type(error).__name__, 'detail': str(error)[:600]}
                    raise
                finally:
                    save()

            def get_album(self, browse_id):
                entry = {'browse_id': browse_id}
                evidence['requests'].append(entry)
                try:
                    entry['album'] = provider.get_album(browse_id)
                    return entry['album']
                except Exception as error:
                    entry['error'] = {'class': type(error).__name__, 'detail': str(error)[:600]}
                    raise
                finally:
                    save()

        evidence['decision'] = RecordingMatcher().youtube(source, ObservedProvider())
        save()
    assert evidence['decision']['match'], evidence['decision']
