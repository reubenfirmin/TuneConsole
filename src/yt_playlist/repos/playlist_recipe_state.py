"""Saved recipe and canvas fields on a playlist scope."""
import json
import uuid

from yt_playlist.core import collection_recovery, playlist_recipe_policy
from yt_playlist.repos import collection_documents
from yt_playlist.repos import append_work
from yt_playlist.repos import collection_recovery_epoch
from yt_playlist.repos import taste_axes
from yt_playlist.repos.state_document_files import RECIPES

PREFIXES = {'recipes': 'recipe', 'canvases': 'canvas'}
REFERENCE = ('recovery_filename', 'recovery_digest', 'recovery_bytes')
HEADER = ('id', 'revision', 'created_at', *REFERENCE)
RECIPE_FIELDS = (*playlist_recipe_policy.FIELDS, 'facets')


def reserve_identity(conn, scope, prefix):
    identity = conn.execute(f'SELECT {prefix}_id FROM playlist_scopes WHERE id=?', (scope,)).fetchone()[0]
    if identity is None:
        max_scope = conn.execute(f'SELECT COALESCE(MAX({prefix}_id), 0) FROM playlist_scopes').fetchone()[0]
        max_write = conn.execute(
            'SELECT COALESCE(MAX(CAST(owner_id AS INTEGER)), 0) FROM collection_file_writes WHERE kind=?',
            (f'playlist-{prefix}',),
        ).fetchone()[0]
        identity = max(max_scope, max_write) + 1
        conn.execute(f'UPDATE playlist_scopes SET {prefix}_id=? WHERE id=?', (identity, scope))
    return identity


def header(conn, scope, prefix):
    fields = HEADER + (playlist_recipe_policy.FIELDS if prefix == 'recipe' else ())
    columns = ','.join(f'{prefix}_{field} AS {field}' for field in fields)
    row = conn.execute(f'SELECT {columns} FROM playlist_scopes '
                        f'WHERE playlist_scopes.id=? AND {prefix}_revision IS NOT NULL', (scope,)).fetchone()
    if row is None:
        return None
    return {**dict(row), **({'facets': RECIPES.read(conn, f'facets:{scope}')} if prefix == 'recipe' else {})}


def facets(conn, value, selections):
    rows = [(kind, position, taste_axes.identity(conn, axis, create=True), label)
            for kind, position, axis, label in selections]
    return (*(value.get(field) for field in playlist_recipe_policy.FIELDS), rows)


def current_facets(conn, facets):
    return [tuple(item) for item in conn.execute("""
        SELECT f.value->>0,
               CASE a.kind WHEN 'genre' THEN coalesce(g.redirect_key,a.genre_key)
                    WHEN 'family' THEN a.family_key WHEN 'unresolved_genre' THEN a.value ELSE f.value->>3 END
        FROM json_each(?) f LEFT JOIN taste_axes a ON a.id=f.value->>2
        LEFT JOIN genre_catalog g ON g.key=a.genre_key
        ORDER BY f.key
    """, (json.dumps(facets),))]


def publish(conn, scope, prefix, identity, revision, created_at, reference, fields=()):
    before = collection_recovery_epoch.references(conn, 'playlist_scopes', 'id=?', (scope,))
    columns = HEADER[1:] + (playlist_recipe_policy.FIELDS if prefix == 'recipe' else ())
    assignments = ','.join(f'{prefix}_{field}=?' for field in columns)
    updated = conn.execute(f'UPDATE playlist_scopes SET {assignments} WHERE id=? AND {prefix}_id=?',
                           (revision, created_at, *reference, *(fields[:-1] if prefix == 'recipe' else fields), scope, identity))
    if not updated.rowcount:
        raise ValueError('Saved playlist identity changed during publication')
    if prefix == 'recipe':
        RECIPES.write(conn, f'facets:{scope}', fields[-1])
    if before != collection_recovery_epoch.references(conn, 'playlist_scopes', 'id=?', (scope,)):
        collection_recovery_epoch.changed(conn)


def created_ats(conn, prefix):
    return dict(conn.execute(f'SELECT id,{prefix}_created_at FROM playlist_scopes '
                             f'WHERE {prefix}_revision IS NOT NULL'))


def save(conn, scope, value, created_at):
    fields = facets(conn, value, playlist_recipe_policy.facets(value))
    identity = reserve_identity(conn, scope, 'recipe')
    recipe, append = append_work.prepare(value)
    reference = collection_documents.publish(conn, 'playlist-recipe', identity, recipe)
    publish(conn, scope, 'recipe', identity, uuid.uuid4().hex, created_at, reference, fields)
    append_work.install(conn, scope, append)


@collection_recovery.pinned_read
def load(conn, scope):
    row = header(conn, scope, 'recipe')
    if row is None:
        return None
    value = collection_recovery.read(*(row[field] for field in REFERENCE), kind='playlist-recipe', owner=row['id'])
    playlist_recipe_policy.project(value, row, current_facets(conn, row['facets']))
    if 'tv_refill' in value:
        append_work.project(value, append_work.entries(conn, scope))
    return value


def save_canvas(conn, scope, state, created_at):
    if state is not None and not isinstance(state, str):
        raise ValueError('A saved canvas requires its serialized text')
    identity = reserve_identity(conn, scope, 'canvas')
    reference = collection_documents.publish(conn, 'playlist-canvas', identity, state)
    publish(conn, scope, 'canvas', identity, uuid.uuid4().hex, created_at, reference)


@collection_recovery.pinned_read
def load_canvas(conn, scope):
    row = header(conn, scope, 'canvas')
    return (collection_recovery.read(*(row[field] for field in REFERENCE), kind='playlist-canvas', owner=row['id'])
            if row else None)
