"""Explicit model selection for private test preparation."""
from yt_playlist.rec.audio_vibe_specialists import SPECIALISTS


def disable_models(patch):
    for _vibe, module in SPECIALISTS:
        patch.setenv(module.ENVIRONMENT_KEY, '')


def enable_models(patch):
    for _vibe, module in SPECIALISTS:
        patch.setenv(module.ENVIRONMENT_KEY, str(module.DEFAULT_PATH))
        patch.setenv(module.MODE_KEY, 'active')


def save_measured_vibe(conn, recording, vibe, score):
    measurement_id = conn.execute('''
        INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest)
        VALUES (?,?,?,1,'audio_measurement','fixture-excerpts')
    ''', (recording, vibe, score)).lastrowid
    conn.execute('''
        INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id)
        VALUES (?,?,?,1,'audio_measurement',?)
        ON CONFLICT(recording_id,vibe) DO UPDATE SET score=excluded.score,support=excluded.support,
        source=excluded.source,measurement_id=excluded.measurement_id,prediction_id=NULL
    ''', (recording, vibe, score, measurement_id))
