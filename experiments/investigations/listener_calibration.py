"""Offline, within-listener probability calibration. No serving dependencies."""
import argparse
from collections import Counter, defaultdict
from heapq import heappop, heappush
import json
from pathlib import Path

import numpy as np

from .intent_evidence import read
from .intent_history import DAY
from .intent_inputs import digest
from .listening_behavior import deduplicate, outcomes
from .listening_inputs import capture
from .recommendation_library import snapshot


CHANNELS = ('complete','early','late','like','skull','pause','return')
BOUNDARY = '2026-11-22'


def freeze(directory,database,audit):
    receipt = json.loads((directory/'behavior-study/receipt.json').read_text())
    original = directory/'behavior-study/inputs.json'
    if digest(audit)!=receipt['observations'] or digest(original)!=receipt['inputs']:
        raise ValueError('Mismatched playback audit')
    choices,facts = read(directory/'choices')
    with snapshot(database) as reader:
        data = capture(reader,json.loads(audit.read_text()),facts,include_ordinary=True)
    baseline = json.loads(original.read_text())
    prior = [{k:v for k,v in r.items() if k not in ('svd','ppr','modeled')} for r in baseline['rows']]
    if json.loads(json.dumps([r for r in data['rows'] if r['source']!='ordinary']))!=prior:
        raise ValueError('Playback changed since behavior replay')
    catalog = {r['id']:r for r in facts['catalog']}
    albums = defaultdict(set)
    for album,rid in baseline['albums']:
        albums[rid].add(album)
    target = directory/'calibration'
    rows = list(deduplicate(data['rows']))
    outcomes(rows,choices,facts['until'],min(x[0] for x in facts['actions']),data['next_since'])
    for r in rows:
        rid = r['id']
        r['artist'] = catalog[rid]['credit']
        r['group'] = catalog[rid]['group']
        r['album'] = next(iter(albums[rid])) if len(albums[rid])==1 else None
        r['source'] = 'generated' if r['source']=='inferred' else r['source']
    target.mkdir(exist_ok=False)
    path = target/'sample.json'
    path.write_text(json.dumps(rows,sort_keys=True,allow_nan=False))
    receipt['sample'] = digest(path)
    (target/'receipt.json').write_text(json.dumps(receipt))
    print(dict(counts=Counter(r['source'] for r in rows),sample=receipt['sample']))


LEVELS = ('source','id','artist','group','album','frequency','previous','paused','rating')
WEIGHTS = (2,12,48)


class Rates:
    """One listener, one response. Shrink sparse evidence toward personal history."""
    def __init__(self):
        self.counts = {}
        self.loss = Counter()
        self.recent_loss = Counter()
        self.last = None

    def observe(self, subjects, y, predictions, date):
        for key in [('all',1),*subjects.items()]:
            if key[1] is None:
                continue
            total,n,last,recent,weight,dates,hits = self.counts.get(key,(0,0,None,0,0,0,0))
            decay = 1 if last is None else 2**(-(date-last)/7)
            self.counts[key] = (total+y,n+1,date,recent*decay+y,weight*decay+1,
                                dates+(last!=date),hits+y*(last!=date))
        decay = 1 if self.last is None else 2**(-(date-self.last)/7)
        self.last = date
        for k,v in predictions.items():
            if k not in ('adaptive','artist_blend','responsive'):
                self.loss[k] += (y-v)**2
                self.recent_loss[k] = self.recent_loss[k]*decay+(y-v)**2

    def predict(self, subjects, date):
        total,n,last,recent,weight,*_ = self.counts.get(('all',1),(0,0,date,0,0))
        base = (total+.5)/(n+1)
        decay = 2**(-(date-last)/7)
        p = dict(personal=base,personal_week=(recent*decay+12*base)/(weight*decay+12))
        for level,value in subjects.items():
            count,size,last,recent,weight,dates,hits = self.counts.get((level,value),(0,0,date,0,0,0,0))
            for k in WEIGHTS:
                p[level+str(k)] = (count+k*base)/(size+k)
            p[level+'_dates'] = (hits+12*base)/(dates+12)
            decay = 2**(-(date-last)/7)
            p[level+'_week'] = (recent*decay+12*base)/(weight*decay+12)
            if level=='artist':
                p['artist_week2'] = (recent*decay+2*base)/(weight*decay+2)
        # Every expert's weight uses only errors whose outcomes have matured.
        def blend(keys,errors):
            losses = np.array([errors[k] for k in keys])
            weights = np.exp(-2*(losses-losses.min()))
            return float(np.dot(weights,[p[k] for k in keys])/weights.sum())
        artist = [k for k in p if k.startswith(('personal','artist')) and k!='artist_week2']
        p['adaptive'] = blend([k for k in p if k!='artist_week2'],self.loss)
        p['artist_blend'] = blend(artist,self.loss)
        p['responsive'] = blend(artist+(['artist_week2'] if 'artist_week2' in p else []),self.recent_loss)
        return p


