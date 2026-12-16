"""Import playlists and saved albums from Spotify's Account Data export."""
from __future__ import annotations

from collections import Counter, defaultdict
import logging

from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.controllers.spotify_library_albums import (
    _album_artist,
    _album_fingerprint,
    _album_skip_reason,
    _album_state,
    _album_title,
    _resolve_album,
    _save_album,
)
from yt_playlist.controllers.spotify_library_parse import (
    _ALBUM_STATE,
    _playlist_transfers,
    _save_state,
    _spotify_url,
    load_spotify_library,
    playlist_fingerprint,
    retained_recording,
    source_description,
)
from yt_playlist.controllers.youtube.playlist_snapshot import validate_playlist
from yt_playlist.core import recording_matching
from yt_playlist.util.matching import normalize
from yt_playlist.util.retry import with_retry

logger = logging.getLogger(__name__)


class SpotifyLibrary:
    """Import execution with explicit catalog, receipt and album-write ports."""
    def __init__(self, *, accounts, collection, playlists, youtube, settings, save_album, matcher,
                 source_metadata, retain_sources):
        self.accounts, self.collection = accounts, collection
        self.playlists, self.settings = playlists, settings
        self.youtube = youtube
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
            metadata_failed = False
            if store is not None and uri and not recording_matching.duration(source):
                if uri not in source_facts:
                    try:
                        facts = store.source_metadata(uri)
                        source_facts[uri] = facts
                    except Exception:
                        logger.info('Spotify source description is temporarily unavailable')
                        metadata_failed = True
                        facts = None
                else:
                    facts = source_facts[uri]
                source = source_description(source, facts)
            key = (recording_matching.description_key(source), metadata_failed)
            if key not in cache:
                try:
                    result = matcher.youtube(source, client, enrich=False)
                except Exception:  # one unavailable lookup must not hide the other songs
                    logger.exception("Spotify playlist track lookup failed")
                    result = {"status": "lookup_failed", "match": None}
                if metadata_failed and not result.get('match') and result.get('status') in ('unmatched', 'unavailable'):
                    result = {**result, 'status': 'lookup_failed'}
                cache[key] = result
            row = {"source": source, **cache[key]}
            if metadata_failed and not row.get('match'):
                row['metadata_failed'] = True
            rows.append(row)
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
            captured_candidates = []
            try:
                match, candidates = _resolve_album(client, source, evidence=matcher.evidence,
                                                    albums=matcher.albums, retry=with_retry,
                                                    on_candidates=captured_candidates.append)
                ambiguous = sum(candidate["confident"] for candidate in candidates) > 1
                resolution = {"status": "matched" if match else "ambiguous" if ambiguous else "unmatched",
                              "match": match, "candidates": candidates}
            except Exception:
                logger.exception("Spotify saved-album lookup failed")
                resolution = {"status": "lookup_failed", "match": None,
                              "candidates": captured_candidates[-1] if captured_candidates else []}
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
                decision = decisions[key]
                if row.get('metadata_failed') and not decision.get('match') and decision.get('status') in ('unmatched', 'unavailable'):
                    decision = {**decision, 'status': 'lookup_failed'}
                row.update(decision)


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
    existing_local = transfer.get('local_playlist_id')
    if existing_local and store.playlists.device_playlist(existing_local) is None:
        # The previously imported local playlist was deleted. Clear the local
        # reference and source slots so a fresh local playlist can be linked.
        for field in ('local_playlist_id', 'source_video_ids'):
            transfer.pop(field, None)
        transfer.update(complete=False, order_verified=False)
        existing_local = None
        positions = [row['match']['videoId'] if row.get('match') else None for row in playlist['resolution']]
        selected = [(index, row['match']) for index, row in enumerate(playlist['resolution']) if row.get('match')]
        newly_resolved = {slot for slot, _ in selected}
        if not selected:
            raise ValueError('Spotify playlist has no verified YouTube songs')
    prior_remote = transfer.get('ytm_playlist_id')
    if not existing_local and not prior_remote and transfer.get('marker'):
        prior_remote = _find_import_creation(client, transfer['marker'])
    existing_id = None
    if not existing_local and prior_remote:
        existing_id = store.youtube.recover_provider_first_playlist(
            client, account_id, prior_remote, playlist['name'], now)
        # The old provider-first path published only confirmed songs. The
        # current source slots must all be considered for local completion.
        newly_resolved.update(slot for slot, _ in selected)
        existing_local = existing_id
    prior_local_count = 0
    if existing_local:
        # Bring in destination edits before adding newly resolved source slots.
        # Once both sides have changed, the ordinary mirror cannot distinguish
        # imported songs from independent additions without this ordered read.
        store.youtube.reconcile_mirror(existing_local, {account_id: client}, observe_only=True)
        prior_state = store.youtube.mirror_state(existing_local)
        if prior_state is not None:
            prior_local_count = len(store.youtube.projection(prior_state))
    local_id = store.playlists.save_import_selection(
        playlist['name'], selected, new_slots=newly_resolved,
        account_id=account_id, creation_key=creation_key, now=now, existing_id=existing_local,
        library_origin='spotify_import')
    had_remote = bool(transfer.get('ytm_playlist_id') or prior_remote)
    transfer.update(local_playlist_id=local_id, source_video_ids=positions,
                    complete=False, order_verified=False, last_run_added=0, updated_at=now)
    save()

    source_videos = {video for video in positions if video}
    outcome = store.youtube.reconcile_mirror(local_id, {account_id: client},
                                               movable_video_ids=source_videos)
    if outcome == 'imported':
        outcome = store.youtube.reconcile_mirror(local_id, {account_id: client},
                                                   movable_video_ids=source_videos)
    state = store.youtube.mirror_state(local_id)
    baseline = state['mirror_baseline']
    remote_id = state['provider_playlist_id']
    if outcome == 'pending_create' and remote_id is not None:
        if not store.youtube.publish_membership(local_id, {account_id: client}):
            raise ValueError(f'Spotify playlist mirror is pending: {outcome}')
    elif outcome not in ('confirmed', 'pending_update') or remote_id is None:
        raise ValueError(f'Spotify playlist mirror is pending: {outcome}')
    if outcome == 'confirmed' and baseline is not None:
        added = max(0, len(baseline['items']) - prior_count) if prior_count is not None else 0
    else:
        projected_count = len(store.youtube.projection(state))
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


