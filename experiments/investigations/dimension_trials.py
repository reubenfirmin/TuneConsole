"""Walk forward by date or by the frozen SVD folds, without serving any lists."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np
from threadpoolctl import threadpool_limits

from .calibration_scenarios import PROFILES, schedule
from .intent_history import DAY, clean_actions, day
from .intent_inputs import digest
from .intent_replay import paired, position
from .intent_transfer import link_lists
from .listener_calibration import CHANNELS, source_rows
from .listener_dimensions import Snapshot, predict
from .listening_behavior import midnight
from .recommendation_library import snapshot
from yt_playlist.core.action_backup_files import verified
from .selection_replay import (SIGNS, Listener, bounds, chances, inputs,
                               select, weekly_cut)


def synthetic(profile,seed):
    rng = np.random.default_rng(seed)
    past,rows = [],[]
    results = defaultdict(list)
    for date in range(60):
        cut = date*DAY
        rates,artists,observed = schedule(profile,date,rng)
        snap = Snapshot(rows,cut)
        batch = [dict(id=date*6+i,artist=int(a),group=None,album=None,
                      source='generated',at=cut+i,cut=cut,ready=cut+60,marks=[])
                 for i,a in enumerate(artists)]
        for r in batch:
            r['x'] = {k:v for k,v in snap.describe(r).items() if k[1]=='artist'
                      and k[2] in ('complete','dates','plays','activity')}
        predict(past,[r['x'] for r in batch],batch,cut,('full',),('complete',))
        if date>=30:
            rng.permutation(10)  # Same future draws as calibration_scenarios.trial.
            for method in ('full','fast','adaptive','personal'):
                p = np.array([r['forecast']['complete'][method] for r in batch])
                results[method].append(float(chances(p)@rates[artists]/3))
                results[method+'_error'].append(float(np.mean((p-rates[artists])**2)))
        for a,y in observed:
            r = next(r for r in batch if r['artist']==a and 'complete' not in r)
            r['complete'] = y
            past.append(r)
        rows.extend(batch)
    return {k:float(np.mean(v)) for k,v in results.items()}


def simulate(settings):
    result = {}
    for profile in PROFILES:
        trials = [synthetic(profile,settings['first_seed']+i) for i in range(settings['seeds'])]
        result[profile] = {k:float(np.mean([t[k] for t in trials])) for k in trials[0]}
        print(profile,result[profile],flush=True)
    return result


def freeze_lanes(directory,database,audit):
    """Require an exact offer, observed decision, position and playlist identity."""
    _,_,choices,_,receipt = inputs(directory)
    if digest(audit)!=receipt['observations']:
        raise ValueError('Unmatched audit')
    obs = json.loads(audit.read_text())
    aliases = defaultdict(set)
    with snapshot(database) as reader:
        for pid,key in reader.conn.execute("""
                SELECT p.id,s.provider_playlist_id FROM playlists p
                JOIN playlist_scopes s ON s.id=p.playlist_scope_id"""):
            if key:
                aliases[pid].add(key)
        for fn,sha,size in reader.conn.execute("""
                SELECT backup_filename,backup_digest,backup_bytes FROM action_steps
                WHERE operation='delete_playlist' AND backup_status='verified'
                AND updated_at<?""",(obs['until'],)):
            saved = json.loads(verified(fn,sha,size)[0])
            if saved.get('ytm_playlist_id'):
                aliases[saved['playlist_id']].add(saved['ytm_playlist_id'])
    lanes = lane_matches(obs,choices,aliases)
    path = directory/'dimensions/lanes.json'
    path.parent.mkdir(exist_ok=True)
    with path.open('x') as f:
        json.dump(lanes,f,sort_keys=True)
    print('Matched lists',len(lanes),digest(path),flush=True)


def lane_matches(obs,choices,aliases):
    offers = {m['id']:m for m in obs['menus'] if m['format']=='mixes'}
    matches = defaultdict(list)
    for e in obs['events']:
        if e['kind']!='choice' or e['opportunity_id'] not in offers:
            continue
        m = offers[e['opportunity_id']]
        position = [o['position'] for o in m['options'] if str(o['id'])==e['option_id']]
        keys = aliases.get(e['details'].get('playlist_id'),set())
        if len(keys)!=1:
            continue
        for a in choices['menus']:
            if (a['fmt']=='mixes' and a['offer']==m['at'] and
                    a['at']==max(e['at'],e['observed_at'])):
                pick = a['options'][a['picked']]
                if position==[pick['position']]:
                    matches[next(iter(keys))].append((a['at'],pick['lane']))
    return {key:v[0] for key,v in matches.items() if len(v)==1}


def context(rows,data,choices,facts):
    albums = defaultdict(set)
    for aid,rid in data['albums']:
        albums[rid].add(aid)
    catalog = {}
    for c in facts['catalog']:
        rid = c['id']
        album = next(iter(albums[rid])) if len(albums[rid])==1 else None
        catalog[rid] = dict(id=rid,artist=c['credit'],group=c['group'],album=album,source='generated')
    commands = [dict(catalog[a['id']],at=a['at'],ready=a['ready'],vote=1,kind=a['source'])
                for a in clean_actions(choices) if a['id'] in catalog]
    actions = [dict(a,source=a['kind']) for a in commands]
    for r in rows:
        for at,status in r['marks']:
            if status!='INDIFFERENT':
                actions.append(dict(id=r['id'],at=at,source='rating',vote=1 if status=='LIKE' else -1))
    actions.sort(key=lambda a:a['at'])
    links = defaultdict(list)
    seen = set()
    for p,e in link_lists(choices['panels'],actions):
        key = p['at'],p['surface'],p['lane']
        tracks = [dict(catalog[i],rank=rank) for i,rank in p['items'] if i in catalog]
        if key in seen or len(tracks)<2 or len({r['id'] for r in tracks})!=len(tracks):
            continue
        seen.add(key)
        surface = p['lane'] if p['surface']=='home' else p['surface']
        links[midnight(p['at'])].append((surface,tracks,e))
    return commands,links


def signed(r):
    return sum(sign*r['forecast'][k]['full'] for k,sign in SIGNS.items())


def evaluate_panel(records,surface,tracks,event,goals,snap):
    tracks = [r for r in tracks if snap.marks.get(r['id'],(0,None))[1]!='DISLIKE']
    ids = [r['id'] for r in tracks]
    if len(ids)<2 or event['id'] not in ids:
        return
    target = goals.get(surface,goals['other'])
    methods = dict(served=[-r['rank'] for r in tracks],universal=[signed(r) for r in tracks],
                   purpose=[r['forecast'][target]['full'] for r in tracks])
    values = {k:position(event['vote']*np.asarray(v),ids.index(event['id'])) for k,v in methods.items()}
    case = dict(day=day(event['at']),values=values)
    records['panels',surface].append(case)
    if surface in ('wheelhouse','fresh','explore','comfort'):
        records['panels','home'].append(case)
    records['panels','all'].append(case)


def response_errors(records,rows,settings):
    # Each song contributes at most one response per outcome and local date.
    for r in rows:
        tags = ['all',r['source']]
        if r['day']>=settings['later_since']:
            tags.append('later')
        tags.append('heard' if r['heard'] else 'unheard')
        if r['volume']>=30:
            tags.append('concentrated' if r['share']>=.2 else 'distributed')
        if r['shift']:
            tags.append(r['shift'])
        support,state = r['support']
        for k in CHANNELS:
            if k not in r:
                continue
            scopes = list(tags)
            if k=='complete':
                scopes.append('support_'+('0' if not support else '1' if support==1 else '2-4' if support<5 else '5+'))
                if support>=2:
                    scopes.append(state)
            values = {a:(v-r[k])**2 for a,v in r['forecast'][k].items()}
            for scope in scopes:
                records['errors_'+scope,k].append(dict(day=r['day'],values=values))


def once_per_day(rows,seen):
    """Keep a later verified exit when the first start had no exit telemetry."""
    for r in rows:
        record = r.copy()
        for name in CHANNELS:
            key = (r['cut'],r['id'],name)
            if name in r:
                if key in seen:
                    del record[name]
                seen.add(key)
        if any(k in record for k in CHANNELS):
            yield record


def decisions(records,played,listener,cut,old,settings):
    sessions = defaultdict(dict)
    for r in played:
        sessions[r['session']].setdefault(r['id'],r)
    for session in sessions.values():
        if len(session)<4:
            continue
        candidates = []
        for r in session.values():
            if listener.marks.get(r['id'],(0,None))[1]=='DISLIKE':
                continue
            scores = listener.scores(r,cut)
            ref = old.get((r['at'],r['id']))
            if ref and 'svd' in ref:
                scores['benchmark'] = (ref['svd']+ref['ppr'])/2
                scores.update(svd=ref['svd'],pagerank=ref['ppr'])
            candidates.append((r,scores))
        if len(candidates)<4:
            continue
        listener.compare(candidates,candidates[0][0]['cut'])
        for r,s in candidates:
            s.update(r['forecast']['complete'])
            s.update(universal=signed(r),likes=r['forecast']['like']['full'],
                     returns=r['forecast']['return']['full'])
        first = candidates[0][0]
        source,date = first['source'],first['day']
        measured = [(r,s) for r,s in candidates if 'complete' in r]
        def add(tag,items,metrics):
            if len(items)<4:
                return
            values = select(items)
            for k in metrics:
                if k in values:
                    records[tag,k].append(dict(day=date,values=values[k]))
        add(source,measured,('complete','early','group','artist'))
        lane = first.get('lane')
        if lane:
            goal = settings['surface_scores'][lane]
            for r,s in candidates:
                s['purpose'] = r['forecast'][goal]['full']
            add('lane_'+lane,[(r,s) for r,s in candidates if goal in r],(goal,))
            add('lane_'+lane,measured,('early',))
            if goal!='complete':
                add('lane_'+lane,measured,('complete',))
            # Compare the same response across lanes even when their purposes differ.
            if goal!='like':
                add('lane_'+lane,[(r,s) for r,s in candidates if 'like' in r],('like',))
        if source!='generated' or not all('benchmark' in s for r,s in candidates):
            continue
        add('paired',measured,('complete','early','seconds','group','artist','continue',
                               'like','skull','return','late'))
        add('ablation',measured,('complete','group','artist'))
        add('strict',[(r,s) for r,s in measured if old[r['at'],r['id']]['modeled']],('complete',))
        if date>=settings['later_since']:
            add('later',measured,('complete',))
        for name in ('like','skull','return'):
            add('independent',[(r,s) for r,s in candidates if name in r],(name,))
        lo,hi = bounds([s['full'] for r,s in candidates],[r.get('complete') for r,s in candidates],
                       [s['benchmark'] for r,s in candidates])
        records['missing','complete'].append(dict(day=date,values=dict(lower=lo,zero=0,upper=hi)))


def summarize(records):
    result = {}
    for (scope,target),cases in records.items():
        if scope.startswith('errors_') or scope=='ablation':
            ref = 'full'
        elif scope=='panels' or scope.startswith('lane_'):
            ref = 'universal'
        elif scope=='missing':
            ref = 'zero'
        elif scope in ('paired','later','strict','independent'):
            ref = 'benchmark'
        else:
            ref = 'dates'
        result.setdefault(scope,{})[target] = paired(cases,ref)
    return result


def walk(rows,settings,old,folds,weekly=False,commands=(),panels=(),links=None):
    batches = defaultdict(list)
    for r in rows:
        cut = weekly_cut(r['cut'],folds) if weekly else r['cut']
        batches[cut].append(r)
    links = links or {}
    listener = Listener()
    records = defaultdict(list)
    history,training,seen = [],[],set()
    for cut in sorted(set(batches)|set(links)):
        snap = Snapshot(history,cut,commands,panels)
        listener.advance(cut)
        batch = batches[cut]
        extra = [r for _,items,_ in links.get(cut,[]) for r in items]
        for r in batch:
            r['support'] = snap.support(r)
            r['heard'] = bool(snap.history['id',r['id']])
            r['share'],r['volume'] = snap.share,snap.n
            r['shift'] = snap.shift
        for r in batch+extra:
            r['x'] = snap.describe(r)
        predict(training,[r['x'] for r in batch+extra],batch+extra,cut)
        for surface,tracks,event in links.get(cut,[]):
            evaluate_panel(records,surface,tracks,event,settings['surface_scores'],snap)
        decisions(records,batch,listener,cut,old,settings)
        verified = list(once_per_day(batch,seen))
        response_errors(records,verified,settings)
        training.extend(verified)
        for i,r in enumerate(batch,len(history)):
            listener.enqueue(i,r)
        history.extend(batch)
    return summarize(records)


def fatigue(rows):
    bins = defaultdict(Counter)
    previous = {}
    for j,r in enumerate(rows):
        prior = previous.get(r['id'])
        previous[r['id']] = (j,r)
        if not prior or 'complete' not in r:
            continue
        i,p = prior
        gap = (r['at']-p['at'])/DAY
        elapsed = ('same_session' if p['session']==r['session'] else 'same_date' if r['cut']==p['cut']
                   else 'week' if gap<7 else 'month' if gap<30 else 'rested')
        between = j-i-1
        volume = sum(v['id']==r['id'] and r['at']-v['at']<=7*DAY for v in rows[:j])
        for key in (elapsed,'between_'+('0' if not between else '1-5' if between<=5 else '6+'),
                    'week_count_'+str(min(volume,3))):
            for suffix in ('','_clean'):
                if suffix and (r['label']=='bounce' or r.get('explicit') or r['marks'] or gap*DAY<30):
                    continue
                bins[key+suffix].update(n=1,complete=r['complete'],early=r['early'])
    return bins


def trial(rows,data,choices,facts,settings):
    old = {(r['at'],r['id']):r for r in data['rows']}
    commands,links = context(rows,data,choices,facts)
    result = dict(fatigue=fatigue(rows))
    result['lane_starts'] = Counter(r['lane'] for r in rows if r.get('lane'))
    scopes = {'daily':('generated','album','ordinary'),'weekly':('generated','album','ordinary'),
              'generated':('generated',),'ordinary':('ordinary',),'album':('album',),
              'automatic':('generated','album')}
    for scope,allowed in scopes.items():
        subset = source_rows(rows,allowed)
        shared = len(allowed)==3
        result[scope] = walk(subset,settings,old,facts['folds'],weekly=scope=='weekly',
                             commands=commands if shared else (),panels=choices['panels'] if shared else (),
                             links=links if scope=='daily' else None)
        print(scope,len(subset),flush=True)
    return result


def main(directory,simulation):
    path = directory/'dimensions'
    path.mkdir(exist_ok=True)
    protocol = Path(__file__).with_name('dimension_protocol.json')
    settings = json.loads(protocol.read_text())
    frozen = path/'protocol.json'
    if not frozen.exists():
        frozen.write_bytes(protocol.read_bytes())
    if digest(frozen)!=digest(protocol):
        raise ValueError('Changed experiment protocol')
    rows,data,choices,facts,receipt = inputs(directory)
    if receipt['sample']!=settings['sample']:
        raise ValueError('Changed playback sample')
    if not simulation:
        lanes = path/'lanes.json'
        if digest(lanes)!=settings['lanes']:
            raise ValueError('Changed lane mapping')
        lookup = json.loads(lanes.read_text())
        for r in rows:
            if r['source']=='album':
                r['lane'] = 'album'
            elif r['source']=='generated' and r['key'] in lookup:
                at,lane = lookup[r['key']]
                if at<r['at']:
                    r['lane'] = lane
    with threadpool_limits(limits=1):
        result = simulate(settings['simulation']) if simulation else trial(rows,data,choices,facts,settings)
    output = path/('simulations.json' if simulation else 'results.json')
    output.write_text(json.dumps(dict(protocol=digest(path/'protocol.json'),receipt=receipt,
                                      result=result),sort_keys=True,allow_nan=False))


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--simulate',action='store_true')
    parser.add_argument('--capture-lanes',nargs=2,type=Path,metavar=('DATABASE','AUDIT'))
    args = parser.parse_args()
    if args.capture_lanes:
        freeze_lanes(args.directory,*args.capture_lanes)
    else:
        main(args.directory,args.simulate)
