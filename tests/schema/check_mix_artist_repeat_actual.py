"""Replay the reported refresh against the actual Library and musical graph."""
import json
import logging
from collections import Counter
from contextlib import closing
from datetime import datetime
from time import perf_counter

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.core import updatecheck
from yt_playlist.rec import artist_variety, group_fallback, group_learning, home_cards, rec_params, stored_groups
from yt_playlist.repos import live_group_queries, recommendation_impressions
from yt_playlist.web.app import create_app


def _summary(tracks):
    return {'count': len(tracks), 'artists': dict(Counter(track.get('artist') for track in tracks)),
            'performers': dict(Counter(artist for track in tracks for artist in artist_variety.members(track)))}


def test_trace_reported_underworld_mix(monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    facts = {}
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = datetime.fromisoformat('2026-12-04T11:30:18.602495+00:00').timestamp()
        target = store.conn.execute('''SELECT g.external_key FROM taste_groups g
            JOIN group_members m ON m.group_id=g.id JOIN recordings r ON r.id=m.recording_id
            WHERE r.title='Confusion The Waitress' AND r.effective_artist='Underworld'
            LIMIT 1''').fetchone()[0]
        facts['target_group'] = target
        facts['parameters'] = {name: rec_params.get_param(store, name) for name in
                               ('modes_artist_cap', 'modes_album_cap', 'max_track_minutes')}
        facts['home_publication'] = store.recommendations.head('home')
        definitions = {group['id']: group for group in live_group_queries.definitions(store.conn)}
        target_id = next(group['id'] for group in definitions.values() if group['group_id'] == target)
        facts['neighbors'] = [{**definitions[identity], 'likeness': likeness, 'support': support}
                              for identity, likeness, support in
                              live_group_queries.adjacent_groups(store.conn, target_id)]
        facts['members'] = [dict(row) for row in store.conn.execute('''
            SELECT r.id,r.identity_key,r.title,r.effective_artist,r.effective_duration_s,
                   r.primary_credit_artist_id FROM group_members m
            JOIN taste_groups g ON g.id=m.group_id JOIN recordings r ON r.id=m.recording_id
            WHERE g.external_key=? ORDER BY r.id''', (target,))]
        facts['lanes'] = []
        lane_groups = stored_groups.Selection.lane_groups
        allocation = group_learning.mix_allocation

        def choose_reported_group(*args, **kwargs):
            weights = allocation(*args, **kwargs)
            assert target in weights
            return {key: float(key == target) for key in weights}

        # Widening candidate pools changes which groups are ready, and hence
        # the seeded draw. Hold only the reported anchor choice constant.
        monkeypatch.setattr(group_learning, 'mix_allocation', choose_reported_group)
        facts['controlled_group_draw'] = target

        def strict_selection(rows):
            selection = artist_variety.Selection(facts['parameters']['modes_artist_cap'],
                facts['parameters']['modes_album_cap'], limit=12,
                version_policy=store.tracks.version_policy())
            for row in rows:
                if selection.add(row):
                    break
            return {'summary': _summary(selection.selected), 'tracks': selection.selected}

        def trace_groups(owner, ranks, memberships, lane, *args, **kwargs):
            grouped = lane_groups(owner, ranks, memberships, lane, *args, **kwargs)
            eligible = [row for rows in grouped.values() for row in rows]
            eligible_keys = {row['key'] for row in eligible}
            nearby = grouped.get(target, []) + [row for neighbor in facts['neighbors']
                for row in grouped.get(neighbor['group_id'], [])]
            facts['lanes'].append({'lane': lane,
                'before_filters': _summary(owner.lane_tracks(ranks, lane)),
                'after_filters': _summary(eligible),
                'target': _summary(grouped.get(target, [])),
                'target_tracks': grouped.get(target, []),
                # These comparisons never call finish(), so they cannot relax a cap.
                'nearby_strict': strict_selection(nearby),
                'wider_strict': strict_selection(row for row in owner.lane_tracks(ranks, lane)
                                                if row['key'] in eligible_keys),
                'neighbor_options': [{key: neighbor[key] for key in ('group_id', 'name', 'likeness', 'support')}
                    | {'eligible': _summary(grouped.get(neighbor['group_id'], []))}
                    for neighbor in facts['neighbors']],
                'other_groups': {key: _summary(rows) for key, rows in grouped.items() if key != target}})
            return grouped

        monkeypatch.setattr(stored_groups.Selection, 'lane_groups', trace_groups)

        class Jobs:
            def latest(self, *args, **kwargs):
                return None

        cards = home_cards.HomeCards(store, Jobs(), logging.getLogger(__name__))
        started = perf_counter()
        result = cards.cards(home_cards.CardsRequest(now, epoch=384, record=False))
        facts['assembler_seconds'] = perf_counter() - started
        facts['epoch'], facts['vibe'] = result.epoch, result.vibe
        facts['cards'] = result.protos
        wheelhouse = next(card for card in result.protos if card['lane'] == 'wheelhouse')
        facts['wheelhouse'] = _summary(wheelhouse['tracks'])
        target_pool = next(lane['target_tracks'] for lane in facts['lanes'] if lane['lane'] == 'wheelhouse')
        strict = artist_variety.Selection(facts['parameters']['modes_artist_cap'],
                                          facts['parameters']['modes_album_cap'], limit=36,
                                          version_policy=store.tracks.version_policy())
        for track in target_pool:
            strict.add(track)
        facts['before_scarcity_fill'] = _summary(strict.selected)
        facts['reserve'] = _summary([row for row, _ in strict.reserve])
        facts['after_scarcity_fill'] = _summary(strict.finish())
        assert wheelhouse['group_id'] == target
        assert len(wheelhouse['tracks']) == 12
        assert max(facts['wheelhouse']['performers'].values()) <= facts['parameters']['modes_artist_cap']
        reachable = {definitions[identity]['group_id'] for identity in group_fallback.nearby(
            target_id, lambda identity: live_group_queries.adjacent_groups(store.conn, identity))}
        memberships = live_group_queries.member_keys(store.conn)
        assert all(memberships[row['key']] in reachable for row in wheelhouse['tracks'])

        # Replay the reported refresh from the preceding epoch through HTTP.
        # Only this private snapshot's impression position is controlled.
        cap = max(1, rec_params.get_param(store, 'erosion_view_cap'))
        counts = recommendation_impressions.counts(store.conn, 'card')
        counts['cards'] = [383 * cap + 1, now]
        recommendation_impressions.save(store.conn, 'card', counts)
        store.conn.commit()
        account = store.accounts.get_master_account().id
        app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: now,
                         background_work=False)
        with TestClient(app, base_url='http://127.0.0.1') as client:
            started = perf_counter()
            reply = client.post('/home/refresh-cards')
            facts['refresh_seconds'] = perf_counter() - started
            assert reply.status_code == 200
            offered = reply.context['protos']
            refreshed = next(card for card in offered if card['lane'] == 'wheelhouse')
            facts['refresh'] = {'epoch': home_cards._epoch(store, 'cards'),
                'group_id': refreshed['group_id'], 'summary': _summary(refreshed['tracks']),
                'tracks': refreshed['tracks']}
            assert refreshed['group_id'] == target
            assert len(refreshed['tracks']) == 12
            assert max(facts['refresh']['summary']['performers'].values()) <= facts['parameters']['modes_artist_cap']
            assert all(memberships[row['key']] in reachable for row in refreshed['tracks'])
        facts['scope'] = 'group membership uses repos.recording_library.RECORDINGS_SQL; published lane readers apply current eligibility'
        report_file('underworld-mix-trace.json').write_text(json.dumps(facts, indent=2, default=str))
        print(json.dumps({key: facts[key] for key in ('target_group', 'parameters', 'home_publication',
            'epoch', 'vibe', 'wheelhouse', 'before_scarcity_fill', 'reserve', 'after_scarcity_fill')},
            indent=2, default=str))
