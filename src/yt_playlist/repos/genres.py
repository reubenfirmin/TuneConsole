"""Canonical genre identities, sourced labels, and the user's enabled vocabulary."""
from contextlib import contextmanager
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.repos import genre_identity, recording_library
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.core.sql import chunked, in_placeholders

_DEFAULT_AXIS_MATCH_ROWS = genre_identity.axis_match_rows


def require_valid_redirect(conn, key, redirect_key, *, previous_key=None):
    old_key = key if previous_key is None else previous_key
    existing = conn.execute('SELECT redirect_key FROM genre_catalog WHERE key=?', (old_key,)).fetchone()
    if existing is not None and existing[0] is not None and (redirect_key is None or old_key != key):
        raise sqlite3.IntegrityError('Genre redirects must point directly to a current identity')
    if redirect_key is not None and conn.execute(
        'SELECT 1 FROM genre_catalog WHERE (key=? AND redirect_key IS NOT NULL) OR redirect_key=?',
        (redirect_key, old_key),
    ).fetchone():
        raise sqlite3.IntegrityError('Genre redirects must point directly to a current identity')


def require_no_retained_redirect(conn, key):
    if conn.execute('SELECT 1 FROM genre_catalog WHERE key=? AND redirect_key IS NOT NULL', (key,)).fetchone():
        raise sqlite3.IntegrityError('Genre merge lineage is retained')


