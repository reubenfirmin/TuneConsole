"""Current group selection reads live membership against an older ranked pool."""
import sqlite3
from threading import RLock
from types import SimpleNamespace

from yt_playlist.repos import recommendation_publications


def test_group_rank_selection_follows_current_membership_and_library_scope(monkeypatch):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''
        CREATE TABLE recordings(id INTEGER PRIMARY KEY,identity_key TEXT);
        INSERT INTO recordings VALUES(1,'first'),(2,'second'),(3,'outside');
        CREATE TABLE taste_groups(id INTEGER PRIMARY KEY,external_key TEXT,current_definition TEXT);
        INSERT INTO taste_groups VALUES(10,'near','{}'),(20,'far','{}');
        CREATE TABLE group_members(recording_id INTEGER PRIMARY KEY,group_id INTEGER);
        INSERT INTO group_members VALUES(1,10),(2,20),(3,10);
        CREATE TABLE recommendation_generations(id INTEGER PRIMARY KEY,status TEXT);
        INSERT INTO recommendation_generations VALUES(4,'published');
        CREATE TABLE recommendation_generation_surfaces(surface TEXT,generation_id INTEGER,selected INTEGER);
        INSERT INTO recommendation_generation_surfaces VALUES('home',4,1);
        CREATE TABLE recommendation_pools(id INTEGER PRIMARY KEY,policy_version TEXT);
        INSERT INTO recommendation_pools VALUES(7,'old');
        CREATE TABLE recommendation_surface_pools(generation_id INTEGER,surface TEXT,
            mode_key TEXT,purpose TEXT,pool_id INTEGER,revalidated_policy_version TEXT);
        INSERT INTO recommendation_surface_pools VALUES(4,'home','all','explore',7,NULL);
        CREATE TABLE recommendation_candidates(pool_id INTEGER,recording_id INTEGER,rank INTEGER,score REAL);
        INSERT INTO recommendation_candidates VALUES(7,3,0,.99),(7,2,1,.8),(7,1,2,.7);
        CREATE VIEW resolved_recommendation_candidates AS
            SELECT * FROM recommendation_candidates;
    ''')
    monkeypatch.setattr(recommendation_publications, 'LIBRARY_RECORDINGS_SQL',
                        'SELECT id recording_id,identity_key FROM recordings WHERE id<>3')
    repo = recommendation_publications.RecommendationPublicationsRepo(
        SimpleNamespace(conn=conn, _lock=RLock(), _read_only=True))
    slot = ('home', None, 'all', 'explore')

    assert [row['key'] for row in repo.complete_rank_rows([slot], group_key='near')] == ['first']
    conn.execute('UPDATE group_members SET group_id=10 WHERE recording_id=2')
    assert [row['key'] for row in repo.complete_rank_rows([slot], group_key='near')] == [
        'second', 'first']
    assert repo.complete_rank_rows([slot], group_key='far') == []
