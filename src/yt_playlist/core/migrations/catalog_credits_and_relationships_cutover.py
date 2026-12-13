"""Replace SQLite JSON artist credits, relationship evidence, association history/work, and enrichment runs."""
import json
import math

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.association_work import STEP_BITS
from yt_playlist.repos.state_document_files import REDIRECTS, WORKERS

NAME = 'catalog_credits_and_relationships_cutover'
CONFIRMED_CREDIT_PREFIX = 'confirmed_recording_credit:'
SERIAL_SETTING = 'recording_association_serial'

NEW_TABLES = (
    'artist_credit_members',
    'recording_enrichment_runs',
    'source_association_events',
)
NEW_INDEXES = (
    'ix_artist_credit_members_artist',
    'ix_source_association_events_entry',
)

FIRST_ENRICHED_COL = (
    "first_enriched_at REAL CHECK(first_enriched_at IS NULL OR "
    "(typeof(first_enriched_at) IN ('integer','real') AND abs(first_enriched_at)<=1.7976931348623157e308))"
)
LAST_ENRICHED_COL = (
    "last_enriched_at REAL CHECK(last_enriched_at IS NULL OR "
    "(typeof(last_enriched_at) IN ('integer','real') AND abs(last_enriched_at)<=1.7976931348623157e308))"
)
OLD_ENRICHMENT_HISTORY_COL = (
    "enrichment_run_history TEXT NOT NULL DEFAULT '[]' CHECK(json_type(enrichment_run_history)='array')"
)

ASSOCIATION_WORK_ID_COL = (
    "association_work_id INTEGER CHECK(association_work_id IS NULL OR "
    "(typeof(association_work_id)='integer' AND association_work_id>0))"
)
ASSOCIATION_WORK_STEPS_COL = (
    "association_work_steps INTEGER NOT NULL DEFAULT 0 "
    "CHECK(typeof(association_work_steps)='integer' AND association_work_steps BETWEEN 0 AND 31)"
)
OLD_ASSOCIATION_COLS = (
    "association_history TEXT NOT NULL DEFAULT '[]' CHECK(json_type(association_history)='array'),"
    "association_work TEXT CHECK(association_work IS NULL OR "
    "(json_type(association_work)='object' AND json_type(association_work,'$.id') IS 'integer'))"
)

WORK_REFERENCE_COL = 'work_reference TEXT CHECK(work_reference IS NULL OR length(trim(work_reference))>0)'
INFERENCE_GROUP_COL = 'inference_group TEXT CHECK(inference_group IS NULL OR length(trim(inference_group))>0)'
INFERENCE_GROUP_RECORDED_COL = (
    'inference_group_recorded INTEGER NOT NULL DEFAULT 0 CHECK(inference_group_recorded IN (0,1))'
)

