"""Current group selection reads live membership against an older ranked pool."""
from yt_playlist.core import sqlite as sqlite3
from threading import RLock
from types import SimpleNamespace

from yt_playlist.core import destination_schema
from yt_playlist.repos import recommendation_publications


def test_group_rank_selection_follows_current_membership_and_library_scope(monkeypatch):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''
        CREATE TABLE recordings(id INTEGER PRIMARY KEY,identity_key TEXT);
        INSERT INTO recordings VALUES(1,'first'),(2,'second'),(3,'outside');
        CREATE TABLE taste_groups(id INTEGER PRIMARY KEY,external_key TEXT,name TEXT,display INTEGER);
        INSERT INTO taste_groups VALUES(10,'near','Near',1),(20,'far','Far',1);
        CREATE TABLE group_members(recording_id INTEGER PRIMARY KEY,group_id INTEGER);
        INSERT INTO group_members VALUES(1,10),(2,20),(3,10);
        CREATE TABLE recommendation_pools(id INTEGER PRIMARY KEY,surface TEXT,mode_key TEXT,pool_key TEXT);
        INSERT INTO recommendation_pools VALUES(7,'home','all','explore');
        CREATE TABLE recommendation_candidates(pool_id INTEGER,recording_id INTEGER,order_key REAL,
            score REAL,intensity_band INTEGER,genre_key TEXT);
        INSERT INTO recommendation_candidates(pool_id,recording_id,order_key,score)
            VALUES(7,3,0,.99),(7,2,1.5,.8),(7,1,2,.7);
    ''')
    conn.execute(next(sql for sql in destination_schema.statements()
                      if sql.startswith('CREATE VIEW resolved_recommendation_candidates ')))
    monkeypatch.setattr(recommendation_publications, 'LIBRARY_RECORDINGS_SQL',
                        'SELECT id recording_id,identity_key FROM recordings WHERE id<>3')
    repo = recommendation_publications.RecommendationPublicationsRepo(
        SimpleNamespace(conn=conn, _lock=RLock(), _read_only=True))
    slot = ('home', 'all', 'explore')

    assert [row['key'] for row in repo.complete_rank_rows([slot], group_key='near')] == ['first']
    conn.execute('UPDATE group_members SET group_id=10 WHERE recording_id=2')
    assert [row['key'] for row in repo.complete_rank_rows([slot], group_key='near')] == [
        'second', 'first']
    assert repo.complete_rank_rows([slot], group_key='far') == []
