"""The upgrade reads the former packed definition and rejects corrupt ranges."""
import pytest

from yt_playlist.core import fao
from yt_playlist.core.migrations import packed_documents
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.migrations import legacy_group_documents as former


def test_flat_upgrade_reads_one_former_group_definition(tmp_path):
    encoded = canonical({'format': former.FORMAT, 'kind': 'definition',
                         'value': {'name': 'Likeness cluster'}})
    reference, = packed_documents.pack_encoded(tmp_path, [encoded],
        header=former.HEADER, pack_bytes=256 * 1024, max_bytes=former.MAX_PACK_BYTES)
    assert former.read(*reference, 'definition') == {'name': 'Likeness cluster'}
    with pytest.raises(ValueError, match='former musical group file reference'):
        former.read(*reference, 'generation')
    fao.write(reference[0], b'corrupt')
    with pytest.raises(ValueError):
        former.read(*reference, 'definition')