OLD_ARTIST_CREDITS_SQL = (
    'CREATE TABLE "artist_credits" (\n'
    '    id INTEGER PRIMARY KEY AUTOINCREMENT,\n'
    '    display_credit TEXT NOT NULL,\n'
    '    content_digest TEXT NOT NULL UNIQUE\n'
    "        CHECK(length(content_digest)=64 AND content_digest NOT GLOB '*[^0-9a-f]*'),\n"
    '    members_json TEXT NOT NULL\n'
    "        CHECK(json_valid(members_json) AND json_type(members_json)='array'\n"
    '              AND json_array_length(members_json) BETWEEN 1 AND 128)\n'
    ')'
)
OLD_RECORDING_RELATIONSHIPS_SQL = (
    'CREATE TABLE recording_relationships (\n'
    '        id INTEGER PRIMARY KEY,\n'
    '        recording_id INTEGER NOT NULL REFERENCES recordings(id),\n'
    '        kind TEXT NOT NULL,\n'
    '        work_id INTEGER REFERENCES musical_works(id),\n'
    '        related_recording_id INTEGER REFERENCES recordings(id),\n'
    '        version_group_id TEXT CHECK(length(trim(version_group_id)) > 0),\n'
    "        status TEXT NOT NULL CHECK(status IN ('candidate','accepted','rejected','withdrawn')),\n"
    '        source TEXT NOT NULL CHECK(length(trim(source)) > 0),\n'
    "        evidence TEXT NOT NULL CHECK(json_type(evidence) = 'object'),\n"
    '        matcher_version TEXT,\n'
    '        observed_at REAL NOT NULL,\n'
    '        change_id TEXT NOT NULL CHECK(length(trim(change_id)) > 0),\n'
    '        previous_id INTEGER UNIQUE REFERENCES recording_relationships(id),\n'
    '        CHECK(related_recording_id IS NULL OR related_recording_id <> recording_id),\n'
    '        CHECK((work_id IS NOT NULL) + (related_recording_id IS NOT NULL) +\n'
    '              (version_group_id IS NOT NULL) = 1),\n'
    '        CHECK(\n'
    "            (kind IN ('performance_of','component_of') AND work_id IS NOT NULL) OR\n"
    "            (kind = 'version_group' AND version_group_id IS NOT NULL) OR\n"
    "            (kind IN ('live_of','remix_of','edit_of','alternate_take_of','cover_of')\n"
    '                AND related_recording_id IS NOT NULL) OR\n'
    "            (kind IN ('samples','references') AND version_group_id IS NULL)\n"
    '        )\n'
    '    )'
)
OLD_ASSOCIATION_INDEX_SQL = (
    "CREATE UNIQUE INDEX ix_recording_association_unfinished "
    "ON track_sources((association_work->>'id')) WHERE association_work IS NOT NULL"
)
NEW_ASSOCIATION_INDEX_SQL = (
    'CREATE UNIQUE INDEX ix_recording_association_unfinished '
    'ON track_sources(association_work_id) WHERE association_work_id IS NOT NULL'
)
NEW_CATALOG_TRACKS_SQL = (
    'CREATE VIEW catalog_tracks AS '
    'SELECT e.id,e.recording_id,e.video_id,r.identity_key,'
    'r.effective_title AS title,r.effective_artist AS artist,'
    'e.effective_orig_title AS orig_title,e.effective_orig_artist AS orig_artist,'
    'e.effective_album AS album,e.effective_duration_s AS duration_s,'
    'e.effective_available AS available,e.effective_video_type AS video_type,'
    'e.effective_artist_browse_id AS artist_browse_id,e.effective_album_browse_id AS album_browse_id,'
    'e.effective_thumbnail AS thumbnail,e.effective_mb_year AS mb_year,'
    'e.effective_loudness AS loudness,e.effective_dynamic_complexity AS dynamic_complexity,'
    'e.effective_popularity AS popularity,e.effective_gain AS gain,e.effective_label AS label,'
    'COALESCE(g.name,r.effective_unresolved_genre) AS genre,'
    'r.effective_bpm AS bpm,r.effective_danceability AS danceability,'
    'r.effective_mb_recording_id AS mb_recording_id,r.effective_music_key AS music_key,'
    'r.effective_music_scale AS music_scale,r.effective_mood_happy AS mood_happy,'
    'r.effective_mood_sad AS mood_sad,r.effective_mood_relaxed AS mood_relaxed,'
    'r.effective_mood_acoustic AS mood_acoustic,r.effective_instrumental AS instrumental,'
    'r.created_at,r.first_enriched_at,r.last_enriched_at '
    'FROM track_sources e JOIN recordings r ON r.id=e.recording_id '
    'LEFT JOIN genre_catalog d ON d.key=r.effective_genre_key '
    'LEFT JOIN genre_catalog g ON g.key=COALESCE(d.redirect_key,r.effective_genre_key)'
)
OLD_CATALOG_TRACKS_SQL = NEW_CATALOG_TRACKS_SQL.replace(
    'r.first_enriched_at,r.last_enriched_at',
    "r.enrichment_run_history->>'$[0][1]' AS first_enriched_at,"
    "r.enrichment_run_history->>'$[#-1][1]' AS last_enriched_at",
    1,
)


