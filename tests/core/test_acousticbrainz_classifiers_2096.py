"""Validate AcousticBrainz classifier probabilities and publication."""
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace

import pytest

from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
from yt_playlist.repos import acousticbrainz_projection as scores, acousticbrainz_vibes


def test_classifier_columns_enforce_all_or_none_range_and_publication_lifecycle(store):
    conn = store.conn
    mbid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
    with conn.atomic():
        recording = conn.execute("INSERT INTO recordings(identity_key) VALUES ('lifecycle')").lastrowid
        source_id = conn.execute(
            "INSERT INTO rec_musical_sources(provider,scope,entity_id) "
            "VALUES ('acousticbrainz','recording',?)", (mbid,)
        ).lastrowid
        conn.execute(
            "INSERT INTO rec_musical_links(source_id,recording_id,delivery_id) VALUES (?,?,'run-1')",
            (source_id, recording),
        )
    # Partial nullability is rejected by the table CHECK constraint
    with pytest.raises(sqlite3.IntegrityError), conn.atomic():
        conn.execute(
            'UPDATE rec_musical_links SET classifier_danceability=0.4 WHERE recording_id=?',
            (recording,),
        )
    # Out-of-range probability is rejected
    cols_assign = ','.join(f'{col}=?' for col in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    with pytest.raises(sqlite3.IntegrityError), conn.atomic():
        conn.execute(
            f'UPDATE rec_musical_links SET {cols_assign} WHERE recording_id=?',
            (1.2, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, recording),
        )

    values = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)
    with conn.atomic():
        changed = acousticbrainz_vibes.publish(
            conn,
            SimpleNamespace(
                deleted_inputs=(),
                classifier_inputs=((recording, source_id, mbid, values),),
                deleted_estimates=(),
                estimates=((recording, 'relax', 0.72),),
            ),
        )
    assert changed is True
    page = store.vibe_predictions.acousticbrainz_estimate_page(0, 10)
    assert page == [{
        'recording_id': recording,
        'vibe': 'relax',
        'score': 0.72,
        'source_id': source_id,
        'mbid': mbid,
        'classifiers': values,
    }]

    # Deleting classifier inputs clears all 8 columns and retires estimates
    with conn.atomic():
        changed = acousticbrainz_vibes.publish(
            conn,
            SimpleNamespace(
                deleted_inputs=((recording,),),
                classifier_inputs=(),
                deleted_estimates=(),
                estimates=(),
            ),
        )
    assert changed is True
    assert scores.values(conn.execute('SELECT * FROM recordings WHERE id=?', (recording,)).fetchone()) == {}
    cols = ','.join(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    assert tuple(conn.execute(f'SELECT {cols} FROM rec_musical_links WHERE recording_id=?', (recording,)).fetchone()) == (None,) * 8
