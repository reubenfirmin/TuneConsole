"""Matched neighbor diagnostics and private, randomized, score-blind listening trials."""
import argparse
from collections import Counter, defaultdict
from html import escape
import json
from pathlib import Path
import random
from time import perf_counter

import numpy as np

from yt_playlist.rec import group_similarity as likeness
from yt_playlist.repos import audio_annotations, embeddings, group_neighbor_inputs
from .recommendation_library import snapshot


def unit(a):
    return a / np.maximum(np.linalg.norm(a, axis=-1, keepdims=True), 1e-9)


def production(reader, rows):
    keys = [row['key'] for row in rows]
    profiles = {k:v for page in reader.musical_profiles.base_profile_pages(keys) for k,v in page.items()}
    axes = reader.genres.feature_axes({row['genre'] for row in rows})
    catalog = dict(reader.taste_groups.corpus())
    artists = group_neighbor_inputs.library_identity_artists(reader.conn)
    measured = group_neighbor_inputs.measured_vibe_fits(reader.conn, [r['id'] for r in rows])
    albums, playlists = defaultdict(set), defaultdict(set)
    repo = reader.rec_evidence
    for album, key in repo.repository.album_memberships():
        albums[key].add(album)
    for playlist, key in repo.repository.playlist_memberships(excluded=repo._excluded_playlists()):
        playlists[key].add(playlist)
    evidence = []
    for row in rows:
        key = row['key']
        features = catalog.get(key, {}).get('library') or dict(genre=row['genre'])
        sound = likeness.recording(key, features, profiles.get(key), genre_axes=axes)
        evidence.append(likeness.likeness_recording(sound, artist=artists.get(key, (None,None))[1],
                        albums=albums[key], playlists=playlists[key], vibe_fits=measured.get(row['id'])))
    matrix = np.zeros((len(rows),len(rows)))
    start = perf_counter()
    for i, left in enumerate(evidence):
        for j in range(i):
            pair = likeness.likeness_pair(left, evidence[j])
            if pair.support:
                matrix[i,j] = matrix[j,i] = pair.score
    content = dict(embeddings.rows(reader.conn, 'rec_content_vectors', keys=keys))
    size = len(next(iter(content.values())))
    features = unit(np.stack([np.frombuffer(content.get(k, bytes(size)), 'f4') for k in keys]))
    return matrix, features, dict(likeness_s=perf_counter()-start, profiles=len(profiles), content_vectors=len(content))


def vibe_overlap(conn, rows):
    ratings, _ = audio_annotations.training_rows(conn, 'audio-session-targets-1')
    recordings = dict(conn.execute('SELECT video_id,recording_id FROM track_sources WHERE video_id IS NOT NULL'))
    ids = {row['id'] for row in rows}
    selected = [r for r in ratings if recordings.get(r['video_id']) in ids]
    return dict(judgments=len(ratings), matched=len(selected), matched_evaluation=sum(bool(r['evaluation']) for r in selected),
                matched_recordings=len({recordings[r['video_id']] for r in selected}),
                labels=Counter(v for r in ratings for v in r['labels']),
                matched_labels=Counter(v for r in selected for v in r['labels']))


