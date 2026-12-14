"""Background session monitoring, metadata/feedback refresh, and model upgrade."""
from copy import deepcopy
from dataclasses import replace
import logging
import time

from yt_playlist.core.activity import WorkClosing, cancellable_work
from yt_playlist.rec.radio_policy import SOURCE_IDENTITY
from yt_playlist.rec.radio_restored import RestoredCandidates

logger = logging.getLogger(__name__)


def observe_recording_progress(radio, s, *, resolve_identity_fn):
    """Advance the active session forward from confirmed live YouTube playback."""
    bridge = getattr(radio.ctx, 'bridge', None)
    if bridge is None or not bridge.connected:
        return False
    if hasattr(bridge, 'player_snapshot'):
        playing, seen, *_ = bridge.player_snapshot()
    else:
        playing = dict(bridge.now_playing) if bridge.now_playing is not None else None
        seen = getattr(bridge, 'now_playing_seen_at', None)
    if (not playing or seen is None or time.monotonic() - seen > 8
            or not playing.get('output_ready') or playing.get('paused')
            or playing.get('ended') or playing.get('muted') or playing.get('tab_muted')
            or playing.get('brand_known') is not True):
        return False
    with radio.lock:
        if s is not radio.session or not radio._is_current(s):
            return False
        episode_id = s.episode_id
        local_id = s.local_id
        current_position = s.position
        intent = s.playback_intent
        last_rotation_at = getattr(s, 'last_rotation_at', 0.0)
    if (intent is not None and hasattr(bridge, 'playback_intent_current')
            and not bridge.playback_intent_current(intent)):
        return False
    if last_rotation_at > 0 and seen <= last_rotation_at:
        return False
    account = resolve_identity_fn(radio.ctx.store, playing.get('brand_id') or '')
    if account is None:
        return False
    entry = radio.recordings.observed_entry(s, playing, account)
    if entry is None:
        return False
    occurrence_id = entry.get('occurrenceId')
    if occurrence_id is None:
        return False
    playlist = radio.ctx.store.playlists.device_playlist(local_id)
    rows = playlist['entries'] if playlist else ()
    index = next((i for i, row in enumerate(rows) if row['id'] == occurrence_id), None)
    if index is None:
        return False
    # Never let a YouTube-only progression silently skip over a local-audio
    # occurrence or hijack playback while the active slot is local audio.
    if index > current_position:
        start = max(0, current_position)
        intervening = radio.recordings.entries(s, position=start, count=index - start, playlist=playlist)
        if any(item.get('source') == 'local' for item in intervening):
            return False
    actual_video = entry.get('videoId') or playing.get('video_id')
    learned_substitution = False
    if actual_video and actual_video != rows[index].get('primary_video_id'):
        with radio.lock:
            if s is radio.session and radio._is_current(s):
                observed = getattr(s, 'observed_slot_videos', None)
                if isinstance(observed, dict):
                    known = observed.get(occurrence_id, ())
                    if actual_video not in known:
                        observed[occurrence_id] = (*known, actual_video)
                        learned_substitution = True
    if index <= current_position:
        if learned_substitution:
            radio.playback.send(radio._delivery(s))
        return False
    result = radio.rotate_recording(episode_id, occurrence_id, forward_only=True, observed_at=seen)
    if learned_substitution:
        radio.playback.send(radio._delivery(s))
    return bool(result.get('changed'))


def monitor_recordings(radio, s):
    """Maintain the application's job and reconcile live YouTube progress."""
    def cancelled():
        return s.stop.is_set() or s is not radio.session or not radio.work.accepting

    try:
        while not cancelled():
            yield 2
            s.wake.clear()
            if cancelled():
                break
            try:
                with radio.lock:
                    needs_seed_plan = (not s.directions_initial_requested and s.directions is not None
                                       and not any(s.directions.slots))
                if needs_seed_plan:
                    # Recover the requested preparation after restart even
                    # if this app never received a now-playing event.
                    radio.queue.prepare(s)
                with radio.work.worker_run('radio_session'), cancellable_work(cancelled):
                    radio._observe_recording_progress(s)
                    radio.playback.sync(radio._delivery(s))
                    radio._maintain_recordings(s)
                    radio._refresh_now(s)
                    radio.persistence.save_if_dirty(s)
            except WorkClosing:
                if cancelled():
                    break
            except Exception:
                logger.warning('Radio recording maintenance deferred', exc_info=True)
    finally:
        with radio.lock:
            s.monitoring = False


