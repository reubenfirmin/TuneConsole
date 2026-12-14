"""Replace SQLite JSON metadata choices, selections, provider/correction history, and 20 metadata triggers."""
import json
import math

from yt_playlist.core.metadata_values import (
    MAX_CORRECTED_FIELDS_MASK,
    corrected_field_bit,
)
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import metadata_selections, worker_settings
from yt_playlist.repos.state_document_files import REDIRECTS

NAME = 'catalog_metadata_storage_cutover'

NEW_TABLES = (
    'field_metadata_selections',
    'recording_metadata_events',
    'source_metadata_choices',
)
NEW_INDEXES = (
    'ix_field_metadata_selections_provider',
    'ix_recording_metadata_events_recording',
    'ix_source_metadata_choices_genre',
    'ix_source_metadata_choices_provider',
    'uq_field_metadata_selections_entry',
    'uq_field_metadata_selections_recording',
)
DROPPED_INDEXES = {
    'ix_recordings_metadata_selections': (
        "CREATE INDEX ix_recordings_metadata_selections ON recordings(id) WHERE metadata_selections<>'{}'"
    ),
    'ix_track_sources_metadata_selections': (
        "CREATE INDEX ix_track_sources_metadata_selections ON track_sources(id) WHERE metadata_selections<>'{}'"
    ),
    'ix_track_sources_with_runtime_choices': (
        "CREATE INDEX ix_track_sources_with_runtime_choices ON track_sources(id) WHERE runtime_metadata_choices<>'{}'"
    ),
}

CORRECTED_MASK_COL = (
    'corrected_fields_mask INTEGER NOT NULL DEFAULT 0 '
    f"CHECK(typeof(corrected_fields_mask)='integer' AND corrected_fields_mask BETWEEN 0 AND {MAX_CORRECTED_FIELDS_MASK})"
)
OLD_RECORDING_METADATA_COLS = (
    "metadata_selections TEXT NOT NULL DEFAULT '{}' CHECK(json_type(metadata_selections)='object'), "
    "metadata_provider_history TEXT NOT NULL DEFAULT '[]' CHECK(json_type(metadata_provider_history)='array'), "
    "metadata_corrections TEXT NOT NULL DEFAULT '[]' CHECK(json_type(metadata_corrections)='array')"
)
OLD_TRACK_SOURCE_METADATA_COLS = (
    "metadata_selections TEXT NOT NULL DEFAULT '{}' CHECK(json_type(metadata_selections)='object'),"
    "runtime_metadata_choices TEXT NOT NULL DEFAULT '{}' CHECK(json_type(runtime_metadata_choices)='object'),"
    "metadata_corrected_fields TEXT NOT NULL DEFAULT '{}' CHECK(json_type(metadata_corrected_fields)='object')"
)

NEW_VIEWS = {
    'current_metadata_selections': (
        'CREATE VIEW current_metadata_selections AS '
        'SELECT recording_id,entry_id,field,observation_id,attribution_status,'
        'legacy_source,selected_at,runtime_provider_id FROM field_metadata_selections'
    ),
    'current_runtime_choices': (
        'CREATE VIEW current_runtime_choices AS '
        'SELECT id,entry_id,field,provider_id,revision,kind,text_value,number_value,genre_key '
        'FROM source_metadata_choices'
    ),
    'item_field_sources': (
        'CREATE VIEW item_field_sources AS '
        'SELECT s.entry_id,s.field,p.provider AS source,NULL AS selected_at '
        'FROM field_metadata_selections s '
        'JOIN enrichment_provider_config p ON p.metadata_provider_id=s.runtime_provider_id '
        'WHERE s.entry_id IS NOT NULL'
    ),
    'recording_field_sources': (
        'CREATE VIEW recording_field_sources AS '
        'SELECT s.recording_id,s.field,p.provider AS source,NULL AS selected_at '
        'FROM field_metadata_selections s '
        'JOIN enrichment_provider_config p ON p.metadata_provider_id=s.runtime_provider_id '
        'WHERE s.recording_id IS NOT NULL'
    ),
    'recording_metadata_history': (
        'CREATE VIEW recording_metadata_history AS '
        'SELECT id,entry_id,recording_id,field,source,operation,'
        'COALESCE(number_value,blob_value,text_value) AS value,genre_key,changed_at '
        'FROM recording_metadata_events'
    ),
}

PREDECESSOR_VIEWS = {
    'current_metadata_selections': (
        "CREATE VIEW current_metadata_selections AS SELECT NULL AS recording_id,subject.id AS entry_id,selection.key AS field,selection.value->>'$[0]' AS observation_id,selection.value->>'$[1]' AS attribution_status,selection.value->>'$[2]' AS legacy_source,selection.value->>'$[3]' AS selected_at,selection.value->>'$[4]' AS runtime_provider_id FROM track_sources subject CROSS JOIN json_each(subject.metadata_selections) selection WHERE subject.metadata_selections<>'{}' UNION ALL SELECT subject.id AS recording_id,NULL AS entry_id,selection.key AS field,selection.value->>'$[0]' AS observation_id,selection.value->>'$[1]' AS attribution_status,selection.value->>'$[2]' AS legacy_source,selection.value->>'$[3]' AS selected_at,selection.value->>'$[4]' AS runtime_provider_id FROM recordings subject CROSS JOIN json_each(subject.metadata_selections) selection WHERE subject.metadata_selections<>'{}'"
    ),
    'current_runtime_choices': (
        "CREATE VIEW current_runtime_choices AS SELECT c.value->>0 AS id,s.id AS entry_id,\n        CAST(c.key AS INTEGER) AS field,c.value->>1 AS provider_id,c.value->>2 AS revision,c.value->>3 AS kind,c.value->>4 AS text_value,c.value->>5 AS number_value,c.value->>6 AS genre_key FROM track_sources s CROSS JOIN json_each(s.runtime_metadata_choices) c\n        WHERE s.runtime_metadata_choices<>'{}'"
    ),
    'item_field_sources': (
        "CREATE VIEW item_field_sources AS SELECT s.entry_id,s.field,p.provider AS source,NULL AS selected_at FROM (SELECT NULL AS recording_id,subject.id AS entry_id,selection.key AS field,selection.value->>'$[0]' AS observation_id,selection.value->>'$[1]' AS attribution_status,selection.value->>'$[2]' AS legacy_source,selection.value->>'$[3]' AS selected_at,selection.value->>'$[4]' AS runtime_provider_id FROM track_sources subject CROSS JOIN json_each(subject.metadata_selections) selection) s JOIN enrichment_provider_config p ON p.metadata_provider_id=s.runtime_provider_id WHERE s.entry_id IS NOT NULL"
    ),
    'recording_field_sources': (
        "CREATE VIEW recording_field_sources AS SELECT s.recording_id,s.field,p.provider AS source,NULL AS selected_at FROM (SELECT subject.id AS recording_id,NULL AS entry_id,selection.key AS field,selection.value->>'$[0]' AS observation_id,selection.value->>'$[1]' AS attribution_status,selection.value->>'$[2]' AS legacy_source,selection.value->>'$[3]' AS selected_at,selection.value->>'$[4]' AS runtime_provider_id FROM recordings subject CROSS JOIN json_each(subject.metadata_selections) selection) s JOIN enrichment_provider_config p ON p.metadata_provider_id=s.runtime_provider_id WHERE s.recording_id IS NOT NULL"
    ),
    'recording_metadata_history': (
        "CREATE VIEW recording_metadata_history AS SELECT event.value->>0 AS id,event.value->>1 AS entry_id,r.id AS recording_id,\n        event.value->>2 AS field,event.value->>3 AS source,event.value->>4 AS operation,\n        CASE json_type(event.value->5) WHEN 'object' THEN unhex((event.value->5)->>'hex') ELSE event.value->>5 END AS value,event.value->>6 AS genre_key,event.value->>7 AS changed_at\n        FROM recordings r CROSS JOIN json_each(r.metadata_provider_history) event WHERE r.metadata_provider_history<>'[]'  UNION ALL SELECT event.value->>0 AS id,event.value->>1 AS entry_id,r.id AS recording_id,\n        event.value->>2 AS field,event.value->>3 AS source,event.value->>4 AS operation,\n        CASE json_type(event.value->5) WHEN 'object' THEN unhex((event.value->5)->>'hex') ELSE event.value->>5 END AS value,event.value->>6 AS genre_key,event.value->>7 AS changed_at\n        FROM recordings r CROSS JOIN json_each(r.metadata_corrections) event WHERE r.metadata_corrections<>'[]'"
    ),
}

