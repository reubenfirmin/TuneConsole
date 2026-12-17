import hmac
import json
from urllib.parse import quote, urlsplit, urlunsplit

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.controllers.merge_drafts import ordered as _ordered, liked_id as _liked_id, normalize_params as _normalize_params
from yt_playlist.controllers.youtube.playlist_mutation import PlaylistWriteUnconfirmed
from yt_playlist.rec.actions import refresh_cleanup


def _refresh():
    # htmx does a full page reload; dependent sections (overlaps that referenced a
    # deleted copy) recompute, exactly as the old location.reload() did.
    return HTMLResponse("", headers={"HX-Refresh": "true"})


def _ids(raw):
    return [int(x) for x in raw.split(",") if x.strip().lstrip("-").isdigit()]


class MergeHandlers:
    """Route handlers for the N-way merge editor and duplicate cleanup controls."""

    def __init__(self, ctx):
        self.ctx = ctx

    def _outcome(self, request, control, error):
        return self.ctx.templates.TemplateResponse(
            request, "_partials/action_outcome.html", {"control": control, "message": str(error)},
            status_code=422, headers={"HX-Reswap": "none"})

    def _members_tracks(self, ids):
        return self.ctx.merge_drafts().members_tracks(ids)

    def _draft(self, ids, members, *, return_to=None):
        # Opening the editor stays read-only whenever a matching draft already exists;
        # creating or updating return_to still goes through the coordinator.
        drafts = self.ctx.merge_drafts()
        existing = drafts.get_draft(ids, return_to=return_to)
        if existing is not None:
            return existing
        return self.ctx.work.command(drafts.draft, ids, members, return_to=return_to)

    def _view(self, request, ids, members, tracks, draft):
        draft_params = _normalize_params(json.loads(draft.params_json), tracks)
        draft_params["excluded"] = set(draft_params["excluded"])
        ordered_rows = _ordered(tracks, draft_params)
        included_by_group = {}
        for t in ordered_rows:
            grp = t.get("alt_group")
            if grp and t["tid"] not in draft_params["excluded"]:
                included_by_group[grp] = included_by_group.get(grp, 0) + 1
        rows = []
        for idx, t in enumerate(ordered_rows):
            grp = t.get("alt_group")
            included = t["tid"] not in draft_params["excluded"]
            prev_grp = ordered_rows[idx - 1].get("alt_group") if idx > 0 else None
            next_grp = ordered_rows[idx + 1].get("alt_group") if idx + 1 < len(ordered_rows) else None
            rows.append({
                **t,
                "included": included,
                "picked": draft_params["pick"].get(t["tid"]),
                "present_count": sum(t["present"]),
                "alt_first": bool(grp) and prev_grp != grp,
                "alt_last": bool(grp) and next_grp != grp,
                "alt_sole_included": bool(grp) and included and included_by_group.get(grp, 0) == 1,
            })
        return_label = {"/cleanup": "Back to cleanup", "/playlists": "Back to playlists",
                        "/": "Back to dashboard"}.get(urlsplit(draft_params["return_to"]).path, "Back")
        return {"request": request, "members": members, "rows": rows, "liked_id": _liked_id(members),
                "return_label": return_label,
                "count": sum(1 for t in tracks if t["tid"] not in draft_params["excluded"]),
                "total": len(tracks), "draft": draft_params, "ids_csv": ",".join(str(i) for i in ids)}

    def merge_editor(self, request: Request):
        # N-way track-level merge editor for a set of playlists (?ids=1,2,3).
        ids = _ids(request.query_params.get("ids", ""))
        ret = request.query_params.get("return", "/cleanup")
        if not (ret.startswith("/") and not ret.startswith("//")):
            ret = "/cleanup"
        mt = self._members_tracks(ids)
        if mt is None:
            return RedirectResponse(ret, status_code=303)
        members, tracks = mt
        draft = self._draft(ids, members, return_to=ret)
        view = self._view(request, ids, members, tracks, draft)
        job = self.ctx.jobs.latest('merge_update', ids)
        view['merge_job_url'] = f'/merge/update?job_id={job.id}' if job and not job.done else ''
        return self.ctx.templates.TemplateResponse(request, "editor.html", view)

    async def merge_update(self, request: Request):
        # Admit the entire edit without waiting for the coordinator's writer.
        ids = _ids(request.query_params.get("ids", ""))
        form = await request.form()
        job = self.ctx.jobs.create(kind='merge_update')
        job.parameters = ids

        def completed(future):
            try:
                job.result = future.result()
            except Exception:  # noqa: BLE001
                self.ctx.logger.exception('Merge draft update failed: job=%s', job.id)
                job.outcome = 'failed'
            else:
                job.outcome = 'complete'
            finally:
                job.done = True

        try:
            future = self.ctx.work.submit(self.ctx.merge_drafts().change, ids,
                                          form.get('field', ''), form.get('value', ''))
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception('Merge draft update admission failed: job=%s', job.id)
            job.outcome, job.done = 'failed', True
            return Response(status_code=503)
        future.add_done_callback(completed)
        status_url = f'/merge/update?job_id={job.id}'
        return JSONResponse({'job_id': job.id, 'status_url': status_url}, status_code=202,
                            headers={'Location': status_url, 'Cache-Control': 'no-store'})

    async def merge_update_status(self, request: Request, job_id: int | None = None):
        # Polls read only the job registry, even while the database writer is busy.
        job = (self.ctx.jobs.get(job_id) if job_id is not None else
               self.ctx.jobs.latest('merge_update', _ids(request.query_params.get('ids', ''))))
        headers = {'Cache-Control': 'no-store'}
        if job is None or job.kind != 'merge_update':
            return Response(status_code=404, headers=headers)
        if not job.done:
            return JSONResponse({'status': 'pending'}, status_code=202, headers=headers)
        if job.outcome != 'complete':
            return JSONResponse({'status': 'failed'}, headers=headers)
        if job.result is None:
            return JSONResponse({'status': 'gone', 'redirect': '/cleanup'}, headers=headers)
        members, tracks, draft = job.result
        return self.ctx.templates.TemplateResponse(request, "_partials/merge_body.html",
            self._view(request, job.parameters, members, tracks, draft), headers=headers)

    def merge_apply(self, request: Request):
        # Apply the N-way editor: set the kept playlist(s) to the draft's included tracks, in order.
        ids = _ids(request.query_params.get("ids", ""))
        try:
            s, draft_params = self.ctx.work.command(self.ctx.merge_drafts().apply, ids)
        except PlaylistWriteUnconfirmed:
            self.ctx.logger.exception("merge/apply unconfirmed")
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        except ActionInputError as exc:
            return self._outcome(request, 'merge-outcome', exc)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("merge/apply failed")
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        if s is None:
            return Response(status_code=200, headers={"HX-Redirect": draft_params["return_to"]})
        parts = []
        if s["added"]:
            parts.append(f"{s['added']} added")
        if s["removed"]:
            parts.append(f"{s['removed']} removed")
        if s.get("skipped"):
            parts.append(f"{s['skipped']} skipped (unavailable)")
        if s["deleted"]:
            parts.append("deleted " + ", ".join(f"“{t}”" for t in s["deleted"]))
        detail = (", " + ", ".join(parts)) if parts else ""
        msg = f"Merged into “{s['kept_title']}”{detail}."
        ret = urlsplit(draft_params["return_to"])
        flash_pl = f"&flash_pl={quote(s['kept_ytm'])}" if s.get("kept_ytm") else ""
        query = (ret.query + "&" if ret.query else "") + f"flash={quote(msg)}{flash_pl}"
        url = urlunsplit((ret.scheme, ret.netloc, ret.path, query, ret.fragment))
        return Response(status_code=200, headers={"HX-Redirect": url})

    def dupe_keep_one(self, request: Request, keep: int = Form(...),
                      copies: str = Form(...), choice: str = Form(...)):
        if not hmac.compare_digest(choice.encode(), self.ctx.cleanup_choice(copies).encode()):
            return _refresh()
        try:
            _deleted, errors = self.ctx.work.command(self.ctx.ops().keep_one, keep, json.loads(copies))
        except ActionInputError as exc:
            return self._outcome(request, f'keep-outcome-{keep}', exc)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("keep-one %s failed", keep)
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        if errors:
            self.ctx.logger.warning("keep-one %s incomplete: %s", keep, errors)
            if all(isinstance(error, ActionInputError) for error in errors):
                return self._outcome(request, f'keep-outcome-{keep}', errors[0])
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        return _refresh()

    def delete_empty(self, request: Request, playlist: int = Form(...)):
        try:
            self.ctx.work.command(self.ctx.ops().delete_empty, playlist)
        except ActionInputError as exc:
            return self._outcome(request, f'empty-outcome-{playlist}', exc)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("delete-empty failed")
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        # no page reload on this path, so keep the home card's cached pending-cleanup icons honest
        self.ctx.work.command(refresh_cleanup, self.ctx.store, self.ctx.now_fn())
        return HTMLResponse("")   # htmx fades + removes the row

    def forget_empty(self, request: Request, playlist: int = Form(...)):
        try:
            self.ctx.work.command(self.ctx.ops().forget_empty, playlist)
        except ActionInputError as exc:
            return self._outcome(request, f'empty-outcome-{playlist}', exc)
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("forget-empty failed")
            return Response(status_code=503, headers={"HX-Reswap": "none"})
        self.ctx.work.command(refresh_cleanup, self.ctx.store, self.ctx.now_fn())
        return HTMLResponse("")


def build(ctx) -> APIRouter:
    router = APIRouter()
    handlers = MergeHandlers(ctx)
    router.get("/merge")(handlers.merge_editor)
    router.post("/merge/update")(handlers.merge_update)
    router.get('/merge/update')(handlers.merge_update_status)
    router.post("/merge/apply")(handlers.merge_apply)
    router.post("/dupe/keep-one")(handlers.dupe_keep_one)
    router.post("/playlist/delete-empty")(handlers.delete_empty)
    router.post("/playlist/forget-empty")(handlers.forget_empty)
    return router
