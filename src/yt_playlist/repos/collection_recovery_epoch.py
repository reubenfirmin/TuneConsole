"""Read the current revision for collection file ownership."""


def revision(conn):
    row = conn.execute('SELECT ownership_revision FROM main.collection_file_writes WHERE id=0').fetchone()
    if row is None:
        raise ValueError('Missing collection recovery ownership revision')
    return row[0]
