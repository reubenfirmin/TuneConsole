"""Retire automatic comparisons without touching listening or choice history."""
from yt_playlist.core import fao, file_collection, file_paths
from yt_playlist.core.schema_contract import MigrationError


def apply(conn, context):
    # The SVD fingerprint and width remain valid. A selected skip-gram fit
    # cannot be served under the SVD label while waiting for the next rebuild.
    if conn.execute("SELECT 1 FROM settings WHERE key='rec_embed_method' AND value='item2vec'").fetchone():
        conn.execute("DELETE FROM recording_embedding_files WHERE space='collaborative'")
        conn.execute("DELETE FROM settings WHERE key='rec_dim'")
        conn.execute('UPDATE rec_vibe_pending SET refresh_revision=refresh_revision+1 WHERE position=0')
    conn.execute("DELETE FROM settings WHERE key IN ('rec_embed_method','rec_autotune_result',"
                 "'rec_selection_active_run','rec_selection_display_run','rec_selection_live_run',"
                 "'rec_selection_restore','rec_selection_paused')")
    conn.execute("DELETE FROM collection_file_writes WHERE kind='model-run-artifacts' "
                 "OR (kind='worker-documents' AND owner_id='daily_model_schedule') "
                 "OR (kind='taste-controls' AND owner_id='rec_selection_paused') "
                 "OR (kind='recommendation-preparation' AND owner_id='content_preparation_full')")
    conn.execute('DROP TABLE rec_model_selection_runs')


def validate(conn):
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='rec_model_selection_runs'").fetchone():
        raise MigrationError('Retired model selection storage remains')


def collect(conn):
    """Reclaim only the retired owner's immutable files after SQLite commits."""
    root = file_paths.directory(conn, 'model-run-artifacts')
    if root.is_symlink() or not root.is_dir():
        return
    with file_collection.collector(root) as available:
        if available:
            for path in file_collection.walk_entries(root, max_depth=2):
                if path and file_paths.document_record_id(path) is not None:
                    fao.delete(path)
