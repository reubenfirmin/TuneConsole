"""Relocate file references in private test copies."""
from contextlib import contextmanager


@contextmanager
def coordinate_updates(conn, owners):
    """Relocate verified files while temporarily lifting historical UPDATE triggers."""
    if not conn.in_transaction:
        raise ValueError('Coordinate relocation requires a restore transaction')
    guards = []
    for owner in sorted(set(owners)):
        for name, sql in conn.execute(
                "SELECT name,sql FROM main.sqlite_schema WHERE type='trigger' AND tbl_name=?",
                (owner,)).fetchall():
            if 'UPDATE' in sql.upper().split(' ON ')[0]:
                guards.append(sql)
                conn.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
    try:
        yield
    finally:
        for sql in guards:
            conn.execute(sql)
