"""Import playlists and saved albums from Spotify's Account Data export."""
from __future__ import annotations

from collections import Counter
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
from yt_playlist.core import recording_matching
from yt_playlist.core.work_budget import WorkClosing, check_stopping
from yt_playlist.repos import workflow_settings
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

    def prepare(self, parsed, client, account_id, *, progress=None):
        return prepare_spotify_library(parsed, client, store=self, account_id=account_id, progress=progress)

    def run(self, raw, client, account_id, now, *, prepared=None, progress=None):
        return import_spotify_library(self, raw, client, account_id, now, prepared=prepared, progress=progress)


def prepare_spotify_library(parsed, client, *, store=None, account_id=None, progress=None):
    """Resolve source recordings, reusing catalog facts before provider lookups."""
    cache = {}
    source_facts = {}
    matcher = store.matcher() if store is not None else RecordingMatcher(retry=with_retry)
    matcher.retry = with_retry
    receipts = _playlist_transfers(store, account_id)[1] if store is not None and account_id is not None else {}
    playlists = []
    count = sum(len(p['tracks']) for p in parsed['playlists'])
    index = 0
    for playlist in parsed["playlists"]:
        rows = []
        receipt = receipts.get(playlist_fingerprint(playlist)) or {}
        for position, source in enumerate(playlist["tracks"]):
            check_stopping()
            index += 1
            if progress:
                progress.update('Matching tracks', index, count)
            source = dict(source)
            retained = retained_recording(source, receipt, position, matcher)
            if retained is not None:
                rows.append(retained)
                continue
            uri = source.get('uri')
            previous = progress.matches.get(uri) if progress and uri else None
            if previous and all(previous['source'].get(field) == source.get(field)
                                for field in ('title', 'artist', 'album')):
                rows.append(previous.copy())
                continue
            metadata_failed = False
            if store is not None and uri and not recording_matching.duration(source):
                if uri not in source_facts:
                    try:
                        facts = store.source_metadata(uri)
                        source_facts[uri] = facts
                    except WorkClosing:
                        raise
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
                    result = matcher.youtube(source, client, enrich=False, spelling=True)
                except WorkClosing:
                    raise
                except Exception as exc:
                    logger.warning("Spotify playlist track lookup deferred: %s", exc)
                    result = {"status": "lookup_failed", "match": None}
                if metadata_failed and not result.get('match') and result.get('status') in ('unmatched', 'unavailable'):
                    result = {**result, 'status': 'lookup_failed'}
                cache[key] = result
            row = {"source": source, **cache[key]}
            if metadata_failed and not row.get('match'):
                row['metadata_failed'] = True
            rows.append(row)
            if progress and uri and row.get('match'):
                progress.remember(row)
        playlists.append({**playlist, 'tracks': [row['source'] for row in rows], "resolution": rows})
    if progress and matcher.pending:
        progress.publish('Checking recording credits', progress)
    enrich_playlist_matches(playlists, matcher, client)
    if progress:
        for playlist in playlists:
            for row in playlist['resolution']:
                if row['source'].get('uri') and row.get('match'):
                    progress.remember(row)
    if store is not None and account_id is not None:
        store.retain_sources(account_id, [dict(row['source'], spotify_uri=row['source']['uri'])
            for playlist in playlists for row in playlist['resolution'] if row['source'].get('uri')])
    state = _album_state(store, account_id) if store is not None else (set(), {})
    if progress:
        progress.recognize_saved_albums(lambda source: _album_skip_reason(source, *state))
    albums = []
    for index, source in enumerate(parsed["albums"], 1):
        check_stopping()
        if progress:
            progress.update('Matching albums', index, len(parsed['albums']))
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
            except WorkClosing:
                raise
            except Exception as exc:
                logger.warning("Spotify saved-album lookup deferred: %s", exc)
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
    decisions = matcher.enrich_youtube(unresolved.values(), client, spelling=True)
    for playlist in playlists:
        for row in playlist['resolution']:
            key = recording_matching.description_key(row['source'])
            if not row['match'] and key in decisions:
                decision = decisions[key]
                if row.get('metadata_failed') and not decision.get('match') and decision.get('status') in ('unmatched', 'unavailable'):
                    decision = {**decision, 'status': 'lookup_failed'}
                row.update(decision)


def _save_receipt(store, account_id, fingerprint, transfer):
    transfer[workflow_settings.TOKEN] = store.settings.save_spotify_transfer(
        account_id, fingerprint, transfer)


