"""Tools setup, exact JSON preview, selection and the shared song action."""
import json
from pathlib import Path
import socket
import sys

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.live_server import LiveServer
from tests.browser.quiet_action_support import action_evidence  # noqa: F401
from tests.test_song_actions import seed_song_actions
from tests.test_custom_commands import definition, finished
from yt_playlist.core.command_contract import TRIGGERS


@pytest.fixture
def command_app(store):
    data = seed_song_actions(store)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(data['app'], host='127.0.0.1', port=port, log_level='warning'))
    with LiveServer(server):
        yield {**data, 'base': f'http://127.0.0.1:{port}'}


def choose_tracks(page, query, *titles):
    preview = page.get_by_role('dialog', name='Preview inputs', exact=True)
    for title in titles:
        preview.get_by_role('searchbox', name='Search music', exact=True).fill(query)
        preview.get_by_role('button', name=f'Select {title}', exact=True).click()
        expect(preview.get_by_role('region', name='Matching tracks')).to_be_hidden()
        expect(page.locator('dialog:visible')).to_have_count(1)


def open_workspace(page, name='Preview inputs'):
    page.get_by_role('button', name=name, exact=True).click()
    dialog = page.get_by_role('dialog', name=name, exact=True)
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role('searchbox', name='Search music')).to_be_focused()
    return dialog


def test_empty_commands_stays_closed_after_navigation_and_reload(command_app, page, request):
    page.goto(command_app['base'] + '/mcp')
    page.get_by_role('button', name='Tools').click()
    page.get_by_role('link', name='Custom commands').click()
    expect(page.get_by_role('heading', name='Custom commands')).to_be_visible()
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'commands-empty-after-tools.png'), full_page=True)
    for _ in range(2):
        expect(page.locator('.command-workspace')).to_be_hidden()
        expect(page.locator('.command-editor')).to_be_hidden()
        expect(page.get_by_role('button', name='New command')).to_be_visible()
        expect(page.get_by_role('button', name='Run on tracks')).to_be_hidden()
        expect(page.get_by_role('button', name='Search tracks')).to_be_hidden()
        page.locator('.command-workspace').evaluate("el => el.setAttribute('open', '')")
        expect(page.locator('.command-workspace')).to_be_hidden()
        page.locator('.command-workspace').evaluate("el => el.removeAttribute('open')")
        page.reload()
    page.get_by_role('button', name='Preview inputs').click()
    expect(page.get_by_role('dialog', name='Preview inputs')).to_be_visible()
    page.reload()
    expect(page.locator('.command-workspace')).to_be_hidden()
    page.go_back()
    page.go_forward()
    expect(page.locator('.command-workspace')).to_be_hidden()
    expect(page.get_by_role('button', name='Search tracks')).to_be_hidden()


