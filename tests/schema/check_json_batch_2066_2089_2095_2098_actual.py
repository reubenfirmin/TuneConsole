"""Verify #2066, #2089, #2095, and #2098 relational/file cutovers on an isolated actual-library snapshot."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.core import metadata_file_contract as contract
from yt_playlist.core.migrations import (
    discovery_exposure_cutover,
    file_receipt_and_publication_cutover,
    migrate,
    regular,
    taste_group_and_graduation_cutover,
)
from yt_playlist.rec import choice_evidence
from yt_playlist.repos import (
    discovery_checkpoints,
    discovery_provenance,
    discovery_sources,
    evidence_file_writes,
    evidence_maintenance,
    home_offers,
    home_outputs,
    listening_outputs,
    live_group_queries,
    recommendation_reports,
    recording_library,
    taste_axes,
)
from yt_playlist.repos.state_document_files import HOME, PREPARATION


def test_actual_library_cutovers_2066_2089_2095_2098_and_post_upgrade_workflows(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')

    b_2089 = next(i for i, c in enumerate(regular.CHANGES) if c.name == discovery_exposure_cutover.NAME)
    b_2095 = next(i for i, c in enumerate(regular.CHANGES) if c.name == taste_group_and_graduation_cutover.NAME)
    b_2098 = next(i for i, c in enumerate(regular.CHANGES) if c.name == file_receipt_and_publication_cutover.NAME)

    store = Store(path)
    with closing(store.conn) as conn:
        # ------------------------------------------------------------------
        # Stage 1: Advance to pre-#2089 boundary and capture discovery state
        # ------------------------------------------------------------------
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:b_2089])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))

        pre_disc_totals = {}
        pre_disc_samples = {}
        for kind, table in (('track', 'recordings'), ('artist', 'artists'), ('album', 'albums')):
            total_entries = conn.execute(
                f"SELECT COALESCE(SUM((SELECT count(*) FROM json_each({table}.discovery_views))), 0) "
                f"FROM {table} WHERE discovery_views<>'{{}}'"
            ).fetchone()[0]
            pre_disc_totals[kind] = total_entries
            pre_disc_samples[kind] = {
                sid: {str(k): float(v) for k, v in json.loads(raw).items()}
                for sid, raw in conn.execute(
                    f"SELECT id,discovery_views FROM {table} WHERE discovery_views<>'{{}}' ORDER BY id LIMIT 100"
                )
            }

        pre_origin_fetches = {}
        for oid, raw in conn.execute(
            "SELECT id,fetch_sources FROM discovery_origins WHERE fetch_sources<>'[]' ORDER BY id"
        ):
            pairs = set()
            for token in json.loads(raw):
                skind, sident = discovery_sources.source_identity(token)
                if skind and sident:
                    pairs.add((skind, sident))
            if pairs:
                pre_origin_fetches[oid] = pairs
        pre_total_fetch_pairs = sum(len(v) for v in pre_origin_fetches.values())

        # ------------------------------------------------------------------
        # Stage 2: Advance to pre-#2095 boundary and capture groups & axes
        # ------------------------------------------------------------------
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:b_2095])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))

        pre_grad_total = conn.execute(
            "SELECT COALESCE(SUM(json_array_length(graduation_history)), 0) "
            "FROM taste_axes WHERE graduation_history<>'[]'"
        ).fetchone()[0]
        pre_grad_samples = {
            aid: [
                (
                    int(entry['id']),
                    str(entry['source']),
                    float(entry['score']),
                    float(entry['factor']),
                    float(entry['new_weight']),
                    float(entry['created_at']),
                )
                for entry in json.loads(raw)
            ]
            for aid, raw in conn.execute(
                "SELECT id,graduation_history FROM taste_axes WHERE graduation_history<>'[]' ORDER BY id LIMIT 100"
            )
        }
        pre_group_defs = {
            gid: json.loads(raw)
            for gid, raw in conn.execute(
                'SELECT id,current_definition FROM taste_groups WHERE current_definition IS NOT NULL ORDER BY id'
            )
        }

        # ------------------------------------------------------------------
        # Stage 3: Advance to pre-#2098 boundary and capture receipts & manifests
        # ------------------------------------------------------------------
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:b_2098])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))

        pre_kind_counts = dict(
            conn.execute('SELECT kind,count(*) FROM collection_file_writes WHERE id>0 GROUP BY kind').fetchall()
        )
        pre_total_receipts = sum(pre_kind_counts.values())
        row0 = conn.execute(
            'SELECT ownership_revision,evidence_maintenance FROM collection_file_writes WHERE id=0'
        ).fetchone()
        pre_row0_rev = row0[0]
        pre_maint_raw = json.loads(row0[1]) if row0 and row0[1] else {}
        pre_maint = {
            'pending': int(bool(pre_maint_raw.get('pending', 0)))
            if isinstance(pre_maint_raw.get('pending', 0), bool)
            else int(pre_maint_raw.get('pending', 0)),
            'phase': pre_maint_raw.get('phase', 'inventory'),
            'checkpoint_after': pre_maint_raw.get('checkpoint_after', ''),
        }

        pre_meta_samples = []
        for subkind in ('alternatives', 'native', 'choices', 'conflicts', 'history'):
            for oid_raw, faddr, digest, bsize in conn.execute(
                "SELECT owner_id,file_address,content_digest,byte_size FROM collection_file_writes "
                "WHERE id>0 AND kind='runtime-metadata' AND selected=1 AND owner_id->>0=? "
                'ORDER BY id LIMIT 30',
                (subkind,),
            ):
                parsed = json.loads(oid_raw)
                owner_tuple = tuple(json.loads(parsed[1]))
                rev_str = parsed[2]
                pre_meta_samples.append((subkind, owner_tuple, rev_str, (faddr, digest, bsize)))

        pre_ev_samples = []
        for oid_raw, faddr, digest, bsize in conn.execute(
            "SELECT owner_id,file_address,content_digest,byte_size FROM collection_file_writes "
            "WHERE id>0 AND kind='listening-evidence' AND selected=1 ORDER BY id LIMIT 100"
        ):
            subkind, ev_key = json.loads(oid_raw)
            pre_ev_samples.append(((subkind, ev_key), (faddr, digest, bsize)))

        pre_manifests = {
            k: json.loads(v)
            for k, v in conn.execute('SELECT key,value FROM prepared_display_manifests ORDER BY key')
        }
        for k, v in conn.execute("SELECT key,value FROM settings WHERE key GLOB 'empty_listening_display:*'"):
            pre_manifests.setdefault('prepared_listening:' + k.removeprefix('empty_listening_display:'), json.loads(v))

        # ------------------------------------------------------------------
        # Stage 4: Full upgrade to current HEAD (C379)
        # ------------------------------------------------------------------
        store.init_schema()

        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 0
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

        # ---- Verify #2066 ----
        assert not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name IN ('taste_mode_offers','taste_modes','legacy_mode_payloads')"
        ).fetchone()
        assert not conn.execute(
            "SELECT 1 FROM settings WHERE key='taste_mode_high_water' OR key GLOB 'taste_mode_offers:*'"
        ).fetchone()
        prior_offer = home_offers.read(conn)
        next_epoch = ((prior_offer or {}).get('epoch') or 0) + 1
        with conn.atomic():
            home_offers.replace(conn, {'epoch': next_epoch, 'signatures': ['sig-z', 'sig-a']}, 1_750_000_000.0)
        assert home_offers.read(conn) == {'epoch': next_epoch, 'signatures': ['sig-a', 'sig-z']}
        assert HOME.read(conn, 'offer-window')['epoch'] == next_epoch
        choice_evidence.issue(
            store,
            'mixes',
            [{'id': 'opt-2066', 'label': 'Actual Offer Mix', 'genres': ['House']}],
            1_750_000_001.0,
            context={'at': 1_750_000_001.0},
            opportunity_id='opp-actual-2066',
        )
        choice_evidence.respond(store, 'opp-actual-2066', 'choice', 1_750_000_002.0, option_id='opt-2066')

        # ---- Verify #2089 ----
        for table in ('recordings', 'artists', 'albums'):
            assert 'discovery_views' not in {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
        assert 'fetch_sources' not in {r[1] for r in conn.execute('PRAGMA table_info(discovery_origins)')}
        for kind, expected_total in pre_disc_totals.items():
            actual_total = conn.execute(
                'SELECT count(*) FROM discovery_impressions WHERE kind=?', (kind,)
            ).fetchone()[0]
            assert actual_total == expected_total, (kind, actual_total, expected_total)
            for sid, expected_views in pre_disc_samples[kind].items():
                actual_views = dict(
                    conn.execute(
                        'SELECT view_id,shown_at FROM discovery_impressions WHERE kind=? AND subject_id=?',
                        (kind, sid),
                    ).fetchall()
                )
                assert actual_views == expected_views

        actual_fetch_pairs = conn.execute('SELECT count(*) FROM discovery_origin_fetches').fetchone()[0]
        assert actual_fetch_pairs == pre_total_fetch_pairs
        for oid, expected_pairs in list(pre_origin_fetches.items())[:100]:
            actual_pairs = set(
                conn.execute(
                    'SELECT source_kind,source_identifier FROM discovery_origin_fetches WHERE origin_id=?',
                    (oid,),
                ).fetchall()
            )
            assert actual_pairs == expected_pairs

        cand_track = conn.execute(
            'SELECT id,discovery_offered_count FROM recordings WHERE discovery_entry_id IS NOT NULL ORDER BY id LIMIT 1'
        ).fetchone()
        assert cand_track is not None
        cand_tid, before_offered = cand_track[0], cand_track[1]
        with conn.atomic():
            assert discovery_provenance.impression(conn, 'track', cand_tid, 'actual-2089-view', 1_750_000_010.0)
            assert not discovery_provenance.impression(conn, 'track', cand_tid, 'actual-2089-view', 1_750_000_020.0)
        after_offered = conn.execute(
            'SELECT discovery_offered_count FROM recordings WHERE id=?', (cand_tid,)
        ).fetchone()[0]
        assert after_offered == before_offered + 1
        store.discovery.remember_source_tokens(['genre:house'])
        assert 'genre:house' in discovery_checkpoints.fetched(conn, ['genre:house'])

        # ---- Verify #2095 ----
        assert 'graduation_history' not in {r[1] for r in conn.execute('PRAGMA table_info(taste_axes)')}
        assert 'current_definition' not in {r[1] for r in conn.execute('PRAGMA table_info(taste_groups)')}
        assert conn.execute(
            "SELECT type FROM sqlite_schema WHERE name='taste_axis_graduations'"
        ).fetchone()[0] == 'table'
        assert not conn.execute(
            "SELECT 1 FROM settings WHERE key='taste_axis_graduation_high_water'"
        ).fetchone()
        assert conn.execute('SELECT count(*) FROM taste_axis_graduations').fetchone()[0] == pre_grad_total
        for aid, expected_grads in pre_grad_samples.items():
            actual_grads = [
                tuple(row)
                for row in conn.execute(
                    'SELECT id,source,score,factor,new_weight,created_at '
                    'FROM taste_axis_graduations WHERE axis_id=? ORDER BY id',
                    (aid,),
                )
            ]
            assert actual_grads == expected_grads

        post_group_defs = live_group_queries._group_definitions(conn)
        assert set(post_group_defs) >= set(pre_group_defs)
        for gid, old_def in pre_group_defs.items():
            new_def = post_group_defs[gid]
            assert new_def.get('name') == old_def.get('name')
            assert bool(new_def.get('display')) == bool(old_def.get('display'))
            for extra_key in ('base', 'subtitle', 'naming_policy', 'traits', 'medians', 'genres', 'families', 'rep_keys'):
                if extra_key in old_def and old_def[extra_key] is not None:
                    assert new_def.get(extra_key) == old_def[extra_key], (gid, extra_key)

        # Shared Library scope check (recording_library.RECORDINGS_SQL): out-of-scope scored catalog recording
        sample_gid = next(iter(pre_group_defs))
        lib_count_before = conn.execute(
            f'SELECT count(*) FROM group_members m JOIN ({recording_library.RECORDINGS_SQL}) lib '
            'ON lib.recording_id=m.recording_id WHERE m.group_id=?',
            (sample_gid,),
        ).fetchone()[0]
        vibe_name = conn.execute('SELECT vibe FROM vibe_definitions LIMIT 1').fetchone()[0]
        with conn.atomic():
            out_rid = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,provisional,"
                'has_saved_source,has_eligible_listen,in_collection_album,is_discovery) '
                "VALUES ('out-of-scope-2095|artist','Out Of Scope','Artist',0,0,0,0,0)"
            ).lastrowid
            conn.execute(
                "INSERT INTO recording_vibes(recording_id,vibe,score,support,source) "
                "VALUES (?,?,0.85,1.0,'heuristic')",
                (out_rid, vibe_name),
            )
            conn.execute(
                'INSERT INTO group_members(recording_id,group_id) VALUES (?,?)',
                (out_rid, sample_gid),
            )
        lib_count_after = conn.execute(
            f'SELECT count(*) FROM group_members m JOIN ({recording_library.RECORDINGS_SQL}) lib '
            'ON lib.recording_id=m.recording_id WHERE m.group_id=?',
            (sample_gid,),
        ).fetchone()[0]
        assert lib_count_after == lib_count_before

        sample_axis = conn.execute('SELECT id FROM taste_axes ORDER BY id LIMIT 1').fetchone()[0]
        with conn.atomic():
            new_grad_ids = taste_axes.append_graduations(
                conn,
                [(sample_axis, 'actual_check_2095', 0.75, 1.05, 1.25, 1_750_000_030.0)],
            )
        assert len(new_grad_ids) == 1

        # ---- Verify #2098 ----
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='prepared_display_manifests'").fetchone()
        cfw_cols = {r[1] for r in conn.execute('PRAGMA table_xinfo(collection_file_writes)')}
        assert 'evidence_maintenance' not in cfw_cols
        assert 'display_manifest' not in cfw_cols
        assert not conn.execute(
            "SELECT 1 FROM settings WHERE key GLOB 'empty_listening_display:*' "
            "OR key IN ('home_display_files_id_high_water','listening_output_files_id_high_water',"
            "'prepared_home_id_high_water','prepared_listening_id_high_water','prepared_report_id_high_water')"
        ).fetchone()
        assert not conn.execute(
            "SELECT id,kind,owner_id FROM collection_file_writes "
            "WHERE id>0 AND substr(ltrim(owner_id),1,1) IN ('[','{') LIMIT 1"
        ).fetchone()

        post_kind_counts = dict(
            conn.execute('SELECT kind,count(*) FROM collection_file_writes WHERE id>0 GROUP BY kind').fetchall()
        )
        for kind_name, pre_count in pre_kind_counts.items():
            if kind_name in ('recommendation-preparation', 'home-prepared', 'listening-evidence'):
                assert post_kind_counts.get(kind_name, 0) >= pre_count
            else:
                assert post_kind_counts.get(kind_name, 0) == pre_count, (kind_name, post_kind_counts.get(kind_name), pre_count)
        assert pre_total_receipts > 100_000

        assert conn.execute('SELECT ownership_revision FROM collection_file_writes WHERE id=0').fetchone()[0] == pre_row0_rev
        assert evidence_maintenance.state(conn) == pre_maint

        for subkind, owner_tuple, rev_str, expected_ref in pre_meta_samples:
            mkey = contract.owner_key(subkind, owner_tuple)
            row = conn.execute(
                'SELECT file_address,content_digest,byte_size FROM collection_file_writes '
                "WHERE kind='runtime-metadata' AND selected=1 AND metadata_owner_key=? "
                'AND receipt_subkind=? AND owner_revision=?',
                (mkey, subkind, rev_str),
            ).fetchone()
            assert tuple(row) == expected_ref, (subkind, owner_tuple, rev_str)

        assert evidence_file_writes.references(conn, [k for k, _ in pre_ev_samples]) == dict(pre_ev_samples)

        for mkey, expected_doc in pre_manifests.items():
            assert PREPARATION.read(conn, mkey) == expected_doc
            if mkey.startswith('prepared_home:'):
                surface = mkey.removeprefix('prepared_home:')
                assert home_outputs.manifest(conn, surface) is not None
                assert home_outputs.encoded(conn, surface) is not None
            elif mkey == 'prepared_listening:current' and expected_doc.get('files'):
                assert listening_outputs.present(conn, 'listening_analytics') or listening_outputs.present(conn, 'listening_edition')
            elif mkey.startswith('prepared_report:'):
                surface = mkey.removeprefix('prepared_report:')
                assert recommendation_reports.manifest(conn, surface) is not None

        store.rec_proposals.put_proposals('home_revisit', {'rediscover_tracks': [{'id': 'actual-2098'}]}, 1_750_000_040.0)

    # ------------------------------------------------------------------
    # Stage 5: Reopen Store and confirm persistence across restart
    # ------------------------------------------------------------------
    reopened = Store(path)
    with closing(reopened.conn) as rconn:
        reopened.init_schema()
        assert home_offers.read(rconn) == {'epoch': next_epoch, 'signatures': ['sig-a', 'sig-z']}
        assert rconn.execute(
            "SELECT 1 FROM discovery_impressions WHERE kind='track' AND subject_id=? AND view_id='actual-2089-view'",
            (cand_tid,),
        ).fetchone()
        assert 'genre:house' in discovery_checkpoints.fetched(rconn, ['genre:house'])
        assert rconn.execute(
            'SELECT source FROM taste_axis_graduations WHERE id=?', (new_grad_ids[0],)
        ).fetchone()[0] == 'actual_check_2095'
        assert reopened.rec_proposals.get_proposals('home_revisit') == {'rediscover_tracks': [{'id': 'actual-2098'}]}
        assert not rconn.execute('PRAGMA foreign_key_check').fetchall()
