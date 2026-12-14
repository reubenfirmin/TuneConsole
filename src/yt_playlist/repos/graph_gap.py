"""Current gap predicate shared by enrichment and listening exposure."""
from yt_playlist.repos.state_document_files import WORKERS


def members_sql(conn=None):
    return '''SELECT m.recording_id FROM group_members m
        JOIN taste_groups g ON g.id=m.group_id
        WHERE g.name IS NOT NULL'''


def endpoints_sql():
    return '''SELECT recording_a_id AS recording_id FROM recording_neighbor_edges
        UNION SELECT recording_b_id FROM recording_neighbor_edges'''


def ready_sql(conn=None):
    # One edge is not a published graph. The groomer sets this after its first
    # complete catalog sweep; subsequent local revisions keep the graph live.
    if conn is not None and WORKERS.available(conn):
        return '1' if WORKERS.read(conn, 'graph_initial_sweep_complete') == '1' else '0'
    return ("EXISTS (SELECT 1 FROM collection_file_writes "
            "WHERE kind='worker-documents' AND owner_id='graph_initial_sweep_complete' "
            "AND file_status='ready')")


def sql(alias='t', *, conn=None):
    """Identify a recording with no usable group or no edge after graph publication.

    The first sweep can publish edges incrementally. Until the whole catalog
    has been visited, existing group members keep their ordinary serving route.
    """
    recording = f'{alias}.recording_id'
    return f'''(
        NOT EXISTS (SELECT 1 FROM ({members_sql(conn)}) m WHERE m.recording_id={recording})
        OR ({ready_sql(conn)}
            AND NOT EXISTS (
                SELECT 1 FROM recording_neighbor_edges e
                WHERE e.recording_a_id={recording} OR e.recording_b_id={recording}
            ))
    )'''
