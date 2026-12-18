"""Compare visible choices, served sets and cross-surface transfer separately."""
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np

from .intent_evidence import read
from .intent_history import (DAY, Catalog, alternatives, day, history, local, placements, summarize)
from .intent_replay import position


CONTEXTS = ('hour','weekday','day_type','session_stage','listening_gap','previous_genre')


def contexts(m):
    stamp = local(m['offer'])
    return {**m['contexts'],'hour':stamp.hour//4,'weekday':stamp.weekday(),
            'day_type':'weekday' if stamp.weekday()<5 else 'weekend'}


def rates(training,options,field):
    """One unit of evidence per day and exposed category, with a neutral prior."""
    dates = defaultdict(list)
    for r in training:
        for i,o in enumerate(r['options']):
            dates[o[field],day(r['offer'])].append(int(i==r['picked']))
    total,n = Counter(),Counter()
    for (value,_),votes in dates.items():
        total[value] += sum(votes)/len(votes)
        n[value] += 1
    return np.array([(total[o[field]]+1)/(n[o[field]]+4) for o in options])


def card_scores(m,training,events):
    options = m['options']
    lane = rates(training,options,'lane')
    display = rates(training,options,'position')
    raw = dict(display=np.array([-o['position'] for o in options]),position=display,lane=lane)
    if all(v is not None for v in m['baseline']):
        raw['issued'] = np.array(m['baseline'])
    midnight = local(m['offer']).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    profiles = alternatives(events,midnight)
    for k in ('ratings','direct','flat','stage','cards'):
        raw[k] = np.array([sum(profiles[k].get(('genre',g.strip().casefold()),0.)
                               for g in o['genres'] if g)/max(1,len(o['genres'])) for o in options])
    # A chosen genre profile can break close position ties. Compare a fixed weight for every offer.
    raw['base'] = display+.1*raw['flat']
    situation = contexts(m)
    adjustments,covered = [],[]
    for k in CONTEXTS:
        if k not in situation:
            continue
        matched = [other for other in training if contexts(other).get(k)==situation[k]]
        if len({day(r['offer']) for r in matched})<2:
            continue
        correction = rates(matched,options,'lane')-lane
        adjustments.append(correction)
        raw['with_'+k] = raw['base']+correction
        covered.append(k)
    raw['context'] = raw['base']+(np.mean(adjustments,axis=0) if adjustments else 0.)
    return raw,covered


def menu_trials(data,events):
    menus = [r for r in data['menus'] if r['fmt']!='search']
    cases = []
    for m in menus:
        training = [r for r in menus if r['fmt']==m['fmt'] and day(r['at'])<day(m['offer'])]
        raw,covered = card_scores(m,training,events)
        j = m['picked']
        values = {k:position(v,j) for k,v in raw.items()}
        for k in CONTEXTS:
            values.setdefault('with_'+k,values['base'])
        # Test recorded incumbent scores on their common support only.
        scored = [i for i,v in enumerate(m['baseline']) if v is not None]
        subset = None
        if len(scored)>1 and j in scored:
            subset = {k:position(v[scored],scored.index(j)) for k,v in raw.items()}
            subset['issued'] = position([m['baseline'][i] for i in scored],scored.index(j))
        pair = [i for i,o in enumerate(m['options']) if o['lane'] in ('fresh','comfort')]
        rotated = None
        if len(pair)==2 and j in pair:
            rotated = {k:position(v[pair],pair.index(j)) for k,v in raw.items()}
        cases.append(dict(fmt=m['fmt'],day=day(m['offer']),values=values,subset=subset,covered=covered,
                          lane=m['options'][j]['lane'],rotated=rotated,
                          rendered=all(o['origin']=='rendered' for o in m['options'])))
    return cases


def link_lists(panels,actions):
    """Use one most recent unambiguous list per action. Never search further back for a better rank."""
    lookup = defaultdict(list)
    for panel in panels:
        for rid in {k for k,_ in panel['items'] if k is not None}:
            lookup[rid].append(panel)
    for e in actions:
        if e['source'] not in ('start','save','rating') or not e['vote']:
            continue
        matches = [p for p in lookup[e['id']] if 0<e['at']-p['at']<=DAY]
        if not matches:
            continue
        latest = max(p['at'] for p in matches)
        best = [p for p in matches if p['at']==latest]
        if len(best)==1:
            yield best[0],e