def _save_spotify_playlist(store, account_id, playlist, fingerprint, now, receipts):
    """The local playlist is the import result. Only the playlist mirror publishes it."""
    transfer = receipts.get(fingerprint)
    resumed = transfer is not None
    if transfer is None:
        transfer = {"complete": False, "updated_at": now, "last_run_added": 0}
    transfer['source'] = {'name': playlist['name'], 'tracks': playlist['tracks']}
    transfer['decisions'] = [{'status': row['status'],
        'video_id': row['match']['videoId'] if row.get('match') else None,
        'comparisons': row.get('comparisons', [])} for row in playlist['resolution']]
    _save_receipt(store, account_id, fingerprint, transfer)
    receipts[fingerprint] = transfer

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
        for field in ('local_playlist_id', 'source_video_ids', 'pending_slots'):
            transfer.pop(field, None)
        transfer.update(complete=False, order_verified=False)
        existing_local = None
        positions = [row['match']['videoId'] if row.get('match') else None for row in playlist['resolution']]
        selected = [(index, row['match']) for index, row in enumerate(playlist['resolution']) if row.get('match')]
        newly_resolved = {slot for slot, _ in selected}
        if not selected:
            raise ValueError('Spotify playlist has no verified YouTube songs')
    prior_remote = transfer.get('ytm_playlist_id')
    attempt = None
    if not existing_local and (prior_remote or transfer.get('marker')):
        # An interrupted provider-first import may already have a local snapshot.
        # Otherwise give the existing mirror job its destination at local creation.
        previous = store.playlists.get_playlist_for_account(account_id, prior_remote) if prior_remote else None
        if previous:
            existing_local = previous.id
        else:
            attempt = {'kind': 'create', 'prior_remote': prior_remote, 'title': playlist['name'],
                       'marker': transfer.get('marker') or creation_key, 'started_at': now}
        newly_resolved.update(slot for slot, _ in selected)
    previous_ids = set()
    if existing_local:
        # A prior interrupted local save can already have written the slot
        # reference, before its receipt was published. Only unclaimed entries
        # that we adopt from the destination predate the import.
        previous_ids = {entry['id'] for entry in store.playlists.device_playlist(existing_local)['entries']
                        if not entry['recording_reference']}
    local_id = store.playlists.save_import_selection(
        playlist['name'], selected, new_slots=newly_resolved,
        account_id=account_id, creation_key=creation_key, now=now, existing_id=existing_local,
        library_origin='spotify_import', mirror_attempt=attempt)
    # A destination edit or recovered prefix can already supply an occurrence.
    # Count only the local entries inserted for this export, including repeats.
    if previous_ids:
        adopted = {entry['recording_reference'] for entry in store.playlists.device_playlist(local_id)['entries']
                   if entry['id'] in previous_ids}
        newly_resolved = {slot for slot in newly_resolved if f'{creation_key}:{slot}' not in adopted}
    # Interrupted imports used to leave locally saved slots pending until
    # YouTube acknowledged them. Credit those occurrences once on resume.
    newly_resolved.update(transfer.pop('pending_slots', ()))
    transfer.update(local_playlist_id=local_id, source_video_ids=positions,
                    complete=all(positions), order_verified=True,
                    last_run_added=len(newly_resolved), updated_at=now)
    _save_receipt(store, account_id, fingerprint, transfer)
    return transfer, resumed


def _playlist_outcome(name, status, reason, tracks_found, *, tracks_added=0, tracks_unmatched=0):
    return {
        "name": name, "status": status, "reason": reason,
        "tracks_found": tracks_found, "tracks_added": tracks_added, "tracks_unmatched": tracks_unmatched,
    }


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


def _record_failed_transfer(playlist, receipt, failed, report):
    saved = (receipt.get('source_video_ids') or []) if receipt.get('local_playlist_id') else []
    report['playlists_failed'] += 1
    for slot, row in enumerate(playlist['resolution']):
        if not row['match'] or (slot < len(saved) and saved[slot]):
            continue
        source = row['source']
        report['details']['unmatched_tracks'].append({
            'title': source['title'], 'artist': source['artist'], 'album': source.get('album', ''),
            'playlist': playlist['name'], 'spotify_url': _spotify_url(source.get('uri'), 'track'),
            'reason': 'transfer_failed'})
        failed['tracks_unmatched'] += 1
        report['tracks_unmatched'] += 1


def _import_playlists(store, account_id, playlists, now, report, progress):
    if not playlists:
        return
    if progress:
        progress.publish('Transferring playlists', progress)
    fingerprints = [playlist_fingerprint(playlist) for playlist in playlists]
    with store.youtube.saving_import_batch({f'spotify:{account_id}:{key}' for key in fingerprints}):
        _save_spotify_playlists(store, account_id, playlists, fingerprints, now, report, progress)
        if progress:
            progress.checkpoint()


