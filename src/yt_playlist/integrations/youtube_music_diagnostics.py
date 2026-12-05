"""Bounded authentication and alert diagnostics shared by provider readers."""
from itertools import islice


def response_shape(response):
    """Report fixed schema names and list lengths, never titles, IDs, tokens, or credentials."""
    known = {"singleColumnBrowseResultsRenderer", "twoColumnBrowseResultsRenderer", "tabRenderer",
             "sectionListRenderer", "itemSectionRenderer", "gridRenderer", "gridContinuation",
             "messageRenderer", "musicShelfRenderer", "musicTwoRowItemRenderer",
             "musicResponsiveListItemRenderer", "continuationItemRenderer", "signInEndpoint",
             "musicLibraryEmptyStateRenderer", "createPlaylistRenderer", "createPlaylistEndpoint",
             "continuationContents", "error"}
    known.update({'musicPlaylistShelfRenderer', 'onResponseReceivedActions',
                  'appendContinuationItemsAction', 'musicPlaylistShelfContinuation',
                  'musicNotifierShelfRenderer', 'musicHistoryEmptyStateRenderer',
                  'playlistVideoListRenderer', 'playlistVideoRenderer', 'emptyState',
                  'emptyStateRenderer', 'musicPlaylistEmptyStateRenderer',
                  'browseEndpoint', 'navigateAction', 'alertRenderer',
                  'alertWithButtonRenderer', 'errorScreen', 'playlistHeaderRenderer',
                  'playlistSidebarRenderer', 'playlistSidebarPrimaryInfoRenderer',
                  'richGridRenderer', 'richItemRenderer', 'lockupViewModel'})
    found, pending, visited = set(), [(response, 0)], 0
    while pending and visited < 256:
        value, depth = pending.pop()
        visited += 1
        if depth > 12:
            continue
        if isinstance(value, dict):
            # Visit earlier response fields first: a large sidebar/topbar must
            # not consume the budget before the actual contents are inspected.
            for key, child in reversed(list(islice(value.items(), 32))):
                if key in known:
                    found.add(key)
                if key == 'musicTwoRowItemRenderer' and isinstance(child, dict):
                    for field in ('title', 'subtitle', 'navigationEndpoint', 'menu', 'thumbnailRenderer'):
                        item = child.get(field)
                        kind = ('missing' if field not in child else 'null' if item is None else
                                'object' if isinstance(item, dict) else 'other')
                        found.add(f'{key}.{field}={kind}')
                if key == 'musicPlaylistShelfRenderer' and isinstance(child, dict):
                    fields = {'contents', 'continuations', 'trackingParams', 'playlistId',
                              'collapsedItemCount', 'contentsMultiSelectable', 'messageRenderer'}
                    found.add(f'{key}.other_fields[{min(len(child.keys() - fields), 1000)}]')
                    for field in ('contents', 'continuations', 'messageRenderer', 'emptyState'):
                        item = child.get(field)
                        kind = ('missing' if field not in child else 'null' if item is None else
                                f'list[{min(len(item), 1000)}]' if isinstance(item, list) else
                                'object' if isinstance(item, dict) else 'other')
                        found.add(f'{key}.{field}={kind}')
                if key in ("gridRenderer", "gridContinuation") and isinstance(child, dict):
                    fields = {"items", "continuations", "trackingParams", "itemSize"}
                    found.add(f"{key}.other_fields[{min(len(child.keys() - fields), 1000)}]")
                    for field in ("items", "continuations", "trackingParams", "itemSize"):
                        item = child.get(field)
                        kind = ("missing" if field not in child else "null" if item is None else
                                "list" if isinstance(item, list) else "object" if isinstance(item, dict) else
                                "empty-string" if item == "" else
                                "string" if isinstance(item, str) else "other")
                        found.add(f"{key}.{field}={kind}")
                if key in ("items", "contents", "tabs", "continuations") and isinstance(child, list):
                    found.add(f"{key}[{min(len(child), 1000)}{'+' if len(child) > 1000 else ''}]")
                pending.append((child, depth + 1))
        elif isinstance(value, list):
            pending.extend((child, depth + 1) for child in reversed(value[:8]))
    return ",".join(sorted(found)) or type(response).__name__


def notice_diagnostics(response):
    """Identify known provider notices without publishing text or treating notices as absence."""
    context = response.get('responseContext')
    context = context.get('mainAppWebResponseContext') if isinstance(context, dict) else None
    logged_out = context.get('loggedOut') if isinstance(context, dict) else None
    result = {'authentication': ('signed_out' if logged_out is True else
                                 'signed_in' if logged_out is False else 'unreported')}
    alerts = response.get('alerts')
    if not isinstance(alerts, list):
        return result
    notices = []
    messages = {
        'this playlist does not exist': 'reported_missing',
        'the playlist does not exist': 'reported_missing',
        'this playlist is private': 'reported_private',
        'this playlist is unavailable': 'reported_unavailable',
        "this playlist isn't available": 'reported_unavailable',
    }
    for alert in alerts[:4]:
        renderer = next((name for name in ('alertRenderer', 'alertWithButtonRenderer')
                         if isinstance(alert, dict) and isinstance(alert.get(name), dict)), None)
        if renderer is None:
            notices.append({'renderer': 'unknown'})
            continue
        alert = alert[renderer]
        text = alert.get('text')
        message = text.get('simpleText') if isinstance(text, dict) else None
        if isinstance(text, dict) and message is None:
            runs = text.get('runs')
            if isinstance(runs, list) and len(runs) <= 8 and all(
                    isinstance(run, dict) and isinstance(run.get('text'), str)
                    and len(run['text']) <= 128 for run in runs):
                message = ''.join(run['text'] for run in runs)
        meaning = messages.get(message.strip().lower().rstrip('.')) if isinstance(message, str) and len(message) <= 128 else None
        severity = alert.get('type')
        notices.append({'renderer': renderer, 'type': severity if severity in ('ERROR', 'INFO', 'WARNING') else 'unknown',
                        'message_class': meaning or 'unclassified'})
    result['alert_sample'] = notices
    return result