def list_trials(data,events,catalog):
    seen,cases = set(),[]
    for p,e in link_lists(data['panels'],events):
        key = (p['at'],p['surface'],p['lane'])
        items = [(rid,rank) for rid,rank in p['items'] if rid in catalog.index]
        ids = [rid for rid,_ in items]
        if key in seen or len(set(ids))!=len(ids) or len(ids)<2:
            continue
        seen.add(key)
        ix = [catalog.index[rid] for rid in ids]
        raw = catalog.scores(alternatives(events,p['at']),ix)
        raw['served'] = -np.array([rank for _,rank in items])
        values,_ = placements(raw,ids.index(e['id']),e['vote'])
        cases.append(dict(day=day(e['at']),source=e['source'],surface=p['surface'],lane=p['lane'],
                          lag=e['at']-p['at'],values=values,complete=len(items)==len(p['items'])))
    return cases


def report(songs,menus,lists):
    results = {}
    def add(key,rows,ref):
        if rows:
            results[key] = summarize(rows,ref)
    for target in ('ratings','requests'):
        rows = songs[target]
        for label,subset in [('all',rows),('last',[r for r in rows if r['day']>='2026-12-08']),
                             ('early',[r for r in rows if r['day']<'2026-12-08'])]:
            for ref in ('ratings','flat','svd'):
                add(f'{target}_{label}_vs_{ref}',subset,ref)
    for sign in (1,-1):
        add(f'sign_{sign}',[r for r in songs['ratings'] if r['sign']==sign],'svd')
    add('ratings_live',songs['ratings'],'live_ratings')
    add('requests_vs_weekly',songs['requests'],'weekly_direct')
    for key in ('period','seen','repeat','return_day','first','corroborated'):
        for value in sorted({r[key] for r in songs['requests']}):
            subset = [r for r in songs['requests'] if r[key]==value]
            add(f'{key}_{value}',subset,'ratings')
            add(f'{key}_{value}_vs_flat',subset,'flat')
    for fmt in ('mixes','albums'):
        rows = [r for r in menus if r['fmt']==fmt]
        add(fmt,rows,'base')
        add(fmt+'_display',rows,'display')
        add(fmt+'_rendered',[r for r in rows if r['rendered']],'base')
        add(fmt+'_context',[r for r in rows if r['covered']],'base')
        add(fmt+'_last',[r for r in rows if r['day']>='2026-12-08'],'base')
        add(fmt+'_issued',[dict(r,values=r['subset']) for r in rows if r['subset']],'issued')
        add(fmt+'_rotated',[dict(r,values=r['rotated']) for r in rows if r['rotated']],'base')
        for k in CONTEXTS:
            add(fmt+'_'+k,[r for r in rows if k in r['covered']],'base')
    add('lists',lists,'served')
    add('lists_complete',[r for r in lists if r['complete']],'served')
    add('lists_hour',[r for r in lists if r['lag']<=3600],'served')
    for field in ('surface','lane','source'):
        for name in sorted({r[field] for r in lists}):
            add(field+'_'+name,[r for r in lists if r[field]==name],'served')
    return results


def run(directory):
    data,facts = read(directory)
    events = history(facts,data)
    menus = menu_trials(data,events)
    lists = list_trials(data,events,Catalog(facts['catalog']))
    songs = json.loads((directory/'songs.json').read_text())
    summary = report(songs,menus,lists)
    first_rating = min(e['at'] for e in events if e['source']=='rating')
    summary['after_first_rating'] = summarize(
        [r for r in songs['requests'] if r['at']>first_rating],'ratings')
    (directory/'decisions.json').write_text(json.dumps(dict(menus=menus,lists=lists)))
    (directory/'summary.json').write_text(json.dumps(summary))
    print(Counter((r['surface'],r['source']) for r in lists))
    for k in ('requests_all_vs_ratings','ratings_all_vs_svd','mixes','albums','lists'):
        if k in summary:
            s = summary[k]
            print(k,s['n'],s['days'],{name:round(v['mean'],3) for name,v in s['methods'].items()})


if __name__=='__main__':
    import sys
    run(Path(sys.argv[1]))
