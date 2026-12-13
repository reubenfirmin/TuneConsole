"""Engineering contracts for shared consumers, not a listening-quality verdict."""
from copy import deepcopy
from tests.derived_rating_support import seed_dislike
import json
import logging
from types import SimpleNamespace

import pytest

from tests.conftest import seed_catalog_track
from tests.genre_catalog_support import bound_catalog
from tests.home_fixture_support import publish_menu
from tests.musical_support import prepare_profiles
from tests.prepared_fixture_support import prepared_template
from tests.recommendation_support import publish_bundles, seed_publication_subjects
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, initialize_consumer, reuse_reporting_reader)
from yt_playlist.composition.store import Store
from yt_playlist.composition import pool_composition
from yt_playlist.repos import catalog_writes as catalog
from yt_playlist.util import genre_catalog, genre_map
from yt_playlist.rec import (fresh_pool, home_cards, home_prepared, home_vibe, library_pool_inputs as library_pool,
                             mix_tuning, musical_character, musical_profiles,
                             musical_preparation, surfaces, vibe_pools)
from yt_playlist.controllers.musical_profiles import MusicalProfiles

# These are consumer contracts after unlock. Real startup/readiness is covered
# separately by test_growth_readiness and test_growth_journey.
pytestmark = pytest.mark.usefixtures('unlocked_home_controls')


def measured_profile(scores):
    profile = musical_profiles.resolve([])
    fits = {preset: {'score': score, 'support': .8, 'source': 'audio_measurement'}
            for preset, score in scores.items()}
    profile['vibes'] = {
        'fits': fits,
        'intensity_fits': {preset: fits[preset] for preset in ('energize', 'release') if preset in fits},
    }
    return profile


@pytest.fixture
def controlled_profiles(monkeypatch):
    # These consumers own pool selection, genre reserves and served stamps.
    # Profile inference and its replacement publication remain real in the
    # independent profile-stamp test below and in test_vibe_prediction.
    profiles = {}
    monkeypatch.setattr(MusicalProfiles, 'profile_pages',
                        lambda _repo, keys: [{key: deepcopy(profiles[key]) for key in keys if key in profiles}])

    def add(key, intensity):
        profile = measured_profile({preset: intensity if preset in ('energize', 'release') else 1 - intensity
                                    for preset in home_vibe.PRESETS})
        profiles[key] = profile
        return musical_character.compact(profile)

    return add


@pytest.fixture
def character_consumer(monkeypatch, controlled_profiles):
    # These consumers assemble completed lower-layer results. SQL/file reads,
    # numerical preparation and access admission have independent real owners.
    reader = SimpleNamespace(
        _read_only=True,
        settings=SimpleNamespace(get_setting=lambda key: None),
        recommendations=SimpleNamespace(framing=lambda *args, **kwargs: {},
                                        pool=lambda *args: {'live': False}),
        rec_ledger=SimpleNamespace(card_views=lambda lane: 0),
        musical_profiles=MusicalProfiles.__new__(MusicalProfiles),
        artists=SimpleNamespace(track_keys=lambda *, keys: {}),
        rec_query=SimpleNamespace(track_genres=lambda keys: {}, track_decades=lambda keys: {},
            artist_genre_years_for=lambda artists: {},
            track_audio_features=lambda: {}, library_keys=lambda: set()),
        genres=SimpleNamespace(feature_axes=lambda genres:
            {genre: (genre_map.family(genre), None) for genre in genres}),
        memoized_read=lambda key, read: read())
    # The recipe producer is below card composition. Keep the actual journey,
    # ranker, profile stamp and card construction under test.
    monkeypatch.setattr(home_cards.recipes, 'roll_recipe', lambda *args, **kwargs:
                        {'journey': 'warm_up', 'dj': {'seed': 1}, 'facets': {}})
    with home_vibe.authorized(reader, 'relax'):
        yield reader


