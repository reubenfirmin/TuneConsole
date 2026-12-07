"""Import playlists and saved albums from Spotify's Account Data export."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import zipfile
from collections import Counter, defaultdict
from yt_playlist.library.playlist_snapshot import http_status, validate_playlist
from yt_playlist.util.matching import fuzzy_ratio, identity_key, normalize, track_artist
from yt_playlist.util.retry import with_retry
from yt_playlist.util.thumbnails import best_thumb
from yt_playlist.util.recording_names import title_parts
from yt_playlist.repos.base import GENERATED_GROUP
from yt_playlist.core import recording_matching
from yt_playlist.core.recording_evidence import release_matches, release_tracks
from yt_playlist.controllers.recording_matching import RecordingMatcher

logger = logging.getLogger(__name__)


class SpotifyLibrary:
    """Import execution with explicit catalog, receipt and album-write ports."""
    def __init__(self, *, accounts, collection, playlists, settings, save_album, matcher,
                 source_metadata, retain_sources):
        self.accounts, self.collection = accounts, collection
        self.playlists, self.settings = playlists, settings
        self.save_album = save_album
        self._matcher_factory, self._matcher = matcher, None
        self.source_metadata, self.retain_sources = source_metadata, retain_sources

    def matcher(self):
        if self._matcher is None:
            self._matcher = self._matcher_factory()
        return self._matcher

    def prepare(self, parsed, client, account_id):
        return prepare_spotify_library(parsed, client, store=self, account_id=account_id)

    def run(self, raw, client, account_id, now, *, prepared=None):
        return import_spotify_library(self, raw, client, account_id, now, prepared=prepared)


class SpotifyLibraryFormatError(ValueError):
    """The file is not a Spotify Account Data library export."""


_ZIP_MAGIC = b"PK\x03\x04"
_MEMBER_CAP = 64 * 1024 * 1024
_TOTAL_CAP = 128 * 1024 * 1024
_PLAYLIST_STATE = "spotify_library_imported_playlists"
_ALBUM_STATE = "spotify_library_imported_albums"
SPOTIFY_REPORT_SCHEMA = 7

_ALBUM_EDITION_RE = re.compile(
    r"\s+(?:(?:\d+(?:st|nd|rd|th)\s+)?anniversary(?:\s+edition)?|"
    r"expanded(?:\s+edition)?|deluxe(?:\s+edition)?|special(?:\s+edition)?|"
    r"complete(?:\s+edition)?|(?:\d{4}\s+)?(?:(?:\d+(?:st|nd|rd|th)\s+)?anniversary\s+)?"
    r"remaster(?:ed)?(?:\s+\d{4})?|bonus(?:\s+edition)?)$",
    re.I,
)


def _json(raw, member):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise SpotifyLibraryFormatError(f"{member} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise SpotifyLibraryFormatError(f"{member} has an unexpected shape")
    return value


def _track(value):
    value = value or {}
    # Playlist files wrap the song in {"track": {...}}; YourLibrary uses flatter names.
    value = value.get("track") if isinstance(value.get("track"), dict) else value
    title = (value.get("trackName") or value.get("track") or value.get("name") or "").strip()
    artist = (value.get("artistName") or value.get("artist") or "").strip()
    album = (value.get("albumName") or value.get("album") or "").strip()
    uri = (value.get("trackUri") or value.get("uri") or "").strip()
    if not title or not artist:
        return None
    row = {"title": title, "artist": artist, "album": album, "uri": uri}
    if seconds := recording_matching.duration(value):
        row['duration_s'] = seconds
    return row


def load_spotify_library(raw) -> dict:
    """Parse Account Data into normalized playlists and saved albums without exposing profile data."""
    data = raw.encode() if isinstance(raw, str) else raw
    if not isinstance(data, (bytes, bytearray)) or not data.startswith(_ZIP_MAGIC):
        raise SpotifyLibraryFormatError("open the Spotify Account Data zip")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SpotifyLibraryFormatError("the zip could not be read") from exc
    members = [m for m in archive.infolist() if not m.is_dir() and m.filename.lower().endswith(".json")
               and (m.filename.rsplit("/", 1)[-1].lower().startswith("playlist")
                    or m.filename.rsplit("/", 1)[-1].lower().startswith("yourlibrary"))]
    if not members:
        raise SpotifyLibraryFormatError("no Spotify playlists or saved albums found")
    if any(m.file_size > _MEMBER_CAP for m in members) or sum(m.file_size for m in members) > _TOTAL_CAP:
        raise SpotifyLibraryFormatError("the Spotify library export is unreasonably large")

    playlists, albums = [], []
    total_bytes = 0
    try:
        with archive:
            for member in members:
                remaining = _TOTAL_CAP - total_bytes
                with archive.open(member) as stream:
                    raw_member = stream.read(min(_MEMBER_CAP, remaining) + 1)
                if len(raw_member) > _MEMBER_CAP or total_bytes + len(raw_member) > _TOTAL_CAP:
                    raise SpotifyLibraryFormatError("the Spotify library export is unreasonably large")
                total_bytes += len(raw_member)
                payload = _json(raw_member, member.filename)
                for p in payload.get("playlists") or []:
                    if not isinstance(p, dict) or not (p.get("name") or "").strip():
                        continue
                    tracks = []
                    for item in p.get("items") or []:
                        parsed = _track(item) if isinstance(item, dict) else None
                        if parsed:
                            tracks.append(parsed)
                    playlists.append({"name": p["name"].strip(), "description": p.get("description") or "",
                                      "tracks": tracks})
                for a in payload.get("albums") or []:
                    if not isinstance(a, dict):
                        continue
                    title = (a.get("album") or a.get("albumName") or a.get("name") or "").strip()
                    artist = (a.get("artist") or a.get("artistName") or "").strip()
                    uri = (a.get("uri") or a.get("albumUri") or "").strip()
                    if title and artist:
                        album = {"title": title, "artist": artist, "uri": uri}
                        year = str(a.get("releaseDate") or a.get("year") or "")[:4]
                        if len(year) == 4 and year.isdecimal():
                            album["year"] = year
                        albums.append(album)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        raise SpotifyLibraryFormatError("the zip could not be read") from exc
    return {"playlists": playlists, "albums": albums}


def _fingerprint(prefix, *parts):
    body = "\0".join(str(p) for p in parts)
    return prefix + ":" + hashlib.sha256(body.encode()).hexdigest()


def _spotify_url(uri, kind):
    """Convert a canonical export URI into an open.spotify.com URL; reject other URI shapes."""
    prefix = f"spotify:{kind}:"
    item_id = uri[len(prefix):] if isinstance(uri, str) and uri.startswith(prefix) else ""
    return f"https://open.spotify.com/{kind}/{item_id}" if item_id.isalnum() else None


def _load_state(store, key):
    try:
        value = json.loads(store.settings.get_setting(key) or "[]")
        return set(value) if isinstance(value, list) else set()
    except (TypeError, ValueError):
        return set()


def _save_state(store, key, values):
    store.settings.set_setting(key, json.dumps(sorted(values)))


def _song_key(title, artist):
    return recording_matching.title_key({'title': title}), tuple(sorted(recording_matching.artists({'artist': artist})))


def recording_match(results, row):
    return recording_matching.select(row, results, youtube=True)


def source_description(source, facts):
    """Add Spotify's current credits and duration without replacing an explicit version."""
    source = dict(source)
    if facts:
        source.update({key: facts[key] for key in ('duration_s', 'artists') if facts.get(key)})
        exported_version = title_parts(source)[1]
        current_version = title_parts(facts)[1]
        if (facts.get('title') and recording_matching.title_key({'title': exported_version})
                == recording_matching.title_key({'title': current_version})):
            source['provider_title'] = facts['title']
    return source


