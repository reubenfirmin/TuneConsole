"""Rebuild Home placements offline. All arms share one read-only group and catalog snapshot."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
from threadpoolctl import threadpool_limits

from yt_playlist.library import personal_scores
from yt_playlist.rec import (candidate_policy, fresh_pool, group_home, group_learning, group_viz,
                             embedding_training, home_cards, rec_params, recording_ranking, stored_groups, vector_math)
from yt_playlist.rec.eligibility import home_exclusions
from yt_playlist.rec.taste_analysis import era_distribution, taste_breadth
from yt_playlist.repos import live_group_queries
from .intent_inputs import rating_inputs
from .intent_lists import Batch
from .intent_models import current
from .intent_replay import (affinities, break_ties, graph_support, intent, music_inputs,
                            musical_baskets, musical_neighbors, percentile)
from .recommendation_library import snapshot


def rebuild(reader, rows, now):
    """Run worker scoring and lane placement without publishing or reading existing pool order."""
    collab = personal_scores._compute_collaborative(reader,now)
    content,generation = personal_scores._compute_content_scores(reader,now)
    cuts = reader.rec_candidates.deep_cuts(limit=int(rec_params.get_param(reader,'modes_pool_limit')))
    baseline = personal_scores.PersonalScores((),now,now,collab,content,generation,
        vector_math.percentile_scores({r['key']:r['artist_plays'] for r in cuts}),
        frozenset(reader.rec_query.top_played_keys(limit=8)) if collab else frozenset())
    subjects = {r['id']:dict(identity_key=r['key'],in_library=r['library']) for r in rows}
    placements = recording_ranking._placements(reader,subjects,baseline,now,None)
    pools = {}
    for lane in ('wheelhouse','explore','comfort','fresh'):
        active = [t for t in placements['home','all',lane] if t.order_key is not None]
        pools[lane] = [t.recording_id for t in sorted(active,key=lambda t:(t.order_key,t.recording_id))]
    return pools, len(collab.scores) if collab else 0


def candidates(reader, rows, now):
    library = [r['key'] for r in rows if r['library']]
    discovery = [r['key'] for r in rows if not r['library']]
    available = reader.rec_query.group_candidates(library)
    prior = {r['key']:r for r in reader.rec_candidates.comfort_facts(library)}
    years = reader.rec_query.years_for(library)
    fresh = reader.discovery.discovered_tracks_by_keys(discovery,available_only=True)
    tracks = {}
    for k,t in available.items():
        if k in prior:
            tracks[t['recording_id']] = dict(t,key=k,plays=prior[k]['plays'],year=years.get(k),
                duration=t.get('duration_s'),_radio_fresh=False)
    for t in reader.artists.credited_rows([dict(t,key=k) for k,t in fresh.items() if t.get('video_id')]):
        tracks[t['recording_id']] = dict(t,plays=0,_radio_fresh=True)
    blocked = set(home_exclusions(reader,None,now,check_genres=True))
    muted = reader.rec_model.muted_artists(now)
    fresh_blocks = reader.rec_eligibility.suppressed_candidate_keys(discovery,now)
    blocked.update(fresh_blocks)
    return tracks,prior,blocked,muted


def order(eligible, scores, novelty=None):
    return sorted(eligible,key=lambda rid:(-scores[rid]/(1+novelty[rid] if novelty else 1),rid))


def select(reader, now, count):
    facts,matrix = rating_inputs(reader,dict(since=now,until=now,timezone='America/Costa_Rica'))
    rows = facts['catalog']
    group = live_group_queries.member_keys(reader.conn)
    for r in rows:
        r['group'] = group.get(r['key'])
    indices = {r['id']:i for i,r in enumerate(rows)}
    labels = current(facts)
    negative = {rows[i]['key'] for i,y in labels.items() if not y}
    liked = {rows[i]['key'] for i,y in labels.items() if y}
    baseline, modeled = rebuild(reader,rows,now)
    tracks,prior,blocked,muted = candidates(reader,rows,now)
    blocked.update(negative)
    available = {rid for rid,t in tracks.items() if t['key'] not in blocked and t['artist'] not in muted}
    pool = {lane:[i for i in values if i in available] for lane,values in baseline.items()}
    library = {rid for rid in available if not tracks[rid]['_radio_fresh']}
    fresh = available-library
    plays = {i:t['plays'] for i,t in tracks.items()}
    rest = candidate_policy.comfort_criteria(now,rec_params.get_param(reader,'comfort_min_plays'),
                                            rec_params.get_param(reader,'comfort_recency_full_days'))
    def rested(i):
        last = prior[tracks[i]['key']]['last_played']
        return last is None or last<=rest.month

    raw = intent(rows,labels,matrix)
    affin = affinities(rows,labels,'credit')
    favorites = {i for i in library if rested(i) and (tracks[i]['key'] in liked
                 or affin.get(rows[indices[i]]['credit'],0)>0)}
    every = {i:float(raw['intent'][j]+1) for i,j in indices.items()}
    blended = {i:float(v) for i,v in zip(indices,(percentile(raw['intent'])+percentile(raw['likes']))/2)}
    edges = reader.conn.execute('SELECT recording_a_id,recording_b_id,likeness*evidence_support,scored_at '
                                'FROM recording_neighbor_edges')
    degree,local = graph_support(edges,indices,labels,len(rows))
    graph = {i:1+degree[j] for i,j in indices.items()}
    eligible = reader.rec_evidence.eligible_keys() & {r['key'] for r in rows if r['library']}
    baskets = musical_baskets(music_inputs(reader),eligible)
    dim = int(reader.settings.get_setting('rec_dim') or embedding_training.DIM)
    music = percentile(musical_neighbors(rows, baskets, dim, labels))
    local_music = dict(zip(indices,break_ties(percentile(local),music)))
    data = group_home.inputs(reader,now)
    if data['vibe_rank'].preset:
        raise ValueError('Requires an unsteered snapshot')
    data = group_home.current_context(reader,data,now,steered=False)
    data['memberships'] = group_viz.current_recording_groups(reader.conn)
    data['meta'] = dict(comfort_pool=len(pool['comfort']),year_cuts=None)
    weights = affinities(rows,labels,'group')
    stats = group_learning.current_state(reader,data['preview'],now,estimates_only=True)
    alternative = group_learning.allocation(data['preview'],stats,{g:1+w for g,w in weights.items()})
    policy = reader.tracks.version_policy()
    preparation = {'dists':(taste_breadth(reader)['families'],dict(era_distribution(reader)))}
    summary,panels = {},{}
    for name,score in [('production',None),('graph',graph),('intent',every),('blend',blended),
                       ('allocation',None),('both',every),('favorites',every),('local_music',local_music)]:
        if name in ('both','allocation'):
            context = dict(data,allocation=alternative)
        else:
            context = data
        restricted = name not in ('both','favorites')
        if score is None:
            ordered = pool
        else:
            sources = pool if restricted else dict(wheelhouse=library,explore=library,fresh=fresh,comfort=favorites)
            ordered = {lane:order(values,score,plays if lane=='explore' else None)
                       for lane,values in sources.items()}
        slots = {}
        for lane,items in ordered.items():
            slot = fresh_pool.SLOTS[0] if lane=='fresh' else stored_groups.source(lane)
            slots[slot] = [dict(tracks[rid],lane=lane,pool_rank=j,reason='',serving_context={})
                           for j,rid in enumerate(items)]
        batch = Batch(slots)
        panel = []
        def record(lane,items,epoch,g=None):
            keys = [t['key'] for t in items]
            assert not set(keys)&blocked and not any(t.get('artist') in muted for t in items)
            assert len(set(keys))==len(keys)
            panel.append(dict(lane=lane,epoch=epoch,group=g,items=[t['recording_id'] for t in items]))
        record('fresh',fresh_pool.pick(reader,now,mix_candidates=batch),0)
        # The proposed pool already enforces rest. Prevent the old minimum
        # play gate from undoing explicit artist support during assembly.
        check = stored_groups.comfort_tracks if restricted else lambda store,tracks,now: tracks
        with patch.object(stored_groups,'comfort_tracks',check):
            for epoch in range(count):
                cards = group_home.assemble(reader,now,epoch,context,mix_candidates=batch,version_policy=policy)
                for card in cards:
                    proto = home_cards._complete_card(reader,card,now,epoch,preparation,None)
                    record(card['lane'],proto['tracks'],epoch,card['group_id'])
        panels[name] = panel
        summary[name] = {lane:len(values) for lane,values in ordered.items()}
        print(name,summary[name],len(panel),flush=True)
    fingerprint = sha256(json.dumps(sorted(group.items())).encode()).hexdigest()
    facts = {i:dict(artist=rows[indices[i]]['credit'],genre=rows[indices[i]]['genre'],
                    plays=t['plays'],liked=t['key'] in liked,group=group.get(t['key'])) for i,t in tracks.items()}
    return dict(now=now,modeled=modeled,groups=len(data['allocation']),membership=fingerprint,
                pool_sizes=summary,panels=panels,tracks=facts)


def compare(boards):
    reference = boards['panels']['production']
    keys = [(card['epoch'],card['lane']) for card in reference]
    summary = {}
    for name,panel in boards['panels'].items():
        if keys!=[(card['epoch'],card['lane']) for card in panel]:
            raise ValueError('Missing or unpaired cards')
        lanes = {}
        for lane in sorted({card['lane'] for card in panel}):
            pairs = [(a,b) for a,b in zip(reference,panel) if a['lane']==lane]
            items = [i for _,b in pairs for i in b['items']]
            rows = [boards['tracks'][str(i)] for i in items]
            lanes[lane] = dict(cards=len(pairs),slots=len(items),distinct=len(set(items)),
                artists=len({r['artist'] for r in rows}-{None}),genres=len({r['genre'] for r in rows}-{None}),
                unheard=sum(not r['plays'] for r in rows),liked=sum(r['liked'] for r in rows),
                group_changed=sum(a['group']!=b['group'] for a,b in pairs),
                displaced=sum(len(set(a['items'])-set(b['items'])) for a,b in pairs))
        summary[name] = lanes
    return summary


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('database',type=Path,nargs='?')
    parser.add_argument('--now',type=int)
    parser.add_argument('--count',type=int,default=24)
    args = parser.parse_args()
    path = args.directory/'boards.json'
    if args.database:
        if args.now is None:
            parser.error('Capture requires --now')
        with threadpool_limits(1), snapshot(args.database) as reader:
            result = select(reader,args.now,args.count)
        path.write_text(json.dumps(result))
    summary = compare(json.loads(path.read_text()))
    (args.directory/'board-summary.json').write_text(json.dumps(summary,indent=2))
    print(summary['both'])