_RECORDING_REFRESH_BODY = (
    "UPDATE recordings SET (effective_title,effective_artist,effective_bpm,effective_danceability,effective_mb_recording_id,effective_music_key,effective_music_scale,effective_mood_happy,effective_mood_sad,effective_mood_relaxed,effective_mood_acoustic,effective_instrumental,effective_genre_key,effective_unresolved_genre)=(\n"
    "        WITH first_source AS (SELECT id,title,artist FROM track_sources WHERE recording_id=recordings.id ORDER BY id LIMIT 1), \n"
    "        current_choices AS (\n"
    "            SELECT field,value,genre_key,operation FROM (\n"
    "                SELECT event.value->>2 AS field,CASE json_type(event.value->5) WHEN 'object' THEN unhex((event.value->5)->>'hex') ELSE event.value->>5 END AS value,\n"
    "                event.value->>6 AS genre_key,event.value->>4 AS operation,\n"
    "                ROW_NUMBER() OVER (PARTITION BY event.value->>2 ORDER BY event.value->>0 DESC) AS priority\n"
    "            FROM json_each(recordings.metadata_corrections) event WHERE (event.value->>2) IN ('title','artist','genre','bpm','danceability','mb_recording_id','music_key','music_scale','mood_happy','mood_sad','mood_relaxed','mood_acoustic','instrumental')\n"
    "            ) WHERE priority=1\n"
    "        ), installed_choices AS (\n"
    "            SELECT CASE c.field WHEN 13 THEN 'title' WHEN 14 THEN 'artist' WHEN 1 THEN 'genre' WHEN 2 THEN 'bpm' WHEN 4 THEN 'danceability' WHEN 5 THEN 'mb_recording_id' WHEN 6 THEN 'music_key' WHEN 7 THEN 'music_scale' WHEN 8 THEN 'mood_happy' WHEN 9 THEN 'mood_sad' WHEN 10 THEN 'mood_relaxed' WHEN 11 THEN 'mood_acoustic' WHEN 12 THEN 'instrumental' END AS field,\n"
    "                   COALESCE(c.number_value,c.text_value) AS value, c.genre_key,\n"
    "                   c.id AS sequence\n"
    "            FROM track_sources s JOIN current_runtime_choices c ON c.entry_id=s.id\n"
    "            WHERE s.recording_id=recordings.id AND c.kind<>0 AND c.field IN (13,14,1,2,4,5,6,7,8,9,10,11,12)\n"
    "              AND (s.metadata_corrected_fields->>CASE c.field WHEN 13 THEN 'title' WHEN 14 THEN 'artist' WHEN 1 THEN 'genre' WHEN 2 THEN 'bpm' WHEN 4 THEN 'danceability' WHEN 5 THEN 'mb_recording_id' WHEN 6 THEN 'music_key' WHEN 7 THEN 'music_scale' WHEN 8 THEN 'mood_happy' WHEN 9 THEN 'mood_sad' WHEN 10 THEN 'mood_relaxed' WHEN 11 THEN 'mood_acoustic' WHEN 12 THEN 'instrumental' END) IS NULL\n"
    "        ), choices AS (\n"
    "            SELECT field,value,genre_key FROM current_choices WHERE operation<>'reset'\n"
    "            UNION ALL\n"
    "            SELECT field,value,genre_key FROM (\n"
    "                SELECT h.*,ROW_NUMBER() OVER (PARTITION BY h.field ORDER BY h.sequence DESC) AS priority\n"
    "                FROM installed_choices h WHERE NOT EXISTS(SELECT 1 FROM current_choices a WHERE a.field=h.field)\n"
    "            ) WHERE priority=1\n"
    "        ),\n"
    "        canonical AS (SELECT COUNT(*) FILTER (WHERE field='title') AS has_title,MAX(value) FILTER (WHERE field='title') AS title,COUNT(*) FILTER (WHERE field='artist') AS has_artist,MAX(value) FILTER (WHERE field='artist') AS artist,COUNT(*) FILTER (WHERE field='genre') AS has_genre,MAX(value) FILTER (WHERE field='genre') AS genre,MAX(genre_key) FILTER (WHERE field='genre') AS genre_key,COUNT(*) FILTER (WHERE field='bpm') AS has_bpm,MAX(value) FILTER (WHERE field='bpm') AS bpm,COUNT(*) FILTER (WHERE field='danceability') AS has_danceability,MAX(value) FILTER (WHERE field='danceability') AS danceability,COUNT(*) FILTER (WHERE field='mb_recording_id') AS has_mb_recording_id,MAX(value) FILTER (WHERE field='mb_recording_id') AS mb_recording_id,COUNT(*) FILTER (WHERE field='music_key') AS has_music_key,MAX(value) FILTER (WHERE field='music_key') AS music_key,COUNT(*) FILTER (WHERE field='music_scale') AS has_music_scale,MAX(value) FILTER (WHERE field='music_scale') AS music_scale,COUNT(*) FILTER (WHERE field='mood_happy') AS has_mood_happy,MAX(value) FILTER (WHERE field='mood_happy') AS mood_happy,COUNT(*) FILTER (WHERE field='mood_sad') AS has_mood_sad,MAX(value) FILTER (WHERE field='mood_sad') AS mood_sad,COUNT(*) FILTER (WHERE field='mood_relaxed') AS has_mood_relaxed,MAX(value) FILTER (WHERE field='mood_relaxed') AS mood_relaxed,COUNT(*) FILTER (WHERE field='mood_acoustic') AS has_mood_acoustic,MAX(value) FILTER (WHERE field='mood_acoustic') AS mood_acoustic,COUNT(*) FILTER (WHERE field='instrumental') AS has_instrumental,MAX(value) FILTER (WHERE field='instrumental') AS instrumental FROM choices)\n"
    "        SELECT CASE WHEN c.has_title THEN c.title ELSE CASE WHEN first.id IS NULL THEN recordings.title ELSE first.title END END,CASE WHEN c.has_artist THEN c.artist ELSE CASE WHEN first.id IS NULL THEN recordings.artist ELSE first.artist END END,CASE WHEN c.has_bpm THEN c.bpm ELSE recordings.bpm END,CASE WHEN c.has_danceability THEN c.danceability ELSE recordings.danceability END,CASE WHEN c.has_mb_recording_id THEN c.mb_recording_id ELSE recordings.mb_recording_id END,CASE WHEN c.has_music_key THEN c.music_key ELSE recordings.music_key END,CASE WHEN c.has_music_scale THEN c.music_scale ELSE recordings.music_scale END,CASE WHEN c.has_mood_happy THEN c.mood_happy ELSE recordings.mood_happy END,CASE WHEN c.has_mood_sad THEN c.mood_sad ELSE recordings.mood_sad END,CASE WHEN c.has_mood_relaxed THEN c.mood_relaxed ELSE recordings.mood_relaxed END,CASE WHEN c.has_mood_acoustic THEN c.mood_acoustic ELSE recordings.mood_acoustic END,CASE WHEN c.has_instrumental THEN c.instrumental ELSE recordings.instrumental END,CASE WHEN c.has_genre THEN c.genre_key ELSE recordings.genre_key END,CASE WHEN c.has_genre THEN CASE WHEN c.genre_key IS NULL THEN c.genre END ELSE recordings.unresolved_genre END FROM canonical c LEFT JOIN first_source first ON 1\n"
    "    )"
)