def test_configure_preview_and_run_from_song_menu(command_app, page, request):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1050})
    base = command_app['base']
    page.goto(base + '/commands')
    expect(page.get_by_text('No commands yet.', exact=False)).to_be_visible()
    page.get_by_role('button', name='New command', exact=True).click()
    editor = page.locator('.command-editor')
    editor.get_by_label('Name', exact=True).fill('Print track title')
    editor.get_by_label('Executable', exact=True).fill(sys.executable)
    editor.get_by_label('Arguments', exact=False).fill('-c\nimport json,sys; print(json.load(sys.stdin)["metadata"]["title"])')
    editor.get_by_role('button', name='Save command', exact=True).click()
    expect(page.locator('.command-definition')).to_contain_text('Print track title')
    expect(page.get_by_role('button', name='Search tracks', exact=True)).to_be_hidden()
    expect(page.get_by_role('heading', name='Execution history', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Run on tracks', exact=True)).to_have_count(0)
    workspace = open_workspace(page)
    choose_tracks(page, 'Owned Song', 'Owned Song')
    expect(workspace.locator('.command-track-picker')).to_be_hidden()
    expect(page.get_by_label('Preview track', exact=True)).to_contain_text('Owned Song')
    expect(page.get_by_label('Command JSON preview')).to_contain_text('tuneconsole.command.v2')
    expect(page.get_by_label('Command JSON preview')).to_contain_text('Owned Song')
    assert command_app['app'].state.ctx.custom_commands.history.page()['items'] == []
    expect(page.get_by_label('Command JSON preview')).to_be_visible()
    expect(page.get_by_text('View JSON input', exact=True)).to_have_count(0)
    expect(page.locator('.command-event-help')).to_have_count(0)
    expect(page.get_by_label('Extra event fields (JSON)', exact=True)).to_be_hidden()
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'command-preview-expanded.png'))
    workspace.get_by_role('button', name='Close', exact=True).click()
    expect(page.get_by_role('button', name='Preview inputs', exact=True)).to_be_focused()
    page.goto(f'{base}/playlist/{command_app["source"]}')
    page.get_by_role('button', name='More actions for Owned Song', exact=True).click()
    page.get_by_role('menuitem', name='Run command', exact=True).click()
    dialog = page.get_by_role('dialog', name='Run command', exact=True)
    expect(dialog).to_be_visible()
    expect(dialog).not_to_contain_text('one invocation per track')
    expect(dialog.get_by_role('button', name='Cancel', exact=True)).to_have_count(0)
    expect(dialog.get_by_role('button', name='Run', exact=True)).to_be_disabled()
    dialog.get_by_role('button', name='Close', exact=True).click()
    expect(dialog).to_be_hidden()
    assert command_app['app'].state.ctx.custom_commands.history.page()['items'] == []
    page.get_by_role('button', name='More actions for Owned Song', exact=True).click()
    page.get_by_role('menuitem', name='Run command', exact=True).click()
    dialog.get_by_label('Command', exact=True).select_option(label='Print track title')
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1050})
        page.screenshot(path=str(Path(request.config.getoption('output')) / f'run-command-{width}.png'))
    page.set_viewport_size({'width': 1440, 'height': 1050})
    dialog.get_by_role('button', name='Run', exact=True).click()
    expect(dialog).to_be_hidden()
    finished(command_app['app'].state.ctx.custom_commands, 1)
    page.goto(base + '/commands')
    expect(page.locator('.command-execution')).to_contain_text('Exit 0')
    expect(page.get_by_role('button', name='Refresh history')).to_be_visible()
    page.locator('.command-execution summary').click()
    expect(page.locator('.command-execution pre:visible')).to_have_text('Owned Song\n')
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'command-workspace.png'), full_page=True)
    page.set_viewport_size({'width': 1024, 'height': 1000})
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'commands-history-1024.png'), full_page=True)

    page.goto(f'{base}/playlist/{command_app["source"]}')
    page.get_by_role('button', name='More actions for Owned Song', exact=True).click()
    page.get_by_role('menuitem', name='Run command', exact=True).click()
    expect(dialog).to_be_visible()
    dialog.get_by_label('Command', exact=True).select_option(label='Print track title')
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'song-run-command.png'))
    dialog.get_by_role('button', name='Run', exact=True).click()
    expect(dialog).to_be_hidden()
    assert len(finished(command_app['app'].state.ctx.custom_commands, 2)) == 2
    assert errors == []


