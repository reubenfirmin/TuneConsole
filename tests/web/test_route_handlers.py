"""Exercise request handling without constructing a router or running an app."""
import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from starlette.datastructures import FormData, UploadFile

from yt_playlist.web.routes.bridge import BridgeSocket
from yt_playlist.web.routes.playlists import _selected_tracks
from yt_playlist.web.routes.setup import _read_upload
from yt_playlist.web.routes.taste_views import profile_context


def test_bulk_selection_keeps_repeated_tracks_in_submission_order():
    form = FormData([('track', value) for value in (
        '{"id":2}', 'broken', '{"id":1}', '{"id":2}')])
    assert _selected_tracks(form) == [{'id': 2}, {'id': 1}, {'id': 2}]


def test_setup_upload_reads_only_one_byte_beyond_limit():
    upload = UploadFile(BytesIO(b'abc'))
    assert asyncio.run(_read_upload(upload, 3)) == b'abc'
    oversized = UploadFile(BytesIO(b'abcde'))
    assert asyncio.run(_read_upload(oversized, 3)) is None
    assert oversized.file.tell() == 4


def test_taste_profiles_keep_current_settings_and_sort_names_case_insensitively():
    profiles = Mock()
    profiles.current.return_value = {'volume': 2}
    profiles.profiles.return_value = {1: {'name': 'B'}, 2: {'name': 'a'}}
    context = profile_context(profiles)
    assert context['current_parameters'] == {'volume': 2}
    assert context['profiles'] == [{'name': 'a'}, {'name': 'B'}]


def test_bridge_launch_belongs_to_the_socket_that_sent_it():
    ctx = SimpleNamespace(bridge=Mock())
    first = BridgeSocket(AsyncMock(), ctx, Mock())
    replacement = BridgeSocket(AsyncMock(), ctx, Mock())
    frame = {'type': 'navigate', 'radioLaunchId': 'launch', 'url': '/watch?v=a&list=b'}
    asyncio.run(first.send(frame))
    assert first.messages.radio_launch[:3] == ('launch', 'a', 'b')
    assert replacement.messages.radio_launch is None
    replacement.messages.handle({'id': 'bad'})
    ctx.bridge.resolve.assert_not_called()
    replacement.messages.handle({'id': '42', 'status': '200', 'body': 'ok', 'timeZone': 'UTC'})
    ctx.bridge.resolve.assert_called_once_with(
        42, 200, 'ok', source_timezone='UTC', response_headers=None)
