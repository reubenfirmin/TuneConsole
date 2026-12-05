"""Temporary fully Themed backfill must outlive finite prepared Home lists (#286)."""
import json
import time
from dataclasses import replace
from tests.derived_rating_support import seed_dislike

import numpy as np
import pytest

from yt_playlist.rec import embedding_vectors as embed, radio_catalog, radio_tuning
from yt_playlist.rec.radio_candidates import CLUSTER_POOL_LIMIT, RadioCandidates
from yt_playlist.rec.radio_directions import DEPTH, RadioDirections
from yt_playlist.rec.radio_genres import genre
from yt_playlist.repos import catalog_writes as catalog
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.util.matching import identity_key
from tests.radio_candidate_support import catalog_inputs, intensity_inputs
from tests.genre_catalog_support import bound_shipped_catalog
from tests.group_support import publish_current, publish_keyed, recordings
from tests.radio_session_support import control_radio_checkpoints, radio_controller
from tests.recommendation_support import publish_bundles, seed_publication_subjects
from tests.store_fixture_support import bounded_consumer_schema, initialize_consumer


@pytest.fixture(scope='module')
def radio_schema():
    with bounded_consumer_schema(()) as schema:
        yield schema


def test_radio_schema_keeps_real_sql_without_catalog_or_prepared_inputs(radio_schema):
    assert radio_schema.execute('PRAGMA query_only').fetchone()[0] == 1
    assert radio_schema.execute('SELECT count(*) FROM recordings').fetchone()[0] == 0
    assert radio_schema.execute('SELECT count(*) FROM genre_catalog').fetchone()[0] == 0
    assert radio_schema.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == 0
    assert radio_schema._revision_script
    assert not radio_schema.execute('PRAGMA foreign_key_check').fetchone()


@pytest.fixture
def store(radio_schema, monkeypatch):
    from yt_playlist.repos import genre_identity
    from yt_playlist.core.store import Store

    # Keep shipped spelling, aliases and families for the five genres consumed
    # here. Vocabulary curation and schema admission have separate owners.
    bound_shipped_catalog(monkeypatch, ('downtempo', 'synthwave', 'indie rock', 'drum bass', 'jungle'))
    database = Store(':memory:')
    try:
        initialize_consumer(database, radio_schema)
        with database.conn:
            genre_identity.seed_catalog(database.conn)
        yield database
    finally:
        database.conn.close()


def catalog_track(store, video, label="Downtempo", *, artist=None, duration=200, available=None,
                  credits=None):
    artist = artist or f"Artist {video}"
    key = identity_key(video, artist)
    # Candidate hydration consumes completed catalog facts and artist credits.
    # Provider deliveries and metadata ingestion have their own owners.
    with atomic_write(store):
        seed_publication_subjects(store, [{'key': key, 'video_id': video, 'title': video,
            'artist': artist, 'genre': label, 'year': '2001', 'duration_s': duration}])
        tid = store.tracks.track_ids_for_videos((video,))[video]
        store.artists.observe(tid, artist, credits=credits or [{'name': artist,
            'id': 'fixture:' + ' '.join(artist.casefold().split())}],
            source='youtube' if credits else 'fixture')
    if available is not None:
        store.tracks.observe_track_entry(video, video, artist, available=available)
    return dict(key=key, video_id=video, title=video, artist=artist, genre=label), tid


def seed_catalog(store):
    track, entry = catalog_track(store, "seed")
    account = store.accounts.upsert_account('Main',None,True)
    playlist = store.playlists.upsert_playlist(account,'LIBRARY','Library',1,'hash',1)
    store.playlists.set_playlist_tracks(playlist,[entry])
    sample, = recordings([('Downtempo', 1, .2)])
    publish_current(store, [replace(sample, key=track['key'])], now=1)
    publish_bundles(store, {'all': {'wheelhouse': [track]},
                            '_radio': {'members': {'all': [track['key']]}}}, now=1)
    return track


@pytest.mark.parametrize('energize,release,confidence', [
    (.8, .6, .12), (.6, .8, 1.), (.8, .8, .12), (None, .8, 1.), (.8, None, .12),
])
def test_current_rank_confidence_belongs_to_the_selected_intensity_axis(store, energize, release, confidence):
    from tests.musical_support import publish_measured_vibes
    from yt_playlist.core.audio_vibe_contract import INTENSITY_ENERGIZE, INTENSITY_RELEASE
    from yt_playlist.rec import musical_character, musical_profiles
    from yt_playlist.rec.vibe_intensity import SOURCES

    track = seed_catalog(store)
    profile = musical_profiles.resolve([])
    store.musical_profiles.publish_recordings([(track['key'], musical_profiles.canonical(profile),
        profile['version'], musical_profiles.digest(profile))], now=1)
    for vibe, value in ((INTENSITY_ENERGIZE, energize), (INTENSITY_RELEASE, release)):
        if value is not None:
            publish_measured_vibes(store, vibe, {track['key']: value}, now=2)
    if energize is not None:
        with store.conn as conn:
            recording, version = conn.execute("SELECT recording_id,inputs_version_id FROM recording_vibes "
                "WHERE vibe=?", (INTENSITY_ENERGIZE,)).fetchone()
            prediction = conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,'
                "lineage_complete,policy_version_id) VALUES (?,?,?,.2,'artist',0,?)",
                (recording, INTENSITY_ENERGIZE, energize, version)).lastrowid
            conn.execute("UPDATE recording_vibes SET source='artist',support=.2,variance=.1,recordings=3,"
                "prediction_id=?,measurement_id=NULL WHERE recording_id=? AND vibe=?",
                (prediction, recording, INTENSITY_ENERGIZE))
    generation = store.recommendations.head('home')['id']
    row, = store.radio_catalog.tuning_ranks(generation, 'radio', 'membership', intensity=SOURCES)
    assert row['intensity_evidence'] == max(value for value in (energize, release) if value is not None)
    assert row['intensity_confidence'] == pytest.approx(confidence)
    item = {**track, 'musical': musical_character.load(store, [track['key']])[track['key']]}
    assert musical_character.intensity_confidence(item) == pytest.approx(confidence)
    assert row['chill_evidence'] == pytest.approx(musical_character.chill_evidence(item))


@pytest.mark.parametrize('energize,release,relax', [
    (.5, .1, .85), (.5, .1, .1), (None, None, .8), (.9, .1, 1.), (None, .2, None),
])
def test_live_query_and_profile_agree_on_chill_evidence(store, energize, release, relax):
    from tests.musical_support import publish_measured_vibes
    from yt_playlist.core.audio_vibe_contract import INTENSITY_ENERGIZE, INTENSITY_RELEASE
    from yt_playlist.rec import musical_character, musical_profiles
    from yt_playlist.rec.vibe_intensity import SOURCES

    track = seed_catalog(store)
    profile = musical_profiles.resolve([])
    store.musical_profiles.publish_recordings([(track['key'], musical_profiles.canonical(profile),
        profile['version'], musical_profiles.digest(profile))], now=1)
    for vibe, value in ((INTENSITY_ENERGIZE, energize), (INTENSITY_RELEASE, release), ('relax', relax)):
        if value is not None:
            publish_measured_vibes(store, vibe, {track['key']: value}, now=2)
    generation = store.recommendations.head('home')['id']
    row, = store.radio_catalog.tuning_ranks(generation, 'radio', 'membership', intensity=SOURCES)
    item = {**track, 'musical': musical_character.load(store, [track['key']])[track['key']]}
    assert row['chill_evidence'] == pytest.approx(musical_character.chill_evidence(item))
    from yt_playlist.rec import radio_intensity
    assert radio_intensity.allows(row, .1) == radio_intensity.allows(item, .1)


