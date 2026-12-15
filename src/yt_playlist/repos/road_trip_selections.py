"""Ordered recipe selections with the captured label and its identity."""
import json

from yt_playlist.core.artist_policy import token


def project_many(conn, selections_by_id):
    """Project all recipe selections in two batched SQL queries instead of per-recipe N+1."""
    if not selections_by_id:
        return {}
    payload_docs = []
    results = {}
    for recipe_id, doc in selections_by_id.items():
        data = doc if isinstance(doc, dict) else {}
        res = {'artists': [], 'genres': [], 'broad_genres': [], 'blacklist_genres': []}
        if source := data.get('song_source'):
            res['song_source'] = source
        results[recipe_id] = res
        payload_docs.append({'id': recipe_id, 'artists': data.get('artists') or [], 'genres': data.get('genres') or []})
    encoded = json.dumps(payload_docs)
    artist_rows = conn.execute("""
        SELECT CAST(d.value->>'$.id' AS INTEGER) AS recipe_id,
               coalesce(a.name, j.value->>'$.label') AS label,
               CASE WHEN a.provisional=0 THEN a.id END AS identity,
               (SELECT min(p.provider_id) FROM artist_provider_ids p
                WHERE p.artist_id=a.id AND p.provider='youtube') AS browse
        FROM json_each(?) d,
             json_each(d.value, '$.artists') j
        LEFT JOIN artists stored ON stored.id=j.value->>'$.artist_id'
        LEFT JOIN artists a ON a.id=coalesce(stored.redirect_artist_id,stored.id)
        ORDER BY recipe_id, j.key
    """, (encoded,)).fetchall()
    by_recipe_rows = {}
    for recipe_id, label, identity, browse in artist_rows:
        res = results[recipe_id]
        res['artists'].append(label)
        by_recipe_rows.setdefault(recipe_id, []).append((label, identity, browse))
    for recipe_id, items in by_recipe_rows.items():
        if any(identity is not None for _, identity, _ in items):
            results[recipe_id]['artist_refs'] = {
                (token(identity) if identity is not None else label): {'name': label, 'browse_id': browse}
                for label, identity, browse in items
            }
    genre_rows = conn.execute("""
        SELECT CAST(d.value->>'$.id' AS INTEGER) AS recipe_id,
               j.value->>'$.role' AS role,
               coalesce(c.name, j.value->>'$.label') AS label
        FROM json_each(?) d,
             json_each(d.value, '$.genres') j
        LEFT JOIN genre_catalog stored ON stored.key=j.value->>'$.genre_key'
        LEFT JOIN genre_catalog c ON c.key=coalesce(stored.redirect_key,stored.key)
        ORDER BY recipe_id, j.key
    """, (encoded,)).fetchall()
    for recipe_id, role, label in genre_rows:
        target = ('genres' if role == 'include' else 'broad_genres' if role == 'broad' else 'blacklist_genres')
        results[recipe_id][target].append(label)
    return results


def project(conn, selections):
    artist_rows = conn.execute("""
        SELECT coalesce(a.name,j.value->>'$.label'),
               CASE WHEN a.provisional=0 THEN a.id END,
               (SELECT min(p.provider_id) FROM artist_provider_ids p
                WHERE p.artist_id=a.id AND p.provider='youtube')
        FROM json_each(?,'$.artists') j
        LEFT JOIN artists stored ON stored.id=j.value->>'$.artist_id'
        LEFT JOIN artists a ON a.id=coalesce(stored.redirect_artist_id,stored.id)
        ORDER BY j.key
    """, (selections,)).fetchall()
    result = {'artists': [row[0] for row in artist_rows], 'genres': [], 'broad_genres': [], 'blacklist_genres': []}
    if source := json.loads(selections).get('song_source'):
        result['song_source'] = source
    if any(identity is not None for _, identity, _ in artist_rows):
        result['artist_refs'] = {token(identity) if identity is not None else name:
                                 {'name': name, 'browse_id': browse} for name, identity, browse in artist_rows}
    for role, label in conn.execute("""
        SELECT j.value->>'$.role',coalesce(c.name,j.value->>'$.label')
        FROM json_each(?,'$.genres') j
        LEFT JOIN genre_catalog stored ON stored.key=j.value->>'$.genre_key'
        LEFT JOIN genre_catalog c ON c.key=coalesce(stored.redirect_key,stored.key)
        ORDER BY j.key
    """, (selections,)):
        target = ('genres' if role == 'include' else 'broad_genres' if role == 'broad' else 'blacklist_genres')
        result[target].append(label)
    return result
