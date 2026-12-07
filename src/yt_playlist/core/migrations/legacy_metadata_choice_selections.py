"""Current observation pointers for metadata explicitly chosen on a track."""
import re


def select(conn, entry, field, observation):
    conn.execute('UPDATE track_sources SET choice_observations=json_patch(choice_observations,json_object(?,?)) '
                 'WHERE id=?', (field, observation, entry))


def get(conn, entry, field):
    return conn.execute('SELECT o.* FROM track_sources s JOIN metadata_observations o '
                        'ON o.id=(s.choice_observations->>?) WHERE s.id=?', (field, entry)).fetchone()


def rows(conn, entry):
    return conn.execute('SELECT o.* FROM track_sources s,json_each(s.choice_observations) c '
                        'JOIN metadata_observations o ON o.id=c.atom WHERE s.id=?', (entry,))
