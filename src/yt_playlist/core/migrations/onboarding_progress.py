"""Cut over installed onboarding evidence before removing its old settings."""
from yt_playlist.core.onboarding_progress import OnboardingProgress, directory
from yt_playlist.core.schema_contract import MigrationError

NAME = 'onboarding_progress_file'
OLD_KEYS = ('onboard_setup_complete', 'home_main_unlocks_complete_at', 'home_main_unlocks_reset_at')


def install(conn, context):
    evidence = context.prepared
    if evidence is None:
        # Schema-definition construction has no listener evidence to convert.
        if conn.execute('SELECT 1 FROM recordings LIMIT 1').fetchone() is not None:
            raise MigrationError('Onboarding evidence must be captured before cutover')
        conn.executemany('DELETE FROM settings WHERE key=?', [(key,) for key in OLD_KEYS])
        return
    progress = OnboardingProgress(directory(conn), conn._repository_lock)
    progress.record(context.now, **evidence)
    conn.executemany('DELETE FROM settings WHERE key=?', [(key,) for key in OLD_KEYS])


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?,?) LIMIT 1', OLD_KEYS).fetchone():
        raise MigrationError('Old onboarding state remains after cutover')
