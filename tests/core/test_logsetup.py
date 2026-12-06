"""The packaged builds have no terminal, so app.log is the only record they leave. These pin the
three things that make that true: the file gets written, repeat configure() calls don't stack
handlers on a stale fd (uvicorn --reload re-imports build_app), and a None stderr (the macOS
.app, built with console=False) doesn't take the process down."""
import logging
import logging.handlers
import sys

import pytest

from yt_playlist.core import logsetup


@pytest.fixture(autouse=True)
def _restore_logging(monkeypatch):
    """configure() mutates the root logger and two excepthooks; put them back."""
    root = logging.getLogger()
    saved = list(root.handlers), root.level, sys.excepthook, threading_hook()
    access = logging.getLogger("uvicorn.access")
    saved_access_disabled = access.disabled
    monkeypatch.delenv("YT_PLAYLIST_ACCESS_LOG", raising=False)
    audit = logging.getLogger("yt_playlist.home_audit")
    saved_audit = list(audit.handlers), audit.level, audit.propagate
    yield
    for h in list(audit.handlers):
        audit.removeHandler(h)
        if h not in saved_audit[0]:
            h.close()
    for h in saved_audit[0]:
        audit.addHandler(h)
    audit.setLevel(saved_audit[1])
    audit.propagate = saved_audit[2]
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in saved[0]:
        root.addHandler(h)
    root.setLevel(saved[1])
    access.disabled = saved_access_disabled
    sys.excepthook = saved[2]
    set_threading_hook(saved[3])
    logsetup._installed.clear()
    logsetup._hooks_installed = False


def threading_hook():
    import threading
    return threading.excepthook


def set_threading_hook(hook):
    import threading
    threading.excepthook = hook


def _file_handlers(root):
    return [h for h in root.handlers if isinstance(h, logging.handlers.TimedRotatingFileHandler)]


def test_configure_writes_records_to_the_log_file(tmp_path):
    path = tmp_path / "app.log"
    logsetup.configure(log_path=path)
    logging.getLogger("yt_playlist.test").error("YouTube request failed")
    for h in _file_handlers(logging.getLogger()):
        h.flush()
    assert "YouTube request failed" in path.read_text()


def test_configure_creates_missing_log_directory(tmp_path):
    path = tmp_path / "logs" / "app.log"
    logsetup.configure(log_path=path)
    assert path.parent.is_dir()


def test_configure_is_idempotent(tmp_path):
    """--reload re-imports build_app() in a child; handlers must not accumulate."""
    logsetup.configure(log_path=tmp_path / "app.log")
    logsetup.configure(log_path=tmp_path / "app.log")
    assert len(_file_handlers(logging.getLogger())) == 1
    audit = logging.getLogger("yt_playlist.home_audit")
    assert len(_file_handlers(audit)) == 1
    audit.info('{"event":"test"}')
    assert (tmp_path / "home-cards.jsonl").read_text() == '{"event":"test"}\n'
    assert '"event":"test"' not in (tmp_path / "app.log").read_text()


def test_configure_leaves_foreign_handlers_alone(tmp_path):
    """We retire only what we installed, so pytest's caplog and friends survive."""
    root = logging.getLogger()
    foreign = logging.NullHandler()
    root.addHandler(foreign)
    logsetup.configure(log_path=tmp_path / "app.log")
    logsetup.configure(log_path=tmp_path / "app.log")
    assert foreign in root.handlers


def test_configure_survives_a_none_stderr(tmp_path, monkeypatch):
    """PyInstaller's console=False build really does set sys.stderr to None."""
    monkeypatch.setattr(sys, "stderr", None)
    logsetup.configure(log_path=tmp_path / "app.log")
    root = logging.getLogger()
    assert not [h for h in root.handlers if type(h) is logging.StreamHandler]
    logging.getLogger("yt_playlist.test").info("still alive")   # must not raise


def test_configure_adds_stderr_handler_when_present(tmp_path):
    logsetup.configure(log_path=tmp_path / "app.log")
    root = logging.getLogger()
    assert [h for h in root.handlers if type(h) is logging.StreamHandler]


def test_log_level_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("YT_PLAYLIST_LOG_LEVEL", "debug")
    logsetup.configure(log_path=tmp_path / "app.log")
    assert logging.getLogger().level == logging.DEBUG


