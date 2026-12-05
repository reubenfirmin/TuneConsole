"""Finish catalog work as metadata arrives, then incorporate it next cycle."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.schema.check_mix_context_grooming_actual import (
    test_explicit_album_mix_labels_survive_groomer_restart as _check_mix_labels,
)
from tests.test_catalog_song_versions import grouped
from yt_playlist.core.store import Store
from yt_playlist.repos import catalog_grooming, recording_relationships


def test_catalog_sweep_keeps_progress_during_metadata_updates(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    writer = Store(path)
    interleaved = []
    lookup = catalog_grooming._official_album_track_groups
    with closing(writer.conn):
        writer.init_schema()

        def prepare(conn, recordings, **kwargs):
            groups = lookup(conn, recordings, **kwargs)
            sources, _credits = catalog_grooming._official_album_track_inputs(conn, recordings)
            families = {row['orig_title'] for row in sources}
            # Choose outside the complete requested families, not merely outside
            # the cursor's IDs. Only the interleaved writes are controlled.
            titles = ','.join('?' for _ in families)
            ids = ','.join('?' for _ in recordings)
            source = writer.conn.execute(f'''
                SELECT id,recording_id,orig_artist,artist_browse_id FROM track_sources
                WHERE source_type='youtube' AND orig_title NOT IN ({titles})
                  AND recording_id NOT IN ({ids}) AND artist_browse_id IS NOT NULL
                ORDER BY id LIMIT 1
            ''', (*families, *recordings)).fetchone()
            assert source is not None
            related = next((dict(row, group_id=group,
                                 matching_evidence=identity['matching_evidence'],
                                 group_sources=identity['sources'])
                            for group, (_members, identity) in groups.items()
                            for row in identity.get('sources', [])
                            if row['recording_id'] in recordings), None)
            with writer.conn.atomic():
                writer.conn.execute('UPDATE track_sources SET album=? WHERE id=?',
                    (f'Concurrent unrelated release {len(interleaved)}', source['id']))
                writer.artists.observe(source['id'], source['orig_artist'],
                    [{'name': source['orig_artist'], 'id': source['artist_browse_id']}],
                    now=10**12 + len(interleaved))
                if related:
                    writer.conn.execute('UPDATE track_sources SET duration_s=duration_s+1 WHERE video_id=?',
                                        (related['video_id'],))
            interleaved.append({'recordings': recordings, 'unrelated_source': source['id'],
                                'later_family_metadata': related})
            return groups

        monkeypatch.setattr(catalog_grooming, '_official_album_track_groups', prepare)
        _check_mix_labels()
        selected = []
        for first, second in ((558, 6783), (3891, 6678)):
            assert grouped(writer, {'recording_id': first}, {'recording_id': second})
            selected.append([first, second])
        assert interleaved
        cases = {
            kind: next(update['later_family_metadata'] for update in interleaved
                       if update['later_family_metadata']
                       and update['later_family_metadata']['matching_evidence'] == kind)
            for kind in ('matching_duration', 'explicit_version_label')
        }
        # The next ordinary cycle must incorporate later metadata. An explicit
        # version label still supports a link across different durations; an
        # unlabelled pair whose durations no longer agree must lose that link.
        monkeypatch.setattr(catalog_grooming, '_official_album_track_groups', lookup)
        now = 10**12 + catalog_grooming.REVISIT_SECONDS
        for batches in range(1, 151):
            writer.tracks.groom_catalog_batch(now)
            if not writer.tracks.catalog_groom_due(now):
                break
        else:
            pytest.fail('Next catalog cycle did not finish')
        observations = {}
        for kind, related in cases.items():
            duration = writer.conn.execute('SELECT duration_s FROM track_sources WHERE video_id=?',
                                           (related['video_id'],)).fetchone()[0]
            heads = [dict(row) for row in writer.conn.execute(f'''
                SELECT l.* FROM recording_relationships l
                WHERE l.recording_id=? AND l.version_group_id=?
                  AND l.source='youtube_album_track' AND {recording_relationships.CURRENT}
            ''', (related['recording_id'], related['group_id']))]
            observations[kind] = {'selected_source': related, 'current_duration': duration,
                                  'current_heads': heads}
        report_file('catalog-concurrent-provenance-observation.json').write_text(json.dumps({
            'cases': observations,
            'saved_checkpoint': catalog_grooming._state(writer.conn),
            'next_cycle_batches': batches,
            'interleaved_updates': interleaved,
        }, indent=2))
        for observation in observations.values():
            assert observation['current_duration'] > observation['selected_source']['duration_s']
            assert observation['current_heads']
        unlabelled = observations['matching_duration']
        assert len({source['duration_s'] for source in
                    unlabelled['selected_source']['group_sources']}) == 1
        assert all(row['status'] == 'withdrawn' for row in unlabelled['current_heads'])
        labelled = observations['explicit_version_label']
        related = labelled['selected_source']
        assert any(source['version_labels'] for source in related['group_sources'])
        evidence = [json.loads(row['evidence']) for row in labelled['current_heads']
                    if row['status'] == 'accepted']
        duration = labelled['current_duration']
        assert any(source['video_id'] == related['video_id'] and source['duration_s'] == duration
                   for proof in evidence for source in proof.get('sources', []))
        with closing(Store(path).conn) as restarted:
            assert catalog_grooming._state(restarted) == catalog_grooming._state(writer.conn)
        report_file('catalog-concurrent-sweep.json').write_text(json.dumps({
            'interleaved_updates': interleaved,
            'confirmed_named_pairs': selected,
            'saved_checkpoint': catalog_grooming._state(writer.conn),
            'next_cycle_batches': batches,
            'next_cycle_cases': observations,
        }, indent=2))
