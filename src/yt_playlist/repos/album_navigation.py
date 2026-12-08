"""Exact release identities for track labels whose provider metadata omitted an ID."""
from yt_playlist.core.sql import chunked, in_placeholders


def track_album_browse_ids(conn, memberships, entry_ids):
    """Resolve only confirmed entry membership matching the displayed album label.

    A recording can appear on several releases. Neither a shared recording nor
    a matching album name elsewhere in the catalog identifies this entry's album.
    Multiple matching releases remain ambiguous even when their labels agree.
    """
    result = {}
    for batch in chunked(entry_ids):
        marks = in_placeholders(batch)
        if memberships == 'album_tracks':
            rows = conn.execute(
                'WITH target AS ('
                f'  SELECT id, effective_album FROM track_sources WHERE id IN ({marks}) AND effective_album IS NOT NULL'
                '), matched AS ('
                '  SELECT t.id AS entry_id, a.id AS album_id FROM target t '
                '  JOIN album_occurrence_sources os ON os.entry_id=t.id '
                '  JOIN album_track_occurrences o ON o.id=os.occurrence_id '
                '  JOIN albums a ON a.current_tracklist_id=o.tracklist_id AND a.title=t.effective_album '
                '  WHERE NOT EXISTS ('
                '    SELECT 1 FROM album_occurrence_sources s2 '
                '    WHERE s2.occurrence_id=o.id '
                '      AND (s2.entry_id<os.entry_id OR (s2.entry_id=os.entry_id AND s2.provider<os.provider))'
                '  ) '
                '  UNION '
                '  SELECT t.id AS entry_id, a.id AS album_id FROM target t '
                '  JOIN album_item_observations i ON i.entry_id=t.id '
                '  JOIN albums a ON a.id=i.album_id AND a.title=t.effective_album'
                ') '
                'SELECT m.entry_id AS id, COALESCE((SELECT MIN(provider_id) FROM album_provider_ids '
                "WHERE album_id=m.album_id AND provider='youtube' AND is_primary=1),"
                '(SELECT MIN(provider_id) FROM album_provider_ids '
                "WHERE album_id=m.album_id AND provider='local')) browse "
                'FROM matched m GROUP BY m.entry_id HAVING COUNT(DISTINCT m.album_id)=1',
                batch,
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT t.id,COALESCE((SELECT MIN(provider_id) FROM album_provider_ids '
                "WHERE album_id=a.id AND provider='youtube' AND is_primary=1),"
                '(SELECT MIN(provider_id) FROM album_provider_ids '
                "WHERE album_id=a.id AND provider='local')) browse FROM track_sources t "
                f'JOIN {memberships} m ON m.entry_id=t.id '
                'JOIN albums a ON a.id=m.album_id AND a.title=t.effective_album '
                f'WHERE t.id IN ({marks}) '
                'GROUP BY t.id HAVING COUNT(DISTINCT a.id)=1', batch).fetchall()
        result.update((row['id'], row['browse']) for row in rows if row['browse'])
    return result
