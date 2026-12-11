"""Current keyed genre owner names and display expressions."""
OWNERS = {'recordings': 'id', 'albums': 'id', 'discovered_artists': 'artist_id'}


def expression(alias):
    return (f'COALESCE((SELECT g.name FROM genre_catalog g WHERE g.key={alias}.genre_key),'
            f'{alias}.unresolved_genre)')
