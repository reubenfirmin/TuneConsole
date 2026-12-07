"""Setup wizard: identities, provider configuration, and local import connections."""
import logging
from datetime import datetime

from yt_playlist.core.activity import activity_for
from yt_playlist.controllers.account_configuration import AccountConfiguration, IdentityMissing, LastIdentity
from yt_playlist.controllers.enrichment_configuration import EnrichmentConfiguration
from yt_playlist.controllers.description_configuration import DescriptionConfiguration
from yt_playlist.controllers.identity_checks import IdentityChecks
from urllib.parse import quote
from html import escape

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from yt_playlist.library.takeout import TakeoutFormatError, _ZIP_MEMBER_CAP as TAKEOUT_UPLOAD_CAP
from yt_playlist.library.spotify_data import SpotifyDataFormatError, _TOTAL_CAP as SPOTIFY_DATA_UPLOAD_CAP
from yt_playlist.library.spotify_library import SpotifyLibraryFormatError
from yt_playlist.controllers.spotify_library import _TOTAL_CAP as SPOTIFY_LIBRARY_UPLOAD_CAP
from yt_playlist.library.spotify_transfer_composition import commands as transfer_commands
from yt_playlist.controllers.spotify_transfer import TransferRejected
from yt_playlist.providers import acoustid, discogs, enrichment, lastfm
from yt_playlist.rec import album_descriptions
from yt_playlist.web.identity_checks import build as identity_check_routes
from yt_playlist.web.history_imports import HistoryImports
from yt_playlist.library.spotify_transfer_policy import ACTIVE_STATUSES

logger = logging.getLogger(__name__)


