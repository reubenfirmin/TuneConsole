"""Setup wizard: identities, provider configuration, and local import connections."""
import logging
from datetime import datetime

from yt_playlist.core.activity import activity_for
from yt_playlist.controllers.account_configuration import AccountConfiguration, IdentityMissing, LastIdentity
from yt_playlist.providers.enrichment_configuration import EnrichmentConfiguration
from yt_playlist.controllers.description_configuration import DescriptionConfiguration
from yt_playlist.controllers.identity_checks import IdentityChecks
from urllib.parse import quote
from html import escape

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from yt_playlist.library.takeout import TakeoutFormatError, _ZIP_MEMBER_CAP as TAKEOUT_UPLOAD_CAP
from yt_playlist.library.spotify_data import (
    SpotifyDataFormatError,
    _TOTAL_CAP as SPOTIFY_DATA_UPLOAD_CAP,
    resolve_import_identity as resolve_spotify_identity,
    validate_export as validate_spotify_export,
)
from yt_playlist.library.spotify_library import SpotifyLibraryFormatError
from yt_playlist.controllers.spotify_library_parse import _TOTAL_CAP as SPOTIFY_LIBRARY_UPLOAD_CAP
from yt_playlist.composition.spotify_transfer_composition import commands as transfer_commands
from yt_playlist.controllers.spotify_transfer import TransferRejected
from yt_playlist.providers import acoustid, discogs, enrichment, lastfm
from yt_playlist.rec import album_descriptions
from yt_playlist.web.identity_checks import build as identity_check_routes
from yt_playlist.web.history_imports import HistoryImports
from yt_playlist.library.spotify_transfer_policy import ACTIVE_STATUSES

logger = logging.getLogger(__name__)


def build(ctx, *, identity_checks=None) -> APIRouter:
    router = APIRouter()
    store, setup = ctx.store, ctx.setup
    transfer = transfer_commands(ctx)
    history_imports = HistoryImports(ctx)
    accounts = AccountConfiguration(store.accounts, setup, ctx.clear_auth_expired, lambda: ctx.auth_expired)
    identity_checks = identity_checks if identity_checks is not None else IdentityChecks(
        store.accounts, lambda: ctx.clients(), ctx.clear_auth_expired, logging.getLogger(__name__))
    router.include_router(identity_check_routes(identity_checks, lambda: list(ctx.auth_expired.values())))
    enrichment_config = EnrichmentConfiguration(store.settings, store.genres,
        wake=lambda: ctx.enrich_worker.trigger() if ctx.enrich_worker else None)
    description_config = DescriptionConfiguration(store.settings, store.album_notes,
        lambda now: album_descriptions.settings(store, now), now=ctx.now_fn)

    settings = SetupHandlers(ctx, accounts, enrichment_config, description_config, transfer, history_imports)
    imports = ImportHandlers(ctx, transfer, history_imports)
    router.get("/setup/import-summary")(settings.import_summary)
    router.get("/setup")(settings.setup_page)
    router.post("/setup/identities/{account_id}/remove")(settings.setup_remove_identity)
    router.post("/setup/enrichment")(settings.setup_enrichment)
    router.post("/settings/deepseek-key")(settings.deepseek_key)
    router.post("/settings/acoustid-key")(settings.acoustid_key)
    router.post("/settings/discogs-token")(settings.discogs_token)
    router.post("/settings/lastfm-key")(settings.lastfm_key)
    router.post("/settings/deepseek")(settings.deepseek_settings)
    router.post("/setup")(settings.setup_submit)
    router.post("/import/spotify")(imports.import_spotify_route)
    router.get("/import/spotify/status")(imports.spotify_history_status)
    router.get("/import/spotify/notice")(imports.spotify_history_notice)
    router.post("/import/spotify/dismiss")(imports.dismiss_spotify_history_notice)
    router.get("/import/history/status")(imports.history_import_status)
    router.post("/import/spotify-library")(imports.import_spotify_library_route)
    router.post("/import/spotify-library/start")(imports.spotify_library_start)
    router.post("/import/spotify-library/retry")(imports.spotify_library_retry)
    router.get("/import/spotify-library/status")(imports.spotify_library_status)
    router.get("/import/spotify-library/notice")(imports.spotify_library_notice)
    router.get("/import/spotify-library/report")(imports.spotify_library_report)
    router.get("/import/spotify-library/unimported.csv")(imports.spotify_library_unimported)
    router.post("/import/spotify-library/dismiss")(imports.dismiss_spotify_library_notice)
    router.post("/import/spotify-library/delete-report")(imports.delete_spotify_library_report)
    router.post("/import/takeout")(imports.import_takeout_route)
    return router


