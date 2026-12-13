"""Shared queries for verified AcousticBrainz classifier inputs."""

from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_COLUMNS as CLASSIFIER_COLUMNS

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
