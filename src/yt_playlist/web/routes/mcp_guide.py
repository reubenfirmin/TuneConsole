"""In-app setup guide for the included local MCP companion."""
import os
from pathlib import Path
import sys

from fastapi import APIRouter, Request


def client_setup(app_url):
    if os.environ.get('YT_PLAYLIST_CONTAINER') == '1':
        def container_config(engine):
            return {'mcpServers': {'tuneconsole': {
                'command': engine,
                'args': ['exec', '-i', 'tuneconsole', 'yt-playlist-mcp',
                         '--url', 'http://127.0.0.1:8765'],
            }}}
        return {'kind': 'container', 'config': container_config('docker'),
                'alternate_config': container_config('podman')}
    if os.environ.get('FLATPAK_ID') == 'com.tuneconsole.TuneConsole':
        return {'kind': 'flatpak', 'config': {'mcpServers': {'tuneconsole': {
            'command': 'flatpak',
            'args': ['run', '--command=yt-playlist-mcp', 'com.tuneconsole.TuneConsole',
                     '--url', app_url],
        }}}}
    if sys.platform == 'darwin' and getattr(sys, 'frozen', False):
        return {'kind': 'macos', 'config': {'mcpServers': {'tuneconsole': {
            'command': str(Path(sys.executable).with_name('yt-playlist-mcp')),
            'args': ['--url', app_url],
        }}}}
    return {'kind': 'source', 'config': {'mcpServers': {'tuneconsole': {
        'command': sys.executable,
        'args': ['-m', 'yt_playlist.mcp_server', '--url', app_url],
    }}}}


def build(ctx):
    router = APIRouter()

    @router.get('/mcp')
    def page(request: Request):
        app_url = f'http://127.0.0.1:{request.url.port or 8765}'
        setup = client_setup(app_url)
        return ctx.templates.TemplateResponse(request, 'mcp_guide.html',
                                              {'app_url': app_url, **setup})

    return router
