"""Upgrade a private library and exercise a Home menu, pick and learning report."""
import json
import time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition import playback_feedback
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, individual_rankings
from yt_playlist.core.recommendation_pools import RankingChange
from yt_playlist.rec import choice_evidence, home_prepared
from yt_playlist.repos import mix_choices


def test_populated_recommendation_cutover(monkeypatch):
    path = managed_database()
    if not path:
        pytest.skip('Run through the library manager')
    store = Store(path)
    try:
        conn = store.conn
        boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == individual_rankings.NAME)
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))
        menus = {key: json.loads(options) for key, options in conn.execute('SELECT opportunity_id,options FROM mix_choice_menus')}
        genres = {key: json.loads(values) for key, values in conn.execute('SELECT id,genres_json FROM mix_choice_descriptors')}
        previous = {}
        for surface, mode, lane, *values in conn.execute("""SELECT m.surface,m.mode_key,m.purpose,c.recording_id,c.raw_key,c.score
                FROM recommendation_surface_pools m JOIN recommendation_candidates c ON c.pool_id=m.pool_id
                JOIN recommendation_generation_surfaces h USING(generation_id,surface)
                WHERE h.selected=1 AND (m.surface NOT LIKE 'vibe:%' OR m.mode_key='')
                  AND NOT (m.surface='radio' AND m.purpose='scores')
                ORDER BY m.pool_id,c.rank"""):
            previous.setdefault((surface, mode, lane), []).append(values)
        print('Predecessor menus, descriptors, ranked entries', len(menus), len(genres), sum(map(len, previous.values())))
        store.init_schema()
        for target, values in previous.items():
            pool = store.recommendations.pool(*target)
            assert list(map(list, conn.execute("""SELECT recording_id,raw_key,score FROM recommendation_candidates
                WHERE pool_id=? ORDER BY order_key,recording_id LIMIT ?""", (pool['id'], len(values))))) == values
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='recommendation_chunks'").fetchone()
        for key, options in menus.items():
            assert list(map(list, conn.execute('SELECT option_id,position,descriptor_id,genres_complete,origin '
                'FROM mix_choice_options WHERE opportunity_id=? ORDER BY position', (key,)))) == options
        for key, values in genres.items():
            assert mix_choices.read_descriptor(conn, key)['genres'] == values
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
        now = time.time()
        protos = [dict(experiment_id=lane, lane=lane, label=lane, note='', genres=[genre])
                  for lane, genre in [('comfort', 'jazz'), ('explore', 'rock')]]
        board = SimpleNamespace(protos=protos, choice_context={'at': now}, slots=[], epoch=int(now), vibe=None)
        home_prepared.present_mix_choices(store, board, {}, now)
        identity = protos[0]['recipe']['opportunity_id']
        choice_evidence.respond(store, identity, 'visible', now + 1, visible=['comfort', 'explore'])
        choice_evidence.respond(store, identity, 'choice', now + 2, option_id='explore')
        while store.playback_feedback.pending():
            assert playback_feedback.drain(store)
        shown = choice_evidence.opportunity(store, identity)['options']
        assert [item['id'] for item in shown] == ['comfort', 'explore']
        assert mix_choices.expand(conn, shown[1])['genres'] == ['rock']
        assert choice_evidence.has_recorded_choice(store, identity, ['explore'])
        assert choice_evidence.compile_report(store, now + 3)['formats']['mixes']['choices'] >= 1
        rec = store.recommendations
        slot = ('home', 'all', 'wheelhouse')
        rows = rec.page(*slot, limit=150)
        assert len(rows) >= 2
        recording = rows[-1]['recording_id']
        with store.read_snapshot() as snapshot:
            reader = snapshot.store.recommendations
            assert reader.page(*slot, limit=len(rows)) == rows
            start = time.monotonic()
            rec.revise_rankings(*slot, [RankingChange(recording, -1, .5, 'Moved')], evaluated_at=now)
            elapsed = time.monotonic() - start
            assert reader.page(*slot, limit=len(rows)) == rows
        updated = rec.page(*slot, limit=len(rows))
        assert [r['recording_id'] for r in updated] == [recording, *(r['recording_id'] for r in rows[:-1])]
        # Count candidate writes separately from the connection's snapshot revision triggers.
        writes = []
        conn.create_function('record_edit', 3, lambda *args: writes.append(args))
        for op, side in [('INSERT', 'NEW'), ('UPDATE', 'NEW'), ('DELETE', 'OLD')]:
            conn.execute(f'''CREATE TEMP TRIGGER trace_{op} AFTER {op} ON recommendation_candidates
                             BEGIN SELECT record_edit('{op}',{side}.pool_id,{side}.recording_id); END''')
        start = time.monotonic()
        rec.revise_rankings(*slot, [RankingChange(recording, -2, .6, 'Revised')], evaluated_at=now + 1)
        second = time.monotonic() - start
        assert writes == [('UPDATE', rec.pool(*slot)['id'], recording)]
        print('Wheelhouse entries, first move and subsequent update (ms)',
              rec.pool(*slot)['eligible_count'], round(elapsed * 1000, 2), round(second * 1000, 2))
    finally:
        store.conn.close()
    store = Store(path)
    try:
        store.init_schema()
        first = store.recommendations.page(*slot, limit=1)[0]
        assert first['recording_id'] == recording and first['score'] == .6
        assert store.recommendations.display(*slot, [0])[0]['reason'] == 'Revised'
        assert choice_evidence.has_recorded_choice(store, identity, ['explore'])
    finally:
        store.conn.close()