def predecessor(statements):
    skip_prefixes = (
        *(f'CREATE TABLE {t} ' for t in NEW_TABLES),
        *(f'CREATE TABLE "{t}" ' for t in NEW_TABLES),
        *(f'CREATE INDEX {ix} ' for ix in NEW_INDEXES),
    )
    result = []
    for sql in statements:
        if sql.startswith(skip_prefixes):
            continue
        if sql.startswith(('CREATE TABLE artist_credits ', 'CREATE TABLE "artist_credits" ')):
            sql = OLD_ARTIST_CREDITS_SQL
        elif sql.startswith(('CREATE TABLE recording_relationships ', 'CREATE TABLE "recording_relationships" ')):
            sql = OLD_RECORDING_RELATIONSHIPS_SQL
        elif sql.startswith(('CREATE TABLE recordings ', 'CREATE TABLE "recordings" ')):
            sql = sql.replace(', ' + FIRST_ENRICHED_COL, '', 1).replace(', ' + LAST_ENRICHED_COL, '', 1)
            sql = sql.replace(
                ', acousticbrainz_cruise REAL',
                ', ' + OLD_ENRICHMENT_HISTORY_COL + ', acousticbrainz_cruise REAL',
                1,
            )
        elif sql.startswith(('CREATE TABLE track_sources ', 'CREATE TABLE "track_sources" ')):
            sql = sql.replace(', ' + ASSOCIATION_WORK_ID_COL, '', 1).replace(
                ', ' + ASSOCIATION_WORK_STEPS_COL, '', 1,
            )
            sql = sql.replace(
                'playback_preferred INTEGER NOT NULL DEFAULT 0 CHECK(playback_preferred IN (0,1)),',
                'playback_preferred INTEGER NOT NULL DEFAULT 0 CHECK(playback_preferred IN (0,1)),'
                + OLD_ASSOCIATION_COLS + ',',
                1,
            )
        elif sql.startswith('CREATE VIEW catalog_tracks '):
            sql = OLD_CATALOG_TRACKS_SQL
        elif sql.startswith('CREATE UNIQUE INDEX ix_recording_association_unfinished '):
            sql = OLD_ASSOCIATION_INDEX_SQL
        result.append(sql)
    return tuple(result)


def _decode_json(raw, expected_type, message):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise MigrationError(message) from exc
    if not isinstance(value, expected_type):
        raise MigrationError(message)
    return value


