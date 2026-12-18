"""Matched preference comparisons on one fixed, groomed musical landscape."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

import numpy as np
from scipy.sparse import csr_matrix
from scipy.stats import rankdata
from threadpoolctl import threadpool_limits

from yt_playlist.rec import (choice_attribution, content_model, embedding_training, embedding_vectors,
                             evidence_baskets, ppr, rec_params, taste_context)
from yt_playlist.repos import live_group_queries
from .intent_inputs import digest, rating_inputs
from .intent_models import auc, neighbors, predict, split
from .recommendation_audit import visible_options
from .recommendation_library import snapshot


def mix_choices(observations):
    offers = {m['id']:m for m in observations['menus'] if m['format']=='mixes'}
    events = choice_attribution.observed_responses(observations['events'], observations['until'])
    grouped = choice_attribution.by_offer(events)
    seen, counts, choices = set(), Counter(), []
    for decision in choice_attribution.actions(offers, events, observations['horizon']):
        menu, choice = decision['offer'], decision['choice']
        if choice['kind']!='choice' or menu['id'] in seen:
            continue
        seen.add(menu['id'])
        shown = visible_options(menu, choice, grouped[menu['id']])
        picked = choice['option_id']
        if (picked not in shown or max(menu['observed_at'], menu.get('context_at') or 0)>choice['at']
                or len(shown)<2):
            counts['visibility'] += 1
            continue
        groups = {o['id']:o['group_id'] for o in menu['options'] if o.get('group_id')}
        if not groups or picked not in groups:
            counts['ungrouped_offer' if not groups else 'ungrouped_pick'] += 1
            continue
        candidates = [k for k in shown if k in groups]
        if len(candidates)<2:
            counts['no_alternative'] += 1
            continue
        captured = (menu.get('recurring') or {}).get('options', {})
        baseline = [captured.get(k,{}).get('baseline') for k in candidates]
        counts['included'] += 1
        choices.append(dict(at=menu['at'], selected=candidates.index(picked), baseline=baseline,
                            groups=[groups[k] for k in candidates]))
    return choices, counts


def music_inputs(reader):
    repo = reader.rec_evidence.repository
    facets = [dict(r) for r in repo.content_facets()]
    return (facets, repo.album_memberships(), repo.artist_memberships(),
            reader.genres.feature_axes({r['genre'] for r in facets if r['genre']}))


def musical_baskets(content, spec):
    facets, albums, artists, axes = content
    years = {r['key']:r['year'] for r in facets}
    other = evidence_baskets.split_grouped(albums, spec, years, cap=30)
    other += evidence_baskets.split_grouped(artists, spec, years, cap=evidence_baskets.ARTIST_CAP)
    other += evidence_baskets.content(facets, spec, axes)
    return embedding_training.canonical_baskets(other)


def dated(reader, start, stop, catalog, content):
    evidence = reader.rec_evidence
    repo = evidence.repository
    safe = repo.unchanged_playlists(start) - evidence._excluded_playlists()
    memberships = repo.playlist_memberships(included=safe)
    known = repo.dated_keys(start) | {key for _,key in memberships}
    activity = evidence.evaluation_listening(start)
    sessions = sorted({((a,day),key) for a,key,day,_ in activity})
    known.update(key for _,key in sessions)
    eligible = sorted(known & evidence.eligible_keys() & catalog)
    spec = set(eligible)
    playlists = evidence_baskets.grouped(memberships, spec)
    baskets = playlists + evidence_baskets.grouped(sessions, spec, cap=120)
    return dict(start=start, stop=stop, eligible=eligible, days=Counter(k for _,k in sessions if k in spec),
                playlists=embedding_training.canonical_baskets(playlists),
                baskets=embedding_training.canonical_baskets(baskets),
                extra=musical_baskets(content,spec))


def capture(reader, obs):
    facts, _ = rating_inputs(reader, obs)
    library = {r['key'] for r in facts['catalog'] if r['library']}
    group = live_group_queries.member_keys(reader.conn)
    for r in facts['catalog']:
        r['group'] = group.get(r['key'])
    data = embedding_vectors.content_inputs(reader)
    axes = reader.genres.feature_axes({g for g,_ in data.content.values() if g})
    facts.update(dim=int(reader.settings.get_setting('rec_dim') or embedding_training.DIM), content=data, axes=axes,
                 params={k:rec_params.get_param(reader,'ppr_'+k) for k in ('alpha','iters','tol','rank_depth')})
    facts['edges'] = [tuple(t) for t in reader.conn.execute(
        'SELECT recording_a_id,recording_b_id,likeness*evidence_support,scored_at '
        'FROM recording_neighbor_edges ORDER BY recording_a_id,recording_b_id')]
    facts['mixes'],facts['mix_counts'] = mix_choices(obs)
    content = music_inputs(reader)
    first = datetime(2026,10,20,tzinfo=ZoneInfo(facts['timezone'])).timestamp()
    cutoffs = [first+7*86400*i for i in range(8)] + [facts['until']]
    facts['folds'] = [dated(reader,a,b,library,content) for a,b in zip(cutoffs,cutoffs[1:])]
    return facts


def freeze(database, observations, directory):
    directory.mkdir(exist_ok=False,parents=True)
    with snapshot(database) as reader:
        facts = capture(reader,json.loads(observations.read_text()))
    path = directory/'replay.json'
    path.write_text(json.dumps(facts))
    receipt = dict(observations=digest(observations), data=digest(path))
    (directory/'receipt.json').write_text(json.dumps(receipt))
    print(receipt, facts['mix_counts'], facts['dim'], len(facts['edges']))


def load(directory):
    path = directory/'replay.json'
    if digest(path)!=json.loads((directory/'receipt.json').read_text())['data']:
        raise ValueError('Changed replay inputs')
    return json.loads(path.read_text())


def content_vectors(facts, eligible):
    _, facets, audio, policy = facts['content']
    def subset(values):
        return {k:v for k,v in values.items() if k in eligible}
    raw = content_model.ContentInputs(sorted(eligible),subset(facets),subset(audio),policy)
    encoded = content_model.build_library_content(raw,genre_axes=facts['axes'])
    indices = {r['key']:i for i,r in enumerate(facts['catalog'])}
    matrix = np.zeros((len(indices),encoded.matrix.shape[1]),dtype='f4')
    matrix[[indices[k] for k in encoded.keys]] = encoded.matrix
    return matrix / np.maximum(np.linalg.norm(matrix,axis=1,keepdims=True),1e-9)


def percentile(values):
    """Rank observed scores only. An unavailable prediction receives the midpoint."""
    valid = np.isfinite(values)
    out = np.full(len(values),.5)
    if valid.sum()>1:
        out[valid] = (rankdata(values[valid])-1)/(valid.sum()-1)
    return out


def svd_scores(facts, fold, baskets):
    keys, matrix = embedding_training.build_vectors_from_baskets(baskets, dim=facts['dim'])
    idx = {k:i for i,k in enumerate(keys)}
    lists = [(str(j),j,[idx[k] for k in group if k in idx])
             for j,group in enumerate(fold['playlists'])]
    stats = {j:(None,sum(fold['days'].get(keys[i],0) for i in indices)) for _,j,indices in lists}
    taste = taste_context._centroids_from_playlist_rows(matrix,lists,stats)
    if taste:
        values = taste.allocated_scores(matrix)
    else:
        heard = [idx[k] for k in fold['days'] if k in idx]
        values = matrix @ matrix[heard].mean(axis=0) if heard else np.zeros(len(keys))
    svd = {k:v for k,v,row in zip(keys,values,matrix) if row.any()}
    return np.array([svd.get(r['key'],np.nan) for r in facts['catalog']])


def collaborative(facts, fold, members, rich):
    baskets = fold['baskets'] + (fold['extra'] if rich else [])
    vector = svd_scores(facts,fold,baskets)
    params = facts['params']
    transition = ppr.transition_from_baskets(baskets)
    ranks = ppr.rankings_from_members(members,transition,alpha=params['alpha'],iters=int(params['iters']),
                                       tol=params['tol'],depth=int(params['rank_depth']))
    positions = {(g,k):1/(1+i) for g,order in ranks.items() for i,k in enumerate(order)}
    rows = facts['catalog']
    idx = transition[2]
    walk = np.array([positions.get((r['group'],r['key']),0.) if r['key'] in idx and r['group']
                     else np.nan for r in rows])
    return vector,walk


def affinities(rows, labels, field):
    signed, volume = Counter(), Counter()
    for i,y in labels.items():
        key = rows[i][field]
        if key is not None:
            signed[key] += 2*y-1
            volume[key] += 1
    return {k:signed[k]/(n+2) for k,n in volume.items()}


def intent(rows, labels, matrix):
    artists = affinities(rows,labels,'credit')
    groups = affinities(rows,labels,'group')
    artist = np.array([artists.get(r['credit'],0.) for r in rows])
    group = np.array([groups.get(r['group'],0.) for r in rows])
    close = neighbors(matrix,{i for i,y in labels.items() if y})
    close[~matrix.any(axis=1)] = np.nan
    return dict(artist=artist,group=group,intent=(artist+group)/2,likes=close)


def interventions(facts):
    """Remove real source baskets independently, retaining scope, identities and music."""
    from .intent_models import artist_check, current
    rows = facts['catalog']
    fold = facts['folds'][-1]
    eligible = set(fold['eligible'])
    train,_,_,_,seen = split(facts,fold['start'],fold['stop'])
    labels = {i:y for i,y in train.items() if rows[i]['key'] in eligible}
    remaining = [i for i,r in enumerate(rows) if r['key'] in eligible and i not in seen]
    sessions = list(fold['baskets'])
    for basket in fold['playlists']:
        sessions.remove(basket)
    ratings = dict(labels)
    for i in np.random.default_rng(2728).permutation([i for i,y in labels.items() if y])[:len(labels)//10]:
        del ratings[i]
    variants = dict(original=fold,
                    without_playlists=dict(fold,baskets=sessions,playlists=[]),
                    without_plays=dict(fold,baskets=fold['playlists'],days={}),
                    fewer_likes=fold)
    output, large = {}, {}
    for name,inputs in variants.items():
        explicit = ratings if name=='fewer_likes' else labels
        x = content_vectors(facts,set(inputs['eligible']))
        scores = intent(rows,explicit,x)
        scores['svd'] = svd_scores(facts,inputs,inputs['baskets']+inputs['extra'])
        vectors = {k:percentile(v[remaining]) for k,v in scores.items()}
        if name=='original':
            base = vectors
        output[name] = {k:int((~np.isclose(v,base[k])).sum()) for k,v in vectors.items()}
        large[name] = {k:int((np.abs(v-base[k])>=.05).sum()) for k,v in vectors.items()}
    x = content_vectors(facts,{r['key'] for r in rows if r['library']})
    _,artists = artist_check(facts,x,current(facts))
    return dict(changed=output,at_least_five_points=large,n=len(remaining),artists=artists)


def ranks(scores, ix):
    scaled = {k:percentile(v[ix]) for k,v in scores.items()}
    for prefix in ('','rich_'):
        scaled[prefix+'combined'] = (scaled[prefix+'svd']+scaled[prefix+'ppr'])/2
    scaled['blend'] = (scaled['intent']+scaled['likes'])/2
    scaled['local_music'] = break_ties(scaled['local'],scaled['music_svd'])
    return scaled


def break_ties(local, music):
    """Break equal graph scores only. A music percentile cannot reverse a preference."""
    return percentile(rankdata(local, method='dense') + .5*music)


def musical_neighbors(rows, baskets, dim, labels):
    keys,music = embedding_training.build_vectors_from_baskets(baskets, dim=dim)
    vectors = np.zeros((len(rows),music.shape[1]),dtype='f4')
    mapping = {r['key']:i for i,r in enumerate(rows)}
    if keys:
        vectors[[mapping[k] for k in keys]] = music
    scores = neighbors(vectors,{i for i,y in labels.items() if y})
    scores[~vectors.any(axis=1)] = np.nan
    return scores


def graph_support(edges, ids, labels, size, cutoff=None):
    """Read the listener's votes over fixed symmetric likeness links."""
    left, right, weights = [], [], []
    for a,b,weight,at in edges:
        if a in ids and b in ids and (cutoff is None or at<cutoff):
            left.append(ids[a])
            right.append(ids[b])
            weights.append(weight)
    links = csr_matrix((weights,(left,right)), shape=(size,size))
    links = links + links.T
    degree = np.asarray(links.sum(axis=1)).ravel()
    votes = np.zeros(size)
    for i,y in labels.items():
        votes[i] = 2*y-1
    normalizer = np.where(degree>0,degree,1.)
    first = (links @ votes)/normalizer
    second = (links @ first)/normalizer
    return degree, (first+second)/2