def _playlist_outcome(name, status, reason, tracks_found, *, tracks_added=0, tracks_unmatched=0, ytm_playlist_id=None):
    row = {
        "name": name, "status": status, "reason": reason,
        "tracks_found": tracks_found, "tracks_added": tracks_added, "tracks_unmatched": tracks_unmatched,
    }
    if ytm_playlist_id is not None:
        row["ytm_playlist_id"] = ytm_playlist_id
    return row


def _build_existing_comparisons(store, account_id):
    comparisons = {}
    for row in store.playlists.repository.import_comparison_rows(account_id):
        title, songs = comparisons.setdefault(row['playlist_id'], (normalize(row['playlist_title']), []))
        if row['recording_id'] is not None:
            songs.append(row)
    return comparisons


def _collect_playlist_resolution(playlist, report):
    resolved, unmatched = [], []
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
    return resolved, unmatched


def _prior_playlist_count(store, client, previous):
    remote = previous.get('ytm_playlist_id')
    if previous.get('local_playlist_id'):
        if store.playlists.device_playlist(previous['local_playlist_id']) is None:
            return 0
        mirror = store.youtube.mirror_state(previous['local_playlist_id'])
        remote = mirror['provider_playlist_id'] if mirror else remote
    if not remote:
        return 0
    try:
        prior_detail = validate_playlist(with_retry(lambda: client.get_playlist(remote, limit=None)))
        return sum(bool(item.get('videoId')) for item in prior_detail['tracks'])
    except Exception:
        # Without an initial read, a later read cannot establish how
        # many songs this invocation added to an existing remote copy.
        return None


def _record_failed_transfer(store, client, account_id, playlist, fingerprint, prior_count, unmatched, report):
    _, current = _playlist_transfers(store, account_id)
    failed = _playlist_outcome(playlist["name"], "failed", "transfer_failed",
                               len(playlist["tracks"]), tracks_unmatched=len(unmatched))
    receipt = current.get(fingerprint) or {}
    confirmed = Counter()
    if receipt:
        active_local = (receipt.get('local_playlist_id')
                        and store.playlists.device_playlist(receipt['local_playlist_id']) is not None)
        remote = None if (receipt.get('local_playlist_id') and not active_local) else receipt.get('ytm_playlist_id')
        if active_local:
            mirror = store.youtube.mirror_state(receipt['local_playlist_id'])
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
    expected = []
    for index, row in enumerate(playlist['resolution']):
        source, match = row['source'], row['match']
        video = slots[index] if index < len(slots) and slots[index] else (match['videoId'] if match else None)
        if video:
            expected.append(video)
        if not match:
            continue
        if confirmed[video]:
            confirmed[video] -= 1
            continue
        failed['tracks_unmatched'] += 1
        report['tracks_unmatched'] += 1
        report['details']['unmatched_tracks'].append({
            'title': source['title'], 'artist': source['artist'], 'album': source.get('album', ''),
            'playlist': playlist['name'], 'spotify_url': _spotify_url(source.get('uri'), 'track'),
            'reason': 'transfer_failed'})
    if expected:
        failed['expected_video_ids'] = expected
    report["details"]["playlists"].append(failed)
    report["playlists_failed"] += 1


