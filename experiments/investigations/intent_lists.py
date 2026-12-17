"""Pair current and intent-based selection within the same read-only production pools."""
import argparse
from collections import Counter
import json
from pathlib import Path
import random
from unittest.mock import patch

import numpy as np
from scipy.special import expit
from threadpoolctl import threadpool_limits

from yt_playlist.rec import fresh_pool, group_home, group_viz, home_cards, radio_ranking, radio_rotation, stored_groups
from yt_playlist.rec.eligibility import home_exclusions
from . import recommendation_tiers
from .intent_inputs import load
from .intent_models import current, graph_scores, neighbors, predict
from .recommendation_library import RadioCandidates, snapshot


def preference(inputs):
    facts, matrix, edges = inputs
    labels = current(facts)
    seeds = {i for i,y in labels.items() if y}
    scores,_ = predict(matrix, labels)
    graph = graph_scores(matrix,edges,seeds)
    keys = [row['key'] for row in facts['catalog']]
    kept = set(np.random.default_rng(2728).permutation(sorted(seeds))[len(seeds)//10:])
    def fill(values, fallback=graph):
        return dict(zip(keys, np.where(matrix.any(axis=1), values, fallback).tolist()))
    return dict(likes=fill(scores['likes']), logistic=fill(expit(scores['logistic'])),
                withheld=fill(neighbors(matrix,kept), graph_scores(matrix,edges,kept)))


def support(inputs, seeds):
    facts, matrix, edges = inputs
    keys = [r['key'] for r in facts['catalog']]
    indices = {i for i,k in enumerate(keys) if k in seeds}
    graph = graph_scores(matrix,edges,indices)
    cosine = neighbors(matrix, indices, count=1)
    return {k for k,v in zip(keys,graph) if v>0}, {k for k,v in zip(keys,cosine) if v>0}


class Batch:
    """Supply changed rank order to production selectors without publishing pools."""
    def __init__(self, pools, score=None, liked=()):
        self.pools = {}
        for slot, items in pools.items():
            if score is not None:
                if slot[-1]=='comfort':
                    items = [t for t in items if t['key'] in liked]
                items = sorted(items, key=lambda t:(-score[t['key']],t['key']))
            self.pools[slot] = items

    def candidates(self, slots, facts_only=False):
        return {k:self.pools[k] for k in slots if k in self.pools}

    def selected_tracks(self, slot, items):
        return [dict(item,serving_context=dict(item.get('serving_context') or {})) for item in items]


def home(reader, inputs, now, scores):
    from yt_playlist.rec.taste_analysis import era_distribution, taste_breadth
    facts = inputs[0]
    keys = [r['key'] for r in facts['catalog']]
    labels = current(facts)
    liked = {keys[i] for i,y in labels.items() if y}
    banned = {keys[i] for i,y in labels.items() if not y}
    data = group_home.inputs(reader,now)
    if data['vibe_rank'].preset:
        raise ValueError('This comparison needs unsteered Home pools')
    data = group_home.current_context(reader,data,now,steered=False)
    data['memberships'] = group_viz.current_recording_groups(reader.conn)
    slots = [stored_groups.source(k) for k in ('wheelhouse','explore','comfort')]+list(fresh_pool.SLOTS)
    raw = reader.recommendations.complete_candidates(slots)[0]
    allowed = set(keys)-banned
    pools = {s:[t for t in v if t['key'] in allowed] for s,v in raw.items()}
    policy = reader.tracks.version_policy()
    blocked = home_exclusions(reader,None,now,check_genres=True)
    muted = reader.rec_model.muted_artists()
    fresh_blocks = reader.rec_eligibility.suppressed_candidate_keys(
        list({t['key'] for s in fresh_pool.SLOTS for t in pools.get(s,())}),now)
    preparation = {'dists': (taste_breadth(reader)['families'],dict(era_distribution(reader)))}
    counts = {str(s):[len(v),len(pools[s])] for s,v in raw.items()}
    # Secondary Comfort comparison. Maintain the same prepared set and
    # rest check. Allow songs by a liked artist without a play-count bonus.
    artists = {r['credit'] for r in facts['catalog'] if r['key'] in liked}-{None}
    expanded = {r['key'] for r in facts['catalog'] if r['credit'] in artists} | liked
    panels = {}
    for name,score in {'current':None, **scores, 'artist':scores['likes']}.items():
        batch = Batch(pools,score,expanded if name=='artist' else liked)
        panel = {}
        def record(lane, tracks):
            excluded = fresh_blocks if lane=='fresh' else blocked
            assert all(t['key'] not in banned and t['key'] not in excluded and
                       t.get('artist') not in muted for t in tracks)
            panel.setdefault(lane,[]).append([t['key'] for t in tracks])
        record('fresh',fresh_pool.pick(reader,now,mix_candidates=batch))
        for epoch in range(12):
            cards = group_home.assemble(reader,now,epoch,data,mix_candidates=batch,version_policy=policy)
            for card in cards:
                proto = home_cards._complete_card(reader,card,now,epoch,preparation,None)
                record(card['lane'],proto['tracks'])
        panels[name] = panel
        counts[name] = {lane:sum(map(len,lists)) for lane,lists in panel.items()}
        print(name,counts[name],flush=True)
    plays = {t['key']:t.get('plays') or 0 for v in pools.values() for t in v}
    return dict(counts=counts,panels=panels,plays=plays)


def radio(reader, inputs, now, scores):
    old,_ = recommendation_tiers.neighbors(reader, now)
    seeds = recommendation_tiers.seeds_for(reader, now)
    graph, content = support(inputs, seeds)
    sets = dict(old=set(old), graph=graph, content=content, both=graph|content)
    original = radio_ranking.select_next
    candidate = radio_ranking.candidate_score
    pairs, attempts = [], []
    counters = Counter(seeds=len(seeds))

    def paired(eligible, history, **options):
        source = radio_rotation.source(eligible, history, options['comfort'])
        tier = {t['key'] for t in source}
        state = options['rng'].getstate()
        chosen = original(eligible, history, **options)
        picks = dict(current=chosen)
        for name, prior in scores.items():
            rng = random.Random()
            rng.setstate(state)

            def alternate(track, **terms):
                terms['prior'] = prior.get(track['key'], 0.)
                return candidate(dict(track, plays=0, _radio_comfort=False), **terms)

            with patch.object(radio_ranking, 'candidate_score', alternate):
                picks[name] = original(eligible, history, **{**options, 'rng':rng})
        attempts.append((chosen, picks, tier))
        return chosen

    model = RadioCandidates(reader, now)
    try:
        with patch.object(radio_ranking, 'select_next', paired):
            for index, mode in enumerate(sorted(model.lazy_modes, key=str)):
                pool = model._initial_track_group_pool(mode)
                if len(pool)<2:
                    continue
                model.rng.seed(57000+index)
                attempts.clear()
                picked = model.next_track([pool[0]],current=pool[0])
                if not picked:
                    continue
                accepted = [a for a in attempts if a[0] is picked]
                if len(accepted)!=1:
                    counters['unresolved'] += 1
                    continue
                _, picks, tier = accepted[0]
                counters['candidates'] += len(tier)
                for k, supported in sets.items():
                    counters[k+'_empty'] += int(not tier & supported)
                    counters[k+'_supported'] += len(tier & supported)
                counters['rescued'] += int(not tier & sets['old'] and bool(tier & sets['both']))
                pairs.append(dict(seed=pool[0]['key'], **{k:v['key'] for k,v in picks.items()}))
                if len(pairs)==100:
                    break
    finally:
        model.close()
    return dict(counts=counters, pairs=pairs)


def summarize(inputs, home_report, radio_report):
    facts, matrix, edges = inputs
    rows = facts['catalog']
    index = {row['key']:i for i,row in enumerate(rows)}
    labels = current(facts)
    plays = home_report['plays']
    panels = home_report['panels']
    result = {}
    for lane in [*panels['current'],'radio']:
        methods = {}
        for name, panel in panels.items():
            if name=='artist' and lane!='comfort':
                continue
            if lane=='radio':
                cards = [[p[name]] for p in radio_report['pairs']]
                links = [(p['seed'],p[name]) for p in radio_report['pairs']]
            else:
                cards = panel[lane]
                links = [(a,b) for card in cards for a,b in zip(card,card[1:])]
            comparison = 'likes' if name=='withheld' else 'current'
            reference = ([[p[comparison]] for p in radio_report['pairs']] if lane=='radio'
                         else panels[comparison][lane])
            items = [t for card in cards for t in card]
            ix = [index[t] for t in items if t in index]
            musical = [float(matrix[index[a]] @ matrix[index[b]]) for a,b in links
                       if a in index and b in index and matrix[index[a]].any() and matrix[index[b]].any()]
            methods[name] = dict(slots=len(items), unknown=len(items)-len(ix), unique=len(set(items)),
                duplicate=sum(len(card)-len(set(card)) for card in cards),
                artists=len({rows[i]['credit'] for i in ix}-{None}),
                genres=len({rows[i]['genre'] for i in ix}-{None}),
                fit=round(float(np.mean(musical)),3) if musical else None, links=len(musical),
                displaced=sum(len(set(a)-set(b)) for a,b in zip(reference,cards,strict=True)),
                likes=sum(labels.get(i)==1 for i in ix), dislikes=sum(labels.get(i)==0 for i in ix),
                unplayed=sum(plays.get(k)==0 for k in items) if lane!='radio' else None)
        result[lane] = methods
    return result


def sensitivity(inputs):
    facts, matrix, edges = inputs
    perturbed = [dict(row,plays=1000+i,playlists=[i%2]) for i,row in enumerate(facts['catalog'])]
    original = preference(inputs)
    altered = preference((dict(facts,catalog=perturbed),matrix,edges))
    assert original==altered
    return sum(not np.isclose(v,original['withheld'][k]) for k,v in original['likes'].items())


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('database',type=Path)
    parser.add_argument('--now',type=int,required=True)
    parser.add_argument('--surface',choices=['radio','home','report'],required=True)
    args = parser.parse_args()
    inputs = load(args.directory)
    if args.surface=='report':
        runs = [json.loads((args.directory/f'{name}.json').read_text()) for name in ('home','radio')]
        assert all(run['now']==args.now for run in runs)
        with threadpool_limits(1):
            print('Changed scores after withholding Likes',sensitivity(inputs))
            report = summarize(inputs,*runs)
        (args.directory/'summary.json').write_text(json.dumps(report,indent=2))
        for lane,methods in report.items():
            for name,values in methods.items():
                print(lane,name,values)
        raise SystemExit
    with threadpool_limits(1), snapshot(args.database) as reader:
        scores = preference(inputs)
        if args.surface=='radio':
            report = radio(reader, inputs, args.now, scores)
        else:
            report = home(reader, inputs, args.now, scores)
    report['now'] = args.now
    (args.directory/(args.surface+'.json')).write_text(json.dumps(report,indent=2))
    print(report['counts'])
