"""Album matching, edition resolution, and save checks for Spotify Account Data imports."""
from __future__ import annotations

from collections import defaultdict
import re

from yt_playlist.controllers.spotify_library_parse import (
    _ALBUM_STATE,
    _fingerprint,
    _load_state,
    _spotify_url,
)
from yt_playlist.core import recording_matching
from yt_playlist.core.recording_evidence import release_matches, release_tracks
from yt_playlist.util.matching import fuzzy_ratio, normalize, track_artist
from yt_playlist.util.retry import with_retry
from yt_playlist.util.thumbnails import best_thumb

def _album_title(title, artist=''):
    """Edition-insensitive title for catalog matching; the displayed title remains untouched."""
    return recording_matching.album_key(title, artist)


def _album_artist(artist):
    return recording_matching.artists({'artist': artist})


def _album_fingerprint(source):
    return _fingerprint("album", source.get("uri") or source.get("source_uri") or "|".join((
        normalize(source["title"]), normalize(source["artist"]))))


def _album_state(store, account_id):
    saved = {(recording_matching.text_key(a.get("title")), recording_matching.text_key(a.get("artist")))
             for a in store.collection.get_saved_albums(account_id=account_id)}
    editions = defaultdict(list)
    for title, artist in saved:
        editions[_album_title(title, artist)].append(_album_artist(artist))
    return _load_state(store, f"{_ALBUM_STATE}:{account_id}"), saved, editions


def _album_skip_reason(source, markers, saved, editions, *, fingerprint=None, edition_key=None):
    if (fingerprint if fingerprint is not None else _album_fingerprint(source)) in markers:
        return "previously_imported"
    if edition_key is not None:
        wanted_title, wanted = edition_key
    else:
        wanted_title = _album_title(source['title'], source['artist'])
        wanted = _album_artist(source['artist'])
    if not wanted:
        return None
    if isinstance(editions, dict):
        candidates = editions.get(wanted_title, ())
        if any(artists and (wanted <= artists or artists <= wanted) for artists in candidates):
            return "already_in_library"
    elif any(title == wanted_title and artists and (wanted <= artists or artists <= wanted)
             for title, artists in editions):
        return "already_in_library"
    return None


def album_candidates(results, row, limit=5):
    """Rank supplied album facts, including edition and year ambiguity."""
    wanted_title = recording_matching.text_key(row["title"])
    wanted_base = _album_title(row["title"], row['artist'])
    wanted_artist = _album_artist(row["artist"])
    ranked = {}
    for result in results:
        browse = result.get("browseId")
        if not browse:
            continue
        artist = track_artist(result)
        result_title = recording_matching.text_key(result.get("title", ""))
        result_base = _album_title(result.get('title', ''), artist)
        title_score = max(fuzzy_ratio(wanted_title, result_title), fuzzy_ratio(wanted_base, result_base))
        actual_artists = recording_matching.artists(result)
        artist_score = fuzzy_ratio(' '.join(sorted(wanted_artist)), ' '.join(sorted(actual_artists)))
        score = .8 * title_score + .2 * artist_score
        same_title = wanted_title == result_title or wanted_base == result_base
        confident = same_title and recording_matching.performer_comparison(
            row, result, supported=same_title) == 'matched'
        year = str(result.get("year") or "")
        source_year = str(row.get("year") or "")
        if source_year and year and source_year != year:
            confident = False
        candidate = {
            "browse_id": browse, "title": result.get("title") or "Untitled album",
            "artist": artist, "thumbnail": best_thumb(result.get("thumbnails")),
            "year": year,
            "score": round(score, 3), "title_score": round(title_score, 3),
            "artist_score": round(artist_score, 3), "confident": confident,
        }
        if browse not in ranked or candidate["score"] > ranked[browse]["score"]:
            ranked[browse] = candidate
    return sorted(ranked.values(), key=lambda candidate: -candidate["score"])[:limit]


def _artist_discography_albums(client, row, *, retry):
    if not hasattr(client, 'get_artist'):
        return []
    try:
        artists = retry(lambda: client.search(row['artist'], filter='artists')) or []
    except Exception:
        return []
    matched_ids = [
        item['browseId'] for item in artists
        if isinstance(item, dict) and item.get('browseId')
        and recording_matching.performer_comparison(
            row, {'artist': item.get('artist') or item.get('title') or ''}, supported=True) == 'matched'
    ]
    found = []
    for browse_id in matched_ids[:2]:
        try:
            profile = retry(lambda: client.get_artist(browse_id)) or {}
        except Exception:
            continue
        albums_section = profile.get('albums') or {}
        found.extend(item for item in (albums_section.get('results') or []) if isinstance(item, dict))
        if albums_section.get('browseId') and albums_section.get('params') and hasattr(client, 'get_artist_albums'):
            try:
                extra = retry(lambda: client.get_artist_albums(
                    albums_section['browseId'], albums_section['params'])) or []
                found.extend(item for item in extra if isinstance(item, dict))
            except Exception:
                pass
    return found


