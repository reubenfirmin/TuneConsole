"""Optimize SQL views to enable predicate pushdown and eliminate redundant scans."""
import re

from .. import destination_schema
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions
from . import vibe_version_removal

NAME = 'optimize_schema_views'

_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

INDEXES = {
    'ix_album_item_album':
        'CREATE INDEX ix_album_item_album ON album_item_observations(album_id,entry_id)',
    'ix_track_sources_metadata_selections':
        "CREATE INDEX ix_track_sources_metadata_selections ON track_sources(id) WHERE metadata_selections<>'{}'",
    'ix_recordings_metadata_selections':
        "CREATE INDEX ix_recordings_metadata_selections ON recordings(id) WHERE metadata_selections<>'{}'",
}

ALBUM_TRACKS_OBSERVED_POSITIONS = 'i.captured_position,i.captured_disc_number,i.captured_track_number'


def served_vibe_fits_sql(*, provider_score=vibe_version_removal.PROVIDER_SCORE):
    return (
        'CREATE VIEW served_vibe_fits AS\n'
        '    SELECT recording_id,vibe,score,support,source,measurement_id,prediction_id,'
        'artist_key,subgenre_key,recordings,variance\n'
        "    FROM recording_vibes WHERE source NOT IN ('provider_measurement','heuristic')\n"
        '    UNION ALL\n'
        f"    SELECT r.id AS recording_id,e.key,{provider_score},1.0,'acousticbrainz_estimate',NULL,NULL,\n"
        '           NULL,NULL,NULL,NULL\n'
        '    FROM (SELECT l.recording_id,l.source_key,lower(s.entity_id) AS mbid,'
        'l.acousticbrainz_classifiers AS classifiers\n'
        '    FROM rec_musical_links l JOIN rec_musical_sources s USING(source_key)\n'
        "    WHERE l.acousticbrainz_classifiers IS NOT NULL AND s.provider='acousticbrainz' "
        "AND s.scope='recording') i JOIN recordings r ON r.id=i.recording_id\n"
        '    JOIN json_each(r.acousticbrainz_estimates) e\n'
        "    WHERE r.acousticbrainz_estimates<>'{}' AND (SELECT MIN(lower(c.mb_recording_id) IS i.mbid)\n"
        '    FROM catalog_tracks c WHERE c.recording_id=r.id)=1 AND EXISTS (\n'
        '    SELECT 1 FROM recording_identifiers identifier INDEXED BY ix_acousticbrainz_musicbrainz_match\n'
        "    WHERE identifier.scheme='musicbrainz' AND identifier.entity_type='recording'\n"
        "      AND identifier.recording_id=r.id AND identifier.source='musicbrainz'\n"
        "      AND identifier.status<>'conflicting' AND identifier.value COLLATE NOCASE=i.mbid)\n"
        '      AND NOT EXISTS (\n'
        '          SELECT 1 FROM recording_vibes rv\n'
        '          WHERE rv.recording_id=r.id AND rv.vibe=e.key\n'
        "            AND rv.source NOT IN ('provider_measurement','heuristic'))"
    )