@pytest.mark.parametrize('width', [1440, 1024])
def test_playlist_selection_runs_one_command_per_selected_track(command_app, page, request, width):
    source = command_app['source']
    store = command_app['store']
    second = store.tracks.upsert_track('second-song', 'Second Song', 'Another Artist', '', 200)
    store.playlists.set_playlist_tracks(source, [*store.playlists.get_playlist_track_ids(source), second])
    commands = command_app['app'].state.ctx.custom_commands
    commands.save(definition(argv=[sys.executable, '-c',
        'import json,sys; print(json.dumps(json.load(sys.stdin)))']))
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(f'{command_app["base"]}/playlist/{source}')
    page.get_by_role('button', name='Select tracks', exact=True).click()
    rows = page.locator('#playlist-track-body tr.srow')
    expect(rows).to_have_count(2)
    rows.nth(0).get_by_role('checkbox', name='Select track 1: Owned Song').check()
    rows.nth(1).get_by_role('checkbox', name='Select track 2: Second Song').check()
    expect(page.locator('.playlist-selection-active [role="status"]')).to_have_text('2 selected')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'playlist-command-selection-{width}.png'))
    page.get_by_role('button', name='Run command', exact=True).click()
    dialog = page.get_by_role('dialog', name='Run command', exact=True)
    expect(dialog).to_contain_text('2 selected tracks; one run per track.')
    dialog.get_by_label('Command', exact=True).select_option(label='My command')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'playlist-command-confirm-{width}.png'))
    dialog.get_by_role('button', name='Run', exact=True).click()
    expect(dialog).to_be_hidden()
    records = finished(commands, 2)
    payloads = [json.loads(record['stdout']) for record in records]
    assert {payload['metadata']['title'] for payload in payloads} == {'Owned Song', 'Second Song'}
    assert all(payload['event']['kind'] == 'manual' for payload in payloads)
    assert len({payload['event']['id'] for payload in payloads}) == 2


