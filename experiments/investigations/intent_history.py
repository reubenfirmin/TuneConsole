"""Forward preference trials on dated explicit actions. Nothing is published."""
from collections import Counter, defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

from .intent_replay import hit, paired, percentile, svd_scores
from .intent_models import split, neighbors
from yt_playlist.rec import embedding_training

DAY = 86400
ZONE = ZoneInfo('America/Costa_Rica')
DIRECT = {'rating','start','save','search'}
SOURCES = DIRECT | {'mixes','albums'}


def local(t):
    return datetime.fromtimestamp(t,ZONE)


def day(t):
    return local(t).date().isoformat()


def clean_actions(data):
    # Adding a batch can issue several distinct single-song receipts.
    saves = [r for r in data['actions'] if r['source']=='save']
    search = [r for r in data['menus'] if r['fmt']=='search']
    for r in data['actions']:
        if r['source']=='save' and sum(abs(u['at']-r['at'])<=10 for u in saves)>1:
            continue
        if r['source']=='start' and any(u['id']==r['id'] and abs(u['at']-r['at'])<=120 for u in search):
            continue
        yield r


def fields(row):
    result = [('song',row['id'])]
    if row.get('credit') is not None:
        result.append(('artist',row['credit']))
    if row.get('genre'):
        result.append(('genre',row['genre'].strip().casefold()))
    return result


def history(facts,data):
    by_id = {r['id']:r for r in facts['catalog']}
    events = []
    def add(at,ready,src,rid,vote,features):
        events.append(dict(at=at,ready=ready,source=src,id=rid,vote=vote,day=day(at),features=features))
    for at,status,rid,_ in facts['actions']:
        if rid in by_id:
            add(at,at,'rating',rid,{'LIKE':1,'DISLIKE':-1,'INDIFFERENT':0}[status],fields(by_id[rid]))
    for r in clean_actions(data):
        add(r['at'],r['ready'],r['source'],r['id'],1,fields(by_id[r['id']]))
    for m in data['menus']:
        if m['fmt']=='search':
            if m['id'] in by_id:
                add(m['at'],m['at'],'search',m['id'],1,fields(by_id[m['id']]))
        else:
            option = m['options'][m['picked']]
            genres = [('genre',g.strip().casefold()) for g in option['genres'] if g]
            add(m['at'],m['at'],m['fmt'],None,1,genres)
    return sorted(events,key=lambda e:e['at'])


def past(events,t,sources=SOURCES,allowed=None):
    """Only use decisions whose verification window has closed. Resolve reversals as of t."""
    ratings,choices = {},{}
    for e in events:
        if e['at']>=t:
            break
        if e['ready']>=t or e['source'] not in sources:
            continue
        rid = e['id']
        if rid is not None and allowed is not None and rid not in allowed:
            continue
        if e['source']=='rating':
            ratings[rid] = e
        else:
            choices[rid,e['day'],e['source'],tuple(e['features'])] = e
    dedup = {}
    for e in choices.values():
        rating = ratings.get(e['id'])
        if rating and (rating['vote']<0 or rating['day']==e['day']):
            continue
        key = (e['id'],e['day']) if e['id'] is not None else (e['source'],e['day'],tuple(e['features']))
        dedup[key] = e
    return sorted([e for e in ratings.values() if e['vote']]+list(dedup.values()),key=lambda e:e['at'])


def session_start(events,t):
    start = t
    for e in reversed(events):
        if start-e['at']>1800 or e['day']!=day(t):
            break
        start = e['at']
    return start


def profiles(events,t):
    """Count each day once in the time-weighted variants. Disagreements cancel."""
    start = session_start(events,t)
    today = day(t)
    support = defaultdict(lambda:defaultdict(list))
    for e in events:
        for feature in e['features']:
            support[feature][e['day']].append((e['at'],e['vote']))
    scores = {k:{} for k in ('flat','days','decay','now','today','recent','permanent','stage','two_days')}
    for key,dates in support.items():
        total = count = 0
        layers = Counter()
        qualified = []
        for date,values in dates.items():
            votes = sum(v for _,v in values)
            total += votes
            count += len(values)
            sign = (votes>0)-(votes<0)
            at = max(x for x,_ in values)
            decay = 2**(-(t-at)/(7*DAY))
            layers['days'] += sign
            layers['decay'] += sign*decay
            if at>=start:
                layers['now'] += sign
            elif date==today:
                layers['today'] += sign
            else:
                layers['recent'] += sign*decay
            if sign:
                qualified.append((local(at).date().toordinal(),sign))
        scores['flat'][key] = total/(count+2)
        scores['days'][key] = layers['days']/(len(dates)+2)
        for k in ('now','today','recent','decay'):
            scores[k][key] = layers[k]/(abs(layers[k])+2)
        # Retain a qualified direction through inactivity. An opposing day resets it.
        earned = {2:0,3:0}
        for j,(date,sign) in enumerate(qualified):
            net = sum(v for d,v in qualified[:j+1] if date-d<30)
            for threshold in earned:
                if earned[threshold]*sign<0:
                    earned[threshold] = 0
                if net*sign>=threshold:
                    earned[threshold] = sign
        scores['permanent'][key] = earned[3]
        transient = 3*scores['now'][key] + 2*scores['today'][key] + scores['recent'][key]
        scores['stage'][key] = transient + earned[3]
        scores['two_days'][key] = transient + earned[2]
    return scores


