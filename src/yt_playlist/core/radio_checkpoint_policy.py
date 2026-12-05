"""Radio checkpoint planning and projection without storage access."""
import json

from . import radio_checkpoint


OPERATION_FIELDS = (
    'kind', 'sent', 'started_at', 'receipt_status', 'receipt_video_id_snapshot',
    'receipt_handle_snapshot', 'allowed_count', 'waiting_present', 'play_prefix_present',
    'adding_video_id_snapshot', 'slot', 'choice_id',
)


def queue(state):
    rows = [(track, 'played' if position < state.get('position', -1) else
             'current' if position == state.get('position', -1) else 'queued')
            for position, track in enumerate(state.get('tracks', []))]
    rows.extend((track, 'initial') for track in state.get('initial_tracks', []))
    if state.get('pending'):
        rows.append((state['pending'], 'pending'))
    return rows


def operation(state):
    pending, replacement = state.get('pending'), state.get('replacement')
    if pending and replacement:
        raise ValueError('A radio session can own only one active playlist operation')
    if not pending and not replacement:
        return None
    append = bool(pending)
    value = state if append else replacement
    receipt = (state.get('pending_result') if append else value.get('receipt')) or {}
    if not isinstance(receipt, dict):
        raise ValueError('Unsupported radio write receipt')
    allowed = [] if append else value.get('allowed', [])
    fields = ('append' if append else 'replacement',
        int(bool(state.get('pending_sent')) if append else value.get('waiting') is not None),
        state.get('pending_started_at') if append else value.get('waiting_at'),
        receipt.get('status'), receipt.get('videoId'), receipt.get('setVideoId'), len(allowed),
        int(not append and value.get('waiting') is not None),
        int(not append and value.get('play_prefix') is not None),
        pending['video_id'] if append else (value.get('adding') or {}).get('video_id'),
        None if append else value.get('slot'),
        None if append else radio_checkpoint.choice_key(value.get('choice_id')))
    lists = []
    if not append:
        lists = [('allowed', index, items) for index, items in enumerate(allowed)]
        lists.extend((role, 0, value.get(role) or []) for role in ('confirmed', 'waiting', 'play_prefix', 'excluded'))
        lists.append(('proposed', 0, [item['video_id'] for item in value.get('proposed', [])]))
    return {**dict(zip(OPERATION_FIELDS, fields, strict=True)), 'lists': lists}


def encode_operation(plan, revision):
    if plan is not None:
        return json.dumps({**plan, 'session_revision': revision}, ensure_ascii=False, separators=(',', ':'))


def restore_operation(state, raw):
    if raw is not None:
        header = json.loads(raw)
        roles = {(role, index): videos for role, index, videos in header['lists']}
        project_operation(state, header, roles)


def project_queue(state, header, rows):
    state.update(identity=header['account_id'], episode_id=header['id'], phase=header['status'])
    original = [*state.get('tracks', []), *state.get('initial_tracks', [])]
    if state.get('pending'):
        original.append(state['pending'])
    current, initial, pending = [], [], None
    for row in rows:
        track = dict(original[row['position']])
        if not state.get('app_owned'):
            track['video_id'] = row['video_id']
        if row['recording_id'] is not None:
            track['recording_id'] = row['recording_id']
        for field in ('key', 'identity_key'):
            if field in track:
                track[field] = row['identity_key']
        if row['state'] == 'initial':
            initial.append(track)
        elif row['state'] == 'pending':
            pending = track
        else:
            current.append(track)
    state['tracks'] = current
    if 'initial_tracks' in state:
        state['initial_tracks'] = initial
    if 'pending' in state:
        state['pending'] = pending


def project_operation(state, header, roles):
    receipt = {field: header[column] for column, field in (
        ('receipt_status', 'status'), ('receipt_video_id_snapshot', 'videoId'),
        ('receipt_handle_snapshot', 'setVideoId')) if header[column] is not None}
    if header['kind'] == 'append':
        state.update(pending_sent=bool(header['sent']), pending_started_at=header['started_at'])
        if state.get('pending_result') is not None:
            state['pending_result'].update(receipt)
        return
    value = state['replacement']
    value.update(waiting_at=header['started_at'], slot=header['slot'],
        choice_id=radio_checkpoint.project_choice(value.get('choice_id'), header['choice_id']))
    if value.get('receipt') is not None:
        value['receipt'].update(receipt)
    value['allowed'] = [roles.get(('allowed', index), []) for index in range(header['allowed_count'])]
    for role, present in (('confirmed', True), ('waiting', header['waiting_present']),
                          ('play_prefix', header['play_prefix_present']), ('excluded', True)):
        if role in value:
            value[role] = roles.get((role, 0), []) if present else None
    metadata = {item['video_id']: item for item in value.get('proposed', [])}
    value['proposed'] = [metadata.get(video, {'video_id': video}) for video in roles.get(('proposed', 0), [])]
    if value.get('adding') is not None and header['adding_video_id_snapshot'] is not None:
        value['adding']['video_id'] = header['adding_video_id_snapshot']