@pytest.mark.parametrize('variance,relax,expected', [
    (.1, None, .108), (.25, None, 0.), (None, None, None), (None, .85, .85),
])
def test_live_chill_query_does_not_promote_uncertain_low_scores(store, variance, relax, expected):
    from tests.musical_support import publish_measured_vibes
    from yt_playlist.core.audio_vibe_contract import INTENSITY_ENERGIZE
    from yt_playlist.rec import musical_character, musical_profiles
    from yt_playlist.rec.vibe_intensity import SOURCES

    track = seed_catalog(store)
    profile = musical_profiles.resolve([])
    store.musical_profiles.publish_recordings([(track['key'], musical_profiles.canonical(profile),
        profile['version'], musical_profiles.digest(profile))], now=1)
    publish_measured_vibes(store, INTENSITY_ENERGIZE, {track['key']: .1}, now=2)
    if relax is not None:
        publish_measured_vibes(store, 'relax', {track['key']: relax}, now=2)
    with store.conn as conn:
        recording, version = conn.execute('SELECT recording_id,inputs_version_id FROM recording_vibes '
                                          'WHERE vibe=?', (INTENSITY_ENERGIZE,)).fetchone()
        prediction = conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,'
            "lineage_complete,policy_version_id) VALUES (?,?,.1,.2,'artist',0,?)",
            (recording, INTENSITY_ENERGIZE, version)).lastrowid
        conn.execute("UPDATE recording_vibes SET source='artist',support=.2,variance=?,recordings=1,"
                     'prediction_id=?,measurement_id=NULL WHERE recording_id=? AND vibe=?',
                     (variance, prediction, recording, INTENSITY_ENERGIZE))
    generation = store.recommendations.head('home')['id']
    row, = store.radio_catalog.tuning_ranks(generation, 'radio', 'membership', intensity=SOURCES)
    item = {**track, 'musical': musical_character.load(store, [track['key']])[track['key']]}
    # Expected low evidence is confidence * (1 - score), with unknown confidence
    # staying unknown. A separate direct Relax score can still supply calmness.
    assert row['intensity_evidence'] == pytest.approx(.1)
    assert row['chill_evidence'] == pytest.approx(expected)
    assert musical_character.chill_evidence(item) == pytest.approx(expected)


@pytest.mark.parametrize('reserve', [False, True])
def test_initial_queue_uses_other_artists_before_relaxing_a_single_artist_group(store, reserve):
    from yt_playlist.rec.radio_startup import prepared_launch_tracks

    same_artist = [catalog_track(store, f'kula-{i}', artist='Kula Shaker')[0] for i in range(4)]
    others = [catalog_track(store, f'other-{i}')[0] for i in range(8)] if reserve else []
    publish_keyed(store, [('Downtempo', [track['key'] for track in same_artist], .5),
                         *([('Indie Rock', [track['key'] for track in others], .5)] if others else [])])
    publish_bundles(store, {'all': {'wheelhouse': [*same_artist, *others]},
                            '_radio': {'members': {'all': [track['key'] for track in same_artist + others]}}})
    seed = same_artist[0]
    seed['artist_ids'] = sorted(store.artists.track_keys(keys=[seed['key']])[seed['key']])
    picks = prepared_launch_tracks(store, [seed], 2, 100_000, 600)
    assert len(picks) == 2
    assert len({track['key'] for track in [seed, *picks]}) == 3
    if reserve:
        assert all(track['artist'] != 'Kula Shaker' for track in picks)
        assert len({track['artist'] for track in picks}) == 2
    else:
        assert all(track['artist'] == 'Kula Shaker' for track in picks)


def test_initial_queue_resolves_collaborators_before_comparing_artist_gaps(store):
    from yt_playlist.rec.radio_startup import prepared_launch_tracks

    rita = dict(name='Rita Payés', id='rita')
    first, _ = catalog_track(store, 'first-duet', artist='Rita Payés, Elisabeth Roma',
                             credits=[rita, dict(name='Elisabeth Roma', id='elisabeth')])
    second, _ = catalog_track(store, 'second-duet', artist='Rita Payés, Lau Noah',
                              credits=[rita, dict(name='Lau Noah', id='lau')])
    other, _ = catalog_track(store, 'other-performer')
    tracks = [first, second, other]
    publish_keyed(store, [('Downtempo', [track['key'] for track in tracks], .5)])
    publish_bundles(store, {'all': {'wheelhouse': tracks},
                            '_radio': {'members': {'all': [track['key'] for track in tracks]}}})
    assert prepared_launch_tracks(store, [first], 1, 100_000, 600)[0]['key'] == other['key']


@pytest.fixture
def seed(store):
    return seed_catalog(store)


def candidates(store, **tuning):
    result = RadioCandidates(store, 100_000, {**radio_tuning.DEFAULTS, "theme": 1, **tuning})
    result.rng.seed(286)
    return result


def test_ungrouped_library_track_reaches_periodic_on_air_exploration(store, seed):
    from yt_playlist.rec.radio_policy import CandidateView, RadioPolicy

    gap, _ = catalog_track(store, 'ungrouped', artist='Another Artist')
    outside = {'key': identity_key('Catalog only', 'Outside Artist'), 'video_id': 'catalog-only',
               'title': 'Catalog only', 'artist': 'Outside Artist'}
    seed_publication_subjects(store, [outside], unowned=(outside['key'],))
    rows = store.radio_catalog.gap_library_tracks()
    assert [row['key'] for row in rows] == [gap['key']]
    assert store.radio_catalog.gap_discovery_tracks() == []
    model = candidates(store, theme=.5)
    try:
        assert model.gap_pick([seed] * 5) is None
        view = CandidateView(model, None, tuple([seed] * 6), frozenset(), frozenset())
        pick = RadioPolicy(store, lambda: 100_001).next_track(view)
        assert pick['key'] == gap['key']
        assert pick['_radio_rotation_slot'] == 'unplayed'
    finally:
        model.close()


