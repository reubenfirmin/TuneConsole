"""Incremental changes after the published v0.1.23 baseline."""
from dataclasses import dataclass
import time
from typing import Callable

from yt_playlist.repos.schema_inspection import reuse_objects, reuse_tables

from .. import destination_schema
from ..schema_contract import MigrationError
from . import local_file_origins, retire_embedding_selection
from .runner import Context, _release_changes, release_version


HISTORY_SQL = ('CREATE TABLE schema_changes (version INTEGER PRIMARY KEY,'
               'name TEXT NOT NULL,applied_at REAL NOT NULL)')


@dataclass(frozen=True)
class Change:
    version: int
    name: str
    apply: Callable | None = None
    validate: Callable | None = None
    after_commit: Callable | None = None


def _album_audio_queues(conn, context):
    conn.execute('ALTER TABLE album_provider_ids ADD COLUMN audio_playlist_id TEXT')
    conn.execute('CREATE INDEX ix_album_audio_queue ON album_provider_ids(audio_playlist_id,album_id) '
                 'WHERE audio_playlist_id IS NOT NULL')


def _validate_album_audio_queues(conn):
    if not conn.execute("SELECT 1 FROM pragma_table_info('album_provider_ids') "
                        "WHERE name='audio_playlist_id' AND type='TEXT'").fetchone():
        raise MigrationError('Missing album playback queue identity')


POST_RELEASE_CHANGES = (
    Change(388, 'independent_local_file_origins', local_file_origins.apply, local_file_origins.validate),
    Change(389, 'album_audio_queues', _album_audio_queues, _validate_album_audio_queues),
    Change(390, 'retire_embedding_selection', retire_embedding_selection.apply,
           retire_embedding_selection.validate, retire_embedding_selection.collect),
)
CHANGES = tuple(Change(*entry) for entry in destination_schema.release_definition()['regular_history']) + POST_RELEASE_CHANGES


def validate(conn):
    """Validate the complete released prefix and any later applied changes."""
    applied = _release_changes(conn)
    release_version(conn, applied)
    with reuse_objects(conn):
        for change in CHANGES[destination_schema.RELEASE_CHANGE:applied]:
            change.validate(conn)
    return applied


def migrate(conn, *, clock=time.time):
    """Commit each pending change and its history row together."""
    if conn.in_transaction:
        raise MigrationError('Cannot change schema with an outstanding caller transaction')
    from ..db_revisions import Revisions
    from . import current

    with reuse_tables(conn) as inspections:
        while True:
            try:
                conn.execute('BEGIN IMMEDIATE')
                inspections.refresh()
                with reuse_objects(conn):
                    applied = current.validate(conn, foreign_keys=False, data=False)
                if applied == len(CHANGES):
                    conn.rollback()
                    return
                Revisions.unbind(conn)
                change = CHANGES[applied]
                now = clock()
                change.apply(conn, Context(now))
                inspections.refresh()
                change.validate(conn)
                conn.execute('INSERT INTO schema_changes VALUES (?,?,?)', (change.version, change.name, now))
                conn.commit()
                if change.after_commit:
                    change.after_commit(conn)
            except BaseException:
                conn.rollback()
                raise
