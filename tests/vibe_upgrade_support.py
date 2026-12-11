"""Old score storage used only to exercise normal database upgrades."""


def save_old_measured_vibe(conn, recording, vibe, score):
    conn.execute("INSERT INTO vibe_versions(value) VALUES ('saved-calculation') ON CONFLICT DO NOTHING")
    version = conn.execute("SELECT id FROM vibe_versions WHERE value='saved-calculation'").fetchone()[0]
    measurement = conn.execute('INSERT INTO measurements(recording_id,vibe,score,support,source,'
        "model_version_id,input_digest) VALUES (?,?,?,1,'audio_measurement',?,'fixture-excerpts')",
        (recording, vibe, score, version)).lastrowid
    conn.execute('INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id,inputs_version_id) '
                 "VALUES (?,?,?,1,'audio_measurement',?,?)", (recording, vibe, score, measurement, version))
