"""Normalize installed bodies before any earlier upgrade has to read them."""
from pathlib import Path

from .. import fao, file_collection, file_paths, playlist_backup_paths
from ..sqlite_lifecycle import database_path
from yt_playlist.repos.state_document_files import OWNERS

DOMAINS = ('collections', 'recommendations', 'profiles', 'embeddings', 'vibe-models',
           'vibe-provenance', 'descriptions', 'metadata-runtime', 'metadata', 'evidence',
           'onboarding', 'playback-feedback', 'served', 'wiki', 'groups', *OWNERS)
EXTRA = {'playback-feedback': ('sequence', 'format'), 'onboarding': ('progress',),
         'evidence': ('.retention-inventory', '.retention-retirements')}


def convert(path, *, durable=False):
    source = fao.read_asset(path)
    if not source.info.compressed:
        source.durable = durable
        fao.write(path, source)


def upgrade(conn):
    name = database_path(conn)
    if not name:
        return
    database = Path(name).resolve()
    for domain in DOMAINS:
        root = database.with_name(database.name + '.' + domain)
        if root.is_symlink():
            continue
        for path in file_collection.walk_entries(root):
            if not path or path.suffix not in ('.json', '.bin'):
                continue
            # These bodies get new names during conversion. Compress them once
            # on the way to their destination instead of rewriting both copies.
            if domain in ('evidence', 'profiles') and file_paths.is_hex_id(path.stem, 64):
                continue
            if domain == 'metadata-runtime' and not path.is_relative_to(root / 'by-id'):
                continue
            convert(path, durable=domain == 'collections' and path.is_relative_to(root / 'backups'))
        for entry in EXTRA.get(domain, ()):
            path = root / entry
            if path.is_file() and not path.is_symlink():
                convert(path)
    # These two directories can be shared. Only touch this database's files.
    samples = database.parent / 'sample-attributes'
    for filename, in conn.execute('SELECT filename FROM sample_attributes'):
        path = Path(filename)
        if path.is_relative_to(samples) and path.resolve() == path and path.is_file():
            convert(path)
    backups = database.parent / 'backups'
    for owner, in conn.execute("SELECT owner_id FROM collection_file_writes WHERE kind='playlist-backup'"):
        path = playlist_backup_paths.record_path(backups, owner)
        if path.resolve() == path and path.is_file():
            convert(path, durable=True)
