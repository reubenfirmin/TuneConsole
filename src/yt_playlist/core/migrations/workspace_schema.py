"""Schemas compiled into empty SQLite images for private application work.

Regenerate workspaces.json with:
    uv run python scripts/export-current-schema.py --workspaces-only
"""

SCHEMAS = {
    'group_ordering': (
        'CREATE TABLE ordering(rank INTEGER PRIMARY KEY,key TEXT,artist TEXT,album TEXT,taste REAL,fit REAL)',
    ),
    'companion_ordering': (
        'CREATE TABLE tracks(recording INTEGER PRIMARY KEY)',
        'CREATE TABLE ranking(album INTEGER,recording INTEGER,score REAL,'
        'PRIMARY KEY(album,recording)) WITHOUT ROWID',
        'CREATE INDEX ranking_order ON ranking(album,score DESC,recording)',
    ),
    'metadata_delivery': (
        'CREATE TABLE owners(id INTEGER PRIMARY KEY,filename TEXT NOT NULL,digest TEXT NOT NULL,'
        'size INTEGER NOT NULL,offset INTEGER NOT NULL)',
        'CREATE TABLE contents(digest TEXT,filename TEXT,size INTEGER,offset INTEGER,'
        'target TEXT,target_offset INTEGER,PRIMARY KEY(digest,filename)) WITHOUT ROWID',
        'CREATE INDEX contents_source ON contents(filename,offset,digest)',
    ),
}
