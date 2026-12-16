"""Convert prepared album data and unprocessed observations at the cutover."""
from yt_playlist.core import album_choice_capture as albums, mix_choice_policy
from .playback_action_formats import upgrade_inbox


def capture(store, freeze_context):
    ledger = store.rec_ledger.evidence()
    payload = store.rec_proposals.get_proposals('album_prepared')
    if payload and 'items' in payload:
        identity = ledger.artifact(albums.pool(payload['items']))
        context = payload['context']
        if set(context) != {'artifact'}:
            context = freeze_context(store, context)
        store.rec_proposals.put_proposals('album_prepared',
            {key: value for key, value in payload.items() if key not in {'items', 'context'}}
            | {'album_pool': identity, 'context': context}, payload['built_at'])

    def convert(row):
        data = row['body']['data']
        record, context = data['record'], data['context']
        if record['format'] == 'mixes' and record.get('recurring'):
            record['recurring'] = mix_choice_policy.recurring(record['recurring'])
        if record['format'] == 'albums' and not record.get('album_pool'):
            # Original IDs/times survive; responses already in the journal must
            # still refer to the exact menu captured before this upgrade.
            captured = albums.pool([{**option, 'browse_id': str(option['id'])}
                                    for option in record['options']])
            record['album_pool'] = ledger.artifact(captured)
            record['options'] = albums.options(record['options'], captured)
            record['album_menu'] = albums.policy(context.get('album_menu', {}))
            context = {key: value for key, value in context.items() if key != 'album_menu'}
            if set(context) != {'artifact'}:
                context = freeze_context(store, context)
            data['context'] = context
        return row

    # Each file is atomically replaced. If a later file fails, the migration
    # remains unapplied and these already-converted records are safe to repeat.
    inbox = store.choice_capture.file
    upgrade_inbox(inbox)
    with inbox.admission():
        for row in inbox.rows(kind='choice_offer', ordered=True):
            inbox._publish(convert(row))
    return True
