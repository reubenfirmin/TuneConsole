"""Permit identified artist redirects supported by retained provider lookups."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'artist_provider_reconciliation'
PROOF = ("CASE WHEN json_valid(NEW.redirect_source) THEN "
         "json_extract(NEW.redirect_source,'$.source')='catalog_artist_identity' "
         "AND json_type(NEW.redirect_source,'$.shared_references')='array' "
         "AND json_array_length(NEW.redirect_source,'$.shared_references')>0 "
         "AND json_type(NEW.redirect_source,'$.artists')='array' "
         "AND json_array_length(NEW.redirect_source,'$.artists')=2 ELSE 0 END")
GUARD = (f"NEW.redirect_artist_id IS NOT NULL AND ((NEW.provisional<>1 AND NOT COALESCE(({PROOF}),0)) "
         "OR EXISTS(SELECT 1 FROM artist_provider_ids WHERE artist_id=NEW.id) "
         "OR NOT EXISTS(SELECT 1 FROM artists a JOIN artist_provider_ids p ON p.artist_id=a.id "
         "WHERE a.id=NEW.redirect_artist_id AND a.provisional=0 AND a.redirect_artist_id IS NULL))")
TRIGGERS = {f'artist_redirect_{event}':
    f"CREATE TRIGGER artist_redirect_{event} BEFORE {operation} ON artists WHEN {GUARD} "
    "BEGIN SELECT RAISE(ABORT,'Artist redirect requires identity evidence and canonical target'); END"
    for event, operation in (('insert', 'INSERT'), ('update', 'UPDATE OF redirect_artist_id'))}


def install(conn, _context):
    for name, statement in TRIGGERS.items():
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(statement)


def validate(conn):
    if 'redirect_source' not in {row[1] for row in conn.execute('PRAGMA table_info(artists)')}:
        return  # catalog_redirect_files moves these guards to the repository.
    if definitions(conn, TRIGGERS) != TRIGGERS:
        raise MigrationError('Artist provider reconciliation guards are missing or incompatible')
