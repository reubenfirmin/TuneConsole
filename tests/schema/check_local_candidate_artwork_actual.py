"""Acquire public cover evidence for the reported real fingerprint candidates."""
import json
from pathlib import Path
import time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.providers import coverart, musicbrainz


def test_acquire_reported_candidate_artwork():
    if managed_database() is not None:
        pytest.skip('Public provider acquisition runs outside the offline library container')
    saved = Path('/tmp/tuneconsole-1873-filename-choices/test-0001/reported-filename-results.json')
    if not saved.exists():
        pytest.skip('Prepare the reported actual-library fingerprint candidates first')
    destination = Path('/tmp/tuneconsole-1873-candidate-artwork.json')
    observations = []
    for row in json.loads(saved.read_text()):
        reference = row['selected']['recording_id']
        observation = {'file': row['file'], 'recording_id': reference, 'captured_at': time.time()}
        try:
            document = musicbrainz.recording_details(reference)
            assert document['id'] == reference
            observation['musicbrainz'] = document
            releases = [release['id'] for release in document.get('releases', ()) if release.get('id')]
            result = coverart.lookup(releases)
            observation['artwork'] = {'status': result.status, 'url': result.url, 'retry_in': result.retry_in}
        except Exception as error:
            observation['error'] = {'type': type(error).__name__, 'message': str(error)}
        observations.append(observation)
        destination.write_text(json.dumps(observations, ensure_ascii=False, indent=2))
    assert observations and all(row.get('artwork', {}).get('status') == 'found' for row in observations), observations