_SOURCE_REFRESH_BODY = (
    "UPDATE track_sources SET (effective_orig_title,effective_orig_artist,effective_album,effective_duration_s,effective_available,effective_video_type,effective_artist_browse_id,effective_album_browse_id,effective_thumbnail,effective_mb_year,effective_loudness,effective_dynamic_complexity,effective_popularity,effective_gain,effective_label)=(WITH choices AS (\n"
    "        SELECT c.field, COALESCE(c.number_value,c.text_value) AS value, c.genre_key\n"
    "        FROM current_runtime_choices c WHERE c.entry_id=NEW.id AND c.kind<>0\n"
    "    ), chosen AS (SELECT MAX(field=13) AS has_title,MAX(value) FILTER (WHERE field=13) AS title,MAX(field=14) AS has_artist,MAX(value) FILTER (WHERE field=14) AS artist,MAX(field=15) AS has_orig_title,MAX(value) FILTER (WHERE field=15) AS orig_title,MAX(field=16) AS has_orig_artist,MAX(value) FILTER (WHERE field=16) AS orig_artist,MAX(field=17) AS has_album,MAX(value) FILTER (WHERE field=17) AS album,MAX(field=18) AS has_duration_s,MAX(value) FILTER (WHERE field=18) AS duration_s,MAX(field=19) AS has_available,MAX(value) FILTER (WHERE field=19) AS available,MAX(field=20) AS has_video_type,MAX(value) FILTER (WHERE field=20) AS video_type,MAX(field=21) AS has_artist_browse_id,MAX(value) FILTER (WHERE field=21) AS artist_browse_id,MAX(field=22) AS has_album_browse_id,MAX(value) FILTER (WHERE field=22) AS album_browse_id,MAX(field=23) AS has_thumbnail,MAX(value) FILTER (WHERE field=23) AS thumbnail,MAX(field=24) AS has_mb_year,MAX(value) FILTER (WHERE field=24) AS mb_year,MAX(field=25) AS has_loudness,MAX(value) FILTER (WHERE field=25) AS loudness,MAX(field=26) AS has_dynamic_complexity,MAX(value) FILTER (WHERE field=26) AS dynamic_complexity,MAX(field=27) AS has_popularity,MAX(value) FILTER (WHERE field=27) AS popularity,MAX(field=28) AS has_gain,MAX(value) FILTER (WHERE field=28) AS gain,MAX(field=29) AS has_label,MAX(value) FILTER (WHERE field=29) AS label,MAX(field=1) AS has_genre,MAX(value) FILTER (WHERE field=1) AS genre,MAX(field=2) AS has_bpm,MAX(value) FILTER (WHERE field=2) AS bpm,MAX(field=4) AS has_danceability,MAX(value) FILTER (WHERE field=4) AS danceability,MAX(field=5) AS has_mb_recording_id,MAX(value) FILTER (WHERE field=5) AS mb_recording_id,MAX(field=6) AS has_music_key,MAX(value) FILTER (WHERE field=6) AS music_key,MAX(field=7) AS has_music_scale,MAX(value) FILTER (WHERE field=7) AS music_scale,MAX(field=8) AS has_mood_happy,MAX(value) FILTER (WHERE field=8) AS mood_happy,MAX(field=9) AS has_mood_sad,MAX(value) FILTER (WHERE field=9) AS mood_sad,MAX(field=10) AS has_mood_relaxed,MAX(value) FILTER (WHERE field=10) AS mood_relaxed,MAX(field=11) AS has_mood_acoustic,MAX(value) FILTER (WHERE field=11) AS mood_acoustic,MAX(field=12) AS has_instrumental,MAX(value) FILTER (WHERE field=12) AS instrumental,MAX(genre_key) FILTER (WHERE field=1) AS genre_key FROM choices) SELECT CASE WHEN c.has_orig_title THEN c.orig_title ELSE s.orig_title END,CASE WHEN c.has_orig_artist THEN c.orig_artist ELSE s.orig_artist END,CASE WHEN c.has_album THEN c.album ELSE s.album END,CASE WHEN c.has_duration_s THEN c.duration_s ELSE s.duration_s END,CASE WHEN c.has_available THEN c.available ELSE CASE WHEN (SELECT video_id FROM track_sources WHERE id=NEW.id) IS NULL THEN 0 ELSE s.available END END,CASE WHEN c.has_video_type THEN c.video_type ELSE s.video_type END,CASE WHEN c.has_artist_browse_id THEN c.artist_browse_id ELSE s.artist_browse_id END,CASE WHEN c.has_album_browse_id THEN c.album_browse_id ELSE s.album_browse_id END,CASE WHEN c.has_thumbnail THEN c.thumbnail ELSE s.thumbnail END,CASE WHEN c.has_mb_year THEN c.mb_year ELSE s.mb_year END,CASE WHEN c.has_loudness THEN c.loudness ELSE s.loudness END,CASE WHEN c.has_dynamic_complexity THEN c.dynamic_complexity ELSE s.dynamic_complexity END,CASE WHEN c.has_popularity THEN c.popularity ELSE s.popularity END,CASE WHEN c.has_gain THEN c.gain ELSE s.gain END,CASE WHEN c.has_label THEN c.label ELSE s.label END FROM chosen c JOIN track_sources s ON s.id=NEW.id) WHERE id=NEW.id;"
)

