"""An album with repeated videos, account ownership and listening for track-page checks."""


def seed_track_album(data):
    store = data['store']
    recording = store.tracks.recording_for_source('owned-song')
    owned = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    alternate = store.tracks.upsert_track('album-alternate', 'Owned Song', 'Artist & Friends', 'Album', 180)
    store.tracks.associate_youtube_item('album-alternate', recording, source='test',
                                      evidence={'verified': True}, now=1, same_recording=True)
    second = store.tracks.upsert_track('album-second', 'Second song', 'Artist & Friends', 'Album', 180,
                                     thumbnail='/static/nag/identities.webp')
    store.collection.cache_album_tracklist('MPRE_track', 'Album', 'Artist & Friends', None, [],
        entries=[{'entry_id': owned}, {'entry_id': alternate}, {'entry_id': second}], year='2023')
    store.collection.add_saved_album({'browse': 'MPRE_track', 'title': 'Album', 'artist': 'Artist & Friends',
                                      'year': '2023'}, account_id=data['main_id'])
    store.playlists.set_playlist_tracks(data['source'], [owned, alternate, second])
    store.playlists.set_playlist_tracks(data['destination'], [alternate, second])
    for video, at in [('owned-song', 1700000000), ('album-alternate', 1700100000), ('album-second', 1700200000)]:
        key = store.tracks.identity_key_for_video(video)
        store.history.record_play_event(data['main_id'], key, video, at, source_timezone='UTC')


def seed_version_albums(data):
    """Distinct related releases, a shared release and an unrelated namesake."""
    seed_track_album(data)
    store = data['store']
    entries = {}
    for video, title in [('live-version', 'Owned Song (Live)'),
                         ('remastered-version', 'Owned Song (Live / Remastered)'),
                         ('unrelated-version', 'Owned Song')]:
        entries[video] = store.tracks.upsert_track(video, title,
            'Unrelated artist' if video == 'unrelated-version' else 'Artist & Friends', '', 240)
    for video, kind in [('live-version', 'live_of'), ('remastered-version', 'alternate_take_of')]:
        store.tracks.edit_recording_relationships('owned-song', 'link', now=20, kind=kind, other_video=video)
    for browse, title, year, artwork, videos in [
        ('MPRE_live', 'Live release', '1998', '/static/nag/intro.webp', ['live-version']),
        ('MPRE_remastered', 'Remastered release', '2025', '/static/nag/update.webp', ['remastered-version']),
        ('MPRE_shared', 'Shared release', '2000', None, ['live-version', 'remastered-version']),
        ('MPRE_unrelated', 'Unrelated release', '1994', '/static/nag/lastfm.webp', ['unrelated-version']),
    ]:
        store.collection.cache_album_tracklist(browse, title, 'Artist & Friends', artwork, [],
            entries=[{'entry_id': entries[video]} for video in videos], year=year)
