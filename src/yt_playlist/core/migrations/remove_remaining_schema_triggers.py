"""Retire the final 6 persistent SQLite triggers so the installed schema has zero triggers."""
from ..schema_contract import MigrationError

NAME = 'remove_remaining_schema_triggers'
PREDECESSOR_TRIGGERS = {
    'collection_file_contract_insert': (
        "CREATE TRIGGER collection_file_contract_insert BEFORE INSERT ON collection_file_writes BEGIN SELECT CASE WHEN CASE NEW.kind WHEN 'metadata-delivery' THEN length(NEW.owner_id)<>64 OR NEW.owner_id GLOB '*[^0-9a-f]*' WHEN 'runtime-metadata' THEN json_type(NEW.owner_id) IS NOT 'array' OR json_array_length(NEW.owner_id)<>4 OR coalesce(NEW.owner_id->>0,'') NOT IN ('alternatives','native','choices','conflicts','history') OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' OR length(NEW.owner_id->>1)=0 OR json_type(NEW.owner_id,'$[2]') IS NOT 'text' OR length(NEW.owner_id->>2)=0 OR json_type(NEW.owner_id,'$[3]') NOT IN ('null','integer') WHEN 'listening-evidence' THEN json_type(NEW.owner_id) IS NOT 'array' OR json_array_length(NEW.owner_id)<>2 OR coalesce(NEW.owner_id->>0,'') NOT IN ('opportunity','response','forecast','artifact','report','checkpoint') OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' WHEN 'profile' THEN NEW.owner_id NOT IN ('recording','source') ELSE 0 END OR (NEW.kind IN ('metadata-delivery','runtime-metadata','listening-evidence','profile','prediction-provenance') AND NEW.byte_size>8388608) THEN RAISE(ABORT,'Invalid file receipt owner or size') WHEN NEW.kind='recommendation-output' AND CASE WHEN NOT json_valid(NEW.owner_id) THEN 1 ELSE json_type(NEW.owner_id) IS NOT 'array' OR json_array_length(NEW.owner_id)<>4 OR json_type(NEW.owner_id,'$[0]') IS NOT 'integer' OR NEW.owner_id->>0<=0 OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' OR json_type(NEW.owner_id,'$[2]') IS NOT 'text' OR json_type(NEW.owner_id,'$[3]') IS NOT 'text' OR NEW.byte_size>1048576 END THEN RAISE(ABORT,'Invalid recommendation file receipt') WHEN NEW.kind='vibe-model' AND (CAST(NEW.owner_id AS INTEGER)<=0 OR NEW.owner_id IS NOT CAST(CAST(NEW.owner_id AS INTEGER) AS TEXT)) THEN RAISE(ABORT,'Invalid shared Vibe model file identity') END; END"
    ),
    'collection_file_contract_update': (
        "CREATE TRIGGER collection_file_contract_update BEFORE UPDATE OF kind,owner_id,byte_size ON collection_file_writes BEGIN SELECT CASE WHEN CASE NEW.kind WHEN 'metadata-delivery' THEN length(NEW.owner_id)<>64 OR NEW.owner_id GLOB '*[^0-9a-f]*' WHEN 'runtime-metadata' THEN json_type(NEW.owner_id) IS NOT 'array' OR json_array_length(NEW.owner_id)<>4 OR coalesce(NEW.owner_id->>0,'') NOT IN ('alternatives','native','choices','conflicts','history') OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' OR length(NEW.owner_id->>1)=0 OR json_type(NEW.owner_id,'$[2]') IS NOT 'text' OR length(NEW.owner_id->>2)=0 OR json_type(NEW.owner_id,'$[3]') NOT IN ('null','integer') WHEN 'listening-evidence' THEN json_type(NEW.owner_id) IS NOT 'array' OR json_array_length(NEW.owner_id)<>2 OR coalesce(NEW.owner_id->>0,'') NOT IN ('opportunity','response','forecast','artifact','report','checkpoint') OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' WHEN 'profile' THEN NEW.owner_id NOT IN ('recording','source') ELSE 0 END OR (NEW.kind IN ('metadata-delivery','runtime-metadata','listening-evidence','profile','prediction-provenance') AND NEW.byte_size>8388608) THEN RAISE(ABORT,'Invalid file receipt owner or size') WHEN NEW.kind='recommendation-output' AND CASE WHEN NOT json_valid(NEW.owner_id) THEN 1 ELSE json_type(NEW.owner_id) IS NOT 'array' OR json_array_length(NEW.owner_id)<>4 OR json_type(NEW.owner_id,'$[0]') IS NOT 'integer' OR NEW.owner_id->>0<=0 OR json_type(NEW.owner_id,'$[1]') IS NOT 'text' OR json_type(NEW.owner_id,'$[2]') IS NOT 'text' OR json_type(NEW.owner_id,'$[3]') IS NOT 'text' OR NEW.byte_size>1048576 END THEN RAISE(ABORT,'Invalid recommendation file receipt') WHEN NEW.kind='vibe-model' AND (CAST(NEW.owner_id AS INTEGER)<=0 OR NEW.owner_id IS NOT CAST(CAST(NEW.owner_id AS INTEGER) AS TEXT)) THEN RAISE(ABORT,'Invalid shared Vibe model file identity') END; END"
    ),
    'enqueue_content_refresh': (
        "CREATE TRIGGER enqueue_content_refresh INSTEAD OF INSERT ON content_refreshes BEGIN\n"
        "        INSERT INTO content_refresh_queue(identity_key) VALUES(NEW.identity_key)\n"
        "        ON CONFLICT(identity_key) DO UPDATE SET revision=excluded.position WHERE NEW.bump;\n"
        "    END"
    ),
    'rec_content_recordings_delete': (
        "CREATE TRIGGER rec_content_recordings_delete AFTER DELETE ON recordings BEGIN\n"
        "        INSERT INTO content_refreshes(identity_key,bump) SELECT OLD.identity_key,1 WHERE OLD.identity_key IS NOT NULL;\n"
        "    END"
    ),
    'rec_content_recordings_update': (
        "CREATE TRIGGER rec_content_recordings_update AFTER UPDATE ON recordings WHEN OLD.identity_key IS NOT NEW.identity_key OR OLD.genre_key IS NOT NEW.genre_key OR OLD.unresolved_genre IS NOT NEW.unresolved_genre OR OLD.bpm IS NOT NEW.bpm OR OLD.danceability IS NOT NEW.danceability OR OLD.music_key IS NOT NEW.music_key OR OLD.music_scale IS NOT NEW.music_scale OR OLD.mood_happy IS NOT NEW.mood_happy OR OLD.mood_sad IS NOT NEW.mood_sad OR OLD.mood_relaxed IS NOT NEW.mood_relaxed OR OLD.mood_acoustic IS NOT NEW.mood_acoustic OR OLD.instrumental IS NOT NEW.instrumental BEGIN\n"
        "        INSERT INTO content_refreshes(identity_key,bump) SELECT OLD.identity_key,1\n"
        "            WHERE OLD.identity_key IS NOT NULL AND OLD.identity_key IS NOT NEW.identity_key;\n"
        "        INSERT INTO content_refreshes(identity_key,bump) SELECT NEW.identity_key,1 WHERE NEW.identity_key IS NOT NULL;\n"
        "    END"
    ),
    'write_unresolved_items': (
        "CREATE TRIGGER write_unresolved_items INSTEAD OF UPDATE ON unresolved_items BEGIN UPDATE track_sources SET title=NEW.title,artist=NEW.artist,orig_title=NEW.orig_title,orig_artist=NEW.orig_artist,album=NEW.album,duration_s=NEW.duration_s,available=NEW.available,video_type=NEW.video_type,artist_browse_id=NEW.artist_browse_id,album_browse_id=NEW.album_browse_id,thumbnail=NEW.thumbnail,mb_year=NEW.mb_year,loudness=NEW.loudness,dynamic_complexity=NEW.dynamic_complexity,popularity=NEW.popularity,gain=NEW.gain,label=NEW.label WHERE id=OLD.entry_id; END"
    ),
}
NAMES = tuple(PREDECESSOR_TRIGGERS)


def predecessor(statements):
    return (*statements, *(PREDECESSOR_TRIGGERS[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete remaining schema trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    remaining = [row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger' ORDER BY name")]
    if remaining:
        raise MigrationError('Persistent SQLite triggers remain: ' + remaining[0])
