"""Bind discovery workflows to local facts and authorized provider access."""
import time

from yt_playlist.controllers.discovery_catalog import DiscoveryCatalog
from yt_playlist.controllers.discovery_preparation import DiscoveryArtists, DiscoveryPreparation
from yt_playlist.library import album_catalog, artist_neighbors
from yt_playlist.providers import lastfm, genres
from yt_playlist.rec import artist_model, artist_bridges, embedding_vectors, rec_params
from yt_playlist.controllers.youtube.accounts import account_access, catalog_client, main_client
from yt_playlist.core.activity import WorkClosing, activity_for
from yt_playlist.rec.taste_context import playlist_taste
from yt_playlist.util import net


def catalog(ctx):
    if (command := getattr(ctx, 'discovery_catalog', None)) is not None:
        return command
    store = ctx.store

    def _schedule_aliases(name, albums):
        def _run():
            if (client := account_access(catalog_client(ctx.client_provider()))) is not None:
                ctx.discovery_catalog.aliases(client, name, albums)

        activity_for(ctx).start_worker(_run, name='artist album aliases', parallel=True)

    ctx.discovery_catalog = DiscoveryCatalog(catalog=lambda: account_access(catalog_client(ctx.client_provider())),
        radio_client=lambda: account_access(main_client(store, ctx.client_provider())),
        collection=store.collection,
        discovery=store.discovery, query=store.rec_query, tracks=store.tracks, charts=store.charts,
        settings=store.settings, rebuild=lambda: embedding_vectors.build_discovered_content_vectors(store),
        remember_album=lambda browse, data, fallback: album_catalog.remember_album(store, browse, data, fallback),
        observe_album=lambda browse, data: activity_for(ctx).command(
            store.collection.observe_album_representation, browse, data),
        schedule_aliases=_schedule_aliases,
        now=getattr(ctx, 'now_fn', time.time), logger=ctx.logger)
    return ctx.discovery_catalog


def artists(ctx):
    store = ctx.store
    key = lastfm.api_key(store)
    matcher = None

    def anchors(values, index, limit):
        played = [(store.artists.key(row.get('artist_id') or row['artist']), row['plays'])
                  for row in store.charts.top_artists(limit)]
        if not played:
            played = [(store.artists.key(row['artist_id']), 1.) for row in store.discovery.starter_artists()][:limit]
        return artist_bridges.anchor_values(values, index, store.rec_query.top_played_keys(limit=12),
            store.artists.track_keys(library=True), played)

    def client():
        return account_access(catalog_client(ctx.client_provider())) if hasattr(ctx, 'client_provider') else None

    def thumbnail(name):
        try:
            access = client()
            return access.artist_thumbnail(name) if access else None
        except WorkClosing:
            raise
        except Exception:
            return None

    def similar(name):
        with lastfm.access(store), net.probe_errors() as errors:
            rows = [[name, match] for name, match in lastfm.similar_artists(name, key)]
        for error in errors:
            net.record_probe_failure(error)
        return rows, not errors

    def genre(name):
        nonlocal matcher
        if not key:
            return None
        if matcher is None:
            matcher = genres.snapshot(store)
        with lastfm.access(store):
            return lastfm.artist_genre(name, key, matcher=matcher)

    return DiscoveryArtists(taste=lambda: playlist_taste(store),
        vectors=lambda: embedding_vectors.load_vectors(store),
        anchors=anchors,
        owned=lambda: {artist for refs in store.artists.track_keys(library=True).values() for artist in refs},
        reference=store.artists.get_artist, cache=store.artist_similarity, similar=similar if key else None,
        neighbors=lambda name, **kw: artist_model.ranked_artist_neighbors(store, [name], **kw),
        youtube=lambda reference: artist_neighbors.youtube(client(), reference),
        rank=artist_bridges.rank_candidates, thumbnail=thumbnail,
        genre=genre, now=ctx.now_fn)


def preparation(store, *, ctx=None):
    return DiscoveryPreparation(store.rec_query, store.collection, store.artists, store.discovery,
        store.rec_eligibility, store.history, parameter=lambda name: rec_params.get_param(store, name),
        artist_info=lambda name, browse: catalog(ctx).artist(name, browse),
        new_artists=lambda: artists(ctx).query(15, 30),
        populate=lambda now: catalog(ctx).populate(now, 4),
        radio=lambda now: catalog(ctx).radio(now, 6, 12), logger=getattr(ctx, 'logger', None))
