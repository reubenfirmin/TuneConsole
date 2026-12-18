"""Freeze the extra choice evidence against the original dated replay."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from yt_playlist.core import album_choice_capture
from yt_playlist.rec import choice_attribution as attribution, recurring_choice_fit, recurring_vibe_selections
from yt_playlist.repos import mix_choices
from .intent_inputs import digest
from .intent_replay import load
from .recommendation_audit import visible_options
from .recommendation_library import snapshot
from .recurring_choice_live import frozen_ledger


def menu_rows(reader, database, obs):
    ledger = frozen_ledger(reader.conn,database)
    offers = {}
    for kind,identity in sorted(ledger.references):
        if kind!='opportunity':
            continue
        m = ledger.get(kind,identity)
        if m['format'] not in ('mixes','albums','search') or not (
                obs['since']<=m['at'] and max(m['at'],m['observed_at'])<obs['until']):
            continue
        offers[identity] = m
    events = [r for kind,i in sorted(ledger.references) if kind=='response'
              and (r:=ledger.get(kind,i))['opportunity_id'] in offers
              and max(r['at'],r['observed_at'])<obs['until']]
    # Do not erase a choice retroactively with future withdrawal data.
    if any(r['kind']=='withdraw' for r in events):
        raise ValueError('Replay withdrawals at each offer boundary')
    events = attribution.observed_responses(events,obs['until'])
    grouped = attribution.by_offer(events)
    rows,seen,counts = [],set(),Counter()
    for item in attribution.actions(offers,events,obs['horizon']):
        m,c = item['offer'],item['choice']
        fmt = m['format']
        counts[fmt+'_actions'] += 1
        if c['kind']!='choice' or m['id'] in seen:
            continue
        seen.add(m['id'])
        available = max(c['at'],c['observed_at'],m['observed_at'],m.get('context_at') or 0)
        if fmt=='search':
            rows.append(dict(fmt=fmt,at=available,id=item['option']['recording_id']))
            continue
        shown = visible_options(m,c,grouped[m['id']])
        if (c['option_id'] not in shown or len(shown)<2
                or max(m['observed_at'],m.get('context_at') or 0)>c['at']):
            counts[fmt+'_visibility_loss'] += 1
            continue
        captured = m.get('recurring') or {}
        original = m['options']
        if m.get('album_pool'):
            original = album_choice_capture.expand(original,ledger.get('artifact',m['album_pool']))
        options = {str(v['id']):v for v in original}
        details = []
        for oid in shown:
            opt = options[oid]
            if fmt=='mixes':
                desc = mix_choices.expand(reader.conn,opt)
                genres = desc.get('genres',[])
                lane = desc['intent']
            else:
                genres = [opt['genre']] if opt.get('genre') else []
                lane = (opt.get('hypothesis') or {}).get('actual') or 'album'
            details.append(dict(lane=lane,genres=genres,position=opt['position'],
                                origin=opt.get('genre_origin'),artist=opt.get('artist') if fmt=='albums' else None))
        issued = [oid for oid in m.get('prediction') or [] if oid in shown]
        scores = [captured.get('options',{}).get(k,{}).get('baseline') for k in shown]
        if m.get('prediction_status')=='issued' and sorted(issued)==sorted(shown):
            scores = [-issued.index(k) for k in shown]
        rows.append(dict(fmt=fmt,at=available,offer=m['at'],picked=shown.index(c['option_id']),
                         options=details,contexts=captured.get('contexts',{}),baseline=scores))
    actual = recurring_choice_fit.observations(offers.values(),events,obs['until'],
                                               attribution=obs['horizon'],since=obs['since'])
    counts.update({'paired_'+k:sum(recurring_choice_fit.live_pair(r) is not None for r in actual[k])
                   for k in ('mix_card','home_vibe')})
    counts['vibes'] = len(recurring_vibe_selections.observations(reader,obs['since'],obs['until']))
    counts.update('offers_'+m['format'] for m in offers.values())
    return rows,counts


def commands(raw, keys, ratings, radio, until):
    """Unknown origins stay proxies. Delay borderline actions until all guards are observable."""
    groups = defaultdict(list)
    for event,kind,key,at,generated,echo in raw:
        groups[kind,event].append((key,at,generated,echo))
    counts,events = Counter(),[]
    for (kind,event),values in groups.items():
        key,t,generated,echo = values[0]
        if generated or event.startswith('radio:'):
            counts['generated_or_radio_rows'] += len(values)
            continue
        if len(values)!=1:
            counts[kind+'_multiple'] += 1
            continue
        counts[kind+'_single'] += 1
        if key not in keys:
            counts[kind+'_unmapped'] += 1
            continue
        rid = keys[key]
        if echo or (kind=='save' and any(abs(at-t)<=600 for at in ratings.get(rid,()))):
            counts['rating_echo'] += 1
            continue
        if any(abs(at-t)<=120 for at in radio):
            counts[kind+'_near_radio'] += 1
            continue
        ready = t+(600 if kind=='save' else 120)
        if ready<until:
            events.append((t,kind,rid,ready))
    last,clean = {},[]
    for t,kind,rid,ready in sorted(events):
        prev = last.get((kind,rid),0)
        last[kind,rid] = t
        if t-prev<=600:
            counts[kind+'_repeat'] += 1
            continue
        clean.append(dict(at=t,ready=ready,source=kind,id=rid))
        counts[kind+'_kept'] += 1
    return clean,counts


def capture(reader, database, obs, facts):
    conn = reader.conn
    a,z = obs['since'],obs['until']
    accounts = {r[3] for r in facts['actions']}
    if len(accounts)!=1 or {r['account_id'] for r in obs['plays']}!=accounts:
        raise ValueError('Account mismatch')
    keys = {r['key']:r['id'] for r in facts['catalog']}
    ratings = defaultdict(list)
    for t,_,rid,_ in facts['actions']:
        ratings[rid].append(t)
    radios = {m['id'] for m in obs['menus'] if m['format']=='radio'}
    radio = [e['at'] for e in obs['events'] if e['opportunity_id'] in radios and e['kind'] in ('choice','start')]
    raw = conn.execute("""SELECT e.event_id,e.kind,e.identity_key,e.at,e.is_generated,
        EXISTS(SELECT 1 FROM player_events p WHERE p.capture_id=e.event_id AND p.kind='confirmed_rating')
        FROM rec_response_events e WHERE e.kind IN ('start','save') AND e.at>=? AND e.at<? ORDER BY e.at,e.id""",(a,z))
    actions,counts = commands(raw,keys,ratings,radio,z)
    menus,extra = menu_rows(reader,database,obs)
    counts.update(extra)
    counts['timed_album_saves'] = conn.execute(
        'SELECT COUNT(*) FROM account_albums WHERE saved_at>=? AND saved_at<?',(a,z)).fetchone()[0]
    counts['album_feedback'] = conn.execute(
        'SELECT COUNT(*) FROM album_feedback WHERE created_at>=? AND created_at<?',(a,z)).fetchone()[0]
    counts.update({'control_'+kind:n for kind,n in conn.execute(
        "SELECT kind,COUNT(*) FROM player_events WHERE kind IN ('feedback','taste_steering') "
        "AND at>=? AND at<? GROUP BY kind",(a,z))})
    lists = defaultdict(list)
    for surface,lane,req,at,key,rank in conn.execute("""
        SELECT surface,lane,request_id,served_at,identity_key,rank FROM rec_served_impressions
        WHERE policy_kind='live' AND surface NOT LIKE 'radio%' AND served_at>=? AND served_at<?
        ORDER BY served_at,request_id,rank,id""",(a,z)):
        lists[surface,lane,req,at].append([keys.get(key),rank])
    panels = [dict(surface=k[0],lane=k[1],at=k[3],items=v) for k,v in lists.items()]
    return dict(actions=actions,menus=menus,panels=panels,counts=counts)


def read(directory):
    receipt = json.loads((directory/'receipt.json').read_text())
    for path,key in [(directory/'evidence.json','evidence'),(directory.parent/'replay.json','data')]:
        if digest(path)!=receipt[key]:
            raise ValueError('Changed study inputs')
    return json.loads((directory/'evidence.json').read_text()),load(directory.parent)


def freeze(database, observations, directory):
    receipt = json.loads((directory.parent/'receipt.json').read_text())
    if digest(observations)!=receipt['observations']:
        raise ValueError('Different observation window')
    facts = load(directory.parent)
    with snapshot(database) as reader:
        data = capture(reader,database,json.loads(observations.read_text()),facts)
    directory.mkdir(exist_ok=False)
    path = directory/'evidence.json'
    path.write_text(json.dumps(data,sort_keys=True))
    receipt['evidence'] = digest(path)
    (directory/'receipt.json').write_text(json.dumps(receipt))
    print(data['counts'],receipt)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database',type=Path)
    parser.add_argument('observations',type=Path)
    parser.add_argument('directory',type=Path)
    args = parser.parse_args()
    freeze(args.database,args.observations,args.directory)