def test_flat_groups_feed_on_air_from_current_membership(store, seed):
    from yt_playlist.rec import group_viz
    from yt_playlist.rec.radio_candidate_inputs import prepared_inputs
    from yt_playlist.rec.stored_radio import PreparedRadio
    head = group_viz.prepared(store)
    assert head and 'generation' not in head
    group = head['groups'][0]['group_id']
    assert group_viz.current_recording_groups(store.conn)
    from yt_playlist.repos.music_api import MusicAPIRepo
    recording = store.conn.execute('SELECT id FROM recordings WHERE identity_key=?',
                                   (seed['key'],)).fetchone()[0]
    assert MusicAPIRepo(store).metadata(recording)['groups'][0]['external_key'] == group
    assert store.group_evidence.roots_complete()
    assert store.recommendations.radio_group_pools_ready(('radio', 'home')) is True
    prepared = PreparedRadio(store, 100_000)
    # The stream keeps its ranked publication while each planning pass reads
    # current membership. No historical group root is written for that read.
    assert store.conn.execute("SELECT 1 FROM settings WHERE key GLOB "
        "'musical_group_evidence:pending:*' LIMIT 1").fetchone() is None
    _, _, _, modes, bundles = prepared_inputs(store, prepared=prepared)
    assert group in modes
    assert group in bundles['_lazy_modes']
    assert prepared.member_counts[group] == 1
    with prepared.planning_read():
        assert [track['key'] for track in prepared.tracks('radio', group, 'membership',
            allowed=lambda _track: True)] == [seed['key']]
    launch = store.radio_catalog.launch_pools(seed['key'])
    assert launch['radio']['mode_key'] == group
    assert [track['key'] for track in store.radio_catalog.starting_group_tracks(
        launch['radio']['id'], 0, 4, 0, group_key=group)] == [seed['key']]
    assert [row['mode_key'] for row in prepared.tuning_ranks('membership', energy=False)] == [group]
    prepared.close()
    assert not store.conn.execute("SELECT 1 FROM settings WHERE key GLOB "
        "'musical_group_evidence:pending:*' LIMIT 1").fetchone()
    from yt_playlist.rec.radio_startup import starter_tracks
    with store.read_view() as reader:
        starts, context, _ = starter_tracks(reader, 100_000, count=1)
    assert starts and starts[0]['_radio_mode'] == group
    assert context['musical_groups'][0]['group_id'] == group
    assert 'group_generation' not in context
    model = RadioCandidates(store, 100_000, radio_tuning.DEFAULTS)
    try:
        assert group in model.pools
        assert model.cluster_for(seed) == group
    finally:
        model.close()
    # A later rank publication has no group generation column to fill.
    refreshed = publish_bundles(store, {'all': {'wheelhouse': [seed]},
        '_radio': {'members': {'all': [seed['key']]}}}, now=100_001)
    assert refreshed == store.recommendations.head('home')['id']
    from yt_playlist.rec.group_roots import maintain_retention
    assert isinstance(maintain_retention(store)['pending'], bool)
    from yt_playlist.rec.measurement import maintain_storage
    assert isinstance(maintain_storage(store, 100_001, progress=True), dict)
    from yt_playlist.controllers.recommendation_jobs import GroupCommands
    import logging
    grooming = GroupCommands(store, lambda: 100_001,
        lambda _label, action, *args: action(*args), lambda: False,
        logging.getLogger(__name__))
    assert grooming.prepare().state == 'ready'
    # A catalog-only row can have a stale group row but must not enter Library
    # views or command membership counts.
    outside_key = identity_key('outside-group-scope', 'Outside Artist')
    with atomic_write(store):
        seed_publication_subjects(store, [{'key': outside_key,
            'video_id': 'outside-group-scope', 'title': 'Outside group scope',
            'artist': 'Outside Artist', 'genre': 'Indie Rock'}], unowned=(outside_key,))
    outside = store.conn.execute('SELECT id FROM recordings WHERE identity_key=?',
                                 (outside_key,)).fetchone()[0]
    with atomic_write(store):
        group_id = store.conn.execute('SELECT id FROM taste_groups WHERE external_key=?',
                                      (group,)).fetchone()[0]
        store.conn.execute('INSERT INTO group_members(recording_id,group_id) VALUES(?,?)',
                           (outside, group_id))
    from yt_playlist.repos.commands import CommandsRepo
    assert outside not in CommandsRepo(store).memberships()
    assert not MusicAPIRepo(store).metadata(outside)['groups']
    gap, _ = catalog_track(store, 'flat-ungrouped', artist='Gap Artist')
    assert gap['key'] in [row['key'] for row in store.radio_catalog.gap_library_tracks()]
    from yt_playlist.repos.enrichment_queue import EnrichmentQueueRepo
    # This also prepares the resweep SQL against the migrated schema; a fresh
    # row lacks the prior enrichment timestamp required to enter that sweep.
    assert isinstance(EnrichmentQueueRepo(store).resweep_candidates(8, 100_000,
        providers=[], now=100_000), list)
    revision_key = ('group_members', f'key:{recording}')
    previous_revision = store._snapshot_revisions.capture((revision_key,))
    with atomic_write(store):
        store.conn.execute('UPDATE group_members SET group_id=NULL WHERE recording_id=?', (recording,))
    assert store._snapshot_revisions.capture((revision_key,)) != previous_revision
    assert store.recommendations.radio_group_pools_ready(('radio', 'home')) is False
    assert seed['key'] in [row['key'] for row in store.radio_catalog.gap_library_tracks()]


def test_ranked_group_reads_exclude_a_recording_that_left_the_library(store, seed):
    from tests.musical_support import publish_measured_vibes
    from yt_playlist.rec import group_viz
    from yt_playlist.rec.radio_startup import starter_tracks

    former, source = catalog_track(store, 'former-library-song', artist='Former Artist')
    group = group_viz.prepared(store)['groups'][0]['group_id']
    with atomic_write(store):
        group_id = store.conn.execute('SELECT id FROM taste_groups WHERE external_key=?', (group,)).fetchone()[0]
        recording = store.tracks.catalog_subject(source)['recording_id']
        store.conn.execute('INSERT INTO group_members(recording_id,group_id) VALUES(?,?)', (recording, group_id))
    generation = publish_bundles(store, {'all': {'wheelhouse': [seed, former]},
        '_radio': {'members': {'all': [seed['key'], former['key']]}}})
    # A strong measured score and the published rank both remain present after
    # Library removal; neither may admit an out-of-scope starter recording.
    publish_measured_vibes(store, 'energize', {former['key']: .99}, now=1000)
    assert [row['key'] for row in store.recommendations.page('radio', 'all', 'membership',
        generation=generation, group_key=group)] == [seed['key'], former['key']]
    grouped = store.radio_catalog.starter_group_tracks(16, 600)
    assert {row['key'] for row in grouped} == {seed['key'], former['key']}
    with atomic_write(store):
        store.conn.execute('UPDATE track_sources SET library_origin=NULL WHERE id=?', (source,))
    # The old ranked publication and group row remain. The canonical Library
    # predicate must still remove the former member before applying the limit.
    assert [row['key'] for row in store.recommendations.page('radio', 'all', 'membership',
        generation=generation, group_key=group, limit=1, after=0)] == []
    assert [row['key'] for row in store.recommendations.page('radio', 'all', 'membership',
        generation=generation, group_key=group)] == [seed['key']]
    assert [row['key'] for row in store.radio_catalog.starter_group_tracks(16, 600)] == [seed['key']]
    assert former['key'] not in {row['key'] for row in store.radio_catalog.starter_library_tracks(600)}
    assert [row['key'] for row in starter_tracks(store, 100_000)[0]] == [seed['key']]
    assert store.conn.execute("SELECT score FROM recording_vibes WHERE recording_id=? AND vibe='energize'",
                              (recording,)).fetchone()[0] == .99
    facts = store.radio_catalog.rotation_facts([seed['key'], former['key']])
    assert facts[seed['key']]['owned'] and not facts[former['key']]['owned']


