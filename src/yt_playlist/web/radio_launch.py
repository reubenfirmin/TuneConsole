"""Launch admission, stop/cancel handling, seed playlist creation, and session start."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import time
from types import SimpleNamespace

from yt_playlist.core import radio_journal
from yt_playlist.core.activity import WorkClosing, cancellable_work, check_stopping
from yt_playlist.core.worker_coordinator import INTERACTIVE
from yt_playlist.web.radio_projection import saved_view
from yt_playlist.web.radio_state import LaunchAdmission, Phase


def finish_episode(radio, s, episode_id, ending, at):
    if s is not None:
        with radio.lock:
            current = s is radio.session
        if current:
            radio._persist(s)
            return
    radio.persistence.stop_saved(episode_id=episode_id, reason='playback_handoff',
                                 ending=ending, at=at)


def stop_radio(radio, *, launch_id=None, episode_id=None, ending=None):
    if episode_id is not None:
        at = radio.ctx.now_fn() if ending else None
        submit_replaced = False
        submit_stopped = False
        notify = False
        ending_track = None
        if ending and (occ_id := ending.get('occurrence')) is not None:
            with radio.lock:
                cur = radio.session
                cur_local = cur.local_id if cur is not None and cur.episode_id == episode_id else None
            if cur_local is not None:
                pl = radio.ctx.store.playlists.device_playlist(cur_local)
                row = next((r for r in (pl['entries'] if pl else ()) if r['id'] == occ_id), None)
                if row is not None:
                    ending_track = {'recording_id': row['recording_id']}
        with radio.lock:
            # Replacing this episode's audio must not cancel a newer Start.
            s = radio.session
            has_launches = bool(radio.launch_requests)
            if s is not None:
                resolved_track = (
                    next((t for t in s.tracks if ending_track and t.get('recording_id') == ending_track['recording_id']), None)
                    or ending_track
                )
                if s.episode_id != episode_id:
                    submit_replaced = bool(ending)
                elif s.phase == Phase.STOPPED:
                    submit_stopped = bool(ending and radio_journal.finish(s.journal, at=at, **ending, track=resolved_track))
                else:
                    if ending:
                        radio_journal.finish(s.journal, at=at, **ending, track=resolved_track)
                    s.request_stop(reason='playback_handoff')
                    radio.queue.cancel(s)
                    if not s.monitoring:
                        s.move(Phase.STOPPED)
                    submit_stopped = True
                    notify = True
        if s is not None:
            if submit_replaced:
                radio.work.submit(radio.persistence.stop_saved, episode_id=episode_id,
                                  reason='playback_handoff', ending=ending, at=at)
            elif submit_stopped:
                radio.work.submit(radio._finish_episode, s, episode_id, ending, at)
            if notify:
                radio.playback.release_queue(s.delivery)
                radio._notify_ui(playback=True)
            return {"ok": True, **radio.status()}
        with radio.ctx.store.read_view() as reader:
            saved = radio.persistence.view(reader)
        if saved and not saved.get('stopped') and saved.get('episode_id') == episode_id:
            radio.persistence.unjoined_playlist_id = None

            def stop_saved():
                radio.persistence.stop_saved(episode_id=episode_id, reason='playback_handoff',
                                             ending=ending, at=at)
                radio._notify_ui(playback=True)

            radio.work.submit(stop_saved)
            if has_launches:
                return {"ok": True, **radio.status()}
            return {"ok": True, **saved_view({**saved, 'phase': Phase.STOPPED, 'stopped': True}, active=False)}
        if ending:
            radio.work.submit(radio.persistence.stop_saved, episode_id=episode_id,
                              reason='playback_handoff', ending=ending, at=at)
        return {"ok": True, **radio.status()}
    cancelled_any = False
    with radio.lock:
        if launch_id is not None:
            # A Cancel can overtake its Start on the network. Keep a bounded
            # receipt beyond the browser's 45-second launch deadline so that
            # delayed admission cannot create a session after cancellation.
            radio._expire_cancelled_launches()
            radio.cancelled_launches[launch_id] = time.monotonic()
            radio.cancelled_launches.move_to_end(launch_id)
            while len(radio.cancelled_launches) > 256:
                radio.cancelled_launches.popitem(last=False)
        for request, launch in radio.launch_requests.items():
            if launch_id is None or launch.launch_id == launch_id:
                if not request.is_set():
                    cancelled_any = True
                request.set()
        if launch_id is None:
            radio.tuning_serial = radio.reserve_action()
    with radio.lock:
        s = radio.session
        if s and (launch_id is None or s.launch_id == launch_id):
            if s.phase == Phase.STOPPED:
                if cancelled_any:
                    radio._notify_ui(playback=True)
                return {"ok": True, **radio.status()}
            s.request_stop(reason='cancel_launch' if launch_id else 'stop_request')
            radio.queue.cancel(s)
            if not s.monitoring:
                s.move(Phase.STOPPED)
        else:
            s = None
    if s:
        # Stop is live cancellation; only its checkpoint needs the writer.
        # Never restore a session or borrow the writer in this request.
        radio.playback.release_queue(s.delivery)
        radio.work.submit(radio._persist, s)
        radio._notify_ui(playback=True)
    else:
        if cancelled_any:
            radio._notify_ui(playback=True)
        with radio.ctx.store.read_view() as reader:
            saved = radio.persistence.view(reader)
        if saved and (launch_id is None or saved.get('launch_id') == launch_id):
            # Identify the saved episode now. A newer Start can publish
            # before this command runs and must not inherit the old Stop.
            saved_episode_id = saved['episode_id']
            radio.persistence.unjoined_playlist_id = None

            def stop_saved():
                radio.persistence.stop_saved(launch_id, episode_id=saved_episode_id)
                radio._notify_ui(playback=True)

            radio.work.submit(stop_saved)
    return {"ok": True, **radio.status()}


def expire_cancelled_launches(radio):
    cutoff = time.monotonic() - 120
    while radio.cancelled_launches and next(iter(radio.cancelled_launches.values())) < cutoff:
        radio.cancelled_launches.popitem(last=False)


@contextmanager
def launch_request_context(radio, launch_id=None):
    """Reserve cancellation before HTTP preflight or worker admission."""
    with radio.lock:
        launch = LaunchAdmission(launch_id, requested_at=radio.ctx.now_fn())
        radio._expire_cancelled_launches()
        if launch_id in radio.cancelled_launches:
            launch.cancelled.set()
        else:
            pending = (next((request for request in radio.launch_requests.values()
                             if request.launch_id == launch_id), None) if launch_id is not None else None)
            if pending is not None:
                launch = replace(pending, replay=True)
            elif launch_id in radio.launch_receipts:
                launch.replay = True
                launch.finished.set()
            else:
                # A distinct Start supersedes Apply before its worker runs.
                radio.tuning_serial = radio.reserve_action()
        owns_request = not launch.replay
        if owns_request:
            radio.launch_requests[launch.cancelled] = launch
    if owns_request:
        radio._notify_ui(playback=True)
    try:
        yield launch
    finally:
        if owns_request:
            with radio.lock:
                radio.launch_requests.pop(launch.cancelled, None)
                launch.finished.set()
                if launch.launch_id is not None:
                    radio.launch_results[launch.launch_id] = launch
                    # Recent failed/cancelled jobs need read-only HTTP
                    # recovery too; successful launches also have a saved
                    # receipt. This is application job state, not an
                    # extension receipt or playback confirmation.
                    while len(radio.launch_results) > 64:
                        radio.launch_results.popitem(last=False)
            radio._notify_ui(playback=True)


def read_launch_result(radio, launch_id):
    """Read one application's launch outcome without doing launch work."""
    with radio.lock:
        result = {'launch_id': launch_id, 'pending': False}
        if launch_id in radio.cancelled_launches:
            return {**result, 'ok': False, 'cancelled': True}
        launch = next((item for item in radio.launch_requests.values()
                       if item.launch_id == launch_id), radio.launch_results.get(launch_id))
        if launch is not None:
            if launch.cancelled.is_set():
                return {**result, 'ok': False, 'cancelled': True}
            if not launch.finished.is_set():
                return {**result, 'pending': True}
            if launch.error is not None:
                return {**result, 'ok': False}
            if launch.result is not None:
                return {**launch.result, **result}
        episode = radio.launch_receipts.get(launch_id)
        s = radio.session
        if s is not None and s.launch_id == launch_id and episode == s.episode_id:
            if s.stop.is_set() or s.stopped_by_user:
                return {**result, 'ok': False, 'cancelled': True}
            state = radio.status()
            target = SimpleNamespace(local_id=s.local_id, episode_id=s.episode_id)
        elif s is not None or episode is None:
            return {**result, 'ok': False, 'unknown': True}
        else:
            state = target = None
    if target is None:
        # A committed receipt survives process restart. Project its saved
        # checkpoint directly: join() would adopt a session and start work
        # merely because the browser is reconciling a lost HTTP response.
        with radio.ctx.store.read_view() as reader:
            saved = radio.persistence.view(reader)
        if (not saved or not saved.get('app_owned') or saved.get('launch_id') != launch_id
                or saved.get('episode_id') != episode):
            return {**result, 'ok': False, 'unknown': True}
        if saved.get('stopped') or saved.get('halted'):
            return {**result, 'ok': False, 'cancelled': True}
        state = saved_view(saved, active=True)
        target = SimpleNamespace(local_id=saved['local_id'], episode_id=episode)
    # Resolve the entire already saved queue outside the live-state lock.
    # A receipt does not retain the original seed input; truncating this to
    # one row would drop a playlist seed's remaining occurrences on recovery.
    entries = radio.recordings.entries(target, position=0)
    with radio.lock:
        if launch_id in radio.cancelled_launches or s is not None and s.stop.is_set():
            return {**result, 'ok': False, 'cancelled': True}
        if radio.session is not s:
            return {**result, 'ok': False, 'unknown': True}
    return {**state, **result, 'ok': True, 'entries': entries}


