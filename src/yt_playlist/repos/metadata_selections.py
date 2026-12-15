"""Per-field metadata lineage on the recording or source that uses it."""
from yt_playlist.core.metadata_values import ITEM_FIELDS, RECORDING_FIELDS

TABLE = 'field_metadata_selections'
VIEW = 'current_metadata_selections'
OWNERS = {'entry': 'track_sources', 'recording': 'recordings'}
FIELDS = {'entry': ITEM_FIELDS, 'recording': (*RECORDING_FIELDS, 'energy')}
DETAILS = ('observation_id', 'attribution_status', 'legacy_source', 'selected_at', 'runtime_provider_id')


def fields_sql(scope):
    return ','.join(f"'{field}'" for field in dict.fromkeys(FIELDS[scope]))


def read_view():
    return (
        f'CREATE VIEW {VIEW} AS '
        'SELECT recording_id,entry_id,field,observation_id,attribution_status,'
        f'legacy_source,selected_at,runtime_provider_id FROM {TABLE}'
    )


def save_runtime(conn, scope, identity, field, provider_id, *, at=None):
    if scope == 'recording':
        conn.execute(
            f'INSERT INTO {TABLE}(recording_id,field,runtime_provider_id,selected_at) VALUES (?,?,?,?) '
            'ON CONFLICT(recording_id,field) WHERE recording_id IS NOT NULL '
            'DO UPDATE SET runtime_provider_id=excluded.runtime_provider_id,'
            'selected_at=COALESCE(excluded.selected_at,field_metadata_selections.selected_at)',
            (identity, field, provider_id, at),
        )
    elif scope == 'entry':
        conn.execute(
            f'INSERT INTO {TABLE}(entry_id,field,runtime_provider_id,selected_at) VALUES (?,?,?,?) '
            'ON CONFLICT(entry_id,field) WHERE entry_id IS NOT NULL '
            'DO UPDATE SET runtime_provider_id=excluded.runtime_provider_id,'
            'selected_at=COALESCE(excluded.selected_at,field_metadata_selections.selected_at)',
            (identity, field, provider_id, at),
        )
    else:
        raise ValueError(f'Unknown metadata selection scope: {scope}')
