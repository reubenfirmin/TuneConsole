"""Write a historical journal page for retention and upgrade checks."""

import hashlib

from yt_playlist.core import fao
from yt_playlist.core.evidence_contract import canonical


def legacy_journal_page(root, domain, entries):
    body = canonical({'format': 'fao-map-1', 'entries': entries})
    digest = hashlib.sha256(body).hexdigest()
    page = root / domain / digest[:2] / f'{digest}.json'
    fao.write(page, body)
    return page