@pytest.mark.parametrize('width', [1440, 1024])
def test_command_setup_is_a_focused_dialog_with_save_cancel_and_delete(command_app, page, request, width):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(command_app['base'] + '/commands')
    section = page.get_by_role('region', name='Your commands', exact=True)
    expect(section.get_by_role('button', name='New command', exact=True)).to_be_visible()
    expect(page.locator('.command-page-links')).to_have_count(0)
    expect(page.get_by_role('button', name='Run on tracks', exact=True)).to_have_count(0)
    assert page.get_by_role('button', name='Preview inputs').bounding_box()['y'] < section.bounding_box()['y']
    for name in ('Refresh history', 'Newer executions', 'Older executions'):
        expect(page.get_by_role('button', name=name, exact=True)).to_be_hidden()
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'commands-empty-{width}.png'), full_page=True)
    workspace = page.locator('.command-workspace')
    expect(workspace).to_be_hidden()
    history = page.get_by_role('region', name='Execution history', exact=True)
    original_layout = history.evaluate('(el) => ({top: el.offsetTop, height: el.offsetHeight})')
    page.get_by_role('button', name='New command', exact=True).click()
    dialog = page.get_by_role('dialog', name='New command', exact=True)
    expect(dialog).to_be_visible()
    expect(dialog.get_by_label('Name', exact=True)).to_be_focused()
    assert history.evaluate('(el) => ({top: el.offsetTop, height: el.offsetHeight})') == original_layout
    dialog.get_by_label('Name', exact=True).fill('Export playlist')
    dialog.get_by_label('Executable', exact=True).fill('/home/me/bin/export-playlist')
    dialog.get_by_label('Arguments', exact=False).fill('--destination\n/home/me/Music/exports')
    dialog.locator('#command-trigger').click()
    choices = dialog.get_by_role('listbox', name='Run when', exact=True)
    expect(choices).to_be_visible()
    expect(choices.get_by_role('option', name='Playback ended', exact=False)).to_contain_text('Playback stops or the media ends')
    expect(choices.locator('[data-kind="play_complete"]')).to_contain_text('at or after 85%')
    expect(choices.get_by_role('option', name='Play complete - already liked', exact=False)).to_contain_text('past 24 hours')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'command-trigger-menu-{width}.png'))
    choices.locator('[data-kind="playlist_changed"]').click()
    expect(choices).to_be_visible()
    choices.locator('[data-kind="like"]').click()
    expect(choices.locator('[data-kind="like"]')).to_have_attribute('aria-selected', 'true')
    expect(choices.locator('[data-kind="playlist_changed"]')).to_have_attribute('aria-selected', 'true')
    expect(dialog.locator('#command-trigger')).to_contain_text('Playlist changed')
    expect(dialog.locator('#command-trigger')).to_contain_text('Like')
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'command-multiple-events-{width}.png'))
    choices.locator('[data-kind="like"]').click()
    expect(choices.locator('[data-kind="like"]')).to_have_attribute('aria-selected', 'false')
    dialog.locator('#command-trigger').press('ArrowDown')
    expect(choices.locator('[data-kind="playlist_changed"]')).to_be_focused()
    page.keyboard.press('ArrowDown')
    expect(choices.locator('[data-kind="command_exit"]')).to_be_focused()
    page.keyboard.press('Escape')
    expect(choices).to_be_hidden()
    expect(dialog).to_be_visible()
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'new-command-{width}.png'))
    dialog.get_by_role('button', name='Cancel', exact=True).click()
    expect(dialog).to_be_hidden()
    expect(page.locator('.command-definition')).to_have_count(0)
    expect(page.get_by_role('button', name='New command', exact=True)).to_be_focused()

    page.get_by_role('button', name='New command', exact=True).click()
    expect(dialog.get_by_label('Name', exact=True)).to_have_value('')
    dialog.get_by_label('Name', exact=True).fill('Print track title')
    dialog.get_by_label('Executable', exact=True).fill(sys.executable)
    dialog.get_by_label('Arguments', exact=False).fill('-c\nprint("done")')
    dialog.locator('#command-trigger').click()
    choices.locator('[data-kind="like"]').click()
    choices.locator('[data-kind="enriched"]').click()
    page.keyboard.press('Escape')
    dialog.get_by_role('button', name='Save command', exact=True).click()
    expect(dialog).to_be_hidden()
    expect(page.locator('.command-definition')).to_contain_text('Print track title')
    expect(page.locator('.command-definition')).to_contain_text('Like, Metadata enriched')
    # The ordinary page keeps the command's name and trigger, not its command line.
    expect(page.locator('.command-list')).not_to_contain_text(sys.executable)

    edit_button = page.get_by_role('button', name='Edit Print track title', exact=True)
    edit_button.click()
    editor = page.get_by_role('dialog', name='Edit command', exact=True)
    expect(editor.get_by_label('Executable', exact=True)).to_have_value(sys.executable)
    editor.locator('#command-trigger').click()
    choices = editor.get_by_role('listbox', name='Run when', exact=True)
    expect(choices.locator('[data-kind="like"]')).to_have_attribute('aria-selected', 'true')
    expect(choices.locator('[data-kind="enriched"]')).to_have_attribute('aria-selected', 'true')
    page.keyboard.press('Escape')
    editor.get_by_label('Name', exact=True).fill('Unsaved change')
    page.keyboard.press('Escape')
    expect(editor).to_be_hidden()
    expect(edit_button).to_be_focused()
    expect(page.locator('.command-definition')).not_to_contain_text('Unsaved change')

    edit_button.click()
    editor.get_by_label('Name', exact=True).fill('Print title')
    editor.get_by_label('Enabled', exact=True).uncheck()
    page.screenshot(path=str(Path(request.config.getoption('output')) / f'edit-command-{width}.png'))
    editor.get_by_role('button', name='Save command', exact=True).click()
    expect(page.locator('.command-definition')).to_contain_text('Print title')
    expect(page.locator('.command-definition')).to_contain_text('Disabled')
    page.get_by_role('button', name='Edit Print title', exact=True).click()
    editor.get_by_role('button', name='Delete command', exact=True).click()
    expect(editor).to_be_hidden()
    expect(page.locator('.command-definition')).to_have_count(0)
    assert command_app['app'].state.ctx.custom_commands.history.page()['items'] == []
    assert errors == []


