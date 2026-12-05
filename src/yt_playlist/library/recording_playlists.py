"""Persist selected recordings in their ordinary playlist order."""
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.music_api_contract import TrackSelection
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.util.version_policy import VersionSelection
from yt_playlist.library.playlist_metadata import versioned_title
from yt_playlist.library.generated_acquisition import TrackLengthLimitError
from yt_playlist.rec import rec_params
from yt_playlist.util.music_catalog import source_fields
from yt_playlist.core.worker_coordinator import finalizer


def save_generated(store, api, title, tracks, *, membership_revision=None,
                   recipe=None, canvas=None, account_id=None, now=None, duration_lookup=None):
    # Retain supplied provider evidence even when this video is already known.
    # Recording selections already read their metadata from the catalog; do not
    # feed that display projection back as a fresh YouTube observation.
    with store.read_view() as reader:
        _, known = MusicAPIRepo(reader).recording_references((),
            [track['video_id'] for track in tracks if track.get('video_id')])
    for track in tracks:
        if track.get('video_id') and not track.get('recording_id'):
            fields = source_fields(track)
            if fields['album'] == '':
                fields['album'] = None
            if fields['duration_s'] is None and track['video_id'] not in known and duration_lookup is not None:
                fields['duration_s'] = duration_lookup(track['video_id'])
            store.tracks.observe_track_entry(
                track['video_id'], track.get('title') or '', track.get('artist') or '',
                **fields, thumbnail=track.get('thumbnail'), now=now)
    with store.read_view() as reader:
        repository = MusicAPIRepo(reader)
        policy = reader.tracks.version_policy()
        if membership_revision is not None and membership_revision != policy['membership_revision']:
            raise ActionInputError('version_preview_changed')
        keys, videos = repository.recording_references(
            [track['key'] for track in tracks if track.get('key')],
            [track['video_id'] for track in tracks if track.get('video_id')])
        recordings = [track.get('recording_id') or videos.get(track.get('video_id')) or keys.get(track.get('key'))
                      for track in tracks]
        sources = repository.sources_for({recording for recording in recordings if recording is not None})
        versions, entries, seen = VersionSelection(policy), [], set()
        maximum = rec_params.max_track_duration_s(reader)
        for track, recording in zip(tracks, recordings):
            if recording is None:
                raise ActionInputError('mix_tracks_unavailable')
            preferred = next((row['id'] for row in sources.get(recording, ())
                              if track.get('video_id') and row.get('video_id') == track['video_id']), None)
            selection = TrackSelection(track_id=recording, source_id=preferred)
            try:
                row, source, entry = api.select(selection, sources=sources.get(recording, ()))
            except ValueError:
                raise ActionInputError('mix_tracks_unavailable') from None
            if row.get('duration_s') and row['duration_s'] > maximum:
                continue
            if recording in seen or not versions.take(row['identity_key']):
                raise ActionInputError('version_preview_changed')
            entries.append(api.playlist_entry(row, entry))
            seen.add(recording)
    if not entries:
        raise TrackLengthLimitError(
            f'No songs in this set are within the {maximum / 60:g}-minute maximum track length '
            'set in Taste Model. Choose another set or increase the limit.')
    @finalizer
    def publish():
        with store._lock, store.conn.atomic():
            selected_title = versioned_title(store, title) if recipe is not None else title
            pid = store.playlists.create_device_playlist(selected_title, entries, generated=True,
                membership_revision=policy['membership_revision'], account_id=account_id, now=now)
            scope = store.playlists.get_playlist(pid).playlist_scope_id
            if recipe is not None:
                store.playlist_recipes.set_recipe(scope, recipe, now)
            if canvas is not None:
                store.playlist_recipes.set_cluster_canvas(scope, canvas, now)
            return pid
    return publish()
