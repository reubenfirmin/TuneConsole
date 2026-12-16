"""Database ownership and file references for prepared recommendation outputs."""

from . import publication_files
from .state_document_files import PLAYBACK


REPORT_OWNER = 'recommendation_report_files'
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


def protected_saved(conn, owner, names):
    reference = saved_reference(conn, owner)
    return {reference['filename']} if reference and reference['filename'] in names else set()


def protected(conn, owner, column, names):
    if owner in SAVED_OUTPUTS and PLAYBACK.available(conn):
        return protected_saved(conn, owner, names)
    if owner in PUBLICATION_TABLES:
        return publication_files.protected(conn, PUBLICATION_TABLES[owner], names)
    return set()
