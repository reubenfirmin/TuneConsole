import sys
import pytest
from yt_playlist.composition import updatecheck as uc


class FakeSettings:
    def __init__(self, settings=None):
        self.settings = dict(settings or {})
    def get_setting(self, key, default=None):
        return self.settings.get(key, default)
    def set_setting(self, key, value):
        self.settings[key] = value or ""


class FakeStore:
    def __init__(self, settings=None):
        prefs = dict(settings or {})
        checked = prefs.pop('latest_version_checked_at', None)
        deadline = prefs.pop('latest_version_check_after', None)
        latest = prefs.pop('latest_version_seen', None)
        self.settings = FakeSettings(prefs)
        self.enrichment_state = FakeReleaseState(checked, deadline, latest)


class FakeReleaseState:
    def __init__(self, checked=None, deadline=None, latest=None):
        self.checked = float(checked) if checked is not None else None
        self.deadline = float(deadline) if deadline is not None else None
        self.latest = latest

    def release_check(self):
        return self.checked, self.deadline, self.latest

    def schedule_release_check(self, deadline):
        self.deadline = deadline

    def record_release_check(self, now, latest):
        self.checked = now
        if latest:
            self.latest = latest


def test_current_version_strips_dev_suffix(monkeypatch):
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.6.dev3+gabc1234")
    assert uc.current_version() == "0.1.6"
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.2.0")
    assert uc.current_version() == "0.2.0"


def test_install_kind_flatpak(monkeypatch):
    monkeypatch.setattr(uc, "is_dev_install", lambda: False)
    monkeypatch.setenv("FLATPAK_ID", "com.tuneconsole.TuneConsole")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert uc.install_kind() == "flatpak"


def test_install_kind_macos(monkeypatch):
    monkeypatch.setattr(uc, "is_dev_install", lambda: False)
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert uc.install_kind() == "macos"


def test_install_kind_unrecognized_release(monkeypatch):
    monkeypatch.setattr(uc, "is_dev_install", lambda: False)
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert uc.install_kind() == "release"


def test_install_kind_dev_beats_everything(monkeypatch):
    # An editable/source build wins even inside a flatpak sandbox: it is running checkout code,
    # not the packaged release, so 'flatpak update' would be the wrong advice.
    monkeypatch.setattr(uc, "is_dev_install", lambda: True)
    monkeypatch.setenv("FLATPAK_ID", "com.tuneconsole.TuneConsole")
    monkeypatch.setenv("YT_PLAYLIST_CONTAINER", "1")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert uc.install_kind() == "dev"


def test_container_update_nudge_reports_container_kind(monkeypatch):
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.6")
    monkeypatch.setattr(uc, "_is_editable_install", lambda: False)
    monkeypatch.setenv("YT_PLAYLIST_CONTAINER", "1")
    nudge = uc.update_nudge(FakeStore({"latest_version_seen": "0.2.0"}))
    assert nudge["kind"] == "container"
    # The command/label/link for that kind is presentation; see test_update_labels.py.


def test_is_dev_install_from_version_markers(monkeypatch):
    monkeypatch.setattr(uc, "_is_editable_install", lambda: False)
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.5.dev3+g2f5b17deb.d20260703")
    assert uc.is_dev_install() is True                      # .dev + local segment
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.5+g2f5b17deb")
    assert uc.is_dev_install() is True                      # bare local segment
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.6")
    assert uc.is_dev_install() is False                     # clean release tag


def test_is_dev_install_from_editable_metadata(monkeypatch):
    # Even a version that happens to sit exactly on a tag is a dev install if the dist is editable.
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.6")
    monkeypatch.setattr(uc, "_is_editable_install", lambda: True)
    assert uc.is_dev_install() is True


def test_update_nudge_none_when_no_latest_seen(monkeypatch):
    monkeypatch.setattr(uc, "is_dev_install", lambda: False)
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.6")
    assert uc.update_nudge(FakeStore()) is None


def test_update_nudge_none_when_current_is_latest(monkeypatch):
    monkeypatch.setattr(uc, "is_dev_install", lambda: False)
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.2.0")
    store = FakeStore({"latest_version_seen": "0.2.0"})
    assert uc.update_nudge(store) is None


def test_update_nudge_present_when_behind(monkeypatch):
    monkeypatch.setattr(uc, "is_dev_install", lambda: False)
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.6")
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    store = FakeStore({"latest_version_seen": "0.2.0"})
    nudge = uc.update_nudge(store)
    assert nudge == {"current": "0.1.6", "latest": "0.2.0", "kind": "release"}


def test_update_nudge_dev_build_on_latest_does_not_nag(monkeypatch):
    monkeypatch.setattr(uc, "_is_editable_install", lambda: False)
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.2.0.dev4+gdead")
    store = FakeStore({"latest_version_seen": "0.2.0"})
    assert uc.update_nudge(store) is None


def test_update_nudge_dev_build_behind_latest_does_not_nag(monkeypatch):
    # Regression: a source/editable checkout reports a stale, sanitized base version (0.1.5 here,
    # from 0.1.5.dev3+g<hash>) that looks 'behind' the newest release, but it is running HEAD code
    # and is not pip-managed. It must not be nagged to reinstall.
    monkeypatch.setattr(uc, "_is_editable_install", lambda: False)
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.5.dev3+g2f5b17deb.d20260703")
    store = FakeStore({"latest_version_seen": "0.1.7"})
    assert uc.update_nudge(store) is None


