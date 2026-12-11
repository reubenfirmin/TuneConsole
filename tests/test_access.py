"""Every admission path consumes accumulated progression without feature work."""
import pytest

from yt_playlist.rec import access, account_growth


def test_supplied_growth_skips_progress_reads(monkeypatch):
    monkeypatch.setattr(account_growth, 'retained_access', lambda *args: pytest.fail('Unexpected file read'))
    state = {'vibes_ready': False, 'ready_areas': {'tv': True}, 'nodes': []}
    assert access.check(None, 'tv', now=1000, growth=state)
    assert not access.check(None, 'radio', now=1000, growth=state)


@pytest.mark.parametrize('area', ['directions', 'album-choices', 'radio', 'tv', 'discover', 'vibes', 'recent'])
def test_admission_reads_only_saved_unlocks(store, monkeypatch, area):
    monkeypatch.setattr(account_growth, 'view', lambda *args: pytest.fail('Admission rebuilt the journey'))
    assert not access.check(store, area, now=1000)
    store.onboarding_progress.record(1000, used=('recent',))
    store.conn.set_authorizer(lambda *args: 1)
    try:
        assert access.check(store, area, now=1000)
        access.require(store, area, now=1000)
    finally:
        store.conn.set_authorizer(None)


def test_require_preserves_the_action_error(store):
    with pytest.raises(access.AccessDenied) as error:
        access.require(store, 'radio', now=1000)
    assert error.value.area == 'radio'
    assert str(error.value) == access.DENIED_MESSAGE
