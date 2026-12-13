"""Resolve existing genre identities without guessing from spelling or family.

Display names, stable keys and registered aliases are independent evidence. A
collision between them is ambiguous, even when one happens to be an exact key.
Only explicit user additions create identities; provider labels never do.
"""
from yt_playlist.util.genre_catalog import normalize

_ASCII_LOWER = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')


def seed_catalog(conn):
    """Make verified identities available before preferences or metadata arrive."""
    from yt_playlist.util import genre_catalog
    records, labels = genre_catalog.catalog()
    conn.executemany('INSERT INTO genre_family(key,name) VALUES (?,?) ON CONFLICT DO NOTHING',
                     list(genre_catalog.family_labels().items()))
    conn.executemany('INSERT INTO genre_catalog(key,name,family_key,source,family_source,description) '
                     'VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                     [(r['key'],r['name'],r['family'],r['source'],r['family_source'],r.get('description',''))
                      for r in records.values()])
    conn.executemany('INSERT INTO genre_alias(label_key,label,genre_key,source) VALUES (?,?,?,?) ON CONFLICT DO NOTHING',
                     [(key,label,genre,source) for key,(genre,label,source) in labels.items()])


def resolve(conn, label):
    if label is None or label == '':
        return None, None
    if not isinstance(label, str):
        raise ValueError('A genre label must be text or null')
    matches = matching_keys(conn, label, normalize(label))
    if len(matches) == 1:
        return matches.pop(), None
    return None, 'ambiguous_genre' if matches else 'unknown_genre'


def prepare_metadata_value(conn, field, value, *, unit=None):
    from yt_playlist.core import metadata_values
    prepared = metadata_values.prepare_value(field, value, unit=unit)
    if field == 'genre' and prepared.kind == 'value':
        genre, reason = resolve(conn, value)
        return metadata_values.Value(prepared.kind, text=value, genre_key=genre, resolution_reason=reason)
    return prepared


def matching_keys(conn, label, normalized):
    return {row[0] for row in conn.execute(
        'WITH matches(key) AS (SELECT key FROM genre_catalog WHERE key=? OR name=? COLLATE NOCASE '
        'UNION SELECT genre_key FROM genre_alias WHERE label_key=? OR label=? COLLATE NOCASE) '
        'SELECT COALESCE(c.redirect_key,c.key) FROM matches m JOIN genre_catalog c ON c.key=m.key',
        (label, label, normalized, label))}


def current_key(conn, key):
    row = conn.execute('SELECT redirect_key FROM genre_catalog WHERE key=? AND redirect_key IS NOT NULL', (key,)).fetchone()
    return row[0] if row else key


def family(conn, label):
    """Database family membership follows current canonical identity edits."""
    key, reason = resolve(conn, label)
    if key is not None:
        row = conn.execute('SELECT family_key FROM genre_catalog WHERE key=?', (key,)).fetchone()
        return row[0] or 'other:' + key
    if reason == 'ambiguous_genre':
        return 'other:' + normalize(label)
    from yt_playlist.util import genre_family_data
    return genre_family_data.family(label)


def feature_axes(conn, labels):
    """Resolve a bounded set with the same collision and redirect rules as resolve."""
    return axes_from_matches(axis_matches(conn, labels))


def axis_matches(conn, labels):
    """Detach bounded current identity/family candidates without choosing a match."""
    labels = list(dict.fromkeys(label for label in labels if label))
    if any(not isinstance(label, str) for label in labels):
        raise ValueError('A genre label must be text or null')
    return axis_match_rows(conn, [(label, normalize(label)) for label in labels])