def install(conn, _context):
    # 1. artist_credit_members <- artist_credits.members_json
    conn.execute(
        '''CREATE TABLE artist_credit_members (
            credit_id INTEGER NOT NULL REFERENCES artist_credits(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK(typeof(position)='integer' AND position BETWEEN 0 AND 127),
            artist_id INTEGER REFERENCES artists(id),
            name TEXT NOT NULL CHECK(length(name)>0),
            provider TEXT CHECK(provider IS NULL OR length(provider)>0),
            raw_id TEXT,
            raw_browse_id TEXT,
            role TEXT,
            presence INTEGER NOT NULL DEFAULT 0 CHECK(typeof(presence)='integer' AND presence BETWEEN 0 AND 7),
            PRIMARY KEY(credit_id, position)
        ) WITHOUT ROWID'''
    )
    conn.execute(
        'CREATE INDEX ix_artist_credit_members_artist '
        'ON artist_credit_members(artist_id) WHERE artist_id IS NOT NULL'
    )
    member_rows = []
    for credit_id, raw_members in conn.execute(
        'SELECT id, members_json FROM artist_credits ORDER BY id'
    ).fetchall():
        members = _decode_json(raw_members, list, 'Invalid stored artist credit members')
        if not 1 <= len(members) <= 128:
            raise MigrationError('Invalid stored artist credit member count')
        for position, member in enumerate(members):
            if (
                not isinstance(member, list)
                or len(member) != 7
                or (member[0] is not None and type(member[0]) is not int)
                or not isinstance(member[1], str)
                or not member[1]
                or any(v is not None and not isinstance(v, str) for v in member[2:6])
                or (member[2] == '')
                or type(member[6]) is not int
                or not 0 <= member[6] <= 7
            ):
                raise MigrationError('Invalid stored artist credit member tuple')
            member_rows.append((credit_id, position, *member))
            if len(member_rows) >= 4096:
                conn.executemany(
                    'INSERT INTO artist_credit_members('
                    'credit_id,position,artist_id,name,provider,raw_id,raw_browse_id,role,presence'
                    ') VALUES (?,?,?,?,?,?,?,?,?)',
                    member_rows,
                )
                member_rows.clear()
    if member_rows:
        conn.executemany(
            'INSERT INTO artist_credit_members('
            'credit_id,position,artist_id,name,provider,raw_id,raw_browse_id,role,presence'
            ') VALUES (?,?,?,?,?,?,?,?,?)',
            member_rows,
        )
    conn.execute('ALTER TABLE artist_credits DROP COLUMN members_json')

    # 2. confirmed_recording_credit:<json> -> plain source + REDIRECTS proof file
    for obs_id, raw_source in conn.execute(
        "SELECT id, source FROM artist_credit_observations WHERE source LIKE 'confirmed_recording_credit:%' ORDER BY id"
    ).fetchall():
        payload = raw_source[len(CONFIRMED_CREDIT_PREFIX):]
        proof = _decode_json(payload, dict, 'Invalid stored confirmed recording credit proof')
        doc_name = f'credit-observation:{obs_id}'
        REDIRECTS.write(conn, doc_name, proof)
        if REDIRECTS.read(conn, doc_name) != proof:
            raise MigrationError('Confirmed recording credit proof conversion was incomplete')
    conn.execute(
        "UPDATE artist_credit_observations SET source='confirmed_recording_credit' "
        "WHERE source LIKE 'confirmed_recording_credit:%'"
    )
    conn.execute(
        "UPDATE entry_artists SET source='confirmed_recording_credit' "
        "WHERE source LIKE 'confirmed_recording_credit:%'"
    )

    # 3. recording_relationships.evidence -> work_reference / inference_group + per-recording REDIRECTS file
    conn.execute('ALTER TABLE recording_relationships ADD COLUMN ' + WORK_REFERENCE_COL)
    conn.execute('ALTER TABLE recording_relationships ADD COLUMN ' + INFERENCE_GROUP_COL)
    conn.execute('ALTER TABLE recording_relationships ADD COLUMN ' + INFERENCE_GROUP_RECORDED_COL)
    rel_docs = {}
    rel_col_updates = []
    for rel_id, recording_id, raw_evidence in conn.execute(
        'SELECT id, recording_id, evidence FROM recording_relationships ORDER BY recording_id, id'
    ).fetchall():
        evidence = _decode_json(raw_evidence, dict, 'Invalid stored recording relationship evidence')
        rel_docs.setdefault(recording_id, {})[str(rel_id)] = evidence
        raw_ref = evidence.get('work_reference')
        work_ref = raw_ref.strip() if isinstance(raw_ref, str) and raw_ref.strip() else None
        has_inf = int('inference_group' in evidence)
        raw_inf = evidence.get('inference_group') if has_inf else None
        inf_group = raw_inf.strip() if isinstance(raw_inf, str) and raw_inf.strip() else None
        if work_ref is not None or has_inf:
            rel_col_updates.append((work_ref, inf_group, has_inf, rel_id))
    if rel_col_updates:
        conn.executemany(
            'UPDATE recording_relationships SET work_reference=?, inference_group=?, '
            'inference_group_recorded=? WHERE id=?',
            rel_col_updates,
        )
    for recording_id, doc in rel_docs.items():
        doc_name = f'relationships:{recording_id}'
        REDIRECTS.write(conn, doc_name, doc)
    conn.execute('ALTER TABLE recording_relationships DROP COLUMN evidence')

    # 4. track_sources.association_history & association_work -> source_association_events + scalar/file work
    conn.execute(
        '''CREATE TABLE source_association_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id INTEGER NOT NULL REFERENCES track_sources(id) ON DELETE CASCADE,
            recording_id INTEGER NOT NULL,
            previous_recording_id INTEGER,
            source TEXT NOT NULL CHECK(length(trim(source))>0),
            review_id INTEGER,
            changed_at REAL
        )'''
    )
    conn.execute(
        'CREATE INDEX ix_source_association_events_entry '
        'ON source_association_events(entry_id, id)'
    )
    conn.execute('DROP INDEX ix_recording_association_unfinished')
    conn.execute('ALTER TABLE track_sources ADD COLUMN ' + ASSOCIATION_WORK_ID_COL)
    conn.execute('ALTER TABLE track_sources ADD COLUMN ' + ASSOCIATION_WORK_STEPS_COL)

    seen_event_ids = set()
    explicit_event_rows = []
    auto_event_entries = []
    assoc_proof_docs = {}
    pending_work_entries = []
    for entry_id, raw_history, raw_work in conn.execute(
        "SELECT id, association_history, association_work FROM track_sources "
        "WHERE association_history<>'[]' OR association_work IS NOT NULL ORDER BY id"
    ).fetchall():
        events = _decode_json(raw_history, list, 'Invalid stored source association history')
        id_remap = {}
        entry_proofs = {}
        for item in events:
            if (
                not isinstance(item, list)
                or len(item) != 6
                or type(item[1]) is not int
                or (item[2] is not None and type(item[2]) is not int)
                or not isinstance(item[3], str)
                or not item[3].strip()
                or (item[5] is not None and (type(item[5]) not in (int, float) or not math.isfinite(item[5])))
            ):
                raise MigrationError('Invalid stored source association event')
            raw_id, rec_id, prev_id, source, raw_ev, changed_at = item
            ev = (
                dict(raw_ev)
                if isinstance(raw_ev, dict)
                else _decode_json(raw_ev, dict, 'Invalid stored source association evidence')
                if raw_ev
                else {}
            )
            raw_review = ev.get('review_id')
            review_id = raw_review if isinstance(raw_review, int) and not isinstance(raw_review, bool) else None
            at_val = float(changed_at) if changed_at is not None else None
            if type(raw_id) is int and raw_id > 0 and raw_id not in seen_event_ids:
                seen_event_ids.add(raw_id)
                explicit_event_rows.append((raw_id, entry_id, rec_id, prev_id, source, review_id, at_val))
                if ev:
                    entry_proofs[str(raw_id)] = ev
            else:
                auto_event_entries.append((raw_id, entry_id, rec_id, prev_id, source, review_id, at_val, ev, id_remap))
        if entry_proofs:
            assoc_proof_docs[entry_id] = entry_proofs
        if raw_work is not None:
            work_obj = _decode_json(raw_work, dict, 'Invalid stored source association work')
            pending_work_entries.append((entry_id, work_obj, id_remap))

    if explicit_event_rows:
        conn.executemany(
            'INSERT INTO source_association_events('
            'id,entry_id,recording_id,previous_recording_id,source,review_id,changed_at'
            ') VALUES (?,?,?,?,?,?,?)',
            explicit_event_rows,
        )
    for raw_id, entry_id, rec_id, prev_id, source, review_id, at_val, ev, id_remap in auto_event_entries:
        assigned_id = conn.execute(
            'INSERT INTO source_association_events('
            'entry_id,recording_id,previous_recording_id,source,review_id,changed_at'
            ') VALUES (?,?,?,?,?,?)',
            (entry_id, rec_id, prev_id, source, review_id, at_val),
        ).lastrowid
        seen_event_ids.add(assigned_id)
        id_remap[raw_id] = assigned_id
        if ev:
            assoc_proof_docs.setdefault(entry_id, {})[str(assigned_id)] = ev

    for entry_id, proofs in assoc_proof_docs.items():
        REDIRECTS.write(conn, f'association-events:{entry_id}', proofs)

    for entry_id, work_obj, id_remap in pending_work_entries:
        work_id = id_remap.get(work_obj.get('id'), work_obj.get('id'))
        if type(work_id) is not int or work_id <= 0:
            raise MigrationError('Invalid stored source association work identity')
        raw_plan = work_obj.get('plan_json')
        plan_doc = (
            _decode_json(raw_plan, dict, 'Invalid stored source association recovery plan')
            if isinstance(raw_plan, str)
            else work_obj.get('plan')
        )
        if not isinstance(plan_doc, dict):
            raise MigrationError('Invalid stored source association recovery plan')
        steps_mask = sum(bit for step, bit in STEP_BITS.items() if work_obj.get(step))
        WORKERS.write(conn, f'association-plan:{work_id}', plan_doc)
        if WORKERS.read(conn, f'association-plan:{work_id}') != plan_doc:
            raise MigrationError('Source association recovery plan conversion was incomplete')
        conn.execute(
            'UPDATE track_sources SET association_work_id=?, association_work_steps=? WHERE id=?',
            (work_id, steps_mask, entry_id),
        )

    serial_row = conn.execute('SELECT value FROM settings WHERE key=?', (SERIAL_SETTING,)).fetchone()
    if serial_row is not None and serial_row[0] is not None:
        serial_val = int(serial_row[0])
        if serial_val > 0:
            if conn.execute(
                "SELECT 1 FROM sqlite_sequence WHERE name='source_association_events'"
            ).fetchone():
                conn.execute(
                    "UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name='source_association_events'",
                    (serial_val,),
                )
            else:
                conn.execute(
                    "INSERT INTO sqlite_sequence(name, seq) VALUES ('source_association_events', ?)",
                    (serial_val,),
                )
    conn.execute('DELETE FROM settings WHERE key=?', (SERIAL_SETTING,))
    conn.execute(NEW_ASSOCIATION_INDEX_SQL)
    conn.execute('ALTER TABLE track_sources DROP COLUMN association_history')
    conn.execute('ALTER TABLE track_sources DROP COLUMN association_work')

    # 5. recordings.enrichment_run_history -> recording_enrichment_runs + first_enriched_at / last_enriched_at
    conn.execute(
        '''CREATE TABLE recording_enrichment_runs (
            recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK(typeof(position)='integer' AND position>=0),
            run_id TEXT NOT NULL CHECK(length(run_id)>0),
            completed_at REAL NOT NULL CHECK(
                typeof(completed_at) IN ('integer','real') AND abs(completed_at)<=1.7976931348623157e308
            ),
            is_refresh INTEGER NOT NULL CHECK(is_refresh IN (0,1)),
            PRIMARY KEY(recording_id, position)
        ) WITHOUT ROWID'''
    )
    conn.execute('ALTER TABLE recordings ADD COLUMN ' + FIRST_ENRICHED_COL)
    conn.execute('ALTER TABLE recordings ADD COLUMN ' + LAST_ENRICHED_COL)

    run_rows = []
    date_updates = []
    for recording_id, raw_runs in conn.execute(
        "SELECT id, enrichment_run_history FROM recordings WHERE enrichment_run_history<>'[]' ORDER BY id"
    ).fetchall():
        runs = _decode_json(raw_runs, list, 'Invalid stored recording enrichment run history')
        for pos, entry in enumerate(runs):
            if (
                not isinstance(entry, list)
                or len(entry) != 3
                or not isinstance(entry[0], str)
                or not entry[0]
                or type(entry[1]) not in (int, float)
                or not math.isfinite(entry[1])
                or entry[2] not in (0, 1, False, True)
            ):
                raise MigrationError('Invalid stored recording enrichment run event')
            run_rows.append((recording_id, pos, entry[0], float(entry[1]), int(bool(entry[2]))))
            if len(run_rows) >= 4096:
                conn.executemany(
                    'INSERT INTO recording_enrichment_runs('
                    'recording_id,position,run_id,completed_at,is_refresh'
                    ') VALUES (?,?,?,?,?)',
                    run_rows,
                )
                run_rows.clear()
        if runs:
            date_updates.append((float(runs[0][1]), float(runs[-1][1]), recording_id))
    if run_rows:
        conn.executemany(
            'INSERT INTO recording_enrichment_runs('
            'recording_id,position,run_id,completed_at,is_refresh'
            ') VALUES (?,?,?,?,?)',
            run_rows,
        )
    if date_updates:
        conn.executemany(
            'UPDATE recordings SET first_enriched_at=?, last_enriched_at=? WHERE id=?',
            date_updates,
        )
    conn.execute('DROP VIEW catalog_tracks')
    conn.execute(NEW_CATALOG_TRACKS_SQL)
    conn.execute('ALTER TABLE recordings DROP COLUMN enrichment_run_history')


