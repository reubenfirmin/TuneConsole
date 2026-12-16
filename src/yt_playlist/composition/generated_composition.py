"""Build generated playlist commands with the caller's playback and save capabilities."""
from functools import partial

from yt_playlist.controllers.generated_playlists import GeneratedPlaylists
from yt_playlist.controllers.youtube.accounts import AccountAccess
from yt_playlist.library import generated_acquisition, recording_playlists
from yt_playlist.rec import choice_evidence, measurement


def generated_playlists(store, now, *, clients=dict, music_api=None, enrich=lambda pid: None,
                        navigate=lambda *args: None, begin_intent=lambda: None, playlist_launch=None):
    access = AccountAccess(store.accounts, store.playlists, clients())

    def save_playlist(*args, **kwargs):
        def duration(video):
            client = next(iter(clients().values()), None)
            return generated_acquisition.fetch_song_duration(client, video)

        return recording_playlists.save_generated(store, music_api(), *args, **kwargs, duration_lookup=duration)

    return GeneratedPlaylists(
        access, now=now, recipes=store.playlist_recipes,
        create=partial(generated_acquisition.create_generated_playlist, store),
        measure=partial(measurement.record_action, store),
        respond=partial(choice_evidence.safe_respond, store),
        enrich=enrich, navigate=navigate, begin_intent=begin_intent, playlist_launch=playlist_launch,
        mix_playback=store.recommendations.mix_playback_details if music_api else None,
        save_playlist=save_playlist if music_api else None)
