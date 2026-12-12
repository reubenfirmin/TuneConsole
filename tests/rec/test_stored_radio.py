"""Complete typed Radio membership with bounded live hydration and reader roots."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import sqlite3
import threading
from contextlib import ExitStack, closing, nullcontext

import pytest

from tests.group_support import publish_keyed
from tests.legacy_recommendation_fixture_support import recommendations
from tests.recommendation_support import mark_video_unavailable
from tests.repos.test_typed_recommendation_publication import publish, plan, collect
from tests.rec.test_stored_fresh import fresh
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, mock_snapshot_coordinator,
    native_sql_calls, without_query_timing,
)
from yt_playlist.core import recommendation_pools as pools
from yt_playlist.core.activity import work_budget
from yt_playlist.core.db_reads import MAX_BACKGROUND_READERS
from yt_playlist.core.read_role import background_reads
from yt_playlist.rec import musical_character, radio_intensity, radio_tuning
from yt_playlist.rec.radio_candidates import RadioCandidates, CLUSTER_POOL_LIMIT
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_genres import GenrePolicy
from yt_playlist.rec.stored_radio import PUBLICATION_SURFACES, PreparedRadio
from yt_playlist.repos import recommendation_publication as publication
from yt_playlist.repos import live_group_queries
from yt_playlist.controllers.recommendation_proposals import RecommendationProposals
from yt_playlist.controllers.recommendation_publications import RecommendationPublications


@pytest.fixture
def reader_store(tmp_path, native_sql_calls, without_query_timing):
    # Lifetime roots use real writer transactions; only the seed publisher needs
    # snapshot coordination, supplied separately below the close operation.
    with bounded_consumer_schema((('rock', 'Rock'),), snapshot_guards=False) as schema:
        with _file_consumer_store(tmp_path, schema, snapshot_guards=False) as store:
            yield store


@pytest.mark.parametrize('blocked_by', ['sql_writer', 'cancelled_work'])
def test_database_close_releases_radio_readers_when_retirement_cannot_commit(reader_store, monkeypatch, blocked_by):
    from tests.recommendation_support import publish_bundles
    from yt_playlist.core import file_paths, group_admission
    from yt_playlist.core.activity import WorkClosing, cancellable_work
    from yt_playlist.composition.store import Store
    from yt_playlist.rec import group_roots

    store = reader_store
    store.conn.execute('PRAGMA synchronous=OFF')
    # Keep the actual competing SQLite writer. Each retirement can encounter
    # SQLITE_BUSY immediately rather than spending a second retrying this
    # deliberately held lock; writer retry timing has its own tests.
    atomic_write = group_admission.atomic_write
    monkeypatch.setattr(group_admission, 'atomic_write',
                        lambda target: atomic_write(target, wait_seconds=0))
    with mock_snapshot_coordinator(store, monkeypatch):
        publish_bundles(store, {'all': {}}, now=1000)
    readers = [PreparedRadio(store, 1001) for _ in range(2)]
    directory = file_paths.root_for_database(store._db_path, store._evidence_key, 'recommendations') / '.pending'
    assert all(reader._lifetime.alive for reader in readers)
    assert len(list(directory.glob('*.lock'))) == 2
    other = sqlite3.connect(store._db_path, timeout=0)
    cancelled = [False]
    try:
        if blocked_by == 'sql_writer':
            other.execute('BEGIN IMMEDIATE')
            scope = nullcontext()
            outcome = nullcontext()
        else:
            scope = cancellable_work(lambda: cancelled[0])
            outcome = pytest.raises(WorkClosing)
        with outcome:
            with scope:
                cancelled[0] = blocked_by == 'cancelled_work'
                store.conn.close()
                with pytest.raises(sqlite3.ProgrammingError, match='closed database'):
                    store.conn.execute('SELECT 1')
                assert not store.conn._before_close_callbacks
        assert len(list(directory.glob('*.lock'))) == 2
    finally:
        other.rollback()
        other.close()
        for reader in readers:
            reader.close()
        store.conn.close()
    reopened = Store.open_current(store._db_path)
    try:
        assert len(reopened.group_evidence.identities('pending', '', 128)) == 2
        group_roots.reap_pending(reopened)
        assert not reopened.group_evidence.identities('pending', '', 128)
        assert not list(directory.glob('*.lock'))
    finally:
        reopened.conn.close()


def seed_stored_radio(store):
    original = plan(store)
    keys = [f'fresh-{index}' for index in range(260)]
    # Four discoveries remain in Fresh. The other recordings are Library
    # members and can belong to the current likeness partition.
    with store.conn:
        store.conn.execute("UPDATE track_sources SET library_origin='observed',library_added_at=3 "
                           "WHERE video_id GLOB 'fresh-video-*' "
                           "AND CAST(substr(video_id,13) AS INTEGER)>=4")
        live_group_queries.ensure_scoped_rows(store.conn)
        group_id = live_group_queries.create_group(store.conn,
            {'name': 'Rock', 'subtitle': 'Rock', 'rep_keys': keys[4:10], 'display': True}, 3)
        for recording_id in range(7, 263):
            assert live_group_queries.advance(store.conn, recording_id, None,
                destination=group_id, digest=None, cursor=0)
    members = live_group_queries.member_keys(store.conn, keys)
    assert set(members) == set(keys[4:])
    group, = set(members.values())
    ranked = pools.prepare('membership', 'd' * 64, 'radio', [
        pools.Candidate(index + 3, .9, 40 if index >= 258 else 12, 'jazz' if index >= 258 else 'rock')
        for index in range(260)])
    home = pools.prepare('fresh', 'e' * 64, 'fresh',
                         [pools.Candidate(index + 3, .9) for index in range(4)])
    wheelhouse = pools.prepare('wheelhouse', 'a' * 64, 'card',
                               [pools.Candidate(index + 3, .9) for index in range(4, 8)])
    ppr = pools.prepare('ppr', 'f' * 64, 'ppr',
                        [pools.Candidate(index + 3) for index in reversed(range(260))])
    prepared = replace(original, external_key='radio-head', slots=(
        publication.Slot('home', 'all', 'fresh', home),
        publication.Slot('home', 'all', 'wheelhouse', wheelhouse),
        publication.Slot('radio', 'all', 'membership', ranked),
        publication.Slot('radio', group, 'ppr', ppr)), framing=publication.Framing(
            presence=sum(1 << bit for bit in (5, 6, 7, 8)), radio_generation=None, radio_space='',
            intensity_version=radio_intensity.VERSION, radio_profile_version=musical_character.VERSION))
    generation = publish(store, prepared).generation_id
    return generation, prepared, group


@pytest.fixture
def radio(tmp_path, stored_radio_template):
    with stored_radio_template.open(tmp_path / 'recommendations.db') as store:
        yield store, *stored_radio_template.result


def forbid_bundle(monkeypatch):
    original = RecommendationProposals._proposal_json
    def read(self, surface):
        if surface in ('mode_bundles', 'fresh_pool'):
            pytest.fail('Typed Radio decoded a complete legacy pool')
        return original(self, surface)
    monkeypatch.setattr(RecommendationProposals, '_proposal_json', read)


def test_starter_picker_reads_published_group_ranks_without_a_session_planner(radio, monkeypatch):
    from yt_playlist.rec.radio_startup import starter_tracks

    store, generation, _, group = radio
    forbid_bundle(monkeypatch)
    monkeypatch.setattr(RadioCandidates, '__init__', lambda *_: pytest.fail('Started a session planner'))
    with store.read_view() as reader:
        tracks, context, _ = starter_tracks(reader, 10, count=4)
    assert len(tracks) == 4
    assert {track['_radio_mode'] for track in tracks} == {group}
    assert context['recommendation_generations'] == [generation]
    assert [track['serving_context']['recommendation_pool_rank'] for track in tracks] == list(range(4, 8))


def test_starter_grid_replaces_four_same_artist_heads_from_broad_library(radio, monkeypatch):
    from collections import Counter
    from yt_playlist.rec.radio_startup import starter_tracks
    from yt_playlist.repos.radio_catalog import RadioCatalogRepo

    store, _, _, _ = radio
    original = RadioCatalogRepo.starter_group_tracks

    def clustered(self, count, maximum):
        rows = original(self, count, maximum)
        assert len(rows) >= 16
        for row in rows[:4]:
            row['artist'] = 'Tycho'
        assert Counter(row['artist'] for row in rows)['Tycho'] == 4
        return rows

    monkeypatch.setattr(RadioCatalogRepo, 'starter_group_tracks', clustered)
    with store.read_view() as reader:
        tracks, _, _ = starter_tracks(reader, 10)
    assert len(tracks) == 16
    counts = Counter(track['artist'].casefold() for track in tracks)
    assert max(counts.values()) == 1
    assert len({track['key'] for track in tracks}) == 16


def test_apply_and_fill_ranks_choose_playable_videos_within_length_limit(radio):
    store, _, _, _ = radio
    track = store.tracks.track_detail('fresh-video-10')
    title, artist = track['title'], track['artist']
    store.tracks.upsert_track('fresh-video-10', title, artist, duration_s=600, created_at=10)
    store.tracks.upsert_track('eligible-video', title, artist, available=True, created_at=10)
    store.tracks.associate_youtube_item('eligible-video', track['recording_id'], source='user',
                                       evidence={'verified': True}, now=10)

    with closing(RadioCandidates(store, 10)) as model:
        def ranks(*, fill, maximum):
            return [(row['purpose'], row['video_id']) for row in model.prepared.tuning_ranks(
                'membership', energy=False, include_fresh=fill, pinned_genre='rock' if fill else None,
                maximum_duration=maximum) if row['key'] == 'fresh-10']

        assert ranks(fill=False, maximum=300) == [('membership', 'eligible-video')]
        assert sorted(ranks(fill=True, maximum=300)) == [('catalog', 'eligible-video'),
                                                         ('membership', 'eligible-video')]
        assert ranks(fill=False, maximum=600) == [('membership', 'fresh-video-10')]
        store.tracks.observe_track_entry('eligible-video', title, artist, duration_s=301, now=10)
        assert ranks(fill=False, maximum=300) == []
        assert ranks(fill=True, maximum=300) == []


def test_fresh_and_combined_fill_keep_recording_rank_when_switching_video(fresh):
    store, generation = fresh
    track = store.tracks.track_detail('fresh-video-0')
    title, artist = track['title'], track['artist']
    store.tracks.observe_track_entry('fresh-video-0', title, artist, available=True, duration_s=180, now=10)
    entry = store.tracks.observe_track_entry('fresh-preferred', title, artist, available=True, duration_s=180, now=10)
    store.tracks.associate_youtube_item('fresh-preferred', track['recording_id'], source='user',
                                       evidence={'verified': True}, now=10)
    store.discovery.repository.delete_pool_entries((), (), ['fresh-0'])
    store.discovery.repository.add_track_membership(track['recording_id'], entry, 1)

    def ranks(surface, purpose, **options):
        rows = store.radio_catalog.tuning_ranks(generation, surface, purpose, maximum_duration=300, **options)
        return [row for row in rows if row['key'] == 'fresh-0']

    preferred, = ranks('fresh', 'fresh')
    assert preferred['video_id'] == 'fresh-preferred'
    assert preferred['purpose'] == 'fresh' and preferred['_radio_fresh'] and not preferred['heard']
    assert ranks('radio', 'membership', fresh_surface='fresh') == [preferred]

    for available, duration in [(False, 180), (True, 600)]:
        store.tracks.observe_track_entry('fresh-preferred', title, artist, available=available,
                                         duration_s=duration, now=10)
        alternate, = ranks('fresh', 'fresh')
        assert alternate['video_id'] == 'fresh-video-0' and alternate['duration'] == 180
        for field in ('recording_id', 'pool_id', 'rank', 'score', 'purpose', '_radio_fresh', 'heard'):
            assert alternate[field] == preferred[field]
        assert ranks('radio', 'membership', fresh_surface='fresh') == [alternate]

    mark_video_unavailable(store, 'fresh-video-0', now=10)
    assert ranks('fresh', 'fresh') == []
    assert ranks('radio', 'membership', fresh_surface='fresh') == []


def test_upgrade_readiness_uses_the_same_publication_as_the_radio_reader(radio):
    store, home_generation, prepared, _ = radio
    _, _, membership, ppr = prepared.slots
    publish(store, replace(prepared, external_key='membership-only', slots=(membership,), outputs=()))
    assert store.recommendations.radio_group_pools_ready(PUBLICATION_SURFACES) is True

    newest = publish(store, replace(prepared, external_key='ppr-only', slots=(ppr,), outputs=())).generation_id
    assert store.recommendations.head('home')['id'] == home_generation
    with store.read_view() as reader:
        assert PreparedRadio(reader, 10).generation == newest
        assert reader.recommendations.radio_group_pools_ready(PUBLICATION_SURFACES) is False


def test_small_initial_lookahead_uses_point_ppr_ranks_and_keeps_exact_publication(radio, monkeypatch):
    store, generation, _, group = radio
    forbid_bundle(monkeypatch)
    pages, original = [], RecommendationPublications.candidate_pages
    def page(self, *args, **kwargs):
        value = original(self, *args, **kwargs)
        pages.extend((kwargs['limit'], len(page['tracks'])) for page in value)
        return value
    monkeypatch.setattr(RecommendationPublications, 'candidate_pages', page)
    candidates = RadioCandidates(store, 10)
    try:
        assert candidates.prepared.generation == generation
        assert candidates.cluster_members == {group: 256}
        assert not pages
        assert len(candidates._initial_track_group_pool(group)) == 4
        assert candidates.prepared.positions(group, ['fresh-0', 'fresh-259', 'missing']) == {
            'fresh-0': 259, 'fresh-259': 0}
        assert candidates.choice_context['recommendation_generations'] == [generation]
        assert pages and all(limit >= count for limit, count in pages)
        assert len(pages) == 4, 'Read each ranked lane once, without 128-row batches'
        assert all(track['serving_context']['recommendation_generation_id'] == generation
                   for track in candidates.seed_offer(4))
    finally:
        candidates.close()


def test_pinned_rare_genre_refills_beyond_two_complete_pages_without_full_vectors(radio, monkeypatch):
    store, generation, _, group = radio
    forbid_bundle(monkeypatch)
    candidates = RadioCandidates(store, 10, {**radio_tuning.DEFAULTS, 'theme': 1})
    def forbidden(*args, **kwargs):
        pytest.fail('Typed Radio refill requested the complete model')
    monkeypatch.setattr(store.rec_model, 'content_generation', forbidden)
    try:
        anchor = {'key': 'anchor', 'video_id': 'anchor-video', 'genre': 'jazz'}
        genres = GenrePolicy(1, [], current=anchor)
        tracks = candidates._cluster_pool(group, [], set(), genres=genres)
        assert {track['key'] for track in tracks} == {'fresh-258', 'fresh-259'}
        assert len(tracks) == 2
        assert len(tracks) <= CLUSTER_POOL_LIMIT
        assert {track['serving_context']['recommendation_generation_id'] for track in tracks} == {generation}
        assert not candidates._cluster_pool(group, tracks, set(), genres=genres)
    finally:
        candidates.close()


def test_intensity_reads_selected_rare_region_and_rechecks_live_source_metadata(radio, monkeypatch):
    store, _, _, group = radio
    forbid_bundle(monkeypatch)
    candidates = RadioCandidates(store, 10)
    try:
        assert candidates.prepared.has_intensity
        mark_video_unavailable(store, 'fresh-video-258', now=10)
        video = store.tracks.track_detail('fresh-video-259')
        store.tracks.observe_track_entry('fresh-video-259', video['title'], video['artist'],
                                         duration_s=100000, now=10)
        preference = radio_intensity.preference(1, 0)
        priority, tracks = candidates.prepared.intensity_pool(group, preference, genre_allowed=lambda genre: genre == 'jazz',
            allowed=candidates._allowed, excluded=set(), used=set())
        assert priority is None and tracks == []
        store.tracks.observe_track_entry('fresh-video-259', video['title'], video['artist'], duration_s=200, now=10)
        store.tracks.set_track_title(video['id'], 'corrected')
        priority, tracks = candidates.prepared.intensity_pool(group, preference, genre_allowed=lambda genre: genre == 'jazz',
            allowed=candidates._allowed, excluded=set(), used=set())
        assert priority == radio_intensity.band_priority(40, preference)
        assert [(track['key'], track['title'], track['duration']) for track in tracks] == [
            ('fresh-259', 'corrected', 200)]
    finally:
        candidates.close()


def test_old_intensity_bands_do_not_override_current_group_membership(radio):
    store, _, prepared, group = radio
    legacy = replace(prepared.framing, intensity_version=2)
    publish(store, replace(prepared, framing=legacy, external_key='legacy-radio-bands'))
    candidates = RadioCandidates(store, 10)
    try:
        assert group in candidates.cluster_members
        assert not candidates.prepared.has_intensity
        assert candidates.prepared.intensity_headings() == {}
    finally:
        candidates.close()


def test_planning_reuses_pages_but_rechecks_used_tracks_and_next_pass_catalog(radio, monkeypatch):
    store, _, _, group = radio
    candidates = RadioCandidates(store, 10)
    prepared = candidates.prepared
    reads, original = [], RecommendationPublications.candidate_page
    facts, hydrate = [], type(store.rec_query).group_candidates

    def catalog(self, keys, *args, **kwargs):
        facts.extend(keys)
        return hydrate(self, keys, *args, **kwargs)

    def page(self, *args, **kwargs):
        reads.append((args, kwargs))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(RecommendationPublications, 'candidate_page', page)
    monkeypatch.setattr(type(store.rec_query), 'group_candidates', catalog)

    def pick(used=()):
        return prepared.intensity_pool(group, radio_intensity.preference(1, 0), genre_allowed=lambda label: label == 'jazz',
            allowed=lambda track: track.get('available') != 0, excluded=(), used=used, limit=1)[1]

    try:
        with prepared.planning_read():
            first = pick()[0]
            assert first['key'] in {'fresh-258', 'fresh-259'}
            first['title'] = 'private branch mutation'
            first['serving_context']['recommendation_pool_rank'] = -1
            repeated = pick()[0]
            assert repeated['title'] != first['title']
            assert repeated['serving_context']['recommendation_pool_rank'] == int(first['key'].split('-')[1])
            cached = len(reads)
            assert pick({first['key']})[0]['key'] != first['key']
            assert len(reads) == cached, 'Rotation and exclusions reuse the complete pool read'
            # A different candidate query can overlap the same recordings. Its
            # pool attribution stays private while catalog hydration is shared.
            overlap = prepared.tracks('radio', group, 'membership', band=40,
                allowed=lambda track: True, include_display=False, sample_membership=False)
            assert [track['key'] for track in overlap] == ['fresh-258', 'fresh-259']
            assert sorted(facts) == ['fresh-258', 'fresh-259']
            # Rotation wraps in memory, with one read for each distinct filter.
            count = len(reads)
            assert count == len({repr(read) for read in reads}) <= 3
        assert prepared.current_reader is None
        mark_video_unavailable(store, 'fresh-video-258', now=10)
        video = store.tracks.track_detail('fresh-video-259')
        store.tracks.set_track_title(video['id'], 'new catalog title')
        with pytest.raises(RuntimeError, match='cancel this plan'):
            with prepared.planning_read():
                current = pick()[0]
                assert current['key'] == 'fresh-259' and current['title'] == 'new catalog title'
                assert 1 <= len(reads) - count <= 2
                raise RuntimeError('cancel this plan')
        assert prepared.current_reader is None
    finally:
        candidates.close()


def test_planning_populates_streams_with_only_one_database_reader_available(radio):
    store, _, _, _ = radio
    candidates = RadioCandidates(store, 10, initial_queue=True)
    try:
        seed, = candidates.seed_offer(1)
        directions = RadioDirections(candidates, seed)
        holders_count = MAX_BACKGROUND_READERS - 1
        entered = [threading.Event() for _ in range(holders_count)]
        release = threading.Event()

        def hold(index):
            with background_reads(), store.read_view(seconds=None):
                entered[index].set()
                assert release.wait(5)

        with ThreadPoolExecutor(holders_count) as pool:
            holders = [pool.submit(hold, index) for index in range(holders_count)]
            try:
                for event in entered:
                    assert event.wait(2)
                with background_reads(), work_budget(2):
                    assert directions.update([seed], [], 0)
            finally:
                release.set()
            for holder in holders:
                holder.result(3)
        assert len(directions.slots) == 4
        assert all(slot and slot['tracks'] for slot in directions.slots)
    finally:
        candidates.close()


def test_planning_facts_accept_iterators_and_forget_reads_after_the_pass(radio):
    store, _, _, _ = radio
    reads = []

    def load(keys):
        reads.append(tuple(keys))
        return {key: {'heard': True} for key in keys if key != 'missing'}

    with closing(PreparedRadio(store, 10)) as prepared:
        with prepared.planning_read():
            assert prepared.track_facts('test-facts', iter(['a', 'missing', 'a']), load) == {
                'a': {'heard': True}}
            assert prepared.track_facts('test-facts', iter(['a', 'missing', 'b']), load) == {
                'a': {'heard': True}, 'b': {'heard': True}}
            assert reads == [('a', 'missing'), ('b',)]
        with prepared.planning_read():
            assert prepared.track_facts('test-facts', iter(['a']), load) == {'a': {'heard': True}}
            assert reads[-1] == ('a',)


def test_stream_choices_reuse_recording_links_only_within_their_planning_pass(radio, monkeypatch):
    from yt_playlist.repos import recording_relationships

    store, _, _, _ = radio
    query, reads = recording_relationships.policy, []

    def policy(*args, **kwargs):
        reads.append(None)
        return query(*args, **kwargs)

    monkeypatch.setattr(recording_relationships, 'policy', policy)
    with closing(RadioCandidates(store, 10)) as candidates:
        reads.clear()
        directions = RadioDirections(candidates, {'key': 'fresh-4'})
        with candidates.prepared.planning_read():
            assert not candidates.version_policy()['confirmed_memberships']
            assert not directions._version_policy()[1]['confirmed_memberships']
            assert len(reads) == 1
        store.tracks.edit_recording_relationships('fresh-video-4', 'link',
                                                other_video='fresh-video-5', now=11)
        with candidates.prepared.planning_read():
            links = candidates.version_policy()['confirmed_memberships']
            assert links['fresh-4'] == links['fresh-5']
            assert directions._version_policy()[1]['confirmed_memberships'] == links
            assert len(reads) == 2


def test_active_radio_outlives_head_switch_then_releases_generation_on_close(radio):
    store, generation, prepared, group = radio
    candidates = RadioCandidates(store, 10)
    try:
        next_generation = publish(store, replace(prepared, external_key='new-radio-head')).generation_id
        collect(store)
        assert store.recommendations.head('radio')['id'] == next_generation
        assert candidates.prepared.generation == generation
        assert candidates.prepared.positions(group, ['fresh-259']) == {'fresh-259': 0}
        assert store.conn.execute('SELECT 1 FROM recommendation_generations WHERE id=?', (generation,)).fetchone()
    finally:
        candidates.close()
        candidates.close()
    collect(store)
    assert not store.conn.execute('SELECT 1 FROM recommendation_generations WHERE id=?', (generation,)).fetchone()


def test_home_and_new_radio_sessions_project_regrouped_recordings_over_the_same_ranks(radio):
    from yt_playlist.rec import stored_groups

    store, generation, _, old_group = radio
    key = 'fresh-4'
    slot = ('home', generation, 'all', 'wheelhouse')

    def home(group):
        with store.read_view() as reader:
            rows, _ = reader.recommendations.complete_candidates([slot], group_key=group)
            return {row['key']: row['serving_context'] for row in rows[slot]}

    with closing(RadioCandidates(store, 10)) as playing:
        rank = home(old_group)[key]
        with store.conn:
            new_id = live_group_queries.create_group(store.conn,
                {'name': 'Jazz', 'subtitle': 'Jazz', 'rep_keys': [key], 'display': True}, 11)
            recording_id, prior = store.conn.execute('''SELECT m.recording_id,m.group_id FROM group_members m
                JOIN recordings r ON r.id=m.recording_id WHERE r.identity_key=?''', (key,)).fetchone()
            assert live_group_queries.advance(store.conn, recording_id, prior,
                destination=new_id, digest=None, cursor=0)
        new_group = live_group_queries.member_keys(store.conn, [key])[key]
        assert new_group != old_group
        assert stored_groups.Selection(store, generation, 12).source('wheelhouse') == slot
        assert home(new_group)[key] == rank and key not in home(old_group)
        assert store.recommendations.head('home')['id'] == generation
        assert store.recommendations.head('radio')['id'] == generation
        with closing(RadioCandidates(store, 12)) as current:
            assert current.cluster_members[new_group] == 1
            old, = playing.prepared.tracks('radio', new_group, 'membership', limit=1,
                                           allowed=lambda _: True, sample_membership=False)
            new, = current.prepared.tracks('radio', new_group, 'membership', limit=1,
                                           allowed=lambda _: True, sample_membership=False)
            assert old['key'] == new['key'] == key
            assert old['serving_context'] == new['serving_context']
        assert store.radio_catalog.launch_pools(key)['radio']['mode_key'] == new_group


def test_radio_reads_only_needed_connections_once_per_plan_and_observes_later_changes(radio, monkeypatch):
    store, _, _, group = radio
    with store.conn:
        other_id = live_group_queries.create_group(store.conn,
            {'name': 'Other', 'subtitle': 'Other', 'rep_keys': ['fresh-5'], 'display': True}, 11)
        ids = dict(store.conn.execute("SELECT identity_key,id FROM recordings WHERE identity_key IN ('fresh-4','fresh-5')"))
        store.conn.execute('UPDATE group_members SET group_id=? WHERE recording_id=?', (other_id, ids['fresh-5']))
        a, b = sorted(ids.values())
        store.conn.execute('''INSERT INTO recording_neighbor_edges
            (recording_a_id,recording_b_id,likeness,evidence_support,input_digest,scored_at)
            VALUES(?,?,.8,1,?,11)''', (a, b, bytes(32)))
    other = live_group_queries.member_keys(store.conn, ['fresh-5'])['fresh-5']
    original_id = live_group_queries.group_for_recording(store.conn, ids['fresh-4'])[0]
    sizes = live_group_queries.group_sizes(store.conn)
    members = sizes[original_id] + sizes[other_id]
    monkeypatch.setattr(live_group_queries, 'adjacency_map',
                        lambda _conn: pytest.fail('On Air must not preload all connections'))
    with closing(RadioCandidates(store, 12)) as candidates:
        reads = []
        original = live_group_queries.adjacent_groups

        def read(conn, identity):
            reads.append(identity)
            return original(conn, identity)

        monkeypatch.setattr(live_group_queries, 'adjacent_groups', read)
        with candidates.prepared.planning_read():
            assert candidates._group_affinity(group, other) == pytest.approx(.8 * 2 / members)
            assert candidates._group_affinity(group, other) == pytest.approx(.8 * 2 / members)
        assert len(reads) == 1
        with store.conn:
            store.conn.execute('UPDATE recording_neighbor_edges SET evidence_support=.5')
        with candidates.prepared.planning_read():
            assert candidates._group_affinity(group, other) == pytest.approx(.8 / members)
        assert len(reads) == 2
        with store.conn:
            store.conn.execute('UPDATE group_members SET group_id=? WHERE recording_id=?',
                               (original_id, ids['fresh-5']))
        with candidates.prepared.planning_read():
            assert candidates._group_affinity(group, other) == 0
        assert len(reads) == 3


def test_band_headers_page_independently_and_filtered_queries_use_region_index(radio):
    store, generation, _, group = radio
    repo = store.recommendations
    assert repo.band_page('radio', 'all', 'membership', generation=generation, limit=1) == [
        {'intensity_band': 12, 'genre_key': 'rock'}]
    assert repo.band_page('radio', 'all', 'membership', generation=generation, after=(12, 'rock'), limit=1) == [
        {'intensity_band': 40, 'genre_key': 'jazz'}]
    assert repo.band_page('radio', 'all', 'membership', generation=generation, band=40) == [
        {'intensity_band': 40, 'genre_key': 'jazz'}]
    queries = []
    # Production snapshot reads execute on the private connection, so trace
    # that connection rather than an idle serving connection.
    with store.read_view() as reader:
        reader.conn.set_trace_callback(queries.append)
        try:
            rows = reader.recommendations.page('radio', 'all', 'membership', generation=generation,
                                                band=40, genres=['jazz'], group_key=group)
            genre_rows = reader.recommendations.page('radio', 'all', 'membership', generation=generation,
                                                     after=rows[0]['rank'], genres=['jazz'], group_key=group)
        finally:
            reader.conn.set_trace_callback(None)
        assert [row['key'] for row in rows] == ['fresh-258', 'fresh-259']
        assert [row['key'] for row in genre_rows] == ['fresh-259']
        for index, terms in (
            ('ix_recommendation_radio_band', ('pool_id=?', 'intensity_band=?', 'genre_key=?', 'rank>?')),
            ('ix_recommendation_radio_genre', ('pool_id=?', 'genre_key=?')),
        ):
            query = next(query for query in queries
                         if f'JOIN recommendation_candidates c INDEXED BY {index}' in query)
            details = [row[3] for row in reader.conn.execute('EXPLAIN QUERY PLAN ' + query)]
            assert any(f'SEARCH c USING INDEX {index}' in detail
                       and all(term in detail for term in terms) for detail in details), [
                           detail for detail in details if 'SEARCH c' in detail]


def test_unprepared_radio_uses_bounded_catalog_fallback_without_legacy_json(recommendations, monkeypatch):
    forbid_bundle(monkeypatch)
    candidates = RadioCandidates(recommendations, 10)
    try:
        assert candidates.prepared.generation is None and not candidates.choice_context
        assert candidates.seed_offer() == []
    finally:
        candidates.close()


def test_empty_radio_offer_can_become_a_single_real_measured_choice(radio):
    from yt_playlist.rec import choice_evidence
    from yt_playlist.web.radio_listening import RadioListening

    store, _, _, _ = radio
    listening = RadioListening(store, None, None, lambda: 10)
    for index in range(260):
        mark_video_unavailable(store, f'fresh-video-{index}', now=10)
    empty = RadioCandidates(store, 10)
    try:
        assert listening.seed_offer(empty) == ([], None)
    finally:
        empty.close()
    assert store.settings.get_setting('radio_seed_offer') is None
    assert not store.rec_ledger.evidence().records('opportunity')
    video = store.tracks.track_detail('fresh-video-0')
    store.tracks.observe_track_entry('fresh-video-0', video['title'], video['artist'], available=True, now=10)
    available = RadioCandidates(store, 10)
    try:
        tracks, menu_id = listening.seed_offer(available)
    finally:
        available.close()
    assert [track['video_id'] for track in tracks] == ['fresh-video-0']
    assert menu_id
    offer = choice_evidence.opportunity(store, menu_id)
    assert [option['id'] for option in offer['options']] == ['fresh-video-0']
    # Listening captures the issued choice; PlaylistRadio owns its saved cache.
    assert store.settings.get_setting('radio_seed_offer') is None
