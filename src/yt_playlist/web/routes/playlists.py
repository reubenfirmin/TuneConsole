"""Playlists tab: browse every playlist, sort, assign user groups, and run bulk actions."""
import asyncio
from yt_playlist.core.activity import activity_for
from yt_playlist.core.action_errors import ActionInputError
import json
import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from yt_playlist.rec import journeys
from yt_playlist.controllers.youtube.music_search import mirror_song_library_status
from yt_playlist.controllers.youtube.playlist_mutation import PlaylistWriteUnconfirmed
from yt_playlist.controllers.youtube.playlist_writes import PlaylistAddUncertain
from yt_playlist.core.work_budget import WorkClosing
from yt_playlist.util.music_catalog import VIDEO_ID
from yt_playlist.web.playlist_heading import title_context
from yt_playlist.web.context import Ctx


class CollectionSongToggle(BaseModel):
    video_id: str
    saved: bool = True
    title: str = ''
    artist: str = ''
    album: str | None = None
    album_browse_id: str | None = None
    thumbnail: str | None = None
    duration_s: int | None = None
    add_token: str = ''
    remove_token: str = ''


def _ids(form):
    return [int(x) for x in (form.get("ids", "") or "").split(",") if x.strip().isdigit()]


def _selected_tracks(form):
    tracks = []
    for raw in form.getlist("track"):
        try:
            tracks.append(json.loads(raw))
        except (ValueError, TypeError):
            continue
    return tracks


def _refresh():
    # htmx sees this header and does a full page reload, exact parity with the old
    # location.reload(); the list re-renders from the server as it did before.
    return Response(status_code=200, headers={"HX-Refresh": "true"})


def _rejected(code):
    return JSONResponse({"validation": code}, status_code=422, headers={"HX-Reswap": "none"})


def _action_result(jobs, result):
    # Keep the result with the existing job registry so the refreshed URL can display it
    # repeatedly without losing an error or replaying an already completed mutation.
    job = jobs.create(kind="playlist_action_result")
    result["result_id"] = job.id
    job.result, job.outcome, job.done = result, result["status"], True
    return JSONResponse(result, status_code=422 if job.outcome == "failed" else 200,
                        headers={"HX-Redirect": f"/playlists?result={job.id}",
                                 "X-Action-Outcome": job.outcome})


def _copy_result(jobs, result, *, new=True):
    skipped = result.get("skipped", 0)
    status = "partial" if skipped else "complete"
    return _action_result(jobs, {"status": status, "operation": "copy",
        "message": f"Copied {result['added']} track(s) to {result['title']}; {skipped} track(s) skipped.",
        "copy": result, "items": [],
        "guidance": (("Inspect the destination and copy only the missing songs. "
                      "Repeating Copy creates another playlist." if new else
                      "Inspect the destination and retry Copy into for missing songs; songs already present are skipped.")
                     if skipped else "")})


async def _track_row(ctx, request, pid, video_id):
    row = await run_in_threadpool(Ctx.playlist_queries(ctx).row, video_id, pid=pid)
    if row:
        return ctx.templates.TemplateResponse(request, "_partials/track_row.html", row,
            headers={"HX-Trigger": "playlist-metadata-changed"})
    return Response(status_code=204)         # row no longer present, nothing to swap