def playlist_fingerprint(playlist):
    """The export's ordered source occurrences identify one import receipt."""
    return _fingerprint('playlist', normalize(playlist['name']), *[
        row.get('uri') or str(_song_key(row['title'], row['artist'])) for row in playlist['tracks']])


def retained_recording(source, receipt, position, matcher):
    """Reuse a previously selected occurrence, without making another decision.

    The receipt is already scoped to this destination and exact ordered export.
    Its journalled slot is useful completed work even if a later lookup failed.
    A missing catalog source falls through to ordinary resolution; a video ID
    alone must not fabricate a recording description or artist attribution.
    """
    slots = receipt.get('source_video_ids') or []
    if position >= len(slots) or not (candidate := matcher.by_video.get(slots[position])):
        return None
    sources = (receipt.get('source') or {}).get('tracks') or []
    if position < len(sources):
        source = source_description(source, sources[position])
    decisions = receipt.get('decisions') or []
    comparisons = decisions[position].get('comparisons', []) if position < len(decisions) else []
    return {'source': source, 'status': 'matched', 'match': recording_matching.youtube_row(candidate),
            'comparisons': comparisons}


def prepare_spotify_library(parsed, client, *, store=None, account_id=None):
    """Resolve source recordings, reusing catalog facts before provider lookups."""
    cache = {}
    source_facts = {}
    matcher = store.matcher() if store is not None else RecordingMatcher(retry=with_retry)
    matcher.retry = with_retry
    receipts = _playlist_transfers(store, account_id)[1] if store is not None and account_id is not None else {}
    playlists = []
    for playlist in parsed["playlists"]:
        rows = []
        receipt = receipts.get(playlist_fingerprint(playlist)) or {}
        for position, source in enumerate(playlist["tracks"]):
            source = dict(source)
            retained = retained_recording(source, receipt, position, matcher)
            if retained is not None:
                rows.append(retained)
                continue
            uri = source.get('uri')
            if store is not None and uri and not recording_matching.duration(source):
                if uri not in source_facts:
                    try:
                        source_facts[uri] = store.source_metadata(uri)
                    except Exception:
                        logger.info('Spotify source description is temporarily unavailable')
                        source_facts[uri] = None
                source = source_description(source, source_facts[uri])
            key = recording_matching.description_key(source)
            if key not in cache:
                try:
                    cache[key] = matcher.youtube(source, client, enrich=False)
                except Exception:  # one unavailable lookup must not hide the other songs
                    logger.exception("Spotify playlist track lookup failed")
                    cache[key] = {"status": "lookup_failed", "match": None}
            rows.append({"source": source, **cache[key]})
        playlists.append({**playlist, 'tracks': [row['source'] for row in rows], "resolution": rows})
    enrich_playlist_matches(playlists, matcher, client)
    if store is not None and account_id is not None:
        store.retain_sources(account_id, [dict(row['source'], spotify_uri=row['source']['uri'])
            for playlist in playlists for row in playlist['resolution'] if row['source'].get('uri')])
    state = _album_state(store, account_id) if store is not None else (set(), set(), defaultdict(list))
    albums = []
    for source in parsed["albums"]:
        reason = _album_skip_reason(source, *state)
        resolution = {"status": "skipped", "reason": reason, "match": None, "candidates": []}
        if reason is None:
            try:
                match, candidates = _resolve_album(client, source, evidence=matcher.evidence,
                                                    albums=matcher.albums)
                ambiguous = sum(candidate["confident"] for candidate in candidates) > 1
                resolution = {"status": "matched" if match else "ambiguous" if ambiguous else "unmatched",
                              "match": match, "candidates": candidates}
            except Exception:
                logger.exception("Spotify saved-album lookup failed")
                resolution = {"status": "lookup_failed", "match": None, "candidates": []}
        albums.append({**source, "resolution": resolution})
    return {"playlists": playlists, "albums": albums}


