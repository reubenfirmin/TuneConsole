"""Check live group preparation, grooming budgets and stable identities.

uv run pytest tests/bench_taste_groups.py -s --group-snapshot=PATH

Optional TUNECONSOLE_GROUP_READONLY_DB freezes only prepared library/profile inputs
from mode=ro/query_only SQLite. TUNECONSOLE_GROUP_SNAPSHOT replays that JSON file.
TUNECONSOLE_GROUP_REPORT selects the local output JSON. No migrations or provider calls.
"""
import hashlib
import json
import time
import pytest

from tests.group_benchmark_support import frozen_inputs, report_path
from tests.recommendation_support import seed_publication_subjects
from yt_playlist.rec import group_discovery, group_graph, group_similarity, live_group_worker
from yt_playlist.repos import content_work, live_group_queries, prepared_inputs


def test_production_preparation_and_update_budgets_retain_lineage(tmp_path, store, request, monkeypatch):
    frozen = frozen_inputs(request, tmp_path)
    if frozen is None:
        pytest.skip('Supply --group-snapshot or --group-readonly-db for production budget acceptance')
    reports = {}
    output = report_path(request, tmp_path, 'group-production-budgets.json')
    rows = sorted((key, payload, profile) for key, payload, profile in frozen['rows']
                  if payload['library'] is not None)
    assert rows, 'The snapshot needs prepared Library recordings'
    # Prepared inputs alone do not confer Library membership.
    ids = seed_publication_subjects(store, [
        dict(key=key, title=key.partition('|')[0], artist=key.partition('|')[2], video_id=f'group-{i}')
        for i, (key, _, _) in enumerate(rows)])
    with store.conn:
        for i, (key, payload, _) in enumerate(rows, 1):
            prepared_inputs.upsert(store.conn, key, payload, 'f' * 64, 1, i)
        content_work.enqueue(store.conn, ('not-captured-yet',))
        unfinished_id = store.conn.execute(
            'INSERT INTO rec_musical_sources(provider,scope,entity_id) '
            "VALUES ('test','artist','artist')"
        ).lastrowid

    # Frozen snapshots carry resolved profiles, without the original provider observations.
    profiles = {key: profile for key, _, profile in rows}
    recording = group_similarity.recording

    def frozen_recording(key, features, profile=None, *, genre_axes=None):
        return recording(key, features, profiles[key], genre_axes=genre_axes)

    original = group_discovery.discover
    policy = group_discovery.Policy()

    def continuing_metadata(*args, **kwargs):
        result = original(*args, **kwargs)
        assert len(result['nodes']) <= policy.max_groups
        with store.conn:
            store.conn.execute('UPDATE rec_musical_sources SET revision=revision+1 WHERE id=?', (unfinished_id,))
        return result

    monkeypatch.setattr(group_similarity, 'recording', frozen_recording)
    monkeypatch.setattr(group_discovery, 'discover', continuing_metadata)
    now = 2_000_000_000
    started = time.monotonic()
    published = live_group_worker.seed(store, now) and group_graph.prepare_initial(store, now)
    elapsed = time.monotonic() - started
    initial = live_group_queries.definitions(store.conn)
    reports['production-budget'] = {
        'published': published, 'seconds': elapsed, 'max_groups': policy.max_groups,
        'recordings': len(rows), 'groups': len(initial), 'members': sum(g['size'] for g in initial)}
    output.write_text(json.dumps(reports, indent=2))
    print(json.dumps(reports), flush=True)
    assert published and initial and not group_graph.initial_due(store)

    # The first key is in the first rotating sweep even when balancing also selects members.
    key, payload, _ = rows[0]
    library = payload['library']
    payload = {**payload, 'library': {**library, 'year': '2001' if library.get('year') != '2001' else '2002'}}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    with store.conn:
        prepared_inputs.upsert(store.conn, key, payload, digest, now + 59, len(rows) + 1)
    started = time.monotonic()
    updated = live_group_worker.groom_batch(store, now + 60)
    elapsed = time.monotonic() - started
    # Grooming may split or consolidate groups. Each original row must still own
    # its public identity and definition, even if its last member moved away.
    retained = dict(store.conn.execute(
        'SELECT id,external_key FROM taste_groups WHERE name IS NOT NULL'))
    stable = all(retained.get(g['id']) == g['group_id'] for g in initial)
    states = live_group_queries.member_states(store.conn)
    visited = sum(state[1] is not None for state in states.values())
    reports['update-budget'] = {
        'published': updated, 'seconds': elapsed, 'same_group_ids': stable, 'visited': visited,
        'batch': group_graph.GROOM_BATCH, 'runtime_budget_s': group_graph.GROOM_RUNTIME}
    output.write_text(json.dumps(reports, indent=2))
    print(json.dumps({'update-budget': reports['update-budget']}), flush=True)
    assert updated and stable and elapsed <= group_graph.GROOM_RUNTIME
    assert 0 < visited <= group_graph.GROOM_BATCH
    with store.read_view() as reader:
        evidence, _ = group_graph._evidence(reader)
    changed = next(row for row in evidence if row.sound.key == key)
    assert changed.sound.year == int(payload['library']['year'])
    assert states[ids[key]][1] == group_graph._fingerprints([changed])[key]
