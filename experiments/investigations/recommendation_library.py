"""Single-process, read-only replay of production selection on a local library."""
from contextlib import closing, contextmanager, nullcontext
import argparse
from collections import Counter
import json
from pathlib import Path
import time
from unittest.mock import patch

from yt_playlist.composition.store import Store
from yt_playlist.rec.radio_candidates import RadioCandidates


@contextmanager
def snapshot(database):
    """Use existing shared file locks without creating files on a read-only mount."""
    database = database.resolve()
    original = Path.open

    def existing_lock(path, mode='r', *args, **kwargs):
        if path.name == '.readers.lock' and mode == 'a+b':
            mode = 'rb'
        return original(path, mode, *args, **kwargs)

    with patch.object(Path, 'open', existing_lock), closing_store(database) as store:
        with store.read_view(pinned=True, seconds=None) as reader:
            if reader.conn.execute('PRAGMA query_only').fetchone()[0] != 1:
                raise RuntimeError('A query-only connection is required')
            yield reader


@contextmanager
def closing_store(database):
    store = Store(database.as_uri() + '?mode=ro')
    with closing(store.conn):
        store._db_path = database
        store.conn.execute('PRAGMA query_only=ON')
        yield store


def replay(reader, now, page_size):
    from yt_playlist.core.listening_calendar import day_at
    from yt_playlist.rec import permanent_taste as learner
    version, _ = learner._inputs(reader, now)
    completed, _ = learner._playback_proofs(reader, now)
    work = dict(inputs=version, until=now, facets={}, sessions={}, earned={},
                completed_plays=completed, after=[-1, -1], ratings_after=[-1, -1])
    learner._supplement(reader, work['facets'], now)
    pages = 0
    while True:
        more = learner._collect(reader, work, page_size)
        through = max(work['after'][0], work['ratings_after'][0]) if more else now
        learner._handoff(work, day_at(through, None), final=not more)
        pages += 1
        if not more:
            break
        work = json.loads(json.dumps(work))
    return learner._facet_publication({**work['facets'], **work['earned']}), pages


def radio(reader, now, count, *, memory=False):
    from yt_playlist.controllers.rec_model import RecommendationModel
    report = {}
    if memory:
        migrated, pages = replay(reader, now, 512)
        alternate, other_pages = replay(reader, now, 2048)
        if migrated != alternate:
            raise ValueError('Replay depends on page size')
        old = reader.rec_model.permanent() or {}
        report.update(pages=[pages, other_pages], before=len(old.get('weights', {})),
                      after=len(migrated['weights']),
                      retained=len(old.get('weights', {}).keys() & migrated['weights'].keys()),
                      axes=Counter(axis.split(':')[0] for axis in migrated['weights']))
        baseline = RecommendationModel.baseline_weights

        def replacement(model, *args, **kwargs):
            with patch.object(model, 'permanent', lambda: migrated):
                return baseline(model, *args, **kwargs)

    def select(remove):
        started = time.perf_counter()
        model = RadioCandidates(reader, now)
        seen, picks = Counter(), {}
        try:
            prior = model._set_prior

            def apply(mode, pool, positions):
                seen['pools'] += 1
                seen['positions'] += len(positions)
                return prior(mode, pool, {} if remove and not memory else positions)

            model._set_prior = apply
            for index, mode in enumerate(sorted(model.lazy_modes, key=str)):
                pool = model._initial_track_group_pool(mode)
                if len(pool) < 2:
                    continue
                seed = pool[0]
                model.rng.seed(57000 + index)
                pick = model.next_track([seed], current=seed)
                if pick:
                    picks[seed['key']] = [pick.get(k) for k in ('key', 'artist', 'genre')]
                if len(picks) >= count:
                    break
        finally:
            model.close()
        return picks, dict(seen, seconds=time.perf_counter()-started, picks=len(picks),
                           artists=len({p[1] for p in picks.values()}), genres=len({p[2] for p in picks.values()}))

    full, on = select(False)
    with patch.object(RecommendationModel, 'baseline_weights', replacement) if memory else nullcontext():
        ablated, off = select(True)
    paired = full.keys() & ablated.keys()
    return dict(reference=on, variant=off, memory=report, paired=len(paired),
                changed=sum(full[k][0] != ablated[k][0] for k in paired),
                changed_artist=sum(full[k][1] != ablated[k][1] for k in paired))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--count', type=int, default=100)
    parser.add_argument('--now', type=float, required=True)
    parser.add_argument('--memory', action='store_true')
    args = parser.parse_args()
    with snapshot(args.database) as pinned:
        print(json.dumps(radio(pinned, args.now, args.count, memory=args.memory)))
