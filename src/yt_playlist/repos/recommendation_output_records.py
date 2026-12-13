"""Database ownership and file references for prepared recommendation outputs."""

from . import publication_files
from .state_document_files import PLAYBACK
from yt_playlist.core.sql import in_placeholders


REPORT_OWNER = 'recommendation_report_files'
REPORT_PARTS = 'recommendation_report_parts'
RADIO_SEED_OWNER = 'radio_seed_output'
RADIO_SEED_SURFACE = 'radio_seed_offer'
RADIO_SEED_SETTING = 'radio_seed_reference'
RADIO_SEED_DOCUMENT = 'radio-seed-reference'
SAVED_OUTPUTS = {
    RADIO_SEED_OWNER: (RADIO_SEED_SETTING, RADIO_SEED_SURFACE),
}
SAVED_DOCUMENTS = {
    RADIO_SEED_OWNER: RADIO_SEED_DOCUMENT,
}
OUTPUT_OWNERS = ('listening_output_files', 'home_display_files',
                 REPORT_OWNER, *SAVED_OUTPUTS)
PUBLICATION_TABLES = {**publication_files.OWNERS, REPORT_OWNER: publication_files.REPORT_TABLE}


def saved_reference(conn, owner):
    return PLAYBACK.read(conn, SAVED_DOCUMENTS[owner])


def save_reference(conn, owner, document):
    name = SAVED_DOCUMENTS[owner]
    if document is None:
        PLAYBACK.clear(conn, name)
    else:
        PLAYBACK.write(conn, name, document)


def retains_entry(conn, entry_id):
    if not PLAYBACK.available(conn):
        return False
    document = saved_reference(conn, RADIO_SEED_OWNER)
    if not document:
        return False
    return any(subject.get('entry_id') == entry_id for subject in (document.get('seed_subjects') or ()))


def retains_selection_run(conn, run_id):
    if not PLAYBACK.available(conn):
        return False
    document = saved_reference(conn, RADIO_SEED_OWNER)
    return bool(document and document.get('run_ref') == run_id)


def _report_relation(conn):
    # An installed upgrade can still have the older report owner relation.
    exists = conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (REPORT_PARTS,)).fetchone()
    return REPORT_PARTS if exists else REPORT_OWNER


def has_relation(conn, relation):
    return conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (relation,)).fetchone() is not None


def _relation(conn, owner):
    if owner == REPORT_OWNER:
        return _report_relation(conn)
    return owner


def _has_manifest(conn, table):
    return not publication_files.installed_table(conn, table) or conn.execute(
        "SELECT 1 FROM pragma_table_info(?) WHERE name='files'", (table,)).fetchone() is not None


def _has_settings(conn):
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='settings'").fetchone() is not None


def protected_saved(conn, owner, names):
    reference = saved_reference(conn, owner)
    return {reference['filename']} if reference and reference['filename'] in names else set()


def protected(conn, owner, column, names):
    relation = _relation(conn, owner)
    if has_relation(conn, relation):
        marks = in_placeholders(names)
        return {row[0] for row in conn.execute(
            f'SELECT DISTINCT {column} FROM {relation} WHERE {column} IN ({marks})', names)}
    if owner in SAVED_OUTPUTS and PLAYBACK.available(conn):
        return protected_saved(conn, owner, names)
    if owner in PUBLICATION_TABLES and _has_settings(conn):
        table = PUBLICATION_TABLES[owner]
        if _has_manifest(conn, table):
            return publication_files.protected(conn, table, names)
    return set()
