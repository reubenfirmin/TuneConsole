"""Compose Music's saved queue on a reader, using the shared source policy.

Mix Tape and On Air attach the same ordinary playlist independently of their
first-song dispatch. Provider indexing and native readback are outside this
composition: neither is permission to start or advance playback.
"""
from yt_playlist.core.music_api_contract import PlayMusic
from yt_playlist.composition.music_api_composition import music_api
from yt_playlist.web.radio_playback import PlaybackRequest


def native_queue_request(ctx, playlist_id, *, mirror=None, seed_playback=None, refresh=True):
    mirror = mirror or ctx.store.playlists.mirror_state(playlist_id)
    if not mirror or not mirror['provider_playlist_id']:
        return None
    projected = ctx.store.playlists._mirror_projection(mirror)
    if not projected:
        return None
    entries = music_api(ctx).queue(PlayMusic(kind='playlist', id=playlist_id))
    positions = {item['local_id']: index for index, item in enumerate(projected)}
    boundaries, local_after = [], []
    for current, following in zip(entries, entries[1:]):
        index = positions.get(current.get('occurrenceId'))
        if current.get('source') != 'youtube' or index is None:
            continue
        if following.get('source') == 'local':
            local_after.append(index)
        elif (following.get('source') == 'youtube'
                and positions.get(following.get('occurrenceId')) == index + 1):
            boundaries.append(index)
    account = next((account for account in ctx.store.accounts.get_accounts()
                    if account.id == mirror['account_id']), None)
    entry_by_id = {entry['id']: entry for entry in mirror.get('entries', ())}
    video_id_groups = tuple(
        tuple(dict.fromkeys([item['video_id'], *(entry_by_id.get(item['local_id'], {}).get('youtube_ids') or ())]))
        for item in projected
    )
    # Give the companion every safe native boundary. It must not need another
    # backend reply between already saved songs. A local successor is a source
    # handoff: suppress native autoplay there until the shared player has
    # confirmed all Music tabs paused and acquired local audio.
    return PlaybackRequest(mirror['provider_playlist_id'],
        tuple(item['video_id'] for item in projected), refresh=refresh,
        advance_from=(tuple(boundaries), account.brand_account_id or '') if account else None,
        local_after=tuple(local_after), seed_playback=seed_playback,
        video_id_groups=video_id_groups)
