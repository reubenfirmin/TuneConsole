"""Compose Spotify imports with the shared catalog, provider and receipt owners."""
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

    def save_album(client, account_id, browse_id, album, *, saved, fallback):
        # A lost acknowledgement may have left only the local save unfinished.
        if saved and album.get('likeStatus') == 'LIKE':
            return store.collection.add_saved_album(
                album_writes.saved_album(browse_id, album, fallback), account_id=account_id)
        return album_writes.set_saved(store, client, account_id, browse_id, album,
                                      saved=saved, fallback=fallback)

    return SpotifyLibrary(accounts=store.accounts, collection=store.collection,
        playlists=store.playlists, youtube=store.youtube, settings=store.settings,
        matcher=store.tracks.recording_matcher,
        source_metadata=source_metadata,
        retain_sources=store.history.retain_spotify_sources,
        save_album=save_album)


def prepare_spotify_library(parsed, client, *, store=None, account_id=None):
    with musicbrainz.access(store, foreground=True):
        if store is None:
            return acquisition.prepare_spotify_library(parsed, client)
        return commands(store).prepare(parsed, client, account_id)


def import_spotify_library(store, raw, client, account_id, now, *, prepared=None):
    with musicbrainz.access(store, foreground=True):
        return commands(store).run(raw, client, account_id, now, prepared=prepared)


def import_selected(store, selected, client, account_id, now, *, progress):
    with musicbrainz.access(store, foreground=True):
        owner = commands(store)
        prepared = owner.prepare(selected, client, account_id, progress=progress)
        return owner.run(None, client, account_id, now, prepared=prepared, progress=progress)


def _save_album(store, client, candidate, account_id):
    return album_acquisition._save_album(commands(store), client, candidate, account_id)