def alternatives(events,t,allowed=None):
    full = past(events,t,allowed=allowed)
    arms = profiles(full,t)
    for name,sources in [('ratings',{'rating'}),('commands',{'start','search'}),('cards',{'mixes','albums'}),
                         ('direct',DIRECT),('no_saves',SOURCES-{'save'})]+[
                             ('plus_'+s,{'rating',s}) for s in sorted(SOURCES-{'rating'})]:
        arms[name] = profiles(past(events,t,sources,allowed),t)['flat']
    return arms


class Catalog:
    def __init__(self,rows):
        self.rows = rows
        self.index = {r['id']:i for i,r in enumerate(rows)}
        features = [fields(r) for r in rows]
        self.columns = {}
        self.codes = np.zeros((len(rows),3),dtype=int)
        for i,values in enumerate(features):
            for feature in values:
                j = {'song':0,'artist':1,'genre':2}[feature[0]]
                self.codes[i,j] = self.columns.setdefault(feature,len(self.columns)+1)

    def scores(self,arms,ix):
        codes = self.codes[ix]
        result = {}
        for name,profile in arms.items():
            table = np.zeros(len(self.columns)+1)
            for k,v in profile.items():
                if k in self.columns:
                    table[self.columns[k]] = v
            values = table[codes]
            result[name] = values[:,0]+values[:,1]+values[:,2]
        return result


def music_scores(facts,fold,events,catalog):
    keys,matrix = embedding_training.build_vectors_from_baskets(fold['extra'], dim=facts['dim'])
    index = {k:i for i,k in enumerate(keys)}
    rows = facts['catalog']
    ix = [index.get(r['key'],-1) for r in rows]
    out = {}
    for name,sources in [('music',{'rating'}),('music_commands',{'rating','start','search'}),
                         ('music_all',DIRECT)]:
        labels = past(events,fold['start'],sources)
        seeds = {ix[catalog.index[e['id']]] for e in labels if e['vote']>0} - {-1}
        scores = neighbors(matrix,seeds)
        scores[~matrix.any(axis=1)] = np.nan
        out[name] = np.append(scores,np.nan)[ix]
    return out


def placements(scores,j,sign=1,shortlist=False):
    values = {}
    hits = {}
    for name,raw in scores.items():
        v = percentile(raw) if not np.isfinite(raw).all() else raw
        ahead = int((v>v[j]).sum())
        tied = int((v==v[j]).sum())
        below = 1-(ahead+.5*(tied-1))/(len(v)-1)
        values[name] = below if sign>0 else 1-below
        if shortlist:
            hits[name] = hit(v,j,500)
    return values,hits


def weekly(facts,events,catalog,baselines):
    report = []
    for fold in facts['folds']:
        t = fold['start']
        _,test,dates,_,seen = split(facts,t,fold['stop'])
        eligible = set(fold['eligible'])
        allowed = {r['id'] for r in catalog.rows if r['key'] in eligible}
        ix = [i for i,r in enumerate(catalog.rows) if r['id'] in allowed and i not in seen]
        arms = alternatives(events,t,allowed)
        scores = catalog.scores(arms,ix)
        scores['svd'] = baselines[t][ix]
        scores.update({k:v[ix] for k,v in music_scores(facts,fold,events,catalog).items()})
        scores['combined'] = (percentile(scores['music_all'])+percentile(scores['stage']))/2
        first = {}
        for e in events:
            if e['source']=='rating' and t<=e['at']<fold['stop']:
                first.setdefault(e['id'],e['at'])
        for k,v in scores.items():
            if not np.isfinite(v).all():
                scores[k] = percentile(v)
        for j,i in enumerate(ix):
            if i in test:
                sign = 2*test[i]-1
                values,hits = placements(scores,j,sign,True)
                rid = catalog.rows[i]['id']
                cutoff = first[rid]-600
                active = alternatives(events,cutoff,allowed)
                live = {'live_'+k:active[k] for k in ('ratings','direct','flat','stage','decay')}
                without = past(events,cutoff,DIRECT,allowed-{rid})
                live['other_songs'] = profiles(without,cutoff)['flat']
                fresh,extra = placements(catalog.scores(live,ix),j,sign,True)
                values.update(fresh)
                hits.update(extra)
                report.append(dict(i=i,day=dates[i],sign=sign,values=values,hits=hits))
    return report


