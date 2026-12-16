"""Store taste axes and translate legacy tokens at the API boundary."""
import math

from yt_playlist.repos import genre_identity
from yt_playlist.util import genre_catalog

GRADUATIONS = 'taste_axis_graduations'
GRADUATION_SERIAL = 'taste_axis_graduation_high_water'

def identity(conn, token, *, create=False):
    if not isinstance(token, str) or not token:
        raise ValueError('A taste axis requires a nonempty token')
    kind, genre, family, value, reason = 'other', None, None, token, None
    if token.startswith(('genre:', 'family:')):
        label = token.split(':', 1)[1]
        # Legacy genre:<family> bars mean a broad family, even when a specific
        # genre has the same name. Preserve that established interpretation.
        if conn.execute('SELECT 1 FROM genre_family WHERE key=?',(label,)).fetchone():
            kind, family, value = 'family', label, None
        else:
            genre, reason = genre_identity.resolve(conn, label)
            if genre is None and reason == 'unknown_genre' and create:
                records, labels = genre_catalog.catalog()
                verified = labels.get(genre_catalog.normalize(label))
                if verified:
                    record = records[verified[0]]
                    family_key = record['family']
                    if family_key:
                        conn.execute('INSERT INTO genre_family(key,name) VALUES (?,?) ON CONFLICT DO NOTHING',
                                     (family_key, family_key.title()))
                    conn.execute('INSERT INTO genre_catalog(key,name,family_key,source) VALUES (?,?,?,?) '
                                 'ON CONFLICT DO NOTHING',
                                 (verified[0], record['name'], family_key, 'catalog'))
                    genre, reason = genre_identity.resolve(conn, verified[0])
            if genre is not None:
                kind, value = 'genre', None
            else:
                kind, value = 'unresolved_genre', label
    fields = (kind, genre, family, value)
    row = conn.execute('SELECT id FROM taste_axes WHERE kind=? AND genre_key IS ? '
                       'AND family_key IS ? AND value IS ?', fields).fetchone()
    if row:
        return row[0]
    if not create:
        return None
    return conn.execute('INSERT INTO taste_axes(kind,genre_key,family_key,value,resolution_reason) '
                        'VALUES (?,?,?,?,?)', (*fields, reason)).lastrowid


def token_expression():
    # IDs stay stable when display names or aliases change. Existing callers
    # consume stable genre keys and family keys through their token boundary.
    return ("CASE a.kind WHEN 'genre' THEN 'genre:'||a.genre_key "
            "WHEN 'family' THEN 'genre:'||a.family_key "
            "WHEN 'unresolved_genre' THEN 'genre:'||a.value ELSE a.value END")


def record_graduation(conn, axis, source, score, factor, weight, at):
    if not isinstance(source, str) or not source:
        raise ValueError('A graduation event requires a nonempty source')
    for number in (score, factor, weight, at):
        if type(number) not in (int, float) or not math.isfinite(number):
            raise ValueError('A graduation event requires finite numeric values')
    reference = identity(conn, axis, create=True)
    conn.execute(
        f'INSERT INTO {GRADUATIONS}(axis_id,source,score,factor,new_weight,created_at) '
        'VALUES (?,?,?,?,?,?)',
        (reference, source, float(score), float(factor), float(weight), float(at)),
    )