def features(r,history):
    result = {key:r.get(key) for key in LEVELS[:5]}
    result.update(frequency=min(3,len(history)),previous=None,paused=None,rating=None)
    for past in reversed(history):
        if result['previous'] is None and 'complete' in past:
            result['previous'] = 'complete' if past['complete'] else 'early' if past.get('early') else 'other'
        if result['paused'] is None and 'pause' in past:
            result['paused'] = past['pause']
        if result['rating'] is None and past['marks']:
            result['rating'] = past['marks'][-1][1]
    return result


def replay(rows,channels=CHANNELS,live=False):
    models = {k:Rates() for k in channels}
    pending,seen,history,records = [],set(),defaultdict(dict),[]
    for i,r in enumerate(rows):
        cut = r['at'] if live else r['cut']
        while pending and pending[0][0]<cut:
            _,_,channel,payload = heappop(pending)
            if channel=='history':
                history[payload['id']][payload['cut']] = payload
            else:
                models[channel].observe(*payload)
        inputs = features(r,list(history[r['id']].values()))
        heappush(pending,(r['ready'],i,'history',r))
        for name,model in models.items():
            key = (r['cut'],r['id'],name)
            if name not in r or key in seen:
                continue
            seen.add(key)
            date = int(cut//DAY)
            p = model.predict(inputs,date)
            ready = r['mature'] if name=='return' else r['ready']
            heappush(pending,(ready,i,name,(inputs,r[name],p,date)))
            records.append((name,r['day'],r['source'],r[name],p))
    return records


def metrics(cases):
    if not cases:
        return {}
    y = np.array([r[3] for r in cases])
    keys = list(cases[0][4])
    values = np.array([[r[4][k] for k in keys] for r in cases])
    losses = (values-y[:,None])**2
    dates = np.array([r[1] for r in cases])
    daily = np.array([losses[dates==d].mean(axis=0) for d in sorted(set(dates))])
    delta = daily-daily[:,[keys.index('personal')]]
    n = len(daily)
    draws = np.random.default_rng(2746).multinomial(n,[1/n]*n,size=2000)/n
    bounds = np.quantile(draws@delta,[.025,.975],axis=0)
    result = {}
    for j,k in enumerate(keys):
        v = values[:,j]
        bins = np.minimum(9,(v*10).astype(int))
        reliability = {int(b):[int(sum(bins==b)),float(v[bins==b].mean()),float(y[bins==b].mean())]
                       for b in sorted(set(bins))}
        result[k] = dict(brier=float(losses[:,j].mean()),log_loss=float(-np.log(np.where(y,v,1-v)).mean()),
                         predicted=float(v.mean()),day_delta=float(delta[:,j].mean()),
                         interval=bounds[:,j].tolist(),bins=reliability)
    return dict(n=len(y),days=n,events=int(y.sum()),actual=float(y.mean()),models=result)


def source_rows(rows,allowed):
    """Retain the original maturity boundary, restrict later plays to the same scope."""
    subset = [r.copy() for r in rows if r['source'] in allowed]
    dates = defaultdict(set)
    for r in subset:
        dates[r['id']].add(r['cut'])
    for r in subset:
        if 'return' in r:
            r['return'] = int(any(r['cut']<t<r['cut']+8*DAY for t in dates[r['id']]))
    return subset


def evaluate(rows):
    records = replay(rows)
    live = replay(rows,live=True)
    report = {}
    for source in ('generated','ordinary','album'):
        subset = source_rows(rows,{source})
        solo = replay(subset)
        immediate = replay(subset,live=True)
        for label,subset in [(source,records),(source+'_only',solo),(source+'_live',immediate)]:
            report[label] = {name:metrics([r for r in subset if r[0]==name and r[2]==source])
                             for name in CHANNELS}
    for period in ('development','later','all','later_live'):
        report[period] = {}
        for name in CHANNELS:
            cases = [r for r in (live if period=='later_live' else records) if r[0]==name and
                     (period=='all' or (r[1]<BOUNDARY)==(period=='development'))]
            report[period][name] = metrics(cases)
    return report


def report(directory):
    path = directory/'calibration/sample.json'
    if digest(path)!=json.loads(path.with_name('receipt.json').read_text())['sample']:
        raise ValueError('Changed sample')
    result = evaluate(json.loads(path.read_text()))
    path.with_name('results.json').write_text(json.dumps(result,sort_keys=True,allow_nan=False))
    for k,v in result['later'].items():
        if v:
            print(k,v['n'],v['events'],[round(v['models'][m]['brier'],5) for m in ('personal','adaptive')])


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--database',type=Path)
    parser.add_argument('--audit',type=Path)
    args = parser.parse_args()
    if args.database:
        freeze(args.directory,args.database,args.audit)
    report(args.directory)