VIEWS = {
    'album_tracks': (
        'CREATE VIEW album_tracks AS\n'
        '    SELECT o.id,t.album_id,s.entry_id,\n'
        '           CASE WHEN s.entry_id IS NOT NULL THEN NULL ELSE o.recording_id END recording_id,\n'
        "           o.raw_identity_key legacy_track_key,o.position,o.disc_number,o.track_number,"
        "1 is_full,coalesce(o.captured_source,'full_fetch') source\n"
        '    FROM albums a\n'
        '    JOIN album_tracklists t ON t.id=a.current_tracklist_id\n'
        '    JOIN album_track_occurrences o ON o.tracklist_id=t.id\n'
        '    LEFT JOIN album_occurrence_sources s ON s.occurrence_id=o.id\n'
        '      AND NOT EXISTS (\n'
        '          SELECT 1 FROM album_occurrence_sources s2\n'
        '          WHERE s2.occurrence_id=o.id\n'
        '            AND (s2.entry_id<s.entry_id OR (s2.entry_id=s.entry_id AND s2.provider<s.provider)))\n'
        '    UNION ALL\n'
        f'    SELECT -i.id,i.album_id,i.entry_id,i.recording_id,i.raw_identity_key,'
        f'{ALBUM_TRACKS_OBSERVED_POSITIONS},0,i.provider\n'
        '    FROM album_item_observations i WHERE NOT EXISTS(\n'
        '        SELECT 1 FROM albums a JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id\n'
        '        JOIN album_occurrence_sources s ON s.occurrence_id=o.id '
        'WHERE a.id=i.album_id AND s.entry_id=i.entry_id)'
    ),
    'recording_listening_summary': (
        'CREATE VIEW recording_listening_summary AS\n'
        '    SELECT account_id,recording_id,\n'
        "        min(observed_at) FILTER (WHERE precision='exact_timestamp') first_exact_play_at,\n"
        "        substr(min(printf('%020.6f|',observed_at)||day) "
        "FILTER (WHERE precision='exact_timestamp' AND observed_at IS NOT NULL),22) first_exact_day,\n"
        "        min(day) FILTER (WHERE precision='calendar_day') first_observed_day,\n"
        "        min(day) FILTER (WHERE precision='legacy_unknown') first_legacy_unknown_day\n"
        '    FROM eligible_listening_evidence WHERE recording_id IS NOT NULL\n'
        '    GROUP BY account_id,recording_id'
    ),
    'artist_listening_summary': (
        'CREATE VIEW artist_listening_summary AS\n'
        '    SELECT s.account_id,c.artist_id,\n'
        '        min(s.first_exact_play_at) first_exact_play_at,\n'
        "        substr(min(printf('%020.6f|%012d|',s.first_exact_play_at,s.recording_id)||s.first_exact_day) "
        'FILTER (WHERE s.first_exact_play_at IS NOT NULL),35) first_exact_day,\n'
        '        min(s.first_observed_day) first_observed_day,\n'
        '        min(s.first_legacy_unknown_day) first_legacy_unknown_day\n'
        '    FROM recording_listening_summary s JOIN recording_listening_artists c USING(recording_id)\n'
        '    GROUP BY s.account_id,c.artist_id'
    ),
    'listening_activity': (
        'CREATE VIEW listening_activity AS\n'
        "    SELECT pe.account_id,pe.identity_key,pe.recording_id,pe.day,pe.played_at at,"
        "'exact_timestamp' precision,pe.id event_id\n"
        '    FROM play_event_subjects pe WHERE pe.day IS NOT NULL AND coalesce(pe.is_generated,0)=0\n'
        '    UNION ALL\n'
        "    SELECT e.account_id,e.identity_key,min(e.recording_id),e.day,"
        "CAST(strftime('%s',e.day||' 12:00:00') AS REAL),\n"
        "        CASE WHEN max(CASE WHEN e.precision='calendar_day' THEN 1 ELSE 0 END)=1 "
        "THEN 'calendar_day' ELSE 'legacy_unknown' END,NULL\n"
        '    FROM eligible_listening_evidence e\n'
        '    GROUP BY e.account_id,e.identity_key,e.day\n'
        '    HAVING max(CASE WHEN e.event_id IS NOT NULL THEN 1 ELSE 0 END)=0'
    ),
    'trend_first_play': (
        'CREATE VIEW trend_first_play AS\n'
        "    SELECT 'track' kind,r.identity_key id_key,\n"
        "        CAST(julianday(min(min(coalesce(s.first_exact_day,'9999'),"
        "coalesce(s.first_observed_day,'9999'),coalesce(s.first_legacy_unknown_day,'9999'))))"
        "-julianday('1970-01-01') AS INTEGER) first_day,\n"
        "        min(s.first_exact_play_at) first_ts,'canonical_listening' source\n"
        '        FROM recording_listening_summary s\n'
        '        JOIN main.recordings r ON r.id=s.recording_id\n'
        '        WHERE s.first_exact_day IS NOT NULL OR s.first_observed_day IS NOT NULL '
        'OR s.first_legacy_unknown_day IS NOT NULL\n'
        '        GROUP BY s.recording_id\n'
        "        UNION ALL SELECT 'artist','@artist:'||s.artist_id,\n"
        "        CAST(julianday(min(min(coalesce(s.first_exact_day,'9999'),"
        "coalesce(s.first_observed_day,'9999'),coalesce(s.first_legacy_unknown_day,'9999'))))"
        "-julianday('1970-01-01') AS INTEGER),\n"
        "        min(s.first_exact_play_at),'canonical_listening'\n"
        '        FROM artist_listening_summary s\n'
        '        WHERE s.first_exact_day IS NOT NULL OR s.first_observed_day IS NOT NULL '
        'OR s.first_legacy_unknown_day IS NOT NULL\n'
        '        GROUP BY s.artist_id\n'
        "        UNION ALL SELECT 'track',identity_key,"
        "CAST(julianday(min(day))-julianday('1970-01-01') AS INTEGER),\n"
        "        min(CASE WHEN precision='exact_timestamp' THEN at END),'unresolved_listening'\n"
        '        FROM listening_activity WHERE recording_id IS NULL AND day IS NOT NULL GROUP BY identity_key'
    ),
    'discovered_albums': (
        'CREATE VIEW discovered_albums AS\n'
        'SELECT p.provider_id browse_id,a.artist,a.title,a.year,a.thumbnail,a.discovery_found_at found_at,\n'
        '    v.last_shown,\n'
        '    COALESCE(g.name,a.unresolved_genre) genre,\n'
        '    v.first_shown,\n'
        '    coalesce(v.offered_count,0) offered_count,\n'
        '    a.earlier_offer_count legacy_offered_count,a.earlier_first_shown legacy_first_shown,\n'
        '    a.earlier_last_shown legacy_last_shown,\n'
        '    (SELECT artist_id FROM album_artists aa WHERE aa.album_id=a.id ORDER BY position LIMIT 1) artist_id\n'
        "FROM albums a JOIN album_provider_ids p ON p.album_id=a.id AND p.provider='youtube' AND p.is_primary=1\n"
        'LEFT JOIN genre_catalog g ON g.key=a.genre_key\n'
        'LEFT JOIN (\n'
        '    SELECT a2.id album_id,min(e.atom) first_shown,max(e.atom) last_shown,count(*) offered_count\n'
        '    FROM albums a2 CROSS JOIN json_each(a2.discovery_views) e\n'
        "    WHERE a2.discovery_found_at IS NOT NULL AND a2.discovery_views<>'{}'\n"
        '    GROUP BY a2.id\n'
        ') v ON v.album_id=a.id\n'
        'WHERE a.discovery_found_at IS NOT NULL'
    ),
    'current_metadata_selections': (
        'CREATE VIEW current_metadata_selections AS '
        "SELECT NULL AS recording_id,subject.id AS entry_id,selection.key AS field,"
        "selection.value->>'$[0]' AS observation_id,selection.value->>'$[1]' AS attribution_status,"
        "selection.value->>'$[2]' AS legacy_source,selection.value->>'$[3]' AS selected_at,"
        "selection.value->>'$[4]' AS runtime_provider_id "
        "FROM track_sources subject CROSS JOIN json_each(subject.metadata_selections) selection "
        "WHERE subject.metadata_selections<>'{}' "
        'UNION ALL '
        "SELECT subject.id AS recording_id,NULL AS entry_id,selection.key AS field,"
        "selection.value->>'$[0]' AS observation_id,selection.value->>'$[1]' AS attribution_status,"
        "selection.value->>'$[2]' AS legacy_source,selection.value->>'$[3]' AS selected_at,"
        "selection.value->>'$[4]' AS runtime_provider_id "
        "FROM recordings subject CROSS JOIN json_each(subject.metadata_selections) selection "
        "WHERE subject.metadata_selections<>'{}'"
    ),
}