def find_album_candidates(client, row, limit=5, *, retry=with_retry):
    """Try the supplied description, artist discography, then title fallback."""
    scored, failures = {}, []
    wanted_artists = _album_artist(row['artist'])
    names = dict.fromkeys((row['artist'], *sorted(wanted_artists)))
    queries = dict.fromkeys(query for artist in names for query in
                            (f"{row['title']} {artist}", f'"{row["title"]}" {artist}'))
    base = _album_title(row['title'], row['artist'])
    if base and base != recording_matching.text_key(row['title']):
        for artist in names:
            queries.setdefault(f'{base} {artist}', None)

    def sort_candidates(items):
        return sorted(items, key=lambda c: (
            not c['confident'],
            not bool(wanted_artists & _album_artist(c['artist'])),
            -c['score'],
        ))

    def record_batch(batch):
        if not batch:
            return False
        batch_ranked = album_candidates(batch, row, limit=None)
        for candidate in batch_ranked:
            if candidate['browse_id'] not in scored or candidate['score'] > scored[candidate['browse_id']]['score']:
                scored[candidate['browse_id']] = candidate
        return any(candidate['confident'] for candidate in batch_ranked)

    for query in queries:
        try:
            options = {'ignore_spelling': True} if query.startswith('"') else {}
            found = retry(lambda: client.search(query, filter='albums', **options)) or []
        except Exception as exc:
            failures.append(exc)
            continue
        batch = [item for item in found if isinstance(item, dict) and item.get('browseId')]
        if record_batch(batch):
            return sort_candidates(scored.values())[:limit]
    discography = [item for item in _artist_discography_albums(client, row, retry=retry) if item.get('browseId')]
    if record_batch(discography):
        return sort_candidates(scored.values())[:limit]
    try:
        found = retry(lambda: client.search(f'"{row["title"]}"', filter='albums', ignore_spelling=True)) or []
    except Exception as exc:
        failures.append(exc)
    else:
        record_batch([item for item in found if isinstance(item, dict) and item.get('browseId')])
    if failures and not scored:
        raise failures[-1]
    return sort_candidates(scored.values())[:limit]


def resolve_album_evidence(client, source, candidates, evidence, *, albums=None, retry=with_retry):
    """Compose exact source identity and complete release-content comparison.

    An external album URL is an identity lookup, not a title-search waterfall.
    Without that relationship we retain the ordinary unresolved decision. A
    label such as Compilation or Selected by never licenses dropping versions
    or guessing which edition the listener saved.
    """
    url = _spotify_url(source.get('uri'), 'album')
    plausible = [candidate for candidate in candidates
                 if (candidate.get('confident')
                     or candidate['artist_score'] >= .9
                     or recording_matching.performer_comparison(
                         source, {'artist': candidate.get('artist', '')}, supported=True) == 'matched')
                 and (not source.get('year') or not candidate.get('year')
                      or str(source['year']) == str(candidate['year']))
                 and set(recording_matching.text_key(source['title']).split()) &
                     set(recording_matching.text_key(candidate['title']).split())]
    if not url or not plausible:
        return None
    linked = evidence.resolve_linked_releases(url)
    if linked.status == 'deferred':
        raise linked.error
    sources = []
    for reference in linked.value or ():
        result = evidence.resolve_release_contents(reference)
        if result.status == 'deferred':
            raise result.error
        tracks = release_tracks(result.value) if result.value else None
        if tracks is None:
            return None
        sources.append(tracks)
    if not sources or not all(release_matches(sources[0], tracks) for tracks in sources[1:]):
        return None
    albums = {} if albums is None else albums
    matches = []
    for candidate in plausible:
        browse = candidate['browse_id']
        if browse not in albums:
            albums[browse] = retry(lambda: client.get_album(browse))
        detail = albums[browse]
        tracks = detail.get('tracks') if isinstance(detail, dict) else None
        complete = tracks and detail.get('trackCount', len(tracks)) == len(tracks)
        described = [{**track, 'artists': track.get('artists') or detail.get('artists')}
                     for track in tracks or () if isinstance(track, dict)]
        if complete and release_matches(sources[0], described):
            matches.append(candidate)
    if matches:
        for candidate in candidates:
            candidate['confident'] = candidate in matches
        return matches[0]
    return None


def _resolve_album(client, row, *, evidence=None, albums=None, retry=with_retry, on_candidates=None):
    albums = {} if albums is None else albums
    # Count all qualifying releases before limiting the displayed near misses.
    candidates = find_album_candidates(client, row, limit=None, retry=retry)
    confident = [candidate for candidate in candidates if candidate["confident"]]
    shown = [candidate for index, candidate in enumerate(candidates) if index < 5 or candidate["confident"]]
    if on_candidates is not None:
        on_candidates(shown)
    if len(confident) > 1:
        # Regional releases can have different browse IDs for the same album.
        # Compare their complete tracklists before calling that a real tie.
        contents = []
        for candidate in confident:
            browse = candidate['browse_id']
            if browse not in albums:
                albums[browse] = retry(lambda: client.get_album(browse))
            detail = albums[browse]
            tracks = detail.get('tracks') if isinstance(detail, dict) else None
            if (not tracks or detail.get('trackCount', len(tracks)) != len(tracks)
                    or any(not isinstance(track, dict) for track in tracks)):
                break
            contents.append([{**track, 'artists': track.get('artists') or detail.get('artists')}
                             for track in tracks])
        if len(contents) == len(confident) and all(recording_matching.same_playlist(
                contents[0], tracks) for tracks in contents[1:]):
            return confident[0], shown
    if len(confident) != 1 and evidence is not None and candidates:
        supported = resolve_album_evidence(client, row, candidates, evidence, albums=albums, retry=retry)
        if supported is not None:
            return supported, candidates
    return confident[0] if len(confident) == 1 else None, shown


def _save_album(store, client, candidate, account_id, *, retry=with_retry):
    """Use the existing YouTube album-like operation and retain YouTube catalog metadata."""
    album = retry(lambda: client.get_album(candidate["browse_id"])) or {}
    if any(not track.get('title') or recording_matching.text_key(track['title']) in
           ('deleted video', 'private video') for track in album.get('tracks', ())):
        raise ValueError('Spotify album contents contain unidentified recordings')
    store.save_album(client, account_id, candidate['browse_id'], album,
                     saved=True, fallback=candidate)
