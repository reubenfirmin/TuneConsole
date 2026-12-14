"""Inventory production file-body operations and their explicit FAO boundaries."""
import ast
import json
from pathlib import Path
import re
from unicodedata import normalize

ROOT = Path(__file__).resolve().parents[2]/'src'/'yt_playlist'
OPERATIONS = {'open','read_text','read_bytes','write_text','write_bytes','unlink'}
CALL_NAMES = OPERATIONS | {'load','dump','replace','rename','copy','copy2','copyfile','rmtree'}
CALL_IDENTIFIER = re.compile(
    r'\b(?:' + '|'.join(sorted(CALL_NAMES)) + r')\b'
    r'(?:\s|\\\r?\n|\#[^\r\n]*|\))*\(')

# A boundary names the actual non-asset operation and its narrow owner. Adding
# another raw file operation elsewhere requires an explicit inventory decision.
BOUNDARIES = {
 'native SQLite custody': {
  'core/db_checkpoint.py': ('_wal_checkpoint_due',),
  'repos/repair.py': ('_publish_backup',),
  'core/playback_inbox_upgrade.py': ('_retire',),
  'core/migrations/repair_compaction_file_paths.py': ('_copy_if_present',),
 },
 'retired storage or lock cleanup': {
  'controllers/managed_file_retention.py': ('ManagedFileRetention._prune_retired',),
  'controllers/undo_retention.py': ('_try_unlink_lock', 'UndoRetention.maintain'),
  'repos/managed_file_candidates.py': ('prune_retired_tree', 'prune_retired_tree._sweep', '_retire_metadata_directory'),
 },
 'TOML configuration or credentials': {
  'core/config_files.py': ('ConfigFiles.read', 'ConfigFiles.stage',
                           'ConfigFiles.publish', 'ConfigFiles.restore'),
  'core/config.py': ('load_accounts',), 'core/features.py': ('audio_vibes_enabled',),
  'core/runtime.py': ('Runtime.load','Runtime.apply_setup'),
  'core/setup.py': ('prepared_config','write_config','restore_config'),
  'rec/audio_vibe_cruise.py': ('_configured',),
  'rec/audio_vibe_runtime.py': ('configured',),
 },
 'SQL/code definition, never runtime JSON': {
  # Bundled schema and static package data sources never open account-owned runtime assets.
  'core/destination_schema.py': ('definition', 'release_definition'),
  'core/sqlite_workspaces.py': ('image',),
  'core/migrations/schema_definition.py': ('_read_statements',),
  'rec/acousticbrainz_vibes.py': ('bundled',),
  'util/genre_catalog.py': ('family_labels', 'catalog', '_parents'),
  'util/genre_family_data.py': ('load',),
 },
 'lock or fixed coordination counter': {
  'core/evidence_ledger.py': ('EvidenceLedger._budget','EvidenceLedger.storage_state',
      'EvidenceLedger._advance_generation','EvidenceLedger.maintain'),
  'core/playback_inbox_file.py': ('fence',),
  'core/album_feedback_outbox.py': ('fence',),
  'library/action_claim.py': ('_claim',),
 },
 'temporary SQLite workspace or human report': {
  'composition/application_lifecycle.py': ('ApplicationLifecycle.attach',),
  'core/sqlite_workspaces.py': ('open_workspace',),
 },
 'repository-owned SQL reader lifetime, no raw file body': {
  'rec/album_choices.py': ('_stored_companions',),
  'rec/stored_groups.py': ('selection_reader', 'Selection.tracks'),
 },
 'external network, zip, package metadata, OS or developer log': {
  'core/command_log.py': ('CommandLog._compact', 'CommandLog.append', 'CommandLog.page', 'CommandLog.recent_like_run'),
  'core/worker_ledger.py': ('WorkerLedger._prune_locked', 'WorkerLedger._read_lines', 'WorkerLedger.append', 'WorkerLedger.records'),
  # These open a member of an imported ZIP, bounded downloaded audio, or a
  # registered user file. None is an application-owned persisted body.
  'composition/updatecheck.py': ('_is_editable_install',),
  'controllers/spotify_library_parse.py': ('load_spotify_library',),
  'core/work_diagnostics.py': ('CpuDiagnostics._native_cpu',),
  'egress.py': ('EgressGuard.recent',),
  'library/local_music.py': ('open_registered_audio',),
  'library/local_audio_files.py': ('open_registered_audio',),
  'library/spotify_data.py': ('_load',), 'library/takeout.py': ('maybe_unzip','_unzip_html_member'),
  'library/taste_share.py': ('decode_profile',),
  'rec/tv_visual.py': ('_read_image',),
 },
}


