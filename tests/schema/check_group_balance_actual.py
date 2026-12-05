"""Observe size-prioritized grooming through its normal actual-Library publications."""
from collections import Counter
from contextlib import closing
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import (group_balance, group_fission, group_graph, group_grooming,
                             group_similarity, live_group_worker)
from yt_playlist.repos import group_neighbor_inputs, live_group_queries, recording_neighbor_edges


def test_group_balancing_uses_the_normal_bounded_groomer(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        before = live_group_queries.group_sizes(conn)
        before_definitions = live_group_queries.definitions(conn)
        original_split, original_name = group_fission.propose, group_fission.description
        original_join = group_balance.join
        original_check = group_grooming.check_placement
        original_revisions = live_group_worker._revisions
        diagnostics = Counter()
        decisions = []
        supported = []
        joined_evidence = []
        pools = [tuple(row) for row in conn.execute('SELECT id FROM recommendation_pools')]
        ranks = conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0]

        def revisions(*args, **kwargs):
            result = original_revisions(*args, **kwargs)
            _edges, updates, _cursor, moves, fissions = result
            assert len(updates) <= group_graph.GROOM_BATCH
            metadata = kwargs.get('metadata', {})
            memberships = args[2]
            joining_groups = sorted({(source, destination)
                                     for _key, source, destination, reason in moves
                                     if reason == 'small-group-consolidation'})
            decisions.append({
                'visits': len(updates),
                'joins': [(key, source, destination) for key, source, destination, reason in moves
                          if reason == 'small-group-consolidation'],
                'joining_cohorts': [
                    {'source': source, 'destination': destination,
                     'source_members': [{'key': key, **metadata.get(key, {})}
                                        for key, group in memberships.items() if group == source],
                     'destination_members': [{'key': key, **metadata.get(key, {})}
                                             for key, group in memberships.items() if group == destination]}
                    for source, destination in joining_groups],
                'splits': [{'source': source, 'songs': len(cohort), 'name': description['name'],
                            'source_size': sum(value == source for value in args[2].values()),
                            'members': [{'key': key, **metadata.get(key, {})} for key in cohort],
                            'remaining_members': [{'key': key, **metadata.get(key, {})}
                                                  for key, group in memberships.items()
                                                  if group == source and key not in cohort]}
                           for source, cohort, description, proposal in fissions if source is not None]})
            return result

        def split(*args, **kwargs):
            proposal = original_split(*args, **kwargs)
            diagnostics['split_attempts'] += 1
            diagnostics['supported_splits'] += proposal is not None
            if proposal is not None:
                rows, _source, group, members = args[:4]
                supported.append({'group': group, 'group_size': len(members[group]),
                                  'seed': rows[proposal.positions[0]].sound.key})
            return proposal

        def name(*args, **kwargs):
            description = original_name(*args, **kwargs)
            diagnostics['named_splits'] += description is not None
            return description

        def check(*args, **kwargs):
            result = original_check(*args, **kwargs)
            diagnostics['placement:' + result.reason] += 1
            return result

        def join(*args, **kwargs):
            diagnostics['join_attempts'] += 1
            destination = original_join(*args, **kwargs)
            diagnostics['accepted_joins'] += destination is not None
            if destination is not None:
                rows, source, members = args[:3]
                cohort = members[destination]
                details = []
                for place in members[source]:
                    pairs = [(group_similarity.likeness_pair(rows[place], rows[peer]), peer)
                             for peer in cohort]
                    corroborated = [(value, peer) for value, peer in pairs if value.support > 0]
                    strongest = sorted(corroborated, key=lambda item: item[0].score * item[0].support,
                                       reverse=True)[:2]
                    details.append({'source': rows[place].sound.key,
                                    'best': [{'target': rows[peer].sound.key,
                                              'score': value.score, 'support': value.support,
                                              'evidence': value.evidence}
                                             for value, peer in strongest]})
                joined_evidence.append({'source_group': source, 'destination_group': destination,
                                        'destination_size': len(cohort), 'members': details})
            return destination

        monkeypatch.setattr(group_fission, 'propose', split)
        monkeypatch.setattr(group_fission, 'description', name)
        monkeypatch.setattr(group_grooming, 'check_placement', check)
        monkeypatch.setattr(group_balance, 'join', join)
        monkeypatch.setattr(live_group_worker, '_revisions', revisions)
        progress = group_graph._cursor(store)
        start = max(time.time(), progress.get('window_at', 0) + group_graph.GROOM_INTERVAL)
        turns = []

        def save_observations():
            report = {'before': before, 'after': live_group_queries.group_sizes(conn),
                      'before_definitions': before_definitions,
                      'after_definitions': live_group_queries.definitions(conn), 'turns': turns,
                      'diagnostics': dict(diagnostics), 'supported_split_attempts': supported,
                      'joined_evidence': joined_evidence}
            report_file('group-balancing.json').write_text(json.dumps(report, indent=2) + '\n')

        for offset in range(0, group_graph.GROOM_INTERVAL, 60):
            at = start + offset
            if not group_graph.groom_due(store, at):
                break
            old = live_group_queries.member_states(conn)
            started = time.perf_counter()
            published = live_group_worker.groom_batch(store, at)
            if not published:
                # The worker's runtime budget can end this ten-minute window
                # before all synthetic clock advances are consumed.
                break
            new = live_group_queries.member_states(conn)
            moves = [(key, old.get(key, (None,))[0], state[0]) for key, state in new.items()
                     if old.get(key, (None,))[0] is not None and state[0] != old[key][0]]
            decision = decisions[-1]
            for _key, source, destination in decision['joins']:
                home = {key for key, state in old.items() if state[0] == source}
                target = {key for key, state in old.items() if state[0] == destination}
                assert home and target, (key, source, destination, len(home), len(target))
                assert all(new[key][0] == destination for key in home | target)
            turns.append({'seconds': time.perf_counter() - started, 'published': published,
                          'moves': moves, 'sizes': live_group_queries.group_sizes(conn),
                          'cursor': group_graph._cursor(store), **decision})
            save_observations()
            print(json.dumps({'turn': len(turns), 'seconds': turns[-1]['seconds'],
                              'diagnostics': dict(diagnostics)}), flush=True)
        after = live_group_queries.group_sizes(conn)
        save_observations()
        print(json.dumps({'turns': [{'seconds': turn['seconds'], 'visits': turn['visits'],
                                    'joined_recordings': len(turn['joins']),
                                    'splits': [{key: split[key] for key in ('source', 'songs', 'name')}
                                               for split in turn['splits']]}
                                   for turn in turns], 'diagnostics': diagnostics,
                          'maximum_before': max(before.values()), 'maximum_after': max(after.values()),
                          'singletons_before': sum(size == 1 for size in before.values()),
                          'singletons_after': sum(size == 1 for size in after.values())}, sort_keys=True))
        assert turns and all(turn['published'] for turn in turns)
        assert diagnostics['join_attempts'] > 0
        assert diagnostics['accepted_joins'] > 0
        assert all(any(peer['support'] > 0 and peer['score'] > 0
                       for member in joined['members'] for peer in member['best'])
                   for joined in joined_evidence)
        # A later Library capture can contain only unsupported singletons.
        # Whole-group joins and their persisted membership above prove actual
        # consolidation; do not force evidence-free songs into other groups.
        assert len(after) < len(before)
        assert max(after.values()) <= max(before.values())
        splits = [split for turn in turns for split in turn['splits']]
        assert splits
        assert all(split['songs'] >= group_fission.MIN_FORMATION for split in splits)
        assert max(after.values()) < max(before.values())
        active = live_group_queries.definitions(conn)
        assert all(group['size'] > 0 for group in active)
        names = [group['name'].casefold() for group in active]
        assert len(names) == len(set(names))
        assert [tuple(row) for row in conn.execute('SELECT id FROM recommendation_pools')] == pools
        assert conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == ranks
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()