def _save_spotify_playlists(store, account_id, playlists, fingerprints, now, report, progress):
    saved = set()
    playlist_state = store.settings.spotify_transfer_receipts(account_id)
    # Source fingerprints make retries safe even when some tracks could not be resolved. Also
    # compare exact title+contents against playlists that predate this importer, so an equivalent
    # YouTube Music playlist is not recreated merely because it has no Spotify import marker.
    comparisons = _build_existing_comparisons(store, account_id)
    matcher = store.matcher()

    for index, (playlist, fingerprint) in enumerate(zip(playlists, fingerprints)):
        check_stopping()
        if progress:
            progress.update('Transferring playlists', index + 1, len(playlists))
        source_name = normalize(playlist['name'])
        transfer = playlist_state.get(fingerprint)
        track_count = len(playlist["tracks"])
        deleted_local = (
            transfer is not None
            and transfer.get('local_playlist_id') is not None
            and store.playlists.device_playlist(transfer['local_playlist_id']) is None
        )
        if fingerprint in saved or (transfer and transfer.get('local_playlist_id') and not deleted_local
                and transfer["complete"] and transfer.get("order_verified")
                and len(transfer.get('source_video_ids') or ()) == track_count
                and all(transfer.get('source_video_ids') or ())):
            report["playlists_skipped"] += 1
            report["details"]["playlists"].append(
                _playlist_outcome(playlist["name"], "skipped", "previously_imported", track_count))
            continue
        try:
            # An exact set of selected occurrences also covers spelling
            # corrections that would fail a literal source title comparison.
            videos = Counter(row['match']['videoId'] for row in playlist['resolution'] if row.get('match'))
            identical = (transfer is None or deleted_local) and any(
                title == source_name and (
                    (videos.total() == track_count and videos == Counter(song.get('video_id') for song in songs))
                    or matcher.same_playlist(playlist['tracks'], songs))
                for title, songs in comparisons.values())
        except WorkClosing:
            raise
        except Exception:
            # Incomplete equivalence evidence must not create a duplicate.
            # A retry repeats the read, never an uncertain playlist write.
            logger.warning('Spotify playlist comparison is temporarily unavailable')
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
        # Keep report positions aligned with the source even during shutdown.
        row = _playlist_outcome(playlist['name'], 'failed', 'transfer_failed',
                                track_count, tracks_unmatched=len(unmatched))
        report['details']['playlists'].append(row)
        try:
            transfer, resumed = _save_spotify_playlist(
                store, account_id, playlist, fingerprint, now, playlist_state)
        except WorkClosing:
            raise
        except Exception as exc:
            check_stopping()
            logger.warning("Spotify playlist transfer deferred: %s", exc)
            _record_failed_transfer(playlist, playlist_state.get(fingerprint, {}), row, report)
            continue
        saved.add(fingerprint)
        report['playlists_failed' if lookup_failed else 'playlists_imported'] += 1
        report['tracks_imported'] += transfer['last_run_added']
        row.update(status='partial' if unmatched else 'imported',
                   reason='lookup_failed' if lookup_failed else 'unresolved_tracks' if unmatched
                   else 'resumed' if resumed else 'created',
                   tracks_added=transfer['last_run_added'])
        if not unmatched:
            comparisons[('import', fingerprint)] = (source_name, playlist['tracks'])


def _import_albums(store, client, account_id, albums, report, progress):
    album_state_key = f'{_ALBUM_STATE}:{account_id}'
    album_state, saved_editions = _album_state(store, account_id)
    unsaved_markers = 0
    try:
        for index, source in enumerate(albums, 1):
            check_stopping()
            if progress:
                progress.update('Saving albums', index, len(albums))
            source_detail = {"title": source["title"], "artist": source["artist"],
                             "source_uri": source["uri"],
                             "spotify_url": _spotify_url(source["uri"], "album")}
            resolution = source["resolution"]
            if resolution.get("status") == "skipped":
                reason = resolution.get("reason")
            else:
                edition_key = (_album_title(source["title"], source['artist']), _album_artist(source["artist"]))
                fingerprint = _album_fingerprint(source)
                reason = _album_skip_reason(source, album_state, saved_editions,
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
            except WorkClosing:
                raise
            except Exception as exc:
                logger.warning("Spotify saved-album transfer deferred: %s", exc)
                report["albums_unmatched"] += 1
                report["details"]["albums"].append({
                    **source_detail, "status": "unmatched", "reason": "lookup_or_save_failed",
                    "candidates": candidates})
                continue
            saved_editions[edition_key[0]].add(edition_key[1])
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


def import_spotify_library(store, raw, client, account_id, now, *, prepared=None, progress=None) -> dict:
    """Save local playlists and albums. Re-importing the same source is idempotent."""
    parsed = prepared if prepared is not None else prepare_spotify_library(
        load_spotify_library(raw), client, store=store, account_id=account_id)
    report = {"playlists_found": len(parsed["playlists"]), "playlists_imported": 0,
              "playlists_skipped": 0, "playlists_failed": 0, "tracks_imported": 0, "tracks_unmatched": 0,
              "albums_found": len(parsed["albums"]), "albums_imported": 0,
              "albums_skipped": 0, "albums_unmatched": 0,
              "details": {"playlists": [], "unmatched_tracks": [], "albums": []}}
    if progress:
        progress.report = report
    _import_playlists(store, account_id, parsed["playlists"], now, report, progress)
    _import_albums(store, client, account_id, parsed["albums"], report, progress)
    return report
