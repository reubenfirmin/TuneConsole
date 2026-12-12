"""Opt-in On Air replay on a managed writable snapshot of the listener's graph."""
from random import randrange

from tests.library_image.fixtures import managed_database
from tests.schema.check_radio_tuning_actual import _actual_controller, _prepared
from yt_playlist.composition.store import Store
from yt_playlist.rec import radio_rotation
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections


def test_inxs_stream_routes(monkeypatch):
    report = {}
    database = managed_database(report=report)
    assert database, 'Use ./scripts/test-library.py run -- pytest with this file'
    store = Store(database)
    try:
        store.init_schema()
        # The managed container mounts sources without distribution metadata.
        monkeypatch.setattr('yt_playlist.composition.updatecheck._raw_version', lambda: '0.dev0')
        now = report['managed_library']['created_at']
        seed = store.conn.execute("""SELECT identity_key FROM catalog_tracks
            WHERE lower(artist)='inxs' AND lower(title)='need you tonight'
            ORDER BY album='Kick' DESC LIMIT 1""").fetchone()[0]
        routes, targets = {}, {}
        compose = RadioDirections._guided_tracks
        bridge = RadioCandidates.stream_bridge

        def observe(self, role, *args, **kwargs):
            tracks = compose(self, role, *args, **kwargs)
            groups = [self.candidates.cluster_for(t) for t in tracks]
            print('role', role, 'preview', groups, flush=True)
            routes[role] = groups
            return tracks

        def trace(self, *args, **kwargs):
            picker = kwargs['picker']
            role = 'distant' if kwargs['distant'] else 'nearby'

            def observe_pick(sequence, target, feedback, blocked, *rest, **options):
                targets[role] = target['key']
                assert target['key'] in blocked
                return picker(sequence, target, feedback, blocked, *rest, **options)

            return bridge(self, *args, **{**kwargs, 'picker': observe_pick})

        monkeypatch.setattr(RadioDirections, '_guided_tracks', observe)
        monkeypatch.setattr(RadioCandidates, 'stream_bridge', trace)
        with _actual_controller(monkeypatch, store, now) as controller:
            monkeypatch.setattr('yt_playlist.web.radio_recording_playback.randrange', randrange)
            assert controller.start(recording_key=seed)['ok']
            _prepared(controller)
            branches = controller.status()['directions']
            print('held out', targets, flush=True)
            for branch in branches:
                print(branch['slot'], branch['active'], [t['artist'] for t in branch['tracks']], flush=True)
            assert len(branches) == 4 and all(len(b['tracks']) == 6 for b in branches)
            heads = [b['tracks'][0] for b in branches]
            assert all(radio_rotation.spaced([t], heads[:i]) for i, t in enumerate(heads))
            assert set(routes) == {'adjacent', 'nearby', 'distant'}
            assert len(set(targets.values())) == 2
            assert len(routes['nearby']) == len(routes['distant']) == 6
            assert routes['nearby'][0] != routes['distant'][0]
            assert routes['nearby'][-1] != routes['distant'][-1]
    finally:
        store.conn.close()
