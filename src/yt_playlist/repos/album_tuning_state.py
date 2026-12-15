"""Temporary album controls retain canonical genre identities across label edits."""
import json

from yt_playlist.core.sql import fetch_in_chunks
from yt_playlist.repos import genre_identity
from yt_playlist.repos.recommendation_work import finite
from yt_playlist.repos.state_document_files import PREPARATION

KEYS = frozenset({'album_menu_tuning'})
TUNING = 'album_menu_tuning'
REFRESH = 'album_menu_refresh'


def read_document(conn, key, default=None):
    value = PREPARATION.read(conn, key)
    if value is None:
        return default
    genres = value['genres']
    redirects = dict(fetch_in_chunks(
        conn, 'SELECT key, redirect_key FROM genre_catalog WHERE key IN ({}) AND redirect_key IS NOT NULL',
        [genre for genre, _ in genres if genre is not None],
    ))
    value['genres'] = [redirects.get(genre, genre) if genre is not None else label
                       for genre, label in genres]
    return value


def get(conn, key, default=None):
    value = read_document(conn, key)
    return json.dumps(value) if value is not None else default


def put(conn,values):
    for raw in values.values():
        if not raw:
            PREPARATION.clear(conn, TUNING)
            continue
        value = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(value,dict) or set(value)!={'until','values','genres'}:
            raise ValueError('Unsupported temporary album controls')
        controls = value['values']
        if isinstance(controls,dict) and set(controls)=={'discovery','stretch','variety','recency'}:
            controls = {'novelty':controls['discovery']}
        genres = value['genres']
        if (not isinstance(controls,dict) or set(controls)!={'novelty'}
                or not isinstance(genres,list) or len(genres)>100
                or any(not isinstance(item,str) or not 0<len(item)<=100 for item in genres)):
            raise ValueError('Unsupported temporary album control selections')
        if not 0 <= finite(controls['novelty']) <= 1:
            raise ValueError('Album novelty must be between zero and one')
        ordered = []
        for label in genres:
            resolved, _ = genre_identity.resolve(conn, label)
            ordered.append((resolved, None if resolved else label))
        stored = {'until': finite(value['until']), 'values': controls, 'genres': ordered}
        PREPARATION.write(conn, TUNING, stored)