def test_log_level_defaults_to_info_on_garbage(tmp_path, monkeypatch):
    monkeypatch.setenv("YT_PLAYLIST_LOG_LEVEL", "not-a-level")
    logsetup.configure(log_path=tmp_path / "app.log")
    assert logging.getLogger().level == logging.INFO


@pytest.mark.parametrize("access_log", [None, "1"])
def test_access_logs_are_opt_in_without_hiding_errors(tmp_path, monkeypatch, access_log):
    if access_log is not None:
        monkeypatch.setenv("YT_PLAYLIST_ACCESS_LOG", access_log)
    path = tmp_path / "app.log"
    logsetup.configure(log_path=path)
    logging.getLogger("uvicorn.access").info('127.0.0.1 - "GET /bridge/status HTTP/1.1" 200')
    logging.getLogger("yt_playlist.test").info("application ready")
    try:
        raise ValueError("request failed")
    except ValueError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    text = path.read_text()
    assert ("GET /bridge/status" in text) == (access_log == "1")
    assert "application ready" in text
    assert "Exception in ASGI application" in text
    assert "ValueError: request failed" in text


def test_reconfigure_applies_access_log_setting(tmp_path, monkeypatch):
    path = tmp_path / "app.log"
    access = logging.getLogger("uvicorn.access")
    logsetup.configure(log_path=path)
    access.info("quiet by default")
    monkeypatch.setenv("YT_PLAYLIST_ACCESS_LOG", "1")
    logsetup.configure(log_path=path)
    access.info("enabled for diagnostics")
    monkeypatch.setenv("YT_PLAYLIST_ACCESS_LOG", "0")
    logsetup.configure(log_path=path)
    access.info("quiet again")
    assert path.read_text().count("enabled for diagnostics") == 1
    assert "quiet" not in path.read_text()


def test_uncaught_exception_is_logged_and_delegated(tmp_path):
    """The whole point: a crash in a packaged build leaves a traceback behind."""
    called = []
    sys.excepthook = lambda *a: called.append(a)
    logsetup.configure(log_path=tmp_path / "app.log")
    try:
        raise ValueError("boom")
    except ValueError:
        sys.excepthook(*sys.exc_info())
    for h in _file_handlers(logging.getLogger()):
        h.flush()
    text = (tmp_path / "app.log").read_text()
    assert "uncaught exception" in text
    assert "ValueError: boom" in text
    assert called, "the original excepthook must still run"


def test_keyboard_interrupt_is_not_logged_as_a_crash(tmp_path):
    called = []
    sys.excepthook = lambda *a: called.append(a)
    logsetup.configure(log_path=tmp_path / "app.log")
    try:
        raise KeyboardInterrupt
    except KeyboardInterrupt:
        sys.excepthook(*sys.exc_info())
    for h in _file_handlers(logging.getLogger()):
        h.flush()
    assert "uncaught exception" not in (tmp_path / "app.log").read_text()
    assert called, "Ctrl-C must still reach the original excepthook"


def test_uncaught_thread_exception_is_logged(tmp_path):
    import threading
    logsetup.configure(log_path=tmp_path / "app.log")

    def explode():
        raise RuntimeError("thread boom")

    t = threading.Thread(target=explode, name="exploder")
    t.start()
    t.join()
    for h in _file_handlers(logging.getLogger()):
        h.flush()
    text = (tmp_path / "app.log").read_text()
    assert "uncaught exception in thread exploder" in text
    assert "RuntimeError: thread boom" in text


def test_configure_retains_three_days_and_prunes_older_backups_on_startup(tmp_path):
    from yt_playlist.egress import EgressGuard

    for day in range(1, 8):
        (tmp_path / f"app.log.2026-12-0{day}").write_text("old\n")
        (tmp_path / f"network.log.2026-12-0{day}").write_text("old\n")
    logsetup.configure(log_path=tmp_path / "app.log")
    assert _file_handlers(logging.getLogger())[0].backupCount == 3
    assert sorted(p.name for p in tmp_path.glob("app.log.*")) == [
        "app.log.2026-12-05", "app.log.2026-12-06", "app.log.2026-12-07",
    ]
    guard = EgressGuard(log_path=tmp_path / "network.log")
    assert guard.log_path == tmp_path / "network.log"
    assert sorted(p.name for p in tmp_path.glob("network.log.*")) == [
        "network.log.2026-12-05", "network.log.2026-12-06", "network.log.2026-12-07",
    ]