def trials(directory, rows, rankings):
    rng = random.Random(2194)
    order = list(range(len(rows)))
    rng.shuffle(order)
    order.sort(key=lambda i: not rows[i]['discovery'])
    answer_key, sections = [], []
    for i in order:
        alternatives = list(dict.fromkeys(int(r[i]) for r in rankings.values() if r[i] >= 0))
        if len(alternatives) < 2:
            continue
        rng.shuffle(alternatives)
        number = len(sections)+1
        answer_key.append(dict(query=rows[i]['id'], alternatives=[
            dict(id=rows[j]['id'], methods=[name for name,r in rankings.items() if r[i]==j]) for j in alternatives]))
        clips = []
        for n,j in enumerate([i,*alternatives]):
            label = chr(64+n) if n else 'Reference'
            uri = escape(Path(rows[j]['audio']).as_uri())
            clips.append(f'<label>{label} <audio controls preload="none" src="{uri}"></audio></label>')
        answers = ''.join(f'<option>{chr(65+n)}</option>' for n in range(len(alternatives)))
        sections.append(f'<fieldset><legend>Trial {number}</legend>{"".join(clips)}'
                        f'<select name="trial{number}"><option></option>{answers}<option>Tie</option>'
                        '<option>None</option></select></fieldset>')
    (directory/'key.json').write_text(json.dumps(answer_key))
    (directory/'listen.html').write_text("""<!doctype html><meta charset=utf-8><title>Neighbor listening</title>
        <style>body{font:17px system-ui;max-width:56rem;margin:3rem auto}label{display:block}
        audio{vertical-align:middle;margin:.4rem}fieldset{margin:2rem 0}button,select{font:inherit}</style>
        <h1>Which song sounds most like the reference?</h1>
        Judge sound and musical style. Choose None when all sound unrelated. Leave uncertain trials blank.
        <form>""" + ''.join(sections) + """</form><button>Save answers</button>
        <script>document.querySelector('button').onclick=()=>{
          const a=document.createElement('a')
          a.href=URL.createObjectURL(new Blob([JSON.stringify(Object.fromEntries(new FormData(document.forms[0])))]))
          a.download='listening-answers.json'
          a.click()
        }</script>""")
    return len(sections)


def evaluate(reader, directory):
    rows = json.loads((directory/'plan.json').read_text())['rows']
    arrays = defaultdict(list)
    for row in rows:
        with np.load(directory/f"{row['id']}.npz") as data:
            if str(data['sha']) != row['audio_sha256']:
                raise ValueError('Audio mismatch')
            for name in ('costs','musicnn','mert'):
                arrays[name].append(data[name])
    costs = np.stack(arrays['costs'])
    matrix, content, summary = production(reader, rows)
    summary.update(vibes=vibe_overlap(reader.conn,rows), recordings=len(rows),
                   peak_mert_mib=costs[:,:,2].max()/2**20)
    scores = dict(likeness=matrix)
    for index, name in enumerate(('musicnn','mert','content')):
        result = summary[name+'_cost'] = {}
        if name != 'content':
            vectors = np.stack(arrays[name])
            result.update(median_s=float(np.median(costs[:,:,index].sum(axis=1))),
                          first_s=float(costs[0,0,index]), total_s=float(costs[:,:,index].sum()),
                          self_top1=int((np.argmax(unit(vectors[:,0]) @ unit(vectors[:,2]).T, axis=1)
                                         == np.arange(len(rows))).sum()))
            features = unit(vectors.mean(axis=1))
        else:
            features = content
        started = perf_counter()
        scores[name] = features @ features.T
        result.update(cached_ms=1000*(perf_counter()-started), bytes_per_record=features[0].nbytes)
    artist = np.array([r['artist'] for r in rows])
    different = artist[:,None] != artist
    rankings = {}
    for name, score in scores.items():
        np.fill_diagonal(score, -np.inf)
        nearest = score.argmax(axis=1)
        allowed = np.where(different, score, -np.inf)
        top = np.where(allowed.max(axis=1)>0, allowed.argmax(axis=1), -1)
        rankings[name] = top
        pairs = [(rows[i],rows[j]) for i,j in enumerate(top) if j>=0]
        summary[name] = dict(same_artist=int((artist[nearest]==artist).sum()), different_artist=len(pairs),
            same_genre=sum(bool(a['genre']) and a['genre']==b['genre'] for a,b in pairs),
            cross_group=sum(a['group'] is not None and b['group'] is not None and a['group']!=b['group']
                            for a,b in pairs), unique_neighbors=len(set(top)-{-1}),
            agrees_with_likeness=int(((top==rankings['likeness']) & (top>=0)).sum()))
    summary['blind_trials'] = trials(directory, rows, rankings)
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    with snapshot(args.database) as reader:
        result = evaluate(reader, args.directory)
    (args.directory/'comparison.json').write_text(json.dumps(result, indent=2))
    print(json.dumps(result))
