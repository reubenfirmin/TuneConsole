"""Menus keep immutable identity and features without copying prepared state."""
from copy import deepcopy
import json

import pytest

from tests.rec.test_album_menu import records
from yt_playlist.core import album_choice_capture
from yt_playlist.core.activity import Activity
from yt_playlist.core.migrations import choice_capture_upgrade
from yt_playlist.library import observation_projection
from yt_playlist.rec import album_choices, choice_evidence


def prepared(store, offset=0):
    items = records()
    for album in items:
        album.update(id=album['browse_id'], feature=[offset + index / 31 for index in range(32)],
                     companion=[{'key': str(i), 'title': 'A song ' * 20} for i in range(24)])
    ledger = store.rec_ledger.evidence()
    pool = ledger.artifact(album_choice_capture.pool(items))
    context = choice_evidence.freeze_context(store, {'at': 90, 'layers': {'now': {'events': 2}}})
    store.rec_proposals.put_proposals('album_prepared',
        {'built_at': 90, 'album_pool': pool, 'context': context}, 90)
    return items, pool, context


def test_album_menu_is_small_and_keeps_original_inputs_through_projection(file_backed_store):
    store = file_backed_store
    items, pool, context = prepared(store)
    chosen, policy = album_choices.menu(items, {'novelty': .5})
    options = [{**album, 'id': album['browse_id'], 'position': index + 1} for index, album in enumerate(chosen)]
    expected = deepcopy(options)
    oid = choice_evidence.present(store, 'albums', options, 100,
        context={**context, 'album_pool': pool, 'album_menu': policy}, window=1)
    row = store.choice_capture.next()
    assert len(json.dumps(row, separators=(',', ':')).encode()) < 3072
    assert set(row['body']) == {'data'}
    assert all('feature' not in option and 'companion' not in option for option in row['body']['data']['record']['options'])
    assert choice_evidence.opportunity(store, oid)['options'] == expected
    assert choice_evidence.respond(store, oid, 'choice', 101, option_id=options[0]['id'])
    options[0]['feature'][0] = 999
    assert choice_evidence.opportunity(store, oid)['options'] == expected
    # Later preparation must not change the features of this already-held menu.
    latest, _, _ = prepared(store, offset=1)
    work = Activity()
    work.coordinator.writer = store
    try:
        def project():
            while row := store.choice_capture.next():
                observation_projection.apply(store, row)
                store.choice_capture.acknowledge(row['capture_id'])
        work.command(project)
    finally:
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
    ledger = store.rec_ledger.evidence()
    held = ledger.get('opportunity', oid)
    assert held['options'] == expected
    assert held['context'] == context['artifact']
    assert held['prediction'] == [option['id'] for option in sorted(expected, key=lambda item: -item['score'])]
    assert ledger.records('response')[0]['opportunity_id'] == oid
    raw = json.loads(ledger.read(ledger._path('opportunity', oid)))
    assert all('feature' not in option and 'companion' not in option for option in raw['options'])
    assert album_choices.load(store, 102)['items'] == latest


def test_upgrade_preserves_prepared_albums_and_pending_choice_after_interruption(file_backed_store, monkeypatch):
    store = file_backed_store
    items = records()
    payload = {'built_at': 90, 'items': items, 'context': {'at': 90, 'layers': {'now': {'events': 2}}}}
    store.rec_proposals.put_proposals('album_prepared', payload, 90)
    oid = choice_evidence.present(store, 'albums', [{**items[0], 'id': items[0]['browse_id']}],
                                  100, context=payload['context'], window=1)
    assert choice_evidence.respond(store, oid, 'choice', 101, option_id=items[0]['browse_id'])
    before = [(row['capture_id'], row['sequence'], row['observed_at']) for row in store.choice_capture.file.rows()]
    with monkeypatch.context() as patch:
        patch.setattr(store.choice_capture.file, '_publish', lambda row: (_ for _ in ()).throw(OSError('interrupted')))
        with pytest.raises(OSError, match='interrupted'):
            choice_capture_upgrade.capture(store, choice_evidence.freeze_context)
    choice_capture_upgrade.capture(store, choice_evidence.freeze_context)
    choice_capture_upgrade.capture(store, choice_evidence.freeze_context)
    assert [(row['capture_id'], row['sequence'], row['observed_at']) for row in store.choice_capture.file.rows()] == before
    assert album_choices.load(store, 105)['items'] == [{**item, 'id': item['browse_id']} for item in items]
    assert 'items' not in store.rec_proposals.get_proposals('album_prepared')
    assert choice_evidence.opportunity(store, oid)['options'][0]['feature'] == items[0]['feature']
    assert len(json.dumps(store.choice_capture.next(), separators=(',', ':')).encode()) < 3072
