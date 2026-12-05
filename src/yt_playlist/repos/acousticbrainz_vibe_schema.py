"""Storage for verified classifier inputs and their current fitted Vibe scores."""
from yt_playlist.core.schema_inspection import definitions

INPUTS = 'acousticbrainz_vibe_inputs'
ESTIMATES = 'acousticbrainz_vibe_estimates'
SERVED = 'served_vibe_fits'
CLASSIFIERS = 'acousticbrainz_classifiers'
CLASSIFIER_INDEX = 'ix_musical_links_acousticbrainz_classifiers'
MATCH_INDEX = 'ix_acousticbrainz_musicbrainz_match'
LINKED_CLASSIFIERS = f"""SELECT l.recording_id,l.source_key,lower(s.entity_id) AS mbid,l.{CLASSIFIERS} AS classifiers
    FROM rec_musical_links l JOIN rec_musical_sources s USING(source_key)
    WHERE l.{CLASSIFIERS} IS NOT NULL AND s.provider='acousticbrainz' AND s.scope='recording'"""
IDENTIFIER_MATCH = """EXISTS (
    SELECT 1 FROM recording_identifiers identifier{index}
    WHERE identifier.scheme='musicbrainz' AND identifier.entity_type='recording'
      AND identifier.recording_id=r.id AND identifier.source='musicbrainz'
      AND identifier.status<>'conflicting' AND {identifier_match})"""
# Each catalog entry must agree while recording-level metadata is being prepared.
CATALOG_MATCH = """(SELECT MIN(lower(c.mb_recording_id) IS i.mbid)
    FROM catalog_tracks c WHERE c.recording_id=r.id)=1"""


def _verified_match(index=''):
    return CATALOG_MATCH + ' AND ' + IDENTIFIER_MATCH.format(
        index=index, identifier_match='identifier.value COLLATE NOCASE=i.mbid')

FIT_COLUMNS = (
    'recording_id,vibe,score,support,source,measurement_id,prediction_id,inputs_version,'
    'artist_key,subgenre_key,recordings,variance')
VERIFIED_MATCH = _verified_match()


def uses_link_classifiers(conn):
    return CLASSIFIER_INDEX in definitions(conn, (CLASSIFIER_INDEX,))