def requests(facts,events,catalog,baselines):
    result,counts = [],Counter()
    # Freeze availability weekly, update intent before each request.
    for fold in facts['folds']:
        eligible = set(fold['eligible'])
        ix = [i for i,r in enumerate(catalog.rows) if r['key'] in eligible]
        allowed = {catalog.rows[i]['id']:j for j,i in enumerate(ix)}
        svd = baselines[fold['start']][ix]
        frozen = alternatives(events,fold['start'],allowed)
        weekly_scores = catalog.scores({'weekly_'+k:frozen[k] for k in ('direct','ratings','flat','stage')},ix)
        musical = music_scores(facts,fold,events,catalog)
        weekly_scores.update({k:v[ix] for k,v in musical.items()})
        weekly_scores['combined'] = (percentile(weekly_scores['music_all'])+
                                     percentile(weekly_scores['weekly_stage']))/2
        for e in events:
            t = e['at']
            if e['source']!='start' or not fold['start']<=t<fold['stop']:
                continue
            if e['id'] not in allowed:
                counts['unavailable'] += 1
                continue
            prior = past(events,t,allowed=allowed)
            j = allowed[e['id']]
            arms = alternatives(events,t,allowed)
            arms['no_song'] = {k:v for k,v in arms['direct'].items() if k[0]!='song'}
            midnight = local(t).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
            arms['yesterday'] = profiles(past(events,midnight,DIRECT,allowed),midnight)['flat']
            scores = catalog.scores(arms,ix)
            scores.update(weekly_scores)
            scores['svd'] = svd
            values,hits = placements(scores,j,shortlist=True)
            previous = [r for r in events if r['source']=='start' and r['id']==e['id'] and r['ready']<t]
            recent = session_start(prior,t)<t
            period = 'now' if recent else 'today' if prior and prior[-1]['day']==day(t) else 'later'
            result.append(dict(day=day(t),period=period,repeat=bool(previous),at=t,i=catalog.index[e['id']],
                               return_day=any(r['day']<day(t) for r in previous),
                               seen=any(r['id']==e['id'] for r in prior),values=values,hits=hits))
    return result,counts


def summarize(cases,reference):
    if not cases:
        return None
    stats = paired(cases,reference)
    for name,method in stats['methods'].items():
        method['hits'] = sum(c['hits'][name] for c in cases if c.get('hits'))
    return stats


def corroborate(starts,facts,plays):
    account, = {r[3] for r in facts['actions']}
    observed = defaultdict(list)
    for play in plays:
        if play['account_id']==account:
            observed[play['recording_id']].append(play['played_at'])
    seen = set()
    for row in starts:
        rid = facts['catalog'][row['i']]['id']
        row['corroborated'] = any(row['at']<=t<=row['at']+300 for t in observed[rid])
        row['first'] = (rid,row['day']) not in seen
        seen.add((rid,row['day']))


def run(directory,observations):
    import json
    from threadpoolctl import threadpool_limits
    from .intent_evidence import read
    from .intent_inputs import digest
    data,facts = read(directory)
    if digest(observations)!=json.loads((directory/'receipt.json').read_text())['observations']:
        raise ValueError('Unmatched exposure source')
    events = history(facts,data)
    print(Counter(e['source'] for e in events),flush=True)
    catalog = Catalog(facts['catalog'])
    with threadpool_limits(1):
        baselines = {f['start']:svd_scores(facts,f,f['baskets']) for f in facts['folds']}
        ratings = weekly(facts,events,catalog,baselines)
        starts,losses = requests(facts,events,catalog,baselines)
    corroborate(starts,facts,json.loads(observations.read_text())['plays'])
    output = dict(ratings=ratings,requests=starts,losses=losses)
    (directory/'songs.json').write_text(json.dumps(output))
    for rows in (ratings,starts):
        stats = summarize(rows,'ratings')
        print(stats['n'],stats['days'],{k:round(w['mean'],3) for k,w in stats['methods'].items()})


if __name__=='__main__':
    import sys
    from pathlib import Path
    run(Path(sys.argv[1]),Path(sys.argv[2]))
