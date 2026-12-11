"""Small shared pieces of provider request retry bookkeeping."""

from yt_playlist.util import net


def retry_deadline(error, now):
    return max(now + 30, net.retry_after(error, now))


def bounded_put(entries, key, value, limit):
    entries[key] = value
    entries.move_to_end(key)
    while len(entries) > limit:
        entries.popitem(last=False)
