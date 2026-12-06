"""Diagnose reported Local matching failures without changing their assertions."""
from types import SimpleNamespace

import pytest

from yt_playlist.core.activity import Activity
from tests import test_local_youtube_matching as original
from tests.test_local_youtube_matching import registered, fingerprint  # noqa: F401


@pytest.mark.parametrize('identified', [False, True])
def test_saved_download_assertions_with_real_worker(store, registered, monkeypatch, identified):
    constructor = original.LocalMusic
    work = Activity()
    work.close_admission()

    def local_music(store, supplied, stopping):
        assert isinstance(supplied, SimpleNamespace)
        return constructor(store, work, stopping)

    monkeypatch.setattr(original, 'LocalMusic', local_music)
    original.test_saved_download_work_is_never_scheduled_again(store, registered, monkeypatch, identified)


def test_saved_confirmation_assertions_with_real_worker(store, registered, fingerprint, monkeypatch):
    constructor = original.LocalMusic
    work = Activity()
    work.close_admission()
    monkeypatch.setattr(original, 'LocalMusic', lambda store, supplied, stopping:
                        constructor(store, work, stopping))
    original.test_existing_source_confirmation_remains_readable_and_reversible(
        store, registered, fingerprint, None)


@pytest.mark.parametrize('source_choice', ['local_policy', 'local_pin'])
def test_source_choice_assertions_after_normal_readback(store, registered, monkeypatch, source_choice):
    reconcile = store.playlists.reconcile_mirror
    replies = []

    def readback(*args, **kwargs):
        result = reconcile(*args, **kwargs)
        replies.append(result)
        if result == 'pending_update':
            result = reconcile(*args, **kwargs)
            replies.append(result)
        return result

    monkeypatch.setattr(store.playlists, 'reconcile_mirror', readback)
    original.test_explicit_youtube_recording_review_preserves_mirror_source_choice(
        store, registered, source_choice)
    assert replies == ['local_only', 'pending_update', 'confirmed']
