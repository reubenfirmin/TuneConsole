"""Provider aliases must not become extra artist credits after grooming."""
import pytest

from yt_playlist.library.album_catalog import remember_album


@pytest.mark.parametrize('collaborator', [None, 'Guest', 'Fluke'])
def test_provider_aliases_preserve_each_ordered_credit_once(store, collaborator):
    credits = [{'name': 'Fluke', 'id': 'UC_fluke'}]
    if collaborator:
        credits.append({'name': collaborator, 'id': 'UC_guest'})
    display = ', '.join(credit['name'] for credit in credits)
    entry = store.tracks.upsert_track('bullet', 'Bullet', display, 'Oto', 540, credits=credits)
    remember_album(store, 'oto', {'title': 'Oto', 'artists': credits,
        'tracks': [{'videoId': 'bullet', 'title': 'Bullet', 'artists': credits}]})
    identities = [row['artist_id'] for row in store.artists.track_credits(entry)]
    assert len(set(identities)) == len(credits)
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(identities[0], 'youtube', 'UC_fluke_other')
        if collaborator:
            store.artists.repository.add_provider(identities[1], 'youtube', 'UC_guest_other')

    for rows in (store.artists.track_credits(entry), store.artists.album_credits('oto')):
        assert [(row['position'], row['artist_id'], row['credit']) for row in rows] == [
            (position, identity, credit['name'])
            for position, (identity, credit) in enumerate(zip(identities, credits))]
        assert rows[0]['browse_ids'] == ['UC_fluke', 'UC_fluke_other']
        if collaborator:
            assert rows[1]['browse_ids'] == ['UC_guest', 'UC_guest_other']
    expected = [{'name': credit['name'], 'artist_id': identity}
                for identity, credit in zip(identities, credits)]
    assert store.artists.navigation(video='bullet') == expected
    assert store.artists.navigation(album='oto') == expected
    batch = store.artists.album_navigation_credits(['oto', 'unknown'])
    assert store.artists.navigation(album='oto', stored=batch['oto']) == expected
    assert batch['unknown'] == []


def test_unidentified_credit_remains_visible_without_provider_ids(store):
    entry = store.tracks.upsert_track('unknown', 'Song', 'Unidentified', None, 180)
    rows = store.artists.track_credits(entry)
    assert len(rows) == 1 and rows[0]['credit'] == 'Unidentified'
    assert rows[0]['browse_ids'] == []
    assert store.artists.navigation(video='unknown') == [
        {'name': 'Unidentified', 'artist_id': rows[0]['artist_id']}]