class PlaylistPages:
    def __init__(self, ctx):
        self.ctx = ctx

    def playlists_page(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, "playlists.html", {
            **Ctx.playlist_queries(self.ctx).listing(request.query_params.get('result', '')),
            "flash": request.query_params.get("flash"),
            "flash_pl": request.query_params.get("flash_pl"),
        })

    def playlist_detail(self, request: Request, pid: int):
        data = Ctx.playlist_queries(self.ctx).detail(pid)
        if data is None:
            raise HTTPException(status_code=404, detail="playlist not found")
        pl, is_generated, build_recipe = data['pl'], data['is_generated'], data.pop('build_recipe')
        recipe = data['recipe']
        return self.ctx.templates.TemplateResponse(request, "playlist.html", {
            **data,
            **title_context(pl.title, is_generated=is_generated, recipe=build_recipe, tracks=data['tracks']),
            "journey_label": journeys.JOURNEY_LABELS.get((recipe or {}).get("journey")) if is_generated else None,
            "journey_desc": journeys.JOURNEY_DESCRIPTIONS.get((recipe or {}).get("journey")) if is_generated else None,
        })

    def playlist_cells(self, pid: int):
        # Lightweight genre/year snapshot so the open playlist page can fill in cells as the background
        # enrichment worker resolves them (polled on the same loop that highlights the now-playing row).
        data = Ctx.playlist_queries(self.ctx).cells(pid)
        if data is None:
            raise HTTPException(status_code=404, detail="playlist not found")
        return JSONResponse(data)

    def playlist_snapshot_report(self, pid: int):
        """Read-only support report scoped to a saved playlist's configured account."""
        try:
            result = Ctx.playlist_queries(self.ctx).snapshot(pid=pid)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if result is None:
            raise HTTPException(404, 'Playlist not found')
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    def liked_music_snapshot_report(self, account_id: int):
        """Inspect an account even when its partial Liked Music read was never cached."""
        try:
            result = Ctx.playlist_queries(self.ctx).snapshot(account=account_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    def playlist_feedback_facets(self, request: Request, pid: int):
        data = Ctx.playlist_queries(self.ctx).feedback(pid)
        if data is None:
            raise HTTPException(status_code=404, detail="generated playlist not found")
        return self.ctx.templates.TemplateResponse(request, "_partials/feedback_facets.html", data)

    def playlist_share(self, pid: int):
        """Download the playlist as a plain .txt (one song URL per line) for easy sharing."""
        pl, tracks = Ctx.playlist_queries(self.ctx).share(pid)
        if pl is None:
            raise HTTPException(status_code=404, detail="playlist not found")
        lines = [f"https://music.youtube.com/watch?v={t['video_id']}"
                 for t in tracks if t.get("video_id")]
        # ascii-safe filename for the legacy param, plus RFC 5987 filename* for the real title
        safe = re.sub(r'[\\/:*?"<>|]', "_", pl.title).strip() or "playlist"
        ascii_name = safe.encode("ascii", "ignore").decode() or "playlist"
        return PlainTextResponse("\n".join(lines) + ("\n" if lines else ""), headers={
            "Content-Disposition": f'attachment; filename="{ascii_name}.txt"; '
                                   f"filename*=UTF-8''{quote(safe)}.txt",
        })

    def playlist_alternates(self, request: Request, pid: int, video_id: str):
        """Search YouTube for alternate versions of a track; render the results list for the modal."""
        ctx_data = {"results": [], "source_video_id": video_id}
        try:
            ctx_data["results"] = self.ctx.ops().find_alternates(pid, video_id)
        except ActionInputError as e:
            return JSONResponse({'validation': e.code}, status_code=422)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("alternate search failed for %s in playlist %s", video_id, pid)
            return Response(status_code=503)
        return self.ctx.templates.TemplateResponse(request, "_partials/alternates_results.html", ctx_data,
                                          headers={'X-Alternate-Results': 'true'})

    def playlist_alternate_duration(self, pid: int, video_id: str):
        try:
            duration = self.ctx.ops().alternate_duration(pid, video_id)
        except ActionInputError as exc:
            return JSONResponse({'validation': exc.code}, status_code=422)
        except Exception:
            self.ctx.logger.exception("alternate duration unavailable for %s in playlist %s", video_id, pid)
            return Response(status_code=503)
        return JSONResponse({'video_id': video_id, 'duration': duration},
                            headers={'Cache-Control': 'no-store'})

    def track_alternates(self, request: Request, video_id: str, title: str = '', artist: str = ''):
        return self._render_track_alternates(request, video_id=video_id, title=title, artist=artist)

    def recording_alternates(self, request: Request, recording_id: int, title: str = '', artist: str = ''):
        return self._render_track_alternates(request, recording_id=recording_id, title=title, artist=artist)

    def _render_track_alternates(self, request: Request, *, video_id=None, recording_id=None, title='', artist=''):
        ctx_data = {'results': [], 'source_video_id': video_id or '', 'seed': {'title': title, 'artist': artist},
                    'collection_mode': True, 'alt_error': ''}
        try:
            seed, results = self.ctx.ops().find_track_alternates(
                video_id=video_id, recording_id=recording_id, title=title, artist=artist)
            ctx_data['seed'] = seed
            ctx_data['source_video_id'] = seed.get('video_id') or ''
            ctx_data['results'] = results
        except ActionInputError as exc:
            messages = {
                'account_disconnected': 'Connect YouTube Music to search for alternate versions.',
                'song_required': 'Song details are unavailable for this track.',
            }
            ctx_data['alt_error'] = messages.get(exc.code, 'Search not completed. Try again.')
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("track alternate search failed for video=%s recording=%s", video_id, recording_id)
            ctx_data['alt_error'] = 'Search not completed. Try again.'
        return self.ctx.templates.TemplateResponse(request, "_partials/alternates_modal.html", ctx_data,
                                                   headers={'X-Alternate-Results': 'true'})

    def track_alternate_duration(self, video_id: str):
        try:
            duration = self.ctx.ops().track_alternate_duration(video_id)
        except ActionInputError as exc:
            return JSONResponse({'validation': exc.code}, status_code=422)
        except Exception:
            self.ctx.logger.exception("track alternate duration unavailable for %s", video_id)
            return Response(status_code=503)
        return JSONResponse({'video_id': video_id, 'duration': duration},
                            headers={'Cache-Control': 'no-store'})

    async def track_collection(self, selection: CollectionSongToggle):
        store = self.ctx.store
        if not VIDEO_ID.fullmatch(selection.video_id):
            raise HTTPException(422)
        if getattr(store, 'activity_paused', False):
            raise HTTPException(503)

        def persist():
            video_id = selection.video_id
            if selection.saved:
                title = (selection.title or '').strip()
                artist = (selection.artist or '').strip()
                album = (selection.album or '').strip() or None
                album_browse = (selection.album_browse_id or '').strip() or None
                thumb = (selection.thumbnail or '').strip() or None
                duration_s = selection.duration_s if (type(selection.duration_s) is int and selection.duration_s > 0) else None
                if not title:
                    rec_id = store.tracks.recording_for_source(video_id)
                    detail = store.tracks.recording_detail(rec_id) if rec_id is not None else None
                    if detail is not None:
                        title = (detail.get('title') or '').strip()
                        artist = artist or (detail.get('artist') or '').strip()
                        album = album or (detail.get('album') or '').strip() or None
                        album_browse = album_browse or detail.get('album_browse_id')
                        thumb = thumb or detail.get('thumbnail')
                        duration_s = duration_s or detail.get('duration_s')
                if not title:
                    raise ValueError('Song title is required')
                store.tracks.upsert_track(
                    video_id=video_id,
                    title=title,
                    artist=artist,
                    album=album,
                    album_browse_id=album_browse,
                    thumbnail=thumb,
                    duration_s=duration_s,
                    available=True,
                    library=True,
                    created_at=self.ctx.now_fn(),
                )
            else:
                store.tracks.remove_song_library_membership(video_id)
            return store.tracks.song_library_membership(video_id)

        try:
            membership = await activity_for(self.ctx).to_thread(persist)
        except ValueError as exc:
            raise HTTPException(422) from exc

        owned = bool(membership['owned'])
        retained = bool(membership['retained'])
        token = selection.add_token if selection.saved else (selection.remove_token if not owned else '')
        if token:
            def _mirror():
                try:
                    mirror_song_library_status(store, self.ctx.clients(), token)
                except Exception:  # noqa: BLE001
                    self.ctx.logger.debug('Async YouTube library mirror unavailable for %s', selection.video_id, exc_info=True)

            try:
                activity_for(self.ctx).start_worker(_mirror, name='collection song mirror', parallel=True)
            except (WorkClosing, RuntimeError):
                pass

        return {
            'video_id': selection.video_id,
            'state': 'saved' if owned else 'removed',
            'owned': owned,
            'can_remove': owned and not retained,
        }


class PlaylistEdits:
    def __init__(self, ctx):
        self.ctx = ctx

    async def playlist_add_tracks(self, pid: int, request: Request):
        # each selected alternate posts as a "track" field carrying its full track JSON; the optional
        # after_video_id anchors the insert just below that existing track (else they append at the end)
        form = await request.form()
        tracks = _selected_tracks(form)
        if not tracks:
            return _rejected('playlist_tracks_required')
        after_video_id = form.get("after_video_id") or None
        from_suggestion = form.get("suggestion") == "1" and len(tracks) == 1 and not after_video_id
        options = {'allow_version_conflict': True} if not from_suggestion and form.get('allow_version_conflict') == '1' else {}
        try:
            # Adding a related song can acquire missing provider metadata.
            # Keep acquisition on a reader and publish only short saved edits
            # on the frontend writer, then deliver the queue asynchronously.
            future = activity_for(self.ctx).start_worker(self.ctx.library_actions().add_tracks,
                args=(pid, tracks, after_video_id), kwargs={'suggestion': from_suggestion, **options},
                name='add playlist tracks')
            outcome = await asyncio.shield(asyncio.wrap_future(future))
        except (PlaylistWriteUnconfirmed, PlaylistAddUncertain):
            self.ctx.logger.exception("add-tracks unconfirmed for playlist %s", pid)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        except ActionInputError as e:
            if e.code == 'version_conflict':
                target = {'alternates': '#alternate-version-confirmation',
                          'similar': '#similar-version-confirmation'}.get(form.get('confirmation_target'))
                return self.ctx.templates.TemplateResponse(request, '_partials/add_version_conflict.html', {
                    'pid': pid, 'tracks': tracks, 'after_video_id': after_video_id, 'message': str(e),
                }, headers={'HX-Retarget': target, 'HX-Reswap': 'innerHTML',
                            'X-Playlist-Version-Conflict': '1'} if target else None)
            if e.code == 'version_destination_changed':
                return self.ctx.templates.TemplateResponse(request, '_partials/add_version_conflict.html', {
                    'pid': pid, 'message': str(e), 'suggestion': True,
                }, headers={'X-Playlist-Version-Conflict': '1'})
            return _rejected(e.code)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("add-tracks failed for playlist %s", pid)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        if from_suggestion:
            details, added = outcome['details'], outcome['added']
            if added is not None:
                row = await run_in_threadpool(Ctx.playlist_queries(self.ctx).row, added['video_id'], pid=pid)
                return self.ctx.templates.TemplateResponse(request, "_partials/suggestion_added.html", row)
        return _refresh()                             # reload so the new tracks drop into the table

    async def playlist_retry_placement(self, pid: int, request: Request):
        try:
            await activity_for(self.ctx).to_thread(self.ctx.library_actions().mutate, 'retry_track_placement', pid)
        except ActionInputError as e:
            return _rejected(e.code)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("retrying track placement failed for playlist %s", pid)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        return _refresh()

    def playlist_enrich(self, pid: int):
        """Kick off the enrichment waterfall: every enabled provider, in configured order, over this
        playlist's not-yet-complete tracks. Logs each provider response and records disagreements."""
        try:
            job = self.ctx.enrichment_commands().start(playlist_id=pid)
        except LookupError:
            raise HTTPException(status_code=404, detail="playlist not found") from None
        return JSONResponse({"job_id": job.id})

    def playlist_conflicts(self, request: Request, pid: int):
        """The conflict-resolver modal: unresolved provider disagreements for this playlist's tracks."""
        return self.ctx.templates.TemplateResponse(request, "_partials/conflicts_modal.html", {
            "resolve_url": f"/playlist/{pid}/conflicts/resolve",
            **self.ctx.enrichment_commands().conflicts(playlist_id=pid)})

    async def playlist_resolve_conflicts(self, request: Request, pid: int):
        """Apply the user's picks. Each `<track_id>:<field>` form key carries the chosen value;
        it overwrites the canonical column and marks that conflict resolved."""
        form = await request.form()
        await activity_for(self.ctx).to_thread(self.ctx.enrichment_commands().resolve_many, list(form.multi_items()))
        conflicts = await run_in_threadpool(self.ctx.enrichment_commands().conflicts, playlist_id=pid)
        return self.ctx.templates.TemplateResponse(request, "_partials/conflicts_modal.html", {
            "resolve_url": f"/playlist/{pid}/conflicts/resolve",
            **conflicts})

    async def playlist_enrich_events(self, request: Request, job_id: int):
        from yt_playlist.web.job_events import enrichment_progress, stream_job
        job = self.ctx.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Enrichment job is missing or expired.")

        # Events are invalidations, including replay after reconnect. Render the complete row
        # from current state at delivery, so old events cannot undo later edits or user choices.
        if job.album_browse is not None:
            row_tmpl = self.ctx.templates.env.get_template("_partials/album_track_row.html")
        else:
            row_tmpl = self.ctx.templates.env.get_template("_partials/track_row.html")

        async def _with_row(ev):
            from yt_playlist.core.db_context import read_in_isolated_view

            vid = ev.get("video_id")
            progress = enrichment_progress(ev)
            if ev.get("type") == "done":
                if job.album_browse:
                    outstanding = await run_in_threadpool(
                        read_in_isolated_view, self.ctx.store,
                        lambda: self.ctx.enrichment_commands().conflicts(album_browse=job.album_browse)['count_left'])
                    return {**progress, 'outstanding_conflicts': outstanding}
                if job.playlist_id is not None:
                    outstanding = await run_in_threadpool(
                        read_in_isolated_view, self.ctx.store,
                        self.ctx.store.enrichment_reports.conflict_count_for_playlist, job.playlist_id)
                    return {**progress, 'outstanding_conflicts': outstanding}
                return progress
            if ev.get("type") != "track":
                return progress
            if job.album_browse:
                row = await run_in_threadpool(
                    read_in_isolated_view, self.ctx.store,
                    Ctx.album_commands(self.ctx).row, job.album_browse, entry_id=ev.get('track_id'), video=vid)
            else:
                row = await run_in_threadpool(
                    read_in_isolated_view, self.ctx.store,
                    Ctx.playlist_queries(self.ctx).row, vid, pid=job.playlist_id)
            if row:
                return {**progress, 'recording_id': row['t'].get('recording_id'),
                        'genre': row['t']['genre'], 'year': row['t']['year'],
                        'row_html': row_tmpl.render(**row)}
            return progress  # removed tracks stay removed

        return StreamingResponse(stream_job(job, request, transform=_with_row,
                                 terminal=lambda: {"type": "end", "error": bool(job.error)}),
                                 media_type="text/event-stream")

    async def playlist_rename(self, pid: int, request: Request):
        title = ((await request.form()).get("title") or "").strip()
        if not title:
            return _rejected('playlist_name_required')
        try:
            await activity_for(self.ctx).to_thread(self.ctx.library_actions().mutate, 'rename', pid, title)
        except PlaylistWriteUnconfirmed:
            self.ctx.logger.exception("rename unconfirmed for playlist %s", pid)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        except ActionInputError as e:
            return _rejected(e.code)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("rename of playlist %s failed", pid)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        heading = await run_in_threadpool(Ctx.playlist_queries(self.ctx).heading, pid)
        return self.ctx.templates.TemplateResponse(request, "_partials/playlist_head.html",
            {"pl": heading['pl'], **title_context(heading['pl'].title,
                is_generated=heading['is_generated'], recipe=heading['recipe'], tracks=heading['tracks'])})

    async def _edit_track_field(self, request, pid, vid, field, value=None, *, reset=False):
        if not vid:
            return _rejected('track_required')
        try:
            await activity_for(self.ctx).to_thread(self.ctx.library_actions().edit_field, vid, field, value, reset=reset)
        except ActionInputError as exc:
            return _rejected(exc.code)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("track %s update failed for %s in playlist %s", field, vid, pid)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        return await _track_row(self.ctx, request, pid, vid)

    async def _edit_track_form(self, pid: int, request: Request, field: str):
        form = await request.form()
        return await self._edit_track_field(request, pid, (form.get("video_id") or "").strip(),
                                       field, (form.get(field) or "").strip())

    async def playlist_set_track_genre(self, pid: int, request: Request):
        return await self._edit_track_form(pid, request, 'genre')

    async def playlist_set_track_year(self, pid: int, request: Request):
        return await self._edit_track_form(pid, request, 'year')

    async def playlist_set_track_title(self, pid: int, request: Request):
        return await self._edit_track_form(pid, request, 'title')

    async def playlist_set_track_artist(self, pid: int, request: Request):
        return await self._edit_track_form(pid, request, 'artist')

    async def playlist_reset_track_field(self, pid: int, request: Request):
        form = await request.form()
        field = (form.get("field") or "").strip()
        if field not in ("title", "artist"):
            return _rejected('track_field_invalid')
        return await self._edit_track_field(request, pid, (form.get("video_id") or "").strip(),
                                       field, reset=True)

    async def playlist_remove_track(self, pid: int, request: Request):
        form = await request.form()
        vid = (form.get("video_id") or "").strip()
        occurrence = form.get('occurrence_id')
        if occurrence and not str(occurrence).isdigit():
            raise HTTPException(422, 'Invalid playlist entry')
        if not vid and not occurrence:
            return _rejected('track_required')
        try:
            options = {'occurrence': int(occurrence)} if occurrence else {}
            await activity_for(self.ctx).to_thread(self.ctx.library_actions().mutate, 'remove_track', pid, vid, **options)
        except PlaylistWriteUnconfirmed:
            self.ctx.logger.exception("remove-track unconfirmed for playlist %s", pid)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        except ActionInputError as e:
            return _rejected(e.code)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("remove-track failed for playlist %s", pid)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        return HTMLResponse("")                       # htmx swaps empty -> the row is removed

    async def playlist_reorder(self, pid: int, request: Request):
        form = await request.form()
        vid = (form.get("video_id") or "").strip()
        before = (form.get("before_video_id") or "").strip()
        occurrence, before_occurrence = form.get('occurrence_id'), form.get('before_occurrence_id')
        if any(value and not str(value).isdigit() for value in (occurrence, before_occurrence)):
            raise HTTPException(422, 'Invalid playlist entry')
        if not vid and not occurrence:
            return _rejected('track_required')
        try:
            options = {'occurrence': int(occurrence), 'before_occurrence': int(before_occurrence) if before_occurrence else None} if occurrence else {}
            await activity_for(self.ctx).to_thread(self.ctx.library_actions().mutate, 'reorder_track', pid, vid, before, **options)
        except Exception:  # noqa: BLE001  (the DOM already moved; reload to resync the true order)
            self.ctx.logger.exception("reorder failed for playlist %s", pid)
            return _refresh()
        return Response(status_code=204)              # success: order persisted, nothing to swap

    def playlist_promote(self, pid: int):
        """Promote a Generated playlist into the library: move it out of the quarantine group so it
        counts as a real playlist and starts shaping the taste model (graduation by user intent).

        The quarantine marker lives in the playlist's YouTube description (executor), because that is
        the only thing your machines share - so promoting rewrites it there too. Without that, this
        machine releases the playlist and every other one keeps quarantining it, and even this one
        re-quarantines it on the next sync (clearing a group deletes the row, leaving no local trace
        of the decision). Best-effort: if the write fails, the local promotion still stands."""
        self.ctx.library_actions().promote(pid)
        return _refresh()


class PlaylistBulkActions:
    def __init__(self, ctx):
        self.ctx = ctx

    async def playlists_group(self, request: Request):
        form = await request.form()
        name = form.get("name", "")
        await activity_for(self.ctx).to_thread(self.ctx.library_actions().group, _ids(form), name)
        return _refresh()

    async def playlists_copy(self, request: Request):
        form = await request.form()
        ids = _ids(form)
        name = form.get("name", "")
        try:
            result = await activity_for(self.ctx).to_thread(self.ctx.library_actions().copy, ids, name)
        except PlaylistAddUncertain as exc:
            self.ctx.logger.warning("copy of %s has unconfirmed additions", ids, exc_info=True)
            created = self.ctx.library_actions().unconfirmed(exc)
            return _action_result(self.ctx.jobs, {"status": "partial", "operation": "copy",
                "message": f"Copied {len(exc.confirmed)} song(s); {len(exc.uncertain)} addition(s) not confirmed.",
                "items": [], "source_ids": ids, "copy_name": name,
                "copy": {"new_ytm": exc.playlist_id, "title": created.title if created else "Partial copy",
                         "added": len(exc.confirmed), "skipped": len(exc.skipped),
                         "uncertain": len(exc.uncertain)},
                "guidance": "The partial copy is saved and the source playlists were kept. "
                            "Review the destination and Action Log before recovering. "
                            "Repeating Copy creates another playlist."})
        except Exception:
            self.ctx.logger.exception("copy of %s failed", ids)
            titles = self.ctx.library_actions().titles(ids)
            return _action_result(self.ctx.jobs, {"status": "failed", "operation": "copy",
                "message": "Copy not confirmed.", "source_ids": ids, "copy_name": name,
                "items": [{"id": pid,
                    "title": titles[pid],
                    "status": "failed", "detail": "Copy not confirmed."} for pid in ids],
                "guidance": "Check YouTube for a newly created playlist before retrying; the response may have been lost."})
        return _copy_result(self.ctx.jobs, result)

    async def playlists_copy_into(self, request: Request):
        form = await request.form()
        ids = _ids(form)
        try:
            target = int(form.get("target") or 0)
        except ValueError:
            target = 0
        if not ids or not target:
            return _rejected('playlist_destination_required')
        try:
            result = await activity_for(self.ctx).to_thread(self.ctx.library_actions().copy_into, ids, target)
        except (PlaylistWriteUnconfirmed, PlaylistAddUncertain):
            self.ctx.logger.exception("copy-into %s -> %s unconfirmed", ids, target)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        except ActionInputError as e:
            return _rejected(e.code)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("copy-into %s -> %s failed", ids, target)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        return _copy_result(self.ctx.jobs, {**result, "new_ytm": result.get("target_ytm")}, new=False)

    async def playlists_delete(self, request: Request):
        form = await request.form()
        try:
            queued = await activity_for(self.ctx).to_thread(self.ctx.library_actions().delete, _ids(form))
        except Exception:
            self.ctx.logger.exception('local playlist deletion failed')
            return Response(status_code=503, headers={'HX-Reswap': 'none'})
        if queued:
            self.ctx.wake_deletions()
        if self.ctx.rec_worker is not None:
            try:
                self.ctx.rec_worker.trigger_cleanup_refresh()
            except Exception:
                self.ctx.logger.debug('playlist refresh was not scheduled', exc_info=True)
        return _refresh()


def build(ctx) -> APIRouter:
    router = APIRouter()
    pages = PlaylistPages(ctx)
    edits = PlaylistEdits(ctx)
    bulk = PlaylistBulkActions(ctx)
    router.get("/playlists")(pages.playlists_page)
    router.get("/playlist/{pid}")(pages.playlist_detail)
    router.get("/playlist/{pid}/cells")(pages.playlist_cells)
    router.get("/playlist/{pid}/snapshot-report")(pages.playlist_snapshot_report)
    router.get("/liked-music/{account_id}/snapshot-report")(pages.liked_music_snapshot_report)
    router.get("/playlist/{pid}/feedback-facets")(pages.playlist_feedback_facets)
    router.get("/playlist/{pid}/share.txt")(pages.playlist_share)
    router.get("/playlist/{pid}/alternates")(pages.playlist_alternates)
    router.get("/playlist/{pid}/alternates/duration")(pages.playlist_alternate_duration)
    router.get("/track/recording/{recording_id}/alternates")(pages.recording_alternates)
    router.get("/track/alternates/duration")(pages.track_alternate_duration)
    router.get("/track/{video_id}/alternates")(pages.track_alternates)
    router.post("/track/collection")(pages.track_collection)
    router.post("/playlist/{pid}/add-tracks")(edits.playlist_add_tracks)
    router.post("/playlist/{pid}/retry-placement")(edits.playlist_retry_placement)
    router.post("/playlist/{pid}/enrich")(edits.playlist_enrich)
    router.get("/playlist/{pid}/conflicts")(edits.playlist_conflicts)
    router.post("/playlist/{pid}/conflicts/resolve")(edits.playlist_resolve_conflicts)
    router.get("/playlist/enrich/events/{job_id}")(edits.playlist_enrich_events)
    router.post("/playlist/{pid}/rename")(edits.playlist_rename)
    router.post("/playlist/{pid}/track-genre")(edits.playlist_set_track_genre)
    router.post("/playlist/{pid}/track-year")(edits.playlist_set_track_year)
    router.post("/playlist/{pid}/track-title")(edits.playlist_set_track_title)
    router.post("/playlist/{pid}/track-artist")(edits.playlist_set_track_artist)
    router.post("/playlist/{pid}/track-reset")(edits.playlist_reset_track_field)
    router.post("/playlist/{pid}/remove-track")(edits.playlist_remove_track)
    router.post("/playlist/{pid}/reorder")(edits.playlist_reorder)
    router.post("/playlist/{pid}/promote")(edits.playlist_promote)
    router.post("/playlists/group")(bulk.playlists_group)
    router.post("/playlists/copy")(bulk.playlists_copy)
    router.post("/playlists/copy-into")(bulk.playlists_copy_into)
    router.post("/playlists/delete")(bulk.playlists_delete)
    return router