PREDECESSOR_SERVED_VIBE_FITS = (
    'CREATE VIEW served_vibe_fits AS\n'
    '        SELECT recording_id,vibe,score,support,source,measurement_id,prediction_id,'
    'artist_key,subgenre_key,recordings,variance FROM (\n'
    '            SELECT candidate.*,ROW_NUMBER() OVER (\n'
    '                PARTITION BY recording_id,vibe ORDER BY\n'
    "                    CASE source WHEN 'audio_measurement' THEN 0\n"
    "                                WHEN 'acousticbrainz_estimate' THEN 2 ELSE 1 END,\n"
    '                    score DESC\n'
    '            ) AS preference FROM (    SELECT recording_id,vibe,score,support,source,'
    'measurement_id,prediction_id,artist_key,subgenre_key,recordings,variance '
    "FROM recording_vibes WHERE source NOT IN ('provider_measurement','heuristic')\n"
    '    UNION ALL\n'
    f"    SELECT r.id AS recording_id,e.key,{vibe_version_removal.PROVIDER_SCORE},"
    "1.0,'acousticbrainz_estimate',NULL,NULL,\n"
    '           NULL,NULL,NULL,NULL\n'
    '    FROM (SELECT l.recording_id,l.source_key,lower(s.entity_id) AS mbid,'
    'l.acousticbrainz_classifiers AS classifiers\n'
    '    FROM rec_musical_links l JOIN rec_musical_sources s USING(source_key)\n'
    "    WHERE l.acousticbrainz_classifiers IS NOT NULL AND s.provider='acousticbrainz' "
    "AND s.scope='recording') i JOIN recordings r ON r.id=i.recording_id\n"
    '    JOIN json_each(r.acousticbrainz_estimates) e\n'
    "    WHERE r.acousticbrainz_estimates<>'{}' AND (SELECT MIN(lower(c.mb_recording_id) IS i.mbid)\n"
    '    FROM catalog_tracks c WHERE c.recording_id=r.id)=1 AND EXISTS (\n'
    '    SELECT 1 FROM recording_identifiers identifier INDEXED BY ix_acousticbrainz_musicbrainz_match\n'
    "    WHERE identifier.scheme='musicbrainz' AND identifier.entity_type='recording'\n"
    "      AND identifier.recording_id=r.id AND identifier.source='musicbrainz'\n"
    "      AND identifier.status<>'conflicting' AND identifier.value COLLATE NOCASE=i.mbid)) AS candidate\n"
    '        ) WHERE preference=1'
)