async def _read_upload(upload, max_bytes):
    chunks, total = [], 0
    while True:
        remaining = max_bytes - total + 1
        chunk = await upload.read(min(1024 * 1024, remaining))
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)


def transfer_command(target, *args, **kwargs):
    try:
        return target(*args, **kwargs)
    except TransferRejected as exc:
        status = {'busy': 409, 'expired': 410, 'invalid': 400, 'missing': 404,
                  'resolved': 409, 'unavailable': 409}[exc.reason]
        raise HTTPException(status_code=status, detail=exc.detail) from exc


class SetupHandlers:
    def __init__(self, ctx, accounts, enrichment_config, description_config, transfer, history_imports):
        self.ctx, self.accounts = ctx, accounts
        self.enrichment_config, self.description_config = enrichment_config, description_config
        self.transfer, self.history_imports = transfer, history_imports

    def _saved_identities(self, accounts=None):
        accounts = self.ctx.store.accounts.get_accounts() if accounts is None else accounts
        return [{"id": i.id, "label": i.label, "brand": i.brand_account_id or "",
                 "is_master": i.is_master} for i in accounts]

    def _provider_settings(self):
        return {"enrichment": self.enrichment_config.query(), "lastfm_configured": lastfm.api_key(self.ctx.store) is not None,
                "discogs_configured": discogs.available(self.ctx.store),
                "acoustid_configured": acoustid.configured(self.ctx.store.settings),
                "deepseek": album_descriptions.settings(self.ctx.store, self.ctx.now_fn())}

    def _import_dates(self):
        dates = {}
        for source, key in (('spotify-library', 'spotify_library_imported_at'),
                            ('spotify', 'spotify_imported_at'), ('takeout', 'takeout_imported_at')):
            saved = self.ctx.store.settings.get_setting(key)
            try:
                dates[source] = datetime.fromtimestamp(float(saved)).date().isoformat() if saved else None
            except (ValueError, OverflowError, OSError):
                dates[source] = None
        return dates

    def _setup_context(self, request, *, rows, master_idx, error=None, status_code=200, accounts=None):
        from yt_playlist.rec import home_preferences
        home_format = self.ctx.store.settings.get_setting('home_format')
        if home_format not in {*home_preferences.PANELS, 'both'}:
            home_format = home_preferences.default_format(self.ctx.store)
        import_job = self.transfer.reports.current()
        selection = (self.transfer.selection(import_job['source']) if import_job
                     and import_job.get('status') not in {*ACTIVE_STATUSES, 'done'}
                     and import_job.get('source') else None)
        import_lazy = request.query_params.get('tab') != 'import'
        return self.ctx.templates.TemplateResponse(request, "setup.html", {
            "rows": rows, "master_idx": master_idx, "error": error,
            "saved_identities": self._saved_identities(accounts),
            "configured": (self.ctx.setup.configured if self.ctx.setup else True),
            "home_format": home_format,
            "flash": request.query_params.get("flash"),
            **self._provider_settings(),
            "spotify_library_job": import_job,
            'spotify_library_selection': selection,
            "import_lazy": import_lazy,
            "spotify_history": None if import_lazy else self.ctx.store.history.spotify_history_stats(),
            "spotify_history_job": self.history_imports.current_state('spotify'),
            "takeout_history": None if import_lazy else self.ctx.store.history.takeout_history_stats(),
            "import_dates": self._import_dates(),
            "history_import_statuses": {source: self.history_imports.status(source) for source in ('spotify', 'takeout')},
            **request.app.state.local_music.setup_status(),
        }, status_code=status_code)

    def import_summary(self, request: Request):
        return self.ctx.templates.TemplateResponse(request, '_partials/setup_import_summary.html', {
            'import_dates': self._import_dates(),
            'spotify_history': self.ctx.store.history.spotify_history_stats(),
            'takeout_history': self.ctx.store.history.takeout_history_stats(),
            'spotify_library_job': self.transfer.reports.current(),
        })

    def setup_page(self, request: Request):
        idents = self.ctx.store.accounts.get_accounts()
        if idents:
            rows = [{"id": i.id, "label": i.label, "brand": i.brand_account_id or ""} for i in idents]
            master_idx = next((n for n, i in enumerate(idents) if i.is_master), 0)
        else:
            # Pre-fill a sensible default for a single-account user. They can rename it or add more.
            rows, master_idx = [{"id": None, "label": "main", "brand": ""}], 0
        return self._setup_context(request, rows=rows, master_idx=master_idx, accounts=idents)

    def setup_remove_identity(self, account_id: int):
        if self.ctx.setup is None:
            raise HTTPException(status_code=404, detail="setup not available")
        try:
            result = self.accounts.remove(account_id)
        except IdentityMissing as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LastIdentity as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        label = result.pop('label')
        return {**result, 'message': f'Removed identity "{label}".'}

    async def setup_enrichment(self, request: Request):
        # Persist the provider order + enabled flags. Form: `order` (names in DOM order) and
        # `enabled` (the checked names). The JS onMove guard already prevents invalid orders; on the
        # off chance an invalid one arrives, save_config raises and we just re-render last-good state.
        form = await request.form()
        order = form.getlist("order")
        on = set(form.getlist("enabled"))
        try:
            await activity_for(self.ctx).to_thread(self.enrichment_config.save,
                [{"name": n, "enabled": n in on} for n in order])
        except ValueError:
            pass
        return self.ctx.templates.TemplateResponse(request, "_partials/enrichment_panel.html",
            await run_in_threadpool(self._provider_settings))

    async def save_secret_form(self, request: Request, save, *, allow_empty=False, max_length=256):
        # Form validation errors can echo their input. Never put a secret in an
        # error response, including malformed/oversized submissions.
        raw = (await request.form()).get('key')
        if raw is None and allow_empty:
            raw = ''
        if not isinstance(raw, str):
            return Response(status_code=400)
        key = raw.strip()
        if len(key) > max_length or (not allow_empty and not key):
            return Response(status_code=400)
        try:
            await activity_for(self.ctx).to_thread(save, key)
        except ValueError:
            return Response(status_code=400)
        return Response(status_code=204)

    async def deepseek_key(self, request: Request):
        return await self.save_secret_form(
            request, lambda key: self.description_config.save(key=key, key_only=True), allow_empty=True)

    async def acoustid_key(self, request: Request):
        response = await self.save_secret_form(
            request, lambda key: self.ctx.store.settings.set_setting(acoustid.KEY, key))
        if response.status_code == 204:
            await activity_for(self.ctx).to_thread(self.ctx.local_music.schedule_identification, reset=True)
        return response

    async def discogs_token(self, request: Request):
        return await self.save_secret_form(request, self.enrichment_config.discogs_token)

    async def lastfm_key(self, request: Request):
        return await self.save_secret_form(request, self.enrichment_config.lastfm_key, allow_empty=True)

    async def deepseek_settings(self, request: Request):
        form = await request.form()
        error, message = None, None
        try:
            disconnect = form.get('action') == 'disconnect'
            configuration = await activity_for(self.ctx).to_thread(self.description_config.save, key=str(form.get('key') or ''),
                daily_limit=form.get('daily_limit', ''), enabled=form.get('enabled') == 'on',
                disconnect=disconnect)
            message = ('Generation paused and the saved key removed. Existing descriptions are kept.'
                       if disconnect else 'Album description settings saved.')
        except ValueError as exc:
            error = str(exc)
            configuration = await run_in_threadpool(self.description_config.query, self.ctx.now_fn())
        return self.ctx.templates.TemplateResponse(request, '_partials/album_description_settings.html', {
            'deepseek': configuration,
            'description_error': error, 'description_message': message}, status_code=200)

    async def setup_submit(self, request: Request):
        if self.ctx.setup is None:
            raise HTTPException(status_code=404, detail="setup not available")
        wants_json = "application/json" in request.headers.get("accept", "")
        form = await request.form()
        labels, brands = form.getlist("label"), form.getlist("brand_account_id")
        identity_ids = form.getlist("identity_id")
        master = form.get("master")
        identities = []
        for idx, label in enumerate(labels):
            brand = brands[idx] if idx < len(brands) else ""
            if not (label or "").strip() and not (brand or "").strip():
                continue
            identities.append({
                "id": identity_ids[idx] if idx < len(identity_ids) else "",
                "label": label.strip(),
                "brand_account_id": (brand or "").strip() or None,
                "is_master": str(idx) == master})
        try:
            for row in identities:
                row["id"] = int(row["id"]) if row["id"] else None
            # The credential is the live extension pairing now, so no capture is passed here.
            await activity_for(self.ctx).to_thread(self.accounts.save, identities)
        except ValueError as e:
            if wants_json:
                return JSONResponse({"error": str(e)}, status_code=400)
            saved_accounts = await run_in_threadpool(self.ctx.store.accounts.get_accounts)
            active_ids = {str(i.id): i.id for i in saved_accounts}
            rows = [{"id": active_ids.get(identity_ids[idx]) if idx < len(identity_ids) else None,
                     "label": label, "brand": brands[idx] if idx < len(brands) else ""}
                    for idx, label in enumerate(labels)] or [{"id": None, "label": "", "brand": ""}]
            master_idx = int(master) if (master or "").isdigit() else 0
            return await run_in_threadpool(self._setup_context, request, rows=rows, master_idx=master_idx,
                                           error=str(e), status_code=400)
        # Saving definitions does not authenticate them. The Identities tab checks live access and
        # clears expired-session flags only for identities whose checks actually succeed.
        if wants_json:
            return {"identities": await run_in_threadpool(self._saved_identities),
                    "auth_labels": list(self.ctx.auth_expired.values())}
        n = len(identities)
        msg = f"Saved {n} identit{'y' if n == 1 else 'ies'}."
        return RedirectResponse(f"/setup?tab=identities&flash={quote(msg)}", status_code=303)


