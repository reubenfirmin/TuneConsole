"""Exact Vibe model and evidence identities retained for provenance."""


def intern(conn, version):
    if not isinstance(version, str):
        raise ValueError('Vibe version must retain its exact text identity')
    conn.execute('INSERT INTO vibe_versions(value) VALUES (?) ON CONFLICT(value) DO NOTHING', (version,))
    return conn.execute('SELECT id FROM vibe_versions WHERE value=?', (version,)).fetchone()[0]
