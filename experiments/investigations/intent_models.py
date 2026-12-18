"""Offline rating discrimination and candidate retrieval. No playlist or play-count features."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

import numpy as np
from scipy.stats import rankdata
from threadpoolctl import threadpool_limits

from .intent_inputs import load


def current(facts):
    keys = {r['key']: i for i,r in enumerate(facts['catalog'])}
    labels = {}
    for k,kind,_ in facts['state']:
        if k in keys:
            i = keys[k]
            labels[i] = min(labels.get(i,1), int(kind=='like'))
    return labels


def split(facts, start, stop):
    ids = {r['id']:i for i,r in enumerate(facts['catalog'])}
    zone = ZoneInfo(facts['timezone'])
    accounts = {a for _,_,_,a in facts['actions']}
    if len(accounts) != 1:
        raise ValueError('Freeze one account before comparing choices')
    train, test, days, seen = {}, {}, {}, set()
    for at, status, rid, account in facts['actions']:
        if rid not in ids or at >= stop:
            continue
        i = ids[rid]
        if at < start:
            seen.add(i)
            target = train
        elif i not in seen:
            target = test
            days[i] = datetime.fromtimestamp(at, zone).date().isoformat()
        else:
            continue
        if status == 'INDIFFERENT':
            target.pop(i, None)
        elif status in ('LIKE','DISLIKE'):
            target[i] = int(status=='LIKE')
    chosen = {ids[rid] for at,rid,a in facts['starts']
              if a in accounts and at < start and rid in ids and ids[rid] not in seen}
    return train, test, days, chosen, seen


def neighbors(matrix, seeds, *, count=5):
    indices = sorted(i for i in seeds if matrix[i].any())
    if not indices:
        return np.zeros(len(matrix))
    sim = matrix @ matrix[indices].T
    sim[indices, np.arange(len(indices))] = -np.inf
    width = min(len(indices),count)
    top = np.partition(sim, -width, axis=1)[:,-width:]
    valid = np.isfinite(top)
    return np.where(valid,top,0.).sum(axis=1) / np.maximum(1,valid.sum(axis=1))


def predict(matrix, train, chosen=()):
    from sklearn.ensemble import GradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.utils.class_weight import compute_sample_weight

    ix = [i for i in train if matrix[i].any()]
    y = np.array([train[i] for i in ix])
    likes = {i for i in ix if train[i]}
    start = perf_counter()
    positive = neighbors(matrix, likes)
    negative = neighbors(matrix, set(ix)-likes)
    scores = {'constant': np.zeros(len(matrix)), 'likes': positive, 'signed': positive-negative,
              'starts': neighbors(matrix, likes.union(chosen))}
    costs = {'neighbors_s': perf_counter()-start}
    if len(set(y)) == 2:
        weights = compute_sample_weight('balanced', y)
        for name,model in [('logistic', LogisticRegression(C=1., max_iter=500)),
                           ('trees', GradientBoostingClassifier(n_estimators=60, learning_rate=.05,
                            min_samples_leaf=5, max_depth=2, random_state=2726))]:
            start = perf_counter()
            model.fit(matrix[ix],y,sample_weight=weights)
            fitted = perf_counter()
            scores[name] = model.decision_function(matrix)
            costs[name] = dict(fit_s=fitted-start, score_s=perf_counter()-fitted)
    return scores, costs


def auc(y, prediction):
    n = int(y.sum())
    if not 0 < n < len(y):
        return None
    return float((rankdata(prediction)[y==1].sum()-n*(n+1)/2)/(n*(len(y)-n)))


def evaluate(labels, predictions, blocks):
    ix = list(labels)
    y = np.array([labels[i] for i in ix])
    groups = np.array([blocks[i] for i in ix])
    unique, inverse = np.unique(groups,return_inverse=True)
    rng = np.random.default_rng(2726)
    weights = rng.multinomial(len(unique),np.full(len(unique),1/len(unique)),size=2000)[:,inverse]
    positive, negative = weights[:,y==1], weights[:,y==0]
    den = positive.sum(axis=1)*negative.sum(axis=1)
    valid = den>0
    results = {}
    for name in dict.fromkeys(['likes', *predictions]):
        values = predictions[name]
        v = values[ix].astype(float)
        pairs = v[y==1,None] - v[None,y==0]
        wins = (pairs>0)+.5*(pairs==0)
        samples = ((positive @ wins)*negative).sum(axis=1)[valid]/den[valid]
        if name=='likes':
            baseline = samples
        result = dict(auc=auc(y,v), interval=np.quantile(samples,[.025,.975]).round(4).tolist() if len(samples) else None)
        if name not in ('constant','likes') and len(samples):
            result['delta_vs_likes'] = np.quantile(samples-baseline,[.025,.975]).round(4).tolist()
        results[name] = result
    return dict(likes=int(y.sum()), dislikes=len(y)-int(y.sum()), blocks=len(unique),
                valid_draws=int(valid.sum()), methods=results)


def interleave(first, second):
    from itertools import zip_longest
    return list(dict.fromkeys(i for pair in zip_longest(first,second) for i in pair if i is not None))


def graph_scores(matrix, edges, seeds):
    keep = np.zeros(len(matrix),bool)
    keep[list(seeds)] = True
    scores = np.zeros(len(matrix))
    for a,b in [(0,1),(1,0)]:
        mask = keep[edges[:,a]]
        np.maximum.at(scores, edges[mask,b], edges[mask,2]*edges[mask,3]/1e6)
    return scores


def retrieval(matrix, edges, seeds, excluded):
    scores = graph_scores(matrix, edges, seeds)
    content = neighbors(matrix,seeds,count=1)
    # Stable random tie order independent of catalog names and target labels.
    order = np.random.default_rng(2727).permutation(len(matrix))
    def rank(values):
        return [int(i) for i in order[np.argsort(-values[order],kind='stable')]
                if values[i]>0 and i not in excluded and i not in seeds]
    graph, cosine = rank(scores), rank(content)
    return dict(graph=graph, content=cosine, union=interleave(graph,cosine))


def reach(catalog, matrix, methods, labels, seeds):
    artists = {catalog[i]['credit'] for i in seeds}
    def measures(items):
        return dict(n=len(items), artists=len({catalog[i]['credit'] for i in items}-{None}),
                    new_artist=sum(catalog[i]['credit'] not in artists for i in items),
                    likes=sum(labels.get(i)==1 for i in items),dislikes=sum(labels.get(i)==0 for i in items),
                    discovery_only=sum(not catalog[i]['library'] for i in items),
                    missing_content=sum(not matrix[i].any() for i in items))
    return {k:{str(n):measures(v[:n]) for n in (100,500,None)} for k,v in methods.items()}


def artist_check(facts, matrix, labels):
    from sklearn.model_selection import StratifiedGroupKFold
    catalog = facts['catalog']
    artist = {i:row['credit'] or 0 for i,row in enumerate(catalog)}
    ix = np.array([i for i in labels if matrix[i].any()])
    folds = StratifiedGroupKFold(n_splits=5,shuffle=True,random_state=2726)
    combined, results = {}, []
    for a,b in folds.split(ix,[labels[i] for i in ix],[artist[i] for i in ix]):
        assert {artist[i] for i in ix[a]}.isdisjoint(artist[i] for i in ix[b])
        prediction,_ = predict(matrix, {i:labels[i] for i in ix[a]})
        for k,v in prediction.items():
            combined.setdefault(k,np.zeros(len(matrix)))[ix[b]] = v[ix[b]]
        results.append({k:auc(np.array([labels[i] for i in ix[b]]),v[ix[b]]) for k,v in prediction.items()})
    return results, evaluate({i:labels[i] for i in ix},combined,artist)


def assess(facts, matrix, edges):
    catalog = facts['catalog']
    output = dict(current=dict(state=len(facts['state']),matched=len(current(facts)),
                               catalog=len(matrix),features=matrix.shape[1], missing=int((~matrix.any(axis=1)).sum())))
    def cutoff(day):
        return datetime.fromisoformat('2026-12-'+day).replace(tzinfo=ZoneInfo(facts['timezone'])).timestamp()
    for key,begin,end in [('first','01','08'),('confirm','08','16')]:
        train,test,days,chosen,seen = split(facts,cutoff(begin),cutoff(end))
        scored = {i:y for i,y in test.items() if matrix[i].any()}
        scores,costs = predict(matrix,train,chosen)
        result = dict(training=Counter(train.values()), test=Counter(test.values()), starts=len(chosen),
                      time=costs, evaluation=evaluate(scored,scores,days))
        for with_choices in (False,True):
            seeds = {i for i,y in train.items() if y}
            if with_choices:
                seeds.update(chosen)
            start = perf_counter()
            methods = retrieval(matrix,edges,seeds,seen|chosen)
            eligible = {i:y for i,y in test.items() if i not in chosen}
            result['plus_choices' if with_choices else 'likes'] = dict(
                elapsed_s=perf_counter()-start, targets=Counter(eligible.values()),
                measures=reach(catalog,matrix,methods,eligible,seeds),
                overlap500=len(set(methods['graph'][:500]) & set(methods['content'][:500])))
        output[key] = result
    labels = current(facts)
    output['artist_folds'], output['artist_holdout'] = artist_check(facts,matrix,labels)
    local = current(dict(facts,state=[r for r in facts['state'] if r[2]!='sync']))
    _, output['without_sync'] = artist_check(facts,matrix,local)
    output['current']['training'] = Counter(labels.values())
    seeds = {i for i,y in labels.items() if y}
    methods = retrieval(matrix,edges,seeds,set(labels))
    output['current']['retrieval'] = reach(catalog,matrix,methods,{},seeds)
    return output


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    args = parser.parse_args()
    with threadpool_limits(1):
        report = assess(*load(args.directory))
    (args.directory/'models.json').write_text(json.dumps(report,indent=2))
    for name in ('first','confirm','artist_holdout'):
        print(name,report[name].get('evaluation',report[name]))