def enrich_playlist_matches(playlists, matcher, client):
    """Compose the shared evidence pass for distinct unresolved source descriptions.

    Ordinary retrieval has already retained the candidate pools. This pass only
    acquires missing facts and reassesses them; repeated playlist occurrences
    share both the investigation and the decision without repeating searches.
    """
    unresolved = {recording_matching.description_key(row['source']): row['source']
        for playlist in playlists for row in playlist['resolution']
        if not row['match'] and recording_matching.description_key(row['source']) in matcher.pending}
    if not unresolved:
        return
    decisions = matcher.enrich_youtube(unresolved.values(), client)
    for playlist in playlists:
        for row in playlist['resolution']:
            key = recording_matching.description_key(row['source'])
            if not row['match'] and key in decisions:
                row.update(decisions[key])


def _resolve_album(client, row, *, evidence=None, albums=None):
    albums = {} if albums is None else albums
    # Count all qualifying releases before limiting the displayed near misses.
    candidates = find_album_candidates(client, row, limit=None)
    confident = [candidate for candidate in candidates if candidate["confident"]]
    shown = [candidate for index, candidate in enumerate(candidates) if index < 5 or candidate["confident"]]
    if len(confident) > 1:
        # Regional releases can have different browse IDs for the same album.
        # Compare their complete tracklists before calling that a real tie.
        contents = []
        for candidate in confident:
            browse = candidate['browse_id']
            if browse not in albums:
                albums[browse] = with_retry(lambda: client.get_album(browse))
            detail = albums[browse]
            tracks = detail.get('tracks') if isinstance(detail, dict) else None
            if (not tracks or detail.get('trackCount', len(tracks)) != len(tracks)
                    or any(not isinstance(track, dict) or recording_matching.duration(track) is None
                           for track in tracks)):
                break
            contents.append([{**track, 'artists': track.get('artists') or detail.get('artists')}
                             for track in tracks])
        if len(contents) == len(confident) and all(recording_matching.same_playlist(
                contents[0], tracks) for tracks in contents[1:]):
            return confident[0], shown
    if len(confident) != 1 and evidence is not None and candidates:
        supported = resolve_album_evidence(client, row, candidates, evidence, albums=albums)
        if supported is not None:
            return supported, candidates
    return confident[0] if len(confident) == 1 else None, shown


