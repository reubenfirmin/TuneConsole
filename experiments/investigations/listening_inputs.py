"""Pin live generated-list and album histories against an existing replay."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import json
from pathlib import Path

from threadpoolctl import threadpool_limits

from yt_playlist.core.action_backup_files import verified
from yt_playlist.library.listen_derive import classify_exit
from .intent_evidence import read
from .intent_history import ZONE, day
from .intent_inputs import digest
from .intent_replay import collaborative, percentile
from .recommendation_audit import summarize
from .recommendation_library import snapshot


def provenance(conn, obs):
    ids = {m['id'] for m in obs['menus'] if m['format']=='radio'}
    radio = {e['details'].get('playlist') for e in obs['events'] if e['opportunity_id'] in ids}
    traced = {p['play'] for row in summarize(obs,ZONE)['choices']['radio'] for p in row['plays']}
    radio.update(p['playlist_ytm_id'] for p in obs['plays'] if p['id'] in traced)
    generated = set()
    for pid,provider,on_air,origin,name in conn.execute("""
        SELECT p.id,s.provider_playlist_id,s.radio_origin,s.origin,s.group_name
        FROM playlist_scopes s LEFT JOIN playlists p ON p.playlist_scope_id=s.id"""):
        keys = {provider,f'@playlist:{pid}'}-{None}
        if on_air:
            radio.update(keys)
        if origin=='tuneconsole' and name=='Generated':
            generated.update(keys)
    return radio,generated


def source(key,flag,radio,generated):
    if not key:
        return 'unknown'
    if key in radio or key.startswith('RD'):
        return 'radio'
    if key.startswith('OLAK5uy'):
        return 'album'
    if flag:
        return 'generated'
    if flag is None and key in generated:
        return 'inferred'
    return 'other'


def placements(conn, account, until, allowed):
    """Only use a surviving list version after its last recorded change."""
    result = defaultdict(set)
    for pid,key,at,rid,rank in conn.execute("""
        SELECT p.id,s.provider_playlist_id,max(p.first_seen,p.last_changed),
               coalesce(r.redirect_recording_id,r.id),pt.position
        FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
        JOIN playlist_tracks pt ON pt.playlist_id=p.id JOIN track_sources t ON t.id=pt.track_id
        JOIN recordings r ON r.id=t.recording_id
        WHERE p.account_id=? AND max(p.first_seen,p.last_changed)<? ORDER BY p.id,pt.position""",
        (account,until)):
        for alias in (key,f'@playlist:{pid}'):
            if alias in allowed:
                result[alias].add((at,rid,rank))
    return {k:sorted(v) for k,v in result.items()}


def orders(conn,obs,allowed):
    """Separate later archived order from contemporaneous creation receipts."""
    videos = dict(conn.execute("""SELECT t.video_id,coalesce(r.redirect_recording_id,r.id)
        FROM track_sources t JOIN recordings r ON r.id=t.recording_id"""))
    aliases = dict(conn.execute("""SELECT p.id,s.provider_playlist_id FROM playlists p
        JOIN playlist_scopes s ON s.id=p.playlist_scope_id"""))
    archived,issued = {},{}
    for fn,digest_value,size in conn.execute("""SELECT backup_filename,backup_digest,backup_bytes
        FROM action_steps WHERE operation='delete_playlist' AND backup_status='verified'
        AND updated_at<? ORDER BY updated_at,id""",(obs['until'],)):
        saved = json.loads(verified(fn,digest_value,size)[0])
        key = saved.get('ytm_playlist_id')
        if key in allowed:
            aliases[saved['playlist_id']] = key
            archived[key] = [videos.get(v.get('video_id')) for v in saved['tracks']]
    mixes = {m['id'] for m in obs['menus'] if m['format']=='mixes'}
    for e in obs['events']:
        d = e['details']
        if e['kind']=='choice' and e['opportunity_id'] in mixes and 'tracks' in d:
            pid = d['playlist_id']
            for key in (aliases.get(pid),f'@playlist:{pid}'):
                if key in allowed:
                    issued[key] = (max(e['at'],e['observed_at']),[videos.get(v.get('video_id')) for v in d['tracks']])
    return dict(issued=issued,archived=archived)


def attribute(plays, events, until, counts):
    """Assign each observation once. Any live start closes the previous window."""
    starts = [p['played_at'] for p in plays]
    linked = defaultdict(list)
    for e in events:
        i = bisect_right(starts,e['at'])-1
        for j in (i,i-1):
            if j<0 or e['at']-starts[j]>=1800:
                break
            if j<i and (e['at']-starts[i]>3 or e['kind']!='track_exit'):
                break
            p = plays[j]
            if (p['account_id']==e['account_id'] and p['video_id']==e['video_id']
                    and (not e['playlist_ytm_id'] or e['playlist_ytm_id']==p['playlist_ytm_id'])):
                linked[j].append(e)
                counts['linked_'+e['kind']] += 1
                break
    for i,p in enumerate(plays):
        stop = min(until,starts[i]+1800,starts[i+1]+3 if i+1<len(plays) else until)
        yield p,linked[i],stop


def response(events, at, ready, ratings, state_since, length, audible):
    marks = [e for e in events if e['kind']=='confirmed_rating' and
             (e['at'],e['rating_status']) in ratings]
    advance = any(e['rating_advance'] for e in events)
    terminal = [e for e in events if e['kind'] in ('next','track_exit','ended','bye')
                and e['position'] is not None and e['position']>=0 and (e['duration'] or 0)>0]
    nxt = next((e for e in terminal if e['kind']=='next'),None)
    end = nxt or next((e for e in reversed(terminal) if e['kind']!='bye'),None)
    if not end and terminal:
        end = terminal[-1]
    row = dict(ready=ready,like=int(any(e['rating_status']=='LIKE' for e in marks)),
               skull=int(any(e['rating_status']=='DISLIKE' for e in marks)),
               marks=[(e['at'],e['rating_status']) for e in marks])
    if at>=state_since and any(e['kind'] in ('tick','state') for e in events):
        row['pause'] = int(any(e['kind']=='state' and e['paused'] for e in events))
    if audible is not None:
        row['audible'] = audible
    if end:
        row.update(raw_seconds=end['position'],raw_duration=end['duration'],terminal=end['kind'],
                   elapsed=end['at']-at,ambiguous=not end['playlist_ytm_id'])
    if end and length and length>0:
        duration = length
        # Player counters sometimes span multiple tracks. Use source length,
        # browser audio when measured, otherwise elapsed time to the first Next
        # or final exit. Keep the original counters for an independent audit.
        position = audible if audible is not None else row['elapsed']
        row['consistent'] = (abs(end['duration']-duration)<=3 and end['position']<=row['elapsed']+10)
        label = classify_exit(position,duration)
        forced = advance or any(e['rating_status']=='DISLIKE' and abs(e['at']-end['at'])<=5 for e in marks)
        row.update(label=label,progress=min(position/duration,1.),
                   seconds=min(position,duration),duration=duration,complete=int(label=='completion'),
                   early=int(label=='skip' and not forced),partial=int(label=='partial'),
                   late=int(bool(nxt) and position/duration>.30 and not forced),
                   explicit=int(bool(nxt) and not forced))
    return row


def capture(reader, obs, facts, *, include_ordinary=False):
    conn = reader.conn
    a,z = obs['since'],obs['until']
    account, = {p['account_id'] for p in obs['plays']}
    radio,generated = provenance(conn,obs)
    ordinary = set()
    if include_ordinary:
        ordinary = {key for key, in conn.execute("""
            SELECT id FROM playlist_scopes WHERE kind='shared' AND group_name IS NULL
            AND (origin IS NULL OR origin='ordinary') AND radio_origin=0 AND id LIKE 'PL%'""")}
    plays = [dict(r) for r in conn.execute("""
        SELECT p.id,p.account_id,p.played_at,p.video_id,p.recording_id,p.playlist_ytm_id,
               p.is_generated,coalesce(p.browser_audible_s,p.audible_s) audible,t.duration_s length
        FROM play_events p JOIN play_event_sources l ON l.event_id=p.id AND l.source='live'
        LEFT JOIN track_sources t ON t.video_id=p.video_id
        WHERE p.played_at>=? AND p.played_at<? ORDER BY p.played_at,p.id""",(a,z))]
    changed = set()
    for p,old in zip(plays,obs['plays'],strict=True):
        if any(p[k]!=v for k,v in old.items() if k!='recording_id'):
            raise ValueError('Live history changed since the audit')
        if p['recording_id']!=old['recording_id']:
            changed.add(p['id'])
    raw = [dict(r) for r in conn.execute("""
        SELECT account_id,video_id,playlist_ytm_id,at,kind,position,duration,paused,rating_advance,rating_status
        FROM player_events WHERE at>=? AND at<? AND kind IN
        ('next','track_exit','ended','bye','state','tick','confirmed_rating') ORDER BY at,id""",(a,z))]
    counts = Counter('raw_'+e['kind'] for e in raw)
    counts['identity_drift'] = len(changed)
    state_since = min((e['at'] for e in raw if e['kind']=='state'),default=z)
    ratings = defaultdict(set)
    for t,status,rid,who in facts['actions']:
        if who==account:
            ratings[rid].add((t,status))
    lookup = {r['key']:r['id'] for r in facts['catalog']}
    catalog = set(lookup.values())
    albums = sorted({(album,lookup[key]) for album,key in reader.rec_evidence.repository.album_memberships()
                     if key in lookup})
    rows = []
    session = 0
    last = None
    for p,events,stop in attribute(plays,raw,z,counts):
        t,key,rid = p['played_at'],p['playlist_ytm_id'],p['recording_id']
        if not last or key!=last[0] or t-last[1]>=1800 or day(t)!=day(last[1]):
            session += 1
            index = 0
        last = key,t
        index += 1
        kind = source(key,p['is_generated'],radio,generated)
        if kind=='other' and key in ordinary and key not in generated and p['is_generated']==0:
            kind = 'ordinary'
        counts[kind] += 1
        if kind not in ('album','generated','inferred','ordinary'):
            continue
        if rid not in catalog or p['id'] in changed:
            counts[kind+'_unmapped'] += 1
            continue
        audio = p['audible'] if t+1800<z else None
        r = response(events,t,stop,ratings[rid],state_since,p['length'],audio)
        r.update(id=rid,at=t,key=key,session=session,index=index,source=kind,day=day(t))
        if audio is not None:
            r['ready'] = max(t+1800,stop)
        rows.append(r)
    lists = placements(conn,account,z,{r['key'] for r in rows if r['source']!='album'})
    extra = orders(conn,obs,{r['key'] for r in rows if r['source']=='generated'})
    next_since = min((e['at'] for e in raw if e['kind']=='next'),default=z)
    return dict(rows=rows,counts=counts,albums=albums,lists=lists,state_since=state_since,
                next_since=next_since,**extra)


def incumbent(facts, rows):
    import numpy as np
    indices = {r['id']:i for i,r in enumerate(facts['catalog'])}
    for fold in facts['folds']:
        eligible = set(fold['eligible'])
        members = defaultdict(list)
        mask = []
        for r in facts['catalog']:
            mask.append(r['key'] in eligible)
            if mask[-1] and r['group']:
                members[r['group']].append(r['key'])
        scores = collaborative(facts,fold,members,False)
        ranks = [percentile(np.where(mask,v,np.nan)) for v in scores]
        for r in rows:
            if fold['start']<=r['at']<fold['stop']:
                i = indices[r['id']]
                r.update(svd=float(ranks[0][i]),ppr=float(ranks[1][i]),
                         modeled=bool(mask[i] and all(np.isfinite(v[i]) for v in scores)))


def freeze(database,observations,directory):
    receipt = json.loads((directory/'choices/receipt.json').read_text())
    if digest(observations)!=receipt['observations']:
        raise ValueError('Different audit window')
    _,facts = read(directory/'choices')
    with snapshot(database) as reader:
        data = capture(reader,json.loads(observations.read_text()),facts)
    print(data['counts'],len(data['rows']),flush=True)
    with threadpool_limits(1):
        incumbent(facts,data['rows'])
    target = directory/'behavior-study'
    target.mkdir(exist_ok=False)
    path = target/'inputs.json'
    path.write_text(json.dumps(data,sort_keys=True,allow_nan=False))
    receipt['inputs'] = digest(path)
    (target/'receipt.json').write_text(json.dumps(receipt))
    print(receipt)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('database','observations','directory'):
        parser.add_argument(name,type=Path)
    freeze(**vars(parser.parse_args()))
