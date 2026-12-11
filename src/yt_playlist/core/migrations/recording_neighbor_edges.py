"""Install one mutable, undirected sparse graph for current recording neighbors."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'recording_neighbor_edges'
OWNERS = (NAME, 'ix_recording_neighbor_b')
TABLE = '''CREATE TABLE recording_neighbor_edges (
    recording_a_id INTEGER NOT NULL REFERENCES recordings(id),
    recording_b_id INTEGER NOT NULL REFERENCES recordings(id),
    likeness REAL NOT NULL CHECK(likeness BETWEEN 0 AND 1),
    evidence_support REAL NOT NULL CHECK(evidence_support BETWEEN 0 AND 1),
    input_digest BLOB NOT NULL CHECK(length(input_digest)=32),
    scored_at REAL NOT NULL,
    PRIMARY KEY(recording_a_id,recording_b_id),
    CHECK(recording_a_id<recording_b_id)
) WITHOUT ROWID'''
BY_B = ('CREATE INDEX ix_recording_neighbor_b '
        'ON recording_neighbor_edges(recording_b_id)')


def install(conn, _context):
    conn.execute(TABLE)
    conn.execute(BY_B)


def validate(conn):
    if set(definitions(conn, OWNERS)) != set(OWNERS):
        raise MigrationError('Recording neighbor storage is missing')