def _import_playlists(store, client, account_id, playlists, now, report):
    _, playlist_state = _playlist_transfers(store, account_id)
    # Source fingerprints make retries safe even when some tracks could not be resolved. Also
    # compare exact title+contents against playlists that predate this importer, so an equivalent
    # YouTube Music playlist is not recreated merely because it has no Spotify import marker.
    comparisons = _build_existing_comparisons(store, account_id)
    matcher = store.matcher()

    for playlist in playlists:
        fingerprint = playlist_fingerprint(playlist)
        source_name = normalize(playlist['name'])
        transfer = playlist_state.get(fingerprint)
        track_count = len(playlist["tracks"])
        deleted_local = (
            transfer is not None
            and transfer.get('local_playlist_id') is not None
            and store.playlists.device_playlist(transfer['local_playlist_id']) is None
        )
        if (transfer and not deleted_local and transfer["complete"] and transfer.get("order_verified")
                and len(transfer.get('source_video_ids') or ()) == track_count
                and all(transfer.get('source_video_ids') or ())):
            report["playlists_skipped"] += 1
            report["details"]["playlists"].append(
                _playlist_outcome(playlist["name"], "skipped", "previously_imported", track_count))
            continue
        try:
            identical = (transfer is None or deleted_local) and any(title == source_name
                and matcher.same_playlist(playlist['tracks'], songs)
                for title, songs in comparisons.values())
        except Exception:
            # Incomplete equivalence evidence must not create a duplicate.
            # A retry repeats the read, never an uncertain playlist write.
            logger.exception('Spotify playlist comparison is temporarily unavailable')
            report['playlists_failed'] += 1
            report['details']['playlists'].append(
                _playlist_outcome(playlist['name'], 'failed', 'lookup_failed', track_count))
            continue
        if identical:
            report["playlists_skipped"] += 1
            report["details"]["playlists"].append(
                _playlist_outcome(playlist["name"], "skipped", "already_exists", track_count))
            continue
        if not track_count:
            report["playlists_skipped"] += 1
            report["details"]["playlists"].append(_playlist_outcome(playlist["name"], "skipped", "empty", 0))
            continue
        resolved, unmatched = _collect_playlist_resolution(playlist, report)
        lookup_failed = any(row["status"] == "lookup_failed" for row in playlist["resolution"])
        if not resolved:
            if lookup_failed:
                report["playlists_failed"] += 1
                report["details"]["playlists"].append(_playlist_outcome(
                    playlist["name"], "failed", "lookup_failed", track_count, tracks_unmatched=len(unmatched)))
            else:
                report["playlists_skipped"] += 1
                report["details"]["playlists"].append(_playlist_outcome(
                    playlist["name"], "skipped", "no_tracks_matched", track_count, tracks_unmatched=len(unmatched)))
            continue
        prior_count = _prior_playlist_count(store, client, playlist_state.get(fingerprint) or {})
        try:
            new_id, added, resumed = _transfer_playlist(
                store, client, account_id, playlist, fingerprint, now, prior_count)
        except Exception:
            logger.exception("Spotify playlist transfer failed")
            _record_failed_transfer(store, client, account_id, playlist, fingerprint, prior_count, unmatched, report)
            continue
        if lookup_failed:
            report["playlists_failed"] += 1
        else:
            report["playlists_imported"] += 1
        report["tracks_imported"] += added
        report["details"]["playlists"].append(_playlist_outcome(
            playlist["name"], "partial" if unmatched else "imported",
            "lookup_failed" if lookup_failed else 'unresolved_tracks' if unmatched else ("resumed" if resumed else "created"),
            track_count, tracks_added=added, tracks_unmatched=len(unmatched), ytm_playlist_id=new_id))
        _, playlist_state = _playlist_transfers(store, account_id)
        if not unmatched:
            comparisons[('import', fingerprint)] = (source_name, playlist['tracks'])


def _import_albums(store, client, account_id, albums, report):
    album_state_key = f'{_ALBUM_STATE}:{account_id}'
    album_state, saved, saved_editions = _album_state(store, account_id)
    unsaved_markers = 0
    try:
        for source in albums:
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
                report["details"]["albums"].append({**source_detail, "status": "skipped", "reason": reason})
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
                _save_album(store, client, match, account_id, retry=with_retry)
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


def import_spotify_library(store, raw, client, account_id, now, *, prepared=None) -> dict:
    """Create missing YTM playlists/save albums. Re-importing the same source is idempotent."""
    parsed = prepared if prepared is not None else prepare_spotify_library(
        load_spotify_library(raw), client, store=store, account_id=account_id)
    report = {"playlists_found": len(parsed["playlists"]), "playlists_imported": 0,
              "playlists_skipped": 0, "playlists_failed": 0, "tracks_imported": 0, "tracks_unmatched": 0,
              "albums_found": len(parsed["albums"]), "albums_imported": 0,
              "albums_skipped": 0, "albums_unmatched": 0,
              "details": {"playlists": [], "unmatched_tracks": [], "albums": []}}
    _import_playlists(store, client, account_id, parsed["playlists"], now, report)
    _import_albums(store, client, account_id, parsed["albums"], report)
    return report