def boundary(row):
    path,owner,call = row['path'],row['owner'],row['call']
    if (path == 'web/app_lifecycle.py' and owner == 'application_lifespan'
            and call in ('ctx.work.open()', 'ctx.live_events.open()')):
        return 'application work and event admission'
    if path=='core/fao.py':
        return 'FAO implementation, including leased temporary materialization'
    if row['operation']=='os.open' and owner=='_sync_directory':
        return 'directory fsync'
    if re.fullmatch(r"\(.* / '\.[a-z]+\.lock'\)\.open\('a\+b'\)",call):
        return 'domain reader/publication lock'
    if path.startswith('core/migrations/') and row['operation'].endswith('.read_text'):
        return 'frozen SQL schema source'
    if path.startswith('integrations/') and call=='json.load(response)':
        return 'external network JSON response'
    for reason,files in BOUNDARIES.items():
        if owner in files.get(path,()):
            return reason
    return None


def audit(root=ROOT, *, paths=None):
    return [{**row,'boundary':boundary(row)} for row in inventory(root, paths=paths)]


def inventory(root=ROOT, *, paths=None):
    results = []
    for path in sorted(root.rglob('*.py') if paths is None else paths):
        source = path.read_text()
        # A candidate's terminal identifier precedes its call parentheses, with
        # optional wrapping parentheses, whitespace, comments or continuations.
        # Normalize Python identifiers before this conservative filter. Strings
        # may keep an unnecessary parse, never hide a call.
        normalized = normalize('NFKC', source)
        if not CALL_IDENTIFIER.search(normalized):
            continue
        tree = ast.parse(source)
        class Visitor(ast.NodeVisitor):
            scopes = []
            def visit_Name(self, node):
                pass  # Identifiers and literals cannot contain nested calls.
            visit_Constant = visit_Name
            def visit_Attribute(self, node):
                self.visit(node.value)
            def visit_FunctionDef(self,node):
                self.scopes.append(node.name)
                self.generic_visit(node)
                self.scopes.pop()
            visit_AsyncFunctionDef = visit_FunctionDef
            visit_ClassDef = visit_FunctionDef
            def visit_Call(self,node):
                # Most production calls cannot be file operations. Inspect the
                # actual terminal identifier before unparsing nested receivers.
                function = node.func
                terminal = function.attr if isinstance(function, ast.Attribute) else (
                    function.id if isinstance(function, ast.Name) else None)
                if terminal not in CALL_NAMES:
                    self.generic_visit(node)
                    return
                name = ast.unparse(node.func)
                operation = name.rsplit('.',1)[-1]
                if ((operation in OPERATIONS and not name.startswith('fao.') and name not in
                        ('webbrowser.open','self.open','app.work.open'))
                        or name in ('json.load','json.dump','pickle.load','pickle.dump','joblib.load','joblib.dump','np.load','numpy.load')
                        or name in ('os.replace','os.rename','shutil.copy','shutil.copy2','shutil.copyfile','shutil.rmtree')):
                    results.append({'path':path.relative_to(root).as_posix(),'owner':'.'.join(self.scopes),
                        'line':node.lineno,'operation':name,'call':ast.unparse(node)})
                self.generic_visit(node)
        Visitor().visit(tree)
    return results


if __name__=='__main__':
    rows = audit()
    print(json.dumps(rows,indent=2))
    raise SystemExit(any(row['boundary'] is None for row in rows))
