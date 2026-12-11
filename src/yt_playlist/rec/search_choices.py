"""Record deliberate Search actions through the ordinary listening ledger."""
from yt_playlist.rec import choice_evidence


def choose(store, recording_id, action_id, now):
    identity = 'search:' + str(action_id)
    option = str(recording_id)
    opportunity = choice_evidence.safe_issue(store, 'search',
        [{'id': option, 'recording_id': recording_id}], now, context={},
        opportunity_id=identity, reuse=True)
    if opportunity:
        choice_evidence.safe_respond(store, opportunity, 'choice', now,
            option_id=option, action_id=identity + ':choice', details={'recording_id': recording_id})
    return opportunity


def played(store, opportunity, entry, now):
    if opportunity:
        choice_evidence.safe_respond(store, opportunity, 'start', now,
            option_id=str(entry['recordingId']), action_id=opportunity + ':start',
            details={'choice_action_id': opportunity + ':choice',
                     'recording_id': entry['recordingId'], 'video_id': entry.get('videoId')})


def liked(store, opportunity, recording_id, now):
    if not opportunity:
        return
    offer = choice_evidence.opportunity(store, opportunity)
    if not offer or offer['format'] != 'search':
        return
    recording_id = store.tracks.resolve_recording(recording_id)
    option = next((option for option in offer['options']
        if option.get('recording_id') is not None and
        store.tracks.resolve_recording(option['recording_id']) == recording_id), None)
    if option is None:
        return
    choice_evidence.safe_respond(store, opportunity, 'save', now,
        option_id=str(option['id']), action_id=f'rating:{opportunity}:{recording_id}',
        details={'choice_action_id': opportunity + ':choice', 'recording_id': recording_id})