def test_all_events_can_be_saved_together_and_cleared_to_manual(command_app, page, request):
    commands = command_app['app'].state.ctx.custom_commands
    upstream = commands.save({**definition(), 'name': 'Prepare files'})
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(command_app['base'] + '/commands')
    page.get_by_role('button', name='New command', exact=True).click()
    editor = page.get_by_role('dialog', name='New command', exact=True)
    editor.get_by_label('Name', exact=True).fill('All events')
    editor.get_by_label('Executable', exact=True).fill(sys.executable)
    editor.locator('#command-trigger').click()
    choices = editor.get_by_role('listbox', name='Run when', exact=True)
    kinds = [kind for kind in TRIGGERS if kind != 'manual']
    for kind in kinds:
        choices.locator(f'[data-kind="{kind}"]').click()
    page.keyboard.press('Escape')
    expect(editor.locator('#command-trigger')).to_have_text(f'{len(kinds)} events selected')
    editor.get_by_label('Upstream command', exact=True).select_option(upstream)
    editor.get_by_label('Exit code', exact=True).fill('7')
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'command-all-events.png'))
    page.set_viewport_size({'width': 1024, 'height': 1000})
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'command-all-events-1024.png'))
    editor.get_by_role('button', name='Save command', exact=True).click()
    expect(editor).to_be_hidden()
    saved = next(item for item in commands.list() if item['name'] == 'All events')
    assert [trigger['kind'] for trigger in saved['triggers']] == kinds
    assert saved['triggers'][-1] == {'kind': 'command_exit', 'command_id': upstream, 'exit_code': 7}
    details = page.locator('.command-definition').filter(has_text='All events').locator('.command-event-details')
    expect(details.locator('summary')).to_have_text(f'{len(kinds)} events')
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1000})
        page.screenshot(path=str(Path(request.config.getoption('output')) / f'command-all-events-list-collapsed-{width}.png'))
    details.locator('summary').click()
    expect(details).to_contain_text('Prepare files · exit 7')
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1000})
        page.screenshot(path=str(Path(request.config.getoption('output')) / f'command-all-events-list-{width}.png'))

    page.reload()
    page.get_by_role('button', name='Edit All events', exact=True).click()
    editor = page.get_by_role('dialog', name='Edit command', exact=True)
    expect(editor.get_by_label('Upstream command', exact=True)).to_have_value(upstream)
    expect(editor.get_by_label('Exit code', exact=True)).to_have_value('7')
    editor.locator('#command-trigger').click()
    choices = editor.get_by_role('listbox', name='Run when', exact=True)
    expect(choices.locator('[aria-selected="true"]')).to_have_count(len(kinds))
    choices.locator('[data-kind="enriched"]').click()
    expect(choices.locator('[aria-selected="true"]')).to_have_count(len(kinds) - 1)
    choices.locator('[data-kind="manual"]').click()
    expect(choices.locator('[aria-selected="true"]')).to_have_count(1)
    page.keyboard.press('Escape')
    expect(editor.get_by_label('Upstream command', exact=True)).to_have_count(0)
    editor.get_by_role('button', name='Save command', exact=True).click()
    expect(editor).to_be_hidden()
    assert next(item for item in commands.list() if item['name'] == 'All events')['triggers'] == []


