#!/usr/bin/env python3
"""Check that a packaged MCP command speaks stdio and reaches the running app."""
import json
import select
import subprocess
import sys


def check(command):
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, bufsize=1)
    try:
        def exchange(message):
            process.stdin.write(json.dumps(message) + '\n')
            process.stdin.flush()
            readable, _, _ = select.select([process.stdout], [], [], 15)
            if not readable:
                raise AssertionError('MCP companion did not respond within 15 seconds')
            line = process.stdout.readline()
            if not line:
                raise AssertionError('MCP companion closed stdout before responding')
            return json.loads(line)

        initialized = exchange({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                                'params': {'protocolVersion': '2025-11-25', 'capabilities': {},
                                           'clientInfo': {'name': 'packaged-smoke', 'version': '1'}}})
        assert initialized['result']['serverInfo']['name'] == 'TuneConsole', initialized
        process.stdin.write(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) + '\n')
        process.stdin.flush()
        listed = exchange({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        names = {tool['name'] for tool in listed['result']['tools']}
        assert {'music_capabilities', 'search_music', 'get_track_metadata',
                'play_music', 'create_playlist', 'append_to_playlist', 'start_radio'} <= names, listed
        result = exchange({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                           'params': {'name': 'music_capabilities', 'arguments': {}}})
        assert 'bpm' in result['result']['structuredContent']['metrics'], result
        process.stdin.close()
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if process.returncode:
            print(process.stderr.read(), file=sys.stderr)


if __name__ == '__main__':
    check(sys.argv[1:])
