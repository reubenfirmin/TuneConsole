"""Local fingerprint lookup through the standard TuneConsole credential sources."""
from yt_playlist.controllers.access_configuration import AccessConfiguration
from yt_playlist.integrations.acoustid import AcoustIDIAO


KEY = 'acoustid_api_key'
APPLICATION_KEY = 'K7MTkBKQoh'
_iao = AcoustIDIAO()


def user_credential(settings):
    return AccessConfiguration(settings).credential('ACOUSTID_USER_KEY', KEY)


def configured(settings):
    return bool(user_credential(settings))


def lookup(fingerprint, duration, *, settings):
    return _iao.lookup(fingerprint, duration, lambda: (APPLICATION_KEY, user_credential(settings)))