def create_seed_playlist(radio, seed_key=None, *, video_id=None, menu_id=None, create_first_song_fn):
    saved = radio.work.start_worker(
        lambda: radio.recordings.save_seed_playlist(seed_key, video_id=video_id, menu_id=menu_id),
        worker='radio_launch', priority=INTERACTIVE).result()
    create_first_song_fn(radio.work, radio.ctx.store.youtube,
                         lambda: radio.ctx.client_provider() or {}, saved['playlist_id'])
    return saved


def start_radio(radio, seed_video_id=None, local_date=None, menu_id=None, *, recording_key=None, playlist_id=None,
                intent=None, launch=None, seed_playback_id=None, seed_playlist_id=None):
    if not radio.work.coordinator.current:
        # Keep CLI/local service callers on the same preparation boundary.
        # In particular, publication must acquire the writer before any
        # operation lock, just as it does for an admitted browser launch.
        return radio.work.start_worker(lambda: radio.start(seed_video_id, local_date, menu_id,
            recording_key=recording_key, playlist_id=playlist_id, intent=intent, launch=launch,
            seed_playback_id=seed_playback_id, seed_playlist_id=seed_playlist_id),
            worker='radio_launch', priority=INTERACTIVE).result()
    with (nullcontext(launch) if launch is not None else radio.launch_request()) as launch:
        if launch.replay:
            return radio.replay_start(launch)
        jobs = getattr(radio.ctx, 'background_jobs', None)
        if intent is None and not launch.cancelled.is_set():
            requested = (jobs.requested_playback(seed_playback_id,
                radio.ctx.bridge.current_playback_intent()) if jobs is not None else None)
            intent = requested.intent if requested is not None else radio.ctx.bridge.begin_playback_intent()
        started, replaced = None, [None]
        try:
            with cancellable_work(launch.cancelled.is_set):
                if radio.seed_menu_is_stale(menu_id):
                    return {'ok': False, 'refresh_seeds': True}
                # Version/source selection and playlist composition belong
                # to the reader job. Their own bounded save finalizers must
                # be able to acquire the writer without an operation lock.
                s = radio.recordings.start(recording_key, video_id=seed_video_id, playlist_id=playlist_id,
                                           menu_id=menu_id, local_date=local_date,
                                           seed_started=bool(seed_playback_id),
                                           adopt_playlist_id=seed_playlist_id)
                s.seed_playback_id, s.playback_intent = seed_playback_id, intent
                if launch.requested_at is not None:
                    s.started_at = s.journal[0]['at'] = launch.requested_at
                requested = jobs.requested_playback(seed_playback_id, intent) if jobs is not None else None
                if requested is not None:
                    s.seed_video_id = requested.video_id
                started, s.stop = s, launch.cancelled
                accepted, _ = radio._publish_recording_start(s, launch, intent, replaced=replaced)
                if not accepted:
                    return {'ok': False, **radio.status()}
                # The saved checkpoint identifies this ordinary playlist
                # as On Air for the shared source policy. Resolve its
                # entries afterward, still on the reader and outside the
                # publication lock; do not resolve an unowned playlist.
                entries = radio.recordings.entries(s, count=None if playlist_id is not None else 1)
                result = {'ok': True, **radio.status(), 'entries': entries}
            # The explicit launch owns preparation. Do not put an output
            # wait or /radio/playing report here: the extension executes
            # independently, including when no playback reports arrive.
            radio.queue.prepare(s)
            with radio.lock:
                if s is radio.session and radio._is_current(s):
                    s.last_active_at = time.monotonic()
                    if not s.monitoring:
                        radio._start_monitor(s)
            return result
        except WorkClosing:
            launch.cancelled.set()
            return {'ok': False, 'reason': 'Stopped during start.', **radio.status()}
        finally:
            if replaced[0] is not None:
                replaced[0].candidates.close()
            if started is not None and radio.session is not started:
                started.candidates.close()