def test_update_nudge_editable_build_on_tag_does_not_nag(monkeypatch):
    # Editable install whose version sits exactly on a tag: no dev/local marker, caught via metadata.
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.6")
    monkeypatch.setattr(uc, "_is_editable_install", lambda: True)
    store = FakeStore({"latest_version_seen": "0.2.0"})
    assert uc.update_nudge(store) is None


def test_update_nudge_suppressed_for_dismissed_version(monkeypatch):
    monkeypatch.setattr(uc, "is_dev_install", lambda: False)
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.6")
    store = FakeStore({"latest_version_seen": "0.2.0",
                       "backend_update_dismissed_version": "0.2.0"})
    assert uc.update_nudge(store) is None


def test_update_nudge_returns_after_newer_release_than_dismissed(monkeypatch):
    monkeypatch.setattr(uc, "is_dev_install", lambda: False)
    monkeypatch.setattr(uc, "_raw_version", lambda: "0.1.6")
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    store = FakeStore({"latest_version_seen": "0.3.0",
                       "backend_update_dismissed_version": "0.2.0"})
    assert uc.update_nudge(store)["latest"] == "0.3.0"


def test_check_latest_fetches_and_caches_when_never_checked(monkeypatch):
    monkeypatch.setattr(uc, "_fetch_latest_release", lambda: "0.2.0")
    store = FakeStore()
    uc.check_latest(store, now=1000.0)
    assert store.enrichment_state.release_check() == (1000., None, '0.2.0')


def test_fresh_install_defers_automatic_check_and_preserves_deadline_across_restart(monkeypatch):
    calls = []
    monkeypatch.setattr(uc, "_fetch_latest_release", lambda: calls.append(1) or "0.2.0")
    store = FakeStore()
    uc.schedule_first_check(store, 1000)
    uc.check_latest(store, 1000)
    assert calls == []
    assert store.enrichment_state.release_check() == (None, 1000 + uc._CHECK_INTERVAL_S, None)
    uc.schedule_first_check(store, 2000)  # a restart must not postpone the deadline
    uc.check_latest(store, 1000 + 4 * 3600 - 1)
    assert calls == []
    uc.check_latest(store, 1000 + 4 * 3600)
    assert calls == [1]
    assert store.enrichment_state.release_check()[2] == "0.2.0"
    uc.check_latest(store, 1000 + 4 * 3600 + 1)
    assert calls == [1]


def test_scheduling_first_check_preserves_existing_install_cadence(monkeypatch):
    calls = []
    monkeypatch.setattr(uc, "_fetch_latest_release", lambda: calls.append(1) or "0.3.0")
    store = FakeStore({"latest_version_checked_at": "1000", "latest_version_seen": "0.2.0"})
    uc.schedule_first_check(store, 1000 + 4 * 3600)
    assert store.enrichment_state.release_check()[1] is None
    uc.check_latest(store, 1000 + 4 * 3600)
    assert calls == [1]


def test_check_latest_skips_when_checked_recently(monkeypatch):
    calls = []
    monkeypatch.setattr(uc, "_fetch_latest_release", lambda: calls.append(1) or "0.9.9")
    store = FakeStore({"latest_version_checked_at": "1000.0", "latest_version_seen": "0.2.0"})
    uc.check_latest(store, now=1000.0 + 3600)                    # only 1h later
    assert calls == []                                            # not fetched
    assert store.enrichment_state.release_check()[2] == "0.2.0"


def test_check_latest_refetches_after_interval(monkeypatch):
    monkeypatch.setattr(uc, "_fetch_latest_release", lambda: "0.3.0")
    store = FakeStore({"latest_version_checked_at": "1000.0", "latest_version_seen": "0.2.0"})
    uc.check_latest(store, now=1000.0 + 4 * 3600)                # exactly 4h later
    assert store.enrichment_state.release_check()[2] == "0.3.0"


def test_check_latest_fail_silent_keeps_cached_value(monkeypatch):
    def boom():
        raise OSError("offline")
    monkeypatch.setattr(uc, "_fetch_latest_release", boom)
    store = FakeStore({"latest_version_seen": "0.2.0"})
    uc.check_latest(store, now=5000.0)                            # must not raise
    assert store.enrichment_state.release_check() == (5000., None, '0.2.0')


def test_maybe_check_update_swallows_errors():
    from yt_playlist.web.background_jobs import BackgroundJobs

    warnings = []

    class Ctx:
        store = FakeStore()
        now_fn = staticmethod(lambda: 1000.0)
        update_checks = staticmethod(lambda: type('Checks', (), {'tick': staticmethod(boom)})())
        class logger:
            @staticmethod
            def warning(*a, **k):
                warnings.append(a)

    def boom(now):
        raise RuntimeError("kaboom")
    BackgroundJobs(Ctx)._update()          # must not raise
    assert warnings


def test_maybe_check_update_invokes_check():
    from yt_playlist.web.background_jobs import BackgroundJobs
    seen = {}

    class Ctx:
        store = FakeStore()
        now_fn = staticmethod(lambda: 4242.0)
        update_checks = staticmethod(lambda: type('Checks', (), {
            'tick': staticmethod(lambda now: seen.update(now=now))})())
        class logger:
            @staticmethod
            def warning(*a, **k): pass

    BackgroundJobs(Ctx)._update()
    assert seen["now"] == 4242.0