def _prepare_opportunities(store, *, controlled=None):
    pools = {}
    # Only the fallback-ranking case needs to cross the full 40-item mode head.
    # Publication/edit/exclusion owners need a full 12-track card and contrasting
    # genres, rather than preparing 128 profiles for the same state transition.
    count, good_start = (64, 40) if controlled is not None else (24, 12)
    # Metadata owners commit their reservations before writing file bodies.
    for lane in ('library', 'fresh'):
        items = []
        for i in range(count):
            key = f'{lane}-{i}'
            good = i >= good_start
            genre = ('Metal' if i % 2 else 'Techno') if good else 'Jazz'
            if controlled and i == 0:
                genre = 'Techno'
            audio = {'mood_relaxed': .95 if good else .05}
            item = dict(key=key, video_id=key, title=key, artist=f'Artist {key}', album='',
                        genre=genre, score=.1 if good else 10, year='2000')
            if controlled:
                item['musical'] = controlled(key, .05 if good else .95)
            elif lane == 'library':
                seed_catalog_track(store, key, key, item['artist'], video_id=key, genre=genre,
                                   **audio)
            else:
                store.discovery.upsert_discovered_track(key, key, key, item['artist'], '', None,
                                                       genre, '2000', None, 1, audio=audio)
            items.append(item)
        pools[lane] = items
    # Prepare profiles before the sole publication; prepare_vibes would publish
    # these same ordinary pools a second time after their initial publication.
    if controlled is None:
        prepare_profiles(store)
        publish_bundles(store, {
            '0': {'wheelhouse': pools['library'][:40], 'fresh': pools['fresh'][:40]},
            'all': {'wheelhouse': pools['library'], 'explore': pools['library'], 'fresh': pools['fresh']},
            '_meta': {'full_pools': True, 'comfort_pool': 0}}, 1000, vibes=True)
        with mix_tuning.adjusting_vibe(store, 1000):
            store.settings.set_setting(home_vibe.SETTING, 'relax')
    return pools


@pytest.fixture(scope='module')
def opportunities_template(_pristine_current_schema):
    with prepared_template(_pristine_current_schema, _prepare_opportunities) as template:
        yield template


@pytest.fixture
def opportunities(store, opportunities_template):
    return opportunities_template.restore(store)


@pytest.fixture(scope='module')
def profile_stamp_schema():
    with bounded_consumer_schema((('techno', 'Techno'),)) as schema:
        yield schema


@pytest.fixture(scope='module')
def profile_stamp_template(profile_stamp_schema):
    def build(store):
        item = profile_stamp_input(store)
        # Ranking is a completed lower-layer input to this publication/consumer
        # contract. Keep real typed pools and profile files, without computing
        # six presets over 48 subjects or preparing whole Home menus twice.
        publish_bundles(store, {
            'all': {'wheelhouse': [item]},
            '_meta': {'full_pools': True, 'comfort_pool': 0},
            '_vibes': {'version': home_vibe.VERSION,
                       'pools': {'relax': {'wheelhouse': [item]}}}}, 1000)
        with mix_tuning.adjusting_vibe(store, 1000):
            store.settings.set_setting(home_vibe.SETTING, 'relax')
        return {'library': [item], 'fresh': []}

    with prepared_template(profile_stamp_schema, build) as template:
        yield template


def profile_stamp_input(store):
    key = 'profile-stamp'
    seed_catalog_track(store, key, 'Profile stamp', 'Artist', video_id=key,
                       genre='Techno', mood_relaxed=.95)
    publish_recording_profiles(store, 1000)
    return dict(key=key, video_id=key, title='Profile stamp', artist='Artist',
                album='', genre='Techno', score=1)


@pytest.fixture
def radio_profile_store(tmp_path, profile_stamp_schema, monkeypatch):
    # Radio persists one published profile; it does not consume a Vibe menu or
    # the template's complete SQL/file-copy isolation workflow.
    store = Store(tmp_path / 'radio-profile.db')
    try:
        store.conn.execute('PRAGMA synchronous=NORMAL')
        initialize_consumer(store, profile_stamp_schema)
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        with monkeypatch.context() as patch, reuse_reporting_reader(store, monkeypatch):
            bound_catalog(patch, entries=(('techno', 'Techno'),))
            # This consumer has one named genre, with no ancestry dependency.
            patch.setattr(genre_catalog, '_parents', lambda: {})
            item = profile_stamp_input(store)
            publish_bundles(store, {'all': {'wheelhouse': [item]},
                                   '_meta': {'full_pools': True, 'comfort_pool': 0}}, 1000)
            yield store
    finally:
        store.conn.close()