def predecessor(statements):
    """Restore pre-optimization views and omit added indexes before C294."""
    release = {_OBJECT.match(sql).group(1): sql for sql in destination_schema.release_definition()['statements']}
    result = []
    for sql in statements:
        name = _OBJECT.match(sql).group(1)
        if name in INDEXES:
            continue
        if name == 'served_vibe_fits':
            result.append(PREDECESSOR_SERVED_VIBE_FITS)
        elif name in VIEWS:
            result.append(release[name])
        else:
            result.append(sql)
    return tuple(result)


def install(conn, _context):
    view_names = (*VIEWS, 'served_vibe_fits')
    slots = ','.join('?' for _ in view_names)
    triggers = conn.execute(
        f"SELECT sql FROM sqlite_schema WHERE type='trigger' AND sql IS NOT NULL AND tbl_name IN ({slots}) "
        'ORDER BY name',
        view_names,
    ).fetchall()
    for sql in INDEXES.values():
        conn.execute(sql)
    has_vibe_versions = conn.execute(
        "SELECT 1 FROM main.sqlite_schema WHERE name='vibe_versions'"
    ).fetchone() is not None
    fits_sql = served_vibe_fits_sql(
        provider_score=vibe_version_removal.PROVIDER_SCORE if has_vibe_versions else 'e.value'
    )
    for name in view_names:
        conn.execute(f'DROP VIEW IF EXISTS "{name}"')
    for name, sql in VIEWS.items():
        conn.execute(sql)
    conn.execute(fits_sql)
    for (sql,) in triggers:
        conn.execute(sql)


def validate(conn):
    retired_indexes = set()
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='schema_changes'").fetchone():
        if conn.execute("SELECT 1 FROM schema_changes WHERE name='catalog_metadata_storage_cutover'").fetchone():
            retired_indexes = {'ix_track_sources_metadata_selections', 'ix_recordings_metadata_selections'}
    installed = definitions(conn, (*INDEXES, *VIEWS, 'served_vibe_fits'))
    missing_indexes = [name for name in INDEXES if name not in installed and name not in retired_indexes]
    if missing_indexes:
        raise MigrationError('View optimization index is missing: ' + missing_indexes[0])
    for name in ('served_vibe_fits', 'recording_listening_summary', 'artist_listening_summary'):
        sql = installed.get(name, '')
        if not sql or 'row_number' in sql.lower():
            raise MigrationError(f'View still uses blocking window function: {name}')
    trend = installed.get('trend_first_play', '')
    if not trend or 'materialized' in trend.lower():
        raise MigrationError('trend_first_play still forces full-table CTE materialization')