def position(values, index):
    return float((rankdata(values)[index]-1)/(len(values)-1))


def hit(values, index, budget):
    """Expected shortlist inclusion with uniform tie order, including missing predictions."""
    ahead = int((values>values[index]).sum())
    tied = int((values==values[index]).sum())
    return max(0.,min(1.,(budget-ahead)/tied))


def exposure_pools(facts,fold,plays,ix,test,days):
    account, = {r[3] for r in facts['actions']}
    zone = ZoneInfo(facts['timezone'])
    ids = {facts['catalog'][i]['id']:i for i in ix}
    exposures = defaultdict(set)
    matched = defaultdict(set)
    actions = {ids[rid]:at for at,status,rid,a in facts['actions']
               if rid in ids and fold['start']<=at<fold['stop'] and a==account}
    for play in plays:
        t = play['played_at']
        i = ids.get(play['recording_id'])
        if i is None or play['account_id']!=account or not fold['start']<=t<fold['stop']:
            continue
        day = datetime.fromtimestamp(t,zone).date().isoformat()
        exposures[day].add(i)
        if i in test and day==days[i] and t<actions[i]<=t+600:
            matched[day].add(i)
    return [(sorted(exposures[d]),targets) for d,targets in matched.items()]


def assess_fold(facts,fold,plays):
    rows = facts['catalog']
    train,test,days,_,seen = split(facts,fold['start'],fold['stop'])
    eligible = set(fold['eligible'])
    earlier = {i:y for i,y in train.items() if rows[i]['key'] in eligible}
    ix = [i for i,r in enumerate(rows) if r['key'] in eligible and i not in seen]
    members, groups = defaultdict(list),defaultdict(list)
    for i,r in enumerate(rows):
        if r['key'] in eligible and r['group']:
            members[r['group']].append(r['key'])
            if i not in seen:
                groups[r['group']].append(i)
    matrix = content_vectors(facts,eligible)
    scores = intent(rows,earlier,matrix)
    scores['neutral'] = np.zeros(len(rows))
    ids = {rows[i]['id']:i for i,r in enumerate(rows) if r['key'] in eligible}
    for prefix,cutoff in [('',None),('dated_',fold['start'])]:
        scores[prefix+'graph'],scores[prefix+'local'] = graph_support(
            facts['edges'],ids,earlier,len(rows),cutoff)
    for rich in (False,True):
        prefix = 'rich_' if rich else ''
        scores[prefix+'svd'],scores[prefix+'ppr'] = collaborative(facts,fold,members,rich)
    scores['music_svd'] = musical_neighbors(rows,fold['extra'],facts['dim'],earlier)
    models,_ = predict(matrix,earlier)
    for key in ['logistic','trees','signed']:
        scores[key] = models.get(key,np.full(len(rows),np.nan))
        scores[key][~matrix.any(axis=1)] = np.nan
    common = {i for i in ix if all(np.isfinite(scores[k][i]) for k in ('svd','rich_svd','likes','ppr'))}
    results = []
    tests = [('catalog',[(ix,test)]),('within',[(v,test) for v in groups.values()]),
             ('common',[(v,test) for v in groups.values()]),
             ('heard',exposure_pools(facts,fold,plays,ix,test,days))]
    for scope,pools in tests:
        for items,targets in pools:
            if scope=='common':
                items = [i for i in items if i in common]
            if len(items)<2 or set(targets).isdisjoint(items):
                continue
            values = ranks(scores,items)
            rank = {k:rankdata(-v) for k,v in values.items()}
            for j,i in enumerate(items):
                if i not in targets:
                    continue
                budgets = (100,500) if scope=='catalog' else (3,)
                hits = {b:{k:hit(v,j,b) for k,v in values.items()} for b in budgets}
                results.append(dict(scope=scope,day=days[i],i=i,y=test[i],n=len(items),hits=hits,
                                    values={k:float(v[j]) for k,v in values.items()},
                                    rank={k:float(v[j]) for k,v in rank.items()}))
    choices = []
    weights = affinities(rows,earlier,'group')
    for case in facts['mixes']:
        if not fold['start']<=case['at']<fold['stop']:
            continue
        options, j = case['groups'],case['selected']
        signals = dict(display=list(reversed(range(len(options)))), neutral=[0]*len(options),
                       size=[len(members.get(g,())) for g in options], group=[weights.get(g,0.) for g in options])
        if None not in case['baseline']:
            signals['issued'] = case['baseline']
            signals['adjusted'] = [v*(1+w) for v,w in zip(case['baseline'],signals['group'])]
        day = datetime.fromtimestamp(case['at'],ZoneInfo(facts['timezone'])).date().isoformat()
        choices.append(dict(day=day,missing=sum(g not in members for g in options),
                            values={k:position(v,j) for k,v in signals.items()}))
    return dict(start=fold['start'], training=Counter(earlier.values()), targets=Counter(test.values()),
                candidates=len(ix), common=len(common), choices=choices, results=results)