def test_prepared_starter_selector_rechecks_listening_without_rebuilding_ranks(store, seed):
    from yt_playlist.rec import group_viz

    favorite, favorite_source = catalog_track(store, 'rested-favorite', artist='Rested Artist')
    once, once_source = catalog_track(store, 'heard-once', artist='Once Artist')
    group = group_viz.prepared(store)['groups'][0]['group_id']
    with atomic_write(store):
        group_id = store.conn.execute('SELECT id FROM taste_groups WHERE external_key=?', (group,)).fetchone()[0]
        store.conn.executemany('INSERT INTO group_members(recording_id,group_id) '
            'SELECT recording_id,? FROM track_sources WHERE id=?',
            [(group_id, favorite_source), (group_id, once_source)])
    tracks = [seed, favorite, once]
    publish_bundles(store, {'all': {'wheelhouse': tracks},
        '_radio': {'members': {'all': [track['key'] for track in tracks]}}})
    now = 1796299200
    account = store.accounts.get_master_account().id
    store.history.import_listening_events(account, [
        *[(favorite['key'], favorite['video_id'], now - days * 86400) for days in range(8, 28)],
        (once['key'], once['video_id'], now - 86400),
    ], source_timezone='UTC')
    model = RadioCandidates(store, now)
    try:
        assert {row['key'] for row in model.seed_offer(16)} == {row['key'] for row in tracks}
        store.history.import_listening_events(account, [
            (seed['key'], seed['video_id'], now - 86400),
            (seed['key'], seed['video_id'], now - 2 * 86400),
        ], source_timezone='UTC')
        offered = model.seed_offer(16)
        assert {row['key'] for row in offered} == {favorite['key'], once['key']}
        assert {row['artist'] for row in offered} == {'Rested Artist', 'Once Artist'}
    finally:
        model.close()


def test_recording_details_count_listening_days_without_generated_plays(store, seed):
    other, _ = catalog_track(store, 'unheard', artist='Unheard Artist')
    account = store.accounts.get_master_account().id
    for at in (86400, 86400 + 1000, 2 * 86400):
        store.history.record_play_event(account, seed['key'], seed['video_id'], at,
                                        source_timezone='UTC')
    store.history.record_play_event(account, seed['key'], seed['video_id'], 4 * 86400,
                                    source_timezone='UTC', context_choice=True)
    recording = store.tracks.catalog_subject(
        store.tracks.track_ids_for_videos((seed['video_id'],))[seed['video_id']])['recording_id']
    day = '1970-01-04'
    store.history.repository.record_days(account, 10 * 86400, [
        (seed['key'], None, recording, day, day, 'fixture'),
        (seed['key'], seed['key'], None, day, day, 'another-fixture'),
    ], 'UTC')
    details = store.radio_catalog.recording_details([seed['key'], other['key']])
    assert details[seed['key']]['plays'] == 3
    assert details[other['key']]['plays'] == 0
    assert details[seed['key']]['plays'] == store.conn.execute(
        'SELECT plays FROM listening_day_counts WHERE identity_key=?', (seed['key'],)).fetchone()[0]


def test_flat_on_air_traverses_weighted_current_crossings(store, seed):
    from yt_playlist.repos import live_group_queries

    nearby, entry = catalog_track(store, 'neighbor', 'Indie Rock')
    library = store.conn.execute('SELECT id FROM playlists LIMIT 1').fetchone()[0]
    seed_entry = store.tracks.track_ids_for_videos((seed['video_id'],))[seed['video_id']]
    store.playlists.set_playlist_tracks(library, [seed_entry, entry])
    publish_bundles(store, {'all': {'wheelhouse': [seed, nearby]},
                            '_radio': {'members': {'all': [seed['key'], nearby['key']]}}})
    with atomic_write(store):
        live_group_queries.ensure_scoped_rows(store.conn)
        neighbor_id = store.conn.execute("INSERT INTO taste_groups(external_key,created_at,current_definition) "
            "VALUES('neighbor-group',1000,'{\"name\":\"Neighbor group\"}')").lastrowid
        recording_id = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry,)).fetchone()[0]
        seed_id = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (seed_entry,)).fetchone()[0]
        store.conn.execute('UPDATE group_members SET group_id=? WHERE recording_id=?', (neighbor_id, recording_id))
        left, right = sorted((seed_id, recording_id))
        store.conn.execute('''INSERT INTO recording_neighbor_edges
            (recording_a_id,recording_b_id,likeness,evidence_support,input_digest,scored_at)
            VALUES(?,?,?,?,?,?)''', (left, right, .37, .8, bytes(32), 1000.))
    model = RadioCandidates(store, 100_000, radio_tuning.DEFAULTS)
    try:
        seed_group = model.cluster_for(seed)
        assert model.cluster_for(nearby) == 'neighbor-group'
        assert model._group_affinity(seed_group, 'neighbor-group') == pytest.approx(.37 * .8)
        assert model._neighbours(seed_group)[0] == 'neighbor-group'
        rank_head = store.recommendations.head('home')['id']
        with atomic_write(store):
            store.conn.execute('UPDATE group_members SET group_id=? WHERE recording_id=?',
                               (store.conn.execute('SELECT id FROM taste_groups WHERE external_key=?',
                                                   (seed_group,)).fetchone()[0], recording_id))
        # A playing session keeps the group attribution already assigned to
        # its queued track. The next session reads the moved membership over
        # the same ranked publication.
        assert model.cluster_for(nearby) == 'neighbor-group'
        refreshed = RadioCandidates(store, 100_001, radio_tuning.DEFAULTS)
        try:
            assert refreshed.cluster_for(nearby) == seed_group
        finally:
            refreshed.close()
        assert store.recommendations.head('home')['id'] == rank_head
    finally:
        model.close()


def test_discovery_without_metadata_can_receive_a_sample_through_on_air(store, seed):
    from yt_playlist.rec.radio_policy import CandidateView, RadioPolicy

    discovery = {'key': identity_key('Unmeasured', 'New Artist'), 'video_id': 'unmeasured',
                 'title': 'Unmeasured', 'artist': 'New Artist'}
    seed_publication_subjects(store, [discovery], discoveries=(discovery['key'],))
    assert [row['key'] for row in store.radio_catalog.gap_discovery_tracks()] == [discovery['key']]
    model = candidates(store, theme=.5)
    try:
        view = CandidateView(model, None, tuple([seed] * 18), frozenset(), frozenset())
        pick = RadioPolicy(store, lambda: 100_001).next_track(view)
        assert pick['key'] == discovery['key']
        assert pick['_radio_rotation_slot'] == 'new'
        entry_id = store.tracks.track_ids_for_videos((discovery['video_id'],))[discovery['video_id']]
        recording_id = store.tracks.catalog_subject(entry_id)['recording_id']
        with atomic_write(store):
            store.conn.execute('''INSERT INTO sample_attributes
                (id,recording_id,video_id,run_id,point,filename,captured_at)
                VALUES (?,?,?,?,?,?,?)''',
                ('first-sample', recording_id, discovery['video_id'], 'on-air-test',
                 'thirty', 'first-sample.wav', 100_002))
        assert store.radio_catalog.gap_discovery_tracks() == []
    finally:
        model.close()