def axis_match_rows(conn, labels):
    """Read canonical identity/family candidates for supplied label/normalized pairs."""
    if not labels:
        return {}
    wanted = ','.join('(?,?)' for _ in labels)
    # Filter unindexed display labels once before joining the requested labels.
    rows = conn.execute('WITH wanted(label,normalized) AS (VALUES ' + wanted + '),'
        'names AS MATERIALIZED (SELECT name,key FROM genre_catalog '
        'WHERE name COLLATE NOCASE IN (SELECT label FROM wanted)),'
        'aliases AS MATERIALIZED (SELECT label,genre_key FROM genre_alias '
        'WHERE label COLLATE NOCASE IN (SELECT label FROM wanted)),matches AS ('
        'SELECT w.label,c.key genre_key FROM wanted w JOIN genre_catalog c ON c.key=w.label '
        'UNION SELECT w.label,c.key FROM wanted w JOIN names c ON c.name=w.label COLLATE NOCASE '
        'UNION SELECT w.label,a.genre_key FROM wanted w JOIN genre_alias a ON a.label_key=w.normalized '
        'UNION SELECT w.label,a.genre_key FROM wanted w JOIN aliases a ON a.label=w.label COLLATE NOCASE) '
        'SELECT m.label,c.key,c.family_key FROM matches m '
        'CROSS JOIN genre_catalog d ON d.key=m.genre_key '
        'CROSS JOIN genre_catalog c ON c.key=COALESCE(d.redirect_key,d.key)',
        [value for pair in labels for value in pair]).fetchall()
    matches = {label: {} for label, _ in labels}
    for label, key, family_key in rows:
        matches[label][key] = family_key
    return matches


def build_axis_index(catalog_rows, alias_rows):
    """Index genre_catalog and genre_alias with exact SQLite COLLATE NOCASE and redirect rules."""
    by_key = {}
    redirects = {}
    for key, name, family_key, redirect_key in catalog_rows:
        by_key[key] = (name, family_key)
        if redirect_key is not None:
            redirects[key] = redirect_key
    exact_key = {}
    by_name = {}
    by_alias_key = {}
    by_alias_label = {}
    for key, (name, _family) in by_key.items():
        target = redirects.get(key, key)
        target_info = by_key.get(target)
        if target_info is None:
            continue
        entry = (target, target_info[1])
        exact_key.setdefault(key, []).append(entry)
        by_name.setdefault(name.translate(_ASCII_LOWER), []).append(entry)
    for label_key, label, genre_key in alias_rows:
        target = redirects.get(genre_key, genre_key)
        target_info = by_key.get(target)
        if target_info is None:
            continue
        entry = (target, target_info[1])
        by_alias_key.setdefault(label_key, []).append(entry)
        by_alias_label.setdefault(label.translate(_ASCII_LOWER), []).append(entry)
    return (
        {k: tuple(dict.fromkeys(v)) for k, v in exact_key.items()},
        {k: tuple(dict.fromkeys(v)) for k, v in by_name.items()},
        {k: tuple(dict.fromkeys(v)) for k, v in by_alias_key.items()},
        {k: tuple(dict.fromkeys(v)) for k, v in by_alias_label.items()},
    )


def lookup_axis_matches(index, labels):
    if not labels:
        return {}
    exact_key, by_name, by_alias_key, by_alias_label = index
    matches = {}
    for label, normalized in labels:
        folded = label.translate(_ASCII_LOWER)
        choices = matches.setdefault(label, {})
        for target, family_key in exact_key.get(label, ()):
            choices[target] = family_key
        for target, family_key in by_name.get(folded, ()):
            choices[target] = family_key
        for target, family_key in by_alias_key.get(normalized, ()):
            choices[target] = family_key
        for target, family_key in by_alias_label.get(folded, ()):
            choices[target] = family_key
    return matches


def axes_from_matches(matches):
    from yt_playlist.util import genre_family_data
    result = {}
    for label, choices in matches.items():
        if len(choices) == 1:
            key, family_key = next(iter(choices.items()))
            result[label] = family_key or 'other:' + key, key
        else:
            result[label] = ('other:' + normalize(label) if choices else genre_family_data.family(label)), None
    return result


def add_custom(conn, label):
    """Admit a deliberate custom preference, preserving an existing identity."""
    if not isinstance(label, str) or not label.strip() or len(label.encode()) > 1024:
        raise ValueError('A custom genre requires 1..1024 bytes of nonblank text')
    key, reason = resolve(conn, label)
    if reason == 'ambiguous_genre':
        raise ValueError('Ambiguous genre label: ' + label)
    if key is not None:
        return key
    key = normalize(label)
    if not key:
        raise ValueError('A custom genre requires a nonempty identity')
    if conn.execute('SELECT 1 FROM genre_catalog WHERE key=?', (key,)).fetchone():
        raise ValueError('Custom genre key collides with an existing identity: ' + label)
    conn.execute("INSERT INTO genre_catalog(key,name,source) VALUES (?,?,'custom')", (key, label))
    conn.execute("INSERT INTO genre_alias(label_key,label,genre_key,source) VALUES (?,?,?,'custom')",
                 (key, label, key))
    return key