def resolve_album_evidence(client, source, candidates, evidence, *, albums=None):
    """Compose exact source identity and complete release-content comparison.

    An external album URL is an identity lookup, not a title-search waterfall.
    Without that relationship we retain the ordinary unresolved decision. A
    label such as Compilation or Selected by never licenses dropping versions
    or guessing which edition the listener saved.
    """
    url = _spotify_url(source.get('uri'), 'album')
    plausible = [candidate for candidate in candidates if candidate['artist_score'] >= .9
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
            albums[browse] = with_retry(lambda: client.get_album(browse))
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


def _album_title(title, artist=''):
    """Edition-insensitive title for catalog matching; the displayed title remains untouched."""
    parts = re.split(r'\s+[-–—]\s+', title, maxsplit=1)
    if len(parts) == 2 and recording_matching.text_key(parts[0]) in {
            recording_matching.text_key(artist), *_album_artist(artist)}:
        title = parts[1]
    value = recording_matching.text_key(re.sub(
        r'\s*[\[(](?:feat\.?|ft\.?|featuring)\s+[^)\]]+[)\]]', '', title, flags=re.I))
    while True:
        shorter = _ALBUM_EDITION_RE.sub("", value).strip()
        if shorter == value:
            return value
        value = shorter


def _album_artist(artist):
    return recording_matching.artists({'artist': artist})


def find_album_candidates(client, row, limit=5):
    """Try the supplied description, then quoted/credit alternatives as needed."""
    scored, failures = {}, []
    names = dict.fromkeys((row['artist'], *sorted(_album_artist(row['artist']))))
    queries = dict.fromkeys(query for artist in names for query in
                            (f"{row['title']} {artist}", f'"{row["title"]}" {artist}'))
    queries[f'"{row["title"]}"'] = None
    for query in queries:
        try:
            options = {'ignore_spelling': True} if query.startswith('"') else {}
            found = with_retry(lambda: client.search(query, filter='albums', **options)) or []
        except Exception as exc:
            failures.append(exc)
            continue
        batch = [item for item in found if isinstance(item, dict) and item.get('browseId')]
        if not batch:
            continue
        batch_ranked = album_candidates(batch, row, limit=None)
        for candidate in batch_ranked:
            scored[candidate['browse_id']] = candidate
        if any(candidate['confident'] for candidate in batch_ranked):
            return sorted(scored.values(), key=lambda candidate: -candidate['score'])[:limit]
    if failures:
        raise failures[-1]
    return sorted(scored.values(), key=lambda candidate: -candidate['score'])[:limit]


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


def _save_album(store, client, candidate, account_id):
    """Use the existing YouTube album-like operation and retain YouTube catalog metadata."""
    album = with_retry(lambda: client.get_album(candidate["browse_id"])) or {}
    if any(not track.get('title') or recording_matching.text_key(track['title']) in
           ('deleted video', 'private video') for track in album.get('tracks', ())):
        raise ValueError('Spotify album contents contain unidentified recordings')
    store.save_album(client, account_id, candidate['browse_id'], album,
                     saved=True, fallback=candidate)


def _playlist_transfers(store, account_id):
    key = f"{_PLAYLIST_STATE}:{account_id}"
    value = json.loads(store.settings.get_setting(key) or "{}")
    return key, value


def _transfer_playlist(store, client, account_id, playlist, fingerprint, now, prior_count):
    from yt_playlist.repos import workflow_settings
    def save():
        transfer[workflow_settings.TOKEN] = store.settings.save_spotify_transfer(account_id, fingerprint, transfer)

    transfer = store.settings.spotify_transfer_receipts(account_id).get(fingerprint)
    resumed = transfer is not None
    if transfer is None:
        transfer = {"complete": False, "updated_at": now, "last_run_added": 0}
    transfer['source'] = {'name': playlist['name'], 'tracks': playlist['tracks']}
    transfer['decisions'] = [{'status': row['status'],
        'video_id': row['match']['videoId'] if row.get('match') else None,
        'comparisons': row.get('comparisons', [])} for row in playlist['resolution']]
    save()

    # Source slots are occurrences, not a set of video IDs. The deterministic
    # local creation key survives a stop between the SQL commit and this receipt.
    positions = list(transfer.get("source_video_ids") or ())
    positions.extend([None] * (len(playlist["resolution"]) - len(positions)))
    selected = []
    newly_resolved = set()
    for index, row in enumerate(playlist["resolution"]):
        if row["match"] and positions[index] is None:
            positions[index] = row["match"]["videoId"]
            newly_resolved.add(index)
        if positions[index]:
            # A retry can find a different equivalent upload. Keep the source
            # already journalled for this occurrence instead of dropping its slot.
            match = row['match']
            if not match or match['videoId'] != positions[index]:
                previous = store.matcher().by_video.get(positions[index])
                match = recording_matching.youtube_row(previous) if previous else None
            if match:
                selected.append((index, match))
    if not selected:
        raise ValueError('Spotify playlist has no verified YouTube songs')
    creation_key = f'spotify:{account_id}:{fingerprint}'
    prior_remote = transfer.get('ytm_playlist_id')
    if not transfer.get('local_playlist_id') and not prior_remote and transfer.get('marker'):
        prior_remote = _find_import_creation(client, transfer['marker'])
    existing_id = None
    if not transfer.get('local_playlist_id') and prior_remote:
        existing_id = store.playlists.recover_provider_first_playlist(
            client, account_id, prior_remote, playlist['name'], now)
        # The old provider-first path published only confirmed songs. The
        # current source slots must all be considered for local completion.
        newly_resolved.update(slot for slot, _ in selected)
    existing_local = transfer.get('local_playlist_id') or existing_id
    prior_local_count = 0
    if existing_local:
        # Bring in destination edits before adding newly resolved source slots.
        # Once both sides have changed, the ordinary mirror cannot distinguish
        # imported songs from independent additions without this ordered read.
        store.playlists.reconcile_mirror(existing_local, {account_id: client}, observe_only=True)
        prior_state = store.playlists.repository.mirror_state(existing_local)
        if prior_state is not None:
            prior_local_count = len(store.playlists._mirror_projection(prior_state))
    local_id = store.playlists.save_import_selection(
        playlist['name'], selected, new_slots=newly_resolved,
        account_id=account_id, creation_key=creation_key, now=now, existing_id=existing_id,
        library_origin='spotify_import')
    had_remote = bool(transfer.get('ytm_playlist_id') or prior_remote)
    transfer.update(local_playlist_id=local_id, source_video_ids=positions,
                    complete=False, order_verified=False, last_run_added=0, updated_at=now)
    save()

    source_videos = {video for video in positions if video}
    outcome = store.playlists.reconcile_mirror(local_id, {account_id: client},
                                               movable_video_ids=source_videos)
    if outcome == 'imported':
        outcome = store.playlists.reconcile_mirror(local_id, {account_id: client},
                                                   movable_video_ids=source_videos)
    state = store.playlists.repository.mirror_state(local_id)
    baseline = json.loads(state['mirror_baseline']) if state['mirror_baseline'] else None
    remote_id = state['provider_playlist_id']
    if outcome == 'pending_create' and remote_id is not None:
        if not store.playlists.publish_membership(local_id, {account_id: client}):
            raise ValueError(f'Spotify playlist mirror is pending: {outcome}')
    elif outcome not in ('confirmed', 'pending_update') or remote_id is None:
        raise ValueError(f'Spotify playlist mirror is pending: {outcome}')
    if outcome == 'confirmed' and baseline is not None:
        added = max(0, len(baseline['items']) - prior_count) if prior_count is not None else 0
    else:
        projected_count = len(store.playlists._mirror_projection(state))
        if had_remote:
            added = max(0, projected_count - max(prior_local_count, prior_count or 0))
        else:
            added = max(0, projected_count - prior_count) if prior_count is not None else 0
    transfer['last_run_added'] = added
    transfer.update(complete=all(positions), order_verified=True, updated_at=now,
                    source={'name': playlist['name'], 'tracks': playlist['tracks']})
    transfer['ytm_playlist_id'] = remote_id
    save()
    return remote_id, added, resumed


def _find_import_creation(client, marker):
    """Resolve an ambiguous create by its durable marker; never replay the write."""
    playlists = client.get_library_playlists(limit=None)
    if not isinstance(playlists, list):
        raise ValueError("Couldn't read the library to recover the Spotify playlist")
    matches = set()
    for playlist in playlists:
        remote_id = playlist.get("playlistId")
        if not remote_id:
            raise ValueError("Incomplete library response while recovering the Spotify playlist")
        detail = client.get_playlist(remote_id, limit=None)
        if marker in (detail.get("description") or "").splitlines():
            matches.add(remote_id)
    if len(matches) != 1:
        raise ValueError("Spotify playlist creation is unconfirmed. Retry the import to locate "
                         "its recovery marker; no new playlist was created.")
    return matches.pop()


def import_spotify_library(store, raw, client, account_id, now, *, prepared=None) -> dict:
    """Create missing YTM playlists/save albums. Re-importing the same source is idempotent."""
    parsed = prepared if prepared is not None else prepare_spotify_library(
        load_spotify_library(raw), client, store=store, account_id=account_id)
    _, playlist_state = _playlist_transfers(store, account_id)
    album_state_key = f'{_ALBUM_STATE}:{account_id}'
    report = {"playlists_found": len(parsed["playlists"]), "playlists_imported": 0,
              "playlists_skipped": 0, "playlists_failed": 0, "tracks_imported": 0, "tracks_unmatched": 0,
              "albums_found": len(parsed["albums"]), "albums_imported": 0,
              "albums_skipped": 0, "albums_unmatched": 0,
              "details": {"playlists": [], "unmatched_tracks": [], "albums": []}}

    # Source fingerprints make retries safe even when some tracks could not be resolved. Also
    # compare exact title+contents against playlists that predate this importer, so an equivalent
    # YouTube Music playlist is not recreated merely because it has no Spotify import marker.
    comparisons = {}
    matcher = store.matcher()
    for row in store.playlists.repository.import_comparison_rows(account_id):
        title, songs = comparisons.setdefault(row['playlist_id'], (normalize(row['playlist_title']), []))
        if row['recording_id'] is not None:
            songs.append(row)

    for playlist in parsed["playlists"]:
        fingerprint = playlist_fingerprint(playlist)
        source_name = normalize(playlist['name'])
        transfer = playlist_state.get(fingerprint)
        if (transfer and transfer["complete"] and transfer.get("order_verified")
                and len(transfer.get('source_video_ids') or ()) == len(playlist['tracks'])
                and all(transfer.get('source_video_ids') or ())):
            report["playlists_skipped"] += 1
            report["details"]["playlists"].append({
                "name": playlist["name"], "status": "skipped", "reason": "previously_imported",
                "tracks_found": len(playlist["tracks"]), "tracks_added": 0,
                "tracks_unmatched": 0})
            continue
        try:
            identical = transfer is None and any(title == source_name
                and matcher.same_playlist(playlist['tracks'], songs)
                for title, songs in comparisons.values())
        except Exception:
            # Incomplete equivalence evidence must not create a duplicate.
            # A retry repeats the read, never an uncertain playlist write.
            logger.exception('Spotify playlist comparison is temporarily unavailable')
            report['playlists_failed'] += 1
            report['details']['playlists'].append({
                'name': playlist['name'], 'status': 'failed', 'reason': 'lookup_failed',
                'tracks_found': len(playlist['tracks']), 'tracks_added': 0,
                'tracks_unmatched': 0})
            continue
        if identical:
            report["playlists_skipped"] += 1
            report["details"]["playlists"].append({
                "name": playlist["name"], "status": "skipped", "reason": "already_exists",
                "tracks_found": len(playlist["tracks"]), "tracks_added": 0,
                "tracks_unmatched": 0})
            continue
        if not playlist["tracks"]:
            report["playlists_skipped"] += 1
            report["details"]["playlists"].append({
                "name": playlist["name"], "status": "skipped", "reason": "empty",
                "tracks_found": 0, "tracks_added": 0, "tracks_unmatched": 0})
            continue
        resolved = []
        unmatched = []
        for row in playlist["resolution"]:
            source, match = row["source"], row["match"]
            if match:
                resolved.append((source, match))
            else:
                report["tracks_unmatched"] += 1
                detail = {"title": source["title"], "artist": source["artist"],
                          "album": source["album"], "playlist": playlist["name"],
                          "spotify_url": _spotify_url(source["uri"], "track"),
                          "reason": row["status"]}
                unmatched.append(detail)
                report["details"]["unmatched_tracks"].append(detail)
        lookup_failed = any(row["status"] == "lookup_failed" for row in playlist["resolution"])
        if not resolved:
            if lookup_failed:
                report["playlists_failed"] += 1
                report["details"]["playlists"].append({
                    "name": playlist["name"], "status": "failed", "reason": "lookup_failed",
                    "tracks_found": len(playlist["tracks"]), "tracks_added": 0,
                    "tracks_unmatched": len(unmatched)})
                continue
            report["playlists_skipped"] += 1
            report["details"]["playlists"].append({
                "name": playlist["name"], "status": "skipped", "reason": "no_tracks_matched",
                "tracks_found": len(playlist["tracks"]), "tracks_added": 0,
                "tracks_unmatched": len(unmatched)})
            continue
        previous = playlist_state.get(fingerprint) or {}
        prior_count = 0
        remote = previous.get('ytm_playlist_id')
        if previous.get('local_playlist_id'):
            mirror = store.playlists.repository.mirror_state(previous['local_playlist_id'])
            remote = mirror['provider_playlist_id'] if mirror else remote
        if remote:
            try:
                prior_detail = validate_playlist(with_retry(lambda: client.get_playlist(remote, limit=None)))
                prior_count = sum(bool(item.get('videoId')) for item in prior_detail['tracks'])
            except Exception:
                # Without an initial read, a later read cannot establish how
                # many songs this invocation added to an existing remote copy.
                prior_count = None
        try:
            new_id, added, resumed = _transfer_playlist(
                store, client, account_id, playlist, fingerprint, now, prior_count)
        except Exception:
            logger.exception("Spotify playlist transfer failed")
            _, current = _playlist_transfers(store, account_id)
            failed = {"name": playlist["name"], "status": "failed", "reason": "transfer_failed",
                      "tracks_found": len(playlist["tracks"]), "tracks_added": 0,
                      "tracks_unmatched": len(unmatched)}
            receipt = current.get(fingerprint) or {}
            confirmed = Counter()
            if receipt:
                remote = receipt.get('ytm_playlist_id')
                if receipt.get('local_playlist_id'):
                    mirror = store.playlists.repository.mirror_state(receipt['local_playlist_id'])
                    remote = mirror['provider_playlist_id'] if mirror else remote
                if remote:
                    failed['ytm_playlist_id'] = remote
                    try:
                        detail = validate_playlist(with_retry(lambda: client.get_playlist(remote, limit=None)))
                        confirmed.update(item['videoId'] for item in detail['tracks'] if item.get('videoId'))
                    except Exception:
                        logger.info('Spotify partial transfer could not be confirmed')
                failed["tracks_added"] = max(0, sum(confirmed.values()) - prior_count) if prior_count is not None else 0
                report["tracks_imported"] += failed["tracks_added"]
            # A confirmed partial write is useful work. Exclude its occurrences
            # from the failure download; unknown writes remain unfinished.
            slots = receipt.get('source_video_ids') or []
            for index, row in enumerate(playlist['resolution']):
                source, match = row['source'], row['match']
                if not match:
                    continue
                video = slots[index] if index < len(slots) and slots[index] else match['videoId']
                if confirmed[video]:
                    confirmed[video] -= 1
                    continue
                failed['tracks_unmatched'] += 1
                report['tracks_unmatched'] += 1
                report['details']['unmatched_tracks'].append({
                    'title': source['title'], 'artist': source['artist'], 'album': source.get('album', ''),
                    'playlist': playlist['name'], 'spotify_url': _spotify_url(source.get('uri'), 'track'),
                    'reason': 'transfer_failed'})
            report["details"]["playlists"].append(failed)
            report["playlists_failed"] += 1
            continue
        if lookup_failed:
            report["playlists_failed"] += 1
        else:
            report["playlists_imported"] += 1
        report["tracks_imported"] += added
        report["details"]["playlists"].append({
            "name": playlist["name"], "status": "partial" if unmatched else "imported",
            "reason": "lookup_failed" if lookup_failed else 'unresolved_tracks' if unmatched else ("resumed" if resumed else "created"),
            "tracks_found": len(playlist["tracks"]), "tracks_added": added,
            "tracks_unmatched": len(unmatched), "ytm_playlist_id": new_id})
        _, playlist_state = _playlist_transfers(store, account_id)
        if not unmatched:
            comparisons[('import', fingerprint)] = (source_name, playlist['tracks'])

    album_state, saved, saved_editions = _album_state(store, account_id)
    unsaved_markers = 0
    try:
        for source in parsed["albums"]:
            source_detail = {"title": source["title"], "artist": source["artist"],
                             "source_uri": source["uri"],
                             "spotify_url": _spotify_url(source["uri"], "album")}
            resolution = source["resolution"]
            if resolution.get("status") == "skipped":
                reason = resolution.get("reason")
            else:
                edition_key = (_album_title(source["title"], source['artist']), _album_artist(source["artist"]))
                fingerprint = _album_fingerprint(source)
                reason = _album_skip_reason(source, album_state, saved, saved_editions,
                                            fingerprint=fingerprint, edition_key=edition_key)
            if reason:
                report["albums_skipped"] += 1
                report["details"]["albums"].append({
                    **source_detail, "status": "skipped",
                    "reason": reason})
                continue
            match, candidates = resolution["match"], resolution["candidates"]
            if not match:
                report["albums_unmatched"] += 1
                report["details"]["albums"].append({
                    **source_detail, "status": "unmatched", "candidates": candidates,
                    "reason": {"ambiguous": "ambiguous", "lookup_failed": "lookup_or_save_failed"}.get(
                        resolution["status"], "no_confident_match")})
                continue
            try:
                _save_album(store, client, match, account_id)
            except Exception:  # an optional album must not hide completed playlist results
                logger.exception("Spotify saved-album transfer failed")
                report["albums_unmatched"] += 1
                report["details"]["albums"].append({
                    **source_detail, "status": "unmatched", "reason": "lookup_or_save_failed",
                    "candidates": candidates})
                continue
            key = (recording_matching.text_key(source["title"]), recording_matching.text_key(source["artist"]))
            saved.add(key)
            saved_editions[edition_key[0]].append(edition_key[1])
            album_state.add(fingerprint)
            unsaved_markers += 1
            if unsaved_markers >= 25:
                _save_state(store, album_state_key, album_state)
                unsaved_markers = 0
            report["albums_imported"] += 1
            report["details"]["albums"].append({
                **source_detail, "status": "imported",
                "reason": "saved", "browse_id": match["browse_id"]})
    finally:
        if unsaved_markers:
            _save_state(store, album_state_key, album_state)
    return report