def test_preview_clears_previous_payload_when_context_or_request_fails(command_app, page, request):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1050})
    store = command_app['store']
    first = store.playlists.get_playlist_track_ids(command_app['source'])[0]
    second = store.tracks.upsert_track('second-song', 'Second Song', 'Another artist', 'Album', 200)
    store.playlists.set_playlist_tracks(command_app['source'], [first, second])
    page.goto(command_app['base'] + '/commands')
    open_workspace(page)
    choose_tracks(page, 'Song', 'Owned Song', 'Second Song')
    page.get_by_label('Preview track', exact=True).select_option(str(first))
    preview = page.get_by_label('Command JSON preview')
    copy = page.get_by_role('button', name='Copy JSON', exact=True)
    expect(preview).to_contain_text('Owned Song')
    expect(copy).to_be_enabled()

    page.get_by_text('Extra test fields (optional)', exact=True).click()
    context = page.get_by_label('Extra event fields (JSON)', exact=True)
    for invalid in ('{', '[]'):
        context.fill(invalid)
        expect(preview).to_be_hidden()
        expect(preview).to_have_text('')
        expect(copy).to_be_disabled()
        page.get_by_role('button', name='Update preview', exact=True).click()
        expect(page.get_by_text('Enter a JSON object for the extra test fields.', exact=True)).to_be_visible()
        expect(preview).to_be_hidden()

    context.fill('{"note":"current context"}')
    page.get_by_role('button', name='Update preview', exact=True).click()
    expect(preview).to_contain_text('current context')
    assert json.loads(preview.text_content())['event']['kind'] == 'manual'

    def fail_preview(route):
        route.fulfill(status=503, json={'detail': 'Controlled unavailable response'})

    page.route('**/commands/preview', fail_preview)
    page.get_by_label('Preview trigger', exact=True).select_option('like')
    expect(page.get_by_text('Preview is unavailable. Choose Update preview to try again.', exact=True)).to_be_visible()
    expect(preview).to_be_hidden()
    expect(preview).to_have_text('')
    expect(copy).to_be_disabled()
    page.get_by_label('Preview track', exact=True).select_option(str(second))
    expect(page.get_by_text('Preview is unavailable. Choose Update preview to try again.', exact=True)).to_be_visible()
    expect(preview).to_be_hidden()
    expect(preview).to_have_text('')
    expect(copy).to_be_disabled()
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'preview-unavailable.png'), full_page=True)

    page.unroute('**/commands/preview', fail_preview)
    page.get_by_role('button', name='Update preview', exact=True).click()
    expect(preview).to_contain_text('Second Song')
    payload = json.loads(preview.text_content())
    assert payload['event']['kind'] == 'like'
    assert payload['event']['note'] == 'current context'
    expect(copy).to_be_enabled()
    page.evaluate("""() => {
      window.copiedCommandJson = null;
      Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {
        writeText: async value => { window.copiedCommandJson = value; }
      }});
    }""")
    copy.click()
    expect(page.get_by_text('JSON copied.', exact=True)).to_be_visible()
    assert json.loads(page.evaluate('window.copiedCommandJson')) == payload
    assert command_app['app'].state.ctx.custom_commands.history.page()['items'] == []
    assert errors == []


