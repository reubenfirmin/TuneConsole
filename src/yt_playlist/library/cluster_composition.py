"""Bind bounded snapshot queries to the cluster application command."""
from yt_playlist.controllers.clusters import ClusterQuery
from yt_playlist.library import playback_sources
from yt_playlist.rec import cluster_ranking, embed


def playable(reader, keys, music):
    sources = reader.rec_query.playback_sources_by_key(keys, track_length_limit=True)
    selected = {}
    for key, rows in sources.items():
        # An unpinned Cluster prefers a verified file, then tries its exact
        # YouTube source if the file disappeared after the last catalog scan.
        for row in sorted(rows, key=lambda item: item.get('local_id') is None):
            if playback_sources.entry(music, row):
                selected[key] = row
                break
    return selected


def query(reader, music):
    return ClusterQuery(reader.rec_query, reader.discovery, reader.genres, reader.cluster_evidence,
        rank_candidates=lambda **kwargs: cluster_ranking.rank_candidates(reader, **kwargs),
        geometry=lambda *args: embed.connection_geometry(reader, *args),
        version_policy=reader.tracks.version_policy, playable=lambda keys: playable(reader, keys, music))


def expansion(reader, body, music):
    return query(reader, music).expansion(body)


def explanation(reader, body, music):
    return query(reader, music).explanation(body)
