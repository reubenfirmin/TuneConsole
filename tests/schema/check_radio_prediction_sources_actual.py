"""Opt-in inspection of retained On Air prediction inputs on a managed library."""
from contextlib import closing
import json
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import vibe_provenance
from yt_playlist.core.vibe_confidence import fit_confidence
from yt_playlist.rec import vibe_heuristic
from yt_playlist.repos.vibe_model_queries import album_facts


def test_retained_artist_prediction_sources():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires the private managed library')
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            report['target'] = dict(conn.execute('''
                SELECT r.id,r.identity_key,r.title,r.artist,r.effective_album AS album,r.genre_key
                FROM recordings r JOIN track_sources s ON s.recording_id=r.id
                WHERE s.video_id='jqBSCRPkUow' ''').fetchone())
            recording = report['target']['id']
            report['fits'] = []
            for row in conn.execute('SELECT * FROM vibe_recording_fits WHERE recording_id=?', (recording,)):
                fit = dict(row)
                fit['confidence'] = fit_confidence(fit)
                if fit['prediction_id']:
                    prediction = dict(conn.execute('SELECT * FROM predictions WHERE id=?',
                                                   (fit['prediction_id'],)).fetchone())
                    fit['prediction'] = prediction
                    fit['active_receipt'] = vibe_provenance.read(conn, fit['prediction_id'])
                    if prediction.get('provenance_file_id'):
                        fit['retained_receipt'] = vibe_provenance._chunk(
                            conn, fit['prediction_id'], file_id=prediction['provenance_file_id']).get(
                                str(fit['prediction_id']))
                report['fits'].append(fit)
            report['artist_measurements'] = [dict(row) for row in conn.execute('''
                SELECT r.id AS recording,r.title,r.artist,r.effective_album AS album,r.genre_key,
                       m.id,m.vibe,m.score,m.support,m.source,m.measured_at,
                       v.artist_key,v.subgenre_key,v.measurement_id AS currently_selected_measurement
                FROM measurements m JOIN recordings r ON r.id=m.recording_id
                LEFT JOIN vibe_recording_fits v ON v.recording_id=r.id AND v.vibe=m.vibe
                WHERE lower(r.artist) LIKE '%prodigy%' AND m.vibe IN ('energize','release')
                ORDER BY r.id,m.vibe,m.id''')]
            report['reconstruction'] = []
            for fit in report['fits']:
                if fit['vibe'] not in ('energize', 'release'):
                    continue
                receipt = fit['retained_receipt']
                identities = set(receipt['inputs'])
                sources = [row for row in report['artist_measurements'] if row['id'] in identities]
                assert len(sources) == len(identities)
                artists = set(receipt['artists'])
                albums = album_facts(conn, [recording, *(row['recording'] for row in sources)])
                target_album, target_album_count = albums.get(recording, (None, 0))
                for source in sources:
                    assert source['currently_selected_measurement'] == source['id']
                    source_artists = set(json.loads(source['artist_key']))
                    credit = len(artists & source_artists) / max(len(artists), len(source_artists))
                    exact = bool(fit['subgenre_key']) and source['subgenre_key'] == fit['subgenre_key']
                    weight = source['support'] * credit * (1 if exact else vibe_heuristic.OTHER_GENRE_WEIGHT)
                    album, count = albums.get(source['recording'], (None, 0))
                    if target_album_count == count == 1 and album == target_album:
                        weight *= vibe_heuristic.ALBUM_BONUS
                    source['weight'] = weight
                mass = sum(source['weight'] for source in sources)
                weighted = sum(source['weight'] * source['score'] for source in sources)
                mean = weighted / mass
                # Reconstruct the historical shrinkage that caused #1933.
                # Current predictions intentionally have no score prior.
                historical_prior_mass = 2.
                inferred_prior = (fit['score'] * (historical_prior_mass + mass) - weighted) / historical_prior_mass
                assert mass / (historical_prior_mass + mass) == pytest.approx(fit['support'])
                assert sum(source['weight'] * (source['score'] - mean) ** 2 for source in sources) / mass == pytest.approx(fit['variance'])
                report['reconstruction'].append({
                    'vibe': fit['vibe'], 'sources': sources, 'weighted_observed_mean': mean,
                    'inferred_metadata_adjusted_prior': inferred_prior,
                    'prior_fraction': 1 - fit['support'], 'stored_estimate': fit['score'],
                    'confidence': fit['confidence'], 'canonical_album_facts': albums,
                    'target_artists': [dict(row) for row in conn.execute(
                        'SELECT * FROM artists WHERE id IN (' + ','.join('?' for _ in artists) + ')', tuple(artists))]})
            assert report['fits'] and report['artist_measurements']
    finally:
        report_file('prediction-sources.json').write_text(json.dumps(
            report, indent=2, default=lambda value: value.hex() if isinstance(value, bytes) else str(value)) + '\n')
