"""The saved Radio offer has a dedicated file owner."""
import json

from yt_playlist.repos import recommendation_output_records, recommendation_outputs as files
from yt_playlist.core.file_collection import retained_reader


def _selection_run_exists(conn, run):
    return conn.execute('SELECT 1 FROM rec_model_selection_runs WHERE id=?', (run,)).fetchone() is not None


def _seed_source_id(conn, video):
    row = conn.execute('SELECT id FROM track_sources WHERE video_id=? ORDER BY id LIMIT 1', (video,)).fetchone()
    return row[0] if row is not None else None

KEYS = frozenset({'radio_seed_offer'})
OWNERS = {surface: owner for owner, (_, surface) in files.SAVED_OUTPUTS.items()}
MAX_RAW_BYTES = 512 * 1024


def prepare(key, raw):
    if key not in KEYS or not isinstance(raw, str) or len(raw.encode()) > MAX_RAW_BYTES:
        raise ValueError('Invalid saved recommendation output or byte budget')
    value = files.decode_json(raw)
    if not isinstance(value, dict) or not isinstance(value.get('tracks', []), list) or len(value.get('tracks', [])) > 1000:
        raise ValueError('Invalid saved Radio seed offer')
    for track in value.get('tracks', []):
        if not isinstance(track, dict):
            raise ValueError('Invalid Radio seed')
        recording = track.get('recording_id')
        canonical = (type(recording) is int and 0 < recording < 2 ** 63
                     and isinstance(track.get('key'), str) and bool(track['key']))
        # Installed offers can still identify a YouTube source. New offers carry
        # the recording, including songs with no YouTube source.
        video = track.get('video_id')
        if not canonical and not (isinstance(video, str) and video):
            raise ValueError('Radio seed has no recording identity')
    menu = value.get('menu_id')
    if menu is not None and (not isinstance(menu, str) or not 0 < len(menu.encode()) <= 4096):
        raise ValueError('Invalid saved seed menu identity')
    assignment = value.get('comparison') or {}
    if not isinstance(assignment, dict):
        raise ValueError('Invalid saved seed comparison')
    run = assignment.get('run_id')
    if run is not None and (type(run) is not int or not 0 < run < 2 ** 63):
        raise ValueError('Invalid saved seed comparison run')
    return value, None, files.encode(key, '', raw)


def prepare_record(key, raw):
    value, observed, encoded = prepare(key, raw)
    return {'value': value, 'observed': observed, 'encoded': encoded}


def put(conn, values):
    if not conn.in_transaction:
        raise ValueError('Saved recommendation output requires its outer transaction')
    if set(values) - KEYS:
        raise ValueError('Unknown saved recommendation owner')
    prepared = {key: prepare_record(key, raw) if raw else None for key, raw in values.items()}
    with retained_reader(files.directory(conn)):
        durable = {key: files.publish(conn, OWNERS[key], key, '', output['encoded'])
                   for key, output in prepared.items() if output is not None}
        register(conn, prepared, durable)


def register(conn, prepared, durable):
    """Replace the current saved file references and their captured metadata."""
    for key, output in prepared.items():
        owner = OWNERS[key]
        if output is None:
            recommendation_output_records.save_reference(conn, owner, None)
            continue
        value = output['value']
        filename, digest, size = durable[key]
        document = dict(filename=filename, content_digest=digest, byte_size=size)
        menu = value.get('menu_id')
        run = (value.get('comparison') or {}).get('run_id')
        known = run is not None and _selection_run_exists(conn, run)
        subjects = []
        for position, track in enumerate(value.get('tracks', [])):
            video = track.get('video_id')
            source_id = _seed_source_id(conn, video) if video else None
            subjects.append(dict(position=position, video_id=video, entry_id=source_id,
                                 recording_id=track.get('recording_id'),
                                 resolution_reason=None if source_id is not None else 'missing_entry'))
        document.update(menu_id=menu, comparison_run_id=run, run_ref=run if known else None,
                        run_resolution=None if run is None or known else 'missing_run',
                        seed_subjects=subjects)
        recommendation_output_records.save_reference(conn, owner, document)


def reference(conn, key):
    document = files.saved_reference(conn, OWNERS[key])
    return {field: document[field] for field in ('filename', 'content_digest', 'byte_size')} if document else None


def get(conn, key, default=None):
    with retained_reader(files.directory(conn)):
        row = reference(conn, key)
        if row is None:
            return default
        try:
            return files.read(row['filename'], row['content_digest'], row['byte_size'], surface=key, chunk_key='')
        except (OSError, ValueError):
            return default


def clear(conn):
    register(conn, {key: None for key in KEYS}, {})
