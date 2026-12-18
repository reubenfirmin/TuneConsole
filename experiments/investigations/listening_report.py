"""Matched comparisons for six offline listening experiments."""
import argparse
from collections import Counter, defaultdict
from fractions import Fraction
import json
from pathlib import Path

import numpy as np
from threadpoolctl import threadpool_limits

from .intent_evidence import read
from .intent_history import DAY, day
from .intent_inputs import digest
from .intent_replay import paired, position
from .listening_behavior import OUTCOMES, deduplicate, fit, midnight, outcomes, prepare, transfer


NEGATIVE = {'early','late','explicit','skull'}
SIGNALS = ('plays','days','replay','lists','complete','early','progress','like','skull','pause',
           'late','partial','explicit','placed','taken','same_list','rest','recent')


def split(rows, key):
    result = defaultdict(list)
    for r in rows:
        result[key(r)].append(r)
    return result


def describe(rows):
    result = dict(n=len(rows),dates=len({r['day'] for r in rows}),songs=len({r['id'] for r in rows}))
    for k in (*OUTCOMES,'pause','partial'):
        y = [v[k] for v in rows if k in v]
        if y:
            result[k] = dict(n=len(y),total=sum(y),mean=sum(y)/len(y))
    return result


def timing(rows):
    exits = [r for r in rows if 'seconds' in r]
    audio = [r for r in exits if 'audible' in r]
    error = [abs(r['elapsed']-r['audible']) for r in audio]
    return dict(exits=len(exits),counter_ahead=sum(r['raw_seconds']>r['elapsed']+45 for r in exits),
                matched=len(audio),median_error=float(np.median(error)) if error else None,
                agree=sum((r['elapsed']/r['duration']>=.85)==bool(r['complete']) for r in audio))


def summary(daily,reference):
    """Bootstrap dates with identical draws across arms, including unsupported ties."""
    if not daily:
        return {}
    names = list(daily[0])
    values = np.array([[d[k] for k in names] for d in daily])
    delta = values-values[:,names.index(reference),None]
    n = len(values)
    rng = np.random.default_rng(2726)
    weights = rng.multinomial(n,[1/n]*n,size=5000)/n
    bounds = np.quantile(weights@delta,[.025,.975],axis=0)
    return {k:dict(mean=float(values[:,i].mean()),delta=float(delta[:,i].mean()),
                   interval=bounds[:,i].tolist(),non_midpoint_dates=int((values[:,i]!=.5).sum()))
            for i,k in enumerate(names)}


def score(r,name,signals):
    sign = -1 if name in NEGATIVE else 1
    result = dict(neutral=0,order=-r['index']*sign,**r['pred'][name])
    if 'svd' in r:
        result.update(svd=r['svd']*sign,ppr=r['ppr']*sign,legacy=(r['svd']+r['ppr'])*sign)
    for k in ('archived','position','issued'):
        if k in r:
            result[k] = -r[k]*sign
    if signals:
        for k in SIGNALS:
            direction = -1 if k in NEGATIVE else 1
            result['raw_'+k] = r['x'][k]*direction*sign
        for level in ('artist','album','group','one','two','dated'):
            for k in ('complete','like','early','skull'):
                result[level+'_'+k] = r['x'][level+'_'+k]*(-1 if k in NEGATIVE else 1)*sign
    return result


def compare(rows,name,reference='neutral',session=True,signals=False):
    eligible = [r for r in rows if name in r and name in r['pred']]
    daily = defaultdict(list)
    scored = [score(r,name,signals) for r in eligible]
    if not scored:
        return {}
    keys = sorted(set.intersection(*(set(s) for s in scored)))
    matrix = np.array([[v[k] for k in keys] for v in scored])
    subjects = np.array([r['id'] for r in eligible])
    labels = np.array([r[name] for r in eligible])
    pools = split(range(len(eligible)),lambda i:eligible[i]['session'] if session else
                  (eligible[i]['day'],eligible[i]['source']))
    for indices in pools.values():
        ix = np.asarray(indices)
        left,right = np.triu_indices(len(ix),1)
        i,j = ix[left],ix[right]
        keep = (labels[i]!=labels[j])&(subjects[i]!=subjects[j])
        i,j = i[keep],j[keep]
        if len(i):
            diff = (matrix[i]-matrix[j])*np.sign(labels[i]-labels[j])[:,None]
            daily[eligible[i[0]]['day']].append(.5+.5*np.sign(diff))
    blocks = [np.vstack(groups) for groups in daily.values()]
    dates = [dict(zip(keys,block.mean(axis=0))) for block in blocks]
    return dict(n=len(labels),days=len(dates),pairs=sum(len(v) for v in blocks),
                methods=summary(dates,reference),
                decisive=dict(zip(keys,[int(x) for x in np.sum([np.sum(b!=.5,axis=0) for b in blocks],axis=0)]))
                if blocks else {})