PREDECESSOR_TRIGGERS = {
    'metadata_selections_insert_recordings': (
        "CREATE TRIGGER metadata_selections_insert_recordings BEFORE INSERT ON recordings\n"
        "        WHEN NEW.metadata_selections<>'{}' BEGIN SELECT RAISE(ABORT,'Select metadata after admitting its subject'); END"
    ),
    'metadata_selections_insert_track_sources': (
        "CREATE TRIGGER metadata_selections_insert_track_sources BEFORE INSERT ON track_sources\n"
        "        WHEN NEW.metadata_selections<>'{}' BEGIN SELECT RAISE(ABORT,'Select metadata after admitting its subject'); END"
    ),
    'metadata_selections_keep_recordings': (
        "CREATE TRIGGER metadata_selections_keep_recordings BEFORE DELETE ON recordings\n"
        "        WHEN EXISTS(SELECT 1 FROM json_each(OLD.metadata_selections) choice WHERE choice.value->>'$[1]' IS NOT NULL)\n"
        "        BEGIN SELECT RAISE(ABORT,'FOREIGN KEY constraint failed'); END"
    ),
    'metadata_selections_keep_track_sources': (
        "CREATE TRIGGER metadata_selections_keep_track_sources BEFORE DELETE ON track_sources\n"
        "        WHEN EXISTS(SELECT 1 FROM json_each(OLD.metadata_selections) choice WHERE choice.value->>'$[1]' IS NOT NULL)\n"
        "        BEGIN SELECT RAISE(ABORT,'FOREIGN KEY constraint failed'); END"
    ),
    'metadata_selections_valid_recordings': (
        "CREATE TRIGGER metadata_selections_valid_recordings\n"
        "            BEFORE UPDATE OF metadata_selections ON recordings\n"
        "            WHEN NEW.metadata_selections IS NOT OLD.metadata_selections AND EXISTS (\n"
        "                SELECT 1 FROM json_each(NEW.metadata_selections) choice\n"
        "                WHERE choice.key NOT IN ('genre','bpm','danceability','mb_recording_id','music_key','music_scale','mood_happy','mood_sad','mood_relaxed','mood_acoustic','instrumental','energy') OR choice.type IS NOT 'array'\n"
        "                   OR json_array_length(choice.value)<>5\n"
        "                   OR choice.value->>'$[0]' IS NOT NULL OR choice.value->>'$[1]' IS NOT NULL\n"
        "                   OR choice.value->>'$[2]' IS NOT NULL OR choice.value->>'$[3]' IS NOT NULL\n"
        "                   OR NOT EXISTS (SELECT 1 FROM enrichment_provider_config p\n"
        "                       WHERE p.metadata_provider_id=choice.value->>'$[4]')\n"
        "            ) BEGIN SELECT RAISE(ABORT,'Invalid metadata selection for this subject'); END"
    ),
    'metadata_selections_valid_track_sources': (
        "CREATE TRIGGER metadata_selections_valid_track_sources\n"
        "            BEFORE UPDATE OF metadata_selections ON track_sources\n"
        "            WHEN NEW.metadata_selections IS NOT OLD.metadata_selections AND EXISTS (\n"
        "                SELECT 1 FROM json_each(NEW.metadata_selections) choice\n"
        "                WHERE choice.key NOT IN ('title','artist','orig_title','orig_artist','album','duration_s','available','video_type','artist_browse_id','album_browse_id','thumbnail','mb_year','loudness','dynamic_complexity','popularity','gain','label') OR choice.type IS NOT 'array'\n"
        "                   OR json_array_length(choice.value)<>5\n"
        "                   OR choice.value->>'$[0]' IS NOT NULL OR choice.value->>'$[1]' IS NOT NULL\n"
        "                   OR choice.value->>'$[2]' IS NOT NULL OR choice.value->>'$[3]' IS NOT NULL\n"
        "                   OR NOT EXISTS (SELECT 1 FROM enrichment_provider_config p\n"
        "                       WHERE p.metadata_provider_id=choice.value->>'$[4]')\n"
        "            ) BEGIN SELECT RAISE(ABORT,'Invalid metadata selection for this subject'); END"
    ),
    'recording_metadata_corrections_refresh': (
        "CREATE TRIGGER recording_metadata_corrections_refresh AFTER UPDATE OF metadata_corrections ON recordings "
        "WHEN NEW.metadata_corrections IS NOT OLD.metadata_corrections AND (NEW.metadata_corrections->'$[#-1]')->>2 IN "
        "('title','artist','genre','bpm','danceability','mb_recording_id','music_key','music_scale','mood_happy','mood_sad','mood_relaxed','mood_acoustic','instrumental') "
        f"BEGIN {_RECORDING_REFRESH_BODY} WHERE id IN (NEW.id); END"
    ),
    'recording_metadata_entry_moved': (
        "CREATE TRIGGER recording_metadata_entry_moved AFTER UPDATE OF recording_id ON track_sources "
        f"WHEN OLD.recording_id IS NOT NEW.recording_id BEGIN {_RECORDING_REFRESH_BODY} WHERE id IN (OLD.recording_id, NEW.recording_id);"
        "UPDATE recordings SET primary_credit_artist_id=(\n"
        "            SELECT MIN(a.artist_id) FROM track_sources e JOIN entry_artists a ON a.entry_id=e.id\n"
        "            WHERE e.recording_id=recordings.id\n"
        "        ) WHERE id IN (OLD.recording_id, NEW.recording_id); "
        "DELETE FROM recording_additional_artists WHERE recording_id IN (OLD.recording_id, NEW.recording_id); "
        "INSERT INTO recording_additional_artists(recording_id,artist_id)\n"
        "        SELECT DISTINCT e.recording_id,a.artist_id\n"
        "        FROM track_sources e JOIN entry_artists a ON a.entry_id=e.id\n"
        "        JOIN recordings r ON r.id=e.recording_id\n"
        "        WHERE e.recording_id IN (OLD.recording_id, NEW.recording_id) AND a.artist_id<>r.primary_credit_artist_id; END"
    ),
    'recording_metadata_entry_removed': (
        f"CREATE TRIGGER recording_metadata_entry_removed AFTER DELETE ON track_sources  BEGIN {_RECORDING_REFRESH_BODY} WHERE id IN (OLD.recording_id);"
        "UPDATE recordings SET primary_credit_artist_id=(\n"
        "            SELECT MIN(a.artist_id) FROM track_sources e JOIN entry_artists a ON a.entry_id=e.id\n"
        "            WHERE e.recording_id=recordings.id\n"
        "        ) WHERE id IN (OLD.recording_id); "
        "DELETE FROM recording_additional_artists WHERE recording_id IN (OLD.recording_id); "
        "INSERT INTO recording_additional_artists(recording_id,artist_id)\n"
        "        SELECT DISTINCT e.recording_id,a.artist_id\n"
        "        FROM track_sources e JOIN entry_artists a ON a.entry_id=e.id\n"
        "        JOIN recordings r ON r.id=e.recording_id\n"
        "        WHERE e.recording_id IN (OLD.recording_id) AND a.artist_id<>r.primary_credit_artist_id; END"
    ),
    'recording_metadata_entry_values': (
        "CREATE TRIGGER recording_metadata_entry_values AFTER UPDATE OF effective_orig_title,effective_orig_artist,effective_album,effective_duration_s,effective_available,effective_video_type,effective_artist_browse_id,effective_album_browse_id,effective_thumbnail,effective_mb_year,effective_loudness,effective_dynamic_complexity,effective_popularity,effective_gain,effective_label ON track_sources  "
        f"BEGIN {_RECORDING_REFRESH_BODY} WHERE id IN (NEW.recording_id); END"
    ),
    'recording_metadata_provider_values': (
        "CREATE TRIGGER recording_metadata_provider_values AFTER UPDATE OF title,artist,genre_key,unresolved_genre,bpm,danceability,mb_recording_id,music_key,music_scale,mood_happy,mood_sad,mood_relaxed,mood_acoustic,instrumental ON recordings  "
        f"BEGIN {_RECORDING_REFRESH_BODY} WHERE id IN (NEW.id); END"
    ),
    'retain_runtime_choice_genre_key_delete': (
        "CREATE TRIGGER retain_runtime_choice_genre_key_delete\n"
        "                BEFORE DELETE ON genre_catalog WHEN OLD.key IS NOT NULL \n"
        "                AND EXISTS(SELECT 1 FROM current_runtime_choices WHERE genre_key=OLD.key)\n"
        "                BEGIN SELECT RAISE(ABORT,'FOREIGN KEY constraint failed'); END"
    ),
    'retain_runtime_choice_genre_key_update': (
        "CREATE TRIGGER retain_runtime_choice_genre_key_update\n"
        "                BEFORE UPDATE OF key ON genre_catalog WHEN OLD.key IS NOT NULL AND NEW.key IS NOT OLD.key\n"
        "                AND EXISTS(SELECT 1 FROM current_runtime_choices WHERE genre_key=OLD.key)\n"
        "                BEGIN SELECT RAISE(ABORT,'FOREIGN KEY constraint failed'); END"
    ),
    'retain_runtime_choice_provider_id_delete': (
        "CREATE TRIGGER retain_runtime_choice_provider_id_delete\n"
        "                BEFORE DELETE ON enrichment_provider_config WHEN OLD.metadata_provider_id IS NOT NULL \n"
        "                AND EXISTS(SELECT 1 FROM current_runtime_choices WHERE provider_id=OLD.metadata_provider_id)\n"
        "                BEGIN SELECT RAISE(ABORT,'FOREIGN KEY constraint failed'); END"
    ),
    'retain_runtime_choice_provider_id_update': (
        "CREATE TRIGGER retain_runtime_choice_provider_id_update\n"
        "                BEFORE UPDATE OF metadata_provider_id ON enrichment_provider_config WHEN OLD.metadata_provider_id IS NOT NULL AND NEW.metadata_provider_id IS NOT OLD.metadata_provider_id\n"
        "                AND EXISTS(SELECT 1 FROM current_runtime_choices WHERE provider_id=OLD.metadata_provider_id)\n"
        "                BEGIN SELECT RAISE(ABORT,'FOREIGN KEY constraint failed'); END"
    ),
    'retained_metadata_selection_provider': (
        "CREATE TRIGGER retained_metadata_selection_provider BEFORE DELETE ON enrichment_provider_config\n"
        "        WHEN OLD.metadata_provider_id IS NOT NULL AND EXISTS(SELECT 1 FROM current_metadata_selections\n"
        "            WHERE runtime_provider_id=OLD.metadata_provider_id)\n"
        "        BEGIN SELECT RAISE(ABORT,'FOREIGN KEY constraint failed'); END"
    ),
    'track_source_metadata_insert': (
        f"CREATE TRIGGER track_source_metadata_insert AFTER INSERT ON track_sources BEGIN {_SOURCE_REFRESH_BODY} END"
    ),
    'track_source_metadata_update': (
        "CREATE TRIGGER track_source_metadata_update AFTER UPDATE OF title,artist,orig_title,orig_artist,album,duration_s,available,video_type,artist_browse_id,album_browse_id,thumbnail,mb_year,loudness,dynamic_complexity,popularity,gain,label,video_id ON track_sources "
        "WHEN OLD.title IS NOT NEW.title OR OLD.artist IS NOT NEW.artist OR OLD.orig_title IS NOT NEW.orig_title OR OLD.orig_artist IS NOT NEW.orig_artist OR OLD.album IS NOT NEW.album OR OLD.duration_s IS NOT NEW.duration_s OR OLD.available IS NOT NEW.available OR OLD.video_type IS NOT NEW.video_type OR OLD.artist_browse_id IS NOT NEW.artist_browse_id OR OLD.album_browse_id IS NOT NEW.album_browse_id OR OLD.thumbnail IS NOT NEW.thumbnail OR OLD.mb_year IS NOT NEW.mb_year OR OLD.loudness IS NOT NEW.loudness OR OLD.dynamic_complexity IS NOT NEW.dynamic_complexity OR OLD.popularity IS NOT NEW.popularity OR OLD.gain IS NOT NEW.gain OR OLD.label IS NOT NEW.label OR OLD.video_id IS NOT NEW.video_id "
        f"BEGIN {_SOURCE_REFRESH_BODY} END"
    ),
    'track_source_runtime_choice_refresh': (
        "CREATE TRIGGER track_source_runtime_choice_refresh AFTER UPDATE OF runtime_metadata_choices ON track_sources "
        f"WHEN NEW.runtime_metadata_choices IS NOT OLD.runtime_metadata_choices BEGIN {_SOURCE_REFRESH_BODY} END"
    ),
    'track_source_runtime_choice_validate': (
        "CREATE TRIGGER track_source_runtime_choice_validate BEFORE UPDATE OF runtime_metadata_choices ON track_sources\n"
        "        WHEN NEW.runtime_metadata_choices IS NOT OLD.runtime_metadata_choices AND EXISTS(SELECT 1 FROM json_each(NEW.runtime_metadata_choices) c\n"
        "            WHERE c.key IS NOT CAST(CAST(c.key AS INTEGER) AS TEXT) OR CAST(c.key AS INTEGER) NOT BETWEEN 1 AND 29\n"
        "              OR c.type IS NOT 'array' OR json_array_length(c.value)<>7\n"
        "              OR NOT COALESCE(typeof(c.value->>0)='integer' AND (c.value->>0)>0\n"
        "                AND typeof(c.value->>2)='integer' AND (c.value->>2)>0 AND typeof(c.value->>3)='integer'\n"
        "                AND EXISTS(SELECT 1 FROM enrichment_provider_config p WHERE p.metadata_provider_id=(c.value->>1))\n"
        "                AND CASE c.value->>3\n"
        "                    WHEN 0 THEN (c.value->>4) IS NULL AND (c.value->>5) IS NULL AND (c.value->>6) IS NULL\n"
        "                    WHEN 1 THEN (c.value->>4) IS NULL AND (c.value->>5) IS NULL AND (c.value->>6) IS NULL\n"
        "                    WHEN 4 THEN (c.value->>4) IS NULL AND typeof(c.value->>5) IN ('integer','real') AND (c.value->>6) IS NULL\n"
        "                    WHEN 5 THEN (c.value->>4) IS NULL AND (c.value->>5) IS NULL AND EXISTS(\n"
        "                        SELECT 1 FROM genre_catalog g WHERE g.key=(c.value->>6))\n"
        "                    ELSE (c.value->>3) IN (2,3,6) AND typeof(c.value->>4)='text'\n"
        "                        AND (c.value->>5) IS NULL AND (c.value->>6) IS NULL END,0))\n"
        "        BEGIN SELECT RAISE(ABORT,'Invalid runtime choice for upload'); END"
    ),
}
DROPPED_TRIGGERS = tuple(PREDECESSOR_TRIGGERS)


