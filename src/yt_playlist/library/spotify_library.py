"""Compose Spotify imports with the shared catalog, provider and receipt owners."""
from collections import Counter
from copy import deepcopy
import json
from yt_playlist.controllers.spotify_library import SpotifyLibrary
from yt_playlist.controllers.spotify_library_albums import (
    _album_artist,
    _album_fingerprint,
    _album_skip_reason,
    _album_title,
    album_candidates,
    find_album_candidates,
)
from yt_playlist.controllers.spotify_library_parse import (
    SPOTIFY_REPORT_SCHEMA,
    SpotifyLibraryFormatError,
    _fingerprint,
    _playlist_transfers,
    _song_key,
    _spotify_url,
    load_spotify_library,
    playlist_fingerprint,
    recording_match,
)
from yt_playlist.controllers import spotify_library as acquisition
from yt_playlist.controllers import spotify_library_albums as album_acquisition
from yt_playlist.library import album_writes
from yt_playlist.providers import musicbrainz, spotify


def commands(store):
    def source_metadata(uri):
        with spotify.access(store):
            return spotify.track_metadata(uri)
    return SpotifyLibrary(accounts=store.accounts, collection=store.collection,
        playlists=store.playlists, youtube=store.youtube, settings=store.settings,
        matcher=store.tracks.recording_matcher,
        source_metadata=source_metadata,
        retain_sources=store.history.retain_spotify_sources,
        save_album=lambda *args, **kw: album_writes.set_saved(store, *args, **kw))


def prepare_spotify_library(parsed, client, *, store=None, account_id=None):
    with musicbrainz.access(store, foreground=True):
        if store is None:
            return acquisition.prepare_spotify_library(parsed, client)
        return commands(store).prepare(parsed, client, account_id)


def import_spotify_library(store, raw, client, account_id, now, *, prepared=None):
    with musicbrainz.access(store, foreground=True):
        return commands(store).run(raw, client, account_id, now, prepared=prepared)


def import_selected(store, selected, client, account_id, now):
    with musicbrainz.access(store, foreground=True):
        owner = commands(store)
        prepared = owner.prepare(selected, client, account_id)
        return owner.run(None, client, account_id, now, prepared=prepared)


def _expected_transfer_videos(item, receipt):
    if item.get('expected_video_ids'):
        return [video for video in item['expected_video_ids'] if video]
    slots = receipt.get('source_video_ids') or ()
    decisions = receipt.get('decisions') or ()
    expected = []
    for index in range(max(len(slots), len(decisions))):
        video = slots[index] if index < len(slots) and slots[index] else (
            decisions[index].get('video_id') if index < len(decisions) and isinstance(decisions[index], dict) else None
        )
        if video:
            expected.append(video)
    return expected


def _contains_in_order(baseline_videos, expected):
    if not expected:
        return False
    it = iter(baseline_videos)
    return all(any(candidate == target for candidate in it) for target in expected)


def current_report(store, job):
    """Read completed mirror work without replaying writes or rewriting attempt totals."""
    if job.get('status') != 'done' or not job.get('report') or not job.get('source'):
        return job
    job = deepcopy(job)
    report = job['report']
    details = report['details']
    sources = job['source']['playlists']
    names = Counter(row['name'] for row in sources)
    _, transfers = _playlist_transfers(store, job['account_id'])
    for source in sources:
        if names[source['name']] != 1:
            continue
        item = next((row for row in details['playlists'] if row['name'] == source['name']
                     and row.get('reason') == 'transfer_failed'), None)
        if item is None:
            continue
        receipt = transfers.get(playlist_fingerprint(source)) or {}
        expected = _expected_transfer_videos(item, receipt)
        local_id = receipt.get('local_playlist_id')
        state = store.youtube.mirror_state(local_id) if local_id else None
        if (not expected or not state or state['account_id'] != job['account_id']
                or not state['provider_playlist_id'] or state['mirror_attempt'] or not state['mirror_baseline']):
            continue
        baseline = state['mirror_baseline']
        if (baseline.get('local_revision') != state['local_revision']
                or not _contains_in_order([row['video_id'] for row in baseline['items']], expected)):
            continue
        removed = [row for row in details['unmatched_tracks'] if row['playlist'] == source['name']
                   and row['reason'] == 'transfer_failed']
        details['unmatched_tracks'] = [row for row in details['unmatched_tracks'] if row not in removed]
        report['tracks_unmatched'] -= len(removed)
        item['tracks_unmatched'] -= len(removed)
        remaining = [row for row in details['unmatched_tracks'] if row['playlist'] == source['name']]
        item.update(status='partial' if remaining else 'imported',
                    reason='lookup_failed' if any(row['reason'] == 'lookup_failed' for row in remaining)
                    else 'unresolved_tracks' if remaining else 'resumed')
        if item['reason'] != 'lookup_failed':
            report['playlists_failed'] -= 1
            report['playlists_imported'] += 1
    return job


def _save_album(store, client, candidate, account_id):
    return album_acquisition._save_album(commands(store), client, candidate, account_id)
