"""Freeze the musical catalog, rating history and deliberate starts for the intent studies."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import numpy as np

from yt_playlist.rec import embedding_vectors, group_neighbors, group_similarity, recurring_choice_fit
from yt_playlist.repos import group_neighbor_inputs
from yt_playlist.repos.recording_library import ENRICHMENT_SQL
from .recommendation_audit import summarize
from .recommendation_library import snapshot


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def rating_inputs(reader, observations):
    db = reader.conn
    catalog = [dict(id=i, key=k, library=bool(lib), discovery=bool(disc), artist=artist,
                    genre=genre, credit=credit) for i,k,lib,disc,artist,genre,credit in db.execute(f"""
        SELECT e.recording_id,e.identity_key,e.in_library,e.in_discovery,r.effective_artist,
               r.genre_key,r.primary_credit_artist_id
        FROM ({ENRICHMENT_SQL}) e JOIN recordings r ON r.id=e.recording_id ORDER BY e.identity_key""")]
    keys = [r['key'] for r in catalog]
    space = embedding_vectors.content_space(reader, True)
    matrix = np.zeros((len(keys), space.matrix.shape[1]), dtype='f4')
    for i, key in enumerate(keys):
        if key in space.index:
            matrix[i] = space.matrix[space.index[key]]
    matrix /= np.maximum(np.linalg.norm(matrix, axis=1, keepdims=True), 1e-9)
    actions = [tuple(row) for row in db.execute("""
        SELECT a.at,a.status,coalesce(r.redirect_recording_id,r.id),a.account_id
        FROM confirmed_rating_actions a LEFT JOIN track_sources s ON a.video_id=s.video_id
        LEFT JOIN recordings r ON s.recording_id=r.id
        WHERE a.source IN ('api','action') AND a.at>=? AND a.at<? ORDER BY a.at,a.id""",
        (observations['since'],observations['until']))]
    state = [tuple(row) for row in db.execute("""
        SELECT item_key,kind,reason FROM rec_feedback WHERE kind IN ('like','dislike')
        AND scope='' ORDER BY item_key,kind""")]
    return dict(catalog=catalog, state=state, actions=actions, starts=[],
                timezone=observations['timezone'], since=observations['since'], until=observations['until']), matrix


def collect(reader, observations):
    facts, matrix = rating_inputs(reader, observations)
    selected = {p['play'] for row in summarize(observations, ZoneInfo(observations['timezone']))['choices']['radio']
                if row['song_click'] or row['intent']=='seed'
                for p in row['plays'] if p['start'] and not p['continuation']}
    starts = [(p['played_at'], p['recording_id'], p['account_id']) for p in observations['plays']
              if p['id'] in selected]
    choices = recurring_choice_fit.observations(observations['menus'], observations['events'],
        observations['until'], attribution=observations['horizon'], since=observations['since'])
    checks = {k: recurring_choice_fit.live_check(v) for k,v in choices.items()}
    facts.update(starts=starts, checks=checks)
    return facts, matrix


def musical_rows(reader, catalog):
    keys = [r['key'] for r in catalog]
    profiles = {k:v for page in reader.musical_profiles.base_profile_pages(keys) for k,v in page.items()}
    corpus = dict(reader.taste_groups.corpus())
    features = [(corpus.get(k, {}).get('library') or corpus.get(k, {}).get('discovered') or
                 {'genre': row['genre']}) for k,row in zip(keys,catalog)]
    axes = reader.genres.feature_axes({f.get('genre') for f in features})
    measured = group_neighbor_inputs.measured_vibe_fits(reader.conn, [r['id'] for r in catalog])
    albums = defaultdict(set)
    for album, key in reader.rec_evidence.repository.album_memberships():
        albums[key].add(album)
    rows = []
    for key, row, values in zip(keys, catalog, features):
        sound = group_similarity.recording(key, values, profiles.get(key), genre_axes=axes)
        rows.append(group_similarity.likeness_recording(sound, artist=row['credit'], albums=albums[key],
                    playlists=(), vibe_fits=measured.get(row['id'])))
    return rows


def freeze(database, observations, out):
    out.mkdir(exist_ok=False, parents=True)
    start = time.perf_counter()
    with snapshot(database) as reader:
        facts, matrix = collect(reader, json.loads(observations.read_text()))
        rows = musical_rows(reader, facts['catalog'])
    np.save(out/'content.npy', matrix)
    (out/'facts.json').write_text(json.dumps(facts,sort_keys=True))
    built = time.perf_counter()
    print('Building neighbors for', len(rows), 'recordings', flush=True)
    graph = group_neighbors.build(rows)
    assert graph['keys'] == [r['key'] for r in facts['catalog']]
    np.save(out/'edges.npy', np.array(graph['edges'], dtype='i4').reshape(-1,4))
    manifest = dict(source=digest(observations), capture_s=built-start, graph_s=time.perf_counter()-built,
                    candidates=graph['candidate_count'], edges=len(graph['edges']),
                    hashes={k:digest(out/k) for k in ('content.npy','facts.json','edges.npy')})
    (out/'manifest.json').write_text(json.dumps(manifest, indent=2))
    print(manifest)


def load(out):
    for name, signature in json.loads((out/'manifest.json').read_text())['hashes'].items():
        if digest(out/name) != signature:
            raise ValueError('Changed frozen data')
    return json.loads((out/'facts.json').read_text()), np.load(out/'content.npy'), np.load(out/'edges.npy')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('database','observations','out'):
        parser.add_argument(arg,type=Path)
    args = parser.parse_args()
    freeze(args.database, args.observations, args.out)
