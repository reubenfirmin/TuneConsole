"""Explicit model selection for private test preparation."""
from yt_playlist.repos import vibe_versions
from yt_playlist.rec.audio_vibe_specialists import SPECIALISTS


def disable_models(patch):
    for _vibe, module in SPECIALISTS:
        patch.setenv(module.ENVIRONMENT_KEY, '')


def enable_models(patch):
    for _vibe, module in SPECIALISTS:
        patch.setenv(module.ENVIRONMENT_KEY, str(module.DEFAULT_PATH))
        patch.setenv(module.MODE_KEY, 'active')


def save_measured_vibe(conn, recording, vibe, score, version):
    version_id = vibe_versions.intern(conn, version)
    measurement_id = conn.execute('''
        INSERT INTO measurements(recording_id,vibe,score,support,source,model_version_id,input_digest)
        VALUES (?,?,?,1,'audio_measurement',?,'fixture-excerpts')
    ''', (recording, vibe, score, version_id)).lastrowid
    conn.execute('''
        INSERT INTO vibe_recording_fits(recording_id,vibe,score,support,source,measurement_id,inputs_version)
        VALUES (?,?,?,1,'audio_measurement',?,?)
    ''', (recording, vibe, score, measurement_id, version))