class GenreRepo(Repo):
    @contextmanager
    def transaction(self):
        with self._lock:
            with self.conn.atomic(join=True):
                yield

    @snapshot_read
    def taxonomy_facts(self):
        families = dict(self.conn.execute('SELECT key,name FROM genre_family'))
        redirects = self._redirects()
        return {'families': families, 'redirects': redirects,
                'aliases': [tuple(row) for row in self.conn.execute('SELECT genre_key,label,source FROM genre_alias')],
                'genres': [tuple(row) for row in self.conn.execute(
                    'SELECT key,name,family_key FROM genre_catalog ORDER BY key')]}

    @lookup_read
    def axis_matches(self, labels):
        if not labels:
            return {}
        source = getattr(self._store, '_evidence_source', self._store)
        db_epoch = getattr(source, 'db_epoch', None)
        if (genre_identity.axis_match_rows is not _DEFAULT_AXIS_MATCH_ROWS
                or not getattr(self.conn, '_is_reader', False)
                or db_epoch is None
                or db_epoch(self.conn) is None):
            return genre_identity.axis_match_rows(self.conn, labels)
        index = self._epoch_cached(
            '_genre_axis_index_cache',
            ('genre_catalog', 'genre_alias'),
            lambda: genre_identity.build_axis_index(
                self.conn.execute('SELECT key,name,family_key,redirect_key FROM genre_catalog').fetchall(),
                self.conn.execute('SELECT label_key,label,genre_key FROM genre_alias').fetchall(),
            ),
        )
        return genre_identity.lookup_axis_matches(index, labels)

    @lookup_read
    def family_members(self, families):
        """Current, unretired genre identities in display-name order per family."""
        families = list(dict.fromkeys(families))
        result = {family: [] for family in families}
        for page in chunked(families):
            for family, key in self.conn.execute(
                    'SELECT c.family_key,c.key FROM genre_catalog c WHERE c.family_key IN ('
                    + in_placeholders(page) + ') '
                    'AND c.redirect_key IS NULL '
                    'ORDER BY c.name COLLATE NOCASE', page):
                result[family].append(key)
        return result

    @lookup_read
    def genre_name(self, key):
        row = self.conn.execute('SELECT name FROM genre_catalog WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    @lookup_read
    def label_matches(self, label, normalized):
        return genre_identity.matching_keys(self.conn, label, normalized)

    @synchronized
    def insert_custom(self, key, name):
        self.conn.execute("INSERT INTO genre_catalog(key,name,source) VALUES (?,?,'custom')", (key, name))
        self.conn.execute("INSERT INTO genre_alias(label_key,label,genre_key,source) VALUES (?,?,?,'custom')",
                          (key, name, key))

    @snapshot_read
    def matcher_facts(self):
        redirects, enabled, labels = self._epoch_cached(
            '_genre_matcher_facts_cache',
            ('genre_catalog', 'genre_alias'),
            self._load_matcher_facts,
        )
        return {'redirects': dict(redirects), 'enabled': dict(enabled), 'labels': list(labels)}

    def _load_matcher_facts(self):
        redirects = tuple(self._redirects().items())
        enabled = tuple(self.conn.execute(
            'SELECT key,name FROM genre_catalog WHERE enabled=1 AND redirect_key IS NULL'))
        labels = tuple(tuple(row) for row in self.conn.execute(
            'SELECT name,key FROM genre_catalog UNION ALL SELECT key,key FROM genre_catalog '
            'UNION ALL SELECT label,genre_key FROM genre_alias'))
        return redirects, enabled, labels

    @lookup_read
    def catalog_state(self):
        state = dict(self.conn.execute('SELECT initialized,catalog_revision,has_default_baseline '
                                       'FROM genre_catalog_state WHERE id=1').fetchone())
        return {'initialized': bool(state['initialized']), 'revision': state['catalog_revision'],
                'defaults': [row[0] for row in self.conn.execute(
                    'SELECT genre_name FROM genre_default_baseline WHERE catalog_id=1 ORDER BY genre_name')]
                if state['has_default_baseline'] else None}

    @synchronized
    def seed_catalog(self, records, labels, families):
        redirects = self._redirects()
        self.conn.executemany(
            "INSERT INTO genre_family(key,name) VALUES (?,?) ON CONFLICT(key) DO NOTHING", list(families.items()))
        self.conn.executemany(
            "INSERT INTO genre_catalog(key,name,family_key,source,family_source,description) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
            "family_key=CASE WHEN genre_catalog.family_source='custom' THEN genre_catalog.family_key "
            "ELSE COALESCE(genre_catalog.family_key,excluded.family_key) END,source=excluded.source,"
            "family_source=CASE WHEN genre_catalog.family_source='custom' THEN 'custom' "
            "ELSE excluded.family_source END,description=excluded.description",
            [(r['key'], r['name'], r['family'], r['source'], r['family_source'], r.get('description', ''))
             for r in records.values()])
        self.conn.execute("DELETE FROM genre_alias WHERE source != 'custom'")
        self.conn.executemany(
            "INSERT INTO genre_alias(label_key,label,genre_key,source) VALUES (?,?,?,?) ON CONFLICT(label_key) DO NOTHING",
            [(key, label, redirects.get(genre, genre), source)
             for key, (genre, label, source) in labels.items()])

    @synchronized
    def set_family(self, key, family_key):
        with self.conn.atomic(join=True):
            return self.conn.execute(
                "UPDATE genre_catalog SET family_key=?,family_source='custom' WHERE key=?",
                (family_key, key)).rowcount

    def _redirects(self):
        return dict(self.conn.execute('SELECT key,redirect_key FROM genre_catalog WHERE redirect_key IS NOT NULL'))

    @synchronized
    def configure_preferences(self, enabled, default_keys):
        self.conn.execute('UPDATE genre_catalog SET enabled=0 WHERE enabled=1')
        self.conn.executemany(
            "UPDATE genre_catalog SET preference_origin='default' "
            "WHERE key=? AND preference_origin IS NULL AND redirect_key IS NULL",
            [(key,) for key in default_keys])
        self.conn.executemany('UPDATE genre_catalog SET enabled=1,preference_origin=COALESCE(preference_origin,?) '
                              'WHERE key=? AND redirect_key IS NULL', [(origin, key) for key, origin in enabled])

    @synchronized
    def save_catalog_state(self, *, initialized, revision, defaults):
        self.conn.execute('UPDATE genre_catalog_state SET initialized=?,catalog_revision=?,has_default_baseline=? '
                          'WHERE id=1', (int(initialized), revision, int(defaults is not None)))
        self.conn.execute('DELETE FROM genre_default_baseline WHERE catalog_id=1')
        if defaults is not None:
            self.conn.executemany('INSERT INTO genre_default_baseline(catalog_id,genre_name) VALUES (1,?)',
                                  [(name,) for name in sorted(set(defaults))])

    @lookup_read
    def get_genre_whitelist(self) -> list:
        names = self._epoch_cached(
            '_genre_whitelist_cache',
            ('genre_catalog',),
            lambda: tuple(sorted(
                (r["name"] for r in self.conn.execute(
                    'SELECT name FROM genre_catalog WHERE enabled=1 AND redirect_key IS NULL')),
                key=str.lower,
            )),
        )
        return list(names)

    @lookup_read
    def saved_preferences(self):
        return dict(self.conn.execute(
            'SELECT key,enabled FROM genre_catalog WHERE preference_origin IS NOT NULL'))

    @synchronized
    def replace_preferences(self, keys, *, origin):
        self.conn.execute('UPDATE genre_catalog SET enabled=0,preference_origin=? WHERE preference_origin IS NOT NULL',
                          (origin,))
        self.conn.executemany('UPDATE genre_catalog SET enabled=1,preference_origin=? WHERE key=?',
                              [(origin, key) for key in keys])

    @synchronized
    def save_preference(self, key, *, enabled, origin):
        self.conn.execute('UPDATE genre_catalog SET enabled=?,preference_origin=? WHERE key=?',
                          (int(enabled), origin, key))

    @snapshot_read
    def all_genres(self) -> list:
        """Every distinct non-blank genre we've collected, case-insensitively alpha-sorted."""
        names = self._epoch_cached(
            '_all_genres_cache',
            ('recordings', 'genre_catalog'),
            self._load_all_genres,
        )
        return list(names)

    def _load_all_genres(self) -> tuple[str, ...]:
        rows = self.conn.execute(f"""
            WITH raw_genres AS (
                SELECT DISTINCT r.effective_genre_key, r.effective_unresolved_genre
                FROM recordings r
                WHERE r.redirect_recording_id IS NULL
                  AND {recording_library.IN_LIBRARY_SQL}
                  AND (r.effective_genre_key IS NOT NULL OR NULLIF(r.effective_unresolved_genre, '') IS NOT NULL)
            )
            SELECT DISTINCT COALESCE(g.name, raw.effective_unresolved_genre) AS genre
            FROM raw_genres raw
            LEFT JOIN genre_catalog d ON d.key=raw.effective_genre_key
            LEFT JOIN genre_catalog g ON g.key=COALESCE(d.redirect_key, raw.effective_genre_key)
            WHERE COALESCE(g.name, raw.effective_unresolved_genre) IS NOT NULL
              AND COALESCE(g.name, raw.effective_unresolved_genre) <> ''
        """).fetchall()
        return tuple(sorted((r["genre"] for r in rows), key=str.lower))
