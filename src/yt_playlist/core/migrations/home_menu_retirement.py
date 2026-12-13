"""Release obsolete complete Home menus; keep ranks and issued choice evidence."""
import json

from ..schema_contract import MigrationError
from yt_playlist.repos import publication_files
from yt_playlist.repos.state_document_files import PREPARATION

NAME = 'retire_complete_home_menus'
SURFACES = ('home_prepared', 'home_tuned', 'home_choice')


def install(conn, _context):
    # Three replaceable display heads, not the offers actually shown to users.
    # Their file receipts remain available to ordinary unreferenced-file cleanup.
    for surface in SURFACES:
        key = publication_files.HOME + surface
        row = conn.execute('SELECT value FROM prepared_display_manifests WHERE key=?', (key,)).fetchone()
        captured = json.loads(row[0]) if row else {}
        conn.execute(
            'UPDATE collection_file_writes SET display_key=NULL,display_manifest=NULL WHERE display_key=?',
            (key,),
        )
        identities = {'proposal:' + surface + ':' + field for field in
                      ('context', 'choice_context', 'album_choice_context', 'recommendations')}
        for field in ('group_roots', 'recommendation_roots'):
            identities.update(root[2] for root in captured.get(field, ()) if root[1] == 'prepared')
        for identity in identities:
            conn.execute('DELETE FROM settings WHERE key=?', ('musical_group_evidence:prepared:' + identity,))
            conn.execute("""UPDATE recommendation_generations SET evidence_roots=(
                SELECT json_group_array(json(value)) FROM json_each(evidence_roots)
                WHERE value<>json_array('prepared',?)) WHERE evidence_roots<>'[]'""", (identity,))
    conn.execute("DELETE FROM rec_proposals WHERE surface IN (?,?,?)", SURFACES)
    conn.execute("DELETE FROM settings WHERE key='rec_candidates_checked_at'")


def validate(conn):
    keys = tuple(publication_files.HOME + surface for surface in SURFACES)
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='file_receipt_and_publication_cutover'").fetchone():
        published = any(PREPARATION.reference(conn, key) is not None for key in keys)
    else:
        published = conn.execute('SELECT 1 FROM prepared_display_manifests WHERE key IN (?,?,?)', keys).fetchone()
    if (published
            or (conn.execute("SELECT 1 FROM sqlite_schema WHERE name='rec_proposals'").fetchone()
                and conn.execute('SELECT 1 FROM rec_proposals WHERE surface IN (?,?,?)', SURFACES).fetchone())):
        raise MigrationError('Retired complete Home menus remain published')
