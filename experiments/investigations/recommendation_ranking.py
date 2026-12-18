"""Compare components on matched exposures. Current catalog facts are retrospective."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

import numpy as np
from scipy.stats import rankdata

from yt_playlist.rec import embedding_training, ppr, scorecard
from yt_playlist.repos import embeddings, recording_neighbor_edges
from .recommendation_audit import capture, summarize
from .recommendation_cases import build_split
from .recommendation_library import snapshot


def percentile(values):
    """Assign ties their mean rank. Missing support gets no bonus."""
    values = np.asarray(values)
    active = values > 0
    result = np.zeros(len(values))
    if active.any():
        result[active] = rankdata(values[active]) / active.sum()
    return result


def comparison(rows, method, outcome):
    deltas, hits, base = defaultdict(list), 0, 0
    for day, labels, scores in rows:
        ids = [i for i, status in enumerate(labels) if status == outcome]
        for index in ids:
            def rank(name):
                values = scores[name]
                return (rankdata(values)[index] - 1) / (len(values)-1)
            hits += rank(method)
            base += rank('graph')
            deltas[day].append(rank(method)-rank('graph'))
    n = sum(map(len, deltas.values()))
    if not n:
        return dict(n=0)
    totals = np.array([(sum(v), len(v)) for v in deltas.values()])
    sample = np.random.default_rng(1853).choice(len(totals), (2000, len(totals)))
    bootstrap = totals[sample].sum(axis=1)
    return dict(n=n, days=len(totals), percentile=round(hits/n, 4), delta=round((hits-base)/n, 4),
                interval=np.quantile(bootstrap[:, 0]/bootstrap[:, 1], [.025, .975]).round(4).tolist())


def components(baskets, seeds, candidates):
    started = perf_counter()
    keys, matrix = embedding_training.build_vectors_from_baskets(baskets)
    fit = perf_counter()
    idx = {key: i for i, key in enumerate(keys)}
    ids = [idx[k] for k in seeds if k in idx]
    cosine = dict(zip(keys, matrix @ matrix[ids].mean(axis=0))) if ids else {}
    before = perf_counter()
    keys, transition, idx = ppr.transition_from_baskets(baskets)
    ids = [idx[k] for k in seeds if k in idx]
    walk = dict(zip(keys, ppr.ppr_rank(transition, ids))) if ids else {}
    timing = dict(baskets=len(baskets), keys=len(keys), seeds=len(ids), fit_s=fit-started,
                  cosine_s=before-fit, walk_s=perf_counter()-before)
    return [percentile([values.get(key, 0.) for key in candidates]) for values in (cosine, walk)], timing


def analyze(reader, data, start, zone):
    since, until = data['since'], data['until']
    cases, coverage = build_split(data, since, until)
    choices = summarize(data, zone)['choices']['radio']
    onsets = {p['play'] for row in choices if row['song_click'] or row['intent'] == 'seed'
              for p in row['plays'] if p['start'] and not p['continuation']}
    plays = cases['preference']
    db = reader.conn
    subjects = dict(db.execute("SELECT id,identity_key FROM recordings WHERE redirect_recording_id IS NULL"))
    ids = {key: rid for rid, key in subjects.items()}
    actions = list(db.execute("""SELECT a.at,a.status,y.recording_id,a.account_id
        FROM confirmed_rating_actions a JOIN track_sources y USING(video_id)
        WHERE a.source IN ('api','action') AND a.at>=? AND a.at<? ORDER BY a.at,a.id""", (since, until)))
    account = Counter(p['account'] for p in plays).most_common(1)[0][0]
    active, future = {}, defaultdict(list)
    for at, status, rid, user in actions:
        if user == account:
            if at < start:
                active[rid] = status
            else:
                future[rid].append((at, status))
    seeds = {rid for rid, status in active.items() if status == 'LIKE'}
    days, deliberate, catalog = defaultdict(set), defaultdict(set), defaultdict(set)
    day = lambda at: datetime.fromtimestamp(at, zone).date().isoformat()
    exposures, selected, linked = {}, defaultdict(list), Counter()
    for row in plays:
        at, rid = row['at'], row['recording']
        if row['account'] != account or rid not in subjects:
            continue
        if row['play'] in onsets:
            selected[rid].append(at)
        if at < start:
            days[day(at)].add(subjects[rid])
            if row['play'] in onsets and active.get(rid) != 'DISLIKE':
                deliberate[day(at)].add(subjects[rid])
                seeds.add(rid)
        elif at + 600 <= until and active.get(rid) not in ('LIKE', 'DISLIKE') and rid not in seeds:
            exposures.setdefault(rid, row)
    for at, status, rid, user in actions:
        if user == account and rid in subjects and active.get(rid) == status == 'LIKE' and at < start:
            deliberate[day(at)].add(subjects[rid])
    repo = reader.rec_evidence
    for kind, links in [('album', repo.repository.album_memberships()),
                        ('playlist', repo.repository.playlist_memberships(excluded=repo._excluded_playlists()))]:
        for owner, key in links:
            catalog[kind, owner].add(key)
    groups = defaultdict(list)
    for rid, row in exposures.items():
        at = row['at']
        if any(t <= at for t, _ in future[rid]):
            continue
        outcomes = [s for t, s in future[rid] if at < t <= at + 600]
        status = outcomes[-1] if outcomes else None
        bound = False
        if status:
            linked['ten_minute_' + status] += 1
            if any(e['status'] == status and e['at'] <= at+600 for e in row['bound']):
                linked['bound_' + status] += 1
                bound = True
        back = at+7*86400 <= until and any(at+1800 < t <= at+7*86400 for t in selected[rid])
        groups[day(at)].append((rid, status, back, at+7*86400 <= until, bound and status == 'LIKE'))
    seeds = sorted(subjects[r] for r in seeds if r in subjects)
    graph = defaultdict(float)
    for neighbors in recording_neighbor_edges.neighbors_many(db, [ids[k] for k in seeds]).values():
        for rid, score, support in neighbors:
            graph[rid] = max(graph[rid], score * support)
    candidates = [subjects[rid] for group in groups.values() for rid, *_ in group]
    positions = {k:i for i,k in enumerate(candidates)}
    scores = dict(graph=percentile([graph[ids[k]] for k in candidates]))
    costs = {}
    albums = {k:v for k,v in catalog.items() if k[0]=='album'}
    for name, baskets in [('catalog', catalog), ('albums', albums), ('listening', days), ('deliberate', deliberate)]:
        (v, w), costs[name] = components([sorted(b) for b in baskets.values() if len(b)>1], seeds, candidates)
        scores[name+'_vectors'] = scores['graph'] + v
        scores[name+'_walk'] = scores['graph'] + w
        scores[name+'_both'] = scores['graph'] + v + w
    vectors = {k:np.frombuffer(blob, 'f4') for k, blob in embeddings.rows(db, 'rec_vectors')}
    center = np.mean([vectors[k] for k in seeds if k in vectors], axis=0) if any(k in vectors for k in seeds) else None
    scores['published_centroid'] = percentile([vectors[k] @ center if k in vectors and center is not None else 0
                                               for k in candidates])
    rows, returns, direct, common = [], [], [], []
    for date, group in groups.items():
        eligible = [e for e in group if graph[e[0]] > 0]
        for target, subset, column in [(rows, group, 1), (returns, [e for e in group if e[3]], 2),
                                       (direct, group, 4), (common, eligible, 1)]:
            if len(subset) < 2:
                continue
            index = [positions[subjects[item[0]]] for item in subset]
            target.append((date, [item[column] for item in subset], {k:v[index] for k,v in scores.items()}))
    arms = scorecard.experiment_report(reader, since, until, until)['live']
    return dict(coverage=coverage, rating_links=linked, seeds=len(seeds), explicit_starts=len(onsets),
                pairs=sum(len(labels) for _, labels, _ in rows), costs=costs,
                historical={k:{name:v.get(name) for name in ('impressions','clusters','assignment_provenance',
                    'open','start','completion','played','save')} for k,v in arms.items()},
                measures={k:dict(like=comparison(rows,k,'LIKE'), dislike=comparison(rows,k,'DISLIKE'),
                        bound=comparison(direct,k,True), within_graph=comparison(common,k,'LIKE'),
                        returns=comparison(returns,k,True), supported=int((v>0).sum()),
                        added=int(((v>0) & (scores['graph']==0)).sum())) for k,v in scores.items()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    tz = ZoneInfo('America/Costa_Rica')
    since, split, until = [datetime.fromisoformat(d).replace(tzinfo=tz).timestamp()
                           for d in ('2026-07-16', '2026-11-01', '2026-12-16')]
    path = args.directory/'observations.json'
    if not path.exists():
        path.write_text(json.dumps(capture(args.database, since, until, str(tz))))
    with snapshot(args.database) as reader:
        result = analyze(reader, json.loads(path.read_text()), split, tz)
    (args.directory/'ranking.json').write_text(json.dumps(result, indent=2))
    print(json.dumps(result['rating_links']))