def validate(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not set(NEW_TABLES) <= tables:
        raise MigrationError('Catalog credit, association or enrichment tables are missing')
    credit_cols = {row[1] for row in conn.execute('PRAGMA table_info(artist_credits)')}
    if 'members_json' in credit_cols:
        raise MigrationError('Artist credit JSON column remains installed')
    rel_cols = {row[1] for row in conn.execute('PRAGMA table_info(recording_relationships)')}
    if ('evidence' in rel_cols
            or not {'work_reference', 'inference_group', 'inference_group_recorded'} <= rel_cols):
        raise MigrationError('Recording relationship columns have not been converted')
    source_cols = {row[1] for row in conn.execute('PRAGMA table_info(track_sources)')}
    if ({'association_history', 'association_work'} & source_cols
            or not {'association_work_id', 'association_work_steps'} <= source_cols):
        raise MigrationError('Track source association columns have not been converted')
    rec_cols = {row[1] for row in conn.execute('PRAGMA table_info(recordings)')}
    if ('enrichment_run_history' in rec_cols
            or not {'first_enriched_at', 'last_enriched_at'} <= rec_cols):
        raise MigrationError('Recording enrichment run columns have not been converted')
    if conn.execute(
        "SELECT 1 FROM artist_credit_observations WHERE source LIKE 'confirmed_recording_credit:%' LIMIT 1"
    ).fetchone() or conn.execute(
        "SELECT 1 FROM entry_artists WHERE source LIKE 'confirmed_recording_credit:%' LIMIT 1"
    ).fetchone():
        raise MigrationError('Embedded JSON remains in artist credit source labels')
    if conn.execute('SELECT 1 FROM settings WHERE key=?', (SERIAL_SETTING,)).fetchone():
        raise MigrationError('Retired recording association serial remains in settings')