def replay(directory,observations):
    facts = load(directory)
    if digest(observations)!=json.loads((directory/'receipt.json').read_text())['observations']:
        raise ValueError('Changed exposure source')
    plays = json.loads(observations.read_text())['plays']
    results = []
    for fold in facts['folds']:
        start = perf_counter()
        result = assess_fold(facts,fold,plays)
        print(fold['start'],result['training'],len(result['results']),round(perf_counter()-start,2),flush=True)
        results.append(result)
    (directory/'outcomes.json').write_text(json.dumps(results))


def paired(rows, reference):
    """One mean per date. Resample paired dates together for every arm."""
    days = sorted({r['day'] for r in rows})
    names = sorted(set.intersection(*(set(r['values']) for r in rows)))
    daily = np.array([[np.mean([r['values'][k] for r in rows if r['day']==d])
                       for k in names] for d in days])
    draws = np.random.default_rng(2726).integers(len(days),size=(5000,len(days)))
    summary = {}
    for j,k in enumerate(names):
        delta = daily[:,j]-daily[:,names.index(reference)]
        summary[k] = dict(mean=float(daily[:,j].mean()), delta=float(delta.mean()),
                          wins=int((delta>0).sum()), losses=int((delta<0).sum()),
                          interval=np.quantile(delta[draws].mean(axis=1),[.025,.975]).tolist(),
                          omit_day_min=float((delta.sum()-delta.max())/(len(delta)-1)) if len(delta)>1 else None)
    return dict(n=len(rows), days=len(days), reference=reference, methods=summary)