def test_preview_ignores_late_result_after_inputs_change(command_app, page):
    page.goto(command_app['base'] + '/commands')
    workspace = open_workspace(page)
    choose_tracks(page, 'Owned Song', 'Owned Song')
    preview = page.get_by_label('Command JSON preview')
    expect(preview).to_contain_text('Owned Song')
    old_payload = json.loads(preview.text_content())

    # A transport that still completes after cancellation must not revive an old preview.
    page.evaluate("""payload => {
      const original = window.fetch;
      window.fetch = (url, options) => {
        if (url === '/commands/preview' && JSON.parse(options.body).trigger === 'skip') {
          window.oldPreviewSignal = options.signal;
          return new Promise(resolve => { window.finishOldPreview = () => resolve(
            new Response(JSON.stringify(payload), {headers: {'Content-Type': 'application/json'}})); });
        }
        return original(url, options);
      };
    }""", old_payload)
    page.get_by_label('Preview trigger', exact=True).select_option('skip')
    expect(page.get_by_text('Preparing preview…', exact=True)).to_be_visible()
    expect(preview).to_be_hidden()
    expect(preview).to_have_text('')
    expect(page.get_by_role('button', name='Copy JSON')).to_be_disabled()
    page.get_by_text('Extra test fields (optional)', exact=True).click()
    page.get_by_label('Extra event fields (JSON)', exact=True).fill('{"note":"latest"}')
    assert page.evaluate('window.oldPreviewSignal.aborted')
    page.get_by_label('Preview trigger', exact=True).select_option('playlist_changed')
    expect(page.get_by_label('Playlist', exact=True)).to_contain_text('Source mix')
    page.get_by_label('Playlist', exact=True).select_option(str(command_app['source']))
    expect(preview).to_contain_text('Source mix')
    payload = json.loads(preview.text_content())
    assert payload['event']['kind'] == 'playlist_changed'
    assert payload['event']['playlist']['id'] == command_app['source']
    assert payload['event']['note'] == 'latest'
    page.evaluate("""async () => {
      window.finishOldPreview();
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }""")
    assert json.loads(preview.text_content()) == payload
    # Closing the occasional preview also cancels work; reopening gets current data.
    page.get_by_label('Preview trigger', exact=True).select_option('skip')
    expect(page.get_by_text('Preparing preview…', exact=True)).to_be_visible()
    page.keyboard.press('Escape')
    expect(workspace).to_be_hidden()
    assert page.evaluate('window.oldPreviewSignal.aborted')
    page.evaluate('window.finishOldPreview()')
    expect(preview).to_have_text('')
    open_workspace(page)
    page.get_by_label('Preview trigger', exact=True).select_option('manual')
    expect(preview).to_contain_text('Owned Song')


def test_extra_event_fields_stay_optional_and_are_used_only_in_preview(command_app, page, request):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1050})
    worker = command_app['app'].state.ctx.custom_commands
    worker.save({'name': 'Check manual event', 'argv': [sys.executable, '-c', 'print("ran")']})
    page.goto(command_app['base'] + '/commands')
    workspace = open_workspace(page)
    choose_tracks(page, 'Owned Song', 'Owned Song')
    preview = page.get_by_label('Command JSON preview')
    expect(preview).to_contain_text('"kind": "manual"')
    initial = json.loads(preview.text_content())
    expect(page.get_by_label('Extra event fields (JSON)', exact=True)).to_be_hidden()
    page.get_by_text('Extra test fields (optional)', exact=True).click()
    context = page.get_by_label('Extra event fields (JSON)', exact=True)
    expect(context).to_have_value('{}')
    expect(page.locator('.command-context')).to_contain_text('Only you fill this box.')
    expect(page.locator('.command-context')).to_contain_text('They are not saved or used when a command runs.')
    page.get_by_label('Preview trigger', exact=True).select_option('like')
    expect(preview).to_contain_text('"kind": "like"')
    expect(context).to_have_value('{}')
    assert json.loads(preview.text_content())['metadata']['feedback'] == initial['metadata']['feedback']
    assert worker.history.page()['items'] == []
    page.get_by_label('Preview trigger', exact=True).select_option('enriched')
    context.fill('{"provider":"test source","fields":{"genre":"Dub"}}')
    page.get_by_role('button', name='Update preview', exact=True).click()
    expect(preview).to_contain_text('test source')
    payload = json.loads(preview.text_content())
    assert payload['event']['kind'] == 'enriched'
    assert payload['event']['fields'] == {'genre': 'Dub'}
    assert payload['metadata']['genres'] == initial['metadata']['genres']
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'extra-event-fields.png'), full_page=True)
    workspace.get_by_role('button', name='Close', exact=True).click()
    page.goto(f'{command_app["base"]}/playlist/{command_app["source"]}')
    page.get_by_role('button', name='More actions for Owned Song', exact=True).click()
    page.get_by_role('menuitem', name='Run command', exact=True).click()
    dialog = page.get_by_role('dialog', name='Run command', exact=True)
    dialog.get_by_label('Command', exact=True).select_option(label='Check manual event')
    dialog.get_by_role('button', name='Run', exact=True).click()
    expect(dialog).to_be_hidden()
    records = finished(worker, 1)
    assert records[0]['event']['kind'] == 'manual'
    assert 'fields' not in records[0]['event'] and 'provider' not in records[0]['event']
    assert not errors


