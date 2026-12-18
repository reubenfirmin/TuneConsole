"""Time-ordered replay of behavior on album and generated-list starts."""
from collections import Counter, defaultdict
from math import log1p

import numpy as np

from .intent_history import DAY, clean_actions, local


def midnight(at):
    return local(at).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()


def deduplicate(rows):
    seen = set()
    for r in rows:
        key = r['day'],r['key'],r['id']
        if key not in seen or 'terminal' in r or 'audible' in r or r['marks'] or 'pause' in r:
            yield r
        seen.add(key)


def outcomes(rows, choices, until, rating_since, next_since):
    requests = defaultdict(list)
    for action in clean_actions(choices):
        if action['source']=='start':
            requests[action['id']].append(action['at'])
    dates = defaultdict(set)
    for r in rows:
        dates[r['id']].add(midnight(r['at']))
    for i,r in enumerate(rows):
        start = midnight(r['at'])
        if r['ready']<rating_since:
            r.pop('like',None)
            r.pop('skull',None)
        if r['ready']<next_since:
            r.pop('late',None)
            r.pop('explicit',None)
        r['cut'] = start
        r['mature'] = start+8*DAY+120
        if r['mature']<=until:
            r['request'] = int(any(start+DAY<=t<start+8*DAY for t in requests[r['id']]))
            r['return'] = int(any(start<t<start+8*DAY for t in dates[r['id']]))
        if r['at']+3600<=until:
            r['continue'] = int(i+2<len(rows) and rows[i+2]['session']==r['session']
                                and rows[i+2]['index']==r['index']+2)


def response_rates(history):
    measured = [r for r in history if 'complete' in r]
    pauses = [r['pause'] for r in history if 'pause' in r]
    marks = [mark for r in history for mark in r['marks']]
    status = max(marks)[1] if marks else None
    result = dict(plays=len(history),days=len({r['day'] for r in history}),
                  like=int(status=='LIKE'),skull=int(status=='DISLIKE'),measured=len(measured),
                  pause=sum(pauses)/(2+len(pauses)),tracked=len(pauses))
    for name in ('complete','early','late','progress','partial','explicit'):
        observed = [r[name] for r in measured if name in r]
        result[name] = sum(observed)/(2+len(observed))
    result['replay'] = result['plays']-result['days']
    result['lists'] = len({r['key'] for r in history})
    return result


def transfer(history, weights=None):
    """Prior positive and negative evidence on distinct source recordings."""
    by = defaultdict(list)
    for r in history:
        by[r['id']].append(r)
    counts = Counter()
    for rid,items in by.items():
        rate = response_rates(items)
        w = weights[rid] if weights else 1.
        counts['weight'] += w
        for name in ('like','skull','complete','early'):
            counts[name] += w*rate[name]
    return {name:counts[name]/(1+counts['weight']) for name in ('like','skull','complete','early')} | {
        'count':len(by)}


def links(edges, before=None):
    adj = defaultdict(dict)
    for i,j,w,at in edges:
        if i!=j and w>0 and (before is None or (at and at<before)):
            adj[i][j] = adj[j][i] = w
    return adj


def hops(adj, rid):
    direct = adj.get(rid,{})
    second = Counter()
    for j,w in direct.items():
        via = adj.get(j,{})
        total = sum(via.values())
        for k,v in via.items():
            if k!=rid and k not in direct:
                second[k] += w*v/total
    return direct,second


