"""Forward selection tests on the frozen behavioral observations."""
import argparse
from collections import Counter, defaultdict
from heapq import heappop, heappush
import json
from math import comb
from pathlib import Path

import numpy as np
from scipy.stats import rankdata

from .intent_evidence import menu_rows, read
from .intent_history import DAY, day
from .intent_inputs import digest
from .intent_replay import hit, mix_choices, paired, position
from .listener_calibration import Rates, features, source_rows
from .listening_behavior import deduplicate, midnight, outcomes
from .listening_inputs import capture as playback
from .recommendation_audit import capture as audit
from .recommendation_library import snapshot


def inputs(directory):
    receipt = json.loads((directory/'calibration/receipt.json').read_text())
    sample = directory/'calibration/sample.json'
    data = directory/'behavior-study/inputs.json'
    if (digest(sample)!=receipt['sample'] or digest(data)!=receipt['inputs']
            or receipt['data']!=digest(directory/'replay.json')
            or receipt['evidence']!=digest(directory/'choices/evidence.json')):
        raise ValueError('Changed selection inputs')
    choices,facts = read(directory/'choices')
    return json.loads(sample.read_text()),json.loads(data.read_text()),choices,facts,receipt


def freeze(directory,database):
    _,_,_,facts,receipt = inputs(directory)
    start = facts['until']
    end = start+16*3600+55*60
    observed = audit(database,start,end,facts['timezone'])
    with snapshot(database) as reader:
        actions = [tuple(v) for v in reader.conn.execute("""
            SELECT a.at,a.status,coalesce(r.redirect_recording_id,r.id),a.account_id
            FROM confirmed_rating_actions a LEFT JOIN track_sources s ON a.video_id=s.video_id
            LEFT JOIN recordings r ON s.recording_id=r.id
            WHERE a.source IN ('api','action') AND a.at>=? AND a.at<? ORDER BY a.at,a.id""",(start,end))]
        data = playback(reader,observed,dict(facts,actions=facts['actions']+actions),include_ordinary=True)
        menus,_ = menu_rows(reader,database,observed)
    rows = list(deduplicate(data['rows']))
    outcomes(rows,dict(actions=[],menus=[]),end,start,start)
    for r in rows:
        if 'complete' not in r:
            r.pop('continue',None)
    mixes,_ = mix_choices(observed)
    frozen = dict(rows=rows,counts=data['counts'],mixes=mixes,menus=menus,until=end,issued=data['issued'])
    path = directory/'selection'
    path.mkdir(exist_ok=False)
    extra = path/'extra.json'
    extra.write_text(json.dumps(frozen,sort_keys=True,allow_nan=False))
    (path/'receipt.json').write_text(json.dumps(dict(receipt,extra=digest(extra))))
    print(data['counts'],len(rows),len(mixes),len(menus))


SIGNS = dict(complete=1,like=1,early=-1,late=-1,skull=-1,**{'return':1})


def accepted(r):
    if all(k in r for k in ('complete','like','skull')):
        return int((r['complete'] or r['like']) and not r['skull'])


def contrasts(rows,x):
    """One difference in mean ranks per observed response per session."""
    for name,sign in (('complete',1),('like',1),('skull',-1)):
        yes = [i for i,r in enumerate(rows) if r.get(name)==1]
        no = [i for i,r in enumerate(rows) if r.get(name)==0]
        if yes and no:
            yield name,sign*(x[yes].mean(axis=0)-x[no].mean(axis=0))