def publish_recording_profiles(store, now):
    # Keep actual catalog capture, inference, guarded publication and profile
    # files. The progressive worker also runs independent Vibe prediction and
    # content-vector producers, which this menu-stamp contract does not consume.
    with store.read_snapshot() as snapshot:
        pending = snapshot.store.prepared_content.pending()
        rows = snapshot.store.prepared_content.capture(pending)
        profiles = musical_preparation.recordings(
            rows, inputs=musical_preparation.load_inputs(snapshot.store, rows))
        assert profiles
        assert snapshot.publish_ordered(lambda: store.musical_profiles.publish_recordings(profiles, now))


@pytest.fixture
def profile_stamp_store(profile_stamp_template):
    # This application contract needs one private consumer. Complete file-copy,
    # inode, payload and two-consumer isolation belong to
    # test_prepared_fixture_support's profile-bearing fixture owners.
    with profile_stamp_template.open(':memory:') as store:
        yield store


def test_fit_precedes_pool_heads_within_explicit_genres_in_cached_fallbacks(
        character_consumer, controlled_profiles, monkeypatch):
    store = character_consumer
    pools = _prepare_opportunities(store, controlled=controlled_profiles)
    # The consumer receives complete lower-layer pool/catalog results. Real
    # typed reads are owned by test_vibe_pool_reads; the reserve test below
    # independently owns preparation before global/mode truncation.
    def stored(_reader, _preset, lanes, _include, _avoid, **_options):
        return {lane: deepcopy(pools['fresh'] if lane == 'fresh' else pools['library']
                              if lane in ('wheelhouse', 'explore') else []) for lane in lanes}

    monkeypatch.setattr(vibe_pools, 'live_reserves', stored)
    store.recommendations.selected_candidates = lambda surface, selections: [
        stored(store, surface, [lane], (), ())[lane] for _, lane, keys in selections]
    store.recommendations.explain_mix = lambda tracks: None
    fit_reads = []

    def ranking_fits(keys, preset):
        fit_reads.append((tuple(keys), preset))
        profiles = store.musical_profiles.by_keys(keys)
        return {key: profile['vibes']['fits'][preset] for key, profile in profiles.items()}

    store.vibe_predictions = SimpleNamespace(ranking_fits=ranking_fits)
    _controlled_eligibility(monkeypatch, store, pools['library'], pools['fresh'])
    def unexpected(*args, **kwargs):
        pytest.fail('A control must only assemble prepared opportunities')
    for name in ('for_you', 'explore_for_you', 'comfort_listening'):
        monkeypatch.setattr(surfaces, name, unexpected)
    monkeypatch.setattr(store.rec_query, 'track_audio_features', unexpected)
    monkeypatch.setattr(store.rec_query, 'library_keys', unexpected)
    monkeypatch.setattr(musical_profiles, 'resolve', unexpected)
    parameters = {'include_genres': ['techno'], 'avoid_genres': ['metal'], 'lane': 'wheelhouse', 'epoch': 0}
    groups = [fresh_pool.pick(store, 1000, ['techno'], ['metal']),
              library_pool.pick(store, 1000, parameters)]
    service = home_cards.HomeCards(store, SimpleNamespace(latest=lambda *_: None), logging.getLogger(__name__),
                                   genre_options=[])
    groups += [service.built_library(parameters, 1000, [])['tracks'],
               service.built_fresh(parameters, 1000)['tracks']]
    assert any(preset == 'relax' and 'fresh-0' in keys and 'fresh-40' in keys for keys, preset in fit_reads)
    for tracks in groups:
        assert len(tracks) == 12
        assert all(genre_map.family(track['genre']) == 'techno' for track in tracks)
        assert all(int(track['key'].split('-')[-1]) >= 40 for track in tracks)
        assert all(musical_character.intensity(track) < .5 for track in tracks), [
            (track['key'], musical_character.intensity(track)) for track in tracks]