def test_preview_search_is_inline_and_keeps_chosen_tracks_across_pages(command_app, page, request, action_evidence):
    errors, requests = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('request', lambda request: requests.append(request.url))
    store = command_app['store']
    tracks = [store.tracks.upsert_track(f'picker-{i}', f'Picker song {i:02}', 'Picker artist', 'Album', 200)
              for i in range(21)]
    store.playlists.set_playlist_tracks(command_app['source'], tracks)
    command_app['app'].state.ctx.custom_commands.save(definition())
    page.goto(command_app['base'] + '/commands')
    workspace = open_workspace(page)
    field = workspace.get_by_role('searchbox', name='Search music', exact=True)
    field.fill('Picker song')
    choices = workspace.locator('[aria-label="Matching tracks"] .music-search-entity')
    expect(choices).to_have_count(20)
    page.route('**/api/music/play', lambda route: route.fulfill(json={'status': 'playing'}))
    choices.first.locator('.pl-cover').hover()
    with page.expect_request('**/api/music/play') as play:
        choices.first.get_by_role('button', name='Play Picker song 00', exact=True).click()
    assert play.value.post_data_json == {'kind': 'track', 'id': store.tracks.recording_for_source('picker-0')}
    expect(workspace).to_be_visible()
    first = choices.first.get_by_role('button', name='Select Picker song 00', exact=True)
    first_name = first.get_attribute('aria-label')
    first.click()
    preview = page.get_by_label('Command JSON preview')
    expect(preview).to_be_visible()
    expect(preview).to_contain_text('Picker song 00')
    expect(page.locator('dialog:visible')).to_have_count(1)
    expect(field).to_be_focused()
    field.fill('Picker song')
    expect(choices).to_have_count(20)
    workspace.get_by_role('button', name='Next tracks', exact=True).click()
    expect(choices).to_have_count(1)
    page.screenshot(path=str(Path(request.config.getoption('output')) / 'command-inline-search.png'))
    choices.first.get_by_role('button', name='Select Picker song 20', exact=True).click()
    expect(preview).to_contain_text('Picker song 20')
    expect(page.get_by_label('Preview track', exact=True).locator('option')).to_have_count(2)
    # Repeated selection and reopening preserve the tracks without duplicate options.
    field.fill('Picker song')
    workspace.get_by_role('button', name=first_name, exact=True).click()
    expect(preview).to_contain_text('Picker song 00')
    expect(page.get_by_label('Preview track', exact=True).locator('option')).to_have_count(2)
    workspace.get_by_role('button', name='Close', exact=True).click()
    open_workspace(page)
    choose_tracks(page, 'Picker song 01', 'Picker song 01')
    expect(page.locator('.command-preview-track')).to_contain_text('Picker song 01')
    expect(page.get_by_label('Preview track', exact=True).locator('option')).to_have_count(3)
    page.keyboard.press('Escape')
    assert not any('/search/catalog' in url or '/search/omni' in url for url in requests)
    # The same dialog still opens as normal music search outside the picker.
    page.route('**/search/catalog?*', lambda route: route.fulfill(json={'songs': []}))
    page.route('**/search/catalog/sections?*', lambda route: route.fulfill(json={'artists': [], 'albums': [], 'playlists': []}))
    page.keyboard.press('Control+k')
    normal = page.get_by_role('dialog', name='Search music', exact=True)
    expect(normal.get_by_role('tab', name='My library', exact=True)).to_be_visible()
    expect(normal.get_by_role('button', name='Done', exact=True)).to_be_hidden()
    with page.expect_request('**/search/omni?*'):
        normal.get_by_role('searchbox', name='Search music', exact=True).fill('Picker artist')
    expect(normal.locator('#music-library-results')).to_contain_text('Picker song')
    assert not errors