class ImportHandlers:
    def __init__(self, ctx, transfer, history_imports):
        self.ctx, self.transfer, self.history_imports = ctx, transfer, history_imports

    async def import_spotify_route(self, request: Request):
        async with request.form() as form:
            up = form.get("file")
            if up is None or not hasattr(up, "read"):
                return HTMLResponse('<p class="section-note">No file selected.</p>', status_code=400)
            existing = await run_in_threadpool(self.history_imports.current_state, 'spotify')
            if existing and existing.get("status") in ACTIVE_STATUSES:
                return self.ctx.templates.TemplateResponse(
                    request, "_partials/spotify_history_status.html", {"job": existing},
                    headers={"HX-Retarget": "#spotify-import-block", "HX-Reswap": "innerHTML"})
            raw = await _read_upload(up, SPOTIFY_DATA_UPLOAD_CAP)
            if raw is None:
                return HTMLResponse('<p class="section-note">The selected file is too large.</p>', status_code=413)
        if await run_in_threadpool(resolve_spotify_identity, self.ctx.store) is None:
            return HTMLResponse('<p class="section-note">No identity configured. Add an identity first.</p>')
        try:
            await run_in_threadpool(validate_spotify_export, raw)
            job = await run_in_threadpool(self.history_imports.start, 'spotify', raw)
        except SpotifyDataFormatError:
            return HTMLResponse(
                '<p class="section-note">Could not find Spotify Extended Streaming History. '
                'Open the downloaded zip as-is, or one Streaming_History_Audio JSON file.</p>')
        except Exception:
            logger.exception("Spotify history import failed")
            return HTMLResponse('<p class="section-note" role="alert">History import failed. Try again.</p>')
        if job and job.get("status") == "error":
            return HTMLResponse(f'<p class="section-note">{escape(job["error"])}</p>')
        if job and job.get("status") == "done":
            spotify_history = await run_in_threadpool(self.ctx.store.history.spotify_history_stats)
            return self.ctx.templates.TemplateResponse(
                request, "_partials/spotify_result.html",
                {"report": job.get("report", job), "seeded": job.get("seeded", 0),
                 "spotify_history": spotify_history},
                headers={"HX-Retarget": "#spotify-import-block", "HX-Reswap": "innerHTML",
                         "HX-Trigger-After-Swap": "history-import-updated"})
        return self.ctx.templates.TemplateResponse(
            request, "_partials/spotify_history_status.html", {"job": job},
            headers={"HX-Retarget": "#spotify-import-block", "HX-Reswap": "innerHTML"})

    def spotify_history_status(self, request: Request):
        job = self.history_imports.current_state('spotify')
        if not job:
            return Response(status_code=204)
        if job.get('status') in ACTIVE_STATUSES or job.get('status') == 'error':
            return self.ctx.templates.TemplateResponse(
                request, "_partials/spotify_history_status.html", {"job": job})
        if job.get('status') == 'done':
            spotify_history = self.ctx.store.history.spotify_history_stats()
            return self.ctx.templates.TemplateResponse(
                request, "_partials/spotify_result.html",
                {"report": job.get("report", job), "seeded": job.get("seeded", 0),
                 "spotify_history": spotify_history},
                headers={"HX-Trigger-After-Swap": "history-import-updated"})
        return Response(status_code=204)

    def spotify_history_notice(self, request: Request):
        job = self.history_imports.notice_state('spotify')
        if not job:
            return Response(status_code=204)
        return self.ctx.templates.TemplateResponse(
            request, "_partials/spotify_history_job_notice.html", {"job": job})

    async def dismiss_spotify_history_notice(self):
        await activity_for(self.ctx).to_thread(self.history_imports.dismiss, 'spotify')
        return Response(status_code=200)

    async def history_import_status(self, request: Request, source: str):
        if source not in ('takeout', 'spotify'):
            raise HTTPException(status_code=400, detail='Unknown history source')
        status = await run_in_threadpool(self.history_imports.status, source)
        if 'application/json' in request.headers.get('accept', ''):
            return JSONResponse(status)
        return self.ctx.templates.TemplateResponse(request, '_partials/setup_history_progress.html', {
            'status': status,
            'label': 'Spotify listening history' if source == 'spotify' else 'YouTube listening history',
        })

    async def import_spotify_library_route(self, request: Request):
        async with request.form() as form:
            up = form.get("file")
            if up is None or not hasattr(up, "read"):
                return HTMLResponse('<p class="section-note">No file selected.</p>', status_code=400)
            existing = await run_in_threadpool(self.transfer.reports.current)
            if existing and existing.get("status") in ACTIVE_STATUSES:
                return self.ctx.templates.TemplateResponse(
                    request, "_partials/spotify_library_status.html", {"job": existing},
                    headers={"HX-Retarget": "#spotify-library-import-block", "HX-Reswap": "innerHTML"})
            identities = await run_in_threadpool(self.ctx.store.accounts.get_accounts)
            if not identities:
                return HTMLResponse(
                    '<p class="section-note">Connect the extension and configure an identity first.</p>')
            raw = await _read_upload(up, SPOTIFY_LIBRARY_UPLOAD_CAP)
            if raw is None:
                return HTMLResponse('<p class="section-note">The selected file is too large.</p>', status_code=413)
        try:
            selection = await activity_for(self.ctx).to_thread(self.transfer.select, raw)
        except SpotifyLibraryFormatError:
            return HTMLResponse(
                '<p class="section-note">Could not find Spotify playlists or saved albums. '
                'Choose the <strong>Account Data</strong> zip containing Playlist JSON and '
                'YourLibrary JSON files—not Extended Streaming History or Technical Log Information.</p>')
        return self.ctx.templates.TemplateResponse(
            request, "_partials/spotify_library_select.html", {
                **selection,
            }, headers={"HX-Retarget": "#spotify-library-import-block", "HX-Reswap": "innerHTML"})

    async def spotify_library_start(self, request: Request):
        form = await request.form()
        # Reject an already-consumed selection immediately. The writer command
        # repeats validation before mutation; it never queues stale UI work
        # behind the provider call currently importing that selection.
        await run_in_threadpool(transfer_command, self.transfer.snapshot, form.get('selection_token'))
        job = await activity_for(self.ctx).to_thread(transfer_command, self.transfer.start, form.get('selection_token'), form.get('identity_id'),
                      form.getlist('playlist_index'), form.get('include_albums') == 'on')
        return self.ctx.templates.TemplateResponse(
            request, "_partials/spotify_library_status.html", {"job": job},
            headers={"HX-Retarget": "#spotify-library-import-block", "HX-Reswap": "innerHTML"})

    async def spotify_library_retry(self, request: Request):
        job = await activity_for(self.ctx).to_thread(transfer_command, self.transfer.retry_unfinished)
        if request.headers.get("HX-Request"):
            return self.ctx.templates.TemplateResponse(
                request, "_partials/spotify_library_status.html", {"job": job},
                headers={"HX-Redirect": "/setup?tab=import&source=spotify-library"})
        return RedirectResponse("/setup?tab=import&source=spotify-library", status_code=303)

    def spotify_library_status(self, request: Request):
        job = self.transfer.reports.current()
        if not job:
            return Response(status_code=204)
        redirect = "/import/spotify-library/report" if job["status"] == "done" else None
        return self.ctx.templates.TemplateResponse(
            request, "_partials/spotify_library_status.html", {"job": job},
            headers={"HX-Redirect": redirect} if redirect else None)

    def spotify_library_notice(self, request: Request):
        job = self.transfer.reports.current()
        if not job:
            return Response(status_code=204)
        return self.ctx.templates.TemplateResponse(
            request, "_partials/spotify_library_notice.html", {"job": job})

    def spotify_library_report(self, request: Request, page: int = Query(1, ge=1)):
        job = self.transfer.reports.current()
        if not job or job.get("status") != "done" or not isinstance(job.get("report"), dict):
            return RedirectResponse("/setup?tab=import&source=spotify-library", status_code=303)
        from yt_playlist.library.spotify_transfer_policy import failure_rows, report_view, result_rows
        playlist_links = {
            row['title']: f"/playlist/{row['id']}"
            for row in self.ctx.store.playlists.repository.list_device_playlists()
        }
        view = report_view(job['report'], playlist_links=playlist_links)
        per_page = 100
        sections = (
            ('retryable', list(view.get('retryable') or ())),
            ('unmatched_playlists', list(view.get('unmatched_playlists') or ())),
            ('unmatched_albums', list(view.get('unmatched_albums') or ())),
        )
        total = sum(len(items) for _, items in sections)
        pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, pages)
        offset = (page - 1) * per_page
        remaining = per_page
        for key, items in sections:
            count = len(items)
            if offset >= count or remaining <= 0:
                view[key] = []
                offset = max(0, offset - count)
                continue
            chunk = items[offset:offset + remaining]
            view[key] = chunk
            offset = 0
            remaining -= len(chunk)
        return self.ctx.templates.TemplateResponse(request, "spotify_library_report.html", {
            "job": job, "report": job["report"], "rows": result_rows(job['report']),
            "failures": failure_rows(job['report']),
            "view": view, "page": page, "pages": pages, "total": total,
        })

    def spotify_library_unimported(self):
        from yt_playlist.library.spotify_transfer_policy import failure_spreadsheet
        job = self.transfer.reports.current()
        if not job or job.get('status') != 'done' or not isinstance(job.get('report'), dict):
            return Response(status_code=404)
        return Response(failure_spreadsheet(job['report']), media_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="spotify-unimported.csv"'})

    def dismiss_spotify_library_notice(self):
        transfer_command(self.transfer.dismiss)
        return Response(status_code=200)

    async def delete_spotify_library_report(self):
        if self.transfer.reports.running:
            raise HTTPException(409, 'Wait for the current Spotify import to finish')
        await activity_for(self.ctx).to_thread(transfer_command, self.transfer.delete)
        return RedirectResponse("/setup?tab=import&source=spotify-library", status_code=303)

    async def import_takeout_route(self, request: Request):
        # Google Takeout watch-history import (#61). Everything is processed locally: the file
        # is parsed in this request and never leaves the machine. Unmatched artists with enough
        # plays seed the discovery pool automatically (the min-plays gate filters one-off noise).
        async with request.form() as form:
            up = form.get("file")
            if up is None or not hasattr(up, "read"):    # absent field, or a stray text value
                return HTMLResponse("<p class=\"section-note\">No file selected.</p>", status_code=400)
            raw = await _read_upload(up, TAKEOUT_UPLOAD_CAP)
            if raw is None:
                return HTMLResponse('<p class="section-note">The selected file is too large.</p>', status_code=413)
        try:
            result = await self.history_imports.run('takeout', raw)
            report, n = result['report'], result['seeded']
        except TakeoutFormatError:
            # load_watch_history (called by import_takeout) now parses both the JSON and the
            # default HTML export, so this only fires for genuinely unusable input (a zip with
            # neither history file inside it, or plain garbage). JSON stays the recommended path
            # because it carries a real timestamp on every row.
            return HTMLResponse(
                "<p class=\"section-note\">Could not read this as a Takeout watch history export. "
                "JSON is recommended (it has the most complete timestamps), but the HTML export "
                "works too.</p>")
        except Exception:
            logger.exception("Takeout history import failed")
            return HTMLResponse('<p class="section-note" role="alert">History import failed. Try again.</p>')
        if "error" in report:
            return HTMLResponse(f"<p class=\"section-note\">{escape(report['error'])}</p>")
        # Success replaces the whole import block (instructions + form) with a labeled result
        # card: HX-Retarget widens the swap target beyond the form's own error slot. Error
        # responses above keep the default #takeout-import-result target so the form stays
        # usable for a retry.
        return self.ctx.templates.TemplateResponse(
            request, "_partials/takeout_result.html", {"report": report, "seeded": n},
            headers={"HX-Retarget": "#takeout-import-block", "HX-Reswap": "innerHTML",
                     "HX-Trigger-After-Swap": "history-import-updated"})