class Listener:
    """Walk dates once. Queue delayed targets and retain the original prediction."""
    def __init__(self):
        self.models = {k:Rates() for k in (*SIGNS,'accepted')}
        self.history = defaultdict(dict)
        self.pending = []
        self.seen = set()
        self.marks = {}
        self.counts = Counter()
        self.differences = defaultdict(lambda:defaultdict(list))

    def advance(self,cut):
        while self.pending and self.pending[0][0]<cut:
            _,_,k,payload = heappop(self.pending)
            if k=='history':
                r = payload
                self.history[r['id']][r['cut']] = r
                for field in ('artist','group'):
                    if r[field] is not None:
                        self.counts[field,r[field],r['cut']] = 1
                for at,status in r['marks']:
                    if at>=self.marks.get(r['id'],(0,None))[0]:
                        self.marks[r['id']] = (at,status)
            elif k=='contrasts':
                date,items = payload
                for name,delta in items:
                    self.differences[name][date].append(delta)
            else:
                self.models[k].observe(*payload)

    def compare(self,candidates,cut):
        rows,scores = zip(*candidates)
        raw = [[s[k] for k in (*SIGNS,'dates')] for s in scores]
        x = (rankdata(raw,axis=0)-1)/(len(rows)-1)
        evidence = [np.mean([np.mean(items,axis=0) for items in days.values()],axis=0)
                    for days in self.differences.values()]
        weights = np.mean(evidence,axis=0) if evidence else np.zeros(x.shape[1])
        for s,v in zip(scores,x@weights):
            s['learned'] = round(float(v),12)
        # Commit the outcome differences only after the last observation.
        ready = max(r['ready'] for r in rows)
        heappush(self.pending,(ready,rows[0]['session'],'contrasts',(cut,list(contrasts(rows,x)))))

    def enqueue(self,i,r):
        heappush(self.pending,(r['ready'],i,'history',r))
        x = features(r,list(self.history[r['id']].values()))
        date = int(r['cut']//DAY)
        for name,m in self.models.items():
            key = r['cut'],r['id'],name
            if name not in r or key in self.seen:
                continue
            self.seen.add(key)
            ready = r['mature'] if name=='return' else r['ready']
            heappush(self.pending,(ready,i,name,(x,r[name],m.predict(x,date),date)))

    def scores(self,item,cut,level=None):
        if level:
            value = item[level]
            x = {level:value}
            count = sum(v for (k,i,_),v in self.counts.items() if k==level and i==value)
        else:
            history = self.history[item['id']]
            x = features(item,list(history.values()))
            count = len(history)
        # All estimates equal the half-event prior before the first response.
        cold = dict.fromkeys(('adaptive','artist_blend','responsive','group12','group_week'),.5)
        forecasts = {k:m.predict(x,int(cut//DAY)) if m.counts else cold
                     for k,m in self.models.items()}
        def net(method):
            return sum(sign*forecasts[k][method] for k,sign in SIGNS.items())
        result = dict(neutral=0,dates=count,calibrated=net('adaptive'),
                      completion=forecasts['complete']['adaptive'],
                      direct=forecasts['accepted']['adaptive'])
        if not level:
            result.update({k:forecasts[k]['adaptive'] for k in SIGNS})
        if level=='group':
            result.update(stable=net('group12'),recent=net('group_week'))
        else:
            result.update(stable=net('artist_blend'),recent=net('responsive'))
        return {k:round(v,12) for k,v in result.items()}


def chances(scores,n=3):
    """Uniform inclusion across the exact score tie at the boundary."""
    v = np.asarray(scores)
    threshold = np.partition(v,-n)[-n]
    top,tied = v>threshold,v==threshold
    return top.astype(float)+tied*((n-int(top.sum()))/tied.sum())


def breadth(weights,values):
    certain = {k for k,w in zip(values,weights) if w==1}
    tied = Counter(k for k,w in zip(values,weights) if 0<w<1)
    total = sum(tied.values())
    slots = round(sum(w for w in weights if 0<w<1))
    return len(certain-{None})+sum(1-comb(total-n,slots)/comb(total,slots)
                                   for k,n in tied.items() if k is not None and k not in certain)


def select(candidates):
    methods = set.intersection(*(set(s) for r,s in candidates))-SIGNS.keys()
    result = defaultdict(dict)
    songs = [r for r,s in candidates]
    for method in methods:
        weights = chances([s[method] for r,s in candidates])
        for k in ('complete','early','seconds','progress','like','skull','return','late','continue',
                  'accepted','liked_short','request'):
            if all(k in r for r in songs):
                result[k][method] = float(weights@np.array([r[k] for r in songs])/3)
        for k in ('artist','group'):
            result[k][method] = breadth(weights,[r[k] for r in songs])
        result['familiar'][method] = float(weights@np.array([s['dates']>0 for r,s in candidates])/3)
    return result


def bounds(scores,outcomes,reference=None):
    """Exact worst/best completion change. Shared unknown selections cancel."""
    delta = chances(scores)
    if reference is None:
        delta[:3] -= 1
    else:
        delta -= chances(reference)
    center = sum(w*y for w,y in zip(delta,outcomes) if y is not None)
    missing = [w for w,y in zip(delta,outcomes) if y is None]
    return [(center+sum(fn(0,w) for w in missing))/3 for fn in (min,max)]


def matched_slots(records,scope,candidates,cut,metric):
    """Keep each method's allocation to familiar songs and nearby playback slots."""
    if len(candidates)<4:
        return
    buckets = defaultdict(list)
    for i,(r,s) in enumerate(candidates):
        buckets[(r['index']-1)//3,s['dates']>0].append(i)
    labels = np.array([r[metric] for r,s in candidates])
    values = {}
    for method in ('calibrated','incumbent'):
        weights = chances([s[method] for r,s in candidates])
        randomized = weights.copy()
        for indices in buckets.values():
            randomized[indices] = weights[indices].mean()
        values[method] = float(weights@labels/3)
        values[method+'_control'] = float(randomized@labels/3)
    records[scope+'_slots',metric].append(dict(day=day(cut),values=values))


def record_selections(records,key,candidates,cut):
    if len(candidates)<4:
        return
    for metric,values in select(candidates).items():
        records[key,metric].append(dict(day=day(cut),values=values))


def sessions(records,listener,played,cut,comparison,scope,forecast):
    grouped = defaultdict(dict)
    for r in played:
        grouped[r['session']].setdefault(r['id'],r)
    for group in grouped.values():
        if len(group)<4:
            continue
        candidates = []
        for r in group.values():
            if listener.marks.get(r['id'],(0,None))[1]=='DISLIKE':
                continue
            s = listener.scores(r,forecast)
            s['sequence'] = -r['index']
            old = comparison.get((r['at'],r['id']))
            if old and 'svd' in old:
                s['incumbent'] = (old['svd']+old['ppr'])/2
                s['svd'],s['pagerank'] = old['svd'],old['ppr']
            candidates.append((r,s))
        if len(candidates)>=4:
            listener.compare(candidates,cut)
        if len(candidates)>=4 and candidates[0][0]['source']=='generated' and scope in ('daily','weekly'):
            for ref in ('dates','incumbent'):
                if all(ref in s for r,s in candidates):
                    lo,hi = bounds([s['calibrated'] for r,s in candidates],
                                   [r.get('complete') for r,s in candidates],
                                   [s[ref] for r,s in candidates])
                    records[scope+'_'+ref,'bounds'].append(
                        dict(day=day(cut),values=dict(zero=0,lower=lo,upper=hi)))
            if all('incumbent' in s for r,s in candidates):
                rated = [(r,s) for r,s in candidates if 'like' in r]
                record_selections(records,scope+'_rating_window_paired',rated,cut)
                if day(cut)>='2026-11-22':
                    record_selections(records,scope+'_later_ratings_paired',rated,cut)
                matched_slots(records,scope,rated,cut,'like')
                record_selections(records,scope+'_unrated_paired',
                                  [(r,s) for r,s in rated if 'complete' in r and not r['marks']],cut)
        candidates = [(r,s) for r,s in candidates if 'complete' in r]
        if len(candidates)<4:
            continue
        source = candidates[0][0]['source']
        record_selections(records,scope+'_'+source,candidates,cut)
        if source!='generated':
            continue
        if all('incumbent' in s for r,s in candidates):
            record_selections(records,scope+'_paired',candidates,cut)
            if scope in ('daily','weekly'):
                matched_slots(records,scope,candidates,cut,'complete')
                if day(cut)>='2026-11-22':
                    record_selections(records,scope+'_later_paired',candidates,cut)
                record_selections(records,scope+'_covered_paired',
                                  [(r,s) for r,s in candidates if comparison[r['at'],r['id']]['modeled']],cut)
        if scope!='daily':
            continue
        if day(cut)>='2026-11-22':
            record_selections(records,'later',candidates,cut)
        record_selections(records,'unseen',[(r,s) for r,s in candidates if not s['dates']],cut)
        record_selections(records,'audio',[(r,s) for r,s in candidates if 'audible' in r],cut)
        if not np.allclose(*[chances([s[k] for r,s in candidates]) for k in ('stable','recent')]):
            record_selections(records,'changed',candidates,cut)


def complete_lists(records,listener,played,catalog,data,cut,visited):
    lists = defaultdict(dict)
    for r in played:
        if r['source']=='generated':
            lists[r['key']].setdefault(r['id'],r.get('complete'))
    for key,observed in lists.items():
        if key in visited:
            continue
        visited.add(key)
        if key in data['issued']:
            at,ids = data['issued'][key]
            if at>min(r['at'] for r in played if r['key']==key):
                continue
            kind = 'receipt'
        elif key in data['archived']:
            ids = data['archived'][key]
            kind = 'backup'
        else:
            continue
        if len(set(ids))!=len(ids) or len(ids)<4 or not all(i in catalog for i in ids):
            continue
        if any(listener.marks.get(i,(0,None))[1]=='DISLIKE' for i in ids):
            continue
        scores = [listener.scores(dict(catalog[i],artist=catalog[i]['credit'],source='generated'),cut)
                  for i in ids]
        outcomes = [observed.get(i) for i in ids]
        lower,upper = bounds([s['calibrated'] for s in scores],outcomes)
        records[kind].append(dict(day=day(cut),lower=lower,upper=upper,
                                  known=sum(y is not None for y in outcomes),tracks=len(ids)))


def cards(mixes,menus,catalog):
    artists = defaultdict(set)
    for r in catalog.values():
        if r['artist'] and r['credit'] is not None:
            artists[r['artist'].strip().casefold()].add(r['credit'])
    offers = defaultdict(list)
    for m in menus:
        if m['fmt']=='mixes':
            offers[m['offer']].append(m)
        if m['fmt']=='albums':
            values = [artists[(o['artist'] or '').strip().casefold()] for o in m['options']]
            yield dict(level='artist',ids=[next(iter(a)) if len(a)==1 else None for a in values],
                       selected=m['picked'],at=m['offer'],ready=m['at'],baseline=m['baseline'])
    for m in mixes:
        matched = offers[m['at']]
        if len(matched)!=1:
            continue
        yield dict(level='group',ids=m['groups'],selected=m['selected'],at=m['at'],
                   ready=matched[0]['at'],baseline=m['baseline'])


def rank_card(records,listener,card,previous,cut):
    level = card['level']
    candidates = card['ids']
    picked = card['selected']
    scores = []
    for i,key in enumerate(candidates):
        s = listener.scores({level:key},cut,level)
        earlier = [m for m in previous if m['ready']<cut and m['level']==level
                   and key is not None and key in m['ids']]
        lift = sum((m['ids'][m['selected']]==key)-1/len(m['ids']) for m in earlier)/(len(earlier)+2)
        s.update(display=-i,choices=lift,combined=s['calibrated']+lift)
        if all(v is not None for v in card['baseline']):
            s['stored'] = card['baseline'][i]
        scores.append(s)
    for metric in ('rank','first'):
        values = {}
        for k in scores[0]:
            v = np.array([s[k] for s in scores])
            values[k] = position(v,picked) if metric=='rank' else hit(v,picked,1)
        records[level,metric].append(dict(day=day(cut),values=values))
        if 'stored' in values:
            records[level+'_matched',metric].append(dict(day=day(cut),values=values))
        if day(cut)>='2026-11-22':
            records[level+'_later',metric].append(dict(day=day(cut),values=values))


def aggregate(cases,ref):
    if not cases:
        return {}
    result = paired(cases,ref)
    for k,m in result['methods'].items():
        m['different'] = int(sum(abs(c['values'][ref]-c['values'][k])>1e-10 for c in cases))
    return result


def isolated(rows,allowed):
    """A later return on an excluded source cannot train or reward the listener."""
    by_day = defaultdict(list)
    for i,r in enumerate(source_rows(rows,allowed)):
        if accepted(r) is not None:
            r['accepted'] = accepted(r)
            r['liked_short'] = int(r['like'] and not r['complete'])
        # Single-song command receipts lack source attribution.
        if len(allowed)<3:
            r.pop('request',None)
        by_day[r['cut']].append((i,r))
    return by_day


def weekly_cut(cut,folds):
    # The final fold includes an eighth day.
    if cut<folds[0]['start']:
        return cut-(cut-folds[0]['start'])%(7*DAY)
    return next(f['start'] for f in folds if f['start']<=cut<f['stop'])


def run(directory):
    rows,data,choices,facts,receipt = inputs(directory)
    path = directory/'selection'
    extra = path/'extra.json'
    if dict(receipt,extra=digest(extra))!=json.loads((path/'receipt.json').read_text()):
        raise ValueError('Changed next-day inputs')
    fresh = json.loads(extra.read_text())
    if fresh['rows'] or fresh['menus'] or fresh['mixes']:
        raise ValueError('New decisions require a separate prospective comparison')
    catalog = {r['id']:r.copy() for r in facts['catalog']}
    albums = defaultdict(set)
    for album,rid in data['albums']:
        albums[rid].add(album)
    for i,r in catalog.items():
        r['album'] = next(iter(albums[i])) if len(albums[i])==1 else None
    menus = defaultdict(list)
    for m in cards(facts['mixes'],choices['menus'],catalog):
        menus[midnight(m['at'])].append(m)
    comparison = {(r['at'],r['id']):r for r in data['rows']}
    records,orders = defaultdict(list),defaultdict(list)
    visited,prior = set(),[]
    scopes = {'daily':{'generated','ordinary','album'},'weekly':{'generated','ordinary','album'},
              'automatic':{'generated','album'},'only_lists':{'generated'},
              'only_albums':{'album'},'only_ordinary':{'ordinary'}}
    for scope,allowed in scopes.items():
        by_day = isolated(rows,allowed)
        listener = Listener()
        week = None
        for cut in sorted(set(by_day)|set(menus)):
            if scope=='weekly':
                boundary = weekly_cut(cut,facts['folds'])
                if boundary!=week:
                    listener.advance(boundary)
                    week = boundary
                forecast = boundary
            else:
                listener.advance(cut)
                forecast = cut
            played = [r for i,r in by_day[cut]]
            if scope=='daily':
                complete_lists(orders,listener,played,catalog,data,cut,visited)
                for m in menus[cut]:
                    rank_card(records,listener,m,prior,cut)
                    prior.append(m)
            sessions(records,listener,played,cut,comparison,scope,forecast)
            for i,r in by_day[cut]:
                listener.enqueue(i,r)
    report = dict(extra=fresh['counts'],extra_matched=len(fresh['rows']),
                  extra_menus=len(fresh['menus']),orders=orders,comparisons={})
    for (key,metric),cases in records.items():
        reference = ('zero' if metric=='bounds' else 'calibrated_control' if key.endswith('_slots')
                     else 'incumbent' if key.endswith('_paired') else 'stored' if key.endswith('_matched')
                     else 'display' if metric in ('rank','first') else 'stable' if key=='changed' else 'dates')
        report['comparisons'].setdefault(key,{})[metric] = aggregate(cases,reference)
    (path/'results.json').write_text(json.dumps(report,sort_keys=True,allow_nan=False))
    for key in sorted(report['comparisons']):
        values = report['comparisons'][key]
        if 'bounds' in values:
            continue
        if key.endswith('_slots'):
            continue
        result = values.get('complete') or values.get('rank') or values['like']
        print(key,result['n'],result['days'],result['reference'],
              *(round(result['methods'][k]['mean'],4) for k in (result['reference'],'calibrated','recent')))


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--database',type=Path)
    args = parser.parse_args()
    if args.database:
        freeze(args.directory,args.database)
    run(args.directory)
