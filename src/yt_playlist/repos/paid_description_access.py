"""DeepSeek cooldowns and credential blocks in relational access rows."""


def read(conn, scope, credential):
    row = conn.execute(
        'SELECT status,retry_at,updated_at,evidence_filename,evidence_digest '
        'FROM paid_description_access WHERE scope=? AND credential=?',
        (scope, credential),
    ).fetchone()
    if row is None:
        return None
    result = {}
    for key in ('status', 'retry_at', 'updated_at', 'evidence_filename', 'evidence_digest'):
        if row[key] is not None:
            result[key] = row[key]
    return result


def write(conn, access):
    conn.execute(
        'INSERT INTO paid_description_access(scope,credential,status,retry_at,updated_at) '
        'VALUES (?,?,?,?,?) '
        'ON CONFLICT(scope,credential) DO UPDATE SET '
        'status=excluded.status,retry_at=excluded.retry_at,updated_at=excluded.updated_at',
        (access['scope'], access['credential'], access['status'], access['retry_at'], access['updated_at']),
    )


def retains(conn, filename):
    return conn.execute(
        'SELECT 1 FROM paid_description_access WHERE evidence_filename=? LIMIT 1',
        (str(filename),),
    ).fetchone() is not None
