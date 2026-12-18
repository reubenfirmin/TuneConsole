"""Restored Clusters canvases keep the graph and dispatch playback by recording."""
import pytest
from playwright.sync_api import expect

from tests.test_clusters_route import mark_cluster_video_unavailable, seed_cluster_discoveries


DATA = "Alpine.$data(document.querySelector('.cluster-page'))"


@pytest.mark.parametrize('use_alternate', [True, False], ids=['alternate', 'unavailable'])
def test_restored_canvas_refreshes_playback_without_changing_graph(live_app, store, page, use_alternate):
    seed_cluster_discoveries(store)
    recording = store.tracks.track_detail('first-video')['recording_id']
    page.set_viewport_size({'width': 1600, 'height': 1050})
    page.goto(f'{live_app}/clusters')
    page.get_by_role('textbox', name='Add artists, playlists, or songs to the central cluster').fill('Seed')
    page.locator('.cluster-suggest li:has(.cs-kind.song)').filter(has_text='Seed').first.click()
    page.wait_for_function(f"{DATA}.nodes.some(node => node.recordingId === {recording})")
    page.get_by_title('DJ Journey: how the mix is ordered').click()
    page.locator('.cj-item:has([data-flow="shuffle"])').click()
    graph = f"{DATA}.nodes.map(node => [node.id, node.parentId, node.key, node.state])"
    before = page.evaluate(graph)
    node_id = page.evaluate(f"{DATA}.nodes.find(node => node.recordingId === {recording}).id")
    page.wait_for_function(f"!{DATA}._autofit && {DATA}._fg.zoom() <= 1.21")
    page.evaluate(f'{DATA}._flushState()')
    mark_cluster_video_unavailable(store, use_alternate)

    with page.expect_response('**/clusters/recordings') as lookup:
        page.reload()
    assert lookup.value.status == 200
    page.wait_for_function(f"{DATA}.nodes.length && !{DATA}._recordingLookup && !{DATA}._pendingView")
    assert page.evaluate(f'{DATA}.nodeById({node_id}).recordingId') == (recording if use_alternate else None)
    assert page.evaluate(f"{DATA}.nodes.every(node => !('vid' in node || 'localId' in node))")
    assert page.evaluate(graph) == before
    assert page.evaluate(f'{DATA}.journey') == 'shuffle'
    point = page.evaluate(f"""() => {{
        const app = {DATA}, node = app.nodeById({node_id});
        const point = app._fg.graph2ScreenCoords(node.x, node.y);
        const canvas = document.querySelector('.cluster-graph canvas').getBoundingClientRect();
        return {{x: point.x + canvas.left, y: point.y + canvas.top}};
    }}""")
    page.mouse.move(point['x'], point['y'])
    page.wait_for_function(f'{DATA}.hovered === {node_id}')
    button = page.locator('.cn-btn.play[title="Play"]')
    if use_alternate:
        page.evaluate('''() => {
            window.clusterPlayed = [];
            window.playbackController.play = (entries, index) => {
                window.clusterPlayed.push({entries, index});
                window.playbackController.state = () => ({entry: entries[index], starting: true});
            };
        }''')
        thumbnail = page.locator(f'.cluster-thumbnail[data-node-id="{node_id}"]')
        expect(thumbnail).to_be_visible()
        # This canvas artwork is already on screen. Move the pointer directly;
        # locator.hover() starts a browser scroll that displaces it afterwards.
        bounds = thumbnail.bounding_box()
        page.mouse.move(bounds['x'] + bounds['width'] / 2, bounds['y'] + bounds['height'] / 2)
        play = thumbnail.locator('button.pl-play')
        expect(play).to_have_css('opacity', '1')
        bounds = thumbnail.bounding_box()
        assert abs(bounds['width'] / bounds['height'] - 1) < 0.02
        for index, control in enumerate([play, button]):
            with page.expect_response('**/api/music/play') as playback:
                control.click()
            assert playback.value.request.post_data_json == {'kind': 'track', 'id': recording}
            assert playback.value.json()['status'] == 'dispatched'
            assert page.evaluate(f'window.clusterPlayed[{index}].entries[0].videoId') == 'alternate-video'
        assert page.evaluate(graph) == before
        assert page.evaluate(f'{DATA}.nodeById({node_id}).recordingId') == recording
    else:
        expect(button).to_be_hidden()
        expect(page.locator(f'.cluster-thumbnail[data-node-id="{node_id}"] .pl-play')).to_have_count(0)
