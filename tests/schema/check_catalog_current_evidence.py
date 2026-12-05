"""Observe named catalog outcomes without grooming or repairing the snapshot."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.repos import recording_relationships
from yt_playlist.repos.catalog_query import enrichment_recordings_sql


PAIRS = (
    ("Nea Skioni", 558, 6783),
    ("Rust", 559, 596),
    ("Borders", 3891, 5613),
    ("Borders unmixed", 3891, 6678),
    ("The Sky Was Pink", 263, 1953),
    ("Zombie", 804, 2990),
    ("Mammatus", 6774, 6869),
    ("Mundu Fires", 573, 2611),
    ("Trip", 3911, 5537),
    ("Check What Time It Is", 6773, 6868),
    ("Construct 1621", 6801, 6888),
    ("There Can Only Be One", 6814, 6895),
    ("Crystal Castle", 3887, 6675),
    ("Look At Me", 3910, 6690),
    ("Recollection", 6717, 6831),
    ("I", 6817, 6897),
    ("Fernwake", 6284, 16191),
    ("Surge State", 6294, 16201),
    ("When I Need You", 6292, 16202),
    ("Smoke Signals (Afterglow)", 6290, 16204),
)
EXPLICIT_SOURCES = (672, 673, 703, 5862, 5863, 5864)


def test_current_named_catalog_evidence_without_worker_changes():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip("Requires a managed actual-library snapshot")
    before = path.stat()
    recording_ids = sorted({value for _, first, second in PAIRS for value in (first, second)} | {13265})
    marks = ",".join("?" for _ in recording_ids)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        records = [dict(row) for row in conn.execute(
            f"SELECT id,identity_key,title,artist,redirect_recording_id FROM recordings WHERE id IN ({marks})",
            recording_ids,
        )]
        assert {row["id"] for row in records} == set(recording_ids)
        policy = recording_relationships.policy(conn)
        memberships = policy["confirmed_memberships"]
        scope = {row["recording_id"]: dict(row) for row in conn.execute(enrichment_recordings_sql())}
        for row in records:
            row["scope"] = scope.get(row["id"])
            row["served_version_groups"] = memberships.get(row["identity_key"], [])
        by_id = {row["id"]: row for row in records}
        pairs = [
            {"name": name, "recordings": [first, second],
             "shared_served_groups": sorted(set(by_id[first]["served_version_groups"])
                                             & set(by_id[second]["served_version_groups"]))}
            for name, first, second in PAIRS
        ]
        sources = [dict(row) for row in conn.execute(f"""
            SELECT id,recording_id,source_type,video_id,orig_title,orig_artist,album,
                   album_browse_id,artist_browse_id,video_type,effective_available,
                   mix_context,metadata_corrected_fields
            FROM track_sources WHERE recording_id IN ({marks})
               OR id IN (672,673,703,5862,5863,5864) ORDER BY recording_id,id
        """, recording_ids)]
        assert set(EXPLICIT_SOURCES) <= {row["id"] for row in sources}
        heads = [dict(row) for row in conn.execute(f"""
            SELECT l.* FROM recording_relationships l
            WHERE l.recording_id IN ({marks}) AND {recording_relationships.CURRENT}
            ORDER BY l.recording_id,l.id
        """, recording_ids)]
        for row in heads:
            row["evidence"] = json.loads(row["evidence"])
        artists = [dict(row) for row in conn.execute(f"""
            SELECT DISTINCT a.id,a.name,a.provisional,a.contextual_credit,a.redirect_artist_id,
                   a.redirect_source,a.redirect_created_at
            FROM artists a WHERE a.id IN (
                SELECT c.artist_id FROM entry_artists c JOIN track_sources s ON s.id=c.entry_id
                WHERE s.recording_id IN ({marks})
            ) OR a.id IN (2676,3005) ORDER BY a.id
        """, recording_ids)]
        credits = [dict(row) for row in conn.execute(f"""
            SELECT s.id AS source_id,c.position,c.credit,c.source,a.id AS artist_id,
                   a.redirect_artist_id,p.provider,p.provider_id
            FROM track_sources s JOIN entry_artists c ON c.entry_id=s.id
            JOIN artists a ON a.id=c.artist_id
            LEFT JOIN artist_provider_ids p ON p.artist_id=COALESCE(a.redirect_artist_id,a.id)
            WHERE s.recording_id IN ({marks})
            ORDER BY s.id,c.position,p.provider,p.provider_id
        """, recording_ids)]
        settings = dict(conn.execute("""
            SELECT key,value FROM settings
            WHERE key LIKE 'catalog_%' ORDER BY key
        """))
        evidence.update(
            observed_at=datetime.now(timezone.utc).isoformat(),
            access="read-only transaction; no Store, schema initialization, worker or provider call",
            reader="recording_relationships.policy; catalog_query.enrichment_recordings_sql",
            records=records, pairs=pairs, sources=sources, current_relationships=heads,
            artists=artists, performing_credits_and_provider_ids=credits,
            saved_catalog_settings=settings,
        )
        conn.rollback()
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    evidence["database_size_and_mtime_unchanged"] = True
    report_file("current-named-catalog-evidence.json").write_text(json.dumps(evidence, indent=2))
