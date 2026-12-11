"""Release obsolete complete Home menus; keep ranks and issued choice evidence."""
import json

from yt_playlist.repos import ranking_checkpoints
from ..schema_contract import MigrationError
from yt_playlist.repos import publication_files, recommendation_custody

NAME = 'retire_complete_home_menus'
SURFACES = ('home_prepared', 'home_tuned', 'home_choice')


def install(conn, _context):
    # Three replaceable display heads, not the offers actually shown to users.
    # Their file receipts remain available to ordinary unreferenced-file cleanup.
    for surface in SURFACES:
        key = publication_files.HOME + surface
        row = conn.execute('SELECT value FROM prepared_display_manifests WHERE key=?', (key,)).fetchone()
        captured = json.loads(row[0]) if row else {}
        publication_files.clear(conn, key)
        identities = {'proposal:' + surface + ':' + field for field in
                      ('context', 'choice_context', 'album_choice_context', 'recommendations')}
        for field in ('group_roots', 'recommendation_roots'):
            identities.update(root[2] for root in captured.get(field, ()) if root[1] == 'prepared')
        for identity in identities:
            conn.execute('DELETE FROM settings WHERE key=?', ('musical_group_evidence:prepared:' + identity,))
            recommendation_custody.release(conn, 'prepared', identity)
    conn.execute("DELETE FROM rec_proposals WHERE surface IN (?,?,?)", SURFACES)
    ranking_checkpoints.put(conn, {ranking_checkpoints.CHECKED_AT: None})


def validate(conn):
    keys = tuple(publication_files.HOME + surface for surface in SURFACES)
    if (conn.execute('SELECT 1 FROM prepared_display_manifests WHERE key IN (?,?,?)', keys).fetchone()
            or (conn.execute("SELECT 1 FROM sqlite_schema WHERE name='rec_proposals'").fetchone()
                and conn.execute('SELECT 1 FROM rec_proposals WHERE surface IN (?,?,?)', SURFACES).fetchone())):
        raise MigrationError('Retired complete Home menus remain published')
