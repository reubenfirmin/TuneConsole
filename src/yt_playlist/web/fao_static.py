"""StaticFiles admission/conditional requests with managed original-byte delivery."""
import gzip
from hashlib import sha256
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.staticfiles import NotModifiedResponse, StaticFiles

from yt_playlist.core import fao
from .fao_response import response

APP_SHELL_SCRIPTS = (
    'detail-links', 'vendor/htmx.min', 'theme', 'read-recovery',
    'playback-status', 'playback-sources', 'playback-storage', 'playback-radio',
    'playback-controller', 'queue-slot-delivery', 'radio-queue', 'playlist-queue',
    'music-client-player', 'setup-status',
    'playback-controls', 'playback-curves', 'album-player', 'album-library', 'app',
    'music-search', 'app-navigation', 'rating-actions', 'player-card', 'album-listening',
    'onboarding-playback', 'song-actions', 'command-run', 'visualization-tooltips',
    'app-update',
)
_LISTENING_ANCHOR = APP_SHELL_SCRIPTS.index('app-navigation') + 1
_UPDATE_ANCHOR = APP_SHELL_SCRIPTS.index('app-update')
HOME_SHELL_SCRIPTS = (
    *APP_SHELL_SCRIPTS[:_LISTENING_ANCHOR],
    'listening-choices',
    *APP_SHELL_SCRIPTS[_LISTENING_ANCHOR:_UPDATE_ANCHOR],
    'table-controls', 'track-detail', 'track-tables', 'playlist-generation', 'home',
    *APP_SHELL_SCRIPTS[_UPDATE_ANCHOR:],
)
STATIC_BUNDLES = {
    'app-shell.js': (APP_SHELL_SCRIPTS, '.js', b'\n;\n', 'text/javascript'),
    'home-shell.js': (HOME_SHELL_SCRIPTS, '.js', b'\n;\n', 'text/javascript'),
}


def _cache_control(scope):
    query = scope.get('query_string') or b''
    if b'v=' in query:
        return 'public, max-age=31536000, immutable'
    return 'no-cache'


def _accepts_gzip(scope):
    return scope.get('method') == 'GET' and 'gzip' in Headers(scope=scope).get('accept-encoding', '').lower()


def _encoded_response(content, gz_content, etag, media_type, scope):
    gzip_body = _accepts_gzip(scope)
    headers = {
        'etag': f'{etag[:-1]}-gzip"' if gzip_body else etag,
        'cache-control': _cache_control(scope),
        'vary': 'Accept-Encoding',
        'content-length': str(len(gz_content if gzip_body else content)),
    }
    if gzip_body:
        headers['content-encoding'] = 'gzip'
        body = gz_content
    else:
        body = content if scope['method'] == 'GET' else b''
    return Response(body, media_type=media_type, headers=headers)


class ManagedStaticFiles(StaticFiles):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._bundles = {}
        self._stylesheet = None

    def bundle_response(self, path, scope):
        content, gz_content, etag = self.bundle(path)
        result = _encoded_response(content, gz_content, etag, STATIC_BUNDLES[path][3], scope)
        return NotModifiedResponse(result.headers) if self.is_not_modified(result.headers, Headers(scope=scope)) else result

    def bundle(self, path):
        names, extension, separator, _ = STATIC_BUNDLES[path]
        paths = [Path(self.directory) / (name + extension) for name in names]
        identities = tuple((stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                           for stat in (path.stat() for path in paths))
        cached = self._bundles.get(path)
        if cached is None or cached[0] != identities:
            content = separator.join(fao.read_asset(path).bytes for path in paths)
            gz_content = gzip.compress(content, compresslevel=6)
            cached = self._bundles[path] = identities, content, gz_content, f'"{sha256(content).hexdigest()}"'
        return cached[1:]

    async def get_response(self, path, scope):
        if path in STATIC_BUNDLES and scope['method'] in ('GET', 'HEAD'):
            return await run_in_threadpool(self.bundle_response, path, scope)
        return await super().get_response(path, scope)

    def file_response(self, full_path, stat_result, scope, status_code=200):
        if Path(full_path).name == 'app-styles.css':
            identity = (stat_result.st_ino, stat_result.st_size, stat_result.st_mtime_ns, stat_result.st_ctime_ns)
            cached = self._stylesheet
            if cached is None or cached[0] != identity:
                content = fao.read_asset(full_path).bytes
                gz_content = gzip.compress(content, compresslevel=6)
                cached = self._stylesheet = identity, content, gz_content, f'"{sha256(content).hexdigest()}"'
            _, content, gz_content, etag = cached
            result = _encoded_response(content, gz_content, etag, 'text/css', scope)
        else:
            result = response(fao.read_asset(full_path), headers={'cache-control': _cache_control(scope)})
        result.status_code = status_code
        if self.is_not_modified(result.headers, Headers(scope=scope)):
            return NotModifiedResponse(result.headers)
        return result
