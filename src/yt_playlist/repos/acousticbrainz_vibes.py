"""SQL for locally fitted Vibe estimates and their verified inputs."""
import math

from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_COLUMNS as CLASSIFIER_COLUMNS
from yt_playlist.repos import acousticbrainz_projection as estimates
from yt_playlist.core.sql import in_placeholders

CLASSIFIER_PRESENT = CLASSIFIER_COLUMNS[0] + ' IS NOT NULL'
_LINK_COLUMNS = ','.join('l.' + column for column in CLASSIFIER_COLUMNS)

LINKED_CLASSIFIERS = f"""SELECT l.recording_id,l.source_id,lower(s.entity_id) AS mbid,{_LINK_COLUMNS}
    FROM rec_musical_links l JOIN rec_musical_sources s ON s.id=l.source_id
    WHERE l.{CLASSIFIER_PRESENT} AND s.provider='acousticbrainz' AND s.scope='recording'"""

# Each catalog entry must agree while recording-level metadata is being prepared.
VERIFIED_MATCH = """(SELECT MIN(lower(c.mb_recording_id) IS i.mbid)
    FROM catalog_tracks c WHERE c.recording_id=r.id)=1 AND EXISTS (
    SELECT 1 FROM recording_identifiers identifier
    WHERE identifier.scheme='musicbrainz' AND identifier.entity_type='recording'
      AND identifier.recording_id=r.id AND identifier.source='musicbrainz'
      AND identifier.status<>'conflicting' AND identifier.value COLLATE NOCASE=i.mbid)"""

_SELECT_COLUMNS = ','.join(CLASSIFIER_COLUMNS)
_JOINED_COLUMNS = ','.join('i.' + column for column in CLASSIFIER_COLUMNS)
_CLEAR_ASSIGNMENTS = ','.join(column + '=NULL' for column in CLASSIFIER_COLUMNS)
_SET_ASSIGNMENTS = ','.join(column + '=?' for column in CLASSIFIER_COLUMNS)
_COUNT = len(CLASSIFIER_COLUMNS)


def _validated_classifiers(values):
    if not isinstance(values, (tuple, list)) or len(values) != _COUNT:
        raise ValueError('AcousticBrainz classifier input requires eight probabilities')
    normalized = []
    for value in values:
        if type(value) not in (int, float) or not math.isfinite(value) or not (0.0 <= float(value) <= 1.0):
            raise ValueError('AcousticBrainz classifier probabilities must be finite numbers in [0, 1]')
        normalized.append(float(value))
    return tuple(normalized)


def matches(conn, keys):
    marks = in_placeholders(keys)
    return {key: (source_id, mbid) for key, source_id, mbid in conn.execute(
        'SELECT r.identity_key,i.source_id,i.mbid FROM recordings r JOIN ('
        'SELECT l.recording_id,l.source_id,lower(s.entity_id) AS mbid FROM rec_musical_links l '
        'JOIN rec_musical_sources s ON s.id=l.source_id '
        "WHERE s.provider='acousticbrainz' AND s.scope='recording') i ON i.recording_id=r.id "
        f'WHERE r.identity_key IN ({marks}) AND {VERIFIED_MATCH} ORDER BY i.mbid,i.source_id', keys)}


def training_rows(conn):
    # Start with verified provider inputs. There is no need to scan Vibe fits
    # for recordings that couldn't supply a training pair.
    return [
        (row[0], tuple(row[1:1 + _COUNT]), row[1 + _COUNT], row[2 + _COUNT], row[3 + _COUNT])
        for row in conn.execute(
            f'SELECT i.recording_id,{_JOINED_COLUMNS},v.vibe,m.score,m.support FROM ({LINKED_CLASSIFIERS}) i '
            'CROSS JOIN recordings r ON r.id=i.recording_id CROSS JOIN recording_vibes v USING(recording_id) '
            'CROSS JOIN measurements m ON m.id=v.measurement_id '
            f"WHERE {VERIFIED_MATCH} AND v.source='audio_measurement' AND m.source='audio_measurement' "
            'AND m.support>0 AND v.vibe IN '
            "('cruise','release','relax','uplift','energize','concentrate') "
            'AND EXISTS (SELECT 1 FROM play_events e WHERE e.recording_id=i.recording_id) '
            'AND EXISTS (SELECT 1 FROM measurement_samples ms JOIN sample_attributes s ON s.id=ms.sample_id '
            "WHERE ms.measurement_id=m.id AND s.recording_id=i.recording_id AND s.file_status='ready') "
            'ORDER BY i.recording_id,v.vibe')
    ]


def estimate_page(conn, cursor, limit):
    return [
        {'recording_id': row[0], 'vibe': row[1], 'score': row[2],
         'source_id': row[3], 'mbid': row[4], 'classifiers': tuple(row[5:5 + _COUNT])}
        for row in conn.execute(
            f'WITH page AS (SELECT id,{",".join(estimates.COLUMNS)} FROM recordings '
            f'WHERE id>? AND redirect_recording_id IS NULL AND {estimates.PRESENT} ORDER BY id LIMIT ?) '
            f'SELECT e.recording_id,e.vibe,e.score,i.source_id,i.mbid,{_JOINED_COLUMNS} '
            f'FROM ({estimates.score_rows("page")}) e '
            f'JOIN ({LINKED_CLASSIFIERS}) i USING(recording_id) '
            'ORDER BY e.recording_id,e.vibe', (int(cursor or 0), limit))
    ]


def publish(conn, plan):
    retired = set()
    for recording, in plan.deleted_inputs:
        if conn.execute(f'UPDATE rec_musical_links SET {_CLEAR_ASSIGNMENTS} '
                        f'WHERE recording_id=? AND {CLASSIFIER_PRESENT}', (recording,)).rowcount:
            retired.add(recording)
    changed = bool(retired)
    for recording, source_id, mbid, classifiers in plan.classifier_inputs:
        values = _validated_classifiers(classifiers)
        removed = conn.execute(
            f'UPDATE rec_musical_links SET {_CLEAR_ASSIGNMENTS} '
            f'WHERE recording_id=? AND source_id<>? AND {CLASSIFIER_PRESENT}',
            (recording, source_id)).rowcount > 0
        if removed:
            retired.add(recording)
            changed = True
        previous = conn.execute(
            f'SELECT {_SELECT_COLUMNS} FROM rec_musical_links WHERE recording_id=? AND source_id=? '
            "AND source_id IN (SELECT id FROM rec_musical_sources WHERE lower(entity_id)=? "
            "AND provider='acousticbrainz' AND scope='recording')", (recording, source_id, mbid)).fetchone()
        if previous is None:
            raise ValueError('AcousticBrainz classifier source changed before publication')
        previous_values = None if previous[0] is None else tuple(previous)
        if previous_values != values:
            if previous_values is not None:
                retired.add(recording)
            conn.execute(f'UPDATE rec_musical_links SET {_SET_ASSIGNMENTS} WHERE recording_id=? AND source_id=?',
                         (*values, recording, source_id))
            changed = True
    estimates.clear(conn, retired)
    estimates.remove(conn, plan.deleted_estimates)
    for recording, vibe, score in plan.estimates:
        estimates.put(conn, recording, vibe, score)
    return changed