def measure(results, reference='svd'):
    cases = []
    for row in results:
        values = {k:(row['n']-v)/(row['n']-1) for k,v in row['rank'].items()}
        cases.append(dict(day=row['day'],values={k:v if row['y'] else 1-v for k,v in values.items()}))
    summary = paired(cases,reference)
    y = np.array([r['y'] for r in results])
    for k,method in summary['methods'].items():
        method['auc'] = auc(y,np.array([r['values'][k] for r in results]))
        method['hits'] = {b:sum(r['hits'][b][k] for r in results) for b in results[0]['hits']}
    return summary


def report(directory):
    folds = json.loads((directory/'outcomes.json').read_text())
    summary = {}
    for name,subset in [('all',folds),('warm',folds[1:]),('early',folds[1:6]),
                        ('first',folds[-2:-1]),('last',folds[-1:])]:
        for scope in ('within','common','catalog','heard'):
            rows = [r for f in subset for r in f['results'] if r['scope']==scope]
            for target,value in [('signed',None),('likes',1),('dislikes',0)]:
                items = [r for r in rows if value is None or r['y']==value]
                if items:
                    summary[f'{name}_{scope}_{target}'] = measure(items)
    choices = [r for f in folds for r in f['choices']]
    summary['mixes'] = paired(choices,'neutral')
    for name,subset in [('issued',[r for r in choices if 'issued' in r['values']]),
                        ('known',[r for r in choices if 'issued' in r['values'] and not r['missing']])]:
        if subset:
            summary[name] = paired(subset,'issued')
    for scope in ('within','common','catalog','heard'):
        rows = [r for fold in folds for r in fold['results'] if r['scope']==scope]
        if rows:
            summary[scope+'_vs_combined'] = measure(rows,'combined')
    (directory/'comparisons.json').write_text(json.dumps(summary,indent=2))
    for name in ('all_within_signed','all_catalog_signed','issued'):
        print(name,summary[name]['n'],{k:round(v['mean'],3) for k,v in summary[name]['methods'].items()})


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--capture',nargs=2,type=Path,metavar=('DATABASE','OBSERVATIONS'))
    parser.add_argument('--report',action='store_true')
    parser.add_argument('--interventions',action='store_true')
    parser.add_argument('--observations',type=Path)
    args = parser.parse_args()
    with threadpool_limits(1):
        if args.capture:
            freeze(*args.capture,args.directory)
        elif args.report:
            report(args.directory)
        elif args.interventions:
            output = interventions(load(args.directory))
            (args.directory/'interventions.json').write_text(json.dumps(output,indent=2))
            print(output['n'],output['changed'])
        elif args.observations:
            replay(args.directory,args.observations)
            report(args.directory)
        else:
            parser.error('Use --capture, --observations or --report')