def select(rows,method,balanced):
    # Stable track id breaks ties independently of the actual playback sequence.
    ordered = sorted(rows,key=lambda r:(-r['pred']['complete'][method],r['id']))
    if not balanced:
        return ordered[:5]
    first,rest,seen = [],[],set()
    for r in ordered:
        (rest if r['group'] in seen else first).append(r)
        seen.add(r['group'])
    return (first+rest)[:5]


def boards(rows):
    prior = defaultdict(set)
    daily = defaultdict(list)
    counts = Counter()
    for date,played in split(rows,lambda r:r['day']).items():
        candidates = {}
        for r in played:
            if r['source']!='album' and r['group'] and 'complete' in r['pred']:
                candidates.setdefault(r['id'],r)
        if len(candidates)<=5:
            continue
        metrics = defaultdict(dict)
        for name in ('pooled','interests','balanced'):
            picks = select(candidates.values(),'pooled' if name=='pooled' else 'interests',name=='balanced')
            groups = Counter(r['group'] for r in picks)
            metrics['groups'][name] = len(groups)
            metrics['largest'][name] = max(groups.values())/5
            metrics['artists'][name] = len({r['artist'] for r in picks}-{None})
            metrics['rested'][name] = sum(r['x']['rest']>=30 for r in picks)
            metrics['familiar'][name] = sum(r['x']['plays']>0 for r in picks)
            ids = {r['id'] for r in picks}
            metrics['repeated'][name] = len(prior[name]&ids)
            prior[name].update(ids)
            for k in OUTCOMES:
                y = [r[k] for r in picks if k in r]
                counts[name+'_'+k] += len(y)
                if y:
                    metrics[k][name] = sum(y)/len(y)
        for k,v in metrics.items():
            if len(v)==3:
                daily[k].append(dict(day=date,values=v))
    return dict(observations=counts,metrics={k:paired(v,'pooled') for k,v in daily.items()})


def menu_response(history):
    """Compare equivalent sums exactly before converting the final score to float."""
    recordings = split(history,lambda r:r['id'])
    total = Fraction()
    for items in recordings.values():
        measured = [r for r in items if 'complete' in r]
        total += Fraction(sum(r['complete']-r['early'] for r in measured),len(measured)+2)
    return float(total/(len(recordings)+1))


def menus(rows,facts,choices):
    result = defaultdict(list)
    for m in facts['mixes']:
        j = m['selected']
        ix = [i for i,s in enumerate(m['baseline']) if s is not None]
        if len(ix)<2 or j not in ix:
            continue
        groups = split([r for r in rows if r['ready']<midnight(m['at'])],lambda r:r['group'])
        history = [groups[m['groups'][i]] for i in ix]
        signals = [transfer(g) for g in history]
        values = dict(issued=[m['baseline'][i] for i in ix],plays=[len(g) for g in history],
                      response=[menu_response(g) for g in history],
                      signed=[s['like']-s['skull'] for s in signals])
        result['groups'].append(dict(day=day(m['at']),values={k:position(v,ix.index(j)) for k,v in values.items()}))
    artists = {r['id']:(r['artist'] or '').casefold() for r in facts['catalog']}
    for m in choices['menus']:
        if m['fmt']=='search':
            continue
        prior = [r for r in rows if r['ready']<midnight(m['offer'])]
        values = dict(display=[-o['position'] for o in m['options']])
        if all(s is not None for s in m['baseline']):
            values['issued'] = m['baseline']
        if m['fmt']=='albums':
            pool = split(prior,lambda r:artists[r['id']])
            evidence = [pool[(o['artist'] or '').casefold()] for o in m['options']]
            values['artist_plays'] = [len(h) for h in evidence]
            values['artist_response'] = [menu_response(h) for h in evidence]
        result[m['fmt']].append(dict(day=day(m['offer']),values={k:position(v,m['picked']) for k,v in values.items()}))
    return {k:paired(v,'issued' if k!='mixes' else 'display') for k,v in result.items()}


