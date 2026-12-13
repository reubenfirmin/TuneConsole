"""Rehearse the three evidence cutovers and complete writers on a private library."""
from contextlib import closing
import hashlib
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.core.migrations import remove_vibe_evidence_triggers, remove_vibe_link_triggers, remove_album_evidence_triggers
from yt_playlist.core.vibe_publication import PreparedVibes
from yt_playlist.providers.base import MetadataObservation
from yt_playlist.rec import musical_profiles, vibe_heuristic
from yt_playlist.repos import album_tracklists, local_sources, metadata_native, vibe_model_queries


def _library_evidence_fingerprint(conn, table):
    digest, count = hashlib.sha256(), 0
    for row in conn.execute(f'SELECT * FROM {table} ORDER BY 1,2'):
        digest.update(repr(tuple(row)).encode()+b'\n')
        count += 1
    return count, digest.hexdigest()


def _library_evidence_revision(store):
    return int(store.vibe_predictions.joint_revision())


def _library_evidence_publication(conn, rid, count=128):
    first = conn.execute('SELECT coalesce(max(id),0)+1 FROM measurements').fetchone()[0]
    plan = PreparedVibes([], [], [], [], [], set())
    plan.measurements = [(first+i, rid, 'relax', .7, 1., 'audio_measurement', f'2249-evidence-{first+i}', 20.)
                         for i in range(count)]
    plan.publications = [(rid, 'relax', .7, 1., 'audio_measurement', first+i, None, None, None, None)
                         for i in range(count)]
    return plan