@pytest.mark.parametrize('neighbours', [True, False])
def test_midpoint_preview_and_append_space_artists_across_prepared_groups(store, monkeypatch, neighbours):
    from yt_playlist.rec.radio_policy import RadioPolicy
    from yt_playlist.web.radio_state import Phase, Session

    local = [catalog_track(store, f'local-{i}', artist='One Band')[0]
             for i in range(48 if neighbours else 12)]
    credits = store.artists.track_keys(keys=[track['key'] for track in local])
    assert len({tuple(sorted(credits[track['key']])) for track in local}) == 1
    nearby = [catalog_track(store, f'nearby-{i}', 'Indie Rock')[0]
              for i in range(12)] if neighbours else []
    corpus = [('Downtempo', [track['key'] for track in local], .1)]
    if nearby:
        corpus.append(('Indie Rock', [track['key'] for track in nearby], .9))
    membership = publish_keyed(store, corpus)
    tracks = local + nearby
    groups = {version: [track for track in tracks if membership[track['key']] == version]
              for version in set(membership.values())}
    assert len(groups) == (2 if neighbours else 1)
    publish_bundles(store, {
        'all': {'wheelhouse': tracks}, '_radio': {'members': {'all': [track['key'] for track in tracks]}},
    })
    model = candidates(store, theme=.5)
    assert model.prepared_streams
    history = local[:2]
    control_radio_checkpoints(monkeypatch)
    with radio_controller(monkeypatch, store, tracks) as (controller, remote, *_):
        remote.ids = [track['video_id'] for track in history]
        identity = store.accounts.get_master_account().id
        playlist = store.playlists.upsert_playlist(identity, 'PLSESSION', 'Radio Session', 2, '', 1234)
        entries = store.tracks.track_ids_for_videos(remote.ids)
        store.playlists.set_playlist_tracks(playlist, [entries[video] for video in remote.ids])
        directions = RadioDirections(model, history[0])
        session = Session(remote, model, identity, 'Radio Session', playlist='PLSESSION', local_id=playlist,
                          phase=Phase.PLAYING, directions=directions, tracks=history.copy(),
                          selected=history.copy(), heard=history.copy(), position=1, furthest=1)
        controller.session = session
        RadioPolicy.update_directions(session.candidate_view(), session.history_view())
        preview = directions.slots[directions.active]['tracks']
        assert len(preview) == DEPTH
        assert len({track['video_id'] for track in history + preview}) == 2 + DEPTH
        if neighbours:
            # One Band is still within the previous six songs at every pick.
            assert all(track['artist'] != 'One Band' for track in preview)
        else:
            assert all(track['artist'] == 'One Band' for track in preview)
        assert controller._append(session)
        assert remote.adds == [[preview[0]['video_id']]]
        assert session.tracks[-1]['video_id'] == preview[0]['video_id']


@pytest.mark.parametrize('restored, advancing', [
    (False, None), (True, None), (False, 'before replace'),
    (False, 'during readback'), (False, 'explicit song during readback'),
])
def test_midpoint_alternative_uses_nearby_artists_before_repeating(store, monkeypatch, restored, advancing):
    from yt_playlist.rec import radio_rotation
    from yt_playlist.rec.radio_policy import RadioPolicy
    from yt_playlist.web.radio_state import Phase, Session

    history = [catalog_track(store, 'heard', 'Downtempo', artist='One Band')[0]]
    next_song = catalog_track(store, 'next', 'Downtempo', artist='Two Bands')[0]
    active = [catalog_track(store, f'active-{i}')[0] for i in range(12)]
    narrow = [catalog_track(store, f'narrow-{i}', 'Indie Rock', artist='Two Bands')[0]
              for i in range(12)]
    varied = [catalog_track(store, f'varied-{i}', 'Synthwave')[0] for i in range(24)]
    tracks = history + [next_song] + active + narrow + varied
    groups = {genre: [track['key'] for track in pool] for genre, pool in (
        ('Downtempo', history + [next_song] + active), ('Indie Rock', narrow), ('Synthwave', varied))}
    membership = publish_keyed(store, [(genre, keys, vector)
                                       for (genre, keys), vector in zip(groups.items(), [.1, .5, .9], strict=True)])
    publish_bundles(store, {
        'all': {'wheelhouse': tracks}, '_radio': {'members': {'all': [track['key'] for track in tracks]}},
    })
    model = candidates(store, theme=.5)
    assert model.prepared_streams
    # Only steer which adjacent group the slot starts from. Pool hydration,
    # continuation ranking and playlist writes still run in production code.
    scheduled = [next_song] if advancing else []
    model.retain(history + scheduled + (narrow[:DEPTH] if restored else []))
    monkeypatch.setattr(model, '_track_group_priority',
                        lambda _context, group, _direction: group != membership[narrow[0]['key']])
    monkeypatch.setattr(RadioDirections, '_alternate_roles', lambda _, slots: dict.fromkeys(slots, 'adjacent'))
    control_radio_checkpoints(monkeypatch)
    with radio_controller(monkeypatch, store, tracks) as (controller, remote, *_):
        remote.ids = [track['video_id'] for track in history + scheduled]
        identity = store.accounts.get_master_account().id
        playlist = store.playlists.upsert_playlist(identity, 'PLSESSION', 'Radio Session', len(remote.ids), '', 1234)
        store.playlists.set_playlist_tracks(playlist, list(store.tracks.track_ids_for_videos(remote.ids).values()))
        directions = RadioDirections(model, history[0])
        if restored:
            directions.slots[1] = directions._proposal(narrow[0], narrow[:DEPTH])
            directions.decay = {1: 5, 2: 4, 3: 3}
        session = Session(remote, model, identity, 'Radio Session', playlist='PLSESSION', local_id=playlist,
                          phase=Phase.PLAYING, directions=directions, tracks=history + scheduled,
                          selected=history + scheduled, heard=history.copy(), position=0, furthest=0)
        controller.session = session
        controller.ctx.bridge.now_playing = {'playlist_ytm_id': 'PLSESSION', 'video_id': 'heard',
                                             'paused': False, 'duration': 200, 'position': 30}
        controller.ctx.bridge.now_playing_seen_at = time.monotonic()
        controller.ctx.bridge.native_ids = remote.ids.copy()
        RadioPolicy.update_directions(session.candidate_view(), session.history_view())
        controller.listening.observe(session)
        branch = directions.slots[1]
        preview = branch['tracks']
        assert len(preview) == DEPTH
        if restored:
            assert directions.decay[1] == 5
        assert preview[0]['artist'] == 'Two Bands'
        assert all(radio_rotation.artist_gap(track, history + preview[:i]) > radio_rotation.ARTIST_GAP
                   for i, track in enumerate(preview))
        chosen = preview[0]['video_id'] if advancing == 'explicit song during readback' else None
        assert controller.select(branch['id'], directions.menu_id, chosen)['ok']
        if advancing == 'before replace':
            controller.ctx.bridge.now_playing.update(video_id='next')
            controller.listening.observe(session)
        elif advancing:
            read_playlist = remote.get_playlist

            def read_after_transition(playlist, limit=None):
                monkeypatch.setattr(remote, 'get_playlist', read_playlist)
                controller.ctx.bridge.now_playing.update(video_id='next')
                return read_playlist(playlist, limit)

            monkeypatch.setattr(remote, 'get_playlist', read_after_transition)
        controller.advance(session)
        assert remote.adds == [[remote.ids[-1]]]
        assert [track['video_id'] for track in session.tracks] == remote.ids
        if advancing:
            assert remote.ids[:2] == ['heard', 'next']
            if chosen:
                assert remote.ids[-1] == chosen
                assert all(track['artist'] != 'Two Bands' for track in session.directions.slots[1]['tracks'][1:])
            else:
                assert session.tracks[-1]['artist'] != 'Two Bands'
        else:
            assert remote.ids == ['heard', preview[0]['video_id']]


