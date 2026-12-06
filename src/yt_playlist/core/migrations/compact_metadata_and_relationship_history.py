"""Compact repeated provider selection history and superseded YouTube version groups."""
from yt_playlist.repos import metadata_history, recording_relationships

NAME = 'compact_metadata_and_relationship_history'


def install(conn, _context):
    metadata_history.compact_provider_history(conn)
    recording_relationships.prune_superseded_youtube_version_groups(conn)


def validate(conn):
    pass