def build(ctx, *, identity_checks=None) -> APIRouter:
    router = APIRouter()
    store, templates, setup = ctx.store, ctx.templates, ctx.setup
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

    def command(target, *args, **kwargs):
        try:
            return target(*args, **kwargs)
        except TransferRejected as exc:
            status = {'busy': 409, 'expired': 410, 'invalid': 400, 'missing': 404,
                      'resolved': 409, 'unavailable': 409}[exc.reason]
            raise HTTPException(status_code=status, detail=exc.detail) from exc

    def _saved_identities():
        return [{"id": i.id, "label": i.label, "brand": i.brand_account_id or "",
                 "is_master": i.is_master} for i in store.accounts.get_accounts()]

    def _provider_settings():
        return {"enrichment": enrichment_config.query(), "lastfm_configured": lastfm.api_key(store) is not None,
                "discogs_configured": discogs.available(store),
                "acoustid_configured": acoustid.configured(store.settings),
                "deepseek": album_descriptions.settings(store, ctx.now_fn())}

    def _import_dates():
        dates = {}
        for source, key in (('spotify-library', 'spotify_library_imported_at'),
                            ('spotify', 'spotify_imported_at'), ('takeout', 'takeout_imported_at')):
            saved = store.settings.get_setting(key)
            try:
                dates[source] = datetime.fromtimestamp(float(saved)).date().isoformat() if saved else None
            except (ValueError, OverflowError, OSError):
                dates[source] = None
        return dates

    def _setup_context(request, *, rows, master_idx, error=None, status_code=200):
        from yt_playlist.rec import home_preferences
        home_format = store.settings.get_setting('home_format')
        if home_format not in {*home_preferences.PANELS, 'both'}:
            home_format = home_preferences.default_format(store)
        import_job = transfer.reports.current()
        selection = (transfer.selection(import_job['source']) if import_job
                     and import_job.get('status') not in {*ACTIVE_STATUSES, 'done'}
                     and import_job.get('source') else None)
        return templates.TemplateResponse(request, "setup.html", {
            "rows": rows, "master_idx": master_idx, "error": error,
            "saved_identities": _saved_identities(),
            "configured": (setup.configured if setup else True),
            "home_format": home_format,
            "flash": request.query_params.get("flash"),
            **_provider_settings(),
            "spotify_library_job": import_job,
            'spotify_library_selection': selection,
            "spotify_history": store.history.spotify_history_stats(),
            "takeout_history": store.history.takeout_history_stats(),
            "import_dates": _import_dates(),
            "history_import_statuses": {source: history_imports.status(source) for source in ('spotify', 'takeout')},
            **request.app.state.local_music.setup_status(),
        }, status_code=status_code)

    @router.get('/setup/import-summary')
    def import_summary(request: Request):
        return templates.TemplateResponse(request, '_partials/setup_import_summary.html', {
            'import_dates': _import_dates(),
            'spotify_history': store.history.spotify_history_stats(),
            'takeout_history': store.history.takeout_history_stats(),
            'spotify_library_job': transfer.reports.current(),
        })

    @router.get("/setup")
    def setup_page(request: Request):
        idents = store.accounts.get_accounts()
        if idents:
            rows = [{"id": i.id, "label": i.label, "brand": i.brand_account_id or ""} for i in idents]
            master_idx = next((n for n, i in enumerate(idents) if i.is_master), 0)
        else:
            # Pre-fill a sensible default for a single-account user. They can rename it or add more.
            rows, master_idx = [{"id": None, "label": "main", "brand": ""}], 0
        return _setup_context(request, rows=rows, master_idx=master_idx)

    @router.post("/setup/identities/{account_id}/remove")
    def setup_remove_identity(account_id: int):
        if setup is None:
            raise HTTPException(status_code=404, detail="setup not available")
        try:
            result = accounts.remove(account_id)
        except IdentityMissing as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LastIdentity as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        label = result.pop('label')
        return {**result, 'message': f'Removed identity "{label}".'}

    @router.post("/setup/enrichment")
    async def setup_enrichment(request: Request):
        # Persist the provider order + enabled flags. Form: `order` (names in DOM order) and
        # `enabled` (the checked names). The JS onMove guard already prevents invalid orders; on the
        # off chance an invalid one arrives, save_config raises and we just re-render last-good state.
        form = await request.form()
        order = form.getlist("order")
        on = set(form.getlist("enabled"))
        try:
            await activity_for(ctx).to_thread(enrichment_config.save,
                [{"name": n, "enabled": n in on} for n in order])
        except ValueError:
            pass
        return templates.TemplateResponse(request, "_partials/enrichment_panel.html",
            await run_in_threadpool(_provider_settings))

    async def save_secret_form(request: Request, save, *, allow_empty=False, max_length=256):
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
            await activity_for(ctx).to_thread(save, key)
        except ValueError:
            return Response(status_code=400)
        return Response(status_code=204)

    @router.post('/settings/deepseek-key')
    async def deepseek_key(request: Request):
        return await save_secret_form(
            request, lambda key: description_config.save(key=key, key_only=True), allow_empty=True)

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

    @router.post('/settings/acoustid-key')
    async def acoustid_key(request: Request):
        response = await save_secret_form(
            request, lambda key: store.settings.set_setting(acoustid.KEY, key))
        if response.status_code == 204:
            ctx.local_music.schedule_identification(reset=True)
        return response

    @router.post('/settings/discogs-token')
    async def discogs_token(request: Request):
        return await save_secret_form(request, enrichment_config.discogs_token)

    @router.post('/settings/lastfm-key')
    async def lastfm_key(request: Request):
        return await save_secret_form(request, enrichment_config.lastfm_key, allow_empty=True)

    @router.post('/settings/deepseek')
    async def deepseek_settings(request: Request):
        form = await request.form()
        error, message = None, None
        try:
            disconnect = form.get('action') == 'disconnect'
            configuration = await activity_for(ctx).to_thread(description_config.save, key=str(form.get('key') or ''),
                daily_limit=form.get('daily_limit', ''), enabled=form.get('enabled') == 'on',
                disconnect=disconnect)
            message = ('Generation paused and the saved key removed. Existing descriptions are kept.'
                       if disconnect else 'Album description settings saved.')
        except ValueError as exc:
            error = str(exc)
            configuration = await run_in_threadpool(description_config.query, ctx.now_fn())
        return templates.TemplateResponse(request, '_partials/album_description_settings.html', {
            'deepseek': configuration,
            'description_error': error, 'description_message': message}, status_code=200)

    @router.post("/setup")
    async def setup_submit(request: Request):
        if setup is None:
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
            await activity_for(ctx).to_thread(accounts.save, identities)
        except ValueError as e:
            if wants_json:
                return JSONResponse({"error": str(e)}, status_code=400)
            saved_accounts = await run_in_threadpool(store.accounts.get_accounts)
            active_ids = {str(i.id): i.id for i in saved_accounts}
            rows = [{"id": active_ids.get(identity_ids[idx]) if idx < len(identity_ids) else None,
                     "label": label, "brand": brands[idx] if idx < len(brands) else ""}
                    for idx, label in enumerate(labels)] or [{"id": None, "label": "", "brand": ""}]
            master_idx = int(master) if (master or "").isdigit() else 0
            return await run_in_threadpool(_setup_context, request, rows=rows, master_idx=master_idx,
                                           error=str(e), status_code=400)
        # Saving definitions does not authenticate them. The Identities tab checks live access and
        # clears expired-session flags only for identities whose checks actually succeed.
        if wants_json:
            return {"identities": await run_in_threadpool(_saved_identities),
                    "auth_labels": list(ctx.auth_expired.values())}
        n = len(identities)
        msg = f"Saved {n} identit{'y' if n == 1 else 'ies'}."
        return RedirectResponse(f"/setup?tab=identities&flash={quote(msg)}", status_code=303)

    @router.post("/import/spotify")
    @router.post("/import/spotify/v2")
    async def import_spotify_route(request: Request):
        async with request.form() as form:
            up = form.get("file")
            if up is None or not hasattr(up, "read"):
                return HTMLResponse('<p class="section-note">No file selected.</p>', status_code=400)
            raw = await _read_upload(up, SPOTIFY_DATA_UPLOAD_CAP)
            if raw is None:
                return HTMLResponse('<p class="section-note">The selected file is too large.</p>', status_code=413)
        try:
            result = await history_imports.run('spotify', raw)
            report, seeded = result['report'], result['seeded']
        except SpotifyDataFormatError:
            return HTMLResponse(
                '<p class="section-note">Could not find Spotify Extended Streaming History. '
                'Open the downloaded zip as-is, or one Streaming_History_Audio JSON file.</p>')
        except Exception:
            logger.exception("Spotify history import failed")
            return HTMLResponse('<p class="section-note" role="alert">History import failed. Try again.</p>')
        if "error" in report:
            return HTMLResponse(f'<p class="section-note">{escape(report["error"])}</p>')
        spotify_history = await run_in_threadpool(store.history.spotify_history_stats)
        return templates.TemplateResponse(
            request, "_partials/spotify_result.html", {"report": report, "seeded": seeded,
                "spotify_history": spotify_history},
            headers={"HX-Retarget": "#spotify-import-block", "HX-Reswap": "innerHTML",
                     "HX-Trigger-After-Swap": "history-import-updated"})

    @router.get('/import/history/status')
    async def history_import_status(request: Request, source: str):
        if source not in ('takeout', 'spotify'):
            raise HTTPException(status_code=400, detail='Unknown history source')
        status = await run_in_threadpool(history_imports.status, source)
        if 'application/json' in request.headers.get('accept', ''):
            return JSONResponse(status)
        return templates.TemplateResponse(request, '_partials/setup_history_progress.html', {
            'status': status,
            'label': 'Spotify listening history' if source == 'spotify' else 'YouTube listening history',
        })

    @router.post("/import/spotify-library")
    async def import_spotify_library_route(request: Request):
        async with request.form() as form:
            up = form.get("file")
            if up is None or not hasattr(up, "read"):
                return HTMLResponse('<p class="section-note">No file selected.</p>', status_code=400)
            existing = await run_in_threadpool(transfer.reports.current)
            if existing and existing.get("status") in ACTIVE_STATUSES:
                return templates.TemplateResponse(
                    request, "_partials/spotify_library_status.html", {"job": existing},
                    headers={"HX-Retarget": "#spotify-library-import-block", "HX-Reswap": "innerHTML"})
            identities = await run_in_threadpool(store.accounts.get_accounts)
            if not identities:
                return HTMLResponse(
                    '<p class="section-note">Connect the extension and configure an identity first.</p>')
            raw = await _read_upload(up, SPOTIFY_LIBRARY_UPLOAD_CAP)
            if raw is None:
                return HTMLResponse('<p class="section-note">The selected file is too large.</p>', status_code=413)
        try:
            selection = await activity_for(ctx).to_thread(transfer.select, raw)
        except SpotifyLibraryFormatError:
            return HTMLResponse(
                '<p class="section-note">Could not find Spotify playlists or saved albums. '
                'Choose the <strong>Account Data</strong> zip containing Playlist JSON and '
                'YourLibrary JSON files—not Extended Streaming History or Technical Log Information.</p>')
        return templates.TemplateResponse(
            request, "_partials/spotify_library_select.html", {
                **selection,
            }, headers={"HX-Retarget": "#spotify-library-import-block", "HX-Reswap": "innerHTML"})

    @router.post("/import/spotify-library/start")
    async def spotify_library_start(request: Request):
        form = await request.form()
        # Reject an already-consumed selection immediately. The writer command
        # repeats validation before mutation; it never queues stale UI work
        # behind the provider call currently importing that selection.
        await run_in_threadpool(command, transfer.snapshot, form.get('selection_token'))
        job = await activity_for(ctx).to_thread(command, transfer.start, form.get('selection_token'), form.get('identity_id'),
                      form.getlist('playlist_index'), form.get('include_albums') == 'on')
        return templates.TemplateResponse(
            request, "_partials/spotify_library_status.html", {"job": job},
            headers={"HX-Retarget": "#spotify-library-import-block", "HX-Reswap": "innerHTML"})

    @router.get("/import/spotify-library/status")
    def spotify_library_status(request: Request):
        job = transfer.reports.current()
        if not job:
            return Response(status_code=204)
        redirect = "/import/spotify-library/report" if job["status"] == "done" else None
        return templates.TemplateResponse(
            request, "_partials/spotify_library_status.html", {"job": job},
            headers={"HX-Redirect": redirect} if redirect else None)

    @router.get("/import/spotify-library/notice")
    def spotify_library_notice(request: Request):
        job = transfer.reports.current()
        if not job:
            return Response(status_code=204)
        return templates.TemplateResponse(
            request, "_partials/spotify_library_notice.html", {"job": job})

    @router.get("/import/spotify-library/report")
    def spotify_library_report(request: Request):
        job = transfer.reports.current()
        if not job or job.get("status") != "done" or not isinstance(job.get("report"), dict):
            return RedirectResponse("/setup?tab=import&source=spotify-library", status_code=303)
        from yt_playlist.library.spotify_transfer_policy import result_rows, failure_rows
        return templates.TemplateResponse(request, "spotify_library_report.html", {
            "job": job, "report": job["report"], 'rows': result_rows(job['report']),
            'failures': failure_rows(job['report']),
        })

    @router.get('/import/spotify-library/unimported.csv')
    def spotify_library_unimported():
        from yt_playlist.library.spotify_transfer_policy import failure_spreadsheet
        job = transfer.reports.current()
        if not job or job.get('status') != 'done' or not isinstance(job.get('report'), dict):
            return Response(status_code=404)
        return Response(failure_spreadsheet(job['report']), media_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="spotify-unimported.csv"'})

    @router.post("/import/spotify-library/dismiss")
    def dismiss_spotify_library_notice():
        command(transfer.dismiss)
        return Response(status_code=200)

    @router.post("/import/spotify-library/delete-report")
    async def delete_spotify_library_report():
        if transfer.reports.lock.locked():
            raise HTTPException(409, 'Wait for the current Spotify import to finish')
        await activity_for(ctx).to_thread(command, transfer.delete)
        return RedirectResponse("/setup?tab=import&source=spotify-library", status_code=303)

    @router.post("/import/takeout")
    async def import_takeout_route(request: Request):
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
            result = await history_imports.run('takeout', raw)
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
        return templates.TemplateResponse(
            request, "_partials/takeout_result.html", {"report": report, "seeded": n},
            headers={"HX-Retarget": "#takeout-import-block", "HX-Reswap": "innerHTML",
                     "HX-Trigger-After-Swap": "history-import-updated"})

    return router