def test_actual_evidence_cutovers_warm_cache_and_complete_writer_costs(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    with closing(store.conn) as conn:
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:313])
            store.init_schema()
        tables = ('measurements', 'predictions', 'recording_vibes', 'rec_vibe_pending', 'rec_musical_sources',
                  'rec_musical_links', 'albums', 'album_tracklists', 'album_track_occurrences',
                  'album_occurrence_sources', 'album_item_observations', 'recordings', 'track_sources', 'settings')
        before = {table: _library_evidence_fingerprint(conn, table) for table in tables}
        cutovers = []
        for version, upgrade, counts in (
                (314, remove_vibe_evidence_triggers, (283, 277)),
                (315, remove_vibe_link_triggers, (277, 274)),
                (316, remove_album_evidence_triggers, (274, 264))):
            triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
            history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
            with monkeypatch.context() as stage:
                stage.setattr(regular, 'CHANGES', regular.CHANGES[:version])
                migrate(conn)
                store.init_schema()
            remaining = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
            assert triggers-remaining == set(upgrade.NAMES)
            assert (len(triggers), len(remaining)) == counts
            assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:-1] == history
            assert {table: _library_evidence_fingerprint(conn, table) for table in tables} == before
            cutovers.append(dict(version=version, before=len(triggers), after=len(remaining)))
        with monkeypatch.context() as c316:
            c316.setattr(regular, 'CHANGES', regular.CHANGES[:316])
            store.init_schema()
            assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 264
        report['cutovers'], report['preserved'] = cutovers, before
        store.init_schema()

        costs = {}
        selected = None
        for kind, upgrade, expected in (('scores', remove_vibe_evidence_triggers, 128),
                                       ('links', remove_vibe_link_triggers, 16),
                                       ('albums', remove_album_evidence_triggers, 257)):
            costs[kind] = {}
            for implicit in (True, False):
                name = 'implicit' if implicit else 'explicit'
                video = f'2249-evidence-{kind}-{name}'
                entry = store.tracks.upsert_track(video, video, '2249 evidence artist')
                rid = store.tracks.recording_for_source(video)
                artist = store.artists.track_credits(entry)[0]['artist_id']
                plan = _library_evidence_publication(conn, rid)
                provider = f'2249-evidence-native-{name}'
                observations = [MetadataObservation('tags', [{'name': 'Ambient'}], 'artist', f'entity-{i}', 'reported')
                                for i in range(16)]
                if implicit:
                    with conn.atomic():
                        for sql in upgrade.predecessor(()):
                            conn.execute(sql.replace(' OR NEW.artist_key IS NOT OLD.artist_key', ''))
                cold = vibe_heuristic.evidence_indexes(store, ['relax'], {artist})['relax'] if kind == 'scores' else None
                prior, writes, steps = _library_evidence_revision(store), conn.total_changes, 0
                def progress():
                    nonlocal steps
                    steps += 100
                    return 0
                conn.set_progress_handler(progress, 100)
                started = time.perf_counter()
                try:
                    with monkeypatch.context() as trial:
                        if implicit:
                            trial.setattr(vibe_model_queries, 'evidence_changed', lambda _conn: None)
                        if kind == 'scores':
                            store.vibe_predictions.repository.publish_prepared(plan)
                            if not implicit:
                                selected = rid, entry, plan
                        elif kind == 'links':
                            with conn.atomic():
                                metadata_native.record(conn, entry, provider, observations,
                                                       run_id='trial', now=10, recording_id=rid)
                        else:
                            store.collection.cache_album_tracklist(video, video, '2249 evidence artist', None,
                                                                  [], entries=[{'entry_id': entry}]*128)
                    costs[kind][name] = dict(seconds=time.perf_counter()-started,
                        changed_rows=conn.total_changes-writes, vm_steps_rounded=steps,
                        revision_updates=_library_evidence_revision(store)-prior)
                    if implicit:
                        # The complete album controller also reconciles existing
                        # local observations; its old timestamp hooks fire too.
                        assert costs[kind][name]['revision_updates'] >= expected
                    else:
                        assert costs[kind][name]['revision_updates'] == 1
                finally:
                    conn.set_progress_handler(None, 0)
                    if implicit:
                        with conn.atomic():
                            for trigger in upgrade.NAMES:
                                conn.execute(f'DROP TRIGGER "{trigger}"')
                if kind == 'scores' and not implicit:
                    warm = vibe_heuristic.evidence_indexes(store, ['relax'], {artist})['relax']
                    assert warm is not cold and warm.by_artist[artist][rid]['measurement'] == plan.measurements[-1][0]
                elif kind == 'links':
                    assert conn.execute('SELECT count(*) FROM rec_musical_links WHERE recording_id=?', (rid,)).fetchone()[0] == 16
                elif kind == 'albums':
                    assert len(store.charts.album_tracks_detail(video)) == 128
        report['complete_writer_costs'] = costs

        rid, entry, plan = selected
        before_revision = _library_evidence_revision(store)
        store.vibe_predictions.repository.publish_prepared(PreparedVibes([], [], [], plan.publications[-1:], [], set()))
        assert _library_evidence_revision(store) == before_revision
        cold = vibe_heuristic.evidence_indexes(store, ['relax'], {artist})['relax']
        store.collection.cache_album_tracklist('2249-evidence-selected-album', 'Selected album', '2249 evidence artist',
                                              None, [], entries=[{'entry_id': entry}])
        aid = store.collection.album_id('2249-evidence-selected-album')
        warm = vibe_heuristic.evidence_indexes(store, ['relax'], {artist})['relax']
        assert warm is not cold and warm.by_artist[artist][rid]['album'] == str(aid)
        with conn.atomic():
            outside = conn.execute("INSERT INTO recordings(identity_key,title,artist) VALUES "
                "('2249-evidence-outside','Outside scope','2249 evidence artist')").lastrowid
        store.vibe_predictions.repository.publish_prepared(_library_evidence_publication(conn, outside, 1))
        assert outside not in vibe_heuristic.evidence_indexes(store, ['relax'], {artist})['relax'].by_artist[artist]

        prior = _library_evidence_revision(store)
        with conn.atomic():
            local_sources.publish_albums(conn, local_sources.load(conn, time.time()), time.time()+100)
        assert _library_evidence_revision(store) == prior

        key = json.dumps(['2249-evidence-native-explicit', 'artist', 'entity-0'], separators=(',', ':'))
        for page in range(2):
            source, pending, ids = store.musical_profiles.source_input(key, limit=1)
            profile = musical_profiles.source_profile(source)
            prior = _library_evidence_revision(store)
            store.musical_profiles.publish_source(key, pending, ids, musical_profiles.canonical(profile),
                musical_profiles.VERSION, musical_profiles.digest(profile), 30+page, limit=1)
            assert _library_evidence_revision(store) == prior+int(page == 0)

        fingerprints = {table: _library_evidence_fingerprint(conn, table) for table in tables}
        def abort(connection):
            connection.execute('UPDATE rec_vibe_pending SET evidence_revision=evidence_revision+1 WHERE position=0')
            raise RuntimeError('evidence notification rollback')
        with monkeypatch.context() as failure:
            failure.setattr(vibe_model_queries, 'evidence_changed', abort)
            with pytest.raises(RuntimeError, match='notification rollback'):
                store.vibe_predictions.repository.publish_prepared(_library_evidence_publication(conn, rid, 2))
            with pytest.raises(RuntimeError, match='notification rollback'):
                with conn.atomic():
                    album_tracklists.associate(conn, aid, entry, 'rollback-fixture')
        assert {table: _library_evidence_fingerprint(conn, table) for table in tables} == fingerprints
        report['warm_cache_scope_noop_profile_pages_and_rollback'] = True
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report['restart_and_foreign_keys'] = True
        report_file('vibe-evidence-repository-updates-actual.json').write_text(json.dumps(report, indent=2)+'\n')
        print(json.dumps(report, sort_keys=True))
