"""Typed provider selection and explicit metadata overrides."""
import time

from yt_playlist.core.catalog_identity import RECORDING_FIELDS, ITEM_FIELDS
from yt_playlist.repos import genre_classifications
from yt_playlist.repos import provider_query_state as provider_queries
from yt_playlist.repos import metadata_runtime
from yt_playlist.repos import runtime_metadata_choices
from yt_playlist.repos import recording_metadata
from yt_playlist.repos import metadata_history
from yt_playlist.util import genre_catalog
from yt_playlist.core.sql import in_placeholders


def selected_source(conn, entry_id, field):
    return selected_sources(conn, entry_id, (field,))[field]


def has_choice(conn, entry_id, field):
    if field in recording_metadata.CANONICAL_FIELDS:
        return recording_metadata.has_choice(conn, entry_id, field)
    if field not in metadata_runtime.CODES:
        return False
    return conn.execute(f'SELECT 1 FROM {runtime_metadata_choices.VIEW} WHERE entry_id=? AND field=? AND kind<>0',
                        (entry_id, metadata_runtime.code(field))).fetchone() is not None


def selected_sources(conn, entry_id, fields):
    """Read the selected provider for each requested field."""
    fields = tuple(dict.fromkeys(fields))
    if set(fields) - {*ITEM_FIELDS, *RECORDING_FIELDS}:
        raise ValueError('Unknown metadata field')
    subject = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry_id,)).fetchone()
    if subject is None:
        raise ValueError('Unknown catalog entry')
    result = dict.fromkeys(fields)
    for table, column, identity, supported in (
        ('recording_field_sources', 'recording_id', subject[0], RECORDING_FIELDS),
        ('item_field_sources', 'entry_id', entry_id, ITEM_FIELDS),
    ):
        selected = tuple(field for field in fields if field in supported)
        if not selected:
            continue
        placeholders = in_placeholders(selected)
        result.update(conn.execute(f'SELECT field,source FROM {table} '
                                   f'WHERE {column}=? AND field IN ({placeholders})',
                                   (identity, *selected)).fetchall())
    return result


def select(conn, entry_id, field, value, source, *, now=None, observation_id=None, notify=True):
    previous = provider_queries.identity(conn, entry_id, field)
    result = _select(conn, entry_id, field, value, source, now=now, observation_id=observation_id, notify=notify)
    provider_queries.resume_changed(conn, entry_id, field, previous)
    return result


def _select(conn, entry_id, field, value, source, *, now=None, observation_id=None, notify=True):
    if field not in (*ITEM_FIELDS,*RECORDING_FIELDS):
        raise ValueError(f'Unknown metadata field: {field}')
    return metadata_runtime.select(conn, entry_id, field, value, source, now=now, notify=notify)


def fill(conn, entry_id, fields, source, *, blank=False, now=None):
    """Select supported findings only where the effective projection is missing.

    The selection owner records its source and updates the correct physical subject.
    Explicit choices remain above the refreshed base, including NULL and blank.
    Callers own the complete mutation transaction.
    """
    if fields.keys() - {*ITEM_FIELDS, *RECORDING_FIELDS}:
        raise ValueError('Unsupported fill metadata fields')
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    row = conn.execute('SELECT * FROM catalog_tracks WHERE id=?',(entry_id,)).fetchone()
    if row is None:
        return
    for field,value in fields.items():
        if value is not None and (not blank or value!='') and (row[field] is None or blank and row[field]==''):
            select(conn,entry_id,field,value,source,now=now)


def recording_reuse_inputs(conn, previous, target):
    before = dict(conn.execute('SELECT * FROM recordings WHERE id=?', (previous,)).fetchone())
    after = dict(conn.execute('SELECT * FROM recordings WHERE id=?', (target,)).fetchone())
    before['genre'] = genre_classifications.read(conn, 'recordings', previous)
    after['genre'] = genre_classifications.read(conn, 'recordings', target)
    entry = conn.execute('SELECT id FROM track_sources WHERE recording_id=? ORDER BY id LIMIT 1', (target,)).fetchone()
    rows = conn.execute('SELECT recording_id,field,source FROM recording_field_sources '
                        'WHERE recording_id IN (?,?)', (previous, target)).fetchall()
    selection_times = dict(conn.execute(
        'SELECT field,selected_at FROM field_metadata_selections '
        'WHERE recording_id=? AND selected_at IS NOT NULL', (previous,)).fetchall())
    return dict(layout='runtime', before=before, after=after,
        selected={row['field'] for row in rows if row['recording_id'] == target},
        sources={row['field']: row['source'] for row in rows if row['recording_id'] == previous},
        selection_times=selection_times,
        history=metadata_history.selections(conn, previous), target_entry=entry[0] if entry else None)


def reuse_recording_selections(conn, previous, target):
    """Fill genuinely missing facts for a verified equivalent recording.

    Copy only selected values and their attribution. Historical findings remain on
    their original subjects. An existing selection, including a blank or null,
    belongs to the target and is never replaced by a merge.
    """
    from yt_playlist.core import enrichment_selection_policy as policy
    inputs = recording_reuse_inputs(conn, previous, target)
    for field in policy.reusable_recording_fields(inputs):
        value, prepared, source, at, evidence = policy.reused_recording_selection(inputs, field)
        metadata_runtime.select(conn, inputs['target_entry'], field, value, source,
                                now=at, prepared=prepared, evidence=evidence)


def apply_provider(conn, entry_id, provider, fields, providers, *, now=None, delivery_id=None,
                   supplying_observations=None):
    """The first provider wins disagreements; documented genre refinements can be more precise.

    Weak import hints are replaceable, while overrides live above
    this selection. Missing answers never erase a previous useful finding.
    """
    rank = {name:i for i,name in enumerate(providers)}
    observed_at = time.time() if now is None else now
    metadata_runtime.validate_capture(conn, entry_id, provider, fields, delivery_id)
    if delivery_id is not None:
        previous = conn.execute("SELECT at FROM enrichment_provider_state WHERE recording_id=? AND provider=? AND status<>'queued'",
                                (delivery_id.recording, provider)).fetchone()
        if previous and previous[0] >= delivery_id.at:
            return {}
    for concept,value in fields.items():
        field = 'mb_year' if concept == 'year' else concept
        if field not in (*ITEM_FIELDS,*RECORDING_FIELDS) or value in (None,''):
            continue
        previous = selected_source(conn,entry_id,field)
        refinement = False
        if field == 'genre' and previous in rank:
            recording, _ = metadata_runtime.subject(conn, entry_id)
            current = genre_classifications.read(conn, 'recordings', recording)
            refinement = genre_catalog.is_subgenre(value, current)
            if previous != provider and genre_catalog.is_subgenre(current, value):
                continue
        if not refinement and previous in rank and rank[previous] < rank.get(provider,len(rank)):
            continue
        select(conn, entry_id, field, value, provider, now=observed_at)
    return {}


def record_choice(conn, entry_id, field, value, source, *, now=None):
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    return metadata_runtime.choose(conn, entry_id, field, value, source=source, now=now)
