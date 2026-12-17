"""Offline listener histories and rolling forecasts for the dimension studies."""
from collections import Counter, defaultdict
from math import log1p

import numpy as np
from scipy.special import expit

from .intent_history import DAY
from .listener_calibration import CHANNELS


LEVELS = ('id','artist','album','group')
BLOCKS = ('affinity','appetite','fatigue','familiarity','interest')
ARMS = ('exposure','enduring','full','no_confidence',
        *('no_'+k for k in BLOCKS),*('no_'+k for k in LEVELS[:3]))


def by_date(rows,field):
    days = defaultdict(list)
    for r in rows:
        if field in r:
            days[r['cut']].append(r[field])
    return [sum(v)/len(v) for v in days.values()]


def reliability(values):
    """Independent dates increase support. Conflicting outcomes reduce it."""
    n = len(values)
    if not n:
        return 0.
    mean = sum(values)/n
    return n/(n+2)*(1-2*mean*(1-mean))


def concentration(rows):
    """Chance that two distinct earlier starts share an artist."""
    counts = Counter(r['artist'] for r in rows if r['artist'] is not None)
    n = sum(counts.values())
    if n>=10:
        return sum(v*(v-1) for v in counts.values())/(n*(n-1))


class Snapshot:
    """All decisions sharing a cutoff see the same preceding history."""
    def __init__(self,rows,cut,actions=(),panels=()):
        self.cut = cut
        self.recent = cut-7*DAY
        self.history = defaultdict(list)
        self.commands = defaultdict(list)
        self.shown = Counter()
        self.marks = {}
        self.cache = {}
        past = [r for r in rows if r['ready']<cut]
        self.n = len(past)
        for j,r in enumerate(past):
            for k in LEVELS:
                if r[k] is not None:
                    self.history[k,r[k]].append((j,r))
            for at,status in r['marks']:
                if at<cut and at>=self.marks.get(r['id'],(0,None))[0]:
                    self.marks[r['id']] = (at,status)
        for a in actions:
            if a['ready']<cut:
                for k in LEVELS:
                    if a[k] is not None:
                        self.commands[k,a[k]].append(a['at'])
        for p in panels:
            if p['at']<cut and p['surface']=='home':
                self.shown.update(i for i,_ in p['items'] if i is not None)
        self.base = {}
        for key in CHANNELS:
            vals = [r[key] for r in past if key in r and (key!='return' or r['mature']<cut)]
            self.base[key] = (sum(vals)+.5)/(len(vals)+1)
        artists = Counter(r['artist'] for r in past if r['artist'] is not None)
        self.share = max(artists.values(),default=0)/max(1,sum(artists.values()))
        recent = concentration([r for r in past if r['at']>=self.recent])
        older = concentration([r for r in past if r['at']<self.recent])
        self.shift = None
        if recent is not None and older is not None:
            self.shift = 'narrower' if recent>older else 'broader'

    def level(self,k,value):
        if (k,value) in self.cache:
            return self.cache[k,value]
        indexed = self.history[k,value]
        old = [r for _,r in indexed if r['at']<self.recent]
        recent = [r for _,r in indexed if r['at']>=self.recent]
        cmds = self.commands[k,value]
        result = {}
        def add(block,name,x,confidence=1.):
            result[block,k,name] = (x*confidence,x)
        add('familiarity','plays',log1p(len(old)))
        add('familiarity','dates',log1p(len({r['cut'] for r in old})))
        if k=='id':
            add('fatigue','recent',log1p(len(recent)))
            add('fatigue','gap',DAY/(DAY+self.cut-indexed[-1][1]['at']) if indexed else 0)
            add('fatigue','intervening',1/(self.n-indexed[-1][0]) if indexed else 0)
        else:
            add('appetite','activity',log1p(len(recent)))
        for block,part in (('affinity',old),('appetite',recent)):
            add(block,'commands',log1p(sum((t<self.recent)==(block=='affinity') for t in cmds)))
            for field in ('complete','early','late','pause'):
                v = by_date(part,field)
                delta = sum(v)/len(v)-self.base[field] if v else 0
                add(block,field,delta,reliability(v))
            # Count only active marks on distinct recordings. A withdrawal cancels a vote.
            marks = {r['id']:self.marks[r['id']] for r in part if r['id'] in self.marks}
            for status in ('LIKE','DISLIKE'):
                add(block,status,log1p(sum(s==status and (t<self.recent)==(block=='affinity')
                                           for t,s in marks.values())))
        self.cache[k,value] = result
        return result

    def describe(self,r):
        x = {('control','base','shown'):(log1p(self.shown[r['id']]),)*2}
        for source in ('album','ordinary'):
            x['control','base',source] = (int(r['source']==source),)*2
        for k in LEVELS:
            x.update(self.level(k,r[k]))
        return x

    def support(self,r):
        # Use the best-supported specific subject, avoiding double-counted dates.
        sets = [by_date([v for _,v in self.history[k,r[k]]],'complete') for k in LEVELS[:3]]
        v = max(sets,key=len)
        return len(v),('unknown' if not v else 'consistent' if min(v)==max(v) else 'mixed')


def columns(keys,arm):
    def keep(block,level,_):
        if arm=='exposure':
            return block in ('control','familiarity','fatigue')
        if arm=='enduring':
            return block!='appetite'
        if arm=='no_interest':
            return level!='group'
        return arm not in ('no_'+block,'no_'+level)
    return [i for i,key in enumerate(keys) if keep(*key)]


def fit(x,y,test,weights,penalty=30):
    """Weighted ridge on earlier observations. Bound predictions to probabilities."""
    w = weights/weights.sum()
    mean = w@x
    centered = x-mean
    scale = np.maximum(.1,np.sqrt(w@(centered**2)))
    z = centered/scale
    avg = w@y
    matrix = (z.T*weights)@z+penalty*np.eye(z.shape[1])
    beta = np.linalg.solve(matrix,z.T@(weights*(y-avg)))
    return np.clip(avg+(test-mean)/scale@beta,0,1)


def predict(past,x,items,cut,arms=ARMS,channels=CHANNELS):
    """Only resolved labels train each outcome or choose its time scale."""
    keys = list(x[0])
    train = np.array([list(r['x'].values()) for r in past]).reshape(len(past),len(keys),2)
    test = np.array([list(v.values()) for v in x])
    masks = {a:columns(keys,a) for a in arms}
    for r in items:
        r['forecast'] = {}
    for name in channels:
        ids = [i for i,r in enumerate(past) if name in r and
               (r['mature'] if name=='return' else r['ready'])<cut]
        y = np.array([past[i][name] for i in ids])
        dates = np.array([past[i]['cut'] for i in ids])
        base = (sum(y)+.5)/(len(ids)+1)
        values = {'personal':np.full(len(x),base)}
        for a in (*arms,'fast'):
            mask = masks['full' if a=='fast' else a]
            raw = int(a=='no_confidence')
            weights = 2.**((dates-cut)/(7*DAY)) if a=='fast' else np.ones(len(ids))
            values[a] = (fit(train[ids,:,raw][:,mask],y,test[:,mask,raw],weights)
                         if len(ids) and len(set(y))>1 else values['personal'])
        losses = [sum((past[i]['forecast'][name][a]-v)**2 for i,v in zip(ids,y))
                  for a in ('full','fast')]
        weight = expit(2*(losses[0]-losses[1]))
        values['adaptive'] = (1-weight)*values['full']+weight*values['fast']
        for i,r in enumerate(items):
            r['forecast'][name] = {a:round(float(v[i]),12) for a,v in values.items()}