@pytest.mark.parametrize('energy', [.5, .2])
def test_retained_alternative_rechecks_artist_spacing_after_history_changes(store, monkeypatch, energy):
    from yt_playlist.rec import radio_rotation
    from tests.musical_support import publish_intensities

    heard = catalog_track(store, 'heard', artist='One Band')[0]
    later = catalog_track(store, 'later', artist='Two Bands')[0]
    narrow = [catalog_track(store, f'narrow-{i}', 'Indie Rock', artist='Two Bands')[0]
              for i in range(12)]
    varied = [catalog_track(store, f'varied-{i}', 'Synthwave')[0] for i in range(24)]
    tracks = [heard, later, *narrow, *varied]
    publish_intensities(store, {track['key']: .4 for track in tracks})
    membership = publish_keyed(store, [
        ('Downtempo', [heard['key'], later['key']], .1),
        ('Indie Rock', [track['key'] for track in narrow], .5),
        ('Synthwave', [track['key'] for track in varied], .9),
    ])
    publish_bundles(store, {
        'all': {'wheelhouse': tracks}, '_radio': {'members': {'all': [track['key'] for track in tracks]}},
    })
    model = candidates(store, theme=.5, energy=energy)
    monkeypatch.setattr(model, '_track_group_priority',
                        lambda _context, group, _direction: group != membership[narrow[0]['key']])
    monkeypatch.setattr(RadioDirections, '_alternate_roles', lambda _, slots: dict.fromkeys(slots, 'adjacent'))
    directions = RadioDirections(model, heard)
    directions.update([heard], [], 0)
    slot = next(slot for slot in range(4) if slot != directions.active
                and directions.slots[slot]['tracks'][0]['artist'] == 'Two Bands')
    before = directions.slots[slot]['tracks']
    assert all(radio_rotation.artist_gap(track, [heard, *before[:i]]) > radio_rotation.ARTIST_GAP
               for i, track in enumerate(before))
    directions.decay[slot] = 5  # This alternative has not reached its ordinary refresh deadline.

    directions.update([heard, later], [], 1)
    after = directions.slots[slot]['tracks']
    assert len(after) == DEPTH
    assert all(radio_rotation.artist_gap(track, [heard, later, *after[:i]]) > radio_rotation.ARTIST_GAP
               for i, track in enumerate(after))
    assert directions.decay[slot] == 5
    assert not directions.update([heard, later], [], 1)


@pytest.mark.parametrize('energy', [.5, .2])
def test_on_air_spaces_shared_performers_across_collaboration_credits(store, energy):
    from yt_playlist.rec import radio_rotation
    from yt_playlist.rec.artist_variety import members
    from tests.musical_support import publish_intensities

    shared = {'name': 'Rita Payés', 'id': 'UC-rita'}
    collaborations = [
        ('Rita Payés, Elisabeth Roma', [shared, {'name': 'Elisabeth Roma', 'id': 'UC-elisabeth'}]),
        ('Rita Payés', [shared]),
        ('Rita Payés, Pol Batlle', [shared, {'name': 'Pol Batlle', 'id': 'UC-pol'}]),
    ]
    repeated = [catalog_track(store, f'rita-{i}', artist=label, credits=credits)[0]
                for i, (label, credits) in enumerate(collaborations)]
    alternatives = [catalog_track(store, f'alternative-{i}')[0] for i in range(24)]
    publish_intensities(store, {track['key']: .4 for track in repeated + alternatives})
    publish_bundles(store, {'all': {'wheelhouse': repeated + alternatives}})
    model = candidates(store, theme=.5, energy=energy)
    try:
        model.retain(repeated)
        assert members(repeated[0]) & members(repeated[1]) & members(repeated[2])
        assert model.next_track(repeated[:1])['key'] not in {track['key'] for track in repeated}
        directions = RadioDirections(model, repeated[0])
        directions.update(repeated[:1], [], 0)
        preview = directions.slots[directions.active]['tracks']
        assert len(preview) == DEPTH
        assert all(radio_rotation.artist_gap(track, [repeated[0], *preview[:i]]) >
                   radio_rotation.ARTIST_GAP for i, track in enumerate(preview))

        # Check a saved menu from before canonical credits were attached.
        uncredited = lambda row: {key: value for key, value in row.items() if key != 'artist_ids'}
        resumed = RadioDirections(model, uncredited(repeated[0]))
        resumed.slots[0] = resumed._proposal(uncredited(repeated[1]),
                                            [uncredited(repeated[1]), *map(uncredited, alternatives[:5])])
        resumed.update([uncredited(repeated[0])], [], 1)
        repaired = resumed.slots[0]['tracks']
        assert len(repaired) == DEPTH
        assert all(radio_rotation.artist_gap(track, [repeated[0], *repaired[:i]]) >
                   radio_rotation.ARTIST_GAP for i, track in enumerate(repaired))
    finally:
        model.close()


