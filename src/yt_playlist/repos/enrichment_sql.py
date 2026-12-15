"""Enrichment subject and coverage projections; no scheduling policy."""
from yt_playlist.core.metadata_contract import SUSTAINED_OUTAGE_FAILURES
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


def degraded_provider_sql(provider_expr='p.value', *, config='c', auth='ca', mb='cm',
                          recording='t.recording_id', mb_cycle=None):
    mb_cycle_sql = mb_cycle or "mb.cycle=COALESCE(t.last_enriched_at,-1)"
    return (
        f"(COALESCE({auth}.cooldown_retry_at,0)>:now"
        f" OR (COALESCE({config}.cooldown_retry_at,0)>:now AND COALESCE({config}.cooldown_failures,0)>={SUSTAINED_OUTAGE_FAILURES})"
        f" OR (COALESCE({mb}.cooldown_retry_at,0)>:now AND COALESCE({mb}.cooldown_failures,0)>={SUSTAINED_OUTAGE_FAILURES}"
        f" AND (({provider_expr}='wikidata' AND ({WIKIDATA_READY})) OR ({provider_expr}='acousticbrainz'"
        f" AND trim(COALESCE(t.mb_recording_id,''))=''"
        f" AND NOT EXISTS (SELECT 1 FROM enrichment_provider_state mb WHERE mb.recording_id={recording}"
        f" AND mb.provider='musicbrainz' AND mb.status IN ('found','no_match') AND mb.queued=0 AND {mb_cycle_sql})))))"
    )


def actionable_pending_coverage(recording="t.recording_id"):
    mb_cycle = "(mb.cycle=COALESCE(t.last_enriched_at,-1) OR t.first_enriched_at IS NOT NULL)"
    return (
        "EXISTS (SELECT 1 FROM enrichment_provider_state s "
        "JOIN enrichment_provider_config c ON c.provider=s.provider "
        "LEFT JOIN enrichment_provider_config ca ON ca.provider=s.provider || ':auth' "
        "LEFT JOIN enrichment_provider_config cm ON cm.provider='musicbrainz' "
        f"WHERE s.recording_id={recording} AND s.queued=1 AND c.status='available' "
        f"AND (s.provider<>'lastfm' OR ({LASTFM_READY})) "
        f"AND (s.provider<>'wikidata' OR ({WIKIDATA_READY})) "
        f"AND NOT {degraded_provider_sql('s.provider', recording=recording, mb_cycle=mb_cycle)})"
    )


QUEUE_PROVIDER = ("INSERT INTO enrichment_provider_state(recording_id,provider,cycle,at,status,failures,retry_at,error,queued) ")
QUEUED_VALUES = ",-1,0,'queued',0,0,'',1"
SET_QUEUED = " ON CONFLICT(recording_id,provider) DO UPDATE SET queued=1"
