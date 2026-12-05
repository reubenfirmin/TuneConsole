"""Current real-library selections, with captured progression limits explicit."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

from tests.library_image.fixtures import report_file
from tests.schema import check_onboarding_features_review_actual as journey
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.core.store import Store

pytestmark = journey.pytestmark


def test_current_library_feature_selections(page, monkeypatch):
    original = journey.managed_database
    evidence = {}
    sources = (
        'rec/account_growth.py', 'rec/onboarding.py', 'rec/home_cards.py',
        'rec/home_prepared.py', 'controllers/album_menu.py',
        'controllers/story_preparation.py', 'controllers/home_query.py',
        'library/home_query_composition.py', 'core/worker_coordinator.py',
        'web/routes/home_growth.py', 'web/routes/home_tuning.py',
    )
    root = Path(journey.__file__).resolve().parents[2] / 'src/yt_playlist'

    def hashes():
        return {name: sha256((root / name).read_bytes()).hexdigest() for name in sources}

    def captured_library(*args, **kwargs):
        path = original(*args, **kwargs)
        if path is not None:
            store = Store(path)
            with closing(store.conn):
                store.init_schema()
                saved = store.onboarding_progress.read()
                evidence['captured_progress_file'] = store.onboarding_progress.path.is_file()
                evidence['captured_completion'] = saved['complete_at']
                evidence['controlled_access'] = saved['complete_at'] is None
                if evidence['controlled_access']:
                    # #2138 separately owns the missing captured progress file.
                    # Only access is supplied here; music and ranking inputs
                    # remain the actual captured Library. This cannot establish
                    # preservation of native onboarding completion.
                    store.onboarding_progress.record(1000,
                        usable=MAIN_PATH + ('rediscover',), setup_complete=True)
        return path

    monkeypatch.setattr(journey, 'managed_database', captured_library)
    evidence['source_before'] = hashes()
    try:
        journey.test_owner_opens_each_music_feature_and_changes_vibe(page, monkeypatch)
    finally:
        evidence['source_after'] = hashes()
        report_file('current-selection-scope.json').write_text(json.dumps(evidence, indent=2) + '\n')
