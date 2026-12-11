"""Enrichment subject and coverage projections; no scheduling policy."""
from yt_playlist.repos.catalog_query import enrichment_tracks_sql
from yt_playlist.repos.recording_library import ENRICHMENT_SQL

# One representative input per recording, independent of library/discovery overlap.
TRACKS_CTE = f"enrichment_tracks AS ({enrichment_tracks_sql(scope_sql=ENRICHMENT_SQL)})"

# Match Python str.strip for imported tags, including non-ASCII whitespace.
_WHITESPACE = ('char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,'
               '8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)')
LASTFM_READY = ' AND '.join(f"trim(COALESCE({column},''),{_WHITESPACE})<>''" for column in ('t.title', 't.artist'))
# Match UUID's accepted text forms, including hyphens, braces and urn:uuid:.
_MBID_HEX = "replace(trim(replace(replace(COALESCE(t.mb_recording_id,''),'urn:',''),'uuid:',''),'{}'),'-','')"
WIKIDATA_READY = f"length({_MBID_HEX})=32 AND lower({_MBID_HEX}) NOT GLOB '*[^0-9a-f]*'"


def pending_coverage(recording="t.recording_id"):
    return ("EXISTS (SELECT 1 FROM enrichment_provider_state s JOIN enrichment_provider_config c "
            "ON c.provider=s.provider WHERE s.recording_id=" + recording + " AND s.queued=1 AND c.status='available')")


QUEUE_PROVIDER = ("INSERT INTO enrichment_provider_state(recording_id,provider,cycle,at,status,failures,retry_at,error,queued) ")
QUEUED_VALUES = ",-1,0,'queued',0,0,'',1"
SET_QUEUED = " ON CONFLICT(recording_id,provider) DO UPDATE SET queued=1"