def predecessor(statements):
    skip_prefixes = (
        *(f'CREATE TABLE {t} ' for t in NEW_TABLES),
        *(f'CREATE TABLE "{t}" ' for t in NEW_TABLES),
        *(f'CREATE INDEX {ix} ' for ix in NEW_INDEXES),
        *(f'CREATE UNIQUE INDEX {ix} ' for ix in NEW_INDEXES),
    )
    result = []
    for sql in statements:
        if sql.startswith(skip_prefixes):
            continue
        matched_view = next((v for v in PREDECESSOR_VIEWS if sql.startswith(f'CREATE VIEW {v} ')), None)
        if matched_view is not None:
            sql = PREDECESSOR_VIEWS[matched_view]
        elif sql.startswith(('CREATE TABLE recordings ', 'CREATE TABLE "recordings" ')):
            sql = sql.replace(
                "discovery_views TEXT NOT NULL DEFAULT '{}' CHECK(json_type(discovery_views)='object')",
                "discovery_views TEXT NOT NULL DEFAULT '{}' CHECK(json_type(discovery_views)='object'), "
                + OLD_RECORDING_METADATA_COLS,
                1,
            )
        elif sql.startswith(('CREATE TABLE track_sources ', 'CREATE TABLE "track_sources" ')):
            sql = sql.replace(', ' + CORRECTED_MASK_COL, '', 1)
            sql = sql.replace(
                'playback_preferred INTEGER NOT NULL DEFAULT 0 CHECK(playback_preferred IN (0,1)),',
                'playback_preferred INTEGER NOT NULL DEFAULT 0 CHECK(playback_preferred IN (0,1)),'
                + OLD_TRACK_SOURCE_METADATA_COLS + ',',
                1,
            )
        result.append(sql)
    return (*result, *DROPPED_INDEXES.values(), *PREDECESSOR_TRIGGERS.values())


