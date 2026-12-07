"""One recording-level heart projection for catalog and recommendation rows.

Mirror combined_ratings: keep account contributions, take the latest device
contribution, and let Dislike win over Like. Liked Music is fallback evidence
only where that account has not supplied an explicit rating for the upload.
"""
from contextlib import contextmanager

from yt_playlist.core.db_revisions import keyed_reads
from yt_playlist.repos.sql import in_placeholders


_LIKED_MUSIC = '''SELECT p.id,scope.account_id FROM playlist_scopes scope
    JOIN playlists p ON p.playlist_scope_id=scope.id AND p.is_current=1
    WHERE scope.provider_playlist_id='LM' AND scope.kind='account' '''


def rating_cte(liked_music=_LIKED_MUSIC, *, selected=False):
    selected_observations = ('JOIN requested_recordings requested ON requested.recording_id='
                             'COALESCE(origin.redirect_recording_id,origin.id)') if selected else ''
    selected_memberships = ('JOIN requested_recordings requested ON requested.recording_id='
                            'COALESCE(r.redirect_recording_id,r.id)') if selected else ''
    return f'''liked_music_sources(playlist_id,account_id) AS ({liked_music}), rating_observations AS (
    SELECT CAST(COALESCE(origin.redirect_recording_id,origin.id) AS INTEGER) recording_id,
           ir.account_id,ir.status,ir.source,ir.observed_at,
           ROW_NUMBER() OVER (
               PARTITION BY COALESCE(origin.redirect_recording_id,origin.id),ir.account_id,ir.video_id
               ORDER BY ir.observed_at DESC,ir.rowid DESC) position
    FROM item_ratings ir LEFT JOIN track_sources s ON s.video_id=ir.video_id
    JOIN recordings origin ON origin.id=COALESCE(ir.recording_id,s.recording_id)
    {selected_observations}
), rating_votes AS (
    SELECT o.recording_id,
           CASE WHEN o.status='DISLIKE' AND f.kind='unban'
                     AND (o.source NOT IN ('api','action') OR o.observed_at<=f.created_at) THEN 0
                WHEN o.status='DISLIKE' THEN 2 WHEN o.status='LIKE' THEN 1 ELSE 0 END priority
    FROM rating_observations o JOIN recordings r ON r.id=o.recording_id
    LEFT JOIN rec_feedback f ON f.item_key=r.identity_key
         AND f.surface='rating_override' AND f.kind='unban' AND f.scope=''
    WHERE (o.account_id IS NOT NULL OR o.position=1)
    UNION ALL
    SELECT CAST(COALESCE(r.redirect_recording_id,r.id) AS INTEGER),1
    FROM liked_music_sources lm JOIN playlist_tracks pt ON pt.playlist_id=lm.playlist_id
    JOIN track_sources s ON s.id=pt.track_id
    JOIN recordings r ON r.id=s.recording_id
    {selected_memberships}
    LEFT JOIN item_ratings ir ON ir.account_id=lm.account_id AND ir.video_id=s.video_id
    WHERE ir.video_id IS NULL
), recording_ratings AS (
    SELECT recording_id,CASE MAX(priority) WHEN 2 THEN 'DISLIKE' WHEN 1 THEN 'LIKE'
           ELSE 'INDIFFERENT' END status FROM rating_votes GROUP BY recording_id
)'''


RATING_CTE = rating_cte()
RATING_JOIN = ' LEFT JOIN recording_ratings rr ON rr.recording_id=t.recording_id '
LIKED = "COALESCE(rr.status='LIKE',0)"


@contextmanager
def liked_music_selection(store):
    """Bind the Liked Music projection and guard only its playlist membership."""
    # The provider key also guards scopes for Liked Music lists that have yet to sync.
    with keyed_reads(store, 'playlist_scopes', ('LM',)):
        scopes = tuple(row[0] for row in store.conn.execute(
            "SELECT id FROM playlist_scopes WHERE provider_playlist_id='LM' AND kind='account'"))
    with keyed_reads(store, 'playlists', scopes):
        slots = in_placeholders(scopes)
        likes = tuple(store.conn.execute(
            f'SELECT id,account_id FROM playlists WHERE is_current=1 AND playlist_scope_id IN ({slots})', scopes))
    with keyed_reads(store, 'playlist_items', tuple(row[0] for row in likes)):
        # Bind the selected lists so a radio queue write cannot invalidate a
        # recommendation snapshot that only depends on Liked Music membership.
        selected = 'VALUES ' + ','.join('(?,?)' for _ in likes) if likes else 'SELECT NULL,NULL WHERE 0'
        yield rating_cte(selected), tuple(value for row in likes for value in row)