@pytest.mark.parametrize('alternatives', [True, False])
def test_midpoint_resume_repairs_uncommitted_fallback_preview(store, monkeypatch, alternatives):
    from yt_playlist.rec.radio_policy import RadioPolicy
    from yt_playlist.rec.radio_restored import RestoredCandidates
    from yt_playlist.web.radio_persistence import encode, restore
    from yt_playlist.web.radio_state import Phase, Session

    local = [catalog_track(store, f'local-{i}', artist='One Band')[0] for i in range(12)]
    others = [catalog_track(store, f'other-{i}')[0] for i in range(12)] if alternatives else []
    publish_bundles(store, {'all': {'wheelhouse': local + others}})
    control_radio_checkpoints(monkeypatch)
    with radio_controller(monkeypatch, store, local + others) as (controller, remote, *_):
        committed = local[:3]
        committed_ids = [track['video_id'] for track in committed]
        remote.ids = committed_ids.copy()
        identity = store.accounts.get_master_account().id
        playlist = store.playlists.upsert_playlist(identity, 'PLSESSION', 'Radio Session', 3, '', 1234)
        entries = store.tracks.track_ids_for_videos(remote.ids)
        store.playlists.set_playlist_tracks(playlist, [entries[video] for video in remote.ids])
        model = candidates(store, theme=.5)
        try:
            directions = RadioDirections(model, local[0])
            directions.slots[0] = directions._proposal(local[0], local[2:2 + DEPTH])
            session = Session(remote, model, identity, 'Radio Session', playlist='PLSESSION', local_id=playlist,
                              phase=Phase.PLAYING, directions=directions, tracks=committed.copy(),
                              selected=committed.copy(), heard=committed[:2], position=1, furthest=1)
            checkpoint = json.loads(encode(session))
        finally:
            model.close()

        restored = RestoredCandidates(store, lambda: 100_000, checkpoint, RadioCandidates)
        try:
            session = restore(checkpoint, remote, identity, restored)
            controller.session = session
            RadioPolicy.update_directions(session.candidate_view(), session.history_view())
            assert not restored.prepared_streams
            preview = session.directions.slots[0]['tracks']
            assert len(preview) == DEPTH
            assert preview[0]['video_id'] == committed[-1]['video_id']
            if alternatives:
                assert len({track['artist'] for track in preview}) == DEPTH
            else:
                assert {track['artist'] for track in preview} == {'One Band'}
            assert controller._append(session)
            assert remote.adds == [[preview[1]['video_id']]]
            assert [track['video_id'] for track in session.tracks[:3]] == committed_ids
            assert remote.ids[:3] == committed_ids
            assert session.tracks[-1]['video_id'] == preview[1]['video_id']
        finally:
            restored.close()


def test_tuning_finds_latest_live_radio_offer_by_recording_identity(store):
    offered, _ = catalog_track(store, 'offered')
    other, _ = catalog_track(store, 'other')
    with store.conn:
        store.conn.executemany(
            'INSERT INTO rec_served_impressions '
            '(request_id,surface,lane,identity_key,rank,provenance,served_at) '
            "VALUES (?,?,'radio',?,1,?,?)",
            [(str(at), surface, key, json.dumps({'policy_kind': kind}), at)
             for at, surface, key, kind in [
                 (10, 'radio_seed', offered['key'], 'live'),
                 (20, 'radio_directions', offered['key'], 'live'),
                 (30, 'home', offered['key'], 'live'),
                 (40, 'radio_directions', offered['key'], 'shadow'),
                 (50, 'home', other['key'], 'live'),
             ]])
    statements = []
    store.conn.set_trace_callback(statements.append)
    try:
        ranks = store.radio_catalog.tuning_ranks(1, 'radio', 'membership', fresh_surface='home',
                                                pinned_genre='downtempo')
    finally:
        store.conn.set_trace_callback(None)
    assert {row['key']: row['last_offered'] for row in ranks} == {offered['key']: 20, other['key']: None}
    query, = (sql for sql in statements if 'offered AS' in sql)
    plan = [row[3] for row in store.conn.execute('EXPLAIN QUERY PLAN ' + query)]
    assert any('ix_rec_served_key_at' in step and 'identity_key=?' in step for step in plan), plan


def test_prepared_pool_reuses_the_recordings_preferred_playable_video(store, seed):
    actual = {**seed, 'video_id': 'playable', 'duration': 200}
    store.tracks.upsert_track('playable', seed['title'], seed['artist'], '', 200)
    store.tracks.remember_playback_source({**seed, 'duration': 200}, actual,
        evidence={'playlist': 'PL', 'set_video_id': 'owned'}, now=1)
    selected = store.radio_catalog.launch_seed(seed['video_id'])
    assert (selected['video_id'], selected['duration']) == ('playable', 200)
    c = candidates(store)
    assert [t['video_id'] for t in c._load(c.cluster_for(seed))] == ['playable']
    assert c.seed_offer(1)[0]['video_id'] == 'playable'
    store.tracks.upsert_track('playable', seed['title'], seed['artist'], '', 200, available=False)
    assert store.radio_catalog.launch_seed(seed['video_id'])['video_id'] == seed['video_id']


def test_album_links_survive_prepared_and_catalog_hydration_and_metadata_refresh(store, seed):
    store.tracks.observe_track_entry('seed', seed['title'], seed['artist'],
                                     album='Seed album', album_browse_id='MPREseed')
    c = candidates(store)
    prepared = c._load(c.cluster_for(seed))[0]
    assert (prepared['album'], prepared['album_browse_id']) == ('Seed album', 'MPREseed')
    fresh, _ = catalog_track(store, 'catalog-album')
    store.tracks.observe_track_entry(fresh['video_id'], fresh['title'], fresh['artist'],
                                     album='Catalog album', album_browse_id='MPREcatalog')
    picked = c.next_track([seed])
    assert picked['video_id'] == fresh['video_id']
    assert (picked['album'], picked['album_browse_id']) == ('Catalog album', 'MPREcatalog')
    store.tracks.observe_track_entry(fresh['video_id'], fresh['title'], fresh['artist'],
                                     album='Enriched album', album_browse_id='MPREenriched')
    assert c.refresh_metadata([picked])
    assert (picked['album'], picked['album_browse_id']) == ('Enriched album', 'MPREenriched')


def test_themed_catalog_refill_does_not_downrank_similar_recordings(store, seed):
    first, _ = catalog_track(store, 'untuned-first')
    second, _ = catalog_track(store, 'untuned-second')
    disliked, _ = catalog_track(store, 'disliked-reference', label='Jungle')
    baseline = candidates(store).next_track([seed])
    alternate = second if baseline['key'] == first['key'] else first
    # These candidates have content vectors but no collaborative or prepared ranks.
    store.rec_model.replace_rec_content_vectors([
        (key, np.array(vector, dtype=np.float32).tobytes())
        for key, vector in [(disliked['key'], [1, 0]), (baseline['key'], [1, 0]),
                            (alternate['key'], [0, 1])]])
    seed_dislike(store, disliked['key'], until=200_000, now=1)
    assert candidates(store).next_track([seed])['key'] == baseline['key']


def test_themed_fills_all_four_streams_with_unprepared_catalog_tracks(store, seed, monkeypatch):
    seed_publication_subjects(store, [
        {'key': f'catalog-{i}|artist catalog-{i}', 'video_id': f'catalog-{i}',
         'title': f'catalog-{i}', 'artist': f'Artist catalog-{i}',
         'genre': 'Downtempo', 'year': '2001', 'duration_s': 200}
        for i in range(30)])
    c = candidates(store)

    def forbidden(*args, **kwargs):
        pytest.fail("Themed backfill must not load or rerank the full library model")

    monkeypatch.setattr(embed, "load_content_vectors", forbidden)
    monkeypatch.setattr(store.rec_model, "content_generation", forbidden)
    plans = RadioDirections(c, seed)
    assert plans.update([seed], [], 0)
    future = [t for branch in plans.slots for t in branch["tracks"]]
    assert len(future) == 4 * DEPTH
    assert len({t["video_id"] for t in future}) == len(future)
    assert all(genre(t) == genre(seed) and t["video_id"] != seed["video_id"] for t in future)
    assert not plans.update([seed], [], 0)