def test_balancing_uses_scoped_evidence_and_preserves_unsupported_singletons():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        evidence, library = group_graph._evidence(store)
        positions = {row.sound.key: place for place, row in enumerate(evidence)}
        by_id = {recording: positions[key] for key, (recording, _artist) in library.items()
                 if key in positions}
        sizes = live_group_queries.group_sizes(conn)
        memberships = live_group_queries.membership_ids(conn)
        members = {}
        for key, group in memberships.items():
            if key in positions:
                members.setdefault(group, []).append(positions[key])

        outside = conn.execute('''SELECT r.id,r.identity_key,r.effective_title,r.effective_artist,
            f.vibe,f.score,f.support FROM recordings r
            JOIN vibe_recording_fits f ON f.recording_id=r.id
            WHERE r.redirect_recording_id IS NULL
              AND NOT (r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album)
              AND f.source='audio_measurement' AND f.support>0 AND f.score>0
            ORDER BY r.id,f.vibe LIMIT 1''').fetchone()
        assert outside is not None, 'Requires a scored catalog recording outside Library'
        assert outside[1] not in library and outside[1] not in positions
        destination = next(iter(sizes))
        with conn.atomic():
            conn.execute('''INSERT INTO group_members(recording_id,group_id) VALUES(?,?)
                ON CONFLICT(recording_id) DO UPDATE SET group_id=excluded.group_id''',
                (outside[0], destination))
        assert live_group_queries.group_sizes(conn) == sizes
        assert outside[1] not in live_group_queries.membership_ids(conn)
        assert outside[1] not in live_group_queries.member_keys(conn)

        artist_counts = Counter(row.artist for row in evidence if row.artist is not None)
        album_counts = Counter(album for row in evidence for album in row.albums)
        playlist_counts = Counter(playlist for row in evidence for playlist in row.playlists)
        unsupported = []
        for group, count in sizes.items():
            if count != 1 or len(members.get(group, ())) != 1:
                continue
            place = members[group][0]
            row = evidence[place]
            if (row.sound.genre or any(row.sound.support) or row.measured_vibes
                    or artist_counts[row.artist] > 1
                    or any(album_counts[album] > 1 for album in row.albums)
                    or any(playlist_counts[playlist] > 1 for playlist in row.playlists)):
                continue
            links = recording_neighbor_edges.neighbors(
                conn, library[row.sound.key][0], limit=len(evidence))
            assert not links

            def links_for(source):
                recording = library[evidence[source].sound.key][0]
                return {by_id[peer]: group_similarity.LikenessScore(score, support, ('saved_neighbor',))
                        for peer, score, support in recording_neighbor_edges.neighbors(
                            conn, recording, limit=len(evidence)) if peer in by_id}

            selected = group_balance.join(evidence, group, members, sizes, links_for,
                                          group_similarity.likeness_pair, available={place})
            assert selected is None
            unsupported.append({'group': group, 'key': row.sound.key,
                                'artist': row.artist, 'shared_artist_recordings': artist_counts[row.artist],
                                'genre': row.sound.genre, 'audio_support': list(row.sound.support),
                                'measured_vibes': list(row.measured_vibes),
                                'shared_albums': [album for album in row.albums if album_counts[album] > 1],
                                'shared_playlists': [playlist for playlist in row.playlists
                                                     if playlist_counts[playlist] > 1],
                                'selected_destination': selected})
        assert unsupported, 'Requires an actual unsupported singleton negative case'
        details = group_neighbor_inputs.recording_descriptions(
            conn, [item['key'] for item in unsupported])
        for item in unsupported:
            item.update(details[item['key']])
        report = {'scope': 'recording_library.RECORDINGS_SQL',
                  'library_recordings': len(library), 'evidence_recordings': len(evidence),
                  'scored_outside': dict(zip(('id', 'key', 'title', 'artist', 'vibe', 'score', 'support'), outside)),
                  'singleton_groups': sum(size == 1 for size in sizes.values()),
                  'unsupported_singletons': unsupported}
        report_file('group-balancing-scope.json').write_text(json.dumps(report, indent=2) + '\n')
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
