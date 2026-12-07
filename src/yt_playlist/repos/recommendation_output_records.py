"""Database ownership and file references for prepared recommendation outputs."""
import json

from yt_playlist.repos import worker_settings
from . import publication_files, recommendation_chunks
from yt_playlist.repos.sql import in_placeholders


REPORT_OWNER = 'recommendation_report_files'
REPORT_PARTS = 'recommendation_report_parts'
AUTOTUNE_OWNER = 'model_autotune_output'
AUTOTUNE_SURFACE = 'rec_autotune_result'
AUTOTUNE_SETTING = 'rec_autotune_reference'
RADIO_SEED_OWNER = 'radio_seed_output'
RADIO_SEED_SURFACE = 'radio_seed_offer'
RADIO_SEED_SETTING = 'radio_seed_reference'
SAVED_OUTPUTS = {
    RADIO_SEED_OWNER: (RADIO_SEED_SETTING, RADIO_SEED_SURFACE),
    AUTOTUNE_OWNER: (AUTOTUNE_SETTING, AUTOTUNE_SURFACE),
}
OUTPUT_OWNERS = (recommendation_chunks.OWNER, 'listening_output_files', 'home_display_files',
                 REPORT_OWNER, *SAVED_OUTPUTS)
PUBLICATION_TABLES = {**publication_files.OWNERS, REPORT_OWNER: publication_files.REPORT_TABLE}


def saved_reference(conn, owner):
    raw = worker_settings.read(conn, SAVED_OUTPUTS[owner][0])
    return json.loads(raw) if raw is not None else None


def autotune_reference(conn):
    return saved_reference(conn, AUTOTUNE_OWNER)


def _report_relation(conn):
    # An installed upgrade can still have the older report owner relation.
    exists = conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (REPORT_PARTS,)).fetchone()
    return REPORT_PARTS if exists else REPORT_OWNER


def has_relation(conn, relation):
    return conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (relation,)).fetchone() is not None


def _relation(conn, owner):
    if owner == REPORT_OWNER:
        return _report_relation(conn)
    if owner == recommendation_chunks.OWNER and has_relation(conn, recommendation_chunks.VIEW):
        return recommendation_chunks.VIEW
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
    if owner in SAVED_OUTPUTS and _has_settings(conn):
        return protected_saved(conn, owner, names)
    if owner in PUBLICATION_TABLES and _has_settings(conn):
        table = PUBLICATION_TABLES[owner]
        if _has_manifest(conn, table):
            return publication_files.protected(conn, table, names)
    return set()