def test_themed_keeps_refilling_beyond_one_catalog_batch(catalog_inputs, monkeypatch, record_property):
    # An entire rejected page must not hide the matching catalog entries after it.
    store, seed = catalog_inputs.store, catalog_inputs.seed
    phases = {}
    started = time.perf_counter()
    catalog_inputs.add('muted', CLUSTER_POOL_LIMIT, artist='Muted Artist')
    expected = {track['video_id'] for track in catalog_inputs.add('eligible', CLUSTER_POOL_LIMIT + 7)}
    phases['catalog_population_seconds'] = time.perf_counter() - started
    monkeypatch.setattr(store.rec_model, "muted_artists", lambda: {"Muted Artist"})
    started = time.perf_counter()
    c = candidates(store)
    phases['candidate_construction_seconds'] = time.perf_counter() - started
    batches, read = [], c._read_vectors
    vector_reads, refills = [], []
    themed_pool = radio_catalog.themed_pool

    def refill(*args, **kwargs):
        observed = {'limit': kwargs['limit']}
        started = time.perf_counter()
        try:
            tracks = themed_pool(*args, **kwargs)
            observed['returned'] = len(tracks)
            return tracks
        finally:
            observed['seconds'] = time.perf_counter() - started
            refills.append(observed)

    def bounded(keys):
        batches.append(len(keys))
        assert len(keys) <= CLUSTER_POOL_LIMIT
        started = time.perf_counter()
        try:
            return read(keys)
        finally:
            vector_reads.append({'keys': len(keys), 'seconds': time.perf_counter() - started})

    monkeypatch.setattr(radio_catalog, "themed_pool", refill)
    monkeypatch.setattr(c, "_read_vectors", bounded)
    history = [seed]
    started = time.perf_counter()
    for _ in range(len(expected)):
        pick = c.next_track(history)
        assert pick is not None
        assert pick["video_id"] in expected
        assert pick["key"] not in {t["key"] for t in history}
        history.append(pick)
    phases['eligible_draws_seconds'] = time.perf_counter() - started
    assert {t["video_id"] for t in history[1:]} == expected
    started = time.perf_counter()
    assert c.next_track(history) is None
    phases['exhaustion_seconds'] = time.perf_counter() - started
    assert max(batches) == CLUSTER_POOL_LIMIT
    assert any(call.args[1] >= CLUSTER_POOL_LIMIT for call in catalog_inputs.pages.call_args_list)
    record_property('catalog_refill', json.dumps({
        'page_size': CLUSTER_POOL_LIMIT, 'muted_tracks': CLUSTER_POOL_LIMIT,
        'eligible_tracks': len(expected), 'phases': phases,
        'refills': refills, 'vector_reads': vector_reads,
    }))


def test_themed_catalog_respects_exclusions_and_current_metadata(store, seed):
    rejected = {}
    for name in ("disliked", "dismissed", "muted", "reserved", "heard", "override", "duplicate"):
        rejected[name] = catalog_track(store, name)
    catalog_track(store, "unavailable", available=0)
    catalog_track(store, "too-long", duration=100_000)
    catalog_track(store, "unknown", label=None)
    catalog_track(store, "same-family", label="Synthwave")
    # The underlying recording is Downtempo, but the current YouTube source override wins.
    with store.conn:
        catalog.choose_field(store.conn, rejected["override"][1], 'genre', 'Indie Rock', 'test', now=1)
    # Another video of an already heard recording is not another eligible song.
    heard, tid = rejected["duplicate"]
    store.tracks.upsert_track("duplicate-video", heard["title"], heard["artist"], "", 200)
    rid = store.tracks.catalog_subject(tid)["recording_id"]
    store.tracks.associate_youtube_item("duplicate-video", rid, source="test", evidence={"verified": True}, now=1)
    heard["key"] = store.tracks.identity_key_for_video(heard["video_id"])
    assert store.tracks.identity_key_for_video("duplicate-video") == heard["key"]
    good, good_id = catalog_track(store, "corrected", label="Indie Rock")
    with store.conn:
        catalog.choose_field(store.conn, good_id, 'genre', 'Downtempo', 'test', now=1)
    c = candidates(store)
    # Feedback can arrive after construction, before these tracks enter a menu.
    seed_dislike(store, rejected["disliked"][0]["key"], 200_000, 1)
    store.rec_model.record_feedback("for_you", rejected["dismissed"][0]["key"], "dismiss", now=1)
    store.rec_model.record_feedback("for_you", "artist:Artist muted", "mute", now=1)
    history = [heard, rejected["heard"][0], seed]
    excluded = {rejected["reserved"][0]["video_id"]}
    pick = c.next_track(history, excluded=excluded)
    assert pick["video_id"] == good["video_id"]
    assert genre(pick) == genre(seed)
    assert c.next_track(history + [pick], excluded=excluded) is None


@pytest.mark.parametrize("comfort", [0, 1])
def test_themed_catalog_keeps_library_and_discovery_distinct(store, seed, comfort):
    owned, _ = catalog_track(store, "owned")
    store.discovery.upsert_discovered_track("fresh-key", "fresh-video", "Fresh", "New Artist", "", "",
                                           "Downtempo", "2001", "artist:new", 1)
    # The Discovery import's genre hint is not evidence for this recording.
    # A confirmed track genre makes it eligible for the exact-genre request.
    entry = store.tracks.track_ids_for_videos(('fresh-video',))['fresh-video']
    with store.conn:
        catalog.choose_field(store.conn, entry, 'genre', 'Downtempo', 'test', now=1)
    pick = candidates(store, comfort=comfort).next_track([seed])
    assert pick["video_id"] == (owned["video_id"] if comfort else "fresh-video")
    assert bool(pick["_radio_fresh"]) == (comfort == 0)


@pytest.mark.parametrize("label", ["DRUM AND BASS", "Drum & Bass", "drum-and-bass"])
def test_themed_catalog_matches_genre_aliases_and_punctuation(store, seed, label):
    current = {**seed, "genre": "Drum & Bass"}
    expected, _ = catalog_track(store, "alias", label=label)
    catalog_track(store, "related", label="Jungle")
    pick = candidates(store).next_track([current], current=current)
    assert pick["video_id"] == expected["video_id"]


@pytest.mark.parametrize("theme", [0, .5, .99])
def test_catalog_workaround_is_limited_to_fully_themed(store, seed, monkeypatch, theme):
    catalog_track(store, "unprepared")

    def forbidden(*args, **kwargs):
        pytest.fail("Other theme settings must keep their existing candidate selection")

    monkeypatch.setattr(radio_catalog, "themed_pool", forbidden)
    c = candidates(store, theme=theme)
    assert c.next_track([seed]) is None