def maintain_recordings(radio, s, *, radio_candidates_cls):
    """Refresh useful session evidence on the recurring application reader."""
    if not radio.work.coordinator.current:
        return radio.work.start_worker(lambda: radio._maintain_recordings(s),
                                       worker='radio_session').result()
    now = time.monotonic()
    with radio.lock:
        if s is not radio.session or s.stop.is_set() or s.directions is None:
            return
        source = s.candidates
        metadata_due = bool(s.seen_menus and now - s.metadata_checked_at >= 6)
        upgrade_due = (getattr(source, 'model_ready', True) and not source.modes
                       and now - s.candidates_checked_at >= 6)
        feedback_due = now - s.feedback_checked_at >= 6
        if not metadata_due and not upgrade_due and not feedback_due:
            return
        if metadata_due:
            s.metadata_checked_at = now
        if upgrade_due:
            s.candidates_checked_at = now
        if feedback_due:
            s.feedback_checked_at = now
        view = replace(s.candidate_view(), directions=s.directions.snapshot(),
                       selected=deepcopy(tuple(s.tracks)))
        history = deepcopy(s.history_view())
        active = view.directions.active
        branch = view.directions.slots[active]
        selected = (active, branch['id'] if branch else None)
        feedback_context = s.feedback_context()
    if feedback_due:
        radio._publish_recording_feedback(s, source, radio.preparation.feedback(view, feedback_context))
    if metadata_due:
        result = radio.preparation.metadata(view, history, active)
        if result is not None:
            radio._publish_recording_metadata(s, source, result)
    if upgrade_due:
        upgrade = radio.preparation.upgrade(view, history, radio_candidates_cls)
        if upgrade is not None:
            swapped = [False]
            try:
                radio._publish_recording_upgrade(s, source, selected, upgrade, swapped=swapped)
            finally:
                if swapped[0]:
                    source.close()
                else:
                    upgrade.candidates.close()


def publish_recording_feedback(radio, s, source, result):
    """Merge one reader sample; completed streams remain useful work."""
    persist = False
    with radio.operation, radio.lock:
        if s is not radio.session or s.stop.is_set() or s.candidates is not source:
            return
        # Restored menus can serve saved songs before model construction.
        # Do not accidentally load the full catalog on the writer. A later
        # model construction reads current exclusions itself.
        model = source._model if isinstance(source, RestoredCandidates) else source
        if model is not None:
            model.eligibility_at = max(model.eligibility_at, result.eligibility_at)
            model.blocked, model.muted = set(result.blocked), set(result.muted)
        s.accept_feedback(result.update)
        if result.update.changed:
            radio.queue.directions.request(s)
            persist = True
    if persist:
        radio._persist(s)
        radio._notify_ui()


def publish_recording_metadata(radio, s, source, result):
    persist = False
    with radio.operation, radio.lock:
        if s is not radio.session or s.stop.is_set() or s.candidates is not source:
            return
        metadata = {track['key']: track for track in result.tracks}
        # A catalog representative may use different audio after enrichment.
        # The saved occurrence and deliberate source choice remain authoritative.
        cached = [source.by_key[key] for key in metadata if key in source.by_key]
        rows = [*s.tracks, *s.heard, *cached,
                *(track for branch in s.directions.slots if branch
                  for track in (branch['anchor'], *branch['tracks']))]
        changed = False
        for row in rows:
            values = metadata.get(row['key'])
            if values is None:
                continue
            values = {key: value for key, value in values.items() if key not in SOURCE_IDENTITY}
            changed |= any(row.get(key) != value for key, value in values.items())
            row.update(deepcopy(values))
        if hasattr(source, 'axes'):
            source.axes.update(result.axes)
        if changed:
            if hasattr(source, 'affinities'):
                source.affinities.clear()
            s.metadata_revision += 1
        rejected = set(result.rejected) - s.metadata_rejected
        s.metadata_rejected.update(result.rejected)
        if rejected:
            s.directions.blocked.update(rejected)
            s.feedback_dirty = True
            radio.queue.directions.request(s)
        persist = changed or bool(rejected)
    if persist:
        radio._persist(s)
        radio._notify_ui()


def publish_recording_upgrade(radio, s, source, selected, upgrade, *, swapped=None):
    with radio.operation, radio.lock:
        if s is not radio.session or s.stop.is_set() or s.candidates is not source:
            return False
        active = s.directions.active
        branch = s.directions.slots[active]
        # A concrete explicit stream choice owns its branch. Do not adopt a
        # candidate handoff prepared for a different active choice.
        if selected != (active, branch['id'] if branch else None):
            return False
        radio.queue.directions.cancel(s)
        directions = s.directions.snapshot()
        directions.candidates = upgrade.candidates
        prepared = upgrade.directions.slots[active]
        if branch is not None and prepared is not None:
            directions.slots[active]['cluster_id'] = prepared['cluster_id']
            directions.slots[active]['label'] = prepared['label']
        # Calculation already hydrated these rows. Retaining newer committed
        # metadata here is a dictionary merge, never catalog/provider work.
        for track in (*s.tracks, *s.heard):
            upgrade.candidates.by_key[track['key']] = track
            if video := track.get('video_id'):
                upgrade.candidates.by_video[video] = track
        s.candidates, s.directions = upgrade.candidates, directions
        if swapped is not None:
            swapped[0] = True
        radio.queue.directions.request(s, force=True, slots=[slot for slot in range(4) if slot != active])
    radio._persist(s)
    radio._notify_ui()
    return True