def _controlled_eligibility(monkeypatch, store, library, fresh):
    owned = {item['key']: item for item in library}
    discoveries = {item['key']: item for item in fresh}
    metadata = {item['video_id']: item for item in [*library, *fresh]}
    axes = store.genres.feature_axes(item.get('genre') for item in metadata.values())
    # Eligibility/retraction integration remains real in the independent
    # worker-selection test below and test_growth_readiness.
    monkeypatch.setattr(vibe_pools, 'eligibility_inputs', lambda *args, **kwargs:
                        (set(), owned, discoveries, metadata, {}, 3600, set(), axes))


def test_selected_genre_has_reserved_candidates_beyond_the_global_vibe_head(store, controlled_profiles, monkeypatch):
    items = []
    for i in range(vibe_pools.POOL_LIMIT + 24):
        key = f'genre-reserve-{i}'
        genre = 'Techno' if i < vibe_pools.POOL_LIMIT else 'Jazz'
        controlled_profiles(key, .04 if genre == 'Techno' else .2)
        items.append({'key': key, 'video_id': key, 'title': key, 'artist': f'Artist {i}', 'genre': genre})
    bundles = {'all': {'fresh': items}}
    from tests import vibe_ranking_support
    vibe_ranking_support.prepare(store, bundles, 1000)
    seed_publication_subjects(store, items, discoveries=[item['key'] for item in items])
    publish_bundles(store, bundles)
    _controlled_eligibility(monkeypatch, store, [], items)
    head = vibe_pools.candidates(store, 'relax', 'fresh')
    assert len(head) == vibe_pools.POOL_LIMIT
    assert all(t['genre'] == 'Techno' for t in head)
    focused = vibe_pools.pick(store, 1000, 'relax', 'fresh', include_genres=['jazz'])
    other = vibe_pools.pick(store, 1000, 'relax', 'fresh', avoid_genres=['techno'])
    assert len(focused) == len(other) == 12
    assert all(t['genre'] == 'Jazz' for t in focused + other)
    # A thin or exhausted explicit choice must not silently expand to other genres.
    assert vibe_pools.pick(store, 1000, 'relax', 'fresh', include_genres=['metal']) == []


def test_unknown_intensity_stays_neutral_and_weaker_than_a_known_endpoint_fit():
    from yt_playlist.rec import radio_intensity
    unknown = {'key': 'unknown'}
    gentle = measured_track('gentle', energize=.1, release=.1)
    intense = measured_track('intense', release=.9)
    assert radio_intensity.narrow([unknown, gentle, intense], radio_intensity.preference(0, 0)) == [gentle]
    assert radio_intensity.narrow([unknown, gentle, intense], radio_intensity.preference(1, 0)) == [intense]
    assert radio_intensity.narrow([unknown, gentle, intense], None) == [unknown, gentle, intense]
    assert musical_character.provenance(unknown)['intensity'] is None


def test_review_missing_evidence_and_known_endpoint_choices_use_current_preference():
    from yt_playlist.rec import radio_intensity

    unknown = {'key': 'unknown'}
    gentle = measured_track('gentle', energize=.1, release=.1)
    intense = measured_track('intense', release=.9)
    choices = [unknown, gentle, intense]
    assert radio_intensity.narrow(choices, radio_intensity.preference(0, 0)) == [gentle]
    assert radio_intensity.narrow(choices, radio_intensity.preference(1, 0)) == [intense]
    assert radio_intensity.narrow(choices, None) == choices
    assert musical_character.provenance(unknown)['intensity'] is None


def test_worker_selection_preserves_current_explicit_exclusions(store, opportunities):
    pool = vibe_pools.candidates(store, 'relax', 'wheelhouse')
    first, second, third = pool[:3]
    seed_dislike(store, first['key'], 2000, 1000)
    store.rec_model.set_weight(f"genre:{genre_map.family('Metal')}", 0, lo=0, now=1000)
    tid = store.tracks.track_ids_for_videos([second['video_id']])[second['video_id']]
    with store.conn:
        catalog.choose_field(store.conn, tid, 'duration_s', 100_000)
    tid = store.tracks.track_ids_for_videos([third['video_id']])[third['video_id']]
    store.tracks.set_track_genre(tid, 'Classical')
    # A newly assembled cross-genre vibe can use a corrected genre. It becomes
    # ineligible when an explicit restriction excludes its *current* genre.
    remaining = vibe_pools.pick(store, 1000, 'relax', 'wheelhouse', avoid_genres=['classical'])
    assert len(remaining) == 12
    assert not {first['key'], second['key'], third['key']} & {track['key'] for track in remaining}
    assert all(track['genre'] != 'Metal' for track in remaining)


