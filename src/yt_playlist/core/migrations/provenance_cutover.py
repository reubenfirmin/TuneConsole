"""Move inline impressions to captured facts and radio origins to playlist scopes."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import playlist_scopes, radio_provenance, served_facts
from yt_playlist.repos.served_files import ServedFiles

NAME = 'provenance_cutover'
OLD_RADIO = 'radio_unresolved_playlist_ids'


def install(conn, _context):
    row = conn.execute('SELECT value FROM settings WHERE key=?', (OLD_RADIO,)).fetchone()
    if row:
        origins = json.loads(row[0])
        if not isinstance(origins, list) or not all(isinstance(item, str) and item for item in origins):
            raise MigrationError('Invalid retained radio origins')
        for provider_id in sorted(set(origins).difference(radio_provenance.ids(conn))):
            if provider_id in playlist_scopes.SYSTEM_IDS or provider_id.startswith('@'):
                # The old setting identifies no account. Do not guess an owner
                # or interpret a captured string as a local playlist reference.
                conn.execute("INSERT INTO playlist_scopes(id,provider_playlist_id,kind,radio_origin) "
                             "VALUES (?,?,'legacy',1)", ('@legacy:radio:' + provider_id, provider_id))
            else:
                radio_provenance.remember(conn, provider_id)
        if not set(origins).issubset(radio_provenance.ids(conn)):
            raise MigrationError('Incomplete radio origin conversion')
        conn.execute('DELETE FROM settings WHERE key=?', (OLD_RADIO,))

    guard = conn.execute("SELECT sql FROM sqlite_schema WHERE name='served_impression_facts_immutable'").fetchone()[0]
    conn.execute('DROP TRIGGER served_impression_facts_immutable')
    conn.execute('DROP INDEX ix_rec_served_pool')
    conn.execute('DROP INDEX ix_rec_served_video_at')
    files = ServedFiles(served_facts.directory(conn))
    assignments = ','.join(field + '=?' for field in served_facts.FIELDS)
    # Typed rows already have their own diagnostic. The old pool_policy index
    # copied a tag from it even after its retention period elapsed. Leave
    # those files untouched and do not revive expired diagnostics.
    # Inline-only rows need a file. The owner verifies identical retries.
    for identity, at, inline in conn.execute(
            'SELECT id,served_at,provenance FROM rec_served_impressions WHERE policy_kind IS NULL'):
        trace = json.loads(inline)
        facts = served_facts.extract(trace)
        files.publish_many([(identity, at, trace)])
        captured = dict(zip(served_facts.FIELDS, facts), id=identity, served_at=at, diagnostic_expired=0)
        if files.diagnostic(captured) != trace:
            raise MigrationError('Incomplete served impression conversion')
        conn.execute(f'UPDATE rec_served_impressions SET {assignments},diagnostic_expired=0 WHERE id=?',
                     (*facts, identity))
    conn.execute('ALTER TABLE rec_served_impressions DROP COLUMN provenance')
    conn.execute('CREATE INDEX ix_rec_served_video_at ON rec_served_impressions(policy_kind,video_id,served_at,id)')
    conn.execute(guard)


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key=?', (OLD_RADIO,)).fetchone():
        raise MigrationError('Retired radio origins remain')
    if any(row[1] == 'provenance' for row in conn.execute('PRAGMA table_info(rec_served_impressions)')):
        raise MigrationError('Inline recommendation provenance remains')