def _decode_json(raw, expected_type, message):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise MigrationError(message) from exc
    if not isinstance(value, expected_type):
        raise MigrationError(message)
    return value


def _split_migrated_value(raw_val):
    if raw_val is None:
        return None, None, None
    if isinstance(raw_val, dict):
        if set(raw_val) != {'hex'} or not isinstance(raw_val.get('hex'), str):
            raise MigrationError('Invalid stored metadata history blob value')
        try:
            return None, None, bytes.fromhex(raw_val['hex'])
        except ValueError as exc:
            raise MigrationError('Invalid stored metadata history hex payload') from exc
    if isinstance(raw_val, bool):
        return None, int(raw_val), None
    if isinstance(raw_val, (int, float)):
        if isinstance(raw_val, float) and not math.isfinite(raw_val):
            raise MigrationError('Non-finite stored metadata history numeric value')
        return None, raw_val, None
    if isinstance(raw_val, str):
        return raw_val, None, None
    raise MigrationError('Unsupported stored metadata history value')


def install(conn, _context):
    present_triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(DROPPED_TRIGGERS) <= present_triggers:
        raise MigrationError('Incomplete catalog metadata trigger inventory')
    present_indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
    if not set(DROPPED_INDEXES) <= present_indexes:
        raise MigrationError('Incomplete catalog metadata index inventory')

    # 1. source_metadata_choices <- track_sources.runtime_metadata_choices
    conn.execute(
        '''CREATE TABLE source_metadata_choices (
            entry_id INTEGER NOT NULL REFERENCES track_sources(id) ON DELETE CASCADE,
            field INTEGER NOT NULL CHECK(typeof(field)='integer' AND field BETWEEN 1 AND 29),
            id INTEGER NOT NULL UNIQUE CHECK(typeof(id)='integer' AND id>0),
            provider_id INTEGER NOT NULL REFERENCES enrichment_provider_config(metadata_provider_id),
            revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>0),
            kind INTEGER NOT NULL CHECK(typeof(kind)='integer' AND kind IN (0,1,2,3,4,5,6)),
            text_value TEXT,
            number_value REAL,
            genre_key TEXT REFERENCES genre_catalog(key),
            PRIMARY KEY(entry_id, field),
            CHECK(
                CASE kind
                    WHEN 0 THEN text_value IS NULL AND number_value IS NULL AND genre_key IS NULL
                    WHEN 1 THEN text_value IS NULL AND number_value IS NULL AND genre_key IS NULL
                    WHEN 4 THEN text_value IS NULL AND typeof(number_value) IN ('integer','real') AND genre_key IS NULL
                    WHEN 5 THEN text_value IS NULL AND number_value IS NULL AND genre_key IS NOT NULL
                    ELSE kind IN (2,3,6) AND typeof(text_value)='text' AND number_value IS NULL AND genre_key IS NULL
                END
            )
        )'''
    )
    conn.execute(
        'CREATE INDEX ix_source_metadata_choices_provider ON source_metadata_choices(provider_id)'
    )
    conn.execute(
        'CREATE INDEX ix_source_metadata_choices_genre '
        'ON source_metadata_choices(genre_key) WHERE genre_key IS NOT NULL'
    )

    choice_rows = []
    max_choice_id = 0
    for entry_id, raw_choices in conn.execute(
        "SELECT id, runtime_metadata_choices FROM track_sources WHERE runtime_metadata_choices<>'{}' ORDER BY id"
    ).fetchall():
        choices = _decode_json(raw_choices, dict, 'Invalid stored runtime metadata choices')
        for field_key, arr in choices.items():
            if (
                not isinstance(field_key, str)
                or not field_key.isdigit()
                or not isinstance(arr, list)
                or len(arr) != 7
                or type(arr[0]) is not int
                or arr[0] <= 0
                or type(arr[1]) is not int
                or type(arr[2]) is not int
                or arr[2] <= 0
                or type(arr[3]) is not int
            ):
                raise MigrationError('Invalid stored runtime metadata choice entry')
            field_code = int(field_key)
            max_choice_id = max(max_choice_id, arr[0])
            choice_rows.append((entry_id, field_code, arr[0], arr[1], arr[2], arr[3], arr[4], arr[5], arr[6]))
            if len(choice_rows) >= 4096:
                conn.executemany(
                    'INSERT INTO source_metadata_choices('
                    'entry_id,field,id,provider_id,revision,kind,text_value,number_value,genre_key'
                    ') VALUES (?,?,?,?,?,?,?,?,?)',
                    choice_rows,
                )
                choice_rows.clear()
    if choice_rows:
        conn.executemany(
            'INSERT INTO source_metadata_choices('
            'entry_id,field,id,provider_id,revision,kind,text_value,number_value,genre_key'
            ') VALUES (?,?,?,?,?,?,?,?,?)',
            choice_rows,
        )
    if max_choice_id > int(worker_settings.read(conn, 'metadata_choice_id_high_water', '0')):
        conn.execute(
            'INSERT INTO settings(key,value) VALUES (?,?) '
            'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            ('metadata_choice_id_high_water', str(max_choice_id)),
        )

    # 2. field_metadata_selections <- recordings.metadata_selections & track_sources.metadata_selections
    rec_fields = metadata_selections.fields_sql('recording')
    entry_fields = metadata_selections.fields_sql('entry')
    conn.execute(
        f'''CREATE TABLE field_metadata_selections (
            id INTEGER PRIMARY KEY,
            recording_id INTEGER REFERENCES recordings(id) ON DELETE CASCADE,
            entry_id INTEGER REFERENCES track_sources(id) ON DELETE CASCADE,
            field TEXT NOT NULL,
            observation_id INTEGER,
            attribution_status TEXT CHECK(attribution_status IN ('evidenced','legacy_unresolved')),
            legacy_source TEXT,
            selected_at REAL,
            runtime_provider_id INTEGER REFERENCES enrichment_provider_config(metadata_provider_id),
            CHECK((recording_id IS NULL) <> (entry_id IS NULL)),
            CHECK(
                (recording_id IS NOT NULL AND field IN ({rec_fields}))
                OR (entry_id IS NOT NULL AND field IN ({entry_fields}))
            )
        )'''
    )
    conn.execute(
        'CREATE UNIQUE INDEX uq_field_metadata_selections_recording '
        'ON field_metadata_selections(recording_id, field) WHERE recording_id IS NOT NULL'
    )
    conn.execute(
        'CREATE UNIQUE INDEX uq_field_metadata_selections_entry '
        'ON field_metadata_selections(entry_id, field) WHERE entry_id IS NOT NULL'
    )
    conn.execute(
        'CREATE INDEX ix_field_metadata_selections_provider '
        'ON field_metadata_selections(runtime_provider_id) WHERE runtime_provider_id IS NOT NULL'
    )

    selection_rows = []
    for scope, owner in (('recording', 'recordings'), ('entry', 'track_sources')):
        for subject_id, raw_sel in conn.execute(
            f"SELECT id, metadata_selections FROM {owner} WHERE metadata_selections<>'{{}}' ORDER BY id"
        ).fetchall():
            sel_map = _decode_json(raw_sel, dict, 'Invalid stored metadata selections')
            for field_name, arr in sel_map.items():
                if not isinstance(arr, list) or len(arr) != 5:
                    raise MigrationError('Invalid stored metadata selection tuple')
                rec_id = subject_id if scope == 'recording' else None
                ent_id = subject_id if scope == 'entry' else None
                selection_rows.append((rec_id, ent_id, field_name, arr[0], arr[1], arr[2], arr[3], arr[4]))
                if len(selection_rows) >= 4096:
                    conn.executemany(
                        'INSERT INTO field_metadata_selections('
                        'recording_id,entry_id,field,observation_id,attribution_status,'
                        'legacy_source,selected_at,runtime_provider_id'
                        ') VALUES (?,?,?,?,?,?,?,?)',
                        selection_rows,
                    )
                    selection_rows.clear()
    if selection_rows:
        conn.executemany(
            'INSERT INTO field_metadata_selections('
            'recording_id,entry_id,field,observation_id,attribution_status,'
            'legacy_source,selected_at,runtime_provider_id'
            ') VALUES (?,?,?,?,?,?,?,?)',
            selection_rows,
        )

    # 3. track_sources.corrected_fields_mask <- track_sources.metadata_corrected_fields
    conn.execute('ALTER TABLE track_sources ADD COLUMN ' + CORRECTED_MASK_COL)
    mask_updates = []
    for entry_id, raw_corrected in conn.execute(
        "SELECT id, metadata_corrected_fields FROM track_sources WHERE metadata_corrected_fields<>'{}' ORDER BY id"
    ).fetchall():
        corrected = _decode_json(raw_corrected, dict, 'Invalid stored metadata corrected fields')
        mask = 0
        for field_name, flag in corrected.items():
            if flag:
                try:
                    mask |= corrected_field_bit(field_name)
                except ValueError as exc:
                    raise MigrationError(f'Invalid corrected metadata field: {field_name}') from exc
        if mask:
            mask_updates.append((mask, entry_id))
    if mask_updates:
        conn.executemany(
            'UPDATE track_sources SET corrected_fields_mask=? WHERE id=?',
            mask_updates,
        )

    # 4. recording_metadata_events <- recordings.metadata_provider_history & recordings.metadata_corrections
    conn.execute(
        '''CREATE TABLE recording_metadata_events (
            id INTEGER PRIMARY KEY,
            recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
            entry_id INTEGER,
            field TEXT NOT NULL,
            source TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('select','edit','resolve','reset')),
            text_value TEXT,
            number_value REAL,
            blob_value BLOB,
            genre_key TEXT,
            changed_at REAL NOT NULL,
            CHECK((text_value IS NOT NULL) + (number_value IS NOT NULL) + (blob_value IS NOT NULL) <= 1)
        )'''
    )
    conn.execute(
        'CREATE INDEX ix_recording_metadata_events_recording '
        'ON recording_metadata_events(recording_id, operation, id)'
    )

    raw_events = []
    max_event_id = int(worker_settings.read(conn, 'metadata_history_high_water', '0'))
    for recording_id, raw_provider, raw_corrections in conn.execute(
        "SELECT id, metadata_provider_history, metadata_corrections FROM recordings "
        "WHERE metadata_provider_history<>'[]' OR metadata_corrections<>'[]' ORDER BY id"
    ).fetchall():
        for raw_list in (raw_provider, raw_corrections):
            events = _decode_json(raw_list, list, 'Invalid stored recording metadata history')
            for item in events:
                if (
                    not isinstance(item, list)
                    or len(item) not in (8, 9)
                    or (item[1] is not None and type(item[1]) is not int)
                    or not isinstance(item[2], str)
                    or not isinstance(item[3], str)
                    or item[4] not in ('select', 'edit', 'resolve', 'reset')
                    or (item[6] is not None and not isinstance(item[6], str))
                    or type(item[7]) not in (int, float)
                    or not math.isfinite(item[7])
                ):
                    raise MigrationError('Invalid stored recording metadata event tuple')
                if type(item[0]) is int and item[0] > max_event_id:
                    max_event_id = item[0]
                raw_events.append((recording_id, item))

    seen_ids = set()
    event_rows = []
    evidence_docs = {}
    fallback_events = []
    for recording_id, item in raw_events:
        raw_id = item[0]
        text_val, num_val, blob_val = _split_migrated_value(item[5])
        ev = item[8] if len(item) == 9 else None
        if type(raw_id) is int and raw_id > 0 and raw_id not in seen_ids:
            seen_ids.add(raw_id)
            event_rows.append((
                raw_id, recording_id, item[1], item[2], item[3], item[4],
                text_val, num_val, blob_val, item[6], float(item[7]),
            ))
            if ev is not None:
                evidence_docs.setdefault(recording_id, {})[str(raw_id)] = ev
        else:
            fallback_events.append((recording_id, item, text_val, num_val, blob_val, ev))

    for recording_id, item, text_val, num_val, blob_val, ev in fallback_events:
        max_event_id += 1
        while max_event_id in seen_ids:
            max_event_id += 1
        seen_ids.add(max_event_id)
        event_rows.append((
            max_event_id, recording_id, item[1], item[2], item[3], item[4],
            text_val, num_val, blob_val, item[6], float(item[7]),
        ))
        if ev is not None:
            evidence_docs.setdefault(recording_id, {})[str(max_event_id)] = ev

    for start in range(0, len(event_rows), 4096):
        conn.executemany(
            'INSERT INTO recording_metadata_events('
            'id,recording_id,entry_id,field,source,operation,text_value,number_value,blob_value,genre_key,changed_at'
            ') VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            event_rows[start:start + 4096],
        )
    for recording_id, doc in evidence_docs.items():
        REDIRECTS.write(conn, f'metadata-events:{recording_id}', doc)
    if max_event_id > int(worker_settings.read(conn, 'metadata_history_high_water', '0')):
        conn.execute(
            'INSERT INTO settings(key,value) VALUES (?,?) '
            'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            ('metadata_history_high_water', str(max_event_id)),
        )

    # 5. Drop 20 metadata triggers, 3 JSON partial indexes, rewrite 5 views, and drop 6 retired JSON columns
    for name in DROPPED_TRIGGERS:
        conn.execute(f'DROP TRIGGER "{name}"')
    for name in DROPPED_INDEXES:
        conn.execute(f'DROP INDEX "{name}"')
    for name, view_sql in NEW_VIEWS.items():
        conn.execute(f'DROP VIEW "{name}"')
        conn.execute(view_sql)

    for col in ('metadata_selections', 'metadata_provider_history', 'metadata_corrections'):
        conn.execute(f'ALTER TABLE recordings DROP COLUMN {col}')
    for col in ('metadata_selections', 'runtime_metadata_choices', 'metadata_corrected_fields'):
        conn.execute(f'ALTER TABLE track_sources DROP COLUMN {col}')


def validate(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not set(NEW_TABLES) <= tables:
        raise MigrationError('Relational catalog metadata tables are missing')
    rec_cols = {row[1] for row in conn.execute('PRAGMA table_info(recordings)')}
    if {'metadata_selections', 'metadata_provider_history', 'metadata_corrections'} & rec_cols:
        raise MigrationError('Retired recording metadata JSON columns remain installed')
    source_cols = {row[1] for row in conn.execute('PRAGMA table_info(track_sources)')}
    if ({'metadata_selections', 'runtime_metadata_choices', 'metadata_corrected_fields'} & source_cols
            or 'corrected_fields_mask' not in source_cols):
        raise MigrationError('Track source metadata columns have not been converted')
    present_triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if set(DROPPED_TRIGGERS) & present_triggers:
        raise MigrationError('Retired catalog metadata triggers remain installed')
    present_indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
    if set(DROPPED_INDEXES) & present_indexes:
        raise MigrationError('Retired catalog metadata JSON indexes remain installed')