def prepare(rows, data, facts, panels=()):
    catalog = {r['id']:r for r in facts['catalog']}
    albums = defaultdict(set)
    for album,i in data['albums']:
        albums[i].add(album)
    placed = defaultdict(list)
    offered = defaultdict(list)
    for panel in panels:
        if panel['surface']=='home':
            for rid,rank in panel['items']:
                if rid is not None:
                    offered[rid].append((panel['at'],rank))
    first_use = {}
    for r in rows:
        first_use.setdefault(r['key'],r['at'])
    for key,items in data['lists'].items():
        for at,i,rank in items:
            placed[i].append((at,key,rank))
    for key,(at,items) in data['issued'].items():
        for rank,i in enumerate(items,1):
            placed[i].append((at,key,rank))
    for r in rows:
        item = catalog[r['id']]
        r.update(artist=item['credit'],group=item['group'])
        order = data['archived'].get(r['key'],[])
        if order.count(r['id'])==1:
            r['archived'] = order.index(r['id'])+1
        at,issued = data['issued'].get(r['key'],(0,[]))
        if at<=r['at'] and issued.count(r['id'])==1:
            r['issued'] = issued.index(r['id'])+1
    graph = links(facts['edges'])
    past = defaultdict(list)
    pending = iter(sorted(rows,key=lambda r:r['ready']))
    nxt = next(pending,None)
    dated = None
    last = None
    for r in rows:
        t,rid = r['cut'],r['id']
        if t!=last:
            dated = links(facts['edges'],t)
            last = t
        while nxt and nxt['ready']<t:
            past['song',nxt['id']].append(nxt)
            for k in ('artist','group'):
                if nxt[k] is not None:
                    past[k,nxt[k]].append(nxt)
            for album in albums[nxt['id']]:
                past['album',album].append(nxt)
            nxt = next(pending,None)
        history = past['song',rid]
        x = response_rates(history)
        x['album_source'] = int(r['source']=='album')
        x['recent'] = sum(v['at']>=t-7*DAY for v in history)
        x['rest'] = (t-history[-1]['at'])/DAY if history else 0
        x['same_list'] = sum(v['key']==r['key'] for v in history)
        shown = {(key,rank) for at,key,rank in placed[rid]
                 if at<t and first_use.get(key,t)<t and key!=r['key']}
        x['placed'] = len({k for k,_ in shown})
        x['front'] = sum(rank<=5 for _,rank in shown)
        x['taken'] = len({v['key'] for v in history}&{k for k,_ in shown})/(2+x['placed'])
        offers = [(at,rank) for at,rank in offered[rid] if at<t]
        x['offers'] = len(offers)
        x['offered_days'] = len({midnight(at) for at,_ in offers})
        x['offered_front'] = sum(rank<=5 for _,rank in offers)
        x['play_per_offer'] = sum(1 for v in history if any(0<v['at']-at<DAY for at,_ in offers))/(2+len(offers))
        ranks = [rank for at,key,rank in placed[rid] if key==r['key'] and at<r['at']]
        if len(ranks)==1:
            r['position'] = ranks[0]
        levels = {k:[v for v in past[k,r[k]] if v['id']!=rid] for k in ('artist','group')}
        levels['album'] = list({v['at']:v for album in albums[rid] for v in past['album',album]
                                if v['id']!=rid}.values())
        for name,items in levels.items():
            x.update({name+'_'+k:v for k,v in transfer(items).items()})
        for name,weights in zip(('one','two','dated'),(*hops(graph,rid),dated.get(rid,{}))):
            items = [v for i in weights for v in past.get(('song',i),())]
            x.update({name+'_'+k:v for k,v in transfer(items,weights).items()})
        for name,recent in [('week',True),('older',False)]:
            for level,items in [('song',history),('artist',levels['artist']),('group',levels['group'])]:
                selection = [v for v in items if (v['at']>=t-7*DAY)==recent]
                rates = response_rates(selection) if level=='song' else transfer(selection)
                for k in ('complete','early','like','skull','plays' if level=='song' else 'count'):
                    x[f'{name}_{level}_{k}'] = rates[k]
        r['x'] = x


def arms(features):
    def block(*prefixes):
        return [k for k in features if k.startswith(prefixes)]
    song = ['plays','days','lists','measured','complete','early','partial','late','explicit',
            'progress','pause','tracked','like','skull']
    exposure = ['placed','front','taken','same_list']
    served = ['offers','offered_days','offered_front','play_per_offer']
    pooled = song+block('artist_','album_')
    interests = pooled+block('group_')
    timed = block('week_','older_')+['rest','recent']
    full = interests+block('one_','two_')+exposure+timed
    return dict(frequency=['plays'],dates=['days'],opportunities=['plays','days']+exposure,
                adjusted=['plays','days','measured','complete','early']+exposure,
                home=['plays','days','measured','complete','early']+exposure+served,
                song=song,pooled=pooled,interests=interests,week=block('week_'),
                older=block('older_'),timed=timed,full=full,
                no_links=[k for k in full if not k.startswith(('one_','two_'))],
                no_exposure=[k for k in full if k not in exposure])


def ridge(train, target, test):
    center = train.mean(axis=0)
    scale = train.std(axis=0)
    scale[scale==0] = 1
    x = (train-center)/scale
    beta = np.linalg.solve(x.T@x+30*np.eye(x.shape[1]),x.T@(target-target.mean()))
    return target.mean()+(test-center)/scale@beta


OUTCOMES = ('complete','progress','seconds','audible','early','late','explicit','like','skull',
            'request','return','continue')


def fit(rows, since, until):
    keys = sorted(rows[0]['x'])
    methods = arms(keys)
    features = np.array([[log1p(r['x'][k]) for k in keys] for r in rows])
    dates = np.array([r['cut'] for r in rows])
    for r in rows:
        r['pred'] = {}
    for name in OUTCOMES:
        y = np.array([r.get(name,np.nan) for r in rows])
        delay = 'mature' if name in ('request','return') else 'ready'
        ready = np.array([r[delay] if name!='continue' else r['at']+3600 for r in rows])
        for t in np.arange(since+14*DAY,until,7*DAY):
            train = (ready<t)&np.isfinite(y)
            test = np.where((dates>=t)&(dates<t+7*DAY))[0]
            if not len(test) or not train.any():
                continue
            for i in test:
                rows[i]['pred'][name] = {}
            for method,columns in methods.items():
                values = features[:,[keys.index(k) for k in columns]]
                scores = ridge(values[train],y[train],values[test])
                for i,score in zip(test,scores):
                    rows[i]['pred'][name][method] = float(score)