def measured_track(key, *, taste=0, **scores):
    return {'key': key, 'score': taste, 'musical': musical_character.compact(measured_profile(scores))}


@pytest.mark.parametrize('preset,neighbor', [
    ('relax', 'concentrate'),
    ('concentrate', 'relax'),
    ('cruise', 'relax'),
    ('energize', 'uplift'),
    ('uplift', 'energize'),
    ('release', 'energize'),
])
def test_neighboring_presets_use_their_own_specialist_scores(preset, neighbor):
    preferred = measured_track('preferred', **{preset: .8, neighbor: .2})
    other = measured_track('other', **{preset: .2, neighbor: .8})
    assert home_vibe.affinity(preferred, preset) > home_vibe.affinity(other, preset)
    assert home_vibe.affinity(preferred, neighbor) < home_vibe.affinity(other, neighbor)


def test_taste_breaks_equal_vibe_scores_and_preserves_small_score_differences():
    weak = measured_track('weak', taste=100, relax=.2)
    low = measured_track('low', taste=-2, relax=.9)
    high = measured_track('high', taste=2, relax=.89)
    tied = measured_track('tied', taste=2, relax=.9)
    assert sorted([weak, low, high, tied], key=lambda item: home_vibe.order_key(item, 'relax')) == [
        tied, low, high, weak]
    assert home_vibe.taste_score(high) == home_vibe.taste_score({**high, 'key': 'in-another-pool'})
    assert home_vibe.taste_score({'key': 'unknown'}) == .5


def test_clicked_library_fallback_prepares_the_shared_pools(store, monkeypatch):
    store.settings.set_setting(home_vibe.SETTING, 'release')
    calls = []
    from yt_playlist.composition import mode_composition
    monkeypatch.setattr(mode_composition, 'scheduled', lambda owner, now: calls.append((owner, now)))
    with home_vibe.access_policy(lambda owner, now: True):
        pool_composition.prepare_library(store, 1000, {'lane': 'explore', 'include_genres': ['jazz'], 'avoid_genres': []})
    assert calls == [(store, 1000)]


@pytest.fixture
def preference_store(tmp_path, monkeypatch):
    # Preference serving consumes completed cards. Genre import and snapshot
    # conflict detection have independent owners; retain real settings/files.
    with bounded_consumer_schema((('house', 'House'),), snapshot_guards=False) as schema:
        with _file_consumer_store(tmp_path, schema, snapshot_guards=False) as database:
            with reuse_reporting_reader(database, monkeypatch):
                yield database




def test_radio_midpoint_is_neutral_and_saved_session_preserves_profile_stamps(radio_profile_store):
    from yt_playlist.rec import radio_tuning
    from yt_playlist.rec.radio_candidates import RadioCandidates
    from yt_playlist.web import radio_persistence
    from yt_playlist.web.radio_state import Phase, Session
    from yt_playlist.rec.radio_directions import RadioDirections
    store = radio_profile_store
    c = RadioCandidates(store, 1000, radio_tuning.DEFAULTS)
    track = c._load('local')[0]
    genres = SimpleNamespace(breadth=.5, bonus=lambda _: 0)
    low, high = measured_track('low', energize=0), measured_track('high', energize=1)
    assert c._score({**track, 'musical': low['musical']}, [], None, {}, genres) == c._score(
        {**track, 'musical': high['musical']}, [], None, {}, genres)
    s = Session(c, 'On Air', phase=Phase.PLAYING, local_id=7, tracks=[track],
                position=0, furthest=0, heard=[track])
    s.directions = RadioDirections(c, track)
    s.directions.update([track], [], 0)
    state = json.loads(radio_persistence.encode(s))
    before = deepcopy(state)
    newer = RadioCandidates(store, 1001, radio_tuning.DEFAULTS, now_source=c)
    restored = radio_persistence.restore(state, newer)
    assert restored.tracks == before['tracks']
    assert restored.directions.slots == before['directions']['slots']
    assert restored.tracks[0]['musical']['version'] == musical_character.VERSION
    assert restored.position == 0 and restored.local_id == 7
