"""Public metadata capture for the reopened Spotify comparison cases."""
import json
from pathlib import Path

from yt_playlist.providers import musicbrainz


def test_capture_release_and_credit_evidence():
    destination = Path('/tmp/tuneconsole-dev-1987-equivalence-provider.json')
    evidence = json.loads(destination.read_text()) if destination.exists() else {'recordings': {}, 'artists': {}}
    if 'search' not in evidence:
        evidence['search'] = musicbrainz.recording_candidates('Supersede', 'Carbon Based Lifeforms',
                                                            album='Interloper', duration_s=499.2)
        destination.write_text(json.dumps(evidence, indent=2) + '\n')
    references = {'640815a2-d8a4-410a-8537-74976ecbc6e5',
                  '1f382787-1857-4e79-8560-131ca0c9cf79',
                  'f437f908-2eec-49ba-81b4-f58e493c9cb8'}
    artists = set()
    for path in Path('/tmp/tuneconsole-dev-1987-comparison-fix-mounted').glob('test-*/*review.json'):
        for request in json.loads(path.read_text()).get('musicbrainz_evidence_requests', ()):
            if request[0] == 'recording':
                references.add(request[1])
            elif request[0] == 'artist':
                artists.add(request[1])
    for identity in sorted(references):
        try:
            if not evidence['recordings'].get(identity, {}).get('id'):
                evidence['recordings'][identity] = musicbrainz.recording_details(identity)
        except Exception as error:
            evidence['recordings'][identity] = {'error': str(error)}
            destination.write_text(json.dumps(evidence, indent=2) + '\n')
            break
        destination.write_text(json.dumps(evidence, indent=2) + '\n')
    for identity in sorted(artists):
        try:
            if not evidence['artists'].get(identity, {}).get('id'):
                evidence['artists'][identity] = musicbrainz.artist_details(identity)
        except Exception as error:
            evidence['artists'][identity] = {'error': str(error)}
        destination.write_text(json.dumps(evidence, indent=2) + '\n')
    assert any(row.get('id') for row in evidence['recordings'].values()), evidence
