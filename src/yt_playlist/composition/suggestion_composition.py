"""Bind existing recommendation and evidence owners to suggestion commands."""
from yt_playlist.controllers.artists import Artists
from yt_playlist.controllers.suggestions import Suggestions, SuggestionFeedback

_DEFAULT_GET_ARTIST = Artists.get_artist
from yt_playlist.controllers.youtube.accounts import catalog_client
from yt_playlist.core.activity import WorkBudgetExceeded, work_budget
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.library import artist_neighbors, listening_window
from yt_playlist.rec import embed, measurement, rec_params, surfaces


def suggestions(store, clients=None):
    def complete(pid, now):
        youtube = {}
        if clients is not None and (client := catalog_client(clients())) is not None:
            members = store.playlists.get_playlist_track_keys(pid)
            refs = store.artists.track_keys(keys=members)
            seeds = sorted({artist for artists in refs.values() for artist in artists})
            available = []
            if type(store.artists).get_artist is _DEFAULT_GET_ARTIST and hasattr(store.artists, 'get_artists'):
                artist_map = store.artists.get_artists(seeds)
                for seed in seeds:
                    ref = artist_map.get(seed)
                    if ref and ref['provider_ids'].get('youtube'):
                        available.append((seed, ref))
                        if len(available) == 4:
                            break
            else:
                for seed in seeds:
                    ref = store.artists.get_artist(seed)
                    if ref and ref['provider_ids'].get('youtube'):
                        available.append((seed, ref))
                        if len(available) == 4:
                            break
            try:
                with work_budget(3):
                    for seed, ref in available:
                        youtube[seed] = artist_neighbors.youtube(client, ref)
            except WorkBudgetExceeded:
                pass  # Use the supplemental pages that arrived within the read budget.
        version_short = False

        def explain_version_short():
            nonlocal version_short
            version_short = True

        items = surfaces.complete_playlist(store, pid, now=now, youtube=youtube,
                                           on_version_short=explain_version_short)
        return items, version_short

    return Suggestions(store.playlists, store.rec_query, store.discovery, store.rec_model,
        complete=complete,
        neighbors=lambda key, *, topn: embed.track_neighbors(store, key, topn=topn),
        record=lambda *args, **kwargs: measurement.record_recommendations(store, *args, **kwargs),
        membership=store.tracks.song_library_membership,
        memberships=store.tracks.song_library_memberships)


def feedback(store):
    def facts(reason, key):
        with store.read_view() as reader:
            query = reader.rec_query
            if reason == 'vibe':
                genre = query.track_genres([key]).get(key)
                return {'family': reader.genres.feature_axes([genre])[genre][0] if genre else None}
            if reason == 'era':
                return {'decade': query.track_decades([key]).get(key)}
            if reason == 'artist':
                return {'artist': query.track_artists([key]).get(key)}
            if reason == 'mainstream':
                return {'popularity': query.track_popularity([key]).get(key),
                        'mainstream_min': rec_params.get_param(reader, 'pop_mainstream_min')}
            return {}

    def session_for(now, playlist):
        session = listening_window.active_session(store, now)
        if playlist is not None:
            account = playlist.account_id
        elif session is not None:
            account = session.account
        else:
            accounts = store.accounts.get_accounts()
            owner = next((row for row in accounts if row.is_master), accounts[0] if accounts else None)
            account = owner.id if owner is not None else None
        started = session.started_at if session is not None and session.account == account else None
        return account, started

    def sound(keys, direction, now, playlist):
        account, started = session_for(now, playlist)
        if account is None:
            return False
        source = 'playlist_sound' if playlist is not None else 'song_sound'
        store.player_events.record_sound_feedback(keys, source, direction, now, account, started)
        return True

    def vote(axis, source, direction, now, playlist, *, scoped=False):
        account, started = session_for(now, playlist if scoped else None)
        store.player_events.record_recommendation_vote(axis, source, direction, now,
            account if account is not None else playlist.account_id, started,
            playlist.provider_playlist_id if scoped else None)

    return SuggestionFeedback(store.rec_model, store.rec_signals, store.playlists, store.playlist_recipes,
        facts=facts, parameter=lambda name: rec_params.get_param(store, name), lanes=rec_params.LANE_NAMES,
        sound=sound, vote=vote, write=lambda: atomic_write(store))
