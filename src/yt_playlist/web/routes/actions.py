"""Action log (`/actions`) and undo."""
import json
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from yt_playlist.core import action_policy
from yt_playlist.util.action_kinds import (
    ADD_TRACKS, APPLY_MERGE, COPY_INTO, COPY_PLAYLIST, DELETE_EMPTY, DELETE_PLAYLIST,
    MOVE_IDENTITY, PLAN, REMOVE_TRACK, REMOVE_LOCAL_PLAYLIST, RENAME_PLAYLIST, SAVE_CATALOG_ENTITY, SAVE_SONG, UNDO, is_undoable)
from yt_playlist.library.executor import deserialize_plan
from yt_playlist.library.undo_conflicts import UNDO_NOTICES
from yt_playlist.controllers.youtube.playlist_deletion import queue_retry_playlist_delete


def _when(ts):
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


class ActionHandlers:
    """Route handlers for the action log and undo workflow."""

    def __init__(self, ctx):
        self.ctx = ctx

    def _undo_desc(self, original, playlists):
        if original is None or original.kind == UNDO:
            return 'Undid a playlist change'
        try:
            params = json.loads(original.params_json or '{}')
        except (ValueError, TypeError):
            params = {}
        if original.kind in (DELETE_PLAYLIST, DELETE_EMPTY):
            return f"Restored playlist “{params['title']}”" if params.get('title') else 'Restored a playlist'
        if original.kind == COPY_PLAYLIST:
            return f"Undid playlist copy to “{params['title']}”" if params.get('title') else 'Undid a playlist copy'
        return 'Undid the change: ' + self._action_desc(original, playlists)

    def _action_desc(self, action, playlists, originals=None, *, params=None):
        # Human summary of what an action touched, surviving pruned playlists (fall back to ytm id).
        if params is None:
            params = {}
            try:
                params = json.loads(action.params_json or "{}")
            except (ValueError, TypeError):
                pass
        missing = params.get("missing_required")
        contents_notice = (f"The kept playlist is missing {missing} required track(s). The source was kept."
                           if type(missing) is int and missing > 0 else None)
        if action.kind == UNDO:
            return self._undo_desc((originals or {}).get(params.get('undid')), playlists)
        if action.kind == APPLY_MERGE:
            kept = params.get("kept")
            deleted = params.get("deleted") or []
            members = params.get("members") or []
            if params.get("partial"):
                desc = f"partial merge into “{kept}”"
                if deleted:
                    desc += ", deleted " + ", ".join(f"“{t}”" for t in deleted)
                if contents_notice:
                    desc += ". " + contents_notice
                elif params.get("error"):
                    desc += ". Some changes are unconfirmed; review the saved progress."
                return desc
            if deleted:
                return f"merged into “{kept}”, deleted " + ", ".join(f"“{t}”" for t in deleted)
            if members:
                return "merged " + ", ".join(f"“{m}”" for m in members) + " (kept all)"
            return f"merge edit on “{kept}”" if kept else "merge edit (updated both)"
        if action.kind == MOVE_IDENTITY:
            if action.status == "delete_pending":
                return f"copy of “{params.get('title')}”; source deletion unconfirmed"
            if action.status == "delete_failed":
                return f"copy of “{params.get('title')}”; source deletion failed"
            if params.get("partial"):
                return f"partial copy of “{params.get('title')}”; source kept"
            if params.get("delete_error"):
                if contents_notice:
                    return f"copy of “{params.get('title')}”; " + contents_notice
                return f"copy of “{params.get('title')}”; source kept; deletion unconfirmed"
            if params.get("skipped") or params.get("unresolved"):
                return f"partial copy of “{params.get('title')}”; source kept"
            verb = "moved" if params.get("deleted") else "copied"
            return f"{verb} “{params.get('title')}” to another identity"
        if action.kind == DELETE_EMPTY:
            return f"delete empty playlist “{params.get('title')}”"
        if action.kind == REMOVE_LOCAL_PLAYLIST:
            return f"removed empty “{params.get('title')}” from TuneConsole; YouTube unchanged"
        if action.kind == DELETE_PLAYLIST:
            return f"delete playlist “{params.get('title')}”"
        if action.kind == COPY_PLAYLIST:
            return f"copied “{params.get('source')}” to “{params.get('title')}”"
        if action.kind == COPY_INTO:
            n = params.get("added", 0)
            return f"copied {n} song{'' if n == 1 else 's'} from “{params.get('source')}” into “{params.get('target')}”"
        if action.kind == ADD_TRACKS:
            n = params.get("added", 0)
            return f"added {n} track{'' if n == 1 else 's'} to “{params.get('playlist')}”"
        if action.kind == SAVE_SONG:
            title = (params.get('song') or {}).get('title', '')
            return f"add “{title}” to the song library" if params.get('saved', True) else f"remove “{title}” from the song library"
        if action.kind == SAVE_CATALOG_ENTITY:
            return f"add {params.get('kind')} “{params.get('title', params.get('browse_id', ''))}” to the library"
        if action.kind == REMOVE_TRACK:
            return f"removed a track from “{params.get('playlist')}”"
        if action.kind == RENAME_PLAYLIST:
            return f"renamed “{params.get('from')}” to “{params.get('to')}”"
        if action.kind != PLAN:
            return action.kind
        try:
            pe = deserialize_plan(action)
        except (ValueError, KeyError, TypeError):
            return action.kind
        src = playlists.get(pe.plan.source_playlist_id)
        tgt = playlists.get(pe.plan.target_playlist_id)
        src_name = params.get("source_title") or (src.title if src else None) or pe.source_provider_playlist_id
        tgt_name = params.get("target_title") or (tgt.title if tgt else None) or "target"
        if pe.mode == "delete":
            return f"delete “{src_name}” ({pe.source_provider_playlist_id})"
        if pe.mode == "move":
            return f"move “{src_name}” into “{tgt_name}”, delete source"
        return f"merge “{src_name}” into “{tgt_name}”"

    def actions(self, request: Request, page: int = Query(1, ge=1)):
        rows = []
        per_page = 50
        captured, total, playlists, originals = self.ctx.action_queries().listing_page(page=page, per_page=per_page)
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        now = self.ctx.now_fn()
        for a in captured:
            try:
                undo = json.loads(a.undo_json or "{}")
                recovery = undo.get("recovery", {})
            except (ValueError, TypeError, AttributeError):
                undo, recovery = {}, {}
            try:
                params = json.loads(a.params_json or '{}')
                if not isinstance(params, dict):
                    params = {}
            except (ValueError, TypeError, AttributeError):
                params = {}
            retry_action = params.get('retry_action_id')
            missing_snapshot = ((undo.get("new_ytm") and undo.get("post") is None)
                                or any(e.get("post") is None for e in undo.get("restored", [])))
            additions = [undo["addition"]] if undo.get("addition") else [
                e["addition"] for e in undo.get("restored", []) if e.get("addition")]
            steps = recovery.get("steps", [])
            notice = None
            if request.query_params.get('action') == str(a.id):
                notice = {
                    'undo': 'Undo was not confirmed. Review this change before trying again.',
                    'recheck': 'Deletion is not confirmed. The backup is saved.',
                }.get(request.query_params.get('notice'))
            recovery_notice = None
            if recovery.get('error'):
                recovery_notice = UNDO_NOTICES.get(recovery.get('reason'),
                    'Undo incomplete. Progress is saved; resume this Undo to continue.')
            deletions = undo.get("deletions", [])
            rows.append({"a": a, "desc": self._action_desc(a, playlists, originals, params=params),
                         "undoable": (is_undoable(a.kind) and not retry_action
                                      and not action_policy.undo_expired(a, now)
                                      and (a.kind != DELETE_PLAYLIST or
                                           bool(undo.get('backup')) or
                                           bool(deletions) and all(entry.get('backup') for entry in deletions))),
                         "when": _when(a.created_at), "recovery_notice": recovery_notice,
                         "notice": notice if not recovery_notice else None,
                         "deletions": deletions,
                         "deletion_queued": any(e.get('phase') == 'prepared' for e in deletions),
                         "deletion_retried": retry_action,
                         "deletion_retryable": (a.kind == DELETE_PLAYLIST and a.status == 'delete_failed'
                             and not retry_action
                             and any(e.get('phase') == 'failed' and e.get('confirmed_present') is True
                                     for e in deletions)),
                         "missing_snapshot": missing_snapshot, "copy_ytm": undo.get("new_ytm"),
                         "uncertain": sum(len(e.get("uncertain", [])) for e in additions),
                         "unattempted": sum(len(e.get("unattempted", [])) for e in additions),
                         "recovery_progress": f"{sum(s.get('phase') == 'complete' for s in steps)}/{len(steps)}",
                         "recovered": [s["created_id"] for s in steps if s.get("created_id")]})
        first = (page - 1) * per_page + 1 if rows else 0
        last = first + len(rows) - 1 if rows else 0
        return self.ctx.templates.TemplateResponse(request, "actions.html", {
            "rows": rows, "flash": request.query_params.get("flash"),
            "page": page, "pages": pages, "total": total, "first": first, "last": last})

    def deletion_snapshot_report(self, action_id: int, entry_index: int):
        """Inspect saved intent even when sync has removed its local playlist row."""
        try:
            report = self.ctx.ops().deletion_snapshot_report(action_id, entry_index)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        if report is None:
            raise HTTPException(404, "Saved deletion not found")
        return JSONResponse(report, headers={"Cache-Control": "no-store"})

    def recheck_deletion(self, action_id: int):
        try:
            action = self.ctx.ops().recheck_deletion(action_id)
        except Exception:
            self.ctx.logger.exception("deletion recheck %s failed", action_id)
            return RedirectResponse(f"/actions?action={action_id}&notice=recheck", status_code=303)
        message = ("Deletion confirmed; the backup is ready for Undo." if action.status == "executed"
                   else "The playlist still exists. No deletion was retried; the backup is saved.")
        return RedirectResponse(f"/actions?flash={quote(message)}", status_code=303)

    def retry_deletion(self, action_id: int):
        action = self.ctx.store.actions.get_action(action_id)
        if action is None or action.kind != DELETE_PLAYLIST or action.status != 'delete_failed':
            raise HTTPException(404, 'Deletion retry unavailable')
        try:
            entries = json.loads(action.undo_json)['deletions']
        except (ValueError, KeyError, TypeError):
            raise HTTPException(404, 'Deletion retry unavailable') from None
        if len(entries) != 1 or entries[0].get('confirmed_present') is not True:
            raise HTTPException(404, 'Deletion retry unavailable')
        if json.loads(action.params_json).get('retry_action_id'):
            raise HTTPException(404, 'Deletion retry unavailable')

        try:
            queue_retry_playlist_delete(self.ctx.store, action_id, self.ctx.now_fn())
        except ValueError:
            raise HTTPException(409, 'Deletion retry unavailable') from None
        self.ctx.wake_deletions()
        return RedirectResponse('/', status_code=303)

    def undo(self, action_id: int):
        act, playlists = self.ctx.action_queries().action(action_id)
        if act is None:
            raise HTTPException(404, "Action not found")
        desc = self._undo_desc(act, playlists)
        try:
            self.ctx.ops().undo(action_id)   # reverts + best-effort targeted refresh of the target
        except Exception:  # noqa: BLE001
            self.ctx.logger.exception("undo %s failed", action_id)
            return RedirectResponse(f"/actions?action={action_id}&notice=undo", status_code=303)
        return RedirectResponse(f"/actions?flash={quote(desc)}",
                                status_code=303)


def build(ctx) -> APIRouter:
    router = APIRouter()
    handlers = ActionHandlers(ctx)
    router.get("/actions")(handlers.actions)
    router.get("/actions/{action_id}/deletions/{entry_index}/snapshot-report")(handlers.deletion_snapshot_report)
    router.post("/actions/{action_id}/recheck-deletion")(handlers.recheck_deletion)
    router.post('/actions/{action_id}/retry-deletion')(handlers.retry_deletion)
    router.post("/undo/{action_id}")(handlers.undo)
    return router
