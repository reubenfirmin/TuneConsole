"""Check release mix labels through the normal groomer in an isolated library."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.library import track_detail
from yt_playlist.repos import catalog_grooming, worker_settings


def test_explicit_album_mix_labels_survive_groomer_restart():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        albums = [dict(row) for row in store.conn.execute('''
            SELECT album,COUNT(*) AS sources FROM track_sources
            WHERE source_type='youtube' AND lower(album) LIKE '%mix%'
            GROUP BY album ORDER BY album
        ''')]
        for album in albums:
            album['classification'] = catalog_grooming._mix_context({'orig_title': '', 'album': album['album']})

        def named_sources(conn):
            return [dict(row) for row in conn.execute('''
                SELECT id,recording_id,video_id,orig_title,album,mix_context,
                       metadata_corrected_fields FROM track_sources
                WHERE id IN (672,673,703,5862,5863,5864)
                   OR recording_id IN (3887,3910,6675,6690) ORDER BY id
            ''')]

        before = named_sources(store.conn)
        assert {source['id'] for source in before} >= {672, 673, 703, 5862, 5863, 5864}
        assert {source['recording_id'] for source in before} >= {3887, 3910, 6675, 6690}
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
        batches = 0
        while batches < 150:
            store.tracks.groom_catalog_batch(10**12)
            batches += 1
            if not store.tracks.catalog_groom_due(10**12):
                break
        else:
            pytest.fail('Bounded catalog sweep did not finish')
        after = named_sources(store.conn)
        with closing(Store(path).conn) as restarted:
            assert named_sources(restarted) == after
            assert not catalog_grooming.due(restarted, 10**12)
        def identities(rows):
            return [(row['id'], row['recording_id'], row['video_id']) for row in rows]

        assert identities(before) == identities(after)
        served = []
        for source in after:
            track = store.tracks.track_detail(source['video_id'])
            relationships = store.tracks.recording_relationships(source['video_id'])
            variants = track_detail.variants(store, track, relationships)
            row = next(row for row in variants if row['id'] == source['id'])
            assert row['recording_id'] == track['recording_id']
            assert row['variation'] == source['mix_context'].capitalize()
            served.append({'source_id': source['id'], 'recording_id': row['recording_id'],
                           'variation': row['variation'], 'title': row['title']})
        report_file('album-mix-labels.json').write_text(json.dumps({
            'albums': albums, 'before': before, 'after': after, 'batches': batches,
            'restart_persisted': True, 'served_variants': served}, indent=2))
        original = {source['recording_id']: source['mix_context'] for source in after
                    if source['recording_id'] in (3887, 3910, 6675, 6690)}
        assert original == {
            3887: 'mixed', 3910: 'mixed', 6675: 'unmixed', 6690: 'unmixed'}
        assert all(source['mix_context'] == 'mixed' for source in after
                   if source['id'] in (672, 673, 703, 5862, 5863, 5864))
