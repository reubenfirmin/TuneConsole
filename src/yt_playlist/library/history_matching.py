"""History attribution and provenance decisions over supplied library matches."""
from collections import Counter
from yt_playlist.core.recording_matching import description_key


def import_identity(identities):
    main = [identity for identity in identities if identity.is_master]
    candidates = main or identities
    return candidates[0].id if len(candidates) == 1 else None


def spotify_rows(parsed, matches):
    matched, unmatched, listens = [], Counter(), []
    for row in parsed:
        entry = matches[description_key(row)]
        key, in_catalog = entry if isinstance(entry, tuple) else (entry, bool(entry))
        listens.append((row['spotify_uri'], row['ts'], row['artist'], key) if in_catalog
                       else (row['spotify_uri'], row['ts'], row['artist'], key, False))
        if not in_catalog:
            unmatched[row['artist']] += 1
        if key:
            # Spotify ids never become YouTube video ids.
            matched.append((key, None, row['ts']))
    return matched, unmatched, listens


def takeout_rows(parsed, owned, videos, recordings):
    matched, unmatched = [], Counter()
    for row in parsed:
        key = (videos.get(row['video_id']) if row['video_id']
               else recordings[(row['title'], row['artist'])])
        if key not in owned:
            unmatched[row['artist'] or '?'] += 1
        else:
            matched.append((key, row['video_id'], row['ts']))
    return matched, unmatched
