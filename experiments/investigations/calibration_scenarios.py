"""Controlled schedules for checking the limits of personal calibration."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np

from .listener_calibration import Rates


PROFILES = ('one_artist_albums','own_rotation','generated_narrow','generated_broad',
            'skewed_exposure','switch','sparse','no_feedback','frequent_skips')


def schedule(profile,date,rng):
    """The same observed starts and outcomes feed all estimators."""
    rates = np.full(10,.30)
    rates[0] = .95
    exposure = np.full(10,.1)
    if profile=='one_artist_albums':
        exposure[:] = 0
        exposure[0] = 1
    elif profile=='own_rotation':
        exposure[:] = 0
        exposure[:3] = 1/3
        rates[:3] = [.94,.88,.92]
    elif profile in ('generated_broad','skewed_exposure'):
        rates[:] = .85
        if profile=='skewed_exposure':
            exposure[:] = .03
            exposure[0] = .73
    elif profile=='switch' and date>=30:
        rates[0],rates[1] = .30,.95
    elif profile=='sparse':
        rates[:3] = .9
    elif profile=='frequent_skips':
        rates[:] = .35
    keep = {'sparse':.1,'no_feedback':0}.get(profile,1.)
    artists = rng.choice(10,size=6,p=exposure)
    observed = [(int(a),int(rng.random()<rates[a])) for a in artists if rng.random()<keep]
    return rates,artists,observed


def slate(scores,eligible,tolerance):
    """Round robin among plausible leaders. No prior exposure means no inferred interest."""
    ordered = sorted(eligible,key=lambda i:-scores[i])
    if not ordered:
        return []
    top = scores[ordered[0]]
    choices = [i for i in ordered if scores[i]>=top-tolerance]
    return [choices[i%len(choices)] for i in range(5)]


def trial(profile,seed):
    rng = np.random.default_rng(seed)
    model = Rates()
    plays = Counter()
    results = defaultdict(list)
    for date in range(60):
        rates,artists,observed = schedule(profile,date,rng)
        predictions = [model.predict({'artist':a},date) for a in range(10)]
        if date>=30:
            # Predict expected responses before the day's exposures arrive.
            for k in predictions[0]:
                results[k].append(np.mean([(predictions[a][k]-rates[a])**2 for a in artists]))
            supported = [int(a) for a in rng.permutation(10) if plays[a]]
            for method,k,band in [('forced','artist_blend',1.),('adaptive','artist_blend',.05),
                                  ('responsive','responsive',.05),
                                  ('small','artist2',.05),('recent','artist_week',.05),
                                  ('wide','artist_blend',.10),('strict','artist_blend',.02)]:
                picks = slate([p[k] for p in predictions],supported,band)
                results[method+'_response'].append(rates[picks].mean())
                results[method+'_artists'].append(len(set(picks)))
            results['count_response'].append(rates[max(supported,key=plays.get)])
        plays.update(artists)
        for a,y in observed:
            model.observe({'artist':a},y,predictions[a],date)
    return {k:float(np.mean(v)) for k,v in results.items()}


def selection_trial(profile,seed):
    """Three of six new songs. Only artist affects the simulated response."""
    from .selection_replay import DAY, Listener, breadth, chances
    rng = np.random.default_rng(seed)
    listener = Listener()
    plays = Counter()
    results = defaultdict(list)
    source = {'one_artist_albums':'album','own_rotation':'ordinary'}.get(profile,'generated')
    for date in range(60):
        rates,artists,observed = schedule(profile,date,rng)
        cut = date*DAY
        listener.advance(cut)
        candidates = []
        for i,a in enumerate(artists):
            r = dict(id=date*6+i,artist=int(a),source=source,group=None,album=None,
                     session=date,cut=cut,ready=cut+3600,marks=[])
            s = listener.scores(r,cut)
            s['artist_count'] = plays[a]
            candidates.append((r,s))
        # The generator records observed outcomes by artist. All six songs
        # have distinct IDs and slots by the same artist are interchangeable.
        for a,y in observed:
            next(r for r,s in candidates if r['artist']==a and 'complete' not in r)['complete'] = y
        listener.compare(candidates,cut)
        if date>=30:
            rng.permutation(10)  # Preserve the exact schedule used by trial().
            for k in ('neutral','artist_count','calibrated','learned','stable','recent'):
                w = chances([s[k] for r,s in candidates])
                results[k].append(float(w@rates[artists]/3))
                results[k+'_artists'].append(breadth(w,artists))
        plays.update(artists)
        for r,s in candidates:
            listener.enqueue(r['id'],r)
    return {k:float(np.mean(v)) for k,v in results.items()}


def report(directory,repeats=48,selection=False):
    summary = {}
    for profile in PROFILES:
        simulate = selection_trial if selection else trial
        draws = [simulate(profile,274700+i) for i in range(repeats)]
        summary[profile] = {k:float(np.mean([v[k] for v in draws])) for k in draws[0]}
        if selection:
            print(profile,*(round(summary[profile][k],4) for k in
                  ('neutral','artist_count','calibrated','learned','recent')),flush=True)
            continue
        print(profile,*(round(summary[profile][k],4) for k in
              ('personal','artist2','artist12','artist48','artist_week','adaptive',
               'forced_response','adaptive_response','adaptive_artists')),flush=True)
    (directory/('selection' if selection else 'calibration')/'scenarios.json').write_text(
        json.dumps(summary,sort_keys=True,allow_nan=False))


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--selection',action='store_true')
    args = parser.parse_args()
    report(args.directory,selection=args.selection)
