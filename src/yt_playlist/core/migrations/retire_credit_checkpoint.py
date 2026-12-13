"""Retire unused conversion captures once and index normal capture expiry."""
from ..schema_contract import MigrationError

NAME = 'retire_credit_checkpoint'
OLD = 'CREATE INDEX ix_artist_credit_active_observation ON artist_credit_observations(id) WHERE retired=0'
EXPIRY = ("CREATE INDEX ix_artist_credit_expiry ON artist_credit_observations(last_seen,id) "
          "WHERE retired=0 AND is_selected=0 AND is_capture_head=0 AND capture_kind IN ('capture','provider_delivery')")


def predecessor(statements):
    return tuple(OLD if sql == EXPIRY else sql for sql in statements)


def install(conn, _context):
    conn.execute("DELETE FROM settings WHERE key='artist_credit_retention'")
    conn.execute("""DELETE FROM artist_credit_observations
                    WHERE capture_kind IN ('legacy_capture','selection_snapshot')
                    AND is_selected=0 AND is_capture_head=0 AND delivery_key IS NULL""")
    conn.execute('DROP INDEX ix_artist_credit_active_observation')
    conn.execute(EXPIRY)


def validate(conn):
    if conn.execute("SELECT 1 FROM settings WHERE key='artist_credit_retention'").fetchone():
        raise MigrationError('Obsolete artist retention checkpoint remains')