def fatigue(rows):
    last,groups = {},defaultdict(list)
    for r in rows:
        p = last.get(r['id'])
        if not p:
            name = 'first'
        elif r['session']==p['session']:
            name = 'session'
        elif r['day']==p['day']:
            name = 'today'
        elif r['at']-p['at']<7*DAY:
            name = 'week'
        elif r['at']-p['at']<30*DAY:
            name = 'month'
        else:
            name = 'rested'
        groups[name].append(r)
        last[r['id']] = r
    return {k:describe(v) for k,v in groups.items()}


def panels(rows,choices,until):
    """How often did a served track recur in later listening, by prior presentation?"""
    heard = split(rows,lambda r:r['id'])
    previous = defaultdict(set)
    counts = defaultdict(Counter)
    for p in sorted(choices['panels'],key=lambda p:p['at']):
        if p['surface']!='home' or p['at']+7*DAY>until:
            continue
        for i,rank in p['items']:
            if i is None:
                continue
            earlier = len(previous[i]-{day(p['at'])})
            previous[i].add(day(p['at']))
            k = ('repeat' if earlier else 'first')+('_front' if rank<=5 else '_back')
            later = [r for r in heard[i] if p['at']<r['at']<p['at']+7*DAY]
            counts[k]['served'] += 1
            if later:
                counts[k]['played'] += 1
                if 'complete' in later[0]:
                    counts[k]['measured'] += 1
                    counts[k]['completed'] += later[0]['complete']
    return counts


def run(data,facts,choices,mode):
    raw = data['rows']
    rows = [r.copy() for r in (raw if mode=='raw' else deduplicate(raw))
            if mode!='confirmed' or r['source']!='inferred']
    outcomes(rows,choices,facts['until'],min(v[0] for v in facts['actions']),
             data['next_since'])
    since = facts['since']
    if mode=='weekly':
        # Same Tuesday boundaries as the saved SVD and PageRank baskets.
        since = facts['folds'][0]['start']-12*7*DAY
        for r in rows:
            r['cut'] -= (r['cut']-since)%(7*DAY)
    prepare(rows,data,facts,choices['panels'])
    fit(rows,since,facts['until'])
    result = dict(total=describe(rows),fatigue=fatigue(rows))
    subsets = dict(all=rows,legacy=[r for r in rows if 'svd' in r and r['source']=='generated'])
    if mode=='main':
        result.update(timing=timing(rows),boards=boards(rows),menus=menus(rows,facts,choices),
                      panels=panels(rows,choices,facts['until']),
                      history={k:sum(bool(r['x'][k]) for r in rows) for k in rows[0]['x']},
                      sources={k:describe(v) for k,v in split(rows,lambda r:r['source']).items()})
        subsets.update(common=[r for r in subsets['legacy'] if r['modeled']],
                       later=[r for r in subsets['legacy'] if r['day']>='2026-12-08'],
                       audio=[r for r in subsets['legacy'] if 'audible' in r],
                       offered=[r for r in subsets['legacy'] if r['x']['offers']],
                       first_pass=[r for r in subsets['legacy'] if r.get('label')!='bounce'
                                   and not r.get('pause') and not r.get('ambiguous')],
                       album=[r for r in rows if r['source']=='album'],
                       exact=[r for r in subsets['legacy'] if not r.get('ambiguous',False)],
                       daily=rows,unseen=[r for r in rows if not r['x']['plays']])
        for field in ('position','issued','archived'):
            subsets[field] = [r for r in rows if field in r]
    for key,items in subsets.items():
        ref = ('legacy' if key in ('legacy','common','later','exact','audio','offered','first_pass') else
               key if key in ('position','issued','archived') else 'neutral')
        result[key] = {k:compare(items,k,ref,session=key!='daily',signals=mode=='main' and
                                key in ('all','daily','legacy','unseen')) for k in OUTCOMES}
    return result


def report(directory):
    choices,facts = read(directory/'choices')
    target = directory/'behavior-study'
    receipt = json.loads((target/'receipt.json').read_text())
    path = target/'inputs.json'
    if digest(path)!=receipt.pop('inputs') or receipt!=json.loads((directory/'choices/receipt.json').read_text()):
        raise ValueError('Different listening inputs')
    data = json.loads(path.read_text())
    with threadpool_limits(1):
        for mode in ('main','confirmed','raw','weekly'):
            result = run(data,facts,choices,mode)
            (target/(mode+'.json')).write_text(json.dumps(result,sort_keys=True,allow_nan=False))
            print(mode,result['total'],flush=True)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    report(parser.parse_args().directory)