def publish_recording_start(radio, s, launch, intent, *, replaced=None, used_seed_menu_setting):
    """Adopt one prepared launch without occupying the writer during creation."""
    with radio._launch_operation(launch.cancelled), cancellable_work(launch.cancelled.is_set):
        # A later explicit Play owns the player even if this earlier save
        # completed successfully. Duplicate launch requests share admission
        # and replay the same receipt instead of publishing another session.
        if not radio.ctx.bridge.playback_intent_current(intent):
            jobs = getattr(radio.ctx, 'background_jobs', None)
            requested = (jobs.requested_playback(s.seed_playback_id,
                radio.ctx.bridge.current_playback_intent()) if jobs is not None else None)
            if requested is None:
                return False, None
            # The seed request and preparation are independent HTTP jobs.
            # If Play arrived later, its exact app token identifies this
            # same action; unrelated newer Play remains authoritative.
            s.playback_intent = intent = requested.intent
            s.seed_video_id = requested.video_id
        if not radio._reserve_launch(launch, s):
            return False, None
        with radio.lock:
            check_stopping()
            previous, radio.session = radio.session, s
            s.launch_id = launch.launch_id
            if previous:
                # A final local observation may still be waiting for its
                # checkpoint when the new session takes ownership.
                radio.persistence.replaced = (previous.episode_id, previous.journal)
                if replaced is not None:
                    replaced[0] = previous
                previous.request_stop(reason='replacement_session')
                radio.queue.cancel(previous)
        radio._persist(s)
        # A playlist seed retains unavailable leading occurrences, while
        # its initial choice belongs to the first playable seed. Reconcile
        # can therefore make selected[0] a different saved recording.
        # At publication this newly created job has exactly its seed choice;
        # direction choices are added only by later explicit selections.
        choice = next(iter(s.choices.values()))
        if choice['menu_id'] != 'direct':
            radio.used_seed_menu = choice['menu_id']
            radio.ctx.store.settings.set_setting(used_seed_menu_setting, choice['menu_id'])
            radio.listening.record_seed_choice(choice['menu_id'], choice['option_id'],
                                               s.episode_id, radio.ctx.now_fn(), requested_at=launch.requested_at)
        radio._notify_ui(playback=True)
        return True, previous


@contextmanager
def launch_operation_guard(radio, cancelled):
    while not radio.operation.acquire(timeout=.05):
        if cancelled.is_set():
            raise WorkClosing('Radio launch stopped')
    try:
        if cancelled.is_set():
            raise WorkClosing('Radio launch stopped')
        yield
    finally:
        radio.operation.release()
