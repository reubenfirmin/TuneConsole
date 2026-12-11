"""#63: date cards use the actual library's release years, without listening history."""
from contextlib import ExitStack
import json
import uuid

import numpy as np
import pytest

from yt_playlist.composition import mode_composition
from yt_playlist.composition.store import Store
from yt_playlist.rec import candidate_refresh, group_home, mode_inputs, ppr, surfaces, vibe_pools, mode_selection as ms
from yt_playlist.util.matching import identity_key
from tests.group_support import publish_keyed
from tests.store_fixture_support import bounded_consumer_schema, initialize_consumer, mock_snapshot_coordinator


def _library(store, monkeypatch, years, *, modes=1):
    iid = store.accounts.upsert_account("main", None, True)
    rows, vectors, membership = [], [], {}
    first_recording = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM recordings').fetchone()[0]
    first_entry = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM track_sources').fetchone()[0]
    for mid in range(1, modes + 1):
        direction = np.eye(modes, dtype=np.float32)[mid - 1]
        for i, year in enumerate(years):
            title, artist = f"Release {mid} {i}", f"Artist {mid} {i}"
            key = identity_key(title, artist)
            offset = len(rows)
            rows.append((first_recording + offset, first_entry + offset, f"v{mid}_{i}",
                         title, artist, f"Album {mid} {i}", year, key, mid))
            vectors.append((key, direction.tobytes()))
            membership[key] = mid
    # These cases own catalog reads and date selection, not metadata ingestion,
    # provider evidence or explicit choice files. Seed existing playable inputs
    # in one transaction; all SQL constraints and the genre projection stay real.
    with store._lock, store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        store.conn.executemany('INSERT INTO recordings(id,identity_key,title,artist) VALUES (?,?,?,?)',
            [(rid, key, title, artist) for rid, _, _, title, artist, _, _, key, _ in rows])
        store.conn.executemany('INSERT INTO track_sources(id,video_id,recording_id,title,artist,'
            'orig_title,orig_artist,album,duration_s,mb_year,source_type) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            [(entry, video, rid, title, artist, title, artist, album, 200, year, 'youtube')
             for rid, entry, video, title, artist, album, year, _, _ in rows])
        store.conn.executemany("UPDATE track_sources SET library_origin='fixture',library_added_at=NULL WHERE id=? AND library_origin IS NULL",
            [(row[1],) for row in rows])
        store.conn.executemany("INSERT INTO recording_aliases VALUES (?,?,'fixture')",
            [(row[7], row[0]) for row in rows])
        genres = {name.casefold(): key for key, name in store.conn.execute('SELECT key,name FROM genre_catalog')}
        store.conn.executemany('UPDATE recordings SET genre_key=? WHERE id=?',
            [(genres['house' if mid == 1 else 'techno'], rid) for rid, *_, mid in rows])
    tracks = [row[1] for row in rows]
    pid = store.playlists.upsert_playlist(iid, "PL_library", "Library", len(tracks), "h", 0)
    store.playlists.set_playlist_tracks(pid, tracks)
    store.rec_model.replace_rec_content_vectors(vectors)
    membership = publish_keyed(store, [
        (genre, [row[7] for row in rows if row[8] == mid], character)
        for mid, (genre, character) in enumerate((('House', .1), ('Techno', .9))[:modes], 1)])
    # This date-card fixture needs more independently selectable groups than
    # Home lanes. Split each coherent source region into three current groups;
    # the ranked pool remains shared and contains the entire Library.
    with store.conn:
        for mid in range(1, modes + 1):
            base = membership[next(row[7] for row in rows if row[8] == mid)]
            source = store.conn.execute('SELECT current_definition FROM taste_groups WHERE external_key=?',
                                        (base,)).fetchone()[0]
            for part in (1, 2):
                definition = json.loads(source)
                definition['name'] = f"{definition['name']} {part + 1}"
                group = uuid.uuid4().hex
                created = store.conn.execute('INSERT INTO taste_groups(external_key,created_at,current_definition) '
                    'VALUES(?,?,?)', (group, 1, json.dumps(definition)))
                keys = [row[7] for row in rows if row[8] == mid and
                        int(row[3].split()[-1]) // 3 % 3 == part]
                store.conn.executemany('UPDATE group_members SET group_id=? WHERE recording_id='
                    '(SELECT id FROM recordings WHERE identity_key=?)',
                    [(created.lastrowid, key) for key in keys])
                membership.update((key, group) for key in keys)
    _temporal_fallback(monkeypatch)
    return membership


def _temporal_fallback(monkeypatch):
    # Date bands, publication and group assembly stay real. The independent
    # ranker supplies every Library recording in a stable order.
    def ranked(store, now, limit, *, listening):
        rows = store.conn.execute('SELECT video_id,title,artist,album,genre,mb_year '
                                  'FROM catalog_tracks ORDER BY id')
        tracks = [surfaces.ForYouItem(title, artist, album, video, None, 0,
            'Catalog ranking', key=identity_key(title, artist), genre=genre,
            year=int(year) if year and str(year).isdecimal() else None)
            for video, title, artist, album, genre, year in rows]
        assert len(tracks) <= limit
        return {'wheelhouse': tracks, 'explore': tracks, 'comfort': [], 'fresh': []}

    monkeypatch.setattr(mode_inputs, '_rank_pools', ranked)
    monkeypatch.setattr(ppr, 'build_transition', lambda *args, **kwargs: ppr.transition_from_baskets([]))
    monkeypatch.setattr(vibe_pools, 'prepare', lambda *args, **kwargs: None)
    # Date selection does not consume model/listening fingerprints. Keep real
    # files and publication references; their producers have independent owners.
    monkeypatch.setattr(candidate_refresh, 'prepared_settings', lambda *args, **kwargs:
                        {'rec_candidate_preferences': 'temporal-fixture'})


def _date_cards(store, epoch):
    return [card for card in group_home.assemble(store, 1000, epoch, group_home.inputs(store, 1000))
            if card['lane'] == 'temporal']


@pytest.fixture(scope='module')
def temporal_templates(_pristine_current_schema):
    from tests.prepared_fixture_support import prepared_template

    with ExitStack() as resources:
        templates = {}

        def template(years, *, prepared=True):
            # Track ordering matters to the full-page regression. Do not merge
            # alternating and blocked years merely because their counts match.
            key = (tuple(years), prepared)
            if key not in templates:
                def build(source):
                    with pytest.MonkeyPatch.context() as patch:
                        membership = _library(source, patch, key[0], modes=2)
                        payload = mode_composition.prepare_bundles(source, now=1000) if prepared else None
                    return membership, payload

                templates[key] = resources.enter_context(
                    prepared_template(_pristine_current_schema, build))
            return templates[key]

        yield template


@pytest.mark.parametrize("years", [(1970, 1995, 2020), (2021, 2023, 2025)])
def test_computed_bands_rotate_relative_to_library(temporal_store, monkeypatch, years):
    store = temporal_store
    membership = _library(store, monkeypatch, list(years) * 40, modes=2)
    payload = mode_composition.prepare_bundles(store, now=1000)
    cuts = payload["_meta"]["year_cuts"]
    assert years[0] <= cuts[0] < years[1] <= cuts[1] < years[2]
    with store.read_view() as reader:
        head = reader.recommendations.head("home")
        assert head["status"] == "published"
        framing = reader.recommendations.framing("home", generation=head["id"])
        assert framing["generation_id"] == head["id"]
        assert framing["presence"] & 2
        assert [framing["year_low"], framing["year_high"]] == cuts

    for epoch, (year, label) in enumerate(zip(years, ("Throwback", "Time Flies", "Recent Picks"))):
        cards = _date_cards(store, epoch)
        assert len(cards) == 1
        card = cards[0]
        assert card["lane"] == "temporal" and card["label"] == label
        assert len(card["tracks"]) == ms.PROTO_SIZE
        assert {track["year"] for track in card["tracks"]} == {year}
        assert {membership[track["key"]] for track in card["tracks"]} == {card["group_id"]}
        assert {track["serving_context"]["recommendation_generation_id"]
                for track in card["tracks"]} == {head["id"]}
    assert store.history.play_events_since(0) == []


@pytest.mark.parametrize("epoch,year", [(1, 1995), (2, 2020)])
def test_credible_date_bands_survive_a_bucket_full_of_older_tracks(temporal_store, monkeypatch, epoch, year):
    store = temporal_store
    membership = _library(store, monkeypatch, [1970] * 40 + [1995] * 40 + [2020] * 40, modes=2)
    mode_composition.prepare_bundles(store, now=1000)
    cards = _date_cards(store, epoch)
    assert len(cards) == 1, f"The full library has 40 releases per mode from {year}"
    assert {track["year"] for track in cards[0]["tracks"]} == {year}
    assert len(cards[0]["tracks"]) == ms.PROTO_SIZE
    assert {membership[track["key"]] for track in cards[0]["tracks"]} == {cards[0]["group_id"]}


@pytest.fixture(scope='module')
def temporal_schema():
    with bounded_consumer_schema(entries=(('house', 'House'), ('techno', 'Techno')),
                                 snapshot_guards=False) as schema:
        yield schema


@pytest.fixture
def temporal_store(tmp_path, temporal_schema, monkeypatch):
    store = Store(tmp_path / 'temporal.db')
    try:
        store.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(store, temporal_schema, snapshot_guards=False)
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        # Date allocation consumes an uncontended completed catalog. Keep real
        # ranking, typed publication and card reads below snapshot coordination.
        with mock_snapshot_coordinator(store, monkeypatch):
            yield store
    finally:
        store.conn.close()


@pytest.mark.parametrize("cap", [12, 40])
def test_each_date_band_keeps_candidates_past_newer_and_unknown_releases(temporal_store, monkeypatch, cap):
    store = temporal_store
    membership = _library(store, monkeypatch,
        [None] * 60 + [2020] * 60 + [1995] * 60 + [1970] * 60, modes=2)
    with store.read_view() as reader:
        assert reader.recommendations.head('home') is None
    from yt_playlist.rec import rec_params
    rec_params.set_param(store, 'modes_cand_per_mode', cap)
    payload = mode_composition.prepare_bundles(store, now=1000)

    # One shared pool keeps the complete catalog; date and current membership
    # are applied when Home assembles the card.
    assert len(set(membership.values())) == 6
    assert len(payload['all']['explore']) == 480
    assert 'temporal' not in payload['all']

    for epoch, year in enumerate((1970, 1995, 2020)):
        cards = _date_cards(store, epoch)
        assert len(cards) == 1
        card = cards[0]
        assert len(card['tracks']) == ms.PROTO_SIZE
        assert {track['year'] for track in card['tracks']} == {year}
        assert len({track['artist'] for track in card['tracks']}) >= 6
        assert {membership[track['key']] for track in card['tracks']} == {card['group_id']}
    assert store.history.play_events_since(0) == []



def test_missing_years_do_not_make_a_sparse_library_credible(temporal_store, monkeypatch):
    store = temporal_store
    _library(store, monkeypatch, [1990] * 29 + [None] * 50)
    payload = mode_composition.prepare_bundles(store, now=1000)
    assert len(payload["all"]["explore"]) == 79
    assert payload["_meta"]["year_cuts"] is None
    assert all(_date_cards(store, epoch) == [] for epoch in range(3))


def test_single_year_catalog_omits_empty_bands_and_unknown_dates(temporal_store, monkeypatch):
    store = temporal_store
    _library(store, monkeypatch, [2024] * 40 + [None] * 20)
    payload = mode_composition.prepare_bundles(store, now=1000)
    assert payload["_meta"]["year_cuts"] == [2024, 2024]
    cards = _date_cards(store, 0)
    assert len(cards) == 1 and len(cards[0]["tracks"]) == ms.PROTO_SIZE
    assert {track["year"] for track in cards[0]["tracks"]} == {2024}
    assert _date_cards(store, 1) == []
    assert _date_cards(store, 2) == []


def test_temporal_template_restores_private_catalog_vectors_payload_and_files(
        store, file_backed_store, temporal_templates):
    from tests.prepared_fixture_support import roots

    template = temporal_templates([1970, 1995, 2020] * 40)
    membership, payload = template.restore(store)
    other_membership, other_payload = template.restore(file_backed_store)
    assert len(membership) == len(other_membership) == 240
    assert len(set(membership.values())) == 6
    assert (membership, payload) == (other_membership, other_payload) == template.result
    assert template.source.conn.execute('PRAGMA query_only').fetchone()[0] == 1
    sql = 'SELECT id,video_id,title,artist,genre,mb_year FROM catalog_tracks ORDER BY id'
    expected = [tuple(row) for row in template.source.conn.execute(sql)]
    vectors = template.source.rec_model.get_rec_content_vectors()
    assert len(vectors) == 240
    for private in (store, file_backed_store):
        assert [tuple(row) for row in private.conn.execute(sql)] == expected
        assert private.rec_model.get_rec_content_vectors() == vectors
        assert private.history.play_events_since(0) == []

    first_roots, second_roots = roots(store.conn), roots(file_backed_store.conn)
    assert set(first_roots.values()).isdisjoint(second_roots.values())
    assert set(first_roots.values()).isdisjoint(template.files.values())
    assert set(second_roots.values()).isdisjoint(template.files.values())
    retained = []
    for name, root in template.files.items():
        for source in root.rglob('*'):
            if not source.is_file():
                continue
            first = first_roots[name] / source.relative_to(root)
            second = second_roots[name] / source.relative_to(root)
            original = source.read_bytes()
            assert first.read_bytes() == second.read_bytes() == original
            assert len({(path.stat().st_dev, path.stat().st_ino) for path in (source, first, second)}) == 3
            retained.append((source, first, second, original))
    assert retained
    membership.clear()
    payload['_meta']['year_cuts'][0] = -1
    store.tracks.set_track_title(expected[0][0], 'Private temporal catalog mutation')
    assert [tuple(row) for row in store.conn.execute(sql)] != expected
    store.rec_model.replace_rec_content_vectors([(key, bytes(len(blob))) for key, blob in vectors])
    assert store.rec_model.get_rec_content_vectors() != vectors
    retained[0][1].write_bytes(b'private temporal file mutation')
    assert (other_membership, other_payload) == template.result
    for unchanged in (file_backed_store, template.source):
        assert [tuple(row) for row in unchanged.conn.execute(sql)] == expected
        assert unchanged.rec_model.get_rec_content_vectors() == vectors
    for source, _first, second, original in retained:
        assert source.read_bytes() == second.read_bytes() == original
