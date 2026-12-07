"""Read exact object definitions from the connection's installed schema."""
from yt_playlist.repos.sql import in_placeholders


def catalog_rows(conn, names=None):
    projection = 'SELECT name,type,sql FROM main.sqlite_schema'
    if names is None:
        return tuple(conn.execute(projection).fetchall())
    parameters = tuple(dict.fromkeys(names))
    if not parameters:
        return ()
    slots = in_placeholders(parameters)
    return tuple(conn.execute(f'{projection} WHERE name IN ({slots})', parameters).fetchall())
