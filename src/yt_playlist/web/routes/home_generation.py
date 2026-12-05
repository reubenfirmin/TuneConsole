"""Materialize Home mixes and navigate the connected player after confirmation."""
import json
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.activity import activity_for
from yt_playlist.library import playlist_generated
from yt_playlist.web.context import request_form
from yt_playlist.core.music_api_contract import PlayMusic
from yt_playlist.library.music_api_composition import music_api


def build(ctx):
    router = APIRouter()
    templates = ctx.templates

    @router.post('/home/generate/reconcile')
    def reconcile_generated(form=Depends(request_form)):
        """Look up the local save receipt after a lost browser response."""
        if launch_id := form.get('launch_id'):
            receipt = ctx.jobs.latest('mix_save_receipt', launch_id)
            if receipt and receipt.result.get('pending'):
                saved = receipt.result
                playlist = ctx.store.playlists.get_playlist(saved['_pid'])
                try:
                    clients = ctx.clients()
                    client = clients.get(playlist.account_id) if playlist else None
                    if client is not None:
                        ctx.store.playlists.reconcile_mirror(saved['_pid'], {playlist.account_id: client})
                        plan = ctx.store.playlists.playback_plan(saved['_pid'])
                        if plan['kind'] == 'provider' and plan.get('first_video_id'):
                            saved['playback_url'] = 'https://music.youtube.com/watch?' + urlencode(
                                {'v': plan['first_video_id'], 'list': plan['provider_id']})
                            saved['pending'] = False
                except Exception:
                    ctx.logger.warning('Mix Tape mirror readback pending for playlist %s',
                                       saved['_pid'], exc_info=True)
            return JSONResponse({key: value for key, value in receipt.result.items() if key != '_pid'}
                                if receipt else None)
        return JSONResponse(None)

    @router.post("/home/generate")
    def home_generate(request: Request, form=Depends(request_form)):
        """Save the surviving mix rows and hand off to the appropriate player."""
        commands = ctx.generated_playlists()
        intent = commands.admit()
        name = (form.get("name") or "").strip()
        try:
            tracks = json.loads(form.get("tracks") or "[]")
        except (ValueError, TypeError):
            tracks = []
        if not isinstance(tracks, list):
            tracks = []
        try:
            recipe = json.loads(form.get("recipe") or "null")
        except (ValueError, TypeError):
            recipe = None
        result = {"name": name, "launch_id": form.get('launch_id') or ''}
        mix_card = request.headers.get('HX-Request') == 'true' and form.get('mix_card') == '1'
        redirect_response = request.headers.get('HX-Request') == 'true' and form.get('artist_start') != '1'
        if getattr(ctx.store, 'activity_paused', False):
            # A save cannot start from a read-only library: a remote playlist
            # would have no durable local owner. Keep the offered mix in place.
            ctx.logger.info('Mix Tape save deferred during storage maintenance')
            if mix_card:
                return JSONResponse({'rejected': True},
                                    headers={'HX-Reswap': 'none', 'X-Mix-Rejected': '1'})
            return Response(headers={'HX-Reswap': 'none'})
        if not tracks:
            result["error"] = "Keep at least one track to create a playlist."
        else:
            try:
                res = activity_for(ctx).wrap('create generated playlist', commands.home,
                    name, tracks, recipe, intent=intent, navigate=redirect_response and not mix_card)()
                result.update(ytm=res.get("new_ytm"), pid=res["pid"], added=res["added"])
                result['destination_url'] = res['playlist_url']
                result['mirror_pending'] = res.get('mirror_pending', False)
                if res.get('new_ytm') and res.get('first_video_id'):
                    result['playback_url'] = 'https://music.youtube.com/watch?' + urlencode(
                        {'v': res['first_video_id'], 'list': res['new_ytm']})
                elif res.get('pid') and not result['mirror_pending']:
                    result['playback_queue'] = music_api(ctx).queue(PlayMusic(kind='playlist', id=res['pid']))
                if form.get('first_sounds') == '1' and res.get('added'):
                    try:
                        ctx.first_sounds.begin(res)
                    except Exception:
                        ctx.logger.exception('could not retain First sounds continuation')
                if res['status'] == 'rejected':
                    result['error'] = 'No songs were added to this playlist.'
            except playlist_generated.TrackLengthLimitError as exc:
                result.update(error=str(exc), track_length_limited=True)
            except ActionInputError as exc:
                result['error'] = str(exc)
            except Exception:  # noqa: BLE001 - surface a friendly card, log the detail
                ctx.logger.exception("generate playlist %r failed", name)
                result.update(save_uncertain=True, error="We couldn’t confirm that your mix was saved.",
                              selected_tracks=[track for track in tracks if isinstance(track, dict)]
                              if isinstance(tracks, list) else [])
        if mix_card:
            if result['launch_id']:
                saved = None
                if not result.get('error') and (result.get('pid') or result.get('ytm')):
                    saved = {'added': result['added'], 'playlist_url': result['destination_url'],
                             'playback_url': result.get('playback_url'), 'entries': result.get('playback_queue'),
                             'pending': result['mirror_pending'], '_pid': result['pid']}
                if saved:
                    receipt = ctx.jobs.create(kind='mix_save_receipt')
                    receipt.parameters = result['launch_id']
                    receipt.result, receipt.done = saved, True
            if result.get('mirror_pending'):
                return JSONResponse({'pending': True, 'playlist_url': result['destination_url'],
                                     'added': result['added']},
                                    headers={'HX-Reswap': 'none', 'X-Mix-Pending': '1'})
            if not result.get('error') and (result.get('playback_queue') or result.get('playback_url')):
                return JSONResponse({'entries': result.get('playback_queue'), 'playback_url': result.get('playback_url'),
                                     'playlist_url': result['destination_url'],
                                     'added': result['added']},
                                    headers={'HX-Reswap': 'none', 'X-Mix-Playback': '1'})
            # A Mix Tape offer never becomes a separate result/playback screen.
            return JSONResponse({'rejected': True},
                                headers={'HX-Reswap': 'none', 'X-Mix-Rejected': '1'})
        if redirect_response and result.get('playback_url') and not result.get('error'):
            # The server launches the confirmed mirror before this redirect.
            # Script responses instead let the common browser player launch once;
            # local/incomplete mirrors need that player to preserve the full order.
            return Response(headers={
                'HX-Redirect': result['destination_url'],
                'HX-Trigger': json.dumps({'generated-playlist-saved': {
                    'launch_id': result['launch_id'], 'playlist': result.get('ytm')}}),
            })
        template = ('_partials/artist_playback.html' if form.get('artist_start') == '1'
                    else '_partials/generated_result.html')
        return templates.TemplateResponse(request, template, result)

    return router

